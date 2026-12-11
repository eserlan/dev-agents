from pathlib import Path

import pytest
from pydantic import ValidationError

from dev_agents.config import InstagramHashtagsConfig, ProjectConfig, ReleaseCommsConfig
from dev_agents.workflows.instagram_caption import (
    INSTAGRAM_CAPTION_LIMIT,
    instagram_caption_problem,
    prepare_instagram_caption,
)
from dev_agents.workflows.release_content import parse_writer_result
from dev_agents.workflows.release_publish import (
    PublicationError,
    publish_instagram,
    publish_release_drafts,
)

CONFIG = InstagramHashtagsConfig(
    defaults=["TTRPG", "#Worldbuilding", "GameMaster"],
    contextual={"MagicSystem": ["magic"], "Heist": ["heist"], "Cyberpunk": ["cyberpunk"]},
)
PAGE = "https://codexcryptica.com/answers/how-do-you-run-a-heist"
IMAGE = "https://assets.codexcryptica.com/og/a.jpg"


def tags(caption: str) -> list[str]:
    return [word for word in caption.split() if word.startswith("#")]


def test_missing_tags_are_filled_from_subject_then_defaults() -> None:
    heist = prepare_instagram_caption("Plan the job.", config=CONFIG, page_url=PAGE)
    magic = prepare_instagram_caption("Give magic a cost.", config=CONFIG)

    assert heist == f"Plan the job.\n\n{PAGE}\n\n#Heist #TTRPG #Worldbuilding #GameMaster"
    assert tags(magic) == ["#MagicSystem", "#TTRPG", "#Worldbuilding", "#GameMaster"]


def test_subject_comes_from_metadata_but_not_the_host_name() -> None:
    config = InstagramHashtagsConfig(
        contextual={"Cyberpunk": ["cyberpunk"], "Brand": ["codexcryptica"]}
    )
    caption = prepare_instagram_caption(
        "Explore more at https://codexcryptica.com",
        config=config,
        metadata=("A cyberpunk market at night",),
    )

    assert tags(caption) == ["#Cyberpunk"]


def test_existing_tags_are_kept_deduplicated_and_capped_at_five() -> None:
    caption = prepare_instagram_caption(
        "A #heist for your table #DnD #ttrpg #TTRPG #like4like #OSR #Maps #Dice", config=CONFIG
    )

    assert caption == "A heist for your table\n\n#heist #DnD #ttrpg #OSR #Maps"
    assert instagram_caption_problem(caption) is None


def test_writer_tags_are_not_padded_when_there_are_enough() -> None:
    caption = prepare_instagram_caption("A heist. #Thieves #DnD #OneShot", config=CONFIG)

    assert tags(caption) == ["#Thieves", "#DnD", "#OneShot"]


def test_writer_instagram_caption_is_parsed_and_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = parse_writer_result(
        {
            "bluesky": [
                {
                    "pageUrl": PAGE,
                    "text": "Short post.",
                    "image": IMAGE,
                    "instagramCaption": "Longer Instagram copy. #Thieves #DnD #OneShot",
                }
            ]
        }
    )
    assert written is not None
    sent: list[str] = []

    def spy(**kwargs: object):
        sent.append(str(kwargs["caption"]))
        return publish_instagram(**kwargs)

    monkeypatch.setattr("dev_agents.workflows.release_publish.publish_instagram", spy)

    _, errors = publish_release_drafts(
        project=ProjectConfig(repo=tmp_path, release_comms=ReleaseCommsConfig()),
        drafts={"bluesky": written.bluesky},
        recommended_channels=["instagram"],
        env={},
        dry_run=True,
        already_published=set(),
        on_receipt=lambda receipt: None,
    )

    assert errors == []
    assert sent == [f"Longer Instagram copy.\n\n{PAGE}\n\n#Thieves #DnD #OneShot"]


def test_url_fragments_and_numbers_are_not_hashtags() -> None:
    caption = prepare_instagram_caption(
        "Step #1: read https://example.com/#intro now.", config=CONFIG
    )

    assert caption.startswith("Step #1: read https://example.com/#intro now.\n\n")
    assert instagram_caption_problem(caption) is None


def test_long_copy_uses_the_instagram_limit_and_keeps_link_and_tags() -> None:
    medium = "word " * 120
    assert medium.strip() in prepare_instagram_caption(medium, config=CONFIG)

    caption = prepare_instagram_caption("word " * 1000 + "#DnD", config=CONFIG, page_url=PAGE)

    assert len(caption) <= INSTAGRAM_CAPTION_LIMIT
    assert f"…\n\n{PAGE}\n\n#DnD " in caption
    assert instagram_caption_problem(caption) is None


@pytest.mark.parametrize(
    ("caption", "problem"),
    [
        ("No tags", "has 0"),
        ("#a #b", "has 2"),
        ("#a #b #c #d #e #f", "has 6"),
        ("#a #A #b #c", "repeats"),
        ("x" * INSTAGRAM_CAPTION_LIMIT + " #a #b #c", "limit"),
    ],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_publisher_rejects_invalid_captions(caption: str, problem: str, dry_run: bool) -> None:
    with pytest.raises(PublicationError, match=problem):
        publish_instagram(
            caption=caption, page_url=PAGE, image_url=IMAGE, env={}, dry_run=dry_run
        )


def test_invalid_configured_hashtag_is_rejected() -> None:
    with pytest.raises(ValidationError, match="invalid hashtag"):
        InstagramHashtagsConfig(defaults=["two words"])


# Release announcements, content-queue images, mirrored reminders and gallery backfill.
@pytest.mark.parametrize(
    "drafts",
    [
        {"bluesky": [{"pageUrl": PAGE, "text": "New: heists. #DnD", "image": IMAGE}]},
        {"instagram": [{"pageUrl": PAGE, "text": "New guide: heists", "image": IMAGE}]},
        {"bluesky": [{"pageUrl": PAGE, "text": "How do you run a heist?", "image": IMAGE}]},
        {
            "instagram": [
                {
                    "pageUrl": "https://assets.codexcryptica.com/gallery?asset=og%2Fheist.jpg",
                    "text": "From the art gallery. Explore more at https://codexcryptica.com",
                    "image": IMAGE,
                    "galleryAsset": "true",
                }
            ]
        },
    ],
    ids=["release", "content-image", "mirrored-reminder", "gallery"],
)
@pytest.mark.parametrize("configured", [True, False])
def test_every_publishing_path_applies_the_policy(
    drafts: dict, configured: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []

    def spy(**kwargs: object):
        sent.append(str(kwargs["caption"]))
        return publish_instagram(**kwargs)

    monkeypatch.setattr("dev_agents.workflows.release_publish.publish_instagram", spy)
    comms = ReleaseCommsConfig(**({"instagram_hashtags": CONFIG} if configured else {}))

    result, errors = publish_release_drafts(
        project=ProjectConfig(repo=tmp_path, release_comms=comms),
        drafts=drafts,
        recommended_channels=["instagram"],
        env={},
        dry_run=True,
        already_published=set(),
        on_receipt=lambda receipt: None,
    )

    if not configured:
        assert result["instagram"] == []
        assert "instagram_hashtags" in errors[0]
        return
    assert errors == []
    assert len(result["instagram"]) == 1
    assert "#Heist" in sent[0]
    assert 3 <= len(tags(sent[0])) <= 5
    assert "gallery?asset=" not in sent[0]
