"""External subtitles for download handoff, library inventory and standalone queries."""
from __future__ import annotations

import asyncio
import base64
from collections import Counter, deque
from copy import deepcopy
import hashlib
from itertools import islice
import json
import logging
from pathlib import Path, PurePosixPath
import re
import time
import uuid

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.storage_paths import normalize_115_directory
from telepiplex_plugin_sdk.media_files import scoped_episode
from telepiplex_plugin_sdk.media_metadata_v2 import scope_contains_episode, validate_media_metadata_v2
from telepiplex_plugin_sdk.operation_cache import OperationCache

from .bundled import CHUNK_BYTES, existing_subtitle, inspect_bundled
from .engine import CaptionEngine
from .interaction import metadata_choice_view, result_label, result_page_view
from .metadata import make_query, metadata_query, original_language, same_work, scan_groups, scan_probe, video_items
from .store import CaptionStore

logger = logging.getLogger("telepiplex.caption")
TERMINAL = frozenset({"completed", "cancelled", "failed", "interrupted"})
SESSION_TTL = 1800
_INVENTORY_WRITE_BATCH = 1000
_MAX_SAVED_CHOICES = 128
_RETRY_DELAY = 2
_TRANSIENT_SOURCE_ERRORS = {"unavailable", "timeout", "download_timeout"}
_TASK_CODE = r"(?:[0-9a-f]{12}|[0-9a-f]{16})"


async def _wait_for_retry():
    await asyncio.sleep(_RETRY_DELAY)


def _choice_kind(resolved):
    if resolved.get("status") == "confirmation_required" and resolved.get("candidates"):
        return "metadata"
    if resolved.get("status") == "resolved" and not original_language(resolved.get("subtitle_context")):
        return "language"
    return ""


def _owner(request):
    return int(request.get("chat_id") or 0), int(request.get("user_id") or 0)


def _args(request):
    value = request.get("args") or []
    return " ".join(str(item) for item in value) if isinstance(value, list) else str(value).strip()


def _response(text, *, keyboard=None, session=None, edit=False):
    action = {"kind": "edit_message" if edit else "send_message", "text": text}
    if keyboard:
        action["data"] = {"keyboard": keyboard}
    result = {"actions": [action]}
    if session:
        result["session"] = {"state": session}
    return result


def _path(value):
    try:
        return normalize_115_directory(value, allow_relative=False, allow_root=True)
    except ValueError:
        raise ValueError("请输入 115 内的绝对路径，例如 /字幕。")


class CaptionFeature:
    def __init__(self, *, config, host, state_path, providers=None, engine=None):
        self.config = dict(config)
        self.host = host
        self.store = CaptionStore(Path(state_path) / "caption.db")
        self.engine = engine or CaptionEngine(self.config, providers=providers)
        self.runtime = None
        self.operations = OperationCache()
        self._last_enrichment = None
        self._auto_lock = asyncio.Lock()
        self._inspection_lock = asyncio.Lock()
        self._reviews = {}

    def bind_runtime(self, runtime):
        self.runtime = runtime

    async def validate_config(self, request):
        config = request.get("config") or request.get("payload") or request
        if not isinstance(config, dict):
            raise FeatureError("invalid_config", "caption config must be an object")
        if "output_path" in config:
            try:
                _path(config["output_path"])
            except ValueError as exc:
                raise FeatureError("invalid_config", str(exc)) from None
        if config.get("source_profile", "balanced") not in ("balanced", "all"):
            raise FeatureError("invalid_config", "invalid subtitle source profile")
        return {"valid": True}

    async def capability(self, request):
        method = str(request.get("method") or "")
        payload = request.get("payload") or {}
        if method == "status":
            return {"enabled": self.config.get("enabled", True), "external_only": True,
                    "automatic": self.config.get("automatic", True), "policy_version": 2,
                    "source_profile": self.config.get("source_profile", "balanced"),
                    "providers": [getattr(p, "name", type(p).__name__) for p in self.engine.providers]}
        if method == "inspect_bundled":
            if not self.config.get("enabled", True):
                return {"status": "disabled", "results": []}
            if not isinstance(payload, dict):
                raise FeatureError("invalid_request", "invalid bundled subtitle request")
            async with self._inspection_lock:
                return await inspect_bundled(self.host, payload)
        if method != "prepare_download":
            raise FeatureError("method_not_allowed", "subtitle.caption method is not allowed")
        if not self.config.get("enabled", True) or not self.config.get("automatic", True):
            return {"status": "disabled", "added_count": 0, "results": [], "warnings": []}
        async with self._auto_lock:
            result = await self.prepare_download(payload)
            ids = {node.get("path"): node.get("file_id") for node in payload.get("file_tree") or []}
            diagnostics = []
            for row in result["results"]:
                path = row.get("video_path")
                if ids.get(path):
                    row["video_file_id"] = ids[path]
                if search := row.pop("search", None):
                    diagnostics.append((path, search))
                row["placements"] = [{k: p[k] for k in ("path", "status", "reason", "language", "file_id",
                    "sha1", "size", "format", "provider") if k in p} for p in row.get("placements", [])]
            if diagnostics and payload.get("job_id"):
                await asyncio.to_thread(self.store.diagnostics, str(payload["job_id"]), diagnostics)
            return result

    async def prepare_download(self, payload):
        total_budget = float(self.config.get("automatic_timeout_seconds", 240))
        # Both features run on this Host. Bound the caller's monotonic deadline
        # by Caption's own limit, including time spent waiting for the auto lock.
        started = float(payload.get("started_at") or time.monotonic())
        stop_at = min(started + total_budget, float(payload.get("stop_at") or started + total_budget))
        total_budget = max(0, stop_at - started)
        metadata = payload.get("media_metadata") or (payload.get("metadata") or {}).get("media_metadata")
        metadata = validate_media_metadata_v2(metadata)
        if metadata is None:
            return {"status": "metadata_required", "added_count": 0, "results": [], "warnings": ["confirmed_metadata_required"]}
        items = video_items(payload.get("file_tree") or [])
        if not items:
            return {"status": "no_media", "added_count": 0, "results": [], "warnings": ["verified_video_tree_required"]}
        results = []
        if metadata["identity"]["media_type"] == "series":
            candidates = []
            for item in items:
                name = PurePosixPath(str(item.get("path") or "")).name
                coordinate = scoped_episode(item.get("path") or name)
                candidates.append((item, coordinate if name == (item.get("name") or name) else (None, None)))
            counts = Counter(coord for _, coord in candidates)
            items = []
            for item, coord in candidates:
                if scope_contains_episode(metadata["scope"], *coord) and counts[coord] == 1:
                    items.append(item)
                else:
                    results.append({"status": "metadata_required", "reason": "episode_outside_scope_or_ambiguous",
                                    "video_path": item.get("path", ""), "placements": []})
        if not items:
            return self._batch_result(results)
        unsettled = set()
        context = payload.get("subtitle_context") or (payload.get("metadata") or {}).get("subtitle_context") or {}
        if not original_language(context):
            # Reuse only successful, identity-checked lookups within the same
            # download. Never transfer this evidence to a separate manual scan.
            key = (payload.get("job_id"), metadata["metadata_id"])
            cached = self._last_enrichment
            if key[0] and cached and cached[0] == key and cached[1] > time.monotonic():
                extra = cached[2]
            else:
                extra = {}
                try:
                    resolved = await asyncio.wait_for(self._resolve(metadata_query(metadata)), min(60, total_budget * 0.25, max(0, stop_at - time.monotonic())))
                    if resolved.get("status") == "resolved" and same_work(metadata, resolved.get("media_metadata") or {}):
                        extra = resolved.get("subtitle_context") or {}
                        if key[0] and original_language(extra):
                            self._last_enrichment = (key, stop_at, extra)
                except (FeatureError, TimeoutError):
                    pass
            context = {**extra, **{k: v for k, v in context.items() if v and k != "original_language"}}
            if not original_language(context):
                results.extend({"status": "metadata_required", "reason": "original_language_unknown",
                                "video_path": item["path"], "placements": []} for item in items)
                return self._batch_result(results)
        try:
            async with asyncio.timeout(max(0, stop_at - time.monotonic())):
                for item in items:
                    remaining = stop_at - time.monotonic()
                    if remaining <= min(30, total_budget * 0.2):
                        return dict(self._batch_result(results, warnings=["automatic_timeout"], incomplete=True), needs_rescan=bool(unsettled))
                    # Leave time to hand an accepted subtitle to Rename.
                    retrieval_budget = min(float(self.config.get("retrieval_timeout_seconds", 180)),
                                           remaining - min(30, total_budget * 0.2))
                    try:
                        results.append(await self._process(metadata, context, item=item, timeout_seconds=retrieval_budget, unsettled=unsettled))
                    except FeatureError as exc:
                        results.append({"status": "failed", "reason": exc.code,
                                        "video_path": item["path"], "placements": []})
        except TimeoutError:
            return dict(self._batch_result(results, warnings=["automatic_timeout"], incomplete=True),
                        needs_rescan=bool(unsettled))
        return dict(self._batch_result(results), needs_rescan=bool(unsettled))

    async def command(self, request):
        if str(request.get("command") or "") == "caption_config":
            return _response("字幕配置已移至 Host，请从 /config 打开。", session="close")
        args = _args(request)
        if match := re.fullmatch(r"cleanup ([0-9a-f]{12}) ([1-9]\d{0,4})", args):
            token, number = match.groups()
            owner = _owner(request)
            rows = self.store.page(token, owner, int(number), limit=1, kind="cleanup")
            if not rows:
                return _response("没有这条待清理记录。")
            code = uuid.uuid4().hex[:12]
            self._reviews[owner] = (code, time.monotonic()+300, rows[0])
            return _response(f"待移除的非英语作品双语字幕\n{rows[0]['path']}\n确认只移除这一份，请在 5 分钟内发送 /caption remove {code}")
        if match := re.fullmatch(r"remove ([0-9a-f]{12})", args):
            review = self._reviews.pop(_owner(request), None)
            if not review or review[0] != match[1] or time.monotonic() >= review[1]:
                return _response("清理确认已过期，请重新查看文件。")
            try:
                receipt = await self.host.call_capability("storage.provider", "remove_reviewed_subtitle",
                                                          review[2], deadline=60)
            except FeatureError:
                return _response("未能确认清理结果，请重新扫描。")
            return _response("已移除确认的双语字幕。" if receipt.get("value") is True else "文件核验失败，未移除。")
        if match := re.fullmatch(rf"resume\s+({_TASK_CODE})", args):
            return self._start(request, "scan", f"resume {match[1]}")
        if match := re.fullmatch(rf"results\s+({_TASK_CODE})(?:\s+([1-9][0-9]{{0,4}}))?", args):
            return await self._results(request, match[1], int(match[2] or 1))
        if re.match(r"(?:results|resume)(?:\s|$)", args):
            return _response("请使用原会话里的 12 位或 16 位任务码。\n/caption results <任务码> [页码]\n/caption resume <任务码>")
        if not args or args == "scan":
            return self._start(request, "menu", "")
        if args.startswith("scan") and args[4:5].isspace():
            try:
                root = _path(args[4:].strip())
            except ValueError as exc:
                return _response(str(exc))
            return self._start(request, "scan", root)
        try:
            query, source_url = self._query_input(args)
        except ValueError as exc:
            return _response(str(exc))
        return self._start(request, "query", query, source_url=source_url)

    async def _results(self, request, token, page, *, edit=False):
        chat_id, user_id = _owner(request)
        if len(token) == 16:
            try:
                result = await self.host.call_capability("media.rename", "caption_results",
                    {"token": token, "page": page, "chat_id": chat_id, "user_id": user_id}, deadline=10)
            except FeatureError:
                return _response("暂时无法读取整理任务的字幕明细，请确认 Rename 已更新并启用。")
        else:
            result = await asyncio.to_thread(self.store.result_page, token, (chat_id, user_id), page)
        if not result.get("rows"):
            return _response("本页没有可查看的字幕记录，请核对原会话、任务码和页码。")
        text, keyboard = result_page_view(token, page, result)
        return _response(text, keyboard=keyboard, edit=edit)

    def _query_input(self, value):
        value = str(value).strip()
        if not value or len(value) > 2000:
            raise ValueError("请输入片名和年份；剧集可加 S01E02。")
        source_url = ""
        if "--source" in value:
            match = re.fullmatch(r"(.+?)\s+--source\s+(https://\S+)", value)
            if not match or "--source" in match[1] or not any(
                    getattr(p, "supports_detail_url", lambda _: False)(match[2]) for p in self.engine.providers):
                raise ValueError("请使用 片名 年份 --source 字幕详情链接；支持 SubHD、字幕库、Subf2m、R3SUB 等已接入来源的正规详情页。")
            value, source_url = match[1].strip(), match[2]
        return value, source_url

    def _active_operation(self, request):
        return next((op for op in self.operations.values()
                     if (op["chat_id"], op["user_id"]) == _owner(request)
                     and op["state"] not in TERMINAL), None)

    def _operation_response(self, operation):
        return {"actions": [], "session": {"state": "close" if operation["state"] in TERMINAL else "open"},
                "operation": self._view(operation)}

    def _start(self, request, kind, value, *, source_url=""):
        if not self.config.get("enabled", True):
            return _response("字幕模块已停用，请先启用 caption。")
        active = self._active_operation(request)
        if (active and active["state"] == "awaiting_input"
                and (active.get("session") or {}).get("expires", 0) < time.time()):
            self._expired(active)
            active = None
        if active:
            return self._operation_response(active)
        chat_id, user_id = _owner(request)
        text = {"menu": "正在读取媒体目录。", "scan": "正在扫描媒体文件。", "query": "正在确认作品。"}[kind]
        if kind == "scan" and value.startswith("resume "):
            text = "正在核对原任务的视频和字幕。"
        operation = {"operation_id": uuid.uuid4().hex, "chat_id": chat_id, "user_id": user_id,
                     "state": "running", "stage": "metadata" if kind == "query" else "inventory",
                     "status_text": text, "control": "cancel", "revision": 1, "details": {}, "kind": kind,
                     "input": value, "source_url": source_url, "cancel_event": asyncio.Event()}
        self.operations[operation["operation_id"]] = operation
        self.store.save(operation)
        self._spawn(operation, self._run(operation, kind, value))
        return self._operation_response(operation)

    def _menu_view(self, operation, page=0):
        roots = operation.get("menu_roots") or []
        last = max(0, (len(roots) - 1) // 8)
        page = min(max(0, page), last)
        token = operation["operation_id"][:12]
        def button(label, action):
            return {"text": label, "callback_data": f"caption:menu:{token}:{action}"}
        keyboard = [[button(str(root.get("name") or root["path"])[:80], f"root-{i}")]
                    for i, root in enumerate(roots) if page * 8 <= i < (page + 1) * 8]
        navigation = []
        if page:
            navigation.append(button("上一页", f"page-{page - 1}"))
        if page < last:
            navigation.append(button("下一页", f"page-{page + 1}"))
        if navigation:
            keyboard.append(navigation)
        keyboard.append([button("输入其他目录", "path"), button("单独查找字幕", "query")])
        text = "选择要补齐外挂字幕的目录：" if roots else "没有已配置媒体目录，可输入 115 目录或单独查找字幕。"
        if last:
            text += f"\n第 {page + 1}/{last + 1} 页"
        operation["session"] = {"kind": "menu", "page": page, "expires": time.time() + SESSION_TTL}
        return text, {"keyboard": keyboard}

    async def _load_menu(self, operation):
        response = await self.host.call_capability("media.rename", "scan_library", {}, deadline=30)
        self._check_cancel(operation)
        operation["menu_roots"] = [dict(root, path=_path("/" + str(root["path"]).strip("/"))) for root in response.get("roots") or []
                                   if isinstance(root, dict) and root.get("path")]
        text, details = self._menu_view(operation)
        await self._report(operation, state="awaiting_input", stage="inventory_root_selection", control="exit",
                           status_text=text, details=details)

    def _spawn(self, operation, awaitable):
        if self.runtime is None:
            awaitable.close()
            raise FeatureError("runtime_unavailable", "caption runtime is not bound")
        task_id = "caption:" + operation["operation_id"] + ":" + uuid.uuid4().hex[:8]
        operation["task"] = self.runtime.spawn(awaitable, task_id=task_id)

    async def _resolve(self, query, *, confirmation=None, probe=None):
        method = "confirm_metadata" if confirmation else "resolve_metadata"
        payload = dict(confirmation) if confirmation else {"query": query}
        if probe:
            payload["probe"] = probe
        return await self.host.call_capability("media.search", method, payload, deadline=180)

    async def _run(self, operation, kind, value, *, resolved=None):
        try:
            # Command results register ownership in Host after dispatch returns.
            await self._confirm_ownership(operation)
            if kind == "menu":
                await self._load_menu(operation)
                return
            if kind == "scan":
                if (operation.get("inventory") or {}).get("confirmed"):
                    await self._run_scan_batch(operation, resolved=resolved)
                else:
                    await self._scan(operation, value)
                return
            resolved = resolved or await self._resolve(value)
            self._check_cancel(operation)
            if await self._await_resolution(operation, resolved):
                return
            if resolved.get("status") != "resolved":
                await self._report(operation, state="failed", stage="metadata_unresolved", control="",
                    status_text="未能确认作品或季集范围，请补充年份、作品链接或 S01E02。", details={"reason": resolved.get("reason_code", "metadata_unresolved")})
                return
            context = resolved.get("subtitle_context") or {}
            await self._report(operation, state="running", stage="caption", control="cancel", status_text="正在检索、下载并检查外挂字幕。", details={})
            result = await self._process(resolved["media_metadata"], context, operation=operation)
            await self._finish(operation, self._batch_result([result]))
        except asyncio.CancelledError:
            await self._cancelled(operation)
        except Exception as exc:
            logger.warning("字幕任务失败 (%s)", type(exc).__name__)
            reason = str(getattr(exc, "code", type(exc).__name__))
            text = "字幕任务未完成，已写入的文件保留。"
            if kind == "scan" and value.startswith("resume ") and not operation.get("scan_confirmed"):
                text = {
                    "invalid_cursor": "找不到可续处理的任务，请在原会话核对任务码。记录已过期时请重新扫描。",
                    "media_changed": "整理后的视频已变化或缺失，本次未写入字幕。请核对文件并重新扫描。",
                    "media_not_found": "找不到整理后的目录，请核对目录并重新扫描。",
                }.get(reason, "未能完整核对原任务，本次未写入字幕。请稍后用原任务码重试。")
            text += self._save_unfinished(operation)
            await self._report(operation, state="failed", stage="failed", control="", status_text=text,
                               details={"reason": reason})

    async def _await_resolution(self, operation, resolved, *, members=None):
        self._check_cancel(operation)
        video_path = str(members[0].get("path") or "") if members else ""
        kind = _choice_kind(resolved)
        if kind == "metadata":
            candidates = list(resolved["candidates"])[:5]
            operation["session"] = {"kind": "metadata", "resolved": resolved, "candidates": candidates,
                                    "expires": time.time() + SESSION_TTL}
            text, details = metadata_choice_view(candidates, operation["operation_id"], video_path=video_path)
            stage = "metadata_choice"
        elif kind == "language":
            operation["session"] = {"kind": "language", "resolved": resolved, "expires": time.time() + SESSION_TTL}
            text = "请选择作品的原始语言，以便按对应的优先级查找字幕。"
            if video_path:
                text += "\n当前文件：" + video_path[:240]
            stage = "original_language"
            details = {"keyboard": [[{
                "text": label, "callback_data": f"caption:language:{operation['operation_id'][:12]}:{code}"
            }] for label, code in (("英语", "en"), ("中文／粤语", "zh"), ("其他语言", "und-other"))]}
        else:
            operation["session"] = {}
            return False
        if members:
            inventory = operation["inventory"]
            count = len(members)
            revision = operation["revision"] + 1
            if len(inventory["groups"]) > 1 or resolved.get("refreshed_choice"):
                operation["session"]["choice_revision"] = str(revision)
                for row in details["keyboard"]:
                    for button in row:
                        button["callback_data"] += f":{revision}"
            if resolved.get("refreshed_choice"):
                text += "\n上次的候选已过期，请按更新后的列表重新选择。"
            text += (f"\n集中确认 · 还剩 {len(inventory['deferred'])} 部（含本部）"
                     f" · 已处理 {inventory['index']}/{inventory['total']} 个视频")
            text += f"\n本次选择适用于本部的 {count} 个视频。跳过后可在结果中续处理。"
            details["keyboard"].append([{
                "text": f"跳过本部（{count} 个视频）",
                "callback_data": f"caption:skip:{operation['operation_id'][:12]}:{revision}",
            }])
        await self._report(operation, state="awaiting_input", stage=stage, control="exit",
                           status_text=text, details=details)
        return True

    async def _read_library(self, operation, root, resume):
        cursor, scan_id, total = "", "", None
        items, changed, seen_cursors = [], [], set()
        while True:
            self._check_cancel(operation)
            request = {"root_path": root, "cursor": cursor, "limit": 100,
                       "background": True, "scan_id": scan_id}
            if resume:
                request.update(resume=resume, user_id=operation["user_id"], chat_id=operation["chat_id"])
            try:
                inventory = await self.host.call_capability("media.rename", "scan_library", request, deadline=180)
                if inventory.get("status") == "scanning":
                    scan_id = inventory["scan_id"]
                    await self._report(operation, state="running", stage="inventory", control="cancel",
                        status_text=f"正在扫描媒体库，已读 {inventory['folders']} 个目录、{inventory['nodes']} 个项目。",
                        details={"folders": inventory["folders"], "nodes": inventory["nodes"]})
                    continue
            except asyncio.CancelledError:
                if scan_id and not cursor:
                    try:
                        await self.host.call_capability("media.rename", "scan_library",
                            {**request, "scan_id": scan_id, "cancel": True}, deadline=5)
                    except Exception:
                        pass
                raise
            self._check_cancel(operation)
            if resume and inventory.get("resume") != resume:
                raise FeatureError("invalid_cursor", "unverified resume scope")
            if not inventory.get("snapshot_complete"):
                raise FeatureError("inventory_incomplete", "library scan was not complete")
            if total is None:
                total = inventory.get("total")
            if inventory.get("total", total) != total:
                raise FeatureError("inventory_incomplete", "inventory changed during pagination")
            items.extend(inventory.get("media") or [])
            if resume:
                changed.extend(inventory.get("changed") or [])
            if len(items) + len(changed) > 50000:
                raise FeatureError("inventory_too_large", "library inventory exceeds 50000 media files")
            cursor = str(inventory.get("next_cursor") or "")
            if not cursor:
                break
            if cursor in seen_cursors:
                raise FeatureError("inventory_incomplete", "library pagination did not advance")
            seen_cursors.add(cursor)
        # Read all pages before asking for confirmation; no subtitle retrieval or
        # storage writes occur until the user starts this fixed batch.
        count = len(items) + len(changed)
        if total is not None and total != count:
            raise FeatureError("inventory_incomplete", "inventory count did not match the scanned pages")
        if resume and (total is None or len({row["path"] for row in items}.union(changed)) != count):
            raise FeatureError("inventory_incomplete", "ambiguous resume inventory")
        return items, changed

    async def _scan(self, operation, root):
        operation.pop("scan_confirmed", None)
        resume = root[7:] if root.startswith("resume ") else ""
        skipped, changed = 0, []
        if len(resume) == 12:
            from .recovery import reconcile
            saved = await asyncio.to_thread(self.store.resume, resume, _owner(operation))
            if not saved:
                raise FeatureError("invalid_cursor", "未找到本人已确认的字幕扫描清单。")
            items, skipped, changed = await reconcile(self, operation, saved)
        else:
            items, changed = await self._read_library(operation, root, resume)
        # Persist the validated inventory before confirmation. Keep transactions
        # bounded independently of the page size used for transport.
        for pos in range(0, len(items), _INVENTORY_WRITE_BATCH):
            self._check_cancel(operation)
            await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "inventory", pos,
                                    items[pos:pos + _INVENTORY_WRITE_BATCH])
        self._check_cancel(operation)
        remaining = len(items)
        excluded = [{"video_path": path, "status": "failed", "reason": "media_changed"} for path in changed]
        text = (f"续处理核对完成，待处理 {remaining} 个视频文件。" if resume else
                f"扫描完成：{root[:240]}\n发现 {len(items)} 个视频文件。")
        if skipped:
            text += f" 已核实并跳过 {skipped} 个已完成视频。"
        if changed:
            text += f"\n{len(changed)} 个文件已变化或缺失，已跳过，请核对后重新扫描。"
        if resume and not remaining:
            if changed:
                await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "result", 0, excluded)
                text += f"\n查看逐项结果 /caption results {operation['operation_id'][:12]}"
            else:
                text += "\n无需再补字幕。"
            await self._report(operation, state="failed" if changed else "completed",
                               stage="media_changed" if changed else "completed", control="",
                               status_text=text, details={"skipped": skipped, "changed": len(changed)})
            return
        operation["scan_count"] = len(items)
        operation["inventory"] = {"groups": scan_groups(items), "total": len(items), "group": 0,
                                  "results": excluded, "index": 0, "confirmed": False}
        operation["session"] = {"kind": "scan_confirmation", "expires": time.time() + SESSION_TTL}
        token = operation["operation_id"][:12]
        keyboard = []
        if remaining:
            keyboard.append([{"text": f"开始补字幕（{remaining}）", "callback_data": f"caption:menu:{token}:confirm"}])
        keyboard.append([{"text": "返回目录", "callback_data": f"caption:menu:{token}:back"}])
        text += "\n确认后先处理能识别的作品，只补缺失或不合格的字幕。需要选片或确认语言的作品留到最后逐部确认。" if items else "\n没有可补字幕的视频文件。"
        await self._report(operation, state="awaiting_input", stage="inventory_confirmation", control="exit",
                           status_text=text, details={"total": remaining, "changed": len(changed), "keyboard": keyboard})

    async def _save_progress(self, operation, inventory):
        rows = inventory["results"]
        start = inventory.get("saved", 0)
        await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "result", start, rows[start:])
        inventory["saved"] = len(rows)

    async def _run_scan_batch(self, operation, *, resolved=None):
        inventory = operation["inventory"]
        groups, results = inventory["groups"], inventory["results"]
        deferred = inventory.setdefault("deferred", deque())
        next_update = 0.0
        while inventory["group"] < len(groups) or deferred:
            self._check_cancel(operation)
            reviewing = inventory["group"] == len(groups)
            if reviewing:
                members, saved = deferred[0]
                if resolved is None:
                    resolved = saved
            else:
                members = groups[inventory["group"]]
            if inventory.pop("skip_current", False):
                results.extend({"status": "skipped", "reason": "user_skipped", "video_path": item["path"],
                                "video_file_id": item.get("file_id"), "placements": []} for item in members)
                inventory["index"] += len(members)
                deferred.popleft()
                resolved = None
                await self._save_progress(operation, inventory)
                continue
            first = members[0]
            error = first.get("recognition_error")
            status = "metadata_required"
            matched = None
            expired = reviewing and (resolved or {}).get("reason_code") in {"resolution_expired", "resolution_not_found"}
            if not error and (resolved is None or expired):
                query = first.get("identity_query") or self._query_for_file(first)
                try:
                    fresh = await self._resolve(query, probe=scan_probe(members))
                    if not expired:
                        resolved = fresh
                    elif _choice_kind(fresh) == "metadata":
                        # Never transfer a selection to a different list of candidates.
                        resolved = dict(fresh, refreshed_choice=True)
                except FeatureError as exc:
                    status, error = "failed", exc.code
            if not error and not reviewing and _choice_kind(resolved):
                # Bound retained Search responses. Re-resolve overflow groups when they reach the front.
                deferred.append((members, resolved if len(deferred) < _MAX_SAVED_CHOICES else None))
                inventory["group"] += 1
                resolved = None
                if time.monotonic() >= next_update:
                    await self._report(operation, state="running", stage="caption", control="cancel",
                        status_text=(f"已检查 {inventory['group']}/{len(groups)} 部作品，"
                                     f"{len(deferred)} 部留到最后确认。"),
                        details={"processed": inventory["index"], "total": inventory["total"]})
                    next_update = time.monotonic() + 2
                continue
            if not error:
                if reviewing and await self._await_resolution(operation, resolved, members=members):
                    return
                if resolved.get("status") != "resolved":
                    error = resolved.get("reason_code") or "ambiguous_metadata"
                elif first.get("identity_query"):
                    metadata = validate_media_metadata_v2(resolved.get("media_metadata"))
                    expected = "series" if first.get("season") is not None else "movie"
                    if not metadata or metadata["identity"]["media_type"] != expected:
                        error = "media_type_mismatch"
                    elif expected == "series":
                        matched = {tuple(pair) for pair in resolved.get("matched_episodes", [])}
                        if not matched:
                            error = "inventory_match_unavailable"
            for item in members:
                self._check_cancel(operation)
                processed, total = inventory["index"], inventory["total"]
                if processed % 20 == 0 or time.monotonic() >= next_update:
                    await self._report(operation, state="running", stage="caption", control="cancel",
                        status_text=(f"正在补齐外挂字幕：{processed + 1}/{total}\n{str(item.get('name') or '')[:240]}"
                                     f"\n中断后可用 /caption resume {operation['operation_id'][:12]}"),
                        details={"processed": processed, "total": total})
                    next_update = time.monotonic() + 2
                    self._check_cancel(operation)
                reason = error
                if not reason and matched is not None and (item["season"], item["episode"]) not in matched:
                    reason = "episode_not_confirmed"
                if reason:
                    results.append({"status": status, "video_path": item["path"], "reason": reason, "placements": []})
                else:
                    try:
                        results.append(await self._process(resolved["media_metadata"], resolved.get("subtitle_context") or {},
                                                           item=item, operation=operation))
                    except FeatureError as exc:
                        self._check_cancel(operation)
                        results.append({"status": "failed", "video_path": item["path"], "reason": exc.code, "placements": []})
                inventory["index"] += 1
                row = results[-1]
                self._set_reason(row)
                row["video_file_id"] = item.get("file_id")
                if search := row.get("search"):
                    row["search"] = {k:search[k] for k in ("reason", "warnings", "source_profile", "candidate_limit_reached", "retried_sources") if k in search}
                    row["search"]["providers"] = [{k:x[k] for k in ("provider", "status") if k in x}
                                                   for x in search.get("providers") or []]
                # Include any unsaved failures in the next receipt transaction.
                if row.get("placements") or len(results) - inventory.get("saved", 0) >= 50:
                    await self._save_progress(operation, inventory)
                if results[-1].get("status") == "failed":
                    await self._report(operation, state="running", stage="caption", control="cancel",
                        status_text=f"字幕处理失败：{processed + 1}/{total}\n{item['path'][:240]}",
                        details={"processed": processed + 1, "total": total, "reason": results[-1].get("reason")})
            if reviewing:
                deferred.popleft()
            else:
                inventory["group"] += 1
            resolved = None
        await self._finish(operation, self._batch_result(results))

    @staticmethod
    def _query_for_file(item):
        path = PurePosixPath(str(item.get("path") or item.get("name") or ""))
        stem = path.stem
        # Already organized TV filenames may contain only SxxExx. Parent folder
        # supplies the work title while the basename retains the episode.
        if re.fullmatch(r"(?i)s\d+e\d+(?:[ ._-].*)?", stem):
            parent = path.parent
            if re.fullmatch(r"(?i)(?:season|s)[ ._-]*\d+", parent.name):
                parent = parent.parent
            return f"{parent.name} {stem}"
        return stem.replace(".", " ").replace("_", " ")

    async def _retrieve(self, query, operation, timeout_seconds):
        """Retry only failed sources, before any placement and within the original budget."""
        budget = float(timeout_seconds if timeout_seconds is not None else self.config.get("retrieval_timeout_seconds", 180))
        deadline = time.monotonic() + budget
        source_url = (operation or {}).get("source_url", "")
        options = {"source_url": source_url} if source_url else {}
        if timeout_seconds is not None:
            options["timeout_seconds"] = budget
        selections, report = await self.engine.retrieve(query, **options)
        if selections or report.get("status") not in {"unavailable", "no_match"}:
            return selections, report
        sources = {r["provider"] for r in report.get("providers", []) if r.get("provider")
                   and r.get("status") in _TRANSIENT_SOURCE_ERRORS
                   and all(s in _TRANSIENT_SOURCE_ERRORS for s in r.get("download_failures", ()))}
        examined = report.get("examined_candidates", 0)
        limit = getattr(self.engine, "limit", 30) - examined
        if not sources or limit <= 0 or deadline - time.monotonic() <= _RETRY_DELAY:
            return selections, report
        self._check_cancel(operation)
        if operation:
            await self._report(operation, state="running", stage="caption", control="cancel",
                status_text=f"部分字幕来源暂时不可用，{_RETRY_DELAY} 秒后自动重试一次。\n{query.video_path[-240:] or query.title}",
                details=operation.get("details") or {})
            if deadline - time.monotonic() <= _RETRY_DELAY:
                return selections, report
        await _wait_for_retry()
        self._check_cancel(operation)
        remaining = deadline - time.monotonic()
        if remaining < 0.01:
            return selections, report
        selections, retry = await self.engine.retrieve(query, source_url=source_url, timeout_seconds=remaining,
                                                        only_sources=sources, candidate_limit=limit)
        updated = {row["provider"]: row for row in retry.get("providers", [])}
        combined = {**report, **retry, "retried_sources": sorted(sources),
                    "providers": [updated.get(row.get("provider"), row) for row in report["providers"]],
                    "examined_candidates": examined + retry.get("examined_candidates", 0),
                    "searched_sources": report.get("searched_sources", []),
                    "rejections": (report.get("rejections", []) + retry.get("rejections", []))[:50],
                    "warnings": list(dict.fromkeys(report.get("warnings", []) + retry.get("warnings", [])))}
        # A failed retry covers only a subset. Keep the outcome of other sources that responded.
        if report["status"] == "no_match" and retry["status"] == "unavailable" and not retry.get("retrieval_budget_reached"):
            combined["status"] = "no_match"
        return selections, combined

    async def _process(self, metadata, context, *, item=None, operation=None, timeout_seconds=None, unsettled=None):
        try:
            query = make_query(metadata, context, item)
        except ValueError as exc:
            return {"status": "metadata_required", "reason": str(exc), "video_path": (item or {}).get("path", ""), "placements": []}
        scan_video = item if item and item.get("path") else None
        if scan_video and scan_video.get("sidecars"):
            review = (operation or {}).get("inventory", {}).setdefault("review", [])
            existing = await existing_subtitle(self.host, scan_video["sidecars"], query, review=review)
            self._check_cancel(operation)
            if existing:
                return {"status": "completed", "video_path": query.video_path, "placements": [existing]}
        selections, report = await self._retrieve(query, operation, timeout_seconds)
        if query.media_type == "series" and query.episode is None:
            report.setdefault("warnings", []).append("series_coverage_unverified")
        placements = []
        for selection in selections:
            self._check_cancel(operation)
            try:
                known = {row["path"] for row in (scan_video or {}).get("sidecars", [])}
                for variant in range(1, 33):
                    if known and variant < 32:
                        suffix = "" if variant == 1 else f".variant-{variant:02d}"
                        target = PurePosixPath(query.video_path).with_suffix(
                            f"{suffix}.{selection.quality.language}.{selection.document.format}")
                        if str(target) in known:
                            # All these files have already failed the content policy.
                            continue
                    try:
                        if unsettled is not None:
                            unsettled.add(query.video_path)
                        placed = await self._place(metadata, selection, operation=operation,
                                                   scan_video=scan_video, variant=variant)
                        if unsettled is not None:
                            unsettled.discard(query.video_path)
                        break
                    except FeatureError as exc:
                        if unsettled is not None and exc.code in {
                                "target_conflict", "media_changed", "unverified_video", "media_not_found",
                                "method_not_allowed", "invalid_request", "upgrade_required"}:
                            unsettled.discard(query.video_path)
                        if exc.code != "target_conflict" or variant == 32 or not scan_video:
                            raise
                        self._check_cancel(operation)
                placements.append({**selection.summary(), **placed})
            except FeatureError as exc:
                placements.append({**selection.summary(), "status": "failed", "reason": exc.code})
        success = sum(p.get("status") in {"placed", "exists"} for p in placements)
        status = "completed" if placements and success == len(placements) else "partial" if success else report["status"]
        if placements and not success:
            status = "failed"
        return {"status": status, "video_path": query.video_path, "placements": placements, "search": report}

    async def _place(self, metadata, selection, *, operation=None, scan_video=None, variant=1):
        content = selection.quality.normalized_text.encode("utf-8")
        if not content or len(content) > 8 * 1024 * 1024:
            raise FeatureError("subtitle_size_invalid", "subtitle file exceeds 8 MiB or is empty")
        sha1 = hashlib.sha1(content).hexdigest()
        query = selection.query
        fields = {"media_metadata": metadata, "video_path": query.video_path,
                  "target_dir": self.config.get("output_path", "/字幕"),
                  "language": selection.quality.language, "extension": selection.document.format,
                  "season": query.season, "episode": query.episode}
        if variant > 1:
            fields["variant"] = variant
        if scan_video and scan_video.get("file_id"):
            fields.update(video_file_id=scan_video["file_id"], video_size=scan_video.get("size"),
                          video_sha1=scan_video.get("sha1"))
        transfer_identity = {key: value for key, value in fields.items() if key != "media_metadata"}
        transfer_identity.update(metadata_id=metadata.get("metadata_id"), content_sha1=sha1)
        if not query.video_path:
            # Metadata IDs identify the work, not its editable display titles
            # or placement category. Those fields determine standalone paths.
            transfer_identity["naming_metadata"] = metadata
        transfer_id = hashlib.sha256(json.dumps(transfer_identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        count = (len(content) + CHUNK_BYTES - 1) // CHUNK_BYTES
        if scan_video and operation and operation.get("scan_confirmed") and query.video_path:
            suffix = "" if variant == 1 else f".variant-{variant:02d}"
            target = PurePosixPath(query.video_path).with_suffix(
                f"{suffix}.{selection.quality.language}.{selection.document.format}")
            intent = {"intent":True, "video_path":query.video_path, "video_file_id":scan_video.get("file_id"),
                      "path":str(target), "sha1":sha1, "size":len(content)}
            await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "intent",
                                    operation["inventory"]["index"], [intent])
        response = {}
        index = 0
        while index < count:
            self._check_cancel(operation)
            # Older Rename versions do not forward the bound video identity.
            # A distinct method prevents a silent downgrade on the write path.
            method = "place_verified_subtitle" if query.video_path else "place_subtitle"
            response = await self.host.call_capability("media.rename", method, {
                **fields, "transfer_id": transfer_id, "chunk_index": index, "chunk_count": count,
                "content_sha1": sha1, "size_bytes": len(content),
                "chunk_base64": base64.b64encode(content[index * CHUNK_BYTES:(index + 1) * CHUNK_BYTES]).decode("ascii"),
            }, deadline=150, idempotency_key=f"caption:{transfer_id}:{index}")
            if response.get("status") in {"placed", "exists"}:
                return {"sha1": sha1, "size": len(content), **response}
            next_index = response.get("next_chunk_index")
            if (response.get("status") != "uploading" or type(next_index) is not int
                    or not index < next_index < count):
                raise FeatureError("upload_unverified", "subtitle transfer was not acknowledged")
            # A durable receiver may already have several chunks from an
            # interrupted attempt. Resume at its first missing chunk.
            index = next_index
        raise FeatureError("upload_unverified", "storage did not confirm subtitle placement")

    @staticmethod
    def _set_reason(row):
        if row.get("status") != "completed" and not row.get("reason"):
            row["reason"] = next((p["reason"] for p in row.get("placements", []) if p.get("reason")),
                                 (row.get("search") or {}).get("reason") or row.get("status"))

    @staticmethod
    def _batch_result(results, *, warnings=None, incomplete=False):
        added = existing = failed = retried = 0
        failures = set()
        sources = {}
        for row in results:
            if (row.get("search") or {}).get("retried_sources"):
                retried += 1
            if row.get("status") != "completed":
                failed += 1
                failures.add(row.get("status"))
                CaptionFeature._set_reason(row)
            for placement in row.get("placements", ()):
                kind = placement.get("status")
                if kind == "placed":
                    added += 1
                elif kind == "exists":
                    existing += 1
                else:
                    continue
                if len(sources) < 5:
                    provider = str(placement.get("provider") or "")
                    if provider and provider not in sources:
                        sources[provider] = {
                            "provider": provider, "source_page": str(placement.get("source_page") or ""),
                            "text": "字幕服务由 assrt.net 提供" if provider == "assrt" else f"字幕来源：{provider}",
                        }
        if results and not failed and not incomplete:
            status = "completed"
        elif added or existing:
            status = "partial"
        else:
            status = next((s for s in ("failed", "metadata_required", "unavailable") if s in failures), "no_match")
        return {"status": status,
                "added_count": added, "existing_count": existing, "retried_count": retried,
                "processed_count": len(results), "unmatched_count": failed, "results": results,
                "results_truncated": False,
                "attribution": list(sources.values()),
                "warnings": list(warnings or []), "incomplete": incomplete, "needs_rescan": incomplete}

    async def _finish(self, operation, result):
        rows = result["results"]
        written, existing = result["added_count"], result["existing_count"]
        text = f"外挂字幕处理完成：新增 {written}，已存在 {existing}，未完成 {result['unmatched_count']}。"
        reasons = {row.get("reason") for row in rows}
        if "inventory_match_unavailable" in reasons:
            text += "\n未取得已核对的季集清单，请确认 Search 已更新至 2.14.0 或更高版本。"
        if reasons & {"method_not_allowed", "upgrade_required", "unverified_video"}:
            text += "\n字幕写入需要文件身份校验，请更新 Rename 和 Download 后重试。"
        if reasons & {"media_changed", "subtitle_read_failed", "unverified_subtitle_snapshot", "subtitle_inspection_failed"}:
            text += "\n部分视频或已有字幕无法核实，已跳过这些文件，请检查后重新扫描。"
        if rows and all(row.get("status") == "skipped" for row in rows):
            text = f"已跳过本批全部 {len(rows)} 个视频，未检索或写入字幕。"
        elif not written and not existing:
            no_sources = rows and all((row.get("search") or {}).get("reason") == "no_eligible_sources" for row in rows)
            if no_sources:
                text += "\n没有适用的已启用字幕来源，请检查来源设置或详情链接来源是否被关闭。"
            else:
                text += "\n" + {"metadata_required": "部分作品身份、季集或原始语言尚未确认。",
                                  "unavailable": "字幕来源暂时不可用。", "failed": "字幕下载或写入失败。"}.get(result["status"], "未找到通过匹配和内容检查的字幕。")
                if result["status"] == "no_match" and not operation.get("source_url") and any(
                        (row.get("search") or {}).get("source_profile") == "balanced" for row in rows):
                    text += "\n可在 /caption_config 切换到全部来源，或提供字幕详情链接继续查找。"
        provider_issues = {}
        issue_labels = {"auth_required": "待补充授权", "user_action_required": "需在来源网站完成操作",
            "unavailable": "暂时不可用", "timeout": "请求超时", "rate_limited": "访问额度受限",
            "access_denied": "来源拒绝访问", "invalid_response": "来源返回格式异常",
            "catalog_incomplete": "目录未完整读取", "unsafe_path": "归档路径无法安全读取",
            "invalid_config": "来源配置需要调整"}
        warnings = set()
        counts, preview = Counter(), []
        can_resume = False
        for row in rows:
            if row.get("status") != "completed":
                counts[result_label(row)] += 1
                if len(preview) < 50:
                    preview.append(row)
                if row.get("reason") != "media_changed":
                    can_resume = True
            search = row.get("search")
            if not search:
                continue
            warnings.update(search.get("warnings") or [])
            if search.get("candidate_limit_reached"):
                warnings.add("candidate_limit_reached")
            for provider in search.get("providers") or []:
                if provider.get("status") in issue_labels:
                    provider_issues[provider.get("provider", "来源")] = provider
        if retried := result.get("retried_count"):
            text += f"\n{retried} 项检索遇到来源临时故障，已自动重试一次。"
        explicit_sources = {p.name for p in self.engine.providers if operation.get("source_url") and
            getattr(p, "supports_detail_url", lambda _: False)(operation["source_url"])}
        visible_issues = sorted(provider_issues.values(), key=lambda p: (
            p.get("provider") not in explicit_sources, p.get("status") == "auth_required"))
        for provider in visible_issues[:4]:
            label = issue_labels[provider["status"]]
            text += f"\n{str(provider['provider'])}：{label}。"
        if len(provider_issues) > 4:
            text += f"\n另有 {len(provider_issues) - 4} 个来源受限，详细状态已保存在本次任务结果中。"
        if "series_coverage_unverified" in warnings:
            text += "\n仅保存能确认季集的字幕；未核验整季／全剧是否齐全。"
        if "candidate_limit_reached" in warnings:
            text += "\n已达到本次候选检查上限，结果是已检查候选中的最优项。"
        if "retrieval_budget_reached" in warnings:
            text += "\n已达到本次查找时限，保留已完成内容检查的最优字幕；其余候选未检查完。"
        placed_paths = (p["path"] for row in rows for p in row.get("placements", ())
                        if p.get("path") and p.get("status") in {"placed", "exists"})
        paths = list(islice(placed_paths, 5)) if written or existing else []
        if paths:
            text += "\n" + "\n".join(str(path)[-220:] for path in paths)
            text += "\n已检查字幕内容与格式；未验证逐句音画同步。"
        for source in result.get("attribution") or []:
            text += "\n" + source["text"][:90]
            if source["source_page"].startswith("https://") and len(source["source_page"]) <= 240:
                text += "\n" + source["source_page"]
        # Keep the durable audit in the Feature store and a bounded Host summary.
        review = (operation.get("inventory") or {}).get("review", [])
        if review:
            await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "cleanup", 0, review)
            text += (f"\n有 {len(review)} 份非英语作品双语字幕待确认，尚未删除。"
                     f"\n逐份查看 /caption cleanup {operation['operation_id'][:12]} 1（末位为序号）")
        # The journal has every result; keep only a bounded preview in the operation.
        start = (operation.get("inventory") or {}).get("saved", 0)
        for pos in range(start, len(rows), 100):
            await asyncio.to_thread(self.store.save_rows, operation["operation_id"], "result", pos, rows[pos:pos+100])
        if counts or operation.get("scan_confirmed") or len(rows) > 1000:
            text += "".join(f"\n{str(reason)[:80]} × {count}" for reason, count in counts.most_common(5))
            text += f"\n查看逐项结果 /caption results {operation['operation_id'][:12]}"
        if operation.get("scan_confirmed"):
            result["can_resume"] = can_resume
            if result["can_resume"]:
                text += f"\n继续处理 /caption resume {operation['operation_id'][:12]}"
        if len(rows) <= 50:
            preview = rows
        elif len(preview) < 50:
            preview.extend(islice((r for r in rows if r["status"] == "completed"), 50 - len(preview)))
        operation["result"] = dict(result, results=preview, results_truncated=len(preview) < len(rows))
        operation["session"] = {}
        operation.pop("inventory", None)
        final_state = "failed" if result["status"] in {"failed", "unavailable", "metadata_required"} else "completed"
        await self._report(operation, state=final_state, stage="completed" if final_state == "completed" else result["status"], control="", status_text=text,
            details={k: result[k] for k in ("status", "added_count", "existing_count", "processed_count", "unmatched_count", "warnings")})

    async def callback(self, request):
        payload = str(request.get("payload") or "")
        if match := re.fullmatch(rf"results:({_TASK_CODE}):([1-9][0-9]{{0,4}})", payload):
            return await self._results(request, match[1], int(match[2]), edit=True)
        if match := re.fullmatch(rf"resume:({_TASK_CODE})", payload):
            return self._start(request, "scan", f"resume {match[1]}")
        if payload.startswith("config:"):
            return _response("旧字幕配置入口已失效，请打开 /config。", session="close")
        if payload.startswith("menu:"):
            return self._menu_callback(request, payload)
        parts = payload.split(":")
        if len(parts) not in {3, 4} or parts[0] not in {"choose", "language", "skip"}:
            raise FeatureError("invalid_callback", "unknown caption action")
        operation = next((op for op in self.operations.values() if op["operation_id"][:12] == parts[1] and (op["chat_id"], op["user_id"]) == _owner(request)), None)
        session = (operation or {}).get("session") or {}
        if not operation or operation["state"] != "awaiting_input":
            return _response("此选择已失效，请使用当前字幕面板。")
        revision = session.get("choice_revision") if parts[0] != "skip" else None
        if parts[3:] != ([revision] if revision else []):
            return _response("此选择已失效，请使用当前字幕面板。")
        if session.get("expires", 0) < time.time():
            return self._expired(operation)
        if parts[0] == "skip":
            if (not operation.get("scan_confirmed") or session.get("kind") not in {"metadata", "language"}
                    or parts[2] != str(operation["revision"])):
                return _response("此选择已失效，请使用当前字幕面板。")
            operation["inventory"]["skip_current"] = True
            resolved = None
        elif parts[0] == "language" and session.get("kind") == "language":
            if parts[2] not in {"en", "zh", "und-other"}:
                raise FeatureError("invalid_selection", "invalid original language")
            resolved = deepcopy(session["resolved"])
            resolved.setdefault("subtitle_context", {})["original_language"] = parts[2]
        elif parts[0] == "choose" and session.get("kind") == "metadata":
            try:
                index = int(parts[2])
                if index < 0:
                    raise ValueError
                candidate = session["candidates"][index]
            except (ValueError, IndexError):
                raise FeatureError("invalid_selection", "invalid metadata candidate") from None
            # Return immediately; external metadata calls belong to background work.
            operation["session"] = {}
            self._change(operation, state="running", stage="metadata", control="cancel", status_text="正在确认作品。", details={})
            self._spawn(operation, self._confirm_choice(operation, session["resolved"]["resolution_id"], candidate["ref"]))
            return self._operation_response(operation)
        else:
            raise FeatureError("invalid_selection", "caption action does not match current step")
        operation["session"] = {}
        text = "已跳过本部，继续处理。" if parts[0] == "skip" else "正在查找字幕。"
        self._change(operation, state="running", stage="caption", control="cancel", status_text=text, details={})
        self._spawn(operation, self._run(operation, operation["kind"], operation["input"], resolved=resolved))
        return self._operation_response(operation)

    def _menu_callback(self, request, payload):
        parts = payload.split(":")
        operation = self._active_operation(request)
        if len(parts) != 3 or not operation or parts[1] != operation["operation_id"][:12]:
            return _response("此选择已失效，请重新发送 /caption。")
        session = operation.get("session") or {}
        if operation["state"] != "awaiting_input":
            return self._operation_response(operation)
        if session.get("expires", 0) < time.time():
            return self._expired(operation)
        action, kind = parts[2], session.get("kind")
        if action.startswith("page-") and kind == "menu":
            try:
                page = int(action[5:])
            except ValueError:
                raise FeatureError("invalid_selection", "invalid caption directory page") from None
            text, details = self._menu_view(operation, page)
            self._change(operation, status_text=text, details=details)
        elif action in {"query", "path"} and kind == "menu":
            operation["session"] = {"kind": action + "_input", "expires": time.time() + SESSION_TTL}
            text = ("请输入片名和年份，剧集可加 S01E02。\n例如：星际穿越 2014\n无视频时保存到：" + str(self.config.get("output_path", "/字幕"))
                    if action == "query" else "请输入 115 中要扫描的目录，例如：真人电影 或 /真人电影。")
            self._change(operation, stage=action + "_input", status_text=text,
                details={"keyboard": [[{"text": "返回目录", "callback_data": f"caption:menu:{parts[1]}:back"}]]})
        elif action == "back" and kind in {"query_input", "path_input", "scan_confirmation"}:
            operation.pop("inventory", None)
            operation.update(kind="menu", input="", source_url="", session={})
            if "menu_roots" in operation:
                text, details = self._menu_view(operation)
                self._change(operation, stage="inventory_root_selection", status_text=text, details=details)
            else:
                self._change(operation, state="running", stage="inventory", control="cancel", status_text="正在读取媒体目录。", details={})
                self._spawn(operation, self._run(operation, "menu", ""))
        elif action.startswith("root-") and kind == "menu":
            try:
                index = int(action[5:])
                if index < 0:
                    raise ValueError
                root = operation["menu_roots"][index]["path"]
            except (ValueError, KeyError, IndexError):
                raise FeatureError("invalid_selection", "invalid caption directory") from None
            self._continue_operation(operation, "scan", root)
        elif action == "confirm" and kind == "scan_confirmation" and (operation.get("inventory") or {}).get("groups"):
            operation["inventory"]["confirmed"] = True
            operation["scan_confirmed"] = True
            self._continue_operation(operation, "scan", operation["input"])
        else:
            raise FeatureError("invalid_selection", "caption action does not match current step")
        return self._operation_response(operation)

    def _continue_operation(self, operation, kind, value, *, source_url=""):
        operation.update(kind=kind, input=value, source_url=source_url, session={})
        self._change(operation, state="running", stage="metadata" if kind == "query" else "inventory",
                     control="cancel", status_text="正在确认作品。" if kind == "query" else "正在处理媒体目录。", details={})
        self._spawn(operation, self._run(operation, kind, value))

    def _expired(self, operation):
        operation["cancel_event"].set()
        resume = self._save_unfinished(operation)
        operation["session"] = {}
        self._change(operation, state="cancelled", stage="expired", control="", details={},
                     status_text="此选择已过期，已写入的字幕保留。" + (resume or "请重新发送 /caption。"))
        return self._operation_response(operation)

    async def _confirm_choice(self, operation, resolution_id, candidate_ref):
        try:
            resolved = await self._resolve("", confirmation={"resolution_id": resolution_id, "candidate_ref": candidate_ref})
            await self._run(operation, operation["kind"], operation["input"], resolved=resolved)
        except asyncio.CancelledError:
            await self._cancelled(operation)
        except Exception as exc:
            text = "作品确认失败。" + (self._save_unfinished(operation) or "请重新发起。")
            await self._report(operation, state="failed", stage="failed", control="", status_text=text,
                               details={"reason": getattr(exc, "code", type(exc).__name__)})

    async def message(self, request):
        operation = self._active_operation(request)
        if operation:
            session = operation.get("session") or {}
            if operation["state"] != "awaiting_input":
                return self._operation_response(operation)
            if session.get("expires", 0) < time.time():
                return self._expired(operation)
            value = str(request.get("text") or "").strip()
            kind = session.get("kind")
            if kind == "metadata" and value.isascii() and value.isdigit() and 1 <= int(value) <= len(session["candidates"]):
                button = operation["details"]["keyboard"][int(value) - 1][0]
                return await self.callback({**request, "payload": button["callback_data"].removeprefix("caption:")})
            if kind in {"query_input", "path_input"}:
                try:
                    if kind == "query_input":
                        query, source_url = self._query_input(value)
                        self._continue_operation(operation, "query", query, source_url=source_url)
                    else:
                        path = _path(value if value.startswith("/") else "/" + value) if value else _path("")
                        self._continue_operation(operation, "scan", path)
                except ValueError as exc:
                    self._change(operation, status_text=str(exc))
                return self._operation_response(operation)
            # Keep the same selection panel and its owned controls for invalid input.
            return self._operation_response(operation)
        return _response("请发送 /caption 片名，或 /caption_config 配置字幕。", session="close")

    async def operation_control(self, request):
        operation = self.operations.get(str(request.get("operation_id") or ""))
        if not operation:
            raise FeatureError("operation_not_found", "caption task not found")
        if any(key in request for key in ("chat_id", "user_id")) and _owner(request) != (operation["chat_id"], operation["user_id"]):
            raise FeatureError("ownership_rejected", "caption operation belongs to another user")
        if operation["state"] in TERMINAL:
            return self._operation_response(operation)
        action = str(request.get("action") or "")
        if action not in {"exit", "cancel"}:
            raise FeatureError("invalid_control", "caption control is invalid")
        if action != operation.get("control"):
            raise FeatureError("stale_control", "caption control has changed")
        try:
            operation["revision"] = max(operation["revision"], int(request.get("revision") or 0))
        except (TypeError, ValueError):
            pass
        operation["cancel_event"].set()
        operation["session"] = {}
        task = operation.get("task")
        if task and not task.done():
            task.cancel()
        text = "已退出字幕任务；已写入的字幕保留。" if action == "exit" else "字幕任务已取消；已写入的字幕保留。"
        text += self._save_unfinished(operation)
        self._change(operation, state="cancelled", stage="cancelled", control="", status_text=text, details={})
        return self._operation_response(operation)

    def _save_unfinished(self, operation):
        inventory = operation.pop("inventory", None)
        if inventory and inventory.get("confirmed"):
            rows = inventory["results"]
            recorded = len(rows)
            start = inventory.get("saved", 0)
            # Deferred works may precede finished videos in the original inventory.
            done = {row["video_path"] for row in rows}
            pending = (item for group in inventory["groups"] for item in group)
            rows.extend({"status": "pending", "video_path": item["path"], "reason": "中断时尚未完成"}
                        for item in pending if item["path"] not in done)
            self.store.save_rows(operation["operation_id"], "result", start, rows[start:])
            return (f"\n已记录 {recorded} 个视频，尚未处理 {len(rows)-recorded} 个。"
                    f"\n查看逐项结果 /caption results {operation['operation_id'][:12]}"
                    f"\n继续处理 /caption resume {operation['operation_id'][:12]}")
        return ""

    async def operation_snapshot(self, request):
        operation_id = str(request.get("operation_id") or "")
        operation = self.operations.get(operation_id) or self.store.get(operation_id)
        if not operation:
            raise FeatureError("operation_not_found", "caption task not found")
        return {"operation": self._view(operation)}

    async def _confirm_ownership(self, operation):
        for attempt in range(20):
            self._check_cancel(operation)
            try:
                response = await self.host.report_operation(self._view(operation))
            except FeatureError as exc:
                if exc.code not in {"operation_not_found", "operation_owner_mismatch", "ownership_rejected"}:
                    raise
                response = {}
            if response.get("accepted") is True:
                return
            await asyncio.sleep(0.1)
        raise FeatureError("ownership_rejected", "Host did not accept caption operation")

    def _change(self, operation, **changes):
        operation.update(changes)
        operation["revision"] += 1
        self.store.save(operation)

    async def _report(self, operation, **changes):
        if operation["state"] in TERMINAL:
            return
        if changes.get("state") != "cancelled":
            self._check_cancel(operation)
        self._change(operation, **changes)
        response = await self.host.report_operation(self._view(operation))
        if response.get("accepted") is not True:
            raise FeatureError("ownership_rejected", "Host rejected caption operation update")

    async def _cancelled(self, operation):
        if operation["state"] != "cancelled":
            text = "字幕任务已取消，已写入的字幕保留。" + self._save_unfinished(operation)
            await self._report(operation, state="cancelled", stage="cancelled", control="", status_text=text, details={})

    @staticmethod
    def _check_cancel(operation):
        if operation and operation["cancel_event"].is_set():
            raise asyncio.CancelledError

    @staticmethod
    def _view(operation):
        fields = ("operation_id", "chat_id", "user_id", "state", "stage", "status_text", "control", "revision", "details")
        return {**{k: deepcopy(operation.get(k)) for k in fields}, "segment": {"role": "caption", "presentation_kind": "text"}}
