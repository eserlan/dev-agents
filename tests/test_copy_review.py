import base64
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dev_agents.config import CopyReviewConfig, PrFixerConfig, ProjectConfig
from dev_agents.copy_review import (
    _answer_page_paths,
    _diff_changed_lines,
    _group_page_sources,
    _is_link_only_change,
    _parse_assessment,
    _prompt,
    answer_editorial_status,
    is_answer_merge,
    review_answer_draft,
    review_merged_answer,
)
from dev_agents.runtime import StateRepository
from dev_agents.runtime.agent import AgentResult


def assessment(**changes: Any) -> dict[str, Any]:
    return {
        "score": 7.0,
        "verdict": "clean",
        "overall_assessment": "Useful procedure, but the example limits meaningful choice.",
        "what_works": ["Keep the clear separation of access and commitments."],
        "most_important_improvement": "Give participants different fictional ways to affect the deal.",
        "findings": [],
        "checks_performed": [
            "Read the complete example and compared its advice with player choices."
        ],
        "limitations": [],
        "coherence_checks": [
            {"scope": scope, "status": "pass", "evidence": "Reviewed complete article sections"}
            for scope in ("repetition", "examples", "flow")
        ],
        "issue_title": None,
        "issue_body": None,
        "existing_issue_url": None,
        **changes,
    }


def test_selects_new_typescript_answer_over_related_pages() -> None:
    diff = """diff --git a/answers/pages/related.ts b/answers/pages/related.ts
--- a/answers/pages/related.ts
+++ b/answers/pages/related.ts
@@ -1 +1 @@
-link
+updated link
diff --git a/answers/pages/new.ts b/answers/pages/new.ts
new file mode 100644
--- /dev/null
+++ b/answers/pages/new.ts
@@ -0,0 +1 @@
+article
"""
    assert _answer_page_paths(diff, ["answers/pages/*.ts"]) == ["answers/pages/new.ts"]


def test_review_answer_draft_reads_worktree_and_parses_assessment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    page = tmp_path / "answers" / "pages" / "new.ts"
    page.parent.mkdir(parents=True)
    page.write_text("export const answer = {};\n", encoding="utf-8")
    seen: dict[str, Any] = {}

    def fake_run_agent(provider: str, prompt: str, **kwargs: Any) -> AgentResult:
        seen.update(provider=provider, prompt=prompt, kwargs=kwargs)
        kwargs["last_message_path"].write_text(json.dumps(assessment()), encoding="utf-8")
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.copy_review.run_agent", fake_run_agent)
    result = review_answer_draft(
        ProjectConfig(repo=tmp_path),
        CopyReviewConfig(),
        worktree=tmp_path,
        page_paths=["answers/pages/new.ts"],
        issue={"number": 7, "title": "Brief", "body": "Write it"},
        log_path=tmp_path / "draft-review.log",
    )

    assert result.verdict == "clean"
    assert seen["provider"] == "codex"
    assert "export const answer" in seen["prompt"]
    assert "unpublished Answer draft" in seen["prompt"]
    assert "8.5: publish-ready" in seen["prompt"]


def test_review_answer_draft_rejects_pages_outside_the_worktree(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="inside the worktree"):
        review_answer_draft(
            ProjectConfig(repo=tmp_path),
            CopyReviewConfig(),
            worktree=tmp_path,
            page_paths=["../outside.ts"],
            issue={"number": 7},
            log_path=tmp_path / "draft-review.log",
        )


def _blocking_finding(category: str) -> dict[str, Any]:
    return {
        "severity": "blocking", "category": category,
        "location": "article.ts: opening", "evidence": "Quoted problem",
        "reader_impact": "Readers are misled", "proposed_fix": "Correct it",
    }


def test_score_is_capped_by_a_blocking_factual_finding() -> None:
    report = assessment(
        score=9.5, verdict="changes_required",
        findings=[_blocking_finding("Product accuracy")],
        issue_title="Fix the claim", issue_body="Correct the opening advice",
    )
    assert _parse_assessment(json.dumps(report)).score == 7.0


def test_score_is_capped_by_a_blocking_coherence_check() -> None:
    report = assessment(
        score=9.5, verdict="changes_required",
        findings=[_blocking_finding("examples")],
        coherence_checks=[
            {"scope": "repetition", "status": "pass", "evidence": "Checked"},
            {"scope": "examples", "status": "blocking", "evidence": "Contradictory example"},
            {"scope": "flow", "status": "pass", "evidence": "Checked"},
        ],
        issue_title="Fix the example", issue_body="Correct the example",
    )
    assert _parse_assessment(json.dumps(report), require_coherence=True).score == 7.5


def test_score_is_uncapped_without_blocking_findings() -> None:
    assert _parse_assessment(json.dumps(assessment(score=9.5))).score == 9.5


def test_prompt_defines_the_scoring_bands_and_caps() -> None:
    prompt = _prompt(
        1, "https://example.com/pr/1", "article",
        instructions="Use British English.", merge_sha="abc",
        pr_body="", original_issue=None, existing_issues=[],
    )
    assert "8.5: publish-ready" in prompt
    assert "caps the score at 7.0" in prompt


def test_parses_saved_reviewer_finding_names() -> None:
    report = assessment(
        verdict="changes_required",
        findings=[{
            "severity": "blocking", "category": "agency",
            "source_location": "article.ts: opening",
            "quoted_evidence": ["Always force the scene", "Ignore their choice"],
            "reader_impact": "Invalidates decisions",
            "actionable_fix": "Let consequences follow the players' choices",
        }],
        issue_title="Preserve player choices", issue_body="Correct the opening advice",
    )
    finding = _parse_assessment(json.dumps(report)).findings[0]
    assert finding.location == "article.ts: opening"
    assert finding.evidence == "Always force the scene\nIgnore their choice"
    assert finding.proposed_fix == "Let consequences follow the players' choices"


@pytest.mark.parametrize(
    ("title", "branch", "eligible"),
    [
        ("answer: New guide", "writer/topic", True),
        ("docs: Copy correction", "dev-agents/copy-fix-42", True),
        ("fix: unrelated", "dev-agents/issue-42", False),
    ],
)
def test_recognizes_answer_and_bounded_copy_fix_merges(
    title: str, branch: str, eligible: bool
) -> None:
    config = CopyReviewConfig(base_branch="staging")
    assert (
        is_answer_merge(
            {"base": {"ref": "staging"}, "head": {"ref": branch}, "title": title}, config
        )
        is eligible
    )


def test_prompt_requires_reader_outcomes_and_targeted_copy_fix_verification() -> None:
    prompt = _prompt(
        1,
        "https://example.test/pr/1",
        "Complete article",
        instructions="Use British English.",
        merge_sha="abc123",
        pr_body="Fixes #7",
        original_issue={"number": 7},
        existing_issues=[],
        correction_issue={"number": 8, "body": "Acceptance criteria"},
        correction_verification=True,
    )
    assert "targeted verification" in prompt
    assert "at most 2 correction cycles in total" in " ".join(prompt.split())
    assert "Correction attempt under verification: 1 of 2" in prompt
    assert "materially improves the reader's outcome" in prompt
    assert "Copy-fix issue to verify" in prompt


@pytest.mark.parametrize(
    "changes",
    [
        {"score": 11},
        {"issue_title": "Fix the example"},
        {
            "issue_title": "Fix the example",
            "issue_body": "Change it",
            "existing_issue_url": "https://example.test/1",
        },
    ],
)
def test_rejects_invalid_quality_assessments(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _parse_assessment(json.dumps(assessment(**changes)))


def test_rejects_clean_verdict_with_blocking_finding() -> None:
    payload = assessment(
        findings=[
            {
                "severity": "blocking",
                "category": "accuracy",
                "location": "Example",
                "evidence": "The roll total is wrong.",
                "reader_impact": "The reader learns an incorrect rule.",
                "proposed_fix": "Correct the total.",
            }
        ]
    )
    with pytest.raises(ValueError, match="clean review"):
        _parse_assessment(json.dumps(payload))


@pytest.mark.parametrize("scope", ["repetition", "examples", "flow"])
def test_clean_requires_explicit_whole_article_checks(scope: str) -> None:
    payload = assessment()
    payload["coherence_checks"] = [c for c in payload["coherence_checks"] if c["scope"] != scope]
    with pytest.raises(ValueError, match="exactly once"):
        _parse_assessment(json.dumps(payload), require_coherence=True)


def test_missing_coherence_is_legacy_readable_but_not_a_new_live_review() -> None:
    payload = assessment()
    payload.pop("coherence_checks")
    assert _parse_assessment(json.dumps(payload)).verdict == "clean"
    with pytest.raises(ValueError, match="exactly once"):
        _parse_assessment(json.dumps(payload), require_coherence=True)


@pytest.mark.parametrize("scope", ["repetition", "flow"])
def test_whole_article_checks_cannot_be_skipped_as_not_applicable(scope: str) -> None:
    payload = assessment()
    for check in payload["coherence_checks"]:
        if check["scope"] == scope:
            check["status"] = "not_applicable"
    with pytest.raises(ValueError, match="apply to every article"):
        _parse_assessment(json.dumps(payload), require_coherence=True)


def test_optional_polish_and_reference_without_example_can_pass() -> None:
    payload = assessment()
    payload["coherence_checks"][1] = {
        "scope": "examples", "status": "not_applicable", "evidence": "Concise dice notation reference",
    }
    payload["findings"] = [{
        "severity": "suggestion", "category": "flow", "location": "Conclusion",
        "evidence": "A brief recap", "reader_impact": "An optional wording preference",
        "proposed_fix": "Keep as-is or shorten the recap",
    }]
    assert _parse_assessment(json.dumps(payload), require_coherence=True).verdict == "clean"


def test_correction_verification_may_propose_one_bounded_followup_issue() -> None:
    payload = assessment(
        verdict="changes_required", issue_title="Another rewrite", issue_body="Proposed edits",
        findings=[{
            "severity": "blocking", "category": "examples", "location": "Worked example",
            "evidence": "The novice prepares a caricature of a plan",
            "reader_impact": "The comparison fails to teach a realistic trade-off",
            "proposed_fix": "Show a credible novice plan and its actual failure mode",
        }],
    )
    payload["coherence_checks"][1]["status"] = "blocking"
    report = _parse_assessment(json.dumps(payload), require_coherence=True, correction_verification=True)
    # #23: the proposal survives parsing; the daemon enforces the two-cycle cap.
    assert report.verdict == "changes_required"
    assert len(report.findings) == 1
    assert report.issue_title == "Another rewrite"
    assert report.issue_body == "Proposed edits"


def test_prompt_preserves_project_policy_and_requires_evidence() -> None:
    prompt = _prompt(
        1,
        "https://example.test/pr/1",
        "Complete source and metadata",
        instructions="Consequences should follow causes. Use British English.",
        merge_sha="abc123",
        pr_body="Fixes #7",
        original_issue={"number": 7},
        existing_issues=[{"url": "https://example.test/issues/2", "body": "Existing concern"}],
    )
    assert "Consequences should follow causes." in prompt
    assert "authoritative rules sources" in prompt
    assert "Cosmetic alternatives alone do not warrant an issue" in " ".join(prompt.split())
    assert "abc123" in prompt
    assert "Existing concern" in prompt
    assert "acceptance criteria" in prompt


@pytest.mark.parametrize("outcome", ["new", "none", "existing", "closed"])
def test_quality_review_publication_and_persisted_assessment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    policy = repo / "editorial.md"
    policy.write_text("Review player agency and preserve what works.")
    project = ProjectConfig(
        repo=repo,
        github="owner/repo",
        pr_fixer=PrFixerConfig(log_dir=tmp_path / "logs"),
    )
    settings = CopyReviewConfig(
        page_globs=["answers/pages/*.ts"], instructions_path=Path("editorial.md")
    )
    state = StateRepository(tmp_path / "state.db", "demo", repo)
    existing_url = "https://github.com/owner/repo/issues/2"
    payload = assessment()
    if outcome == "new":
        payload["verdict"] = "changes_required"
        payload["findings"] = [
            {
                "severity": "blocking",
                "category": "player agency",
                "location": "Negotiation example",
                "evidence": "Participants have no choice.",
                "reader_impact": "The example removes meaningful choice.",
                "proposed_fix": "Let each participant affect the deal.",
            }
        ]
        payload.update(
            issue_title="Preserve player choice in the negotiation example",
            issue_body="Context and strengths.\nSpecific problem: participants have no choice.\nAcceptance criteria: each participant can affect the deal.",
        )
    elif outcome in {"existing", "closed"}:
        payload["verdict"] = "changes_required"
        payload["findings"] = [
            {
                "severity": "blocking",
                "category": "player agency",
                "location": "Negotiation example",
                "evidence": "Participants have no choice.",
                "reader_impact": "The example removes meaningful choice.",
                "proposed_fix": "Let each participant affect the deal.",
            }
        ]
        payload["existing_issue_url"] = existing_url
    calls: list[tuple[str, ...]] = []

    def fake_json(_repo: Path, *args: str, **_kwargs: Any) -> Any:
        if args[0] == "api":
            assert "ref=merged123" in args
            return {
                "content": base64.b64encode(b"Complete article and discovery metadata").decode()
            }
        if args[:2] == ("issue", "view"):
            if args[2] == existing_url:
                return {"state": "CLOSED" if outcome == "closed" else "OPEN", "labels": []}
            return {"number": 7, "body": "Original brief"}
        return []

    def fake_gh(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        if args[:2] == ("pr", "diff"):
            return (
                "diff --git a/answers/pages/new.ts b/answers/pages/new.ts\nnew file mode 100644\n"
            )
        if args[:2] == ("issue", "create"):
            assert args[args.index("--label") + 1] == "copy-fix"
            body = Path(args[args.index("--body-file") + 1]).read_text()
            assert "Acceptance criteria" in body
            return "https://github.com/owner/repo/issues/3"
        return ""

    def fake_agent(_provider: str, prompt: str, **kwargs: Any) -> AgentResult:
        assert "Original brief" in prompt
        assert "Complete article and discovery metadata" in prompt
        assert "Review player agency and preserve what works." in prompt
        kwargs["last_message_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["last_message_path"].write_text(json.dumps(payload))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.copy_review.gh_json", fake_json)
    monkeypatch.setattr("dev_agents.copy_review.gh", fake_gh)
    monkeypatch.setattr("dev_agents.copy_review.run_agent", fake_agent)
    pr = {
        "number": 1,
        "merge_commit_sha": "merged123",
        "body": "Fixes #7",
        "html_url": "https://example.test/pr/1",
    }
    if outcome == "closed":
        with pytest.raises(ValueError, match="closed issue"):
            review_merged_answer("demo", project, settings, state, pr)
        assert not any(call[:2] == ("issue", "create") for call in calls)
        return
    assert review_merged_answer("demo", project, settings, state, pr)
    run_id = f"answer-copy-1-{hashlib.sha256(b'merged123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None
    assert record.metadata["assessment"]["score"] == 7
    assert (
        record.metadata["editorial_status"]
        == {
            "new": "changes_required",
            "none": "clean",
            "existing": "changes_required",
        }[outcome]
    )
    assert record.metadata["source_revision"] == "merged123"
    assert Path(record.metadata["assessment_path"]).exists()
    assert (
        record.metadata["result"]
        == {"new": "issue-created", "none": "no-findings", "existing": "existing-issue"}[outcome]
    )
    if outcome == "existing":
        assert ("issue", "edit", existing_url, "--add-label", "copy-fix") in calls
    assert not review_merged_answer("demo", project, settings, state, pr)
    assert sum(call[:2] == ("issue", "create") for call in calls) == (outcome == "new")


@pytest.mark.parametrize(
    ("verdict", "scope"),
    [("clean", None), ("needs_human_review", "examples"),
     ("needs_human_review", "repetition"), ("needs_human_review", "flow")],
)
def test_copy_fix_merge_gets_one_targeted_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, scope: str | None
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    project = ProjectConfig(
        repo=repo,
        github="owner/repo",
        pr_fixer=PrFixerConfig(log_dir=tmp_path / "logs"),
    )
    settings = CopyReviewConfig(page_globs=["answers/pages/*.ts"])
    state = StateRepository(tmp_path / "state.db", "demo", repo)
    payload = assessment(verdict=verdict)
    if verdict == "needs_human_review":
        for check in payload["coherence_checks"]:
            if check["scope"] == scope:
                check["status"] = "blocking"
                check["evidence"] = "Original fix is resolved but whole-article teaching remains weak"
        payload["limitations"] = ["The corrected outcome remains unclear."]
        payload["findings"] = [
            {
                "severity": "blocking",
                "category": "teaching",
                "location": "Worked example",
                "evidence": "The example never resolves the action.",
                "reader_impact": "A novice cannot use the demonstrated procedure.",
                "proposed_fix": "Show the resolved result or identify the missing evidence.",
            }
        ]

    def fake_json(_repo: Path, *args: str, **_kwargs: Any) -> Any:
        if args[0] == "api" and "contents/answers/pages/scene.ts" in args[1]:
            assert "ref=correction123" in args
            return {"content": base64.b64encode(b"Corrected full article").decode()}
        if args[0] == "api" and args[1].endswith("/issues/2/comments"):
            return []
        if args[:2] == ("issue", "view"):
            if args[2] == "7":
                return {"number": 7, "body": "Original reader goal: choose a useful procedure"}
            return {
                "number": 2,
                "title": "Correct the social example",
                "body": "<!-- dev-agents:answer-copy-review merge=abcdef123456 -->\nAcceptance criteria\nInitial request #7",
                "url": "https://github.com/owner/repo/issues/2",
                "state": "CLOSED",
                "labels": [{"name": "copy-fix"}],
            }
        return []

    calls: list[tuple[str, ...]] = []

    def fake_gh(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        if args[:2] == ("pr", "diff"):
            return (
                "diff --git a/answers/pages/scene.ts b/answers/pages/scene.ts\n"
                "--- a/answers/pages/scene.ts\n+++ b/answers/pages/scene.ts\n"
            )
        return ""

    def fake_agent(_provider: str, prompt: str, **kwargs: Any) -> AgentResult:
        assert "targeted verification" in prompt
        assert "Acceptance criteria" in prompt
        assert "Original reader goal: choose a useful procedure" in prompt
        kwargs["last_message_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["last_message_path"].write_text(json.dumps(payload))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.copy_review.gh_json", fake_json)
    monkeypatch.setattr("dev_agents.copy_review.gh", fake_gh)
    monkeypatch.setattr("dev_agents.copy_review.run_agent", fake_agent)
    pr = {
        "number": 4,
        "title": "docs: Correct social example",
        "head": {"ref": "dev-agents/copy-fix-2"},
        "merge_commit_sha": "correction123",
        "body": "Fixes #2",
        "html_url": "https://github.com/owner/repo/pull/4",
    }

    assert review_merged_answer("demo", project, settings, state, pr)
    run_id = f"answer-copy-4-{hashlib.sha256(b'correction123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None
    assert record.metadata["correction_verification"] is True
    assert record.metadata["assessment"]["coherence_checks"] == payload["coherence_checks"]
    assert record.metadata["originating_review_revision"] == "abcdef123456"
    assert record.metadata["result"] == (
        "correction-verified" if verdict == "clean" else "correction-needs-human-review"
    )
    assert any(args[:2] == ("api", "repos/owner/repo/issues/4/comments") for args in calls)
    assert not any(args[:2] == ("issue", "create") for args in calls)


def test_failed_editorial_run_is_persisted_and_reported_on_merged_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    project = ProjectConfig(
        repo=repo,
        github="owner/repo",
        pr_fixer=PrFixerConfig(log_dir=tmp_path / "logs"),
    )
    settings = CopyReviewConfig(page_globs=["answers/pages/*.ts"])
    state = StateRepository(tmp_path / "state.db", "demo", repo)
    comments: list[tuple[str, ...]] = []

    def fake_json(_repo: Path, *args: str, **_kwargs: Any) -> Any:
        if args[:2] == ("issue", "list"):
            return []
        if args[0] == "api" and "contents/answers/pages/scene.ts" in args[1]:
            return {"content": base64.b64encode(b"Full article").decode()}
        if args[0] == "api" and args[1].endswith("/issues/5/comments"):
            return []
        return []

    def fake_gh(_repo: Path, *args: str, **_kwargs: Any) -> str:
        comments.append(args)
        if args[:2] == ("pr", "diff"):
            return "diff --git a/answers/pages/scene.ts b/answers/pages/scene.ts\n"
        return ""

    monkeypatch.setattr("dev_agents.copy_review.gh_json", fake_json)
    monkeypatch.setattr("dev_agents.copy_review.gh", fake_gh)
    monkeypatch.setattr(
        "dev_agents.copy_review.run_agent", lambda *_args, **_kwargs: AgentResult(1, False)
    )
    pr = {
        "number": 5,
        "title": "answer: A new page",
        "merge_commit_sha": "failedmerge",
        "body": "",
        "html_url": "https://github.com/owner/repo/pull/5",
    }

    with pytest.raises(RuntimeError, match="reviewer failed"):
        review_merged_answer("demo", project, settings, state, pr)

    run_id = f"answer-copy-5-{hashlib.sha256(b'failedmerge').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None
    assert record.status == "failed"
    assert record.metadata["editorial_status"] == "failed"
    assert any(args[:2] == ("api", "repos/owner/repo/issues/5/comments") for args in comments)


def test_group_page_sources_treats_metadata_companion_as_same_answer() -> None:
    groups = _group_page_sources(
        [
            ("answers/pages/scene.ts", "article"),
            ("answers/pages/metadata/scene.ts", "metadata"),
            ("answers/pages/other.ts", "other article"),
        ]
    )
    assert [slug for slug, _pages in groups] == ["scene", "other"]
    assert groups[0][1] == [
        ("answers/pages/scene.ts", "article"),
        ("answers/pages/metadata/scene.ts", "metadata"),
    ]


def test_link_only_change_detection_matches_reciprocal_link_edits() -> None:
    diff = (
        "diff --git a/answers/pages/scene.ts b/answers/pages/scene.ts\n"
        "--- a/answers/pages/scene.ts\n+++ b/answers/pages/scene.ts\n"
        "@@ -10,6 +10,7 @@\n     \"how-do-you-create-a-magic-system\",\n"
        "+    \"how-do-you-balance-a-magic-system\",\n"
        "diff --git a/answers/pages/other.ts b/answers/pages/other.ts\n"
        "--- a/answers/pages/other.ts\n+++ b/answers/pages/other.ts\n"
        "@@ -20,1 +20,1 @@\n-        \"Old prose sentence.\",\n+        \"New prose sentence.\",\n"
    )
    changed = _diff_changed_lines(diff)
    assert _is_link_only_change(changed["answers/pages/scene.ts"])
    assert not _is_link_only_change(changed["answers/pages/other.ts"])
    assert not _is_link_only_change([])


def _multi_answer_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payloads: dict[str, dict[str, Any]],
    hunks: dict[str, list[str]] | None = None,
) -> tuple[ProjectConfig, CopyReviewConfig, StateRepository, list[tuple[str, ...]], list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    project = ProjectConfig(
        repo=repo, github="owner/repo", pr_fixer=PrFixerConfig(log_dir=tmp_path / "logs")
    )
    settings = CopyReviewConfig(page_globs=["answers/pages/*.ts"])
    state = StateRepository(tmp_path / "state.db", "demo", repo)
    calls: list[tuple[str, ...]] = []
    prompts: list[str] = []

    def fake_json(_repo: Path, *args: str, **_kwargs: Any) -> Any:
        if args[0] == "api" and "contents/answers/pages/" in args[1]:
            slug = args[1].split("contents/answers/pages/", 1)[1]
            return {"content": base64.b64encode(f"Article {slug}".encode()).decode()}
        if args[:2] == ("issue", "view"):
            if args[2] == "7":
                return {"number": 7, "body": "Original brief", "url": "https://github.com/owner/repo/issues/7"}
            if args[2] == "9":
                return {
                    "number": 9,
                    "title": "Second fix",
                    "body": "<!-- dev-agents:answer-copy-review merge=correction123 -->\nAcceptance criteria: resolve remaining findings\nInitial request #7",
                    "url": "https://github.com/owner/repo/issues/9",
                    "state": "CLOSED",
                    "labels": [{"name": "copy-fix"}],
                }
            return {
                "number": 2,
                "title": "Correct the scene example",
                "body": "<!-- dev-agents:answer-copy-review merge=abcdef123456 -->\nAcceptance criteria\nInitial request #7",
                "url": "https://github.com/owner/repo/issues/2",
                "state": "CLOSED",
                "labels": [{"name": "copy-fix"}],
            }
        return []

    def fake_gh(_repo: Path, *args: str, **_kwargs: Any) -> str:
        calls.append(args)
        if args[:2] == ("pr", "diff"):
            parts = []
            for slug in payloads:
                parts.append(f"diff --git a/answers/pages/{slug}.ts b/answers/pages/{slug}.ts\n")
                for line in (hunks or {}).get(slug, []):
                    parts.append(f"@@ -1,1 +1,1 @@\n{line}\n")
            return "".join(parts)
        if args[:2] == ("issue", "create"):
            return "https://github.com/owner/repo/issues/9"
        return ""

    def fake_agent(_provider: str, prompt: str, **kwargs: Any) -> AgentResult:
        prompts.append(prompt)
        slug = next(s for s in payloads if f"Article {s}.ts" in prompt)
        kwargs["last_message_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["last_message_path"].write_text(json.dumps(payloads[slug]))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.copy_review.gh_json", fake_json)
    monkeypatch.setattr("dev_agents.copy_review.gh", fake_gh)
    monkeypatch.setattr("dev_agents.copy_review.run_agent", fake_agent)
    return project, settings, state, calls, prompts


def _blocking_payload(title: str) -> dict[str, Any]:
    return assessment(
        verdict="changes_required",
        findings=[
            {
                "severity": "blocking",
                "category": "teaching",
                "location": "Worked example",
                "evidence": "The example never resolves.",
                "reader_impact": "A novice cannot follow it.",
                "proposed_fix": "Show the resolved outcome.",
            }
        ],
        issue_title=title,
        issue_body="Acceptance criteria: show the resolved outcome.",
    )


def test_mixed_answer_pr_records_independent_per_answer_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = {
        "invitation": assessment(score=8.5),
        "classless": _blocking_payload("Fix the classless example"),
    }
    project, settings, state, calls, _prompts = _multi_answer_harness(tmp_path, monkeypatch, payloads)
    pr = {
        "number": 10,
        "merge_commit_sha": "mixed123",
        "body": "Fixes #7",
        "html_url": "https://example.test/pr/10",
    }
    assert review_merged_answer("demo", project, settings, state, pr)

    invitation = answer_editorial_status(state, "invitation", "mixed123")
    assert invitation is not None and invitation["editorial_status"] == "clean"
    assert invitation["stale"] is False
    classless = answer_editorial_status(state, "classless", "mixed123")
    assert classless is not None and classless["editorial_status"] == "changes_required"
    # A verdict is tied to its exact revision: a later revision has no verdict yet.
    assert answer_editorial_status(state, "invitation", "later999") is None
    latest = answer_editorial_status(state, "invitation")
    assert latest is not None and latest["stale"] is False

    run_id = f"answer-copy-10-{hashlib.sha256(b'mixed123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None
    assert record.metadata["answers"]["invitation"]["editorial_status"] == "clean"
    assert record.metadata["answers"]["classless"]["editorial_status"] == "changes_required"
    assert sum(call[:2] == ("issue", "create") for call in calls) == 1


def test_copy_fix_verification_is_scoped_to_the_target_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = {
        "scene": assessment(score=8.5),
        "other": _blocking_payload("Fix the other example"),
    }
    project, settings, state, calls, prompts = _multi_answer_harness(tmp_path, monkeypatch, payloads)
    # Originating review of scene.ts produced copy-fix issue #2.
    claim = state.claim_run("answer-copy-review", "originating-run", metadata={})
    assert claim.claimed
    state.complete_run(
        "answer-copy-review",
        "originating-run",
        metadata={
            "issue_url": "https://github.com/owner/repo/issues/2",
            "pages": ["answers/pages/scene.ts"],
            "original_issue": {"number": 7, "body": "Original brief"},
        },
    )
    pr = {
        "number": 4,
        "title": "docs: Correct scene example",
        "head": {"ref": "dev-agents/copy-fix-2"},
        "merge_commit_sha": "correction123",
        "body": "Fixes #2",
        "html_url": "https://example.test/pr/4",
    }
    assert review_merged_answer("demo", project, settings, state, pr)

    scene = answer_editorial_status(state, "scene", "correction123")
    assert scene is not None and scene["editorial_status"] == "clean"
    assert scene["correction_verification"] is True
    # The incidental Answer gets its own first review, never the target's verdict.
    other = answer_editorial_status(state, "other", "correction123")
    assert other is not None and other["editorial_status"] == "changes_required"
    assert other["correction_verification"] is False
    assert sum("targeted verification" in p for p in prompts) == 1
    assert sum(call[:2] == ("issue", "create") for call in calls) == 1

    run_id = f"answer-copy-4-{hashlib.sha256(b'correction123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None
    assert record.metadata["result"] == "correction-verified"


def _seed_originating_review(state: StateRepository) -> None:
    claim = state.claim_run("answer-copy-review", "originating-run", metadata={})
    assert claim.claimed
    state.complete_run(
        "answer-copy-review",
        "originating-run",
        metadata={
            "issue_url": "https://github.com/owner/repo/issues/2",
            "pages": ["answers/pages/scene.ts"],
            "original_issue": {"number": 7, "body": "Original brief"},
        },
    )


def test_two_bounded_copy_fix_cycles_with_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = {"scene": _blocking_payload("Second fix for scene")}
    project, settings, state, calls, prompts = _multi_answer_harness(tmp_path, monkeypatch, payloads)
    _seed_originating_review(state)

    first = {
        "number": 4,
        "title": "docs: Correct scene example",
        "head": {"ref": "dev-agents/copy-fix-2"},
        "merge_commit_sha": "correction123",
        "body": "Fixes #2",
        "html_url": "https://example.test/pr/4",
    }
    assert review_merged_answer("demo", project, settings, state, first)
    scene = answer_editorial_status(state, "scene", "correction123")
    assert scene is not None and scene["editorial_status"] == "changes_required"
    assert scene["correction_attempt"] == 2
    assert scene["result"] == "correction-round-2-issued"
    assert sum(call[:2] == ("issue", "create") for call in calls) == 1
    run_id = f"answer-copy-4-{hashlib.sha256(b'correction123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None and record.metadata["result"] == "correction-round-2-issued"

    # Second correction arrives; verification is clean, so the loop exits.
    payloads["scene"] = assessment(score=9.0)
    second = {
        "number": 6,
        "title": "docs: Second fix for scene",
        "head": {"ref": "dev-agents/copy-fix-9"},
        "merge_commit_sha": "correction456",
        "body": "Fixes #9",
        "html_url": "https://example.test/pr/6",
    }
    assert review_merged_answer("demo", project, settings, state, second)
    scene = answer_editorial_status(state, "scene", "correction456")
    assert scene is not None and scene["editorial_status"] == "clean"
    assert scene["correction_attempt"] == 2
    run_id = f"answer-copy-6-{hashlib.sha256(b'correction456').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None and record.metadata["result"] == "correction-verified"
    assert sum("targeted verification" in p for p in prompts) == 2
    assert sum(call[:2] == ("issue", "create") for call in calls) == 1


def test_second_cycle_exhausted_routes_to_human_without_third_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = {"scene": _blocking_payload("Third fix must not happen")}
    project, settings, state, calls, _prompts = _multi_answer_harness(tmp_path, monkeypatch, payloads)
    _seed_originating_review(state)
    # The correction under review already is cycle 2.
    claim = state.claim_run("answer-editorial", "seed-scene", metadata={})
    assert claim.claimed
    state.complete_run(
        "answer-editorial",
        "seed-scene",
        metadata={
            "slug": "scene",
            "source_revision": "orig123",
            "issue_url": "https://github.com/owner/repo/issues/2",
            "correction_attempt": 2,
            "editorial_status": "changes_required",
        },
    )
    pr = {
        "number": 4,
        "title": "docs: Correct scene example",
        "head": {"ref": "dev-agents/copy-fix-2"},
        "merge_commit_sha": "correction123",
        "body": "Fixes #2",
        "html_url": "https://example.test/pr/4",
    }
    assert review_merged_answer("demo", project, settings, state, pr)
    scene = answer_editorial_status(state, "scene", "correction123")
    assert scene is not None and scene["editorial_status"] == "needs_human_review"
    assert scene["result"] == "correction-needs-human-review"
    assert not any(call[:2] == ("issue", "create") for call in calls)
    run_id = f"answer-copy-4-{hashlib.sha256(b'correction123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None and record.metadata["result"] == "correction-needs-human-review"


def test_copy_fix_merge_exempts_link_only_sibling_from_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads = {
        "scene": assessment(score=8.5),
        "other": _blocking_payload("Must never be reviewed in this PR"),
    }
    hunks = {"other": ['+    "scene",']}
    project, settings, state, calls, prompts = _multi_answer_harness(
        tmp_path, monkeypatch, payloads, hunks
    )
    _seed_originating_review(state)
    pr = {
        "number": 4,
        "title": "docs: Correct scene example",
        "head": {"ref": "dev-agents/copy-fix-2"},
        "merge_commit_sha": "correction123",
        "body": "Fixes #2",
        "html_url": "https://example.test/pr/4",
    }
    assert review_merged_answer("demo", project, settings, state, pr)

    scene = answer_editorial_status(state, "scene", "correction123")
    assert scene is not None and scene["editorial_status"] == "clean"
    other = answer_editorial_status(state, "other", "correction123")
    assert other is not None and other["editorial_status"] == "exempt_link_only"
    assert other["result"] == "exempt-link-only"
    # Only the target was sent to the reviewer; no issue for the sibling.
    assert len(prompts) == 1 and "targeted verification" in prompts[0]
    assert not any(call[:2] == ("issue", "create") for call in calls)
    run_id = f"answer-copy-4-{hashlib.sha256(b'correction123').hexdigest()[:16]}"
    record = state.load_run("answer-copy-review", run_id)
    assert record is not None and record.metadata["result"] == "correction-verified"
    assert record.metadata["answers"]["other"]["editorial_status"] == "exempt_link_only"
