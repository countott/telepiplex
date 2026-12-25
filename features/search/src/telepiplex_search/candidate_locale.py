"""Verify Chinese work titles independently of structural metadata."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import re

from .adapters.douban import clean_douban_series_title
from .confirmed_enrichment import ConfirmedIdentity
from .content_cache import cache_key
from .entity_graph import normalize_title


class CandidateLocaleError(ValueError):
    def __init__(self, code: str):
        self.code = str(code or "douban_exact_binding_failed")
        super().__init__(self.code)


def commit_candidate_localization(plan: dict, snapshot: dict, localized: dict) -> dict:
    """Commit a pre-confirmation transaction only to its unchanged revision.

    Locale includes validated source bindings, titles and aliases, not just a
    poster patch. Nothing is attached to an already displayed/confirmed plan.
    Comparing the complete snapshot also freezes owner, candidate order, scope,
    source references and retrieval queries while this transaction is running.
    """
    if plan != snapshot:
        return deepcopy(plan)
    original_ids = [
        (item.get("candidate_id"), item.get("candidate_key"))
        for item in snapshot.get("candidates") or ()
    ]
    localized_ids = [
        (item.get("candidate_id"), item.get("candidate_key"))
        for item in localized.get("candidates") or ()
    ]
    if original_ids != localized_ids:
        return deepcopy(plan)
    return localized


def _text(value) -> str:
    return " ".join(str(value or "").replace("\xa0", " ").split())


_HAN = re.compile(r"[\u3400-\u9fff]")
_VERIFIED_MODES = {"wikidata_exact", "imdb_exact", "strong_fields"}


def _localized_chinese_title(fact: dict) -> str:
    title = _text(fact.get("chinese_title"))
    return title if _HAN.search(title) else ""


def structural_candidate(candidate: dict) -> dict:
    """Leave direct anchors intact and keep supplementary titles out of the inventory."""
    locale = candidate.get("localization") or {}
    if locale.get("provider") != "douban":
        return candidate
    result = deepcopy(candidate)
    result["source_links"] = [
        link for link in result.get("source_links") or ()
        if link.get("provider") != "douban"
        or link.get("fact_id") == result.get("anchor_fact_id")
        or (link.get("external_ids") or {}).get("douban_subject") != locale.get("subject_id")
    ]
    result.pop("douban_match_mode", None)
    result.pop("localization", None)
    # A matched subject is not itself a Wikidata P4529 assertion.
    identity = result["media_metadata"]["identity"]
    if locale.get("match_mode") != "wikidata_exact":
        (identity.get("external_ids") or {}).pop("douban_subject", None)
    return result


def work_title_identity(
    selected: ConfirmedIdentity,
    preview: ConfirmedIdentity | None = None,
) -> ConfirmedIdentity:
    """Look up the work, never a particular season or episode."""
    ids = dict(selected.external_ids)
    # Exact Wikipedia reads may omit the cross-site IDs from discovery.
    # Carry them across only when both reads agree on the same work.
    if preview and selected.media_type == preview.media_type:
        shared = ids.keys() & preview.external_ids.keys()
        keys = {"wikidata", "imdb", "douban_subject", "tvdb", "tmdb", "anilist"}
        if shared & keys:
            if any(ids[k] != preview.external_ids[k] for k in shared & keys):
                raise CandidateLocaleError("conflicting_work_ids")
            for key in ("imdb", "douban_subject"):
                if key in preview.external_ids:
                    ids.setdefault(key, preview.external_ids[key])
    return replace(
        selected,
        external_ids=ids,
        year=selected.root_year if selected.media_type == "series" else selected.year,
        season_number=None,
    )


def work_title_cache_key(identity: ConfirmedIdentity, config: dict) -> str:
    """Never share a translated title on the strength of a query string."""
    for provider in ("wikidata", "imdb", "tvdb", "tmdb", "anilist", "douban_subject"):
        if value := identity.external_ids.get(provider):
            return cache_key({
                "version": 1, "config": config, "media_type": identity.media_type,
                "work": [provider, value], "anilist": identity.external_ids.get("anilist"),
            })
    return ""


def verified_title_record(fact: dict, identity: ConfirmedIdentity) -> dict:
    """Keep only the naming evidence for an already verified work."""
    subject = _text(fact.get("subject_id") or (fact.get("external_ids") or {}).get("douban_subject"))
    imdb = _text((fact.get("external_ids") or {}).get("imdb") or identity.external_ids.get("imdb"))
    title, season = clean_douban_series_title(fact.get("chinese_title"), identity.media_type)
    if (
        not subject.isdigit()
        or fact.get("douban_match_mode") not in _VERIFIED_MODES
        or identity.external_ids.get("douban_subject", subject) != subject
        or (imdb and identity.external_ids.get("imdb", imdb).casefold() != imdb.casefold())
        or fact.get("media_type") != identity.media_type
        or not _HAN.search(title)
    ):
        raise CandidateLocaleError("invalid_douban_title")
    return {
        "subject_id": subject, "chinese_title": title, "media_type": identity.media_type,
        "douban_match_mode": fact.get("douban_match_mode"),
        "douban_title_raw": _text(fact.get("douban_title_raw") or fact.get("chinese_title")),
        "season_number": fact.get("season_number") or season,
        "external_ids": {"imdb": imdb} if imdb else {},
    }


def _apply_douban_locale(
    candidate: dict,
    fact: dict,
    *,
    match_mode: str,
    expected_subject_id: str = "",
) -> dict:
    result = deepcopy(candidate)
    identity = (
        (result.get("media_metadata") or {}).get("identity")
        if isinstance(result.get("media_metadata"), dict)
        else None
    )
    if not isinstance(identity, dict) or not isinstance(fact, dict):
        raise CandidateLocaleError("douban_binding_failed")
    subject_id = _text(
        fact.get("subject_id")
        or (fact.get("external_ids") or {}).get("douban_subject")
    )
    if not subject_id or (
        expected_subject_id and subject_id != expected_subject_id
    ):
        raise CandidateLocaleError("douban_binding_failed")
    expected_type = _text(identity.get("content_kind")).casefold()
    fact_type = _text(fact.get("media_type")).casefold()
    if (
        expected_type in {"movie", "series"}
        and fact_type in {"movie", "series"}
        and fact_type != expected_type
    ):
        raise CandidateLocaleError("douban_binding_failed")
    chinese_title = _localized_chinese_title(fact)
    if not chinese_title:
        raise CandidateLocaleError("douban_chinese_title_missing")

    previous_title = _text(identity.get("chinese_title"))
    aliases = [
        _text(value) for value in identity.get("aliases") or () if _text(value)
    ]
    if (
        previous_title
        and previous_title != chinese_title
        and previous_title not in aliases
    ):
        aliases.append(previous_title)
    identity["chinese_title"] = chinese_title
    identity["aliases"] = aliases
    identity.setdefault("external_ids", {})["douban_subject"] = subject_id
    identity.setdefault("field_sources", {})["chinese_title"] = {
        "provider": "douban",
        "subject_id": subject_id,
        "match_mode": match_mode,
        "raw_title": _text(fact.get("douban_title_raw")),
    }
    if not _text(identity.get("poster_url")) and _text(fact.get("cover_url")):
        identity["poster_url"] = _text(fact.get("cover_url"))
        result["poster_url"] = _text(fact.get("cover_url"))

    links = [
        dict(value) for value in result.get("source_links") or ()
        if isinstance(value, dict)
    ]
    if not any(
        _text(value.get("provider")).casefold() == "douban"
        and _text((value.get("external_ids") or {}).get("douban_subject"))
        == subject_id
        for value in links
    ):
        role = "movie" if expected_type == "movie" else "series_root"
        links.append({
            "provider": "douban",
            "fact_id": f"douban:{subject_id}",
            "url": _text(fact.get("url"))
            or f"https://movie.douban.com/subject/{subject_id}/",
            "external_ids": {
                **dict(fact.get("external_ids") or {}),
                "douban_subject": subject_id,
            },
            "role": role,
            "season_number": None,
            "episode_number": None,
            "verification": match_mode,
            "proposed_season_number": None,
            "proposed_episode_number": None,
        })
    result["source_links"] = links
    result["localization"] = {
        "provider": "douban",
        "subject_id": subject_id,
        "match_mode": match_mode,
    }
    result["douban_match_mode"] = match_mode
    return result


def localize_candidate_from_verified_douban(
    candidate: dict,
    fact: dict,
    *,
    match_mode: str,
) -> dict:
    """Apply one already uniqueness-verified Douban localization fact."""

    normalized_mode = _text(match_mode).casefold()
    if normalized_mode not in _VERIFIED_MODES:
        raise CandidateLocaleError("douban_match_mode_unverified")
    return _apply_douban_locale(
        candidate,
        fact,
        match_mode=normalized_mode,
    )


def apply_confirmed_title(candidate: dict, record: dict) -> dict:
    """Bind only the selected work's Chinese name before freezing v2."""
    result = localize_candidate_from_verified_douban(
        candidate, {**record, "external_ids": {}}, match_mode=record["douban_match_mode"],
    )
    contract = result["media_metadata"]
    title = contract["identity"]["chinese_title"]
    contract.setdefault("source_entry", {})["title"] = title
    link = next(
        link for link in result["source_links"]
        if link["provider"] == "douban"
        and link["external_ids"].get("douban_subject") == record["subject_id"]
    )
    link["verification"] = "fact_verified"
    contract["identity"].setdefault("external_id_records", []).append({
        key: deepcopy(value) for key, value in link.items() if key != "url"
    })
    evidence = contract.setdefault("evidence", {})
    evidence["source_links"] = deepcopy(result["source_links"])
    evidence.setdefault("provider_statuses", {})["douban"] = "ok"
    source = {"provider": "douban", "fact_id": link["fact_id"], "value": title}
    evidence.setdefault("field_sources", {})["chinese_title"] = [{
        **source, "match_mode": record["douban_match_mode"],
        "subject_id": record["subject_id"], "douban_title_raw": record["douban_title_raw"],
        "season_number": record["season_number"],
    }]
    resolution = evidence.setdefault("field_resolutions", {}).setdefault("chinese_title", {})
    sources = resolution.setdefault("sources", [])
    sources.append(source)
    resolution.update(
        selected=title,
        conflict=len({normalize_title(item["value"]) for item in sources}) > 1,
    )
    return result


def localize_candidate_from_exact_douban(
    candidate: dict,
    fact: dict,
) -> dict:
    """Apply a P4529-bound Douban title to a frozen candidate preview."""

    identity = (
        (candidate.get("media_metadata") or {}).get("identity")
        if isinstance(candidate.get("media_metadata"), dict)
        else None
    )
    if not isinstance(identity, dict):
        raise CandidateLocaleError("douban_exact_binding_failed")
    expected_id = _text(
        (identity.get("external_ids") or {}).get("douban_subject")
    )
    if not expected_id:
        raise CandidateLocaleError("douban_exact_binding_failed")
    try:
        return _apply_douban_locale(
            candidate,
            fact,
            match_mode="wikidata_exact",
            expected_subject_id=expected_id,
        )
    except CandidateLocaleError as exc:
        raise CandidateLocaleError("douban_exact_binding_failed") from exc
