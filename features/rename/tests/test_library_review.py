import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id

from telepiplex_rename.service import RenameFeature
from tests.test_feature_processor import movie_contract_v2, series_contract_v2


def feature_for(contract, directories):
    roots = [{"kind": contract["placement"]["category_kind"], "path": "/Library"}]

    async def storage(capability, method, payload, **options):
        assert capability == "storage.provider"
        if method == "get_file_info":
            assert payload["kwargs"] == {"fresh": True}
            path = payload["args"][0]
            return {"value": {"file_id": path, "file_category": "0"} if path in directories else None}
        if method == "get_file_list":
            request = payload["args"][0]
            children = directories[request["cid"]]
            start = request["offset"]
            return {"value": {"count": len(children), "list": children[start:start+2], "offset": start}}
        assert method == "supports_video_replacement"
        return {"value": True}

    host = SimpleNamespace(call_capability=AsyncMock(side_effect=storage))
    feature = RenameFeature(config={"category_folder": roots}, host=host)
    return feature, {
        "method": "preview_library", "context": {"caller_plugin_id": "search"},
        "payload": {"media_metadata": contract, "operation_id": "op", "job_id": "choice", "selected_path": "/Library"},
    }


def video(name, key):
    return {"file_id": key, "fn": name, "fs": 1000, "sha": "A"*40, "fc": "1"}


def test_preview_follows_naming_year_extension_and_release_and_ignores_sidecars():
    contract = movie_contract_v2()
    contract["identity"]["title_zh"] = "中文电影 English Movie"
    directory = "/Library/中文电影 (2024) ⋯ English Movie"
    dirs = {directory: [video("English Movie.chi.srt", "s"), video("Other.mkv", "x"),
                        video("English Movie.MP4", "main")]}
    feature, request = feature_for(contract, dirs)
    found = asyncio.run(feature.rename_capability(request))
    assert found["count"] == 1
    assert found["examples"] == [{"name": "English Movie.MP4", "size": 1000}]
    assert found["root"] == directory
    for key in ("operation_id", "job_id"):
        request["payload"][key] += "2"
        assert asyncio.run(feature.rename_capability(request))["signature"] != found["signature"]
        request["payload"][key] = request["payload"][key][:-1]
    dirs[directory][-1]["sha"] = "b" * 40
    assert asyncio.run(feature.rename_capability(request))["signature"] != found["signature"]
    contract["identity"]["year"] = 2023
    assert asyncio.run(feature.rename_capability(request))["count"] == 0


@pytest.mark.parametrize("scope, expected", [
    ({"kind": "episode", "season_number": 1, "episode_number": 100}, ["S01E100"]),
    ({"kind": "season", "season_number": 1, "episode_number": None}, ["S01E01", "S01E03", "S01E100"]),
    ({"kind": "episode_range", "season_number": 1, "episode_start": 1, "episode_end": 2}, ["S01E01"]),
    ({"kind": "whole_series", "season_number": None, "episode_number": None},
     ["S01E01", "S01E03", "S01E100", "S02E01"]),
])
def test_only_selected_episodes_with_romaji_and_canonical_season(scope, expected):
    contract = series_contract_v2()
    contract["identity"].update(naming_title="No Game No Life", naming_title_kind="romaji")
    contract["scope"] = scope
    contract["metadata_id"] = build_media_metadata_v2_id(contract)
    directory = "/Library/游戏人生 (2014) ⋯ No Game No Life"
    dirs = {
        directory: [{"fn": f"No Game No Life Season {s:02}", "fid": f"{directory}/No Game No Life Season {s:02}",
                     "fc": "0"} for s in (0, 1, 2)],
        directory+"/No Game No Life Season 01": [
            video(f"No Game No Life {e}.mkv", e) for e in ("S01E01", "S01E03", "S01E100", "S02E04", "S01E01.preview")],
        directory+"/No Game No Life Season 02": [video("No Game No Life S02E01.mp4", "s2")],
    }
    feature, request = feature_for(contract, dirs)
    found = asyncio.run(feature.rename_capability(request))
    assert found["count"] == len(expected)
    assert [item["name"].split()[-1].split(".")[0] for item in found["examples"]] == expected[:3]
    reads = [call.args[2]["args"][0] for call in feature.host.call_capability.await_args_list
             if call.args[1] == "get_file_info"]
    assert not any("Season 00" in p for p in reads)
    if scope["kind"] != "whole_series":
        assert reads == [directory + "/No Game No Life Season 01"]
    else:
        assert reads == [directory]


def test_ambiguous_or_incomplete_library_never_authorizes_replacement():
    directory = "/Library/中文电影 (2024) ⋯ English Movie"
    nodes = [video("English Movie.mkv", "first"), video("English Movie.mp4", "second")]
    feature, request = feature_for(movie_contract_v2(), {directory: nodes})
    result = asyncio.run(feature.rename_capability(request))
    assert result["status"] == "ambiguous" and "signature" not in result
    nodes[1]["file_id"] = "first"
    assert asyncio.run(feature.rename_capability(request)) == {"status": "unchecked", "root": directory}
    request["context"]["caller_plugin_id"] = "other"
    with pytest.raises(FeatureError) as error:
        asyncio.run(feature.rename_capability(request))
    assert error.value.code == "method_not_allowed"
