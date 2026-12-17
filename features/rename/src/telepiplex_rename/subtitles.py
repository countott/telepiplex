"""Plan evidence-bound external subtitle organization."""

from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath
import re
import unicodedata

from telepiplex_plugin_sdk import FeatureError

from .media_naming import parse_episode_marker, sanitize_target_name


from telepiplex_plugin_sdk.media_formats import SUBTITLE_EXTENSIONS, TEXT_SUBTITLES

_SEASON = re.compile(
    r"(?i)(?:^|[ ._\-/])(?:S|Season[ ._-]*)(\d{1,2})(?:$|[ ._\-/])"
)
_BARE_EPISODE = re.compile(
    r"(?i)^(?:E|EP|Episode[ ._-]*)?(\d{1,4})(?=$|[ ._\-])"
)
SUBTITLE_FILENAME_LANGUAGE = "chi"


def bundled_subtitles(tree):
    """Return only Download's verified links, never infer coverage from filename tags."""
    links = {}
    for item in tree or ():
        if "bundled_video_id" not in item:
            continue
        video_id = item["bundled_video_id"]
        if (item.get("is_dir") or not item.get("file_id") or not isinstance(video_id, str)
                or item.get("language_code") not in {"chi", "cht"} or not video_id
                or PurePosixPath(item.get("path") or "").suffix.lower() not in TEXT_SUBTITLES
                or not re.fullmatch(r"[a-fA-F0-9]{40}", str(item.get("sha1") or ""))):
            raise FeatureError("download_tree_incomplete", "包内字幕缺少有效文件证据。")
        links[item["file_id"]] = video_id
    return links


def frozen_caption_tree(original, refreshed, placed):
    """A fresh listing is evidence, never permission to organize new neighbours."""
    by_id = {node["file_id"]: node for node in refreshed}
    allowed = set()
    for old in original:
        identity = old.get("file_id")
        current = by_id.get(identity)
        if not current or current.get("is_dir") != old.get("is_dir", False):
            raise FeatureError("media_changed", "原始文件已变化，已停止整理。")
        sha = current.get("sha1") or current.get("sha") or current.get("file_sha1") or ""
        if ((old.get("path") and current["path"] != old["path"])
                or (old.get("relative_path") and current["relative_path"] != old["relative_path"])
                or (not old.get("is_dir") and (
                    (old.get("size") is not None and str(current.get("size")) != str(old["size"]))
                    or (old.get("sha1") and sha.lower() != old["sha1"].lower())))):
            raise FeatureError("media_changed", "原始文件指纹已变化，已停止整理。")
        allowed.add(identity)
    return [node for node in refreshed if node["file_id"] in allowed or node.get("path") in placed]


def restore_bundled_subtitles(original, refreshed, links):
    """Rebind retained subtitles only if both sides survived a post-upload scan."""
    if not links:
        return
    by_id = {node["file_id"]: node for node in refreshed}
    watched = set(links) | set(links.values())
    for node in original:
        identity = node.get("file_id")
        if identity not in watched:
            continue
        current = by_id.get(identity)
        if (not current or current["is_dir"] or current["path"] != node["path"]
                or str(current.get("size")) != str(node.get("size"))
                or str(current.get("sha1") or current.get("sha") or current.get("file_sha1") or "").lower()
                != str(node.get("sha1") or "").lower()):
            raise FeatureError("download_tree_incomplete", "补字幕后包内字幕或对应视频发生变化，已停止整理。")
        if identity in links:
            current.update(bundled_video_id=links[identity], language_code=node["language_code"], sha1=node["sha1"])


def subtitle_language(node: dict) -> str:
    """Keep explicit traditional Chinese evidence through the Rename boundary."""
    explicit = str(node.get("language_code") or node.get("language") or "").casefold()
    if explicit in {"cht", "zh-hant", "zht", "zh-tw", "zh-hk"}:
        return "cht"
    if explicit in {"chi", "chs", "zh-hans", "zho", "zh-cn"}:
        return "chi"
    name = _text(str(node.get("name") or node.get("relative_path") or "")).casefold()
    if re.search(r"(?:^|[. _\-\[\]])(?:cht|zht|zh-hant|zh-tw|zh-hk|big5)(?:$|[.& _\-\[\]])|繁[體体中]", name):
        return "cht"
    if re.search(r"(?:^|[. _\-\[\]])(?:chi|chs|zho|zh-hans|zh-cn)(?:$|[.& _\-\[\]])|简[體体中]", name):
        return "chi"
    return "unknown"


def _filename_language(node):
    return "cht" if subtitle_language(node) == "cht" else "chi"


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", str(value or ""))


def _subtitle_nodes(file_tree: list[dict]) -> list[dict]:
    result = []
    for item in file_tree or []:
        if not isinstance(item, dict) or item.get("is_dir"):
            continue
        relative = str(
            item.get("relative_path") or item.get("name") or ""
        ).strip("/")
        extension = PurePosixPath(relative).suffix.lower()
        if relative and extension in SUBTITLE_EXTENSIONS:
            node = dict(item)
            node["relative_path"] = relative
            node["name"] = str(item.get("name") or PurePosixPath(relative).name)
            node["extension"] = extension
            node["source_id"] = str(
                item.get("source_id")
                or item.get("file_id")
                or item.get("fid")
                or item.get("id")
                or f"path:{relative}"
            )
            result.append(node)
    return result


def _episode_key(relative_path: str) -> tuple[int, int] | None:
    marker = parse_episode_marker(relative_path)
    if marker is not None:
        return marker
    path = PurePosixPath(relative_path)
    seasons = {
        int(match.group(1))
        for part in path.parent.parts
        for match in _SEASON.finditer(f"/{part}/")
    }
    if len(seasons) != 1:
        return None
    stem = path.stem
    match = _BARE_EPISODE.match(stem)
    if not match:
        return None
    episode = int(match.group(1))
    return (next(iter(seasons)), episode) if episode > 0 else None


def collect_subtitle_evidence(file_tree: list[dict]) -> list[dict]:
    evidence = []
    for node in _subtitle_nodes(file_tree):
        evidence.append({
            **node,
            "episode_key": _episode_key(node["relative_path"]),
            "language_code": subtitle_language(node),
            "language_profile": "unknown",
            "subtitle_variant": "unknown",
        })
    return evidence


def _operation(
    node: dict,
    *,
    final_path: str,
    target_dir: str,
    target_stem: str,
    episode_key: tuple[int, int] | None = None,
    variant_index: int = 1,
) -> dict:
    target_stem = sanitize_target_name(target_stem)
    variant = f".variant-{variant_index:02d}" if variant_index > 1 else ""
    rename_to = (
        f"{target_stem}{variant}.{_filename_language(node)}"
        f"{node['extension']}"
    )
    source_path = str(node.get("path") or "") or (
        f"{str(final_path).rstrip('/')}/{node['relative_path']}"
    )
    source_parent = source_path.rsplit("/", 1)[0]
    operation = {
        "media_kind": "subtitle",
        "content_role": "external_subtitle",
        "source_relative_path": node["relative_path"],
        "source_id": node["source_id"],
        "source_path": source_path,
        "rename_to": rename_to,
        "renamed_source_path": f"{source_parent}/{rename_to}",
        "target_dir": target_dir,
        "target_relative_path": rename_to,
        "final_path": f"{str(target_dir).rstrip('/')}/{rename_to}",
        "language_profile": "unknown",
        "language_code": subtitle_language(node),
        "subtitle_variant": "unknown",
        "extension": node["extension"],
        "source_sha1": str(
            node.get("sha1") or node.get("sha") or ""
        ).strip().lower(),
    }
    if episode_key is not None:
        operation.update({
            "episode_key": episode_key,
            "season_number": episode_key[0],
            "episode_number": episode_key[1],
        })
    return operation


def _plan_subtitles(
    evidence: list[dict],
    *,
    grouping_key,
) -> tuple[list[tuple[dict, int]], list[str]]:
    kept = []
    grouped = defaultdict(list)
    for item in evidence:
        key = grouping_key(item)
        if key is None:
            kept.append(item["relative_path"])
        else:
            grouped[(key, item["extension"], _filename_language(item))].append(item)

    planned = []
    for key in sorted(grouped, key=lambda value: str(value)):
        items = sorted(grouped[key], key=lambda item: item["source_id"])
        planned.extend((item, index) for index, item in enumerate(items, 1))
    return planned, sorted(set(kept))


def build_series_subtitle_plan(
    *,
    final_path: str,
    target_root: str,
    series_name: str,
    file_tree: list[dict],
    allowed_targets: set[tuple[int, int]] | None = None,
    episode_assignments: dict[str, tuple[int, int]] | None = None,
    video_targets: dict[str, tuple[int, int]] | None = None,
) -> dict:
    assignments = episode_assignments or {}
    evidence = collect_subtitle_evidence(file_tree)
    for item in evidence:
        assigned = assignments.get(item["relative_path"])
        if item.get("bundled_video_id"):
            # Follow the final video assignment, including corrections to a
            # release's episode numbering. Never remap by subtitle name alone.
            item["episode_key"] = (video_targets or {}).get(item["bundled_video_id"])
        elif assigned is not None:
            item["episode_key"] = assigned
        if (
            item["episode_key"] is not None
            and allowed_targets
            and item["episode_key"] not in allowed_targets
        ):
            item["episode_key"] = None

    selected, kept = _plan_subtitles(
        evidence,
        grouping_key=lambda item: item["episode_key"],
    )
    operations = []
    safe_series_name = sanitize_target_name(series_name)
    for item, variant_index in selected:
        season, episode = item["episode_key"]
        marker = f"S{season:02d}E{episode:0{3 if episode >= 100 else 2}d}"
        target_dir = (
            f"{str(target_root).rstrip('/')}/"
            f"{safe_series_name} Season {season:02d}"
        )
        operation = _operation(
            item,
            final_path=final_path,
            target_dir=target_dir,
            target_stem=f"{safe_series_name} {marker}",
            episode_key=(season, episode),
            variant_index=variant_index,
        )
        operation["target_relative_path"] = (
            f"{safe_series_name} Season {season:02d}/"
            f"{operation['rename_to']}"
        )
        operations.append(operation)
    operations.sort(key=lambda item: (
        item["season_number"], item["episode_number"],
        item["language_code"], item["extension"], item["source_id"],
    ))
    return {
        "operations": operations,
        "discard_sources": [],
        "kept_sources": kept,
        "unresolved_sources": [],
    }


def build_movie_subtitle_plan(
    *,
    final_path: str,
    target_dir: str,
    target_stem: str,
    file_tree: list[dict],
    main_video_id: str | None = None,
) -> dict:
    evidence = collect_subtitle_evidence(file_tree)
    selected, kept = _plan_subtitles(
        evidence,
        grouping_key=lambda item: "movie" if item.get("bundled_video_id", main_video_id) == main_video_id else None,
    )
    operations = [
        _operation(
            item,
            final_path=final_path,
            target_dir=target_dir,
            target_stem=target_stem,
            variant_index=variant_index,
        )
        for item, variant_index in selected
    ]
    operations.sort(key=lambda item: (
        item["language_code"], item["extension"], item["source_id"],
    ))
    return {
        "operations": operations,
        "discard_sources": [],
        "kept_sources": kept,
        "unresolved_sources": [],
    }
