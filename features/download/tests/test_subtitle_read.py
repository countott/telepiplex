import asyncio
import base64
import hashlib
from unittest.mock import MagicMock, Mock, call

import pytest
import requests

from telepiplex_download.client import Open115Client
from telepiplex_download.observability import _safe_facts
from telepiplex_download.subtitle_read import CHUNK_BYTES, SubtitleReader
from telepiplex_plugin_sdk import FeatureError


@pytest.fixture
def transfer(monkeypatch):
    content = b"x" * CHUNK_BYTES + b"end"
    digest = hashlib.sha1(content).hexdigest()
    first = {"path": "/release/File.中文字幕.ass", "file_id": "12", "sha1": digest,
             "size": len(content), "chunk_index": 0}
    info = {"file_id": "12", "file_name": "File.中文字幕.ass", "pick_code": "sample",
            "size_byte": len(content), "sha1": digest.upper(), "file_category": "1"}
    entry = {"file_name": info["file_name"], "file_size": len(content), "sha1": digest,
             "pick_code": "sample", "url": {"url": "https://storage.115cdn.net/file?sign=private"}}
    auth, pacer = Mock(), Mock()
    pacer.acquire.return_value = 0.0
    client = Open115Client({"access_token": "secret_token"}, session=auth, pacer=pacer)
    client._file_cache[first["path"]] = {"file_id": "stale"}
    lookup, signed = Mock(status_code=200), Mock(status_code=200)
    lookup.json.return_value = {"state": True, "data": [info]}
    signed.json.return_value = {"state": True, "data": {"12": entry}}
    auth.request.side_effect = [lookup, signed]
    cdn, response = MagicMock(), MagicMock(status_code=200, headers={})
    monkeypatch.setattr(requests, "Session", lambda: cdn)
    cdn.__enter__.return_value = cdn
    cdn.get.return_value.__enter__.return_value = response
    response.iter_content.return_value = [content[:500], content[500:]]
    return SubtitleReader(client), first, info, entry, content, cdn, response


def test_read_once_without_forwarding_api_credentials_and_expire_on_completion(transfer):
    reader, first, info, entry, content, cdn, response = transfer

    async def exercise():
        part = await reader.read(first)
        last = {"transfer_id": part["transfer_id"], "chunk_index": 1}
        for bad in [{**last, "transfer_id": "invalid"}, {**last, "chunk_index": 2}]:
            with pytest.raises(FeatureError):
                await reader.read(bad)
        end = await reader.read(last)
        assert base64.b64decode(part["chunk_base64"]) + base64.b64decode(end["chunk_base64"]) == content
        assert not reader._transfers
        with pytest.raises(FeatureError):
            await reader.read(last)

    asyncio.run(exercise())
    lookup, signed = reader.client.session.request.call_args_list
    assert lookup.args[0] == "POST" and lookup.args[1].endswith("/open/folder/get_info")
    assert lookup.kwargs["data"] == {"path": first["path"]}
    assert signed.args[0] == "POST" and signed.args[1].endswith("/open/ufile/downurl")
    assert signed.kwargs["data"] == {"pick_code": info["pick_code"]}
    assert signed.kwargs["headers"]["Authorization"] == "Bearer secret_token"
    assert cdn.trust_env is False
    cdn.get.assert_called_once()
    assert cdn.get.call_args.args == (entry["url"]["url"],)
    kwargs = cdn.get.call_args.kwargs
    assert kwargs["headers"] == {"User-Agent": signed.kwargs["headers"]["User-Agent"], "Accept-Encoding": "identity"}
    assert kwargs["stream"] and not kwargs["allow_redirects"] and 0 < kwargs["timeout"] <= 25
    assert reader.client._pacer.acquire.call_args_list == [call("storage.read")] * 3
    for operation in ("subtitle_download_url", "read_subtitle"):
        assert _safe_facts({"operation": operation, **entry, **first}) == {"operation": operation}


@pytest.mark.parametrize("patch", [
    {"path": "File.ass"}, {"path": "/a/../File.ass"}, {"path": "/file.mkv"},
    {"path": "//server/file.ass"}, {"path": "/file.srt/"}, {"path": "/a\\x.ass"},
    {"size": -1}, {"size": True}, {"size": 8 * 1024**2 + 1},
    {"file_id": ""}, {"sha1": "abc"}, {"chunk_index": False}, {"chunk_index": -1},
])
def test_reject_invalid_snapshot_without_cloud_io(transfer, patch):
    reader, first, *_ = transfer
    with pytest.raises(FeatureError):
        asyncio.run(reader.read({**first, **patch}))
    reader.client.session.request.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"file_id": "21"}, {"file_category": "0"}, {"size_byte": 0}, {"sha1": "a" * 40},
    {"file_name": "another.srt"}, {"pick_code": ""}, {"pick_code": "two,files"},
])
def test_recheck_fresh_identity_before_signing(transfer, patch):
    reader, first, info, _, _, cdn, _ = transfer
    reader.client._file_cache[first["path"]] = info.copy()
    info.update(patch)
    with pytest.raises(FeatureError):
        asyncio.run(reader.read(first))
    assert reader.client.session.request.call_count == 1
    cdn.get.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"pick_code": "different"}, {"file_name": "different.ass"}, {"sha1": "a" * 40}, {"file_size": 42},
    *[{"url": {"url": url}} for url in (
        "http://cdn.115.com/a", "https://127.0.0.1/a", "https://cdn.115.com.evil.test/a",
        "https://user@cdn.115.com/a", "https://cdn.115.com:9999/a", "https://evil.test\\@cdn.115.com/",
    )],
])
def test_reject_untrusted_signed_result_before_get(transfer, patch):
    reader, first, _, entry, _, cdn, _ = transfer
    entry.update(patch)
    with pytest.raises(FeatureError):
        asyncio.run(reader.read(first))
    cdn.get.assert_not_called()


@pytest.mark.parametrize("fault", ["redirect", "short", "excess", "digest", "compressed", "timeout", "partial"])
def test_never_release_unverified_bytes_or_url(transfer, fault):
    reader, first, _, entry, data, cdn, response = transfer
    if fault == "redirect":
        response.status_code = 302
    elif fault == "short":
        response.iter_content.return_value = [data[:-1]]
    elif fault == "excess":
        response.iter_content.return_value = [data, b"!"]
    elif fault == "digest":
        response.iter_content.return_value = [b"y" * len(data)]
    elif fault == "compressed":
        response.headers["Content-Encoding"] = "gzip"
    elif fault == "timeout":
        cdn.get.side_effect = requests.Timeout(entry["url"]["url"])
    elif fault == "partial":
        response.headers["Content-Range"] = "bytes 0-50/8000000"
    with pytest.raises(FeatureError) as caught:
        asyncio.run(reader.read(first))
    assert caught.value.code == "subtitle_read_failed"
    assert "private" not in str(caught.value) and not reader._transfers

def test_interleaved_transfers_have_independent_cursors(transfer):
    reader, first, _, _, body, *_ = transfer
    reader.client.read_subtitle = Mock(side_effect=[body, body[:-3] + b"two"])

    async def exercise():
        a = await reader.read(first)
        b = await reader.read({**first, "file_id": "13"})
        for part, end in [(a, b"end"), (b, b"two")]:
            last = await reader.read({"transfer_id": part["transfer_id"], "chunk_index": 1})
            assert base64.b64decode(last["chunk_base64"]) == end
        assert not reader._transfers

    asyncio.run(exercise())
