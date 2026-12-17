import subprocess
from pathlib import Path

from dev_agents.config import PrFixerConfig, ProjectConfig
from dev_agents.pr_fixer import PrFixerService
from dev_agents.pr_fixer.incremental import changed_since
from dev_agents.pr_fixer.prompts import _review_prompt
from dev_agents.runtime import StateRepository


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "staging")
    _commit(repo, {"base.txt": "base"}, "base")
    _git(repo, "checkout", "-qb", "feature")
    return repo


def test_only_pr_files_changed_since_the_audit_are_in_scope(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    audited = _commit(repo, {"a.ts": "1", "b.ts": "1", "c.ts": "1"}, "pr")
    _git(repo, "checkout", "-q", "staging")
    _commit(repo, {"base.txt": "newer base"}, "base moves on")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "merge", "-q", "staging", "-m", "merge base")
    head = _commit(repo, {"b.ts": "2"}, "author follow-up")

    # The base merge brought in base.txt, but that is not a change to the PR itself.
    assert changed_since(repo, audited, head, "staging") == ["b.ts"]


def test_large_unchanged_or_unavailable_diffs_fall_back_to_a_full_audit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    audited = _commit(repo, {"a.ts": "1", "b.ts": "1"}, "pr")
    rewritten = _commit(repo, {"a.ts": "2", "b.ts": "2"}, "rewrite")

    assert changed_since(repo, audited, rewritten, "staging") is None
    assert changed_since(repo, audited, audited, "staging") is None
    assert changed_since(repo, "0" * 40, rewritten, "staging") is None


def test_a_new_head_is_planned_against_the_latest_initial_audit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    database = tmp_path / "state.db"
    state = StateRepository(database, "demo", repo)
    report = {"verdict": "findings", "findings": [{"location": "a.ts:1"}]}
    for run_id, head, round_, audit in [
        ("pr-review-42-first", "first-sha", 0, {"verdict": "clean", "findings": []}),
        ("pr-review-42-second", "second-sha", 0, report),
        ("pr-review-42-second-r1", "second-fix-sha", 1, {"verdict": "clean", "findings": []}),
    ]:
        state.claim_run("pr-review", run_id, metadata={"pull_request": 42, "head_sha": head,
                                                       "review_round": round_, "review_chain_id": run_id})
        state.complete_run("pr-review", run_id, status="completed",
                           metadata={"audit_report": audit, "reviewed_head_sha": head})
    service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"),
                             PrFixerConfig(state_path=database))

    plan = service._review_plan(42, "third-sha")

    assert plan is not None
    assert (plan["round"], plan["scope"]) == (0, "incremental")
    # A targeted round only re-checked earlier findings, so the baseline is the latest full audit.
    assert (plan["parent_run_id"], plan["parent_sha"], plan["prior_report"]) == (
        "pr-review-42-second", "second-sha", report)


def test_a_push_after_a_fix_pause_is_scoped_but_one_after_a_real_halt_is_not(tmp_path: Path) -> None:
    """pause:fix only withholds the repair; a halt over recurring findings asks for a fresh look."""
    report = {"verdict": "findings", "findings": [{"location": "a.ts:1"}]}
    for halt, paused, expected in [
        ("fixing paused by the pause:fix label; findings retained", True, "incremental"),
        ("findings keep recurring in data-integrity in `a.ts`", False, "full"),
    ]:
        repo = tmp_path / f"repo-{expected}"
        repo.mkdir()
        database = repo / "state.db"
        state = StateRepository(database, "demo", repo)
        state.claim_run("pr-review", "pr-review-42-first", metadata={
            "pull_request": 42, "head_sha": "first-sha", "review_round": 0,
            "review_chain_id": "pr-review-42-first"})
        state.complete_run("pr-review", "pr-review-42-first", status="completed", metadata={
            "audit_report": report, "reviewed_head_sha": "first-sha",
            "review_halted": halt, "review_fix_paused": paused})
        service = PrFixerService("demo", ProjectConfig(repo=repo, github="owner/repo"),
                                 PrFixerConfig(state_path=database))

        plan = service._review_plan(42, "human-sha", human_head=True)

        assert plan is not None and plan["scope"] == expected
        assert service._review_plan(42, "bot-sha") is None


def test_scoped_prompt_names_the_changed_files_and_carries_the_prior_findings(tmp_path: Path) -> None:
    prior = {"verdict": "findings", "findings": [{"location": "a.ts:1", "impact": "GM notes leak"}]}
    scoped = _review_prompt(tmp_path, 42, {}, "staging", [], parent_sha="old-sha", prior_report=prior,
                            changed_files=["b.ts"])
    full = _review_prompt(tmp_path, 42, {}, "staging", [])

    assert "fully audited at `old-sha`" in scoped
    assert "b.ts" in scoped
    assert "GM notes leak" in scoped
    assert "premise-inversion" in scoped
    assert "fully audited" not in full
