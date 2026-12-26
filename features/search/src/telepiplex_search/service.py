from __future__ import annotations

import asyncio
from collections import Counter
from contextvars import ContextVar
import html
import json
import math
import re
import time
import unicodedata
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import date
from types import MappingProxyType

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.release_links import submission_info_hash
from telepiplex_plugin_sdk.operation_cache import OperationCache
from telepiplex_plugin_sdk.media_metadata import resolve_category_route

from .adapters.douban import (
    lookup_douban_evidence,
    lookup_douban_subject,
)
from .adapters.anilist import (
    AniListConfigError,
    AniListRequestError,
    get_anilist_media,
    get_anilist_media_by_mal_id,
    search_anilist,
)
from .adapters.prowlarr import (
    ProwlarrRequestError,
    blocked_prowlarr_indexer_ids,
    get_prowlarr_indexer_summary,
    list_prowlarr_indexers,
    resolve_prowlarr_download_url,
    search_prowlarr,
    search_prowlarr_indexer,
)
from .adapters.torrent_metadata import SPEC_CONCURRENCY, TorrentMetadataReader
from .adapters.tvdb import (
    TvdbAuthenticationError,
    TvdbConfigError,
    TvdbRequestError,
    get_tvdb_series,
    search_tvdb_movies,
    search_tvdb_series,
)
from .adapters.tmdb import (
    TmdbAuthenticationError,
    TmdbConfigError,
    TmdbRequestError,
    find_tmdb_by_external_id,
    get_tmdb_entity,
    search_tmdb,
)
from .adapters.wikipedia import lookup_wikipedia_evidence
from .adapters.wikidata import (
    enrich_wikidata_entities,
    search_wikidata_entities,
)
from .config_wizard import retired_config_reply
from .confirmed_enrichment import (
    ConfirmedIdentity,
    build_anilist_query,
    build_tmdb_query,
    build_tvdb_query,
    build_wikipedia_queries,
    is_confirmed_japanese_animation,
    select_unique_anilist_fact,
    select_unique_douban_fact,
    select_unique_tmdb_fact,
    select_unique_tvdb_series,
    select_unique_wikipedia_fact,
)
from .context import runtime_context
from .candidate_hydration import (
    CandidateHydrationError,
    hydrate_frozen_candidate,
    hydrate_frozen_candidate_anchor,
)
from .candidate_locale import (
    CandidateLocaleError,
    apply_confirmed_title,
    commit_candidate_localization,
    localize_candidate_from_verified_douban,
    structural_candidate,
    verified_title_record,
    work_title_cache_key,
    work_title_identity,
)
from .direct_link import (
    DirectLinkError,
    resolve_direct_link,
    resolve_shared_metadata_link,
)
from .direct_plan import (
    build_direct_entity_plan,
)
from .input_contract import classify_search_input, contains_url
from .identity_presentation import (
    build_identity_presentation, country_labels, identity_photo_url, retain_candidate_presentation, scope_label,
)
from .indexer_availability import discover_indexers
from .log_sanitizer import sanitize_log_value
from .metadata_resolutions import MetadataResolutionStore
from .subtitle_context import build_subtitle_context
from .content_cache import ContentCache, cache_key, normalized_query, rebind_metadata
from .media_metadata_v2 import project_confirmed_media_metadata_v2
from .errors import SearchPlanningError
from .enrichment_policy import (
    apply_deferred_presentation,
    needs_anime_entry_enrichment,
    needs_authoritative_scope_enrichment,
)
from .prowlarr_query import (
    build_prowlarr_query,
    build_prowlarr_query_chain,
    is_latin_or_numeric_title,
)
from .prowlarr_waves import plan_prowlarr_waves
from .source_schedule import SourceRequestKey, SourceScheduler
from .edition_evidence import merge_edition_options
from .edition_selection import edition_choices, edition_menu, edition_title, scope_with_edition
from .release_editions import matches_edition
from .release_enrichment import ReleaseEnrichment
from .release_gate import gate_releases
from .release_identity import confirmed_releases, expected_info_hash, stable_release_id, IncrementalReleases
from .release_report import (
    MAX_RELEASES_PER_RESOLUTION, ReleasePage, circled_number, display_versions,
    library_notice, release_confirmation, release_page_key,
)
from .release_score import rank_releases
from .raw_search import RawSearch
from .search_plan import (
    TemporarySpecialAllocator,
    confirm_media_metadata,
    finalize_search_plan,
)
from .search_resolution import parse_search_intent
from .search_logging import (
    bind_search_log_context,
    log_search_event,
    log_search_measurement,
)
from .series_scope import (
    SeriesScopeError,
    apply_inventory_probe_scope,
    apply_series_scope,
    series_inventory,
    series_seasons,
)
from .work_discovery import build_root_work_search_plan


def _text(value) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


def _scope_page(rows, page, callback, controls):
    # Host accepts at most ten rows. Reserve navigation and terminal controls.
    if len(rows) <= 9:
        return [*rows, controls]
    page_size = 8
    last = (len(rows) - 1) // page_size
    if not 0 <= page <= last:
        raise FeatureError("invalid_callback", "scope page is out of bounds")
    navigation = [
        {"text": label, "callback_data": f"{callback}:{target}"}
        for label, target in (("上一页", page - 1), ("下一页", page + 1))
        if 0 <= target <= last
    ]
    start = page * page_size
    return [*rows[start:start + page_size], navigation, controls]


def _v2_scope_from_private_contract(contract: dict) -> dict:
    media_type = _text(
        (contract.get("retrieval") or {}).get("media_type")
        or (contract.get("placement") or {}).get("library_type")
    ).casefold()
    if media_type == "movie":
        return {
            "kind": "movie",
            "season_number": None,
            "episode_number": None,
        }
    decision = (contract.get("evidence") or {}).get("decision") or {}
    kind = _text(
        (contract.get("retrieval") or {}).get("scope")
        or decision.get("scope")
    )
    if kind == "episode_range":
        return {
            "kind": kind,
            "season_number": decision["season_number"],
            "episode_start": decision["episode_start"],
            "episode_end": decision["episode_end"],
        }
    if kind not in {"whole_series", "season", "episode"}:
        raise ValueError("confirmed_scope_required")
    return {
        "kind": kind,
        "season_number": (
            int(decision.get("season_number"))
            if kind in {"season", "episode"}
            else None
        ),
        "episode_number": (
            int(decision.get("episode_number"))
            if kind == "episode"
            else None
        ),
    }


def _selected_https_cover(fact: dict | None) -> bool:
    return bool(
        isinstance(fact, dict)
        and _text(
            fact.get("cover_url") or fact.get("poster_url")
        ).startswith("https://")
    )


def _flat_source_result(provider: str, value) -> dict:
    facts = (
        value
        if isinstance(value, list)
        else [value] if isinstance(value, dict) else []
    )
    return {
        "source": provider,
        "status": "ok" if facts else "not_found",
        "facts": facts[:5],
    }


def _cacheable_tmdb_raw(
    value,
    identity: ConfirmedIdentity,
    *,
    require_https_cover: bool = False,
) -> bool:
    try:
        selected = select_unique_tmdb_fact(
            _flat_source_result("tmdb", value),
            identity,
        )
    except Exception:
        return False
    return bool(
        isinstance(selected, dict)
        and (
            not require_https_cover
            or _selected_https_cover(selected)
        )
    )


def _cacheable_anilist_raw(value, identity: ConfirmedIdentity) -> bool:
    try:
        selected = select_unique_anilist_fact(
            _flat_source_result("anilist", value),
            identity,
        )
    except Exception:
        return False
    return isinstance(selected, dict)


def _cacheable_anilist_exact_raw(
    value,
    *,
    id_key: str,
    expected_id: str,
    media_type: str,
) -> bool:
    if not isinstance(value, dict):
        return False
    external_ids = (
        value.get("external_ids")
        if isinstance(value.get("external_ids"), dict)
        else {}
    )
    actual_id = _text(
        value.get("anilist_id")
        if id_key == "anilist"
        else external_ids.get(id_key)
    )
    actual_type = _text(value.get("media_type")).casefold()
    return bool(
        actual_id == _text(expected_id)
        and (not actual_type or actual_type == _text(media_type).casefold())
    )


def _cacheable_wikipedia_raw(value, identity: ConfirmedIdentity) -> bool:
    try:
        selected = select_unique_wikipedia_fact(value, identity)
    except Exception:
        return False
    return isinstance(selected, dict)


def _tvdb_source_result(value) -> dict:
    series = (
        value
        if isinstance(value, list)
        else [value] if isinstance(value, dict) else []
    )
    return {
        "source": "tvdb",
        "status": "ok" if series else "not_found",
        "facts": [{
            "movies": [],
            "series": series[:5],
            "episodes_by_series": {},
        }],
    }


def _cacheable_tvdb_raw(
    value,
    identity: ConfirmedIdentity,
    *,
    require_episodes: bool = False,
) -> bool:
    try:
        selected = select_unique_tvdb_series(
            _tvdb_source_result(value),
            identity,
        )
    except Exception:
        return False
    return bool(
        isinstance(selected, dict)
        and (
            not require_episodes
            or selected.get("episodes")
        )
    )


def _cacheable_poster_raw(value, identity, selector) -> bool:
    if isinstance(value, dict):
        raw_facts = value.get("facts") or ()
    elif isinstance(value, list):
        raw_facts = value
    else:
        raw_facts = ()
    facts = [item for item in raw_facts if isinstance(item, dict)]
    try:
        selected = selector(facts, identity)
    except Exception:
        return False
    return _selected_https_cover(selected)


def _poster_search_identity(
    *,
    endpoint: str,
    query: str,
    title: str,
    year: str,
    media_type: str,
    stable_id: str,
) -> str:
    return json.dumps({
        "endpoint": _text(endpoint),
        "query": _text(query),
        "title": _text(title),
        "year": _text(year)[:4],
        "media_type": _text(media_type).casefold(),
        "stable_id": _text(stable_id),
    }, ensure_ascii=False, sort_keys=True)


def _compact_summary(value, limit: int = 100) -> str:
    value = _text(value)
    if len(value) <= limit:
        return value
    return value[: max(1, limit - 1)].rstrip() + "…"


def _normalized_title(value) -> str:
    return "".join(
        character
        for character in unicodedata.normalize(
            "NFKC",
            _text(value),
        ).casefold()
        if character.isalnum()
    )


def _candidate_title_component(value, limit: int | None) -> str:
    value = _text(value)
    if limit is None or len(value) <= limit:
        return value
    return value[: max(1, limit - 1)].rstrip() + "…"


def _candidate_display_title(
    identity: dict,
    *,
    component_limit: int | None = None,
) -> str:
    identity = identity if isinstance(identity, dict) else {}
    chinese = _text(
        identity.get("chinese_title")
        or identity.get("english_title")
        or "未知"
    )
    original = _text(identity.get("original_title"))
    year = _text(identity.get("year")) or "年份未知"
    include_original = (
        bool(original)
        and _normalized_title(original) != _normalized_title(chinese)
    )
    chinese = _candidate_title_component(chinese, component_limit)
    if include_original:
        original = _candidate_title_component(original, component_limit)
        return f"{chinese} ({original}) {year}"
    return f"{chinese} {year}"


def _candidate_facts(candidate: dict) -> str:
    identity = (candidate.get("media_metadata") or {}).get("identity") or {}
    countries = "、".join(country_labels(identity.get("countries")) or candidate.get("display_countries") or ())
    providers = dict.fromkeys(
        _text(link.get("provider")).casefold()
        for link in candidate.get("source_links") or ()
        if isinstance(link, dict) and _text(link.get("provider"))
    )
    sources = "、".join(_PROVIDER_LABELS.get(p, p) for p in providers)
    return " · ".join(filter(None, (
        _candidate_media_type_label(candidate),
        _compact_summary(countries, 32),
        _compact_summary(sources, 48),
    )))


def _positive_integer(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _probe_media_type(probe: dict) -> str:
    if not isinstance(probe, dict):
        return ""
    shape = _text(probe.get("content_shape")).casefold()
    if shape == "movie":
        return "movie"
    if (
        "season" in shape
        or "episode" in shape
        or probe.get("observed_seasons")
        or probe.get("observed_episodes")
    ):
        return "series"
    return ""


def _candidate_media_type(candidate: dict) -> str:
    contract = (
        candidate.get("media_metadata")
        if isinstance(candidate, dict)
        else {}
    ) or {}
    identity = contract.get("identity") or {}
    content_kind = _text(identity.get("content_kind")).casefold()
    if content_kind == "movie" or content_kind.endswith("_movie"):
        return "movie"
    if content_kind == "series" or content_kind.endswith("_series"):
        return "series"
    retrieval_type = _text(
        (contract.get("retrieval") or {}).get("media_type")
    ).casefold()
    if retrieval_type in {"movie", "series"}:
        return retrieval_type
    placement = contract.get("placement") or {}
    if placement.get("mapping_kind") == "temporary_related_special":
        return "movie"
    library_type = _text(placement.get("library_type")).casefold()
    return library_type if library_type in {"movie", "series"} else ""


def _candidate_media_type_label(candidate: dict) -> str:
    media_type = _candidate_media_type(candidate)
    contract = (
        candidate.get("media_metadata")
        if isinstance(candidate, dict)
        else {}
    ) or {}
    identity = contract.get("identity") or {}
    genres = {
        _text(item).casefold()
        for item in identity.get("genres") or ()
        if _text(item)
    }
    category_kind = _text(
        (contract.get("placement") or {}).get("category_kind")
    ).casefold()
    is_animation = (
        category_kind.startswith("animated_")
        or any(
            label in genres
            for label in {"animation", "anime", "动画", "アニメ"}
        )
    )
    if media_type == "movie":
        return "动画电影" if is_animation else "电影"
    if media_type == "series":
        return "动画剧集" if is_animation else "剧集"
    return "未知"


def _metadata_candidate_ref(candidate: dict) -> str:
    value = _text(
        candidate.get("candidate_key")
        or candidate.get("candidate_id")
    )
    if value:
        return value[:160]
    for link in candidate.get("source_links") or ():
        if not isinstance(link, dict):
            continue
        provider = _text(link.get("provider")).casefold()
        identifiers = link.get("external_ids") or {}
        if provider and isinstance(identifiers, dict):
            stable_id = next(
                (_text(item) for item in identifiers.values() if _text(item)),
                "",
            )
            if stable_id:
                return f"{provider}:{stable_id}"[:160]
    return ""


def _metadata_candidate_preview(candidate: dict) -> dict:
    contract = candidate.get("media_metadata") or {}
    identity = contract.get("identity") or {}
    countries = country_labels(identity.get("countries")) or candidate.get("display_countries") or []
    return {
        "ref": _metadata_candidate_ref(candidate),
        "title": _text(
            identity.get("chinese_title")
            or identity.get("english_title")
            or "未知作品"
        ),
        "original_title": _text(
            identity.get("official_english_title")
            or identity.get("english_title")
            or identity.get("original_title")
        ),
        "year": _text(identity.get("year")),
        "countries": countries,
        "media_type": _candidate_media_type(candidate),
        "media_type_label": _candidate_media_type_label(candidate),
        "poster_url": _text(
            candidate.get("poster_url")
            or identity.get("poster_url")
        ),
    }


def _probe_scope(contract: dict, probe: dict) -> tuple[str, int | None, int | None]:
    if not isinstance(probe, dict):
        return "", None, None
    shape = str(probe.get("content_shape") or "").strip().casefold()
    observed_episodes = [
        item
        for item in (probe.get("observed_episodes") or [])
        if isinstance(item, dict)
    ]
    observed_seasons = set()
    for item in probe.get("observed_seasons") or []:
        value = (
            item.get("season_number")
            if isinstance(item, dict)
            else item
        )
        if (season := _positive_integer(value)) is not None:
            observed_seasons.add(season)
    observed_seasons.update(
        season
        for item in observed_episodes
        if (
            season := _positive_integer(item.get("season_number"))
        ) is not None
    )
    if shape == "single_episode" and len(observed_episodes) == 1:
        season_number = _positive_integer(
            observed_episodes[0].get("season_number")
        )
        episode_number = _positive_integer(
            observed_episodes[0].get("episode_number")
        )
        if season_number is not None and episode_number is not None:
            return "episode", season_number, episode_number
    if len(observed_seasons) > 1:
        return "whole_series", None, None
    if len(observed_seasons) == 1:
        return "season", next(iter(observed_seasons)), None
    if shape not in {
        "episode_pack_unscoped",
        "single_episode_unscoped",
    }:
        return "", None, None
    episode_numbers = {
        episode
        for item in observed_episodes
        if (
            episode := _positive_integer(item.get("episode_number"))
        ) is not None
    }
    if not episode_numbers:
        return "", None, None
    inventory = series_inventory(contract)
    matching_seasons = [
        season
        for season, episodes in inventory.all_by_season.items()
        if episode_numbers.issubset(set(episodes))
    ]
    if len(matching_seasons) != 1:
        return "", None, None
    season_number = matching_seasons[0]
    if shape == "single_episode_unscoped" and len(episode_numbers) == 1:
        return "episode", season_number, next(iter(episode_numbers))
    return "season", season_number, None


def _ambiguous_host_report_error(exc: Exception) -> bool:
    return not isinstance(exc, FeatureError) or exc.code in {
        "host_unavailable", "deadline_exceeded", "invalid_response",
    }


def _ambiguous_milestone_error(exc: Exception) -> bool:
    return _ambiguous_host_report_error(exc) or (
        isinstance(exc, FeatureError) and exc.code == "internal_error"
    )

_CANDIDATE_PAGE_SIZE = 5
_QUERY_PROMPT = "输入片名，可加年份或季集\n星际穿越 2014 · 西部世界 S01E02"
_DIRECTORY_MISSING = "缺少分类目录。请在 /config → 115 目录与用途中设置。"
_PLANNING_ERROR_MESSAGES = {
    "natural_language_not_supported": "请用片名搜索，如 /s 星际穿越 2014。",
    "ambiguous_candidates": "匹配到多部作品。请加年份、“电影”或“剧集”。",
    "evidence_conflict": "年份或类型不一致。请发作品链接。",
    "insufficient_independent_support": "资料不足。请补充年份或发作品链接。",
    "missing_bilingual_identity": "无法核对片名。请发作品链接。",
    "missing_year": "无法确认发行年份。请在片名后加上年份再搜索。",
    "tvdb_identity_required": "无法确认剧名。请发 TVDB 剧集链接。",
    "tvdb_scope_not_verified": "TVDB 查不到这季或这集。请只搜剧名。",
    "ambiguous_numeric_role": "片名末尾的数字有歧义。请加年份或发作品链接。",
    "unsupported_metadata_link": "无法识别这个链接。请发送豆瓣、Wikipedia、Wikidata、TVDB、TMDB 或 AniList 的作品链接。",
    "multiple_metadata_entities": "请一次只发送一个作品链接。",
    "unsupported_scope_syntax": "剧名后加 S01 搜整季，S01E02 搜单集。",
    "unsupported_special_scope": "暂不支持 Special、Season 0、OVA、OAD 或附加内容下载。",
    "direct_link_not_found": "找不到链接中的作品。请核对链接，或用 /s 加片名搜索。",
    "direct_link_invalid": "链接中的作品资料不完整。请用 /s 加片名和年份搜索。",
    "no_match": "没找到作品。请加年份或发作品链接。",
    "source_failure": "暂时无法获取作品资料。",
    "source_rate_limited": "查询过于频繁。请稍后重试。",
    "source_fact_conflict": "不同来源的作品资料不一致。可退出后发送作品链接。",
    "candidate_binding_failed": "无法确认所选作品。",
    "direct_link_anchor_missing": "无法确认链接对应的作品。请重新发送作品链接。",
    "fixed_link_read_failed": "暂时无法读取这个链接。请稍后重试。",
    "metadata_conflict": "不同来源对电影和剧集的分类不一致。请重试或改用作品链接。",
    "metadata_incomplete": "作品资料不完整，暂时无法搜索。",
    "prowlarr_failure": "片源搜索失败。请重试或退出。",
}

_PROVIDER_LABELS = {
    "wikipedia": "维基百科",
    "wikidata": "维基数据",
    "douban": "豆瓣",
    "tmdb": "TMDB",
    "tvdb": "TVDB",
    "anilist": "AniList",
}
_MEDIA_TYPE_LABELS = {
    "movie": "电影",
    "series": "剧集",
    "unknown": "未知",
}
_RELATION_LABELS = {
    "standalone": "独立作品",
    "prequel": "前传",
    "sequel": "续作",
    "spin_off": "衍生作品",
    "special": "特别篇",
    "extension_movie": "延伸电影",
}


def _human_media_type(value) -> str:
    normalized = _text(value).casefold()
    return _MEDIA_TYPE_LABELS.get(normalized, "未知")


def _human_relation(value) -> str:
    normalized = _text(value).casefold()
    return _RELATION_LABELS.get(normalized, "关联关系待确认")


def _query_failure_hint(error: dict) -> str:
    """Keep provider messages and request URLs out of the recovery prompt."""
    return {
        "timeout": "查询超时，请稍后重试。",
        "authentication_failed": "搜索授权失效，请在 /config 核对搜索服务。",
        "rate_limited": "查询频繁，请稍后重试。",
        "connection_failed": "无法连接搜索服务，请检查网络。",
        "invalid_response": "暂时无法读取搜索结果。",
        "server_error": "搜索服务暂不可用。",
    }.get(error.get("kind"), "暂时无法查询片源，请稍后重试。")


class SearchFeature:
    def __init__(
        self,
        *,
        config: dict,
        host,
        plan_builder=None,
        release_search=None,
        release_rank=None,
        release_resolver=None,
        indexer_summary=None,
        indexer_loader=None,
        indexer_status_loader=None,
        indexer_search=None,
        exact_link_resolver=None,
        selected_candidate_supplementer=None,
        candidate_poster_lookup=None,
        metadata_resolution_store=None,
        content_cache=None,
        source_scheduler=None,
    ):
        self.config = config
        self.host = host
        self.allocator = TemporarySpecialAllocator()
        self.plan_builder = plan_builder or self._build_plan
        self.release_search = release_search or self._search_releases
        self.release_rank = release_rank or rank_releases
        self.release_resolver = release_resolver or resolve_prowlarr_download_url
        self._spec_slots = asyncio.Semaphore(SPEC_CONCURRENCY)
        self.indexer_summary = (
            indexer_summary or get_prowlarr_indexer_summary
        )
        self.indexer_loader = indexer_loader or list_prowlarr_indexers
        self.indexer_status_loader = indexer_status_loader or blocked_prowlarr_indexer_ids
        self.indexer_search = indexer_search or search_prowlarr_indexer
        self.exact_link_resolver = exact_link_resolver or resolve_direct_link
        self._uses_default_selected_candidate_supplementer = (
            selected_candidate_supplementer is None
        )
        self.selected_candidate_supplementer = (
            selected_candidate_supplementer
            or self._supplement_selected_candidate
        )
        self.candidate_poster_lookup = (
            candidate_poster_lookup or self._lookup_candidate_poster
        )
        self.candidate_poster_timeout = 12.0
        self.candidate_locale_timeout = 2.0
        self.metadata_resolution_store = (
            metadata_resolution_store or MetadataResolutionStore()
        )
        self._measurement_session_id = ContextVar(
            "search_measurement_session_id",
            default="",
        )
        self.source_scheduler = source_scheduler or SourceScheduler(
            observer=self._observe_source_request,
        )
        self.plans = {}
        self.content_cache = content_cache or ContentCache()
        self.awaiting_queries = set()
        self.awaiting_scope_inputs = {}
        self.runtime = None
        self.operations = OperationCache(on_evict=self._forget_operation)
        self.owner_operations = {}
        self.raw_search = RawSearch(self)

    @staticmethod
    def _log_measurement(
        event: str,
        *,
        search_session_id: str,
        status: str = "completed",
        duration_ms=None,
        **facts,
    ) -> None:
        log_search_measurement(
            runtime_context.logger,
            event,
            search_session_id=search_session_id,
            status=status,
            duration_ms=duration_ms,
            **facts,
        )

    def _observe_source_request(self, event: str, facts: dict) -> None:
        self._log_measurement(
            event,
            search_session_id=self._measurement_session_id.get(),
            **facts,
        )

    @staticmethod
    def _source_coordinates(candidate: dict) -> tuple[str, int | None, int | None]:
        contract = candidate.get("media_metadata") or {}
        decision = ((contract.get("evidence") or {}).get("decision") or {})
        scope = _text(
            candidate.get("intended_scope")
            or (contract.get("retrieval") or {}).get("scope")
            or decision.get("scope")
            or "work"
        ).casefold()

        def positive(value):
            if isinstance(value, bool):
                return None
            if isinstance(value, float) and not value.is_integer():
                return None
            try:
                value = int(value)
            except (TypeError, ValueError):
                return None
            return value if value > 0 else None

        return (
            scope,
            positive(
                candidate.get("requested_season_number")
                or decision.get("season_number")
            ),
            positive(
                candidate.get("requested_episode_number")
                or decision.get("episode_number")
            ),
        )

    async def _run_source_request(
        self,
        *,
        provider: str,
        purpose: str,
        media_type: str,
        identity: str,
        scope: str,
        season_number: int | None,
        episode_number: int | None,
        fetch,
        cacheable,
        max_cache_ttl: float | None = None,
    ):
        return await self.source_scheduler.run(
            SourceRequestKey(
                provider=provider,
                purpose=purpose,
                media_type=media_type,
                identity=identity,
                scope=scope,
                season_number=season_number,
                episode_number=episode_number,
            ),
            fetch,
            cacheable=cacheable,
            max_cache_ttl=max_cache_ttl,
        )

    @staticmethod
    def _exact_link_signature(link) -> tuple[str, str, str, str, str]:
        return (
            _text(getattr(link, "provider", "")),
            _text(getattr(link, "media_type", "")),
            _text(getattr(link, "entity_id", "")),
            _text(getattr(link, "scope", "")),
            _text(getattr(link, "url", "")),
        )

    @staticmethod
    def _direct_matches_frozen(frozen: dict, direct) -> bool:
        stable_identity = getattr(direct, "stable_identity", ())
        if (
            not isinstance(stable_identity, tuple)
            or len(stable_identity) != 2
        ):
            return False
        key, value = (_text(item) for item in stable_identity)
        if not key or not value:
            return False
        frozen_ids = (
            frozen.get("external_ids")
            if isinstance(frozen.get("external_ids"), dict)
            else {}
        )
        expected = _text(frozen_ids.get(key))
        if expected and expected != value:
            return False
        evidence = getattr(direct, "evidence", None)
        return bool(
            isinstance(evidence, dict)
            and _text(evidence.get("status")).casefold() == "ok"
            and any(
                isinstance(item, dict) and bool(item)
                for item in evidence.get("facts") or ()
            )
        )

    async def _prefetch_exact_resolver(self, candidate: dict):
        candidate_scope, candidate_season, candidate_episode = (
            self._source_coordinates(candidate)
        )
        media_type = _candidate_media_type(candidate)
        requests = []
        for frozen in candidate.get("source_links") or ():
            if not isinstance(frozen, dict):
                continue
            parsed = classify_search_input(_text(frozen.get("url")))
            if parsed.kind != "link" or parsed.link is None:
                continue
            link = parsed.link
            signature = self._exact_link_signature(link)
            frozen_ids = (
                frozen.get("external_ids")
                if isinstance(frozen.get("external_ids"), dict)
                else {}
            )
            expected_ids = tuple(sorted(
                (_text(key), _text(value))
                for key, value in frozen_ids.items()
                if _text(key) and _text(value)
            ))
            identity = json.dumps({
                "request": {
                    "provider": signature[0],
                    "media_type": signature[1],
                    "entity_id": signature[2],
                    "scope": signature[3],
                    "url": signature[4],
                },
                "expected_fact_id": _text(frozen.get("fact_id")).split(
                    "@occurrence:",
                    1,
                )[0],
                "expected_ids": expected_ids,
            }, ensure_ascii=False, sort_keys=True)
            scope = _text(frozen.get("role") or candidate_scope).casefold()
            season_number = (
                frozen.get("season_number")
                or frozen.get("proposed_season_number")
                or candidate_season
            )
            episode_number = (
                frozen.get("episode_number")
                or frozen.get("proposed_episode_number")
                or candidate_episode
            )
            requests.append((
                signature,
                asyncio.create_task(self._run_source_request(
                    provider=signature[0],
                    purpose="anchor",
                    media_type=signature[1] or media_type,
                    identity=identity,
                    scope=scope,
                    season_number=season_number,
                    episode_number=episode_number,
                    fetch=lambda link=link: asyncio.to_thread(
                        self.exact_link_resolver,
                        link,
                    ),
                    cacheable=lambda value, frozen=frozen: (
                        self._direct_matches_frozen(frozen, value)
                    ),
                )),
            ))

        results = await asyncio.gather(
            *(task for _signature, task in requests),
            return_exceptions=True,
        )
        collected = {}
        for (signature, _task), result in zip(requests, results):
            collected.setdefault(signature, []).append(result)
        raw_by_link = MappingProxyType({
            signature: tuple(values)
            for signature, values in collected.items()
        })
        offsets = {}

        def resolve(link):
            signature = self._exact_link_signature(link)
            values = raw_by_link.get(signature, ())
            offset = offsets.get(signature, 0)
            if offset >= len(values):
                raise DirectLinkError("direct_link_prefetch_missing")
            offsets[signature] = offset + 1
            value = values[offset]
            if isinstance(value, BaseException):
                raise value
            return deepcopy(value)

        return resolve

    def bind_runtime(self, runtime):
        self.runtime = runtime

    async def _hydrate_selected_candidate(
        self,
        candidate: dict,
        *,
        metadata_id: str,
        raw_query: str,
        require_anchor: bool,
    ) -> dict:
        preview = candidate
        candidate = structural_candidate(preview)
        # The same inventory can be previewed with different translated titles and posters.
        identity = (candidate.get("media_metadata") or {}).get("identity") or {}
        key = cache_key({
            "version": 3, "config": self.config,
            "links": candidate.get("source_links"),
            "anchor": candidate.get("anchor_fact_id"),
            "identity": {
                name: value for name, value in identity.items()
                if name not in {"chinese_title", "aliases", "field_sources", "poster_url", "poster_source"}
            },
            "scope": candidate.get("intended_scope"),
            "season": candidate.get("requested_season_number"),
            "episode": candidate.get("requested_episode_number"),
            "require_anchor": require_anchor,
        })
        cached = self.content_cache.get("hydrated", key)
        if cached is not None:
            self._log_measurement("search.content_cache.hit", search_session_id=metadata_id,
                                  cache_kind="hydrated")
            result = rebind_metadata(cached, metadata_id)
        else:
            result = await self._hydrate_uncached_candidate(
                candidate, metadata_id=metadata_id, raw_query=raw_query,
                require_anchor=require_anchor,
            )
            ttl = self._inventory_cache_ttl(result)
            result["_inventory_expires_at"] = self.content_cache.now() + ttl
            self.content_cache.put("hydrated", key, result, ttl)
        # A cached inventory may have been built when Douban was unavailable.
        # Resolve the title separately, including on inventory cache hits.
        result = await self._confirm_chinese_title(
            result, candidate, metadata_id=metadata_id,
        )
        retain_candidate_presentation(preview, result)
        self._retain_editions(result, ((candidate.get("media_metadata") or {}).get("evidence") or {}))
        return result

    @staticmethod
    def _retain_editions(candidate, source):
        contract = candidate.get("media_metadata")
        if isinstance(contract, dict) and isinstance(source, dict) and source.get("edition_options"):
            evidence = contract.setdefault("evidence", {})
            evidence["edition_options"] = merge_edition_options(
                evidence.get("edition_options"), source["edition_options"],
            )

    @staticmethod
    def _inventory_cache_ttl(candidate):
        contract = candidate.get("media_metadata") or {}
        inventory = series_inventory(contract)
        return 86400 if inventory.seasons and all(
            inventory.state_by_season.get(season) == "completed" for season in inventory.seasons
        ) else 900

    def _inventory_cache_expiry(self, candidate):
        expiry = self.content_cache.now() + self._inventory_cache_ttl(candidate)
        source_expiry = candidate.get("_inventory_expires_at")
        return min(expiry, float(source_expiry)) if source_expiry is not None else expiry

    async def _hydrate_uncached_candidate(
        self, candidate: dict, *, metadata_id: str, raw_query: str, require_anchor: bool,
    ) -> dict:
        self._measurement_session_id.set(metadata_id)
        started_at = time.monotonic()
        try:
            anchor_resolver = await self._prefetch_exact_resolver(candidate)
            hydrated = await asyncio.to_thread(
                hydrate_frozen_candidate_anchor,
                candidate,
                metadata_id=metadata_id,
                raw_query=raw_query,
                require_anchor=require_anchor,
                resolver=anchor_resolver,
            )
            needs_scope_enrichment = (
                needs_authoritative_scope_enrichment(hydrated)
            )
            needs_entry_enrichment = needs_anime_entry_enrichment(hydrated)
            if (
                hydrated.get("metadata_hydrated")
                and not needs_scope_enrichment
                and not needs_entry_enrichment
            ):
                self._log_measurement(
                    "search.hydration.completed",
                    search_session_id=metadata_id,
                    duration_ms=round((time.monotonic() - started_at) * 1000),
                    frozen_link_count=len(candidate.get("source_links") or ()),
                    anchor_required=bool(require_anchor),
                    metadata_hydrated=True,
                    enrichment_needed=False,
                )
                return hydrated
            try:
                if self._uses_default_selected_candidate_supplementer:
                    enrichment_purpose = (
                        "confirmation"
                        if needs_scope_enrichment and needs_entry_enrichment
                        else "authoritative_scope"
                        if needs_scope_enrichment
                        else "anime_entry"
                    )
                    enriched = await self._supplement_selected_candidate(
                        hydrated,
                        raw_query,
                        purpose=enrichment_purpose,
                    )
                else:
                    enriched = await self.selected_candidate_supplementer(
                        hydrated,
                        raw_query,
                    )
            except Exception as exc:
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "search_supplement status=failed "
                        "purpose=confirmation "
                        f"error={type(exc).__name__}"
                    )
                raise CandidateHydrationError(
                    "metadata_incomplete",
                    (
                        "verified_scope"
                        if needs_scope_enrichment
                        else "anime_entry",
                    ),
                ) from exc
            strict_resolver = await self._prefetch_exact_resolver(enriched)
            result = await asyncio.to_thread(
                hydrate_frozen_candidate,
                enriched,
                metadata_id=metadata_id,
                raw_query=raw_query,
                require_anchor=require_anchor,
                resolver=strict_resolver,
            )
            self._log_measurement(
                "search.hydration.completed",
                search_session_id=metadata_id,
                duration_ms=round((time.monotonic() - started_at) * 1000),
                frozen_link_count=len(candidate.get("source_links") or ()),
                anchor_required=bool(require_anchor),
                metadata_hydrated=bool(result.get("metadata_hydrated")),
                enrichment_needed=True,
            )
            return result
        except CandidateHydrationError as exc:
            self._log_measurement(
                "search.hydration.failed",
                search_session_id=metadata_id,
                status="failed",
                duration_ms=round((time.monotonic() - started_at) * 1000),
                error_code=exc.code,
            )
            raise
        except Exception as exc:
            self._log_measurement(
                "search.hydration.failed",
                search_session_id=metadata_id,
                status="failed",
                duration_ms=round((time.monotonic() - started_at) * 1000),
                error_code=type(exc).__name__,
            )
            raise

    @staticmethod
    def _log_completed_once(
        plan_id: str,
        stored: dict | None,
        *,
        terminal_status: str,
        **fields,
    ) -> None:
        if isinstance(stored, dict) and stored.get(
            "search_completed_logged"
        ):
            return
        log_search_event(
            runtime_context.logger,
            "search.completed",
            search_session_id=plan_id,
            terminal_status=terminal_status,
            **fields,
        )
        if isinstance(stored, dict):
            stored["search_completed_logged"] = True

    async def metadata_capability(self, request: dict) -> dict:
        method = str(request.get("method") or "")
        if method == "continuation_status":
            payload = request.get("payload") or {}
            return {"available": self._continuation_snapshot(payload) is not None}
        if method not in {"resolve_metadata", "confirm_metadata"}:
            raise FeatureError(
                "method_not_allowed",
                "media.search method is not allowed",
            )
        payload = request.get("payload") or {}
        resolution_id = ""
        candidate_ref = ""
        if method == "confirm_metadata":
            resolution_id = _text(payload.get("resolution_id"))
            candidate_ref = _text(payload.get("candidate_ref"))
            if not resolution_id:
                return {
                    "status": "unresolved",
                    "reason_code": "resolution_id_required",
                }
            resolution_state, frozen = self.metadata_resolution_store.load(
                resolution_id
            )
            if resolution_state != "found" or frozen is None:
                return {
                    "status": "unresolved",
                    "reason_code": (
                        "resolution_expired"
                        if resolution_state == "expired"
                        else "resolution_not_found"
                    ),
                }
            selected_ref = _text(frozen.get("selected_candidate_ref"))
            cached_result = frozen.get("result")
            if isinstance(cached_result, dict):
                if selected_ref != candidate_ref:
                    return {
                        "status": "unresolved",
                        "reason_code": "resolution_already_confirmed",
                    }
                return deepcopy(cached_result)
            raw_query = _text(frozen.get("query"))
            probe = deepcopy(frozen.get("probe") or {})
            plan = deepcopy(frozen.get("plan") or {})
            plan_id = resolution_id
        else:
            raw_query = " ".join(str(payload.get("query") or "").split())
            if not raw_query:
                raise FeatureError("invalid_query", "metadata query is required")
            probe = (
                payload.get("probe")
                if isinstance(payload.get("probe"), dict)
                else {}
            )
            plan_id = f"cap-{uuid.uuid4().hex[:10]}"
        if probe and runtime_context.logger:
            runtime_context.logger.info(
                "metadata_probe "
                f"content_shape={str(probe.get('content_shape') or 'unknown')} "
                f"seasons={len(probe.get('observed_seasons') or [])} "
                f"episodes={len(probe.get('observed_episodes') or [])} "
                f"videos={str(probe.get('video_count') or 0)}"
            )
        if method == "resolve_metadata":
            try:
                plan = await self.plan_builder(raw_query, plan_id)
            except SearchPlanningError as exc:
                raise FeatureError(
                    "metadata_unresolved",
                    f"metadata resolution failed: {exc.code}",
                ) from exc
        all_candidates = [
            item
            for item in plan.get("candidates") or []
            if item.get("selectable") is not False
        ]
        candidates = list(all_candidates)
        probe_media_type = _probe_media_type(probe)
        if probe_media_type:
            unconstrained_count = len(candidates)
            candidates = [
                item
                for item in candidates
                if _candidate_media_type(item) == probe_media_type
            ]
            if runtime_context.logger:
                runtime_context.logger.info(
                    "metadata_probe_constraint "
                    f"media_type={probe_media_type} "
                    f"before={unconstrained_count} "
                    f"after={len(candidates)}"
                )
        if not candidates:
            return {
                "status": "unresolved",
                "reason_code": (
                    "media_type_mismatch"
                    if probe_media_type and all_candidates
                    else "no_candidate"
                ),
            }
        if method == "confirm_metadata":
            candidates = [
                item
                for item in candidates
                if _metadata_candidate_ref(item) == candidate_ref
            ]
            if len(candidates) != 1:
                return {
                    "status": "unresolved",
                    "reason_code": "invalid_candidate_ref",
                }
        elif len(candidates) != 1:
            frozen_candidates = deepcopy(candidates[:5])
            previews = [
                preview
                for item in frozen_candidates
                if (preview := _metadata_candidate_preview(item))["ref"]
            ]
            if not previews:
                return {
                    "status": "unresolved",
                    "reason_code": "candidate_ref_missing",
                }
            frozen_plan = deepcopy(plan)
            frozen_plan["candidates"] = frozen_candidates
            self.metadata_resolution_store.save(plan_id, {
                "query": raw_query,
                "probe": deepcopy(probe),
                "plan": frozen_plan,
            })
            return {
                "status": "confirmation_required",
                "resolution_id": plan_id,
                "query": raw_query,
                "probe": deepcopy(probe),
                "candidates": previews,
            }
        selected = deepcopy(candidates[0])
        if selected.get("links_frozen"):
            try:
                selected = await self._hydrate_selected_candidate(
                    selected,
                    metadata_id=plan_id,
                    raw_query=raw_query,
                    require_anchor=plan.get("entry_kind") == "link",
                )
            except CandidateHydrationError as exc:
                details = ",".join(exc.details)
                suffix = f":{details}" if details else ""
                raise FeatureError(
                    "metadata_unresolved",
                    f"exact metadata hydration failed: {exc.code}{suffix}",
                ) from exc
        selected_plan = {
            "plan_id": plan_id,
            "media_metadata": deepcopy(selected.get("media_metadata") or {}),
            "prowlarr_queries": list(selected.get("prowlarr_queries") or []),
        }
        contract = selected_plan["media_metadata"]
        placement = contract.get("placement") or {}
        if placement.get("mapping_kind") == "temporary_related_special":
            prefix = (
                "animated"
                if str(placement.get("category_kind") or "").startswith("animated_")
                else "live_action"
            )
            placement.update({
                "library_type": "movie",
                "category_kind": f"{prefix}_movie",
                "season_number": None,
                "episode_number": None,
                "mapping_kind": "standalone",
                "mapping_source": "noninteractive_standalone",
                "tvdb_episode_id": "",
            })
            contract["items"] = []
        elif placement.get("library_type") == "series":
            has_inventory_probe = bool(
                (probe or {}).get("observed_episodes")
                or (probe or {}).get("observed_seasons")
            )
            if has_inventory_probe:
                try:
                    contract = apply_inventory_probe_scope(contract, probe)
                except SeriesScopeError as exc:
                    reason = str(exc).split(None, 1)[0]
                    return {
                        "status": "unresolved",
                        "reason_code": reason,
                        "detail": str(exc),
                    }
                selected_plan["media_metadata"] = contract
            else:
                decision = ((contract.get("evidence") or {}).get("decision") or {})
                scope = str(decision.get("scope") or "movie_or_series")
                season_number = decision.get("season_number")
                episode_number = decision.get("episode_number")
                if scope == "episode":
                    contract = apply_series_scope(
                        contract,
                        "episode",
                        season_number=season_number,
                        episode_number=episode_number,
                    )
                elif scope == "season":
                    contract = apply_series_scope(
                        contract,
                        "season",
                        season_number=season_number,
                    )
                elif scope == "whole_series":
                    contract = apply_series_scope(
                        contract,
                        "whole_series",
                    )
                else:
                    return {
                        "status": "unresolved",
                        "reason_code": "scope_unresolved",
                    }
                selected_plan["media_metadata"] = contract
        try:
            private_contract = confirm_media_metadata(selected_plan)
        except ValueError as exc:
            raise FeatureError(
                "metadata_unresolved",
                "resolved metadata did not pass the canonical contract: "
                f"{exc}",
            ) from exc
        projection_candidate = deepcopy(selected)
        projection_candidate["media_metadata"] = private_contract
        try:
            contract = project_confirmed_media_metadata_v2(
                projection_candidate,
                requested_scope=_v2_scope_from_private_contract(
                    private_contract
                ),
            )
        except ValueError as exc:
            raise FeatureError(
                "metadata_unresolved",
                f"minimal media identity could not be frozen: {exc}",
            ) from exc
        result = {
            "status": "resolved",
            "media_metadata": contract,
            "presentation": build_identity_presentation(private_contract, selected),
            # Caption needs the original language to choose its priority policy.
            # Keep enrichment outside the frozen minimal v2 naming identity.
            "subtitle_context": build_subtitle_context(private_contract, selected),
        }
        # A season/series scope alone also covers missing or non-unique episodes.
        # Return the actual reconciled subset for read-only library consumers.
        if probe.get("observed_episodes") and contract["identity"]["media_type"] == "series":
            result["matched_episodes"] = [
                [int(item["season_number"]), int(item["episode_number"])]
                for item in private_contract["items"]
            ]
        if method == "confirm_metadata":
            self.metadata_resolution_store.cache_result(
                resolution_id,
                candidate_ref,
                result,
            )
        return result

    async def command(self, request: dict) -> dict:
        command = str(request.get("command") or "")
        if command in {"search", "s"} and request.get("resume_operation_id"):
            return self._start_series_continuation(request)
        if command == "pr":
            return self.raw_search.command(request)
        if command == "search_config":
            owner = self._owner_key(request)
            if owner in self.awaiting_queries or owner in self.raw_search.awaiting_queries or any(
                item.get("owner") == owner for item in self.plans.values()
            ):
                return self._closed(
                    "请先完成或退出当前搜索。"
                )
            return retired_config_reply()
        if command not in {"search", "s"}:
            raise FeatureError("not_found", f"unknown search command: {command}")
        raw_query = " ".join(str(item) for item in request.get("args") or []).strip()
        if not raw_query:
            owner = self._owner_key(request)
            self.awaiting_queries.add(owner)
            operation = self._new_operation(
                request,
                state="awaiting_input",
                stage="query_input",
                status_text=_QUERY_PROMPT,
                control="exit",
                kind="search",
            )
            return {
                "actions": [{
                    "kind": "send_message",
                    "text": _QUERY_PROMPT,
                    "data": {"keyboard": [[{
                        "text": "退出",
                        "callback_data": "search:exit",
                    }]]},
                }],
                "session": {"state": "open"},
                "operation": operation,
            }
        if contains_url(raw_query):
            search_session_id = uuid.uuid4().hex[:10]
            bind_search_log_context(
                search_session_id,
                chat_id=request.get("chat_id"),
                user_id=request.get("user_id"),
                update_id=request.get("update_id"),
            )
            log_search_event(
                runtime_context.logger,
                "search.command_url_rejected",
                search_session_id=search_session_id,
                chat_id=request.get("chat_id"),
                user_id=request.get("user_id"),
            )
            log_search_event(
                runtime_context.logger,
                "search.completed",
                search_session_id=search_session_id,
                terminal_status="invalid_link",
            )
            return self._closed(
                "/s 只接受片名。链接请直接发送。"
            )
        return self._start_plan_task(raw_query, request)

    async def message(self, request: dict) -> dict:
        key = self._owner_key(request)
        if key in self.raw_search.awaiting_queries:
            return self.raw_search.start(
                str(request.get("text") or "").strip(), request, reuse_owner=True
            )
        if key in self.awaiting_scope_inputs:
            return self._handle_scope_input(request, key)
        if key not in self.awaiting_queries:
            raw_query = str(request.get("text") or "").strip()
            parsed = classify_search_input(raw_query)
            if parsed.kind in {"link", "resolvable_link", "invalid_link"}:
                return self._start_plan_task(raw_query, request)
            return {
                "actions": [{"kind": "send_message", "text": "搜索已结束，用 /s 重搜。"}],
                "session": {"state": "close"},
            }
        self.awaiting_queries.discard(key)
        raw_query = str(request.get("text") or "").strip()
        if contains_url(raw_query):
            return self._closed(
                "/s 只接受片名。链接请直接发送。"
            )
        return self._start_plan_task(
            raw_query, request, reuse_owner=True
        )

    async def callback(self, request: dict) -> dict:
        payload = str(request.get("payload") or "")
        if payload.startswith("config:"):
            return retired_config_reply()
        if payload == "exit":
            return self._exit_owner_operation(request)
        parts = payload.split(":")
        if len(parts) < 2:
            raise FeatureError("invalid_callback", "search callback is invalid")
        action, plan_id = parts[:2]
        stored = self.plans.get(plan_id)
        if not stored or stored["owner"] != self._owner_key(request):
            # The Host may retry after losing the terminal callback response.
            operation = self._operation_for_owner(self._owner_key(request))
            if (
                action == "cancel" and not stored and operation
                and operation.get("plan_id") == plan_id
                and operation.get("state") == "cancelled"
            ):
                return {"actions": [], "session": {"state": "close"},
                        "operation": self._operation_view(operation)}
            return self._closed("结果已过期，用 /s 重搜。")
        if action in {"release_confirm", "release_back"}:
            operation = self.operations[stored["operation_id"]]
            if operation.get("stage") != "release_confirmation" or operation.get("state") != "awaiting_input":
                return {"actions": [], "operation": self._operation_view(operation)}
            pending_id = stored.get("pending_release_id")
            if action == "release_confirm":
                if len(parts) != 3 or parts[2] != pending_id:
                    raise FeatureError("invalid_release", "confirmation does not match selected release")
                stored.pop("pending_release_id", None)
                stored["selection_frozen"] = False
                return self._start_submission_task(plan_id, stored, pending_id)
            stored.pop("pending_release_id", None)
            stored.pop("library_review", None)
            stored.pop("library_notice", None)
            stored["selection_frozen"] = False
            if stored.get("kind") == "raw":
                return self.raw_search.present(plan_id, stored)
            return self._show_release_page(plan_id, stored)
        if stored.get("kind") == "raw" and action != "cancel":
            return await self.raw_search.callback(action, plan_id, stored, parts[2:])
        if action == "edition":
            return self._edition_callback(plan_id, stored, payload)
        if action == "release_page":
            operation = self.operations[stored["operation_id"]]
            running = (
                operation.get("state") == "running" and operation.get("stage") == "prowlarr_search"
                and (operation.get("details") or {}).get("allow_running_callbacks") is True
            )
            selecting = operation.get("state") == "awaiting_input" and operation.get("stage") == "release_selection"
            if stored.get("selection_frozen") or not (running or selecting) or len(parts) != 3:
                return {"actions": [], "operation": self._operation_view(operation)}
            return self._show_release_page(plan_id, stored, parts[2], running=running)
        choice_stages = {
            "confirm": {"plan_confirmation", "candidate_selection", "prowlarr_recovery"},
            "scope": {"series_scope", "series_scope_number"},
            "reselect": {"series_scope"},
            "select": {"plan_confirmation", "candidate_selection"},
            "browse": {"plan_confirmation", "candidate_selection"},
            "candidate_page": {"plan_confirmation", "candidate_selection"},
            "reject": {"plan_confirmation", "candidate_selection"},
            "retry": {"candidate_recovery"},
            "clarify": {"clarification"},
            "placement": {"related_movie_placement"},
        }
        if action in choice_stages:
            operation = self.operations.get(stored.get("operation_id")) or {}
            if (
                operation.get("state") != "awaiting_input"
                or operation.get("stage") not in choice_stages[action]
            ):
                raise FeatureError("invalid_state", "search choice is no longer active")
        if action == "cancel":
            operation_id = stored.get("operation_id")
            terminal_status = (
                "source_unavailable"
                if stored.get("kind") == "planning_failure"
                else "cancelled"
            )
            self._log_completed_once(
                plan_id,
                stored,
                terminal_status=terminal_status,
            )
            stored["release_search_stopped"] = True
            self._cancel_release_tasks(stored)
            result = self._closed("已退出搜索。")
            if operation_id:
                # The stage determines which existing Host segment owns this edit.
                result["operation"] = self._advance_operation(
                    operation_id,
                    state="cancelled",
                    stage=self.operations[operation_id]["stage"],
                    status_text="已退出搜索。",
                    control="",
                )
            self._release_plan(plan_id)
            return result
        if action == "reject":
            operation_id = stored.get("operation_id")
            log_search_event(
                runtime_context.logger,
                "search.user_rejected",
                search_session_id=plan_id,
            )
            self._log_completed_once(
                plan_id,
                stored,
                terminal_status="user_rejected",
            )
            self._release_plan(plan_id)
            result = self._closed("已取消搜索。")
            if operation_id:
                result["operation"] = self._advance_operation(
                    operation_id,
                    state="cancelled",
                    stage="user_rejected",
                    status_text="已取消搜索。",
                    control="",
                )
            return result
        if action == "confirm":
            if (stored.get("candidates") and not stored.get("identity_segment_sealed")
                    and str(stored["candidates"][0].get("candidate_key") or "").startswith("legacy:")):
                candidate = stored["candidates"][0]
                evidence = (candidate.get("media_metadata") or {}).get("evidence") or {}
                if evidence.get("edition_options"):
                    self._retain_editions(stored["plan"], evidence)
                    stored["candidate_return"] = stored["plan"], 0, stored.get("selected_path", "")
            return self._start_release_search_task(plan_id, stored)
        if action == "clarify" and len(parts) == 3:
            return self._clarify_choice(plan_id, stored, parts[2], request)
        if action == "retry" and len(parts) == 2:
            stored_plan = stored.get("plan") or {}
            raw_query = str(stored_plan.get("raw_query") or "")
            raw_lock = stored_plan.get("locked_identity")
            locked_identity = (
                tuple(raw_lock)
                if isinstance(raw_lock, (list, tuple))
                and len(raw_lock) == 2
                else None
            )
            self._log_completed_once(
                plan_id,
                stored,
                terminal_status=(
                    "source_unavailable"
                    if stored.get("kind") == "planning_failure"
                    else "retry"
                ),
            )
            self._release_plan(plan_id)
            result = self._start_plan_task(
                raw_query,
                request,
                reuse_owner=True,
                locked_identity=locked_identity,
            )
            retry_action = (result.get("actions") or [{}])[0]
            retry_action["kind"] = "edit_message"
            return result
        if action == "browse" and len(parts) == 3:
            return self._browse_candidate(plan_id, stored, parts[2])
        if action == "candidate_page" and len(parts) == 3:
            return self._candidate_page(plan_id, stored, parts[2])
        if action == "reselect" and len(parts) == 2:
            return self._return_to_candidates(plan_id, stored)
        if action == "select" and len(parts) == 3:
            try:
                index = int(parts[2])
                if index < 0:
                    raise IndexError
                candidate = stored["candidates"][index]
            except (ValueError, IndexError):
                raise FeatureError("invalid_candidate", "selected candidate is invalid") from None
            if candidate.get("selectable") is not False:
                return self._start_candidate_selection(
                    plan_id, stored, parts[2], update_id=request.get("update_id"),
                )
            return await self._select_candidate(plan_id, stored, parts[2])
        if action == "scope" and len(parts) >= 3:
            return self._scope_callback(
                plan_id,
                stored,
                parts[2],
                request,
                *parts[3:],
            )
        if action == "placement" and len(parts) == 3:
            return self._placement_callback(plan_id, stored, parts[2])
        if action == "release" and len(parts) == 3:
            return await self._preview_release(plan_id, stored, parts[2])
        raise FeatureError("invalid_callback", "search callback action is invalid")

    def _start_plan_task(
        self,
        raw_query: str,
        request: dict,
        *,
        reuse_owner: bool = False,
        locked_identity: tuple[str, str] | None = None,
    ) -> dict:
        if self.runtime is None:
            raise FeatureError("not_ready", "search runtime is not ready")
        owner = self._owner_key(request)
        operation = self._operation_for_owner(owner) if reuse_owner else None
        if operation is None:
            operation_view = self._new_operation(
                request,
                state="running",
                stage="planning",
                status_text="正在查找作品…",
                control="cancel",
                kind="search",
            )
            operation = self.operations[operation_view["operation_id"]]
        else:
            operation_view = self._advance_operation(
                operation["operation_id"],
                state="running",
                stage="planning",
                status_text="正在查找作品…",
                control="cancel",
                details={},
            )
        plan_id = uuid.uuid4().hex[:10]
        parsed = classify_search_input(raw_query)
        bind_search_log_context(
            plan_id,
            chat_id=request.get("chat_id"),
            user_id=request.get("user_id"),
            operation_id=operation["operation_id"],
            update_id=request.get("update_id"),
        )
        log_search_event(
            runtime_context.logger,
            "search.input_classified",
            search_session_id=plan_id,
            chat_id=request.get("chat_id"),
            user_id=request.get("user_id"),
            input_kind=parsed.kind,
            reason=parsed.reason,
        )
        if parsed.kind in {"link", "resolvable_link", "invalid_link"}:
            log_search_event(
                runtime_context.logger,
                "search.direct_link_received",
                search_session_id=plan_id,
                input_kind=parsed.kind,
                url_count=len(parsed.urls),
            )
        task_id = f"search-plan-{operation['operation_id']}"
        operation["planning_started"] = False
        task = self.runtime.spawn(
            self._prepare_plan_task(
                raw_query,
                dict(request),
                plan_id,
                operation["operation_id"],
                locked_identity,
            ),
            task_id=task_id,
        )
        operation.update({"task": task, "task_id": task_id, "plan_id": plan_id})
        return {
            "actions": [{
                "kind": "send_message",
                "text": "正在查找作品…",
            }],
            "session": {"state": "close"},
            "operation": operation_view,
        }

    async def _prepare_plan_task(
        self,
        raw_query,
        request,
        plan_id,
        operation_id,
        locked_identity=None,
    ):
        operation = self.operations[operation_id]
        operation["planning_started"] = True
        if operation.get("state") in {"interrupted", "cancelled"}:
            return
        try:
            result = await self._prepare_plan(
                raw_query,
                request,
                plan_id=plan_id,
                operation_id=operation_id,
                locked_identity=locked_identity,
            )
            if operation.get("state") in {"cancelling", "cancelled", "interrupted"}:
                raise asyncio.CancelledError
            action = (result.get("actions") or [{}])[0]
            returned_operation = (
                result.get("operation")
                if isinstance(result.get("operation"), dict)
                else None
            )
            if returned_operation is not None:
                await self._report_operation(
                    operation_id,
                    state=str(
                        returned_operation.get("state") or "running"
                    ),
                    stage=str(
                        returned_operation.get("stage") or "planning"
                    ),
                    status_text=str(
                        action.get("text") or "核对片名和年份"
                    ),
                    control=str(
                        returned_operation.get("control") or ""
                    ),
                    details=returned_operation.get("details") or action.get("data") or {},
                )
                return
            if plan_id in self.plans:
                clarification = (
                    self.plans[plan_id].get("kind") == "clarification"
                )
                recovery = (
                    self.plans[plan_id].get("kind")
                    == "planning_failure"
                )
                candidate_selection = bool(
                    (self.plans[plan_id].get("plan") or {}).get(
                        "links_frozen"
                    )
                    and not (self.plans[plan_id].get("plan") or {}).get(
                        "auto_confirm"
                    )
                )
                await self._report_operation(
                    operation_id,
                    state="awaiting_input",
                    stage=(
                        "clarification"
                        if clarification
                        else "candidate_recovery"
                        if recovery
                        else "candidate_selection"
                        if candidate_selection
                        else "plan_confirmation"
                    ),
                    status_text=str(action.get("text") or "核对片名和年份"),
                    control="exit",
                    details=deepcopy(action.get("data") or {}),
                )
                stored = self.plans.get(plan_id)
                accepted = (
                    stored.get("initial_candidate_report_accepted")
                    if isinstance(stored, dict)
                    else None
                )
                if accepted is not None:
                    accepted.set()
            else:
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage="planning",
                    status_text=str(action.get("text") or "无法确认作品。请核对片名后重新搜索。"),
                    control="",
                )
        except asyncio.CancelledError:
            self._release_plan(plan_id)
            if operation.get("state") in {"interrupted", "cancelled"}:
                return
            await self._report_operation(
                operation_id,
                state="cancelled",
                stage="planning",
                status_text="已取消搜索。",
                control="",
            )
        except Exception as exc:
            error_code = str(
                getattr(exc, "code", "")
                or type(exc).__name__
            )
            log_search_event(
                runtime_context.logger,
                "search.background_task_failed",
                search_session_id=plan_id,
                level="warning",
                operation_id=operation_id,
                stage="planning",
                error_code=error_code,
                error_type=type(exc).__name__,
            )
            self._release_plan(plan_id)
            if (self.operations.get(operation_id) or {}).get(
                "_host_report_rejected"
            ):
                log_search_event(
                    runtime_context.logger,
                    "search.completed",
                    search_session_id=plan_id,
                    level="warning",
                    terminal_status="operation_rejected",
                )
                return
            try:
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage="planning",
                    status_text="暂时无法查找作品。请稍后再发送 /s。",
                    control="",
                )
            except Exception as report_exc:
                log_search_event(
                    runtime_context.logger,
                    "search.background_task_failed",
                    search_session_id=plan_id,
                    level="warning",
                    operation_id=operation_id,
                    stage="planning_finalization",
                    error_code=str(
                        getattr(report_exc, "code", "")
                        or type(report_exc).__name__
                    ),
                    error_type=type(report_exc).__name__,
                )

    def _offer_editions(self, plan_id, stored, *, before_scope=False):
        if stored.get("identity_segment_sealed") or "selected_edition" in stored:
            return None
        options = edition_choices(stored["plan"]["media_metadata"], before_scope=before_scope)
        if not options:
            return None
        stored.update(edition_options=options, edition_before_scope=before_scope)
        return self._show_editions(plan_id, stored)

    def _show_editions(self, plan_id, stored, *, page=0, changing=False):
        if changing and (enrichment := stored.get("_spec_enrichment")):
            enrichment.cancel()
        action = edition_menu(plan_id, stored, page=page, changing=changing)
        details = dict(action["data"])
        if not changing:
            details["identity_confirmed"] = True
        operation = self._advance_operation(
            stored["operation_id"], state="awaiting_input",
            stage="release_edition_selection" if changing else "edition_selection",
            status_text=action["text"], control="exit", details=details,
        )
        return {"actions": [action], "operation": operation}

    def _edition_callback(self, plan_id, stored, payload):
        operation = self.operations[stored["operation_id"]]
        stage = operation.get("stage")
        keyboard = (operation.get("details") or {}).get("keyboard") or []
        if (
            operation.get("state") != "awaiting_input"
            or stage not in {"edition_selection", "release_edition_selection", "release_selection"}
            or not any(button.get("callback_data") == f"search:{payload}" for row in keyboard for button in row)
        ):
            raise FeatureError("invalid_state", "edition choice is no longer active")
        value = payload.rsplit(":", 1)[-1]
        changing = stage != "edition_selection"
        if value == "change":
            return self._show_editions(plan_id, stored, changing=True)
        if value.startswith("p"):
            return self._show_editions(plan_id, stored, page=int(value[1:]), changing=changing)
        if value == "back":
            if changing:
                return self._show_release_page(plan_id, stored)
            stored.pop("edition_options", None)
            stored.pop("edition_before_scope", None)
            stored.pop("selected_edition", None)
            if scope_contract := stored.get("edition_scope_contract"):
                selected = stored["plan"]["media_metadata"]
                decision = (selected.get("evidence") or {}).get("decision") or {}
                stored["plan"]["media_metadata"] = scope_contract
                if (selected.get("retrieval") or {}).get("scope") in {"season", "episode"}:
                    return self._series_episode_scope_action(
                        plan_id, stored, int(decision["season_number"]),
                    )
                return self._series_scope_action(plan_id, stored)
            return self._return_to_candidates(plan_id, stored)

        options = stored["edition_options"]
        stored["selected_edition"] = {} if value in {"any", "all"} else {
            **options[int(value)], "alternatives": [option["tags"] for option in options],
        }
        if changing:
            stored.pop("release_page", None)
            stored["release_by_id"] = {}
            self._display_ranked_releases(stored, stored["_ranked_releases"])
            return self._show_release_page(plan_id, stored)
        if stored.get("edition_before_scope"):
            return self._series_scope_action(plan_id, stored)
        return self._start_release_search_task(plan_id, stored)

    def _start_release_search_task(self, plan_id: str, stored: dict) -> dict:
        if menu := self._offer_editions(plan_id, stored):
            return menu
        if stored.pop("edition_before_scope", False):
            # A narrower scope may have its own cut. Offer it on switch without
            # asking the user to repeat the choice they made for the whole show.
            options = edition_choices(stored["plan"]["media_metadata"])
            stored["edition_options"] = options
            if stored.get("selected_edition"):
                stored["selected_edition"]["alternatives"] = [option["tags"] for option in options]
        operation_id = stored["operation_id"]
        previous = self._operation_view(self.operations[operation_id])
        previous_phase = stored.pop("release_search_phase", None)
        sealed = bool(stored.get("identity_segment_sealed"))
        # Consume the choice before the worker can report or the Host can redraw.
        operation_view = self._advance_operation(
            operation_id,
            state="running",
            stage="prowlarr_search" if sealed else "identity_confirmation",
            status_text="正在重新搜索片源。" if sealed else "正在核对作品信息…",
            control="cancel",
            details=self._prowlarr_status_details(operation_id) | {"keyboard": []},
        )
        task_id = f"search-releases-{operation_id}"
        worker = self._release_search_task(plan_id, stored, operation_id)
        try:
            task = self.runtime.spawn(worker, task_id=task_id)
        except Exception as exc:
            worker.close()
            if previous_phase is not None:
                stored["release_search_phase"] = previous_phase
            restored = self._advance_operation(
                operation_id,
                state=previous["state"],
                stage=previous["stage"],
                status_text=previous["status_text"],
                control=previous["control"],
                details=previous["details"],
            )
            log_search_event(
                runtime_context.logger,
                "search.background_task_failed",
                search_session_id=plan_id,
                level="warning",
                operation_id=operation_id,
                stage="release_search_start",
                error_code=str(getattr(exc, "code", "") or type(exc).__name__),
                error_type=type(exc).__name__,
            )
            if previous["state"] != "awaiting_input":
                raise
            return {"actions": [], "operation": restored}
        self.operations[operation_id].update({"task": task, "task_id": task_id})
        return {
            "actions": [],
            "operation": operation_view,
        }

    async def _release_search_task(self, plan_id, stored, operation_id):
        try:
            result = await self._confirm_and_search(plan_id, stored)
            if stored.get("selection_frozen") or stored.get("release_search_stopped"):
                return
            stored["release_search_phase"] = "search_result_delivery"
            action = (result.get("actions") or [{}])[0]
            recovery_details = deepcopy(action.get("data") or {})
            if plan_id in self.plans and (stored.get("results") or stored.get("_ranked_releases")):
                await self._report_operation(
                    operation_id,
                    state="awaiting_input",
                    stage="release_selection",
                    status_text=str(action.get("text") or "请选择片源。"),
                    control="exit",
                    details=deepcopy(action.get("data") or {}),
                )
                self._log_completed_once(
                    plan_id, stored, terminal_status="success" if stored["results"] else "no_match",
                    release_result_count=len(stored["results"]),
                )
            elif (
                plan_id in self.plans
                and recovery_details.get("keyboard")
            ):
                await self._report_operation(
                    operation_id,
                    state="awaiting_input",
                    stage="prowlarr_recovery",
                    status_text=str(
                        action.get("text") or "片源搜索失败。"
                    ),
                    control="exit",
                    details=recovery_details,
                )
            else:
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage="prowlarr_search",
                    status_text=str(action.get("text") or "片源搜索失败。"),
                    control="",
                    details=self._prowlarr_status_details(operation_id),
                )
                self._log_completed_once(
                    plan_id, stored, terminal_status="no_match",
                    release_result_count=0,
                )
        except asyncio.CancelledError:
            if stored.get("selection_frozen") or stored.get("release_search_stopped"):
                return
            await self._finish_release_search(
                plan_id, stored, operation_id, cancelled=True,
            )
        except Exception as exc:
            log_search_event(
                runtime_context.logger,
                "search.background_task_failed",
                search_session_id=plan_id,
                level="warning",
                operation_id=operation_id,
                stage=stored.get("release_search_phase", "metadata_validation"),
                error_code=str(getattr(exc, "code", "") or type(exc).__name__),
                error_type=type(exc).__name__,
                exception=exc,
            )
            await self._finish_release_search(
                plan_id, stored, operation_id, exception=exc,
            )

    async def _finish_release_search(
        self, plan_id, stored, operation_id, *, cancelled=False, exception=None,
    ):
        sealed = bool(stored.get("identity_segment_sealed"))
        phase = stored.get("release_search_phase", "metadata_validation")
        error_code = (
            str(getattr(exception, "code", "") or type(exception).__name__)
            if exception is not None else ""
        )
        terminal_status = "cancelled" if cancelled else (
            "source_unavailable"
            if phase == "prowlarr_request" and not isinstance(exception, ValueError)
            else "internal_error"
        )
        report_status = "rejected"
        try:
            if not (self.operations.get(operation_id) or {}).get(
                "_host_report_rejected"
            ):
                await self._report_operation(
                    operation_id,
                    state="cancelled" if cancelled else "failed",
                    stage="prowlarr_search" if sealed else "identity_confirmation",
                    status_text=(
                        "已取消搜索。" if cancelled else
                        "片源搜索失败。请稍后再发送 /s。" if sealed else
                        "无法确认作品，请核对片名或链接。"
                    ),
                    control="",
                    details=self._prowlarr_status_details(operation_id) | {"keyboard": []},
                )
                report_status = "accepted"
        except Exception:
            # _report_operation records the report exception independently.
            report_status = "failed"
        finally:
            self._log_completed_once(
                plan_id, stored, terminal_status=terminal_status,
                stage=phase, error=error_code, report_status=report_status,
            )
            self._release_plan(plan_id)

    @staticmethod
    def _release_title(stored, fallback=""):
        contract = stored.get("private_confirmed_contract") or {}
        identity = contract.get("identity") or {}
        title = _text(identity.get("chinese_title") or identity.get("official_english_title")
                      or identity.get("english_title") or identity.get("canonical_latin_title"))
        if title and (year := _text(identity.get("year"))):
            title = f"{title} ({year})"
        return title or (stored.get("plan") or {}).get("raw_query") or fallback or "搜索结果"

    @staticmethod
    def _release_scope(stored):
        contract = stored.get("private_confirmed_contract") or {}
        if (contract.get("retrieval") or {}).get("media_type") == "series":
            return scope_label(contract, "series")
        return ""

    def _new_spec_enrichment(self, plan_id, stored):
        config = (self.config.get("search") or {}).get("prowlarr") or {}
        try:
            timeout = max(1.0, min(float(config.get("spec_timeout", 30)), 120.0))
        except (ValueError, TypeError):
            timeout = 30

        async def refresh():
            operation_id = stored["operation_id"]
            operation = self.operations.get(operation_id) or {}
            if self.plans.get(plan_id) is not stored or stored.get("selection_frozen"):
                return
            running = operation.get("stage") == "prowlarr_search" and operation.get("state") == "running"
            selecting = operation.get("stage") == "release_selection" and operation.get("state") == "awaiting_input"
            if not (running or selecting):
                return
            view = self._release_view(plan_id, stored, running=running)
            if running:
                stored["last_incremental_report"] = time.monotonic()
            try:
                await self._report_operation(
                    operation_id, state=operation["state"], stage=operation["stage"],
                    status_text=view["text"], control=operation["control"], details=view["data"],
                    optional_update=True,
                )
            except Exception as exc:
                log_search_event(runtime_context.logger, "search.background_task_failed",
                                 search_session_id=plan_id, level="warning", operation_id=operation_id,
                                 stage="release_specs", error_type=type(exc).__name__)

        return ReleaseEnrichment(TorrentMetadataReader(config), refresh, timeout=timeout, slots=self._spec_slots)

    def _release_view(self, plan_id, stored, *, requested="", fallback="", running=False):
        page = ReleasePage.from_versions(
            stored.get("results") or (), requested or stored.get("release_page", ""),
        )
        if requested in page.available:
            # Only a deliberate page choice pins the view during discovery.
            # A late 2160p result can otherwise take priority over 1080p.
            stored["release_page"] = page.key
        elif requested:
            page = ReleasePage.from_versions(stored.get("results") or (), stored.get("release_page", ""))
        title = self._release_title(stored, fallback)
        summary = dict(stored.get("indexer_summary") or {})
        stopped = not running and summary.get("final") is False
        if stopped:
            summary["final"] = True
        enrichment = stored.get("_spec_enrichment")
        if self.plans.get(plan_id) is stored and not stored.get("selection_frozen"):
            if enrichment is None:
                enrichment = stored["_spec_enrichment"] = self._new_spec_enrichment(plan_id, stored)
            enrichment.observe(page.rows)
        view = page.render(
            plan_id, title, summary,
            edition=(stored.get("selected_edition") or {}).get("label", ""),
            can_switch=not running and bool(stored.get("edition_options") and stored.get("_ranked_releases")),
            gate=stored.get("gate_report"),
            scope=self._release_scope(stored),
            file_specs=enrichment.completed if enrichment else None,
            pending=enrichment.pending if enrichment else (),
        )
        if running:
            view["data"]["allow_running_callbacks"] = True
        elif stopped:
            view["text"] += "\n已停止查询其他站点。"
        return view

    def _show_release_page(self, plan_id, stored, requested="", *, running=False):
        view = self._release_view(plan_id, stored, requested=requested, running=running)
        return {"actions": [], "operation": self._advance_operation(
            stored["operation_id"],
            state="running" if running else "awaiting_input",
            stage="prowlarr_search" if running else "release_selection",
            status_text=view["text"], control="cancel" if running else "exit",
            details=view["data"],
        )}

    async def _check_library(self, plan_id, stored, release_id):
        request = {
            "selected_path": stored["selected_path"],
            "media_metadata": deepcopy(stored["confirmed_contract"]),
            "operation_id": stored["operation_id"],
            "job_id": f"{plan_id}:release:{release_id}",
        }
        try:
            async with asyncio.timeout(12):
                result = await self.host.call_capability(
                    "media.rename", "preview_library", request, deadline=11,
                )
            if not result["root"].startswith(request["selected_path"].rstrip("/") + "/"):
                raise ValueError("library destination does not match the selection")
            if result["status"] in {"ambiguous", "unsupported", "unchecked"}:
                return {"root": result["root"]}, library_notice(result)
            if (result["status"] != "checked" or type(result["count"]) is not int or result["count"] < 0
                    or not re.fullmatch("[0-9a-f]{64}", result["signature"])
                    or len(result["examples"]) != min(3, result["count"])):
                raise ValueError("invalid library preview")
            return {"root": result["root"], "signature": result["signature"]}, library_notice(result)
        except Exception as exc:
            if getattr(exc, "code", "") in {"capability_unavailable", "method_not_allowed"}:
                return {}, "未核对 115 媒体库，请在 /plugin 启用或更新整理模块。"
            return {}, library_notice({"status": "unchecked"})

    async def _preview_release(self, plan_id, stored, release_id):
        operation = self.operations[stored["operation_id"]]
        if stored.get("selection_frozen"):
            return {"actions": [], "operation": self._operation_view(operation)}
        if operation.get("stage") not in {"release_selection", "prowlarr_search", "raw_destination"}:
            raise FeatureError("invalid_state", "release selection is no longer active")
        item = (stored.get("release_by_id") or {}).get(release_id)
        if item is None:
            raise FeatureError("invalid_release", "selected release is invalid")
        if stored.get("kind") != "raw":
            stored["release_page"] = release_page_key(item)
        stored.update(pending_release_id=release_id, selection_frozen=True, release_search_stopped=True)
        self._cancel_release_tasks(stored)
        if stored.get("kind") != "raw" and stored.get("confirmed_contract"):
            review, notice = await self._check_library(plan_id, stored, release_id)
            if (self.plans.get(plan_id) is not stored or stored.get("pending_release_id") != release_id
                    or operation.get("state") not in {"running", "awaiting_input"}):
                return {"actions": [], "operation": self._operation_view(operation)}
            stored.update(library_review=review, library_notice=notice)
        enrichment = stored.get("_spec_enrichment")
        preview = release_confirmation(plan_id, release_id, item, stored.get("selected_path") or "",
                                       notice=stored.get("library_notice", ""),
                                       file_specs=enrichment.completed.get(release_id) if enrichment else None)
        return {"actions": [], "operation": self._advance_operation(
            stored["operation_id"], state="awaiting_input", stage="release_confirmation",
            status_text=preview["text"], control="exit", details=preview["data"],
        )}

    def _start_submission_task(self, plan_id, stored, release_id):
        operation_id = stored["operation_id"]
        if stored.get("selection_frozen"):
            return {
                "actions": [],
                "operation": self._operation_view(self.operations[operation_id]),
            }
        release_id = str(release_id or "")
        release_by_id = stored.get("release_by_id") or {}
        if release_id not in release_by_id:
            raise FeatureError(
                "invalid_release",
                "selected release is invalid",
            )
        stored["selection_frozen"] = True
        stored["selected_release_id"] = release_id
        stored["submission_task_started"] = False
        self._cancel_release_tasks(stored)
        operation_view = self._advance_operation(
            operation_id,
            state="running",
            stage="resolving_release",
            status_text="正在获取下载链接。",
            control="cancel",
            details={},
        )
        # The previous, failed release may still be finishing its Host report.
        task_id = f"search-submit-{operation_id}-{release_id}"
        worker = self._submission_task(plan_id, stored, release_id, operation_id)
        try:
            task = self.runtime.spawn(worker, task_id=task_id)
        except Exception as exc:
            worker.close()
            stored.pop("selected_release_id", None)
            stored["pending_release_id"] = release_id
            enrichment = stored.get("_spec_enrichment")
            preview = release_confirmation(
                plan_id, release_id, release_by_id[release_id], stored.get("selected_path") or "",
                notice="\n".join(filter(None, (stored.get("library_notice"), "未提交下载，请重试或返回结果。"))),
                file_specs=enrichment.completed.get(release_id) if enrichment else None,
            )
            restored = self._advance_operation(
                operation_id, state="awaiting_input", stage="release_confirmation",
                status_text=preview["text"], control="exit", details=preview["data"],
            )
            log_search_event(
                runtime_context.logger, "search.background_task_failed",
                search_session_id=plan_id, level="warning", operation_id=operation_id,
                stage="resolving_release", error_type=type(exc).__name__,
            )
            return {"actions": [], "operation": restored}
        self.operations[operation_id].update({"task": task, "task_id": task_id})
        return {
            "actions": [{
                "kind": "edit_message",
                "text": operation_view["status_text"],
            }],
            "operation": operation_view,
        }

    def _cancel_release_tasks(self, stored: dict):
        if enrichment := stored.get("_spec_enrichment"):
            enrichment.cancel()
        operation = self.operations.get(stored.get("operation_id")) or {}
        search_task = operation.get("task")
        if (
            search_task is not None
            and hasattr(search_task, "cancel")
            and not search_task.done()
        ):
            search_task.cancel()
        for task in stored.get("indexer_tasks") or ():
            if hasattr(task, "cancel") and not task.done():
                task.cancel()
        for field in ("wave_launcher_task", "incremental_report_task"):
            task = stored.get(field)
            if (
                task is not None
                and hasattr(task, "cancel")
                and not task.done()
            ):
                task.cancel()

    async def _submission_task(self, plan_id, stored, release_id, operation_id):
        if self.operations[operation_id].get("state") in {"cancelled", "interrupted"}:
            return
        stored["submission_task_started"] = True
        try:
            result = await self._submit_release(
                plan_id, stored, release_id, operation_id
            )
            if result.get("release_resolution_recovered"):
                action = (result.get("actions") or [{}])[0]
                await self._report_operation(
                    operation_id,
                    state="awaiting_input",
                    stage="release_selection",
                    status_text=str(
                        action.get("text") or "请改选其他片源。"
                    ),
                    control="exit",
                    details=deepcopy(action.get("data") or {}),
                )
                return
            if self.operations[operation_id]["state"] != "handed_off":
                action = (result.get("actions") or [{}])[0]
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage="resolving_release",
                    status_text=str(action.get("text") or "片源提交失败。"),
                    control="",
                )
        except asyncio.CancelledError:
            # A replacement can be selected while Host is still acknowledging
            # the refreshed list. Cancelling the old worker must not end it.
            if (stored.get("selected_release_id") != release_id
                    or self.operations[operation_id]["state"] in {"cancelled", "interrupted"}):
                return
            self._log_completed_once(
                plan_id,
                stored,
                terminal_status="cancelled",
            )
            self._release_plan(plan_id)
            await self._report_operation(
                operation_id,
                state="cancelled",
                stage="resolving_release",
                status_text="已取消下载提交。",
                control="",
            )
        except Exception as exc:
            error_code = str(
                getattr(exc, "code", "")
                or type(exc).__name__
            )
            log_search_event(
                runtime_context.logger,
                "search.background_task_failed",
                search_session_id=plan_id,
                level="warning",
                operation_id=operation_id,
                stage="resolving_release",
                error_code=error_code,
                error_type=type(exc).__name__,
            )
            self._log_completed_once(
                plan_id,
                stored,
                terminal_status="source_unavailable",
                error=error_code,
            )
            self._release_plan(plan_id)
            if (
                not (self.operations.get(operation_id) or {}).get(
                    "_host_report_rejected"
                )
                and self.operations[operation_id]["state"] != "failed"
            ):
                try:
                    await self._report_operation(
                        operation_id,
                        state="failed",
                        stage="resolving_release",
                        status_text=(
                            "提交结果未知，请先查看 115 离线任务。"
                        ),
                        control="",
                    )
                except Exception:
                    pass

    async def _prepare_plan(
        self,
        raw_query: str,
        request: dict,
        *,
        plan_id: str,
        operation_id: str,
        locked_identity: tuple[str, str] | None = None,
    ) -> dict:
        if not raw_query:
            return self._closed("请在 /s 后输入片名，例如 /s 星际穿越 2014。")
        self._measurement_session_id.set(plan_id)
        discovery_started_at = time.monotonic()
        input_kind = classify_search_input(raw_query).kind
        try:
            if locked_identity:
                plan = await self.plan_builder(
                    raw_query,
                    plan_id,
                    locked_identity=locked_identity,
                )
            else:
                plan = await self.plan_builder(raw_query, plan_id)
        except SearchPlanningError as exc:
            code = getattr(exc, "code", str(exc))
            self._log_measurement(
                "search.discovery.failed",
                search_session_id=plan_id,
                status="failed",
                duration_ms=max(
                    0,
                    round((time.monotonic() - discovery_started_at) * 1000),
                ),
                entry_kind=input_kind,
                query_chars=len(str(raw_query or "")),
                error_code=code,
            )
            reason_codes = tuple(
                getattr(exc, "reason_codes", ()) or ()
            )
            log_search_event(
                runtime_context.logger,
                "search.planning_failed",
                search_session_id=plan_id,
                level="warning",
                error_code=code,
                reason_codes=list(reason_codes),
                query_chars=len(str(raw_query or "")),
            )
            message = _PLANNING_ERROR_MESSAGES.get(
                code,
                "无法确认作品。请核对片名和年份，或直接发送作品链接。",
            )
            recoverable_codes = {
                "source_failure",
                "source_rate_limited",
                "source_fact_conflict",
                "candidate_binding_failed",
                "fixed_link_read_failed",
                "metadata_conflict",
                "metadata_incomplete",
            }
            if code in recoverable_codes:
                self.plans[plan_id] = {
                    "kind": "planning_failure",
                    "owner": self._owner_key(request),
                    "created_at": time.time(),
                    "plan": {
                        "plan_id": plan_id,
                        "raw_query": raw_query,
                        "locked_identity": locked_identity,
                    },
                    "candidates": (),
                    "selected_path": "",
                    "results": [],
                    "operation_id": operation_id,
                }
                return {
                    "actions": [{
                        "kind": "send_message",
                        "text": message,
                        "data": {"keyboard": [[{
                        "text": "重试",
                        "callback_data": f"search:retry:{plan_id}",
                    }], [{
                        "text": "退出",
                        "callback_data": f"search:cancel:{plan_id}",
                    }]]},
                    }],
                    "session": {"state": "close"},
                }
            log_search_event(
                runtime_context.logger,
                "search.completed",
                search_session_id=plan_id,
                level="warning",
                terminal_status=(
                    "invalid_link"
                    if "link" in code
                    else "no_match"
                ),
                code=code,
            )
            return self._closed(message)
        except Exception as exc:
            self._log_measurement(
                "search.discovery.failed",
                search_session_id=plan_id,
                status="failed",
                duration_ms=max(
                    0,
                    round((time.monotonic() - discovery_started_at) * 1000),
                ),
                entry_kind=input_kind,
                query_chars=len(str(raw_query or "")),
                error_code=type(exc).__name__,
            )
            log_search_event(
                runtime_context.logger,
                "search.completed",
                search_session_id=plan_id,
                level="error",
                terminal_status="internal_error",
                error=type(exc).__name__,
            )
            return self._closed("暂时无法查找作品。请稍后再发送 /s。")
        discovery_summary = (
            plan.get("discovery_summary")
            if isinstance(plan.get("discovery_summary"), dict)
            else {}
        )
        discovered_candidates = plan.get("candidates")
        self._log_measurement(
            "search.discovery.completed",
            search_session_id=plan_id,
            duration_ms=max(
                0,
                round((time.monotonic() - discovery_started_at) * 1000),
            ),
            entry_kind=input_kind,
            query_chars=len(str(raw_query or "")),
            candidate_count=(
                len(discovered_candidates)
                if isinstance(discovered_candidates, list)
                and discovered_candidates
                else 1
            ),
            exact_count=int(discovery_summary.get("exact_count") or 0),
            relation_count=int(discovery_summary.get("relation_count") or 0),
        )
        clarification = (
            plan.get("clarification")
            if isinstance(plan.get("clarification"), dict)
            else None
        )
        if (
            plan.get("status") == "needs_clarification"
            and clarification is not None
        ):
            options = []
            for item in (clarification.get("options") or [])[:6]:
                if not (
                    isinstance(item, dict)
                    and str(item.get("label") or "").strip()
                    and str(item.get("query") or "").strip()
                ):
                    continue
                option = {
                    "label": " ".join(
                        str(item.get("label") or "").split()
                    ),
                    "query": " ".join(
                        str(item.get("query") or "").split()
                    ),
                    "media_type": str(
                        item.get("media_type") or ""
                    ).strip(),
                    "year": str(item.get("year") or "").strip(),
                }
                raw_lock = item.get("locked_identity")
                if (
                    isinstance(raw_lock, dict)
                    and str(raw_lock.get("key") or "").strip()
                    in {"tvdb", "douban_subject", "wikipedia"}
                    and str(raw_lock.get("value") or "").strip()
                ):
                    option["locked_identity"] = (
                        str(raw_lock["key"]).strip(),
                        str(raw_lock["value"]).strip(),
                    )
                options.append(option)
            if not options:
                return self._closed(
                    "无法确认所选作品。请发送 /s 重新搜索。"
                )
            self.plans[plan_id] = {
                "kind": "clarification",
                "owner": self._owner_key(request),
                "created_at": time.time(),
                "plan": plan,
                "clarification_reason": " ".join(
                    str(clarification.get("reason") or "").split()
                ),
                "clarification_options": tuple(options),
                "candidates": (),
                "selected_path": "",
                "results": [],
                "operation_id": operation_id,
            }
            return {
                "actions": [
                    self._clarification_action(
                        self.plans[plan_id],
                        edit=False,
                    )
                ],
                "session": {"state": "close"},
            }
        candidates = plan.get("candidates") if isinstance(plan.get("candidates"), list) else []
        if not candidates:
            candidates = [{
                "candidate_key": f"legacy:{plan_id}",
                "score": {"total": 100},
                "recommended": True,
                "selectable": True,
                "media_metadata": plan.get("media_metadata") or {},
                "prowlarr_queries": list(plan.get("prowlarr_queries") or []),
                "poster_url": (plan.get("media_metadata") or {}).get("identity", {}).get("poster_url") or "",
                "reasons": [],
            }]
        selectable = [item for item in candidates if item.get("selectable") is not False]
        if not selectable:
            log_search_event(
                runtime_context.logger,
                "search.completed",
                search_session_id=plan_id,
                level="warning",
                terminal_status="no_match",
                reason="no_selectable_candidate",
            )
            self.allocator.release(plan_id)
            return self._closed("没找到作品，请加年份或发作品链接。")
        route = None
        if not plan.get("links_frozen"):
            route = resolve_category_route(
                self.config,
                (
                    selectable[0].get(
                        "media_metadata", {}
                    ).get("placement") or {}
                ).get("category_kind"),
            )
            if not route:
                log_search_event(
                    runtime_context.logger,
                    "search.completed",
                    search_session_id=plan_id,
                    level="error",
                    terminal_status="source_unavailable",
                    reason="category_route_missing",
                )
                self.allocator.release(plan_id)
                return self._closed(_DIRECTORY_MISSING)
        poster_preview = {"candidates": tuple(deepcopy(candidates))}
        await self._supplement_candidate_posters(poster_preview)
        candidates = list(poster_preview["candidates"])
        selectable = [
            item for item in candidates if item.get("selectable") is not False
        ]
        self.plans[plan_id] = {
            "owner": self._owner_key(request),
            "created_at": time.time(),
            "plan": plan,
            "candidates": tuple(deepcopy(candidates)),
            "selected_path": route["path"] if route else "",
            "results": [],
            "operation_id": operation_id,
        }
        if plan.get("links_frozen") and plan.get("auto_confirm") is True:
            log_search_event(
                runtime_context.logger,
                "search.user_confirmed",
                search_session_id=plan_id,
                confirmation_mode="program_auto",
                candidate_id=selectable[0].get("candidate_id"),
            )
            selected_result = await self._select_candidate(
                plan_id,
                self.plans[plan_id],
                str(candidates.index(selectable[0])),
            )
            return selected_result
        action = (
            self._candidate_grid_action(self.plans[plan_id])
            if plan.get("links_frozen") and selectable
            else self._candidate_action(
                self.plans[plan_id],
                0,
                edit=False,
            )
        )
        log_search_event(
            runtime_context.logger,
            "search.candidates_displayed",
            search_session_id=plan_id,
            candidate_count=len(selectable),
            candidate_ids=[
                item.get("candidate_id") or item.get("candidate_key")
                for item in selectable
            ],
        )
        return {
            "actions": [action],
            "session": {"state": "close"},
        }

    def _clarification_action(self, stored: dict, *, edit: bool) -> dict:
        plan_id = str((stored.get("plan") or {}).get("plan_id") or "")
        reason = str(stored.get("clarification_reason") or "").strip()
        keyboard = [[{
            "text": option["label"],
            "callback_data": f"search:clarify:{plan_id}:{index}",
        }] for index, option in enumerate(
            stored.get("clarification_options") or ()
        )]
        keyboard.append([{
            "text": "退出",
            "callback_data": f"search:cancel:{plan_id}",
        }])
        return {
            "kind": "edit_message" if edit else "send_message",
            "text": reason or "你要找哪部作品？",
            "data": {"keyboard": keyboard},
        }

    def _clarify_choice(
        self,
        plan_id: str,
        stored: dict,
        raw_index: str,
        request: dict,
    ) -> dict:
        try:
            option = stored["clarification_options"][int(raw_index)]
        except (KeyError, ValueError, IndexError):
            raise FeatureError(
                "invalid_callback",
                "search clarification option is invalid",
            ) from None
        operation_id = str(stored.get("operation_id") or "")
        refined_query = str(option.get("query") or "").strip()
        label = str(option.get("label") or refined_query).strip()
        locked_identity = option.get("locked_identity")
        self._log_completed_once(
            plan_id,
            stored,
            terminal_status="retry",
            reason="clarification_selected",
        )
        self._release_plan(plan_id)
        result = self._start_plan_task(
            refined_query,
            request,
            reuse_owner=True,
            locked_identity=locked_identity,
        )
        action = (result.get("actions") or [{}])[0]
        action.update({
            "kind": "edit_message",
            "text": f"正在核对{label}…",
        })
        if operation_id:
            result["operation"] = self._operation_view(
                self.operations[operation_id]
            )
        return result

    def _candidate_action(self, stored: dict, index: int, *, edit: bool) -> dict:
        candidates = stored["candidates"]
        candidate = candidates[index]
        contract = candidate["media_metadata"]
        identity = contract.get("identity") or {}
        placement = contract.get("placement") or {}
        if (stored.get("plan") or {}).get("links_frozen"):
            title = _candidate_display_title(
                identity,
                component_limit=48,
            )
            lines = [title, _candidate_facts(candidate)]
            if summary := _compact_summary(identity.get("summary")):
                lines.append(f"简介：{summary}")
            plan_id = stored["plan"]["plan_id"]
            keyboard = []
            if candidate.get("selectable") is not False:
                keyboard.append([{
                    "text": "确认作品",
                    "callback_data": f"search:select:{plan_id}:{index}",
                }])
            if edit and not stored["plan"].get("auto_confirm"):
                keyboard.append([{
                    "text": "重选作品",
                    "callback_data": f"search:candidate_page:{plan_id}:{index // _CANDIDATE_PAGE_SIZE}",
                }])
            keyboard.append([{
                "text": "都不是",
                "callback_data": f"search:reject:{plan_id}",
            }])
            poster = _text(candidate.get("poster_url"))
            data = {"keyboard": keyboard}
            if poster.startswith("https://"):
                data["photo_url"] = poster
                kind = "edit_photo" if edit else "send_photo"
            else:
                kind = "edit_message" if edit else "send_message"
            return {
                "kind": kind,
                "text": "\n".join(lines),
                "data": data,
            }
        score = candidate.get("score") or {}
        title = _candidate_display_title(
            identity,
            component_limit=48,
        )
        relation = (contract.get("relation") or {}).get("type") or "standalone"
        recommended = " · 推荐" if candidate.get("recommended") else ""
        text = (
            f"候选 {index + 1}/{len(candidates)}{recommended}\n"
            f"{title}\n"
            f"类型：{_human_media_type(placement.get('library_type'))}"
            f" · 关系：{_human_relation(relation)}\n"
            f"匹配度：{score.get('total', 0)}/100"
        )
        if summary := _compact_summary(identity.get("summary")):
            text += f"\n简介：{summary}"
        navigation = []
        if len(candidates) > 1:
            navigation = [{
                "text": "上一项",
                "callback_data": f"search:browse:{stored['plan']['plan_id']}:{(index - 1) % len(candidates)}",
            }, {
                "text": "下一项",
                "callback_data": f"search:browse:{stored['plan']['plan_id']}:{(index + 1) % len(candidates)}",
            }]
        keyboard = [navigation] if navigation else []
        if candidate.get("selectable") is not False:
            callback_data = (
                f"search:confirm:{stored['plan']['plan_id']}"
                if str(candidate.get("candidate_key") or "").startswith("legacy:")
                else f"search:select:{stored['plan']['plan_id']}:{index}"
            )
            keyboard.append([{
                "text": "选择这部作品",
                "callback_data": callback_data,
            }])
        keyboard.append([{
            "text": "退出",
            "callback_data": f"search:cancel:{stored['plan']['plan_id']}",
        }])
        poster = str(candidate.get("poster_url") or "")
        data = {"keyboard": keyboard}
        if poster.startswith("https://"):
            data["photo_url"] = poster
            kind = "edit_photo" if edit else "send_photo"
        else:
            kind = "edit_message" if edit else "send_message"
        return {"kind": kind, "text": text, "data": data}

    def _candidate_grid_action(self, stored: dict, *, page: int = 0) -> dict:
        all_candidates = list(stored.get("candidates") or ())
        page_size = _CANDIDATE_PAGE_SIZE
        page_count = max(1, (len(all_candidates) + page_size - 1) // page_size)
        page = max(0, min(int(page), page_count - 1))
        start = page * page_size
        candidates = all_candidates[start:start + page_size]
        lines = [
            "选择作品"
            if page_count == 1
            else f"选择作品 · {page + 1}/{page_count}"
        ]
        poster_items = []
        keyboard = []
        plan_id = str((stored.get("plan") or {}).get("plan_id") or "")
        for local_index, candidate in enumerate(candidates, 1):
            index = start + local_index
            number_label = circled_number(index)
            contract = candidate.get("media_metadata") or {}
            identity = contract.get("identity") or {}
            chinese_title = _text(
                identity.get("chinese_title")
                or identity.get("english_title")
                or "未知"
            )[:36]
            title = _candidate_display_title(
                identity,
                component_limit=36,
            )
            lines.append(
                f"{number_label} <b>{html.escape(title)}</b>"
            )
            lines.append(html.escape(_candidate_facts(candidate)))
            if len(all_candidates) == 1 and (
                summary := _compact_summary(identity.get("summary"))
            ):
                lines.append(f"简介：{html.escape(summary)}")
            poster_url = _text(candidate.get("poster_url"))
            poster_items.append({
                "number": index,
                "title": chinese_title,
                "poster_url": (
                    poster_url
                    if poster_url.startswith("https://")
                    else ""
                ),
            })
            keyboard.append([{
                "text": (
                    f"{number_label} "
                    + _candidate_display_title(
                        identity,
                        component_limit=18,
                    )
                ),
                "callback_data": f"search:select:{plan_id}:{index - 1}",
            }])
        navigation = []
        if page > 0:
            navigation.append({
                "text": "上一页",
                "callback_data": (
                    f"search:candidate_page:{plan_id}:{page - 1}"
                ),
            })
        if page + 1 < page_count:
            navigation.append({
                "text": "下一页",
                "callback_data": (
                    f"search:candidate_page:{plan_id}:{page + 1}"
                ),
            })
        if navigation:
            keyboard.append(navigation)
        keyboard.append([{
            "text": "都不是",
            "callback_data": f"search:reject:{plan_id}",
        }])
        data = {
            "keyboard": keyboard,
            "parse_mode": "HTML",
        }
        kind = "send_photo_grid"
        data["poster_items"] = poster_items
        caption = "\n".join(lines)
        visible_caption = html.unescape(
            re.sub(r"<[^>]+>", "", caption)
        )
        if len(visible_caption) > 1024:
            caption = caption[:1000]
        return {
            "kind": kind,
            "text": caption,
            "parse_mode": "HTML",
            "data": data,
        }

    def _candidate_page(
        self,
        plan_id: str,
        stored: dict,
        raw_page: str,
    ) -> dict:
        try:
            page = int(raw_page)
        except ValueError:
            raise FeatureError(
                "invalid_candidate",
                "candidate page is invalid",
            ) from None
        total = len(stored.get("candidates") or ())
        if page < 0 or page * _CANDIDATE_PAGE_SIZE >= total:
            raise FeatureError(
                "invalid_candidate",
                "candidate page is invalid",
            )
        action = self._candidate_grid_action(stored, page=page)
        operation = self._advance_operation(
            stored["operation_id"],
            state="awaiting_input",
            stage="candidate_selection",
            status_text=action["text"],
            control="exit",
            details=deepcopy(action["data"]),
        )
        return {"actions": [action], "operation": operation}

    def _return_to_candidates(self, plan_id, stored):
        if stored.get("identity_segment_sealed") or not stored.get("candidate_return"):
            raise FeatureError("invalid_state", "no candidate selection to return to")
        # Only the selected work is being discarded. Keep the original previews,
        # the operation and the consumed Telegram update IDs for the next choice.
        self.content_cache.delete("continuation", stored["operation_id"])
        stored["plan"], index, stored["selected_path"] = stored.pop("candidate_return")
        for key in (
            "selected_candidate", "selected_candidate_key", "identity_presentation", "season_page",
            "edition_options", "edition_before_scope", "edition_scope_contract", "selected_edition",
        ):
            stored.pop(key, None)
        if stored["plan"].get("links_frozen"):
            return self._candidate_page(plan_id, stored, str(index // _CANDIDATE_PAGE_SIZE))
        return self._browse_candidate(plan_id, stored, str(index))

    def _browse_candidate(self, plan_id: str, stored: dict, raw_index: str) -> dict:
        try:
            index = int(raw_index)
            stored["candidates"][index]
        except (ValueError, IndexError):
            raise FeatureError("invalid_candidate", "selected candidate is invalid") from None
        action = self._candidate_action(stored, index, edit=True)
        operation = self._advance_operation(
            stored["operation_id"],
            state="awaiting_input",
            stage="candidate_selection",
            status_text=action["text"],
            control="exit",
            details=deepcopy(action["data"]),
        )
        return {"actions": [action], "operation": operation}

    def _start_candidate_selection(self, plan_id, stored, raw_index, *, update_id=None):
        operation_id = stored["operation_id"]
        if self.plans.get(plan_id) is not stored or not self._is_candidate_screen(self.operations[operation_id]):
            raise FeatureError("invalid_state", "search choice is no longer active")
        update_key = str(update_id) if update_id is not None else ""
        if update_key and update_key in stored.get("confirmation_updates", set()):
            raise FeatureError("invalid_state", "this confirmation update was already consumed")
        previous = self._operation_view(self.operations[operation_id])
        candidate = stored["candidates"][int(raw_index)]
        contract = candidate["media_metadata"]
        operation = self._advance_operation(
            operation_id, state="running", stage="candidate_hydration",
            status_text=f"{edition_title(contract)}\n读取作品资料…", control="cancel",
            details={"keyboard": [], "photo_url": identity_photo_url(contract, candidate),
                     "identity_confirmed": True},
        )
        task_id = f"search-select-{operation_id}-{operation['revision']}"
        worker = self._candidate_selection_task(plan_id, stored, raw_index)
        try:
            task = self.runtime.spawn(worker, task_id=task_id)
        except Exception:
            worker.close()
            restored = self._advance_operation(
                operation_id, state=previous["state"], stage=previous["stage"],
                status_text=previous["status_text"], control=previous["control"],
                details=previous["details"],
            )
            return {"actions": [], "operation": restored}
        # Retain replay protection when a genuine failure reopens retry controls.
        # A fresh user click has a new Telegram update ID and may retry normally.
        if update_key:
            stored.setdefault("confirmation_updates", set()).add(update_key)
        self._invalidate_candidate_poster_enrichment(stored)
        self.operations[operation_id].update({"task": task, "task_id": task_id})
        return {"actions": [], "operation": operation}

    async def _candidate_selection_task(self, plan_id, stored, raw_index):
        operation_id = stored["operation_id"]
        try:
            if self.plans.get(plan_id) is not stored:
                return
            result = await self._select_candidate(plan_id, stored, raw_index)
            returned = result.get("operation") or {}
            if returned.get("state") == "running":
                # The release worker owns all following identity/search reports.
                return
            action = (result.get("actions") or [{}])[0]
            active = self.plans.get(plan_id) is stored
            await self._report_operation(
                operation_id,
                state=returned.get("state") or ("awaiting_input" if active else "failed"),
                stage=returned.get("stage") or "candidate_selection",
                status_text=action.get("text") or "所选作品资料读取失败，请重试。",
                control=returned.get("control") or ("exit" if active else ""),
                details=returned.get("details") or action.get("data") or {},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.plans.get(plan_id) is not stored or self.operations[operation_id].get("_host_report_rejected"):
                return
            log_search_event(
                runtime_context.logger, "search.background_task_failed",
                search_session_id=plan_id, level="warning", operation_id=operation_id,
                stage="candidate_hydration", error_type=type(exc).__name__,
            )
            action = self._candidate_action(stored, int(raw_index), edit=True)
            await self._report_operation(
                operation_id, state="awaiting_input", stage="candidate_selection",
                status_text=action["text"] + "\n资料读取失败。", control="exit",
                details=deepcopy(action.get("data") or {}),
            )

    async def _select_candidate(
        self, plan_id: str, stored: dict, raw_index: str
    ) -> dict:
        tracked = self.plans.get(plan_id) is stored

        def ensure_current():
            # Provider I/O may finish after cancellation or plan replacement.
            # Never let that result publish scope choices or start a search.
            operation = self.operations.get(stored.get("operation_id")) or {}
            if tracked and (
                self.plans.get(plan_id) is not stored
                or operation.get("state") in {"cancelling", "cancelled", "failed", "interrupted", "completed", "handed_off"}
            ):
                raise asyncio.CancelledError

        ensure_current()
        try:
            index = int(raw_index)
            if index < 0:
                raise IndexError
            candidate = deepcopy(stored["candidates"][index])
        except (ValueError, IndexError):
            raise FeatureError("invalid_candidate", "selected candidate is invalid") from None
        if candidate.get("selectable") is False:
            return {"actions": [self._candidate_action(stored, index, edit=True)]}
        if not (stored.get("plan") or {}).get("auto_confirm"):
            log_search_event(
                runtime_context.logger,
                "search.user_confirmed",
                search_session_id=plan_id,
                confirmation_mode="user",
                candidate_id=(
                    candidate.get("candidate_id")
                    or candidate.get("candidate_key")
                ),
            )
        if candidate.get("links_frozen"):
            raw_query = str(
                (stored.get("plan") or {}).get("raw_query") or ""
            )
            try:
                candidate = await self._hydrate_selected_candidate(
                    candidate,
                    metadata_id=plan_id,
                    raw_query=raw_query,
                    require_anchor=True,
                )
                ensure_current()
            except CandidateHydrationError as exc:
                ensure_current()
                source_links = [
                    item
                    for item in candidate.get("source_links") or ()
                    if isinstance(item, dict)
                ]
                anchor_provider = next(
                    (
                        _text(item.get("provider")).casefold()
                        for item in source_links
                        if _text(item.get("fact_id"))
                        == _text(candidate.get("anchor_fact_id"))
                    ),
                    "",
                )
                media_type = _text(
                    (
                        (candidate.get("media_metadata") or {}).get(
                            "identity"
                        )
                        or {}
                    ).get("content_kind")
                ).casefold()
                can_degrade_tvdb = bool(
                    media_type == "series"
                    and _text(candidate.get("intended_scope"))
                    in {"work", "whole_series"}
                    and anchor_provider != "tvdb"
                    and any(
                        _text(item.get("provider")).casefold() == "tvdb"
                        for item in source_links
                    )
                )
                if can_degrade_tvdb:
                    degraded = deepcopy(structural_candidate(candidate))
                    degraded["source_links"] = [
                        item
                        for item in degraded.get("source_links") or ()
                        if isinstance(item, dict) and _text(item.get("provider")).casefold() != "tvdb"
                    ]
                    degraded["intended_scope"] = "whole_series"
                    degraded["requested_season_number"] = None
                    degraded["requested_episode_number"] = None
                    degraded["unresolved_sources"] = list(dict.fromkeys([
                        *(
                            degraded.get("unresolved_sources")
                            or ()
                        ),
                        "tvdb:unavailable",
                    ]))
                    try:
                        candidate = await asyncio.to_thread(
                            hydrate_frozen_candidate,
                            degraded,
                            metadata_id=plan_id,
                            raw_query=raw_query,
                            require_anchor=True,
                            resolver=self.exact_link_resolver,
                        )
                    except CandidateHydrationError as degraded_exc:
                        ensure_current()
                        exc = degraded_exc
                    else:
                        ensure_current()
                        candidate = await self._confirm_chinese_title(
                            candidate, degraded, metadata_id=plan_id,
                        )
                        ensure_current()
                        retain_candidate_presentation(degraded, candidate)
                        log_search_event(
                            runtime_context.logger,
                            "search.tvdb_completed",
                            search_session_id=plan_id,
                            level="warning",
                            status="unavailable",
                            matched=False,
                            degraded_scope="whole_series",
                        )
                        exc = None
                if exc is None:
                    pass
                else:
                    action = self._candidate_action(stored, index, edit=True)
                    detail = {
                        "fixed_link_read_failed": "无法读取作品链接",
                        "candidate_binding_failed": "无法核对来源资料",
                        "source_fact_conflict": "不同来源的作品资料不一致",
                        "metadata_conflict": "作品类型不一致",
                        "metadata_incomplete": "作品资料不完整",
                    }.get(exc.code, "无法读取作品资料")
                    if exc.code == "metadata_incomplete" and "verified_scope" in (exc.details or ()):
                        detail = "无法确认季集"
                    keyboard = (action.get("data") or {}).get("keyboard") or []
                    retry_callback = (
                        f"search:select:{plan_id}:{index}"
                    )
                    if exc.code == "fixed_link_read_failed":
                        action["text"] += (
                            f"\n{detail}。"
                        )
                        retry_button = next(
                            (
                                button
                                for row in keyboard
                                for button in row
                                if button.get("callback_data")
                                == retry_callback
                            ),
                            None,
                        )
                        if retry_button is None:
                            keyboard.insert(0, [{
                                "text": "重新读取",
                                "callback_data": retry_callback,
                            }])
                        else:
                            retry_button["text"] = "重新读取"
                    else:
                        action["text"] += (
                            f"\n{detail}。"
                            "请改选其他作品。"
                        )
                        keyboard[:] = [
                            [
                                button
                                for button in row
                                if button.get("callback_data")
                                != retry_callback
                            ]
                            for row in keyboard
                        ]
                        keyboard[:] = [row for row in keyboard if row]
                    return {"actions": [action]}
        stored["selected_candidate"] = deepcopy(candidate)
        selected_plan = {
            "plan_id": plan_id,
            "media_metadata": candidate["media_metadata"],
            "prowlarr_queries": list(candidate.get("prowlarr_queries") or []),
            "source_queries": deepcopy(stored["plan"].get("source_queries") or {}),
        }
        try:
            await self._apply_selected_relation(candidate, selected_plan, stored)
            ensure_current()
            contract = selected_plan["media_metadata"]
            self._remember_series(stored, candidate)
            if not stored["plan"].get("auto_confirm"):
                stored["candidate_return"] = stored["plan"], index, stored.get("selected_path", "")
            placement = contract.get("placement") or {}
            if placement.get("mapping_kind") == "temporary_related_special":
                stored["plan"] = selected_plan
                stored["selected_candidate_key"] = candidate.get("candidate_key") or ""
                self._invalidate_candidate_poster_enrichment(stored)
                return self._related_placement_action(plan_id, stored)
            if placement.get("library_type") == "series":
                retrieval = contract.get("retrieval") or {}
                decision = ((contract.get("evidence") or {}).get("decision") or {})
                degraded_whole_series = bool(
                    not contract.get("items")
                    and _text(
                        retrieval.get("scope")
                    ) == "whole_series"
                    and "warning:tvdb_inventory_unavailable"
                    in (contract.get("warnings") or ())
                )
                degraded_bounded_season = bool(
                    not contract.get("items")
                    and _text(retrieval.get("scope")) == "season"
                    and int(decision.get("season_number") or 0) > 0
                    and "warning:episode_inventory_unavailable"
                    in (contract.get("warnings") or ())
                )
                if (
                    not contract.get("items")
                    and not degraded_whole_series
                    and not degraded_bounded_season
                ):
                    raise SeriesScopeError("tvdb_scope_not_verified")
                scope = str(decision.get("scope") or "movie_or_series")
                if degraded_whole_series:
                    selected_plan["media_metadata"] = apply_series_scope(
                        contract, "whole_series"
                    )
                elif scope == "episode":
                    selected_plan["media_metadata"] = apply_series_scope(
                        contract,
                        "episode",
                        season_number=decision.get("season_number"),
                        episode_number=decision.get("episode_number"),
                    )
                elif scope == "whole_series":
                    selected_plan["media_metadata"] = apply_series_scope(
                        contract, "whole_series"
                    )
                else:
                    stored["plan"] = selected_plan
                    stored["selected_candidate_key"] = (
                        candidate.get("candidate_key") or ""
                    )
                    self._invalidate_candidate_poster_enrichment(stored)
                    return self._enter_series_scope(plan_id, stored)
        except (ValueError, SeriesScopeError):
            action = self._candidate_action(stored, index, edit=True)
            action["text"] += "\n无法确认季集，请重试或发送 TVDB 链接。"
            return {"actions": [action]}
        stored["plan"] = selected_plan
        stored["selected_candidate_key"] = candidate.get("candidate_key") or ""
        self._invalidate_candidate_poster_enrichment(stored)
        return self._start_selected_release(plan_id, stored)

    async def _apply_selected_relation(
        self,
        candidate: dict,
        selected_plan: dict,
        stored: dict,
    ) -> None:
        del candidate, selected_plan, stored
        # Search handles only root movies and regular series scopes. Related
        # specials are intentionally excluded from this pipeline.
        return

    def _enter_series_scope(self, plan_id, stored):
        if menu := self._offer_editions(plan_id, stored, before_scope=True):
            return menu
        contract = stored["plan"]["media_metadata"]
        if (contract.get("evidence") or {}).get("edition_options"):
            stored["edition_scope_contract"] = contract
        return self._series_scope_action(plan_id, stored)

    @staticmethod
    def _scope_controls(plan_id, stored):
        controls = []
        if stored.get("candidate_return"):
            controls.append({"text": "重选作品", "callback_data": f"search:reselect:{plan_id}"})
        controls.append({"text": "退出", "callback_data": f"search:cancel:{plan_id}"})
        return controls

    def _scope_menu(self, stored, text, keyboard):
        operation_id = stored["operation_id"]
        text = scope_with_edition(stored, text)
        data = {"keyboard": keyboard}
        details = {}
        # A continuation starts on a new text message, with no candidate grid.
        if not self.operations[operation_id].get("continued_series"):
            details["identity_confirmed"] = True
            if photo := identity_photo_url(stored["plan"]["media_metadata"], stored.get("selected_candidate")):
                data["photo_url"] = photo
        action = {"kind": "edit_photo" if "photo_url" in data else "edit_message", "text": text, "data": data}
        operation = self._advance_operation(
            operation_id, state="awaiting_input", stage="series_scope",
            status_text=text, control="exit", details=details | data,
        )
        return {"actions": [action], "operation": operation}

    def _series_scope_action(self, plan_id: str, stored: dict, page: int = 0) -> dict:
        contract = stored["plan"]["media_metadata"]
        inventory = series_inventory(contract)
        decision = ((contract.get("evidence") or {}).get("decision") or {})
        scope = str(decision.get("scope") or "movie_or_series")
        seasons = series_seasons(contract)
        digits = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")

        def ordinal(number: int, unit: str) -> str:
            if 0 < number <= 20:
                if number < 10:
                    text = digits[number]
                elif number == 10:
                    text = "十"
                elif number < 20:
                    text = "十" + digits[number - 10]
                else:
                    text = "二十"
                return f"第{text}{unit}"
            return f"第 {number} {unit}"

        if scope == "season":
            season = int(decision.get("season_number") or 0)
            return self._series_episode_scope_action(
                plan_id,
                stored,
                season,
            )

        keyboard = []
        all_completed = bool(seasons) and all(
            inventory.state_by_season.get(season) == "completed"
            for season in seasons
        )
        if all_completed and len(seasons) == 1:
            keyboard.append([{
                "text": "全剧（共 1 季）",
                "callback_data": f"search:scope:{plan_id}:whole_series",
            }])
        elif all_completed:
            keyboard.append([{
                "text": "全剧",
                "callback_data": f"search:scope:{plan_id}:whole_series",
            }])
            for season in seasons:
                keyboard.append([{
                    "text": ordinal(season, "季"),
                    "callback_data": f"search:scope:{plan_id}:season:{season}",
                }])
        else:
            for season in seasons:
                state = inventory.state_by_season.get(season, "unknown")
                aired_count = len(
                    inventory.aired_by_season.get(season, ())
                )
                total = inventory.season_totals.get(season)
                if state == "completed":
                    label = f"{ordinal(season, '季')}（全季）"
                elif total:
                    label = (
                        f"{ordinal(season, '季')}"
                        f"（已播 {aired_count}/{total}）"
                    )
                else:
                    label = (
                        f"{ordinal(season, '季')}"
                        f"（已播 {aired_count} 集）"
                    )
                keyboard.append([{
                    "text": label,
                    "callback_data": f"search:scope:{plan_id}:season:{season}",
                }])
        keyboard = _scope_page(
            keyboard, page, f"search:scope:{plan_id}:seasons",
            self._scope_controls(plan_id, stored),
        )
        stored["season_page"] = page
        text = f"共 {len(seasons)} 季 · 选择下载范围" if all_completed else (
            f"选季 · 共 {len(seasons)} 季\n部分集数未播或播期未定，暂不支持全剧。"
        )
        inventory_evidence = (
            (contract.get("evidence") or {}).get("series_inventory") or {}
        )
        log_search_event(
            runtime_context.logger,
            "search.series_scope_inventory",
            search_session_id=plan_id,
            inventory_source=inventory_evidence.get("source"),
            wikipedia_status=inventory_evidence.get("status"),
            source_revisions=inventory_evidence.get("source_revisions"),
            season_states=inventory.state_by_season,
            aired_counts={
                season: len(inventory.aired_by_season.get(season, ()))
                for season in seasons
            },
            season_totals=inventory.season_totals,
            fallback_reason=inventory_evidence.get("fallback_reason"),
            hidden_whole_series_reason=(
                "incomplete_or_unknown_season"
                if seasons and not all_completed
                else ""
            ),
            hidden_scheduled_counts={
                season: len(inventory.scheduled_by_season.get(season, ()))
                for season in seasons
            },
            hidden_unknown_counts={
                season: len(inventory.unknown_by_season.get(season, ()))
                for season in seasons
            },
        )
        return self._scope_menu(stored, text, keyboard)

    def _series_episode_scope_action(
        self,
        plan_id: str,
        stored: dict,
        season: int,
        page: int = 0,
    ) -> dict:
        contract = stored["plan"]["media_metadata"]
        inventory = series_inventory(contract)
        state = inventory.state_by_season.get(season, "unknown")
        digits = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")

        def ordinal(number: int, unit: str) -> str:
            if 0 < number <= 20:
                if number < 10:
                    text = digits[number]
                elif number == 10:
                    text = "十"
                elif number < 20:
                    text = "十" + digits[number - 10]
                else:
                    text = "二十"
                return f"第{text}{unit}"
            return f"第 {number} {unit}"

        keyboard = []
        end = inventory.aired_range_end(season)
        if state == "completed":
            keyboard.append([{
                "text": f"{ordinal(season, '季')} 全季",
                "callback_data": f"search:scope:{plan_id}:season_all:{season}",
            }])
            episodes = inventory.all_by_season.get(season, ())
        else:
            episodes = inventory.aired_by_season.get(season, ())
            if end is not None:
                keyboard.append([{
                    "text": f"已播合集（第 01–{end:02d} 集）",
                    "callback_data": f"search:scope:{plan_id}:aired:{season}:{end}",
                }])
        for episode in episodes:
            keyboard.append([{
                "text": ordinal(episode, "集"),
                "callback_data": (
                    f"search:scope:{plan_id}:episode:{season}:{episode}"
                ),
            }])
        controls = []
        decision = (contract.get("evidence") or {}).get("decision") or {}
        if decision.get("scope") != "season":
            controls.append({
                "text": "返回选季",
                "callback_data": f"search:scope:{plan_id}:seasons:{stored.get('season_page', 0)}",
            })
        controls.extend(self._scope_controls(plan_id, stored))
        keyboard = _scope_page(
            keyboard, page, f"search:scope:{plan_id}:episodes:{season}", controls,
        )
        aired_count = len(inventory.aired_by_season.get(season, ()))
        total = inventory.season_totals.get(season)
        if state == "completed":
            text = f"第 {season} 季 · 共 {total or len(episodes)} 集"
        else:
            aired = f"{aired_count}/{total}" if total else f"{aired_count} 集"
            text = f"第 {season} 季 · 已播 {aired}"
            if end is not None:
                text += "\n已播合集不含后续更新。"
            elif not episodes:
                text += "\n暂无可搜索的已播集。"
        log_search_event(
            runtime_context.logger,
            "search.series_episode_menu",
            search_session_id=plan_id,
            season_number=season,
            season_state=state,
            aired_count=aired_count,
            season_total=total,
            hidden_scheduled_count=len(
                inventory.scheduled_by_season.get(season, ())
            ),
            hidden_unknown_count=len(
                inventory.unknown_by_season.get(season, ())
            ),
        )
        return self._scope_menu(stored, text, keyboard)

    def _related_placement_action(self, plan_id: str, stored: dict) -> dict:
        contract = stored["plan"]["media_metadata"]
        relation = contract.get("relation") or {}
        target = relation.get("target_series") or {}
        target_title = (
            target.get("chinese_title")
            or target.get("english_title")
            or "目标剧集"
        )
        text = (
            f"《{target_title}》的关联电影，保存到哪里？\n"
            "仍按电影片名和年份搜索。"
        )
        data = {"keyboard": [
            [{
                "text": f"放入《{target_title}》特别篇（推荐）",
                "callback_data": f"search:placement:{plan_id}:special",
            }],
            [{
                "text": "按独立电影整理",
                "callback_data": f"search:placement:{plan_id}:standalone",
            }],
            [{
                "text": "退出",
                "callback_data": f"search:cancel:{plan_id}",
            }],
        ]}
        action = {"kind": "edit_message", "text": text, "data": data}
        operation = self._advance_operation(
            stored["operation_id"],
            state="awaiting_input",
            stage="related_movie_placement",
            status_text=text,
            control="exit",
            details=deepcopy(data),
        )
        return {"actions": [action], "operation": operation}

    def _placement_callback(
        self,
        plan_id: str,
        stored: dict,
        choice: str,
    ) -> dict:
        plan = deepcopy(stored["plan"])
        contract = plan["media_metadata"]
        placement = contract.get("placement") or {}
        if choice == "standalone":
            prefix = (
                "animated"
                if str(placement.get("category_kind") or "").startswith("animated_")
                else "live_action"
            )
            placement.update({
                "library_type": "movie",
                "category_kind": f"{prefix}_movie",
                "season_number": None,
                "episode_number": None,
                "mapping_kind": "standalone",
                "mapping_source": "user_selected_standalone",
                "tvdb_episode_id": "",
            })
            contract["items"] = []
        elif choice == "special":
            official = (
                (contract.get("evidence") or {}).get(
                    "tvdb_official_special_candidates"
                )
                or []
            )
            if len(official) == 1:
                selected = official[0]
                placement.update({
                    "season_number": 0,
                    "episode_number": int(selected.get("episode_number") or 0),
                    "mapping_kind": "tvdb_official",
                    "mapping_source": "tvdb_official",
                    "tvdb_episode_id": str(selected.get("episode_id") or ""),
                })
                contract["items"] = [{
                    "item_id": str(selected.get("episode_id") or ""),
                    "content_role": "special",
                    "season_number": 0,
                    "episode_number": int(selected.get("episode_number") or 0),
                }]
            else:
                try:
                    plan = finalize_search_plan(
                        plan,
                        self.allocator,
                        set(
                            (contract.get("evidence") or {}).get(
                                "occupied_special_numbers"
                            )
                            or []
                        ),
                    )
                except ValueError:
                    return self._closed("暂时无法整理特别篇，请稍后重试。")
        else:
            raise FeatureError(
                "invalid_callback", "related movie placement is invalid"
            )
        stored["plan"] = plan
        return self._start_selected_release(plan_id, stored)

    def _apply_selected_series_scope(self, plan_id, contract, scope, **coordinates):
        inventory = series_inventory(contract, today=coordinates.get("today"))
        items = [
            item for item in contract.get("items") or ()
            if isinstance(item, dict)
        ]
        evidence_inventory = (contract.get("evidence") or {}).get("series_inventory") or {}
        selected = None
        try:
            selected = apply_series_scope(contract, scope, **coordinates)
            return selected
        finally:
            self._log_measurement(
                "search.scope.selected", search_session_id=plan_id,
                status="completed" if selected is not None else "failed",
                scope=scope, input_item_count=len(items),
                selected_item_count=len((selected or {}).get("items") or ()),
                aired_count=sum(map(len, inventory.aired_by_season.values())),
                scheduled_count=sum(map(len, inventory.scheduled_by_season.values())),
                unknown_count=sum(map(len, inventory.unknown_by_season.values())),
                date_conflict_count=sum(
                    item.get("air_date_conflict") is True for item in items
                ),
                inventory_source=str(evidence_inventory.get("source") or "unknown")[:64],
            )

    def _scope_callback(
        self,
        plan_id: str,
        stored: dict,
        choice: str,
        request: dict,
        *coordinates: str,
    ) -> dict:
        contract = stored["plan"]["media_metadata"]
        decision = ((contract.get("evidence") or {}).get("decision") or {})
        if choice == "seasons" and len(coordinates) == 1:
            return self._series_scope_action(plan_id, stored, int(coordinates[0]))
        if choice == "episodes" and len(coordinates) == 2:
            return self._series_episode_scope_action(
                plan_id, stored, int(coordinates[0]), int(coordinates[1]),
            )
        if choice == "aired" and len(coordinates) == 2:
            season, end = map(int, coordinates)
            today = date.today()
            if series_inventory(contract, today=today).aired_range_end(season) != end:
                # Re-display on air-date rollover instead of silently widening the selection.
                return self._series_episode_scope_action(plan_id, stored, season)
            stored["plan"]["media_metadata"] = self._apply_selected_series_scope(
                plan_id, contract, "episode_range", season_number=season, today=today,
            )
            return self._start_selected_release(plan_id, stored)
        if choice == "whole_series":
            stored["plan"]["media_metadata"] = self._apply_selected_series_scope(
                plan_id, contract, "whole_series"
            )
            return self._start_selected_release(plan_id, stored)
        if choice == "season" and len(coordinates) == 1:
            season = int(coordinates[0])
            return self._series_episode_scope_action(
                plan_id,
                stored,
                season,
            )
        if choice == "episode" and len(coordinates) == 2:
            stored["plan"]["media_metadata"] = self._apply_selected_series_scope(
                plan_id, contract,
                "episode",
                season_number=int(coordinates[0]),
                episode_number=int(coordinates[1]),
            )
            return self._start_selected_release(plan_id, stored)
        if choice == "season_all":
            if len(coordinates) > 1:
                raise FeatureError("invalid_callback", "series scope choice is invalid")
            stored["plan"]["media_metadata"] = self._apply_selected_series_scope(
                plan_id, contract,
                "season",
                season_number=(
                    int(coordinates[0])
                    if coordinates
                    else decision.get("season_number")
                ),
            )
            return self._start_selected_release(plan_id, stored)
        if choice == "season":
            return self._scope_input_action(
                plan_id, stored, request, phase="season"
            )
        if choice == "season_episode":
            return self._scope_input_action(
                plan_id,
                stored,
                request,
                phase="episode",
                season_number=decision.get("season_number"),
            )
        if choice == "episode":
            seasons = series_inventory(contract).seasons
            if len(seasons) == 1:
                return self._scope_input_action(
                    plan_id,
                    stored,
                    request,
                    phase="episode",
                    season_number=seasons[0],
                )
            return self._scope_input_action(
                plan_id, stored, request, phase="episode_season"
            )
        raise FeatureError("invalid_callback", "series scope choice is invalid")

    def _scope_input_action(
        self,
        plan_id: str,
        stored: dict,
        request: dict,
        *,
        phase: str,
        season_number=None,
    ) -> dict:
        owner = self._owner_key(request)
        self.awaiting_scope_inputs[owner] = {
            "plan_id": plan_id,
            "phase": phase,
            "season_number": season_number,
        }
        text = {
            "season": "请输入季号，例如 2。",
            "episode_season": "请先输入季号，例如 2。",
            "episode": f"请输入第 {season_number} 季的集号，例如 3。",
        }[phase]
        action = {
            "kind": "edit_message",
            "text": text,
            "data": {"keyboard": [[{
                "text": "退出",
                "callback_data": f"search:cancel:{plan_id}",
            }]]},
        }
        operation = self._advance_operation(
            stored["operation_id"],
            state="awaiting_input",
            stage="series_scope_number",
            status_text=text,
            control="exit",
            details=deepcopy(action["data"]),
        )
        return {
            "actions": [action],
            "session": {"state": "open"},
            "operation": operation,
        }

    def _handle_scope_input(self, request: dict, owner) -> dict:
        pending = self.awaiting_scope_inputs.get(owner) or {}
        plan_id = str(pending.get("plan_id") or "")
        stored = self.plans.get(plan_id)
        if not stored:
            self.awaiting_scope_inputs.pop(owner, None)
            return self._closed("结果已过期，用 /s 重搜。")
        raw = " ".join(str(request.get("text") or "").split())
        if not raw.isdigit() or int(raw) < 1:
            return {
                "actions": [{"kind": "send_message", "text": "请输入正整数，例如 2。"}],
                "session": {"state": "open"},
            }
        number = int(raw)
        contract = stored["plan"]["media_metadata"]
        inventory = series_inventory(contract)
        phase = pending.get("phase")
        if phase in {"season", "episode_season"}:
            if number not in inventory.seasons:
                return {
                    "actions": [{"kind": "send_message", "text": "该季不存在，请重新输入。"}],
                    "session": {"state": "open"},
                }
            if phase == "episode_season":
                return self._scope_input_action(
                    plan_id,
                    stored,
                    request,
                    phase="episode",
                    season_number=number,
                )
            if inventory.state_by_season.get(number) != "completed":
                self.awaiting_scope_inputs.pop(owner, None)
                return self._series_episode_scope_action(
                    plan_id,
                    stored,
                    number,
                )
            self.awaiting_scope_inputs.pop(owner, None)
            stored["plan"]["media_metadata"] = self._apply_selected_series_scope(
                plan_id, contract, "season", season_number=number
            )
            return self._start_selected_release(plan_id, stored)
        if phase == "episode":
            try:
                scoped = self._apply_selected_series_scope(
                    plan_id, contract,
                    "episode",
                    season_number=pending.get("season_number"),
                    episode_number=number,
                )
            except SeriesScopeError as exc:
                message = (
                    "该集尚未播出，请输入已播集号。"
                    if str(exc) == "episode_not_aired"
                    else "该集不存在，请重新输入。"
                )
                return {
                    "actions": [{"kind": "send_message", "text": message}],
                    "session": {"state": "open"},
                }
            self.awaiting_scope_inputs.pop(owner, None)
            stored["plan"]["media_metadata"] = scoped
            return self._start_selected_release(plan_id, stored)
        raise FeatureError("invalid_state", "series scope input state is invalid")

    def _start_selected_release(self, plan_id: str, stored: dict) -> dict:
        contract = stored["plan"]["media_metadata"]
        route = resolve_category_route(
            self.config,
            (contract.get("placement") or {}).get("category_kind"),
        )
        if not route:
            message = _DIRECTORY_MISSING
            result = self._closed(message)
            result["operation"] = self._advance_operation(
                stored["operation_id"], state="failed", stage="identity_confirmation",
                status_text=message, control="", details={},
            )
            self._release_plan(plan_id)
            return result
        stored["selected_path"] = route["path"]
        stored["identity_presentation"] = build_identity_presentation(
            contract, stored.get("selected_candidate")
        )
        return self._start_release_search_task(plan_id, stored)

    def _start_deferred_presentation_enrichment(
        self,
        plan_id: str,
        stored: dict,
    ) -> None:
        current = stored.get("deferred_enrichment_task")
        if current is not None and not current.done():
            return
        stored.pop("deferred_contract", None)
        confirmed_contract = deepcopy(stored["confirmed_contract"])
        candidate = deepcopy(stored.get("selected_candidate") or {
            "media_metadata": confirmed_contract,
        })
        raw_query = str((stored.get("plan") or {}).get("raw_query") or "")

        async def enrich() -> None:
            try:
                enriched_candidate = await self._supplement_selected_candidate(
                    candidate,
                    raw_query,
                    purpose="presentation",
                )
                poster_store = {
                    "candidates": (deepcopy(enriched_candidate),),
                }
                await self._supplement_candidate_posters(poster_store)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "search_deferred_enrichment status=failed "
                        f"error={type(exc).__name__}"
                    )
                return
            if self.plans.get(plan_id) is not stored:
                return
            deferred = apply_deferred_presentation(
                confirmed_contract,
                enriched_candidate,
            )
            poster_candidates = poster_store.get("candidates") or ()
            if poster_candidates:
                deferred = apply_deferred_presentation(
                    deferred,
                    poster_candidates[0],
                )
            stored["deferred_contract"] = deferred

        stored["deferred_enrichment_task"] = asyncio.create_task(enrich())

    async def _stop_without_indexers(self, plan_id, stored, presentation=None):
        # No search segment should be opened just to end the identity card.
        text = "暂无可用站点，已停止搜索。"
        details = {}
        if presentation:
            text = presentation["text"] + "\n已停止搜索。"
            details = {"photo_url": presentation["photo_url"], "identity_confirmed": True}
        operation_id = stored["operation_id"]
        if operation_id in self.operations:
            await self._report_operation(
                operation_id, state="failed",
                stage="identity_confirmation" if presentation else "prowlarr_search",
                status_text=text, control="", details=details,
            )
        stored["release_search_stopped"] = True
        self._log_completed_once(
            plan_id, stored, terminal_status="source_unavailable",
            stage="indexer_discovery", release_result_count=0,
        )
        self._release_plan(plan_id)
        return self._closed(text)

    async def _confirm_and_search(self, plan_id: str, stored: dict) -> dict:
        self._measurement_session_id.set(plan_id)
        plan = stored["plan"]
        stored["release_search_phase"] = "metadata_validation"
        contract = confirm_media_metadata(plan)
        presentation = build_identity_presentation(contract, stored.get("selected_candidate"))
        projection_candidate = deepcopy(
            stored.get("selected_candidate") or {}
        )
        projection_candidate["media_metadata"] = contract
        stored["release_search_phase"] = "metadata_projection"
        public_contract = project_confirmed_media_metadata_v2(
            projection_candidate,
            requested_scope=_v2_scope_from_private_contract(contract),
        )
        # Capture the list once, before sealing the identity card. Charge the
        # lookup to the search budget but exclude Telegram delivery time.
        stored["release_search_phase"] = "indexer_discovery"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._global_prowlarr_timeout()
        try:
            sites = await discover_indexers(
                self.indexer_loader, self.indexer_status_loader, deadline=deadline,
            )
        except TimeoutError:
            sites = None
        discovered_at = loop.time()
        if sites and sites.label:
            presentation["text"] += "\n" + sites.label
        stored["identity_presentation"] = deepcopy(presentation)
        if sites and sites.empty:
            return await self._stop_without_indexers(
                plan_id, stored, None if stored.get("identity_segment_sealed") else presentation,
            )
        stored["release_search_phase"] = "identity_delivery"
        if not stored.get("identity_segment_sealed"):
            if stored["operation_id"] in self.operations:
                await self._report_operation(
                    stored["operation_id"],
                    state="running",
                    stage="identity_confirmation",
                    status_text=presentation["text"],
                    control="cancel",
                    details={"photo_url": presentation["photo_url"], "identity_confirmed": True},
                )
            try:
                await self._seal_operation_segment(
                    stored["operation_id"],
                    "identity",
                )
            except Exception as exc:
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "search_identity_segment status=failed "
                        f"error_code={getattr(exc, 'code', type(exc).__name__)} "
                        f"error_type={type(exc).__name__}"
                    )
                raise FeatureError(
                    "identity_delivery_failed",
                    "Host did not seal the confirmed media identity",
                ) from exc
            stored["identity_segment_sealed"] = True
            stored.pop("candidate_return", None)
            stored.pop("edition_scope_contract", None)
        if stored["operation_id"] in self.operations:
            await self._report_operation(
                stored["operation_id"],
                state="running",
                stage="prowlarr_search",
                status_text="正在搜索片源…",
                control="cancel",
                details=(self._prowlarr_status_details(
                    stored["operation_id"]
                ) | {"telegram_visibility": "silent"}),
            )
        stored["release_search_phase"] = "prowlarr_query"
        evidence = contract.get("evidence") or {}
        if isinstance(evidence.get("source_links"), list):
            queries = build_prowlarr_query_chain(
                contract,
                str(plan.get("raw_query") or ""),
            )
        else:
            queries = self._english_prowlarr_queries(plan, contract)
        media_type = str(
            (contract.get("retrieval") or {}).get("media_type")
            or (contract.get("placement") or {}).get("library_type")
            or ""
        )
        log_search_event(
            runtime_context.logger,
            "search.prowlarr_query_built",
            search_session_id=plan_id,
            queries=queries,
            media_type=media_type,
            scope=(contract.get("retrieval") or {}).get("scope"),
            title_policy=(contract.get("identity") or {}).get(
                "search_title_policy"
            ),
            year=(contract.get("identity") or {}).get("year"),
        )
        stored["private_confirmed_contract"] = contract
        stored["confirmed_contract"] = public_contract
        stored["active_prowlarr_queries"] = list(queries)
        stored["release_search_phase"] = "prowlarr_request"
        if sites is None:
            return self._query_recovery(plan_id, "获取站点列表超时。请稍后重试。")
        deadline += loop.time() - discovered_at
        if sites.available is not None:
            return await self._confirm_and_search_indexers(
                plan_id,
                stored,
                queries,
                media_type,
                contract,
                sites.available,
                deadline=deadline,
            )
        return await self._confirm_and_search_aggregate(
            plan_id,
            stored,
            queries,
            media_type,
            contract,
            indexer_list_error=sites.error,
            deadline=deadline,
        )

    @staticmethod
    def _query_recovery(plan_id, message):
        return {
            "actions": [{
                "kind": "edit_message",
                "text": message,
                "data": {"keyboard": [[{
                    "text": "重试搜索",
                    "callback_data": f"search:confirm:{plan_id}",
                }], [{
                    "text": "退出",
                    "callback_data": f"search:cancel:{plan_id}",
                }]]},
            }],
            "session": {"state": "close"},
        }

    async def _confirm_and_search_aggregate(
        self,
        plan_id: str,
        stored: dict,
        queries: list[str],
        media_type: str,
        contract: dict,
        *,
        deadline: float,
        indexer_list_error: str = "",
    ) -> dict:
        tasks = [
            asyncio.create_task(
                asyncio.to_thread(
                    self.release_search,
                    query,
                    media_type,
                )
            )
            for query in queries
        ]
        stored["indexer_tasks"] = list(tasks)
        try:
            remaining = max(0, deadline - asyncio.get_running_loop().time())
            _, pending = await asyncio.wait(tasks, timeout=remaining)
            for task in pending:
                task.cancel()
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            stored["indexer_tasks"] = []
        raw_items = []
        errors = {}
        successful_queries = 0
        for query, task, outcome in zip(queries, tasks, outcomes):
            if task in pending:
                outcome = ProwlarrRequestError("查询超时，请稍后重试。", kind="timeout", retryable=True)
            if isinstance(outcome, BaseException):
                error = self._prowlarr_error(outcome)
                errors[query] = error
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "prowlarr_search_failed "
                        f"query={query!r} media_type={media_type} "
                        f"error={json.dumps(error, ensure_ascii=False)}"
                    )
                continue
            successful_queries += 1
            batch = outcome if isinstance(outcome, list) else []
            raw_items.extend(
                item for item in batch if isinstance(item, dict)
            )
            if runtime_context.logger:
                runtime_context.logger.info(
                    "prowlarr_search_variant "
                    f"query={query!r} media_type={media_type} "
                    f"raw={len(batch)}"
                )
        if not successful_queries:
            error = self._all_query_variants_error(queries, errors)
            return self._query_recovery(plan_id, _query_failure_hint(error))
        try:
            async with asyncio.timeout_at(deadline):
                indexer_summary = await asyncio.to_thread(self.indexer_summary, raw_items)
        except Exception as exc:
            indexer_summary = {
                "enabled_indexers": [],
                "result_sources": {},
                "down_indexers": [],
                "error": f"{type(exc).__name__}: {exc}",
            }
        if indexer_list_error:
            existing_error = str(indexer_summary.get("error") or "")
            indexer_summary["error"] = "；".join(
                value
                for value in (indexer_list_error, existing_error)
                if value
            )
        indexer_summary["final"] = True
        return self._finalize_release_results(
            plan_id,
            stored,
            " | ".join(queries),
            contract,
            raw_items,
            indexer_summary,
        )

    @staticmethod
    def _prowlarr_error(exc: Exception) -> dict:
        if isinstance(exc, ProwlarrRequestError):
            return exc.as_dict()
        return {
            "kind": "unexpected_error",
            "http_status": 0,
            "message": f"{type(exc).__name__}: {exc}",
            "retryable": False,
        }

    @staticmethod
    def _all_query_variants_error(
        queries: list[str],
        errors: dict[str, dict],
    ) -> dict:
        ordered = [
            errors[query]
            for query in queries
            if query in errors
        ]
        if len(queries) == 1 and ordered:
            return dict(ordered[0])
        first = ordered[0] if ordered else {
            "kind": "unexpected_error",
            "http_status": 0,
            "message": "unknown error",
            "retryable": False,
        }
        messages = [
            str(errors[query].get("message") or "unknown error")
            for query in queries
            if query in errors
        ]
        return {
            "kind": str(first.get("kind") or "unexpected_error"),
            "http_status": int(first.get("http_status") or 0),
            "message": "all query variants failed: " + "; ".join(messages),
            "retryable": bool(ordered) and all(
                bool(error.get("retryable")) for error in ordered
            ),
        }

    def _release_limit(self) -> int:
        try:
            configured_limit = int(
                (((self.config.get("search") or {}).get("prowlarr") or {})
                 .get("result_limit") or MAX_RELEASES_PER_RESOLUTION)
            )
        except (TypeError, ValueError):
            configured_limit = MAX_RELEASES_PER_RESOLUTION
        return min(MAX_RELEASES_PER_RESOLUTION, max(1, configured_limit))

    def _global_prowlarr_timeout(self) -> float:
        value = (
            ((self.config.get("search") or {}).get("prowlarr") or {})
            .get("timeout", 200)
        )
        try:
            return max(1, float(value))
        except (TypeError, ValueError):
            return 200

    def _first_wave_indexer_ids(self) -> list[int]:
        raw = (
            ((self.config.get("search") or {}).get("prowlarr") or {})
            .get("first_wave_indexer_ids", [])
        )
        if not isinstance(raw, (list, tuple)):
            return []
        result = []
        for value in raw:
            if isinstance(value, bool):
                continue
            if isinstance(value, float) and not value.is_integer():
                continue
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in result:
                result.append(value)
        return result

    def _prowlarr_wave_delay(self) -> float:
        raw = (
            ((self.config.get("search") or {}).get("prowlarr") or {})
            .get("wave_delay", 1.5)
        )
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return 1.5
        if not math.isfinite(value):
            return 1.5
        return min(30.0, max(0.0, value))

    def _prowlarr_indexer_scores(self) -> dict:
        scores = (
            ((self.config.get("search") or {}).get("scoring") or {})
            .get("indexer_scores", {})
        )
        return dict(scores) if isinstance(scores, dict) else {}

    def _update_release_results(
        self,
        stored: dict,
        raw_items,
        contract: dict,
    ):
        stored["release_search_phase"] = "release_processing"
        window = stored.get("_release_window")
        if window is not None and self.release_rank is rank_releases and window.contract is contract:
            gate, results = window.update(raw_items, len(raw_items))
            scored = None if window.shared_url else window.scores
        else:
            deduplicated, _ = confirmed_releases(raw_items, contract)
            gate = gate_releases(deduplicated, contract)
            results = self.release_rank(list(gate.eligible), len(gate.eligible))
            scored = None
        results = self._display_ranked_releases(stored, results, scored=scored)
        if runtime_context.logger:
            log_search_event(
                runtime_context.logger,
                "search.release_gate_evaluated",
                search_session_id=str(
                    contract.get("metadata_id") or ""
                ),
                queries=stored.get("active_prowlarr_queries") or [],
                media_type=(contract.get("retrieval") or {}).get(
                    "media_type"
                ),
                scope=(contract.get("retrieval") or {}).get("scope"),
                raw_count=len(raw_items or []),
                deduplicated_count=gate.raw_count,
                eligible_count=len(gate.eligible),
                rejections=gate.rejection_counts,
            )
        stored["gate_report"] = gate
        return gate, results

    def _display_ranked_releases(self, stored, ranked, *, scored=None):
        # Keep the full scoring order for edition changes and failed-link replacements.
        stored["_ranked_releases"] = ranked
        # A rank change alone must not invalidate a button already delivered.
        # Refresh its facts and drop it if later evidence disqualifies it.
        previous = stored.get("release_by_id") or {}
        if option := stored.get("selected_edition"):
            ranked = [item for item in ranked if matches_edition(item, option)]
            scored = None
        retained = {}
        if previous:
            if scored is not None:
                retained = {key: scored[key] for key in previous if key in scored}
            else:
                retained = {key: item for item in ranked if (key := stable_release_id(item)) in previous}
        results = display_versions(ranked, self._release_limit())
        for item in results:
            retained[stable_release_id(item)] = item
        stored["release_by_id"] = retained
        stored["results"] = results
        return results

    def _finalize_release_results(
        self,
        plan_id: str,
        stored: dict,
        query: str,
        contract: dict,
        raw_items,
        indexer_summary: dict,
        *,
        ranked=None,
    ) -> dict:
        if ranked is None:
            self._update_release_results(stored, raw_items, contract)
        stored["indexer_summary"] = indexer_summary
        view = self._release_view(plan_id, stored, fallback=query)
        if not stored.get("results") and not stored.get("_ranked_releases"):
            self._release_plan(plan_id)
            return self._closed(view["text"])
        return {"actions": [{"kind": "edit_message", **view}]}

    async def _confirm_and_search_indexers(
        self,
        plan_id: str,
        stored: dict,
        queries: list[str],
        media_type: str,
        contract: dict,
        indexers,
        *,
        deadline: float,
    ) -> dict:
        first_wave, remaining_wave = plan_prowlarr_waves(
            indexers,
            explicit_ids=self._first_wave_indexer_ids(),
            indexer_scores=self._prowlarr_indexer_scores(),
        )
        normalized_indexers = [*first_wave, *remaining_wave]
        if not normalized_indexers:
            return await self._stop_without_indexers(plan_id, stored)
        enabled_names = [item["name"] for item in normalized_indexers]
        wave_by_indexer_id = {
            item["id"]: "first" for item in first_wave
        } | {
            item["id"]: "tail" for item in remaining_wave
        }
        wave_indexer_ids = {
            "first": {item["id"] for item in first_wave},
            "tail": {item["id"] for item in remaining_wave},
        }
        completed_wave_indexer_ids = {"first": set(), "tail": set()}
        raw_items = []
        if self.release_rank is rank_releases:
            stored["_release_window"] = IncrementalReleases(contract)
        ranked = None
        ranked_count = -1
        down_indexers = []
        completed = 0
        started = time.monotonic()
        timeout = max(0, deadline - asyncio.get_running_loop().time())
        task_count = len(normalized_indexers) * len(queries)
        semaphore = asyncio.Semaphore(min(12, max(1, task_count)))

        async def search_variant(item: dict, query: str):
            async with semaphore:
                return await asyncio.to_thread(
                    self.indexer_search,
                    query,
                    media_type,
                    item["id"],
                )

        tasks = {}
        pending = set()
        states = {
            item["id"]: {
                "item": item,
                "remaining": len(queries),
                "completed_queries": set(),
                "successful_queries": 0,
                "errors": {},
                "finalized": False,
            }
            for item in normalized_indexers
        }

        def finalize_indexer(state: dict) -> None:
            nonlocal completed
            if state["finalized"] or state["remaining"] > 0:
                return
            state["finalized"] = True
            completed += 1
            wave = wave_by_indexer_id[state["item"]["id"]]
            completed_wave_indexer_ids[wave].add(state["item"]["id"])
            if (
                wave_indexer_ids[wave]
                and completed_wave_indexer_ids[wave]
                == wave_indexer_ids[wave]
            ):
                self._log_measurement(
                    "search.prowlarr.wave.completed",
                    search_session_id=plan_id,
                    duration_ms=max(
                        0,
                        round((time.monotonic() - started) * 1000),
                    ),
                    wave=wave,
                    indexer_count=len(wave_indexer_ids[wave]),
                    query_count=len(queries),
                    raw_count=len(raw_items),
                    status_class="completed",
                )
            if state["successful_queries"]:
                return
            error = self._all_query_variants_error(
                queries,
                state["errors"],
            )
            down_indexers.append({
                "source": state["item"]["name"],
                **error,
            })

        stored["indexer_tasks"] = []

        def launch_wave(wave) -> None:
            for item in wave:
                for query in queries:
                    task = asyncio.create_task(
                        search_variant(item, query)
                    )
                    tasks[task] = (item, query)
                    pending.add(task)
                    stored["indexer_tasks"].append(task)

        launch_wave(first_wave)
        stored["selection_frozen"] = False
        stored["last_incremental_report"] = 0.0
        remaining_launched = not bool(remaining_wave)
        wave_timer = (
            asyncio.create_task(
                asyncio.sleep(max(
                    0.0,
                    self._prowlarr_wave_delay()
                    - (time.monotonic() - started),
                ))
            )
            if remaining_wave
            else None
        )
        stored["wave_launcher_task"] = wave_timer
        incremental_report_task = None
        incremental_report_dirty = False
        stored["incremental_report_task"] = None
        first_wave_ids = {item["id"] for item in first_wave}
        global_timed_out = False

        async def cancel_wave_timer() -> None:
            nonlocal wave_timer
            if wave_timer is None:
                stored["wave_launcher_task"] = None
                return
            if not wave_timer.done():
                wave_timer.cancel()
            await asyncio.gather(wave_timer, return_exceptions=True)
            wave_timer = None
            stored["wave_launcher_task"] = None

        async def settle_incremental_report(
            *,
            cancel: bool = False,
        ) -> None:
            nonlocal incremental_report_task
            task = incremental_report_task
            if task is None:
                stored["incremental_report_task"] = None
                return
            actively_cancelled = cancel and not task.done()
            if actively_cancelled:
                task.cancel()
            outcome = await asyncio.gather(task, return_exceptions=True)
            incremental_report_task = None
            stored["incremental_report_task"] = None
            error = outcome[0] if outcome else None
            if not isinstance(error, BaseException):
                return
            if (
                actively_cancelled
                and isinstance(error, asyncio.CancelledError)
            ):
                return
            raise error

        def schedule_incremental_report() -> None:
            nonlocal incremental_report_dirty, incremental_report_task
            if (
                incremental_report_task is not None
                or not incremental_report_dirty
            ):
                return
            incremental_report_dirty = False
            incremental_report_task = asyncio.create_task(
                self._report_incremental_releases(
                    plan_id,
                    stored,
                    " | ".join(queries),
                )
            )
            stored["incremental_report_task"] = incremental_report_task

        def launch_remaining() -> None:
            nonlocal remaining_launched
            if remaining_launched:
                return
            launch_wave(remaining_wave)
            remaining_launched = True

        try:
            while (
                (pending or wave_timer is not None)
                and not stored.get("selection_frozen")
            ):
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    done = set()
                else:
                    waiters = set(pending)
                    if wave_timer is not None:
                        waiters.add(wave_timer)
                    if incremental_report_task is not None:
                        waiters.add(incremental_report_task)
                    done, _still_waiting = await asyncio.wait(
                        waiters,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                if (
                    incremental_report_task is not None
                    and incremental_report_task.done()
                ):
                    await settle_incremental_report()
                if not done:
                    global_timed_out = True
                    timeout_error = {
                        "message": (
                            "超过 Prowlarr 全局搜索超时"
                            f"（{int(self._global_prowlarr_timeout())} 秒）"
                        ),
                        "kind": "timeout",
                        "http_status": 0,
                        "retryable": True,
                    }
                    for task in pending:
                        task.cancel()
                    for state in states.values():
                        for query in queries:
                            if query in state["completed_queries"]:
                                continue
                            state["completed_queries"].add(query)
                            state["errors"][query] = dict(timeout_error)
                        state["remaining"] = 0
                        finalize_indexer(state)
                    await cancel_wave_timer()
                    break
                if stored.get("selection_frozen"):
                    break
                timer_fired = bool(
                    wave_timer is not None and wave_timer in done
                )
                if timer_fired:
                    completed_timer = wave_timer
                    wave_timer = None
                    stored["wave_launcher_task"] = None
                    await asyncio.gather(
                        completed_timer,
                        return_exceptions=True,
                    )
                done_tasks = [task for task in done if task in tasks]
                pending.difference_update(done_tasks)
                if done_tasks:
                    incremental_report_dirty = True
                for task in done_tasks:
                    item, query = tasks[task]
                    state = states[item["id"]]
                    state["remaining"] -= 1
                    state["completed_queries"].add(query)
                    try:
                        batch = task.result()
                    except asyncio.CancelledError:
                        if stored.get("selection_frozen"):
                            continue
                        raise
                    except Exception as exc:
                        error = self._prowlarr_error(exc)
                        state["errors"][query] = error
                        if runtime_context.logger:
                            runtime_context.logger.warning(
                                "prowlarr_indexer_search_failed "
                                f"query={query!r} media_type={media_type} "
                                f"indexer={item['name']!r} "
                                f"error={json.dumps(error, ensure_ascii=False)}"
                            )
                        finalize_indexer(state)
                        continue
                    state["successful_queries"] += 1
                    batch = batch if isinstance(batch, list) else []
                    if runtime_context.logger:
                        runtime_context.logger.info(
                            "prowlarr_indexer_search "
                            f"query={query!r} media_type={media_type} "
                            f"indexer={item['name']!r} raw={len(batch)}"
                        )
                    for raw_item in batch or []:
                        if not isinstance(raw_item, dict):
                            continue
                        normalized = dict(raw_item)
                        normalized["_public_indexer"] = (
                            item.get("public") is True
                            and str(normalized.get("indexer_id") or item["id"]) == str(item["id"])
                        )
                        normalized["indexer"] = (
                            str(normalized.get("indexer") or "").strip()
                            or item["name"]
                        )
                        raw_items.append(normalized)
                    finalize_indexer(state)
                # This list is append-only for one search. Timers and failed
                # indexers affect progress, but do not change the ranking.
                if len(raw_items) != ranked_count:
                    ranked = self._update_release_results(stored, raw_items, contract)
                    ranked_count = len(raw_items)
                _, results = ranked
                first_wave_complete = bool(first_wave_ids) and all(
                    states[indexer_id]["finalized"]
                    for indexer_id in first_wave_ids
                )
                if not remaining_launched and (
                    timer_fired
                    or (first_wave_complete and not results)
                ):
                    if not timer_fired:
                        await cancel_wave_timer()
                    launch_remaining()
                search_incomplete = bool(
                    pending
                    or (remaining_wave and not remaining_launched)
                )
                summary = self._incremental_indexer_summary(
                    enabled_names,
                    raw_items,
                    down_indexers,
                    completed,
                    final=not search_incomplete,
                )
                stored["indexer_summary"] = summary
                if results and search_incomplete:
                    schedule_incremental_report()
            await settle_incremental_report(
                cancel=bool(
                    stored.get("selection_frozen")
                    or global_timed_out
                ),
            )
            last_report = float(stored.get("last_incremental_report") or 0)
            if last_report:
                delay = 1.25 - (time.monotonic() - last_report)
                if delay > 0:
                    await asyncio.sleep(delay)
        finally:
            stored.pop("_release_window", None)
            await cancel_wave_timer()
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            stored["indexer_tasks"] = []
            await settle_incremental_report(cancel=True)

        summary = self._incremental_indexer_summary(
            enabled_names,
            raw_items,
            down_indexers,
            len(normalized_indexers),
            final=True,
        )
        stored["indexer_summary"] = summary
        return self._finalize_release_results(
            plan_id,
            stored,
            " | ".join(queries),
            contract,
            raw_items,
            summary,
            ranked=ranked if ranked_count == len(raw_items) else None,
        )

    @staticmethod
    def _incremental_indexer_summary(
        enabled_names,
        raw_items,
        down_indexers,
        completed,
        *,
        final,
    ) -> dict:
        result_sources = Counter(
            str(item.get("indexer") or "未知").strip() or "未知"
            for item in raw_items
            if isinstance(item, dict)
        )
        return {
            "enabled_indexers": list(enabled_names),
            "result_sources": dict(result_sources),
            "down_indexers": deepcopy(down_indexers),
            "error": "",
            "completed_indexers": int(completed),
            "total_indexers": len(enabled_names),
            "final": bool(final),
        }

    async def _report_incremental_releases(
        self,
        plan_id,
        stored,
        query,
    ):
        now = time.monotonic()
        last_report = float(stored.get("last_incremental_report") or 0)
        if last_report and now - last_report < 1.25:
            return
        view = self._release_view(plan_id, stored, fallback=query, running=True)
        await self._report_operation(
            stored["operation_id"],
            state="running",
            stage="prowlarr_search",
            status_text=view["text"],
            control="cancel",
            details=view["data"],
        )
        stored["last_incremental_report"] = time.monotonic()

    def _remove_unresolvable_release(
        self,
        plan_id: str,
        stored: dict,
        release_id: str,
        error_kind: str,
    ) -> dict:
        notice = {
            "ambiguous_magnet": "无法从多条磁力链接中确认所选片源，已跳过。",
            "magnet_mismatch": "链接与所选片源不符，已移除此片源。",
            "timeout": "获取下载链接超时，已移除此片源。",
        }.get(error_kind, "链接不可用，已移除此片源。")
        if stored.get("kind") == "raw":
            return self.raw_search.remove_release(plan_id, stored, release_id, notice)
        # A failed link removes only this release. Refill from the complete
        # ranking, even for works without an edition menu.
        remaining = [
            item for item in stored["_ranked_releases"]
            if stable_release_id(item) != release_id
        ]
        stored["release_by_id"] = {}
        self._display_ranked_releases(stored, remaining)
        stored["selection_frozen"] = False
        stored.pop("selected_release_id", None)
        stored.pop("library_review", None)
        stored.pop("library_notice", None)
        if runtime_context.logger:
            runtime_context.logger.warning(
                "search_release_resolution "
                "status=removed "
                f"plan_id={sanitize_log_value(plan_id, max_chars=80)} "
                f"release_id={sanitize_log_value(release_id, max_chars=80)} "
                f"error_kind={sanitize_log_value(error_kind, max_chars=120)} "
                f"remaining={len(remaining)}"
            )
        view = self._release_view(plan_id, stored)
        if remaining:
            view["text"] = notice + "\n" + view["text"]
        elif error_kind == "ambiguous_magnet":
            view["text"] = notice + "\n没有其他片源。退出后重搜。"
        else:
            view["text"] = "没有可用下载链接。退出后重搜。"
        return {
            "actions": [{"kind": "edit_message", **view}],
            "release_resolution_recovered": True,
        }

    async def _submit_release(
        self,
        plan_id: str,
        stored: dict,
        release_id: str,
        operation_id: str,
    ) -> dict:
        try:
            item = (stored.get("release_by_id") or {})[release_id]
        except KeyError:
            raise FeatureError("invalid_release", "selected release is invalid") from None
        operation = self.operations[operation_id]
        expected = expected_info_hash(item)
        error_kind = "magnet_missing"
        try:
            async with asyncio.timeout(self._global_prowlarr_timeout()):
                link = await asyncio.to_thread(self.release_resolver, item)
        except Exception as exc:
            link = ""
            if isinstance(exc, TimeoutError):
                error_kind = "timeout"
            elif isinstance(exc, ProwlarrRequestError):
                error_kind = exc.kind
            else:
                error_kind = type(exc).__name__
        if operation.get("state") in {"cancelling", "cancelled", "interrupted"}:
            raise asyncio.CancelledError
        resolved = submission_info_hash(link)
        if not resolved or (expected and resolved != expected):
            if resolved:
                error_kind = "magnet_mismatch"
            return self._remove_unresolvable_release(plan_id, stored, release_id, error_kind)
        contract = (
            None if stored.get("kind") == "raw"
            else deepcopy(stored["confirmed_contract"])
        )
        if not operation.get("search_segment_sealed"):
            await self._report_operation(
                operation_id,
                state="running",
                stage="submitting_download",
                status_text="正在提交 115 下载…",
                control="cancel",
                details={},
            )
            await self._seal_operation_segment(operation_id, "search")
            operation["search_segment_sealed"] = True
        if operation.get("state") in {"cancelling", "cancelled", "interrupted"}:
            raise asyncio.CancelledError
        handoff = operation.get("handoff_operation")
        if not isinstance(handoff, dict):
            handoff = self._advance_operation(
                operation_id,
                state="handed_off",
                stage="submitting_download",
                status_text="已提交下载",
                control="cancel",
                next_plugin_id="download",
            )
            operation["handoff_operation"] = deepcopy(handoff)
        try:
            response = await self.host.report_operation(handoff)
        except Exception as exc:
            if _ambiguous_host_report_error(exc):
                operation["handoff_pending"] = True
            raise
        if not isinstance(response, dict) or response.get("accepted") is not True:
            if (
                isinstance(response, dict)
                and response.get("error_code")
                == "handoff_target_unavailable"
                and response.get("target_plugin_id") == "download"
            ):
                operation.pop("handoff_operation", None)
                await self._report_operation(
                    operation_id,
                    state="failed",
                    stage="submitting_download",
                    status_text="未提交下载，请在 /plugin 启用 115 下载。",
                    control="",
                )
                raise FeatureError(
                    "handoff_target_unavailable",
                    "download Feature is not active",
                )
            operation.update({
                "state": "interrupted",
                "status_text": "未提交下载。",
                "control": "",
                "next_plugin_id": "",
            })
            raise FeatureError(
                "operation_rejected",
                "Host rejected search handoff ownership",
            )
        operation["handoff_pending"] = False
        if operation.get("state") != "handed_off":
            raise asyncio.CancelledError
        try:
            metadata = {"media_metadata": contract} if contract is not None else {}
            if contract is not None:
                if "library_review" in stored:
                    metadata["library_review"] = deepcopy(stored["library_review"])
                context = build_subtitle_context(
                    stored.get("private_confirmed_contract") or {},
                    stored.get("selected_candidate") or {},
                )
                if any(context.values()) or (contract.get("scope") or {}).get("kind") == "episode_range":
                    metadata["subtitle_context"] = context
            result = await self.host.call_capability(
                "download.provider",
                "submit",
                {
                    "link": link,
                    "selected_path": stored["selected_path"],
                    "chat_id": stored["owner"][0],
                    "user_id": stored["owner"][1],
                    "operation_id": operation_id,
                    "operation_revision": handoff["revision"],
                    **metadata,
                    "release": {
                        "title": item.get("title") or "",
                        "indexer": item.get("indexer") or "",
                        "size": item.get("size") or 0,
                    },
                },
                deadline=30,
                idempotency_key=f"{plan_id}:release:{release_id}",
            )
        except Exception as exc:
            await self._report_operation(
                operation_id,
                state="failed",
                stage="submitting_download",
                status_text="提交结果未知，请先查看 115 离线任务。",
                control="",
            )
            raise
        operation["handoff_completed"] = True
        self._release_plan(plan_id)
        return {
            "actions": [{
                "kind": "edit_message",
                "text": "已提交下载",
            }]
        }

    async def _seal_search_stage(
        self,
        operation_id: str,
        milestone_id: str,
    ) -> None:
        for attempt in range(3):
            try:
                response = await self.host.seal_operation_stage(
                    operation_id,
                    milestone_id,
                    "已提交下载",
                    deadline=45,
                )
            except Exception as exc:
                if not _ambiguous_milestone_error(exc) or attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (2 ** attempt))
                continue
            if isinstance(response, dict) and (
                response.get("accepted") is True
                or response.get("duplicate") is True
            ):
                return
            raise FeatureError(
                "stage_seal_failed",
                "Host did not seal the completed search stage",
            )

    async def _seal_operation_segment(
        self,
        operation_id: str,
        role: str,
    ) -> None:
        for attempt in range(3):
            try:
                response = await self.host.seal_operation_segment(
                    operation_id,
                    role,
                    deadline=45,
                )
            except Exception as exc:
                if not _ambiguous_milestone_error(exc) or attempt == 2:
                    raise
                await asyncio.sleep(0.25 * (2 ** attempt))
                continue
            if isinstance(response, dict) and (
                response.get("accepted") is True
                or response.get("duplicate") is True
                or response.get("state") == "sealed"
            ):
                return
            raise FeatureError(
                "operation_seal_failed",
                f"Host did not accept the {role} segment seal",
            )

    @property
    def _douban_config(self) -> dict:
        return (self.config.get("metadata") or {}).get("douban") or {}

    def _cached_douban_title(
        self, identity: ConfirmedIdentity, *, preview: bool = False,
    ) -> tuple[str, dict | None]:
        config = self._douban_config
        if not config.get("enable", True) or float(config.get("cache_ttl", 900)) <= 0:
            return "", None
        key = work_title_cache_key(identity, config)
        if not key:
            return "", None
        # Preliminary matches can be displayed again but cannot authorize a name.
        namespaces = ("douban_title", "douban_preview") if preview else ("douban_title",)
        for namespace in namespaces:
            cached = self.content_cache.get(namespace, key)
            if cached is None:
                continue
            try:
                record = verified_title_record(cached, identity)
            except CandidateLocaleError:
                # A newer explicit cross-site ID takes precedence over old bindings.
                self.content_cache.delete(namespace, key)
                continue
            if preview:
                record["cover_url"] = cached.get("cover_url")
            return key, record
        return key, None

    async def _lookup_douban_title(self, identity: ConfirmedIdentity) -> dict:
        """Share raw reads between preview and selection, then verify per identity."""
        config = self._douban_config
        if not config.get("enable", True):
            raise CandidateLocaleError("disabled")
        subject = identity.external_ids.get("douban_subject")
        title = identity.english_title or identity.original_title
        if identity.media_type not in {"movie", "series"} or not (subject or title):
            raise CandidateLocaleError("missing_identity")
        query = _text(f"{title} {identity.year}")

        def fetch():
            if subject:
                options = {
                    key: config[key] for key in ("timeout", "cache_ttl", "max_concurrency")
                    if key in config
                }
                return asyncio.to_thread(lookup_douban_subject, subject, **options)
            return asyncio.to_thread(self._douban_provider, {"source_queries": {"douban": [query]}})

        def select(raw):
            if subject:
                raw = {"status": "ok", "facts": [raw]}
            fact = select_unique_douban_fact(raw, identity)
            if not fact:
                status = raw.get("status") if isinstance(raw, dict) else None
                raise CandidateLocaleError("not_bound" if status == "ok" else status or "unavailable")
            record = verified_title_record(fact, identity)
            return {
                **fact,
                "chinese_title": record["chinese_title"],
                "douban_title_raw": record["douban_title_raw"],
                "season_number": record["season_number"],
            }

        def cacheable(raw):
            if float(config.get("cache_ttl", 900)) <= 0:
                return False
            try:
                select(raw)
            except (CandidateLocaleError, TypeError, AttributeError):
                return False
            return True

        raw = await self._run_source_request(
            provider="douban", purpose="presentation_locale",
            media_type=identity.media_type, scope="work", season_number=None, episode_number=None,
            identity=f"douban_subject:{subject}" if subject else f"query:{query}",
            fetch=fetch, cacheable=cacheable,
            max_cache_ttl=float(config.get("cache_ttl", 900)),
        )
        return select(raw)

    async def _confirm_chinese_title(
        self, candidate: dict, preview: dict, *, metadata_id: str,
    ) -> dict:
        """Only the selected work gets a separate bounded naming lookup."""
        config = self._douban_config
        if not candidate.get("metadata_hydrated") or not config.get("enable", True):
            return candidate
        contract = candidate.get("media_metadata") or {}
        if not contract.get("identity") or contract.get("confirmed"):
            return candidate
        # Exact Douban anchors have already been read and verified by hydration.
        if any(link.get("provider") == "douban" for link in candidate.get("source_links") or ()):
            return candidate
        self._measurement_session_id.set(metadata_id)
        started = time.monotonic()
        result = candidate
        try:
            identity = work_title_identity(
                self._candidate_confirmed_identity(candidate),
                self._candidate_confirmed_identity(preview),
            )
            key, record = self._cached_douban_title(identity)
            if record is not None:
                outcome = "cache_hit"
            else:
                fact = await asyncio.wait_for(
                    self._lookup_douban_title(identity),
                    timeout=float(config.get("timeout") or 10),
                )
                record = verified_title_record(fact, identity)
                outcome = "verified"
            result = apply_confirmed_title(candidate, record)
            if key and outcome == "verified":
                self.content_cache.put("douban_title", key, record, float(config.get("cache_ttl", 900)))
        except asyncio.TimeoutError:
            outcome = "timeout"
        except CandidateLocaleError as exc:
            outcome = exc.code
        except Exception as exc:
            # Optional locale failures must not invalidate a verified work.
            outcome = type(exc).__name__
        self._log_measurement(
            "search.confirmed_locale", search_session_id=metadata_id,
            duration_ms=round((time.monotonic() - started) * 1000),
            provider="douban", outcome=outcome,
        )
        return result

    async def _localize_exact_douban_candidates(
        self,
        plan: dict,
        *,
        plan_id: str,
    ) -> dict:
        if not isinstance(plan, dict) or not self._douban_config.get("enable", True):
            return plan
        self._measurement_session_id.set(plan_id)
        snapshot = deepcopy(plan)
        try:
            localized = await asyncio.wait_for(
                self._collect_douban_candidate_localizations(
                    deepcopy(snapshot), plan_id=plan_id,
                ),
                timeout=self.candidate_locale_timeout,
            )
        except asyncio.TimeoutError:
            # Cancel only our locale consumer. SourceScheduler shields shared
            # reads, whose bounded HTTP calls may still finish in their thread.
            # A late result cannot mutate the displayed plan. Selection has
            # its own bounded consumer and verifies the raw facts again.
            log_search_event(
                runtime_context.logger,
                "search.candidate_locale_budget_exhausted",
                search_session_id=plan_id,
                budget_seconds=self.candidate_locale_timeout,
            )
            return deepcopy(plan)
        return commit_candidate_localization(plan, snapshot, localized)

    async def _collect_douban_candidate_localizations(
        self,
        plan: dict,
        *,
        plan_id: str,
        cache_only: bool = False,
    ) -> dict:
        if not isinstance(plan, dict):
            return plan
        candidates = [
            deepcopy(value) for value in plan.get("candidates") or ()
            if isinstance(value, dict)
        ]
        if not candidates:
            return plan
        semaphore = asyncio.Semaphore(4)

        async def localize(index: int, candidate: dict):
            identity = work_title_identity(self._candidate_confirmed_identity(candidate))
            subject = identity.external_ids.get("douban_subject")
            if not subject and index >= 5:
                return index, candidate, "not_bound"
            try:
                key, fact = self._cached_douban_title(identity, preview=True)
                if fact is None:
                    if cache_only:
                        return index, candidate, "not_bound"
                    async with semaphore:
                        fact = await self._lookup_douban_title(identity)
                    if key:
                        record = verified_title_record(fact, identity)
                        record["cover_url"] = _text(fact.get("cover_url"))
                        self.content_cache.put(
                            "douban_preview", key, record, float(self._douban_config.get("cache_ttl", 900)),
                        )
                mode = fact["douban_match_mode"]
                localized = localize_candidate_from_verified_douban(candidate, fact, match_mode=mode)
                return index, localized, mode
            except CandidateLocaleError as exc:
                return index, candidate, exc.code
            except Exception:
                reason = "douban_exact_binding_failed" if subject else "douban_strong_fields_failed"
                return index, candidate, reason

        localized = await asyncio.gather(*(
            localize(index, candidate)
            for index, candidate in enumerate(candidates)
        ))
        for index, candidate, match_mode in localized:
            candidates[index] = candidate
            if match_mode != "not_bound":
                log_search_event(
                    runtime_context.logger,
                    "search.candidate_localized",
                    search_session_id=plan_id,
                    candidate_id=(
                        candidate.get("candidate_id")
                        or candidate.get("candidate_key")
                    ),
                    provider="douban",
                    match_mode=match_mode,
                )
        result = deepcopy(plan)
        result["candidates"] = candidates
        if candidates:
            result["media_metadata"] = deepcopy(
                candidates[0].get("media_metadata") or {}
            )
            result["prowlarr_queries"] = list(
                candidates[0].get("prowlarr_queries") or ()
            )
        summary = result.get("discovery_summary") or {}
        if summary and not cache_only:
            log_search_event(
                runtime_context.logger,
                "search.discovery_graph_completed",
                search_session_id=plan_id,
                **summary,
            )
        return result

    async def _build_plan(
        self,
        raw_query: str,
        plan_id: str,
        *,
        locked_identity: tuple[str, str] | None = None,
    ):
        key = cache_key({"version": 4, "query": normalized_query(raw_query),
                         "config": self.config, "lock": locked_identity})
        cached = self.content_cache.get("discovery", key)
        if cached is not None:
            self._log_measurement("search.content_cache.hit", search_session_id=plan_id,
                                  cache_kind="discovery")
            plan = rebind_metadata(cached, plan_id)
            if plan.get("entry_kind") == "text" and self._douban_config.get("enable", True):
                return await self._collect_douban_candidate_localizations(
                    plan, plan_id=plan_id, cache_only=True,
                )
            return plan
        result = await self._build_uncached_plan(raw_query, plan_id, locked_identity=locked_identity)
        if result.get("candidates") or result.get("media_metadata"):
            # Store the original provider labels. Localized previews have their own expiry.
            self.content_cache.put("discovery", key, result, 900)
        if result.get("entry_kind") == "text":
            return await self._localize_exact_douban_candidates(result, plan_id=plan_id)
        return result

    async def _build_uncached_plan(
        self, raw_query: str, plan_id: str, *, locked_identity=None,
    ):
        del locked_identity
        parsed = classify_search_input(raw_query)
        if parsed.kind in {"invalid_link", "unsupported_text"}:
            raise SearchPlanningError(parsed.reason)
        if parsed.kind in {"link", "resolvable_link"}:
            try:
                stable_link, fallback_title = await asyncio.to_thread(
                    resolve_shared_metadata_link,
                    parsed,
                )
                if stable_link is None:
                    if not fallback_title:
                        raise DirectLinkError("direct_link_invalid")
                    log_search_event(
                        runtime_context.logger,
                        "search.link_downgraded",
                        search_session_id=plan_id,
                        fallback_title=fallback_title,
                    )
                    return await asyncio.to_thread(
                        build_root_work_search_plan,
                        fallback_title,
                        plan_id,
                        self._wikipedia_provider,
                        enrich_wikidata_entities,
                        search_wikidata_entities,
                    )
                direct = await asyncio.to_thread(
                    resolve_direct_link,
                    stable_link,
                )
                log_search_event(
                    runtime_context.logger,
                    "search.link_resolved",
                    search_session_id=plan_id,
                    provider=direct.provider,
                    stable_identity=list(direct.stable_identity),
                    media_type=direct.media_type,
                    scope=direct.scope,
                )
            except DirectLinkError as exc:
                if (
                    getattr(exc, "code", "")
                    == "wikipedia_disambiguation"
                    and getattr(exc, "details", ())
                    and _text(exc.details[0])
                ):
                    return await asyncio.to_thread(
                        build_root_work_search_plan,
                        _text(exc.details[0]),
                        plan_id,
                        self._wikipedia_provider,
                        enrich_wikidata_entities,
                        search_wikidata_entities,
                    )
                raise SearchPlanningError(
                    getattr(exc, "code", str(exc)),
                    getattr(exc, "details", ()),
                ) from exc
            return build_direct_entity_plan(
                direct,
                raw_query=raw_query,
                plan_id=plan_id,
            )
        return await asyncio.to_thread(
            build_root_work_search_plan,
            raw_query,
            plan_id,
            self._wikipedia_provider,
            enrich_wikidata_entities,
            search_wikidata_entities,
        )

    @staticmethod
    async def _resolve_confirmed_tmdb(
        identity: ConfirmedIdentity,
        *,
        source_scheduler: SourceScheduler | None = None,
        purpose: str = "authoritative_scope",
    ) -> tuple[dict | None, str]:
        async def fetch_raw(request_identity: str, fetch, cacheable):
            if source_scheduler is None:
                return await fetch()
            return await source_scheduler.run(
                SourceRequestKey(
                    provider="tmdb",
                    purpose=purpose,
                    media_type=identity.media_type,
                    identity=request_identity,
                    scope=identity.requested_scope,
                    season_number=identity.season_number,
                    episode_number=None,
                ),
                fetch,
                cacheable=cacheable,
            )

        try:
            async def verified_detail(tmdb_id: str):
                detail = await fetch_raw(
                    f"detail:{identity.media_type}:{tmdb_id}",
                    lambda: asyncio.to_thread(
                        get_tmdb_entity,
                        identity.media_type,
                        tmdb_id,
                    ),
                    lambda value: _cacheable_tmdb_raw(
                        value,
                        identity,
                        require_https_cover=(purpose == "poster"),
                    ),
                )
                return select_unique_tmdb_fact({
                    "source": "tmdb",
                    "status": "ok" if detail else "not_found",
                    "facts": [detail] if isinstance(detail, dict) else [],
                }, identity)

            direct_tmdb_id = _text(identity.external_ids.get("tmdb"))
            if direct_tmdb_id:
                verified = await verified_detail(direct_tmdb_id)
                return (
                    (verified, "ok")
                    if verified
                    else (None, "not_found")
                )

            exact_sources = [
                (source, _text(identity.external_ids.get(source)))
                for source in ("imdb", "tvdb", "wikidata")
                if _text(identity.external_ids.get(source))
            ]
            for source, external_id in exact_sources:
                candidates = await fetch_raw(
                    f"find:{source}:{external_id}:{identity.media_type}",
                    lambda: asyncio.to_thread(
                        find_tmdb_by_external_id,
                        source,
                        external_id,
                        identity.media_type,
                    ),
                    lambda value: _cacheable_tmdb_raw(
                        value,
                        identity,
                        require_https_cover=(purpose == "poster"),
                    ),
                )
                selected = select_unique_tmdb_fact({
                    "source": "tmdb",
                    "status": "ok" if candidates else "not_found",
                    "facts": candidates[:5],
                }, identity)
                if selected is None:
                    continue
                tmdb_id = _text(
                    selected.get("tmdb_id")
                    or selected.get("id")
                    or (selected.get("external_ids") or {}).get("tmdb")
                )
                verified = await verified_detail(tmdb_id)
                if verified:
                    return verified, "ok"
            if exact_sources:
                return None, "not_found"

            query = build_tmdb_query(identity)
            if query is None:
                return None, "unavailable"
            candidates = await fetch_raw(
                (
                    f"search:{query['title']}:{query['media_type']}:"
                    f"{query['year']}"
                ),
                lambda: asyncio.to_thread(
                    search_tmdb,
                    query["title"],
                    query["media_type"],
                    query["year"],
                ),
                lambda value: _cacheable_tmdb_raw(
                    value,
                    identity,
                    require_https_cover=(purpose == "poster"),
                ),
            )
            result = {
                "source": "tmdb",
                "status": "ok" if candidates else "not_found",
                "facts": candidates[:5],
            }
            selected = select_unique_tmdb_fact(result, identity)
            if selected is None:
                return None, (
                    "not_unique" if candidates else "not_found"
                )
            tmdb_id = _text(
                selected.get("tmdb_id")
                or selected.get("id")
                or (selected.get("external_ids") or {}).get("tmdb")
            )
            verified = await verified_detail(tmdb_id)
            return (verified, "ok") if verified else (None, "not_found")
        except TmdbConfigError as exc:
            return None, exc.code
        except TmdbAuthenticationError:
            return None, "authentication_failed"
        except TmdbRequestError as exc:
            return None, exc.code
        except OSError:
            return None, "server_down"
        except Exception:
            return None, "unavailable"

    @staticmethod
    async def _resolve_confirmed_anilist(
        identity: ConfirmedIdentity,
        *,
        source_scheduler: SourceScheduler | None = None,
        purpose: str = "optional_peer",
    ) -> tuple[dict | None, str]:
        if not is_confirmed_japanese_animation(identity):
            return None, "not_applicable"
        query = build_anilist_query(identity)

        async def fetch_raw(request_identity: str, fetch, cacheable):
            if source_scheduler is None:
                return await fetch()
            return await source_scheduler.run(
                SourceRequestKey(
                    provider="anilist",
                    purpose=purpose,
                    media_type=identity.media_type,
                    identity=request_identity,
                    scope=identity.requested_scope,
                    season_number=identity.season_number,
                    episode_number=None,
                ),
                fetch,
                cacheable=cacheable,
            )

        try:
            anilist_id = _text(identity.external_ids.get("anilist"))
            mal_id = _text(identity.external_ids.get("myanimelist"))
            exact_lookups = []
            if anilist_id:
                exact_lookups.append((
                    "anilist",
                    anilist_id,
                    get_anilist_media,
                ))
            if mal_id:
                exact_lookups.append((
                    "myanimelist",
                    mal_id,
                    get_anilist_media_by_mal_id,
                ))
            for id_key, expected_id, lookup in exact_lookups:
                detail = await fetch_raw(
                    f"detail:{id_key}:{expected_id}",
                    lambda lookup=lookup, expected_id=expected_id: (
                        asyncio.to_thread(lookup, expected_id)
                    ),
                    lambda value, id_key=id_key, expected_id=expected_id: (
                        _cacheable_anilist_exact_raw(
                            value,
                            id_key=id_key,
                            expected_id=expected_id,
                            media_type=identity.media_type,
                        )
                    ),
                )
                if not isinstance(detail, dict):
                    continue
                if not _cacheable_anilist_exact_raw(
                    detail,
                    id_key=id_key,
                    expected_id=expected_id,
                    media_type=identity.media_type,
                ):
                    return None, "identity_conflict"
                selected = dict(detail)
                binding_source = (
                    "wikidata"
                    if _text(identity.external_ids.get("wikidata"))
                    else _text(identity.provider).casefold() or "confirmed"
                )
                selected["binding_method"] = (
                    f"{binding_source}_"
                    f"{'anilist_id' if id_key == 'anilist' else 'mal_id'}"
                )
                selected["binding_kind"] = (
                    "same_entity"
                    if (
                        _text(identity.provider).casefold() == "anilist"
                        and _text(identity.stable_id)
                        == _text(selected.get("anilist_id"))
                    )
                    else "root_to_entry"
                )
                return selected, "ok"
            if exact_lookups:
                return None, "not_found"

            if query is None:
                return None, "unavailable"
            candidates = await fetch_raw(
                f"search:{query['title']}:{query['year']}",
                lambda: asyncio.to_thread(
                    search_anilist,
                    query["title"],
                    query["year"],
                ),
                lambda value: _cacheable_anilist_raw(value, identity),
            )
            result = {
                "source": "anilist",
                "status": "ok" if candidates else "not_found",
                "facts": candidates[:5],
            }
            selected = select_unique_anilist_fact(result, identity)
            if selected is None:
                return None, (
                    "not_unique" if candidates else "not_found"
                )
            anilist_id = _text(
                selected.get("anilist_id")
                or selected.get("id")
                or (selected.get("external_ids") or {}).get("anilist")
            )
            detail = await fetch_raw(
                f"detail:{anilist_id}",
                lambda: asyncio.to_thread(
                    get_anilist_media,
                    anilist_id,
                ),
                lambda value: _cacheable_anilist_raw(value, identity),
            )
            verified = select_unique_anilist_fact({
                "source": "anilist",
                "status": "ok" if detail else "not_found",
                "facts": [detail] if isinstance(detail, dict) else [],
            }, identity)
            if verified is None:
                return None, "not_found"
            verified["binding_method"] = "title_year_media_type"
            verified["binding_kind"] = "root_to_entry"
            return verified, "ok"
        except AniListConfigError as exc:
            return None, exc.code
        except AniListRequestError as exc:
            return None, exc.code
        except OSError:
            return None, "server_down"
        except Exception:
            return None, "unavailable"

    @staticmethod
    def _candidate_confirmed_identity(candidate: dict) -> ConfirmedIdentity:
        contract = candidate.get("media_metadata") or {}
        identity = contract.get("identity") or {}
        source_links = [
            item
            for item in candidate.get("source_links") or ()
            if isinstance(item, dict)
        ]
        external_ids = {
            _text(key): _text(value)
            for key, value in (identity.get("external_ids") or {}).items()
            if _text(key) and _text(value)
        }
        for link in source_links:
            for key, value in (link.get("external_ids") or {}).items():
                if _text(key) and _text(value):
                    external_ids.setdefault(_text(key), _text(value))
        anchor = source_links[0] if source_links else {}
        anchor_ids = anchor.get("external_ids") or {}
        decision = ((contract.get("evidence") or {}).get("decision") or {})
        return ConfirmedIdentity(
            provider=_text(anchor.get("provider")).casefold(),
            stable_id=_text(next(iter(anchor_ids.values()), "")),
            chinese_title=_text(identity.get("chinese_title")),
            english_title=_text(
                identity.get("official_english_title")
                or identity.get("english_title")
            ),
            original_title=_text(identity.get("original_title")),
            year=_text(identity.get("year"))[:4],
            media_type=_candidate_media_type(candidate),
            requested_scope="work",
            original_language=_text(
                identity.get("original_language")
            ).casefold(),
            genres=tuple(
                _text(item)
                for item in identity.get("genres") or ()
                if _text(item)
            ),
            external_ids=external_ids,
            countries=tuple(
                _text(item)
                for item in identity.get("countries") or ()
                if _text(item)
            ),
            cast_names=tuple(
                _text(
                    item.get("name") if isinstance(item, dict) else item
                )
                for item in (
                    list(identity.get("cast") or ())
                    + list(identity.get("crew") or ())
                )
                if _text(
                    item.get("name") if isinstance(item, dict) else item
                )
            ),
            season_number=(
                int(decision.get("season_number"))
                if str(decision.get("season_number") or "").isdigit()
                else None
            ),
            root_year=_text(
                identity.get("root_year")
                or identity.get("year")
            )[:4],
            scope_year=_text(identity.get("scope_year"))[:4],
        )

    @staticmethod
    def _select_unique_douban_poster_fact(
        facts: list[dict],
        identity: ConfirmedIdentity,
    ) -> dict | None:
        subject_id = _text(identity.external_ids.get("douban_subject"))
        if subject_id:
            exact = [
                item for item in facts
                if _text(
                    item.get("subject_id")
                    or (item.get("external_ids") or {}).get(
                        "douban_subject"
                    )
                ) == subject_id
            ]
            if len(exact) == 1:
                return exact[0]
        expected_titles = {
            value for value in (
                _normalized_title(identity.chinese_title),
                _normalized_title(identity.english_title),
                _normalized_title(identity.original_title),
            )
            if value
        }
        matches = []
        for item in facts:
            titles = {
                value for value in (
                    _normalized_title(item.get("title")),
                    _normalized_title(item.get("chinese_title")),
                    _normalized_title(item.get("english_title")),
                    _normalized_title(item.get("original_title")),
                )
                if value
            }
            item_year = _text(item.get("year"))[:4]
            item_type = _text(item.get("media_type")).casefold()
            if not expected_titles.intersection(titles):
                continue
            if identity.year and item_year and identity.year != item_year:
                continue
            if (
                identity.media_type
                and item_type
                and identity.media_type != item_type
            ):
                continue
            matches.append(item)
        ids = {
            _text(
                item.get("subject_id")
                or (item.get("external_ids") or {}).get("douban_subject")
            )
            for item in matches
        }
        return matches[0] if len(ids - {""}) == 1 else None

    @staticmethod
    def _select_unique_tvdb_poster_fact(
        facts: list[dict],
        identity: ConfirmedIdentity,
    ) -> dict | None:
        tvdb_id = _text(identity.external_ids.get("tvdb"))
        if tvdb_id:
            exact = [
                item
                for item in facts
                if _text(
                    item.get("tvdb_id")
                    or item.get("tvdb_series_id")
                    or item.get("tvdb_movie_id")
                    or item.get("id")
                ) == tvdb_id
            ]
            if len(exact) == 1:
                return exact[0]
        expected_titles = {
            value
            for value in (
                _normalized_title(identity.chinese_title),
                _normalized_title(identity.english_title),
                _normalized_title(identity.original_title),
            )
            if value
        }
        matches = []
        for item in facts:
            titles = {
                value
                for value in (
                    _normalized_title(item.get("name")),
                    _normalized_title(item.get("english_title")),
                    _normalized_title(item.get("original_title")),
                    *(
                        _normalized_title(alias)
                        for alias in item.get("aliases") or ()
                    ),
                )
                if value
            }
            item_year = _text(item.get("year"))[:4]
            if not expected_titles.intersection(titles):
                continue
            if identity.year and item_year and identity.year != item_year:
                continue
            matches.append(item)
        ids = {
            _text(
                item.get("tvdb_id")
                or item.get("tvdb_series_id")
                or item.get("tvdb_movie_id")
                or item.get("id")
            )
            for item in matches
        }
        return matches[0] if len(ids - {""}) == 1 else None

    async def _lookup_candidate_poster(
        self,
        candidate: dict,
        provider: str,
    ) -> str:
        identity = self._candidate_confirmed_identity(candidate)
        if identity.media_type not in {"movie", "series"}:
            return ""
        scope, season_number, episode_number = self._source_coordinates(
            candidate
        )
        if provider == "tmdb":
            fact, _status = await self._resolve_confirmed_tmdb(
                identity,
                source_scheduler=self.source_scheduler,
                purpose="poster",
            )
            self._retain_editions(candidate, fact)
        elif provider == "douban":
            query = _text(" ".join(filter(None, (
                identity.chinese_title
                or identity.english_title
                or identity.original_title,
                identity.year,
            ))))
            if not query:
                return ""
            subject_id = _text(
                identity.external_ids.get("douban_subject")
            )
            result = await self._run_source_request(
                provider="douban",
                purpose="poster",
                media_type=identity.media_type,
                identity=_poster_search_identity(
                    endpoint="search",
                    query=query,
                    title=(
                        identity.chinese_title
                        or identity.english_title
                        or identity.original_title
                    ),
                    year=identity.year,
                    media_type=identity.media_type,
                    stable_id=(
                        f"douban_subject:{subject_id}"
                        if subject_id
                        else ""
                    ),
                ),
                scope=scope,
                season_number=season_number,
                episode_number=episode_number,
                fetch=lambda: asyncio.to_thread(
                    self._douban_provider,
                    {"source_queries": {"douban": [query]}},
                ),
                cacheable=lambda value: _cacheable_poster_raw(
                    value,
                    identity,
                    self._select_unique_douban_poster_fact,
                ),
            )
            fact = self._select_unique_douban_poster_fact(
                list((result or {}).get("facts") or ()),
                identity,
            )
        elif provider == "tvdb":
            query = (
                identity.english_title
                or identity.original_title
                or identity.chinese_title
            )
            if not query:
                return ""
            loader = (
                search_tvdb_series
                if identity.media_type == "series"
                else search_tvdb_movies
            )
            tvdb_id = _text(identity.external_ids.get("tvdb"))
            facts = await self._run_source_request(
                provider="tvdb",
                purpose="poster",
                media_type=identity.media_type,
                identity=_poster_search_identity(
                    endpoint="search",
                    query=query,
                    title=query,
                    year=identity.year,
                    media_type=identity.media_type,
                    stable_id=f"tvdb:{tvdb_id}" if tvdb_id else "",
                ),
                scope=scope,
                season_number=season_number,
                episode_number=episode_number,
                fetch=lambda: asyncio.to_thread(
                    loader,
                    query,
                    identity.year,
                ),
                cacheable=lambda value: _cacheable_poster_raw(
                    value,
                    identity,
                    self._select_unique_tvdb_poster_fact,
                ),
            )
            fact = self._select_unique_tvdb_poster_fact(facts, identity)
        else:
            return ""
        poster_url = _text(
            fact.get("cover_url") if isinstance(fact, dict) else ""
        )
        return poster_url if poster_url.startswith("https://") else ""

    async def _supplement_candidate_posters(self, stored: dict) -> None:
        candidates = [
            deepcopy(item)
            for item in stored.get("candidates") or ()
            if isinstance(item, dict)
        ]
        tasks = {}
        for index, candidate in enumerate(candidates[:5]):
            contract = candidate.get("media_metadata") or {}
            identity = contract.get("identity") or {}
            current = _text(
                candidate.get("poster_url") or identity.get("poster_url")
            )
            if current.startswith("https://"):
                candidate["poster_url"] = current
                continue
            for provider in ("tmdb", "douban", "tvdb"):
                task = asyncio.create_task(
                    self.candidate_poster_lookup(candidate, provider)
                )
                tasks[task] = (index, provider)
        if not tasks:
            stored["candidates"] = tuple(candidates)
            return
        found = {}
        finished = set()
        unresolved = {index for index, _provider in tasks.values()}
        pending = set(tasks)
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(
                0.01, float(self.candidate_poster_timeout)
            )
            while pending:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                done, pending = await asyncio.wait(
                    pending,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    key = tasks[task]
                    finished.add(key)
                    # A source's own cancellation is an unavailable result;
                    # cancellation of this helper still propagates from wait.
                    if task.cancelled():
                        continue
                    try:
                        url = _text(task.result())
                    except Exception:
                        continue
                    if url.startswith("https://"):
                        found[key] = url
                resolved = set()
                for index in unresolved:
                    for provider in ("tmdb", "douban", "tvdb"):
                        key = (index, provider)
                        if key not in finished:
                            break
                        if key in found:
                            resolved.add(index)
                            break
                    else:
                        resolved.add(index)
                # Only discard lower sources after this candidate's winner
                # (or absence of any poster) can no longer change.
                for task in tuple(pending):
                    if tasks[task][0] in resolved:
                        task.cancel()
                        pending.remove(task)
                unresolved.difference_update(resolved)
        finally:
            # Own consumers only: SourceScheduler retains shielded shared I/O.
            # Commit the candidate copy only after cleanup succeeds.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for index, candidate in enumerate(candidates[:5]):
            selected = next(
                (
                    (provider, found[(index, provider)])
                    for provider in ("tmdb", "douban", "tvdb")
                    if (index, provider) in found
                ),
                None,
            )
            if selected is None:
                continue
            provider, poster_url = selected
            candidate["poster_url"] = poster_url
            contract = candidate.get("media_metadata") or {}
            identity = contract.get("identity") or {}
            identity["poster_url"] = poster_url
            identity["poster_source"] = provider
        stored["candidates"] = tuple(candidates)

    def _start_candidate_poster_enrichment(
        self,
        plan_id: str,
        stored: dict,
    ) -> None:
        current = stored.get("candidate_poster_task")
        if current is not None and not current.done():
            return
        generation = int(stored.get("candidate_poster_generation") or 0) + 1
        stored["candidate_poster_generation"] = generation

        async def enrich() -> None:
            preview = {
                "candidates": tuple(deepcopy(stored.get("candidates") or ()))
            }
            try:
                await self._supplement_candidate_posters(preview)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "search_candidate_posters status=failed "
                        f"error={type(exc).__name__}"
                    )
                return
            accepted = stored.get("initial_candidate_report_accepted")
            if accepted is not None:
                await accepted.wait()
            operation = self.operations.get(stored.get("operation_id")) or {}
            if (
                self.plans.get(plan_id) is not stored
                or stored.get("candidate_poster_generation") != generation
                or not self._is_candidate_screen(operation)
            ):
                return
            stored["candidates"] = tuple(preview["candidates"])
            action = (
                self._candidate_grid_action(stored)
                if (stored.get("plan") or {}).get("links_frozen")
                else self._candidate_action(stored, 0, edit=True)
            )
            try:
                await self._report_operation(
                    stored["operation_id"],
                    state="awaiting_input",
                    stage=str(operation.get("stage") or "candidate_selection"),
                    status_text=action["text"],
                    control="exit",
                    details=deepcopy(action.get("data") or {}),
                )
            except Exception as exc:
                if runtime_context.logger:
                    runtime_context.logger.warning(
                        "search_candidate_posters status=projection_failed "
                        f"error={type(exc).__name__}"
                    )

        stored["candidate_poster_task"] = asyncio.create_task(enrich())

    @staticmethod
    def _invalidate_candidate_poster_enrichment(stored: dict) -> None:
        stored["candidate_poster_generation"] = (
            int(stored.get("candidate_poster_generation") or 0) + 1
        )
        task = stored.get("candidate_poster_task")
        if task is not None and not task.done():
            task.cancel()

    @staticmethod
    def _is_candidate_screen(operation: dict) -> bool:
        return bool(
            isinstance(operation, dict)
            and operation.get("state") == "awaiting_input"
            and operation.get("stage") in {
                "candidate_selection",
                "plan_confirmation",
            }
        )

    async def _supplement_selected_candidate(
        self,
        candidate: dict,
        raw_query: str,
        *,
        purpose: str = "all",
    ) -> dict:
        del raw_query
        if purpose not in {
            "all",
            "authoritative_scope",
            "presentation",
            "anime_entry",
            "confirmation",
        }:
            raise ValueError("unsupported enrichment purpose")
        include_authoritative = purpose in {
            "all",
            "authoritative_scope",
            "confirmation",
        }
        include_presentation = purpose in {"all", "presentation"}
        include_anime_entry = purpose in {
            "all",
            "anime_entry",
            "confirmation",
        }
        result = deepcopy(candidate)
        contract = result.get("media_metadata") or {}
        identity_value = contract.get("identity") or {}
        source_links = [
            dict(item)
            for item in result.get("source_links") or ()
            if isinstance(item, dict)
        ]
        anchor_fact_id = _text(result.get("anchor_fact_id"))
        anchor_link = next(
            (
                item
                for item in source_links
                if _text(item.get("fact_id")) == anchor_fact_id
            ),
            source_links[0] if source_links else {},
        )
        anchor_ids = (
            anchor_link.get("external_ids")
            if isinstance(anchor_link.get("external_ids"), dict)
            else {}
        )
        requested_scope = _text(
            result.get("intended_scope")
            or (contract.get("retrieval") or {}).get("scope")
        ).casefold()
        source_scope, source_season, source_episode = (
            self._source_coordinates(result)
        )

        def root_lookup_title(value):
            value = _text(value)
            intent = parse_search_intent(value)
            if (
                requested_scope in {"season", "episode"}
                and intent.get("scope") in {"season", "episode"}
                and _text(intent.get("title"))
            ):
                return _text(intent["title"])
            return value

        confirmed_external_ids = {
            _text(key): _text(value)
            for key, value in (
                identity_value.get("external_ids") or {}
            ).items()
            if _text(key) and _text(value)
        }
        for link in source_links:
            for key, value in (link.get("external_ids") or {}).items():
                if _text(key) and _text(value):
                    confirmed_external_ids.setdefault(
                        _text(key),
                        _text(value),
                    )

        confirmed = ConfirmedIdentity(
            provider=_text(anchor_link.get("provider")).casefold(),
            stable_id=_text(next(iter(anchor_ids.values()), "")),
            chinese_title=_text(identity_value.get("chinese_title")),
            english_title=root_lookup_title(
                identity_value.get("official_english_title")
                or identity_value.get("english_title")
            ),
            original_title=root_lookup_title(
                identity_value.get("original_title")
            ),
            year=(
                ""
                if requested_scope in {"season", "episode"}
                else _text(identity_value.get("year"))[:4]
            ),
            media_type=_text(
                identity_value.get("content_kind")
                or (contract.get("placement") or {}).get("library_type")
            ).casefold(),
            requested_scope=requested_scope,
            original_language=_text(
                identity_value.get("original_language")
            ).casefold(),
            genres=tuple(
                _text(item)
                for item in identity_value.get("genres") or ()
                if _text(item)
            ),
            external_ids=confirmed_external_ids,
            countries=tuple(
                _text(item)
                for item in identity_value.get("countries") or ()
                if _text(item)
            ),
            cast_names=tuple(
                _text(
                    item.get("name") if isinstance(item, dict) else item
                )
                for item in (
                    list(identity_value.get("cast") or ())
                    + list(identity_value.get("crew") or ())
                )
                if _text(
                    item.get("name") if isinstance(item, dict) else item
                )
            ),
            season_number=(
                int(
                    result.get("requested_season_number")
                    or (
                        (contract.get("evidence") or {}).get("decision")
                        or {}
                    ).get("season_number")
                )
                if str(
                    result.get("requested_season_number")
                    or (
                        (contract.get("evidence") or {}).get("decision")
                        or {}
                    ).get("season_number")
                    or ""
                ).isdigit()
                else None
            ),
            root_year=_text(
                identity_value.get("root_year")
                or identity_value.get("year")
            )[:4],
            scope_year=_text(identity_value.get("scope_year"))[:4],
        )

        def scoped_source_binding(provider: str, fact: dict) -> dict:
            if (
                confirmed.media_type != "series"
                or requested_scope not in {"season", "episode"}
                or confirmed.season_number is None
            ):
                return {
                    "role": (
                        "movie"
                        if confirmed.media_type == "movie"
                        else "series_root"
                    ),
                    "season_number": None,
                    "episode_number": None,
                    "verification": "fact_verified",
                }
            requested_season = confirmed.season_number
            coordinates = set()
            for item in fact.get("episodes") or ():
                if not isinstance(item, dict):
                    continue
                try:
                    season = int(item.get("season_number"))
                    episode = int(item.get("episode_number"))
                except (TypeError, ValueError):
                    continue
                if season > 0 and episode > 0:
                    coordinates.add((season, episode))
            try:
                season_count = int(fact.get("season_count") or 0)
            except (TypeError, ValueError):
                season_count = 0
            season_verified = (
                any(season == requested_season for season, _ in coordinates)
                or (provider == "wikipedia" and season_count >= requested_season)
            )
            if not season_verified:
                return {
                    "role": "series_root",
                    "season_number": None,
                    "episode_number": None,
                    "verification": "fact_verified",
                }
            verification = {
                "wikipedia": "wikipedia_season_count_verified",
                "tvdb": "tvdb_inventory_verified",
                "tmdb": "tmdb_inventory_verified",
            }.get(provider, "fact_verified")
            return {
                "role": (
                    "episode" if requested_scope == "episode" else "season"
                ),
                "season_number": requested_season,
                "episode_number": (
                    result.get("requested_episode_number")
                    if requested_scope == "episode"
                    else None
                ),
                "verification": verification,
            }
        unresolved = [
            _text(item)
            for item in result.get("unresolved_sources") or ()
            if _text(item)
        ]
        providers = {
            _text(item.get("provider")).casefold()
            for item in source_links
        }
        search_session_id = _text(
            contract.get("metadata_id")
            or result.get("candidate_id")
        )
        wikipedia_fact = None
        tmdb_fact = None
        if include_authoritative and "wikipedia" not in providers:
            queries = build_wikipedia_queries(confirmed)
            log_search_event(
                runtime_context.logger,
                "search.wikipedia_started",
                search_session_id=search_session_id,
                query_count=sum(len(items) for items in queries.values()),
                queries=queries,
            )
            try:
                wikipedia_result = await self._run_source_request(
                    provider="wikipedia",
                    purpose="authoritative_scope",
                    media_type=confirmed.media_type,
                    identity=(
                        "queries:"
                        + json.dumps(
                            queries,
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                    ),
                    scope=source_scope,
                    season_number=source_season,
                    episode_number=source_episode,
                    fetch=lambda: asyncio.to_thread(
                        self._wikipedia_provider,
                        {"source_queries": queries},
                    ),
                    cacheable=lambda value: _cacheable_wikipedia_raw(
                        value,
                        confirmed,
                    ),
                )
            except Exception:
                wikipedia_result = {
                    "status": "unavailable",
                    "facts": [],
                }
            wikipedia_fact = select_unique_wikipedia_fact(
                wikipedia_result,
                confirmed,
            )
            if wikipedia_fact is not None:
                wikipedia_id = _text(
                    wikipedia_fact.get("wikibase_item")
                    or (wikipedia_fact.get("external_ids") or {}).get(
                        "wikipedia"
                    )
                )
                wikipedia_url = _text(wikipedia_fact.get("url"))
                if wikipedia_id and wikipedia_url:
                    binding = scoped_source_binding(
                        "wikipedia",
                        wikipedia_fact,
                    )
                    source_links.append({
                        "provider": "wikipedia",
                        "fact_id": f"wikipedia:{wikipedia_id}",
                        "url": wikipedia_url,
                        "external_ids": {"wikipedia": wikipedia_id},
                        **binding,
                        "proposed_season_number": None,
                        "proposed_episode_number": None,
                    })
                    providers.add("wikipedia")
            if "wikipedia" not in providers:
                wikipedia_status = _text(
                    wikipedia_result.get("status")
                ).casefold() or "not_found"
                unresolved.append(f"wikipedia:{wikipedia_status}")
            log_search_event(
                runtime_context.logger,
                "search.wikipedia_completed",
                search_session_id=search_session_id,
                level=(
                    "info" if "wikipedia" in providers else "warning"
                ),
                status=(
                    "ok"
                    if "wikipedia" in providers
                    else wikipedia_status
                ),
                matched=bool("wikipedia" in providers),
            )
        else:
            log_search_event(
                runtime_context.logger,
                "search.wikipedia_skipped",
                search_session_id=search_session_id,
                reason=(
                    "already_confirmed_source"
                    if "wikipedia" in providers
                    else "purpose_excluded"
                ),
            )

        if include_authoritative and "tmdb" not in providers:
            tmdb_external_ids = dict(confirmed.external_ids)
            if isinstance(wikipedia_fact, dict):
                wikipedia_ids = (
                    wikipedia_fact.get("external_ids")
                    if isinstance(wikipedia_fact.get("external_ids"), dict)
                    else {}
                )
                tmdb_external_ids.update({
                    _text(key): _text(value)
                    for key, value in wikipedia_ids.items()
                    if _text(key) and _text(value)
                })
                wikidata_id = _text(wikipedia_fact.get("wikibase_item"))
                if wikidata_id.startswith("Q"):
                    tmdb_external_ids["wikidata"] = wikidata_id
            tmdb_identity = replace(
                confirmed,
                external_ids=tmdb_external_ids,
            )
            tmdb_query = build_tmdb_query(tmdb_identity)
            log_search_event(
                runtime_context.logger,
                "search.tmdb_started",
                search_session_id=search_session_id,
                query=tmdb_query or {},
            )
            tmdb_fact, tmdb_status = await self._resolve_confirmed_tmdb(
                tmdb_identity,
                source_scheduler=self.source_scheduler,
                purpose="authoritative_scope",
            )
            if tmdb_fact is not None:
                self._retain_editions(result, tmdb_fact)
                tmdb_id = _text(
                    tmdb_fact.get("tmdb_id")
                    or tmdb_fact.get("id")
                    or (tmdb_fact.get("external_ids") or {}).get("tmdb")
                )
                external_ids = {
                    _text(key): _text(value)
                    for key, value in (
                        tmdb_fact.get("external_ids") or {}
                    ).items()
                    if _text(key) and _text(value)
                }
                external_ids["tmdb"] = tmdb_id
                binding = scoped_source_binding("tmdb", tmdb_fact)
                source_links.append({
                    "provider": "tmdb",
                    "fact_id": f"tmdb:{tmdb_id}",
                    "url": _text(tmdb_fact.get("url")) or (
                        "https://www.themoviedb.org/"
                        f"{'movie' if confirmed.media_type == 'movie' else 'tv'}/"
                        f"{tmdb_id}"
                    ),
                    "external_ids": external_ids,
                    **binding,
                    "proposed_season_number": None,
                    "proposed_episode_number": None,
                })
                providers.add("tmdb")
            if "tmdb" not in providers:
                unresolved.append(f"tmdb:{tmdb_status}")
            log_search_event(
                runtime_context.logger,
                "search.tmdb_completed",
                search_session_id=search_session_id,
                level="info" if "tmdb" in providers else "warning",
                status="ok" if "tmdb" in providers else tmdb_status,
                matched=bool("tmdb" in providers),
            )
        else:
            log_search_event(
                runtime_context.logger,
                "search.tmdb_skipped",
                search_session_id=search_session_id,
                reason=(
                    "already_confirmed_source"
                    if "tmdb" in providers
                    else "purpose_excluded"
                ),
            )

        if (
            include_authoritative
            and confirmed.media_type == "series"
            and "tvdb" not in providers
        ):
            tvdb_query = build_tvdb_query(
                confirmed,
                wikipedia_fact or tmdb_fact,
            )
            log_search_event(
                runtime_context.logger,
                "search.tvdb_started",
                search_session_id=search_session_id,
                query=tvdb_query or {},
            )
            tvdb_status = "unavailable"
            tvdb_series = None
            if tvdb_query is not None:
                try:
                    stable_tvdb_id = _text(tvdb_query.get("tvdb_id"))
                    tvdb_identity = replace(
                        confirmed,
                        english_title=tvdb_query["title"],
                        external_ids={
                            **confirmed.external_ids,
                            **(
                                {"tvdb": stable_tvdb_id}
                                if stable_tvdb_id
                                else {}
                            ),
                        },
                    )
                    if stable_tvdb_id:
                        tvdb_series = await self._run_source_request(
                            provider="tvdb",
                            purpose="authoritative_scope",
                            media_type=confirmed.media_type,
                            identity=f"series:{stable_tvdb_id}",
                            scope=source_scope,
                            season_number=source_season,
                            episode_number=source_episode,
                            fetch=lambda: asyncio.to_thread(
                                get_tvdb_series,
                                stable_tvdb_id,
                            ),
                            cacheable=lambda value: _cacheable_tvdb_raw(
                                value,
                                tvdb_identity,
                                require_episodes=True,
                            ),
                        )
                    else:
                        tvdb_candidates = await self._run_source_request(
                            provider="tvdb",
                            purpose="authoritative_scope",
                            media_type=confirmed.media_type,
                            identity=(
                                f"search:{tvdb_query['title']}:"
                                f"{tvdb_query['year']}"
                            ),
                            scope=source_scope,
                            season_number=source_season,
                            episode_number=source_episode,
                            fetch=lambda: asyncio.to_thread(
                                search_tvdb_series,
                                tvdb_query["title"],
                                tvdb_query["year"],
                            ),
                            cacheable=lambda value: _cacheable_tvdb_raw(
                                value,
                                tvdb_identity,
                            ),
                        )
                        tvdb_result = {
                            "source": "tvdb",
                            "status": (
                                "ok" if tvdb_candidates else "not_found"
                            ),
                            "facts": [{
                                "movies": [],
                                "series": tvdb_candidates[:5],
                                "episodes_by_series": {},
                            }],
                        }
                        selected = select_unique_tvdb_series(
                            tvdb_result,
                            tvdb_identity,
                        )
                        if selected is not None:
                            tvdb_id = _text(
                                selected.get("tvdb_series_id")
                                or selected.get("tvdb_id")
                                or selected.get("id")
                            )
                            selected_tvdb_identity = replace(
                                tvdb_identity,
                                external_ids={
                                    **tvdb_identity.external_ids,
                                    "tvdb": tvdb_id,
                                },
                            )
                            tvdb_series = await self._run_source_request(
                                provider="tvdb",
                                purpose="authoritative_scope",
                                media_type=confirmed.media_type,
                                identity=f"series:{tvdb_id}",
                                scope=source_scope,
                                season_number=source_season,
                                episode_number=source_episode,
                                fetch=lambda: asyncio.to_thread(
                                    get_tvdb_series,
                                    tvdb_id,
                                ),
                                cacheable=lambda value: _cacheable_tvdb_raw(
                                    value,
                                    selected_tvdb_identity,
                                    require_episodes=True,
                                ),
                            )
                        else:
                            tvdb_status = _text(
                                tvdb_result.get("status")
                            ).casefold() or "not_found"
                            if tvdb_status == "ok":
                                tvdb_status = "not_unique"
                    if not (
                        isinstance(tvdb_series, dict)
                        and tvdb_series.get("episodes")
                    ):
                        tvdb_series = None
                        if tvdb_status not in {"not_found", "not_unique"}:
                            tvdb_status = "unavailable"
                    else:
                        tvdb_status = "ok"
                except TvdbConfigError as exc:
                    tvdb_status = exc.code
                except TvdbAuthenticationError:
                    tvdb_status = "authentication_failed"
                except TvdbRequestError as exc:
                    tvdb_status = exc.code
                except OSError:
                    tvdb_status = "server_down"
                except Exception:
                    tvdb_status = "unavailable"
            if tvdb_series is not None:
                tvdb_id = _text(
                    tvdb_series.get("tvdb_series_id")
                    or tvdb_series.get("tvdb_id")
                    or tvdb_series.get("id")
                )
                binding = scoped_source_binding("tvdb", tvdb_series)
                source_links.append({
                    "provider": "tvdb",
                    "fact_id": f"tvdb:series:{tvdb_id}",
                    "url": _text(tvdb_series.get("url"))
                    or f"https://thetvdb.com/series/{tvdb_id}",
                    "external_ids": {"tvdb": tvdb_id},
                    **binding,
                    "proposed_season_number": None,
                    "proposed_episode_number": None,
                })
                providers.add("tvdb")
            if "tvdb" not in providers:
                unresolved.append(f"tvdb:{tvdb_status}")
                if requested_scope in {"work", "whole_series"}:
                    result["intended_scope"] = "whole_series"
                    result["requested_season_number"] = None
                    result["requested_episode_number"] = None
                    if isinstance(contract.get("retrieval"), dict):
                        contract["retrieval"]["scope"] = "whole_series"
            log_search_event(
                runtime_context.logger,
                "search.tvdb_completed",
                search_session_id=search_session_id,
                level="info" if "tvdb" in providers else "warning",
                status="ok" if "tvdb" in providers else tvdb_status,
                matched=bool("tvdb" in providers),
                tvdb_id=(
                    next(
                        (
                            (item.get("external_ids") or {}).get("tvdb")
                            for item in source_links
                            if item.get("provider") == "tvdb"
                        ),
                        "",
                    )
                ),
                inventory_count=(
                    len(tvdb_series.get("episodes") or ())
                    if isinstance(tvdb_series, dict)
                    else 0
                ),
            )
        else:
            log_search_event(
                runtime_context.logger,
                "search.tvdb_skipped",
                search_session_id=search_session_id,
                reason=(
                    "not_series"
                    if confirmed.media_type != "series"
                    else (
                        "already_confirmed_source"
                        if "tvdb" in providers
                        else "purpose_excluded"
                    )
                ),
            )

        if include_presentation and "douban" not in providers:
            douban_identity_ids = dict(confirmed.external_ids)
            if isinstance(tmdb_fact, dict):
                douban_identity_ids.update({
                    _text(key): _text(value)
                    for key, value in (
                        tmdb_fact.get("external_ids") or {}
                    ).items()
                    if _text(key) and _text(value)
                })
            douban_identity = replace(
                confirmed,
                external_ids=douban_identity_ids,
                original_language=(
                    confirmed.original_language
                    or _text(
                        (tmdb_fact or {}).get("original_language")
                    ).casefold()
                ),
                countries=(
                    confirmed.countries
                    or tuple(
                        _text(item)
                        for item in (tmdb_fact or {}).get("countries") or ()
                        if _text(item)
                    )
                ),
                cast_names=(
                    confirmed.cast_names
                    or tuple(
                        _text(
                            item.get("name")
                            if isinstance(item, dict)
                            else item
                        )
                        for item in (
                            list((tmdb_fact or {}).get("cast") or ())
                            + list((tmdb_fact or {}).get("crew") or ())
                        )
                        if _text(
                            item.get("name")
                            if isinstance(item, dict)
                            else item
                        )
                    )
                ),
            )
            try:
                douban_fact = await self._lookup_douban_title(work_title_identity(douban_identity))
                result["source_links"] = source_links
                result = localize_candidate_from_verified_douban(
                    result, douban_fact, match_mode=douban_fact["douban_match_mode"],
                )
            except CandidateLocaleError as exc:
                unresolved.append(f"douban:{exc.code}")
            except Exception:
                unresolved.append("douban:unavailable")
            else:
                source_links = result["source_links"]
                providers.add("douban")

        confirmed_anime = is_confirmed_japanese_animation(confirmed)
        anilist_links = [
            link for link in source_links
            if _text(link.get("provider")).casefold() == "anilist"
        ]
        anime_entry_links = [
            link for link in anilist_links
            if _text(link.get("role")).casefold() == "anime_entry"
        ]
        if (
            include_anime_entry
            and confirmed_anime
            and not anime_entry_links
            and len(anilist_links) == 1
        ):
            legacy_link = anilist_links[0]
            same_entity = bool(
                _text(legacy_link.get("fact_id")) == anchor_fact_id
                and _text(anchor_link.get("provider")).casefold()
                == "anilist"
            )
            legacy_link["role"] = "anime_entry"
            legacy_link["binding_kind"] = (
                "same_entity" if same_entity else "root_to_entry"
            )
            legacy_link["binding_method"] = (
                "direct_anilist"
                if same_entity
                else _text(legacy_link.get("binding_method"))
                or "title_year_media_type"
            )
            anime_entry_links = [legacy_link]
        has_anime_entry = len(anime_entry_links) == 1
        ambiguous_anime_entry = bool(
            len(anime_entry_links) > 1
            or (anilist_links and not anime_entry_links)
        )
        anilist_query = build_anilist_query(confirmed)
        if (
            include_anime_entry
            and confirmed_anime
            and not has_anime_entry
            and not ambiguous_anime_entry
        ):
            log_search_event(
                runtime_context.logger,
                "search.anilist_started",
                search_session_id=search_session_id,
                query=anilist_query or {
                    "anilist_id": _text(
                        confirmed.external_ids.get("anilist")
                    ),
                    "myanimelist_id": _text(
                        confirmed.external_ids.get("myanimelist")
                    ),
                },
            )
            anilist_fact, anilist_status = (
                await self._resolve_confirmed_anilist(
                    confirmed,
                    source_scheduler=self.source_scheduler,
                    purpose="anime_entry",
                )
            )
            if anilist_fact is not None:
                anilist_id = _text(
                    anilist_fact.get("anilist_id")
                    or anilist_fact.get("id")
                    or (anilist_fact.get("external_ids") or {}).get(
                        "anilist"
                    )
                )
                anilist_external_ids = {
                    _text(key): _text(value)
                    for key, value in (
                        anilist_fact.get("external_ids") or {}
                    ).items()
                    if _text(key) and _text(value)
                }
                anilist_external_ids["anilist"] = anilist_id
                source_links.append({
                    "provider": "anilist",
                    "fact_id": f"anilist:{anilist_id}",
                    "url": _text(anilist_fact.get("url"))
                    or f"https://anilist.co/anime/{anilist_id}",
                    "external_ids": anilist_external_ids,
                    "role": "anime_entry",
                    "season_number": None,
                    "episode_number": None,
                    "verification": "fact_verified",
                    "binding_kind": _text(
                        anilist_fact.get("binding_kind")
                    ) or "root_to_entry",
                    "binding_method": _text(
                        anilist_fact.get("binding_method")
                    ) or "title_year_media_type",
                    "proposed_season_number": None,
                    "proposed_episode_number": None,
                })
                providers.add("anilist")
                has_anime_entry = True
            if not has_anime_entry:
                unresolved.append(f"anilist:{anilist_status}")
            log_search_event(
                runtime_context.logger,
                "search.anilist_completed",
                search_session_id=search_session_id,
                level="info" if has_anime_entry else "warning",
                status=(
                    "ok" if has_anime_entry else anilist_status
                ),
                matched=has_anime_entry,
            )
        else:
            if ambiguous_anime_entry:
                unresolved.append("anilist:not_unique")
            log_search_event(
                runtime_context.logger,
                "search.anilist_skipped",
                search_session_id=search_session_id,
                reason=(
                    "not_japanese_animation"
                    if not confirmed_anime
                    else (
                        "already_confirmed_source"
                        if has_anime_entry
                        else "ambiguous_existing_source"
                        if ambiguous_anime_entry
                        else "purpose_excluded"
                    )
                ),
            )
        result["source_links"] = source_links
        result["unresolved_sources"] = list(dict.fromkeys(unresolved))
        return result

    def _wikipedia_provider(self, hypotheses: dict):
        config = (((self.config.get("metadata") or {}).get("wikipedia") or {}))
        if not config.get("enable", True):
            return {"source": "wikipedia", "status": "disabled", "facts": [], "source_urls": [], "error": ""}
        source_queries = hypotheses.get("source_queries") or {}
        zh_queries = source_queries.get("wikipedia_zh")
        en_queries = source_queries.get("wikipedia_en")
        timeout = float(config.get("timeout") or 10)
        max_queries = max(
            1,
            min(int(config.get("max_queries") or 2), 6),
        )
        if isinstance(zh_queries, list) or isinstance(en_queries, list):
            zh_queries = list(zh_queries or [])[:max_queries]
            en_queries = list(en_queries or [])[:max_queries]
            results = []
            configured = tuple(config.get("languages") or ["zh", "en"])
            if "zh" in configured and zh_queries:
                results.append(lookup_wikipedia_evidence(
                    zh_queries,
                    languages=("zh",),
                    timeout=timeout,
                    min_interval=float(
                        config.get("min_interval") or 0
                    ),
                    rate_limit_cooldown=float(
                        config.get("rate_limit_cooldown") or 0
                    ),
                ))
            if "en" in configured and en_queries:
                results.append(lookup_wikipedia_evidence(
                    en_queries,
                    languages=("en",),
                    timeout=timeout,
                    min_interval=float(
                        config.get("min_interval") or 0
                    ),
                    rate_limit_cooldown=float(
                        config.get("rate_limit_cooldown") or 0
                    ),
                ))
            if results:
                return self._merge_source_results("wikipedia", results)
        queries = list(
            source_queries.get("wikipedia") or []
        )[:max_queries]
        return lookup_wikipedia_evidence(
            queries,
            languages=tuple(config.get("languages") or ["zh", "en"]),
            timeout=timeout,
            min_interval=float(config.get("min_interval") or 0),
            rate_limit_cooldown=float(
                config.get("rate_limit_cooldown") or 0
            ),
        )

    def _douban_provider(self, hypotheses: dict):
        queries = ((hypotheses.get("source_queries") or {}).get("douban") or [])
        config = self._douban_config
        if not config.get("enable", True):
            return {
                "source": "douban",
                "status": "disabled",
                "facts": [],
                "source_urls": [],
                "error": "",
            }
        return lookup_douban_evidence(
            queries,
            timeout=float(config.get("timeout") or 10),
            cache_ttl=float(config.get("cache_ttl", 900)),
            max_concurrency=int(config.get("max_concurrency") or 2),
            circuit_breaker_failures=int(
                config.get("circuit_breaker_failures") or 3
            ),
            circuit_breaker_seconds=float(
                config.get("circuit_breaker_seconds") or 300
            ),
        )

    @staticmethod
    def _merge_source_results(source: str, results: list[dict]) -> dict:
        facts = []
        urls = []
        errors = []
        statuses = []
        for result in results:
            if not isinstance(result, dict):
                continue
            statuses.append(str(result.get("status") or "server_down"))
            facts.extend(
                item
                for item in (result.get("facts") or [])
                if isinstance(item, dict)
            )
            for url in result.get("source_urls") or []:
                if url and url not in urls:
                    urls.append(url)
            if result.get("error"):
                errors.append(str(result["error"]))
        if facts:
            status = "ok"
        else:
            status = next(
                (
                    candidate
                    for candidate in (
                        "authentication_failed",
                        "credential_missing",
                        "rate_limited",
                        "blocked",
                        "timeout",
                        "server_down",
                        "unavailable",
                        "disabled",
                        "not_found",
                    )
                    if candidate in statuses
                ),
                "server_down",
            )
        return {
            "source": source,
            "status": status,
            "facts": facts,
            "source_urls": urls,
            "error": "; ".join(errors),
        }

    @staticmethod
    def _search_releases(query: str, media_type: str):
        lookup_types = ("movie",) if media_type == "movie" else ("tv",) if media_type == "series" else ("movie", "tv")
        results = []
        seen = set()
        for lookup_type in lookup_types:
            for item in search_prowlarr(query, lookup_type):
                key = item.get("magnet_url") or item.get("download_url") or item.get("title")
                if key and key not in seen:
                    seen.add(key)
                    results.append(item)
        return results

    @staticmethod
    def _english_prowlarr_queries(
        plan: dict,
        contract: dict,
    ) -> list[str]:
        del plan
        retrieval = contract.get("retrieval") or {}
        identity = contract.get("identity") or {}
        english = " ".join(str(identity.get("english_title") or "").split())
        if not is_latin_or_numeric_title(english):
            raise FeatureError(
                "english_title_missing",
                "Prowlarr search requires a canonical Latin or numeric title",
            )
        media_type = str(retrieval.get("media_type") or "")
        scope = str(retrieval.get("scope") or "work")
        if scope == "episode_range":
            scope = "season"
        if media_type == "movie":
            scope = "movie"
        decision = ((contract.get("evidence") or {}).get("decision") or {})
        placement = contract.get("placement") or {}
        season = decision.get("season_number")
        episode = decision.get("episode_number")
        if season is None:
            season = placement.get("season_number")
        if episode is None:
            episode = placement.get("episode_number")
        if scope in {"season", "episode"} and season is None:
            items = contract.get("items") or []
            first = next(
                (item for item in items if isinstance(item, dict)),
                {},
            )
            season = first.get("season_number")
            if episode is None:
                episode = first.get("episode_number")
        try:
            query = build_prowlarr_query(
                english,
                scope,
                season_number=season,
                episode_number=episode,
            )
        except (TypeError, ValueError) as exc:
            raise FeatureError(
                "bounded_scope_incomplete",
                "Prowlarr search scope is incomplete",
            ) from exc
        if media_type == "series":
            if scope == "season":
                return [
                    query,
                    build_prowlarr_query(
                        f"{english} Season {int(season):02d}",
                        "work",
                    ),
                ]
            if scope == "whole_series":
                seasons = series_inventory(contract).seasons
                if seasons == (1,):
                    return [
                        build_prowlarr_query(
                            english,
                            "season",
                            season_number=1,
                        ),
                        build_prowlarr_query(
                            f"{english} Season 01",
                            "work",
                        ),
                        build_prowlarr_query(
                            f"{english} Complete",
                            "work",
                        ),
                    ]
                if len(seasons) > 1:
                    base = build_prowlarr_query(english, "work")
                    return [
                        f"{base} S{seasons[0]:02d}-S{seasons[-1]:02d}",
                        build_prowlarr_query(
                            f"{english} Complete",
                            "work",
                        ),
                    ]
        return [query]

    @staticmethod
    def _english_prowlarr_query(plan: dict, contract: dict) -> str:
        return SearchFeature._english_prowlarr_queries(
            plan,
            contract,
        )[0]

    def _remember_series(self, stored, candidate):
        contract = candidate.get("media_metadata") or {}
        if (contract.get("placement") or {}).get("library_type") != "series" or not contract.get("items"):
            return
        snapshot = {
            "owner": list(stored["owner"]), "candidate": deepcopy(candidate),
            "raw_query": str((stored.get("plan") or {}).get("raw_query") or ""),
            "inventory_expires": self._inventory_cache_expiry(candidate),
            "config_key": cache_key(self.config),
            "needs_root_inventory": str(candidate.get("intended_scope") or
                ((contract.get("evidence") or {}).get("decision") or {}).get("scope") or "") in {"season", "episode"},
        }
        self.content_cache.put("continuation", stored["operation_id"], snapshot, 7 * 86400)

    def _continuation_snapshot(self, request):
        snapshot = self.content_cache.get("continuation", str(request.get("resume_operation_id") or ""))
        if not snapshot or snapshot.get("owner") != list(self._owner_key(request)):
            return None
        contract = (snapshot.get("candidate") or {}).get("media_metadata") or {}
        if (contract.get("identity") or {}).get("content_kind") != "series":
            return None
        return snapshot

    def _start_series_continuation(self, request):
        snapshot = self._continuation_snapshot(request)
        if snapshot is None:
            return self._closed("剧集资料已过期，请使用 /s 重新搜索。")
        operation = self._new_operation(request, state="running", stage="planning",
                                        status_text="正在读取已确认的剧集…", control="cancel", kind="search")
        plan_id = uuid.uuid4().hex[:10]
        operation_id = operation["operation_id"]
        self.operations[operation_id]["plan_id"] = plan_id
        self.operations[operation_id]["continued_series"] = True
        if (not snapshot.get("needs_root_inventory")
                and snapshot["inventory_expires"] > self.content_cache.now()
                and snapshot.get("config_key") == cache_key(self.config)):
            return self._continued_series_scope(request, snapshot, plan_id, operation_id)
        task_id = f"search-resume-{operation_id}"
        task = self.runtime.spawn(self._refresh_series_continuation(
            request, snapshot, plan_id, operation_id), task_id=task_id)
        self.operations[operation_id].update({"task": task, "task_id": task_id})
        return {"actions": [{"kind": "send_message", "text": "正在更新季集…"}],
                "operation": operation, "session": {"state": "close"}}

    async def _refresh_series_continuation(self, request, snapshot, plan_id, operation_id):
        try:
            candidate = deepcopy(snapshot["candidate"])
            if snapshot.get("needs_root_inventory"):
                candidate["intended_scope"] = "work"
                candidate["requested_season_number"] = None
                candidate["requested_episode_number"] = None
                contract = candidate["media_metadata"]
                contract.setdefault("evidence", {})["decision"] = {"scope": "movie_or_series"}
                contract["retrieval"] = {"media_type": "series", "scope": "work"}
            # Refresh the confirmed provider anchors; never rediscover by a title.
            candidate = await self._hydrate_selected_candidate(
                candidate, metadata_id=plan_id, raw_query=snapshot["raw_query"], require_anchor=True)
            if self.operations[operation_id]["state"] != "running":
                return
            snapshot["candidate"] = candidate
            snapshot["inventory_expires"] = self._inventory_cache_expiry(candidate)
            snapshot["config_key"] = cache_key(self.config)
            snapshot["needs_root_inventory"] = False
            result = self._continued_series_scope(request, snapshot, plan_id, operation_id)
            response = await self.host.report_operation(result["operation"])
            if not isinstance(response, dict) or response.get("accepted") is not True:
                self._release_plan(plan_id)
                self.operations[operation_id].update({"state": "interrupted", "control": ""})
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.operations[operation_id]["state"] == "cancelled":
                return
            self._release_plan(plan_id)
            await self._report_operation(operation_id, state="failed", stage="planning",
                                         status_text="季集目录更新失败，请使用 /s 重试。", control="")

    def _continued_series_scope(self, request, snapshot, plan_id, operation_id):
        candidate = rebind_metadata(snapshot["candidate"], plan_id)
        contract = candidate["media_metadata"]
        contract.setdefault("evidence", {})["decision"] = {"scope": "movie_or_series"}
        contract["retrieval"] = {"media_type": "series", "scope": "work"}
        stored = {
            "owner": self._owner_key(request), "created_at": time.time(),
            "operation_id": operation_id, "candidates": (deepcopy(candidate),),
            "selected_candidate": deepcopy(candidate), "selected_path": "", "results": [],
            "plan": {"plan_id": plan_id, "media_metadata": contract,
                     "raw_query": snapshot["raw_query"],
                     "prowlarr_queries": [], "source_queries": {}},
        }
        self.plans[plan_id] = stored
        # Reuse must not extend the freshness of an unchanged episode inventory.
        self.content_cache.put("continuation", operation_id, snapshot, 7 * 86400)
        result = self._enter_series_scope(plan_id, stored)
        action = result["actions"][0]
        action["kind"] = "send_photo" if action["kind"] == "edit_photo" else "send_message"
        result["session"] = {"state": "close"}
        self._log_measurement("search.series.continued", search_session_id=plan_id,
                              source_operation_id=request.get("resume_operation_id"),
                              operation_id=operation_id)
        return result

    def _release_plan(self, plan_id: str):
        stored = self.plans.pop(plan_id, None)
        if isinstance(stored, dict):
            if enrichment := stored.pop("_spec_enrichment", None):
                enrichment.cancel()
            for key in ("candidate_poster_task", "deferred_enrichment_task"):
                task = stored.get(key)
                if task is not None and not task.done():
                    task.cancel()
        for owner, pending in tuple(self.awaiting_scope_inputs.items()):
            if str(pending.get("plan_id") or "") == plan_id:
                self.awaiting_scope_inputs.pop(owner, None)
        self.allocator.release(plan_id)

    def _prowlarr_status_details(self, operation_id: str) -> dict:
        details = (self.operations.get(operation_id) or {}).get("details") or {}
        photo_url = str(details.get("photo_url") or "")
        return {"photo_url": photo_url} if photo_url.startswith("https://") else {}

    async def operation_control(self, request: dict) -> dict:
        operation_id = str(request.get("operation_id") or "")
        operation = self.operations.get(operation_id)
        if operation is None:
            raise FeatureError("not_found", "search operation was not found")
        if operation.get("state") in {"completed", "cancelled", "failed", "interrupted"}:
            return {"actions": [], "operation": self._operation_view(operation)}
        timeout_reason = request.get("timeout_reason")
        if timeout_reason and operation.get("state") == "handed_off":
            return {"actions": [], "operation": self._operation_view(operation)}
        try:
            operation["revision"] = max(
                int(operation.get("revision") or 0),
                int(request.get("revision") or 0),
            )
        except (TypeError, ValueError):
            pass
        action = str(request.get("action") or "")
        if action not in {"exit", "cancel"}:
            raise FeatureError("invalid_control", "search control is invalid")
        owner = (operation["chat_id"], operation["user_id"])
        if self.owner_operations.get(owner) == operation_id:
            self.awaiting_queries.discard(owner)
            self.raw_search.awaiting_queries.discard(owner)
        plan_id = str(operation.get("plan_id") or "")
        task = operation.get("task")
        stored = self.plans.get(plan_id) or {}
        if timeout_reason:
            # Host has fenced this operation already. Do not wait for the
            # worker to acknowledge cancellation or publish a second terminal.
            stored["release_search_stopped"] = True
            self._cancel_release_tasks(stored or {"operation_id": operation_id})
            if plan_id:
                self._log_completed_once(plan_id, self.plans.get(plan_id), terminal_status="interrupted")
                self._release_plan(plan_id)
            terminal = self._advance_operation(
                operation_id, state="interrupted", stage=operation["stage"],
                status_text="本次搜索已中断。", control="", details={"interruption_reason": timeout_reason},
            )
            operation["host_interrupted"] = True
            return {"actions": [], "operation": terminal}
        task_id = str(operation.get("task_id") or "")
        planning_unstarted = task_id.startswith("search-plan-") and not operation.get("planning_started")
        release_task_unstarted = (
            task_id.startswith("search-releases-")
            and not stored.get("release_search_phase")
        )
        raw_task_unstarted = (
            stored.get("kind") == "raw"
            and not stored.get("raw_worker_started")
        )
        submission_task_unstarted = (
            task_id.startswith("search-submit-")
            and not stored.get("submission_task_started")
        )
        release_task_finalizes = (
            task_id.startswith("search-releases-")
            and operation.get("state") != "awaiting_input"
            and bool(stored.get("release_search_phase"))
            and task is not None and not task.done()
            and not stored.get("selection_frozen")
        )
        if plan_id and not release_task_finalizes:
            self._log_completed_once(
                plan_id,
                self.plans.get(plan_id),
                terminal_status="cancelled",
            )
            self._release_plan(plan_id)
        if task is not None and hasattr(task, "cancel") and not task.done():
            task.cancel()
        if (
            operation.get("state") == "awaiting_input"
            or task is None
            or task.done()
            or planning_unstarted
            or release_task_unstarted
            or raw_task_unstarted
            or submission_task_unstarted
            or task_id.startswith(("search-select-", "search-resume-"))
        ):
            stored["release_search_stopped"] = True
            terminal = self._advance_operation(
                operation_id,
                state="cancelled",
                stage=operation.get("stage") or "cancelled",
                status_text="已退出搜索。",
                control="",
            )
            return {"actions": [], "operation": terminal}
        cancelling = self._advance_operation(
            operation_id,
            state="cancelling",
            stage=operation.get("stage") or "cancelling",
            status_text="正在取消搜索。",
            control="cancel",
        )
        return {"actions": [], "operation": cancelling}

    async def operation_snapshot(self, request: dict) -> dict:
        requested = str(request.get("operation_id") or "")
        terminal = {"completed", "cancelled", "failed", "handed_off", "interrupted"}
        operations = [self.operations.get(requested)] if requested else self.operations.values()
        return {"operations": [
            self._operation_view(operation)
            for operation in operations
            if operation and operation.get("state") not in terminal
        ]}

    def _exit_owner_operation(self, request):
        owner = self._owner_key(request)
        operation = self._operation_for_owner(owner)
        if operation is None:
            return self._closed("搜索已结束，用 /s 重搜。")
        self.awaiting_queries.discard(owner)
        self.raw_search.awaiting_queries.discard(owner)
        plan_id = str(operation.get("plan_id") or "")
        if plan_id:
            stored = self.plans.get(plan_id)
            if stored is not None:
                stored["release_search_stopped"] = True
                self._cancel_release_tasks(stored)
            self._log_completed_once(
                plan_id,
                self.plans.get(plan_id),
                terminal_status="cancelled",
            )
            self._release_plan(plan_id)
        view = self._advance_operation(
            operation["operation_id"],
            state="cancelled",
            stage=operation.get("stage") or "cancelled",
            status_text="已退出搜索。",
            control="",
        )
        result = self._closed("已退出搜索。")
        result["operation"] = view
        return result

    def _new_operation(
        self, request, *, state, stage, status_text, control, kind
    ):
        operation_id = uuid.uuid4().hex
        owner = self._owner_key(request)
        operation = {
            "operation_id": operation_id,
            "chat_id": owner[0],
            "user_id": owner[1],
            "state": state,
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": 1,
            "details": {},
            "kind": kind,
            "parent_operation_id": str(request.get("parent_operation_id") or ""),
        }
        self.operations[operation_id] = operation
        self.owner_operations[owner] = operation_id
        return self._operation_view(operation)

    def _forget_operation(self, operation_id, operation):
        owner = (operation["chat_id"], operation["user_id"])
        if self.owner_operations.get(owner) == operation_id:
            self.owner_operations.pop(owner)

    def _operation_for_owner(self, owner):
        operation_id = self.owner_operations.get(owner)
        return self.operations.get(operation_id) if operation_id else None

    def _advance_operation(
        self,
        operation_id,
        *,
        state,
        stage,
        status_text,
        control,
        details=None,
        next_plugin_id="",
    ):
        operation = self.operations[operation_id]
        if operation.get("host_interrupted"):
            return self._operation_view(operation)
        operation.update({
            "state": state,
            "stage": stage,
            "status_text": status_text,
            "control": control,
            "revision": int(operation.get("revision") or 0) + 1,
            "next_plugin_id": next_plugin_id if state == "handed_off" else "",
        })
        if details is not None:
            operation["details"] = deepcopy(details)
        if state in {"cancelled", "cancelling"}:
            for key in ("keyboard", "allow_running_callbacks", "telegram_visibility"):
                operation["details"].pop(key, None)
        return self._operation_view(operation)

    async def _report_operation(self, operation_id, *, optional_update=False, **changes):
        if self.operations[operation_id].get("host_interrupted"):
            return
        view = self._advance_operation(operation_id, **changes)
        if view["chat_id"] and view["user_id"]:
            operation = self.operations[operation_id]
            if not optional_update:
                operation.pop("_host_report_rejected", None)
            plan_id = str(operation.get("plan_id") or "")
            try:
                response = await self.host.report_operation(view)
            except Exception as exc:
                if not optional_update:
                    operation["_host_report_rejected"] = True
                log_search_event(
                    runtime_context.logger,
                    "search.operation_report_failed",
                    search_session_id=plan_id,
                    level="warning",
                    operation_id=operation_id,
                    state=view["state"],
                    stage=view["stage"],
                    revision=view["revision"],
                    error_code=str(
                        getattr(exc, "code", "")
                        or type(exc).__name__
                    ),
                    error_type=type(exc).__name__,
                    exception=exc,
                )
                raise
            if not isinstance(response, dict) or response.get("accepted") is not True:
                # A late metadata refresh must never interrupt a newer user
                # action, including a page change or download confirmation.
                if optional_update:
                    raise FeatureError("operation_rejected", "Host rejected an optional status update")
                operation.update({
                    "state": "interrupted",
                    "status_text": "本次搜索未启动。请查看当前任务消息。",
                    "control": "",
                    "next_plugin_id": "",
                    "_host_report_rejected": True,
                })
                log_search_event(
                    runtime_context.logger,
                    "search.operation_report_failed",
                    search_session_id=plan_id,
                    level="warning",
                    operation_id=operation_id,
                    state=view["state"],
                    stage=view["stage"],
                    revision=view["revision"],
                    error_code=str(
                        response.get("error_code")
                        if isinstance(response, dict)
                        else "invalid_response"
                    ),
                    error_type="operation_rejected",
                )
                raise FeatureError(
                    "operation_rejected",
                    "Host rejected search operation ownership",
                )
        return view

    @staticmethod
    def _operation_view(operation):
        view = {
            "operation_id": str(operation["operation_id"]),
            "chat_id": int(operation.get("chat_id") or 0),
            "user_id": int(operation.get("user_id") or 0),
            "state": str(operation.get("state") or ""),
            "stage": str(operation.get("stage") or ""),
            "status_text": str(operation.get("status_text") or ""),
            "control": str(operation.get("control") or ""),
            "revision": int(operation.get("revision") or 0),
            "details": deepcopy(operation.get("details") or {}),
        }
        if operation.get("next_plugin_id"):
            view["next_plugin_id"] = str(operation["next_plugin_id"])
        if operation.get("parent_operation_id"):
            view["details"]["parent_operation_id"] = operation["parent_operation_id"]
        if view["state"] != "handed_off":
            search_stages = {
                "prowlarr_search",
                "prowlarr_recovery",
                "release_selection",
                "release_edition_selection",
                "release_confirmation",
                "resolving_release",
                "submitting_download",
            }
            role = "search" if (
                view["stage"] in search_stages or operation.get("kind") == "raw_search"
            ) else "identity"
            if (
                role == "identity"
                and operation.get("kind") == "search"
                and (view["stage"] == "planning" or operation.get("continued_series"))
            ):
                view["details"]["defer_photo_until_media"] = True
            view["segment"] = {
                "role": role,
                "presentation_kind": "text" if role == "search" else "photo",
            }
        return view

    @staticmethod
    def _owner_key(request):
        return int(request.get("chat_id") or 0), int(request.get("user_id") or 0)

    @staticmethod
    def _closed(text: str):
        return {"actions": [{"kind": "send_message", "text": text}], "session": {"state": "close"}}
