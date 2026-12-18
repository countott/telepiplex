"""Caption's metadata selection view, following Rename's candidate layout."""

from collections.abc import Iterable, Mapping
from itertools import islice
from urllib.parse import urlsplit


def _text(value: object, limit: int) -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


_RESULT_LABELS = {
    "completed": "已完成", "user_skipped": "已跳过，可稍后续处理", "pending": "尚未处理",
    "no_match": "未找到合格字幕", "unavailable": "字幕来源暂时不可用", "failed": "处理失败",
    "no_eligible_sources": "没有可用来源，请检查 /caption_config",
    "metadata_required": "需要确认作品或原始语言", "original_language_unknown": "原始语言未确认",
    "ambiguous_metadata": "作品未确认", "metadata_query_unresolved": "无法识别作品名",
    "resolution_expired": "作品候选已过期，请重新核对", "resolution_not_found": "找不到原作品候选，请重新核对",
    "duplicate_episode": "同一集有多个视频，请核对版本", "episode_not_confirmed": "季集未经确认",
    "episode_mapping_unresolved": "无法确认季集", "multi_episode_video_unsupported": "暂不支持多集合并视频",
    "media_changed": "文件已变化或缺失，请重新扫描（media_changed）",
    "subtitle_read_failed": "已有字幕读取失败", "subtitle_inspection_failed": "已有字幕无法验证",
    "target_conflict": "同名字幕已保留（target_conflict）",
}


def result_label(row):
    if row.get("status") == "completed":
        statuses = {p.get("status") for p in row.get("placements", [])}
        if "placed" in statuses:
            return "已新增"
        if "exists" in statuses:
            return "已有合格字幕"
    reason = row.get("reason") or row.get("status")
    return _RESULT_LABELS.get(reason) or _text(reason, 80)


def result_page_view(token, page, result):
    lines = [f"字幕结果 · 第 {page} 页（异常优先）"]
    for row in result["rows"]:
        path = " ".join(str(row.get("video_path") or "").split())
        lines.append(f"{path[-220:]}　{result_label(row)}")
    navigation = []
    if page > 1:
        navigation.append({"text": "上一页", "callback_data": f"caption:results:{token}:{page-1}"})
    if result.get("has_more") and page < 99999:
        navigation.append({"text": "下一页", "callback_data": f"caption:results:{token}:{page+1}"})
        lines.append(f"下一页 /caption results {token} {page+1}")
    keyboard = [navigation] if navigation else []
    if result.get("can_resume") is True:
        keyboard.append([{"text": "核对未完成项", "callback_data": f"caption:resume:{token}"}])
    return "\n".join(lines), keyboard


def _countries(value: object) -> str:
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)):
        return "地区未知"
    countries = [_text(item, 24) for item in values[:6]]
    return _text("、".join(item for item in countries if item), 80) or "地区未知"


def _poster_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username:
            return value
    except ValueError:
        pass
    return ""


def metadata_choice_view(
    candidates: Iterable[Mapping[str, object]],
    operation_id: str,
    *,
    video_path: str = "",
) -> tuple[str, dict]:
    """Render up to five numbered candidates without changing their indices."""
    lines = ["请选择要查找外挂字幕的作品："]
    if path := _text(video_path, 240):
        lines.append(f"当前文件：{path}")
    keyboard = []
    poster_items = []
    for index, value in enumerate(islice(candidates or (), 5)):
        candidate = value if isinstance(value, Mapping) else {}
        title = _text(candidate.get("title"), 160) or "未知作品"
        original = _text(candidate.get("original_title"), 160)
        display_title = (
            f"{title} ({original})"
            if original and original.casefold() != title.casefold()
            else title
        )
        media_type = _text(candidate.get("media_type_label"), 16)
        if media_type not in {"电影", "剧集", "动画电影", "动画剧集"}:
            media_type = {"movie": "电影", "series": "剧集", "tv": "剧集"}.get(
                _text(candidate.get("media_type"), 16), "类型未知"
            )
        year = _text(candidate.get("year"), 16) or "年份未知"
        countries = _countries(candidate.get("countries"))
        lines.append(f"{index + 1}. {display_title}\n   {year}｜{countries}｜{media_type}")
        keyboard.append([{
            "text": f"{index + 1}. {_text(title, 24)}",
            "callback_data": f"caption:choose:{operation_id[:12]}:{index}",
        }])
        poster_items.append({
            "number": index + 1,
            "title": title,
            "poster_url": _poster_url(candidate.get("poster_url")),
        })
    lines.append("点击作品按钮或回复编号进行选择。")
    details = {"keyboard": keyboard}
    if any(item["poster_url"] for item in poster_items):
        details["poster_items"] = poster_items
    return "\n".join(lines), details
