"""Telegram text and caption boundary helpers."""

from __future__ import annotations

import html
import re


_HTML_TAG = re.compile(r"<[^>]+>")

CALLBACK_ACK = "正在处理…"
VERIFY_WORK = "正在核对作品信息…"
PROCESS_RELEASE = "正在处理所选片源…"

MODULE_NAMES = {
    "download": "115 下载",
    "search": "媒体搜索",
    "rename": "媒体整理",
    "caption": "外挂字幕",
    "sync": "Plex 媒体库",
}

TASK_STATUS = {
    "awaiting_input": "等待你输入或选择。",
    "running": "正在处理任务…",
    "handed_off": "已提交到下一步。",
    "cancelling": "正在取消任务…",
    "rolling_back": "正在撤销更改…",
    "completed": "任务已完成。",
    "cancelled": "任务已取消。",
    "rolled_back": "已撤销更改。",
    "partially_rolled_back": "部分更改未能撤销。",
    "failed": "任务未完成。",
    "interrupted": "任务已中断。",
}


def configure_module_label(plugin_id: str) -> str:
    name = MODULE_NAMES.get(plugin_id)
    return f"{name}设置" if name else f"配置 {plugin_id}"


def visible_html_text(value: str) -> str:
    return html.unescape(_HTML_TAG.sub("", str(value or "")))


def bounded_photo_caption(
    value: str,
    parse_mode: str | None,
    *,
    limit: int = 1024,
) -> tuple[str, str | None]:
    """Keep Telegram photo captions within the post-entity text limit."""

    value = str(value or "")
    visible = (
        visible_html_text(value)
        if parse_mode == "HTML"
        else value
    )
    if len(visible) <= limit:
        return value, parse_mode
    suffix = "\n…内容已截断"
    bounded = visible[: max(0, limit - len(suffix))].rstrip() + suffix
    return bounded, None

