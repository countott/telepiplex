from __future__ import annotations

import re
import warnings
from collections.abc import Mapping

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters
from telegram.warnings import PTBUserWarning

from app.handlers.plugin_handler import (
    ROUTER_KEY, deliver_feature_result, dynamic_command_gateway, init,
    retire_feature_settings, settings_epoch, start_feature_settings,
)
from app.handlers.shared_config_handler import (
    CONFIG_SHARED, clear_host_draft, host_draft, shared_config_callback, shared_config_message,
)
from app.runtime.command_catalog import HOST_RESERVED_COMMANDS
from app.runtime.telegram_feedback import answer_button
from app.runtime.telegram_text import configure_module_label
from app.runtime.config_settings import HOST_MODULES, SHORTCUTS


CONFIG_SELECT_PLUGIN = 80
MANAGER_KEY = "telepiplex_plugin_manager"
_DIRECT_CALLBACK_RE = re.compile(
    r"^host-config-direct:(?P<plugin_id>[a-z][a-z0-9-]{0,63})$"
)


def _safe_error(value) -> str:
    return re.sub(
        r"(?i)(token|secret|password|api[_-]?key)\s*[=:]\s*\S+",
        r"\1=***redacted***",
        str(value),
    )[:1000]


def clear_config_session(update, context):
    context.user_data.pop("host_config_plugins", None)
    clear_host_draft(update, context)


def _state_label(state: dict) -> str:
    name = str(state.get("state") or "")
    if name == "configurable":
        return "可配置"
    if name == "invalid_config":
        return "配置有误，请检查设置"
    if name == "invalid_schema":
        return "无法读取配置格式，请检查模块版本"
    if name == "invalid_declaration":
        return "配置入口声明无效"
    if name == "not_configurable":
        return "未提供独立配置向导"
    if name == "route_unavailable":
        missing = "、".join(state.get("missing_capabilities") or [])
        return f"缺少依赖：{missing}" if missing else "模块未运行，请检查 /plugin"
    return "暂时无法读取配置，请稍后再试"


async def _show_config_menu(update, context, *, edit: bool):
    manager = context.application.bot_data.get(MANAGER_KEY)
    if manager is None:
        text = "模块管理暂不可用。请稍后再试。"
        if edit and update.callback_query:
            await update.callback_query.edit_message_text(text)
        else:
            await update.effective_message.reply_text(text)
        return ConversationHandler.END

    central = getattr(manager, "central_config_enabled", False) is True
    plugin_ids = []
    lines = []
    for status in manager.doctor():
        plugin_id = str(status.get("plugin_id") or "")
        if not plugin_id:
            continue
        try:
            state = manager.config_state(plugin_id)
        except Exception as exc:
            state = {
                "plugin_id": plugin_id,
                "version": status.get("version") or "",
                "state": "config_state_failed",
                "configurable": False,
                "error_code": getattr(exc, "code", "config_state_failed"),
            }
        # Configurable modules already have a button. Only explain exceptions here.
        if state.get("state") != "configurable":
            lines.append(f"• {plugin_id}（{_state_label(state)}）")
        if state.get("configurable") or (central and plugin_id in HOST_MODULES and
                                         state.get("state") in {"route_unavailable", "invalid_config"}):
            plugin_ids.append(plugin_id)

    clear_config_session(update, context)
    retire_feature_settings(update,context)
    context.user_data["host_config_plugins"] = plugin_ids
    text = "设置"
    if lines:
        text += "\n" + "\n".join(lines)
    elif not plugin_ids:
        text = "尚未安装模块。可先配置，或用 /plugin 安装。" if central else "用 /plugin 安装模块后再配置。"

    rows = [
        [InlineKeyboardButton(
            configure_module_label(plugin_id),
            callback_data=(f"host-config-direct:{plugin_id}" if central and plugin_id in HOST_MODULES
                           else f"host-config-plugin:{index}"),
        )]
        for index, plugin_id in enumerate(plugin_ids)
    ]
    if central:
        rows.insert(0, [InlineKeyboardButton(
            "基础配置、目录与迁移诊断", callback_data="host-config-shared:open",
        )])

    if rows:
        rows.append([InlineKeyboardButton("退出", callback_data="host-config-cancel")])
    markup = InlineKeyboardMarkup(rows) if rows else None
    kwargs = {"reply_markup": markup} if markup is not None else {}
    if edit and update.callback_query:
        await update.callback_query.edit_message_text(text, **kwargs)
    else:
        await update.effective_message.reply_text(text, **kwargs)
    return CONFIG_SELECT_PLUGIN if rows else ConversationHandler.END


async def config_command(update, context):
    if not init.check_user(update.effective_user.id):
        await update.effective_message.reply_text("当前账号无权修改配置。")
        return ConversationHandler.END
    return await _show_config_menu(update, context, edit=False)


async def config_open_callback(update, context):
    query = update.callback_query
    await answer_button(query)
    if not init.check_user(update.effective_user.id):
        await query.edit_message_text("当前账号无权修改配置。")
        return ConversationHandler.END
    return await _show_config_menu(update, context, edit=True)


def _callback_index(data: str) -> int:
    try:
        index = int(str(data or "").removeprefix("host-config-plugin:"))
    except ValueError:
        return -1
    return index


async def _dispatch_config(plugin_id: str, update, context, *, authorize=False):
    manager = context.application.bot_data.get(MANAGER_KEY)
    router = context.application.bot_data.get(ROUTER_KEY)
    if not authorize and plugin_id in HOST_MODULES and getattr(manager, "central_config_enabled", False) is True:
        from app.handlers.settings_editor import open_module
        return await open_module(update, context, manager, plugin_id)
    clear_config_session(update, context)
    try:
        route = router.plugin_route(plugin_id) if router is not None else None
        if authorize:
            if plugin_id != "download" or route is None or not any(
                item.name == "auth" for item in route.manifest.commands
            ):
                raise RuntimeError("authorization_unavailable")
            command = "auth"
        else:
            state = manager.config_state(plugin_id)
            command = str(state.get("command") or "")
            if not state.get("configurable") or route is None or not command:
                raise RuntimeError(state.get("error_code") or "config_unavailable")
        start_feature_settings(update, context, plugin_id)
        epoch = settings_epoch(context, update)
        result = await route.client.request(
            "command.dispatch",
            {
                "command": command,
                "args": [],
                "text": "/auth" if authorize else "/config",
                "user_id": update.effective_user.id,
                "chat_id": update.effective_chat.id,
                "update_id": getattr(update, "update_id", None),
            },
            deadline=30,
            idempotency_key=f"telegram:{getattr(update, 'update_id', '')}:config",
        )
        await deliver_feature_result(update, context, route, result, epoch, settings_dispatch=True)
    except Exception:
        await update.callback_query.edit_message_text(
            "115 授权暂不可用。请在 /plugin 检查 download 是否已启用。" if authorize else "暂时无法打开设置。请在 /plugin 检查模块状态后重试。"
        )
    if host_draft(update, context):
        return CONFIG_SHARED
    return ConversationHandler.END


async def select_config_plugin(update, context):
    query = update.callback_query
    await answer_button(query)
    if not init.check_user(update.effective_user.id):
        await query.edit_message_text("当前账号无权修改配置。")
        return ConversationHandler.END
    index = _callback_index(query.data)
    plugin_ids = context.user_data.get("host_config_plugins") or []
    if index < 0 or index >= len(plugin_ids):
        await query.edit_message_text("配置会话已过期。请重新打开 /config。")
        return ConversationHandler.END
    return await _dispatch_config(plugin_ids[index], update, context)


async def direct_config_callback(update, context):
    query = update.callback_query
    await answer_button(query)
    if not init.check_user(update.effective_user.id):
        await query.edit_message_text("当前账号无权修改配置。")
        return ConversationHandler.END
    match = _DIRECT_CALLBACK_RE.fullmatch(str(query.data or ""))
    if match is None:
        await query.edit_message_text("配置入口已失效。请重新打开 /config。")
        return ConversationHandler.END
    return await _dispatch_config(match.group("plugin_id"), update, context)


async def quit_config_conversation(update, context):
    clear_config_session(update, context)
    if update.callback_query:
        await answer_button(update.callback_query)
        await update.callback_query.edit_message_text("已退出配置。")
    else:
        await update.effective_message.reply_text("已退出配置。")
    return ConversationHandler.END


def register_feature_config_handlers(application):
    class RoutedCommand(filters.MessageFilter):
        def filter(self, message):
            if not isinstance(application.bot_data, Mapping):
                return False
            router = application.bot_data.get(ROUTER_KEY)
            command = message.text.split()[0].lstrip('/').partition('@')[0].lower()
            return (command not in HOST_RESERVED_COMMANDS | {'q'} and router is not None
                    and router.command_route(command) is not None)

    async def switch_to_feature(update, context):
        if not init.check_user(update.effective_user.id):
            return ConversationHandler.END
        context.user_data.pop('host_config_plugins',None)
        await dynamic_command_gateway(update, context)
        return CONFIG_SHARED if host_draft(update, context) else ConversationHandler.END

    feature_command = filters.COMMAND & RoutedCommand()
    switch = MessageHandler(feature_command, switch_to_feature)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBUserWarning)
        handler = ConversationHandler(
            entry_points=[
                CommandHandler("config", config_command),
                CommandHandler(tuple(SHORTCUTS), switch_to_feature),
                CallbackQueryHandler(shared_config_callback, pattern=r"^host-config-shared:(?:go:|e:|confirm:|open$)"),
                CallbackQueryHandler(config_open_callback, pattern=r"^host-config-open$"),
                CallbackQueryHandler(
                    direct_config_callback,
                    pattern=r"^host-config-direct:[a-z][a-z0-9-]{0,63}$",
                ),
            ],
            states={
                CONFIG_SELECT_PLUGIN: [
                    switch,
                    CallbackQueryHandler(shared_config_callback, pattern=r"^host-config-shared:"),
                    CallbackQueryHandler(
                        select_config_plugin,
                        pattern=r"^host-config-plugin:\d+$",
                    ),
                    CallbackQueryHandler(
                        quit_config_conversation,
                        pattern=r"^host-config-cancel$",
                    ),
                ],
                CONFIG_SHARED: [
                    CallbackQueryHandler(shared_config_callback, pattern=r"^host-config-shared:"),
                    MessageHandler(
                        filters.TEXT & ~feature_command & ~filters.Regex(
                            re.compile(
                                r"^/(?:" + "|".join(sorted(HOST_RESERVED_COMMANDS | {"q"}))
                                + r")(?:@\w+)?(?:\s|$)", re.IGNORECASE,
                            )
                        ),
                        shared_config_message,
                    ),
                    switch,
                ],
            },
            fallbacks=[CommandHandler("q", quit_config_conversation)],
            allow_reentry=True,
        )
    application.add_handler(handler)
