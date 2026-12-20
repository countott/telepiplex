from __future__ import annotations

from copy import deepcopy
import secrets
import time

from telepiplex_plugin_sdk.storage_paths import normalize_115_directory

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ConversationHandler
from app.runtime.telegram_feedback import ProgressMessage, answer_button

try:
    import init
except ModuleNotFoundError:
    from app import init


CONFIG_SHARED = 81
SESSION_KEY = "host_shared_config"
_LAST_SAVE = "host_config_last_save"
_SAVE_FEEDBACK_SECONDS = 60
_SAVING = "正在保存设置，请稍候…"
_PREFIX = "host-config-shared:"
_LABELS = {
    "live_action_movie": "真人电影",
    "animated_movie": "动画电影",
    "live_action_series": "真人剧集",
    "animated_series": "动画剧集",
}


def _keyboard(rows):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=_PREFIX + action) for label, action in row]
        for row in rows
    ])


async def _show(update, text, rows=(), *, fresh=False):
    kwargs = {"reply_markup": _keyboard(rows)} if rows else {}
    if update.callback_query is not None and not fresh:
        await ProgressMessage.for_update(update).finish(text, **kwargs)
    else:
        await update.effective_message.reply_text(text, **kwargs)


def _owner(update):
    return update.effective_chat.id, update.effective_user.id


def host_draft(update, context):
    user_data = getattr(context, 'user_data', None)
    if isinstance(user_data, dict):
        return user_data.get(SESSION_KEY, {}).get(_owner(update))
    return None


def set_host_draft(update, context, draft):
    context.user_data.setdefault(SESSION_KEY, {})[_owner(update)] = draft


def clear_host_draft(update, context):
    drafts = context.user_data.get(SESSION_KEY, {})
    drafts.pop(_owner(update), None)
    if not drafts:
        context.user_data.pop(SESSION_KEY, None)


def _session(update, context):
    draft = host_draft(update, context)
    if draft is not None and draft.get('expires', 0) <= time.monotonic():
        clear_host_draft(update, context)
        return None
    return draft


def _shared(manager, *, include_categories=True):
    from app.runtime.config_projection import shared_view
    return shared_view(manager.store.central_config.read(), include_categories=include_categories)


def central_config_saved_feedback(outcome):
    details = getattr(outcome, "details", None) or {}
    if details.get("changed") is False:
        return "设置未变。"
    if details.get("restart_host"):
        return "已保存，重启 Telepiplex 后生效。"
    return "设置已生效。" if details.get("affected_plugins") else "设置已保存。"


def config_result_uncertain(exc):
    return isinstance(exc, TimeoutError) or getattr(exc, "code", "") in {"config_rollback_failed", "deadline_exceeded"}


def _save_key(update, action):
    return _owner(update), getattr(update.effective_message, "message_id", None), action


def _repeat_save_feedback(update, context, action):
    key = _save_key(update, action)
    draft = host_draft(update, context)
    if draft and draft.get("stage") == "saving" and draft.get("save_key") == key:
        return draft["save_progress"]
    last = context.user_data.get(_LAST_SAVE)
    if last and last["key"] == key and last["expires"] > time.monotonic():
        return last["text"]
    return None


async def begin_config_save(update, session, action, progress=_SAVING):
    # Consume the button before the first edit. A slow reload must not leave
    # the confirmation keyboard on screen or let a second click submit again.
    session.update(stage="saving", save_key=_save_key(update, action), save_progress=progress)
    await ProgressMessage.for_update(update).start(progress)


def remember_config_result(update, context, session, text):
    if host_draft(update, context) is session:
        # Telegram can deliver a queued double click after the draft is gone.
        # Keep only the last button and its public result, never the draft.
        context.user_data[_LAST_SAVE] = {
            "key": session["save_key"], "text": text,
            "expires": time.monotonic() + _SAVE_FEEDBACK_SECONDS,
        }


async def finish_config_save(update, context, session, text):
    remember_config_result(update, context, session, text)
    if host_draft(update, context) is session:
        clear_host_draft(update, context)
    await ProgressMessage.for_update(update).finish(text)
    return ConversationHandler.END


async def shared_config_callback(update, context, *, _action=None):
    query = update.callback_query
    action = _action or str(query.data or "").removeprefix(_PREFIX)
    allowed = init.check_user(update.effective_user.id)
    if _action is None:
        feedback = _repeat_save_feedback(update, context, action) if allowed else None
        await answer_button(query, feedback)
        if feedback or (allowed and _repeat_save_feedback(update, context, action)):
            # A concurrent click can consume the button during Telegram's acknowledgement.
            return None  # Leave the current conversation and message untouched.
    if not allowed:
        await _show(update, "当前账号无权修改配置。")
        return ConversationHandler.END
    manager = context.application.bot_data.get("telepiplex_plugin_manager")
    if manager is None or getattr(manager, "central_config_enabled", False) is not True:
        await _show(update, "暂时无法读取设置。请检查 config.yaml 后再打开 /config。")
        return ConversationHandler.END
    from app.handlers.settings_editor import open_basics, open_section, editor_action, navigation
    from app.runtime.config_settings import LABELS, RECOVERY
    if action.startswith('e:'):
        return await editor_action(update,context,manager,action)
    session = _session(update, context)
    if session and session.get('edits'):
        await _show(update, "旧配置按钮已失效，请使用当前面板。", fresh=True)
        return CONFIG_SHARED
    if action.startswith('go:') and action[3:] in {*LABELS,*RECOVERY,'migration','recovery'}:
        return await open_section(update, context, manager, action[3:])
    if action == "open":
        return await open_basics(update, context)
    if action.startswith("confirm:") and (
        not session or session.get("stage") != "confirm" or action != "confirm:" + str(session.get("confirm_id"))
    ):
        await _show(update, "旧配置按钮已失效，请使用当前面板。", fresh=True)
        return None
    if session is None:
        await _show(update, "配置会话已失效，请重新打开 /config。")
        return ConversationHandler.END
    if action == "cancel":
        if session.get("module"):
            await _show(update, "旧配置按钮已失效，请使用当前面板。", fresh=True)
            return CONFIG_SHARED
        clear_host_draft(update, context)
        await _show(update, "已退出公共配置。")
        return ConversationHandler.END
    if action.startswith("confirm:"):
        await begin_config_save(update, session, action)
        try:
            outcome = await manager.configure_shared(
                deepcopy(session["patch"]), expected=deepcopy(session["expected"]),
            )
        except Exception as exc:
            if config_result_uncertain(exc):
                return await finish_config_save(update, context, session, "保存结果待核对，请先在 /config 查看当前设置。")
            if getattr(exc, "code", "") == "config_conflict":
                return await finish_config_save(update, context, session, "公共配置已变化，未保存。请重新打开 /config。")
            session.update(stage="confirm", confirm_id=secrets.token_hex(6))
            controls = navigation(session) if session.get('module') else [("退出", "cancel")]
            text = "未能保存，草稿已保留。"
            remember_config_result(update, context, session, text)
            markup = _keyboard([[("重试保存", "confirm:" + session["confirm_id"])], controls])
            await ProgressMessage.for_update(update).finish(text, reply_markup=markup)
            return CONFIG_SHARED
        return await finish_config_save(update, context, session, central_config_saved_feedback(outcome))
    if session.get("stage") not in {"choose", "routes"}:
        controls = navigation(session) if session.get('module') else [("退出", "cancel")]
        await _show(update, "请完成当前输入，或退出后重新开始。", [controls])
        return CONFIG_SHARED
    try:
        if action == 'routes' or action.startswith('route:'):
            version = manager.store.central_config.read().get('config_version')
            if version in (2,3):
                return await open_section(update,context,manager,'directories' if version==3 else 'repair_categories')
        shared = _shared(manager, include_categories=action != 'tmdb')
    except Exception:
        await _show(update, "读取主配置失败，请先检查 config.yaml。")
        return ConversationHandler.END
    if action == "routes":
        session["stage"] = "routes"
        await _show(update, "选择要修改的分类。", [
            [(label, "route:" + kind)] for kind, label in _LABELS.items()
        ] + [[("退出", "cancel")]])
    elif action == "tmdb":
        tmdb = shared.get('tmdb')
        current = tmdb if isinstance(tmdb, dict) else {}
        expected = {'api_key': current.get('api_key', '')} if isinstance(tmdb, dict) else tmdb
        session.update(stage='tmdb', current=deepcopy(current), expected={'tmdb': expected})
        state = "已配置" if session["current"].get("api_key") else "未配置"
        controls = navigation(session) if session.get('module') else [("退出", "cancel")]
        await _show(update, f"TMDB：{state}\n输入 API Read Access Token\n- 保留 · clear 清空", [controls])
    elif action.startswith("route:") and action.split(":", 1)[1] in _LABELS:
        kind = action.split(":", 1)[1]
        routes = deepcopy(shared.get("category_folder") or [])
        route = next((item for item in routes if item.get("kind") == kind), None)
        if route is None:
            await _show(update, "该分类尚未配置，请检查主配置中的四分类目录。")
            return ConversationHandler.END
        session.update(
            stage="route_path", kind=kind, routes=routes,
            expected={"category_folder": deepcopy(routes)},
        )
        await _show(update, f"{_LABELS[kind]}\n当前目录：{route['path']}\n输入 115 路径，如 /电影。- 保留", [[("退出", "cancel")]])
    else:
        await _show(update, "配置操作已失效，请重新打开 /config。")
        return ConversationHandler.END
    return CONFIG_SHARED


async def shared_config_message(update, context):
    if not init.check_user(update.effective_user.id):
        return ConversationHandler.END
    session = _session(update, context)
    if session is None:
        await _show(update, "配置会话已失效，请重新打开 /config。")
        return ConversationHandler.END
    raw = str(update.effective_message.text or "")
    stage = session.get("stage")
    if stage == 'module':
        await _show(update, "请在当前配置面板选择分组。")
        return CONFIG_SHARED
    if stage in ('edit','rows','editor_confirm','saving') and session.get('target'):
        from app.handlers.settings_editor import editor_message
        return await editor_message(update,session)
    if stage != "route_path":
        raw = raw.strip()
    try:
        if stage == "tmdb":
            if not raw or any(char.isspace() for char in raw):
                raise ValueError
            if raw == "-":
                clear_host_draft(update, context)
                await _show(update, "TMDB 凭据未变。")
                return ConversationHandler.END
            token = "" if raw.lower() == "clear" else raw
            session["patch"] = {"tmdb": {"api_key": token}}
        elif stage in {"route_path", "route_library"}:
            route = next(item for item in session["routes"] if item["kind"] == session["kind"])
            if stage == "route_path":
                value = route["path"] if raw == "-" else raw
                route["path"] = normalize_115_directory(value, allow_relative=True, allow_root=False)
                session["stage"] = "route_library"
                await _show(update, f"当前 Plex 库 ID：{route.get('plex_library_id') or '未配置'}\n输入 Plex 库 ID\n- 保留 · clear 清空", [[("退出", "cancel")]])
                return CONFIG_SHARED
            if raw != "-":
                if raw.lower() != "clear" and (not raw.isascii() or not raw.isdigit() or int(raw) < 1):
                    raise ValueError
                route["plex_library_id"] = "" if raw.lower() == "clear" else raw
            if session["routes"] == session["expected"]["category_folder"]:
                clear_host_draft(update, context)
                await _show(update, "分类设置未变。")
                return ConversationHandler.END
            session["patch"] = {"category_folder": deepcopy(session["routes"])}
        else:
            raise ValueError
    except (ValueError, StopIteration, KeyError):
        from app.handlers.settings_editor import navigation
        controls = navigation(session) if session.get('module') else [("退出", "cancel")]
        await _show(update, "输入无效，请按当前提示重新输入。", [controls])
        return CONFIG_SHARED
    session["stage"] = "confirm"
    session["confirm_id"] = secrets.token_hex(6)
    from app.handlers.settings_editor import navigation
    controls = navigation(session) if session.get('module') else [("退出", "cancel")]
    await _show(update, "保存并重载相关模块？", [
        [("确认保存", "confirm:"+session["confirm_id"])], controls,
    ])
    return CONFIG_SHARED
