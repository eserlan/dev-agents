"""Findings that keep coming back in one area stop automatic repair (see pr_fixer.recurrence)."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.pr_fixer.audit import AUDIT_LENSES
from dev_agents.pr_fixer.prompts import _review_prompt
from dev_agents.pr_fixer.recurrence import finding_area, recurring_areas, recurring_hits
from dev_agents.pr_fixer.service import PrFixerService
from dev_agents.runtime.agent import AgentResult


def run(head: str, *findings: dict, **metadata) -> SimpleNamespace:
    return SimpleNamespace(metadata={"head_sha": head, "audit_report": {"findings": list(findings)}, **metadata})


def finding(location: str, category: str = "security-privacy") -> dict:
    return {"location": location, "category": category}


def test_a_finding_area_is_its_lens_and_file() -> None:
    assert finding_area(finding("src/a.ts:12-30", "Security and privacy lens")) == ("security-privacy", "src/a.ts")
    assert finding_area(finding("src/a.ts (heading filter)", "correctness")) == ("correctness", "src/a.ts")
    assert finding_area(finding("")) == ("security-privacy", "")


def test_an_area_recurs_once_two_earlier_heads_had_findings_there() -> None:
    runs = [
        run("h3", finding("src/a.ts:5")),  # the head under review does not count
        run("h2", finding("src/a.ts:9"), finding("src/a.ts:40")),  # one head counts once
        run("h2", finding("src/a.ts:9")),  # nor does a retry of the same head
        run("h1", finding("src/a.ts:1"), finding("src/b.ts:1"), finding("src/a.ts:2", "tests")),
        run("h0"),
        SimpleNamespace(metadata={"head_sha": "hx", "audit_report": None}),
    ]
    assert recurring_areas(runs, "h3") == {("security-privacy", "src/a.ts"): 2}
    assert recurring_areas(runs[:3], "h3") == {}
    areas = recurring_areas(runs, "h3")
    assert recurring_hits([finding("src/a.ts:77")], areas) == [("security-privacy", "src/a.ts")]
    assert recurring_hits([finding("src/a.ts:77", "tests"), finding("src/b.ts:1")], areas) == []


def test_the_auditor_is_asked_for_the_root_cause_of_a_recurring_area(tmp_path: Path) -> None:
    prompt = _review_prompt(tmp_path, 7, {}, "staging", [], recurring={("security-privacy", "src/a.ts"): 3})
    assert "Recurring findings" in prompt
    assert "- security-privacy in `src/a.ts`: findings in 3 earlier audits" in prompt
    assert "Recurring findings" not in _review_prompt(tmp_path, 7, {}, "staging", [])
    # A clean verdict cannot carry unverified checks; the prompt says so up front.
    assert "`clean` only when every check is pass or not_applicable" in prompt


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()


def setup_repository(tmp_path: Path) -> tuple[Path, list[str]]:
    """A PR branch with three commits to feature.txt; returns the clone and the commit SHAs."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "staging")
    git(origin, "config", "user.email", "test@example.test")
    git(origin, "config", "user.name", "Test")
    (origin / "base.txt").write_text("base")
    git(origin, "add", ".")
    git(origin, "commit", "-m", "base")
    git(origin, "checkout", "-b", "feature")
    heads = []
    for version in ("one", "two", "three"):
        (origin / "feature.txt").write_text(version)
        git(origin, "add", ".")
        git(origin, "commit", "-m", version)
        heads.append(git(origin, "rev-parse", "HEAD"))
    git(origin, "checkout", "staging")
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    return repo, heads


FINDING = {
    "severity": "high", "confidence": "high", "category": "security-privacy",
    "requirement": "base.txt:1 keeps private data out", "trigger": "Another Markdown variant",
    "introduced_by": "feature.txt:1 filters headings", "location": "feature.txt:1",
    "evidence": "The filter misses the variant", "impact": "Private data is shown",
    "remediation": "Filter on structure, not headings",
}


def audit(verdict: str, findings: list[dict], **check_status: str) -> str:
    return json.dumps({
        "summary": "Changes the feature.", "verdict": verdict, "findings": findings,
        "files": [{"path": "feature.txt", "description": "Filters headings", "review": "Traced the filter"}],
        "categories_checked": sorted(AUDIT_LENSES),
        "checks": [{"category": lens, "evidence": "Traced",
                    "status": check_status.get(lens.replace("-", "_"), "finding" if findings and lens == "security-privacy" else "pass")}
                   for lens in sorted(AUDIT_LENSES)],
        "limitations": [],
    })


def make_service(tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, head: str, **config) -> tuple[PrFixerService, dict, list[tuple[str, str]]]:
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(
        state_path=tmp_path / "state.db", worktree_dir=tmp_path / "worktrees", log_dir=tmp_path / "logs",
        review_claim_window_seconds=0, **config))
    comments: list[tuple[str, str]] = []
    monkeypatch.setattr("dev_agents.pr_fixer._publish_pr_run_comment",
                        lambda _repo, _number, _run_id, phase, body: comments.append((phase, body)) or True)
    meta = {"headRefOid": head, "headRefName": "feature", "state": "OPEN", "baseRefName": "staging",
            "mergeable": "MERGEABLE", "labels": [], "reviews": [], "checks": []}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda *_args: (meta, []))
    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda *_args: "owner/repo")
    return service, meta, comments


def test_a_third_finding_in_a_recurring_area_stops_for_a_person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, (first, second, head) = setup_repository(tmp_path)
    service, meta, comments = make_service(tmp_path, repo, monkeypatch, head)
    # Two earlier heads were each audited with a finding in the same area, then repaired.
    for sha in (first, second):
        run_id = f"pr-review-42-{sha}"
        service.state.claim_run("pr-review", run_id, metadata={"pull_request": 42, "head_sha": sha, "review_round": 0})
        service.state.update_run("pr-review", run_id, metadata={"audit_report": json.loads(audit("findings", [FINDING]))})
        service.state.complete_run("pr-review", run_id)
    calls: list[str] = []
    prompts: list[str] = []

    def agent(_provider: str, prompt: str, **kwargs) -> AgentResult:
        calls.append("auditor" if kwargs.get("read_only") else "fixer")
        prompts.append(prompt)
        kwargs["last_message_path"].write_text(audit("findings", [FINDING]))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.pr_fixer.service.run_agent", agent)
    state = service._collect_feedback({"number": 42})
    assert state["claimed"] and state["review_only"]
    succeeded, report = service._fix(42, "feature", [], review_only=True, meta=meta, run_id=state["run_id"])

    assert not succeeded and calls == ["auditor"]  # no fixer, no claim window
    assert "Recurring findings" in prompts[0]
    assert "feature.txt" in report["review_halted"] and report["review_recurring"]
    findings_comment = dict(comments)["review-findings"]
    assert "will not fix these automatically" in findings_comment and "claim" not in findings_comment.lower()
    events = [event.event for event in service.state.list_run_events("pr-review", state["run_id"])]
    assert "recurring_findings" in events and "fixer_started" not in events

    service._finalize({**state, "number": 42, "report": report})
    assert "Automatic fixing stopped" in dict(comments)["review-halted"]
    assert service.state.get_run("pr-review", state["run_id"]).metadata["review_halted"]


def test_the_fallback_auditor_keeps_the_rejected_codex_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, (*_, head) = setup_repository(tmp_path)
    service, meta, _comments = make_service(tmp_path, repo, monkeypatch, head, fallback_provider="claude")

    def agent(provider: str, _prompt: str, **kwargs) -> AgentResult:
        # Codex calls its report clean while leaving the tests lens unverified: rejected.
        kwargs["last_message_path"].write_text(
            audit("clean", [], tests="unverified") if provider == "codex" else audit("clean", []))
        return AgentResult(0, False)

    monkeypatch.setattr("dev_agents.pr_fixer.service.run_agent", agent)
    state = service._collect_feedback({"number": 42})
    succeeded, _report = service._fix(42, "feature", [], review_only=True, meta=meta, run_id=state["run_id"])

    assert succeeded
    logs = tmp_path / "logs"
    codex_report = json.loads(next(logs.glob("*[0-9].audit.json")).read_text())
    assert any(check["status"] == "unverified" for check in codex_report["checks"])
    assert json.loads(next(logs.glob("*.claude.audit.json")).read_text())["verdict"] == "clean"
    assert service.state.get_run("pr-review", state["run_id"]).metadata["auditor_provider"] == "claude"
