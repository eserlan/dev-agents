"""Model-written captions for gallery images.

Gallery asset names are file labels ("Atmo Contemporary Rain 01"), not copy. The model looks
at the image itself and decides what to call it. There is no template fallback: without a
usable answer nothing is posted.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from dev_agents.runtime import run_agent
from dev_agents.workflows.release_publish import social_delivery_image_url

_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "caption", "hashtags"],
    "additionalProperties": False,
}

_PROMPT = """Write an Instagram post for the attached artwork from the Codex Cryptica art gallery,
a worldbuilding tool for tabletop RPG game masters.

The asset is filed as: {name}
That is usually an internal label. Judge it against what the image actually shows. Keep it only
if it already works as a title for a reader; otherwise invent a better one.

- title: 2-7 evocative words. No file numbering, category prefixes or internal jargon.
- caption: one to three short sentences about what is in the image, ending with a hook or
  question for game masters. No hashtags or links here, and do not claim anything the image
  does not show.
- hashtags: 3-5 relevant ones.

Answer with JSON only. Do not run commands or edit files.
"""


def _download(url: str, destination: Path, timeout_seconds: float = 30) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "dev-agents-instagram-backfill/1.0"})
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        destination.write_bytes(response.read())


def write_gallery_caption(
    image_url: str,
    asset_name: str,
    *,
    log_path: Path,
    model: str | None = None,
    reasoning_effort: str = "low",
    timeout_seconds: float = 300,
) -> str:
    """Return the post text (title, caption, site link, hashtags) for one gallery image."""
    with tempfile.TemporaryDirectory(prefix="gallery-caption-") as directory:
        workdir = Path(directory)
        # `codex exec` refuses to run outside a git repository.
        subprocess.run(["git", "init", "--quiet", str(workdir)], check=True, timeout=30)
        image = workdir / "artwork.jpg"
        _download(social_delivery_image_url(image_url), image)
        schema = workdir / "schema.json"
        schema.write_text(json.dumps(_SCHEMA), encoding="utf-8")
        answer = workdir / "answer.json"
        result = run_agent(
            "codex",
            _PROMPT.format(name=asset_name),
            cwd=workdir,
            log_path=log_path,
            timeout_seconds=timeout_seconds,
            model=model,
            reasoning_effort=reasoning_effort,
            read_only=True,
            images=[image],
            output_schema_path=schema,
            last_message_path=answer,
        )
        if result.returncode != 0 or result.timed_out:
            raise RuntimeError(f"gallery caption writer failed; see {log_path}")
        try:
            payload = json.loads(answer.read_text(encoding="utf-8"))
            title = str(payload["title"]).strip()
            caption = str(payload["caption"]).strip()
            tags = " ".join(f"#{str(tag).strip().lstrip('#')}" for tag in payload["hashtags"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RuntimeError(f"gallery caption writer returned no usable JSON; see {log_path}") from error
    if not title or not caption:
        raise RuntimeError(f"gallery caption writer returned an empty title or caption; see {log_path}")
    # Hashtags go last: the caption policy treats earlier ones as words inside a sentence.
    return f"{title}\n\n{caption}\n\nExplore more at https://codexcryptica.com\n\n{tags}".strip()
