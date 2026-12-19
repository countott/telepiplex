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
    "completed": "已完成", "user_skipped": "已跳过", "pending": "尚未处理",
    "no_match": "未找到合格字幕", "unavailable": "字幕来源暂时不可用，请稍后再试。", "failed": "未能添加字幕",
    "no_eligible_sources": "没有适用的字幕来源，请在 /caption_config 核对。",
    "inventory_match_unavailable": "无法确认季集，请稍后重新扫描。",
    "unverified_subtitle_snapshot": "无法核对已有字幕，请重新扫描",
    "upload_unverified": "写入结果未知，请检查字幕目录",
    "skipped": "已跳过", "partial": "部分字幕未写入",
    "metadata_required": "需要确认作品或原声语言", "original_language_unknown": "原声语言未确认",
    "ambiguous_metadata": "作品未确认", "metadata_query_unresolved": "无法识别作品名",
    "resolution_expired": "作品候选已过期，请重新核对", "resolution_not_found": "找不到原作品候选，请重新核对",
    "duplicate_episode": "同一集有多个视频，请核对版本", "episode_not_confirmed": "尚未确认季集",
    "episode_mapping_unresolved": "无法确认季集", "multi_episode_video_unsupported": "暂不支持多集合并视频",
    "media_changed": "文件已变化或缺失，请重新扫描",
    "subtitle_read_failed": "已有字幕读取失败，请重新扫描",
    "subtitle_inspection_failed": "无法核对已有字幕，请重新扫描",
    "target_conflict": "已有同名字幕，未覆盖",
}


def result_label(row):
    if row.get("status") == "completed":
        statuses = {p.get("status") for p in row.get("placements", [])}
        if "placed" in statuses:
            return "已新增"
        if "exists" in statuses:
            return "已有合格字幕"
    reason = row.get("reason") or row.get("status")
    if reason in {"method_not_allowed", "upgrade_required", "unverified_video"}:
        return "无法核对视频，未写入字幕。请在 /plugin 更新整理和下载模块。"
    return _RESULT_LABELS.get(reason) or _RESULT_LABELS.get(row.get("status"), "处理失败")


def result_summary(result, counts, *, source_url=False):
    """Summarize the outcome, leaving per-source attempts in the task record."""
    rows = result["results"]
    totals = []
    if added := result.get("added_count"):
        totals.append(f"新增字幕 {added} 份")
    if existing := result.get("existing_count"):
        totals.append(f"已有字幕 {existing} 份")
    lines = [" · ".join(totals)] if totals else []
    if rows and all(row.get("status") == "skipped" for row in rows):
        return f"已跳过全部 {len(rows)} 个视频。"

    if len(counts) > 1:
        lines.append(f"{result['unmatched_count']} 个视频未补齐字幕。")
        # Keep file safety and recovery advice visible even for mixed batches.
        for reason in ("media_changed", "target_conflict"):
            if _RESULT_LABELS[reason] in counts:
                lines.append(_RESULT_LABELS[reason])
    elif counts:
        label, count = next(iter(counts.items()))
        if len(rows) == 1:
            provider_status = {
                provider.get("status") for provider in (rows[0].get("search") or {}).get("providers") or []
            }
            if result["status"] == "unavailable" and provider_status == {"auth_required"}:
                label = "字幕来源需要授权，请在 /caption_config 设置。"
            elif result["status"] == "unavailable" and "user_action_required" in provider_status:
                label = "请先在字幕网站完成验证。"
            lines.append(label)
        elif label == _RESULT_LABELS["no_match"]:
            lines.append(f"{count} 个视频没找到匹配字幕。")
        elif label == _RESULT_LABELS["user_skipped"]:
            lines.append(f"跳过 {count} 个视频。")
        else:
            lines.append(f"{count} 个视频 · {label}")
    if result["status"] == "no_match" and not source_url and any(
        row.get("reason") == "no_match" and (row.get("search") or {}).get("source_profile") == "balanced"
        for row in rows
    ):
        lines.append("可在 /caption_config 改用“全部来源”。")
    if totals and any("series_coverage_unverified" in ((row.get("search") or {}).get("warnings") or [])
                      for row in rows):
        lines.append("部分集数可能缺少字幕。")
    return "\n".join(lines) or "无需补字幕。"


def result_page_view(token, page, result):
    lines = [f"字幕明细 · 第 {page} 页" if page > 1 or result.get("has_more") else "字幕明细"]
    for row in result["rows"]:
        path = " ".join(str(row.get("video_path") or "").split())
        lines.append(f"{path[-220:]}　{result_label(row)}")
    navigation = []
    if page > 1:
        navigation.append({"text": "上一页", "callback_data": f"caption:results:{token}:{page-1}"})
    if result.get("has_more") and page < 99999:
        navigation.append({"text": "下一页", "callback_data": f"caption:results:{token}:{page+1}"})
    keyboard = [navigation] if navigation else []
    if result.get("can_resume") is True:
        keyboard.append([{"text": "核对未完成项", "callback_data": f"caption:resume:{token}"}])
    return "\n".join(lines), keyboard


def caption_reply_hint(action):
    label = "继续补字幕" if action == "resume" else "查看字幕明细"
    return f"用 /caption 回复这条消息，{label}。"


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
    lines = ["请选择作品或回复编号"]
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
    details = {"keyboard": keyboard}
    if any(item["poster_url"] for item in poster_items):
        details["poster_items"] = poster_items
    return "\n".join(lines), details
