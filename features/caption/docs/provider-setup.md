# Telepiplex Caption 配置与试用

适用版本为 Host 3.18.0、Caption 1.12.2 和主配置 v3。**先用精简常用方案，不填字幕站凭据。** 如果已经能确认作品、整理文件和写入 115，直接从第 2 步开始。

## 1. 确认基础服务

- 在 Telegram 发送 `/plugin`，确认 `download → search → rename → caption` 均已安装并启用。Host 和各插件独立更新。Caption 不依赖 Sync 或 Plex。
- 用 `/auth` 完成 115 授权。发送 `/caption_config`，打开「115 目录与用途」→「独立字幕导出」，确认绑定了可写的 115 目录，默认是 `/字幕`。
- Search 负责确认作品、季集和原始语言。如果用 TMDB，打开 `/search_config` →「共享 TMDB 凭据」，填入 [TMDB 账户 API 设置中的 API Read Access Token](https://developer.themoviedb.org/v4/docs/authentication-application)，对应 `shared.tmdb.api_key`。单独找字幕不启动 Prowlarr 片源搜索。

## 2. 先用一部电影试跑

1. 发送 `/caption_config` →「字幕开关与来源方案」。将「允许使用字幕服务」设为「启用」，「字幕来源方案」选「精简常用」。仅试手动查找时可暂时停用「下载后自动补字幕」。这会影响后续下载任务，已有自动流程可保持原值。修改后点「确认保存」。
2. 发送 `/caption 星际穿越 2014`。如出现同名作品，选中 2014 年的电影。要求确认原始语言时选择英语。**查到合格字幕就会写入 115 的独立导出目录**，无需视频，也没有额外的写入确认。
3. 看任务面板的新增、已存在、未完成、保存路径和入选来源。到 115 核对文件。可以再试 `/caption Breaking Bad S01E02` 或 `/caption 寄生虫 2019`，分别检查季集和非英语单语规则。单次选中某个来源只能证明这次用了它。
4. 要验证视频旁边的字幕，发送 `/caption scan /字幕测试`，把路径换成 115 内已有的一部影片所在目录。**点击「开始补字幕」前只盘点文件**，可以返回。确认后会检查已有外挂字幕，合格就跳过，否则尝试补到视频旁。同名冲突可另存为 `.variant-02.chi.srt` 等文件。非英语作品可核验的存量双语字幕会提示逐份确认清理，扫描不会直接删除。
5. 试用通过后，按需在同一分组启用「下载后自动补字幕」。Download 清理前核验包内字幕，Rename 确认文件身份后只为缺字幕的视频发起检索。关闭自动补齐仍可手动查找、扫描和核验包内字幕。关闭整个字幕服务会停用这些能力。

Caption 只处理外挂字幕。各来源给出候选后，引擎会核对作品、年份、季集和版本，再下载、解包、检查正文、时码和语言。英语作品优先简中双语 ASS/SSA，其次简中双语 SRT、简中单语 SRT、繁中。非英语作品只接受中文单语，简中优先。不同剪辑分别检索，仅清晰度不同且复核通过时可复用内容，每份视频单独保存。不会生成、翻译或提取内嵌字幕。对白同步仍需播放复核。

## 3. 看懂 18 个来源

`enabled: true` 允许来源参与。实际参与取决于方案、作品类别和输入。默认精简方案下，已确认的真人电影、真人剧集各调度 4 个来源，动画通常调度 8 个。调度数量只表示会交给适配器尝试。

| 来源 | 精简常用方案的条件与限制 |
| --- | --- |
| ASSRT、SubHD、迅雷 | 电影和剧集均可匿名尝试。ASSRT 填 Token 后改走官方 API。SubHD 能返回候选时，下载环节仍可能被拒。 |
| R3SUB、Addic7ed | 电影加 R3SUB，使用公开 SRT 导出。剧集加 Addic7ed，检索需要季号，中文候选可能为空。 |
| 喵萌奶茶屋、MingY、北宇治、拨雪寻春 | 动画及类别未明时加入。可匿名查询公开成品。北宇治只接入《鹿乃子》，集号无法可靠对应时跳过。 |
| SubDL、SubSource、OpenSubtitles | 各自需要 API Key。配置一家的 Key，就多调度这一家。 |
| 字幕库、Subf2m | 精简方案保留详情链接入口。切换「全部来源」才尝试关键词检索。 |
| YYSub、LWLTV | YYSub 在精简方案需要有效登录 Cookie。LWLTV 只在全部方案尝试关键词检索，浏览器验证可能阻止下载。 |
| Shooter | 需要视频四段哈希 `shooter_hash`。普通 115 文件树的 SHA-1 无法替代。与 ASSRT 的 Token 无关。 |
| 本地归档 | 给 `local_archive.roots` 配置运行容器能读取的目录，建议只读挂载。115 云目录与此处的容器路径各自独立。见[字幕组与本地归档](catalog-usage.md)。 |

「全部来源」在默认无字幕站凭据、无四段哈希、无归档目录时会调度 13 个适配器。即使切换方案，缺失必要条件的 5 个来源和手动停用的来源仍会跳过。指定详情页只查对应已启用的来源，支持 SubHD、字幕库、Subf2m、R3SUB，仍核验身份和正文。下例仅说明命令格式，链接内容及可用性以站点为准。

```text
/caption Friends 1994 S01E01 --source https://zimuku.org/detail/2265.html
```

## 4. 需要更多候选时再加凭据

建议一次只加一家，用同一部缺字幕的作品重试，便于判断变化。通过 `/caption_config` →「字幕来源凭据」修改后点「确认保存」。只填密钥原文，不附加 `Bearer`。不希望通过 Telegram 输入凭据时，直接在部署端编辑主配置，然后发送 `/reload`。不要把密钥、Cookie 或完整主配置贴进排障消息。

| 建议顺序 | 从哪里取得 | 面板字段及注意事项 |
| --- | --- | --- |
| 1. SubDL | 登录后打开 [Get an API key](https://subdl.com/panel/api)，[开发者说明](https://subdl.com/developers)列出搜索与下载接口 | `subdl · API Key` |
| 2. SubSource | 登录后到账号面板的 API 页创建 Key，见[官方说明](https://subsource.net/api-docs) | `subsource · API Key` |
| 3. OpenSubtitles | 按[官方说明](https://blog.opensubtitles.com/opensubtitles/how-to-build-a-movie-subtitle-finder-cli-with-python-and-the-opensubtitles-api)在 [Consumers](https://www.opensubtitles.com/en/consumers) 注册应用 | 先只填 `opensubtitles · API Key`。下载有额度限制。如另配登录信息，程序优先用 Token，其次用用户名和密码换 Token。 |
| 按需切换 ASSRT | [官方文档](https://secure.assrt.net/api/doc)中的「用户面板」 | `assrt · Token`。填入后切换到 API，清空可恢复公开网页检索。 |
| 动画目录遇到额度限制 | `/caption_config` →「字幕 GitHub 默认与来源」 | `共享 · GitHub Token` 供四个目录继承。单个来源可以覆盖，显式空值表示匿名。 |

### 对照主配置

只修改运行端 `/config/config.yaml` 中对应字段，保留原有字段。下面是**手动试用**的局部示例，出厂默认 `automatic` 为 `true`。已经有 `features` 或 `caption` 时请合并，避免重复键。使用 Telegram 保存后无需重复编辑。

```yaml
features:
  caption:
    enabled: true
    automatic: false
    source_profile: balanced
```

凭据分别写在 `features.caption.providers.subdl.api_key`、`features.caption.providers.subsource.api_key`、`features.caption.providers.opensubtitles.api_key` 和 `features.caption.providers.assrt.token`。各来源的 `enabled`、站点 Cookie 和归档目录也在 `features.caption.providers` 下。四个动画目录的共享值在 `features.caption.provider_defaults.github`。

独立导出通过 `shared.directory_roles.standalone_subtitles.directory_id` 引用 `shared.directories` 下的目录。优先用「115 目录与用途」绑定。字段层级可对照[主配置模板](../../../config/config.yaml.example)，请勿用模板覆盖现有主配置。

### 单独验证一个 Key（可选）

任务同时查多个来源时，面板只会标出实际采用的字幕来源和部分异常。想单独验证 SubDL，可以在**独立的测试配置**中，从默认精简方案出发，将以下片段合并到 `features.caption` 下。这里假设其他站点的 Key、Cookie 和本地归档都为空。来源开关影响所有任务，请勿在运行中的主配置整段替换。

```yaml
providers:
  assrt: {enabled: false}
  subhd: {enabled: false}
  xunlei: {enabled: false}
  r3sub: {enabled: false}
  subdl:
    enabled: true
    api_key: ''  # 在测试端填入自己的 Key，留空会跳过
```

发送 `/reload` 后，用 `/caption 星际穿越 2014` 查询并确认真人电影。只有这部作品的类别已确认为真人电影时，上述条件才会把检索限定到 SubDL。**面板显示来源 `subdl` 并列出保存路径**，即可确认这次的查询、下载、正文检查和保存均成功。没有合格字幕时再换片复查，空结果本身不能判定 Key 无效。要换测另两家，替换示例里的 `subdl` 和对应 Key。测试完成后恢复原设置并重新加载。

## 5. 怎样判断卡在哪一步

| 面板表现 | 先检查什么 |
| --- | --- |
| 作品或语言待确认 | 先完成该作品的身份、季集、原始语言确认，再查字幕。 |
| 没有适用的已启用来源 | 核对来源开关、详情链接、Key、哈希或归档目录是否满足条件。缺 Key 的来源可直接跳过。 |
| 某个来源拒绝访问、待授权或额度受限 | 看总体新增数量和来源。其他来源仍可成功。需要网站交互时，可用自行取得的字幕走只读归档。 |
| 未找到通过匹配和内容检查的字幕 | 搜到的文件可能错版本、错集、语言不合格或正文异常。核对作品后再试详情页、其他来源或全部方案。 |
| 已找到但写入失败 | 检查 115 授权、导出目录、目标文件冲突和文件身份。按面板给出的 `/caption results 任务码` 查看逐项原因。 |

## 验证范围

2026-12-17 在本地直接调用 `CaptionEngine.retrieve`，使用公开作品信息与匿名来源。每次检索预算 55 秒，前三次最多检查 4 个候选，最后一次 6 个。下表记录当次选择，站点状态和其他网络下的结果会变化。

| 样本 | 入选结果 | 同轮观察 |
| --- | --- | --- |
| 星际穿越 2014 | 迅雷 ASS | SubHD 返回候选，下载被拒。R3SUB 出现标题不匹配。 |
| Breaking Bad S01E02 | 迅雷 ASS | SubHD 下载被拒。Addic7ed 未返回候选。 |
| 寄生虫 2019，韩语 | 迅雷简中单语 SRT | SubHD 下载被拒。R3SUB 未返回候选。 |
| 星际穿越 2014，仅保留 ASSRT 和 R3SUB | ASSRT 简中双语 ASS | 在没有迅雷和 SubHD 的条件下取得合格字幕。 |

这四次只验证字幕引擎的检索、下载与内容筛选。未使用个人凭据，未连接真实 Telegram、Search 元数据服务或 115，未写入媒体库。三家需要 Key 的 API 有本地模拟测试，个人账号下载与额度仍需在运行环境验证。`/caption_config` 展示配置，任务面板展示入选来源和部分异常，目前没有一键逐来源下载自检。

[来源选择规则](../src/telepiplex_caption/source_policy.py) · [来源注册表](../src/telepiplex_caption/providers.py) · [字幕处理流程](../src/telepiplex_caption/service.py)
