from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from telepiplex_plugin_sdk import FeatureError
from telepiplex_download.jobs import DownloadJobStore
from telepiplex_download.service import DownloadFeature
from tests.test_feature_runtime import FakeClient, FakeHost, FakeRuntime, media_metadata_v2


class DownloadRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.jobs = DownloadJobStore(Path(directory.name) / "jobs.db")
        self.host = FakeHost()
        self.client = FakeClient()
        self.start_feature()

    def start_feature(self):
        self.feature = DownloadFeature(config={}, client=self.client, host=self.host, jobs=self.jobs)
        self.runtime = FakeRuntime()
        self.feature.bind_runtime(self.runtime)

    async def run_job(self):
        await self.feature.download_capability({
            "method": "submit",
            "payload": {"link": "magnet:?xt=urn:btih:" + "a" * 40, "selected_path": "/Downloads",
                        "media_metadata": media_metadata_v2(), "subtitle_context": {"original_language": "ja"},
                        "chat_id": 10, "user_id": 1, "operation_id": "op", "operation_revision": 7},
            "context": {"idempotency_key": "job"},
        })
        await self.runtime.tasks.pop("job")

    async def test_restore_before_seal_replays_exact_report_and_never_repeats_download(self):
        seal = self.host.seal_operation_segment
        self.host.seal_operation_segment = AsyncMock(side_effect=FeatureError("host_unavailable", "offline"))
        with patch("telepiplex_download.service.asyncio.sleep", new_callable=AsyncMock):
            await self.run_job()
        self.assertEqual(self.host.seal_operation_segment.await_count, 3)
        self.assertEqual(self.host.events, [])
        self.assertEqual(self.jobs.get("job")["state"], "downloaded")
        self.assertEqual(self.jobs.get("job")["error"], "host_unavailable")
        self.assertEqual(len(self.host.notifications), 1)
        self.assertIn("已下载", self.host.notifications[0][1])
        report = self.host.reports[-1]
        self.assertEqual(report["stage"], "downloaded")
        self.host.seal_operation_segment = seal
        self.start_feature()
        self.assertEqual((await self.feature.operation_snapshot({"operation_id": "op"}))["operations"], [report])
        await self.runtime.tasks.pop("job")
        self.assertEqual([item for item in self.host.reports if item["stage"] == "downloaded"], [report, report])
        self.assertEqual(self.jobs.get("job")["state"], "completed")
        self.assertEqual(len(self.client.added), 1)
        self.assertEqual(len(self.host.events), 1)
        self.assertEqual(self.host.events[0][1]["operation_revision"], report["revision"] + 1)
        self.assertNotIn("download_completion_report", self.host.events[0][1])
        self.assertEqual(self.host.events[0][1]["subtitle_context"], {"original_language": "ja"})
        self.assertEqual(self.host.events[0][1]["media_metadata"], media_metadata_v2())

    async def test_lost_report_response_reuses_revision_and_never_repeats_sealed_stage(self):
        original = self.host.report_operation
        lost = set()

        async def lose_first(report):
            response = await original(report)
            if report["stage"] in {"downloaded", "handoff_rename"} - lost:
                lost.add(report["stage"])
                raise FeatureError("deadline_exceeded", "lost")
            return response

        self.host.report_operation = lose_first
        with patch("telepiplex_download.service.asyncio.sleep", new_callable=AsyncMock):
            await self.run_job()
        self.assertEqual(self.jobs.get("job")["state"], "completed")
        for stage in ("downloaded", "handoff_rename"):
            reports = [r for r in self.host.reports if r["stage"] == stage]
            self.assertEqual(len(reports), 2)
            self.assertEqual(reports[0], reports[1])
        self.assertEqual(self.host.timeline.count(("segment_sealed", "download", "op")), 1)
        self.assertTrue(self.feature.operations["op"]["handoff_completed"])
        self.assertEqual(self.host.notifications, [])

    async def test_wrong_report_revision_never_seals_or_publishes(self):
        original = self.host.report_operation

        async def conflicting(report):
            response = await original(report)
            if report["stage"] == "downloaded":
                response["revision"] += 1
            return response

        self.host.report_operation = conflicting
        await self.run_job()
        self.assertEqual(self.host.events, [])
        self.assertNotIn(("segment_sealed", "download", "op"), self.host.timeline)
        self.assertEqual(self.jobs.get("job")["error"], "handoff_response_conflict")
        self.assertEqual(len(self.host.notifications), 1)

    async def test_cancellation_during_publish_backoff_never_retries_or_reopens(self):
        self.host.publish_event = AsyncMock(side_effect=FeatureError("host_unavailable", "offline"))

        async def cancel(_):
            await self.feature.operation_control({"operation_id": "op", "action": "cancel"})

        with patch("telepiplex_download.service.asyncio.sleep", side_effect=cancel):
            await self.run_job()
        self.assertEqual(self.jobs.get("job")["state"], "cancelled")
        self.assertEqual(self.host.publish_event.await_count, 1)
        self.assertEqual(self.host.notifications, [])

    async def test_targeted_snapshot_only_accesses_requested_operation(self):
        class NoScan(dict):
            def items(self):
                raise AssertionError("unexpected full scan")

            def values(self):
                raise AssertionError("unexpected full scan")

        self.feature.operations = NoScan(op={"operation_id": "op", "state": "running"})
        self.assertEqual((await self.feature.operation_snapshot({"operation_id": "op"}))["operations"][0]["operation_id"], "op")
        self.assertEqual(await self.feature.operation_snapshot({"operation_id": "missing"}), {"operations": []})
        self.feature.operations["op"]["state"] = "completed"
        self.assertEqual(await self.feature.operation_snapshot({"operation_id": "op"}), {"operations": []})

    async def test_job_updates_skip_readbacks_and_startup_loads_pending_in_one_query(self):
        self.jobs.create_or_get("extra", {})
        with patch.object(self.jobs, "get", wraps=self.jobs.get) as get:
            self.jobs.update("extra", "downloaded", result={"job_id": "extra"})
            pending = self.jobs.resumable()
            get.assert_not_called()
        self.assertEqual(pending[0]["result"], {"job_id": "extra"})
        with patch.object(self.jobs, "update", wraps=self.jobs.update) as update:
            await self.run_job()
        self.assertEqual([call.args[1] for call in update.call_args_list],
                         ["running", "downloaded", "downloaded", "downloaded", "completed"])
        self.assertEqual(self.jobs.get("job")["result"]["completion_event_id"], "event-1")
