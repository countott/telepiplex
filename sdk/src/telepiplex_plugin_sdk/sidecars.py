"""Shared sidecar association and original-language preference, without storage access."""
from collections import defaultdict
from pathlib import PurePosixPath
import re
import unicodedata

from .media_files import scoped_episode
from .episode_markers import episode_coordinates, has_multiple_episode_markers

_SUBDIRS = {"sub", "subs", "subtitle", "subtitles", "字幕"}
# Suffixes only establish a filename relationship. They never decide language.
_LANGUAGE = re.compile(
    r"[ ._+&\-\[【(]+(?:zh[-_](?:hans|hant|cn|tw)|chi|chs|cht|zht|zho|zh|eng|en|english|"
    r"简中|简体|繁中|繁体|中英|简英|繁英|双语|简中双语|简英双语|中英双语|chseng|chteng)[\]】)]*$"
)
_RESOLUTION = re.compile(r"[ ._-](?:480|576|720|1080|2160)p(?:[ ._-]|$)")


def sidecar_stem(path, *, subtitle=False):
    stem = unicodedata.normalize("NFKC", path.stem).casefold()
    if subtitle:
        while match := _LANGUAGE.search(stem):
            stem = stem[:match.start()]
        stem = re.sub(r"\.variant-\d+$", "", stem)
    return re.sub(r"[ ._-]+", " ", stem).strip()


def video_index(items):
    videos = defaultdict(list)
    for video in items:
        path = PurePosixPath(video["path"])
        if has_multiple_episode_markers(path.name):
            continue
        full = sidecar_stem(path)
        primary = _RESOLUTION.split(full, maxsplit=1)[0]
        for key in {full, primary}:
            if key:
                videos[path.parent, key].append(video)
        coordinate = scoped_episode(path)
        if coordinate[0] is not None:
            videos[path.parent, coordinate].append(video)
    return videos


def match_sidecar(videos, path, *, confirmed):
    if has_multiple_episode_markers(path.name):
        raise ValueError("multi_episode_subtitle")
    stem = sidecar_stem(path, subtitle=True)
    parents = [path.parent]
    if path.parent.name.casefold() in _SUBDIRS:
        parents.append(path.parent.parent)
    # A subtitle labelled only S01E02 has no title of its own. Require a
    # confirmed series and exactly one video with that coordinate, then
    # check the video title against the confirmed identity below.
    coordinate_only = bool(confirmed and re.fullmatch(r"s\d{1,3} *e\d{1,4}|\d{1,2}x\d{1,4}", stem))
    key = scoped_episode(path, subtitle=True) if coordinate_only else stem
    matches = [item for folder in parents for item in videos.get((folder, key), ())]
    if len(matches) != 1:
        raise ValueError("ambiguous_video" if matches else "no_matching_video")
    video = matches[0]
    if scoped_episode(path, subtitle=True) != scoped_episode(video["path"]):
        raise ValueError("episode_mismatch")
    return video, stem, coordinate_only


def subtitle_priority(original, language, bilingual, fmt):
    original = str(original or "").strip().casefold()
    if original in {"", "und", "unknown", "mul", "zxx"} or language not in {"chi", "cht"}:
        return 0
    if original not in {"en", "eng", "english"}:
        return 0 if bilingual else (200 if language == "chi" else 100)
    if language == "cht":
        return 100
    if bilingual and fmt in {"ass", "ssa"}:
        return 400
    return (300 if bilingual else 200) if fmt == "srt" else 0
