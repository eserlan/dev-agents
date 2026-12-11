from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dev_agents.runtime.agent import AgentResult
from dev_agents.workflows import gallery_caption

IMAGE = "https://assets.codexcryptica.com/adventure-artwork/rain.webp"


def _fake_agent(monkeypatch: pytest.MonkeyPatch, answer: str, returncode: int = 0) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def run(provider: str, prompt: str, **options: Any) -> AgentResult:
        seen.update(options, provider=provider, prompt=prompt)
        options["last_message_path"].write_text(answer)
        return AgentResult(returncode, False)

    monkeypatch.setattr(gallery_caption, "_download", lambda _url, path: path.write_bytes(b"jpg"))
    monkeypatch.setattr(gallery_caption, "run_agent", run)
    return seen


def test_model_sees_the_image_and_names_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"title": "Neon Rain", "caption": "Who is outside?", "hashtags": ["#TTRPG", "DnD"]}
    seen = _fake_agent(monkeypatch, json.dumps(answer))
    text = gallery_caption.write_gallery_caption(IMAGE, "Atmo Rain 01", log_path=tmp_path / "log")
    assert text == "Neon Rain\n\nWho is outside?\n\nExplore more at https://codexcryptica.com\n\n#TTRPG #DnD"
    assert "Atmo Rain 01" in seen["prompt"]
    assert [path.name for path in seen["images"]] == ["artwork.jpg"]
    assert seen["read_only"] is True


@pytest.mark.parametrize(
    ("answer", "returncode"),
    [("not json", 0), (json.dumps({"title": " ", "caption": "x", "hashtags": []}), 0), ("{}", 1)],
)
def test_unusable_answer_raises_instead_of_using_the_asset_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, returncode: int
) -> None:
    _fake_agent(monkeypatch, answer, returncode)
    with pytest.raises(RuntimeError, match="caption writer"):
        gallery_caption.write_gallery_caption(IMAGE, "Atmo Rain 01", log_path=tmp_path / "log")


def test_article_caption_uses_the_summary_and_links_the_article(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = {"title": "The Price of a Spell", "caption": "Who pays?", "hashtags": ["TTRPG"]}
    seen = _fake_agent(monkeypatch, json.dumps(answer))
    page = "https://codexcryptica.com/answers/costs"
    text = gallery_caption.write_article_caption(
        IMAGE, "What does magic cost?", "A cost changes the choice.", page, log_path=tmp_path / "log"
    )
    assert f"Read the guide: {page}" in text
    assert "A cost changes the choice." in seen["prompt"]


def test_article_summary_reads_the_released_short_answer(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    page = tmp_path / "apps/web/src/lib/content/answers/pages/metadata/costs.ts"
    page.parent.mkdir(parents=True)
    page.write_text('export default {\n  shortAnswer:\n    "A cost changes the caster\'s choice.",\n};\n')
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "--quiet", "-m", "page"], check=True)
    url = "https://codexcryptica.com/answers/costs"
    assert gallery_caption.article_summary(tmp_path, "HEAD", url) == "A cost changes the caster's choice."
    assert gallery_caption.article_summary(tmp_path, "HEAD", url + "-missing") == ""
