import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telepiplex_caption.subtitle_style import cli


RULESET = {"rules_version": "test-rules", "template_sha256": "a" * 64}


class SubtitleStyleCliTest(unittest.TestCase):
    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = cli.main(list(map(str, args)))
        return result, stdout.getvalue(), stderr.getvalue()

    def test_render_rejects_decisions_from_a_different_source(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "Movie.ass"
            source.write_bytes(b"source")
            decisions = root / "decisions.json"
            decisions.write_text(json.dumps({"source_sha256": "0" * 64, "decisions": []}))
            output = root / "preview.ass"

            result, _, stderr = self.invoke("render", source, "--decisions", decisions, "--output", output)

            self.assertEqual(result, 2)
            self.assertIn("source hash", stderr)
            self.assertEqual(source.read_bytes(), b"source")
            self.assertFalse(output.exists())

    def test_ai_proposals_are_auditable_and_dont_write_subtitle(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "Movie.ass"
            source.write_bytes(b"source")
            digest = hashlib.sha256(b"source").hexdigest()
            decision = {"event_ids": [20], "role": "dialogue_zh", "evidence": "ordinary dialogue"}
            with patch.object(cli, "inspect_ass", return_value={"source_sha256": digest, "candidates": [{}], **RULESET}), \
                 patch.object(cli, "classify", return_value=[decision]):
                result, stdout, _ = self.invoke(
                    "propose", source, "--base-url", "https://example.invalid/v1", "--model", "test",
                )

            self.assertEqual(result, 0)
            self.assertEqual(json.loads(stdout)["source_sha256"], digest)
            self.assertEqual(json.loads(stdout)["decisions"], [decision])
            self.assertEqual(json.loads(stdout)["template_sha256"], RULESET["template_sha256"])
            self.assertEqual(source.read_bytes(), b"source")

    def test_batch_outputs_only_the_reviewed_subtitle_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "library" / "Movie.chi.ass"
            source.parent.mkdir()
            source.write_bytes(b"source")
            approvals = root / "decisions"
            approvals.mkdir()
            (approvals / "Movie.chi.ass.json").write_text(json.dumps({
                "source_sha256": hashlib.sha256(b"source").hexdigest(),
                "decisions": [{"event_ids": [20], "role": "dialogue_zh", "evidence": "reviewed"}],
                **RULESET,
            }))
            output = root / "out"
            with patch.object(cli, "process_ass", return_value=(b"transformed", {
                "status": "changed", "changes": [{"event_ids": [20]}], **RULESET,
            })):
                result, stdout, _ = self.invoke(
                    "batch", source.parent, "--decisions-dir", approvals, "--output-dir", output,
                )

            self.assertEqual(result, 0)
            self.assertEqual(json.loads(stdout)["files"][0]["status"], "changed")
            self.assertEqual((output / "Movie.chi.ass").read_bytes(), b"transformed")
            self.assertEqual(source.read_bytes(), b"source")
