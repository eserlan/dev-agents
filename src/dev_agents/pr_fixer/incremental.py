"""Scope a repeat audit to the PR files that changed since the last audited head.

A PR's content is compared at the file level: each file's blob relative to its merge base with
the target branch, so merging or rebasing onto a newer base does not count as a change. The
scope is only a focus for the auditor, which still reads the whole repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

# Above this share of the PR's files changed, a scoped review would cover most of the PR anyway,
# and cross-file interactions with the remainder are harder to bound; run a full audit instead.
MAX_CHANGED_FRACTION = 0.5


def _git(repo: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=120, check=False
    )
    return result.stdout if result.returncode == 0 else None


def pr_file_blobs(repo: Path, head: str, base_ref: str) -> dict[str, str] | None:
    """Each file the PR at ``head`` changes, mapped to its blob (a deletion maps to all zeros)."""
    merge_base = _git(repo, "merge-base", base_ref, head)
    if merge_base is None:
        return None
    raw = _git(repo, "diff", "--raw", "--no-abbrev", "--no-renames", merge_base.strip(), head)
    if raw is None:
        return None
    blobs: dict[str, str] = {}
    for line in raw.splitlines():
        meta, _, path = line.partition("\t")
        fields = meta.split()
        if path and len(fields) >= 4:
            blobs[path] = fields[3]
    return blobs


def changed_since(repo: Path, parent: str, head: str, base_ref: str) -> list[str] | None:
    """PR files whose content differs between the audited ``parent`` and ``head``.

    None means a scoped audit is unsuitable: a commit is unavailable (for example after a force
    push), nothing in the PR changed, or too much of it changed to scope the review usefully.
    """
    before = pr_file_blobs(repo, parent, base_ref)
    after = pr_file_blobs(repo, head, base_ref)
    if not before or not after:
        return None
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    if not changed or len(changed) > MAX_CHANGED_FRACTION * len(after):
        return None
    return changed
