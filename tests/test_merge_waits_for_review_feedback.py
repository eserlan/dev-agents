"""Auto-merge waits for review feedback that arrives while dev-agents is busy (PR #5421).

Copilot reviewed #5421 while the internal audit ran; its webhooks were dropped because a run
was active, and the clean audit then requested auto-merge with four unhandled threads.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.pr_fixer.github_ops import _pending_copilot_request
from dev_agents.pr_fixer.service import PrFixerService

COPILOT = {"login": "copilot-pull-request-reviewer"}


def make_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys: list[str], **meta: Any) -> tuple[PrFixerService, list[tuple[str, ...]], list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"),
                             PrFixerConfig(state_path=tmp_path / "state.db", auto_merge=True))
    metadata = {
        "baseRefName": "staging", "isDraft": False, "labels": [], "headRefOid": "abc123", "state": "OPEN",
        "mergeable": "MERGEABLE", "reviewDecision": "", "autoMergeRequest": None,
        # Copilot reviewed this head, so no internal review is required for the merge.
        "reviews": [{"author": COPILOT, "state": "COMMENTED", "commit": {"oid": "abc123"}}],
        "checks": [{"name": "tests", "state": "SUCCESS", "bucket": "pass"}], **meta,
    }
    monkeypatch.setattr("dev_agents.pr_fixer._feedback", lambda _repo, _number: (metadata, keys))
    commands: list[tuple[str, ...]] = []

    def fake_run(_repo: Path, *args: str, **_kwargs: Any) -> str:
        commands.append(args)
        return '{"state":"OPEN","autoMergeRequest":{"enabledAt":"now"}}' if args[:3] == ("gh", "pr", "view") else ""

    monkeypatch.setattr("dev_agents.pr_fixer._run", fake_run)
    resumes: list[str] = []
    monkeypatch.setattr(service, "_schedule_resume", lambda _number, _delay, reason: resumes.append(reason))
    return service, commands, resumes


MERGE = ("gh", "pr", "merge", "42", "--auto", "--squash")


def test_unhandled_review_threads_hold_auto_merge_until_the_fixer_takes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, commands, _ = make_service(tmp_path, monkeypatch, ["comment:1", "comment:2"])
    service._ensure_auto_merge(42)
    assert MERGE not in commands
    # Handled threads may stay open; they no longer hold the merge.
    service.state.mark_feedback_processed("pr-fixer", "42", ["comment:1", "comment:2"])
    service._ensure_auto_merge(42)
    assert MERGE in commands


@pytest.mark.parametrize(("minutes_ago", "merges"), [(5, False), (31, True)])
def test_a_requested_copilot_review_holds_auto_merge_for_up_to_30_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minutes_ago: int, merges: bool,
) -> None:
    requested = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat().replace("+00:00", "Z")
    service, commands, resumes = make_service(tmp_path, monkeypatch, [], reviews=[],
                                              copilotReviewRequestedAt=requested)
    service.state.claim_run("pr-review", "pr-review-42-abc123", metadata={"pull_request": 42})
    service.state.complete_run("pr-review", "pr-review-42-abc123")
    service._ensure_auto_merge(42)
    assert (MERGE in commands) == merges
    assert resumes == ([] if merges else ["copilot-review"])


def test_a_pending_copilot_request_is_read_from_the_pull_request() -> None:
    pending = {
        "reviewRequests": {"nodes": [{"requestedReviewer": COPILOT}]},
        "timelineItems": {"nodes": [{"createdAt": "2026-12-01T14:00:00Z", "requestedReviewer": COPILOT},
                                    {"createdAt": "2026-12-01T15:48:31Z", "requestedReviewer": COPILOT},
                                    {"createdAt": "2026-12-01T16:00:00Z", "requestedReviewer": {"login": "someone"}}]},
    }
    assert _pending_copilot_request(pending) == "2026-12-01T15:48:31Z"
    # Once Copilot reviewed (or no quota, so no request), nothing is pending.
    assert _pending_copilot_request({**pending, "reviewRequests": {"nodes": []}}) is None
    assert _pending_copilot_request({}) is None


def test_feedback_during_a_run_queues_a_rerun_before_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"),
                             PrFixerConfig(state_path=tmp_path / "state.db"))
    order: list[str] = []
    review_arrived = Event()

    def invoke(_state: dict[str, Any]) -> dict[str, Any]:
        order.append("run")
        if len(order) == 1:
            # A Copilot review webhook lands while the first run is busy.
            assert service.handle(42) is False
            review_arrived.set()
        return {"started": False}

    monkeypatch.setattr(service, "workflow", type("W", (), {"invoke": staticmethod(invoke)})())
    monkeypatch.setattr(service, "_ensure_auto_merge", lambda _number: order.append("merge-check"))
    service.handle(42)
    assert review_arrived.is_set()
    assert order == ["run", "run", "merge-check"]


def test_a_copilot_review_of_an_earlier_commit_still_needs_an_internal_review_of_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # PR #5422: Copilot reviewed the first commit; the fix for its comments merged unreviewed.
    service, commands, _ = make_service(
        tmp_path, monkeypatch, [], reviews=[{"author": COPILOT, "state": "COMMENTED", "commit": {"oid": "older"}}])
    service._ensure_auto_merge(42)
    assert MERGE not in commands
    assert "reason=internal-review-required" in capsys.readouterr().out
    service.state.claim_run("pr-review", "pr-review-42-abc123", metadata={"pull_request": 42})
    service.state.complete_run("pr-review", "pr-review-42-abc123")
    service._ensure_auto_merge(42)
    assert MERGE in commands


def test_why_a_pr_is_not_eligible_for_auto_merge_is_logged_once_per_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    checks = [{"name": "Select Validation Scope", "state": "IN_PROGRESS", "bucket": "pending"}]
    service, commands, _ = make_service(tmp_path, monkeypatch, [], checks=checks)

    def logged() -> list[str]:
        captured = capsys.readouterr()
        return [line for line in (captured.out + captured.err).splitlines() if "auto-merge-not-eligible" in line]

    service._ensure_auto_merge(42)
    assert logged() == ["[dev-agents] auto-merge-not-eligible pr=42 reason='pending-checks=Select Validation Scope'"]
    service._ensure_auto_merge(42)
    assert logged() == []
    checks[0].update(state="FAILURE", bucket="fail")
    service._ensure_auto_merge(42)
    assert logged() == ["[dev-agents] auto-merge-not-eligible pr=42 reason='failing-checks=Select Validation Scope'"]
    assert MERGE not in commands
