# Telepiplex 项目工作指引

本文件适用于 `/Users/young/Documents/Telepiplex` 及其所有子目录。除非用户在当前任务中明确改变流程，否则后续开发严格遵守以下边界。

## 0. 产品名称口径

- 对外品牌统一写作 `Telepiplex`，用于用户文案、现行文档中的产品称呼、自然语言日志、工作流展示标题、Release 展示标题、包描述和其他面向人的说明。
- 代码身份继续使用既有小写 `telepiplex`，包括包名、模块、函数、内部键、路径、URL、镜像、tag、job ID、logger 名称、结构化日志字段和机器读取的元数据；不得全局替换。
- 项目同步根目录是路径命名例外。Mac 使用 `/Users/young/Documents/Telepiplex`，Unraid 使用 `/mnt/user/archives/Life Hacker/Telepiplex`。其余技术路径和标识保持原样。
- User-Agent 和 MCP 服务名称属于协议层技术身份，保持原样。
- 历史资料（归档、旧计划、审计交付记录及 `.superpowers` 快照）保持原文。生成产物从源文件重新生成，不直接修改旧构建产物或已发布包。
- 全大写 `TELEPIPLEX_*` 仅用于环境变量和技术常量；不得为了品牌口径改写既有技术身份。
- 包名、模块名、路径、镜像名、tag、callback、capability 和 `plugin_id` 继续使用其既有小写技术身份。

## 1. 工作区职责

- 私人 Mac 上的 `/Users/young/Documents/Telepiplex` 是唯一开发工作区。
- 在此目录中只进行源码读取、创建、修改、删除、重命名和本地测试。
- 可以修改包括 `.github/workflows/`、`Dockerfile`、配置模板、脚本和项目文档在内的项目文件。
- `main` 是 Telepiplex Core/Host 唯一有效的源码与发布分支；`features/` 下的五个 Feature 仍在 `main` 内保持独立版本和独立发布。
- `feature/telepiplex-core` 已退役，不得作为开发、同步或发布来源，也不得重新创建同名活动分支。
- Unraid 接收用户手动同步的项目文件，不承担开发工作。只有 Unraid 上的 Telepiplex Publisher 在发布期间使用临时 Git 工作区。
- GitHub 只承担版本管理、GitHub Actions 构建和 Release 发布。

## 2. Mac 本地禁止 Git

Mac 本地项目彻底不使用 Git。不要在此工作区执行任何 `git` 命令，不要创建、修改或依赖 Git 元数据。

明确禁止但不限于：

- `git init`
- `git clone`
- `git status`
- `git diff`
- `git add`
- `git commit`
- `git pull`
- `git push`
- 创建、切换或重命名分支
- 创建 Pull Request
- 创建、修改或推送标签
- 从本地连接 Telepiplex 的 GitHub 仓库

`.git` 和 `.worktrees` 不应存在于 Mac 项目目录。不要为了检查修改而创建它们。

允许只读查看其他 GitHub 项目的代码作为参考，但不得把当前本地项目连接到 GitHub，不得通过 `git clone` 获取参考项目，也不得对外部仓库执行写操作。

## 3. 手动同步

自 2026-12-14 起，Syncthing 已退役。用户在本机验证完成后手动同步项目文件。

```text
Mac /Users/young/Documents/Telepiplex
  → 用户启动 Telepiplex.command 生成清单并手动同步
  → Unraid /mnt/user/archives/Life Hacker/Telepiplex
```

- 旧的 `/mnt/user/dropzone/telepiplex` 及其他历史路径不再作为默认路径。
- 两端同步目录都不依赖 `.git`。不要在其中创建或同步 Git 元数据。已有旧仓库保留原样，Publisher 不使用它。
- 本地验证后，用户双击 `/Users/young/Documents/FreeFileSync/Telepiplex.command`。入口会先运行 `scripts/prepare_publish.py`，再打开 FreeFileSync。改用其他手动传输方式时，先在项目根目录运行 `python3 -B scripts/prepare_publish.py`，连同隐藏文件 `.telepiplex-publish.sha256` 同步全部源码。清单从源码生成，不手改、不提交。
- 修改任何源码后重新生成清单。等待同步成功再运行 Publisher。仅出现在接收目录的文件不会发布，远端 main 独有文件保留。删除、重命名需单独核对旧路径。
- 不再检查同步服务状态或要求本机存在 `.stfolder`。已有标记保留原样。

## 4. 开发完成后的交付

每次完成任务后必须：

1. 明确列出新增、修改、删除或重命名了哪些文件。
2. 简述每个文件改动的目的。
3. 给出必要的本地验证命令及实际验证结果。
4. 给出本机项目路径，由用户手动同步到 Unraid。
5. 不自行发布，不执行任何 Git 操作。

推荐的本地完整测试命令：

```bash
cd /Users/young/Documents/Telepiplex

PY=/Users/young/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:sdk/src \
  "$PY" -m pytest -q -p no:cacheprovider tests

for module in download search rename sync caption; do
  (
    cd "features/$module"
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:../../sdk/src \
      "$PY" -m pytest -q -p no:cacheprovider tests
  )
done

test ! -e .git
test ! -e .worktrees
```

可以根据改动范围运行更小的针对性测试，但交付时必须说明实际运行了什么，不能把未运行的命令描述成已通过。

## 5. Unraid 与 GitHub 发布边界

用户完成手动同步后，在 Unraid User Scripts 主动运行 `Telepiplex Publisher`。受控源文件为 [`scripts/unraid/telepiplex-publish.sh`](scripts/unraid/telepiplex-publish.sh)，每次修改后需要用户将脚本内容完整替换到 User Scripts。Mac 本地不得代替执行。安装、发布及失败恢复见 [Publisher 使用说明](scripts/unraid/README.md)。

Publisher 核验接收目录的清单和源码，在临时目录检出远端 `main`，导入已验证的文件，再提交、推送和逐个发布标签。结束时清理临时工作区。不要在接收目录内运行 Git。

Core/Host 的 `telepiplex-v<semver>` tag 必须指向已经包含在远端 `main` 中的提交。正式发布成功后，GitHub Actions 同时更新版本镜像、容器默认标签 `latest` 和 GitHub **Latest** Release；普通 `main` push 不更新这些默认发布入口。

旧 `feature/telepiplex-core` 的归档和远端删除只允许按 [`docs/archive/2026-07-26-feature-telepiplex-core.md`](docs/archive/2026-07-26-feature-telepiplex-core.md) 在 Unraid 执行。Unraid 推送至 GitHub 后，由现有 GitHub Actions 自动完成构建和发布。
