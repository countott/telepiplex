"""Public subtitle naming, bounded library inventory, and cloud placement."""
from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import PurePosixPath
import time
import uuid

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.episode_markers import episode_coordinates
from telepiplex_plugin_sdk.media_metadata_v2 import validate_media_metadata_v2

from .inventory import VIDEO_EXTENSIONS
from .inventory_recognition import caption_inventory, inventory_episode
from .media_metadata_v2 import naming_identity_from_v2, scope_allows_coordinate
from .media_naming import build_media_naming_plan


def verified_caption_batch(response, batch, placed):
    """Validate the entire response before advancing or saving any of its rows."""
    owners = {item["path"]: item for item in batch}
    count = response.get("processed_count", 0 if response.get("incomplete") else len(batch))
    if type(count) is not int or not 0 <= count <= len(owners):
        raise FeatureError("invalid_response", "invalid caption progress")
    processed, placements = {}, {}
    for row in response.get("results") or []:
        path = row.get("video_path")
        owner = owners.get(path)
        if (not owner or path in processed or
                (row.get("video_file_id") and row["video_file_id"] != owner.get("file_id"))):
            raise FeatureError("invalid_response", "caption returned a duplicate or foreign video")
        processed[path] = owner, row
        for receipt in row.get("placements") or []:
            if receipt.get("status") in {"placed", "exists"} and receipt.get("path"):
                target = receipt["path"]
                if target in placed or target in placements:
                    raise FeatureError("invalid_response", "duplicate subtitle destination")
                placements[target] = owner, receipt
    if "results" in response and len(processed) != count:
        raise FeatureError("invalid_response", "caption progress lacks file receipts")
    return count, processed, placements


def final_caption_result(result, successful_files, root):
    """Only verified organization receipts can move a retry to its final location."""
    result = deepcopy(result)
    if not result.get("items") and not result.get("pending"):
        return result
    result["results_id"] = uuid.uuid4().hex[:16]
    if not successful_files or not root:
        return result
    paths = {item["source_id"]: item["final_path"] for item in successful_files}
    if len(paths) != len(successful_files) or len(set(paths.values())) != len(paths):
        return result
    for row in result.get("items", []):
        if path := paths.get(row.get("video_file_id")):
            row["video_path"] = path
    for item in result.get("pending", []):
        if path := paths.get(item.get("file_id")):
            item["name"] = PurePosixPath(path).name
    targets = [*result.get("pending", []), *result.get("retry", [])]
    ids = {item.get("file_id") for item in targets}
    if (targets and len(ids) == len(targets)
            and all(key and paths.get(key) and PurePosixPath(root) in PurePosixPath(paths[key]).parents
                    for key in ids)):
        result["resume"] = result["results_id"]
    return result


def absolute_path(value):
    value = str(value or "")
    path = PurePosixPath(value)
    if not value.startswith("/") or ".." in path.parts or "\\" in value or any(ord(c) < 32 for c in value):
        raise FeatureError("invalid_request", "an absolute storage path is required")
    return str(path)


def name_subtitle(payload):
    language = str(payload.get("language") or "").lower()
    extension = str(payload.get("extension") or "").lower().lstrip(".")
    if language not in {"chi", "cht"} or extension not in {"srt", "ass", "vtt", "ssa"}:
        raise FeatureError("invalid_request", "subtitle language must be chi/cht and format must be external text subtitles")
    video = payload.get("video_path")
    if video:
        path = PurePosixPath(absolute_path(video))
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            raise FeatureError("invalid_request", "subtitle video path is not a supported media file")
        if "media_metadata" in payload:
            metadata = validate_media_metadata_v2(payload["media_metadata"])
            if metadata is None:
                raise FeatureError("invalid_media_metadata_v2", "invalid subtitle scope")
            if metadata["identity"]["media_type"] == "series":
                if payload.get("video_file_id"):
                    try:
                        season, episode = inventory_episode(path) or (None, None)
                    except ValueError as exc:
                        raise FeatureError("invalid_request", "ambiguous inventory episode") from exc
                else:
                    season, episode = episode_coordinates(path.name)
                if (not scope_allows_coordinate(metadata, season, episode)
                        or payload.get("season", season) != season
                        or payload.get("episode", episode) != episode):
                    raise FeatureError("invalid_request", "subtitle video must match the confirmed scope")
        directory, stem = str(path.parent), path.stem
    else:
        metadata = validate_media_metadata_v2(payload.get("media_metadata"))
        if metadata is None:
            raise FeatureError("invalid_media_metadata_v2", "subtitle-only naming requires confirmed media_metadata v2")
        identity = naming_identity_from_v2(metadata)
        release = ""
        if identity["media_type"] == "series":
            scope = metadata["scope"]
            try:
                season = int(payload.get("season") or payload.get("season_number") or scope.get("season_number") or 0)
                episode = int(payload.get("episode") or payload.get("episode_number") or scope.get("episode_number") or 0)
            except (TypeError, ValueError) as exc:
                raise FeatureError("invalid_request", "subtitle episode coordinates are invalid") from exc
            if not scope_allows_coordinate(metadata, season, episode):
                raise FeatureError("invalid_request", "subtitle episode must be inside the confirmed scope")
            release = f"S{season:02d}E{episode:02d}"
        plan = build_media_naming_plan(identity, release, "subtitle." + extension)
        if plan is None:
            raise FeatureError("naming_unresolved", "confirmed metadata cannot produce a subtitle filename")
        directory = str(PurePosixPath(absolute_path(payload.get("target_dir"))) / plan.target_relative_dir)
        stem = PurePosixPath(plan.file_name).stem
    variant = payload.get("variant", 1)
    if type(variant) is not int or not 1 <= variant <= 32:
        raise FeatureError("invalid_request", "invalid subtitle variant")
    if variant > 1:
        stem += f".variant-{variant:02d}"
    filename = f"{stem}.{language}.{extension}"
    return {"filename": filename, "target_dir": directory, "path": str(PurePosixPath(directory) / filename)}


async def capability(feature, request):
    method = str(request.get("method") or "")
    payload = request.get("payload") or {}
    if not isinstance(payload, dict):
        raise FeatureError("invalid_request", "subtitle request must be an object")
    if method == "caption_results":
        token, page = payload.get("token"), payload.get("page")
        if ((request.get("context") or {}).get("caller_plugin_id") != "caption"
                or not isinstance(token, str) or len(token) != 16 or type(page) is not int
                or not 1 <= page <= 99999 or not feature.jobs):
            raise FeatureError("invalid_request", "invalid caption result page")
        return await asyncio.to_thread(feature.jobs.caption_results, token,
                                       payload.get("chat_id"), payload.get("user_id"), page)
    if method == "scan_library":
        return await scan_library(feature, payload)
    if method == "place_verified_subtitle" and not (payload.get("video_path") and payload.get("video_file_id")):
        raise FeatureError("unverified_video", "video identity required before subtitle placement")
    if method not in {"name_subtitle", "place_subtitle", "place_verified_subtitle"}:
        raise FeatureError("method_not_allowed", "media.rename method is not allowed")
    if method == "name_subtitle":
        return name_subtitle(payload)
    transfer_id = str(payload.get("transfer_id") or "")
    plans = feature.__dict__.setdefault("_subtitle_plans", {})
    key = None
    if transfer_id and payload.get("chunk_count", 1) != 1:
        # Never reuse a plan across changed file identity, scope or destination.
        fields = {k: v for k, v in payload.items() if k not in {"chunk_base64", "chunk_index", "content_base64"}}
        key = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).digest()
    named = plans.get(key) or name_subtitle(payload)
    video_path = absolute_path(payload["video_path"]) if payload.get("video_path") else ""
    if video_path and not payload.get("chunk_index"):
        info = await feature._storage_value("get_file_info", video_path)
        if not info or feature._inventory_item_is_dir(info):
            raise FeatureError("media_not_found", "subtitle source video no longer exists")
        if payload.get("video_file_id"):
            if (feature._inventory_item_id(info) != payload["video_file_id"]
                    or (payload.get("video_size") and str(feature._inventory_item_size(info) or info.get("file_size")) != str(payload["video_size"]))
                    or (payload.get("video_sha1") and str(info.get("sha1") or info.get("sha") or info.get("file_sha1") or "").lower() != payload["video_sha1"])):
                raise FeatureError("media_changed", "source video changed after the library scan")
    upload = {key: payload[key] for key in ("transfer_id", "chunk_base64", "chunk_index", "chunk_count", "content_sha1", "size_bytes") if key in payload}
    if "content_base64" in payload:
        encoded = payload["content_base64"]
        if not isinstance(encoded, str) or len(encoded) > 262144:
            raise FeatureError("invalid_request", "large subtitles must use chunk transfer")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise FeatureError("invalid_request", "invalid subtitle content") from exc
        sha1 = hashlib.sha1(content).hexdigest()
        upload = {"transfer_id": hashlib.sha256((named["path"] + sha1).encode()).hexdigest(), "chunk_base64": encoded, "chunk_index": 0, "chunk_count": 1, "content_sha1": sha1, "size_bytes": len(content)}
    if payload.get("video_path"):
        if not payload.get("video_file_id"):
            raise FeatureError("unverified_video", "video identity required before subtitle placement")
        upload["video"] = {"path": video_path, "file_id": payload["video_file_id"],
                           "size": payload.get("video_size"), "sha1": payload.get("video_sha1")}
    upload["path"] = named["path"]
    method = "upload_verified_subtitle_chunk" if video_path else "upload_subtitle_chunk"
    response = await feature.host.call_capability("storage.provider", method, upload, deadline=float(feature.config.get("storage_timeout") or 120))
    result = response.get("value") if isinstance(response, dict) else None
    if not isinstance(result, dict) or result.get("status") not in {"uploading", "placed", "exists"}:
        raise FeatureError("upload_unverified", "storage did not confirm subtitle placement")
    if key is not None:
        if result["status"] == "uploading":
            if len(plans) >= 32 and key not in plans:
                plans.pop(next(iter(plans)))
            plans[key] = named
        else:
            plans.pop(key, None)
    return {**named, **result}


def _resume_media(media, root, pending, completed):
    """Account for every original target once, including missing files."""
    expected = {str(item["file_id"]): item for item in pending}
    root = PurePosixPath(root)
    targets, mapped = {}, set()
    for receipt in completed:
        key = receipt["source_id"]
        if key not in expected:
            continue
        path = receipt["final_path"]
        if key in mapped or path in targets or root not in PurePosixPath(absolute_path(path)).parents:
            raise FeatureError("inventory_incomplete", "ambiguous resume destination")
        mapped.add(key)
        targets[path] = expected[key]
    if len(expected) != len(pending) or len(targets) != len(expected):
        raise FeatureError("inventory_incomplete", "incomplete organization receipts")

    selected, seen = [], set()
    for item in media:
        path = item["path"]
        original = targets.get(path)
        if original is None:
            continue
        if path in seen:
            raise FeatureError("inventory_incomplete", "duplicate resume path")
        seen.add(path)
        digest = str(original.get("sha1") or "").lower()
        same_content = (str(item.get("sha1") or "").lower() == digest if digest
                        else item["file_id"] == original["file_id"])
        if same_content and str(item.get("size")) == str(original.get("size")):
            selected.append(item)
        else:
            selected.append({"changed_path": path})
    selected.extend({"changed_path": path} for path in targets if path not in seen)
    return selected


async def _collect(feature, root, scan):
    refresh = {"fresh": True} if "pending" in scan else {}
    info = await feature._storage_value("get_file_info", root, **refresh)
    if not info or not feature._inventory_item_is_dir(info):
        raise FeatureError("media_not_found", "library root must be an existing directory")

    def progress(folders, nodes):
        scan.update(folders=folders, nodes=nodes)
        if scan["expires"] < time.monotonic():
            raise FeatureError("invalid_cursor", "scan lease expired")

    tree = await feature._inventory_file_tree(info, root, max_nodes=50000, progress=progress)
    media = await asyncio.to_thread(caption_inventory, tree, root)
    if "pending" in scan:
        return await asyncio.to_thread(_resume_media, media, root, scan.pop("pending"), scan.pop("completed"))
    return media


def _forget(scans, token):
    scan = scans.pop(token, None)
    if scan:
        task = scan.get("task")
        if task and not task.done():
            task.cancel()
        if scan.get("timer"):
            scan["timer"].cancel()


async def scan_library(feature, payload):
    root = str(payload.get("root_path") or "")
    if not root:
        from .inventory_roots import inventory_roots
        roots = [{"name": item["name"], "path": item["path"]} for item in inventory_roots(feature.config)]
        return {"roots": roots}
    resume = str(payload.get("resume") or "")
    saved = None
    scans = getattr(feature, "_caption_scans", {})
    feature._caption_scans = scans
    cursor = str(payload.get("cursor") or "")
    token = str(payload.get("scan_id") or "")
    owner = (payload.get("chat_id"), payload.get("user_id"))
    if resume:
        if not feature.jobs or not payload.get("background"):
            raise FeatureError("invalid_cursor", "resume unavailable")
        if token or cursor:
            current = scans.get(cursor.partition(":")[0] if cursor else token)
            if not current or current.get("resume") != resume or current.get("owner") != owner:
                raise FeatureError("invalid_cursor", "resume token is not available for this owner")
            root = current["root"]
        else:
            saved = await asyncio.to_thread(feature.jobs.caption_resume, resume, *owner)
            if not saved:
                raise FeatureError("invalid_cursor", "resume token is not available for this owner")
            root = saved["root"]
    root = absolute_path(root)
    try:
        limit = max(1, min(200, int(payload.get("limit") or 100)))
    except (TypeError, ValueError) as exc:
        raise FeatureError("invalid_request", "inventory page size is invalid") from exc
    for key in list(scans):
        if scans[key]["expires"] < time.monotonic():
            _forget(scans, key)
    if payload.get("background") and not cursor:
        if token:
            cached = scans.get(token)
            if (not cached or cached["root"] != root or not cached.get("task")
                    or cached.get("resume", "") != resume):
                raise FeatureError("invalid_cursor", "library scan expired or belongs to another root")
            if payload.get("cancel"):
                _forget(scans, token)
                return {"cancelled": True}
        else:
            if len(scans) >= 8:
                raise FeatureError("capacity_exceeded", "too many active library scans")
            token = uuid.uuid4().hex
            cached = scans[token] = {"root": root, "expires": time.monotonic() + 180}
            cached["resume"] = resume
            if saved:
                cached["owner"] = owner
                cached["pending"] = saved["pending"]
                cached["completed"] = saved["completed"]
            work = _collect(feature, root, cached)
            runtime = getattr(feature, "runtime", None)
            try:
                cached["task"] = runtime.spawn(work, task_id="library:" + token) if runtime else asyncio.create_task(work)
            except BaseException:
                work.close()
                _forget(scans, token)
                raise
        cached["expires"] = time.monotonic() + 180
        if cached.get("timer"):
            cached["timer"].cancel()
        cached["timer"] = asyncio.get_running_loop().call_later(180, _forget, scans, token)
        task = cached["task"]
        try:
            done, _ = await asyncio.wait({task}, timeout=2)
            if not done:
                return {"status": "scanning", "scan_id": token,
                        "folders": cached.get("folders", 0), "nodes": cached.get("nodes", 0)}
            cached["media"] = task.result()
        except BaseException:
            _forget(scans, token)
            raise
        cached.pop("task")
        offset = 0
    elif cursor:
        try:
            token, raw_offset = cursor.split(":", 1)
            offset = int(raw_offset)
            cached = scans[token]
            if cached["root"] != root or not 0 <= offset <= len(cached["media"]):
                raise ValueError("cursor mismatch")
        except (ValueError, KeyError) as exc:
            raise FeatureError("invalid_cursor", "library scan cursor expired or belongs to another root") from exc
    else:
        info = await feature._storage_value("get_file_info", root)
        if not info or not feature._inventory_item_is_dir(info):
            raise FeatureError("media_not_found", "library root must be an existing directory")
        tree = await feature._inventory_file_tree(info, root, max_nodes=50000)
        media = await asyncio.to_thread(caption_inventory, tree, root)
        token, offset = uuid.uuid4().hex, 0
        if len(scans) >= 8:
            oldest = min((key for key in scans if "media" in scans[key]),
                         key=lambda key: scans[key]["expires"], default=None)
            if oldest is None:
                raise FeatureError("capacity_exceeded", "too many active library scans")
            _forget(scans, oldest)
        cached = {"root": root, "media": media, "expires": time.monotonic() + 1800}
        scans[token] = cached
    if cached.get("resume", "") != resume:
        raise FeatureError("invalid_cursor", "resume token mismatch")
    page = []
    page_bytes = 0
    for item in cached["media"][offset:offset + limit]:
        size = len(json.dumps(item, ensure_ascii=False).encode())
        if size > 128 * 1024:
            raise FeatureError("inventory_too_large", "a video has too many subtitle candidates")
        if page and page_bytes + size > 128 * 1024:
            break
        page.append(item)
        page_bytes += size
    next_offset = offset + len(page)
    if payload.get("background"):
        if next_offset == len(cached["media"]):
            _forget(scans, token)
        else:
            cached["expires"] = time.monotonic() + 180
            cached["timer"].cancel()
            cached["timer"] = asyncio.get_running_loop().call_later(180, _forget, scans, token)
    # Both kinds of rows count towards the same cursor and byte budget.
    result = {"root_path": root, "snapshot_complete": True, "media": page, "total": len(cached["media"]),
              "next_cursor": f"{token}:{next_offset}" if next_offset < len(cached["media"]) else ""}
    if resume:
        result.update(resume=resume, media=[row for row in page if "changed_path" not in row],
                      changed=[row["changed_path"] for row in page if "changed_path" in row])
    return result
