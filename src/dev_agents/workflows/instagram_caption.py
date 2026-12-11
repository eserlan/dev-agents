"""Instagram caption policy: 3–5 unique, relevant hashtags within Instagram's limits.

Which hashtags are relevant is project data (``release_comms.instagram_hashtags``); this
module only keeps the writer's tags, fills gaps from that configuration, and validates.
"""

from __future__ import annotations

import re
import urllib.parse

from dev_agents.config import InstagramHashtagsConfig

INSTAGRAM_CAPTION_LIMIT = 2200
INSTAGRAM_MIN_HASHTAGS = 3
INSTAGRAM_MAX_HASHTAGS = 5

# A "#" inside a word or URL (page#section) is not a hashtag, and neither is "#1".
_HASHTAG = re.compile(r"(?<![\w/&#])#(\w*[^\W\d_]\w*)")
_TRAILING_HASHTAGS = re.compile(r"(?:(?:^|(?<=\s))#\w*[^\W\d_]\w*[\s,]*)+\Z")
_URL = re.compile(r"https?://\S+")
_ENGAGEMENT_BAIT = frozenset(
    {
        "f4f",
        "follow4follow",
        "followforfollow",
        "followme",
        "instagood",
        "l4l",
        "like4like",
        "likeforlike",
        "likeforlikes",
        "tagsforlikes",
    }
)


def _hashtags_outside_urls(text: str) -> list[str]:
    return _HASHTAG.findall(_URL.sub(" ", text))


def _subject_words(parts: list[str]) -> str:
    """Lower-case words from copy and metadata; a URL contributes its path, not its host."""

    def url_path(match: re.Match[str]) -> str:
        url = urllib.parse.urlsplit(match.group(0))
        return urllib.parse.unquote(f" {url.path} {url.query} ")

    text = _HASHTAG.sub(" ", _URL.sub(url_path, " ".join(parts)))
    return " ".join(re.findall(r"[^\W_]+", text.lower()))


def _select_hashtags(
    existing: list[str], subject: str, config: InstagramHashtagsConfig
) -> list[str]:
    """The writer's tags if there are enough; otherwise top up from the configuration."""
    own: dict[str, str] = {}
    for tag in existing:
        if tag.lower() not in _ENGAGEMENT_BAIT:
            own.setdefault(tag.lower(), tag)
    if len(own) >= INSTAGRAM_MIN_HASHTAGS:
        return list(own.values())[:INSTAGRAM_MAX_HASHTAGS]
    contextual = [
        tag
        for tag, keywords in config.contextual.items()
        if any(
            (words := _subject_words([keyword]))
            and re.search(rf"\b{re.escape(words)}s?\b", subject)
            for keyword in keywords
        )
    ]
    for tag in [*contextual, *config.defaults]:
        if tag.lower() not in _ENGAGEMENT_BAIT:
            own.setdefault(tag.lower(), tag)
    return list(own.values())[:INSTAGRAM_MAX_HASHTAGS]


def prepare_instagram_caption(
    text: str,
    *,
    config: InstagramHashtagsConfig,
    page_url: str = "",
    metadata: tuple[str, ...] = (),
) -> str:
    """Build the caption: copy, then the page URL if given and missing, then the hashtags.

    Hashtags inside a sentence keep their word but move to the closing block, so shortening
    long copy can never remove them. The result may still hold fewer than the minimum when
    the configuration cannot fill the gap; ``instagram_caption_problem`` reports that.
    """
    body = text.strip()
    existing = _hashtags_outside_urls(body)
    body = _TRAILING_HASHTAGS.sub("", body).rstrip()
    # URLs are split out so that a "#fragment" inside one is left alone.
    body = "".join(
        part if _URL.fullmatch(part) else _HASHTAG.sub(r"\1", part)
        for part in re.split(f"({_URL.pattern})", body)
    )
    url = page_url.strip()
    tags = _select_hashtags(existing, _subject_words([text, page_url, *metadata]), config)
    block = " ".join(f"#{tag}" for tag in tags)

    def assemble(copy: str) -> str:
        link = url if url and url not in copy else ""
        return "\n\n".join(part for part in (copy, link, block) if part)

    caption = assemble(body)
    if len(caption) <= INSTAGRAM_CAPTION_LIMIT:
        return caption
    # Reserve the link and hashtags first, then give the copy whatever is left.
    reserved = sum(len(part) + 2 for part in (url, block) if part)
    keep = max(0, INSTAGRAM_CAPTION_LIMIT - reserved - len("…"))
    return assemble(body[:keep].rstrip() + "…")


def instagram_caption_problem(caption: str) -> str | None:
    """Why Instagram must not receive this caption, or None when it satisfies the policy."""
    tags = [tag.lower() for tag in _hashtags_outside_urls(caption)]
    if len(set(tags)) != len(tags):
        return "Instagram caption repeats a hashtag"
    if not INSTAGRAM_MIN_HASHTAGS <= len(tags) <= INSTAGRAM_MAX_HASHTAGS:
        return (
            f"Instagram caption needs {INSTAGRAM_MIN_HASHTAGS}-{INSTAGRAM_MAX_HASHTAGS} "
            f"hashtags but has {len(tags)}; set release_comms.instagram_hashtags.defaults "
            "(and contextual) in the project configuration"
        )
    if len(caption) > INSTAGRAM_CAPTION_LIMIT:
        return (
            f"Instagram caption is {len(caption)} characters; "
            f"the limit is {INSTAGRAM_CAPTION_LIMIT}"
        )
    return None
