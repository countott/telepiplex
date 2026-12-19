from __future__ import annotations

import asyncio
import base64
import hashlib
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from telepiplex_caption.engine import CaptionEngine, Selection
from telepiplex_caption.models import MediaQuery, QualityReport, SubtitleCandidate, SubtitleDocument
from telepiplex_caption.service import CaptionFeature, CHUNK_BYTES
from telepiplex_plugin_sdk import FeatureError, FeatureRuntime
from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id


def metadata(*, series=False):
    result = {"schema_version": 2, "confirmed": True,
              "identity": {"primary_ref": {"provider": "tmdb_tv" if series else "tmdb_movie", "id": "42"},
                           "provider_refs": {"tmdb_tv" if series else "tmdb_movie": "42"},
                           "media_type": "series" if series else "movie", "title_zh": "测试作品", "title_en": "Test Work",
                           "title_original": "Test Work", "year": 2020},
              "scope": {"kind": "season" if series else "movie", "season_number": 1 if series else None, "episode_number": None},
              "placement": {"category_kind": "live_action_series" if series else "live_action_movie"}}
    result["metadata_id"] = build_media_metadata_v2_id(result)
    return result


class StubEngine:
    providers = []

    def __init__(self, *, content="字幕内容", report=None):
        self.content = content
        self.queries = []
        self.report = report

    async def retrieve(self, query, **kwargs):
        self.queries.append(query)
        if self.report is not None:
            return [], deepcopy(self.report)
        quality = QualityReport(True, language="chi", cue_count=25, format="srt", normalized_text=self.content)
        return [Selection(query, SubtitleCandidate("test", "one", query.title), SubtitleDocument("fixture.srt", "srt", self.content.encode()), quality, (300,))], {"status": "matched", "providers": []}


class Host:
    def __init__(self):
        self.calls, self.reports, self.chunks = [], [], []
        self.resolved = {"status": "resolved", "media_metadata": metadata(), "subtitle_context": {"original_language": "en"}}
        self.pages = [{"snapshot_complete": True, "total": 1, "media": [{"path": "/Movies/Test Work 2020.mkv", "name": "Test Work 2020.mkv", "is_dir": False}], "next_cursor": ""}]
        self.placement_status = "placed"

    async def report_operation(self, report):
        self.reports.append(deepcopy(report))
        return {"accepted": True}

    async def call_capability(self, capability, method, payload, **kwargs):
        self.calls.append((capability, method, deepcopy(payload)))
        if capability == "media.search":
            return deepcopy(self.resolved)
        if method == "scan_library":
            if not payload.get("root_path"):
                return {"roots": [{"name": "电影", "path": "/Movies"}]}
            return self.pages.pop(0)
        if method in {"place_subtitle", "place_verified_subtitle"}:
            self.chunks.append(base64.b64decode(payload["chunk_base64"], validate=True))
            if payload["chunk_index"] < payload["chunk_count"] - 1:
                return {"status": "uploading", "next_chunk_index": payload["chunk_index"] + 1}
            return {"status": self.placement_status, "path": "/字幕/Test Work.chi.srt"}
        raise AssertionError((capability, method))


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.host, self.engine = Host(), StubEngine()
        self.feature = CaptionFeature(config={}, host=self.host, state_path=Path(self.tmp.name), engine=self.engine)
        self.runtime = FeatureRuntime({}, "token")
        self.feature.bind_runtime(self.runtime)
        self.owner = {"chat_id": 10, "user_id": 1}

    async def asyncTearDown(self):
        tasks = [op.get("task") for op in self.feature.operations.values() if op.get("task")]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tmp.cleanup()

    async def run_command(self, args):
        result = await self.feature.command({**self.owner, "command": "caption", "args": args})
        operation = self.feature.operations[result["operation"]["operation_id"]]
        await operation["task"]
        return operation

    async def test_restart_after_73_rechecks_receipts_and_resumes_28(self):
        import sqlite3
        items = [dict(work_id="a", identity_query="Test Work 2020", file_id=str(i), size=123,
                      sha1="b"*40, path=f"/TV/S01E{i:02}.mkv", name=f"S01E{i:02}.mkv", season=1, episode=i)
                 for i in range(1,102)]
        self.host.pages = [dict(snapshot_complete=True, media=items[:100], total=101, next_cursor="page2"),
                           dict(snapshot_complete=True, media=items[100:], total=101, next_cursor="")]
        self.host.resolved = dict(status="resolved", media_metadata=metadata(series=True),
                                  subtitle_context={"original_language":"en"}, matched_episodes=[[1,i] for i in range(1,102)])
        live = {n["path"]:n for n in items}
        original = self.host.call_capability
        writes = []
        checks = []
        async def call(capability, method, payload, **kwargs):
            if method == "get_file_info_batch":
                self.assertTrue(payload["kwargs"]["fresh"])
                checks.append(len(payload["args"][0]))
                return {"value": {p:live.get(p) for p in payload["args"][0]}}
            if method == "place_verified_subtitle":
                path = str(Path(payload["video_path"]).with_suffix(".chi.srt"))
                writes.append(path)
                live[path] = {"file_id": "sub"+str(len(writes)), "size":payload["size_bytes"], "sha1":payload["content_sha1"]}
                return {"status":"placed", "path":path, **live[path]}
            return await original(capability, method, payload, **kwargs)
        self.host.call_capability = call
        op = await self.run_command(["scan", "/TV"])
        token = op["operation_id"][:12]
        old = self.feature._process
        restarted = Path(self.tmp.name)/"restarted"
        restarted.mkdir()
        async def process(*args, **kwargs):
            if len(writes) == 73:
                with sqlite3.connect(self.feature.store.path) as db, sqlite3.connect(restarted/"caption.db") as snapshot:
                    db.backup(snapshot)
                raise asyncio.CancelledError()
            return await old(*args, **kwargs)
        self.feature._process = process
        await self.click_menu(op, "confirm")
        await asyncio.gather(op["task"], return_exceptions=True)
        self.feature = CaptionFeature(config={}, host=self.host, state_path=restarted, engine=self.engine)
        self.feature.bind_runtime(self.runtime)
        self.assertIsNone(self.feature.store.resume(token, (10,2)))
        self.assertEqual(len(self.feature.store.resume(token, (10,1))[1]), 73)
        recovered = self.feature.store.get(op["operation_id"])
        self.assertNotIn(token, recovered["status_text"])
        self.assertEqual(recovered["details"]["caption_reply"], ["resume", token])
        # Lose the final acknowledgement. Its durable intent must still be reconciled.
        with sqlite3.connect(self.feature.store.path) as db:
            db.execute("DELETE FROM file_rows WHERE kind='result' AND position=72")
        resumed = await self.run_command(["resume", token])
        self.assertEqual(resumed["inventory"]["total"], 28)
        self.assertEqual(checks, [32, 32, 32, 32, 32, 14])
        self.assertEqual(len(writes), 73)
        await self.click_menu(resumed, "confirm")
        await resumed["task"]
        self.assertEqual(len(set(writes)), 101)
        self.assertEqual(len(writes), 101)

    async def test_resume_checks_known_subdirectory_sidecars_and_releases_finished_session(self):
        from unittest.mock import AsyncMock
        token = "12345678abcd"
        sub = {"path": "/Movies/Subs/A.chi.srt", "file_id": "s1", "size": 80, "sha1": "a"*40}
        video = {"path": "/Movies/A.mkv", "file_id": "v1", "size": 90, "sidecars": [sub]}
        self.feature.store.save({"operation_id": token, **self.owner, "kind": "scan", "scan_confirmed": True, "scan_count": 1})
        self.feature.store.save_rows(token, "inventory", 0, [video])
        self.feature.store.save_rows(token, "result", 0, [{"video_path": video["path"], "status": "completed",
                                                         "video_file_id": "v1", "placements": [{"status": "exists", **sub}]}])
        live = {video["path"]: {"fid": "v1", "file_size": "90"}, sub["path"]: sub.copy()}
        self.host.call_capability = AsyncMock(return_value={"value": live})
        done = await self.run_command(["resume", token])
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["status_text"], "无需再补字幕。")
        self.host.call_capability.assert_awaited_once_with("storage.provider", "get_file_info_batch", {
            "args": [[video["path"], sub["path"]]], "kwargs": {"fresh": True}}, deadline=120)
        live[sub["path"]]["file_id"] = "replacement"
        changed = await self.run_command(["resume", token])
        self.assertIn("变化", changed["status_text"])
        self.assertNotIn("keyboard", changed["details"])
        live[sub["path"]] = None
        missing = await self.run_command(["resume", token])
        self.assertEqual(missing["stage"], "inventory_confirmation")
        self.assertEqual(missing["inventory"]["groups"][0][0]["sidecars"], [])
        self.assertFalse(self.engine.queries)

    async def test_resume_batches_unprocessed_files_and_excludes_changed_files_from_confirmation(self):
        token = "abc012345678"
        rows = [dict(path=f"/TV/{n}.mkv", file_id=str(n), size=100) for n in range(1, 66)]
        self.feature.store.save({"operation_id": token, **self.owner, "kind": "scan", "scan_confirmed": True, "scan_count": len(rows)})
        self.feature.store.save_rows(token, "inventory", 0, rows)
        live = {item["path"]: item.copy() for item in rows}
        live[rows[0]["path"]]["size"] = 110
        calls = []
        original = self.host.call_capability
        async def check(capability, method, payload, **kwargs):
            if method != "get_file_info_batch":
                return await original(capability, method, payload, **kwargs)
            self.assertTrue(payload["kwargs"]["fresh"])
            paths = payload["args"][0]
            calls.append(len(paths))
            return {"value": {p: live[p] for p in paths}}
        self.host.call_capability = check
        op = await self.run_command(["resume", token])
        self.assertEqual(calls, [32, 32, 1])
        self.assertIn("64", op["details"]["keyboard"][0][0]["text"])
        self.assertIn("1 个文件已变化", op["status_text"])
        self.assertFalse(self.engine.queries)
        self.assertEqual(op["inventory"]["total"], 64)
        await self.click_menu(op, "confirm")
        await op["task"]
        self.assertEqual([q.video_path for q in self.engine.queries], [r["path"] for r in rows[1:]])
        self.assertNotIn("/caption resume", op["status_text"])
        page = self.feature.store.result_page(op["operation_id"][:12], (10, 1), 1)
        self.assertFalse(page["can_resume"])
        self.assertEqual(page["rows"][0]["reason"], "media_changed")

    async def test_resume_rejects_foreign_and_incomplete_snapshots_before_confirmation(self):
        from unittest.mock import AsyncMock
        token = "abcdef123456"
        self.feature.store.save({"operation_id": token, **self.owner, "kind": "scan", "scan_confirmed": True, "scan_count": 1})
        self.feature.store.save_rows(token, "inventory", 0, [{"path": "/Movies/A.mkv", "file_id": "v1"}])
        self.host.call_capability = AsyncMock(return_value={"value": {}})
        for owner in ({"user_id": 2}, {"chat_id": 11}):
            response = await self.feature.callback({**self.owner, **owner, "payload": f"resume:{token}"})
            op = self.feature.operations[response["operation"]["operation_id"]]
            await op["task"]
            self.assertEqual(op["details"]["reason"], "invalid_cursor")
            self.assertNotIn("A.mkv", op["status_text"])
        self.host.call_capability.assert_not_awaited()
        interrupted = await self.run_command(["resume", token])
        self.assertEqual(interrupted["details"]["reason"], "inventory_incomplete")
        self.assertIn("原任务的结果消息", interrupted["status_text"])
        self.assertNotIn("inventory", interrupted)
        self.assertFalse(self.engine.queries)

    async def test_smaller_rescan_replaces_previous_inventory_and_saves_each_result_once(self):
        from unittest.mock import patch
        rows = [dict(path=f"/Movies/{i}.mkv", file_id=str(i)) for i in range(52)]
        self.host.pages = [dict(snapshot_complete=True, media=rows, total=52),
                           dict(snapshot_complete=True, media=rows[:51], total=51)]
        op = await self.run_command(["scan", "/Movies"])
        await self.click_menu(op, "back")
        await op["task"]
        await self.click_menu(op, "root-0")
        await op["task"]
        store = self.feature.store
        with patch.object(store, "save_rows", wraps=store.save_rows) as save:
            await self.click_menu(op, "confirm")
            await op["task"]
        self.assertEqual(op["result"]["added_count"], 51)
        writes = [len(call.args[3]) for call in save.call_args_list if call.args[1] == "result"]
        self.assertEqual(sum(writes), 51)
        inventory, completed, _ = store.resume(op["operation_id"][:12], (10, 1))
        self.assertEqual(inventory, rows[:51])
        self.assertEqual(len(completed), 51)

    async def test_results_no_empty_next_page_and_owner_check(self):
        op = {"operation_id":"abcdef012345678", **self.owner}
        self.feature.store.save(op)
        rows = [{"video_path":f"{i}.mkv","status":"completed"} for i in range(11)]
        self.feature.store.save_rows(op["operation_id"], "result", 0, rows[:10])
        reply = await self.feature.command({**self.owner, "args":"results abcdef012345"})
        self.assertNotIn("下一页", reply["actions"][0]["text"])
        self.feature.store.save_rows(op["operation_id"], "result", 10, rows[10:])
        reply = await self.feature.command({**self.owner, "args":"results abcdef012345"})
        self.assertNotIn("下一页", reply["actions"][0]["text"])
        button = reply["actions"][0]["data"]["keyboard"][0][0]
        self.assertEqual(button["text"], "下一页")
        next_page = button["callback_data"]
        self.assertEqual(next_page, "caption:results:abcdef012345:2")
        payload = next_page.split(":", 1)[1]
        foreign = await self.feature.callback({**self.owner, "user_id": 2, "payload": payload})
        self.assertNotIn(".mkv", str(foreign))
        result = await self.feature.callback({**self.owner, "payload": payload})
        action, = result["actions"]
        self.assertEqual(action["kind"], "edit_message")
        self.assertIn("10.mkv", action["text"])
        self.assertEqual(action["data"]["keyboard"], [[
            {"text": "上一页", "callback_data": "caption:results:abcdef012345:1"}]])
        self.assertFalse(self.host.calls)

    async def test_invalid_subcommands_do_not_search_for_task_codes(self):
        for args in ("resume", "resume not-a-token", "results abcdef012345 0", "results"):
            response = await self.feature.command({**self.owner, "args": args})
            self.assertNotIn("operation", response)
            self.assertIn("/caption", response["actions"][0]["text"])
        self.assertFalse(self.host.calls)

    async def test_skip_only_current_work_and_resume_from_result_without_repeating_success(self):
        items = [dict(path=f"/TV/A S01E{i:02}.mkv", file_id=str(i), size=80, work_id="A",
                      identity_query="A", season=1, episode=i) for i in (1, 2)]
        items.append(dict(path="/Movies/Test Work.mkv", file_id="3", size=90))
        self.host.pages = [dict(snapshot_complete=True, total=3, media=items)]
        live = {i["path"]: i for i in items}
        original = self.host.call_capability
        async def call(capability, method, data, **kwargs):
            if method == "resolve_metadata" and data["query"] == "A":
                return {"status": "confirmation_required", "resolution_id": "choice",
                        "candidates": [{"ref": "a", "title": "A"}]}
            if method == "get_file_info_batch":
                return {"value": {path: live[path] for path in data["args"][0]}}
            if method == "place_verified_subtitle":
                path = "/Movies/Test Work.chi.srt"
                live[path] = dict(file_id="s", sha1=data["content_sha1"], size=data["size_bytes"])
                return {"status": "placed", "path": path, **live[path]}
            return await original(capability, method, data, **kwargs)
        self.host.call_capability = call
        op = await self.run_command(["scan", "/"])
        await self.click_menu(op, "confirm")
        await op["task"]
        button = op["details"]["keyboard"][-1][0]
        self.assertIn("跳过", button["text"])
        self.assertIn("2 个", button["text"])
        payload = button["callback_data"].split(":", 1)[1]
        foreign = await self.feature.callback({**self.owner, "user_id": 2, "payload": payload})
        self.assertNotIn("operation", foreign)
        self.assertEqual([q.video_path for q in self.engine.queries], [items[2]["path"]])
        self.assertIn("集中确认", op["status_text"])
        await self.feature.callback({**self.owner, "payload": payload})
        await op["task"]
        self.assertEqual([q.video_path for q in self.engine.queries], [items[2]["path"]])
        self.assertEqual([row["status"] for row in op["result"]["results"]], ["completed", "skipped", "skipped"])
        self.assertNotIn(op["operation_id"][:12], op["status_text"])
        self.assertIn("用 /caption 回复这条消息，查看字幕明细", op["status_text"])
        self.assertEqual(op["details"]["caption_reply"], ["results", op["operation_id"][:12]])
        token = op["operation_id"][:12]
        reply = await self.feature.command({**self.owner, "args": ["results", token]})
        action = reply["actions"][0]
        self.assertIn("已跳过", action["text"])
        self.assertIn("已新增", action["text"])
        resume = action["data"]["keyboard"][-1][0]["callback_data"]
        self.assertEqual(resume, f"caption:resume:{token}")
        response = await self.feature.callback({**self.owner, "payload": resume.split(":", 1)[1]})
        current = self.feature.operations[response["operation"]["operation_id"]]
        await current["task"]
        self.assertEqual(current["stage"], "inventory_confirmation")
        self.assertEqual(current["inventory"]["total"], 2)
        self.assertIn("跳过 1 个", current["status_text"])
        self.assertEqual(len(self.engine.queries), 1)

    async def test_skip_language_button_expires_with_its_group(self):
        self.host.pages[0].update(total=2, media=[{"path": f"/Movies/{n}.mkv"} for n in ("A", "B")])
        self.host.resolved["subtitle_context"] = {}
        op = await self.run_command(["scan", "/Movies"])
        await self.click_menu(op, "confirm")
        await op["task"]
        payload = op["details"]["keyboard"][-1][0]["callback_data"].split(":", 1)[1]
        old_language = op["details"]["keyboard"][0][0]["callback_data"].split(":", 1)[1]
        self.assertTrue(payload.startswith("skip:"))
        await self.feature.callback({**self.owner, "payload": payload})
        await op["task"]
        self.assertEqual(op["stage"], "original_language")
        stale = await self.feature.callback({**self.owner, "payload": payload})
        self.assertNotIn("operation", stale)
        stale = await self.feature.callback({**self.owner, "payload": old_language})
        self.assertNotIn("operation", stale)
        self.assertEqual(op["inventory"]["index"], 1)
        self.assertEqual(self.feature.store.page(op["operation_id"][:12], (10, 1), 1)[0]["status"], "skipped")
        self.assertFalse(self.engine.queries)
        op["session"]["expires"] = 0
        await self.feature.message({**self.owner, "text": "1"})
        self.assertIn("用 /caption 回复这条消息，继续补字幕", op["status_text"])
        self.assertEqual(op["details"]["caption_reply"], ["resume", op["operation_id"][:12]])
        self.assertEqual([r["status"] for r in self.feature.store.page(op["operation_id"][:12], (10, 1), 1)],
                         ["skipped", "pending"])

    async def test_cancel_during_concentrated_review_keeps_original_pending_paths(self):
        rows = [dict(path=f"/Movies/{letter}.mkv", file_id=letter) for letter in "ABCD"]
        self.host.pages = [dict(snapshot_complete=True, total=4, media=rows)]
        original = self.host.call_capability
        async def resolve(capability, method, data, **kwargs):
            if method == "resolve_metadata":
                if data["query"] == "A":
                    return {**self.host.resolved, "subtitle_context": {"original_language": "und"}}
                if data["query"] == "C":
                    return {"status": "confirmation_required", "resolution_id": "C",
                            "candidates": [{"ref": "c", "title": "C"}]}
            return await original(capability, method, data, **kwargs)
        self.host.call_capability = resolve
        op = await self.run_command(["scan", "/Movies"])
        await self.click_menu(op, "confirm")
        await op["task"]
        self.assertEqual([q.video_path for q in self.engine.queries], [rows[1]["path"], rows[3]["path"]])
        self.assertEqual(op["stage"], "original_language")
        self.assertIn("还剩 2 部", op["status_text"])
        self.assertIn("/Movies/A.mkv", op["status_text"])
        await self.feature.operation_control({**self.owner, "operation_id": op["operation_id"], "action": "exit"})
        self.assertIn("已保留 2 份新字幕。", op["status_text"])
        self.assertIn("2 个视频未处理。", op["status_text"])
        self.assertEqual(op["status_text"].count("/caption"), 1)
        self.assertEqual(op["details"]["caption_reply"], ["resume", op["operation_id"][:12]])
        result = self.feature.store.result_page(op["operation_id"][:12], (10, 1), 1)
        self.assertEqual([(r["video_path"], r["status"]) for r in result["rows"]], [
            (rows[0]["path"], "pending"), (rows[2]["path"], "pending"),
            (rows[1]["path"], "completed"), (rows[3]["path"], "completed")])
        self.assertTrue(result["can_resume"])

    async def test_first_hundred_movies_only_ask_after_all_clear_ones_are_done(self):
        rows = [dict(path=f"/Movies/Movie {n}.mkv", file_id=str(n)) for n in range(1, 101)]
        self.host.pages = [dict(snapshot_complete=True, total=100, media=rows)]
        original = self.host.call_capability
        async def resolve(capability, method, data, **kwargs):
            if method == "resolve_metadata" and data["query"] == "Movie 3":
                return {"status": "confirmation_required", "resolution_id": "third",
                        "candidates": [{"ref": "third-film", "title": "Movie 3"}]}
            return await original(capability, method, data, **kwargs)
        self.host.call_capability = resolve
        op = await self.run_command(["scan", "/Movies"])
        await self.click_menu(op, "confirm")
        await op["task"]
        self.assertEqual(op["stage"], "metadata_choice")
        self.assertIn("99/100", op["status_text"])
        self.assertEqual([q.video_path for q in self.engine.queries], [r["path"] for r in rows if r["file_id"] != "3"])
        await self.feature.message({**self.owner, "text": "1"})
        await op["task"]
        self.assertEqual(self.engine.queries[-1].video_path, rows[2]["path"])
        self.assertEqual(len({q.video_path for q in self.engine.queries}), 100)
        self.assertEqual((op["result"]["added_count"], len(self.host.chunks)), (100, 100))

    async def test_expired_deferred_candidates_require_a_fresh_selection(self):
        original = self.host.call_capability
        choices = iter(("old", "new"))
        confirmed = []

        async def resolve(capability, method, data, **kwargs):
            if method == "resolve_metadata":
                key = next(choices)
                return {"status": "confirmation_required", "resolution_id": key,
                        "candidates": [{"ref": key, "title": key}]}
            if method == "confirm_metadata":
                confirmed.append((data["resolution_id"], data["candidate_ref"]))
                if data["resolution_id"] == "old":
                    return {"status": "unresolved", "reason_code": "resolution_expired"}
            return await original(capability, method, data, **kwargs)

        self.host.call_capability = resolve
        op = await self.run_command(["scan", "/Movies"])
        await self.click_menu(op, "confirm")
        await op["task"]
        first = op["details"]["keyboard"][0][0]["callback_data"].split(":", 1)[1]
        await self.feature.callback({**self.owner, "payload": first})
        await op["task"]
        self.assertIn("候选已过期", op["status_text"])
        self.assertIn("new", op["status_text"])
        stale = await self.feature.callback({**self.owner, "payload": first})
        self.assertNotIn("operation", stale)
        self.assertFalse(self.engine.queries)
        await self.feature.message({**self.owner, "text": "1"})
        await op["task"]
        self.assertEqual(confirmed, [("old", "old"), ("new", "new")])
        self.assertEqual((op["result"]["added_count"], len(self.host.chunks)), (1, 1))

    async def test_skip_entire_season_does_not_emit_search_progress(self):
        rows = [dict(path=f"/TV/Show S01E{i:02}.mkv", file_id=str(i), work_id="show", identity_query="Show",
                     season=1, episode=i) for i in range(1, 101)]
        self.host.pages = [dict(snapshot_complete=True, total=len(rows), media=rows)]
        self.host.resolved["subtitle_context"] = {"original_language": "und"}
        op = await self.run_command(["scan", "/TV"])
        await self.click_menu(op, "confirm")
        await op["task"]
        self.assertEqual(op["stage"], "original_language")
        button = op["details"]["keyboard"][-1][0]
        await self.feature.callback({**self.owner, "payload": button["callback_data"].split(":", 1)[1]})
        await op["task"]
        self.assertIn("已跳过全部 100 个视频", op["status_text"])
        self.assertIn("用 /caption 回复这条消息，继续补字幕", op["status_text"])
        self.assertEqual(op["details"]["caption_reply"], ["resume", op["operation_id"][:12]])
        self.assertFalse(any("正在补齐外挂字幕" in r["status_text"] for r in self.host.reports))
        self.assertFalse(self.engine.queries or self.host.chunks)
        self.assertEqual(len(self.feature.store.page(op["operation_id"][:12], (10, 1), 10)), 10)

    async def test_auto_unknown_language_does_not_query_providers_without_a_policy(self):
        self.host.resolved["subtitle_context"] = {"original_language": "unknown"}
        result = await self.feature.prepare_download({"media_metadata": metadata(),
            "file_tree": [{"path": "/Movie/Test Work.mkv", "file_id": "video"}],
            "subtitle_context": {"original_language": "mul"}})
        self.assertEqual(result["status"], "metadata_required")
        self.assertEqual(result["results"][0]["reason"], "original_language_unknown")
        self.assertFalse(self.engine.queries or self.host.chunks)

    async def test_query_resolves_metadata_and_places_without_video(self):
        operation = await self.run_command(["Test", "Work", "2020"])
        self.assertEqual(operation["state"], "completed")
        self.assertEqual(operation["result"]["added_count"], 1)
        self.assertEqual(self.engine.queries[0].original_language, "en")
        placement = next(c[2] for c in self.host.calls if c[1] == "place_subtitle")
        self.assertEqual(placement["video_path"], "")
        self.assertEqual(placement["language"], "chi")
        self.assertEqual(self.host.calls[0][0], "media.search")
        self.assertFalse(any(c[0] == "download.provider" for c in self.host.calls))
        self.assertIn("新增字幕 1 份", operation["status_text"])
        self.assertNotIn("音画同步", operation["status_text"])
        self.assertNotIn("/caption results", operation["status_text"])
        self.assertNotIn("已有 0 份", operation["status_text"])

    async def test_large_subtitle_transferred_in_bounded_chunks(self):
        self.engine.content = "字幕内容" * 100000
        result = await self.feature._process(metadata(), {"original_language": "en"})
        self.assertEqual(result["status"], "completed")
        self.assertTrue(all(len(chunk) <= CHUNK_BYTES for chunk in self.host.chunks))
        self.assertEqual(b"".join(self.host.chunks), self.engine.content.encode())
        self.assertGreater(len(self.host.chunks), 4)

    async def test_changed_destination_has_distinct_durable_transfer(self):
        selections, _ = await self.engine.retrieve(MediaQuery(title="Test Work", original_language="en"))
        original = selections[0]
        await self.feature._place(metadata(), original)
        self.feature.config["output_path"] = "/字幕B"
        await self.feature._place(metadata(), original)
        traditional = replace(original, quality=replace(original.quality, language="cht"))
        await self.feature._place(metadata(), traditional)
        ass = replace(traditional, document=replace(traditional.document, format="ass"))
        await self.feature._place(metadata(), ass)
        ids = [payload["transfer_id"] for _, method, payload in self.host.calls if method == "place_subtitle"]
        self.assertEqual(len(set(ids)), 4)

    async def test_corrected_standalone_naming_metadata_has_new_transfer_identity(self):
        selections, _ = await self.engine.retrieve(MediaQuery(title="Test Work", original_language="en"))
        original_metadata = metadata()
        corrected_metadata = deepcopy(original_metadata)
        corrected_metadata["identity"]["title_en"] = "Test Work Corrected"
        corrected_metadata["identity"]["year"] = 2021
        self.assertEqual(original_metadata["metadata_id"], corrected_metadata["metadata_id"])
        await self.feature._place(original_metadata, selections[0])
        await self.feature._place(corrected_metadata, selections[0])
        ids = [payload["transfer_id"] for _, method, payload in self.host.calls if method == "place_subtitle"]
        self.assertNotEqual(*ids)

    async def test_interrupted_transfer_resumes_from_first_missing_chunk(self):
        self.engine.content = "字幕内容" * 100000
        received = {}
        original_call = self.host.call_capability
        interrupted = False
        async def durable_call(capability, method, payload, **kwargs):
            nonlocal interrupted
            if method != "place_subtitle":
                return await original_call(capability, method, payload, **kwargs)
            index = payload["chunk_index"]
            received[index] = base64.b64decode(payload["chunk_base64"])
            if index == 1 and not interrupted:
                interrupted = True
                raise asyncio.CancelledError()
            missing = next((n for n in range(payload["chunk_count"]) if n not in received), None)
            if missing is None:
                return {"status": "placed", "path": "/字幕/Test Work.chi.srt"}
            return {"status": "uploading", "next_chunk_index": missing}
        self.host.call_capability = durable_call
        with self.assertRaises(asyncio.CancelledError):
            await self.feature._process(metadata(), {"original_language": "en"})
        self.assertEqual(set(received), {0, 1})
        result = await self.feature._process(metadata(), {"original_language": "en"})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(b"".join(received[n] for n in sorted(received)), self.engine.content.encode())

    async def test_invalid_resume_acknowledgment_is_rejected(self):
        self.engine.content = "字幕内容" * 100000
        for bad_index in (0, -1, True, 1000):
            async def invalid_call(*args, **kwargs):
                return {"status": "uploading", "next_chunk_index": bad_index}
            self.host.call_capability = invalid_call
            result = await self.feature._process(metadata(), {"original_language": "en"})
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["placements"][0]["reason"], "upload_unverified")

    async def test_manual_paths_are_always_processed_independently(self):
        for pair, expected in ((("1080p", "2160p"), 2), (("Theatrical", "Directors.Cut"), 2),
                               (("A", "B"), 2)):
            self.engine.queries.clear()
            self.host.calls.clear()
            result = await self.feature.prepare_download({"media_metadata":metadata(),
                "subtitle_context":{"original_language":"en"},
                "file_tree":[{"path":f"/Movie/Test.Work.2020.{label}.mkv","file_id":label,"size":1000}
                             for label in pair]})
            self.assertEqual(len(self.engine.queries), expected)
            self.assertEqual(result["added_count"], 2)
            placements = [p for _,method,p in self.host.calls if method == "place_verified_subtitle"]
            self.assertEqual([p["video_file_id"] for p in placements], list(pair))
            self.assertEqual(len({p["transfer_id"] for p in placements}), 2)

    async def test_budget_without_and_during_a_write_uses_different_rescan_rules(self):
        from unittest.mock import AsyncMock
        payload = {"media_metadata":metadata(), "subtitle_context":{"original_language":"en"},
                   "file_tree":[{"path":"/Movies/Test.Work.mkv", "file_id":"v"}]}
        retrieve = self.engine.retrieve
        self.engine.retrieve = AsyncMock(side_effect=TimeoutError)
        before = await self.feature.prepare_download(payload)
        self.assertTrue(before["incomplete"])
        self.assertFalse(before["needs_rescan"])
        self.engine.retrieve = retrieve
        self.host.call_capability = AsyncMock(side_effect=TimeoutError)
        during = await self.feature.prepare_download(payload)
        self.assertTrue(during["incomplete"] and during["needs_rescan"])

    async def test_cancelled_batch_keeps_finished_tail_and_pending_items(self):
        op = await self.run_command(["scan", "/Movies"])
        op.update(control="cancel", state="running")
        rows = [{"path":"/Movies/A.mkv"}, {"path":"/Movies/B.mkv"}]
        op["inventory"].update(groups=[rows], confirmed=True, results=[
            {"video_path":rows[0]["path"], "status":"completed", "placements":[]}])
        await self.feature.operation_control({**self.owner, "operation_id":op["operation_id"], "action":"cancel"})
        page = self.feature.store.page(op["operation_id"][:12], (10,1), 1)
        self.assertEqual([r["status"] for r in page], ["pending", "completed"])
        self.assertEqual(page[0]["video_path"], rows[1]["path"])

    async def test_automatic_result_token_is_bound_to_request_owner(self):
        from unittest.mock import AsyncMock
        self.host.call_capability = AsyncMock(return_value={"rows":[
            {"status":"failed", "video_path":"Film.mkv", "reason":"media_changed"}]})
        reply = await self.feature.command({**self.owner, "args":"results 1234567890abcdef 2"})
        self.assertIn("文件已变化或缺失，请重新扫描", reply["actions"][0]["text"])
        self.host.call_capability.assert_awaited_once_with("media.rename", "caption_results",
            {**self.owner, "page":2, "token":"1234567890abcdef"}, deadline=10)

    async def test_automatic_resume_keeps_only_verified_files_and_reports_every_exclusion(self):
        token = "1234567890abcdef"
        video = {"path": "/Movies/Test Work.mkv", "file_id": "42", "size": 100}
        changed = ["/Movies/Replaced.mkv", "/Movies/Missing.mkv"]
        page = dict(snapshot_complete=True, resume=token, total=3)
        self.host.pages = [dict(page, media=[], changed=changed[:1], next_cursor="p2"),
                           dict(page, media=[video], changed=changed[1:])]
        op = await self.run_command(["resume", token])
        self.assertEqual((op["details"]["changed"], op["details"]["total"]), (2, 1))
        self.assertFalse(self.engine.queries or self.host.chunks)
        self.assertEqual(self.feature.store.page(op["operation_id"][:12], (10, 1), 1, kind="inventory"), [video])
        await self.click_menu(op, "confirm")
        await op["task"]
        self.assertEqual([q.video_path for q in self.engine.queries], [video["path"]])
        self.assertEqual(len(self.host.chunks), 1)
        result = self.feature.store.result_page(op["operation_id"][:12], (10, 1), 1)
        self.assertEqual([r["video_path"] for r in result["rows"]], [*changed, video["path"]])
        self.assertFalse(result["can_resume"])
        self.host.pages = [dict(page, total=2, media=[], changed=changed)]
        changed_op = await self.run_command(["resume", token])
        self.assertEqual(changed_op["stage"], "media_changed")
        self.assertNotIn("keyboard", changed_op["details"])
        self.assertIn("查看字幕明细", changed_op["status_text"])
        self.assertEqual(changed_op["details"]["caption_reply"], ["results", changed_op["operation_id"][:12]])
        self.host.pages = [dict(page, media=[video], changed=[video["path"], *changed[:1]])]
        malformed = await self.run_command(["resume", token])
        self.assertEqual(malformed["details"]["reason"], "inventory_incomplete")
        self.assertEqual(len(self.host.chunks), 1)

    async def test_prepare_download_uses_confirmed_context_and_existing_receipt(self):
        self.host.placement_status = "exists"
        response = await self.feature.capability({"method": "prepare_download", "payload": {
            "metadata": {"media_metadata": metadata()}, "subtitle_context": {"original_language": "zh"},
            "file_tree": [{"path": "/Downloads/Test.mkv", "name": "Test.mkv", "is_dir": False}],
        }})
        self.assertEqual(response["added_count"], 0)
        self.assertEqual(response["existing_count"], 1)
        self.assertFalse(any(c[0] == "media.search" for c in self.host.calls))
        self.assertEqual(self.engine.queries[0].video_path, "/Downloads/Test.mkv")

    async def test_automatic_filters_duplicate_and_out_of_scope_before_lookup(self):
        payload = {"media_metadata": metadata(series=True), "file_tree": [
            {"path": f"/TV/{name}.mkv"} for name in ("S01E01.A", "S01E01.B", "S02E01", "S01E02-E03")
        ]}
        result = await self.feature.prepare_download(payload)
        self.assertEqual(result["added_count"], 0)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.engine.queries, [])
        payload["file_tree"].append({"path": "/TV/S01E04.mkv"})
        payload["subtitle_context"] = {"original_language": "en"}
        await self.feature.prepare_download(payload)
        self.assertEqual([(q.season, q.episode) for q in self.engine.queries], [(1, 4)])
        self.assertEqual([call[1] for call in self.host.calls], ["place_verified_subtitle"])

    async def test_fallback_enrichment_keeps_existing_movie_duration(self):
        await self.feature.prepare_download({"media_metadata": metadata(),
            "file_tree": [{"path": "/Movie/Test.mkv"}],
            "subtitle_context": {"expected_duration_seconds": 5600}})
        query, = self.engine.queries
        self.assertEqual((query.original_language, query.expected_duration_seconds), ("en", 5600))

    async def test_successful_enrichment_reused_only_in_same_job_and_identity(self):
        payload = {"media_metadata": metadata(), "file_tree": [{"path": "/Movie/Test.mkv"}]}
        for job in ("a", "a", "b"):
            await self.feature.prepare_download({**payload, "job_id": job})
        self.assertEqual(sum(call[0] == "media.search" for call in self.host.calls), 2)
        self.assertEqual(len(self.engine.queries), 3)

    async def test_expired_menu_does_not_block_next_command(self):
        previous = await self.menu()
        previous["session"]["expires"] = 0
        current = await self.run_command(["New"])
        self.assertNotEqual(previous["operation_id"], current["operation_id"])
        self.assertEqual(previous["state"], "cancelled")

    async def test_unknown_language_never_guessed_from_english_title(self):
        self.host.resolved["subtitle_context"] = {}
        operation = await self.run_command(["Test", "Work"])
        self.assertEqual(operation["state"], "awaiting_input")
        self.assertEqual(self.engine.queries, [])
        callback = f"language:{operation['operation_id'][:12]}:zh"
        await self.feature.callback({**self.owner, "payload": callback})
        await operation["task"]
        self.assertEqual(self.engine.queries[0].original_language, "zh")
        again = await self.feature.callback({**self.owner, "payload": callback})
        self.assertIn("失效", again["actions"][0]["text"])
        self.assertEqual(len(self.engine.queries), 1)

    async def test_ambiguous_identity_requires_owned_choice(self):
        self.host.resolved = {"status": "confirmation_required", "resolution_id": "resolved-1", "candidates": [{"ref": "tmdb:42", "title": "测试作品", "year": 2020}]}
        operation = await self.run_command(["Test", "Work"])
        self.assertEqual(operation["state"], "awaiting_input")
        choice = f"choose:{operation['operation_id'][:12]}:0"
        denied = await self.feature.callback({"chat_id": 11, "user_id": 2, "payload": choice})
        self.assertIn("失效", denied["actions"][0]["text"])
        self.host.resolved = {"status": "resolved", "media_metadata": metadata(), "subtitle_context": {"original_language": "en"}}
        await self.feature.callback({**self.owner, "payload": choice})
        await operation["task"]
        self.assertEqual(operation["state"], "completed")
        self.assertEqual(next(c[2] for c in self.host.calls if c[1] == "confirm_metadata"), {"resolution_id": "resolved-1", "candidate_ref": "tmdb:42"})

    async def test_library_consumes_all_pages_before_slow_matching(self):
        self.host.pages = [{"snapshot_complete": True, "total": 2, "media": [{"path": "/Movies/Test Work 2020.mkv", "name": "Test Work 2020.mkv"}], "next_cursor": "page2"},
                           {"snapshot_complete": True, "total": 2, "media": [{"path": "/Movies/Test Work 2020.mp4", "name": "Test Work 2020.mp4"}], "next_cursor": ""}]
        operation = await self.run_command(["scan", "/Movies"])
        self.assertEqual(operation["state"], "awaiting_input")
        self.assertFalse(self.engine.queries)
        self.assertFalse(self.host.chunks)
        await self.feature.callback({**self.owner, "payload": f"menu:{operation['operation_id'][:12]}:confirm"})
        await operation["task"]
        self.assertEqual(operation["result"]["processed_count"], 2)
        self.assertEqual([c[1] for c in self.host.calls[:2]], ["scan_library", "scan_library"])

    async def test_no_match_explains_the_reason_once_and_keeps_recovery(self):
        self.engine.report = {"status": "no_match", "source_profile": "balanced", "providers": []}
        operation = await self.run_command(["Test"])
        text = operation["status_text"]
        self.assertEqual(text.splitlines()[0], "未找到合格字幕")
        self.assertEqual(text.count("未找到"), 1)
        self.assertNotIn("0 份", text)
        self.assertIn("/caption_config", text)
        self.assertNotIn("/caption results", text)
        self.assertNotIn("--source", text)

    async def test_operational_failure_visible_and_not_reported_as_no_match(self):
        self.engine.report = {"status": "unavailable", "providers": [{"provider": "opensubtitles", "status": "auth_required"}], "rejections": []}
        operation = await self.run_command(["Test"])
        self.assertEqual(operation["state"], "failed")
        self.assertIn("需要授权", operation["status_text"])
        self.assertNotIn("未找到合格字幕", operation["status_text"])
        self.assertEqual(len(self.engine.queries), 1)

    async def test_source_retry_once_before_writing_and_only_for_transient_sources(self):
        from unittest.mock import AsyncMock, patch
        original = self.engine.retrieve
        calls = []
        async def retrieve(query, **options):
            calls.append(options)
            if len(calls) == 1:
                return [], {"status": "unavailable", "providers": [
                    {"provider": "busy", "status": "timeout"}, {"provider": "quota", "status": "rate_limited"},
                    {"provider": "private", "status": "auth_required"}]}
            return await original(query, **options)
        self.engine.retrieve = retrieve
        with patch("telepiplex_caption.service._wait_for_retry", new_callable=AsyncMock) as delay:
            op = await self.run_command(["Test"])
        delay.assert_awaited_once()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["only_sources"], {"busy"})
        self.assertLess(calls[1]["timeout_seconds"], 180)
        self.assertEqual(op["result"]["added_count"], 1)
        self.assertEqual(len(self.host.chunks), 1)
        self.assertEqual(op["result"]["retried_count"], 1)
        self.assertIn("新增字幕 1 份", op["status_text"])
        self.assertNotIn("重试", op["status_text"])
        self.assertNotIn("访问额度", op["status_text"])

    async def test_automatic_retry_stops_after_one_and_respects_remaining_budget(self):
        from unittest.mock import AsyncMock, patch
        self.engine.report = {"status": "unavailable", "providers": [{"provider": "busy", "status": "unavailable"}]}
        payload = {"media_metadata": metadata(), "subtitle_context": {"original_language": "en"},
                   "file_tree": [{"path": "/Movies/Test.mkv", "file_id": "1"}]}
        with patch("telepiplex_caption.service._wait_for_retry", new_callable=AsyncMock) as delay:
            result = await self.feature.prepare_download(payload)
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(len(self.engine.queries), 2)
            self.feature.config["automatic_timeout_seconds"] = 1
            await self.feature.prepare_download(payload)
            self.assertEqual(len(self.engine.queries), 3)
            delay.assert_awaited_once()
        self.assertFalse(self.host.chunks)

    async def test_cancel_during_retry_never_starts_another_search(self):
        from unittest.mock import patch
        waiting = asyncio.Event()
        async def delay():
            waiting.set()
            await asyncio.Future()
        self.engine.report = {"status": "unavailable", "providers": [{"provider": "busy", "status": "timeout"}]}
        with patch("telepiplex_caption.service._wait_for_retry", delay):
            reply = await self.feature.command({**self.owner, "args": ["Test"]})
            op = self.feature.operations[reply["operation"]["operation_id"]]
            await asyncio.wait_for(waiting.wait(), 2)
            await self.feature.operation_control({**self.owner, "operation_id": op["operation_id"], "action": "cancel"})
            await op["task"]
        self.assertEqual(op["state"], "cancelled")
        self.assertEqual(len(self.engine.queries), 1)
        self.assertFalse(self.host.chunks)

    async def test_configuration_is_host_owned_and_stale_buttons_cannot_write(self):
        menu = await self.feature.command({**self.owner, "command": "caption_config"})
        self.assertIn("/config", menu["actions"][0]["text"])
        self.assertEqual(menu["session"], {"state": "close"})
        for action in ("output_path","automatic","assrt","opensubtitles","subdl","subsource","github",
                       "source_profile","profile-balanced","profile-all","cancel"):
            response = await self.feature.callback({**self.owner, "payload": "config:" + action})
            self.assertEqual(response["session"], {"state": "close"})
            self.assertFalse({"config_navigation", "config_patch", "operation"} & response.keys())
        message = await self.feature.message({**self.owner, "text": "private-test-value"})
        self.assertNotIn("private-test-value", repr(message))
        self.assertFalse(self.host.calls)

    async def test_output_config_requires_absolute_safe_paths(self):
        for value in ("字幕", "/a//b", "/a/./b", "/a/../b", "/a\\b", "/a\n", "/a\x7f", None):
            with self.subTest(value=value), self.assertRaises(FeatureError):
                await self.feature.validate_config({"config": {"output_path": value}})

    async def test_profile_validation_and_status_remain_compatible(self):
        self.assertTrue((await self.feature.validate_config({"config": {}}))["valid"])
        self.assertTrue((await self.feature.validate_config({"config": {"source_profile": "all"}}))["valid"])
        with self.assertRaises(FeatureError):
            await self.feature.validate_config({"config": {"source_profile": "typo"}})
        status = await self.feature.capability({"method": "status"})
        self.assertEqual(status["source_profile"], "balanced")
        self.assertIn("providers", status)

    async def test_no_eligible_sources_is_visible_without_a_false_source_outage(self):
        self.engine.report = {"status": "no_match", "reason": "no_eligible_sources", "providers": [], "rejections": []}
        operation = await self.run_command(["Test"])
        self.assertIn("没有适用的字幕来源", operation["status_text"])
        self.assertNotIn("字幕来源暂时不可用", operation["status_text"])

    async def test_source_url_is_not_sent_to_metadata_search_and_is_retained(self):
        class DirectProvider:
            name = "subhd"
            def supports_detail_url(self, url):
                return url == "https://subhd.tv/a/Example"
        self.engine.providers = [DirectProvider()]
        seen = []
        original = self.engine.retrieve
        async def retrieve(query, *, source_url=""):
            seen.append(source_url)
            return await original(query)
        self.engine.retrieve = retrieve
        operation = await self.run_command(["Test Work 2020 --source https://subhd.tv/a/Example"])
        self.assertEqual(operation["state"], "completed")
        self.assertEqual(seen, ["https://subhd.tv/a/Example"])
        search_call = next(c for c in self.host.calls if c[0] == "media.search")
        self.assertEqual(search_call[2]["query"], "Test Work 2020")
        self.assertEqual(self.feature.store.get(operation["operation_id"])["source_url"], seen[0])

    async def test_unknown_source_url_does_not_start_operation(self):
        response = await self.feature.command({**self.owner, "command": "caption",
            "args": ["Test --source https://other.invalid/private?token=secret"]})
        self.assertNotIn("operation", response)
        self.assertNotIn("secret", str(response))

    async def test_cancel_before_write_keeps_existing_outputs(self):
        started = asyncio.Event()
        async def slow(query):
            started.set()
            await asyncio.Event().wait()
        self.engine.retrieve = slow
        result = await self.feature.command({**self.owner, "command": "caption", "args": ["Test"]})
        operation = self.feature.operations[result["operation"]["operation_id"]]
        await started.wait()
        await self.feature.operation_control({"operation_id": operation["operation_id"], "action": "cancel"})
        await operation["task"]
        self.assertEqual(operation["state"], "cancelled")
        self.assertFalse(any(c[1] in {"place_subtitle", "place_verified_subtitle"} for c in self.host.calls))

    async def test_restart_snapshot_marks_inflight_interrupted(self):
        self.feature.store.save({"operation_id": "old", **self.owner, "state": "running", "stage": "caption", "status_text": "working", "control": "cancel", "revision": 1, "details": {}})
        snapshot = await self.feature.operation_snapshot({"operation_id": "old"})
        self.assertEqual(snapshot["operation"]["state"], "interrupted")

    async def test_auto_disabled_has_no_network_or_storage_calls(self):
        self.feature.config["automatic"] = False
        result = await self.feature.capability({"method": "prepare_download", "payload": {}})
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(self.host.calls, [])

    async def test_total_gate_blocks_manual_query_without_starting_work(self):
        self.feature.config['enabled'] = False
        result = await self.feature.command({**self.owner, 'command': 'caption', 'args': ['Example']})
        self.assertNotIn('operation', result)
        self.assertEqual(self.host.calls, [])

    async def test_projected_legacy_gate_pairs_retain_actual_capability_outcome(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
        self.addCleanup(sys.path.pop, 0)
        from app.runtime.config_projection import project_feature_config
        from app.runtime.config_semantics_migration import plan_v3_migration, MigrationContext
        import json
        import yaml
        root = Path(__file__).resolve().parents[3]
        packages = {name: (yaml.safe_load((root / f'features/{name}/config.default.yaml').read_text()),
                           json.loads((root / f'features/{name}/config.schema.json').read_text()))
                    for name in ('download', 'search', 'rename', 'sync', 'caption')}
        for rename_gate, caption_gate in ((False, False), (False, True), (True, False), (True, True), (None, None)):
            for enabled in (False, True):
                with self.subTest(rename=rename_gate, caption=caption_gate, enabled=enabled):
                    document = {'config_version': 2, 'features': {
                        'rename': {} if rename_gate is None else {'caption_enabled': rename_gate},
                        'caption': {'enabled': enabled, **({} if caption_gate is None else {'automatic': caption_gate})},
                    }}
                    plan = plan_v3_migration(document, context=MigrationContext(builtin=packages))
                    self.assertFalse(plan.blockers)
                    outcomes = []
                    for source in (document, plan.after):
                        self.feature.config = project_feature_config('caption', packages['caption'][0], document=source, contract=None)
                        result = await self.feature.capability({'method': 'prepare_download', 'payload': {}})
                        rename = project_feature_config('rename', packages['rename'][0], document=source, contract=None)
                        outcomes.append(rename.get('caption_enabled', True) and result['status'] == 'metadata_required')
                    self.assertEqual(outcomes, [enabled and rename_gate is not False and caption_gate is not False] * 2)
        self.assertEqual(self.host.calls, [])

    async def test_automatic_metadata_recovery_consumes_the_same_total_budget(self):
        self.feature.config["automatic_timeout_seconds"] = 0.1
        self.feature.engine = CaptionEngine({}, providers=[])
        cancelled = asyncio.Event()
        async def slow_resolve(query):
            try:
                await asyncio.sleep(1)
            finally:
                cancelled.set()
        self.feature._resolve = slow_resolve
        result = await asyncio.wait_for(self.feature.prepare_download({"media_metadata": metadata(),
            "file_tree": [{"path": "/Movie/Test Work 2020.mkv", "name": "Test Work 2020.mkv", "is_dir": False}]}), 0.2)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result["status"], "metadata_required")
        self.assertFalse(self.host.chunks)

    async def test_automatic_retrieval_reserves_time_for_rename_placement(self):
        captured = []
        original = self.engine.retrieve
        async def retrieve(query, **kwargs):
            captured.append(kwargs["timeout_seconds"])
            return await original(query, **kwargs)
        self.engine.retrieve = retrieve
        self.feature.config.update(automatic_timeout_seconds=100, retrieval_timeout_seconds=180)
        result = await self.feature.prepare_download({"media_metadata": metadata(),
            "subtitle_context": {"original_language": "en"},
            "file_tree": [{"path": "/Movie/Test Work 2020.mkv", "name": "Test Work 2020.mkv", "is_dir": False}]})
        self.assertEqual(result["added_count"], 1)
        self.assertTrue(0 < captured[0] <= 80)

    async def menu(self):
        operation = await self.run_command([])
        self.assertEqual(operation['stage'], 'inventory_root_selection')
        return operation

    async def click_menu(self, operation, action):
        return await self.feature.callback({**self.owner, 'payload': f"menu:{operation['operation_id'][:12]}:{action}"})

    async def test_caption_entry_is_an_owned_directory_panel(self):
        operation = await self.menu()
        self.assertEqual(operation['state'], 'awaiting_input')
        self.assertEqual(operation['control'], 'exit')
        buttons = [b for row in operation['details']['keyboard'] for b in row]
        self.assertEqual([b['text'] for b in buttons], ['电影', '输入其他目录', '单独查找字幕'])
        self.assertEqual(self.host.calls, [('media.rename', 'scan_library', {})])
        response = await self.feature.command({**self.owner, 'command': 'caption'})
        self.assertEqual(response['operation']['operation_id'], operation['operation_id'])
        self.assertEqual(response['session']['state'], 'open')
        self.assertEqual(response['actions'], [])
        self.assertEqual(len(self.feature.operations), 1)

    async def test_all_directory_pages_are_reachable_with_host_keyboard_limit(self):
        original = self.host.call_capability
        async def many_roots(capability, method, payload, **kwargs):
            if method == 'scan_library' and not payload.get('root_path'):
                return {'roots': [{'name': f'目录{i}', 'path': f'/Root{i}'} for i in range(19)]}
            return await original(capability, method, payload, **kwargs)
        self.host.call_capability = many_roots
        operation = await self.menu()
        for page in (0, 1, 2):
            if page:
                await self.click_menu(operation, f'page-{page}')
            rows = operation['details']['keyboard']
            self.assertLessEqual(len(rows), 10)
            self.assertIn(f'目录{page * 8}', str(rows))
        await self.click_menu(operation, 'root-18')
        await operation['task']
        self.assertEqual(operation['stage'], 'inventory_confirmation')
        self.assertEqual(operation['input'], '/Root18')
        self.assertFalse(self.host.chunks)

    async def test_menu_query_and_back_keep_one_operation(self):
        operation = await self.menu()
        identity = operation['operation_id']
        await self.click_menu(operation, 'query')
        self.assertEqual(operation['stage'], 'query_input')
        await self.click_menu(operation, 'back')
        self.assertEqual(operation['stage'], 'inventory_root_selection')
        await self.click_menu(operation, 'query')
        response = await self.feature.message({**self.owner, 'text': 'Test Work 2020'})
        self.assertEqual(response['operation']['operation_id'], identity)
        await operation['task']
        self.assertEqual(operation['state'], 'completed')
        self.assertEqual(len(self.feature.operations), 1)
        self.assertEqual(operation['result']['added_count'], 1)

    async def test_custom_path_validation_retains_back_and_confirmation(self):
        operation = await self.menu()
        await self.click_menu(operation, 'path')
        invalid = await self.feature.message({**self.owner, 'text': '../private'})
        self.assertEqual(invalid['operation']['state'], 'awaiting_input')
        self.assertIn('keyboard', invalid['operation']['details'])
        await self.feature.message({**self.owner, 'text': 'Movies'})
        await operation['task']
        self.assertEqual(operation['input'], '/Movies')
        self.assertEqual(operation['stage'], 'inventory_confirmation')
        self.assertFalse(self.engine.queries)
        await self.click_menu(operation, 'back')
        self.assertNotIn('inventory', operation)
        self.assertEqual(operation['stage'], 'inventory_root_selection')

    async def test_confirm_double_click_only_processes_batch_once(self):
        operation = await self.run_command(['scan', '/Movies'])
        await self.click_menu(operation, 'confirm')
        task = operation['task']
        await self.click_menu(operation, 'confirm')
        self.assertIs(operation['task'], task)
        await task
        self.assertEqual(len(self.engine.queries), 1)
        self.assertEqual(len(self.host.chunks), 1)

    async def test_scan_collects_choices_in_order_and_rejects_previous_group_button(self):
        self.host.pages[0]['media'].append({'path': '/Movies/Second.mkv', 'name': 'Second.mkv'})
        self.host.pages[0]['total'] = 2
        self.host.resolved = {'status': 'confirmation_required', 'resolution_id': 'choice-1',
                              'candidates': [{'ref': 'tmdb:42', 'title': '测试作品', 'original_title': 'Test Work',
                                              'year': 2020, 'countries': ['美国'], 'media_type': 'movie'}]}
        operation = await self.run_command(['scan', '/Movies'])
        await self.click_menu(operation, 'confirm')
        await operation['task']
        self.assertEqual(operation['stage'], 'metadata_choice')
        self.assertIn('/Movies/Test Work 2020.mkv', operation['status_text'])
        self.assertIn('2020｜美国｜电影', operation['status_text'])
        self.assertEqual(operation['inventory']['index'], 0)
        first = operation["details"]["keyboard"][0][0]["callback_data"].split(":", 1)[1]
        self.assertEqual(sum(c[1] == 'resolve_metadata' for c in self.host.calls), 2)
        self.assertFalse(self.host.chunks)
        self.host.resolved = {'status': 'resolved', 'media_metadata': metadata(), 'subtitle_context': {'original_language': 'en'}}
        wrong = await self.feature.message({**self.owner, 'text': '9'})
        self.assertEqual(wrong['operation']['state'], 'awaiting_input')
        response = await self.feature.message({**self.owner, 'text': '1'})
        self.assertEqual(response['session']['state'], 'open')
        await operation['task']
        self.assertEqual(operation['stage'], 'metadata_choice')
        self.assertIn('/Movies/Second.mkv', operation['status_text'])
        stale = await self.feature.callback({**self.owner, "payload": first})
        self.assertNotIn("operation", stale)
        self.assertEqual(len(self.engine.queries), 1)
        await self.feature.message({**self.owner, 'text': '1'})
        await operation['task']
        self.assertEqual(operation['state'], 'completed')
        self.assertEqual(operation['result']['processed_count'], 2)
        self.assertEqual([q.video_path for q in self.engine.queries], ['/Movies/Test Work 2020.mkv', '/Movies/Second.mkv'])
        self.assertEqual(sum(c[1] == 'confirm_metadata' for c in self.host.calls), 2)
        self.assertEqual(sum(c[1] == 'resolve_metadata' for c in self.host.calls), 2)
        self.assertNotIn('inventory', self.feature.store.get(operation['operation_id']))

    async def test_scan_confirms_one_work_across_pages_then_checks_24_episodes(self):
        rows = [dict(work_id="a", identity_query="Test Work 2020", file_id=str(n),
                     path=f"/TV/S01E{n:02}.mkv", name=f"S01E{n:02}.mkv", season=1, episode=n)
                for n in range(1, 25)]
        self.host.pages = [dict(snapshot_complete=True, media=rows[:12], total=24, next_cursor="page2"),
                           dict(snapshot_complete=True, media=rows[12:], total=24, next_cursor="")]
        self.host.resolved = {"status": "confirmation_required", "resolution_id": "r",
                              "candidates": [{"ref": "a", "title": "Test Work", "media_type": "series"}]}
        operation = await self.run_command(["scan", "/TV"])
        self.assertEqual([c[1] for c in self.host.calls], ["scan_library", "scan_library"])
        await self.click_menu(operation, "confirm")
        await operation["task"]
        self.assertEqual(operation["stage"], "metadata_choice")
        self.host.resolved = dict(status="resolved", media_metadata=metadata(series=True), subtitle_context={},
                                  matched_episodes=[[1, n] for n in range(1, 25)])
        await self.feature.message({**self.owner, "text": "1"})
        await operation["task"]
        self.assertEqual(operation["stage"], "original_language")
        self.assertFalse(self.engine.queries)
        await self.feature.callback({**self.owner, "payload": f"language:{operation['operation_id'][:12]}:en"})
        await operation["task"]
        searches = [c for c in self.host.calls if c[0] == "media.search"]
        self.assertEqual([c[1] for c in searches], ["resolve_metadata", "confirm_metadata"])
        self.assertEqual(len(searches[0][2]["probe"]["observed_episodes"]), 24)
        self.assertEqual([q.episode for q in self.engine.queries], list(range(1, 25)))
        self.assertEqual([c[2]["video_file_id"] for c in self.host.calls if c[1] == "place_verified_subtitle"],
                         [str(n) for n in range(1, 25)])
        self.assertEqual(operation["result"]["added_count"], 24)

    async def test_scan_checks_existing_content_and_excludes_unconfirmed_coordinates(self):
        from test_quality import make_srt
        data = {"s1": make_srt(bilingual=True).content, "s2": b"broken", "s3": b"changed"}
        rows = []
        for n in range(1, 5):
            path = f"/TV/Test Work.S01E{n:02}"
            row = dict(work_id="a", identity_query="Test Work", file_id=str(n),
                       name=path.split("/")[-1]+".mkv", path=path+".mkv", season=1, episode=n)
            if n <= 3:
                body = data[f"s{n}"]
                row["sidecars"] = [dict(file_id=f"s{n}", path=path+".chi.srt", size=len(body),
                                        sha1=hashlib.sha1(body).hexdigest() if n != 3 else "f"*40)]
            rows.append(row)
        self.host.pages = [dict(snapshot_complete=True, media=rows, total=4)]
        self.host.resolved = dict(status="resolved", media_metadata=metadata(series=True),
                                  subtitle_context={"original_language": "en"}, matched_episodes=[[1,1],[1,2],[1,3]])
        original = self.host.call_capability
        async def read(capability, method, payload, **kwargs):
            if method == "read_subtitle_chunk":
                return {"value": dict(chunk_index=0, transfer_id="t",
                                      chunk_base64=base64.b64encode(data[payload["file_id"]]).decode())}
            return await original(capability, method, payload, **kwargs)
        self.host.call_capability = read
        operation = await self.run_command(["scan", "/TV"])
        await self.click_menu(operation, "confirm")
        await operation["task"]
        result = operation["result"]
        self.assertEqual([q.episode for q in self.engine.queries], [2])
        self.assertEqual((result["existing_count"], result["added_count"], result["unmatched_count"]), (1, 1, 2))
        self.assertEqual([r["reason"] for r in result["results"][2:]], ["subtitle_read_failed", "episode_not_confirmed"])
        self.assertEqual(len(self.host.chunks), 1)

    async def test_historical_cleanup_requires_explicit_matching_confirmation(self):
        from unittest.mock import AsyncMock
        operation = await self.run_command(["scan", "/Movies"])
        token = operation["operation_id"][:12]
        item = {"path":"/Movies/Test.chi.srt", "file_id":"sub1", "size":12, "sha1":"1"*40}
        self.feature.store.save_rows(operation["operation_id"], "cleanup", 0, [item])
        preview = await self.feature.command(dict(self.owner, args=["cleanup", token, "1"]))
        code = preview["actions"][0]["text"].split()[-1]
        removal = dict(self.owner, args=["remove", code])
        await self.feature.command(dict(removal, user_id=999))
        self.host.call_capability = AsyncMock(return_value={"value":True})
        await self.feature.command(removal)
        await self.feature.command(removal)
        self.host.call_capability.assert_awaited_once_with("storage.provider", "remove_reviewed_subtitle", item, deadline=60)

    async def test_scan_total_mismatch_does_not_start_a_partial_batch(self):
        self.host.pages[0]["total"] = 2
        operation = await self.run_command(["scan", "/Movies"])
        self.assertEqual(operation["details"]["reason"], "inventory_incomplete")
        self.assertFalse(self.engine.queries)

    async def test_scan_missing_language_waits_before_write_then_resumes(self):
        self.host.resolved['subtitle_context'] = {}
        operation = await self.run_command(['scan', '/Movies'])
        await self.click_menu(operation, 'confirm')
        await operation['task']
        self.assertEqual(operation['stage'], 'original_language')
        self.assertFalse(self.engine.queries)
        await self.feature.callback({**self.owner, 'payload': f"language:{operation['operation_id'][:12]}:zh"})
        await operation['task']
        self.assertEqual(operation['state'], 'completed')
        self.assertEqual(self.engine.queries[0].original_language, 'zh')
        self.assertEqual(self.engine.queries[0].video_path, '/Movies/Test Work 2020.mkv')

    async def test_exit_before_confirm_writes_nothing_and_absorbs_host_revision(self):
        operation = await self.run_command(['scan', '/Movies'])
        response = await self.feature.operation_control({'operation_id': operation['operation_id'], 'action': 'exit', 'revision': 100})
        self.assertEqual(response['operation']['revision'], 101)
        self.assertEqual(response['session']['state'], 'close')
        self.assertEqual(operation['state'], 'cancelled')
        self.assertEqual(operation['status_text'], '已退出。')
        self.assertEqual(operation['details'], {})
        self.assertNotIn('inventory', operation)
        stale = await self.click_menu(operation, 'confirm')
        self.assertNotIn('operation', stale)
        self.assertFalse(self.engine.queries)
        self.assertFalse(self.host.chunks)

    async def test_cancel_late_inventory_response_cannot_resurrect_menu(self):
        entered = asyncio.Event()
        original = self.host.call_capability
        async def slow(capability, method, payload, **kwargs):
            if method == 'scan_library':
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return {'snapshot_complete': True, 'media': self.host.pages[0]['media']}
            return await original(capability, method, payload, **kwargs)
        self.host.call_capability = slow
        result = await self.feature.command({**self.owner, 'command': 'caption', 'args': ['scan', '/Movies']})
        operation = self.feature.operations[result['operation']['operation_id']]
        await entered.wait()
        await self.feature.operation_control({'operation_id': operation['operation_id'], 'action': 'cancel', 'revision': 40})
        await operation['task']
        self.assertEqual(operation['state'], 'cancelled')
        self.assertEqual(operation['revision'], 41)
        self.assertNotIn('inventory', operation)
        self.assertFalse(self.engine.queries)

    async def test_stale_or_foreign_controls_do_not_cancel_selection(self):
        operation = await self.menu()
        with self.assertRaises(FeatureError) as caught:
            await self.feature.operation_control({'operation_id': operation['operation_id'], 'action': 'cancel'})
        self.assertEqual(caught.exception.code, 'stale_control')
        with self.assertRaises(FeatureError):
            await self.feature.operation_control({'operation_id': operation['operation_id'], 'action': 'exit', 'chat_id': 99, 'user_id': 2})
        foreign = await self.feature.callback({'chat_id': 99, 'user_id': 2, 'payload': f"menu:{operation['operation_id'][:12]}:root-0"})
        self.assertNotIn('operation', foreign)
        self.assertEqual(operation['stage'], 'inventory_root_selection')
        self.assertFalse(operation['cancel_event'].is_set())

    async def test_expired_selection_closes_owned_operation(self):
        operation = await self.menu()
        operation['session']['expires'] = 0
        result = await self.click_menu(operation, 'query')
        self.assertEqual(result['operation']['state'], 'cancelled')
        self.assertEqual(result['session']['state'], 'close')
        self.assertEqual(operation['details'], {})

    async def test_old_candidate_feedback_does_not_close_new_menu(self):
        self.host.resolved = {'status': 'confirmation_required', 'resolution_id': 'choice-1',
                              'candidates': [{'ref': 'tmdb:42', 'title': 'Test'}]}
        old = await self.run_command(['Test'])
        await self.feature.operation_control({'operation_id': old['operation_id'], 'action': 'exit'})
        current = await self.menu()
        stale = await self.feature.callback({**self.owner, 'payload': f"choose:{old['operation_id'][:12]}:0"})
        self.assertNotIn('session', stale)
        self.assertEqual(current['state'], 'awaiting_input')

    async def test_empty_scan_can_return_without_search_or_write(self):
        self.host.pages = [{'snapshot_complete': True, 'media': [], 'next_cursor': ''}]
        operation = await self.run_command(['scan', '/Empty'])
        self.assertEqual(operation['status_text'], '/Empty\n没有视频，请换个目录。')
        self.assertNotIn(':confirm', str(operation['details']))
        await self.click_menu(operation, 'back')
        await operation['task']
        self.assertEqual(operation['stage'], 'inventory_root_selection')
        self.assertFalse(self.engine.queries)
        self.assertFalse(self.host.chunks)

    async def test_incomplete_inventory_never_reaches_confirmation_or_writes(self):
        self.host.pages = [{'snapshot_complete': False, 'media': [{'path': '/Movies/Test.mkv'}]}]
        operation = await self.run_command(['scan', '/Movies'])
        self.assertEqual(operation['state'], 'failed')
        self.assertEqual(operation['details']['reason'], 'inventory_incomplete')
        self.assertFalse(self.engine.queries)
        self.assertFalse(self.host.chunks)

    async def test_incomplete_last_page_leaves_no_partial_inventory(self):
        self.host.pages = [
            dict(snapshot_complete=True, total=3, media=[{"path": "/Movies/A.mkv"}], next_cursor="p2"),
            dict(snapshot_complete=True, total=3, media=[{"path": "/Movies/B.mkv"}]),
        ]
        op = await self.run_command(["scan", "/Movies"])
        self.assertEqual(op["details"]["reason"], "inventory_incomplete")
        self.assertFalse(self.feature.store.page(op["operation_id"][:12], (10, 1), 1, kind="inventory"))
        self.assertFalse(self.engine.queries or self.host.chunks)

    async def test_inventory_commit_size_is_independent_of_transport_pages(self):
        from unittest.mock import patch
        rows = [dict(path=f"/Movies/{i}.mkv", file_id=str(i)) for i in range(2051)]
        self.host.pages = [dict(snapshot_complete=True, total=len(rows), media=rows[i:i+100],
                                next_cursor=str(i+100) if i+100 < len(rows) else "")
                           for i in range(0, len(rows), 100)]
        store = self.feature.store
        with patch.object(store, "save_rows", wraps=store.save_rows) as save:
            op = await self.run_command(["scan", "/Movies"])
        self.assertEqual(op["stage"], "inventory_confirmation")
        self.assertEqual([(c.args[2], len(c.args[3])) for c in save.call_args_list if c.args[1] == "inventory"],
                         [(0, 1000), (1000, 1000), (2000, 51)])
        token = op["operation_id"][:12]
        self.assertEqual(store.page(token, (10, 1), 1, limit=len(rows), kind="inventory"), rows)
        self.assertIsNone(store.resume(token, (10, 1)))
        self.assertFalse(self.engine.queries or self.host.chunks)

    async def test_scan_whitespace_shortcut_keeps_directory_semantics(self):
        operation = await self.run_command('scan\t/Movies')
        self.assertEqual(operation['stage'], 'inventory_confirmation')
        self.assertEqual(operation['input'], '/Movies')
        self.assertFalse(self.engine.queries)

    async def test_root_paths_follow_rename_leading_slash_normalization(self):
        original = self.host.call_capability
        async def relative_root(capability, method, payload, **kwargs):
            if method == 'scan_library' and not payload.get('root_path'):
                return {'roots': [{'name': '电影', 'path': 'Movies/'}]}
            return await original(capability, method, payload, **kwargs)
        self.host.call_capability = relative_root
        operation = await self.menu()
        await self.click_menu(operation, 'root-0')
        await operation['task']
        self.assertEqual(operation['input'], '/Movies')
        self.assertEqual(operation['stage'], 'inventory_confirmation')


def test_late_failure_is_paged_durably_for_owner(tmp_path):
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    host = SimpleNamespace(report_operation=AsyncMock(return_value={"accepted": True}))
    feature = CaptionFeature(config={}, host=host, providers=[], state_path=tmp_path)
    rows = [{"status": "completed", "placements": [{"status":"exists"}],
             "video_path": f"/Movies/{i}.mkv"} for i in range(1000)]
    rows.append({"status": "failed", "placements": [{"status":"failed", "reason":"target_conflict"}],
                 "video_path":"/Movies/1001.mkv"})
    op = {"operation_id": "abcdef0123456", "state":"running", "revision":1, "chat_id":1, "user_id":2,
          "cancel_event":asyncio.Event()}
    asyncio.run(feature._finish(op, feature._batch_result(rows)))
    assert "已有同名字幕，未覆盖" in op["status_text"]
    assert op["result"]["results"] == [rows[-1], *rows[:49]]
    assert op["result"]["results_truncated"]
    assert feature.store.page("abcdef012345", (1,2), 1)[0]["video_path"] == "/Movies/1001.mkv"
    assert len(feature.store.page("abcdef012345", (1,2), 101)) == 1
    assert feature.store.page("abcdef012345", (1,3), 1) == []


def test_batch_summary_keeps_status_priority_and_first_five_unique_sources():
    failures = [
        {"status": "unavailable", "search": {"reason": "timeout"}},
        {"status": "metadata_required"},
        {"status": "failed", "placements": [{"status": "failed", "reason": "target_conflict", "provider": "error"}]},
    ]
    assert CaptionFeature._batch_result(failures[:1])["status"] == "unavailable"
    assert CaptionFeature._batch_result(failures[:2])["status"] == "metadata_required"
    assert CaptionFeature._batch_result(failures)["status"] == "failed"
    assert [row["reason"] for row in failures] == ["timeout", "metadata_required", "target_conflict"]
    ok = [{"status": "completed", "placements": [
        {"status": "placed", "provider": name, "source_page": str(i)},
        {"status": "exists", "provider": name, "source_page": "duplicate"},
    ]} for i, name in enumerate(("one", "two", "assrt", "four", "five", "six"))]
    result = CaptionFeature._batch_result(ok + failures)
    assert (result["status"], result["processed_count"], result["unmatched_count"]) == ("partial", 9, 3)
    assert (result["added_count"], result["existing_count"]) == (6, 6)
    assert [r["source_page"] for r in result["attribution"]] == ["0", "1", "2", "3", "4"]
    assert result["attribution"][2]["text"] == "字幕服务由 assrt.net 提供"
    assert CaptionFeature._batch_result(ok, incomplete=True)["status"] == "partial"
    assert CaptionFeature._batch_result([])["status"] == "no_match"

def test_fast_101_file_batch_merges_progress_but_reports_failure(tmp_path):
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    host = SimpleNamespace(report_operation=AsyncMock(return_value={"accepted": True}))
    feature = CaptionFeature(config={}, host=host, providers=[], state_path=tmp_path)
    items = [{"path": f"/Movies/{i}.mkv"} for i in range(101)]
    async def process(*args, item, **kwargs):
        if item == items[7]:
            raise FeatureError("media_changed", "changed")
        return {"status": "completed", "placements": [{"status": "exists"}], "video_path": item["path"]}
    feature._process = process
    op = {"operation_id":"abcdef0123456", "state":"running", "revision":1, "chat_id":1, "user_id":2,
          "cancel_event":asyncio.Event(), "inventory":{"group":0, "index":0, "total":101,
                                                     "groups":[items], "results":[]}}
    asyncio.run(feature._run_scan_batch(op, resolved={"status":"resolved", "media_metadata":{}, "subtitle_context":{"original_language":"en"}}))
    updates = [call.args[0] for call in host.report_operation.call_args_list]
    assert len(updates) <= 9
    assert any(u["details"].get("processed") == 8 for u in updates)
    assert updates[-1]["state"] == "completed"
    assert op["result"]["processed_count"] == 101
