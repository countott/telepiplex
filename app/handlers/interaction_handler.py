from __future__ import annotations

import asyncio
import inspect
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import replace
from weakref import WeakValueDictionary

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, MessageEntity
from telegram.error import BadRequest
from telegram.ext import ApplicationHandlerStop
from telepiplex_plugin_sdk.diagnostics import REDACTED, new_trace_id, set_diagnostic_context
from telepiplex_plugin_sdk.release_links import release_details_url

try:
    import init
except ModuleNotFoundError:  # pragma: no cover - package-imported test/runtime fallback
    from app import init
from app.runtime.interaction_coordinator import TERMINAL_STATES, OperationRecord
from app.runtime.operation_segments import projection_hash
from app.runtime.poster_grid import (
    PosterGridUnavailable, build_identity_poster, build_poster_grid, cached_identity_poster, normalize_poster_items,
)
from app.runtime.search_timeouts import expire_interaction, interrupt_search
from app.runtime.telegram_actions import actions_for, message_key
from app.runtime.telegram_feedback import answer_button
from app.runtime.telegram_text import CALLBACK_ACK, PROCESS_RELEASE, TASK_STATUS, VERIFY_WORK, bounded_photo_caption
from app.utils.log_sanitizer import sanitize_log_text


COORDINATOR_KEY = "telepiplex_interaction_coordinator"
ROUTER_KEY = "telepiplex_plugin_router"
OPERATION_RECOVERY_TASK_KEY = "telepiplex_operation_recovery_task"
CONFIG_OPERATION_TASKS_KEY = "telepisync_config_operation_tasks"
OPERATION_RENDER_LOCKS_KEY = "telepiplex_operation_render_locks"
_IDENTITY_MEDIA_KEY = "telepiplex_identity_media"
CALLBACK_FEEDBACK_TASKS_KEY = "telepiplex_callback_feedback_tasks"
FEATURE_SESSION_KEY = "telepiplex_plugin_sessions"
CONTROL_CALLBACK_PREFIX = "host-operation:"
CONTROL_CALLBACK_PATTERN = r"^host-operation:"
_CONTROL_RE = re.compile(
    r"^host-operation:(?P<action>exit|cancel|rollback|e|c|r):"
    r"(?P<operation_id>[A-Za-z0-9_-]{1,40})"
    r"(?::(?P<segment_generation>[0-9a-f]+)\."
    r"(?P<callback_generation>[0-9a-f]+))?$"
)
_SEGMENT_CALLBACK_RE = re.compile(
    r"^~(?P<segment_generation>[0-9a-f]+)\."
    r"(?P<callback_generation>[0-9a-f]+)~(?P<data>.+)$"
)
_CONTROL_LABELS = {
    "exit": "退出",
    "cancel": "取消任务",
    "rollback": "取消并回滚",
}
_COMPACT_CONTROL_ACTIONS = {"e": "exit", "c": "cancel", "r": "rollback"}
_TERMINAL_CONTROL_LABELS = frozenset({
    "退出",
    "取消",
    "取消任务",
    "取消并回滚",
})
_CONTROL_IN_PROGRESS_STATES = {"cancelling", "rolling_back"}
_SEGMENT_EDIT_MAX_ATTEMPTS = 3
SEGMENT_EDIT_TIMEOUT = 10
OPERATION_PROJECTION_COALESCE_SECONDS = 0.1


def _log(level: str, message: str):
    logger = getattr(init, "logger", None)
    if logger is None:
        return
    method = getattr(logger, level, None) or getattr(logger, "info", None)
    if method is not None:
        method(message)


def _log_incoming_telegram_interaction(update) -> None:
    logger = getattr(init, "logger", None)
    method = getattr(logger, "info", None) if logger is not None else None
    if not callable(method):
        return
    query = getattr(update, "callback_query", None)
    message = getattr(update, "effective_message", None)
    callback_data = str(getattr(query, "data", "") or "") or None
    text = str(
        getattr(message, "text", "")
        or getattr(message, "caption", "")
        or ""
    ) or None
    kind = (
        "callback"
        if query is not None
        else "command"
        if text and text.lstrip().startswith("/")
        else "message"
        if text
        else "update"
    )
    method(
        "收到 Telegram 交互",
        event_name="telegram.interaction.received",
        diagnostic_fields={
            "stage": "telegram_update",
            "status": "received",
            "input": {
                "update_id": getattr(update, "update_id", None),
                "chat_id": getattr(
                    getattr(update, "effective_chat", None), "id", None
                ),
                "user_id": getattr(
                    getattr(update, "effective_user", None), "id", None
                ),
                "message_id": getattr(message, "message_id", None),
            },
            "user_surface": {
                "direction": "incoming",
                "kind": kind,
                "text": REDACTED if kind == "message" else text,
                "callback_data": callback_data,
            },
        },
    )


def operation_accepts_text(bot_data: dict, record, chat_id: int, user_id: int) -> bool:
    if record is None or str(getattr(record, "state", "")) != "awaiting_input":
        return False
    sessions = bot_data.get(FEATURE_SESSION_KEY)
    session = (
        sessions.get((int(chat_id), int(user_id)))
        if isinstance(sessions, dict)
        else None
    )
    if not isinstance(session, dict):
        return False
    try:
        expires_at = float(session.get("expires_at") or 0)
    except (TypeError, ValueError):
        return False
    return (
        expires_at > time.time()
        and str(session.get("plugin_id") or "")
        == str(getattr(record, "plugin_id", "") or "")
    )


def operation_render_lock(application, operation_id: str) -> asyncio.Lock:
    bot_data = getattr(application, "bot_data", None)
    if not isinstance(bot_data, dict):
        raise RuntimeError("application bot_data is unavailable")
    locks = bot_data.get(OPERATION_RENDER_LOCKS_KEY)
    if not isinstance(locks, WeakValueDictionary):
        weak_locks = WeakValueDictionary()
        if isinstance(locks, Mapping):
            weak_locks.update(locks)
        locks = weak_locks
        bot_data[OPERATION_RENDER_LOCKS_KEY] = locks
    key = str(operation_id or "")
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


class OperationMilestoneSink:
    def __init__(self, coordinator, delivery, lock_factory=None):
        self.coordinator = coordinator
        self.delivery = delivery
        self.lock_factory = lock_factory
        self._workers: dict[tuple[str, str], asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._started = False

    def attach(self, delivery, lock_factory=None):
        self.delivery = delivery
        self.lock_factory = lock_factory

    async def start(self):
        if self._started:
            return
        recoverable = self.coordinator.recover_milestones()
        self._started = True
        for intent in recoverable:
            self._schedule(intent)

    async def __call__(self, plugin_id: str, payload: dict) -> dict:
        intent, duplicate = self.coordinator.enqueue_milestone(
            plugin_id, payload
        )
        if (
            self._started
            and intent.delivery_state in {"pending", "failed"}
            and intent.attempt_count < 3
        ):
            self._schedule(intent)
        return {
            "accepted": True,
            "queued": True,
            "duplicate": duplicate,
        }

    def _schedule(self, intent):
        key = (intent.operation_id, intent.milestone_id)
        current = self._workers.get(key)
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(
            self._deliver(key),
            name=f"telepiplex-milestone-{intent.operation_id}-{intent.milestone_id}",
        )
        self._workers[key] = task
        self._tasks.add(task)
        task.add_done_callback(
            lambda completed, owned_key=key: self._worker_done(
                owned_key, completed
            )
        )
        return task

    def _worker_done(self, key, task):
        if self._workers.get(key) is task:
            self._workers.pop(key, None)
        self._tasks.discard(task)
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass

    async def _deliver(self, key: tuple[str, str]):
        operation_id, milestone_id = key
        while True:
            intent = self.coordinator.claim_milestone_delivery(
                operation_id, milestone_id
            )
            if intent is None:
                return
            try:
                record = self.coordinator.milestone_delivery_record(intent)
                operation_lock = (
                    self.lock_factory(operation_id)
                    if self.lock_factory is not None
                    else None
                )
                if operation_lock is None:
                    result = await self._invoke_delivery(record, intent)
                else:
                    async with operation_lock:
                        result = await self._invoke_delivery(record, intent)
            except asyncio.CancelledError:
                self._mark_unknown(intent, "cancelled")
                raise
            except Exception as exc:
                self._mark_unknown(intent, type(exc).__name__)
                _log(
                    "error",
                    "Telegram 里程碑投影结果不确定："
                    f"operation_id={operation_id}, "
                    f"milestone_id={milestone_id}, "
                    f"error={type(exc).__name__}",
                )
                return
            if _milestone_delivery_failed(result):
                rejected = self.coordinator.reject_milestone_delivery(
                    intent.plugin_id,
                    operation_id,
                    milestone_id,
                    "telegram_rejected",
                )
                if rejected.attempt_count < 3:
                    continue
                return
            if not _milestone_delivery_succeeded(result):
                self._mark_unknown(intent, "invalid_delivery_result")
                return
            try:
                target = _milestone_delivery_target(result, record)
            except (TypeError, ValueError, OverflowError):
                self._mark_unknown(intent, "invalid_delivery_target")
                return
            if target is not None:
                try:
                    self.coordinator.record_milestone_delivery_target(
                        intent.plugin_id,
                        operation_id,
                        milestone_id,
                        target[0],
                        target[1],
                    )
                except Exception as exc:
                    durable = self.coordinator.get_milestone(
                        operation_id, milestone_id
                    )
                    if (
                        durable is None
                        or durable.delivered_message_id is None
                    ):
                        self._mark_unknown(intent, type(exc).__name__)
                        return
            try:
                self.coordinator.complete_milestone_delivery(
                    intent.plugin_id,
                    operation_id,
                    milestone_id,
                )
            except Exception as exc:
                durable = self.coordinator.get_milestone(
                    operation_id, milestone_id
                )
                if durable is not None and durable.delivery_state == "delivered":
                    return
                if durable is not None and durable.delivered_message_id is not None:
                    try:
                        self.coordinator.complete_milestone_delivery(
                            intent.plugin_id,
                            operation_id,
                            milestone_id,
                        )
                    except Exception:
                        _log(
                            "error",
                            "Telegram 里程碑目标已记录但封口待恢复："
                            f"operation_id={operation_id}, "
                            f"milestone_id={milestone_id}",
                        )
                    return
                self._mark_unknown(intent, type(exc).__name__)
            return

    async def _invoke_delivery(self, record, intent):
        result = self.delivery(
            record,
            intent.mode,
            intent.photo_url or None,
            intent.text,
        )
        if inspect.isawaitable(result):
            result = await result
        return result

    def _mark_unknown(self, intent, error_code):
        current = self.coordinator.get_milestone(
            intent.operation_id, intent.milestone_id
        )
        if current is None or current.delivery_state != "delivering":
            return
        try:
            self.coordinator.mark_milestone_delivery_unknown(
                intent.plugin_id,
                intent.operation_id,
                intent.milestone_id,
                error_code,
            )
        except Exception:
            pass

    async def drain(self, timeout: float | None = None) -> bool:
        deadline = (
            asyncio.get_running_loop().time() + max(0, float(timeout))
            if timeout is not None
            else None
        )
        while self._tasks:
            tasks = tuple(self._tasks)
            remaining = (
                max(0, deadline - asyncio.get_running_loop().time())
                if deadline is not None
                else None
            )
            done, pending = await asyncio.wait(tasks, timeout=remaining)
            for task in done:
                try:
                    task.result()
                except (asyncio.CancelledError, Exception):
                    pass
            if pending and deadline is not None:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.sleep(0)
                return False
            await asyncio.sleep(0)
        return True


def _milestone_delivery_failed(result) -> bool:
    if isinstance(result, Mapping):
        return result.get("accepted") is False
    return result is False


def _milestone_delivery_succeeded(result) -> bool:
    if isinstance(result, Mapping):
        return result.get("accepted") is True
    return result is True


def _milestone_delivery_target(
    result,
    record: OperationRecord,
) -> tuple[int, str] | None:
    del record
    if not isinstance(result, Mapping):
        return None
    raw_message_id = result.get("message_id")
    raw_message_kind = result.get("message_kind")
    message_id_empty = raw_message_id is None or (
        isinstance(raw_message_id, str) and not raw_message_id.strip()
    )
    message_kind = str(raw_message_kind or "").strip().casefold()
    message_kind_empty = not message_kind
    if message_id_empty and message_kind_empty:
        return None
    if message_id_empty or message_kind_empty:
        raise ValueError("milestone delivery target is incomplete")
    if isinstance(raw_message_id, bool):
        raise ValueError("milestone delivery message ID is invalid")
    if isinstance(raw_message_id, int):
        message_id = raw_message_id
    elif isinstance(raw_message_id, str) and re.fullmatch(
        r"[1-9][0-9]*", raw_message_id.strip()
    ):
        message_id = int(raw_message_id.strip())
    else:
        raise ValueError("milestone delivery message ID is invalid")
    if message_id <= 0 or message_kind not in {"text", "photo"}:
        raise ValueError("milestone delivery target is invalid")
    return message_id, message_kind


def _milestone_delivery_result(
    message_id: int | None,
    message_kind: str,
) -> dict:
    result = {"accepted": True}
    if message_id is not None:
        result.update({
            "message_id": int(message_id),
            "message_kind": str(message_kind),
        })
    return result


def _milestone_title(text: str) -> str:
    first_line = str(text or "").splitlines()[0].strip()
    return first_line.removeprefix("🎬").strip() or "未知作品"


async def deliver_operation_milestone(
    application,
    record_or_chat_id,
    mode_or_photo_url,
    photo_url_or_text,
    text: str | None = None,
) -> bool | dict:
    if isinstance(record_or_chat_id, OperationRecord):
        record = record_or_chat_id
        chat_id = record.chat_id
        mode = str(mode_or_photo_url or "identity").casefold()
        photo_url = str(photo_url_or_text or "") or None
        rendered_text = str(text or "")
    else:
        record = None
        chat_id = int(record_or_chat_id)
        mode = "identity"
        photo_url = str(mode_or_photo_url or "") or None
        rendered_text = str(photo_url_or_text or "")

    operation_id = record.operation_id if record is not None else ""
    if operation_id:
        set_diagnostic_context(operation_id=operation_id)

    def log_delivery(event_name, status, action, *, result=None, error=None):
        logger = init.logger
        if logger is None:
            return
        fields = {
            "stage": "telegram_milestone",
            "status": status,
            "input": {
                "operation_id": operation_id or None,
                "chat_id": chat_id,
                "mode": mode,
                "existing_message_id": (
                    record.message_id if record is not None else None
                ),
            },
            "user_surface": {
                "direction": "outgoing",
                "action": action,
                "text": rendered_text,
                "photo_url": photo_url,
            },
        }
        if result is not None:
            fields["output"] = dict(result) if isinstance(result, dict) else {"accepted": result}
        if error is not None:
            fields.setdefault("output", {})["error_type"] = type(error).__name__
        method = logger.error if status == "failed" else logger.info
        method(
            "Telegram 里程碑消息发送失败"
            if status == "failed" else
            "Telegram 里程碑消息已送达"
            if status == "completed" else
            "开始投递 Telegram 里程碑消息",
            event_name=event_name,
            diagnostic_fields=fields,
        )

    def complete_delivery(message_id, message_kind, action):
        result = _milestone_delivery_result(message_id, message_kind)
        log_delivery(
            "telegram.milestone.delivery.completed",
            "completed",
            action,
            result=result,
        )
        return result

    initial_action = (
        "edit_message"
        if mode == "stage" and record is not None and record.message_id is not None
        else "send_message"
        if mode == "stage"
        else "edit_photo"
        if record is not None and record.message_id is not None
        else "send_photo"
    )
    log_delivery(
        "telegram.milestone.delivery.started",
        "started",
        initial_action,
    )

    if mode == "stage":
        if record is not None and record.message_id is not None:
            try:
                if record.message_kind == "photo":
                    await application.bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=record.message_id,
                        caption=rendered_text[:1024],
                        reply_markup=None,
                    )
                else:
                    await application.bot.edit_message_text(
                        chat_id=chat_id,
                        message_id=record.message_id,
                        text=rendered_text,
                        reply_markup=None,
                    )
                return complete_delivery(
                    record.message_id,
                    record.message_kind or "text",
                    "edit_message",
                )
            except BadRequest as exc:
                if _message_not_modified(exc):
                    return complete_delivery(
                        record.message_id,
                        record.message_kind or "text",
                        "edit_message",
                    )
                _log(
                    "warn",
                    "任务阶段封口编辑失败，改发新消息："
                    f"operation_id={record.operation_id}, "
                    f"message_id={record.message_id}, "
                    f"error={_render_error(exc)}",
                )
                await _clear_message_keyboard(application, record)
        try:
            sent = await application.bot.send_message(
                chat_id=chat_id,
                text=rendered_text,
            )
            return complete_delivery(
                getattr(sent, "message_id", None),
                "text",
                "send_message",
            )
        except BadRequest as exc:
            _log(
                "error",
                "任务阶段封口消息发送失败："
                f"chat_id={chat_id}, error={_render_error(exc)}",
            )
            log_delivery(
                "telegram.milestone.delivery.failed",
                "failed",
                "send_message",
                result=False,
                error=exc,
            )
            return {
                "accepted": False,
                "error_code": "telegram_bad_request",
            }

    poster_items = [{
        "number": 1,
        "title": _milestone_title(rendered_text),
        "poster_url": str(photo_url or ""),
    }]
    photo = None
    try:
        try:
            photo = await asyncio.to_thread(
                build_poster_grid,
                poster_items,
            )
        except Exception:
            if photo_url:
                poster_items[0]["poster_url"] = ""
                photo = await asyncio.to_thread(
                    build_poster_grid,
                    poster_items,
                )
            else:
                raise
    except Exception as exc:
        _log(
            "warn",
            "任务身份海报本地构建失败，降级为文本："
            f"chat_id={chat_id}, error={_render_error(exc)}",
        )
    if photo is not None:
        try:
            caption, _parse_mode = bounded_photo_caption(rendered_text, None)
            media = InputMediaPhoto(media=photo, caption=caption)
        except Exception as exc:
            _log(
                "warn",
                "任务身份海报本地组装失败，降级为文本："
                f"chat_id={chat_id}, error={_render_error(exc)}",
            )
            photo = None
    if photo is not None:
        if record is not None and record.message_id is not None:
            if record.message_kind == "photo":
                try:
                    await application.bot.edit_message_media(
                        chat_id=chat_id,
                        message_id=record.message_id,
                        media=media,
                        reply_markup=None,
                    )
                    return complete_delivery(
                        record.message_id,
                        "photo",
                        "edit_photo",
                    )
                except BadRequest as exc:
                    if _message_not_modified(exc):
                        return complete_delivery(
                            record.message_id,
                            "photo",
                            "edit_photo",
                        )
                    _log(
                        "warn",
                        "任务身份海报编辑失败，改发新消息："
                        f"operation_id={record.operation_id}, "
                        f"message_id={record.message_id}, "
                        f"error={_render_error(exc)}",
                    )
            await _clear_message_keyboard(application, record)
        try:
            sent = await application.bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
            )
        except BadRequest as exc:
            _log(
                "warn",
                "任务身份海报被 Telegram 拒绝，降级为文本："
                f"chat_id={chat_id}, error={_render_error(exc)}",
            )
        else:
            return complete_delivery(
                getattr(sent, "message_id", None),
                "photo",
                "send_photo",
            )
    try:
        sent = await application.bot.send_message(
            chat_id=chat_id,
            text=rendered_text,
        )
    except BadRequest as exc:
        _log(
            "error",
            "任务身份消息发送失败："
            f"chat_id={chat_id}, error={_render_error(exc)}",
        )
        log_delivery(
            "telegram.milestone.delivery.failed",
            "failed",
            "send_message",
            result=False,
            error=exc,
        )
        return {
            "accepted": False,
            "error_code": "telegram_bad_request",
        }
    return complete_delivery(
        getattr(sent, "message_id", None),
        "text",
        "send_message",
    )


class OperationReportSink:
    def __init__(self, coordinator, router=None):
        self.coordinator = coordinator
        self.router = router
        self._listener = None
        self._lock_factory = None
        self._pending: dict[str, OperationRecord] = {}
        self._pending_segment_ids: dict[str, str] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()
        self._coalesce_signals: dict[str, asyncio.Event] = {}

    def attach(self, listener, lock_factory=None):
        self._listener = listener
        self._lock_factory = lock_factory

    async def seal(
        self,
        plugin_id: str,
        operation_id: str,
        role: str,
    ) -> dict:
        active = self.coordinator.get_active_segment(operation_id)
        if (
            active is not None
            and active.state == "creating"
            and active.owner_plugin_id == str(plugin_id)
            and active.role == str(role)
            and self._listener is not None
        ):
            current = self._workers.get(operation_id)
            if (
                (current is None or current.done())
                and operation_id in self._pending
            ):
                current = self._ensure_worker(operation_id)
            if current is not None:
                await asyncio.shield(current)
        segment = self.coordinator.seal_segment(
            plugin_id,
            operation_id,
            role,
        )
        signal = self._coalesce_signals.get(operation_id)
        if signal is not None:
            signal.set()
        record = self.coordinator.get(operation_id)
        worker = None
        if segment.state != "sealed" and record is not None and self._listener is not None:
            current = self._workers.get(record.operation_id)
            if current is None or current.done():
                self._pending[record.operation_id] = record
                self._pending_segment_ids[record.operation_id] = segment.segment_id
                current = self._ensure_worker(record.operation_id)
            worker = current
        if worker is not None:
            await asyncio.shield(worker)
        sealed = self.coordinator.get_segment(segment.segment_id)
        state = sealed.state if sealed is not None else ""
        return {
            "accepted": state == "sealed",
            "segment": {
                "segment_id": segment.segment_id,
                "generation": segment.generation,
                "state": state,
            },
        }

    async def __call__(self, plugin_id: str, report: dict) -> dict:
        unavailable = self._unavailable_handoff(report)
        if unavailable is not None:
            return unavailable
        operation_id = (
            str(report.get("operation_id") or "")
            if isinstance(report, dict)
            else ""
        )
        operation_lock = (
            self._lock_factory(operation_id)
            if (
                self._lock_factory is not None
                and isinstance(report, dict)
                and report.get("segment") is not None
                and not self.coordinator.has_nonlegacy_message_segments(
                    operation_id
                )
            )
            else None
        )
        if operation_lock is None:
            return self._accept_report(plugin_id, report)
        # First native-segment adoption and legacy Telegram delivery share one
        # per-operation boundary. Later reports retain the coalesced,
        # non-blocking update path once native ownership is durable.
        async with operation_lock:
            return self._accept_report(plugin_id, report)

    def _accept_report(self, plugin_id: str, report: dict) -> dict:
        segment = None
        if isinstance(report, dict) and report.get("segment") is not None:
            record, segment = self.coordinator.accept_segment_report(
                plugin_id,
                report,
            )
        else:
            record = self.coordinator.report(plugin_id, report)
        try:
            submitted_revision = int(report.get("revision"))
        except (TypeError, ValueError):
            submitted_revision = 0
        accepted = (
            submitted_revision == record.revision
            and str(plugin_id) == record.plugin_id
            and int(report.get("chat_id") or 0) == record.chat_id
            and int(report.get("user_id") or 0) == record.user_id
            and str(report.get("state") or "") == record.state
            and str(report.get("stage") or "") == record.stage
            and str(report.get("control") or "") == record.control
            and str(report.get("next_plugin_id") or "")
            == record.next_plugin_id
        )
        silent = (
            isinstance(report.get("details"), dict)
            and report["details"].get("telegram_visibility") == "silent"
        )
        if (
            accepted
            and segment is None
            and (record.state == "handed_off" or report.get("segment") is not None)
            and self.coordinator.has_message_segments(record.operation_id)
        ):
            silent = True
        if accepted and not silent and self._listener is not None:
            pending = self._pending.get(record.operation_id)
            if pending is None or record.revision >= pending.revision:
                self._pending[record.operation_id] = record
                self._pending_segment_ids[record.operation_id] = (
                    segment.segment_id if segment is not None else ""
                )
            self._ensure_worker(record.operation_id)
        response = {
            "accepted": accepted,
            "operation_id": record.operation_id,
            "state": record.state,
            "revision": record.revision,
        }
        # Piggyback routing hints on an already required ownership receipt.
        # A positive hint never authorizes a later handoff or provider call.
        if accepted and self.router is not None and record.state == "running":
            if plugin_id == "download" and record.stage == "downloaded":
                response["rename_available"] = self.router.plugin_route("rename") is not None
            if plugin_id == "rename" and record.stage == "organizing":
                capabilities = getattr(getattr(self.router, "snapshot", None), "capabilities", None)
                if isinstance(capabilities, Mapping):
                    response["caption_available"] = "subtitle.caption" in capabilities
        if segment is not None:
            response["segment"] = {
                "segment_id": segment.segment_id,
                "generation": segment.generation,
                "state": segment.state,
            }
        return response

    def _unavailable_handoff(self, report: dict) -> dict | None:
        if (
            self.router is None
            or not isinstance(report, dict)
            or str(report.get("state") or "") != "handed_off"
        ):
            return None
        target = str(report.get("next_plugin_id") or "").strip()
        if not target:
            return None
        current = self.coordinator.get(
            str(report.get("operation_id") or "")
        )
        if current is not None:
            try:
                submitted_revision = int(report.get("revision"))
            except (TypeError, ValueError):
                submitted_revision = 0
            if (
                submitted_revision <= current.revision
                or current.state in TERMINAL_STATES
            ):
                return None
        if self.router.plugin_route(target) is not None:
            return None
        return {
            "accepted": False,
            "operation_id": str(report.get("operation_id") or ""),
            "state": current.state if current is not None else "",
            "revision": current.revision if current is not None else 0,
            "error_code": "handoff_target_unavailable",
            "target_plugin_id": target,
        }

    def _ensure_worker(self, operation_id: str):
        current = self._workers.get(operation_id)
        if current is not None and not current.done():
            return current
        task = asyncio.create_task(
            self._render_pending(operation_id),
            name=f"telepiplex-operation-render-{operation_id}",
        )
        self._coalesce_signals[operation_id] = asyncio.Event()
        self._workers[operation_id] = task
        self._tasks.add(task)
        task.add_done_callback(
            lambda completed, key=operation_id: self._worker_done(
                key, completed
            )
        )
        return task

    async def _render_pending(self, operation_id: str):
        segment_id = self._pending_segment_ids.get(operation_id, "")
        segment = (
            self.coordinator.get_segment(segment_id)
            if segment_id
            else None
        )
        if (
            segment is not None
            and segment.state == "open"
            and segment.message_id is not None
        ):
            signal = self._coalesce_signals.get(operation_id)
            if signal is not None:
                try:
                    async with asyncio.timeout(
                        OPERATION_PROJECTION_COALESCE_SECONDS
                    ):
                        await signal.wait()
                except TimeoutError:
                    pass
        while True:
            record = self._pending.pop(operation_id, None)
            segment_id = self._pending_segment_ids.pop(operation_id, "")
            if record is None:
                return
            # The queued segment is the delivery address.  Do not let a
            # delayed listener resolve whichever segment happens to be active.
            if record.active_segment_id != segment_id:
                record = replace(record, active_segment_id=segment_id)
            if segment_id:
                segment = self.coordinator.get_segment(segment_id)
                if (
                    segment is not None
                    and segment.state == "sealed"
                    and segment.rendered_revision >= record.revision
                ):
                    continue
            try:
                result = self._listener(record)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log(
                    "error",
                    "Feature 任务状态渲染失败："
                    f"operation_id={record.operation_id}, "
                    f"error={type(exc).__name__}",
                )

    def _worker_done(self, operation_id: str, task: asyncio.Task):
        if self._workers.get(operation_id) is task:
            self._workers.pop(operation_id, None)
            self._coalesce_signals.pop(operation_id, None)
        self._tasks.discard(task)
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass
        if operation_id in self._pending and self._listener is not None:
            self._ensure_worker(operation_id)

    async def drain(self, timeout: float | None = None) -> bool:
        deadline = (
            asyncio.get_running_loop().time() + max(0, float(timeout))
            if timeout is not None
            else None
        )
        while self._tasks or self._pending:
            for operation_id in tuple(self._pending):
                self._ensure_worker(operation_id)
            tasks = tuple(self._tasks)
            if not tasks:
                await asyncio.sleep(0)
                continue
            remaining = (
                max(0, deadline - asyncio.get_running_loop().time())
                if deadline is not None
                else None
            )
            done, pending = await asyncio.wait(tasks, timeout=remaining)
            for task in done:
                try:
                    task.result()
                except (asyncio.CancelledError, Exception):
                    pass
            if pending and deadline is not None:
                self._pending.clear()
                self._pending_segment_ids.clear()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.sleep(0)
                return False
            await asyncio.sleep(0)
        return True


class OperationProjectionLifecycle:
    """Own operation and milestone Telegram projections as one lifecycle."""

    def __init__(self, operation_sink, milestone_sink):
        self.operation_sink = operation_sink
        self.milestone_sink = milestone_sink

    def attach(
        self,
        operation_delivery,
        milestone_delivery,
        lock_factory=None,
    ):
        self.operation_sink.attach(operation_delivery, lock_factory)
        self.milestone_sink.attach(milestone_delivery, lock_factory)

    async def start(self):
        await self.milestone_sink.start()

    async def drain(self, timeout: float | None = None) -> bool:
        results = await asyncio.gather(
            self.operation_sink.drain(timeout=timeout),
            self.milestone_sink.drain(timeout=timeout),
        )
        return all(results)


async def repair_rejected_callback(update, context):
    """Repair the owned source card, never clear a newer keyboard by accident."""
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    try:
        await query.answer("此按钮已失效，请使用当前任务消息。")
    except Exception:
        pass
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    message_id = getattr(getattr(query, "message", None), "message_id", None)
    if coordinator is None or not isinstance(message_id, int):
        return
    record = coordinator.find_message_operation(
        update.effective_chat.id, update.effective_user.id, message_id,
    )
    if record is None:
        return
    async with operation_render_lock(context.application, record.operation_id):
        current = coordinator.get(record.operation_id)
        segment = coordinator.get_active_segment(record.operation_id)
        if current is None:
            return
        if (
            current.state not in TERMINAL_STATES
            and segment is not None and segment.message_id == message_id
            and segment.state == "open"
        ):
            coordinator.invalidate_segment_projection(
                segment.segment_id, owner_plugin_id=segment.owner_plugin_id,
                generation=segment.generation, message_id=message_id,
            )
            await _render_operation_segment_locked(
                context.application, context.application.bot_data.get(ROUTER_KEY),
                current.operation_id, segment.segment_id,
            )
            return
        if (
            current.state not in TERMINAL_STATES
            and not coordinator.has_nonlegacy_message_segments(current.operation_id)
            and current.message_id == message_id
        ):
            await _render_operation_locked(
                context.application, context.application.bot_data.get(ROUTER_KEY), current,
            )
            return
        from app.runtime.message_cleanup import deliver_message_cleanup, wake_message_cleanup

        cleanup = coordinator.queue_message_cleanup(
            current.operation_id, message_id, reason="stale_callback",
        )
        await deliver_message_cleanup(context.application, cleanup, lock_held=True)
        wake_message_cleanup(context.application)


def scan_feedback(update, coordinator, receipt):
    if receipt.operation_id and coordinator is not None:
        record = coordinator.get(receipt.operation_id)
        if (record is not None and record.plugin_id == "sync"
                and (record.chat_id, record.user_id) == (update.effective_chat.id, update.effective_user.id)):
            return record.status_text or receipt.text
    return receipt.text


async def render_manual_scan(application, record, menu_id):
    """Attach the scan to its menu unless a background report already owns a message."""
    coordinator = application.bot_data[COORDINATOR_KEY]
    async with operation_render_lock(application, record.operation_id):
        current = coordinator.get(record.operation_id)
        if current.message_id is None:
            coordinator.set_message_id_if_current(current.operation_id, "sync", current.revision, menu_id, "text")
            current = coordinator.get(current.operation_id)
        if current.message_id != menu_id:
            return False
        await _render_operation_locked(application, application.bot_data.get(ROUTER_KEY), current)
        return True


async def operation_gate(update, context):
    from app.runtime.next_actions import CALLBACK_PREFIX, NEXT_ACTIONS_KEY

    query = getattr(update, "callback_query", None)
    if query is not None and str(getattr(query, "data", "")).startswith(CALLBACK_PREFIX):
        worker = context.application.bot_data.get(NEXT_ACTIONS_KEY)
        if worker is not None and init.check_user(update.effective_user.id):
            await worker.callback(update)
        raise ApplicationHandlerStop
    update_id = getattr(update, "update_id", None)
    set_diagnostic_context(
        trace_id=f"TG-{update_id}" if update_id is not None else new_trace_id(),
        span_id=None,
        parent_span_id=None,
        operation_id=None,
        request_id=f"telegram-update:{update_id}" if update_id is not None else None,
        incident_id=None,
    )
    _log_incoming_telegram_interaction(update)
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None:
        return
    bot_data = getattr(context.application, "bot_data", {})
    coordinator = bot_data.get(COORDINATOR_KEY)
    if coordinator is None:
        return
    # A completed manual scan can own the menu, or a different message if
    # the terminal report arrived first. Check the original choice in both cases.
    if str(getattr(query, "data", "")).startswith("sync:scan:") and init.check_user(user.id):
        previous = actions_for(context.application).get(message_key(update, "scan"))
        if previous:
            await answer_button(query, scan_feedback(update, coordinator, previous))
            raise ApplicationHandlerStop
    record = coordinator.active(int(chat.id), int(user.id))
    if record is not None and await expire_interaction(context.application, record):
        # Timed-out prompts must not consume the next command, or route a late
        # text reply through an unrelated Feature session.
        if query is None and not str(getattr(update.effective_message, "text", "") or "").lstrip().startswith("/"):
            raise ApplicationHandlerStop
        record = coordinator.active(int(chat.id), int(user.id))
    if record is None:
        query = getattr(update, "callback_query", None)
        if query is not None:
            data = str(getattr(query, "data", "") or "")
            message_id = getattr(getattr(query, "message", None), "message_id", None)
            known = (
                coordinator.find_message_operation(chat.id, user.id, message_id)
                if isinstance(message_id, int) else None
            )
            if _decode_segment_callback(data) is not None or known is not None:
                await repair_rejected_callback(update, context)
                raise ApplicationHandlerStop
        return
    set_diagnostic_context(operation_id=record.operation_id)

    query = getattr(update, "callback_query", None)
    if query is not None:
        data = str(getattr(query, "data", "") or "")
        control = _CONTROL_RE.fullmatch(data)
        if control is not None and control.group("operation_id") == record.operation_id:
            return
        encoded_segment_callback = _decode_segment_callback(data)
        if encoded_segment_callback is not None:
            raw_data, segment_generation, callback_generation = (
                encoded_segment_callback
            )
            segment = coordinator.get_active_segment(record.operation_id)
            router = bot_data.get(ROUTER_KEY)
            allowed = {
                str(button.callback_data)
                for row in _feature_status_rows(record, router)
                for button in row
            }
            callback_message_id = getattr(
                getattr(query, "message", None), "message_id", None
            )
            claimed = None
            if segment is not None and raw_data in allowed:
                busy_text = _segment_callback_busy_text(segment, raw_data)
                claimed = coordinator.claim_segment_callback(
                    record.plugin_id,
                    record.operation_id,
                    message_id=callback_message_id,
                    segment_generation=segment_generation,
                    callback_generation=callback_generation,
                    callback_token=raw_data,
                    busy_text=busy_text,
                )
            if claimed is not None:
                schedule_callback_feedback(
                    update,
                    context.application,
                    record,
                    claimed,
                )
                return
            if (segment is not None and segment.callback_state == "busy"
                    and callback_dispatch_data(update, coordinator) == raw_data):
                await answer_button(query, segment.callback_busy_text or CALLBACK_ACK)
                raise ApplicationHandlerStop
            await repair_rejected_callback(update, context)
            raise ApplicationHandlerStop
        running_interaction = bool(
            record.state == "running"
            and record.stage == "prowlarr_search"
            and record.details.get("allow_running_callbacks") is True
        )
        if record.state == "awaiting_input" or running_interaction:
            router = bot_data.get(ROUTER_KEY)
            allowed = {
                str(button.callback_data)
                for row in _feature_status_rows(record, router)
                for button in row
            }
            callback_message_id = getattr(
                getattr(query, "message", None), "message_id", None
            )
            if (
                data in allowed
                and record.message_id is not None
                and callback_message_id == record.message_id
            ):
                return
        await repair_rejected_callback(update, context)
        raise ApplicationHandlerStop

    message = getattr(update, "effective_message", None)
    text = str(getattr(message, "text", "") or "")
    if text and not text.lstrip().startswith("/"):
        if operation_accepts_text(
            bot_data,
            record,
            int(chat.id),
            int(user.id),
        ):
            return
        reply_text = getattr(message, "reply_text", None)
        if callable(reply_text):
            await reply_text("当前任务未结束，请先完成或取消。")
    raise ApplicationHandlerStop


_PENDING_DOWNLOAD = "telepiplex_download_pending"


async def show_pending_delivery(application, operation_id, user_id, text):
    """Make the provisional owner's cancel control reachable after segment sealing."""
    async with operation_render_lock(application, operation_id):
        record = application.bot_data[COORDINATOR_KEY].get(operation_id)
        if (not record or record.user_id != user_id or record.plugin_id != "download"
                or record.control != "cancel" or record.state in TERMINAL_STATES
                or record.stage not in {"handoff_rename", "downloaded", "cleaning_files"}):
            return False
        pending = application.bot_data.setdefault(_PENDING_DOWNLOAD, {})
        if operation_id in pending:
            return True
        button = InlineKeyboardButton("取消后续处理", callback_data=f"host-operation:cancel:{operation_id}")
        message = await application.bot.send_message(chat_id=record.chat_id, text=text,
            reply_markup=InlineKeyboardMarkup([[button]]))
        pending[operation_id] = message.message_id
        return True


async def operation_control_callback(update, context):
    """Claim native controls against the exact card before any asynchronous work."""
    query = update.callback_query
    data = str(getattr(query, "data", "") or "")
    match = _CONTROL_RE.fullmatch(data)
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    record = coordinator.get(match.group("operation_id")) if match and coordinator else None
    if record is None or (
        record.chat_id != int(update.effective_chat.id)
        or record.user_id != int(update.effective_user.id)
    ):
        await _dispatch_operation_control(update, context)
        return
    segment = coordinator.get_active_segment(record.operation_id)
    native = coordinator.has_nonlegacy_message_segments(record.operation_id)
    message_id = getattr(getattr(query, "message", None), "message_id", None)
    if (message_id is not None and match.group("action") == "cancel"
            and match.group("segment_generation") is None and record.plugin_id == "download"
            and record.control == "cancel" and record.stage in {"handoff_rename", "downloaded", "cleaning_files"}
            and context.application.bot_data.get(_PENDING_DOWNLOAD, {}).get(record.operation_id) == message_id):
        await _dispatch_operation_control(update, context)
        return
    if (record.operation_id in context.application.bot_data.get(_PENDING_DOWNLOAD, {})
            and match.group("segment_generation") is None):
        await repair_rejected_callback(update, context)
        return
    if not native:
        if record.message_id is not None and (
            message_id != record.message_id
            or not coordinator.owns_message(record.operation_id, record.message_id)
        ):
            await repair_rejected_callback(update, context)
            return
        await _dispatch_operation_control(update, context)
        return
    if (segment is not None and segment.callback_state == "busy" and segment.callback_token == data
            and segment.message_id == message_id):
        await answer_button(query, segment.callback_busy_text or CALLBACK_ACK)
        return
    claimed = None
    if (
        segment is not None
        and segment.role != "legacy"
        and segment.callback_state == "idle"
        and match.group("segment_generation") is not None
        and record.control == _COMPACT_CONTROL_ACTIONS.get(match.group("action"), match.group("action"))
    ):
        claimed = coordinator.claim_segment_callback(
            record.plugin_id, record.operation_id,
            message_id=message_id,
            segment_generation=int(match.group("segment_generation"), 16),
            callback_generation=int(match.group("callback_generation"), 16),
            callback_token=data, busy_text="正在处理请求…",
        )
    if claimed is None:
        await repair_rejected_callback(update, context)
        return
    schedule_callback_feedback(
        update, context.application, record, claimed, acknowledge=False,
    )
    try:
        await _dispatch_operation_control(update, context)
    finally:
        async def finish_claim():
            async with operation_render_lock(context.application, record.operation_id):
                released = coordinator.release_segment_callback(
                    record.plugin_id, record.operation_id, message_id=message_id,
                    segment_generation=claimed.generation,
                    callback_generation=claimed.callback_generation,
                    callback_token=data,
                )
            if released is not None:
                current = coordinator.get(record.operation_id)
                if current is not None:
                    await render_operation(
                        context.application, context.application.bot_data.get(ROUTER_KEY), current,
                    )

        # Cancellation must not strand the persisted claim behind a busy writer.
        finish = asyncio.create_task(finish_claim(), name="telepiplex-control-release")
        interrupted = False
        while True:
            try:
                await asyncio.shield(finish)
                break
            except asyncio.CancelledError:
                if finish.cancelled():
                    raise
                interrupted = True
        if interrupted:
            raise asyncio.CancelledError


async def _dispatch_operation_control(update, context):
    query = update.callback_query
    match = _CONTROL_RE.fullmatch(str(getattr(query, "data", "") or ""))
    if match is None:
        await query.answer("操作无效，请使用最新任务消息中的按钮。")
        return
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    if coordinator is None:
        await query.answer("暂时无法操作任务，请稍后再试。")
        return
    record = coordinator.get(match.group("operation_id"))
    if record is None or (
        record.chat_id != int(update.effective_chat.id)
        or record.user_id != int(update.effective_user.id)
    ):
        await query.answer("任务状态已变化。请查看最新任务消息。")
        return
    if record.state in TERMINAL_STATES:
        await query.answer("任务已结束")
        await render_operation(context.application, None, record)
        return
    if record.state in _CONTROL_IN_PROGRESS_STATES:
        await query.answer("任务正在取消")
        await render_operation(context.application, None, record)
        return
    action = _COMPACT_CONTROL_ACTIONS.get(match.group("action"), match.group("action"))
    if action != record.control:
        await query.answer("任务状态已更新")
        await render_operation(context.application, None, record)
        return
    config_tasks = context.application.bot_data.get(CONFIG_OPERATION_TASKS_KEY)
    config_task = (
        config_tasks.get(record.operation_id)
        if isinstance(config_tasks, dict)
        else None
    )
    if action == "rollback" and isinstance(config_task, dict):
        config_task["cancel_event"].set()
        rolling = coordinator.report(record.plugin_id, {
            "operation_id": record.operation_id,
            "chat_id": record.chat_id,
            "user_id": record.user_id,
            "state": "rolling_back",
            "stage": "config_apply",
            "status_text": (
                "正在取消保存并恢复原配置…"
            ),
            "control": "",
            "revision": record.revision + 1,
            "details": dict(record.details),
        })
        await query.answer("正在恢复原配置…")
        await render_operation(context.application, None, rolling)
        return
    try:
        async with asyncio.timeout(3):
            await query.answer(CALLBACK_ACK)
    except Exception:
        # Telegram can expire the acknowledgement while the control is valid.
        pass
    # Answering a Telegram callback yields control.  A Feature handoff may be
    # accepted while that happens, so route the request from a fresh ownership
    # snapshot instead of the record used to validate the button.
    current = coordinator.get(record.operation_id)
    if current is None:
        return
    if current.state in TERMINAL_STATES or current.state in _CONTROL_IN_PROGRESS_STATES:
        await render_operation(context.application, None, current)
        return
    if current.control != action:
        await render_operation(context.application, None, current)
        return
    record = current
    router = context.application.bot_data.get(ROUTER_KEY)
    route = router.plugin_route(record.plugin_id) if router is not None else None
    if route is None:
        await interrupt_search(context.application, record)
        return

    try:
        result = None
        deadline_at = asyncio.get_running_loop().time() + 30
        seen_snapshots = set()
        seen_owners = set()
        while len(seen_snapshots) < 8 and len(seen_owners) < 4:
            dispatched = record
            dispatched_key = (dispatched.plugin_id, dispatched.revision)
            seen_snapshots.add(dispatched_key)
            seen_owners.add(dispatched.plugin_id)
            remaining = deadline_at - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("operation control deadline exceeded")
            try:
                async with asyncio.timeout_at(deadline_at):
                    result = await route.client.request(
                        "operation.control",
                        {
                            "operation_id": dispatched.operation_id,
                            "action": action,
                            "revision": dispatched.revision,
                        },
                        deadline=remaining,
                        idempotency_key=(
                            f"operation-control:{dispatched.operation_id}:{action}"
                        ),
                    )
            except Exception:
                latest = coordinator.get(dispatched.operation_id)
                next_route = (
                    router.plugin_route(latest.plugin_id)
                    if latest is not None and router is not None else None
                )
                if (
                    latest is not None
                    and (
                        latest.plugin_id != dispatched.plugin_id
                        or latest.revision != dispatched.revision
                    )
                    and latest.state not in TERMINAL_STATES
                    and latest.state not in _CONTROL_IN_PROGRESS_STATES
                    and latest.control == action
                    and next_route is not None
                    and (latest.plugin_id, latest.revision) not in seen_snapshots
                    and (
                        latest.plugin_id in seen_owners
                        or len(seen_owners) < 4
                    )
                ):
                    record = latest
                    route = next_route
                    continue
                raise
            latest = coordinator.get(dispatched.operation_id)
            ownership_changed = latest is not None and (
                latest.plugin_id != dispatched.plugin_id
                or latest.revision != dispatched.revision
            )
            if not (
                ownership_changed
                and latest.state not in TERMINAL_STATES
                and latest.state not in _CONTROL_IN_PROGRESS_STATES
                and latest.control == action
                and (latest.plugin_id, latest.revision) not in seen_snapshots
                and (
                    latest.plugin_id in seen_owners
                    or len(seen_owners) < 4
                )
            ):
                record = dispatched
                break
            next_route = (
                router.plugin_route(latest.plugin_id)
                if router is not None else None
            )
            if next_route is None:
                record = dispatched
                break
            record = latest
            route = next_route
        normalized = _normalize_control_result(record, result)
        from app.handlers.plugin_handler import handle_feature_result

        await handle_feature_result(update, context, route, normalized)
        # A missing, rejected or no-op reply must not strand the old search.
        # interrupt_search checks that ownership and revision are unchanged.
        if record.plugin_id == "search":
            await interrupt_search(context.application, record)
    except Exception as exc:
        _log(
            "error",
            "Feature 任务控制失败："
            f"operation_id={record.operation_id}, error={type(exc).__name__}",
        )
        if await interrupt_search(context.application, record):
            return
        try:
            await context.application.bot.send_message(
                chat_id=record.chat_id,
                text="未能确认操作结果。请查看最新任务消息后再试。",
            )
        except Exception:
            pass


def _normalize_control_result(record: OperationRecord, result: dict) -> dict:
    if not isinstance(result, dict):
        raise ValueError("operation control result must be an object")
    operation = result.get("operation") if isinstance(result.get("operation"), dict) else result
    base = {
        "operation_id": record.operation_id,
        "chat_id": record.chat_id,
        "user_id": record.user_id,
        "state": record.state,
        "stage": record.stage,
        "status_text": record.status_text,
        "control": record.control,
        "revision": record.revision,
        "details": dict(record.details),
    }
    for key in base:
        if key in operation:
            base[key] = operation[key]
    if isinstance(operation.get("segment"), dict):
        base["segment"] = operation["segment"]
    normalized = dict(result) if "operation" in result else {"actions": []}
    normalized.setdefault("actions", [])
    normalized["operation"] = base
    return normalized


def operation_markup(record: OperationRecord, router=None, *, segment=None):
    if record.state in TERMINAL_STATES:
        return None
    if segment is not None and (
        segment.callback_state == "busy" or segment.state == "sealing"
    ):
        return None
    rows = deduplicate_terminal_controls(
        _feature_status_rows(record, router, segment=segment)
    )
    explicit_control = any(
        button.text in set(_CONTROL_LABELS.values()) | {"取消"}
        for row in rows
        for button in row
    )
    if (
        record.state not in TERMINAL_STATES
        and record.control
        and not explicit_control
    ):
        label = _CONTROL_LABELS.get(record.control)
        callback_data = (
            f"{CONTROL_CALLBACK_PREFIX}{record.control}:{record.operation_id}"
        )
        if segment is not None and segment.role != "legacy":
            callback_data += f":{segment.generation:x}.{segment.callback_generation:x}"
            if len(callback_data.encode("utf-8")) > 64:
                compact_action = next((short for short, action in _COMPACT_CONTROL_ACTIONS.items()
                                       if action == record.control), record.control)
                callback_data = (
                    f"{CONTROL_CALLBACK_PREFIX}{compact_action}:{record.operation_id}:"
                    f"{segment.generation:x}.{segment.callback_generation:x}"
                )
        if label is not None and len(callback_data.encode("utf-8")) <= 64:
            rows.append([InlineKeyboardButton(label, callback_data=callback_data)])
    return InlineKeyboardMarkup(rows) if rows else None


def deduplicate_terminal_controls(rows):
    seen_callbacks = set()
    result = []
    for row in rows:
        buttons = []
        for button in row:
            callback_data = str(button.callback_data or "")
            if button.text in _TERMINAL_CONTROL_LABELS:
                if callback_data in seen_callbacks:
                    continue
                seen_callbacks.add(callback_data)
            buttons.append(button)
        if buttons:
            result.append(buttons)
    return result


def _feature_status_rows(record: OperationRecord, router, *, segment=None):
    if record.state != "awaiting_input" and not (
        record.state == "running"
        and record.details.get("allow_running_callbacks") is True
    ):
        return []
    keyboard = record.details.get("keyboard")
    if not isinstance(keyboard, list) or router is None:
        return []
    route = router.plugin_route(record.plugin_id)
    if route is None or route.plugin_id != record.plugin_id:
        return []
    namespaces = set(getattr(route.manifest, "callbacks", ()))
    rows = []
    for raw_row in keyboard[:10]:
        if not isinstance(raw_row, list):
            continue
        buttons = []
        for raw_button in raw_row[:8]:
            if not isinstance(raw_button, dict):
                continue
            text = str(raw_button.get("text") or "").strip()
            callback_data = str(raw_button.get("callback_data") or "")
            if (not callback_data and text and record.plugin_id == "search"
                    and record.stage == "release_confirmation"):
                if url := release_details_url(raw_button.get("url")):
                    buttons.append(InlineKeyboardButton(text, url=url))
                continue
            namespace, separator, _payload = callback_data.partition(":")
            rendered_callback_data = (
                _encode_segment_callback(callback_data, segment)
                if segment is not None
                else callback_data
            )
            if (
                text
                and separator
                and namespace in namespaces
                and len(rendered_callback_data.encode("utf-8")) <= 64
            ):
                buttons.append(InlineKeyboardButton(
                    text,
                    callback_data=rendered_callback_data,
                ))
        if buttons:
            rows.append(buttons)
    return rows


def _encode_segment_callback(callback_data: str, segment) -> str:
    return (
        f"~{int(segment.generation):x}."
        f"{int(segment.callback_generation):x}~{callback_data}"
    )


def _decode_segment_callback(value: str) -> tuple[str, int, int] | None:
    match = _SEGMENT_CALLBACK_RE.fullmatch(str(value or ""))
    if match is None:
        return None
    try:
        segment_generation = int(match.group("segment_generation"), 16)
        callback_generation = int(match.group("callback_generation"), 16)
    except ValueError:
        return None
    if segment_generation <= 0 or callback_generation <= 0:
        return None
    return match.group("data"), segment_generation, callback_generation


def callback_dispatch_data(update, coordinator) -> str | None:
    """Return the callback payload authorized by the operation gate.

    Telegram objects are immutable, so the gate cannot rewrite encoded
    segment callbacks in place.  For encoded callbacks, authorize the raw
    payload only after the coordinator proves that this exact click claimed
    the current segment generation and keyboard generation.
    """
    query = getattr(update, "callback_query", None)
    data = str(getattr(query, "data", "") or "")
    decoded = _decode_segment_callback(data)
    if decoded is None:
        return data
    if coordinator is None or query is None:
        return None
    raw_data, segment_generation, callback_generation = decoded
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None:
        return None
    record = coordinator.active(int(chat.id), int(user.id))
    if record is None:
        return None
    segment = coordinator.get_active_segment(record.operation_id)
    message_id = getattr(getattr(query, "message", None), "message_id", None)
    if (
        segment is None
        or segment.owner_plugin_id != record.plugin_id
        or segment.generation != segment_generation
        or segment.callback_generation != callback_generation + 1
        or segment.callback_state != "busy"
        or segment.callback_token != raw_data
        or segment.message_id != message_id
    ):
        return None
    return raw_data


async def release_callback_dispatch(update, application, coordinator):
    """Release the exact claimed callback after its Feature RPC finishes."""
    query = getattr(update, "callback_query", None)
    data = str(getattr(query, "data", "") or "")
    decoded = _decode_segment_callback(data)
    if decoded is None or coordinator is None or query is None:
        return None
    raw_data, segment_generation, callback_generation = decoded
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None:
        return None
    record = coordinator.active(int(chat.id), int(user.id))
    if record is None:
        return None
    message_id = getattr(getattr(query, "message", None), "message_id", None)
    async with operation_render_lock(application, record.operation_id):
        return coordinator.release_segment_callback(
            record.plugin_id,
            record.operation_id,
            message_id=message_id,
            segment_generation=segment_generation,
            callback_generation=callback_generation + 1,
            callback_token=raw_data,
        )


async def _render_claimed_segment_busy(application, record, segment) -> None:
    # Feedback is a projection writer too. Never let a delayed request run
    # concurrently with the latest business projection or a segment seal.
    async with operation_render_lock(application, record.operation_id):
        coordinator = application.bot_data.get(COORDINATOR_KEY)
        current = coordinator.get(record.operation_id) if coordinator else None
        live = coordinator.get_segment(segment.segment_id) if coordinator else None
        if (
            current is None or live is None
            or current.active_segment_id != live.segment_id
            or current.plugin_id != live.owner_plugin_id
            or current.state in TERMINAL_STATES
            or live.state != "open" or live.callback_state != "busy"
            or live.callback_generation != segment.callback_generation
            or live.callback_token != segment.callback_token
            or live.message_id != segment.message_id
            or live.business_revision != segment.business_revision
            or not coordinator.owns_message(record.operation_id, live.message_id)
        ):
            return
        busy_text = live.callback_busy_text or _segment_callback_busy_text(live)
        coordinator.invalidate_segment_projection(
            live.segment_id, owner_plugin_id=live.owner_plugin_id,
            generation=live.generation, message_id=live.message_id,
        )
        try:
            async with asyncio.timeout(SEGMENT_EDIT_TIMEOUT):
                if live.message_kind == "photo":
                    await application.bot.edit_message_caption(
                        chat_id=current.chat_id, message_id=live.message_id,
                        caption=busy_text, reply_markup={"inline_keyboard": []},
                    )
                else:
                    await application.bot.edit_message_text(
                        chat_id=current.chat_id, message_id=live.message_id,
                        text=busy_text, reply_markup={"inline_keyboard": []},
                    )
        except Exception as exc:
            if not _message_not_modified(exc):
                _log(
                    "warn",
                    "任务按钮已锁定，但处理提示未能刷新；继续分发本次点击："
                    f"operation_id={record.operation_id}, "
                    f"message_id={live.message_id}, error={_render_error(exc)}",
                )


def schedule_callback_feedback(update, application, record, segment, *, acknowledge=True):
    """Send callback feedback without delaying the claimed Feature dispatch."""
    bot_data = getattr(application, "bot_data", None)
    if not isinstance(bot_data, dict):
        raise RuntimeError("application bot_data is unavailable")
    tasks = bot_data.setdefault(CALLBACK_FEEDBACK_TASKS_KEY, set())
    if not isinstance(tasks, set):
        raise RuntimeError("callback feedback task registry is invalid")
    task = asyncio.create_task(
        _deliver_callback_feedback(update, application, record, segment, acknowledge=acknowledge),
        name=(
            "telepiplex-callback-feedback-"
            f"{record.operation_id}-{segment.segment_id}"
        ),
    )
    tasks.add(task)
    task.add_done_callback(
        lambda completed, owned=tasks: _callback_feedback_done(
            owned,
            completed,
        )
    )
    return task


def _callback_feedback_done(tasks, task):
    tasks.discard(task)
    try:
        task.exception()
    except (asyncio.CancelledError, Exception):
        pass


async def drain_callback_feedback(application, timeout: float | None = None) -> bool:
    bot_data = getattr(application, "bot_data", None)
    tasks = (
        bot_data.get(CALLBACK_FEEDBACK_TASKS_KEY)
        if isinstance(bot_data, dict)
        else None
    )
    if not isinstance(tasks, set):
        return True
    deadline = (
        asyncio.get_running_loop().time() + max(0, float(timeout))
        if timeout is not None
        else None
    )
    while tasks:
        snapshot = tuple(tasks)
        remaining = (
            max(0, deadline - asyncio.get_running_loop().time())
            if deadline is not None
            else None
        )
        done, pending = await asyncio.wait(snapshot, timeout=remaining)
        for task in done:
            try:
                task.result()
            except (asyncio.CancelledError, Exception):
                pass
        if pending and deadline is not None:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.sleep(0)
            return False
        await asyncio.sleep(0)
    return True


async def _deliver_callback_feedback(update, application, record, segment, *, acknowledge=True):
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    if acknowledge:
        try:
            async with asyncio.timeout(3):
                await query.answer(CALLBACK_ACK)
        except Exception:
            pass
    try:
        await _render_claimed_segment_busy(application, record, segment)
    finally:
        await reconcile_segment_projection(
            application,
            application.bot_data.get(ROUTER_KEY),
            record.operation_id,
            segment.segment_id,
            segment.generation,
            segment.message_id,
        )


def _segment_callback_busy_text(segment, callback_data="") -> str:
    if callback_data.startswith("search:cancel:") or callback_data == "search:exit":
        return "正在退出搜索…"
    if callback_data.startswith(("search:release_back:", "search:raw_back:")):
        return "正在返回搜索结果…"
    if callback_data.startswith("search:reselect:"):
        return "正在返回候选作品…"
    if callback_data.startswith("search:raw_sort:"):
        return "正在排序…"
    if callback_data.startswith("search:raw_path:"):
        return "正在打开下载确认页…"
    if callback_data.startswith("search:release_page:"):
        return "正在切换片源…"
    if callback_data.startswith("search:raw_page:"):
        return "正在翻页…"
    if callback_data.startswith("search:edition:"):
        choice = callback_data.rsplit(":", 1)[-1]
        if choice == "back":
            return "正在返回结果…" if segment.role == "search" else "正在返回…"
        if choice == "change":
            return "正在打开版本列表…"
        if choice.startswith("p"):
            return "正在翻页…"
        if segment.role == "search":
            return "正在显示全部片源…" if choice in {"all", "any"} else "正在切换版本…"
        return "正在确认版本…"
    if segment.role == "identity":
        return VERIFY_WORK
    if segment.role == "search":
        return PROCESS_RELEASE
    return CALLBACK_ACK


async def render_operation(application, _router, record: OperationRecord):
    async with operation_render_lock(application, record.operation_id):
        coordinator = application.bot_data.get(COORDINATOR_KEY)
        if coordinator is None:
            return None
        if record.plugin_id != "download" or record.state in TERMINAL_STATES:
            pending = application.bot_data.get(_PENDING_DOWNLOAD, {}).pop(record.operation_id, None)
            if pending is not None:
                try:
                    await application.bot.edit_message_text(
                        chat_id=record.chat_id, message_id=pending,
                        text=record.status_text if record.plugin_id == "download" else "下载完成，正在整理文件。",
                        reply_markup=None)
                except Exception:
                    pass  # A stale callback cannot regain ownership.
        segment_id = str(record.active_segment_id or "")
        segment = (
            coordinator.get_segment(segment_id)
            if segment_id
            else None
        )
        # Native segment snapshots fail closed.  Falling through to the global
        # cursor can resend a sealed projection or render a later segment.
        if segment_id:
            if segment is None:
                return None
            if segment.role != "legacy":
                if segment.owner_plugin_id != record.plugin_id:
                    return None
                return await _render_operation_segment_locked(
                    application,
                    _router,
                    record.operation_id,
                    segment.segment_id,
                )
            if coordinator.has_nonlegacy_message_segments(record.operation_id):
                return None
            current = coordinator.get(record.operation_id)
            if (
                current is None
                or current.active_segment_id != segment.segment_id
                or current.plugin_id != segment.owner_plugin_id
                or record.plugin_id != segment.owner_plugin_id
            ):
                return None
        elif coordinator.has_nonlegacy_message_segments(record.operation_id):
            return None
        return await _render_operation_locked(application, _router, record)


async def reconcile_segment_projection(
    application,
    router,
    operation_id: str,
    segment_id: str,
    generation: int,
    message_id: int,
):
    """Restore the exact durable segment after an out-of-order busy edit."""
    async with operation_render_lock(application, operation_id):
        coordinator = application.bot_data.get(COORDINATOR_KEY)
        if coordinator is None:
            return None
        segment = coordinator.get_segment(segment_id)
        if (
            segment is None
            or segment.generation != int(generation)
            or segment.message_id != int(message_id)
            or not coordinator.owns_message(operation_id, message_id)
        ):
            return None
        record = coordinator.get(operation_id)
        is_active = bool(
            record is not None
            and record.active_segment_id == segment.segment_id
            and record.plugin_id == segment.owner_plugin_id
        )
        if is_active and segment.callback_state == "busy":
            return segment.message_id
        if is_active:
            return await _render_operation_segment_locked(
                application,
                router,
                operation_id,
                segment_id,
            )
        return await _restore_inactive_segment_projection(
            application,
            record,
            segment,
        )


def _segment_text_styles(text, details):
    """Style plain-text headings without parsing provider titles as markup."""
    prefixes = details.get("bold_prefixes")
    if not isinstance(prefixes, list):
        return {}
    prefixes = [value for value in prefixes if isinstance(value, str) and value]
    entities = []
    offset = 0
    for line in text.splitlines(keepends=True):
        for prefix in prefixes:
            if line.startswith(prefix):
                entities.append(MessageEntity(
                    type=MessageEntity.BOLD, offset=offset, length=len(prefix.encode("utf-16-le")) // 2,
                ))
                break
        offset += len(line.encode("utf-16-le")) // 2
    return {"entities": entities} if entities else {}


async def _restore_inactive_segment_projection(application, record, segment):
    projection = segment.projection
    text = str(
        projection.get("status_text")
        or projection.get("text")
        or ""
    )
    if not text or segment.message_id is None or record is None:
        return segment.message_id
    details = projection.get("details")
    if not isinstance(details, Mapping):
        details = {}
    try:
        if segment.message_kind == "photo":
            caption, parse_mode = bounded_photo_caption(
                text,
                details.get("parse_mode"),
            )
            kwargs = {
                "chat_id": record.chat_id,
                "message_id": segment.message_id,
                "caption": caption,
                "reply_markup": None,
            }
            if parse_mode:
                kwargs["parse_mode"] = parse_mode
            await application.bot.edit_message_caption(**kwargs)
        else:
            await application.bot.edit_message_text(
                chat_id=record.chat_id,
                message_id=segment.message_id,
                text=text,
                reply_markup=None,
                **_segment_text_styles(text, details),
            )
    except Exception as exc:
        if not _message_not_modified(exc):
            _log(
                "warn",
                "迟到的 Telegram 点击反馈完成后未能恢复任务消息："
                f"operation_id={segment.operation_id}, "
                f"segment_id={segment.segment_id}, "
                f"message_id={segment.message_id}, "
                f"error={_render_error(exc)}",
            )
    return segment.message_id


async def _render_operation_segment_locked(
    application,
    router,
    operation_id: str,
    segment_id: str,
):
    coordinator = application.bot_data.get(COORDINATOR_KEY)
    if coordinator is None:
        return None
    segment = coordinator.get_segment(segment_id)
    record = coordinator.get(operation_id)
    if (
        segment is None
        or record is None
        or record.active_segment_id != segment.segment_id
        or record.plugin_id != segment.owner_plugin_id
    ):
        return None
    if segment.message_id is not None and not coordinator.owns_message(operation_id, segment.message_id):
        return None
    if segment.state == "delivery_uncertain":
        return segment.message_id
    if segment.delivery_state == "delivering":
        coordinator.mark_segment_delivery_uncertain(
            segment.segment_id,
            owner_plugin_id=segment.owner_plugin_id,
            generation=segment.generation,
        )
        return segment.message_id
    if (
        segment.state == "sealing"
        and segment.message_id is not None
        and segment.rendered_revision >= segment.business_revision
    ):
        await _clear_segment_controls(application, record, segment)
        sealed = coordinator.complete_segment_seal(
            segment.segment_id,
            owner_plugin_id=segment.owner_plugin_id,
            generation=segment.generation,
        )
        return sealed.message_id

    if segment.message_id is None:
        claimed = coordinator.claim_segment_delivery(
            segment.segment_id,
            owner_plugin_id=segment.owner_plugin_id,
            generation=segment.generation,
        )
        if claimed is None:
            return None
        sent_revision = claimed.business_revision
        sent_hash = claimed.projection_hash
        sent_record = coordinator.get(operation_id)
        if sent_record is None:
            return None
        try:
            message, message_kind = await _send_new_segment_message(
                application,
                router,
                sent_record,
                claimed,
            )
        except Exception:
            coordinator.mark_segment_delivery_uncertain(
                claimed.segment_id,
                owner_plugin_id=claimed.owner_plugin_id,
                generation=claimed.generation,
            )
            return None
        message_id = getattr(message, "message_id", None)
        if not isinstance(message_id, int) or message_id <= 0:
            return None
        try:
            bound = coordinator.bind_segment_message(
                claimed.segment_id,
                owner_plugin_id=claimed.owner_plugin_id,
                generation=claimed.generation,
                chat_id=sent_record.chat_id,
                message_id=message_id,
                message_kind=message_kind,
            )
        except Exception:
            await _discard_unbound_segment_message(
                application, sent_record.chat_id, message_id,
                operation_id=operation_id,
            )
            raise
        if bound is None:
            await _discard_unbound_segment_message(
                application, sent_record.chat_id, message_id,
                operation_id=operation_id,
            )
            coordinator.mark_segment_delivery_uncertain(
                claimed.segment_id, owner_plugin_id=claimed.owner_plugin_id,
                generation=claimed.generation,
            )
            return None
        coordinator.record_segment_rendered(
            bound.segment_id,
            owner_plugin_id=bound.owner_plugin_id,
            generation=bound.generation,
            business_revision=sent_revision,
            projection_hash=sent_hash,
        )

    edit_attempts = 0
    while True:
        segment = coordinator.get_segment(segment_id)
        record = coordinator.get(operation_id)
        if segment is None or record is None or segment.message_id is None:
            return None
        if segment.state == "delivery_uncertain":
            return segment.message_id
        if segment.delivery_state == "delivering":
            coordinator.mark_segment_delivery_uncertain(
                segment.segment_id,
                owner_plugin_id=segment.owner_plugin_id,
                generation=segment.generation,
            )
            return segment.message_id
        if (
            segment.rendered_revision >= segment.business_revision
            and segment.rendered_projection_hash == segment.projection_hash
        ):
            if segment.state == "sealing":
                await _clear_segment_controls(application, record, segment)
                segment = coordinator.complete_segment_seal(
                    segment.segment_id,
                    owner_plugin_id=segment.owner_plugin_id,
                    generation=segment.generation,
                )
            return segment.message_id
        if segment.rendered_projection_hash == segment.projection_hash:
            coordinator.record_segment_rendered(
                segment.segment_id,
                owner_plugin_id=segment.owner_plugin_id,
                generation=segment.generation,
                business_revision=segment.business_revision,
                projection_hash=segment.projection_hash,
            )
            continue
        markup = operation_markup(record, router, segment=segment)
        edit_included_controls = markup is not None
        try:
            async with asyncio.timeout(SEGMENT_EDIT_TIMEOUT):
                await _edit_segment_message(
                    application, record, segment,
                    markup=markup if edit_included_controls else {"inline_keyboard": []},
                )
        except Exception as exc:
            edit_attempts += 1
            _log(
                "warn",
                "已知任务消息编辑失败，将只重试同一消息游标："
                f"operation_id={record.operation_id}, "
                f"message_id={segment.message_id}, "
                f"attempt={edit_attempts}/{_SEGMENT_EDIT_MAX_ATTEMPTS}, "
                f"error={_render_error(exc)}",
            )
            if edit_attempts >= _SEGMENT_EDIT_MAX_ATTEMPTS:
                return segment.message_id
            await asyncio.sleep(0)
            continue
        edit_attempts = 0
        rendered = coordinator.record_segment_rendered(
            segment.segment_id,
            owner_plugin_id=segment.owner_plugin_id,
            generation=segment.generation,
            business_revision=segment.business_revision,
            projection_hash=segment.projection_hash,
        )
        if not edit_included_controls:
            _ack_segment_controls_cleared(coordinator, record.operation_id, segment.message_id)
        if rendered is None:
            continue
        if rendered.state == "sealing":
            # Seal can arrive while an open-segment edit is in flight. That
            # request may still carry old controls. Only compensate when the
            # actual edit included controls; otherwise its explicit empty
            # keyboard already acknowledged their removal.
            if edit_included_controls:
                await _clear_inflight_seal_controls(
                    application,
                    record,
                    rendered,
                )
            sealed = coordinator.complete_segment_seal(
                rendered.segment_id,
                owner_plugin_id=rendered.owner_plugin_id,
                generation=rendered.generation,
            )
            return sealed.message_id


async def _clear_inflight_seal_controls(application, record, segment):
    await _clear_segment_controls(application, record, segment)


async def _clear_segment_controls(application, record, segment):
    from app.runtime.message_cleanup import wake_message_cleanup

    coordinator = application.bot_data.get(COORDINATOR_KEY)
    if coordinator is not None and not coordinator.owns_message(record.operation_id, segment.message_id):
        return
    cleanup = coordinator.queue_message_cleanup(
        record.operation_id, segment.message_id, reason="seal",
    ) if coordinator is not None else None
    try:
        result = await application.bot.edit_message_reply_markup(
            chat_id=record.chat_id,
            message_id=segment.message_id,
            reply_markup=None,
        )
        if result is False or result is None:
            raise RuntimeError("cleanup_not_acknowledged")
    except Exception as exc:
        if not _message_not_modified(exc):
            if cleanup is not None:
                coordinator.fail_message_cleanup(
                    record.operation_id, segment.message_id,
                    error=type(exc).__name__, version=cleanup.version,
                )
                wake_message_cleanup(application)
            raise
    if cleanup is not None:
        coordinator.ack_message_cleanup(
            record.operation_id, segment.message_id, version=cleanup.version,
        )


def _ack_segment_controls_cleared(coordinator, operation_id, message_id):
    cleanup = coordinator.get_message_cleanup(operation_id, message_id)
    if cleanup is not None and cleanup.state == "pending":
        coordinator.ack_message_cleanup(operation_id, message_id, version=cleanup.version)


async def _send_new_segment_message(application, router, record, segment):
    text = record.status_text or TASK_STATUS.get(record.state, "暂时无法确认任务状态。")
    markup = operation_markup(record, router, segment=segment)
    if segment.presentation_kind == "text":
        return (
            await application.bot.send_message(
                chat_id=record.chat_id,
                text=text,
                reply_markup=markup,
                **_segment_text_styles(text, record.details),
            ),
            "text",
        )
    poster_items = _operation_poster_items(record.details)
    photo_url = _operation_photo_url(record.details)
    if (
        record.details.get("defer_photo_until_media") is True
        and record.details.get("identity_confirmed") is not True
        and not poster_items
        and not photo_url
    ):
        return (
            await application.bot.send_message(
                chat_id=record.chat_id,
                text=text,
                reply_markup=markup,
            ),
            "text",
        )
    caption, parse_mode = bounded_photo_caption(
        text,
        record.details.get("parse_mode"),
    )
    photo = await _segment_photo_media(record, upload_confirmed=True)
    kwargs = {
        "chat_id": record.chat_id,
        "photo": photo,
        "caption": caption,
        "reply_markup": markup,
    }
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    return await application.bot.send_photo(**kwargs), "photo"


async def _edit_segment_message(application, record, segment, *, markup):
    text = record.status_text or TASK_STATUS.get(record.state, "暂时无法确认任务状态。")
    if segment.presentation_kind == "text":
        if segment.message_kind == "photo":
            caption, parse_mode = bounded_photo_caption(
                text,
                record.details.get("parse_mode"),
            )
            caption_kwargs = {
                "chat_id": record.chat_id,
                "message_id": segment.message_id,
                "caption": caption,
                "reply_markup": markup,
            }
            if parse_mode:
                caption_kwargs["parse_mode"] = parse_mode
            try:
                await application.bot.edit_message_caption(
                    **caption_kwargs
                )
            except Exception as exc:
                if not _message_not_modified(exc):
                    raise
            return
        try:
            await application.bot.edit_message_text(
                chat_id=record.chat_id,
                message_id=segment.message_id,
                text=text,
                reply_markup=markup,
                **_segment_text_styles(text, record.details),
            )
        except Exception as exc:
            if not _message_not_modified(exc):
                raise
        return
    confirmed = record.details.get("identity_confirmed") is True
    poster_items = [] if confirmed else _operation_poster_items(record.details)
    photo_url = _operation_photo_url(record.details)
    if segment.message_kind == "text":
        if not poster_items and not photo_url and not confirmed:
            try:
                await application.bot.edit_message_text(
                    chat_id=record.chat_id,
                    message_id=segment.message_id,
                    text=text,
                    reply_markup=markup,
                )
            except Exception as exc:
                if not _message_not_modified(exc):
                    raise
            return
        await _promote_segment_text_to_photo(
            application,
            record,
            segment,
            text=text,
            markup=markup,
        )
        return
    caption, parse_mode = bounded_photo_caption(
        text,
        record.details.get("parse_mode"),
    )
    replace_media = bool(poster_items or photo_url or confirmed)
    if replace_media and segment.role == "identity":
        # A callback can redraw the same photo twice, first with controls locked
        # and again with the new keyboard. Only reuse an acknowledged edit.
        displayed = application.bot_data.setdefault(_IDENTITY_MEDIA_KEY, OrderedDict())
        target = (record.operation_id, record.chat_id, segment.message_id)
        image = projection_hash({
            "items": poster_items, "url": photo_url,
            "title": text.splitlines()[0] if not poster_items and not photo_url else "",
        })
        replace_media = displayed.get(target) != image
        if replace_media:
            # A timeout may mean Telegram already changed the picture.
            displayed.pop(target, None)
    if replace_media:
        try:
            result = await application.bot.edit_message_media(
                chat_id=record.chat_id,
                message_id=segment.message_id,
                media=InputMediaPhoto(
                    media=await _segment_photo_media(record),
                    caption=caption,
                    parse_mode=parse_mode,
                ),
                reply_markup=markup,
            )
            if (confirmed or poster_items) and (result is None or result is False):
                raise RuntimeError("identity_media_edit_not_acknowledged")
            if segment.role == "identity" and result is not None and result is not False:
                displayed[target] = image
                if len(displayed) > 64:
                    displayed.popitem(last=False)
            return
        except Exception as exc:
            if _message_not_modified(exc):
                return
            # A caption-only fallback would acknowledge the new identity while
            # leaving the candidate collage visible. Replace the media itself.
            if segment.role != "identity" or poster_items:
                raise
            _log("warn", "已确认海报链接编辑失败，改为上传所选作品海报："
                 f"operation_id={record.operation_id}, error={_render_error(exc)}")
            media = await asyncio.to_thread(
                build_identity_poster, text.splitlines()[0], photo_url,
            )
            try:
                result = await application.bot.edit_message_media(
                    chat_id=record.chat_id,
                    message_id=segment.message_id,
                    media=InputMediaPhoto(media=media, caption=caption, parse_mode=parse_mode),
                    reply_markup=markup,
                )
                if confirmed and (result is None or result is False):
                    raise RuntimeError("identity_media_edit_not_acknowledged")
            except Exception as fallback_exc:
                if not _message_not_modified(fallback_exc):
                    raise
            return
    try:
        await application.bot.edit_message_caption(
            chat_id=record.chat_id,
            message_id=segment.message_id,
            caption=caption,
            parse_mode=parse_mode,
            reply_markup=markup,
        )
    except Exception as exc:
        if not _message_not_modified(exc):
            raise


async def _promote_segment_text_to_photo(
    application,
    record,
    segment,
    *,
    text: str,
    markup,
) -> None:
    caption, parse_mode = bounded_photo_caption(
        text,
        record.details.get("parse_mode"),
    )
    kwargs = {
        "chat_id": record.chat_id,
        "message_id": segment.message_id,
        "media": InputMediaPhoto(
            media=await _segment_photo_media(record, upload_confirmed=True),
            caption=caption,
            parse_mode=parse_mode,
        ),
        "reply_markup": markup,
    }
    coordinator = application.bot_data.get(COORDINATOR_KEY)
    if coordinator is None:
        raise RuntimeError("operation coordinator is unavailable")
    # Telegram can add media to an existing text message. Keep its known ID
    # so a timeout can retry the edit without creating an unknown replacement.
    try:
        result = await application.bot.edit_message_media(**kwargs)
        if result is None or result is False:
            raise RuntimeError("segment media edit not acknowledged")
    except Exception as exc:
        if not _message_not_modified(exc):
            raise
    promoted = coordinator.replace_segment_message(
        segment.segment_id,
        owner_plugin_id=segment.owner_plugin_id,
        generation=segment.generation,
        chat_id=record.chat_id,
        expected_message_id=segment.message_id,
        expected_message_kind="text",
        message_id=segment.message_id,
        message_kind="photo",
    )
    if promoted is None:
        raise RuntimeError("segment photo promotion lost its active cursor")


async def _discard_unbound_segment_message(
    application,
    chat_id: int,
    message_id: int,
    *,
    operation_id: str,
) -> None:
    await _discard_replaced_segment_message(
        application, chat_id, message_id, operation_id=operation_id,
    )


async def _discard_replaced_segment_message(
    application,
    chat_id: int,
    message_id: int,
    *,
    operation_id: str,
) -> None:
    from app.runtime.message_cleanup import deliver_message_cleanup, wake_message_cleanup

    coordinator = application.bot_data.get(COORDINATOR_KEY)
    record = coordinator.get(operation_id) if coordinator is not None else None
    if record is None or record.chat_id != int(chat_id):
        return
    cleanup = coordinator.queue_message_cleanup(
        operation_id, message_id, delete=True, reason="message_replaced",
    )
    if not await deliver_message_cleanup(application, cleanup, lock_held=True):
        _log(
            "warn",
            "旧任务消息清理尚未确认，已保留重试记录："
            f"operation_id={operation_id}, message_id={message_id}",
        )
        wake_message_cleanup(application)


async def _segment_photo_media(record, *, upload_confirmed=False):
    photo_url = _operation_photo_url(record.details)
    if record.details.get("identity_confirmed") is True:
        # Final identity always wins over any leftover candidate grid fields.
        # Sending/promoting uploads bytes so Telegram need not fetch hotlinked URLs.
        if photo_url and not upload_confirmed:
            return cached_identity_poster(photo_url) or photo_url
        return await asyncio.to_thread(
            build_identity_poster, (record.status_text or "Telepiplex").splitlines()[0], photo_url,
        )
    poster_items = _operation_poster_items(record.details)
    if poster_items:
        try:
            return await asyncio.to_thread(build_poster_grid, poster_items)
        except PosterGridUnavailable:
            # Returning to the grid must replace the previous work's image even
            # if all poster links have expired since the first visit.
            titles = [dict(item, poster_url="") for item in poster_items]
            return await asyncio.to_thread(build_poster_grid, titles)
    if photo_url:
        return photo_url
    return await asyncio.to_thread(
        build_poster_grid,
        [{"number": 1, "title": "Telepiplex"}],
    )


async def _render_operation_locked(application, _router, record: OperationRecord):
    coordinator = application.bot_data.get(COORDINATOR_KEY)
    if coordinator is None:
        return None
    current = coordinator.get(record.operation_id)
    if current is None:
        return None
    # The report fields remain the supplied immutable snapshot.  A cursor
    # created by another renderer under the same owner/revision is presentation
    # state, so it may be overlaid without collapsing to a newer business
    # revision.  The post-send write below still uses owner+revision CAS.
    if (
        current.plugin_id == record.plugin_id
        and current.revision == record.revision
        and (
            current.message_id != record.message_id
            or current.message_kind != record.message_kind
        )
    ):
        record = replace(
            record,
            message_id=current.message_id,
            message_kind=current.message_kind,
        )
    if record.message_id is not None and not coordinator.owns_message(record.operation_id, record.message_id):
        return None
    text = record.status_text or TASK_STATUS.get(record.state, "暂时无法确认任务状态。")
    markup = operation_markup(record, _router)
    poster_items = _operation_poster_items(record.details)
    photo_url = _operation_photo_url(record.details)
    if record.message_id is not None:
        async def edit_current():
            if poster_items or photo_url:
                caption, parse_mode = bounded_photo_caption(
                    text, record.details.get("parse_mode"),
                )
                media = (
                    await asyncio.to_thread(build_poster_grid, poster_items)
                    if poster_items else photo_url
                )
                return await application.bot.edit_message_media(
                    chat_id=record.chat_id,
                    message_id=record.message_id,
                    media=InputMediaPhoto(media=media, caption=caption, parse_mode=parse_mode),
                    reply_markup=markup,
                )
            if record.message_kind == "photo":
                caption, parse_mode = bounded_photo_caption(
                    text, record.details.get("parse_mode"),
                )
                return await application.bot.edit_message_caption(
                    chat_id=record.chat_id,
                    message_id=record.message_id,
                    caption=caption,
                    parse_mode=parse_mode,
                    reply_markup=markup,
                )
            return await application.bot.edit_message_text(
                chat_id=record.chat_id,
                message_id=record.message_id,
                text=text,
                reply_markup=markup,
            )

        try:
            await retry_message_edit(
                edit_current, operation_id=record.operation_id, message_id=record.message_id,
            )
        except Exception:
            # Only a sealed manual scan may fall back to a new result message.
            # The durable menu receipt keeps the original buttons inert.
            if record.plugin_id != "sync" or record.state not in TERMINAL_STATES:
                return None
            receipt = coordinator.telegram_actions.get((record.chat_id, record.user_id, f"scan:{record.message_id}"))
            if not receipt or receipt.operation_id != record.operation_id:
                return None
        else:
            if (poster_items or photo_url) and record.message_kind != "photo":
                coordinator.set_message_id_if_current(
                    record.operation_id, record.plugin_id, record.revision,
                    record.message_id, "photo",
                )
            return record.message_id
    if poster_items or photo_url:
        parse_mode = (
            record.details.get("parse_mode")
            if record.details.get("parse_mode") in {
                "HTML",
                "MarkdownV2",
            }
            else None
        )
        caption, parse_mode = bounded_photo_caption(text, parse_mode)

        async def photo_media():
            if poster_items:
                return await asyncio.to_thread(
                    build_poster_grid,
                    poster_items,
                )
            return photo_url

        try:
            send_photo_kwargs = {
                "chat_id": record.chat_id,
                "photo": await photo_media(),
                "caption": caption,
                "reply_markup": markup,
            }
            if parse_mode:
                send_photo_kwargs["parse_mode"] = parse_mode
            message = await application.bot.send_photo(
                **send_photo_kwargs,
            )
        except Exception as exc:
            _log(
                "warn",
                "任务候选海报发送失败，降级为文本："
                f"operation_id={record.operation_id}, "
                f"message_id={record.message_id}, "
                f"message_kind={record.message_kind}, "
                f"error={_render_error(exc)}",
            )
        else:
            message_id = getattr(message, "message_id", None)
            if isinstance(message_id, int) and message_id > 0:
                coordinator.set_message_id_if_current(
                    record.operation_id,
                    record.plugin_id,
                    record.revision,
                    message_id,
                    "photo",
                )
                return message_id
    try:
        message = await application.bot.send_message(
            chat_id=record.chat_id,
            text=text,
            reply_markup=markup,
        )
    except Exception as exc:
        _log(
            "error",
            "任务状态消息发送失败："
            f"operation_id={record.operation_id}, "
            f"message_id={record.message_id}, "
            f"message_kind={record.message_kind}, "
            f"error={_render_error(exc)}",
        )
        return None
    message_id = getattr(message, "message_id", None)
    if isinstance(message_id, int) and message_id > 0:
        coordinator.set_message_id_if_current(
            record.operation_id,
            record.plugin_id,
            record.revision,
            message_id,
            "text",
        )
        return message_id
    return None


def _render_error(exc: Exception) -> str:
    return sanitize_log_text(
        f"{type(exc).__name__}: {exc}",
        max_chars=500,
    )


def _message_not_modified(exc: Exception) -> bool:
    return "message is not modified" in str(exc).casefold()


async def retry_message_edit(edit, *, operation_id=None, message_id=None):
    """Retry an edit at its known address without sending a replacement."""
    for attempt in range(1, _SEGMENT_EDIT_MAX_ATTEMPTS + 1):
        try:
            return await edit()
        except Exception as exc:
            if _message_not_modified(exc):
                return True
            _log(
                "warn",
                "已知任务消息编辑失败，保留原消息游标："
                f"operation_id={operation_id}, message_id={message_id}, "
                f"attempt={attempt}/{_SEGMENT_EDIT_MAX_ATTEMPTS}, "
                f"error={_render_error(exc)}",
            )
            if attempt == _SEGMENT_EDIT_MAX_ATTEMPTS:
                raise
            await asyncio.sleep(0)


async def _clear_message_keyboard(application, record: OperationRecord):
    if record.message_id is None:
        return
    from app.runtime.message_cleanup import wake_message_cleanup

    coordinator = application.bot_data.get(COORDINATOR_KEY)
    if coordinator is not None and not coordinator.owns_message(record.operation_id, record.message_id):
        return
    cleanup = coordinator.queue_message_cleanup(
        record.operation_id, record.message_id, reason="legacy_message_retired",
    ) if coordinator is not None else None
    try:
        result = await application.bot.edit_message_reply_markup(
            chat_id=record.chat_id,
            message_id=record.message_id,
            reply_markup=None,
        )
        if result is None or result is False:
            raise RuntimeError("cleanup_not_acknowledged")
    except Exception as exc:
        if cleanup is not None:
            coordinator.fail_message_cleanup(
                record.operation_id, record.message_id,
                error=type(exc).__name__, version=cleanup.version,
            )
            wake_message_cleanup(application)
    else:
        if cleanup is not None:
            coordinator.ack_message_cleanup(
                record.operation_id, record.message_id, version=cleanup.version,
            )


def _operation_photo_url(details) -> str:
    if not isinstance(details, Mapping):
        return ""
    photo_url = str(details.get("photo_url") or "").strip()
    if (
        photo_url.startswith("https://")
        and len(photo_url) <= 2048
        and not any(character.isspace() for character in photo_url)
    ):
        return photo_url
    return ""


def _operation_poster_items(details) -> list[dict]:
    return normalize_poster_items(details, truncate_titles=True)


async def recover_active_operations(application, router, coordinator):
    confirmed: set[str] = set()
    deferred: set[str] = set()
    rendered: list[OperationRecord] = []
    baseline_records = coordinator.active_records()
    baseline = {
        record.operation_id: (record.plugin_id, record.revision)
        for record in baseline_records
    }
    for record in baseline_records:
        route = router.plugin_route(record.plugin_id) if router is not None else None
        if route is None:
            continue
        original_segment = coordinator.get_active_segment(record.operation_id)
        try:
            snapshot = await route.client.request(
                "operation.snapshot",
                {"operation_id": record.operation_id},
                deadline=10,
                idempotency_key=f"operation-snapshot:{record.operation_id}",
            )
            report = _snapshot_report(snapshot, record.operation_id)
            if report is None:
                continue
            if isinstance(report.get("segment"), dict):
                current, _segment = coordinator.accept_segment_report(route.plugin_id, report)
            elif original_segment is not None and original_segment.role != "legacy":
                current, _segment = coordinator.accept_segment_report(route.plugin_id, {
                    **report,
                    "segment": {"role": original_segment.role,
                                "presentation_kind": original_segment.presentation_kind},
                })
            else:
                current = coordinator.report(route.plugin_id, report)
            if (
                original_segment is not None
                and original_segment.callback_state == "busy"
                and original_segment.message_id is not None
                and report.get("revision") == current.revision
            ):
                coordinator.release_recovered_callback(
                    current.operation_id, owner_plugin_id=record.plugin_id,
                    segment_id=original_segment.segment_id,
                    generation=original_segment.generation,
                    message_id=original_segment.message_id,
                    callback_generation=original_segment.callback_generation,
                    callback_token=original_segment.callback_token,
                    expected_revision=current.revision,
                )
            rendered.append(current)
            if current.state not in TERMINAL_STATES:
                confirmed.add(current.operation_id)
                if current.state == "awaiting_input":
                    sessions = application.bot_data.setdefault(
                        "telepiplex_plugin_sessions", {}
                    )
                    sessions[(current.chat_id, current.user_id)] = {
                        "plugin_id": current.plugin_id,
                        "expires_at": time.time() + 30 * 60,
                    }
        except Exception as exc:
            deferred.add(record.operation_id)
            _log(
                "warn",
                "Feature 任务恢复确认失败："
                f"operation_id={record.operation_id}, error={type(exc).__name__}",
            )
    for operation_id, expected in baseline.items():
        current = coordinator.get(operation_id)
        if (
            current is not None
            and current.state not in TERMINAL_STATES
            and (current.plugin_id, current.revision) != expected
        ):
            deferred.add(operation_id)
    interrupted = coordinator.interrupt_unconfirmed(
        confirmed | deferred,
        expected=baseline,
    )
    deferred_records = [
        coordinator.get(operation_id) for operation_id in sorted(deferred)
    ]
    for record in [
        *rendered,
        *(item for item in deferred_records if item is not None),
        *interrupted,
    ]:
        await render_operation(application, router, record)
    return {
        "confirmed": sorted(confirmed),
        "deferred": sorted(deferred),
        "interrupted": interrupted,
    }


async def reconcile_deferred_operations(
    application,
    router,
    coordinator,
    *,
    retry_interval=5,
    max_attempts=3,
):
    """Keep a persisted gate closed until its Feature snapshot is authoritative."""
    failures: dict[tuple[str, str, int], int] = {}
    while True:
        result = await recover_active_operations(application, router, coordinator)
        if not result["deferred"]:
            return result
        current_keys = set()
        exhausted = {}
        live_deferred = []
        for operation_id in result["deferred"]:
            record = coordinator.get(operation_id)
            if record is None or record.state in TERMINAL_STATES:
                continue
            live_deferred.append(operation_id)
            key = (record.operation_id, record.plugin_id, record.revision)
            current_keys.add(key)
            failures[key] = failures.get(key, 0) + 1
            if failures[key] >= max(1, int(max_attempts)):
                exhausted[record.operation_id] = (
                    record.plugin_id, record.revision
                )
        result["deferred"] = live_deferred
        if not live_deferred:
            return result
        failures = {
            key: count for key, count in failures.items()
            if key in current_keys
        }
        if exhausted:
            interrupted = coordinator.interrupt_unconfirmed(
                set(), expected=exhausted
            )
            for record in interrupted:
                await render_operation(application, router, record)
            result["interrupted"] = [
                *result["interrupted"], *interrupted
            ]
            result["deferred"] = [
                operation_id for operation_id in result["deferred"]
                if operation_id not in exhausted
            ]
            if not result["deferred"]:
                return result
        await asyncio.sleep(max(0.01, float(retry_interval)))


def _snapshot_report(snapshot: dict, operation_id: str):
    if not isinstance(snapshot, dict):
        return None
    if isinstance(snapshot.get("operation"), dict):
        candidate = snapshot["operation"]
        return candidate if candidate.get("operation_id") == operation_id else None
    if isinstance(snapshot.get("operations"), list):
        for candidate in snapshot["operations"]:
            if isinstance(candidate, dict) and candidate.get("operation_id") == operation_id:
                return candidate
        return None
    return snapshot if snapshot.get("operation_id") == operation_id else None
