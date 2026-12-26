"""Read the canonical work/season directories and bind a preview to one download."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import PurePosixPath
import re
import uuid

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_formats import VIDEO_EXTENSIONS
from telepiplex_plugin_sdk.media_metadata import resolve_category_route
from telepiplex_plugin_sdk.media_metadata_v2 import scope_contains_episode, validate_media_metadata_v2

from .caption_bridge import absolute_path
from .file_executor import trusted_listing_file_info
from .media_metadata_v2 import naming_identity_from_v2, observed_episode_plan
from .media_naming import build_media_naming_plan
from .operations import OperationCancelled
from .tvdb_rename import confirmed_series_target, episode_stem, season_directory


@dataclass(frozen=True)
class LibraryVideo:
    path: str
    file_id: str
    size: int
    sha1: str

    @property
    def key(self):
        return str(PurePosixPath(self.path).with_suffix(""))


def _directory(item):
    if "is_dir" in item and item["is_dir"] in (True, False, 0, 1, "0", "1"):
        return item["is_dir"] in (True, 1, "1")
    flag = str(item.get("file_category", item.get("fc", "")))
    if not flag.isdigit():
        raise ValueError("missing file type")
    return flag == "0"


async def _info(feature, path):
    response = await feature.host.call_capability(
        "storage.provider", "get_file_info", {"args": [path], "kwargs": {"fresh": True}},
        deadline=10,
    )
    return response["value"]


async def _children(feature, path):
    info = await _info(feature, path)
    if info is None:
        return []
    if not _directory(info) or not (parent_id := feature._inventory_item_id(info)):
        raise ValueError("invalid library directory")
    return await feature._inventory_directory_items(parent_id)


def _work(feature, payload):
    contract = validate_media_metadata_v2(payload.get("media_metadata"))
    if not contract:
        raise ValueError("unconfirmed work")
    route = resolve_category_route(feature.config, contract["placement"]["category_kind"])
    if not route or route["path"] != payload.get("selected_path"):
        raise ValueError("library category changed")
    selected = absolute_path(route["path"])
    scope = contract["scope"]
    if scope["kind"] == "movie":
        plan = build_media_naming_plan(naming_identity_from_v2(contract), "", "video.mkv")
        if not plan:
            raise ValueError("unresolved movie name")
        root = str(PurePosixPath(selected) / plan.target_relative_dir)
        title = PurePosixPath(plan.file_name).stem
    else:
        root, title = confirmed_series_target(selected, contract["identity"])
        if not root:
            raise ValueError("unresolved series name")
    return root, title, scope


async def _scan(feature, root, title, scope):
    if scope["kind"] == "movie":
        folders = [(root, None, None)]
    elif scope["kind"] == "whole_series":
        folders = []
        seen = set()
        for item in await _children(feature, root):
            name = feature._inventory_item_name(item)
            match = re.fullmatch(re.escape(title) + r" Season ([0-9]+)", name)
            if not match or not _directory(item):
                continue
            season = int(match[1])
            if not season or name != season_directory(title, season):
                continue
            if season in seen:
                raise ValueError("ambiguous season directories")
            seen.add(season)
            folders.append((f"{root}/{name}", season, feature._inventory_item_id(item)))
    else:
        season = scope["season_number"]
        folders = [(f"{root}/{season_directory(title, season)}", season, None)]

    videos = []
    for folder, season, parent_id in folders:
        items = await feature._inventory_directory_items(parent_id) if parent_id else await _children(feature, folder)
        for item in items:
            name = feature._inventory_item_name(item)
            path = PurePosixPath(name)
            if not name or path.name != name:
                raise ValueError("invalid library entry")
            if path.suffix.lower() not in VIDEO_EXTENSIONS or _directory(item):
                continue
            if season is None:
                if path.stem != title:
                    continue
            else:
                match = re.search(r"E([0-9]+)$", path.stem)
                if not match:
                    continue
                episode = int(match[1])
                if not scope_contains_episode(scope, season, episode) or path.stem != episode_stem(title, season, episode):
                    continue
            info = trusted_listing_file_info(item)
            if info is None:
                # Some list responses lack a hash. A path lookup is usable
                # only when it still describes the very same listed file.
                current = await _info(feature, f"{folder}/{name}")
                if (not current or _directory(current)
                        or feature._inventory_item_id(current) != feature._inventory_item_id(item)):
                    raise ValueError("library file changed during lookup")
                info = trusted_listing_file_info(current)
            if not info or info.size <= 0 or not re.fullmatch(r"[a-f0-9]{40}", info.sha1):
                raise ValueError("library file fingerprint unavailable")
            videos.append(LibraryVideo(f"{folder}/{name}", info.provider_id, info.size, info.sha1))
    return sorted(videos, key=lambda row: row.path)


def _signature(payload, videos):
    # Never use the path alone as permission to replace a later occupant.
    facts = [payload["operation_id"], payload["job_id"], payload["media_metadata"],
             [[v.path, v.file_id, v.size, v.sha1] for v in videos]]
    return hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _unique(videos):
    return len({v.key for v in videos}) == len(videos) == len({v.file_id for v in videos})


async def preview(feature, request):
    if (request.get("context") or {}).get("caller_plugin_id") != "search":
        raise FeatureError("method_not_allowed", "only Search can preview a download")
    payload = request.get("payload") or {}
    try:
        root, title, scope = _work(feature, payload)
    except (ValueError, TypeError, KeyError) as exc:
        raise FeatureError("invalid_request", "cannot resolve library destination") from exc
    try:
        async with asyncio.timeout(10):
            videos = await _scan(feature, root, title, scope)
            if videos and not _unique(videos):
                return {"status": "ambiguous", "count": len(videos), "root": root}
            if videos:
                try:
                    supported = await feature._storage_value("supports_video_replacement")
                except FeatureError as exc:
                    if exc.code != "method_not_allowed":
                        raise
                    supported = False
                if supported is not True:
                    return {"status": "unsupported", "count": len(videos), "root": root}
            return {
                "status": "checked", "count": len(videos), "root": root,
                "signature": _signature(payload, videos),
                "examples": [{"name": PurePosixPath(v.path).name, "size": v.size} for v in videos[:3]],
            }
    except (FeatureError, ValueError, TypeError, KeyError, TimeoutError):
        # Preserve the work directory as a cleanup exclusion even when its
        # contents could not be verified. No signature can authorize a swap.
        return {"status": "unchecked", "root": root}


async def _confirm_late(feature, operation_id, videos):
    operation = feature.operations[operation_id]
    token = uuid.uuid4().hex[:16]
    decision = asyncio.get_running_loop().create_future()
    operation["replacement_prompt"] = (token, decision)
    lines = [f"整理时发现 {len(videos)} 个已有视频，下载前未核实或文件已变化。"]
    lines.extend(v.path[-350:] for v in videos[:5])
    if len(videos) > 5:
        lines.append(f"另有 {len(videos) - 5} 个视频。")
    lines.append("是否用新下载的视频覆盖？停止整理会保留新旧文件。")
    try:
        feature._raise_if_cancelled(operation_id)
        await feature._report_operation(
            operation_id, state="awaiting_input", stage="replacement_confirmation",
            status_text="\n".join(lines), control="cancel",
            details={"keyboard": [[
                {"text": "确认覆盖", "callback_data": f"rename:replace:{token}:yes"},
                {"text": "停止整理", "callback_data": f"rename:replace:{token}:stop"},
            ]]},
        )
        feature._raise_if_cancelled(operation_id)
        try:
            approved = await asyncio.wait_for(decision, 1800)
        except TimeoutError:
            approved = False
        if not approved:
            raise OperationCancelled("replacement not confirmed")
        feature._raise_if_cancelled(operation_id)
        await feature._report_operation(
            operation_id, state="running", stage="organizing",
            status_text="正在核对并替换已有视频…", control="cancel", details={},
        )
    finally:
        operation.pop("replacement_prompt", None)


def answer_prompt(feature, request, payload):
    parts = payload.split(":")
    operation = feature.operations.get(feature.owner_operations.get(feature._owner_key(request))) or {}
    prompt = operation.get("replacement_prompt")
    if (len(parts) == 3 and parts[2] in {"yes", "stop"} and prompt and prompt[0] == parts[1]
            and operation.get("state") == "awaiting_input" and operation.get("stage") == "replacement_confirmation"
            and not prompt[1].done()):
        prompt[1].set_result(parts[2] == "yes")
        return {"actions": []}
    return {"actions": [{"kind": "send_message", "text": "确认已失效，请使用最新按钮。"}]}


async def review_targets(feature, payload, targets):
    """Restrict permission to videos that the actual rename plan will place."""
    feature._raise_if_cancelled(payload["operation_id"])
    try:
        root, title, scope = _work(feature, payload)
        async with asyncio.timeout(float(feature.config.get("storage_timeout") or 120)):
            videos = await _scan(feature, root, title, scope)
    except Exception as exc:
        raise FeatureError("library_check_failed", "cannot verify existing videos") from exc
    stems = Counter(str(PurePosixPath(path).with_suffix("")) for path in targets.values())
    matching = [v for v in videos if v.key in stems]
    if not matching:
        return {}
    if not _unique(matching) or any(stems[v.key] != 1 for v in matching):
        raise FeatureError("library_ambiguous", "multiple videos for the same target")
    review = payload["library_review"]
    approved = review.get("root") == root and review.get("signature") == _signature(payload, videos)
    if approved and scope["kind"] != "movie":
        # A mapping supplied by AI alone cannot authorize deletion.
        observed = observed_episode_plan(payload["media_metadata"], payload["file_tree"])
        mapped = {
            row["source"]["file_id"]: episode_stem(title, row["season_number"], row["episode_number"])
            for row in observed["episode_map"]
        }
        matching_keys = {v.key for v in matching}
        approved = all(mapped.get(source_id) == PurePosixPath(path).stem
                       for source_id, path in targets.items()
                       if str(PurePosixPath(path).with_suffix("")) in matching_keys)
    if not approved:
        await _confirm_late(feature, payload["operation_id"], matching)
    return {v.key: vars(v) for v in matching}
