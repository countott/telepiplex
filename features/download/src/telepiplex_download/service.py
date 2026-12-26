from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
from pathlib import PurePosixPath
import threading
import uuid

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.operation_cache import OperationCache
from telepiplex_plugin_sdk.operation_receipts import segment_sealed
from telepiplex_plugin_sdk.release_links import submission_info_hash
from telepiplex_plugin_sdk.media_metadata_v2 import (
    validate_media_metadata_v2,
)

from .versions import apply_choices, tree_identity, version_groups
from .video_replacement import replace_reviewed_video, validate_review
from .client import Open115Error
from .bundled import annotate_tree, inspect_for_cleanup
from .cleanup import (
    DownloadCleanupError,
    configured_minimum_video_size_bytes,
    plan_download_cleanup,
)
from .context import logger
from .failure import classify_download_failure
from .transport_capacity import check_completion_capacity
from .snapshot_store import scan_snapshot, store_for
from .subtitle_read import SubtitleReader
from telepiplex_plugin_sdk.storage_snapshot import build_snapshot, encoded, SnapshotError, TRANSPORT


SESSION_TTL_SECONDS = 30 * 60
_DESTINATION_PROMPT = "选择 115 目录后立即提交下载。"
_ACCESS_PROMPT = "1/2 · 单独发送 Access Token"
_REFRESH_PROMPT = "2/2 · 单独发送 Refresh Token 即可保存"
OPERATION_TERMINAL_STATES = {
    "completed", "cancelled", "failed", "rolled_back",
    "partially_rolled_back", "interrupted",
}
_STORAGE_METHODS = {
    "get_file_info",
    "get_file_info_batch",
    "get_file_info_by_id",
    "get_file_list",
    "create_directory",
    "create_dir_recursive",
    "rename",
    "copy_file",
    "delete_single_file",
    "move_file",
    "move_file_detailed",
    "move_files_by_id",
    "supports_video_replacement", "replace_reviewed_video",
    "is_directory",
    "get_files_from_dir",
    "get_file_tree",
    "get_tree_snapshot_page", "acknowledge_tree_snapshot",
    "upload_subtitle_chunk", "upload_verified_subtitle_chunk",
    "read_subtitle_chunk", "remove_reviewed_subtitle",
    "wait_subtitle_uploads",
}


def _unorganized_text(payload):
    return "\n".join(filter(None, ("已下载，未自动整理", payload.get("final_path"))))


def _link_fingerprint(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def _single_secret(value: str) -> str:
    value = str(value or "").strip().strip("`").strip('"').strip("'")
    if (
        not value
        or "\n" in value
        or "\r" in value
        or value.lower().startswith("your_")
    ):
        raise ValueError("invalid secret")
    return value


def _ambiguous_host_report_error(exc: Exception) -> bool:
    return not isinstance(exc, FeatureError) or exc.code in {
        "host_unavailable", "deadline_exceeded", "invalid_response",
    }


def _ambiguous_milestone_error(exc: Exception) -> bool:
    return _ambiguous_host_report_error(exc) or (
        isinstance(exc, FeatureError) and exc.code == "internal_error"
    )


def _offline_task_status(task: dict) -> tuple[int | str, str]:
    raw_status = task.get("status")
    try:
        status = int(raw_status)
    except (TypeError, ValueError):
        status = str(raw_status or "unknown")
    labels = {
        -1: "失败，等待 115 重试",
        0: "等待下载",
        1: "下载中",
        2: "已完成",
        4: "正在搜索资源",
    }
    return status, labels.get(status, f"未知状态 {status}")


class TokenPersistenceCancelled(RuntimeError):
    def __init__(self, rollback_verified: bool):
        super().__init__("token persistence cancelled")
        self.rollback_verified = rollback_verified


class TokenPersistenceFailed(RuntimeError):
    def __init__(self, rollback_verified: bool):
        super().__init__("token persistence failed")
        self.rollback_verified = rollback_verified


class DownloadFeature:
    def __init__(self, *, config: dict, host, client, jobs=None, config_store=None):
        self.config = config
        self.host = host
        self.client = client
        self.runtime = None
        self.sessions = {}
        self.session_expiry_handles = {}
        self.active_job_ids = set()
        self.operations = OperationCache()
        self.jobs = jobs
        self.config_store = config_store
        self._delivery_timers = {}
        self._delivery_active = set()
        self._subtitle_upload_tasks = set()
        self._subtitle_reader = SubtitleReader(client)

    def bind_runtime(self, runtime):
        self.runtime = runtime
        if self.jobs:
            for job in self.jobs.resumable():
                self._restore_downloaded_operation(job)
                task = runtime.spawn(self._publish_downloaded(job), task_id=job["job_id"])
                operation = self.operations.get(job["result"].get("operation_id"))
                if operation and operation.get("job_id") == job["job_id"]:
                    operation["task"] = task

    async def download_capability(self, request: dict) -> dict:
        if request.get("method") != "submit":
            raise FeatureError("method_not_allowed", "download provider method is not allowed")
        return await self._start_download(
            request.get("payload") or {}, request.get("context") or {}
        )

    async def storage_capability(self, request: dict) -> dict:
        method = str(request.get("method") or "")
        if method not in _STORAGE_METHODS:
            raise FeatureError("method_not_allowed", f"storage method is not allowed: {method}")
        payload = request.get("payload") or {}
        if method == "remove_reviewed_subtitle":
            if (request.get("context") or {}).get("caller_plugin_id") != "caption":
                raise FeatureError("method_not_allowed", "only Caption may submit reviewed subtitle identities")
            from .subtitle_read import _identity
            path, identity, sha1, size = _identity(payload)
            try:
                removed = await asyncio.to_thread(self.client.remove_reviewed_subtitle, path, identity, sha1, size)
            except Open115Error as exc:
                raise FeatureError(exc.code or "storage_provider_error", str(exc)) from exc
            return {"value": removed}
        if method == "read_subtitle_chunk":
            if (request.get("context") or {}).get("caller_plugin_id") != "caption":
                raise FeatureError("method_not_allowed", "only Caption may read bundled subtitles")
            return {"value": await self._subtitle_reader.read(payload)}
        if method == "wait_subtitle_uploads":
            # A timed-out caption RPC may still have an OSS write in a worker.
            # Drain all accepted transfers before Rename takes a new snapshot.
            try:
                async with asyncio.timeout(150):
                    # A task can be done one event-loop tick before its discard
                    # callback. Gathering it again may never yield on Python 3.12.
                    while pending := [t for t in self._subtitle_upload_tasks if not t.done()]:
                        await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
                return {"value": {"settled": True}}
            except TimeoutError:
                raise FeatureError("subtitle_upload_busy", "subtitle cloud write has not settled; media organization must wait") from None
        if method in {"upload_subtitle_chunk", "upload_verified_subtitle_chunk"}:
            if method == "upload_verified_subtitle_chunk" and (not isinstance(payload, dict) or not payload.get("video")):
                raise FeatureError("invalid_request", "missing video identity")
            from .subtitle_upload import receive_chunk
            if not isinstance(payload, dict):
                raise FeatureError("invalid_request", "invalid subtitle upload payload")
            task = asyncio.create_task(asyncio.to_thread(receive_chunk, self.jobs, self.client, payload))
            self._subtitle_upload_tasks.add(task)
            task.add_done_callback(self._subtitle_upload_tasks.discard)
            try:
                value = await asyncio.shield(task)
            except asyncio.CancelledError:
                # Cancellation stops new chunks, not an already accepted upload.
                # Keep that mutation visible to the barrier until it settles.
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass
                raise
            return {"value": value}
        args = payload.get("args") or []
        kwargs = payload.get("kwargs") or {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise FeatureError("invalid_request", "storage args/kwargs are invalid")
        if method in {"supports_video_replacement", "replace_reviewed_video"}:
            if (request.get("context") or {}).get("caller_plugin_id") != "rename":
                raise FeatureError("method_not_allowed", "only Rename may replace a reviewed video")
            if method == "supports_video_replacement":
                return {"value": True}
            if len(args) != 3 or kwargs:
                raise FeatureError("invalid_request", "invalid replacement arguments")
            return {"value": await asyncio.to_thread(replace_reviewed_video, self.client, *args)}
        if method in {"get_tree_snapshot_page", "acknowledge_tree_snapshot"}:
            try:
                store = store_for(self.jobs)
                if kwargs or not args or len(args) > (2 if method == "get_tree_snapshot_page" else 1):
                    raise SnapshotError("invalid snapshot arguments")
                target = store.page if method == "get_tree_snapshot_page" else store.acknowledge
                return {"value": await asyncio.to_thread(target, *args)}
            except SnapshotError as exc:
                raise FeatureError("download_tree_incomplete", str(exc)) from exc
        if (method == "rename" and (request.get("context") or {}).get("caller_plugin_id") == "rename"
                and not kwargs.get("expected_file_id")):
            raise FeatureError("upgrade_required", "请升级 Rename，改名前需要核对预期文件 ID。")
        if method == "get_file_info_batch":
            paths = args[0] if len(args) == 1 else None
            if not isinstance(paths, list) or not all(
                isinstance(path, str) and path.strip()
                for path in paths
            ):
                raise FeatureError(
                    "invalid_request",
                    "storage file info batch paths are invalid",
                )
            if len(paths) > 32:
                raise FeatureError(
                    "invalid_request",
                    "storage file info batch exceeds 32 paths",
                )
        if method == "move_files_by_id":
            file_ids = args[0] if len(args) == 2 else None
            target_dir_id = args[1] if len(args) == 2 else None
            if not isinstance(file_ids, list) or not all(
                isinstance(file_id, str) and file_id.strip()
                for file_id in file_ids
            ) or not isinstance(target_dir_id, str) or not target_dir_id.strip():
                raise FeatureError(
                    "invalid_request",
                    "storage native move arguments are invalid",
                )
            unique_ids = {
                file_id.strip() for file_id in file_ids if file_id.strip()
            }
            if not 1 <= len(unique_ids) <= 100:
                raise FeatureError(
                    "invalid_request",
                    "storage native move batch exceeds 100 unique file IDs",
                )
        try:
            value = await asyncio.to_thread(getattr(self.client, method), *args, **kwargs)
        except Open115Error as exc:
            raise FeatureError(exc.code or "storage_provider_error", str(exc)) from exc
        return {"value": value}

    async def command(self, request: dict) -> dict:
        command = str(request.get("command") or "")
        if command in {"magnet", "m"}:
            link = " ".join(str(item) for item in request.get("args") or []).strip()
            if link == "retry" or link.startswith("retry "):
                return self._manual_delivery(request, link[5:].strip())
            if not submission_info_hash(link):
                return self._message("发送 /m 加完整磁力链接（magnet:?xt=urn:btih:…）。")
            directories = self.config.get("save_directories") or []
            if not directories:
                return self._message("未设下载目录。请打开 /config → 115 目录与用途 → 手动下载菜单。")
            key = self._session_key(request)
            self._clear_auth_session(key)
            operation = self._new_operation(
                request,
                stage="destination_selection",
                status_text=_DESTINATION_PROMPT,
                control="exit",
            )
            self.sessions[key] = {
                "link": link,
                "stage": "path",
                "operation_id": operation["operation_id"],
            }
            keyboard = [[{
                "text": f"📁 {item['name']}",
                "callback_data": f"download:path:{index}",
            }] for index, item in enumerate(directories)]
            keyboard.append(self._exit_row())
            return {
                "actions": [{
                    "kind": "send_message",
                    "text": _DESTINATION_PROMPT,
                    "data": {"keyboard": keyboard},
                }],
                "session": {"state": "open"},
                "operation": operation,
            }
        if command == "q":
            key = self._session_key(request)
            operation = self._close_interaction(key, "已退出。")
            result = {
                "actions": [{
                    "kind": "send_message",
                    "text": "已退出。",
                }],
                "session": {"state": "close"},
            }
            if operation is not None:
                result["operation"] = operation
            return result
        if command == "config":
            return self._message_with_session("请打开 /config，选择“115 下载设置”。", "close")
        if command == "auth":
            return self._start_auth_session(request)
        raise FeatureError("not_found", f"unknown download command: {command}")

    async def _choose_versions(self, operation, groups):
        decisions, rejected = [], set()
        loop = asyncio.get_running_loop()
        for number, (label, nodes) in enumerate(groups, 1):
            deadline = loop.time() + SESSION_TTL_SECONDS
            page = 0
            while True:
                self._raise_if_cancelled(operation)
                token = uuid.uuid4().hex[:12]
                prompt = "保留哪个版本？" if len(groups) == 1 else f"保留哪个版本？（{number}/{len(groups)}）"
                lines = [prompt, label[:120]]
                keyboard, options = [], {}
                for index in range(page, min(page + 5, len(nodes))):
                    node = nodes[index]
                    name = str(node.get("relative_path") or node["path"]).replace("\n", " ")
                    if len(name) > 380:
                        name = name[:120] + "…" + name[-250:]
                    lines.append(f"{index+1}. {name}  ·  {node['size']/1048576:,.1f} MiB")
                    options[str(index)] = index
                    keyboard.append([{"text": f"保留 {index+1}", "callback_data": f"download:keep:{token}:{index}"}])
                nav = []
                for offset, text in ((-5, "上一页"), (5, "下一页")):
                    if 0 <= page + offset < len(nodes):
                        key = f"p{page+offset}"
                        options[key] = page + offset
                        nav.append({"text": text, "callback_data": f"download:keep:{token}:{key}"})
                if nav:
                    keyboard.append(nav)
                lines.append(f"全部选完后删除本组其余 {len(nodes)-1} 个视频。\n此前取消或超时，全部保留。")
                future = loop.create_future()
                operation["version_prompt"] = (token, future, options)
                try:
                    await self._report_operation(operation["operation_id"], state="awaiting_input",
                        stage="version_choice", status_text="\n".join(lines), control="cancel",
                        details={"keyboard": keyboard})
                    self._raise_if_cancelled(operation)
                    try:
                        key = await asyncio.wait_for(future, max(0, deadline-loop.time()))
                    except TimeoutError:
                        operation["cancel_event"].set()
                        operation["cancel_cleanup_done"].set()
                        key = None
                    self._raise_if_cancelled(operation)
                finally:
                    operation.pop("version_prompt", None)
                if key.startswith("p"):
                    page = options[key]
                    continue
                keep = nodes[options[key]]
                rejected.update(n["path"] for n in nodes if n is not keep)
                decisions.append({"kept_id": keep["file_id"], "candidates": tree_identity(nodes)})
                break
        return decisions, rejected

    async def callback(self, request: dict) -> dict:
        payload = str(request.get("payload") or "")
        key = self._session_key(request)
        if payload.startswith("keep:"):
            _, token, action = payload.split(":", 2) if payload.count(":") == 2 else ("", "", "")
            for op in self.operations.values():
                prompt = op.get("version_prompt")
                if prompt and self._session_key(op) == key and token == prompt[0] and action in prompt[2]:
                    if not prompt[1].done() and op["state"] == "awaiting_input":
                        prompt[1].set_result(action)
                        return {"actions": []}
            return self._message("选择已失效，请用最新按钮。")
        if payload == "exit":
            operation = self._close_interaction(key, "已退出。")
            result = self._message_with_session("已退出。", "close")
            if operation is not None:
                result["operation"] = operation
            return result
        if payload.startswith("config:"):
            return self._message_with_session("旧配置入口已失效，请打开 /config。", "close")
        if payload == "auth:direct":
            session = self.sessions.get(key)
            if not session or session.get("stage") != "choose_mode":
                return self._message_with_session("操作已过期。请重新发送命令。", "close")
            operation_id = session["operation_id"]
            self.sessions[key] = {
                "stage": "access_token",
                "operation_id": operation_id,
            }
            operation = self._advance_operation(
                operation_id,
                state="awaiting_input",
                stage="access_token",
                status_text=_ACCESS_PROMPT,
                control="exit",
            )
            return self._interaction_message(
                key, _ACCESS_PROMPT, kind="edit_message", operation=operation
            )
        if payload == "auth:scan":
            session = self.sessions.get(key)
            if not session or session.get("stage") != "choose_mode":
                return self._message_with_session("操作已过期。请重新发送命令。", "close")
            return await self._start_scan_auth(request)
        session = self.sessions.get(key)
        if (
            not session
            or session.get("stage") != "path"
            or not payload.startswith("path:")
        ):
            return {"actions": [{"kind": "send_message", "text": "操作已过期。请重新发送命令。"}], "session": {"state": "close"}}
        try:
            directories = self.config.get("save_directories") or []
            raw_index = payload.removeprefix("path:")
            if not raw_index.isascii() or not raw_index.isdigit():
                raise ValueError("invalid download directory index")
            directory = directories[int(raw_index)]
        except (IndexError, TypeError, ValueError):
            operation = self._close_interaction(key, "保存目录不可用。请在 /config 检查“115 目录与用途”后重试。")
            result = self._message_with_session("保存目录不可用。请在 /config 检查“115 目录与用途”后重试。", "close")
            if operation is not None:
                result["operation"] = operation
            return result
        self.sessions.pop(key, None)
        operation_id = session.get("operation_id")
        operation = self.operations.get(operation_id)
        result = await self._start_download({
            "link": session["link"],
            "selected_path": directory["path"],
            "user_id": request.get("user_id"),
            "chat_id": request.get("chat_id"),
            "operation_id": operation_id,
            "operation_revision": (
                int(operation.get("revision") or 0) if operation else 0
            ),
        }, {
            "idempotency_key": (
                f"telegram:{request.get('update_id') or uuid.uuid4().hex}"
            ),
        })
        return {
            "actions": [{
                "kind": "edit_message",
                "text": "已提交下载",
            }],
            "session": {"state": "close"},
            "operation": result["operation"],
        }

    async def message(self, request: dict) -> dict:
        key = self._session_key(request)
        session = self.sessions.get(key)
        if not session:
            return self._message_with_session("操作已过期。请重新发送命令。", "close")

        stage = session.get("stage")
        if stage == "access_token":
            try:
                access_token = _single_secret(request.get("text"))
            except ValueError:
                operation = self._advance_operation(
                    session["operation_id"],
                    state="awaiting_input",
                    stage="access_token",
                    status_text="Access Token 请发完整一行。",
                    control="exit",
                )
                return self._interaction_message(
                    key,
                    "Access Token 请发完整一行。",
                    operation=operation,
                )
            self.sessions[key] = {
                "stage": "refresh_token",
                "access_token": access_token,
                "operation_id": session["operation_id"],
            }
            self._schedule_sensitive_expiry(key)
            operation = self._advance_operation(
                session["operation_id"],
                state="awaiting_input",
                stage="refresh_token",
                status_text=_REFRESH_PROMPT,
                control="exit",
            )
            return self._interaction_message(
                key,
                _REFRESH_PROMPT,
                operation=operation,
            )

        if stage == "refresh_token":
            try:
                refresh_token = _single_secret(request.get("text"))
            except ValueError:
                operation = self._advance_operation(
                    session["operation_id"],
                    state="awaiting_input",
                    stage="refresh_token",
                    status_text="Refresh Token 请发完整一行。",
                    control="exit",
                )
                return self._interaction_message(
                    key,
                    "Refresh Token 请发完整一行。",
                    operation=operation,
                )
            access_token = session["access_token"]
            operation_state = self.operations[session["operation_id"]]
            operation_state.update({
                "kind": "direct_auth",
                "cancel_event": threading.Event(),
                "token_decision_lock": asyncio.Lock(),
            })
            await self._report_operation(
                session["operation_id"],
                state="running",
                stage="token_persistence",
                status_text="正在更新 115 授权。",
                control="rollback",
            )
            try:
                updated = await self._persist_tokens(
                    session["operation_id"], access_token, refresh_token,
                    auth_mode="direct",
                )
                operation = await self._commit_token_persistence(
                    session["operation_id"],
                    status_text="115 授权已更新。",
                )
            except TokenPersistenceCancelled as exc:
                self._clear_auth_session(key)
                operation = await self._report_operation(
                    session["operation_id"],
                    state=(
                        "rolled_back" if exc.rollback_verified
                        else "partially_rolled_back"
                    ),
                    stage="token_persistence",
                    status_text=(
                        "已取消授权更新，原配置已恢复。"
                        if exc.rollback_verified else
                        "已停止保存。请在 /config 核对 115 授权。"
                    ),
                    control="",
                )
                result = self._message_with_session(
                    operation["status_text"], "close"
                )
                result["operation"] = operation
                return result
            except TokenPersistenceFailed as exc:
                logger.error("download_direct_auth_write_failed")
                if not exc.rollback_verified:
                    self._clear_auth_session(key)
                    operation = await self._report_operation(
                        session["operation_id"],
                        state="partially_rolled_back",
                        stage="token_persistence",
                        status_text=(
                            "保存失败，原授权恢复情况请在 /config 核对。"
                        ),
                        control="",
                    )
                    result = self._message_with_session(
                        operation["status_text"], "close"
                    )
                    result["operation"] = operation
                    return result
                operation = await self._report_operation(
                    session["operation_id"],
                    state="awaiting_input",
                    stage="refresh_token",
                    status_text="授权未保存，原配置已恢复。请重发 Refresh Token。",
                    control="exit",
                )
                return self._interaction_message(
                    key,
                    "授权未保存，原配置已恢复。"
                    "请重发 Refresh Token。",
                    operation=operation,
                )
            except Exception:
                logger.error("download_direct_auth_write_failed")
                operation = await self._report_operation(
                    session["operation_id"],
                    state="awaiting_input",
                    stage="refresh_token",
                    status_text="授权未保存。请重发 Refresh Token。",
                    control="exit",
                )
                return self._interaction_message(
                    key,
                    "授权未保存。请重发 Refresh Token。",
                    operation=operation,
                )
            self.config.update(updated)
            self._clear_auth_session(key)
            logger.info("download_direct_auth_updated auth_mode=direct")
            result = self._message_with_session(
                "115 授权已更新。", "close"
            )
            result["operation"] = operation
            return result

        return self._message_with_session("操作已过期。请重新发送命令。", "close")

    def _start_auth_session(self, request: dict) -> dict:
        key = self._session_key(request)
        self._clear_auth_session(key)
        operation = self._new_operation(
            request,
            stage="authorization_mode",
            status_text="115 授权 · 扫码需应用 ID",
            control="exit",
        )
        self.sessions[key] = {
            "stage": "choose_mode",
            "operation_id": operation["operation_id"],
        }
        return {
            "actions": [{
                "kind": "send_message",
                "text": "115 授权 · 扫码需应用 ID",
                "data": {"keyboard": [[
                    {
                        "text": "输入 Token",
                        "callback_data": "download:auth:direct",
                    },
                    {
                        "text": "115 扫码授权",
                        "callback_data": "download:auth:scan",
                    },
                ], self._exit_row()]},
            }],
            "session": {"state": "open"},
            "operation": operation,
        }

    def _schedule_sensitive_expiry(self, key):
        handle = self.session_expiry_handles.pop(key, None)
        if handle is not None:
            handle.cancel()
        expected = self.sessions.get(key)
        handle = asyncio.get_running_loop().call_later(
            SESSION_TTL_SECONDS,
            self._expire_sensitive_session,
            key,
            expected,
        )
        self.session_expiry_handles[key] = handle

    def _expire_sensitive_session(self, key, expected):
        if self.sessions.get(key) is expected:
            self.sessions.pop(key, None)
            operation_id = expected.get("operation_id") if expected else None
            if operation_id in self.operations:
                status_text = "授权已超时。请重新发送 /auth。"
                operation = self._advance_operation(
                    operation_id,
                    state="cancelled",
                    stage="session_expired",
                    status_text=status_text,
                    control="",
                )
                try:
                    asyncio.create_task(self.host.report_operation(operation))
                except RuntimeError:
                    pass
        self.session_expiry_handles.pop(key, None)

    def _clear_auth_session(self, key):
        handle = self.session_expiry_handles.pop(key, None)
        if handle is not None:
            handle.cancel()
        self.sessions.pop(key, None)

    async def _start_scan_auth(self, request):
        key = self._session_key(request)
        session = self.sessions.get(key) or {}
        operation_id = session.get("operation_id")
        config = self.config_store.read() if self.config_store else dict(self.config)
        app_id = str(config.get("app_id") or "").strip()
        if not app_id:
            self._clear_auth_session(key)
            operation = self._advance_operation(
                operation_id,
                state="failed",
                stage="authorization_configuration",
                status_text="先到 /config → 115 服务连接填写应用 ID，再用 /auth 扫码。",
                control="",
            )
            result = self._message_with_session(
                "先到 /config → 115 服务连接填写应用 ID，再用 /auth 扫码。",
                "close",
            )
            result["operation"] = operation
            return result
        if self.runtime is None:
            raise FeatureError("not_ready", "download runtime is not ready")
        try:
            authorization = await asyncio.to_thread(
                self.client.create_device_authorization,
                app_id,
            )
            qr_text = self._render_qr(authorization["qrcode"])
        except Exception as exc:
            logger.error(
                "download_scan_auth_start_failed "
                f"error={type(exc).__name__}"
            )
            self._clear_auth_session(key)
            operation = self._advance_operation(
                operation_id,
                state="failed",
                stage="qr_creation",
                status_text="二维码获取失败。核对应用 ID 和网络后重试 /auth。",
                control="",
            )
            result = self._message_with_session(
                "二维码获取失败。核对应用 ID 和网络后重试 /auth。",
                "close",
            )
            result["operation"] = operation
            return result
        logger.info(
            "download_scan_auth_started "
            f"user_id={int(request.get('user_id') or 0)} "
            f"auth_uid={authorization['uid']}"
        )
        task_id = f"download-auth-{authorization['uid']}"
        self._clear_auth_session(key)
        operation_state = self.operations[operation_id]
        operation_state.update({
            "kind": "scan_auth",
            "cancel_event": threading.Event(),
            "token_decision_lock": asyncio.Lock(),
            "task_id": task_id,
        })
        operation = self._advance_operation(
            operation_id,
            state="running",
            stage="qr_wait",
            status_text="请使用 115 App 扫码确认。",
            control="cancel",
        )
        operation_state["task"] = self.runtime.spawn(
            self._complete_scan_auth(
                authorization,
                operation_id,
            ),
            task_id=task_id,
        )
        return {
            "actions": [{
                "kind": "edit_message",
                "text": f"请使用 115 App 扫码确认：\n<pre>{qr_text}</pre>",
                "parse_mode": "HTML",
            }],
            "session": {"state": "close"},
            "operation": operation,
        }

    async def _complete_scan_auth(self, authorization, operation_id):
        operation = self.operations[operation_id]
        user_id = int(operation.get("user_id") or 0)
        cancel_event = operation["cancel_event"]
        try:
            tokens = await asyncio.to_thread(
                self.client.complete_device_authorization,
                authorization,
                timeout=float(self.config.get("auth_poll_timeout") or 300),
                poll_interval=float(self.config.get("auth_poll_interval") or 2),
                cancel_event=cancel_event,
            )
            if cancel_event.is_set():
                raise RuntimeError("authorization cancelled")
            await self._report_operation(
                operation_id,
                state="running",
                stage="token_persistence",
                status_text="正在更新 115 授权。",
                control="rollback",
            )
            await self._persist_tokens(
                operation_id,
                tokens["access_token"],
                tokens["refresh_token"],
                auth_mode="scan",
            )
            completed = await self._commit_token_persistence(
                operation_id,
                status_text="115 授权已更新。",
            )
            logger.info(
                "download_scan_auth_completed "
                f"user_id={user_id} auth_uid={authorization['uid']}"
            )
            message = "115 授权已更新。"
            if completed["chat_id"] and completed["user_id"]:
                await self.host.report_operation(completed)
        except Exception as exc:
            if isinstance(exc, TokenPersistenceCancelled):
                logger.info(
                    "download_scan_auth_token_rollback "
                    f"user_id={user_id} auth_uid={authorization.get('uid') or ''}"
                )
                message = (
                    "已取消，仍使用原授权。"
                    if exc.rollback_verified else
                    "已取消，请在 /config 核对 115 授权。"
                )
                await self._report_operation(
                    operation_id,
                    state=(
                        "rolled_back" if exc.rollback_verified
                        else "partially_rolled_back"
                    ),
                    stage="token_persistence",
                    status_text=message,
                    control="",
                )
            elif isinstance(exc, TokenPersistenceFailed):
                message = (
                    "未能更新授权，仍使用原授权。"
                    if exc.rollback_verified else
                    "未能更新授权，请在 /config 核对。"
                )
                await self._report_operation(
                    operation_id,
                    state=(
                        "failed" if exc.rollback_verified
                        else "partially_rolled_back"
                    ),
                    stage="token_persistence",
                    status_text=message,
                    control="",
                    details={"manual_check_required": not exc.rollback_verified},
                )
            elif cancel_event.is_set():
                logger.info(
                    "download_scan_auth_cancelled "
                    f"user_id={user_id} auth_uid={authorization.get('uid') or ''}"
                )
                message = "已取消 115 扫码授权。"
                await self._report_operation(
                    operation_id,
                    state="cancelled",
                    stage="qr_wait",
                    status_text="已取消 115 扫码授权。",
                    control="",
                )
            else:
                logger.error(
                    "download_scan_auth_failed "
                    f"user_id={user_id} auth_uid={authorization.get('uid') or ''} "
                    f"error={type(exc).__name__}"
                )
                message = "扫码未完成。用 /auth 获取新二维码。"
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage=operation.get("stage") or "qr_wait",
                    status_text="扫码未完成。用 /auth 获取新二维码。",
                    control="",
                )
        del user_id

    @staticmethod
    def _render_qr(value: str) -> str:
        import qrcode

        matrix = qrcode.QRCode(border=1, box_size=1)
        matrix.add_data(str(value))
        matrix.make(fit=True)
        rows = matrix.get_matrix()
        if len(rows) % 2:
            rows.append([False] * len(rows[0]))
        chars = {
            (False, False): " ",
            (True, False): "▀",
            (False, True): "▄",
            (True, True): "█",
        }
        return "\n".join(
            "".join(chars[(top, bottom)] for top, bottom in zip(rows[index], rows[index + 1]))
            for index in range(0, len(rows), 2)
        )

    async def _start_download(self, payload: dict, call_context: dict) -> dict:
        if self.runtime is None:
            raise FeatureError("not_ready", "download runtime is not ready")
        payload = deepcopy(payload) if isinstance(payload, dict) else {}
        if "naming_metadata" in payload:
            raise FeatureError(
                "invalid_media_metadata",
                "new download submissions do not accept naming_metadata",
            )
        if "media_metadata" in payload:
            validated_metadata = validate_media_metadata_v2(
                payload.get("media_metadata")
            )
            if validated_metadata is None:
                raise FeatureError(
                    "invalid_media_metadata",
                    "download requires confirmed media_metadata v2",
                )
            payload["media_metadata"] = validated_metadata
        link = str(payload.get("link") or "").strip()
        selected_path = "/" + str(payload.get("selected_path") or "").strip("/")
        if not submission_info_hash(link) or selected_path == "/":
            raise FeatureError("invalid_download", "valid magnet link and selected_path are required")
        job_id = str(call_context.get("idempotency_key") or "").strip() or hashlib.sha256(
            f"{link}\0{selected_path}".encode("utf-8")
        ).hexdigest()
        requested_operation_id = str(payload.get("operation_id") or "")
        if "library_review" in payload:
            if (call_context.get("caller_plugin_id") != "search" or not payload.get("media_metadata")
                    or not requested_operation_id or not call_context.get("idempotency_key")):
                raise FeatureError("invalid_request", "library review requires a confirmed Search download")
            validate_review(payload["library_review"], selected_path)
        operation_id = requested_operation_id
        if self.jobs:
            persisted = self.jobs.get(job_id)
            if persisted is not None:
                stored = (
                    persisted.get("result")
                    if (persisted.get("result") or {}).get("operation_id")
                    else persisted.get("payload")
                ) or {}
                stored_operation_id = str(stored.get("operation_id") or "")
                if (
                    requested_operation_id
                    and stored_operation_id
                    and requested_operation_id != stored_operation_id
                ):
                    raise FeatureError(
                        "idempotency_conflict",
                        "persisted download download belongs to another operation",
                    )
                operation_id = stored_operation_id or requested_operation_id
            operation_id = operation_id or uuid.uuid4().hex
            if persisted is not None and persisted["state"] in {
                "cancelled", "completed", "failed", "downloaded",
                "running", "interrupted",
            }:
                return self._persisted_download_duplicate(
                    persisted, requested_operation_id
                )
            if self.active_job_ids and job_id not in self.active_job_ids:
                raise FeatureError(
                    "download_busy",
                    "another download task is active",
                )
            if persisted is None:
                durable_payload = payload | {
                    "link": link,
                    "selected_path": selected_path,
                    "operation_id": operation_id,
                }
                persisted = self.jobs.create_or_get(job_id, durable_payload)
        else:
            if self.active_job_ids and job_id not in self.active_job_ids:
                raise FeatureError(
                    "download_busy",
                    "another download task is active",
                )
            operation_id = operation_id or uuid.uuid4().hex
        if job_id in self.active_job_ids:
            operation = next((
                candidate
                for candidate in self.operations.values()
                if candidate.get("job_id") == job_id
            ), None)
            if operation is None:
                raise FeatureError(
                    "operation_unavailable",
                    "active download download has no operation owner",
                )
            if not requested_operation_id:
                operation_id = operation["operation_id"]
            if operation["operation_id"] != operation_id:
                raise FeatureError(
                    "idempotency_conflict",
                    "active download download belongs to another operation",
                )
            logger.info(
                "download_download_duplicate "
                f"job_id={job_id} selected_path={selected_path}"
            )
            return {
                "accepted": True,
                "job_id": job_id,
                "duplicate": True,
                "state": str(operation.get("state") or "running"),
                "operation_id": operation_id,
                "operation": self._operation_view(operation),
            }
        operation = self.operations.get(operation_id)
        if operation is None:
            operation = {
                "operation_id": operation_id,
                "chat_id": int(payload.get("chat_id") or payload.get("user_id") or 0),
                "user_id": int(payload.get("user_id") or 0),
                "state": "running",
                "stage": "accepted",
                "status_text": "115 下载任务已接受。",
                "control": "cancel",
                "revision": max(0, int(payload.get("operation_revision") or 0)),
                "details": {},
            }
            self.operations[operation_id] = operation
        operation.update({
            "kind": "download",
            "job_id": job_id,
            "cancel_event": threading.Event(),
            "info_hash": "",
            "offline_delete_attempted": False,
            "offline_task_record": "unknown",
            "cancel_cleanup_done": asyncio.Event(),
        })
        self.active_job_ids.add(job_id)
        acceptance_details = {
            "effect_receipt": {
                "effect_key": f"download.submit:{job_id}",
                "state": "completed",
                "receipt": {
                    "job_id": job_id,
                    "selected_path": selected_path,
                },
            },
            "telegram_visibility": "silent",
        }
        operation["details"] = deepcopy(acceptance_details)
        report_error = None
        try:
            operation_view = await self._report_operation(
                operation_id,
                state="running",
                stage="preparing_submission",
                status_text="115：正在提交下载",
                control="cancel",
                details=acceptance_details,
            )
        except Exception as exc:
            if not _ambiguous_host_report_error(exc):
                self.active_job_ids.discard(job_id)
                self._advance_operation(
                    operation_id,
                    state="failed",
                    stage="preparing_submission",
                    status_text="未能启动下载。请查看当前任务消息。",
                    control="",
                )
                raise
            report_error = exc
            operation_view = self._operation_view(operation)
            operation["ownership_pending"] = True
            operation["ownership_report"] = dict(operation_view)
        logger.info(
            "download_download_started "
            f"job_id={job_id} "
            f"selected_path={selected_path} "
            f"user_id={int(payload.get('user_id') or 0)} "
            f"link_sha1={_link_fingerprint(link)}"
        )
        try:
            if self.jobs:
                self.jobs.update(job_id, "running")
            operation["task"] = self.runtime.spawn(self._download_job(job_id, payload | {
                "link": link,
                "selected_path": selected_path,
                "operation_id": operation_id,
            }), task_id=job_id)
        except Exception:
            self.active_job_ids.discard(job_id)
            if self.jobs:
                self.jobs.update(
                    job_id, "interrupted", error="executor start failed"
                )
            raise
        result = {
            "accepted": True,
            "job_id": job_id,
            "operation_id": operation_id,
            "operation": operation_view,
        }
        if report_error is not None:
            result["report_pending"] = True
        return result

    def _persisted_download_duplicate(self, job: dict, requested_operation_id: str):
        result = job.get("result") or {}
        stored = result if result.get("operation_id") else (job.get("payload") or {})
        stored_operation_id = str(stored.get("operation_id") or "")
        if (
            stored_operation_id
            and requested_operation_id
            and stored_operation_id != requested_operation_id
        ):
            raise FeatureError(
                "idempotency_conflict",
                "persisted download download belongs to another operation",
            )
        operation_id = stored_operation_id or requested_operation_id
        operation = self.operations.get(operation_id)
        logger.info(
            "download_download_duplicate "
            f"job_id={job['job_id']} state={job['state']}"
        )
        response = {
            "accepted": True,
            "job_id": str(job["job_id"]),
            "duplicate": True,
            "state": str(job["state"]),
            "operation_id": operation_id,
        }
        if operation is not None:
            response["operation"] = self._operation_view(operation)
        return response

    async def _download_job(self, job_id: str, payload: dict):
        link = payload["link"]
        selected_path = payload["selected_path"]
        user_id = int(payload.get("user_id") or 0)
        operation_id = payload["operation_id"]
        operation = self.operations[operation_id]
        cancel_event = operation["cancel_event"]
        info_hash = ""
        try:
            self._raise_if_cancelled(operation)
            await self._confirm_download_ownership(operation)
            self._raise_if_cancelled(operation)
            existing_task = None
            try:
                await asyncio.to_thread(
                    self.client.add_offline_task,
                    link,
                    selected_path,
                )
            except Open115Error as exc:
                if exc.code != "10008" or exc.operation != "add_offline_task":
                    raise
                existing_task = await asyncio.to_thread(
                    self.client.find_offline_task,
                    link,
                    selected_path,
                )
                if existing_task is None:
                    raise exc
                provider_status, provider_status_text = _offline_task_status(
                    existing_task
                )
                progress_value = float(
                    existing_task.get("percentDone") or 0
                )
                info_hash = str(existing_task.get("info_hash") or "")
                if info_hash:
                    operation["info_hash"] = info_hash
                reattached_text = (
                    "115 已有这项下载"
                    f"（{progress_value:.1f}%）"
                )
                await self._report_operation(
                    operation_id,
                    state="running",
                    stage="downloading",
                    status_text=reattached_text,
                    control="cancel",
                    details={
                        "reattached": True,
                        "provider_status": provider_status,
                        "progress": progress_value,
                    },
                )
            else:
                self._raise_if_cancelled(operation)
                hidden_details = dict(operation.get("details") or {})
                hidden_details["telegram_visibility"] = "silent"
                await self._report_operation(
                    operation_id,
                    state="running",
                    stage="submitted",
                    status_text="115：正在提交下载",
                    control="cancel",
                    details=hidden_details,
                )
                self._raise_if_cancelled(operation)
                visible_details = dict(operation.get("details") or {})
                visible_details.pop("telegram_visibility", None)
                await self._report_operation(
                    operation_id,
                    state="running",
                    stage="downloading",
                    status_text="115：下载中",
                    control="cancel",
                    details=visible_details,
                )
            self._raise_if_cancelled(operation)

            def progress(value):
                current_hash = str(value.get("info_hash") or "")
                if current_hash:
                    operation["info_hash"] = current_hash
                details = dict(operation.get("details") or {})
                details["progress"] = float(value.get("progress") or 0)
                if "task_status" in value:
                    details["provider_status"] = value["task_status"]
                operation["details"] = details

            completed = await asyncio.to_thread(
                self.client.wait_for_download,
                link,
                existing_task=existing_task,
                timeout=float(self.config.get("download_timeout") or 1800),
                poll_initial_interval=self.config.get(
                    "poll_initial_interval",
                    self.config.get("poll_interval", 2),
                ),
                poll_max_interval=self.config.get("poll_max_interval", 30),
                poll_backoff_factor=self.config.get(
                    "poll_backoff_factor", 1.7
                ),
                cancel_event=cancel_event,
                progress_callback=progress,
            )
            self._raise_if_cancelled(operation)
            resource_name = str(completed.get("resource_name") or "").strip("/")
            info_hash = str(completed.get("info_hash") or "")
            if info_hash:
                operation["info_hash"] = info_hash
            if not resource_name:
                raise RuntimeError("115 completed task has no resource name")
            final_path = f"{selected_path.rstrip('/')}/{resource_name}"
            if "library_review" in payload:
                root = payload["library_review"].get("root")
                path = PurePosixPath(final_path)
                if (".." in path.parts or "\\" in resource_name or path == PurePosixPath(selected_path)
                        or (root and (path == PurePosixPath(root) or PurePosixPath(root) in path.parents))):
                    raise DownloadCleanupError("下载目录与已有作品目录重叠", reason="library_overlap")
            hidden_details = dict(operation.get("details") or {})
            hidden_details["telegram_visibility"] = "silent"
            await self._report_operation(
                operation_id,
                state="running",
                stage="reading_files",
                status_text="读取文件列表…",
                control="cancel",
                details=hidden_details,
            )
            self._raise_if_cancelled(operation)
            snapshot_enabled = self.config.get("enable_tree_snapshot_references") is True
            root_identity = ""
            if snapshot_enabled:
                file_tree, root_identity = await asyncio.to_thread(scan_snapshot, self.client, final_path)
            else:
                file_tree = await asyncio.to_thread(self.client.get_file_tree, final_path)
            self._raise_if_cancelled(operation)
            minimum_video_size_bytes = configured_minimum_video_size_bytes(
                self.config
            )
            await self._report_operation(
                operation_id,
                state="running",
                stage="cleaning_files",
                status_text="检查并清理文件…",
                control="cancel",
                details=hidden_details,
            )
            cleanup_plan = plan_download_cleanup(
                file_tree,
                minimum_video_size_bytes=minimum_video_size_bytes,
            )
            groups = version_groups(file_tree, cleanup_plan, (payload.get("media_metadata") or {}).get("identity") or {}, resource_name)
            held, discarded = set(), set()
            if groups:
                decisions, discarded = await self._choose_versions(operation, groups)
                self._raise_if_cancelled(operation)
                await self._report_operation(operation_id, state="running", stage="cleaning_files",
                    status_text="核对所选文件…", control="cancel", details={})
                cleanup_plan, held = apply_choices(file_tree, cleanup_plan, discarded)
            deferred = set()
            bindings = await inspect_for_cleanup(
                self.host, file_tree, cleanup_plan, payload,
                lambda: self._raise_if_cancelled(operation), deferred=deferred,
            )
            self._raise_if_cancelled(operation)
            retained = set(bindings) | deferred | held
            if held:
                for node in file_tree:
                    if node["path"] in held:
                        node["subtitle_hold"] = True
            cleanup_plan = cleanup_plan.retain_subtitles(retained)
            file_tree = annotate_tree(file_tree, bindings, deferred)
            event_payload = {
                "job_id": job_id,
                "provider": "download",
                "link": link,
                "selected_path": selected_path,
                "chat_id": int(operation.get("chat_id") or user_id or 0),
                "user_id": user_id,
                "resource_name": resource_name,
                "download_root": final_path,
                "final_path": final_path,
                "file_tree": file_tree,
                "snapshot_complete": True,
                "file_tree_transport": "inline_v1",
                # Planned here for capacity measurement; this payload is only
                # persisted/published after all deletions are confirmed.
                "cleanup_deleted_paths": list(cleanup_plan.rejected_paths),
                "media_metadata": payload.get("media_metadata"),
                "release": payload.get("release"),
                "operation_id": operation_id,
            }
            if isinstance(payload.get("subtitle_context"), dict):
                event_payload["subtitle_context"] = deepcopy(payload["subtitle_context"])
            if "library_review" in payload:
                event_payload["library_review"] = deepcopy(payload["library_review"])
            uses_reference = snapshot_enabled and len(file_tree) > 1000
            snapshot_store = None
            if uses_reference:
                # Validate every pre-cleanup node fits a bounded page before
                # deleting even rejected files, and require durable storage.
                snapshot_store = await asyncio.to_thread(store_for, self.jobs)
                reference, pages = await asyncio.to_thread(
                    build_snapshot, file_tree, job_id=job_id, root_path=final_path, root_id=root_identity
                )
                if cleanup_plan.rejected_paths:
                    pages = None
                event_payload.update(file_tree=[], file_tree_transport=TRANSPORT,
                                     file_tree_snapshot=reference)
            # Measure the complete pre-cleanup tree as a storage response and the
            # full anticipated event before deleting even one cloud object.
            check_completion_capacity(
                event_payload, token=getattr(self.host, "token", ""),
                frame_limit=getattr(self.host, "max_frame_bytes", 1_048_576),
            )
            if groups:
                if snapshot_enabled:
                    latest, root = await asyncio.to_thread(scan_snapshot, self.client, final_path)
                else:
                    latest, root = await asyncio.to_thread(self.client.get_file_tree, final_path), root_identity
                if root != root_identity or tree_identity(latest) != tree_identity(file_tree):
                    raise DownloadCleanupError("确认期间文件已变化，已保留文件，请重新核对。", reason="changed")
                self._raise_if_cancelled(operation)
                if self.jobs:
                    self.jobs.save_choices(job_id, decisions)
            rejected_paths = set(cleanup_plan.rejected_paths)
            proofs = {n["path"]: n for n in file_tree if n["path"] in discarded}
            rejected_ids = {node["path"]: str(node["file_id"]) for node in file_tree if node.get("path") in rejected_paths}
            expected_tree = [node for node in file_tree if node.get("path") not in rejected_paths]
            operation["cleanup_deleted_paths"] = []
            for path in cleanup_plan.rejected_paths:
                self._raise_if_cancelled(operation)
                deleted = await asyncio.to_thread(
                    self.client.delete_single_file,
                    path,
                    expected_file_id=rejected_ids[path],
                    **({"expected_size": proofs[path]["size"], "expected_sha1": proofs[path].get("sha1") or ""}
                       if path in proofs else {}),
                )
                if not deleted:
                    raise DownloadCleanupError(
                        f"115 未确认删除不合格文件：{path}"
                    )
                operation["cleanup_deleted_paths"].append(path)
            self._raise_if_cancelled(operation)
            if snapshot_enabled:
                file_tree, verified_root = await asyncio.to_thread(scan_snapshot, self.client, final_path)
                if verified_root != root_identity:
                    raise SnapshotError("snapshot root changed during cleanup")
            else:
                file_tree = await asyncio.to_thread(self.client.get_file_tree, final_path)
            if tree_identity(file_tree) != tree_identity(expected_tree):
                raise Open115Error(
                    "download tree changed during cleanup verification",
                    code="file_tree_incomplete", operation="get_file_tree",
                )
            verified_plan = plan_download_cleanup(
                file_tree,
                minimum_video_size_bytes=minimum_video_size_bytes,
            ).retain_subtitles(retained)
            file_tree = annotate_tree(file_tree, bindings, deferred)
            for node in file_tree:
                if node["path"] in held:
                    node["subtitle_hold"] = True
            if verified_plan.rejected_paths:
                raise DownloadCleanupError(
                    "115 重新读取后仍存在不合格文件"
                )
            logger.info(
                "download_cleanup_completed "
                f"job_id={job_id} "
                f"minimum_video_size_bytes={minimum_video_size_bytes} "
                f"retained_video_count={len(verified_plan.retained_video_paths)} "
                f"retained_subtitle_count={len(bindings)} "
                f"deleted_file_count={len(cleanup_plan.rejected_paths)}"
            )
            self._raise_if_cancelled(operation)
            if uses_reference:
                # Always perform the post-cleanup read. Only the local page
                # construction can be reused for byte-identical evidence.
                if pages is None or reference["digest"] != await asyncio.to_thread(
                    lambda: hashlib.sha256(encoded(file_tree)).hexdigest()
                ):
                    reference, pages = await asyncio.to_thread(
                        build_snapshot, file_tree, job_id=job_id, root_path=final_path, root_id=root_identity
                    )
                await asyncio.to_thread(snapshot_store.put, reference, pages)
                del pages
                self._raise_if_cancelled(operation)
                event_payload.update(file_tree=[], file_tree_snapshot=reference)
            else:
                event_payload["file_tree"] = file_tree
            check_completion_capacity(
                event_payload, token=getattr(self.host, "token", ""),
                frame_limit=getattr(self.host, "max_frame_bytes", 1_048_576),
            )
            # Persist the exact pre-seal report before sending it. Its revision
            # is not a handoff revision and must never trigger legacy migration.
            event_payload["download_completion_report"] = self._advance_operation(
                operation_id, state="running", stage="downloaded",
                status_text="下载完成",
                control="cancel", details={},
            )
            if self.jobs:
                self.jobs.update(job_id, "downloaded", result=event_payload)
            logger.info(
                "download_download_completed "
                f"job_id={job_id} "
                f"final_path={final_path} "
                f"resource_name={resource_name}"
            )
            await self._publish_downloaded({
                "job_id": job_id,
                "state": "downloaded",
                "result": event_payload,
            })
        except Exception as exc:
            if cancel_event.is_set():
                if operation.get("state") != "cancelled":
                    await self._finish_cancelled(operation_id)
                return
            if operation.get("delivery_pending"):
                return
            stopped_at = str(operation.get("stage") or "download")
            failure_detail = classify_download_failure(exc, stage=stopped_at)
            if self.jobs:
                self.jobs.update(
                    job_id,
                    "failed",
                    error=failure_detail.code,
                    result={"cleanup_deleted_paths": list(operation.get("cleanup_deleted_paths") or [])},
                )
            logger.error(
                "download_download_failed "
                f"job_id={job_id} "
                f"selected_path={selected_path} "
                f"error_code={failure_detail.code} "
                f"stage={failure_detail.stage} "
                f"provider_code={failure_detail.provider_code or '-'} "
                f"operation={failure_detail.provider_operation or '-'} "
                f"detail={failure_detail.detail} "
                f"link_sha1={_link_fingerprint(link)}"
            )
            failure = {
                "job_id": job_id,
                "provider": "download",
                "user_id": user_id,
                "link": link,
                "cleanup_deleted_paths": list(operation.get("cleanup_deleted_paths") or []),
                "error": failure_detail.code,
                "error_code": failure_detail.code,
                "error_message": failure_detail.detail,
                "remedy": failure_detail.remedy,
                "stage": failure_detail.stage,
                "provider_code": failure_detail.provider_code,
                "provider_operation": failure_detail.provider_operation,
            }
            try:
                await self.host.publish_event(
                    "download.failed", failure, idempotency_key=f"{job_id}:failed"
                )
            except Exception:
                pass
            await self._report_operation(
                operation_id,
                state="failed",
                stage=failure_detail.stage,
                status_text=failure_detail.user_text(deleted_count=len(failure["cleanup_deleted_paths"])),
                control="",
                details={**failure_detail.details(), "cleanup_deleted_paths": list(operation.get("cleanup_deleted_paths") or [])},
            )
        finally:
            if info_hash and not cancel_event.is_set():
                operation["info_hash"] = info_hash
                await self._cancel_offline_record_once(operation)
            self.active_job_ids.discard(job_id)

    async def _confirm_download_ownership(self, operation):
        if not operation.get("ownership_pending"):
            return
        report = dict(
            operation.get("ownership_report")
            or self._operation_view(operation)
        )
        retries = max(1, int(
            self.config.get("operation_confirmation_retries") or 3
        ))
        response = None
        for attempt in range(retries):
            self._raise_if_cancelled(operation)
            try:
                response = await self.host.report_operation(report)
                break
            except Exception as exc:
                if not _ambiguous_host_report_error(exc):
                    raise
                if attempt + 1 >= retries:
                    raise
                await asyncio.sleep(float(
                    self.config.get("operation_confirmation_interval") or 0.1
                ))
        if not isinstance(response, dict) or response.get("accepted") is not True:
            raise FeatureError(
                "ownership_rejected",
                "Host did not confirm download download ownership",
            )
        operation["ownership_pending"] = False
        operation.pop("ownership_report", None)

    def _prepare_download_handoff(self, job_id, payload, operation_id):
        existing = payload.get("download_handoff_report")
        if isinstance(existing, dict):
            return deepcopy(existing)
        operation = self.operations.get(operation_id)
        if operation is None:
            raise FeatureError(
                "operation_unavailable",
                "download handoff operation owner is unavailable",
            )
        handoff = self._advance_operation(
            operation_id,
            state="handed_off",
            stage="handoff_rename",
            status_text="下载完成",
            control="cancel",
            next_plugin_id="rename",
            details={
                key: value
                for key, value in dict(operation.get("details") or {}).items()
                if key != "telegram_visibility"
            },
        )
        payload["download_handoff_report"] = deepcopy(handoff)
        payload["download_handoff_accepted"] = False
        payload["operation_revision"] = int(handoff["revision"])
        return handoff

    async def _retry_delivery(self, operation, call, *args, **kwargs):
        """Retry only the same Host operation/revision, seal or event key."""
        for attempt in range(3):
            self._raise_if_cancelled(operation)
            try:
                response = await call(*args, **kwargs)
            except Exception as exc:
                if not _ambiguous_milestone_error(exc) or attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (2 ** attempt))
                continue
            self._raise_if_cancelled(operation)
            return response

    async def _confirm_delivery_report(self, operation, report):
        response = await self._retry_delivery(operation, self.host.report_operation, report)
        if isinstance(response, dict):
            if (
                report["state"] == "handed_off"
                and response.get("accepted") is False
                and response.get("error_code") == "handoff_target_unavailable"
                and response.get("target_plugin_id") == "rename"
            ):
                raise FeatureError(
                    "handoff_target_unavailable",
                    "Target Feature is not active",
                )
            try:
                response_revision = int(response.get("revision") or 0)
            except (TypeError, ValueError):
                response_revision = 0
            if (
                response.get("accepted") is True
                and str(response.get("operation_id") or "")
                == str(report.get("operation_id") or "")
                and str(response.get("state") or "") == report["state"]
                and response_revision == int(report.get("revision") or 0)
            ):
                return response
        raise FeatureError(
            "handoff_response_conflict",
            "Host did not confirm the exact download completion or handoff",
        )

    @staticmethod
    def _delivery_key(job_id):
        return hashlib.sha256(str(job_id).encode()).hexdigest()[:16]

    def _manual_delivery(self, request, key):
        owner = (int(request.get("chat_id") or 0), int(request.get("user_id") or 0))
        pending = [job for job in self.jobs.resumable() if job["error"]
                   and (job["result"].get("chat_id"), job["result"].get("user_id")) == owner
                   and (not key or self._delivery_key(job["job_id"]) == key)] if self.jobs else []
        if not pending:
            return self._message("没有等待重试的自动整理任务。")
        if len(pending) > 1:
            return self._message("请发送目录旁的命令，重新尝试自动整理。" + "".join(
                f"\n{str(job['result'].get('final_path'))[-100:]}  /m retry {self._delivery_key(job['job_id'])}"
                for job in pending[:15]))
        if not self._start_delivery_retry(pending[0]["job_id"]):
            return self._message("任务正在处理或状态已变化。请查看最新任务消息。")
        return self._message("正在重新尝试自动整理，不会重复下载。")

    def _start_delivery_retry(self, job_id):
        timer = self._delivery_timers.pop(job_id, None)
        if timer:
            timer.cancel()
        if job_id in self._delivery_active or not self.jobs or not self.runtime:
            return False
        latest = self.jobs.get(job_id)
        if not latest or latest["state"] != "downloaded":
            return False
        self._restore_downloaded_operation(latest)
        operation = self.operations.get(latest["result"].get("operation_id"))
        if not operation or operation.get("job_id") != job_id or operation["cancel_event"].is_set():
            return False
        task = operation.get("task")
        if task and not task.done():
            return False
        operation["task"] = self.runtime.spawn(self._publish_downloaded(latest), task_id="handoff:" + job_id)
        return True

    async def _publish_downloaded(self, job):
        identity = job["job_id"]
        if identity in self._delivery_active:
            return
        self._delivery_active.add(identity)
        try:
            await self._publish_once(job)
        except Exception as exc:
            op = self.operations.get(job["result"].get("operation_id"))
            delays = (30, 120, 300, 900)
            attempt = (op or {}).get("delivery_retry", 0)
            if (self.jobs and op and attempt < len(delays) and _ambiguous_milestone_error(exc)
                    and op.get("delivery_pending") and not op["cancel_event"].is_set()):
                op["delivery_retry"] = attempt + 1
                self._delivery_timers[identity] = asyncio.get_running_loop().call_later(
                    delays[attempt], self._start_delivery_retry, identity)
            raise
        finally:
            self._delivery_active.discard(identity)

    async def _publish_once(self, job):
        payload = job.get("result") or {}
        operation = self.operations.get(payload.get("operation_id"))
        try:
            if (
                operation is None or operation.get("job_id") != job["job_id"]
                or payload.get("job_id", job["job_id"]) != job["job_id"]
            ):
                raise FeatureError("handoff_recovery_required", "downloaded job lacks proven operation ownership")
            operation["delivery_pending"] = True
            await self._deliver_downloaded(job, operation)
            operation.pop("delivery_pending", None)
            operation["handoff_completed"] = True
        except Exception as exc:
            if operation and operation.get("cancel_event") and operation["cancel_event"].is_set():
                if operation.get("state") != "cancelled":
                    await self._finish_cancelled(operation["operation_id"])
                return
            # Preserve the last durable checkpoint. A delivery error must never
            # re-submit a magnet or rerun destructive cleanup.
            code = exc.code if isinstance(exc, FeatureError) else type(exc).__name__
            logger.error("下载已完成，整理交接尚未确认 job_id=%s error_code=%s", job["job_id"], code)
            if self.jobs:
                self.jobs.record_delivery_error(job["job_id"], code)
            if payload.get("user_id") and operation and not operation.get("pending_notified"):
                try:
                    notice = await self.host.notify_user(
                        int(payload["user_id"]),
                        "已下载，尚未确认是否开始整理。取消不会删除文件。",
                        pending_operation_id=operation["operation_id"],
                        idempotency_key=f"{job['job_id']}:delivery-pending",
                    )
                    operation["pending_notified"] = isinstance(notice, dict) and notice.get("accepted") is True
                except Exception as notify_error:
                    logger.warning("下载交接提醒发送失败 error_type=%s", type(notify_error).__name__)
            raise

    async def _deliver_downloaded(self, job, current):
        payload = dict(job.get("result") or {})
        job_id = str(job["job_id"])
        operation_id = str(payload.get("operation_id") or "")
        self._raise_if_cancelled(current)
        if operation_id:
            handoff = payload.get("download_handoff_report")
            if not isinstance(handoff, dict):
                completion = payload.pop("download_completion_report", None)
                if not isinstance(completion, dict) or completion != self._operation_view(current):
                    raise FeatureError(
                        "handoff_recovery_required",
                        "downloaded job lacks proven operation ownership",
                    )
                receipt = await self._confirm_delivery_report(current, completion)
                if completion["state"] == "completed":
                    if self.jobs:
                        self.jobs.checkpoint(job_id, "completed", result=payload)
                    return
                if receipt.get("rename_available") is False:
                    # Complete the same, still-open segment. Checkpoint its exact
                    # revision before reporting so a lost response is replayable.
                    payload["downstream_skipped"] = "rename"
                    terminal = self._advance_operation(
                        operation_id, state="completed", stage="completed", control="",
                        status_text=_unorganized_text(payload),
                        details={"downstream_skipped": "rename"},
                    )
                    payload["download_completion_report"] = terminal
                    if self.jobs:
                        self.jobs.checkpoint(job_id, "downloaded", result=payload)
                    await self._confirm_delivery_report(current, terminal)
                    payload.pop("download_completion_report")
                    if self.jobs:
                        self.jobs.checkpoint(job_id, "completed", result=payload)
                    return
                await self._seal_download_stage(
                    operation_id,
                    job_id,
                    payload,
                )
                self._raise_if_cancelled(current)
                handoff = self._prepare_download_handoff(
                    job_id, payload, operation_id
                )
                if self.jobs:
                    self.jobs.checkpoint(job_id, "downloaded", result=payload)
            try:
                handoff_revision = int(handoff.get("revision") or 0)
                payload_revision = int(
                    payload.get("operation_revision") or 0
                )
            except (TypeError, ValueError):
                handoff_revision = 0
                payload_revision = 0
            if (
                str(handoff.get("operation_id") or "") != operation_id
                or handoff_revision <= 0
                or str(handoff.get("state") or "") != "handed_off"
                or str(handoff.get("next_plugin_id") or "") != "rename"
                or payload_revision != handoff_revision
            ):
                raise FeatureError(
                    "handoff_report_conflict",
                    "persisted Download-to-Rename handoff is invalid",
                )
            persist_event_key = not payload.get("completion_event_idempotency_key")
            try:
                if payload.get("download_handoff_accepted") is not True:
                    await self._confirm_delivery_report(current, handoff)
                    payload["download_handoff_accepted"] = True
                    persist_event_key = True
            except FeatureError as exc:
                if exc.code != "handoff_target_unavailable":
                    raise
                payload["downstream_skipped"] = "rename"
                await self._report_operation(
                    operation_id,
                    state="completed",
                    stage="completed",
                    status_text=_unorganized_text(payload),
                    control="",
                    details={"downstream_skipped": "rename"},
                )
                if self.jobs:
                    self.jobs.checkpoint(
                        job_id, "completed", result=payload
                    )
                return
            self._raise_if_cancelled(current)
        event_key = str(
            payload.get("completion_event_idempotency_key") or ""
        ).strip()
        if not event_key:
            event_key = f"{job_id}:completed"
        payload["completion_event_idempotency_key"] = event_key
        if self.jobs and persist_event_key:
            self.jobs.checkpoint(job_id, "downloaded", result=payload)
        event_payload = {
            key: value for key, value in payload.items()
            if key not in {
                "completion_event_idempotency_key",
                "completion_event_id",
                "download_handoff_report",
                "download_handoff_accepted",
                "download_completion_report",
            }
        }
        response = await self._retry_delivery(
            current, self.host.publish_event,
            "download.completed",
            event_payload,
            idempotency_key=event_key,
        )
        event_id = str(
            response.get("event_id") if isinstance(response, dict) else ""
        ).strip()
        if not event_id:
            raise FeatureError(
                "invalid_response",
                "Host did not return a durable download completion event identity",
            )
        stored_event_id = str(payload.get("completion_event_id") or "").strip()
        if stored_event_id and stored_event_id != event_id:
            raise FeatureError(
                "event_identity_conflict",
                "download completion replay resolved to another event identity",
            )
        payload["completion_event_id"] = event_id
        logger.info(
            "download_download_published "
            f"job_id={job_id} event_id={event_id} "
            f"final_path={payload.get('final_path') or ''}"
        )
        if self.jobs:
            self.jobs.checkpoint(job_id, "completed", result=payload)

    async def _seal_download_stage(
        self,
        operation_id: str,
        job_id: str,
        payload: dict,
    ) -> None:
        seal_response = await self._retry_delivery(
            self.operations.get(operation_id) or {},
            self.host.seal_operation_segment, operation_id, "download", deadline=45,
        )
        if segment_sealed(seal_response):
            return
        raise FeatureError(
            "stage_seal_failed",
            "Host did not seal the completed download stage",
        )

    async def operation_control(self, request: dict) -> dict:
        operation_id = str(request.get("operation_id") or "")
        action = str(request.get("action") or "")
        operation = self.operations.get(operation_id)
        if operation is None:
            raise FeatureError("not_found", "download operation was not found")
        if operation.get("state") in OPERATION_TERMINAL_STATES:
            return {"actions": [], "operation": self._operation_view(operation)}
        try:
            requested_revision = int(request.get("revision") or 0)
        except (TypeError, ValueError):
            requested_revision = 0
        operation["revision"] = max(
            int(operation.get("revision") or 0), requested_revision
        )
        if action == "exit" and operation.get("version_prompt"):
            action = "cancel"
        if action == "exit" and operation.get("state") == "awaiting_input":
            for key, session in list(self.sessions.items()):
                if session.get("operation_id") == operation_id:
                    self._clear_auth_session(key)
            terminal = self._advance_operation(
                operation_id,
                state="cancelled",
                stage=operation.get("stage") or "interaction",
                status_text="已退出。",
                control="",
            )
            return {"actions": [], "operation": terminal}
        if (
            action == "rollback"
            and operation.get("kind") in {"direct_auth", "scan_auth"}
            and operation.get("stage") == "token_persistence"
        ):
            decision_lock = operation.setdefault(
                "token_decision_lock", asyncio.Lock()
            )
            async with decision_lock:
                if operation.get("state") in OPERATION_TERMINAL_STATES:
                    return {
                        "actions": [],
                        "operation": self._operation_view(operation),
                    }
                cancel_event = operation.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                rolling = self._advance_operation(
                    operation_id,
                    state="rolling_back",
                    stage="token_persistence",
                    status_text="正在恢复原配置。",
                    control="",
                )
            return {"actions": [], "operation": rolling}
        if action != "cancel":
            raise FeatureError("invalid_control", "download operation control is invalid")

        provisional_handoff = operation.get("state") == "handed_off" or operation.get("delivery_pending")
        details = dict(operation.get("details") or {})
        details.update({
            "offline_task_record": operation.get("offline_task_record", "retained"),
            **self._cleanup_accounting(operation),
            "stopped_at": operation.get("stage") or "download",
        })
        cancelling = self._advance_operation(
            operation_id,
            state="cancelling",
            stage=operation.get("stage") or "cancelling",
            status_text="正在取消下载。",
            control="cancel",
            details=details,
        )
        cancel_event = operation.get("cancel_event")
        if cancel_event is not None:
            cancel_event.set()
        if operation.get("kind") == "download":
            try:
                timer = self._delivery_timers.pop(operation.get("job_id"), None)
                if timer:
                    timer.cancel()
                prompt = operation.get("version_prompt")
                if prompt and not prompt[1].done():
                    prompt[1].set_result(None)
                if not operation.get("delivery_pending") and not prompt:
                    await self._cancel_offline_record_once(operation)
            finally:
                operation["cancel_cleanup_done"].set()
            details = dict(operation.get("details") or {})
            details.update({
                "offline_task_record": operation.get(
                    "offline_task_record", "retained"
                ),
                **self._cleanup_accounting(operation),
                "stopped_at": operation.get("stage") or "download",
            })
            operation["details"] = details
            cancelling = self._operation_view(operation)
        if provisional_handoff:
            terminal = await self._finish_cancelled(operation_id)
            return {"actions": [], "operation": terminal}
        return {"actions": [], "operation": cancelling}

    def _token_snapshot(self) -> dict:
        if self.config_store and hasattr(self.config_store, "snapshot"):
            store_snapshot = self.config_store.snapshot()
        elif self.config_store:
            store_snapshot = {
                "exists": True,
                "config": self.config_store.read(),
            }
        else:
            store_snapshot = None
        if hasattr(self.client, "access_token"):
            client_tokens = (
                str(getattr(self.client, "access_token", "") or ""),
                str(getattr(self.client, "refresh_token", "") or ""),
            )
        else:
            client_tokens = tuple(getattr(self.client, "tokens", ("", "")))
        return {
            "store": store_snapshot,
            "config": dict(self.config),
            "client_tokens": client_tokens,
        }

    async def _restore_token_snapshot(self, snapshot: dict):
        store_snapshot = snapshot.get("store")
        restored = None
        if self.config_store and store_snapshot is not None:
            if hasattr(self.config_store, "restore"):
                restored = await asyncio.to_thread(
                    self.config_store.restore, store_snapshot
                )
                if not getattr(self.config_store, "central_authoritative", False):
                    restored = None
            else:
                old = store_snapshot.get("config") or {}
                await asyncio.to_thread(
                    self.config_store.write_tokens,
                    old.get("access_token"), old.get("refresh_token"),
                    auth_mode=old.get("auth_mode") or "direct",
                )
        self.config.clear()
        self.config.update(restored if restored is not None else snapshot.get("config") or {})
        access_token, refresh_token = snapshot.get("client_tokens") or ("", "")
        if restored is not None:
            access_token = str(restored.get("access_token") or "")
            refresh_token = str(restored.get("refresh_token") or "")
        if access_token and refresh_token:
            self.client.set_tokens(access_token, refresh_token)
        elif hasattr(self.client, "clear_tokens"):
            self.client.clear_tokens()
        elif hasattr(self.client, "access_token"):
            self.client.access_token = access_token
            self.client.refresh_token = refresh_token
        else:
            self.client.tokens = (access_token, refresh_token)

    async def _persist_tokens(
        self, operation_id, access_token, refresh_token, *, auth_mode
    ):
        operation = self.operations[operation_id]
        cancel_event = operation["cancel_event"]
        snapshot = self._token_snapshot()
        operation["token_snapshot"] = snapshot
        try:
            self._raise_if_cancelled(operation)
            if self.config_store:
                owned_writer = getattr(self.config_store, "write_authorization_tokens", None)
                if owned_writer is not None:
                    updated = await asyncio.to_thread(
                        owned_writer, snapshot["store"], access_token, refresh_token,
                        auth_mode=auth_mode,
                    )
                else:
                    updated = await asyncio.to_thread(
                        self.config_store.write_tokens, access_token, refresh_token,
                        auth_mode=auth_mode,
                    )
            else:
                updated = dict(self.config)
                updated.update({
                    "auth_mode": auth_mode,
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                })
            self._raise_if_cancelled(operation)
            self.config.clear()
            self.config.update(updated)
            self.client.set_tokens(access_token, refresh_token)
            self._raise_if_cancelled(operation)
            return updated
        except Exception as exc:
            try:
                await self._restore_token_snapshot(snapshot)
            except Exception:
                if cancel_event.is_set():
                    raise TokenPersistenceCancelled(False) from None
                raise TokenPersistenceFailed(False) from None
            if cancel_event.is_set():
                raise TokenPersistenceCancelled(True) from exc
            raise TokenPersistenceFailed(True) from exc

    async def _commit_token_persistence(self, operation_id, *, status_text):
        operation = self.operations[operation_id]
        decision_lock = operation.setdefault(
            "token_decision_lock", asyncio.Lock()
        )
        async with decision_lock:
            cancel_event = operation["cancel_event"]
            if cancel_event.is_set():
                try:
                    await self._restore_token_snapshot(
                        operation["token_snapshot"]
                    )
                except Exception:
                    raise TokenPersistenceCancelled(False) from None
                raise TokenPersistenceCancelled(True)
            return self._advance_operation(
                operation_id,
                state="completed",
                stage="completed",
                status_text=status_text,
                control="",
            )

    async def operation_snapshot(self, request: dict) -> dict:
        requested = str(request.get("operation_id") or "")
        candidates = (self.operations.get(requested),) if requested else self.operations.values()
        operations = [
            self._operation_view(operation)
            for operation in candidates
            if operation is not None and operation.get("state") not in OPERATION_TERMINAL_STATES
        ]
        return {"operations": operations}

    async def _cancel_offline_record_once(self, operation: dict):
        if operation.get("offline_delete_attempted"):
            return
        info_hash = str(operation.get("info_hash") or "")
        if not info_hash:
            operation["offline_task_record"] = "retained"
            operation["offline_delete_reason"] = "info_hash_unavailable"
            return
        operation["offline_delete_attempted"] = True
        try:
            deleted = await asyncio.to_thread(
                self.client.del_offline_task, info_hash, 0
            )
        except Exception:
            deleted = False
        operation["offline_task_record"] = "deleted" if deleted else "retained"
        if not deleted:
            operation["offline_delete_reason"] = "delete_failed"

    @staticmethod
    def _cleanup_accounting(operation):
        deleted_paths = list(operation.get("cleanup_deleted_paths") or [])
        return {
            "cleanup_deleted_paths": deleted_paths,
            "downloaded_content": "remaining_preserved" if deleted_paths else "preserved",
        }

    async def _finish_cancelled(self, operation_id: str):
        operation = self.operations[operation_id]
        cleanup_done = operation.get("cancel_cleanup_done")
        if cleanup_done is not None:
            await cleanup_done.wait()
        if operation.get("state") == "cancelled":
            return self._operation_view(operation)
        record_state = operation.get("offline_task_record") or "retained"
        details = dict(operation.get("details") or {})
        details.update({
            "offline_task_record": record_state,
            **self._cleanup_accounting(operation),
            "stopped_at": operation.get("stage") or "download",
        })
        accounting = self._cleanup_accounting(operation)
        job_id = str(operation.get("job_id") or "")
        if self.jobs and job_id:
            job = self.jobs.get(job_id)
            if job is not None:
                self.jobs.update(
                    job_id, "cancelled", error="cancelled",
                    result={**(job.get("result") or {}), **accounting},
                )
        deleted_count = len(accounting["cleanup_deleted_paths"])
        status_text = "已移除 115 离线任务" if record_state == "deleted" else "已取消处理"
        if deleted_count:
            status_text += f"。已删除 {deleted_count} 个文件，其余文件已保留。"
        else:
            status_text += "，已下载文件保留。"
        if record_state != "deleted" and operation.get("offline_delete_reason"):
            status_text += "\n请在 115 确认下载是否已停止。"
        return await self._report_operation(
            operation_id,
            state="cancelled",
            stage=operation.get("stage") or "download",
            status_text=status_text,
            control="",
            details=details,
        )

    def _restore_downloaded_operation(self, job: dict):
        payload = dict(job.get("result") or {})
        operation_id = str(payload.get("operation_id") or "")
        if not operation_id or operation_id in self.operations:
            return
        handoff = payload.get("download_handoff_report")
        completion = payload.get("download_completion_report")
        if "download_completion_report" in payload and (
            not isinstance(completion, dict) or handoff is not None
            or "operation_revision" in payload or "download_handoff_accepted" in payload
            or not (
                (completion.get("state"), completion.get("stage"), completion.get("control"))
                == ("running", "downloaded", "cancel")
                or ((completion.get("state"), completion.get("stage"), completion.get("control"))
                    == ("completed", "completed", "")
                    and payload.get("downstream_skipped") == "rename"
                    and completion.get("details") == {"downstream_skipped": "rename"})
            )
            or completion.get("segment") != {"role": "download", "presentation_kind": "text"}
            or completion.get("next_plugin_id")
        ):
            return
        try:
            revision = int(completion["revision"] if completion else payload.get("operation_revision") or 0)
            user_id = int(payload.get("user_id") or 0)
            chat_id = int(payload.get("chat_id") or user_id or 0)
        except (TypeError, ValueError, KeyError):
            return
        if user_id <= 0 or chat_id == 0 or revision <= 0:
            return
        if not completion and handoff is None:
            handoff = {
                "operation_id": operation_id,
                "chat_id": chat_id,
                "user_id": user_id,
                "state": "handed_off",
                "stage": "handoff_rename",
                "status_text": "下载完成",
                "control": "cancel",
                "revision": revision,
                "details": {"downloaded_content": "preserved"},
                "next_plugin_id": "rename",
            }
            payload["download_handoff_report"] = deepcopy(handoff)
            payload["download_handoff_accepted"] = True
            job["result"] = payload
            if self.jobs:
                self.jobs.update(
                    str(job.get("job_id") or ""),
                    "downloaded",
                    result=payload,
                )
        if not completion and (
            not isinstance(handoff, dict)
            or handoff.get("state") != "handed_off"
            or handoff.get("stage") != "handoff_rename"
            or handoff.get("next_plugin_id") != "rename"
        ):
            return
        report = completion or handoff
        try:
            report_revision = int(report.get("revision") or 0)
            report_chat_id = int(report.get("chat_id") or 0)
            report_user_id = int(report.get("user_id") or 0)
        except (TypeError, ValueError):
            return
        if (
            str(report.get("operation_id") or "") != operation_id
            or report_revision != revision
            or report_chat_id != chat_id
            or report_user_id != user_id
        ):
            return
        operation = deepcopy(report)
        operation.update({
            "kind": "download",
            "job_id": str(job.get("job_id") or ""),
            "cleanup_deleted_paths": list(payload.get("cleanup_deleted_paths") or []),
            "cancel_event": threading.Event(),
            "info_hash": "",
            "offline_delete_attempted": False,
            "offline_task_record": "unknown",
            "cancel_cleanup_done": asyncio.Event(),
        })
        self.operations[operation_id] = operation

    @staticmethod
    def _raise_if_cancelled(operation):
        cancel_event = operation.get("cancel_event")
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("operation cancelled")

    def _new_operation(self, request, *, stage, status_text, control):
        operation_id = uuid.uuid4().hex
        operation = {
            "operation_id": operation_id,
            "chat_id": int(request.get("chat_id") or request.get("user_id") or 0),
            "user_id": int(request.get("user_id") or 0),
            "state": "awaiting_input",
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": 1,
            "details": {},
        }
        self.operations[operation_id] = operation
        return self._operation_view(operation)

    def _advance_operation(
        self,
        operation_id,
        *,
        state,
        stage,
        status_text,
        control,
        details=None,
        next_plugin_id="",
    ):
        operation = self.operations[operation_id]
        operation.update({
            "state": state,
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": int(operation.get("revision") or 0) + 1,
            "next_plugin_id": next_plugin_id if state == "handed_off" else "",
        })
        if details is not None:
            operation["details"] = dict(details)
        return self._operation_view(operation)

    async def _report_operation(self, operation_id, **changes):
        operation = self._advance_operation(operation_id, **changes)
        if operation["chat_id"] and operation["user_id"]:
            response = await self.host.report_operation(operation)
            if not isinstance(response, dict) or response.get("accepted") is not True:
                current = self.operations[operation_id]
                error_code = (
                    str(response.get("error_code") or "")
                    if isinstance(response, dict)
                    else ""
                )
                if error_code == "handoff_target_unavailable":
                    raise FeatureError(
                        error_code,
                        "Target Feature is not active",
                    )
                current.update({
                    "state": "interrupted",
                    "status_text": "未能启动任务。请查看当前任务消息。",
                    "control": "",
                    "next_plugin_id": "",
                })
                raise FeatureError(
                    "operation_rejected",
                    "Host rejected download operation ownership",
                )
        return operation

    @staticmethod
    def _operation_view(operation):
        view = {
            "operation_id": str(operation["operation_id"]),
            "chat_id": int(operation.get("chat_id") or 0),
            "user_id": int(operation.get("user_id") or 0),
            "state": str(operation.get("state") or ""),
            "stage": str(operation.get("stage") or ""),
            "status_text": str(operation.get("status_text") or ""),
            "control": str(operation.get("control") or ""),
            "revision": int(operation.get("revision") or 0),
            "details": dict(operation.get("details") or {}),
        }
        next_plugin_id = str(operation.get("next_plugin_id") or "")
        if next_plugin_id:
            view["next_plugin_id"] = next_plugin_id
        if view["state"] != "handed_off" and not (
                operation.get("delivery_pending") and view["stage"] == "handoff_rename"):
            view["segment"] = {
                "role": "download",
                "presentation_kind": "text",
            }
        return view

    def _close_interaction(self, key, status_text):
        session = self.sessions.get(key)
        operation_id = session.get("operation_id") if session else None
        self._clear_auth_session(key)
        if not operation_id or operation_id not in self.operations:
            return None
        return self._advance_operation(
            operation_id,
            state="cancelled",
            stage=self.operations[operation_id].get("stage") or "interaction",
            status_text=status_text,
            control="",
        )

    def _interaction_message(self, key, text, *, kind="send_message", operation=None):
        if operation is None:
            session = self.sessions.get(key) or {}
            operation = self._operation_view(
                self.operations[session["operation_id"]]
            )
        return {
            "actions": [{
                "kind": kind,
                "text": text,
                "data": {"keyboard": [self._exit_row()]},
            }],
            "session": {"state": "open"},
            "operation": operation,
        }

    @staticmethod
    def _exit_row():
        return [{"text": "退出", "callback_data": "download:exit"}]

    @staticmethod
    def _session_key(request):
        return int(request.get("chat_id") or 0), int(request.get("user_id") or 0)

    @staticmethod
    def _message(text):
        return {"actions": [{"kind": "send_message", "text": text}]}

    @staticmethod
    def _message_with_session(text, state, *, kind="send_message"):
        return {
            "actions": [{"kind": kind, "text": text}],
            "session": {"state": state},
        }
