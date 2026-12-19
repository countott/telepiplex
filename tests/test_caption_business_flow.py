"""Real Caption/Download/Rename composition across Host Unix-socket RPC.

Only metadata lookup, subtitle transport, and the final cloud I/O are fixtures.
Archive extraction, quality inspection, capability permissions, chunk transfer,
Rename planning, storage identity checks, and operation rendering run normally.
"""
import asyncio
import base64
from copy import deepcopy
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from tests import test_operation_pipeline_e2e as host_fixture
from tests.business_flow_storage import Memory115

ROOT = Path(__file__).resolve().parents[1]


class SubtitleMemory115(Memory115):
    """Fake cloud upload transport with real bytes, identities and SHA1."""
    def __init__(self):
        super().__init__()
        self.subtitle_contents = {}
        self.reads = []

    def read_subtitle(self, path, file_id, sha1, size):
        with self._lock:
            node = self.nodes[path]
            assert (node["file_id"], node["sha1"], node["size"]) == (file_id, sha1, size)
            self.reads.append(file_id)
            return self.subtitle_contents[file_id]

    _fresh_file_info = Memory115.get_file_info

    @staticmethod
    def _move_provider_id(item):
        return item["file_id"]

    def _remove_cached_file(self, path):
        pass

    @staticmethod
    def _item_sha1(item):
        return str(item.get("sha1") or "")

    def upload_subtitle(self, path, content):
        from telepiplex_plugin_sdk import FeatureError
        with self._lock:
            digest = hashlib.sha1(content).hexdigest()
            existing = self.nodes.get(path)
            if existing:
                if existing["sha1"] != digest:
                    raise FeatureError("target_conflict", "existing subtitle preserved")
                return {"status": "exists", "path": path, "sha1": digest, "file_id": existing["file_id"]}
            self.create_dir_recursive(str(PurePosixPath(path).parent))
            file_id = f"subtitle-{len(self.subtitle_contents) + 1}"
            self._put(path, directory=False, file_id=file_id)
            self.nodes[path].update(size=len(content), sha1=digest)
            self.subtitle_contents[file_id] = bytes(content)
            self.writes.append(("upload", path, digest))
            return {"status": "placed", "path": path, "sha1": digest, "file_id": file_id}


def _metadata():
    from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id
    value = {
        "schema_version": 2, "confirmed": True,
        "identity": {"primary_ref": {"provider": "tmdb_movie", "id": "275"},
                     "provider_refs": {"tmdb_movie": "275"}, "media_type": "movie",
                     "title_zh": "冰血暴", "title_en": "Fargo", "title_original": "Fargo", "year": 1996},
        "scope": {"kind": "movie", "season_number": None, "episode_number": None},
        "placement": {"category_kind": "live_action_movie"},
    }
    value["metadata_id"] = build_media_metadata_v2_id(value)
    return value


def _subtitle(language, extension, *, large=False, bilingual=True):
    # Synthetic unique dialogue, not a copyrighted film subtitle.
    chinese = "这是我们的测试字幕，他们已经来到这里，说话时间会随着变化。"
    if language == "cht":
        chinese = "這是我們的測試字幕，他們已經來到這裡，說話時間會隨著變化。"
    if large:
        chinese *= 120
    lines = []
    if extension == "ass":
        lines = ["[Script Info]", "ScriptType: v4.00+", "[Events]",
                 "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    for index in range(25):
        start, end = index * 3, index * 3 + 2
        text = f"{chinese} 第{index}条。"
        if extension == "ass":
            if bilingual:
                text += rf"\NThis is synthetic dialogue number {index}."
            lines.append(f"Dialogue: 0,0:{start // 60:02}:{start % 60:02}.00,0:{end // 60:02}:{end % 60:02}.00,Default,,0,0,0,,{text}")
        else:
            lines.append(f"{index + 1}\n00:{start // 60:02}:{start % 60:02},000 --> 00:{end // 60:02}:{end % 60:02},000\n{text}\n")
    return "\n".join(lines).encode()


class BundledMemory115(SubtitleMemory115):
    def __init__(self, content, series):
        super().__init__()
        self.series = series
        if series:
            self.filename = "Fargo.S01E01.1080p.mkv"
        self.subtitle_contents = {"verified": content, "mono": _subtitle("chi", "srt") if series else _subtitle("chi", "ass", bilingual=False)}

    def add_offline_task(self, link, selected_path):
        super().add_offline_task(link, selected_path)
        folder = selected_path + "/Release/Subs"
        self.create_dir_recursive(folder)
        if getattr(self, "choice", False):
            self._put(selected_path + "/Release/Fargo.1996.2160p.mkv", directory=False, file_id="alternate")
        if self.series:
            self._put(selected_path + "/Release/Fargo.S01E02.1080p.mkv", directory=False, file_id="episode2")
        for file_id, suffix in [("verified", "cht.ass"), ("mono", "chs&eng.srt" if self.series else "chs&eng.ass")]:
            stem = ("S01E01" if file_id == "verified" else "S01E02") if self.series else "Fargo.1996.1080p"
            path = f"{folder}/{stem}.{suffix}"
            self._put(path, directory=False, file_id=file_id)
            body = self.subtitle_contents[file_id]
            self.nodes[path].update(size=len(body), sha1=hashlib.sha1(body).hexdigest())
        self._put(folder + "/sample.txt", directory=False, file_id="other")
        return True


@pytest.mark.parametrize("language,extension,bundled", [
    ("chi", "srt", "transient"),
    ("chi", "srt", "retry"),
    ("chi", "srt", "unknown_language"),
    ("chi", "ass", "direct"), ("chi", "ass", "choice"), ("chi", "ass", None), ("cht", "srt", None), ("chi", "ass", "movie"), ("chi", "ass", "series"),
])
def test_caption_download_then_rename_and_standalone_across_host_rpc(tmp_path, monkeypatch, language, extension, bundled):
    for name in ("caption", "download", "rename"):
        monkeypatch.syspath_prepend(str(ROOT / "features" / name / "src"))

    async def exercise():
        from app.handlers import interaction_handler
        from app.runtime.plugin_manifest import PluginManifest
        from telepiplex_plugin_sdk.host_client import HostClient
        from telepiplex_caption.engine import CaptionEngine
        from telepiplex_caption.models import SubtitleCandidate
        from telepiplex_caption.providers import ProviderResult
        from telepiplex_caption.service import CaptionFeature
        from telepiplex_download.service import DownloadFeature
        from telepiplex_download.jobs import DownloadJobStore
        from telepiplex_rename.service import RenameFeature
        from telepiplex_rename.jobs import RenameJobStore
        from telepiplex_rename.context import runtime_context as rename_context

        series = bundled == "series"
        release_name = "Fargo.S01E02.1080p" if series else "Fargo.1996.1080p"
        expected_content = _subtitle(language, extension, large=extension == "ass")
        class SyntheticProvider:
            # Exercise ASSRT's visible credit policy with synthetic transport.
            name = "assrt" if language == "chi" else "synthetic_fixture"
            def __init__(self):
                self.queries, self.downloads = [], []
            def search(self, query):
                self.queries.append(query)
                if bundled == "transient" and len(self.queries) == 1:
                    return ProviderResult(self.name, "unavailable", ())
                if bundled == "retry" and len(self.queries) == 1:
                    return ProviderResult(self.name, "no_results", ())
                return ProviderResult(self.name, "ok", (SubtitleCandidate(
                    self.name, "synthetic-one", "Fargo", year=1996, media_type="series" if series else "movie",
                    # Labels deliberately disagree with the actual file body.
                    language="cht" if language == "chi" else "chi", subtitle_format=extension,
                    release_name=release_name, detail_url="https://assrt.net/xml/sub/42/fixture.html" if self.name == "assrt" else "https://fixture.invalid/subtitle",
                ),))
            def download(self, candidate):
                self.downloads.append(candidate.candidate_id)
                return expected_content, f"{release_name}.CHS.{extension}"
        provider = SyntheticProvider()
        harness = host_fixture.OperationPipelineEndToEndTest()
        await harness.asyncSetUp()
        storage = BundledMemory115(expected_content, series) if bundled and bundled not in {"retry", "transient", "unknown_language"} else SubtitleMemory115()
        storage.choice = bundled == "choice"
        features, clients = {}, {}
        names = ("search", "download", "rename", "caption")
        manifests = {name: PluginManifest.from_mapping(yaml.safe_load((ROOT / "features" / name / "manifest.yaml").read_text())) for name in names}
        hosts = {name: HostClient(harness.broker.socket_path, name + "-token") for name in names}
        contract = _metadata()
        if series:
            from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id
            contract["identity"].update(primary_ref={"provider": "tmdb_tv", "id": "275"},
                                        provider_refs={"tmdb_tv": "275"}, media_type="series")
            contract["scope"].update(kind="season", season_number=1)
            contract["placement"]["category_kind"] = "live_action_series"
            contract["metadata_id"] = build_media_metadata_v2_id(contract)
        metadata_calls = []
        async def resolve(request):
            assert request["method"] == "resolve_metadata"
            metadata_calls.append(deepcopy(request["payload"]))
            if bundled == "unknown_language":
                return {"status": "resolved", "media_metadata": deepcopy(contract), "subtitle_context": {"imdb_id": "tt0116282"}}
            return {"status": "resolved", "media_metadata": deepcopy(contract), "subtitle_context": {"original_language": "en", "imdb_id": "tt0116282"}}

        message_ids = iter(range(300, 2000))
        async def send(**kwargs):
            return SimpleNamespace(message_id=next(message_ids))
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), send_photo=AsyncMock(side_effect=send),
            edit_message_text=AsyncMock(), edit_message_caption=AsyncMock(), edit_message_media=AsyncMock(),
            edit_message_reply_markup=AsyncMock(), delete_message=AsyncMock())
        app = SimpleNamespace(bot=bot, bot_data={interaction_handler.COORDINATOR_KEY: harness.coordinator,
                                               interaction_handler.ROUTER_KEY: harness.router})
        harness.operation_sink.attach(lambda record: interaction_handler.render_operation(app, harness.router, record))
        config = yaml.safe_load((ROOT / "features/rename/config.default.yaml").read_text())
        config.update(ai={"enable": False}, caption_timeout=20)
        rename_context.configure({**config, "media": {"unorganized_path": "/未整理"}})
        features["download"] = DownloadFeature(config={"poll_interval": .01}, host=hosts["download"], client=storage,
                                              jobs=DownloadJobStore(tmp_path / "download.db"))
        features["rename"] = RenameFeature(config=config, host=hosts["rename"], jobs=RenameJobStore(tmp_path / "rename.db"))
        features["caption"] = CaptionFeature(config={"output_path": "/字幕", "provider_timeout_seconds": 5},
            host=hosts["caption"], state_path=tmp_path / "caption", engine=CaptionEngine({"provider_timeout_seconds": 5}, providers=[provider]))
        handlers = {
            "search": {"capabilities": {"media.search": resolve}},
            "download": {"callbacks":{"download":features["download"].callback},
                         "capabilities": {"download.provider": features["download"].download_capability,
                                           "storage.provider": features["download"].storage_capability}},
            "rename": {"capabilities": {"media.rename": features["rename"].rename_capability},
                       "events": {"download.completed": features["rename"].download_completed}},
            "caption": {"capabilities": {"subtitle.caption": features["caption"].capability},
                        "commands": {"caption": features["caption"].command},
                        "callbacks": {"caption": features["caption"].callback}},
        }
        frames, upload_chunks = [], []
        write = asyncio.StreamWriter.write
        def measure(writer, data):
            frames.append(len(data))
            return write(writer, data)
        original_storage = features["download"].storage_capability
        async def measure_storage(request):
            if request["method"] in {"upload_subtitle_chunk", "upload_verified_subtitle_chunk"}:
                upload_chunks.append(deepcopy(request["payload"]))
            return await original_storage(request)
        handlers["download"]["capabilities"]["storage.provider"] = measure_storage

        async def drain(name):
            async with asyncio.timeout(30):
                while features[name].runtime._background_tasks:
                    await asyncio.gather(*tuple(features[name].runtime._background_tasks.values()))
                    await asyncio.sleep(0)  # Allow done callbacks to unregister completed tasks.
            await harness.operation_sink.drain()

        try:
            with patch("telepiplex_download.subtitle_upload.upload", side_effect=lambda client, path, content: client.upload_subtitle(path, content)), \
                 patch.object(interaction_handler, "_segment_photo_media", AsyncMock(return_value=BytesIO(b"fixture"))), \
                 patch.object(asyncio.StreamWriter, "write", measure):
                for name in ("download", "search", "rename", "caption"):
                    clients[name] = await harness._start_runtime(manifests[name], name + "-token", **handlers[name])
                    if name in features:
                        features[name].bind_runtime(harness.runtimes[-1])
                submitted = await hosts["search"].call_capability("download.provider", "submit", {
                    "link": "magnet:?xt=urn:btih:" + "b" * 40,
                    "selected_path": "/Movies", "chat_id": 10, "user_id": 1,
                    **({"media_metadata": contract} if bundled != "direct" else {}),
                    **({"subtitle_context": {"original_language": "en"}} if bundled and bundled not in {"direct", "unknown_language"} else {}),
                }, deadline=20, idempotency_key="caption-e2e-download")
                if storage.choice:
                    async with asyncio.timeout(5):
                        while (record := harness.coordinator.get(submitted["operation_id"])) is None or record.stage != "version_choice":
                            await asyncio.sleep(.01)
                    await harness.operation_sink.drain()
                    assert record.control == "cancel" and record.state == "awaiting_input"
                    assert not storage.writes and not storage.reads
                    assert "1080p" in record.status_text and "2160p" in record.status_text
                    token = record.details["keyboard"][0][0]["callback_data"]
                    assert any(token in str(call.kwargs.get("reply_markup"))
                               for call in bot.edit_message_text.call_args_list + bot.send_message.call_args_list)
                    await clients["download"].request("callback.dispatch", {
                        "namespace":"download", "chat_id":10, "user_id":1, "payload":token.split(":",1)[1]
                    }, deadline=5)
                await drain("download")
                async with asyncio.timeout(30):
                    while not features["rename"].jobs.get("caption-e2e-download") or harness.coordinator.get(submitted["operation_id"]).state not in {"completed", "failed", "cancelled"}:
                        await asyncio.sleep(.01)
                await drain("rename")
                renamed = features["rename"].jobs.get("caption-e2e-download")
                assert renamed["state"] == "completed", renamed
                if series:
                    folder = "/Movies/冰血暴 (1996) ⋯ Fargo/Fargo Season 01/Fargo S01E"
                    assert not provider.queries and not provider.downloads and not upload_chunks
                    assert storage.nodes[folder + "01.chi.ass"]["file_id"] == "verified"
                    assert storage.nodes[folder + "02.chi.srt"]["file_id"] == "mono"
                    assert all(folder + number + ".mkv" in storage.nodes for number in ("01", "02"))
                    assert sorted(storage.reads) == ["mono", "verified"]
                    result = renamed["result"]["event_payload"]["caption_result"]
                    assert result["retained_count"] == 2 and result["added_count"] == 0
                    assert "沿用包内字幕 2 份" in renamed["result"]["terminal_operation_report"]["status_text"]
                    return
                canonical = f"/Movies/冰血暴 (1996) ⋯ Fargo/Fargo.{language}.{extension}"
                if bundled in {"retry", "unknown_language"}:
                    # No timeout, just a normal miss. Resume must target the organized video.
                    from app.handlers import plugin_handler
                    result = renamed["result"]["event_payload"]["caption_result"]
                    token = result["resume"]
                    assert len(token) == 16 and token == result["results_id"]
                    assert "pending" not in result and not upload_chunks and canonical not in storage.nodes
                    terminal = renamed["result"]["terminal_operation_report"]
                    assert "用 /caption 回复这条消息，继续补字幕" in terminal["status_text"]
                    assert token not in terminal["status_text"]
                    result_id = next(call.kwargs["message_id"] for call in bot.edit_message_text.call_args_list
                                     if call.kwargs.get("text") == terminal["status_text"])
                    reply = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=10),
                        effective_message=SimpleNamespace(reply_to_message=SimpleNamespace(message_id=result_id)))
                    assert plugin_handler._caption_reply_args(reply, harness.coordinator) == ["resume", token]
                    reply.effective_user.id = 2
                    assert not plugin_handler._caption_reply_args(reply, harness.coordinator)
                    if bundled == "unknown_language":
                        assert "原声语言未确认，暂未查找字幕。" in terminal["status_text"]
                        assert not provider.queries
                        reply.effective_user.id = 1
                        reply.effective_message.text = "/caption"
                        reply.effective_message.reply_text = AsyncMock()
                        reply.callback_query = None
                        reply.update_id = 204
                        context = SimpleNamespace(application=app, user_data={})
                        with patch.object(plugin_handler.init, "check_user", return_value=True):
                            await interaction_handler.operation_gate(reply, context)
                            await plugin_handler.dynamic_command_gateway(reply, context)
                        await drain("caption")
                        active = harness.coordinator.active(10, 1)
                        assert active.stage == "inventory_confirmation" and active.details["total"] == 1
                        assert not provider.queries
                        for expected in ("inventory_confirmation", "original_language"):
                            active = harness.coordinator.active(10, 1)
                            assert active.stage == expected
                            segment = harness.coordinator.get_active_segment(active.operation_id)
                            markup = interaction_handler.operation_markup(active, harness.router, segment=segment)
                            reply.update_id += 1
                            reply.effective_message = SimpleNamespace(message_id=segment.message_id)
                            reply.callback_query = SimpleNamespace(data=markup.inline_keyboard[0][0].callback_data,
                                                                  message=reply.effective_message, answer=AsyncMock())
                            with patch.object(plugin_handler.init, "check_user", return_value=True):
                                await interaction_handler.operation_gate(reply, context)
                                await plugin_handler.dynamic_callback_gateway(reply, context)
                            await drain("caption")
                        assert canonical in storage.nodes and len(storage.added) == 1
                        assert len(provider.queries) == 1 and provider.queries[0].video_path.endswith("/Fargo.mkv")
                        return
                    response = await clients["caption"].request("command.dispatch", {
                        "command": "caption", "args": ["results", token], "chat_id": 10, "user_id": 1,
                    }, deadline=10)
                    message = SimpleNamespace(message_id=next(message_ids))
                    command = SimpleNamespace(reply_text=AsyncMock(return_value=message))
                    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=10),
                                             effective_message=command, callback_query=None, update_id=203)
                    context = SimpleNamespace(application=app, user_data={})
                    await plugin_handler.handle_feature_result(update, context, harness.router.plugin_route("caption"), response)
                    delivered = command.reply_text.await_args
                    assert "Fargo.mkv" in delivered.args[0] and "未找到" in delivered.args[0]
                    resume = delivered.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data
                    assert resume == f"caption:resume:{token}"
                    writes_before = list(storage.writes)
                    update.effective_message = message
                    update.callback_query = SimpleNamespace(data=resume, message=message, answer=AsyncMock())
                    with patch.object(plugin_handler.init, "check_user", return_value=True):
                        await interaction_handler.operation_gate(update, context)
                        await plugin_handler.dynamic_callback_gateway(update, context)
                    await drain("caption")
                    active = harness.coordinator.active(10, 1)
                    scan = features["caption"].operations[active.operation_id]
                    assert scan["stage"] == "inventory_confirmation" and scan["details"]["total"] == 1
                    assert len(provider.queries) == 1 and storage.writes == writes_before
                    segment = harness.coordinator.get_active_segment(active.operation_id)
                    markup = interaction_handler.operation_markup(active, harness.router, segment=segment)
                    message.message_id = segment.message_id
                    update.update_id += 1
                    update.callback_query.data = markup.inline_keyboard[0][0].callback_data
                    with patch.object(plugin_handler.init, "check_user", return_value=True):
                        await interaction_handler.operation_gate(update, context)
                        await plugin_handler.dynamic_callback_gateway(update, context)
                    await drain("caption")
                    assert scan["state"] == "completed" and scan["result"]["added_count"] == 1
                    assert canonical in storage.nodes and len(storage.added) == 1
                    assert len(provider.queries) == 2 and provider.queries[1].video_path.endswith("/Fargo.mkv")
                    assert [w[0] for w in storage.writes[len(writes_before):]] == ["upload"]
                    return
                assert canonical in storage.nodes, sorted(storage.nodes)
                assert storage.nodes[canonical]["sha1"] == hashlib.sha1(expected_content).hexdigest()
                assert storage.subtitle_contents[storage.nodes[canonical]["file_id"]] == expected_content
                assert "/Movies/冰血暴 (1996) ⋯ Fargo/Fargo.mkv" in storage.nodes
                if bundled == "transient":
                    result = renamed["result"]["event_payload"]["caption_result"]
                    assert result["retried_count"] == result["added_count"] == 1
                    assert "resume" not in result
                    text = renamed["result"]["terminal_operation_report"]["status_text"]
                    assert "自动重试" not in text and "新增字幕 1 份" in text
                    assert len(provider.queries) == 2 and len(provider.downloads) == 1
                    assert len(storage.added) == 1
                    return
                if bundled == "direct":
                    completed = features["download"].jobs.get("caption-e2e-download")["result"]
                    assert {n["file_id"] for n in completed["file_tree"] if n.get("subtitle_review")} == {"verified","mono"}
                    assert completed["cleanup_deleted_paths"] == ["/Movies/Release/Subs/sample.txt"]
                    assert len(metadata_calls) == 1 and not provider.queries
                    assert storage.nodes[canonical]["file_id"] == "verified"
                    assert ("delete", "/Movies/Release/Subs/Fargo.1996.1080p.chs&eng.ass") in storage.writes
                    return
                if bundled:
                    assert storage.nodes[canonical]["file_id"] == "verified"
                    assert sorted(storage.reads) == ["mono", "verified"]
                    assert not upload_chunks and not provider.queries and not provider.downloads and not metadata_calls
                    completed = features["download"].jobs.get("caption-e2e-download")["result"]
                    assert set(completed["cleanup_deleted_paths"]) == {
                        "/Movies/Release/Subs/Fargo.1996.1080p.chs&eng.ass", "/Movies/Release/Subs/sample.txt",
                    } | ({"/Movies/Release/Fargo.1996.2160p.mkv"} if storage.choice else set())
                    result = renamed["result"]["event_payload"]["caption_result"]
                    assert result["retained_count"] == 1 and result["added_count"] == 0
                    assert "沿用包内字幕 1 份" in renamed["result"]["terminal_operation_report"]["status_text"]
                    writes = list(storage.writes)
                    replay = await clients["rename"].request("event.deliver", {
                        "event_type": "download.completed", "event_id": "duplicate-bundled", "payload": completed,
                    }, deadline=20)
                    await drain("rename")
                    assert replay["duplicate"] is True and storage.writes == writes
                    assert len(storage.reads) == 2 and not provider.queries and max(frames) <= 1_048_576
                    return
                assert next(write[0] for write in storage.writes if write[0] in {"upload", "rename", "move"}) == "upload", storage.writes
                assert renamed["result"]["event_payload"]["caption_result"]["added_count"] == 1
                assert renamed["result"]["event_payload"]["media_metadata"] == contract
                if provider.name == "assrt":
                    credit = "字幕服务由 assrt.net 提供"
                    source_page = "https://assrt.net/xml/sub/42/fixture.html"
                    terminal = renamed["result"]["terminal_operation_report"]["status_text"]
                    assert credit in terminal and source_page in terminal
                    assert any(credit in str(call.kwargs.get("text", "")) for call in bot.edit_message_text.call_args_list)
                assert provider.queries[0].video_path.endswith("Fargo.1996.1080p.mkv")
                assert provider.queries[0].original_language == "en"
                assert all(len(base64.b64decode(chunk["chunk_base64"])) <= 192 * 1024 for chunk in upload_chunks)
                if extension == "ass":
                    assert len(upload_chunks) > 1
                writes_before_replay = list(storage.writes)
                completed = features["download"].jobs.get("caption-e2e-download")["result"]
                replay = await clients["rename"].request("event.deliver", {
                    "event_type": "download.completed", "event_id": "duplicate-caption-e2e", "payload": completed,
                }, deadline=20)
                await drain("rename")
                assert replay["duplicate"] is True and storage.writes == writes_before_replay

                # Scanning is read-only until the user confirms the fixed batch.
                # Exercise the actual RPC callback instead of bypassing the UI
                # state transition or restoring the pre-confirmation behavior.
                queries_before_scan = list(provider.queries)
                downloads_before_scan = list(provider.downloads)
                metadata_before_scan = deepcopy(metadata_calls)
                chunks_before_scan = deepcopy(upload_chunks)
                inventory = await clients["caption"].request("command.dispatch", {
                    "command": "caption", "args": ["scan", "/Movies"], "chat_id": 10, "user_id": 1,
                }, deadline=20)
                await harness.operation_sink("caption", inventory["operation"])
                await drain("caption")
                scanned = features["caption"].operations[inventory["operation"]["operation_id"]]
                assert scanned["state"] == "awaiting_input", scanned
                assert scanned["stage"] == "inventory_confirmation"
                assert scanned["control"] == "exit"
                assert scanned["details"]["total"] == 1
                assert harness.coordinator.get(scanned["operation_id"]).state == "awaiting_input"
                assert provider.queries == queries_before_scan
                assert provider.downloads == downloads_before_scan
                assert metadata_calls == metadata_before_scan
                assert upload_chunks == chunks_before_scan
                assert storage.writes == writes_before_replay
                assert not storage.reads

                start = next(button for row in scanned["details"]["keyboard"] for button in row
                             if button["text"].startswith("开始补字幕"))
                namespace, payload = start["callback_data"].split(":", 1)
                confirmed = await clients["caption"].request("callback.dispatch", {
                    "namespace": namespace, "payload": payload, "chat_id": 10, "user_id": 1,
                }, deadline=20)
                assert confirmed["operation"]["operation_id"] == scanned["operation_id"]
                assert confirmed["session"]["state"] == "open"
                await harness.operation_sink("caption", confirmed["operation"])
                await drain("caption")

                # The same verified subtitle is an idempotent hit after confirmation.
                assert scanned["state"] == "completed", scanned
                assert harness.coordinator.get(scanned["operation_id"]).state == "completed"
                assert scanned["result"]["added_count"] == 0
                assert scanned["result"]["existing_count"] == 1
                assert storage.writes == writes_before_replay
                assert storage.reads == [storage.nodes[canonical]["file_id"]]
                assert provider.queries == queries_before_scan
                assert provider.downloads == downloads_before_scan
                assert upload_chunks == chunks_before_scan

                # Standalone query follows media.search -> caption -> media.rename,
                # without Download submission or the existence of a video file.
                submitted_before = list(storage.added)
                result = await clients["caption"].request("command.dispatch", {
                    "command": "caption", "args": ["Fargo", "1996"], "chat_id": 10, "user_id": 1,
                }, deadline=20)
                await harness.operation_sink("caption", result["operation"])
                await drain("caption")
                operation = features["caption"].operations[result["operation"]["operation_id"]]
                assert operation["state"] == "completed", operation
                standalone = f"/字幕/冰血暴 (1996) ⋯ Fargo/Fargo.{language}.{extension}"
                assert standalone in storage.nodes
                assert operation["result"]["added_count"] == 1
                assert operation["result"]["results"][0]["placements"][0]["language"] == language
                assert operation["result"]["results"][0]["placements"][0]["cue_count"] == 25
                if provider.name == "assrt":
                    assert credit in operation["status_text"] and source_page in operation["status_text"]
                assert provider.queries[-1].video_path == ""
                assert storage.added == submitted_before
                assert not any(path.startswith('/字幕/') and path.endswith('.mkv') for path in storage.nodes)
                assert len(metadata_calls) >= 3
                assert frames and max(frames) <= 1_048_576
        finally:
            for feature in features.values():
                for handle in getattr(feature, "session_expiry_handles", {}).values():
                    handle.cancel()
            await harness.asyncTearDown()

    asyncio.run(exercise())
