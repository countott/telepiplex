"""Host-owned configuration interactions with real descriptors and a temporary config file."""
import asyncio

import pytest

from tests.test_host_settings import manager_with_settings
from tests.test_host_settings_review import panel


class Editor:
    def __init__(self, tmp_path, monkeypatch):
        self.manager = manager_with_settings(tmp_path, monkeypatch)
        self.update, self.context = panel(self.manager, monkeypatch)

    def open(self, plugin):
        from app.handlers.settings_editor import open_module
        asyncio.run(open_module(self.update, self.context, self.manager, plugin))

    @property
    def session(self):
        from app.handlers.shared_config_handler import host_draft
        return host_draft(self.update, self.context)

    def click(self, action):
        from app.handlers.shared_config_handler import shared_config_callback
        self.update.callback_query.data = 'host-config-shared:e:' + self.session['nonce'] + ':' + action
        asyncio.run(shared_config_callback(self.update, self.context))

    def field(self, target, name):
        self.click('open:' + target)
        self.select(name)

    def select(self, name):
        index = next(i for i, r in enumerate(self.session['rows']) if r.field == name)
        self.click('row' + str(index))

    def buttons(self):
        reply = self.update.callback_query.edit_message_text.await_args
        return {b.text: b.callback_data for row in reply.kwargs['reply_markup'].inline_keyboard for b in row}

    def press(self, callback):
        from app.handlers.shared_config_handler import shared_config_callback
        self.update.callback_query.data = callback
        asyncio.run(shared_config_callback(self.update, self.context))

    def enter(self, text):
        from app.handlers.shared_config_handler import shared_config_message
        self.update.effective_message.text = text
        asyncio.run(shared_config_message(self.update, self.context))

    def read(self):
        return self.manager.store.central_config.read().get('features', {})


def test_directory_removal_explains_scope_before_saving(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    store = editor.manager.store.central_config
    directory = {'name': '电影', 'path': '/电影'}
    store.commit(store.prepare_document_patch({'shared': {'directories': {'movies': directory}}}))
    editor.open('download')
    editor.field('directories', 'entity:movies')
    editor.press(editor.buttons()['移除目录配置'])
    text = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert '移除目录 movies' in text and '115 中的目录和文件都会保留' in text
    assert editor.buttons()['确认移除'].endswith(':save')
    editor.press(editor.buttons()['取消'])
    assert store.read()['shared']['directories']['movies'] == directory


def test_site_id_validation_repeats_the_accepted_format(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    editor.field('search_prowlarr', 'search.prowlarr.indexer_ids')
    editor.enter('1,wrong')
    text = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert '1,3' in text and '-2' in text and 'wrong' not in text
    assert editor.session['stage'] == 'edit'
    editor.enter('1,3')
    assert '确认保存 1 项' in editor.buttons()


def test_search_public_metadata_is_opt_in_and_shows_privacy_before_save(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    editor.press(editor.buttons()['Prowlarr 连接与搜索参数'])
    assert '单条片源规格补全超时（秒） · 默认（30）' in editor.buttons()
    editor.press(editor.buttons()['通过公共 P2P 补全磁力规格 · 默认（已停用）'])
    prompt = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert '公开站点' in prompt and '服务器 IP 和资源标识' in prompt
    editor.press(editor.buttons()['启用'])
    assert not editor.read()
    editor.press(editor.buttons()['确认保存 1 项'])
    assert editor.read() == {'search': {'prowlarr': {'public_magnet_metadata': True}}}
    editor.open('search')
    editor.press(editor.buttons()['Prowlarr 连接与搜索参数'])
    assert '通过公共 P2P 补全磁力规格 · 自定义（已启用）' in editor.buttons()


def test_search_parameters_keep_types_and_one_commit_across_providers(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    for section, field, text in (
        ('search_prowlarr', 'search.prowlarr.indexer_ids', '3,1,3'),
        ('search_prowlarr', 'search.prowlarr.first_wave_indexer_ids', '[3,1,3]'),
        ('search_prowlarr', 'search.prowlarr.wave_delay', '0.5'),
        ('search_wikipedia', 'metadata.wikipedia.languages', 'zh， en zh'),
        ('search_douban', 'metadata.douban.cache_ttl', '0'),
        ('search_anilist', 'metadata.anilist.enable', 'off'),
    ):
        editor.field(section, field)
        editor.enter(text)
        assert editor.session['stage'] == 'editor_confirm'
        editor.click('stage_provider')
        assert editor.read() == {}
    editor.click('save_providers')
    assert editor.session is None
    assert editor.read() == {'search': {
        'prowlarr': {'indexer_ids': '3,1', 'first_wave_indexer_ids': [3,1], 'wave_delay': 0.5},
        'metadata': {'wikipedia': {'languages': ['zh','en']}, 'douban': {'cache_ttl': 0},
                     'anilist': {'enable': False}},
    }}


def test_cancel_and_stale_provider_save_do_not_write(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    editor.field('search_prowlarr', 'search.prowlarr.timeout')
    for invalid in ('nan','inf','601','NaN','1e999'):
        editor.enter(invalid)
        assert editor.session['stage'] == 'edit'
    editor.enter('102')
    editor.click('stage_provider')
    editor.click('cancel')
    assert editor.session is None
    editor.open('search')
    editor.click('save_providers')
    assert not editor.read()


def test_provider_staging_refuses_foreign_and_secret_fields(tmp_path, monkeypatch):
    from app.runtime.central_config import CentralConfigError
    from app.runtime.config_settings import setting_rows
    editor = Editor(tmp_path, monkeypatch)
    for target, name in [('search_prowlarr','search.prowlarr.api_key'), ('caption_policy','source_profile')]:
        row = next(r for r in setting_rows(editor.manager,target) if r.field == name)
        with pytest.raises(CentralConfigError) as rejected:
            asyncio.run(editor.manager.save_search_parameters([(row,'secret',False)]))
        assert rejected.value.details['config_error_paths'] == ['search_parameters']
    assert not editor.read()


def test_stale_provider_edit_cannot_commit_other_provider_fields(tmp_path, monkeypatch):
    from app.runtime.config_settings import setting_rows
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    for section, field, value in [('search_prowlarr', 'search.prowlarr.timeout', '85'),
                                  ('search_douban', 'metadata.douban.max_concurrency', '2')]:
        editor.field(section, field)
        editor.enter(value)
        editor.click('stage_provider')
    current = next(row for row in setting_rows(editor.manager,'search_prowlarr')
                   if row.field == 'search.prowlarr.timeout')
    asyncio.run(editor.manager.save_setting(current, 92))
    editor.click('save_providers')
    assert editor.read() == {'search': {'prowlarr': {'timeout': 92}}}


def test_download_threshold_confirm_cancel_and_reopen(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('download')
    editor.field('download_cleanup', 'minimum_video_size_mib')
    for invalid in ('-1', '10241', 'true', '1.5'):
        editor.enter(invalid)
        assert editor.session['stage'] == 'edit'
    editor.enter('500')
    editor.click('back')
    assert editor.session['stage'] == 'rows'
    editor.click('back')
    assert editor.session['stage'] == 'module'
    assert not editor.read()
    editor.field('download_cleanup', 'minimum_video_size_mib')
    editor.enter('0')
    editor.click('save')
    assert editor.session is None
    assert editor.read() == {'download': {'minimum_video_size_mib': 0}}


def test_basic_entry_returns_to_same_menu_and_dash_keeps_search_secret(tmp_path, monkeypatch):
    from app.handlers.shared_config_handler import shared_config_callback
    editor = Editor(tmp_path, monkeypatch)
    asyncio.run(shared_config_callback(editor.update, editor.context))
    assert editor.session['target'] == 'basic'
    editor.field('search_prowlarr', 'search.prowlarr.api_key')
    editor.enter('-')
    assert editor.session['stage'] == 'rows'
    editor.click('back')
    assert editor.session['target'] == 'basic'
    editor.click('open:shared_tmdb')
    editor.click('tmdb')
    editor.enter('temporary-private-token')
    assert editor.session['stage'] == 'confirm'
    old_id = editor.session['confirm_id']
    editor.click('back')
    assert editor.session['target'] == 'shared_tmdb'
    editor.update.callback_query.data = 'host-config-shared:confirm:' + old_id
    asyncio.run(shared_config_callback(editor.update, editor.context))
    assert 'shared' not in editor.manager.store.central_config.read()
    assert not editor.read()


def test_profile_and_boolean_buttons_use_schema_and_host_confirmation(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('caption')
    editor.field('caption_policy', 'source_profile')
    editor.enter('unknown')
    assert '精简常用' in editor.buttons() and '全部来源' in editor.buttons()
    editor.click('profile:unknown')
    assert editor.session['stage'] == 'edit'
    editor.click('profile:all')
    assert not editor.read()
    editor.click('save')
    assert editor.read() == {'caption': {'source_profile': 'all'}}
    editor.open('search')
    editor.field('search_tmdb_endpoint','metadata.tmdb.enable')
    editor.click('bool:off')
    editor.click('save')
    assert editor.read()['search'] == {'metadata': {'tmdb': {'enable': False}}}


def test_rename_secret_back_cancel_and_expired_panel(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('rename')
    editor.field('rename_ai', 'ai.api_key')
    editor.enter('secret-example')
    assert 'secret-example' not in str(editor.update.callback_query.edit_message_text.await_args_list)
    editor.click('cancel')
    assert not editor.read()
    editor.open('rename')
    editor.session['expires'] = 0
    editor.click('open:rename_ai')
    assert editor.session is None
    assert not editor.read()


def test_group_preview_reedit_and_repeated_confirm_commit_once(tmp_path, monkeypatch):
    from unittest.mock import patch
    from app.runtime import config_settings
    editor = Editor(tmp_path, monkeypatch)
    editor.open('rename')
    editor.field('rename_ai', 'ai.api_key')
    editor.enter('private-test-key')
    old_save = editor.buttons()['确认保存 1 项']
    editor.select('ai.model')
    editor.enter('draft')
    editor.select('ai.model')
    editor.enter('final-model')
    editor.select('ai.enable')
    editor.click('bool:off')
    buttons = editor.buttons()
    assert sum('待保存' in name for name in buttons) == 3
    assert '取消全部修改' in buttons
    assert all(len(data.encode()) <= 64 for data in buttons.values())
    preview = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert 'final-model' in preview and 'draft' not in preview and '隐藏' in preview
    assert 'private-test-key' not in str(editor.update.callback_query.edit_message_text.await_args_list)
    editor.press(old_save)
    editor.press('host-config-shared:go:directories')
    assert len(editor.session['edits']) == 3 and not editor.read()
    central = editor.manager.store.central_config
    with (patch.object(central, 'commit', wraps=central.commit) as commit,
          patch.object(config_settings, 'contract_for', wraps=config_settings.contract_for) as contract):
        editor.press(buttons['确认保存 3 项'])
        editor.press(buttons['确认保存 3 项'])
        commit.assert_called_once()
        contract.assert_called_once_with(editor.manager, 'rename')
    assert editor.read() == {'rename': {'ai': {'model': 'final-model', 'api_key': 'private-test-key', 'enable': False}}}


@pytest.mark.parametrize('action', ['cancel', 'quit', 'expire'])
def test_whole_draft_discard_also_invalidates_save(tmp_path, monkeypatch, action):
    from app.handlers.config_handler import quit_config_conversation
    editor = Editor(tmp_path, monkeypatch)
    editor.open('caption')
    editor.field('caption_policy', 'source_profile')
    editor.click('profile:all')
    editor.select('automatic')
    editor.click('bool:off')
    save = editor.buttons()['确认保存 2 项']
    if action == 'expire':
        editor.session['expires'] = 0
    elif action == 'quit':
        asyncio.run(quit_config_conversation(editor.update, editor.context))
    else:
        editor.press(editor.buttons()['取消全部修改'])
    editor.press(save)
    assert editor.session is None and not editor.read()


def test_reset_undo_invalid_group_retry_and_no_secret_in_preview(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    central = editor.manager.store.central_config
    original = {'model': 'old-model', 'api_key': 'old-secret'}
    central.commit(central.prepare_patch('rename', {'ai': original}))
    editor.open('rename')
    editor.field('rename_ai', 'ai.model')
    editor.click('reset')
    editor.select('ai.api_key')
    editor.enter('clear')
    editor.select('ai.api_url')
    editor.enter('https://user:url-secret@example.org/?k=secret-query')
    editor.click('save')
    assert editor.read()['rename']['ai'] == original
    assert len(editor.session['edits']) == 3
    notice = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert 'API 地址有误，请修改后再保存。' in notice
    assert '待保存 3 项' in notice
    assert 'ai.api_url' not in notice
    editor.select('ai.api_url')
    editor.click('undo')
    assert '确认保存 2 项' in editor.buttons()
    editor.select('ai.api_key')
    editor.click('back')
    editor.select('ai.api_url')
    editor.enter('https://example.org/private-path?k=secret-query')
    assert 'https://example.org' in editor.update.callback_query.edit_message_text.await_args.args[0]
    editor.click('save')
    assert editor.read()['rename']['ai'] == {'api_key': '', 'api_url': 'https://example.org/private-path?k=secret-query'}
    editor.open('rename')
    editor.field('rename_ai', 'ai.api_url')
    rendered = str(editor.update.callback_query.edit_message_text.await_args_list)
    assert not any(value in rendered for value in ('old-secret', 'url-secret', 'secret-query', 'private-path'))


def test_revert_and_mixed_group_are_not_submitted(tmp_path, monkeypatch):
    from app.runtime.config_settings import setting_rows
    from app.runtime.central_config import CentralConfigError
    editor = Editor(tmp_path, monkeypatch)
    editor.open('search')
    editor.field('search_prowlarr', 'search.prowlarr.api_key')
    editor.enter('private-key')
    editor.select('search.prowlarr.timeout')
    editor.enter('99')
    assert '选择其他来源' not in editor.buttons()
    editor.click('stage_provider')
    assert editor.session['target'] == 'search_prowlarr'
    editor.select('search.prowlarr.api_key')
    editor.enter('-')
    assert len(editor.session['edits']) == 2
    entries = list(editor.session['edits'].values())
    other = setting_rows(editor.manager, 'search_douban')[0]
    for invalid in ([], entries + [(other, False, False)], entries * 2):
        with pytest.raises(CentralConfigError):
            asyncio.run(editor.manager.save_settings(invalid))
    editor.select('search.prowlarr.api_key')
    editor.click('reset')
    editor.select('search.prowlarr.timeout')
    editor.click('reset')
    assert not any('确认保存' in label for label in editor.buttons())
    editor.click('save')
    assert not editor.read()


def test_reediting_after_external_change_retains_first_baseline(tmp_path, monkeypatch):
    editor = Editor(tmp_path, monkeypatch)
    editor.open('download')
    editor.field('download_connection', 'app_id')
    editor.enter('one')
    editor.select('auth_mode')
    editor.enter('scan')
    central = editor.manager.store.central_config
    central.commit(central.prepare_patch('download', {'app_id': 'external'}))
    editor.select('app_id')
    editor.enter('two')
    editor.click('save')
    assert editor.read() == {'download': {'app_id': 'external'}}
    assert editor.session is None
    assert '编辑期间已变化' in editor.update.callback_query.edit_message_text.await_args.args[0]


def test_basic_group_saves_shared_github_inheritance_and_anonymous_override_together(tmp_path, monkeypatch):
    from app.handlers.settings_editor import open_basics
    editor = Editor(tmp_path, monkeypatch)
    central = editor.manager.store.central_config
    central.commit(central.prepare_patch('caption', {'providers': {'nekomoe': {'github_token': 'old-override'}}}))
    asyncio.run(open_basics(editor.update, editor.context))
    editor.field('caption_github', 'provider_defaults.github.github_token')
    editor.enter('new-shared-token')
    editor.select('providers.nekomoe.github_token')
    editor.click('reset')
    editor.select('providers.mingy.github_token')
    editor.enter('clear')
    summary = editor.update.callback_query.edit_message_text.await_args.args[0]
    assert '使用共享设置' in summary and '清空并匿名访问' in summary
    assert 'old-override' not in summary and 'new-shared-token' not in summary
    editor.press(editor.buttons()['确认保存 3 项'])
    assert editor.read()['caption'] == {
        'provider_defaults': {'github': {'github_token': 'new-shared-token'}},
        'providers': {'mingy': {'github_token': ''}},
    }
