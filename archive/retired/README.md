# 早期移除的文件

[返回历史资料首页](../README.md) · [原 Unraid 发布流程](publisher/)

以下文件在本次整理前已从工作区移除。链接固定到移除前的提交，便于查阅原文、配套文件和当时的代码。历史配置、口令和运行数据不列入索引。

## 旧镜像构建与版本记录

- [`.github/workflows/docker-build.yml`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/.github/workflows/docker-build.yml)
- [`Dockerfile.local`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/Dockerfile.local)
- [`update.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/update.md)

## 早期基础镜像

- [`Dockerfile.base`](https://github.com/countott/telepiplex/blob/ff981936ee49e5acde07ff796ae2978373fcc781/Dockerfile.base)

## 旧版豆瓣服务部署

- [`deploy/douban-api/README.md`](https://github.com/countott/telepiplex/blob/60f7febc3491de290e8d93346ceee050d1995903/deploy/douban-api/README.md)
- [`deploy/douban-api/install-unraid.sh`](https://github.com/countott/telepiplex/blob/60f7febc3491de290e8d93346ceee050d1995903/deploy/douban-api/install-unraid.sh)
- [`deploy/douban-api/Dockerfile`](https://github.com/countott/telepiplex/blob/60f7febc3491de290e8d93346ceee050d1995903/deploy/douban-api/Dockerfile)
- [`deploy/douban-api/patches/detail.js`](https://github.com/countott/telepiplex/blob/60f7febc3491de290e8d93346ceee050d1995903/deploy/douban-api/patches/detail.js)

## 旧会话工具与订阅模块

- [`create_tg_session_file.py`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/create_tg_session_file.py)
- [`legacy/client_115.py`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/legacy/client_115.py)
- [`legacy/subscribe.py`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/legacy/subscribe.py)
- [`legacy/subscribe_handler.py`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/legacy/subscribe_handler.py)

## 早期计划和设计

- [`docs/superpowers/plans/2026-07-05-douban-plex-auto-rename.md`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/docs/superpowers/plans/2026-07-05-douban-plex-auto-rename.md)
- [`docs/superpowers/plans/2026-07-07-search-entry-confirmation.md`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/docs/superpowers/plans/2026-07-07-search-entry-confirmation.md)
- [`docs/superpowers/plans/2026-07-09-telepiplex-composable-modules.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-09-telepiplex-composable-modules.md)
- [`docs/superpowers/plans/2026-07-10-default-composable-runtime.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-10-default-composable-runtime.md)
- [`docs/superpowers/plans/2026-07-10-media-metadata-fusion.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-10-media-metadata-fusion.md)
- [`docs/superpowers/plans/2026-07-10-runtime-modularity-self-audit.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-10-runtime-modularity-self-audit.md)
- [`docs/superpowers/plans/2026-07-11-ai-wikipedia-download-planner.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-11-ai-wikipedia-download-planner.md)
- [`docs/superpowers/plans/2026-07-11-plex-management.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-11-plex-management.md)
- [`docs/superpowers/plans/2026-07-12-core-media-metadata-contract.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-12-core-media-metadata-contract.md)
- [`docs/superpowers/plans/2026-07-12-media-unifier-deprecation.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-12-media-unifier-deprecation.md)
- [`docs/superpowers/plans/2026-07-12-p1-pipeline-reliability.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/plans/2026-07-12-p1-pipeline-reliability.md)
- [`docs/superpowers/plans/2026-07-20-codex-backup-secret-redaction.md`](https://github.com/countott/telepiplex/blob/9553d2829154856d3a6a20c7ee1ebc7aec4d1014/docs/superpowers/plans/2026-07-20-codex-backup-secret-redaction.md)
- [`docs/superpowers/specs/2026-07-05-douban-plex-auto-rename-design.md`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/docs/superpowers/specs/2026-07-05-douban-plex-auto-rename-design.md)
- [`docs/superpowers/specs/2026-07-07-search-entry-confirmation-design.md`](https://github.com/countott/telepiplex/blob/bea4be32947423b1a735cbbb84c406599bf51aa7/docs/superpowers/specs/2026-07-07-search-entry-confirmation-design.md)
- [`docs/superpowers/specs/2026-07-09-telepiplex-composable-modules-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-09-telepiplex-composable-modules-design.md)
- [`docs/superpowers/specs/2026-07-10-media-metadata-fusion-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-10-media-metadata-fusion-design.md)
- [`docs/superpowers/specs/2026-07-11-ai-wikipedia-download-planner-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-11-ai-wikipedia-download-planner-design.md)
- [`docs/superpowers/specs/2026-07-11-plex-management-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-11-plex-management-design.md)
- [`docs/superpowers/specs/2026-07-11-prowlarr-live-search-timer-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-11-prowlarr-live-search-timer-design.md)
- [`docs/superpowers/specs/2026-07-12-core-media-metadata-contract-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-12-core-media-metadata-contract-design.md)
- [`docs/superpowers/specs/2026-07-12-media-unifier-deprecation-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-12-media-unifier-deprecation-design.md)
- [`docs/superpowers/specs/2026-07-12-p1-pipeline-reliability-design.md`](https://github.com/countott/telepiplex/blob/27cd1e304adad4ac6b3ef10136e1ab0a583e5421/docs/superpowers/specs/2026-07-12-p1-pipeline-reliability-design.md)
- [`docs/superpowers/specs/2026-07-20-codex-backup-secret-redaction-design.md`](https://github.com/countott/telepiplex/blob/9553d2829154856d3a6a20c7ee1ebc7aec4d1014/docs/superpowers/specs/2026-07-20-codex-backup-secret-redaction-design.md)
