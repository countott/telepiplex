from __future__ import annotations

import asyncio
import threading
import time
import uuid
from pathlib import Path

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.operation_cache import OperationCache

from .adapters.fanart import FanartAdapter
from .adapters.plex import PlexAdapter
from .adapters.tmdb import TmdbAdapter
from .config_wizard import SyncConfigWizard
from .jobs import PlexJobRepository
from .sync_service import JOB_STATUS, SELECTION_NAMES, LibrarySyncService, PlexOperationCancelled


_PLEX_STAGE_TEXT = {
    "scan_preparing": "Plex 正在准备入库…",
    **{stage: f"Plex {JOB_STATUS[stage]}…" for stage in ("scanning", "artwork", "audio", "subtitle")},
}


def _ambiguous_host_report_error(exc: Exception) -> bool:
    return not isinstance(exc, FeatureError) or exc.code in {
        "host_unavailable", "deadline_exceeded", "invalid_response",
    }


class SyncFeature:
    def __init__(
        self,
        *,
        config: dict,
        host,
        state_path: Path,
        repository=None,
        service_factory=None,
    ):
        self.config = config
        self.host = host
        self.state_path = Path(state_path)
        self.state_path.mkdir(parents=True, exist_ok=True)
        self.jobs = repository or PlexJobRepository(self.state_path / "plex_jobs.db")
        self.service_factory = service_factory or self._build_service
        self.service = None
        self.service_error = ""
        self.mcp_handle = None
        self.runtime = None
        self.loop = None
        self._service_lock = asyncio.Lock()
        self.operations = OperationCache(on_evict=self._forget_operation)
        self.owner_operations = {}
        self.job_operation_ids = {}
        self.interrupted_job_ids = self.jobs.mark_incomplete_interrupted()
        self.config_wizard = SyncConfigWizard(config)

    def bind_runtime(self, runtime):
        self.runtime = runtime
        self.loop = asyncio.get_running_loop()
        if self.interrupted_job_ids:
            # Establish terminal coordinated ownership synchronously before the
            # route can receive a replayed Host event.  Reporting the snapshot
            # may wait for Host, but local replay suppression must not.
            for job_id in self.interrupted_job_ids:
                job = self.jobs.get(job_id)
                payload = (job or {}).get("payload") or {}
                if payload.get("operation_id"):
                    self._restore_interrupted_operation(job)
            runtime.spawn(self._resume_interrupted(), task_id="plex-resume")

    async def media_organized(self, request: dict) -> dict:
        payload = request.get("payload") or {}
        operation = await self._accept_event_operation(payload)
        operation_id = operation["operation_id"] if operation else ""
        if operation and operation.get("state") == "interrupted":
            job_id = next((
                job_id for job_id, owner in self.job_operation_ids.items()
                if owner == operation_id
            ), 0)
            return {
                "accepted": True,
                "job_id": int(job_id),
                "state": "interrupted",
                "duplicate": True,
                "operation_id": operation_id,
                "operation": self._operation_view(
                    self.operations[operation_id]
                ),
            }
        try:
            service = await self._ensure_service()
            job = await asyncio.to_thread(
                service.enqueue_organized_event, payload
            )
        except Exception as exc:
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="scan_preparing",
                status_text="无法入库，请在 /config 核对 Plex 连接。",
                control="",
            )
            raise
        if not job:
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="scan_preparing",
                status_text="未能入库，请先核对作品信息。",
                control="",
            )
            result = {"accepted": True, "state": "rejected"}
            if operation:
                result["operation"] = self._operation_view(
                    self.operations[operation_id]
                )
            return result
        if operation and operation.get("state") in {
            "completed", "cancelled", "failed", "interrupted"
        }:
            return {
                "accepted": True,
                "job_id": job["id"],
                "state": operation["state"],
                "duplicate": True,
                "operation_id": operation_id,
                "operation": self._operation_view(
                    self.operations[operation_id]
                ),
            }
        started = False
        state = str(job.get("state") or "")
        if state != "completed" and await asyncio.to_thread(
            self.jobs.claim,
            job["id"],
        ):
            started = True
            state = "running"
            if operation_id:
                self.job_operation_ids[int(job["id"])] = operation_id
        elif state != "completed":
            state = str((self.jobs.get(job["id"]) or job).get("state") or "")
        if started:
            task_identity = str(
                request.get("event_id")
                or payload.get("job_id")
                or job["id"]
            )
            try:
                task = self.runtime.spawn(
                    self._run_job(job["id"], operation_id),
                    task_id=f"plex-job-{task_identity}",
                )
                if operation_id:
                    self.operations[operation_id]["task"] = task
            except Exception:
                self.jobs.update(
                    job["id"],
                    state="interrupted",
                    error="failed to start Plex job task",
                )
                raise
        result = {
            "accepted": True,
            "job_id": job["id"],
            "state": "running" if started else state,
            "duplicate": not started,
        }
        if operation:
            if not started:
                current = self.operations[operation_id]
                if (
                    current.get("state") in {
                        "running", "awaiting_input", "cancelling"
                    }
                    and state not in {"completed", "failed", "cancelled"}
                ):
                    operation = self._operation_view(current)
                else:
                    terminal_state = (
                        "completed" if state == "completed" else "failed"
                    )
                    operation = await self._report_if_active(
                        operation_id,
                        state=terminal_state,
                        stage=terminal_state,
                        status_text=(
                            LibrarySyncService.format_job_summary(job)
                            if terminal_state == "completed"
                            else "无法入库，请在 /config 核对 Plex 连接。"
                        ),
                        control="",
                    )
            result["operation_id"] = operation_id
            result["operation"] = operation
        return result

    async def command(self, request: dict) -> dict:
        command = str(request.get("command") or "")
        if command == "sync_config":
            result = self.config_wizard.start(request)
            result["operation"] = self._new_operation(
                request,
                state="awaiting_input",
                stage="config_section",
                status_text="选择 Plex 配置。",
                control="exit",
                kind="config",
            )
            return result
        self.config_wizard.clear(request)
        try:
            service = await self._ensure_service()
        except Exception:
            return self._message("无法连接 Plex，请在 /config 核对连接设置。")
        if command == "scan":
            if request.get("args"):
                return self._message("发送 /scan 选择媒体库。")
            if isinstance(request.get("post_rename"), dict):
                return await self._post_rename_scan(request, service)
            return await self._scan_menu(service)
        text = " ".join(str(item) for item in request.get("args") or []).strip()
        if not text:
            jobs = await asyncio.to_thread(
                service.list_jobs_for_owner,
                int(request.get("chat_id") or 0),
                int(request.get("user_id") or 0),
                5,
            )
            if not jobs:
                return self._message("暂无 Plex 入库任务。用 /scan 扫描媒体库。")
            lines = ["最近的 Plex 入库任务"]
            lines.extend(
                f"#{job['id']} {JOB_STATUS.get(job['state'], '状态未知')} · {job['payload'].get('resource_name') or '未命名'}"
                for job in jobs
            )
            lines.append(f"查看详情 /sync {jobs[0]['id']}")
            return self._message("\n".join(lines))
        if not text.isdecimal():
            return self._message("用 /sync 查入库列表，/sync 12 查任务。")
        job = await asyncio.to_thread(service.get_job, int(text))
        if not job or not self._job_owned_by_request(job, request):
            return self._message(f"当前对话没有任务 #{text}。用 /sync 查入库列表。")
        waiting = await asyncio.to_thread(
            service.pending_selection, job["id"]
        )
        if not waiting:
            return self._message(LibrarySyncService.format_job_summary(job))
        operation = self._selection_operation(request, job, waiting)
        return {
            "actions": [self._selection_action(job, waiting)],
            "operation": operation,
        }

    async def callback(self, request: dict) -> dict:
        payload = str(request.get("payload") or "")
        if payload.startswith("config:"):
            return self._decorate_config_result(
                request, self.config_wizard.callback(request)
            )
        if payload in {"exit", "cancel"}:
            return await self._cancel_owner_interaction(request, payload)
        service = await self._ensure_service()
        if payload.startswith("scan:"):
            return await self._scan_callback(request, service, payload)
        if payload.startswith("choice:"):
            return await self._choice_callback(request, service, payload)
        return self._message("按钮已失效。用 /sync 查看任务。")

    async def message(self, request: dict) -> dict:
        if self.config_wizard.has_session(request):
            return self._decorate_config_result(
                request, self.config_wizard.message(request)
            )
        return self._message("设置已过期。请重新打开 /config。")

    async def _post_rename_scan(self, request, service):
        payload = request["post_rename"]
        try:
            library_id = service._route_library({"payload": {
                "metadata": {"media_metadata": payload.get("media_metadata")},
                "selected_path": payload.get("final_path") or "",
            }})
        except (LookupError, ValueError, KeyError):
            library_id = ""
        if library_id:
            return await self._scan_callback(request, service, f"scan:{library_id}")
        return await self._scan_menu(service)

    async def _scan_menu(self, service, *, page=0, edit=False):
        libraries = await asyncio.to_thread(service.list_libraries)
        libraries = [
            dict(library)
            for library in libraries
            if str((library or {}).get("id") or "").strip()
        ]
        page_count = max((len(libraries) + 7) // 8, 1)
        page = min(max(int(page), 0), page_count - 1)
        visible = libraries[page * 8:(page + 1) * 8]
        keyboard = []
        if libraries:
            keyboard.append([{
                "text": "扫描全部媒体库",
                "callback_data": "sync:scan:all",
            }])
        for library in visible:
            library_id = str(library["id"])
            callback_data = f"sync:scan:{library_id}"
            if len(callback_data.encode("utf-8")) > 64:
                continue
            keyboard.append([{
                "text": str(library.get("title") or library_id),
                "callback_data": callback_data,
            }])
        navigation = []
        if page > 0:
            navigation.append({
                "text": "上一页",
                "callback_data": f"sync:scan:page:{page - 1}",
            })
        if page + 1 < page_count:
            navigation.append({
                "text": "下一页",
                "callback_data": f"sync:scan:page:{page + 1}",
            })
        navigation.append({
            "text": "退出",
            "callback_data": "sync:scan:cancel",
        })
        keyboard.append(navigation)
        if libraries:
            text = "选择媒体库后立即提交 Plex 扫描。"
            if page_count > 1:
                text += f"（{page + 1}/{page_count}）"
        else:
            text = "没有可扫描的媒体库，请检查 Plex 权限。"
        action = {
            "kind": "edit_message" if edit else "send_message",
            "text": text,
        }
        if keyboard:
            action["data"] = {"keyboard": keyboard}
        return {"actions": [action]}

    async def _scan_callback(self, request, service, payload):
        if payload == "scan:cancel":
            return {
                "actions": [{
                    "kind": "edit_message",
                    "text": "已退出扫描。",
                }]
            }
        if payload.startswith("scan:page:"):
            try:
                page = int(payload.rsplit(":", 1)[1])
            except (TypeError, ValueError):
                return self._message("列表已变化。请重新发送 /scan。")
            return await self._scan_menu(service, page=page, edit=True)

        selected = payload.split(":", 1)[1]
        libraries = await asyncio.to_thread(service.list_libraries)
        validated_at = time.monotonic()
        libraries = [
            dict(library)
            for library in libraries
            if str((library or {}).get("id") or "").strip()
        ]
        by_id = {
            str(library["id"]): library
            for library in libraries
        }
        if selected == "all":
            if not libraries:
                return {
                    "actions": [{
                        "kind": "edit_message",
                        "text": "没有可扫描的媒体库，请检查 Plex 权限。",
                    }]
                }
            library_ids = None
            target_text = "全部媒体库"
        else:
            library = by_id.get(selected)
            if not library:
                return {
                    "actions": [{
                        "kind": "edit_message",
                    "text": "媒体库列表已变化。请发送 /scan 重新选择。",
                    }]
                }
            library_ids = [selected]
            target_text = str(library.get("title") or selected)

        operation = self._new_operation(
            request,
            state="running",
            stage="scanning",
            status_text=f"正在提交 Plex 扫描 · {target_text}",
            control="cancel",
            kind="manual_scan",
        )
        operation_id = operation["operation_id"]
        task_id = f"plex-scan-{operation_id}"
        task = self.runtime.spawn(
            self._run_manual_scan(operation_id, library_ids, service, libraries, validated_at),
            task_id=task_id,
        )
        self.operations[operation_id].update({
            "task": task,
            "task_id": task_id,
        })
        return {
            "actions": [{
                "kind": "edit_message",
                "text": f"正在提交 Plex 扫描 · {target_text}",
            }],
            "operation": operation,
        }

    async def _run_manual_scan(self, operation_id, library_ids, validated_service, libraries, validated_at):
        try:
            service = await self._ensure_service()
            def scan():
                def cancelled():
                    return self._is_cancelled(operation_id)

                # Only the click-time snapshot can be reused. A delayed worker
                # revalidates without expanding the set the user confirmed.
                if isinstance(service, LibrarySyncService):
                    if service is not validated_service:
                        raise PlexOperationCancelled("Plex service changed")
                    ids = library_ids if library_ids is not None else [lib["id"] for lib in libraries]
                    if time.monotonic() - validated_at <= 1:
                        return service.scan_validated_libraries(libraries, ids, should_cancel=cancelled)
                    return service.scan_libraries(ids, should_cancel=cancelled)
                return service.scan_libraries(library_ids, should_cancel=cancelled)

            result = await asyncio.to_thread(scan)
            self._raise_if_cancelled(operation_id)
            failed = list(result.get("failed") or [])
            succeeded = list(result.get("succeeded") or [])
            state = "failed" if failed and not succeeded else "completed"
            await self._report_operation(
                operation_id,
                state=state,
                stage=state,
                status_text=self._scan_summary(result),
                control="",
                details={
                    "succeeded": succeeded,
                    "failed": failed,
                },
            )
        except PlexOperationCancelled:
            await self._finish_cancelled(operation_id)
        except Exception as exc:
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="scanning",
                status_text="提交结果未知，请先查看 Plex 扫描进度。",
                control="",
            )

    @staticmethod
    def _scan_summary(result):
        succeeded = list((result or {}).get("succeeded") or [])
        failed = list((result or {}).get("failed") or [])
        if not succeeded and not failed:
            return "没有可扫描的媒体库，请检查 Plex 权限。"

        def names(libraries):
            return "、".join(str(lib.get("title") or lib.get("id") or "未命名媒体库") for lib in libraries)

        lines = []
        if succeeded:
            lines.append(f"已向 Plex 提交扫描：{names(succeeded)}")
        if failed:
            lines.append(f"提交失败：{names(failed)}。用 /scan 重试。")
        return "\n".join(lines)

    async def _choice_callback(self, request, service, payload):
        parts = payload.split(":")
        if len(parts) < 4:
            return self._message("选择已失效。用 /sync 重新打开任务。")
        try:
            job_id = int(parts[1])
        except (TypeError, ValueError):
            return self._message("选择已失效。用 /sync 重新打开任务。")
        selection_nonce = str(parts[2] or "")
        if not selection_nonce:
            return self._message("选择已失效。用 /sync 重新打开任务。")
        job = await asyncio.to_thread(service.get_job, job_id)
        if not job or not self._job_owned_by_request(job, request):
            return self._message("选择已失效。用 /sync 重新打开任务。")
        waiting = await asyncio.to_thread(
            service.pending_selection,
            job_id,
            selection_nonce=selection_nonce,
        )
        if not waiting:
            return self._message("选择已失效。用 /sync 重新打开任务。")
        operation = self._selection_operation(request, job, waiting)
        operation_id = operation["operation_id"]
        action = parts[3]
        candidates = list(waiting.get("candidates") or [])
        if not candidates:
            return self._message("当前没有可选项。请发送 /sync 查看任务状态。")

        if action in {"prev", "next"} and len(parts) == 4:
            current = int(waiting.get("candidate_index") or 0)
            offset = -1 if action == "prev" else 1
            if str(waiting.get("kind") or "") == "artwork":
                index = (current + offset) % len(candidates)
            else:
                page_count = max((len(candidates) + 7) // 8, 1)
                current_page = min(current // 8, page_count - 1)
                page = min(max(current_page + offset, 0), page_count - 1)
                index = page * 8
            waiting = await asyncio.to_thread(
                service.set_selection_index,
                job_id,
                index,
                selection_nonce=selection_nonce,
            )
            view = self._advance_operation(
                operation_id,
                state="awaiting_input",
                stage=str(waiting["kind"]),
                status_text=self._selection_text(job, waiting),
                control="cancel",
                details=self._selection_details(job, waiting),
            )
            return {
                "actions": [self._selection_action(job, waiting, edit=True)],
                "operation": view,
            }

        if action != "pick" or len(parts) != 5:
            return self._message("选择已失效。用 /sync 重新打开任务。")
        try:
            index = int(parts[4])
        except (TypeError, ValueError):
            return self._message("选择已失效。用 /sync 重新打开任务。")
        if index < 0 or index >= len(candidates):
            return self._message("选择已失效。用 /sync 重新打开任务。")

        view = self._advance_operation(
            operation_id,
            state="running",
            stage=str(waiting["kind"]),
            status_text="正在继续入库…",
            control="cancel",
            details={"job_id": job_id},
        )
        task_id = f"plex-choice-{job_id}-{selection_nonce}"
        task = self.runtime.spawn(
            self._run_selection(
                operation_id,
                job_id,
                index,
                selection_nonce,
            ),
            task_id=task_id,
        )
        self.operations[operation_id].update({
            "task": task,
            "task_id": task_id,
        })
        progress = {
            "kind": (
                "edit_photo"
                if str(waiting.get("kind") or "") == "artwork"
                else "edit_message"
            ),
            "text": "正在继续入库…",
        }
        if progress["kind"] == "edit_photo":
            progress["data"] = {
                "photo_url": str(candidates[index].get("url") or ""),
            }
        return {"actions": [progress], "operation": view}

    def _selection_operation(self, request, job, waiting):
        job_id = int(job["id"])
        operation_id = self.job_operation_ids.get(job_id)
        operation = self.operations.get(operation_id) if operation_id else None
        if operation is None or operation.get("state") in {
            "completed", "cancelled", "failed", "interrupted",
        }:
            view = self._new_operation(
                request,
                state="awaiting_input",
                stage=str(waiting["kind"]),
                status_text=self._selection_text(job, waiting),
                control="cancel",
                kind="selection",
            )
            operation_id = view["operation_id"]
            self.job_operation_ids[job_id] = operation_id
            operation = self.operations[operation_id]
        operation.update({
            "state": "awaiting_input",
            "stage": str(waiting["kind"]),
            "status_text": self._selection_text(job, waiting),
            "control": "cancel",
            "details": self._selection_details(job, waiting),
        })
        return self._operation_view(operation)

    @staticmethod
    def _selection_text(job, waiting):
        kind = str(waiting.get("kind") or "")
        candidates = list(waiting.get("candidates") or [])
        index = min(
            max(int(waiting.get("candidate_index") or 0), 0),
            max(len(candidates) - 1, 0),
        )
        name = (
            (job.get("payload") or {}).get("resource_name")
            or f"Plex 任务 #{job.get('id')}"
        )
        if candidates and kind == "artwork":
            position = f"（{index + 1}/{len(candidates)}）" if len(candidates) > 1 else ""
        elif candidates:
            page_count = max((len(candidates) + 7) // 8, 1)
            page = min(index // 8, page_count - 1)
            position = f"（{page + 1}/{page_count}）" if page_count > 1 else ""
        else:
            position = ""
        return f"{name}\n选择{SELECTION_NAMES.get(kind, '选项')}{position}"

    def _selection_details(self, job, waiting):
        action = self._selection_action(job, waiting)
        data = dict(action.get("data") or {})
        details = {
            "job_id": int(job["id"]),
            "candidate_index": int(waiting.get("candidate_index") or 0),
            "keyboard": list(data.get("keyboard") or []),
        }
        if data.get("photo_url"):
            details["photo_url"] = str(data["photo_url"])
        return details

    def _selection_action(self, job, waiting, *, edit=False):
        kind = str(waiting.get("kind") or "")
        candidates = list(waiting.get("candidates") or [])
        selection_nonce = str(waiting.get("selection_nonce") or "")
        index = min(
            max(int(waiting.get("candidate_index") or 0), 0),
            max(len(candidates) - 1, 0),
        )
        text = self._selection_text(job, waiting)
        if kind == "artwork":
            keyboard = [[
                {
                    "text": "上一张",
                    "callback_data": (
                        f"sync:choice:{job['id']}:"
                        f"{selection_nonce}:prev"
                    ),
                },
                {
                    "text": "选择此海报",
                    "callback_data": (
                        f"sync:choice:{job['id']}:"
                        f"{selection_nonce}:pick:{index}"
                    ),
                },
                {
                    "text": "下一张",
                    "callback_data": (
                        f"sync:choice:{job['id']}:"
                        f"{selection_nonce}:next"
                    ),
                },
            ]]
            return {
                "kind": "edit_photo" if edit else "send_photo",
                "text": text,
                "data": {
                    "photo_url": str(candidates[index].get("url") or ""),
                    "keyboard": keyboard + [[{
                        "text": "取消任务",
                        "callback_data": "sync:cancel",
                    }]],
                },
            }

        page_count = max((len(candidates) + 7) // 8, 1)
        page = min(index // 8, page_count - 1)
        start = page * 8
        keyboard = [
            [{
                "text": self._candidate_label(kind, candidate),
                "callback_data": (
                    f"sync:choice:{job['id']}:"
                    f"{selection_nonce}:pick:{candidate_index}"
                ),
            }]
            for candidate_index, candidate in enumerate(
                candidates[start:start + 8],
                start=start,
            )
        ]
        controls = []
        if page > 0:
            controls.append({
                "text": "上一页",
                "callback_data": (
                    f"sync:choice:{job['id']}:"
                    f"{selection_nonce}:prev"
                ),
            })
        if page + 1 < page_count:
            controls.append({
                "text": "下一页",
                "callback_data": (
                    f"sync:choice:{job['id']}:"
                    f"{selection_nonce}:next"
                ),
            })
        controls.append({
            "text": "取消任务",
            "callback_data": "sync:cancel",
        })
        return {
            "kind": "edit_message" if edit else "send_message",
            "text": text,
            "data": {"keyboard": keyboard + [controls]},
        }

    @staticmethod
    def _candidate_label(kind, candidate):
        candidate_id = str(candidate.get("id") or "?")
        name = str(
            candidate.get("display_title")
            or candidate.get("title")
            or candidate.get("language")
            or candidate.get("language_code")
            or "未知语言"
        )
        if kind == "audio":
            codec = str(candidate.get("codec") or "未知格式").upper()
            channels = int(candidate.get("channels") or 0)
            bitrate = int(candidate.get("bitrate") or 0)
            prefix = f"#{candidate_id} · "
            suffix = (
                f" · {codec} · {channels}ch · {bitrate}kbps"
            )
        else:
            prefix = f"#{candidate_id} · "
            location = "外挂" if candidate.get("external") else "内嵌"
            suffix = f" · {location}"
        available = 64 - len(prefix) - len(suffix)
        if len(name) > available:
            name = (
                name[:max(available - 1, 0)] + "…"
                if available > 0
                else ""
            )
        return f"{prefix}{name}{suffix}"[:64]

    async def _run_selection(
        self,
        operation_id,
        job_id,
        index,
        selection_nonce,
    ):
        try:
            service = await self._ensure_service()
            result = await asyncio.to_thread(
                service.confirm_selection,
                job_id,
                index,
                selection_nonce=selection_nonce,
                should_cancel=lambda: self._is_cancelled(operation_id),
                on_stage=lambda stage, job: self._stage_sync(
                    operation_id, stage, job
                ),
            )
            await self._complete_batch_operation(operation_id, [result])
        except PlexOperationCancelled:
            job = self.jobs.get(job_id)
            if job and job["state"] not in {
                "completed", "failed", "cancelled",
            }:
                self.jobs.update(
                    job_id,
                    state="cancelled",
                    error="cancelled after current Plex selection call",
                )
            await self._finish_cancelled(operation_id)
        except Exception as exc:
            await self._report_if_active(
                operation_id,
                state="failed",
                stage=(
                    (self.operations.get(operation_id) or {}).get("stage")
                    or "selection"
                ),
                status_text="选择未保存，请用 /sync 重试。",
                control="",
            )

    async def management_capability(self, request: dict) -> dict:
        """Expose stable read-only job inspection to other Features."""
        method = str(request.get("method") or "")
        if method == "scan_status":
            config = self.config.get("plex") or {}
            return {"available": bool(str(config.get("base_url") or "").strip()
                                      and str(config.get("token") or "").strip())}
        if method not in {"get_job", "list_jobs"}:
            raise ValueError(f"unsupported library.sync method: {method}")
        params = request.get("payload") or {}
        if method == "get_job":
            return {
                "job": await asyncio.to_thread(
                    self.jobs.get, int(params.get("job_id") or 0)
                )
            }
        if method == "list_jobs":
            limit = min(max(int(params.get("limit") or 20), 1), 100)
            return {"jobs": await asyncio.to_thread(self.jobs.list, limit)}

    async def _ensure_service(self):
        if self.service is not None:
            return self.service
        async with self._service_lock:
            if self.service is not None:
                return self.service
            try:
                self.service = await asyncio.to_thread(self.service_factory)
                self.service_error = ""
            except Exception as exc:
                self.service_error = LibrarySyncService._safe_error(exc)
                raise
            return self.service

    def _build_service(self):
        sync_config = self.config.get("plex") or {}
        base_url = str(sync_config.get("base_url") or "").strip()
        token = str(sync_config.get("token") or "").strip()
        if not base_url or not token:
            raise ValueError("plex.base_url and plex.token are required")
        tmdb_config = self.config.get("tmdb") or {}
        fanart_config = self.config.get("fanart") or {}
        service = LibrarySyncService(
            self.jobs,
            PlexAdapter(base_url, token, sync_config.get("timeout", 15)),
            tmdb=(TmdbAdapter(tmdb_config["api_key"], tmdb_config.get("timeout", 15)) if tmdb_config.get("api_key") else None),
            fanart=(FanartAdapter(fanart_config["api_key"], fanart_config.get("timeout", 15)) if fanart_config.get("api_key") else None),
            notifier=None,
            category_folders=self.config.get("category_folder") or [],
            scan_poll_interval=sync_config.get("scan_poll_interval", 5),
            scan_timeout=sync_config.get("scan_timeout", 300),
        )
        mcp_config = self.config.get("mcp") or {}
        if mcp_config.get("enabled"):
            try:
                from .mcp_server import start_plex_mcp_server
                self.mcp_handle = start_plex_mcp_server(service, mcp_config)
            except Exception as exc:
                self.service_error = f"MCP isolated: {LibrarySyncService._safe_error(exc)}"
        return service

    async def _run_job(self, job_id: int, operation_id=""):
        try:
            service = await self._ensure_service()
            result = await asyncio.to_thread(
                service.run_job,
                job_id,
                should_cancel=(
                    lambda: self._is_cancelled(operation_id)
                ) if operation_id else None,
                on_stage=(
                    lambda stage, job: self._stage_sync(
                        operation_id,
                        stage,
                        job,
                    )
                ) if operation_id else None,
            )
            await self._complete_batch_operation(operation_id, [result])
        except PlexOperationCancelled:
            job = self.jobs.get(job_id)
            if job and job["state"] not in {"completed", "failed"}:
                self.jobs.update(
                    job_id,
                    state="cancelled",
                    error="cancelled after current Plex step",
                )
            await self._finish_cancelled(operation_id)
        except Exception as exc:
            await self._report_if_active(
                operation_id,
                state="failed",
                stage=(
                    (self.operations.get(operation_id) or {}).get("stage")
                    or "scan_preparing"
                ),
                status_text="Plex 入库失败。请检查 Plex 连接和媒体库路径。",
                control="",
            )
        finally:
            job = self.jobs.get(job_id)
            if job and job["state"] in {
                "running", "scanning", "artwork", "audio", "subtitle",
            }:
                self.jobs.update(
                    job_id,
                    state="interrupted",
                    error="interrupted before completion",
                )

    async def _accept_event_operation(self, payload):
        operation_id = str(payload.get("operation_id") or "")
        if not operation_id:
            return None
        user_id = int(payload.get("user_id") or 0)
        chat_id = int(payload.get("chat_id") or user_id or 0)
        if len(operation_id) > 40 or user_id <= 0 or chat_id == 0:
            raise FeatureError("invalid_operation", "Plex operation identity is invalid")
        existing = self.operations.get(operation_id)
        if existing is not None:
            if (
                int(existing.get("chat_id") or 0) != chat_id
                or int(existing.get("user_id") or 0) != user_id
            ):
                raise FeatureError(
                    "operation_conflict", "Plex operation owner changed"
                )
            if existing.get("ownership_pending"):
                await self._confirm_event_ownership(existing)
            return self._operation_view(existing)
        try:
            revision = max(0, int(payload.get("operation_revision") or 0))
        except (TypeError, ValueError):
            revision = 0
        operation = {
            "operation_id": operation_id,
            "chat_id": chat_id,
            "user_id": user_id,
            "state": "running",
            "stage": "accepted",
            "status_text": _PLEX_STAGE_TEXT["scan_preparing"],
            "control": "cancel",
            "revision": revision,
            "details": {"completed_effects": []},
            "kind": "management",
            "cancel_event": threading.Event(),
        }
        self.operations[operation_id] = operation
        self.owner_operations[(chat_id, user_id)] = operation_id
        try:
            return await self._report_operation(
                operation_id,
                state="running",
                stage="scan_preparing",
                status_text=_PLEX_STAGE_TEXT["scan_preparing"],
                control="cancel",
                details={"completed_effects": []},
            )
        except Exception as exc:
            if _ambiguous_host_report_error(exc):
                operation["ownership_pending"] = True
                operation["ownership_report"] = self._operation_view(operation)
            raise

    async def _confirm_event_ownership(self, operation):
        report = dict(
            operation.get("ownership_report")
            or self._operation_view(operation)
        )
        try:
            response = await self.host.report_operation(report)
        except Exception as exc:
            if _ambiguous_host_report_error(exc):
                raise
            operation.update({
                "state": "interrupted",
                "status_text": "未对 Plex 做出更改。",
                "control": "",
            })
            operation["ownership_pending"] = False
            operation.pop("ownership_report", None)
            return
        if not isinstance(response, dict) or response.get("accepted") is not True:
            operation.update({
                "state": "interrupted",
                "status_text": "未对 Plex 做出更改。",
                "control": "",
            })
        operation["ownership_pending"] = False
        operation.pop("ownership_report", None)

    def _stage_sync(self, operation_id, stage, job):
        if not operation_id or self.loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(
            self._report_stage(operation_id, stage, job),
            self.loop,
        )
        future.result(timeout=30)

    async def _report_stage(self, operation_id, stage, job):
        operation = self.operations.get(operation_id)
        if operation is None or operation.get("state") in {
            "cancelling", "cancelled", "completed", "failed",
        }:
            return
        details = dict(operation.get("details") or {})
        effects = list(details.get("completed_effects") or [])
        previous = str(operation.get("stage") or "")
        if previous in _PLEX_STAGE_TEXT and previous not in effects:
            effects.append(previous)
        details.update({
            "completed_effects": effects,
            "job_id": int((job or {}).get("id") or 0),
        })
        await self._report_operation(
            operation_id,
            state="running",
            stage=stage,
            status_text=_PLEX_STAGE_TEXT.get(stage, "Plex：正在入库"),
            control="cancel",
            details=details,
        )

    async def _complete_batch_operation(self, operation_id, results):
        if not operation_id or operation_id not in self.operations:
            return None
        results = [job for job in (results or []) if isinstance(job, dict)]
        if (
            self._is_cancelled(operation_id)
            or self.operations[operation_id].get("state") == "cancelling"
        ):
            return await self._finish_cancelled_batch(operation_id, results)
        waiting = next((
            job for job in results
            if job.get("state") == "awaiting_selection"
        ), None)
        if waiting:
            service = await self._ensure_service()
            selection = await asyncio.to_thread(
                service.pending_selection, waiting["id"]
            )
            if self._is_cancelled(operation_id):
                return await self._finish_cancelled_batch(operation_id, results)
            if selection:
                return await self._report_operation(
                    operation_id,
                    state="awaiting_input",
                    stage=str(selection["kind"]),
                    status_text=self._selection_text(waiting, selection),
                    control="cancel",
                    details=self._selection_details(waiting, selection),
                )
        failed = [job for job in results if job.get("state") == "failed"]
        if failed:
            return await self._report_operation(
                operation_id,
                state="failed",
                stage=str(failed[0].get("state") or "failed"),
                status_text=LibrarySyncService.format_job_summary(failed[0]),
                control="",
            )
        return await self._report_operation(
            operation_id,
            state="completed",
            stage="completed",
            status_text=(LibrarySyncService.format_job_summary(results[0])
                         if len(results) == 1 and results[0].get("state") == "completed"
                         else "Plex 入库完成。"),
            control="",
            details={"completed_effects": list(_PLEX_STAGE_TEXT)},
        )

    async def _finish_cancelled_batch(self, operation_id, results):
        for result in results:
            # A returned snapshot may be stale; never downgrade a completed job.
            job = self.jobs.get(int(result.get("id") or 0))
            if job and job["state"] == "awaiting_selection":
                service = await self._ensure_service()
                await asyncio.to_thread(service.cancel_pending_selection, job["id"])
        return await self._finish_cancelled(operation_id)

    async def _finish_cancelled(self, operation_id):
        operation = self.operations.get(operation_id)
        if operation is None or operation.get("state") in {
            "cancelled", "completed", "failed",
        }:
            return self._operation_view(operation) if operation else None
        effects = list(
            (operation.get("details") or {}).get("completed_effects") or []
        )
        return await self._report_operation(
            operation_id,
            state="cancelled",
            stage=operation.get("stage") or "cancelled",
            status_text=("已停止提交，Plex 可能仍在扫描。"
                         if operation.get("kind") == "manual_scan" else self._cancelled_status(effects)),
            control="",
            details={"completed_effects": effects},
        )

    @staticmethod
    def _cancelled_status(effects=()):
        return "Plex 入库已停止，之前的更改会保留。"

    def _is_cancelled(self, operation_id):
        operation = self.operations.get(operation_id)
        event = operation.get("cancel_event") if operation else None
        return bool(event and event.is_set())

    def _raise_if_cancelled(self, operation_id):
        if self._is_cancelled(operation_id):
            raise PlexOperationCancelled("Plex operation cancelled")

    async def operation_control(self, request: dict) -> dict:
        operation_id = str(request.get("operation_id") or "")
        operation = self.operations.get(operation_id)
        if operation is None:
            raise FeatureError("not_found", "Plex operation was not found")
        if operation.get("state") in {
            "completed", "cancelled", "failed", "interrupted"
        }:
            return {"actions": [], "operation": self._operation_view(operation)}
        try:
            operation["revision"] = max(
                int(operation.get("revision") or 0),
                int(request.get("revision") or 0),
            )
        except (TypeError, ValueError):
            pass
        action = str(request.get("action") or "")
        if action != operation.get("control") or action not in {"exit", "cancel"}:
            raise FeatureError("stale_control", "Plex operation control changed")
        owner = (operation["chat_id"], operation["user_id"])
        self.config_wizard.sessions.pop(owner, None)
        if action == "exit":
            terminal = self._advance_operation(
                operation_id,
                state="cancelled",
                stage=operation.get("stage") or "interaction",
                status_text="已退出。",
                control="",
            )
            return {"actions": [], "operation": terminal}

        task = operation.get("task")
        if operation.get("state") == "awaiting_input":
            job_id = int(
                (operation.get("details") or {}).get("job_id") or 0
            )
            if job_id:
                service = await self._ensure_service()
                persisted = await asyncio.to_thread(
                    service.get_job,
                    job_id,
                )
                if not self._job_owned_by_owner(persisted, owner):
                    raise FeatureError(
                        "stale_control",
                        "Plex job owner changed",
                    )
                cancel_event = operation.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                job = await asyncio.to_thread(
                    service.cancel_pending_selection, job_id
                )
                terminal = self._advance_operation(
                    operation_id,
                    state="cancelled",
                    stage=operation.get("stage") or "selection",
                    status_text=self._cancelled_status(),
                    control="",
                    details={
                        "job_id": job_id,
                        "job_state": str(job.get("state") or ""),
                    },
                )
                return {"actions": [], "operation": terminal}
            terminal = await self._finish_cancelled(operation_id)
            return {"actions": [], "operation": terminal}
        cancel_event = operation.get("cancel_event")
        if cancel_event is not None:
            cancel_event.set()
        if task is None:
            terminal = await self._finish_cancelled(operation_id)
            return {"actions": [], "operation": terminal}
        cancelling = self._advance_operation(
            operation_id,
            state="cancelling",
            stage=operation.get("stage") or "running",
            status_text="正在停止 Plex 任务…",
            control="cancel",
            details=dict(operation.get("details") or {}),
        )
        return {"actions": [], "operation": cancelling}

    async def operation_snapshot(self, request: dict) -> dict:
        requested = str(request.get("operation_id") or "")
        operations = [self.operations.get(requested)] if requested else self.operations.values()
        return {"operations": [
            self._operation_view(operation)
            for operation in operations
            if operation and operation.get("state") not in {
                "completed", "cancelled", "failed", "interrupted"
            }
        ]}

    async def _cancel_owner_interaction(self, request, action):
        operation = self._operation_for_owner(self._owner_key(request))
        if operation is None:
            return self._message("操作已失效。请使用最新任务消息中的按钮。")
        photo_url = str(
            (operation.get("details") or {}).get("photo_url") or ""
        )
        result = await self.operation_control({
            "operation_id": operation["operation_id"],
            "action": action,
            "revision": operation["revision"],
        })
        feedback = {
            "kind": "edit_photo" if photo_url else "edit_message",
            "text": result["operation"]["status_text"],
        }
        if photo_url:
            feedback["data"] = {"photo_url": photo_url}
        return {
            "actions": [feedback],
            "session": {"state": "close"},
            "operation": result["operation"],
        }

    def _decorate_config_result(self, request, result):
        owner = self._owner_key(request)
        operation = self._operation_for_owner(owner)
        if operation is None:
            return result
        session = result.get("session") if isinstance(result, dict) else None
        if "config_patch" in result:
            view = self._advance_operation(
                operation["operation_id"],
                state="running",
                stage="config_apply",
                status_text="正在保存 Plex 配置。",
                control="cancel",
            )
        elif isinstance(session, dict) and session.get("state") == "open":
            wizard_session = self.config_wizard.sessions.get(owner) or {}
            view = self._advance_operation(
                operation["operation_id"],
                state="awaiting_input",
                stage=f"config_{wizard_session.get('stage') or 'input'}",
                status_text="输入 Plex 配置。",
                control="exit",
            )
        else:
            view = self._advance_operation(
                operation["operation_id"],
                state="cancelled",
                stage="config_cancelled",
                status_text="已退出 Plex 配置。",
                control="",
            )
        result["operation"] = view
        return result

    def _new_operation(
        self, request, *, state, stage, status_text, control, kind
    ):
        operation_id = uuid.uuid4().hex
        owner = self._owner_key(request)
        operation = {
            "operation_id": operation_id,
            "chat_id": owner[0],
            "user_id": owner[1],
            "state": state,
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": 1,
            "details": {},
            "kind": kind,
            "cancel_event": threading.Event(),
            "parent_operation_id": str(request.get("parent_operation_id") or ""),
        }
        self.operations[operation_id] = operation
        self.owner_operations[owner] = operation_id
        return self._operation_view(operation)

    def _forget_operation(self, operation_id, operation):
        owner = (operation["chat_id"], operation["user_id"])
        if self.owner_operations.get(owner) == operation_id:
            self.owner_operations.pop(owner)
        for job_id, current in tuple(self.job_operation_ids.items()):
            if current == operation_id:
                self.job_operation_ids.pop(job_id)

    def _operation_for_owner(self, owner):
        operation_id = self.owner_operations.get(owner)
        return self.operations.get(operation_id) if operation_id else None

    def _advance_operation(
        self, operation_id, *, state, stage, status_text, control, details=None
    ):
        operation = self.operations[operation_id]
        operation.update({
            "state": state,
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": int(operation.get("revision") or 0) + 1,
        })
        if details is not None:
            operation["details"] = dict(details)
        return self._operation_view(operation)

    async def _report_operation(self, operation_id, **changes):
        view = self._advance_operation(operation_id, **changes)
        response = await self.host.report_operation(view)
        if not isinstance(response, dict) or response.get("accepted") is not True:
            operation = self.operations[operation_id]
            operation.update({
                "state": "interrupted",
                "status_text": "未能启动 Plex 任务。请查看当前任务消息。",
                "control": "",
            })
            raise FeatureError(
                "operation_rejected",
                "Host rejected sync operation ownership",
            )
        return view

    async def _report_if_active(self, operation_id, **changes):
        if not operation_id or operation_id not in self.operations:
            return None
        operation = self.operations[operation_id]
        if operation.get("state") in {"completed", "cancelled", "failed"}:
            return self._operation_view(operation)
        return await self._report_operation(operation_id, **changes)

    @staticmethod
    def _operation_view(operation):
        return {
            "operation_id": str(operation["operation_id"]),
            "chat_id": int(operation.get("chat_id") or 0),
            "user_id": int(operation.get("user_id") or 0),
            "state": str(operation.get("state") or ""),
            "stage": str(operation.get("stage") or ""),
            "status_text": str(operation.get("status_text") or ""),
            "control": str(operation.get("control") or ""),
            "revision": int(operation.get("revision") or 0),
            "details": {
                **dict(operation.get("details") or {}),
                **({"parent_operation_id": operation["parent_operation_id"]}
                   if operation.get("parent_operation_id") else {}),
            },
        }

    @staticmethod
    def _owner_key(request):
        return int(request.get("chat_id") or 0), int(request.get("user_id") or 0)

    @staticmethod
    def _job_owned_by_owner(job, owner):
        payload = (job or {}).get("payload") or {}
        return (
            int(payload.get("chat_id") or 0) == int(owner[0])
            and int(payload.get("user_id") or 0) == int(owner[1])
        )

    def _job_owned_by_request(self, job, request):
        return self._job_owned_by_owner(job, self._owner_key(request))

    async def _resume_interrupted(self):
        for job_id in self.interrupted_job_ids:
            job = self.jobs.get(job_id)
            payload = (job or {}).get("payload") or {}
            operation_id = str(payload.get("operation_id") or "")
            if operation_id:
                existing = self.operations.get(operation_id)
                operation = (
                    self._operation_view(existing)
                    if existing is not None
                    else self._restore_interrupted_operation(job)
                )
                await self.host.report_operation(operation)
        self.interrupted_job_ids = []

    def _restore_interrupted_operation(self, job):
        payload = (job or {}).get("payload") or {}
        operation_id = str(payload.get("operation_id") or "")
        user_id = int(payload.get("user_id") or 0)
        chat_id = int(payload.get("chat_id") or user_id or 0)
        try:
            revision = int(payload.get("operation_revision") or 0) + 1
        except (TypeError, ValueError):
            revision = 1
        operation = {
            "operation_id": operation_id,
            "chat_id": chat_id,
            "user_id": user_id,
            "state": "interrupted",
            "stage": str((job or {}).get("state") or "interrupted"),
            "status_text": "Plex 入库中断，之前的更改会保留。",
            "control": "",
            "revision": revision,
            "details": {
                "job_id": int((job or {}).get("id") or 0),
                "stopped_at": str((job or {}).get("state") or "interrupted"),
            },
            "kind": "management",
            "cancel_event": threading.Event(),
        }
        self.operations[operation_id] = operation
        self.owner_operations[(chat_id, user_id)] = operation_id
        self.job_operation_ids[int(job["id"])] = operation_id
        return self._operation_view(operation)

    def _notify_sync(self, user_id, message, confirmation=None):
        if not user_id or self.loop is None:
            return False
        if confirmation:
            message += f"\n发送 /sync {confirmation.get('job_id')} 继续选择。"
        future = asyncio.run_coroutine_threadsafe(
            self.host.notify_user(int(user_id), str(message)),
            self.loop,
        )
        return bool(future.result(timeout=30).get("accepted"))

    @staticmethod
    def _message(text):
        return {"actions": [{"kind": "send_message", "text": str(text)}]}
