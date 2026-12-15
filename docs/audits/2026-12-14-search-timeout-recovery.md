# Telepiplex 搜索退出与超时恢复验证

本轮继续检查[连载剧搜索时的退出卡死](2026-12-14-ongoing-series-and-cancel.md)。验证标准是旧操作不能继续占用用户，旧按钮和迟到结果不能恢复任务，已中断的搜索不能发起新下载。已经交给 Download 的任务不受搜索计时器影响。

## 复现和修复

| 故障 | 改动前的本机复现 | 修复后的行为 |
| --- | --- | --- |
| 退出响应丢失、空响应、计划过期或消息类型冲突 | 旧任务仍在等待输入，同一用户发起下一任务时被拒绝 | 核对原任务、所有者、版本和当前消息后结束仍未推进的搜索。按钮失效，下一命令可以进入。 |
| Telegram 回执超时 | 按钮已被认领，取消请求尚未发出就抛出异常 | 回执等待最多 3 秒，失败仍继续分发有效的任务控制。 |
| 消息编辑卡住、回调处理进程退出 | 状态投递锁被占用，或任务已结束但按钮仍标记为处理中 | 单次消息编辑上限 10 秒。终态与清除按钮占用在同一数据库事务内完成。 |
| 取消中迟迟没有最终回报 | Host 保留任务，用户无法继续 | 连续 60 秒没有更新时在原消息中断搜索。按钮处理期间按最近活动单独计算 60 秒。 |
| 输入会话过期、后台搜索停滞 | 会话或单次网络请求过期后，Host 仍可能保留任务 | 输入等待 30 分钟，运行中连续 15 分钟无更新时结束搜索。Host 每 5 秒巡检，常规命令到达时也检查。 |
| 索引器发现、聚合查询或直搜底层请求挂起 | 可能一直等待线程，直搜还在刷新等待提示 | 普通搜索共用已配置的总查询时间，直搜同样应用总超时。默认 200 秒。聚合超时保留已返回的结果，全部失败时提供重试与退出。 |
| 已排队的提交在中断后才开始运行 | 延迟执行的测试任务仍调用模拟下载服务 | 任务开始、提交前和交接时检查状态。中断后旧任务不能再次提交。 |

Host 先持久化中断并释放用户，再并行通知 Search 和刷新 Telegram。两项收尾各最多等待 3 秒。消息投递失败时保留原有按钮清理机制。即使旧按钮仍显示，也不能再次触发任务。超时表示 Host 已结束此次交互。同步网络线程可能在其底层超时前继续运行。

30 分钟沿用交互会话期限。15 分钟为本轮选取的无进度保护时间，覆盖最长 600 秒的 Prowlarr 查询配置。60 秒允许通常为 30 秒的按钮请求先自行结束。这些 Host 阈值只作用于 Search 交接前的活动交互，排除配置写入和回滚。未对真实下载、文件移动或 Plex 扫描设置统一限时。

## 本轮文件清单

新增 3 个文件，修改 14 个文件，无删除或重命名。以下路径相对项目根目录。

| 操作 | 文件 | 用途 |
| --- | --- | --- |
| 新增 | `app/runtime/search_timeouts.py` | 定期和按需检查过期，保护新版本及已交接任务，限时通知和更新界面。 |
| 修改 | `app/115bot.py` | 启动并在关机时停止超时检查。 |
| 修改 | `app/runtime/interaction_coordinator.py` | 保存终态时同步解除按钮占用。 |
| 修改 | `app/handlers/interaction_handler.py` | 处理超时后的下一条命令，限制回执及消息编辑等待，保留控制响应的消息类型。 |
| 修改 | `app/handlers/plugin_handler.py` | 对经过当前按钮验证的退出请求，处理超时、过期、无路由及未生效的响应。 |
| 修改 | `features/search/src/telepiplex_search/service.py` | 共用片源查询期限，清理后台任务并阻止旧回报、旧提交或误清新会话。 |
| 修改 | `features/search/src/telepiplex_search/raw_search.py` | 为 `/pr` 直搜设置整次查询上限。 |
| 新增 | `tests/test_search_timeouts.py` | 验证超时前后、无输入自动恢复、连续命令和其他任务隔离。 |
| 修改 | `tests/test_bot_runtime_startup.py` | 验证检查任务随 Host 启停。 |
| 修改 | `tests/test_button_lifecycle.py` | 验证异常退出、Telegram 回执和编辑阻塞、空响应以及数据库按钮状态。 |
| 修改 | `tests/test_operation_pipeline_e2e.py` | 通过本地 Unix 套接字和真实 Search 处理器验证取消超时后开启新搜索。 |
| 修改 | `features/search/tests/test_feature_service.py` | 覆盖忽略取消的规划器、索引器与聚合查询超时、推迟执行的提交。 |
| 修改 | `features/search/tests/test_raw_search.py` | 模拟底层适配器不按时返回，验证直搜超时后可重试。 |
| 修改 | `README.md` | 说明搜索交互的恢复时间。 |
| 修改 | `README_EN.md` | 对齐英文操作说明。 |
| 修改 | `features/search/README.md` | 列出不同阶段的期限、提示和处理边界。 |
| 新增 | `docs/audits/2026-12-14-search-timeout-recovery.md` | 记录本轮故障、实际验证和文件清单。 |

## 本地复验

在 Mac 本地执行。使用项目指定的 Python 3.12 和上一轮安装到项目外的临时字幕依赖。完整环境准备命令见[上一轮本地验证](2026-12-14-ongoing-series-and-cancel.md#本地验证)。下方 `DEPS` 为同一临时目录。测试没有连接真实 Telegram、Prowlarr、115 或 Plex。

```bash
cd /Users/young/Documents/Telepiplex
PY=/Users/young/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=".:sdk/src:$DEPS"
"$PY" -m pytest -q -p no:cacheprovider --tb=short tests -rs --disable-warnings
for module in search rename download sync caption; do
  (
    cd "features/$module" &&
    PYTHONPATH="src:../../sdk/src:$DEPS" "$PY" -m pytest -q -p no:cacheprovider --tb=short -rs tests
  )
done
for run in {1..10}; do
  "$PY" -m pytest -q -p no:cacheprovider --tb=short \
    tests/test_search_timeouts.py tests/test_button_lifecycle.py tests/test_operation_pipeline_e2e.py \
    -k 'search_timeouts or search_exit or exit_with_lost or expired_telegram or control_timeout or empty_search_control or hung_busy or finish_clears or search_cancel_that_never'
done
test ! -e .git && test ! -e .worktrees && test -d .stfolder
```

14 项关键回归连续 10 轮全部通过，每轮另有 15 个子测试通过。长时间阈值使用模拟时钟检查到期前和到期时的状态。网络及界面挂起使用异步等待或阻塞的模拟适配器，并缩短测试等待时长。未在真实服务器上等待 30 分钟或处理历史任务。

| 全量测试 | 通过 | 跳过 |
| --- | ---: | ---: |
| Host 与 SDK | 1,038 | 1 |
| Search | 3,710 | 2 |
| Rename | 537 | 0 |
| Download | 273 | 0 |
| Sync | 163 | 0 |
| Caption | 550 | 0 |
| 合计 | 6,271 | 3 |

全量命令退出码均为 0。跳过项需要真实 Search 联网配置或发布包矩阵。Rename 仍有两条既有的 `logger.warn` 弃用警告。文件清单、Python 语法和本机目录标记检查通过。

本轮未升版本，未执行 Git 或发布。待 Syncthing 显示 `Up to Date / 最新` 后，由用户在 Unraid 的 `/mnt/user/archives/Life Hacker/Telepiplex` 检查。
