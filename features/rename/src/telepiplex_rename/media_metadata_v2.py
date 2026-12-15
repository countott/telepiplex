"""Pure Rename helpers for the minimal immutable media_metadata v2 contract."""

from __future__ import annotations

import re
from copy import deepcopy
from pathlib import PurePosixPath

from telepiplex_plugin_sdk.episode_markers import has_multiple_episode_markers
from telepiplex_plugin_sdk.media_metadata_v2 import scope_contains_episode, validate_media_metadata_v2


_EPISODE = re.compile(
    r"(?i)(?<![A-Z0-9])S(?P<season>\d{1,3})E(?P<episode>\d{1,4})(?!\d)"
)
_VIDEO_SUFFIXES = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".wmv"}


def naming_identity_from_v2(contract: dict) -> dict:
    value = validate_media_metadata_v2(contract)
    if value is None:
        raise ValueError("invalid media_metadata v2")
    identity = value["identity"]
    return {
        "media_type": identity["media_type"],
        "chinese_title": identity["title_zh"],
        "english_title": identity["title_en"],
        "original_title": identity["title_original"],
        "naming_title": identity.get("naming_title", identity["title_en"]),
        "naming_title_kind": identity.get("naming_title_kind", "english"),
        "year": identity["year"],
        "category_kind": value["placement"]["category_kind"],
    }


def scope_allows_coordinate(
    contract: dict,
    season: int,
    episode: int,
) -> bool:
    value = validate_media_metadata_v2(contract)
    if value is None or value["identity"]["media_type"] != "series":
        return False
    try:
        season = int(season)
        episode = int(episode)
    except (TypeError, ValueError):
        return False
    return scope_contains_episode(value["scope"], season, episode)


def observed_episode_plan(contract: dict, file_tree: list[dict]) -> dict:
    validated = validate_media_metadata_v2(contract)
    if validated is None:
        raise ValueError("invalid media_metadata v2")
    scope = validated["scope"]
    coordinates: dict[tuple[int, int], list[dict]] = {}
    unresolved = []
    for raw in file_tree or ():
        if not isinstance(raw, dict) or raw.get("is_dir"):
            continue
        path = str(raw.get("relative_path") or raw.get("path") or raw.get("name") or "")
        if PurePosixPath(path).suffix.casefold() not in _VIDEO_SUFFIXES:
            continue
        name = PurePosixPath(path).name
        match = _EPISODE.search(name)
        if match is None or has_multiple_episode_markers(name):
            unresolved.append({
                "relative_path": path,
                "reason_code": "coordinate_unparseable",
            })
            continue
        season = int(match.group("season"))
        episode = int(match.group("episode"))
        if not scope_contains_episode(scope, season, episode):
            unresolved.append({
                "relative_path": path,
                "season_number": season,
                "episode_number": episode,
                "reason_code": "outside_frozen_scope",
            })
            continue
        coordinates.setdefault((season, episode), []).append(deepcopy(raw))
    episode_map = []
    for (season, episode), files in sorted(coordinates.items()):
        if len(files) != 1:
            unresolved.extend({
                "relative_path": str(item.get("relative_path") or item.get("path") or item.get("name") or ""),
                "season_number": season,
                "episode_number": episode,
                "reason_code": "duplicate_coordinate",
            } for item in files)
            continue
        episode_map.append({
            "season_number": season,
            "episode_number": episode,
            "source": files[0],
        })
    return {"episode_map": episode_map, "unresolved": unresolved}
