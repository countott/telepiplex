# Telepiplex 3.12.0 本机升版交接

本次升版包含[连载剧已播合集与退出修复](2026-12-14-ongoing-series-and-cancel.md)和[搜索超时恢复](2026-12-14-search-timeout-recovery.md)。两份记录保留各自测试时的源码状态。下表为本轮完成后的本机版本，尚未发布。

| 组件 | 原版本 | 新版本 | 用途 |
| --- | --- | --- | --- |
| Host | 3.11.0 | 3.12.0 | 退出、取消和超时后释放搜索交互 |
| SDK | 2.4.0 | 2.5.0 | 校验 `episode_range` 和文件中的集号 |
| Download | 2.4.0 | 2.5.0 | 随下载完成事件传递范围和字幕上下文 |
| Search | 2.12.1 | 2.13.0 | 选择已播合集，处理退出和查询超时 |
| Rename | 2.5.1 | 2.6.0 | 按已选范围整理可唯一定位的分集 |
| Sync | 2.1.4 | 2.2.0 | 排除范围外或单文件多集的目标 |
| Caption | 1.4.0 | 1.5.0 | 逐集核对身份并查找字幕 |

Host API 保持 1.11，配置版本保持 v3。已有安装建议先更新 Host，再更新 Download、Rename 和已安装的 Caption、Sync，最后更新 Search。旧版 SDK 无法读取新增的范围字段。SDK 随 Feature 提供，无需单独安装。首次安装仍按[依赖说明](../../README.md)操作。

## 本轮文件

路径相对项目根目录。本轮修改 33 个文件，新增本记录，无删除或重命名。

| 文件 | 本轮用途 |
| --- | --- |
| `app/115bot.py` | 更新 Host 运行时及发布脚本识别的版本 |
| `sdk/pyproject.toml` | 声明 SDK 2.5.0 |
| `examples/echo_feature/pyproject.toml` | 将本地示例的 SDK 依赖对齐到 2.5.0 |
| `app/runtime/config_settings.generated.json` | 从五个 Feature 重新生成版本信息，两个配置模板内容均未改变 |
| `features/download/manifest.yaml`、`features/download/pyproject.toml`、`features/download/README.md` | 更新 Download 清单、包版本及 SDK 依赖，说明下载交接和构建路径 |
| `features/search/manifest.yaml`、`features/search/pyproject.toml`、`features/search/README.md` | 更新 Search 清单、包版本及 SDK 依赖，说明已播合集、退出和构建路径 |
| `features/rename/manifest.yaml`、`features/rename/pyproject.toml`、`features/rename/README.md` | 更新 Rename 清单、包版本及 SDK 依赖，说明范围限制和构建路径 |
| `features/sync/manifest.yaml`、`features/sync/pyproject.toml`、`features/sync/README.md` | 更新 Sync 清单、包版本及 SDK 依赖，说明目标过滤和构建路径 |
| `features/caption/manifest.yaml`、`features/caption/pyproject.toml`、`features/caption/README.md` | 更新 Caption 清单、包版本及 SDK 依赖，说明逐集匹配 |
| `features/caption/CHANGELOG.md` | 记录 Caption 1.5.0 的匹配范围 |
| `README.md`、`README_EN.md` | 同步中英文版本表和已有安装的升级顺序 |
| `update.md` | 记录本轮组合版本和功能变化 |
| `tests/test_bot_runtime_startup.py` | 校验 Host 启动时的版本 |
| `tests/test_deployment_contract.py` | 校验 SDK 版本 |
| `tests/test_feature_builder.py` | 使模拟依赖缺失的构建测试继续命中示例中的真实 SDK 依赖 |
| `tests/test_feature_catalog_updater.py` | 保留旧 Host 的兼容版本并验证新 Host 可获取 Search 2.13.0 |
| `tests/test_technical_identity_migration.py` | 校验五个 Feature 的版本与 SDK 依赖 |
| `features/search/tests/test_config_schema_contract.py`、`features/search/tests/test_feature_service.py` | 核对 Search 的配置契约、清单、依赖和构建示例 |
| `features/download/tests/test_feature_runtime.py`、`features/rename/tests/test_feature_processor.py`、`features/sync/tests/test_feature_runtime.py` | 核对各自包版本、SDK 依赖和文档构建路径 |
| `docs/audits/2026-12-14-version-handoff.md` | 新增本机升版清单及验证结果 |

## 本地验证

使用项目指定的 Python 和[本机临时字幕依赖](2026-12-14-ongoing-series-and-cancel.md#本地验证)。下方 `DEPS` 指向该临时目录。

```bash
cd /Users/young/Documents/Telepiplex
PY=/Users/young/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=".:sdk/src:$DEPS"
"$PY" scripts/generate_config_templates.py --check
"$PY" -m pytest -q -p no:cacheprovider --tb=short tests -rs --disable-warnings
for module in search rename download sync caption; do
  (
    cd "features/$module" &&
    PYTHONPATH="src:../../sdk/src:$DEPS" "$PY" -m pytest -q -p no:cacheprovider --tb=short -rs tests
  )
done
set -o pipefail
for run in {1..10}; do
  printf '%s ' "$run"
  "$PY" -m pytest -q -p no:cacheprovider --tb=short \
    tests/test_search_timeouts.py tests/test_button_lifecycle.py tests/test_operation_pipeline_e2e.py \
    -k 'search_timeouts or search_exit or exit_with_lost or expired_telegram or control_timeout or empty_search_control or hung_busy or finish_clears or search_cancel_that_never' | grep -vE '^[.sFExX ]+\[' || exit 1
done
test ! -e .git && test ! -e .worktrees && test -d .stfolder
```

全量通过 6,271 项，跳过 3 项，退出码均为 0。Host 与 SDK 通过 1,038 项，Search 3,710 项，Rename 537 项，Download 273 项，Sync 163 项，Caption 550 项。跳过的测试需要正式发布包矩阵、真实 Search 配置或联网开关。Rename 有两条既有的 `logger.warn` 弃用警告。

退出与超时回归另跑 10 轮，每轮 14 项和 15 个子测试全部通过，未重复计入全量总数。测试使用模拟时钟和受控的阻塞响应，未连接线上服务。

配置生成检查与本机目录标记检查通过。另在临时目录用 `PIP_NO_INDEX=1` 和项目构建器的 `_run_wheel`（`python -m pip wheel --no-deps --no-build-isolation`）试构建 SDK、五个 Feature 和 Echo 示例。七个 wheel 的名称、版本与项目声明一致。五个 Feature 的清单、运行时配置描述、入口、SDK 精确依赖和中英文版本表校验通过。SDK 包内包含 `episode_markers.py` 和带范围校验的 `media_metadata_v2.py`。

本机只有源码变更，临时试构建目录已清理。未生成正式 `.tpx`、镜像或发布标签。待 Syncthing 显示 `Up to Date / 最新` 后，由用户在 Unraid 的 `/mnt/user/archives/Life Hacker/Telepiplex` 手动检查与发布。
