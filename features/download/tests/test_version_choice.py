import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_feature_runtime as fixtures
from telepiplex_download.jobs import DownloadJobStore
from telepiplex_download.versions import version_groups
from telepiplex_download.cleanup import plan_download_cleanup, DownloadCleanupError


def nodes(names):
    return [dict(name=name, relative_path=name, path="/Downloads/Release/"+name, size=200*1024**2,
                 file_id=str(i+1), sha1=str(i+1)*40, is_dir=False) for i, name in enumerate(names)]


class VersionChoiceTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.DownloadFeatureTest.asyncSetUp
    asyncTearDown = fixtures.DownloadFeatureTest.asyncTearDown

    def test_conservative_groups(self):
        def groups(*names):
            tree = nodes(names)
            return version_groups(tree, plan_download_cleanup(tree, minimum_video_size_bytes=0), {}, "Movie.2024")
        self.assertFalse(groups("Movie.mkv", "Extras/Clip.mkv", "Trailer.mkv"))
        self.assertFalse(groups("Show.S01E01.mkv", "Show.S01E02.mkv"))
        self.assertEqual(len(groups("Show.S01E01.720p.mkv", "Show.S01E01.1080p.mkv", "Show.S01E02.mkv")), 1)
        for a,b in (("A", "B"), ("Movie.1080p", "Movie.2160p"),
                    ("Movie.2024.Directors.Cut", "Movie.2024.Theatrical")):
            self.assertEqual(len(groups(a+".mkv", b+".mkv")), 1)
        for a,b in (("Movie", "Other"), ("Movie.2023", "Movie.2024"), ("Movie.CD1", "Movie.CD2"),
                    ("Show.S01E01", "Other.S01E01")):
            with self.assertRaises(DownloadCleanupError):
                groups(a+".mkv", b+".mkv")

    async def run_choice(self, action):
        with tempfile.TemporaryDirectory() as root:
            self.feature.jobs = DownloadJobStore(Path(root)/"download.db")
            tree = nodes(["Movie.CutA.mkv", "Movie.CutB.mkv", "Movie.CutA.chi.srt", "ad.txt"])
            self.client.get_file_tree = lambda path: [n.copy() for n in tree if n["path"] not in self.client.deleted_files]
            def remove(path, **kwargs):
                self.client.deleted_files.append(path)
                return True
            self.client.delete_single_file = remove
            await self.feature.download_capability({"method":"submit", "payload":{
                "link":"magnet:?xt=urn:btih:"+"a"*40, "selected_path":"/Downloads",
                "operation_id":"choose", "chat_id":10, "user_id":1}, "context":{"idempotency_key":"job"}})
            async def answer():
                while not any(r["stage"] == "version_choice" for r in self.host.reports):
                    await asyncio.sleep(0.001)
                self.assertFalse(self.client.deleted_files)
                card = self.host.reports[-1]
                self.assertIn("Movie.CutA", card["status_text"])
                token = card["details"]["keyboard"][1][0]["callback_data"].split(":",1)[1]
                self.assertTrue((await self.feature.callback({"chat_id":10,"user_id":2,"payload":token}))["actions"])
                if action == "cancel":
                    await self.feature.operation_control({"operation_id":"choose","action":"cancel"})
                elif action != "timeout":
                    if action == "changed":
                        tree[0]["sha1"] = "c"*40
                    request = {"chat_id":10,"user_id":1,"payload":token}
                    self.assertFalse((await self.feature.callback(request))["actions"])
                    self.assertTrue((await self.feature.callback(request))["actions"])
            with patch("telepiplex_download.service.SESSION_TTL_SECONDS", 0.05 if action=="timeout" else 5):
                await asyncio.wait_for(asyncio.gather(self.runtime.tasks.pop("job"), answer()), 3)
            if action == "keep":
                self.assertEqual(set(self.client.deleted_files), {tree[0]["path"], tree[3]["path"]})
                self.assertEqual(self.host.events[0][1]["file_tree"][0]["file_id"], "2")
                self.assertTrue(self.host.events[0][1]["file_tree"][1]["subtitle_hold"])
                with sqlite3.connect(self.feature.jobs.path) as db:
                    self.assertIn("kept_id", db.execute("SELECT decisions FROM version_choices").fetchone()[0])
            else:
                self.assertFalse(self.client.deleted_files)
                self.assertEqual(self.host.reports[-1]["state"], "failed" if action=="changed" else "cancelled")

    async def test_confirm(self):
        await self.run_choice("keep")

    async def test_changed(self):
        await self.run_choice("changed")

    async def test_cancel(self):
        await self.run_choice("cancel")

    async def test_timeout(self):
        await self.run_choice("timeout")
