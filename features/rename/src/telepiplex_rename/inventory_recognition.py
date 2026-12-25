"""File-first inventory shared by Rename and read-only subtitle scans."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import PurePosixPath
import re

from telepiplex_plugin_sdk.episode_markers import episode_coordinates, has_multiple_episode_markers

from .content_probe import _is_usable_identity, _observed_markers, identity_query_for_paths
from .file_executor import trusted_listing_file_info
from .file_facts import FileFact, build_file_facts, marked_release_year, movie_edition, normalize_title_key, parse_file_evidence
from .file_groups import ProvisionalWorkGroup, build_provisional_groups
from .media_naming import parse_episode_marker
from telepiplex_plugin_sdk.sidecars import video_index, match_sidecar, sidecar_stem
from telepiplex_plugin_sdk.media_formats import TEXT_SUBTITLES

_SEASON_DIR = re.compile(r"(?i)(?:(?:(.+?) )?season[ ._-]*|s)\d{1,3}|第\s*\d+\s*季")
_NUMBER_ONLY = re.compile(r"(?i)(?:e(?:p|pisode)?[ ._-]*)?\d{1,3}|第\s*\d+\s*[集话話]")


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


def _canonical_edition(fact):
    # Only strip a generated label if the containing movie folder confirms
    # both the full title and the year. Preserve titles containing cut names.
    if "⋯" not in fact.absolute_path:
        return ""
    path = PurePosixPath(fact.absolute_path)
    folder = path.parent.name
    if "⋯" not in folder or not marked_release_year(folder):
        return ""
    title = folder.rsplit("⋯", 1)[-1].strip()
    if not title or not path.stem.startswith(title + " - "):
        return ""
    suffix = path.stem[len(title) + 3:]
    _, label = movie_edition("Title." + suffix + path.suffix)
    return title if label and label == suffix else ""


def _inventory_evidence(fact):
    evidence = parse_file_evidence(fact)
    if evidence.content_role not in {"main", "subtitle"}:
        return evidence
    path = PurePosixPath(fact.absolute_path)
    stem = sidecar_stem(path, subtitle=True) if fact.media_kind == "subtitle" else path.stem
    season_dir = _SEASON_DIR.fullmatch(path.parent.name)
    folder = path.parent.parent.name if season_dir else path.parent.name
    # Rename's own display folders are "中文名 (year) ⋯ English Title".
    year = marked_release_year(folder)
    title = re.sub(r"[（(](?:19|20)\d{2}[）)]", "", folder.split("⋯")[-1]).strip()
    if evidence.content_role == "main" and (edition := _canonical_edition(fact)):
        return replace(evidence, title_candidates=(edition,), title_key=normalize_title_key(edition),
                       year_hint=year)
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
    primary_videos: dict[str, FileFact]


def group_inventory(tree, root, snapshot_id):
    facts = build_file_facts(tree, root_path=root, provider="inventory", snapshot_id=snapshot_id)
    media = [fact for fact in facts if fact.media_kind in {"video", "subtitle"}]
    evidence = [_inventory_evidence(fact) for fact in media]
    primary_videos = {fact.source_id: fact for fact, item in zip(media, evidence, strict=True)
                      if item.content_role == "main"}
    return Inventory(facts, media, build_provisional_groups(evidence), primary_videos)


def inventory_signature(nodes: list[dict], verified_files: list[dict] | None = None) -> str | None:
    """Compare a whole work at its verified destinations, independent of listing order."""
    if not nodes:
        return None
    paths = None
    if verified_files is not None:
        paths = {
            row["source_id"]: row["observed_path"] for row in verified_files
            if row.get("source_id") and row.get("state") in {"organized", "no_op"}
            and row.get("observed_path") and row["observed_path"] == row.get("target_path")
        }
        if len(paths) != len(nodes) or len(paths) != len(verified_files):
            return None
    rows = []
    for node in nodes:
        try:
            info = trusted_listing_file_info(node)
        except (TypeError, ValueError):
            return None
        if (not info or not info.size or info.provider_id != node.get("file_id")
                or not re.fullmatch(r"[0-9a-f]{40}", info.sha1)):
            return None
        path = node.get("path") if paths is None else paths.get(info.provider_id)
        if not path:
            return None
        rows.append((info.provider_id, path, info.size, info.sha1))
    return hashlib.sha256(json.dumps(sorted(rows), ensure_ascii=False).encode()).hexdigest()


def inventory_query(title, year):
    """Pass the group's explicit release year to the Search planner once."""
    if title and year and str(year) not in title.split():
        return f"{title} {year}"
    return title


def caption_inventory(tree, root):
    """Return compact per-file facts. No jobs, storage mutations or metadata calls."""
    inventory = group_inventory(tree, root, "")
    videos = inventory.primary_videos
    index = None
    sidecars = defaultdict(list)
    for fact in inventory.media:
        if fact.extension not in TEXT_SUBTITLES:
            continue
        if index is None:
            index = video_index({"path": f.absolute_path, "file_id": f.source_id} for f in videos.values())
        try:
            owner, _, _ = match_sidecar(index, PurePosixPath(fact.absolute_path), confirmed=True)
        except ValueError:
            continue
        sidecars[owner["file_id"]].append({"path": fact.absolute_path, "file_id": fact.source_id,
                                          "size": fact.size, "sha1": fact.sha1})
    rows = []
    for group in inventory.groups:
        members = [videos[key] for key in group.source_ids if key in videos]
        if not members:
            continue
        title = next(iter(group.query_candidates), "")
        editions = {_canonical_edition(fact) for fact in members}
        if len(editions) == 1 and "" not in editions:
            query = editions.pop()
        else:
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
            if fact.source_id in sidecars:
                row["sidecars"] = sidecars[fact.source_id]
        counts = Counter((row["season"], row["episode"]) for row in series if "work_id" in row)
        for row in series:
            if "work_id" in row and counts[row["season"], row["episode"]] != 1:
                row["recognition_error"] = "duplicate_episode"
    return sorted(rows, key=lambda row: row["path"])
