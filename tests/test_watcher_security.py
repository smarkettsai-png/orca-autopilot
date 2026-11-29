from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest import mock

from support import FakeGh, load_script

ROOT = Path(__file__).resolve().parents[1]
if TYPE_CHECKING:
    import issue_watcher as WATCHER
else:
    WATCHER = load_script(
        ROOT / "github-issue-autopilot" / "scripts" / "issue_watcher.py",
        "issue_watcher",
    )

BASE = "a" * 40
HEAD = "b" * 40
OTHER = "c" * 40
SLUG = "owner/repo"
ISSUE = f"https://github.com/{SLUG}/issues/1"
PR = f"https://github.com/{SLUG}/pull/1"
BRANCH = "repair/issue-1"
UPDATED = "2026-08-27T01:01:00Z"


class WatcherSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.wt = self.root / "worktree"
        self.wt.mkdir()
        self.repository = {
            "repository": SLUG,
            "repo_path": self.repo,
            "author": "operator",
            "labels": ["autopilot"],
        }
        self.config = {
            "repositories": [self.repository],
            "policy": {
                "publication": "auto-merge",
                "scope_approval": "eligible-issue",
                "require_ci": True,
                "required_checks": ["build"],
                "sync_local_branch": False,
            },
            "orca": {
                "cli": sys.executable,
                "default_agent": "codex",
                "allowed_agents": ["codex"],
            },
        }
        self.attempt = {
            "run_id": "run-1",
            "worktree_path": str(self.wt),
            "branch": BRANCH,
            "base_sha": BASE,
            "head_sha": HEAD,
            "url": ISSUE,
            "issue_number": 1,
            "attempt_number": 1,
            "issue_updated_at": UPDATED,
        }
        self.issue = {
            "id": "I_1",
            "repository": SLUG,
            "number": 1,
            "url": ISSUE,
            "createdAt": UPDATED,
            "updatedAt": UPDATED,
            "state": "OPEN",
            "labels": [{"name": "autopilot"}],
        }
        environment = mock.patch.dict(
            os.environ,
            {
                key: str(self.root)
                for key in (
                    "HOME",
                    "USERPROFILE",
                    "XDG_CONFIG_HOME",
                    "APPDATA",
                    "LOCALAPPDATA",
                    "GH_CONFIG_DIR",
                )
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("ORCA_CLI_COMMAND", None)

    @staticmethod
    def commit(sha: str) -> dict[str, str]:
        return {"kind": "commit", "key": sha, "value": sha}

    def validate(
        self, receipts: dict[str, Any], *, lite: bool = False, head: str = HEAD
    ) -> None:
        ledger = {
            "state": "REVIEW",
            "source_url": ISSUE,
            "base_sha": BASE,
            "receipts": receipts,
        }
        with (
            mock.patch.object(
                WATCHER, "worktree_paths", return_value={self.wt.resolve()}
            ),
            mock.patch.object(WATCHER, "git", side_effect=[BRANCH, head, "", BASE]),
            mock.patch.object(
                WATCHER, "repair_run_state", return_value=ledger
            ) as repair,
            mock.patch.object(
                WATCHER,
                "command",
                side_effect=AssertionError("unexpected external query"),
            ),
        ):
            try:
                WATCHER.validate_attempt(
                    self.repo,
                    self.attempt,
                    require_repair_ledger=not lite,
                    url=ISSUE,
                )
            finally:
                if lite:
                    repair.assert_not_called()

    def test_missing_receipt_rejected(self) -> None:
        with self.assertRaisesRegex(WATCHER.WatcherError, "reviewed local result"):
            self.validate({})

    def test_head_not_in_receipts_rejected(self) -> None:
        with self.assertRaisesRegex(WATCHER.WatcherError, "reviewed local result"):
            self.validate({f"commit:{OTHER}": self.commit(OTHER)})

    def test_receipt_order_irrelevant(self) -> None:
        first = (f"commit:{HEAD}", self.commit(HEAD))
        last = (f"commit:{OTHER}", self.commit(OTHER))
        for items in ((first, last), (last, first)):
            with self.subTest(items=items):
                self.validate(dict(items))

    def test_validate_attempt_never_reads_pr(self) -> None:
        self.attempt["pr_url"] = PR
        self.validate({f"commit:{HEAD}": self.commit(HEAD)})

    def test_lite_mode_requires_head_match(self) -> None:
        self.validate({}, lite=True)
        with self.assertRaisesRegex(WATCHER.WatcherError, "head SHA does not match"):
            self.validate({}, lite=True, head=OTHER)

    def open_pr(
        self, head: str, checks: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[list[str]]]:
        pr = {
            "number": 1,
            "url": PR,
            "state": "OPEN",
            "mergeable": "MERGEABLE",
            "headRefOid": head,
            "headRefName": BRANCH,
            "baseRefName": "main",
        }
        fake = FakeGh(
            self.root,
            {
                "current_head": head,
                "checks": checks,
                "pr view": pr,
                "issue close": {},
            },
        )
        run = WATCHER.command
        merged = False

        def command(
            argv: list[str], cwd: Path | None = None, *, timeout: int
        ) -> subprocess.CompletedProcess[str]:
            nonlocal merged
            if argv[0] == "git":
                return subprocess.CompletedProcess(argv, 0, "", "")
            self.assertEqual("gh", argv[0])
            result = run([fake.cli, *argv[1:]], cwd, timeout=timeout)
            if argv[1:3] == ["pr", "merge"] and result.returncode == 0:
                merged = True
            if merged and argv[1:3] == ["pr", "view"]:
                return subprocess.CompletedProcess(
                    argv, 0, json.dumps({**pr, "state": "MERGED"}), ""
                )
            return result

        with WATCHER.Ledger(self.root / "ledger.sqlite3", lease_seconds=20) as ledger:
            ledger.enqueue(self.issue)
            claimed = ledger.claim_next()
            assert claimed is not None
            ledger.finish(
                "I_1",
                claimed["attempt_number"],
                "pr-open",
                summary="opened",
                pr_url=PR,
                head_sha=HEAD,
            )
            with (
                mock.patch.object(WATCHER, "command", side_effect=command),
                mock.patch.object(WATCHER, "local_main_busy_reason", return_value=None),
                mock.patch.object(WATCHER, "cleanup_attempt"),
            ):
                result = WATCHER.reconcile_pull_requests(self.config, ledger)
        return result, [entry["argv"] for entry in fake.calls()]

    @staticmethod
    def successful_checks() -> dict[str, Any]:
        return {
            "check-runs": {
                "check_runs": [
                    {"name": "build", "status": "completed", "conclusion": "success"}
                ]
            },
            "status": {"statuses": []},
        }

    def test_merge_refused_when_pr_head_differs(self) -> None:
        self.config["policy"]["require_ci"] = False
        result, calls = self.open_pr(OTHER, {})
        self.assertEqual("needs-human", result[0]["status"])
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls))

    def test_one_success_one_unreported_pending(self) -> None:
        self.config["policy"]["required_checks"] = ["build", "test"]
        result, calls = self.open_pr(HEAD, {HEAD: self.successful_checks()})
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls))
        self.assertIn("test", result[0]["reason"])

    def test_checks_queried_for_verified_sha(self) -> None:
        result, calls = self.open_pr(HEAD, {HEAD: self.successful_checks()})
        self.assertEqual("merged", result[0]["status"])
        self.assertEqual(
            [
                f"repos/{SLUG}/commits/{HEAD}/{endpoint}"
                for endpoint in ("check-runs", "status")
            ],
            [call[1] for call in calls if call[0] == "api"],
        )

    def test_head_change_between_query_and_merge_refused(self) -> None:
        checks = self.successful_checks()
        checks["status"] = {"stdout": checks["status"], "next_head": OTHER}
        result, calls = self.open_pr(HEAD, {HEAD: checks})
        self.assertEqual("needs-human", result[0]["status"])
        merge = next(call for call in calls if call[:2] == ["pr", "merge"])
        self.assertEqual(HEAD, merge[merge.index("--match-head-commit") + 1])

    def test_require_ci_without_required_checks_pending(self) -> None:
        self.config["policy"]["required_checks"] = []
        result, calls = self.open_pr(HEAD, {})
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls))
        self.assertEqual("configure policy.required_checks", result[0]["reason"])

    def test_require_ci_false_publishes(self) -> None:
        self.config["policy"]["require_ci"] = False
        with self.assertLogs(WATCHER.__name__, level="INFO") as logged:
            result, calls = self.open_pr(HEAD, {})
        self.assertEqual("merged", result[0]["status"])
        self.assertFalse(any(call[0] == "api" for call in calls))
        self.assertIn("policy.require_ci", "\n".join(logged.output))

    def test_empty_labels_rejected(self) -> None:
        config = {**self.config, "schema_version": 2}
        config["repositories"] = [
            {**self.repository, "repo_path": str(self.repo), "labels": []}
        ]
        path = self.root / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(WATCHER.WatcherError, "labels"):
            WATCHER.load_config(path)

    def test_non_string_status_no_crash(self) -> None:
        for status in ({}, [], 1, None):
            with self.subTest(status=status):
                receipt = json.dumps({"status": status, "summary": "test"})
                self.assertIsNone(WATCHER.parse_receipt(f"AUTOPILOT_RESULT: {receipt}"))

    def test_publication_rechecks_issue_revision_and_labels(self) -> None:
        for change in ({"updatedAt": "2026-08-28T01:01:00Z"}, {"labels": []}):
            with self.subTest(change=change):
                with (
                    mock.patch.object(WATCHER, "repository_metadata"),
                    mock.patch.object(
                        WATCHER,
                        "command",
                        return_value=subprocess.CompletedProcess(
                            [],
                            0,
                            json.dumps({**self.issue, **change}),
                            "",
                        ),
                    ) as command,
                    self.assertRaisesRegex(
                        WATCHER.WatcherError, "Issue.*(changed|labels)"
                    ),
                ):
                    WATCHER.publish_attempt_pr(
                        self.config, self.repository, self.attempt, "ready"
                    )
                self.assertFalse(
                    any("push" in call.args[0] for call in command.call_args_list)
                )

    def test_publication_pushes_verified_sha_to_verified_repository(self) -> None:
        calls: list[list[str]] = []

        def command(
            argv: list[str], *, timeout: int
        ) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[:3] == ["gh", "issue", "view"]:
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.issue), "")
            if "get-url" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, f"https://github.com/{SLUG}.git\n", ""
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            mock.patch.object(WATCHER, "repository_metadata") as verify_repo,
            mock.patch.object(WATCHER, "command", side_effect=command),
            mock.patch.object(
                WATCHER,
                "find_existing_open_pr",
                return_value={"pr_number": 1, "pr_url": PR},
            ),
        ):
            WATCHER.publish_attempt_pr(
                self.config, self.repository, self.attempt, "ready"
            )
        verify_repo.assert_called_once_with(self.repository)
        push = next(argv for argv in calls if "push" in argv)
        self.assertIn(f"{HEAD}:refs/heads/{BRANCH}", push)
        self.assertEqual("origin", push[-2])
        self.assertIn(
            ["remote", "get-url", "--all", "--push", "origin"],
            [argv[3:] for argv in calls[: calls.index(push)] if argv[0] == "git"],
        )

    def test_publication_rejects_other_push_destination(self) -> None:
        with (
            mock.patch.object(WATCHER, "repository_metadata"),
            mock.patch.object(
                WATCHER,
                "command",
                side_effect=[
                    subprocess.CompletedProcess([], 0, json.dumps(self.issue), ""),
                    subprocess.CompletedProcess(
                        [], 0, "https://github.com/different/repo.git\n", ""
                    ),
                ],
            ) as command,
            self.assertRaisesRegex(WATCHER.WatcherError, "origin push URL"),
        ):
            WATCHER.publish_attempt_pr(
                self.config, self.repository, self.attempt, "ready"
            )
        self.assertFalse(any("push" in call.args[0] for call in command.call_args_list))
