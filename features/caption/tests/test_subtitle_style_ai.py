"""Use a loopback endpoint to exercise the subtitle classification protocol."""

from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from telepiplex_caption.subtitle_style.ai import ClassificationError, classify


REPORT = {
    "source_sha256": "a" * 64,
    "source_path": "/private/subtitles/source.ass",
    "events": [
        {"id": 1, "text": r"旁白{\fs36}画面", "style": "Default", "start": "0:00:01.00"},
        {"id": 2, "text": r"原句\NEnglish", "style": "Default", "start": "0:00:02.00", "end": "0:00:04.00"},
        {"id": 3, "text": "下句", "style": "Default", "start": "0:00:04.00"},
    ],
    "candidates": [
        {"event_ids": [2], "roles": ["dialogue_bilingual"]},
        {"event_ids": [3], "roles": ["dialogue_zh", "note_zh"]},
    ],
}
FIRST = {
    "event_ids": [2],
    "role": "dialogue_bilingual",
    "evidence": "两行分别是对白及译文",
    "language_boundary": 1,
}


def completion(*decisions, finish_reason="stop"):
    return {
        "choices": [{
            "message": {"content": json.dumps({"decisions": list(decisions)}, ensure_ascii=False)},
            "finish_reason": finish_reason,
        }],
    }


@contextmanager
def endpoint(*replies):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            requests.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(size))))
            status, reply = replies[len(requests) - 1]
            body = json.dumps(reply, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


def test_cls_sends_selected_context_then_accepts_a_bounded_proposal():
    with endpoint((200, completion(FIRST)), (200, completion())) as (root, requests):
        result = classify(REPORT, base_url=root, model="local-test", api_key="test-token", batch_size=1)
    assert result == [FIRST]
    assert len(requests) == 2
    path, token, request = requests[0]
    assert path == "/v1/chat/completions"
    assert token == "Bearer test-token"
    assert request["model"] == "local-test"
    assert request["messages"][0]["role"] == "system"
    supplied = json.loads(request["messages"][1]["content"])
    assert supplied["candidates"] == [{"event_ids": [2], "roles": ["dialogue_bilingual"]}]
    assert [event["id"] for event in supplied["events"]] == [1, 2, 3]
    assert supplied["events"][0]["text"] == "旁白画面"
    assert "/private/subtitles" not in json.dumps(request)
    assert REPORT["events"][1]["text"] == r"原句\NEnglish"


@pytest.mark.parametrize(
    "proposal",
    [
        {**FIRST, "event_ids": [True]},
        {**FIRST, "event_ids": [987]},
        {**FIRST, "role": "delete"},
        {**FIRST, "language_boundary": 2},
        {**FIRST, "language_boundary": True},
        {**FIRST, "evidence": "  "},
        {**FIRST, "replacement": "不同文字"},
    ],
)
def test_cls_rejects_invented_or_out_of_scope_proposals(proposal):
    with endpoint((200, completion(proposal))) as (root, _):
        with pytest.raises(ClassificationError):
            classify(REPORT, base_url=f"{root}/chat/completions", model="local-test")


def test_cls_rejects_overlapping_proposals():
    with endpoint((200, completion(FIRST, FIRST))) as (root, _):
        with pytest.raises(ClassificationError):
            classify(REPORT, base_url=root, model="local-test")


def test_cls_rejects_complete_looking_json_after_a_partial_completion():
    with endpoint((200, completion(FIRST, finish_reason="length"))) as (root, _):
        with pytest.raises(ClassificationError):
            classify(REPORT, base_url=root, model="local-test")


def test_cls_errors_exclude_provider_body_credentials_or_source_text():
    with endpoint((401, {"error": "secret provider trace from remote"})) as (root, _):
        with pytest.raises(ClassificationError) as error:
            classify(REPORT, base_url=root, model="local-test", api_key="example-key")
    assert "401" in str(error.value)
    assert "secret provider trace" not in str(error.value)
    assert "example-key" not in str(error.value)


def test_cls_accepts_only_the_source_boundaries_from_the_candidate():
    report = {
        **REPORT,
        "events": [{**row, "text": r"一句\N中文续行\NEnglish"} if row["id"] == 2 else row for row in REPORT["events"]],
        "candidates": [{**REPORT["candidates"][0], "language_boundaries": [2]}],
    }
    with endpoint((200, completion(FIRST))) as (root, _):
        with pytest.raises(ClassificationError, match="boundary"):
            classify(report, base_url=root, model="local-test")
    approved = {**FIRST, "language_boundary": 2}
    with endpoint((200, completion(approved))) as (root, _):
        assert classify(report, base_url=root, model="local-test") == [approved]


def test_cls_does_not_forward_redirected_requests():
    with endpoint((302, {"error": "redirect"})) as (root, requests):
        with pytest.raises(ClassificationError, match="302"):
            classify(REPORT, base_url=root, model="local-test", api_key="local-token")
    assert len(requests) == 1


def test_cls_single_bilingual_proposal_requires_a_boundary():
    decision = {key: value for key, value in FIRST.items() if key != "language_boundary"}
    with endpoint((200, completion(decision))) as (root, _):
        with pytest.raises(ClassificationError, match="boundary"):
            classify(REPORT, base_url=root, model="local-test")


def test_cls_uses_temporal_neighbors_when_ass_lines_are_out_of_order():
    anchor = REPORT["events"][1]
    report = {
        **REPORT,
        "events": [
            {"id": 1, "text": "很晚的台词", "start": "1:15:00.00"},
            {**anchor, "start": "0:05:00.09"},
            {"id": 3, "text": "很早的台词", "start": "0:00:01.00"},
            {"id": 4, "text": "后一句", "start": "0:05:00.10"},
            {"id": 5, "text": "前一句", "start": "0:04:59.99"},
            {"id": 6, "text": "无有效时间", "start": "0:05:90.00"},
        ],
        "candidates": [REPORT["candidates"][0]],
    }
    with endpoint((200, completion(FIRST))) as (root, requests):
        assert classify(report, base_url=root, model="local-test") == [FIRST]
    payload = json.loads(requests[0][2]["messages"][1]["content"])
    assert [event["id"] for event in payload["events"]] == [5, 2, 4]
