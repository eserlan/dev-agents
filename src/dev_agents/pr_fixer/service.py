"""The per-PR LangGraph state machine: feedback collection, remediation, finalize.

Calls to ``_run``, ``_feedback``, ``_publish_pr_run_comment``, ``repository_slug``, and
``Thread`` route through the ``dev_agents.pr_fixer`` package object (``_pkg``) rather than
a plain local import -- see the module docstring in ``github_ops.py`` for why: tests
monkeypatch these by their dotted path on the package, which only affects lookups made
through the package object at call time.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

import dev_agents.pr_fixer as _pkg
from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.runtime import (
    StateRepository,
    isolated_worktree,
    legacy_json_path,
    repo_git_lock,
    run_agent,
)
from dev_agents.runtime.agent import CODEX_MODEL, AgentResult
from dev_agents.runtime.quota import format_quota_exhaustion, quota_blocked_until

from ._shared import MAX_INTERNAL_REVIEW_ROUNDS, PR_FIX_PROVIDER, _log
from .audit import (
    audit_json_schema,
    audit_telemetry,
    compare_reference_comments,
    parse_audit_report,
)
from .claims import repair_claim
from .comments import (
    _auto_pause_body,
    _external_agent_pause_body,
    _feedback_items_markdown,
    _fix_summary_body,
    _publish_fix_summary,
    _review_completed_body,
    _review_findings_body,
    _review_fixes_started_body,
    _review_progress_body,
    _review_started_body,
)
from .github_ops import (
    _agent_report,
    _external_agent_commit,
    _has_copilot_review,
    _infrastructure_failures,
    _is_issue_fix_pr,
    _review_is_due,
)
from .incremental import changed_since
from .local_state import _load_state, _state_path
from .prompts import _prompt, _review_fix_prompt, _review_prompt, _review_skill
from .recurrence import describe_areas, recurring_areas, recurring_hits


class _ProviderPassState(TypedDict, total=False):
    """One provider pass of a PR fix or review run (see PrFixerService._fix)."""

    providers: list[str]
    index: int
    provider: str
    # The fallback provider was skipped: Codex touched the worktree, timed out, or the
    # branch was superseded.
    skipped: bool
    model: str | None
    effort: str | None
    # The auditor's effort when it differs from the fixer's (see _review_provider_options).
    review_effort: str | None
    prompt: str
    deadline: float
    audit: Any
    resuming: bool
    before_head: str
    # Set by the step that ends the pass; verify then decides whether it is accepted.
    result: AgentResult | None
    accepted: str
    review_only: bool
    # The PR's repair budget, counted across all runs and heads in the state database.
    repairs_used: int


#: Nodes of one provider pass, in order. "auditor" and "fixer" match the event node names
#: review runs have always recorded, so the flow report can light them up.
PROVIDER_PASS_NODES = ("start_provider", "auditor", "repair_gate", "fixer", "verify")
#: Fixer starts allowed per PR across all review runs and heads.
MAX_REVIEW_REPAIRS = 2
#: How long auto-merge waits for a requested Copilot review before merging without it.
COPILOT_REVIEW_WAIT_SECONDS = 1800.0
#: How often a running review fixer checks the PR for a repair claim.
CLAIM_POLL_SECONDS = 30.0


def _after_start(state: _ProviderPassState) -> str:
    if state.get("skipped"):
        return "verify"
    return "auditor" if state.get("review_only") else "fixer"


def _ends_pass(next_node: str) -> Callable[[_ProviderPassState], str]:
    # A step that set a result ended the pass early; verify decides what it means.
    return lambda state: "verify" if state.get("result") is not None else next_node


def _after_verify(state: _ProviderPassState) -> str:
    if state.get("accepted") or state.get("index", 0) >= len(state["providers"]):
        return END
    return "start_provider"


def build_provider_pass(nodes: Mapping[str, Any]) -> Any:
    """Compile one provider pass of a PR fix or review run from its node functions.

    start_provider -> [auditor -> repair_gate] -> fixer -> verify, and verify back to
    start_provider for the fallback provider. Review runs take the auditor path. The flow
    report builds the same graph with stub nodes to draw it.
    """
    graph = StateGraph(_ProviderPassState)
    for name in PROVIDER_PASS_NODES:
        graph.add_node(name, nodes[name])
    graph.add_edge(START, "start_provider")
    graph.add_conditional_edges("start_provider", _after_start, ["auditor", "fixer", "verify"])
    graph.add_conditional_edges("auditor", _ends_pass("repair_gate"), ["repair_gate", "verify"])
    graph.add_conditional_edges("repair_gate", _ends_pass("fixer"), ["fixer", "verify"])
    graph.add_edge("fixer", "verify")
    graph.add_conditional_edges("verify", _after_verify, ["start_provider", END])
    return graph.compile()


def _interrupted_audit(previous: Any, head_sha: str, review_round: int | None) -> dict[str, Any]:
    """The finished audit of a review run that a daemon restart cut off, to resume from.

    Only a run marked interrupted at startup (its worker process was gone) qualifies, and only
    when its audit completed for this same head and review round. Everything after the audit
    (repair gate, fixer, verify) runs again; the audit, the slow read-only step, does not.
    """
    if previous is None or previous.status != "failed" or not previous.metadata.get("interrupted"):
        return {}
    report = previous.metadata.get("audit_report")
    telemetry = previous.metadata.get("audit_telemetry") or {}
    if (
        not report
        or telemetry.get("verdict") in {None, "failed"}
        or telemetry.get("reviewed_head_sha") != head_sha
        or telemetry.get("review_round") != (review_round or 0)
    ):
        return {}
    resumed = {"audit_report": report, "audit_telemetry": telemetry, "resume_interrupted_audit": True,
               "auditor_provider": previous.metadata.get("auditor_provider")}
    # A fixer the restart cut off still counts against the PR's repair budget.
    if "review_repair_attempts" in previous.metadata:
        resumed["review_repair_attempts"] = previous.metadata["review_repair_attempts"]
    return resumed


def _review_repairs_used(runs: list[Any], number: int, current_run_id: str | None) -> int:
    """Writer starts that count against a PR's review repair budget.

    Repairs count across every head and chain, including failed attempts, so bot pushes and
    retries cannot reset the budget. A halt is the exception: only a person's own push lifts it
    (see _review_plan), and that push opens a fresh budget. Repairs before the latest halt are
    therefore not counted. Timestamps have one-second resolution, so a run started in the same
    second as the halt still counts, which can only make the budget stricter.
    """
    runs = [run for run in runs if run.metadata.get("pull_request") == number]
    halts = [
        run.started_at or ""
        for run in runs
        if run.metadata.get("review_halted") and run.run_id != current_run_id
    ]
    since = max(halts, default="")
    return sum(
        int(run.metadata.get("review_repair_attempts", bool(run.metadata.get("review_fix_pushed"))))
        for run in runs
        if (run.started_at or "") >= since
        and not (run.metadata.get("review_halted") and run.run_id != current_run_id)
    )


class PrFixerRunState(TypedDict, total=False):
    """State carried through one webhook/reconciliation PR-fix run."""

    number: int
    meta: dict[str, Any]
    keys: list[str]
    handled: list[str]
    unseen: list[str]
    state_path: Path
    run_id: str
    attempt: int
    claimed: bool
    skip: bool
    fixed: bool
    started: bool
    review_only: bool
    workflow: str
    report: dict[str, Any]
    report_url: str | None
    review_round: int
    review_scope: str
    review_chain_id: str
    review_parent_run_id: str | None
    review_parent_sha: str | None
    review_prior_report: dict[str, Any] | None


def _review_verdict(metadata: dict[str, Any]) -> str | None:
    """The verdict of a review run's structured report, or None if there is no valid report."""
    report = metadata.get("review_report")
    if metadata.get("review_report_valid") is True and isinstance(report, dict):
        verdict = report.get("verdict")
        return str(verdict) if verdict else None
    return None


def _review_report_has_fixes(report: dict[str, Any]) -> bool:
    """Whether the structured review report says the agent made concrete fixes."""
    review_report = report.get("review_report")
    fixes = review_report.get("fixes") if isinstance(review_report, dict) else None
    return report.get("report_valid") is True and isinstance(fixes, list) and bool(fixes)


def _round_ended_chain(metadata: dict[str, Any]) -> bool:
    """Whether the review round recorded in ``metadata`` leaves nothing further to verify.

    Round 0 (the full review) never ends the chain itself: a fix pushed there is verified by a
    targeted round. A targeted round ends the chain when it is the last allowed round, or when it
    pushed nothing or came back ``clean``. Otherwise it pushed a fix that no review has seen, so
    one more targeted round follows, bounded by MAX_INTERNAL_REVIEW_ROUNDS.
    """
    try:
        review_round = int(metadata.get("review_round", 0))
    except (TypeError, ValueError):
        review_round = 0
    if review_round <= 0:
        return False
    if review_round >= MAX_INTERNAL_REVIEW_ROUNDS - 1:
        return True
    return not (metadata.get("review_fix_pushed") and _review_verdict(metadata) != "clean")


class PrFixerService:
    def __init__(self, project_name: str, project: ProjectConfig, config: PrFixerConfig):
        self.project_name, self.project, self.config = project_name, project, config
        self.state = StateRepository(
            _state_path(config, project_name), project_name, project.repo
        )
        self.active: set[int] = set()
        self.rerun_requested: set[int] = set()
        #: The last reason each PR was not eligible for auto-merge, so a repeat is not logged again.
        self.merge_blockers: dict[int, str] = {}
        self.cancel_events: dict[int, Event] = {}
        self.active_heads: dict[int, str] = {}
        self.active_worktrees: dict[int, Path] = {}
        # Monotonic due time of the pending resume timer per PR (see _schedule_resume).
        self.resume_due: dict[int, float] = {}
        self.lock = Lock()
        self.workflow = self._build_workflow()

    def _is_own_push(self, number: int, head_sha: str) -> bool:
        """Whether ``head_sha`` was committed in the active run's own worktree.

        The agent commits before it pushes, so its pushed head is HEAD or an ancestor of HEAD
        in that worktree. A head pushed by anyone else is absent there unless the agent
        fetched and merged it, in which case its result already includes that push.
        """
        worktree = self.active_worktrees.get(number)
        if worktree is None:
            return False
        try:
            _pkg._run(worktree, "git", "merge-base", "--is-ancestor", head_sha, "HEAD")
        except RuntimeError:
            return False
        return True

    def handle(self, number: int, *, new_head_sha: str | None = None) -> bool:
        with self.lock:
            if number in self.active:
                # Feedback that arrives mid-run (a Copilot review, say) is collected by a rerun
                # once this run ends, before the loop below considers auto-merge.
                self.rerun_requested.add(number)
                if new_head_sha and new_head_sha != self.active_heads.get(number):
                    if self._is_own_push(number, new_head_sha):
                        # The running fixer pushed this head itself. Cancelling it here would
                        # kill it before it reports its fixes, and the finalizer would then
                        # mistake its own commit for a concurrent push. Let it finish; the
                        # queued rerun starts the targeted post-fix verification.
                        self.active_heads[number] = new_head_sha
                        _log(
                            f"head-advanced pr={number} new_head={new_head_sha[:12]}; "
                            "pushed by the active fixer, verifying after it finishes"
                        )
                    else:
                        self.cancel_events[number].set()
                        _log(
                            f"head-advanced pr={number} new_head={new_head_sha[:12]}; "
                            "cancelling stale run and queuing latest head"
                        )
                return False
            self.active.add(number)
            self.cancel_events[number] = Event()
        try:
            started = False
            while True:
                result = self.workflow.invoke({"number": number})
                started = bool(result.get("started", False)) or started
                with self.lock:
                    if number in self.rerun_requested:
                        self.rerun_requested.discard(number)
                        self.cancel_events[number] = Event()
                        self.active_heads.pop(number, None)
                        _log(f"rerunning pr={number} against latest head")
                        continue
                # Merge readiness is deliberately independent from the feedback
                # run claim. A no-op run can be completed while checks are still
                # being created; a later check_run.completed event must still
                # be able to request auto-merge for the same PR head.
                self._ensure_auto_merge(number)
                with self.lock:
                    if number in self.rerun_requested:
                        self.rerun_requested.discard(number)
                        self.cancel_events[number] = Event()
                        self.active_heads.pop(number, None)
                        _log(f"rerunning pr={number} against latest head")
                        continue
                    self.active.discard(number)
                    self.cancel_events.pop(number, None)
                    self.active_heads.pop(number, None)
                    break
            return started
        finally:
            with self.lock:
                self.active.discard(number)
                self.rerun_requested.discard(number)
                self.cancel_events.pop(number, None)
                self.active_heads.pop(number, None)
            from dev_agents.visualize import schedule_report_refresh

            schedule_report_refresh(self.project_name, self.project)

    def _schedule_resume(self, number: int, delay: float, reason: str) -> None:
        """Re-handle ``number`` once a known wait (claim window, claim, quota block) ends.

        No webhook marks the end of these waits, so without a timer the PR would sit until the
        next reconcile pass. One pending timer per PR is enough: an earlier one re-checks the
        wait when it fires and schedules again if it is still on. Reconcile still covers restarts.
        """
        delay = max(1.0, delay)
        due = time.monotonic() + delay
        with self.lock:
            pending = self.resume_due.get(number)
            if pending is not None and time.monotonic() < pending <= due:
                return
            self.resume_due[number] = due

        def fire() -> None:
            with self.lock:
                if self.resume_due.get(number) == due:
                    del self.resume_due[number]
            self._handle_reconciled(number)

        timer = _pkg.Timer(delay, fire)
        timer.daemon = True
        timer.start()
        _log(f"resume-scheduled pr={number} delay={int(delay)}s reason={reason}")

    def _repair_claimed_until(self, number: int) -> float | None:
        """When the latest open claim on this PR's review repairs ends, if one is open.

        Covers both an explicit claim and the claim window before one can arrive. A claim
        holds the whole branch, so it applies whichever head the claimed review was for.
        """
        now = time.time()
        ends = []
        for run in self.state.list_runs("pr-review", limit=20, pull_request=number):
            pending = run.metadata
            if not pending.get("repair_pending") or "repair_opened_at" not in pending:
                continue
            claim = pending.get("repair_claim")
            ends.append(
                float(claim["expires_at"])
                if isinstance(claim, dict)
                else float(pending["repair_opened_at"]) + self.config.review_claim_window_seconds
            )
        latest = max(ends, default=None)
        return latest if latest is not None and latest > now else None

    def _find_repair_claim(self, number: int, run_id: str, opened_at: float) -> dict[str, Any] | None:
        """A trusted ``/dev-agents claim <run_id>`` posted since the findings, if any (raises on API errors)."""
        slug = _pkg.repository_slug(self.project.repo)
        pages = json.loads(_pkg._run(self.project.repo, "gh", "api", "--paginate",
                                     "--slurp", f"repos/{slug}/issues/{number}/comments"))
        return repair_claim([c for page in pages for c in page], run_id, opened_at)

    def _poll_repair_claim(self, number: int, run_id: str | None, claim_since: list[float]) -> dict[str, Any] | None:
        """A new claim on this review run, or None when there is none or GitHub cannot say.

        A run gets one claim: once it expired without a push the fixer resumes, and neither
        that claim nor a repeat of it stops the fixer again.
        """
        if not run_id or not claim_since:
            return None
        current = self.state.get_run("pr-review", run_id)
        if current is not None and current.metadata.get("repair_claim"):
            return None
        try:
            return self._find_repair_claim(number, run_id, claim_since[-1])
        except (RuntimeError, ValueError, TypeError) as error:
            _log(f"claim-check-failed pr={number} error={error}")
            return None

    def _record_repair_claim(self, number: int, run_id: str, claim: dict[str, Any], *,
                             fixer_stopped: bool = False, opened_at: float | None = None) -> None:
        """Hold the review repair for whoever claimed it; its fixer resumes once the claim expires.

        A claim that arrives after the fixer started stops that fixer (see PrFixerService._fix),
        so the run goes back to waiting exactly as if the claim had come within the window.
        """
        metadata: dict[str, Any] = {"repair_claim": claim}
        if opened_at is not None:
            metadata.update(repair_pending=True, repair_opened_at=opened_at)
        self.state.update_run("pr-review", run_id, metadata=metadata)
        self.state.record_event("pr-review", run_id, "fixer", "repair_claimed",
                                metadata={**claim, "fixer_stopped": fixer_stopped})
        _log(f"repair-claimed pr={number} by={claim.get('login')} fixer_stopped={fixer_stopped}")
        stopped = "Dev-agents stopped its running fixer. " if fixer_stopped else ""
        _pkg._publish_pr_run_comment(
            self.project.repo, number, run_id, "repair-claimed",
            f"### 🤖 Repair claimed by {claim.get('login')}\n\n"
            f"{stopped}Dev-agents will wait for a push. If none arrives within 30 minutes of "
            "the claim, its fixer will resume.\n",
        )

    def _build_workflow(self) -> Any:
        graph = StateGraph(PrFixerRunState)
        graph.add_node("collect_feedback", self._collect_feedback)
        graph.add_node("remediate", self._remediate)
        graph.add_node("finalize", self._finalize)
        graph.add_edge(START, "collect_feedback")
        graph.add_edge("collect_feedback", "remediate")
        graph.add_edge("remediate", "finalize")
        graph.add_edge("finalize", END)
        return graph.compile()

    def _fix_paused(self, meta: dict[str, Any] | None) -> bool:
        """Whether the PR carries the label that allows reviews but no fixes."""
        label = self.config.fix_pause_label.strip().lower()
        return bool(label) and any(
            str(item.get("name", "")).lower() == label
            for item in (meta or {}).get("labels") or []
            if isinstance(item, dict)
        )

    def _hold_label(self, meta: dict[str, Any] | None) -> str | None:
        """The hold label on the PR or on an issue it closes, if any."""
        held = {label.strip().lower() for label in self.config.hold_labels if label.strip()}
        present = [
            str(item.get("name", ""))
            for item in (meta or {}).get("labels") or []
            if isinstance(item, dict)
        ] + [str(name) for name in (meta or {}).get("closingIssueLabels") or []]
        return next((name for name in present if name.lower() in held), None)

    def _human_authored_head(self, meta: dict[str, Any]) -> bool:
        """Whether the PR head's latest commit was written only by people, not agents."""
        commits = meta.get("commits")
        latest = commits[-1] if isinstance(commits, list) and commits else None
        authors = latest.get("authors") if isinstance(latest, dict) else None
        if not isinstance(authors, list) or not authors:
            return False
        agents = {
            login.strip().lower()
            for login in (*self.config.external_agent_logins, *self.config.review_handoff_logins)
            if login.strip()
        }
        logins = [
            str(author.get("login") or "").strip().lower()
            for author in authors
            if isinstance(author, dict)
        ]
        return bool(logins) and all(
            login and login not in agents and not login.endswith("[bot]") for login in logins
        )

    def _repo_slug(self) -> str | None:
        """owner/name for code links, or None so a lookup failure only drops the links."""
        try:
            return _pkg.repository_slug(self.project.repo)
        except RuntimeError as error:
            _log(f"repo-slug-failed error={error}")
            return None

    def _agent_identity(self, report: dict[str, Any] | None = None) -> dict[str, Any]:
        """The model and effort that ran (or will run) the agent, for naming it in comments.

        A run's report records the fallback model when Codex could not do the work.
        """
        if report and report.get("agent_model"):
            return {"model": report["agent_model"], "effort": report.get("agent_effort")}
        for provider in self._providers():
            if quota_blocked_until(provider) is None:
                model, effort = self._provider_options(provider)
                default_model = CODEX_MODEL if provider == PR_FIX_PROVIDER else provider
                return {"model": model or default_model, "effort": effort}
        return {"model": self.config.model or CODEX_MODEL, "effort": self.config.reasoning_effort}

    def _review_pass_name(self) -> str:
        """Name of the project-specific review pass: its skill directory, e.g. codex-review."""
        skill_path, _ = _review_skill(self.project.repo, self.config.review_skill)
        return Path(skill_path).parent.name

    def _providers(self) -> list[str]:
        return [
            PR_FIX_PROVIDER,
            *(
                entry.provider
                for entry in self.config.resolved_fallbacks()
                if entry.provider != PR_FIX_PROVIDER
            ),
        ]

    def _provider_options(self, provider: str) -> tuple[str | None, str | None]:
        """Model and reasoning effort for one of `_providers()`."""
        if provider == PR_FIX_PROVIDER:
            return self.config.model, self.config.reasoning_effort
        for entry in self.config.resolved_fallbacks():
            if entry.provider == provider:
                return entry.model, entry.reasoning_effort
        return self.config.fallback_model, self.config.fallback_reasoning_effort

    def _review_provider_options(
        self, provider: str, changed_lines: int = 0
    ) -> tuple[str | None, str | None]:
        """Model and reasoning effort for the read-only auditor of one of `_providers()`."""
        model, effort = self._provider_options(provider)
        if provider == PR_FIX_PROVIDER:
            large = self.config.review_large_pr_lines
            if large and changed_lines >= large and self.config.review_large_pr_reasoning_effort:
                return model, self.config.review_large_pr_reasoning_effort
            return model, self.config.review_reasoning_effort or effort
        for entry in self.config.resolved_fallbacks():
            if entry.provider == provider:
                return model, entry.review_reasoning_effort or effort
        return model, self.config.review_fallback_reasoning_effort or effort

    def _quota_blocked_until(self) -> Any:
        """The earliest reset time while every provider is over its usage limit, else None."""
        blocked = [quota_blocked_until(provider) for provider in self._providers()]
        if any(until is None for until in blocked):
            return None
        return min(blocked)

    def _review_plan(
        self, number: int, head_sha: str, *, human_head: bool = False
    ) -> dict[str, Any] | None:
        """Select one initial review or the single follow-up allowed for a fixed head.

        A halt needs human adjudication. It holds for every head until a person pushes a
        new commit of their own; agent pushes, including this workflow's own repairs, never
        lift it.
        """
        runs = [
            run
            for run in self.state.list_runs("pr-review", limit=None, pull_request=number)
            if run.metadata.get("pull_request") == number
        ]
        fresh_plan = {
            "round": 0,
            "scope": "full",
            "chain_id": f"pr-review-{number}-{head_sha}",
            "parent_run_id": None,
            "parent_sha": None,
            "prior_report": None,
        }
        if not runs:
            return fresh_plan

        halted = [run for run in runs if run.metadata.get("review_halted")]
        if halted:
            own = {sha for run in halted for sha in run.metadata.get("own_commits") or []}
            halted_heads = {str(run.metadata.get("head_sha", "")) for run in halted}
            if head_sha in halted_heads or head_sha in own or not human_head:
                return None
            if str(runs[0].metadata.get("head_sha", "")) != head_sha:
                # A pause:fix halt only withheld the repair; nothing about the PR's approach was
                # in question, so a person's next push is scoped like any repeat audit.
                if runs[0].metadata.get("review_fix_paused"):
                    return self._initial_review_plan(number, head_sha, runs)
                return fresh_plan
        latest = runs[0]
        metadata = latest.metadata
        try:
            review_round = int(metadata.get("review_round", 0))
        except (TypeError, ValueError):
            review_round = 0
        latest_head = str(metadata.get("head_sha", ""))
        chain_id = str(metadata.get("review_chain_id") or latest.run_id)

        # The recorded exhausted head only counts when that round really ended the chain: a
        # targeted round that pushed a non-clean fix leaves that head unverified (this is what
        # left PR #339 waiting forever for a review that could never come).
        if metadata.get("review_exhausted_head_sha") == head_sha and _round_ended_chain(metadata):
            return None

        # Older completed targeted reviews did not persist an exhausted head when
        # they found no new defect. Treat that completed round as exhausted too,
        # so reconciliation cannot restart the same review indefinitely.
        if (
            latest.status == "completed"
            and review_round >= 1
            and latest_head == head_sha
            and _round_ended_chain(metadata)
        ):
            return None

        if metadata.get("review_fix_pushed") and not _round_ended_chain(metadata):
            return {
                "round": review_round + 1,
                "scope": "targeted-post-fix",
                "chain_id": chain_id,
                "parent_run_id": latest.run_id,
                "parent_sha": str(metadata.get("reviewed_head_sha") or latest_head),
                "prior_report": metadata.get("review_report"),
            }

        if review_round >= MAX_INTERNAL_REVIEW_ROUNDS - 1:
            if latest_head == head_sha:
                return {
                    "round": review_round,
                    "scope": "targeted-post-fix",
                    "chain_id": chain_id,
                    "parent_run_id": metadata.get("review_parent_run_id"),
                    "parent_sha": metadata.get("review_parent_sha"),
                    "prior_report": metadata.get("review_prior_report"),
                }
            return self._initial_review_plan(number, head_sha, runs)

        return self._initial_review_plan(number, head_sha, runs)

    @staticmethod
    def _initial_review_plan(number: int, head_sha: str, runs: list[Any]) -> dict[str, Any]:
        """A round-0 audit of ``head_sha``, scoped by the latest round-0 audit of an earlier head.

        The scope is only provisional: the review falls back to a full audit when the earlier
        head is unavailable or too much of the PR changed since (see ``incremental``).
        """
        plan: dict[str, Any] = {
            "round": 0,
            "scope": "full",
            "chain_id": f"pr-review-{number}-{head_sha}",
            "parent_run_id": None,
            "parent_sha": None,
            "prior_report": None,
        }
        for run in runs:
            metadata = run.metadata
            report = metadata.get("audit_report")
            prior_head = str(metadata.get("head_sha") or "")
            if (
                metadata.get("review_round") == 0
                and isinstance(report, dict)
                and report.get("verdict") in {"clean", "findings"}
                and prior_head
                and prior_head != head_sha
            ):
                plan.update(scope="incremental", parent_run_id=run.run_id, parent_sha=prior_head,
                            prior_report=report)
                break
        return plan

    def _finish_superseded_review(
        self, state: PrFixerRunState, new_sha: str
    ) -> dict[str, bool]:
        """Close a review cleanly when an unreported external commit advanced the PR."""
        number = state["number"]
        workflow = state.get("workflow", "pr-fixer")
        old_sha = str(state.get("meta", {}).get("headRefOid", ""))
        metadata = {"reviewed_head_sha": old_sha, "superseded_by": new_sha}
        self.state.record_event(
            workflow,
            state["run_id"],
            "finalize",
            "review_superseded",
            metadata=metadata,
        )
        self.state.complete_run(
            workflow,
            state["run_id"],
            status="failed",
            error="superseded by a concurrent push to the same branch",
            metadata=metadata,
        )
        _pkg._publish_pr_run_comment(
            self.project.repo,
            number,
            state["run_id"],
            "review-final",
            _review_completed_body(
                number,
                state["run_id"],
                state.get("report", {}),
                state.get("report_url"),
                int(state.get("review_round", 0)),
                old_sha,
                new_sha,
                fix_pushed=False,
                superseded_by=new_sha,
                **self._agent_identity(state.get("report")),
            ),
        )
        _log(f"review-superseded pr={number} original_head={old_sha} new_head={new_sha}")
        return {"started": False}

    def _track_audit_comparison(self, number: int, meta: dict[str, Any]) -> None:
        """Compare later Copilot feedback with persisted independent audits of the same SHA."""
        author = meta.get("author")
        author_login = author.get("login") if isinstance(author, dict) else None
        human_reviewers = {
            str(review.get("author", {}).get("login", "")) for review in meta.get("reviews", [])
            if isinstance(review, dict) and isinstance(review.get("author"), dict)
            and review["author"].get("login")
            and str(review.get("state", "")).upper() not in {"PENDING", "DISMISSED"}
            and "copilot" not in str(review["author"].get("login", "")).lower()
            and not str(review["author"].get("login", "")).lower().endswith("[bot]")
            and review["author"].get("login") != author_login
        }
        if (not _has_copilot_review(meta) and not human_reviewers) or not self.project.github:
            return
        runs = [run for run in self.state.list_runs("pr-review", limit=200)
                if run.metadata.get("pull_request") == number and run.metadata.get("audit_report")]
        if not runs:
            return
        try:
            pages = json.loads(_pkg._run(
                self.project.repo, "gh", "api",
                f"repos/{self.project.github}/pulls/{number}/comments", "--paginate", "--slurp",
            ))
            comments = [comment for page in pages for comment in page if isinstance(comment, dict)]
        except (RuntimeError, ValueError, TypeError) as error:
            _log(f"audit-comparison-deferred pr={number} error={error}")
            return
        for run in runs:
            comparison = compare_reference_comments(
                run.metadata["audit_report"], comments, str(run.metadata.get("head_sha", "")),
            )
            previous = run.metadata.get("audit_telemetry", {})
            human_comparison = compare_reference_comments(
                run.metadata["audit_report"], comments, str(run.metadata.get("head_sha", "")),
                human_reviewers=human_reviewers,
            )
            if previous.get("copilot_overlap") == comparison and previous.get("human_overlap") == human_comparison:
                continue
            telemetry = {**previous, "copilot_overlap": comparison, "human_overlap": human_comparison}
            self.state.update_run("pr-review", run.run_id, metadata={"audit_telemetry": telemetry})
            self.state.record_event("pr-review", run.run_id, "review_quality", "reference_compared", metadata={"copilot": comparison, "human": human_comparison})
            _log(f"audit-comparison pr={number} run_id={run.run_id} {json.dumps(comparison, sort_keys=True)}")

    def _collect_feedback(self, state: PrFixerRunState) -> dict[str, Any]:
        number = state["number"]
        meta, keys = _pkg._feedback(self.project.repo, number)
        infrastructure = _infrastructure_failures(meta, keys, self.config.infrastructure_failure_patterns)
        if infrastructure:
            # Nothing in the PR can fix these, so they neither start a fix nor block a review.
            keys = [key for key in keys if key not in infrastructure]
            new = self.state.unprocessed_feedback("pr-fixer", str(number), list(infrastructure))
            for key in new:
                _log(f"infrastructure-failure-ignored pr={number} check={key} pattern={infrastructure[key]!r}")
            if new:
                self.state.mark_feedback_processed("pr-fixer", str(number), new)
        self._track_audit_comparison(number, meta)
        with self.lock:
            self.active_heads[number] = str(meta.get("headRefOid", "unknown"))
        labels = {label["name"].lower() for label in meta.get("labels", [])}
        if (
            meta.get("baseRefName") != self.config.base_branch
            or meta.get("isDraft")
            or "paused" in labels
        ):
            return {"meta": meta, "keys": keys, "skip": True}
        hold = self._hold_label(meta)
        if hold:
            _log(f"held pr={number} label={hold}")
            return {"meta": meta, "keys": keys, "skip": True, "skip_reason": "held"}
        head_sha = str(meta.get("headRefOid", "unknown"))
        external_author = _external_agent_commit(meta, self.config)
        resume_label = self.config.external_agent_resume_label.strip().lower()
        if (
            meta.get("state") == "OPEN"
            and external_author is not None
            and resume_label not in labels
        ):
            # This branch is re-entered by every webhook delivery for the PR (one
            # check_run.completed per CI job, plus periodic reconciliation) for as
            # long as the pause holds -- often many times for the same head SHA.
            # Only re-announce (log + the comment fetch/patch round-trip) the first
            # time we see this exact SHA paused; a new push still gets a fresh one.
            pause_key = f"external-agent-pause:{head_sha}"
            if self.state.unprocessed_feedback("pr-fixer", str(number), [pause_key]):
                _pkg._publish_pr_run_comment(
                    self.project.repo,
                    number,
                    f"pr-review-pause-{number}-{head_sha}",
                    "external-agent-paused",
                    _external_agent_pause_body(
                        number, head_sha, external_author, self.config.external_agent_resume_label
                    ),
                )
                _log(
                    f"paused pr={number} reason=external-agent-commit author={external_author}"
                )
                self.state.mark_feedback_processed("pr-fixer", str(number), [pause_key])
            return {
                "meta": meta,
                "keys": keys,
                "skip": True,
                "skip_reason": "external-agent-commit",
                "external_agent": external_author,
            }
        state_path = _state_path(self.config, self.project_name)
        # Import old JSON feedback identities into relational rows once. The legacy document
        # remains readable for rollback, while all new transitions use SQLite rows.
        legacy_handled: list[str] = []
        legacy_path = legacy_json_path(None, state_path)
        if legacy_path.is_file():
            legacy_records = _load_state(state_path).setdefault("pullRequests", {})
            candidate_handled = legacy_records.get(str(number), [])
            if isinstance(candidate_handled, list):
                legacy_handled = candidate_handled
                self.state.mark_feedback_processed("pr-fixer", str(number), legacy_handled)
        unseen = self.state.unprocessed_feedback("pr-fixer", str(number), keys)
        review_plan = self._review_plan(
            number, head_sha, human_head=self._human_authored_head(meta)
        )
        # Only threads the fixer has not yet handled block the review. Addressed threads
        # stay open until someone resolves them, and must not stall the review forever.
        review_only = (
            self.config.review_without_copilot
            and not unseen
            and _review_is_due(meta, self.config)
            # Copilot's review covers only the commit it reviewed; a later push needs ours.
            and not _has_copilot_review(meta, head_sha)
            and review_plan is not None
        )
        if not review_only and self._fix_paused(meta):
            # CI and comment fixes are writes; with fixing paused only reviews may run.
            return {"meta": meta, "keys": keys, "skip": True, "skip_reason": "fix-paused"}
        claimed_until = None if review_only else self._repair_claimed_until(number)
        if claimed_until is not None:
            # Whoever claimed the review repair is working on the branch; a CI or comment
            # fix pushed now would race their commits. Resume when the claim ends.
            _log(f"claim-wait pr={number} until={int(claimed_until)}")
            self._schedule_resume(number, claimed_until - time.time() + 1, "repair-claimed")
            return {"meta": meta, "keys": keys, "skip": True, "skip_reason": "repair-claimed"}
        fingerprint = hashlib.sha256("\0".join(sorted(keys)).encode()).hexdigest()[:16]
        workflow = "pr-review" if review_only else "pr-fixer"
        run_id = (
            f"pr-review-{number}-{head_sha}"
            if review_only
            else f"pr-{number}-{head_sha}-{fingerprint}"
        )
        previous = self.state.get_run(workflow, run_id)
        pending = previous.metadata if previous and previous.metadata.get("repair_pending") else {}
        resumed = (
            _interrupted_audit(previous, head_sha, review_plan["round"] if review_plan else 0)
            if review_only and not pending
            else {}
        )
        if pending:
            now = time.time()
            opened = float(pending["repair_opened_at"])
            claim_info = pending.get("repair_claim")
            if not claim_info:
                try:
                    claim_info = self._find_repair_claim(number, run_id, opened)
                except (RuntimeError, ValueError, TypeError):
                    # Cannot establish ownership: retry on reconciliation instead of racing.
                    return {"meta": meta, "keys": keys, "skip": True}
                if claim_info:
                    self._record_repair_claim(number, run_id, claim_info)
                    pending = {**pending, "repair_claim": claim_info}
            until = float(claim_info["expires_at"]) if claim_info else opened + self.config.review_claim_window_seconds
            if now < until:
                self._schedule_resume(
                    number, until - now + 1, "repair-claimed" if claim_info else "claim-window"
                )
                return {"meta": meta, "keys": keys, "skip": True}
        blocked_until = self._quota_blocked_until()
        if blocked_until is not None:
            # Claiming now would only fail, count an attempt and post a failure comment.
            _log(
                f"quota-wait pr={number} until={blocked_until.isoformat()} "
                f"reason={format_quota_exhaustion(self._providers())}"
            )
            wait = (blocked_until - datetime.now(UTC)).total_seconds()
            self._schedule_resume(number, wait + 30, "quota-reset")
            return {"meta": meta, "keys": keys, "skip": True}
        review_skill_path, _ = _review_skill(self.project.repo, self.config.review_skill)
        claim = self.state.claim_run(
            workflow,
            run_id,
            metadata={
                **pending,
                **resumed,
                "pull_request": number,
                "head_sha": head_sha,
                "feedback": keys,
                "review_only": review_only,
                "copilot_reviewed": _has_copilot_review(meta),
                "review_skill": review_skill_path if review_only else None,
                "review_report_schema": 1 if review_only else None,
                "review_round": review_plan["round"] if review_only and review_plan else None,
                "review_scope": review_plan["scope"] if review_only and review_plan else None,
                "review_chain_id": review_plan["chain_id"] if review_only and review_plan else None,
                "review_parent_run_id": (
                    review_plan["parent_run_id"] if review_only and review_plan else None
                ),
                "review_parent_sha": (
                    review_plan["parent_sha"] if review_only and review_plan else None
                ),
                "review_prior_report": (
                    review_plan["prior_report"] if review_only and review_plan else None
                ),
            },
        )
        if claim.claimed:
            self.state.record_event(
                workflow,
                run_id,
                "collect_feedback",
                "review_started" if review_only else "feedback_collected",
                metadata=(
                    {
                        "passes": ["general", self._review_pass_name()]
                        if review_plan and review_plan["round"] == 0
                        else ["targeted-post-fix"],
                        "copilot_reviewed": False,
                        "review_round": review_plan["round"] if review_plan else 0,
                    }
                    if review_only
                    else {"keys": len(keys), "unseen": len(unseen)}
                ),
            )
            if review_only:
                if review_plan and review_plan["round"] == 0:
                    self.state.record_event(
                        workflow,
                        run_id,
                        "general_review",
                        "pass_scheduled",
                        metadata={"kind": "general-defect-review", "review_round": 0},
                    )
                    self.state.record_event(
                        workflow,
                        run_id,
                        "codex_review",
                        "pass_scheduled",
                        metadata={"skill": review_skill_path, "report_schema": 1},
                    )
                else:
                    self.state.record_event(
                        workflow,
                        run_id,
                        "targeted_post_fix_review",
                        "pass_scheduled",
                        metadata={
                            "parent_run_id": review_plan["parent_run_id"] if review_plan else None,
                            "parent_sha": review_plan["parent_sha"] if review_plan else None,
                            "report_schema": 1,
                        },
                    )
        return {
            "meta": meta,
            "keys": keys,
            "handled": legacy_handled if isinstance(legacy_handled, list) else [],
            "unseen": unseen,
            "state_path": state_path,
            "run_id": run_id,
            "workflow": workflow,
            "attempt": claim.record.attempt,
            "review_only": review_only,
            "review_round": review_plan["round"] if review_only and review_plan else 0,
            "review_scope": review_plan["scope"] if review_only and review_plan else "full",
            "review_chain_id": (
                review_plan["chain_id"] if review_only and review_plan else run_id
            ),
            "review_parent_run_id": (
                review_plan["parent_run_id"] if review_only and review_plan else None
            ),
            "review_parent_sha": (
                review_plan["parent_sha"] if review_only and review_plan else None
            ),
            "review_prior_report": (
                review_plan["prior_report"] if review_only and review_plan else None
            ),
            "claimed": claim.claimed,
            "skip": not claim.claimed,
        }

    def _remediate(self, state: PrFixerRunState) -> dict[str, Any]:
        if state.get("skip") or (not state.get("review_only") and not state.get("unseen")):
            return {"started": False, "fixed": False}
        number = state["number"]
        unseen = state["unseen"]
        review_only = bool(state.get("review_only"))
        workflow = state.get("workflow", "pr-fixer")
        _log(
            f"starting pr={number} mode={'review' if review_only else 'fix'} "
            f"actionable_items={len(unseen)}"
        )
        resumed = False
        if review_only:
            from dev_agents.visualize import refresh_report_run_url

            report_url = refresh_report_run_url(
                self.project_name, self.project, workflow, state["run_id"]
            )
            run = self.state.get_run(workflow, state["run_id"])
            resumed = bool(run and (run.metadata.get("repair_pending") or run.metadata.get("resume_interrupted_audit")))
        if review_only and not resumed:
            # A run resuming after the claim window (or a restart) already announced its start;
            # announcing it again would overwrite the start time in the status history.
            _pkg._publish_pr_run_comment(
                self.project.repo,
                number,
                state["run_id"],
                "review-started",
                _review_started_body(
                    number,
                    state["run_id"],
                    state["meta"],
                    report_url,
                    int(state.get("review_round", 0)),
                    **self._agent_identity(),
                ),
            )
        elif not review_only:
            report_url = None
            _pkg._publish_pr_run_comment(
                self.project.repo,
                number,
                state["run_id"],
                "fix-started",
                f"""<!-- dev-agents:pr-fix-started run={state['run_id']} -->
### 🤖 Dev-agents fix started

Dev-agents has picked up PR #{number} and is working on {len(unseen)} actionable feedback item(s).
The agent will investigate, make fixes, and run validation.

{_feedback_items_markdown(unseen, state['meta'])}

- PR head: `{state['meta'].get('headRefOid', 'unknown')}`
- Attempt: {state.get('attempt', 1)}
- Model: `{self.config.model or CODEX_MODEL}` ({self.config.reasoning_effort} effort)
- Run: `{state['run_id']}`

A follow-up comment will report the outcome.
""",
            )
        fixed, report = self._fix(
            number,
            state["meta"]["headRefName"],
            unseen,
            review_only=review_only,
            meta=state["meta"],
            run_id=state["run_id"],
            review_round=int(state.get("review_round", 0)),
            parent_sha=state.get("review_parent_sha"),
            prior_report=state.get("review_prior_report"),
        )
        if review_only:
            self.state.record_event(
                workflow,
                state["run_id"],
                "review_result",
                "result_recorded",
                status="completed" if fixed else "failed",
                metadata={
                    "review_round": int(state.get("review_round", 0)),
                    "review_scope": state.get("review_scope", "full"),
                    "review_report": report.get("review_report"),
                    "report_valid": report.get("report_valid", False),
                    "report_error": report.get("report_error"),
                },
            )
        self.state.record_event(
            workflow,
            state["run_id"],
            "remediate",
            "review_completed" if review_only else "fix_completed",
            status="completed" if fixed else "failed",
            metadata={
                "fixed": fixed,
                "unseen": len(unseen),
                "review_only": review_only,
                "review_report": report.get("review_report") if review_only else None,
                "review_report_valid": report.get("report_valid") if review_only else None,
                "review_report_error": report.get("report_error") if review_only else None,
            },
        )
        if not fixed:
            _log(
                f"{'review' if review_only else 'fix'}-incomplete pr={number}; "
                "work remains actionable"
            )
        return {"started": fixed, "fixed": fixed, "report": report, "report_url": report_url}

    def _auto_pause_if_exhausted(
        self, number: int, run_id: str, attempt: int, reason: str
    ) -> None:
        """Apply the `paused` label after too many consecutive failures on one run_id.

        A "failed" run stays reclaimable (unlike "completed"/"rejected"), so a
        persistent failure -- a provider quota outage, for example -- would
        otherwise retry and re-comment forever on reconcile's poll interval.
        """
        if attempt < self.config.max_consecutive_failures:
            return
        if self._quota_blocked_until() is not None:
            # Every provider is over its usage limit; the PR did nothing wrong.
            return
        try:
            _pkg._run(self.project.repo, "gh", "pr", "edit", str(number), "--add-label", "paused")
        except RuntimeError as error:
            _log(f"auto-pause-label-failed pr={number} run_id={run_id} error={error}")
            return
        _pkg._publish_pr_run_comment(
            self.project.repo,
            number,
            run_id,
            "auto-paused",
            _auto_pause_body(number, run_id, attempt, reason),
        )
        _log(f"auto-paused pr={number} run_id={run_id} attempt={attempt} reason={reason}")

    def _finalize(self, state: PrFixerRunState) -> dict[str, Any]:
        if state.get("skip") or not state.get("claimed"):
            return {"started": False}
        number = state["number"]
        workflow = state.get("workflow", "pr-fixer")
        if state.get("review_only") and state.get("report", {}).get("review_halted"):
            report = state["report"]
            self.state.update_run(workflow, state["run_id"], metadata={
                "review_halted": report["review_halted"],
                "review_report": report.get("review_report"), "review_report_valid": False,
                "repair_pending": False, "own_commits": report.get("own_commits") or [],
                "review_fix_paused": bool(report.get("review_fix_paused")),
            })
            if report.get("review_recurring"):
                body = (
                    f"### 🤖 Automatic fixing stopped\n\nFindings keep coming back in {report['review_recurring']} "
                    "after each narrow repair, so dev-agents left the findings above for you. Your next push "
                    "gets a fresh review.\n"
                )
            elif report.get("review_fix_paused"):
                label = self.config.fix_pause_label
                body = (
                    f"### 🤖 Fixing paused\n\nThe `{label}` label is set, so dev-agents left the findings "
                    "above for you and did not change this PR. Your next push gets a fresh review; remove "
                    f"`{label}` before it if you want dev-agents to fix what that review finds.\n"
                )
            else:
                body = (
                    f"Automatic review repairs stopped: {report['review_halted']}. Human adjudication required.\n\n"
                    + json.dumps(report.get("review_report", {}), ensure_ascii=False)
                )
            _pkg._publish_pr_run_comment(self.project.repo, number, state["run_id"], "review-halted", body)
            self.state.complete_run(workflow, state["run_id"])
            return {"started": False}
        if state.get("review_only") and state.get("report", {}).get("repair_pending"):
            self.state.update_run(workflow, state["run_id"], status="waiting",
                                    metadata={"repair_pending": True})
            # Resume the fixer as soon as the claim window closes, rather than on the next
            # webhook or reconcile pass. Reconcile still covers a restart in between.
            self._schedule_resume(number, self.config.review_claim_window_seconds + 1, "claim-window")
            return {"started": False}
        if state.get("review_only"):
            superseded_head = state.get("report", {}).get("superseded_by")
            if superseded_head:
                # Someone else pushed to this branch while the review was running.
                # Complete the claim (so it isn't left "running" forever) without
                # posting a misleading failure comment or setting any of the
                # chain/exhaustion metadata that _review_plan reads -- otherwise
                # this would either burn a review-chain round on nothing, or worse,
                # permanently block review of the very head that superseded us.
                # The webhook for that new push already queued its own run.
                return self._finish_superseded_review(state, str(superseded_head))
            if not state.get("fixed"):
                try:
                    refreshed_meta, _ = _pkg._feedback(self.project.repo, number)
                except (RuntimeError, json.JSONDecodeError):
                    refreshed_meta = {}
                old_sha = str(state.get("meta", {}).get("headRefOid", ""))
                new_sha = str(refreshed_meta.get("headRefOid", ""))
                own_push = new_sha in (state.get("report", {}).get("own_commits") or [])
                if new_sha and new_sha != old_sha and not own_push and not _review_report_has_fixes(
                    state.get("report", {})
                ):
                    return self._finish_superseded_review(state, new_sha)
                recovery_metadata: dict[str, Any] = {}
                if new_sha and new_sha != old_sha:
                    review_round = int(state.get("review_round", 0))
                    recovery_metadata = {
                        "reviewed_head_sha": old_sha,
                        "review_fix_pushed": True,
                        "review_follow_up_pending": review_round == 0,
                        "review_follow_up_head_sha": new_sha if review_round == 0 else None,
                        "review_exhausted_head_sha": new_sha if review_round >= 1 else None,
                        "review_failure_recovered": True,
                        "review_report": state.get("report", {}).get("review_report"),
                        "review_report_valid": state.get("report", {}).get(
                            "report_valid", False
                        ),
                    }
                self.state.record_event(
                    workflow,
                    state["run_id"],
                    "finalize",
                    "review_failed",
                    status="failed",
                    metadata=recovery_metadata,
                )
                self.state.complete_run(
                    workflow,
                    state["run_id"],
                    status="failed",
                    error="review agent did not complete successfully",
                    metadata=recovery_metadata,
                )
                _pkg._publish_pr_run_comment(
                    self.project.repo,
                    number,
                    state["run_id"],
                    "review-final",
                    _review_completed_body(
                        number,
                        state["run_id"],
                        state.get("report", {}),
                        state.get("report_url"),
                        int(state.get("review_round", 0)),
                        failure=(
                            f"The fixer pushed `{new_sha[:12]}` but stopped before reporting what it"
                            " changed. A verification review will check the pushed commit."
                            if own_push and new_sha != old_sha
                            else "The review agent did not complete successfully; see the daemon log."
                        ),
                        **self._agent_identity(state.get("report")),
                    ),
                )
                self._auto_pause_if_exhausted(
                    number,
                    state["run_id"],
                    int(state.get("attempt", 1)),
                    "the review agent kept failing",
                )
                return {"started": False}
            refreshed_meta, _ = _pkg._feedback(self.project.repo, number)
            old_sha = str(state["meta"].get("headRefOid", ""))
            new_sha = str(refreshed_meta.get("headRefOid", ""))
            review_round = int(state.get("review_round", 0))
            head_advanced = bool(new_sha and new_sha != old_sha)
            report = state.get("report", {})
            agent_pushed_fix = head_advanced and _review_report_has_fixes(report)
            if head_advanced and not agent_pushed_fix:
                return self._finish_superseded_review(state, new_sha)
            fix_pushed = agent_pushed_fix
            review_passes = (
                ["general", self._review_pass_name()]
                if review_round == 0
                else ["targeted-post-fix"]
            )
            round_outcome = {
                "review_round": review_round,
                "review_fix_pushed": fix_pushed,
                "review_report": state.get("report", {}).get("review_report"),
                "review_report_valid": state.get("report", {}).get("report_valid", False),
            }
            exhausted_head_sha = (new_sha or old_sha) if _round_ended_chain(round_outcome) else None
            follow_up_pending = fix_pushed and exhausted_head_sha is None
            changed_files = [
                path
                for path in _pkg._run(
                    self.project.repo,
                    "gh",
                    "pr",
                    "diff",
                    str(number),
                    "--name-only",
                    check=False,
                ).splitlines()
                if path
            ]
            review_report = report.get("review_report")
            validation = None
            if isinstance(review_report, dict) and isinstance(review_report.get("validation"), list):
                validation = "; ".join(str(item) for item in review_report["validation"])
            comment_posted = _pkg._publish_pr_run_comment(
                self.project.repo,
                number,
                state["run_id"],
                "review-final",
                _review_completed_body(
                    number,
                    state["run_id"],
                    state.get("report", {}),
                    state.get("report_url"),
                    review_round,
                    old_sha,
                    new_sha,
                    changed_files,
                    validation,
                    fix_pushed=fix_pushed,
                    follow_up=follow_up_pending,
                    **self._agent_identity(state.get("report")),
                ),
            )
            self.state.record_event(
                workflow,
                state["run_id"],
                "finalize",
                "review_finalized",
                metadata={
                    "passes": review_passes,
                    "review_round": review_round,
                    "review_fix_pushed": fix_pushed,
                    "review_follow_up_pending": follow_up_pending,
                    "review_follow_up_head_sha": new_sha if follow_up_pending else None,
                    "review_exhausted_head_sha": exhausted_head_sha,
                    "summary_comment_posted": comment_posted,
                    "review_report": state.get("report", {}).get("review_report"),
                    "review_report_valid": state.get("report", {}).get("report_valid", False),
                },
            )
            self.state.complete_run(
                workflow,
                state["run_id"],
                metadata={
                    "reviewed_head_sha": state["meta"].get("headRefOid"),
                    "review_round": review_round,
                    "review_scope": state.get("review_scope", "full"),
                    "review_chain_id": state.get("review_chain_id", state["run_id"]),
                    "review_parent_run_id": state.get("review_parent_run_id"),
                    "review_parent_sha": state.get("review_parent_sha"),
                    "review_prior_report": state.get("review_prior_report"),
                    "review_fix_pushed": fix_pushed,
                    "review_follow_up_pending": follow_up_pending,
                    "review_follow_up_head_sha": new_sha if follow_up_pending else None,
                    "review_exhausted_head_sha": exhausted_head_sha,
                    "review_report": state.get("report", {}).get("review_report"),
                    "review_report_valid": state.get("report", {}).get("report_valid", False),
                },
            )
            return {"started": True}
        if not state.get("unseen"):
            self.state.record_event(workflow, state["run_id"], "finalize", "no_action")
            self.state.complete_run(workflow, state["run_id"])
            return {"started": False}
        if not state.get("fixed"):
            superseded_head = state.get("report", {}).get("superseded_by")
            if superseded_head:
                # Same race as the review path: someone else pushed to this branch
                # while we were fixing it. The feedback keys we targeted stay
                # "unseen" (never marked processed), so the next reconcile/webhook
                # naturally retries against the new head -- nothing more to do here.
                self.state.record_event(
                    workflow,
                    state["run_id"],
                    "finalize",
                    "fix_superseded",
                    metadata={"superseded_by": superseded_head},
                )
                self.state.complete_run(
                    workflow,
                    state["run_id"],
                    status="failed",
                    error="superseded by a concurrent push to the same branch",
                    metadata={"superseded_by": superseded_head},
                )
                _log(f"fix-superseded pr={number} superseded_by={superseded_head}")
                return {"started": False}
            self.state.record_event(
                workflow, state["run_id"], "finalize", "fix_failed", status="failed"
            )
            self.state.complete_run(
                workflow,
                state["run_id"],
                status="failed",
                error="agent did not complete the fix",
            )
            _pkg._publish_pr_run_comment(
                self.project.repo,
                number,
                state["run_id"],
                "fix-failed",
                f"""<!-- dev-agents:pr-fix-failed run={state['run_id']} -->
### 🤖 Dev-agents fix incomplete

The agent did not complete the fix for PR #{number}. Feedback remains actionable for retry.

- Attempt: {state.get('attempt', 1)}
- Model: `{self._agent_identity(state.get('report'))['model']}` ({self._agent_identity(state.get('report'))['effort']} effort)
- Run: `{state['run_id']}`
""",
            )
            self._auto_pause_if_exhausted(
                number,
                state["run_id"],
                int(state.get("attempt", 1)),
                "the fix agent kept failing",
            )
            return {"started": False}
        slug = _pkg.repository_slug(self.project.repo)
        for key in state["unseen"]:
            if key.startswith("comment:"):
                comment_id = key.split(":", 1)[1]
                _pkg._run(
                    self.project.repo,
                    "gh",
                    "api",
                    f"repos/{slug}/pulls/{number}/comments/{comment_id}/replies",
                    "-f",
                    "body=Processed by the PR fixer; verification completed.",
                    check=False,
                )
        refreshed_meta, refreshed = _pkg._feedback(self.project.repo, number)
        if all(key not in refreshed or key.startswith("comment:") for key in state["unseen"]):
            changed_files = [
                path
                for path in _pkg._run(
                    self.project.repo,
                    "gh",
                    "pr",
                    "diff",
                    str(number),
                    "--name-only",
                    check=False,
                ).splitlines()
                if path
            ]
            summary = _fix_summary_body(
                number,
                state["run_id"],
                state["meta"],
                refreshed_meta,
                state["unseen"],
                changed_files,
                details=state.get("report", {}).get("fixes"),
                report_url=state.get("report_url"),
                **self._agent_identity(state.get("report")),
            )
            comment_posted = _publish_fix_summary(
                self.project.repo, number, state["run_id"], summary
            )
            self.state.record_event(
                workflow,
                state["run_id"],
                "finalize",
                "feedback_processed",
                metadata={
                    "processed": len(state["unseen"]),
                    "summary_comment_posted": comment_posted,
                },
            )
            self.state.mark_feedback_processed("pr-fixer", str(number), state["unseen"])
            self.state.complete_run(workflow, state["run_id"])
        return {"started": True}

    def _fix(
        self,
        number: int,
        branch: str,
        keys: list[str],
        *,
        review_only: bool = False,
        meta: dict[str, Any] | None = None,
        run_id: str | None = None,
        review_round: int = 0,
        parent_sha: str | None = None,
        prior_report: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        base = self.config.base_branch
        root = (self.config.worktree_dir or Path.home() / ".cache/dev-agents/pr-fixer").expanduser()
        succeeded = False
        report: dict[str, Any] = {}
        try:
            with isolated_worktree(
                self.project.repo,
                root,
                branch,
                base,
                max_concurrent=self.config.max_concurrent_worktree_runs,
            ) as (worktree, conflicts):
                _log(f"worktree pr={number} path={worktree}")
                with self.lock:
                    self.active_worktrees[number] = worktree
                if conflicts:
                    _log(f"merge-conflict pr={number} paths={','.join(conflicts)}")
                log_dir = (
                    self.config.log_dir
                    or Path.home() / ".local/state/dev-agents" / self.project_name / "logs"
                ).expanduser()
                log_dir.mkdir(parents=True, exist_ok=True)
                log = log_dir / f"pr-{number}-{datetime.now(UTC).strftime('%Y%m%d%H%M%S')}.log"

                original_head = str((meta or {}).get("headRefOid", ""))
                superseded_by: list[str] = []
                # Set once a review run hands its findings to the fixer. Until then the run is a
                # read-only audit, which must not push anything (see accept_provider).
                fixer_started: list[bool] = []
                gate_halted: list[bool] = []
                # When the findings were posted: a claim counts from then (see claims.repair_claim).
                claim_since: list[float] = []
                # A claim that stopped the fixer; the run then waits for it like a claim-window claim.
                claimed: list[dict[str, Any]] = []
                fix_paused = self._fix_paused(meta)

                def accept_provider(_provider: str, result: Any) -> bool:
                    # A worktree shares refs/remotes/* with the common .git dir, so this
                    # fetch races the same way a fetch against the main checkout would --
                    # see repo_git_lock's docstring. The explicit refspec matters just
                    # as much here as in isolated_worktree's own fetch: a bare
                    # `fetch origin <branch>` only populates FETCH_HEAD, leaving the
                    # origin/{branch} ref this function compares against stale --
                    # confirmed live (PR #198 on LearBear): after 3 separate review
                    # attempts each freshly fetched, origin/{branch} still resolved to
                    # a commit two pushes behind the real remote tip, so every attempt
                    # falsely detected "supersession" against a push that never
                    # actually happened.
                    with repo_git_lock(self.project.repo):
                        _pkg._run(
                            worktree,
                            "git",
                            "fetch",
                            "origin",
                            f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
                            check=False,
                        )
                    origin_head = _pkg._run(worktree, "git", "rev-parse", f"origin/{branch}", check=False)
                    local_head = _pkg._run(worktree, "git", "rev-parse", "HEAD", check=False)
                    conflict_markers = _pkg._run(
                        worktree, "git", "diff", "--name-only", "--diff-filter=U", check=False
                    )
                    worktree_clean = _pkg._run(worktree, "git", "status", "--porcelain") == ""
                    # An audit that changed nothing must not push the worktree's staging merge:
                    # that new head would invalidate the clean verdict it just earned and start
                    # another review (PR #4032), every time staging moves during a review.
                    audit_only = review_only and not fixer_started

                    if (
                        not audit_only
                        and local_head
                        and origin_head
                        and local_head != origin_head
                        and origin_head == original_head
                        and not conflict_markers
                        and worktree_clean
                        and result.returncode == 0
                    ):
                        # isolated_worktree merges origin/{base} into the branch during
                        # setup to surface conflicts before the agent starts. When that
                        # merge is clean but the agent finds nothing to fix, local HEAD
                        # ends up one commit ahead of origin/{branch} -- a housekeeping
                        # sync commit, not agent output -- and the agent has proven
                        # unreliable about remembering to push it itself (its own
                        # "clean" check is git status, which only catches uncommitted
                        # changes, not a committed-but-unpushed commit). Push it here
                        # mechanically, but only as a provable fast-forward (origin is
                        # an ancestor of local HEAD) so this can never discard or
                        # overwrite anything already on origin, and only when nothing
                        # else moved origin since we started (an actual divergence is
                        # handled by the supersession check below, not auto-pushed).
                        try:
                            _pkg._run(worktree, "git", "merge-base", "--is-ancestor", origin_head, "HEAD")
                        except RuntimeError:
                            pass
                        else:
                            with repo_git_lock(self.project.repo):
                                _pkg._run(worktree, "git", "push", "origin", f"HEAD:{branch}", check=False)
                            origin_head = _pkg._run(
                                worktree, "git", "rev-parse", f"origin/{branch}", check=False
                            )

                    pushed = local_head == origin_head
                    if (
                        not pushed
                        and origin_head
                        and original_head
                        and origin_head != original_head
                    ):
                        # A run can take 5-20+ minutes (an agent pass plus validation).
                        # If origin has moved to a head that is neither what we started
                        # from nor what we ourselves just pushed, someone else (an
                        # external coding agent, a human, or an overlapping run)
                        # pushed to this same branch while we were working. Our result
                        # was computed against an already-superseded head -- it is not
                        # evidence of a genuine review/fix failure, and must not consume
                        # a review-chain round or trip the exhaustion guard.
                        superseded_by.append(origin_head)
                    current = pushed or (audit_only and origin_head == original_head)
                    return bool(
                        result.returncode == 0 and current and not conflict_markers and worktree_clean
                    )

                provider_results: dict[str, AgentResult] = {}
                before_codex: list[tuple[str, str]] = []

                def worktree_snapshot() -> tuple[str, str]:
                    return (
                        _pkg._run(worktree, "git", "rev-parse", "HEAD", check=False),
                        _pkg._run(worktree, "git", "status", "--porcelain", check=False),
                    )

                pass_workflow = "pr-review" if review_only else "pr-fixer"

                def record(node: str, event: str, *, status: str = "completed", **metadata: Any) -> None:
                    # Node events let the flow report show which way the pass went.
                    if run_id and self.state.get_run(pass_workflow, run_id):
                        self.state.record_event(pass_workflow, run_id, node, event, status=status, metadata=metadata)

                # One provider pass is a graph: start_provider -> [auditor -> repair_gate] ->
                # fixer -> verify, with verify looping back to start_provider for the
                # fallback (see build_provider_pass). Review runs audit first; an audit or gate that ends the pass early
                # goes straight to verify with its result. Mutable run facts (report,
                # superseded_by, fixer_started) stay in this scope, shared by the nodes.
                def on_progress(elapsed_seconds: int) -> None:
                    # Fix-mode has no status comment to update, so progress
                    # notes are review-only.
                    if not review_only or run_id is None:
                        return
                    _pkg._publish_pr_run_comment(
                        self.project.repo,
                        number,
                        run_id,
                        "review-progress",
                        _review_progress_body(
                            number, run_id, meta or {}, None, review_round, elapsed_seconds,
                            **self._agent_identity(report),
                        ),
                    )
                    _log(f"review-progress pr={number} elapsed_minutes={elapsed_seconds // 60}")

                # A run waiting out its claim window, or one a restart cut off after its audit,
                # reuses that audit (see audit_step), so it selects no new scope.
                saved_run = self.state.get_run("pr-review", run_id) if review_only and run_id else None
                reuses_audit = bool(saved_run and (
                    saved_run.metadata.get("repair_pending") or saved_run.metadata.get("resume_interrupted_audit")))
                # A repeat round-0 audit reviews only what changed since the earlier audited head
                # when that is a small part of the PR; otherwise it is a full audit.
                changed_files = (
                    changed_since(worktree, parent_sha, original_head, f"origin/{base}")
                    if review_only and review_round == 0 and parent_sha and original_head and not reuses_audit
                    else None
                )
                # Where earlier audits of this PR kept finding defects after each repair.
                recurring = recurring_areas(
                    [run for run in self.state.list_runs("pr-review", limit=None, pull_request=number)
                     if run.metadata.get("pull_request") == number],
                    original_head,
                ) if review_only else {}
                if recurring and not reuses_audit:
                    _log(f"review-recurring pr={number} areas={describe_areas(recurring)}")
                if review_only and review_round == 0 and not reuses_audit:
                    scope = "incremental" if changed_files else "full"
                    _log(f"review-scope pr={number} scope={scope} changed_files={len(changed_files or [])}")
                    record("start_provider", "review_scope_selected", scope=scope,
                           parent_sha=parent_sha if changed_files else None,
                           changed_files=changed_files or [])

                def start_provider(state: _ProviderPassState) -> dict[str, Any]:
                    provider = state["providers"][state.get("index", 0)]
                    if provider == PR_FIX_PROVIDER:
                        before_codex.append(worktree_snapshot())
                    else:
                        # The fallback reruns the same task only from where Codex left it
                        # untouched; partial Codex edits or pushes are not handed over.
                        previous = provider_results.get(PR_FIX_PROVIDER)
                        touched = bool(before_codex) and worktree_snapshot() != before_codex[0]
                        # A halted repair gate is a decision, not a Codex failure: a fallback
                        # would only re-audit the same head and post a second findings comment.
                        if previous is not None and (previous.timed_out or touched) or superseded_by or gate_halted:
                            _log(f"fallback-skipped pr={number} provider={provider}")
                            record("start_provider", "fallback_skipped", status="skipped", provider=provider,
                                   codex_timed_out=bool(previous and previous.timed_out), codex_touched=touched,
                                   superseded=bool(superseded_by), review_halted=bool(gate_halted))
                            return {"provider": provider, "skipped": True,
                                    "result": AgentResult(1, previous.timed_out if previous else False)}
                        _log(f"fallback-start pr={number} provider={provider}")
                    model, effort = self._provider_options(provider)
                    changed_lines = sum(int((meta or {}).get(key) or 0) for key in ("additions", "deletions"))
                    review_effort = self._review_provider_options(provider, changed_lines)[1]
                    report.update(
                        agent_provider=provider,
                        agent_model=model or (CODEX_MODEL if provider == PR_FIX_PROVIDER else provider),
                        agent_effort=review_effort if review_only else effort,
                    )
                    prompt = (
                        _review_prompt(
                            worktree,
                            number,
                            meta or {},
                            base,
                            conflicts,
                            run_id=run_id,
                            review_round=review_round,
                            parent_sha=parent_sha if review_round or changed_files else None,
                            prior_report=prior_report if review_round or changed_files else None,
                            review_skill=self.config.review_skill,
                            changed_files=changed_files,
                            recurring=recurring,
                        )
                        if review_only
                        else _prompt(worktree, number, keys, base, conflicts)
                    )
                    _log(f"agent-start pr={number} provider={provider} log={log}")
                    record("start_provider", "provider_started", provider=provider, model=model,
                           effort=effort, review_effort=review_effort)
                    return {
                        "provider": provider, "skipped": False, "model": model, "effort": effort,
                        "review_effort": review_effort,
                        "prompt": prompt, "deadline": time.monotonic() + self.config.timeout_minutes * 60,
                        "audit": None, "result": None,
                    }

                def audit_step(state: _ProviderPassState) -> dict[str, Any]:
                    provider, model = state["provider"], state["model"]
                    effort = state.get("review_effort") or state["effort"]
                    before_head = _pkg._run(worktree, "git", "rev-parse", "HEAD")
                    before_status = _pkg._run(worktree, "git", "status", "--porcelain")
                    # The fallback writes its own report, so Codex's (even one rejected as
                    # invalid) stays on disk next to it.
                    audit_path = log.with_suffix(
                        ".audit.json" if provider == PR_FIX_PROVIDER else f".{provider}.audit.json")
                    schema_path = log.with_suffix(".audit.schema.json")
                    schema_path.write_text(audit_json_schema(), encoding="utf-8")

                    def audit_failed(error: str, *, timed_out: bool = False) -> dict[str, Any]:
                        failure: dict[str, Any] = {
                            "run_id": run_id, "pr_number": number, "stage": "auditor",
                            "reviewed_head_sha": str((meta or {}).get("headRefOid", before_head)),
                            "review_round": review_round, "verdict": "failed", "findings_count": None,
                            "categories_checked": [], "error": error, "timed_out": timed_out,
                        }
                        report.update(report_valid=False, report_error=error, audit_telemetry=failure)
                        _log(f"audit-result {json.dumps(failure, sort_keys=True)}")
                        if run_id and self.state.get_run("pr-review", run_id):
                            self.state.update_run("pr-review", run_id, metadata={"audit_telemetry": failure})
                            self.state.record_event("pr-review", run_id, "auditor", "audit_failed", status="failed", metadata=failure)
                        return {"result": AgentResult(1, timed_out)}

                    saved = self.state.get_run("pr-review", run_id) if run_id else None
                    # A run waiting out its claim window, or one a restart cut off after its
                    # audit, reuses the saved audit instead of auditing the same head again.
                    resuming = bool(saved and (
                        saved.metadata.get("repair_pending") or saved.metadata.get("resume_interrupted_audit")))
                    if resuming and saved:
                        saved_audit = dict(saved.metadata["audit_report"])
                        # Audits saved before files carried a `review` line stay resumable
                        # rather than being audited again.
                        saved_audit["files"] = [
                            {"review": "not recorded (audited before per-file review lines)", **item}
                            if isinstance(item, dict) else item
                            for item in saved_audit.get("files") or []
                        ]
                        audit_path.write_text(json.dumps(saved_audit))
                        try:
                            parse_audit_report(audit_path, initial=review_round == 0)
                        except ValueError:
                            # Legacy pending reports lack contract evidence. Re-audit
                            # instead of retrying their invalid repair forever.
                            resuming = False
                            self.state.update_run("pr-review", saved.run_id, metadata={
                                "repair_pending": False, "resume_interrupted_audit": False})
                    if resuming:
                        audit_result = AgentResult(0, False)
                        record("auditor", "audit_resumed", reason=(
                            "claim_window" if saved and saved.metadata.get("repair_pending") else "interrupted"))
                    else:
                        audit_result = run_agent(
                            provider, state["prompt"], cwd=worktree,
                            log_path=log.with_suffix(".audit.log"),
                            timeout_seconds=self.config.timeout_minutes * 60,
                            heartbeat_seconds=self.config.heartbeat_seconds,
                            reasoning_effort=effort, model=model,
                            on_progress=on_progress, cancel_event=self.cancel_events.get(number),
                            last_message_path=audit_path, read_only=True,
                            output_schema_path=schema_path,
                        )
                    if audit_result.returncode != 0 or audit_result.timed_out:
                        return audit_failed("independent auditor did not complete", timed_out=audit_result.timed_out)
                    if (
                        _pkg._run(worktree, "git", "rev-parse", "HEAD") != before_head
                        or _pkg._run(worktree, "git", "status", "--porcelain") != before_status
                    ):
                        return audit_failed("read-only auditor mutated the worktree")
                    try:
                        audit = parse_audit_report(audit_path, initial=review_round == 0)
                    except (ValueError, OSError) as error:
                        return audit_failed(f"invalid auditor report: {type(error).__name__}")
                    telemetry = audit_telemetry(
                        audit, run_id=run_id, number=number,
                        head_sha=str((meta or {}).get("headRefOid", before_head)),
                        review_round=review_round,
                    )
                    report.update(
                        audit_report=audit.model_dump(), audit_telemetry=telemetry,
                        review_report=audit.review_report(), report_valid=True,
                        findings="; ".join(f"{finding.location}: {finding.impact}" for finding in audit.findings) or "none",
                        fixes="none",
                    )
                    _log(f"audit-result {json.dumps(telemetry, sort_keys=True)}")
                    # A resumed audit keeps the provider that actually wrote it.
                    auditor_provider = (
                        saved.metadata.get("auditor_provider") if resuming and saved
                        else report.get("agent_provider")
                    )
                    if run_id and self.state.get_run("pr-review", run_id):
                        self.state.update_run("pr-review", run_id, metadata={
                            "audit_report": audit.model_dump(), "audit_telemetry": telemetry,
                            "audit_report_path": str(audit_path), "auditor_provider": auditor_provider,
                        })
                        self.state.record_event("pr-review", run_id, "auditor", "audit_completed", metadata=telemetry)
                    # Incomplete coverage with concrete findings still gets those findings
                    # fixed; the unverified checks are reported for a human, and the chain's
                    # clean-verdict requirement keeps auto-merge blocked until they're resolved.
                    if audit.verdict == "incomplete" and not audit.findings:
                        report.update(report_valid=False, report_error="auditor coverage is incomplete")
                        return {"result": AgentResult(1, False)}
                    if audit.verdict == "clean":
                        return {"result": audit_result}
                    # Another finding where earlier audits kept finding defects after each
                    # repair: a further narrow repair would likely invite the next variant, so
                    # stop for a person, with no claim window or fixer.
                    hits = [] if resuming else recurring_hits(
                        [finding.model_dump() for finding in audit.findings], recurring)
                    if hits:
                        gate_halted.append(True)
                        report["review_recurring"] = describe_areas(hits)
                        report["review_halted"] = (
                            f"findings keep recurring in {describe_areas(hits)} after each repair; "
                            "decide whether the approach needs to change")
                        record("repair_gate", "recurring_findings", status="skipped",
                               areas=[{"lens": lens, "path": path, "earlier_audits": recurring[(lens, path)]}
                                      for lens, path in hits])
                        _log(f"review-recurring-halt pr={number} areas={describe_areas(hits)}")
                    # Publish what the auditor found before any repair starts, so the PR shows
                    # the findings themselves rather than only that fixing is under way.
                    opened_at = time.time()
                    saved_opened = saved.metadata.get("repair_opened_at") if resuming and saved else None
                    claim_since.append(float(saved_opened) if saved_opened else opened_at)
                    if not resuming and run_id and self.state.get_run("pr-review", run_id):
                        _pkg._publish_pr_run_comment(
                            self.project.repo, number, run_id, "review-findings",
                            _review_findings_body(
                                number, run_id, audit.model_dump(),
                                review_round=review_round, head_sha=original_head or None,
                                claim_window_seconds=self.config.review_claim_window_seconds,
                                fix_paused_label=self.config.fix_pause_label if fix_paused else None,
                                repo_slug=self._repo_slug(),
                                fix_stopped=describe_areas(hits) if hits else None,
                                **self._agent_identity(report),
                            ),
                        )
                    if hits:
                        return {"result": AgentResult(1, False)}
                    if (not resuming and run_id and self.config.review_claim_window_seconds
                            and not fix_paused
                            and self.state.get_run("pr-review", run_id)):
                        self.state.update_run("pr-review", run_id, metadata={
                            "repair_pending": True, "repair_opened_at": opened_at,
                        })
                        report["repair_pending"] = True
                        return {"result": audit_result}
                    return {"audit": audit, "resuming": resuming, "before_head": before_head}

                def repair_gate(state: _ProviderPassState) -> dict[str, Any]:
                    audit = state["audit"]
                    assert audit is not None
                    if state.get("resuming") and run_id:
                        self.state.update_run("pr-review", run_id, metadata={"repair_pending": False})
                    # Do not hand findings to a writer after a concurrent push changed their
                    # source. Cancellation and normal final supersession handling still apply.
                    with repo_git_lock(self.project.repo):
                        _pkg._run(worktree, "git", "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", check=False)
                    latest_head = _pkg._run(worktree, "git", "rev-parse", f"origin/{branch}", check=False)
                    cancellation = self.cancel_events.get(number)
                    if (original_head and latest_head != original_head) or (cancellation and cancellation.is_set()):
                        if latest_head and latest_head != original_head:
                            superseded_by.append(latest_head)
                        record("repair_gate", "repair_not_started", status="skipped",
                               superseded_by=latest_head if latest_head != original_head else None,
                               cancelled=bool(cancellation and cancellation.is_set()))
                        return {"result": AgentResult(1, False)}
                    if fix_paused:
                        gate_halted.append(True)
                        report["review_halted"] = f"fixing paused by the {self.config.fix_pause_label} label; findings retained"
                        report["review_fix_paused"] = True
                        record("repair_gate", "fix_paused", status="skipped", label=self.config.fix_pause_label)
                        return {"result": AgentResult(1, False)}
                    # A claim can arrive after the claim window, while this run queued for a
                    # worktree slot or resumed its audit: check once more before writing.
                    claim = self._poll_repair_claim(number, run_id, claim_since)
                    if claim:
                        claimed.append(claim)
                        gate_halted.append(True)
                        report["repair_pending"] = True
                        record("repair_gate", "repair_not_started", status="skipped", claimed_by=claim.get("login"))
                        self._record_repair_claim(number, str(run_id), claim, opened_at=claim_since[-1])
                        return {"result": AgentResult(1, False)}
                    repairs = _review_repairs_used(
                        self.state.list_runs("pr-review", limit=None, pull_request=number), number, run_id
                    )
                    if repairs >= MAX_REVIEW_REPAIRS or review_round >= MAX_INTERNAL_REVIEW_ROUNDS - 1:
                        gate_halted.append(True)
                        report["review_halted"] = "two repair attempts exhausted; unresolved findings retained"
                        record("repair_gate", "repair_budget_exhausted", status="failed",
                               repairs_used=repairs, repair_budget=MAX_REVIEW_REPAIRS, review_round=review_round)
                        return {"result": AgentResult(1, False), "repairs_used": repairs}
                    current = self.state.get_run("pr-review", run_id) if run_id else None
                    if current is not None and run_id is not None:
                        attempts = int(current.metadata.get("review_repair_attempts", 0))
                        self.state.update_run("pr-review", run_id, metadata={"review_repair_attempts": attempts + 1})
                    record("repair_gate", "repair_started", repairs_used=repairs + 1, repair_budget=MAX_REVIEW_REPAIRS)
                    prompt = _review_fix_prompt(worktree, number, audit.model_dump(), base, conflicts)
                    _log(f"fixer-start pr={number} audited_findings={len(audit.findings)}")
                    fixer_started.append(True)
                    if run_id and self.state.get_run("pr-review", run_id):
                        self.state.record_event("pr-review", run_id, "fixer", "fixer_started", metadata={"findings_count": len(audit.findings)})
                        _pkg._publish_pr_run_comment(
                            self.project.repo, number, run_id, "review-fixes-started",
                            _review_fixes_started_body(
                                number, run_id, audit.model_dump(), review_round=review_round,
                                **self._agent_identity(report),
                            ),
                        )
                    return {"prompt": prompt, "repairs_used": repairs + 1}

                def fixer(state: _ProviderPassState) -> dict[str, Any]:
                    provider, model, effort, deadline = state["provider"], state["model"], state["effort"], state["deadline"]
                    audit = state.get("audit")
                    final_message = log.with_suffix(".fixer.txt")
                    if time.monotonic() >= deadline:
                        report.update(report_valid=False, report_error="run budget expired before repair")
                        return {"result": AgentResult(1, True)}
                    cancel = self.cancel_events.get(number) or Event()
                    fixer_done = Event()
                    if review_only and run_id and claim_since:
                        # A person who claims the repair while the fixer runs gets the branch:
                        # stop the fixer rather than race their commits with its push.
                        def watch_for_claim() -> None:
                            while not fixer_done.wait(CLAIM_POLL_SECONDS):
                                claim = self._poll_repair_claim(number, run_id, claim_since)
                                if claim:
                                    claimed.append(claim)
                                    cancel.set()
                                    return

                        _pkg.Thread(target=watch_for_claim, daemon=True, name=f"claim-watch-{number}").start()
                    try:
                        result = run_agent(
                            provider,
                            state["prompt"],
                            cwd=worktree,
                            log_path=log,
                            timeout_seconds=max(1.0, deadline - time.monotonic()),
                            heartbeat_seconds=self.config.heartbeat_seconds,
                            reasoning_effort=effort,
                            model=model,
                            on_progress=on_progress,
                            cancel_event=cancel,
                            last_message_path=final_message,
                        )
                    finally:
                        fixer_done.set()
                    if claimed and run_id:
                        gate_halted.append(True)
                        report["repair_pending"] = True
                        # A person's decision, not a failed repair: it does not use up the budget.
                        current = self.state.get_run("pr-review", run_id)
                        attempts = int(current.metadata.get("review_repair_attempts", 1)) if current else 1
                        self.state.update_run("pr-review", run_id, metadata={
                            "review_repair_attempts": max(0, attempts - 1)})
                        record("fixer", "fixer_stopped", status="skipped", claimed_by=claimed[0].get("login"),
                               returncode=result.returncode)
                        self._record_repair_claim(number, run_id, claimed[0], fixer_stopped=True,
                                                  opened_at=claim_since[-1])
                        return {"result": AgentResult(1, False)}
                    if review_only and run_id and result.quota_exhausted:
                        # A quota-skipped fixer never ran a repair: refund its repair attempt
                        # and keep repair_pending set so the fallback provider reuses the saved
                        # audit and runs the fixer instead of re-auditing and looping on the
                        # claim window.
                        current = self.state.get_run("pr-review", run_id)
                        attempts = int(current.metadata.get("review_repair_attempts", 1)) if current else 1
                        self.state.update_run("pr-review", run_id, metadata={
                            "review_repair_attempts": max(0, attempts - 1),
                            "repair_pending": True,
                        })
                    if review_only:
                        fixer_telemetry = {
                            "stage": "fixer", "run_id": run_id, "pr_number": number,
                            "reviewed_head_sha": str((meta or {}).get("headRefOid", state.get("before_head"))),
                            "review_round": review_round, "returncode": result.returncode,
                            "timed_out": result.timed_out,
                        }
                        _log(f"fixer-result {json.dumps(fixer_telemetry, sort_keys=True)}")
                        if run_id and self.state.get_run("pr-review", run_id):
                            self.state.update_run("pr-review", run_id, metadata={"fixer_telemetry": fixer_telemetry})
                            self.state.record_event(
                                "pr-review", run_id, "fixer", "fixer_completed",
                                status="failed" if result.returncode or result.timed_out else "completed",
                                metadata=fixer_telemetry,
                            )
                    report.update(_agent_report(final_message if final_message.is_file() else log))
                    if review_only:
                        assert audit is not None
                        repair = report.get("review_report", {})
                        if repair.get("verdict") == "disputed":
                            repair["findings"] = audit.review_report()["findings"]
                            report["review_halted"] = "fixer disputed audit: " + "; ".join(repair["validation"])
                            return {"result": AgentResult(1, result.timed_out)}
                        if not report.get("report_valid") or not repair.get("fixes"):
                            report.update(report_valid=False, report_error="fixer did not report repairs for audited findings")
                            return {"result": AgentResult(1, result.timed_out)}
                        # Preserve the independent findings; fixing them is not an independent
                        # clean audit. The existing bounded post-fix round verifies the repairs.
                        repair["verdict"] = "findings"
                        repair["findings"] = audit.review_report()["findings"]
                        repair["categories_checked"] = audit.categories_checked
                    if not review_only:
                        record("fixer", "fixer_completed", status="failed" if result.returncode or result.timed_out else "completed",
                               provider=provider, returncode=result.returncode, timed_out=result.timed_out)
                    if result.timed_out:
                        _log(f"agent-timeout pr={number} provider={provider}")
                    _log(f"agent-finished pr={number} provider={provider} exit={result.returncode}")
                    return {"result": result}

                def verify(state: _ProviderPassState) -> dict[str, Any]:
                    provider, result = state["provider"], state["result"]
                    assert result is not None
                    if not state.get("skipped"):
                        provider_results[provider] = result
                    accepted_now = accept_provider(provider, result)
                    record("verify", "accepted" if accepted_now else "not_accepted",
                           status="completed" if accepted_now else "failed", provider=provider,
                           returncode=result.returncode, timed_out=result.timed_out,
                           superseded_by=superseded_by[-1] if superseded_by else None)
                    if accepted_now:
                        return {"accepted": provider}
                    return {"index": state.get("index", 0) + 1}

                provider_pass = build_provider_pass({
                    "start_provider": start_provider, "auditor": audit_step, "repair_gate": repair_gate,
                    "fixer": fixer, "verify": verify,
                })

                # The legacy providers field is ignored; PR code goes to Codex, then only to
                # the configured fallback.
                passed = provider_pass.invoke({"providers": self._providers(), "index": 0, "review_only": review_only})
                accepted = (passed["accepted"],) if passed.get("accepted") else None
                # Remember which commits this run made before the worktree is removed, so the
                # finalizer can still recognise its own push if the agent died before reporting.
                own_range = f"{original_head}..HEAD" if original_head else "HEAD^!"
                report["own_commits"] = _pkg._run(worktree, "git", "rev-list", own_range, check=False).splitlines()
                if superseded_by:
                    report["superseded_by"] = superseded_by[-1]
                    _log(
                        f"review-superseded pr={number} original_head={original_head} "
                        f"new_head={superseded_by[-1]}"
                    )
                elif accepted:
                    if review_only and not report.get("report_valid", False):
                        _log(
                            f"review-report-invalid pr={number} "
                            f"reason={report.get('report_error', 'missing report')}"
                        )
                    else:
                        _log(f"agent-accepted pr={number} provider={accepted[0]}")
                        succeeded = True
        except RuntimeError as error:
            _log(f"worktree-failed pr={number} error={error}")
        finally:
            with self.lock:
                self.active_worktrees.pop(number, None)
        return succeeded, report

    def _auto_merge_eligible(self, meta: dict[str, Any], keys: list[str]) -> bool:
        return self._auto_merge_blocker(meta, keys) is None

    def _auto_merge_blocker(self, meta: dict[str, Any], keys: list[str]) -> str | None:
        """Return the first condition that keeps this PR from auto-merge, or None."""
        labels = {label["name"].lower() for label in meta.get("labels", [])}
        checks = meta.get("checks", [])
        resume_label = self.config.external_agent_resume_label.strip().lower()
        if _external_agent_commit(meta, self.config) and resume_label not in labels:
            return "external-agent-commit"
        if self.config.auto_merge_issue_fixes_only and not _is_issue_fix_pr(meta):
            return "not-an-issue-fix"
        if not checks:
            return "no-checks"
        if meta.get("state") != "OPEN":
            return f"state={meta.get('state')}"
        if meta.get("baseRefName") != self.config.base_branch:
            return f"base={meta.get('baseRefName')}"
        if meta.get("isDraft"):
            return "draft"
        if "paused" in labels:
            return "label=paused"
        hold = self._hold_label(meta)
        if hold is not None:
            return f"hold-label={hold}"
        # Someone is still working on the branch by hand.
        if self._fix_paused(meta):
            return "fix-paused"
        if meta.get("mergeable") != "MERGEABLE":
            return f"mergeable={meta.get('mergeable')}"
        if meta.get("reviewDecision") == "CHANGES_REQUESTED":
            return "changes-requested"
        pending = [
            str(item.get("name")) for item in checks
            if item.get("bucket") == "pending" or item.get("state") in {"PENDING", "IN_PROGRESS", "QUEUED"}
        ]
        if pending:
            return f"pending-checks={','.join(pending)}"
        failing = [
            str(item.get("name")) for item in checks
            if item.get("bucket") == "fail" or item.get("state") in {"FAILURE", "ERROR", "CANCELLED"}
        ]
        if failing:
            return f"failing-checks={','.join(failing)}"
        feedback = [key for key in keys if not key.startswith("comment:")]
        if feedback:
            return f"open-feedback={','.join(feedback)}"
        return None

    def _ensure_auto_merge(self, number: int) -> None:
        """Request and verify GitHub auto-merge for an eligible PR head.

        This has its own persisted claim instead of sharing the feedback run
        identity. That lets a later check completion retry after an earlier
        no-op/remediation run has already been completed.
        """
        if not self.config.auto_merge:
            return
        try:
            meta, keys = _pkg._feedback(self.project.repo, number)
        except RuntimeError as error:
            _log(f"auto-merge-deferred pr={number} reason=refresh-failed error={error}")
            return
        if meta.get("autoMergeRequest"):
            _log(f"auto-merge-already-requested pr={number}")
            return
        meta = self._lift_fix_pause_after_clean_review(number, meta)
        blocker = self._auto_merge_blocker(meta, keys)
        if blocker is not None:
            # The sweep re-checks every few minutes: log a reason once, not on every pass.
            if self.merge_blockers.get(number) != blocker:
                self.merge_blockers[number] = blocker
                _log(f"auto-merge-not-eligible pr={number} reason={blocker!r}")
            return
        self.merge_blockers.pop(number, None)
        # Review threads nobody has handled yet: the fixer takes them on its next run.
        unhandled = self.state.unprocessed_feedback(
            "pr-fixer", str(number), [key for key in keys if key.startswith("comment:")])
        if unhandled:
            _log(f"auto-merge-deferred pr={number} reason=unhandled-review-comments count={len(unhandled)}")
            return
        requested_at = meta.get("copilotReviewRequestedAt")
        if requested_at:
            waited = (datetime.now(UTC) - datetime.fromisoformat(str(requested_at))).total_seconds()
            if waited < COPILOT_REVIEW_WAIT_SECONDS:
                # Its review webhook re-checks the merge; the timer covers a review that never comes.
                _log(f"auto-merge-deferred pr={number} reason=copilot-review-pending waited={int(waited)}s")
                self._schedule_resume(number, COPILOT_REVIEW_WAIT_SECONDS - waited + 1, "copilot-review")
                return
        if self.config.review_without_copilot and not _has_copilot_review(meta, str(meta.get("headRefOid"))):
            head_sha = str(meta.get("headRefOid", "unknown"))
            if not self._has_completed_internal_review(number, head_sha):
                _log(f"auto-merge-deferred pr={number} reason=internal-review-required")
                return
            if (
                not self.config.auto_merge_on_fallback_review
                and self._fallback_cleared_head(number, head_sha)
                and meta.get("reviewDecision") != "APPROVED"
            ):
                self._announce_fallback_merge_hold(number, head_sha)
                return

        head_sha = str(meta.get("headRefOid", "unknown"))
        run_id = f"pr-{number}-{head_sha}"
        claim = self.state.claim_run(
            "pr-auto-merge",
            run_id,
            metadata={"pull_request": number, "head_sha": head_sha},
        )
        if not claim.claimed:
            return

        try:
            _pkg._run(self.project.repo, "gh", "pr", "merge", str(number), "--auto", "--squash")
            verification = json.loads(
                _pkg._run(
                    self.project.repo,
                    "gh",
                    "pr",
                    "view",
                    str(number),
                    "--json",
                    "state,autoMergeRequest",
                )
            )
            if verification.get("state") == "OPEN" and not verification.get("autoMergeRequest"):
                raise RuntimeError("GitHub did not set autoMergeRequest")
        except (RuntimeError, json.JSONDecodeError) as error:
            self.state.complete_run(
                "pr-auto-merge",
                run_id,
                status="failed",
                error=str(error),
            )
            _log(f"auto-merge-failed pr={number} error={error}")
            return

        self.state.complete_run(
            "pr-auto-merge",
            run_id,
            metadata={"requested": True},
        )
        _log(f"auto-merge-requested pr={number} mode=squash head={head_sha[:12]}")

    def _fallback_cleared_head(self, number: int, head_sha: str) -> bool:
        """Whether the clean review covering ``head_sha`` was audited by a fallback provider.

        Fallback audits have come back clean about twice as often as the primary's, with a
        sixth of its findings, so their clean verdict alone does not enable auto-merge. Runs
        audited before the provider was recorded count as the primary's.
        """
        covering = [
            run for run in self.state.list_runs("pr-review", limit=None, pull_request=number)
            if run.status == "completed"
            and (run.run_id == f"pr-review-{number}-{head_sha}"
                 or run.metadata.get("review_exhausted_head_sha") == head_sha)
        ]
        providers = {run.metadata.get("auditor_provider") for run in covering} - {None}
        return bool(providers - {PR_FIX_PROVIDER})

    def _announce_fallback_merge_hold(self, number: int, head_sha: str) -> None:
        """Explain once per head why auto-merge waits, without a comment per webhook."""
        _log(f"auto-merge-deferred pr={number} reason=fallback-review head={head_sha[:12]}")
        key = f"fallback-merge-hold:{head_sha}"
        if not self.state.unprocessed_feedback("pr-fixer", str(number), [key]):
            return
        fallback_names = ", ".join(f"`{p}`" for p in self._providers()[1:]) or "`fallback`"
        _pkg._publish_pr_run_comment(
            self.project.repo, number, f"pr-review-{number}-{head_sha}", "fallback-merge-hold",
            f"### 🤖 Auto-merge held\n\nThe clean review of `{head_sha[:12]}` came from a fallback "
            f"auditor ({fallback_names}), not `{PR_FIX_PROVIDER}`, so dev-agents will not "
            "merge on it alone. Approve the PR to let auto-merge go ahead, merge it yourself, or push a "
            "new commit for a fresh review.\n",
        )
        self.state.mark_feedback_processed("pr-fixer", str(number), [key])

    def _lift_fix_pause_after_clean_review(self, number: int, meta: dict[str, Any]) -> dict[str, Any]:
        """Remove the fix-pause label once a clean review covers the current head.

        The label only keeps dev-agents from changing a branch someone is working on, and a
        clean review leaves nothing to change, so it would only block auto-merge. A review with
        findings halts its head under the label (see repair_gate) and never counts as clean.
        """
        head_sha = str(meta.get("headRefOid", "unknown"))
        if not self._fix_paused(meta) or not self._has_completed_internal_review(number, head_sha):
            return meta
        label = self.config.fix_pause_label
        try:
            _pkg._run(self.project.repo, "gh", "pr", "edit", str(number), "--remove-label", label)
        except RuntimeError as error:
            _log(f"fix-pause-lift-failed pr={number} error={error}")
            return meta
        _log(f"fix-pause-lifted pr={number} head={head_sha[:12]}")
        _pkg._publish_pr_run_comment(
            self.project.repo, number, f"pr-review-{number}-{head_sha}", "fix-pause-lifted",
            f"### 🤖 `{label}` removed\n\nThe review of `{head_sha[:12]}` came back clean, so there is "
            "nothing left for dev-agents to fix. Auto-merge can go ahead once its other conditions hold.\n",
        )
        labels = [
            item for item in meta.get("labels") or []
            if not (isinstance(item, dict) and str(item.get("name", "")).lower() == label.strip().lower())
        ]
        return {**meta, "labels": labels}

    def _has_completed_internal_review(self, number: int, head_sha: str) -> bool:
        """Return whether the current head is covered by a completed review chain.

        A targeted post-fix review can finish by pushing the final fix commit.
        In that case the review run is keyed to the pre-fix head, while its
        ``review_exhausted_head_sha`` records the new head that was actually
        validated. Treat that explicit clean chain result as covering the
        current head too.
        """
        halted = [
            run
            for run in self.state.list_runs("pr-review", limit=None, pull_request=number)
            if run.metadata.get("review_halted")
        ]
        if any(
            run.metadata.get("head_sha") == head_sha or head_sha in (run.metadata.get("own_commits") or [])
            for run in halted
        ):
            return False
        review_run = self.state.load_run("pr-review", f"pr-review-{number}-{head_sha}")
        if review_run is not None and review_run.status == "completed":
            return True

        for candidate in self.state.list_runs("pr-review", limit=100):
            metadata = candidate.metadata
            if (
                candidate.status == "completed"
                and metadata.get("pull_request") == number
                and metadata.get("review_exhausted_head_sha") == head_sha
                and metadata.get("review_report_valid") is True
                and isinstance(metadata.get("review_report"), dict)
                and metadata["review_report"].get("verdict") == "clean"
            ):
                return True
        return False

    def reconcile(self) -> None:
        run_id = f"reconcile-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{time.time_ns()}"
        claim = self.state.claim_run(
            "pr-reconcile",
            run_id,
            metadata={"base_branch": self.config.base_branch, "trigger": "daemon"},
        )
        if not claim.claimed:
            return
        self.state.record_event("pr-reconcile", run_id, "reconcile", "started")
        try:
            raw = _pkg._run(
                self.project.repo,
                "gh",
                "pr",
                "list",
                "--base",
                self.config.base_branch,
                "--state",
                "open",
                "--json",
                "number,labels",
            )
            prs = json.loads(raw)
            if not isinstance(prs, list):
                raise TypeError("GitHub returned a non-list PR response")
            eligible = 0
            for pr in prs:
                if any(label.get("name", "").lower() == "paused" for label in pr.get("labels", [])):
                    continue
                number = pr.get("number")
                if isinstance(number, int):
                    eligible += 1
                    _pkg.Thread(target=self._handle_reconciled, args=(number,), daemon=True).start()
            self.state.record_event(
                "pr-reconcile",
                run_id,
                "reconcile",
                "jobs_dispatched",
                metadata={"open_prs": len(prs), "eligible_prs": eligible},
            )
            self.state.complete_run(
                "pr-reconcile",
                run_id,
                metadata={"open_prs": len(prs), "eligible_prs": eligible},
            )
        except Exception as error:  # noqa: BLE001 - a leaked "running" claim never
            # gets picked up again (nothing polls stale non-terminal reconcile rows),
            # and reconcile_loop below has no guard either, so anything narrower than
            # Exception here (e.g. a sqlite3.OperationalError under contention) used
            # to both strand this claim forever and kill the whole reconcile thread.
            self.state.record_event(
                "pr-reconcile", run_id, "reconcile", "failed", status="failed", metadata={"error": str(error)}
            )
            self.state.complete_run("pr-reconcile", run_id, status="failed", error=str(error))
            _log(f"reconcile-failed error={error}")

    def _handle_reconciled(self, number: int) -> None:
        """Run a reconciled PR without allowing worker errors to escape the thread."""
        try:
            self.handle(number)
        except Exception as error:  # noqa: BLE001 - daemon must keep reconciling other PRs
            _log(f"reconcile-pr-failed pr={number} error={error}")

    def reconcile_loop(self) -> None:
        while True:
            time.sleep(self.config.reconcile_interval_seconds)
            _log("reconcile-start")
            try:
                self.reconcile()
            except Exception as error:  # noqa: BLE001 - this loop must never die; a
                # silent thread death here means no PR is ever reconciled again for
                # the rest of the process's life, with nothing visibly wrong.
                _log(f"reconcile_loop error={error}")
