"""Local Host RPC for Search, Download, Caption and Rename, plus Sync job creation."""
import asyncio
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from tests import test_operation_pipeline_e2e as host_fixture
from tests.business_flow_storage import Memory115

ROOT = Path(__file__).resolve().parents[1]


class EpisodePack115(Memory115):
    def add_offline_task(self, link, selected_path):
        super().add_offline_task(link, selected_path)
        for episode in range(2, 9):
            self._put(f"{selected_path}/Release/Tantara.S01E{episode:02d}.mkv", directory=False)
        return True


@pytest.mark.parametrize("lose_submission_response,large_tree,ongoing,library", [
    (False, False, False, ""), (True, False, False, ""), (False, True, False, ""),
    pytest.param(False, False, True, "", id="ongoing-8-of-22"),
    pytest.param(False, False, False, "existing", id="replace-reviewed-movie"),
    pytest.param(False, False, True, "existing", id="replace-only-covered-episodes"),
    pytest.param(False, False, False, "late", id="confirm-new-conflict"),
    pytest.param(False, False, False, "changed", id="stop-changed-conflict"),
])
def test_real_features_confirm_v2_download_and_rename_once(tmp_path, monkeypatch, lose_submission_response, large_tree, ongoing, library):
    runtimes = ("download", "search", "rename") + (("caption",) if ongoing else ())
    for name in (*runtimes, "sync"):
        monkeypatch.syspath_prepend(str(ROOT / "features" / name / "src"))

    async def exercise():
        from app.handlers import interaction_handler
        from app.runtime.plugin_manifest import PluginManifest
        from telepiplex_plugin_sdk.host_client import HostClient
        from telepiplex_search.audit_transport import FixtureProviders, audit_config
        from telepiplex_search.context import runtime_context as search_context
        from telepiplex_search.service import SearchFeature
        from telepiplex_download.service import DownloadFeature
        from telepiplex_download.jobs import DownloadJobStore
        from telepiplex_rename.service import RenameFeature
        from telepiplex_rename.jobs import RenameJobStore
        from telepiplex_rename.context import runtime_context as rename_context

        harness = host_fixture.OperationPipelineEndToEndTest()
        await harness.asyncSetUp()
        case = {"case_id": "rpc-fargo-movie", "query": "Fargo 1996", "expected_titles": ["Fargo", "冰血暴"],
                "year": "1996", "media_type": "movie", "scope": "work"}
        providers = FixtureProviders(case)
        storage = Memory115(directories=1000 if large_tree else 0)
        if ongoing:
            case.update(query="梦响年代", year="2026", media_type="series", expected_titles=["Tantara", "梦响年代"])
            providers.works = [("Q91000009", "Tantara", "梦响年代", "2026", "series", 1)]
            storage = EpisodePack115("Tantara.S01E01.mkv")
            inventory = providers.episodes

            def fact(row):
                return FixtureProviders.fact(row) | {"episode_count": 22, "original_language": "ko"}

            def episodes(language, title):
                return inventory(language, title) | {
                    "items": [{"season_number": 1, "episode_number": n,
                               "air_date": "2026-01-01" if n <= 8 else "2999-01-01"}
                              for n in range(1, 23)],
                    "season_totals": {1: 22},
                }

            def releases(query, media_type):
                providers.query_calls.append(query)
                return [{"title": "【www.5BT0.com】梦响年代[第01-08集][简繁英字幕].Tantara.S01.2160p.NF.WEB-DL",
                         "magnet_url": "magnet:?xt=urn:btih:" + "b" * 40, "seeders": 10,
                         "size": 1024**3, "indexer": "fixture"}]

            providers.fact = fact
            providers.episodes = episodes
            providers.releases = releases
        features = {}
        manifests = {name: PluginManifest.from_mapping(yaml.safe_load(
            (ROOT / "features" / name / "manifest.yaml").read_text()
        )) for name in runtimes}
        hosts = {name: HostClient(harness.broker.socket_path, name + "-token") for name in manifests}
        if lose_submission_response:
            from telepiplex_plugin_sdk import FeatureError
            original_call = hosts["search"].call_capability

            async def lost_response(capability, method, payload, **kwargs):
                result = await original_call(capability, method, payload, **kwargs)
                if (capability, method) == ("download.provider", "submit"):
                    raise FeatureError("deadline_exceeded", "simulated response lost after acceptance")
                return result

            hosts["search"].call_capability = lost_response
        next_message = iter(range(300, 1000))

        async def send(**kwargs):
            return SimpleNamespace(message_id=next(next_message))

        bot = SimpleNamespace(send_message=AsyncMock(side_effect=send), send_photo=AsyncMock(side_effect=send),
            edit_message_text=AsyncMock(), edit_message_caption=AsyncMock(), edit_message_media=AsyncMock(),
            edit_message_reply_markup=AsyncMock(), delete_message=AsyncMock())
        app = SimpleNamespace(bot=bot, bot_data={interaction_handler.COORDINATOR_KEY: harness.coordinator,
                                               interaction_handler.ROUTER_KEY: harness.router})
        harness.operation_sink.attach(lambda record: interaction_handler.render_operation(app, harness.router, record))
        download_jobs = DownloadJobStore(tmp_path / "downloads.db")
        rename_jobs = RenameJobStore(tmp_path / "rename.db")
        rename_config = yaml.safe_load((ROOT / "features/rename/config.default.yaml").read_text())
        rename_config.update({"category_folder": audit_config()["category_folder"], "ai": {"enable": False}})
        rename_context.configure({**rename_config, "media": {"unorganized_path": "/unorganized"}})
        clients = {}

        async def drain(name):
            runtime = features[name].runtime
            async with asyncio.timeout(60):
                while runtime._background_tasks:
                    await asyncio.gather(*tuple(runtime._background_tasks.values()))
                    await asyncio.sleep(0)  # gather() on a completed task can finish synchronously.
            await harness.operation_sink.drain()

        async def click(payload):
            result = await clients["search"].request("callback.dispatch", {
                "namespace": "search", "payload": payload, "chat_id": 10, "user_id": 1,
            }, deadline=20)
            await drain("search")
            return result

        frame_sizes = []
        original_write = asyncio.StreamWriter.write

        def measured_write(writer, data):
            frame_sizes.append(len(data))
            return original_write(writer, data)

        try:
            with providers.active(), patch.object(interaction_handler, "_segment_photo_media", AsyncMock(return_value=BytesIO(b"fixture"))), patch.object(asyncio.StreamWriter, "write", measured_write):
                search_context.configure(audit_config())
                features["search"] = SearchFeature(config=audit_config(), host=hosts["search"])
                features["download"] = DownloadFeature(config={"poll_interval": 0.01, "enable_tree_snapshot_references": large_tree}, host=hosts["download"],
                    client=storage, jobs=download_jobs)
                features["rename"] = RenameFeature(config=rename_config, host=hosts["rename"], jobs=rename_jobs)
                handlers = {
                    "search": {"commands": {"search": features["search"].command, "s": features["search"].command},
                               "callbacks": {"search": features["search"].callback},
                               "capabilities": {"media.search": features["search"].metadata_capability}},
                    "download": {"capabilities": {"download.provider": features["download"].download_capability,
                                                  "storage.provider": features["download"].storage_capability}},
                    "rename": {"events": {"download.completed": features["rename"].download_completed},
                               "callbacks": {"rename": features["rename"].callback},
                               "capabilities": {"media.rename": features["rename"].rename_capability}},
                }
                if ongoing:
                    from telepiplex_caption.service import CaptionFeature

                    retrieve = AsyncMock(return_value=([], {"status": "no_match"}))
                    features["caption"] = CaptionFeature(
                        config={}, host=hosts["caption"], state_path=tmp_path,
                        engine=SimpleNamespace(retrieve=retrieve),
                    )
                    handlers["caption"] = {"capabilities": {"subtitle.caption": features["caption"].capability}}
                for name in runtimes:
                    clients[name] = await harness._start_runtime(manifests[name], name + "-token", **handlers[name])
                    features[name].bind_runtime(harness.runtimes[-1])
                result = await clients["search"].request("command.dispatch", {
                    "command": "s", "args": [case["query"]], "chat_id": 10, "user_id": 1,
                }, deadline=20)
                operation_id = result["operation"]["operation_id"]
                await harness.operation_sink("search", result["operation"])
                await drain("search")
                plan_id, stored = next(iter(features["search"].plans.items()))
                candidates = stored["candidates"]
                matching = [i for i, item in enumerate(candidates) if str((item.get("media_metadata") or {}).get("identity", {}).get("year") or item.get("year")) == case["year"]]
                assert matching, candidates
                index = matching[0]
                await click(f"select:{plan_id}:{index}")
                if ongoing:
                    menu = await click(f"scope:{plan_id}:season:1")
                    buttons = [b for row in menu["operation"]["details"]["keyboard"] for b in row]
                    assert "8/22" in menu["operation"]["status_text"]
                    packs = [b for b in buttons if "已播" in b["text"]]
                    assert len(packs) == 1, buttons
                    await click(packs[0]["callback_data"].removeprefix("search:"))
                    assert "Tantara S01" in providers.query_calls
                    assert "S01E01-E08" in harness.coordinator.get(operation_id).status_text
                contract = deepcopy(stored["confirmed_contract"])
                assert contract["schema_version"] == 2
                if ongoing:
                    assert contract["scope"] == {"kind": "episode_range", "season_number": 1,
                                                 "episode_start": 1, "episode_end": 8}
                else:
                    assert contract["identity"]["primary_ref"] == {"provider": "wikidata", "id": "Q91000001"}
                    assert contract["scope"] == {"kind": "movie", "season_number": None, "episode_number": None}
                release_id = next(iter(stored["release_by_id"]))
                selected_release = deepcopy(stored["release_by_id"][release_id])
                selected_link = selected_release["magnet_url"]
                selected_path = stored["selected_path"]
                release_receipt = {key: selected_release[key] for key in ("title", "indexer", "size")}
                old = (f"{selected_path}/梦响年代 (2026) ⋯ Tantara/Tantara Season 01/Tantara S01E01.mp4"
                       if ongoing else f"{selected_path}/冰血暴 (1996) ⋯ Fargo/Fargo.mkv")

                def seed_old(path):
                    storage.create_dir_recursive(str(Path(path).parent))
                    storage._put(path, directory=False)
                    storage.nodes[path]["sha1"] = "c" * 40

                if library in {"existing", "changed"}:
                    seed_old(old)
                    if ongoing:
                        seed_old(old.replace("E01", "E09"))
                preview = await click(f"release:{plan_id}:{release_id}")
                notice = preview["operation"]["status_text"]
                if library in {"existing", "changed"}:
                    assert Path(old).name in notice and "覆盖" in notice, notice
                    assert "E09" not in notice
                else:
                    assert "覆盖" not in notice, notice
                assert preview["operation"]["details"]["keyboard"][0][0]["text"] == "确认下载"
                assert not storage.added
                assert not storage.writes
                if library == "late":
                    seed_old(old)
                if library == "changed":
                    storage.nodes[old]["sha1"] = "d" * 40
                await click(f"release_confirm:{plan_id}:{release_id}")
                await drain("download")
                if library in {"late", "changed"}:
                    async with asyncio.timeout(8):
                        while harness.coordinator.get(operation_id).stage != "replacement_confirmation":
                            await asyncio.sleep(0.01)
                    prompt = harness.coordinator.get(operation_id)
                    assert Path(old).name in prompt.status_text
                    buttons = prompt.details["keyboard"][0]
                    action = buttons[int(library == "changed")]["callback_data"].removeprefix("rename:")
                    assert not any(write[0] in {"rename", "move", "delete"} for write in storage.writes)
                    for user in (2, 1):
                        result = await clients["rename"].request("callback.dispatch", {
                            "namespace": "rename", "payload": action, "chat_id": 10, "user_id": user,
                        }, deadline=10)
                        assert bool(result["actions"]) == (user == 2)
                    if library == "changed":
                        await drain("rename")
                        assert harness.coordinator.get(operation_id).state == "cancelled"
                        assert storage.nodes[old]["sha1"] == "d" * 40
                        assert sum(not node["is_dir"] for node in storage.nodes.values()) == 2
                        return
                # The large snapshot now verifies and cleans 1000 formerly
                # retained empty branches through the real RPC boundary.
                async with asyncio.timeout(180 if large_tree else 60):
                    while not rename_jobs.get(f"{plan_id}:release:{release_id}") or harness.coordinator.get(operation_id).state not in {"completed", "failed", "cancelled"}:
                        await asyncio.sleep(0.01)
                await drain("rename")
                job_id = f"{plan_id}:release:{release_id}"
                downloaded = download_jobs.get(job_id)
                renamed = rename_jobs.get(job_id)
                assert downloaded["payload"]["media_metadata"] == contract
                assert downloaded["payload"]["release"] == release_receipt
                assert downloaded["payload"]["link"] == selected_link
                assert downloaded["payload"]["selected_path"] == selected_path
                assert downloaded["result"]["release"] == release_receipt
                assert downloaded["result"]["media_metadata"] == contract
                expected_state = "completed"
                assert renamed["state"] == expected_state, renamed["result"].get("message")
                assert harness.coordinator.get(operation_id).state == expected_state
                assert harness.coordinator.get(operation_id).plugin_id == "rename"
                assert storage.added == [(selected_link, selected_path)]
                assert len([write for write in storage.writes if write[0] == "move"]) == (8 if ongoing else 1)
                if large_tree:
                    assert downloaded["result"]["file_tree_transport"] == "snapshot_ref_v1"
                    assert downloaded["result"]["file_tree_snapshot"]["node_count"] == 1001
                    assert renamed["result"]["file_results"]["organized_files"] == 1
                    assert renamed["result"]["file_results"]["failed_files"] == 0
                    # Verified empty branches inside this resource are cleaned,
                    # so they no longer keep its source root alive.
                else:
                    assert storage.tree_reads == 2  # Retain independent post-cleanup verification.
                assert frame_sizes and max(frame_sizes) <= 1_048_576
                videos = [(path, node) for path, node in storage.nodes.items() if not node["is_dir"]]
                if library:
                    assert renamed["result"]["file_results"]["replaced_videos"] == 1
                    assert "已覆盖 1 个旧视频" in harness.coordinator.get(operation_id).status_text
                    assert all("telepiplex-" not in path for path, _ in videos)
                if ongoing:
                    if library:
                        assert old not in storage.nodes
                        assert storage.nodes[old.replace("E01", "E09")]["sha1"] == "c" * 40
                        videos = [(p, n) for p, n in videos if "E09" not in p]
                    assert {Path(path).name for path, _ in videos} == {
                        f"Tantara S01E{n:02d}.mkv" for n in range(1, 9)}
                    queries = [call.args[0] for call in retrieve.await_args_list]
                    assert sorted((q.season, q.episode) for q in queries) == [(1, n) for n in range(1, 9)]
                    assert {q.original_language for q in queries} == {"ko"}
                    assert downloaded["result"]["subtitle_context"]["original_language"] == "ko"

                    from telepiplex_sync.jobs import PlexJobRepository
                    from telepiplex_sync.sync_service import LibrarySyncService

                    sync = LibrarySyncService(PlexJobRepository(tmp_path / "sync.db"), plex=None)
                    job = sync.enqueue_organized_event(renamed["result"]["event_payload"])
                    assert sorted((t["season_number"], t["episode_number"]) for t in job["payload"]["targets"]) == [
                        (1, n) for n in range(1, 9)]
                else:
                    assert len(videos) == 1 and videos[0][1]["file_id"] == "downloaded-video"
                    assert "Fargo" in videos[0][0] and "/Release/" not in videos[0][0]
                writes_before_duplicate = list(storage.writes)
                await click(f"release:{plan_id}:{release_id}")
                await drain("download")
                await drain("rename")
                assert storage.added == [(selected_link, selected_path)]
                assert storage.writes == writes_before_duplicate
                # Recreate the consumer from its durable store before replay.
                restarted = RenameFeature(config=rename_config, host=hosts["rename"],
                    jobs=RenameJobStore(tmp_path / "rename.db"))
                restarted.bind_runtime(features["rename"].runtime)
                features["rename"].runtime.events["download.completed"] = restarted.download_completed
                features["rename"] = restarted
                writes = list(storage.writes)
                replay = await clients["rename"].request("event.deliver", {
                    "event_type": "download.completed", "event_id": "repeat", "payload": downloaded["result"],
                }, deadline=20)
                assert replay["duplicate"] is True
                await drain("rename")
                await drain("download")
                assert storage.writes == writes
                assert harness.coordinator.get_active_segment(operation_id) is None
        finally:
            for feature in features.values():
                for handle in getattr(feature, "session_expiry_handles", {}).values():
                    handle.cancel()
            await harness.asyncTearDown()

    asyncio.run(exercise())
