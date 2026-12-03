"""A claim stops review repairs whenever it arrives, not only within the claim window."""

import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.pr_fixer.audit import AUDIT_LENSES
from dev_agents.pr_fixer.service import PrFixerService
from dev_agents.runtime.agent import AgentResult


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()


def setup_repository(tmp_path: Path) -> tuple[Path, Path, str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "staging")
    git(origin, "config", "user.email", "test@example.test")
    git(origin, "config", "user.name", "Test")
    (origin / "base.txt").write_text("base")
    git(origin, "add", ".")
    git(origin, "commit", "-m", "base")
    git(origin, "checkout", "-b", "feature")
    (origin / "feature.txt").write_text("bug")
    git(origin, "add", ".")
    git(origin, "commit", "-m", "feature")
    head = git(origin, "rev-parse", "HEAD")
    git(origin, "checkout", "staging")
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    return origin, repo, head


FINDING = {
    "severity": "high", "confidence": "high", "category": "security-privacy",
    "requirement": "base.txt:1 requires input validation", "trigger": "Invalid input enters the new branch",
    "introduced_by": "feature.txt:1 bypasses validation", "location": "feature.txt:1",
    "evidence": "The new branch bypasses validation", "impact": "Invalid input reaches the sensitive sink",
    "remediation": "Validate before use",
}


def audit_report() -> str:
    return json.dumps({
        "summary": "Changes the feature branch.", "verdict": "findings", "findings": [FINDING],
        "files": [{"path": "feature.txt", "description": "Adds the branch", "review": "Traced the branch"}],
        "categories_checked": sorted(AUDIT_LENSES),
        "checks": [{"category": c, "status": "finding" if c == "security-privacy" else "pass", "evidence": "Traced"}
                   for c in sorted(AUDIT_LENSES)],
        "limitations": [],
    })


@pytest.mark.parametrize("claimed_when", ["fixer_running", "before_fixer"])
def test_a_claim_after_the_window_stops_the_fixer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claimed_when: str,
) -> None:
    origin, repo, head = setup_repository(tmp_path)
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"), PrFixerConfig(
        state_path=tmp_path / "state.db", worktree_dir=tmp_path / "worktrees", log_dir=tmp_path / "logs",
        review_claim_window_seconds=0, fallback_provider="claude"))
    monkeypatch.setattr("dev_agents.pr_fixer.service.CLAIM_POLL_SECONDS", 0.05)
    comments: list[tuple[str, str]] = []
    claim_posted: list[str] = []

    def publish(_repo, _number, _run_id, phase: str, body: str) -> bool:
        comments.append((phase, body))
        if phase == "review-findings" and claimed_when == "before_fixer":
            # Claimed after the window, while the run queued for a worktree slot.
            claim_posted.append(datetime.now(UTC).isoformat())
        return True

    monkeypatch.setattr("dev_agents.pr_fixer._publish_pr_run_comment", publish)
    meta = {"headRefOid": head, "headRefName": "feature", "state": "OPEN", "baseRefName": "staging",
            "mergeable": "MERGEABLE", "labels": [], "reviews": [], "checks": []}
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda *_args: (meta, []))
    monkeypatch.setattr("dev_agents.pr_fixer.repository_slug", lambda *_args: "owner/repo")
    run_id = f"pr-review-42-{head}"

    def pr_comments() -> str:
        if not claim_posted:
            return "[[]]"
        return json.dumps([[{"id": 7, "author_association": "OWNER", "user": {"login": "someone"},
                             "body": f"/dev-agents claim {run_id}", "created_at": claim_posted[0]}]])

    original_run = __import__("dev_agents.pr_fixer", fromlist=["_run"])._run
    monkeypatch.setattr("dev_agents.pr_fixer._run", lambda repo_path, *args, **kwargs: (
        pr_comments() if args[:2] == ("gh", "api") and str(args[-1]).endswith("/comments")
        else "[[]]" if args[:2] == ("gh", "api") else original_run(repo_path, *args, **kwargs)))
    calls: list[str] = []

    def agent(provider: str, _prompt: str, **kwargs) -> AgentResult:
        stage = "auditor" if kwargs.get("read_only") else "fixer"
        calls.append(f"{provider}:{stage}")
        if stage == "auditor":
            kwargs["last_message_path"].write_text(audit_report())
            return AgentResult(0, False)
        # The person claims while the fixer works; the fixer is cut off before it pushes.
        claim_posted.append(datetime.now(UTC).isoformat())
        deadline = time.monotonic() + 10
        while not kwargs["cancel_event"].is_set():
            assert time.monotonic() < deadline, "the claim did not stop the fixer"
            time.sleep(0.01)
        return AgentResult(-15, False)

    monkeypatch.setattr("dev_agents.pr_fixer.service.run_agent", agent)
    state = service._collect_feedback({"number": 42})
    succeeded, report = service._fix(42, "feature", [], review_only=True, meta=meta, run_id=state["run_id"])

    assert not succeeded and report["repair_pending"] and "superseded_by" not in report
    # No fallback auditor or fixer runs after the claim.
    assert calls == (["codex:auditor", "codex:fixer"] if claimed_when == "fixer_running" else ["codex:auditor"])
    assert git(origin, "show", "feature:feature.txt") == "bug"
    record = service.state.get_run("pr-review", run_id)
    assert record.metadata["repair_claim"]["login"] == "someone"
    assert record.metadata["repair_pending"] and record.metadata["repair_opened_at"]
    # The stopped fixer does not use up the repair budget.
    assert record.metadata.get("review_repair_attempts", 0) == 0
    claim_comment = dict(comments)["repair-claimed"]
    assert ("stopped its running fixer" in claim_comment) == (claimed_when == "fixer_running")

    # The run then waits for the claim, and CI or comment fixes hold off too.
    service._finalize({**state, "number": 42, "report": report})
    assert service.state.get_run("pr-review", run_id).status == "waiting"
    assert service._repair_claimed_until(42) is not None
    assert service._collect_feedback({"number": 42})["skip"]
