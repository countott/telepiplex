#!/bin/bash
#name=Telepiplex Publisher
#description=校验手动同步的源码，在临时工作区发布 Telepiplex Host 和 Feature
#foregroundOnly=true
#arrayStarted=true
#clearLog=true
#noParity=true

set -Eeuo pipefail

SOURCE="${TELEPIPLEX_PUBLISH_REPO:-/mnt/user/archives/Life Hacker/Telepiplex}"
EXPECTED_ORIGIN='ssh://git@ssh.github.com:443/countott/telepiplex.git'
SSH_KEY="${TELEPIPLEX_PUBLISH_SSH_KEY:-/root/.ssh/telepiplex_github}"

MODULES=(
  download
  search
  rename
  sync
  caption
)

on_error() {
  local status=$?

  echo
  echo "FAILED: line ${BASH_LINENO[0]} exited with status $status" >&2
  exit "$status"
}

trap on_error ERR

die() {
  echo "ERROR: $*" >&2
  exit 1
}

if (($# > 0)); then
  echo '提示：已忽略 User Scripts 保留的旧参数；版本将从源码自动读取。'
fi

COMMIT_MESSAGE='update Telepiplex'

is_semver() {
  [[ "$1" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
}

semver_gt() {
  local a1 a2 a3
  local b1 b2 b3

  IFS=. read -r a1 a2 a3 <<<"$1"
  IFS=. read -r b1 b2 b3 <<<"$2"

  if ((10#$a1 != 10#$b1)); then
    ((10#$a1 > 10#$b1))
    return
  fi

  if ((10#$a2 != 10#$b2)); then
    ((10#$a2 > 10#$b2))
    return
  fi

  ((10#$a3 > 10#$b3))
}

remote_tag_exists() {
  local ref="refs/tags/$1"

  awk -v ref="$ref" '
    $2 == ref {
      found=1
    }

    END {
      exit !found
    }
  ' <<<"$REMOTE_TAGS"
}

latest_remote_version() {
  local prefix="refs/tags/$1-v"

  awk -v prefix="$prefix" '
    index($2, prefix) == 1 {
      version = substr($2, length(prefix) + 1)

      if (version ~ /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/) {
        print version
      }
    }
  ' <<<"$REMOTE_TAGS" |
    sort -V |
    tail -n 1
}

assert_newer_than_remote() {
  local family="$1"
  local version="$2"
  local latest

  latest="$(latest_remote_version "$family")"

  if [[ -n "$latest" ]] && ! semver_gt "$version" "$latest"; then
    die "$family version $version is not newer than remote version $latest"
  fi
}

# 只锁定接收目录的文件描述符。退出时内核释放锁，不留下锁文件。
[[ -d "$SOURCE" ]] || die "同步目录不存在：$SOURCE"
SOURCE="$(cd -P -- "$SOURCE" && pwd -P)"
[[ "$SOURCE" != / ]] || die '同步目录不能是根目录'
exec 9<"$SOURCE"
flock -n 9 || die '无法锁定同步目录，请确认没有其他 Publisher 任务正在运行'

INVENTORY="$SOURCE/.telepiplex-publish.sha256"
check_transfer() {
  [[ ! -e "$SOURCE/sync.ffs_lock" ]] ||
    die 'FreeFileSync 仍在使用同步目录，待同步成功后重试'
  [[ -f "$INVENTORY" && ! -L "$INVENTORY" ]] ||
    die '发布清单缺失或无效，请从 Telepiplex.command 重新同步'
  if [[ -n "$WORK" ]]; then
    cmp -s "$INVENTORY" "$WORK/inventory" ||
      die '发布期间清单已变化，请等待同步完成后重试'
  fi
}

WORK=''
check_transfer
umask 077
BASE="$(cd -P -- "${TMPDIR:-/tmp}" && pwd -P)"
[[ "$BASE/" != "$SOURCE/"* ]] || die '临时目录必须位于同步目录外'

cleanup() {
  local status=$?
  trap - EXIT ERR HUP INT TERM
  cd / || exit 1
  if [[ -n "$WORK" && "$WORK" == "$BASE"/telepiplex-publish.???????? ]]; then
    rm -rf -- "$WORK" || die "无法移除临时目录：$WORK"
  fi
  exit "$status"
}

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
WORK="$(mktemp -d "$BASE/telepiplex-publish.XXXXXXXX")"
REPO="$WORK/repo"
SNAPSHOT="$WORK/snapshot"
mkdir "$SNAPSHOT"
cp "$INVENTORY" "$WORK/inventory"
cd "$WORK"

# 清单自身也有摘要，防止截断后的清单被当成完整快照。
IFS= read -r header <inventory || die '清单为空'
tail -n +2 inventory >checksums
digest="$(sha256sum checksums)"
[[ "$header" == "telepiplex-v1 ${digest%% *}" && -s checksums ]] ||
  die '发布清单摘要错误，请完整同步后重试'

# 绝不把同步目录直接当作 Git 工作区。清单路径不能越界、指向链接或包含控制文件。
export LC_ALL=C
while IFS= read -r line || [[ -n "$line" ]]; do
  file="${line:66}"
  [[ "${line:0:64}" =~ ^[0-9a-f]{64}$ && "${line:64:2}" == '  ' &&
     -n "$file" && "$file" != *\\* && ! "$file" =~ [[:cntrl:]] ]] ||
    die '发布清单行格式错误'
  case "/$file/" in
    *//*|*/./*|*/../*|*/.[gG][iI][tT]/*|*/.worktrees/*|*/.stfolder/*|*/.stignore/*|\
    */.stversions/*|*/.venv/*|*/__pycache__/*|*/.pytest_cache/*|*/.superpowers/*|\
    */.telepiplex-publish.sha256*/|*/.env/|*/.env.*/|*/config.yaml/|*/115_tokens.json/|\
    */*.session/|*/*.db/|*/*.key/|*/*.pem/|*/*.ffs_*/|*/*.textClipping/|*/.DS_Store/)
      die "发布清单包含禁止路径：$file" ;;
  esac
  part="$file"
  while :; do
    [[ ! -L "$SOURCE/$part" ]] || die "存在符号链接：$part"
    [[ "$part" == */* ]] || break
    part="${part%/*}"
  done
  [[ -f "$SOURCE/$file" ]] || die "同步不完整，缺少文件：$file"
  printf '%s\0' "$file"
done <checksums >paths

# 只读取清单中的普通文件。在私有目录内核验实际将要发布的字节。
export COPYFILE_DISABLE=1
tar -C "$SOURCE" --no-recursion -cf - --null -T paths |
  tar -C "$SNAPSHOT" -xf -
cd "$SNAPSHOT"
special="$(find . ! -type d ! -type f -print -quit)"
[[ -z "$special" ]] || die "快照中存在特殊文件：$special"
sha256sum -c "$WORK/checksums" >"$WORK/verified" ||
  die '文件内容与发布清单不符，请重新同步'
check_transfer

for file in Dockerfile requirements.txt sdk/pyproject.toml \
  .github/workflows/release.yml .github/workflows/release-feature.yml \
  scripts/prepare_publish.py scripts/unraid/telepiplex-publish.sh; do
  [[ -f "$file" ]] || die "发布清单缺少关键文件：$file"
done
for module in "${MODULES[@]}"; do
  for file in "features/$module/manifest.yaml" "features/$module/pyproject.toml" \
    "features/$module/src/telepiplex_${module}/runtime.py"; do
    [[ -f "$file" ]] || die "发布清单缺少 Feature 文件：$file"
  done
done

HOST_VERSION_SOURCE='app/115bot.py'

[[ -f "$HOST_VERSION_SOURCE" ]] ||
  die "缺少文件：$HOST_VERSION_SOURCE"

HOST_VERSION_MATCHES="$(
  awk '
    /^def get_version\(/ {
      in_get_version=1
      next
    }

    in_get_version && /^[^[:space:]]/ {
      in_get_version=0
    }

    in_get_version {
      print
    }
  ' "$HOST_VERSION_SOURCE" |
    sed -nE \
      's/^[[:space:]]*version[[:space:]]*=[[:space:]]*"v((0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))-host"[[:space:]]*$/\1/p'
)"

HOST_VERSION_COUNT="$(
  awk 'NF { count++ } END { print count + 0 }' <<<"$HOST_VERSION_MATCHES"
)"

((HOST_VERSION_COUNT == 1)) ||
  die '无法从 app/115bot.py 的 get_version() 唯一读取 Host 版本'

HOST_VERSION="$HOST_VERSION_MATCHES"

is_semver "$HOST_VERSION" ||
  die "Host 版本无效：$HOST_VERSION"

[[ -r "$SSH_KEY" ]] ||
  die "GitHub SSH 私钥不可读：$SSH_KEY"

# 从第一条网络请求开始只使用指定密钥。身份设置仅对本次临时仓库生效。
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT
export GIT_TERMINAL_PROMPT=0
export TELEPIPLEX_PUBLISH_SSH_KEY="$SSH_KEY"
export GIT_SSH_COMMAND='ssh -i "$TELEPIPLEX_PUBLISH_SSH_KEY" -o IdentitiesOnly=yes -o UpdateHostKeys=no -o StrictHostKeyChecking=yes -o BatchMode=yes'
GIT=(
  git
  -c core.hooksPath=/dev/null
  -c core.fileMode=false
  -c push.followTags=false
)
if [[ -n "${TELEPIPLEX_PUBLISH_USER_NAME:-}" ]]; then
  GIT+=(-c "user.name=$TELEPIPLEX_PUBLISH_USER_NAME")
fi
if [[ -n "${TELEPIPLEX_PUBLISH_USER_EMAIL:-}" ]]; then
  GIT+=(-c "user.email=$TELEPIPLEX_PUBLISH_USER_EMAIL")
fi

echo '[1/5] 在临时目录获取 GitHub main 与远端标签...'
cd "$WORK"
"${GIT[@]}" clone --single-branch --branch main --no-tags --origin origin \
  "$EXPECTED_ORIGIN" "$REPO"
GIT+=(-C "$REPO")
[[ "$("${GIT[@]}" branch --show-current)" == main ]] || die '未检出 main'
[[ "$("${GIT[@]}" remote get-url origin)" == "$EXPECTED_ORIGIN" ]] ||
  die 'origin 地址不符'
BASE_SHA="$("${GIT[@]}" rev-parse HEAD)"
[[ "$BASE_SHA" == "$("${GIT[@]}" rev-parse origin/main)" ]] ||
  die '临时分支与远端 main 不一致'

# 只覆盖已核验的文件，保留 main 独有的文件。禁止沿着检出目录中的链接写入。
cd "$REPO"
link="$(find . -name .git -prune -o -type l -print -quit)"
[[ -z "$link" ]] || die "main 中存在符号链接，无法安全导入快照：$link"
cp -R "$SNAPSHOT/." "$REPO/"
sha256sum -c "$WORK/checksums" >"$WORK/imported" || die '快照导入校验失败'

REMOTE_TAGS="$(
  "${GIT[@]}" ls-remote --tags --refs origin 'refs/tags/*-v*'
)"

CHANGED_FILES="$(
  {
    "${GIT[@]}" diff --name-only
    "${GIT[@]}" ls-files --others --exclude-standard
  } | sort -u
)"

PENDING_TAGS=()
MAIN_ONLY_FEATURES=()

HOST_TAG="telepiplex-v$HOST_VERSION"

if remote_tag_exists "$HOST_TAG"; then
  HOST_RELEASE_STATE='远端标签已存在，不重复发布'
else
  assert_newer_than_remote telepiplex "$HOST_VERSION"
  PENDING_TAGS+=("$HOST_TAG")
  HOST_RELEASE_STATE='待发布'
fi

echo '[2/5] 检查 Host 与 Feature 版本...'
echo "Host：${HOST_VERSION}（${HOST_RELEASE_STATE}）"

for module in "${MODULES[@]}"; do
  manifest="features/$module/manifest.yaml"
  project="features/$module/pyproject.toml"

  [[ -f "$manifest" ]] ||
    die "缺少文件：$manifest"

  [[ -f "$project" ]] ||
    die "缺少文件：$project"

  manifest_version="$(
    awk '
      /^version:[[:space:]]*/ {
        print $2
        exit
      }
    ' "$manifest" |
      tr -d "\"'"
  )"

  project_version="$(
    awk -F'"' '
      /^version[[:space:]]*=[[:space:]]*"/ {
        print $2
        exit
      }
    ' "$project"
  )"

  is_semver "$manifest_version" ||
    die "$manifest 中的 version 无效"

  is_semver "$project_version" ||
    die "$project 中的 version 无效"

  [[ "$manifest_version" == "$project_version" ]] ||
    die "$module 的 manifest.yaml 与 pyproject.toml 版本不一致"

  tag="$module-v$manifest_version"
  module_changed=false

  if grep -q "^features/$module/" <<<"$CHANGED_FILES"; then
    module_changed=true
  fi

  if remote_tag_exists "$tag"; then
    if [[ "$module_changed" == true ]]; then
      MAIN_ONLY_FEATURES+=("$module $manifest_version")
    fi

    continue
  fi

  assert_newer_than_remote \
    "$module" \
    "$manifest_version"

  PENDING_TAGS+=("$tag")
done

echo '[3/5] 暂存并提交同步内容...'

"${GIT[@]}" add -A

DELETED="$("${GIT[@]}" diff --cached --no-renames --diff-filter=D --name-only)"
[[ -z "$DELETED" ]] || die "意外删除已跟踪文件，停止发布：$DELETED"

echo
echo 'Git 变更：'

"${GIT[@]}" status --short

echo
echo '仅进入 main、不创建标签的 Feature 变化：'

if ((${#MAIN_ONLY_FEATURES[@]})); then
  printf '  %s\n' "${MAIN_ONLY_FEATURES[@]}"
else
  echo '  （无）'
fi

echo
echo '准备发布的标签：'

if ((${#PENDING_TAGS[@]})); then
  printf '  %s\n' "${PENDING_TAGS[@]}"
else
  echo '  （无）'
fi

if "${GIT[@]}" diff --cached --quiet; then
  if ((${#PENDING_TAGS[@]} == 0)); then
    echo '没有需要提交、推送或发布的内容。'
    exit 0
  fi
  changed=false
else
  [[ $? == 1 ]] || die '无法读取暂存状态'
  changed=true
fi

[[ -n "$("${GIT[@]}" config user.name)" ]] ||
  die '缺少提交人姓名，请在 Unraid 配置 user.name 或 TELEPIPLEX_PUBLISH_USER_NAME'
[[ -n "$("${GIT[@]}" config user.email)" ]] ||
  die '缺少提交人邮箱，请在 Unraid 配置 user.email 或 TELEPIPLEX_PUBLISH_USER_EMAIL'

verify_main() {
  local remote
  remote="$("${GIT[@]}" ls-remote --exit-code --refs origin refs/heads/main)"
  [[ "$remote" == "$1"$'\t'refs/heads/main ]] ||
    die '远端 main 已变化，请核对上游和本次快照后重试'
}

if [[ "$changed" == true ]]; then
  "${GIT[@]}" commit -m "$COMMIT_MESSAGE"
fi
HEAD_SHA="$("${GIT[@]}" rev-parse HEAD)"
(
  cd "$SOURCE"
  sha256sum -c "$WORK/checksums" >"$WORK/rechecked" || die '发布期间源文件已变化，请重新同步'
)
check_transfer
verify_main "$BASE_SHA"
echo '[4/5] 检查并推送 main...'
if [[ "$changed" == true ]]; then
  "${GIT[@]}" push origin main
  verify_main "$HEAD_SHA"
fi

if ((${#PENDING_TAGS[@]})); then
  echo '[5/5] 逐个推送发布标签...'
  for tag in "${PENDING_TAGS[@]}"; do
    family="${tag%%-v*}"
    version="${tag#*-v}"
    "${GIT[@]}" tag -a "$tag" -m "Release $family $version" "$HEAD_SHA"
    ref="refs/tags/$tag"
    "${GIT[@]}" push origin "$ref"
    remote="$("${GIT[@]}" ls-remote --exit-code --tags --refs origin "$ref")"
    object="$("${GIT[@]}" rev-parse "$ref")"
    [[ "$remote" == "$object"$'\t'"$ref" ]] || die "远端标签校验失败：$tag"
  done
  verify_main "$HEAD_SHA"
else
  echo '[5/5] 没有待发布标签。'
fi

echo "发布操作完成，远端 main：$HEAD_SHA"
