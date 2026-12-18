# Telepiplex 项目工作指引

本指引适用于当前 Codex CLI 工作区 `/workspace/Life Hacker/Telepiplex` 及其子目录。以本文件和用户当前指示为准。归档中的旧流程只作历史参考。

## 产品名称与技术身份

- 对外品牌统一写作 `Telepiplex`，用于用户文案、现行文档中的产品称呼、自然语言日志、工作流展示标题、Release 展示标题、包描述和其他面向人的说明。
- 代码身份继续使用既有小写 `telepiplex`，包括包名、模块、函数、内部键、路径、URL、镜像、tag、job ID、logger 名称、结构化日志字段和机器读取的元数据。不得全局替换。
- User-Agent 和 MCP 服务名称属于协议层技术身份，保持原样。
- 历史资料（归档、旧计划、审计交付记录及 `.superpowers` 快照）保持原文。生成产物从源文件重新生成，不直接修改旧构建产物或已发布包。
- 历史资料和退役脚本集中到 [archive/](archive/README.md)。保留原文并在索引中记录来源，退役脚本只存为不可执行的文本。现行说明、代码和工具仍在各自目录维护。`archive/local/` 仅存放本地记录，不提交。
- 全大写 `TELEPIPLEX_*` 仅用于环境变量和技术常量。不得为了品牌口径改写既有技术身份。
- 包名、模块名、路径、镜像名、tag、callback、capability 和 `plugin_id` 继续使用其既有小写技术身份。

## 开发工作区

- 在此 CLI 中完成源码编辑、依赖管理、测试、Git 版本管理和交付。包含空格的路径要加引号。下列命令均从项目根目录执行。
- 直接在当前 Git 工作区开发并向 GitHub 推送。目录同步和 Unraid User Scripts 发布流程已退役。不要从旧副本导入或覆盖源码。Unraid 仅作为可选部署环境。
- 默认远端为 `https://github.com/countott/telepiplex.git`。`main` 是 Core/Host 和五个 Feature 的源码与发布分支。各 Feature 仍在 `features/` 内独立升版、独立发布。
- `feature/telepiplex-core` 已退役，不得用于开发、同步或发布，也不得重建该活动分支。历史分支的归档与删除继续遵循[归档说明](archive/branches/2026-07-26-feature-telepiplex-core.md)。

## Git 与变更保护

- 允许直接在当前工作区使用 Git。开始前检查 `git status --short --branch`。需要比较远端时运行 `git fetch origin main`，再查看 `git log --left-right --oneline HEAD...origin/main`。保留用户未提交的工作。
- 提交前查看 `git diff --check` 和实际差异。只暂存本次任务的文件，确认新增、删除和重命名。不要提交真实配置、凭据、会话、数据库、缓存、`.superpowers/` 快照或本地传输清单。
- 按用户要求推送到 GitHub。推送前核对远端和目标分支，使用快进更新，遇到分叉先核对差异，不强推。若终端缺少写凭据，可使用已授权的 GitHub 连接提交已核对的变更。完成后重新取回远端提交，核对提交及文件内容，保持本地和远端历史一致。
- 其他 GitHub 项目仅供只读参考，不向外部仓库写入。
- 推送源码时使用 `git -c push.followTags=false push origin HEAD:refs/heads/main`，避免附带本地标签。提交后以 Git 的文件树为准，删除和重命名随提交生效。

## CLI 验证

```bash
cd "/workspace/Life Hacker/Telepiplex"
bash scripts/dev.sh setup
bash scripts/dev.sh test
```

- 首次使用或依赖、SDK 变化后运行 `setup`。它在 `$HOME/.local/share/telepiplex/venv` 准备 Python 3.12，安装项目、SDK 和五个 Feature 的依赖。需要直接使用解释器时可执行 `source "$HOME/.local/share/telepiplex/venv/bin/activate"`。
- `test` 先检查配置模板，再分开运行 Host、SDK、跨模块测试和五个 Feature 套件。可按范围执行 `bash scripts/dev.sh test host tests/test_deployment_contract.py` 或 `bash scripts/dev.sh test search`。Feature 测试路径相对其模块目录。Linux 的中文字体和 RAR 后端测试使用 `fonts-noto-cjk` 和 `libarchive-tools`。
- 按需运行定向测试。离线测试、真实服务联调和实际部署的结果分别报告。交付时列出变更文件与用途、实际执行的验证及结果，并说明 Git 提交、推送、构建或发布状态。

## 构建与发布

- [Build Telepiplex](https://github.com/countott/telepiplex/actions/workflows/build.yml) 在 `main` 上支持手动运行。修改该工作流并推送到 `main` 也会触发预览构建。Host 镜像和五个插件包作为 Actions 产物保留 3 天。
- 源码推送、预览构建和正式发布分别执行。普通推送和预览构建均不更新正式镜像、catalog 或 GitHub Latest。只有用户明确要求正式发布时才推送版本标签。
- 发布前运行 `git fetch origin main` 和 `git ls-remote --refs --tags origin`，核对 `app/115bot.py` 中的 Host 版本以及各 Feature 的 `manifest.yaml` 和 `pyproject.toml`。将审核通过的 `origin/main` 提交 SHA 固定为发布来源。仅为升版组件逐个推送新标签，保留已有标签和已发布包。禁止批量推送所有标签。
- 有标签写权限时，每次用 `git -c push.followTags=false push origin "$commit:refs/tags/$tag"` 推送一个已核对的版本。若当前连接只能写分支，应使用具备标签写权限的 GitHub 认证方式。不要恢复旧发布脚本或从部署目录推送。
- Host 标签 `telepiplex-v<semver>` 必须指向远端 `main` 已包含的提交。[Host 工作流](.github/workflows/release.yml) 更新版本镜像、`latest` 和 GitHub **Latest** Release。[Feature 工作流](.github/workflows/release-feature.yml) 按 `<plugin_id>-v<semver>` 发布独立的 `.tpx` 并更新 `catalog` 分支。发布结果以 GitHub Actions 和实际产物为准。
