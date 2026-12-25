"""Edition choices live between work confirmation and release discovery."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest

from telepiplex_plugin_sdk import FeatureError
from telepiplex_search.edition_selection import edition_choices
from telepiplex_search.release_identity import IncrementalReleases, stable_release_id
from tests.test_candidate_selection_task import setup_selection
from tests.test_feature_service import frozen_douban_movie_candidate, search_plan


def option(*tags, scope="movie", provider="wikidata", **extra):
    return dict(provider=provider, tags=list(tags), scope=scope, **extra)


def movie_release(label, number, scan="2160p"):
    return {
        "title": f"English.Title.2024.{label}.{scan}.WEB-DL",
        "magnet_url": f"magnet:?xt=urn:btih:{number:040x}",
        "size": number * 1024**3, "seeders": 100 - number, "indexer": "test",
    }


def buttons(view):
    return {button["text"]: button["callback_data"].removeprefix("search:")
            for row in view["details"]["keyboard"] for button in row if "callback_data" in button}


async def click(feature, view, text, *, user_id=1):
    return await feature.callback({"payload": buttons(view)[text], "chat_id": 10, "user_id": user_id})


async def choose_work(options, releases=(), *, series=False):
    feature, runtime, stored, request = setup_selection()
    if not series:
        stored["candidates"] = [frozen_douban_movie_candidate()]
    candidate = stored["candidates"][0]
    candidate["media_metadata"]["evidence"]["edition_options"] = options
    stored["plan"]["links_frozen"] = True
    feature.config.update(
        category_folder=[{"kind": "live_action_movie", "name": "电影", "path": "/Movies"},
                         {"kind": "live_action_series", "name": "剧集", "path": "/Series"}],
        search={"prowlarr": {"result_limit": 1}},
    )
    feature._hydrate_selected_candidate = AsyncMock(return_value=deepcopy(candidate))
    feature.release_search = Mock(return_value=list(releases))
    feature.indexer_summary = lambda _: {"total_indexers": 1}
    await feature.callback(request)
    await runtime.run("search-select-")
    return feature, runtime, stored, feature.host.reports[-1] if feature.host.reports else None


def test_menu_after_confirmation_then_filtered_results_and_local_switch():
    async def run():
        ordinary = movie_release("Group", 12)
        director = movie_release("Directors.Cut", 2)
        feature, runtime, stored, menu = await choose_work([
            option("directors_cut", minutes=182), option("theatrical", minutes=152),
            option("directors_cut", provider="tmdb"), option("imax", aspect_ratio="1.90:1"),
        ], [ordinary, director])
        assert menu["stage"] == "edition_selection"
        assert menu["segment"]["role"] == "identity"
        assert menu["details"]["photo_url"] == "https://image.example/top.jpg"
        assert menu["details"]["identity_confirmed"]
        assert list(buttons(menu)) == ["院线版", "导演剪辑版", "不限版本", "重选作品", "退出"]
        assert menu["status_text"].splitlines() == [
            "中文标题1 (2024)", "电影", "", "选择版本", "院线版 · 152 分钟",
            "导演剪辑版 · 182 分钟", "", "「不限版本」也会显示未标注版本的片源。",
        ]
        assert not feature.host.segments_sealed and not runtime.tasks
        assert (await click(feature, menu, "院线版", user_id=2))["session"]["state"] == "close"
        feature.release_search.assert_not_called()
        await click(feature, menu, "导演剪辑版")
        with pytest.raises(FeatureError):
            await click(feature, menu, "院线版")
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        assert view["stage"] == "release_selection"
        assert "中文标题1 (2024) · 导演剪辑版" in view["status_text"]
        assert list(buttons(view)) == ["✓ 2160p", "①", "切换版本", "退出"]
        assert [item["title"] for item in stored["results"]] == [director["title"]]
        assert "edition" not in str(stored["confirmed_contract"])
        feature.release_search.assert_called_once_with("English Title", "movie")
        change = (await click(feature, view, "切换版本"))["operation"]
        assert change["stage"] == "release_edition_selection"
        assert "当前版本 · 导演剪辑版" in change["status_text"]
        assert "IMAX" not in buttons(change) and "1.90:1" not in change["status_text"]
        assert "切换版本不会重新搜索。" in change["status_text"]
        assert change["segment"]["role"] == "search" and "photo_url" not in change["details"]
        with pytest.raises(FeatureError):
            await click(feature, menu, "院线版")
        returned = (await click(feature, change, "返回结果"))["operation"]
        assert returned["status_text"] == view["status_text"]
        change = (await click(feature, returned, "切换版本"))["operation"]
        all_versions = (await click(feature, change, "不限版本"))["operation"]
        assert [item["title"] for item in stored["results"]] == [ordinary["title"]]
        with pytest.raises(FeatureError, match="selected release is invalid"):
            await click(feature, view, "①")
        preview = (await click(feature, all_versions, "①"))["operation"]
        assert ordinary["title"] in preview["status_text"]
        assert "院线版" not in preview["status_text"]
        assert len(feature.host.segments_sealed) == 1
        assert feature.release_search.call_count == 1 and not runtime.tasks
    asyncio.run(run())


def test_unmarked_title_never_becomes_theatrical_or_silent_fallback():
    async def run():
        feature, runtime, stored, menu = await choose_work(
            [option("theatrical"), option("extended")], [movie_release("Group", 3)],
        )
        await click(feature, menu, "院线版")
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        assert view["stage"] == "release_selection"
        assert "没找到标注为「院线版」的片源" in view["status_text"]
        assert view["status_text"].count("院线版") == 1
        assert not stored["results"] and not stored["release_by_id"]
        assert list(buttons(view)) == ["查看全部片源", "切换版本", "退出"]
        switch = (await click(feature, view, "切换版本"))["operation"]
        view = (await click(feature, switch, "加长版"))["operation"]
        assert "没找到标注为「加长版」" in view["status_text"]
        view = (await click(feature, view, "查看全部片源"))["operation"]
        assert "①" in buttons(view)
        assert len(stored["results"]) == 1 and feature.release_search.call_count == 1
    asyncio.run(run())


def test_back_to_candidates_then_exit_ignores_previous_selection():
    async def run():
        feature, runtime, stored, menu = await choose_work([option("extended")])
        assert "院线版" not in buttons(menu)
        result = (await click(feature, menu, "重选作品"))["operation"]
        assert result["stage"] == "candidate_selection" and result["details"]["poster_items"]
        assert "selected_candidate" not in stored and "edition_options" not in stored
        await feature.callback({"payload": "select:selected:0", "chat_id": 10, "user_id": 1})
        await runtime.run("search-select-")
        with pytest.raises(FeatureError):
            await click(feature, menu, "加长版")
        await click(feature, feature.host.reports[-1], "退出")
        assert "selected" not in feature.plans and not runtime.tasks
        feature.release_search.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("options", [[], [option("theatrical")], [option("widescreen")],
                                     [option("imax")], [option("open_matte")],
                                     [option("theatrical", "imax"), option("open_matte")],
                                     [option("extended", scope="series")], [option("unknown")]])
def test_no_verified_alternate_skips_step(options):
    async def run():
        feature, runtime, stored, _ = await choose_work(options)
        assert "edition_options" not in stored
        await runtime.run("search-releases-")
        feature.release_search.assert_called_once()
        assert not any(view["stage"] == "edition_selection" for view in feature.host.reports)
    asyncio.run(run())


def test_whole_series_edition_precedes_scope_and_is_not_requested_twice():
    async def run():
        feature, runtime, stored, menu = await choose_work([option("extended", scope="series")], series=True)
        assert menu["stage"] == "edition_selection"
        assert "全剧" not in menu["status_text"]
        assert "加长版" not in menu["status_text"] and "加长版" in buttons(menu)
        result = (await click(feature, menu, "加长版"))["operation"]
        assert result["stage"] == "series_scope"
        assert result["status_text"].startswith("黑暗荣耀 (2022) · 加长版\n")
        assert not runtime.tasks and stored["selected_edition"]["tags"] == ["extended"]
        await click(feature, result, "全剧（共 1 季）")
        await runtime.run("search-releases-")
        assert feature.release_search.called
        assert len(feature.host.segments_sealed) == 1
    asyncio.run(run())


def test_reselect_from_scope_discards_edition_and_rejects_old_version_buttons():
    async def run():
        feature, runtime, stored, menu = await choose_work([option("extended", scope="series")], series=True)
        scope = (await click(feature, menu, "加长版"))["operation"]
        grid = (await click(feature, scope, "重选作品"))["operation"]
        assert grid["stage"] == "candidate_selection" and grid["details"]["poster_items"]
        assert not {"selected_edition", "edition_options", "edition_before_scope", "edition_scope_contract"} & stored.keys()
        await feature.callback({"payload": "select:selected:0", "chat_id": 10, "user_id": 1})
        await runtime.run("search-select-")
        assert feature.host.reports[-1]["stage"] == "edition_selection"
        with pytest.raises(FeatureError):
            await click(feature, menu, "加长版")
        assert not feature.host.segments_sealed and not runtime.tasks
        feature.release_search.assert_not_called()
    asyncio.run(run())


def test_only_selected_episode_gets_its_edition_menu_and_back_restores_inventory():
    async def run():
        feature, runtime, stored, scope = await choose_work([
            option("directors_cut", scope="episode", season=1, episode=2),
            option("extended", scope="episode", season=1, episode=3),
        ], series=True)
        assert scope["stage"] == "series_scope"
        async def choose_episode(number):
            return (await feature.callback({"payload": f"scope:selected:episode:1:{number}",
                                            "chat_id": 10, "user_id": 1}))["operation"]
        menu = await choose_episode(2)
        assert "S01E02" in menu["status_text"]
        assert list(buttons(menu)) == ["导演剪辑版", "不限版本", "重选季集", "退出"]
        assert not runtime.tasks
        await click(feature, menu, "重选季集")
        assert len(stored["plan"]["media_metadata"]["items"]) == 8
        await choose_episode(4)
        await runtime.run("search-releases-")
        assert feature.release_search.called
    asyncio.run(run())


def test_incremental_versions_keep_other_resolutions_and_drop_unresolvable_link():
    async def run():
        feature, runtime, stored, menu = await choose_work([option("extended")])
        releases = [movie_release("Regular", 1), movie_release("Extended", 2, "1080p"),
                    movie_release("Extended", 3)]
        contract = stored["plan"]["media_metadata"]
        stored.update(private_confirmed_contract=contract, selected_edition=stored["edition_options"][0],
                      _release_window=IncrementalReleases(contract))
        for count in (1, 2, 3):
            _, result = feature._update_release_results(stored, releases[:count], contract)
            assert len(result) == count - 1
        view = feature._release_view("selected", stored, running=True)
        assert "切换版本" not in str(view["data"]["keyboard"])
        assert "1080p" in str(view["data"]) and "2160p" in str(view["data"])
        for release in releases[1:]:
            result = feature._remove_unresolvable_release("selected", stored, stable_release_id(release), "test")
        assert "查看全部片源" in str(result)
        assert len(stored["_ranked_releases"]) == 1
        assert stored["_ranked_releases"][0]["title"] == releases[0]["title"]
    asyncio.run(run())


def test_frames_collapse_into_one_cut_and_disputed_runtimes_are_hidden():
    contract = search_plan()["media_metadata"]
    contract["evidence"]["edition_options"] = [
        option("ultimate", minutes=182), option("imax"), option("ultimate", minutes=184),
        option("ultimate", "imax", minutes=182), option("imax", "ultimate", aspect_ratio="1.90:1"),
    ]
    assert edition_choices(contract) == [{"tags": ["ultimate"], "label": "终极版", "detail": "终极版"}]


def test_framing_follows_size_without_a_selection_step_and_preserves_the_title():
    async def run():
        original = movie_release("IMAX.Enhanced", 2)
        feature, runtime, _, menu = await choose_work([option("open_matte")], [original])
        assert menu is None
        await runtime.run("search-releases-")
        results = feature.host.reports[-1]
        assert results["status_text"].splitlines()[0] == "中文标题1 (2024)"
        assert list(buttons(results)) == ["✓ 2160p", "①", "退出"]
        assert "① 2GB · IMAX" in results["status_text"]
        assert "OPEN" not in results["status_text"]
        feature.release_search.assert_called_once_with("English Title", "movie")
        preview = (await click(feature, results, "①"))["operation"]
        assert original["title"] in preview["status_text"].splitlines()
        assert "2GB · IMAX · 4K" in preview["status_text"]
        assert preview["status_text"].count(" · IMAX") == 1
    asyncio.run(run())


def test_selected_cut_includes_releases_with_and_without_the_documented_framing():
    async def run():
        releases = [movie_release("Directors.Cut.IMAX", 2), movie_release("Directors.Cut", 3)]
        feature, runtime, stored, menu = await choose_work(
            [option("directors_cut", "imax", minutes=145, aspect_ratio="1.90:1")], releases,
        )
        feature.config["search"]["prowlarr"]["result_limit"] = 2
        assert "导演剪辑版 · 145 分钟" in menu["status_text"]
        assert "IMAX" not in str(menu).upper() and "1.90:1" not in menu["status_text"]
        await click(feature, menu, "导演剪辑版")
        await runtime.run("search-releases-")
        results = feature.host.reports[-1]
        assert len(stored["results"]) == 2
        assert "2GB · IMAX" in results["status_text"]
        assert results["status_text"].count("IMAX") == 1
        assert list(buttons(results)) == ["✓ 2160p", "①", "②", "切换版本", "退出"]
    asyncio.run(run())


def test_empty_search_has_no_suggestion_to_switch_to_an_empty_list():
    async def run():
        feature, runtime, _, menu = await choose_work([option("extended")])
        await click(feature, menu, "加长版")
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        assert "没找到任何版本的片源。试试用 /pr 加片名搜索。" in view["status_text"]
        assert not view["details"].get("keyboard")
    asyncio.run(run())


def test_shared_tmdb_link_uses_existing_detail_before_starting_indexers(monkeypatch):
    from telepiplex_search.adapters import tmdb
    from telepiplex_search.service import SearchFeature
    from tests.test_feature_service import FakeHost, FakeRuntime

    async def run():
        detail = Mock(return_value={
            "id": 101, "title": "English Title", "original_language": "en",
            "release_date": "2024-02-03", "poster_path": "/movie.jpg",
            "translations": {"translations": [
                {"iso_639_1": "zh", "iso_3166_1": "CN", "data": {"title": "中文标题"}},
            ]},
            "release_dates": {"results": [{"iso_3166_1": "US", "release_dates": [
                {"note": "Theatrical Cut (152 min)"}, {"note": "Director's Cut (182 min)"},
                {"note": "IMAX screening"},
            ]}]},
        })
        monkeypatch.setattr(tmdb, "_tmdb_get", detail)
        feature = SearchFeature(
            config={"category_folder": [{"kind": "live_action_movie", "name": "电影", "path": "/Movies"}]},
            host=FakeHost(), indexer_loader=Mock(return_value=[{"id": 5, "name": "test"}]),
            indexer_search=Mock(return_value=[movie_release("Directors.Cut", 2)]),
        )
        feature._douban_provider = Mock(return_value={"status": "ok", "facts": [{
            "subject_id": "9001", "media_type": "movie", "chinese_title": "豆瓣电影名",
            "english_title": "English Title", "original_language": "en", "year": "2024",
        }]})
        runtime = FakeRuntime()
        feature.bind_runtime(runtime)
        request = {"chat_id": 10, "user_id": 1, "text": "https://www.themoviedb.org/movie/101"}
        await feature.message(request)
        await runtime.run("search-plan-")
        menu = feature.host.reports[-1]
        assert menu["stage"] == "edition_selection", menu["status_text"]
        candidate = next(iter(feature.plans.values()))["selected_candidate"]
        assert candidate["media_metadata"]["identity"]["chinese_title"] == "豆瓣电影名"
        assert candidate["anchor_fact_id"] == "tmdb:101"
        assert "导演剪辑版 · 182 分钟" in menu["status_text"]
        assert list(buttons(menu)) == ["院线版", "导演剪辑版", "不限版本", "退出"]
        feature.indexer_loader.assert_not_called()
        reads = detail.call_count
        await click(feature, menu, "导演剪辑版")
        await runtime.run("search-releases-")
        assert detail.call_count == reads
        feature.indexer_loader.assert_called_once()
        view = feature.host.reports[-1]
        assert view["stage"] == "release_selection", view["status_text"]
        assert "①" in buttons(view) and "导演剪辑版" in view["status_text"]
        await click(feature, view, "退出")
        await feature.message(request)
        await runtime.run("search-plan-")
        assert detail.call_count == reads
        assert feature.host.reports[-1]["stage"] == "edition_selection"
        feature._douban_provider.assert_called_once()
        await click(feature, feature.host.reports[-1], "退出")
    asyncio.run(run())


def test_late_conflicting_labels_revoke_a_previously_visible_release():
    feature, _, stored, _ = setup_selection()
    contract = search_plan()["media_metadata"]
    chosen = option("directors_cut")
    stored.update(edition_options=[chosen], selected_edition=chosen, _release_window=IncrementalReleases(contract))
    director = movie_release("Directors.Cut", 2)
    theatrical = movie_release("Theatrical", 2)
    feature._update_release_results(stored, [director], contract)
    assert stable_release_id(director) in stored["release_by_id"]
    feature._update_release_results(stored, [director, theatrical], contract)
    assert not stored["results"] and not stored["release_by_id"]
    assert stored["_ranked_releases"]


def test_poster_detail_editions_survive_a_hydration_cache_hit():
    async def run():
        feature, _, _, _ = setup_selection()
        candidate = frozen_douban_movie_candidate()
        hydrated = deepcopy(candidate)
        feature._hydrate_uncached_candidate = AsyncMock(return_value=hydrated)
        params = dict(raw_query="English Title", require_anchor=True)
        await feature._hydrate_selected_candidate(candidate, metadata_id="before", **params)
        feature._resolve_confirmed_tmdb = AsyncMock(return_value=({
            "edition_options": [option("extended", provider="tmdb")],
        }, "ok"))
        assert await feature._lookup_candidate_poster(candidate, "tmdb") == ""
        result = await feature._hydrate_selected_candidate(candidate, metadata_id="after", **params)
        assert edition_choices(result["media_metadata"])[0]["label"] == "加长版"
        feature._hydrate_uncached_candidate.assert_awaited_once()
    asyncio.run(run())


def test_title_confirmation_menu_pages_reject_stale_buttons_and_keep_numbers_off_labels():
    async def run():
        feature, runtime, stored, _ = setup_selection()
        plan = search_plan()
        plan["plan_id"] = "selected"
        plan["media_metadata"]["evidence"]["edition_options"] = [option(tag) for tag in (
            "theatrical", "directors_cut", "extended", "final_cut", "uncut", "unrated", "restored",
            "special", "ultimate", "imax", "open_matte", "widescreen",
        )]
        stored.update(plan=plan, candidates=[dict(candidate_key="legacy:selected", media_metadata=plan["media_metadata"])])
        request = {"chat_id": 10, "user_id": 1, "payload": "confirm:selected"}
        first = (await feature.callback(request))["operation"]
        assert len(first["details"]["keyboard"]) <= 10
        second = (await click(feature, first, "下一页"))["operation"]
        assert list(buttons(second)) == ["删减片段还原版", "上一页", "不限版本", "重选作品", "退出"]
        assert all(len(("search:" + data).encode()) < 48 for data in buttons(second).values())
        with pytest.raises(FeatureError):
            await click(feature, first, "导演剪辑版")
        result = (await click(feature, second, "重选作品"))["operation"]
        assert result["stage"] == "candidate_selection"
        assert "选择这部作品" in buttons(result) and not runtime.tasks
    asyncio.run(run())
