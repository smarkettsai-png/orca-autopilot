from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING
from unittest import mock

from support import REMOTE_ROOT, FakeOrca, load_script

if TYPE_CHECKING:
    import issue_watcher as watcher
    import orca_platform
else:
    watcher = load_script(
        Path(__file__).resolve().parents[1]
        / "github-issue-autopilot/scripts/issue_watcher.py",
        "issue_watcher",
    )
    orca_platform = import_module("orca_platform")


class WatcherRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        isolated_env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.root),
                "USERPROFILE": str(self.root),
                "XDG_CONFIG_HOME": str(self.root),
                "APPDATA": str(self.root),
                "LOCALAPPDATA": str(self.root),
            },
        )
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        os.environ.pop("ORCA_CLI_COMMAND", None)

    def running_attempt(self, ledger: watcher.Ledger) -> None:
        ledger.enqueue(
            {
                "id": "issue-1",
                "repository": "owner/repo",
                "number": 1,
                "url": "https://github.com/owner/repo/issues/1",
                "title": "Fixture",
                "createdAt": "2026-08-27T01:00:00Z",
                "updatedAt": "2026-08-27T01:00:00Z",
            }
        )
        claim = ledger.claim_next()
        assert claim is not None
        worktree = self.root / "candidate"
        worktree.mkdir()
        ledger.assign_orca(
            claim["node_id"],
            claim["attempt_number"],
            run_id="fixture-run",
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch="repair/fixture",
        )

    def test_unknown_liveness_never_cleans_up(self) -> None:
        with watcher.Ledger(self.root / "state.sqlite3", 20) as ledger:
            self.running_attempt(ledger)
            with (
                mock.patch.object(orca_platform, "process_alive", return_value=None),
                mock.patch.object(watcher, "cleanup_attempt") as cleanup,
            ):
                with self.assertRaisesRegex(watcher.WatcherError, "confirm.*liveness"):
                    ledger.discard("https://github.com/owner/repo/issues/1", self.root)
                cleanup.assert_not_called()
            self.assertEqual("running", ledger.snapshot()["issues"][0]["status"])

    def test_pre_merge_blocked_by_default(self) -> None:
        with mock.patch.object(
            watcher.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                ["fixture"],
                0,
                "",
                "",
            ),
        ) as run:
            outcome = watcher.run_pre_merge_commands(self.root, ["fixture"])
        self.assertEqual("blocked: pre_merge_disabled", outcome)
        run.assert_not_called()

    def test_pre_merge_timeout_blocks_publication(self) -> None:
        fake = FakeOrca(
            self.root,
            {
                "orchestration worker-show": {
                    "ok": True,
                    "result": {"status": "completed"},
                },
                "orchestration worker-read": {"ok": True, "result": {}},
                "orchestration worker-release": {"ok": True, "result": {}},
                "worktree set": {"ok": True, "result": {}},
            },
        )
        config = {
            "orca": {"cli": fake.cli},
            "repositories": [{"repository": "owner/repo", "repo_path": self.root}],
            "policy": {"publication": "pr-only", "pre_merge_commands": ["fixture"]},
            "pre_merge": {"allow_same_user_credentials": True, "timeout_seconds": 1},
        }
        with watcher.Ledger(self.root / "state.sqlite3", 20) as ledger:
            self.running_attempt(ledger)
            run = subprocess.run

            def timeout_on_shell(argv, *args, **kwargs):
                if kwargs.get("cwd") == self.root / "candidate":
                    self.assertEqual(orca_platform.shell_argv("fixture"), argv)
                    self.assertEqual(1, kwargs.get("timeout"))
                    raise subprocess.TimeoutExpired(argv, 1)
                return run(argv, *args, **kwargs)

            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(
                    watcher,
                    "verified_receipt",
                    return_value=("ready-for-review", "ready", {}),
                ),
                mock.patch.object(
                    watcher, "recover_receipt_from_repair_ledger", return_value=None
                ),
                mock.patch.object(watcher, "export_failure_patch", return_value=None),
                mock.patch.object(watcher, "publish_attempt_pr") as publish,
                mock.patch.object(subprocess, "run", side_effect=timeout_on_shell),
            ):
                os.environ.pop("ORCA_CLI_COMMAND", None)
                result = watcher.reconcile_workers(config, ledger)
            publish.assert_not_called()
            self.assertEqual("failed", result[0]["status"])
            self.assertIn("timeout", result[0]["summary"])

    def test_command_timeout_on_retry(self) -> None:
        argv = ["gh", "api", "user"]
        eof = subprocess.CompletedProcess(argv, 1, "", "request: EOF")
        with (
            mock.patch.object(
                subprocess, "run", side_effect=[eof, subprocess.TimeoutExpired(argv, 2)]
            ) as run,
            self.assertRaisesRegex(watcher.WatcherError, "timeout"),
        ):
            watcher.command(argv, timeout=2)
        self.assertEqual(
            [2, 2], [call.kwargs["timeout"] for call in run.call_args_list]
        )

    def test_posix_worktree_ids_on_windows_host(self) -> None:
        path = f"{REMOTE_ROOT}::feature"
        identity = f"repo-remote::{path}"
        fake = FakeOrca(
            self.root,
            {
                "worktree show": {
                    "ok": True,
                    "result": {
                        "worktree": {
                            "id": identity,
                            "path": path,
                            "branch": "refs/heads/main",
                        },
                    },
                }
            },
        )
        target = orca_platform.OrcaTarget(fake.cli, "posix")
        config = {"orca": {"cli": fake.cli}, "orca_target": target}
        with mock.patch.object(orca_platform, "IS_WINDOWS", True):
            resolved = watcher.resolve_worker_worktree(
                config, {"result": {"worktreeId": identity}}
            )
            assert resolved is not None
            self.assertEqual(path, resolved["path"])
            fake.set(
                {
                    "worktree show": {
                        "ok": True,
                        "result": {
                            "worktree": {
                                "id": identity,
                                "path": f"{path}-other",
                                "branch": "refs/heads/main",
                            },
                        },
                    }
                }
            )
            with self.assertRaisesRegex(watcher.OrcaEvidenceError, "worktree.*path"):
                watcher.resolve_worker_worktree(
                    config, {"result": {"worktreeId": identity}}
                )
        self.assertEqual(f"id:{identity}", fake.calls()[0]["argv"][3])

    def test_orca_cli_command_precedence(self) -> None:
        fake = FakeOrca(self.root, {"worktree list": {"ok": True, "result": {}}})
        with mock.patch.dict(os.environ, {"ORCA_CLI_COMMAND": fake.cli}):
            watcher.orca_call(
                {"orca": {"cli": str(self.root / "missing-orca")}}, "worktree", "list"
            )
        self.assertEqual(["worktree", "list", "--json"], fake.calls()[0]["argv"])

    def test_inherited_orca_environment_not_forwarded(self) -> None:
        fake = FakeOrca(self.root, {"worktree list": {"ok": True, "result": {}}})
        with mock.patch.dict(
            os.environ,
            {
                "ORCA_CLI_COMMAND": fake.cli,
                "ORCA_ENVIRONMENT": "remote",
                "ORCA_PAIRING_CODE": "fixture",
            },
        ):
            watcher.orca_call({"orca": {"cli": fake.cli}}, "worktree", "list")
        self.assertEqual(
            dict.fromkeys(("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE")),
            fake.calls()[0]["env"],
        )

    def test_runtime_unavailable_no_cleanup(self) -> None:
        fixture = (
            Path(__file__).parent
            / "fixtures/orca/error-remote-runtime-unavailable.json"
        )
        fake = FakeOrca(
            self.root,
            {
                "orchestration worker-show": json.loads(
                    fixture.read_text(encoding="utf-8")
                )
            },
        )
        with watcher.Ledger(self.root / "state.sqlite3", 20) as ledger:
            self.running_attempt(ledger)
            with (
                mock.patch.dict(os.environ, {"ORCA_CLI_COMMAND": fake.cli}),
                mock.patch.object(watcher, "cleanup_attempt") as cleanup,
            ):
                with self.assertRaisesRegex(
                    watcher.WatcherError, "runtime is unavailable"
                ):
                    ledger.discard(
                        "https://github.com/owner/repo/issues/1", self.root, fake.cli
                    )
                cleanup.assert_not_called()
            self.assertEqual("running", ledger.snapshot()["issues"][0]["status"])
        self.assertEqual(
            ["orchestration worker-show"], [call["key"] for call in fake.calls()]
        )
