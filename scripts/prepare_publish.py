"""Build the source inventory before the manual Telepiplex transfer on macOS."""

import argparse
import hashlib
import os
from pathlib import Path
import tempfile


INVENTORY = ".telepiplex-publish.sha256"
MODULES = ("download", "search", "rename", "sync", "caption")
EXCLUDED_DIRS = {
    ".git", ".worktrees", ".stfolder", ".stversions", ".superpowers",
    ".venv", "env", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "build", "dist", "tmp", ".idea", ".vscode", ".eggs", "node_modules",
    ".fseventsd", ".documentrevisions-v100", ".spotlight-v100", ".temporaryitems",
    ".trashes",
}
EXCLUDED_FILES = {
    INVENTORY, ".stignore", ".ds_store", "thumbs.db", "config.yaml", "db.db",
    "115_tokens.json", "update.md", ".env", "id_rsa", "id_ed25519",
}
EXCLUDED_SUFFIXES = (
    ".pyc", ".pyo", ".egg", ".log", ".swp", ".swo", ".textclipping",
    ".ffs_db", ".ffs_lock", ".ffs_tmp", ".session", ".session-journal",
    ".pem", ".key", ".p12", ".db", ".sqlite", ".sqlite3",
)


def source_files(root):
    def fail(error):
        raise error

    for current, dirs, files in os.walk(root, onerror=fail):
        directory = Path(current)
        dirs[:] = [
            d for d in dirs
            if d.lower() not in EXCLUDED_DIRS and not d.lower().endswith(".egg-info")
        ]
        for name in dirs:
            if (directory / name).is_symlink():
                raise ValueError(f"发布目录中有符号链接，已停止：{directory / name}")
        for name in files:
            path = directory / name
            relative = path.relative_to(root).as_posix()
            lower = name.lower()
            if (lower in EXCLUDED_FILES or lower in EXCLUDED_DIRS
                    or lower.startswith(("._", ".env.", ".syncthing.", INVENTORY + "."))
                    or lower.endswith(EXCLUDED_SUFFIXES)
                    or relative.lower().endswith("images/qrcode.png")):
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"仅支持普通文件：{relative}")
            if "\\" in relative or not relative.isprintable():
                raise ValueError(f"不支持的文件名：{relative!r}")
            yield relative


def render_inventory(root):
    paths = sorted(source_files(root))
    required = {
        "app/115bot.py", "Dockerfile", "requirements.txt", "sdk/pyproject.toml",
        ".github/workflows/release.yml", ".github/workflows/release-feature.yml",
        "scripts/unraid/telepiplex-publish.sh", "scripts/prepare_publish.py",
    }
    for module in MODULES:
        for filename in ("manifest.yaml", "pyproject.toml", f"src/telepiplex_{module}/runtime.py"):
            required.add(f"features/{module}/{filename}")
    missing = required.difference(paths)
    if missing:
        raise ValueError(f"缺少发布文件：{', '.join(sorted(missing))}")
    lines = []
    for path in paths:
        digest = hashlib.sha256((root / path).read_bytes()).hexdigest()
        lines.append(f"{digest}  {path}\n")
    body = "".join(lines).encode("utf-8")
    return b"telepiplex-v1 " + hashlib.sha256(body).hexdigest().encode("ascii") + b"\n" + body


def prepare(root, *, check=False):
    target = root / INVENTORY
    if target.is_symlink():
        raise ValueError("发布清单不能是符号链接")
    content = render_inventory(root)
    if not target.exists() or target.read_bytes() != content:
        if check:
            raise ValueError("发布清单缺失或过期，请重新运行 scripts/prepare_publish.py")
        tmp = tempfile.NamedTemporaryFile(dir=root, prefix=INVENTORY + ".", delete=False)
        name = Path(tmp.name)
        try:
            with tmp:
                tmp.write(content)
            name.replace(target)
        finally:
            name.unlink(missing_ok=True)
    return content.count(b"\n") - 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅核对已有清单")
    args = parser.parse_args()
    try:
        count = prepare(Path(__file__).resolve().parents[1], check=args.check)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Telepiplex 发布准备失败：{error}\n")
    print(f"Telepiplex 发布清单已就绪，共 {count} 个文件。")
