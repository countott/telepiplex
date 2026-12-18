import asyncio
import base64
import hashlib
from unittest.mock import AsyncMock, Mock

import pytest

from telepiplex_caption.service import CaptionFeature, CHUNK_BYTES
from telepiplex_plugin_sdk import FeatureError
from test_quality import make_ass, make_srt
from test_service import metadata


def movie(name="Test.Work.2020.mkv", file_id="10"):
    return {"path": "/release/" + name, "file_id": file_id, "size": 10**9}


def sidecar(data, name="Test.Work.2020.srt", file_id="20"):
    return {"path": "/release/" + name, "file_id": file_id, "size": len(data),
            "sha1": hashlib.sha1(data).hexdigest().upper()}


def inspect(tmp_path, files, data=b"", *, settings=None, fail=False, **payload):
    async def storage(capability, method, request, **kwargs):
        assert capability == "storage.provider" and method == "read_subtitle_chunk"
        if fail:
            raise TimeoutError("secret-url")
        index = request["chunk_index"]
        chunk = data[index * CHUNK_BYTES:(index + 1) * CHUNK_BYTES]
        return {"value": {"chunk_index": index, "transfer_id": "abc",
                          "chunk_base64": base64.b64encode(chunk).decode("ascii")}}

    host = Mock(call_capability=AsyncMock(side_effect=storage))
    engine = Mock(retrieve=AsyncMock())
    feature = CaptionFeature(config=settings or {}, host=host, state_path=tmp_path, engine=engine)
    result = asyncio.run(feature.capability({"method": "inspect_bundled", "payload": {
        "file_tree": files, "subtitle_context": {"original_language": "en"}, **payload,
    }}))
    engine.retrieve.assert_not_called()
    assert "chunk_base64" not in str(result) and "normalized_text" not in str(result)
    assert "secret-url" not in str(result) and "dialogue fixture" not in str(result)
    return result["results"], host.call_capability.await_count


@pytest.mark.parametrize("document,name,status,language", [
    (make_srt(bilingual=True, encoding="gb18030"), "Test.Work.2020.cht.srt", "eligible", "chi"),
    (make_ass(bilingual=True, split_layers=True), "Subs/Test.Work.2020[简英双语].ASS", "eligible", "chi"),
    (make_ass(bilingual=True), "Test.Work.2020.ssa", "eligible", "chi"),
    (make_srt(), "Test.Work.2020.CHS&ENG.srt", "eligible", "chi"),
    (make_srt(bilingual=True, traditional=True), "Test.Work.2020.zh-Hans.en.srt", "eligible", "cht"),
])
def test_content_overrides_filename_and_never_triggers_external_search(tmp_path, document, name, status, language):
    data = document.content
    rows, calls = inspect(tmp_path, [movie(), sidecar(data, name)], data, media_metadata=metadata(),
                          settings={"automatic": False})
    row, = rows
    assert calls == 1 and row["status"] == status, row
    assert row["language"] == language and not row["timing_verified"]
    assert row["video_id"] == "10" and row["sha1"] == hashlib.sha1(data).hexdigest()


@pytest.mark.parametrize("original,reads,best,reviews", [
    ("en", ["1"], "1", []),
    ("ja", ["1", "2", "3"], "2", ["1", "3"]),
])
def test_inventory_can_stop_at_top_english_preference_but_still_collects_all_reviews(original, reads, best, reviews):
    from telepiplex_caption.bundled import existing_subtitle
    from telepiplex_caption.metadata import make_query

    bodies = {"1": make_ass(bilingual=True).content, "2": make_srt().content, "3": make_srt(bilingual=True).content}
    candidates = [sidecar(bodies[key], f"Test.Work.2020.{suffix}", key)
                  for key, suffix in (("1", "cht.ass"), ("2", "chi.srt"), ("3", "cht.srt"))]
    accessed = []
    async def read(capability, method, request, **kwargs):
        accessed.append(request["file_id"])
        return {"value": {"chunk_index": 0, "transfer_id": "t",
                          "chunk_base64": base64.b64encode(bodies[request["file_id"]]).decode()}}
    review = []
    query = make_query(metadata(), {"original_language": original}, movie())
    result = asyncio.run(existing_subtitle(Mock(call_capability=read), candidates, query, review=review))
    assert result["file_id"] == best
    assert accessed == reads
    assert [item["file_id"] for item in review] == reviews


def test_only_unique_in_scope_episodes_are_read(tmp_path):
    data = make_ass(bilingual=True).content
    files = [
        movie("Test.Work.S01E01.1080p.WEB-DL.mkv"),
        movie("Test.Work.S01E02.720p.mkv", "11"), movie("Test.Work.S01E02.1080p.mkv", "12"),
        movie("Test.Work.S02E01.mkv", "13"), movie("Test.Work.S01E03-E04.mkv", "14"),
        movie("Extras/Test.Work.S01E05.mkv", "15"),
        sidecar(data, "字幕/Test.Work.S01E01.chs&eng.ass"),
        sidecar(data, "Another.Show.S01E01.ass", "21"),
        sidecar(data, "Test.Work.S01E02.ass", "22"),
        sidecar(data, "Test.Work.S02E01.ass", "23"),
        sidecar(data, "Test.Work.S01E03-E04.ass", "24"),
        sidecar(data, "Extras/Test.Work.S01E05.ass", "25"),
        sidecar(data, "Other/Test.Work.S01E01.ass", "26"),
    ]
    rows, calls = inspect(tmp_path, files, data, media_metadata=metadata(series=True))
    assert calls == 1, rows
    assert rows[0]["status"] == "eligible" and rows[0]["video_id"] == "10"
    assert all(row["status"] == "unresolved" for row in rows[1:])
    assert rows[2]["reasons"] == ["ambiguous_video"]
    assert rows[3]["reasons"] == ["episode_outside_scope"]


@pytest.mark.parametrize("patch", [
    {"size": 0}, {"size": True}, {"size": 8 * 1024**2 + 1}, {"sha1": ""}, {"sha1": "z" * 40},
    {"path": "/release/Test.Work.2020.sup"}, {"path": "/release/Test.Work.2020.vtt"},
    {"path": "/release/Test.Work.2020.signs.srt"},
])
def test_unsupported_or_unverifiable_never_fetches(tmp_path, patch):
    rows, calls = inspect(tmp_path, [movie(), {**sidecar(b"sample"), **patch}])
    assert rows[0]["status"] == "unresolved" and calls == 0


@pytest.mark.parametrize("patch", [
    {"path": "/release/../Test.Work.2020.srt"}, {"file_id": "10"}, {"name": "other.srt"},
    {"path": "relative.srt"}, {"is_dir": "0"},
])
def test_invalid_snapshot_is_rejected_before_read(tmp_path, patch):
    with pytest.raises(FeatureError, match="download"):
        inspect(tmp_path, [movie(), {**sidecar(b"sample"), **patch}])


@pytest.mark.parametrize("data,fail", [(b"<html>broken</html>", False), (b"bad", True), (b"bad", False)])
def test_invalid_content_transport_and_digest_fail_closed(tmp_path, data, fail):
    sub = sidecar(data if data != b"bad" else b"xxx")
    rows, calls = inspect(tmp_path, [movie(), sub], data, fail=fail)
    assert calls == 1 and rows[0]["status"] == "unresolved" and rows[0]["reasons"]


def test_runtime_checks_and_disabled_feature(tmp_path):
    data = make_srt(bilingual=True).content
    files = [movie(), sidecar(data)]
    rows, calls = inspect(tmp_path, files, data, media_metadata=metadata(),
                          subtitle_context={"expected_duration_seconds": 7200})
    assert calls == 1 and rows[0]["status"] == "unresolved"
    assert "likely_partial_subtitle" in rows[0]["reasons"]
    assert inspect(tmp_path, files, data, settings={"enabled": False}) == ([], 0)
    rows, calls = inspect(tmp_path, files, data, media_metadata={"confirmed": False})
    assert calls == 0 and rows[0]["status"] == "unresolved"


def test_unidentified_package_still_checks_duration_without_edition_gate(tmp_path):
    data = make_srt(bilingual=True).content
    video = {**movie(file_id="video-1"), "duration_seconds": 7200}
    rows, calls = inspect(tmp_path, [video, sidecar(data)], data)
    assert calls == 1 and rows[0]["status"] == "unresolved"
    assert "likely_partial_subtitle" in rows[0]["reasons"]
    rows, calls = inspect(tmp_path, [movie("Test.Work.2020.1080p.Extended.mkv"), sidecar(data)], data)
    assert calls == 1 and rows[0]["status"] == "eligible"


def test_bad_sidecar_does_not_prevent_inspection_of_a_sibling(tmp_path):
    data = make_srt(bilingual=True).content
    files = [movie(), sidecar(b"partial"), sidecar(data, "Test.Work.2020.chs.srt", "subtitle-2")]
    rows, calls = inspect(tmp_path, files, data)
    assert calls == 2
    assert [row["status"] for row in rows] == ["unresolved", "eligible"]
    assert rows[0]["reasons"] == ["subtitle_read_failed"]


@pytest.mark.parametrize("videos,expected", [
    ([movie("Test.Work.S01E01.1080p.mkv")], "eligible"),
    ([movie("Another.Work.S01E01.mkv")], "unresolved"),
    ([movie("Test.Work.S01E01.mkv"), movie("Test.Work.S01E01.720p.mkv", "11")], "unresolved"),
    ([movie("Test.Work.S01E02.mkv")], "unresolved"),
])
def test_bare_coordinate_requires_one_verified_episode(tmp_path, videos, expected):
    data = make_srt(bilingual=True).content
    rows, calls = inspect(tmp_path, [*videos, sidecar(data, "Subs/S01E01.cht.srt")],
                          data, media_metadata=metadata(series=True))
    assert rows[0]["status"] == expected, rows
    assert calls == int(expected == "eligible")

@pytest.mark.parametrize("language,bilingual,expected", [
    ("ja", False, "eligible"), ("zh", True, "not_eligible"), ("ja", True, "not_eligible"),
    ("en", True, "eligible"), ("", False, "unresolved"),
])
def test_language_policy_includes_flv_and_variant(tmp_path, language, bilingual, expected):
    data = make_srt(bilingual=bilingual).content
    rows, calls = inspect(tmp_path, [movie("Test.Work.2020.flv"), sidecar(data, "Subs/Test.Work.2020.variant-02.chi.srt")],
                          data, media_metadata=metadata(), subtitle_context={"original_language": language})
    assert calls == 1 and rows[0]["status"] == expected
