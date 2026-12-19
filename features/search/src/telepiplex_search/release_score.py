# -*- coding: utf-8 -*-

import math
import re

from .context import runtime_context
from .release_editions import is_edition_keyword
from .release_formats import normalize_release_text, parse_release_specs, release_source_profile


DEFAULT_SCORING = {
    "prefer_resolution": ["2160p", "1080p"],
    "prefer_source": ["WEB-DL", "BluRay", "Remux"],
    "prefer_codec": ["HEVC", "H.265", "x265", "H.264", "x264"],
    "prefer_audio": ["Atmos", "TrueHD", "DTS-HD", "EAC3"],
    "reject_keywords": ["CAM", "TS", "TC", "枪版", "抢先", "HC", "HDTC", "HDCAM"],
}

WEIGHTS = {
    "prefer_resolution": {"2160p": 35, "1080p": 25},
    "prefer_source": {"WEB-DL": 25, "BluRay": 22, "Remux": 24},
    "prefer_codec": {"HEVC": 18, "H.265": 18, "x265": 18, "H.264": 10, "x264": 10},
    "prefer_audio": {"Atmos": 16, "TrueHD": 14, "DTS-HD": 12, "EAC3": 8},
}


def _get_scoring_config():
    search_config = runtime_context.config.get("search") or {}
    scoring = search_config.get("scoring") or {}
    # An explicit score table is complete; omitted prefer/reject lists must not
    # silently restore built-in preferences. Older explicit lists still work.
    merged = {} if "keyword_scores" in scoring else DEFAULT_SCORING.copy()
    merged.update({key: value for key, value in scoring.items() if value is not None})
    return merged


def _score_value(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _configured_score_map(scoring: dict, key: str) -> dict:
    values = scoring.get(key) or {}
    if not isinstance(values, dict):
        return {}

    scores = {}
    for raw_key, raw_value in values.items():
        name = str(raw_key or "").strip()
        score = _score_value(raw_value)
        if name and score is not None:
            scores[name] = score
    return scores


def _keyword_score_entries(scoring: dict) -> list[tuple[str, int]]:
    configured_scores = _configured_score_map(scoring, "keyword_scores")
    emitted = set()
    entries = []

    for group in ("prefer_resolution", "prefer_source", "prefer_codec", "prefer_audio"):
        weights = WEIGHTS.get(group, {})
        for keyword in scoring.get(group, []):
            keyword = str(keyword or "").strip()
            if not keyword:
                continue
            score = configured_scores.get(keyword, weights.get(keyword, 8))
            entries.append((keyword, score))
            emitted.add(keyword.lower())

    for keyword, score in configured_scores.items():
        if keyword.lower() not in emitted:
            entries.append((keyword, score))

    # Older configurations boosted multiple synonyms for the same cut.
    # Selection now handles these independently of technical preferences.
    return [(key, score) for key, score in entries if not is_edition_keyword(key)]


def _indexer_score(indexer: str, scoring: dict) -> tuple[int, str]:
    indexer = str(indexer or "").strip()
    if not indexer:
        return 0, ""

    for configured_name, score in _configured_score_map(scoring, "indexer_scores").items():
        if configured_name.lower() == indexer.lower():
            return score, configured_name

    return 0, ""


def _contains_keyword(title: str, keyword: str) -> bool:
    if not keyword:
        return False

    if re.fullmatch(r"[A-Za-z0-9]+", keyword):
        pattern = rf"(?<![A-Za-z0-9]){re.escape(keyword)}(?![A-Za-z0-9])"
        return re.search(pattern, title, re.IGNORECASE) is not None

    return keyword.lower() in title.lower()


def _safe_int(value, default=0):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _score_seeders(seeders: int) -> int:
    if seeders <= 0:
        return -20
    if seeders < 3:
        return -8
    return min(25, int(math.log2(seeders + 1) * 5))


def _score_size(size: int) -> int:
    gib = size / 1024**3 if size else 0
    if gib <= 0:
        return -8
    if gib < 0.7:
        return -25
    if gib < 1.5:
        return -10
    if gib > 80:
        return -5
    return min(15, int(gib / 2))


def score_release_details(item: dict, *, scoring=None, keywords=None) -> tuple[int, list[dict]]:
    title = normalize_release_text(item.get("title") or "")
    if scoring is None:
        scoring = _get_scoring_config()
    if keywords is None:
        keywords = _keyword_score_entries(scoring)
    details = []
    family, remux = release_source_profile(title)
    source_tags = {family.lower()} if family else set()
    if remux and family in {"BluRay", "BDRip"}:
        source_tags.add("remux")

    for keyword, keyword_score in keywords:
        key = keyword.lower()
        matched = (
            key in source_tags if key in {"bluray", "bdrip", "web", "remux"}
            else _contains_keyword(title, keyword)
        )
        if matched:
            details.append({
                "kind": "keyword",
                "label": keyword,
                "score": keyword_score,
            })

    indexer_score, indexer_name = _indexer_score(item.get("indexer"), scoring)
    if indexer_name:
        details.append({
            "kind": "indexer",
            "label": indexer_name,
            "score": indexer_score,
        })

    seeders = _safe_int(item.get("seeders"))
    details.append({
        "kind": "seeders",
        "label": str(seeders),
        "score": _score_seeders(seeders),
    })
    size = _safe_int(item.get("size"))
    details.append({
        "kind": "size",
        "label": str(size),
        "score": _score_size(size),
    })
    return sum(detail["score"] for detail in details), details


def score_release(item: dict) -> tuple[int, list[str]]:
    score, details = score_release_details(item)
    features = [
        (
            detail["label"]
            if detail["kind"] == "keyword"
            else f"indexer:{detail['label']}"
        )
        for detail in details
        if detail["kind"] in {"keyword", "indexer"}
    ]

    return score, features


def _selectable_url(item: dict) -> str:
    return item.get("magnet_url") or item.get("download_url") or item.get("magnetUrl") or item.get("downloadUrl") or ""


def _is_rejected(title: str, keywords) -> bool:
    resolution = parse_release_specs(title).resolution
    for raw_keyword in keywords:
        keyword = str(raw_keyword or "").strip()
        if not keyword:
            continue
        if resolution and re.fullmatch(r"\d+[pi]", keyword, re.I):
            # Pixel dimensions and downscale labels use the parsed resolution.
            if resolution == keyword.lower():
                return True
        elif _contains_keyword(title, keyword):
            return True
    return False


def scoring_context():
    scoring = _get_scoring_config()
    return scoring, _keyword_score_entries(scoring)


def rank_releases(items: list[dict], limit: int, *, context=None) -> list[dict]:
    ranked = []
    scoring, keywords = context if context is not None else scoring_context()
    for item in items:
        if not _selectable_url(item):
            continue
        title = normalize_release_text(item.get("title") or "")
        if _is_rejected(title, scoring.get("reject_keywords", [])):
            continue
        score, details = score_release_details(item, scoring=scoring, keywords=keywords)
        enriched = item.copy()
        enriched["score"] = score
        enriched["score_details"] = details
        enriched["features"] = [
            (
                detail["label"]
                if detail["kind"] == "keyword"
                else f"indexer:{detail['label']}"
            )
            for detail in details
            if detail["kind"] in {"keyword", "indexer"}
        ]
        ranked.append(enriched)

    return top_releases(ranked, limit)


def top_releases(ranked, limit):
    return sorted(ranked, key=lambda item: (item["score"], _safe_int(item.get("seeders")),
                                           _safe_int(item.get("size"))), reverse=True)[:limit]
