from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from dev_agents.config import CiWatchConfig
from dev_agents.workflows import ci_watch

CONFIG = CiWatchConfig(workflow="coverage.yml", branch="staging")
FAILING_LOG = (
    "job\tstep\t2026-01-01T00:00:00.0Z web test: ::error "
    "file=/srv/runner/_work/app/app/src/a.test.ts,title=[node] src/a.test.ts > adds%2C twice,"
    "line=3,column=1::boom\n"
)


def _run(number: int, conclusion: str, jobs: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": number,
        "conclusion": conclusion,
        "created_at": f"2026-01-{number:02d}T00:00:00Z",
        "html_url": f"https://example.test/runs/{number}",
        "head_sha": "a" * 40,
        "jobs": jobs or [conclusion],
    }


class FakeGitHub:
    def __init__(self, runs: list[dict[str, Any]], log: str = FAILING_LOG) -> None:
        self.runs = runs
        self.log = log
        self.issues: list[dict[str, Any]] = []
        self.calls: list[tuple[str, ...]] = []

    def json(self, _repo: Path, *args: str, **_: Any) -> Any:
        if args[0] == "issue":
            label = args[args.index("--label") + 1]
            return [i for i in self.issues if i["labels"][0]["name"] == label]
        if "/workflows/" in args[1]:
            return {"workflow_runs": self.runs}
        number = int(args[1].split("/")[-2])
        run = next(run for run in self.runs if run["id"] == number)
        return {"jobs": [{"id": number, "name": "test", "conclusion": c} for c in run["jobs"]]}

    def gh(self, _repo: Path, *args: str, **_: Any) -> str:
        if args[0] == "api":
            return self.log
        self.calls.append(args)
        return "https://example.test/issues/1"

    def created(self) -> list[tuple[str, ...]]:
        return [call for call in self.calls if call[:2] == ("issue", "create")]


@pytest.fixture
def check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def run(fake: FakeGitHub) -> list[str]:
        monkeypatch.setattr(ci_watch, "gh", fake.gh)
        monkeypatch.setattr(ci_watch, "gh_json", fake.json)
        return ci_watch.check_ci(tmp_path, "owner/app", CONFIG)

    return run


def _issue(state: str = "OPEN", closed_at: str | None = None) -> dict[str, Any]:
    return {
        "number": 7,
        "state": state,
        "closedAt": closed_at,
        "body": f"{ci_watch._marker(CONFIG)}\n- `src/a.test.ts: adds, twice`",
        "labels": [{"name": "ci-fix"}],
        "comments": [],
    }


def test_parse_failures_reads_vitest_bun_and_threshold_lines() -> None:
    log = FAILING_LOG + (
        "2026-01-01T00:00:00.0Z @x/y test: (fail) pacing > caps turns [0.34ms]\n"
        "2026-01-01T00:00:00.0Z ERROR: Coverage for lines (60%) does not meet global "
        "threshold (80%)\n"
    )

    assert ci_watch.parse_failures(log) == [
        "src/a.test.ts: adds, twice",
        "pacing > caps turns",
        "Coverage for lines (60%) does not meet global threshold (80%)",
    ]


def test_a_repeated_test_failure_opens_a_fixable_issue(check) -> None:
    fake = FakeGitHub([_run(2, "failure"), _run(1, "failure")])

    assert check(fake) == ["opened label=ci-fix url=https://example.test/issues/1"]
    assert "src/a.test.ts: adds, twice" in " ".join(fake.created()[0])


def test_one_failure_is_not_reported(check) -> None:
    fake = FakeGitHub([_run(2, "failure"), _run(1, "success")])

    assert check(fake) == ["no-action reason=below-threshold failures=1/2"]
    assert not fake.created()


def test_a_skipped_run_does_not_break_the_streak(check) -> None:
    runs = [_run(3, "failure"), _run(2, "success", ["success", "skipped"]), _run(1, "failure")]

    assert check(FakeGitHub(runs))[0].startswith("opened label=ci-fix")


def test_a_failure_without_a_test_is_left_to_a_person(check) -> None:
    fake = FakeGitHub([_run(2, "failure"), _run(1, "timed_out")], log="network down")

    assert check(fake)[0].startswith("opened label=ci-infra")


def test_an_open_issue_is_not_duplicated(check) -> None:
    fake = FakeGitHub([_run(2, "failure"), _run(1, "failure")])
    fake.issues = [_issue()]

    assert check(fake) == ["no-action reason=already-reported issue=7"]
    assert not fake.calls


def test_a_passing_run_closes_the_issue(check) -> None:
    fake = FakeGitHub([_run(2, "success")])
    fake.issues = [_issue()]

    assert check(fake) == ["closed issue=7"]


def test_runs_from_before_the_issue_closed_do_not_reopen_it(check) -> None:
    fake = FakeGitHub([_run(2, "failure"), _run(1, "failure")])
    fake.issues = [_issue("CLOSED", "2026-01-03T00:00:00Z")]

    assert check(fake) == ["no-action reason=no-new-runs"]
    assert not fake.created()
