import hashlib
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


from scripts.prepare_publish import INVENTORY, prepare, source_files


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "unraid" / "telepiplex-publish.sh"
# These versions describe the scenarios below, not the current release.
# Copying live manifests here makes unrelated Feature bumps change the scenario.
FEATURE_VERSIONS = {
    "download": "2.1.2",
    "search": "2.3.1",
    "rename": "2.2.1",
    "sync": "2.0.3",
    "caption": "0.1.6",
}


class UnraidPublishScriptTest(unittest.TestCase):
    def _run_script(
        self,
        *,
        changed_path,
        remote_tags,
        script_args=(),
        feature_versions=None,
        after_sync=None,
        failure="",
        real_source=False,
        host_source=textwrap.dedent(
            '''\
            def get_version(md_format=False):
                version = "v3.7.0-host"
                return version
            '''
        ),
    ):
        self.assertTrue(SCRIPT.is_file(), f"missing script: {SCRIPT}")

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        repository = root / "Life Hacker" / "Telepiplex"
        fakebin = root / "bin"
        repository.mkdir(parents=True)
        fakebin.mkdir()
        work = root / "temporary storage"
        work.mkdir()
        for rel in (
            "Dockerfile", "requirements.txt", "sdk/pyproject.toml",
            ".github/workflows/release.yml", ".github/workflows/release-feature.yml",
            "scripts/unraid/telepiplex-publish.sh", "scripts/prepare_publish.py",
            "docs/含 空格.md", "README.md",
        ):
            path = repository / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("source\n", encoding="utf-8")
        app = repository / "app"
        app.mkdir()
        (app / "115bot.py").write_text(host_source, encoding="utf-8")

        versions = FEATURE_VERSIONS | (feature_versions or {})
        for module, version in versions.items():
            target = repository / "features" / module
            entry = target / "src" / f"telepiplex_{module}" / "runtime.py"
            entry.parent.mkdir(parents=True)
            entry.touch()
            (target / "manifest.yaml").write_text(
                f'id: {module}\nversion: "{version}"\n', encoding="utf-8",
            )
            (target / "pyproject.toml").write_text(
                f'[project]\nname = "telepiplex-{module}"\nversion = "{version}"\n',
                encoding="utf-8",
            )

        if real_source:
            shutil.rmtree(repository)
            for rel in source_files(ROOT):
                path = repository / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / rel, path)
        prepare(repository)
        (repository / "unsynced-old-file").touch()
        if after_sync:
            after_sync(repository)
        before = self._snapshot(repository)

        # The isolated PATH contains neither Git nor SSH. Substitute the sole VCS
        # executable before running the actual shell code, never touching Git metadata.
        source = SCRIPT.read_text(encoding="utf-8")
        boundary = "GIT=(\n  git\n"
        self.assertEqual(source.count(boundary), 1)
        source = source.replace(boundary, "GIT=(\n  publisher-vcs-stub\n")
        test_script = root / "publish-under-test.sh"
        test_script.write_text(source, encoding="utf-8")
        for command in ("bash", "awk", "sed", "sort", "tail", "tr", "grep", "mkdir",
                        "cat", "mktemp", "cp", "rm", "cmp", "find", "tar", "sha256sum"):
            executable = shutil.which(command)
            self.assertIsNotNone(executable, command)
            (fakebin / command).symlink_to(executable)

        # macOS does not provide the util-linux flock command.
        lock = fakebin / "flock"
        lock.write_text('#!/bin/bash\n[[ "$*" == "-n 9" && "$FAKE_FAILURE" != lock ]]\n')
        lock.chmod(0o755)
        ssh_key = root / "fixture key"
        ssh_key.write_text("test key\n", encoding="utf-8")
        git_log = root / "vcs.log"
        git_log.touch()
        fake_git = fakebin / "publisher-vcs-stub"
        fake_git.write_text(
            textwrap.dedent(
                r"""
                #!/bin/bash
                set -eu
                [[ "$GIT_SSH_COMMAND" == *' -i "$TELEPIPLEX_PUBLISH_SSH_KEY"'* ]]
                [[ "$GIT_SSH_COMMAND" == *StrictHostKeyChecking=yes* ]]
                [[ -z "${GIT_DIR:-}" && -z "${GIT_WORK_TREE:-}" ]]
                while [[ $1 == -c ]]; do shift 2; done
                if [[ $1 == clone ]]; then
                  [[ "$PWD" == "$TMPDIR"/telepiplex-publish.???????? ]]
                  [[ "$*" == "clone --single-branch --branch main --no-tags --origin origin ssh://git@ssh.github.com:443/countott/telepiplex.git $PWD/repo" ]]
                  mkdir repo
                  echo preserve >repo/remote-only
                  echo previous >repo/README.md
                else
                  [[ $1 == -C && $2 == "$TMPDIR"/telepiplex-publish.????????/repo ]]
                  cd "$2"
                  shift 2
                fi
                printf '%s\n' "$*" >>"$FAKE_GIT_LOG"
                if [[ "$*" == "$FAKE_FAILURE" ]]; then exit 39; fi
                case "$1" in
                  clone)
                    [[ "$FAKE_FAILURE" != clone ]] || exit 39
                    if [[ "$FAKE_FAILURE" == terminate ]]; then kill -TERM "$PPID"; fi
                    ;;
                  branch) echo main ;;
                  remote) echo ssh://git@ssh.github.com:443/countott/telepiplex.git ;;
                  config) echo fixture ;;
                  rev-parse)
                    if [[ "$2" == refs/tags/* ]]; then echo tag-object
                    elif [[ -e ../commit ]]; then echo new
                    else echo base
                    fi
                    ;;
                  ls-remote)
                    case "${*: -1}" in
                      'refs/tags/*-v*') printf '%s\n' "$FAKE_REMOTE_TAGS" ;;
                      refs/heads/main)
                        sha=base
                        [[ ! -e ../published ]] || sha=new
                        [[ "$FAKE_FAILURE" != diverged ]] || sha=other
                        if [[ "$FAKE_FAILURE" == moved && -e ../published ]]; then sha=other; fi
                        printf '%s\trefs/heads/main\n' "$sha" ;;
                      refs/tags/*)
                        printf 'tag-object\t%s\n' "${*: -1}" ;;
                      *) exit 90 ;;
                    esac
                    ;;
                  diff)
                    case "$*" in
                      'diff --name-only') printf '%s\n' "$FAKE_CHANGED_PATH" ;;
                      'diff --cached --no-renames --diff-filter=D --name-only')
                        if [[ "$FAKE_FAILURE" == deleted ]]; then echo 'removed.py'; fi ;;
                      'diff --cached --quiet') [[ -z "$FAKE_CHANGED_PATH" ]] ;;
                      *) exit 90 ;;
                    esac
                    ;;
                  ls-files) ;;
                  add)
                    [[ -f .github/workflows/release.yml && -f app/115bot.py ]]
                    [[ ! -e .telepiplex-publish.sha256 && ! -e unsynced-old-file ]]
                    [[ ! -e .venv && ! -e .stfolder && ! -e .stignore && ! -e update.md ]]
                    [[ "$(cat remote-only)" == preserve ]]
                    if [[ "$FAKE_REAL" != yes ]]; then
                      [[ "$(cat README.md)" == source && -f "docs/含 空格.md" ]]
                    fi
                    if [[ "$FAKE_FAILURE" == mid-transfer ]]; then
                      : > "$TELEPIPLEX_PUBLISH_REPO/sync.ffs_lock"
                    fi
                    ;;
                  status) ;;
                  commit) : >../commit ;;
                  push)
                    if [[ "$3" == main ]]; then : >../published; fi
                    ;;
                  tag) ;;
                  *) printf 'unexpected VCS operation: %s\n' "$*" >&2; exit 90 ;;
                esac
                """
            ).lstrip(),
            encoding="utf-8",
        )
        fake_git.chmod(0o755)

        env = {
            "PATH": str(fakebin),
            "TMPDIR": str(work.resolve()),
            "TELEPIPLEX_PUBLISH_REPO": str(repository),
            "TELEPIPLEX_PUBLISH_SSH_KEY": str(ssh_key),
            "FAKE_CHANGED_PATH": changed_path,
            "FAKE_REMOTE_TAGS": remote_tags,
            "FAKE_GIT_LOG": str(git_log),
            "FAKE_FAILURE": failure,
            "FAKE_REAL": "yes" if real_source else "no",
        }
        result = subprocess.run(
            [str(fakebin / "bash"), str(test_script), *script_args],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(list(work.iterdir()), [], result.stderr)
        if failure != "mid-transfer":
            self.assertEqual(self._snapshot(repository), before)
        return result, git_log

    @staticmethod
    def _snapshot(repository):
        return {
            p.relative_to(repository): p.read_bytes()
            for p in repository.rglob("*") if p.is_file() and not p.is_symlink()
        }

    def test_host_and_multiple_features_are_pushed_as_individual_tag_events(self):
        result, git_log = self._run_script(
            changed_path="app/115bot.py",
            remote_tags="\n".join(
                (
                    "host refs/tags/telepiplex-v3.6.1",
                    "a refs/tags/download-v1.0.18",
                    "b refs/tags/search-v1.11.5",
                    "c refs/tags/rename-v1.5.9",
                    "d refs/tags/sync-v1.1.4",
                    "e refs/tags/caption-v0.1.4",
                )
            ),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        tag_pushes = [
            line
            for line in git_log.read_text(encoding="utf-8").splitlines()
            if line.startswith("push ") and "refs/tags/" in line
        ]
        self.assertEqual(
            tag_pushes,
            [
                "push origin refs/tags/telepiplex-v3.7.0",
                "push origin refs/tags/download-v2.1.2",
                "push origin refs/tags/search-v2.3.1",
                "push origin refs/tags/rename-v2.2.1",
                "push origin refs/tags/sync-v2.0.3",
                "push origin refs/tags/caption-v0.1.6",
            ],
        )
        self.assertTrue(
            all(line.count("refs/tags/") == 1 for line in tag_pushes)
        )
        self.assertFalse(
            any(line.startswith("push --atomic ") for line in tag_pushes)
        )
        self.assertIn(
            "commit -m update Telepiplex",
            git_log.read_text(encoding="utf-8"),
        )
        lines = git_log.read_text().splitlines()
        self.assertLess(lines.index("push origin main"), lines.index(tag_pushes[0]))
        self.assertTrue(lines[0].startswith("clone --single-branch --branch main "))
        self.assertFalse(any("--force" in line for line in lines))

    def test_full_source_can_be_imported_without_local_repository_or_marker(self):
        result, _ = self._run_script(changed_path="README.md", remote_tags="", real_source=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_incomplete_sync_stops_before_contacting_remote(self):
        def corrupt_path(root, path):
            body = (b"0" * 64) + b"  " + path.encode() + b"\n"
            (root / INVENTORY).write_bytes(
                b"telepiplex-v1 " + hashlib.sha256(body).hexdigest().encode() + b"\n" + body
            )

        def link(root):
            path = root / "README.md"
            path.unlink()
            path.symlink_to("Dockerfile")

        cases = {
            "missing inventory": lambda r: (r / INVENTORY).unlink(),
            "truncated inventory": lambda r: (r / INVENTORY).write_bytes(
                (r / INVENTORY).read_bytes()[:-10]
            ),
            "missing source": lambda r: (r / "README.md").unlink(),
            "wrong digest": lambda r: (r / "README.md").write_text("broken"),
            "active sync": lambda r: (r / "sync.ffs_lock").touch(),
            "link": link,
            "traversal": lambda r: corrupt_path(r, "../outside"),
            "absolute": lambda r: corrupt_path(r, "/etc/hosts"),
            "control file": lambda r: corrupt_path(r, ".git/config"),
        }
        for name, modify in cases.items():
            with self.subTest(case=name):
                result, log = self._run_script(
                    changed_path="README.md", remote_tags="", after_sync=modify
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(log.read_text(), "")

    def test_cleanup_and_stop_on_failure_or_interruption(self):
        for failure in ("lock", "clone", "terminate", "diverged", "mid-transfer", "deleted",
                        "diff --cached --quiet", "push origin main", "moved",
                        "push origin refs/tags/download-v2.1.2"):
            with self.subTest(failure=failure):
                result, log = self._run_script(
                    changed_path="README.md", remote_tags="", failure=failure
                )
                self.assertNotEqual(result.returncode, 0)
                calls = log.read_text()
                if failure == "lock":
                    self.assertEqual(calls, "")
                elif failure == "terminate":
                    self.assertEqual(result.returncode, 143)
                elif failure.startswith("push origin refs/"):
                    self.assertIn("push origin refs/tags/telepiplex-v3.7.0", calls)
                    self.assertNotIn("push origin refs/tags/search-", calls)
                elif failure in ("push origin main", "moved"):
                    self.assertIn("push origin main", calls)
                    self.assertNotIn("tag -a", calls)
                else:
                    self.assertNotIn("push origin", calls)

    def test_missing_tag_retry_uses_existing_main_without_extra_commit(self):
        result, log = self._run_script(
            changed_path="", remote_tags="host refs/tags/telepiplex-v3.7.0"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = log.read_text()
        self.assertNotIn("commit -m", calls)
        self.assertNotIn("push origin main", calls)
        self.assertNotIn("tag -a telepiplex-", calls)
        self.assertIn("push origin refs/tags/download-v2.1.2", calls)

    def test_version_regression_and_mismatch_cannot_publish(self):
        def mismatch(root):
            (root / "features/rename/pyproject.toml").write_text('version = "1.0.0"\n')
            prepare(root)

        for modify, tags, error in (
            (mismatch, "", "版本不一致"),
            (None, "host refs/tags/telepiplex-v8.0.0", "not newer"),
            (None, "feature refs/tags/search-v10.0.0", "not newer"),
        ):
            with self.subTest(error=error, tags=tags):
                result, log = self._run_script(
                    changed_path="app/115bot.py", remote_tags=tags, after_sync=modify
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertNotIn("commit -m", log.read_text())
                self.assertNotIn("push origin", log.read_text())

    def test_inventory_ignores_local_state_and_rejects_changed_files(self):
        def inspect(root):
            for rel in (".venv/bin/tool", ".stfolder/marker", ".stignore", "update.md",
                        "app/__pycache__/mod.pyc", "app/config.yaml", "app/115_tokens.json",
                        "nested/note.textClipping", ".env", "a.ffs_tmp", "build/x"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("skip")
            (root / "unsynced-old-file").unlink()
            prepare(root, check=True)
            path = root / "README.md"
            path.write_text("changed")
            with self.assertRaisesRegex(ValueError, "过期"):
                prepare(root, check=True)
            path.write_text("source\n")

        result, _ = self._run_script(changed_path="", remote_tags="", after_sync=inspect)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_published_feature_changes_can_enter_main_without_a_new_tag(self):
        result, git_log = self._run_script(
            changed_path="features/download/README.md",
            remote_tags="\n".join(
                (
                    "host refs/tags/telepiplex-v3.7.0",
                    "a refs/tags/download-v2.1.2",
                    "b refs/tags/search-v2.3.1",
                    "c refs/tags/rename-v2.2.1",
                    "d refs/tags/sync-v2.0.3",
                    "e refs/tags/caption-v0.1.6",
                )
            ),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("仅进入 main、不创建标签", result.stdout)
        self.assertIn("download 2.1.2", result.stdout)
        self.assertNotIn("refs/tags/download-v2.1.2", git_log.read_text())

    def test_unpublished_feature_version_is_tagged(self):
        result, git_log = self._run_script(
            changed_path="features/search/manifest.yaml",
            remote_tags="\n".join(
                (
                    "host refs/tags/telepiplex-v3.7.0",
                    "a refs/tags/download-v2.1.2",
                    "b refs/tags/search-v1.12.3",
                    "c refs/tags/rename-v2.2.1",
                    "d refs/tags/sync-v2.0.3",
                    "e refs/tags/caption-v0.1.6",
                )
            ),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("search-v2.3.1", result.stdout)
        self.assertIn(
            "push origin refs/tags/search-v2.3.1",
            git_log.read_text(encoding="utf-8"),
        )
        self.assertEqual(
            [line for line in git_log.read_text().splitlines()
             if line.startswith("push origin refs/tags/")],
            ["push origin refs/tags/search-v2.3.1"],
        )

    def test_arbitrary_feature_version_is_read_from_the_fixture(self):
        remote_tags = ["host refs/tags/telepiplex-v3.7.0"] + [
            f"feature refs/tags/{module}-v{version}"
            for module, version in FEATURE_VERSIONS.items()
        ]
        result, git_log = self._run_script(
            changed_path="features/search/manifest.yaml",
            remote_tags="\n".join(remote_tags),
            feature_versions={"search": "9.12.34"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            [line for line in git_log.read_text().splitlines()
             if line.startswith("push origin refs/tags/")],
            ["push origin refs/tags/search-v9.12.34"],
        )

    def test_user_script_is_zero_argument_and_ignores_legacy_arguments(self):
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("#argumentDescription=", source)
        self.assertNotIn("#argumentDefault=", source)

        result, git_log = self._run_script(
            changed_path="",
            remote_tags="\n".join(
                (
                    "host refs/tags/telepiplex-v3.7.0",
                    "a refs/tags/download-v2.1.2",
                    "b refs/tags/search-v2.3.1",
                    "c refs/tags/rename-v2.2.1",
                    "d refs/tags/sync-v2.0.3",
                    "e refs/tags/caption-v0.1.6",
                )
            ),
            script_args=("PUBLISH 3.4.9 release telepiplex 3.4.9",),
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("已忽略 User Scripts 保留的旧参数", result.stdout)
        self.assertFalse(
            any(
                line.startswith(("commit ", "push "))
                for line in git_log.read_text(encoding="utf-8").splitlines()
            )
        )

    def test_invalid_host_version_source_fails_before_git_mutation(self):
        cases = {
            "missing": "def get_version():\n    return 'unknown'\n",
            "malformed": (
                "def get_version():\n"
                '    version = "v3.4-host"\n'
                "    return version\n"
            ),
            "duplicate": (
                "def get_version():\n"
                '    version = "v3.4.10-host"\n'
                '    version = "v3.4.11-host"\n'
                "    return version\n"
            ),
        }
        for name, host_source in cases.items():
            with self.subTest(name=name):
                result, git_log = self._run_script(
                    changed_path="",
                    remote_tags="",
                    host_source=host_source,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Host 版本", result.stderr)
                self.assertFalse(
                    any(
                        line.startswith(("add ", "commit ", "push "))
                        for line in git_log.read_text(
                            encoding="utf-8"
                        ).splitlines()
                    )
                )


if __name__ == "__main__":
    unittest.main()
