# Telepiplex Publisher

Mac 和 Unraid 的同步目录都只存放项目文件和一份生成的校验清单。只有用户点击 **Run** 后，Publisher 才在 Unraid 临时目录检出 GitHub 的 `main`。它不读取接收目录中可能遗留的仓库和 Syncthing 标记。

## 首次切换

1. 在 Mac 完成本地验证，按下文步骤同步。不要运行旧版发布脚本。
2. 在 Unraid 的 User Scripts 打开 **Telepiplex Publisher**，用 [telepiplex-publish.sh](telepiplex-publish.sh) 的完整内容替换已有脚本并保存。以后修改发布脚本也需要重新替换。保留手动触发方式，无需填写运行参数。
3. 确认 User Scripts 的运行用户有可用的 Git 提交姓名和邮箱。若它们原来只存在于旧仓库，可在 User Scripts 脚本的 `set -Eeuo pipefail` 后设置 `TELEPIPLEX_PUBLISH_USER_NAME` 和 `TELEPIPLEX_PUBLISH_USER_EMAIL`。填写实际发布身份。脚本不会更改全局 Git 配置。
4. 沿用 Unraid 上的部署密钥和已核实的 SSH 主机记录。默认用 `/root/.ssh/telepiplex_github` 连接 `ssh.github.com:443`，推送至 `countott/telepiplex`。该密钥需要仓库写权限，与 Mac 登录 Tower 的密码无关。

脚本需要 Bash、Git、OpenSSH、`flock`、`tar`、`sha256sum`、`mktemp` 和常用 Unix 工具。默认临时目录是 `/tmp`，须容纳源码快照和单分支仓库。可以通过 `TMPDIR` 指定接收目录之外的已有目录。接收路径和密钥路径分别支持 `TELEPIPLEX_PUBLISH_REPO`、`TELEPIPLEX_PUBLISH_SSH_KEY` 覆盖。

## 每次发布

1. 双击 Mac 上的 `/Users/young/Documents/FreeFileSync/Telepiplex.command`。它先生成 `.telepiplex-publish.sha256`，再打开 FreeFileSync。若手动打开其他同步工具，先在 Mac 项目根目录运行 `python3 -B scripts/prepare_publish.py`。要核对清单是否仍匹配本机，可追加 `--check`。
2. 比较后确认从 Mac 向 `/mnt/user/archives/Life Hacker/Telepiplex` 传输全部变更，包括清单、`.github` 和 `.gitignore`。等同步成功后，再在 Unraid 点击 **Run**。期间若有新编辑，重新打开启动器并同步。
3. 在 User Scripts 输出中检查提交、推送和标签结果。Host 标签先发，五个 Feature 仍各自按版本单独推送。普通源码更新不重复创建已有标签。镜像和 Release 的构建结果以 GitHub Actions 为准。

## 数据边界与恢复

- Publisher 只读接收目录。它检查同步锁、清单摘要、每个文件的 SHA-256 和必要的 Host、SDK、Feature 与工作流文件，拒绝越界路径和符号链接。清单与源码来自同一端，只验证传输一致性。完全没传过来的新一轮修改无法从旧清单推断。
- 只有清单中的源码会覆盖临时检出的文件。接收端独有的旧文件、清单本身和本机缓存不会作为新增文件提交。远端 `main` 独有文件会保留。**删除和重命名不会自动删除旧路径**，有此类变更时先核对旧路径，再决定是否发布。
- 如果远端还有其他维护者提交，先确认本机内容已包括这些修改。脚本会检查从检出到推送之间的远端变化，不能判断本机源码是否过时。遇到分支变化时停止，不强推。
- 清单缺失、摘要不符或有同步锁时，等待当前任务结束，重新生成清单并完整同步。远端标签部分成功时，保持同一份已核对的源码再点 **Run**，已存在的标签不会再次推送。
- 正常结束、出错、收到 HUP、INT 或 TERM 时会清理本次的 `telepiplex-publish.XXXXXXXX` 临时目录并释放目录锁。断电或强制终止可能阻止清理。排查时仅核对本次临时目录，不要删除接收目录或任何旧仓库。
