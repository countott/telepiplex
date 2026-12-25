"""Exercise discovery, selected-work hydration and v2 naming with offline providers."""

import asyncio
from copy import deepcopy
import threading
from unittest.mock import Mock, patch

import pytest

from telepiplex_plugin_sdk.media_metadata_v2 import validate_media_metadata_v2
from telepiplex_search.audit_transport import AuditHost, AuditRuntime, FixtureProviders, audit_config
from telepiplex_search.content_cache import ContentCache
from telepiplex_search.context import runtime_context
from telepiplex_search.service import SearchFeature
from telepiplex_search.source_schedule import SourceScheduler


QUERY = "Sherlock 2010"
PROBE = {
    "content_shape": "season_pack",
    "observed_seasons": [2],
    "observed_episodes": [{"season_number": 2, "episode_number": 1}],
}
FACT = {
    "subject_id": "12345", "media_type": "series", "chinese_title": "中文剧名",
    "douban_title_raw": "中文剧名 第一季", "season_number": 1,
    "source_original_title": "Sherlock Season 1", "year": "2010", "original_language": "en",
    "external_ids": {"douban_subject": "12345"},
}
OK = {"source": "douban", "status": "ok", "facts": [FACT]}
MISSING = {"source": "douban", "status": "not_found", "facts": []}


@pytest.fixture
def config(monkeypatch):
    value = audit_config()
    value["metadata"]["douban"].update(enable=True, timeout=1, cache_ttl=900)
    monkeypatch.setattr(runtime_context, "config", value)
    return value


def providers(**discovery_ids):
    source = FixtureProviders({"expected_titles": ["Sherlock"], "year": "2010", "media_type": "series"})
    wikidata = source.wikidata

    def discovery(ids):
        data = wikidata(ids)
        for entity in data.values():
            entity["external_ids"].update(discovery_ids)
        return data

    source.wikidata = discovery
    return source


async def resolve(feature):
    response = await feature.metadata_capability({
        "method": "resolve_metadata", "payload": {"query": QUERY, "probe": deepcopy(PROBE)},
    })
    assert response["status"] == "resolved"
    contract = response["media_metadata"]
    assert validate_media_metadata_v2(contract, require_confirmed=True) is not None
    assert response["matched_episodes"] == [[2, 1]]
    assert contract["scope"]["kind"] == "season" and contract["scope"]["season_number"] == 2
    identity = contract["identity"]
    assert identity["primary_ref"] == {"provider": "wikidata", "id": "Q91000008"}
    assert identity["year"] == 2010
    assert identity["naming_title"] == identity["title_en"] == "Sherlock"
    assert response["presentation"]["title"] == f'{identity["title_zh"]} (Sherlock)'
    return contract


@pytest.mark.parametrize("slow", [False, True])
def test_preview_and_confirmation_share_one_read_without_mutating_preview(config, slow):
    async def run():
        gate = threading.Event()
        if not slow:
            gate.set()
        started = threading.Event()
        def lookup(*args, **kwargs):
            started.set()
            assert gate.wait(3)
            return deepcopy(OK)

        with providers().active(), patch("telepiplex_search.service.lookup_douban_evidence", side_effect=lookup) as read:
            feature = SearchFeature(config=config, host=None)
            feature.candidate_locale_timeout = .04
            try:
                plan = await feature._build_plan(QUERY, "preview")
                assert started.is_set()
                original = deepcopy(plan)
                assert plan["media_metadata"]["identity"]["chinese_title"] == (
                    "神探夏洛克" if slow else "中文剧名"
                )
                with patch.object(feature, "_lookup_douban_title", wraps=feature._lookup_douban_title) as selected:
                    pending = asyncio.create_task(resolve(feature))
                    async with asyncio.timeout(1):
                        while not selected.await_count and not pending.done():
                            await asyncio.sleep(.001)
                    gate.set()
                    result = await pending
                assert result["identity"]["title_zh"] == "中文剧名"
                assert result["identity"]["provider_refs"]["douban_subject"] == "12345"
                assert read.call_count == 1
                assert plan == original
            finally:
                gate.set()
    asyncio.run(run())


def test_cached_inventory_can_gain_a_verified_title_across_restarts(config, tmp_path):
    async def run():
        now = [100.0]
        def new_feature():
            cache = ContentCache(tmp_path / "cache.db", now=lambda: now[0])
            return SearchFeature(config=config, host=None, content_cache=cache)

        source = providers()
        with source.active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                    side_effect=[MISSING, MISSING, OK]) as read:
            first = await resolve(new_feature())
            inventory_calls = list(source.calls)
            assert first["identity"]["title_zh"] == "神探夏洛克"
            assert "douban_subject" not in first["identity"]["provider_refs"]
            now[0] += 1
            second = await resolve(new_feature())
            assert second["identity"]["title_zh"] == "中文剧名"
            # The v2 identifier binds the primary work and scope, not its label.
            assert second["metadata_id"] == first["metadata_id"]
            assert read.call_count == 3
            now[0] += 100
            restarted = new_feature()
            plan = await restarted._build_plan(QUERY, "new-preview")
            assert plan["candidates"][0]["media_metadata"]["identity"]["chinese_title"] == "中文剧名"
            assert await resolve(restarted) == second
            assert source.calls == inventory_calls
            assert read.call_count == 3
            assert first["identity"]["title_zh"] == "神探夏洛克"
    asyncio.run(run())


@pytest.mark.parametrize("invalid", [
    {"subject_id": "99999"}, {"media_type": "movie"}, {"chinese_title": "No Chinese"},
    {"identity_conflicts": ["year"]}, {"external_ids": {"imdb": "tt9988776"}},
])
def test_exact_link_mismatch_never_falls_back_to_title_matching(config, invalid):
    async def run():
        source = providers(douban_subject="12345", imdb="tt1122334")
        with source.active(), patch("telepiplex_search.service.lookup_douban_subject",
                                    return_value={**FACT, **invalid}) as exact:
            feature = SearchFeature(config=config, host=None)
            feature._douban_provider = Mock()
            assert (await resolve(feature))["identity"]["title_zh"] == "神探夏洛克"
            assert exact.called
            feature._douban_provider.assert_not_called()
    asyncio.run(run())


def test_douban_disabled_also_skips_exact_binding(config):
    async def run():
        config["metadata"]["douban"]["enable"] = False
        with providers(douban_subject="12345").active(), patch(
            "telepiplex_search.service.lookup_douban_subject",
        ) as exact:
            feature = SearchFeature(config=config, host=None)
            feature._douban_provider = Mock()
            assert (await resolve(feature))["identity"]["title_zh"] == "神探夏洛克"
            feature._douban_provider.assert_not_called()
            exact.assert_not_called()
    asyncio.run(run())


def test_timeout_leaves_frozen_contract_unchanged_but_a_new_resolution_can_recover(config):
    async def run():
        gate = threading.Event()
        def lookup(*args, **kwargs):
            gate.wait(3)
            return deepcopy(OK)

        config["metadata"]["douban"]["timeout"] = .05
        with providers().active(), patch("telepiplex_search.service.lookup_douban_evidence", side_effect=lookup):
            feature = SearchFeature(config=config, host=None)
            feature.candidate_locale_timeout = .02
            try:
                fallback = await asyncio.wait_for(resolve(feature), 1)
                assert fallback["identity"]["title_zh"] == "神探夏洛克"
                frozen = deepcopy(fallback)
            finally:
                gate.set()
            while feature.source_scheduler.in_flight_count:
                await asyncio.sleep(.001)
            assert (await resolve(feature))["identity"]["title_zh"] == "中文剧名"
            assert fallback == frozen
    asyncio.run(run())


def test_user_selection_uses_the_same_verified_name_as_rename_and_download(config):
    async def run():
        host, runtime = AuditHost(), AuditRuntime()
        source = providers()
        get_fact = source.fact
        source.fact = lambda row: {**get_fact(row), "cover_url": "https://fixtures.invalid/poster.jpg"}
        request = {"chat_id": 12, "user_id": 34}
        with source.active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                     side_effect=[MISSING, OK]) as lookup:
            feature = SearchFeature(config=config, host=host, release_resolver=lambda r: r["magnet_url"])
            feature.bind_runtime(runtime)
            async def click(payload):
                await feature.callback({**request, "payload": payload})
                await runtime.drain()
            try:
                await feature.command({**request, "command": "s", "args": QUERY.split()})
                await runtime.drain()
                plan_id, stored = next(iter(feature.plans.items()))
                await click(f"select:{plan_id}:0")
                private = stored["selected_candidate"]["media_metadata"]
                assert private["identity"]["chinese_title"] == "中文剧名"
                assert private["evidence"]["field_sources"]["chinese_title"][0]["provider"] == "douban"
                assert private["evidence"]["field_resolutions"]["chinese_title"]["selected"] == "中文剧名"
                assert "中文剧名" in host.reports[-1]["status_text"]
                await click(f"scope:{plan_id}:episode:2:1")
                contract = stored["confirmed_contract"]
                assert contract["identity"]["title_zh"] == "中文剧名"
                assert contract["scope"]["episode_number"] == 1
                release_id = next(iter(stored["release_by_id"]))
                await click(f"release:{plan_id}:{release_id}")
                await click(f"release_confirm:{plan_id}:{release_id}")
                assert host.submissions[0][0]["media_metadata"] == contract
                assert (await resolve(feature))["identity"] == contract["identity"]
                assert lookup.call_count == 2
            finally:
                await runtime.close(feature)
    asyncio.run(run())


def test_wikidata_binding_uses_douban_title_only_even_when_season_year_differs(config):
    async def run():
        source = providers(douban_subject="12345")
        # This binding points to a season, not a new work or a new episode order.
        season = {
            **FACT, "chinese_title": "中文剧名 第四季", "douban_title_raw": "中文剧名 第四季",
            "year": "2017", "season_number": 4, "episode_count": 999,
            "official_english_title": "Another Name", "genres": ["Animation"],
            "external_ids": {"douban_subject": "12345", "tvdb": "999"},
        }
        with source.active(), patch("telepiplex_search.service.lookup_douban_subject",
                                    return_value=season) as exact:
            feature = SearchFeature(config=config, host=None)
            feature._douban_provider = Mock()
            contract = await resolve(feature)
            assert contract["identity"]["title_zh"] == "中文剧名"
            assert contract["identity"]["provider_refs"] == {
                "wikidata": "Q91000008", "douban_subject": "12345",
            }
            assert contract["placement"]["category_kind"] == "live_action_series"
            exact.assert_called_once_with("12345", timeout=1, cache_ttl=900)
            feature._douban_provider.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("decisive", [True, False])
def test_unique_imdb_match_beats_weak_matches_but_ambiguous_results_do_not_bind(config, decisive):
    async def run():
        source = providers(imdb="tt1122334")
        other = {**FACT, "subject_id": "23456", "chinese_title": "另一作品",
                 "external_ids": {"douban_subject": "23456"}}
        match = deepcopy(FACT)
        if decisive:
            match["external_ids"]["imdb"] = "tt1122334"
        with source.active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                    return_value={**OK, "facts": [other, match]}):
            feature = SearchFeature(config=config, host=None)
            identity = (await resolve(feature))["identity"]
            assert identity["title_zh"] == ("中文剧名" if decisive else "神探夏洛克")
            assert identity["provider_refs"].get("douban_subject") == ("12345" if decisive else None)
    asyncio.run(run())


@pytest.mark.parametrize("ttl", [0, 60])
def test_preview_expires_independently_and_cannot_confirm_a_title(config, tmp_path, ttl):
    async def run():
        now = [100.0]
        config["metadata"]["douban"]["cache_ttl"] = ttl
        def new_feature():
            cache = ContentCache(tmp_path / "cache.db", now=lambda: now[0])
            return SearchFeature(config=config, host=None, content_cache=cache)

        with providers().active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                         side_effect=[OK, MISSING]) as read:
            first = await new_feature()._build_plan(QUERY, "first")
            assert first["media_metadata"]["identity"]["chinese_title"] == "中文剧名"
            restarted = new_feature()
            preview = await restarted._build_plan(QUERY, "cached")
            assert preview["media_metadata"]["identity"]["chinese_title"] == (
                "中文剧名" if ttl else "神探夏洛克"
            )
            assert (await resolve(restarted))["identity"]["title_zh"] == "神探夏洛克"
            now[0] += ttl + 1
            expired = await new_feature()._build_plan(QUERY, "expired")
            assert expired["media_metadata"]["identity"]["chinese_title"] == "神探夏洛克"
            assert read.call_count == 2
    asyncio.run(run())


@pytest.mark.parametrize("ttl", [0, 60])
def test_verified_name_has_its_own_expiry_and_does_not_inherit_the_inventory_ttl(config, tmp_path, ttl):
    async def run():
        now = [100.0]
        config["metadata"]["douban"]["cache_ttl"] = ttl
        def new_feature():
            cache = ContentCache(tmp_path / "cache.db", now=lambda: now[0])
            return SearchFeature(config=config, host=None, content_cache=cache)

        with providers().active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                          side_effect=[MISSING, OK, MISSING]) as read:
            first = await resolve(new_feature())
            assert first["identity"]["title_zh"] == "中文剧名"
            now[0] += ttl + 1
            second = await resolve(new_feature())
            assert second["identity"]["title_zh"] == "神探夏洛克"
            assert read.call_count == 3
    asyncio.run(run())


def test_short_title_expiry_also_bounds_shared_provider_results(config):
    async def run():
        now = [100.0]
        config["metadata"]["douban"]["cache_ttl"] = 5
        feature = SearchFeature(
            config=config, host=None, content_cache=ContentCache(now=lambda: now[0]),
            source_scheduler=SourceScheduler(clock=lambda: now[0]),
        )
        with providers().active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                         side_effect=[OK, MISSING]) as read:
            assert (await resolve(feature))["identity"]["title_zh"] == "中文剧名"
            assert read.call_count == 1
            now[0] += 6
            assert (await resolve(feature))["identity"]["title_zh"] == "神探夏洛克"
            assert read.call_count == 2
    asyncio.run(run())


def test_frozen_candidate_choice_and_replay_have_one_confirmed_name(config):
    async def run():
        source = FixtureProviders({"expected_titles": ["Fargo"], "year": "2014", "media_type": "series"})
        fact = {**FACT, "year": "1996", "media_type": "movie", "source_original_title": "Fargo"}
        with source.active(), patch("telepiplex_search.service.lookup_douban_evidence",
                                     side_effect=[MISSING, MISSING, {**OK, "facts": [fact]}]) as read:
            feature = SearchFeature(config=config, host=None)
            choices = await feature.metadata_capability({"method": "resolve_metadata", "payload": {"query": "Fargo"}})
            assert choices["status"] == "confirmation_required"
            frozen = deepcopy(choices)
            selected = next(item for item in choices["candidates"] if item["media_type"] == "movie")
            request = {"method": "confirm_metadata", "payload": {
                "resolution_id": choices["resolution_id"], "candidate_ref": selected["ref"],
            }}
            response = await feature.metadata_capability(request)
            assert response["status"] == "resolved"
            assert response["media_metadata"]["identity"]["title_zh"] == "中文剧名"
            assert response["media_metadata"]["identity"]["media_type"] == "movie"
            assert await feature.metadata_capability(request) == response
            assert choices == frozen
            assert read.call_count == 3
    asyncio.run(run())
