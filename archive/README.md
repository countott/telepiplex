# Telepiplex 历史资料

查找旧文件时，可在[原路径对照表](paths.md)中搜索文件名。正在使用的说明见[项目首页](../README.md)，开发、构建和发布以[现行工作指引](../AGENTS.md)为准。

## 旧发布流程

2026 年 12 月 18 日退役的目录同步和 Unraid User Scripts 发布流程保存在 [retired/publisher/](retired/publisher/)。文件来自 [`e714f74`](https://github.com/countott/telepiplex/tree/e714f7432403120ebf63dbee88035ca345858bff)，保留原始内容，只供查阅。

| 用途 | 文件 |
| --- | --- |
| 查看当时的手动发布逻辑 | [Telepiplex Publisher](retired/publisher/telepiplex-publish.sh.txt) |
| 核对传输清单和同步排除项 | [清单生成器](retired/publisher/prepare_publish.py.txt) · [同步规则](retired/publisher/stignore.txt) |
| 追溯旧操作步骤和测试 | [工作区指引](retired/publisher/AGENTS.md.txt) · [安装说明](retired/publisher/instructions.md.txt) · [测试](retired/publisher/test_unraid_publish_script.py.txt) |

## 计划和记录

| 范围 | 入口 |
| --- | --- |
| 项目与 Host | [实施计划](superpowers/plans/) · [设计说明](superpowers/specs/) |
| Download | [计划](features/download/plans/) · [设计](features/download/specs/) |
| Search | [计划](features/search/plans/) · [设计](features/search/specs/) · [已关闭的日志跟进](todos/2026-07-30-search-log-follow-ups.md) |
| Rename | [计划](features/rename/plans/) · [设计](features/rename/specs/) · [整理后继续操作的历史验证](post-rename-next-actions.md) |
| Sync | [计划](features/sync/plans/) · [设计](features/sync/specs/) |
| Caption | [旧版更新记录](features/caption/CHANGELOG.md) · [来源调研与验证数据](features/caption/) |
| 跨模块交付 | [审计、迭代和验证记录](audits/) · [迭代 11–15](audits/2026-12-17-iterations-11-15.md) |
| 迭代 16–20 | [补字幕、跳过作品与续处理](audits/2026-12-18-iterations-16-20.md) · [扫描与结果汇总技术复测](audits/2026-12-18-inventory-performance.md) · 本轮直接写入，基于 [`ca4bbb0`](https://github.com/countott/telepiplex/commit/ca4bbb093cf44011862289e0d8ff44950064ce0a) 的工作区 |
| 迭代 16–20 后续 | [补字幕的续处理、来源重试与集中确认](audits/2026-12-18-caption-batch-followup.md) · 直接写入本目录，来源为 [`ca4bbb0`](https://github.com/countott/telepiplex/commit/ca4bbb093cf44011862289e0d8ff44950064ce0a) 上完成技术复测后的本地工作区 |
| 迭代 21–25 | [片源筛选、翻页和失效链接补位](audits/2026-12-20-iterations-21-25.md) · 直接写入本目录，基于 [`749302a`](https://github.com/countott/telepiplex/commit/749302a5fef3ce422662e5e29f71e332b88bbd02) 的工作区 |
| 迭代 26–30 | [原文结果、下载链接核对与改选](audits/2026-12-20-iterations-26-30.md) · 直接写入本目录，接续同一工作区的迭代 21–25 |
| 迭代 26–30 后续 | [多条磁力链接的处理决定和补位复测](audits/2026-12-20-magnet-selection.md) · 直接写入本目录，接续迭代 26–30 的本地工作区 |
| 搜索交互定稿 | [按评分取前 8 条并分组](audits/2026-12-20-ranked-releases.md) · 直接写入本目录，取代第 23、24 轮及补位示例中的翻页和手动筛选方案 |
| 旧分支 | [Core 分支退役记录](branches/2026-07-26-feature-telepiplex-core.md) |
| 更早移除的文件 | [历次清理前的脚本、工作流与文档](retired/README.md) |

## 查阅和维护

- 历史文件保留当时的路径、版本和操作说明。遇到旧相对链接，在[原路径对照表](paths.md)中打开“整理前”一列，可在原提交下查看当时的目录结构。
- 新增归档时保留原文，登记原路径及提交。退役脚本添加 `.txt` 后缀，取消执行权限。归档目录不进入 Docker 构建上下文。
- `local/` 仅用于本地历史记录，Git 忽略整个目录。不要在归档中保存凭据、真实配置、数据库或运行会话。
