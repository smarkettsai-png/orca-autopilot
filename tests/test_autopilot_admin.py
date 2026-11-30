from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

from support import FakeOrca, load_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "github-issue-autopilot" / "scripts" / "autopilot_admin.py"
ADMIN = load_script(SCRIPT, "autopilot_admin")
PLATFORM = ADMIN.orca_platform


class AutopilotAdminTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        environment = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "USERPROFILE": str(self.root),
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("ORCA_CLI_COMMAND", "FAKE_ORCA_HOST"):
            os.environ.pop(name, None)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(
            ["git", "-C", str(self.repo), "init", "-b", "main"],
            check=True,
            stdout=subprocess.PIPE,
        )

    def fake_orca(self) -> FakeOrca:
        return FakeOrca(
            self.root / "cli",
            {
                "status": {"result": {"runtime": {"state": "ready"}}},
                "repo show": {"result": {"repo": {"path": str(self.repo)}}},
                "terminal list": {"result": {"terminals": []}},
                "terminal create": {"result": {"terminal": {"handle": "coordinator"}}},
            },
        )

    def create_fake_installation(
        self, *, enabled: bool = False
    ) -> tuple[FakeOrca, Path, Path]:
        fake = self.fake_orca()
        path, config, _ = self.runtime_refresh_fixture()
        config["orca"]["cli"] = fake.cli
        config["automation"] = {"id": "auto-1", "created_on": PLATFORM.host_identity()}
        config["unknown_key"] = ["preserve this"]
        path.write_text(json.dumps(config), encoding="utf-8")
        automation = ADMIN.expected_automation(config, path, enabled=enabled)
        previous = {
            "id": "auto-1",
            "reuseSession": False,
            "name": automation["name"],
            "trigger": automation["trigger"],
            "prompt": automation["prompt"],
            "provider": automation["provider"],
            "precheck": automation["precheck"],
            "workspace": automation["workspace"],
            "precheckTimeout": automation["precheck_timeout_seconds"],
            "workspaceMode": automation["workspace_mode"],
            "missedRunGraceMinutes": automation["missed_run_grace_minutes"],
            "enabled": enabled,
        }
        (Path(fake.cli).parent / "orca-automations.json").write_text(
            json.dumps({"hosts": {fake.host: {"auto-1": previous}}}), encoding="utf-8"
        )
        runtime = path.parent / "runtime"
        runtime.mkdir()
        for name in ("autopilot_admin.py", "issue_watcher.py"):
            (runtime / name).write_text(f"old {name}", encoding="utf-8")
        return fake, path, runtime

    @contextmanager
    def fake_transport(self, fake: FakeOrca) -> Iterator[None]:
        # Bypass the C2 batch shim for nested quotes in Windows scheduler arguments.
        run = subprocess.run
        fake_script = Path(fake.cli).with_name("fake_orca_cli.py")

        def invoke(
            argv: list[str],
            *,
            cwd: Path | None,
            env: Mapping[str, str],
            check: bool,
            capture_output: bool,
            encoding: str,
            timeout: float,
        ) -> subprocess.CompletedProcess[str]:
            if argv[0] == fake.cli:
                argv = [sys.executable, str(fake_script), *argv[1:]]
            return run(
                argv,
                cwd=cwd,
                env=env,
                check=check,
                capture_output=capture_output,
                encoding=encoding,
                timeout=timeout,
            )

        with mock.patch.object(ADMIN.subprocess, "run", side_effect=invoke):
            yield

    def test_refresh_installs_all_runtime_files(self) -> None:
        fake, path, runtime = self.create_fake_installation()
        original = path.read_bytes()
        updater_lock = self.root / ".orca-autopilot" / "update.lock"
        updater_lock.mkdir(parents=True)
        with self.fake_transport(fake):
            for _ in range(2):
                self.assertEqual("refreshed", ADMIN.refresh_runtimes()["status"])
        self.assertEqual(
            set(PLATFORM.RUNTIME_FILES), {item.name for item in runtime.iterdir()}
        )
        for name in PLATFORM.RUNTIME_FILES:
            self.assertEqual(
                SCRIPT.with_name(name).read_bytes(), (runtime / name).read_bytes()
            )
        self.assertEqual(original, path.read_bytes())
        self.assertEqual([runtime], list(path.parent.glob("runtime*")))

    def test_refresh_failure_restores_files_and_schedule(self) -> None:
        fake, path, runtime = self.create_fake_installation(enabled=True)
        original = path.read_bytes()
        state = Path(fake.cli).with_name("orca-automations.json")
        previous = json.loads(state.read_text(encoding="utf-8"))
        (runtime / "old-only").write_text("previous directory", encoding="utf-8")
        with (
            self.fake_transport(fake),
            mock.patch.object(ADMIN, "ensure_coordinator") as ensure,
        ):

            def fail_once(_path: Path, *, pause_missing: bool = True) -> dict[str, str]:
                if ensure.call_count == 1:
                    self.assertTrue(pause_missing)
                    self.assertFalse((runtime / "old-only").exists())
                    self.assertEqual(
                        set(PLATFORM.RUNTIME_FILES),
                        {file.name for file in runtime.iterdir()},
                    )
                    raise ADMIN.AdminError("coordinator startup failed")
                self.assertFalse(pause_missing)
                return {"status": "running"}

            ensure.side_effect = fail_once
            with self.assertRaisesRegex(
                ADMIN.AdminError, "rolled back: coordinator startup failed"
            ):
                ADMIN.refresh_runtimes()
        self.assertEqual(
            "previous directory", (runtime / "old-only").read_text(encoding="utf-8")
        )
        self.assertEqual(
            "old issue_watcher.py",
            (runtime / "issue_watcher.py").read_text(encoding="utf-8"),
        )
        self.assertFalse((runtime / "orca_platform.py").exists())
        self.assertEqual(previous, json.loads(state.read_text(encoding="utf-8")))
        self.assertEqual(original, path.read_bytes())
        self.assertEqual([runtime], list(path.parent.glob("runtime*")))
        self.assertEqual(2, ensure.call_count)

    def test_later_runtime_rename_failure_restores_both_repositories(self) -> None:
        fake, config_path, first_runtime = self.create_fake_installation(enabled=False)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["repositories"][0].update(
            repository="owner/other",
            repository_id="R_two",
        )
        config["automation"]["id"] = config["scheduler"]["automation_id"] = "auto-2"
        second_path = Path(ADMIN.build_paths("R_two")["config"])
        second_runtime = second_path.parent / "runtime"
        second_runtime.mkdir(parents=True)
        second_path.write_text(json.dumps(config), encoding="utf-8")
        (second_runtime / "issue_watcher.py").write_bytes(b"other watcher")
        state = Path(fake.cli).with_name("orca-automations.json")
        previous = json.loads(state.read_text(encoding="utf-8"))
        rows = previous["hosts"][fake.host]
        rows["auto-2"] = {**rows["auto-1"], "id": "auto-2", "trigger": "hourly"}
        state.write_text(json.dumps(previous), encoding="utf-8")
        swapped, failing = sorted((first_runtime, second_runtime))
        rename = Path.rename

        def fail_second_swap(source: Path, target: Path) -> Path:
            if target == failing and source.name.startswith("runtime.new-"):
                self.assertTrue((swapped / "orca_platform.py").is_file())
                raise OSError("fixture rename failed")
            return rename(source, target)

        with (
            self.fake_transport(fake),
            mock.patch.object(
                Path,
                "rename",
                autospec=True,
                side_effect=fail_second_swap,
            ),
            self.assertRaisesRegex(
                ADMIN.AdminError,
                "rolled back: fixture rename failed",
            ),
        ):
            ADMIN.refresh_runtimes()
        self.assertEqual(previous, json.loads(state.read_text(encoding="utf-8")))
        self.assertEqual(
            b"other watcher",
            (second_runtime / "issue_watcher.py").read_bytes(),
        )
        self.assertEqual(
            b"old issue_watcher.py",
            (first_runtime / "issue_watcher.py").read_bytes(),
        )
        for runtime in (first_runtime, second_runtime):
            self.assertEqual([runtime], list(runtime.parent.glob("runtime*")))
            self.assertFalse((runtime / "orca_platform.py").exists())

    def test_refresh_preserves_enabled_state_when_workspace_is_missing(self) -> None:
        fake, path, runtime = self.create_fake_installation(enabled=True)
        state = Path(fake.cli).with_name("orca-automations.json")
        previous = json.loads(state.read_text(encoding="utf-8"))
        config = json.loads(path.read_text(encoding="utf-8"))
        config["repositories"][0]["repo_path"] = str(self.root / "deleted")
        path.write_text(json.dumps(config), encoding="utf-8")
        with (
            self.fake_transport(fake),
            self.assertRaisesRegex(ADMIN.AdminError, "rolled back"),
        ):
            ADMIN.refresh_runtimes()
        self.assertEqual(previous, json.loads(state.read_text(encoding="utf-8")))
        self.assertFalse((runtime / "orca_platform.py").exists())

    def test_mutations_refused_on_other_host(self) -> None:
        fake, path, _ = self.create_fake_installation()
        config = json.loads(path.read_text(encoding="utf-8"))
        config["automation"]["created_on"] = "creating-host|linux"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.fake_transport(fake):
            for action in (
                lambda: ADMIN.stop(repository_id="R_one"),
                lambda: ADMIN.uninstall(repository_id="R_one"),
                ADMIN.refresh_runtimes,
                lambda: ADMIN.ensure_coordinator(path),
            ):
                with (
                    self.subTest(action=action),
                    self.assertRaisesRegex(ADMIN.AdminError, "creating-host"),
                ):
                    action()
            health = ADMIN.scheduler_health(path)
        self.assertIn("creating-host", " ".join(health["errors"]))
        self.assertEqual([], fake.calls())

    def test_show_uses_only_global_flags(self) -> None:
        fake, path, _ = self.create_fake_installation(enabled=True)
        config = json.loads(path.read_text(encoding="utf-8"))
        del config["scheduler"]["automation_id"]
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.fake_transport(fake):
            health = ADMIN.scheduler_health(path)
        self.assertTrue(health["ok"], health)
        self.assertEqual(
            [["automations", "show", "auto-1", "--json"]],
            [call["argv"] for call in fake.calls()],
        )

    def test_precheck_accepts_spaces_and_non_ascii_paths(self) -> None:
        path = self.root / "王 小明" / "autopilot.json"
        with mock.patch.object(PLATFORM, "IS_WINDOWS", True):
            actual = ADMIN.scheduler_command(path, "automation-precheck")
            expected = PLATFORM.scheduled_command(
                [
                    sys.executable,
                    str(path.parent / "runtime" / "autopilot_admin.py"),
                    "automation-precheck",
                    "--config",
                    str(path),
                ]
            )
        self.assertEqual(expected, actual)

    def test_precheck_rejects_quote_on_windows(self) -> None:
        with (
            mock.patch.object(PLATFORM, "IS_WINDOWS", True),
            self.assertRaisesRegex(
                (PLATFORM.UnsafeCommandArgument, ADMIN.AdminError), "Unsafe|unsafe"
            ),
        ):
            ADMIN.scheduler_command(
                self.root / 'bad"dir' / "autopilot.json", "automation-precheck"
            )

    def test_inherited_orca_environment_not_forwarded(self) -> None:
        fake = FakeOrca(self.root / "cli", {})
        with mock.patch.dict(
            os.environ,
            {
                "ORCA_ENVIRONMENT": "wrong-runtime",
                "ORCA_PAIRING_CODE": "wrong-peer",
            },
        ):
            ADMIN.orca_json(fake.cli, "automations", "list")
        self.assertEqual(
            {"ORCA_ENVIRONMENT": None, "ORCA_PAIRING_CODE": None},
            fake.calls()[0]["env"],
        )

    def test_admin_timeout_propagates(self) -> None:
        with self.assertRaisesRegex(
            (ADMIN.AdminError, subprocess.TimeoutExpired), "timed out"
        ):
            ADMIN.command(
                [sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.05
            )

    def test_runtime_runs_outside_repo(self) -> None:
        fake, path, runtime = self.create_fake_installation()
        with self.fake_transport(fake):
            ADMIN.refresh_runtimes()
        result = subprocess.run(
            [sys.executable, "-E", str(runtime / "autopilot_admin.py"), "--help"],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("automation-precheck", result.stdout)
        self.assertTrue((runtime / "orca_platform.py").is_file())
        self.assertTrue(path.is_file())

    def test_paths_are_stable_and_repository_isolated(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            first = ADMIN.build_paths("R_one")
            again = ADMIN.build_paths("R_one")
            other = ADMIN.build_paths("R_two")
        self.assertEqual(first, again)
        self.assertNotEqual(first["key"], other["key"])
        self.assertTrue(
            str(first["config"]).startswith(str((self.root / "state").resolve()))
        )

    def test_install_persists_absolute_orca_cli(self) -> None:
        # Orca runs the precheck with its own PATH, which lacks the Orca CLI.
        cli = str(self.root / "bin" / "orca.exe")
        with mock.patch.object(ADMIN.shutil, "which", return_value=cli):
            self.assertEqual(cli, ADMIN.persisted_orca_cli(None))
        with mock.patch.object(ADMIN.shutil, "which", return_value=None):
            self.assertEqual("orca-x", ADMIN.persisted_orca_cli("orca-x"))

    def test_config_uses_orca_and_user_selected_default_agent(self) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        value = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "claude",
            ["claude", "codex"],
        )
        self.assertEqual(3, value["schema_version"])
        self.assertEqual(["agent-ready"], value["repositories"][0]["labels"])
        self.assertEqual("auto-merge", value["policy"]["publication"])
        self.assertEqual("squash", value["policy"]["merge_method"])
        self.assertTrue(value["policy"]["require_ci"])
        self.assertEqual("standard", value["policy"]["worker_mode"])
        self.assertEqual([], value["policy"]["pre_merge_commands"])
        lite_value = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "claude",
            ["claude"],
            worker_mode="lite",
        )
        self.assertEqual("lite", lite_value["policy"]["worker_mode"])
        self.assertEqual("claude", value["orca"]["default_agent"])
        self.assertEqual(["claude", "codex"], value["orca"]["allowed_agents"])
        self.assertEqual("orca-automation", value["scheduler"]["backend"])
        self.assertEqual("*/3 * * * *", value["scheduler"]["trigger"])
        self.assertEqual("fresh", value["scheduler"]["session_mode"])
        self.assertIsNone(value["scheduler"]["automation_id"])
        self.assertNotIn("activate_after", value["repositories"][0])
        self.assertNotIn("executor", value)

    def test_automation_arguments_use_existing_workspace_and_safe_precheck(
        self,
    ) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        config_path = self.root / "autopilot.json"
        value = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
        )
        arguments = ADMIN.automation_arguments(value, config_path, enabled=False)
        self.assertIn("*/3 * * * *", arguments)
        self.assertIn(f"path:{self.repo}", arguments)
        self.assertIn("--fresh-session", arguments)
        self.assertIn("--disabled", arguments)
        precheck = arguments[arguments.index("--precheck") + 1]
        self.assertIn("automation-precheck", precheck)
        self.assertIn(str(config_path), precheck)
        prompt = arguments[arguments.index("--prompt") + 1]
        self.assertIn("ensure", prompt)
        self.assertIn("Do not inspect Issues", prompt)

    def coordinator_config(self) -> Path:
        config = self.root / "autopilot.json"
        config.write_text(
            json.dumps(
                {
                    "repositories": [
                        {"repository_id": "R_one", "repo_path": str(self.repo)}
                    ],
                    "orca": {"cli": "/bin/orca"},
                    "automation": {
                        "id": "auto-1",
                        "created_on": PLATFORM.host_identity(),
                    },
                }
            ),
            encoding="utf-8",
        )
        return config

    def hold_coordinator_lock(self) -> None:
        lock = PLATFORM.try_lock(self.root / PLATFORM.COORDINATOR_LOCK_FILENAME)
        self.assertIsNotNone(lock)
        self.addCleanup(lock.close)

    def coordinator_responses(
        self, terminals: list[dict[str, Any]]
    ) -> Callable[..., dict[str, Any]]:
        def respond(_orca: str | None, *args: str) -> dict[str, Any]:
            return {
                "result": {
                    "runtime": {"state": "ready"},
                    "repo": {"path": str(self.repo)},
                    "terminals": terminals,
                    "terminal": {"handle": "new"},
                }
            }

        return respond

    def test_precheck_is_healthy_while_coordinator_process_runs(self) -> None:
        config = self.coordinator_config()
        self.hold_coordinator_lock()
        with mock.patch.object(
            ADMIN, "orca_json", side_effect=self.coordinator_responses([])
        ) as call:
            result = ADMIN.automation_precheck(config)
        self.assertEqual("healthy", result["status"])
        self.assertFalse(result["run_automation"])
        self.assertFalse(any("create" in item.args for item in call.call_args_list))

    def test_precheck_restarts_dead_coordinator_without_an_agent(self) -> None:
        config = self.coordinator_config()
        titles = (
            "Issue Autopilot Coordinator",
            # cmd.exe replaces the tab title with the running command line.
            'cmd.exe - "py.exe" "runtime\\issue_watcher.py" "run" "--config" "c.json"',
        )
        for title in titles:
            # The watcher exited, but Orca kept its tab open on a bare shell.
            dead = {"title": title, "connected": True, "handle": "dead"}
            with (
                self.subTest(title=title),
                mock.patch.object(
                    ADMIN, "orca_json", side_effect=self.coordinator_responses([dead])
                ) as call,
            ):
                result = ADMIN.automation_precheck(config)
                self.assertEqual("recovered", result["status"])
                self.assertFalse(result["run_automation"])
                self.assertEqual("new", result["terminal"])
                self.assertIn(
                    mock.call("/bin/orca", "terminal", "close", "--terminal", "dead"),
                    call.call_args_list,
                )

    def test_precheck_reports_failed_recovery_without_an_agent(self) -> None:
        config = self.coordinator_config()
        respond = self.coordinator_responses([])

        def fail_create(orca: str | None, *args: str) -> dict[str, Any]:
            if "create" in args:
                raise ADMIN.AdminError("cannot create terminal")
            return respond(orca, *args)

        with mock.patch.object(ADMIN, "orca_json", side_effect=fail_create):
            result = ADMIN.automation_precheck(config)
        self.assertEqual("recovery-failed", result["status"])
        self.assertFalse(result["run_automation"])
        self.assertIn("cannot create terminal", result["error"])

    def test_ensure_keeps_a_running_coordinator(self) -> None:
        config = self.coordinator_config()
        self.hold_coordinator_lock()
        tab = {
            "title": "Issue Autopilot Coordinator",
            "connected": True,
            "handle": "live",
        }
        with mock.patch.object(
            ADMIN, "orca_json", side_effect=self.coordinator_responses([tab])
        ) as call:
            result = ADMIN.ensure_coordinator(config)
        self.assertEqual({"status": "running", "terminal": "live"}, result)
        self.assertFalse(any("close" in item.args for item in call.call_args_list))

    def test_ensure_waits_for_a_closed_coordinator_to_exit(self) -> None:
        config = self.coordinator_config()
        lock = PLATFORM.try_lock(self.root / PLATFORM.COORDINATOR_LOCK_FILENAME)
        self.assertIsNotNone(lock)
        with (
            mock.patch.object(
                ADMIN, "orca_json", side_effect=self.coordinator_responses([])
            ),
            mock.patch.object(ADMIN.time, "sleep", side_effect=lambda _: lock.close()),
        ):
            result = ADMIN.ensure_coordinator(config)
        self.assertEqual({"status": "started", "terminal": "new"}, result)

    def test_precheck_pauses_when_repository_path_is_missing(self) -> None:
        config = self.root / "autopilot.json"
        config.write_text(
            json.dumps(
                {
                    "repositories": [{"repo_path": str(self.root / "missing")}],
                    "orca": {"cli": "/bin/orca"},
                    "automation": {
                        "id": "auto-1",
                        "created_on": PLATFORM.host_identity(),
                    },
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(ADMIN, "orca_json", return_value={"result": {}}) as call:
            result = ADMIN.automation_precheck(config)
        self.assertEqual("paused-missing-workspace", result["status"])
        self.assertFalse(result["run_automation"])
        self.assertTrue(result["state_preserved"])
        self.assertIn(
            mock.call("/bin/orca", "automations", "edit", "auto-1", "--disabled"),
            call.call_args_list,
        )

    def test_repository_selector_survives_deleted_checkout(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            paths = ADMIN.build_paths("R_one")
            config = {
                "schema_version": 3,
                "repositories": [
                    {
                        "repository": "owner/repo",
                        "repository_id": "R_one",
                        "repo_path": str(self.root / "deleted"),
                    }
                ],
                "scheduler": {"backend": "orca-automation", "automation_id": "auto-1"},
            }
            Path(paths["config"]).parent.mkdir(parents=True)
            Path(paths["config"]).write_text(json.dumps(config), encoding="utf-8")
            info = ADMIN.resolve_info(repository="owner/repo")
        self.assertEqual("R_one", info["repository_id"])
        self.assertEqual(str(paths["config"]), info["config"])

    def test_uninstall_refuses_unresolved_ledger(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            paths = ADMIN.build_paths("R_one")
            config = {
                "schema_version": 3,
                "state_db": str(paths["database"]),
                "repositories": [
                    {
                        "repository": "owner/repo",
                        "repository_id": "R_one",
                        "repo_path": str(self.repo),
                    }
                ],
                "orca": {"cli": "/bin/orca"},
                "scheduler": {"backend": "orca-automation", "automation_id": "auto-1"},
                "automation": {"id": "auto-1", "created_on": PLATFORM.host_identity()},
            }
            Path(paths["config"]).parent.mkdir(parents=True)
            Path(paths["config"]).write_text(json.dumps(config), encoding="utf-8")
            connection = sqlite3.connect(paths["database"])
            connection.executescript(
                "CREATE TABLE issues(node_id TEXT, issue_number INTEGER, url TEXT, "
                "status TEXT, attempts INTEGER);"
                "CREATE TABLE attempts(node_id TEXT, attempt_number INTEGER, "
                "worktree_path TEXT);"
                "INSERT INTO issues VALUES('node', 8, 'https://example/8', "
                "'running', 1);"
            )
            connection.close()
            with (
                mock.patch.object(ADMIN, "stop", return_value={"status": "stopped"}),
                self.assertRaisesRegex(ADMIN.AdminError, r"#8 \(running\)"),
            ):
                ADMIN.uninstall(repository="owner/repo")
        self.assertTrue(Path(paths["config"]).exists())

    def test_uninstall_removes_automation_and_archives_state(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            paths = ADMIN.build_paths("R_one")
            config = {
                "schema_version": 3,
                "state_db": str(paths["database"]),
                "repositories": [
                    {
                        "repository": "owner/repo",
                        "repository_id": "R_one",
                        "repo_path": str(self.repo),
                    }
                ],
                "orca": {"cli": "/bin/orca"},
                "scheduler": {"backend": "orca-automation", "automation_id": "auto-1"},
                "automation": {"id": "auto-1", "created_on": PLATFORM.host_identity()},
            }
            Path(paths["config"]).parent.mkdir(parents=True)
            Path(paths["config"]).write_text(json.dumps(config), encoding="utf-8")
            connection = sqlite3.connect(paths["database"])
            connection.executescript(
                "CREATE TABLE issues(node_id TEXT, issue_number INTEGER, url TEXT, "
                "status TEXT, attempts INTEGER);"
                "CREATE TABLE attempts(node_id TEXT, attempt_number INTEGER, "
                "worktree_path TEXT);"
                "INSERT INTO issues VALUES('node', 7, 'https://example/7', "
                "'accepted', 1);"
            )
            connection.close()
            with (
                mock.patch.object(ADMIN, "stop", return_value={"status": "stopped"}),
                mock.patch.object(
                    ADMIN, "orca_json", return_value={"result": {"runs": []}}
                ) as orca,
            ):
                result = ADMIN.uninstall(repository_id="R_one")
        self.assertEqual("uninstalled", result["status"])
        self.assertFalse(Path(paths["root"]).exists())
        archive = Path(result["archive"])
        self.assertTrue((archive / "state.sqlite3").is_file())
        self.assertTrue((archive / "automation-runs.json").is_file())
        self.assertTrue((archive / "archive-manifest.json").is_file())
        self.assertIn(
            mock.call("/bin/orca", "automations", "remove", "auto-1"),
            orca.call_args_list,
        )

    def test_coordinator_replaces_shell_so_exit_disconnects_terminal(self) -> None:
        config = self.root / "autopilot.json"
        config.write_text(
            json.dumps(
                {
                    "repositories": [
                        {"repository_id": "R_one", "repo_path": str(self.repo)}
                    ],
                    "orca": {"cli": "/bin/orca"},
                    "automation": {
                        "id": "auto-1",
                        "created_on": PLATFORM.host_identity(),
                    },
                }
            ),
            encoding="utf-8",
        )
        responses = [
            {"result": {"runtime": {"state": "ready"}}},
            {"result": {"repo": {"path": str(self.repo)}}},
            {"result": {"runtime": {"state": "ready"}}},
            {"result": {"terminals": []}},
            {"result": {"terminal": {"handle": "t1"}}},
        ]
        with mock.patch.object(ADMIN, "orca_json", side_effect=responses) as call:
            result = ADMIN.ensure_coordinator(config)
        self.assertEqual("started", result["status"])
        create_args = call.call_args_list[-1].args
        command_value = create_args[create_args.index("--command") + 1]
        if not PLATFORM.IS_WINDOWS:
            self.assertTrue(command_value.startswith("exec "))
            self.assertNotIn("--shell", create_args)
        else:
            # The launch line uses cmd quoting; PowerShell rejects it as a ParserError.
            shell = create_args[create_args.index("--shell") + 1]
            self.assertEqual("cmd.exe", shell)
        self.assertIn("issue_watcher.py", command_value)
        self.assertIn("run", command_value)

    def runtime_refresh_fixture(self) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        paths = ADMIN.build_paths("R_one")
        config = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
        )
        config["scheduler"]["automation_id"] = "auto-1"
        config["automation"]["id"] = "auto-1"
        config_path = Path(paths["config"])
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        previous = ADMIN.expected_automation(config, config_path, enabled=False)
        previous["id"] = "auto-1"
        return config_path, config, {"result": {"automation": previous}}

    def test_runtime_refresh_dry_run_is_read_only(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            config_path, _config, response = self.runtime_refresh_fixture()
            with mock.patch.object(ADMIN, "orca_json", return_value=response) as orca:
                result = ADMIN.refresh_runtimes(dry_run=True)
        self.assertEqual("ready", result["status"])
        self.assertEqual(1, result["installations"])
        self.assertEqual(("automations", "show"), orca.call_args.args[1:3])
        self.assertFalse(
            (config_path.parent / "runtime" / "autopilot_admin.py").exists()
        )

    def test_runtime_refresh_replaces_scripts_and_preserves_paused_state(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            config_path, _config, response = self.runtime_refresh_fixture()
            runtime = config_path.parent / "runtime"
            runtime.mkdir()
            (runtime / "autopilot_admin.py").write_text("old admin", encoding="utf-8")
            (runtime / "issue_watcher.py").write_text("old watcher", encoding="utf-8")
            with (
                mock.patch.object(ADMIN, "orca_json", return_value=response),
                mock.patch.object(ADMIN, "close_coordinators", return_value=0),
            ):
                result = ADMIN.refresh_runtimes()
        self.assertEqual("refreshed", result["status"])
        self.assertEqual(
            Path(ADMIN.__file__).read_bytes(),
            (runtime / "autopilot_admin.py").read_bytes(),
        )
        self.assertEqual(
            Path(ADMIN.__file__).with_name("issue_watcher.py").read_bytes(),
            (runtime / "issue_watcher.py").read_bytes(),
        )
        self.assertFalse(ADMIN.normalized_automation(response)["enabled"])

    def test_runtime_refresh_rolls_back_runtime_files_on_verification_failure(
        self,
    ) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
            },
        ):
            config_path, _config, response = self.runtime_refresh_fixture()
            runtime = config_path.parent / "runtime"
            runtime.mkdir()
            admin = runtime / "autopilot_admin.py"
            watcher = runtime / "issue_watcher.py"
            admin.write_text("old admin", encoding="utf-8")
            watcher.write_text("old watcher", encoding="utf-8")
            with (
                mock.patch.object(ADMIN, "orca_json", return_value=response),
                mock.patch.object(ADMIN, "close_coordinators", return_value=0),
                mock.patch.object(ADMIN, "runtime_matches_source", return_value=False),
                self.assertRaisesRegex(ADMIN.AdminError, "rolled back"),
            ):
                ADMIN.refresh_runtimes()
        self.assertEqual("old admin", admin.read_text())
        self.assertEqual("old watcher", watcher.read_text())

    def test_ensure_replaces_duplicate_connected_coordinators(self) -> None:
        config = self.root / "autopilot.json"
        config.write_text(
            json.dumps(
                {
                    "repositories": [
                        {"repository_id": "R_one", "repo_path": str(self.repo)}
                    ],
                    "orca": {"cli": "/bin/orca"},
                    "automation": {
                        "id": "auto-1",
                        "created_on": PLATFORM.host_identity(),
                    },
                }
            ),
            encoding="utf-8",
        )
        responses = [
            {"result": {"runtime": {"state": "ready"}}},
            {"result": {"repo": {"path": str(self.repo)}}},
            {"result": {"runtime": {"state": "ready"}}},
            {
                "result": {
                    "terminals": [
                        {
                            "title": "Issue Autopilot Coordinator",
                            "connected": True,
                            "handle": "old-1",
                        },
                        {
                            "title": "Issue Autopilot Coordinator",
                            "connected": True,
                            "handle": "old-2",
                        },
                    ]
                }
            },
            {"result": {"close": {"handle": "old-1"}}},
            {"result": {"close": {"handle": "old-2"}}},
            {"result": {"terminal": {"handle": "new"}}},
        ]
        with mock.patch.object(ADMIN, "orca_json", side_effect=responses) as call:
            result = ADMIN.ensure_coordinator(config)
        self.assertEqual({"status": "started", "terminal": "new"}, result)
        close_calls = [
            item.args for item in call.call_args_list if "close" in item.args
        ]
        self.assertEqual(2, len(close_calls))

    def test_scheduler_health_accepts_exact_enabled_automation(self) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        config_path = self.root / "autopilot.json"
        config = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
        )
        config["scheduler"]["automation_id"] = "auto-1"
        config["automation"]["id"] = "auto-1"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        automation = ADMIN.expected_automation(config, config_path, enabled=True)
        with mock.patch.object(
            ADMIN,
            "orca_json",
            return_value={"result": {"automation": {"id": "auto-1", **automation}}},
        ):
            health = ADMIN.scheduler_health(config_path)
        self.assertTrue(health["ok"])
        self.assertTrue(health["enabled"])
        self.assertTrue(health["configuration_matches"])

    def test_scheduler_health_rejects_paused_or_drifted_automation(self) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        config_path = self.root / "autopilot.json"
        config = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
        )
        config["scheduler"]["automation_id"] = "auto-1"
        config["automation"]["id"] = "auto-1"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        automation = ADMIN.expected_automation(config, config_path, enabled=False)
        automation["trigger"] = "hourly"
        with mock.patch.object(
            ADMIN,
            "orca_json",
            return_value={"result": {"automation": {"id": "auto-1", **automation}}},
        ):
            health = ADMIN.scheduler_health(config_path)
        self.assertFalse(health["ok"])
        self.assertFalse(health["enabled"])
        self.assertFalse(health["configuration_matches"])

    def test_paused_exact_automation_is_not_reported_as_configuration_drift(
        self,
    ) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        config_path = self.root / "autopilot.json"
        config = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
        )
        config["scheduler"]["automation_id"] = "auto-1"
        config["automation"]["id"] = "auto-1"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        automation = ADMIN.expected_automation(config, config_path, enabled=False)
        with mock.patch.object(
            ADMIN,
            "orca_json",
            return_value={"result": {"automation": {"id": "auto-1", **automation}}},
        ):
            health = ADMIN.scheduler_health(config_path)
        self.assertFalse(health["ok"])
        self.assertFalse(health["enabled"])
        self.assertTrue(health["configuration_matches"])
        self.assertEqual(["Orca Automation is paused"], health["errors"])

    def test_normalizes_real_orca_automation_shape(self) -> None:
        normalized = ADMIN.normalized_automation(
            {
                "result": {
                    "automation": {
                        "name": "Issue Autopilot",
                        "prompt": "ensure",
                        "agentId": "codex",
                        "precheck": {"command": "precheck", "timeoutSeconds": 60},
                        "runContext": {"path": str(self.repo)},
                        "workspaceMode": "existing",
                        "reuseSession": False,
                        "rrule": "*/3 * * * *",
                        "enabled": True,
                        "missedRunGraceMinutes": 5,
                    }
                }
            }
        )
        self.assertEqual("*/3 * * * *", normalized["trigger"])
        self.assertEqual("codex", normalized["provider"])
        self.assertEqual("precheck", normalized["precheck"])
        self.assertEqual(60, normalized["precheck_timeout_seconds"])
        self.assertEqual(f"path:{self.repo}", normalized["workspace"])
        self.assertEqual("fresh", normalized["session_mode"])

    def test_normalizes_forward_slash_workspace_path(self) -> None:
        # Orca on Windows reports D:/repo while the config stores D:\repo.
        for automation in (
            {"runContext": {"path": self.repo.as_posix()}},
            {"workspace": {"path": self.repo.as_posix()}},
        ):
            response = {"result": {"automation": automation}}
            normalized = ADMIN.normalized_automation(response)
            self.assertEqual(f"path:{self.repo}", normalized["workspace"])

    def test_github_command_retries_transient_eof(self) -> None:
        failed = subprocess.CompletedProcess(
            ["gh", "api", "user"], 1, "", "request: EOF"
        )
        succeeded = subprocess.CompletedProcess(["gh", "api", "user"], 0, "owner\n", "")
        with mock.patch.object(
            ADMIN.subprocess, "run", side_effect=[failed, succeeded]
        ) as run:
            result = ADMIN.command(["gh", "api", "user"])
        self.assertEqual(0, result.returncode)
        self.assertEqual(2, run.call_count)
        self.assertEqual("http2client=0", run.call_args.kwargs["env"]["GODEBUG"])

    def test_doctor_requires_both_watcher_and_automation_health(self) -> None:
        path, config, _ = self.runtime_refresh_fixture()
        automation = ADMIN.expected_automation(config, path, enabled=True)
        response = {"result": {"automation": {"id": "auto-1", **automation}}}
        with (
            mock.patch.object(ADMIN, "marker", return_value={"config": str(path)}),
            mock.patch.object(
                ADMIN,
                "orca_json",
                return_value=response,
            ),
        ):
            with mock.patch.object(ADMIN, "run_watcher", return_value={"ok": True}):
                self.assertTrue(ADMIN.doctor(self.repo)["ok"])
            with mock.patch.object(ADMIN, "run_watcher", return_value={"ok": False}):
                self.assertFalse(ADMIN.doctor(self.repo)["ok"])

    def test_ensure_records_host_when_creating_a_schedule(self) -> None:
        fake = self.fake_orca()
        path, config, _ = self.runtime_refresh_fixture()
        config["orca"]["cli"] = fake.cli
        config["automation"]["id"] = config["scheduler"]["automation_id"] = None
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.fake_transport(fake):
            for _ in range(2):
                self.assertEqual("started", ADMIN.ensure_coordinator(path)["status"])
            self.assertTrue(ADMIN.scheduler_health(path)["ok"])
        config = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            {"id": "automation-1", "created_on": PLATFORM.host_identity()},
            config["automation"],
        )
        creates = [call for call in fake.calls() if call["key"] == "automations create"]
        self.assertEqual(1, len(creates))

    def test_install_records_host_and_reconciles_same_automation(self) -> None:
        fake = self.fake_orca()
        metadata = {"id": "R_one", "nameWithOwner": "owner/repo"}
        auth = subprocess.CompletedProcess([], 0, "owner\n", "")
        real_command = ADMIN.command

        def fake_auth(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[:3] == ["gh", "api", "user"]:
                return auth
            return real_command(argv, *args, **kwargs)

        with (
            self.fake_transport(fake),
            mock.patch.dict(
                os.environ,
                {
                    "ORCA_CLI_COMMAND": fake.cli,
                },
            ),
            mock.patch.object(ADMIN, "command", side_effect=fake_auth),
            mock.patch.object(
                ADMIN,
                "repository_metadata",
                return_value=metadata,
            ),
            mock.patch.object(ADMIN, "ensure_label", return_value=False),
        ):
            configured = {
                "pi": {"model": "openai/gpt-5", "effort": "high"},
                "codex": {"model": "gpt-5", "effort": "low"},
            }
            cases = [
                (
                    [
                        "--agent-model",
                        "pi=openai/gpt-5",
                        "--agent-effort",
                        "pi=high",
                        "--agent-model",
                        "codex=gpt-5",
                        "--agent-effort",
                        "codex=low",
                    ],
                    configured,
                ),
                ([], configured),
                (
                    ["--agent-model", "pi=openai/gpt-5-mini"],
                    {"pi": {"model": "openai/gpt-5-mini"}},
                ),
                (["--clear-agent-launch"], {}),
            ]
            for flags, expected in cases:
                argv = [
                    "autopilot_admin.py",
                    "install",
                    "--repo-path",
                    str(self.repo),
                    "--allow-agent",
                    "pi",
                    "--disabled",
                    *flags,
                ]
                with (
                    mock.patch.object(ADMIN.sys, "argv", argv),
                    mock.patch("builtins.print"),
                ):
                    self.assertEqual(0, ADMIN.main())
                config_path = Path(ADMIN.build_paths(metadata["id"])["config"])
                config = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(expected, config["orca"]["agent_launch"])
                self.assertEqual(
                    {"id": "automation-1", "created_on": PLATFORM.host_identity()},
                    config["automation"],
                )
                self.assertEqual(
                    set(PLATFORM.RUNTIME_FILES),
                    {item.name for item in (config_path.parent / "runtime").iterdir()},
                )
        creates = [call for call in fake.calls() if call["key"] == "automations create"]
        self.assertEqual(1, len(creates))
        self.assertNotIn("--host", creates[0]["argv"])
        self.assertNotIn("--environment", creates[0]["argv"])

    def test_install_keeps_replaces_and_clears_work_type_launch(self) -> None:
        fake = self.fake_orca()
        metadata = {"id": "R_one", "nameWithOwner": "owner/repo"}
        auth = subprocess.CompletedProcess([], 0, "owner\n", "")
        real_command = ADMIN.command

        def fake_auth(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[:3] == ["gh", "api", "user"]:
                return auth
            return real_command(argv, *args, **kwargs)

        general = {"pi": {"model": "openai/gpt-5"}}
        overrides = {
            "issue-handoff": {"pi": {"model": "openai/a:b=c", "effort": "high"}},
            "local-dev": {"codex": {"model": "gpt-5"}},
        }
        replaced = {"branch-sync": {"pi": {"model": "openai/sync"}}}
        cases: list[tuple[list[str], Any, Any]] = [
            (["--agent-model", "pi=openai/gpt-5"], general, None),
            (
                [
                    "--work-type-model",
                    "issue-handoff:pi=openai/a:b=c",
                    "--work-type-effort",
                    "issue-handoff:pi=high",
                    "--work-type-model",
                    "local-dev:codex=gpt-5",
                ],
                general,
                overrides,
            ),
            ([], general, overrides),
            (["--worker-mode", "lite"], general, overrides),
            (["--clear-agent-launch"], {}, overrides),
            (["--agent-model", "pi=openai/gpt-5"], general, overrides),
            (["--work-type-model", "branch-sync:pi=openai/sync"], general, replaced),
            (["--clear-work-type-launch"], general, {}),
            (["--expect-repository-id", "R_one"], general, {}),
        ]
        rejected = [
            ["--expect-repository-id", "R_other", "--clear-agent-launch"],
            ["--expect-repository-id", "", "--clear-agent-launch"],
            ["--work-type-model", "review:pi=openai/gpt-5"],
            ["--work-type-model", "pi=openai/gpt-5"],
            ["--work-type-model", "local-dev:=openai/gpt-5"],
            ["--work-type-model", "local-dev:pi="],
            ["--work-type-model", "local-dev:pi=gpt-5"],
            ["--work-type-effort", "local-dev:pi=high"],
            [
                "--work-type-model",
                "local-dev:pi=openai/gpt-5",
                "--work-type-effort",
                "local-dev:pi=extra",
            ],
            [
                "--clear-work-type-launch",
                "--work-type-model",
                "local-dev:pi=openai/gpt-5",
            ],
        ]

        def run(flags: list[str]) -> int:
            argv = [
                "autopilot_admin.py",
                "install",
                "--repo-path",
                str(self.repo),
                "--allow-agent",
                "pi",
                "--disabled",
                *flags,
            ]
            with (
                mock.patch.object(ADMIN.sys, "argv", argv),
                mock.patch("builtins.print"),
            ):
                return ADMIN.main()

        with (
            self.fake_transport(fake),
            mock.patch.dict(os.environ, {"ORCA_CLI_COMMAND": fake.cli}),
            mock.patch.object(ADMIN, "command", side_effect=fake_auth),
            mock.patch.object(ADMIN, "repository_metadata", return_value=metadata),
            mock.patch.object(ADMIN, "ensure_label", return_value=False),
        ):
            config_path = Path(ADMIN.build_paths(metadata["id"])["config"])
            for flags, agent_launch, work_type_launch in cases:
                with self.subTest(flags=flags):
                    self.assertEqual(0, run(flags))
                    config = json.loads(config_path.read_text(encoding="utf-8"))
                    orca = config["orca"]
                    self.assertEqual(agent_launch, orca["agent_launch"])
                    self.assertEqual(work_type_launch, orca.get("work_type_launch"))
            before = config_path.read_bytes()
            for flags in rejected:
                with self.subTest(flags=flags):
                    calls = len(fake.calls())
                    self.assertNotEqual(0, run(flags))
                    self.assertEqual(before, config_path.read_bytes())
                    self.assertEqual(calls, len(fake.calls()))
            config = json.loads(before)
            for retained in ({"review": general}, None):
                config["orca"]["work_type_launch"] = retained
                config_path.write_text(json.dumps(config), encoding="utf-8")
                calls = len(fake.calls())
                self.assertNotEqual(0, run(["--worker-mode", "lite"]))
                self.assertEqual(calls, len(fake.calls()))
            self.assertEqual(0, run(["--clear-work-type-launch"]))
            config["orca"]["work_type_launch"] = {}
            config["orca"]["agent_launch"] = {"pi": {"model": "without-provider"}}
            config_path.write_text(json.dumps(config), encoding="utf-8")
            calls = len(fake.calls())
            self.assertNotEqual(0, run([]))
            self.assertEqual(calls, len(fake.calls()))

    def test_doctor_cli_returns_nonzero_for_unhealthy_result(self) -> None:
        with (
            mock.patch.object(
                ADMIN.sys,
                "argv",
                ["autopilot_admin.py", "doctor", "--repo-path", str(self.repo)],
            ),
            mock.patch.object(
                ADMIN,
                "doctor",
                return_value={"ok": False, "scheduler": {"enabled": False}},
            ),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(2, ADMIN.main())

    def test_build_config_supports_timeout_and_concurrency_options(self) -> None:
        paths = {
            "database": self.root / "state.sqlite3",
            "key": "abc123",
            "runtime_admin": self.root / "runtime" / "autopilot_admin.py",
        }
        value = ADMIN.build_config(
            self.repo,
            {"id": "R_one", "nameWithOwner": "owner/repo"},
            "owner",
            "/bin/orca",
            "agent-ready",
            paths,
            "codex",
            ["codex"],
            max_concurrent_workers=2,
            max_attempts=3,
            worker_timeout_seconds=1800,
            heartbeat_timeout_seconds=600,
            publication="pr-only",
            merge_method="rebase",
            pre_merge_commands=["python3 -m unittest"],
            require_ci=False,
        )
        self.assertEqual(2, value["max_concurrent_workers"])
        self.assertEqual(3, value["max_attempts"])
        self.assertEqual(1800, value["worker_timeout_seconds"])
        self.assertEqual(600, value["heartbeat_timeout_seconds"])
        self.assertEqual("pr-only", value["policy"]["publication"])
        self.assertEqual("rebase", value["policy"]["merge_method"])
        self.assertEqual(["python3 -m unittest"], value["policy"]["pre_merge_commands"])
        self.assertFalse(value["policy"]["require_ci"])

    def test_prune_cli_forwards_arguments_to_watcher(self) -> None:
        with (
            mock.patch.object(
                ADMIN.sys,
                "argv",
                [
                    "autopilot_admin.py",
                    "prune",
                    "--repo-path",
                    str(self.repo),
                    "--older-than-hours",
                    "12",
                    "--dry-run",
                ],
            ),
            mock.patch.object(
                ADMIN,
                "run_watcher",
                return_value={"status": "dry-run", "candidates": []},
            ) as run_watcher,
            mock.patch("builtins.print"),
        ):
            self.assertEqual(0, ADMIN.main())
        run_watcher.assert_called_once_with(
            self.repo, "prune", ["--older-than-hours", "12.0", "--dry-run"]
        )


if __name__ == "__main__":
    unittest.main()
