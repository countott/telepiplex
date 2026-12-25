import asyncio
from pathlib import PurePosixPath

import pytest

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id
from telepiplex_rename.jobs import RenameJobStore
from telepiplex_rename.service import RenameFeature
from tests.test_feature_processor import FakeHost, FakeRuntime, movie_contract_v2
from tests.test_file_executor import _FreshGateStorage
from tests.test_media_metadata_v2 import contract


TITLE = "City Stories"
PREVIOUS = f"/Series/城中往事 (2004) ⋯ {TITLE}"
CANONICAL = f"/Series/城市故事 (2004) ⋯ {TITLE}"


def _episodes(roots):
    for season, count in ((2, 24), (3, 23), (4, 17)):
        for number in range(1, count + 1):
            if season == 4 and number == 14:
                continue
            stem = f"{roots[season]}/{TITLE} Season {season:02}/{TITLE} S{season:02}E{number:02}"
            yield stem + ".mkv"
            if season == 2:
                yield stem + ".chi.ass"


class Library(_FreshGateStorage):
    def __init__(self, paths):
        files = [(path, str(i)) for i, path in enumerate(paths, 1)]
        super().__init__(files=files, directories={
            str(parent) for path, _ in files for parent in PurePosixPath(path).parents
        })
        for item in self.files.values():
            item.update(sha1=item["file_id"].zfill(40), size=1000)
        self.created = []

    def get_file_info_batch(self, paths):
        return {key: self.get_file_info(key) for key in paths}

    def get_file_list(self, params):
        rows = super().get_file_list({"cid": params["cid"]})
        start = params["offset"]
        return {"data": rows[start:start + params["limit"]], "offset": start, "count": len(rows)}

    def create_dir_recursive(self, path):
        self.created.append(path)
        self.directories.add(path)
        self.directories.update(str(parent) for parent in PurePosixPath(path).parents)
        return self.get_file_info(path)


class LibraryHost(FakeHost):
    def __init__(self, storage, title_zh="城市故事"):
        super().__init__(storage)
        self.title_zh = title_zh
        self.queries = []
        self.calls = []

    async def call_capability(self, capability, method, payload, **kwargs):
        self.calls.append(method)
        if capability == "media.search":
            self.queries.append(payload["query"])
            if payload["query"].startswith(TITLE):
                media = contract()
                media["identity"].update(
                    title_zh=self.title_zh, title_en=TITLE, title_original=TITLE,
                    naming_title=TITLE, naming_title_kind="english", year=2004,
                )
                media["metadata_id"] = build_media_metadata_v2_id(media)
                return {"status": "resolved", "media_metadata": media}
            media = movie_contract_v2()
            if payload["query"].startswith("Other Movie"):
                media["identity"].update(title_zh="另一部", title_en="Other Movie",
                                         title_original="Other Movie")
                media["metadata_id"] = build_media_metadata_v2_id(media)
            return {"status": "resolved", "media_metadata": media}
        return await super().call_capability(capability, method, payload, **kwargs)


def _run_inventory(tmp_path, host, *, args=(), preview=False, unorganized=False):
    async def run():
        jobs = RenameJobStore(tmp_path / "jobs.db")
        config = {"category_folder": [{"name": "剧集", "kind": "live_action_series", "path": "/Series"}]}
        feature = RenameFeature(
            config={"unorganized_path": "/Series"} if unorganized else config,
            host=host, jobs=jobs,
        )
        runtime = FakeRuntime()
        feature.bind_runtime(runtime)
        owner = {"chat_id": 10, "user_id": 20}
        await feature.command({**owner, "command": "rename", "args": list(args)})
        await feature.callback({**owner, "payload": "inventory:root:0"})
        await runtime.wait()
        if host.reports[-1]["state"] == "completed":
            assert not feature.inventory_sessions
            return []
        pending = feature.inventory_sessions[(10, 20)]["pending"]
        if preview:
            return pending
        await feature.callback({**owner, "payload": "inventory:confirm"})
        await runtime.wait()
        return [jobs.get(item["job_id"]) for item in pending]

    return asyncio.run(run())


def test_rescan_skips_moved_work_across_restart_and_can_refresh_the_title(tmp_path):
    storage = Library(_episodes(dict.fromkeys((2, 3, 4), "/Series/Raw")))
    first, = _run_inventory(tmp_path, LibraryHost(storage))
    assert first["state"] == "completed"
    assert set(storage.files) == set(_episodes(dict.fromkeys((2, 3, 4), CANONICAL)))
    storage.files = dict(reversed(storage.files.items()))
    repeat = LibraryHost(storage)
    assert _run_inventory(tmp_path, repeat) == []
    assert repeat.calls == ["get_file_info"] + ["get_file_list"] * 5
    assert repeat.reports[-1]["details"]["counts"]["skipped_files"] == 87
    assert "无需更改" in repeat.reports[-1]["status_text"]
    assert RenameJobStore(tmp_path / "jobs.db").get(first["job_id"]) == first

    refresh = LibraryHost(storage, "新剧名")
    updated, = _run_inventory(tmp_path, refresh, args=("all",))
    assert refresh.queries == [f"{TITLE} 2004"]
    assert updated["result"]["final_path"] == f"/Series/新剧名 (2004) ⋯ {TITLE}"
    assert _run_inventory(tmp_path, LibraryHost(storage)) == []


def test_failed_recheck_invalidates_the_original_receipt_when_a_move_added_a_year(tmp_path):
    class BlockableLibrary(Library):
        blocked = False

        def get_file_info_batch(self, paths):
            if self.blocked:
                raise FeatureError("770004", "blocked")
            return super().get_file_info_batch(paths)

    storage = BlockableLibrary([f"/Series/Raw/{TITLE} S01E01.mkv"])
    first, = _run_inventory(tmp_path, LibraryHost(storage))
    storage.blocked = True
    failed, = _run_inventory(tmp_path, LibraryHost(storage), args=("all",))
    assert failed["state"] == "failed" and failed["job_id"] == first["job_id"]
    storage.blocked = False
    retry, = _run_inventory(tmp_path, LibraryHost(storage))
    assert retry["state"] == "completed"
    assert _run_inventory(tmp_path, LibraryHost(storage)) == []


def test_mixed_scan_only_processes_changed_work_and_counts_every_file(tmp_path):
    movie = "/Series/中文电影 (2024) ⋯ English Movie/English Movie.mkv"
    paths = list(_episodes(dict.fromkeys((2, 3, 4), CANONICAL)))
    storage = Library([movie, *paths])
    assert len(_run_inventory(tmp_path, LibraryHost(storage))) == 2
    new_episode = f"{CANONICAL}/{TITLE} Season 04/{TITLE} S04E14.mkv"
    storage.files[new_episode] = {**storage.files[paths[-1]], "file_id": "new", "sha1": "a" * 40}
    repeat = LibraryHost(storage)
    job, = _run_inventory(tmp_path, repeat)
    assert repeat.queries == [f"{TITLE} 2004"]
    assert job["result"]["file_results"]["canonical_no_ops"] == 88
    preview = next(r for r in repeat.reports if r["stage"] == "inventory_confirmation")
    assert "已跳过 1 部" in preview["status_text"]
    assert "开始整理（1 部）" == preview["details"]["keyboard"][0][0]["text"]
    final = repeat.reports[-1]["details"]
    assert final["total"] == final["success"] == final["skipped"] == 1
    assert final["file_results"]["media_files_total"] == final["file_results"]["canonical_no_ops"] == 89


@pytest.mark.parametrize("change", [
    "file_id", "size", "sha1", "missing_sha1", "renamed", "removed", "new_subtitle", "unorganized",
])
def test_only_unchanged_complete_groups_in_a_category_can_skip(tmp_path, change):
    stem = "/Series/中文电影 (2024) ⋯ English Movie/English Movie"
    video, subtitle = stem + ".mkv", stem + ".chi.srt"
    storage = Library([video, subtitle])
    first, = _run_inventory(tmp_path, LibraryHost(storage))
    assert first["state"] == "completed"
    if change == "renamed":
        storage.files[stem + ".mp4"] = storage.files.pop(video)
    elif change == "removed":
        del storage.files[subtitle]
    elif change == "new_subtitle":
        storage.files[stem + ".cht.ass"] = {**storage.files[subtitle], "file_id": "extra"}
    elif change == "missing_sha1":
        del storage.files[video]["sha1"]
    elif change != "unorganized":
        storage.files[video][change] = {"file_id": "new", "size": 1234, "sha1": "a" * 40}[change]
    pending, = _run_inventory(tmp_path, LibraryHost(storage), preview=True, unorganized=change == "unorganized")
    assert set(pending["source_ids"]) == {row["file_id"] for row in storage.files.values()}


@pytest.mark.parametrize("missing", ["sha1", "size"])
def test_incomplete_listing_fingerprint_requires_normal_verification(tmp_path, missing):
    video = "/Series/中文电影 (2024) ⋯ English Movie/English Movie.mkv"
    storage = Library([video])
    del storage.files[video][missing]
    first, = _run_inventory(tmp_path, LibraryHost(storage))
    assert first["state"] == "completed"
    assert not first["result"].get("inventory_signature")
    assert len(_run_inventory(tmp_path, LibraryHost(storage), preview=True)) == 1


@pytest.mark.parametrize("state", ["failed", "cancelled", "partial_completed", "awaiting_metadata"])
def test_a_noncompleted_receipt_never_suppresses_another_scan(tmp_path, state):
    storage = Library(["/Series/中文电影 (2024) ⋯ English Movie/English Movie.mkv"])
    job, = _run_inventory(tmp_path, LibraryHost(storage))
    assert job["result"]["inventory_signature"]
    RenameJobStore(tmp_path / "jobs.db").update(job["job_id"], state, job["result"])
    assert len(_run_inventory(tmp_path, LibraryHost(storage), preview=True)) == 1


@pytest.mark.parametrize(("old_title", "confirmed_title"), [
    ("城市故事", "城市的故事"),
    ("城市的故事", "城市故事"),
    ("城中往事", "城市故事"),
])
def test_inventory_uses_confirmed_title_regardless_of_existing_spelling(tmp_path, old_title, confirmed_title):
    source = f"/Series/{old_title} (2004) ⋯ {TITLE}"
    target = f"/Series/{confirmed_title} (2004) ⋯ {TITLE}"
    storage = Library(_episodes({2: source, 3: source, 4: source}))
    host = LibraryHost(storage, confirmed_title)
    job, = _run_inventory(tmp_path, host)
    assert host.queries == [f"{TITLE} 2004"]
    assert job["state"] == host.reports[-1]["state"] == "completed"
    result = job["result"]
    assert result["event_payload"]["media_metadata"]["identity"]["title_zh"] == confirmed_title
    assert result["final_path"] == target
    assert result["file_results"]["organized_files"] == 87
    assert set(storage.files) == set(_episodes({2: target, 3: target, 4: target}))
    assert target not in storage.deleted
    assert storage.renames == []


def test_inventory_finishes_partial_move_into_confirmed_directory(tmp_path):
    storage = Library(_episodes({2: CANONICAL, 3: CANONICAL, 4: PREVIOUS}))
    storage.directories.update({
        f"{PREVIOUS}/{TITLE} Season 02", f"{PREVIOUS}/{TITLE} Season 03",
        f"{CANONICAL}/{TITLE} Season 04", f"/Series/Other/{TITLE} Season 02",
    })
    job, = _run_inventory(tmp_path, LibraryHost(storage))
    assert job["state"] == "completed"
    result = job["result"]
    assert result["final_path"] == CANONICAL
    assert result["file_results"]["canonical_no_ops"] == 71
    assert result["file_results"]["organized_files"] == 16
    assert set(storage.files) == set(_episodes({2: CANONICAL, 3: CANONICAL, 4: CANONICAL}))
    assert PREVIOUS not in storage.directories
    assert f"/Series/Other/{TITLE} Season 02" in storage.directories
    assert CANONICAL not in storage.deleted


@pytest.mark.parametrize("change", ["replaced", "nonempty", "unrelated"])
def test_split_series_preserves_changed_or_unrelated_directories(tmp_path, change):
    peer = f"{PREVIOUS}/{TITLE} Season " + ("01" if change == "unrelated" else "02")

    class ChangedLibrary(Library):
        def get_file_info(self, path):
            if path == peer and change == "replaced":
                return {"file_id": "dir:replacement", "file_category": "0"}
            return super().get_file_info(path)

        def move_files_by_id(self, file_ids, target_dir_id):
            if change == "nonempty":
                self.files[peer + "/keep.txt"] = {"file_id": "new", "file_category": "1"}
            return super().move_files_by_id(file_ids, target_dir_id)

    storage = ChangedLibrary(_episodes({2: CANONICAL, 3: CANONICAL, 4: PREVIOUS}))
    storage.directories.add(peer)
    job, = _run_inventory(tmp_path, LibraryHost(storage))
    assert job["state"] == "failed"
    assert job["result"]["cleanup_complete"] is False
    assert {peer, PREVIOUS} <= storage.directories
    assert peer not in storage.deleted


def test_inventory_retains_verified_directories_without_mutation(tmp_path):
    storage = Library(_episodes({2: CANONICAL, 3: CANONICAL, 4: CANONICAL}))
    job, = _run_inventory(tmp_path, LibraryHost(storage))
    assert job["state"] == "completed"
    assert job["result"]["final_path"] == CANONICAL
    assert job["result"]["file_results"]["canonical_no_ops"] == 87
    assert storage.created == storage.deleted == storage.native_calls == storage.renames == []


def test_inventory_does_not_treat_subtitle_markers_as_a_different_movie(tmp_path):
    movie = "/Series/中文电影 (2024) ⋯ English Movie/English Movie"
    storage = Library(movie + suffix for suffix in (".mp4", ".chi.ass", ".variant-02.chi.ass", ".cht.srt"))
    host = LibraryHost(storage)
    job, = _run_inventory(tmp_path, host)
    assert host.queries == ["English Movie 2024"]
    assert job["state"] == "completed"
    assert host.reports[-1]["status_text"] == "4 个文件无需更改。"
    assert storage.renames == storage.deleted == storage.native_calls == []


def test_moving_another_movies_subtitle_out_of_a_shared_folder_is_complete(tmp_path):
    shared = "/Series/另一部 (2024) ⋯ Other Movie"
    video = shared + "/Other Movie.mkv"
    storage = Library([video, shared + "/English Movie.chi.srt"])
    host = LibraryHost(storage)
    jobs = _run_inventory(tmp_path, host)
    assert [job["state"] for job in jobs] == ["completed", "completed"]
    assert set(storage.files) == {video, "/Series/中文电影 (2024) ⋯ English Movie/English Movie.chi.srt"}
    assert storage.deleted == []


@pytest.mark.parametrize("listing_blocked", [True, False])
def test_provider_rejection_preserves_verified_files_and_stops_the_batch(tmp_path, listing_blocked):
    class BlockedLibrary(Library):
        rejected = False

        def move_files_by_id(self, file_ids, target_dir_id):
            if target_dir_id.endswith("Season 04"):
                self.rejected = True
                return {"state": "provider_rejected", "submitted": False, "provider_code": "770004"}
            return super().move_files_by_id(file_ids, target_dir_id)

        def get_file_list(self, params):
            if listing_blocked and self.rejected:
                raise FeatureError("770004", "115 rejected directory listing")
            return super().get_file_list(params)

    paths = list(_episodes({2: "/Series/Raw", 3: "/Series/Raw", 4: "/Series/Raw"}))
    paths.extend(f"/Series/Other/Other S01E{i:02}.mkv" for i in range(1, 38))
    storage = BlockedLibrary(paths)
    host = LibraryHost(storage)
    job, untouched = _run_inventory(tmp_path, host)
    assert job["state"] == "failed" and untouched is None
    assert host.queries == [TITLE]
    last_move = max(i for i, name in enumerate(host.calls) if name == "move_files_by_id")
    assert host.calls[last_move + 1:] == (
        ["get_file_list"] if listing_blocked else ["get_file_list"] * 2
    )
    assert storage.deleted == []
    final = host.reports[-1]
    assert final["state"] == "failed"
    assert "770004" in final["status_text"]
    assert "Season 04" in final["status_text"]
    assert "无法识别" not in final["status_text"]
    assert final["details"]["completed"] == 1
    assert final["details"]["unprocessed"] == 1
    counts = final["details"]["file_results"]
    assert counts["media_files_total"] == 124
    assert counts["organized_files"] == 71
    assert counts["failed_files"] == 16
    assert counts["unprocessed_files"] == 37
    assert counts["kept_unresolved"] == 0


def test_blocked_preflight_does_not_expand_to_exact_file_reads(tmp_path):
    class BlockedLibrary(Library):
        def get_file_info_batch(self, paths):
            raise FeatureError("770004", "115 rejected file lookups")

    storage = BlockedLibrary(_episodes({2: PREVIOUS, 3: PREVIOUS, 4: PREVIOUS}))
    host = LibraryHost(storage)
    job, = _run_inventory(tmp_path, host)
    assert job["state"] == "failed"
    assert host.calls.count("get_file_info_batch") == 1
    assert storage.created == storage.deleted == storage.native_calls == []
    final = host.reports[-1]
    assert "770004" in final["status_text"]
    assert final["details"]["file_results"]["failed_files"] == 87
    assert final["details"]["file_results"]["kept_unresolved"] == 0


def test_other_storage_errors_are_file_failures_and_do_not_block_another_group(tmp_path):
    class LocalFailure(Library):
        def get_file_info_batch(self, paths):
            if any(TITLE in path for path in paths):
                raise FeatureError("storage_unavailable", "file lookup failed")
            return super().get_file_info_batch(paths)

    episode = next(_episodes({2: PREVIOUS}))
    movie = "/Series/中文电影 (2024) ⋯ English Movie/English Movie.mp4"
    host = LibraryHost(LocalFailure([episode, movie]))
    jobs = _run_inventory(tmp_path, host)
    assert [job["state"] for job in jobs] == ["failed", "completed"]
    counts = host.reports[-1]["details"]["file_results"]
    assert counts["failed_files"] == counts["canonical_no_ops"] == 1
    assert counts["kept_unresolved"] == 0


def test_provider_denial_during_scan_is_visible_before_confirmation(tmp_path):
    class BlockedLibrary(Library):
        def get_file_list(self, params):
            raise FeatureError("770004", "115 rejected directory listing")

    async def scan():
        host = LibraryHost(BlockedLibrary(["/Series/Episode.mkv"]))
        feature = RenameFeature(
            config={"unorganized_path": "/Series"}, host=host,
            jobs=RenameJobStore(tmp_path / "jobs.db"),
        )
        runtime = FakeRuntime()
        feature.bind_runtime(runtime)
        owner = {"chat_id": 10, "user_id": 20}
        await feature.command({**owner, "command": "rename", "args": []})
        await feature.callback({**owner, "payload": "inventory:root:0"})
        await runtime.wait()
        assert host.reports[-1]["state"] == "failed"
        assert "770004" in host.reports[-1]["status_text"]
        assert host.calls == ["get_file_info", "get_file_list"]
        assert not feature.inventory_sessions

    asyncio.run(scan())


def test_negative_move_receipt_cannot_override_verified_move(tmp_path):
    class LateResponseLibrary(Library):
        def move_files_by_id(self, file_ids, target_dir_id):
            super().move_files_by_id(file_ids, target_dir_id)
            return {"state": "provider_rejected", "submitted": False, "provider_code": "770004"}

    storage = LateResponseLibrary(_episodes({2: "/Series/Raw", 3: "/Series/Raw", 4: "/Series/Raw"}))
    job, = _run_inventory(tmp_path, LibraryHost(storage))
    assert job["state"] == "completed"
    assert job["result"]["file_results"]["organized_files"] == 87
