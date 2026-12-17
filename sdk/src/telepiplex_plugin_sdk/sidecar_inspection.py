"""Inspect potential sidecars before any destructive download cleanup."""
from __future__ import annotations

from collections import defaultdict
from pathlib import PurePosixPath

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_files import scoped_episode, video_role

from telepiplex_plugin_sdk.sidecars import subtitle_priority
from telepiplex_plugin_sdk.media_formats import TEXT_SUBTITLES
MAX_BYTES = 8 * 1024 * 1024


class SubtitleInspectionError(ValueError):
    """The provider could not establish a reliable cleanup decision."""


def _batches(tree, video_paths, candidates_paths):
    # Keep every competing video in scope, even across subtitle batch boundaries.
    videos, candidates = defaultdict(list), defaultdict(list)
    video_paths = set(video_paths)
    for node in tree:
        if node.get("is_dir"):
            continue
        path = PurePosixPath(node["path"])
        if node["path"] in video_paths and video_role(node.get("relative_path") or path) == "main":
            videos[path.parent, scoped_episode(path)].append(node)
        elif (node["path"] in candidates_paths and path.suffix.lower() in TEXT_SUBTITLES
              and type(node.get("size")) is int and 0 < node["size"] <= MAX_BYTES):
            candidates[path.parent].append(node)
    for directory, sidecars in candidates.items():
        nearby, batch, included = [], [], set()
        for item in sidecars:
            coordinate = scoped_episode(item["path"], subtitle=True)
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


def _verified_bindings(rows, videos, subtitles, original_language, deferred):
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
            # Only explicit, file-bound quality failures prove ineligibility.
            # New provider reasons and missing association evidence fail closed.
            failures = {"invalid_or_non_subtitle_content", "unresolved_ass_import", "malformed_cues",
                        "insufficient_dialogue", "no_cues", "insufficient_chinese_dialogue",
                        "non_chinese_or_multilingual_dialogue", "subtitle_source_fragment",
                        "likely_split_subtitle", "partial_bilingual_dialogue", "implausible_cue_duration",
                        "implausible_timeline", "timeline_exceeds_video", "likely_partial_subtitle",
                        "timeline_exceeds_expected_duration", "repetitive_dialogue"}
            if (not set(reasons).issubset(failures) or row.get("video_id") not in video_ids
                    or not node.get("sha1") or row.get("sha1") != node["sha1"].lower()
                    or row.get("size") != node["size"]):
                deferred.add(node["path"])
            continue
        if (not isinstance(row.get("video_id"), str) or row["video_id"] not in video_ids
                or scoped_episode(video_ids[row["video_id"]]["path"]) != scoped_episode(node["path"], subtitle=True)
                or not node.get("sha1") or row.get("sha1") != node["sha1"].lower()
                or type(row.get("size")) is not int or row["size"] != node["size"]
                or row.get("format") != PurePosixPath(node["path"]).suffix[1:].lower()
                or row.get("language") not in ("chi", "cht") or type(row.get("bilingual")) is not bool):
            raise SubtitleInspectionError(invalid)
        if not str(original_language or "").strip() or str(original_language).casefold() in {"und", "unknown", "mul", "zxx"}:
            raise SubtitleInspectionError("作品原始语言未确认，已暂停字幕清理。")
        qualifies = subtitle_priority(original_language, row["language"], row["bilingual"], row["format"])
        if status == "not_eligible" and not qualifies:
            continue
        if status != "eligible" or not qualifies or reasons:
            raise SubtitleInspectionError(invalid)
        bindings[node["path"]] = (row["video_id"], row["language"])
    return bindings


async def inspect_candidates(host, tree, video_paths, candidates, payload, check_cancelled, deferred,
                             *, protect_unavailable=False):
    bindings = {}
    inspected = False
    context = {key: payload[key] for key in ("media_metadata", "subtitle_context")
               if isinstance(payload.get(key), dict)}
    remaining = set(candidates)
    for videos, subtitles in _batches(tree, video_paths, candidates):
        remaining.difference_update(node["path"] for node in subtitles)
        check_cancelled()
        request = {**context, "file_tree": [
            {key: node[key] for key in ("file_id", "path", "name", "sha1", "size") if key in node}
            for node in (*videos, *subtitles)
        ]}
        try:
            response = await host.call_capability("subtitle.caption", "inspect_bundled", request, deadline=240)
        except FeatureError as exc:
            if exc.code == "method_not_allowed":
                raise SubtitleInspectionError("请先升级 Caption，旧版无法验证包内字幕，已停止清理。") from None
            if not inspected and exc.code in {"capability_unavailable", "not_found"}:
                if protect_unavailable:
                    deferred.update(candidates)
                return {}
            raise SubtitleInspectionError("Caption 未能完成包内字幕检查。") from None
        except (TimeoutError, ConnectionError):
            raise SubtitleInspectionError("等待包内字幕检查超时或连接中断。") from None
        check_cancelled()
        if not inspected and isinstance(response, dict) and response.get("status") == "disabled":
            if protect_unavailable:
                deferred.update(candidates)
            return {}
        if not isinstance(response, dict) or response.get("status") != "inspected":
            raise SubtitleInspectionError("包内字幕检查没有返回完整结果。")
        if response.get("policy_version") != 2:
            raise SubtitleInspectionError("请先升级 Caption，字幕规则不兼容，已停止清理。")
        bindings.update(_verified_bindings(response.get("results"), videos, subtitles,
                                           context.get("subtitle_context", {}).get("original_language"), deferred))
        inspected = True
    if remaining and not inspected and not protect_unavailable:
        try:
            status = await host.call_capability("subtitle.caption", "status", {}, deadline=5)
        except FeatureError as exc:
            if exc.code in {"capability_unavailable", "not_found"}:
                return {}
            raise SubtitleInspectionError("无法确认 Caption 状态。") from exc
        if isinstance(status, dict) and status.get("enabled") is False:
            return {}
    deferred.update(remaining)
    return bindings


def annotate_tree(tree, bindings, deferred=()):
    """Attach evidence only to the inspected file, after checking both scans agree."""
    return [
        {**node, "bundled_video_id": bindings[node["path"]][0], "language_code": bindings[node["path"]][1]}
        if node["path"] in bindings else {**node, "subtitle_review": True} if node["path"] in deferred else node for node in tree
    ]
