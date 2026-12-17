"""File-local evidence shared by download, organization and subtitle search."""
from pathlib import PurePosixPath
import re
import unicodedata

from .episode_markers import episode_coordinates, has_multiple_episode_markers

_AUXILIARY_VIDEO_MARKER = re.compile(
    r"(?ix)(?:"
    r"\b(?:S|Season[ ._-]*)(?P<season>\d{1,2})"
    r"\s*[-–—_.]\s*"
    r")?"
    r"(?P<role>NCOP|NCED)\b"
    r"(?:\s*[-–—_.]\s*(?P<variant>\d{1,3})\b)?"
    r"|(?:"
    r"\b(?:S|Season[ ._-]*)(?P<short_season>\d{1,2})"
    r"\s*[-–—_.]\s*"
    r")?"
    r"(?P<short_role>OP|ED)\s*[-–—_.]\s*"
    r"(?P<short_variant>\d{1,3})\b"
)


def parse_auxiliary_video_marker(
    value: str,
) -> tuple[str, int | None, int | None] | None:
    """Return role, optional season, and variant for anime OP/ED files."""

    match = _AUXILIARY_VIDEO_MARKER.search(
        unicodedata.normalize("NFKC", str(value or ""))
    )
    if match is None:
        return None
    token = str(match.group("role") or match.group("short_role")).casefold()
    season_text = match.group("season") or match.group("short_season")
    variant_text = match.group("variant") or match.group("short_variant")
    return (
        "opening" if token.endswith("op") else "ending",
        int(season_text) if season_text else None,
        int(variant_text) if variant_text else None,
    )


_ROLES = {
    "sample": "sample", "samples": "sample", "样片": "sample",
    "trailer": "trailer", "trailers": "trailer", "preview": "trailer",
    "预告": "trailer", "预告片": "trailer", "extra": "extra", "extras": "extra",
    "featurette": "extra", "featurettes": "extra", "花絮": "extra",
    "behind the scenes": "extra", "deleted scenes": "extra", "幕后": "extra",
    "behind the scene": "extra", "deleted scene": "extra", "behindthescenes": "extra",
    "deletedscenes": "extra", "previews": "trailer", "幕后花絮": "extra",
}
_SEASON_DIR = re.compile(r"(?i)(?:(?:.+? )?season[ ._-]*|s)(\d{1,3})|第\s*(\d{1,3})\s*季")
_BARE = re.compile(r"(?i)(?:e(?:p|pisode)?[ ._-]*)?(\d{1,3})|第\s*(\d{1,3})\s*[集话話]")


def video_role(value):
    path = PurePosixPath(unicodedata.normalize("NFKC", str(value)).replace("\\", "/").casefold())
    if marker := parse_auxiliary_video_marker(str(path.with_suffix("")) if path.suffix else str(path)):
        return marker[0]
    for part in (*path.parts[:-1], path.stem):
        label = re.sub(r"[ ._-]+", " ", part).strip()
        if label in _ROLES:
            return _ROLES[label]
        if re.fullmatch(r"(?:sample|trailer|preview) ?\d{1,2}", label):
            return _ROLES[re.sub(r" ?\d+$", "", label)]
    # E.g. Film.2024.Trailer.1080p and Sample.720p. A name such as
    # "Trailer Park" still identifies a possible work.
    label = re.sub(r"[ ._-]+", " ", path.stem).strip()
    if match := re.search(r"(?:^| )(sample|trailer|preview|花絮|样片|预告片?)"
                          r"(?: ?\d{1,2})? (?:(?:480|576|720|1080|2160)p|4k|bluray|web dl)(?: |$)", label):
        return _ROLES[match[1]]
    tail = re.split(r"[ ._-]+", path.stem)[-1]
    if tail in _ROLES:
        return _ROLES[tail]
    prefix = re.match(r"^(sample|trailer|preview)[ ._-]+s\d+e\d+", path.stem)
    if prefix:
        return _ROLES[prefix[1]]
    return "main"


def scoped_episode(value, *, subtitle=False):
    """Only a direct season folder can scope a bare number. Never guess across folders."""
    path = PurePosixPath(value)
    explicit = episode_coordinates(path.name)
    if has_multiple_episode_markers(path.name):
        return None, None
    folder = path.parent
    name = path.stem
    if subtitle:
        from .sidecars import sidecar_stem, _SUBDIRS
        name = sidecar_stem(path, subtitle=True)
        if folder.name.casefold() in _SUBDIRS:
            folder = folder.parent
    season = _SEASON_DIR.fullmatch(folder.name)
    if not season:
        return explicit
    number = int(season[1] or season[2])
    if explicit[0] is not None:
        return explicit if explicit[0] == number else (None, None)
    bare = _BARE.fullmatch(name)
    if number and bare and (episode := int(bare[1] or bare[2])):
        return number, episode
    return None, None


def title_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", str(value or "")).casefold() if c.isalnum())


def movie_conflict(name, identity):
    """Reject explicit contradictions. An opaque filename alone is inconclusive."""
    stem = unicodedata.normalize("NFKC", PurePosixPath(name).stem)
    if episode_coordinates(stem)[0] is not None:
        return True
    titles = {title_key(identity.get(k)) for k in
              ("title_en", "title_zh", "title_original", "english_title", "original_title",
               "chinese_title", "naming_title")} - {""}
    if not titles:
        return False
    year = str(identity.get("year") or "")
    if title_key(stem) in titles:
        return False
    # A year in the title (e.g. 2001) is not the release year.
    dates = list(re.finditer(r"(?<![a-zA-Z0-9])(?:19|20)\d{2}(?![a-zA-Z0-9])", stem))
    for date in reversed(dates):
        prefix = title_key(stem[:date.start()])
        if not prefix or any(t.startswith(prefix + date[0]) for t in titles):
            continue
        if year and date[0] != year:
            return True
        return not any(t in prefix or prefix in t for t in titles) and len(prefix) >= 4
    return False
