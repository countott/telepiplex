# Telepiplex 按评分取前 8 条并分组

2026-12-20 · 接续[磁力链接补位复测](2026-12-20-magnet-selection.md)。用户确认普通搜索只需切换分辨率。第 23、24 轮的手动筛选、调整条件和分辨率内翻页已从工作区移除。历史记录保留当时的方案。当前行为见[片源排序与分组](../../features/search/README.md#片源排序与分组)。

## 结果与补位

1. 普通搜索按现有作品、年份、范围和剪辑版本要求核对片源。沿用 `search.scoring` 的排除规则、关键词权重、站点权重及原有评分逻辑。
2. 在 2160p、1080p、其他三个分辨率中，分别按评分选出最多 8 条不同的片源，跳过没有结果的分辨率。同名同大小的片源只占一行。
3. 对入选片源按来源分组，组内按评分顺序排列。组标题只写一次。行号、按钮和确认页指向同一片源。原文搜索 `/pr` 保留独立的排序和翻页操作。
4. 链接无法核实时只移除对应片源。在同一分辨率按保存的排名补位，未找到候补时照常显示剩余片源。用户重新选择并确认后才提交下载。

三个分辨率都有结果且当前分辨率有 8 条时，无额外剪辑版本的按钮如下。

```text
[✓ 2160p] [1080p] [其他]
[①] [②] [③] [④]
[⑤] [⑥] [⑦] [⑧]
[退出]
```

## 本次变更

| 文件 | 用途 |
| --- | --- |
| `features/search/src/telepiplex_search/service.py`、`release_report.py`、`edition_selection.py` | 移除额外菜单和翻页回调，按分辨率取前 8 条，保存原排名用于版本切换和失效补位。 |
| `features/search/config.default.yaml`、`config.schema.json` | 每个分辨率默认和最多 8 条。 |
| `app/runtime/config_projection.py`、`config_settings.py` | 配套 Host 向新版 Search 传入数量上限并显示实际值。保留用户的 1 到 7，旧版的 9 到 12 按 8 处理，不改原文件和旧包配置。 |
| `app/config.yaml.example`、`config/config.yaml.example`、`app/runtime/config_settings.generated.json` | 按源码重新生成配置模板及 Host 设置描述。 |
| `app/handlers/interaction_handler.py` | 清理多余回调提示，把切换版本与分辨率切换的提示分开。 |
| `features/search/tests/test_ranked_releases.py`、`test_release_report.py`、`test_release_format_matrix.py`、`test_feature_service.py`、`test_edition_selection.py`、`test_config_schema_contract.py` | 核对评分、分组、编号、切换、补位与下载确认。 |
| `tests/test_button_lifecycle.py`、`tests/test_config_template_contract.py` | 核对 Host 按钮生命周期、配置兼容与展示。 |
| `tools/pressure_telegram_pipeline.py` | 仅在强制模拟下载消息编辑与封存并发的用例中，等整理结果显示后再封存整理消息，隔离第二处时序变化。 |
| `README.md`、`README_EN.md`、`features/search/README.md`、`docs/media-release-format-topology.md`、`docs/telegram-copy.md`、`archive/README.md`、本记录 | 更新当前使用说明、交互规范和历史索引。 |

## 离线复测

- 使用默认配置和 360 条模拟片源，比较一次性返回与分 12 批返回。三个分辨率的入选名单、展示文字和 24 个按钮目标完全一致。
- 使用 12 条同组片源，确认 ② 后直链失败，详情页存在两个无法判定归属的资源。旧 ② 失效，原第 9 名补至 ⑧。用户点 ⑧ 重新确认才提交一次，全程只搜索一次。另以两个分辨率检查在 1080p 补位后，2160p 的选择保持不变。
- Host 首轮压测出现一次调用计数差异。追踪模拟请求发现整理终态编辑有时已顺带清除按钮。固定该场景的时序后，保留原断言连续复测 5 次通过。实际消息处理逻辑未因压测调整。

`bash scripts/dev.sh test` 最终全量通过，共 7,310 项测试、909 项子测试通过，3 项跳过。跳过项包括 2 项联网搜索和 1 项需要额外发布产物的检查。配置模板校验和 `git diff --check` 通过。本次只做本地验证，未联调真实服务，未提交、推送、构建发布包或部署。
