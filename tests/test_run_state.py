from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

from support import load_script

ROOT = Path(__file__).resolve().parents[1]
RUN_STATE = load_script(
    ROOT / "github-issue-repair" / "scripts" / "run_state.py", "repair_run_state"
)


class RunStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        home = self.temporary.name
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        environment.update(
            HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home, GIT_CONFIG_NOSYSTEM="1"
        )
        env = patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.repo = Path(home) / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test User")
        self.git("config", "user.email", "test@example.com")
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "fixture")
        self.base_sha = self.git("rev-parse", "HEAD").stdout.strip()

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def cli(self, *args: str, ok: bool = True) -> dict[str, Any]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", ["run_state.py", *args]))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            code = RUN_STATE.main()
        self.assertEqual(0 if ok else 2, code, stderr.getvalue() or stdout.getvalue())
        return json.loads(stdout.getvalue() if ok else stderr.getvalue())

    def init_run(self) -> tuple[str, dict[str, Any]]:
        run_id = str(uuid.uuid4())
        result = self.cli(
            "init",
            "--repo",
            str(self.repo),
            "--source-url",
            "https://github.com/owner/repo/issues/1",
            "--base-sha",
            self.base_sha,
            "--run-id",
            run_id,
        )
        return run_id, result["run"]

    def transition(self, run_id: str, state: str, ok: bool = True) -> dict[str, Any]:
        return self.cli(
            "transition",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--to",
            state,
            ok=ok,
        )

    def write_plan(
        self, packages: list[dict[str, Any]], name: str = "plan.json"
    ) -> Path:
        path = Path(self.temporary.name) / name
        path.write_text(json.dumps({"packages": packages}), encoding="utf-8")
        return path

    @staticmethod
    def package(
        package_id: str = "pkg-a", depends_on: list[str] | None = None
    ) -> dict[str, Any]:
        return {
            "id": package_id,
            "title": f"Repair {package_id}",
            "status": "PROPOSED",
            "risk": "low",
            "depends_on": depends_on or [],
            "acceptance_criteria": [f"{package_id} works"],
            "verification": [f"test {package_id}"],
        }

    def run_command(
        self, command: str, run_id: str, *args: str, ok: bool = True
    ) -> dict[str, Any]:
        return self.cli(
            command, "--repo", str(self.repo), "--run-id", run_id, *args, ok=ok
        )

    def start_scope_review(self) -> str:
        run_id, _ = self.init_run()
        plan = self.write_plan([self.package()])
        self.run_command("plan", run_id, "--file", str(plan))
        self.transition(run_id, "TRIAGE")
        self.transition(run_id, "AWAIT_SCOPE_APPROVAL")
        return run_id

    def approve(self, run_id: str, kind: str) -> dict[str, Any]:
        return self.run_command("approve", run_id, "--kind", kind, "--actor", "user")

    def move_package(
        self, run_id: str, status: str, *, ok: bool = True
    ) -> dict[str, Any]:
        return self.run_command(
            "package", run_id, "--package-id", "pkg-a", "--to", status, ok=ok
        )

    def start_publication_review(self) -> str:
        run_id = self.start_scope_review()
        self.approve(run_id, "scope")
        for status in (
            "APPROVED",
            "PREPARING",
            "IMPLEMENTING",
            "VERIFYING",
            "REVIEW_READY",
        ):
            self.move_package(run_id, status)
        for state in (
            "PREPARE",
            "IMPLEMENT",
            "VERIFY",
            "REVIEW",
            "AWAIT_PUBLICATION_APPROVAL",
        ):
            self.transition(run_id, state)
        return run_id

    def commit(self) -> str:
        self.git("commit", "--allow-empty", "-m", "candidate")
        return self.git("rev-parse", "HEAD").stdout.strip()

    def record_commit(self, run_id: str, sha: str) -> dict[str, Any]:
        return self.run_command(
            "receipt", run_id, "--kind", "commit", "--key", sha, "--value", sha
        )

    def test_legacy_approval_not_honoured(self) -> None:
        for kind, target in (
            ("scope", "PREPARE"),
            ("publication", "PUSH_AND_DRAFT_PR"),
        ):
            with self.subTest(kind=kind):
                run_id = (
                    self.start_scope_review()
                    if kind == "scope"
                    else self.start_publication_review()
                )
                path = self.repo / ".git" / "issue-repair" / "runs" / run_id
                state_path = path / "state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                state["approvals"][kind] = {"actor": "old", "at": "old", "note": ""}
                state_path.write_text(json.dumps(state), encoding="utf-8")
                error = self.transition(run_id, target, ok=False)
                self.assertIn(
                    f"approve --run-id {run_id} --kind {kind}", error["error"]
                )
                self.approve(run_id, kind)
                self.transition(run_id, target)

    def test_replan_invalidates_run_approval(self) -> None:
        run_id = self.start_scope_review()
        self.approve(run_id, "scope")
        self.transition(run_id, "PREPARE")
        self.transition(run_id, "NEEDS_REPLAN")
        replacement = self.write_plan([self.package("pkg-b")])
        result = self.run_command("plan", run_id, "--file", str(replacement))["run"]
        self.assertEqual("TRIAGE", result["state"])
        self.assertNotIn("scope", result["approvals"])
        self.transition(run_id, "AWAIT_SCOPE_APPROVAL")
        self.transition(run_id, "PREPARE", ok=False)
        self.approve(run_id, "scope")
        self.transition(run_id, "PREPARE")

    def test_commits_before_package_approval_allowed(self) -> None:
        run_id = self.start_publication_review()
        self.record_commit(run_id, self.commit())
        head = self.commit()
        self.record_commit(run_id, head)
        approvals = self.approve(run_id, "publication")["run"]["approvals"]
        self.assertEqual(head, approvals["publication"].get("head_sha"))
        self.assertEqual(
            approvals["scope"]["plan_sha256"], approvals["publication"]["plan_sha256"]
        )
        self.move_package(run_id, "PUBLISH_APPROVED")
        self.transition(run_id, "PUSH_AND_DRAFT_PR")

    def test_head_change_without_receipt_invalidates(self) -> None:
        for gate in ("run", "package", "remote receipt"):
            with self.subTest(gate=gate):
                run_id = self.start_publication_review()
                self.approve(run_id, "publication")
                if gate == "remote receipt":
                    self.transition(run_id, "PUSH_AND_DRAFT_PR")
                    self.move_package(run_id, "PUBLISH_APPROVED")
                self.commit()
                if gate == "run":
                    error = self.transition(run_id, "PUSH_AND_DRAFT_PR", ok=False)
                elif gate == "package":
                    error = self.move_package(run_id, "PUBLISH_APPROVED", ok=False)
                else:
                    error = self.run_command(
                        "receipt",
                        run_id,
                        "--kind",
                        "push",
                        "--key",
                        "push",
                        "--value",
                        "done",
                        ok=False,
                    )
                self.assertIn(
                    f"approve --run-id {run_id} --kind publication", error["error"]
                )
                run = self.run_command("show", run_id)["run"]
                self.assertEqual("AWAIT_PUBLICATION_APPROVAL", run["state"])
                self.assertEqual(
                    "AWAIT_PUBLICATION_APPROVAL", run["plan"]["packages"][0]["status"]
                )
                self.assertNotIn("publication", run["approvals"])

    def test_reapprove_after_invalidation(self) -> None:
        run_id = self.start_publication_review()
        self.approve(run_id, "publication")
        self.move_package(run_id, "PUBLISH_APPROVED")
        self.transition(run_id, "PUSH_AND_DRAFT_PR")
        head = self.commit()
        self.transition(run_id, "PUSH_AND_DRAFT_PR", ok=False)
        result = self.run_command(
            "approve", run_id, "--kind", "publication", "--actor", "new-reviewer"
        )["run"]
        self.assertEqual(head, result["approvals"]["publication"]["head_sha"])
        self.move_package(run_id, "PUBLISH_APPROVED")
        self.transition(run_id, "PUSH_AND_DRAFT_PR")
        self.move_package(run_id, "PUBLISHED")

    def test_same_sha_receipt_idempotent(self) -> None:
        run_id = self.start_scope_review()
        head = self.commit()
        first = self.record_commit(run_id, head)["run"]
        self.assertEqual(first, self.record_commit(run_id, head)["run"])
        self.assertEqual({head}, set(first["receipts"]))
        error = self.run_command(
            "receipt",
            run_id,
            "--kind",
            "commit",
            "--key",
            self.base_sha,
            "--value",
            head,
            ok=False,
        )
        self.assertIn("key", error["error"])
        self.assertEqual(first, self.run_command("show", run_id)["run"])

    def test_init_is_idempotent_and_rejects_conflicting_input(self) -> None:
        run_id, first = self.init_run()
        second = self.cli(
            "init",
            "--repo",
            str(self.repo),
            "--source-url",
            first["source_url"],
            "--base-sha",
            first["base_sha"],
            "--run-id",
            run_id,
        )
        self.assertEqual(first, second["run"])

        error = self.cli(
            "init",
            "--repo",
            str(self.repo),
            "--source-url",
            "https://github.com/owner/repo/issues/2",
            "--base-sha",
            first["base_sha"],
            "--run-id",
            run_id,
            ok=False,
        )
        self.assertIn("different input", error["error"])

    def test_scope_and_publication_approvals_gate_writes(self) -> None:
        run_id = self.start_scope_review()
        error = self.transition(run_id, "PREPARE", ok=False)
        self.assertIn("scope approval", error["error"])

        self.cli(
            "approve",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--kind",
            "scope",
            "--actor",
            "user",
        )
        for state in (
            "PREPARE",
            "IMPLEMENT",
            "VERIFY",
            "REVIEW",
            "AWAIT_PUBLICATION_APPROVAL",
        ):
            self.transition(run_id, state)
        error = self.transition(run_id, "PUSH_AND_DRAFT_PR", ok=False)
        self.assertIn("publication approval", error["error"])

        self.cli(
            "approve",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--kind",
            "publication",
            "--actor",
            "user",
        )
        final = self.transition(run_id, "PUSH_AND_DRAFT_PR")
        self.assertEqual("PUSH_AND_DRAFT_PR", final["run"]["state"])

    def test_plan_rejects_cycles(self) -> None:
        run_id, _ = self.init_run()
        path = self.write_plan(
            [self.package("pkg-a", ["pkg-b"]), self.package("pkg-b", ["pkg-a"])]
        )
        error = self.cli(
            "plan",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--file",
            str(path),
            ok=False,
        )
        self.assertIn("cycle", error["error"])

    def test_replan_replaces_packages_and_package_approval_is_gated(self) -> None:
        run_id, _ = self.init_run()
        first = self.write_plan([self.package("pkg-a")], "first.json")
        self.run_command("plan", run_id, "--file", str(first))
        self.transition(run_id, "TRIAGE")
        self.transition(run_id, "AWAIT_SCOPE_APPROVAL")
        error = self.cli(
            "package",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--package-id",
            "pkg-a",
            "--to",
            "APPROVED",
            ok=False,
        )
        self.assertIn("scope approval", error["error"])

        self.approve(run_id, "scope")
        approved = self.cli(
            "package",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--package-id",
            "pkg-a",
            "--to",
            "APPROVED",
        )
        self.assertEqual("APPROVED", approved["run"]["plan"]["packages"][0]["status"])

        self.transition(run_id, "PREPARE")
        self.transition(run_id, "NEEDS_REPLAN")
        replacement = self.write_plan([self.package("pkg-b")], "replacement.json")
        replanned = self.run_command("plan", run_id, "--file", str(replacement))
        self.assertEqual("pkg-b", replanned["run"]["plan"]["packages"][0]["id"])

    def test_receipts_are_idempotent_and_conflicts_fail(self) -> None:
        run_id = self.start_publication_review()
        self.approve(run_id, "publication")
        self.transition(run_id, "PUSH_AND_DRAFT_PR")

        command = (
            "receipt",
            "--repo",
            str(self.repo),
            "--run-id",
            run_id,
            "--kind",
            "draft-pr",
            "--key",
            "pr:pkg-1",
            "--value",
            "https://github.com/owner/repo/pull/1",
        )
        first = self.cli(*command)
        second = self.cli(*command)
        self.assertEqual(first["run"], second["run"])

        conflicting = list(command)
        conflicting[-1] = "https://github.com/owner/repo/pull/2"
        error = self.cli(*conflicting, ok=False)
        self.assertIn("conflicting receipt", error["error"])

    def test_linked_worktree_uses_common_ledger(self) -> None:
        worktree = Path(self.temporary.name) / "worktree"
        self.git("worktree", "add", "-b", "repair/pkg", str(worktree), "HEAD")

        run_id, expected = self.init_run()
        result = self.cli("show", "--repo", str(worktree), "--run-id", run_id)
        self.assertEqual(expected, result["run"])


if __name__ == "__main__":
    unittest.main()
