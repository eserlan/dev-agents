"""Local release content generation: evaluator/writer passes and derivation.

The generic orchestration lives here; product-specific wording comes from
prompt templates in the target checkout (``docs/release-comms/*.md``) with
built-in fallbacks, so target repositories keep their own voice.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dev_agents.config import InstagramHashtagsConfig
from dev_agents.runtime import repo_git_lock, run_agent, run_with_fallback


@dataclass(frozen=True)
class ReleaseFeature:
    name: str
    why_users_care: str
    bluesky_worthy: bool = False


@dataclass(frozen=True)
class EvaluatorResult:
    postworthy: bool
    reason: str
    importance: str = "medium"
    features: list[dict[str, Any]] = field(default_factory=list)
    recommended_channels: list[str] = field(default_factory=list)
    # A short note about notable technical changes (performance, storage, sync internals, ...).
    # It is sent only to the project's own Discord, never to a public channel, and it is
    # independent of ``postworthy``, which concerns public announcements.
    internal_note: str = ""


@dataclass(frozen=True)
class WriterResult:
    # Kept for state-file compatibility. Discord is derived from Bluesky copy
    # at publication time and this field is intentionally ignored.
    bluesky: list[dict[str, str]] = field(default_factory=list)
    # Threads copy is adapted separately from Bluesky so the provider can keep
    # the same release facts and canonical page link without cross-posting text.
    threads: list[dict[str, str]] = field(default_factory=list)
    github_discussions: list[dict[str, str]] = field(default_factory=list)
    # Content-image posts are Instagram-only and are discovered from deployed
    # article/answer metadata, independently of release announcement copy.
    instagram: list[dict[str, str]] = field(default_factory=list)
    discord: str | None = None


@dataclass(frozen=True)
class ReleaseDelta:
    """Read-only facts about what changed between two SHAs."""

    new_sha: str
    previous_sha: str | None
    commits: list[str]
    files_changed: list[str]
    diff_stat: str


BLUESKY_CHARACTER_LIMIT = 300
SKILLS_DIR = Path(__file__).resolve().parents[3] / "skills"


def load_skill_prompt(skill_id: str) -> str:
    """Load a skill body for prompt rendering, minus its frontmatter."""
    if not re.fullmatch(r"[a-z0-9_-]+", skill_id):
        raise ValueError(f"invalid skill id: {skill_id!r}")
    text = (SKILLS_DIR / skill_id / "SKILL.md").read_text(encoding="utf-8")
    if text.startswith("---"):
        return text.split("---", 2)[2].lstrip("\n")
    return text


def _json_object(candidate: str) -> dict[str, Any] | None:
    match = re.search(r"\{[\s\S]*\}", candidate)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def extract_json_block(text: str) -> dict[str, Any] | None:
    """Extract the agent's json answer from a log (fenced or unfenced).

    Agent logs echo the prompt, whose shape example sits before the real answer,
    so the last parseable line-start ```json fence wins.
    """
    fences = re.findall(r"^```json[ \t]*\n([\s\S]*?)^```", text, re.IGNORECASE | re.MULTILINE)
    for candidate in reversed(fences):
        data = _json_object(candidate)
        if data is not None:
            return data
    return None if fences else _json_object(text)


def render_template(template: str, context: dict[str, str]) -> str:
    """Substitute ``{key}`` placeholders, leaving unknown braces intact."""
    rendered = template
    for key, value in context.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _git_text(repo: Path, args: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"git {' '.join(args)} failed: {error}") from error
    if proc.returncode:
        message = proc.stderr.strip() or proc.stdout.strip() or "git command failed"
        raise RuntimeError(f"git {' '.join(args)} failed: {message}")
    return proc.stdout.strip()


def _sha_present(repo: Path, sha: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", sha],
            cwd=repo,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def ensure_shas_present(
    repo: Path,
    new_sha: str,
    previous_sha: str | None = None,
    timeout_seconds: float = 120,
) -> None:
    """Fetch from origin so delta SHAs resolve locally.

    The daemon works in a long-lived checkout that may predate the release.
    ``git fetch`` only adds objects and moves remote-tracking refs; it never
    touches the working tree. Fetch failures are ignored so the subsequent
    git commands still raise the decisive error.
    """
    wanted = [new_sha] if not previous_sha else [new_sha, previous_sha]
    if all(_sha_present(repo, sha) for sha in wanted):
        return
    # This runs against the same shared checkout the PR/issue fixers fetch and
    # worktree against; without the lock, a concurrent fetch elsewhere can win the
    # ref compare-and-swap and leave these SHAs looking unfetchable. See
    # repo_git_lock's docstring.
    with repo_git_lock(repo):
        try:
            subprocess.run(
                ["git", "fetch", "origin"],
                cwd=repo,
                capture_output=True,
                timeout=timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        for sha in wanted:
            if _sha_present(repo, sha):
                continue
            try:
                subprocess.run(
                    ["git", "fetch", "origin", sha],
                    cwd=repo,
                    capture_output=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue


def collect_release_delta(
    repo: Path, new_sha: str, previous_sha: str | None, timeout_seconds: float = 60
) -> ReleaseDelta:
    """Collect commits, files, and diff stat between two SHAs (read-only)."""
    ensure_shas_present(repo, new_sha, previous_sha)
    if previous_sha:
        log_range = [f"{previous_sha}..{new_sha}"]
    else:
        log_range = ["-10", new_sha]
    commits = _git_text(repo, ["log", "--format=%h %s", *log_range, "--"], timeout_seconds)
    files = _git_text(
        repo,
        ["diff", "--name-only", f"{previous_sha}..{new_sha}", "--"]
        if previous_sha
        else ["show", "--format=", "--name-only", new_sha, "--"],
        timeout_seconds,
    )
    stat = _git_text(
        repo,
        ["diff", "--stat", f"{previous_sha}..{new_sha}", "--"]
        if previous_sha
        else ["show", "--format=", "--stat", new_sha, "--"],
        timeout_seconds,
    )
    return ReleaseDelta(
        new_sha=new_sha,
        previous_sha=previous_sha,
        commits=commits.splitlines()[:50],
        files_changed=[line for line in files.splitlines() if line][:100],
        diff_stat=stat[:4000],
    )


def collect_content_image_posts(
    repo: Path,
    new_sha: str,
    previous_sha: str | None,
    *,
    include_all: bool = False,
) -> list[dict[str, str]]:
    """Build Instagram drafts for new pages or pages with changed cover images.

    This intentionally requires a previous SHA so an initial/manual run cannot
    backfill every historic article. Blog markdown uses frontmatter; answer
    pages expose their question and SEO image in TypeScript.
    """
    if not previous_sha and not include_all:
        return []
    try:
        if include_all:
            files = _git_text(repo, ["ls-tree", "-r", "--name-only", new_sha], 60).splitlines()
            changed = [f"A\t{path}" for path in files]
        else:
            assert previous_sha is not None
            changed = _git_text(
                repo,
                ["diff", "--name-status", f"{previous_sha}..{new_sha}", "--"],
                60,
            ).splitlines()
    except RuntimeError:
        return []

    posts: list[dict[str, str]] = []
    for line in changed:
        parts = line.split("\t")
        if len(parts) < 2 or parts[0] not in {"A", "M"}:
            continue
        path = parts[-1]
        if path.startswith("apps/web/src/lib/content/blog/") and path.endswith(".md"):
            kind = "blog"
        elif path.startswith("apps/web/src/lib/content/answers/pages/") and path.endswith(".ts"):
            kind = "answer"
        elif path.startswith("apps/web/src/lib/content/for/packs/") and path.endswith(".ts"):
            kind = "for"
        else:
            continue
        try:
            current = _git_text(repo, ["show", f"{new_sha}:{path}"], 30)
        except RuntimeError:
            continue
        previous = ""
        if parts[0] == "M":
            try:
                previous = _git_text(repo, ["show", f"{previous_sha}:{path}"], 30)
            except RuntimeError:
                continue

        if kind == "blog":
            title_match = re.search(r"(?m)^title:\s*[\"']?(.*?)[\"']?\s*$", current)
            slug_match = re.search(r"(?m)^slug:\s*[\"']?([\w-]+)", current)
            image_match = re.search(r"(?m)^image:\s*[\"']?(https?://[^\"'\s]+|[^\"'\s]+)", current)
            old_image_match = re.search(r"(?m)^image:\s*[\"']?(https?://[^\"'\s]+|[^\"'\s]+)", previous)
            title = title_match.group(1).strip() if title_match else ""
            slug = slug_match.group(1) if slug_match else Path(path).stem
            image = image_match.group(1).strip() if image_match else f"og/{slug}.jpg"
            old_image = old_image_match.group(1).strip() if old_image_match else f"og/{slug}.jpg"
            page_path = f"/blog/{slug}"
        elif kind == "answer":
            slug_match = re.search(r"(?m)^\s*slug:\s*[\"']([^\"']+)", current)
            title_match = re.search(r"(?m)^\s*question:\s*[\"']([^\"']+)[\"']", current)
            image_match = re.search(r"(?m)^\s+image:\s*[\"']([^\"']+)[\"']", current)
            old_image_match = re.search(r"(?m)^\s+image:\s*[\"']([^\"']+)[\"']", previous)
            slug = slug_match.group(1) if slug_match else Path(path).stem
            title = title_match.group(1).strip() if title_match else ""
            image = image_match.group(1).strip() if image_match else f"og/{slug}.jpg"
            old_image = old_image_match.group(1).strip() if old_image_match else f"og/{slug}.jpg"
            page_path = f"/answers/{slug}"
        else:
            slug_match = re.search(r"(?m)^\s*slug:\s*[\"']([^\"']+)", current)
            title_match = re.search(r"(?m)^\s*title:\s*[\"']([^\"']+)[\"']", current)
            image_match = re.search(r"(?m)^\s*image:\s*[\"']([^\"']+)[\"']", current)
            old_image_match = re.search(r"(?m)^\s*image:\s*[\"']([^\"']+)[\"']", previous)
            slug = slug_match.group(1) if slug_match else Path(path).stem
            title = title_match.group(1).strip() if title_match else ""
            image = image_match.group(1).strip() if image_match else f"og/{slug}.jpg"
            old_image = old_image_match.group(1).strip() if old_image_match else f"og/{slug}.jpg"
            page_path = f"/for/{slug}"

        if parts[0] == "M" and image == old_image:
            continue
        if not title:
            continue
        image_url = image if image.startswith(("http://", "https://")) else f"https://assets.codexcryptica.com/{image.lstrip('/')}"
        page_url = f"https://codexcryptica.com{page_path}"
        posts.append({
            "text": f"New from Codex Cryptica: {title}. Read the guide: {page_url}",
            "pageUrl": page_url,
            "image": image_url,
            "title": title,
        })
    return posts


INTERNAL_NOTE_LIMIT = 600


def parse_evaluator_result(data: dict[str, Any] | None) -> EvaluatorResult | None:
    """Validate an evaluator JSON payload; None when unusable."""
    if not isinstance(data, dict) or not isinstance(data.get("postworthy"), bool):
        return None
    features = data.get("features")
    channels = data.get("recommended_channels")
    return EvaluatorResult(
        postworthy=data["postworthy"],
        reason=str(data.get("reason", "")),
        importance=str(data.get("importance", "medium")),
        features=[item for item in features if isinstance(item, dict)]
        if isinstance(features, list)
        else [],
        recommended_channels=[item for item in channels if isinstance(item, str)]
        if isinstance(channels, list)
        else [],
        internal_note=_clean_internal_note(data.get("internal_note")),
    )


def _clean_internal_note(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    note = value.strip()
    if len(note) > INTERNAL_NOTE_LIMIT:
        note = note[: INTERNAL_NOTE_LIMIT - 1].rstrip() + "…"
    return note


def _attribution(item: dict[str, Any]) -> dict[str, str]:
    value = item.get("featureIds", "")
    if isinstance(value, list):
        value = ",".join(str(part) for part in value)
    return {"featureIds": ",".join(sorted({part.strip() for part in str(value).split(",") if part.strip()}))} if value else {}


def _bluesky_draft(item: dict[str, Any]) -> dict[str, str]:
    draft = {
        "pageUrl": str(item.get("pageUrl", "")),
        "text": str(item.get("text", "")),
        "image": str(item.get("image", "")).strip(),
    }
    # Art direction only feeds image generation; keep it out of drafts that lack it.
    for key in ("imageBrief", "imageStyle", "instagramCaption"):
        value = str(item.get(key, "")).strip()
        if value:
            draft[key] = value
    draft.update(_attribution(item))
    return draft


def parse_writer_result(data: dict[str, Any] | None) -> WriterResult | None:
    """Validate a writer JSON payload; None when unusable."""
    if not isinstance(data, dict):
        return None
    bluesky = data.get("bluesky")
    threads = data.get("threads")
    discussions = data.get("github_discussions")
    instagram = data.get("instagram")
    thread_drafts: list[dict[str, str]] = []
    if isinstance(threads, list):
        for item in threads:
            if not isinstance(item, dict) or not str(item.get("text", "")).strip():
                continue
            draft = {
                "pageUrl": str(item.get("pageUrl", "")).strip(),
                "text": str(item.get("text", "")).strip(),
            }
            image = str(item.get("image", "")).strip()
            topic_tag = str(item.get("topic_tag", "")).strip()
            if image:
                draft["image"] = image
            if topic_tag:
                draft["topic_tag"] = topic_tag
            draft.update(_attribution(item))
            thread_drafts.append(draft)
    discussion_drafts: list[dict[str, str]] = []
    if isinstance(discussions, list):
        for item in discussions:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", ""))
            body = str(item.get("body", ""))
            if not (title.strip() or body.strip()):
                continue
            discussion = {"title": title, "body": body}
            page_url = str(item.get("pageUrl", "")).strip()
            image = str(item.get("image", "")).strip()
            if page_url:
                discussion["pageUrl"] = page_url
            if image:
                discussion["image"] = image
            discussion.update(_attribution(item))
            discussion_drafts.append(discussion)
    return WriterResult(
        bluesky=[
            _bluesky_draft(item)
            for item in bluesky
            if isinstance(item, dict) and str(item.get("text", "")).strip()
        ]
        if isinstance(bluesky, list)
        else [],
        threads=thread_drafts,
        github_discussions=discussion_drafts,
        instagram=[
            {
                "pageUrl": str(item.get("pageUrl", "")).strip(),
                "text": str(item.get("text", "")).strip(),
                "image": str(item.get("image", "")).strip(),
            }
            for item in instagram
            if isinstance(item, dict)
            and str(item.get("pageUrl", "")).strip()
            and str(item.get("text", "")).strip()
        ] if isinstance(instagram, list) else [],
    )


def prepare_bluesky_text(text: str, page_url: str) -> str:
    """Fit Bluesky copy plus URL within the character limit."""
    body = " ".join(text.strip().split())
    url = page_url.strip()
    suffix = f" {url}" if url and url not in body else ""
    budget = BLUESKY_CHARACTER_LIMIT - len(suffix)
    if budget <= 0:
        return suffix.strip()
    if len(body) > budget:
        body = (body[: budget - 1].rstrip() + "…") if budget > 1 else ""
    return (body + suffix).strip()


def derive_discord_message(text: str) -> str:
    """Derive one Discord message from one Bluesky message without hashtags."""
    return re.sub(r"\s+", " ", re.sub(r"#[\w-]+", "", " ".join(text.split()))).strip()


def derive_discord_from_bluesky(texts: list[str]) -> str:
    """Derive legacy combined Discord copy from Bluesky drafts."""
    return "\n\n".join(
        message for message in (derive_discord_message(text) for text in texts) if message
    )


ASSET_CDN_BASE_URL = "https://assets.codexcryptica.com"
ASSET_DB_RELATIVE_PATH = Path("docs/deployment/r2-asset-db.md")
ASSET_DB_SECTION = "## `announcements/`"
IMAGE_STYLES_RELATIVE_PATH = Path(".social/image-styles.md")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

IMAGE_PROMPT_TEMPLATE = """\
Create one announcement illustration for this release post and save it as a PNG
file to exactly this path: {dest}

Post copy (subject matter, not text to render):
{subject}

Art direction (the scene to draw):
{brief}

Visual style (follow it closely):
{style}

Constraints:
- PNG format, 16:9 landscape, around 1600x900 pixels.
- Full-bleed, edge-to-edge composition: no borders, frames, mats, or panels.
- Illustration or scene only: do NOT render any words, letters, numbers, logos,
  or watermarks in the image.
- Reply with only DONE when the file is saved, or FAILED when it cannot be done.
No other prose."""


@dataclass(frozen=True)
class ImageStatus:
    """Resolution of one draft's suggested art."""

    page_url: str
    image: str
    status: str
    size: str = ""
    mime: str = ""
    detail: str = ""


def _human_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB"):
        if size < 1024 or unit == "MB":
            return f"{size:.0f} {unit}"
        size /= 1024
    return f"{size:.0f} MB"


def _head_asset(url: str, timeout_seconds: float) -> ImageStatus | None:
    """HEAD an asset URL; None when it does not resolve."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "dev-agents/release-comms"}, method="HEAD"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            length = response.headers.get("Content-Length", "")
            return ImageStatus(
                page_url="",
                image=url,
                status="ok",
                size=_human_size(int(length)) if length.isdigit() else "?",
                mime=response.headers.get("Content-Type", "").split(";")[0].strip(),
                detail=f"http {response.status}",
            )
    except (urllib.error.HTTPError, OSError, ValueError):
        return None


def load_asset_inventory(
    repo: Path, *, db_relative_path: Path = ASSET_DB_RELATIVE_PATH
) -> list[str]:
    """List image keys recorded in the asset DB snapshot (best effort)."""
    try:
        text = (repo / db_relative_path).read_text(encoding="utf-8")
    except OSError:
        return []
    keys = re.findall(
        r"`((?:announcements|screenshots|og|images)/[^`]+?\.(?:png|jpg|jpeg|webp))`",
        text,
    )
    return sorted(set(keys))


def load_image_styles(
    repo: Path, *, styles_relative_path: Path = IMAGE_STYLES_RELATIVE_PATH
) -> list[str]:
    """List the target checkout's art styles, one per ``- `` bullet (best effort)."""
    try:
        text = (repo / styles_relative_path).read_text(encoding="utf-8")
    except OSError:
        return []
    return [
        line[2:].strip()
        for line in text.splitlines()
        if line.startswith("- ") and line[2:].strip()
    ]


def pick_image_style(styles: list[str], seed: str, chosen: str = "") -> str:
    """Use the writer's ``chosen`` style when it is listed, else pick from ``seed``.

    The seeded fallback is deterministic so reruns redraw the same look.
    """
    if chosen.strip() in styles:
        return chosen.strip()
    if not styles:
        return ""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return styles[int.from_bytes(digest[:4], "big") % len(styles)]


def verify_draft_images(
    drafts: list[dict[str, str]],
    *,
    base_url: str = ASSET_CDN_BASE_URL,
    timeout_seconds: float = 30,
) -> list[ImageStatus]:
    """Check each draft's suggested art resolves; never raises."""
    statuses: list[ImageStatus] = []
    for draft in drafts:
        page_url = draft.get("pageUrl", "")
        image = draft.get("image", "").strip()
        if not image:
            statuses.append(ImageStatus(page_url, "", "unspecified", detail="writer named no art"))
        elif image.startswith("capture:"):
            statuses.append(
                ImageStatus(page_url, image, "capture-requested", detail="needs screenshot")
            )
        else:
            resolved = _head_asset(
                image
                if image.startswith(("http://", "https://"))
                else f"{base_url.rstrip('/')}/{image.split('?', 1)[0].lstrip('/')}",
                timeout_seconds,
            )
            if resolved is None:
                statuses.append(
                    ImageStatus(page_url, image, "missing", detail="url does not resolve")
                )
            else:
                statuses.append(
                    ImageStatus(
                        page_url, image, "ok", resolved.size, resolved.mime, resolved.detail
                    )
                )
    return statuses


def sync_asset_db(
    repo: Path,
    statuses: list[ImageStatus],
    purpose: str,
    *,
    db_relative_path: Path = ASSET_DB_RELATIVE_PATH,
    base_url: str = ASSET_CDN_BASE_URL,
    today: str | None = None,
) -> list[str]:
    """Append DB rows for resolving assets the snapshot lacks; returns added keys."""
    path = repo / db_relative_path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    day = today or datetime.now(UTC).date().isoformat()
    rows: list[str] = []
    for status in statuses:
        if status.status != "ok" or not status.image or status.image in text:
            continue
        asset_url = (
            status.image
            if status.image.startswith(("http://", "https://"))
            else f"{base_url.rstrip('/')}/{status.image}"
        )
        rows.append(
            f"| [`{status.image}`]({asset_url}) "
            f"| {status.size or '?'} | {status.mime or '?'} | {day} | {purpose} |"
        )
    if not rows:
        return []
    section = text.find(ASSET_DB_SECTION)
    if section < 0:
        text = (
            text.rstrip("\n")
            + "\n\n"
            + ASSET_DB_SECTION
            + " (pipeline-added)\n\n"
            + "\n".join(rows)
            + "\n"
        )
    else:
        following = text.find("\n## ", section + len(ASSET_DB_SECTION))
        block = "\n".join(rows) + "\n"
        if following < 0:
            text = text.rstrip("\n") + "\n" + block
        else:
            text = text[:following].rstrip("\n") + "\n" + block + text[following:]
    path.write_text(text, encoding="utf-8")
    return [row.split("`")[1] for row in rows]


def fetch_gallery_assets(
    gallery_url: str = "https://assets.codexcryptica.com/gallery", timeout_seconds: float = 30
) -> list[dict[str, str]]:
    """Scrape the public, allowlisted gallery index into normalized asset rows."""
    request = urllib.request.Request(
        gallery_url,
        headers={"User-Agent": "dev-agents-instagram-backfill/1.0", "Accept": "text/html"},
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"gallery returned HTTP {response.status}")
        html = response.read().decode("utf-8")
    match = re.search(
        r'<script id="gallery-data" type="application/json">(.*?)</script>', html, re.DOTALL
    )
    if match is None:
        raise ValueError("gallery response did not contain gallery-data")
    payload = json.loads(match.group(1))
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise TypeError("gallery-data has no groups list")

    assets: dict[str, dict[str, str]] = {}
    for group in groups:
        items = group.get("items") if isinstance(group, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "")).strip()
            url = str(item.get("url", "")).strip()
            parsed = urllib.parse.urlsplit(url)
            if (
                not key
                or not url
                or parsed.scheme != "https"
                or parsed.hostname != "assets.codexcryptica.com"
                or parsed.path.lstrip("/") != key
            ):
                continue
            assets[key] = {
                "key": key,
                "url": url,
                "purpose": str(item.get("purpose", "")).strip() or key,
                "size": str(item.get("size", "")).strip(),
            }
    silhouettes = payload.get("silhouettes", []) if isinstance(payload, dict) else []
    if isinstance(silhouettes, list):
        for item in silhouettes:
            if not isinstance(item, dict):
                continue
            key = str(item.get("r2Path", "")).strip()
            url = str(item.get("url", "")).strip()
            parsed = urllib.parse.urlsplit(url)
            if (
                not key
                or not url
                or parsed.scheme != "https"
                or parsed.hostname != "assets.codexcryptica.com"
                or parsed.path.lstrip("/") != key
            ):
                continue
            assets[key] = {
                "key": key,
                "url": url,
                "purpose": str(item.get("name", "")).strip() or key,
                "size": "",
            }
    if not assets:
        raise ValueError("gallery-data contained no usable image assets")
    return [assets[key] for key in sorted(assets)]


def is_png_image(path: Path) -> bool:
    """True when a file exists and starts with the PNG magic bytes."""
    try:
        with path.open("rb") as stream:
            return stream.read(len(PNG_MAGIC)) == PNG_MAGIC and path.stat().st_size > 0
    except OSError:
        return False


def generate_announcement_image(
    *,
    repo: Path,
    subject: str,
    dest: Path,
    providers: list[str],
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
    brief: str = "",
    style: str = "",
) -> Path | None:
    """Generate announcement art with the first provider that delivers a PNG.

    Tries providers in order (agy, then codex, then muse); verifies the output
    file's magic bytes rather than trusting the agent's reply. Returns the
    destination path on success, None when every provider fails.
    """
    prompt = render_template(
        IMAGE_PROMPT_TEMPLATE,
        {
            "dest": str(dest),
            "subject": subject.strip() or "(no subject)",
            "brief": brief.strip() or "(none; choose a scene that fits the post)",
            # A trailing "— suits: ..." note guides the writer's pick, not the drawing.
            "style": style.split("— suits:", 1)[0].strip(" —")
            or "(none; choose a fitting style)",
        },
    )
    for index, provider in enumerate(providers):
        dest.unlink(missing_ok=True)
        result = run_agent(
            provider,
            prompt,
            cwd=repo,
            log_path=log_dir / f"local-image-{_safe_run_id(run_id)}-{index}.log",
            timeout_seconds=timeout_seconds,
        )
        if result.returncode == 0 and not result.timed_out and is_png_image(dest):
            return dest
    dest.unlink(missing_ok=True)
    return None


def recommend_channels(
    drafts: WriterResult,
    *,
    enabled: Collection[str] = ("bluesky", "discord", "github_discussions"),
) -> list[str]:
    """Recommend channels that have generated copy and are enabled."""
    content = {
        "bluesky": bool(drafts.bluesky),
        "threads": bool(drafts.threads),
        # Discord uses the corresponding Bluesky message with hashtags
        # removed; it does not need a separate writer draft.
        "discord": bool(drafts.bluesky) or bool(drafts.discord and drafts.discord.strip()),
        "github_discussions": bool(drafts.github_discussions),
        "reddit": bool(drafts.github_discussions),
        "instagram": bool(drafts.instagram),
    }
    return [name for name in content if name in enabled and content[name]]


def select_forms(
    evaluator: EvaluatorResult, *, enabled: Collection[str] = ("short", "long")
) -> list[str]:
    """Decide which writer passes to run from the evaluator signal.

    Honors explicit channel recommendations; an empty or unrecognized channel
    signal fails open to every enabled form rather than dropping the release.
    """
    if not evaluator.postworthy:
        return []
    allowed = [form for form in ("short", "long") if form in enabled]
    channels = {str(channel).strip().lower() for channel in evaluator.recommended_channels}
    worthy = any(
        isinstance(feature, dict) and bool(feature.get("bluesky_worthy"))
        for feature in evaluator.features
    )
    signaled = [
        form
        for form, wanted in (
            (
                "short",
                "bluesky" in channels or "threads" in channels or "discord" in channels or worthy,
            ),
            ("long", "github_discussions" in channels or "reddit" in channels),
        )
        if wanted
    ]
    if not signaled:
        return allowed
    return [form for form in signaled if form in allowed]


def _safe_run_id(run_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "-", run_id)


def _run_pass(
    *,
    repo: Path,
    prompt: str,
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    kind: str,
    timeout_seconds: float,
) -> str:
    """Run providers in order and return the agent log output."""
    log_path = log_dir / f"local-{kind}-{_safe_run_id(run_id)}.log"
    log_path.unlink(missing_ok=True)
    accepted = run_with_fallback(
        providers,
        lambda provider: run_agent(
            provider,
            prompt,
            cwd=repo,
            log_path=log_path,
            timeout_seconds=timeout_seconds,
            # Model names are provider-specific, so only Codex takes the configured choice.
            model=codex_model if provider == "codex" else None,
            reasoning_effort=codex_reasoning_effort if provider == "codex" else None,
        ),
    )
    if accepted is None:
        raise RuntimeError(f"{kind} pass failed for run {run_id}; see {log_path}")
    return log_path.read_text(encoding="utf-8", errors="replace")


def _delta_context(delta: ReleaseDelta) -> dict[str, str]:
    return {
        "new_sha": delta.new_sha,
        "previous_sha": delta.previous_sha or "(none)",
        "commits": "\n".join(delta.commits) or "(none)",
        "files_changed": "\n".join(delta.files_changed) or "(none)",
        "diff_stat": delta.diff_stat or "(none)",
    }


def run_evaluator_pass(
    *,
    repo: Path,
    delta: ReleaseDelta,
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
    recent_posts: str = "(none)",
) -> EvaluatorResult:
    """Run the evaluator agent pass and return its validated result."""
    prompt = render_template(
        load_skill_prompt("release-evaluate"),
        {**_delta_context(delta), "recent_posts": recent_posts},
    )
    output = _run_pass(
        repo=repo,
        prompt=prompt,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        kind="eval",
        timeout_seconds=timeout_seconds,
    )
    result = parse_evaluator_result(extract_json_block(output))
    if result is None:
        raise RuntimeError(f"evaluator produced no usable result for run {run_id}")
    return result


def _writer_context(
    evaluator: EvaluatorResult, delta: ReleaseDelta, recent_posts: str = "(none)"
) -> dict[str, str]:
    from .release_coverage import feature_id
    features = "\n".join(
        f"- [{feature_id(item)}] {item.get('name', '')}: {item.get('why_users_care', '')}"
        for item in evaluator.features
    )
    features += ("\nEach draft must include featureIds: a comma-separated string of the exact "
                 "feature IDs it actually describes. Do not claim unrelated features. "
                 "Use the same IDs across channel variants; pageUrl is not a feature identity.")
    return {
        **_delta_context(delta),
        "reason": evaluator.reason,
        "importance": evaluator.importance,
        "features": features or "(none listed)",
        "recent_posts": recent_posts,
    }


def _instagram_caption_request(hashtags: InstagramHashtagsConfig) -> str:
    inspiration = " ".join(
        f"#{tag}" for tag in dict.fromkeys([*hashtags.defaults, *hashtags.contextual])
    )
    return (
        "\n\nAlso give every post an `instagramCaption` string for the same feature, in the same "
        "voice. It is not bound by the 300 character limit; leave out the link, which is added "
        "for you. End it with 3-5 hashtags that fit this particular post."
        + (
            f" These show the kind of subjects the project tags, as inspiration, not a fixed "
            f"list: {inspiration}"
            if inspiration
            else ""
        )
    )


def run_shortform_writer_pass(
    *,
    repo: Path,
    evaluator: EvaluatorResult,
    delta: ReleaseDelta,
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
    recent_posts: str = "(none)",
    instagram_hashtags: InstagramHashtagsConfig | None = None,
) -> list[dict[str, str]]:
    """Run the shortform (Bluesky) writer skill pass.

    Passing ``instagram_hashtags`` also asks for an Instagram caption per post.
    """
    context = _writer_context(evaluator, delta, recent_posts)
    known = load_asset_inventory(repo)
    context["known_assets"] = "\n".join(f"- {key}" for key in known) or "(none listed)"
    styles = load_image_styles(repo)
    context["image_styles"] = "\n".join(f"- {style}" for style in styles) or "(none listed)"
    prompt = render_template(load_skill_prompt("release-shortform"), context)
    if instagram_hashtags is not None:
        prompt += _instagram_caption_request(instagram_hashtags)
    output = _run_pass(
        repo=repo,
        prompt=prompt,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        kind="writer-short",
        timeout_seconds=timeout_seconds,
    )
    result = parse_writer_result(extract_json_block(output))
    if result is None:
        raise RuntimeError(f"shortform writer produced no usable drafts for run {run_id}")
    return result.bluesky


def run_threads_adaptation_pass(
    *,
    repo: Path,
    evaluator: EvaluatorResult,
    base_drafts: list[dict[str, str]],
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
    recent_posts: str = "(none)",
) -> list[dict[str, str]]:
    """Adapt release copy into Threads-native posts while retaining source URLs."""
    base = [
        {"pageUrl": item.get("pageUrl", ""), "text": item.get("text", ""), **_attribution(item)}
        for item in base_drafts
        if item.get("text", "").strip()
    ]
    prompt = render_template(
        load_skill_prompt("release-threads"),
        {
            "reason": evaluator.reason,
            "importance": evaluator.importance,
            "features": "\n".join(
                f"- {item.get('name', '')}: {item.get('why_users_care', '')}"
                for item in evaluator.features
            )
            or "(none listed)",
            "base_drafts": json.dumps(base, ensure_ascii=False, indent=2),
            "recent_posts": recent_posts,
        },
    )
    prompt += "\nRetain each source draft's exact featureIds in its adapted post. Do not infer identity from pageUrl."
    output = _run_pass(
        repo=repo,
        prompt=prompt,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        kind="writer-threads",
        timeout_seconds=timeout_seconds,
    )
    result = parse_writer_result(extract_json_block(output))
    if result is None or not result.threads:
        raise RuntimeError(f"Threads adaptation produced no usable drafts for run {run_id}")

    # The adaptation may change wording, but it cannot invent, drop, or retarget
    # release links and artwork. Match every returned post to the source draft.
    def ids(draft: dict[str, str]) -> set[str]:
        return {part for part in str(draft.get("featureIds", "")).split(",") if part}

    adapted: list[dict[str, str]] = []
    used: set[int] = set()
    for index, item in enumerate(result.threads):
        unused = [(n, draft) for n, draft in enumerate(base_drafts) if n not in used]
        item_ids = ids(item)
        # Exact featureIds first, then the best overlap, so a post that merged or
        # added an id still reaches its source. Each source draft is used once.
        match = next((pair for pair in unused if item_ids and ids(pair[1]) == item_ids), None)
        if match is None and item_ids:
            overlap = [(len(ids(pair[1]) & item_ids), pair) for pair in unused]
            best = max(overlap, key=lambda entry: entry[0], default=(0, None))
            match = best[1] if best[0] else None
        if match is None and not item_ids:
            match = next(
                (pair for pair in unused if pair[1].get("pageUrl", "") == item.get("pageUrl", "")),
                None,
            )
            if match is None and index < len(base_drafts) and index not in used:
                match = (index, base_drafts[index])
        if match is None:
            # A duplicate or unattributable extra post is dropped, not fatal.
            continue
        used.add(match[0])
        source = match[1]
        post = dict(item)
        post["pageUrl"] = source.get("pageUrl", "")
        post.update(_attribution(source))
        if source.get("image"):
            post["image"] = source["image"]
        adapted.append(post)
    if not adapted:
        raise RuntimeError(
            f"Threads adaptation returned no drafts linked to source pages for run {run_id}"
        )
    return adapted


def run_longform_writer_pass(
    *,
    repo: Path,
    evaluator: EvaluatorResult,
    delta: ReleaseDelta,
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
    recent_posts: str = "(none)",
) -> list[dict[str, str]]:
    """Run the longform (discussion) writer skill pass."""
    prompt = render_template(
        load_skill_prompt("release-longform"), _writer_context(evaluator, delta, recent_posts)
    )
    output = _run_pass(
        repo=repo,
        prompt=prompt,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        kind="writer-long",
        timeout_seconds=timeout_seconds,
    )
    result = parse_writer_result(extract_json_block(output))
    if result is None:
        raise RuntimeError(f"longform writer produced no usable drafts for run {run_id}")
    return result.github_discussions


def run_writer_pass(
    *,
    repo: Path,
    evaluator: EvaluatorResult,
    delta: ReleaseDelta,
    providers: list[str],
    codex_model: str | None = None,
    codex_reasoning_effort: str | None = None,
    log_dir: Path,
    run_id: str,
    timeout_seconds: float,
) -> WriterResult:
    """Run both writer skills; Discord is derived when the message is published."""
    bluesky = run_shortform_writer_pass(
        repo=repo,
        evaluator=evaluator,
        delta=delta,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        timeout_seconds=timeout_seconds,
    )
    discussions = run_longform_writer_pass(
        repo=repo,
        evaluator=evaluator,
        delta=delta,
        providers=providers,
        codex_model=codex_model,
        codex_reasoning_effort=codex_reasoning_effort,
        log_dir=log_dir,
        run_id=run_id,
        timeout_seconds=timeout_seconds,
    )
    return WriterResult(
        bluesky=bluesky,
        github_discussions=discussions,
    )
