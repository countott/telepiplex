# Telepiplex Caption

首次使用请看[Caption 配置与试用](docs/provider-setup.md)。包含 Telegram 菜单、115 写入时机、18 个来源的启用条件、API Key 申请入口和 2026-12-17 匿名实测结果。

早期版本的[更新记录](../../archive/features/caption/CHANGELOG.md)和[字幕来源验证资料](../../archive/features/caption/)已归档。

1.12.2 用 `/caption` 回复结果消息即可查看明细或继续补字幕。旧消息中的完整命令仍可使用。

1.12.1 补字幕后显示新增数量和文件位置。批量任务如有遗漏，可在明细中核对剩余视频后继续。

1.12.0 批量补字幕时先处理能确定的作品，最后集中确认疑难项。字幕来源暂时不可用时可自动重试一次。配合 Rename 2.12.0，下载整理后还可以单独重试没找到字幕的视频，跳过已替换或缺失的文件。

1.11.0 配套 Host 3.16.0。包内和存量字幕共用作品、季集、语言及正文检查。多版本由用户在 Download 中选择，字幕按选定文件处理。支持 Subs、Subtitles、字幕子目录和规范变体。

1.9.0 配套 Host 3.14.0。`/caption_config` 和 `/config` 中的 Caption 设置共用 Host 配置页。来源方案、开关、凭据及保存目录都由 Host 读取、展示和保存。请先更新 Host。

1.8.0 配套 Rename 2.8.0 和 Search 2.14.0。批量扫描逐集核对 Search 确认的范围和实际匹配集数。对同目录中能唯一对应视频的 SRT、ASS、SSA 检查文件指纹、正文及当前原始语言的字幕优先级。合格时跳过外部检索，无法验证时报告该文件未完成。同名不同内容仍不会覆盖。旧版 Rename 只返回视频时沿用逐文件模式。

1.7.0 支持只有季集编号的包内字幕，如 `Subs/S01E02.cht.ass`。已确认剧集、唯一对应的视频和片名必须同时匹配，语言仍按正文判断。Download 2.7.0 在清理前调用此检查，Rename 2.7.0 只为未覆盖的视频发起外部检索。

1.6.0 新增只读方法 `subtitle.caption.inspect_bundled`。配合 Download 2.6.0 检查下载包内的 SRT、ASS 和 SSA。请求传入同一批的 `file_tree`，可附带已确认的 `media_metadata` 和 `subtitle_context`。每批最多 1,000 个节点和 32 份字幕，分批时需要带齐候选视频。检查独立于自动检索开关，关闭 Caption 后不执行。

按目录、片名和季集唯一匹配后，由正文判断简中和中英台词的时间重叠。结果以 `subtitle_id` 和 `video_id` 关联原文件树。符合原始语言政策且通过正文检查的字幕为 `eligible`，通过质量检查的其他字幕为 `not_eligible`，无法匹配、无法读取或质量存疑为 `unresolved`。此方法不查找新字幕、不写入文件。Download 根据返回的状态和原因决定是否继续清理。

1.5.1 自动补字幕前先排除越界和重复季集，沿用上游已确认的原始语言与时长。

1.5.0 按已选范围逐集核对视频身份和查找字幕，跳过无法确定单集的文件。

1.4.0 使用统一的自动字幕开关，支持 GitHub 来源继承公共凭据和缓存时间，仍可逐来源覆盖。

集中配置：Host 3.10.0 起统一编辑 `/config/config.yaml` 的 `features.caption` 分区；公共目录和 TMDB 凭据位于 `shared`。Telegram `/config` 的修改写入同一主文件，安装包默认值和运行快照不作为独立编辑入口。

1.3.4 仅升级随包 SDK 至 2.2.2，保持构建依赖一致；字幕业务代码未改。

当前源码版本为 `1.12.2`，本地构建使用 SDK `2.9.0`，最低 Host API 为 `1.11`，本轮配套 Host `3.19.0`。本模块只查找、检查和补齐外挂字幕；不检查视频内置字幕，不生成或翻译字幕。

1.3.3 核对来源字段、发布名和压缩包成员的明确季集冲突，分辨率与 CRC 不再作为年份证据。成功解包与接受的正文检查按内容和完整上下文复用，新增缓存合计最多 32 MiB、128 项、600 秒；匹配与排序仍逐请求执行。只提前检查确定会进入最终候选集合的条目，将下载检查与剩余来源检索重叠，保留来源顺序、候选预算与并发上限。

## 三个入口

1. **下载后补字幕**　Download 先调用 Caption 核验包内字幕。Rename 确认媒体身份及文件树，只为缺字幕的视频调用外部检索。补齐后刷新文件树，统一整理视频和字幕。没有安装 Caption、关闭外部检索或未找到合格字幕时，仍可整理视频。存在未确认的存储写入时先等待写入结束。Plex 保留现有手动入口。
2. **媒体库补字幕**　`/caption` 和 `/caption scan` 打开相同的目录菜单，也可用 `/caption scan /真人电影` 指定目录。扫描完成后点击“开始补字幕”。同一作品跨页只确认一次身份和原始语言，每集分别核对季集和已有字幕。只补缺失或不合格的字幕。保留原视频和原字幕，不移动、不改名、不清理目录。
3. **单独查询字幕**：在目录菜单点击“单独查找字幕”后输入作品，或直接发送 `/caption 星际穿越 2014`、`/caption Breaking Bad S01E02`。只调用 Search 的元数据能力，不启动 Prowlarr 片源搜索或视频下载。同名作品先选择；缺少原始语言时先确认语言。即使没有视频，也按 Rename 规则保存到公共目录用途 `shared.directory_roles.standalone_subtitles`，默认为 `/字幕`。整季／全剧查询会按包内明确季集分别选优，不把整包当成一个单集字幕；不能验证完整覆盖时会说明。

## 命令交互

`/caption` 的选择、扫描确认、进度与取消在同一个任务面板内完成，交互方式与 Rename 对齐：

1. 目录菜单每页最多 8 项，可翻页，也可选择“输入其他目录”或“单独查找字幕”。输入阶段可返回目录菜单。
2. 选择或输入目录后先扫描视频，展示数量并等待“开始补字幕”确认；确认前不检索或写入字幕。直接指定路径也经过这个确认步骤。
3. 批量扫描和续处理会先补齐能确定的作品，最后按原顺序逐部询问同名作品或缺失的原始语言。面板显示当前文件、剩余待确认作品数及本部视频数。没有可靠候选的文件会在结果中列明原因。
4. 选片时可查看中文与原文标题、年份、地区及类型，点作品按钮或回复编号。候选过期并更新后需重新选择。点“跳过本部”会跳过整组视频，保留原文件，稍后可从结果页继续。单独查询片名时仍直接确认作品和语言。
5. 运行中在同一面板更新进度，支持取消。已经写入的字幕保留。

快捷 query、`scan` 路径和 `--source` 详情链接入口继续可用。1.2.0 调整 `/caption` 交互；1.3.0 增加 `/caption_config` 的来源方案选择。Host 3.9.2 延续异步任务结束后的输入会话清理及扫描确认测试修复。

## 选择规则

| 原始语言 | 优先级 |
| --- | --- |
| 英语 | 简中双语 ASS → 简中双语 SRT → 简中单语 SRT → 繁中 |
| 中文、粤语及其他语言 | 简中单语 → 繁中单语 |

简繁与单双语由字幕实际内容判断。SSA 按 ASS 家族解析并保持原文件格式。只生成 `.chi` 和 `.cht` 语言后缀，例如 `Movie.chi.ass`、`Movie.cht.srt`；双语不添加第二个语言标记。简中单语 ASS 不擅自插入英语片的指定优先级，也不通过删除英文台词伪造单语字幕。

匹配时核对作品名／可信编号、年份、季集、WEB／蓝光来源及可用 FPS。压缩包成员再次检查，拒绝错片、错季集、仅样片、畸形文件及冲突信息。解析 SRT、ASS、SSA，支持 UTF-8、UTF-16、GB18030、Big5 等编码并保存为 UTF-8；验证中文内容、双语的同时出现证据、有效时码、合理时长、字幕量和重复内容。

ASS 中极少量无法显示的 OP／ED 单字特效（有效时间语法、`Effect=fx`、结束不晚于开始、最多 64 条且不超过 Dialogue 的 2%）不参与对白统计，并附 `ignored_nonrendering_effects` 提示，保存的 ASS 原文保持；普通对白的坏时码仍拒绝。此边界依据 [libass 的事件渲染判定](https://github.com/libass/libass/blob/master/libass/ass_render.c)，不代表已验证实际播放。

缺少视频时长、FPS 或完整发布信息时，不能确认相应兼容性；无视频时会报告 `video_timing_unverified`。时码结构与视频时长检查不等于逐句对白同步，`timing_verified` 不会被自动设为真。这些自动检查也不替代翻译准确性的人工审校。存在非零 Shooter 延迟且未应用校正的字幕会拒绝。候选检查有上限，达到上限会说明结果只是已检查候选中的最优项。

## ASS 样式整理工具

`telepiplex_caption.subtitle_style` 提供可由 Caption 和存量整理调用的 ASS 处理模块。命令行在本地分析源文件，按审过的事件决定生成独立副本。

```sh
telepiplex-subtitle-style inspect Movie.chi.ass > inspection.json
telepiplex-subtitle-style propose Movie.chi.ass --base-url "$TELEPIPLEX_SUBTITLE_AI_BASE_URL" \
  --model "$TELEPIPLEX_SUBTITLE_AI_MODEL" > decisions.json
# 审查 decisions.json 里的分类和证据后生成副本
telepiplex-subtitle-style render Movie.chi.ass --decisions decisions.json --output preview/Movie.chi.ass
telepiplex-subtitle-style batch /path/to/read-only-samples --decisions-dir decisions --output-dir preview
```

从源码运行时可用 `PYTHONPATH=features/caption/src python3 -m telepiplex_caption.subtitle_style` 代替命令。AI 接入使用支持 Chat Completions 的 API 地址，凭据由 `TELEPIPLEX_SUBTITLE_AI_API_KEY` 提供。只有主动运行 `propose` 才会将候选事件及部分上下文交给配置的模型。模型返回可复核的角色与依据，用户也可按 `inspect` 的候选手工填写决定。新入库接线可在 Caption 已选字幕与首次上传之间调用同一模块。

决定文件保存 `source_sha256`、`rules_version`、`template_sha256` 和 `decisions`。每个决定填写 `event_ids`、`role`、`evidence`。既有单事件双语需填写 `language_boundary`，从 1 开始数原文的硬换行。批量决定文件与源目录结构一致，在原文件名后追加 `.json`，例如 `Title/Title.chi.ass.json`。

可给 `propose` 加 `--event 63` 限定候选，重复传入可选多条。确认有效布局尺寸后使用 `--layout 1920x1080`，确认无 BOM 的旧字幕编码后可用 `--encoding gb18030` 或 `--encoding big5`。手工决定分别通过 `layout_res` 和 `source_encoding` 保留这些输入。

试转逐份核对源哈希，采用随包版本的 ASS 模板。双语合并校验时间、图层和边距，保留各语言内容及换行。缺少必要分辨率、内联样式可能覆盖新样式、存在未知语义或受保护特效的事件保留原样。首版处理已确认的普通文本样式，清理演职员、改字和写回媒体库均需独立审核；命令行输出用于比对的副本和记录。

## 免费来源与实际边界

1.3.0 保留 18 个适配器，默认采用“精简常用”方案，按作品类型、授权与可用输入选择来源。免费个人 Key 可后补；不调用付费下载、AI 翻译或转写服务。接入数量不等于独立字幕库存数或随时可自动下载的站点数。

| 场景 | 精简常用方案 |
| --- | --- |
| 真人电影，无额外配置 | ASSRT、SubHD、迅雷、R3SUB |
| 真人剧集，无额外配置 | ASSRT、SubHD、迅雷、Addic7ed |
| 动画／未知类别 | 保留相应电影／剧集组合，并加入四个官方成品目录；北宇治适配器自身只查询《鹿乃子》 |
| 授权／特定输入补充 | 对应 API Key 启用 OpenSubtitles、SubDL、SubSource；有效登录 Cookie 启用 YYSub；视频哈希启用 Shooter；归档路径启用本地字幕库 |
| 用户指定详情链接 | 只查询支持该链接的已启用来源，仍检查身份与正文 |

字幕库、Subf2m 在精简方案中保留为详情入口：2026-10-05 公开搜索复核仍分别为 HTTP 404、500。LWLTV 的样本下载需要逐次浏览器验证，Cookie 不能替代；精简方案跳过，全部方案可尝试。

`/caption_config` →“字幕开关与来源方案”→“字幕来源方案”可切换“精简常用／全部来源”，对应 `source_profile: balanced / all`。全部方案扩展关键词检索范围，仍在排队前跳过无 Key、无视频哈希或无归档目录的来源；不保证每个站点都可下载。未找到合格字幕时可以切换全部方案或提供详情链接。

升级时缺少该字段的旧配置默认采用 `balanced`，既有 `enabled` 与授权字段保留；`enabled: true` 表示允许使用，实际参与仍受方案和适用性约束，`enabled: false` 在两种方案及详情入口均优先。无需增加授权即可使用常规组合。

SubDL 与 SubSource 都承接 Subscene 历史内容，但新增上传和可用版本不同；有两个有效 Key 时两者均参加正文选优。四个动漫目录是不同制作组的成品来源，不因题材相同而删去。评估未获得全库重复率；详见[来源简化评估与交付](../../archive/audits/2026-10-05-caption-source-simplification.md)。下表的真实下载证据主要来自 2026-09-28，不能保证站点当前所有条目可用。

| 来源 | 路径与本轮验证范围 |
| --- | --- |
| [ASSRT／射手网](https://assrt.net/) | 公开搜索和下载，无需 token；个人 token 可切换官方 API。真实英／中／日语正文通过检查。 |
| [Shooter Hash API](https://www.shooter.cn/api/subapi.php) | 保留视频哈希匹配；115 常规文件树没有四段哈希，缺哈希时明确跳过。 |
| [SubHD](https://subhd.tv/) | 普通公开搜索，保留站点发放的匿名 session，经过准备下载页面取得文件；2026-09-28 的《星际穿越》样本曾选出简英 ASS，2026-12-17 复测搜到候选后下载被拒。 |
| [字幕库 Zimuku](https://zimuku.org/) | 详情→下载页→站点公开签名链接可用，真实整季 RAR 已按集检查。2026-10-05 复核时搜索返回 404，可使用下方详情链接入口。 |
| [迅雷](https://api-shoulei-ssl.xunlei.com/oracle/subtitle) | 片名查询及公开下载，不要求本地视频；真实简英 ASS 可用。分段文件会拒绝，来源标签不能代替正文判断。 |
| [SubDL](https://subdl.com/developers) | 官方 v2 API，需要自行申请免费 Key；无 Key 会报告待授权。API 已做契约测试，公开文件真实下载通过；尚未用个人 Key 实连 API。 |
| [SubSource](https://subsource.net/api-docs) | 官方 API，需要个人免费 Key；契约测试通过，真实公开字幕正文已复核，尚未实连授权 API。 |
| [OpenSubtitles](https://opensubtitles.stoplight.io/docs/opensubtitles-api) | 现有官方中文分类 API；需要 Key，账号／下载额度由来源决定。仅使用免费额度，排除已标注的机器翻译。 |
| [Subf2m](https://subf2m.co/) | 普通详情→刷新短效下载链接，UTF-16 简英 SRT 实测通过；2026-10-05 复核时搜索返回 HTTP 500，支持详情链接入口。 |
| [R3SUB](https://www.r3sub.com/) | 读取页面提供的公开 SRT 预览／导出，真实简中单语通过；有验证码的 ZIP 路径不视作可自动下载。 |
| [Addic7ed](https://www.addic7ed.com/) | 剧集、季集和中文分类网页，匿名样本下载通过；授权和配额不足时分别报告。 |
| [LWLTV](https://www.lwltv.com/) | 公开检索可用，当前样本下载要求 Turnstile；返回需网站操作，可下载后用本地归档入口导入。 |
| [YYSub](https://yysub.cc/) | 可检索，下载前遵循站点权限检查；当前未登录样本要求有效 Cookie，未验证用户账号下载。 |
| [喵萌奶茶屋](https://github.com/Nekomoekissaten-SUB/Nekomoekissaten-Storage) | 公开文件索引和 README 指向的成品，按需下载，保留来源与署名。 |
| [MingYSub](https://github.com/MingYSub/SubsArchive) | 只取 Releases 成品；不把制作工程文件当作最终字幕。 |
| [北宇治字幕组](https://github.com/Kitauji-Sub/subs-shikanoko) | 当前接入 `subs-shikanoko` 的官方单语成品发布，不代表字幕组全库。具体索引入口见[配置说明](docs/catalog-usage.md)。 |
| [拨雪寻春 Haruhana](https://github.com/HaruhanaSub/Haruhana-Storage) | 官方公开成品索引；无可靠季集映射时保持未解析。 |
| 本地字幕归档 | 用户配置只读目录和可选 TSV 映射，可导入自行取得的人人影视历史库及网站下载包；默认不扫描任何本地目录。 |

详情入口示例：`/caption Friends 1994 S01E01 --source https://zimuku.org/detail/2265.html`。支持 SubHD、字幕库、Subf2m、R3SUB 的正规详情地址；只查对应来源，仍通过 Search 确认片源身份，并逐一验证来源真实作品、年份、季集和正文，链接不能强行覆盖匹配结果。

通过 `/caption_config` 选择来源方案；保存目录、自动字幕开关和来源凭据通过相应的 Host 配置页编辑。GitHub 来源继承 `features.caption.provider_defaults.github` 的 Token 和缓存 TTL；来源单独设置覆盖值，显式空 Token 表示匿名访问。网站 Cookie 仅发送给对应来源域名，不发送到文件 CDN。高级参数见[配置契约](config.schema.json)和[字幕组／本地归档配置](docs/catalog-usage.md)。

动漫绝对集号不能直接当作已播季集；只有来源明确说明或用户提供 `episode_mappings` 才允许换算。未知映射报告 `episode_mapping_unresolved`。Search 提供的电影／精确单集时长仅用于辅助拒绝严重截断，不能替代视频实测，也不能证明对白同步。

单媒体默认检索预算 180 秒，网络并发 3、内容检查并发 2。相同请求共享实际工作，来源超时后尚未退出的线程继续占用原槽位。达到候选或时间上限会返回已检查的最优字幕并报告未完成范围。自动接续同时受总预算约束，预留写入时间。高负载测试只对离线替身执行，公开来源只做低速验证。

单独查询、批量扫描和下载后补字幕都适用一次自动重试。首次没有合格字幕，且有来源暂时不可用、查询超时或下载超时，系统会等 2 秒，只重试这些来源。两次共用原有的时间和候选上限，等待期间可以取消。正常空结果、限流、授权或网站验证要求不会触发自动重试。已找到合格字幕时直接写入，写入失败也不会触发重新检索。

来源可能变更网页、配额或授权策略；本次成功样本不能保证所有条目都可下载。完整来源研究、实际命中及限制见[新版交付记录](../../archive/audits/2026-09-28-caption-free-providers-delivery.md)。

## 写入、取消和恢复

所有目标路径与文件名由 `media.rename` 计算，通过 `storage.provider` 的分块上传写入 115。每块最多 192 KiB，单文件最多 8 MiB；完整 SHA-1 一致后才提交。相同内容可重复执行，已有不同内容的同名字幕不会覆盖。视频旁的同名冲突会尝试另存变体，仍无法写入时报告冲突。

ZIP、gzip、7z、RAR 采用受限解包，防止路径穿越、符号链接、重复路径、压缩炸弹和无界读写。RAR 需要解压后端。Host 镜像提供 `unar`，CLI 测试可使用 `libarchive-tools` 提供的 `bsdtar`。缺少后端时报告并继续其他候选，不把无法检查的压缩包视为合格字幕。

扫描在后台分批读取并保存，全库分组完成后仍需确认。每处理 20 个文件或经过 2 秒更新普通进度，失败、确认和结束状态直接上报。

在 Telegram 点结果消息的“回复”，发送 `/caption`。提示“查看字幕明细”时，每页列出 10 条，未完成和跳过的视频排在前面。点“核对未完成项”查看剩余视频。提示“继续补字幕”时，直接进入核对。点“开始补字幕”后才会查找和写入字幕。缺少原声语言时，按提示选择语言。

Host 只为同一用户、同一会话中的原结果消息匹配任务。单独发送 `/caption` 仍会打开目录选择。旧消息里的 `/caption results <任务码> [页码]` 和 `/caption resume <任务码>` 仍然可用。

| 任务码 | 核对规则 |
| --- | --- |
| 手动扫描的 12 位码 | 使用上次确认的清单，复核视频和已有字幕，包括能核对归属的字幕子目录。已完成的文件跳过，全部完成则直接结束。文件被替换时单独报告，需重新扫描。已确认的批次在选片或选语言时过期，仍可查看结果和继续处理。 |
| 下载整理的 16 位码 | 使用整理后的路径复查文件。Rename 2.12.0 新任务同时包含查过但未补齐的视频和未处理的视频，旧任务沿用原清单。已替换或缺失的文件单独列出，只有核验通过的视频进入确认清单。请核对变化项后重新扫描。 |

如果全部文件都已变化或缺失，面板直接提供逐项结果。目录读取不完整或整理记录无法和原视频一一对应时，整批停止，不检索或写入字幕。

手动结果存入 `caption.db`，定期清理至最近 500 个任务。每个任务按文件保存完整结果，摘要最多保留 50 项。自动任务只传输写入凭据和业务结果，最近 500 份检索诊断单独留在本地。

非英语作品只接受中文单语。正常扫描保留原文件，同名不同内容时尝试规范变体。历史双语字幕单独列入待清理清单，在原会话发送 `/caption cleanup <任务码> <序号>` 查看路径，5 分钟内发送 `/caption remove <确认码>` 单次确认。删除前重新核验文件 ID、大小和 SHA1。

## 本地验证和构建

在项目根目录按[开发指引](../../AGENTS.md)准备 CLI 环境后运行 `bash scripts/dev.sh test caption`。环境初始化会安装 Caption 的[受控依赖](requirements-feature.txt)。[预览构建](../../.github/workflows/build.yml)提供测试包。正式 `.tpx` 包由 `caption-v<semver>` 标签触发构建和发布。
