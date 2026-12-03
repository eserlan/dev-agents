import json
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.pr_fixer import (
    PrFixerService,
    _agent_report,
    _fix_summary_body,
    _normalise_review_report,
    _prompt,
    _publish_fix_summary,
    _publish_pr_run_comment,
    _pull_request_checks,
    _review_is_due,
    _review_progress_body,
    _review_prompt,
    _review_skill,
    _review_started_body,
    _target_validation_instructions,
)
from dev_agents.pr_fixer.comments import (
    _review_completed_body,
    _review_findings_body,
    _review_fixes_started_body,
    _with_history,
)
from dev_agents.runtime import StateRepository
from dev_agents.runtime.agent import AgentResult


def test_no_checks_reported_is_treated_as_empty(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        assert args == (
            "gh",
            "pr",
            "checks",
            "42",
            "--json",
            "name,state,bucket,workflow,link",
        )
        raise RuntimeError("no checks reported on the 'feature/no-checks' branch")

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)

    assert _pull_request_checks(repo, 42) == []


def test_check_query_errors_are_not_suppressed(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(
        "dev_agents.pr_fixer._run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("authentication failed")),
    )

    with pytest.raises(RuntimeError, match="authentication failed"):
        _pull_request_checks(repo, 42)


def test_agent_report_extracts_findings_and_fixes(tmp_path: Path) -> None:
    log = tmp_path / "review.log"
    log.write_text(
        "before\n"
        "DEV_AGENTS_REVIEW_REPORT_BEGIN\n"
        "FINDINGS: Remix loading could apply a stale response.\n"
        "FIXES: Added a version guard and focused tests.\n"
        'REPORT_JSON: {"verdict":"findings","findings":[{"severity":"MEDIUM","category":"async","location":"src/routes.ts:42","impact":"A stale response can overwrite newer state.","remediation":"Add a request version guard."}],"categories_checked":["async","tests"],"validation":["bun run test:changed"],"fixes":[{"location":"src/routes.ts:42","summary":"Added a request version guard."}]}\n'
        "DEV_AGENTS_REVIEW_REPORT_END\n",
        encoding="utf-8",
    )

    report = _agent_report(log)
    assert report["findings"] == "Remix loading could apply a stale response."
    assert report["fixes"] == "Added a version guard and focused tests."
    assert report["report_valid"] is True
    assert report["review_report"]["verdict"] == "findings"
    assert report["review_report"]["findings"][0]["severity"] == "MEDIUM"


def test_agent_report_marks_missing_or_invalid_structured_result(tmp_path: Path) -> None:
    log = tmp_path / "review.log"
    log.write_text(
        "DEV_AGENTS_REVIEW_REPORT_BEGIN\n"
        "FINDINGS: none\n"
        "FIXES: none\n"
        "REPORT_JSON: not-json\n"
        "DEV_AGENTS_REVIEW_REPORT_END\n",
        encoding="utf-8",
    )

    report = _agent_report(log)

    assert report["report_valid"] is False
    assert report["report_error"] == "REPORT_JSON was not valid JSON"


def test_normalise_review_report_rejects_incomplete_findings() -> None:
    assert _normalise_review_report(
        {
            "verdict": "findings",
            "findings": [{"severity": "HIGH"}],
            "categories_checked": [],
            "validation": [],
            "fixes": [],
        }
    ) is None


def test_normalise_review_report_coerces_near_miss_field_names() -> None:
    """A finding with the right content under the wrong key name is recoverable."""
    report = _normalise_review_report(
        {
            "verdict": "findings",
            "findings": [
                {
                    "severity": "HIGH",
                    "category": "security",
                    "file": "src/auth.ts",
                    "line": 12,
                    "message": "Token is logged in plaintext.",
                    "remediation": "Redact the token before logging.",
                }
            ],
            "categories_checked": [],
            "validation": [],
            "fixes": [],
        }
    )

    assert report is not None
    finding = report["findings"][0]
    assert finding["location"] == "src/auth.ts:12"
    assert finding["impact"] == "Token is logged in plaintext."


def test_normalise_review_report_still_rejects_genuinely_missing_fields() -> None:
    """Aliasing must never fabricate a category or remediation that was never given."""
    assert _normalise_review_report(
        {
            "verdict": "findings",
            "findings": [
                {
                    "severity": "HIGH",
                    "file": "src/auth.ts",
                    "line": 12,
                    "message": "Token is logged in plaintext.",
                }
            ],
            "categories_checked": [],
            "validation": [],
            "fixes": [],
        }
    ) is None


def test_review_skill_prefers_canonical_path(tmp_path: Path) -> None:
    canonical = tmp_path / ".agent/skills/codex-review/SKILL.md"
    canonical.parent.mkdir(parents=True)
    canonical.write_text("canonical review skill", encoding="utf-8")
    fallback = tmp_path / ".codex/skills/codex-review/SKILL.md"
    fallback.parent.mkdir(parents=True)
    fallback.write_text("stale adapter", encoding="utf-8")

    assert _review_skill(tmp_path) == (
        ".agent/skills/codex-review/SKILL.md",
        "canonical review skill",
    )


def test_configured_review_skill_overrides_candidates(tmp_path: Path) -> None:
    candidate = tmp_path / ".agent/skills/codex-review/SKILL.md"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("codex review skill", encoding="utf-8")
    configured = tmp_path / ".agent/skills/bear-skill/SKILL.md"
    configured.parent.mkdir(parents=True)
    configured.write_text("bear review skill", encoding="utf-8")

    assert _review_skill(tmp_path, ".agent/skills/bear-skill/SKILL.md") == (
        ".agent/skills/bear-skill/SKILL.md",
        "bear review skill",
    )
    prompt = _review_prompt(
        tmp_path, 42, {}, "main", [], review_skill=".agent/skills/bear-skill/SKILL.md"
    )
    assert "PROJECT-SPECIFIC REVIEW using `.agent/skills/bear-skill/SKILL.md`" in prompt
    assert "bear review skill" in prompt
    assert "codex review skill" not in prompt
    assert "CODEX-CRYPTICA" not in prompt


def test_missing_configured_review_skill_does_not_fall_back(tmp_path: Path) -> None:
    candidate = tmp_path / ".agent/skills/codex-review/SKILL.md"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("codex review skill", encoding="utf-8")

    assert _review_skill(tmp_path, ".agent/skills/bear-skill/SKILL.md") == (
        ".agent/skills/bear-skill/SKILL.md",
        "",
    )


def test_review_prompt_requires_lifecycle_comments(tmp_path: Path) -> None:
    prompt = _review_prompt(
        tmp_path,
        42,
        {"headRefOid": "abc123", "headRefName": "feature/review-me"},
        "staging",
        [],
        run_id="pr-review-42-abc123",
    )

    assert "pr-review run=pr-review-42-abc123" in prompt
    assert "Never edit, PATCH, or" in prompt
    assert "Never edit, PATCH, or post a comment" in prompt
    assert "separate fixer owns implementation" in prompt


def test_review_prompt_shows_a_concrete_findings_example(tmp_path: Path) -> None:
    """An empty findings:[] example gives no guidance on the finding OBJECT
    shape, so the agent guesses -- confirmed live (PR #205 on LearBear): it
    produced {pass, file, line, message} instead of the five required fields,
    three times in a row within the same run. Both prompt variants must show a
    concrete non-empty example using the exact required field names."""
    review_prompt = _review_prompt(
        tmp_path,
        42,
        {"headRefOid": "abc123", "headRefName": "feature/review-me"},
        "staging",
        [],
        run_id="pr-review-42-abc123",
    )
    fix_prompt = _prompt(tmp_path, 42, ["comment:1"], "staging", [])
    assert '"verdict":"findings"' in fix_prompt
    assert '"confidence"' in review_prompt
    for prompt in (review_prompt, fix_prompt):
        for field in ("severity", "category", "location", "impact", "remediation"):
            assert f'"{field}"' in prompt


def test_target_validation_uses_codex_cryptica_affected_scripts(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("affected-workspaces.mjs", "lint-changed.mjs", "test-changed.mjs"):
        (scripts / name).write_text("", encoding="utf-8")

    instructions = _target_validation_instructions(tmp_path, "staging")

    assert "scripts/affected-workspaces.mjs" in instructions
    assert "scripts/lint-changed.mjs --base \"$BASE_SHA\" --head HEAD" in instructions
    assert "scripts/test-changed.mjs --base \"$BASE_SHA\" --head HEAD" in instructions
    assert "in parallel" in instructions
    assert "repository-wide" in instructions
    assert "Do not run the widened full-workspace validation locally" in instructions
    assert "CI" in instructions


def test_target_validation_falls_back_without_repository_scripts(tmp_path: Path) -> None:
    instructions = _target_validation_instructions(tmp_path, "staging")

    assert "changed files" in instructions
    assert "repository-wide lint or test" in instructions


def test_pr_fixer_claims_same_feedback_once_across_services(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    metadata = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "abc123",
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, ["check:1"]))

    first = PrFixerService("demo", project, config)
    second = PrFixerService("demo", project, config)

    first_state = first._collect_feedback({"number": 42})
    second_state = second._collect_feedback({"number": 42})

    assert first_state["claimed"] is True
    assert first_state["unseen"] == ["check:1"]
    assert second_state["claimed"] is False
    assert second_state["skip"] is True
    record = StateRepository(database, "demo", repo).load_run("pr-fixer", first_state["run_id"])
    assert record is not None
    assert record.status == "running"


def test_pr_fixer_starts_internal_review_for_green_pr_without_copilot(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/review-me",
        "headRefOid": "abc123",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["review_only"] is True
    assert state["workflow"] == "pr-review"
    assert state["run_id"] == "pr-review-42-abc123"
    assert "GENERAL DEFECT REVIEW" in _review_prompt(repo, 42, metadata, "staging", [])
    assert ".agent/skills/codex-review/SKILL.md" in _review_prompt(
        repo, 42, metadata, "staging", []
    )
    assert "REPORT_JSON" in _review_prompt(repo, 42, metadata, "staging", [])
    record = StateRepository(database, "demo", repo).load_run("pr-review", state["run_id"])
    assert record is not None
    assert record.status == "running"


def test_no_external_agent_pauses_by_default() -> None:
    assert PrFixerConfig().external_agent_logins == []


def test_external_agent_commit_pauses_pr_automation(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db", external_agent_logins=["coding-agent[bot]"])
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefOid": "agent-sha",
        "state": "OPEN",
        "isDraft": False,
        "labels": [],
        "commits": [{"authors": [{"login": "coding-agent[bot]"}]}],
    }
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))
    monkeypatch.setattr(
        "dev_agents.pr_fixer._publish_pr_run_comment",
        lambda *args: published.append(args) or True,
    )

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["skip"] is True
    assert state["skip_reason"] == "external-agent-commit"
    assert state["external_agent"] == "coding-agent[bot]"
    assert published[0][2:4] == ("pr-review-pause-42-agent-sha", "external-agent-paused")


def test_external_agent_pause_can_be_explicitly_resumed(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db", external_agent_logins=["coding-agent[bot]"])
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/review-me",
        "headRefOid": "agent-sha",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [{"name": "dev-agents-resume"}],
        "commits": [{"authors": [{"login": "coding-agent[bot]"}]}],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["skip"] is False
    assert state["review_only"] is True


def test_internal_review_uses_one_targeted_follow_up_after_luna_fix(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    old_meta: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/review-me",
        "headRefOid": "old-sha",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    initial_run = "pr-review-42-old-sha"
    state = StateRepository(database, "demo", repo)
    state.claim_run(
        "pr-review",
        initial_run,
        metadata={
            "pull_request": 42,
            "head_sha": "old-sha",
            "review_round": 0,
            "review_chain_id": initial_run,
        },
    )
    state.complete_run(
        "pr-review",
        initial_run,
        metadata={
            "reviewed_head_sha": "old-sha",
            "review_fix_pushed": True,
            "review_follow_up_pending": True,
            "review_follow_up_head_sha": "new-sha",
            "review_report": {
                "verdict": "findings",
                "findings": [],
                "categories_checked": ["async"],
                "validation": ["bun test"],
                "fixes": [],
            },
        },
    )
    new_meta = {**old_meta, "headRefOid": "new-sha"}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (new_meta, []))

    service = PrFixerService("demo", project, config)
    follow_up = service._collect_feedback({"number": 42})

    assert follow_up["review_only"] is True
    assert follow_up["review_round"] == 1
    assert follow_up["review_scope"] == "targeted-post-fix"
    assert follow_up["review_parent_run_id"] == initial_run
    assert follow_up["review_parent_sha"] == "old-sha"
    prompt = _review_prompt(
        repo,
        42,
        new_meta,
        "staging",
        [],
        review_round=1,
        parent_sha="old-sha",
        prior_report=follow_up["review_prior_report"],
    )
    assert "targeted post-fix verification" in prompt
    assert "GENERAL DEFECT REVIEW" not in prompt
    assert "old-sha" in prompt


def test_failed_review_with_pushed_fix_uses_targeted_follow_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    run_id = "pr-review-42-old-sha"
    state = StateRepository(database, "demo", repo)
    state.claim_run(
        "pr-review",
        run_id,
        metadata={
            "pull_request": 42,
            "head_sha": "old-sha",
            "review_round": 0,
            "review_chain_id": run_id,
        },
    )
    state.complete_run(
        "pr-review",
        run_id,
        status="failed",
        error="review agent did not complete successfully",
        metadata={
            "reviewed_head_sha": "old-sha",
            "review_fix_pushed": True,
            "review_follow_up_pending": True,
            "review_follow_up_head_sha": "new-sha",
        },
    )

    plan = PrFixerService("demo", project, config)._review_plan(42, "new-sha")

    assert plan is not None
    assert plan["round"] == 1
    assert plan["scope"] == "targeted-post-fix"
    assert plan["parent_run_id"] == run_id


def test_failed_review_auto_pauses_after_max_consecutive_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A run_id that keeps failing (e.g. the provider is out of quota) must stop
    retrying and spamming comments once it hits the configured failure cap."""
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database, max_consecutive_failures=3)
    service = PrFixerService("demo", project, config)
    run_id = "pr-review-42-sha"
    service.state.claim_run(
        "pr-review", run_id, metadata={"pull_request": 42, "head_sha": "sha", "review_round": 0}
    )

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer.service._pkg._run",
        lambda _repo, *args, **_kwargs: calls.append(args) or "",
    )
    monkeypatch.setattr(
        "dev_agents.pr_fixer.service._pkg._feedback",
        lambda *_args: ({"headRefOid": "sha"}, []),
    )

    service._finalize(
        {
            "number": 42,
            "workflow": "pr-review",
            "run_id": run_id,
            "claimed": True,
            "review_only": True,
            "review_round": 0,
            "attempt": 3,
            "fixed": False,
            "meta": {"headRefOid": "sha"},
            "report": {},
        }
    )

    label_calls = [call for call in calls if call[:3] == ("gh", "pr", "edit")]
    assert label_calls == [("gh", "pr", "edit", "42", "--add-label", "paused")]


def test_failed_review_does_not_auto_pause_while_the_provider_is_over_quota(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import timedelta

    from dev_agents.runtime.quota import record_quota_block

    repo = tmp_path / "repo"
    repo.mkdir()
    config = PrFixerConfig(state_path=tmp_path / "state.db", max_consecutive_failures=3)
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), config)
    record_quota_block("codex", datetime.now().astimezone() + timedelta(hours=1))
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer.service._pkg._run",
        lambda _repo, *args, **_kwargs: calls.append(args) or "",
    )

    service._auto_pause_if_exhausted(42, "pr-review-42-sha", 5, "the review agent kept failing")

    assert calls == []


def test_failed_review_does_not_auto_pause_below_the_failure_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database, max_consecutive_failures=3)
    service = PrFixerService("demo", project, config)
    run_id = "pr-review-42-sha"
    service.state.claim_run(
        "pr-review", run_id, metadata={"pull_request": 42, "head_sha": "sha", "review_round": 0}
    )

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer.service._pkg._run",
        lambda _repo, *args, **_kwargs: calls.append(args) or "",
    )
    monkeypatch.setattr(
        "dev_agents.pr_fixer.service._pkg._feedback",
        lambda *_args: ({"headRefOid": "sha"}, []),
    )

    service._finalize(
        {
            "number": 42,
            "workflow": "pr-review",
            "run_id": run_id,
            "claimed": True,
            "review_only": True,
            "review_round": 0,
            "attempt": 2,
            "fixed": False,
            "meta": {"headRefOid": "sha"},
            "report": {},
        }
    )

    assert [call for call in calls if call[:3] == ("gh", "pr", "edit")] == []


def test_own_push_without_a_report_is_not_called_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixer that pushed and then died before reporting made the new head itself."""
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "state.db"))
    run_id = "pr-review-42-old-sha"
    service.state.claim_run("pr-review", run_id, metadata={"pull_request": 42, "head_sha": "old-sha", "review_round": 0})
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: ({"headRefOid": "fix-sha"}, []))
    comments: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer._publish_pr_run_comment",
        lambda _repo, _number, _run_id, phase, body: comments.append((phase, body)) or True,
    )

    service._finalize({
        "number": 42, "workflow": "pr-review", "run_id": run_id, "claimed": True,
        "review_only": True, "review_round": 0, "fixed": False,
        "meta": {"headRefOid": "old-sha"},
        "report": {"own_commits": ["fix-sha", "merge-sha"]},
    })

    record = service.state.get_run("pr-review", run_id)
    assert record is not None
    assert record.error != "superseded by a concurrent push to the same branch"
    assert record.metadata["review_fix_pushed"] is True
    assert record.metadata["review_follow_up_head_sha"] == "fix-sha"
    assert "The fixer pushed `fix-sha` but stopped before reporting" in dict(comments)["review-final"]


def test_superseded_review_does_not_exhaust_the_chain(tmp_path: Path) -> None:
    """A run whose accept_provider check detected a concurrent push (Jules, a
    human, or an overlapping run landing a new commit mid-review) must not be
    recorded as a genuine failure: it must not set review_exhausted_head_sha
    (which would permanently block ever reviewing the new head) and must leave
    _review_plan free to offer a fresh full review for it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    service = PrFixerService("demo", project, config)
    run_id = "pr-review-42-old-sha"
    service.state.claim_run(
        "pr-review",
        run_id,
        metadata={"pull_request": 42, "head_sha": "old-sha", "review_round": 1},
    )

    result = service._finalize(
        {
            "number": 42,
            "workflow": "pr-review",
            "run_id": run_id,
            "claimed": True,
            "review_only": True,
            "review_round": 1,
            "fixed": False,
            "meta": {"headRefOid": "old-sha"},
            "report": {"superseded_by": "jules-pushed-sha"},
        }
    )

    assert result == {"started": False}
    record = service.state.get_run("pr-review", run_id)
    assert record is not None
    assert record.status == "failed"
    assert record.error == "superseded by a concurrent push to the same branch"
    assert record.metadata.get("review_exhausted_head_sha") is None
    assert record.metadata.get("review_fix_pushed") is None

    # The new head must be freely reviewable, not permanently blocked.
    plan = service._review_plan(42, "jules-pushed-sha")
    assert plan is not None
    assert plan["round"] == 0
    assert plan["scope"] == "full"


def _pr_checkout_behind_base(tmp_path: Path) -> tuple[Path, Path, str]:
    """An origin with PR branch feature/x behind staging, and a clone of it."""
    origin = tmp_path / "origin"
    origin.mkdir()
    for command in (
        ["git", "init", "-b", "staging"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test User"],
    ):
        subprocess.run(command, cwd=origin, check=True, capture_output=True)
    (origin / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=origin, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ["git", "checkout", "-b", "feature/x"], cwd=origin, check=True, capture_output=True
    )
    (origin / "feature.txt").write_text("feature\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.txt"], cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "feature"], cwd=origin, check=True, capture_output=True
    )
    pr_head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=origin, check=True, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "checkout", "staging"], cwd=origin, check=True, capture_output=True)
    # Advance base AFTER the PR branch diverged, so isolated_worktree's setup
    # merge produces a real (clean, no-conflict) merge commit.
    (origin / "unrelated.md").write_text("later base change\n", encoding="utf-8")
    subprocess.run(["git", "add", "unrelated.md"], cwd=origin, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "unrelated base change"], cwd=origin, check=True, capture_output=True
    )

    checkout = tmp_path / "repo"
    subprocess.run(
        ["git", "clone", str(origin), str(checkout)], check=True, capture_output=True
    )
    return origin, checkout, pr_head


def test_clean_audit_succeeds_without_pushing_the_base_merge(monkeypatch, tmp_path: Path) -> None:
    """isolated_worktree merges origin/{base} into the branch to surface conflicts
    before the agent runs, so local HEAD is one housekeeping commit ahead when base
    has moved. A read-only audit must not push it: the new head would invalidate the
    clean verdict and start another review (PR #4032). The audit still succeeds,
    because the branch is still the head it reviewed."""
    origin, checkout, pr_head = _pr_checkout_behind_base(tmp_path)

    def fake_run_agent(_provider: str, _prompt: str, *, log_path: Path, **_kwargs: Any) -> Any:
        from dev_agents.pr_fixer.audit import AUDIT_LENSES

        assert _kwargs["read_only"] is True
        _kwargs["last_message_path"].write_text(json.dumps({
            "summary": "Merges the base branch.", "files": [],
            "verdict": "clean", "findings": [], "categories_checked": ["general"],
            "checks": [{"category": category, "status": "pass", "evidence": "Read changed path"}
                       for category in sorted(AUDIT_LENSES)], "limitations": [],
        }))
        return SimpleNamespace(returncode=0, timed_out=False)

    monkeypatch.setattr("dev_agents.pr_fixer.service.run_agent", fake_run_agent)

    project = ProjectConfig(repo=checkout, github="owner/repo")
    config = PrFixerConfig(
        state_path=tmp_path / "state.db",
        worktree_dir=tmp_path / "worktrees",
        base_branch="staging",
    )
    service = PrFixerService("demo", project, config)

    succeeded, report = service._fix(
        42,
        "feature/x",
        [],
        review_only=True,
        meta={"headRefOid": pr_head},
        run_id="pr-review-42-test",
    )

    assert succeeded is True
    assert report.get("review_report", {}).get("verdict") == "clean"
    assert "superseded_by" not in report
    origin_feature_head = subprocess.run(
        ["git", "rev-parse", "feature/x"], cwd=origin, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert origin_feature_head == pr_head


def test_review_falls_back_to_claude_when_codex_is_over_quota(monkeypatch, tmp_path: Path) -> None:
    from dev_agents.pr_fixer.audit import AUDIT_LENSES

    _origin, checkout, pr_head = _pr_checkout_behind_base(tmp_path)
    calls: list[tuple[str, str | None, str | None]] = []

    def fake_run_agent(provider: str, _prompt: str, *, log_path: Path, **kwargs: Any) -> Any:
        calls.append((provider, kwargs["model"], kwargs["reasoning_effort"]))
        if provider == "codex":
            return AgentResult(1, False, quota_exhausted=True)
        kwargs["last_message_path"].write_text(json.dumps({
            "summary": "Merges the base branch.", "files": [],
            "verdict": "clean", "findings": [], "categories_checked": ["general"],
            "checks": [{"category": category, "status": "pass", "evidence": "Read changed path"}
                       for category in sorted(AUDIT_LENSES)], "limitations": [],
        }))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.pr_fixer.service.run_agent", fake_run_agent)
    config = PrFixerConfig(
        state_path=tmp_path / "state.db", worktree_dir=tmp_path / "worktrees", base_branch="staging",
        model="gpt-6-luna", reasoning_effort="high",
        fallback_provider="claude", fallback_model="claude-sonnet-5-5", fallback_reasoning_effort="medium",
    )
    service = PrFixerService("demo", ProjectConfig(repo=checkout, github="owner/repo"), config)

    succeeded, report = service._fix(
        42, "feature/x", [], review_only=True, meta={"headRefOid": pr_head}, run_id="pr-review-42-test",
    )

    assert succeeded is True
    assert calls == [("codex", "gpt-6-luna", "high"), ("claude", "claude-sonnet-5-5", "medium")]
    assert service._agent_identity(report) == {"model": "claude-sonnet-5-5", "effort": "medium"}


def test_claims_wait_only_while_codex_and_its_fallback_are_both_over_quota(tmp_path: Path) -> None:
    from datetime import timedelta

    from dev_agents.runtime.quota import record_quota_block

    repo = tmp_path / "repo"
    repo.mkdir()
    config = PrFixerConfig(
        state_path=tmp_path / "state.db", fallback_provider="claude", fallback_model="claude-sonnet-5-5",
    )
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), config)
    soon = datetime.now().astimezone() + timedelta(hours=1)

    record_quota_block("codex", soon)
    assert service._quota_blocked_until() is None
    assert service._agent_identity()["model"] == "claude-sonnet-5-5"

    record_quota_block("claude", soon + timedelta(hours=1))
    assert service._quota_blocked_until() == soon


def _service_with_reviews(tmp_path: Path) -> tuple[PrFixerService, StateRepository]:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    state = StateRepository(database, "demo", repo)
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=database)
    )
    return service, state


def _record_review(
    state: StateRepository,
    run_id: str,
    *,
    review_round: int,
    reviewed_head: str,
    fix_pushed: bool,
    verdict: str | None,
    exhausted_head: str | None = None,
) -> None:
    state.claim_run(
        "pr-review",
        run_id,
        metadata={"pull_request": 42, "head_sha": reviewed_head, "review_round": review_round},
    )
    state.complete_run(
        "pr-review",
        run_id,
        metadata={
            "reviewed_head_sha": reviewed_head,
            "review_round": review_round,
            "review_fix_pushed": fix_pushed,
            "review_exhausted_head_sha": exhausted_head,
            "review_report_valid": verdict is not None,
            "review_report": {"verdict": verdict} if verdict else None,
        },
    )


def test_targeted_round_that_pushed_a_non_clean_fix_earns_one_more_round(tmp_path: Path) -> None:
    """PR #339 sat forever: its only targeted round found and fixed a defect (verdict
    "findings"), which the chain treated as exhausted, so the fixed head was never verified
    and auto-merge could never accept it."""
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-a", review_round=1, reviewed_head="pre-fix", fix_pushed=True,
        verdict="findings", exhausted_head="final-sha",
    )

    plan = service._review_plan(42, "final-sha")

    assert plan is not None
    assert plan["round"] == 2
    assert plan["scope"] == "targeted-post-fix"
    assert plan["parent_run_id"] == "pr-review-42-a"
    assert plan["prior_report"] == {"verdict": "findings"}


def test_a_targeted_round_with_no_valid_report_that_pushed_a_fix_is_also_verified(
    tmp_path: Path,
) -> None:
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-a", review_round=1, reviewed_head="pre-fix", fix_pushed=True,
        verdict=None, exhausted_head="final-sha",
    )

    plan = service._review_plan(42, "final-sha")

    assert plan is not None and plan["round"] == 2


def test_the_last_allowed_round_always_ends_the_chain(tmp_path: Path) -> None:
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-a", review_round=2, reviewed_head="round-two-head", fix_pushed=True,
        verdict="findings", exhausted_head="last-sha",
    )

    assert service._review_plan(42, "last-sha") is None


@pytest.mark.parametrize(
    ("fix_pushed", "verdict"),
    [(False, "findings"), (False, "clean"), (True, "clean"), (False, None)],
)
def test_a_targeted_round_that_pushed_nothing_or_came_back_clean_ends_the_chain(
    tmp_path: Path, fix_pushed: bool, verdict: str | None
) -> None:
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-a", review_round=1, reviewed_head="reviewed", fix_pushed=fix_pushed,
        verdict=verdict, exhausted_head="final-sha",
    )

    assert service._review_plan(42, "final-sha") is None


def test_review_chain_terminates_even_if_every_round_pushes_a_non_clean_fix(
    tmp_path: Path,
) -> None:
    """Worst case: every round finds something and pushes a fix. The chain must still stop
    after MAX_INTERNAL_REVIEW_ROUNDS reviews, not loop the way the issue fixer did."""
    from dev_agents.pr_fixer import MAX_INTERNAL_REVIEW_ROUNDS

    service, state = _service_with_reviews(tmp_path)
    head = "head-0"
    rounds: list[int] = []
    for index in range(20):  # far more than could ever be legitimate
        plan = service._review_plan(42, head)
        if plan is None:
            break
        rounds.append(plan["round"])
        new_head = f"head-{index + 1}"
        ended = plan["round"] >= MAX_INTERNAL_REVIEW_ROUNDS - 1
        _record_review(
            state, f"pr-review-42-{index}", review_round=plan["round"], reviewed_head=head,
            fix_pushed=True, verdict="findings", exhausted_head=new_head if ended else None,
        )
        head = new_head
        # Start times have one-second resolution; space the runs out so "latest" is unambiguous.
        with sqlite3.connect(tmp_path / "state.db") as connection:
            connection.execute(
                "UPDATE runs SET started_at = ? WHERE run_id = ?",
                (f"2026-09-24T12:{index:02d}:00+00:00", f"pr-review-42-{index}"),
            )

    assert rounds == [0, 1, 2]
    assert service._review_plan(42, head) is None


def test_internal_review_stops_after_the_final_targeted_round_and_a_user_push_restarts(
    monkeypatch, tmp_path: Path
) -> None:
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-last", review_round=2, reviewed_head="round-two-head",
        fix_pushed=True, verdict="findings", exhausted_head="final-sha",
    )
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/review-me",
        "headRefOid": "final-sha",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    capped = service._collect_feedback({"number": 42})
    assert capped["review_only"] is False
    assert capped["workflow"] == "pr-fixer"

    metadata["headRefOid"] = "later-user-commit"
    next_review = service._collect_feedback({"number": 42})
    assert next_review["review_only"] is True
    assert next_review["review_round"] == 0


def test_the_second_targeted_round_is_scheduled_for_a_fixed_unverified_head(
    monkeypatch, tmp_path: Path
) -> None:
    service, state = _service_with_reviews(tmp_path)
    _record_review(
        state, "pr-review-42-a", review_round=1, reviewed_head="pre-fix", fix_pushed=True,
        verdict="findings", exhausted_head="final-sha",
    )
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/review-me",
        "headRefOid": "final-sha",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    scheduled = service._collect_feedback({"number": 42})

    assert scheduled["review_only"] is True
    assert scheduled["review_round"] == 2
    assert scheduled["review_scope"] == "targeted-post-fix"


def test_internal_review_stops_after_clean_targeted_follow_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    run_id = "pr-review-42-follow-up-sha"
    state = StateRepository(database, "demo", repo)
    state.claim_run(
        "pr-review",
        run_id,
        metadata={
            "pull_request": 42,
            "head_sha": "follow-up-sha",
            "review_round": 1,
            "review_scope": "targeted-post-fix",
            "review_chain_id": "pr-review-42-old-sha",
        },
    )
    state.complete_run(
        "pr-review",
        run_id,
        metadata={
            "reviewed_head_sha": "follow-up-sha",
            "review_fix_pushed": False,
            "review_report_valid": True,
            "review_report": {"verdict": "clean"},
        },
    )

    assert PrFixerService("demo", project, config)._review_plan(42, "follow-up-sha") is None


def test_internal_review_is_due_before_any_checks_exist(tmp_path: Path) -> None:
    config = PrFixerConfig(base_branch="staging")
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [],
    }

    assert _review_is_due(metadata, config) is True


def test_copilot_review_suppresses_internal_review(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db")
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefOid": "abc123",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "labels": [],
        "reviews": [{"author": {"login": "copilot-pull-request-reviewer[bot]"}, "state": "APPROVED",
                     "commit": {"oid": "abc123"}}],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["review_only"] is False
    assert state["workflow"] == "pr-fixer"

    # A Copilot review of an earlier commit does not cover what was pushed after it.
    metadata["reviews"][0]["commit"] = {"oid": "older"}
    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda *_args: "owner/repo")
    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["review_only"] is True


def test_auto_merge_waits_for_checks_and_uses_separate_claim(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database, auto_merge=True)
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "abc123",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
        "autoMergeRequest": None,
    }
    commands: list[tuple[str, ...]] = []

    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}'
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    service = PrFixerService("demo", project, config)
    review_state = StateRepository(database, "demo", repo)
    review_state.claim_run("pr-review", "pr-review-42-abc123")
    review_state.complete_run("pr-review", "pr-review-42-abc123")

    service._ensure_auto_merge(42)

    assert ("gh", "pr", "merge", "42", "--auto", "--squash") in commands
    record = StateRepository(database, "demo", repo).load_run("pr-auto-merge", "pr-42-abc123")
    assert record is not None
    assert record.status == "completed"


def test_auto_merge_does_not_run_without_checks(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db", auto_merge=True)
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "abc123",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [],
        "autoMergeRequest": None,
    }
    merge_called = False

    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        nonlocal merge_called
        merge_called = args[:3] == ("gh", "pr", "merge")
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    PrFixerService("demo", project, config)._ensure_auto_merge(42)

    assert merge_called is False


def test_auto_merge_accepts_clean_review_chain_final_fix_head(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database, auto_merge=True)
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "final-sha",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
        "autoMergeRequest": None,
    }
    commands: list[tuple[str, ...]] = []

    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}'
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    state = StateRepository(database, "demo", repo)
    state.claim_run(
        "pr-review",
        "pr-review-42-pre-fix-sha",
        metadata={
            "pull_request": 42,
            "head_sha": "pre-fix-sha",
            "review_round": 1,
        },
    )
    state.complete_run(
        "pr-review",
        "pr-review-42-pre-fix-sha",
        metadata={
            "reviewed_head_sha": "pre-fix-sha",
            "review_exhausted_head_sha": "final-sha",
            "review_report_valid": True,
            "review_report": {"verdict": "clean"},
        },
    )

    PrFixerService("demo", project, config)._ensure_auto_merge(42)

    assert ("gh", "pr", "merge", "42", "--auto", "--squash") in commands


def test_auto_merge_can_be_scoped_to_issue_fixer_prs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(
        state_path=tmp_path / "state.db",
        auto_merge=True,
        auto_merge_issue_fixes_only=True,
        review_without_copilot=False,
    )
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "issue-fix-sha",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
        "autoMergeRequest": None,
        "body": "<!-- dev-agents:issue-fix issue=92 run=issue-fix-92-demo -->",
    }
    commands: list[tuple[str, ...]] = []

    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}'
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    PrFixerService("demo", project, config)._ensure_auto_merge(42)

    assert ("gh", "pr", "merge", "42", "--auto", "--squash") in commands


def test_scoped_auto_merge_leaves_regular_prs_manual(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(
        state_path=tmp_path / "state.db",
        auto_merge=True,
        auto_merge_issue_fixes_only=True,
        review_without_copilot=False,
    )
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "isDraft": False,
        "labels": [],
        "headRefOid": "regular-sha",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
        "autoMergeRequest": None,
        "body": "A regular pull request.",
    }
    merge_called = False

    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        nonlocal merge_called
        merge_called = args[:3] == ("gh", "pr", "merge")
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    PrFixerService("demo", project, config)._ensure_auto_merge(42)

    assert merge_called is False


def test_reconcile_persists_a_run_for_the_daemon_index(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=database)
    dispatched: list[tuple[Any, ...]] = []

    monkeypatch.setattr(
        "dev_agents.pr_fixer._run",
        lambda _repo, *args, **_kwargs: '[{"number":42,"labels":[]}]'
        if args[:3] == ("gh", "pr", "list")
        else "",
    )
    monkeypatch.setattr(
        "dev_agents.pr_fixer.Thread",
        lambda *args, **kwargs: (
            dispatched.append((args, kwargs))
            or SimpleNamespace(start=lambda: None)
        ),
    )

    service = PrFixerService("demo", project, config)
    service.reconcile()

    state = StateRepository(database, "demo", repo)
    runs = state.list_runs("pr-reconcile")
    assert len(runs) == 1
    assert runs[0].status == "completed"
    assert any(
        event.event == "jobs_dispatched"
        for event in state.list_run_events("pr-reconcile", runs[0].run_id)
    )
    assert len(dispatched) == 1


def test_fix_summary_mentions_trigger_commit_and_changed_files() -> None:
    body = _fix_summary_body(
        42,
        "pr-42-new-sha-checks",
        {"headRefOid": "old-sha", "url": "https://github.com/owner/repo/pull/42"},
        {"headRefOid": "new-sha-1234567890", "url": "https://github.com/owner/repo/pull/42"},
        ["comment:1", "check:sha:ci:tests:FAILURE"],
        ["src/fix.ts", "tests/fix.test.ts"],
        details="Added validation and corrected the async race.",
    )

    assert "<!-- dev-agents:pr-fixer-summary run=pr-42-new-sha-checks -->" in body
    assert "1 review thread" in body
    assert "1 failing check" in body
    assert "new-sha-1234" in body
    assert "src/fix.ts" in body
    assert "tests/fix.test.ts" in body
    assert "Added validation and corrected the async race." in body


def test_review_started_comment_links_to_report_run() -> None:
    body = _review_started_body(
        3056,
        "pr-review-3056-head",
        {"headRefOid": "abc123"},
        "https://dev-agents-reports.vercel.app?workflow=pr-review&run=pr-review-3056-head",
    )

    assert "[Open this run in dev-agents report](https://dev-agents-reports.vercel.app?workflow=pr-review&run=pr-review-3056-head)" in body


def test_review_progress_body_reuses_the_started_marker() -> None:
    """Must share _review_started_body's exact marker so progress notes for one
    run stay correlatable; publishing posts each as a new comment."""
    body = _review_progress_body(
        3056, "pr-review-3056-head", {"headRefOid": "abc123"}, None, 0, elapsed_seconds=754
    )

    assert "<!-- dev-agents:pr-review run=pr-review-3056-head -->" in body
    assert "12m elapsed" in body
    assert "abc123" in body


def _comment_api(monkeypatch, comments: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    """Fake the comments API: listing returns ``comments``, posts and edits are recorded."""
    calls: list[tuple[str, ...]] = []

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        return json.dumps([comments]) if "--paginate" in args else ""

    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda _repo: "owner/repo")
    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    return calls


def _posted_body(call: tuple[str, ...]) -> str:
    return call[-1].removeprefix("body=")


def test_review_status_phase_creates_status_comment_with_history(monkeypatch, tmp_path: Path) -> None:
    calls = _comment_api(monkeypatch, [])

    assert _publish_pr_run_comment(
        tmp_path, 42, "run-1", "review-started",
        "<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review started\n\nbody",
    )

    post = calls[-1]
    assert post[:3] == ("gh", "api", "repos/owner/repo/issues/42/comments")
    assert "PATCH" not in post
    assert "<!-- dev-agents:history -->" in _posted_body(post)
    assert "gpt-6.1-terra review started" in _posted_body(post).split("Run history", 1)[1]


def test_review_status_phases_update_one_comment_and_keep_history(monkeypatch, tmp_path: Path) -> None:
    existing = {
        "id": 7,
        "body": "<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review started\n\n"
        "<details><summary>Run history</summary>\n<!-- dev-agents:history -->\n\n"
        "- 01:31 CET gpt-6.1-terra review started\n</details>\n",
    }
    quoted = {"id": 9, "body": f"> {existing['body']}"}
    other_run = {"id": 3, "body": existing["body"].replace("run=run-1", "run=run-0")}
    calls = _comment_api(monkeypatch, [other_run, existing, quoted])

    assert _publish_pr_run_comment(
        tmp_path, 42, "run-1", "review-final",
        "<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review completed — clean\n\ndone",
    )

    patch = calls[-1]
    assert patch[:6] == ("gh", "api", "repos/owner/repo/issues/comments/7", "--method", "PATCH", "-f")
    body = _posted_body(patch)
    assert body.startswith("<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review completed")
    history = body.split("<!-- dev-agents:history -->", 1)[1]
    assert "- 01:31 CET gpt-6.1-terra review started" in history
    assert "gpt-6.1-terra review completed — clean" in history
    assert not any(call[2] == "repos/owner/repo/issues/42/comments" and "--paginate" not in call for call in calls)


def test_repeated_progress_notes_replace_their_history_entry() -> None:
    progress = "<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review in progress\n"
    first = _with_history(progress, _with_history("### 🤖 gpt-6.1-terra review started\n"))
    second = _with_history(progress, first)

    history = second.split("<!-- dev-agents:history -->", 1)[1]
    assert history.count("gpt-6.1-terra review in progress") == 1
    assert history.count("gpt-6.1-terra review started") == 1


def test_actionable_run_phases_post_new_comments(monkeypatch, tmp_path: Path) -> None:
    """Findings, pauses and failures must notify, so they never edit the status comment."""
    status = {"id": 7, "body": _with_history("<!-- dev-agents:pr-review run=run-1 -->\n### 🤖 gpt-6.1-terra review started\n")}
    calls = _comment_api(monkeypatch, [status])

    for phase in ("review-findings", "auto-paused", "review-halted", "fix-failed"):
        assert _publish_pr_run_comment(tmp_path, 42, "run-1", phase, f"<!-- dev-agents:pr-{phase} run=run-1 -->\nbody")

    assert all("PATCH" not in call for call in calls)
    assert not any("--paginate" in call for call in calls)
    assert [_posted_body(call) for call in calls] == [
        f"<!-- dev-agents:pr-{phase} run=run-1 -->\nbody"
        for phase in ("review-findings", "auto-paused", "review-halted", "fix-failed")
    ]


def test_findings_comment_is_not_mistaken_for_the_status_comment() -> None:
    body = _review_findings_body(42, "run-1", {"findings": []})

    assert "<!-- dev-agents:pr-review run=run-1 -->" not in body
    assert "<!-- dev-agents:history -->" not in body


def test_publish_fix_summary_posts_new_comment(monkeypatch, tmp_path: Path) -> None:
    """A matching summary comment must not be overwritten: always POST new."""
    calls: list[tuple[str, ...]] = []
    body = "<!-- dev-agents:pr-fixer-summary run=run-1 -->\nsummary"

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda _repo: "owner/repo")
    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)

    assert _publish_fix_summary(tmp_path, 42, "run-1", body) is True
    assert any(
        call[:4] == ("gh", "api", "repos/owner/repo/issues/42/comments", "-f")
        for call in calls
    )
    assert not any("PATCH" in call for call in calls)


def test_publish_fix_summary_creates_comment_when_run_comment_is_missing(
    monkeypatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []
    body = "<!-- dev-agents:pr-fixer-summary run=run-2 -->\nsummary"

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        if (
            args[:3] == ("gh", "api", "repos/owner/repo/issues/42/comments")
            and "--paginate" in args
        ):
            return "[]"
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda _repo: "owner/repo")
    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)

    assert _publish_fix_summary(tmp_path, 42, "run-2", body) is True
    assert any(
        call[:4] == ("gh", "api", "repos/owner/repo/issues/42/comments", "-f")
        for call in calls
    )


@pytest.mark.parametrize("skip,unseen,expected_comments", [
    (False, ["check:failed"], 1),
    (True, ["check:failed"], 0),
    (False, [], 0),
])
def test_fix_announces_pickup_before_agent_only_for_actionable_claim(
    monkeypatch, tmp_path: Path, skip: bool, unseen: list[str], expected_comments: int
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo), PrFixerConfig(state_path=tmp_path / "state.db")
    )
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer._publish_pr_run_comment",
        lambda *args: published.append(args) or True,
    )

    def fake_fix(*args: Any, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        assert len(published) == 1
        assert published[0][3] == "fix-started"
        assert "picked up PR #42" in published[0][4]
        assert "abc123" in published[0][4]
        assert "Failing check `failed`" in published[0][4]
        return True, {}

    monkeypatch.setattr(service, "_fix", fake_fix)
    monkeypatch.setattr(service.state, "record_event", lambda *args, **kwargs: None)
    service._remediate({
        "number": 42, "skip": skip, "unseen": unseen,
        "run_id": "run-42", "meta": {"headRefName": "feature", "headRefOid": "abc123"},
    })
    assert len(published) == expected_comments


def test_failed_fix_posts_outcome_and_preserves_feedback(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo), PrFixerConfig(state_path=tmp_path / "state.db")
    )
    service.state.claim_run("pr-fixer", "run-42")
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "dev_agents.pr_fixer._publish_pr_run_comment",
        lambda *args: published.append(args) or True,
    )
    service._finalize({
        "number": 42, "claimed": True, "fixed": False,
        "run_id": "run-42", "unseen": ["check:failed"], "attempt": 1,
    })
    assert published[0][3] == "fix-failed"
    assert "did not complete the fix for PR #42" in published[0][4]
    record = service.state.load_run("pr-fixer", "run-42")
    assert record is not None and record.status == "failed"
    assert service.state.unprocessed_feedback("pr-fixer", "42", ["check:failed"]) == [
        "check:failed"
    ]


def test_findings_overview_orders_by_severity_with_badges_and_counts() -> None:
    findings = [
        {"severity": "low", "category": "tests", "location": "a.ts:1", "impact": "Minor gap"},
        {"severity": "high", "category": "lifecycle", "location": "b.ts:2", "impact": "Leaks a listener"},
        {"severity": "low", "category": "tests", "location": "c.ts:3", "impact": "Another gap"},
    ]
    body = _review_findings_body(42, "run-1", {
        "findings": findings,
        "summary": "Adds a keyboard tracker.",
        "files": [{"path": "a.ts", "description": "Tracks | the inset"}],
    })

    assert "#### 🔴 Changes required" in body
    high = "![High](https://raw.githubusercontent.com/eserlan/dev-agents/main/assets/review/severity-high.svg)"
    low = "![Low](https://raw.githubusercontent.com/eserlan/dev-agents/main/assets/review/severity-low.svg)"
    assert f"**Findings:** 1 {high} · 2 {low}" in body
    assert body.index("`b.ts:2`") < body.index("`a.ts:1`") < body.index("`c.ts:3`")
    assert f"1. {high} **lifecycle**\n   - **Where:** `b.ts:2`\n   - **Impact:** Leaks a listener" in body
    assert "<summary><strong>What changed in this PR</strong></summary>" in body
    assert "| `a.ts` | Tracks \\| the inset |" in body
    assert "`/dev-agents claim run-1`" in body


@pytest.mark.parametrize(
    ("severities", "verdict"),
    [(["medium", "low"], "🟡 Changes recommended"), (["low"], "🔵 Minor changes suggested"),
     (["critical"], "🔴 Changes required")],
)
def test_findings_overview_verdict_follows_the_worst_severity(severities: list[str], verdict: str) -> None:
    findings = [{"severity": name, "location": "a.ts:1", "impact": "x"} for name in severities]

    assert f"#### {verdict}" in _review_findings_body(42, "run-1", {"findings": findings})


def test_unknown_severity_falls_back_to_bold_text() -> None:
    body = _review_findings_body(42, "run-1", {"findings": [{"severity": "odd", "location": "a.ts:1", "impact": "x"}]})

    assert "1. **Odd**\n   - **Where:** `a.ts:1`" in body
    assert "severity-odd" not in body


def test_clean_review_final_describes_what_changed() -> None:
    body = _review_completed_body(42, "run-1", {"review_report": {
        "verdict": "clean", "findings": [], "fixes": [],
        "pr_summary": "Adds a keyboard tracker.", "pr_files": [{"path": "a.ts", "description": "Tracks the inset"}],
    }})

    assert "gpt-6-luna review completed — clean" in body
    assert "Adds a keyboard tracker." in body
    assert "| `a.ts` | Tracks the inset |" in body


def test_review_final_without_a_summary_has_no_empty_section() -> None:
    body = _review_completed_body(42, "run-1", {"review_report": {"verdict": "clean", "findings": [], "fixes": []}})

    assert "What changed in this PR" not in body


def test_comments_name_the_configured_model_and_effort() -> None:
    started = _review_started_body(42, "run-1", {"headRefOid": "abc"}, model="gpt-6.1-terra", effort="medium")
    final = _review_completed_body(
        42, "run-1", {"review_report": {"verdict": "clean"}}, model="gpt-6.1-terra", effort="medium",
    )
    findings = _review_findings_body(
        42, "run-1", {"findings": [{"severity": "low", "location": "a.ts:1", "impact": "x"}]},
        model="gpt-6.1-terra", effort="medium",
    )

    for body in (started, final, findings):
        assert "- Model: `gpt-6.1-terra` (medium effort)" in body
        assert "Luna" not in body
    assert "### 🤖 gpt-6.1-terra review started" in started
    assert "### 🤖 gpt-6.1-terra review completed — clean" in final
    assert "gpt-6.1-terra's independent audit" in findings


def test_service_names_its_configured_model(tmp_path: Path) -> None:
    service = PrFixerService(
        "demo", ProjectConfig(repo=tmp_path, github="owner/repo"),
        PrFixerConfig(state_path=tmp_path / "state.db", model="gpt-6.1-terra", reasoning_effort="medium"),
    )

    assert service._agent_identity() == {"model": "gpt-6.1-terra", "effort": "medium"}


def test_fix_summary_states_validation_once() -> None:
    body = _fix_summary_body(42, "run-1", {"headRefOid": "a"}, {"headRefOid": "b"}, ["check:x"], ["a.ts"], details="Fixed it")

    assert body.count("- Validation:") == 1
    assert "- What changed: Fixed it\n- Validation:" in body


@pytest.mark.parametrize(("details", "starts_fix"), [
    (("✘ [ERROR] Deployment failed!\n  Failed to publish your Function. Got error: You do not have "
      "access to this feature. Please ensure it is enabled."), False),
    ("✘ [ERROR] Build failed: src/routes/+page.svelte:12:3 Unexpected token", True),
])
def test_infrastructure_check_failures_do_not_start_a_fix(
    monkeypatch, tmp_path: Path, details: str, starts_fix: bool
) -> None:
    from dev_agents.pr_fixer.github_ops import _infrastructure_failures

    repo = tmp_path / "repo"
    repo.mkdir()
    config = PrFixerConfig(state_path=tmp_path / "state.db")
    deploy = {"name": "deploy", "workflow": "Deploy to Cloudflare Pages", "state": "FAILURE",
              "bucket": "fail", "failureDetails": details}
    metadata: dict[str, Any] = {
        "baseRefName": "staging", "headRefName": "feature/x", "headRefOid": "abc123", "state": "OPEN",
        "isDraft": False, "mergeable": "MERGEABLE", "reviewDecision": "", "labels": [], "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}, deploy],
    }
    key = "check:abc123:Deploy to Cloudflare Pages:deploy:FAILURE"
    keys = ["comment:7", key]
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, list(keys)))
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), config)

    state = service._collect_feedback({"number": 42})

    assert (key in state["keys"]) is starts_fix
    assert "comment:7" in state["keys"]  # only check failures are ever treated as infrastructure
    assert (key in service.state.unprocessed_feedback("pr-fixer", "42", [key])) is starts_fix
    matched = _infrastructure_failures(metadata, keys, config.infrastructure_failure_patterns)
    assert matched == ({} if starts_fix else {key: "You do not have access to this feature"})


def test_fix_prompt_skips_validation_when_nothing_changes(tmp_path: Path) -> None:
    prompt = _prompt(tmp_path, 42, ["check:abc:deploy:FAILURE"], "staging", [])
    assert "Validate only what you change." in prompt
    assert "already passed on CI for this same head" in prompt


def test_fix_started_lists_each_feedback_item() -> None:
    from dev_agents.pr_fixer.comments import _feedback_items_markdown

    meta = {
        "headRefOid": "abc",
        "baseRefName": "staging",
        "url": "https://github.com/o/r/pull/7",
        "checks": [{"workflow": "CI", "name": "Test", "state": "FAILURE", "link": "https://ci/1"}],
        "reviews": [{"id": "R1", "author": {"login": "octo"}, "state": "CHANGES_REQUESTED"}],
    }
    keys = ["check:abc:CI:Test:FAILURE", "comment:99", "review:R1", "conflict:abc"]
    assert _feedback_items_markdown(keys, meta).splitlines() == [
        "- Failing check **CI / Test** ([log](https://ci/1))",
        "- [Unresolved review thread](https://github.com/o/r/pull/7#discussion_r99)",
        "- Changes requested by `octo`",
        "- Merge conflict with `staging`",
    ]


def _green_pr(labels: list[str]) -> dict[str, Any]:
    return {
        "baseRefName": "staging", "headRefName": "feature/manual", "headRefOid": "abc123",
        "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE", "reviewDecision": "",
        "labels": [{"name": name} for name in labels], "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }


def test_fix_pause_label_still_allows_reviews(monkeypatch, tmp_path: Path) -> None:
    project = ProjectConfig(repo=tmp_path, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db")
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (_green_pr(["Pause:Fix"]), []))

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["review_only"] is True and state["workflow"] == "pr-review"


def test_fix_pause_label_skips_ci_and_comment_fixes(monkeypatch, tmp_path: Path) -> None:
    project = ProjectConfig(repo=tmp_path, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db")
    metadata = {**_green_pr(["pause:fix"]), "checks": [{"name": "tests", "state": "FAILURE", "bucket": "fail"}]}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, ["check:tests:1"]))

    state = PrFixerService("demo", project, config)._collect_feedback({"number": 42})

    assert state["skip"] is True and state["skip_reason"] == "fix-paused"


def test_fix_pause_label_blocks_auto_merge(tmp_path: Path) -> None:
    service = PrFixerService(
        "demo", ProjectConfig(repo=tmp_path, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "state.db")
    )

    assert service._auto_merge_eligible(_green_pr([]), []) is True
    assert service._auto_merge_eligible(_green_pr(["pause:fix"]), []) is False


@pytest.mark.parametrize(("metadata", "announced"), [
    ({}, True),
    ({"repair_pending": True}, False),
    ({"resume_interrupted_audit": True}, False),
])
def test_review_start_is_announced_once_per_run(
    monkeypatch, tmp_path: Path, metadata: dict[str, Any], announced: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo), PrFixerConfig(state_path=tmp_path / "state.db")
    )
    service.state.claim_run("pr-review", "pr-review-42-abc123", metadata={"pull_request": 42, **metadata})
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr("dev_agents.pr_fixer._publish_pr_run_comment", lambda *args: published.append(args) or True)
    monkeypatch.setattr("dev_agents.visualize.refresh_report_run_url", lambda *args: None)
    monkeypatch.setattr(service, "_fix", lambda *args, **kwargs: (True, {}))
    monkeypatch.setattr(service.state, "record_event", lambda *args, **kwargs: None)

    service._remediate({
        "number": 42, "unseen": [], "review_only": True, "workflow": "pr-review",
        "run_id": "pr-review-42-abc123", "meta": {"headRefName": "feature", "headRefOid": "abc123"},
    })

    assert ("review-started" in [call[3] for call in published]) is announced


def test_fixes_started_reads_as_a_stage_of_the_review() -> None:
    body = _review_fixes_started_body(42, "run-1", {"findings": [{"severity": "low", "location": "a.ts:1", "impact": "x"}]})

    assert "review: fixing findings\n" in body
    assert "The review is done." in body
    assert "the 1 finding in the review findings comment below" in body


@pytest.mark.parametrize(("review", "lifted"), [("clean", True), ("halted", False), ("none", False)])
def test_clean_review_lifts_fix_pause_and_auto_merges(
    monkeypatch, tmp_path: Path, review: str, lifted: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    metadata = {**_green_pr(["pause:fix"]), "autoMergeRequest": None}
    commands: list[tuple[str, ...]] = []
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))
    monkeypatch.setattr("dev_agents.pr_fixer._publish_pr_run_comment", lambda *args: published.append(args) or True)

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}'
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=database, auto_merge=True))
    if review != "none":
        service.state.claim_run("pr-review", "pr-review-42-abc123", metadata={
            "pull_request": 42, "head_sha": "abc123",
            **({"review_halted": "fixing paused by the pause:fix label; findings retained"} if review == "halted" else {}),
        })
        service.state.complete_run("pr-review", "pr-review-42-abc123")

    service._ensure_auto_merge(42)

    assert (("gh", "pr", "edit", "42", "--remove-label", "pause:fix") in commands) is lifted
    assert (("gh", "pr", "merge", "42", "--auto", "--squash") in commands) is lifted
    assert (["fix-pause-lifted"] if lifted else []) == [call[3] for call in published]


@pytest.mark.parametrize(
    "metadata",
    [
        _green_pr(["Factory:Needs-Human"]),
        {**_green_pr([]), "closingIssueLabels": ["ui", "factory:needs-human"]},
    ],
)
def test_hold_label_on_pr_or_closed_issue_skips_and_blocks_auto_merge(
    monkeypatch, tmp_path: Path, metadata: dict[str, Any]
) -> None:
    service = PrFixerService(
        "demo", ProjectConfig(repo=tmp_path, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "state.db")
    )
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))

    state = service._collect_feedback({"number": 42})

    assert state["skip"] is True and state["skip_reason"] == "held"
    assert service._auto_merge_eligible(metadata, []) is False


def test_feedback_reads_labels_of_issues_the_pr_closes(monkeypatch, tmp_path: Path) -> None:
    from dev_agents.pr_fixer.github_ops import _feedback

    graphql = {"data": {"repository": {"pullRequest": {
        "closingIssuesReferences": {"nodes": [{"labels": {"nodes": [{"name": "ui"}, {"name": "factory:needs-human"}]}}]},
        "reviewThreads": {"nodes": []},
    }}}}

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        if args[:2] == ("gh", "api"):
            return json.dumps(graphql)
        return json.dumps({**_green_pr([]), "number": 42})

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda _repo: "owner/repo")
    monkeypatch.setattr("dev_agents.pr_fixer.github_ops._pull_request_checks", lambda _repo, _number: [])

    meta, _keys = _feedback(tmp_path, 42)

    assert meta["closingIssueLabels"] == ["factory:needs-human", "ui"]


def test_review_findings_link_each_location_to_the_reviewed_commit() -> None:
    sha = "a" * 40
    body = _review_findings_body(42, "run-1", {"findings": [
        {"severity": "high", "category": "data", "location": "apps/web/x.ts:273", "impact": "Base drifts"},
        {"severity": "low", "category": "tests", "location": "src/y.ts:L3-L9 (helper)", "impact": "Gap"},
        {"severity": "low", "category": "tests", "location": "whole module", "impact": "Vague"},
    ]}, head_sha=sha, repo_slug="owner/repo")

    single = f"https://github.com/owner/repo/blob/{sha}/apps/web/x.ts#L271-L275"
    ranged = f"https://github.com/owner/repo/blob/{sha}/src/y.ts#L3-L9"
    assert f"**Where:** [`apps/web/x.ts:273`]({single})" in body
    assert f"\n\n   {single}\n" in body
    assert f"\n\n   {ranged}\n" in body
    assert "**Where:** `whole module`" in body


def test_review_findings_without_a_slug_keep_plain_locations() -> None:
    body = _review_findings_body(42, "run-1", {"findings": [
        {"severity": "high", "category": "data", "location": "a.ts:1", "impact": "x"},
    ]}, head_sha="a" * 40)

    assert "**Where:** `a.ts:1`" in body
    assert "https://github.com/" not in body


def test_internal_review_runs_when_open_threads_were_already_processed(
    monkeypatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectConfig(repo=repo, github="owner/repo")
    config = PrFixerConfig(state_path=tmp_path / "state.db")
    metadata: dict[str, Any] = {
        "baseRefName": "staging",
        "headRefName": "feature/fixed",
        "headRefOid": "abc123",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "",
        "labels": [],
        "reviews": [],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}],
    }
    service = PrFixerService("demo", project, config)
    thread = ["comment:101"]
    service.state.unprocessed_feedback("pr-fixer", "42", thread)
    service.state.mark_feedback_processed("pr-fixer", "42", thread)
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, thread))

    state = service._collect_feedback({"number": 42})

    assert state["review_only"] is True
    assert state["workflow"] == "pr-review"


class _RecordingTimer:
    created: ClassVar[list["_RecordingTimer"]] = []

    def __init__(self, delay: float, target: Any) -> None:
        self.delay, self.target, self.daemon = delay, target, False
        _RecordingTimer.created.append(self)

    def start(self) -> None:
        pass


def test_resume_timer_keeps_one_pending_timer_per_pr(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "s.db")
    )
    _RecordingTimer.created = []
    monkeypatch.setattr("dev_agents.pr_fixer.Timer", _RecordingTimer)
    handled: list[int] = []
    monkeypatch.setattr(service, "_handle_reconciled", handled.append)

    service._schedule_resume(42, 60, "claim-window")
    service._schedule_resume(42, 1800, "repair-claimed")  # the earlier timer re-checks first
    service._schedule_resume(7, 1800, "quota-reset")
    service._schedule_resume(42, 10, "claim-window")  # an earlier wake still gets its own timer
    assert [timer.delay for timer in _RecordingTimer.created] == [60, 1800, 10]

    _RecordingTimer.created[2].target()
    assert handled == [42] and 42 not in service.resume_due
    _RecordingTimer.created[0].target()  # a superseded timer still re-checks, harmlessly
    assert handled == [42, 42]
    service._schedule_resume(42, 1800, "repair-claimed")
    assert len(_RecordingTimer.created) == 4


def test_quota_wait_schedules_a_resume_at_the_reset_time(monkeypatch, tmp_path: Path) -> None:
    from datetime import UTC, timedelta

    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "s.db")
    )
    metadata = {"baseRefName": "staging", "isDraft": False, "labels": [], "headRefOid": "abc123"}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, ["check:1"]))
    monkeypatch.setattr(service, "_quota_blocked_until", lambda: datetime.now(UTC) + timedelta(hours=1))
    _RecordingTimer.created = []
    monkeypatch.setattr("dev_agents.pr_fixer.Timer", _RecordingTimer)

    assert service._collect_feedback({"number": 42})["skip"] is True
    [timer] = _RecordingTimer.created
    assert 3600 < timer.delay <= 3630


def test_gating_label_changes_are_webhook_relevant() -> None:
    from dev_agents.daemon import _gating_labels

    labels = _gating_labels(PrFixerConfig(hold_labels=["Factory:Needs-Human"]))
    assert labels == {"paused", "pause:fix", "dev-agents-resume", "factory:needs-human"}


def test_ci_fix_waits_while_a_review_repair_is_claimed(monkeypatch, tmp_path: Path) -> None:
    import time

    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService(
        "demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(state_path=tmp_path / "s.db")
    )
    now = time.time()
    service.state.claim_run("pr-review", "pr-review-42-old", metadata={"pull_request": 42})
    service.state.update_run("pr-review", "pr-review-42-old", status="waiting", metadata={
        "repair_pending": True, "repair_opened_at": now - 300,
        "repair_claim": {"login": "writer", "expires_at": now + 600, "comment_id": 1},
    })
    # The claimer pushed a new head whose CI then failed.
    metadata = {"baseRefName": "staging", "isDraft": False, "labels": [], "headRefOid": "new"}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, ["check:new:Lint:FAILURE"]))
    _RecordingTimer.created = []
    monkeypatch.setattr("dev_agents.pr_fixer.Timer", _RecordingTimer)

    state = service._collect_feedback({"number": 42})
    assert state["skip"] and state["skip_reason"] == "repair-claimed"
    [timer] = _RecordingTimer.created
    assert 595 < timer.delay <= 602

    monkeypatch.setattr("dev_agents.pr_fixer.service.time.time", lambda: now + 601)
    assert service._collect_feedback({"number": 42})["claimed"] is True


def test_fix_prompt_forbids_claims_even_when_the_repository_skill_asks(monkeypatch, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    skill = repo / ".codex/skills/pr-fix/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text('### 0. Claim first\n\ngh pr comment 1 --body "/dev-agents claim pr-review-1-abc"\n')
    monkeypatch.setattr("dev_agents.pr_fixer._run", lambda *_args, **_kwargs: "")

    prompt = _prompt(repo, 1, ["check:1"], "staging", [])

    rule = prompt.rindex("Never post a `/dev-agents claim` comment")
    assert prompt.index("### 0. Claim first") < rule
    assert "overrides the target-repository workflow" in prompt


@pytest.mark.parametrize(
    ("auditor", "decision", "merged"),
    [("codex", None, True), (None, None, True), ("claude", None, False), ("claude", "APPROVED", True)],
)
def test_a_clean_review_from_the_fallback_auditor_holds_auto_merge(
    monkeypatch, tmp_path: Path, auditor: str | None, decision: str | None, merged: bool
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    metadata = {**_green_pr([]), "autoMergeRequest": None, "reviewDecision": decision}
    commands: list[tuple[str, ...]] = []
    published: list[tuple[Any, ...]] = []
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, []))
    monkeypatch.setattr("dev_agents.pr_fixer._publish_pr_run_comment", lambda *args: published.append(args) or True)

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        if args[:3] == ("gh", "pr", "view"):
            return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}'
        return ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    config = PrFixerConfig(state_path=tmp_path / "state.db", auto_merge=True, fallback_provider="claude")
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), config)
    service.state.claim_run("pr-review", "pr-review-42-abc123", metadata={
        "pull_request": 42, "head_sha": "abc123", **({"auditor_provider": auditor} if auditor else {})})
    service.state.complete_run("pr-review", "pr-review-42-abc123")

    service._ensure_auto_merge(42)
    service._ensure_auto_merge(42)  # a later webhook for the same head

    assert (("gh", "pr", "merge", "42", "--auto", "--squash") in commands) is merged
    # The hold is explained once per head, not once per webhook.
    assert [call[3] for call in published] == ([] if merged else ["fallback-merge-hold"])


def test_a_check_github_left_running_after_it_concluded_takes_its_conclusion() -> None:
    from dev_agents.pr_fixer.github_ops import _settle_stale_pending_checks

    checks = [
        {"name": "Scope", "workflow": "Deploy", "state": "IN_PROGRESS", "bucket": "pending"},
        {"name": "Lint", "workflow": "CI", "state": "IN_PROGRESS", "bucket": "pending"},
        {"name": "Test", "workflow": "CI", "state": "IN_PROGRESS", "bucket": "pending"},
        {"name": "Build", "workflow": "CI", "state": "QUEUED", "bucket": "pending"},
    ]
    rollup = [
        {"__typename": "CheckRun", "name": "Scope", "workflowName": "Deploy", "status": "IN_PROGRESS",
         "conclusion": "SUCCESS", "completedAt": "2026-12-02T18:18:42Z"},
        {"__typename": "CheckRun", "name": "Lint", "workflowName": "CI", "status": "IN_PROGRESS",
         "conclusion": "FAILURE", "completedAt": "2026-12-02T18:18:42Z"},
        # Still running: nothing to take.
        {"__typename": "CheckRun", "name": "Test", "workflowName": "CI", "status": "IN_PROGRESS",
         "conclusion": "", "completedAt": "0001-01-01T00:00:00Z"},
        # Same name in another workflow does not match.
        {"__typename": "CheckRun", "name": "Build", "workflowName": "Other", "status": "COMPLETED",
         "conclusion": "SUCCESS", "completedAt": "2026-12-02T18:18:42Z"},
    ]

    settled = _settle_stale_pending_checks(checks, rollup)

    assert [(c["state"], c["bucket"]) for c in settled] == [
        ("SUCCESS", "pass"), ("FAILURE", "fail"), ("IN_PROGRESS", "pending"), ("QUEUED", "pending")]
