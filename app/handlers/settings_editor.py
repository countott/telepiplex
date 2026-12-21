"""Telegram screens for the finite Host settings and directory editors."""
import json
import math
import re
import secrets
import time
from jsonschema import Draft202012Validator
from telegram.ext import ConversationHandler
from app.handlers.shared_config_handler import (
    CONFIG_SHARED, _owner, _session, _show, begin_config_save, central_config_saved_feedback,
    clear_host_draft, config_result_uncertain, finish_config_save, host_draft, remember_config_result, set_host_draft,
)
from app.runtime.config_settings import (
    ADDRESS_FIELDS, HOST_MODULES, LABELS, NAVIGATION, RECOVERY, SEARCH_PARAMETERS, display_address, setting_rows,
)
from app.runtime.directory_settings import directory_rows, ROLES

HINT = {
    'new': '{"id":"movies","name":"电影","path":"/电影"}',
    'manual_downloads':'[{"directory_id":"movies","label":"电影"}]\n按菜单顺序列出目录。省略 label 时显示目录名称。',
    'unorganized_inventory':'{"directory_id":"extra"}\n发送 null 停用额外扫描目录。',
    'standalone_subtitles':'{"directory_id":"subs"}',
    'media_categories':'请保留全部四个分类。每项填写 directory_id 和 plex_library_id，省略 label 时显示目录名称。',
    'media_category_order':'["live_action_movie","animated_movie","live_action_series","animated_series"]\n按需要调整这四个分类的顺序。',
}

FIELD_LABELS = {
    'enable':'启用','enabled':'允许使用字幕服务','automatic':'下载后自动补字幕',
    'api_key':'API Key','token':'Token','subscriber_pin':'订阅 PIN','github_token':'GitHub Token',
    'cache_ttl_seconds':'缓存时间（秒）','base_url':'服务地址','passport_url':'授权服务地址',
    'api_url':'API 地址','endpoint':'接口地址','timeout':'请求超时（秒）','app_id':'应用 ID',
    'auth_mode':'授权方式','model':'模型','username':'用户名','password':'密码',
    'root':'模块安装目录','runtime_root':'运行时目录',
    'minimum_video_size_mib':'最小视频体积（MiB）','source_profile':'字幕来源方案',
    'languages':'语言顺序','indexer_ids':'启用站点 ID','first_wave_indexer_ids':'优先站点 ID',
    'indexer_timeout':'单个站点超时（秒）','status_timeout':'站点状态查询超时（秒）',
    'wave_delay':'分批搜索间隔（秒）','result_limit':'每个分辨率页最多显示的片源数',
    'min_interval':'最短请求间隔（秒）','max_queries':'最多查询次数',
    'rate_limit_cooldown':'限流后等待时间（秒）','cache_ttl':'缓存时间（秒）',
    'max_concurrency':'同时请求数上限','circuit_breaker_failures':'连续失败几次后暂停',
    'circuit_breaker_seconds':'暂停时间（秒）',
    'category_folder':'分类目录','save_directories':'下载目录','output_path':'字幕保存目录',
    'unorganized_path':'待整理目录','caption_enabled':'自动补字幕',
    'roots':'本地字幕目录','mapping_file':'字幕映射文件',
}


def _label(row):
    parts=row.field.split('.')
    label=FIELD_LABELS.get(parts[-1],row.schema.get('title') or parts[-1])
    if parts[0]=='providers':
        return parts[1]+' · '+label
    if parts[0]=='provider_defaults':
        return '共享 · '+label
    return label


def _input_hint(row):
    spec = row.schema
    if row.field.endswith('indexer_ids'):
        extra = '发送 -2 使用全部站点。' if row.field.endswith('.indexer_ids') else '发送 clear 清空优先站点。'
        return '站点 ID 用逗号分隔，如 1,3。' + extra
    if row.field.endswith('.languages'):
        return '按优先级输入语言代码，如 zh,en。'
    if row.field == 'source_profile' and {'balanced', 'all'}.issubset(spec.get('enum', ())):
        return '精简常用：按作品筛选\n全部来源：尝试所有适用的已启用来源'
    if row.field == 'search.prowlarr.public_magnet_metadata' and spec.get('description'):
        return spec['description']
    if spec.get('type') == 'boolean':
        return '也可发送 true 或 false。'
    if row.sensitive:
        clear = 'clear 改为匿名访问' if row.dependencies else 'clear 清空'
        return f'输入新值（不回显）· {clear}'
    if spec.get('enum'):
        return '可输入 ' + ' 或 '.join(map(str, spec['enum'])) + '。'
    if row.field.split('.')[-1] in ADDRESS_FIELDS:
        return '输入完整地址（http:// 或 https://）。'
    kind = {'integer': '整数', 'number': '数值', 'array': 'JSON 数组',
            'object': 'JSON 对象'}.get(spec.get('type'), '文本')
    low, high = spec.get('minimum'), spec.get('maximum')
    if low is not None and high is not None:
        hint = f'请输入 {low} 到 {high} 之间的{kind}。'
    elif low is not None:
        hint = f'请输入不小于 {low} 的{kind}。'
    elif high is not None:
        hint = f'请输入不大于 {high} 的{kind}。'
    else:
        hint = f'请输入{kind}。'
    if row.field == 'minimum_video_size_mib':
        hint += '\n小于此值的视频会被删除。全部不达标时不删除。'
    return hint


def _new(update,context,target):
    from app.handlers.plugin_handler import retire_feature_settings
    retire_feature_settings(update,context)
    session = {'owner':_owner(update),'expires':time.monotonic()+1800,'target':target,
               'nonce':secrets.token_hex(5),'stage':'rows'}
    set_host_draft(update, context, session)
    return session


def _button(session,text,action):
    return (text,'e:'+session['nonce']+':'+action)


def _input_buttons(session, row):
    buttons = []
    if row.field == 'source_profile' and {'balanced', 'all'}.issubset(row.schema.get('enum', ())):
        buttons.append([_button(session, '精简常用', 'profile:balanced'),
                        _button(session, '全部来源', 'profile:all')])
    elif row.schema.get('type') == 'boolean':
        buttons.append([_button(session, '启用', 'bool:on'), _button(session, '停用', 'bool:off')])
    buttons.append([_button(session, '使用共享设置' if row.dependencies else '恢复默认', 'reset')])
    return buttons


def navigation(session):
    buttons = []
    if session.get('edits'):
        if session['stage'] == 'edit':
            buttons.append(_button(session, '返回', 'back'))
        elif session['stage'] == 'editor_confirm' and len(session['edits']) == 1 and not session.get('cross_provider'):
            buttons.append(_button(session, '撤销本项', 'back'))
        return buttons + [_button(session, '取消全部修改', 'cancel')]
    if session.get('module') or session.get('target') == 'basic':
        buttons.append(_button(session, '返回', 'back'))
    buttons.append(_button(session, '退出', 'cancel'))
    return buttons


async def open_basics(update, context):
    s = _new(update, context, 'basic')
    s['stage'] = 'choose'
    buttons = [[_button(s, label, 'open:' + target)] for target, label in LABELS.items()]
    buttons += [[('迁移诊断与修复', 'go:migration')], navigation(s)]
    await _show(update, '基础配置 · 可在安装模块前设置', buttons)
    return CONFIG_SHARED


async def open_module(update, context, manager, plugin, *, provider_edits=None, notice=''):
    """Render an ordinary settings menu without binding a Feature session."""
    context.user_data.pop('host_config_plugins', None)
    s = _new(update, context, 'module')
    s.update(module=plugin, stage='module')
    text = HOST_MODULES[plugin] + '设置'
    sections = NAVIGATION[plugin]
    if provider_edits:
        s.update(edits=provider_edits, cross_provider=True)
        sections = SEARCH_PARAMETERS
        text = (notice or '其他来源') + '\n' + _summary(s)
    buttons = [[_button(s, LABELS[target], 'open:' + target)] for target in sections]
    if provider_edits:
        buttons.append([_button(s, f'确认保存 {len(provider_edits)} 项', 'save_providers')])
    if plugin == 'download':
        buttons.insert(0, [_button(s, '115 授权', 'authorize')])
        try:
            current = manager.store.central_config.read().get('features', {}).get('download', {})
            text += '\n授权：' + ('已配置' if current.get('access_token') and current.get('refresh_token') else '未配置')
        except Exception:
            text += '\n暂时无法读取授权状态。'
    await _show(update, text, buttons + [navigation(s)])
    return CONFIG_SHARED


async def _directory_panel(update, session, text, buttons, *, fresh=False):
    # At most 1,800 Unicode code points (3,600 UTF-16 units) per body,
    # leaving room for both page counts. Keep the exact text inspectable.
    pages = [text[i:i+1800] for i in range(0,len(text),1800)] or ['']
    choices = [[(label[:64], action.split(':',2)[2]) for label,action in row] for row in buttons]
    session['directory_panel'] = dict(pages=pages,choices=choices,text_index=0,choice_index=0)
    return await _render_directory_page(update,session,fresh=fresh)


async def _render_directory_page(update, session, *, fresh=False):
    panel=session['directory_panel']
    pages,choices=panel['pages'],panel['choices']
    text_index,choice_index=panel['text_index'],panel['choice_index']
    session['nonce']=secrets.token_hex(5)
    text=pages[text_index]
    start=12*choice_index
    rows=[[_button(session,label,action) for label,action in row] for row in choices[start:start+12]]
    for prefix,label,index,total in (
        ('text','内容',text_index,len(pages)), ('choices','选项',choice_index,max(1,(len(choices)+11)//12))
    ):
        if total<=1:
            continue
        text+=f'\n{label} {index+1}/{total}'
        controls=[]
        if index>0:
            controls.append(_button(session,label+'上一页',prefix+'-'))
        if index+1<total:
            controls.append(_button(session,label+'下一页',prefix+'+'))
        rows.append(controls)
    await _show(update,text,rows+[navigation(session)],fresh=fresh)
    return CONFIG_SHARED


def _display_value(row, value):
    text = str(value)
    if not row.sensitive:
        if row.schema.get('type') == 'boolean':
            return {'True': '已启用', 'False': '已停用'}.get(text, text)
        if row.field == 'source_profile':
            return {'balanced': '精简常用', 'all': '全部来源'}.get(text, text)
        if row.field == 'search.prowlarr.indexer_ids' and text == '-2':
            return '全部站点'
    return text


def _setting_buttons(session):
    pending = session.get('repairs') or session.get('edits', {})
    rows = []
    for index, row in enumerate(session['rows']):
        suffix = '待保存' if (row.target,row.field) in pending else row.status+'（'+_display_value(row, row.display)[:54]+'）'
        rows.append([_button(session, _label(row)+' · '+suffix, 'row'+str(index))])
    if session.get('repairs'):
        rows.append([_button(session,'确认保存 '+str(len(pending))+' 项修复','save_repairs')])
        rows.append([_button(session,'修复其他分组','repair_groups')])
    return rows


def _preview(row, value, reset):
    if reset:
        return '使用共享设置' if row.dependencies else '恢复默认'
    if row.sensitive:
        if value:
            return '已修改（隐藏）'
        return '清空并匿名访问' if row.dependencies else '清空'
    if row.field.split('.')[-1] in ADDRESS_FIELDS:
        return display_address(value) if value else '清空地址'
    if isinstance(value, list):
        return ', '.join(map(str, value)) or '空'
    return _display_value(row, value) or '空'


def _short(value):
    text = ' '.join(value.splitlines())
    return text[:23] + '…' if len(text) > 24 else text


def _summary(session):
    edits = session['edits']
    lines = [f'待保存 {len(edits)} 项']
    for row, value, reset in edits.values():
        prefix = LABELS[row.target] + ' · ' if session.get('cross_provider') else ''
        label = _short(prefix + _label(row))
        display = _display_value(row, row.display)
        before = _short(row.status + ' ' + display if row.status == '默认' else display)
        after = _short(_preview(row, value, reset))
        lines.append(f'• {label}：{before} → {after}')
    return '\n'.join(lines)


def _can_switch_provider(session):
    return (session.get('module') == 'search' and session.get('edits')
            and all(field in SEARCH_PARAMETERS.get(target, ()) for target, field in session['edits']))


async def _settings_panel(update, session, notice='', *, fresh=False):
    edits = session.get('edits', {})
    session.pop('row', None)
    session.update(stage='editor_confirm' if edits else 'rows', nonce=secrets.token_hex(5))
    text = LABELS[session['target']]
    buttons = []
    if notice:
        text += '\n' + notice
    if edits:
        text += '\n' + _summary(session)
        buttons.append([_button(session, f'确认保存 {len(edits)} 项', 'save')])
        if _can_switch_provider(session):
            buttons.append([_button(session, '选择其他来源', 'stage_provider')])
    buttons.extend(_setting_buttons(session))
    await _show(update, text, buttons + [navigation(session)], fresh=fresh)
    return CONFIG_SHARED


async def _stage_setting(update, session, value, *, reset=False):
    if session['target'] in RECOVERY:
        return await _stage_repair(update, session, value, reset=reset)
    row = session['row']
    edits = session.setdefault('edits', {})
    key = (row.target, row.field)
    if row.changed(value, reset):
        edits[key] = (row, value, reset)
        return await _settings_panel(update, session)
    edits.pop(key, None)
    return await _settings_panel(update, session, '本项与原配置一致。')


async def _stage_repair(update, session, value, reset=False):
    row = session['row']
    pending = session.setdefault('repairs', {})
    key = (row.target,row.field)
    # Revisiting an edited field retains its original compare-and-swap baseline.
    original = pending[key][0] if key in pending else row
    pending[key] = (original, value, reset)
    session.update(stage='rows', nonce=secrets.token_hex(5))
    await _show(update, '修复待保存',
                _setting_buttons(session)+[[_button(session,'取消','cancel')]])
    return CONFIG_SHARED


async def open_section(update,context,manager,target, *, fresh=False, module=None, provider_edits=None, notice=''):
    s = _new(update,context,target)
    if module:
        s['module'] = module
    buttons = []
    try:
        if target == 'migration':
            status = manager.migration_status()
            text = '配置迁移\n当前主文件版本：'+str(manager.store.central_config.read().get('config_version',1))
            for key,label in [('blockers','阻塞字段'),('notices','迁移提示')]:
                text += '\n'+label+'：'+('、'.join(status.get(key,[])) or '无')
            buttons = [[_button(s,'只运行预检','preview'),_button(s,'重新预检并迁移','retry')], [('修复原配置','go:recovery')]]
        elif target == 'recovery':
            text='请先修复冲突的设置，再返回“迁移诊断”重新预检。选择“恢复默认”可移除模块中重复的值。'
            buttons=[[(key.split('_')[1],'go:'+key)] for key in RECOVERY if key!='repair_categories'] if manager.store.central_config.read().get('config_version')!=3 else []
            buttons+=[[('公共凭据','go:shared_tmdb')],[('目录','go:directories')],[('迁移诊断','go:migration')]]
        elif target == 'shared_tmdb':
            text = LABELS.get(target,'迁移修复：'+target)
            buttons = [[_button(s,'编辑 API Read Access Token','tmdb')]]
        elif target == 'directories':
            doc = manager.store.central_config.read()
            rows = directory_rows(doc)
            text = LABELS[target]+'\n改目录影响所有引用。只改一处，请选对应用途。'
            if not rows:
                text += '\n主配置尚未迁移，可以编辑原配置后重试。'
                buttons = [[('原四分类与 Plex 库','go:repair_categories')],[('其他原配置','go:recovery')]]
            else:
                s['rows'] = rows
                buttons = [[_button(s,r.field[7:] if r.field.startswith('entity:') else r.display,'row'+str(i))]
                           for i,r in enumerate(rows)]
                return await _directory_panel(update,s,text,buttons,fresh=fresh)
        else:
            rows = setting_rows(manager,target)
            if provider_edits:
                s.update(edits=provider_edits, cross_provider=True)
                rows = [row for row in rows if row.field in SEARCH_PARAMETERS[target]]
            s['rows'] = rows
            if target in RECOVERY:
                text = '迁移修复：' + target
                buttons = _setting_buttons(s)
    except Exception:
        if provider_edits:
            return await open_module(update, context, manager, module, provider_edits=provider_edits,
                                     notice='该分组暂时不可用，已保留其他修改。')
        clear_host_draft(update, context)
        await _show(update,'无法打开这组设置。请检查 config.yaml 和模块版本后再试。')
        return ConversationHandler.END
    if 'rows' in s and target not in RECOVERY:
        return await _settings_panel(update, s, fresh=fresh)
    if notice:
        text = notice + '\n' + text
    await _show(update,text,buttons+[navigation(s)],fresh=fresh)
    return CONFIG_SHARED


async def editor_action(update,context,manager,action):
    s = _session(update,context)
    bits = action.split(':',2)
    if not s or len(bits)!=3 or bits[1]!=s.get('nonce'):
        await _show(update,'旧配置按钮已失效。请使用当前配置面板。',fresh=True)
        return CONFIG_SHARED if s else ConversationHandler.END
    op = bits[2]
    module = s.get('module')
    staged = s.get('edits', {})
    if s['stage'] == 'saving':
        return CONFIG_SHARED
    if s['target'] == 'basic' and s['stage'] == 'choose' and op.startswith('open:') and op[5:] in LABELS:
        return await open_section(update, context, manager, op[5:], module='basic')
    if op == 'back' and staged:
        if s['stage'] == 'edit':
            return await _settings_panel(update, s)
        if s['stage'] == 'editor_confirm' and len(staged) == 1 and not s.get('cross_provider'):
            staged.clear()
            return await _settings_panel(update, s, '已撤销本项。')
        return CONFIG_SHARED
    if op == 'back' and (s['target'] == 'basic' or s['stage'] == 'module'):
        from app.handlers.config_handler import _show_config_menu
        return await _show_config_menu(update, context, edit=True)
    if module and op == 'back':
        if s['stage'] == 'rows':
            if module == 'basic':
                return await open_basics(update, context)
            return await open_module(update, context, manager, module)
        return await open_section(update, context, manager, s['target'], module=module)
    if module and s['stage'] == 'module':
        sections = SEARCH_PARAMETERS if staged else NAVIGATION[module]
        if op.startswith('open:') and op[5:] in sections:
            return await open_section(update, context, manager, op[5:], module=module, provider_edits=staged)
        if op == 'save_providers' and staged:
            s['stage'], op = 'editor_confirm', 'save'
        if op == 'authorize' and module == 'download':
            from app.handlers.config_handler import _dispatch_config
            return await _dispatch_config('download', update, context, authorize=True)
    if s['target']=='directories' and 'directory_panel' in s and op in ('text+','text-','choices+','choices-'):
        panel=s['directory_panel']
        axis='text_index' if op.startswith('text') else 'choice_index'
        count=len(panel['pages']) if axis=='text_index' else (len(panel['choices'])+11)//12
        index=panel[axis]+(1 if op.endswith('+') else -1)
        if 0<=index<count:
            panel[axis]=index
        return await _render_directory_page(update,s)
    if op=='cancel':
        clear_host_draft(update, context)
        await _show(update,'已退出配置。')
        return ConversationHandler.END
    if s['stage']=='rows' and s['target'] in RECOVERY and s.get('repairs'):
        if op=='repair_groups':
            s['nonce']=secrets.token_hex(5)
            await _show(update,'选择其他修复字段。',[
                [_button(s,target.split('_')[1], 'group:'+target)] for target in RECOVERY
            ]+[[_button(s,'取消','cancel')]])
            return CONFIG_SHARED
        if op.startswith('group:') and op[6:] in RECOVERY:
            target=op[6:]
            try:
                rows=setting_rows(manager,target)
            except Exception:
                await _show(update,'该分组没有可修复字段。',[[_button(s,'返回分组','repair_groups')]])
                return CONFIG_SHARED
            s.update(target=target, rows=rows, nonce=secrets.token_hex(5))
            await _show(update,'选择修复字段。',_setting_buttons(s)+[[_button(s,'取消','cancel')]])
            return CONFIG_SHARED
        if op=='save_repairs':
            s['stage']='editor_confirm'
            op='save'
    if s['stage']=='rows' and s['target']=='shared_tmdb' and op=='tmdb':
        from app.handlers.shared_config_handler import shared_config_callback
        s.update(stage='choose',nonce=secrets.token_hex(5))
        return await shared_config_callback(update,context,_action=op)
    if s['stage']=='rows' and op=='preview' and s['target']=='migration':
        result=manager.preview_semantic_migration()
        fields=result['blockers'] or result['notices']
        await _show(update,'预检完成，未修改主配置。\n'+('、'.join(fields) if fields else '未发现阻止迁移的设置。'),
                    [[_button(s,'重新预检并迁移','retry')],[('修复原配置','go:recovery')]])
        return CONFIG_SHARED
    if s['stage']=='rows' and op=='retry' and s['target']=='migration':
        await begin_config_save(update, s, action, '正在预检并迁移配置，请稍候…')
        try:
            result = await manager.retry_semantic_migration()
        except Exception as exc:
            if config_result_uncertain(exc):
                return await finish_config_save(update, context, s, '迁移结果待核对，请先在 /config 查看迁移诊断。')
            return await finish_config_save(update, context, s, '迁移未完成。请检查主配置和已安装包，再重新预检。')
        text = '预检发现冲突，请先修复。' if (result or {}).get('blockers') else '配置迁移检查已完成。'
        remember_config_result(update, context, s, text)
        return await open_section(update,context,manager,'migration',notice=text)
    if (s['stage']=='rows' or (s['stage']=='editor_confirm' and staged)) and op.startswith('row') and op[3:].isdigit():
        i=int(op[3:])
        if i<len(s.get('rows',[])):
            row=s['rows'][i]
            pending = staged.get((s['target'], row.field))
            if pending:
                # Revisiting a provider must not replace its original conflict baseline.
                row = pending[0]
            s.update(stage='edit',row=row,nonce=secrets.token_hex(5))
            buttons=[]
            if s['target']=='directories':
                if row.field.startswith('entity:'):
                    s['stage']='entity'
                    entity=json.loads(row.current)
                    text=f'{row.display}\n名称：{entity["name"]}\n115 路径：{entity["path"]}\n修改将同步到所有用途。'
                    buttons=[[_button(s,'修改 115 路径','path'),_button(s,'修改目录名称','name')],[_button(s,'移除目录配置','delete')]]
                    return await _directory_panel(update,s,text,buttons)
                text = row.display
                if row.field != 'new':
                    text += '\n当前设置\n' + row.current
                text += '\n请发送 JSON\n' + HINT.get(row.field,'')
                if row.field in ROLES:
                    text+='\n可用目录 ID：'+('、'.join(r.field[7:] for r in s['rows'] if r.field.startswith('entity:')) or '请先新增目录')
                    buttons=[[_button(s,'恢复默认用途','reset')]]
                    if row.field in ('unorganized_inventory','standalone_subtitles'):
                        buttons=[[_button(s,r.field[7:],'bind'+str(idx))] for idx,r in enumerate(s['rows']) if r.field.startswith('entity:')]+buttons
                        if row.field=='unorganized_inventory':
                            buttons.append([_button(s,'停用额外扫描目录','unbind')])
                return await _directory_panel(update,s,text,buttons)
            else:
                text=f'{_label(row)} · {row.status}：{_display_value(row, row.display)}\n{_input_hint(row)}'
                buttons = _input_buttons(s, row)
                if pending:
                    text += '\n待保存：' + _short(_preview(*pending))
                    buttons.append([_button(s, '撤销本项', 'undo')])
            await _show(update,text,buttons+[navigation(s)])
            return CONFIG_SHARED
    if s['stage']=='edit' and s['target']!='directories':
        row = s['row']
        if op == 'undo' and (row.target, row.field) in staged:
            del staged[row.target, row.field]
            return await _settings_panel(update, s, '已撤销本项。')
        if op in ('bool:on','bool:off') and row.schema.get('type') == 'boolean':
            return await _stage_setting(update, s, op == 'bool:on')
        if (op.startswith('profile:') and row.field == 'source_profile'
                and op[8:] in row.schema.get('enum', ())):
            return await _stage_setting(update, s, op[8:])
    if s['stage']=='entity' and op in ('path','name','delete'):
        s.pop('directory_panel',None)
        s['nonce']=secrets.token_hex(5)
        if op=='delete':
            s['value']=None
            return await _confirm_directory(update,s)
        s.update(stage='edit',entity_field=op)
        await _show(update,'请输入新的 115 路径。' if op=='path' else '请输入新的目录名称。',[navigation(s)])
        return CONFIG_SHARED
    if s['stage']=='edit' and s['target']=='directories' and s['row'].field in ('unorganized_inventory','standalone_subtitles'):
        if op=='unbind' and s['row'].field=='unorganized_inventory':
            s['value']=None
            return await _confirm_directory(update,s)
        if op.startswith('bind') and op[4:].isdigit() and int(op[4:])<len(s['rows']):
            entry=s['rows'][int(op[4:])]
            if entry.field.startswith('entity:'):
                s['value']={'directory_id':entry.field[7:]}
                return await _confirm_directory(update,s)
    if s['stage']=='edit' and op=='reset' and (s['target']!='directories' or s['row'].field in ROLES):
        if s['target'] != 'directories':
            return await _stage_setting(update, s, None, reset=True)
        s['reset']=True
        return await _confirm_directory(update,s)
    if s['stage']=='editor_confirm' and op=='stage_provider' and _can_switch_provider(s):
        return await open_module(update, context, manager, module, provider_edits=staged)
    if s['stage']=='editor_confirm' and op=='save':
        await begin_config_save(update, s, action)
        try:
            if staged:
                outcome = await manager.save_settings(staged.values(), search_parameters=s.get('cross_provider', False))
            elif s['target'] in RECOVERY:
                outcome=await manager.save_repairs(tuple(s['repairs'].values()))
            elif s['target']=='directories':
                outcome=await manager.save_directory(s['row'],s.get('value'),reset=s.get('reset',False))
            else:
                raise ValueError('Empty configuration draft')
            text=central_config_saved_feedback(outcome)
        except Exception as exc:
            if config_result_uncertain(exc):
                return await finish_config_save(update, context, s, '保存结果待核对，请先在 /config 查看当前设置。')
            if getattr(exc, 'code', '') == 'config_conflict':
                text = '设置在编辑期间已变化，未保存。请重新打开 /config。'
            else:
                fields = getattr(exc, 'details', {}).get('config_error_paths', [])
                labels = (FIELD_LABELS.get(str(field).split('.')[-1]) for field in fields)
                target = '、'.join(dict.fromkeys(filter(None, labels)))
                text = f'{target}有误，请修改后再保存。' if target else '未能保存，请检查设置。'
            if (staged and getattr(exc, 'code', '') == 'invalid_config'
                    and host_draft(update, context) is s):
                remember_config_result(update, context, s, text)
                if s['target'] == 'module':
                    return await open_module(update, context, manager, module, provider_edits=staged, notice=text)
                return await _settings_panel(update, s, text)
            if (s['target'] in RECOVERY and getattr(exc,'code','')!='config_conflict'
                    and host_draft(update, context) is s):
                remember_config_result(update, context, s, text)
                s.update(stage='rows', nonce=secrets.token_hex(5))
                await _show(update, text+'\n草稿已保留。',
                            _setting_buttons(s)+[[_button(s,'取消','cancel')]])
                return CONFIG_SHARED
        return await finish_config_save(update, context, s, text)
    await _show(update,'此步骤已失效，请使用当前配置面板。')
    return CONFIG_SHARED


async def _confirm_directory(update,s):
    s.pop('directory_panel',None)
    s.update(stage='editor_confirm',nonce=secrets.token_hex(5))
    row, value = s['row'], s.get('value')
    confirm = '确认保存'
    if row.field.startswith('entity:') and value is None:
        confirm = '确认移除'
        text = f'从配置中移除目录 {row.field[7:]}？\n115 中的目录和文件都会保留。'
    elif s.get('reset'):
        text = f'将“{row.display}”恢复为默认设置？'
    elif row.field == 'unorganized_inventory' and value is None:
        text = '停用额外扫描目录？\n目录中的文件会保留。'
    elif row.field.startswith('entity:'):
        text = (f'修改目录 {row.field[7:]}？\n名称：{value["name"]}\n115 路径：{value["path"]}'
                '\n所有用途同步更新，115 文件不移动。')
    else:
        text = f'保存“{row.display}”的设置？'
        if isinstance(value, dict) and isinstance(value.get('directory_id'), str):
            text += '\n目录 ID：' + value['directory_id'][:64]
        elif row.field == 'new' and isinstance(value, dict) and all(
            isinstance(value.get(key), str) for key in ('id', 'name', 'path')
        ):
            text = (f'添加目录配置 {value["id"]}？\n名称：{value["name"]}\n115 路径：{value["path"]}'
                    '\n保存后可分配用途。')
    buttons = [_button(s,confirm,'save'),_button(s,'取消','cancel')]
    if len(text) > 1800:
        return await _directory_panel(update, s, text, [buttons[:1]])
    if s.get('module'):
        buttons.append(_button(s,'返回','back'))
    await _show(update,text,[buttons])
    return CONFIG_SHARED


def _parse_field(row, raw):
    kind = row.schema.get('type')
    if row.field in ('search.prowlarr.indexer_ids','search.prowlarr.first_wave_indexer_ids','metadata.wikipedia.languages'):
        raw = raw.strip()
        if row.field.endswith('.indexer_ids') and raw == '-2':
            return raw
        if row.field.endswith('.first_wave_indexer_ids') and raw.lower() in ('clear','[]'):
            return []
        if raw.startswith('['):
            parts = json.loads(raw)
            if not isinstance(parts, list):
                raise ValueError
        else:
            parts = [p for p in re.split(r'[,，\s]+',raw) if p]
        if not parts:
            raise ValueError
        if row.field.endswith('.languages'):
            if not all(isinstance(p,str) and re.fullmatch(r'[a-zA-Z]{2,8}(?:-[a-zA-Z]{2,8})?',p) for p in parts):
                raise ValueError
            return list(dict.fromkeys(p.lower() for p in parts))
        if not all(re.fullmatch(r'[0-9]+',str(p)) and int(p)>0 for p in parts):
            raise ValueError
        ids = list(dict.fromkeys(int(p) for p in parts))
        return ids if kind == 'array' else ','.join(map(str,ids))
    if kind == 'boolean' and raw.lower() in ('on','off','true','false'):
        return raw.lower() in ('on','true')
    if kind in ('boolean','integer','number','object','array'):
        value = json.loads(raw)
        if isinstance(value,float) and not math.isfinite(value):
            raise ValueError
        return int(value) if kind == 'integer' and isinstance(value, float) and value.is_integer() else value
    return '' if raw=='clear' and row.sensitive else raw


async def editor_message(update,s):
    if s['stage']!='edit':
        await _show(update,'请选择当前面板上的操作。')
        return CONFIG_SHARED
    raw=str(update.effective_message.text or '')
    if s['target'].startswith('search_') and raw.strip() == '-':
        return await _settings_panel(update, s, '已保留当前值。')
    try:
        if s['target']=='directories':
            if s.get('entity_field'):
                value=json.loads(s['row'].current)
                value[s['entity_field']]=raw
            else:
                value=json.loads(raw)
        else:
            spec=s['row'].schema
            value=_parse_field(s['row'], raw)
            if not Draft202012Validator(spec).is_valid(value):
                raise ValueError
    except (ValueError,TypeError):
        row = s['row']
        if s['target'] == 'directories':
            hint = '请发送符合以下格式的 JSON。\n' + HINT.get(row.field, '')
            buttons = []
        else:
            hint = _input_hint(row)
            buttons = _input_buttons(s, row)
        await _show(update, '输入无效。' + hint, buttons + [navigation(s)])
        return CONFIG_SHARED
    if s['target'] == 'directories':
        s['value'] = value
        return await _confirm_directory(update,s)
    return await _stage_setting(update, s, value)
