"""Stable user-facing presentation for a confirmed media identity."""

from __future__ import annotations

import hashlib
import json
import unicodedata


_PROVIDER_LABELS = {
    "douban": "豆瓣",
    "tmdb": "TMDB",
    "wikidata": "Wikidata",
    "anilist": "AniList",
    "tvdb": "TVDB",
    "wikipedia": "Wikipedia",
}
_MISSING = object()


def _text(value) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


def _normalized(value) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKC", _text(value)).casefold()
        if character.isalnum()
    )


def _title(identity: dict) -> str:
    chinese = _text(identity.get("chinese_title"))
    english = _text(
        identity.get("official_english_title")
        or identity.get("english_title")
        or identity.get("canonical_latin_title")
    )
    if chinese and english and _normalized(chinese) != _normalized(english):
        return f"{chinese} ({english})"
    return chinese or english or "未知作品"


def _coordinate(value) -> int | None:
    try:
        coordinate = int(value)
    except (TypeError, ValueError):
        return None
    return coordinate if coordinate > 0 else None


def _scope_coordinates(contract: dict) -> tuple[str, int | None, int | None]:
    retrieval = contract.get("retrieval") or {}
    placement = contract.get("placement") or {}
    scope = _text(retrieval.get("scope")).casefold()
    evidence = contract.get("evidence") or {}
    decision = evidence.get("decision") or {}
    decision = decision if isinstance(decision, dict) else {}
    raw_season = decision.get("season_number", _MISSING)
    raw_episode = decision.get("episode_number", _MISSING)
    season = _coordinate(raw_season)
    episode = _coordinate(raw_episode)
    if scope in {"season", "episode"} and raw_season is _MISSING:
        season = _coordinate(placement.get("season_number"))
    if scope == "episode" and raw_episode is _MISSING:
        episode = _coordinate(placement.get("episode_number"))
    return scope, season, episode


def _scope(contract: dict, media_type: str) -> str:
    scope, season, episode = _scope_coordinates(contract)
    if media_type == "movie":
        return "电影"
    if scope == "episode" and season is not None and episode is not None:
        return f"S{season:02d}E{episode:02d}"
    if scope == "episode_range" and season is not None:
        decision = contract["evidence"]["decision"]
        return f"S{season:02d}E{decision['episode_start']:02d}-E{decision['episode_end']:02d}（已播）"
    if scope == "season" and season is not None:
        return f"第 {season} 季"
    return "全剧"


def _providers(contract: dict) -> list[str]:
    evidence = contract.get("evidence") or {}
    providers = []
    for item in evidence.get("source_links") or ():
        if isinstance(item, dict):
            provider = _text(item.get("provider")).casefold()
            if provider and provider not in providers:
                providers.append(provider)
    source_provider = _text(
        (contract.get("source_entry") or {}).get("provider")
    ).casefold()
    if source_provider and source_provider not in providers:
        providers.append(source_provider)
    return providers


def build_identity_presentation(contract: dict) -> dict:
    contract = contract if isinstance(contract, dict) else {}
    identity = contract.get("identity") or {}
    title = _title(identity)
    media_type = _text(
        (contract.get("retrieval") or {}).get("media_type")
        or (contract.get("placement") or {}).get("library_type")
        or identity.get("content_kind")
    ).casefold()
    media_label = "电影" if media_type == "movie" else "剧集"
    countries = [
        _text(item)
        for item in identity.get("countries") or ()
        if _text(item)
    ]
    country_label = "、".join(dict.fromkeys(countries))
    provider_values = _providers(contract)
    provider_label = "、".join(
        _PROVIDER_LABELS.get(item, item)
        for item in provider_values
    )
    scope, season_number, episode_number = _scope_coordinates(contract)
    scope_label = _scope(contract, media_type)
    year = _text(identity.get("year")) or "年份未知"
    # The same poster is used for search and organization. Keep progress separate.
    facts = [media_label]
    if scope_label != media_label:
        facts.append(scope_label)
    facts.extend(filter(None, (country_label, provider_label)))
    text = f"{title} {year}\n" + "｜".join(facts)
    stable_identity = {
        "external_ids": dict(identity.get("external_ids") or {}),
        "title": title,
        "year": year,
        "media_type": media_type,
        "scope": scope,
        "scope_label": scope_label,
        "season_number": season_number,
        "episode_number": episode_number,
    }
    digest = hashlib.sha256(json.dumps(
        stable_identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()[:24]
    photo_url = _text(identity.get("poster_url"))
    if not photo_url.startswith("https://"):
        photo_url = ""
    return {
        "title": title,
        "title_status": (
            "verified_chinese"
            if _text(identity.get("chinese_title"))
            else "latin_fallback"
        ),
        "text": text,
        "photo_url": photo_url,
        "milestone_id": f"media-{digest}",
    }
