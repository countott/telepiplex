"""Stable user-facing presentation for a confirmed media identity."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from urllib.parse import urlsplit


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


def country_labels(values) -> list[str]:
    """Unresolved Wikidata IDs belong to the evidence, not the card."""
    if isinstance(values, str):
        values = [values]
    return list(dict.fromkeys(
        label for value in values or ()
        if (label := _text(value)) and not re.fullmatch(r"Q[0-9]+", label, re.I)
    ))


def _poster_url(value) -> str:
    url = _text(value)
    if not url.startswith("https://") or len(url) > 2048 or " " in url:
        return ""
    try:
        parts = urlsplit(url)
        return url if parts.hostname and parts.username is None else ""
    except ValueError:
        return ""


def identity_photo_url(contract: dict, candidate: dict | None = None) -> str:
    identity = contract.get("identity") or {}
    return _poster_url(identity.get("poster_url")) or _poster_url((candidate or {}).get("poster_url"))


def retain_candidate_presentation(preview: dict, selected: dict) -> None:
    """Carry only this candidate's presentation across an exact source read."""
    original = (preview.get("media_metadata") or {}).get("identity") or {}
    identity = (selected.get("media_metadata") or {}).get("identity") or {}
    # Localized regions are display hints only. Naming still uses the exact facts.
    regions = country_labels(original.get("countries")) or country_labels(preview.get("display_countries"))
    if regions:
        selected["display_countries"] = regions
    poster = _poster_url(preview.get("poster_url")) or _poster_url(original.get("poster_url"))
    exact = _poster_url(identity.get("poster_url")) or _poster_url(selected.get("poster_url"))
    source = _text(original.get("poster_source")).casefold()
    priority = {"tmdb": 0, "douban": 1, "tvdb": 2, "wikipedia": 3, "wikidata": 4}
    exact_source = _text(identity.get("poster_source")).casefold()
    if poster and (not exact or priority.get(source, 5) <= priority.get(exact_source, 5)):
        identity.update(poster_url=poster, poster_source=source)
        selected["poster_url"] = poster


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


def scope_label(contract: dict, media_type: str) -> str:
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


def build_identity_presentation(contract: dict, candidate: dict | None = None) -> dict:
    contract = contract if isinstance(contract, dict) else {}
    identity = contract.get("identity") or {}
    title = _title(identity)
    media_type = _text(
        (contract.get("retrieval") or {}).get("media_type")
        or (contract.get("placement") or {}).get("library_type")
        or identity.get("content_kind")
    ).casefold()
    media_label = "电影" if media_type == "movie" else "剧集"
    countries = country_labels(identity.get("countries")) or country_labels(
        (candidate or {}).get("display_countries")
    )
    country_label = "、".join(countries)
    provider_values = _providers(contract)
    provider_label = "、".join(
        _PROVIDER_LABELS.get(item, item)
        for item in provider_values
    )
    scope, season_number, episode_number = _scope_coordinates(contract)
    scope_text = scope_label(contract, media_type)
    year = _text(identity.get("year")) or "年份未知"
    # The same poster is used for search and organization. Keep progress separate.
    facts = [media_label]
    if scope_text != media_label:
        facts.append(scope_text)
    facts.extend(filter(None, (country_label, provider_label)))
    text = f"{title} {year}\n" + "｜".join(facts)
    stable_identity = {
        "external_ids": dict(identity.get("external_ids") or {}),
        "title": title,
        "year": year,
        "media_type": media_type,
        "scope": scope,
        "scope_label": scope_text,
        "season_number": season_number,
        "episode_number": episode_number,
    }
    digest = hashlib.sha256(json.dumps(
        stable_identity,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()[:24]
    return {
        "title": title,
        "title_status": (
            "verified_chinese"
            if _text(identity.get("chinese_title"))
            else "latin_fallback"
        ),
        "text": text,
        "photo_url": identity_photo_url(contract, candidate),
        "milestone_id": f"media-{digest}",
    }
