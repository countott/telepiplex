# -*- coding: utf-8 -*-

import asyncio
import copy
import inspect
import json
import os
import signal
import threading
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.helpers import escape_markdown
from telepiplex_plugin_sdk.diagnostics import (
    bind_diagnostic_context,
    current_diagnostic_context,
    new_incident_id,
    new_trace_id,
)

import init
from app.runtime.capability_router import CapabilityRouter
from app.runtime.central_config import CentralConfigStore
from app.runtime.config_defaults import LOG_LEVEL, PLUGIN_DEFAULTS
from app.runtime.telegram_actions import actions_for, message_key
from app.runtime.telegram_feedback import ProgressMessage
from app.runtime.telegram_text import MODULE_NAMES
from app.runtime.command_catalog import (
    build_bot_commands,
    build_start_help,
    sync_bot_commands,
)
from app.runtime.runtime_broker import RuntimeBroker
from app.runtime.event_dispatcher import EventDispatcher
from app.runtime.event_journal import EventJournal
from app.runtime.interaction_coordinator import InteractionCoordinator
from app.runtime.message_cleanup import MESSAGE_CLEANUP_WORKER_KEY, MessageCleanupWorker
from app.runtime.next_actions import NEXT_ACTIONS_KEY, NextActions
from app.runtime.plugin_catalog import PluginCatalog
from app.runtime.plugin_manager import PluginManager
from app.runtime.plugin_store import PluginStore
from app.runtime.plugin_supervisor import PluginSupervisor
from app.runtime.plugin_update_monitor import PluginUpdateMonitor
from app.runtime.telegram_diagnostics import build_diagnostic_ext_bot
from app.handlers.plugin_handler import (
    dynamic_callback_gateway,
    dynamic_command_gateway,
    dynamic_message_gateway,
    plugin_command,
    plugin_install_callback,
    plugin_update_callback,
)
from app.handlers.interaction_handler import (
    COORDINATOR_KEY,
    CONTROL_CALLBACK_PATTERN,
    OPERATION_RECOVERY_TASK_KEY,
    OperationMilestoneSink,
    OperationProjectionLifecycle,
    OperationReportSink,
    deliver_operation_milestone,
    drain_callback_feedback,
    operation_control_callback,
    operation_gate,
    operation_render_lock,
    show_pending_delivery,
    reconcile_deferred_operations,
    recover_active_operations,
    render_operation,
)
from app.handlers.config_handler import register_feature_config_handlers
from app.handlers.shared_config_handler import config_result_uncertain
from app.runtime.search_timeouts import SEARCH_WATCHDOG_KEY, watch_search_timeouts
from app.utils.logger import host_log_path
try:
    from app.utils.message_queue import add_task_to_queue, queue_worker
except ImportError:
    def add_task_to_queue(*_args, **_kwargs):
        return False

    async def queue_worker(_loop, _token):
        return None


TELEGRAM_API_TIMEOUT = 30
HOST_BOT_COMMANDS = build_bot_commands(None)
SENSITIVE_CONFIG_KEYWORDS = (
    "token",
    "api_key",
    "secret",
    "password",
    "app_id",
    "api_hash",
    "cookie",
    "authorization",
)
PLUGIN_UPDATE_TASK_KEY = "telepiplex_plugin_update_task"
DEFAULT_PLUGIN_CATALOG_URL = PLUGIN_DEFAULTS["catalog"]


def get_version(md_format=False):
    version = "v3.19.0-host"
    if md_format:
        return escape_markdown(version, version=2)
    return version


def log_runtime_features():
    revision = os.getenv("TELEPIPLEX_COMMIT") or os.getenv("GIT_COMMIT") or "unknown"
    init.logger.info(
        "Telepiplex runtime features: telepiplex_host=enabled, "
        "basic_telegram_runtime=enabled, message_queue=enabled, "
        f"plugin_host=enabled, revision={revision}"
    )
    init.logger.info(
        "Telepiplex runtime logs: "
        f"host_log={host_log_path(init.CONFIG)}, "
        "feature_log_template=/config/plugins/<plugin_id>/state/logs/runtime.log"
    )


def _is_sensitive_config_key(key: str) -> bool:
    normalized = str(key or "").lower()
    return any(keyword in normalized for keyword in SENSITIVE_CONFIG_KEYWORDS)


def sanitize_config_for_log(value):
    if isinstance(value, dict):
        return {
            key: "***redacted***" if _is_sensitive_config_key(key) else sanitize_config_for_log(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_config_for_log(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_config_for_log(item) for item in value)
    return value


def log_config_snapshot(prefix: str):
    if init.logger is None:
        return
    init.logger.info(prefix)
    init.logger.info(json.dumps(sanitize_config_for_log(init.bot_config), ensure_ascii=False))


def resolve_plugin_catalog_source(plugin_config: dict, root: Path) -> str:
    configured = str((plugin_config or {}).get("catalog") or "").strip()
    legacy = Path(root) / "catalog.yaml"
    if not configured:
        return DEFAULT_PLUGIN_CATALOG_URL
    source = Path(configured).expanduser()
    if source.resolve(strict=False) == legacy.expanduser().resolve(strict=False):
        return configured if source.is_file() else DEFAULT_PLUGIN_CATALOG_URL
    return configured


def build_plugin_manager(config=None, host_database=None, *, config_path=None):
    config = config or {}
    plugin_config = config.get("plugins") or {}

    def configured(key):
        value = plugin_config.get(key)
        if key in ("restart_limit", "stabilize_seconds") and type(value) in (int, float) and value == 0:
            return value
        return value or PLUGIN_DEFAULTS[key]

    root = Path(str(configured("root")))
    central_config = CentralConfigStore(
        Path(config_path) if config_path is not None else Path(init.CONFIG_FILE),
        initial=config,
    )
    if host_database is None:
        host_database = root.parent / "host.db"
    router = CapabilityRouter()
    journal = EventJournal(Path(host_database))
    coordinator = InteractionCoordinator(Path(host_database))
    operation_sink = OperationReportSink(coordinator, router=router)
    milestone_sink = OperationMilestoneSink(
        coordinator,
        lambda record, mode, photo_url, text: add_task_to_queue(
            record.chat_id,
            photo_url if mode == "identity" else None,
            message=text,
        ),
    )
    projection_lifecycle = OperationProjectionLifecycle(
        operation_sink,
        milestone_sink,
    )
    runtime_root = Path(str(configured("runtime_root")))
    dispatcher = EventDispatcher(
        router,
        journal,
        retry_interval=float(configured("event_retry_interval")),
        delivery_deadline=float(configured("event_delivery_timeout")),
        max_attempts=int(configured("event_max_attempts")),
        operation_coordinator=coordinator,
    )
    broker = RuntimeBroker(
        router,
        journal,
        runtime_root / "host.sock",
        dispatcher=dispatcher,
        notification_sink=lambda user_id, text: add_task_to_queue(
            user_id, None, message=text
        ),
        milestone_sink=milestone_sink,
        operation_sink=operation_sink,
        projection_lifecycle=projection_lifecycle,
        operation_coordinator=coordinator,
        logger=init.logger,
    )
    supervisor = PluginSupervisor(
        startup_timeout=float(configured("startup_timeout")),
        restart_limit=int(configured("restart_limit")),
        runtime_root=runtime_root,
        broker=broker,
        log_level=str((config or {}).get("log_level") or LOG_LEVEL),
        log_session=getattr(init.logger, "session", None),
    )
    catalog_source = resolve_plugin_catalog_source(plugin_config, root)
    catalog = PluginCatalog(catalog_source, root / ".cache")
    manager = PluginManager(
        store=PluginStore(root, central_config=central_config),
        supervisor=supervisor,
        router=router,
        journal=journal,
        interaction_coordinator=coordinator,
        artifact_resolver=catalog,
        broker=broker,
        install_timeout=float(configured("install_timeout")),
        drain_timeout=float(configured("drain_timeout")),
        stabilize_seconds=float(configured("stabilize_seconds")),
    )
    manager.bootstrap_semantics()
    return manager


def build_host_startup_notice_text():
    return "✅ Telepiplex 已启动\n/start 命令 · /plugin 模块"


def queue_host_startup_notice():
    allowed_user = (init.bot_config or {}).get("allowed_user")
    if allowed_user is None or str(allowed_user).strip() == "":
        if init.logger:
            init.logger.warn("未配置 allowed_user，跳过启动完成通知。")
        return False

    return add_task_to_queue(
        allowed_user,
        None,
        message=build_host_startup_notice_text(),
    )


def get_help_info(router=None):
    return build_start_help(router, get_version())


async def send_bot_message_safely(bot, *, chat_id, text, **kwargs):
    timeout_kwargs = {
        "connect_timeout": TELEGRAM_API_TIMEOUT,
        "read_timeout": TELEGRAM_API_TIMEOUT,
        "write_timeout": TELEGRAM_API_TIMEOUT,
        "pool_timeout": TELEGRAM_API_TIMEOUT,
    }
    timeout_kwargs.update(kwargs)
    try:
        await bot.send_message(chat_id=chat_id, text=text, **timeout_kwargs)
        return True
    except NetworkError as e:
        if init.logger:
            init.logger.warn(f"Telegram 消息发送超时/网络异常，消息可能已成功送达: {e}")
        return False


async def send_plugin_update_notification(application, update):
    allowed_user = (init.bot_config or {}).get("allowed_user")
    if allowed_user is None or str(allowed_user).strip() == "":
        if init.logger:
            init.logger.warn("未配置 allowed_user，跳过 Feature 更新通知。")
        return False

    confirm_data = f"host-plugin-update:confirm:{update.reference}"
    decline_data = f"host-plugin-update:decline:{update.reference}"
    if max(len(confirm_data.encode("utf-8")), len(decline_data.encode("utf-8"))) > 64:
        if init.logger:
            init.logger.warn("Feature 更新引用过长，无法生成 Telegram 确认按钮。")
        return False
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("确认更新", callback_data=confirm_data),
        InlineKeyboardButton("暂不更新", callback_data=decline_data),
    ]])
    commit = str(getattr(update, "source_commit", "") or "")
    commit_line = f"\n来源提交：{commit[:12]}" if commit else ""
    return await send_bot_message_safely(
        application.bot,
        chat_id=allowed_user,
        text=(
            f"🆕 {update.plugin_id} 有可用更新\n"
            f"{update.current_version} → {update.target_version}"
            f"{commit_line}\n\n"
            "也可稍后在 /plugin 更新。"
        ),
        reply_markup=keyboard,
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    router = context.application.bot_data.get("telepiplex_plugin_router")
    await send_bot_message_safely(
        context.bot,
        chat_id=update.effective_chat.id,
        text=get_help_info(router),
        parse_mode="html",
        disable_web_page_preview=True,
    )


def _config_value(config: dict, path: tuple[str, ...], default=None):
    value = config or {}
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key, default)
    return default if value is None else value


HOT_RUNTIME_FIELDS = (
    ("allowed_user", ("allowed_user",), None),
    ("log_level", ("log_level",), LOG_LEVEL),
    *((f"plugins.{key}", ("plugins", key), PLUGIN_DEFAULTS[key]) for key in (
        "install_timeout", "startup_timeout", "drain_timeout", "stabilize_seconds",
        "restart_limit", "event_retry_interval", "event_delivery_timeout", "event_max_attempts",
    )),
)


def hot_runtime_changed_fields(previous: dict, current: dict) -> list[str]:
    return [
        name
        for name, path, default in HOT_RUNTIME_FIELDS
        if _config_value(previous, path, default)
        != _config_value(current, path, default)
    ]


def apply_hot_runtime_config(manager, previous: dict, current: dict) -> list[str]:
    """Apply settings safe to mutate in-process and name those needing restart."""
    plugin_config = (current or {}).get("plugins") or {}
    if not isinstance(plugin_config, dict):
        raise ValueError("plugins must be a mapping")

    def value(key):
        default = PLUGIN_DEFAULTS[key]
        configured = plugin_config.get(key, default)
        return default if configured is None else configured

    install_timeout = float(value("install_timeout"))
    drain_timeout = float(value("drain_timeout"))
    stabilize_seconds = max(0, float(value("stabilize_seconds")))
    startup_timeout = float(value("startup_timeout"))
    restart_limit = max(0, int(value("restart_limit")))
    event_retry_interval = max(0.01, float(value("event_retry_interval")))
    event_delivery_timeout = max(
        0.1, float(value("event_delivery_timeout"))
    )
    event_max_attempts = max(1, int(value("event_max_attempts")))

    manager.install_timeout = install_timeout
    manager.drain_timeout = drain_timeout
    manager.stabilize_seconds = stabilize_seconds
    manager.supervisor.startup_timeout = startup_timeout
    manager.supervisor.restart_limit = restart_limit
    dispatcher = getattr(getattr(manager, "broker", None), "dispatcher", None)
    if dispatcher is not None:
        dispatcher.retry_interval = event_retry_interval
        dispatcher.delivery_deadline = event_delivery_timeout
        dispatcher.max_attempts = event_max_attempts

    import logging

    level_name = str((current or {}).get("log_level") or LOG_LEVEL).upper()
    level = getattr(logging, level_name, logging.INFO)
    if init.logger is not None:
        init.logger.logger.setLevel(level)
        for handler in init.logger.logger.handlers:
            handler.setLevel(level)
    manager.supervisor.log_level = level_name.lower()

    restart_paths = (
        ("bot_token", ("bot_token",)),
        ("plugins.root", ("plugins", "root")),
        ("plugins.runtime_root", ("plugins", "runtime_root")),
        ("plugins.catalog", ("plugins", "catalog")),
        (
            "plugins.catalog_refresh_interval",
            ("plugins", "catalog_refresh_interval"),
        ),
    )
    return [
        name
        for name, path in restart_paths
        if _config_value(previous, path) != _config_value(current, path)
    ]


def _enabled_feature_ids(manager) -> list[str]:
    plugin_ids = {
        item.plugin_id
        for item in manager.store.list_installed()
        if item.active
    }
    enabled = []
    for plugin_id in plugin_ids:
        release = manager.store.active(plugin_id)
        if release is not None and release.enabled:
            enabled.append(plugin_id)
    return sorted(enabled)


async def reload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not init.check_user(update.effective_user.id):
        await send_bot_message_safely(
            context.bot,
            chat_id=update.effective_chat.id,
            text="⚠️ 当前账号无权使用此机器人。",
            parse_mode="html",
        )
        return

    async def send_status(text):
        return await context.bot.send_message(chat_id=update.effective_chat.id, text=text)

    progress = ProgressMessage(send_status)
    actions = actions_for(context.application)
    key = message_key(update, "reload")
    pending = "正在重新加载配置，请稍候…"
    prior = actions.claim(key, pending)
    if prior:
        await progress.finish(prior.text)
        return
    try:
        await progress.start(pending)
        text = await _reload_runtime_config(context.application.bot_data.get("telepiplex_plugin_manager"))
    except asyncio.CancelledError:
        actions.finish(key, "重载被中断，请先在 /config 核对。")
        raise
    except Exception as exc:
        if init.logger:
            init.logger.error(f"重载结果未确认 error_type={type(exc).__name__}")
        text = "重载结果待核对，请在 /config 和 /plugin 查看当前设置和模块状态。"
    actions.finish(key, text)
    await progress.finish(text)


async def _reload_runtime_config(manager):
    previous = copy.deepcopy(init.bot_config or {})
    try:
        init.load_yaml_config(raise_on_error=True)
    except Exception as exc:
        if init.logger:
            init.logger.error(f"Host 配置读取失败: {type(exc).__name__}")
        return "无法读取 config.yaml，仍使用原设置。"

    if manager is None:
        init.bot_config = previous
        return "暂时无法加载模块，请重启 Telepiplex。"

    try:
        restart_fields = apply_hot_runtime_config(
            manager, previous, init.bot_config
        )
    except (TypeError, ValueError) as exc:
        init.bot_config = previous
        if init.logger:
            init.logger.error(f"Host 配置值无效: {type(exc).__name__}")
        return "config.yaml 中有无效设置，仍使用原配置。"

    failed_modules = []
    reload_error = ""
    central_reload = getattr(manager, "central_config_enabled", False) is True
    if central_reload:
        try:
            await manager.reload_all_configs()
        except Exception as exc:
            if init.logger:
                init.logger.error(f"模块配置重载失败: {getattr(exc, 'code', type(exc).__name__)}")
            apply_hot_runtime_config(manager, init.bot_config, previous)
            init.bot_config = previous
            restart_fields = []
            reload_error = "配置未加载，仍使用原设置。请在 /config 核对。"
            if config_result_uncertain(exc):
                reload_error = "模块配置重载结果待核对，请在 /config 和 /plugin 查看当前设置和模块状态。"
    else:
        for plugin_id in _enabled_feature_ids(manager):
            try:
                await manager.reload_config(plugin_id)
            except Exception as exc:
                failed_modules.append(MODULE_NAMES.get(plugin_id, plugin_id))
                if init.logger:
                    code = str(getattr(exc, "code", type(exc).__name__))
                    init.logger.error(f"模块配置重载失败 [{plugin_id}]: {code}")

    log_config_snapshot("配置重载后:")
    if reload_error:
        lines = [reload_error]
    elif failed_modules:
        lines = [f"{'、'.join(failed_modules)} 未能加载新设置，请在 /config 核对。"]
    else:
        lines = ["配置已重新加载。"]
    if restart_fields:
        labels = {
            "bot_token": "机器人令牌", "plugins.root": "模块安装目录",
            "plugins.runtime_root": "运行时目录", "plugins.catalog": "模块来源",
            "plugins.catalog_refresh_interval": "模块列表刷新间隔",
        }
        fields = "、".join(labels.get(key, key) for key in restart_fields)
        lines.append(f"重启 Telepiplex 后生效：{fields}")
    return "\n".join(lines)


def start_async_loop():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    init.logger.info("事件循环已启动")
    try:
        token = init.bot_config["bot_token"]
        loop.create_task(queue_worker(loop, token))
        loop.run_forever()
    except Exception as e:
        init.logger.error(f"事件循环异常: {e}")
    finally:
        loop.close()
        init.logger.info("事件循环已关闭")


def update_logger_level():
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext.Updater").setLevel(logging.WARNING)
    logging.getLogger("telegram.Bot").setLevel(logging.WARNING)


def get_bot_menu(router=None):
    return build_bot_commands(router)


async def set_bot_menu(application):
    router = application.bot_data.get("telepiplex_plugin_router")
    if await sync_bot_commands(application, router):
        if init.logger:
            init.logger.info("Bot菜单命令已设置!")
        return True
    if init.logger:
        init.logger.error("设置Bot菜单失败，后续 Feature 生命周期或 Host 重启时将重试。")
    return False


async def post_init(application):
    await set_bot_menu(application)


def build_application(token):
    return (
        Application.builder()
        .bot(build_diagnostic_ext_bot(token, timeout=TELEGRAM_API_TIMEOUT))
        .post_init(post_init)
        .build()
    )


async def telepiplex_error_handler(update, context):
    error = getattr(context, "error", None)
    if not isinstance(error, BaseException):
        error = RuntimeError(type(error).__name__ if error is not None else "UnknownError")
    update_id = getattr(update, "update_id", None)
    active = current_diagnostic_context()
    trace_id = active.get("trace_id") or (
        f"TG-{update_id}" if update_id is not None else new_trace_id()
    )
    incident_id = new_incident_id()
    frontend = "操作未完成，请先查看最新任务消息。"
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    message = getattr(update, "effective_message", None)
    with bind_diagnostic_context(
        trace_id=trace_id,
        incident_id=incident_id,
        request_id=f"telegram-update:{update_id}" if update_id is not None else None,
    ):
        if init.logger is not None:
            init.logger.error(
                "Telegram 更新处理失败",
                exc_info=(type(error), error, error.__traceback__),
                event_name="telegram.update.failed",
                diagnostic_fields={
                    "stage": "telegram_update",
                    "status": "failed",
                    "input": {
                        "update_id": update_id,
                        "chat_id": getattr(chat, "id", None),
                        "user_id": getattr(user, "id", None),
                        "message_id": getattr(message, "message_id", None),
                    },
                    "user_surface": {
                        "direction": "planned",
                        "action": "send_message",
                        "text": frontend,
                    },
                },
            )
        reply_text = getattr(message, "reply_text", None)
        if callable(reply_text):
            try:
                await reply_text(text=frontend)
            except Exception as send_error:
                if init.logger is not None:
                    init.logger.error(
                        "Telegram 错误提示发送失败",
                        exc_info=(type(send_error), send_error, send_error.__traceback__),
                        event_name="telegram.error_notice.failed",
                        diagnostic_fields={
                            "stage": "telegram_send",
                            "status": "failed",
                            "user_surface": {
                                "direction": "planned",
                                "action": "send_message",
                                "text": frontend,
                            },
                        },
                    )


async def initialize_application_with_retry(application, max_retries=5, retry_delay=5):
    for attempt in range(max_retries + 1):
        try:
            await application.initialize()
            return
        except NetworkError as e:
            if attempt >= max_retries:
                raise
            if init.logger:
                init.logger.warn(
                    f"Telegram Bot 初始化超时/网络异常，{retry_delay} 秒后重试 "
                    f"({attempt + 1}/{max_retries}): {e}"
                )
            await asyncio.sleep(retry_delay)


async def run_application_polling(application, after_start=None, stop_event=None, initialize_retry_delay=5):
    if stop_event is None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                break

    try:
        await initialize_application_with_retry(application, retry_delay=initialize_retry_delay)
        if application.post_init:
            await application.post_init(application)
        await application.start()
        if application.updater:
            await application.updater.start_polling(bootstrap_retries=5)
        if after_start:
            result = after_start()
            if inspect.isawaitable(result):
                await result
        await stop_event.wait()
    finally:
        if application.updater and getattr(application.updater, "running", False):
            await application.updater.stop()
        if getattr(application, "running", False):
            await application.stop()
        bot_data = getattr(application, "bot_data", None)
        background_tasks = (
            [
                bot_data.pop(PLUGIN_UPDATE_TASK_KEY, None),
                bot_data.pop(OPERATION_RECOVERY_TASK_KEY, None),
                bot_data.pop(SEARCH_WATCHDOG_KEY, None),
            ]
            if isinstance(bot_data, dict)
            else []
        )
        for task in background_tasks:
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        manager = bot_data.get("telepiplex_plugin_manager") if isinstance(bot_data, dict) else None
        await drain_callback_feedback(
            application,
            timeout=(
                float(getattr(manager, "drain_timeout", 120))
                if manager is not None
                else 120
            ),
        )
        cleanup_worker = bot_data.pop(MESSAGE_CLEANUP_WORKER_KEY, None) if isinstance(bot_data, dict) else None
        next_actions = bot_data.pop(NEXT_ACTIONS_KEY, None) if isinstance(bot_data, dict) else None
        if next_actions is not None:
            await next_actions.close()
        if cleanup_worker is not None:
            await cleanup_worker.close()
        if manager is not None:
            await manager.close()
        await application.shutdown()


def configure_application(application, manager):
    application.bot_data["telepiplex_plugin_manager"] = manager
    application.bot_data["telepiplex_plugin_router"] = manager.router
    coordinator = getattr(manager, "interaction_coordinator", None)
    if coordinator is not None:
        application.bot_data[COORDINATOR_KEY] = coordinator
        broker = getattr(manager, "broker", None)
        sink = getattr(broker, "operation_sink", None)
        if isinstance(sink, OperationReportSink):
            sink.pending_delivery = lambda op, user, text: show_pending_delivery(application, op, user, text)
        operation_delivery = lambda record: render_operation(
            application,
            manager.router,
            record,
        )
        milestone_delivery = (
            lambda record, mode, photo_url, text: deliver_operation_milestone(
                application,
                record,
                mode,
                photo_url,
                text,
            )
        )
        lock_factory = lambda operation_id: operation_render_lock(
            application,
            operation_id,
        )
        projection_lifecycle = getattr(
            broker,
            "projection_lifecycle",
            None,
        )
        if hasattr(projection_lifecycle, "attach"):
            projection_lifecycle.attach(
                operation_delivery,
                milestone_delivery,
                lock_factory,
            )
        else:
            operation_sink = getattr(broker, "operation_sink", None)
            if hasattr(operation_sink, "attach"):
                operation_sink.attach(operation_delivery, lock_factory)
            milestone_sink = getattr(broker, "milestone_sink", None)
            if hasattr(milestone_sink, "attach"):
                milestone_sink.attach(milestone_delivery, lock_factory)
        async def reconcile_after_feature_restart(_process):
            recovery = await recover_active_operations(
                application,
                manager.router,
                coordinator,
            )
            _schedule_operation_recovery(
                application,
                manager.router,
                coordinator,
                recovery,
            )

        manager.supervisor.restart_listener = reconcile_after_feature_restart
    application.add_handler(TypeHandler(Update, operation_gate), group=-100)
    application.add_handler(CallbackQueryHandler(
        operation_control_callback,
        pattern=CONTROL_CALLBACK_PATTERN,
    ))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("reload", reload))
    application.add_handler(CommandHandler("plugin", plugin_command))
    application.add_handler(CallbackQueryHandler(
        plugin_install_callback,
        pattern=r"^host-plugin-install:",
    ))
    application.add_handler(CallbackQueryHandler(
        plugin_update_callback,
        pattern=r"^host-plugin-update:",
    ))
    register_feature_config_handlers(application)
    application.add_handler(CallbackQueryHandler(dynamic_callback_gateway))
    application.add_handler(MessageHandler(filters.COMMAND, dynamic_command_gateway))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, dynamic_message_gateway))
    application.add_error_handler(telepiplex_error_handler)


async def start_host_runtime(application, manager):
    broker = getattr(manager, "broker", None)
    projection_lifecycle = getattr(broker, "projection_lifecycle", None)
    if hasattr(projection_lifecycle, "start"):
        await projection_lifecycle.start()
    else:
        milestone_sink = getattr(broker, "milestone_sink", None)
        if hasattr(milestone_sink, "start"):
            await milestone_sink.start()
    await manager.start()
    coordinator = getattr(manager, "interaction_coordinator", None)
    if coordinator is not None:
        application.bot_data[COORDINATOR_KEY] = coordinator
        cleanup_worker = application.bot_data.get(MESSAGE_CLEANUP_WORKER_KEY)
        if cleanup_worker is None:
            cleanup_worker = MessageCleanupWorker(application, coordinator)
            application.bot_data[MESSAGE_CLEANUP_WORKER_KEY] = cleanup_worker
        cleanup_worker.start()
        if hasattr(coordinator, "database_path"):
            next_actions = application.bot_data.get(NEXT_ACTIONS_KEY)
            if next_actions is None:
                next_actions = NextActions(application, coordinator, manager.router)
                application.bot_data[NEXT_ACTIONS_KEY] = next_actions
            next_actions.start()
        recovery = await recover_active_operations(
            application, manager.router, coordinator
        )
        _schedule_operation_recovery(
            application,
            manager.router,
            coordinator,
            recovery,
        )
        watchdog = application.bot_data.get(SEARCH_WATCHDOG_KEY)
        if watchdog is None or watchdog.done():
            application.bot_data[SEARCH_WATCHDOG_KEY] = asyncio.create_task(
                watch_search_timeouts(application), name="telepiplex-search-timeouts",
            )
    await set_bot_menu(application)
    queue_host_startup_notice()
    plugin_config = (init.bot_config or {}).get("plugins") or {}
    monitor = PluginUpdateMonitor(
        manager,
        lambda update: send_plugin_update_notification(application, update),
        interval=float(plugin_config.get("catalog_refresh_interval") or PLUGIN_DEFAULTS["catalog_refresh_interval"]),
        logger=init.logger,
    )
    application.bot_data[PLUGIN_UPDATE_TASK_KEY] = asyncio.create_task(
        monitor.run(),
        name="telepiplex-plugin-update-monitor",
    )


def _schedule_operation_recovery(
    application,
    router,
    coordinator,
    recovery,
):
    if not recovery.get("deferred"):
        return None
    current = application.bot_data.get(OPERATION_RECOVERY_TASK_KEY)
    if current is not None and not current.done():
        return current
    task = asyncio.create_task(
        reconcile_deferred_operations(application, router, coordinator),
        name="telepiplex-operation-recovery",
    )
    application.bot_data[OPERATION_RECOVERY_TASK_KEY] = task
    return task


if __name__ == "__main__":
    init.init()

    message_thread = threading.Thread(target=start_async_loop, daemon=True)
    message_thread.start()

    import app.utils.message_queue as message_queue

    max_wait = 30
    wait_count = 0
    while True:
        if message_queue.global_loop is not None:
            init.logger.info("消息队列线程已准备就绪！")
            break
        time.sleep(1)
        wait_count += 1
        if wait_count >= max_wait:
            init.logger.error("消息队列线程未准备就绪，程序将退出。")
            raise SystemExit(1)

    log_config_snapshot("Starting bot with configuration:")
    log_runtime_features()
    update_logger_level()

    application = build_application(init.bot_config["bot_token"])
    plugin_manager = build_plugin_manager(init.bot_config)
    configure_application(application, plugin_manager)

    try:
        asyncio.run(run_application_polling(
            application,
            after_start=lambda: start_host_runtime(application, plugin_manager),
        ))
    except KeyboardInterrupt:
        init.logger.info("程序已被用户终止（Ctrl+C）。")
    except SystemExit:
        init.logger.info("程序正在退出。")
    except Exception as e:
        import traceback

        error_details = traceback.format_exc()
        init.logger.error(f"程序遇到错误：{str(e)}\n{error_details}")
    finally:
        init.logger.info("机器人已停止运行。")
