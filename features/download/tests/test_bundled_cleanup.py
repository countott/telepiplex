"""Download's destructive boundary, including re-scan and snapshot contracts."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import pytest

from telepiplex_plugin_sdk import FeatureError
from telepiplex_download.bundled import inspect_for_cleanup, SubtitleInspectionError
from telepiplex_download.cleanup import plan_download_cleanup
from tests import test_feature_runtime as fixtures
from tests import test_completion_integrity


def node(name, identity, size=2048):
    return dict(name=name, relative_path=name, path="/Downloads/Release/" + name,
                file_id=identity, size=size, sha1="a" * 40, is_dir=False)


def eligible(subtitle_id="sub", video_id="video"):
    return dict(subtitle_id=subtitle_id, video_id=video_id, sha1="a" * 40,
                format="ass", size=2048, language="chi", bilingual=True, reasons=[], status="eligible")


def inspected(*rows):
    return {"status": "inspected", "policy_version": 2, "results": list(rows)}


def release():
    return [node("Example.mkv", "video", 200 * 1024**2),
            node("Example.cht.ass", "sub"), node("ad.txt", "other")]


class BundledCleanupTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.DownloadFeatureTest.asyncSetUp
    asyncTearDown = fixtures.DownloadFeatureTest.asyncTearDown
    run_download = test_completion_integrity.CompletionIntegrityTest.run_download

    def prepare(self, **mock):
        tree = release()
        self.client.wait_for_download = lambda *a, **k: {"resource_name": "Release", "info_hash": "hash"}
        self.client.get_file_tree = lambda path: [dict(item) for item in tree if item["path"] not in self.client.deleted_files]
        self.host.call_capability = AsyncMock(**mock)
        return tree

    async def test_keeps_only_verified_matching_subtitle_through_second_scan(self):
        tree = self.prepare(return_value=inspected({**eligible(), "bilingual": False}))
        tree.extend([node("Sample.mkv", "small"), node("Example.sup", "sup")])
        await self.run_download(subtitle_context={"original_language": "ja"})
        self.host.call_capability.assert_awaited_once()
        capability, method, request = self.host.call_capability.await_args.args
        assert (capability, method) == ("subtitle.caption", "inspect_bundled")
        assert [item["file_id"] for item in request["file_tree"]] == ["video", "sub"]
        assert request["subtitle_context"] == {"original_language": "ja"}
        event, result, _ = self.host.events[0]
        assert event == "download.completed"
        assert result["file_tree"][1] == {**tree[1], "bundled_video_id": "video", "language_code": "chi"}
        assert result["cleanup_deleted_paths"] == [item["path"] for item in tree[2:]]
        assert self.client.deleted_files == result["cleanup_deleted_paths"]

    async def test_read_failure_aborts_before_first_delete(self):
        self.prepare(return_value=inspected(dict(subtitle_id="sub", status="unresolved",
                                                reasons=["subtitle_read_failed"])))
        await self.run_download()
        assert self.host.events[0][0] == "download.failed"
        assert self.host.events[0][1]["error_code"] == "subtitle_inspection_failed"
        assert not self.client.deleted_files

    async def test_timeout_aborts_before_first_delete(self):
        self.prepare(side_effect=TimeoutError)
        await self.run_download()
        assert self.host.events[0][1]["error_code"] == "subtitle_inspection_failed"
        assert not self.client.deleted_files

    async def test_disabled_provider_uses_existing_cleanup(self):
        tree = self.prepare(return_value={"status": "disabled", "results": []})
        await self.run_download()
        assert self.host.events[0][1]["file_tree"] == tree[:1]
        assert self.client.deleted_files == [item["path"] for item in tree[1:]]

    async def test_replaced_subtitle_cannot_inherit_retention_evidence(self):
        tree = self.prepare(return_value=inspected(eligible()))
        self.client.get_file_tree = lambda path: (deepcopy(tree) if not self.client.deleted_files else
                                                  [tree[0], {**tree[1], "sha1": "f" * 40}])
        await self.run_download(subtitle_context={"original_language":"en"})
        assert self.host.events[0][0] == "download.failed"
        assert self.host.events[0][1]["error_code"] == "download_tree_incomplete"
        assert self.client.deleted_files == [tree[2]["path"]]


@pytest.mark.parametrize("response", [
    inspected(), inspected(eligible(), eligible()), inspected(eligible("unknown")),
    inspected(eligible(video_id="other")), inspected({**eligible(), "language": "unknown"}),
    inspected({**eligible(), "bilingual": False}), inspected({**eligible(), "sha1": "f" * 40}),
    inspected({**eligible(), "format": "srt"}), inspected({**eligible(), "size": 1}),
    inspected({**eligible(), "status": "not_eligible"}), inspected({**eligible(), "reasons": ["mixed"]}),
    inspected({**eligible(), "status": "unresolved", "reasons": ["unverified_subtitle_snapshot"]}),
])
def test_inconsistent_decisions_cannot_authorize_cleanup(response):
    host = SimpleNamespace(call_capability=AsyncMock(return_value=response))
    plan = plan_download_cleanup(release(), minimum_video_size_bytes=1)
    with pytest.raises(SubtitleInspectionError):
        asyncio.run(inspect_for_cleanup(host, release(), plan, {"subtitle_context":{"original_language":"en"}}, lambda: None))


def test_multiple_batches_include_every_competing_video_and_never_call_for_unrelated_files():
    tree = [node(f"Film.S01E{i:04}.mkv", f"v{i}") for i in range(1, 1201)]
    tree += [node("Film.S01E0001.Alt.mp4", "competitor")]
    tree += [node(f"Film.S01E{i:04}.ass", f"s{i}") for i in range(1, 35)]
    tree += [node("Film.S02E01.ass", "outside")]
    plan = plan_download_cleanup(tree, minimum_video_size_bytes=1)
    batches = []

    async def check(capability, method, payload, **kwargs):
        nodes = payload["file_tree"]
        ids = [item["file_id"] for item in nodes]
        batch = [key for key in ids if key.startswith("s")]
        batches.append(batch)
        assert all("v" + key[1:] in ids for key in batch)
        if "s1" in ids:
            assert "competitor" in ids
        assert len(nodes) <= 65
        return inspected(*(eligible(key, "v" + key[1:]) for key in batch))

    host = SimpleNamespace(call_capability=check)
    links = asyncio.run(inspect_for_cleanup(host, tree, plan, {"subtitle_context":{"original_language":"en"}}, lambda: None))
    assert [len(batch) for batch in batches] == [32, 2] and len(links) == 34
    host.call_capability = AsyncMock(side_effect=[FeatureError("capability_unavailable", "not installed")])
    assert asyncio.run(inspect_for_cleanup(host, tree, plan, {"subtitle_context":{"original_language":"en"}}, lambda: None)) == {}
    host.call_capability = AsyncMock(side_effect=[inspected(*(eligible(f"s{i}", f"v{i}") for i in range(1, 33))),
                                               FeatureError("capability_unavailable", "unloaded")])
    with pytest.raises(SubtitleInspectionError):
        asyncio.run(inspect_for_cleanup(host, tree, plan, {"subtitle_context":{"original_language":"en"}}, lambda: None))

@pytest.mark.parametrize("original,language,bi,keep", [
    ("zh", "chi", True, False), ("ja", "cht", False, True), ("en", "chi", True, True),
])
def test_policy_verified_before_cleanup(original, language, bi, keep):
    decision = dict(eligible(), language=language, bilingual=bi,
                    status="eligible" if keep else "not_eligible")
    host = SimpleNamespace(call_capability=AsyncMock(return_value=inspected(decision)))
    plan = plan_download_cleanup(release(), minimum_video_size_bytes=1)
    links = asyncio.run(inspect_for_cleanup(host, release(), plan, {"subtitle_context":{"original_language":original}}, lambda: None))
    assert bool(links) == keep
    if keep:
        assert list(links.values()) == [("video", language)]
    with pytest.raises(SubtitleInspectionError):
        asyncio.run(inspect_for_cleanup(host, release(), plan, {}, lambda: None))

def test_inline_tree_written_once_and_reloaded_across_delivery_checkpoints(tmp_path):
    from telepiplex_download.jobs import DownloadJobStore
    import sqlite3
    jobs = DownloadJobStore(tmp_path / "jobs.db")
    jobs.create_or_get("release", {})
    payload = {"file_tree":release()}
    jobs.update("release", "downloaded", result=payload)
    for n in range(3):
        jobs.checkpoint("release", "downloaded", result=dict(payload, revision=n))
    with sqlite3.connect(jobs.path) as db:
        assert db.execute("SELECT COUNT(*) FROM download_trees").fetchone()[0] == 1
        assert "Example.mkv" not in db.execute("SELECT result_json FROM download_jobs").fetchone()[0]
    assert DownloadJobStore(jobs.path).resumable()[0]["result"] == dict(payload, revision=2)

def test_old_inspection_protocol_protects_files_until_upgraded():
    plan = plan_download_cleanup(release(), minimum_video_size_bytes=1)
    for call in (AsyncMock(side_effect=FeatureError("method_not_allowed", "outdated")),
                 AsyncMock(return_value={"status":"inspected", "results":[eligible()]})):
        with pytest.raises(SubtitleInspectionError, match="升级 Caption"):
            asyncio.run(inspect_for_cleanup(SimpleNamespace(call_capability=call),
                release(), plan, {"subtitle_context":{"original_language":"en"}}, lambda: None))


@pytest.mark.parametrize("reason",["episode_mapping_unresolved","original_language_unknown","metadata_mismatch","no_matching_video"])
def test_uncertain_association_is_not_a_cleanup_decision(reason):
    host = SimpleNamespace(call_capability=AsyncMock(return_value=inspected(
        dict(subtitle_id="sub", status="unresolved", reasons=[reason]))))
    pending = set()
    plan = plan_download_cleanup(release(), minimum_video_size_bytes=1)
    bindings = asyncio.run(inspect_for_cleanup(host, release(), plan, {}, lambda: None, deferred=pending))
    assert not bindings and pending == {release()[1]["path"]}
    assert plan.retain_subtitles(pending).rejected_paths == (release()[2]["path"],)
