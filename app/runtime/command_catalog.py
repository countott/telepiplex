from __future__ import annotations

from html import escape

from telegram import BotCommand

from app.runtime.telegram_text import MODULE_NAMES


HOST_COMMANDS = (
    ("start", "命令列表"),
    ("reload", "重载配置"),
    ("plugin", "安装和管理模块"),
    ("config", "连接、授权与目录"),
)
HOST_RESERVED_COMMANDS = frozenset(command for command, _ in HOST_COMMANDS)
LEGACY_HIDDEN_COMMANDS = frozenset({"auth", "q"})
_HELP_ORDER = {"search": 0, "download": 1, "rename": 2, "caption": 3, "sync": 4}


def active_feature_routes(router):
    if router is None:
        return []
    snapshot = getattr(router, "snapshot", None)
    plugin_ids = tuple(getattr(snapshot, "plugin_ids", ()) or ())
    routes = []
    for plugin_id in sorted(plugin_ids):
        route = router.plugin_route(plugin_id)
        if route is not None:
            routes.append(route)
    return routes


def command_is_advertised(declaration) -> bool:
    if declaration.name in HOST_RESERVED_COMMANDS:
        return False
    if declaration.menu_visible is not None:
        return declaration.menu_visible
    return (
        declaration.name not in LEGACY_HIDDEN_COMMANDS
        and not declaration.name.endswith("_config")
    )


def advertised_feature_commands(route):
    return tuple(
        declaration
        for declaration in route.manifest.commands
        if command_is_advertised(declaration)
    )


def build_bot_commands(router) -> list[BotCommand]:
    commands = [BotCommand(command, description) for command, description in HOST_COMMANDS]
    seen = set(HOST_RESERVED_COMMANDS)
    for route in active_feature_routes(router):
        for declaration in advertised_feature_commands(route):
            if declaration.name in seen:
                continue
            commands.append(BotCommand(
                declaration.name,
                _telegram_description(declaration.description),
            ))
            seen.add(declaration.name)
    return commands


def build_start_help(router, host_version: str) -> str:
    lines = [f"<b>Telepiplex {escape(str(host_version))}</b>"]
    sections = []
    routes = active_feature_routes(router)
    # Pair aliases only when both commands are advertised by their built-in module.
    for route in sorted(routes, key=lambda item: _HELP_ORDER.get(item.plugin_id, len(_HELP_ORDER))):
        declarations = advertised_feature_commands(route)
        if not declarations:
            continue
        names = {d.name for d in declarations}
        if route.plugin_id == "search" and "s" in names:
            lines.append("试试 <code>/s 星际穿越 2014</code>，或直接发送作品链接。")
        if route.plugin_id not in MODULE_NAMES:
            sections.append(f"<b>{escape(route.manifest.name)}</b>")
        aliases = {"search": {"search": "s"}, "download": {"magnet": "m"}}.get(route.plugin_id, {})
        pairs = {key: alias for key, alias in aliases.items() if {key, alias} <= names}
        for command in declarations:
            if command.name in pairs.values():
                continue
            label = f"<code>/{escape(command.name)}</code>"
            if alias := pairs.get(command.name):
                label = f"<code>/{alias}</code> {label}"
            sections.append(f"{label}  {escape(command.description)}")
    if sections:
        lines.extend(["", *sections])
    else:
        lines.append("用 /plugin 先安装 download，再安装 search。")
    lines.append("")
    lines.extend(
        f"<code>/{escape(command)}</code>  {escape(description)}"
        for command, description in HOST_COMMANDS
    )
    return "\n".join(lines)


async def sync_bot_commands(application, router) -> bool:
    try:
        await application.bot.set_my_commands(build_bot_commands(router))
        return True
    except Exception:
        return False


def _telegram_description(value: str) -> str:
    text = str(value).strip()
    if len(text) <= 256:
        return text
    return text[:255].rstrip() + "…"
