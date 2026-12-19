"""Keep verified editions local to the interactive Search plan."""

from __future__ import annotations

from .identity_presentation import build_identity_presentation, country_labels, scope_label
from .release_editions import FRAMING_TAGS


_LABELS = {
    "theatrical": "院线版",
    "directors_cut": "导演剪辑版",
    "extended": "加长版",
    "final_cut": "最终剪辑版",
    "ultimate": "终极版",
    "special": "特别版",
    "uncut": "未删减版",
    "unrated": "未分级版",
    "restored": "删减片段还原版",
}
_PAGE_SIZE = 8
ANY_EDITION = "不限版本"


def edition_label(tags) -> str:
    labels = []
    if "directors_cut" in tags and "extended" in tags:
        labels.append("导演加长剪辑版")
        tags = set(tags) - {"directors_cut", "extended"}
    labels.extend(label for tag, label in _LABELS.items() if tag in tags)
    return " · ".join(labels)


def _applies(row, media_type, retrieval, decision, before_scope):
    scope = row.get("scope") or media_type
    if scope in {"movie", "series"}:
        return scope == media_type
    if before_scope or media_type != "series" or scope not in {"season", "episode"}:
        return False
    if retrieval.get("scope") != scope:
        return False
    for key in (("season", "episode") if scope == "episode" else ("season",)):
        value = str(row.get(key) or "")
        if not value.isdecimal() or value != str(decision.get(key + "_number") or ""):
            return False
    return True


def edition_choices(contract: dict, *, before_scope=False) -> list[dict]:
    """Offer each documented cut once, regardless of its release framing."""
    evidence = contract.get("evidence") or {}
    retrieval = contract.get("retrieval") or {}
    media_type = retrieval.get("media_type") or (contract.get("placement") or {}).get("library_type")
    decision = evidence.get("decision") or {}
    groups = {}
    for row in evidence.get("edition_options") or ():
        if not isinstance(row, dict) or not _applies(row, media_type, retrieval, decision, before_scope):
            continue
        tags = row.get("tags")
        if not isinstance(tags, (list, tuple)) or not tags or not all(
            isinstance(tag, str) and (tag in _LABELS or tag in FRAMING_TAGS) for tag in tags
        ):
            continue
        key = tuple(tag for tag in _LABELS if tag in tags)
        if key:
            groups.setdefault(key, []).append(row)
    if not any(tag != "theatrical" for tags in groups for tag in tags):
        return []
    choices = []
    for tags, rows in groups.items():
        label = edition_label(tags)
        fields = [label]
        durations = {row.get("minutes") for row in rows if type(row.get("minutes")) is int
                     and 0 < row["minutes"] < 10000}
        if len(durations) == 1:
            fields.append(f"{durations.pop()} 分钟")
        choices.append({"tags": list(tags), "label": label, "detail": " · ".join(fields)})
    order = list(_LABELS)
    return sorted(choices, key=lambda option: tuple(order.index(tag) for tag in option["tags"]))


def edition_title(contract):
    identity = contract.get("identity") or {}
    title = str(identity.get("chinese_title") or identity.get("official_english_title")
                or identity.get("english_title") or identity.get("canonical_latin_title") or "未知作品")
    title = " ".join(title.split())[:120]
    if year := identity.get("year"):
        title += f" ({year})"
    return title


def scope_with_edition(stored, text):
    if "selected_edition" not in stored:
        return text
    current = stored["selected_edition"].get("label") or ANY_EDITION
    return f"{edition_title(stored['plan']['media_metadata'])} · {current}\n{text}"


def edition_menu(plan_id, stored, *, page=0, changing=False):
    options = stored["edition_options"]
    contract = stored["plan"]["media_metadata"]
    identity = contract.get("identity") or {}
    candidate = stored.get("selected_candidate") or {}
    start = page * _PAGE_SIZE
    visible = options[start:start + _PAGE_SIZE]
    generation = stored.get("edition_generation", 0) + 1
    stored["edition_generation"] = generation

    def button(label, value):
        return {"text": label, "callback_data": f"search:edition:{plan_id}:{generation}:{value}"}

    buttons = [button(option["label"], str(i)) for i, option in enumerate(visible, start)]
    keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    nav = [button(label, f"p{number}") for label, number in (("上一页", page - 1), ("下一页", page + 1))
           if 0 <= number * _PAGE_SIZE < len(options)]
    if nav:
        keyboard.append(nav)
    keyboard.append([button(ANY_EDITION, "any")])
    controls = []
    if changing:
        controls.append(button("返回结果", "back"))
    elif stored.get("edition_scope_contract"):
        controls.append(button("重选季集", "back"))
    elif stored.get("edition_return"):
        controls.append(button("重选作品", "back"))
    controls.append({"text": "退出", "callback_data": f"search:cancel:{plan_id}"})
    keyboard.append(controls)
    data = {"keyboard": keyboard}
    if not changing:
        presentation = build_identity_presentation(contract, candidate)
        data.update(photo_url=presentation["photo_url"], identity_confirmed=True)
    retrieval = contract.get("retrieval") or {}
    media_type = retrieval.get("media_type") or (contract.get("placement") or {}).get("library_type")
    facts = ["电影" if media_type == "movie" else "剧集"]
    if media_type == "series" and retrieval.get("scope") in {"season", "episode", "episode_range", "whole_series"}:
        facts.append(scope_label(contract, media_type))
    countries = country_labels(identity.get("countries")) or country_labels(candidate.get("display_countries"))
    if countries:
        facts.append("、".join(countries)[:80])
    current = (stored.get("selected_edition") or {}).get("label") or ANY_EDITION
    lines = [edition_title(contract), "｜".join(facts), "", f"当前筛选 · {current}" if changing else "选择版本"]
    # The buttons already name each edition. Only list them again to compare details.
    if any(option["detail"] != option["label"] for option in visible):
        lines.extend(option["detail"] for option in visible)
        lines.append("")
    lines.append("切换版本不会重新搜索。" if changing else "「不限版本」也会显示未标注版本的片源。")
    return {"kind": "edit_message", "text": "\n".join(lines), "data": data}
