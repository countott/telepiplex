import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


@dataclass
class DownloadCompletedEvent:
    link: str
    selected_path: str
    user_id: int
    final_path: str
    resource_name: str
    naming_metadata: dict | None = None
    metadata: dict | None = None
    provider: str = "115"
    storage: Any = None


@dataclass
class PostDownloadResult:
    handled: bool
    final_path: str | None = None
    message: str | None = None
    should_stop: bool = False
    metadata: dict | None = None


@dataclass(frozen=True)
class DownloadPipelineCompletion:
    event: DownloadCompletedEvent
    result: PostDownloadResult
    terminal_processor: str | None = None


def make_completion():
    event = DownloadCompletedEvent(
        link="magnet:?xt=urn:btih:" + "a" * 40,
        selected_path="/电影",
        user_id=7,
        final_path="/电影/电影 (Movie)",
        resource_name="Movie.2024.2160p",
        naming_metadata={
            "media_type": "movie",
            "title": "电影",
            "original_title": "Movie",
            "year": 2024,
            "external_ids": {"tmdb": "20"},
        },
        provider="115",
    )
    return DownloadPipelineCompletion(
        event=event,
        result=PostDownloadResult(True, final_path=event.final_path, should_stop=True),
        terminal_processor="rename.generic_media",
    )


def make_media_metadata_v2(
    *,
    media_type="movie",
    season=None,
    episode=None,
    category_kind=None,
):
    from telepiplex_plugin_sdk.media_metadata_v2 import (
        build_media_metadata_v2_id,
    )

    is_series = media_type == "series"
    value = {
        "schema_version": 2,
        "confirmed": True,
        "identity": {
            "primary_ref": {
                "provider": "tmdb_tv" if is_series else "tmdb_movie",
                "id": "20",
            },
            "provider_refs": {
                "tmdb_tv" if is_series else "tmdb_movie": "20",
            },
            "media_type": media_type,
            "title_zh": "游戏人生" if is_series else "中文电影",
            "title_en": "No Game, No Life" if is_series else "English Movie",
            "title_original": "ノーゲーム・ノーライフ" if is_series else "English Movie",
            "year": 2014 if is_series else 2024,
        },
        "scope": {
            "kind": (
                "episode" if is_series and season is not None else
                "whole_series" if is_series else
                "movie"
            ),
            "season_number": season if is_series else None,
            "episode_number": episode if is_series else None,
        },
        "placement": {
            "category_kind": (
                category_kind
                or ("live_action_series" if is_series else "live_action_movie")
            ),
        },
    }
    value["metadata_id"] = build_media_metadata_v2_id(value)
    return value


def make_organized_series_payload(paths, **overrides):
    event = {
        "resource_name": "Show",
        "final_path": "/Series/Show",
        "selected_path": "/Series",
        "media_metadata": make_media_metadata_v2(media_type="series"),
        "organization_result": {
            "status": "completed",
            "files": [{
                "source_id": f"episode-{index}",
                "state": "organized",
                "target_path": path,
            } for index, path in enumerate(paths, start=1)],
            "final_path": "/Series/Show",
            "target_relative_dir": "",
        },
    }
    event.update(overrides)
    return event


def make_media_metadata_completion(mapping_kind):
    from telepiplex_plugin_sdk.media_metadata import attach_media_metadata

    episode = 100 if mapping_kind == "temporary_related_special" else 5
    episode_marker = f"E{episode:03d}" if episode >= 100 else f"E{episode:02d}"
    final_file = (
        "/真人剧集/想见你 (Someday or One Day)/"
        "Someday or One Day Season 00/"
        f"Someday or One Day S00{episode_marker}.mkv"
    )
    contract = {
        "schema_version": 1,
        "metadata_id": "metadata-a",
        "confirmed": True,
        "identity": {
            "chinese_title": "想见你",
            "english_title": "Someday or One Day The Movie",
            "year": "2022",
            "content_kind": "extension_movie",
            "summary": "电影版延续电视剧故事。",
            "original_release_date": "2022-12-24",
            "poster_url": "https://image.example/poster.jpg",
            "poster_source": "douban",
            "external_ids": {},
        },
        "relation": {
            "type": "sequel",
            "target_series": {
                "chinese_title": "想见你",
                "english_title": "Someday or One Day",
                "year": "2019",
                "external_ids": {"tvdb": "series-1"},
            },
            "source": "wikipedia",
        },
        "placement": {
            "library_type": "series",
            "category_kind": "live_action_series",
            "season_number": 0,
            "episode_number": episode,
            "mapping_kind": mapping_kind,
            "mapping_source": "tvdb" if mapping_kind == "tvdb_official" else "ai",
            "tvdb_episode_id": "episode-5" if mapping_kind == "tvdb_official" else "",
        },
        "source_entry": {
            "title": "想见你 (电影)",
            "url": "https://zh.wikipedia.org/wiki/想見你_(電影)",
            "provider": "wikipedia",
            "availability": "ok",
            "verification": "verified",
        },
        "items": [{
            "content_role": "extension_movie",
            "season_number": 0,
            "episode_number": episode,
            "final_path": final_file,
        }],
        "evidence": {},
        "warnings": ["TVDB编号尚未实时验证"] if mapping_kind == "ai_inferred_tvdb" else [],
    }
    if mapping_kind == "standalone":
        contract["identity"]["content_kind"] = "movie"
        contract["relation"]["target_series"] = {}
        contract["placement"].update({
            "library_type": "movie",
            "category_kind": "live_action_movie",
            "season_number": None,
            "episode_number": None,
        })
        contract["items"] = []
    metadata = attach_media_metadata({}, contract)
    selected_path = (
        "/真人剧集"
        if contract["placement"]["library_type"] == "series"
        else "/真人电影"
    )
    event = DownloadCompletedEvent(
        link="magnet:?xt=urn:btih:" + "a" * 40,
        selected_path=selected_path,
        user_id=7,
        final_path="/download/raw",
        resource_name="Media.Release",
        provider="115",
        metadata=metadata,
    )
    result = PostDownloadResult(
        True,
        final_path=(
            final_file.rsplit("/", 1)[0]
            if contract["items"]
            else "/真人电影/想见你"
        ),
        should_stop=True,
        metadata=metadata,
    )
    return DownloadPipelineCompletion(
        event=event,
        result=result,
        terminal_processor="rename.media_metadata",
    )


def make_unresolved_standalone_series_completion():
    completion = make_media_metadata_completion("standalone")
    contract = completion.event.metadata["media_metadata"]
    contract["identity"]["content_kind"] = "series"
    contract["placement"].update({
        "library_type": "series",
        "category_kind": "live_action_series",
    })
    contract["items"] = [{
        "item_id": "episode-1",
        "content_role": "main_episode",
        "season_number": 1,
        "episode_number": 1,
    }]
    completion.event.selected_path = "/真人剧集"
    completion.result.final_path = "/未整理/Test.Show.S01E01"
    completion.result.metadata = completion.event.metadata
    return completion


def make_four_category_routes():
    return [
        {"kind": "live_action_series", "path": "/真人剧集", "plex_library_id": "11"},
        {"kind": "live_action_movie", "path": "/真人电影", "plex_library_id": "12"},
        {"kind": "animated_movie", "path": "/动画电影", "plex_library_id": "13"},
        {"kind": "animated_series", "path": "/动画剧集", "plex_library_id": "14"},
    ]


class FakePlex:
    def __init__(
        self,
        *,
        wrong_match=False,
        poster_error=None,
        match_candidates=None,
        missing_paths=None,
    ):
        self.calls = []
        self.wrong_match = wrong_match
        self.poster_error = poster_error
        self.match_candidates = match_candidates
        self.missing_paths = set(missing_paths or [])
        self.find_paths = []
        self.index_path_batches = []
        self.get_item_keys = []
        self.stream_rating_keys = []
        self.poster_updates = []
        self.audio_selections = []
        self.subtitle_selections = []

    def snapshot_recent(self, library_id):
        self.calls.append("snapshot_recent")
        return {"41"}

    def scan_library(self, library_id):
        self.calls.append("scan_library")

    def find_item_by_path(self, library_id, final_path):
        self.calls.append("find_item_by_path")
        self.find_paths.append(str(final_path))
        if str(final_path) in self.missing_paths:
            return None
        rating_key = "43" if "E02" in str(final_path) else "42"
        return {
            "rating_key": rating_key,
            "title": "电影",
            "year": 2024,
            "media_type": "episode" if "Season" in str(final_path) else "movie",
            "summary": "中文简介",
            "guids": ["tmdb://20"],
        }

    def index_items_by_paths(self, library_id, final_paths):
        paths = [str(path) for path in final_paths]
        self.calls.append("index_items_by_paths")
        self.index_path_batches.append(paths)
        return {
            path: self.find_item_by_path(library_id, path)
            for path in paths
        }

    def locate_candidates(self, library_id, before_rating_keys):
        self.calls.append("locate_candidates")
        return [{"rating_key": "42", "title": "电影", "year": 2024, "media_type": "movie"}]

    def find_movie(self, library_id, **_kwargs):
        self.calls.append("find_movie")
        return {"rating_key": "42", "title": "电影", "year": 2024, "media_type": "movie"}

    def find_series_episode(
        self,
        library_id,
        *,
        tvdb_series_id="",
        title="",
        year="",
        season_number=0,
        episode_number=0,
        expected_final_paths=(),
    ):
        self.calls.append("find_series_episode")
        return {
            "rating_key": "42",
            "title": f"Episode {episode_number}",
            "year": 2022,
            "media_type": "episode",
            "summary": "",
            "guids": [],
        }

    def get_item(self, rating_key):
        self.calls.append("get_item")
        self.get_item_keys.append(str(rating_key))
        return {
            "rating_key": str(rating_key),
            "title": "电影",
            "year": 2024,
            "media_type": "movie",
            "summary": "中文简介",
            "guids": ["tmdb://999" if self.wrong_match else "tmdb://20"],
        }

    def list_match_candidates(self, rating_key, title=None, year=None):
        self.calls.append("list_match_candidates")
        return self.match_candidates or [
            {"guid": "tmdb://20", "guids": ["tmdb://20"], "title": "电影", "year": 2024},
            {"guid": "tmdb://21", "guids": ["tmdb://21"], "title": "电影", "year": 2024},
        ]

    def fix_match(self, rating_key, candidate_guid):
        self.calls.append("fix_match")
        self.wrong_match = False
        return self.get_item(rating_key)

    def refresh_zh_cn(self, rating_key):
        self.calls.append("refresh_zh_cn")
        return {"rating_key": rating_key, "title": "电影", "summary": "中文简介"}

    def edit_custom_episode_metadata(
        self,
        rating_key,
        *,
        title="",
        summary="",
        original_release_date="",
        year="",
    ):
        self.calls.append("edit_custom_episode_metadata")
        return {
            "rating_key": str(rating_key),
            "title": title,
            "summary": summary,
            "year": int(year or 0),
            "guids": [],
        }

    def list_posters(self, rating_key):
        return []

    def set_poster_url(self, rating_key, url):
        self.calls.append("set_poster_url")
        self.poster_updates.append((str(rating_key), str(url)))
        if self.poster_error:
            raise self.poster_error
        return {"rating_key": rating_key}

    def list_streams(self, rating_key):
        self.calls.append("list_streams")
        self.stream_rating_keys.append(str(rating_key))
        return [{
            "id": 11,
            "audio_streams": [{
                "id": 21, "language_code": "jpn", "codec": "truehd",
                "channels": 8, "bitrate": 4000, "selected": False,
            }],
            "subtitle_streams": [{
                "id": 31, "language_code": "chi", "external": True,
                "transient": False, "selected": False,
            }],
        }]

    def select_audio(self, rating_key, part_id, stream_id):
        self.calls.append("select_audio")
        self.audio_selections.append((
            str(rating_key),
            int(part_id),
            int(stream_id),
        ))

    def select_subtitle(self, rating_key, part_id, stream_id):
        self.calls.append("select_subtitle")
        self.subtitle_selections.append((
            str(rating_key),
            int(part_id),
            int(stream_id),
        ))

    def server_status(self):
        return {"online": True}

    def list_libraries(self):
        return [{"id": "12", "title": "电影"}]


class FakeTmdb:
    def __init__(self, error=None):
        self.error = error

    def details(self, media_type, tmdb_id):
        if self.error:
            raise self.error
        return {"id": 20, "original_language": "ja"}

    def textless_posters(self, media_type, tmdb_id):
        if self.error:
            raise self.error
        return [{
            "file_path": "/poster.jpg", "url": "https://tmdb/poster.jpg",
            "iso_639_1": None, "vote_count": 2, "vote_average": 8,
            "width": 1000, "height": 1500,
        }]


class LibrarySyncServiceTest(unittest.TestCase):
    def test_safe_error_redacts_tokens_from_upstream_urls(self):
        from telepiplex_sync.sync_service import LibrarySyncService

        message = LibrarySyncService._safe_error(RuntimeError(
            "GET /library?X-Plex-Token=plex-secret&api_key=fanart-secret Authorization: Bearer ai-secret"
        ))

        self.assertNotIn("plex-secret", message)
        self.assertNotIn("fanart-secret", message)
        self.assertNotIn("ai-secret", message)
        self.assertIn("X-Plex-Token=***", message)

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        from telepiplex_sync.jobs import PlexJobRepository

        self.jobs = PlexJobRepository(Path(self.tempdir.name) / "plex.db")

    def tearDown(self):
        self.tempdir.cleanup()

    def make_service(
        self,
        *,
        plex=None,
        tmdb=None,
        notifier=None,
        category_folders=None,
        scan_poll_interval=0,
        scan_timeout=0,
        clock=None,
        sleeper=None,
    ):
        from telepiplex_sync.sync_service import LibrarySyncService

        return LibrarySyncService(
            self.jobs,
            plex or FakePlex(),
            tmdb=tmdb or FakeTmdb(),
            category_folders=category_folders or (
                [{"path": "/电影", "plex_library_id": "12"}]
                + make_four_category_routes()
            ),
            scan_poll_interval=scan_poll_interval,
            scan_timeout=scan_timeout,
            clock=clock or __import__("time").time,
            sleeper=sleeper or (lambda _: None),
            notifier=notifier,
        )

    def test_cancel_during_first_enhancement_write_stops_next_target_and_persists(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        for kind, method, recorded in (
            ("artwork", "set_poster_url", "poster_updates"),
            ("audio", "select_audio", "audio_selections"),
            ("subtitle", "select_subtitle", "subtitle_selections"),
        ):
            with self.subTest(kind=kind):
                plex = FakePlex()
                service = self.make_service(plex=plex)
                job = service.enqueue_completion(make_completion())
                steps = {name: {"status": "success"} for name in ("artwork", "audio", "subtitle") if name != kind}
                steps["scanning"] = {"status": "success", "targets": {
                    "first": {"status": "success", "rating_key": "42"},
                    "second": {"status": "success", "rating_key": "43"},
                }}
                self.jobs.update(job["id"], state=kind, step_results=steps)
                cancelled = False
                original = getattr(plex, method)
                def write(*args):
                    nonlocal cancelled
                    original(*args)
                    cancelled = True
                setattr(plex, method, write)
                with self.assertRaises(PlexOperationCancelled):
                    service.run_job(job["id"], should_cancel=lambda: cancelled)
                self.assertEqual(len(getattr(plex, recorded)), 1)
                persisted = self.jobs.get(job["id"])["step_results"][kind]["targets"]["first"]
                if kind == "artwork":
                    self.assertEqual(persisted["selected"]["url"], "https://tmdb/poster.jpg")
                else:
                    self.assertTrue((persisted.get("parts") or [persisted])[0]["changed"])
                self.assertNotEqual(self.jobs.get(job["id"])["state"], "completed")

    def test_cancel_during_first_part_write_stops_next_part(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        for kind, method, recorded in (
            ("audio", "select_audio", "audio_selections"),
            ("subtitle", "select_subtitle", "subtitle_selections"),
        ):
            with self.subTest(kind=kind):
                plex = FakePlex()
                parts = plex.list_streams("42")
                plex.list_streams = lambda _: [parts[0], {**parts[0], "id": 12}]
                service = self.make_service(plex=plex)
                job = service.enqueue_completion(make_completion())
                steps = {name: {"status": "success"} for name in ("artwork", "audio", "subtitle") if name != kind}
                steps["scanning"] = {"status": "success", "targets": {"legacy": {"status": "success", "rating_key": "42"}}}
                self.jobs.update(job["id"], state=kind, step_results=steps)
                cancelled = False
                original = getattr(plex, method)
                def write(*args):
                    nonlocal cancelled
                    original(*args)
                    cancelled = True
                setattr(plex, method, write)
                with self.assertRaises(PlexOperationCancelled):
                    service.run_job(job["id"], should_cancel=lambda: cancelled)
                self.assertEqual(len(getattr(plex, recorded)), 1)
                persisted = self.jobs.get(job["id"])["step_results"][kind]["targets"]["legacy"]["parts"]
                self.assertEqual([part["part_id"] for part in persisted], [11])
                self.assertTrue(persisted[0]["changed"])

    def test_cancellation_during_candidate_read_prevents_waiting_state(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())
        cancelled = False
        def candidates(*args):
            nonlocal cancelled
            cancelled = True
            return [{"id": 11, "audio_streams": [], "subtitle_streams": [
                {"id": 31, "language_code": "chi", "external": True},
                {"id": 32, "language_code": "chi", "external": True},
            ]}]
        plex.list_streams = candidates
        self.jobs.update(job["id"], step_results={
            "scanning": {"status": "success", "targets": {"legacy": {"status": "success", "rating_key": "42"}}},
            "artwork": {"status": "success"}, "audio": {"status": "success"},
        })
        with self.assertRaises(PlexOperationCancelled):
            service.run_job(job["id"], should_cancel=lambda: cancelled)
        self.assertNotEqual(self.jobs.get(job["id"])["state"], "awaiting_selection")
        self.assertEqual(plex.subtitle_selections, [])

    def test_selection_cancellation_persists_confirmed_write_before_stopping(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        for kind, method, recorded in (
            ("artwork", "set_poster_url", "poster_updates"),
            ("audio", "select_audio", "audio_selections"),
            ("subtitle", "select_subtitle", "subtitle_selections"),
        ):
            with self.subTest(kind=kind):
                plex = FakePlex()
                service = self.make_service(plex=plex)
                job = service.enqueue_completion(make_completion())
                candidate = {"id": 31, "url": "https://example.com/poster.jpg"}
                waiting = {"kind": kind, "target_id": "legacy", "rating_key": "42", "part_id": 11,
                           "candidates": [candidate], "candidate_index": 0, "selection_nonce": "nonce"}
                self.jobs.update(job["id"], state="awaiting_selection", step_results={kind: {
                    "status": "awaiting_selection", "waiting": waiting,
                }})
                cancelled = False
                original = getattr(plex, method)
                def write(*args):
                    nonlocal cancelled
                    original(*args)
                    cancelled = True
                setattr(plex, method, write)
                with self.assertRaises(PlexOperationCancelled):
                    service.confirm_selection(job["id"], 0, selection_nonce="nonce", should_cancel=lambda: cancelled)
                self.assertEqual(len(getattr(plex, recorded)), 1)
                step = self.jobs.get(job["id"])["step_results"][kind]
                self.assertEqual(step["confirmed_selections"][0]["candidate"], candidate)
                self.assertNotIn("waiting", step)
                self.assertNotIn("scan_library", plex.calls)

    def test_cancel_during_batch_snapshot_prevents_scan_write(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())
        cancelled = False
        def snapshot(library_id):
            nonlocal cancelled
            cancelled = True
            return set()
        plex.snapshot_recent = snapshot
        with self.assertRaises(PlexOperationCancelled):
            service.run_batch([job["id"]], should_cancel=lambda: cancelled)
        self.assertNotIn("scan_library", plex.calls)

    def test_cancel_checkpoint_preserves_other_targets_completed_before_resume(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())
        previous = {"status": "success", "selected": {"url": "https://example.com/kept.jpg"}, "rating_key": "43"}
        self.jobs.update(job["id"], step_results={
            "scanning": {"status": "success", "targets": {
                "first": {"status": "success", "rating_key": "42"},
                "second": {"status": "success", "rating_key": "43"},
            }}, "artwork": {"status": "started", "targets": {"second": previous}},
        })
        cancelled = False
        original = plex.set_poster_url
        def write(*args):
            nonlocal cancelled
            original(*args)
            cancelled = True
        plex.set_poster_url = write
        with self.assertRaises(PlexOperationCancelled):
            service.run_job(job["id"], should_cancel=lambda: cancelled)
        targets = self.jobs.get(job["id"])["step_results"]["artwork"]["targets"]
        self.assertEqual(targets.get("second"), previous)
        self.assertEqual(len(plex.poster_updates), 1)

    def test_organized_movie_consumes_v2_identity_and_final_path(self):
        contract = make_media_metadata_v2()
        service = self.make_service()

        job = service.enqueue_organized_event({
            "resource_name": "English Movie",
            "final_path": "/真人电影/中文电影 (English Movie)",
            "selected_path": "/真人电影",
            "media_metadata": contract,
            "organization_result": {
                "status": "completed",
                "files": [],
                "final_path": "/真人电影/中文电影 (English Movie)",
                "target_relative_dir": "",
            },
        })

        self.assertIsNotNone(job)
        self.assertEqual(job["payload"]["targets"], [{
            "target_id": "movie",
            "media_type": "movie",
            "final_path": "/真人电影/中文电影 (English Movie)",
            "season_number": None,
            "episode_number": None,
            "category_kind": "live_action_movie",
        }])
        self.assertEqual(
            service._effective_metadata(job)["external_ids"],
            {"tmdb": "20"},
        )

    def test_organized_episode_consumes_v2_and_organization_result_target(self):
        contract = make_media_metadata_v2(
            media_type="series",
            season=1,
            episode=1,
            category_kind="animated_series",
        )
        target = (
            "/动画剧集/游戏人生 (No Game, No Life)/"
            "No Game, No Life Season 01/No Game, No Life S01E01.mkv"
        )
        service = self.make_service()

        job = service.enqueue_organized_event({
            "resource_name": "No Game, No Life S01E01",
            "final_path": "/动画剧集/游戏人生 (No Game, No Life)",
            "selected_path": "/动画剧集",
            "media_metadata": contract,
            "organization_result": {
                "status": "completed",
                "files": [{
                    "source_id": "episode-1",
                    "state": "organized",
                    "target_path": target,
                }],
                "final_path": "/动画剧集/游戏人生 (No Game, No Life)",
                "target_relative_dir": "",
            },
        })

        self.assertIsNotNone(job)
        self.assertEqual(job["payload"]["targets"], [{
            "target_id": "episode-1",
            "media_type": "episode",
            "final_path": target,
            "season_number": 1,
            "episode_number": 1,
            "category_kind": "animated_series",
        }])

    def test_episode_range_filters_organized_files_before_sync(self):
        from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id

        contract = make_media_metadata_v2(media_type="series", category_kind="animated_series")
        contract["scope"] = {"kind": "episode_range", "season_number": 1,
                             "episode_start": 1, "episode_end": 8}
        contract["metadata_id"] = build_media_metadata_v2_id(contract)
        job = self.make_service().enqueue_organized_event({
            "resource_name": "No Game, No Life", "selected_path": "/动画剧集",
            "final_path": "/动画剧集/游戏人生", "media_metadata": contract,
            "organization_result": {"status": "completed", "files": [
                {"source_id": marker, "state": "organized",
                 "target_path": f"/动画剧集/游戏人生/No Game, No Life {marker}.mkv"}
                for marker in ("S01E01", "S01E08", "S01E09", "S02E01", "S01E02-E09", "S01E03-S02E01")
            ]},
        })
        self.assertEqual([target["target_id"] for target in job["payload"]["targets"]],
                         ["S01E01", "S01E08"])

    def test_organized_event_rejects_v1_metadata(self):
        service = self.make_service()

        job = service.enqueue_organized_event({
            "final_path": "/真人电影/旧数据",
            "media_metadata": {"schema_version": 1},
        })

        self.assertIsNone(job)

    def test_temporary_special_routes_by_kind_and_runs_only_enhancements(self):
        plex = FakePlex()
        plex.edit_custom_episode_metadata = Mock()
        plex.refresh_zh_cn = Mock()
        plex.fix_match = Mock()
        service = self.make_service(plex=plex)

        job = service.enqueue_completion(
            make_media_metadata_completion("temporary_related_special")
        )
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        target = result["step_results"]["scanning"]["targets"]["S00E100"]
        self.assertEqual(target["library_id"], "11")
        self.assertEqual(target["rating_key"], "42")
        self.assertIn("set_poster_url", plex.calls)
        plex.edit_custom_episode_metadata.assert_not_called()
        plex.refresh_zh_cn.assert_not_called()
        plex.fix_match.assert_not_called()

    def test_lists_audio_and_subtitle_candidates_grouped_by_part(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)

        audio = service.list_audio_candidates("42")
        subtitle = service.list_subtitle_candidates("42")

        self.assertEqual(audio, [{
            "part_id": 11,
            "file": "",
            "candidates": [{
                "id": 21,
                "language_code": "jpn",
                "codec": "truehd",
                "channels": 8,
                "bitrate": 4000,
                "selected": False,
            }],
        }])
        self.assertEqual(subtitle, [{
            "part_id": 11,
            "file": "",
            "candidates": [{
                "id": 31,
                "language_code": "chi",
                "external": True,
                "transient": False,
                "selected": False,
            }],
        }])
        self.assertEqual(plex.stream_rating_keys, ["42", "42"])

    def test_temporary_special_wrong_final_path_fails_before_enhancements(self):
        completion = make_media_metadata_completion("temporary_related_special")
        final_path = completion.event.metadata["media_metadata"]["items"][0]["final_path"]
        plex = FakePlex(missing_paths={final_path})
        service = self.make_service(plex=plex, scan_timeout=0)

        job = service.enqueue_completion(completion)
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "failed")
        self.assertNotIn("artwork", result["step_results"])
        self.assertNotIn("list_streams", plex.calls)

    def test_official_special_runs_show_artwork_and_stream_enhancements(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)

        job = service.enqueue_completion(
            make_media_metadata_completion("tvdb_official")
        )
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        artwork = result["step_results"]["artwork"]["targets"]["S00E005"]
        self.assertTrue(artwork["attempted"])
        self.assertIn("set_poster_url", plex.calls)
        self.assertEqual(plex.stream_rating_keys, ["42", "42"])

    def test_ai_inferred_special_no_longer_requires_match_verification(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)

        job = service.enqueue_completion(
            make_media_metadata_completion("ai_inferred_tvdb")
        )
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(
            job["payload"]["metadata"]["media_metadata"]["placement"]["episode_number"],
            5,
        )
        artwork = result["step_results"]["artwork"]["targets"]["S00E005"]
        self.assertTrue(artwork["attempted"])
        self.assertIn("set_poster_url", plex.calls)
        self.assertNotIn("matching", result["step_results"])
        self.assertNotIn("localizing", result["step_results"])

    def test_failed_scan_retry_preserves_path_and_locked_number(self):
        completion = make_media_metadata_completion("ai_inferred_tvdb")
        final_path = completion.event.metadata["media_metadata"]["items"][0]["final_path"]
        plex = FakePlex(missing_paths={final_path})
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(completion)
        original_path = job["payload"]["final_path"]
        self.assertEqual(service.run_job(job["id"])["state"], "failed")
        plex.missing_paths.clear()

        retried = service.retry_job(job["id"])

        self.assertEqual(retried["state"], "completed")
        self.assertEqual(retried["payload"]["final_path"], original_path)
        self.assertEqual(
            retried["payload"]["metadata"]["media_metadata"]["placement"]["episode_number"],
            5,
        )

    def test_all_four_contract_categories_route_without_reclassification(self):
        routes = {
            "live_action_series": ("series", "11"),
            "live_action_movie": ("movie", "12"),
            "animated_movie": ("movie", "13"),
            "animated_series": ("series", "14"),
        }
        service = self.make_service(category_folders=make_four_category_routes())
        for category_kind, (library_type, library_id) in routes.items():
            with self.subTest(category_kind=category_kind):
                completion = make_media_metadata_completion("standalone")
                contract = completion.event.metadata["media_metadata"]
                contract["placement"].update({
                    "category_kind": category_kind,
                    "library_type": library_type,
                })
                if library_type == "series":
                    contract["identity"]["content_kind"] = "series"
                    contract["items"] = [{
                        "content_role": "main_episode",
                        "season_number": 1,
                        "episode_number": 1,
                        "final_path": "/Series/Series S01E01.mkv",
                    }]
                else:
                    contract["identity"]["content_kind"] = "movie"
                    contract["items"] = []
                target = {"category_kind": category_kind}
                job = {
                    "payload": {
                        "selected_path": "/故意错误的旧路径",
                        "metadata": completion.event.metadata,
                    }
                }
                self.assertEqual(service._route_library(job, target), library_id)

    def test_special_location_polls_until_scan_exposes_final_path(self):
        plex = FakePlex()
        plex.find_item_by_path = Mock(side_effect=[None, {
            "rating_key": "42",
            "title": "Episode 100",
            "guids": [],
            "media_type": "episode",
        }])
        service = self.make_service(
            plex=plex,
            scan_poll_interval=0,
            scan_timeout=1,
        )

        job = service.enqueue_completion(
            make_media_metadata_completion("temporary_related_special")
        )
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(plex.find_item_by_path.call_count, 2)

    def test_standalone_ignores_non_plex_ids_without_matching_or_localizing(self):
        completion = make_media_metadata_completion("standalone")
        identity = completion.event.metadata["media_metadata"]["identity"]
        identity.update({
            "chinese_title": "电影",
            "english_title": "Movie",
            "year": "2024",
            "external_ids": {"douban_subject": "123"},
        })
        service = self.make_service()

        job = service.enqueue_completion(completion)
        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertNotIn("matching", result["step_results"])
        self.assertNotIn("localizing", result["step_results"])

    def test_organized_series_creates_one_job_with_all_resolved_targets(self):
        paths = [
            "/Series/Show/Season 01/Show S01E01.mkv",
            "/Series/Show/Season 01/Show S01E02.mkv",
        ]
        event = make_organized_series_payload(
            paths,
            final_path="/Series/Test",
            chat_id=10,
            user_id=123,
            operation_id="op-series",
            operation_revision=7,
        )
        contract = event["media_metadata"]

        service = self.make_service()
        job = service.enqueue_organized_event(event)

        self.assertEqual(len(self.jobs.list()), 1)
        self.assertEqual(
            [target["episode_number"] for target in job["payload"]["targets"]],
            [1, 2],
        )
        self.assertEqual(job["payload"]["operation_id"], "op-series")
        self.assertEqual(job["payload"]["operation_revision"], 7)
        self.assertEqual(
            job["payload"]["metadata"]["media_metadata"]["metadata_id"],
            contract["metadata_id"],
        )

    def test_one_organized_job_scans_once_then_locates_each_final_path(self):
        paths = [
            "/Series/Show/Season 01/Show S01E01.mkv",
            "/Series/Show/Season 01/Show S01E02.mkv",
        ]
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_organized_event(
            make_organized_series_payload(paths)
        )

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(plex.calls.count("scan_library"), 1)
        self.assertEqual(plex.find_paths, [
            "/Series/Show/Season 01/Show S01E01.mkv",
            "/Series/Show/Season 01/Show S01E02.mkv",
        ])
        scanning = result["step_results"]["scanning"]
        self.assertEqual(scanning["status"], "success")
        self.assertEqual(list(scanning["libraries"]), ["11"])
        self.assertEqual(list(scanning["targets"]), ["episode-1", "episode-2"])

    def test_partial_location_warns_and_enhances_only_located_targets(self):
        first_path = "/Series/Show/Season 01/Show S01E01.mkv"
        second_path = "/Series/Show/Season 01/Show S01E02.mkv"
        plex = FakePlex(missing_paths={second_path})
        service = self.make_service(plex=plex)
        job = service.enqueue_organized_event(
            make_organized_series_payload([first_path, second_path])
        )

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        scanning = result["step_results"]["scanning"]
        self.assertEqual(scanning["status"], "warning")
        self.assertEqual(scanning["targets"]["episode-1"]["status"], "success")
        self.assertEqual(scanning["targets"]["episode-2"]["status"], "warning")
        for stage in ("artwork", "audio", "subtitle"):
            self.assertEqual(
                list(result["step_results"][stage]["targets"]),
                ["episode-1"],
            )
        self.assertEqual(plex.get_item_keys, ["42"])
        self.assertEqual(plex.stream_rating_keys, ["42", "42"])

    def test_retry_reuses_successful_library_and_located_target_progress(self):
        first_path = "/Series/Show/Season 01/Show S01E01.mkv"
        second_path = "/Series/Show/Season 01/Show S01E02.mkv"
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_organized_event(
            make_organized_series_payload([first_path, second_path])
        )
        self.jobs.update(
            job["id"],
            state="interrupted",
            rating_key="42",
            step_results={
                "scanning": {
                    "status": "started",
                    "libraries": {
                        "11": {
                            "status": "success",
                            "target_ids": ["episode-1", "episode-2"],
                        },
                    },
                    "targets": {
                        "episode-1": {
                            "status": "success",
                            "library_id": "11",
                            "rating_key": "42",
                            "final_path": first_path,
                        },
                        "episode-2": {
                            "status": "warning",
                            "library_id": "11",
                            "final_path": second_path,
                            "message": "interrupted before location completed",
                        },
                    },
                },
            },
        )

        result = service.retry_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(plex.calls.count("scan_library"), 0)
        self.assertEqual(plex.index_path_batches, [[second_path]])
        self.assertNotIn(first_path, plex.find_paths)
        scanning = result["step_results"]["scanning"]
        self.assertEqual(scanning["targets"]["episode-1"]["rating_key"], "42")
        self.assertEqual(scanning["targets"]["episode-2"]["rating_key"], "43")

    def test_poll_backoff_bounds_library_reads_and_cancels_during_long_wait(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled
        for cancel_at in (None, 36):
            with self.subTest(cancel_at=cancel_at):
                now = [0.0]
                reads, sleeps = [], []
                plex = FakePlex()
                def index(_library_id, paths):
                    reads.append(now[0])
                    return {path: None for path in paths}
                plex.index_items_by_paths = index
                def sleep(seconds):
                    sleeps.append(seconds)
                    now[0] += seconds
                service = self.make_service(plex=plex, scan_poll_interval=5, scan_timeout=300,
                                            clock=lambda: now[0], sleeper=sleep)
                job = service.enqueue_completion(make_completion())
                if cancel_at is not None:
                    with self.assertRaises(PlexOperationCancelled):
                        service.run_job(job["id"], should_cancel=lambda: now[0] >= cancel_at)
                    self.assertEqual(now[0], 36)
                    self.assertEqual(reads, [0, 5, 15, 35])
                    self.assertEqual(plex.audio_selections, [])
                else:
                    result = service.run_job(job["id"])
                    self.assertEqual(result["state"], "failed")
                    self.assertEqual(reads, [0, 5, 15, 35, 65, 95, 125, 155, 185, 215, 245, 275, 300])
                    self.assertEqual(now[0], 300)
                self.assertLessEqual(max(sleeps), 1)
                self.assertEqual(plex.calls.count("scan_library"), 1)
                self.jobs.update(job["id"], state="pending", step_results={})

    def test_poll_backoff_does_not_start_read_after_scheduler_exceeds_deadline(self):
        now = [0.0]
        reads, sleeps = [], []
        plex = FakePlex()
        def index(_library_id, paths):
            reads.append(now[0])
            return {path: None for path in paths}
        plex.index_items_by_paths = index
        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += 400
        service = self.make_service(plex=plex, scan_poll_interval=5, scan_timeout=300,
                                    clock=lambda: now[0], sleeper=sleep)
        result = service.run_job(service.enqueue_completion(make_completion())["id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(reads, [0])
        self.assertEqual(len(sleeps), 1)

    def test_poll_backoff_finds_eventually_visible_media_at_last_budget_boundary(self):
        now = [0.0]
        reads = []
        plex = FakePlex()
        def index(_library_id, paths):
            reads.append(now[0])
            return {path: {"rating_key": "42"} if now[0] >= 290 else None for path in paths}
        plex.index_items_by_paths = index
        service = self.make_service(plex=plex, scan_poll_interval=5, scan_timeout=300,
                                    clock=lambda: now[0], sleeper=lambda seconds: now.__setitem__(0, now[0]+seconds))
        result = service.run_job(service.enqueue_completion(make_completion())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(reads[-1], 300)
        self.assertLessEqual(len(reads), 13)
        self.assertEqual(len(plex.audio_selections), 1)

    def test_library_group_uses_one_deadline_and_one_batch_read_per_poll(self):
        first_path = "/Series/Show/Season 01/Show S01E01.mkv"
        second_path = "/Series/Show/Season 01/Show S01E02.mkv"
        now = [0.0]
        plex = FakePlex(missing_paths={first_path, second_path})
        service = self.make_service(
            plex=plex,
            scan_poll_interval=1,
            scan_timeout=1,
            clock=lambda: now[0],
            sleeper=lambda seconds: now.__setitem__(0, now[0] + seconds),
        )
        job = service.enqueue_organized_event(
            make_organized_series_payload([first_path, second_path])
        )

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "failed")
        self.assertEqual(plex.index_path_batches, [
            [first_path, second_path],
            [first_path, second_path],
        ])
        self.assertEqual(now[0], 1)

    def test_later_lookup_exception_preserves_earlier_target_and_continues(self):
        first_path = "/Series/Show/Season 01/Show S01E01.mkv"
        second_path = "/Series/Show/Season 01/Show S01E02.mkv"
        third_path = "/Series/Show/Season 01/Show S01E03.mkv"
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_organized_event(make_organized_series_payload([
            first_path, second_path, third_path,
        ]))
        def index_items_by_paths(_library_id, final_paths):
            plex.index_path_batches.append(list(final_paths))
            return {
                first_path: {
                    "rating_key": "42",
                    "title": "Episode 1",
                    "year": 2024,
                    "media_type": "episode",
                    "summary": "",
                    "guids": ["tmdb://20"],
                },
                second_path: RuntimeError("path lookup failed"),
                third_path: {
                    "rating_key": "43",
                    "title": "Episode 3",
                    "year": 2024,
                    "media_type": "episode",
                    "summary": "",
                    "guids": ["tmdb://20"],
                },
            }

        plex.index_items_by_paths = index_items_by_paths

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        scanning = result["step_results"]["scanning"]
        self.assertEqual(scanning["status"], "warning")
        self.assertEqual(scanning["targets"]["episode-1"]["status"], "success")
        self.assertEqual(scanning["targets"]["episode-2"]["status"], "warning")
        self.assertEqual(scanning["targets"]["episode-3"]["status"], "success")
        self.assertIn(
            "path lookup failed",
            scanning["targets"]["episode-2"]["message"],
        )
        for stage in ("artwork", "audio", "subtitle"):
            self.assertEqual(
                list(result["step_results"][stage]["targets"]),
                ["episode-1", "episode-3"],
            )

    def test_run_job_executes_steps_in_order(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)
        stages = []

        job = service.enqueue_completion(make_completion())
        result = service.run_job(
            job["id"],
            on_stage=lambda stage, _job: stages.append(stage),
        )

        self.assertEqual(result["state"], "completed")
        self.assertEqual(plex.calls, [
            "scan_library", "index_items_by_paths", "find_item_by_path",
            "get_item", "set_poster_url",
            "list_streams", "select_audio", "list_streams", "select_subtitle",
        ])
        self.assertEqual(stages, ["scanning", "artwork", "audio", "subtitle"])
        self.assertEqual(
            result["step_results"]["subtitle"]["targets"]["legacy"]["source"],
            "external",
        )
        self.assertTrue(
            result["step_results"]["artwork"]["targets"]["legacy"]["attempted"]
        )

    def test_run_job_stops_before_next_step_after_cancel(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled

        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())
        cancelled = False
        stages = []

        def on_stage(stage, _job):
            nonlocal cancelled
            stages.append(stage)
            if stage == "scanning":
                cancelled = True

        with self.assertRaises(PlexOperationCancelled):
            service.run_job(
                job["id"],
                should_cancel=lambda: cancelled,
                on_stage=on_stage,
            )

        self.assertEqual(stages, ["scanning"])
        self.assertEqual(plex.calls, [])

    def test_cancel_while_scanning_for_paths_propagates_as_cancel_not_failure(self):
        from telepiplex_sync.sync_service import PlexOperationCancelled

        plex = FakePlex()
        plex.find_item_by_path = Mock(return_value=None)
        service = self.make_service(
            plex=plex,
            scan_poll_interval=0,
            scan_timeout=30,
        )
        job = service.enqueue_completion(make_completion())
        checks = 0

        def should_cancel():
            nonlocal checks
            checks += 1
            return checks >= 3

        with self.assertRaises(PlexOperationCancelled):
            service.run_job(job["id"], should_cancel=should_cancel)

        self.assertNotEqual(self.jobs.get(job["id"])["state"], "failed")

    def test_artwork_failure_does_not_block_stream_selection(self):
        plex = FakePlex(poster_error=RuntimeError("poster down"))
        service = self.make_service(plex=plex)

        result = service.run_job(service.enqueue_completion(make_completion())["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["step_results"]["artwork"]["status"], "warning")
        self.assertEqual(result["step_results"]["audio"]["status"], "success")
        self.assertEqual(result["step_results"]["subtitle"]["status"], "success")
        self.assertIn("select_subtitle", plex.calls)

    def test_ambiguous_artwork_waits_then_confirms_and_resumes_same_job(self):
        plex = FakePlex()
        tmdb = FakeTmdb()
        tmdb.textless_posters = Mock(return_value=[
            {
                "url": "https://tmdb/first.jpg",
                "iso_639_1": None,
                "vote_count": 8,
                "vote_average": 8,
                "width": 1000,
                "height": 1500,
            },
            {
                "url": "https://tmdb/second.jpg",
                "iso_639_1": None,
                "vote_count": 8,
                "vote_average": 8,
                "width": 1000,
                "height": 1500,
            },
        ])
        service = self.make_service(plex=plex, tmdb=tmdb)
        original = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(original["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        waiting = service.pending_selection(original["id"])
        self.assertEqual(waiting["kind"], "artwork")
        self.assertEqual(waiting["candidate_index"], 0)
        self.assertEqual(
            waiting_job["step_results"]["artwork"]["waiting"],
            waiting,
        )
        updated = service.set_selection_index(
            original["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )
        self.assertEqual(updated["candidate_index"], 1)

        completed = service.confirm_selection(
            original["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        self.assertEqual(completed["id"], original["id"])
        self.assertEqual(completed["state"], "completed")
        self.assertIn(("42", "https://tmdb/second.jpg"), plex.poster_updates)
        self.assertIn("select_audio", plex.calls)
        self.assertIn("select_subtitle", plex.calls)

    def test_ambiguous_audio_waits_then_applies_selected_stream(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[{
            "id": 11,
            "audio_streams": [
                {
                    "id": 21,
                    "language_code": "jpn",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                },
                {
                    "id": 22,
                    "language_code": "jpn",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                },
            ],
            "subtitle_streams": [{
                "id": 31,
                "language_code": "chi",
                "external": True,
                "transient": False,
            }],
        }])
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(job["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        self.assertEqual(service.pending_selection(job["id"])["kind"], "audio")

        waiting = service.pending_selection(job["id"])
        completed = service.confirm_selection(
            job["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        self.assertEqual(completed["state"], "completed")
        self.assertIn(("42", 11, 22), plex.audio_selections)
        self.assertIn(("42", 11, 31), plex.subtitle_selections)

    def test_audio_partial_results_are_persisted_and_not_replayed(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[
            {
                "id": 11,
                "audio_streams": [{
                    "id": 21,
                    "language_code": "jpn",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                }],
                "subtitle_streams": [{
                    "id": 41,
                    "language_code": "chi",
                    "external": True,
                    "transient": False,
                }],
            },
            {
                "id": 12,
                "audio_streams": [
                    {
                        "id": 31,
                        "language_code": "jpn",
                        "codec": "truehd",
                        "channels": 8,
                        "bitrate": 4000,
                    },
                    {
                        "id": 32,
                        "language_code": "jpn",
                        "codec": "truehd",
                        "channels": 8,
                        "bitrate": 4000,
                    },
                ],
                "subtitle_streams": [{
                    "id": 42,
                    "language_code": "chi",
                    "external": True,
                    "transient": False,
                }],
            },
        ])
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(job["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        partial = (
            waiting_job["step_results"]["audio"]["targets"]["legacy"]["parts"]
        )
        self.assertEqual([part["part_id"] for part in partial], [11])
        self.assertEqual(plex.audio_selections, [("42", 11, 21)])

        waiting = service.pending_selection(job["id"])
        completed = service.confirm_selection(
            job["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        self.assertEqual(completed["state"], "completed")
        self.assertEqual(
            [selection for selection in plex.audio_selections if selection[1] == 11],
            [("42", 11, 21)],
        )
        self.assertIn(("42", 12, 32), plex.audio_selections)

    def test_audio_warning_survives_later_part_selection_resume(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[
            {
                "id": 11,
                "audio_streams": [{
                    "id": 21,
                    "language_code": "eng",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                }],
                "subtitle_streams": [],
            },
            {
                "id": 12,
                "audio_streams": [
                    {
                        "id": 31,
                        "language_code": "jpn",
                        "codec": "truehd",
                        "channels": 8,
                        "bitrate": 4000,
                    },
                    {
                        "id": 32,
                        "language_code": "jpn",
                        "codec": "truehd",
                        "channels": 8,
                        "bitrate": 4000,
                    },
                ],
                "subtitle_streams": [],
            },
        ])
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(job["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        partial = (
            waiting_job["step_results"]["audio"]["targets"]["legacy"]
        )
        self.assertIn(
            "No original-language audio stream was found for part 11",
            partial["warnings"],
        )

        waiting = service.pending_selection(job["id"])
        completed = service.confirm_selection(
            job["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        audio = completed["step_results"]["audio"]
        self.assertEqual(audio["status"], "warning")
        self.assertIn(
            "No original-language audio stream was found for part 11",
            audio["targets"]["legacy"]["warnings"],
        )

    def test_missing_original_language_does_not_select_unlabeled_audio(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[{
            "id": 11,
            "audio_streams": [{
                "id": 21,
                "language_code": "",
                "codec": "truehd",
                "channels": 8,
                "bitrate": 4000,
            }],
            "subtitle_streams": [],
        }])
        tmdb = FakeTmdb()
        tmdb.details = Mock(return_value={})
        service = self.make_service(plex=plex, tmdb=tmdb)
        job = service.enqueue_completion(make_completion())

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["step_results"]["audio"]["status"], "warning")
        self.assertEqual(plex.audio_selections, [])

    def test_frozen_original_language_skips_live_tmdb_details(self):
        completion = make_media_metadata_completion("standalone")
        identity = completion.event.metadata["media_metadata"]["identity"]
        identity["original_language"] = "ja"
        identity["external_ids"] = {"tmdb": "20"}
        plex = FakePlex()
        tmdb = FakeTmdb()
        tmdb.details = Mock(side_effect=AssertionError("live details must not run"))
        service = self.make_service(plex=plex, tmdb=tmdb)

        result = service.run_job(service.enqueue_completion(completion)["id"])

        self.assertEqual(result["step_results"]["audio"]["status"], "success")
        tmdb.details.assert_not_called()
        self.assertIn(("42", 11, 21), plex.audio_selections)

    def test_missing_frozen_language_keeps_live_tmdb_fallback(self):
        completion = make_media_metadata_completion("standalone")
        identity = completion.event.metadata["media_metadata"]["identity"]
        identity.pop("original_language", None)
        identity["external_ids"] = {"tmdb": "20"}
        tmdb = FakeTmdb()
        tmdb.details = Mock(return_value={"original_language": "ja"})
        plex = FakePlex()
        service = self.make_service(plex=plex, tmdb=tmdb)

        result = service.run_job(service.enqueue_completion(completion)["id"])

        self.assertEqual(result["step_results"]["audio"]["status"], "success")
        tmdb.details.assert_called_once_with("movie", "20")
        self.assertIn(("42", 11, 21), plex.audio_selections)

    def test_ambiguous_subtitle_waits_then_applies_selected_stream(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[{
            "id": 11,
            "audio_streams": [{
                "id": 21,
                "language_code": "jpn",
                "codec": "truehd",
                "channels": 8,
                "bitrate": 4000,
            }],
            "subtitle_streams": [
                {
                    "id": 31,
                    "language_code": "chi",
                    "external": True,
                    "transient": False,
                },
                {
                    "id": 32,
                    "language_code": "chi",
                    "external": True,
                    "transient": False,
                },
            ],
        }])
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(job["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        self.assertEqual(
            service.pending_selection(job["id"])["kind"],
            "subtitle",
        )

        waiting = service.pending_selection(job["id"])
        completed = service.confirm_selection(
            job["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        self.assertEqual(completed["state"], "completed")
        self.assertIn(("42", 11, 32), plex.subtitle_selections)

    def test_subtitle_partial_results_are_persisted_and_not_replayed(self):
        plex = FakePlex()
        plex.list_streams = Mock(return_value=[
            {
                "id": 11,
                "audio_streams": [{
                    "id": 21,
                    "language_code": "jpn",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                    "selected": True,
                }],
                "subtitle_streams": [{
                    "id": 41,
                    "language_code": "chi",
                    "external": True,
                    "transient": False,
                }],
            },
            {
                "id": 12,
                "audio_streams": [{
                    "id": 22,
                    "language_code": "jpn",
                    "codec": "truehd",
                    "channels": 8,
                    "bitrate": 4000,
                    "selected": True,
                }],
                "subtitle_streams": [
                    {
                        "id": 51,
                        "language_code": "chi",
                        "external": True,
                        "transient": False,
                    },
                    {
                        "id": 52,
                        "language_code": "chi",
                        "external": True,
                        "transient": False,
                    },
                ],
            },
        ])
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())

        waiting_job = service.run_job(job["id"])

        self.assertEqual(waiting_job["state"], "awaiting_selection")
        partial = (
            waiting_job["step_results"]["subtitle"]["targets"]["legacy"]["parts"]
        )
        self.assertEqual([part["part_id"] for part in partial], [11])
        self.assertEqual(plex.subtitle_selections, [("42", 11, 41)])

        waiting = service.pending_selection(job["id"])
        completed = service.confirm_selection(
            job["id"],
            1,
            selection_nonce=waiting["selection_nonce"],
        )

        self.assertEqual(completed["state"], "completed")
        self.assertEqual(
            [
                selection
                for selection in plex.subtitle_selections
                if selection[1] == 11
            ],
            [("42", 11, 41)],
        )
        self.assertIn(("42", 12, 52), plex.subtitle_selections)

    def test_job_local_metadata_cache_for_24_episodes_and_fresh_next_job(self):
        plex = FakePlex()
        tmdb = FakeTmdb()
        details = tmdb.details
        tmdb.details = Mock(side_effect=details)
        def get_item(key):
            plex.get_item_keys.append(str(key))
            return {
                "rating_key": str(key), "media_type": "show" if key == "99" else "episode",
                "grandparent_rating_key": "99" if key != "99" else "",
                "guids": ["tmdb://20"], "title": "Show",
            }
        plex.get_item = get_item
        service = self.make_service(plex=plex, tmdb=tmdb)
        for iteration in range(2):
            paths = [f"/Series/Show-{iteration}/Season 01/Show S01E{i:02d}.mkv" for i in range(1, 25)]
            job = service.enqueue_organized_event(make_organized_series_payload(paths, resource_name=f"Show-{iteration}", final_path=f"/Series/Show-{iteration}"))
            job = self.jobs.create_or_get(f"cache-job-{iteration}", job["payload"])
            self.jobs.update(job["id"], step_results={"scanning": {"status": "success", "targets": {
                f"episode-{i}": {"status": "success", "rating_key": str(100+i), "final_path": path}
                for i, path in enumerate(paths, 1)
            }}})
            result = service.run_job(job["id"])
            self.assertEqual(result["state"], "completed")
            with self.subTest(read="tmdb", job=iteration):
                self.assertEqual(tmdb.details.call_count, iteration + 1)
            with self.subTest(read="show", job=iteration):
                self.assertEqual(plex.get_item_keys.count("99"), iteration + 1)
            self.assertEqual(len(plex.audio_selections), (iteration + 1) * 24)
            self.assertEqual(len(plex.subtitle_selections), (iteration + 1) * 24)
            self.assertNotIn("_metadata_cache", str(self.jobs.get(job["id"])))
        self.assertEqual(len(plex.poster_updates), 2)

    def test_series_artwork_targets_show_once_for_multiple_episodes(self):
        completion = make_unresolved_standalone_series_completion()
        contract = completion.result.metadata["media_metadata"]
        contract["items"] = [
            {
                "item_id": "episode-1",
                "content_role": "main_episode",
                "season_number": 1,
                "episode_number": 1,
                "final_path": "/Series/Show/Season 01/Show S01E01.mkv",
            },
            {
                "item_id": "episode-2",
                "content_role": "main_episode",
                "season_number": 1,
                "episode_number": 2,
                "final_path": "/Series/Show/Season 01/Show S01E02.mkv",
            },
        ]
        plex = FakePlex()

        def get_item(rating_key):
            plex.get_item_keys.append(str(rating_key))
            if str(rating_key) in {"42", "43"}:
                return {
                    "rating_key": str(rating_key),
                    "grandparent_rating_key": "99",
                    "title": "Episode",
                    "media_type": "episode",
                    "guids": [],
                }
            return {
                "rating_key": "99",
                "title": "Show",
                "media_type": "show",
                "guids": ["tmdb://20"],
            }

        plex.get_item = get_item
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(completion)

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        self.assertEqual(plex.poster_updates, [("99", "https://tmdb/poster.jpg")])
        second = result["step_results"]["artwork"]["targets"]["episode-2"]
        self.assertEqual(second["action"], "series_artwork_already_processed")

    def test_enqueue_is_idempotent_and_ignores_non_rename_completion(self):
        service = self.make_service()
        completion = make_completion()

        first = service.enqueue_completion(completion)
        second = service.enqueue_completion(completion)
        object.__setattr__(completion, "terminal_processor", "download.unorganized_fallback")

        self.assertEqual(first["id"], second["id"])
        self.assertIsNone(service.enqueue_completion(completion))

    def test_contract_completion_persists_metadata_id_and_resolved_items(self):
        completion = make_media_metadata_completion("temporary_related_special")

        job = self.make_service().enqueue_completion(completion)

        contract = job["payload"]["metadata"]["media_metadata"]
        self.assertEqual(contract["metadata_id"], "metadata-a")
        self.assertTrue(contract["items"][0]["final_path"].endswith("S00E100.mkv"))

    def test_unresolved_locked_special_is_not_enqueued(self):
        completion = make_media_metadata_completion("temporary_related_special")
        completion.event.metadata["media_metadata"]["items"] = []
        completion.result.metadata = completion.event.metadata

        self.assertIsNone(self.make_service().enqueue_completion(completion))

    def test_unrelated_resolved_episode_cannot_satisfy_locked_special(self):
        completion = make_media_metadata_completion("temporary_related_special")
        completion.event.metadata["media_metadata"]["items"] = [{
            "content_role": "extension_movie",
            "season_number": 0,
            "episode_number": 101,
            "final_path": "/真人剧集/Series/Season 00/Series S00E101.mkv",
        }]
        completion.result.metadata = completion.event.metadata

        self.assertIsNone(self.make_service().enqueue_completion(completion))

    def test_standalone_contract_uses_terminal_path_without_inventing_items(self):
        completion = make_media_metadata_completion("standalone")

        job = self.make_service().enqueue_completion(completion)

        self.assertIsNotNone(job)
        contract = job["payload"]["metadata"]["media_metadata"]
        self.assertEqual(contract["metadata_id"], "metadata-a")
        self.assertEqual(contract["items"], [])
        self.assertEqual(job["payload"]["final_path"], "/真人电影/想见你")

    def test_unresolved_standalone_series_is_not_enqueued_from_terminal_path(self):
        from telepiplex_plugin_sdk.media_metadata import extract_confirmed_media_metadata

        completion = make_unresolved_standalone_series_completion()
        self.assertIsNotNone(
            extract_confirmed_media_metadata(completion.result.metadata)
        )

        self.assertIsNone(self.make_service().enqueue_completion(completion))

    def test_resolved_standalone_series_enqueues_confirmed_item(self):
        completion = make_unresolved_standalone_series_completion()
        completion.result.metadata["media_metadata"]["items"][0]["final_path"] = (
            "/真人剧集/Test Show/Test Show Season 01/Test Show S01E01.mkv"
        )

        job = self.make_service().enqueue_completion(completion)

        self.assertIsNotNone(job)
        self.assertEqual(
            job["payload"]["metadata"]["media_metadata"]["items"][0]["episode_number"],
            1,
        )

    def test_present_but_invalid_contract_never_falls_back_to_legacy_job(self):
        completion = make_media_metadata_completion("standalone")
        completion.event.metadata["media_metadata"]["schema_version"] = 999
        completion.result.metadata = completion.event.metadata

        self.assertIsNone(self.make_service().enqueue_completion(completion))

    def test_same_metadata_id_is_idempotent_when_terminal_path_changes(self):
        service = self.make_service()
        first = make_media_metadata_completion("temporary_related_special")
        second = make_media_metadata_completion("temporary_related_special")
        object.__setattr__(second.result, "final_path", "/retry/changed/path")

        first_job = service.enqueue_completion(first)
        second_job = service.enqueue_completion(second)

        self.assertEqual(first_job["id"], second_job["id"])
        self.assertEqual(
            first_job["idempotency_key"],
            second_job["idempotency_key"],
        )
        self.assertNotEqual(first_job["payload"]["final_path"], "/retry/changed/path")

    def test_completion_payload_is_deep_copied_from_terminal_metadata(self):
        completion = make_media_metadata_completion("temporary_related_special")
        service = self.make_service()

        payload = service._completion_payload(completion)
        completion.result.metadata["media_metadata"]["identity"]["chinese_title"] = "已篡改"

        self.assertEqual(
            payload["metadata"]["media_metadata"]["identity"]["chinese_title"],
            "想见你",
        )

    def test_event_metadata_overrides_stale_naming_metadata(self):
        completion = make_media_metadata_completion("temporary_related_special")
        completion.event.naming_metadata = {
            "source": "stale-naming",
            "nested": {"value": "stale"},
        }
        completion.event.metadata["source"] = "confirmed-event"
        completion.result.metadata = None

        payload = self.make_service()._completion_payload(completion)

        self.assertEqual(payload["metadata"]["source"], "confirmed-event")

    def test_restart_reuses_completed_scan_results_without_rescanning(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)
        job = service.enqueue_completion(make_completion())
        self.jobs.update(
            job["id"],
            state="scanning",
            step_results={
                "scanning": {
                    "status": "success",
                    "libraries": {
                        "12": {"status": "success", "target_ids": ["legacy"]},
                    },
                    "targets": {
                        "legacy": {
                            "status": "success",
                            "library_id": "12",
                            "rating_key": "42",
                            "final_path": "/电影/电影 (Movie)",
                        },
                    },
                }
            },
        )
        plex.scan_library = Mock(side_effect=AssertionError("scan must be reused"))

        result = service.run_job(job["id"])

        self.assertEqual(result["state"], "completed")
        plex.scan_library.assert_not_called()

    def test_prepare_and_apply_operation_requires_single_use_token(self):
        plex = FakePlex()
        service = self.make_service(plex=plex)

        preview = service.prepare_operation(
            "set_textless_poster",
            {"rating_key": "42", "url": "https://image/poster.jpg"},
        )
        applied = service.apply_operation(
            "set_textless_poster",
            preview["payload"],
            preview["confirmation_token"],
        )

        self.assertEqual(applied["status"], "applied")
        self.assertIn(("42", "https://image/poster.jpg"), plex.poster_updates)
        with self.assertRaises(ValueError):
            service.apply_operation(
                "set_textless_poster",
                preview["payload"],
                preview["confirmation_token"],
            )

    def test_retry_rejects_non_retryable_states_without_running(self):
        service = self.make_service()
        service.run_job = Mock(
            side_effect=AssertionError("non-retryable job must not run")
        )
        for state in (
            "queued",
            "running",
            "scanning",
            "artwork",
            "audio",
            "subtitle",
            "awaiting_selection",
            "completed",
        ):
            with self.subTest(state=state):
                job = self.jobs.create_or_get(
                    f"retry-state-{state}",
                    {"final_path": f"/{state}"},
                )
                self.jobs.update(job["id"], state=state)

                with self.assertRaisesRegex(ValueError, "not retryable"):
                    service.retry_job(job["id"])

        service.run_job.assert_not_called()

    def test_cancelled_selection_invalidates_waiting_record_and_nonce(self):
        plex = FakePlex()
        tmdb = FakeTmdb()
        tmdb.textless_posters = Mock(return_value=[
            {
                "url": "https://tmdb/first.jpg",
                "iso_639_1": None,
                "vote_count": 8,
                "vote_average": 8,
                "width": 1000,
                "height": 1500,
            },
            {
                "url": "https://tmdb/second.jpg",
                "iso_639_1": None,
                "vote_count": 8,
                "vote_average": 8,
                "width": 1000,
                "height": 1500,
            },
        ])
        service = self.make_service(plex=plex, tmdb=tmdb)
        job = service.enqueue_completion(make_completion())
        waiting_job = service.run_job(job["id"])
        waiting = service.pending_selection(job["id"])
        nonce = waiting["selection_nonce"]

        service.cancel_pending_selection(job["id"])

        cancelled = self.jobs.get(job["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertIsNone(service.pending_selection(job["id"]))
        self.assertNotIn(
            "waiting",
            cancelled["step_results"]["artwork"],
        )
        with self.assertRaisesRegex(ValueError, "not awaiting"):
            service.confirm_selection(
                job["id"],
                0,
                selection_nonce=nonce,
            )
        self.assertEqual(plex.poster_updates, [])
        self.assertEqual(waiting_job["state"], "awaiting_selection")

    def test_legacy_waiting_selection_backfills_one_nonce_only_while_awaiting(self):
        service = self.make_service()
        waiting = {
            "kind": "audio",
            "target_id": "legacy",
            "rating_key": "42",
            "part_id": 11,
            "candidates": [{
                "id": 21,
                "display_title": "Japanese TrueHD",
                "codec": "truehd",
                "channels": 8,
                "bitrate": 4000,
            }],
            "candidate_index": 0,
        }
        job = self.jobs.create_or_get(
            "legacy-awaiting",
            {"chat_id": 10, "user_id": 1, "final_path": "/legacy"},
        )
        self.jobs.update(
            job["id"],
            state="awaiting_selection",
            step_results={
                "audio": {
                    "status": "awaiting_selection",
                    "waiting": waiting,
                },
            },
        )

        with ThreadPoolExecutor(max_workers=8) as executor:
            observed = list(executor.map(
                lambda _: service.pending_selection(job["id"]),
                range(16),
            ))

        nonces = {
            str(item.get("selection_nonce") or "")
            for item in observed
        }
        self.assertEqual(len(nonces), 1)
        nonce = nonces.pop()
        self.assertTrue(nonce)
        self.assertEqual(
            self.jobs.get(job["id"])["step_results"]["audio"]["waiting"][
                "selection_nonce"
            ],
            nonce,
        )

        for state in ("cancelled", "completed"):
            with self.subTest(state=state):
                inactive = self.jobs.create_or_get(
                    f"legacy-{state}",
                    {
                        "chat_id": 10,
                        "user_id": 1,
                        "final_path": f"/{state}",
                    },
                )
                self.jobs.update(
                    inactive["id"],
                    state=state,
                    step_results={
                        "audio": {
                            "status": "awaiting_selection",
                            "waiting": waiting,
                        },
                    },
                )

                self.assertIsNone(
                    service.pending_selection(inactive["id"])
                )
                persisted = self.jobs.get(inactive["id"])
                self.assertNotIn(
                    "selection_nonce",
                    persisted["step_results"]["audio"]["waiting"],
                )

    def test_obsolete_match_and_metadata_surfaces_are_absent(self):
        service = self.make_service()

        self.assertFalse(hasattr(service, "confirm_match"))
        self.assertFalse(hasattr(service, "list_match_candidates"))
        for action in (
            "fix_match",
            "refresh_chinese_metadata",
            "run_management_pipeline",
            "metadata_batch",
        ):
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    service.prepare_operation(action, {})


if __name__ == "__main__":
    unittest.main()
