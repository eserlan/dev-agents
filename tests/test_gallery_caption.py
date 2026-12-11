from __future__ import annotations

import json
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
    with pytest.raises(RuntimeError, match="gallery caption writer"):
        gallery_caption.write_gallery_caption(IMAGE, "Atmo Rain 01", log_path=tmp_path / "log")
