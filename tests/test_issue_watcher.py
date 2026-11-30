from __future__ import annotations

import datetime as dt
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

from support import FakeOrca, load_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "github-issue-autopilot" / "scripts" / "issue_watcher.py"
if TYPE_CHECKING:
    import issue_watcher as WATCHER
else:
    WATCHER = load_script(SCRIPT, "issue_watcher")


class IssueWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        home = self.root / "home"
        home.mkdir()
        isolated_env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home),
                "GIT_CONFIG_GLOBAL": str(home / "gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "APPDATA": str(home),
                "LOCALAPPDATA": str(home),
            },
        )
        isolated_env.start()
        self.addCleanup(isolated_env.stop)
        os.environ.pop("ORCA_CLI_COMMAND", None)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(
            ["git", "-C", str(self.repo), "init", "-b", "main"],
            check=True,
            stdout=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "--allow-empty", "-m", "baseline"],
            check=True,
            stdout=subprocess.PIPE,
        )
        self.db = self.root / "state.sqlite3"

    @staticmethod
    def issue(node_id: str = "I_kwDO1", number: int = 1) -> dict:
        return {
            "id": node_id,
            "repository": "owner/repo",
            "number": number,
            "url": f"https://github.com/owner/repo/issues/{number}",
            "title": "Repair the thing",
            "createdAt": "2026-08-27T01:00:00Z",
            "updatedAt": "2026-08-27T01:01:00Z",
        }

    def ledger(self, attempts: int = 2, name: str | None = None) -> WATCHER.Ledger:
        db = self.db.with_name(name) if name else self.db
        ledger = WATCHER.Ledger(db, lease_seconds=20, max_attempts=attempts)
        self.addCleanup(ledger.close)
        return ledger

    def test_github_command_retries_transient_eof(self) -> None:
        failed = subprocess.CompletedProcess(
            ["gh", "api", "user"], 1, "", "request: EOF"
        )
        succeeded = subprocess.CompletedProcess(["gh", "api", "user"], 0, "owner\n", "")
        with mock.patch.object(
            WATCHER.subprocess, "run", side_effect=[failed, succeeded]
        ) as run:
            result = WATCHER.command(["gh", "api", "user"], timeout=10)
        self.assertEqual(0, result.returncode)
        self.assertEqual(2, run.call_count)
        self.assertEqual("http2client=0", run.call_args.kwargs["env"]["GODEBUG"])

    def test_schema_v3_requires_orca_automation_identity(self) -> None:
        config = self.config()
        config["schema_version"] = 3
        config["state_db"] = str(config["state_db"])
        config["repositories"][0]["repo_path"] = str(self.repo)
        path = self.root / "autopilot.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(WATCHER.WatcherError, "scheduler ID"):
            WATCHER.load_config(path)
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        path.write_text(json.dumps(config), encoding="utf-8")
        loaded = WATCHER.load_config(path)
        self.assertEqual("auto-1", loaded["scheduler"]["automation_id"])

    def test_scheduler_enabled_reads_native_automation_state(self) -> None:
        config = self.config()
        config["schema_version"] = 3
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        with mock.patch.object(
            WATCHER,
            "orca_call",
            return_value={"result": {"automation": {"enabled": True}}},
        ) as call:
            self.assertTrue(WATCHER.scheduler_enabled(config))
        call.assert_called_once_with(config, "automations", "show", "auto-1")
        with mock.patch.object(
            WATCHER,
            "orca_call",
            return_value={"result": {"automation": {"enabled": False}}},
        ):
            self.assertFalse(WATCHER.scheduler_enabled(config))

    def test_schema_v2_coordinator_remains_compatible_during_migration(self) -> None:
        self.assertTrue(WATCHER.scheduler_enabled(self.config()))

    def test_run_exits_cleanly_when_native_automation_is_paused(self) -> None:
        config = self.config()
        config["schema_version"] = 3
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                ["issue_watcher.py", "run", "--config", str(self.root / "config.json")],
            ),
            mock.patch.object(WATCHER, "load_config", return_value=config),
            mock.patch.object(WATCHER, "runtime_workspace_error", return_value=None),
            mock.patch.object(WATCHER, "scheduler_enabled", return_value=False),
            mock.patch("builtins.print") as output,
        ):
            self.assertEqual(0, WATCHER.main())
        self.assertIn("scheduler-paused", output.call_args.args[0])

    def test_run_names_its_terminal_for_coordinator_detection(self) -> None:
        # cmd.exe overwrites the Orca tab title; the watcher sets it back itself.
        config = self.config()
        config["schema_version"] = 3
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        stdout = mock.Mock()
        stdout.isatty.return_value = True
        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                ["issue_watcher.py", "run", "--config", str(self.root / "config.json")],
            ),
            mock.patch.object(WATCHER.sys, "stdout", stdout),
            mock.patch.object(WATCHER, "load_config", return_value=config),
            mock.patch.object(WATCHER, "runtime_workspace_error", return_value=None),
            mock.patch.object(WATCHER, "scheduler_enabled", return_value=False),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(0, WATCHER.main())
        stdout.write.assert_any_call("\x1b]0;Issue Autopilot Coordinator\x07")

    def test_run_exits_without_polling_when_another_coordinator_runs(self) -> None:
        lock_name = WATCHER.orca_platform.COORDINATOR_LOCK_FILENAME
        lock = WATCHER.orca_platform.try_lock(self.root / lock_name)
        assert lock is not None
        self.addCleanup(lock.close)
        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                ["issue_watcher.py", "run", "--config", str(self.root / "config.json")],
            ),
            mock.patch.object(WATCHER, "load_config", return_value=self.config()),
            mock.patch.object(WATCHER, "runtime_workspace_error") as workspace,
            mock.patch.object(WATCHER.time, "sleep"),
            mock.patch("builtins.print") as output,
        ):
            self.assertEqual(0, WATCHER.main())
        self.assertIn("already-running", output.call_args.args[0])
        workspace.assert_not_called()

    def test_run_holds_the_coordinator_lock_while_it_polls(self) -> None:
        lock_path = self.root / WATCHER.orca_platform.COORDINATOR_LOCK_FILENAME
        held: list[bool] = []

        def paused(_config: dict[str, Any]) -> bool:
            held.append(WATCHER.orca_platform.try_lock(lock_path) is None)
            return False

        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                ["issue_watcher.py", "run", "--config", str(self.root / "config.json")],
            ),
            mock.patch.object(WATCHER, "load_config", return_value=self.config()),
            mock.patch.object(WATCHER, "runtime_workspace_error", return_value=None),
            mock.patch.object(WATCHER, "scheduler_enabled", side_effect=paused),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(0, WATCHER.main())
        self.assertEqual([True], held)

    def test_run_exits_nonzero_when_scheduler_status_is_unavailable(self) -> None:
        config = self.config()
        config["schema_version"] = 3
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                ["issue_watcher.py", "run", "--config", str(self.root / "config.json")],
            ),
            mock.patch.object(WATCHER, "load_config", return_value=config),
            mock.patch.object(WATCHER, "runtime_workspace_error", return_value=None),
            mock.patch.object(
                WATCHER,
                "scheduler_enabled",
                side_effect=WATCHER.WatcherError("Automation missing"),
            ),
            mock.patch("builtins.print") as output,
        ):
            self.assertEqual(2, WATCHER.main())
        self.assertIn("scheduler-unavailable", output.call_args.args[0])

    def test_runtime_workspace_loss_pauses_native_automation(self) -> None:
        config = self.config()
        config["schema_version"] = 3
        config["scheduler"] = {"backend": "orca-automation", "automation_id": "auto-1"}
        config["repositories"][0]["repo_path"] = self.root / "missing"
        missing = WATCHER.runtime_workspace_error(config)
        assert missing is not None
        self.assertIn("missing", missing)
        with mock.patch.object(
            WATCHER, "orca_call", return_value={"result": {}}
        ) as call:
            result = WATCHER.pause_for_missing_workspace(config, "missing")
        self.assertEqual("paused-missing-workspace", result["status"])
        call.assert_called_once_with(
            config, "automations", "edit", "auto-1", "--disabled"
        )

    def test_explicit_discard_settles_missing_orca_worker_and_worktree(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-missing",
            orca_worktree_id=f"repo::{self.root / 'missing-worktree'}",
            worktree_path=str(self.root / "missing-worktree"),
            branch="owner/issue-1-attempt-1",
        )
        missing = WATCHER.OrcaCommandError(
            "dispatch not found", {"error": {"code": "not_found"}}
        )
        with mock.patch.object(WATCHER, "orca_call", side_effect=missing):
            result = ledger.discard(self.issue()["url"], self.repo, "/bin/orca")
        self.assertEqual("discarded", result["status"])
        self.assertEqual("discarded", ledger.snapshot()["issues"][0]["status"])

    def test_explicit_discard_refuses_live_orca_worker(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-live",
            orca_worktree_id=f"repo::{self.root / 'live-worktree'}",
            worktree_path=str(self.root / "live-worktree"),
            branch="owner/issue-1-attempt-1",
        )
        with (
            mock.patch.object(WATCHER, "orca_call", return_value={"status": "running"}),
            self.assertRaisesRegex(WATCHER.WatcherError, "still running"),
        ):
            ledger.discard(self.issue()["url"], self.repo, "/bin/orca")

    def repair_evidence(
        self, worktree: Path, branch: str, base: str, head: str
    ) -> dict:
        run_id = str(uuid.uuid4())
        common = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--git-common-dir"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        common_path = Path(common) if Path(common).is_absolute() else self.repo / common
        state = common_path.resolve() / "issue-repair" / "runs" / run_id / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "repository": str(self.repo.resolve()),
                    "base_sha": base,
                    "source_url": self.issue()["url"],
                    "state": "AWAIT_PUBLICATION_APPROVAL",
                    "receipts": {
                        f"commit:{head}": {"kind": "commit", "key": head, "value": head}
                    },
                }
            ),
            encoding="utf-8",
        )
        return {
            "run_id": run_id,
            "worktree_path": str(worktree),
            "branch": branch,
            "base_sha": base,
            "head_sha": head,
        }

    def config(self) -> dict:
        return {
            "schema_version": 2,
            "state_db": self.db,
            "lease_timeout_seconds": 20,
            "max_attempts": 2,
            "max_concurrent_workers": 3,
            "policy": {
                "scope_approval": "eligible-issue",
                "publication": "never",
                "max_risk": "medium",
            },
            "repositories": [
                {
                    "repository": "owner/repo",
                    "repo_path": self.repo,
                    "author": "@me",
                    "labels": ["agent-ready"],
                }
            ],
            "orca": {
                "cli": sys.executable,
                "default_agent": "codex",
                "allowed_agents": ["codex", "claude"],
                "setup": "run",
            },
        }

    def reconcile_invalid_output(self, receipt: str, show: dict) -> tuple[dict, dict]:
        config, ledger = self.config(), self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{self.root / 'invalid-output'}",
            worktree_path=str(self.root / "invalid-output"),
        )
        with mock.patch.object(
            WATCHER,
            "orca_call",
            side_effect=[
                show,
                {"ok": True, "result": {"rows": [{"text": receipt}]}},
                {"ok": True, "result": {}},
                {"ok": True, "result": {}},
            ],
        ):
            completed = WATCHER.reconcile_workers(config, ledger)
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        return completed[0], attempt

    def test_node_id_is_idempotent_and_edits_do_not_retrigger(self) -> None:
        ledger = self.ledger()
        issue = self.issue()
        self.assertTrue(ledger.enqueue(issue))
        edited = dict(issue, title="Edited title", updatedAt="2026-08-27T02:00:00Z")
        self.assertFalse(ledger.enqueue(edited))
        first = ledger.claim_next()
        assert first is not None
        self.assertIsNotNone(first)
        ledger.finish(
            first["node_id"], first["attempt_number"], "succeeded", summary="done"
        )
        self.assertIsNone(ledger.claim_next())
        self.assertEqual("ready-for-review", ledger.snapshot()["issues"][0]["status"])

    def test_failed_open_issue_requeues_once_up_to_automatic_attempt_limit(
        self,
    ) -> None:
        ledger = self.ledger(attempts=2)
        issue = self.issue()
        self.assertTrue(ledger.enqueue(issue))
        first = ledger.claim_next()
        assert first is not None
        ledger.finish(
            first["node_id"],
            first["attempt_number"],
            "failed",
            summary="worker stopped",
        )

        self.assertTrue(ledger.enqueue(issue))
        second = ledger.claim_next()
        assert second is not None
        self.assertEqual(2, second["attempt_number"])
        ledger.finish(
            second["node_id"],
            second["attempt_number"],
            "failed",
            summary="worker stopped again",
        )

        self.assertFalse(ledger.enqueue(issue))
        self.assertIsNone(ledger.claim_next())
        snapshot = ledger.snapshot()["issues"][0]
        self.assertEqual("failed", snapshot["status"])
        self.assertEqual(
            ["failed", "failed"],
            [attempt["status"] for attempt in snapshot["attempt_history"]],
        )

        self.assertEqual(3, ledger.retry(issue["url"], self.repo, False))
        claim = ledger.claim_next()
        assert claim is not None
        self.assertEqual(3, claim["attempt_number"])

    def test_next_poll_requeues_failed_issue_that_remains_open_and_eligible(
        self,
    ) -> None:
        config, ledger = self.config(), self.ledger(attempts=2)
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "failed",
            summary="worker stopped",
        )
        eligible = dict(issue, author={"login": "owner"}, labels=[])

        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
        ):
            detection = WATCHER.poll(config, ledger)

        self.assertEqual({"observed": 1, "enqueued": 1}, detection)
        claim = ledger.claim_next()
        assert claim is not None
        self.assertEqual(2, claim["attempt_number"])

    def test_review_and_human_stops_do_not_requeue_when_issue_stays_open(self) -> None:
        for status in ("ready-for-review", "needs-human", "blocked"):
            with (
                self.subTest(status=status),
                tempfile.TemporaryDirectory() as temporary,
                WATCHER.Ledger(
                    Path(temporary) / "state.sqlite3", lease_seconds=20
                ) as ledger,
            ):
                issue = self.issue()
                ledger.enqueue(issue)
                claimed = ledger.claim_next()
                assert claimed is not None
                ledger.finish(
                    claimed["node_id"],
                    claimed["attempt_number"],
                    status,
                    summary="wait for a person",
                )
                self.assertFalse(ledger.enqueue(issue))
                self.assertIsNone(ledger.claim_next())

    def test_overlapping_failed_issue_scans_only_requeue_once(self) -> None:
        first = self.ledger(attempts=2)
        second = self.ledger(attempts=2)
        issue = self.issue()
        first.enqueue(issue)
        claimed = first.claim_next()
        assert claimed is not None
        first.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "failed",
            summary="worker stopped",
        )

        self.assertTrue(first.enqueue(issue))
        self.assertFalse(second.enqueue(issue))
        claim = second.claim_next()
        assert claim is not None
        self.assertEqual(2, claim["attempt_number"])
        self.assertIsNone(first.claim_next())

    def test_overlapping_claims_only_return_one_run(self) -> None:
        first = self.ledger()
        second = self.ledger()
        first.enqueue(self.issue())
        first.enqueue(self.issue("I_kwDO2", 2))
        self.assertIsNotNone(first.claim_next())
        self.assertIsNone(second.claim_next())
        claimed = first.snapshot()["issues"][0]
        first.finish(
            claimed["node_id"], claimed["attempts"], "succeeded", summary="done"
        )
        claim = second.claim_next()
        assert claim is not None
        self.assertEqual(2, claim["issue_number"])

    def test_stale_dead_lease_stops_for_human_instead_of_relaunching(self) -> None:
        ledger = self.ledger(attempts=2)
        ledger.enqueue(self.issue())
        original = dt.datetime(2026, 8, 27, 1, 0, tzinfo=dt.timezone.utc)
        first = ledger.claim_next(original)
        assert first is not None
        self.assertEqual(1, first["attempt_number"])
        self.assertIsNone(ledger.claim_next(original + dt.timedelta(seconds=21)))
        snapshot = ledger.snapshot()["issues"][0]
        self.assertEqual("needs-human", snapshot["status"])
        self.assertEqual(1, len(snapshot["attempt_history"]))

    def test_issue_filters_apply_author_and_label_without_age_cutoff(self) -> None:
        repository = self.config()["repositories"][0]
        repository["labels"] = ["agent-ready"]
        values = [
            {
                **self.issue("new", 1),
                "author": {"login": "owner"},
                "labels": [{"name": "agent-ready"}],
            },
            {
                **self.issue("old", 2),
                "createdAt": "2026-08-26T23:59:00Z",
                "author": {"login": "owner"},
                "labels": [{"name": "agent-ready"}],
            },
            {
                **self.issue("other", 3),
                "author": {"login": "someone"},
                "labels": [{"name": "agent-ready"}],
            },
            {**self.issue("unlabeled", 4), "author": {"login": "owner"}, "labels": []},
        ]
        metadata = {
            "id": "R_1",
            "nameWithOwner": "owner/repo",
            "isArchived": False,
            "hasIssuesEnabled": True,
        }
        calls = [
            subprocess.CompletedProcess([], 0, json.dumps(metadata), ""),
            subprocess.CompletedProcess([], 0, json.dumps(values), ""),
        ]
        with mock.patch.object(WATCHER, "command", side_effect=calls):
            eligible = WATCHER.list_issues(repository, "owner")
        self.assertEqual(["new", "old"], [issue["id"] for issue in eligible])

    def test_issue_filter_includes_backlog_through_poll_boundary(self) -> None:
        repository = self.config()["repositories"][0]
        repository["labels"] = ["agent-ready"]
        boundary = dt.datetime(2026, 8, 27, 1, 0, 1, tzinfo=dt.timezone.utc)
        values = [
            {
                **self.issue("boundary", 1),
                "createdAt": "2026-08-27T01:00:01Z",
                "author": {"login": "owner"},
                "labels": [{"name": "agent-ready"}],
            },
            {
                **self.issue("backlog", 2),
                "createdAt": "2026-08-27T00:00:00Z",
                "author": {"login": "owner"},
                "labels": [{"name": "agent-ready"}],
            },
        ]
        metadata = {
            "id": "R_1",
            "nameWithOwner": "owner/repo",
            "isArchived": False,
            "hasIssuesEnabled": True,
        }
        calls = [
            subprocess.CompletedProcess([], 0, json.dumps(metadata), ""),
            subprocess.CompletedProcess([], 0, json.dumps(values), ""),
        ]
        with mock.patch.object(WATCHER, "command", side_effect=calls):
            eligible = WATCHER.list_issues(
                repository, "owner", created_through=boundary
            )
        self.assertEqual(["boundary", "backlog"], [issue["id"] for issue in eligible])

    def test_repeated_full_scans_include_backlog_and_deduplicate_node_id(self) -> None:
        config, ledger = self.config(), self.ledger()
        ledger.set_metadata("poll_cursor:owner/repo", "2099-01-01T00:00:00+00:00")
        issue = {
            **self.issue(),
            "createdAt": "2026-08-27T01:00:01Z",
            "author": {"login": "owner"},
            "labels": [{"name": "agent-ready"}],
        }
        metadata = {
            "id": "R_1",
            "nameWithOwner": "owner/repo",
            "isArchived": False,
            "hasIssuesEnabled": True,
        }
        empty = subprocess.CompletedProcess([], 0, "[]", "")
        visible = subprocess.CompletedProcess([], 0, json.dumps([issue]), "")
        repo = subprocess.CompletedProcess([], 0, json.dumps(metadata), "")
        boundaries = [
            dt.datetime(2026, 8, 27, 1, 0, 1, 900000, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 8, 27, 1, 0, 2, 900000, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 8, 27, 1, 0, 2, 950000, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 8, 27, 1, 0, 3, 900000, tzinfo=dt.timezone.utc),
        ]
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "now", side_effect=boundaries),
            mock.patch.object(
                WATCHER,
                "command",
                side_effect=[repo, empty, repo, visible, repo, visible],
            ),
        ):
            first = WATCHER.poll(config, ledger)
            second = WATCHER.poll(config, ledger)
            repeated = WATCHER.poll(config, ledger)
        self.assertEqual(0, first["enqueued"])
        self.assertEqual(1, second["enqueued"])
        self.assertEqual(0, repeated["enqueued"])
        self.assertEqual(1, len(ledger.snapshot()["issues"]))

    def test_doctor_does_not_initialize_sqlite_ledger(self) -> None:
        config = self.config()
        with (
            mock.patch.object(
                WATCHER.sys,
                "argv",
                [
                    "issue_watcher.py",
                    "doctor",
                    "--config",
                    str(self.root / "config.json"),
                ],
            ),
            mock.patch.object(WATCHER, "load_config", return_value=config),
            mock.patch.object(WATCHER, "doctor", return_value={"ok": True}),
            mock.patch.object(
                WATCHER,
                "Ledger",
                side_effect=AssertionError("doctor must stay read-only"),
            ),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(0, WATCHER.main())

    def test_claim_many_starts_three_and_leaves_the_fourth_queued(self) -> None:
        ledger = self.ledger()
        for number in range(1, 5):
            ledger.enqueue(self.issue(f"I_kwDO{number}", number))
        claimed = ledger.claim_many(3)
        self.assertEqual([1, 2, 3], [item["issue_number"] for item in claimed])
        self.assertEqual("queued", ledger.snapshot()["issues"][3]["status"])

    def test_issue_agent_label_overrides_repository_default(self) -> None:
        config = self.config()
        self.assertEqual("codex", WATCHER.select_agent({"labels": []}, config))
        self.assertEqual(
            "claude",
            WATCHER.select_agent({"labels": [{"name": "agent:claude"}]}, config),
        )
        with self.assertRaisesRegex(WATCHER.WatcherError, "multiple agent labels"):
            WATCHER.select_agent(
                {"labels": [{"name": "agent:codex"}, {"name": "agent:claude"}]}, config
            )

    def test_pi_task_spec_prepends_workflow_skill_in_every_mode(self) -> None:
        base_run = {
            "url": self.issue()["url"],
            "issue_number": 1,
            "attempt_number": 1,
            "run_id": "run-9",
        }
        conflict_run = dict(
            base_run,
            conflict_context={"pr_url": "https://github.com/o/r/pull/7"},
        )
        cases = (("standard", base_run), ("lite", base_run), ("standard", conflict_run))
        self.assertIn("/skill:dynamic-work-flow-guide", WATCHER.PI_WORKFLOW_PREAMBLE)
        for mode, run in cases:
            config = self.config()
            config.setdefault("policy", {})["worker_mode"] = mode
            original = WATCHER.prompt_for(run, config)
            with self.subTest(mode=mode, conflict="conflict_context" in run):
                self.assertEqual(
                    WATCHER.PI_WORKFLOW_PREAMBLE + original,
                    WATCHER.task_spec_for(run, config, "pi"),
                )
                for agent in ("codex", "claude"):
                    spec = WATCHER.task_spec_for(run, config, agent)
                    self.assertEqual(original, spec)

    def test_dispatch_builds_task_spec_for_the_finally_selected_agent(self) -> None:
        cases = (
            ("pi", [], "pi"),
            ("codex", [{"name": "agent:pi"}], "pi"),
            ("pi", [{"name": "agent:codex"}], "codex"),
            ("codex", [], "codex"),
        )
        for (default_agent, labels, expected), mode in itertools.product(
            cases, ("standard", "lite")
        ):
            with self.subTest(default=default_agent, labels=labels, mode=mode):
                config = self.config()
                config["orca"]["allowed_agents"].append("pi")
                config["orca"]["default_agent"] = default_agent
                config.setdefault("policy", {})["worker_mode"] = mode
                ledger = WATCHER.Ledger(
                    self.root / f"spec-{default_agent}-{expected}-{mode}.db",
                    lease_seconds=20,
                )
                self.addCleanup(ledger.close)
                issue = self.issue()
                ledger.enqueue(issue)
                claimed = ledger.claim_next()
                assert claimed is not None
                eligible = dict(issue, author={"login": "owner"}, labels=labels)
                with (
                    mock.patch.object(WATCHER, "github_login", return_value="owner"),
                    mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
                    mock.patch.object(
                        WATCHER,
                        "orca_call",
                        side_effect=[
                            {"ok": True, "result": {"task": {"id": "task-1"}}},
                            {
                                "ok": True,
                                "result": {
                                    "dispatch": {"id": "dispatch-1"},
                                    "worktree": {
                                        "id": f"repo::{self.root / 'issue-1'}",
                                        "path": str(self.root / "issue-1"),
                                        "branch": "refs/heads/issue-1",
                                    },
                                },
                            },
                            {"ok": True, "result": {}},
                        ],
                    ) as orca_call,
                ):
                    WATCHER.dispatch_one(config, ledger, "run-1", claimed)
                task_argv = orca_call.call_args_list[0].args[1:]
                self.assertEqual(("orchestration", "task-create"), task_argv[:2])
                spec = task_argv[task_argv.index("--spec") + 1]
                preamble = WATCHER.PI_WORKFLOW_PREAMBLE
                body = spec.removeprefix(preamble) if expected == "pi" else spec
                self.assertEqual(expected == "pi", spec.startswith(preamble))
                self.assertNotIn("dynamic-work-flow-guide", body)
                self.assertEqual(mode == "lite", "lite single-session mode" in body)
                argv = orca_call.call_args_list[1].args[1:]
                self.assertEqual(("orchestration", "worker-start"), argv[:2])
                self.assertEqual(expected, argv[argv.index("--agent") + 1])

    def test_dispatch_creates_orca_child_worker_with_selected_agent(self) -> None:
        self.assert_worker_start_launch_args("codex", [])

    def test_dispatch_passes_configured_model_and_effort(self) -> None:
        self.assert_worker_start_launch_args(
            "pi",
            ["--model", "openai/gpt-5", "--effort", "high"],
            {"model": "openai/gpt-5", "effort": "high"},
        )

    def test_dispatch_passes_configured_model_without_effort(self) -> None:
        self.assert_worker_start_launch_args(
            "pi", ["--model", "openai/gpt-5"], {"model": "openai/gpt-5"}
        )

    def test_dispatch_resolves_override_then_general_then_agent_default(self) -> None:
        general = {"pi": {"model": "openai/general", "effort": "low"}}
        overrides = {
            "issue-repair": {"pi": {"model": "openai/repair", "effort": "high"}},
            "pr-conflict": {"pi": {"model": "openai/conflict"}},
        }
        general_args = ["--model", "openai/general", "--effort", "low"]
        repair_args = ["--model", "openai/repair", "--effort", "high"]
        conflict_args = ["--model", "openai/conflict"]
        cases = (
            (general, overrides, repair_args, conflict_args),
            ({}, overrides, repair_args, conflict_args),
            (
                general,
                {"issue-repair": {"pi": {"model": "openai/repair"}}},
                ["--model", "openai/repair"],
                general_args,
            ),
            (general, {}, general_args, general_args),
            (general, {"pr-conflict": {"codex": {"model": "x"}}}, *[general_args] * 2),
            (general, None, general_args, general_args),
            ({}, {}, [], []),
        )
        for number, (launch, work_types, repair, conflict) in enumerate(cases):
            for is_conflict, mode, retry in itertools.product(
                (False, True), ("standard", "lite"), (False, True)
            ):
                if is_conflict and not retry:
                    continue  # A conflict attempt always follows an earlier attempt.
                with self.subTest(
                    case=number, conflict=is_conflict, mode=mode, retry=retry
                ):
                    argvs, result, _ = self.dispatch_worker_start(
                        launch, work_types, conflict=is_conflict, mode=mode, retry=retry
                    )
                    self.assertEqual("running", result["status"])
                    self.assertEqual(1, len(argvs))
                    expected = conflict if is_conflict else repair
                    self.assertEqual(
                        ["--timeout-ms", "60000", *expected],
                        argvs[0][argvs[0].index("--timeout-ms") :],
                    )

    def test_dispatch_model_failure_is_reported_without_another_model(self) -> None:
        failure = WATCHER.OrcaCommandError("unknown model openai/repair", {})
        launch = {"pi": {"model": "openai/repair"}}
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                argvs, result, ledger = self.dispatch_worker_start(
                    {"pi": {"model": "openai/general"}},
                    {"issue-repair": launch, "pr-conflict": launch},
                    conflict=conflict,
                    failure=failure,
                )
                self.assertNotEqual("running", result["status"])
                self.assertEqual(1, len(argvs))
                self.assertIn("openai/repair", argvs[0])
                attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
                self.assertIn("unknown model openai/repair", attempt["summary"])

    def dispatch_worker_start(
        self,
        launch: dict[str, Any],
        work_types: dict[str, Any] | None,
        *,
        conflict: bool = False,
        mode: str = "standard",
        retry: bool = False,
        failure: Exception | None = None,
    ) -> tuple[list[list[str]], dict[str, Any], WATCHER.Ledger]:
        """Dispatch one Issue and return worker-start argv, result, and ledger."""
        config = self.config()
        config["orca"]["allowed_agents"].append("pi")
        config["orca"]["default_agent"] = "pi"
        config["orca"]["agent_launch"] = launch
        if work_types is not None:
            config["orca"]["work_type_launch"] = work_types
        config.setdefault("policy", {})["worker_mode"] = mode
        ledger = WATCHER.Ledger(
            self.root / f"launch-{uuid.uuid4()}.db", lease_seconds=20, max_attempts=2
        )
        self.addCleanup(ledger.close)
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        if retry:
            ledger.finish(claimed["node_id"], 1, "failed", summary="first try")
            ledger.enqueue(issue)
            claimed = ledger.claim_next()
            assert claimed is not None
            self.assertEqual(2, claimed["attempt_number"])
        worktree = self.root / "issue-1"
        argvs: list[list[str]] = []

        def fake_orca(_config: Any, *args: str) -> dict[str, Any]:
            if args[:2] != ("orchestration", "worker-start"):
                return {"ok": True, "result": {}}
            argvs.append(list(args))
            if failure is not None:
                raise failure
            return {
                "ok": True,
                "result": {
                    "dispatch": {"id": "dispatch-1"},
                    "worktree": {
                        "id": f"repo::{worktree}",
                        "path": str(worktree),
                        "branch": "refs/heads/issue-1",
                    },
                },
            }

        context = {"pr_number": 7, "pr_url": "https://github.com/o/r/pull/7"}
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-1"),
            mock.patch.object(
                WATCHER, "preferred_worktree_base_branch", return_value=None
            ),
            mock.patch.object(WATCHER, "command"),
            mock.patch.object(
                ledger,
                "conflict_context_for_attempt",
                return_value=context if conflict else None,
            ),
            mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca),
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        return argvs, result, ledger

    def assert_worker_start_launch_args(
        self, agent: str, expected: list[str], launch: dict[str, str] | None = None
    ) -> None:
        config = self.config()
        if launch is not None:
            config["orca"]["allowed_agents"].append(agent)
            config["orca"]["agent_launch"] = {agent: launch}
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(
            issue, author={"login": "owner"}, labels=[{"name": f"agent:{agent}"}]
        )
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(
                WATCHER, "list_issues", return_value=[eligible]
            ) as list_issues,
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-1"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {
                        "ok": True,
                        "result": {
                            "dispatch": {"id": "dispatch-1"},
                            "worktree": {
                                "id": f"repo::{self.root / 'issue-1'}",
                                "path": str(self.root / "issue-1"),
                                "branch": "refs/heads/issue-1",
                            },
                        },
                    },
                    {"ok": True, "result": {}},
                ],
            ) as orca_call,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("running", result["status"])
        argv = orca_call.call_args_list[0].args[1:]
        self.assertEqual(("orchestration", "worker-start"), argv[:2])
        self.assertEqual(
            ("--agent", agent, "--setup", "run", "--timeout-ms", "60000", *expected),
            argv[argv.index("--agent") :],
        )
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual(agent, attempt["agent_id"])
        self.assertEqual("dispatch-1", attempt["orca_dispatch_id"])
        self.assertEqual({}, list_issues.call_args.kwargs)

    def test_dispatch_accepts_concise_worker_start_receipt_with_local_workspace(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "concise-issue-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                "owner/issue-1-attempt-1",
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-concise"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_concise",
                            "taskId": "task-concise",
                            "workspace": f"repo::{worktree}",
                        },
                    },
                    {"ok": True, "result": {}},
                ],
            ) as orca_call,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("running", result["status"])
        self.assertEqual(2, len(orca_call.call_args_list))
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("ctx_concise", attempt["orca_dispatch_id"])
        self.assertEqual(f"repo::{worktree}", attempt["orca_worktree_id"])
        self.assertEqual(str(worktree), attempt["worktree_path"])
        self.assertEqual("owner/issue-1-attempt-1", attempt["branch"])

    def test_dispatch_falls_back_to_orca_worktree_show_for_concise_workspace(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        missing_path = self.root / "not-local-issue-1"
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-show"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {
                        "ok": True,
                        "result": {
                            "dispatchId": "ctx_show",
                            "taskId": "task-show",
                            "workspace": f"repo::{missing_path}",
                        },
                    },
                    {
                        "ok": True,
                        "result": {
                            "worktree": {
                                "id": f"repo::{missing_path}",
                                "path": str(missing_path),
                                "branch": "refs/heads/owner/issue-1-attempt-1",
                            }
                        },
                    },
                    {"ok": True, "result": {}},
                ],
            ) as orca_call,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("running", result["status"])
        self.assertEqual(("worktree", "show"), orca_call.call_args_list[1].args[1:3])
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("ctx_show", attempt["orca_dispatch_id"])
        self.assertEqual(f"repo::{missing_path}", attempt["orca_worktree_id"])
        self.assertEqual(str(missing_path), attempt["worktree_path"])
        self.assertEqual("owner/issue-1-attempt-1", attempt["branch"])

    def test_orca_identities_cannot_be_reused_by_another_attempt_or_issue(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        first = ledger.claim_next()
        assert first is not None
        identities = {
            "run_id": str(uuid.uuid4()),
            "agent_id": "codex",
            "orca_task_id": "task-1",
            "orca_dispatch_id": "dispatch-1",
            "orca_worktree_id": f"repo::{self.root / 'issue-1'}",
            "worktree_path": str(self.root / "issue-1"),
            "branch": "issue-1-attempt-1",
        }
        ledger.assign_orca(first["node_id"], first["attempt_number"], **identities)
        ledger.finish(
            first["node_id"], first["attempt_number"], "needs-human", summary="retry"
        )

        ledger.enqueue(self.issue("I_kwDO2", 2))
        second = ledger.claim_next()
        assert second is not None
        for name in (
            "orca_task_id",
            "orca_dispatch_id",
            "orca_worktree_id",
            "worktree_path",
        ):
            candidate = {
                **identities,
                "run_id": str(uuid.uuid4()),
                "orca_task_id": "task-2",
                "orca_dispatch_id": "dispatch-2",
                "orca_worktree_id": f"repo::{self.root / 'issue-2'}",
                "worktree_path": str(self.root / "issue-2"),
                "branch": "issue-2-attempt-1",
                name: identities[name],
            }
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(WATCHER.OrcaIdentityError, name),
            ):
                ledger.assign_orca(
                    second["node_id"], second["attempt_number"], **candidate
                )

        history = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("dispatch-1", history["orca_dispatch_id"])
        self.assertEqual(str(self.root / "issue-1"), history["worktree_path"])

    def test_dispatch_identity_reuse_fails_closed_without_copying_identity(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue("I_kwDO-old", 9))
        old = ledger.claim_next()
        assert old is not None
        ledger.assign_orca(
            old["node_id"],
            old["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-old",
            orca_dispatch_id="dispatch-old",
            orca_worktree_id=f"repo::{self.root / 'shared'}",
            worktree_path=str(self.root / "shared"),
            branch="issue-9-attempt-1",
        )
        ledger.finish(
            old["node_id"], old["attempt_number"], "needs-human", summary="stopped"
        )
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-new"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {
                        "ok": True,
                        "result": {
                            "dispatch": {"id": "dispatch-new"},
                            "worktree": {
                                "id": f"repo::{self.root / 'shared'}",
                                "path": str(self.root / "shared"),
                                "branch": "refs/heads/issue-1-attempt-1",
                            },
                        },
                    },
                    {"ok": True, "result": {}},
                ],
            ) as orca_call,
            mock.patch.object(WATCHER, "create_blocked_worktree") as blocked,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)

        self.assertEqual("needs-human", result["status"])
        self.assertIn("reused recorded orca_worktree_id", result["summary"])
        self.assertFalse(blocked.called)
        self.assertEqual("worker-stop", orca_call.call_args_list[1].args[2])
        self.assertNotIn(
            "worktree", [call.args[1] for call in orca_call.call_args_list[1:]]
        )
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("task-new", attempt["orca_task_id"])
        self.assertEqual("dispatch-new", attempt["orca_dispatch_id"])
        self.assertIsNone(attempt["orca_worktree_id"])

    def test_failed_worker_fence_preserves_ids_and_blocks_retry_while_running(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue("I_kwDO-old", 9))
        old = ledger.claim_next()
        assert old is not None
        ledger.assign_orca(
            old["node_id"],
            old["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-old",
            orca_dispatch_id="dispatch-old",
            orca_worktree_id=f"repo::{self.root / 'shared'}",
            worktree_path=str(self.root / "shared"),
            branch="issue-9-attempt-1",
        )
        ledger.finish(
            old["node_id"], old["attempt_number"], "needs-human", summary="stopped"
        )
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-new"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {
                        "ok": True,
                        "result": {
                            "dispatch": {"id": "dispatch-new"},
                            "worktree": {
                                "id": f"repo::{self.root / 'shared'}",
                                "path": str(self.root / "shared"),
                                "branch": "refs/heads/issue-1-attempt-1",
                            },
                        },
                    },
                    WATCHER.WatcherError("stop failed"),
                ],
            ),
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)

        self.assertEqual("needs-human", result["status"])
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("task-new", attempt["orca_task_id"])
        self.assertEqual("dispatch-new", attempt["orca_dispatch_id"])
        with (
            mock.patch.object(WATCHER, "orca_call", return_value={"status": "running"}),
            self.assertRaisesRegex(WATCHER.WatcherError, "still running"),
        ):
            ledger.retry(issue["url"], self.repo, False, orca_cli="orca")

    def test_nonstalled_orca_error_cannot_record_duplicate_residual_worktree(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue("I_kwDO-old", 9))
        old = ledger.claim_next()
        assert old is not None
        ledger.assign_orca(
            old["node_id"],
            old["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-old",
            orca_dispatch_id="dispatch-old",
            orca_worktree_id=f"repo::{self.root / 'shared'}",
            worktree_path=str(self.root / "shared"),
            branch="issue-9-attempt-1",
        )
        ledger.finish(
            old["node_id"], old["attempt_number"], "needs-human", summary="stopped"
        )
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        residual = {
            "result": {
                "dispatchId": "dispatch-new",
                "worktree": {
                    "id": f"repo::{self.root / 'shared'}",
                    "path": str(self.root / "shared"),
                    "branch": "refs/heads/issue-1-attempt-1",
                },
            }
        }
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-new"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=WATCHER.OrcaCommandError("Orca failed", residual),
            ),
            mock.patch.object(WATCHER, "create_blocked_worktree") as blocked,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)

        self.assertEqual("needs-human", result["status"])
        self.assertFalse(blocked.called)
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("task-new", attempt["orca_task_id"])
        self.assertEqual("dispatch-new", attempt["orca_dispatch_id"])
        self.assertIsNone(attempt["orca_worktree_id"])

    def test_reused_task_id_stops_before_worker_start(self) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue("I_kwDO-old", 9))
        old = ledger.claim_next()
        assert old is not None
        ledger.assign_orca(
            old["node_id"],
            old["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-reused",
            orca_dispatch_id="dispatch-old",
            orca_worktree_id=f"repo::{self.root / 'old'}",
            worktree_path=str(self.root / "old"),
            branch="issue-9-attempt-1",
        )
        ledger.finish(
            old["node_id"], old["attempt_number"], "needs-human", summary="stopped"
        )
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-reused"),
            mock.patch.object(WATCHER, "orca_call") as orca_call,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)

        self.assertEqual("needs-human", result["status"])
        self.assertIn("reused recorded orca_task_id", result["summary"])
        orca_call.assert_not_called()

    def test_incomplete_worker_receipt_stops_without_fallback_worktree(self) -> None:
        config = self.config()
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-new"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {"ok": True, "result": {"dispatch": {"id": "dispatch-new"}}},
                    {"ok": True, "result": {}},
                ],
            ) as orca_call,
            mock.patch.object(WATCHER, "create_blocked_worktree") as blocked,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)

        self.assertEqual("needs-human", result["status"])
        self.assertIn("omitted its worktree identity", result["summary"])
        self.assertFalse(blocked.called)
        self.assertEqual("worker-stop", orca_call.call_args_list[1].args[2])

    def test_same_attempt_cannot_replace_recorded_orca_identity(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        identities = {
            "run_id": str(uuid.uuid4()),
            "agent_id": "codex",
            "orca_task_id": "task-1",
            "orca_dispatch_id": "dispatch-1",
            "orca_worktree_id": f"repo::{self.root / 'issue-1'}",
            "worktree_path": str(self.root / "issue-1"),
            "branch": "issue-1-attempt-1",
        }
        ledger.assign_orca(claimed["node_id"], claimed["attempt_number"], **identities)
        with self.assertRaisesRegex(
            WATCHER.OrcaIdentityError, "replace recorded orca_dispatch_id"
        ):
            ledger.assign_orca(
                claimed["node_id"],
                claimed["attempt_number"],
                **{**identities, "orca_dispatch_id": "dispatch-replacement"},
            )

    def test_prompt_requires_literal_receipt_prefix_with_one_line_example(self) -> None:
        prompt = WATCHER.prompt_for(
            {
                "url": self.issue()["url"],
                "attempt_number": 2,
                "run_id": "run-6",
            },
            self.config(),
        )
        self.assertIn("literal prefix `AUTOPILOT_RESULT: `", prompt)
        expected = (
            'AUTOPILOT_RESULT: {"status":"needs-human","summary":"explain why",'
            '"run_id":"<assigned run ID>","worktree_path":"<absolute worktree path>",'
            '"branch":"<assigned branch>"}'
        )
        receipt_lines = [
            line for line in prompt.splitlines() if line.startswith("AUTOPILOT_RESULT")
        ]
        self.assertEqual([expected], receipt_lines)
        parsed_receipt = WATCHER.parse_receipt(receipt_lines[0])
        assert parsed_receipt is not None
        self.assertEqual("needs-human", parsed_receipt["status"])

    def test_parser_uses_last_valid_exact_receipt_line(self) -> None:
        output = "\n".join(
            [
                'AUTOPILOT_RESULT: {"status":"blocked","summary":"older"}',
                'debug: AUTOPILOT_RESULT: {"status":"failed","summary":"ordinary log"}',
                'AUTOPILOT_RESULT: {"status":"needs-human","summary":"scope expanded"}',
                "AUTOPILOT_RESULT: {not-json}",
            ]
        )
        self.assertEqual(
            {"status": "needs-human", "summary": "scope expanded"},
            WATCHER.parse_receipt(output),
        )

    def test_unavailable_agent_still_creates_visible_blocked_worktree(self) -> None:
        config = self.config()
        config["orca"]["allowed_agents"] = ["codex"]
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        eligible = dict(
            issue, author={"login": "owner"}, labels=[{"name": "agent:claude"}]
        )
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-1"),
            mock.patch.object(
                WATCHER,
                "create_blocked_worktree",
                return_value={
                    "id": f"repo::{self.root / 'blocked'}",
                    "path": str(self.root / "blocked"),
                    "branch": "refs/heads/blocked",
                },
            ),
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("needs-human", result["status"])
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("task-1", attempt["orca_task_id"])
        self.assertEqual(f"repo::{self.root / 'blocked'}", attempt["orca_worktree_id"])

    def test_dispatch_preflight_failure_does_not_leave_claim_stuck(self) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        with (
            mock.patch.object(
                WATCHER,
                "github_login",
                side_effect=WATCHER.WatcherError("request: EOF"),
            ),
            mock.patch.object(WATCHER, "create_blocked_worktree", return_value={}),
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("needs-human", result["status"])
        self.assertEqual("needs-human", ledger.snapshot()["issues"][0]["status"])

    def test_prompt_stall_preserves_real_orca_worker_without_duplicate(self) -> None:
        config = self.config()
        ledger = self.ledger()
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "stalled-worker"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                "stalled-worker",
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        response = {
            "result": {
                "dispatchId": "dispatch-stalled",
                "lastError": "agent_prompt_stalled",
                "effects": [{"kind": "worktree", "id": f"repo::{worktree}"}],
            }
        }
        eligible = dict(issue, author={"login": "owner"}, labels=[])
        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[eligible]),
            mock.patch.object(WATCHER, "create_orca_task", return_value="task-stalled"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=WATCHER.OrcaCommandError("Orca command failed", response),
            ),
            mock.patch.object(WATCHER, "create_blocked_worktree") as blocked,
        ):
            result = WATCHER.dispatch_one(config, ledger, "run-1", claimed)
        self.assertEqual("running", result["status"])
        self.assertFalse(blocked.called)
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual("dispatch-stalled", attempt["orca_dispatch_id"])
        self.assertEqual(str(worktree), attempt["worktree_path"])

    def test_completed_orca_worker_requires_verified_receipt(self) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "orca-worktree"
        branch = "issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, sha, sha)
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=evidence["run_id"],
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id="repo::worktree",
            worktree_path=str(worktree),
            branch=branch,
        )
        receipt = "AUTOPILOT_RESULT: " + json.dumps(
            {
                "status": "ready-for-review",
                "summary": "verified",
                **evidence,
            }
        )
        with mock.patch.object(
            WATCHER,
            "orca_call",
            side_effect=[
                {
                    "ok": True,
                    "result": {
                        "dispatch": {"status": "completed", "outcome": "succeeded"}
                    },
                },
                {"ok": True, "result": {"rows": [{"text": receipt}]}},
                {"ok": True, "result": {}},
                {"ok": True, "result": {}},
            ],
        ):
            completed = WATCHER.reconcile_workers(config, ledger)
        self.assertEqual("ready-for-review", completed[0]["status"], completed)
        self.assertEqual("ready-for-review", ledger.snapshot()["issues"][0]["status"])

    def test_completed_worker_with_invalid_receipt_is_retryable_failure(self) -> None:
        completed, attempt = self.reconcile_invalid_output(
            'AUTOPILOT_RESULT {"status":"needs-human","summary":"scope expanded"}',
            {"result": {"dispatch": {"status": "completed", "outcome": "succeeded"}}},
        )
        self.assertEqual("failed", completed["status"])
        self.assertIn("missing required colon", completed["summary"])
        self.assertEqual("failed", attempt["status"])
        self.assertIn("missing required colon", attempt["summary"])

    def test_stalled_worker_with_invalid_json_receipt_is_retryable_failure(
        self,
    ) -> None:
        completed, attempt = self.reconcile_invalid_output(
            "AUTOPILOT_RESULT: {not-json}",
            {
                "result": {
                    "dispatch": {
                        "status": "failed",
                        "lastError": "agent_prompt_stalled",
                    }
                }
            },
        )
        self.assertEqual("failed", completed["status"])
        self.assertIn("invalid JSON", completed["summary"])
        self.assertEqual("failed", attempt["status"])
        self.assertIn("invalid JSON", attempt["summary"])

    def test_load_config_accepts_config_without_activation_cutoff(self) -> None:
        path = self.root / "config.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "state_db": str(self.db),
                    "policy": {
                        "scope_approval": "eligible-issue",
                        "publication": "never",
                    },
                    "repositories": [
                        {
                            "repository": "owner/repo",
                            "repo_path": str(self.repo),
                            "author": "@me",
                            "labels": ["agent-ready"],
                        }
                    ],
                    "orca": {
                        "cli": sys.executable,
                        "default_agent": "codex",
                        "allowed_agents": ["codex"],
                    },
                    "lease_timeout_seconds": 20,
                }
            ),
            encoding="utf-8",
        )
        loaded = WATCHER.load_config(path)
        self.assertNotIn("activate_after", loaded["repositories"][0])

    def test_load_config_validates_agent_launch(self) -> None:
        config = self.config()
        config["state_db"] = str(self.db)
        config["repositories"][0]["repo_path"] = str(self.repo)
        path = self.root / "config.json"
        valid = [
            {},
            {"pi": {"model": "provider/model", "effort": "off"}},
            {"codex": {"model": "gpt-5", "effort": "provider-default"}},
        ]
        for launch in valid:
            with self.subTest(launch=launch):
                config["orca"]["agent_launch"] = launch
                path.write_text(json.dumps(config), encoding="utf-8")
                loaded = WATCHER.load_config(path)
                self.assertEqual(launch, loaded["orca"]["agent_launch"])

        invalid = [
            ([], "agent_launch must be an object"),
            ({"pi": {"model": "  "}}, "model must be a non-empty string"),
            ({"pi": {"effort": "low"}}, "model must be a non-empty string"),
            ({"pi": {"model": "model"}}, "model must use provider/id"),
            (
                {"pi": {"model": "provider/model", "effort": "extra"}},
                "effort must be one of",
            ),
        ]
        for launch, message in invalid:
            with self.subTest(launch=launch):
                config["orca"]["agent_launch"] = launch
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(WATCHER.WatcherError, message):
                    WATCHER.load_config(path)

    def test_load_config_validates_work_type_launch(self) -> None:
        config = self.config()
        config["state_db"] = str(self.db)
        config["repositories"][0]["repo_path"] = str(self.repo)
        path = self.root / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        self.assertNotIn("work_type_launch", WATCHER.load_config(path)["orca"])
        launch = {"pi": {"model": "provider/model", "effort": "off"}}
        work_types = (
            "issue-repair",
            "pr-conflict",
            "issue-handoff",
            "local-dev",
            "branch-sync",
        )
        valid: list[Any] = [{}, {"issue-repair": {}}, dict.fromkeys(work_types, launch)]
        for value in valid:
            with self.subTest(value=value):
                config["orca"]["work_type_launch"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                loaded = WATCHER.load_config(path)
                self.assertEqual(value, loaded["orca"]["work_type_launch"])

        prefix = r"orca\.work_type_launch"
        invalid: list[tuple[Any, str]] = [
            ([], f"{prefix} must be an object"),
            ({"review": launch}, f"{prefix}.review is unknown"),
            ({"local-dev": []}, f"{prefix}.local-dev must be an object"),
            ({"local-dev": {"pi": {"effort": "low"}}}, "pi.model must be a non-empty"),
            ({"local-dev": {"pi": {"model": "m"}}}, "pi.model must use provider/id"),
            (
                {"local-dev": {"pi": {"model": "p/m", "effort": "extra"}}},
                f"{prefix}.local-dev.pi.effort must be one of",
            ),
        ]
        for value, message in invalid:
            with self.subTest(value=value):
                config["orca"]["work_type_launch"] = value
                path.write_text(json.dumps(config), encoding="utf-8")
                with self.assertRaisesRegex(WATCHER.WatcherError, message):
                    WATCHER.load_config(path)

    def test_load_config_requires_positive_automatic_attempt_limit(self) -> None:
        config = self.config()
        config["max_attempts"] = 0
        config["state_db"] = str(config["state_db"])
        config["repositories"][0]["repo_path"] = str(self.repo)
        path = self.root / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")

        with self.assertRaisesRegex(
            WATCHER.WatcherError, "max_attempts must be positive"
        ):
            WATCHER.load_config(path)

    def doctor_with_orca_cli(self, executable: str) -> dict:
        config = self.config()
        config["orca"]["cli"] = executable
        config["repositories"][0]["repo_path"] = self.repo.resolve()
        healthy = subprocess.CompletedProcess([], 0, str(self.repo.resolve()), "")
        with (
            mock.patch.object(WATCHER.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(WATCHER, "command", return_value=healthy),
            mock.patch.object(WATCHER, "repository_metadata"),
            mock.patch.object(
                WATCHER,
                "orca_call",
                return_value={"result": {"runtime": {"state": "ready"}}},
            ),
        ):
            return WATCHER.doctor(config)

    def test_doctor_accepts_executable_absolute_orca_cli(self) -> None:
        executable = FakeOrca(self.root, {}).cli
        result = self.doctor_with_orca_cli(executable)
        self.assertTrue(result["orca"])
        self.assertTrue(result["ok"])

    def test_doctor_rejects_non_executable_absolute_orca_cli(self) -> None:
        executable = FakeOrca(self.root, {}).cli
        with mock.patch.object(WATCHER.os, "access", return_value=False):
            result = self.doctor_with_orca_cli(executable)
        self.assertFalse(result["orca"])
        self.assertFalse(result["ok"])

    def test_doctor_rejects_missing_absolute_orca_cli(self) -> None:
        result = self.doctor_with_orca_cli(str(self.root / "missing-orca"))
        self.assertFalse(result["orca"])
        self.assertFalse(result["ok"])

    def test_success_receipt_must_resolve_to_registered_repair_worktree(self) -> None:
        worktree = self.root / "repair-worktree"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                "repair/issue-1-attempt-1",
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, "repair/issue-1-attempt-1", sha, sha)
        WATCHER.validate_attempt(self.repo, evidence)
        invalid = dict(evidence, branch="main")
        with self.assertRaisesRegex(WATCHER.WatcherError, "repair worktree"):
            WATCHER.validate_attempt(self.repo, invalid)

    def test_success_receipt_must_match_reviewed_commit_and_issue(self) -> None:
        worktree = self.root / "repair-worktree"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                "repair/issue-1-attempt-1",
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        url = self.issue()["url"]
        WATCHER.validate_attempt(
            self.repo,
            self.repair_evidence(worktree, "repair/issue-1-attempt-1", sha, sha),
            url=url,
        )
        other_review = self.repair_evidence(
            worktree, "repair/issue-1-attempt-1", sha, "f" * 40
        )
        other_review["head_sha"] = (
            sha  # the live HEAD is not the commit the ledger reviewed
        )
        with self.assertRaisesRegex(WATCHER.WatcherError, "reviewed local result"):
            WATCHER.validate_attempt(self.repo, other_review, url=url)
        evidence = self.repair_evidence(worktree, "repair/issue-1-attempt-1", sha, sha)
        with self.assertRaisesRegex(WATCHER.WatcherError, "reviewed local result"):
            WATCHER.validate_attempt(
                self.repo, evidence, url="https://github.com/owner/repo/issues/999"
            )

    def test_receipt_identity_must_match_coordinator_assignment(self) -> None:
        repository = {"repo_path": self.repo}
        run = {
            "run_id": "assigned",
            "worktree_path": "/assigned",
            "branch": "repair/assigned",
        }
        receipt = {
            "status": "ready-for-review",
            "summary": "done",
            "run_id": "other",
            "worktree_path": "/assigned",
            "branch": "repair/assigned",
            "base_sha": "base",
            "head_sha": "head",
        }
        status, summary, evidence = WATCHER.verified_receipt(receipt, repository, run)
        self.assertEqual("needs-human", status)
        self.assertIn("coordinator-assigned", summary)
        self.assertEqual({}, evidence)

    def test_explicit_discard_rejects_old_attempt_and_creates_new_number(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "discard-me"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, sha, sha)
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=evidence["run_id"],
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch=branch,
        )
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "ready-for-review",
            summary="review me",
            **evidence,
        )
        self.assertEqual(2, ledger.retry(self.issue()["url"], self.repo, True))
        self.assertFalse(worktree.exists())
        retried = ledger.claim_next()
        assert retried is not None
        self.assertEqual(2, retried["attempt_number"])
        with self.assertRaisesRegex(WATCHER.OrcaIdentityError, "orca_worktree_id"):
            ledger.assign_orca(
                retried["node_id"],
                retried["attempt_number"],
                run_id=str(uuid.uuid4()),
                agent_id="codex",
                orca_task_id="task-2",
                orca_dispatch_id="dispatch-2",
                orca_worktree_id=f"repo::{worktree}",
                worktree_path=str(self.root / "attempt-2"),
                branch="issue-1-attempt-2",
            )
        ledger.assign_orca(
            retried["node_id"],
            retried["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-2",
            orca_dispatch_id="dispatch-2",
            orca_worktree_id=f"repo::{self.root / 'attempt-2'}",
            worktree_path=str(self.root / "attempt-2"),
            branch="issue-1-attempt-2",
        )
        history = ledger.snapshot()["issues"][0]["attempt_history"]
        self.assertEqual("rejected", history[0]["status"])
        self.assertNotEqual(
            history[0]["orca_worktree_id"], history[1]["orca_worktree_id"]
        )

    def test_discard_refuses_receipt_branch_that_does_not_match_worktree(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "keep-me"
        branch = "repair/actual"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, "repair/not-actual", sha, sha)
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "needs-human",
            summary="bad receipt",
            **evidence,
        )
        with self.assertRaisesRegex(WATCHER.WatcherError, "do not match"):
            ledger.retry(self.issue()["url"], self.repo, True)
        self.assertTrue(worktree.exists())

    def test_explicit_accept_closes_issue_and_retries_after_close_failure(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        worktree = self.root / "accept-me"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        change = worktree / "fixed.txt"
        change.write_text("fixed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "fixed.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(worktree), "commit", "-m", "fix"],
            check=True,
            stdout=subprocess.PIPE,
        )
        head = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, base, head)
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "ready-for-review",
            summary="review me",
            **evidence,
        )
        with mock.patch.object(
            WATCHER,
            "close_github_issue",
            side_effect=[WATCHER.WatcherError("close failed"), None],
        ) as close_issue:
            with self.assertRaisesRegex(WATCHER.WatcherError, "close failed"):
                ledger.accept(self.issue()["url"], self.repo, "main")
            self.assertTrue(worktree.exists())
            self.assertEqual(
                "ready-for-review", ledger.snapshot()["issues"][0]["status"]
            )
            result = ledger.accept(self.issue()["url"], self.repo, "main")
        self.assertEqual("accepted", result["status"])
        self.assertEqual("closed", result["issue"])
        self.assertEqual(2, close_issue.call_count)
        close_issue.assert_called_with(self.issue()["url"])
        self.assertTrue((self.repo / "fixed.txt").is_file())
        self.assertFalse(worktree.exists())
        self.assertEqual("accepted", ledger.snapshot()["issues"][0]["status"])

    def test_accept_recovers_when_recorded_head_was_already_merged(self) -> None:
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        worktree = self.root / "merged-before-accept"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        (worktree / "fixed.txt").write_text("fixed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "fixed.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(worktree), "commit", "-m", "fix"],
            check=True,
            stdout=subprocess.PIPE,
        )
        head = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, base, head)
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "ready-for-review",
            summary="already merged",
            **evidence,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "merge", "--no-ff", "--no-edit", head],
            check=True,
            stdout=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "remove", str(worktree)],
            check=True,
            stdout=subprocess.PIPE,
        )

        with mock.patch.object(WATCHER, "close_github_issue") as close_issue:
            result = ledger.accept(self.issue()["url"], self.repo, "main")

        self.assertEqual("accepted", result["status"])
        self.assertEqual("closed", result["issue"])
        self.assertIn("cleanup_warning", result)
        close_issue.assert_called_once_with(self.issue()["url"])
        self.assertEqual("accepted", ledger.snapshot()["issues"][0]["status"])

    def test_parse_issue_dependencies_supports_english_chinese_and_urls(self) -> None:
        body = (
            "## 参考信息\n"
            "- Blocked by: #12, #4\n"
            "- **Depends on**: https://github.com/owner/repo/issues/7\n"
            "- 前置依赖：#4, #9\n"
            "- Blocked by: https://github.com/other/repo/issues/99\n"
        )
        deps = WATCHER.parse_issue_dependencies(body, "owner/repo")
        self.assertEqual([4, 7, 9, 12], deps)

    def test_claim_many_blocks_dependent_issue_until_dependency_accepted_or_closed(
        self,
    ) -> None:
        ledger = self.ledger()
        issue1 = self.issue("I_1", 1)
        issue2 = {**self.issue("I_2", 2), "body": "Blocked by: #1"}
        issue3 = {**self.issue("I_3", 3), "body": "Depends on: #99"}
        issue4 = self.issue("I_4", 4)
        for item in (issue1, issue2, issue3, issue4):
            ledger.enqueue(item)

        first_batch = ledger.claim_many(
            3, is_dependency_satisfied=lambda repo, num: False
        )
        self.assertEqual([1, 4], [item["issue_number"] for item in first_batch])

        snapshot = ledger.snapshot()
        self.assertEqual(2, snapshot["summary"]["waiting_on_dependencies"])
        by_num = {item["issue_number"]: item for item in snapshot["issues"]}
        self.assertEqual([1], by_num[2]["waiting_on"])
        self.assertEqual([99], by_num[3]["waiting_on"])

        # Once external #99 is closed, #3 can be claimed even while #1 is still running.
        second_batch = ledger.claim_many(
            3, is_dependency_satisfied=lambda repo, num: num == 99
        )
        self.assertEqual([3], [item["issue_number"] for item in second_batch])

        # Mark #1 accepted directly in ledger to simulate local merge & closure.
        ledger.connection.execute(
            "UPDATE issues SET status='accepted' WHERE node_id='I_1'"
        )
        third_batch = ledger.claim_many(
            3, is_dependency_satisfied=lambda repo, num: False
        )
        self.assertEqual([2], [item["issue_number"] for item in third_batch])

    def test_claim_many_accepts_tracked_dependency_closed_on_github(self) -> None:
        for status, expected in (
            ("discarded", [2]),
            ("failed", [2]),
            ("needs-human", [2]),
            ("ready-for-review", [2]),
            ("claimed", []),
            ("running", []),
            ("pr-open", []),
        ):
            with self.subTest(status=status):
                ledger = self.ledger()
                ledger.connection.execute("DELETE FROM events")
                ledger.connection.execute("DELETE FROM attempts")
                ledger.connection.execute("DELETE FROM issues")
                ledger.enqueue(self.issue("I_1", 1))
                ledger.enqueue({**self.issue("I_2", 2), "body": "Blocked by: #1"})
                ledger.connection.execute(
                    "UPDATE issues SET status=?, lease_started_at=? "
                    "WHERE node_id='I_1'",
                    (status, WATCHER.iso(WATCHER.now())),
                )

                still_open = ledger.claim_many(
                    3, is_dependency_satisfied=lambda repo, num: False
                )
                self.assertEqual([], still_open)
                closed = ledger.claim_many(
                    3, is_dependency_satisfied=lambda repo, num: num == 1
                )
                self.assertEqual(expected, [item["issue_number"] for item in closed])

    def test_claim_many_detects_dependency_cycle_and_blocks_issue(self) -> None:
        ledger = self.ledger()
        ledger.enqueue({**self.issue("I_1", 1), "body": "Blocked by: #2"})
        ledger.enqueue({**self.issue("I_2", 2), "body": "Blocked by: #1"})

        claimed = ledger.claim_many(3)
        self.assertEqual([], claimed)
        by_num = {item["issue_number"]: item for item in ledger.snapshot()["issues"]}
        self.assertEqual("blocked", by_num[1]["status"])
        self.assertEqual("blocked", by_num[2]["status"])
        self.assertIn("dependency cycle", by_num[1]["summary"])

    def test_reconcile_refreshes_heartbeat_on_new_output_and_stops_stalled_worker(
        self,
    ) -> None:
        config = self.config()
        config["worker_timeout_seconds"] = 2700
        config["heartbeat_timeout_seconds"] = 600
        ledger = self.ledger(attempts=2)
        ledger.enqueue(self.issue())
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        claimed = ledger.claim_next(at=t0)
        assert claimed is not None
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{self.root / 'wt-1'}",
            worktree_path=str(self.root / "wt-1"),
            branch="owner/issue-1-attempt-1",
            last_heartbeat=WATCHER.iso(t0),
        )

        # At t0 + 500s, new output arrives -> heartbeat refreshes, worker stays running.
        t1 = t0 + dt.timedelta(seconds=500)
        with mock.patch.object(
            WATCHER,
            "orca_call",
            side_effect=[
                {"ok": True, "result": {"status": "running"}},
                {"ok": True, "result": {"rows": [{"text": "running tests..."}]}},
            ],
        ):
            completed = WATCHER.reconcile_workers(config, ledger, at=t1)
        self.assertEqual([], completed)
        attempt = ledger.snapshot()["issues"][0]["attempt_history"][0]
        self.assertEqual(WATCHER.iso(t1), attempt["last_heartbeat"])

        # At t1 + 650s, same output -> heartbeat stalled -> worker stopped & marked
        # failed (retryable).
        t2 = t1 + dt.timedelta(seconds=650)
        with mock.patch.object(
            WATCHER,
            "orca_call",
            side_effect=[
                {"ok": True, "result": {"status": "running"}},
                {"ok": True, "result": {"rows": [{"text": "running tests..."}]}},
                {"ok": True, "result": {}},  # worker-stop
                {"ok": True, "result": {}},  # worktree set
                {"ok": True, "result": {}},  # worker-release
            ],
        ) as call:
            completed = WATCHER.reconcile_workers(config, ledger, at=t2)
        self.assertEqual(1, len(completed))
        self.assertEqual("failed", completed[0]["status"])
        self.assertIn("heartbeat stalled", completed[0]["summary"])
        self.assertIn(
            mock.call(
                config, "orchestration", "worker-stop", "--dispatch", "dispatch-1"
            ),
            call.call_args_list,
        )

    def test_reconcile_stops_worker_exceeding_hard_timeout_and_exports_patch(
        self,
    ) -> None:
        config = self.config()
        config["worker_timeout_seconds"] = 1000
        config["heartbeat_timeout_seconds"] = 900
        config["max_attempts"] = 1
        ledger = self.ledger(attempts=1)
        ledger.enqueue(self.issue())
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        claimed = ledger.claim_next(at=t0)
        assert claimed is not None
        worktree = self.root / "wt-timeout"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        (worktree / "partial.txt").write_text("wip\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "partial.txt"], check=True)
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch=branch,
            last_heartbeat=WATCHER.iso(t0),
        )

        t_late = t0 + dt.timedelta(seconds=4100)
        with mock.patch.object(
            WATCHER,
            "orca_call",
            side_effect=[
                {"ok": True, "result": {"status": "running"}},
                {"ok": True, "result": {"rows": [{"text": "still printing"}]}},
                {"ok": True, "result": {}},  # worker-stop
                {"ok": True, "result": {}},  # worktree set
                {"ok": True, "result": {}},  # worker-release
            ],
        ):
            completed = WATCHER.reconcile_workers(config, ledger, at=t_late)
        self.assertEqual(1, len(completed))
        self.assertEqual("needs-human", completed[0]["status"])
        self.assertIn("hard timeout", completed[0]["summary"])
        patch_path = Path(completed[0]["failure_patch_path"])
        self.assertTrue(patch_path.is_file())
        self.assertIn("partial.txt", patch_path.read_text(encoding="utf-8"))

    def dispatched(
        self, ledger: Any, t0: dt.datetime, **overrides: Any
    ) -> dict[str, Any]:
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next(at=t0)
        assert claimed is not None
        fields = {
            "run_id": str(uuid.uuid4()),
            "agent_id": "pi",
            "orca_task_id": "task-1",
            "orca_dispatch_id": "dispatch-1",
            "orca_worktree_id": f"repo::{self.root / 'wt-1'}",
            "worktree_path": str(self.root / "wt-1"),
            "branch": "owner/issue-1-attempt-1",
            "last_heartbeat": WATCHER.iso(t0),
            **overrides,
        }
        ledger.assign_orca(claimed["node_id"], claimed["attempt_number"], **fields)
        return fields

    def reconcile_with(
        self,
        ledger: Any,
        config: dict[str, Any],
        show: Any,
        output: str = "",
        at: dt.datetime | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Reconcile once; each worker-show takes the next value of a list."""
        shows = list(show) if isinstance(show, list) else None
        verbs: list[str] = []

        def fake_orca(_cfg: Any, *args: str) -> dict[str, Any]:
            verbs.append(args[1])
            if args[1] == "worker-show":
                value = shows.pop(0) if shows is not None else show
                if isinstance(value, Exception):
                    raise value
                return {"ok": True, "result": value}
            if args[1] == "worker-read":
                return {"ok": True, "result": {"output": output}}
            return {"ok": True, "result": {}}

        with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
            return WATCHER.reconcile_workers(config, ledger, at=at), verbs

    def test_reconcile_keeps_productive_worker_until_absolute_limit(self) -> None:
        config = self.config()
        config["worker_timeout_seconds"] = 1000
        config["heartbeat_timeout_seconds"] = 900
        ledger = self.ledger(attempts=2)
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        self.dispatched(ledger, t0)
        working = {"state": "ready", "liveness": "live", "activity": "working"}
        for seconds in (600, 1200, 1900, 2700, 3500, 3900):
            completed, verbs = self.reconcile_with(
                ledger,
                config,
                working,
                f"tick {seconds}",
                t0 + dt.timedelta(seconds=seconds),
            )
            self.assertEqual([], completed)
            self.assertNotIn("worker-stop", verbs)
        # The lease (20s here) has long expired, yet the attempt is not stale.
        self.assertEqual([], ledger.claim_many(3, at=t0 + dt.timedelta(seconds=3900)))
        self.assertEqual("running", ledger.snapshot()["issues"][0]["status"])

        completed, verbs = self.reconcile_with(
            ledger, config, working, "tick 4100", t0 + dt.timedelta(seconds=4100)
        )
        self.assertEqual("failed", completed[0]["status"])
        self.assertIn("hard timeout of 4000s", completed[0]["summary"])
        self.assertIn("worker-stop", verbs)

    def test_reconcile_without_stall_detection_stops_at_worker_timeout(self) -> None:
        config = self.config()
        config["worker_timeout_seconds"] = 1000
        config["heartbeat_timeout_seconds"] = 0
        ledger = self.ledger(attempts=2)
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        self.dispatched(ledger, t0)
        completed, _ = self.reconcile_with(
            ledger,
            config,
            {"state": "ready"},
            "tick",
            t0 + dt.timedelta(seconds=1100),
        )
        self.assertIn("hard timeout of 1000s", completed[0]["summary"])

    def test_worker_waiting_reads_concise_and_full_orca_receipts(self) -> None:
        cases = [
            ({"liveness": "live", "activity": "working"}, False),
            ({"activity": "working", "waitingOnHuman": "approval (via hook)"}, True),
            ({"activity": "working", "waitingOnHuman": "unknown"}, None),
            ({"activity": "working", "attention": ["input"]}, True),
            ({"activity": "working", "attention": ["failure"]}, False),
            ({"liveness": "live", "activity": "idle"}, True),
            ({"liveness": "live", "activity": "permission"}, True),
            ({"liveness": "unverifiable"}, None),
            ({"liveness": "exited", "waitingOnHuman": "unknown"}, False),
            ({"status": "running"}, None),
            (
                {
                    "projection": {
                        "stage": {"activity": "working"},
                        "liveness": {"verdict": "live"},
                        "attention": {"categories": []},
                    },
                    "observation": {"agentWait": {"source": "prompt-text"}},
                },
                True,
            ),
            (
                {
                    "projection": {
                        "stage": {"activity": "done"},
                        "liveness": {"verdict": "live"},
                        "attention": {"categories": []},
                    },
                    "observation": {"agentWait": None},
                },
                True,
            ),
        ]
        for result, expected in cases:
            with self.subTest(result=result):
                self.assertIs(
                    expected, WATCHER.worker_waiting({"ok": True, "result": result})
                )

    def test_reconcile_does_not_count_time_spent_waiting_for_human(self) -> None:
        config = self.config()
        config["worker_timeout_seconds"] = 1000
        config["heartbeat_timeout_seconds"] = 900
        ledger = self.ledger(attempts=2)
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        self.dispatched(ledger, t0)
        working = {"state": "ready", "liveness": "live", "activity": "working"}
        asking = {**working, "waitingOnHuman": "question (via hook)"}
        unknown = {"state": "ready", "liveness": "unverifiable"}

        def at(seconds: int) -> dt.datetime:
            return t0 + dt.timedelta(seconds=seconds)

        # Three hours pass while it waits; a probe Orca cannot answer changes nothing.
        for seconds, show in ((100, asking), (5000, unknown), (10900, asking)):
            completed, verbs = self.reconcile_with(
                ledger, config, show, "Which one?", at(seconds)
            )
            self.assertEqual([], completed)
            self.assertNotIn("worker-stop", verbs)

        # Answered at 10900: 100s were worked before, and both clocks start from here.
        completed, _ = self.reconcile_with(
            ledger, config, working, "Which one?", at(10900)
        )
        self.assertEqual([], completed)
        completed, _ = self.reconcile_with(
            ledger, config, working, "Which one?", at(11700)
        )
        self.assertEqual([], completed)
        completed, verbs = self.reconcile_with(
            ledger, config, working, "Which one?", at(11900)
        )
        self.assertIn("heartbeat stalled", completed[0]["summary"])
        self.assertIn("worker-stop", verbs)

    def test_reconcile_stops_crediting_human_wait_at_its_limit(self) -> None:
        config = self.config()
        ledger = self.ledger(attempts=2)
        t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
        self.dispatched(ledger, t0)
        idle = {"state": "ready", "liveness": "live", "activity": "idle"}
        limit = WATCHER.MAX_HUMAN_WAIT_SECONDS
        for seconds in (0, limit - 10, limit + 10):
            completed, _ = self.reconcile_with(
                ledger, config, idle, "Which one?", t0 + dt.timedelta(seconds=seconds)
            )
            self.assertEqual([], completed)
        completed, _ = self.reconcile_with(
            ledger, config, idle, "Which one?", t0 + dt.timedelta(seconds=limit + 1000)
        )
        self.assertIn("heartbeat stalled", completed[0]["summary"])

    def test_reconcile_keeps_terminal_of_unfinished_result(self) -> None:
        idle = {"state": "succeeded", "liveness": "live", "activity": "idle"}
        for status in ("needs-human", "blocked", "failed"):
            with self.subTest(status=status):
                ledger = self.ledger(name=f"{status}.sqlite3")
                t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
                fields = self.dispatched(ledger, t0)
                receipt = "AUTOPILOT_RESULT: " + json.dumps(
                    {
                        "status": status,
                        "summary": "asks a human",
                        **{k: fields[k] for k in ("run_id", "worktree_path", "branch")},
                    }
                )
                completed, verbs = self.reconcile_with(
                    ledger, self.config(), idle, receipt
                )
                self.assertEqual(status, completed[0]["status"])
                self.assertNotIn("worker-release", verbs)
                # A kept terminal does not occupy a worker slot.
                ledger.enqueue(self.issue("I_2", 2))
                self.assertEqual(
                    [2], [item["issue_number"] for item in ledger.claim_many(1)]
                )

    def test_reconcile_releases_successful_worker_only_when_idle(self) -> None:
        done = {"state": "succeeded", "liveness": "live"}
        cases = [
            ({**done, "activity": "idle"}, True),
            ({"state": "succeeded", "liveness": "exited"}, True),
            ({**done, "activity": "working"}, False),
            ({**done, "activity": "waiting"}, False),
            ({"state": "succeeded", "liveness": "unverifiable"}, False),
            (WATCHER.WatcherError("worker-show failed"), False),
        ]
        for index, (second_show, released) in enumerate(cases):
            with self.subTest(second_show=second_show):
                ledger = self.ledger(name=f"release-{index}.sqlite3")
                t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
                self.dispatched(ledger, t0)
                with mock.patch.object(
                    WATCHER,
                    "verified_receipt",
                    return_value=("ready-for-review", "ok", {}),
                ):
                    completed, verbs = self.reconcile_with(
                        ledger,
                        self.config(),
                        [{**done, "activity": "idle"}, second_show],
                    )
                self.assertEqual("ready-for-review", completed[0]["status"])
                self.assertEqual(released, "worker-release" in verbs)

    def test_missing_receipt_with_blocked_ledger_needs_human(self) -> None:
        cases = [
            ("BLOCKED", "succeeded", "needs-human"),
            ("BLOCKED", "failed", "needs-human"),
            ("IMPLEMENT", "succeeded", "failed"),
            ("IMPLEMENT", "failed", "failed"),
        ]
        for index, (repair_state, worker, expected) in enumerate(cases):
            with self.subTest(repair_state=repair_state, worker=worker):
                ledger = self.ledger(name=f"blocked-{index}.sqlite3")
                worktree = self.root / f"wt-blocked-{index}"
                worktree.mkdir()
                t0 = dt.datetime(2026, 8, 27, 1, 0, 0, tzinfo=dt.timezone.utc)
                self.dispatched(ledger, t0, worktree_path=str(worktree))
                state = {
                    "state": repair_state,
                    "events": [
                        {
                            "kind": "transition",
                            "next_state": repair_state,
                            "note": "which scope?",
                        }
                    ],
                }
                with mock.patch.object(WATCHER, "repair_run_state", return_value=state):
                    completed, verbs = self.reconcile_with(
                        ledger, self.config(), {"state": worker}, "no receipt here"
                    )
                self.assertEqual(expected, completed[0]["status"])
                self.assertNotIn("worker-release", verbs)
                if repair_state == "BLOCKED":
                    self.assertIn("which scope?", completed[0]["summary"])

    def test_cleanup_refuses_worktree_whose_terminal_is_working_again(self) -> None:
        worktree = self.root / "wt-busy"
        worktree.mkdir()
        attempt = {
            "worktree_path": str(worktree),
            "branch": "owner/issue-1-attempt-1",
            "run_id": str(uuid.uuid4()),
            "orca_worktree_id": f"repo::{worktree}",
            "orca_dispatch_id": "dispatch-1",
        }
        for activity, removed in (("working", False), ("idle", True)):
            with self.subTest(activity=activity):
                verbs: list[str] = []

                def fake_orca(_cfg: Any, *args: str) -> dict[str, Any]:
                    verbs.append(args[1])
                    return {
                        "result": {
                            "state": "succeeded",
                            "liveness": "live",
                            "activity": activity,
                            "terminal": "term_busy",
                        }
                    }

                with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
                    if removed:
                        WATCHER.cleanup_attempt(self.repo, attempt, True, "/bin/orca")
                    else:
                        with self.assertRaisesRegex(WATCHER.WatcherError, "term_busy"):
                            WATCHER.cleanup_attempt(
                                self.repo, attempt, True, "/bin/orca"
                            )
                self.assertEqual(removed, "rm" in verbs)

    def test_prune_cleans_old_failed_worktrees_after_exporting_patch(self) -> None:
        ledger = self.ledger()
        t0 = dt.datetime(2026, 8, 25, 0, 0, 0, tzinfo=dt.timezone.utc)
        ledger.enqueue(self.issue("I_1", 1))
        claimed = ledger.claim_next(at=t0)
        assert claimed is not None
        worktree = self.root / "wt-old-failed"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        (worktree / "leftover.txt").write_text("broken\n", encoding="utf-8")
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "failed",
            run_id=str(uuid.uuid4()),
            worktree_path=str(worktree),
            branch=branch,
            summary="failed attempt",
        )

        # Dry run lists candidate without deleting.
        now_time = t0 + dt.timedelta(hours=30)
        dry = ledger.prune(self.repo, older_than_hours=24.0, dry_run=True, at=now_time)
        self.assertEqual("dry-run", dry["status"])
        self.assertEqual(1, len(dry["candidates"]))
        self.assertEqual(0, len(dry["pruned"]))
        self.assertTrue(worktree.exists())

        # Real prune exports patch and removes worktree.
        done = ledger.prune(
            self.repo, older_than_hours=24.0, dry_run=False, at=now_time
        )
        self.assertEqual("pruned", done["status"])
        self.assertEqual(1, len(done["pruned"]))
        self.assertFalse(worktree.exists())
        patch_path = Path(done["pruned"][0]["failure_patch_path"])
        self.assertTrue(patch_path.is_file())
        self.assertIn("leftover.txt", patch_path.read_text(encoding="utf-8"))

    def test_ledger_migrates_v3_database_to_v4(self) -> None:
        import sqlite3

        conn = sqlite3.connect(self.db)
        conn.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata VALUES ('schema_version', '3');
            CREATE TABLE issues (
              node_id TEXT PRIMARY KEY, repository TEXT NOT NULL, issue_number INTEGER
              NOT NULL,
              url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, created_at TEXT NOT NULL,
              issue_updated_at TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT
              NULL DEFAULT 0,
              lease_started_at TEXT, lease_owner TEXT, pid INTEGER, summary TEXT,
              returncode INTEGER, log_path TEXT
            );
            CREATE TABLE events (
              id INTEGER PRIMARY KEY AUTOINCREMENT, node_id TEXT NOT NULL, at TEXT NOT
              NULL,
              kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE attempts (
              node_id TEXT NOT NULL, attempt_number INTEGER NOT NULL, status TEXT NOT
              NULL,
              lease_started_at TEXT, lease_owner TEXT, pid INTEGER, run_id TEXT,
              worktree_path TEXT, branch TEXT, base_sha TEXT, head_sha TEXT, summary
              TEXT,
              returncode INTEGER, log_path TEXT, agent_id TEXT, orca_task_id TEXT,
              orca_dispatch_id TEXT, orca_worktree_id TEXT, PRIMARY KEY(node_id,
              attempt_number)
            );
            """
        )
        conn.close()
        ledger = self.ledger()
        self.assertEqual("5", ledger.metadata("schema_version"))
        issue_cols = {
            row[1] for row in ledger.connection.execute("PRAGMA table_info(issues)")
        }
        attempt_cols = {
            row[1] for row in ledger.connection.execute("PRAGMA table_info(attempts)")
        }
        self.assertIn("depends_on", issue_cols)
        self.assertTrue(
            {
                "last_heartbeat",
                "output_digest",
                "failure_patch_path",
                "pr_number",
                "pr_url",
                "merged_at",
            }.issubset(attempt_cols)
        )

    def test_auto_merge_publishes_pr_waits_for_ci_merges_and_unblocks_dependent_issue(
        self,
    ) -> None:
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        config["policy"]["merge_method"] = "squash"
        config["policy"]["require_ci"] = True
        config["policy"]["required_checks"] = ["test"]
        ledger = self.ledger()

        issue1 = self.issue("I_1", 1)
        issue2 = {**self.issue("I_2", 2), "body": "Blocked by: #1"}
        ledger.enqueue(issue1)
        ledger.enqueue(issue2)
        claimed = ledger.claim_many(3)
        self.assertEqual([1], [item["issue_number"] for item in claimed])

        base = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        worktree = self.root / "wt-pr-1"
        branch = "repair/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        (worktree / "ok.txt").write_text("done\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(worktree), "add", "ok.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(worktree), "commit", "-m", "fix #1"],
            check=True,
            stdout=subprocess.PIPE,
        )
        head = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, base, head)
        ledger.assign_orca(
            claimed[0]["node_id"],
            claimed[0]["attempt_number"],
            run_id=evidence["run_id"],
            agent_id="codex",
            orca_task_id="task-1",
            orca_dispatch_id="dispatch-1",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch=branch,
        )
        receipt = json.dumps(
            {"status": "ready-for-review", "summary": "all tests green", **evidence}
        )
        with (
            mock.patch.object(
                WATCHER,
                "orca_call",
                side_effect=[
                    {"ok": True, "result": {"status": "completed"}},
                    {
                        "ok": True,
                        "result": {"rows": [{"text": f"AUTOPILOT_RESULT: {receipt}"}]},
                    },
                    {"ok": True, "result": {}},  # worktree set
                    {"ok": True, "result": {}},  # worker-release
                ],
            ),
            mock.patch.object(
                WATCHER,
                "publish_attempt_pr",
                return_value={
                    "pr_number": 42,
                    "pr_url": "https://github.com/owner/repo/pull/42",
                },
            ) as pub,
        ):
            completed = WATCHER.reconcile_workers(config, ledger)
        pub.assert_called_once()
        self.assertEqual("pr-open", completed[0]["status"])
        self.assertEqual(
            "https://github.com/owner/repo/pull/42", completed[0]["pr_url"]
        )
        # While PR is open, #2 is still blocked.
        self.assertEqual([], ledger.claim_many(3))

        # CI pending -> stays pr-open.
        open_pr = {
            "number": 42,
            "url": "https://github.com/owner/repo/pull/42",
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "headRefOid": head,
        }
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=open_pr),
            mock.patch.object(
                WATCHER, "evaluate_pr_checks", return_value=("pending", "waiting")
            ) as checks,
        ):
            pending = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual("waiting", pending[0]["reason"])
        checks.assert_called_once_with("owner/repo", head, ["test"])
        self.assertEqual("pr-open", ledger.snapshot()["issues"][0]["status"])

        # CI green -> auto-merges PR, closes Issue, cleans worktree, and unblocks #2.
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=open_pr),
            mock.patch.object(
                WATCHER, "evaluate_pr_checks", return_value=("passed", "all passed")
            ),
            mock.patch.object(WATCHER, "merge_github_pr") as merge_pr,
            mock.patch.object(WATCHER, "close_github_issue") as close_issue,
            mock.patch.object(WATCHER, "cleanup_attempt") as cleanup,
            mock.patch.object(
                WATCHER,
                "command",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
        ):
            merged = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual("merged", merged[0]["status"])
        merge_pr.assert_called_once_with(
            "https://github.com/owner/repo/pull/42", "squash", head
        )
        close_issue.assert_called_once_with(issue1["url"])
        cleanup.assert_called_once()
        self.assertEqual("merged", ledger.snapshot()["issues"][0]["status"])

        # Now #2 is unblocked and immediately claimable.
        next_batch = ledger.claim_many(3)
        self.assertEqual([2], [item["issue_number"] for item in next_batch])

    def test_pr_reconcile_stops_at_needs_human_on_ci_failure_or_conflict(self) -> None:
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        for case, pr_payload, expected_text in [
            (
                "ci_fail",
                {
                    "number": 10,
                    "url": "https://github.com/owner/repo/pull/10",
                    "state": "OPEN",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                    "headRefOid": "a" * 40,
                },
                "CI checks failed: pytest",
            ),
            (
                "conflict",
                {
                    "number": 11,
                    "url": "https://github.com/owner/repo/pull/11",
                    "state": "OPEN",
                    "mergeable": "CONFLICTING",
                    "mergeStateStatus": "DIRTY",
                    "headRefOid": "a" * 40,
                },
                "merge conflicts",
            ),
        ]:
            with self.subTest(case=case):
                db = self.root / f"{case}.sqlite3"
                ledger = WATCHER.Ledger(db, lease_seconds=20, max_attempts=2)
                self.addCleanup(ledger.close)
                ledger.enqueue(self.issue("I_1", 1))
                claimed = ledger.claim_next()
                assert claimed is not None
                ledger.finish(
                    claimed["node_id"],
                    claimed["attempt_number"],
                    "pr-open",
                    pr_number=pr_payload["number"],
                    pr_url=pr_payload["url"],
                    head_sha=pr_payload["headRefOid"],
                    summary="PR opened",
                )
                with (
                    mock.patch.object(
                        WATCHER, "github_pr_view", return_value=pr_payload
                    ),
                    mock.patch.object(
                        WATCHER,
                        "evaluate_pr_checks",
                        return_value=("failed", "CI checks failed: pytest"),
                    ),
                ):
                    updated = WATCHER.reconcile_pull_requests(config, ledger)
                self.assertEqual(1, len(updated))
                self.assertEqual("needs-human", updated[0]["status"])
                self.assertIn(expected_text, updated[0]["summary"])

    def test_pr_conflict_auto_requeues_and_updates_existing_pr(self) -> None:
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        config["policy"]["max_conflict_resolutions"] = 2
        ledger = self.ledger(attempts=2)
        issue = self.issue("I_conflict", 12)
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        wt1 = str(self.root / "wt-issue-12-a1")
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task_c1",
            orca_dispatch_id="disp_c1",
            orca_worktree_id=f"repo::{wt1}",
            worktree_path=wt1,
            branch="Niall-Young/issue-12-attempt-1",
        )
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "pr-open",
            pr_number=14,
            pr_url="https://github.com/owner/repo/pull/14",
            head_sha="1" * 40,
            summary="PR opened",
        )

        conflict_pr = {
            "number": 14,
            "url": "https://github.com/owner/repo/pull/14",
            "state": "OPEN",
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "statusCheckRollup": [],
            "headRefOid": "1" * 40,
            "baseRefName": "main",
            "headRefName": "Niall-Young/issue-12-attempt-1",
        }
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=conflict_pr),
            mock.patch.object(
                WATCHER,
                "command",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            mock.patch.object(
                WATCHER, "try_clean_merge_pr_conflict", return_value=None
            ),
            mock.patch.object(
                WATCHER, "orca_call", return_value={"ok": True, "result": {}}
            ),
        ):
            updated = WATCHER.reconcile_pull_requests(config, ledger)

        self.assertEqual(1, len(updated))
        self.assertEqual("retry-pending", updated[0]["status"])
        self.assertEqual("https://github.com/owner/repo/pull/14", updated[0]["pr_url"])
        self.assertEqual(1, ledger.conflict_resolution_count(claimed["node_id"]))

        next_run = ledger.claim_next()
        assert next_run is not None
        self.assertIsNotNone(next_run)
        self.assertEqual(2, next_run["attempt_number"])
        ctx = ledger.conflict_context_for_attempt(next_run["node_id"], 2)
        assert ctx is not None
        self.assertIsNotNone(ctx)
        self.assertEqual("Niall-Young/issue-12-attempt-1", ctx["head_branch"])
        self.assertEqual("main", ctx["base_branch"])
        next_run["run_id"] = str(uuid.uuid4())
        next_run["conflict_context"] = ctx
        prompt = WATCHER.prompt_for(next_run, config)
        self.assertIn("PR conflict-resolution mode", prompt)
        self.assertIn("origin/Niall-Young/issue-12-attempt-1", prompt)
        self.assertIn("origin/main", prompt)

        wt2 = str(self.root / "wt-issue-12-a2")
        ledger.assign_orca(
            next_run["node_id"],
            2,
            run_id=next_run["run_id"],
            agent_id="codex",
            orca_task_id="task_c2",
            orca_dispatch_id="disp_c2",
            orca_worktree_id=f"repo::{wt2}",
            worktree_path=wt2,
            branch="Niall-Young/issue-12-attempt-2",
        )
        receipt = {
            "status": "ready-for-review",
            "summary": "Resolved merge conflicts with main",
            "run_id": next_run["run_id"],
            "worktree_path": wt2,
            "branch": "Niall-Young/issue-12-attempt-2",
            "base_sha": "1" * 40,
            "head_sha": "2" * 40,
        }

        def fake_orca(_cfg, *args):
            if args[:2] == ("orchestration", "worker-show"):
                return {
                    "ok": True,
                    "result": {"dispatchId": "disp_c2", "state": "completed"},
                }
            if args[:2] == ("orchestration", "worker-read"):
                return {
                    "ok": True,
                    "result": {"output": f"AUTOPILOT_RESULT: {json.dumps(receipt)}\n"},
                }
            return {"ok": True, "result": {}}

        with (
            mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca),
            mock.patch.object(WATCHER, "validate_attempt"),
            mock.patch.object(WATCHER, "publish_attempt_pr") as create_pr,
            mock.patch.object(
                WATCHER,
                "publish_conflict_resolution_pr",
                return_value={
                    "pr_number": 14,
                    "pr_url": "https://github.com/owner/repo/pull/14",
                },
            ) as update_pr,
        ):
            completed = WATCHER.reconcile_workers(config, ledger)

        create_pr.assert_not_called()
        update_pr.assert_called_once()
        self.assertEqual("pr-open", completed[0]["status"])
        self.assertEqual(
            "https://github.com/owner/repo/pull/14", completed[0]["pr_url"]
        )
        self.assertIn("PR conflict resolved and updated", completed[0]["summary"])

    def test_pr_conflict_clean_merge_fast_path_and_budget_exhaustion(self) -> None:
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        config["policy"]["max_conflict_resolutions"] = 1
        ledger = self.ledger(attempts=2)
        issue = self.issue("I_clean", 15)
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        wt = str(self.root / "wt-issue-15-a1")
        ledger.assign_orca(
            claimed["node_id"],
            1,
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task_f1",
            orca_dispatch_id="disp_f1",
            orca_worktree_id=f"repo::{wt}",
            worktree_path=wt,
            branch="Niall-Young/issue-15-attempt-1",
        )
        ledger.finish(
            claimed["node_id"],
            1,
            "pr-open",
            pr_number=20,
            pr_url="https://github.com/owner/repo/pull/20",
            head_sha="a" * 40,
            summary="PR opened",
        )
        conflict_pr = {
            "number": 20,
            "url": "https://github.com/owner/repo/pull/20",
            "state": "OPEN",
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "statusCheckRollup": [],
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "headRefName": "Niall-Young/issue-15-attempt-1",
        }
        # Clean merge succeeds -> stays pr-open without burning a requeue round.
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=conflict_pr),
            mock.patch.object(
                WATCHER,
                "command",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            mock.patch.object(
                WATCHER, "try_clean_merge_pr_conflict", return_value="b" * 40
            ),
        ):
            updated = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual("pr-open", updated[0]["status"])
        self.assertEqual(0, ledger.conflict_resolution_count(claimed["node_id"]))

        # Real conflict exhausts budget of 1 -> first requeues, second stops at
        # needs-human.
        conflict_pr["headRefOid"] = "b" * 40
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=conflict_pr),
            mock.patch.object(
                WATCHER,
                "command",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            mock.patch.object(
                WATCHER, "try_clean_merge_pr_conflict", return_value=None
            ),
            mock.patch.object(
                WATCHER, "orca_call", return_value={"ok": True, "result": {}}
            ),
        ):
            first = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual("retry-pending", first[0]["status"])

        second_run = ledger.claim_next()
        assert second_run is not None
        ledger.finish(
            second_run["node_id"],
            second_run["attempt_number"],
            "pr-open",
            pr_number=20,
            pr_url="https://github.com/owner/repo/pull/20",
            head_sha="c" * 40,
            summary="PR updated",
        )
        conflict_pr["headRefOid"] = "c" * 40
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=conflict_pr),
            mock.patch.object(
                WATCHER, "orca_call", return_value={"ok": True, "result": {}}
            ),
        ):
            second = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual("needs-human", second[0]["status"])
        self.assertIn("after 1 automatic resolution attempt(s)", second[0]["summary"])

    def test_publish_conflict_resolution_pr_checks_base_ancestry_and_pushes(
        self,
    ) -> None:
        config = self.config()
        repo = config["repositories"][0]
        head, previous_head = "b" * 40, "a" * 40
        attempt = {"worktree_path": str(self.root / "wt"), "head_sha": head}
        ctx = {
            "pr_number": 14,
            "pr_url": "https://github.com/owner/repo/pull/14",
            "head_branch": "Niall-Young/issue-12-attempt-2",
            "base_branch": "main",
            "head_sha": previous_head,
        }
        calls: list[list[str]] = []
        based_on_latest = False

        def fake_cmd(argv, cwd=None, *, timeout):
            calls.append(argv)
            if "get-url" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, "https://github.com/owner/repo.git\n", ""
                )
            if "merge-base" in argv:
                return subprocess.CompletedProcess(
                    argv, 0 if based_on_latest else 1, "", ""
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            mock.patch.object(WATCHER, "repository_metadata"),
            mock.patch.object(WATCHER, "verify_publication_issue"),
            mock.patch.object(WATCHER, "command", side_effect=fake_cmd),
        ):
            with self.assertRaisesRegex(WATCHER.WatcherError, "origin/main"):
                WATCHER.publish_conflict_resolution_pr(config, repo, attempt, ctx)
            self.assertFalse(any("push" in argv for argv in calls))
            based_on_latest = True
            info = WATCHER.publish_conflict_resolution_pr(config, repo, attempt, ctx)
        self.assertEqual(
            {"pr_number": 14, "pr_url": "https://github.com/owner/repo/pull/14"}, info
        )
        ref = "refs/heads/Niall-Young/issue-12-attempt-2"
        pushes = [argv for argv in calls if "push" in argv]
        self.assertEqual(1, len(pushes))
        self.assertIn(f"--force-with-lease={ref}:{previous_head}", pushes[0])
        self.assertIn(f"{head}:{ref}", pushes[0])

    def test_reconcile_preserves_autopilot_result_when_worker_exits_failed(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger(attempts=2)
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        run_id = str(uuid.uuid4())
        worktree_path = str(self.root / "wt-issue-1")
        branch = "Niall-Young/issue-1-attempt-1"
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=run_id,
            agent_id="codex",
            orca_task_id="task_1",
            orca_dispatch_id="ctx_failed_receipt",
            orca_worktree_id=f"repo::{worktree_path}",
            worktree_path=worktree_path,
            branch=branch,
        )
        receipt_line = "AUTOPILOT_RESULT: " + json.dumps(
            {
                "status": "needs-human",
                "summary": "页面代码不在当前分支，请确认目标仓库路径。",
                "run_id": run_id,
                "worktree_path": worktree_path,
                "branch": branch,
            },
            ensure_ascii=False,
        )

        def fake_orca(_cfg, *args):
            if args[:2] == ("orchestration", "worker-show"):
                return {
                    "ok": True,
                    "result": {"dispatchId": "ctx_failed_receipt", "state": "failed"},
                }
            if args[:2] == ("orchestration", "worker-read"):
                return {"ok": True, "result": {"output": f"log line\n{receipt_line}\n"}}
            return {"ok": True, "result": {}}

        with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
            completed = WATCHER.reconcile_workers(config, ledger)

        self.assertEqual(1, len(completed))
        self.assertEqual("needs-human", completed[0]["status"])
        self.assertEqual(
            "页面代码不在当前分支，请确认目标仓库路径。", completed[0]["summary"]
        )
        snapshot = ledger.snapshot()
        self.assertEqual("needs-human", snapshot["issues"][0]["status"])
        self.assertEqual(
            "页面代码不在当前分支，请确认目标仓库路径。",
            snapshot["issues"][0]["summary"],
        )

    def test_reconcile_reports_last_error_when_failed_worker_has_no_receipt(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger(attempts=2)
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=str(uuid.uuid4()),
            agent_id="codex",
            orca_task_id="task_2",
            orca_dispatch_id="ctx_failed_no_receipt",
            orca_worktree_id=f"repo::{self.root / 'wt-2'}",
            worktree_path=str(self.root / "wt-2"),
            branch="Niall-Young/issue-1-attempt-1",
        )

        def fake_orca(_cfg, *args):
            if args[:2] == ("orchestration", "worker-show"):
                return {
                    "ok": True,
                    "result": {
                        "dispatchId": "ctx_failed_no_receipt",
                        "state": "failed",
                        "lastError": "agent_crashed",
                    },
                }
            if args[:2] == ("orchestration", "worker-read"):
                return {"ok": True, "result": {"output": "fatal crash"}}
            return {"ok": True, "result": {}}

        with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
            completed = WATCHER.reconcile_workers(config, ledger)

        self.assertEqual(1, len(completed))
        self.assertEqual("failed", completed[0]["status"])
        self.assertEqual("Orca worker failed (agent_crashed)", completed[0]["summary"])

    def test_preferred_worktree_base_branch_tracks_ahead_state(self) -> None:
        repo = self.root

        def fake_ahead(argv, *, timeout):
            if argv[3:5] == ["branch", "--show-current"]:
                return subprocess.CompletedProcess(argv, 0, "main\n", "")
            if argv[3:5] == ["rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(argv, 0, "origin/main\n", "")
            if argv[3:5] == ["rev-list", "--left-right"]:
                return subprocess.CompletedProcess(argv, 0, "0\t4\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "unexpected")

        with mock.patch.object(WATCHER, "command", side_effect=fake_ahead):
            self.assertEqual("main", WATCHER.preferred_worktree_base_branch(repo))

        def fake_synced(argv, *, timeout):
            if argv[3:5] == ["branch", "--show-current"]:
                return subprocess.CompletedProcess(argv, 0, "main\n", "")
            if argv[3:5] == ["rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(argv, 0, "origin/main\n", "")
            if argv[3:5] == ["rev-list", "--left-right"]:
                return subprocess.CompletedProcess(argv, 0, "2\t0\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "unexpected")

        with mock.patch.object(WATCHER, "command", side_effect=fake_synced):
            self.assertIsNone(WATCHER.preferred_worktree_base_branch(repo))

        def fake_diverged(argv, *, timeout):
            if argv[3:5] == ["branch", "--show-current"]:
                return subprocess.CompletedProcess(argv, 0, "main\n", "")
            if argv[3:5] == ["rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(argv, 0, "origin/main\n", "")
            if argv[3:5] == ["rev-list", "--left-right"]:
                return subprocess.CompletedProcess(argv, 0, "1\t3\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "unexpected")

        with mock.patch.object(WATCHER, "command", side_effect=fake_diverged):
            self.assertIsNone(WATCHER.preferred_worktree_base_branch(repo))

        def fake_no_upstream(argv, *, timeout):
            if argv[3:5] == ["branch", "--show-current"]:
                return subprocess.CompletedProcess(argv, 0, "local-dev\n", "")
            return subprocess.CompletedProcess(argv, 128, "", "no upstream")

        with mock.patch.object(WATCHER, "command", side_effect=fake_no_upstream):
            self.assertEqual("local-dev", WATCHER.preferred_worktree_base_branch(repo))

        def fake_detached(argv, *, timeout):
            return subprocess.CompletedProcess(argv, 0, "\n", "")

        with mock.patch.object(WATCHER, "command", side_effect=fake_detached):
            self.assertIsNone(WATCHER.preferred_worktree_base_branch(repo))

    def test_dispatch_one_fetches_origin_before_starting_dependent_issue(self) -> None:
        origin = self.root / "dep-origin.git"
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(self.repo), str(origin)], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin", str(origin)],
            check=True,
        )
        ledger = self.ledger()
        issue = {**self.issue(), "body": "Blocked by: #99"}
        ledger.enqueue(issue)
        claimed = ledger.claim_next(is_dependency_satisfied=lambda repo, num: True)
        assert claimed is not None
        seen: list[str] = []

        def base_branch(repo):
            seen.append(WATCHER.git(repo, "branch", "-r"))
            raise WATCHER.WatcherError("stop after the base is chosen")

        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[issue]),
            mock.patch.object(
                WATCHER, "preferred_worktree_base_branch", side_effect=base_branch
            ),
            mock.patch.object(
                WATCHER,
                "orca_call",
                return_value={"ok": True, "result": {"task": {"id": "task_dep"}}},
            ),
        ):
            result = WATCHER.dispatch_one(self.config(), ledger, "run_dep", claimed)

        self.assertIn("origin/", seen[0])
        self.assertIn("stop after the base is chosen", result["summary"])

    def test_dispatch_one_passes_base_branch_when_local_branch_is_ahead(self) -> None:
        config = self.config()
        ledger = self.ledger(attempts=2)
        issue = self.issue()
        ledger.enqueue(issue)
        claimed = ledger.claim_next()
        assert claimed is not None
        wt_path = str(self.root / "wt-ahead")
        calls: list[tuple[str, ...]] = []

        def fake_orca(_cfg, *args):
            calls.append(args)
            if args[:2] == ("orchestration", "task-create"):
                return {"ok": True, "result": {"task": {"id": "task_ahead"}}}
            if args[:2] == ("orchestration", "worker-start"):
                return {
                    "ok": True,
                    "result": {
                        "dispatchId": "ctx_ahead",
                        "worktree": {
                            "id": f"repo::{wt_path}",
                            "path": wt_path,
                            "branch": "refs/heads/repair/issue-1-attempt-1",
                        },
                    },
                }
            return {"ok": True, "result": {}}

        with (
            mock.patch.object(WATCHER, "github_login", return_value="owner"),
            mock.patch.object(WATCHER, "list_issues", return_value=[issue]),
            mock.patch.object(
                WATCHER, "preferred_worktree_base_branch", return_value="main"
            ),
            mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca),
        ):
            result = WATCHER.dispatch_one(config, ledger, "run_ahead", claimed)

        self.assertEqual("running", result["status"])
        worker_start_calls = [
            c for c in calls if c[:2] == ("orchestration", "worker-start")
        ]
        self.assertEqual(1, len(worker_start_calls))
        idx = worker_start_calls[0].index("--base-branch")
        self.assertEqual("main", worker_start_calls[0][idx + 1])

    def test_parser_accepts_indented_and_terminal_wrapped_receipt(self) -> None:
        run_id = str(uuid.uuid4())
        worktree_path = "/Users/example/orca/workspaces/repo/issue-12-attempt-1"
        branch = "owner/issue-12-attempt-1"
        base_sha = "955eb21cc8c548f7d4b0cfc18b258c356ee57462"
        head_sha = "52376ebe832ef9b056bd93f793100bbc01a43401"
        # Simulate Antigravity CLI PTY output: 2-space margin, ANSI escapes, and
        # hard-wrapped continuation lines across ~120 columns, preceded by the
        # echoed prompt placeholder example.
        terminal_output = "\n".join(
            [
                '  AUTOPILOT_RESULT: {"status":"needs-human","summary":"explain '
                'why","run_id":"<assigned run ID>","worktree_path":"<absolute '
                "worktree",
                '  path>","branch":"<assigned branch>"}',
                '  debug: AUTOPILOT_RESULT: {"status":"failed","summary":"ordinary '
                'log"}',
                '\x1b[0m  AUTOPILOT_RESULT: {"status":"ready-for-review","summary":"D'
                "efaulted submit mode to direct and",
                f'  verified all checks","run_id":"{run_id}","worktree_path":"/Users/e'
                "xample/orca/workspaces/repo/",
                f'  issue-12-attempt-1","branch":"{branch}","base_sha":"'
                f"{base_sha[:20]}",
                f'  {base_sha[20:]}","head_sha":"{head_sha}"}}\x1b[0m',
                "  Resume with -c",
            ]
        )
        parsed = WATCHER.parse_receipt(terminal_output)
        assert parsed is not None
        self.assertIsNotNone(parsed)
        self.assertEqual("ready-for-review", parsed["status"])
        self.assertEqual(run_id, parsed["run_id"])
        self.assertEqual(worktree_path, parsed["worktree_path"])
        self.assertEqual(branch, parsed["branch"])
        self.assertEqual(base_sha, parsed["base_sha"])
        self.assertEqual(head_sha, parsed["head_sha"])

    def test_completed_worker_recovers_receipt_when_archive_unavailable(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "orca-worktree-recover"
        branch = "owner/issue-1-attempt-1"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, sha, sha)
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=evidence["run_id"],
            agent_id="antigravity",
            orca_task_id="task-recover",
            orca_dispatch_id="dispatch-recover",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch=branch,
        )

        def fake_orca(_cfg, *args):
            if args[:2] == ("orchestration", "worker-show"):
                return {
                    "ok": True,
                    "result": {
                        "dispatch": {"status": "completed", "outcome": "succeeded"}
                    },
                }
            if args[:2] == ("orchestration", "worker-read"):
                raise WATCHER.WatcherError("archive_unavailable: provider_unsupported")
            return {"ok": True, "result": {}}

        with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
            completed = WATCHER.reconcile_workers(config, ledger)

        self.assertEqual(1, len(completed))
        self.assertEqual("ready-for-review", completed[0]["status"], completed)
        self.assertEqual("ready-for-review", ledger.snapshot()["issues"][0]["status"])

    def test_completed_worker_ignores_placeholder_and_recovers_receipt(
        self,
    ) -> None:
        config = self.config()
        ledger = self.ledger()
        ledger.enqueue(self.issue())
        claimed = ledger.claim_next()
        assert claimed is not None
        worktree = self.root / "orca-worktree-placeholder"
        branch = "owner/issue-1-attempt-2"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                branch,
                str(worktree),
                "HEAD",
            ],
            check=True,
            stdout=subprocess.PIPE,
        )
        sha = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        evidence = self.repair_evidence(worktree, branch, sha, sha)
        ledger.assign_orca(
            claimed["node_id"],
            claimed["attempt_number"],
            run_id=evidence["run_id"],
            agent_id="antigravity",
            orca_task_id="task-ph",
            orca_dispatch_id="dispatch-ph",
            orca_worktree_id=f"repo::{worktree}",
            worktree_path=str(worktree),
            branch=branch,
        )
        echoed_prompt_only = "\n".join(
            [
                '  AUTOPILOT_RESULT: {"status":"needs-human","summary":"explain '
                'why","run_id":"<assigned run ID>","worktree_path":"<absolute '
                "worktree",
                '  path>","branch":"<assigned branch>"}',
            ]
        )

        def fake_orca(_cfg, *args):
            if args[:2] == ("orchestration", "worker-show"):
                return {
                    "ok": True,
                    "result": {
                        "dispatch": {"status": "completed", "outcome": "succeeded"}
                    },
                }
            if args[:2] == ("orchestration", "worker-read"):
                return {
                    "ok": True,
                    "result": {"terminal": {"tail": echoed_prompt_only.splitlines()}},
                }
            return {"ok": True, "result": {}}

        with mock.patch.object(WATCHER, "orca_call", side_effect=fake_orca):
            completed = WATCHER.reconcile_workers(config, ledger)

        self.assertEqual(1, len(completed))
        self.assertEqual("ready-for-review", completed[0]["status"], completed)

    def _setup_remote_with_ahead_commit(self) -> tuple[Path, str]:
        """Configure a bare origin remote and push one new commit to origin/main."""
        bare = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(bare)],
            check=True,
            stdout=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin", str(bare)],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "push", "-u", "origin", "main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "symbolic-ref",
                "refs/remotes/origin/HEAD",
                "refs/remotes/origin/main",
            ],
            check=True,
        )
        clone = self.root / "remote-clone"
        subprocess.run(
            ["git", "clone", "-b", "main", str(bare), str(clone)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(clone), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(clone), "config", "user.name", "Test User"], check=True
        )
        (clone / "remote-merged.txt").write_text("from remote PR\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(clone), "add", "remote-merged.txt"], check=True
        )
        subprocess.run(
            ["git", "-C", str(clone), "commit", "-m", "remote pr merge"],
            check=True,
            stdout=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(clone), "push", "origin", "main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        remote_head = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        return bare, remote_head

    def test_sync_local_base_branch_fast_forwards_clean_checked_out_main(self) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        result = WATCHER.sync_local_base_branch(self.repo, "main", fetch=True)
        self.assertEqual("synced", result["status"])
        self.assertEqual("ff-merge", result["mode"])
        self.assertEqual(1, result["behind"])
        local_head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, local_head)
        self.assertEqual(
            "from remote PR\n",
            (self.repo / "remote-merged.txt").read_text(encoding="utf-8"),
        )

    def test_sync_local_base_branch_skips_dirty_and_catches_up_on_reconcile(
        self,
    ) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        dirty_file = self.repo / "wip.txt"
        dirty_file.write_text("local edit\n", encoding="utf-8")
        skipped = WATCHER.sync_local_base_branch(self.repo, "main", fetch=True)
        self.assertEqual("dirty-skipped", skipped["status"])
        self.assertEqual("local edit\n", dirty_file.read_text(encoding="utf-8"))

        # Once the user cleans up their working tree, the next reconcile catches up
        # offline.
        dirty_file.unlink()
        config = self.config()
        config["policy"]["sync_local_branch"] = True
        ledger = self.ledger()
        WATCHER.reconcile_pull_requests(config, ledger)
        local_head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, local_head)

    def test_sync_base_branch_updates_ref_without_touching_other_worktree(
        self,
    ) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        subprocess.run(
            ["git", "-C", str(self.repo), "checkout", "-b", "feat/user-work"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        (self.repo / "wip.txt").write_text("in progress\n", encoding="utf-8")

        result = WATCHER.sync_local_base_branch(self.repo, "main", fetch=True)
        self.assertEqual("synced", result["status"])
        self.assertEqual("ref-ff", result["mode"])
        main_head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "refs/heads/main"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, main_head)
        current_branch = subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--show-current"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual("feat/user-work", current_branch)
        self.assertEqual(
            "in progress\n", (self.repo / "wip.txt").read_text(encoding="utf-8")
        )

    def test_sync_local_base_branch_auto_rebases_clean_conflict_free_diverged_commits(
        self,
    ) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        (self.repo / "local-only.txt").write_text("mine\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.repo), "add", "local-only.txt"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-m", "local diverged"],
            check=True,
            stdout=subprocess.PIPE,
        )

        result = WATCHER.sync_local_base_branch(self.repo, "main", fetch=True)
        self.assertEqual("synced", result["status"])
        self.assertEqual("auto-rebase", result["mode"])
        self.assertEqual(1, result["ahead"])
        self.assertEqual(1, result["behind"])
        self.assertEqual(
            "from remote PR\n",
            (self.repo / "remote-merged.txt").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            "mine\n", (self.repo / "local-only.txt").read_text(encoding="utf-8")
        )
        parent = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD~1"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, parent)

    def test_sync_local_base_branch_refuses_conflicting_diverged_local_commits(
        self,
    ) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        (self.repo / "remote-merged.txt").write_text(
            "conflicting local edit\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "add", "remote-merged.txt"], check=True
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "commit", "-m", "local conflict"],
            check=True,
            stdout=subprocess.PIPE,
        )
        local_before = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()

        result = WATCHER.sync_local_base_branch(self.repo, "main", fetch=True)
        self.assertEqual("diverged", result["status"])
        self.assertTrue(result.get("conflict"))
        self.assertIn("remote-merged.txt", result.get("conflict_files", []))
        self.assertEqual(1, result["ahead"])
        self.assertEqual(1, result["behind"])
        local_after = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(local_before, local_after)
        self.assertNotEqual(remote_head, local_after)
        self.assertFalse(WATCHER._git_operation_in_progress(self.repo))

    def test_reconcile_syncs_local_main_after_merge_unless_disabled(
        self,
    ) -> None:
        _, remote_head = self._setup_remote_with_ahead_commit()
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        config["policy"]["sync_local_branch"] = True
        ledger = self.ledger()
        ledger.enqueue(self.issue("I_SYNC", 7))
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "pr-open",
            pr_number=70,
            pr_url="https://github.com/owner/repo/pull/70",
            head_sha=remote_head,
            summary="PR opened",
        )
        with (
            mock.patch.object(
                WATCHER,
                "github_pr_view",
                return_value={
                    "number": 70,
                    "url": "https://github.com/owner/repo/pull/70",
                    "state": "MERGED",
                    "baseRefName": "main",
                    "headRefName": "repair/issue-7",
                    "headRefOid": remote_head,
                },
            ),
            mock.patch.object(WATCHER, "close_github_issue"),
            mock.patch.object(WATCHER, "cleanup_attempt"),
        ):
            updated = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual(1, len(updated))
        self.assertEqual("merged", updated[0]["status"])
        self.assertEqual("synced", updated[0]["local_sync"]["status"])
        local_head = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, local_head)

        # When sync_local_branch is False, PR merge fetches origin without
        # fast-forwarding local main.
        clone = self.root / "remote-clone"
        (clone / "remote-second.txt").write_text("second merge\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(clone), "add", "remote-second.txt"], check=True
        )
        subprocess.run(
            ["git", "-C", str(clone), "commit", "-m", "second remote merge"],
            check=True,
            stdout=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(clone), "push", "origin", "main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        config["policy"]["sync_local_branch"] = False
        ledger.enqueue(self.issue("I_SYNC2", 8))
        claimed2 = ledger.claim_next()
        assert claimed2 is not None
        ledger.finish(
            claimed2["node_id"],
            claimed2["attempt_number"],
            "pr-open",
            pr_number=71,
            pr_url="https://github.com/owner/repo/pull/71",
            head_sha="c" * 40,
            summary="PR opened",
        )
        with (
            mock.patch.object(
                WATCHER,
                "github_pr_view",
                return_value={
                    "number": 71,
                    "url": "https://github.com/owner/repo/pull/71",
                    "state": "MERGED",
                    "baseRefName": "main",
                    "headRefName": "repair/issue-8",
                    "headRefOid": "c" * 40,
                },
            ),
            mock.patch.object(WATCHER, "close_github_issue"),
            mock.patch.object(WATCHER, "cleanup_attempt"),
        ):
            updated2 = WATCHER.reconcile_pull_requests(config, ledger)
        self.assertEqual({"status": "disabled"}, updated2[0]["local_sync"])
        local_head_after = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        self.assertEqual(remote_head, local_head_after)

    def test_lite_worker_mode_prompt_and_receipt_validation_without_repair_ledger(
        self,
    ) -> None:
        config = self.config()
        config["policy"]["worker_mode"] = "lite"
        run = {
            "url": "https://github.com/owner/repo/issues/42",
            "issue_number": 42,
            "attempt_number": 1,
            "run_id": str(uuid.uuid4()),
            "worktree_path": str(self.root / "wt-lite"),
            "branch": "repair/issue-42-attempt-1",
            "orca_worktree_id": "wt_lite_1",
        }
        prompt = WATCHER.prompt_for(run, config)
        self.assertIn("lite single-session mode", prompt)
        self.assertNotIn("Use $github-issue-repair", prompt)
        self.assertIn("do not spawn an independent reviewer subagent", prompt)

        wt = self.root / "wt-lite"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-b",
                run["branch"],
                str(wt),
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        base_sha = subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()

        # No new commit -> rejected even in lite mode
        receipt_same = {
            "status": "ready-for-review",
            "summary": "no-op",
            "run_id": run["run_id"],
            "worktree_path": str(wt),
            "branch": run["branch"],
            "base_sha": base_sha,
            "head_sha": base_sha,
        }
        status_same, summary_same, _ = WATCHER.verified_receipt(
            receipt_same,
            config["repositories"][0],
            run,
            worker_mode="lite",
        )
        self.assertEqual("needs-human", status_same)
        self.assertIn("no new commits", summary_same)

        # New clean commit without repair ledger -> accepted in lite mode, rejected in
        # standard mode
        (wt / "lite.txt").write_text("lite change\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(wt), "add", "lite.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(wt), "commit", "-m", "lite fix"],
            check=True,
            stdout=subprocess.PIPE,
        )
        head_sha = subprocess.run(
            ["git", "-C", str(wt), "rev-parse", "HEAD"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        ).stdout.strip()
        receipt_ok = {**receipt_same, "summary": "lite fix done", "head_sha": head_sha}

        status_std, _, _ = WATCHER.verified_receipt(
            receipt_ok,
            config["repositories"][0],
            run,
            worker_mode="standard",
        )
        self.assertEqual("needs-human", status_std)

        status_lite, summary_lite, fields_lite = WATCHER.verified_receipt(
            receipt_ok,
            config["repositories"][0],
            run,
            worker_mode="lite",
        )
        self.assertEqual("ready-for-review", status_lite)
        self.assertEqual("lite fix done", summary_lite)
        self.assertEqual(head_sha, fields_lite["head_sha"])

    def test_reconcile_pull_requests_defers_auto_merge_when_local_main_busy(
        self,
    ) -> None:
        config = self.config()
        config["policy"]["publication"] = "auto-merge"
        config["policy"]["require_ci"] = False
        ledger = WATCHER.Ledger(self.root / "state.sqlite3", 300)
        self.addCleanup(ledger.close)
        ledger.enqueue(self.issue("I_GUARD1", 90))
        claimed = ledger.claim_next()
        assert claimed is not None
        ledger.finish(
            claimed["node_id"],
            claimed["attempt_number"],
            "pr-open",
            pr_number=90,
            pr_url="https://github.com/owner/repo/pull/90",
            head_sha="b" * 40,
            summary="PR opened",
        )
        open_pr = {
            "number": 90,
            "url": "https://github.com/owner/repo/pull/90",
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "baseRefName": "main",
            "headRefName": "repair/issue-90",
            "headRefOid": "b" * 40,
        }

        # 1. Active local direct-dev lock defers auto-merge
        lock_path = WATCHER.git_common_dir(self.repo) / WATCHER.LOCAL_DEV_LOCK_FILENAME
        lock_path.write_text(
            json.dumps(
                {
                    "title": "本地直改测试",
                    "branch": "main",
                    "started_at": WATCHER.iso(),
                }
            ),
            encoding="utf-8",
        )
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=open_pr),
            mock.patch.object(WATCHER, "merge_github_pr") as merge_mock,
        ):
            updated = WATCHER.reconcile_pull_requests(config, ledger)
        merge_mock.assert_not_called()
        self.assertEqual(1, len(updated))
        self.assertTrue(updated[0]["deferred_merge"])
        self.assertIn("active local direct-dev session", updated[0]["reason"])
        lock_path.unlink()

        # 2. Dirty local main working tree defers auto-merge
        dirty_file = self.repo / "uncommitted.txt"
        dirty_file.write_text("wip\n", encoding="utf-8")
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=open_pr),
            mock.patch.object(WATCHER, "merge_github_pr") as merge_mock,
        ):
            updated_dirty = WATCHER.reconcile_pull_requests(config, ledger)
        merge_mock.assert_not_called()
        self.assertTrue(updated_dirty[0]["deferred_merge"])
        self.assertIn("uncommitted changes", updated_dirty[0]["reason"])
        dirty_file.unlink()

        # 3. Once clean and unlocked, auto-merge proceeds normally
        with (
            mock.patch.object(WATCHER, "github_pr_view", return_value=open_pr),
            mock.patch.object(WATCHER, "merge_github_pr") as merge_mock,
            mock.patch.object(WATCHER, "close_github_issue"),
            mock.patch.object(WATCHER, "cleanup_attempt"),
            mock.patch.object(
                WATCHER, "sync_local_base_branch", return_value={"status": "up-to-date"}
            ),
        ):
            updated_ok = WATCHER.reconcile_pull_requests(config, ledger)
        merge_mock.assert_called_once_with(
            "https://github.com/owner/repo/pull/90", "squash", "b" * 40
        )
        self.assertEqual("merged", updated_ok[0]["status"])


if __name__ == "__main__":
    unittest.main()
