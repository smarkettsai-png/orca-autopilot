from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.request
from email.message import Message
from http.client import HTTPMessage
from pathlib import Path
from typing import Any
from unittest import mock

from support import FakeGh, load_script

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "orca-autopilot"


def make_proc(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class OrcaAutopilotCliTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patch = mock.patch.dict(
            os.environ, {"HOME": home.name, "USERPROFILE": home.name}
        )
        patch.start()
        self.addCleanup(patch.stop)
        output = mock.patch("sys.stdout", new_callable=io.StringIO)
        output.start()
        self.addCleanup(output.stop)
        self.mod = load_script(SCRIPT_PATH, "orca_autopilot_cli_test")

    @unittest.skipIf(os.name == "nt", "POSIX symbolic links")
    def test_install_cli_creates_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            installed = self.mod.install_cli(bin_dir=bin_dir, script_path=SCRIPT_PATH)
            self.assertEqual(
                [p.name for p in installed], ["orca-autopilot", "orca-board"]
            )
            for link in installed:
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), SCRIPT_PATH.resolve())

    def test_install_standalone_files_survives_source_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_src = tmp_path / "source-checkout"
            install_dir = tmp_path / "installed"
            (fake_src / "orca-plugin" / "src" / "tui").mkdir(parents=True)
            (fake_src / "orca-plugin.json").write_text('{"version": "0.2.1"}\n')
            (fake_src / "orca-plugin" / "src" / "tui" / "app.ts").write_text("// tui\n")
            (fake_src / "scripts").mkdir(parents=True)
            shutil.copy2(SCRIPT_PATH, fake_src / "scripts" / "orca-autopilot")
            for skill in self.mod.MANAGED_SKILLS:
                (fake_src / skill).mkdir(parents=True)
                (fake_src / skill / "SKILL.md").write_text(f"# {skill}\n")

            dest = self.mod.install_standalone_files(
                source_root=fake_src, install_dir=install_dir
            )
            shutil.rmtree(fake_src)

            self.assertEqual(dest, install_dir.resolve())
            self.assertTrue((dest / "orca-plugin.json").is_file())
            self.assertTrue((dest / "orca-plugin" / "src" / "tui" / "app.ts").is_file())
            self.assertTrue((dest / "scripts" / "orca-autopilot").is_file())
            for skill in self.mod.MANAGED_SKILLS:
                self.assertTrue((dest / skill / "SKILL.md").is_file())

    def test_detect_and_install_skills_into_detected_agent_runtimes(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".claude").mkdir(parents=True)
            (fake_home / ".codex").mkdir(parents=True)
            detected = self.mod.detect_skill_dirs(home=fake_home)
            self.assertEqual(
                detected,
                [fake_home / ".claude" / "skills", fake_home / ".codex" / "skills"],
            )

            installed = self.mod.install_skills(source_root=REPO_ROOT, home=fake_home)
            self.assertEqual(set(installed.keys()), set(detected))
            for skill_root in detected:
                for skill in self.mod.MANAGED_SKILLS:
                    self.assertTrue((skill_root / skill / "SKILL.md").is_file())

    def test_detect_skill_dirs_falls_back_to_agents_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_home = Path(tmp) / "empty-home"
            empty_home.mkdir()
            self.assertEqual(
                self.mod.detect_skill_dirs(home=empty_home),
                [empty_home / ".agents" / "skills"],
            )

    def test_build_tui_command_prefers_bun_and_resolves_git_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "demo-repo"
            sub = repo / "src"
            sub.mkdir(parents=True)

            def fake_runner(cmd, cwd=None):
                if cmd == ["git", "rev-parse", "--show-toplevel"]:
                    return make_proc(0, str(repo) + "\n")
                return make_proc(1)

            cmd = self.mod.build_tui_command(
                sub,
                runner=fake_runner,
                which=lambda name: "/usr/local/bin/bun" if name == "bun" else None,
            )
            self.assertEqual(cmd[0], "/usr/local/bin/bun")
            self.assertEqual(Path(cmd[1]), self.mod.TUI_ENTRY)
            self.assertEqual(cmd[2], str(repo.resolve()))

    def test_ensure_plugin_ready_installs_standalone_and_unloads_prior_dev_plugin(self):
        calls = []
        state: dict[str, dict[str, Any] | None] = {
            "plugin": {
                "pluginKey": "local.issue-autopilot",
                "isDev": True,
                "version": "0.2.1",
                "status": "running",
            }
        }

        def runner(cmd, cwd=None):
            calls.append(cmd)
            if cmd == ["orca", "plugin", "list", "--json"]:
                plugins = [state["plugin"]] if state["plugin"] else []
                return make_proc(0, json.dumps({"result": {"plugins": plugins}}))
            if cmd == ["orca", "plugin", "dev", "unload", "local.issue-autopilot"]:
                state["plugin"] = None
                return make_proc(0)
            if cmd == ["orca", "plugin", "install", str(self.mod.PLUGIN_DIR)]:
                return make_proc(1, stderr="Re-run with --approve ap1-standalone1234\n")
            if cmd == [
                "orca",
                "plugin",
                "install",
                str(self.mod.PLUGIN_DIR),
                "--approve",
                "ap1-standalone1234",
            ]:
                state["plugin"] = {
                    "pluginKey": "local.issue-autopilot",
                    "isDev": False,
                    "version": "0.2.1",
                    "status": "running",
                }
                return make_proc(0)
            raise AssertionError(f"Unexpected command: {cmd}")

        key = self.mod.ensure_plugin_ready(
            runner=runner,
            is_tty=True,
            input_fn=lambda _: "",
            dev_mode=False,
        )
        self.assertEqual(key, "local.issue-autopilot")

        self.assertIn(
            ["orca", "plugin", "dev", "unload", "local.issue-autopilot"], calls
        )
        self.assertIn(
            [
                "orca",
                "plugin",
                "install",
                str(self.mod.PLUGIN_DIR),
                "--approve",
                "ap1-standalone1234",
            ],
            calls,
        )

    def test_dev_mode_loads_bundled_plugin_over_older_dev_version(self):
        bundled = json.loads((self.mod.PLUGIN_DIR / "orca-plugin.json").read_text())[
            "version"
        ]
        plugin = {
            "pluginKey": "local.issue-autopilot",
            "isDev": True,
            "version": "0.0.1",
            "status": "running",
        }

        def runner(cmd, cwd=None):
            if cmd == ["orca", "plugin", "list", "--json"]:
                return make_proc(0, json.dumps({"result": {"plugins": [plugin]}}))
            self.assertEqual(
                cmd, ["orca", "plugin", "dev", "load", str(self.mod.PLUGIN_DIR)]
            )
            plugin["version"] = bundled
            return make_proc()

        self.assertEqual(
            self.mod.ensure_plugin_ready(runner=runner, dev_mode=True),
            "local.issue-autopilot",
        )
        self.assertEqual(plugin["version"], bundled)

    def test_ensure_plugin_ready_approves_interactively_when_pending_in_dev_mode(self):
        calls = []

        def fake_runner(cmd, cwd=None):
            calls.append(cmd)
            if cmd == ["orca", "plugin", "list", "--json"]:
                return make_proc(
                    0,
                    json.dumps(
                        {
                            "ok": True,
                            "result": {
                                "plugins": [
                                    {
                                        "pluginKey": "local.issue-autopilot",
                                        "status": "pending",
                                        "needsReconsent": True,
                                    }
                                ]
                            },
                        }
                    ),
                )
            if cmd == ["orca", "plugin", "enable", "local.issue-autopilot"]:
                return make_proc(
                    1,
                    stderr="Fingerprint: ap1-deadbeef1234\nNext step: approve",
                )
            if cmd == [
                "orca",
                "plugin",
                "enable",
                "local.issue-autopilot",
                "--approve",
                "ap1-deadbeef1234",
            ]:
                return make_proc(0, "enabled")
            raise AssertionError(f"Unexpected command: {cmd}")

        key = self.mod.ensure_plugin_ready(
            runner=fake_runner,
            is_tty=True,
            input_fn=lambda _: "",
            dev_mode=True,
        )
        self.assertEqual(key, "local.issue-autopilot")
        self.assertIn(
            [
                "orca",
                "plugin",
                "enable",
                "local.issue-autopilot",
                "--approve",
                "ap1-deadbeef1234",
            ],
            calls,
        )

    def test_ensure_plugin_ready_rejects_noninteractive_without_approval(self):
        def fake_runner(cmd, cwd=None):
            if cmd == ["orca", "plugin", "list", "--json"]:
                return make_proc(0, json.dumps({"ok": True, "result": {"plugins": []}}))
            if cmd == ["orca", "plugin", "install", str(self.mod.PLUGIN_DIR)]:
                return make_proc(1, stderr="Fingerprint: ap1-deadbeef1234\n")
            raise AssertionError(f"Unexpected command: {cmd}")

        with self.assertRaises(RuntimeError) as ctx:
            self.mod.ensure_plugin_ready(
                runner=fake_runner, is_tty=False, dev_mode=False
            )
        self.assertIn(
            f"orca plugin install {self.mod.PLUGIN_DIR} --approve ap1-deadbeef1234",
            str(ctx.exception),
        )

    def test_update_from_local_checkout_syncs_files_skills_and_refreshes_runtimes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            install_dir = tmp_path / "share"
            bin_dir = install_dir / "bin"
            skills_dir = tmp_path / "skills"
            rc = self.mod.main(
                [
                    "update",
                    "--source-from",
                    str(REPO_ROOT),
                    "--install-dir",
                    str(install_dir),
                    "--bin-dir",
                    str(bin_dir),
                    "--skills-dir",
                    str(skills_dir),
                    "--no-plugin",
                    "--no-refresh-runtimes",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((install_dir / "orca-plugin.json").is_file())
            name = "orca-autopilot.cmd" if os.name == "nt" else "orca-autopilot"
            self.assertTrue((bin_dir / name).is_file())
            self.assertTrue(
                (skills_dir / "github-issue-autopilot" / "SKILL.md").is_file()
            )

    def test_refresh_installed_runtimes_invokes_admin_script(self):
        calls = []

        def fake_runner(cmd, cwd=None):
            calls.append(cmd)
            return make_proc(
                0,
                json.dumps(
                    {
                        "status": "refreshed",
                        "installations": 2,
                        "repositories": ["a/b", "c/d"],
                    }
                ),
            )

        result = self.mod.refresh_installed_runtimes(REPO_ROOT, runner=fake_runner)
        self.assertEqual(result["installations"], 2)
        self.assertEqual(len(calls), 1)
        self.assertIn("refresh-runtimes", calls[0])
        self.assertIn("--all", calls[0])

    def test_http_get_bytes_uses_gh_auth_token_only_for_api_github(self):
        captured_requests = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int):
                return b'{"tag_name": "v0.9.0"}'

        def fake_urlopen(req, timeout=30):
            captured_requests.append((req.full_url, dict(req.header_items())))
            return FakeResponse()

        env = {
            k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                self.mod.shutil, "which", return_value="/usr/local/bin/gh"
            ),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                return_value=make_proc(0, stdout="test-gh-token"),
            ) as run_mock,
            mock.patch.object(self.mod, "_open_https", side_effect=fake_urlopen),
        ):
            self.mod._http_get_bytes(
                "https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest"
            )
            self.mod._http_get_bytes(
                "https://github.com/smarkettsai-png/orca-autopilot/releases/download/v0.9.0/file.tar.gz"
            )
            self.mod._http_get_bytes("https://objects.githubusercontent.com/some-asset")

        self.assertEqual(run_mock.call_count, 1)
        self.assertEqual(
            run_mock.call_args.args[0], ["/usr/local/bin/gh", "auth", "token"]
        )
        self.assertEqual(run_mock.call_args.kwargs.get("timeout"), 10)

        api_headers = {k.lower(): v for k, v in captured_requests[0][1].items()}
        gh_web_headers = {k.lower(): v for k, v in captured_requests[1][1].items()}
        obj_headers = {k.lower(): v for k, v in captured_requests[2][1].items()}
        self.assertEqual(api_headers.get("authorization"), "Bearer test-gh-token")
        self.assertNotIn("authorization", gh_web_headers)
        self.assertNotIn("authorization", obj_headers)

    def test_http_get_bytes_prefers_env_tokens_without_invoking_gh(self):
        captured_headers = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int):
                return b"{}"

        def fake_urlopen(req, timeout=30):
            captured_headers.append({k.lower(): v for k, v in req.header_items()})
            return FakeResponse()

        for env_key, env_val in (
            ("GITHUB_TOKEN", "env_github_tok"),
            ("GH_TOKEN", "env_gh_tok"),
        ):
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("GITHUB_TOKEN", "GH_TOKEN")
            }
            env[env_key] = env_val
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(self.mod.subprocess, "run") as run_mock,
                mock.patch.object(self.mod, "_open_https", side_effect=fake_urlopen),
            ):
                self.mod._http_get_bytes(
                    "https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest"
                )
                run_mock.assert_not_called()
            self.assertEqual(
                captured_headers[-1].get("authorization"), f"Bearer {env_val}"
            )

    def test_http_get_bytes_works_without_gh_auth(self):
        captured_headers = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int):
                return b"{}"

        def fake_urlopen(req, timeout=30):
            captured_headers.append({k.lower(): v for k, v in req.header_items()})
            return FakeResponse()

        env = {
            k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")
        }

        # Case 1: gh not installed
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(self.mod.shutil, "which", return_value=None),
            mock.patch.object(self.mod, "_open_https", side_effect=fake_urlopen),
        ):
            self.mod._http_get_bytes(
                "https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest"
            )
        self.assertNotIn("authorization", captured_headers[-1])

        # Case 2: gh auth token returns non-zero (not logged in)
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                self.mod.shutil, "which", return_value="/usr/local/bin/gh"
            ),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                return_value=make_proc(1, stderr="not logged in"),
            ),
            mock.patch.object(self.mod, "_open_https", side_effect=fake_urlopen),
        ):
            self.mod._http_get_bytes(
                "https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest"
            )
        self.assertNotIn("authorization", captured_headers[-1])

        # Case 3: gh auth token times out
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(
                self.mod.shutil, "which", return_value="/usr/local/bin/gh"
            ),
            mock.patch.object(
                self.mod.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(
                    cmd=["gh", "auth", "token"], timeout=10
                ),
            ),
            mock.patch.object(self.mod, "_open_https", side_effect=fake_urlopen),
        ):
            self.mod._http_get_bytes(
                "https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest"
            )
        self.assertNotIn("authorization", captured_headers[-1])

    def test_http_get_bytes_403_rate_limit_error_is_actionable_and_hides_token(self):
        secret = "gho_super_secret_should_never_leak"
        err = urllib.error.HTTPError(
            url="https://api.github.com/repos/smarkettsai-png/orca-autopilot/releases/latest",
            code=403,
            msg="rate limit exceeded",
            hdrs=Message(),
            fp=io.BytesIO(b""),  # Python 3.9: fp=None leaves err.url unset
        )
        env = {
            k: v for k, v in os.environ.items() if k not in ("GITHUB_TOKEN", "GH_TOKEN")
        }
        env["GITHUB_TOKEN"] = secret
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(self.mod, "_open_https", side_effect=err),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self.mod._http_get_bytes(err.url)
        message = str(ctx.exception)
        self.assertIn("gh auth login", message)
        self.assertIn("GITHUB_TOKEN", message)
        self.assertNotIn(secret, message)

    def test_resolve_latest_release_tag_via_redirect_enforces_https_github(self):
        class FakeOpener:
            def __init__(self, location: str):
                self.location = location

            def open(self, req, timeout=30):
                headers = Message()
                headers["Location"] = self.location
                raise urllib.error.HTTPError(
                    url=req.full_url,
                    code=302,
                    msg="Found",
                    hdrs=headers,
                    fp=None,
                )

        with mock.patch.object(
            self.mod.urllib.request,
            "build_opener",
            return_value=FakeOpener(
                "https://github.com/smarkettsai-png/orca-autopilot/releases/tag/v0.9.2"
            ),
        ):
            tag = self.mod._resolve_latest_release_tag_via_redirect(
                "smarkettsai-png/orca-autopilot"
            )
            self.assertEqual(tag, "v0.9.2")

        insecure_url = "http://github.com/smarkettsai-png/orca-autopilot"
        with (
            mock.patch.object(
                self.mod.urllib.request,
                "build_opener",
                return_value=FakeOpener(f"{insecure_url}/releases/tag/v0.9.2"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.mod._resolve_latest_release_tag_via_redirect(
                "smarkettsai-png/orca-autopilot"
            )

    def test_build_tui_command_forwards_custom_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "demo-repo"
            repo.mkdir()

            cmd = self.mod.build_tui_command(
                repo,
                runner=lambda *a, **kw: make_proc(0, str(repo) + "\n"),
                which=lambda name: "/usr/local/bin/bun" if name == "bun" else None,
                title="  我的看板  ",
            )
            self.assertEqual(cmd[-2:], ["--title", "我的看板"])

            args = self.mod.parse_args(["--title", "控制台 A"])
            self.assertEqual(args.title, "控制台 A")


class InstallerUpdateTests(unittest.TestCase):
    repo = "smarkettsai-png/orca-autopilot"
    signer = ".github/workflows/release.yml"
    tag = "v9.0.0"
    archive_name = f"github-issue-workflow-full-{tag}.tar.gz"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # resolve(): CI temp paths are 8.3 short names; the code sees long ones.
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "GITHUB_TOKEN": "test-token",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.mod = load_script(SCRIPT_PATH, "orca_autopilot_update_test")
        self.install = self.root / "install"
        self.bin = self.root / "bin"
        self.skills = self.root / "skills"
        self.source = self.root / "source"
        config_dir = self.source / "github-issue-workflow-update"
        config_dir.mkdir(parents=True)
        self.identity = config_dir / "release-source.json"
        self.identity.write_text(
            json.dumps({"repository": self.repo, "signer_workflow": self.signer})
        )
        self.mod.REPO_ROOT = self.source
        self.mod.DEFAULT_INSTALL_DIR = self.install
        self.manifest = self.install / "orca-plugin.json"
        self.install.mkdir()
        self.manifest.write_text('{"version":"1.0.0"}')
        self.bin.mkdir()
        self.shims = [
            self.bin / (name + (".cmd" if os.name == "nt" else ""))
            for name in ("orca-autopilot", "orca-board")
        ]
        for path in self.shims:
            path.write_text("previous shim")
        self.old_skill = self.skills / "github-issue-autopilot" / "SKILL.md"
        self.old_skill.parent.mkdir(parents=True)
        self.old_skill.write_text("previous skill")
        members = {
            "orca-plugin.json": b'{"version":"9.0.0"}',
            "orca-plugin/src/tui/app.ts": b"// fixture",
            "scripts/orca-autopilot": b"# fixture",
            **{f"{name}/SKILL.md": b"new skill" for name in self.mod.MANAGED_SKILLS},
        }
        bundle = io.BytesIO()
        with tarfile.open(fileobj=bundle, mode="w:gz") as tar:
            for name, data in members.items():
                info = tarfile.TarInfo(f"release/{name}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.archive = bundle.getvalue()
        self.digest = hashlib.sha256(self.archive).hexdigest()
        self.gh = FakeGh(
            self.root / "fake", {"attestation verify": self.attestation(self.digest)}
        )
        self.repo_in_url = self.repo
        self.asset_host = "github.com"
        self.requested: list[str] = []
        self.args = [
            "update",
            "--install-dir",
            str(self.install),
            "--bin-dir",
            str(self.bin),
            "--skills-dir",
            str(self.skills),
            "--no-plugin",
            "--no-refresh-runtimes",
        ]

    @staticmethod
    def attestation(digest: str):
        return [
            {
                "verificationResult": {
                    "statement": {
                        "subject": [
                            {"digest": {"sha256": digest}},
                        ]
                    }
                }
            }
        ]

    def urlopen(self, request: urllib.request.Request, timeout: int = 30):
        url = request.full_url
        self.requested.append(url)
        if url.endswith("/releases/latest"):
            prefix = f"https://{self.asset_host}/{self.repo_in_url}/releases/download/{self.tag}/"
            return io.BytesIO(
                json.dumps(
                    {
                        "tag_name": self.tag,
                        "assets": [
                            {"name": name, "browser_download_url": prefix + name}
                            for name in (
                                self.archive_name,
                                self.archive_name + ".sha256",
                            )
                        ],
                    }
                ).encode()
            )
        if url.endswith(self.archive_name + ".sha256"):
            return io.BytesIO(f"{self.digest}  {self.archive_name}\n".encode())
        if url.endswith(self.archive_name):
            return io.BytesIO(self.archive)
        self.fail(f"unexpected request {url}")

    def run_update(self, *, gh: bool = True) -> tuple[int, str]:
        with (
            mock.patch.object(self.mod, "_open_https", side_effect=self.urlopen),
            mock.patch.object(
                self.mod.shutil, "which", return_value=self.gh.cli if gh else None
            ),
            mock.patch("sys.stderr", new_callable=io.StringIO) as errors,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            return self.mod.main(self.args), errors.getvalue()

    def assert_previous_installation(self):
        self.assertEqual(json.loads(self.manifest.read_text())["version"], "1.0.0")
        self.assertEqual(self.old_skill.read_text(), "previous skill")
        self.assertTrue(all(path.read_text() == "previous shim" for path in self.shims))
        self.assertFalse(list(self.root.rglob("*.new-*")))

    def assert_rejected(self, diagnostic: str, *, gh: bool = True):
        status, error = self.run_update(gh=gh)
        self.assertNotEqual(status, 0, error)
        self.assertIn(diagnostic, error)
        self.assert_previous_installation()
        self.assertFalse(list(self.root.rglob("*.old-*")))

    def test_null_fork_refuses_network_update(self):
        self.identity.write_text(
            json.dumps({"repository": None, "signer_workflow": self.signer})
        )
        self.assert_rejected("release-source.json")
        self.assertEqual(self.requested, [])

    def test_upstream_asset_rejected(self):
        self.repo_in_url = "/".join(("Niall-Young", "orca-autopilot"))
        self.assert_rejected("asset URL")
        self.assertEqual(len(self.requested), 1)

    def test_checksum_mismatch_rejected_before_attestation(self):
        self.digest = "0" * 64
        self.assert_rejected("SHA-256")
        self.assertEqual(self.gh.calls(), [])

    def test_403_falls_back_to_fork_release_redirect(self):
        original = self.urlopen

        def forbidden(request: urllib.request.Request, *, timeout: int):
            if request.full_url.endswith("/releases/latest"):
                raise urllib.error.HTTPError(
                    request.full_url,
                    403,
                    "rate limit exceeded",
                    Message(),
                    None,
                )
            return original(request, timeout)

        with (
            mock.patch.object(self, "urlopen", side_effect=forbidden),
            mock.patch.object(
                self.mod.urllib.request,
                "build_opener",
            ) as opener,
        ):
            opener.return_value.open.side_effect = urllib.error.HTTPError(
                f"https://github.com/{self.repo}/releases/latest",
                302,
                "Found",
                Message(),
                None,
            )
            headers = opener.return_value.open.side_effect.headers
            headers["Location"] = (
                f"https://github.com/{self.repo}/releases/tag/{self.tag}"
            )
            self.assertEqual(self.run_update(), (0, ""))
            opener.return_value.open.assert_called_once()
        self.assertTrue(
            self.requested[0].startswith(f"https://github.com/{self.repo}/")
        )

    def test_checksum_ok_no_attestation_rejected(self):
        self.gh.set({"attestation verify": []})
        self.assert_rejected("attestation")

    def test_wrong_signer_rejected(self):
        self.gh.set({"attestation verify": {"exit_code": 1}})
        self.assert_rejected("attestation")

    def test_digest_mismatch_rejected(self):
        self.gh.set({"attestation verify": self.attestation("0" * 64)})
        self.assert_rejected("attestation")

    def test_gh_timeout_rejected(self):
        with mock.patch.object(
            self.mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 120)
        ) as run:
            self.assert_rejected("attestation")
            self.assertEqual(run.call_args.kwargs["timeout"], 120)

    def test_gh_missing_rejected(self):
        self.assert_rejected("gh", gh=False)

    def test_download_stream_aborts_over_limit(self):
        with mock.patch.object(self.mod, "MAX_DOWNLOAD_BYTES", 16, create=True):
            self.assert_rejected("download limit")

    def test_extract_limit_before_change(self):
        for setting, limit in (
            ("MAX_UNCOMPRESSED_BYTES", 1),
            ("MAX_ARCHIVE_MEMBERS", 1),
        ):
            with (
                self.subTest(setting=setting),
                mock.patch.object(self.mod, setting, limit, create=True),
            ):
                self.assert_rejected("archive limit")

    def test_concurrent_lock_refused(self):
        lock = self.home / ".orca-autopilot" / "update.lock"
        lock.mkdir(parents=True)
        owner = lock / "owner.json"
        owner.write_text(
            json.dumps(
                {
                    "pid": 123,
                    "host": "another-host",
                    "tool": "skill updater",
                    "started": "now",
                }
            )
        )
        self.assert_rejected("another-host")
        self.assertTrue(owner.is_file())

    def test_fork_asset_accepted_and_installed(self):
        for _ in range(2):
            status, error = self.run_update()
            self.assertEqual(status, 0, error)
            self.assertEqual(json.loads(self.manifest.read_text())["version"], "9.0.0")
            self.assertTrue(all(path.exists() for path in self.shims))
        calls = self.gh.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0]["argv"][3:],
            [
                "--repo",
                self.repo,
                "--signer-workflow",
                f"{self.repo}/{self.signer}",
                "--source-ref",
                "refs/tags/v9.0.0",
                "--format",
                "json",
            ],
        )
        self.assertTrue(
            self.requested[0].startswith(f"https://api.github.com/repos/{self.repo}/")
        )
        self.assertFalse(list(self.root.rglob("*.old-*")))
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_failed_swap_restores_standalone_and_shims(self):
        rename = os.replace

        def fail_last_shim(src: Path, dst: Path):
            if Path(dst) == self.shims[-1] and ".new-" in Path(src).name:
                raise OSError("shim swap failed")
            rename(src, dst)

        with mock.patch.object(self.mod.os, "replace", side_effect=fail_last_shim):
            self.assert_rejected("shim swap failed")
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_rename_back_failure_keeps_old_dir(self):
        rename = os.replace
        backup = self.install.with_name(f"{self.install.name}.old-{os.getpid()}")

        def fail_rollback(src: Path, dst: Path):
            failed_swap = Path(dst) == self.shims[-1] and ".new-" in Path(src).name
            if failed_swap or Path(src) == backup:
                raise OSError("rename failed")
            rename(src, dst)

        with mock.patch.object(self.mod.os, "replace", side_effect=fail_rollback):
            status, error = self.run_update()
        self.assertNotEqual(status, 0, error)
        self.assertIn(str(backup), error)
        self.assertEqual(
            json.loads((backup / "orca-plugin.json").read_text())["version"], "1.0.0"
        )
        self.assertTrue(all(path.read_text() == "previous shim" for path in self.shims))
        self.assertFalse(list(self.root.rglob("*.new-*")))
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_redirect_drops_authorization(self):
        url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        test = self
        target = "https://objects.githubusercontent.com/release"

        class FakeOpener:
            def __init__(self, handler: urllib.request.HTTPRedirectHandler):
                self.handler = handler

            def open(self, request: urllib.request.Request, *, timeout: int):
                test.assertEqual(
                    request.get_header("Authorization"), "Bearer test-token"
                )
                redirected = self.handler.redirect_request(
                    request,
                    io.BytesIO(),
                    302,
                    "Found",
                    HTTPMessage(),
                    target,
                )
                assert redirected is not None
                test.assertIsNone(redirected.get_header("Authorization"))
                return io.BytesIO(b"{}")

        with mock.patch.object(urllib.request, "build_opener", side_effect=FakeOpener):
            self.assertEqual(self.mod._http_get_bytes(url), b"{}")
            target = "http://objects.githubusercontent.com/release"
            with self.assertRaisesRegex(RuntimeError, "HTTPS"):
                self.mod._http_get_bytes(url)
            upstream = "/".join(("Niall-Young", "orca-autopilot"))
            target = f"https://github.com/{upstream}/releases/latest"
            with self.assertRaisesRegex(RuntimeError, "upstream"):
                self.mod._http_get_bytes(url)

    def test_downgrade_rejected(self):
        self.manifest.write_text('{"version":"10.0.0"}')
        status, error = self.run_update()
        self.assertNotEqual(status, 0, error)
        self.assertIn("downgrade", error)
        self.assertEqual(json.loads(self.manifest.read_text())["version"], "10.0.0")
        self.assertEqual(len(self.requested), 1)

    def test_foreign_asset_url_rejected(self):
        self.asset_host = "example.test"
        self.assert_rejected("asset URL")
        self.assertEqual(len(self.requested), 1)

    def test_missing_bun_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "https://bun.sh"):
            self.mod.resolve_tui_runtime(
                which=lambda name: "old-runtime" if name == "node" else None
            )

    @unittest.skipUnless(os.name == "nt", "Windows command shim")
    def test_windows_shim_forwards_args(self):
        echo = self.root / "space dir" / "echo_argv.py"
        echo.parent.mkdir()
        shutil.copyfile(REPO_ROOT / "tests" / "echo_argv.py", echo)
        (shim,) = self.mod.install_cli(self.bin, echo, names=("echo-test",))
        self.assertEqual(shim.suffix, ".cmd")
        argv = ["space separated", "看板", "two words 看板"]
        proc = subprocess.run(
            [str(shim), *argv], capture_output=True, check=True, timeout=15
        )
        self.assertEqual(json.loads(proc.stdout), argv)


if __name__ == "__main__":
    unittest.main()
