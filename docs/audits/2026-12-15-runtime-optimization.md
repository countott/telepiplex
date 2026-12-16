# Telepiplex 前四批运行优化交付记录

2026-12-15 · Mac 本地源码 · 待用户手动同步

本次保留既有下载、整理、字幕和 Plex 业务入口。Host 为 3.12.1，Host API 维持 1.11，五个 Feature 随包提供 SDK 2.5.1。历史快照压缩默认关闭。未执行同步、线上操作或发布。

## 四批结果

| 批次 | 处理的问题 | 保留的约束 |
|---|---|---|
| 1　异常恢复和重复操作 | 字幕同名冲突、最终校验失败及时释放本地传输额度。全量排除越界、重复映射和多集视频后再按 50 个分批。下载完成报告、封存、交接、发布可按同一身份重试。空闲输入 30 分钟后释放用户占用。 | 不覆盖同名文件。上传暂时失败保留分块。等待持久化候选确认、执行中、回滚中和交接中的任务不会被通用空闲检查关闭。 |
| 2　减少重复计算和读写 | 普通 115 轮询命中就停，同一查询只对新增数据重新排序。移动前后分别建立目录索引。Download、Rename 的恢复加载、终态写入和文件明细去重。 | 重复离线任务重新关联仍优先精确 URL。移动前后的目录证据相互独立。保留下载各阶段的持久化凭据，旧任务仍可读取。 |
| 3　减少跨模块成本 | 已确认的作品传递原始语言、IMDb 标识及有证据的时长。Caption 缺失时才补查，并限同一下载和作品复用。字幕分块齐备后一次读取完整正文。单视频旁的八条字幕路径合并查询。Host 大请求和成功响应使用诊断摘要。 | 原始搜索不伪造元数据。字幕信息不参与命名。最终视频存在性、字幕哈希、写后复核和原始 RPC 帧保留。批量能力缺失时兼容旧接口。 |
| 4　启动和常驻成本 | 按实际配置、健康状态和路由决定是否重启。集中配置下每组最多两个独立插件并行启动，按依赖分层。管理首页共享清单和解析结果。启动时批量恢复清理记录。后续选择卡收到整理封存通知后唤醒，空闲时每 15 秒兜底检查。终态视图和锁按需回收。 | 配置变动仍需校验和回滚保障。活动卡保持原有倒计时，删除失败从 5 秒退避到最多 300 秒。新任务进入时，各 Feature 保留最近 128 个可回收终态，不驱逐在执行或待确认的任务。 |

**手动扫描**　Plex 菜单展示和点击确认各取一次清单。立即执行沿用点击确认结果，延迟超过一秒重新核验，扫描全部也不会扩展到后来新增的库。仍须用户主动触发。没有可选后续操作时，省去只含退出按钮的提示卡。

**范围边界**　第五批的纯下载模式、原片字幕处置政策、菜单重组和 Sync 流程重构均未实施。未更改线上参数、实际媒体或实际任务数据库。

## 本机验证

以下数字来自模拟服务、临时 SQLite 和本机测试进程。它们说明调用次数和正确性，不代表真实线路的端到端加速比。

| 场景 | 观察结果 |
|---|---|
| 普通离线任务首屏命中，服务报告共 10 页 | 实际只请求第 1 页。重新关联测试仍读取全部 4 页并优先选择精确地址。 |
| 两个索引器返回资源，一个报错 | 排序时的候选数序列从 `[1,1,2,2]` 变为 `[1,2]`，旧按钮仍对应原资源。 |
| 下载完成后连续丢失交接回执 | 本轮三次尝试和重启后的重放沿用相同 revision。下载提交、完成事件发布、启动整理各一次。 |
| 字幕传输占满 32 个位置 | 确定冲突后下一个传输可立即进入，其他暂存分块未被删除。可重试上传失败保留完整分块。 |
| 单文件旁的字幕复查 | 读取一次视频信息，八条可能的字幕路径用一次批量查询确认。 |
| 手动 Plex 单库扫描 | 清单读取从 3 次降至 2 次，扫描请求 1 次。 |
| 无变化重载、插件首页 | 进程排空和启动均为 0 次。模拟远程目录读取和解析各 1 次。 |
| 10,000 条历史消息的清理恢复步骤 | 首次和重复恢复各执行 1 条 SQL，记录数均为 10,000。此项不包含其他启动 SQL。 |
| 1,001 个模拟文件的两份快照 | 两份分页正文合计 237,486 字节，压缩后 23,906 字节，还原后 237,486 字节。SQLite 可复用释放的页，数据库文件大小未必立即缩小。 |

| 测试范围 | 通过 | 跳过 |
|---|---:|---:|
| Host 和 SDK | 1,067 | 1 |
| Download | 286 | 0 |
| Search | 3,710 | 2 |
| Rename | 556 | 0 |
| Sync | 165 | 0 |
| Caption | 554 | 0 |
| 合计 | 6,338 | 3 |

未另外累计子测试或重跑次数。跳过项需要四个旧版 1.1.0 正式包、真实 Search 配置或联网许可。Rename 的 `ai.py` 与 `processor.py` 各有一条既有的 `logger.warn` 弃用警告。没有连接真实 115、Plex、字幕源或 Telegram。

本轮使用指定的 Python，并从本机缓存临时加载字幕依赖。以下命令整理自实际验证，`DEPS` 是本次测试专用目录，未写入项目依赖或运行配置。

```bash
cd /Users/young/Documents/Telepiplex
PY=/Users/young/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3
DEPS=/private/tmp/tpx-deps-bf_tea29
export PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
PYTHONPATH=.:sdk/src:app:$DEPS "$PY" -B -m pytest -q -p no:cacheprovider --tb=short -rs tests
for module in download search rename sync caption; do
  (cd "features/$module" && PYTHONPATH=src:../../sdk/src:$DEPS "$PY" -B -m pytest -q -p no:cacheprovider --tb=short -rs tests)
done
PYTHONPATH=.:sdk/src "$PY" -B scripts/generate_config_templates.py --check
python3 -B scripts/prepare_publish.py
python3 -B scripts/prepare_publish.py --check
```

通过项目构建器的 `_run_wheel` 在临时源码副本上执行 `PIP_NO_INDEX=1 python -m pip wheel --no-deps --no-build-isolation`。SDK、五个 Feature 和 Echo 示例共七个 wheel 构建通过。核对包名、版本、SDK 模块和依赖、各 Feature 入口、清单、生成描述及中英文版本表。没有生成正式发布包或镜像。

## 历史快照维护

[离线工具](../../scripts/compact_snapshot_history.py) 只适用于已启用大目录分页的实例。正常升级不要求执行维护。保持原设置时，写入的仍是普通 JSON，接收确认不会删除数据。

- 两个 Feature 均应已包含 SDK 2.5.1。维护前停用相关进程并备份任务库和双方 `.snapshots.sqlite3` 副本。参数分别指向两份任务数据库，工具自动定位相邻的快照数据库。
- 默认 `preview` 以只读模式运行。只有两端任务均已成功完成超过 30 天、引用和操作身份匹配、交接与终态已确认、双份快照完整且摘要通过时，才计入可压缩范围。
- 显式使用 `--mode compact` 才会用可逆压缩内容替换符合条件的本地分页。无自动删除。原始页面、引用及传输格式在读取时完整还原。遇到损坏页面会中止事务。
- 若执行过压缩，回退任一旧 Feature 前必须先用新版工具执行 `--mode restore`，将双方分页还原为旧版可读的 JSON。还原不依赖历史任务回执。预览和压缩使用的 30 天门槛不限制还原。

```bash
python3 -B scripts/compact_snapshot_history.py "$DOWNLOAD_JOBS" "$RENAME_JOBS"
```

## 本地交付

本机路径为 `/Users/young/Documents/Telepiplex`。用户通过 `/Users/young/Documents/FreeFileSync/Telepiplex.command` 手动同步到 `/mnt/user/archives/Life Hacker/Telepiplex`。Publisher 和正式发布由用户在 Unraid 控制。建议先升级 Host，再更新 Download、Rename、已安装的 Caption 与 Sync，最后更新 Search。

## 文件清单

新增 8 个文件，修改或重新生成 73 个文件，无删除或重命名。下表包含本地记录、自动生成的配置描述和同步摘要。

| 操作 | 文件 | 用途 |
|---|---|---|
| 修改 | [`README.md`](../../README.md) | 更新中文版本表和快照回退说明。 |
| 修改 | [`README_EN.md`](../../README_EN.md) | 同步英文版本表和快照回退说明。 |
| 修改 | [`app/115bot.py`](../../app/115bot.py) | 更新 Host 版本，区分没有配置变化和没有已启用插件。 |
| 修改 | [`app/handlers/interaction_handler.py`](../../app/handlers/interaction_handler.py) | 新命令到达时检查过期交互，重复封存和已封存的重复报告不再投递消息。 |
| 修改 | [`app/handlers/plugin_handler.py`](../../app/handlers/plugin_handler.py) | 管理首页共用同一次目录发现，只取页面要显示的状态。 |
| 重新生成 | [`app/runtime/config_settings.generated.json`](../../app/runtime/config_settings.generated.json) | 由现有生成器从五份清单重新生成运行时版本描述。 |
| 修改 | [`app/runtime/event_journal.py`](../../app/runtime/event_journal.py) | 诊断页直接统计待投递和死信条数，不读取事件正文。 |
| 修改 | [`app/runtime/interaction_coordinator.py`](../../app/runtime/interaction_coordinator.py) | 批量恢复旧消息清理记录，过滤已登记的归属，确认最新已渲染的重复封存，通知整理后选择卡。 |
| 修改 | [`app/runtime/next_actions.py`](../../app/runtime/next_actions.py) | 封存后唤醒，空闲时降低轮询频率，删除失败持久退避，无可用后续操作时不发卡。 |
| 修改 | [`app/runtime/plugin_catalog.py`](../../app/runtime/plugin_catalog.py) | 刷新时返回已验证的目录，让候选安装与更新发现复用解析结果。 |
| 修改 | [`app/runtime/plugin_manager.py`](../../app/runtime/plugin_manager.py) | 对比有效配置与实际健康路由，保留令牌更新，按依赖分组启动，管理首页共用本次安装清单。 |
| 修改 | [`app/runtime/plugin_rpc.py`](../../app/runtime/plugin_rpc.py) | 大请求和成功响应按大小记录摘要，保留消息输入脱敏及完整 RPC 帧。 |
| 修改 | [`app/runtime/plugin_supervisor.py`](../../app/runtime/plugin_supervisor.py) | 启动过程中被取消时清理子进程和实例登记。 |
| 修改 | [`app/runtime/search_timeouts.py`](../../app/runtime/search_timeouts.py) | 区分空闲输入与可恢复的候选确认、执行、取消及回滚状态。 |
| 修改 | [`examples/echo_feature/pyproject.toml`](../../examples/echo_feature/pyproject.toml) | 示例依赖随 SDK 更新，示例自身版本不变。 |
| 修改 | [`features/caption/README.md`](../../features/caption/README.md) | 更新 caption 当前版本及功能说明。 |
| 修改 | [`features/caption/manifest.yaml`](../../features/caption/manifest.yaml) | 声明 caption 独立补丁版本，保留 Host API 1.11。 |
| 修改 | [`features/caption/pyproject.toml`](../../features/caption/pyproject.toml) | 对齐 caption 包版本和 SDK 精确依赖。 |
| 修改 | [`features/caption/src/telepiplex_caption/metadata.py`](../../features/caption/src/telepiplex_caption/metadata.py) | 按已确认季集范围构造字幕查询，沿用共享解析器。 |
| 修改 | [`features/caption/src/telepiplex_caption/service.py`](../../features/caption/src/telepiplex_caption/service.py) | 检索前过滤不明确的自动字幕目标，同一下载复用已核实的补充信息，清除过期菜单，限制终态历史。 |
| 修改 | [`features/caption/tests/test_service.py`](../../features/caption/tests/test_service.py) | 验证错误季集零检索、缺失信息补充、跨任务隔离及菜单过期。 |
| 修改 | [`features/download/README.md`](../../features/download/README.md) | 更新 download 当前版本及功能说明。 |
| 修改 | [`features/download/manifest.yaml`](../../features/download/manifest.yaml) | 声明 download 独立补丁版本，保留 Host API 1.11。 |
| 修改 | [`features/download/pyproject.toml`](../../features/download/pyproject.toml) | 对齐 download 包版本和 SDK 精确依赖。 |
| 修改 | [`features/download/src/telepiplex_download/client.py`](../../features/download/src/telepiplex_download/client.py) | 普通轮询逐页查找并检查取消和超时，重复任务重新关联仍优先精确地址。 |
| 修改 | [`features/download/src/telepiplex_download/jobs.py`](../../features/download/src/telepiplex_download/jobs.py) | 写入后免回读，一次加载可恢复任务，仅给待交接记录写错误码。 |
| 修改 | [`features/download/src/telepiplex_download/service.py`](../../features/download/src/telepiplex_download/service.py) | 持久化交接阶段，复用同一版本和幂等键重试，按 ID 查询操作，复核后复用内容相同的快照分页。 |
| 修改 | [`features/download/src/telepiplex_download/subtitle_upload.py`](../../features/download/src/telepiplex_download/subtitle_upload.py) | 按分块序号判断进度，完成时拼接正文，清理确定失败的暂存数据。 |
| 修改 | [`features/download/tests/test_client_pacing.py`](../../features/download/tests/test_client_pacing.py) | 验证命中停页、精确重新关联及取消和超时。 |
| 新增 | [`features/download/tests/test_download_recovery.py`](../../features/download/tests/test_download_recovery.py) | 验证回执重试、错误版本拒绝、重启传递字幕证据、取消和读写次数。 |
| 修改 | [`features/download/tests/test_feature_runtime.py`](../../features/download/tests/test_feature_runtime.py) | 模拟连续丢失三次事件回执，验证重启后沿用原键和版本契约。 |
| 修改 | [`features/download/tests/test_snapshot_paging.py`](../../features/download/tests/test_snapshot_paging.py) | 验证 1,001 个节点复核后只构造一次相同分页，重启后可回放。 |
| 修改 | [`features/download/tests/test_subtitle_upload.py`](../../features/download/tests/test_subtitle_upload.py) | 验证满额冲突释放、校验失败释放、可重试保留及正文读取次数。 |
| 修改 | [`features/rename/README.md`](../../features/rename/README.md) | 更新 rename 当前版本及功能说明。 |
| 修改 | [`features/rename/manifest.yaml`](../../features/rename/manifest.yaml) | 声明 rename 独立补丁版本，保留 Host API 1.11。 |
| 修改 | [`features/rename/pyproject.toml`](../../features/rename/pyproject.toml) | 对齐 rename 包版本和 SDK 精确依赖。 |
| 修改 | [`features/rename/src/telepiplex_rename/caption_bridge.py`](../../features/rename/src/telepiplex_rename/caption_bridge.py) | 在写入前复核视频文件名、已确认季集和请求坐标。 |
| 修改 | [`features/rename/src/telepiplex_rename/file_executor.py`](../../features/rename/src/telepiplex_rename/file_executor.py) | 每次重新读取目录后按 ID 和名称建立索引，拒绝不唯一的移动结果。 |
| 修改 | [`features/rename/src/telepiplex_rename/jobs.py`](../../features/rename/src/telepiplex_rename/jobs.py) | 索引可恢复任务，直接查询单个候选，文件明细只存一份，兼容旧记录。 |
| 修改 | [`features/rename/src/telepiplex_rename/service.py`](../../features/rename/src/telepiplex_rename/service.py) | 全量排除越界和重复季集后再分批，批查单视频旁的字幕，核验真实终态回执，回收空闲锁和终态视图。 |
| 修改 | [`features/rename/tests/test_caption_bridge.py`](../../features/rename/tests/test_caption_bridge.py) | 验证跨批次重复、季集边界、写入前拒绝和批量结果完整性。 |
| 修改 | [`features/rename/tests/test_feature_processor.py`](../../features/rename/tests/test_feature_processor.py) | 验证补回身份后沿用对应字幕信息和新版打包契约。 |
| 修改 | [`features/rename/tests/test_file_executor.py`](../../features/rename/tests/test_file_executor.py) | 验证目录遍历次数和写入后同名歧义。 |
| 新增 | [`features/rename/tests/test_job_efficiency.py`](../../features/rename/tests/test_job_efficiency.py) | 验证旧数据读取、终态单次提交、冲突回执、恢复归属和锁释放。 |
| 修改 | [`features/search/README.md`](../../features/search/README.md) | 更新 search 当前版本及功能说明。 |
| 修改 | [`features/search/manifest.yaml`](../../features/search/manifest.yaml) | 声明 search 独立补丁版本，保留 Host API 1.11。 |
| 修改 | [`features/search/pyproject.toml`](../../features/search/pyproject.toml) | 对齐 search 包版本和 SDK 精确依赖。 |
| 修改 | [`features/search/src/telepiplex_search/service.py`](../../features/search/src/telepiplex_search/service.py) | 同一搜索只对新增候选重新排序，传递字幕证据，精确查询并清理旧任务索引。 |
| 修改 | [`features/search/tests/test_config_schema_contract.py`](../../features/search/tests/test_config_schema_contract.py) | 核对 Search 新版本与配置契约。 |
| 修改 | [`features/search/tests/test_feature_service.py`](../../features/search/tests/test_feature_service.py) | 验证排序次数、旧按钮、字幕上下文和版本声明。 |
| 修改 | [`features/sync/README.md`](../../features/sync/README.md) | 更新 sync 当前版本及功能说明。 |
| 修改 | [`features/sync/manifest.yaml`](../../features/sync/manifest.yaml) | 声明 sync 独立补丁版本，保留 Host API 1.11。 |
| 修改 | [`features/sync/pyproject.toml`](../../features/sync/pyproject.toml) | 对齐 sync 包版本和 SDK 精确依赖。 |
| 修改 | [`features/sync/src/telepiplex_sync/feature.py`](../../features/sync/src/telepiplex_sync/feature.py) | 复用用户点击时校验的媒体库清单，延迟执行则重新确认，限制任务历史和辅助索引。 |
| 修改 | [`features/sync/src/telepiplex_sync/sync_service.py`](../../features/sync/src/telepiplex_sync/sync_service.py) | 共用已验证清单的扫描逻辑，独立调用仍获取新清单。 |
| 修改 | [`features/sync/tests/test_feature_runtime.py`](../../features/sync/tests/test_feature_runtime.py) | 核对媒体库调用次数、延迟重验、选定范围和版本契约。 |
| 新增 | [`scripts/compact_snapshot_history.py`](../../scripts/compact_snapshot_history.py) | 离线预览、无损压缩和还原成对的历史快照。 |
| 修改 | [`sdk/pyproject.toml`](../../sdk/pyproject.toml) | 声明 SDK 2.5.1。 |
| 修改 | [`sdk/src/telepiplex_plugin_sdk/episode_markers.py`](../../sdk/src/telepiplex_plugin_sdk/episode_markers.py) | 共用单集坐标识别和多集排除规则。 |
| 新增 | [`sdk/src/telepiplex_plugin_sdk/operation_cache.py`](../../sdk/src/telepiplex_plugin_sdk/operation_cache.py) | 加入新任务时回收旧终态视图，保留活动任务和待确认交接。 |
| 新增 | [`sdk/src/telepiplex_plugin_sdk/operation_receipts.py`](../../sdk/src/telepiplex_plugin_sdk/operation_receipts.py) | 统一校验封存成功与历史重复回执，拒绝互相冲突的状态。 |
| 修改 | [`sdk/src/telepiplex_plugin_sdk/storage_snapshot.py`](../../sdk/src/telepiplex_plugin_sdk/storage_snapshot.py) | 复用规范化字节计算摘要，支持读取旧 JSON 和限长解压的归档页。 |
| 修改 | [`tests/test_active_query_cost.py`](../../tests/test_active_query_cost.py) | 约束历史清理恢复 SQL 次数。 |
| 修改 | [`tests/test_bot_runtime_startup.py`](../../tests/test_bot_runtime_startup.py) | 核对 Host 新版本。 |
| 修改 | [`tests/test_central_config_lifecycle.py`](../../tests/test_central_config_lifecycle.py) | 验证跳过无变化进程、异常路由修复、并发配置保护和同层启动失败隔离。 |
| 修改 | [`tests/test_deployment_contract.py`](../../tests/test_deployment_contract.py) | 核对 SDK 版本。 |
| 修改 | [`tests/test_feature_builder.py`](../../tests/test_feature_builder.py) | 让构建依赖检查使用当前 SDK。 |
| 修改 | [`tests/test_feature_catalog_updater.py`](../../tests/test_feature_catalog_updater.py) | 核对新旧 Host 的 Search 版本选择。 |
| 修改 | [`tests/test_interaction_coordinator.py`](../../tests/test_interaction_coordinator.py) | 验证丢失回执后只能再次确认符合条件的封存。 |
| 修改 | [`tests/test_next_actions.py`](../../tests/test_next_actions.py) | 验证无操作不发卡、唤醒、计时及删除退避。 |
| 新增 | [`tests/test_operation_cache.py`](../../tests/test_operation_cache.py) | 验证活动项及未确认交接保护，核对季集解析。 |
| 修改 | [`tests/test_operation_pipeline_e2e.py`](../../tests/test_operation_pipeline_e2e.py) | 用真实协调器验证交接连续丢回执后重启，保证只下载、发布、启动整理各一次。 |
| 修改 | [`tests/test_plugin_manager.py`](../../tests/test_plugin_manager.py) | 验证单次目录发现、缓存降级、管理首页与诊断统计开销。 |
| 修改 | [`tests/test_plugin_rpc.py`](../../tests/test_plugin_rpc.py) | 验证大帧往返不损失正文且日志只含摘要。 |
| 修改 | [`tests/test_plugin_supervisor.py`](../../tests/test_plugin_supervisor.py) | 验证取消启动时回收真实测试子进程。 |
| 修改 | [`tests/test_search_timeouts.py`](../../tests/test_search_timeouts.py) | 覆盖空闲输入到期、持久确认保护和命令恢复。 |
| 新增 | [`tests/test_snapshot_history.py`](../../tests/test_snapshot_history.py) | 覆盖只读预览、重复压缩、重放、还原及不满足条件时拒绝。 |
| 修改 | [`tests/test_technical_identity_migration.py`](../../tests/test_technical_identity_migration.py) | 核对五个 Feature 的版本、SDK 依赖和技术身份。 |
| 新增 | [`docs/audits/2026-12-15-runtime-optimization.md`](../../docs/audits/2026-12-15-runtime-optimization.md) | 本次交付记录、验证结果和维护说明。 |
| 修改 | [`update.md`](../../update.md) | 追加本地 3.12.1 变更摘要，保留历史记录。该文件不纳入同步清单。 |
| 重新生成 | [`.telepiplex-publish.sha256`](../../.telepiplex-publish.sha256) | 由同步准备脚本生成本地源码摘要。 |
