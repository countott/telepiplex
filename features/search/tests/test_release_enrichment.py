"""Exercise Search's live list against offline torrent metadata and delayed responses."""

import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import AsyncMock, Mock

import libtorrent as lt
import pytest

from telepiplex_search.adapters import prowlarr, torrent_metadata
from telepiplex_search.adapters.torrent_metadata import TorrentMetadataReader
from telepiplex_search.release_enrichment import ReleaseEnrichment, file_specifications
from telepiplex_search.release_formats import ReleaseSpecs
from telepiplex_search.release_identity import stable_release_id
from telepiplex_search.release_report import ReleasePage
from tests.test_edition_selection import buttons, choose_work, click, movie_release


def metainfo(names, root="Show.1080p.WEBRip.DDP5.1"):
    return lt.bencode({b"info": {
        b"name": root.encode(), b"piece length": 16384, b"pieces": b"0" * 20,
        b"files": [{b"length": 10, b"path": [name.encode()]} for name in names],
    }})


@contextmanager
def proxy(payload, *, location=""):
    requested, send = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.set()
            send.wait(5)
            self.send_response(302 if location else 200)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requested, send
        finally:
            send.set()
            server.shutdown()
            thread.join(1)


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


def test_23_episode_files_override_conflicting_folder_without_exposing_codecs():
    names = [f"Show.S03E{episode:02d}.1080p.AMZN.WEB-DL.DD5.1.H265-SiGMA.mkv" for episode in range(1, 24)]
    names += ["Extras/Behind.TrueHD7.1.mkv", "Sample.2160p.TrueHD7.1.mkv", "DDP2.0.srt"]
    root = "Desperate.Housewives.S03.1080p.AMZN.WEBRip.DDP5.1.x265-SiGMA[rartv]"
    item = {"title": "Desperate.Housewives.S03.1080p.AMZN.WEBRip.x265-SiGMA [S03]", "size": 59460118247}
    key = stable_release_id(item)
    page = ReleasePage.from_versions([item])
    first = page.render("p", "绝望主妇", {}, pending={key})
    assert first["text"].endswith("🌐 流媒体压制\n① 55.4GB · 补全中")
    facts = file_specifications(root, names)
    assert facts["channel_codec"] == "DD"
    result = page.render("p", "绝望主妇", {}, file_specs={key: facts})
    assert result["text"].endswith("🌐 流媒体\n① 55.4GB · 5.1有损")
    assert first["data"]["keyboard"] == result["data"]["keyboard"]


@pytest.mark.parametrize("other", ["AAC2.0", "TrueHD7.1", ""])
def test_mixed_or_partial_season_never_borrows_one_episodes_audio(other):
    facts = file_specifications("Show.DDP5.1", ["S01E01.1080p.DDP5.1.mkv", f"S01E02.1080p.{other}.mkv"])
    assert ReleaseSpecs(**facts).audio_label == ""
    assert facts["resolution"] == "1080p"


@pytest.mark.parametrize("folder, title", [("Show.AAC5.1", "Show"), ("Show", "Show.AAC5.1")])
def test_keep_known_channels_only_when_the_audio_codec_agrees(folder, title):
    item = {"title": title + ".1080p", "size": 1024**3}
    page = ReleasePage.from_versions([item])
    for track, label in [("AAC", "5.1有损"), ("TrueHD", "无损"), ("AAC2.0", "2.0有损")]:
        facts = file_specifications(folder, [f"Show.S01E01.{track}.mkv"])
        view = page.render("p", "Show", {}, file_specs={stable_release_id(item): facts})
        assert view["text"].endswith("① 1GB · " + label)
    mixed = file_specifications(folder, ["Show.S01E01.AAC.mkv", "Show.S01E02.DD.mkv"])
    assert page.render("p", "Show", {}, file_specs={stable_release_id(item): mixed})["text"].endswith("① 1GB · 有损")


def test_proxy_magnet_redirect_can_fill_missing_audio_without_public_network(monkeypatch):
    item = dict(movie_release("Group", 1, "1080p"), protocol="torrent")
    location = item["magnet_url"] + "&dn=English.Title.2024.1080p.WEB-DL.DDP5.1"
    monkeypatch.setattr(torrent_metadata, "_public_session", lambda: pytest.fail("unexpected public lookup"))
    with proxy(b"", location=location) as (base, _, send):
        send.set()
        reader = TorrentMetadataReader({"base_url": base})
        item["_torrent_url"] = base + "/1/download"
        facts = asyncio.run(reader.read(reader.target(item), 3))
        other = dict(item, magnet_url=movie_release("Other", 2)["magnet_url"])
        assert asyncio.run(reader.read(reader.target(other), 3)) == {}
    view = ReleasePage.from_versions([item]).render("p", "Title", {}, file_specs={stable_release_id(item): facts})
    assert view["text"].endswith("① 1GB · 5.1有损")


def test_live_list_first_then_metadata_then_preview_back_and_submission():
    async def run(base, requested, send, payload):
        digest = str(lt.torrent_info(payload).info_hashes().v1)
        link = "magnet:?xt=urn:btih:" + digest + "&dn=original"
        item = prowlarr._normalize_result({
            "title": "English.Title.2024.1080p.WEBRip.x265", "size": 1024**3,
            "protocol": "torrent", "indexerId": 9, "magnetUrl": link,
            "downloadUrl": base + "/9/download?apikey=private&link=token",
        })
        feature, runtime, stored, _ = await choose_work([], [item])
        feature.config["search"]["prowlarr"]["base_url"] = base
        feature.release_resolver = Mock(return_value=link)
        await asyncio.wait_for(runtime.run("search-releases-"), 2)
        first = feature.host.reports[-1]
        assert first["stage"] == "release_selection"
        assert "① 1GB · 补全中" in first["status_text"] and "HEVC" not in first["status_text"]
        await until(requested.is_set)
        assert not feature.host.calls and not send.is_set()
        feature.release_resolver.assert_not_called()
        send.set()
        await until(lambda: "5.1有损" in feature.host.reports[-1]["status_text"])
        done = feature.host.reports[-1]
        assert "补全中" not in done["status_text"] and "private" not in str(done)
        assert done["status_text"].endswith("🌐 流媒体\n① 1GB · 10bit · 5.1有损")
        assert done["segment"] == first["segment"] and buttons(done) == buttons(first)
        assert done["revision"] > first["revision"]
        preview = (await click(feature, done, "①"))["operation"]
        assert "流媒体 · 5.1有损" in preview["status_text"] and "HEVC" not in preview["status_text"]
        assert item["title"] in preview["status_text"]
        back = (await click(feature, preview, "返回结果"))["operation"]
        assert back["status_text"] == done["status_text"]
        assert not stored["_spec_enrichment"].pending
        preview = (await click(feature, back, "①"))["operation"]
        await click(feature, preview, "确认下载")
        await runtime.run("search-submit-")
        feature.release_resolver.assert_called_once()
        assert feature.host.calls[0][2]["link"] == link

    payload = metainfo(["English.Title.2024.1080p.WEB-DL.10bit.AC3.5.1.mkv"])
    with proxy(payload) as args:
        asyncio.run(run(*args, payload))


def test_no_enrichment_for_invalid_urls_private_magnets_or_mismatched_metadata():
    reader = TorrentMetadataReader({"base_url": "http://localhost:9696", "public_magnet_metadata": True})
    item = dict(movie_release("Test", 1), protocol="torrent")
    assert reader.target(item) is None
    for url in ("http://localhost:9696/other", "http://localhost:9696@evil.example/3/download",
                "http://localhost:9696/4/download", "https://other.example/3/download"):
        assert reader.target(dict(item, _torrent_url=url, indexer_id=3)) is None
    with proxy(metainfo(["S01E01.720p.AAC2.0.mkv"])) as (base, _, send):
        send.set()
        reader = TorrentMetadataReader({"base_url": base})
        target = reader.target(dict(item, _torrent_url=base + "/3/download"))
        assert asyncio.run(reader.read(target, 3)) == {}


def test_public_magnet_only_queries_metadata_and_removes_handle(monkeypatch, tmp_path):
    info = lt.torrent_info(metainfo(["Show.1080p.DDP5.1.mkv"]))
    digest = str(info.info_hashes().v1)
    item = dict(protocol="torrent", _public_indexer=True,
                magnet_url="magnet:?xt=urn:btih:" + digest + "&tr=https://tracker.example&dn=original")
    session = Mock()
    handle = session.add_torrent.return_value
    handle.status.return_value.has_metadata = True
    handle.torrent_file.return_value = info
    monkeypatch.setattr(torrent_metadata, "_public_session", lambda: session)
    assert TorrentMetadataReader({"public_magnet_metadata": False}).target(item) is None
    reader = TorrentMetadataReader({"public_magnet_metadata": True})
    facts = asyncio.run(reader.read(reader.target(item), 3))
    assert ReleaseSpecs(**facts).audio_label == "5.1有损"
    params = session.add_torrent.call_args.args[0]
    assert params.flags & lt.torrent_flags.upload_mode
    assert params.flags & lt.torrent_flags.default_dont_download
    assert not params.flags & lt.torrent_flags.auto_managed and not params.trackers
    session.remove_torrent.assert_called_once_with(handle)
    assert reader._session is None


def test_per_row_progress_concurrency_timeout_and_failure_are_independent():
    async def run():
        rows = [(None, movie_release("Group", n), None) for n in range(1, 7)]
        active = peak = 0
        released = asyncio.Event()

        async def read(item, timeout):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                if item is rows[0][1]:
                    await released.wait()
                    return {"bit_depth": "10bit"}
                if item is rows[1][1]:
                    raise TimeoutError
                await asyncio.Event().wait()
            finally:
                active -= 1

        reader = Mock(target=lambda item: item, read=read)
        publish = AsyncMock()
        state = ReleaseEnrichment(reader, publish, timeout=0.15, slots=asyncio.Semaphore(4), interval=0.01)
        state.observe(rows)
        assert len(state.pending) == 6
        await until(lambda: active == 4)
        released.set()
        await until(lambda: publish.await_count > 0)
        assert state.completed[stable_release_id(rows[0][1])] == {"bit_depth": "10bit"}
        assert len(state.pending) == 4
        await until(lambda: len(state.completed) == 6 and publish.await_count >= 2)
        state.observe(rows)
        assert not state.pending and peak == 4 and not active
        state.cancel()

    asyncio.run(run())


def test_fast_metadata_and_slow_indexer_can_update_the_same_live_list(monkeypatch):
    async def run():
        deliver, finish_search = asyncio.Event(), Event()

        async def read(self, target, timeout):
            assert timeout == 30
            await deliver.wait()
            return file_specifications("", ["Title.2024.1080p.DDP5.1.mkv"])

        def search(query, media_type, indexer_id):
            if indexer_id == 2:
                finish_search.wait(5)
                return []
            return [dict(movie_release("HDR10", 1, "1080p"), protocol="torrent", indexer_id=1)]

        monkeypatch.setattr(TorrentMetadataReader, "read", read)
        feature, runtime, stored, _ = await choose_work([])
        feature.config["search"]["prowlarr"].update(public_magnet_metadata=True, first_wave_indexer_ids=[1, 2])
        feature.indexer_loader = lambda: [{"id": 1, "name": "Fast", "public": True}, {"id": 2, "name": "Slow"}]
        feature.indexer_search = search
        reports = feature.host.reports
        worker = asyncio.create_task(runtime.run("search-releases-"))
        try:
            await until(lambda: reports and "补全中" in reports[-1]["status_text"])
            first = reports[-1]
            assert "① 1GB · HDR10 · 补全中" in first["status_text"]
            stored["_spec_enrichment"].interval = 0.01
            deliver.set()
            await until(lambda: "5.1有损" in reports[-1]["status_text"])
            updated = reports[-1]
            assert updated["stage"] == "prowlarr_search" and updated["details"]["allow_running_callbacks"]
            assert "① 1GB · HDR10 · 5.1有损" in updated["status_text"] and "补全中" not in updated["status_text"]
            assert buttons(first) == buttons(updated) and not worker.done()
        finally:
            finish_search.set()
            await worker
        assert reports[-1]["stage"] == "release_selection"
        assert "5.1有损" in reports[-1]["status_text"] and "补全中" not in reports[-1]["status_text"]

    asyncio.run(run())


def test_changing_pages_or_selecting_prevents_late_refresh(monkeypatch):
    async def run():
        started = asyncio.Event()

        async def late(self, target, timeout):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {"bit_depth": "12bit"}

        monkeypatch.setattr(TorrentMetadataReader, "read", late)
        items = [dict(movie_release("Group", i, resolution), protocol="torrent", _public_indexer=True)
                 for i, resolution in enumerate(("2160p", "1080p"), 1)]
        feature, runtime, stored, _ = await choose_work([], items)
        feature.config["search"]["prowlarr"].update(public_magnet_metadata=True)
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        assert "补全中" in view["status_text"]
        await asyncio.wait_for(started.wait(), 1)
        started.clear()
        second = (await click(feature, view, "1080p"))["operation"]
        assert "补全中" in second["status_text"]
        await asyncio.wait_for(started.wait(), 1)
        state = stored["_spec_enrichment"]
        preview = (await click(feature, second, "①"))["operation"]
        await asyncio.sleep(0)
        assert not state.pending and not state.completed
        assert "补全中" not in preview["status_text"] and "12bit" not in preview["status_text"]
        assert feature.operations[stored["operation_id"]]["stage"] == "release_confirmation"
        assert feature.host.reports[-1] is view and not feature.host.calls

    asyncio.run(run())


def test_rejected_spec_refresh_cannot_interrupt_a_newer_page(monkeypatch):
    async def run():
        deliver, reporting, receipt = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def read(self, target, timeout):
            await deliver.wait()
            return {"bit_depth": "10bit"}

        async def reject_stale_refresh(view):
            reporting.set()
            await receipt.wait()
            return {"accepted": False}

        monkeypatch.setattr(TorrentMetadataReader, "read", read)
        items = [dict(movie_release("First", 1), protocol="torrent", _public_indexer=True),
                 movie_release("Second", 2, "1080p")]
        feature, runtime, stored, _ = await choose_work([], items)
        feature.config["search"]["prowlarr"].update(public_magnet_metadata=True)
        await runtime.run("search-releases-")
        view = feature.host.reports[-1]
        state = stored["_spec_enrichment"]
        state.interval = 0.01
        feature.host.report_operation = reject_stale_refresh
        deliver.set()
        await asyncio.wait_for(reporting.wait(), 1)
        second = (await click(feature, view, "1080p"))["operation"]
        receipt.set()
        await state._publisher
        operation = feature.operations[stored["operation_id"]]
        assert operation["state"] == "awaiting_input"
        assert operation["status_text"] == second["status_text"] and "10bit" not in second["status_text"]
        preview = (await click(feature, second, "①"))["operation"]
        assert items[1]["title"] in preview["status_text"]

    asyncio.run(run())
