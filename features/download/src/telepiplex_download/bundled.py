"""Inspect potential sidecars before any destructive download cleanup."""
from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.episode_markers import episode_coordinates

from .cleanup import DownloadCleanupError
from .subtitle_upload import MAX_BYTES


class SubtitleInspectionError(DownloadCleanupError):
    """The provider could not establish a reliable cleanup decision."""


def _batches(tree, plan):
    # Keep every competing video in scope, even across subtitle batch boundaries.
    videos, candidates = defaultdict(list), defaultdict(list)
    if not any(path.lower().endswith((".ass", ".ssa", ".srt")) for path in plan.rejected_paths):
        return
    video_paths = set(plan.retained_video_paths)
    for node in tree:
        if node.get("is_dir"):
            continue
        path = PurePosixPath(node["path"])
        if node["path"] in video_paths:
            videos[path.parent, episode_coordinates(path.name)].append(node)
        elif (path.suffix.lower() in {".ass", ".ssa", ".srt"}
              and type(node.get("size")) is int and 0 < node["size"] <= MAX_BYTES):
            candidates[path.parent].append(node)
    for directory, sidecars in candidates.items():
        nearby, batch, included = [], [], set()
        for item in sidecars:
            coordinate = episode_coordinates(PurePosixPath(item["path"]).name)
            # Caption only accepts equal coordinates (including two unmarked
            # movie stems). Never split same-episode alternatives across calls.
            group = videos.get((directory, coordinate), [])
            if directory != directory.parent:
                group = group + videos.get((directory.parent, coordinate), [])
            if not group:
                continue
            if len(group) >= 1000:
                raise SubtitleInspectionError("同一目录的候选视频过多，无法完整核对字幕归属。")
            extra = 0 if coordinate in included else len(group)
            if batch and (len(batch) == 32 or len(nearby) + extra + len(batch) >= 1000):
                yield nearby, batch
                nearby, batch, included = [], [], set()
            if coordinate not in included:
                nearby.extend(group)
                included.add(coordinate)
            batch.append(item)
        if batch:
            yield nearby, batch


def _verified_bindings(rows, videos, subtitles):
    # Require exactly one decision per candidate. Only use local snapshot facts
    # to construct paths, never an address supplied by another Feature.
    invalid = "包内字幕检查结果与实际文件不一致。"
    pending = {item["file_id"]: item for item in subtitles}
    video_ids = {item["file_id"]: item for item in videos}
    if not isinstance(rows, list) or len(rows) != len(subtitles):
        raise SubtitleInspectionError(invalid)
    bindings = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("subtitle_id"), str):
            raise SubtitleInspectionError(invalid)
        node = pending.pop(row["subtitle_id"], None)
        if node is None:
            raise SubtitleInspectionError(invalid)
        status = row.get("status")
        reasons = row.get("reasons")
        if not isinstance(reasons, list) or not all(isinstance(reason, str) for reason in reasons):
            raise SubtitleInspectionError(invalid)
        if status == "unresolved":
            if not reasons or {"unverified_subtitle_snapshot", "subtitle_read_failed", "subtitle_inspection_failed",
                               "script_detector_unavailable"}.intersection(reasons):
                raise SubtitleInspectionError("无法读取或验证包内字幕，请检查 115 和 Caption。")
            continue
        if (not isinstance(row.get("video_id"), str) or row["video_id"] not in video_ids
                or episode_coordinates(video_ids[row["video_id"]]["name"]) != episode_coordinates(node["name"])
                or not node.get("sha1") or row.get("sha1") != node["sha1"].lower()
                or type(row.get("size")) is not int or row["size"] != node["size"]
                or row.get("format") != PurePosixPath(node["path"]).suffix[1:].lower()
                or row.get("language") not in ("chi", "cht") or type(row.get("bilingual")) is not bool):
            raise SubtitleInspectionError(invalid)
        qualifies = row["language"] == "chi" and row["bilingual"]
        if status == "not_eligible" and not qualifies:
            continue
        if status != "eligible" or not qualifies or reasons:
            raise SubtitleInspectionError(invalid)
        bindings[node["path"]] = row["video_id"]
    return bindings


async def inspect_for_cleanup(host, tree, plan, payload, check_cancelled):
    bindings = {}
    inspected = False
    context = {key: payload[key] for key in ("media_metadata", "subtitle_context")
               if isinstance(payload.get(key), dict)}
    for videos, subtitles in _batches(tree, plan):
        check_cancelled()
        request = {**context, "file_tree": [
            {key: node[key] for key in ("file_id", "path", "name", "sha1", "size") if key in node}
            for node in (*videos, *subtitles)
        ]}
        try:
            response = await host.call_capability("subtitle.caption", "inspect_bundled", request, deadline=240)
        except FeatureError as exc:
            if not inspected and exc.code in {"capability_unavailable", "not_found", "method_not_allowed"}:
                return {}
            raise SubtitleInspectionError("Caption 未能完成包内字幕检查。") from None
        except (TimeoutError, ConnectionError):
            raise SubtitleInspectionError("等待包内字幕检查超时或连接中断。") from None
        check_cancelled()
        if not inspected and isinstance(response, dict) and response.get("status") == "disabled":
            return {}
        if not isinstance(response, dict) or response.get("status") != "inspected":
            raise SubtitleInspectionError("包内字幕检查没有返回完整结果。")
        bindings.update(_verified_bindings(response.get("results"), videos, subtitles))
        inspected = True
    return bindings


def annotate_tree(tree, bindings):
    """Attach evidence only to the inspected file, after checking both scans agree."""
    if not bindings:
        return tree
    return [
        {**node, "bundled_video_id": bindings[node["path"]], "language_code": "chi"}
        if node["path"] in bindings else node for node in tree
    ]
