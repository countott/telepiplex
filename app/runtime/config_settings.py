"""Finite Host settings, backed by the active package or shipped package metadata."""
from copy import deepcopy
from dataclasses import dataclass, field as hidden, replace
import json
from pathlib import Path
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

from app.runtime.central_config import CentralConfigError, _ABSENT, _get, _set, _equal, _mapped
from app.runtime.config_projection import ADAPTERS, GITHUB, ProjectionContract, invalid, project_feature_config
from app.runtime.config_role_edits import canonical_path, make_change, check_timeout_edit
from app.runtime.telegram_text import MODULE_NAMES


LABELS = {'directories': '115 目录与用途', 'shared_tmdb': '共享 TMDB 凭据',
          'caption_policy': '字幕开关与来源方案', 'caption_github': '字幕来源的 GitHub 设置',
          'caption_credentials': '字幕来源凭据', 'search_prowlarr': 'Prowlarr 连接与搜索参数',
          'search_wikipedia': 'Wikipedia', 'search_douban': '豆瓣', 'download_cleanup': '最小视频体积',
          'search_tvdb': 'TVDB 连接', 'search_anilist': 'AniList 连接',
          'search_tmdb_endpoint': 'TMDB 搜索接口', 'sync_plex': 'Plex 连接',
          'sync_fanart': 'Fanart 连接', 'rename_ai': 'AI 整理', 'download_connection': '115 服务连接',
          'runtime': '模块目录（重启后生效）'}
RECOVERY = {
    'repair_categories': ('category_folder',),
    'repair_caption': ('output_path','providers.local_archive.roots','providers.local_archive.mapping_file'),
    'repair_download': ('save_directories',),
    'repair_rename': ('unorganized_path','caption_enabled','category_folder'),
    'repair_sync': ('tmdb.api_key','category_folder'),
    'repair_search': ('metadata.tmdb.api_key','category_folder'),
}
# The order is the Host menu order. Sync still owns its legacy entry point.
HOST_MODULES = {key: MODULE_NAMES[key] for key in ('download', 'search', 'rename', 'caption')}
SHORTCUTS = {plugin + '_config': plugin for plugin in HOST_MODULES if plugin != 'download'}
NAVIGATION = {
    'search': ('search_prowlarr','shared_tmdb','search_tmdb_endpoint','search_tvdb','search_anilist',
               'search_wikipedia','search_douban','directories'),
    'sync': {'shared_tmdb','directories','sync_plex','sync_fanart'},
    'rename': ('rename_ai','directories','caption_policy'),
    'download': ('directories','download_cleanup','download_connection'),
    'caption': ('caption_policy','directories','caption_github','caption_credentials'),
}
FIELDS = {
    'search_prowlarr': tuple('search.prowlarr.' + name for name in (
        'base_url','api_key','timeout','indexer_timeout','status_timeout','indexer_ids',
        'first_wave_indexer_ids','wave_delay','result_limit','spec_timeout','public_magnet_metadata')),
    'search_tvdb': ('metadata.tvdb.base_url','metadata.tvdb.api_key','metadata.tvdb.subscriber_pin','metadata.tvdb.timeout','metadata.tvdb.enable'),
    'search_anilist': ('metadata.anilist.endpoint','metadata.anilist.timeout','metadata.anilist.enable'),
    'search_tmdb_endpoint': ('metadata.tmdb.base_url','metadata.tmdb.timeout','metadata.tmdb.enable'),
    'search_wikipedia': tuple('metadata.wikipedia.' + name for name in (
        'enable','languages','timeout','min_interval','max_queries','rate_limit_cooldown')),
    'search_douban': tuple('metadata.douban.' + name for name in (
        'enable','timeout','cache_ttl','max_concurrency','circuit_breaker_failures','circuit_breaker_seconds')),
    'sync_plex': ('plex.base_url','plex.token'), 'sync_fanart': ('fanart.api_key',),
    'rename_ai': ('ai.enable','ai.api_url','ai.api_key','ai.model'),
    'caption_policy': ('enabled','automatic','source_profile'),
    'caption_github': tuple(group+'.'+key for group in ('provider_defaults.github', *('providers.'+p for p in GITHUB))
                            for key in ('github_token','cache_ttl_seconds')),
    'caption_credentials': tuple('providers.'+p+'.'+k for p, keys in {
        'assrt':['token'], 'opensubtitles':['api_key','username','password','token'],
        'subdl':['api_key'], 'subsource':['api_key']}.items() for k in keys),
    'download_connection': ('base_url','passport_url','auth_mode','app_id'),
    'download_cleanup': ('minimum_video_size_mib',),
    'runtime': ('plugins.root','plugins.runtime_root'), **RECOVERY,
}

ADDRESS_FIELDS = {'base_url', 'api_url', 'endpoint', 'passport_url'}


def _parse_address(value):
    url = urlsplit(value)
    if (url.scheme not in ('https', 'http') or not url.hostname or url.username is not None
            or url.password is not None or any(c.isspace() for c in value)):
        raise ValueError('Invalid service address')
    _ = url.port
    return url


def display_address(value):
    """Only display an HTTP origin. Paths and queries may contain credentials."""
    try:
        url = _parse_address(value)
    except (ValueError, AttributeError, TypeError):
        return '格式无效'
    suffix = '/…' if url.path.strip('/') or url.query or url.fragment else ''
    return f'{url.scheme}://{url.netloc}{suffix}'


# Preserve the former Search editor's cross-provider selection without
# admitting credentials, URLs, directory roles or unrelated module settings.
SEARCH_PARAMETERS = {
    'search_prowlarr': tuple(name for name in FIELDS['search_prowlarr']
                             if name not in ('search.prowlarr.base_url','search.prowlarr.api_key')),
    'search_wikipedia': FIELDS['search_wikipedia'],
    'search_douban': FIELDS['search_douban'],
    'search_tvdb': ('metadata.tvdb.enable',),
    'search_tmdb_endpoint': ('metadata.tmdb.enable',),
    'search_anilist': ('metadata.anilist.enable',),
}


def load_descriptor():
    try:
        return json.loads(Path(__file__).with_name('config_settings.generated.json').read_text())
    except (OSError, ValueError):
        return {}


def contract_for(manager, plugin):
    if plugin != 'host':
        active = manager.store.active(plugin)
        if active is not None:
            return manager.store.config_defaults(active), manager.store.config_schema(active)
    descriptor = load_descriptor()
    try:
        row = descriptor['host'] if plugin == 'host' else descriptor['features'][plugin]
        if plugin != 'host' and not (row['version'] and row['config_schema_version']):
            raise KeyError
        return row['defaults'], row['schema']
    except (TypeError, KeyError):
        invalid('config_settings', 'Bundled configuration metadata unavailable')


def leaf_schema(schema, path):
    def resolve(node):
        seen = set()
        while isinstance(node, dict) and '$ref' in node:
            ref = node['$ref']
            if not isinstance(ref, str) or not ref.startswith('#/') or ref in seen:
                invalid('config_settings', 'Invalid bundled schema reference')
            seen.add(ref)
            target = schema
            for segment in ref[2:].split('/'):
                key = segment.replace('~1', '/').replace('~0', '~')
                if not isinstance(target, dict) or key not in target:
                    invalid('config_settings', 'Unknown bundled schema reference')
                target = target[key]
            if not isinstance(target, dict):
                invalid('config_settings', 'Invalid bundled schema reference')
            node = {**target, **{key: val for key, val in node.items() if key != '$ref'}}
        return node if isinstance(node, dict) else {}

    node = resolve(schema)
    for key in path:
        child = (node.get('items') if isinstance(key, int)
                 else node.get('properties', {}).get(key, node.get('additionalProperties')))
        node = resolve(child)
    return node if node.get('type') or node.get('enum') else None


@dataclass(frozen=True)
class Setting:
    target: str
    field: str
    schema: dict
    sensitive: bool
    status: str
    display: str
    version: int
    expected: object = hidden(repr=False)
    dependencies: dict = hidden(repr=False)

    def changed(self, value, reset):
        # An explicit override can equal today's default and still block inheritance.
        return not _equal(self.expected, _ABSENT if reset else value)


def _location(plugin, path, version, repair=False):
    if repair:
        return ('features',plugin,*path)
    if plugin == 'host':
        return path
    return (canonical_path if version == 3 else _mapped)(plugin, path)


def setting_rows(manager, target, *, document=None, contract=None):
    if target not in FIELDS:
        invalid('settings')
    repair = target in RECOVERY
    plugin = _source(target)
    defaults, schema = contract or contract_for(manager, plugin)
    doc = manager.store.central_config.read() if document is None else document
    version = doc.get('config_version', 1)
    if repair and version == 3:
        invalid('config_version')
    rows = []
    for name in FIELDS[target]:
        path = tuple(name.split('.'))
        shared_github = path[:2] == ('provider_defaults','github')
        if shared_github and version != 3:
            continue
        source = ('providers', GITHUB[0], path[-1]) if shared_github else path
        spec = leaf_schema(schema, source)
        if not spec:
            continue
        adapter_timeout = plugin == 'search' and path[0] == 'metadata' and path[1] in ADAPTERS and path[-1] == 'timeout'
        if adapter_timeout:
            from app.runtime.config_projection import timeout_bounds
            lo, hi = timeout_bounds(version == 3 and ProjectionContract(schema).extended_timeout)
            spec = {**spec, 'minimum': max(lo,spec.get('minimum',lo)), 'maximum': min(hi,spec.get('maximum',hi))}
        sensitive = bool(spec.get('writeOnly')) or path[-1] in {'api_key','subscriber_pin','token','password','github_token','username'}
        public = ('shared','category_folder') if target=='repair_categories' else _location(plugin,path,version,repair)
        raw = _get(doc, public)
        if repair and target!='repair_categories' and raw is _ABSENT and path in (('tmdb','api_key'),('metadata','tmdb','api_key'),('category_folder',)):
            continue
        inherited = target == 'caption_github' and not shared_github and version == 3
        status = ('匿名' if inherited and path[-1]=='github_token' and raw == '' else
                  '自定义' if raw is not _ABSENT else '继承共享设置' if inherited else '默认')
        value = raw
        if value is _ABSENT and inherited:
            value = _get(doc, ('features','caption','provider_defaults','github',path[-1]))
        if value is _ABSENT:
            value = _get(defaults,source)
        display = ('已配置' if value not in ('',None,_ABSENT) else '未配置') if sensitive else (
            '未配置' if value is _ABSENT else str(value))
        if not sensitive and path[-1] in ADDRESS_FIELDS and value not in ('',_ABSENT):
            display = display_address(value)
        if not sensitive and isinstance(value,(dict,list)):
            display='已配置（结构化值）'
            if name in ('metadata.wikipedia.languages','search.prowlarr.first_wave_indexer_ids') and isinstance(value,list):
                display=', '.join(map(str, value)) or '空'
            if repair and isinstance(value,list):
                if path[-1] in ('save_directories','category_folder'):
                    allowed=('kind','name','path','plex_library_id') if path[-1]=='category_folder' else ('name','path')
                    display=json.dumps([{k:r[k] for k in allowed if isinstance(r.get(k),str)}
                                        for r in value if isinstance(r,dict)],ensure_ascii=False)
                elif path[-1]=='roots' and all(isinstance(p,str) for p in value):
                    display=json.dumps(value,ensure_ascii=False)
        if (adapter_timeout and version!=3
            and type(value) in (float,int) and not spec['minimum']<=value<=spec['maximum']):
            display+=f'，实际 {min(spec["maximum"],max(spec["minimum"],value))}'
        if plugin == 'search' and name == 'search.prowlarr.result_limit':
            effective = ProjectionContract(schema).search_result_limit(value)
            if effective != value:
                display += f'，实际 {effective}'
        deps = {}
        if inherited:
            common = ('features','caption','provider_defaults','github',path[-1])
            deps[common] = _get(doc,common)
        rows.append(Setting(target,name,spec,sensitive,status,display,version,raw,deps))
    if not rows:
        invalid('config_settings', 'Section unavailable in this package')
    return rows


def _source(target):
    if target=='runtime':
        return 'host'
    if target=='repair_categories':
        return 'search'
    return target.split('_')[1] if target in RECOVERY else target.split('_')[0]


def _apply_field(before, after, current, schema, draft, value, reset):
    if (current is None or current.version != draft.version or current.schema!=draft.schema
        or not _equal(current.expected,draft.expected) or not _equal(current.dependencies,draft.dependencies)):
        raise CentralConfigError('config_conflict','Setting changed')
    repair = draft.target in RECOVERY
    plugin = _source(draft.target)
    path = tuple(current.field.split('.'))
    public = ('shared','category_folder') if draft.target=='repair_categories' else _location(plugin,path,current.version,repair)
    if not reset and not Draft202012Validator({**current.schema,'$defs':schema.get('$defs',{})}).is_valid(value):
        invalid('.'.join(public))
    if not reset and plugin=='host' and (not isinstance(value,str) or not value.startswith('/')):
        invalid('.'.join(public))
    if not reset and public[-1] in ADDRESS_FIELDS and value:
        try:
            _parse_address(value)
        except ValueError:
            invalid('.'.join(public))
    if reset:
        if current.expected is not _ABSENT:
            _set(after,public,_ABSENT)
            for i in range(len(public)-1, 1,-1):
                if _get(after,public[:i]) != {}:
                    break
                _set(after,public[:i],_ABSENT)
    else:
        _set(after,public,value)
    if plugin != 'host':
        contract = ProjectionContract(schema)
        delta = {}
        if not reset:
            _set(delta,path,value)
        check_timeout_edit(before,plugin,delta,contract,None)
        if public == ('features','download','save_directories') and current.version == 2 and not reset:
            from app.runtime.config_projection import cloud
            for item in value:
                raw = item['path']
                expected = cloud(raw, '.'.join(public), relative=True)
                legacy = cloud(raw.strip(), '.'.join(public), relative=True)
                if expected != legacy:
                    invalid('.'.join(public), 'The retained v2 consumer would change this path')
    return public, current.dependencies, plugin


def _prepare_fields(manager, entries, *, repair_only):
    before = manager.store.central_config.read()
    after = deepcopy(before)
    guards = {('config_version',)}
    consumers = set()
    seen = set()
    sections = {}
    contracts = {}

    def contract(plugin):
        if plugin not in contracts:
            contracts[plugin] = contract_for(manager, plugin)
        return contracts[plugin]

    for draft, value, reset in entries:
        if (draft.target in RECOVERY) != repair_only:
            invalid('recovery')
        source = contract(_source(draft.target))
        if draft.target not in sections:
            rows = setting_rows(manager, draft.target, document=before, contract=source)
            sections[draft.target] = {r.field: r for r in rows}
        current = sections[draft.target].get(draft.field)
        public, dependencies, plugin = _apply_field(before, after, current, source[1], draft, value, reset)
        if public in seen:
            invalid('recovery' if repair_only else 'settings')
        seen.add(public)
        guards.update((public,*dependencies))
        if plugin != 'host':
            consumers.update(('search','rename','sync') if draft.target=='repair_categories' else (plugin,))
    if not seen:
        invalid('settings')
    change = make_change(before,after,guards)
    if not change.changed_paths:
        return change
    from app.runtime.plugin_store import _validate
    for plugin in consumers:
        defaults,schema=contract(plugin)
        snapshot = project_feature_config(plugin, defaults, document=after, contract=ProjectionContract(schema))
        _validate(schema, snapshot, flat_search=plugin == 'search' and after.get('config_version') == 3)
    affected = set(change.affected_plugins) | consumers
    automatic = ('features', 'caption', 'automatic')
    if before.get('config_version') == 3 and automatic in seen and not _equal(_get(before, automatic), _get(after, automatic)):
        affected.add('rename')
    return replace(change, affected_plugins=tuple(sorted(affected)))


def prepare_setting(manager, draft, value, reset):
    prepare = prepare_repair if draft.target in RECOVERY else prepare_settings
    return prepare(manager, [(draft, value, reset)])


def prepare_settings(manager, entries, *, search_parameters=False):
    entries = tuple(entries)
    if search_parameters:
        if any(row.field not in SEARCH_PARAMETERS.get(row.target, ()) for row, _, _ in entries):
            invalid('search_parameters')
    elif len({row.target for row, _, _ in entries}) != 1 or entries[0][0].target not in FIELDS:
        invalid('settings')
    return _prepare_fields(manager, entries, repair_only=False)


def prepare_repair(manager, entries):
    return _prepare_fields(manager, entries, repair_only=True)
