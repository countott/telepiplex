"""Prowlarr field sorting and paged raw release presentation."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import math
import re

from .release_identity import stable_release_id
from .release_report import size_label


PAGE_SIZE = 5
SORT_LABELS = {
    "age": "时间", "title": "标题", "size": "大小",
    "peers": "做种与下载", "indexer": "站点", "grabs": "抓取数",
    "files": "文件数", "category": "分类", "protocol": "协议",
}


def raw_release_id(item: dict) -> str:
    # Preserve separate indexer rows even when they expose the same info hash.
    identity = "|".join((
        stable_release_id(item), str(item.get("indexer_id") or ""),
        str(item.get("indexer") or ""), str(item.get("guid") or ""),
    ))
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def selectable(item: dict) -> bool:
    return (
        str(item.get("protocol") or "").lower() in {"", "torrent"}
        and bool(item.get("magnet_url") or item.get("download_url"))
    )


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _date(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc)
    except (ValueError, TypeError):
        return None


def _sort_value(item, key, now):
    if key == "age":
        value = _number(item.get("age_minutes"))
        if value is not None:
            return value
        published = _date(item.get("publish_date"))
        return (now - published).total_seconds() / 60 if published else None
    if key == "peers":
        # Match Prowlarr's Peers predicate, not total peers or a quality score.
        return (_number(item.get("seeders")) or 0) * 1000000 + (
            _number(item.get("leechers")) or 0
        )
    if key == "size":
        return _number(item.get(key)) or None
    if key in {"files", "grabs"}:
        return _number(item.get(key))
    if key == "category":
        categories = item.get("categories") or []
        if not isinstance(categories, list):
            return None
        names = [str(cat.get("name") or "") for cat in categories if isinstance(cat, dict)]
        return next((name.casefold() for name in names if name), None)
    value = item.get("sort_title") or item.get("title") if key == "title" else item.get(key)
    return str(value).casefold() if value else None


def sorted_releases(items, key="age", descending=False, *, now=None):
    now = now or datetime.now(timezone.utc)
    # Prowlarr defaults to title as its secondary sort. Unknown values go last
    # in either direction; sorting never mutates the cached result rows.
    values = [(item, _sort_value(item, key, now)) for item in items]
    known = [(item, value) for item, value in values if value is not None]
    known.sort(key=lambda pair: str(pair[0].get("sort_title") or pair[0].get("title") or "").casefold())
    known.sort(key=lambda pair: pair[1], reverse=descending)
    return [item for item, _ in known] + [item for item, value in values if value is None]


def _ordered_results(stored):
    # ageMinutes is fixed at query time. Compare publishDate to that same
    # instant even after a preview or a switch to another sort and back.
    if "raw_as_of" not in stored:
        stored["raw_as_of"] = datetime.now(timezone.utc)
    items = stored["results"]
    order = stored["raw_sort"], stored["raw_descending"]
    cached = stored.get("_raw_order")
    if cached is None or cached[0] is not items or cached[1] != order:
        rows = sorted_releases(items, *order, now=stored["raw_as_of"])
        stored["_raw_order"] = items, order, rows
        return rows
    return cached[2]


def clipped_text(value, limit=220):
    text = str(value or "")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def result_view(plan_id, stored, *, prefix=""):
    results = _ordered_results(stored)
    exit_row = [{"text": "退出", "callback_data": f"search:cancel:{plan_id}"}]
    if not results:
        text = (prefix + "\n" if prefix else "") + "没有其他片源。退出后用 /pr 重搜。"
        return {"kind": "edit_message", "text": text, "data": {"keyboard": [exit_row]}}
    pages = max(1, math.ceil(len(results) / PAGE_SIZE))
    page = min(stored.get("raw_page", 0), pages - 1)
    stored["raw_page"] = page
    label = SORT_LABELS[stored["raw_sort"]]
    arrow = "↓" if stored["raw_descending"] else "↑"
    lines = [prefix] if prefix else []
    lines.append(clipped_text(stored["plan"]["raw_query"]))
    page_label = f" · {page + 1}/{pages} 页" if pages > 1 else ""
    lines.append(f"{label} {arrow} · {len(results)} 条{page_label}")
    choices = []
    for number, item in enumerate(results[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], 1):
        seeders = _number(item.get("seeders"))
        published = _date(item.get("publish_date"))
        facts = [size_label(item.get("size"))]
        if seeders is not None:
            facts.append(f"做种 {int(seeders)}")
        if published:
            facts.append(published.strftime("%Y-%m-%d"))
        if item.get("indexer"):
            facts.append(clipped_text(item["indexer"], 60))
        lines.append(f"{number}. {clipped_text(item.get('title') or '未命名片源')}")
        lines.append(" · ".join(facts))
        if selectable(item):
            choices.append({"text": str(number), "callback_data": f"search:release:{plan_id}:{raw_release_id(item)}"})
        else:
            lines[-1] += " · 无可用链接" if not item.get("download_url") and not item.get("magnet_url") else " · 协议不支持"
    keyboard = [choices] if choices else []
    navigation = []
    for target, label in ((page - 1, "上一页"), (page + 1, "下一页")):
        if 0 <= target < pages:
            navigation.append({"text": label, "callback_data": f"search:raw_page:{plan_id}:{target}"})
    if navigation:
        keyboard.append(navigation)
    sorts = [{
        "text": label + (f" {arrow}" if key == stored["raw_sort"] else ""),
        "callback_data": f"search:raw_sort:{plan_id}:{key}",
    } for key, label in SORT_LABELS.items()]
    keyboard += [sorts[index:index + 3] for index in range(0, len(sorts), 3)]
    keyboard.append(exit_row)
    return {"kind": "edit_message", "text": "\n".join(lines), "data": {"keyboard": keyboard}}


def command_query(request):
    text = str(request.get("text") or "")
    match = re.match(r"^/pr(?:@\w+)?(?:\s+|$)", text, re.IGNORECASE)
    if match:
        return text[match.end():].strip()
    return " ".join(str(arg) for arg in request.get("args") or []).strip()
