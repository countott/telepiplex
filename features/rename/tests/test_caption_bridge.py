import base64
import asyncio
from functools import wraps
import pytest
from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

from telepiplex_plugin_sdk import FeatureError
from telepiplex_rename.caption_bridge import capability, name_subtitle
from telepiplex_rename.inventory_recognition import caption_inventory, group_inventory
from telepiplex_rename.service import RenameFeature
from telepiplex_rename.models import DownloadCompletedEvent
from telepiplex_rename.processor import validate_inline_tree
from telepiplex_rename.subtitles import build_movie_subtitle_plan
from tests.test_media_metadata_v2 import contract


def async_test(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapped


def test_video_name_retains_exact_stem_and_no_duplicate_extension():
    result=name_subtitle({'video_path':'/media/Show.S01E01.1080p.mkv','language':'cht','extension':'.ass'})
    assert result['path']=='/media/Show.S01E01.1080p.cht.ass'


@pytest.mark.parametrize('extra', ['/', None, '', '/extra'])
@async_test
async def test_inventory_and_caption_menu_share_disabled_root_and_category_order(extra):
    feature = RenameFeature(config={'category_folder': [
        {'kind': 'tv', 'name': 'TV first', 'path': '/shows'},
        {'kind': 'movie', 'name': 'Films next', 'path': '/films'},
    ], 'unorganized_path': extra}, host=object())
    want = [{'name': 'TV first', 'path': '/shows'}, {'name': 'Films next', 'path': '/films'}]
    if extra == '/extra':
        want.append({'name': '未整理', 'path': '/extra'})
    result = await capability(feature, {'method': 'scan_library', 'payload': {}})
    assert result['roots'] == want
    assert [{'name': r['name'], 'path': r['path']} for r in feature._inventory_roots()] == want


def test_no_video_uses_frozen_title_folder_and_scope():
    value=contract('episode')
    result=name_subtitle({'media_metadata':value,'target_dir':'/字幕','language':'chi','extension':'srt'})
    assert result['path']=='/字幕/中文剧集 (2024) ⋯ English Series/English Series Season 02/English Series S02E03.chi.srt'
    with pytest.raises(FeatureError,match='scope'):
        name_subtitle({'media_metadata':value,'target_dir':'/字幕','language':'chi','extension':'srt','season':3,'episode':1})
    with pytest.raises(FeatureError):
        name_subtitle({'target_dir':'/字幕','language':'chi','extension':'srt'})


@pytest.mark.parametrize("name", ["S02E04", "S02E03-E04", "S03E03", "Unnumbered"])
@async_test
async def test_video_path_must_match_confirmed_episode_before_storage(name):
    feature = RenameFeature(config={}, host=object())
    feature._storage_value = AsyncMock()
    with pytest.raises(FeatureError, match="scope"):
        await capability(feature, {"method": "place_subtitle", "payload": {
            "media_metadata": contract("episode"), "video_path": f"/TV/{name}.mkv",
            "language": "chi", "extension": "srt", "season": 2, "episode": 3,
        }})
    feature._storage_value.assert_not_awaited()


def test_chi_and_cht_do_not_collide_or_get_variant_suffixes():
    plan=build_movie_subtitle_plan(final_path='/input',target_dir='/movie',target_stem='Movie',file_tree=[
        {'relative_path':'source.chi.srt','file_id':'1'},
        {'relative_path':'source.cht.srt','file_id':'2'},
    ])
    assert {operation['rename_to'] for operation in plan['operations']}=={'Movie.chi.srt','Movie.cht.srt'}


def _bundled_node(name, identity, video_id=None):
    node = dict(path="/tv/" + name, name=name, relative_path=name, file_id=identity,
                size=2048, is_dir=False, sha1="a" * 40)
    if video_id:
        node.update(bundled_video_id=video_id, language_code="chi")
    return node


def test_multiple_movie_tracks_follow_only_the_selected_video():
    tree = [_bundled_node("film.cht.ass", "one", "v"), _bundled_node("film.chs.ass", "two", "v"),
            _bundled_node("second.cht.srt", "three", "other")]
    plan = build_movie_subtitle_plan(final_path="/tv", target_dir="/library", target_stem="Film",
                                     file_tree=tree, main_video_id="v")
    assert [item["rename_to"] for item in plan["operations"]] == ["Film.chi.ass", "Film.variant-02.chi.ass"]
    assert plan["kept_sources"] == ["second.cht.srt"]


def test_retained_series_tracks_use_the_same_target_as_their_video():
    from telepiplex_rename.processor import _deterministic_episode_plan
    from telepiplex_rename.tvdb_rename import build_confirmed_rename_plan

    tree = [_bundled_node("Show.S02E03.mkv", "v"), _bundled_node("Show.S02E04.mkv", "other"),
            _bundled_node("Show_S02E03.cht.srt", "s", "v")]
    value = contract("season")
    mapping = _deterministic_episode_plan(value, tree)
    assert not mapping["subtitle_mapping_incomplete"]
    # Subtitle-only inference must not override a verified video binding.
    mapping["subtitle_map"][0]["episode_number"] = 4
    plan = build_confirmed_rename_plan(final_path="/tv", selected_path="/Series", metadata={},
                                       media_metadata=value, ai_plan=mapping, file_tree=tree)
    item, = [op for op in plan["operations"] if op["media_kind"] == "subtitle"]
    assert item["target_relative_path"] == "English Series Season 02/English Series S02E03.chi.srt"


@pytest.mark.parametrize("case", ["all", "disabled", "duplicate", "missing_video"])
@async_test
async def test_bundled_coverage_skips_retrieval_without_losing_duplicate_protection(case):
    tree = [_bundled_node("Show.S02E03.mkv", "v"), _bundled_node("Show.S02E03.cht.srt", "s", "v")]
    if case == "disabled":
        tree.append(_bundled_node("Show.S02E04.mkv", "other"))
    if case == "duplicate":
        tree.append(_bundled_node("Show.S02E03.Alt.mkv", "other"))
    if case == "missing_video":
        tree[1]["bundled_video_id"] = "gone"
    host = SimpleNamespace(call_capability=AsyncMock())
    feature = RenameFeature(config={"caption_enabled": case != "disabled"}, host=host)
    event = DownloadCompletedEvent("", "/Series", 1, "/tv", "Show", file_tree=tree)
    payload = {"media_metadata": contract("season")}
    if case == "missing_video":
        with pytest.raises(FeatureError, match="视频"):
            await feature._prepare_caption(payload, event, "")
    else:
        await feature._prepare_caption(payload, event, "")
        assert payload["caption_result"]["retained_count"] == 1
        assert payload["caption_result"]["added_count"] == 0
    host.call_capability.assert_not_awaited()


@pytest.mark.parametrize("change", ["file_id", "sha1", "size", "video", "removed"])
@async_test
async def test_mixed_batch_rejects_stale_evidence_after_new_caption_upload(change):
    tree = [_bundled_node("Show.S02E03.mkv", "v"), _bundled_node("Show.S02E03.cht.srt", "s", "v"),
            _bundled_node("Show.S02E04.mkv", "other")]
    new = [dict(item) for item in tree]
    if change == "video":
        new[0]["sha1"] = "e" * 40
    elif change == "removed":
        new.pop(1)
    else:
        new[1][change] = {"file_id": "replacement", "sha1": "f" * 40, "size": 7}[change]
    host = SimpleNamespace(call_capability=AsyncMock(return_value={"status": "completed", "added_count": 1}))
    feature = RenameFeature(config={}, host=host)
    feature._storage_value = AsyncMock(return_value={"is_dir": True, "file_id": "root"})
    feature._inventory_file_tree = AsyncMock(return_value=new)
    event = DownloadCompletedEvent("", "/Series", 1, "/tv", "Show", file_tree=tree)
    with pytest.raises(FeatureError) as exc:
        await feature._prepare_caption({"media_metadata": contract("season"), "final_path": "/tv"}, event, "")
    assert exc.value.code == "download_tree_incomplete"
    assert [row["file_id"] for row in host.call_capability.await_args.args[2]["file_tree"]] == ["other"]
    assert not event.caption_tree_verified


@async_test
async def test_place_checks_video_and_delegates_only_named_target():
    host=SimpleNamespace(call_capability=AsyncMock(return_value={'value':{'status':'placed','path':'/media/Movie.cht.ass'}}))
    feature=RenameFeature(config={},host=host)
    feature._storage_value=AsyncMock(return_value={'file_id':'v','is_dir':False})
    result=await capability(feature,{'method':'place_subtitle','payload':{'video_path':'/media/Movie.mkv','video_file_id':'v','language':'cht','extension':'ass','content_base64':base64.b64encode(b'subtitle').decode()}})
    assert result['status']=='placed'
    assert host.call_capability.call_args.args[2]['path']=='/media/Movie.cht.ass'
    feature._storage_value=AsyncMock(return_value=None)
    with pytest.raises(FeatureError,match='no longer exists'):
        await capability(feature,{'method':'place_subtitle','payload':{'video_path':'/media/Movie.mkv','language':'chi','extension':'srt'}})


@async_test
async def test_scanner_paginated_stable_media_only_and_root_bound_cursor():
    feature=RenameFeature(config={},host=object())
    feature._storage_value=AsyncMock(return_value={'file_id':'root','is_dir':True})
    feature._inventory_file_tree=AsyncMock(return_value=[{'path':f'/library/Movie{i}.mkv','file_id':str(i),'name':f'Movie{i}.mkv','relative_path':f'Movie{i}.mkv','size':100,'is_dir':False} for i in range(3)])
    first=await capability(feature,{'method':'scan_library','payload':{'root_path':'/library','limit':2}})
    assert first['total']==3 and len(first['media'])==2 and first['next_cursor']
    last=await capability(feature,{'method':'scan_library','payload':{'root_path':'/library','limit':2,'cursor':first['next_cursor']}})
    assert len(last['media'])==1 and last['next_cursor']==''
    assert feature._inventory_file_tree.await_count==1
    with pytest.raises(FeatureError,match='another root'):
        await capability(feature,{'method':'scan_library','payload':{'root_path':'/other','cursor':first['next_cursor']}})


def test_scan_builds_video_index_only_for_text_subtitles(monkeypatch):
    from telepiplex_rename import inventory_recognition
    index = Mock(wraps=inventory_recognition.video_index)
    monkeypatch.setattr(inventory_recognition, "video_index", index)
    tree = [_bundled_node("Show.S02E03.mkv", "v"), _bundled_node("Extras/Preview.mkv", "extra"),
            _bundled_node("Show.S02E03.sup", "image")]
    row, = caption_inventory(tree, "/tv")
    assert row["file_id"] == "v" and "sidecars" not in row
    index.assert_not_called()
    tree.extend([_bundled_node("Show.S02E03.chi.ass", "1"), _bundled_node("Show.S02E03.cht.srt", "2")])
    with_subs, = caption_inventory(tree, "/tv")
    assert [sub["file_id"] for sub in with_subs["sidecars"]] == ["1", "2"]
    index.assert_called_once()


def test_auxiliary_path_cannot_replace_main_video_with_the_same_file_id():
    tree = [_bundled_node("Movie.2020.mkv", "v"), _bundled_node("Extras/Preview.mkv", "v")]
    rows = caption_inventory(tree, "/tv")
    assert rows and all(row["path"] == "/tv/Movie.2020.mkv" for row in rows)


def test_read_only_scan_uses_inventory_work_ids_and_unique_sidecars():
    names = [f"测试 (2020) ⋯ Test Work/Test Work Season 01/Test Work S01E{n:02}.mkv" for n in range(1, 25)]
    names += [names[0][:-4] + ".chi.ass", names[0][:-4] + ".variant-02.cht.srt", "Other S01E01.chi.srt",
              "Test Work (2021)/Season 01/S01E01.mkv", "Test Work (2021)/Season 01/02.mkv",
              "Test Work (2021)/Season 02/S01E02.mkv", "Extras/Scene.mkv", "Trailer.mkv", "样片/Clip.mp4",
              "Other.S01E01.mkv", "Other.S01E01.mp4", "Multi.S01E01E02.mkv", "Film (1999).mkv", "Film (2019).mkv"]
    tree = [dict(path="/lib/"+name, name=name.split("/")[-1], relative_path=name,
                 file_id=str(i), size=500, file_sha1="a"*40) for i, name in enumerate(names)]
    groups = group_inventory(tree, "/lib", "snapshot").groups
    group = next(g for g in groups if "0" in g.source_ids)
    videos = {row["relative_path"]: row for row in caption_inventory(tree, "/lib")}
    assert {videos[n]["work_id"] for n in names[:24]} == {group.group_id + ":series"}
    assert {videos[n]["identity_query"] for n in names[:24]} == {"Test Work 2020"}
    assert [videos[n]["episode"] for n in names[:24]] == list(range(1, 25))
    assert {s["file_id"] for s in videos[names[0]]["sidecars"]} == {"24", "25"}
    assert videos[names[27]]["work_id"] == videos[names[28]]["work_id"] != videos[names[0]]["work_id"]
    assert videos[names[28]]["episode"] == 2
    assert videos[names[29]]["recognition_error"] == "episode_mapping_unresolved"
    assert all(n not in videos for n in names[30:33])
    assert all(videos[n]["recognition_error"] == "duplicate_episode" for n in names[33:35])
    assert videos[names[35]]["recognition_error"] == "multi_episode_video_unsupported"
    assert videos[names[36]]["work_id"] != videos[names[37]]["work_id"]


@async_test
async def test_library_placement_checks_folder_scope_and_stable_video_before_upload():
    host = SimpleNamespace(call_capability=AsyncMock())
    feature = RenameFeature(config={}, host=host)
    feature._storage_value = AsyncMock(return_value={"file_id": "changed", "is_dir": False})
    payload = dict(video_path="/lib/Show/Season 02/03.mkv", video_file_id="original",
                   season=2, episode=3, media_metadata=contract("episode"), language="chi", extension="srt")
    assert name_subtitle(payload)["path"] == "/lib/Show/Season 02/03.chi.srt"
    with pytest.raises(FeatureError, match="changed"):
        await capability(feature, {"method": "place_subtitle", "payload": payload})
    with pytest.raises(FeatureError, match="scope"):
        name_subtitle(dict(payload, episode=4))
    host.call_capability.assert_not_awaited()


def test_single_file_scope_allows_only_exact_matching_sidecars():
    video={'path':'/download/Movie.mkv','relative_path':'Movie.mkv','file_id':'v','is_dir':False}
    sidecar={'path':'/download/Movie.cht.srt','relative_path':'Movie.cht.srt','file_id':'s','is_dir':False}
    validate_inline_tree([video,sidecar],root_path='/download/Movie.mkv')
    sidecar.update(path='/download/Unrelated.cht.srt',relative_path='Unrelated.cht.srt')
    with pytest.raises(FeatureError,match='outside'):
        validate_inline_tree([video,sidecar],root_path='/download/Movie.mkv')


@async_test
async def test_caption_hook_refreshes_before_processing_and_keeps_root():
    video={'path':'/download/Movie.mkv','relative_path':'Movie.mkv','file_id':'v','name':'Movie.mkv','is_dir':False,'size':100}
    sidecar={'path':'/download/Movie.cht.srt','relative_path':'Movie.cht.srt','file_id':'s','name':'Movie.cht.srt','is_dir':False,'size':10}
    host=SimpleNamespace(call_capability=AsyncMock(return_value={'status':'completed','added_count':1}))
    feature=RenameFeature(config={},host=host)
    feature._report_if_active=AsyncMock()
    def read(method, path):
        if method == 'get_file_info_batch':
            return {item: sidecar if item == sidecar['path'] else None for item in path}
        return video if path == video['path'] else None
    feature._storage_value=AsyncMock(side_effect=read)
    event=DownloadCompletedEvent(link='',selected_path='/library',user_id=1,final_path='/download/Movie.mkv',resource_name='Movie',file_tree=[video])
    await feature._prepare_caption({'final_path':'/download/Movie.mkv','file_tree':[video]},event,'')
    assert event.final_path=='/download/Movie.mkv'
    assert event.file_tree == [video]  # no receipt for the newly observed neighbour
    assert event.caption_tree_verified
    reads = feature._storage_value.await_args_list
    assert [call.args[0] for call in reads] == ['get_file_info', 'get_file_info_batch']
    assert len(set(reads[1].args[1])) == 8 and video['path'] not in reads[1].args[1]


@async_test
async def test_incomplete_caption_refresh_batch_is_not_evidence_of_missing_sidecars():
    video = dict(path='/download/Movie.mkv', relative_path='Movie.mkv', name='Movie.mkv', file_id='v', is_dir=False)
    feature = RenameFeature(config={}, host=SimpleNamespace(
        call_capability=AsyncMock(return_value={'status':'completed', 'existing_count':1})))
    feature._storage_value = AsyncMock(side_effect=lambda method, path: {} if method == 'get_file_info_batch' else video if path == video['path'] else None)
    event = DownloadCompletedEvent('', '/library', 1, video['path'], 'Movie', file_tree=[video])
    with pytest.raises(FeatureError) as exc:
        await feature._prepare_caption({'final_path': video['path']}, event, '')
    assert exc.value.code == 'invalid_response'
    assert not event.caption_tree_verified


@pytest.mark.parametrize('scope,expected', [
    ('episode', ['S02E03']), ('season', ['S02E03', '2x04']),
    ('whole_series', ['S01E03', 'S02E03', '2x04']),
])
@async_test
async def test_auto_caption_excludes_unresolved_duplicate_and_out_of_scope_videos(scope, expected):
    names = ['S01E03', 'S02E03', '2x04', 'S02E05-E06', 'Unknown', 'S02E07', '2x07']
    tree = [dict(path=f'/tv/Show.{name}.mkv', file_id=str(i), is_dir=False) for i, name in enumerate(names)]
    notify = AsyncMock(return_value={'status':'completed'})
    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=notify))
    event = DownloadCompletedEvent('', '/library', 1, '/tv', 'Show', file_tree=tree)
    await feature._prepare_caption({'media_metadata': contract(scope)}, event, '')
    assert [row['name'] for row in notify.await_args.args[2]['file_tree']] == [f'Show.{name}.mkv' for name in expected]
    assert len(event.file_tree) == len(names)


@async_test
async def test_auto_caption_rejects_duplicate_across_fifty_video_batch_boundary():
    from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id
    value = contract()
    value['scope'] = dict(kind='episode_range', season_number=1, episode_start=1, episode_end=52)
    value['metadata_id'] = build_media_metadata_v2_id(value)
    names = [f'Show.S01E{i:02d}.mkv' for i in range(1, 54)] + ['Show.S01E01.B.mkv']
    tree = [dict(path=f'/tv/{name}', file_id=str(i), is_dir=False) for i, name in enumerate(names)]
    notify = AsyncMock(return_value={'status':'completed'})
    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=notify))
    event = DownloadCompletedEvent('', '/library', 1, '/tv', 'Show', file_tree=tree)
    await feature._prepare_caption({'media_metadata': value}, event, '')
    batches = [call.args[2]['file_tree'] for call in notify.await_args_list]
    assert [len(batch) for batch in batches] == [50, 1]
    assert [item['name'] for batch in batches for item in batch] == names[1:52]
    assert event.file_tree == tree


@pytest.mark.parametrize('enabled', [False, True])
@async_test
async def test_download_caption_is_placed_before_rename_and_preserves_cht(enabled):
    from tests.test_feature_processor import FakeHost, EmptyAfterMoveStorage, FakeRuntime, movie_contract_v2
    storage = EmptyAfterMoveStorage([{'fn':'Movie.2024.mkv','fid':'video','fc':'1','fs':1000}])
    caption_calls = []
    class CaptionHost(FakeHost):
        async def call_capability(self, capability, method, payload, **kwargs):
            if capability == 'subtitle.caption':
                caption_calls.append(method)
                assert method == 'prepare_download'
                assert storage.renamed == [] and storage.moved == []
                assert payload['file_tree'][0]['file_id'] == 'video'
                storage.items.append({'fn':'Movie.2024.cht.srt','fid':'subtitle','fc':'1','fs':50})
                return {'status':'completed','added_count':1,'existing_count':0,'warnings':[],
                        'results':[{'status':'completed','video_path':'/Downloads/Movie.2024.mkv',
                                    'placements':[{'file_id':'subtitle','path':'/Downloads/Movie.2024.cht.srt',
                                                   'status':'placed','language':'cht'}]}]}
            return await super().call_capability(capability, method, payload, **kwargs)
    host = CaptionHost(storage)
    feature = RenameFeature(config={'storage_timeout':3, 'caption_enabled': enabled},host=host)
    runtime = FakeRuntime()
    feature.bind_runtime(runtime)
    await feature.download_completed({'event_id':'caption-event','payload':{
        'job_id':'caption-job','user_id':123,'chat_id':10,'selected_path':'/Movies',
        'download_root':'/Downloads/Movie.2024.mkv','final_path':'/Downloads/Movie.2024.mkv',
        'resource_name':'Movie.2024.mkv','operation_id':'caption-op','operation_revision':2,
        'media_metadata':movie_contract_v2(),
    }})
    await runtime.wait()
    assert caption_calls == (['prepare_download'] if enabled else [])
    assert (('/Downloads/Movie.2024.cht.srt','English Movie.cht.srt') in storage.renamed) is enabled
    assert ('/Downloads/Movie.2024.mkv','English Movie.mkv') in storage.renamed
    assert '/Downloads' not in storage.deleted
    assert any('English Movie.cht.srt' in source for source,_ in storage.moved) is enabled


@async_test
async def test_library_scan_rejects_silent_truncation_and_duplicate_nodes():
    feature=RenameFeature(config={},host=object())
    feature._storage_value=AsyncMock(side_effect=[{'count':2,'list':[{'file_id':'1','name':'Movie.mkv','is_dir':False}]}, {'count':2,'list':[]}])
    with pytest.raises(FeatureError,match='declared count'):
        await feature._inventory_directory_items('root')
    duplicate={'file_id':'1','name':'Movie.mkv','is_dir':False}
    feature._storage_value=AsyncMock(return_value=[duplicate,duplicate])
    with pytest.raises(FeatureError,match='repeats'):
        await feature._inventory_directory_items('root')


@async_test
async def test_automatic_caption_batches_all_300_videos_from_verified_tree():
    import json
    tree=[{'path':f'/download/Show.S01E{i:03d}.mkv','relative_path':f'Show.S01E{i:03d}.mkv','name':f'Show.S01E{i:03d}.mkv','file_id':str(i),'size':10,'is_dir':False} for i in range(1,301)]
    calls=[]
    async def request(capability, method, payload, **kwargs):
        assert len(payload['file_tree'])<=50
        assert len(json.dumps(payload).encode())<1024*1024
        calls.extend(item['file_id'] for item in payload['file_tree'])
        return {'status':'completed','added_count':0,'existing_count':0,'processed_count':len(payload['file_tree'])}
    feature=RenameFeature(config={},host=SimpleNamespace(call_capability=request))
    feature._report_if_active=AsyncMock()
    event=DownloadCompletedEvent(link='',selected_path='/library',user_id=1,final_path='/download',resource_name='Show',file_tree=tree)
    payload={'job_id':'batch','media_metadata':contract(),'file_tree': [{'stale':'not-used'}], 'file_tree_snapshot':{'large':'x'*2000000}}
    await feature._prepare_caption(payload,event,'')
    assert calls==[str(i) for i in range(1,301)]
    assert payload['caption_result']['status']=='completed'


@async_test
async def test_ambiguous_caption_waits_for_write_barrier_before_rescan():
    barrier_entered, finish_write = asyncio.Event(), asyncio.Event()
    async def request(capability, method, payload, **kwargs):
        if capability=='subtitle.caption':raise FeatureError('deadline_exceeded','caption deadline')
        assert method=='wait_subtitle_uploads'
        barrier_entered.set()
        await finish_write.wait()
        return {'value':{'settled':True}}
    feature=RenameFeature(config={},host=SimpleNamespace(call_capability=request))
    feature._report_if_active=AsyncMock()
    video={'path':'/download/Movie.mkv','name':'Movie.mkv','relative_path':'Movie.mkv','file_id':'v','is_dir':False,'size':100}
    feature._storage_value=AsyncMock(side_effect=lambda method,path:
        {item: None for item in path} if method == 'get_file_info_batch' else video if path=='/download/Movie.mkv' else None)
    event=DownloadCompletedEvent(link='',selected_path='/library',user_id=1,final_path='/download/Movie.mkv',resource_name='Movie',file_tree=[video])
    task=asyncio.create_task(feature._prepare_caption({'final_path':event.final_path},event,''))
    await barrier_entered.wait()
    assert feature._storage_value.await_count==0 and not task.done()
    finish_write.set()
    await task
    assert feature._storage_value.await_count>0
    assert event.caption_tree_verified


@async_test
async def test_caption_uses_rename_evidence_to_skip_samples_and_extras():
    tree=[{'path':f'/download/{name}','relative_path':name,'name':name,'file_id':str(i),'size':100,'is_dir':False} for i,name in enumerate(('Movie.mkv','Movie.trailer.mkv','sample.mkv','Show.NCOP-01.mkv'))]
    host=SimpleNamespace(call_capability=AsyncMock(return_value={'status':'completed','added_count':0,'existing_count':0}))
    feature=RenameFeature(config={},host=host)
    feature._report_if_active=AsyncMock()
    event=DownloadCompletedEvent(link='',selected_path='/library',user_id=1,final_path='/download',resource_name='Movie',file_tree=tree)
    await feature._prepare_caption({},event,'')
    assert [node['name'] for node in host.call_capability.call_args.args[2]['file_tree']]==['Movie.mkv']


@async_test
async def test_disabled_caption_stops_first_batch_without_scan_or_completion_note():
    from telepiplex_rename.service import _caption_completion_note
    tree = [{'path': f'/download/Show.S01E{i:03d}.mkv', 'name': f'Show.S01E{i:03d}.mkv',
             'relative_path': f'Show.S01E{i:03d}.mkv', 'file_id': str(i), 'size': 100, 'is_dir': False}
            for i in range(1, 102)]
    host = SimpleNamespace(call_capability=AsyncMock(return_value={'status': 'disabled', 'added_count': 0}))
    feature = RenameFeature(config={}, host=host)
    feature._report_if_active = AsyncMock()
    feature._storage_value = AsyncMock()
    event = DownloadCompletedEvent(link='', selected_path='/library', user_id=1, final_path='/download', resource_name='Show', file_tree=tree)
    payload = {'final_path': '/download'}
    await feature._prepare_caption(payload, event, '')
    assert host.call_capability.await_count == 1
    assert feature._storage_value.await_count == 0
    assert payload['caption_result']['status'] == 'disabled'
    assert _caption_completion_note({'event_payload': payload}) == ''
    assert feature._report_if_active.call_args.kwargs['stage'] == 'organizing'


@async_test
async def test_disable_after_uploaded_batch_retains_counts_source_credit_and_refresh():
    from telepiplex_rename.service import _caption_completion_note
    tree = [{'path': f'/download/Show.S01E{i:03d}.mkv', 'name': f'Show.S01E{i:03d}.mkv',
             'relative_path': f'Show.S01E{i:03d}.mkv', 'file_id': str(i), 'size': 100, 'is_dir': False}
            for i in range(1, 102)]
    attribution = [{'provider': 'assrt', 'source_page': 'https://assrt.net/xml/sub/42/fixture.html', 'text': '字幕服务由 assrt.net 提供'}]
    host = SimpleNamespace(call_capability=AsyncMock(side_effect=[
        {'status': 'completed', 'added_count': 1, 'existing_count': 2, 'processed_count': 50, 'attribution': attribution},
        {'status': 'disabled', 'added_count': 0},
    ]))
    feature = RenameFeature(config={}, host=host)
    feature._report_if_active = AsyncMock()
    feature._storage_value = AsyncMock(return_value={'file_id': 'root', 'is_dir': True})
    feature._inventory_file_tree = AsyncMock(return_value=tree)
    event = DownloadCompletedEvent(link='', selected_path='/library', user_id=1, final_path='/download', resource_name='Show', file_tree=tree)
    payload = {'final_path': '/download'}
    await feature._prepare_caption(payload, event, '')
    result = payload['caption_result']
    assert host.call_capability.await_count == 2
    assert result['status'] == 'partial'
    assert result['added_count'] == 1 and result['existing_count'] == 2
    assert result['attribution'] == attribution
    assert 'caption_disabled_after_partial' in result['warnings']
    assert feature._inventory_file_tree.await_count == 1
    note = _caption_completion_note({'event_payload': payload})
    assert '新增字幕 1 份 · 已有字幕 2 份' in note
    assert '字幕服务由 assrt.net 提供' in note
    assert attribution[0]['source_page'] in note


def test_failed_media_organization_keeps_successful_subtitle_attribution_in_terminal_report():
    feature = RenameFeature(config={}, host=object())
    feature.operations['op'] = {'operation_id': 'op', 'chat_id': 10, 'user_id': 1, 'revision': 2,
                                'state': 'running', 'stage': 'organizing', 'control': 'cancel', 'status_text': '正在整理'}
    source_page = 'https://assrt.net/xml/sub/42/fixture.html'
    outcome = {'organized': False, 'cleanup_complete': True, 'message': '目标冲突，媒体整理失败。',
               'final_path': '/download', 'file_results': {}, 'event_payload': {'caption_result': {
                   'status': 'completed', 'added_count': 1, 'existing_count': 0,
                   'attribution': [{'provider': 'assrt', 'source_page': source_page}],
               }}}
    feature._prepare_terminal_outcome('job', outcome, 'op')
    report = outcome['terminal_operation_report']
    assert report['state'] == 'failed'
    assert report['status_text'].startswith('目标冲突，媒体整理失败。')
    assert '新增字幕 1 份' in report['status_text']
    assert '字幕服务由 assrt.net 提供' in report['status_text']
    assert source_page in report['status_text']


async def _assert_caption_retained_after_processor_exit(error, expected_state):
    import tempfile
    from pathlib import Path
    from telepiplex_rename.jobs import RenameJobStore
    from tests.test_feature_processor import FakeHost, EmptyAfterMoveStorage, FakeRuntime, movie_contract_v2

    source_page = 'https://assrt.net/xml/sub/42/fixture.html'
    caption_result = {'status': 'completed', 'added_count': 1, 'existing_count': 0,
                      'attribution': [{'provider': 'assrt', 'source_page': source_page}]}
    storage = EmptyAfterMoveStorage([{'fn': 'Movie.2024.mkv', 'fid': 'video', 'fc': '1', 'fs': 1000}])

    class CaptionHost(FakeHost):
        async def call_capability(self, capability, method, payload, **kwargs):
            if capability == 'subtitle.caption':
                storage.items.append({'fn': 'Movie.2024.chi.srt', 'fid': 'subtitle', 'fc': '1', 'fs': 50})
                return caption_result
            return await super().call_capability(capability, method, payload, **kwargs)

    with tempfile.TemporaryDirectory() as directory:
        jobs = RenameJobStore(Path(directory) / 'jobs.db')
        host = CaptionHost(storage)
        feature = RenameFeature(config={'storage_timeout': 3}, host=host, jobs=jobs)
        feature._process = Mock(side_effect=error)
        runtime = FakeRuntime()
        feature.bind_runtime(runtime)
        await feature.download_completed({'event_id': 'caption-event', 'payload': {
            'job_id': 'caption-job', 'user_id': 123, 'chat_id': 10, 'selected_path': '/Movies',
            'download_root': '/Downloads/Movie.2024.mkv', 'final_path': '/Downloads/Movie.2024.mkv',
            'resource_name': 'Movie.2024.mkv', 'operation_id': 'caption-op', 'operation_revision': 2,
            'media_metadata': movie_contract_v2(),
        }})
        await runtime.wait()
        saved = jobs.get('caption-job')
        assert saved['state'] == expected_state
        assert saved['result']['event_payload']['caption_result']['attribution'] == caption_result['attribution']
        assert saved['result']['event_payload']['operation_id'] == 'caption-op'
        report = host.reports[-1]
        assert report['state'] == expected_state
        assert '保留新字幕 1 份' in report['status_text']
        assert '字幕服务由 assrt.net 提供' in report['status_text']
        assert source_page in report['status_text']
        assert report['status_text'] == saved['result']['message']
        assert any(item['fid'] == 'subtitle' for item in storage.items)
        assert not storage.renamed and not storage.moved and not storage.deleted


@async_test
async def test_cancelled_organization_preserves_uploaded_subtitle_and_credit():
    await _assert_caption_retained_after_processor_exit(asyncio.CancelledError(), 'cancelled')


@async_test
async def test_exception_after_caption_preserves_uploaded_subtitle_and_credit():
    await _assert_caption_retained_after_processor_exit(RuntimeError('processor failed'), 'failed')


@async_test
async def test_cancel_during_later_caption_batch_keeps_prior_results():
    import threading
    tree = [{'path': f'/download/Show.S01E{i:03d}.mkv', 'name': f'Show.S01E{i:03d}.mkv',
             'relative_path': f'Show.S01E{i:03d}.mkv', 'file_id': str(i), 'size': 100, 'is_dir': False}
            for i in range(1, 102)]
    attribution = [{'provider': 'assrt', 'source_page': 'https://assrt.net/xml/sub/42/fixture.html'}]
    next_batch = asyncio.Event()
    calls = []

    async def request(capability, method, payload, **kwargs):
        calls.append(payload)
        if len(calls) == 1:
            return {'status': 'completed', 'added_count': 1, 'existing_count': 2,
                    'processed_count': 50, 'attribution': attribution}
        next_batch.set()
        await asyncio.Event().wait()

    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=request))
    feature.operations['op'] = {'cancel_event': threading.Event()}
    feature._report_if_active = AsyncMock()
    feature._storage_value = AsyncMock()
    event = DownloadCompletedEvent(link='', selected_path='/library', user_id=1, final_path='/download', resource_name='Show', file_tree=tree)
    payload = {'final_path': '/download'}
    task = asyncio.create_task(feature._prepare_caption(payload, event, 'op'))
    await asyncio.wait_for(next_batch.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = payload['caption_result']
    assert result['status'] == 'partial'
    assert result['added_count'] == 1 and result['existing_count'] == 2
    assert result['attribution'] == attribution
    assert 'caption_cancelled' in result['warnings']
    assert feature.operations['op']['caption_result'] == result
    assert feature._storage_value.await_count == 0


@async_test
async def test_rollback_terminal_keeps_caption_credit_and_explains_retained_sidecar():
    source_page = 'https://assrt.net/xml/sub/42/fixture.html'
    result = {'status': 'completed', 'added_count': 1, 'existing_count': 0,
              'attribution': [{'provider': 'assrt', 'source_page': source_page}]}
    for state in ('rolled_back', 'partially_rolled_back'):
        feature = RenameFeature(config={}, host=object())
        feature.operations['op'] = {'caption_result': result}
        feature._report_operation = AsyncMock()
        journal = SimpleNamespace(rollback=AsyncMock(return_value={'state': state, 'restored': [], 'remaining': []}))
        await feature._rollback_after_forward_stop('op', journal, None)
        report = feature._report_operation.call_args.kwargs
        assert report['state'] == state
        assert report['details']['caption_result'] == result
        assert '保留新字幕 1 份' in report['status_text']
        assert '字幕服务由 assrt.net 提供' in report['status_text']
        assert source_page in report['status_text']

@pytest.mark.parametrize("suffix", ["S02E03.flv", "S02.E03.webm", "2x03.mkv"])
def test_shared_episode_formats_reach_deterministic_plan(suffix):
    from telepiplex_rename.processor import _deterministic_episode_plan
    mapping = _deterministic_episode_plan(contract("season"), [_bundled_node("Show." + suffix, "v")])
    assert mapping["episode_map"][0]["episode_number"] == 3

@async_test
async def test_first_unprocessed_episode_stays_pending_across_fifty_item_boundary():
    from telepiplex_rename.service import _caption_completion_note
    tree = [_bundled_node(f"Show.S02E{i:02}.mkv", str(i)) for i in range(1, 61)]
    calls = AsyncMock(return_value={"status":"partial", "processed_count":42, "incomplete":True,
                                    "needs_rescan":False, "warnings":["automatic_timeout"]})
    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=calls))
    event = DownloadCompletedEvent("", "/library", 1, "/tv", "Show", file_tree=tree)
    payload = {"media_metadata": contract("season")}
    await feature._prepare_caption(payload, event, "")
    calls.assert_awaited_once()
    assert [x["file_id"] for x in payload["caption_result"]["pending"]] == list(map(str, range(43,61)))
    assert "S02E43–E60" in _caption_completion_note({"event_payload":payload})


@async_test
async def test_scan_background_detaches_and_is_cancellable(monkeypatch):
    feature = RenameFeature(config={}, host=object())
    feature._storage_value = AsyncMock(return_value={"file_id":"1","is_dir":True})
    event = asyncio.Event()
    async def wait_until_cancelled(*args, **kwargs):
        kwargs["progress"](10, 90)
        await event.wait()
        return []
    feature._inventory_file_tree = wait_until_cancelled
    wait = asyncio.wait
    monkeypatch.setattr(asyncio, "wait", lambda tasks, timeout: wait(tasks, timeout=0.01))
    args = {"root_path":"/library","background":True}
    status = await capability(feature, {"method":"scan_library","payload":args})
    assert status["status"] == "scanning" and status["nodes"] == 90
    task = feature._caption_scans[status["scan_id"]]["task"]
    result = await capability(feature, {"method":"scan_library","payload":dict(args, scan_id=status["scan_id"], cancel=True)})
    await asyncio.sleep(0)
    assert result["cancelled"] and task.cancelled() and not feature._caption_scans


def test_existing_and_downloaded_sidecars_share_variant_and_subfolder_rules():
    tree = [_bundled_node("Movie.2020.1080p.WEB-DL.mkv", "1"), _bundled_node("Subs/Movie.2020.CHS&ENG.srt", "2"),
            _bundled_node("Movie.2020.1080p.WEB-DL.variant-02.chi.srt", "3")]
    rows = caption_inventory(tree, "/tv")
    assert {x["file_id"] for x in rows[0]["sidecars"]} == {"2", "3"}

@async_test
async def test_absent_caption_skips_candidate_planning(monkeypatch):
    feature = RenameFeature(config={}, host=object())
    feature.operations["op"] = {"caption_available": False, "state": "running"}
    tree = [_bundled_node("Film.mkv", "video")]
    event = DownloadCompletedEvent("", "/library", 1, "/movies", "Film", file_tree=tree)
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected candidate computation")
    monkeypatch.setattr("telepiplex_rename.service.build_file_facts", unexpected)
    await feature._prepare_caption({}, event, "op")


@async_test
async def test_multichunk_naming_is_validated_once_and_cache_released(monkeypatch):
    from telepiplex_rename import caption_bridge
    from unittest.mock import Mock
    named = Mock(wraps=caption_bridge.name_subtitle)
    monkeypatch.setattr(caption_bridge, "name_subtitle", named)
    host = SimpleNamespace(call_capability=AsyncMock(side_effect=[
        {"value":{"status":"uploading"}}, {"value":{"status":"placed"}}]))
    feature = RenameFeature(config={}, host=host)
    feature._storage_value = AsyncMock(return_value={"file_id":"v", "is_dir":False})
    for i in range(2):
        await capability(feature, {"method":"place_subtitle", "payload":{
            "video_path":"/media/Movie.mkv", "video_file_id":"v", "language":"chi", "extension":"ass",
            "transfer_id":"upload123", "chunk_count":2, "chunk_index":i}})
    assert named.call_count == feature._storage_value.await_count == 1
    assert host.call_capability.await_count == 2
    assert not feature._subtitle_plans

def test_canonical_edition_rescan_reuses_identity_and_keeps_distinct_tracks():
    root = "/Movies/电影 (2020) ⋯ Test Work"
    names = [f"Test Work - {cut}.{suffix}" for cut in ("Theatrical", "Director's Cut")
             for suffix in ("mkv", "chi.ass")]
    tree = [dict(name=n, relative_path=n, path=root + "/" + n, file_id=str(i),
                 is_dir=False, size=1234, sha1="a"*40) for i, n in enumerate(names)]
    items = caption_inventory(tree, root)
    assert len(items) == 2 and len({row["work_id"] for row in items}) == 1
    assert {r["identity_query"] for r in items} == {"Test Work 2020"}
    assert all(r["sidecars"][0]["path"] == r["path"][:-4] + ".chi.ass" for r in items)


def test_resume_requires_unambiguous_receipts_and_same_file_id_without_a_digest():
    from telepiplex_rename.caption_bridge import _resume_media
    pending = [{"file_id": "1", "size": 500}, {"file_id": "2", "size": 500}]
    media = [{**item, "path": f"/TV/{item['file_id']}.mkv"} for item in pending]
    receipts = [{"source_id": item["file_id"], "final_path": item["path"]} for item in media]
    replacement = dict(media[1], file_id="3")
    assert _resume_media([media[0], replacement], "/TV", pending, receipts) == [
        media[0], {"changed_path": "/TV/2.mkv"}]
    for invalid in (receipts[:1], receipts + receipts[:1],
                    [receipts[0], dict(receipts[1], final_path="/TV/1.mkv")],
                    [receipts[0], dict(receipts[1], final_path="/TV2/2.mkv")],
                    [receipts[0], dict(receipts[1], source_id="1")]):
        with pytest.raises(FeatureError, match="resume destination|organization receipts"):
            _resume_media(media, "/TV", pending, invalid)
    with pytest.raises(FeatureError, match="duplicate resume path"):
        _resume_media(media + media[:1], "/TV", pending, receipts)


@async_test
async def test_same_owner_can_review_and_resume_only_verified_pending_media(tmp_path):
    from telepiplex_rename.jobs import RenameJobStore
    jobs = RenameJobStore(tmp_path / "rename.db")
    assert jobs.claim("resume-test")
    root = "/TV/测试作品 (2020) ⋯ Test Work"
    tree = [dict(name=f"Test Work S01E{i:02}.mkv", file_id=str(i), size=500,
                 path=f"{root}/Test Work S01E{i:02}.mkv", relative_path=f"Test Work S01E{i:02}.mkv",
                 is_dir=False, sha1="a"*40) for i in range(1, 61)]
    token = "0123456789abcdef"
    jobs.update("resume-test", "completed", {"event_payload":{
        "chat_id": 10, "user_id": 2, "final_path": root,
        "caption_result":{"resume":token, "results_id":token, "pending":tree[42:],
                          "items":[{"status":"failed","reason":"no_match","video_path":tree[0]["path"]}]},
        "file_results":{"successful_files":[{"source_id":v["file_id"],"final_path":v["path"]} for v in tree]},
    }})
    feature = RenameFeature(config={}, host=object(), jobs=RenameJobStore(tmp_path / "rename.db"))
    feature._storage_value = AsyncMock(return_value={"file_id":"root", "is_dir":True})
    feature._inventory_file_tree = AsyncMock(return_value=tree)
    request = {"root_path":"resume " + token, "background":True, "resume":token, "chat_id":10, "user_id":2}
    async def scan(**kwargs):
        return await capability(feature, {"method":"scan_library", "payload":{**request, **kwargs}})
    with pytest.raises(FeatureError, match="owner"):
        await scan(user_id=99)
    assert feature._storage_value.await_count == 0
    page = await scan(limit=10)
    rest = await scan(limit=10, cursor=page["next_cursor"])
    assert [v["file_id"] for v in page["media"]+rest["media"]] == list(map(str, range(43,61)))
    assert feature._inventory_file_tree.await_count == 1
    result = await capability(feature, {"method":"caption_results", "context":{"caller_plugin_id":"caption"},
        "payload":{"token":token, "chat_id":10, "user_id":2, "page":1}})
    assert [r["reason"] for r in result["rows"][:2]] == ["no_match", "尚未处理"]
    assert result["has_more"] and result["can_resume"]
    assert len(jobs.caption_results(token, 10, 2, 2)["rows"]) == 9
    assert jobs.caption_results(token, 10, 3, 1) == {"rows": [], "has_more": False, "can_resume": False}
    tree[42]["sha1"] = "b"*40
    del tree[51]
    page = await scan(limit=10)
    rest = await scan(limit=10, cursor=page["next_cursor"])
    assert len(page["media"] + rest["media"]) == 16
    assert [r["file_id"] for r in page["media"] + rest["media"]] == [
        str(i) for i in range(43, 61) if i not in (43, 52)]
    assert set(page.get("changed", []) + rest.get("changed", [])) == {
        f"{root}/Test Work S01E43.mkv", f"{root}/Test Work S01E52.mkv"}
    assert page["total"] == rest["total"] == 18
    assert not rest["next_cursor"]
    feature._inventory_file_tree = AsyncMock(return_value=[])
    missing = await scan()
    assert missing["media"] == [] and len(missing["changed"]) == 18
    feature._inventory_file_tree = AsyncMock(side_effect=FeatureError("inventory_tree_incomplete", "incomplete"))
    with pytest.raises(FeatureError, match="incomplete"):
        await scan()


@async_test
async def test_retry_misses_and_unprocessed_episodes_once_after_organization(tmp_path):
    from telepiplex_rename.jobs import RenameJobStore
    from telepiplex_rename.caption_bridge import final_caption_result
    from telepiplex_rename.service import _caption_completion_note

    tree = [_bundled_node(f"Show.S02E{i:02}.mkv", str(i)) for i in range(1, 5)]
    # Out-of-order responses. Episode 2 was found, episode 3 never ran.
    response = {"status": "partial", "processed_count": 3, "incomplete": True, "results": [
        {"video_file_id": node["file_id"], "video_path": node["path"], "status": status}
        for node, status in ((tree[3], "unavailable"), (tree[1], "completed"), (tree[0], "no_match"))]}
    jobs = RenameJobStore(tmp_path / "jobs.db")
    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=AsyncMock(return_value=response)), jobs=jobs)
    event = DownloadCompletedEvent("", "/library", 1, "/tv", "Show", file_tree=tree)
    payload = {"media_metadata": contract("season")}
    await feature._prepare_caption(payload, event, "")
    result = payload["caption_result"]
    assert [p["file_id"] for p in result["pending"]] == ["3"]
    root = "/library/中文剧集 (2024) ⋯ English Series"
    organized = []
    for node in tree:
        name = node["name"].replace("Show.", "English Series ")
        organized.append({**node, "name": name, "relative_path": name, "path": f"{root}/{name}"})
    files = [{"source_id": item["file_id"], "final_path": item["path"]} for item in organized]
    assert "resume" not in final_caption_result(result, files[:-1], root)
    assert "resume" not in final_caption_result(result, files + [files[-1]], root)
    final = final_caption_result(result, files, root)
    token = final["resume"]
    saved = {"chat_id": 10, "user_id": 1, "final_path": root, "caption_result": final,
             "file_results": {"successful_files": files}}
    assert jobs.claim("retry")
    jobs.update("retry", "completed", {"event_payload": saved})
    note = _caption_completion_note({"event_payload": saved})
    assert "用 /caption 回复这条消息，继续补字幕" in note
    assert "3 个视频尚未补齐字幕" in note
    assert token not in note
    assert "unavailable" not in note
    finished = {"event_payload": saved, "organized": True, "cleanup_complete": True}
    note = _caption_completion_note(finished)
    assert "用 /caption 回复这条消息，查看字幕明细" in note
    assert token not in note
    details = jobs.caption_results(token, 10, 1, 1)
    assert details["can_resume"]
    assert "继续" not in _caption_completion_note({**finished, "cleanup_complete": False})
    assert token not in _caption_completion_note(finished, cancelled=True)
    rows = details["rows"]
    assert [r["status"] for r in rows] == ["unavailable", "no_match", "pending", "completed"]
    assert len({r["video_path"] for r in rows}) == 4
    feature._storage_value = AsyncMock(return_value={"file_id": "root", "is_dir": True})
    feature._inventory_file_tree = AsyncMock(return_value=organized)
    scan = await capability(feature, {"method": "scan_library", "payload": {
        "root_path": f"resume {token}", "background": True, "resume": token, "chat_id": 10, "user_id": 1}})
    assert [r["file_id"] for r in scan["media"]] == ["1", "3", "4"]
    assert feature._inventory_file_tree.await_count == 1


@async_test
async def test_invalid_batch_does_not_double_count_unacknowledged_rows():
    tree = [_bundled_node(f"Show.S02E{i:02}.mkv", str(i)) for i in range(1, 3)]
    row = {"video_path": tree[0]["path"], "video_file_id": "1", "status": "no_match"}
    host = SimpleNamespace(call_capability=AsyncMock(side_effect=[
        {"status": "partial", "processed_count": 2, "results": [row, row]},
        {"value": {"settled": True}},
    ]))
    feature = RenameFeature(config={}, host=host)
    feature._storage_value = AsyncMock(return_value={"file_id": "root", "is_dir": True})
    feature._inventory_file_tree = AsyncMock(return_value=tree)
    event = DownloadCompletedEvent("", "/library", 1, "/tv", "Show", file_tree=tree)
    data = {"media_metadata": contract("season"), "final_path": "/tv"}
    await feature._prepare_caption(data, event, "")
    result = data["caption_result"]
    assert len(result["pending"]) == 2 and result["processed_count"] == 0
    assert not result.get("items") and not result.get("retry") and not result.get("issue_counts")

def test_bare_ab_versions_require_download_selection():
    from telepiplex_rename.processor import plan_movie_targets
    event = DownloadCompletedEvent("", "/movies", 1, "/movies/Test.Work.2020", "Test.Work.2020")
    tree = [dict(name=f"{label}.mkv", path=f"{event.final_path}/{label}.mkv",
                 relative_path=f"{label}.mkv", file_id=label, size=1234, is_dir=False)
            for label in ("A", "B")]
    assert plan_movie_targets(event, {"english_title":"Test Work", "year":2020}, tree) == {}
    assert not plan_movie_targets(event, {"english_title":"Something Else", "year":2020}, tree)


@async_test
async def test_single_verified_receipt_only_refreshes_the_written_sidecar():
    video = dict(path="/download/Movie.mkv", relative_path="Movie.mkv", name="Movie.mkv",
                 size=100, file_id="v", is_dir=False, sha1="d"*40)
    sub = dict(path="/download/Movie.chi.srt", name="Movie.chi.srt", size=90,
               file_id="s", is_dir=False, sha1="c"*40)
    host = SimpleNamespace(call_capability=AsyncMock(return_value={"status":"completed",
        "processed_count":1, "added_count":1, "results":[{"video_path":video["path"], "status":"completed",
        "video_file_id":"v", "placements":[{**sub,"status":"placed","language":"chi"}]}]}))
    feature = RenameFeature(config={},host=host)
    feature._report_if_active = AsyncMock()
    async def read(method, path, **kwargs):
        assert kwargs == {"fresh":True}
        if method == "get_file_info_batch":
            assert path == [sub["path"]]
            return {sub["path"]:sub}
        return video
    feature._storage_value = AsyncMock(side_effect=read)
    event = DownloadCompletedEvent("", "/library", 1, video["path"], "Movie", file_tree=[video])
    await feature._prepare_caption({"final_path":video["path"]}, event, "")
    assert event.file_tree[-1]["bundled_video_id"] == "v"
    assert feature._storage_value.await_count == 2


@async_test
async def test_partial_nonprefix_receipts_exclude_only_the_acknowledged_file():
    from tests.test_feature_processor import series_contract_v2
    tree = [dict(path=f"/TV/Test.S01E{i:02}.mkv", relative_path=f"Test.S01E{i:02}.mkv",
                 name=f"Test.S01E{i:02}.mkv", file_id=str(i), is_dir=False, size=200)
            for i in (1,2,3)]
    calls = []
    async def caption(cap, method, payload, **kwargs):
        assert method == "prepare_download"
        calls.append([n["file_id"] for n in payload["file_tree"]])
        selected = payload["file_tree"][-1:]
        return {"status":"partial", "processed_count":1,
                "results":[{"video_path":n["path"], "video_file_id":n["file_id"], "status":"no_match",
                            "reason":"no_match","placements":[]} for n in selected]}
    feature = RenameFeature(config={}, host=SimpleNamespace(call_capability=caption))
    feature._report_if_active = AsyncMock()
    event = DownloadCompletedEvent("", "/TV", 1, "/TV", "Test", file_tree=tree)
    from telepiplex_plugin_sdk.media_metadata_v2 import build_media_metadata_v2_id
    metadata = series_contract_v2()
    metadata["scope"] = {"kind":"season", "season_number":1, "episode_number":None}
    metadata["metadata_id"] = build_media_metadata_v2_id(metadata)
    data = {"media_metadata":metadata,"job_id":"receipt-check","final_path":"/TV"}
    await feature._prepare_caption(data, event, "")
    assert calls == [["1","2","3"],["1","2"],["1"]]
    assert data["caption_result"]["processed_count"] == 3
    assert "pending" not in data["caption_result"]


def test_missing_language_explains_why_subtitles_were_skipped_without_exposing_task_code():
    from telepiplex_rename.service import _caption_completion_note, _caption_reply

    token = "a" * 16
    result = {"status": "partial", "issue_counts": {"original_language_unknown": 1},
              "retry": [{"file_id": "video"}], "resume": token, "results_id": token}
    outcome = {"organized": True, "cleanup_complete": True, "event_payload": {"caption_result": result}}
    assert _caption_completion_note(outcome).strip().splitlines() == [
        "原声语言未确认，暂未查找字幕。", "用 /caption 回复这条消息，继续补字幕。",
    ]
    assert _caption_reply(outcome) == ["resume", token]
    outcome["cleanup_complete"] = False
    assert _caption_reply(outcome) == ["results", token]
    assert "继续" not in _caption_completion_note(outcome)
    assert "/caption" not in _caption_completion_note(outcome, cancelled=True)
