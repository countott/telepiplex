"""File-first inventory shared by Rename and read-only subtitle scans."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
import re

from telepiplex_plugin_sdk.episode_markers import episode_coordinates, has_multiple_episode_markers

from .content_probe import (
    _is_usable_identity, _observed_markers, identity_query_for_paths, is_primary_video,
)
from .file_facts import FileFact, build_file_facts, marked_release_year, normalize_title_key, parse_file_evidence
from .file_groups import ProvisionalWorkGroup, build_provisional_groups
from .media_naming import parse_episode_marker

_SEASON_DIR = re.compile(r"(?i)(?:(?:(.+?) )?season[ ._-]*|s)\d{1,3}|第\s*\d+\s*季")
_NUMBER_ONLY = re.compile(r"(?i)(?:e(?:p|pisode)?[ ._-]*)?\d{1,3}|第\s*\d+\s*[集话話]")
_SIDECAR = re.compile(
    r"(?i)(?:\.variant-\d+)?(?:[. _-](?:chi|chs|cht|zho|zht|zh(?:[._-](?:hans|hant|cn|tw))?|"
    r"eng|en|简体?|繁体?|简中|繁中|中英|双语|简英双语|中英双语))*$"
)


def inventory_episode(path):
    """Resolve a single coordinate, rejecting contradictory folder and file hints."""
    path = PurePosixPath(path)
    if has_multiple_episode_markers(path.name):
        raise ValueError("multi_episode_video_unsupported")
    # Only the immediate season directory can scope a bare episode number.
    marker_path = path.name
    if match := _SEASON_DIR.fullmatch(path.parent.name):
        marker_path = f"{path.parent.name[len(match[1] or ''):].strip()}/{path.name}"
    seasons, episodes, unscoped = _observed_markers([marker_path])
    explicit = episode_coordinates(path.name)
    if explicit[0] is not None:
        episodes.add(explicit)
    marker = parse_episode_marker(path.stem)
    if marker:
        episodes.add(marker)
    if not (seasons or episodes or unscoped):
        return None
    if len(episodes) != 1 or unscoped:
        raise ValueError("episode_mapping_unresolved")
    season, episode = next(iter(episodes))
    if not season or not episode or seasons - {season}:
        raise ValueError("episode_mapping_unresolved")
    return season, episode


def _inventory_evidence(fact):
    evidence = parse_file_evidence(fact)
    if evidence.content_role not in {"main", "subtitle"}:
        return evidence
    path = PurePosixPath(fact.absolute_path)
    stem = _SIDECAR.sub("", path.stem) if fact.media_kind == "subtitle" else path.stem
    season_dir = _SEASON_DIR.fullmatch(path.parent.name)
    folder = path.parent.parent.name if season_dir else path.parent.name
    # Rename's own display folders are "中文名 (year) ⋯ English Title".
    year = marked_release_year(folder)
    title = re.sub(r"[（(](?:19|20)\d{2}[）)]", "", folder.split("⋯")[-1]).strip()
    # Only a scoped, title-less episode can inherit a series folder. Arbitrary
    # neighbours in the same directory are never evidence of a shared title.
    if evidence.title_key and not _NUMBER_ONLY.fullmatch(stem):
        if year and not evidence.year_hint and normalize_title_key(title) == evidence.title_key:
            return replace(evidence, year_hint=year)
        return evidence
    try:
        coord = inventory_episode(path.with_name(stem + fact.extension))
    except ValueError:
        return evidence
    if not coord:
        return evidence
    if season_dir and season_dir[1]:
        if normalize_title_key(season_dir[1]) != normalize_title_key(title):
            year = None
        title = season_dir[1]
    if not _is_usable_identity(title) or title.casefold() in {"library", "movies", "shows", "媒体库", "剧集"}:
        return replace(evidence, title_candidates=(), title_key="")
    return replace(evidence, title_candidates=(title,), title_key=normalize_title_key(title),
                   year_hint=year, season_number=coord[0], episode_number=coord[1])


@dataclass
class Inventory:
    facts: list[FileFact]
    media: list[FileFact]
    groups: list[ProvisionalWorkGroup]
    primary: set[str]


def group_inventory(tree, root, snapshot_id):
    facts = build_file_facts(tree, root_path=root, provider="inventory", snapshot_id=snapshot_id)
    media = [fact for fact in facts if fact.media_kind in {"video", "subtitle"}]
    evidence = [_inventory_evidence(fact) for fact in media]
    primary = {item.source_id for item in evidence if item.content_role == "main"}
    return Inventory(facts, media, build_provisional_groups(evidence), primary)


def _sidecar_key(fact):
    path = PurePosixPath(fact.absolute_path)
    stem = _SIDECAR.sub("", path.stem) if fact.media_kind == "subtitle" else path.stem
    return path.parent, stem.casefold()


def inventory_query(title, year):
    """Pass the group's explicit release year to the Search planner once."""
    if title and year and str(year) not in title.split():
        return f"{title} {year}"
    return title


def caption_inventory(tree, root):
    """Return compact per-file facts. No jobs, storage mutations or metadata calls."""
    inventory = group_inventory(tree, root, "")
    videos, sidecars = {}, defaultdict(list)
    for fact in inventory.media:
        if fact.media_kind == "subtitle":
            if fact.extension in {".ass", ".ssa", ".srt"}:
                sidecars[_sidecar_key(fact)].append({
                    "path": fact.absolute_path, "file_id": fact.source_id,
                    "size": fact.size, "sha1": fact.sha1,
                })
        elif fact.source_id in inventory.primary and is_primary_video(fact.relative_path):
            videos[fact.source_id] = fact
    stems = Counter(_sidecar_key(fact) for fact in videos.values())
    rows = []
    for group in inventory.groups:
        members = [videos[key] for key in group.source_ids if key in videos]
        if not members:
            continue
        title = next(iter(group.query_candidates), "")
        query = identity_query_for_paths({"resource_name": title}, [fact.relative_path for fact in members])
        if group.status != "ready" or not query:
            # Conflicting evidence must never share a previous user's choice.
            query = ""
        query = inventory_query(query, next(iter(group.year_hints), None))
        series = []
        for fact in members:
            row = {"name": fact.basename, "file_id": fact.source_id, "path": fact.absolute_path,
                   "relative_path": fact.relative_path, "size": fact.size, "sha1": fact.sha1}
            rows.append(row)
            try:
                coord = inventory_episode(fact.absolute_path)
            except ValueError as exc:
                row["recognition_error"] = str(exc)
                continue
            if coord:
                row.update(season=coord[0], episode=coord[1])
                series.append(row)
            if query:
                row.update(work_id=group.group_id + (":series" if coord else ":movie"), identity_query=query)
            elif title:
                row["identity_query"] = identity_query_for_paths({"resource_name": title}, [fact.relative_path])
            if not row.get("identity_query"):
                row["recognition_error"] = "metadata_query_unresolved"
            key = _sidecar_key(fact)
            if stems[key] == 1 and key in sidecars:
                row["sidecars"] = sidecars[key]
        counts = Counter((row["season"], row["episode"]) for row in series if "work_id" in row)
        for row in series:
            if "work_id" in row and counts[row["season"], row["episode"]] != 1:
                row["recognition_error"] = "duplicate_episode"
    return sorted(rows, key=lambda row: row["path"])
