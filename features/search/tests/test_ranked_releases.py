"""Offline ranked release selection, from a confirmed work through the final handoff."""

import asyncio
import base64
import threading
from unittest.mock import Mock

import pytest

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.runtime import FeatureRuntime
from telepiplex_search.adapters import prowlarr
from telepiplex_search.context import runtime_context
from telepiplex_search.release_identity import IncrementalReleases, stable_release_id
from tests.test_candidate_selection_task import setup_selection
from tests.test_edition_selection import buttons, choose_work, click, movie_release
from tests.test_feature_service import search_plan


async def search(releases, limit=1):
    feature, runtime, stored, _ = await choose_work([], releases)
    feature.config["search"]["prowlarr"]["result_limit"] = limit
    await runtime.run("search-releases-")
    return feature, runtime, stored, feature.host.reports[-1]


def test_dead_link_refills_the_same_tab_with_a_new_confirmation():
    async def run():
        rows = [movie_release(f"Group{n}", n, "1080p") for n in range(1, 4)]
        rows.append(movie_release("UHD", 4))
        feature, runtime, stored, view = await search(rows)
        original_2160 = buttons(view)["①"]
        view = (await click(feature, view, "1080p"))["operation"]
        first, second, _ = [item for item in stored["_ranked_releases"] if "1080p" in item["title"]]
        assert buttons(view)["①"].endswith(stable_release_id(first))
        feature.release_resolver = Mock(return_value="")
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        refill = feature.host.reports[-1]
        assert "已移除此片源" in refill["status_text"]
        assert len(stored["results"]) == 2 and first not in stored["results"]
        assert list(buttons(refill)) == ["2160p", "✓ 1080p", "①", "退出"]
        assert buttons(refill)["①"].endswith(stable_release_id(second))
        assert stable_release_id(first) not in stored["release_by_id"]
        assert not feature.host.calls and feature.release_resolver.call_count == 1
        with pytest.raises(FeatureError):
            await click(feature, view, "①")
        other = (await click(feature, refill, "2160p"))["operation"]
        assert buttons(other)["①"] == original_2160
        refill = (await click(feature, other, "1080p"))["operation"]
        feature.release_resolver.return_value = second["magnet_url"]
        confirm = (await click(feature, refill, "①"))["operation"]
        assert second["title"] in confirm["status_text"] and not feature.host.calls
        await click(feature, confirm, "确认下载")
        await runtime.run("search-submit-")
        assert len(feature.host.calls) == 1 and feature.release_search.call_count == 1
        assert feature.host.calls[0][2]["release"]["title"] == second["title"]
    asyncio.run(run())


def test_ambiguous_detail_skips_only_selected_release_and_refills_top_eight(monkeypatch):
    async def run():
        rows = [dict(movie_release("DV", n),
                     title=f"English.Title.2024.2160p.BDRemux.DV.HDR10.TrueHD.7.1-G{n}",
                     size=(70 - n) * 1024**3) for n in range(12)]
        rows[1].update(magnet_url="", protocol="torrent",
                       download_url="https://indexer.example/download", info_url="https://indexer.example/details")
        feature, runtime, stored, view = await search(rows, limit=12)
        assert list(buttons(view)) == ["✓ 2160p", *"①②③④⑤⑥⑦⑧", "退出"]
        assert buttons(view)["②"].endswith(stable_release_id(rows[1]))
        html = "\n".join(row["magnet_url"] for row in (rows[0], rows[2]))
        get = Mock(side_effect=[
            prowlarr.requests.ConnectionError("unavailable"),
            Mock(status_code=200, headers={}, content=html.encode(), text=html),
        ])
        monkeypatch.setattr(prowlarr.requests, "get", get)
        preview = (await click(feature, view, "②"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        refill = feature.host.reports[-1]
        assert "多条磁力链接" in refill["status_text"]
        assert [[b["text"] for b in row] for row in refill["details"]["keyboard"]] == [
            ["✓ 2160p"], list("①②③④"), list("⑤⑥⑦⑧"), ["退出"],
        ]
        assert buttons(refill)["②"].endswith(stable_release_id(rows[2]))
        assert buttons(refill)["⑧"].endswith(stable_release_id(rows[8]))
        assert stable_release_id(rows[1]) not in stored["release_by_id"]
        assert not feature.host.calls and get.call_count == 2
        with pytest.raises(FeatureError):
            await click(feature, view, "②")
        preview = (await click(feature, refill, "⑧"))["operation"]
        assert not feature.host.calls
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        assert len(feature.host.calls) == 1 and feature.host.calls[0][2]["link"] == rows[8]["magnet_url"]
        assert feature.release_search.call_count == 1
    asyncio.run(run())


@pytest.mark.parametrize("resolved", [
    "magnet:?xt=urn:btih:broken",
    "magnet:?xt=urn:btih:" + "f" * 40,
    "magnet:?xt=urn:btih:" + "1" * 40 + "&xt=urn:btih:" + "f" * 40,
])
def test_invalid_or_changed_magnet_never_seals_the_search(resolved):
    async def run():
        feature, runtime, stored, view = await search([movie_release("Group", n) for n in (1, 2)])
        first = stable_release_id(stored["results"][0])
        feature.release_resolver = Mock(return_value=resolved)
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        assert first not in stored["release_by_id"]
        assert feature.host.reports[-1]["stage"] == "release_selection"
        assert not feature.operations[stored["operation_id"]].get("search_segment_sealed")
        assert not feature.host.calls
    asyncio.run(run())


def test_same_identity_in_base32_preserves_the_resolved_link():
    async def run():
        feature, runtime, stored, view = await search([movie_release("Group", 12)])
        digest = base64.b32encode((12).to_bytes(20)).decode()
        link = f"magnet:?xt=urn:btih:{digest}&dn=Name%20Here&tr=https%3A%2F%2Ftracker.example"
        feature.release_resolver = Mock(return_value=link)
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        assert feature.host.calls[0][2]["link"] == link
    asyncio.run(run())


def test_slow_resolver_returns_to_results_and_late_reply_cannot_submit():
    async def run():
        feature, runtime, stored, view = await search([movie_release("Group", n) for n in (1, 2)])
        finish = threading.Event()
        finished = threading.Event()

        def resolve(item):
            finish.wait(2)
            finished.set()
            return item["magnet_url"]

        feature._global_prowlarr_timeout = lambda: 0.04
        feature.release_resolver = resolve
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        try:
            await asyncio.wait_for(runtime.run("search-submit-"), timeout=0.7)
        finally:
            finish.set()
        assert await asyncio.to_thread(finished.wait, 1)
        assert feature.host.reports[-1]["stage"] == "release_selection"
        assert "获取下载链接超时" in feature.host.reports[-1]["status_text"]
        assert not feature.host.calls and not stored["selection_frozen"]
    asyncio.run(run())


@pytest.mark.parametrize("immediate", [False, True])
def test_selecting_replacement_before_report_returns_keeps_the_new_preview(immediate):
    async def run():
        feature, runtime, stored, view = await search([movie_release("Group", n) for n in (1, 2)])
        visible, finish = asyncio.Event(), asyncio.Event()
        original_report = feature.host.report_operation

        async def report(operation):
            response = await original_report(operation)
            if operation["stage"] == "release_selection":
                visible.set()
                await finish.wait()
            return response

        feature.host.report_operation = report
        feature.bind_runtime(FeatureRuntime({}, "test"))
        feature.release_resolver = Mock(return_value="")
        operation = feature.operations[stored["operation_id"]]
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        old_worker = operation["task"]
        try:
            await asyncio.wait_for(visible.wait(), 1)
            refill = feature.host.reports[-1]
            replacement = (await click(feature, refill, "①"))["operation"]
            assert not feature.host.calls
            feature.release_resolver.return_value = stored["results"][0]["magnet_url"]
            if immediate:
                await click(feature, replacement, "确认下载")
        finally:
            finish.set()
            await asyncio.gather(old_worker, return_exceptions=True)
        if not immediate:
            assert operation["state"] == "awaiting_input" and operation["stage"] == "release_confirmation"
            await click(feature, replacement, "确认下载")
        await operation["task"]
        assert len(feature.host.calls) == 1 and operation["state"] == "handed_off"
    asyncio.run(run())


def test_submit_worker_spawn_failure_restores_explicit_confirmation_and_retry():
    async def run():
        feature, runtime, stored, view = await search([movie_release("Group", 1)])
        preview = (await click(feature, view, "①"))["operation"]
        spawn = runtime.spawn
        runtime.spawn = Mock(side_effect=RuntimeError("unavailable"))
        result = await click(feature, preview, "确认下载")
        failed = result["operation"]
        assert runtime.spawn.call_args.args[0].cr_frame is None
        assert failed["stage"] == "release_confirmation" and failed["state"] == "awaiting_input"
        assert "未提交" in failed["status_text"]
        assert buttons(failed) == buttons(preview) and not feature.host.calls
        runtime.spawn = spawn
        await click(feature, failed, "确认下载")
        await runtime.run("search-submit-")
        assert len(feature.host.calls) == 1
    asyncio.run(run())


@pytest.mark.parametrize("incremental", [False, True])
def test_late_hard_rejection_invalidates_old_button_even_without_an_edition(incremental, monkeypatch):
    monkeypatch.setattr(runtime_context, "config", {"search": {"scoring": {"reject_keywords": ["CAM"]}}})
    feature, _, stored, _ = setup_selection()
    contract = search_plan()["media_metadata"]
    if incremental:
        stored["_release_window"] = IncrementalReleases(contract)
    first = movie_release("Group", 2)
    second = movie_release("CAM", 2)
    feature._update_release_results(stored, [first], contract)
    assert stable_release_id(first) in stored["release_by_id"]
    feature._update_release_results(stored, [first, second], contract)
    assert not stored["results"] and not stored["release_by_id"]


@pytest.mark.parametrize("incremental", [False, True])
def test_scoring_selects_top_eight_per_resolution_before_grouping(monkeypatch, incremental):
    scoring = {
        "keyword_scores": {f"Rank{i}": 100 * i for i in range(10)},
        "indexer_scores": {"priority": 1100},
        "reject_keywords": ["CAM"],
    }
    monkeypatch.setattr(runtime_context, "config", {"search": {"scoring": scoring}})

    async def run():
        feature, _, stored, _ = setup_selection()
        contract = search_plan()["media_metadata"]
        stored.update(private_confirmed_contract=contract, selected_path="/Movies")
        if incremental:
            stored["_release_window"] = IncrementalReleases(contract)
        tabs = ["2160p", "1080p", "其他"]
        groups = []
        rows = []
        for page, resolution in enumerate(("2160p", "1080p", "4320p")):
            group = []
            for i in range(10):
                source = "BDRemux" if i % 2 else "WEB-DL"
                group.append({
                    "title": f"English.Title.2024.{resolution}.{source}.Rank{i}",
                    "magnet_url": f"magnet:?xt=urn:btih:{100 * page + i + 1:040x}",
                    "size": 40 * 1024**3, "seeders": 5,
                    "indexer": "priority" if i == 0 else "other",
                })
            rows.extend(group)
            groups.append(group)
        rows.append(dict(movie_release("CAM", 400), indexer="priority"))
        rows.append(dict(groups[0][0], magnet_url=f"magnet:?xt=urn:btih:{401:040x}", indexer="other"))
        if incremental:
            feature._update_release_results(stored, rows[:8], contract)
            live = feature._show_release_page("selected", stored, running=True)["operation"]
            assert list(buttons(live)) == ["✓ 2160p", *"①②③④⑤⑥⑦⑧", "退出"]
        feature._update_release_results(stored, rows, contract)
        assert len(stored["results"]) == 24
        view = feature._show_release_page("selected", stored)["operation"]
        for page, group in enumerate(groups):
            if page:
                view = (await click(feature, view, tabs[page]))["operation"]
            labels = list(tabs)
            labels[page] = "✓ " + labels[page]
            assert list(buttons(view)) == [*labels, *"①②③④⑤⑥⑦⑧", "退出"]
            assert view["status_text"].count("💿 蓝光重封") == 1
            assert view["status_text"].count("🌐 流媒体") == 1
            assert "筛选" not in view["status_text"]
            assert "第 1/" not in view["status_text"]
            # Score picks 0,9,8,7,6,5,4,3. Grouping only rearranges those eight.
            for number, i in zip("①②③④⑤⑥⑦⑧", (9, 7, 5, 3, 0, 8, 6, 4)):
                assert buttons(view)[number].endswith(stable_release_id(group[i]))
            preview = (await click(feature, view, "⑤"))["operation"]
            assert group[0]["title"] in preview["status_text"]
            back = (await click(feature, preview, "返回结果"))["operation"]
            assert buttons(back) == buttons(view)
            view = back
        for payload in ("filter:selected:1:open", "more:selected:1:other:2"):
            with pytest.raises(FeatureError):
                await feature.callback({"payload": payload, "chat_id": 10, "user_id": 1})
        assert not feature.host.calls
    asyncio.run(run())


def test_switching_editions_does_not_restore_failed_release():
    from tests.test_edition_selection import option

    async def run():
        rows = [movie_release("Extended.DV", 1), movie_release("Theatrical", 2)]
        feature, runtime, stored, menu = await choose_work([option("theatrical"), option("extended")], rows)
        await click(feature, menu, "加长版")
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        feature.release_resolver = Mock(return_value="")
        preview = (await click(feature, view, "①"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        empty = feature.host.reports[-1]
        assert "已移除此片源" in empty["status_text"] and "①" not in buttons(empty)
        restored = (await click(feature, empty, "查看全部片源"))["operation"]
        assert buttons(restored)["①"].endswith(stable_release_id(rows[1]))
        assert stable_release_id(rows[0]) not in stored["release_by_id"]
        assert not feature.host.calls and feature.release_search.call_count == 1
    asyncio.run(run())


def test_only_owner_can_exit_the_results_and_closed_buttons_cannot_reopen_them():
    async def run():
        feature, _, stored, view = await search([movie_release("DV", 1), movie_release("Group", 2)])
        assert (await click(feature, view, "退出", user_id=2))["session"]["state"] == "close"
        assert stored["operation_id"] == view["operation_id"]
        closed = (await click(feature, view, "退出"))["operation"]
        assert closed["state"] == "cancelled" and closed["segment"]["role"] == "search"
        assert "keyboard" not in closed["details"]
        assert (await click(feature, view, "①"))["session"]["state"] == "close"
        assert not feature.plans and not feature.host.calls
    asyncio.run(run())


def test_scored_episode_handoff_keeps_scope_and_rejects_replayed_confirmation(monkeypatch):
    from copy import deepcopy

    scoring = {"keyword_scores": {"AV1": 100}}
    monkeypatch.setattr(runtime_context, "config", {"search": {"scoring": scoring}})

    async def run():
        rows = [dict(movie_release("", n), title=f"The.Glory.{episode}.1080p.WEB-DL.{tags}")
                for n, (episode, tags) in enumerate((
                    ("S01E02", "AVC"), ("S01E02", "AV1"), ("S01E03", "AV1"), ("S01", "AV1"),
                ), 1)]
        feature, runtime, stored, _ = await choose_work([], rows, series=True)
        await feature.callback({"payload": "scope:selected:episode:1:2", "chat_id": 10, "user_id": 1})
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        before = deepcopy(stored["confirmed_contract"])
        searches = feature.release_search.call_count
        assert "S01E02" in view["status_text"]
        assert buttons(view)["①"].endswith(stable_release_id(rows[1]))
        preview = (await click(feature, view, "①"))["operation"]
        assert rows[1]["title"] in preview["status_text"] and not feature.host.calls
        await click(feature, preview, "确认下载")
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        assert len(feature.host.calls) == 1 and feature.release_search.call_count == searches
        _, _, body, kwargs = feature.host.calls[0]
        assert body["link"] == rows[1]["magnet_url"] and body["media_metadata"] == before
        assert before["scope"] == {"kind": "episode", "season_number": 1, "episode_number": 2}
        assert kwargs["idempotency_key"].endswith(":release:" + stable_release_id(rows[1]))
    asyncio.run(run())
