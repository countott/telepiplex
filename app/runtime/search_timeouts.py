"""Bound pre-handoff Search interactions independently of Feature and Telegram I/O."""
from __future__ import annotations

import asyncio
import logging
import time

from .interaction_coordinator import OperationRecord


SEARCH_WATCHDOG_KEY = "telepiplex_search_watchdog"
INPUT_TIMEOUT = 30 * 60
PROGRESS_TIMEOUT = 15 * 60  # Longer than the maximum 600 s Prowlarr query.
CONTROL_TIMEOUT = 60  # Allow the normal 30 s callback request to finish.
CLEANUP_TIMEOUT = 3
_LOGGER = logging.getLogger(__name__)
_MESSAGES = {
    "input_timeout": "等待输入超时，本次搜索已结束。可以重新发起搜索。",
    "search_stalled": "搜索长时间没有进展，等待超时。请重新搜索。",
    "cancel_timeout": "等待取消确认超时，本次搜索已中断。可以开始新任务。",
    "callback_timeout": "按钮处理超时，本次搜索已中断。可以开始新任务。",
    "exit_unconfirmed": "未收到退出确认，本次搜索已中断。可以开始新任务。",
}


def _eligible(record):
    return (
        record.plugin_id == "search"
        and record.state in {"awaiting_input", "running", "cancelling"}
        and record.stage != "config_apply"
        and record.control != "rollback"
    )


async def expire_search(application, record: OperationRecord, *, now=None):
    if not _eligible(record):
        return False
    from app.handlers.interaction_handler import COORDINATOR_KEY

    coordinator = application.bot_data[COORDINATOR_KEY]
    now = time.time() if now is None else now
    segment = coordinator.get_active_segment(record.operation_id)
    if segment is not None and segment.callback_state == "busy":
        # A click just before input expiry has a separate RPC deadline.
        if now - segment.updated_at < CONTROL_TIMEOUT:
            return False
        reason = "callback_timeout"
    else:
        limit, reason = {
            "awaiting_input": (INPUT_TIMEOUT, "input_timeout"),
            "running": (PROGRESS_TIMEOUT, "search_stalled"),
            "cancelling": (CONTROL_TIMEOUT, "cancel_timeout"),
        }[record.state]
        if now - record.updated_at < limit:
            return False
    return await interrupt_search(application, record, reason)


async def interrupt_search(application, record: OperationRecord, reason="exit_unconfirmed"):
    """Fence late reports before doing any network I/O. Never follow a handoff."""
    from app.handlers.interaction_handler import (
        COORDINATOR_KEY, FEATURE_SESSION_KEY, ROUTER_KEY, render_operation,
    )

    coordinator = application.bot_data[COORDINATOR_KEY]
    if not _eligible(record) or coordinator.get(record.operation_id) != record:
        return False
    segment = coordinator.get_active_segment(record.operation_id)
    report = {
        "operation_id": record.operation_id, "chat_id": record.chat_id, "user_id": record.user_id,
        "state": "interrupted", "stage": record.stage, "revision": record.revision + 1,
        "status_text": _MESSAGES[reason], "control": "",
        "details": {"interruption_reason": reason, "interrupted_at_stage": record.stage},
    }
    if segment is not None and segment.role != "legacy":
        report["segment"] = {"role": segment.role, "presentation_kind": segment.presentation_kind}
        terminal, _ = coordinator.accept_segment_report("search", report)
    else:
        terminal = coordinator.report("search", report)
    sessions = application.bot_data.get(FEATURE_SESSION_KEY) or {}
    owner = record.chat_id, record.user_id
    session = sessions.get(owner) or {}
    if session.get("plugin_id") == "search" and session.get("operation_id", record.operation_id) == record.operation_id:
        sessions.pop(owner, None)
    _LOGGER.warning("Search interrupted operation_id=%s stage=%s reason=%s", record.operation_id, record.stage, reason)
    router = application.bot_data.get(ROUTER_KEY)

    async def stop_worker():
        route = router.plugin_route("search") if router is not None else None
        if route is not None:
            await route.client.request(
                "operation.control", {
                    "operation_id": record.operation_id, "revision": record.revision,
                    "action": "exit" if record.state == "awaiting_input" else "cancel",
                    "timeout_reason": reason,
                },
                deadline=CLEANUP_TIMEOUT,
                idempotency_key=f"search-interrupt:{record.operation_id}:{record.revision}",
            )

    async def bounded(action, *args):
        try:
            async with asyncio.timeout(CLEANUP_TIMEOUT):
                await action(*args)
        except Exception as exc:
            _LOGGER.warning("Search cleanup incomplete operation_id=%s action=%s error=%s",
                            record.operation_id, action.__name__, type(exc).__name__)

    await asyncio.gather(bounded(stop_worker), bounded(render_operation, application, router, terminal))
    return True


async def watch_search_timeouts(application, *, interval=5):
    from app.handlers.interaction_handler import COORDINATOR_KEY

    coordinator = application.bot_data[COORDINATOR_KEY]
    while True:
        try:
            records = coordinator.active_records()
            await asyncio.gather(*(expire_search(application, item) for item in records if _eligible(item)))
        except Exception:
            _LOGGER.exception("Failed to check Search timeouts")
        await asyncio.sleep(interval)
