"""Spot review findings that keep coming back in the same place after each repair.

A narrow fix to one instance of a flawed approach (a heading filter that enumerates bad
Markdown, say) invites the next audit to find another variant, and the next repair to patch
that one: PR #5313 on Codex-Cryptica went through 17 audits that way. An area is a lens and a
file. Once audits of earlier heads have reported findings in an area RECURRENCE_THRESHOLD
times, the auditor is asked for the root cause there, and another finding in that area stops
automatic repair for a person to decide (see PrFixerService._fix).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from .audit import canonical_lens

#: Audited earlier heads with findings in one area before another finding there stops repairs.
RECURRENCE_THRESHOLD = 2


def finding_area(finding: dict[str, Any]) -> tuple[str, str]:
    """The (lens, file) a finding belongs to; its location starts with the file path."""
    category = str(finding.get("category") or "")
    lens = canonical_lens(category) or category.strip().lower()
    match = re.match(r"[^\s:()]+", str(finding.get("location") or "").strip())
    return lens, match.group(0) if match else ""


def recurring_areas(runs: Iterable[Any], current_head: str) -> dict[tuple[str, str], int]:
    """Areas where audits of at least RECURRENCE_THRESHOLD earlier heads reported findings.

    Each head counts once, whichever runs audited it (an initial audit and its retries, or a
    post-fix verification).
    """
    counts: Counter[tuple[str, str]] = Counter()
    seen: set[str] = set()
    for run in runs:
        head = str(run.metadata.get("head_sha") or "")
        report = run.metadata.get("audit_report")
        if not head or head == current_head or head in seen or not isinstance(report, dict):
            continue
        seen.add(head)
        counts.update({
            finding_area(finding) for finding in report.get("findings") or [] if isinstance(finding, dict)
        })
    return {area: count for area, count in counts.items() if count >= RECURRENCE_THRESHOLD and area[1]}


def recurring_hits(findings: Iterable[dict[str, Any]], areas: dict[tuple[str, str], int]) -> list[tuple[str, str]]:
    """The recurring areas this audit's findings fall in."""
    return sorted({finding_area(finding) for finding in findings} & set(areas))


def describe_areas(areas: Iterable[tuple[str, str]]) -> str:
    return ", ".join(f"{lens} in `{path}`" for lens, path in areas)
