from __future__ import annotations

import asyncio
import re
from collections import Counter
from copy import deepcopy
import threading
import time
import uuid
from pathlib import PurePosixPath
from weakref import WeakValueDictionary

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.episode_markers import episode_coordinates
from telepiplex_plugin_sdk.media_files import scoped_episode
from telepiplex_plugin_sdk.media_metadata import resolve_category_route
from telepiplex_plugin_sdk.media_metadata_v2 import (
    attach_media_metadata_v2,
    scope_contains_episode,
    validate_media_metadata_v2,
)
from telepiplex_plugin_sdk.operation_cache import OperationCache
from telepiplex_plugin_sdk.operation_receipts import segment_sealed

from .caption_bridge import final_caption_result, verified_caption_batch
from .config_wizard import retired_config_reply
from .content_probe import build_metadata_probe
from .context import runtime_context
from .file_facts import build_file_facts, parse_file_evidence
from .inventory_recognition import group_inventory, inventory_query, inventory_signature
from .models import DownloadCompletedEvent, InventoryDirectories, PostDownloadResult
from .media_metadata_v2 import (
    naming_identity_from_v2,
)
from .operations import OperationCancelled, RenameOperationJournal
from .processor import process_generic_media, process_tvdb_episode, _file_result_summary
from .query_recovery import recover_metadata_probe
from .snapshot_reader import read_snapshot
from .subtitles import bundled_subtitles, restore_bundled_subtitles, frozen_caption_tree


_STORAGE_METHODS = {
    "get_file_info", "get_file_info_batch", "get_file_info_by_id", "get_file_list",
    "get_file_tree",
    "create_directory", "create_dir_recursive", "rename", "copy_file",
    "delete_single_file", "move_file", "is_directory", "get_files_from_dir",
    "move_file_detailed",
    "move_files_by_id", "replace_reviewed_video",
}


def _caption_videos(videos, metadata):
    """Filter the entire release before the first batch can write a sidecar."""
    if not metadata or metadata["identity"]["media_type"] != "series":
        return videos
    candidates = []
    counts = Counter()
    for node in videos:
        basename = PurePosixPath(node["path"]).name
        coordinate = scoped_episode(node["path"])
        if (node["name"] != basename
                or PurePosixPath(node.get("relative_path") or basename).name != basename
                or not scope_contains_episode(metadata["scope"], *coordinate)):
            continue
        candidates.append((node, coordinate))
        counts[coordinate] += 1
    return [node for node, coordinate in candidates if counts[coordinate] == 1]


def _attach_recovered_context(payload, resolved):
    # Enrichment follows the newly confirmed identity, never a previous guess.
    context = resolved.get("subtitle_context")
    if isinstance(context, dict):
        payload["subtitle_context"] = deepcopy(context)
    else:
        payload.pop("subtitle_context", None)


def _pending_range(items):
    # Only compress a complete, consecutive sequence. The detail page lists mixed files.
    coords = [episode_coordinates(item.get("name", "")) for item in items]
    if not coords or any(s is None or e is None for s, e in coords):
        return ""
    season, start = min(coords)
    end = start + len(coords) - 1
    if set(coords) != {(season, ep) for ep in range(start, end + 1)}:
        return ""
    return f"S{season:02}E{start:02}" + (f"–E{end:02}" if start != end else "")


def _caption_reply(outcome):
    result = (outcome.get("event_payload") or {}).get("caption_result") or {}
    token = result.get("results_id")
    resume = result.get("resume") if outcome.get("organized", True) and outcome.get("cleanup_complete", True) else None
    if resume and not (token == resume and len(result.get("items") or []) > 1 and outcome.get("organized")):
        return ["resume", resume]
    if token and (resume or result.get("issue_counts") or result.get("pending")
                  or result.get("retry") or result.get("status") == "partial"):
        return ["results", token]
    return []


def _caption_completion_note(outcome, *, cancelled=False):
    result = (outcome.get("event_payload") or {}).get("caption_result") or {}
    if not result:
        return ""
    lines, counts = [], []
    if retained := result.get("retained_count"):
        counts.append(f"沿用包内字幕 {retained} 份")
    if added := result.get("added_count"):
        counts.append(f"保留新字幕 {added} 份" if cancelled else f"新增字幕 {added} 份")
    if existing := result.get("existing_count"):
        counts.append(f"已有字幕 {existing} 份")
    if counts:
        lines.append(" · ".join(counts))

    # A video can appear in both retry and issue_counts. Describe it only once.
    issues = result.get("issue_counts") or {}
    pending = len(result.get("pending") or [])
    retry = len(result.get("retry") or [])
    if "caption_upgrade_required" in (result.get("warnings") or ()):
        lines.append("请在 /plugin 更新外挂字幕模块后再试。")
    elif issues or pending or retry:
        missing = max(sum(issues.values()), retry) + pending
        if set(issues) == {"target_conflict"} and not pending:
            lines.append(f"{missing} 份字幕与现有文件重名，未覆盖。")
        elif set(issues) == {"original_language_unknown"} and not pending:
            prefix = f"{missing} 个视频的" if missing > 1 else ""
            lines.append(f"{prefix}原声语言未确认，暂未查找字幕。")
        elif set(issues) == {"no_match"} and not pending:
            lines.append(f"{missing} 个视频没找到匹配字幕。")
        elif pending == missing and (episodes := _pending_range(result["pending"])):
            lines.append(f"{episodes} 尚未补字幕。")
        else:
            lines.append(f"{missing} 个视频尚未补齐字幕。")
    elif result.get("status") not in {"completed", "disabled"} and not result.get("review_count"):
        lines.append("字幕未补齐。")
    if result.get("review_count"):
        lines.append(f"{result['review_count']} 份字幕归属不明，留在原处。")
    if result.get("ignored_new_files"):
        lines.append(f"{result['ignored_new_files']} 个新增文件留在原目录。")

    if not cancelled and (reply := _caption_reply(outcome)):
        action = "继续补字幕" if reply[0] == "resume" else "查看字幕明细"
        lines.append(f"用 /caption 回复这条消息，{action}。")
    for source in result.get("attribution") or []:
        if source.get("provider") == "assrt":
            lines.append("字幕服务由 assrt.net 提供")
        elif provider := source.get("provider"):
            lines.append(f"字幕来源：{provider}")
        url = str(source.get("source_page") or "")
        if url.startswith("https://") and "\n" not in url:
            lines.append(url[:300])
    return "\n" + "\n".join(lines) if lines else ""


def _retain_caption_terminal_context(outcome, payload, operation_id):
    result = payload.get("caption_result")
    if isinstance(result, dict):
        outcome.setdefault("event_payload", {}).update({
            "operation_id": operation_id,
            "caption_result": deepcopy(result),
        })
        outcome["message"] += _caption_completion_note(outcome, cancelled=True)


_STORAGE_STAGES = {
    "get_file_info": ("conflict_validation", "正在检查目标目录是否有同名文件…"),
    "get_file_info_batch": ("conflict_validation", "正在核对文件并检查重名…"),
    "get_file_info_by_id": ("planning", "正在核对文件信息…"),
    "get_file_list": ("planning", "正在确定文件名和保存位置…"),
    "get_file_tree": ("planning", "正在读取目录和文件…"),
    "get_files_from_dir": ("planning", "正在确定文件名和保存位置…"),
    "is_directory": ("planning", "正在检查目录结构…"),
    "create_directory": ("directory_preparation", "正在准备目标目录。"),
    "create_dir_recursive": ("directory_preparation", "正在准备目标目录。"),
    "rename": ("rename", "正在重命名媒体文件。"),
    "copy_file": ("moving", "正在复制媒体文件。"),
    "move_file": ("moving", "正在移动媒体文件。"),
    "move_file_detailed": ("moving", "正在移动媒体文件。"),
    "move_files_by_id": ("moving", "正在批量移动媒体文件。"),
    "replace_reviewed_video": ("moving", "正在替换已核对的视频。"),
    "delete_single_file": ("cleanup", "正在清理已处理的源文件。"),
}
_IRREVERSIBLE_METHODS = {
    "copy_file", "move_file", "move_file_detailed", "move_files_by_id",
    "delete_single_file", "replace_reviewed_video",
}

_PROVIDER_BLOCKED = "770004"


def _metadata_callback_token(job_id: str) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"telepiplex.rename.metadata:{str(job_id)}",
    ).hex[:16]


def _inventory_completion_text(
    *,
    total: int,
    success: int,
    failed: int,
    file_counts: dict,
    partial: int = 0,
    blocked_at: str = "",
) -> str:
    if success == total and not partial and not failed and not blocked_at:
        if (
            file_counts.get("organized_files")
            and file_counts["organized_files"] == file_counts.get("media_files_total")
            and not (file_counts.get("target_conflicts") or file_counts.get("failed_files"))
        ):
            return f"已整理 {total} 部作品。"
        return _file_result_summary(file_counts) or f"已整理 {total} 部作品。"

    lines = []
    if blocked_at:
        lines.append(f"115 拒绝了请求（{_PROVIDER_BLOCKED}），整理已停止。")
        lines.append(f"受阻目录 · {blocked_at}")
    elif failed:
        lines.append(f"{failed} 部作品未能整理。")
    summary = _file_result_summary(file_counts)
    if summary:
        lines.append(summary)
    elif partial:
        lines.append(f"{partial} 部作品只整理了部分文件。")
    if blocked_at:
        if remaining := file_counts.get("unprocessed_files"):
            lines.append(f"另有 {remaining} 个文件尚未处理。")
        lines.append("待 115 恢复访问后，用 /rename 重扫。")
    elif failed and not file_counts.get("failed_files"):
        lines.append("核对文件后用 /rename 重扫。")
    return "\n".join(lines)


def _inventory_ready_text(
    *,
    root_name: str,
    ready_groups: int,
    media_files: int,
    kept_unresolved: int,
    skipped_groups: int = 0,
) -> str:
    lines = [f"{root_name or '所选目录'} · {media_files} 个媒体文件"]
    if skipped_groups:
        lines.append(f"已跳过 {skipped_groups} 部未变化的作品。")
    if kept_unresolved:
        lines.append(f"无法确认 {kept_unresolved} 个，保留在原目录。")
    if ready_groups:
        lines.append(f"将为 {ready_groups} 部作品改名并移动文件。")
    elif skipped_groups and not kept_unresolved:
        lines.append("无需更改。需要重新核对时可用 /rename all。")
    elif media_files:
        lines.append("没有可整理的作品，请核对文件名。")
    else:
        lines[0] = f"{root_name or '所选目录'} · 没有媒体文件"
    return "\n".join(lines)


def _organization_status_text(
    media_file_count: int,
    progress_phase: int = 0,
) -> str:
    if int(media_file_count) <= 1:
        return "正在整理"
    completed_cells = max(0, min(3, int(progress_phase)))
    return "正在整理\n" + "▰" * completed_cells + "▱" * (3 - completed_cells)


def _organization_report(outcome):
    files = outcome.get("file_results") or {}
    path = str(outcome.get("final_path") or "")
    text = _file_result_summary(files, path=path) if files else ""
    if not text:
        if outcome.get("organized"):
            text = f"已整理到 {path}" if path else "已整理。"
        else:
            text = outcome.get("message") or "整理未完成，请核对原目录和目标目录。"
    if outcome.get("cleanup_complete") is False and not files.get("cleanup"):
        text += "\n原目录尚未清理。"
    note = _caption_completion_note(outcome)
    return text if text.endswith(note) else text + note


def _visible_video_file_count(file_tree) -> int:
    from telepiplex_plugin_sdk.media_formats import VIDEO_EXTENSIONS
    return sum(
        1
        for item in file_tree or ()
        if isinstance(item, dict)
        and not item.get("is_dir")
        and PurePosixPath(str(item.get("name") or item.get("path") or "")).suffix.lower()
        in VIDEO_EXTENSIONS
    )


def _storage_listing_incomplete(value) -> bool:
    if not isinstance(value, dict):
        return False
    for container in (value, value.get("data")):
        if not isinstance(container, dict):
            continue
        if container.get("incomplete") is True:
            return True
        for key in ("complete", "snapshot_complete"):
            if key not in container:
                continue
            flag = container.get(key)
            if flag is False or str(flag).strip().casefold() in {
                "0", "false", "no"
            }:
                return True
    return False


def _ambiguous_host_report_error(exc: Exception) -> bool:
    return not isinstance(exc, FeatureError) or exc.code in {
        "host_unavailable", "deadline_exceeded", "invalid_response",
    }


def _ambiguous_milestone_error(exc: Exception) -> bool:
    return _ambiguous_host_report_error(exc) or (
        isinstance(exc, FeatureError) and exc.code == "internal_error"
    )


def _plain_notification(value) -> str:
    return str(value or "").replace("`", "")


def _safe_error_detail(exc: Exception) -> str:
    detail = str(getattr(exc, "message", "") or str(exc) or type(exc).__name__)
    return _plain_notification(detail).replace("\n", " ")[:300]


def _retryable_error(code: str) -> bool:
    code = str(code or "")
    return (
        code in {
            "busy",
            "capability_unavailable",
            "deadline_exceeded",
            "dependent_capability_lost",
            "host_unavailable",
            "metadata_source_unavailable",
            "notification_unavailable",
            "unavailable",
        }
        or code.endswith("_unavailable")
        or code.endswith("_timeout")
    )


class StorageProxy:
    def __init__(
        self,
        host,
        loop,
        *,
        timeout=120,
        cancel_event=None,
        on_stage=None,
        journal=None,
    ):
        self.host = host
        self.loop = loop
        self.timeout = float(timeout)
        self.cancel_event = cancel_event
        self.on_stage = on_stage
        self.journal = journal
        self._file_info_cache = {}

    def get_file_info(self, path):
        normalized = str(PurePosixPath(str(path)))
        if normalized in self._file_info_cache:
            return self._file_info_cache[normalized]
        self._raise_if_cancelled()
        self._report_stage("get_file_info", "cancel")
        value = self._storage_call("get_file_info", [normalized], {})
        self._file_info_cache[normalized] = value
        self._raise_if_cancelled()
        return value

    def get_file_info_batch(self, paths):
        normalized = []
        seen = set()
        for path in paths or []:
            value = str(PurePosixPath(str(path)))
            if value and value not in seen:
                seen.add(value)
                normalized.append(value)
        missing = [
            path for path in normalized
            if path not in self._file_info_cache
        ]
        if missing:
            self._raise_if_cancelled()
            self._report_stage("get_file_info_batch", "cancel")
            try:
                for offset in range(0, len(missing), 32):
                    chunk = missing[offset:offset + 32]
                    values = self._storage_call(
                        "get_file_info_batch",
                        [chunk],
                        {},
                    )
                    if not isinstance(values, dict):
                        raise FeatureError(
                            "invalid_response",
                            "storage file info batch must return an object",
                        )
                    if any(path not in values for path in chunk):
                        raise FeatureError(
                            "invalid_response",
                            "storage file info batch is missing requested paths",
                        )
                    for path in chunk:
                        self._file_info_cache[path] = values[path]
            except (FeatureError, AttributeError, NotImplementedError) as exc:
                if isinstance(exc, FeatureError) and exc.code not in {
                    "method_not_allowed",
                    "not_found",
                    "unimplemented",
                }:
                    raise
                for path in missing:
                    self._file_info_cache[path] = self._storage_call(
                        "get_file_info",
                        [path],
                        {},
                    )
            self._raise_if_cancelled()
        return {
            path: self._file_info_cache.get(path)
            for path in normalized
        }

    def rename_verified(self, path, name, expected_file_id):
        self._raise_if_cancelled()
        self._report_stage("rename", "cancel")
        self._raise_if_cancelled()
        target = str(PurePosixPath(path).with_name(name))
        try:
            receipt = self._storage_call("rename", [path, name], {
                "expected_file_id": expected_file_id, "return_receipt": True})
        except Exception:
            if self.journal:
                self.journal.mark_irreversible("rename_response_unconfirmed")
            raise
        finally:
            self._file_info_cache.clear()
        if not receipt:
            return False
        valid = (isinstance(receipt, dict) and receipt.get("source_id") == expected_file_id
                 and receipt.get("target_path") == target
                 and self._file_id(receipt.get("target_info")) == expected_file_id)
        if not valid:
            if self.journal:
                self.journal.mark_irreversible("rename_identity_unverified")
            return False
        self._file_info_cache[target] = receipt["target_info"]
        if self.journal:
            self.journal.record_rename(source_path=path, target_path=target, source_id=expected_file_id,
                                       target_id=self._file_id(receipt["target_info"]))
            if self.journal.can_rollback:
                self._report_stage("rename", "rollback")
        self._raise_if_cancelled()
        return True

    def __getattr__(self, method):
        if method not in _STORAGE_METHODS:
            raise AttributeError(method)

        def call(*args, **kwargs):
            self._raise_if_cancelled()
            control = "cancel"
            if method in _IRREVERSIBLE_METHODS and self.journal is not None:
                self.journal.mark_irreversible(method)
            self._report_stage(method, control)
            self._raise_if_cancelled()

            if method in {"create_directory", "create_dir_recursive"}:
                existing = self._storage_call("get_file_info", [args[0]], {})
                value = self._storage_call(method, list(args), kwargs)
                self._file_info_cache.clear()
                if not existing and value and self.journal is not None:
                    self.journal.mark_irreversible("directory_created")
                self._raise_if_cancelled()
                return value

            if method == "rename":
                source_path = str(args[0])
                source_info = self._storage_call(
                    "get_file_info", [source_path], {}
                )
                expected = kwargs.get("expected_file_id")
                if expected is not None and self._file_id(source_info) != str(expected):
                    return False
                value = self._storage_call(method, list(args), kwargs)
                self._file_info_cache.clear()
                if value is True and self.journal is not None:
                    target_path = (
                        str(PurePosixPath(source_path).parent)
                        + "/"
                        + str(args[1])
                    )
                    target_info = self._storage_call(
                        "get_file_info", [target_path], {}
                    )
                    verified = self.journal.record_rename(
                        source_path=source_path,
                        target_path=target_path,
                        source_id=self._file_id(source_info),
                        target_id=self._file_id(target_info),
                    )
                    if verified and self.journal.can_rollback:
                        self._report_stage(method, "rollback")
                self._raise_if_cancelled()
                return value

            value = self._storage_call(method, list(args), kwargs)
            if method in {
                "copy_file", "move_file", "move_file_detailed",
                "move_files_by_id", "delete_single_file", "replace_reviewed_video",
            }:
                self._file_info_cache.clear()
            self._raise_if_cancelled()
            return value

        return call

    def _storage_call(self, method, args, kwargs):
        future = asyncio.run_coroutine_threadsafe(
            self.host.call_capability(
                "storage.provider",
                method,
                {"args": args, "kwargs": kwargs},
                deadline=self.timeout,
            ),
            self.loop,
        )
        return future.result(timeout=self.timeout + 1).get("value")

    def _report_stage(self, method, control):
        if self.on_stage is None:
            return
        stage, status_text = _STORAGE_STAGES.get(
            method, ("organizing", "正在整理媒体文件。")
        )
        future = asyncio.run_coroutine_threadsafe(
            self.on_stage(stage, status_text, control, method),
            self.loop,
        )
        future.result(timeout=self.timeout + 1)

    def _raise_if_cancelled(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise OperationCancelled("rename operation cancelled")

    @staticmethod
    def _file_id(value):
        if not isinstance(value, dict):
            return ""
        return str(value.get("file_id") or value.get("fid") or "")


class InventoryStorageProxy(StorageProxy):
    """Stop this inventory's storage calls on an explicit 115 rejection."""

    blocked_code = ""
    last_error_code = ""

    def note_provider_rejection(self, code):
        if str(code) == _PROVIDER_BLOCKED:
            self.blocked_code = _PROVIDER_BLOCKED

    def _storage_call(self, method, args, kwargs):
        if self.blocked_code:
            # Directory preflight can otherwise fall back to one read per file.
            raise FeatureError(self.blocked_code, "115 已拒绝本次整理请求")
        try:
            return super()._storage_call(method, args, kwargs)
        except FeatureError as exc:
            self.last_error_code = exc.code
            self.note_provider_rejection(exc.code)
            raise


class RenameFeature:
    def __init__(self, *, config: dict, host, jobs=None):
        self.config = config
        self.host = host
        self.jobs = jobs
        self.runtime = None
        self.owner_operations = {}
        self.operations = OperationCache(on_evict=self._forget_owner)
        self.inventory_sessions = {}
        # A waiter holds its own strong reference, including during lock handoff.
        self._finish_locks = WeakValueDictionary()

    def _forget_owner(self, operation_id, operation):
        owner = self._owner_key(operation)
        if self.owner_operations.get(owner) == operation_id:
            self.owner_operations.pop(owner)

    def bind_runtime(self, runtime):
        self.runtime = runtime
        if self.jobs:
            for job in self.jobs.resumable():
                runtime.spawn(
                    self._resume_durable_job(job),
                    task_id=f"rename-resume-{job['job_id']}",
                )

    async def _resume_durable_job(self, job):
        try:
            outcome = job.get("result") or {}
            event_payload = outcome.get("event_payload") or {}
            operation_id = str(event_payload.get("operation_id") or "")
            snapshot_reader = getattr(
                self.host,
                "get_operation_snapshot",
                None,
            )
            if operation_id and callable(snapshot_reader):
                try:
                    snapshot = await snapshot_reader(
                        operation_id,
                        deadline=10,
                    )
                except FeatureError as exc:
                    if exc.code == "not_found":
                        orphaned = {
                            **outcome,
                            "error_code": "orphaned_operation",
                            "message": "Host 中不存在对应协调任务；未恢复文件操作。",
                        }
                        if self.jobs:
                            self.jobs.update(
                                job["job_id"],
                                "orphaned_operation",
                                orphaned,
                            )
                        return
                    raise
                state = str((snapshot or {}).get("state") or "")
                owner = str(
                    (snapshot or {}).get("owner_plugin_id") or ""
                )
                if state in {
                    "completed", "cancelled", "failed", "rolled_back",
                    "partially_rolled_back", "interrupted",
                }:
                    # A previous run may have committed the final report and
                    # lost the seal response. Only replay that exact receipt.
                    report = outcome.get("terminal_operation_report") or {}
                    segment = snapshot.get("active_segment")
                    if (
                        job.get("state") == "processed"
                        and owner == "rename"
                        and operation_id == snapshot.get("operation_id") == report.get("operation_id")
                        and state == report.get("state")
                        and snapshot.get("revision") == report.get("revision")
                        and (segment is None or (
                            segment.get("owner_plugin_id") == "rename"
                            and segment.get("role") == "rename"
                            and segment.get("business_revision") == report.get("revision")
                        ))
                    ):
                        await self._finish_operation(job["job_id"], outcome, operation_id)
                        return
                    cancelled = {
                        **outcome,
                        "error_code": "external_operation_terminal",
                        "host_operation_state": state,
                        "message": "Host 协调任务已结束；未恢复文件操作。",
                    }
                    if self.jobs:
                        self.jobs.update(
                            job["job_id"],
                            "external_cancelled",
                            cancelled,
                        )
                    return
                latest_handoff = (snapshot or {}).get("latest_handoff") or {}
                accepted_rename_handoff = bool(
                    latest_handoff.get("target_plugin_id") == "rename"
                    and latest_handoff.get("state") in {
                        "accepted", "completed", "delivered",
                    }
                )
                if owner != "rename" and not accepted_rename_handoff:
                    rejected = {
                        **outcome,
                        "error_code": "handoff_not_accepted",
                        "message": "Rename 尚未取得协调任务所有权；未恢复文件操作。",
                    }
                    if self.jobs:
                        self.jobs.update(
                            job["job_id"],
                            "handoff_not_accepted",
                            rejected,
                        )
                    return
            if (
                outcome.get("inventory_batch_id")
                or event_payload.get("_inventory_batch_id")
            ):
                outcome["message"] = (
                    "模块重启，整理已中断。"
                    "请发送 /rename 重新扫描。"
                )
                if self.jobs:
                    self.jobs.update(job["job_id"], "failed", outcome)
                return
            if job.get("state") == "awaiting_metadata":
                await self._restore_metadata_confirmation(
                    job["job_id"],
                    outcome,
                )
                return
            if job.get("state") == "resolving_metadata":
                payload = dict(outcome.get("event_payload") or {})
                operation_id = str(payload.get("operation_id") or "")
                if operation_id not in self.operations:
                    await self._accept_event_operation(payload, job["job_id"])
                owner = (
                    int(payload.get("chat_id") or payload.get("user_id") or 0),
                    int(payload.get("user_id") or 0),
                )
                self._spawn_metadata_confirmation(
                    job["job_id"],
                    outcome,
                    owner,
                    operation_id,
                )
                return
            if job.get("state") == "ready_metadata":
                payload = outcome.get("event_payload") or {}
                operation = await self._accept_event_operation(
                    payload,
                    job["job_id"],
                )
                self._spawn_organization(
                    job["job_id"],
                    payload,
                    operation["operation_id"] if operation else "",
                )
                return
            operation_id = str(event_payload.get("operation_id") or "")
            if job.get("state") == "published":
                await self._complete_published_job(job["job_id"], outcome)
                return
            if (
                job.get("state") == "processed"
                and not isinstance(
                    outcome.get("terminal_operation_report"), dict
                )
            ):
                await self._finish_operation(
                    job["job_id"], outcome, operation_id
                )
                return
            if (
                operation_id
                and not outcome.get("handoff_operation")
                and operation_id not in self.operations
                and not outcome.get("terminal_operation_report")
            ):
                await self._accept_event_operation(
                    event_payload, job["job_id"]
                )
            await self._finish_operation(
                job["job_id"], outcome, operation_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger = runtime_context.logger
            if logger:
                logger.warning(
                    "durable_job_resume_deferred "
                    f"job_id={job.get('job_id') or ''} "
                    f"error_code={getattr(exc, 'code', type(exc).__name__)} "
                    f"error_type={type(exc).__name__}"
                )

    async def command(self, request: dict) -> dict:
        command = str(request.get("command") or "")
        if command == "rename":
            return self._inventory_menu(request)
        if command != "rename_config":
            raise FeatureError("not_found", "unknown rename command")
        return retired_config_reply()

    async def callback(self, request: dict) -> dict:
        payload = str(request.get("payload") or "")
        if payload.startswith("replace:"):
            from .library_review import answer_prompt
            return answer_prompt(self, request, payload)
        if payload.startswith("inventory:"):
            return await self._inventory_callback(request, payload)
        if payload.startswith("metadata:"):
            return await self._metadata_callback(request, payload)
        if payload.startswith("config:"):
            return retired_config_reply()
        raise FeatureError("invalid_callback", "rename callback is invalid")

    def _inventory_roots(self) -> list[dict]:
        from .inventory_roots import inventory_roots
        return inventory_roots(self.config)

    def _inventory_menu(self, request: dict) -> dict:
        args = request.get("args") or []
        if args and args != ["all"]:
            return {
                "actions": [{"kind": "send_message", "text": "发送 /rename 选目录，或用 /rename all 重新核对全部作品。"}],
            }
        roots = self._inventory_roots()
        if not roots:
            return {
                "actions": [{
                    "kind": "send_message",
                    "text": "没有可扫描的目录。请在 /config 的“115 目录与用途”中设置分类目录或额外扫描目录。",
                }],
            }
        operation = self._new_operation(
            request,
            state="awaiting_input",
            stage="inventory_root_selection",
            status_text="选择 115 目录。先扫描，确认后整理。",
            control="exit",
            kind="inventory",
        )
        owner = self._owner_key(request)
        self.inventory_sessions[owner] = {
            "stage": "root_selection",
            "recheck_all": args == ["all"],
            "roots": roots,
            "operation_id": operation["operation_id"],
        }
        keyboard = [[{
            "text": root["name"],
            "callback_data": f"rename:inventory:root:{index}",
        }] for index, root in enumerate(roots)]
        keyboard.append([{
            "text": "退出",
            "callback_data": "rename:inventory:cancel",
        }])
        return {
            "actions": [{
                "kind": "send_message",
                "text": "选择 115 目录。先扫描，确认后整理。",
                "data": {"keyboard": keyboard},
            }],
            "session": {"state": "open"},
            "operation": operation,
        }

    async def _inventory_callback(
        self, request: dict, payload: str
    ) -> dict:
        owner = self._owner_key(request)
        session = self.inventory_sessions.get(owner)
        if not session:
            raise FeatureError(
                "invalid_state", "rename inventory session is no longer active"
            )
        operation_id = str(session.get("operation_id") or "")
        if payload == "inventory:cancel":
            operation = self.operations.get(operation_id) or {}
            cancel_event = operation.get("cancel_event")
            if cancel_event is not None:
                cancel_event.set()
            task = operation.get("task")
            if (
                task is not None
                and hasattr(task, "cancel")
                and not task.done()
                and not operation.get("thread_started")
            ):
                task.cancel()
            current_job_id = str(session.get("current_job_id") or "")
            current_job = (
                self.jobs.get(current_job_id)
                if self.jobs and current_job_id
                else None
            )
            if current_job and current_job.get("state") in {
                "awaiting_metadata", "ready_metadata", "processing"
            }:
                outcome = dict(current_job.get("result") or {})
                outcome["message"] = "已退出媒体整理。"
                self.jobs.update(current_job_id, "cancelled", outcome)
            self.inventory_sessions.pop(owner, None)
            terminal = self._advance_operation(
                operation_id,
                state="cancelled",
                stage="inventory_cancelled",
                status_text="已退出扫描。",
                control="",
            )
            return {
                "actions": [{
                    "kind": "edit_message",
                    "text": "已退出扫描。",
                }],
                "session": {"state": "close"},
                "operation": terminal,
            }
        if payload.startswith("inventory:root:"):
            if session.get("stage") != "root_selection":
                raise FeatureError(
                    "invalid_state", "rename inventory root is already selected"
                )
            try:
                root = session["roots"][int(payload.rsplit(":", 1)[1])]
            except (ValueError, IndexError):
                raise FeatureError(
                    "invalid_callback", "rename inventory root is invalid"
                ) from None
            session.update({
                "stage": "scanning",
                "root": dict(root),
            })
            operation = self.operations[operation_id]
            operation["cancel_event"] = threading.Event()
            view = self._advance_operation(
                operation_id,
                state="running",
                stage="inventory_scan",
                status_text="正在扫描 115 目录…",
                control="cancel",
            )
            task = self.runtime.spawn(
                self._scan_inventory(owner, operation_id),
                task_id=f"rename-inventory-scan-{operation_id}",
            )
            operation["task"] = task
            return {
                "actions": [{
                    "kind": "edit_message",
                    "text": view["status_text"],
                }],
                "session": {"state": "open"},
                "operation": view,
            }
        if payload == "inventory:confirm":
            if session.get("stage") != "confirmation":
                raise FeatureError(
                    "invalid_state", "rename inventory is not ready to start"
                )
            pending = list(session.get("pending") or [])
            if not pending:
                raise FeatureError(
                    "invalid_state", "rename inventory has no pending media"
                )
            session.update({
                "stage": "batch",
                "index": 0,
                "success": 0,
                "partial": 0,
                "failed": 0,
            })
            view = self._advance_operation(
                operation_id,
                state="running",
                stage="inventory_batch",
                status_text=f"正在整理作品 0/{len(pending)}",
                control="cancel",
                details={
                    "total": len(pending),
                    "completed": 0,
                    "success": 0,
                    "partial": 0,
                    "failed": 0,
                },
            )
            task = self.runtime.spawn(
                self._run_inventory_batch(owner, operation_id),
                task_id=f"rename-inventory-batch-{operation_id}",
            )
            self.operations[operation_id]["task"] = task
            return {
                "actions": [{
                    "kind": "edit_message",
                    "text": view["status_text"],
                }],
                "session": {"state": "open"},
                "operation": view,
            }
        raise FeatureError(
            "invalid_callback", "rename inventory action is invalid"
        )

    async def _storage_value(self, method: str, *args, **kwargs):
        response = await self.host.call_capability(
            "storage.provider",
            method,
            {"args": list(args), "kwargs": kwargs},
            deadline=float(self.config.get("storage_timeout") or 120),
        )
        return response.get("value") if isinstance(response, dict) else None

    async def rename_capability(self, request: dict) -> dict:
        if request.get("method") == "preview_library":
            from .library_review import preview
            return await preview(self, request)
        from .caption_bridge import capability
        return await capability(self, request)

    @staticmethod
    def _storage_items(value) -> list[dict]:
        if isinstance(value, list):
            return [dict(item) for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            for candidate in (
                value.get("data"), value.get("list"), value.get("items")
            ):
                if isinstance(candidate, list):
                    return [
                        dict(item) for item in candidate
                        if isinstance(item, dict)
                    ]
                if isinstance(candidate, dict) and isinstance(
                    candidate.get("list"), list
                ):
                    return [
                        dict(item) for item in candidate["list"]
                        if isinstance(item, dict)
                    ]
        return []

    @staticmethod
    def _inventory_item_name(item: dict) -> str:
        return str(
            item.get("name") or item.get("file_name")
            or item.get("fn") or item.get("n") or ""
        ).strip()

    @staticmethod
    def _inventory_item_is_dir(item: dict) -> bool:
        if "is_dir" in item:
            return bool(item.get("is_dir"))
        if "file_category" in item:
            return str(item.get("file_category")) == "0"
        if "fc" in item:
            return str(item.get("fc")) != "1"
        return False

    @staticmethod
    def _inventory_item_id(item: dict) -> str:
        return next((str(item[key]).strip() for key in ("file_id", "fid", "cid", "id") if key in item and item[key] is not None and not isinstance(item[key], bool) and str(item[key]).strip()), "")

    @staticmethod
    def _inventory_item_size(item: dict):
        return (
            item.get("size") or item.get("fs")
            or item.get("size_byte") or 0
        )

    @staticmethod
    def _inventory_group_source_path(root_path: str, group_tree: list[dict]) -> str:
        parents = [
            PurePosixPath(str(node.get("path") or "")).parent
            for node in group_tree
            if str(node.get("path") or "").strip()
        ]
        if not parents:
            return root_path
        common_parts = list(parents[0].parts)
        for parent in parents[1:]:
            matching_parts = []
            for left, right in zip(common_parts, parent.parts):
                if left != right:
                    break
                matching_parts.append(left)
            common_parts = matching_parts
            if not common_parts:
                return root_path
        common = str(PurePosixPath(*common_parts))
        root = PurePosixPath(root_path)
        candidate = PurePosixPath(common)
        if candidate != root and root not in candidate.parents:
            return root_path
        return common

    async def _inventory_directory_items(self, parent_id: str) -> list[dict]:
        from .directory_listing import DirectoryListingError, parse_directory_page

        page_size = 1000
        offset = 0
        items = []
        seen_ids = set()
        expected_count = None
        promised_more = False
        for _page in range(100):
            response = await self._storage_value(
                "get_file_list",
                {
                    "cid": str(parent_id),
                    "offset": offset,
                    "limit": page_size,
                    "show_dir": 1,
                },
            )
            if _storage_listing_incomplete(response):
                raise FeatureError(
                    "inventory_tree_incomplete",
                    "storage reported an incomplete inventory page",
                )
            try:
                page = parse_directory_page(response, offset=offset)
            except DirectoryListingError as exc:
                raise FeatureError("inventory_tree_incomplete", str(exc)) from exc
            # Keep inventory-specific completeness flags on every validated
            # wrapper; entries themselves are not listing wrappers.
            wrappers = [response]
            while wrappers:
                wrapper = wrappers.pop()
                if not isinstance(wrapper, dict):
                    continue
                if _storage_listing_incomplete(wrapper):
                    raise FeatureError("inventory_tree_incomplete", "storage reported an incomplete inventory page")
                wrappers.extend(wrapper[key] for key in ("list", "data")
                                if isinstance(wrapper.get(key), dict))
            if promised_more and not page.items:
                raise FeatureError("inventory_tree_incomplete", "storage inventory continuation returned no records")
            if page.count is not None:
                if expected_count is not None and page.count != expected_count:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory changed during scan")
                expected_count = page.count
            for item in page.items:
                raw_id = next((item[key] for key in ("file_id", "fid", "cid", "id")
                    if key in item and item[key] is not None
                    and str(item[key]).strip()), None)
                if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                    raise FeatureError("inventory_tree_incomplete", "storage inventory node has no stable identity")
                provider_id = self._inventory_item_id(item)
                if provider_id != str(raw_id).strip():
                    raise FeatureError("inventory_tree_incomplete", "storage inventory node identity changed")
                if provider_id in seen_ids:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory repeats an object")
                seen_ids.add(provider_id)
            items.extend(page.items)
            if expected_count is not None and len(items) > expected_count:
                raise FeatureError("inventory_tree_incomplete", "storage inventory exceeds declared count")
            if expected_count is not None and len(items) == expected_count and page.has_more is True:
                raise FeatureError("inventory_tree_incomplete", "storage inventory continuation contradicts declared count")
            if (not page.items or page.has_more is False
                    or (expected_count is not None and len(items) == expected_count)):
                if expected_count is not None and len(items) != expected_count:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory ended before declared count")
                return items
            # Without a declared count or terminal flag, prove the empty tail.
            offset += len(page.items)
            promised_more = page.has_more is True
        raise FeatureError("inventory_tree_incomplete", "storage inventory exceeds bounded page count")

    async def _inventory_file_tree(
        self,
        child: dict,
        source_path: str,
        max_nodes: int | None = None,
        progress=None,
    ) -> list[dict]:
        root_id = self._inventory_item_id(child)
        if not root_id:
            raise FeatureError(
                "inventory_tree_incomplete",
                f"inventory folder has no file identity: {source_path}",
            )
        tree = []
        stack = [(root_id, "")]
        visited_directories = set()
        while stack:
            parent_id, prefix = stack.pop()
            if parent_id in visited_directories:
                raise FeatureError(
                    "inventory_tree_incomplete",
                    f"inventory folder cycle detected: {source_path}",
                )
            visited_directories.add(parent_id)
            descendants = await self._inventory_directory_items(parent_id)
            nested_directories = []
            for item in descendants:
                name = self._inventory_item_name(item)
                if not name:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory node has no name")
                if name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory node has an invalid name")
                relative_path = f"{prefix}/{name}".strip("/")
                is_dir = self._inventory_item_is_dir(item)
                file_id = self._inventory_item_id(item)
                if not file_id:
                    raise FeatureError("inventory_tree_incomplete", "storage inventory node has no stable identity")
                tree.append({
                    **item,
                    "name": name,
                    "relative_path": relative_path,
                    "path": f"{source_path.rstrip('/')}/{relative_path}",
                    "is_dir": is_dir,
                    "file_id": file_id,
                    "size": self._inventory_item_size(item),
                })
                if max_nodes is not None and len(tree) > max_nodes:
                    raise FeatureError("inventory_too_large", f"library scan exceeds {max_nodes} entries; select a narrower library path")
                if is_dir:
                    if not file_id:
                        raise FeatureError(
                            "inventory_tree_incomplete",
                            f"inventory subfolder has no file identity: "
                            f"{source_path}/{relative_path}",
                        )
                    nested_directories.append((file_id, relative_path))
            stack.extend(reversed(nested_directories))
            if progress:
                progress(len(visited_directories), len(tree))
        return tree

    @classmethod
    def _inventory_plan(
        cls, file_tree, root_path, root_id, snapshot_id, cancel_event, *, jobs=None, recheck_all=False,
    ):
        """Build a preview from the private scan tree without touching live sessions."""
        by_id, by_path = {}, {}
        directory_ids, nonempty = {}, set()
        for node in file_tree:
            node.update(snapshot_id=snapshot_id, snapshot_complete=True, provider="inventory")
            path = str(node.get("path") or "")
            nonempty.add(path.rpartition("/")[0])
            if node.get("is_dir"):
                directory_ids[path] = cls._inventory_item_id(node)
                continue
            if source_id := cls._inventory_item_id(node):
                by_id[source_id] = node
            by_path[path] = node

        inventory = group_inventory(file_tree, root_path, snapshot_id)
        nodes = {fact.source_id: by_id.get(fact.source_id) or by_path.get(fact.absolute_path)
                 for fact in inventory.media}
        pending = []
        unresolved = 0
        completed = jobs.completed_inventory(root_id) if jobs else {}
        skipped_groups = skipped_files = 0
        parent_groups = Counter()
        for group in inventory.groups:
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelled("rename operation cancelled")
            members = [nodes[key] for key in group.source_ids if nodes[key] is not None]
            parent_groups.update({node["path"].rpartition("/")[0] for node in members if node.get("path")})
            if group.status != "ready" or not members or len(members) != len(group.source_ids):
                unresolved += len(group.source_ids)
                continue
            previous_job = completed.get(inventory_signature(members)) if completed else None
            if previous_job and not recheck_all:
                skipped_groups += 1
                skipped_files += len(members)
                continue
            group_tree = [dict(node) for node in members]
            pending.append({
                # A move can reveal a year and change group_id. Reopen the actual receipt on recheck.
                "job_id": previous_job or f"inventory:file-first-v1:{group.group_id.removeprefix('group:')}",
                "source_path": cls._inventory_group_source_path(root_path, group_tree),
                "resource_name": group.query_candidates[0] if group.query_candidates else group.title_key,
                "inventory_year": next(iter(group.year_hints), None),
                "file_tree": group_tree,
                "source_file_id": root_id,
                "snapshot_id": snapshot_id,
                "group_id": group.group_id,
                "source_ids": list(group.source_ids),
            })
        return {
            "pending": pending, "snapshot_id": snapshot_id, "snapshot_complete": True,
            "snapshot_file_count": len(inventory.facts), "media_files_total": len(inventory.media),
            "kept_unresolved": unresolved,
            "skipped_groups": skipped_groups, "skipped_files": skipped_files,
            "directories": InventoryDirectories(
                empty_ids={path: key for path, key in directory_ids.items() if key and path not in nonempty},
                shared=frozenset(path for path, groups in parent_groups.items() if groups > 1),
            ),
        }

    async def _scan_inventory(self, owner, operation_id):
        session = self.inventory_sessions.get(owner) or {}
        root = session.get("root") or {}
        counts = {"pending": 0, "completed": 0}
        try:
            root_info = await self._storage_value(
                "get_file_info", root.get("path")
            )
            root_id = str(
                (root_info or {}).get("file_id")
                or (root_info or {}).get("cid")
                or (root_info or {}).get("fid")
                or ""
            ).strip()
            if not root_id:
                raise FeatureError(
                    "storage_unavailable", "inventory root has no file identity"
                )
            root_path = str(root.get("path") or "").rstrip("/")
            snapshot_id = f"inventory:{uuid.uuid4()}"
            file_tree = await self._inventory_file_tree(
                {"file_id": root_id},
                root_path,
            )
            self._raise_if_cancelled(operation_id)
            plan = await asyncio.to_thread(
                self._inventory_plan, file_tree, root_path, root_id, snapshot_id,
                self.operations[operation_id].get("cancel_event"),
                jobs=self.jobs if root.get("source_kind") == "category" else None,
                recheck_all=session.get("recheck_all", False),
            )
            self._raise_if_cancelled(operation_id)
            if self.inventory_sessions.get(owner) is not session:
                raise OperationCancelled("inventory session replaced")
            counts["pending"] = len(plan["pending"])
            if plan["skipped_groups"]:
                counts.update(skipped=plan["skipped_groups"], skipped_files=plan["skipped_files"])
            text = _inventory_ready_text(
                root_name=str(root.get("name") or "所选目录"),
                ready_groups=counts["pending"],
                media_files=plan["media_files_total"],
                kept_unresolved=plan["kept_unresolved"],
                skipped_groups=plan["skipped_groups"],
            )
            if plan["skipped_files"] and plan["skipped_files"] == plan["media_files_total"]:
                self.inventory_sessions.pop(owner, None)
                await self._report_if_active(
                    operation_id, state="completed", stage="completed", status_text=text,
                    control="", details={"counts": counts},
                )
                return
            session.update(plan, stage="confirmation", counts=counts)
            keyboard = []
            if counts["pending"]:
                keyboard.append([{
                    "text": f"开始整理（{counts['pending']} 部）",
                    "callback_data": "rename:inventory:confirm",
                }])
            keyboard.append([{
                "text": "取消",
                "callback_data": "rename:inventory:cancel",
            }])
            await self._report_if_active(
                operation_id,
                state="awaiting_input",
                stage="inventory_confirmation",
                status_text=text,
                control="exit",
                details={"keyboard": keyboard, "counts": counts},
            )
        except (asyncio.CancelledError, OperationCancelled):
            if self.inventory_sessions.get(owner) is session:
                self.inventory_sessions.pop(owner)
            await self._report_if_active(
                operation_id,
                state="cancelled",
                stage="inventory_scan",
                status_text="扫描已取消。",
                control="",
                details={"counts": counts},
            )
        except Exception as exc:
            if self.inventory_sessions.get(owner) is session:
                self.inventory_sessions.pop(owner)
            blocked = getattr(exc, "code", "") == _PROVIDER_BLOCKED
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="inventory_scan",
                status_text=(
                    f"115 拒绝了目录读取请求（{_PROVIDER_BLOCKED}），扫描已停止。请在访问恢复后用 /rename 重扫。"
                    if blocked else "扫描失败。请检查 115 授权和目录访问权限，再发送 /rename。"
                ),
                control="",
                details={"counts": counts},
            )

    def _inventory_item_payload(
        self, owner, operation_id: str, session: dict, item: dict
    ) -> dict:
        root = session.get("root") or {}
        return {
            "job_id": str(item.get("job_id") or ""),
            "chat_id": int(owner[0]),
            "user_id": int(owner[1]),
            "provider": "inventory",
            "source_path": str(item.get("source_path") or ""),
            "selected_path": (
                str(root.get("path") or "")
                if root.get("source_kind") == "category"
                else ""
            ),
            "download_root": str(item.get("source_path") or ""),
            "final_path": str(item.get("source_path") or ""),
            "resource_name": str(item.get("resource_name") or ""),
            "inventory_year": item.get("inventory_year"),
            "file_tree": list(item.get("file_tree") or []),
            "snapshot_id": str(item.get("snapshot_id") or ""),
            "snapshot_complete": True,
            "pipeline_version": "file-first-v1",
            "source_ids": list(item.get("source_ids") or []),
            "operation_id": operation_id,
            "operation_revision": int(
                (self.operations.get(operation_id) or {}).get("revision") or 0
            ),
            "_inventory_batch_id": operation_id,
            "_inventory_index": int(session.get("index") or 0),
            "_inventory_source_kind": str(root.get("source_kind") or ""),
            "_inventory_root_id": item.get("source_file_id") if root.get("source_kind") == "category" else None,
        }

    async def _run_inventory_batch(self, owner, operation_id: str) -> None:
        session = self.inventory_sessions.get(owner)
        if not session or session.get("operation_id") != operation_id:
            return
        pending = list(session.get("pending") or [])
        blocked_at = ""
        try:
            while int(session.get("index") or 0) < len(pending):
                self._raise_if_cancelled(operation_id)
                index = int(session.get("index") or 0)
                item = pending[index]
                job_id = str(item.get("job_id") or "")
                job = self.jobs.get(job_id) if self.jobs else None
                if job and job.get("state") == "awaiting_metadata":
                    session["stage"] = "awaiting_metadata"
                    return
                if job and job.get("state") == "ready_metadata":
                    payload = dict(
                        (job.get("result") or {}).get("event_payload") or {}
                    )
                else:
                    if self.jobs and not self.jobs.claim_retryable(
                        job_id,
                        reopen_completed=True,
                    ):
                        session["failed"] = int(session.get("failed") or 0) + 1
                        session["index"] = index + 1
                        continue
                    payload = self._inventory_item_payload(
                        owner, operation_id, session, item
                    )
                session["stage"] = "batch"
                session["current_job_id"] = job_id
                await self._report_if_active(
                    operation_id,
                    state="running",
                    stage="inventory_batch",
                    status_text=f"整理中 · {index + 1}/{len(pending)} 部",
                    control="cancel",
                    details={
                        "total": len(pending),
                        "completed": index,
                        "success": int(session.get("success") or 0),
                        "partial": int(session.get("partial") or 0),
                        "failed": int(session.get("failed") or 0),
                    },
                )
                await self._run_organization(job_id, payload, operation_id)
                current = self.jobs.get(job_id) if self.jobs else None
                if current and current.get("state") == "awaiting_metadata":
                    session["stage"] = "awaiting_metadata"
                    return
                result = (current or {}).get("result") or {}
                file_results = (
                    result.get("file_results")
                    if isinstance(result.get("file_results"), dict)
                    else {}
                )
                aggregate = session.setdefault("file_results", {})
                for counter in (
                    "media_files_total",
                    "organized_files",
                    "canonical_no_ops",
                    "kept_unresolved",
                    "target_conflicts",
                    "failed_files",
                    "verified_work_groups",
                ):
                    aggregate[counter] = int(aggregate.get(counter) or 0) + int(
                        file_results.get(counter) or 0
                    )
                if not file_results:
                    # Storage preflight can fail before a per-file receipt exists.
                    count = len(item.get("source_ids") or [])
                    counter = "failed_files" if result.get("storage_error_code") else "kept_unresolved"
                    aggregate["media_files_total"] = int(
                        aggregate.get("media_files_total") or 0
                    ) + count
                    aggregate[counter] = int(aggregate.get(counter) or 0) + count
                if (
                    current
                    and current.get("state") == "partial_completed"
                    and result.get("organized")
                ):
                    session["partial"] = int(session.get("partial") or 0) + 1
                elif current and current.get("state") == "completed" and result.get(
                    "organized"
                ):
                    session["success"] = int(session.get("success") or 0) + 1
                else:
                    session["failed"] = int(session.get("failed") or 0) + 1
                session["index"] = index + 1
                if result.get("storage_error_code") == _PROVIDER_BLOCKED:
                    blocked_at = next((
                        str(PurePosixPath(row["source_path"]).parent)
                        for row in file_results.get("files") or ()
                        if row.get("state") == "failed" and row.get("source_path")
                    ), item.get("source_path") or item.get("resource_name") or "所选目录")
                    break
            session["stage"] = "completed"
            total = len(pending)
            success = int(session.get("success") or 0)
            partial = int(session.get("partial") or 0)
            failed = int(session.get("failed") or 0)
            file_counts = {
                key: int(
                    (session.get("file_results") or {}).get(key) or 0
                )
                for key in (
                    "media_files_total",
                    "organized_files",
                    "canonical_no_ops",
                    "kept_unresolved",
                    "target_conflicts",
                    "failed_files",
                    "verified_work_groups",
                )
            }
            # Groups rejected at scan time never pass through the executor.
            skipped = int(session.get("kept_unresolved") or 0)
            file_counts["kept_unresolved"] += skipped
            file_counts["media_files_total"] += skipped
            unchanged = session.get("skipped_files", 0)
            file_counts["canonical_no_ops"] += unchanged
            file_counts["media_files_total"] += unchanged
            file_counts["verified_work_groups"] = success + partial
            processed = int(session.get("index") or 0)
            if blocked_at:
                unprocessed = sum(len(group.get("source_ids") or []) for group in pending[processed:])
                file_counts["unprocessed_files"] = unprocessed
                file_counts["media_files_total"] += unprocessed
            text = _inventory_completion_text(
                total=total,
                success=success,
                failed=failed,
                file_counts=file_counts,
                partial=partial,
                blocked_at=blocked_at,
            )
            complete = bool(
                not blocked_at
                and success + partial == total
                and failed == 0
                and file_counts["target_conflicts"] == 0
                and file_counts["failed_files"] == 0
            )
            partial_completed = bool(complete and partial > 0)
            await self._report_if_active(
                operation_id,
                state="completed" if complete else "failed",
                stage=(
                    "partial_completed"
                    if partial_completed
                    else "completed" if complete else "inventory_batch"
                ),
                status_text=text,
                control="",
                details={
                    "total": total,
                    "completed": processed,
                    **({"skipped": session["skipped_groups"]} if unchanged else {}),
                    **({"provider_code": _PROVIDER_BLOCKED, "unprocessed": total - processed}
                       if blocked_at else {}),
                    "success": success,
                    "partial": partial,
                    "failed": failed,
                    "completion_kind": (
                        "partial_completed"
                        if partial_completed
                        else "completed" if complete else "failed"
                    ),
                    "file_results": file_counts,
                },
            )
            self.inventory_sessions.pop(owner, None)
        except (asyncio.CancelledError, OperationCancelled):
            self.inventory_sessions.pop(owner, None)
            await self._report_if_active(
                operation_id,
                state="cancelled",
                stage="inventory_batch",
                status_text="整理已停止，已完成的改动保留。",
                control="",
            )
        except Exception as exc:
            self.inventory_sessions.pop(owner, None)
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="inventory_batch",
                status_text="整理中断。请先核对目录中的文件，再发送 /rename 重新扫描。",
                control="",
                details={"manual_check_required": True},
            )

    async def _metadata_callback(self, request: dict, payload: str) -> dict:
        try:
            selector, raw_index = payload.removeprefix("metadata:").rsplit(
                ":", 1
            )
            if not selector:
                raise ValueError
            index = int(raw_index)
        except (TypeError, ValueError):
            raise FeatureError(
                "invalid_callback",
                "rename metadata candidate is invalid",
            ) from None
        job = (
            self.jobs.find_awaiting_metadata(selector)
            if self.jobs else None
        )
        if not job or job.get("state") != "awaiting_metadata":
            raise FeatureError(
                "invalid_state",
                "rename metadata confirmation is no longer active",
            )
        job_id = str(job.get("job_id") or "")
        outcome = job.get("result") or {}
        candidates = outcome.get("candidates") or []
        try:
            candidate = candidates[index]
        except (TypeError, IndexError):
            raise FeatureError(
                "invalid_callback",
                "rename metadata candidate is invalid",
            ) from None
        event_payload = dict(outcome.get("event_payload") or {})
        operation_id = str(event_payload.get("operation_id") or "")
        operation = self.operations.get(operation_id)
        if operation is None:
            operation = await self._accept_event_operation(
                event_payload,
                job_id,
            )
        owner = self._owner_key(request)
        if operation and owner != (
            operation["chat_id"],
            operation["user_id"],
        ):
            raise FeatureError(
                "forbidden",
                "rename metadata confirmation belongs to another user",
            )
        is_inventory = bool(
            event_payload.get("_inventory_batch_id") == operation_id
        )
        if is_inventory:
            session = self.inventory_sessions.get(owner)
            if (
                not session
                or session.get("operation_id") != operation_id
                or session.get("current_job_id") != job_id
            ):
                raise FeatureError(
                    "invalid_state", "rename inventory batch is no longer active"
                )
        resolving = {
            **outcome,
            "selected_candidate_ref": candidate.get("ref") or "",
            "selected_candidate_index": index,
        }
        if self.jobs:
            self.jobs.update(job_id, "resolving_metadata", resolving)
        running = await self._report_if_active(
            operation_id,
            state="running",
            stage="metadata_resolution",
            status_text="正在核对作品信息…",
            control="cancel",
            details={},
        )
        self._spawn_metadata_confirmation(
            job_id,
            resolving,
            owner,
            operation_id,
        )
        return {
            "actions": [],
            "session": {"state": "close"},
            "operation": running,
        }

    def _spawn_metadata_confirmation(
        self,
        job_id: str,
        outcome: dict,
        owner: tuple[int, int],
        operation_id: str,
    ):
        task_id = f"rename-metadata-{job_id}"
        task = self.runtime.spawn(
            self._complete_metadata_confirmation(
                job_id,
                dict(outcome),
                owner,
                operation_id,
            ),
            task_id=task_id,
        )
        if operation_id in self.operations:
            self.operations[operation_id].update({
                "task": task,
                "task_id": task_id,
                "job_id": job_id,
            })
        return task

    async def _complete_metadata_confirmation(
        self,
        job_id: str,
        outcome: dict,
        owner: tuple[int, int],
        operation_id: str,
    ) -> None:
        event_payload = dict(outcome.get("event_payload") or {})
        selected_ref = str(outcome.get("selected_candidate_ref") or "")
        selected_index = int(outcome.get("selected_candidate_index") or 0)
        is_inventory = bool(
            event_payload.get("_inventory_batch_id") == operation_id
        )
        try:
            self._raise_if_cancelled(operation_id)
            resolved = await self.host.call_capability(
                "media.search",
                "confirm_metadata",
                {
                    "resolution_id": outcome.get("resolution_id") or "",
                    "query": outcome.get("query") or "",
                    "probe": outcome.get("probe") or {},
                    "candidate_ref": selected_ref,
                },
                deadline=float(self.config.get("metadata_timeout") or 120),
                idempotency_key=f"{job_id}:metadata:{selected_ref or selected_index}",
            )
            self._raise_if_cancelled(operation_id)
            if (
                not isinstance(resolved, dict)
                or resolved.get("status") not in {None, "resolved"}
                or not isinstance(resolved.get("media_metadata"), dict)
            ):
                reason_code = str(
                    (resolved or {}).get("reason_code")
                    if isinstance(resolved, dict)
                    else ""
                ) or "metadata_unresolved"
                raise FeatureError(
                    reason_code,
                    "confirmed metadata candidate could not be resolved",
                )
            event_payload["media_metadata"] = resolved["media_metadata"]
            _attach_recovered_context(event_payload, resolved)
            if isinstance(resolved.get("naming_metadata"), dict):
                event_payload["naming_metadata"] = resolved[
                    "naming_metadata"
                ]
            if isinstance(resolved.get("presentation"), dict):
                event_payload["_metadata_presentation"] = resolved[
                    "presentation"
                ]
            await self._publish_metadata_identity(event_payload, operation_id)
            self._raise_if_cancelled(operation_id)
            ready = {
                **outcome,
                "event_payload": event_payload,
                "selected_candidate_ref": selected_ref,
            }
            if self.jobs:
                self.jobs.update(job_id, "ready_metadata", ready)
            await self._report_if_active(
                operation_id,
                state="running",
                stage="inventory_batch" if is_inventory else "organizing",
                status_text=(
                    "正在整理文件…"
                    if is_inventory
                    else _organization_status_text(
                        _visible_video_file_count(
                            event_payload.get("file_tree")
                        )
                    )
                ),
                control="cancel",
                details={},
            )
            if is_inventory:
                session = self.inventory_sessions.get(owner)
                if (
                    not session
                    or session.get("operation_id") != operation_id
                    or session.get("current_job_id") != job_id
                ):
                    raise FeatureError(
                        "invalid_state",
                        "rename inventory batch is no longer active",
                    )
                session["stage"] = "batch"
                task = self.runtime.spawn(
                    self._run_inventory_batch(owner, operation_id),
                    task_id=f"rename-inventory-batch-{operation_id}",
                )
                self.operations[operation_id]["task"] = task
            else:
                self._spawn_organization(job_id, event_payload, operation_id)
        except (asyncio.CancelledError, OperationCancelled):
            cancelled = {
                **outcome,
                "message": "已取消作品选择。",
            }
            if self.jobs:
                self.jobs.update(job_id, "cancelled", cancelled)
            await self._report_if_active(
                operation_id,
                state="cancelled",
                stage="metadata_resolution",
                status_text="已取消作品选择。文件未移动。",
                control="",
                details={},
            )
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            if _retryable_error(code):
                retry = dict(outcome)
                retry.pop("selected_candidate_ref", None)
                retry.pop("selected_candidate_index", None)
                if self.jobs:
                    self.jobs.update(job_id, "awaiting_metadata", retry)
                text, details = self._metadata_confirmation_view(
                    job_id,
                    retry,
                )
                await self._report_if_active(
                    operation_id,
                    state="awaiting_input",
                    stage="metadata_confirmation",
                    status_text=(
                        "读取失败，请重选作品。\n"
                        + text
                    ),
                    control="exit",
                    details=details,
                )
                return
            failed = {
                **outcome,
                "error_code": code,
                "message": _safe_error_detail(exc),
            }
            if self.jobs:
                self.jobs.update(job_id, "failed", failed)
            expired = code in {
                "resolution_expired",
                "resolution_not_found",
                "resolution_id_required",
            }
            await self._report_if_active(
                operation_id,
                state="failed",
                stage="metadata_resolution",
                status_text=(
                    "作品选择已过期。请发送 /rename 重新扫描。"
                    if expired
                    else "无法确认作品。请核对文件名后发送 /rename 重新扫描。"
                ),
                control="",
                details={"error_code": code},
            )

    @staticmethod
    def _metadata_confirmation_view(job_id: str, outcome: dict) -> tuple[str, dict]:
        lines = ["选择作品或回复编号"]
        keyboard = []
        poster_items = []
        callback_token = str(
            outcome.get("metadata_callback_token")
            or _metadata_callback_token(job_id)
        )
        for index, candidate in enumerate(
            (outcome.get("candidates") or [])[:5]
        ):
            title = str(candidate.get("title") or "未知作品").strip()
            original = str(
                candidate.get("original_title") or ""
            ).strip()
            display_title = (
                f"{title} ({original})"
                if original and original.casefold() != title.casefold()
                else title
            )
            countries = "、".join(
                str(item).strip()
                for item in candidate.get("countries") or []
                if str(item).strip()
            ) or "地区未知"
            media_type = str(
                candidate.get("media_type_label") or ""
            ).strip()
            if media_type not in {
                "电影", "剧集", "动画电影", "动画剧集",
            }:
                media_type = (
                    "电影"
                    if candidate.get("media_type") == "movie"
                    else "剧集"
                )
            lines.append(
                f"{index + 1}. {display_title}\n"
                f"   {candidate.get('year') or '年份未知'}"
                f"｜{countries}｜{media_type}"
            )
            keyboard.append([{
                "text": f"{index + 1}. {title[:24]}",
                "callback_data": (
                    f"rename:metadata:{callback_token}:{index}"
                ),
            }])
            poster_items.append({
                "number": index + 1,
                "title": title,
                "poster_url": str(
                    candidate.get("poster_url") or ""
                ),
            })
        details = {"keyboard": keyboard}
        if any(
            item["poster_url"].startswith("https://")
            for item in poster_items
        ):
            details["poster_items"] = poster_items
        if any(
            len(button[0]["callback_data"].encode("utf-8")) > 64
            for button in keyboard
        ):
            raise FeatureError(
                "invalid_callback",
                "rename metadata callback exceeds platform limit",
            )
        return "\n".join(lines), details

    async def _restore_metadata_confirmation(
        self,
        job_id: str,
        outcome: dict,
    ) -> None:
        outcome = dict(outcome)
        outcome.setdefault(
            "metadata_callback_token",
            _metadata_callback_token(job_id),
        )
        if self.jobs:
            self.jobs.update(job_id, "awaiting_metadata", outcome)
        payload = outcome.get("event_payload") or {}
        operation_id = str(payload.get("operation_id") or "")
        if operation_id not in self.operations:
            await self._accept_event_operation(payload, job_id)
        text, details = self._metadata_confirmation_view(
            job_id,
            outcome,
        )
        await self._report_if_active(
            operation_id,
            state="awaiting_input",
            stage="metadata_confirmation",
            status_text=text,
            control="exit",
            details=details,
        )

    async def _await_metadata_confirmation(
        self,
        job_id: str,
        payload: dict,
        operation_id: str,
        resolved: dict,
    ) -> None:
        outcome = {
            "event_payload": dict(payload),
            "resolution_id": str(resolved.get("resolution_id") or ""),
            "query": str(resolved.get("query") or ""),
            "probe": dict(resolved.get("probe") or {}),
            "candidates": list(resolved.get("candidates") or [])[:5],
            "organized": False,
            "final_path": str(
                payload.get("download_root")
                or payload.get("final_path")
                or ""
            ),
            "user_id": int(payload.get("user_id") or 0),
            "job_id": job_id,
            "metadata_callback_token": _metadata_callback_token(job_id),
        }
        if self.jobs:
            self.jobs.update(job_id, "awaiting_metadata", outcome)
        text, details = self._metadata_confirmation_view(
            job_id,
            outcome,
        )
        await self._report_if_active(
            operation_id,
            state="awaiting_input",
            stage="metadata_confirmation",
            status_text=text,
            control="exit",
            details=details,
        )

    async def message(self, request: dict) -> dict:
        owner = self._owner_key(request)
        text = str(request.get("text") or "").strip()
        if text.isdigit() and 1 <= int(text) <= 5 and self.jobs:
            waiting = None
            inventory = self.inventory_sessions.get(owner) or {}
            current_job_id = str(inventory.get("current_job_id") or "")
            if current_job_id:
                candidate = self.jobs.get(current_job_id)
                if candidate and candidate.get("state") == "awaiting_metadata":
                    waiting = candidate
            if waiting is None:
                waiting = self.jobs.awaiting_metadata_for_owner(*owner)
            if waiting is not None:
                result = waiting.get("result") or {}
                token = str(
                    result.get("metadata_callback_token")
                    or _metadata_callback_token(waiting["job_id"])
                )
                return await self._metadata_callback(
                    request,
                    f"metadata:{token}:{int(text) - 1}",
                )
        if owner in self.inventory_sessions:
            return {
                "actions": [{
                    "kind": "send_message",
                    "text": (
                        "请使用最新整理消息中的按钮。"
                        "选择作品时也可回复编号。"
                    ),
                }],
                "session": {"state": "open"},
            }
        return {
            "actions": [{"kind": "send_message", "text": "操作已过期。请发送 /rename 重新扫描。"}],
            "session": {"state": "close"},
        }

    async def download_completed(self, request: dict) -> dict:
        payload = request.get("payload") or {}
        job_id = str(payload.get("job_id") or request.get("event_id") or "")
        if not job_id:
            raise FeatureError("invalid_event", "rename job identity is required")
        if self.runtime is None:
            raise FeatureError("not_ready", "rename runtime is not ready")
        if self.jobs:
            existing = self.jobs.get(job_id)
            if existing and existing["state"] in {
                "processed", "published", "completed", "partial_completed",
                "failed", "cancelled"
            }:
                stored_payload = (
                    (existing.get("result") or {}).get("event_payload") or {}
                )
                requested_operation_id = str(payload.get("operation_id") or "")
                stored_operation_id = str(
                    stored_payload.get("operation_id") or ""
                )
                if (
                    requested_operation_id
                    and stored_operation_id != requested_operation_id
                ):
                    accepted = await self._accept_event_operation(
                        payload, job_id
                    )
                    if accepted:
                        await self._report_if_active(
                            requested_operation_id,
                            state="interrupted",
                            stage="replay_identity_check",
                            status_text=(
                                "持久化结果缺少匹配的协调任务身份；"
                                "已停止自动重放 rename。"
                            ),
                            control="",
                            details={"manual_check_required": True},
                        )
                    return {
                        "accepted": True,
                        "duplicate": True,
                        "state": "interrupted",
                        "message": (
                            "协调任务身份未在处理结果中完整持久化；"
                            "已停止自动重放 rename。"
                        ),
                    }
                outcome = existing.get("result") or {}
                if (
                    existing["state"] == "processed"
                    and not isinstance(
                        outcome.get("terminal_operation_report"), dict
                    )
                ):
                    return await self._finish_operation(
                        job_id, outcome, stored_operation_id
                    )
                if existing["state"] in {
                    "completed", "partial_completed", "failed", "cancelled"
                }:
                    return {
                        "accepted": True,
                        "duplicate": True,
                        "state": existing["state"],
                        "organized": bool(outcome.get("organized")),
                        "final_path": outcome.get("final_path"),
                    }
                if existing["state"] == "published":
                    return await self._complete_published_job(job_id, outcome)
                operation_id = stored_operation_id
                if (
                    operation_id
                    and operation_id not in self.operations
                    and not outcome.get("handoff_reported")
                    and not outcome.get("handoff_operation")
                    and not outcome.get("terminal_operation_report")
                ):
                    restored = await self._accept_event_operation(
                        stored_payload, job_id
                    )
                    operation_id = (
                        restored["operation_id"] if restored else ""
                    )
                return await self._finish_operation(job_id, outcome, operation_id)
            if not self.jobs.claim(job_id):
                return {
                    "accepted": True,
                    "duplicate": True,
                    "state": (existing or {}).get("state", "processing"),
                }
            self.jobs.update(job_id, "processing", {
                "organized": False,
                "final_path": str(
                    payload.get("download_root") or payload.get("final_path") or ""
                ),
                "message": (
                    "整理已中断，请核对原目录和目标目录。"
                ),
                "user_id": int(payload.get("user_id") or 0),
                "job_id": job_id,
            })

        try:
            operation = await self._accept_event_operation(payload, job_id)
        except Exception as exc:
            operation_id = str(payload.get("operation_id") or "")
            operation = self.operations.get(operation_id)
            if operation is not None and _ambiguous_host_report_error(exc):
                operation["ownership_pending"] = True
                operation["ownership_report"] = self._operation_view(operation)
                self._spawn_organization(job_id, payload, operation_id)
                return {
                    "accepted": True,
                    "job_id": job_id,
                    "state": "running",
                    "report_pending": True,
                    "operation_id": operation_id,
                    "operation": self._operation_view(operation),
                }
            if (
                operation is not None
                and isinstance(exc, FeatureError)
                and exc.code == "operation_rejected"
            ):
                if self.jobs:
                    self.jobs.update(job_id, "cancelled", {
                        "organized": False,
                        "final_path": str(
                            payload.get("download_root")
                            or payload.get("final_path") or ""
                        ),
                        "message": "任务已结束，未修改媒体文件。",
                        "user_id": int(payload.get("user_id") or 0),
                        "job_id": job_id,
                    })
                return {
                    "accepted": True,
                    "duplicate": True,
                    "state": "interrupted",
                    "operation_id": operation_id,
                    "operation": self._operation_view(operation),
                }
            raise
        operation_id = operation["operation_id"] if operation else ""
        task = self._spawn_organization(job_id, payload, operation_id)
        result = {"accepted": True, "job_id": job_id, "state": "running"}
        if operation:
            result.update({
                "operation_id": operation_id,
                "operation": operation,
            })
        return result

    def _spawn_organization(self, job_id, payload, operation_id):
        task_id = f"rename-{job_id}"
        task = self.runtime.spawn(
            self._run_organization(job_id, dict(payload), operation_id),
            task_id=task_id,
        )
        if operation_id:
            self.operations[operation_id].update({
                "task": task,
                "task_id": task_id,
                "job_id": job_id,
            })
        return task

    async def _review_deferred(self, payload, event, operation_id):
        from telepiplex_plugin_sdk.media_formats import VIDEO_EXTENSIONS, TEXT_SUBTITLES
        from telepiplex_plugin_sdk.sidecar_inspection import inspect_candidates, SubtitleInspectionError
        tree = event.file_tree
        review = {n["path"]: n for n in tree if n.get("subtitle_review") is True}
        if not review:
            return
        if any(n.get("is_dir") or PurePosixPath(path).suffix.lower() not in TEXT_SUBTITLES
               for path, n in review.items()):
            raise FeatureError("download_tree_incomplete", "待核验字幕的文件类型无效。")
        videos = {n["path"] for n in tree if not n.get("is_dir")
                  and PurePosixPath(n["path"]).suffix.lower() in VIDEO_EXTENSIONS}
        pending = set(review)
        links = {}
        metadata = payload.get("media_metadata") or {}
        identity = metadata.get("identity") or {}
        language = str((payload.get("subtitle_context") or {}).get("original_language") or "").casefold()
        if identity.get("media_type") == "movie":
            from .processor import plan_movie_targets
            if not plan_movie_targets(event, naming_identity_from_v2(metadata), tree):
                language = ""
        if language not in {"", "unknown", "und", "zxx", "mul"}:
            pending.clear()
            try:
                links = await inspect_candidates(self.host, tree, videos, set(review), payload,
                    lambda: self._raise_if_cancelled(operation_id), pending, protect_unavailable=True)
            except SubtitleInspectionError as exc:
                raise FeatureError("subtitle_inspection_failed", str(exc)) from exc
        rejected = set(review) - pending - set(links)
        if rejected:
            # Metadata may have required a user confirmation. Recheck the exact
            # videos after this wait, before acting on a subtitle decision.
            original = {n["path"]:n for n in tree if n["path"] in videos}
            paths = list(original)
            for offset in range(0, len(paths), 32):
                self._raise_if_cancelled(operation_id)
                batch = paths[offset:offset+32]
                live = await self._storage_value("get_file_info_batch", batch, fresh=True)
                for path in batch:
                    old = original[path]
                    now = live.get(path) if isinstance(live, dict) else None
                    if (not now or self._inventory_item_is_dir(now)
                            or self._inventory_item_id(now) != old["file_id"]
                            or str(self._inventory_item_size(now)) != str(old["size"])
                            or (old.get("sha1") and old["sha1"].lower() != str(
                                now.get("sha1") or now.get("sha") or now.get("file_sha1") or "").lower())):
                        raise FeatureError("media_changed", "视频已变化，已停止字幕清理。")
        for path, node in review.items():
            if path in pending:
                continue
            if path in links:
                node.pop("subtitle_review")
                node["bundled_video_id"], node["language_code"] = links[path]
                continue
            self._raise_if_cancelled(operation_id)
            if not node.get("sha1") or not await self._storage_value("delete_single_file", path,
                    expected_file_id=node["file_id"], expected_sha1=node["sha1"], expected_size=node["size"]):
                raise FeatureError("media_changed", "字幕指纹已变化，已停止清理。")
            payload.setdefault("cleanup_deleted_paths", []).append(path)
        if rejected:
            paths = sorted(rejected)
            for offset in range(0, len(paths), 32):
                self._raise_if_cancelled(operation_id)
                batch = paths[offset:offset+32]
                live = await self._storage_value("get_file_info_batch", batch, fresh=True)
                if not isinstance(live, dict) or any(p not in live or live[p] is not None for p in batch):
                    raise FeatureError("media_changed", "无法核实字幕清理结果，已停止整理。")
        # Unassociated tracks must stay outside every planner, including legacy fallback.
        event.file_tree = [n for n in tree if not n.get("subtitle_review")]
        payload["file_tree"] = event.file_tree
        if pending:
            payload["subtitle_review_count"] = payload.get("subtitle_review_count", 0) + len(pending)

    async def _prepare_caption(self, payload, event, operation_id):
        """Finish optional sidecar discovery before any Rename file mutation."""
        from .inventory import VIDEO_EXTENSIONS
        links = bundled_subtitles(event.file_tree)
        placed = {}
        issues = Counter()
        rows, retry = [], []
        index = 0
        covered = set(links.values())
        result = {"status": "completed", "added_count": 0, "existing_count": 0, "retried_count": 0,
                  "warnings": [], "needs_rescan": False, "attribution": []}

        def remember_result():
            payload["caption_result"] = {key: deepcopy(result[key]) for key in (
                "status", "added_count", "existing_count", "retried_count", "warnings", "attribution")}
            if links:
                payload["caption_result"]["retained_count"] = len(links)
            operation = self.operations.get(operation_id)
            if operation is not None:
                operation["caption_result"] = deepcopy(payload["caption_result"])

        videos = [
            {key: deepcopy(node[key]) for key in ("path", "name", "relative_path", "file_id", "size", "sha1",
                                                   "duration_seconds", "fps", "shooter_hash") if key in node}
            for node in event.file_tree or []
            if isinstance(node, dict) and not node.get("is_dir")
            and PurePosixPath(str(node.get("path") or node.get("relative_path") or node.get("name") or "")).suffix.lower() in VIDEO_EXTENSIONS
        ]
        if links:
            video_ids = {node.get("file_id") for node in videos}
            if not covered.issubset(video_ids):
                raise FeatureError("download_tree_incomplete", "包内字幕对应的视频已变化。")
            remember_result()
            if covered == video_ids:
                return
        if (not videos or not self.config.get("caption_enabled", True)
                or (self.operations.get(operation_id) or {}).get("caption_available") is False):
            return
        if (self.operations.get(operation_id) or {}).get("caption_available") is True:
            # Only a routed provider can answer the optional policy check.
            # On a transient error the authoritative batch call still decides.
            try:
                policy = await self.host.call_capability("subtitle.caption", "status", {}, deadline=5)
            except (FeatureError, TimeoutError, ConnectionError):
                policy = None
            self._raise_if_cancelled(operation_id)
            if isinstance(policy, dict):
                if policy.get("enabled") is False or policy.get("automatic") is False:
                    return
                if policy.get("policy_version") != 2:
                    result.update(status="unavailable", warnings=["caption_upgrade_required"])
                    remember_result()
                    return
        source_root = PurePosixPath(str(event.download_root or event.final_path))
        for node in videos:
            relative = str(node.get("relative_path") or node.get("name") or "")
            if not node.get("path"):
                node["path"] = str(source_root if source_root.suffix.lower() in VIDEO_EXTENSIONS and relative == source_root.name else source_root / relative)
            if not node.get("name"):
                node["name"] = PurePosixPath(node["path"]).name
        main_paths = {
            fact.absolute_path for fact in build_file_facts(videos, root_path=str(source_root), provider="download", snapshot_id="")
            if parse_file_evidence(fact).content_role == "main"
        }
        videos = _caption_videos(
            [node for node in videos if node["path"] in main_paths],
            payload.get("media_metadata"),
        )
        metadata = payload.get("media_metadata") or {}
        if metadata.get("identity", {}).get("media_type") == "movie":
            from .processor import plan_movie_targets
            event.movie_targets = await asyncio.to_thread(
                plan_movie_targets, event, naming_identity_from_v2(metadata), event.file_tree)
            videos = [v for v in videos if v.get("file_id") in event.movie_targets]
        # Count duplicate episode coordinates before subtracting covered videos.
        # A duplicate must not become uniquely eligible by removing its sibling.
        if covered:
            videos = [node for node in videos if node.get("file_id") not in covered]
        if not videos:
            return
        try:
            await self._report_if_active(
                operation_id, state="running", stage="caption",
                status_text="正在匹配外挂字幕。", control="cancel", details={},
            )
            timeout = float(self.config.get("caption_timeout") or 300)
            started = time.monotonic()
            deadline = started + timeout
            async with asyncio.timeout(timeout):
                while index < len(videos):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        result["status"] = "partial"
                        break
                    self._raise_if_cancelled(operation_id)
                    batch_payload = {key: deepcopy(payload[key]) for key in ("job_id", "media_metadata", "subtitle_context") if key in payload}
                    batch_payload.update(file_tree=videos[index:index + 50], started_at=started, stop_at=deadline)
                    response = await self.host.call_capability(
                        "subtitle.caption", "prepare_download", batch_payload,
                        deadline=remaining,
                        idempotency_key=f"{payload.get('job_id') or operation_id}:caption:offset-{index}",
                    )
                    if not isinstance(response, dict):
                        raise FeatureError("invalid_response", "caption returned no batch result")
                    if response.get("status") == "disabled":
                        if index or result["added_count"] or result["existing_count"]:
                            result["status"] = "partial"
                            result["warnings"] = (result["warnings"] + ["caption_disabled_after_partial"])[:30]
                        else:
                            result["status"] = "disabled"
                        break
                    batch = batch_payload["file_tree"]
                    count, processed, placements = verified_caption_batch(response, batch, placed)
                    placed.update(placements)
                    for owner, row in processed.values():
                        status = row.get("status", "failed")
                        rows.append({"video_path": owner["path"], "video_file_id": owner.get("file_id"),
                                     "status": status, "reason": row.get("reason") or ""})
                        if status != "completed":
                            issues[str(row.get("reason") or status)] += 1
                            if (row.get("video_file_id") and status in {"no_match", "unavailable", "failed", "metadata_required"}
                                    and not any(p.get("status") in {"placed", "exists"} for p in row.get("placements") or [])):
                                retry.append({key: owner.get(key) for key in ("file_id", "size", "sha1")})
                    for key in ("added_count", "existing_count", "retried_count"):
                        result[key] += max(0, int(response.get(key) or 0))
                    result["warnings"] = (result["warnings"] + list(response.get("warnings") or []))[:30]
                    known_providers = {source.get("provider") for source in result["attribution"]}
                    result["attribution"] = (result["attribution"] + [source for source in response.get("attribution") or [] if isinstance(source, dict) and source.get("provider") not in known_providers])[:5]
                    result["needs_rescan"] = result["needs_rescan"] or bool(response.get("needs_rescan"))
                    if response.get("status") != "completed":
                        result["status"] = "partial"
                    if processed and count < len(batch):
                        # Receipts can arrive out of order. Keep untouched files in source order.
                        videos[index + count:index + len(batch)] = [v for v in batch if v["path"] not in processed]
                    index += count
                    if response.get("incomplete") or not count:
                        result["status"] = "partial"
                        break
                    # Keep completed batches available when a later request or
                    # the organizer is cancelled, including its source credit.
                    remember_result()
        except (asyncio.CancelledError, OperationCancelled):
            result["status"] = "partial"
            result["warnings"] = (result["warnings"] + ["caption_cancelled"])[:30]
            remember_result()
            raise
        except FeatureError as exc:
            if exc.code in {"capability_unavailable", "dependent_capability_lost", "not_found", "method_not_allowed"} and not (index or result["added_count"] or result["existing_count"]):
                if links:
                    result["status"] = "disabled"
                    remember_result()
                await self._report_if_active(operation_id, state="running", stage="organizing", status_text="正在整理", control="cancel", details={})
                return
            # A failed request may have uploaded some files before it stopped.
            # Refresh the tree even on error; never rename against stale evidence.
            result.update(status="partial" if result["added_count"] else "unavailable", needs_rescan=True)
            result["warnings"] = (result["warnings"] + ["caption_request_failed"])[:30]
        except Exception:
            result.update(status="partial" if result["added_count"] else "unavailable", needs_rescan=True)
            result["warnings"] = (result["warnings"] + ["caption_request_failed"])[:30]
        remember_result()
        if rows:
            payload["caption_result"]["items"] = rows
        if retry:
            payload["caption_result"]["retry"] = retry
        payload["caption_result"]["processed_count"] = index
        if issues:
            payload["caption_result"]["issue_counts"] = dict(issues)
        if index < len(videos) and result["status"] != "disabled":
            payload["caption_result"]["pending"] = [
                {k: v[k] for k in ("file_id", "name", "size", "sha1") if k in v} for v in videos[index:]]
        self._raise_if_cancelled(operation_id)
        if result.get("needs_rescan"):
            response = await self.host.call_capability("storage.provider", "wait_subtitle_uploads", {}, deadline=160)
            if not isinstance(response, dict) or (response.get("value") or {}).get("settled") is not True:
                raise FeatureError("subtitle_upload_busy", "字幕上传尚未确认结束，已暂停媒体整理，可稍后重试。")
        if int(result.get("added_count") or 0) > 0 or int(result.get("existing_count") or 0) > 0 or result.get("needs_rescan"):
            root = str(payload.get("download_root") or payload.get("final_path") or "")
            certain = (placed and not result.get("needs_rescan")
                       and len(placed) == result["added_count"] + result["existing_count"]
                       and all(p.get("file_id") and p.get("sha1") for _, p in placed.values()))
            refresh = {"fresh": True} if certain else {}
            info = await self._storage_value("get_file_info", root, **refresh)
            if info and not self._inventory_item_is_dir(info):
                source = PurePosixPath(root)
                paths = [] if certain else [str(source.with_name(f"{source.stem}.{language}.{extension}")) for language in ("chi", "cht") for extension in ("srt", "ass", "vtt", "ssa")]
                paths.extend(p for p in placed if p not in paths)
                try:
                    sidecars = await self._storage_value("get_file_info_batch", paths, **refresh)
                except (AttributeError, NotImplementedError, FeatureError) as exc:
                    if isinstance(exc, FeatureError) and exc.code not in {"method_not_allowed", "not_found", "unimplemented"}:
                        raise
                    sidecars = {path: await self._storage_value("get_file_info", path, **refresh) for path in paths}
                if not isinstance(sidecars, dict) or any(path not in sidecars for path in paths):
                    raise FeatureError("invalid_response", "subtitle refresh batch is missing requested paths")
                tree = []
                for path in [root, *paths]:
                    item = info if path == root else sidecars[path]
                    if item and not self._inventory_item_is_dir(item):
                        tree.append({**item, "name": PurePosixPath(path).name, "relative_path": PurePosixPath(path).name, "path": path, "is_dir": False, "file_id": self._inventory_item_id(item), "size": self._inventory_item_size(item)})
            else:
                tree = await self._inventory_file_tree(info or {}, root, max_nodes=20000)
            # An old immutable download snapshot cannot describe the new sidecars.
            # This strict scan provides the replacement evidence for this run.
            from .processor import validate_inline_tree
            validate_inline_tree(tree, root_path=root, max_nodes=20000)
            restore_bundled_subtitles(event.file_tree, tree, links)
            by_path = {node["path"]: node for node in tree}
            for path, (owner, receipt) in placed.items():
                node = by_path.get(path)
                video = by_path.get(owner["path"])
                source = PurePosixPath(owner["path"])
                language = receipt.get("language")
                if (not node or not video or video["file_id"] != owner["file_id"]
                        or not receipt.get("file_id") or receipt["file_id"] != node["file_id"]
                        or language not in {"chi", "cht"} or PurePosixPath(path).parent != source.parent
                        or not re.fullmatch(re.escape(source.stem) + r"(?:\.variant-\d{2})?\." + language
                                            + r"\.(?:srt|ssa|ass|vtt)", PurePosixPath(path).name)
                        or (receipt.get("size") and str(node.get("size")) != str(receipt["size"]))
                        or (receipt.get("sha1") and receipt["sha1"].lower() != str(node.get("sha1") or node.get("file_sha1") or "").lower())):
                    raise FeatureError("media_changed", "补字幕后文件发生变化，已停止整理。请核对原目录。")
                node.update(bundled_video_id=owner["file_id"], language_code=receipt["language"])
            filtered = frozen_caption_tree(event.file_tree, tree, placed)
            if len(filtered) != len(tree):
                payload["caption_result"]["ignored_new_files"] = len(tree) - len(filtered)
            tree = filtered
            event.file_tree = tree
            event.caption_tree_verified = True
            event.snapshot_verified = False
            event.file_tree_transport = "inline_v1"
            event.snapshot_id = ""
            event.snapshot_complete = True
            payload["file_tree"] = tree
            payload["file_tree_transport"] = "inline_v1"
            payload["snapshot_complete"] = True
            payload.pop("file_tree_snapshot", None)
            payload.pop("snapshot_id", None)
        await self._report_if_active(
            operation_id, state="running", stage="organizing",
            status_text="正在整理", control="cancel", details={},
        )

    async def _run_organization(self, job_id, payload, operation_id):
        user_id = int(payload.get("user_id") or 0)
        is_inventory = bool(
            payload.get("_inventory_batch_id") == operation_id
        )
        event = None
        processing_complete = False
        try:
            self._raise_if_cancelled(operation_id)
            await self._confirm_operation_ownership(operation_id)
            self._raise_if_cancelled(operation_id)
            if payload.get("file_tree_transport", "") not in ("", "inline_v1", "snapshot_ref_v1"):
                raise FeatureError("unsupported_file_tree_transport", "unsupported file tree transport")
            if payload.get("snapshot_complete") is False:
                raise FeatureError("download_tree_incomplete", "file tree snapshot is incomplete")
            verified_reference = payload.get("file_tree_transport") == "snapshot_ref_v1"
            if verified_reference:
                if payload.get("snapshot_complete") is not True:
                    raise FeatureError("download_tree_incomplete", "snapshot reference is not complete")
                payload["file_tree"] = await read_snapshot(
                    self.host, self.jobs, payload.get("file_tree_snapshot"),
                    job_id=job_id,
                    root_path=str(payload.get("download_root") or payload.get("final_path") or ""),
                    check_cancelled=lambda: self._raise_if_cancelled(operation_id),
                    timeout=float(self.config.get("storage_timeout") or 120),
                )
                payload["snapshot_id"] = payload["file_tree_snapshot"]["snapshot_id"]
            metadata = {}
            metadata_recovered = False
            public_contract = validate_media_metadata_v2(
                payload.get("media_metadata")
            )
            raw_contract = payload.get("media_metadata")
            if public_contract is None and isinstance(raw_contract, dict):
                reason = (
                    "unsupported_media_metadata_v1"
                    if raw_contract.get("schema_version") == 1
                    else "invalid_media_metadata_v2"
                )
                raise FeatureError(reason, reason)
            if public_contract is not None:
                payload["media_metadata"] = deepcopy(public_contract)
                payload.pop("naming_metadata", None)
                metadata = attach_media_metadata_v2({}, public_contract)
                if self.jobs:
                    self.jobs.update(job_id, "processing", {
                        "event_payload": deepcopy(payload),
                    })
            naming_metadata = (
                naming_identity_from_v2(public_contract)
                if public_contract is not None
                else payload.get("naming_metadata")
                if isinstance(payload.get("naming_metadata"), dict)
                else None
            )
            if not metadata:
                try:
                    probe = await asyncio.to_thread(
                        recover_metadata_probe,
                        build_metadata_probe(payload),
                    )
                    if (
                        not str(probe.get("identity_query") or "").strip()
                        or probe.get("requires_recovery") is True
                    ):
                        raise FeatureError(
                            "metadata_query_unresolved",
                            "file tree did not provide an evidence-bound "
                            "metadata query",
                        )
                    query = probe["identity_query"]
                    if payload.get("provider") == "inventory":
                        query = inventory_query(query, payload.get("inventory_year"))
                    resolved = await self.host.call_capability(
                        "media.search",
                        "resolve_metadata",
                        {
                            "query": query,
                            "probe": probe,
                        },
                        deadline=float(self.config.get("metadata_timeout") or 120),
                        idempotency_key=f"{job_id}:metadata",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise
                if resolved.get("status") == "confirmation_required":
                    await self._await_metadata_confirmation(
                        job_id,
                        payload,
                        operation_id,
                        resolved,
                    )
                    return
                if resolved.get("status") == "unresolved":
                    resolved = {}
                if isinstance(resolved.get("media_metadata"), dict):
                    recovered_contract = validate_media_metadata_v2(
                        resolved["media_metadata"]
                    )
                    if recovered_contract is None:
                        raise FeatureError(
                            "invalid_media_metadata_v2",
                            "media.search returned invalid media_metadata v2",
                        )
                    public_contract = recovered_contract
                    payload["media_metadata"] = deepcopy(public_contract)
                    _attach_recovered_context(payload, resolved)
                    payload.pop("naming_metadata", None)
                    metadata = attach_media_metadata_v2({}, public_contract)
                    naming_metadata = naming_identity_from_v2(public_contract)
                    metadata_recovered = True
                    if self.jobs:
                        self.jobs.update(job_id, "processing", {
                            "event_payload": deepcopy(payload),
                        })
                    presentation = resolved.get("presentation")
                    if isinstance(presentation, dict):
                        payload["_metadata_presentation"] = presentation
            if (
                is_inventory
                and payload.get("_inventory_source_kind") == "unorganized"
                and metadata
            ):
                placement = public_contract.get("placement") or {}
                route = resolve_category_route(
                    {"category_folder": self.config.get("category_folder") or []},
                    str((placement or {}).get("category_kind") or ""),
                )
                if not route:
                    raise FeatureError(
                        "category_route_missing",
                        "confirmed metadata has no configured category route",
                    )
                payload["selected_path"] = route["path"]
            if metadata_recovered:
                await self._publish_metadata_identity(payload, operation_id)
            self._raise_if_cancelled(operation_id)
            operation_state = self.operations.get(operation_id) or {}
            media_file_count = _visible_video_file_count(
                payload.get("file_tree")
            )
            operation_state["media_file_count"] = media_file_count
            operation_state["progress_phase"] = 0
            await self._report_if_active(
                operation_id,
                state="running",
                stage="organizing",
                status_text=_organization_status_text(media_file_count),
                control="cancel",
                details={},
            )
            loop = asyncio.get_running_loop()
            journal = operation_state.get("journal") or RenameOperationJournal()
            operation_state["journal"] = journal
            storage_class = InventoryStorageProxy if is_inventory else StorageProxy
            storage = storage_class(
                self.host,
                loop,
                timeout=float(self.config.get("storage_timeout") or 120),
                cancel_event=operation_state.get("cancel_event"),
                on_stage=(
                    lambda stage, text, control, method: self._storage_stage(
                        operation_id, stage, text, control, method
                    )
                ) if operation_id else None,
                journal=journal,
            )
            event = DownloadCompletedEvent(
                link=str(payload.get("link") or ""),
                selected_path=str(payload.get("selected_path") or ""),
                user_id=user_id,
                final_path=str(
                    payload.get("download_root") or payload.get("final_path") or ""
                ),
                resource_name=str(payload.get("resource_name") or ""),
                naming_metadata=naming_metadata,
                metadata=metadata,
                file_tree=(
                    payload.get("file_tree")
                    if isinstance(payload.get("file_tree"), list)
                    else None
                ),
                release=(
                    payload.get("release")
                    if isinstance(payload.get("release"), dict)
                    else None
                ),
                download_root=str(payload.get("download_root") or ""),
                provider=str(payload.get("provider") or "download"),
                snapshot_id=str(payload.get("snapshot_id") or ""),
                snapshot_complete=payload.get("snapshot_complete"),
                file_tree_transport=payload.get("file_tree_transport", ""),
                snapshot_verified=verified_reference,
                storage=storage,
            )
            if is_inventory:
                session = self.inventory_sessions.get(self._owner_key(payload)) or {}
                if session.get("operation_id") == operation_id and session.get("snapshot_id") == event.snapshot_id:
                    event.inventory_directories = session.get("directories")
            elif public_contract and operation_id and isinstance(payload.get("library_review"), dict):
                from .library_review import review_targets

                def review_videos(targets):
                    # The processor runs in a worker. Only the event loop owns the
                    # interaction and can wait for the user's late confirmation.
                    return asyncio.run_coroutine_threadsafe(
                        review_targets(self, payload, targets), loop,
                    ).result()

                event.review_videos = review_videos
            # Validate and, for old events, strictly rescan before any processor
            # (including fallback placement) can rename, delete, or move files.
            from .processor import _event_file_tree
            event.file_tree = await asyncio.to_thread(_event_file_tree, event)
            payload["file_tree"] = event.file_tree
            payload["snapshot_complete"] = True
            if not is_inventory:
                held = [n for n in event.file_tree if n.get("subtitle_hold") or (
                    not metadata and n.get("subtitle_review"))]
                if held:
                    payload["subtitle_review_count"] = len(held)
                    withheld = {n["path"] for n in held}
                    event.file_tree = [n for n in event.file_tree if n["path"] not in withheld]
                    payload["file_tree"] = event.file_tree
            if metadata and not is_inventory:
                await self._review_deferred(payload, event, operation_id)
            if metadata and not is_inventory and (
                (self.config.get("caption_enabled", True) and operation_state.get("caption_available") is not False)
                or any("bundled_video_id" in item for item in event.file_tree)
            ):
                await self._prepare_caption(payload, event, operation_id)
            if payload.get("subtitle_review_count"):
                payload.setdefault("caption_result", {"status": "partial"})["review_count"] = payload["subtitle_review_count"]
            if operation_id:
                operation_state["thread_started"] = True
            if metadata:
                processor = self._process
            elif is_inventory:
                processor = self._inventory_unresolved
            else:
                processor = self._fallback_unorganized
            result = await asyncio.to_thread(processor, event)
            self._raise_if_cancelled(operation_id)
            file_results = (
                dict(result.file_results)
                if isinstance(result.file_results, dict)
                else {}
            )
            verified_files = int(file_results.get("organized_files") or 0) + int(
                file_results.get("canonical_no_ops") or 0
            )
            partial_completed = False
            file_accounting_complete = True
            if file_results:
                media_files_total = int(
                    file_results.get("media_files_total") or 0
                )
                kept_unresolved = int(
                    file_results.get("kept_unresolved") or 0
                )
                safe_file_outcome = bool(
                    int(file_results.get("target_conflicts") or 0) == 0
                    and int(file_results.get("failed_files") or 0) == 0
                )
                file_accounting_complete = bool(
                    media_files_total > 0
                    and verified_files + kept_unresolved == media_files_total
                    and safe_file_outcome
                )
                partial_completed = bool(
                    file_accounting_complete
                    and verified_files > 0
                    and kept_unresolved > 0
                )
            organized = bool(
                result.handled
                and result.final_path
                and file_accounting_complete
                and (
                    verified_files > 0
                    if file_results
                    else str(result.message or "").startswith("✅")
                )
            )
            contract = deepcopy(public_contract)
            downstream_file_results = {
                key: value
                for key, value in file_results.items()
                if key not in {"files", "warnings"}
            }
            cleanup = file_results.get("cleanup")
            cleanup_complete = not (
                isinstance(cleanup, dict)
                and cleanup.get("complete") is False
            )
            event_payload = {
                "job_id": job_id,
                "user_id": user_id,
                "chat_id": int(payload.get("chat_id") or user_id or 0),
                "provider": event.provider,
                "source_path": (
                    payload.get("source_path") or payload.get("final_path")
                ),
                "final_path": result.final_path,
                "media_metadata": contract,
                "file_results": downstream_file_results,
                "file_warnings": list(file_results.get("warnings") or []),
            }
            if isinstance(payload.get("caption_result"), dict):
                event_payload["caption_result"] = final_caption_result(
                    payload["caption_result"], file_results.get("successful_files") if organized else [],
                    result.final_path,
                ) if self.jobs else deepcopy(payload["caption_result"])
            event_payload["organization_result"] = {
                "status": "completed" if organized else "failed",
                "files": deepcopy(file_results.get("files") or []),
                "target_relative_dir": str(
                    file_results.get("target_relative_dir") or ""
                ),
                "final_path": result.final_path,
            }
            if not is_inventory:
                event_payload.update({
                    "operation_id": operation_id,
                    "operation_revision": int(
                        operation_state.get("revision") or 0
                    ),
                })
            outcome = {
                "organized": organized,
                "final_path": result.final_path or event.final_path,
                "message": result.message or "",
                "user_id": user_id,
                "job_id": job_id,
                "event_payload": event_payload,
                "file_results": file_results,
                "cleanup_complete": cleanup_complete,
                "partial_completed": partial_completed,
                "completion_kind": (
                    "partial_completed" if partial_completed else "completed"
                ) if organized else "failed",
            }
            if is_inventory:
                outcome["inventory_batch_id"] = operation_id
                if storage.blocked_code:
                    outcome["storage_error_code"] = storage.blocked_code
                elif (outcome["completion_kind"] == "completed" and cleanup_complete
                      and public_contract and payload.get("_inventory_root_id")):
                    signature = inventory_signature(event.file_tree, file_results.get("files") or [])
                    if signature:
                        outcome.update(inventory_root_id=payload["_inventory_root_id"], inventory_signature=signature)
            else:
                self._prepare_terminal_outcome(job_id, outcome, operation_id)
            if self.jobs:
                self.jobs.update(job_id, "processed", outcome)
            processing_complete = True
            if is_inventory:
                await self._finish_inventory_item(job_id, outcome)
            else:
                await self._finish_operation(job_id, outcome, operation_id)
        except (asyncio.CancelledError, OperationCancelled) as exc:
            if isinstance(exc, asyncio.CancelledError):
                if processing_complete:
                    raise
                durable_terminal = False
                durable_check_failed = False
                try:
                    durable = self.jobs.get(job_id) if self.jobs else None
                    if durable is not None and not isinstance(durable, dict):
                        raise ValueError("durable rename job is invalid")
                    if not durable or durable.get("state") != "processed":
                        durable = None
                    durable_outcome = (
                        durable.get("result") if durable else None
                    )
                    if durable is not None and not isinstance(
                        durable_outcome, dict
                    ):
                        raise ValueError(
                            "durable rename outcome is invalid"
                        )
                    terminal_report = (
                        durable_outcome.get("terminal_operation_report")
                        if durable_outcome is not None
                        else None
                    )
                    if durable is not None and not isinstance(
                        terminal_report, dict
                    ):
                        raise ValueError(
                            "durable rename terminal report is invalid"
                        )
                    terminal_details = (
                        terminal_report.get("details")
                        if terminal_report is not None
                        else None
                    )
                    if durable is not None and not isinstance(
                        terminal_details, dict
                    ):
                        raise ValueError(
                            "durable rename terminal details are invalid"
                        )
                    terminal_revision = int(
                        terminal_report.get("revision") or 0
                    ) if terminal_report is not None else 0
                    facts = (
                        self._terminal_facts(job_id, durable_outcome)
                        if durable_outcome is not None
                        else None
                    )
                    expected_terminal_state = (
                        "completed" if facts["complete"] else "failed"
                    ) if facts is not None else ""
                    durable_terminal = bool(
                        operation_id
                        and terminal_report is not None
                        and str(terminal_report.get("operation_id") or "")
                        == operation_id
                        and terminal_revision > 0
                        and str(terminal_report.get("state") or "")
                        == expected_terminal_state
                        and terminal_details.get("effect_receipt")
                        == facts["effect_receipt"]
                    )
                    if durable is not None and not durable_terminal:
                        raise ValueError(
                            "durable rename terminal proof conflicts"
                        )
                except Exception:
                    durable_check_failed = True
                if durable_check_failed or durable_terminal:
                    raise
            stopped_at = (
                (self.operations.get(operation_id) or {}).get("stage")
                or "organizing"
            )
            outcome = {
                "organized": False,
                "final_path": event.final_path if event else str(
                    payload.get("final_path") or ""
                ),
                "message": ("已停止整理，新旧视频均保留。" if stopped_at == "replacement_confirmation"
                            else "整理已停止，已完成的改动保留。"),
                "user_id": user_id,
                "job_id": job_id,
            }
            _retain_caption_terminal_context(outcome, payload, operation_id)
            if self.jobs:
                self.jobs.update(job_id, "cancelled", outcome)
            if (self.operations.get(operation_id) or {}).get("state") != "rolling_back":
                await self._report_if_active(
                    operation_id,
                    state="cancelled",
                    stage=stopped_at,
                    status_text=outcome["message"],
                    control="",
                    details={"stopped_at": stopped_at},
                )
        except Exception as exc:
            if (
                isinstance(exc, FeatureError)
                and exc.code == "ownership_rejected"
            ):
                outcome = {
                    "organized": False,
                    "final_path": str(payload.get("final_path") or ""),
                    "message": "任务已结束，未修改媒体文件。",
                    "user_id": user_id,
                    "job_id": job_id,
                }
                if self.jobs:
                    self.jobs.update(job_id, "cancelled", outcome)
                operation = self.operations.get(operation_id)
                if operation is not None:
                    operation.update({
                        "state": "interrupted",
                        "status_text": outcome["message"],
                        "control": "",
                    })
                return
            if processing_complete:
                raise
            stopped_at = (
                (self.operations.get(operation_id) or {}).get("stage")
                or "organizing"
            )
            error_code = str(
                getattr(exc, "code", "") or type(exc).__name__
            )
            error_detail = _safe_error_detail(exc)
            retryable = _retryable_error(error_code)
            error_details = {
                "error_code": error_code,
                "error_stage": stopped_at,
                "error_detail": error_detail,
                "retryable": retryable,
                "stopped_at": stopped_at,
            }
            if error_code == "library_check_failed":
                error_message = "无法核对 115 媒体库，未覆盖旧视频。新下载保留在原目录。"
            elif error_code == "library_ambiguous":
                error_message = "同一影片或同一集有多个版本，未覆盖。请在 115 核对新旧文件。"
            elif error_code in {"download_tree_incomplete", "unsupported_file_tree_transport"}:
                error_message = "文件列表不全，未移动文件。请用 /rename 重扫。"
            elif stopped_at == "metadata_resolution":
                error_message = "无法确认作品，未移动文件。请核对片名、年份和季集。"
            else:
                error_message = "整理中断，部分文件可能已移动。请核对目录。"
            outcome = {
                "organized": False,
                "final_path": event.final_path if event else str(
                    payload.get("final_path") or ""
                ),
                "message": error_message,
                "user_id": user_id,
                "job_id": job_id,
                "error": error_details,
            }
            _retain_caption_terminal_context(outcome, payload, operation_id)
            if is_inventory and event is not None:
                if event.storage.blocked_code:
                    outcome["storage_error_code"] = event.storage.blocked_code
                elif error_code == event.storage.last_error_code:
                    outcome["storage_error_code"] = error_code
            if self.jobs:
                self.jobs.update(job_id, "failed", outcome)
            if is_inventory:
                return
            await self._report_if_active(
                operation_id,
                state="failed",
                stage=stopped_at,
                status_text=outcome["message"],
                control="",
                details=error_details,
            )

    async def _finish_inventory_item(self, job_id: str, outcome: dict) -> None:
        if self.jobs:
            successful = bool(
                outcome.get("organized")
                and outcome.get("cleanup_complete", True)
            )
            self.jobs.update(
                job_id,
                (
                    "partial_completed"
                    if successful and outcome.get("partial_completed")
                    else "completed"
                    if successful
                    else "failed"
                ),
                outcome,
            )

    @staticmethod
    def _terminal_facts(job_id, outcome):
        cleanup_complete = bool(outcome.get("cleanup_complete", True))
        organized = bool(outcome.get("organized"))
        complete = organized and cleanup_complete
        partial_completed = bool(
            complete and outcome.get("partial_completed")
        )
        terminal_job_state = (
            "partial_completed"
            if partial_completed
            else "completed" if complete else "failed"
        )
        effect_receipt = {
            "effect_key": f"rename.organize:{job_id}",
            "state": "completed" if complete else "failed",
            "receipt": {
                "job_id": str(job_id),
                "organized": organized,
                "cleanup_complete": cleanup_complete,
                "partial_completed": partial_completed,
                "final_path": str(outcome.get("final_path") or ""),
            },
        }
        return {
            "cleanup_complete": cleanup_complete,
            "organized": organized,
            "complete": complete,
            "partial_completed": partial_completed,
            "terminal_job_state": terminal_job_state,
            "effect_receipt": effect_receipt,
        }

    def _prepare_terminal_outcome(self, job_id, outcome, operation_id):
        if not operation_id:
            return outcome
        if isinstance(outcome.get("terminal_operation_report"), dict):
            outcome.setdefault("terminal_stage_sealed", False)
            return outcome
        if operation_id not in self.operations:
            raise FeatureError(
                "operation_unavailable",
                "rename terminal operation owner is unavailable",
            )
        facts = self._terminal_facts(job_id, outcome)
        complete = facts["complete"]
        partial_completed = facts["partial_completed"]
        organized = facts["organized"]
        media_metadata = (outcome.get("event_payload") or {}).get("media_metadata") or {}
        is_series = (media_metadata.get("identity") or {}).get("media_type") == "series"
        terminal_text = _organization_report(outcome)
        caption_reply = _caption_reply(outcome)
        terminal_report = self._advance_operation(
            operation_id,
            state="completed" if complete else "failed",
            stage=(
                "partial_completed"
                if partial_completed
                else "completed"
                if complete
                else "cleanup" if organized else "organizing"
            ),
            status_text=terminal_text,
            control="",
            details={
                "organized": organized,
                "cleanup_complete": facts["cleanup_complete"],
                "partial_completed": partial_completed,
                "completion_kind": (
                    "partial_completed" if partial_completed else "completed"
                ) if complete else "failed",
                "final_path": outcome.get("final_path"),
                "effect_receipt": facts["effect_receipt"],
                **({"caption_reply": caption_reply} if caption_reply else {}),
                **({"next_actions": {
                    "kind": "post_rename",
                    "media_metadata": deepcopy(media_metadata),
                    "final_path": str(outcome.get("final_path") or ""),
                }} if complete and not partial_completed and is_series else {}),
            },
        )
        outcome["terminal_operation_report"] = deepcopy(terminal_report)
        outcome["terminal_stage_sealed"] = False
        return outcome

    def _quarantine_legacy_processed(self, job_id, outcome):
        quarantined = dict(outcome)
        quarantined.update({
            "terminal_recovery_required": True,
            "message": (
                "无法确认上次的整理结果，请核对原目录和目标目录。"
            ),
        })
        if self.jobs:
            self.jobs.update(job_id, "failed", quarantined)
        return {
            "accepted": True,
            "duplicate": True,
            "state": "interrupted",
            "organized": bool(quarantined.get("organized")),
            "final_path": quarantined.get("final_path"),
            "manual_check_required": True,
        }

    async def _finish_operation(self, job_id, outcome, operation_id):
        lock = self._finish_locks.setdefault(str(job_id), asyncio.Lock())
        async with lock:
            return await self._finish_operation_serialized(
                job_id, outcome, operation_id
            )

    async def _finish_operation_serialized(self, job_id, outcome, operation_id):
        if self.jobs:
            durable = self.jobs.get(job_id)
            if durable and durable.get("state") in {
                "completed", "partial_completed", "failed", "cancelled"
            }:
                durable_outcome = durable.get("result") or {}
                return {
                    "accepted": True,
                    "duplicate": True,
                    "state": str(durable["state"]),
                    "organized": bool(durable_outcome.get("organized")),
                    "final_path": durable_outcome.get("final_path"),
                }
            if durable and durable.get("state") == "processed":
                durable_outcome = durable.get("result") or {}
                if operation_id and not isinstance(
                    durable_outcome.get("terminal_operation_report"), dict
                ):
                    return self._quarantine_legacy_processed(
                        job_id, durable_outcome
                    )
                outcome = durable_outcome
        if operation_id and not isinstance(
            outcome.get("terminal_operation_report"), dict
        ):
            if self.jobs:
                return self._quarantine_legacy_processed(job_id, outcome)
            self._prepare_terminal_outcome(job_id, outcome, operation_id)
        facts = self._terminal_facts(job_id, outcome)
        complete = facts["complete"]
        if operation_id:
            terminal_report = outcome["terminal_operation_report"]
            terminal_details = terminal_report.get("details")
            if not isinstance(terminal_details, dict):
                terminal_details = {}
            try:
                terminal_revision = int(terminal_report.get("revision") or 0)
            except (TypeError, ValueError):
                terminal_revision = 0
            if (
                str(terminal_report.get("operation_id") or "") != operation_id
                or terminal_revision <= 0
                or str(terminal_report.get("state") or "")
                != ("completed" if complete else "failed")
                or terminal_details.get("effect_receipt")
                != facts["effect_receipt"]
            ):
                raise FeatureError(
                    "terminal_report_conflict",
                    "persisted rename terminal report conflicts with the job result",
                )
            if not outcome.get("terminal_report_delivered"):
                response = await self.host.report_operation(deepcopy(terminal_report))
                if not (
                    isinstance(response, dict)
                    and response.get("accepted") is True
                    and response.get("operation_id") == operation_id
                    and response.get("revision") == terminal_revision
                    and response.get("state") == terminal_report["state"]
                ):
                    raise FeatureError(
                        "terminal_response_conflict",
                        "Host did not confirm the exact rename terminal receipt",
                    )
                outcome["terminal_report_delivered"] = True
                if self.jobs:
                    self.jobs.update(job_id, "processed", outcome)
            if not outcome.get("terminal_stage_sealed"):
                for attempt in range(3):
                    try:
                        seal_response = await self.host.seal_operation_segment(
                            operation_id,
                            "rename",
                            deadline=45,
                        )
                    except Exception as exc:
                        if (
                            _ambiguous_milestone_error(exc)
                            and attempt < 2
                        ):
                            await asyncio.sleep(0.25 * (2 ** attempt))
                            continue
                        raise
                    if segment_sealed(seal_response):
                        break
                    raise FeatureError(
                        "stage_seal_failed",
                        "Host did not seal the completed rename stage",
                    )
                outcome["terminal_stage_sealed"] = True
            operation = self.operations.get(operation_id)
            if operation is not None:
                operation.update(deepcopy(terminal_report))
        return await self._complete_published_job(job_id, outcome)

    async def _complete_published_job(self, job_id, outcome):
        if (
            outcome.get("user_id")
            and not outcome.get("terminal_operation_report")
            and not outcome.get("inventory_batch_id")
        ):
            try:
                await self.host.notify_user(
                    int(outcome["user_id"]),
                    _organization_report(outcome),
                    idempotency_key=f"{job_id}:rename-notice",
                )
            except Exception as exc:
                runtime_context.logger.warning(
                    "rename completion notification failed: job_id=%s error=%s",
                    job_id,
                    type(exc).__name__,
                )
        if self.jobs:
            complete = bool(
                outcome.get("organized")
                and outcome.get("cleanup_complete", True)
            )
            self.jobs.update(
                job_id,
                (
                    "partial_completed"
                    if complete and outcome.get("partial_completed")
                    else "completed"
                    if complete
                    else "failed"
                ),
                outcome,
            )
        return {
            "accepted": True,
            "duplicate": True,
            "state": (
                "partial_completed"
                if outcome.get("partial_completed")
                else "completed"
                if outcome.get("organized")
                and outcome.get("cleanup_complete", True)
                else "failed"
            ),
            "organized": bool(outcome.get("organized")),
            "complete": bool(
                outcome.get("organized")
                and outcome.get("cleanup_complete", True)
                and not outcome.get("partial_completed")
            ),
            "final_path": outcome.get("final_path"),
            "replayed": True,
        }

    async def _publish_metadata_identity(
        self,
        payload: dict,
        operation_id: str,
    ) -> bool:
        if not operation_id or payload.get("_metadata_identity_published"):
            return False
        presentation = payload.get("_metadata_presentation")
        if not isinstance(presentation, dict):
            return False
        text = str(presentation.get("text") or "").strip()
        if not text:
            return False
        # Older search versions included progress in the shared poster.
        for suffix in ("已确认身份，开始搜索", "已确认身份，开始整理"):
            text = text.removesuffix(suffix).rstrip()
        if not text.endswith("开始整理"):
            text = f"{text}\n开始整理"
        operation = self.operations.get(operation_id)
        if operation is None or operation.get("state") in {
            "completed", "cancelled", "rolled_back",
            "partially_rolled_back", "failed",
        }:
            return False
        report = self._advance_operation(
            operation_id,
            state="running",
            stage="identity_confirmation",
            status_text=text,
            control="cancel",
            details={},
        )
        for attempt in range(3):
            try:
                response = await self.host.report_operation(report)
            except Exception as exc:
                if (
                    _ambiguous_milestone_error(exc)
                    and attempt < 2
                ):
                    await asyncio.sleep(0.25 * (2 ** attempt))
                    continue
                raise
            if isinstance(response, dict) and (
                response.get("accepted") is True
            ):
                break
            operation.update({
                "state": "interrupted",
                "status_text": "整理未启动。请先查看当前任务消息。",
                "control": "",
                "next_plugin_id": "",
            })
            raise FeatureError(
                "identity_delivery_failed",
                "Host did not deliver the confirmed media identity",
            )
        payload["_metadata_identity_published"] = True
        return True

    async def _accept_event_operation(self, payload, job_id):
        operation_id = str(payload.get("operation_id") or "")
        if not operation_id:
            return None
        user_id = int(payload.get("user_id") or 0)
        chat_id = int(payload.get("chat_id") or user_id or 0)
        if user_id <= 0 or chat_id == 0:
            return None
        if len(operation_id) > 40:
            raise FeatureError("invalid_operation", "operation identity is invalid")
        try:
            revision = max(0, int(payload.get("operation_revision") or 0))
        except (TypeError, ValueError):
            revision = 0
        has_valid_metadata = (
            validate_media_metadata_v2(payload.get("media_metadata"))
            is not None
        )
        operation = {
            "operation_id": operation_id,
            "chat_id": chat_id,
            "user_id": user_id,
            "state": "running",
            "stage": "accepted",
            "status_text": (
                _organization_status_text(
                    _visible_video_file_count(payload.get("file_tree"))
                )
                if has_valid_metadata
                else "正在核对作品信息…"
            ),
            "control": "cancel",
            "revision": revision,
            "details": {
                "media_file_count": _visible_video_file_count(
                    payload.get("file_tree")
                ),
            },
            "kind": "organization",
            "job_id": job_id,
            "cancel_event": threading.Event(),
            "journal": RenameOperationJournal(),
        }
        self.operations[operation_id] = operation
        self.owner_operations[(chat_id, user_id)] = operation_id
        media_file_count = _visible_video_file_count(payload.get("file_tree"))
        operation["media_file_count"] = media_file_count
        operation["progress_phase"] = 0
        return await self._report_operation(
            operation_id,
            state="running",
            stage=(
                "organizing"
                if has_valid_metadata
                else "metadata_resolution"
            ),
            status_text=(
                _organization_status_text(media_file_count)
                if has_valid_metadata
                else "正在核对作品信息…"
            ),
            control="cancel",
            details={},
        )

    async def _storage_stage(
        self, operation_id, stage, status_text, control, method
    ):
        operation = self.operations.get(operation_id)
        if operation is None or operation.get("state") in {
            "cancelling", "rolling_back", "cancelled", "rolled_back",
            "partially_rolled_back", "failed", "completed", "handed_off",
        }:
            return
        operation.setdefault("details", {})["last_storage_method"] = method
        if int(operation.get("media_file_count") or 0) <= 1:
            return
        progress_phase = {
            "planning": 1,
            "conflict_validation": 1,
            "directory_preparation": 2,
            "rename": 2,
            "moving": 2,
            "cleanup": 3,
        }.get(stage, 1)
        if progress_phase <= int(operation.get("progress_phase") or 0):
            return
        operation["progress_phase"] = progress_phase
        await self._report_operation(
            operation_id,
            state="running",
            stage="organizing",
            status_text=_organization_status_text(
                int(operation.get("media_file_count") or 0),
                progress_phase,
            ),
            control=control,
            details={"last_storage_method": method},
        )

    async def operation_control(self, request: dict) -> dict:
        operation_id = str(request.get("operation_id") or "")
        operation = self.operations.get(operation_id)
        if operation is None:
            raise FeatureError("not_found", "rename operation was not found")
        if operation.get("state") in {
            "completed", "cancelled", "rolled_back",
            "partially_rolled_back", "failed",
        }:
            return {"actions": [], "operation": self._operation_view(operation)}
        if operation.get("state") in {"cancelling", "rolling_back"}:
            return {"actions": [], "operation": self._operation_view(operation)}
        try:
            operation["revision"] = max(
                int(operation.get("revision") or 0),
                int(request.get("revision") or 0),
            )
        except (TypeError, ValueError):
            pass
        action = str(request.get("action") or "")
        if action not in {"exit", "cancel", "rollback"}:
            raise FeatureError("invalid_control", "rename control is invalid")
        if action != operation.get("control"):
            raise FeatureError("stale_control", "rename control has changed")

        owner = (operation["chat_id"], operation["user_id"])
        if action == "exit" and operation.get("state") == "awaiting_input":
            inventory_session = self.inventory_sessions.pop(owner, None)
            if inventory_session:
                cancel_event = operation.get("cancel_event")
                if cancel_event is not None:
                    cancel_event.set()
                current_job_id = str(
                    inventory_session.get("current_job_id") or ""
                )
                current_job = (
                    self.jobs.get(current_job_id)
                    if self.jobs and current_job_id
                    else None
                )
                if current_job and current_job.get("state") in {
                    "awaiting_metadata", "ready_metadata", "processing"
                }:
                    outcome = dict(current_job.get("result") or {})
                    outcome["message"] = "已退出媒体整理。"
                    self.jobs.update(current_job_id, "cancelled", outcome)
            terminal = self._advance_operation(
                operation_id,
                state="cancelled",
                stage=operation.get("stage") or "interaction",
                status_text="已退出。",
                control="",
            )
            return {"actions": [], "operation": terminal}

        cancel_event = operation.get("cancel_event")
        if cancel_event is not None:
            cancel_event.set()
        prompt = operation.get("replacement_prompt")
        if prompt and not prompt[1].done():
            prompt[1].set_result(False)
        if action == "rollback":
            journal = operation.get("journal")
            if journal is None or not journal.can_rollback:
                raise FeatureError(
                    "rollback_unavailable", "verified rollback is no longer available"
                )
            rolling = await self._report_operation(
                operation_id,
                state="rolling_back",
                stage=operation.get("stage") or "rename",
                status_text="正在恢复原文件名…",
                control="",
            )
            forward_task = operation.get("task")
            rollback_task = self.runtime.spawn(
                self._rollback_after_forward_stop(
                    operation_id, journal, forward_task
                ),
                task_id=f"rename-rollback-{operation_id}",
            )
            operation["rollback_task"] = rollback_task
            return {"actions": [], "operation": rolling}

        cancelling = self._advance_operation(
            operation_id,
            state="cancelling",
            stage=operation.get("stage") or "organizing",
            status_text="正在取消整理。",
            control="cancel",
            details={
                "stopped_at": operation.get("stage") or "organizing",
                "last_storage_method": (
                    (operation.get("details") or {}).get("last_storage_method") or ""
                ),
            },
        )
        task = operation.get("task")
        if (
            task is not None
            and hasattr(task, "cancel")
            and not task.done()
            and not operation.get("thread_started")
        ):
            task.cancel()
        return {"actions": [], "operation": cancelling}

    async def _rollback_after_forward_stop(
        self, operation_id, journal, forward_task
    ):
        if forward_task is not None and not forward_task.done():
            try:
                await asyncio.shield(forward_task)
            except asyncio.CancelledError:
                raise
            except (OperationCancelled, Exception):
                pass
        try:
            outcome = await journal.rollback(
                self.host,
                deadline=float(self.config.get("storage_timeout") or 120),
            )
        except Exception as exc:
            outcome = {
                "state": "partially_rolled_back",
                "restored": [],
                "remaining": [
                    inverse.target_path
                    for inverse in getattr(journal, "inverses", ())
                ],
                "error": type(exc).__name__,
            }
        caption_result = (self.operations.get(operation_id) or {}).get("caption_result")
        if isinstance(caption_result, dict):
            outcome["caption_result"] = deepcopy(caption_result)
        caption_note = _caption_completion_note({"event_payload": outcome}, cancelled=True)
        await self._report_operation(
            operation_id,
            state=outcome["state"],
            stage="rollback",
            status_text=(
                "已取消整理，已核实的文件名已恢复。"
                if outcome["state"] == "rolled_back"
                else "部分文件未恢复原名，请核对目录。"
            ) + caption_note,
            control="",
            details=outcome,
        )

    async def operation_snapshot(self, request: dict) -> dict:
        requested = str(request.get("operation_id") or "")
        terminal = {
            "completed", "cancelled", "rolled_back",
            "partially_rolled_back", "failed", "handed_off",
        }
        operations = (self.operations.get(requested),) if requested else self.operations.values()
        return {"operations": [
            self._operation_view(operation)
            for operation in operations
            if operation and operation.get("state") not in terminal
        ]}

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
        }
        self.operations[operation_id] = operation
        self.owner_operations[owner] = operation_id
        return self._operation_view(operation)

    def _operation_for_owner(self, owner):
        operation_id = self.owner_operations.get(owner)
        return self.operations.get(operation_id) if operation_id else None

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
        view = self._advance_operation(operation_id, **changes)
        response = await self.host.report_operation(view)
        if not isinstance(response, dict) or response.get("accepted") is not True:
            operation = self.operations[operation_id]
            operation.update({
                "state": "interrupted",
                "status_text": "整理未启动。请先查看当前任务消息。",
                "control": "",
                "next_plugin_id": "",
            })
            raise FeatureError(
                "operation_rejected",
                "Host rejected rename operation ownership",
            )
        if view["stage"] == "organizing":
            self.operations[operation_id]["caption_available"] = response.get("caption_available")
        return view

    async def _report_if_active(self, operation_id, **changes):
        if not operation_id or operation_id not in self.operations:
            return None
        current = self.operations[operation_id]
        if current.get("state") in {
            "completed", "cancelled", "rolled_back",
            "partially_rolled_back", "failed",
        }:
            return self._operation_view(current)
        return await self._report_operation(operation_id, **changes)

    async def _confirm_operation_ownership(self, operation_id):
        operation = self.operations.get(operation_id)
        if operation is None or not operation.get("ownership_pending"):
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
            self._raise_if_cancelled(operation_id)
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
                "Host did not confirm rename operation ownership",
            )
        operation["ownership_pending"] = False
        operation.pop("ownership_report", None)

    def _raise_if_cancelled(self, operation_id):
        operation = self.operations.get(operation_id)
        cancel_event = operation.get("cancel_event") if operation else None
        if cancel_event is not None and cancel_event.is_set():
            raise OperationCancelled("rename operation cancelled")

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
        if operation.get("next_plugin_id"):
            view["next_plugin_id"] = str(operation["next_plugin_id"])
        if view["state"] != "handed_off":
            view["segment"] = {
                "role": "rename",
                "presentation_kind": "text",
            }
        return view

    @staticmethod
    def _owner_key(request):
        return int(request.get("chat_id") or 0), int(request.get("user_id") or 0)

    def _process(self, event: DownloadCompletedEvent) -> PostDownloadResult:
        result = process_tvdb_episode(event)
        if result.handled or result.should_stop:
            return result
        result = process_generic_media(event)
        if result.handled or result.should_stop:
            return result
        return self._fallback_unorganized(event)

    @staticmethod
    def _inventory_unresolved(
        event: DownloadCompletedEvent,
    ) -> PostDownloadResult:
        return PostDownloadResult(
            True,
            final_path=event.final_path,
            message="无法确认作品，文件保留在原目录。请核对片名和年份。",
            should_stop=True,
            metadata=event.metadata,
        )

    def _fallback_unorganized(self, event: DownloadCompletedEvent) -> PostDownloadResult:
        return PostDownloadResult(
            True,
            final_path=event.final_path,
            message="无法确定整理规则，文件保留在原目录。",
            should_stop=True,
            metadata=event.metadata,
        )
