"""Exercise the platform contract through real subprocesses and native shells."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import FakeGh, FakeOrca, load_script

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PLATFORM_PATH = ROOT / "github-issue-autopilot" / "scripts" / "orca_platform.py"
platform = load_script(PLATFORM_PATH, "orca_platform")


class OrcaPlatformTest(unittest.TestCase):
    def test_scheduled_command_round_trips_through_native_shells(self) -> None:
        args = ["a b", "王 小明", "--flag=v"]
        argv = [sys.executable, str(HERE / "echo_argv.py"), *args]
        command = platform.scheduled_command(argv)
        if platform.IS_WINDOWS:
            cmd = os.environ.get("COMSPEC") or "cmd.exe"
            ps = shutil.which("powershell")
            self.assertIsNotNone(ps, "Windows PowerShell is required for this test")
            assert ps is not None
            # Give each shell the invocation syntax it needs for a quoted executable.
            runners: list[str | list[str]] = [
                f'"{cmd}" /d /s /c "{command}"',
                [ps, "-NoProfile", "-Command", f"& {command}"],
            ]
        else:
            runners = [["/bin/sh", "-c", command]]
        for runner in runners:
            with self.subTest(runner=runner):
                result = subprocess.run(
                    runner,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=15,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), args)

    def test_windows_scheduled_command_rejects_unsafe_characters(self) -> None:
        with patch.object(platform, "IS_WINDOWS", True):
            for char in '"%!\r\n\x00':
                with (
                    self.subTest(char=repr(char)),
                    self.assertRaises(
                        platform.UnsafeCommandArgument,
                    ),
                ):
                    platform.scheduled_command(["executor", "a" + char + "b"])

    def test_shell_argv(self) -> None:
        command = "echo a & echo b"
        with patch.object(platform, "IS_WINDOWS", False):
            self.assertEqual(platform.shell_argv(command), ["/bin/sh", "-c", command])
        with (
            patch.object(platform, "IS_WINDOWS", True),
            patch.dict(
                os.environ,
                {"COMSPEC": "fixture-cmd"},
            ),
        ):
            expected = ["fixture-cmd", "/d", "/s", "/c", command]
            self.assertEqual(platform.shell_argv(command), expected)

    def test_process_alive_handles_current_and_reaped_processes(self) -> None:
        self.assertIs(platform.process_alive(os.getpid()), True)
        child = subprocess.run([sys.executable, "-c", "pass"], timeout=10, check=True)
        self.assertEqual(child.returncode, 0)
        with subprocess.Popen([sys.executable, "-c", "pass"]) as process:
            process.wait(timeout=10)
            if platform.IS_WINDOWS:
                # The Popen handle can keep the exited process object available.
                self.assertIs(platform.process_alive(process.pid), False)
            else:
                self.assertIn(platform.process_alive(process.pid), (False, None))

    def test_lock_is_exclusive_and_freed_when_its_process_dies(self) -> None:
        holder = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "import orca_platform; lock = orca_platform.try_lock(Path(sys.argv[2])); "
            "print(lock is not None, flush=True); sys.stdin.read()"
        )
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "coordinator.lock"
            argv = [sys.executable, "-c", holder, str(PLATFORM_PATH.parent), str(path)]
            with subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as process:
                assert process.stdout is not None
                self.assertEqual(process.stdout.readline().strip(), "True")
                self.assertIsNone(platform.try_lock(path))
                process.kill()
                process.wait(timeout=10)
            lock = platform.try_lock(path)
            self.assertIsNotNone(lock)
            assert lock is not None
            lock.close()

    def test_orca_target_sanitizes_env_without_mutating_it(self) -> None:
        target = platform.OrcaTarget("fixture-orca", "posix")
        base = {
            "ORCA_ENVIRONMENT": "test-env",
            "ORCA_PAIRING_CODE": "test-pair",
            "ORCA_CLI_COMMAND": "fixture-orca",
            "PATH": "fixture-path",
        }
        self.assertEqual(
            target.env(base),
            {"ORCA_CLI_COMMAND": "fixture-orca", "PATH": "fixture-path"},
        )
        self.assertEqual(base["ORCA_ENVIRONMENT"], "test-env")
        self.assertEqual(
            target.argv("worktree", "list"),
            ["fixture-orca", "worktree", "list", "--json"],
        )

    def test_orca_cli_precedence_and_host_identity(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(platform.resolve_orca_cli("configured"), "configured")
            default = "orca-ide" if sys.platform.startswith("linux") else "orca"
            self.assertEqual(platform.resolve_orca_cli(None), default)
        with patch.dict(os.environ, {"ORCA_CLI_COMMAND": "runtime-cli"}):
            self.assertEqual(platform.resolve_orca_cli("configured"), "runtime-cli")
        identity = f"{socket.gethostname()}|{sys.platform}"
        self.assertEqual(platform.host_identity(), identity)

    def test_worktree_id_preserves_execution_host_path(self) -> None:
        path = "/srv/orca-fixture/repo::feature"
        parsed = platform.WorktreeId.parse("repo-id::" + path)
        self.assertEqual((parsed.repo_id, parsed.path), ("repo-id", path))
        with self.assertRaises(ValueError):
            platform.WorktreeId.parse("missing-separator")

    def test_same_path_uses_requested_style(self) -> None:
        windows_path = r"D:\Orca Fixture\repo"
        mixed_path = "d:/orca fixture/repo"
        self.assertTrue(platform.same_path(windows_path, mixed_path, "windows"))
        self.assertTrue(
            platform.same_path("/srv/fixture/./repo", "/srv/fixture/repo", "posix")
        )
        self.assertFalse(
            platform.same_path("/srv/fixture/Repo", "/srv/fixture/repo", "posix")
        )


class ContractHarnessTest(unittest.TestCase):
    def test_check_unit_runs_from_script_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            root = sandbox / "worktree"
            script = root / "scripts" / "check.py"
            script.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "scripts" / "check.py", script)
            tests = root / "tests"
            fixtures = tests / "fixtures"
            fixtures.mkdir(parents=True)
            (fixtures / "ownership.json").write_text(
                json.dumps(
                    {
                        "U1": {
                            "owned_paths": [],
                            "gate_test_files": [
                                {"path": "tests/test_worktree_root.py", "new": True},
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            (root / "worktree-marker").touch()
            sentinel = (
                "from pathlib import Path\nimport unittest\n\n"
                "class Sentinel(unittest.TestCase):\n"
                "    def test_U1_only_this_worktree(self):\n"
                "        self.assertTrue(Path('worktree-marker').is_file())\n"
            )
            for name in ("test_worktree_root.py", "test_portability_scan.py"):
                (tests / name).write_text(sentinel, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(script.relative_to(sandbox)), "--unit", "U1"],
                cwd=sandbox,
                capture_output=True,
                encoding="utf-8",
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout.count("Ran 1 test in "), 2, result.stdout)

    def test_fake_orca_records_env_and_enforces_host_and_flags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            scenario = {"worktree list": "remote_runtime_unavailable"}
            fake = FakeOrca(Path(directory), scenario)
            with patch.dict(os.environ, {"FAKE_ORCA_HOST": "server-a"}):
                created = self._invoke(
                    fake.cli,
                    "automations",
                    "create",
                    "--name",
                    "王 小明",
                    "--fresh-session",
                    "--precheck-timeout",
                    "60",
                )
                self.assertEqual(created.returncode, 0, created.stderr)
                automation = json.loads(created.stdout)["result"]["automation"]
                self.assertEqual(automation["name"], "王 小明")
                self.assertIs(automation["reuseSession"], False)
                self.assertEqual(automation["precheckTimeout"], 60)
                identifier = automation["id"]
                invalid = self._invoke(
                    fake.cli, "automations", "show", identifier, "--disabled"
                )
                self.assertEqual(invalid.returncode, 2)
                self.assertEqual(
                    json.loads(invalid.stdout)["error"]["code"], "invalid_argument"
                )
            with patch.dict(
                os.environ,
                {"FAKE_ORCA_HOST": "server-b", "ORCA_ENVIRONMENT": "fixture-env"},
            ):
                absent = self._invoke(fake.cli, "automations", "show", identifier)
                unavailable = self._invoke(fake.cli, "worktree", "list", "--json")
            self.assertEqual(absent.returncode, 1)
            self.assertEqual(json.loads(absent.stdout)["error"]["code"], "not_found")
            self.assertEqual(unavailable.returncode, 1)
            self.assertEqual(
                json.loads(unavailable.stdout)["error"]["code"],
                "remote_runtime_unavailable",
            )
            self.assertEqual(fake.calls()[-1]["env"]["ORCA_ENVIRONMENT"], "fixture-env")
            with patch.dict(os.environ, {"FAKE_ORCA_HOST": "server-a"}):
                edited = self._invoke(
                    fake.cli, "automations", "edit", identifier, "--disabled"
                )
                self.assertEqual(edited.returncode, 0, edited.stderr)
                shown = self._invoke(fake.cli, "automations", "show", identifier)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                state = json.loads(shown.stdout)["result"]["automation"]
                self.assertIs(state["enabled"], False)
                removed = self._invoke(fake.cli, "automations", "remove", identifier)
                self.assertEqual(removed.returncode, 0, removed.stderr)
                gone = self._invoke(fake.cli, "automations", "show", identifier)
                self.assertEqual(gone.returncode, 1)

    def test_fake_gh_can_advance_head_after_check_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = FakeGh(
                Path(directory),
                {
                    "current_head": "old-head",
                    "checks": {
                        "old-head": {
                            "status": {
                                "stdout": {"state": "success"},
                                "next_head": "new-head",
                            }
                        }
                    },
                },
            )
            endpoint = "repos/fixture/repo/commits/old-head/status"
            checked = self._invoke(fake.cli, "api", endpoint)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(json.loads(checked.stdout), {"state": "success"})
            merge = self._invoke(
                fake.cli, "pr", "merge", "1", "--match-head-commit", "old-head"
            )
            self.assertEqual(merge.returncode, 1)
            self.assertEqual(fake.calls()[0]["argv"], ["api", endpoint])

    @staticmethod
    def _invoke(cli: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [cli, *args], capture_output=True, encoding="utf-8", timeout=10, check=False
        )
