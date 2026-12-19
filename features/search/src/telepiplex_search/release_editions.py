"""Explicit edition evidence shared by metadata discovery and release selection."""

from __future__ import annotations

from functools import lru_cache
import re

from .release_formats import normalize_release_text
from .release_identity import alternate_titles

FRAMING_LABELS = {"imax": "IMAX", "open_matte": "OPEN", "widescreen": "WIDE"}
FRAMING_TAGS = frozenset(FRAMING_LABELS)


def _words(value: str) -> str:
    return re.sub(r"[\W_]+", " ", normalize_release_text(value).casefold()).strip()


def _phrase(pattern: str) -> re.Pattern[str]:
    # English tokens need boundaries but Chinese markers often adjoin each other.
    boundary = r"(?:(?<![a-z0-9])|(?![a-z0-9]))"
    return re.compile(boundary + "(?:" + pattern + ")" + boundary)


_VARIANT = r"(?: ?(?:cut|edition|version))?"
_TAGS = {
    "directors_cut": _phrase(
        r"director(?: ?s)? (?:extended )?(?:cut|edition|version)|directors?cut|"
        r"[导導]演?剪[辑輯]?版?"
    ),
    "extended": _phrase(r"extended" + _VARIANT + r"|加[长長](?:剪[辑輯])?版?"),
    "final_cut": _phrase(r"final ?cut|最[终終]剪[辑輯]版?"),
    "uncut": _phrase(r"(?:uncut|uncensored)" + _VARIANT + r"|(?:未|[无無])[删刪][减減]版?"),
    "unrated": _phrase(r"unrated" + _VARIANT + r"|未分[级級]版?"),
    "theatrical": _phrase(r"theatrical" + _VARIANT + r"|院[线線]版|公映版"),
    "imax": _phrase(r"imax(?: ?enhanced)?" + _VARIANT + r"|imax版"),
    "open_matte": _phrase(r"open ?matte" + _VARIANT + r"|[开開]放(?:式)?[画畫]幅版?"),
    "widescreen": _phrase(r"wide ?screen" + _VARIANT + r"|[宽寬](?:[银銀]幕|屏)版?"),
    "restored": _phrase(
        r"restored (?:deleted |missing |cut )?(?:footage|scenes?)|"
        r"(?:deleted |missing |cut )?(?:footage|scenes?) restored|"
        r"(?:[还還]原|恢[复復]|[补補]回|加回)(?:被?[删刪][减減除])?(?:片段|[镜鏡][头頭]|情[节節])"
    ),
    "ultimate": _phrase(r"ultimate ?(?:edition|cut)|[终終][极極]版"),
    "special": _phrase(r"special ?edition|特[别別]版"),
}
_LABEL = re.compile("|".join(pattern.pattern for pattern in _TAGS.values()))

# References to theatrical exhibition, production or an audio track do not
# identify the framing of the video in a home release.
_NON_EDITION = re.compile(
    r"\b(?:shot|filmed|captured|released|screened) (?:in|on|for|with) imax\b|"
    r"(?<![a-z0-9])imax(?: ?enhanced)? (?:\d+ ?mm )?(?:cameras?|audio|sound(?:track)?|"
    r"(?:by )?dts(?! hd\b)(?: x)?|[257] 1|theat(?:er|re)s?|screenings?|re ?release|trailer)\b|"
    r"\b(?:audio|soundtrack|dts x) imax(?: enhanced)?\b|"
    r"imax(?: ?enhanced)? ?(?:[摄攝]影[机機]?|拍[摄攝]|音[轨軌效频頻]|[声聲]效|放映|重映)|"
    r"\b(?:non|not|no) (?:imax|theatrical|extended|uncut|unrated)\b|非 ?imax|"
    r"\b(?:extended(?: theatrical)?|theatrical) (?:trailer|preview|release|run)\b"
)
_MULTIPLE = _phrase(
    r"(?:dual|both|multi|two|three|[2-9]) ?(?:cuts?|versions?|editions?)|"
    r"[2-9] ?in ?1|(?:多|[双雙]|[两兩])版本|一片多版"
)


def _tags(words: str) -> frozenset[str]:
    return frozenset(tag for tag, pattern in _TAGS.items() if pattern.search(words))


def edition_tags(title: str) -> frozenset[str]:
    """Read explicit cut and framing labels, without inferring an unmarked cut."""
    return _tags(_NON_EDITION.sub(" ", _words(title)))


def edition_prefix_length(tokens: tuple[str, ...]) -> int:
    """Accept edition phrases before the year, never just 'Special' or 'Final'."""
    if not tokens or tokens[0][:1].isdigit():
        return 0
    for size in range(min(len(tokens), 4), 0, -1):
        if _LABEL.fullmatch(" ".join(tokens[:size])):
            return size
    return 0


def is_edition_keyword(keyword: str) -> bool:
    """Only retire complete edition keys from old score tables, never substrings."""
    words = _words(keyword)
    return words in {"完整版", "无修正", "無修正", "无码", "無碼"} or bool(_LABEL.fullmatch(words))


_RELEASE_START = _phrase(r"(?:19|20)\d{2}|s\d{1,2}(?:e\d{1,3})?")


@lru_cache(maxsize=4096)
def _release_label(title: str, identity: str) -> tuple[str, frozenset[str], bool]:
    # Gate evidence includes the actual matched alias, even for films such as
    # "The Final Cut". Keep labels between that alias and the release year.
    words = _words(title)
    if identity and (match := _phrase(re.escape(identity)).search(words)):
        words = words[:match.start()] + " " + words[match.end():]
    elif boundary := _RELEASE_START.search(words):
        words = words[boundary.end():]
    words = _NON_EDITION.sub(" ", words).strip()
    return words, _tags(words), bool(_MULTIPLE.search(words))


def _observations(item: dict) -> tuple[frozenset[str], tuple[str, ...]]:
    identity = next((
        marker.removeprefix("identity:") for marker in item.get("gate_evidence") or ()
        if marker.startswith("identity:")
    ), "")
    observed = set()
    labels = []
    for title in (str(item.get("title") or ""), *alternate_titles(item)):
        words, tags, multiple = _release_label(title, identity)
        if multiple:
            return frozenset(), ()
        observed.update(tags)
        labels.append(words)
    return frozenset(observed), tuple(labels)


def conflicting_editions(tags: set[str] | frozenset[str]) -> bool:
    """Check the cut independently of how the picture was framed."""
    cuts = tags - FRAMING_TAGS
    return bool(
        ("theatrical" in cuts and len(cuts) > 1)
        or {"directors_cut", "final_cut"} <= cuts
    )


def release_tags(item: dict) -> frozenset[str]:
    """A conflict in one field must not discard an unambiguous other field."""
    tags, _ = _observations(item)
    if len(tags & FRAMING_TAGS) > 1:
        tags -= FRAMING_TAGS
    if conflicting_editions(tags):
        tags &= FRAMING_TAGS
    return tags


def matches_edition(item: dict, option: dict) -> bool:
    """Only the selected cut constrains results, never the framing."""
    if not option:
        return True
    required = frozenset(option.get("tags") or ()) - FRAMING_TAGS
    aliases = tuple(_words(alias) for alias in option.get("aliases") or () if alias)
    if not required and not aliases:
        return True
    observed, labels = _observations(item)
    observed -= FRAMING_TAGS
    # A combined cut still needs explicit evidence for each marker.
    if aliases and len(required) <= 1 and any(
        alias and _phrase(re.escape(alias)).search(label)
        for alias in aliases for label in labels
    ):
        observed |= required
    elif not required or not required <= observed:
        return False
    if conflicting_editions(observed):
        return False
    # Prefer a more specific confirmed option only when it was actually offered.
    return not any(
        required < (set(tags) - FRAMING_TAGS) <= observed for tags in option.get("alternatives") or ()
    )
