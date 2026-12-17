"""The upload refresh may verify existing files but cannot expand a job."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_files import video_role, scoped_episode
from telepiplex_rename.processor import plan_movie_targets
from telepiplex_rename.service import RenameFeature
from telepiplex_rename.subtitles import frozen_caption_tree
from tests.test_feature_processor import series_contract_v2


def node(name, fid):
    return dict(file_id=fid, name=name.split("/")[-1], relative_path=name,
                path="/downloads/"+name, is_dir=False, sha1="a"*40, size=2048)


def test_changed_uncovered_sibling_and_unrequested_newcomer():
    before = [node(f"Series.S01E0{i}.mkv",str(i)) for i in (1,2)]
    track = node("Series.S01E01.chi.srt","track")
    after = deepcopy(before)+[track,node("Series.S01E03.mkv","new"),node("Other.cht.srt","other")]
    placed = {track["path"]: (before[0], {})}
    assert frozen_caption_tree(before,after,placed) == before+[track]
    for change in ({"file_id":"replaced"},{"sha1":"b"*40},{"size":99}):
        with pytest.raises(FeatureError, match="变化"):
            frozen_caption_tree(before,[after[0],dict(after[1],**change),*after[2:]],placed)


@pytest.mark.parametrize("name",["Other.Movie.2023.mkv","Other.Movie.2020.mkv","Test.Work.2023.mkv"])
def test_unique_video_does_not_override_movie_conflicts(name):
    event = SimpleNamespace(final_path="/downloads")
    assert not plan_movie_targets(event,{"english_title":"Test Work","year":2020},[node(name,"1")])


def test_role_and_season_are_directory_aware():
    assert [video_role(p) for p in ("Extras/S01E01.mkv","Movie.preview.mkv","样片/1.mkv",
        "Behind the Scenes/1.mkv","S01-NCOP.mkv","Trailer Park.2020.mkv")] == [
        "extra","trailer","sample","extra","opening","main"]
    assert scoped_episode("Show/Season 01/01.mkv") == (1,1)
    assert scoped_episode("Show/Season 01/01.chi.srt",subtitle=True) == (1,1)
    assert scoped_episode("Show/Season 01/S02E01.mkv") == (None,None)
    assert scoped_episode("Show/01.mkv") == (None,None)


def test_deferred_track_rechecked_on_existing_metadata_without_repeat_search():
    video = node("Show.S01E01.mkv","v")
    sidecar = dict(node("Subs/S01E01.chi.srt","s"),subtitle_review=True)
    inspected = {"status":"inspected","policy_version":2,"results":[dict(
        status="eligible",subtitle_id="s",video_id="v",language="chi",bilingual=True,
        size=2048,sha1="a"*40,reasons=[],format="srt")]}
    host = SimpleNamespace(call_capability=AsyncMock(return_value=inspected))
    feature = RenameFeature(config={},host=host)
    event = SimpleNamespace(file_tree=[video,sidecar])
    data = dict(media_metadata=series_contract_v2(),subtitle_context={"original_language":"en"})
    asyncio.run(feature._review_deferred(data,event,""))
    assert sidecar["bundled_video_id"] == "v"
    assert host.call_capability.await_count == 1


@pytest.mark.parametrize("changed", [True, False])
def test_deferred_delete_rechecks_video_and_subtitle_before_cleanup(changed):
    video = node("Show.S01E01.mkv","v")
    sidecar = dict(node("Subs/S01E01.chi.srt","s"),subtitle_review=True)
    inspected = {"status":"inspected","policy_version":2,"results":[dict(
        status="not_eligible",subtitle_id="s",video_id="v",language="chi",bilingual=True,
        size=2048,sha1="a"*40,reasons=["language_policy"],format="srt")]}
    feature = RenameFeature(config={},host=SimpleNamespace(call_capability=AsyncMock(return_value=inspected)))
    event = SimpleNamespace(file_tree=[video,sidecar])
    data = dict(media_metadata=series_contract_v2(),subtitle_context={"original_language":"ja"})
    live = dict(video, file_id="replaced") if changed else video
    feature._storage_value = AsyncMock(side_effect=[{video["path"]:live}, True, {sidecar["path"]:None}])
    if changed:
        with pytest.raises(FeatureError, match="已变化"):
            asyncio.run(feature._review_deferred(data,event,""))
        assert feature._storage_value.await_count == 1
    else:
        asyncio.run(feature._review_deferred(data,event,""))
        assert event.file_tree == [video]
        assert feature._storage_value.await_args_list[1].kwargs == {
            "expected_sha1":"a"*40, "expected_file_id":"s", "expected_size":2048}
