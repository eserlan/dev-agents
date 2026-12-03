"""Measure what happened to initial-audit findings, and grade a sample of them by hand.

No model is called. Outcomes come from the daemon's state database:

- ``verified``: the fixer repaired the PR and the chain's last targeted round came back clean.
- ``unresolved``: repairs were pushed, but no targeted round has verified them clean.
- ``disputed``: the fixer challenged the audit, which halts the PR for a person.
- ``paused``: fixing was paused, so nothing was repaired.
- ``not_repaired``: no repair was pushed (for example the run failed or was superseded).

An automatic outcome is not proof a finding was right: a fixer can "repair" a non-defect and a
verifier can accept it. Precision needs a person's judgement, so ``--sample`` writes findings to a
JSONL file with an empty ``grade`` for you to fill in (``correct``, ``false-positive`` or ``nit``),
and ``--grades`` reports precision from that file.

    .venv/bin/python evals/finding_outcomes.py --db ~/.local/state/dev-agents/codex-cryptica/pr-fixer-state.db
    .venv/bin/python evals/finding_outcomes.py --db ... --sample 40 --out grades.jsonl
    .venv/bin/python evals/finding_outcomes.py --grades grades.jsonl
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from dev_agents.pr_fixer.audit import canonical_lens

GRADES = {"correct", "false-positive", "nit"}


def _outcome(initial: dict[str, Any], rounds: list[dict[str, Any]]) -> str:
    halted = str(initial.get("review_halted") or "")
    if halted.startswith("fixer disputed"):
        return "disputed"
    if halted.startswith("fixing paused"):
        return "paused"
    if not initial.get("review_fix_pushed"):
        return "not_repaired"
    verdicts = [(r.get("review_report") or {}).get("verdict") for r in rounds if r.get("review_report_valid")]
    return "verified" if verdicts and verdicts[-1] == "clean" else "unresolved"


def load_findings(db: Path, since: str) -> list[dict[str, Any]]:
    """Every finding of a valid initial audit, with its PR, head, run and outcome."""
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    runs = [
        (run_id, json.loads(metadata or "{}"))
        for run_id, metadata in connection.execute(
            "SELECT run_id, metadata FROM runs WHERE workflow = 'pr-review' AND started_at >= ? ORDER BY started_at",
            (since,),
        )
    ]
    targeted: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for _, metadata in runs:
        if (metadata.get("review_round") or 0) > 0:
            targeted[str(metadata.get("review_chain_id"))].append(metadata)
    findings = []
    for run_id, metadata in runs:
        report = metadata.get("audit_report")
        if metadata.get("review_round") != 0 or not isinstance(report, dict):
            continue
        outcome = _outcome(metadata, targeted.get(str(metadata.get("review_chain_id") or run_id), []))
        for finding in report.get("findings") or []:
            findings.append({
                "pr": metadata.get("pull_request"), "head_sha": metadata.get("head_sha"), "run_id": run_id,
                "outcome": outcome, "severity": finding.get("severity"), "category": finding.get("category"),
                "location": finding.get("location"), "impact": finding.get("impact"),
                "evidence": finding.get("evidence"), "remediation": finding.get("remediation"),
            })
    return findings


def _table(title: str, rows: dict[str, Counter[str]], columns: list[str]) -> None:
    print(f"\n{title:<22}" + "".join(f"{c:>14}" for c in columns) + f"{'total':>8}")
    for key, counts in sorted(rows.items(), key=lambda item: -sum(item[1].values())):
        print(f"{key:<22}" + "".join(f"{counts[c]:>14}" for c in columns) + f"{sum(counts.values()):>8}")


def report_outcomes(findings: list[dict[str, Any]]) -> None:
    columns = ["verified", "unresolved", "disputed", "paused", "not_repaired"]
    by_severity: dict[str, Counter[str]] = defaultdict(Counter)
    by_category: dict[str, Counter[str]] = defaultdict(Counter)
    for finding in findings:
        by_severity[str(finding["severity"])][finding["outcome"]] += 1
        by_category[canonical_lens(str(finding["category"])) or "other"][finding["outcome"]] += 1
    print(f"{len(findings)} findings from initial audits")
    _table("severity", by_severity, columns)
    _table("lens", by_category, columns)


def report_grades(path: Path) -> None:
    graded = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    graded = [row for row in graded if row.get("grade") in GRADES]
    if not graded:
        raise SystemExit(f"no graded rows in {path}; set each grade to one of {sorted(GRADES)}")
    rows: dict[str, Counter[str]] = defaultdict(Counter)
    for row in graded:
        rows["all"][row["grade"]] += 1
        rows[f"severity {row['severity']}"][row["grade"]] += 1
        rows[f"outcome {row['outcome']}"][row["grade"]] += 1
    _table("graded", rows, sorted(GRADES))
    total = rows["all"]
    print(f"\nprecision (correct / graded): {total['correct'] / len(graded):.0%} of {len(graded)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", type=Path, help="the project's pr-fixer-state.db")
    parser.add_argument("--since", default="2000-01-01", help="only runs started on or after this date")
    parser.add_argument("--sample", type=int, help="write this many random findings for grading")
    parser.add_argument("--out", type=Path, help="JSONL file for --sample")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--grades", type=Path, help="report precision from a graded JSONL file")
    args = parser.parse_args()
    if args.grades:
        report_grades(args.grades)
        return
    if not args.db:
        parser.error("--db is required unless --grades is given")
    findings = load_findings(args.db.expanduser(), args.since)
    if args.sample:
        if not args.out:
            parser.error("--sample needs --out")
        if args.out.exists():
            parser.error(f"{args.out} exists; grades would be overwritten")
        sample = random.Random(args.seed).sample(findings, min(args.sample, len(findings)))
        args.out.write_text("".join(json.dumps({**row, "grade": "", "note": ""}) + "\n" for row in sample))
        print(f"wrote {len(sample)} findings to {args.out}; fill in each grade, then run --grades {args.out}")
        return
    report_outcomes(findings)


if __name__ == "__main__":
    main()
