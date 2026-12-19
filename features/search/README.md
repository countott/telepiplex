# search Feature

2.17.1 精简作品候选、片源列表和下载确认。搜索结束时区分没有匹配结果和站点暂时不可用。

2.17.0 配套 Host 3.16.0。与 Download 共用 SDK 的 BTIH 身份标准化，合并 Base32 与十六进制等价来源并保留原始地址。新增片源逐条核对作品、年份及季集，冲突证据仍会阻止选择。

2.15.0 配套 Host 3.14.0。搜索设置由 Host 读取插件的配置定义，继续支持跨来源暂存接口参数。请先更新 Host。

2.14.0 处理带季集清单的元数据请求时，额外返回实际唯一匹配的季集 `matched_episodes`。自动确认和人工选择使用相同结果，供 Caption 排除作品范围内缺失或有多条记录的集数。

2.13.1 仅在本次搜索追加资源后重新排序，向 Download 传递已确认作品的字幕匹配信息。

2.13.0 支持从第 1 集连续播出的已播合集。用户退出或任务超时后会结束搜索，迟到的结果不能重新发起下载。

2.12.1 在作品搜索、候选比对和片源筛选中保留正式片名里的数字。裸输入 `1917` 可用于查找该电影，`Blade Runner 2049` 和 `Blade Runner 2099` 保持各自的作品身份。用户可用 `片名 (年份)` 明确限定发行年。片源筛选在确认标题后再检查发行年和季集范围。

2.12.0 支持 1–300 秒的 TMDB、TVDB 和 AniList HTTP 超时。分类目录和共享 TMDB 凭据从 Host 配置页编辑。

集中配置：Host 3.10.0 起统一编辑 `/config/config.yaml` 的 `features.search` 分区；公共目录和 TMDB 凭据位于 `shared`。Telegram `/config` 的修改写入同一主文件，安装包默认值和运行快照不作为独立编辑入口。

2.11.1 随包升级 SDK 2.2.2，包含按已声明总数结束存储树分页的修复；搜索与 Provider 配置行为延续。

2.11.0 在 `/config → search` 增加“Provider 接口参数”，可逐项配置 Prowlarr、TMDB、TVDB、AniList、Wikipedia 和豆瓣现有适配器的地址、凭据及请求参数。跨 Provider 的修改先暂存，统一确认保存后由 Host 原子写入并重新加载；退出不提交。字段当前值、输入提示和校验结果进入同一配置文本卡片，敏感值只显示是否已配置。豆瓣缓存时长 `0` 可正确传到 Provider，Prowlarr 状态超时按公开配置的 `1–300` 秒范围生效。

2.10.0 在片源选择后增加原始详情确认：展示完整搜索标题、不同的排序标题、站点、大小、做种、发布时间、文件数、名称解析摘要和可用的原站详情入口。点击“确认下载”前不解析或提交下载链接；支持返回结果、退出，确认仍受任务所有者及所选资源约束。原始名称没有声明声道时继续显示未知，不把 FLAC 或 Multi-Audio 推断为立体声或环绕声。

当前源码版本 2.17.1，配套 Caption 1.12.1。延续 `subtitle_context` 中已补充的已确认电影的参考时长和有明确季集对应的单集时长，供 Caption 检查截断字幕；不把剧集平均时长当作单集时长，也不把元数据时长当作视频实测时长。原始语言及 IMDb 编号继续提供，最小 v2 命名身份保持不变。

2.9.0 起将 `reject_keywords` 改为硬过滤，命中即从搜索结果排除，不再用默认负分代替拒绝。显式 `keyword_scores` 是完整分数表，省略的 `prefer_*` 和拒绝列表不再被默认回补；旧配置显式保留的 `prefer_*` 仍兼容，但新配置只需拒绝列表、关键词分和站点分。来源关键词 `BluRay`、`BDRip`、`WEB` 按实际识别的来源归一计分：蓝光别名只计一档，WEB-DL、WEBRip 和 WEBMux 统一为 WEB；`Remux` 分仅作用于明确蓝光来源，WEB REMUX 和来源不明的 REMUX 不受此项影响。其他关键词及内置做种、体积分保持原有规则。升级后应检查拒绝列表，不需要再为已拒绝关键词设置负分。

搜索结果按蓝光重封、蓝光压制、流媒体、流媒体压制等中文来源分组。仅标 REMUX 时显示“重封装”。显示分组不改变来源评分。[完整评分片段](examples/scoring.yaml) 可替换主配置 `features.search` 下的整个 `scoring` 段。格式识别详见[格式识别拓扑](../../docs/media-release-format-topology.md)。

2.7.0 增强片源报告中的音轨、视频编码和动态范围识别，兼容更多命名分隔符与格式别名。未提供的声道、编码和画面规格保持未知，不根据编码名称猜测声道数。

2.6.2 修复下划线分隔片源的季集识别，以及 Special、Extras 等已确认剧名被误判为附加内容的问题。从根作品选择已完结季度后，先显示全季与单集菜单，再由用户确定范围；审计入口也只点击实际渲染的范围按钮。错误季集与真正的特别内容继续拒绝。

当前版本：`2.17.1`；SDK：`2.7.0`；要求 Host API 1.11。本轮配套 Host `3.16.1`。已确认的作品不再重复确认，电影可接续下一步。保留同剧集新任务入口和持久化元数据缓存。完整季集目录在选择范围之前保存，继续搜索生成新的任务、消息和下载幂等键。候选发现缓存 15 分钟，季集资料按连载 15 分钟／已完结 24 小时复用；用户确认上下文保留最多 7 天，过期目录沿已确认来源刷新。Prowlarr 片源结果不缓存。

search 2.11.2 使用 Wikipedia 与 Wikidata 的统一身份图确定根作品，并把人工确认候选冻结到持久状态。search 不调用 AI。用户原始片名只做空白归一化，不在 query 侧补写冒号、“篇”或别名；例如 `死神 千年血战` 由 Wikipedia 的排序结果承担匹配。规划期间先显示文字状态，不提前展示海报占位图；候选海报数据就绪后，Host 在原消息上更新海报和键盘，保留同一消息 ID。已知消息更新失败只重试原目标，不另发替代卡片。候选按钮第一次点击即进入不可重复消费的确认状态，Host 不改写 Telegram 的只读 callback 对象，而是从已持久化的 claim 恢复原始 payload；后台进度 revision 不会清除 claim。活动交互按 generation、token 和 message ID 释放对应点击。任务结束或中断时，Host 在同一事务中清除该任务尚未释放的点击。作品确认在后台执行，重复点击和同一 Telegram update 重放不再重复确认；失败后允许新的用户点击重试，取消后的迟到结果不能恢复旧任务。候选、正在确认和最终作品身份都属于 Host API 1.7 的同一条 `identity` 消息段；身份段封存后，Prowlarr 搜索结果才开启新的 `search` 消息，因此不会再出现两条有效身份卡片或两条仅后一条可点击的搜索结果。SDK 2.3.0 提供 v2-only 的最小 `media_metadata` 下游合同和 operation segment API。

电影年份在同作品已验证绑定中按“当前发行条目/根条目 → 确认锚点 → 其余绑定顺序”取首个有效四位年份。高优先级源缺值或无效才回退；来源年份不同不会单独阻断命名。关联作品、未验证来源、下载时间及文件修改时间不能补年份。所有可信来源均缺失时保持未解析。剧集目录年份使用作品首播年，范围年份与排序规则保持。

## 发起搜索

- `/s 片名` 或 `/search 片名` 接受明确的中文或英文影视名称，可附年份、电影/剧集类型以及明确的 `S01`、`S01E01` 范围。
- `/pr <query>` 直接按原文搜索片源；单独发送 `/pr` 后也可以在下一条消息输入 query。
- 描述性需求、口语改写、错别字推断和特殊内容检索会被拒绝；请改用准确片名。
- `/s <链接>` 不再兼容，系统会提示直接发送链接。
- 豆瓣、Wikipedia、Wikidata、TVDB、TMDB 或 AniList 的稳定作品链接可以直接发送到 Telegram 对话。精确链接锁定作品身份并跳过根作品发现。
- Wikipedia 消歧义链接不会被当成作品；页面标题会回到确定性根作品菜单。
- `/s` 的身份搜索不接受 Season 0、Special、OVA、OAD 和其他附加内容。

## 原文搜索 `/pr`

例如 `/pr Some.Show.S01E01 1080p`。Telepiplex 只移除命令与 query 首尾空白，保留内部空格、换行、引号和标点，直接发送到 Prowlarr 的 `/api/v1/search`。此入口不做媒体身份识别、query 改写、电影/剧集分类限制、片源身份门禁或质量评分；索引器范围与连接设置沿用 Search 的 `search.prowlarr` 配置，具体查询语法和召回范围由 Prowlarr 及索引器决定。

结果按每页 5 条展示资源标题、大小、做种数、发布时间和索引器。默认最新优先，可按时间、标题、大小、Peers、索引器、抓取数、文件数、分类或协议排序；同一排序按钮再次点击切换升降序。排序与翻页只使用本次已获取的结果，不会重复请求索引器，也不受普通搜索每个分辨率页的展示上限限制。Prowlarr 的搜索 API 没有通用排序参数，此处使用其返回字段实现同类排序；Peers 按 `seeders * 1000000 + leechers` 排序。同一资源来自不同索引器时保留独立行，按钮绑定稳定资源身份，不因重排选错资源。

选择片源后，从公共配置的 `shared.directory_roles.media_categories` 选择保存目录，再复用 `download.provider.submit`、链接转磁力、任务所有权交接和幂等提交。Usenet 或缺少下载链接的结果仍可查看，但不提供投递按钮。原文 query 不是已确认的媒体身份，因此提交中省略 `media_metadata`；下载完成后，rename 复用现有文件识别和媒体确认流程。能搜索到资源不代表 rename 一定能识别，无法确定身份时仍按现有流程处理。

`/pr` 的输入、进度、排序、目录选择与退出使用同一条文字 `search` 消息段。取消后不会显示迟到的搜索结果；无法解析下载链接时移除该项并返回原文结果列表。任务状态保存在 Search 进程内，重启后需重新发起搜索。

## Wikipedia 根作品发现

普通片名由 Wikipedia 简中/英文搜索和 Wikidata 搜索共同召回。程序读取 MediaWiki 页面与 Wikidata QID，再由 Wikidata `P31` 判断电影或剧集；人物、列表、组织和其他非影视实体会被过滤。精确标题种子会沿 `adaptation_ids` 与 `part_ids` 做最多两层、最多 60 个实体的结构扩展，以覆盖同名改编、系列与电影集合。

结果按以下规则展示，而不做跨作品复杂映射：

1. 用户明确的年份、电影/剧集类型和季集范围是硬条件；
2. 同一 Wikidata QID 的中英文页面合并为一个根作品；
3. Wikipedia 搜索结果按原始排名入选：规范标题精确相等可在任意排名入选；非精确结果只允许第 1 名，且其规范标题必须以前述查询标题开头；入选后仍要通过影视实体结构校验；
4. 简中 Wikipedia 只有在没有任何通过标题与结构门槛的结果时才查询英文；Wikipedia 与 Wikidata 的有效结果随后合并；
5. 同名且仍然有效的电影/剧集全部交给用户选择，超过五项时按每页五项展示；
6. 即使只有一个结果，也必须先显示身份海报卡片并等待用户确认。

候选以简中标题为主；没有可靠简中标题时直接显示英文，不做机器硬翻译。卡片包含年份、电影/剧集类型、国家/地区和实际来源。规划阶段只显示文字，不生成图片占位符；候选已经形成但个别远程海报不可用时，才在候选宫格内使用标题占位卡。图片投递失败时回退为同内容文本。

候选海报补全只处理前五项中缺少有效海报的候选。TMDB、豆瓣、TVDB 并发读取，按此优先级选择；某项的最佳结果确定后即可结束该项等待，所有候选确定后立即返回。更高优先级仍在读取时，低优先级结果不会抢先胜出，整轮仍受原有总超时限制。取消会回收本次补全创建的等待任务；来源调度器中的共享请求仍按自身超时收尾。

选中候选后，若重新读取的身份资料缺少海报或只有较低优先级的图片，确认卡会沿用该候选的海报。Host 最多缓存 20 张未加编号的海报，5 分钟内可直接上传。地区优先显示已确认的名称，只有 Wikidata 编号时沿用该候选的地区名称。

普通搜索按 2160p、1080p、其他的顺序显示非空页。8K 归入“其他”。每页独立取评分靠前的片源，数量由 `search.prowlarr.result_limit` 控制，范围为 1 到 12。页内按来源分组，组内保留排名。明确标注超分的片源单列在页尾。分辨率按钮在编号上方，切页只使用已有结果。站点仍在返回结果时，手动选择的页会保留。点编号会停止余下的查询，返回时回到选中的页。

列表每条片源占一行，例如 `① 64.9GB · DV HDR10 · 10bit · 7.1无损`。标题中的缺项可以用已有的排序标题、文件名、同哈希磁力显示名和通过筛选的同哈希站点记录补齐。冲突信息会被忽略，不额外读取种子描述。点编号后可核对站点原始标题、来源、做种状态和文件数。下载后，Download 会从保留的视频文件名和资源目录名补充规格。详见[片源格式识别](../../docs/media-release-format-topology.md)。

## 身份确认后的元数据补全

用户选择候选或发送唯一稳定链接后，search 才进入多维度元数据补全。锚点稳定 ID 不允许被补充来源改写：

1. Wikipedia/Wikidata 提供根作品身份、英文标题、年份、国家和可用的结构事实；Wikidata P4529 提供无需 IMDb API 的精确豆瓣绑定；
2. TMDB 补充 TMDB、IMDb、Wikidata、TVDB 跨站 ID、海报、发行信息、演职员、制作信息以及剧集清单；
3. TVDB 补充唯一 Series ID 和常规季集清单；
4. 精确 P4529 豆瓣条目在候选展示前写入权威简中根标题；没有精确绑定时，只对前五个候选使用标题之外至少两个强字段形成唯一匹配，歧义结果不写入中文标题；豆瓣不提供整剧季集结构；
5. 仅当作品已确认是日本动画电影或剧集时，AniList 才作为“动漫发行条目可靠源”加入。绑定优先使用 Wikidata P8729（AniList ID），该 ID 失效时可继续验证 P4086（MyAnimeList ID）；只有完全没有可用跨站 ID 时，才允许标题、年份和媒体类型唯一匹配，显式 ID 冲突不会被标题结果静默覆盖。AniList 负责条目的日文原名、罗马字名、正式英文名、发行格式、状态、年份、时长和集数校验，relation edge 只保留为有界审计证据。它不接管 Wikipedia/Wikidata 的作品根，也不提供季集拓扑；豆瓣继续负责可靠简中标题。AniList 不可用时记录未解析状态，不改写已确认作品根。

字段以来源事实逐项收敛，不使用后返回覆盖，也不记录 Search AI 决策。确认卡的海报优先级为 TMDB、豆瓣、TVDB、Wikipedia、Wikidata。日本动画的 search 私有 v1 合同同时保存 `work_root_ref`、`anime_entry_ref`、绑定方式与 AniList 条目事实；AniList 集数只能用于条目校验，不能参与 TVDB/TMDB 拓扑裁决。向 Download/Rename 交付的 `media_metadata v2` 增加成对的 `identity.naming_title` 与 `identity.naming_title_kind`（`english` / `romaji`）；已绑定的 AniList 条目会成为 `primary_ref`，作品根仍保留在 `provider_refs`。其中 `title_en` 是已验证英文名，`title_original` 是原语种标题，`naming_title` 是最终命名外文标题，三者语义独立。日本动画优先使用来源提供的 Romaji，缺失时使用已验证英文；真人作品（含日本真人）及非日本动画使用英文。动画判定结合分类与产地；产地缺失时才以动画证据加原语言辅助判定，不本地音译。只有可靠 Romaji 而无英文时，`title_en` 可为空；合同不携带海报、演员、分级、国家、relation evidence、完整分集表或 `naming_metadata`。Plex 需要的丰富资料继续由 Plex 自身 provider 完成。Rename 完成即为本链路终态，不自动触发 Plex 扫描。

## 剧集范围菜单

正剧结构按 Wikipedia → TVDB → TMDB 的顺序选择首个可用来源；根页面只有明确的分集列表链接时，会沿该精确链接读取结构。仅在当前来源不可用或没有有效季集库存时回退，不因低优先级来源集数更多、日期不同或更符合请求而改选来源，也不拼入另一套编号的额外季集。播出日期保留高优先级来源的有效值；空值、N/A 或无法读取的日期才依次补缺，未来日期属于有效值。完整季集坐标一致时可补充缺失日期、季度总集数和跨站单集 ID；编号体系不同时，只有稳定单集 ID 唯一确认是同一集才补缺日期和跨站 ID，不改主来源坐标或季度总集数。每集记录库存来源与实际日期来源，库存诊断记录日期差异和回退计数。所有来源均排除 Season 0，不根据豆瓣分季结果猜整剧季数。

范围菜单和全剧、整季、已播合集、单集选择共用播出状态判定。旧数据若保留多份不同历史日期，全部已过去仍视为已播。未来、未知、同一季集重复或跨越当前日期的冲突继续受限。

直接命中某一季的 Wikipedia 页面只用于确认季度身份，不视为已经拥有单集库存；search 仍会调用 TVDB/TMDB 补齐该季结构。因此 `/s 西部世界第三季` 与先搜索 `/s 西部世界` 再选择第三季遵循同一季集菜单合同。

- 所有季都确认播完时，显示“全剧”。只有一季时显示“全剧（共 1 季）”。仍在播出或集数待确认时，按季展示已播进度。
- 选季后，完整季度可选“全季”。未完季度只列出已确认播出的单集。已播集号从 1 起连续且至少有两集时，另提供“已播合集”。只有一集或中间缺集时保留可用的单集。暂无已播集时给出提示。
- 选季和选集菜单支持翻页。由选季进入的页面可“返回选季”。“退出”结束本次搜索。
- 指定单集时，验证季集坐标和播出状态后进入资源查询。没有可靠结构时不推测集号。

## Prowlarr 与下游

私有确认合同形成后，程序生成最多三条、来源已验证且去重的最终 query，并在 `search` 消息中显示 query；界面不暴露 Prowlarr 产品名。已绑定的日语动画只使用 AniList 发行条目的罗马字、正式英文和原生标题，不混入作品根别名。程序不本地音译假名，用户描述性噪声不会混入 query：

- 单电影：`Canonical Title YYYY`；
- 多季全集：`Canonical Title`；
- 单季和已播合集使用 `Canonical Title Sxx` 等季度查询。
- 单集：`Canonical Title SxxExx`。

Prowlarr 仍按 Indexer 和 query 有界并发搜索，执行身份与范围硬门禁、去重和质量排序，每个分辨率页最多展示 12 条结果。电影片源标题必须包含匹配年份；剧集资源按已确认范围验证。特殊内容在进入资源搜索前即被排除。

以第一季已播 8/22 集为例，选择“已播合集（第 01–08 集）”时，片源须明确匹配 `S01E01-E08`，也可由同一标题中的 `S01` 和 `第01-08集` 共同标明范围。仅写 `S01` 或 `Complete`、缺集、超出范围或跨季的结果不会入选。若点击时已播集数发生变化，先刷新菜单供用户重新选择。

Search 用 v2 的 `episode_range` 保存季号和含首尾的起止集号。Download 随完成事件传递范围及字幕上下文。Caption、Rename 和 Sync 只处理范围内能确认季集号的文件。该范围只对本次任务生效。涉及新范围的组件须配套使用支持该范围的 SDK。

search 提供 `media.search.resolve_metadata` 与持久冻结的 `media.search.confirm_metadata` capability。Rename 的结构化 probe 只用于补全已存在文件的确定身份；Rename 自身约束式文件映射能力不属于 search 的 AI 移除范围。剧集身份同时保存根作品年份、AniList 发行条目年份与范围年份；TVDB 补全优先使用稳定 Series ID，否则只使用根作品年份，不使用季条目或补充来源的年份。向下游冻结 v2 时，剧集 `identity.year` 使用作品根 `root_year`，同一作品的全剧、整季、单集范围共用首播年份。补缺仅使用已确认的作品根来源；季条目年份和不同 AniList 发行条目年份不补入作品根。可靠作品首播年缺失时暂缓。私有合同中的发行条目年、范围年及片源检索逻辑保持，电影继续使用对应电影年份。最终契约失败会记录精确字段路径、原因码和说明。

## 配置与日志

运行集中模式配置位于主文件的 `features.search` 分区。Wikipedia、Wikidata、豆瓣和 AniList 无需 API Key；P4529、P8729、P4086 与 IMDb ID 都直接来自 Wikidata/来源事实，不接入 IMDb 或 MyAnimeList API。TMDB 使用 API Read Access Token，TVDB 使用自身凭据。search 不再包含 AI 配置项。2.11.1 沿用配置 schema v2，并继续通过包内声明安全删除 1.8.0 遗留的顶层 `ai` 配置段，其余用户配置保持不变；集中模式回滚代码时保留主配置中的最新设置，目标 schema 不兼容则拒绝回滚。

从 `/search_config` 或 `/config` 中的 Search 设置进入 Host 配置页。同一分组的地址、凭据和参数可以一起修改并确认保存。只修改允许跨来源编辑的接口参数时，可点“选择其他来源”继续暂存。地址和凭据限当前分组，公共目录与共享 TMDB 凭据分别确认。

- Prowlarr：地址、API Key、总超时、单站超时、状态超时、站点 IDs、优先站点 IDs、其他站点延迟和各分辨率页的片源数量上限。
- TMDB、TVDB：启停、API 地址和超时；TMDB 凭据由 Search 与 Sync 共享，TVDB 使用自身凭据及可选 Subscriber PIN。
- AniList：启停、GraphQL 地址和超时。
- Wikipedia：启停、语言顺序、超时、请求间隔、查询数及限流冷却。
- 豆瓣：启停、超时、缓存时长、并发数和连续失败冷却参数。

输入 `-` 保留当前值；凭据输入 `clear` 清空；启停输入 `on` / `off`。站点 IDs 用逗号分隔的正整数，启用站点填写 `-2` 表示所有已启用站点，优先列表支持 `clear` 清空。数值按现有 schema 的范围校验，非法输入不进入暂存修改。

每个搜索会话使用稳定的 `search_session_id`。日志记录输入分类、直链解析、候选确认、元数据来源状态、最终 query 变体、片源门禁结果和唯一终态；不记录 API Key、Token、Cookie、Authorization、magnet 或完整来源 payload。

身份消息段封存前的元数据失败或取消在原 `identity` 段结束，封存后的失败或取消在 `search` 段结束；终态移除业务按钮，旧回调不能恢复已结束的选择界面。日志区分元数据校验、公开合同投影、消息交付、资源请求和结果处理阶段，保留原始异常及独立的上报异常，通过 SDK 输出脱敏后的 message、stack 和 causes；范围选择记录输入、选中、已播、未播和未知集数。片源选择一经开始提交即冻结，重复点击保留原任务和片源，只投递一次。

## 搜索超时与恢复

在片源确认页点击“退出”，或在搜索过程中点击“取消任务”，Host 会在原消息结束交互。Telegram 回执过期时仍会发送取消请求。如果退出响应丢失、计划已过期或仍停留在同一版本，Host 会将该搜索标为中断，用户可以直接开始新任务。

| 阶段 | 等待上限 | 到期处理 |
| --- | --- | --- |
| 索引器列表、片源查询、聚合回退 | 共用 `search.prowlarr.timeout`，默认 200 秒 | 普通搜索无可用响应时可重试或退出，已完成的查询结果仍可参与筛选。 |
| `/pr` 直搜 | 同一配置，默认 200 秒 | 结束查询，提示重新发送命令。等待提示不会重置计时。 |
| 等待输入或选择 | 30 分钟 | 结束当前搜索并移除按钮。 |
| 搜索进行中 | 15 分钟无状态更新 | 中断当前搜索。正常进度更新会重置计时。 |
| 取消中或按钮处理未结束 | 60 秒无更新 | 结束该次交互，释放按钮和任务占用。临近输入超时时的点击有独立处理时间。 |

Host 每 5 秒检查一次活动搜索，收到常规新命令时也会检查。先在本地记录中断，再限时通知 Search 清理并更新原消息。即使远端没有确认，旧结果也不能重开任务。后台线程里的同步网络请求可能持续到自身超时。此机制不接管已交接的下载、文件操作、配置写入或回滚。

## 测试与构建

业务审计默认离线运行，实际驱动 `SearchFeature.command/callback`：作品确认、季集选择、片源硬校验、重复回调及 `download.provider.submit` 捕获。只替换外部 provider 和 Host 传输，不替换 Search 业务方法。输出分别统计 `business_success`、`safe_rejection`、`source_failure`、`unexpected_failure` 和 `skipped`；合理拒绝即使符合用例预期，也不计入业务完成率。没有执行任何样本时退出码为 2，业务预期不符为 1，其余为 0。

离线 fixture 覆盖想见你 2019/2022、Fargo 1996/2014、Westworld 1973/2016、The Office 单集及 Sherlock 单季。fixture 的 `Q910000xx` 身份和有限集表为模拟数据，只验证合同和状态流，不能当作真实来源查证；70 条真实作品语料中没有 fixture 的样本明确 skipped。大树和最终 rename 状态由 Host/Download/Rename 集成测试另行验收，Search 审计止于捕获投递。

从项目根目录启动离线审计。首次使用时先按[开发指引](../../AGENTS.md)准备 CLI 环境。

```bash
source "$HOME/.local/share/telepiplex/venv/bin/activate"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=features/search/src:sdk/src \
  python features/search/tools/run_live_pipeline_audit.py \
  --output /tmp/search-offline-audit.json
```

使用 `--case-id us-fargo-series --scenario cancel` 可运行取消；另支持 `missing_directory`、`missing_inventory`、`missing_episode`、`conflicting_inventory`、`wrong_exact_identity`、`partial_releases`、`source_failure`、`prowlarr_failure`、`submit_response_loss`、`restart`、`ongoing_season`。应选适用的作品/范围，例如缺集用 `us-office-e203`，部分片源用 `us-fargo-series`。命令会保留实际结果，场景未达到预期时失败，不会强制把结果改成预期类型。更多范围组合在 `tests/test_business_pipeline_audit.py` 中通过真实命令和回调验收。

联网模式必须显式指定 `--allow-network`：

- `--mode public --allow-network`：真实公共元数据只读查询，片源与投递仍为模拟捕获。缺少对应片源 fixture 的语料 skipped。
- `--mode prowlarr --allow-network --config /path/to/search-config.yaml`：真实元数据和 Prowlarr Indexer/search 只读查询，需要 `search.prowlarr.base_url`、`api_key`；不再要求 AI 或 TVDB 配置。其他来源凭据按实际启用项提供。

三种模式都不提交真实下载、不访问 Prowlarr grab/download URL、不调用文件操作。仅选择查询响应中已有的 magnet 并由 capture Host 接收；没有 magnet 的片源合理拒绝。默认离线模式还阻断意外网络尝试，即使 provider 吞掉异常也会报告失败。在线结果单独列在 `online_results`，未开启、缺配置或未执行均不会冒充通过。`--all-full` 保留为兼容参数，所有选中样本现在都走真实业务流程。

在项目根目录运行 `bash scripts/dev.sh test search` 可单独验证 Search。验证 `/pr` 的跨模块链路时，依次运行以下测试。

```bash
bash scripts/dev.sh test search --tb=short &&
bash scripts/dev.sh test download --tb=short &&
bash scripts/dev.sh test rename --tb=short &&
bash scripts/dev.sh test host \
  tests/test_raw_search_handoff.py tests/test_operation_pipeline_e2e.py \
  tests/test_command_catalog.py tests/test_feature_action_contracts.py --tb=short
```

从项目根目录构建本地验证包。

```bash
source "$HOME/.local/share/telepiplex/venv/bin/activate"
python tools/build_feature.py features/search /tmp/search-2.17.1.tpx \
  --repository local/telepiplex --branch main \
  --commit 0000000000000000000000000000000000000000
```
