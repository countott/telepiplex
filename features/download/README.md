# download Feature

2.12.0 接收 Search 的媒体库核对结果。仅接受 Rename 的视频替换请求，先将新视频移至目标目录，核对正式文件后才清理已确认的旧视频。

Search 2.23.0 通过独立字段 `library_review` 传递核对摘要，Download 在 `download.completed` 中原样交给 Rename 2.14.0。下载位置与已核实的作品目录重叠时，在清理前停止。替换时检查新旧文件的 ID、大小和 SHA1，先让新视频在目标目录就位。同名时临时改名保留旧版，新版正式文件通过核验后才删除旧版。115 分步完成这些操作。发生中断或回执不明时，请核对原目录和目标目录里的 `telepiplex-new-`、`telepiplex-old-` 临时文件。

2.11.3 115 拒绝文件请求时保留错误码 770004，停止批次中尚未发出的查询，方便 Rename 提示受阻位置。

2.11.2 完成提示精简为“下载完成”。未自动整理时保留保存路径。片源规格可在搜索时查看。

2.11.1 手动下载 `/m` 和 Search 提交下载使用相同的磁力链接校验。链接须包含一个可确定的 BTIH。多个 `xt` 参数指向不同 BTIH 时，Download 不创建任务。校验同一资源的不同编码时保留原始链接。

2.11.0 下载完成后显示从视频文件名或目录名识别的规格，并注明信息来源。未自动整理时也会保留规格和保存位置。

2.10.1 提交下载前标明保存目录。取消后说明文件是否保留，下载状态不明时提示先核对 115 离线任务。

2.10.0 配套 Host 3.16.0、Caption 1.11.0 和 Rename 2.11.0。下载完成后对同片或同集的多个正片逐组询问，全部确认前保留文件。按完整文件树验证选择后再清理，重放交接只使用已保存的结果。

2.8.1 配套 Host 3.14.0，修复 `/magnet` 选择保存目录时的回调错误。使用 `/config` 中的 Download 设置管理目录、最小视频体积和 115 服务连接。选择“115 授权”或发送 `/auth` 后，由 Download 处理扫码和 Token 授权。请先更新 Host。

2.7.0 在清理前可选调用 Caption 检查包内字幕。建议先更新 Caption 1.7.0 和 Rename 2.7.0，再更新 Download。

2.6.0 新增 `storage.provider.read_subtitle_chunk`，仅允许 Caption 用已扫描的绝对路径、文件 ID、大小及 SHA1 读取 SRT、ASS 和 SSA。单文件最多 8 MiB，按 192 KiB 分块。只访问经检查的 115 HTTPS 地址，不向下载节点发送授权令牌，不保存下载地址和字幕正文。自动清理规则保持不变。

2.5.1 普通轮询命中任务后停止翻页。下载完成后按原任务版本恢复交接，明确的同名字幕冲突会释放暂存额度。

大目录仍需两次读取云端目录，只有复核后内容摘要相同才复用本地分页。使用过[历史快照压缩](../../archive/audits/2026-12-15-runtime-optimization.md#历史快照维护)的数据库须先还原再回退到旧版。

2.5.0 传递已选季集范围、原始语言和字幕信息，供下载完成后的整理与字幕匹配使用。

2.4.0 的手动下载菜单使用公共目录引用，可保留路径段内的空格；115 授权继续写回主配置。

集中配置：Host 3.10.0 起统一编辑 `/config/config.yaml` 的 `features.download` 分区；公共目录和 TMDB 凭据位于 `shared`。Telegram `/config` 的修改写入同一主文件，安装包默认值和运行快照不作为独立编辑入口。

2.2.5 随包升级 SDK 2.2.2：完整校验并读满已声明 count 后结束树分页，避免额外尾页把已读取的完整目录变成失败。没有总数时继续扫描，计数变化、缺页和重复身份仍拒绝。此修复不代表已解决移动后源目录 offset 0 的矛盾或 115 770004。

2.2.4 撤回 2.2.3 为矛盾分页和清理后文件树复核增加的自动读重试：现有日志不足以证明这是暂态问题，重复读取不能作为根因修复。保留当前目录与稳定排序查询、严格完整性检查、具体 Storage 错误码及不含文件名的分页诊断。清理后仍进行一次必要的完整复核；不一致时停止后续文件变更。下载已完成而复核失败会明确提示已有文件尚未整理。115 分页异常的根因仍待实际响应证据确认，本版本不宣称已修复该根因。

当前版本为 `2.12.0`，随包提供 SDK `2.9.0`。支持外挂字幕持久化分块接收及 115 OpenAPI / OSS 上传；继续提供 download.provider 与 storage.provider。要求 Host API 1.11，本轮配套 Host `3.19.0`。

2.2.2 区分路径查询返回的明确不存在与服务错误，使 Rename 能继续创建尚不存在的规范目录。批量查询失败直接上报，避免把查询失败当作不存在；身份不明时仍停止文件变更。

2.2.1 修复兼容移动的复制后验证：目标 SHA1、字节大小与源身份可靠一致后，才删除原源对象；复制仅返回成功但目标不可验证时保留源文件。目标验证最多读取三次、总预算十秒，失败不盲目重发复制。原生批量移动与下载清理规则保持。

`features/download` 是独立 Feature 源码目录，提供 `download.provider` 与 `storage.provider`。2.2.5 在任何 115 副作用发生前严格校验并深拷贝 search 交付的最小 `media_metadata v2`，拒绝 v1、未知字段、非法范围和新链路中的 `naming_metadata`；完成事件原样转交冻结合同，不追加展示元数据。下载进度、资源选择和终态只覆写 Host API 1.7 的一条 `download` 消息，终态被 Host 精确确认后封存消息段，再交接 Rename；回执不确定时只重试同一消息段，不创建第二条可点击消息。

115 离线轮询、离线写入、存储读取、存储写入和 Token 刷新分别限速，长时间不变的下载轮询从 2 秒起按 1.7 倍退避到最多 30 秒；进度或状态变化会立即把下一次等待恢复为 2 秒。存储读取全局最多四路并发，成功写入与文件信息缓存通过同一代际屏障收敛，残缺或没有稳定 provider ID 的文件事实不会进入缓存。`move_files_by_id` 使用 115 官方 `POST /open/ufile/move` 服务端移动接口，一次接收 1–100 个去重文件 ID 与目标目录 ID；正常 115 整理不再通过 copy 后 delete 放大请求和等待时间。旧 `move_file_detailed` 仅保留给不支持新 capability 的兼容路径。`get_file_info_batch` 的单次上限仍为 32 个路径，文件树继续保留 provider 返回的 SHA1。它使用 SDK 2.5.1，由 Telepiplex 构建为不可变 `.tpx`，安装后在 Telepiplex 容器内以独立 venv/子进程运行。

集中模式下，`features.download.minimum_video_size_mib` 控制交给 Rename 的最小视频体积，默认 100 MiB；设为 0 可仅按扩展名过滤。通过 Telegram 的公共目录编辑器创建 115 目录（如 `/series/live action`），再将目录引用加入手动下载菜单；显示名称和顺序只影响这个菜单。目录路径用绝对路径，手动菜单不自动继承四分类。发送 `/auth` 可录入 Access/Refresh Token 或扫码授权；两种方式及后续自动刷新都更新主文件，Token 不进入消息与日志。

下载完成后先筛选达到 `minimum_video_size_mib` 的视频。没有合格视频时会在删除前停止并发布 `download.failed`。收到多版本选择卡后，各组选一个要保留的视频。每组有 30 分钟确认时间。取消、超时或文件变化时停止后续清理。样片、预告、花絮和片头片尾不参与版本竞争。有候选字幕才调用 Caption，检查最多 8 MiB 的 SRT、ASS、SSA。每批最多 32 份字幕，同时传入可能对应的全部视频，检查完整批次后才开始删除。

字幕需唯一关联视频并通过正文质量检查。英语作品接受简中双语 ASS、SSA、SRT，简中单语 SRT 及合格繁中字幕。非英语作品只接受中文单语，简中优先，繁中次之。需要作品信息才能判断时暂存字幕，复用 Rename 后续确认的作品信息检查。归属不清的字幕保留原位，读取或指纹核验失败时停止清理。Caption 未安装或已停用时仍按原规则清理非视频文件。

清理后从 115 重新读取文件树，核对路径、类型、ID、大小与 SHA1。通过后才发布 `download.completed`。保留的字幕节点携带 `bundled_video_id` 和 `language_code`（`chi` 或 `cht`），内联文件树与分页快照使用相同字段。Rename 负责命名、移动和目标冲突处理。

如果 `rename` 未安装或未启用，下载完成后会显示“已下载，未自动整理”和保存目录。此时 `download` 不再发布 `download.completed` 事件。

纯本地验证构建（不读取 Git 元数据）：

```bash
python tools/build_feature.py features/download /tmp/download-2.12.0.tpx \
  --repository local/telepiplex --branch main \
  --commit 0000000000000000000000000000000000000000
```

### 完整树快照分页（分阶段启用）

`enable_tree_snapshot_references` 默认 `false`。关闭时，完整树读取仍以 1,000 个后代节点为上限，超过上限明确失败。先升级支持 `snapshot_ref_v1` 的 download、共享 SDK 和 rename，再由用户将此配置设为 `true`；不要向旧 rename 发送新版引用。

开启后，1,000 个及以下节点仍使用 `inline_v1`；更大的下载目录通过共享严格扫描器读取，最多 20,000 个节点、深度 8。清理前检查全部节点的分页容量及完整交接帧容量，清理后再次完整扫描并核对保留对象 ID、路径、大小、类型和 SHA1。根目录身份通过清除本地路径缓存后的读取绑定。没有服务端可靠变更令牌，因此仍保留第二次扫描。

download 在任务数据库旁的 `<jobs-db>.snapshots.sqlite3` 保存不可变完整副本；`download.completed` 发送 `file_tree_transport: snapshot_ref_v1`、`snapshot_complete: true`、空 `file_tree` 和 `file_tree_snapshot`。引用包含版本、唯一快照 ID、job ID、根路径/ID、节点/文件/目录数量、SHA-256 摘要和页数。`storage.provider.get_tree_snapshot_page(reference, cursor)` 只读取此本地副本，不按页扫描 115；每页最多 500 个节点且节点 JSON 不超过 262,144 UTF-8 字节，完整响应保留 RPC 封装余量后小于 1 MiB。

`acknowledge_tree_snapshot(reference)` 仅记录接收凭据，不删除快照。两个 Feature 的快照副本均无 TTL 清理，也不依赖可被覆盖的任务 `result_json`。新增独立数据库，不迁移旧任务表；回退旧版本前先关闭引用发送、处理活动任务并保留双方 sidecar 文件。保留旧任务数据库格式不代表旧消费者能处理新版活动任务。当前没有自动快照垃圾回收，磁盘使用会随完成任务增长。


## 外挂字幕上传

storage.provider 的 `upload_subtitle_chunk` 接收 Rename 已确定的绝对目标路径（仅 chi/cht 文本字幕），每块 192 KiB、每份最多 8 MiB。临时分块写入状态目录中 download.db.subtitles.sqlite3；校验完整大小和 SHA1 后调用 115 官方 `/open/upload/init`，支持二次 SHA1 challenge 与秒传，普通上传由 oss2 使用 `/open/upload/get_token` 返回的短期凭证执行 OSS PutObject + 115 callback。115 bearer token 不发送给 OSS。上传后重新查询目标 SHA1，只有验证通过才返回 placed。

同名同内容为 exists；同名不同内容保留已有文件并返回 target_conflict。传输支持乱序、重复块和进程重启，24 小时清理未完成传输，最多 32 份并行暂存。已经完成的分块内容立即删除，只留幂等回执。自动化测试使用完整 OpenAPI/OSS 协议 mock；没有真实账户凭据时不能声称已验证实际云端写入。

接口依据：[115 上传调度](https://www.yuque.com/115yun/open/ul4mrauo5i2uza0q)、[115 上传令牌](https://www.yuque.com/115yun/open/kzacvzl0g7aiyyn4)、[OpenList 115 SDK 上传结构](https://github.com/OpenListTeam/115-sdk-go/blob/main/upload.go)。

取消正在上传的 RPC 会停止后续分块，但已经开始的云端写入必须完成或失败；`wait_subtitle_uploads` 等待已接受上传的工作线程结束，超时返回 subtitle_upload_busy。Rename 在无法排除写入的异常或超时后，先等待这一屏障，再刷新文件树；屏障无法确认时停止媒体整理，防止上传与视频移动并发。已完成传输再次收到分块时重新核对目标 SHA1，目标删除后不会返回过期的成功回执。

## 恢复下载交接

清理并复核文件树后，原消息只显示“下载完成”。如果没有自动整理，改为显示“已下载，未自动整理”和保存位置。片源规格在[搜索和下载确认页](../../docs/media-release-format-topology.md#展示约定)查看。

下载完成后，文件树与交接进度分别持久化。Host 暂时不可用时先进行短重试，再按 30、120、300、900 秒有限重试。在原会话点击“取消后续处理”可停止重试并释放会话，已下载文件保留。只重发已记录的状态、封存请求或事件，保留原幂等键。不会重新提交磁力链接或执行清理。Host 已确认 Rename 不可用时在原消息内显示保存位置。
