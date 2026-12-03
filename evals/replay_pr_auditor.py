"""Audit original historical PR snapshots without fixing them or publishing comments.

Each case is audited once per ``--efforts`` setting, so settings can be compared on detection,
wall-clock time and tokens. The default effort is the one production audits use.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from dev_agents.config import load_projects_config, select_project
from dev_agents.pr_fixer.audit import (
    audit_json_schema,
    compare_reference_comments,
    parse_audit_report,
)
from dev_agents.pr_fixer.prompts import _review_prompt
from dev_agents.runtime import run_agent
from dev_agents.runtime.github import gh_json


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()


def tokens_used(log: Path) -> int | None:
    """The total Codex prints after its final message ("tokens used" then the count)."""
    match = re.search(r"tokens used\s*\n\s*([\d,]+)", log.read_text(errors="replace"))
    return int(match.group(1).replace(",", "")) if match else None


def audited_head(project: Any, number: int, case: dict[str, Any]) -> str:
    """The revision to audit: the case's own head, else the one Copilot first reviewed."""
    if case.get("head"):
        return str(case["head"])
    reviews = gh_json(project.repo, "api", f"repos/{project.github}/pulls/{number}/reviews", "--paginate", "--slurp")
    reference = next(review for page in reviews for review in page if "copilot" in review["user"]["login"].lower())
    return str(reference["commit_id"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--cases", type=Path, default=Path(__file__).parent / "pr-audit/cases.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--efforts", nargs="+", help="reasoning efforts to compare (default: production's)")
    parser.add_argument("--only", type=int, nargs="+", help="replay only these PR numbers")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    project = select_project(load_projects_config(args.config), args.project)
    settings = project.pr_fixer
    if settings is None:
        parser.error("project must configure pr_fixer")
    efforts = args.efforts or [settings.review_reasoning_effort or settings.reasoning_effort]
    args.output.mkdir(parents=True, exist_ok=True)
    cases = [case for case in json.loads(args.cases.read_text()) if not args.only or case["pr"] in args.only]

    def replay(case: dict[str, Any], effort: str) -> dict[str, Any]:
        number = case["pr"]
        out = args.output / effort
        out.mkdir(parents=True, exist_ok=True)
        pr = gh_json(project.repo, "api", f"repos/{project.github}/pulls/{number}")
        head = audited_head(project, number, case)
        merge = gh_json(project.repo, "api", f"repos/{project.github}/commits/{pr['merge_commit_sha']}")
        before_merge = merge["parents"][0]["sha"]
        with tempfile.TemporaryDirectory(prefix=f"dev-agents-audit-{number}-") as temporary:
            checkout = Path(temporary) / "repo"
            subprocess.run(["git", "clone", "--shared", "--no-checkout", str(project.repo), str(checkout)], check=True, capture_output=True)
            git(checkout, "remote", "set-url", "origin", git(project.repo, "remote", "get-url", "origin"))
            git(checkout, "fetch", "origin", head, before_merge, "--no-tags")
            base = git(checkout, "merge-base", head, before_merge)
            git(checkout, "update-ref", f"refs/remotes/origin/{settings.base_branch}", base)
            git(checkout, "checkout", "--detach", head)
            diff = git(checkout, "diff", f"{base}...HEAD")
            (out / f"pr-{number}.diff").write_text(diff)
            prompt = _review_prompt(checkout, number, {"headRefOid": head, "headRefName": "historical-snapshot", "url": pr["html_url"], "body": pr.get("body", "")}, settings.base_branch, [], run_id=f"replay-pr-{number}-{head}")
            prompt += "\nReplay isolation: use only this checked-out snapshot and bundled guidance. Do not retrieve GitHub review comments, later issues, newer source or PR discussion. The original reviewer feedback is withheld for evaluation."
            (out / f"pr-{number}.prompt.txt").write_text(prompt)
            schema = out / f"pr-{number}.schema.json"
            schema.write_text(audit_json_schema())
            output = out / f"pr-{number}.audit.json"
            log = out / f"pr-{number}.log"
            started = time.monotonic()
            result = run_agent("codex", prompt, cwd=checkout, log_path=log, timeout_seconds=settings.timeout_minutes * 60, model=settings.model, reasoning_effort=effort, read_only=True, last_message_path=output, output_schema_path=schema)
            seconds = round(time.monotonic() - started)
            if result.returncode != 0 or result.timed_out:
                raise RuntimeError("read-only auditor execution failed")
            if git(checkout, "status", "--porcelain") or git(checkout, "rev-parse", "HEAD") != head:
                raise RuntimeError("auditor mutated the replay snapshot")
            audit = parse_audit_report(output, initial=True)
        # Reference review data is compared only after the independent auditor has finished.
        pages = gh_json(project.repo, "api", f"repos/{project.github}/pulls/{number}/comments", "--paginate", "--slurp")
        comparison = compare_reference_comments(audit.model_dump(), [c for page in pages for c in page], head)
        (out / f"pr-{number}.comparison.json").write_text(json.dumps(comparison, indent=2))
        matched = any(
            re.search(case["location"], finding.location, re.IGNORECASE)
            and re.search(case["impact"], f"{finding.evidence} {finding.impact} {finding.remediation}", re.IGNORECASE)
            for finding in audit.findings
        )
        return {"pr": number, "effort": effort, "head_sha": head, "base_sha": base, "verdict": audit.verdict,
                "findings_count": len(audit.findings), "expected_defect_detected": matched,
                "seconds": seconds, "tokens": tokens_used(log), "diff_lines": diff.count("\n"),
                "status": "passed" if matched else "failed", "copilot_overlap": comparison}

    def safe_replay(job: tuple[dict[str, Any], str]) -> dict[str, Any]:
        case, effort = job
        try:
            return replay(case, effort)
        except Exception as error:  # noqa: BLE001 - retain independent results for every benchmark
            return {"pr": case["pr"], "effort": effort, "status": "failed", "reason": str(error)}

    jobs = [(case, effort) for case in cases for effort in efforts]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(safe_replay, jobs))
    (args.output / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"{'PR':>6} {'effort':>7} {'found':>5} {'findings':>8} {'min':>5} {'ktokens':>7}")
    for row in results:
        found = "error" if "reason" in row else ("yes" if row["expected_defect_detected"] else "no")
        minutes = f"{row['seconds'] / 60:.1f}" if "seconds" in row else "-"
        ktokens = f"{row['tokens'] / 1000:.0f}" if row.get("tokens") else "-"
        print(f"{row['pr']:>6} {row['effort']:>7} {found:>5} {row.get('findings_count', '-'):>8} {minutes:>5} {ktokens:>7}")
    for effort in efforts:
        rows = [row for row in results if row["effort"] == effort and "seconds" in row]
        if rows:
            detected = sum(row["expected_defect_detected"] for row in rows)
            print(f"{effort}: detected {detected}/{len(rows)}, "
                  f"total {sum(row['seconds'] for row in rows) / 60:.0f} min, "
                  f"{sum(row.get('tokens') or 0 for row in rows) / 1000:.0f}k tokens")
    if any(result["status"] == "failed" for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
