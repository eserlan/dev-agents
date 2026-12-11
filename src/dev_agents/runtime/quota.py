"""Provider usage-limit gate shared by every daemon that runs agents on one account.

When a provider reports that the account is over its usage limit, every run started
before the quoted reset time fails the same way. Recording the reset time lets the
fixers skip claiming work (no attempt is counted, nothing is posted) and keeps a
quota outage from auto-pausing PRs and issues that did nothing wrong.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from pathlib import Path

# Codex: "You've hit your usage limit ... try again at 11:20 PM".
# Claude: "You've hit your limit · resets 11pm (Europe/Oslo)", also "your weekly limit" and
# "your 5-hour limit", and a reset on a later day as "resets Nov 24, 12am".
USAGE_LIMIT_PATTERN = re.compile(
    r"hit your (?:usage |weekly |5-hour |[\w-]+ )?limit"
    r"|usage limit reached"
    r"|quota exceeded"
    r"|out of (?:tokens|quota)"
    r"|insufficient[_ ]quota"
    r"|resource_exhausted",
    re.IGNORECASE,
)
_RESET_AT = re.compile(
    r"(?:try again at|resets)(?: ([A-Z][a-z]{2}) (\d{1,2}),)? (\d{1,2})(?::(\d{2}))?\s*([AP]M)?",
    re.IGNORECASE,
)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
# Used when the message names no reset time we can parse.
DEFAULT_BLOCK = timedelta(hours=1)


def quota_root() -> Path:
    return Path.home() / ".local/state/dev-agents/quota"


def usage_limit_reset(text: str, now: datetime) -> datetime | None:
    """Return when the usage limit in `text` lifts, or None if `text` reports no limit.

    The provider quotes a local wall-clock time; a time already past today means tomorrow.
    """
    if not USAGE_LIMIT_PATTERN.search(text):
        return None
    match = _RESET_AT.search(text)
    if match is None:
        return now + DEFAULT_BLOCK
    month, day = match.group(1), match.group(2)
    hour, minute, meridiem = int(match.group(3)), int(match.group(4) or 0), match.group(5)
    if meridiem:
        hour = hour % 12 + (12 if meridiem.upper() == "PM" else 0)
    if hour > 23 or minute > 59:
        return now + DEFAULT_BLOCK
    if month:
        if month.lower() not in _MONTHS:
            return now + DEFAULT_BLOCK
        try:
            reset = now.replace(month=_MONTHS.index(month.lower()) + 1, day=int(day), hour=hour,
                                minute=minute, second=0, microsecond=0)
        except ValueError:
            return now + DEFAULT_BLOCK
        # A date earlier in the year than today belongs to next year.
        return reset if reset > now else reset.replace(year=reset.year + 1)
    reset = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return reset if reset > now else reset + timedelta(days=1)


def record_quota_block(provider: str, until: datetime, root: Path | None = None) -> None:
    path = (root or quota_root()) / f"{provider}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"until": until.isoformat()}), encoding="utf-8")


def quota_blocked_until(
    provider: str, now: datetime | None = None, root: Path | None = None
) -> datetime | None:
    """Return the reset time while `provider` is over its usage limit, else None."""
    path = (root or quota_root()) / f"{provider}.json"
    try:
        until = datetime.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return until if until > (now or datetime.now().astimezone()) else None


def format_quota_exhaustion(
    providers: Iterable[str], now: datetime | None = None, root: Path | None = None
) -> str:
    """Format an explicit, human-readable summary of providers currently out of tokens/quota."""
    parts: list[str] = []
    for provider in providers:
        until = quota_blocked_until(provider, now=now, root=root)
        if until is not None:
            parts.append(f"{provider} (resets {until.isoformat()})")
        else:
            parts.append(f"{provider} (exhausted)")
    joined = ", ".join(parts) if parts else "none"
    return f"All configured providers are out of tokens/quota and cannot run this job: {joined}"
