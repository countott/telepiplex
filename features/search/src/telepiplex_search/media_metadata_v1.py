"""Strict media_metadata v1 construction from frozen source links."""

from __future__ import annotations

import re

from .anchored_candidate import AnchoredCandidate
from .edition_evidence import merge_edition_options
from .entity_graph import CandidateEntity, EvidenceFact, normalize_title
from .prowlarr_query import build_prowlarr_query_chain
from .series_topology import (
    select_series_topology,
    episode_air_date,
)
from .title_policy import (
    CanonicalTitles,
    TitlePolicyError,
    resolve_title_policy,
)


class MetadataV1Error(ValueError):
    def __init__(self, code: str, missing_fields=()):
        self.code = str(code or "metadata_incomplete")
        self.missing_fields = tuple(
            str(field) for field in missing_fields or ()
        )
        message = self.code
        if self.missing_fields:
            message += ":" + ",".join(self.missing_fields)
        super().__init__(message)


def _text(value) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


def _unique(values) -> list[str]:
    result = []
    for value in values:
        value = _text(value)
        if value and value not in result:
            result.append(value)
    return result


def _unique_records(values) -> list[dict]:
    result = []
    seen = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        key = tuple(sorted(
            (str(item_key), repr(item_value))
            for item_key, item_value in value.items()
        ))
        if key not in seen:
            seen.add(key)
            result.append(dict(value))
    return result


def _first_text(root: EvidenceFact, facts, field: str) -> str:
    return _text(getattr(root, field, "")) or next(
        (
            _text(getattr(fact, field, ""))
            for fact in facts
            if _text(getattr(fact, field, ""))
        ),
        "",
    )


def _first_integer(root: EvidenceFact | None, facts, field: str) -> int | None:
    values = (getattr(root, field, None), *(
        getattr(fact, field, None) for fact in facts
    ))
    for value in values:
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _link_by_fact(candidate: AnchoredCandidate) -> dict[str, object]:
    return {link.fact_id: link for link in candidate.source_links}


def _primary_facts(candidate: AnchoredCandidate) -> tuple[EvidenceFact, ...]:
    links = _link_by_fact(candidate)
    result = tuple(
        fact
        for fact in candidate.facts
        if (
            fact.fact_id not in links
            or getattr(links[fact.fact_id], "role", "") != "related_work"
        )
    )
    return result or candidate.facts


def _root_fact(candidate: AnchoredCandidate) -> EvidenceFact:
    facts = {fact.fact_id: fact for fact in candidate.facts}
    for link in candidate.source_links:
        if link.role == "series_root" and link.fact_id in facts:
            return facts[link.fact_id]
    return facts.get(candidate.anchor_fact_id) or candidate.facts[0]


def _movie_year(candidate: AnchoredCandidate, preferred: EvidenceFact) -> str:
    """Pick the first populated year among verified bindings of this movie."""

    facts = {fact.fact_id: fact for fact in candidate.facts}
    eligible = [
        link.fact_id for link in candidate.source_links
        if link.role in {"movie", "anime_entry"}
        and link.verification in {
            "fact_verified", "verified", "provider_verified",
            "wikipedia_explicit_link", "exact",
        }
        and link.fact_id in facts
        and facts[link.fact_id].media_type == "movie"
    ]
    # The confirmed entry/root and anchor outrank supplementary bindings.
    for fact_id in dict.fromkeys((preferred.fact_id, candidate.anchor_fact_id, *eligible)):
        if fact_id not in eligible:
            continue
        year = _text(facts[fact_id].year)
        if re.fullmatch(r"[1-9][0-9]{3}", year):
            return year
    return ""


def _anime_work_root_fact(candidate: AnchoredCandidate) -> EvidenceFact:
    facts = {fact.fact_id: fact for fact in candidate.facts}
    links = [
        link
        for link in candidate.source_links
        if link.role in {"series_root", "movie"}
        and link.fact_id in facts
        and link.provider != "anilist"
    ]
    if not links:
        return facts.get(candidate.anchor_fact_id) or candidate.facts[0]

    def priority(link):
        external_ids = dict(link.external_ids or {})
        provider = _text(link.provider).casefold()
        return (
            0 if provider == "wikidata" else
            1 if _text(external_ids.get("wikidata")) else
            2 if provider == "wikipedia" else
            3 if link.fact_id == candidate.anchor_fact_id else
            4,
            link.fact_id,
        )

    return facts[min(links, key=priority).fact_id]


def _series_root_year(candidate: AnchoredCandidate, root: EvidenceFact) -> str:
    """Fill the premiere year from work roots, never seasons or later entries."""

    facts = {fact.fact_id: fact for fact in candidate.facts}
    eligible = [
        link.fact_id for link in candidate.source_links
        if (
            link.role == "series_root"
            or (link.role == "anime_entry" and link.fact_id == root.fact_id)
            or (
                link.role in {"season", "episode"}
                and link.verification in {
                    "tvdb_inventory_verified", "tmdb_inventory_verified",
                    "wikipedia_inventory_verified", "wikipedia_season_count_verified",
                }
                and link.fact_id in facts
                and facts[link.fact_id].source_season_number is None
                and link.provider in {"tvdb", "tmdb", "wikipedia"}
            )
        )
        and link.verification in {
            "fact_verified", "verified", "provider_verified",
            "wikipedia_explicit_link", "exact",
            "tvdb_inventory_verified", "tmdb_inventory_verified",
            "wikipedia_inventory_verified", "wikipedia_season_count_verified",
        }
        and link.fact_id in facts
        and facts[link.fact_id].media_type == "series"
        and facts[link.fact_id].source_season_number is None
    ]
    for fact_id in dict.fromkeys((root.fact_id, candidate.anchor_fact_id, *eligible)):
        if fact_id not in eligible:
            continue
        year = _text(facts[fact_id].year)
        if re.fullmatch(r"[1-9][0-9]{3}", year):
            return year
    return ""


def _anime_entry(
    candidate: AnchoredCandidate,
) -> tuple[object | None, EvidenceFact | None]:
    facts = {fact.fact_id: fact for fact in candidate.facts}
    entries = [
        (link, facts.get(link.fact_id))
        for link in candidate.source_links
        if link.role == "anime_entry" and link.provider == "anilist"
    ]
    entries = [value for value in entries if value[1] is not None]
    return entries[0] if len(entries) == 1 else (None, None)


def _link_ref(link) -> dict:
    if link is None:
        return {}
    external_ids = dict(getattr(link, "external_ids", {}) or {})
    provider = _text(getattr(link, "provider", "")).casefold()
    preferred = {
        "wikidata": ("wikidata",),
        "wikipedia": ("wikidata", "wikipedia"),
        "anilist": ("anilist",),
        "douban": ("douban_subject", "douban"),
        "tvdb": ("tvdb",),
        "tmdb": ("tmdb",),
    }.get(provider, (provider,))
    for key in (*preferred, *external_ids):
        value = _text(external_ids.get(key))
        if value:
            return {
                "provider": (
                    "douban" if key == "douban_subject" else key
                ),
                "id": value,
            }
    fact_id = _text(getattr(link, "fact_id", ""))
    value = fact_id.split(":", 1)[1] if ":" in fact_id else ""
    return {"provider": provider, "id": value} if provider and value else {}


def _anime_binding(
    candidate: AnchoredCandidate,
    root_link,
    entry_link,
) -> tuple[dict, dict, str, str]:
    work_root_ref = _link_ref(root_link)
    anime_entry_ref = _link_ref(entry_link)
    if not anime_entry_ref:
        return work_root_ref, {}, "", ""
    frozen_binding_kind = _text(
        getattr(entry_link, "binding_kind", "")
    ).casefold()
    frozen_binding_method = _text(
        getattr(entry_link, "binding_method", "")
    ).casefold()
    if frozen_binding_kind and frozen_binding_method:
        valid_binding = bool(
            (
                frozen_binding_kind == "same_entity"
                and work_root_ref == anime_entry_ref
            )
            or (
                frozen_binding_kind == "root_to_entry"
                and work_root_ref != anime_entry_ref
            )
        )
        if not valid_binding:
            raise MetadataV1Error(
                "metadata_conflict",
                ("anime_entry_binding",),
            )
        return (
            work_root_ref,
            anime_entry_ref,
            frozen_binding_kind,
            frozen_binding_method,
        )
    if work_root_ref == anime_entry_ref:
        return work_root_ref, anime_entry_ref, "same_entity", "direct_anilist"
    entry_ids = dict(getattr(entry_link, "external_ids", {}) or {})
    anilist_id = _text(entry_ids.get("anilist"))
    mal_id = _text(entry_ids.get("myanimelist"))
    for link in candidate.source_links:
        if link.role == "anime_entry":
            continue
        external_ids = dict(link.external_ids or {})
        source = (
            "wikidata"
            if _text(external_ids.get("wikidata"))
            else _text(link.provider).casefold() or "confirmed"
        )
        if anilist_id and _text(external_ids.get("anilist")) == anilist_id:
            return (
                work_root_ref,
                anime_entry_ref,
                "root_to_entry",
                f"{source}_anilist_id",
            )
        if mal_id and _text(external_ids.get("myanimelist")) == mal_id:
            return (
                work_root_ref,
                anime_entry_ref,
                "root_to_entry",
                f"{source}_mal_id",
            )
    return (
        work_root_ref,
        anime_entry_ref,
        "root_to_entry",
        "title_year_media_type",
    )


def _field_sources(
    facts: tuple[EvidenceFact, ...],
    *,
    values: dict[str, str],
) -> dict[str, list[dict]]:
    result = {}
    fact_fields = {
        "chinese_title": "chinese_title",
        "official_english_title": "official_english_title",
        "original_title": "original_title",
        "romanized_original_title": "romanized_original_title",
        "year": "year",
    }
    for target, fact_field in fact_fields.items():
        expected = _text(values.get(target))
        result[target] = [
            {
                "provider": fact.provider,
                "fact_id": fact.fact_id,
                "value": expected,
            }
            for fact in facts
            if expected and _text(getattr(fact, fact_field, "")) == expected
        ]
    return result


def _field_resolutions(
    facts: tuple[EvidenceFact, ...],
    *,
    values: dict,
) -> dict[str, dict]:
    fact_fields = {
        "chinese_title": "chinese_title",
        "official_english_title": "official_english_title",
        "original_title": "original_title",
        "romanized_original_title": "romanized_original_title",
        "year": "year",
        "original_language": "original_language",
        "original_release_date": "original_release_date",
        "runtime_minutes": "runtime_minutes",
        "status": "status",
        "season_count": "season_count",
        "episode_count": "episode_count",
    }
    title_fields = {
        "chinese_title",
        "official_english_title",
        "original_title",
        "romanized_original_title",
    }
    result = {}
    for target, fact_field in fact_fields.items():
        sources = []
        normalized = set()
        for fact in facts:
            value = getattr(fact, fact_field, None)
            if value is None or value == "":
                continue
            sources.append({
                "provider": fact.provider,
                "fact_id": fact.fact_id,
                "value": value,
            })
            normalized_value = (
                normalize_title(value)
                if target in title_fields
                else _text(value).casefold()
            )
            if normalized_value:
                normalized.add(normalized_value)
        result[target] = {
            "selected": values.get(target),
            "sources": sources,
            "conflict": len(normalized) > 1,
        }
    return result


def _inventory(
    facts: tuple[EvidenceFact, ...],
    *,
    trusted_episode_count: int | None = None,
    trusted_season_count: int | None = None,
    requested_season_number: int | None = None,
) -> tuple[list[dict], dict]:
    def collect(provider: str) -> list[dict]:
        items = []
        seen = set()
        for fact in facts:
            if fact.provider != provider or fact.media_type != "series":
                continue
            for raw in fact.episodes:
                if not isinstance(raw, dict):
                    continue
                try:
                    season = int(raw.get("season_number"))
                    episode = int(raw.get("episode_number"))
                except (TypeError, ValueError):
                    continue
                if season < 1 or episode < 1 or (season, episode) in seen:
                    continue
                seen.add((season, episode))
                items.append({
                    "item_id": _text(
                        raw.get("wikipedia_episode_id")
                        or raw.get("item_id")
                        or raw.get("tvdb_episode_id")
                        or raw.get("tmdb_episode_id")
                        or raw.get("id")
                    ) or f"S{season:02d}E{episode:03d}",
                    "content_role": "main_episode",
                    "season_number": season,
                    "episode_number": episode,
                    "aired": episode_air_date(raw),
                    "inventory_source": provider,
                    **{
                        key: raw[key]
                        for key in (
                            "overall_number",
                            "season_total",
                            "inventory_status",
                            "source_url",
                            "source_language",
                            "revision_id",
                            "tvdb_episode_id",
                            "tmdb_episode_id",
                            "runtime_minutes",
                        )
                        if raw.get(key) not in (None, "")
                    },
                })
        return sorted(
            items,
            key=lambda item: (
                item["season_number"],
                item["episode_number"],
            ),
        )

    profiles = {provider: collect(provider) for provider in ("wikipedia", "tvdb", "tmdb")}
    if not any(profiles.values()):
        return [], {"status": "unavailable", "selected_provider": ""}
    selected = select_series_topology(
        profiles,
        trusted_episode_count=trusted_episode_count,
        trusted_season_count=trusted_season_count,
        requested_season_number=requested_season_number,
    )
    return [dict(item) for item in selected.items], dict(selected.diagnostics)


def _series_inventory_evidence(
    facts: tuple[EvidenceFact, ...],
    items: list[dict],
    topology: dict | None = None,
) -> dict:
    source = _text(items[0].get("inventory_source")) if items else ""
    wikipedia_fact = next(
        (fact for fact in facts if fact.provider == "wikipedia"),
        None,
    )
    wikipedia_inventory = dict(
        wikipedia_fact.episode_inventory
        if wikipedia_fact is not None
        else {}
    )
    totals = {}
    if source == "wikipedia":
        raw_totals = wikipedia_inventory.get("season_totals") or {}
        for season, total in raw_totals.items():
            try:
                totals[int(season)] = int(total)
            except (TypeError, ValueError):
                continue
    if not totals:
        coordinates = {}
        for item in items:
            try:
                season = int(item.get("season_number"))
                episode = int(item.get("episode_number"))
            except (TypeError, ValueError):
                continue
            if season > 0 and episode > 0:
                coordinates.setdefault(season, set()).add(episode)
            try:
                explicit_total = int(item.get("season_total"))
            except (TypeError, ValueError):
                explicit_total = 0
            if season > 0 and explicit_total > 0:
                totals[season] = explicit_total
        for season, episodes in coordinates.items():
            totals.setdefault(season, len(episodes))
    wikipedia_status = _text(wikipedia_inventory.get("status"))
    wikipedia_error = _text(wikipedia_inventory.get("error"))
    fallback_reason = ""
    if source and source != "wikipedia" and wikipedia_status:
        fallback_reason = wikipedia_error or f"wikipedia_{wikipedia_status}"
    fallback_conflict = any(
        item.get("inventory_conflict") for item in items
    )
    return {
        "source": source,
        "status": (
            wikipedia_status
            if source == "wikipedia"
            else "conflict"
            if fallback_conflict
            else "fallback"
            if source
            else wikipedia_status or "unavailable"
        ),
        "season_totals": dict(sorted(totals.items())),
        "source_urls": list(wikipedia_inventory.get("source_urls") or ()),
        "source_revisions": dict(
            wikipedia_inventory.get("source_revisions") or {}
        ),
        "wikipedia_status": wikipedia_status,
        "wikipedia_error": wikipedia_error,
        "fallback_reason": fallback_reason,
        "topology": dict(topology or {}),
    }


def _scope(candidate: AnchoredCandidate, media_type: str) -> tuple[
    str,
    int | None,
    int | None,
]:
    if media_type == "movie":
        return "movie", None, None
    scope = candidate.intended_scope
    if scope == "movie":
        scope = "work"
    season = episode = None
    if scope in {"season", "episode"}:
        verified_inventory = {
            "tvdb_inventory_verified",
            "tmdb_inventory_verified",
            "wikipedia_inventory_verified",
        }
        if scope == "season":
            verified_inventory.add("wikipedia_season_count_verified")
        anchor_link = next(
            (
                link
                for link in candidate.source_links
                if link.fact_id == candidate.anchor_fact_id
                and link.role in {"season", "episode"}
            ),
            None,
        )
        scoped_links = [
            link
            for link in candidate.source_links
            if link.role == scope
            and link.verification in verified_inventory
        ]
        selected = anchor_link or (
            scoped_links[0] if len(scoped_links) == 1 else None
        )
        if (
            selected is None
            or selected.verification not in verified_inventory
            or selected.season_number is None
            or (scope == "episode" and selected.episode_number is None)
        ):
            raise MetadataV1Error(
                "metadata_incomplete",
                ("verified_scope",),
            )
        season = selected.season_number
        episode = selected.episode_number
    return scope, season, episode


def _poster_selection(candidate: AnchoredCandidate) -> tuple[str, str]:
    priority = {
        "tmdb": 0,
        "douban": 1,
        "wikipedia": 2,
        "wikidata": 3,
    }
    eligible = [
        item for item in candidate.poster_assets
        if item.provider in priority and _text(item.url)
    ]
    if not eligible:
        return "", ""
    selected = min(
        eligible,
        key=lambda item: (
            priority[item.provider],
            0 if item.fact_id == candidate.anchor_fact_id else 1,
            item.fact_id,
            item.url,
        ),
    )
    return selected.url, selected.provider


def _provider_statuses(candidate: AnchoredCandidate) -> dict[str, str]:
    statuses = {
        link.provider: "ok" for link in candidate.source_links
    }
    for unresolved in candidate.unresolved_sources:
        parts = unresolved.split(":", 1)
        if len(parts) == 2 and parts[0] in {
            "wikipedia",
            "wikidata",
            "douban",
            "tvdb",
            "tmdb",
            "anilist",
        }:
            statuses[parts[0]] = parts[1]
    return statuses


def build_media_metadata_v1(
    candidate: AnchoredCandidate,
    *,
    metadata_id: str,
    raw_query: str,
) -> dict:
    """Build the canonical strict contract from a frozen candidate."""

    if not isinstance(candidate, AnchoredCandidate) or not candidate.facts:
        raise MetadataV1Error("metadata_incomplete", ("candidate_facts",))
    primary_facts = _primary_facts(candidate)
    media_types = {
        fact.media_type
        for fact in primary_facts
        if fact.media_type
    }
    if len(media_types) > 1:
        raise MetadataV1Error("metadata_conflict", ("media_type",))
    if not media_types or next(iter(media_types)) not in {"movie", "series"}:
        raise MetadataV1Error("metadata_incomplete", ("media_type",))
    media_type = next(iter(media_types))
    countries = _unique(
        country for fact in primary_facts for country in fact.countries
    )
    animation = any(
        signal in _text(genre).casefold()
        for fact in primary_facts
        for genre in fact.genres
        for signal in ("animation", "animated", "anime", "动画", "動畫")
    )
    category = f"{'animated' if animation else 'live_action'}_{media_type}"
    entry_link, entry_fact = _anime_entry(candidate)
    if entry_fact is not None:
        title_facts = tuple(
            fact
            for fact in primary_facts
            if fact.fact_id == entry_fact.fact_id
            or fact.provider == "douban"
        )
        topology_facts = tuple(
            fact
            for fact in primary_facts
            if fact.fact_id != entry_fact.fact_id
        )
    else:
        title_facts = primary_facts
        topology_facts = primary_facts
    entity = CandidateEntity(candidate.candidate_id, title_facts)
    degraded_series_candidate = bool(
        media_type == "series"
        and candidate.intended_scope in {"work", "whole_series"}
        and any(
            _text(item).startswith("tvdb:")
            and not _text(item).endswith(":ok")
            for item in candidate.unresolved_sources
        )
    )
    try:
        titles = resolve_title_policy(
            entity,
            preferred_chinese_title=raw_query,
            category_kind=category,
            countries=countries,
        )
    except TitlePolicyError as exc:
        if not degraded_series_candidate:
            raise MetadataV1Error(
                "metadata_incomplete",
                ("canonical_latin_title",),
            ) from exc
        chinese_title = next(
            (
                fact.chinese_title
                for fact in title_facts
                if fact.chinese_title
            ),
            next(
                (
                    title
                    for fact in title_facts
                    for title in fact.titles
                    if _text(title)
                ),
                _text(raw_query),
            ),
        )
        original_title = next(
            (
                fact.original_title
                for fact in primary_facts
                if fact.original_title
            ),
            "",
        )
        titles = CanonicalTitles(
            chinese_title=_text(chinese_title),
            original_title=_text(original_title),
            original_language=next(
                (
                    fact.original_language
                    for fact in title_facts
                    if fact.original_language
                ),
                "",
            ),
            official_english_title="",
            romanized_original_title="",
            canonical_search_title=_text(chinese_title),
            canonical_latin_title="",
            search_title_policy="",
        )

    root = (
        _anime_work_root_fact(candidate)
        if entry_fact is not None
        else _root_fact(candidate)
    )
    root_year = root.year or next(
        (fact.year for fact in primary_facts if fact.year),
        "",
    )
    year = (
        entry_fact.year
        if entry_fact is not None and entry_fact.year
        else root_year
    )
    if media_type == "series":
        root_year = _series_root_year(candidate, root)
    if media_type == "movie":
        year = _movie_year(candidate, entry_fact or root)
        root_year = _movie_year(candidate, root)
    if not year:
        raise MetadataV1Error("metadata_incomplete", ("year",))
    root_link = next(
        (
            link
            for link in candidate.source_links
            if link.fact_id == root.fact_id
        ),
        None,
    )
    work_root_ref, anime_entry_ref, binding_kind, binding_method = (
        _anime_binding(candidate, root_link, entry_link)
    )
    scope, season_number, episode_number = _scope(
        candidate,
        media_type,
    )
    facts_by_id = {fact.fact_id: fact for fact in primary_facts}
    scope_year = next(
        (
            facts_by_id[link.fact_id].year
            for link in candidate.source_links
            if link.role in {"season", "episode"}
            and link.fact_id in facts_by_id
            and facts_by_id[link.fact_id].year
        ),
        "",
    ) if scope in {"season", "episode"} else ""
    topology_root = (
        root
        if entry_fact is None or root.fact_id != entry_fact.fact_id
        else None
    )
    trusted_season_count = _first_integer(
        topology_root,
        topology_facts,
        "season_count",
    )
    trusted_episode_count = _first_integer(
        topology_root,
        topology_facts,
        "episode_count",
    )
    inventory, topology_evidence = _inventory(
        topology_facts,
        trusted_episode_count=trusted_episode_count,
        trusted_season_count=trusted_season_count,
        requested_season_number=season_number,
    )
    series_inventory_evidence = _series_inventory_evidence(
        topology_facts,
        inventory,
        topology_evidence,
    ) if media_type == "series" else {}
    degraded_tvdb_inventory = bool(
        media_type == "series"
        and scope == "whole_series"
        and not inventory
        and any(
            _text(item).startswith("tvdb:")
            and not _text(item).endswith(":ok")
            for item in candidate.unresolved_sources
        )
    )
    degraded_episode_inventory = bool(
        media_type == "series"
        and scope == "season"
        and not inventory
        and any(
            link.role == "season"
            and link.verification == "wikipedia_season_count_verified"
            for link in candidate.source_links
        )
    )
    if not candidate.source_links or not any(
        _text(link.url) for link in candidate.source_links
    ):
        raise MetadataV1Error(
            "metadata_incomplete",
            ("source_links",),
        )
    if any(
        "unresolved_scope_link" in item
        for item in candidate.unresolved_sources
    ):
        raise MetadataV1Error(
            "metadata_incomplete",
            ("verified_scope",),
        )

    alias_facts = (entry_fact,) if entry_fact is not None else primary_facts
    aliases = _unique((
        *(title for fact in alias_facts for title in fact.titles),
        titles.chinese_title,
    ))
    genres = _unique(
        genre for fact in primary_facts for genre in fact.genres
    )
    studios = _unique(
        value for fact in primary_facts for value in fact.studios
    )
    networks = _unique(
        value for fact in primary_facts for value in fact.networks
    )
    cast = _unique_records(
        value for fact in primary_facts for value in fact.cast
    )
    crew = _unique_records(
        value for fact in primary_facts for value in fact.crew
    )
    certifications = _unique(
        value for fact in primary_facts for value in fact.certifications
    )
    backdrop_urls = _unique(
        value for fact in primary_facts for value in fact.backdrop_urls
    )
    external_ids = {}
    for fact in (root, *primary_facts):
        for key, value in fact.external_ids.items():
            external_ids.setdefault(key, value)
    external_id_records = [{
        "provider": link.provider,
        "fact_id": link.fact_id,
        "external_ids": dict(link.external_ids),
        "role": link.role,
        "season_number": link.season_number,
        "episode_number": link.episode_number,
        "proposed_season_number": link.proposed_season_number,
        "proposed_episode_number": link.proposed_episode_number,
        "verification": link.verification,
    } for link in candidate.source_links if link.external_ids]
    chinese_title = titles.chinese_title
    original_release_date = (
        _text(entry_fact.original_release_date)
        if entry_fact is not None and entry_fact.original_release_date
        else _first_text(root, topology_facts, "original_release_date")
    )
    runtime_minutes = (
        entry_fact.runtime_minutes
        if entry_fact is not None and entry_fact.runtime_minutes is not None
        else _first_integer(root, topology_facts, "runtime_minutes")
    )
    status = (
        _text(entry_fact.status)
        if entry_fact is not None and entry_fact.status
        else _first_text(root, topology_facts, "status")
    )
    season_count = trusted_season_count
    episode_count = trusted_episode_count
    query_facts = (entry_fact,) if entry_fact is not None else primary_facts
    query_titles = _unique((
        titles.canonical_search_title,
        titles.canonical_latin_title,
        *(
            fact.official_english_title
            for fact in query_facts
        ),
        *(
            fact.romanized_original_title
            for fact in query_facts
        ),
    ))
    poster, poster_source = _poster_selection(candidate)
    anime_entry_value = (
        {
            "release_format": entry_fact.release_format,
            "status": entry_fact.status,
            "year": entry_fact.year,
            "episode_count": entry_fact.episode_count,
            "runtime_minutes": entry_fact.runtime_minutes,
            "titles": {
                "native": entry_fact.original_title,
                "romaji": entry_fact.romanized_original_title,
                "english": entry_fact.official_english_title,
            },
            "relations": [dict(value) for value in entry_fact.relations],
        }
        if entry_fact is not None
        else {}
    )
    identity = {
        **titles.identity_fields(),
        "chinese_title": chinese_title,
        "aliases": aliases,
        "query_titles": query_titles,
        "countries": countries,
        "genres": genres,
        "year": year,
        "root_year": root_year,
        "scope_year": scope_year,
        "content_kind": media_type,
        "summary": candidate.primary_summary,
        "original_release_date": original_release_date,
        "runtime_minutes": runtime_minutes,
        "status": status,
        "studios": studios,
        "networks": networks,
        "cast": cast,
        "crew": crew,
        "certifications": certifications,
        "backdrop_urls": backdrop_urls,
        "season_count": season_count,
        "episode_count": episode_count,
        "poster_url": poster,
        "poster_source": poster_source,
        "external_ids": external_ids,
        "external_id_records": external_id_records,
        "root_fact_id": root.fact_id,
        **({
            "work_root_ref": work_root_ref,
            "anime_entry_ref": anime_entry_ref,
            "binding_kind": binding_kind,
            "binding_method": binding_method,
            "anime_entry": anime_entry_value,
            "anime_entry_fact_id": entry_fact.fact_id,
        } if entry_fact is not None else {}),
    }
    years = sorted({
        fact.year for fact in primary_facts if fact.year
    })
    source_title_sets = {
        tuple(fact.titles)
        for fact in primary_facts
        if fact.titles
    }
    warnings = []
    if len(years) > 1:
        warnings.append("warning:source_years_differ")
    if len(source_title_sets) > 1:
        warnings.append("warning:source_titles_differ")
    if candidate.unresolved_sources:
        warnings.append("warning:source_unresolved")
    if degraded_tvdb_inventory:
        warnings.append("warning:tvdb_inventory_unavailable")
    if degraded_episode_inventory:
        warnings.append("warning:episode_inventory_unavailable")
    if (
        series_inventory_evidence.get("wikipedia_status")
        == "parse_error"
    ):
        warnings.append("warning:wikipedia_episode_parse_error")
    if series_inventory_evidence.get("status") == "conflict":
        warnings.append("warning:episode_inventory_conflict")
    anchor_link = next(
        (
            link for link in candidate.source_links
            if link.fact_id == candidate.anchor_fact_id
        ),
        candidate.source_links[0],
    )
    contract = {
        "schema_version": 1,
        "metadata_id": _text(metadata_id),
        "confirmed": False,
        "identity": identity,
        "retrieval": {
            "media_type": media_type,
            "scope": scope,
            "query": "",
            "queries": [],
        },
        "relation": {
            "type": "standalone",
            "target_series": {},
            "source": "anchored_candidate",
        },
        "placement": {
            "library_type": media_type,
            "category_kind": category,
            "season_number": None,
            "episode_number": None,
            "mapping_kind": "standalone",
            "mapping_source": "media_metadata_v1",
            "tvdb_episode_id": "",
        },
        "source_entry": {
            "title": chinese_title or titles.canonical_latin_title,
            "url": anchor_link.url,
            "external_id": next(
                iter(anchor_link.external_ids.values()),
                "",
            ),
            "provider": anchor_link.provider,
            "verification": anchor_link.verification,
        },
        "items": inventory,
        "evidence": {
            "anchor_fact_id": candidate.anchor_fact_id,
            "edition_options": merge_edition_options(*(
                fact.edition_options for fact in primary_facts
            )),
            "source_links": [
                link.to_dict() for link in candidate.source_links
            ],
            "poster_assets": [
                poster_asset.to_dict()
                for poster_asset in candidate.poster_assets
            ],
            "source_facts": [{
                "provider": fact.provider,
                "fact_id": fact.fact_id,
                "titles": list(fact.titles),
                "year": fact.year,
                "media_type": fact.media_type,
                "countries": list(fact.countries),
                "genres": list(fact.genres),
                "original_release_date": fact.original_release_date,
                "runtime_minutes": fact.runtime_minutes,
                "status": fact.status,
                "release_format": fact.release_format,
                "relations": [dict(value) for value in fact.relations],
                "studios": list(fact.studios),
                "networks": list(fact.networks),
                "certifications": list(fact.certifications),
                "cast_count": len(fact.cast),
                "crew_count": len(fact.crew),
                "backdrop_count": len(fact.backdrop_urls),
                "season_count": fact.season_count,
                "episode_count": fact.episode_count,
                "episode_inventory_field_count": len(
                    fact.episode_inventory
                ),
                "douban_title_raw": fact.douban_title_raw,
                "season_number": fact.source_season_number,
                "external_ids": dict(fact.external_ids),
            } for fact in primary_facts],
            "provider_statuses": _provider_statuses(candidate),
            "field_sources": _field_sources(
                primary_facts,
                values={
                    **titles.identity_fields(),
                    "year": year,
                },
            ),
            "field_resolutions": _field_resolutions(
                primary_facts,
                values={
                    **titles.identity_fields(),
                    "chinese_title": chinese_title,
                    "year": year,
                    "original_release_date": original_release_date,
                    "runtime_minutes": runtime_minutes,
                    "status": status,
                    "season_count": season_count,
                    "episode_count": episode_count,
                },
            ),
            "series_inventory": series_inventory_evidence,
            "unresolved": list(candidate.unresolved_sources),
            "decision": {
                "mode": "deterministic_fact_binding",
                "scope": scope,
                "season_number": season_number,
                "episode_number": episode_number,
            },
            "verified_tvdb_special_candidates": [],
            "tvdb_official_special_candidates": [],
        },
        "warnings": warnings,
    }
    queries = build_prowlarr_query_chain(contract, raw_query)
    contract["retrieval"]["query"] = queries[0]
    contract["retrieval"]["queries"] = queries
    return contract
