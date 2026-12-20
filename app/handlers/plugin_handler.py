from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
import re
import threading
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
try:
    import init
except ModuleNotFoundError:  # pragma: no cover - package-imported test/runtime fallback
    from app import init

from app.runtime.plugin_manager import PluginOperationError
from app.runtime.telegram_actions import actions_for, message_key
from app.runtime.telegram_feedback import ProgressMessage, answer_button
from app.runtime.interaction_coordinator import TERMINAL_STATES
from app.runtime.search_timeouts import interrupt_search
from app.runtime.command_catalog import sync_bot_commands
from app.runtime.poster_grid import build_poster_grid
from app.runtime.telegram_text import CALLBACK_ACK, MODULE_NAMES, bounded_photo_caption, configure_module_label
from app.utils.log_sanitizer import sanitize_log_value
from app.handlers.shared_config_handler import (
    central_config_saved_feedback, clear_host_draft, config_result_uncertain, host_draft,
)
from app.handlers.interaction_handler import (
    CONFIG_OPERATION_TASKS_KEY,
    COORDINATOR_KEY,
    _decode_segment_callback,
    callback_dispatch_data,
    deduplicate_terminal_controls,
    operation_markup,
    operation_accepts_text,
    operation_render_lock,
    release_callback_dispatch,
    repair_rejected_callback,
    render_manual_scan,
    render_operation,
    retry_message_edit,
    scan_feedback,
)


_LOGGER = logging.getLogger(__name__)
MANAGER_KEY = "telepiplex_plugin_manager"
ROUTER_KEY = "telepiplex_plugin_router"
SESSION_KEY = "telepiplex_plugin_sessions"
SESSION_TTL_SECONDS = 30 * 60
_ROLLBACK_GUARD_SECONDS = 60
_USAGE = (
    "发送 /plugin 打开模块管理。手动命令用法如下。\n"
    "/plugin install <name@version|artifact.tpx>\n"
    "/plugin update <name@version|artifact.tpx>\n"
    "/plugin enable <plugin_id>\n"
    "/plugin disable <plugin_id>\n"
    "/plugin rollback <plugin_id>\n"
    "/plugin remove <plugin_id>\n"
    "/plugin status <plugin_id>\n"
    "/plugin doctor"
)
_ACTIONS = {
    "install": "安装", "update": "更新", "enable": "启用",
    "disable": "停用", "rollback": "回滚", "remove": "移除",
}
_STATES = {
    "active": "已启用", "healthy": "运行中", "disabled": "已停用",
    "absent": "未安装", "blocked": "缺少依赖", "starting": "正在启动",
    "quarantined": "已隔离", "draining": "等待任务结束", "stopped": "已停止",
    "failed": "运行失败", "removed": "已移除",
}
_INVALID_MODULE_RESPONSE = "暂时无法获取结果，请稍后重试。"
_SAFE_ACTIONS = {
    "send_message",
    "edit_message",
    "send_photo",
    "edit_photo",
    "send_photo_grid",
}
_HOST_UPDATE_CALLBACK_RE = re.compile(
    r"^host-plugin-update:(?P<action>confirm|decline):"
    r"(?P<reference>[a-z][a-z0-9-]{0,63}@\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$"
)
_HOST_INSTALL_CALLBACK_RE = re.compile(
    r"^host-plugin-install:confirm:"
    r"(?P<reference>[a-z][a-z0-9-]{0,63}@\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$"
)


def _config_markup(manager, plugin_id: str):
    try:
        state = manager.config_state(plugin_id)
    except Exception:
        return None
    if not state.get("configurable"):
        return None
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            configure_module_label(plugin_id),
            callback_data=f"host-config-direct:{plugin_id}",
        )
    ]])


def _safe_error(value) -> str:
    text = re.sub(
        r"(?i)(token|secret|password|api[_-]?key)\s*[=:]\s*\S+",
        r"\1=***redacted***",
        str(value),
    )
    return text[:1000]


def _log_feature_event(
    level: str,
    event: str,
    update,
    route=None,
    **fields,
) -> None:
    logger = getattr(init, "logger", None)
    if logger is None:
        return
    method = getattr(logger, level, None)
    if not callable(method) and level == "warning":
        method = getattr(logger, "warn", None)
    if not callable(method):
        method = getattr(logger, "info", None)
    if not callable(method):
        return
    base_fields = {
        "plugin_id": str(getattr(route, "plugin_id", "") or ""),
        "update_id": getattr(update, "update_id", None),
        "chat_id": getattr(
            getattr(update, "effective_chat", None),
            "id",
            None,
        ),
        "user_id": getattr(
            getattr(update, "effective_user", None),
            "id",
            None,
        ),
    }
    base_fields.update(fields)
    parts = [f"event={sanitize_log_value(event, max_chars=120)}"]
    for key in sorted(base_fields):
        value = base_fields[key]
        if value is None or value == "":
            continue
        parts.append(
            f"{key}={sanitize_log_value(value, max_chars=500)}"
        )
    method(" ".join(parts))


def _log_invalid_feature_response(
    update,
    route,
    reason: str,
    *,
    action_index: int | None = None,
    operation_record=None,
) -> None:
    _log_feature_event(
        "warning",
        "feature.response_invalid",
        update,
        route,
        reason=reason,
        action_index=action_index,
        operation_id=str(
            getattr(operation_record, "operation_id", "") or ""
        ),
    )


def _log_delivered_feature_action(
    update,
    route,
    *,
    operation_record,
    action_index: int,
    requested_action: str,
    delivered_action: str,
    text: str,
    parse_mode: str | None,
    action_data,
    message_id: int | None,
    message_kind: str,
) -> None:
    logger = getattr(init, "logger", None)
    method = getattr(logger, "info", None) if logger is not None else None
    if not callable(method):
        return
    method(
        "Feature 前台消息已送达",
        event_name="telegram.feature_action.delivered",
        diagnostic_fields={
            "stage": "telegram_delivery",
            "status": "completed",
            "input": {
                "plugin_id": str(getattr(route, "plugin_id", "") or ""),
                "action_index": int(action_index),
                "requested_action": str(requested_action),
                "update_id": getattr(update, "update_id", None),
                "chat_id": getattr(
                    getattr(update, "effective_chat", None), "id", None
                ),
                "user_id": getattr(
                    getattr(update, "effective_user", None), "id", None
                ),
                "operation_id": str(
                    getattr(operation_record, "operation_id", "") or ""
                ) or None,
            },
            "user_surface": {
                "direction": "outgoing",
                "action": str(delivered_action),
                "text": str(text),
                "parse_mode": parse_mode,
                "data": deepcopy(action_data),
            },
            "output": {
                "message_id": message_id,
                "message_kind": str(message_kind),
            },
        },
    )


def _unconfirmed_action(code):
    _LOGGER.warning("模块未确认操作结果 error_code=%s", _safe_error(code))
    return "操作结果尚未确认，请先查看最新消息。"


def _module_result(command, result):
    name = MODULE_NAMES.get(result.plugin_id, result.plugin_id)
    version = f" {result.version}" if result.version else ""
    if command == "rollback":
        text = f"{name} · 已回滚到 {result.version}"
    elif command == "update":
        text = f"{name} · 已更新至 {result.version}"
    else:
        text = f"已{_ACTIONS[command]} {name}{version}"
    if result.state not in {"active", "healthy", "removed"} and command != "disable":
        text += f" · {_STATES.get(result.state, '请用 /plugin 核对状态')}"
    return text


def _module_error(exc):
    code = getattr(exc, "code", "plugin_operation_failed")
    _LOGGER.warning("模块操作未完成 error_code=%s", _safe_error(code))
    if code == "required_by_plugin":
        dependents = (getattr(exc, "details", None) or {}).get("dependents") or []
        names = "、".join(MODULE_NAMES.get(item, item) for item in dependents)
        return f"请先停用{names or '依赖此模块的其他模块'}。"
    return {
        "install_timeout": "安装超时，请先用 /plugin 查看是否已安装。",
        "install_failed": "安装失败，请稍后重试。",
        "enable_failed": "启用失败，请用 /plugin 查看模块状态。",
        "update_failed": "更新失败，请用 /plugin 查看当前版本。",
        "catalog_unavailable": "暂时无法获取模块列表，稍后再试 /plugin。",
        "already_installed": "模块已安装。",
        "not_installed": "请先用 /plugin 安装此模块。",
        "same_version": "已安装此版本。",
        "rollback_unavailable": "没有可回滚的版本。",
        "missing_capability": "请用 /plugin 查看还需启用哪些模块。",
        "incompatible_host": "此版本与 Telepiplex 不兼容，请在 /plugin 另选版本。",
        "drain_timeout": "模块还在运行任务，请等任务结束后再试。",
        "invalid_config": "设置有误，请在 /config 核对。",
        "config_conflict": "设置已变化，请重新打开 /config。",
        "config_rollback_failed": "未能恢复原设置，请在 /config 核对。",
        "config_migration_required": "请在 /config 打开“迁移诊断与修复”。",
        "activation_rollback_failed": "模块启动失败，请用 /plugin 核对当前版本。",
    }.get(code, "操作未完成，请用 /plugin 查看模块状态。")


async def plugin_command(update, context):
    message = update.effective_message
    if not init.check_user(update.effective_user.id):
        await message.reply_text("当前账号无权管理模块。")
        return
    args = list(context.args or [])
    manager = context.application.bot_data.get(MANAGER_KEY)
    if manager is None:
        await message.reply_text("模块管理暂不可用，稍后重试 /plugin。")
        return
    command = str(args[0]).lower() if args else ""
    if command in _ACTIONS:
        if len(args) != 2:
            await message.reply_text(_USAGE)
            return
        await _module_action(update, context, manager, command, str(args[1]))
        return
    if not args:
        await _show_feature_overview(message, manager)
        return
    try:
        if command == "status" and len(args) == 2:
            text = _format_status(manager.status(str(args[1])))
        elif command == "doctor" and len(args) == 1:
            statuses = manager.doctor()
            text = "\n\n".join(_format_status(item) for item in statuses) or "还没有安装模块。发送 /plugin 查看可安装的模块。"
        else:
            text = _USAGE
    except Exception as exc:
        text = _module_error(exc)
    await ProgressMessage(message.reply_text).finish(text)


async def _show_feature_overview(message, manager):
    progress = ProgressMessage(message.reply_text)
    await progress.start("正在获取模块列表…")
    try:
        text, kwargs = await _feature_overview(manager)
    except Exception as exc:
        text, kwargs = _module_error(exc), {}
    await progress.finish(text, **kwargs)


async def _feature_overview(manager):
    statuses = []
    rows = []
    updates = []
    candidates = []
    catalog_errors = []
    try:
        options = {}
        if callable(getattr(manager, "overview_statuses", None)):
            snapshot = await manager.catalog_snapshot()
            statuses = manager.overview_statuses(snapshot)
            options["snapshot"] = snapshot
        else:
            statuses = manager.doctor()
        if statuses:
            try:
                updates = await manager.available_updates(**options)
            except Exception as exc:
                catalog_errors.append(str(
                    getattr(exc, "code", "catalog_unavailable")
                ))
        candidates = await manager.available_plugins(**options)
    except Exception as exc:
        if not statuses:
            statuses = manager.doctor()
        catalog_errors.append(str(
            getattr(exc, "code", "catalog_unavailable")
        ))

    lines = ["模块管理"]
    versions = {item.plugin_id: item.target_version for item in updates}
    for status in statuses:
        plugin_id = status.get("plugin_id", "unknown")
        version = status.get("version", "-")
        state = _STATES.get(status.get("state"), "状态未知")
        if plugin_id in versions:
            version = f"{version} → {versions[plugin_id]}"
        lines.append(f"• {plugin_id} {version} · {state}")
    if statuses:
        rows.append([InlineKeyboardButton("配置模块", callback_data="host-config-open")])

    for item in updates:
        callback_data = f"host-plugin-update:confirm:{item.reference}"
        if len(callback_data.encode("utf-8")) <= 64:
            rows.append([InlineKeyboardButton(
                f"更新 {item.plugin_id} 到 {item.target_version}",
                callback_data=callback_data,
            )])

    for candidate in candidates:
        name = MODULE_NAMES.get(candidate.plugin_id)
        label = f"{name} · {candidate.plugin_id}" if name else candidate.plugin_id
        if candidate.ready:
            callback_data = f"host-plugin-install:confirm:{candidate.reference}"
            if len(callback_data.encode("utf-8")) <= 64:
                rows.append([InlineKeyboardButton(
                    f"安装 {label} {candidate.target_version}",
                    callback_data=callback_data,
                )])
            else:
                lines.append(f"• {label} · /plugin install {candidate.reference}")
        elif candidate.dependency_plugins:
            lines.append(f"• {label}（先安装：{'、'.join(candidate.dependency_plugins)}）")
        else:
            lines.append(f"• {label}（缺少能力：{'、'.join(candidate.missing_capabilities)}）")

    if catalog_errors:
        _LOGGER.warning("模块列表不完整 error_codes=%s", [_safe_error(code) for code in catalog_errors])
        lines.append("模块列表可能不完整，稍后再试 /plugin。")
    elif not candidates and not statuses:
        lines.append("暂无兼容模块。")
    if catalog_errors or not rows:
        lines.append("手动安装用法见 /plugin help")
    kwargs = {}
    if rows:
        kwargs["reply_markup"] = InlineKeyboardMarkup(rows)
    return "\n".join(lines), kwargs


def _module_status(manager, plugin_id):
    try:
        return manager.status(plugin_id)
    except Exception:
        return {}


def _module_timeout(manager, command, value, before):
    plugin_id, _, requested = value.partition("@")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", plugin_id):
        return "操作结果待核对，请先用 /plugin 查看模块状态。"
    current = _module_status(manager, plugin_id)
    version = current.get("version")
    target = before.get("previous_version") if command == "rollback" else requested
    if command in {"install", "update", "rollback"} and version and version == target:
        return f"{plugin_id} 当前版本为 {version}。"
    if command == "remove" and current.get("state") == "absent":
        return f"{plugin_id} 当前未安装。"
    if command in {"disable", "enable"} and current.get("enabled") is (command == "enable"):
        return f"{plugin_id} 当前已{'启用' if current['enabled'] else '停用'}。"
    return f"操作结果待核对，请先用 /plugin status {plugin_id} 查看模块状态。"


async def _module_action(update, context, manager, command, value, *, decline=False):
    query = update.callback_query
    progress = ProgressMessage.for_update(update)
    actions = actions_for(context.application)
    key = message_key(update, "module")
    # A notification's confirm/decline buttons and the choices on a /plugin
    # panel all replace the same message. Only its first choice may run.
    pending = "正在处理更新通知…" if decline else f"正在{_ACTIONS[command]}模块…"
    previous = actions.claim(key, pending)
    if previous:
        if query:
            await answer_button(query, previous.text)
        else:
            await progress.finish(previous.text)
        return
    if query:
        await answer_button(query)
    if decline:
        text = f"已跳过本次更新（{value}）。"
        actions.finish(key, text)
        await progress.finish(text)
        return

    before = {}
    rollback_key = None
    if command == "rollback" and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", value):
        # Two different Telegram messages can request opposite rollbacks.
        rollback_key = (*key[:2], f"rollback:{value}")
        before = _module_status(manager, value)
        prior = actions.get(rollback_key)
        if prior and prior.version and before.get("version") and prior.version != before["version"]:
            actions.forget(rollback_key)
        prior = actions.claim(rollback_key, pending, abandoned_after=_ROLLBACK_GUARD_SECONDS)
        if prior:
            text = prior.text + " 本次未重复回滚，请先核对版本。"
            actions.finish(key, text)
            await progress.finish(text)
            return

    try:
        await progress.start(f"正在{_ACTIONS[command]} {value}…")
        result = await getattr(manager, command)(value)
    except asyncio.CancelledError:
        text = "操作被中断，请先用 /plugin 核对模块状态。"
        actions.finish(key, text)
        if rollback_key:
            actions.finish(rollback_key, text, ttl=_ROLLBACK_GUARD_SECONDS)
        raise
    except Exception as exc:
        uncertain = isinstance(exc, TimeoutError) or getattr(exc, "code", "") in {
            "deadline_exceeded", "install_timeout", "activation_rollback_failed",
        }
        text = _module_timeout(manager, command, value, before) if uncertain else _module_error(exc)
        if rollback_key:
            if uncertain:
                actions.finish(rollback_key, text, ttl=_ROLLBACK_GUARD_SECONDS)
            else:
                actions.forget(rollback_key)
        actions.finish(key, text)
        await progress.finish(text)
        return

    # Persist the outcome before menu synchronization or Telegram delivery.
    text = _module_result(command, result)
    actions.finish(key, text)
    if rollback_key:
        actions.finish(rollback_key, text, version=result.version, ttl=_ROLLBACK_GUARD_SECONDS)
    elif command in {"install", "update", "remove"}:
        actions.forget((*key[:2], f"rollback:{result.plugin_id}"))
    _clear_plugin_sessions(context.application.bot_data, result.plugin_id)
    _clear_config_user_data(context.user_data)
    try:
        if command in {"disable", "remove"}:
            await _interrupt_unowned_operations(context)
        text += await _sync_command_menu(context)
    except Exception as exc:
        _LOGGER.warning("模块切换后的界面刷新失败 error_type=%s", type(exc).__name__)
        text += "\n界面暂未刷新，请用 /plugin 查看。"
    markup = _config_markup(manager, result.plugin_id) if command in {"install", "update", "enable", "rollback"} else None
    await progress.finish(text, **({"reply_markup": markup} if markup is not None else {}))


async def _module_callback(update, context, command, pattern):
    query = update.callback_query
    manager = context.application.bot_data.get(MANAGER_KEY)
    match = pattern.fullmatch(str(query.data or ""))
    if not init.check_user(update.effective_user.id):
        error = "当前账号无权管理模块。"
    elif match is None:
        error = f"{_ACTIONS[command]}按钮已失效。请重新打开 /plugin。"
    elif manager is None:
        error = "模块管理暂不可用，稍后重试 /plugin。"
    else:
        await _module_action(update, context, manager, command, match.group("reference"),
                             decline=match.groupdict().get("action") == "decline")
        return
    await answer_button(query)
    await query.edit_message_text(error)


async def plugin_install_callback(update, context):
    await _module_callback(update, context, "install", _HOST_INSTALL_CALLBACK_RE)


async def plugin_update_callback(update, context):
    await _module_callback(update, context, "update", _HOST_UPDATE_CALLBACK_RE)


def _format_status(status: dict) -> str:
    plugin_id = str(status.get("plugin_id") or "unknown")
    state = str(status.get("state") or "unknown")
    version = str(status.get("version") or "-")
    lines = [f"模块：{plugin_id}", f"版本：{version}", f"状态：{_STATES.get(state, state)}"]
    missing = status.get("missing_capabilities") or []
    if missing:
        lines.append("缺少能力：" + "、".join(str(item) for item in missing))
    return "\n".join(lines)


async def _sync_command_menu(context) -> str:
    router = context.application.bot_data.get(ROUTER_KEY)
    if router is None:
        return ""
    if await sync_bot_commands(context.application, router):
        return ""
    return "\n命令菜单暂未更新，下次管理模块时会重试。"


async def _interrupt_unowned_operations(context):
    bot_data = context.application.bot_data
    coordinator = bot_data.get(COORDINATOR_KEY)
    router = bot_data.get(ROUTER_KEY)
    if coordinator is None or router is None:
        return
    snapshot = getattr(router, "snapshot", None)
    plugin_ids = getattr(snapshot, "plugin_ids", ())
    active_plugin_ids = {
        str(plugin_id)
        for plugin_id in plugin_ids
        if str(plugin_id).strip()
    }
    for record in coordinator.interrupt_unowned(active_plugin_ids):
        await render_operation(context.application, router, record)


def _caption_reply_args(update, coordinator):
    """Resolve a reply from the owned result message, never from quoted text."""
    reply = getattr(update.effective_message, "reply_to_message", None)
    message_id = getattr(reply, "message_id", None)
    if coordinator is None or type(message_id) is not int or message_id <= 0:
        return []
    segment = coordinator.find_message_segment(
        update.effective_chat.id, update.effective_user.id, message_id,
    )
    if segment is None or segment.role not in {"rename", "caption"}:
        return []
    # find_message_segment also recognizes retired messages for keyboard cleanup.
    current = coordinator.get_segment(segment.segment_id)
    if current is None or current.message_id != message_id:
        return []
    record = coordinator.get(segment.operation_id)
    if (record is None or record.state not in TERMINAL_STATES
            or record.plugin_id != segment.owner_plugin_id or record.plugin_id != segment.role
            or segment.rendered_revision != record.revision):
        return []
    args = record.details.get("caption_reply")
    length = 16 if record.plugin_id == "rename" else 12
    if (isinstance(args, list) and len(args) == 2 and args[0] in ("resume", "results")
            and isinstance(args[1], str) and re.fullmatch(rf"[0-9a-f]{{{length}}}", args[1])):
        return args
    return []


async def dynamic_command_gateway(update, context):
    if not init.check_user(update.effective_user.id):
        return
    text = str(update.effective_message.text or "")
    first, *args = text.split()
    command = first.lstrip("/").split("@", 1)[0].lower()
    if not command or command == "plugin":
        return
    router = context.application.bot_data.get(ROUTER_KEY)
    route = router.command_route(command) if router is not None else None
    from app.runtime.config_settings import SHORTCUTS
    plugin = SHORTCUTS.get(command)
    if plugin and (route is None or route.plugin_id == plugin):
        manager = context.application.bot_data.get(MANAGER_KEY)
        if getattr(manager, "central_config_enabled", False) is True:
            from app.handlers.settings_editor import open_module
            return await open_module(update, context, manager, plugin)
    if route is None:
        return
    settings_dispatch = False
    if isinstance(getattr(context, 'user_data', None), dict):
        key = _session_key(update)
        retired = context.user_data.get('retired_config_sources', {}).get(key, ())
        if host_draft(update, context) or command.endswith('_config') or route.plugin_id in retired:
            manager = context.application.bot_data.get(MANAGER_KEY)
            if manager is not None:
                try:
                    declaration = manager.config_state(route.plugin_id)
                    settings_dispatch = bool(declaration.get('configurable') and declaration.get('command') == command)
                except Exception:
                    settings_dispatch = False
        if settings_dispatch:
            start_feature_settings(update, context, route.plugin_id)
        else:
            clear_host_draft(update, context)
            # Invalidate in-flight settings results while an ordinary command
            # runs, keeping the Feature's retirement and business session.
            epochs = context.user_data.setdefault('settings_epochs', {})
            epochs[key] = epochs.get(key, 0) + 1
    try:
        epoch = settings_epoch(context, update)
        if command == "caption" and route.plugin_id == "caption" and not args:
            args = _caption_reply_args(update, context.application.bot_data.get(COORDINATOR_KEY))
        result = await route.client.request(
            "command.dispatch",
            {
                "command": command,
                "args": args,
                "text": text,
                "user_id": update.effective_user.id,
                "chat_id": update.effective_chat.id,
                "update_id": getattr(update, "update_id", None),
            },
            deadline=30,
            idempotency_key=f"telegram:{getattr(update, 'update_id', '')}",
        )
        await deliver_feature_result(update, context, route, result, epoch, settings_dispatch=settings_dispatch)
    except Exception as exc:
        code = getattr(exc, "code", "feature_command_failed")
        await update.effective_message.reply_text(_unconfirmed_action(code))


async def dynamic_callback_gateway(update, context):
    query = update.callback_query
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    encoded_data = str(getattr(query, "data", "") or "")
    release_task = None
    release_completed = False
    released_segment = None
    exit_record = None

    async def release_claim():
        nonlocal release_task, release_completed, released_segment
        if release_completed:
            return released_segment
        if release_task is None:
            release_task = asyncio.create_task(
                release_callback_dispatch(
                    update,
                    context.application,
                    coordinator,
                ),
                name=(
                    "telepiplex-callback-release-"
                    f"{getattr(update, 'update_id', '')}"
                ),
            )
        interrupted = False
        while True:
            try:
                released_segment = await asyncio.shield(release_task)
                break
            except asyncio.CancelledError:
                if release_task.cancelled():
                    raise
                interrupted = True
        release_completed = True
        if interrupted:
            raise asyncio.CancelledError
        return released_segment

    async def rerender_released_segment():
        if released_segment is None or coordinator is None:
            return
        current = coordinator.get(released_segment.operation_id)
        if (
            current is None
            or current.active_segment_id != released_segment.segment_id
        ):
            return
        await render_operation(
            context.application,
            context.application.bot_data.get(ROUTER_KEY),
            current,
        )

    try:
        if not init.check_user(update.effective_user.id):
            return
        data = callback_dispatch_data(
            update,
            coordinator,
        )
        if data is None:
            return
        namespace, separator, payload = data.partition(":")
        if not separator:
            return
        if payload.startswith("config:"):
            from app.runtime.config_settings import HOST_MODULES
            manager = context.application.bot_data.get(MANAGER_KEY)
            if namespace in HOST_MODULES and getattr(manager, "central_config_enabled", False) is True:
                if data == encoded_data:
                    await query.answer(text="旧配置按钮已失效，请打开 /config。")
                else:
                    await release_claim()
                return
        if data != encoded_data and (data == "search:exit" or data.startswith("search:cancel:")):
            # Only an authenticated, currently claimed button can end a search.
            exit_record = coordinator.active(update.effective_chat.id, update.effective_user.id)
        router = context.application.bot_data.get(ROUTER_KEY)
        route = router.callback_route(namespace) if router is not None else None
        if route is None:
            if exit_record is not None and await interrupt_search(context.application, exit_record):
                return
            if _native_callback_source(update, context):
                await release_claim()
                await repair_rejected_callback(update, context)
                return
            try:
                await query.answer(text="按钮已失效。请用最新消息中的按钮，或发送 /start 查看命令。")
            except Exception:
                pass
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return
        scan_key = None
        if (data == encoded_data and namespace == "sync" and route.plugin_id == "sync"
                and payload.startswith("scan:") and not payload.startswith("scan:page:")
                and isinstance(getattr(getattr(query, "message", None), "message_id", None), int)):
            scan_key = message_key(update, "scan")
            actions = actions_for(context.application)
            pending = "正在退出扫描…" if payload == "scan:cancel" else "正在提交 Plex 扫描…"
            previous = actions.claim(scan_key, pending)
            if previous:
                await answer_button(query, scan_feedback(update, coordinator, previous))
                return
            await answer_button(query)
            await ProgressMessage.for_update(update).start(pending)
        elif data == encoded_data:
            await answer_button(query, CALLBACK_ACK)
        scan_result = None
        try:
            epoch = settings_epoch(context, update)
            async with asyncio.timeout(30):
                result = await route.client.request(
                    "callback.dispatch",
                    {
                        "namespace": namespace,
                        "payload": payload,
                        "user_id": update.effective_user.id,
                        "chat_id": update.effective_chat.id,
                        "update_id": getattr(update, "update_id", None),
                    },
                    deadline=30,
                    idempotency_key=f"telegram:{getattr(update, 'update_id', '')}",
                )
            if scan_key:
                operation = result.get("operation") or {}
                status = "扫描请求已处理，请查看最新任务消息。"
                if not operation:
                    status = "已退出扫描。" if payload == "scan:cancel" else "未提交扫描，请用 /scan 重新选择。"
                actions.finish(scan_key, status, operation_id=str(operation.get("operation_id") or ""))
                scan_result = actions.get(scan_key)
            await deliver_feature_result(update, context, route, result, epoch)
            if exit_record is not None:
                # An expired-plan response can carry only a session hint, or
                # a legacy Feature may return an incompatible segment.
                await interrupt_search(context.application, exit_record)
        except Exception as exc:
            if scan_key:
                if scan_result:
                    text = scan_feedback(update, coordinator, scan_result)
                else:
                    text = "扫描请求结果待核对，请先查看 Plex 扫描进度。"
                    actions.finish(scan_key, text)
                await ProgressMessage.for_update(update).finish(text)
                return
            if exit_record is not None and await interrupt_search(context.application, exit_record):
                return
            await release_claim()
            code = getattr(exc, "code", "feature_callback_failed")
            if data != encoded_data:
                # The durable operation projection owns this card. An RPC
                # error must not overwrite a newer background report.
                try:
                    await query.answer(text=_unconfirmed_action(code))
                except Exception:
                    pass
            else:
                await _feature_feedback(
                    update,
                    _unconfirmed_action(code),
                    prefer_edit=True,
                    context=context,
                )
    finally:
        interrupted = False
        try:
            await release_claim()
        except asyncio.CancelledError:
            interrupted = True
        try:
            await rerender_released_segment()
        finally:
            if interrupted:
                raise asyncio.CancelledError


async def dynamic_message_gateway(update, context):
    if not init.check_user(update.effective_user.id):
        return
    bot_data = context.application.bot_data
    sessions = bot_data.get(SESSION_KEY)
    key = _session_key(update)
    router = bot_data.get(ROUTER_KEY)
    session = sessions.get(key) if isinstance(sessions, dict) else None
    coordinator = bot_data.get(COORDINATOR_KEY)
    if isinstance(session, dict) and session.get("operation_id"):
        bound = (
            coordinator.get(str(session["operation_id"]))
            if coordinator is not None
            else None
        )
        if (
            bound is None
            or bound.state in TERMINAL_STATES
            or bound.plugin_id != session.get("plugin_id")
            or (bound.chat_id, bound.user_id) != key
        ):
            # Background completion has no command result to close its text
            # session. Retire that binding before selecting a direct route.
            _drop_session(bot_data, key)
            session = None
    active = (
        coordinator.active(*key)
        if coordinator is not None
        else None
    )
    if active is not None and not operation_accepts_text(
        bot_data,
        active,
        *key,
    ):
        await update.effective_message.reply_text(
            "当前任务未结束，请先完成或取消。"
        )
        return
    if isinstance(session, dict):
        if float(session.get("expires_at") or 0) <= time.time():
            _drop_session(bot_data, key)
            await update.effective_message.reply_text(
                "等待输入超时。请重新发送命令。"
            )
            return
        route = (
            router.plugin_route(str(session.get("plugin_id") or ""))
            if router is not None
            else None
        )
        if route is None:
            _drop_session(bot_data, key)
            await update.effective_message.reply_text(
                "本次操作已结束。发送 /start 查看可用命令。"
            )
            return
    else:
        route = (
            router.direct_message_route(
                str(update.effective_message.text or "")
            )
            if router is not None
            else None
        )
        if route is None:
            return
    try:
        epoch = settings_epoch(context, update)
        result = await route.client.request(
            "message.dispatch",
            {
                "text": str(update.effective_message.text or ""),
                "user_id": update.effective_user.id,
                "chat_id": update.effective_chat.id,
                "update_id": getattr(update, "update_id", None),
            },
            deadline=30,
            idempotency_key=f"telegram:{getattr(update, 'update_id', '')}",
        )
        await deliver_feature_result(update, context, route, result, epoch)
    except Exception as exc:
        code = getattr(exc, "code", "feature_message_failed")
        _log_feature_event(
            "warning",
            "feature.message_dispatch_failed",
            update,
            route,
            operation_id=str(
                getattr(active, "operation_id", "") or ""
            ),
            error_code=code,
            error_type=type(exc).__name__,
            error_message=_safe_error(exc),
        )
        await update.effective_message.reply_text(_unconfirmed_action(code))


def _is_stale_operation_snapshot(operation, active) -> bool:
    if not isinstance(operation, dict) or active is None:
        return False
    if str(operation.get("operation_id") or "") != active.operation_id:
        return False
    try:
        revision = int(operation.get("revision"))
    except (TypeError, ValueError):
        return False
    return revision < active.revision


def settings_epoch(context, update):
    user_data = getattr(context, 'user_data', None)
    owner = _session_key(update)
    generation = user_data.get('settings_epochs', {}).get(owner, 0) if isinstance(user_data,dict) else 0
    return owner, generation


async def deliver_feature_result(update, context, route, result, epoch, *, settings_dispatch=False):
    config_result = isinstance(result,dict) and ('config_navigation' in result or 'config_patch' in result)
    if (settings_dispatch or config_result) and epoch != settings_epoch(context, update):
        from app.handlers.shared_config_handler import _show
        await _show(update, '原配置会话已变化，请使用当前面板。', fresh=True)
        return
    if config_result and 'config_patch' in result:
        return await handle_feature_result(update, context, route, result, source_epoch=epoch)
    return await handle_feature_result(update, context, route, result)


async def handle_feature_result(update, context, route, result: dict, *, source_epoch=None):
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    if isinstance(result, dict) and 'config_navigation' in result:
        from app.runtime.config_settings import NAVIGATION
        from app.handlers.settings_editor import open_section
        from app.handlers.shared_config_handler import _show
        target = result['config_navigation']
        router = context.application.bot_data.get(ROUTER_KEY)
        manager = context.application.bot_data.get(MANAGER_KEY)
        current = router.plugin_route(route.plugin_id) if router else None
        op = result.get('operation')
        if ('config_patch' in result or not isinstance(target,str) or target not in NAVIGATION.get(route.plugin_id,())
            or not init.check_user(update.effective_user.id) or result.get('session') != {'state':'close'}
            or current is None or current.client is not route.client or getattr(manager,'central_config_enabled',False) is not True):
            await _show(update,'配置入口已失效，请重新打开 /config。')
            return
        owner = _session_key(update)
        active = coordinator.active(*owner) if coordinator else None
        binding = context.application.bot_data.get(SESSION_KEY, {}).get(owner, {})
        retired = context.user_data.get('retired_config_sources', {}).get(owner, ())
        if (route.plugin_id in retired or host_draft(update, context)
                or (binding and binding.get('plugin_id') != route.plugin_id)
                or (op is None and (active or binding.get('operation_id')))):
            await _show(update,'原配置会话已变化，请使用当前面板。',fresh=True)
            return
        if op is not None:
            if (not active or not isinstance(op,dict) or op.get('state')!='cancelled'
                or (op.get('chat_id'),op.get('user_id')) != _session_key(update)
                or active.plugin_id!=route.plugin_id or active.operation_id!=op.get('operation_id')
                or coordinator.report(route.plugin_id,op).state!='cancelled'):
                await _show(update,'原配置会话已变化，请重新打开 /config。')
                return
        # An operation's old Telegram card stays bound to its terminal record.
        # Host inputs must live on a fresh message outside that ownership.
        retire_feature_settings(update,context,route.plugin_id)
        return await open_section(update,context,manager,target,fresh=op is not None)
    if isinstance(result,dict) and 'config_patch' in result:
        owner = _session_key(update)
        retired = (getattr(context,'user_data',None) or {}).get('retired_config_sources',{}).get(owner,())
        operation = result.get('operation')
        if (route.plugin_id in retired or host_draft(update,context)
                or (operation is not None and (not isinstance(operation,dict)
                    or (operation.get('chat_id'),operation.get('user_id')) != owner))):
            from app.handlers.shared_config_handler import _show
            await _show(update,'旧配置会话已失效，本次修改未保存。')
            return
    operation_record = None
    operation_segment = None
    stale_operation_snapshot = False
    suppress_operation_projection = False
    operation = result.get("operation") if isinstance(result, dict) else None
    if operation is not None:
        if coordinator is None or not isinstance(operation, dict):
            _log_invalid_feature_response(
                update,
                route,
                "operation_state_invalid",
            )
            await _feature_feedback(
                update,
                "任务状态无效，请重新开始。",
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return
        try:
            normalized_operation = _with_rendered_keyboard(
                route,
                result,
                operation,
            )
            operation_id = str(
                normalized_operation.get("operation_id") or ""
            )
            has_segment = normalized_operation.get("segment") is not None
            needs_adoption_lock = (
                has_segment
                and not coordinator.has_nonlegacy_message_segments(
                    operation_id
                )
            )
            if needs_adoption_lock:
                async with operation_render_lock(
                    context.application,
                    operation_id,
                ):
                    operation_record, operation_segment = (
                        coordinator.accept_segment_report(
                            route.plugin_id,
                            normalized_operation,
                        )
                    )
            elif has_segment:
                operation_record, operation_segment = (
                    coordinator.accept_segment_report(
                        route.plugin_id,
                        normalized_operation,
                    )
                )
            else:
                operation_record = coordinator.report(
                    route.plugin_id,
                    normalized_operation,
                )
            stale_operation_snapshot = _is_stale_operation_snapshot(
                operation,
                operation_record,
            )
        except Exception as exc:
            active = None
            try:
                active = coordinator.active(
                    int(update.effective_chat.id),
                    int(update.effective_user.id),
                )
            except Exception:
                pass
            _log_feature_event(
                "warning",
                "feature.operation_report_rejected",
                update,
                route,
                operation_id=str(
                    operation.get("operation_id") or ""
                ),
                submitted_state=str(
                    operation.get("state") or ""
                ),
                submitted_stage=str(
                    operation.get("stage") or ""
                ),
                submitted_revision=operation.get("revision"),
                active_operation_id=str(
                    getattr(active, "operation_id", "") or ""
                ),
                active_state=str(
                    getattr(active, "state", "") or ""
                ),
                active_revision=getattr(active, "revision", None),
                error_code=str(
                    getattr(exc, "code", "")
                    or type(exc).__name__
                ),
                error_type=type(exc).__name__,
                error_message=_safe_error(exc),
            )
            await _feature_feedback(
                update,
                "任务状态未更新，请稍后重试。",
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return
    if isinstance(result, dict) and "config_patch" in result:
        await _apply_feature_config_patch(update, context, route, result, source_epoch=source_epoch)
        return
    query = getattr(update, "callback_query", None)
    menu_id = getattr(getattr(query, "message", None), "message_id", None)
    if (operation_record is not None and operation_segment is None and route.plugin_id == "sync"
            and isinstance(menu_id, int)
            and str(getattr(query, "data", "")).startswith("sync:scan:")
            and (operation_record.chat_id, operation_record.user_id) == _session_key(update)):
        if not await render_manual_scan(context.application, operation_record, menu_id):
            await ProgressMessage.for_update(update).finish("扫描请求已处理，请查看最新任务消息。")
        return
    native_feedback_only = operation_record is None and _native_callback_source(update, context)
    if (
        operation_record is not None
        and stale_operation_snapshot
        and coordinator.has_nonlegacy_message_segments(
            operation_record.operation_id
        )
    ):
        return
    if operation_record is not None and stale_operation_snapshot:
        message_id = await render_operation(
            context.application,
            context.application.bot_data.get(ROUTER_KEY),
            operation_record,
        )
        message_kind = (
            operation_record.message_kind
            if message_id is not None
            else None
        )
        rendered = True
    elif operation_record is not None and operation_segment is not None:
        message_id = await render_operation(
            context.application,
            context.application.bot_data.get(ROUTER_KEY),
            operation_record,
        )
        message_kind = (
            operation_segment.presentation_kind
            if message_id is not None
            else None
        )
        rendered = True
    elif operation_record is not None:
        async with operation_render_lock(
            context.application,
            operation_record.operation_id,
        ):
            current = coordinator.get(operation_record.operation_id)
            if current is not None:
                operation_record = current
            if coordinator.has_nonlegacy_message_segments(
                operation_record.operation_id
            ):
                message_id = None
                message_kind = None
                rendered = True
                suppress_operation_projection = True
            else:
                rendered, message_id, message_kind = await _render_actions(
                    update,
                    context,
                    route,
                    result,
                    operation_record=operation_record,
                )
                if rendered and message_id is not None:
                    operation_record = coordinator.set_message_id(
                        operation_record.operation_id,
                        message_id,
                        message_kind,
                    )
    else:
        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            result,
        )
    if not rendered:
        return
    session = result.get("session") if isinstance(result, dict) else None
    if session is None:
        if (
            operation_record is not None
            and message_id is None
            and not suppress_operation_projection
        ):
            await render_operation(context.application, None, operation_record)
        return
    if not isinstance(session, dict) or session.get("state") not in {"open", "close"}:
        _log_invalid_feature_response(
            update,
            route,
            "session_state_invalid",
            operation_record=operation_record,
        )
        await _feature_feedback(
            update,
            "会话状态无效，请重新开始。",
            prefer_edit=bool(getattr(update, "callback_query", None)),
            context=context,
        )
        return
    if native_feedback_only:
        # A legacy session hint cannot retire an authoritative operation card.
        return
    key = _session_key(update)
    operation_id = (
        operation_record.operation_id if operation_record is not None else ""
    )
    current_operation = (
        coordinator.get(operation_id) if operation_id and coordinator is not None else None
    )
    if operation_id and (
        current_operation is None
        or current_operation.state in TERMINAL_STATES
        or current_operation.plugin_id != route.plugin_id
        or (current_operation.chat_id, current_operation.user_id) != key
    ):
        # Rendering awaits Telegram and can race background completion or a
        # newer task. An old result must not reopen or retire the newer session.
        _drop_operation_session(
            context.application.bot_data, key, route.plugin_id, operation_id,
        )
    elif (
        operation_id
        and session["state"] == "close"
        and _is_stale_operation_snapshot(operation, current_operation)
    ):
        pass
    elif session["state"] == "open":
        sessions = context.application.bot_data.setdefault(SESSION_KEY, {})
        sessions[key] = {
            "plugin_id": route.plugin_id,
            "expires_at": time.time() + SESSION_TTL_SECONDS,
        }
        if operation_id:
            sessions[key]["operation_id"] = operation_id
    else:
        if operation_id:
            _drop_operation_session(
                context.application.bot_data, key, route.plugin_id, operation_id,
            )
        else:
            _drop_session(context.application.bot_data, key)
        active = coordinator.active(*key) if coordinator is not None else None
        if (
            active is not None
            and active.plugin_id == route.plugin_id
            and (not operation_id or active.operation_id == operation_id)
            and active.state == "awaiting_input"
            and not _is_stale_operation_snapshot(operation, active)
        ):
            operation_record = coordinator.report(route.plugin_id, {
                "operation_id": active.operation_id,
                "chat_id": active.chat_id,
                "user_id": active.user_id,
                "state": "cancelled",
                "stage": active.stage,
                "status_text": "已退出。",
                "control": "",
                "revision": active.revision + 1,
                "details": dict(active.details),
            })
    if operation_record is not None and message_id is None:
        await render_operation(context.application, None, operation_record)


def _with_rendered_keyboard(route, result: dict, operation: dict) -> dict:
    normalized = deepcopy(operation)
    actions = result.get("actions") if isinstance(result, dict) else None
    if not isinstance(actions, list):
        return normalized
    for action in reversed(actions):
        if not isinstance(action, dict):
            continue
        data = action.get("data")
        details = dict(normalized.get("details") or {})
        if isinstance(data, dict) and "keyboard" in data:
            if _keyboard_markup(route, data) is False:
                return normalized
            details["keyboard"] = deepcopy(data["keyboard"])
        else:
            details.pop("keyboard", None)
        if action.get("kind") in {"send_photo", "edit_photo"}:
            photo_url = _photo_url(data)
            if photo_url is False:
                return normalized
            details["photo_url"] = photo_url
            details.pop("poster_items", None)
        elif action.get("kind") == "send_photo_grid":
            poster_items = _poster_items(data)
            if poster_items is False:
                return normalized
            details["poster_items"] = poster_items
            details.pop("photo_url", None)
        else:
            details.pop("photo_url", None)
            details.pop("poster_items", None)
        parse_mode = (
            data.get("parse_mode")
            if isinstance(data, dict)
            else None
        )
        if parse_mode in {"HTML", "MarkdownV2"}:
            details["parse_mode"] = parse_mode
        else:
            details.pop("parse_mode", None)
        normalized["details"] = details
        return normalized
    return normalized


def merge_nested_patch(current: dict, patch: dict) -> dict:
    result = deepcopy(current if isinstance(current, dict) else {})
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_nested_patch(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


async def _apply_feature_config_patch(update, context, route, result: dict, *, source_epoch=None):
    patch = result.get("config_patch")
    progress = ProgressMessage.for_update(update)
    if _native_callback_source(update, context) or _message_has_photo(update.effective_message):
        progress = ProgressMessage(update.effective_message.reply_text)

    async def finish(state, text):
        _finish_feature_config_operation(context, route, result, state=state, status_text=text)
        await progress.finish(text)

    if not isinstance(patch, dict) or not patch:
        await finish("failed", "配置内容无效。本次修改未保存，请重新打开 /config。")
        return
    manager = context.application.bot_data.get(MANAGER_KEY)
    if manager is None:
        await finish("failed", "配置暂不可用。本次修改未保存，请稍后再发送 /config。")
        return
    central_mode = getattr(manager, "central_config_enabled", False) is True
    try:
        previous = {} if central_mode else manager.config(route.plugin_id).get("config") or {}
        configured = patch if central_mode else merge_nested_patch(previous, patch)
    except Exception:
        await finish("failed", "无法读取原配置。本次修改未保存，请检查 config.yaml。")
        return
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    operation = result.get("operation") if isinstance(result, dict) else None
    operation_id = str(
        operation.get("operation_id")
        if isinstance(operation, dict)
        else ""
    )
    cancel_event = threading.Event()
    if coordinator is not None and operation_id:
        record = coordinator.get(operation_id)
        if record is not None and record.state not in TERMINAL_STATES:
            coordinator.report(route.plugin_id, {
                "operation_id": record.operation_id,
                "chat_id": record.chat_id,
                "user_id": record.user_id,
                "state": "running",
                "stage": "config_apply",
                "status_text": "正在保存配置…",
                "control": "rollback",
                "revision": record.revision + 1,
                "details": {
                    **dict(record.details),
                    "rollback_scope": "feature_config_and_route",
                },
            })
            tasks = context.application.bot_data.setdefault(
                CONFIG_OPERATION_TASKS_KEY, {}
            )
            tasks[operation_id] = {
                "cancel_event": cancel_event,
                "plugin_id": route.plugin_id,
            }
    try:
        await progress.start("正在保存配置…")
        configure = manager.configure_patch if central_mode else manager.configure
        source = getattr(getattr(route, 'client', None), 'process', None)
        def should_cancel():
            return cancel_event.is_set() or (
                source_epoch is not None and source_epoch != settings_epoch(context, update)
            )

        if should_cancel():
            raise PluginOperationError("config_cancelled", "Settings session changed")
        outcome = await configure(
            route.plugin_id,
            configured,
            **({'source_process': source} if central_mode and source is not None else {}),
            should_cancel=should_cancel if operation_id or source_epoch is not None else None,
        )
    except PluginOperationError as exc:
        if exc.code == "config_cancelled":
            await finish("rolled_back", "已取消，仍使用原设置。")
        elif cancel_event.is_set() or exc.code == "config_rollback_failed":
            await finish("partially_rolled_back", "恢复结果未知，请在 /config 核对。")
        elif config_result_uncertain(exc):
            await finish("interrupted", "保存结果待核对，请先在 /config 查看当前设置。")
        else:
            await finish("failed", _module_error(exc))
        return
    except Exception:
        await finish("failed", "保存结果未知，请在 /config 核对。")
        return
    finally:
        tasks = context.application.bot_data.get(CONFIG_OPERATION_TASKS_KEY)
        if isinstance(tasks, dict):
            tasks.pop(operation_id, None)
            if not tasks:
                context.application.bot_data.pop(
                    CONFIG_OPERATION_TASKS_KEY, None
                )
    if cancel_event.is_set() and not central_mode:
        try:
            await manager.configure(route.plugin_id, previous)
        except Exception:
            await finish("partially_rolled_back", "未能恢复原设置，请在 /config 核对。")
            return
        await finish("rolled_back", "已取消，仍使用原设置。")
        return
    _drop_session(context.application.bot_data, _session_key(update))
    saved_feedback = central_config_saved_feedback(outcome) if central_mode else "配置已更新。"
    await finish("completed", saved_feedback)


def _finish_feature_config_operation(
    context, route, result: dict, *, state: str, status_text: str
):
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    operation = result.get("operation") if isinstance(result, dict) else None
    if coordinator is None or not isinstance(operation, dict):
        return None
    operation_id = str(operation.get("operation_id") or "")
    record = coordinator.get(operation_id) if operation_id else None
    if (
        record is None
        or record.plugin_id != route.plugin_id
        or record.state in TERMINAL_STATES
    ):
        return record
    return coordinator.report(route.plugin_id, {
        "operation_id": record.operation_id,
        "chat_id": record.chat_id,
        "user_id": record.user_id,
        "state": state,
        "stage": record.stage,
        "status_text": status_text,
        "control": "",
        "revision": record.revision + 1,
        "details": dict(record.details),
    })


async def _render_actions(
    update,
    context,
    route,
    result: dict,
    *,
    operation_record=None,
) -> tuple[bool, int | None, str | None]:
    feedback_only = _native_callback_source(update, context)
    actions = result.get("actions") if isinstance(result, dict) else None
    if not isinstance(actions, list) or len(actions) > 20:
        _log_invalid_feature_response(
            update,
            route,
            (
                "actions_invalid"
                if not isinstance(actions, list)
                else "actions_limit_exceeded"
            ),
            operation_record=operation_record,
        )
        await _feature_feedback(
            update,
            _INVALID_MODULE_RESPONSE,
            prefer_edit=bool(getattr(update, "callback_query", None)),
            context=context,
        )
        return False, None, None
    last_message_id = None
    last_message_kind = None
    source_keyboard_resolved = False
    for index, action in enumerate(actions):
        if not isinstance(action, dict) or action.get("kind") not in _SAFE_ACTIONS:
            _log_invalid_feature_response(
                update,
                route,
                (
                    "action_invalid"
                    if not isinstance(action, dict)
                    else "action_kind_invalid"
                ),
                action_index=index,
                operation_record=operation_record,
            )
            await _feature_feedback(
                update,
                _INVALID_MODULE_RESPONSE,
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return False, None, None
        text = str(action.get("text") or "")
        if not text:
            _log_invalid_feature_response(
                update,
                route,
                "action_text_missing",
                action_index=index,
                operation_record=operation_record,
            )
            await _feature_feedback(
                update,
                _INVALID_MODULE_RESPONSE,
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return False, None, None
        if len(text) > 4096:
            text = text[:4075].rstrip() + "\n…内容已截断"
        parse_mode = action.get("parse_mode")
        if parse_mode not in {None, "HTML", "MarkdownV2"}:
            parse_mode = None
        kwargs = {"parse_mode": parse_mode} if parse_mode else {}
        action_data = action.get("data")
        reply_markup = _keyboard_markup(route, action_data)
        if reply_markup is False:
            _log_invalid_feature_response(
                update,
                route,
                "action_data_invalid",
                action_index=index,
                operation_record=operation_record,
            )
            await _feature_feedback(
                update,
                _INVALID_MODULE_RESPONSE,
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return False, None, None
        if index == len(actions) - 1 and operation_record is not None:
            control_markup = operation_markup(operation_record)
            if control_markup is not None and not _has_explicit_control(action_data):
                rows = list(reply_markup.inline_keyboard) if reply_markup is not None else []
                rows.extend(control_markup.inline_keyboard)
                reply_markup = InlineKeyboardMarkup(rows)
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        photo_action = action["kind"] in {"send_photo", "edit_photo"}
        grid_action = action["kind"] == "send_photo_grid"
        photo_url = _photo_url(action_data) if photo_action else None
        poster_items = _poster_items(action_data) if grid_action else None
        if photo_url is False or (
            not photo_action
            and not grid_action
            and isinstance(action_data, dict)
            and "photo_url" in action_data
        ) or poster_items is False:
            _log_invalid_feature_response(
                update,
                route,
                "photo_data_invalid",
                action_index=index,
                operation_record=operation_record,
            )
            await _feature_feedback(
                update,
                _INVALID_MODULE_RESPONSE,
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return False, None, None
        if (
            not grid_action
            and isinstance(action_data, dict)
            and "poster_items" in action_data
        ):
            _log_invalid_feature_response(
                update,
                route,
                "poster_data_invalid",
                action_index=index,
                operation_record=operation_record,
            )
            await _feature_feedback(
                update,
                _INVALID_MODULE_RESPONSE,
                prefer_edit=bool(getattr(update, "callback_query", None)),
                context=context,
            )
            return False, None, None
        if feedback_only:
            # Without an operation report, actions only carry standalone text.
            # In particular they cannot install unversioned controls on the card.
            await _feature_feedback(update, text, context=context)
            continue
        delivered_action = str(action["kind"])
        if action["kind"] in {"edit_message", "edit_photo"}:
            rendered_kind = "photo" if (
                action["kind"] == "edit_photo"
                or _message_has_photo(update.effective_message)
            ) else "text"

            async def edit_current():
                if rendered_kind == "text":
                    return await update.effective_message.edit_text(text, **kwargs)
                caption, caption_parse_mode = bounded_photo_caption(text, parse_mode)
                media_kwargs = dict(kwargs)
                media_kwargs.pop("parse_mode", None)
                if reply_markup is None:
                    media_kwargs["reply_markup"] = {"inline_keyboard": []}
                if action["kind"] == "edit_message":
                    if caption_parse_mode:
                        media_kwargs["parse_mode"] = caption_parse_mode
                    return await update.effective_message.edit_caption(
                        caption=caption, **media_kwargs,
                    )
                return await update.effective_message.edit_media(
                    media=InputMediaPhoto(
                        media=photo_url, caption=caption, parse_mode=caption_parse_mode,
                    ),
                    **media_kwargs,
                )

            try:
                sent = await retry_message_edit(
                    edit_current,
                    operation_id=getattr(operation_record, "operation_id", None),
                    message_id=getattr(update.effective_message, "message_id", None),
                )
            except Exception as exc:
                _log_feature_event(
                    "warning", "feature.message_edit_failed", update, route,
                    error=f"{type(exc).__name__}: {exc}",
                )
                if (route.plugin_id == "sync" and operation_record is None
                        and str(getattr(update.callback_query, "data", "")).startswith("sync:scan:")
                        and reply_markup is None):
                    await ProgressMessage(update.effective_message.reply_text).finish(text)
                return False, None, None
            edited_source = True
        elif action["kind"] == "send_message":
            sent = await update.effective_message.reply_text(text, **kwargs)
            rendered_kind = "text"
            edited_source = False
        else:
            caption, caption_parse_mode = bounded_photo_caption(
                text,
                parse_mode,
            )
            media_kwargs = dict(kwargs)
            media_kwargs.pop("parse_mode", None)
            try:
                if grid_action:
                    photo_grid = await asyncio.to_thread(
                        build_poster_grid,
                        poster_items,
                    )
                    if caption_parse_mode:
                        media_kwargs["parse_mode"] = caption_parse_mode
                    sent = await update.effective_message.reply_photo(
                        photo=photo_grid,
                        caption=caption,
                        **media_kwargs,
                    )
                    edited_source = False
                else:
                    if caption_parse_mode:
                        media_kwargs["parse_mode"] = caption_parse_mode
                    sent = await update.effective_message.reply_photo(
                        photo=photo_url,
                        caption=caption,
                        **media_kwargs,
                    )
                    edited_source = False
                rendered_kind = "photo"
            except Exception as exc:
                if grid_action:
                    _log_feature_event(
                        "warning",
                        "poster_grid_unavailable",
                        update,
                        route,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                sent = await update.effective_message.reply_text(text, **kwargs)
                rendered_kind = "text"
                edited_source = False
                delivered_action = "send_message"
        if (
            getattr(update, "callback_query", None) is not None
            and not source_keyboard_resolved
        ):
            if not edited_source or reply_markup is None:
                await _clear_callback_keyboard(update)
            source_keyboard_resolved = True
        candidate = getattr(sent, "message_id", None)
        if not isinstance(candidate, int) and action["kind"] in {
            "edit_message", "edit_photo",
        }:
            candidate = getattr(update.effective_message, "message_id", None)
        if isinstance(candidate, int) and candidate > 0:
            last_message_id = candidate
            last_message_kind = rendered_kind
        _log_delivered_feature_action(
            update,
            route,
            operation_record=operation_record,
            action_index=index,
            requested_action=str(action["kind"]),
            delivered_action=delivered_action,
            text=text,
            parse_mode=parse_mode,
            action_data=action_data,
            message_id=candidate if isinstance(candidate, int) and candidate > 0 else None,
            message_kind=rendered_kind,
        )
    return True, last_message_id, last_message_kind


async def _clear_callback_keyboard(update):
    query = getattr(update, "callback_query", None)
    editor = getattr(query, "edit_message_reply_markup", None)
    if not callable(editor):
        return
    try:
        await editor(reply_markup=None)
    except Exception:
        pass


def _message_has_photo(message) -> bool:
    photo = getattr(message, "photo", None)
    return isinstance(photo, (list, tuple)) and bool(photo)


def _has_explicit_control(data) -> bool:
    if not isinstance(data, dict) or not isinstance(data.get("keyboard"), list):
        return False
    labels = {"退出", "取消", "取消任务", "取消并回滚", "结束", "中断任务"}
    return any(
        isinstance(button, dict) and str(button.get("text") or "").strip() in labels
        for row in data["keyboard"]
        if isinstance(row, list)
        for button in row
    )


def _keyboard_markup(route, data):
    if data is None:
        return None
    if not isinstance(data, dict) or set(data) - {
        "keyboard",
        "photo_url",
        "poster_items",
        "parse_mode",
    }:
        return False
    keyboard = data.get("keyboard")
    if keyboard is None:
        return None
    if not isinstance(keyboard, list) or not keyboard or len(keyboard) > 10:
        return False
    namespaces = set(getattr(getattr(route, "manifest", None), "callbacks", ()))
    rows = []
    for row in keyboard:
        if not isinstance(row, list) or not row or len(row) > 8:
            return False
        buttons = []
        for button in row:
            if not isinstance(button, dict) or set(button) != {"text", "callback_data"}:
                return False
            text = str(button.get("text") or "")
            callback_data = str(button.get("callback_data") or "")
            namespace, separator, _payload = callback_data.partition(":")
            if (
                not text
                or not separator
                or namespace not in namespaces
                or len(callback_data.encode("utf-8")) > 64
            ):
                return False
            buttons.append(InlineKeyboardButton(text, callback_data=callback_data))
        rows.append(buttons)
    return InlineKeyboardMarkup(
        deduplicate_terminal_controls(rows)
    )


def _photo_url(data):
    if not isinstance(data, dict):
        return False
    photo_url = str(data.get("photo_url") or "").strip()
    if (
        not photo_url.startswith("https://")
        or len(photo_url) > 2048
        or any(character.isspace() for character in photo_url)
    ):
        return False
    return photo_url


def _poster_items(data):
    if not isinstance(data, dict):
        return False
    raw_items = data.get("poster_items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 6:
        return False
    result = []
    for index, item in enumerate(raw_items, 1):
        if not isinstance(item, dict):
            return False
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            return False
        title = " ".join(str(item.get("title") or "").split())
        poster_url = str(item.get("poster_url") or "").strip()
        if (
            number != index
            or not title
            or len(title) > 200
            or (
                poster_url
                and (
                    not poster_url.startswith("https://")
                    or len(poster_url) > 2048
                    or any(
                        character.isspace()
                        for character in poster_url
                    )
                )
            )
        ):
            return False
        result.append({
            "number": number,
            "title": title,
            "poster_url": poster_url,
        })
    return result


def _native_callback_source(update, context=None):
    query = getattr(update, "callback_query", None)
    if query is None:
        return False
    if _decode_segment_callback(str(getattr(query, "data", "") or "")) is not None:
        return True
    if context is None:
        return False
    coordinator = context.application.bot_data.get(COORDINATOR_KEY)
    message_id = getattr(getattr(query, "message", None), "message_id", None)
    if coordinator is None or not isinstance(message_id, int):
        return False
    record = coordinator.find_message_operation(
        update.effective_chat.id, update.effective_user.id, message_id,
    )
    return record is not None and coordinator.has_nonlegacy_message_segments(record.operation_id)


async def _feature_feedback(update, text: str, *, prefer_edit: bool = False, context=None):
    query = getattr(update, "callback_query", None)
    if _native_callback_source(update, context):
        # Error feedback must not compete with the owned card's renderer.
        prefer_edit = False
    action = "send_message"
    if (
        prefer_edit
        and query is not None
        and hasattr(query, "edit_message_text")
        and not _message_has_photo(update.effective_message)
    ):
        delivered = await query.edit_message_text(text)
        action = "edit_message"
    else:
        delivered = await update.effective_message.reply_text(text)
    logger = getattr(init, "logger", None)
    method = getattr(logger, "info", None) if logger is not None else None
    if callable(method):
        message = getattr(query, "message", None) if action == "edit_message" else delivered
        method(
            "Telegram 提示消息已送达",
            event_name="telegram.feedback.delivered",
            diagnostic_fields={
                "stage": "telegram_delivery",
                "status": "completed",
                "input": {
                    "update_id": getattr(update, "update_id", None),
                    "chat_id": getattr(
                        getattr(update, "effective_chat", None), "id", None
                    ),
                    "user_id": getattr(
                        getattr(update, "effective_user", None), "id", None
                    ),
                },
                "user_surface": {
                    "direction": "outgoing",
                    "action": action,
                    "text": str(text),
                },
                "output": {
                    "message_id": getattr(message, "message_id", None),
                },
            },
        )


def _session_key(update):
    return (int(update.effective_chat.id), int(update.effective_user.id))


def retire_feature_settings(update,context,plugin_id=None):
    key=_session_key(update)
    sessions=context.application.bot_data.get(SESSION_KEY,{})
    source=plugin_id or sessions.get(key,{}).get('plugin_id')
    epochs = context.user_data.setdefault('settings_epochs', {})
    epochs[key] = epochs.get(key, 0) + 1
    if source:
        context.user_data.setdefault('retired_config_sources',{}).setdefault(key,set()).add(source)
    _drop_session(context.application.bot_data,key)


def start_feature_settings(update,context,plugin_id):
    retire_feature_settings(update,context)
    key=_session_key(update)
    retired=context.user_data.get('retired_config_sources',{})
    if key in retired:
        retired[key].discard(plugin_id)
    clear_host_draft(update, context)


def _drop_session(bot_data: dict, key):
    sessions = bot_data.get(SESSION_KEY)
    if not isinstance(sessions, dict):
        return
    sessions.pop(key, None)
    if not sessions:
        bot_data.pop(SESSION_KEY, None)


def _drop_operation_session(bot_data: dict, key, plugin_id: str, operation_id: str):
    sessions = bot_data.get(SESSION_KEY)
    session = sessions.get(key) if isinstance(sessions, dict) else None
    if (
        isinstance(session, dict)
        and session.get("plugin_id") == plugin_id
        and session.get("operation_id") == operation_id
    ):
        _drop_session(bot_data, key)


def _clear_plugin_sessions(bot_data: dict, plugin_id: str):
    sessions = bot_data.get(SESSION_KEY)
    if not isinstance(sessions, dict):
        return
    for key, session in list(sessions.items()):
        if isinstance(session, dict) and session.get("plugin_id") == str(plugin_id):
            sessions.pop(key, None)
    if not sessions:
        bot_data.pop(SESSION_KEY, None)


def _clear_config_user_data(user_data: dict):
    for key in list(user_data):
        if str(key).startswith("host_config_"):
            user_data.pop(key, None)
