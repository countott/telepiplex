"""Read-only assessment of sidecars in a verified download tree."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
import hashlib
from pathlib import PurePosixPath
import re
import unicodedata

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.episode_markers import episode_coordinates, has_multiple_episode_markers
from telepiplex_plugin_sdk.storage_paths import normalize_115_directory

from .matching import match_candidate
from .metadata import _duration, make_query, video_items
from .models import MediaQuery, SubtitleCandidate, SubtitleDocument
from .quality import inspect_subtitle, subtitle_priority

CHUNK_BYTES = 192 * 1024
_MAX_BYTES = 8 * 1024 * 1024
_SUPPORTED = {".srt", ".ass", ".ssa"}
_SIDECARS = _SUPPORTED | {".vtt", ".sup", ".idx", ".sub"}
_SUBDIRS = {"sub", "subs", "subtitle", "subtitles", "字幕"}
# Suffixes only establish a filename relationship. They never decide language.
_LANGUAGE = re.compile(
    r"[ ._+&\-\[【(]+(?:zh[-_](?:hans|hant|cn|tw)|chi|chs|cht|zho|zh|eng|en|english|"
    r"简中|简体|繁中|繁体|中英|简英|繁英|双语|简中双语|简英双语|中英双语|chseng|chteng)[\]】)]*$"
)
_RESOLUTION = re.compile(r"[ ._-](?:480|576|720|1080|2160)p(?:[ ._-]|$)")


def _stem(path, *, subtitle=False):
    stem = unicodedata.normalize("NFKC", path.stem).casefold()
    if subtitle:
        while match := _LANGUAGE.search(stem):
            stem = stem[:match.start()]
    return re.sub(r"[ ._-]+", " ", stem).strip()


def _index(tree):
    if not isinstance(tree, list) or len(tree) > 1000:
        raise FeatureError("invalid_request", "expected a bounded download tree")
    subtitles, paths, ids = [], set(), set()
    for item in tree:
        if not isinstance(item, dict):
            raise FeatureError("invalid_request", "invalid download node")
        if item.get("is_dir") is True:
            continue
        try:
            path = normalize_115_directory(item.get("path"), allow_relative=False, allow_root=False)
        except ValueError:
            raise FeatureError("invalid_request", "invalid download path") from None
        file_id = item.get("file_id")
        if (path != item["path"] or len(path) > 4096 or item.get("is_dir", False) is not False
                or not isinstance(file_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", file_id)
                or item.get("name", PurePosixPath(path).name) != PurePosixPath(path).name
                or path in paths or file_id in ids):
            raise FeatureError("invalid_request", "conflicting download identity")
        ids.add(file_id)
        paths.add(path)
        if PurePosixPath(path).suffix.casefold() in _SIDECARS:
            subtitles.append(item)
    if len(subtitles) > 32:
        raise FeatureError("invalid_request", "at most 32 subtitles per inspection")
    videos = defaultdict(list)
    for video in video_items(tree):
        path = PurePosixPath(video["path"])
        if has_multiple_episode_markers(path.name):
            continue
        full = _stem(path)
        primary = _RESOLUTION.split(full, maxsplit=1)[0]
        for key in {full, primary}:
            if key:
                videos[path.parent, key].append(video)
        coordinate = episode_coordinates(path.name)
        if coordinate[0] is not None:
            videos[path.parent, coordinate].append(video)
    return videos, subtitles


def _match(videos, path, metadata, context):
    if has_multiple_episode_markers(path.name):
        raise ValueError("multi_episode_subtitle")
    stem = _stem(path, subtitle=True)
    parents = [path.parent]
    if path.parent.name.casefold() in _SUBDIRS:
        parents.append(path.parent.parent)
    # A subtitle labelled only S01E02 has no title of its own. Require a
    # confirmed series and exactly one video with that coordinate, then
    # check the video title against the confirmed identity below.
    coordinate_only = bool(metadata is not None and re.fullmatch(r"s\d{1,3} *e\d{1,4}|\d{1,2}x\d{1,4}", stem))
    key = episode_coordinates(path.name) if coordinate_only else stem
    matches = [item for folder in parents for item in videos.get((folder, key), ())]
    if len(matches) != 1:
        raise ValueError("ambiguous_video" if matches else "no_matching_video")
    video = matches[0]
    name = PurePosixPath(video["path"]).name
    season, episode = episode_coordinates(name)
    if episode_coordinates(path.name) != (season, episode):
        raise ValueError("episode_mismatch")
    if metadata is not None:
        query = make_query(metadata, context, video)
        if query.media_type == "movie" and season is not None:
            raise ValueError("episode_for_movie")
    else:
        query = MediaQuery(stem, video_path=video["path"], release_name=name,
                           media_type="series" if season is not None else "movie",
                           season=season, episode=episode, duration_seconds=_duration(video.get("duration_seconds")))
    title = _stem(PurePosixPath(name)) if coordinate_only else stem
    candidate = SubtitleCandidate("bundled", video["file_id"], title, release_name=path.stem)
    if not match_candidate(query, candidate).accepted:
        raise ValueError("metadata_mismatch")
    return video, query


async def _read(host, item):
    body = bytearray()
    token = None
    for index, offset in enumerate(range(0, item["size"], CHUNK_BYTES)):
        payload = ({"transfer_id": token} if index else
                   {key: item[key] for key in ("path", "file_id", "sha1", "size")})
        payload["chunk_index"] = index
        response = await host.call_capability("storage.provider", "read_subtitle_chunk", payload, deadline=30)
        part = response["value"]
        if index == 0:
            token = part["transfer_id"]
        if (not isinstance(token, str) or not token or part["transfer_id"] != token
                or type(part["chunk_index"]) is not int or part["chunk_index"] != index):
            raise ValueError("wrong subtitle chunk")
        chunk = base64.b64decode(part["chunk_base64"], validate=True)
        if len(chunk) != min(CHUNK_BYTES, item["size"] - offset):
            raise ValueError("wrong subtitle chunk length")
        body.extend(chunk)
    if hashlib.sha1(body).hexdigest() != item["sha1"].lower():
        raise ValueError("wrong subtitle digest")
    return bytes(body)


def _verified_snapshot(item):
    return (type(item.get("size")) is int and 0 < item["size"] <= _MAX_BYTES
            and isinstance(item.get("sha1"), str) and re.fullmatch(r"[a-fA-F0-9]{40}", item["sha1"]))


async def _read_report(host, item, query):
    path = PurePosixPath(item["path"])
    try:
        content = await _read(host, item)
    except Exception as exc:
        raise FeatureError("subtitle_read_failed", "could not verify existing subtitle") from exc
    document = SubtitleDocument(path.name, path.suffix[1:], content)
    try:
        return await asyncio.to_thread(inspect_subtitle, document, query)
    except Exception as exc:
        raise FeatureError("subtitle_inspection_failed", "could not inspect existing subtitle") from exc


async def existing_subtitle(host, candidates, query):
    """Use the library language policy, independent of download cleanup rules."""
    error = None
    for item in candidates:
        if not _verified_snapshot(item):
            error = FeatureError("unverified_subtitle_snapshot", "cannot verify the subtitle snapshot")
            continue
        try:
            report = await _read_report(host, item, query)
        except FeatureError as exc:
            error = exc
            continue
        if subtitle_priority(query, report):
            return {"status": "exists", "path": item["path"], "language": report.language,
                    "bilingual": report.bilingual, "format": report.format}
    if error:
        raise error
    return None


async def _inspect(host, item, videos, metadata, context):
    path = PurePosixPath(item["path"])
    result = {"subtitle_id": item["file_id"], "status": "unresolved"}
    if path.suffix.casefold() not in _SUPPORTED:
        return {**result, "reasons": ["unsupported_subtitle_format"]}
    if not _verified_snapshot(item):
        return {**result, "reasons": ["unverified_subtitle_snapshot"]}
    try:
        video, query = _match(videos, path, metadata, context)
    except ValueError as exc:
        return {**result, "reasons": [str(exc)]}
    result.update(video_id=video["file_id"], sha1=item["sha1"].lower(), size=item["size"])
    try:
        report = await _read_report(host, item, query)
    except FeatureError as exc:
        return {**result, "reasons": [exc.code]}
    reasons = list(report.reasons)
    if report.accepted:
        if report.language != "chi":
            reasons.append("not_simplified_chinese")
        if not report.bilingual:
            reasons.append("not_bilingual")
        result["status"] = "not_eligible" if reasons else "eligible"
    return {**result, "format": report.format, "encoding": report.encoding,
            "language": report.language, "bilingual": report.bilingual, "cue_count": report.cue_count,
            "bilingual_ratio": report.bilingual_ratio, "timing_verified": report.timing_verified,
            "reasons": reasons, "warnings": list(report.warnings)}


async def inspect_bundled(host, payload):
    """Return per-file evidence only. This method never searches, places or deletes."""
    videos, subtitles = _index(payload.get("file_tree"))
    metadata, context = payload.get("media_metadata"), payload.get("subtitle_context") or {}
    if not isinstance(context, dict):
        raise FeatureError("invalid_request", "invalid subtitle context")
    results = [await _inspect(host, item, videos, metadata, context) for item in subtitles]
    return {"status": "inspected", "results": results}
