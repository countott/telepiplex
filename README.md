# Telepiplex

**在 Telegram 里完成影视搜索、115 下载与媒体整理。**

[English](README_EN.md) · [快速开始](#快速开始) · [日常使用](#日常使用) · [模块说明](#功能模块) · [MIT License](LICENSE)

用 Telepiplex 管理自己的影视库。向 Telegram 机器人发送片名或作品链接，选好片源和保存目录，确认后就能跟踪 115 下载和整理进度。已有影片也可以单独整理、补字幕，或在 Plex 中发起媒体库扫描。

Telepiplex 支持自托管。用一个 Docker 容器运行 Host，再到 Telegram 按需安装和更新各个模块。

```mermaid
flowchart LR
    A[片名或作品链接] --> B[确认作品与季集范围]
    B --> C[选择片源和保存目录]
    C --> D[115 离线下载]
    D --> S[外挂字幕查找（caption 按需安装）]
    S --> E[文件识别与整理]
    E --> F[报告整理结果]
    G[115 存量目录] --> E
    H[手动发起 Plex 扫描] --> I[Plex 媒体库]
```

自动任务结束于媒体整理。Plex 扫描需要单独发起，并依赖你已有的媒体访问或挂载方案。

## 能做什么

- **先确认作品，再找片源。** Wikipedia 与 Wikidata 用于发现作品，TVDB、TMDB、豆瓣和 AniList 按各自职责补全已确认资料。同名作品交给你选择，搜索不依赖 AI。
- **按电影、全剧、整季、已播合集或单集搜索。** 通过 Prowlarr 查询已配置的索引器，校验作品身份、年份和季集范围，再去重、排序。2160p、1080p 和其他分辨率各显示评分最高的 8 条片源，按来源分组。
- **下载到 115 并跟踪进度。** 支持扫码或 Access/Refresh Token 授权、保存目录选择、Token 自动刷新和下载状态轮询。
- **按真实文件整理。** 逐文件识别电影、剧集和外挂字幕，生成统一目录与文件名；无法可靠映射的文件保留原位，目标冲突单独报告。
- **在 Telegram 管理模块。** 安装、配置、更新、启停和回滚均有交互入口；常规模块更新不需要重启 Host 容器。
- **保留可排查的任务记录。** 各阶段复用自己的状态消息，拦截过期按钮和重复提交，输出人类可读日志与结构化诊断日志。

## 功能模块

| Feature | 用途 | 安装依赖 | 详细说明 |
| --- | --- | --- | --- |
| `download` | 115 授权、离线下载与存储访问 | 无 | [模块说明](features/download/README.md) |
| `search` | 作品确认、元数据补全与片源搜索 | `download` | [模块说明](features/search/README.md) |
| `rename` | 下载后整理与 115 存量媒体整理 | `download`、`search` | [模块说明](features/rename/README.md) |
| `sync` | 手动管理 Plex 扫描与资料增强 | 无 | [模块说明](features/sync/README.md) |
| `caption` | 为下载和已有影片补字幕，也可以只按片名查找字幕 | `download`、`search`、`rename` | [模块说明](features/caption/README.md) |

首次使用完整搜索与整理流程，依次安装 `download → search → rename`。`sync` 按需安装；`caption` 安装后可在 rename 前查找外挂字幕，也支持通过 `/caption` 或 `/caption scan` 选择媒体目录，以及无视频的 `/caption 片名 年份`。

## 快速开始

### 1. 准备运行环境

需要一台可运行 Docker Compose 的服务器。当前正式镜像构建目标为 **Linux / amd64**。

准备好 Telegram Bot Token、你自己的 Telegram 数字用户 ID，以及可用的 115 授权。使用片源搜索时，还需要一个已配置索引器的 Prowlarr 实例。容器应能访问 Telegram、115 和所启用的元数据服务。

从仓库下载源码 ZIP 并解压，在解压目录准备配置：

```bash
mkdir -p data
cp config/config.yaml.example data/config.yaml
```

编辑 `data/config.yaml`，至少替换 `bot_token` 与 `allowed_user`。`allowed_user` 是数字用户 ID，不是用户名；当前权限配置只允许一个用户。

```yaml
log_level: info
bot_token: "your_bot_token"
allowed_user: 123456789
plugins:
  root: /config/plugins
  catalog: https://raw.githubusercontent.com/countott/telepiplex/catalog/catalog.yaml
  catalog_refresh_interval: 21600
```

所有配置统一放在 `/config/config.yaml`，完整字段见 [主配置模板](config/config.yaml.example)：Bot 与日志、`plugins` 运行环境、`shared` 公共目录和 TMDB 凭据、`features` 各插件策略分别分区。

### 2. 启动容器

编辑 [docker-compose.yaml](docker-compose.yaml)，把默认占位挂载 `/to/your/path/config:/config` 改为刚才准备的目录：

```yaml
volumes:
  - ./data:/config
```

然后运行：

```bash
docker compose up -d
docker logs -f telepiplex
```

默认使用正式镜像 `ghcr.io/countott/telepiplex:latest`。Bot 使用轮询接收消息，默认 Compose 不需要暴露端口。Unraid 用户也可以使用同一镜像，将持久化目录映射到容器的 `/config`。

配置文件在容器内的实际位置是 `/config/config.yaml`。Prowlarr、Plex 等服务地址必须从容器内可达；容器中的 `127.0.0.1` 指向容器自身。

### 3. 安装并配置模块

在 Telegram 打开你的 Bot，发送 `/start` 查看可用命令。首次使用时，发送 `/plugin` 打开模块管理。

要搜索片源并下载到 115，先安装 `download`，再安装 `search`。需要自动整理时，继续安装 `rename`。只有所需模块都已启用，才会显示安装按钮。缺少依赖时，请先安装列表中提示的模块。安装和更新按钮会选用与当前 Host 兼容的最新稳定版。Telepiplex 不会自动安装模块。

可以先填写主配置，再安装模块。也可以发送 `/config` 选择公共配置或模块设置，确认后保存到同一份主配置。

请先升级 Host 至 3.19.0，再更新对应插件。Download、Search、Rename 和 Caption 的普通设置由 Host 直接打开。`/search_config`、`/rename_config` 和 `/caption_config` 保留为快捷入口。115 授权由 Download 执行，Sync 保留原入口。

进入普通配置分组后，可以连续修改多个字段。面板会标出“待保存”，显示修改摘要并隐藏敏感值。点字段可修改或撤销本项。点“确认保存”统一校验并写入，点“取消全部修改”或发送 `/q` 放弃整组。校验失败可继续修正。若其他操作改了同一字段，请重新打开分组核对。

“确认保存”只需点一次。面板显示“正在保存设置”时，请等待结果。若需要重载模块，Telepiplex 默认会在新实例启动后等待 10 秒，再检查运行状态。看到“设置已生效”后无需再执行 `/reload`。

例如在 `/rename_config` 的“AI 整理”里，可以一起改地址、API Key 和模型。Search 的部分接口参数还可点“选择其他来源”跨来源暂存。共享 TMDB 凭据、目录与用途、115 授权和迁移修复各自独立操作。

| 模块 | 首次配置内容 |
| --- | --- |
| `download` | 完成 115 授权并设置保存目录 |
| 公共配置 | 一次设置四分类目录、Plex 库映射和 TMDB 凭据 |
| `search` | 填写 Prowlarr 地址与 API Key，按需配置 TVDB 等元数据来源 |
| `rename` | 按需配置用于文件映射的 AI 地址、API Key 与模型；不再配置 TVDB |
| `sync`（可选） | 填写 Plex 地址与 Token；增强功能按需配置 Fanart.tv |

在“115 目录与用途”中，按提示用 JSON 新建目录，例如 `{"id":"movies","name":"电影","path":"/电影"}`。再把该 ID 绑定到手动下载等用途。

115 目录在 `shared.directories` 定义一次。手动下载菜单和媒体分类在 `shared.directory_roles` 分别设置顺序和显示名称；只有显式添加的目录才会出现在手动菜单。使用 Telegram `/config` 可以在安装插件前填写基础参数；高级参数仍可编辑主 YAML 后执行 `/reload`。

旧版本升级时保留原主配置，不要先用新模板覆盖。首次启动会将旧 `/config/plugins/<plugin_id>/config.yaml` 迁入主文件并保留原文件；迁入后只使用主文件。多个旧配置的公共目录或非空 TMDB 凭据不一致时，迁移停止并指出冲突字段，修正后重启；不会自动挑选一个覆盖。集中模式要求 Download 2.3.0 或更高兼容版本，旧 Download 会提示升级，不继续向运行快照写授权。插件代码回滚保留主配置中的最新设置和 Token，目标版本不兼容时拒绝回滚。

Host 3.10.1 修复升级顺序导致的失败重试：缺少依赖时在准备安装包前提示；此前已提交但未激活的同一版本，在安装包内容和校验和一致时可继续激活，不再被 `release_exists` 永久阻挡。升级失败后无需删除版本目录或重新填写配置。此前卡住的 Search 2.11.2、Rename 2.4.6 可在升级 Host 后重试原版本，不需要重打 Feature 包。

Wikipedia、Wikidata、豆瓣和 AniList 不需要 API Key。search 没有 AI 配置；rename 的 AI 仅处理规则无法确定的文件映射，不能确认作品身份、覆盖外部元数据或授权删除。通过 Telegram 保存配置时会执行校验和运行实例切换；失败则恢复旧配置与旧路由。

## 日常使用

### 搜索并下载

发送准确片名，可以附带年份或明确季集范围：

```text
/s 星际穿越 2014
/s 西部世界
/s 西部世界 S01
/s 西部世界 S01E01
```

也可以直接发送豆瓣、Wikipedia、Wikidata、TVDB、TMDB 或 AniList 的作品链接；链接直接发到对话中，不要加 `/s` 前缀。

确认作品后，如果资料中有导演剪辑版、加长版等剪辑版本，海报下方会出现版本按钮。选定版本后只显示有对应标记的片源。选「不限版本」也能看到未标注版本的片源。查询结束后，点「切换版本」即可改选，无需重新搜索。片源标明画幅时，文件大小后会显示 IMAX、OPEN 或 WIDE。

在 2160p、1080p 和「其他」之间切换，即可查看对应的片源。Telepiplex 按 `scoring` 配置为每个分辨率选出前 8 条，蓝光重封、流媒体等来源只在组标题显示一次。如果下载链接不可用或无法确认归属，列表会移除该条，按原排名补位。请重新选择并确认下载。详见[片源排序与分组](features/search/README.md#片源排序与分组)。

选好下载范围后，点击片源编号，核对片源标题和 115 保存目录。点击“确认下载”才会提交。下载完成后，已启用的 `rename` 会整理文件。未安装或未启用时，消息会显示“已下载，未自动整理”和保存目录。

**换片源时，先看确认页的覆盖提示。** 普通搜索选中片源后，Telepiplex 按整理后的目录和文件名检查 115。已有同一电影或同一集时，确认页会列出旧视频和大小。点击“确认下载”后，整理时默认覆盖已告知且未变化的对应视频，即使扩展名不同。合集只替换实际下载到且能对应的集数。已移到本地的文件不参与检查。

如果整理时才发现已有视频，或文件在下载期间发生变化，会先显示“确认覆盖”和“停止整理”。停止或等待 30 分钟超时都会保留新旧视频。无法可靠核对文件或同一目标已有多个版本时，保留文件供手动核对。此功能需要 Download 2.12.0、Rename 2.14.0 和 Search 2.23.0 或更高兼容版本。

如果已有片源名称，可用 `/pr Interstellar 2014 2160p` 按原文搜索。这个命令会跳过作品确认。同一批结果的时间顺序不会随等待时间改变。选择片源和保存目录后，仍需点击“确认下载”。

确认后，Telepiplex 会先获取下载链接。如果链接失效、解析超时或与已知的片源标识不符，会返回本次结果。请重新选择并确认，补位片源不会自动下载。

如果已有磁力链接，发送 `/m` 加完整链接。**选择保存目录后会立即提交下载。** 如果没有可选目录，请在 `/config` 中打开“115 目录与用途”，设置“手动下载菜单”。

连载剧从第 1 集起连续播出至少两集时，可以选择“已播合集”或单集。例如全季 22 集、已播 8 集，选择“已播合集（第 01–08 集）”只查找明确覆盖这 8 集的片源。之后更新的集数需要另行搜索。片源确认页的“退出”会结束本次搜索，不提交下载。

搜索需要准确的影视名称，不支持描述性找片、错别字推断或截图识别。Season 0、Special、OVA、OAD 等附加内容不进入搜索；未播、日期未知或缺少可靠季集结构时，相关范围会受限，不会猜测补齐。

### 整理已有媒体

发送 `/rename` 选择 115 目录。分类目录会跳过整组文件与成功回执一致的作品。全部未变化时直接结束。若要按最新片名重新核对全部作品，使用 `/rename all`。点击“开始整理”后，Telepiplex 会按作品改名和移动文件。无法确认的文件保留在原目录。

典型结果如下，实际名称来自已确认元数据：

```text
真人电影/
└── 星际穿越 (2014) ⋯ Interstellar/
    └── Interstellar.mkv

真人剧集/
└── 西部世界 (2016) ⋯ Westworld/
    └── Westworld Season 01/
        ├── Westworld S01E01.mkv
        └── Westworld S01E01.chi.srt
```

电影目录使用 `中文名 (年份) ⋯ Title`，剧集根目录使用 `中文名 (首播年份) ⋯ Title`。`Title` 为已确认的命名外文标题：日本动画优先 Romaji，真人作品及非日本动画使用英文；电影视频不增加年份，同一剧集所有季共用作品首播年份，季目录和单集文件不重复加年，继续使用现有季集编号。已核验字幕按正文标记 `.chi` 或 `.cht`，保留实际扩展名。同一电影或同一集有多个正片时，在下载任务卡选定要保留的视频。全部确认并重新核验文件树后才清理其余候选。取消或超时会保留尚未清理的文件。

**下载清理与存量整理的规则不同。** Download 保留达到 `minimum_video_size_mib` 的视频（默认 **100 MiB**），以及经 Caption 核验正文、符合原始语言要求且唯一关联视频的 SRT、ASS、SSA 字幕。非英语作品只接受中文单语，简中优先。缺少作品或语言证据的字幕先保留，在 Rename 确认作品后再检查。无法确定归属的字幕保持原位。其他文件继续清理。阈值为 `0` 时仍会筛选字幕和清理杂项。没有合格视频时会在删除前停止。Caption 未安装或停用时仍按原规则清理所有非视频文件。存量 `/rename` 会保留无法匹配的文件并报告待确认项。详见 [Download 清理说明](features/download/README.md)。

### 给已有视频补字幕

发送 `/caption` 选择目录，扫描结束后点“开始补字幕”。系统先处理能确定的作品，再集中请你逐部选片或确认原始语言。例如 100 部电影里第 3 部有重名，其他 99 部会先处理。点“跳过本部”会保留这部作品的所有视频，稍后可以继续。

没找到合格字幕且部分来源暂时不可用时，如果还有足够时间和候选名额，系统会等 2 秒，只对这些来源重试一次。正常返回空结果、限流或需要授权的来源不会自动重试。

在 Telegram 中选中提示补字幕的结果消息，点“回复”，发送 `/caption`。单个视频会直接进入核对，多项结果可先查看明细，再点“核对未完成项”。明细每页 10 项，未完成项排在前面。核对范围后点“开始补字幕”。旧消息中的 `/caption results <任务码>` 和 `/caption resume <任务码>` 仍可在原会话发送。

- 手动扫描会跳过已核实的字幕，单独列出发生变化的文件。
- 下载后自动补字幕时，已查过但没补齐的视频和还没处理的视频可以一起核对。已替换或缺失的文件单独列出，其他核验通过的视频可继续补字幕，无需重新下载或整理。目录读取不完整或整理记录无法一一对应时，本次续处理会停止。

### 管理 Plex

安装并配置 `sync` 后，发送 `/scan`。选择一个或全部媒体库后，Telepiplex 会立即向 Plex 提交扫描请求。扫描进度请在 Plex 中查看。手动扫描不会创建海报、音轨或字幕增强任务。

每条扫描菜单只能提交一次。重复点击会显示进度或上次结果。若显示“结果待核对”，请先在 Plex 查看是否已启动扫描。确认需要另一次扫描时，重新发送 `/scan`。

发送 `/sync` 查看最近的入库任务。要查看某一项或继续选择海报、音轨和字幕，在命令后加任务编号，例如 `/sync 12`。

Telepiplex 不提供 115 到 Plex 的文件挂载。请先确保 Plex 能通过你已有的方案访问媒体；整理完成不会自动触发 Plex 扫描。需要 MCP 管理接口时，参阅 [sync 文档](features/sync/README.md)。

### 常用命令

| 命令 | 作用 |
| --- | --- |
| `/start` | 查看当前可用命令 |
| `/plugin` | 安装、更新和管理模块 |
| `/config` | 设置服务连接、授权和保存目录，也可预先配置未安装的模块 |
| `/reload` | 手动修改配置文件后重新加载设置 |
| `/auth` | 配置 115 授权 |
| `/s`、`/search` | 按准确片名搜索 |
| `/pr` | 按原文搜索片源，跳过作品确认 |
| `/m`、`/magnet` | 用磁力链接下载到 115，例如 `/m magnet:?xt=urn:btih:…` |
| `/rename` | 扫描并整理 115 存量媒体 |
| `/caption` | 查询外挂字幕、扫描目录补字幕或继续未完成的任务 |
| `/scan` | 手动扫描 Plex 媒体库 |
| `/sync` | 查看 Plex 入库任务，按编号继续选择 |

菜单随已启用且依赖可用的模块动态生成。同一用户同时只有一个活动交互；处理中可使用当前消息上的取消按钮。**退出**结束执行前的交互；**取消任务**停止后续工作，已完成的远端变更会如实报告；只有具备可验证逆操作时，才会出现**取消并回滚**。取消下载不会删除已下载文件。

搜索等待输入 30 分钟、运行中连续 15 分钟没有状态更新，或取消中连续 60 秒没有确认时，Host 会结束这次搜索并允许新任务。已交给 Download 的任务继续按下载流程处理。详见[搜索超时与恢复](features/search/README.md#搜索超时与恢复)。

## 配置、日志与更新

所有持久化数据位于 `/config`，备份时应保留整个目录：

| 容器内路径 | 内容 |
| --- | --- |
| `/config/config.yaml` | 全部用户配置的唯一权威文件，包含 Host、Telegram、公共设置和各 Feature 配置 |
| `/config/plugins/<plugin_id>/config.yaml` | 首次迁移后保留的旧配置备份，不再作为生效配置来源 |
| `/config/plugins/<plugin_id>/config.yaml.example` | 已安装 Feature 的包内默认值参考，不是用户配置编辑入口 |
| `/config/plugins` | 模块版本、运行环境与持久状态 |
| `/config/logs` | 按 Host 启动会话分组的日志 |

查看当前日志：

```bash
docker logs -f telepiplex
```

每次 Host 启动会在 `/config/logs/` 建立新会话目录，包含 `telepiplex.human.log`、`telepiplex.machine.jsonl` 和对应 `feature-<plugin_id>` 分类日志。人类日志为中文业务时间线，JSONL 保存结构化诊断信息；敏感字段经脱敏。日志按完整会话保留，最多最近 30 次启动且不超过 30 天。

Feature 通过 `/plugin` 更新。Host 启动时刷新官方目录，默认每 6 小时再次检查；发现更新会通知授权用户，点击“确认更新”后才执行，Telepiplex 不会静默更新。新版本经过校验、独立进程健康检查、旧任务排空和路由切换，失败时保留旧版本。

更新 Host 镜像则需要重建容器：

```bash
docker compose pull
docker compose up -d
```

Host 与 Feature 独立发布，镜像更新不会替你更新已安装模块。新模块要求更高 Host API 时，先更新 Host，再按依赖顺序更新 Feature。

<details>
<summary><strong>高级配置、离线安装与兼容性</strong></summary>

### 高级/离线操作

普通安装使用 `/plugin` 按钮。固定版本或离线包使用 `/plugin install <name@version|artifact.tpx>` 和 `/plugin update <name@version|artifact.tpx>`，也接受容器内已存在的绝对 `.tpx` 路径。

模块面板上的安装和更新按钮只接受第一次选择。要继续操作，请重新发送 `/plugin`。如果没收到结果，可以用 `/plugin status <plugin_id>` 核对当前版本和运行状态。回滚后 60 秒内，在同一聊天中再次发送同一模块的回滚命令，版本未变时只会显示上次结果，避免误切回原版本。

以下两个安装示例只展示历史版本语法；实际使用时以 catalog 中可用且兼容的版本为准：

```text
/plugin install search@1.0.0
/plugin update search@1.0.0
/plugin enable search
/plugin disable search
/plugin rollback search
/plugin remove search
/plugin status search
/plugin doctor
```

`plugins.catalog` 支持 HTTPS 地址或本地文件。官方滚动入口为 `https://raw.githubusercontent.com/countott/telepiplex/catalog/catalog.yaml`。Feature Release 附带完整 catalog 快照，可保存为 `/config/plugins/catalog.yaml`，再将配置指向该路径；离线使用还需要准备相应包与运行依赖。

旧版默认 catalog 是 `<plugins.root>/catalog.yaml`；仅当这个 legacy 文件缺失时，Telepiplex 才回退到官方 URL。已存在的 legacy 文件继续使用本地目录；其他显式本地路径即使当前文件缺失，也保持本地配置意图。远程刷新失败时保留上一次有效目录。

### 大目录与旧配置

download 的 `enable_tree_snapshot_references` 默认关闭，完整树上限为 1,000 个后代节点。download 和 rename 均支持分页快照后，才可显式开启；开启后支持最多 20,000 个节点、深度 8，并在整理前校验全部页面和摘要。快照数据库当前没有自动回收，磁盘占用会随任务增长；回退前需要保留双方快照与活动任务。详细步骤见 [download](features/download/README.md) 与 [rename](features/rename/README.md)。

如需减少历史快照占用，可在两端 Feature 都更新至 SDK 2.5.1 后使用[离线快照工具](archive/audits/2026-12-15-runtime-optimization.md#历史快照维护)。工具默认只预览。用过压缩模式的数据库须先恢复为普通 JSON 再回退到旧版。

当前搜索到整理链路使用 `media_metadata v2`。从旧版本升级时，先阅读各模块迁移说明：例如 search 通过包内迁移删除旧 AI 配置，sync 的旧 `ai:` 段需要按模块文档处理。不要把旧版本的活动任务视为可自动迁移。

### 本地镜像

源码构建使用独立镜像名 `telepiplex:latest`：

```bash
./build.sh
TELEPIPLEX_IMAGE=telepiplex:latest \
TELEPIPLEX_PULL_POLICY=never \
docker compose up -d
```

本地构建不会改变 `ghcr.io/countott/telepiplex:latest` 的正式发布内容。

</details>

<details>
<summary><strong>架构、发布与开发</strong></summary>

### Host 与 Feature

Host 负责 Telegram 接入、命令路由、任务与事件持久化、配置和模块生命周期。Feature 在各自 Python 虚拟环境与子进程中运行，通过 Unix Domain Socket 调用 capability；socket 位于临时目录 `/tmp/telepiplex`。业务源码不打入 Host 镜像，各 Feature 不直接 import 其他 Feature。

Host API 1.12 支持按 Search 包的配置上限转换旧的片源数量。Host API 1.11 支持公共配置导航、路径语义和按包声明的超时范围。Host API 1.10 增加认证的配置读取和字段级写回，主文件集中配置并向各进程提供隔离快照。Host API 1.9 的可选 capability 依赖与 caption 任务消息段、Host API 1.8 的独立下一步选择卡继续保留；同时延续 Host API 1.7 的任务消息段、Host API 1.6 的身份／阶段里程碑和 Host API 1.5 的逐版本配置迁移合同。模块通过 `manifest.yaml` 声明 `host_api` 范围和 capability 依赖。

### 独立发布

#### 当前源码版本

主 YAML v3 用目录引用、共享凭据和单一自动字幕开关保存用户设置。此前的 [存储分页诊断](archive/audits/2026-11-11-115-pagination-diagnosis.md)、[Provider 配置](archive/audits/2026-11-11-search-provider-config-and-review.md)、[评分规则](archive/audits/2026-11-06-search-scoring.md) 和 [格式识别拓扑](docs/media-release-format-topology.md) 保持历史记录。集中化不改变其中尚未确认的 115 线上问题。下表列出源码版本，已发布版本见 [GitHub Releases](https://github.com/countott/telepiplex/releases)。

| 组件 | 版本 |
| --- | --- |
| Host | `3.19.0` |
| SDK | `2.9.0` |
| `download` | `2.12.0` |
| `search` | `2.23.0` |
| `rename` | `2.14.0` |
| `sync` | `2.2.2` |
| `caption` | `1.12.2` |

在 Host 3.19.0 上依次更新 Download、Search 和 Rename 即可。Search 确认简中片名时优先采用核实过的豆瓣条目，其次采用 Wikipedia 和 TMDB。Rename 从首次成功整理后开始跳过未变化的作品。若 115 返回 `770004`，整理会停止并提示核对受阻目录。

Search 按评分在每个分辨率中选出前 8 条片源，再按来源分组。片源列表先显示已知信息，再并发读取文件清单。“补全中”消失前也可以点选。无法核实下载链接时移除该条，按原排名补位，重新确认后才提交。下载完成后不再重复规格。用 `/caption` 回复字幕结果即可查看明细或继续处理。

从 3.18.1 升级时，先更新 Host，再更新 Search 和 Download。选中剧集会显示单张海报，点“重选作品”可回到原候选页。

仅有磁力链接时，可选用公共 P2P 读取文件清单。此功能默认关闭，仅用于明确标为公开的站点。公共节点可见服务器 IP 和资源标识。要启用，请发送 `/search_config`，依次点“Prowlarr 连接与搜索参数” → “通过公共 P2P 补全磁力规格” → “启用” → “确认保存 1 项”。

剧集整理后的选择卡仍保留 60 秒。Rename 会将保留的包内字幕和视频一起规范命名，只为缺字幕的视频发起外部检索。关闭自动补字幕仍会检查包内字幕。

Host 3.19.0 会预检 v2 主配置，能保留现有行为时自动迁移至 v3。若有歧义，原文件保留，可在 Telegram /config 查看字段、修复并重试。兼容的插件仍可管理和更新。回滚代码时保留最新授权和设置，不能无损转换时拒绝导出旧 Host 配置。

Search 2.23.0 要求 Host API 1.12。Download 2.12.0 和 Rename 2.14.0 仍支持 Host API 1.11。三个包均提供 SDK 2.9.0。交接未确认时可在原会话点击“取消后续处理”，已下载内容保留。用 `/caption` 回复提示补字幕的结果消息，可查看明细或核对未完成的视频。详见 [Caption 说明](features/caption/README.md)、[迭代 11–15 验证记录](archive/audits/2026-12-17-iterations-11-15.md) 和 [迭代 16–20 验证记录](archive/audits/2026-12-18-iterations-16-20.md)。

`main` 是 Core/Host 与五个 Feature 的有效源码分支。Host 使用 `telepiplex-v<semver>` tag，发布前验证提交已包含在远端 `main`；正式流水线生成 `ghcr.io/<owner>/telepiplex:<semver>` 与 `latest` 镜像，创建标题为 `Telepiplex <semver>` 的 GitHub Release 并强制设为 **Latest**。普通 `main` push 不更新正式镜像或 Latest 入口。

Feature 使用 `<plugin_id>-v<semver>` 独立 tag，生成不可变 `.tpx`，以 `name@version` 标识包身份。`manifest.yaml` 中的 Feature version 与包版本必须一致；内容变化需要新版本，不覆盖已发布身份。Feature Release 不占用 Latest，Host Release 不携带 Feature 或 catalog 资产。

每次 Feature 发布更新 `catalog` 分支的 `catalog.yaml` 与校验和，记录包地址、SHA-256、来源提交、兼容范围和 capability 依赖，并附带发布时的完整目录快照。

当前五个模块是全新技术身份，最初分别使用 `download-v1.0.0`、`search-v1.0.0`、`rename-v1.0.0`、`sync-v1.0.0`、`caption-v0.1.0`；这些是历史起始标签，不代表当前推荐版本。旧 `plugin_id` 不会自动迁移为新身份。已退役分支的维护记录见 [归档说明](archive/branches/2026-07-26-feature-telepiplex-core.md)。

### 开发入口与验证

修改 Telegram 提示、按钮或命令说明时，可参考[文案指南](docs/telegram-copy.md)。

| 目录 | 内容 |
| --- | --- |
| `app/` | Host 运行层、Telegram 交互与模块管理 |
| `sdk/` | Feature SDK 与共享合同 |
| `features/` | 五个独立 Feature 的源码、配置与测试 |
| `tools/` | `.tpx` 构建、发布校验与审计工具 |
| `examples/echo_feature/` | 最小 Feature 示例 |
| `tests/` | Host、SDK 和跨模块合同测试 |
| [`archive/`](archive/README.md) | 历史计划、审计交付、验证记录和退役脚本 |

维护者使用 Codex CLI 在 Git 工作区开发，流程见 [AGENTS.md](AGENTS.md)。从项目根目录运行以下命令。首次使用或依赖变化时执行 `setup`，准备 Python 3.12、SDK 和五个 Feature 的测试依赖。

```bash
bash scripts/dev.sh setup
bash scripts/dev.sh test
```

单独测试某个模块时可运行 `bash scripts/dev.sh test search`。脚本使用 `$HOME/.local/share/telepiplex/venv`。若系统没有 Python 3.12，脚本会通过 uv 安装。Linux 上建议安装 `fonts-noto-cjk` 和 `libarchive-tools`，以覆盖中文渲染和 RAR 解包测试。

| 操作 | 入口 | 结果 |
| --- | --- | --- |
| 推送源码 | 从 Git 工作区快进推送到 `main`，不附带标签 | 更新源码，保留当前正式版本 |
| 预览构建 | 在 [Build Telepiplex](https://github.com/countott/telepiplex/actions/workflows/build.yml) 选择 `main` 后点击 **Run workflow**，或向 `main` 推送该工作流的变更 | 测试 Host 与五个 Feature，预览产物保留 3 天 |
| 正式发布 | 核对远端 `main` 提交和版本后，为每个升版组件单独推送一个新标签 | [Host](.github/workflows/release.yml) 更新镜像与 Latest，[Feature](.github/workflows/release-feature.yml) 发布独立包并更新插件目录 |

部署环境只需拉取已发布的镜像和插件。旧目录同步和 Unraid User Scripts 发布流程已退役。

</details>

## 许可证

Telepiplex 使用 [MIT License](LICENSE)。各模块依赖的第三方软件保留其各自许可证，相关声明见模块目录。
