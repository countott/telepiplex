"""Compact, explainable Prowlarr result reports for Telegram."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import re

from telepiplex_plugin_sdk.release_links import release_details_url

from .edition_selection import edition_label
from .release_editions import FRAMING_LABELS, release_tags
from .release_enrichment import apply_file_specifications
from .release_formats import (
    SOURCE_LABELS,
    ReleaseSpecs,
    merge_release_specs,
    normalize_release_text,
    parse_release_specs,
)
from .release_identity import alternate_titles, stable_release_id


MAX_RELEASES_PER_RESOLUTION = 8
_CIRCLED = tuple("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳")
PAGE_LABELS = {"2160p": "2160p", "1080p": "1080p", "other": "其他"}
_HEADINGS = {**SOURCE_LABELS, "upscale": "超分"}


def circled_number(number: int) -> str:
    if 1 <= number <= len(_CIRCLED):
        return _CIRCLED[number - 1]
    return str(number)


def _clip(value, limit: int) -> str:
    text = " ".join(str(value if value is not None else "").split())
    if len(text) <= limit:
        return text
    return text[:max(1, limit - 1)].rstrip() + "…"


def _count(value) -> int | None:
    try:
        number = int(value)
        return number if number >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def size_label(value) -> str:
    size = _count(value)
    if not size:
        return "大小未知"
    if size < 1024**3:
        return f"{max(1, round(size / 1024**2))}MB"
    return f"{size / 1024**3:.1f}".removesuffix(".0") + "GB"


def _fields(*values) -> str:
    return " · ".join(filter(None, values))


def _size_and_framing(item: dict, tags: frozenset[str]) -> str:
    framing = next((label for tag, label in FRAMING_LABELS.items() if tag in tags), "")
    return _fields(size_label(item.get("size")), framing)


def _picture(specs: ReleaseSpecs, *, show_resolution: bool) -> str:
    resolution = (specs.resolution_label or "分辨率未知") if show_resolution else ""
    return _fields(resolution, specs.range_label, specs.bit_depth, specs.frame_rate)


def _editions(item: dict, tags: frozenset[str]) -> list[str]:
    title = normalize_release_text(item.get("title") or "")
    labels = []
    for pattern, label in (
        (r"(?<!\w)hybrid(?!\w)", "Hybrid"),
        (r"(?<!\w)remastered(?!\w)", "Remastered"),
        (r"(?<!\w)extended(?!\w)", "Extended"),
        (r"(?<!\w)criterion(?!\w)", "Criterion"),
        (r"director(?:'s)?[ ._-]?cut", "Director's Cut"),
        (r"(?<!\w)unrated(?!\w)", "Unrated"),
    ):
        if item.get("gate_evidence") and label not in {"Hybrid", "Remastered", "Criterion"}:
            continue
        if re.search(pattern, title, re.I):
            labels.append(label)
    if item.get("gate_evidence") and (edition := edition_label(tags)):
        labels.append(edition)
    return labels


@lru_cache(maxsize=2048)
def _specifications(title: str, alternatives: tuple[str, ...]) -> ReleaseSpecs:
    specs = parse_release_specs(title)
    for fallback in alternatives:
        specs = merge_release_specs(specs, parse_release_specs(fallback))
    return specs


def release_specs(item: dict) -> ReleaseSpecs:
    return _specifications(str(item.get("title") or ""), alternate_titles(item))


def _seed_status(item: dict) -> str:
    seeders = _count(item.get("seeders"))
    peers = _count(item.get("leechers"))
    if seeders is None:
        return "做种情况未知"
    status = "活种" if seeders else "疑似死种" if peers else "死种"
    counts = _fields(f"做种 {seeders}", f"下载中 {peers}" if peers is not None else "")
    return f"{status}　{counts}"


def library_notice(result):
    if result["status"] == "unchecked":
        return "暂时无法核对 115 媒体库。整理时如有重名视频，会先请你确认。"
    count = result["count"]
    if not count:
        return ""
    if result["status"] == "ambiguous":
        return f"115 媒体库已有 {count} 个视频。存在多个版本，无法自动覆盖。"
    if result["status"] == "unsupported":
        return f"115 媒体库已有 {count} 个视频。请更新下载模块后再尝试覆盖。"
    examples = "、".join(
        f"{_clip(video['name'], 100)}（{size_label(video['size'])}）"
        for video in result["examples"][:3]
    )
    if count > 3:
        examples += f" 等 {count} 个视频"
    return f"115 媒体库已有 {examples}。\n下载成功后将覆盖对应的旧视频。"


def release_confirmation(plan_id: str, release_id: str, item: dict, selected_path: str, *,
                         notice="", file_specs=None) -> dict:
    """Expose the original provider facts before any download is submitted."""
    title = str(item.get("title") or "未提供标题")
    specs = apply_file_specifications(release_specs(item), file_specs)
    tags = release_tags(item)
    heading = f"下载到 115 · {_clip(selected_path, 200)}"
    picture = _fields(_size_and_framing(item, tags), _picture(specs, show_resolution=True))
    source = _fields("超分" if specs.upscaled else "", SOURCE_LABELS[specs.source_kind],
                     specs.audio_label, *_editions(item, tags))
    status = _seed_status(item)
    lines = [heading, "", "", picture, source, "", status]
    if notice:
        lines.insert(2, notice)
    site = _clip(item.get("indexer"), 100)
    files = _count(item.get("files"))
    facts = _fields(f"站点 {site}" if site else "", f"共 {files} 个文件" if files is not None else "")
    if facts:
        lines.append(facts)
    if published := _clip(item.get("publish_date"), 60):
        lines.append("发布于 " + re.split(r"[T ]", published, 1)[0])
    # Telegram entity offsets count UTF-16 units. Reserve the facts and
    # destination first, then clip only the provider title at a code point.
    room = 4096 - len("\n".join(lines).encode("utf-16-le")) // 2
    encoded = title[:2200].encode("utf-16-le")
    if len(encoded) > 2 * room or len(title) > 2200:
        lines[1] = encoded[:2 * max(0, room - 1)].decode("utf-16-le", errors="ignore") + "…"
    else:
        lines[1] = title
    keyboard = [[{
        "text": "确认下载", "callback_data": f"search:release_confirm:{plan_id}:{release_id}",
    }, {"text": "返回结果", "callback_data": f"search:release_back:{plan_id}"}]]
    if info_url := release_details_url(item.get("info_url")):
        keyboard.append([{"text": "查看站点详情", "url": info_url}])
    keyboard.append([{"text": "退出", "callback_data": f"search:cancel:{plan_id}"}])
    return {"text": "\n".join(lines), "data": {
        "keyboard": keyboard, "bold_prefixes": [heading, picture, status.split("　")[0]],
    }}


def _shared_scope(items) -> str:
    scopes = {_clip(item.get("scope_label"), 28) for item in items}
    scopes.difference_update({"", "整片", "电影", "门禁通过", "movie"})
    if len(scopes) != 1:
        return ""
    return re.sub(r"^第\s*(\d+)\s*季整季$", r"第\1季整季", scopes.pop())


def resolution_page(resolution: str) -> str:
    return resolution if resolution in PAGE_LABELS else "other"


def release_page_key(item: dict) -> str:
    # Scoring already parsed the primary title. Only consult alternate names
    # here when the resolution is missing, even for a large incremental batch.
    resolution = parse_release_specs(item.get("title")).resolution or release_specs(item).resolution
    return resolution_page(resolution)


def version_key(item: dict) -> tuple:
    """Group equal names and sizes without borrowing facts between magnets."""
    title = re.sub(r"[\s._-]+", " ", str(item.get("title") or "").casefold()).strip()
    size = _count(item.get("size"))
    return (title, size) if title and size else (stable_release_id(item),)


def display_versions(ranked, limit=MAX_RELEASES_PER_RESOLUTION) -> list[dict]:
    """Take the highest ranked distinct versions independently on each page."""
    limit = min(limit, MAX_RELEASES_PER_RESOLUTION)
    versions = []
    seen = set()
    counts = dict.fromkeys(PAGE_LABELS, 0)
    for item in ranked or ():
        if not isinstance(item, dict):
            continue
        fingerprint = version_key(item)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        page = release_page_key(item)
        if counts[page] >= limit:
            continue
        counts[page] += 1
        versions.append(item)
        if all(count >= limit for count in counts.values()):
            break
    return versions


def _no_match(gate, *, edition):
    if gate and gate.eligible:
        return "没有可显示的片源，请核对「拒绝关键词」。"
    reasons = set(gate.rejection_counts) - {"duplicate"} if gate else set()
    if reasons == {"missing_download_url"}:
        return "站点返回的片源都没有下载链接。"
    if reasons == {"scope_mismatch"}:
        return "没找到匹配片源。返回的片源不符合所选季集范围。"
    if reasons == {"year_mismatch"}:
        return "没找到匹配片源。片源年份与所选作品不符。"
    if edition:
        return "没找到任何版本的片源。试试用 /pr 加片名搜索。"
    return "没找到匹配片源。试试 /pr 原文搜索。"


@dataclass(frozen=True)
class ReleasePage:
    """One projection supplies both the visible numbers and their stable IDs."""

    key: str
    available: tuple[str, ...]
    rows: tuple[tuple[str, dict, ReleaseSpecs], ...]

    @classmethod
    def from_versions(cls, versions, requested=""):
        pages = {}
        for item in versions:
            specs = release_specs(item)
            sections = pages.setdefault(resolution_page(specs.resolution), {})
            kind = "upscale" if specs.upscaled else specs.source_kind
            sections.setdefault(kind, []).append((kind, item, specs))
        available = tuple(key for key in PAGE_LABELS if key in pages)
        key = requested if requested in pages else next(iter(available), "")
        sections = pages.get(key, {})
        rows = tuple(row for kind in _HEADINGS for row in sections.get(kind, ()))
        return cls(key, available, rows)

    def keyboard(self, plan_id):
        keyboard = []
        if self.available:
            keyboard.append([{
                "text": ("✓ " if key == self.key else "") + PAGE_LABELS[key],
                "callback_data": f"search:release_page:{plan_id}:{key}",
            } for key in self.available])
        buttons = [{
            "text": _CIRCLED[index],
            "callback_data": f"search:release:{plan_id}:{stable_release_id(item)}",
        } for index, (_, item, _) in enumerate(self.rows)]
        width = 4 if len(buttons) > 6 else 3
        keyboard.extend(buttons[i:i + width] for i in range(0, len(buttons), width))
        keyboard.append([{"text": "退出", "callback_data": f"search:cancel:{plan_id}"}])
        return keyboard

    def render(
        self, plan_id, query, indexer_summary, *, edition="", can_switch=False,
        gate=None, scope="", file_specs=None, pending=(),
    ):
        summary = indexer_summary or {}
        total = _count(summary.get("total_indexers")) or len(summary.get("enabled_indexers") or [])
        completed = _count(summary.get("completed_indexers"))
        if completed is None:
            completed = total
        failed = sum(isinstance(row, dict) for row in summary.get("down_indexers") or ())
        final = summary.get("final", completed >= total)
        progress = f"已查 {completed}/{total} 站" if total and not final else ""
        scope = _shared_scope(item for _, item, _ in self.rows) or scope
        title = _clip(query, 120) or "未知作品"
        lines = [_fields(title, scope, edition if self.rows or not final else "", progress)]
        bold = [title]
        keyboard = self.keyboard(plan_id)
        if can_switch:
            keyboard[-1].insert(0, {
                "text": "切换版本",
                "callback_data": f"search:edition:{plan_id}:change",
            })
        if not self.rows:
            if final and total and failed >= total:
                lines.append("暂时无法获取片源，请稍后重试。")
            elif final and can_switch and edition:
                lines.append(f"没找到标注为「{edition}」的片源。")
                keyboard.insert(0, [{
                    "text": "查看全部片源", "callback_data": f"search:edition:{plan_id}:all",
                }])
            elif final:
                lines.append(_no_match(gate, edition=edition))
            elif not progress:
                lines.append("正在查询站点…")
        previous = None
        for index, (kind, item, specs) in enumerate(self.rows):
            # Keep the existing numbering, page and download targets as facts arrive.
            release_id = stable_release_id(item)
            if facts := (file_specs or {}).get(release_id):
                specs = apply_file_specifications(specs, facts)
                kind = "upscale" if specs.upscaled else specs.source_kind
            if kind != previous:
                heading = _HEADINGS[kind]
                lines.extend(("", heading))
                bold.append(heading)
                previous = kind
            tags = release_tags(item)
            cut = edition_label(tags) if not edition and item.get("gate_evidence") else ""
            picture = _picture(specs, show_resolution=resolution_page(specs.resolution) != self.key or self.key == "other")
            row = _fields(_size_and_framing(item, tags), picture, specs.audio_label, cut,
                          "补全中" if release_id in pending else "")
            lines.append(f"{_CIRCLED[index]} {row}")
        if self.rows and not final:
            lines.extend(("", "选片源将停止搜索。"))
        return {"text": "\n".join(lines), "data": {
            "keyboard": keyboard, "bold_prefixes": bold,
        }}


def release_keyboard(plan_id: str, ranked, *, page="") -> list[list[dict]]:
    return ReleasePage.from_versions(display_versions(ranked), page).keyboard(plan_id)


def format_release_report(
    query: str, gate, ranked: list[dict], indexer_summary: dict, *,
    search_queries: list[str] | None = None, page="",
) -> str:
    del search_queries
    return ReleasePage.from_versions(display_versions(ranked), page).render(
        "", query, indexer_summary, gate=gate,
    )["text"]
