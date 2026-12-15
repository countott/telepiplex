# Telepiplex 连载剧搜索与退出卡死排查

## 日志证据

诊断包 `20261210T043708+0800-64FEC8DA1042.zip` 只作数据读取。下表时间均为 2026-12-14，UTC+8。行号从 1 开始。

| 时间 | 文件与行号 | 观察 |
| --- | --- | --- |
| 00:48:50–00:48:54 | `feature-search.machine.jsonl` 38、42 | 《梦响年代》在 Wikipedia 缺少分集表，TVDB 给出第一季共 22 集，8 集已播、14 集待播。 |
| 00:49:00–00:49:02 | 同上 45、53 | 当时只能逐集选，实际查询为 `Tantara S01E01`。单集查询会排除第 01–08 集的合集。 |
| 00:49:25–00:49:33 | `telepiplex.machine.jsonl` 286–296 | 片源确认页点退出，Search 结束计划。Host 拒绝第 18 版取消结果，原因是 `segment_role_conflict`。第 17 版仍在等待操作。 |
| 00:49:35–00:49:44 | 同上 300–321 | 原按钮再次出现，重试提示任务已过期，界面又显示正在处理所选片源。 |
| 00:50:59 | 同上 322 | 收到含“第01-08集”的 `/m`。诊断包到此结束，无法据此判断此次下载结果。 |

## 修复与验证边界

- 退出时保留当前消息对应的阶段。此前 Search 把阶段改成 `cancelled`，导致 Host 把片源文本卡的更新误判成作品身份卡更新。现在仅更改任务状态，在原消息撤下按钮，停止后台查询并释放计划。重复退出可重放同一终态，旧操作不能重开任务。
- 整季可用性与已播范围分开判断。至少两集、从 1 连续且各集有明确播出证据才提供合集。只有单集、集号中断时仍可选已播单集。零集时说明暂无可选内容。点击时重新核对终点，已变化则重新选。不会自动追更。
- 用季度关键词查片源，要求标题能确认作品、季号和完整的已选集号范围。支持中英双标题及 `S01E01-E08` 等格式。仅写季号、缺集、超出范围、跨季或标注互相冲突的片源不会作为该合集入选。
- 通过 `media_metadata` v2 的 `episode_range` 固定季号和起止集，端点均包含在内。字幕与整理根据实际文件逐集处理，不能唯一确认的文件不自动归集。Sync 仅从已整理的文件生成范围内的目标。多集单文件没有拆分功能。
- 离线端到端用例使用本地 Host RPC、真实 Feature 处理逻辑和临时 SQLite。外部元数据、索引器、Telegram、115 与字幕检索使用模拟数据。验证一次提交、8 个分集字幕查询、8 个整理结果、8 个 Sync 目标和重放防重。Sync 只在测试里显式接收整理结果，未触发 Plex 扫描。另一个用例验证退出、再点旧按钮后，同一用户可用 `/m` 打开目录选择。
- 本轮只迭代本机源码，未变更版本号。现有已安装 SDK 无法校验新增范围。将来发布时需让五个 Feature 使用含新范围和文件名检查的 SDK，配套验证升级。没有清理线上已卡住的任务。

## 文件清单

路径相对项目根目录。新增 2 个文件，修改 28 个文件，无删除或重命名。

| 操作 | 文件 | 用途 |
| --- | --- | --- |
| 修改 | `app/handlers/interaction_handler.py` | 区分退出、返回片源列表和选择片源时的即时反馈。 |
| 修改 | `sdk/src/telepiplex_plugin_sdk/media_metadata_v2.py` | 校验范围键、起止集和身份摘要，统一判断季集是否在范围内。 |
| 新增 | `sdk/src/telepiplex_plugin_sdk/episode_markers.py` | 识别单个视频中重复、连写或区间形式的多集标注。 |
| 修改 | `features/search/src/telepiplex_search/series_scope.py` | 按季计算已播连续范围，排除重复坐标。 |
| 修改 | `features/search/src/telepiplex_search/service.py` | 提供已播合集、分页和返回选季，传递字幕上下文，修正退出、重试及后台任务收尾。 |
| 修改 | `features/search/src/telepiplex_search/identity_presentation.py` | 在作品确认信息显示已选起止集。 |
| 修改 | `features/search/src/telepiplex_search/media_metadata_v2.py` | 将已选范围写入对外 v2 元数据。 |
| 修改 | `features/search/src/telepiplex_search/prowlarr_query.py` | 合集按季构造搜索词。 |
| 修改 | `features/search/src/telepiplex_search/release_gate.py` | 校验双标题、季号和完整集号区间，拒绝冲突标注。 |
| 修改 | `features/download/src/telepiplex_download/service.py` | 将原语言等字幕信息随下载完成事件传递。 |
| 修改 | `features/caption/src/telepiplex_caption/metadata.py` | 按单集补查身份，为范围内可定位的视频构建字幕请求。 |
| 修改 | `features/rename/src/telepiplex_rename/media_metadata_v2.py` | 识别越界和多集文件，排除重复映射。 |
| 修改 | `features/rename/src/telepiplex_rename/processor.py` | 合集中保留可确定的逐集映射，避免推测未知文件集号。 |
| 修改 | `features/rename/src/telepiplex_rename/tvdb_rename.py` | 将整理目标约束在已确认范围内。 |
| 修改 | `features/sync/src/telepiplex_sync/sync_service.py` | 过滤越界和多集同步目标。 |
| 修改 | `tests/test_button_lifecycle.py` | 通过 Telegram 回调入口验证退出、旧按钮和下一条 `/m`。 |
| 修改 | `tests/test_operation_pipeline_e2e.py` | 验证五种消息阶段退出后 Host 释放任务及重试一致性。 |
| 修改 | `tests/test_media_metadata_v2.py` | 校验端点、摘要和非法组合。 |
| 修改 | `tests/test_real_feature_business_flow.py` | 覆盖 8/22 集离线跨组件流程与事件重放。 |
| 修改 | `features/search/tests/test_feature_service.py` | 覆盖翻页、集数变化、缺少目录、取消与迟到结果。 |
| 修改 | `features/search/tests/test_series_scope.py` | 覆盖连续已播、缺集、冲突日期及重复坐标。 |
| 修改 | `features/search/tests/test_release_gate.py` | 覆盖日志同型片源、错误作品、季集及互相矛盾的标记。 |
| 修改 | `features/search/tests/test_audit_search_regressions.py` | 区分退出和返回选季的按钮行为。 |
| 修改 | `features/caption/tests/test_metadata.py` | 检查字幕身份补查、范围边界以及分辨率与多集标注的区别。 |
| 修改 | `features/rename/tests/test_media_metadata_v2.py` | 检查混合文件和越界建议不会误整理。 |
| 修改 | `features/sync/tests/test_sync_service.py` | 确认只为有效单集生成同步目标。 |
| 修改 | `README.md` | 说明连载剧合集和退出操作。 |
| 修改 | `README_EN.md` | 对齐英文使用说明。 |
| 修改 | `features/search/README.md` | 说明菜单、片源匹配和下游兼容条件。 |
| 新增 | `docs/audits/2026-12-14-ongoing-series-and-cancel.md` | 记录证据、修复范围、文件清单与本地验证。 |

## 本地验证

使用项目指定的 Python 3.12。环境缺少部分字幕相关依赖，本轮安装在项目外的临时目录。以下为复现命令，省略了输出过滤。

```bash
cd /Users/young/Documents/Telepiplex
PY=/Users/young/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3
DEPS="$(mktemp -d /private/tmp/telepiplex-test-deps.XXXXXXXX)"
"$PY" -m pip install --disable-pip-version-check --only-binary=:all: --target "$DEPS" \
  'opencc-python-reimplemented>=0.1.7,<1' 'rarfile>=4.2,<5' 'py7zr>=1.0,<2'

export PYTHONDONTWRITEBYTECODE=1
PYTHONPATH=".:sdk/src:$DEPS" "$PY" -m pytest -q -p no:cacheprovider --tb=short tests -rs --disable-warnings
for module in search rename download sync caption; do
  (
    cd "features/$module" &&
    PYTHONPATH="src:../../sdk/src:$DEPS" "$PY" -m pytest -q -p no:cacheprovider --tb=short -rs tests
  )
done
test ! -e .git && test ! -e .worktrees && test -d .stfolder
```

最终全量测试结果如下，子测试未重复计入通过数。

| 范围 | 通过 | 跳过 |
| --- | ---: | ---: |
| Host 与 SDK | 1,026 | 1 |
| Search | 3,706 | 2 |
| Download | 273 | 0 |
| Caption | 550 | 0 |
| Rename | 537 | 0 |
| Sync | 163 | 0 |
| 合计 | 6,255 | 3 |

全部测试命令退出码为 0。跳过项需要正式发布包、真实 Search 配置或联网开关。Rename 有两条既有的 `logger.warn` 弃用警告。Mac 目录标记检查通过。

等待 Syncthing 显示 `Up to Date / 最新` 后，由用户在 Unraid 的 `/mnt/user/archives/Life Hacker/Telepiplex` 检查。此次没有执行 Git 或发布操作。
