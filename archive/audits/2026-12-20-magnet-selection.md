# Telepiplex 多条磁力链接的处理决定和补位复测

2026-12-20 · 接续[迭代 26–30](2026-12-20-iterations-26-30.md) 待定事项。用户已确认采用[跳过并补位](../../features/search/README.md#确认下载与链接核对)。

能核对资源标识时只接受匹配的磁力链接。同一资源的多个链接按一条处理。无法核实多个不同资源中哪一个属于所选片源时，跳过该片源，保留原结果和条件，等待用户重新选择并确认。直接下载响应已出现歧义时，不再从备用页面任取一条。

## 按钮与补位

已发布的 Search 2.18.0（`749302a`）没有「筛选」按钮。该入口来自本地[第 24 轮](2026-12-20-iterations-21-25.md)。本地 `/s` 在查询完成或停止后，结果有可筛选差异时显示「筛选」，应用条件后显示「调整筛选」。`/pr` 使用排序和翻页。

离线复测选中「蓝光」「有做种」后共 12 条，当前分辨率为 2160p，每页 5 条，不提供剪辑选项。确认第 ② 条后，直链失败，详情页出现两个不同资源。结果变为 11 条，原第 6 条补到第 ⑤ 位。前后键盘均为以下四行。

```text
[✓ 2160p]
[①] [②] [③]
[④] [⑤]
[下一页] [调整筛选] [退出]
```

旧的第 ② 条回调失效，未向 Download 提交任何任务。点选第 ⑤ 条并再次确认后，仅提交新选中的资源。全程只调用一次搜索。

## 本次改动

| 文件 | 用途 |
| --- | --- |
| `features/search/src/telepiplex_search/adapters/prowlarr.py` | 核对 BTIH，区分同资源重复链接和多个不同资源。 |
| 同目录上一级的 `service.py`、`raw_results.py` | 将无法确认归属的片源交给原有补位流程，保留跳过原因。 |
| `features/search/tests/test_prowlarr_adapter.py`、`test_release_browser.py`、`test_raw_search.py`、`test_edition_selection.py` | 覆盖链接顺序、编码、补位与重新确认。测试辅助函数区分站点网址与回调按钮。 |
| `features/search/README.md`、`docs/telegram-copy.md`、`archive/README.md`、本记录 | 说明按钮出现条件、已确认的规则和复测结果。 |

运行 `bash scripts/dev.sh test search`，4,456 项通过，2 项需要真实服务的测试跳过。Host 的 `test_button_lifecycle.py`、`test_interaction_handler.py` 和 `test_raw_search_handoff.py` 共 141 项通过。另核对 108 种链接顺序、分隔符和资源标识组合，均符合预期。未联调真实服务，未提交、推送、构建、发布或部署。
