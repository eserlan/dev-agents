"""GitHub CLI calls and PR feedback/report parsing.

Call sites for ``_run`` and ``repository_slug`` route through the ``dev_agents.pr_fixer``
package object (``_pkg``) rather than a plain local name. Tests monkeypatch these by their
dotted path on that package (e.g. ``monkeypatch.setattr("dev_agents.pr_fixer._run", ...)``),
which only affects attribute lookups made *through* the package object at call time --
not a name a submodule imported by value. Routing through ``_pkg`` keeps that patching
working the same way it did when everything lived in one module.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import dev_agents.pr_fixer as _pkg
from dev_agents.config import PrFixerConfig

from ._shared import REVIEW_REPORT_BEGIN, REVIEW_REPORT_END


def _run(repo: Path, *args: str, check: bool = True, timeout: float = 120) -> str:
    try:
        result = subprocess.run(
            args, cwd=repo, text=True, capture_output=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{' '.join(args)} timed out after {timeout:g}s") from error
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.strip()


def _feedback(repo: Path, number: int) -> tuple[dict[str, Any], list[str]]:
    meta = json.loads(
        _pkg._run(
            repo,
            "gh",
            "pr",
            "view",
            str(number),
            "--json",
            "number,author,headRefName,headRefOid,baseRefName,state,isDraft,labels,mergeable,mergeStateStatus,reviewDecision,reviews,commits,autoMergeRequest,url,body,statusCheckRollup,additions,deletions",
        )
    )
    slug = _pkg.repository_slug(repo)
    owner, name = slug.split("/", 1)
    threads_query = "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){closingIssuesReferences(first:10){nodes{labels(first:50){nodes{name}}}} reviewThreads(first:100){nodes{isResolved comments(first:1){nodes{databaseId}}}} reviewRequests(first:20){nodes{requestedReviewer{... on Bot{login} ... on User{login}}}} timelineItems(last:50,itemTypes:[REVIEW_REQUESTED_EVENT]){nodes{... on ReviewRequestedEvent{createdAt requestedReviewer{... on Bot{login} ... on User{login}}}}}}}}"
    threads = json.loads(
        _pkg._run(
            repo,
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={threads_query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={number}",
        )
    )
    checks = _settle_stale_pending_checks(
        _pull_request_checks(repo, number), meta.pop("statusCheckRollup", None) or []
    )
    for check in checks:
        if check.get("bucket") == "fail" or check.get("state") == "FAILURE":
            run_id = re.search(r"/runs/(\d+)", check.get("link", ""))
            if run_id:
                check["failureDetails"] = _pkg._run(
                    repo, "gh", "run", "view", run_id.group(1), "--log-failed", check=False
                )[-12000:]
    meta["checks"] = checks
    pull_request = threads.get("data", {}).get("repository", {}).get("pullRequest", {}) or {}
    meta["closingIssueLabels"] = sorted(
        {
            str(label.get("name", ""))
            for issue in (pull_request.get("closingIssuesReferences") or {}).get("nodes") or []
            for label in ((issue or {}).get("labels") or {}).get("nodes") or []
            if label.get("name")
        }
    )
    meta["copilotReviewRequestedAt"] = _pending_copilot_request(pull_request)
    nodes = (pull_request.get("reviewThreads") or {}).get("nodes", [])
    keys = [
        f"comment:{item['comments']['nodes'][0]['databaseId']}"
        for item in nodes
        if not item.get("isResolved") and item.get("comments", {}).get("nodes")
    ]
    keys += [
        f"review:{review['id']}"
        for review in meta.get("reviews", [])
        if review.get("state") == "CHANGES_REQUESTED"
    ]
    keys += [
        f"check:{meta['headRefOid']}:{item.get('workflow', '')}:{item['name']}:{item['state']}"
        for item in checks
        if item.get("bucket") == "fail" or item.get("state") == "FAILURE"
    ]
    if meta.get("mergeable") == "CONFLICTING" or meta.get("mergeStateStatus") == "DIRTY":
        keys.append(f"conflict:{meta['headRefOid']}")
    return meta, keys


def _infrastructure_failures(meta: dict[str, Any], keys: list[str], patterns: list[str]) -> dict[str, str]:
    """Failing-check feedback keys whose failed-job log matches an infrastructure pattern.

    Maps each such key to the matched pattern. Only check keys are considered; review comments,
    reviews and merge conflicts are always actionable.
    """
    lowered = [pattern.lower() for pattern in patterns if pattern]
    matches: dict[str, str] = {}
    for check in meta.get("checks", []):
        if not (check.get("bucket") == "fail" or check.get("state") == "FAILURE"):
            continue
        key = f"check:{meta['headRefOid']}:{check.get('workflow', '')}:{check['name']}:{check['state']}"
        details = str(check.get("failureDetails", "")).lower()
        pattern = next((p for p, low in zip(patterns, lowered, strict=False) if low in details), None)
        if key in keys and pattern:
            matches[key] = pattern
    return matches


def _is_issue_fix_pr(meta: dict[str, Any]) -> bool:
    """Identify PRs created by the label-driven issue fixer."""
    return bool(re.search(r"<!--\s*dev-agents:issue-fix\s+issue=\d+\b", str(meta.get("body", ""))))


def _pull_request_checks(repo: Path, number: int) -> list[dict[str, Any]]:
    """Read PR checks, allowing GitHub's normal pre-checks empty state."""
    try:
        raw = _pkg._run(
            repo, "gh", "pr", "checks", str(number), "--json", "name,state,bucket,workflow,link"
        )
    except RuntimeError as error:
        # gh exits non-zero when a PR has not received its first check yet. This
        # is expected during webhook/reconciliation races, not a daemon error.
        if str(error).startswith("no checks reported on the "):
            return []
        raise
    checks = json.loads(raw)
    if not isinstance(checks, list) or not all(isinstance(item, dict) for item in checks):
        raise RuntimeError("gh pr checks returned an invalid JSON payload")
    return checks


#: ``gh pr checks`` buckets for a check run's conclusion.
_CONCLUSION_BUCKETS = {
    "SUCCESS": "pass",
    "NEUTRAL": "pass",
    "SKIPPED": "skipping",
    "CANCELLED": "cancel",
}


def _settle_stale_pending_checks(
    checks: list[dict[str, Any]], rollup: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Take the conclusion of a check that GitHub left marked as running.

    GitHub sometimes records a conclusion and completion time on a check run but never moves
    its status off ``IN_PROGRESS``. ``gh pr checks`` reports it as pending for good, while the
    merge state and branch protection already count its conclusion. Without this, auto-merge
    waits forever on a check that has finished.
    """
    concluded = {
        (str(item.get("workflowName") or ""), str(item.get("name") or "")): str(item["conclusion"]).upper()
        for item in rollup
        if item.get("__typename") == "CheckRun" and item.get("conclusion") and item.get("completedAt")
    }
    for check in checks:
        if check.get("bucket") != "pending":
            continue
        conclusion = concluded.get((str(check.get("workflow") or ""), str(check.get("name") or "")))
        if conclusion:
            check["state"] = conclusion
            check["bucket"] = _CONCLUSION_BUCKETS.get(conclusion, "fail")
    return checks


def _coerce_finding_aliases(item: dict[str, Any]) -> dict[str, Any]:
    """Fill in a missing canonical field from a common near-miss synonym.

    A prompt example can lower how often the agent invents its own field
    names, but it cannot guarantee compliance -- this meets it partway for the
    recoverable cases (the content is there, just mislabeled), without
    fabricating anything for fields that are genuinely absent (those still
    correctly fail validation below; there is no synonym worth guessing at
    for "category" or "remediation", since a wrong guess there would be worse
    than rejecting the report and retrying).
    """
    coerced = dict(item)
    if "location" not in coerced:
        file = coerced.get("file") or coerced.get("path")
        line = coerced.get("line")
        if isinstance(file, str) and file:
            coerced["location"] = f"{file}:{line}" if line not in (None, "") else file
    if "impact" not in coerced:
        for alias in ("message", "description", "summary"):
            candidate = coerced.get(alias)
            if isinstance(candidate, str) and candidate:
                coerced["impact"] = candidate
                break
    return coerced


def _normalise_review_report(value: Any) -> dict[str, Any] | None:
    """Validate the review JSON without retaining unbounded agent output."""
    if not isinstance(value, dict) or value.get("verdict") not in {"clean", "findings", "disputed"}:
        return None
    findings = value.get("findings")
    categories = value.get("categories_checked")
    validation = value.get("validation")
    fixes = value.get("fixes")
    required_finding_fields = {"severity", "category", "location", "impact", "remediation"}
    if isinstance(findings, list):
        findings = [
            _coerce_finding_aliases(item) if isinstance(item, dict) else item
            for item in findings
        ]
    if not isinstance(findings, list) or not all(
        isinstance(item, dict)
        and required_finding_fields <= set(item)
        and all(isinstance(item[field], str) for field in required_finding_fields)
        for item in findings
    ):
        return None
    if not isinstance(categories, list) or not all(isinstance(item, str) for item in categories):
        return None
    if not isinstance(validation, list) or not all(isinstance(item, str) for item in validation):
        return None
    if not isinstance(fixes, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("location"), str)
        and isinstance(item.get("summary"), str)
        for item in fixes
    ):
        return None
    if value["verdict"] == "disputed" and (fixes or not validation or not findings):
        return None
    return {
        "verdict": value["verdict"],
        "findings": [
            {field: item[field] for field in required_finding_fields}
            for item in findings
        ],
        "categories_checked": categories,
        "validation": validation,
        "fixes": [
            {"location": item["location"], "summary": item["summary"]}
            for item in fixes
        ],
    }


def _agent_report(log_path: Path) -> dict[str, Any]:
    """Extract the bounded human and structured review result from an agent log."""
    try:
        output = log_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if REVIEW_REPORT_BEGIN not in output or REVIEW_REPORT_END not in output:
        return {}
    report = output.rsplit(REVIEW_REPORT_BEGIN, 1)[1].split(REVIEW_REPORT_END, 1)[0]
    values: dict[str, Any] = {}
    structured_json: str | None = None
    for line in report.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        normalized_key = key.strip().upper()
        if normalized_key in {"FINDINGS", "FIXES"}:
            values[normalized_key.lower()] = value.strip()
        elif normalized_key == "REPORT_JSON":
            structured_json = value.strip()
    if structured_json is None:
        values["report_valid"] = False
        values["report_error"] = "REPORT_JSON was not emitted"
        return values
    try:
        parsed = json.loads(structured_json)
    except json.JSONDecodeError:
        values["report_valid"] = False
        values["report_error"] = "REPORT_JSON was not valid JSON"
        return values
    normalized = _normalise_review_report(parsed)
    if normalized is None:
        values["report_valid"] = False
        values["report_error"] = "REPORT_JSON did not match the review schema"
        return values
    values["review_report"] = normalized
    values["report_valid"] = True
    return values


def _findings_summary(report: dict[str, Any], default: str) -> str:
    """Render structured findings compactly for a PR comment."""
    summary = report.get("findings")
    if isinstance(summary, str) and summary.strip():
        return summary.strip()
    if not isinstance(summary, list) or not summary:
        return default
    items = [
        f"{item['severity']} `{item['location']}`: {item['impact']}"
        for item in summary[:5]
        if isinstance(item, dict)
        and all(isinstance(item.get(field), str) for field in ("severity", "location", "impact"))
    ]
    return "; ".join(items) if items else default


def _external_agent_commit(meta: dict[str, Any], config: PrFixerConfig) -> str | None:
    """Return the latest commit author when an external agent owns the PR head."""
    if not config.pause_on_external_agent_commits:
        return None
    configured = {
        login.strip().lower() for login in config.external_agent_logins if login.strip()
    }
    commits = meta.get("commits")
    if not configured or not isinstance(commits, list) or not commits:
        return None
    latest = commits[-1]
    if not isinstance(latest, dict):
        return None
    authors = latest.get("authors")
    if not isinstance(authors, list):
        return None
    for author in authors:
        if not isinstance(author, dict):
            continue
        login = str(author.get("login") or "").strip()
        if login.lower() in configured:
            return login
    return None


def _review_handoff_agent(meta: dict[str, Any], config: PrFixerConfig) -> str | None:
    """Name the agent that repairs this PR's review findings itself, if one owns it.

    Matches the head branch prefix (a Claude Code session names its branches `claude/...`,
    even when its early commits are authored as the user) or any commit authored by a
    configured login.
    """
    branch = str(meta.get("headRefName") or "")
    for prefix in config.review_handoff_branch_prefixes:
        if prefix and branch.startswith(prefix):
            return prefix.rstrip("/")
    configured = {login.strip().lower() for login in config.review_handoff_logins if login.strip()}
    for commit in meta.get("commits") or []:
        for author in (commit.get("authors") or []) if isinstance(commit, dict) else []:
            login = str(author.get("login") or "").strip() if isinstance(author, dict) else ""
            if login.lower() in configured:
                return login
    return None


def _pending_copilot_request(pull_request: dict[str, Any]) -> str | None:
    """When a still-pending Copilot review was last requested, if one is pending.

    Without Copilot quota GitHub makes no request at all, so a pending request means a review
    is on its way (they arrive within about ten minutes).
    """
    def login(node: Any) -> str:
        reviewer = (node or {}).get("requestedReviewer") or {}
        return str(reviewer.get("login") or "").lower()

    pending = [login(node) for node in (pull_request.get("reviewRequests") or {}).get("nodes") or []]
    if not any("copilot" in name for name in pending):
        return None
    requested = [
        str(node.get("createdAt"))
        for node in (pull_request.get("timelineItems") or {}).get("nodes") or []
        if "copilot" in login(node) and node.get("createdAt")
    ]
    return max(requested, default=None)


def _has_copilot_review(meta: dict[str, Any], head_sha: str | None = None) -> bool:
    """Return whether GitHub has a submitted review from a Copilot account.

    With ``head_sha``, only a review of that commit counts: a review of an earlier commit
    says nothing about what was pushed after it.
    """
    for review in meta.get("reviews", []):
        if not isinstance(review, dict):
            continue
        if head_sha is not None and (review.get("commit") or {}).get("oid") != head_sha:
            continue
        author = review.get("author")
        login = author.get("login", "") if isinstance(author, dict) else str(author or "")
        state = str(review.get("state", "")).upper()
        if "copilot" in login.lower() and state not in {"PENDING", "DISMISSED"}:
            return True
    return False


def _review_is_due(meta: dict[str, Any], config: PrFixerConfig) -> bool:
    """Check the settled-PR conditions for an internal review pass."""
    if (
        meta.get("state") != "OPEN"
        or meta.get("baseRefName") != config.base_branch
        or meta.get("isDraft")
        or meta.get("mergeable") != "MERGEABLE"
        or meta.get("reviewDecision") == "CHANGES_REQUESTED"
    ):
        return False
    checks = meta.get("checks", [])
    if not isinstance(checks, list):
        return False
    return not any(
        item.get("bucket") in {"fail", "pending"}
        or item.get("state")
        in {"FAILURE", "ERROR", "CANCELLED", "PENDING", "IN_PROGRESS", "QUEUED"}
        for item in checks
        if isinstance(item, dict)
    )
