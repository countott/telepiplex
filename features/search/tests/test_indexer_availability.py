"""The confirmed card and release requests use the same site list."""

import asyncio
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from telepiplex_search import indexer_availability
from telepiplex_search.adapters import prowlarr
from telepiplex_search.context import runtime_context
from tests.test_edition_selection import choose_work, click, movie_release


def test_confirmed_card_filters_blocked_sites_before_dispatch(monkeypatch):
    async def run():
        feature, runtime, stored, _ = await choose_work([])
        monkeypatch.setattr(runtime_context, "config", {"search": {"prowlarr": {
            "base_url": "http://prowlarr.test", "api_key": "example",
        }}})
        sites = [{"id": i, "name": f"Station {i}"} for i in range(1, 26)]
        barrier = Barrier(2, timeout=1)
        paths = []

        def get(path, timeout):
            paths.append(path)
            barrier.wait()
            if path == "/api/v1/indexer":
                return sites + [
                    sites[0], {"id": 26, "name": "Disabled", "enable": False},
                    {"id": 27, "name": "RSS only", "supportsSearch": False},
                    {"id": 28, "name": "Usenet", "protocol": "usenet"},
                ]
            assert path == "/api/v1/indexerstatus"
            return [
                {"id": 5, "indexerId": i, "disabledTill": "2099-01-01T00:00:00Z"}
                for i in (1, 2, 3, 4, 4, 26)
            ] + [{"indexerId": 5, "disabledTill": "2000-01-01T00:00:00Z"}]

        monkeypatch.setattr(prowlarr, "_prowlarr_get_json", get)
        feature.indexer_loader = prowlarr.list_prowlarr_indexers
        feature.indexer_status_loader = prowlarr.blocked_prowlarr_indexer_ids
        finish = Event()
        calls = []

        def search(query, media_type, indexer_id):
            calls.append(indexer_id)
            if indexer_id == 5:
                return [movie_release("Group", 1, "1080p")]
            if indexer_id == 6:
                raise prowlarr.ProwlarrRequestError("HTTP 400", kind="http_error", http_status=400)
            if indexer_id == 25:
                finish.wait(5)
            return []

        feature.indexer_search = search
        reports = feature.host.reports
        worker = asyncio.create_task(runtime.run("search-releases-"))
        try:
            async with asyncio.timeout(3):
                while not any("已查" in r["status_text"] for r in reports) and not worker.done():
                    await asyncio.sleep(0.01)
            identity, = [r for r in reports if r["stage"] == "identity_confirmation"]
            assert identity["status_text"].splitlines()[-1] == "Prowlarr 可用站点 21/25"
            assert identity["details"]["photo_url"] == "https://image.example/top.jpg"
            assert reports[-1]["status_text"].splitlines()[0].endswith("/21 站")
        finally:
            finish.set()
            await worker
        assert sorted(paths) == ["/api/v1/indexer", "/api/v1/indexerstatus"]
        assert sorted(calls) == list(range(5, 26))
        feature.release_search.assert_not_called()
        assert len(stored["indexer_summary"]["down_indexers"]) == 1
        assert reports[-1]["stage"] == "release_selection"
        assert "已查" not in reports[-1]["status_text"]
        detail = (await click(feature, reports[-1], "①"))["operation"]["status_text"]
        assert "活种　做种 99" in detail and "🟢" not in detail
        for report in reports:
            if report["stage"] != "identity_confirmation":
                assert "可用站点" not in report["status_text"]
                assert "失败" not in report["status_text"]

    asyncio.run(run())


def test_season_variants_use_the_same_sites_and_count_each_only_once():
    async def run():
        feature, runtime, stored, scope = await choose_work([], series=True)
        assert "可用站点" not in scope["status_text"]
        feature.indexer_loader = Mock(return_value=[{"id": i} for i in (1, 2, 3)])
        feature.indexer_status_loader = Mock(return_value={2})
        feature.indexer_search = Mock(return_value=[])
        await feature.callback({"payload": "scope:selected:season_all:1", "chat_id": 10, "user_id": 1})
        await runtime.run("search-releases-")
        feature.indexer_loader.assert_called_once()
        feature.indexer_status_loader.assert_called_once()
        assert sorted(c.args for c in feature.indexer_search.call_args_list) == sorted(
            (query, "series", site)
            for query in ("The Glory S01", "The Glory Season 01") for site in (1, 3)
        )
        identity, = [r for r in feature.host.reports if r["stage"] == "identity_confirmation"]
        assert identity["status_text"].endswith("Prowlarr 可用站点 2/3")
        assert stored["indexer_summary"]["total_indexers"] == 2
        assert "没找到匹配片源" in feature.host.reports[-1]["status_text"]
        assert "已查" not in feature.host.reports[-1]["status_text"]

    asyncio.run(run())


def test_retry_with_no_sites_ends_the_active_search_without_reopening_the_photo():
    async def run():
        feature, runtime, _, _ = await choose_work([])
        feature.indexer_loader = Mock(side_effect=[TimeoutError(), [{"id": 1}]])
        feature.indexer_status_loader = lambda: {1}
        feature.indexer_search = Mock()
        await runtime.run("search-releases-")
        recovery = feature.host.reports[-1]
        assert recovery["stage"] == "prowlarr_recovery"
        await click(feature, recovery, "重试搜索")
        await runtime.run("search-releases-")
        last = feature.host.reports[-1]
        assert last["stage"] == "prowlarr_search" and last["state"] == "failed"
        assert last["status_text"] == "暂无可用站点，已停止搜索。"
        assert not last["control"] and not last["details"].get("keyboard")
        assert len(feature.host.segments_sealed) == 1 and not feature.plans
        feature.indexer_search.assert_not_called()
        feature.release_search.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("count", [0, 25])
def test_zero_sites_ends_on_identity_without_a_search_segment(count):
    async def run():
        feature, runtime, stored, _ = await choose_work([])
        feature.indexer_loader = lambda: [{"id": i} for i in range(1, count + 1)]
        feature.indexer_status_loader = lambda: set(range(1, count + 1))
        feature.indexer_search = Mock()
        await runtime.run("search-releases-")
        last = feature.host.reports[-1]
        assert last["stage"] == "identity_confirmation" and last["state"] == "failed"
        assert last["status_text"].splitlines()[-2:] == [f"Prowlarr 可用站点 0/{count}", "已停止搜索。"]
        assert last["details"]["photo_url"] == "https://image.example/top.jpg"
        assert not last["control"] and not last["details"].get("keyboard")
        assert not feature.host.segments_sealed and not feature.plans and not runtime.tasks
        assert all(r["stage"] != "prowlarr_search" for r in feature.host.reports)
        feature.indexer_search.assert_not_called()
        feature.release_search.assert_not_called()
        assert stored["release_search_stopped"]

    asyncio.run(run())


@pytest.mark.parametrize("slow", [True, False])
def test_unknown_status_does_not_claim_a_count_or_stop_the_search(monkeypatch, slow):
    async def run():
        feature, runtime, _, _ = await choose_work([])
        finish = Event()

        def unavailable():
            if slow:
                finish.wait(3)
                return {1}
            raise ConnectionError("no status endpoint")

        monkeypatch.setattr(indexer_availability, "INDEXER_STATUS_BUDGET", 0.02)
        feature.indexer_loader = lambda: [{"id": 1}]
        feature.indexer_status_loader = unavailable
        feature.indexer_search = Mock(return_value=[])
        try:
            await asyncio.wait_for(runtime.run("search-releases-"), timeout=1)
        finally:
            finish.set()
        feature.indexer_search.assert_called_once_with("English Title", "movie", 1)
        feature.release_search.assert_not_called()
        assert all("可用站点" not in r["status_text"] for r in feature.host.reports)
        assert "没找到匹配片源" in feature.host.reports[-1]["status_text"]

    asyncio.run(run())
