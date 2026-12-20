# Plex Management Feature

2.2.2 按媒体库列出 Plex 已接受和未能提交的扫描请求，提交失败时可用 `/scan` 重试。

2.2.1 用户点击扫描时重新确认媒体库，立即执行的任务沿用该次确认结果。

2.2.0 根据已整理的单集文件生成范围内的同步目标，跳过越界集和多集单文件。Plex 扫描仍由用户触发。

2.1.4 将分类目录和 TMDB 凭据的配置入口指向 Host 公共配置页；Plex 扫描行为保持不变。

集中配置：Host 3.10.0 起统一编辑 `/config/config.yaml` 的 `features.sync` 分区；公共目录和 TMDB 凭据位于 `shared`。Telegram `/config` 的修改写入同一主文件，安装包默认值和运行快照不作为独立编辑入口。

2.1.2 仅升级随包 SDK 至 2.2.2，保持构建依赖一致；Plex 业务代码未改。

2.1.1 仅同步 SDK 2.2.1 的字幕内容日志脱敏修复；Plex 扫描、增强与手动入口不变。

当前版本：`2.2.2`；本地构建使用 SDK `2.9.0`；要求 Host API 1.11。本轮配套 Host `3.18.0`。用户可从整理完成后的选择卡主动进入 Plex 扫描；地址或 Token 未配置时隐藏入口。优先扫描本次分类对应库，未配置映射时显示既有媒体库选择，不自动扫描全部库。

`features/sync` 是独立 Feature 源码目录。Telepiplex 将其构建为不可变 `.tpx`，并在 Telepiplex 容器内以独立 venv/子进程运行。

## 升级到 2.0.0

1.0.0 删除了本地 AI 配置。更新 Feature 前，先编辑 `/config/plugins/sync/config.yaml`，删除整个 `ai:` 配置段并保留其他现有值，然后再执行更新。

Telepiplex 对删除或改名的配置字段采用 fail-closed 策略；如果旧 `ai:` 段仍在，更新会返回 `config_migration_required`，当前 release 和配置保持不变。删除该段后，剩余 Plex、TMDB、Fanart.tv、分类目录和 MCP 配置可直接通过 schema 验证。

## 独立手动管理

sync 2.1.3 不订阅 rename 事件，也不会在 rename 完成后自动扫描 Plex。扫描由用户通过 Telegram 命令、整理后的「扫描 Plex」按钮或带确认令牌的 MCP 写工具发起；按钮只启动扫描，不启动海报／音轨／字幕增强。rename 的成功或失败不依赖 sync 是否安装、启用或可用。`library.sync` 继续只提供查询能力，新增 `scan_status` 仅检查配置完整性，不联系 Plex。

用户明确发起增强 Job 后，Plex 自己负责识别、匹配和基础元数据，插件执行：

```text
scanning -> artwork -> audio -> subtitle -> completed
```

部分文件定位失败时，已定位文件继续增强并记录 warning。任务只有完整执行后才标记 `completed`；进程停止时的活动任务标记 `interrupted`。原子 claim 和持久化步骤结果用于避免重复执行已经完成的工作。

增强 Job 的媒体身份只接受 `media_metadata v2`；作品名、范围与 provider 引用从冻结合同读取，最终文件路径从独立整理结果读取。v2 不携带原始语言或海报，音轨与无字海报阶段按运行时需要请求 TMDB/Fanart.tv。

## Telegram 命令

同一张任务卡的海报翻页、选择进度和状态更新沿用原消息；文字转海报直接更新原消息，海报后的文字进度更新原 caption。已知消息编辑失败最多重试三次，仍失败时保留原消息游标和按钮，等待后续同目标更新继续；不通过另发文字或替代卡片恢复。新任务和重新打开待选项仍沿用原有的新发入口。

- `/sync` 查看最近的入库任务。加上编号，例如 `/sync 12`，可以查看单个任务或继续选择海报、音轨和字幕。
- `/scan` 列出可用的 Plex 媒体库。选择一个库或全部库后立即提交请求，请在 Plex 中查看扫描进度。这是独立手动操作，不创建增强任务。
- `/sync_config`：交互配置 Plex、TMDB 和 Fanart.tv。MCP 仅通过 YAML 配置。

## 配置与 MCP

集中模式运行配置来自主文件的 `features.sync` 分区；仓库中的默认值和 schema 分别是 `config.default.yaml` 与 `config.schema.json`。状态库由 Telepiplex 放在该 Feature 的私有 state 目录。

Plex 客户端和 MCP 都延迟初始化。Plex 配置缺失或 MCP 启动失败不会阻止 Feature 进程，更不会阻止 Telepiplex/Bot 启动。提供只读 `library.sync` capability（`get_job`、`list_jobs`），直接查询本地任务库，无需 Plex 凭据或连接。其他 capability 方法在初始化外部服务前拒绝。

MCP 对外地址由 `mcp.host`、`mcp.port`、`mcp.path` 控制；非本机监听必须配置 `mcp.auth_token`。MCP 只读工具直接执行；扫描、海报、音轨、字幕和 Job 重试等写工具先返回十分钟有效的一次性确认令牌，调用方再次提交该令牌后才执行。

纯本地验证构建（不读取 Git 元数据）：

```bash
python tools/build_feature.py features/sync /tmp/sync-2.2.2.tpx \
  --repository local/telepiplex --branch main \
  --commit 0000000000000000000000000000000000000000
```

现役扫描、选择和配置按钮使用 `sync:` 回调；旧 `plex:` 按钮已过期，请重新发送对应命令。取消会在当前 Plex 调用结束并记录结果后停止后续写入，已完成变更保留。

旧增强 Job 恢复时，同一次执行内复用作品的 TMDB details 和 Plex show 描述元数据；24 集同作品只读取各一次，缓存不落库、不跨 Job 或重试。音轨、字幕选择状态不进入缓存，后续读取会重新请求 Plex；海报写入保留 adapter 的刷新行为。

旧 Job 的文件定位每轮只读取一次媒体库并批量匹配路径，目录与多 part 的规则保持不变，重复候选仍拒绝。默认立即定位，再按 5、10、20、30、30…秒退避；`plex.scan_poll_interval` 是初始间隔，上限 30 秒，`plex.scan_timeout` 是每库总预算。默认 300 秒预算最多读取 13 轮（包含第 300 秒最后一次定位）。相较固定 5 秒轮询，后段新媒体可能最多约 30 秒后才被发现，日志会显示下一次等待。等待以最长 1 秒的小段检查取消；当前远端调用仍需先返回。独立 `/scan` 只提交扫描，不执行这些定位轮询。
