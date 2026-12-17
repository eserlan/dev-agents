"""Turn repeated CI failures on a branch into GitHub issues.

GitHub holds all the state: the workflow's recent runs say whether it is failing, and a hidden
marker in each issue body says whether that failure has already been reported.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from dev_agents.config import CiWatchConfig
from dev_agents.runtime.github import gh, gh_json

_FAILED = {"failure", "timed_out"}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# vitest's GitHub reporter. Workspace runners prefix each line, so GitHub never turns these
# into annotations and they have to be read from the log.
_VITEST = re.compile(r"::error file=(?P<file>[^,]+),title=(?P<title>[^,]*),line=")
# bun test
_BUN = re.compile(r"Z (?:\S+ \S+: )?\(fail\) (?P<title>.+?)(?: \[[\d.]+m?s\])?$", re.MULTILINE)
_THRESHOLD = re.compile(r"Coverage for .+ does not meet .+ threshold.*")
_CHECKOUT = re.compile(r"^.*/_work/[^/]+/[^/]+/")
_MAX_LISTED = 20


def parse_failures(log: str) -> list[str]:
    """Return the failing tests and missed coverage thresholds named in a job log."""
    log = _ANSI.sub("", log)
    found = []
    for match in _VITEST.finditer(log):
        title = unquote(match["title"])
        found.append(f"{_CHECKOUT.sub('', match['file'])}: {title.split(' > ', 1)[-1]}")
    found += [match["title"] for match in _BUN.finditer(log)]
    found += [match[0].strip() for match in _THRESHOLD.finditer(log)]
    return list(dict.fromkeys(found))


def _job_log(repo: Path, slug: str, job_id: int) -> str:
    # Test runners colour their output; gh refuses to print that without the flag.
    return gh(
        repo,
        "api",
        f"repos/{slug}/actions/jobs/{job_id}/logs",
        "--allow-escape-sequences",
        timeout=180,
    )


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _recent_results(
    repo: Path, slug: str, config: CiWatchConfig, after: datetime | None
) -> list[dict[str, Any]]:
    """Return the newest runs that reached a verdict, newest first.

    A run with skipped jobs and no failed one (a schedule with nothing new to test, say) proves
    nothing either way and is ignored.
    """
    runs = gh_json(
        repo,
        "api",
        f"repos/{slug}/actions/workflows/{config.workflow}/runs"
        f"?branch={config.branch}&status=completed&per_page=30",
    )["workflow_runs"]
    results: list[dict[str, Any]] = []
    for run in runs:
        if after is not None and _time(run["created_at"]) <= after:
            break
        if run["conclusion"] not in _FAILED | {"success"}:
            continue
        jobs = gh_json(repo, "api", f"repos/{slug}/actions/runs/{run['id']}/jobs")["jobs"]
        failed = [job for job in jobs if job["conclusion"] in _FAILED]
        if not failed and any(job["conclusion"] != "success" for job in jobs):
            continue
        results.append({**run, "failed_jobs": failed})
        if len(results) == config.consecutive_failures:
            break
    return results


def _marker(config: CiWatchConfig) -> str:
    return f"<!-- dev-agents:ci-failure workflow={config.workflow} branch={config.branch} -->"


def _reported_issues(repo: Path, config: CiWatchConfig) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for label in (config.label, config.infra_label):
        issues += gh_json(
            repo,
            "issue",
            "list",
            "--state",
            "all",
            "--label",
            label,
            "--limit",
            "30",
            "--json",
            "number,state,body,closedAt,labels,comments",
        )
    return [issue for issue in issues if _marker(config) in str(issue.get("body", ""))]


def _bullets(failures: list[str]) -> str:
    listed = "\n".join(f"- `{item.replace('`', '')[:300]}`" for item in failures[:_MAX_LISTED])
    extra = len(failures) - _MAX_LISTED
    return listed + (f"\n- and {extra} more" if extra > 0 else "")


def _create(repo: Path, config: CiWatchConfig, label: str, title: str, text: str) -> str:
    gh(repo, "label", "create", label, "--color", "B60205", "--force")
    body = f"{_marker(config)}\n{text}"
    return gh(repo, "issue", "create", "--title", title, "--body", body, "--label", label)


def check_ci(repo: Path, slug: str, config: CiWatchConfig) -> list[str]:
    """Open, update or close the issue for one watched workflow; return what was done."""
    issues = _reported_issues(repo, config)
    open_issues = [issue for issue in issues if str(issue["state"]).upper() == "OPEN"]
    # Once an issue is closed, only runs started afterwards count: the runs that caused it
    # would otherwise reopen it before CI has had a chance to see the fix.
    closed = [_time(issue["closedAt"]) for issue in issues if issue.get("closedAt")]
    results = _recent_results(
        repo, slug, config, None if open_issues else max(closed, default=None)
    )
    if not results:
        return ["no-action reason=no-new-runs"]
    latest = results[0]
    if not latest["failed_jobs"]:
        for issue in open_issues:
            comment = f"`{config.workflow}` passed again: {latest['html_url']}"
            gh(repo, "issue", "close", str(issue["number"]), "--comment", comment)
        closed_now = [f"closed issue={issue['number']}" for issue in open_issues]
        return closed_now or ["no-action reason=passing"]
    if len(results) < config.consecutive_failures or not all(r["failed_jobs"] for r in results):
        streak = next((i for i, r in enumerate(results) if not r["failed_jobs"]), len(results))
        return [f"no-action reason=below-threshold failures={streak}/{config.consecutive_failures}"]

    per_run = [
        [
            failure
            for job in result["failed_jobs"]
            for failure in parse_failures(
                _job_log(repo, slug, job["id"])
            )
        ]
        for result in results
    ]
    # Only what failed every time: a test that fails once and passes next run is flaky.
    repeated = [item for item in per_run[0] if all(item in other for other in per_run[1:])]
    if not repeated and any(per_run):
        return ["no-action reason=flaky (no test failed every run)"]
    code = bool(repeated)
    label = config.label if code else config.infra_label
    existing = next(
        (
            issue
            for issue in open_issues
            if any(tag["name"] == label for tag in issue.get("labels", []))
        ),
        None,
    )
    if existing is not None:
        seen = str(existing["body"]) + "".join(str(c.get("body", "")) for c in existing["comments"])
        new = [item for item in repeated if item.replace("`", "")[:300] not in seen]
        if not new:
            return [f"no-action reason=already-reported issue={existing['number']}"]
        comment = f"Also failing now ({latest['html_url']}):\n\n{_bullets(new)}"
        gh(repo, "issue", "comment", str(existing["number"]), "--body", comment)
        return [f"commented issue={existing['number']}"]

    runs = "\n".join(f"- {result['html_url']} (`{result['head_sha'][:9]}`)" for result in results)
    intro = (
        f"`{config.workflow}` failed {len(results)} times in a row on `{config.branch}`.\n\n{runs}"
    )
    if code:
        title = f"CI: {config.workflow} is failing on {config.branch}"
        text = (
            f"{intro}\n\n## Failing every time\n\n{_bullets(repeated)}\n\n## Expected\n\n"
            "Find the change that broke these and fix the cause. Do not skip, delete or weaken "
            "tests, and do not lower coverage thresholds."
        )
    else:
        jobs = ", ".join(job["name"] for job in latest["failed_jobs"])
        title = f"CI: {config.workflow} is broken on {config.branch} (no failing test)"
        text = (
            f"{intro}\n\nFailed job: {jobs}. The log names no failing test or coverage "
            "threshold, so this looks like infrastructure and needs a person."
        )
    url = _create(repo, config, label, title, text)
    return [f"opened label={label} url={url}"]
