from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest import mock

from support import FakeGh, FakeOrca, load_script

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "scripts" / "orca-autopilot"
UPDATER = ROOT / "github-issue-workflow-update" / "scripts" / "update_workflow.py"
ADMIN = ROOT / "github-issue-autopilot" / "scripts" / "autopilot_admin.py"

# The FakeOrca .cmd shim cannot forward nested quotes in scheduled commands.
WINDOWS_FAKE_TRANSPORT = """
import runpy
import subprocess
import sys
from pathlib import Path

fake_cli, *sys.argv = sys.argv[1:]
fake_script = str(Path(fake_cli).with_name("fake_orca_cli.py"))
run = subprocess.run

def invoke(argv, **kwargs):
    if argv[0] == fake_cli:
        argv = [sys.executable, fake_script, *argv[1:]]
    return run(argv, **kwargs)

subprocess.run = invoke
sys.path.insert(0, str(Path(sys.argv[0]).parent))
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class UpdateIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.skills = self.root / "skills"
        self.skills.mkdir()
        self.install = self.root / "install"
        self.bin = self.root / "bin"
        self.gh = FakeGh(self.root / "gh", {})
        environment = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "GITHUB_ISSUE_AUTOPILOT_STATE_ROOT": str(self.root / "state"),
                "PATH": os.pathsep.join(
                    (str(Path(self.gh.cli).parent), os.environ.get("PATH", ""))
                ),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ORCA_CLI_COMMAND", None)
        os.environ.pop("FAKE_ORCA_HOST", None)
        self.admin = load_script(ADMIN, "update_integration_admin")
        self.updater = load_script(UPDATER, "update_integration_workflow")

    def installer_args(self) -> list[str]:
        return [
            "--install-dir", str(self.install), "--bin-dir", str(self.bin),
            "--skills-dir", str(self.skills), "--no-plugin",
        ]

    def installed_tree(self) -> dict[Path, bytes | None]:
        return {
            path.relative_to(self.root): path.read_bytes() if path.is_file() else None
            for root in (self.install, self.bin, self.skills)
            for path in root.rglob("*")
        }

    def seed_runtimes(self, fake: FakeOrca) -> tuple[list[Path], Path]:
        rows: dict[str, dict[str, Any]] = {}
        runtimes = []
        for name, workspace, enabled, trigger in (
            ("active", ROOT, True, "*/5 * * * *"),
            ("paused", self.root / "paused-repo", False, "7 * * * *"),
        ):
            paths = self.admin.build_paths(f"R_{name}")
            config_path = Path(paths["config"])
            config = self.admin.build_config(
                workspace, {"id": f"R_{name}", "nameWithOwner": f"owner/{name}"},
                "owner", fake.cli, "agent-ready", paths, "codex", ["codex"],
            )
            config["scheduler"].update(automation_id=name, trigger=trigger)
            config["automation"].update(
                id=name, created_on=self.admin.orca_platform.host_identity(),
            )
            config_path.parent.mkdir(parents=True)
            config_path.write_text(json.dumps(config), encoding="utf-8")
            expected = self.admin.expected_automation(config, config_path, enabled)
            rows[name] = {
                "id": name,
                **{key: expected[key] for key in (
                    "name", "trigger", "prompt", "provider", "precheck", "workspace",
                )},
                "precheckTimeout": expected["precheck_timeout_seconds"],
                "workspaceMode": expected["workspace_mode"],
                "reuseSession": expected["session_mode"] == "reuse",
                "missedRunGraceMinutes": expected["missed_run_grace_minutes"],
                "enabled": enabled,
            }
            runtime = Path(paths["runtime"])
            runtime.mkdir()
            (runtime / ADMIN.name).write_text("old admin", encoding="utf-8")
            runtimes.append(runtime)
        store = Path(fake.cli).with_name("orca-automations.json")
        store.write_text(json.dumps({"hosts": {fake.host: rows}}), encoding="utf-8")
        return runtimes, store

    def assert_runtime_refresh(self, *, full_updater: bool) -> None:
        fake = FakeOrca(self.root / "orca", {
            "status": {"result": {"runtime": {"state": "ready"}}},
            "repo show": {"result": {"repo": {"path": str(ROOT)}}},
            "terminal list": {"result": {"terminals": []}},
            "terminal create": {"result": {"terminal": {"handle": "coordinator"}}},
        })
        runtimes, store = self.seed_runtimes(fake)
        previous_schedule = json.loads(store.read_text(encoding="utf-8"))
        run = subprocess.run

        def invoke(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if os.name == "nt" and "refresh-runtimes" in argv:
                admin_index = argv.index("refresh-runtimes") - 1
                argv = [
                    sys.executable, "-X", "utf8", "-c", WINDOWS_FAKE_TRANSPORT,
                    fake.cli, *argv[admin_index:],
                ]
            return run(argv, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=invoke):
            if full_updater:
                installer = load_script(INSTALLER, "update_integration_installer")
                self.assertEqual(0, installer.main([
                    "update", "--source-from", str(ROOT), *self.installer_args(),
                ]))
            else:
                result = self.updater.apply(self.skills, source_from=ROOT)
                self.assertEqual("updated", result["status"])
                self.assertEqual(len(runtimes), result["autopilot_refreshed"])

        expected = {
            name: ADMIN.with_name(name).read_bytes()
            for name in self.admin.orca_platform.RUNTIME_FILES
        }
        for runtime in runtimes:
            with self.subTest(runtime=runtime):
                self.assertEqual(expected, {
                    path.name: path.read_bytes() for path in runtime.iterdir()
                    if path.is_file()
                })
        self.assertEqual(
            previous_schedule, json.loads(store.read_text(encoding="utf-8")),
        )
        self.assertEqual([], self.gh.calls())

    def test_installer_refresh_preserves_schedules(self) -> None:
        self.assert_runtime_refresh(full_updater=True)

    def test_workflow_refresh_preserves_schedules(self) -> None:
        self.assert_runtime_refresh(full_updater=False)

    def test_shared_lock_refuses_full_install_during_workflow_update(self) -> None:
        command = [
            sys.executable, "-X", "utf8", str(INSTALLER), "--install",
            *self.installer_args(),
        ]
        initial = subprocess.run(
            command, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(0, initial.returncode, initial.stderr)
        (self.install / "previous-install.txt").write_text(
            "previous installation data", encoding="utf-8",
        )
        previous_tree = self.installed_tree()
        locked = threading.Event()
        release = threading.Event()
        install_bundle = self.updater.install_bundle

        def wait_before_writing(*args: Any) -> dict[str, Any]:
            locked.set()
            if not release.wait(timeout=45):
                raise TimeoutError("full installer did not finish during contention")
            return install_bundle(*args)

        with (
            mock.patch.object(
                self.updater, "install_bundle", side_effect=wait_before_writing,
            ),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            winner = executor.submit(self.updater.apply, self.skills, source_from=ROOT)
            try:
                self.assertTrue(
                    locked.wait(timeout=10), "workflow update did not acquire its lock",
                )
                contender = subprocess.run(
                    command, capture_output=True, encoding="utf-8", timeout=30,
                )
                self.assertEqual(
                    1, contender.returncode, contender.stdout + contender.stderr,
                )
                self.assertIn("update lock held", contender.stderr.lower())
                self.assertEqual(previous_tree, self.installed_tree())
            finally:
                release.set()
            self.assertEqual("updated", winner.result(timeout=30)["status"])

        self.assertEqual(previous_tree, self.installed_tree())
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())
