import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
PREVIEW_WORKFLOW = ROOT / ".github/workflows/build.yml"
TELEPIPLEX_WORKFLOW = ROOT / ".github/workflows/release.yml"
FEATURE_WORKFLOW = ROOT / ".github/workflows/release-feature.yml"
DESIGN = ROOT / "archive/superpowers/specs/2026-07-14-independent-feature-and-catalog-releases-design.md"
PLAN = ROOT / "archive/superpowers/plans/2026-07-14-independent-feature-and-catalog-releases.md"
OLD_WORKFLOW = ROOT / ".github/workflows/docker-build.yml"


class ReleaseWorkflowTest(unittest.TestCase):
    def _workflow(self, path):
        self.assertTrue(path.is_file(), f"workflow is missing: {path.name}")
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        # PyYAML's YAML 1.1 resolver treats the Actions key `on` as True.
        if True in workflow:
            workflow["on"] = workflow.pop(True)
        return workflow

    def _step(self, workflow, job, name):
        return next(
            step
            for step in workflow["jobs"][job]["steps"]
            if step.get("name") == name
        )

    def _python_blocks(self, source):
        blocks = []
        lines = source.splitlines()
        cursor = 0
        while cursor < len(lines):
            if "<<'PY'" not in lines[cursor]:
                cursor += 1
                continue
            end = cursor + 1
            while end < len(lines) and lines[end].strip() != "PY":
                end += 1
            self.assertLess(end, len(lines), "unterminated Python heredoc")
            blocks.append("\n".join(lines[cursor + 1 : end]) + "\n")
            cursor = end + 1
        return blocks

    def _run_script(self, source, *, env=None, commands=None, files=None):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        for name, body in (files or {}).items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        fakebin = root / "bin"
        fakebin.mkdir()
        for name, body in (commands or {}).items():
            command = fakebin / name
            command.write_text(
                "#!/usr/bin/env bash\n" + textwrap.dedent(body),
                encoding="utf-8",
            )
            command.chmod(0o755)
        run_env = os.environ.copy()
        run_env.update(env or {})
        run_env["PATH"] = f"{fakebin}:{run_env['PATH']}"
        result = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", source],
            cwd=root,
            env=run_env,
            capture_output=True,
            text=True,
        )
        return temporary, root, result

    def test_main_preview_only_uploads_short_lived_artifacts(self):
        workflow = self._workflow(PREVIEW_WORKFLOW)
        self.assertEqual(set(workflow["on"]), {"workflow_dispatch", "push"})
        self.assertEqual(
            workflow["on"]["push"],
            {"branches": ["main"], "paths": [".github/workflows/build.yml"]},
        )
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"build"})
        job = workflow["jobs"]["build"]
        self.assertEqual(job["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("permissions", job)
        self.assertCountEqual(
            job["strategy"]["matrix"]["component"],
            ["host", "download", "search", "rename", "sync", "caption"],
        )
        upload = self._step(workflow, "build", "Upload preview build")
        self.assertTrue(upload["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual(upload["with"]["retention-days"], 3)

    def test_host_release_requires_matching_source_and_no_newer_release(self):
        check = self._step(
            self._workflow(TELEPIPLEX_WORKFLOW),
            "validate-telepiplex", "Validate immutable Telepiplex tag",
        )["run"]
        for version, existing, valid in (
            ("3.10.0", "3.9.0", True),
            ("3.10.0", "3.11.0", False),
            ("3.9.0", "3.8.0", False),
        ):
            with self.subTest(version=version, existing=existing):
                temporary, _, result = self._run_script(
                    check,
                    env={"RELEASE_TAG": "telepiplex-v3.10.0"},
                    commands={"git": f"echo telepiplex-v{existing}"},
                    files={"app/115bot.py": f'def get_version():\n    version = "v{version}-host"\n'},
                )
                self.addCleanup(temporary.cleanup)
                self.assertEqual(result.returncode == 0, valid, result.stderr)

    def test_feature_release_checks_main_and_both_version_sources_before_build(self):
        check = self._step(
            self._workflow(FEATURE_WORKFLOW),
            "build-feature", "Resolve immutable Feature identity",
        )["run"]
        for on_main, manifest, project, valid in (
            (True, "1.2.3", "1.2.3", True),
            (False, "1.2.3", "1.2.3", False),
            (True, "1.2.3", "1.2.4", False),
            (True, "1.2.4", "1.2.3", False),
            (True, "1.2.4", "1.2.4", False),
        ):
            with self.subTest(on_main=on_main, manifest=manifest, project=project):
                temporary, root, result = self._run_script(
                    check,
                    env={
                        "RELEASE_TAG": "search-v1.2.3",
                        "GITHUB_SHA": "test-commit",
                        "GITHUB_OUTPUT": "outputs",
                        "PYTHONPATH": os.pathsep.join([str(ROOT), str(ROOT / "sdk/src")]),
                    },
                    commands={"git": (
                        '[[ "$*" == "merge-base --is-ancestor test-commit refs/remotes/origin/main" ]] '
                        f'&& exit {0 if on_main else 1}\nexit 2'
                    )},
                    files={
                        "features/search/manifest.yaml": (
                            f"plugin_id: search\nversion: {manifest}\nsource:\n  branch: main\n"
                        ),
                        "features/search/pyproject.toml": f'[project]\nversion = "{project}"\n',
                    },
                )
                self.addCleanup(temporary.cleanup)
                self.assertEqual(result.returncode == 0, valid, result.stderr)
                if valid:
                    self.assertIn("asset=search-1.2.3.tpx", (root / "outputs").read_text())

    def test_telepiplex_release_accepts_only_telepiplex_tags(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        triggers = workflow["on"]

        self.assertEqual(set(triggers), {"push"})
        self.assertEqual(triggers["push"]["tags"], ["telepiplex-v*"])
        self.assertNotIn("branches", triggers["push"])
        self.assertNotIn("workflow_dispatch", triggers)
        self.assertIn("concurrency", workflow)

    def test_telepiplex_release_commit_must_belong_to_main(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        steps = workflow["jobs"]["validate-telepiplex"]["steps"]
        step_names = [step.get("name") for step in steps]
        gate_name = "Verify Telepiplex release commit belongs to main"

        self.assertIn(gate_name, step_names)
        self.assertLess(
            step_names.index(gate_name),
            step_names.index("Run Host tests"),
        )

        gate = self._step(
            workflow,
            "validate-telepiplex",
            gate_name,
        )["run"]
        fake_git = r"""
            case "$1" in
              fetch)
                if [[ "$*" != "fetch --force --no-tags origin refs/heads/main:refs/remotes/origin/main" ]]; then
                  printf 'unexpected fetch: %s\n' "$*" >&2
                  exit 40
                fi
                ;;
              rev-parse)
                case "$2" in
                  "${GITHUB_SHA}^{commit}")
                    printf '%s\n' "release-commit"
                    ;;
                  "refs/remotes/origin/main^{commit}")
                    printf '%s\n' "main-commit"
                    ;;
                  *)
                    printf 'unexpected rev-parse: %s\n' "$2" >&2
                    exit 41
                    ;;
                esac
                ;;
              merge-base)
                if [[ "$2" != "--is-ancestor" \
                  || "$3" != "release-commit" \
                  || "$4" != "main-commit" ]]; then
                  printf 'unexpected ancestry check: %s\n' "$*" >&2
                  exit 42
                fi
                exit "$FAKE_ANCESTRY_STATUS"
                ;;
              *)
                printf 'unexpected git command: %s\n' "$*" >&2
                exit 43
                ;;
            esac
        """

        for contained, status in ((True, "0"), (False, "1")):
            with self.subTest(contained=contained):
                temporary, _, result = self._run_script(
                    gate,
                    env={
                        "GITHUB_SHA": "tag-sha",
                        "FAKE_ANCESTRY_STATUS": status,
                    },
                    commands={"git": fake_git},
                )
                self.addCleanup(temporary.cleanup)
                self.assertEqual(result.returncode == 0, contained, result.stderr)
                if not contained:
                    self.assertIn("not contained in main", result.stderr)

    def test_telepiplex_release_tests_pushes_image_and_publishes_latest_release(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        jobs = workflow["jobs"]
        source = TELEPIPLEX_WORKFLOW.read_text(encoding="utf-8")

        self.assertEqual(
            set(jobs),
            {"validate-telepiplex", "build-telepiplex-image", "publish-telepiplex-release"},
        )
        self.assertNotIn("build-features", jobs)
        self.assertEqual(workflow["permissions"], {"contents": "read"})

        validate = self._step(
            workflow, "validate-telepiplex", "Validate immutable Telepiplex tag"
        )["run"]
        self.assertIn("^telepiplex-v", validate)
        self.assertNotIn("platform-v", validate)
        self._step(workflow, "validate-telepiplex", "Run Host tests")
        for module in ("download", "search", "rename", "sync", "caption"):
            self._step(
                workflow,
                "validate-telepiplex",
                f"Run {module} Feature tests",
            )
        self._step(workflow, "validate-telepiplex", "Compile tracked Python")

        build = jobs["build-telepiplex-image"]
        self.assertEqual(build["needs"], "validate-telepiplex")
        self.assertEqual(
            build["permissions"], {"contents": "read", "packages": "write"}
        )
        image = self._step(
            workflow, "build-telepiplex-image", "Build and push Telepiplex image"
        )["with"]
        self.assertEqual(image["platforms"], "linux/amd64")
        self.assertTrue(image["push"])
        self.assertEqual(
            set(image["tags"].splitlines()),
            {
                "${{ env.TELEPIPLEX_IMAGE }}:${{ steps.version.outputs.version }}",
                "${{ env.TELEPIPLEX_IMAGE }}:latest",
            },
        )

        release = jobs["publish-telepiplex-release"]
        self.assertEqual(
            release["needs"], ["validate-telepiplex", "build-telepiplex-image"]
        )
        self.assertEqual(release["permissions"], {"contents": "write"})
        self._step(
            workflow, "publish-telepiplex-release", "Refuse an existing Telepiplex Release"
        )
        create = self._step(
            workflow, "publish-telepiplex-release", "Create GitHub Latest Release"
        )["run"]
        self.assertIn('gh release create "$RELEASE_TAG"', create)
        self.assertIn('--title "Telepiplex ${RELEASE_TAG#telepiplex-v}"', create)
        self.assertIn("--verify-tag", create)
        self.assertIn("--latest", create)
        self.assertNotIn("catalog.yaml", create)
        self.assertNotIn(".tpx", source)

    def test_telepiplex_release_installs_feature_test_dependencies_in_isolation(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        install = self._step(
            workflow, "validate-telepiplex", "Install Telepiplex test dependencies"
        )["run"]
        self.assertIn("python -m pip install ./sdk", install)
        self.assertIn(
            "for module in download search rename sync caption; do",
            install,
        )
        self.assertIn(
            'python -m pip install -r "features/$module/requirements-feature.txt"',
            install,
        )
        self.assertNotIn('python -m pip install "./features/$module"', install)
        self.assertNotIn(
            'python -m pip install --no-deps "./features/$module"',
            install,
        )
        self.assertNotIn(
            "python -m pip install \\\n"
            "            ./sdk \\\n"
            "            ./features/download",
            install,
        )

        tests = self._step(
            workflow, "validate-telepiplex", "Run Host tests"
        )["run"]
        self.assertIn(
            "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:sdk/src", tests
        )
        self.assertIn(
            "python -m pytest -q -p no:cacheprovider tests", tests
        )
        self.assertNotIn("features/", tests)

        for module in ("download", "search", "rename", "sync", "caption"):
            feature_tests = self._step(
                workflow,
                "validate-telepiplex",
                f"Run {module} Feature tests",
            )["run"]
            self.assertIn(f'cd "features/{module}"', feature_tests)
            self.assertIn(
                "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:../../sdk/src",
                feature_tests,
            )
            self.assertIn(
                "python -m pytest -q -p no:cacheprovider tests",
                feature_tests,
            )

    def test_feature_tests_do_not_depend_on_ignored_build_metadata(self):
        offenders = []
        for path in ROOT.glob("features/*/tests/**/*.py"):
            source = path.read_text(encoding="utf-8")
            if ".egg-info" in source or "PKG-INFO" in source:
                offenders.append(str(path.relative_to(ROOT)))

        self.assertEqual(
            offenders,
            [],
            "Feature tests must pass from a clean checkout without ignored build metadata",
        )

    def test_feature_release_runs_selected_feature_tests_before_build(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        steps = workflow["jobs"]["build-feature"]["steps"]
        names = [step.get("name") for step in steps]

        install_name = "Install selected Feature test dependencies"
        system_name = "Install selected Feature system test dependencies"
        test_name = "Run selected Feature tests"
        build_name = "Build new Feature artifact"
        self.assertLess(names.index(install_name), names.index(test_name))
        self.assertLess(names.index(system_name), names.index(test_name))
        self.assertLess(names.index(test_name), names.index(build_name))

        install = self._step(
            workflow, "build-feature", install_name
        )
        self.assertEqual(
            install["env"]["FEATURE_DIR"],
            "${{ steps.feature.outputs.source_dir }}",
        )
        self.assertIn("python -m pip install ./sdk pytest", install["run"])
        self.assertIn(
            'python -m pip install -r "$FEATURE_DIR/requirements-feature.txt"',
            install["run"],
        )

        system = self._step(
            workflow, "build-feature", system_name
        )
        self.assertEqual(
            system["if"], "steps.feature.outputs.plugin_id == 'search'"
        )
        self.assertIn("fonts-noto-cjk", system["run"])

        tests = self._step(workflow, "build-feature", test_name)
        self.assertEqual(
            tests["env"]["FEATURE_DIR"],
            "${{ steps.feature.outputs.source_dir }}",
        )
        self.assertIn('cd "$FEATURE_DIR"', tests["run"])
        self.assertIn(
            "PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:../../sdk/src",
            tests["run"],
        )

    def test_telepiplex_release_installs_cjk_font_before_poster_grid_tests(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        steps = workflow["jobs"]["validate-telepiplex"]["steps"]
        step_names = [step.get("name") for step in steps]
        install_name = "Install Telepiplex system test dependencies"

        self.assertIn(install_name, step_names)
        self.assertLess(
            step_names.index(install_name),
            step_names.index("Run Host tests"),
        )
        install = self._step(
            workflow,
            "validate-telepiplex",
            install_name,
        )["run"]
        self.assertIn("apt-get update", install)
        self.assertIn(
            "apt-get install -y --no-install-recommends fonts-noto-cjk",
            install,
        )

    def test_telepiplex_manifest_probe_fails_closed(self):
        workflow = self._workflow(TELEPIPLEX_WORKFLOW)
        probe = self._step(
            workflow, "build-telepiplex-image", "Refuse an existing immutable image tag"
        )["run"]
        docker = """
            printf '%s\\n' "$FAKE_DOCKER_OUTPUT" >&2
            exit "$FAKE_DOCKER_STATUS"
        """
        base_env = {
            "RELEASE_TAG": "telepiplex-v1.2.3",
            "TELEPIPLEX_IMAGE": "ghcr.io/example/telepiplex",
        }

        for label, status, output, succeeds in (
            ("missing", "1", "manifest unknown", True),
            ("missing-code", "1", "MANIFEST_UNKNOWN", True),
            ("missing-ghcr", "1", "ERROR: ghcr.io/example/telepiplex:1.2.3: not found", True),
            ("exists", "0", "exists", False),
            ("auth", "1", "unauthorized: authentication required", False),
            ("network", "1", "dial tcp: network is unreachable", False),
            ("unknown", "42", "unexpected inspect failure", False),
        ):
            with self.subTest(label=label):
                with tempfile.NamedTemporaryFile() as output_file:
                    env = {
                        **base_env,
                        "GITHUB_OUTPUT": output_file.name,
                        "FAKE_DOCKER_STATUS": status,
                        "FAKE_DOCKER_OUTPUT": output,
                    }
                    temporary, _, result = self._run_script(
                        probe, env=env, commands={"docker": docker}
                    )
                    self.addCleanup(temporary.cleanup)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)

    def test_feature_release_is_tag_only_and_splits_read_from_write(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        triggers = workflow["on"]
        jobs = workflow["jobs"]

        self.assertEqual(set(triggers), {"push"})
        self.assertEqual(
            triggers["push"]["tags"],
            [
                "download-v*",
                "search-v*",
                "rename-v*",
                "sync-v*",
                "caption-v*",
            ],
        )
        self.assertNotIn("workflow_dispatch", triggers)
        self.assertNotIn("concurrency", workflow)
        self.assertEqual(set(jobs), {"build-feature", "publish-feature"})
        self.assertEqual(workflow["permissions"]["contents"], "read")
        self.assertEqual(jobs["build-feature"]["permissions"]["contents"], "read")
        self.assertEqual(jobs["publish-feature"]["permissions"]["contents"], "write")
        self.assertEqual(jobs["publish-feature"]["needs"], "build-feature")

        build_source = "\n".join(
            step.get("run", "") for step in jobs["build-feature"]["steps"]
        )
        publish_source = "\n".join(
            step.get("run", "") for step in jobs["publish-feature"]["steps"]
        )
        self.assertIn("tools/build_feature.py", build_source)
        self.assertNotIn("tools/build_feature.py", publish_source)
        self.assertNotIn("feature-src", publish_source)

        checkout = self._step(
            workflow,
            "build-feature",
            "Checkout Telepiplex release infrastructure",
        )
        self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_feature_release_builds_from_main_monorepo_source(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        steps = workflow["jobs"]["build-feature"]["steps"]
        names = [step.get("name") for step in steps]
        source = FEATURE_WORKFLOW.read_text(encoding="utf-8")

        self.assertNotIn("Checkout fixed Feature branch", names)
        resolve = self._step(
            workflow,
            "build-feature",
            "Resolve immutable Feature identity",
        )["run"]
        self.assertIn("FEATURE_SOURCE_DIRS", resolve)
        self.assertIn("source_dir=", resolve)

        build = self._step(
            workflow,
            "build-feature",
            "Build new Feature artifact",
        )["run"]
        self.assertIn('python tools/build_feature.py "$FEATURE_DIR"', build)
        self.assertIn('--repository "$GITHUB_REPOSITORY"', build)
        self.assertIn('--branch "$FEATURE_BRANCH"', build)
        self.assertIn('--commit "$GITHUB_SHA"', build)
        self.assertNotIn("feature-src", source)

    def test_feature_manifests_declare_main_source_branch(self):
        for plugin_id in (
            "download",
            "search",
            "rename",
            "sync",
            "caption",
        ):
            path = ROOT / "features" / plugin_id / "manifest.yaml"
            manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
            with self.subTest(plugin_id=plugin_id):
                self.assertEqual(manifest["plugin_id"], plugin_id)
                self.assertEqual(manifest["source"]["branch"], "main")

    def test_feature_release_probe_distinguishes_404_from_failures(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        probe = self._step(
            workflow, "build-feature", "Probe immutable Feature Release"
        )["run"]
        curl = """
            output=''
            while (($#)); do
              if [[ "$1" == '--output' ]]; then output="$2"; shift 2; else shift; fi
            done
            [[ -z "$output" ]] || printf '%s\\n' "$FAKE_RELEASE_JSON" > "$output"
            printf '%s' "$FAKE_HTTP_CODE"
            exit "$FAKE_CURL_STATUS"
        """
        base_env = {
            "GITHUB_API_URL": "https://api.github.test",
            "GITHUB_REPOSITORY": "example/repo",
            "RELEASE_TAG": "search-v1.2.3",
            "GH_TOKEN": "token",
            "FAKE_RELEASE_JSON": '{"draft": false, "prerelease": false}',
        }

        for label, code, curl_status, succeeds, expected in (
            ("exists", "200", "0", True, "exists=true"),
            ("missing", "404", "0", True, "exists=false"),
            ("auth", "401", "0", False, ""),
            ("server", "503", "0", False, ""),
            ("network", "000", "7", False, ""),
        ):
            with self.subTest(label=label):
                with tempfile.NamedTemporaryFile() as output_file:
                    env = {
                        **base_env,
                        "GITHUB_OUTPUT": output_file.name,
                        "FAKE_HTTP_CODE": code,
                        "FAKE_CURL_STATUS": curl_status,
                    }
                    temporary, _, result = self._run_script(
                        probe,
                        env=env,
                        commands={
                            "curl": curl,
                            "python": f'exec "{sys.executable}" "$@"\n',
                        },
                    )
                    self.addCleanup(temporary.cleanup)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                    if expected:
                        self.assertIn(expected, Path(output_file.name).read_text())

    def test_existing_release_must_be_public_in_build_and_publish_probes(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        probes = {
            "build": self._step(
                workflow, "build-feature", "Probe immutable Feature Release"
            )["run"],
            "publish": self._step(
                workflow, "publish-feature", "Ensure immutable Feature Release"
            )["run"],
        }
        curl = """
            output=''
            while (($#)); do
              if [[ "$1" == '--output' ]]; then output="$2"; shift 2; else shift; fi
            done
            if [[ "$output" == *release.json ]]; then
              printf '%s\\n' "$FAKE_RELEASE_JSON" > "$output"
              printf '200'
            elif [[ -n "$output" ]]; then
              printf 'artifact-bytes' > "$output"
            fi
        """
        python = f'exec "{sys.executable}" "$@"\n'
        asset = "search-1.2.3.tpx"
        base_env = {
            "GITHUB_API_URL": "https://api.github.test",
            "GITHUB_REPOSITORY": "countott/telepiplex",
            "GITHUB_SHA": "a" * 40,
            "RELEASE_TAG": "search-v1.2.3",
            "ASSET_NAME": asset,
            "GH_TOKEN": "token",
        }
        metadata = {
            "public": (False, False, True),
            "draft": (True, False, False),
            "prerelease": (False, True, False),
        }

        for probe_name, source in probes.items():
            for label, (draft, prerelease, succeeds) in metadata.items():
                with self.subTest(probe=probe_name, release=label):
                    release = {
                        "draft": draft,
                        "prerelease": prerelease,
                        "assets": [
                            {
                                "name": asset,
                                "browser_download_url": (
                                    "https://github.com/countott/telepiplex/"
                                    f"releases/download/search-v1.2.3/{asset}"
                                ),
                            }
                        ],
                    }
                    with tempfile.NamedTemporaryFile() as output_file:
                        script = source
                        if probe_name == "publish":
                            script = (
                                f"mkdir -p dist\nprintf 'artifact-bytes' > dist/{asset}\n"
                                + source
                            )
                        temporary, _, result = self._run_script(
                            script,
                            env={
                                **base_env,
                                "GITHUB_OUTPUT": output_file.name,
                                "FAKE_RELEASE_JSON": json.dumps(release),
                            },
                            commands={"curl": curl, "python": python},
                        )
                        self.addCleanup(temporary.cleanup)
                        self.assertEqual(
                            result.returncode == 0,
                            succeeds,
                            result.stderr,
                        )
            self.assertIn("draft", source, probe_name)
            self.assertIn("prerelease", source, probe_name)

    def test_existing_release_reuses_exact_asset_and_embedded_commit(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        download = self._step(
            workflow, "build-feature", "Download existing Feature artifact"
        )
        verify = self._step(
            workflow, "build-feature", "Verify immutable Feature artifact"
        )["run"]
        build = self._step(
            workflow, "build-feature", "Build new Feature artifact"
        )

        self.assertEqual(download["if"], "steps.release.outputs.exists == 'true'")
        self.assertIn("release.json", download["run"])
        self.assertIn("browser_download_url", download["run"])
        self.assertIn("ASSET_NAME", download["run"])
        self.assertIn("steps.release.outputs.exists == 'false'", build["if"])
        self.assertIn("verify_tpx", verify)
        self.assertIn("manifest.source.commit", verify)
        self.assertIn("source_commit=", verify)
        self.assertNotIn("git -C feature-src rev-parse", download["run"] + verify)

    def test_first_release_reuses_matching_previous_catalog_asset(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        reuse = self._step(
            workflow, "build-feature", "Reuse matching catalog artifact"
        )
        build = self._step(
            workflow, "build-feature", "Build new Feature artifact"
        )

        self.assertEqual(reuse["if"], "steps.release.outputs.exists == 'false'")
        self.assertIn("releases/latest/download/catalog.yaml", reuse["run"])
        self.assertIn("refs/heads/catalog", reuse["run"])
        self.assertIn("entry[\"url\"]", reuse["run"])
        self.assertIn("entry[\"sha256\"]", reuse["run"])
        self.assertIn("FEATURE_COMMIT", reuse["run"])
        self.assertIn("verify_tpx", reuse["run"])
        self.assertEqual(
            build["if"],
            "steps.release.outputs.exists == 'false' && steps.prior.outputs.found != 'true'",
        )

    def test_prior_catalog_asset_url_is_exact_and_never_receives_token(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        reuse = self._step(
            workflow, "build-feature", "Reuse matching catalog artifact"
        )["run"]
        validator = next(
            block
            for block in self._python_blocks(reuse)
            if "previous Feature asset URL" in block
        )
        download = reuse.split(
            "if [[ -f prior-catalog/reuse.yaml ]]", 1
        )[1].split('python - "dist/$ASSET_NAME"', 1)[0]

        self.assertIn("urlsplit", validator)
        for rejected_field in ("username", "password", "query", "fragment"):
            self.assertIn(rejected_field, validator)
        self.assertIn("GITHUB_REPOSITORY", validator)
        self.assertIn("ASSET_NAME", validator)
        self.assertNotIn("Authorization:", download)
        self.assertNotIn("GH_TOKEN", download)

        expected = (
            "https://github.com/countott/telepiplex/releases/download/"
            "platform-v1.0.5/search-1.2.3.tpx"
        )
        urls = {
            "valid": (expected, True),
            "off-origin": (expected.replace("github.com", "evil.example"), False),
            "userinfo": (expected.replace("github.com", "attacker@github.com"), False),
            "query": (expected + "?token=steal", False),
            "fragment": (expected + "#steal", False),
            "wrong-path": (expected.replace("search-1.2.3.tpx", "other.tpx"), False),
        }
        for label, (url, succeeds) in urls.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                (root / "prior-catalog").mkdir()
                catalog = {
                    "schema_version": 1,
                    "plugins": {
                        "search": {
                            "versions": {
                                "1.2.3": {
                                    "url": url,
                                    "sha256": "a" * 64,
                                    "source": {
                                        "branch": "main",
                                        "commit": "b" * 40,
                                    },
                                }
                            }
                        }
                    },
                }
                (root / "prior-catalog/catalog.yaml").write_text(
                    yaml.safe_dump(catalog), encoding="utf-8"
                )
                env = os.environ.copy()
                env.update(
                    {
                        "PLUGIN_ID": "search",
                        "VERSION": "1.2.3",
                        "FEATURE_BRANCH": "main",
                        "FEATURE_COMMIT": "b" * 40,
                        "GITHUB_REPOSITORY": "countott/telepiplex",
                        "ASSET_NAME": "search-1.2.3.tpx",
                    }
                )
                result = subprocess.run(
                    [sys.executable, "-c", validator],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode == 0, succeeds, result.stderr)

    def test_catalog_discovery_bootstraps_only_on_status_two(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        bootstrap = self._step(
            workflow, "publish-feature", "Load bootstrap catalog snapshot"
        )["run"]
        git = """
            if [[ "$1" == 'ls-remote' ]]; then exit "$FAKE_LS_REMOTE_STATUS"; fi
            exit 99
        """
        curl = """
            printf 'called\\n' >> "$FAKE_CURL_LOG"
            output=''
            while (($#)); do
              if [[ "$1" == '--output' ]]; then output="$2"; shift 2; else shift; fi
            done
            [[ -z "$output" ]] || : > "$output"
            printf '404'
        """

        for status, succeeds, curl_called in (("2", True, True), ("128", False, False)):
            with self.subTest(ls_remote_status=status):
                temporary = tempfile.TemporaryDirectory()
                root = Path(temporary.name)
                curl_log = root / "curl.log"
                result_temp, _, result = self._run_script(
                    bootstrap,
                    env={
                        "FAKE_LS_REMOTE_STATUS": status,
                        "FAKE_CURL_LOG": str(curl_log),
                        "GITHUB_REPOSITORY": "example/repo",
                        "GH_TOKEN": "token",
                    },
                    commands={"git": git, "curl": curl},
                )
                self.addCleanup(temporary.cleanup)
                self.addCleanup(result_temp.cleanup)
                self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                self.assertEqual(curl_log.exists(), curl_called)

        self.assertIn("LS_REMOTE_STATUS", bootstrap)
        self.assertIn("2)", bootstrap)
        self.assertIn("Catalog branch probe failed", bootstrap)

    def test_publication_uses_optimistic_merge_retry_without_dropped_entries(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        steps = workflow["jobs"]["publish-feature"]["steps"]
        names = [step.get("name") for step in steps]
        ensure_release = self._step(
            workflow, "publish-feature", "Ensure immutable Feature Release"
        )["run"]
        publish = self._step(
            workflow, "publish-feature", "Merge and publish catalog with optimistic retry"
        )["run"]

        self.assertIn("gh release create", ensure_release)
        self.assertIn("--latest=false", ensure_release)
        self.assertIn("catalog.yaml", ensure_release)
        self.assertIn("catalog.yaml.sha256", ensure_release)
        self.assertIn("for ATTEMPT in 1 2 3 4 5", publish)
        self.assertIn("git ls-remote", publish)
        self.assertIn("LS_REMOTE_STATUS", publish)
        self.assertIn("git fetch --force", publish)
        self.assertIn("write_feature_catalog", publish)
        self.assertIn("git push --porcelain origin HEAD:catalog", publish)
        self.assertIn("[rejected]", publish)
        self.assertIn("continue", publish)
        self.assertIn("Catalog push failed operationally", publish)
        self.assertLess(
            names.index("Ensure immutable Feature Release"),
            names.index("Merge and publish catalog with optimistic retry"),
        )
        self.assertFalse(OLD_WORKFLOW.exists(), "unsafe legacy workflow still exists")

    def test_feature_release_catalog_assets_converge_after_catalog_push(self):
        workflow = self._workflow(FEATURE_WORKFLOW)
        sync = self._step(
            workflow,
            "publish-feature",
            "Synchronize Feature Release catalog assets",
        )["run"]

        self.assertIn('gh release upload "$RELEASE_TAG"', sync)
        self.assertIn("--clobber", sync)
        self.assertIn("catalog.yaml", sync)
        self.assertIn("catalog.yaml.sha256", sync)
        self.assertIn("for SYNC_ATTEMPT in 1 2 3 4 5", sync)
        self.assertIn("cmp", sync)
        self.assertNotIn("releases/latest", sync)
        self.assertNotIn("LATEST_TAG", sync)
        self.assertNotIn("platform-v", sync)

    def test_docs_specify_optimistic_catalog_publication(self):
        for path in (DESIGN, PLAN):
            source = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIn("optimistic", source.lower())
                self.assertIn("non-fast-forward", source.lower())
                self.assertNotIn("cancel-in-progress: false", source)
                self.assertNotIn("serialized one-Feature", source)

    def test_workflows_install_local_wheel_build_backends_only_in_read_job(self):
        host = self._workflow(TELEPIPLEX_WORKFLOW)
        feature = self._workflow(FEATURE_WORKFLOW)
        host_install = self._step(
            host, "validate-telepiplex", "Install Telepiplex test dependencies"
        )["run"]
        feature_install = self._step(
            feature, "build-feature", "Install Feature build dependencies"
        )["run"]
        for package in ("setuptools", "wheel"):
            self.assertIn(package, host_install)
            self.assertIn(package, feature_install)
        publish_install = self._step(
            feature, "publish-feature", "Install catalog dependencies"
        )["run"]
        self.assertNotIn(" build ", f" {publish_install} ")


if __name__ == "__main__":
    unittest.main()
