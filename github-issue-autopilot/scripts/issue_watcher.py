#!/usr/bin/env python3
"""Poll GitHub Issues and dispatch visible, supervised Orca worktrees."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import TracebackType
from typing import Any, BinaryIO

import orca_platform
from orca_platform import OrcaTarget, PathStyle, WorktreeId, same_path

CONFIG_VERSIONS = {2, 3}
LOGGER = logging.getLogger(__name__)
COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LEDGER_VERSION = 5
COMMAND_TIMEOUT_SECONDS = 120
# Orca can misread a busy terminal as a prompt, so waiting cannot pause limits forever.
MAX_HUMAN_WAIT_SECONDS = 24 * 3600
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
RECEIPT = re.compile(r"(?m)^[ \t]*AUTOPILOT_RESULT: (\{[^\r\n]+\})[ \t]*$")
RECEIPT_START = re.compile(r"^[ \t]*AUTOPILOT_RESULT: (\{.*)$")
DEPENDENCY_LINE = re.compile(
    r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?"
    r"(?:blocked[\s_-]*by|depends[\s_-]*on|前置依赖|依赖|阻塞于)"
    r"(?:\*\*)?\s*[:：]\s*(.+)$"
)
ISSUE_REF = re.compile(
    r"(?:#|https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/)(\d+)\b"
)
CHILD_STATES = {"succeeded", "ready-for-review", "needs-human", "blocked", "failed"}
STOPPED_STATES = {
    "ready-for-review",
    "pr-open",
    "merged",
    "needs-human",
    "blocked",
    "failed",
    "discarded",
}
RESOLVED_DEPENDENCY_STATES = {"accepted", "merged"}
# These still reach a final state on their own, so GitHub cannot decide for them.
LIVE_DEPENDENCY_STATES = {"claimed", "running", "pr-open"}
PRUNABLE_ATTEMPT_STATES = {"failed", "discarded", "rejected"}
PROTECTED_ISSUE_STATES = {
    "claimed",
    "running",
    "ready-for-review",
    "pr-open",
    "needs-human",
}
PUBLICATION_MODES = {"auto-merge", "pr-only", "never"}
MERGE_METHODS = {"squash", "merge", "rebase"}
WORKER_MODES = {"standard", "lite"}
LOCAL_DEV_LOCK_FILENAME = "autopilot-local-dev.lock.json"
LOCAL_DEV_LOCK_TTL_SECONDS = 7200
CI_FAILURE_CONCLUSIONS = {
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
}


class WatcherError(RuntimeError):
    pass


class OrcaIdentityError(WatcherError):
    pass


class OrcaEvidenceError(WatcherError):
    pass


class OrcaCommandError(WatcherError):
    def __init__(self, message: str, response: dict[str, Any]) -> None:
        super().__init__(message)
        self.response = response


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(value: dt.datetime | None = None) -> str:
    return (value or now()).replace(microsecond=0).isoformat()


def parse_time(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise WatcherError(f"timestamp must include a timezone: {value}")
    return parsed.astimezone(dt.timezone.utc)


def load_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WatcherError(f"file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise WatcherError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise WatcherError(f"expected a JSON object: {path}")
    return value


def expand_path(value: str, base: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    return (path if path.is_absolute() else base / path).resolve()


def config_integer(config: Mapping[str, Any], key: str, default: int) -> int:
    try:
        return int(config.get(key, default))
    except (TypeError, ValueError, OverflowError) as exc:
        raise WatcherError(f"{key} must be an integer") from exc


def load_config(path: Path) -> dict[str, Any]:
    config = load_object(path)
    version = config.get("schema_version")
    if not isinstance(version, int) or version not in CONFIG_VERSIONS:
        raise WatcherError("config schema_version must be 2 or 3")
    base = path.resolve().parent
    state_db = expand_path(str(config.get("state_db", "autopilot.sqlite3")), base)
    config["state_db"] = state_db
    repositories = config.get("repositories")
    if not isinstance(repositories, list) or not repositories:
        raise WatcherError("repositories must be a non-empty array")
    for item in repositories:
        if not isinstance(item, dict):
            raise WatcherError("every repository must use owner/name")
        slug = item.get("repository")
        if not isinstance(slug, str) or not REPOSITORY.fullmatch(slug):
            raise WatcherError("every repository must use owner/name")
        author = item.get("author")
        if not isinstance(author, str) or not author.strip():
            raise WatcherError(f"{slug}: author is required")
        if "activate_after" in item:
            item["activate_after"] = parse_time(str(item["activate_after"]))
        repo_path = expand_path(str(item.get("repo_path", "")), base)
        if not repo_path.is_dir():
            raise WatcherError(f"repo_path is not a directory: {repo_path}")
        item["repo_path"] = repo_path
        labels = item.get("labels", [])
        if (
            not isinstance(labels, list)
            or not labels
            or any(not isinstance(label, str) or not label.strip() for label in labels)
        ):
            raise WatcherError(f"{slug}: labels must be a non-empty string array")
        try:
            state_db.relative_to(repo_path)
        except ValueError:
            pass
        else:
            raise WatcherError("state_db must be outside every managed repository")
    orca = config.get("orca")
    if not isinstance(orca, dict):
        raise WatcherError("orca must be an object")
    orca_cli = orca.get("cli")
    if orca_cli is not None and (not isinstance(orca_cli, str) or not orca_cli.strip()):
        raise WatcherError("orca.cli must be a non-empty string")
    orca["cli"] = orca_platform.resolve_orca_cli(orca_cli)
    default_agent = orca.get("default_agent")
    allowed_agents = orca.get("allowed_agents")
    if not isinstance(default_agent, str) or not default_agent:
        raise WatcherError("orca.default_agent is required")
    if (
        not isinstance(allowed_agents, list)
        or not allowed_agents
        or any(not isinstance(agent, str) or not agent for agent in allowed_agents)
    ):
        raise WatcherError("orca.allowed_agents must be a non-empty string array")
    if default_agent not in allowed_agents:
        raise WatcherError("orca.default_agent must be included in orca.allowed_agents")
    try:
        orca_platform.validate_agent_launch(orca.get("agent_launch", {}))
        orca_platform.validate_work_type_launch(orca.get("work_type_launch", {}))
    except ValueError as exc:
        raise WatcherError(str(exc)) from exc
    setup = orca.get("setup", "run")
    if not isinstance(setup, str) or setup not in {"run", "skip", "inherit"}:
        raise WatcherError("orca.setup must be run, skip, or inherit")
    orca["setup"] = setup
    lease = config_integer(config, "lease_timeout_seconds", 3000)
    if lease < 1:
        raise WatcherError("lease_timeout_seconds must be positive")
    config["lease_timeout_seconds"] = lease
    worker_timeout = config_integer(config, "worker_timeout_seconds", 2700)
    if worker_timeout < 1:
        raise WatcherError("worker_timeout_seconds must be positive")
    config["worker_timeout_seconds"] = worker_timeout
    heartbeat_timeout = config_integer(config, "heartbeat_timeout_seconds", 900)
    if heartbeat_timeout < 0:
        raise WatcherError("heartbeat_timeout_seconds must be non-negative")
    config["heartbeat_timeout_seconds"] = heartbeat_timeout
    config["poll_interval_seconds"] = max(
        1, config_integer(config, "poll_interval_seconds", 180)
    )
    config["max_attempts"] = config_integer(config, "max_attempts", 2)
    if config["max_attempts"] < 1:
        raise WatcherError("max_attempts must be positive")
    config["max_concurrent_workers"] = max(
        1, min(3, config_integer(config, "max_concurrent_workers", 3))
    )
    policy = config.get("policy", {})
    if not isinstance(policy, dict):
        raise WatcherError("policy must be an object")
    if policy.get("scope_approval") != "eligible-issue":
        raise WatcherError("policy.scope_approval must be eligible-issue")
    publication = policy.get("publication", "auto-merge")
    if not isinstance(publication, str) or publication not in PUBLICATION_MODES:
        raise WatcherError("policy.publication must be auto-merge, pr-only, or never")
    policy["publication"] = publication
    merge_method = policy.get("merge_method", "squash")
    if not isinstance(merge_method, str) or merge_method not in MERGE_METHODS:
        raise WatcherError("policy.merge_method must be squash, merge, or rebase")
    policy["merge_method"] = merge_method
    pre_merge_commands = policy.get("pre_merge_commands", [])
    if not isinstance(pre_merge_commands, list) or any(
        not isinstance(cmd, str) or not cmd.strip() for cmd in pre_merge_commands
    ):
        raise WatcherError(
            "policy.pre_merge_commands must be an array of non-empty command strings"
        )
    policy["pre_merge_commands"] = pre_merge_commands
    pre_merge = config.get("pre_merge", {})
    if not isinstance(pre_merge, dict):
        raise WatcherError("pre_merge must be an object")
    allow_credentials = pre_merge.get("allow_same_user_credentials", False)
    if not isinstance(allow_credentials, bool):
        raise WatcherError("pre_merge.allow_same_user_credentials must be a boolean")
    if allow_credentials and not valid_pre_merge_timeout(
        pre_merge.get("timeout_seconds")
    ):
        raise WatcherError("pre_merge.timeout_seconds must be a positive integer")
    policy["require_ci"] = bool(policy.get("require_ci", True))
    required_checks = policy.get("required_checks", [])
    if not isinstance(required_checks, list) or any(
        not isinstance(name, str) or not name.strip() for name in required_checks
    ):
        raise WatcherError("policy.required_checks must be an array of check names")
    policy["required_checks"] = required_checks
    policy["sync_local_branch"] = bool(policy.get("sync_local_branch", True))
    max_conflict_resolutions = config_integer(policy, "max_conflict_resolutions", 2)
    if max_conflict_resolutions < 0:
        raise WatcherError("policy.max_conflict_resolutions must be non-negative")
    policy["max_conflict_resolutions"] = max_conflict_resolutions
    worker_mode = str(policy.get("worker_mode", "standard")).strip() or "standard"
    if worker_mode not in WORKER_MODES:
        raise WatcherError("policy.worker_mode must be standard or lite")
    policy["worker_mode"] = worker_mode
    max_risk = policy.get("max_risk", "medium")
    if not isinstance(max_risk, str) or max_risk not in {"low", "medium"}:
        raise WatcherError("policy.max_risk must be low or medium")
    config["policy"] = policy
    if config.get("schema_version") == 3:
        scheduler = config.get("scheduler")
        if (
            not isinstance(scheduler, dict)
            or scheduler.get("backend") != "orca-automation"
            or not isinstance(scheduler.get("automation_id"), str)
            or not scheduler["automation_id"]
        ):
            raise WatcherError("schema v3 requires an Orca Automation scheduler ID")
    return config


def parse_issue_dependencies(body: str, repository: str | None = None) -> list[int]:
    if not isinstance(body, str) or not body:
        return []
    found: set[int] = set()
    for match in DEPENDENCY_LINE.finditer(body):
        segment = match.group(1)
        for ref in ISSUE_REF.finditer(segment):
            raw = ref.group(0)
            if repository and raw.startswith("https://github.com/"):
                expected_prefix = f"https://github.com/{repository.lower()}/issues/"
                if not raw.lower().startswith(expected_prefix):
                    continue
            number = int(ref.group(1))
            if number > 0:
                found.add(number)
    return sorted(found)


def normalize_depends_on(value: Any) -> list[int]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    result: set[int] = set()
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0:
            result.add(item)
    return sorted(result)


def find_dependency_cycle(start: int, graph: dict[int, list[int]]) -> list[int] | None:
    path: list[int] = []
    index: dict[int, int] = {}
    visited: set[int] = set()

    def dfs(node: int) -> list[int] | None:
        if node in index:
            return [*path[index[node] :], node]
        if node in visited:
            return None
        index[node] = len(path)
        path.append(node)
        for dep in graph.get(node, []):
            cycle = dfs(dep)
            if cycle is not None:
                return cycle
        path.pop()
        del index[node]
        visited.add(node)
        return None

    return dfs(start)


class Ledger:
    """SQLite queue with immutable Issue identities and per-attempt history."""

    def __init__(
        self,
        path: Path,
        lease_seconds: int,
        max_attempts: int = 2,
        *,
        path_style: PathStyle | None = None,
    ) -> None:
        self.path = path
        self.path_style: PathStyle = path_style or local_path_style()
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=30, isolation_level=None)
        try:
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA foreign_keys=ON")
            self._initialize()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _initialize(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT
            NULL);
            CREATE TABLE IF NOT EXISTS issues (
              node_id TEXT PRIMARY KEY, repository TEXT NOT NULL, issue_number INTEGER
              NOT NULL,
              url TEXT NOT NULL UNIQUE, title TEXT NOT NULL, created_at TEXT NOT NULL,
              issue_updated_at TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT
              NULL DEFAULT 0,
              lease_started_at TEXT, lease_owner TEXT, pid INTEGER, summary TEXT,
              returncode INTEGER, log_path TEXT, depends_on TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS events (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              node_id TEXT NOT NULL REFERENCES issues(node_id), at TEXT NOT NULL,
              kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS attempts (
              node_id TEXT NOT NULL REFERENCES issues(node_id), attempt_number INTEGER
              NOT NULL,
              status TEXT NOT NULL, lease_started_at TEXT, lease_owner TEXT, pid
              INTEGER,
              run_id TEXT, worktree_path TEXT, branch TEXT, base_sha TEXT, head_sha
              TEXT,
              summary TEXT, returncode INTEGER, log_path TEXT, agent_id TEXT,
              orca_task_id TEXT, orca_dispatch_id TEXT, orca_worktree_id TEXT,
              last_heartbeat TEXT, output_digest TEXT, failure_patch_path TEXT,
              pr_number INTEGER, pr_url TEXT, merged_at TEXT,
              PRIMARY KEY(node_id, attempt_number)
            );
            """
        )
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            self.connection.execute(
                "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
                (str(LEDGER_VERSION),),
            )
        elif row[0] == "1":
            self._migrate_v1()
            self._migrate_v2()
            self._migrate_v3()
            self._migrate_v4()
            self.connection.execute(
                "UPDATE metadata SET value=? WHERE key='schema_version'",
                (str(LEDGER_VERSION),),
            )
        elif row[0] == "2":
            self._migrate_v2()
            self._migrate_v3()
            self._migrate_v4()
            self.connection.execute(
                "UPDATE metadata SET value=? WHERE key='schema_version'",
                (str(LEDGER_VERSION),),
            )
        elif row[0] == "3":
            self._migrate_v3()
            self._migrate_v4()
            self.connection.execute(
                "UPDATE metadata SET value=? WHERE key='schema_version'",
                (str(LEDGER_VERSION),),
            )
        elif row[0] == "4":
            self._migrate_v4()
            self.connection.execute(
                "UPDATE metadata SET value=? WHERE key='schema_version'",
                (str(LEDGER_VERSION),),
            )
        elif row[0] != str(LEDGER_VERSION):
            raise WatcherError(f"unsupported ledger schema version: {row[0]}")
        # Same schema version: an older runtime ignores these, so rolling back works.
        columns = {
            item[1] for item in self.connection.execute("PRAGMA table_info(attempts)")
        }
        if "waiting_since" not in columns:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN waiting_since TEXT"
            )
        if "waited_seconds" not in columns:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN waited_seconds REAL NOT NULL DEFAULT 0"
            )

    def _migrate_v1(self) -> None:
        for row in self.connection.execute(
            "SELECT * FROM issues WHERE attempts > 0"
        ).fetchall():
            status = (
                "ready-for-review" if row["status"] == "succeeded" else row["status"]
            )
            self.connection.execute(
                """INSERT OR IGNORE INTO attempts
                   (node_id, attempt_number, status, lease_started_at, lease_owner, pid,
                    summary, returncode, log_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?,
                    ?)""",
                (
                    row["node_id"],
                    row["attempts"],
                    status,
                    row["lease_started_at"],
                    row["lease_owner"],
                    row["pid"],
                    row["summary"],
                    row["returncode"],
                    row["log_path"],
                ),
            )
            self.connection.execute(
                "UPDATE issues SET status=? WHERE node_id=?", (status, row["node_id"])
            )

    def _migrate_v2(self) -> None:
        existing = {
            row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")
        }
        if "agent_id" not in existing:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN agent_id TEXT")
        if "orca_task_id" not in existing:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN orca_task_id TEXT")
        if "orca_dispatch_id" not in existing:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN orca_dispatch_id TEXT"
            )
        if "orca_worktree_id" not in existing:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN orca_worktree_id TEXT"
            )

    def _migrate_v3(self) -> None:
        issue_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(issues)")
        }
        if "depends_on" not in issue_columns:
            self.connection.execute(
                "ALTER TABLE issues ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'"
            )
        attempt_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")
        }
        if "last_heartbeat" not in attempt_columns:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN last_heartbeat TEXT"
            )
        if "output_digest" not in attempt_columns:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN output_digest TEXT"
            )
        if "failure_patch_path" not in attempt_columns:
            self.connection.execute(
                "ALTER TABLE attempts ADD COLUMN failure_patch_path TEXT"
            )

    def _migrate_v4(self) -> None:
        attempt_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(attempts)")
        }
        if "pr_number" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN pr_number INTEGER")
        if "pr_url" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN pr_url TEXT")
        if "merged_at" not in attempt_columns:
            self.connection.execute("ALTER TABLE attempts ADD COLUMN merged_at TEXT")

    def metadata(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        return str(row[0]) if row else None

    def set_metadata(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO metadata(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def enqueue(self, issue: dict[str, Any]) -> bool:
        depends_on = normalize_depends_on(
            issue.get("depends_on")
            if "depends_on" in issue
            else parse_issue_dependencies(
                str(issue.get("body", "")), issue.get("repository")
            )
        )
        depends_json = json.dumps(depends_on, separators=(",", ":"))
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.connection.execute(
                """INSERT OR IGNORE INTO issues
                   (node_id, repository, issue_number, url, title, created_at,
                   issue_updated_at,
                    status, depends_on)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
                (
                    issue["id"],
                    issue["repository"],
                    issue["number"],
                    issue["url"],
                    issue.get("title", ""),
                    issue["createdAt"],
                    issue["updatedAt"],
                    depends_json,
                ),
            )
            if cursor.rowcount:
                self._event(
                    issue["id"],
                    "discovered",
                    {"url": issue["url"], "depends_on": depends_on},
                )
            else:
                self.connection.execute(
                    """UPDATE issues SET title=?, issue_updated_at=?, depends_on=?
                       WHERE node_id=? AND status IN ('queued', 'retry-pending',
                       'failed')""",
                    (
                        issue.get("title", ""),
                        issue["updatedAt"],
                        depends_json,
                        issue["id"],
                    ),
                )
                cursor = self.connection.execute(
                    """UPDATE issues SET status='retry-pending', title=?,
                    issue_updated_at=?,
                       depends_on=?, lease_started_at=NULL, lease_owner=NULL, pid=NULL,
                       summary=NULL,
                       returncode=NULL, log_path=NULL
                       WHERE node_id=? AND status='failed' AND attempts < ?""",
                    (
                        issue.get("title", ""),
                        issue["updatedAt"],
                        depends_json,
                        issue["id"],
                        self.max_attempts,
                    ),
                )
                if cursor.rowcount:
                    self._event(
                        issue["id"],
                        "automatic_retry_queued",
                        {
                            "attempts": int(
                                self.connection.execute(
                                    "SELECT attempts FROM issues WHERE node_id=?",
                                    (issue["id"],),
                                ).fetchone()[0]
                            ),
                            "max_attempts": self.max_attempts,
                        },
                    )
            self.connection.execute("COMMIT")
            return bool(cursor.rowcount)
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _repository_graph(
        self, repository: str
    ) -> tuple[dict[int, str], dict[int, list[int]]]:
        statuses: dict[int, str] = {}
        graph: dict[int, list[int]] = {}
        for row in self.connection.execute(
            "SELECT issue_number, status, depends_on FROM issues WHERE repository=?",
            (repository,),
        ).fetchall():
            number = int(row["issue_number"])
            statuses[number] = str(row["status"])
            graph[number] = normalize_depends_on(row["depends_on"])
        return statuses, graph

    def _resolve_external_dependencies(
        self, is_dependency_satisfied: Callable[[str, int], bool] | None
    ) -> dict[tuple[str, int], bool]:
        if is_dependency_satisfied is None:
            return {}
        candidates = self.connection.execute(
            "SELECT repository, depends_on FROM issues WHERE status IN ('queued', "
            "'retry-pending')"
        ).fetchall()
        ledger_decides = {
            (str(row["repository"]), int(row["issue_number"]))
            for row in self.connection.execute(
                "SELECT repository, issue_number, status FROM issues"
            ).fetchall()
            if row["status"] in RESOLVED_DEPENDENCY_STATES | LIVE_DEPENDENCY_STATES
        }
        resolved: dict[tuple[str, int], bool] = {}
        for row in candidates:
            repo = str(row["repository"])
            for dep in normalize_depends_on(row["depends_on"]):
                key = (repo, dep)
                if key not in ledger_decides and key not in resolved:
                    try:
                        resolved[key] = bool(is_dependency_satisfied(repo, dep))
                    except Exception:
                        resolved[key] = False
        return resolved

    def claim_many(
        self,
        limit: int,
        at: dt.datetime | None = None,
        is_dependency_satisfied: Callable[[str, int], bool] | None = None,
    ) -> list[dict[str, Any]]:
        current = at or now()
        external_satisfied = self._resolve_external_dependencies(
            is_dependency_satisfied
        )
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for row in self.connection.execute(
                "SELECT * FROM issues WHERE status='claimed' ORDER BY created_at"
            ).fetchall():
                local_live = (
                    row["lease_owner"] == socket.gethostname()
                    and orca_platform.process_alive(int(row["pid"] or 0)) is not False
                )
                lease_live = (
                    bool(row["lease_started_at"])
                    and (current - parse_time(row["lease_started_at"])).total_seconds()
                    <= self.lease_seconds
                )
                if local_live or lease_live:
                    continue
                self._finish_stale(row)
            active = int(
                self.connection.execute(
                    "SELECT COUNT(*) FROM issues WHERE status IN ('claimed', 'running')"
                ).fetchone()[0]
            )
            available = max(0, limit - active)
            if available <= 0:
                self.connection.execute("COMMIT")
                return []
            candidates = self.connection.execute(
                """SELECT * FROM issues WHERE status IN ('queued', 'retry-pending')
                   ORDER BY created_at, issue_number"""
            ).fetchall()
            if not candidates:
                self.connection.execute("COMMIT")
                return []
            repo_cache: dict[str, tuple[dict[int, str], dict[int, list[int]]]] = {}
            chosen: list[sqlite3.Row] = []
            for row in candidates:
                if len(chosen) >= available:
                    break
                deps = normalize_depends_on(row["depends_on"])
                if deps:
                    repo = str(row["repository"])
                    if repo not in repo_cache:
                        repo_cache[repo] = self._repository_graph(repo)
                    statuses, graph = repo_cache[repo]
                    cycle = find_dependency_cycle(int(row["issue_number"]), graph)
                    if cycle is not None:
                        chain = " -> ".join(f"#{num}" for num in cycle)
                        summary = f"dependency cycle detected: {chain}"
                        self.connection.execute(
                            "UPDATE issues SET status='blocked', summary=? WHERE "
                            "node_id=?",
                            (summary, row["node_id"]),
                        )
                        self._event(
                            row["node_id"], "dependency_cycle", {"cycle": cycle}
                        )
                        continue
                    unmet = []
                    for dep in deps:
                        status = statuses.get(dep)
                        if status in RESOLVED_DEPENDENCY_STATES:
                            continue
                        if status in LIVE_DEPENDENCY_STATES or not (
                            external_satisfied.get((repo, dep), False)
                        ):
                            unmet.append(dep)
                    if unmet:
                        continue
                chosen.append(row)
            if not chosen:
                self.connection.execute("COMMIT")
                return []
            claimed: list[dict[str, Any]] = []
            for row in chosen:
                attempt = int(
                    self.connection.execute(
                        "SELECT COALESCE(MAX(attempt_number), 0) + 1 FROM attempts "
                        "WHERE node_id=?",
                        (row["node_id"],),
                    ).fetchone()[0]
                )
                started, owner = iso(current), socket.gethostname()
                self.connection.execute(
                    """UPDATE issues SET status='claimed', attempts=?,
                    lease_started_at=?, lease_owner=?,
                       pid=NULL, summary=NULL, returncode=NULL, log_path=NULL WHERE
                       node_id=?""",
                    (attempt, started, owner, row["node_id"]),
                )
                self.connection.execute(
                    "INSERT INTO attempts(node_id, attempt_number, status, "
                    "lease_started_at, lease_owner, last_heartbeat) "
                    "VALUES (?, ?, 'claimed', ?, ?, ?)",
                    (row["node_id"], attempt, started, owner, started),
                )
                self._event(row["node_id"], "claimed", {"attempt": attempt})
                value = dict(row)
                value["depends_on"] = normalize_depends_on(row["depends_on"])
                value["attempt_number"] = attempt
                claimed.append(value)
            self.connection.execute("COMMIT")
            return claimed
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def claim_next(
        self,
        at: dt.datetime | None = None,
        is_dependency_satisfied: Callable[[str, int], bool] | None = None,
    ) -> dict[str, Any] | None:
        values = self.claim_many(1, at, is_dependency_satisfied=is_dependency_satisfied)
        return values[0] if values else None

    def _finish_stale(self, row: sqlite3.Row) -> None:
        summary = "worker lease expired; inspect the recorded attempt before retrying"
        self.connection.execute(
            "UPDATE issues SET status='needs-human', summary=?, pid=NULL WHERE "
            "node_id=?",
            (summary, row["node_id"]),
        )
        self.connection.execute(
            "UPDATE attempts SET status='needs-human', summary=?, pid=NULL WHERE "
            "node_id=? AND attempt_number=?",
            (summary, row["node_id"], row["attempts"]),
        )
        self._event(row["node_id"], "stale_worker", {"attempt": row["attempts"]})

    def running(self, node_id: str, attempt: int, pid: int) -> None:
        self._update(node_id, attempt, "running", {"pid": pid}, "started")

    def assign_artifacts(
        self, node_id: str, attempt: int, run_id: str, worktree: Path, branch: str
    ) -> None:
        self._update(
            node_id,
            attempt,
            "claimed",
            {
                "run_id": run_id,
                "worktree_path": str(worktree),
                "branch": branch,
            },
            "artifacts_assigned",
        )

    def assign_orca(self, node_id: str, attempt: int, **fields: Any) -> None:
        required = (
            "orca_task_id",
            "orca_dispatch_id",
            "orca_worktree_id",
            "worktree_path",
        )
        if any(
            not isinstance(fields.get(name), str) or not fields[name]
            for name in required
        ):
            raise OrcaIdentityError("Orca dispatch evidence is incomplete")
        if not execution_path(fields["worktree_path"], self.path_style).is_absolute():
            raise OrcaIdentityError("Orca worktree path must be absolute")
        fields.setdefault("last_heartbeat", iso())
        self._update(
            node_id, attempt, "running", fields, "orca_dispatched", validate_orca=True
        )

    def heartbeat(
        self,
        node_id: str,
        attempt: int,
        at: dt.datetime | None = None,
        output_digest: str | None = None,
    ) -> None:
        timestamp = iso(at)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if output_digest is None:
                cursor = self.connection.execute(
                    "UPDATE attempts SET last_heartbeat=? WHERE node_id=? AND "
                    "attempt_number=? AND status='running'",
                    (timestamp, node_id, attempt),
                )
            else:
                cursor = self.connection.execute(
                    "UPDATE attempts SET last_heartbeat=?, output_digest=? "
                    "WHERE node_id=? AND attempt_number=? AND status='running'",
                    (timestamp, output_digest, node_id, attempt),
                )
            if cursor.rowcount:
                self._event(node_id, "heartbeat", {"attempt": attempt, "at": timestamp})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def begin_human_wait(self, node_id: str, attempt: int, at: dt.datetime) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "UPDATE attempts SET waiting_since=? WHERE node_id=? AND "
                "attempt_number=? AND status='running'",
                (iso(at), node_id, attempt),
            )
            self._event(node_id, "human_wait_started", {"attempt": attempt})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def end_human_wait(
        self, node_id: str, attempt: int, at: dt.datetime, waited: float
    ) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "UPDATE attempts SET waiting_since=NULL, waited_seconds=?, "
                "last_heartbeat=? WHERE node_id=? AND attempt_number=? AND "
                "status='running'",
                (waited, iso(at), node_id, attempt),
            )
            self._event(
                node_id,
                "human_wait_ended",
                {"attempt": attempt, "waited_seconds": waited},
            )
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def ensure_orca_identity_available(
        self, node_id: str, attempt: int, name: str, value: str
    ) -> None:
        if name not in {
            "orca_task_id",
            "orca_dispatch_id",
            "orca_worktree_id",
            "worktree_path",
        }:
            raise WatcherError("unsupported Orca identity field")
        if not isinstance(value, str) or not value:
            raise OrcaIdentityError(f"Orca {name} is missing")
        if (
            name == "worktree_path"
            and not execution_path(value, self.path_style).is_absolute()
        ):
            raise OrcaIdentityError("Orca worktree path must be absolute")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self._ensure_orca_identity_available(node_id, attempt, name, value)
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def active_attempts(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.connection.execute(
                """SELECT attempts.*, issues.repository, issues.issue_number,
                issues.url, issues.title, issues.issue_updated_at
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status='running' ORDER BY issues.created_at,
               issues.issue_number"""
            )
        ]

    def open_pr_attempts(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.connection.execute(
                """SELECT attempts.*, issues.repository, issues.issue_number,
                issues.url, issues.title, issues.issue_updated_at
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status='pr-open' ORDER BY issues.created_at,
               issues.issue_number"""
            )
        ]

    def conflict_resolution_count(self, node_id: str) -> int:
        row = self.connection.execute(
            "SELECT COUNT(*) FROM events WHERE node_id=? AND "
            "kind='pr_conflict_requeued'",
            (node_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def conflict_context_for_attempt(
        self, node_id: str, attempt: int
    ) -> dict[str, Any] | None:
        if attempt <= 1:
            return None
        rows = self.connection.execute(
            "SELECT detail FROM events WHERE node_id=? AND "
            "kind='pr_conflict_requeued' ORDER BY id DESC",
            (node_id,),
        ).fetchall()
        for row in rows:
            try:
                detail = json.loads(row["detail"])
            except json.JSONDecodeError:
                continue
            if (
                isinstance(detail, dict)
                and int(detail.get("attempt", -1)) == attempt - 1
            ):
                return detail
        return None

    def requeue_pr_conflict(
        self,
        node_id: str,
        attempt: int,
        pr_number: int | None,
        pr_url: str,
        head_branch: str,
        base_branch: str,
        head_sha: str,
        summary: str,
        round_number: int,
    ) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            cursor = self.connection.execute(
                "UPDATE attempts SET status='rejected', pid=NULL, summary=? WHERE "
                "node_id=? AND attempt_number=?",
                (summary, node_id, attempt),
            )
            if not cursor.rowcount:
                raise WatcherError("attempt not found")
            self.connection.execute(
                """UPDATE issues SET status='retry-pending', lease_started_at=NULL,
                lease_owner=NULL,
                   pid=NULL, summary=?, returncode=NULL, log_path=NULL WHERE
                   node_id=?""",
                (summary, node_id),
            )
            self._event(
                node_id,
                "pr_conflict_requeued",
                {
                    "attempt": attempt,
                    "pr_number": pr_number,
                    "pr_url": pr_url,
                    "head_branch": head_branch,
                    "base_branch": base_branch,
                    "head_sha": head_sha,
                    "round": round_number,
                },
            )
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def finish(
        self,
        node_id: str,
        attempt: int,
        status: str,
        validate_orca: bool = False,
        **fields: Any,
    ) -> None:
        if status == "succeeded":
            status = "ready-for-review"
        if status not in STOPPED_STATES:
            raise WatcherError(f"invalid result status: {status}")
        fields["pid"] = None
        self._update(
            node_id, attempt, status, fields, "finished", validate_orca=validate_orca
        )

    def _update(
        self,
        node_id: str,
        attempt: int,
        status: str,
        fields: dict[str, Any],
        kind: str,
        validate_orca: bool = False,
    ) -> None:
        allowed = {
            "pid",
            "run_id",
            "worktree_path",
            "branch",
            "base_sha",
            "head_sha",
            "summary",
            "returncode",
            "log_path",
            "agent_id",
            "orca_task_id",
            "orca_dispatch_id",
            "orca_worktree_id",
            "last_heartbeat",
            "output_digest",
            "failure_patch_path",
            "pr_number",
            "pr_url",
            "merged_at",
        }
        if any(key not in allowed for key in fields):
            raise WatcherError("unsupported attempt field")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if validate_orca:
                for name in (
                    "orca_task_id",
                    "orca_dispatch_id",
                    "orca_worktree_id",
                    "worktree_path",
                ):
                    if name in fields:
                        self._ensure_orca_identity_available(
                            node_id, attempt, name, fields[name]
                        )
            parameters = {"status": status, "node_id": node_id, "attempt": attempt}
            for name in allowed:
                parameters[name] = fields.get(name)
                parameters[f"set_{name}"] = name in fields
            # Static SQL with bound parameters.
            # pi-lens-ignore: python-sql-injection
            cursor = self.connection.execute(
                """UPDATE attempts SET status=:status,
                    pid=CASE WHEN :set_pid
                        THEN :pid ELSE pid END,
                    summary=CASE WHEN :set_summary
                        THEN :summary ELSE summary END,
                    returncode=CASE WHEN :set_returncode
                        THEN :returncode ELSE returncode END,
                    log_path=CASE WHEN :set_log_path
                        THEN :log_path ELSE log_path END,
                    run_id=CASE WHEN :set_run_id
                        THEN :run_id ELSE run_id END,
                    worktree_path=CASE WHEN :set_worktree_path
                        THEN :worktree_path ELSE worktree_path END,
                    branch=CASE WHEN :set_branch
                        THEN :branch ELSE branch END,
                    base_sha=CASE WHEN :set_base_sha
                        THEN :base_sha ELSE base_sha END,
                    head_sha=CASE WHEN :set_head_sha
                        THEN :head_sha ELSE head_sha END,
                    agent_id=CASE WHEN :set_agent_id
                        THEN :agent_id ELSE agent_id END,
                    orca_task_id=CASE WHEN :set_orca_task_id
                        THEN :orca_task_id ELSE orca_task_id END,
                    orca_dispatch_id=CASE WHEN :set_orca_dispatch_id
                        THEN :orca_dispatch_id ELSE orca_dispatch_id END,
                    orca_worktree_id=CASE WHEN :set_orca_worktree_id
                        THEN :orca_worktree_id ELSE orca_worktree_id END,
                    last_heartbeat=CASE WHEN :set_last_heartbeat
                        THEN :last_heartbeat ELSE last_heartbeat END,
                    output_digest=CASE WHEN :set_output_digest
                        THEN :output_digest ELSE output_digest END,
                    failure_patch_path=CASE WHEN :set_failure_patch_path
                        THEN :failure_patch_path ELSE failure_patch_path END,
                    pr_number=CASE WHEN :set_pr_number
                        THEN :pr_number ELSE pr_number END,
                    pr_url=CASE WHEN :set_pr_url
                        THEN :pr_url ELSE pr_url END,
                    merged_at=CASE WHEN :set_merged_at
                        THEN :merged_at ELSE merged_at END
                WHERE node_id=:node_id AND attempt_number=:attempt""",
                parameters,
            )
            if not cursor.rowcount:
                raise WatcherError("attempt not found")
            # Static SQL with bound parameters.
            # pi-lens-ignore: python-sql-injection
            self.connection.execute(
                """UPDATE issues SET status=:status,
                    pid=CASE WHEN :set_pid
                        THEN :pid ELSE pid END,
                    summary=CASE WHEN :set_summary
                        THEN :summary ELSE summary END,
                    returncode=CASE WHEN :set_returncode
                        THEN :returncode ELSE returncode END,
                    log_path=CASE WHEN :set_log_path
                        THEN :log_path ELSE log_path END
                WHERE node_id=:node_id""",
                parameters,
            )
            self._event(node_id, kind, {"attempt": attempt, "status": status})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _ensure_orca_identity_available(
        self, node_id: str, attempt: int, name: str, value: str
    ) -> None:
        def matches(recorded: str) -> bool:
            if name != "worktree_path":
                return recorded == value
            if self.path_style == local_path_style():
                return same_path(
                    str(Path(recorded).resolve()),
                    str(Path(value).resolve()),
                    self.path_style,
                )
            return same_path(recorded, value, self.path_style)

        current = self.connection.execute(
            "SELECT orca_task_id, orca_dispatch_id, orca_worktree_id, worktree_path "
            "FROM attempts WHERE node_id=? AND attempt_number=?",
            (node_id, attempt),
        ).fetchone()
        if current is None:
            raise WatcherError("attempt not found")
        recorded = current[name]
        if recorded is not None and not matches(recorded):
            raise OrcaIdentityError(f"Orca attempted to replace recorded {name}")
        candidates = self.connection.execute(
            "SELECT orca_task_id, orca_dispatch_id, orca_worktree_id, worktree_path "
            "FROM attempts WHERE NOT (node_id=? AND attempt_number=?)",
            (node_id, attempt),
        )
        if any(row[name] is not None and matches(row[name]) for row in candidates):
            raise OrcaIdentityError(
                f"Orca reused recorded {name} from another Issue or attempt"
            )

    def retry(
        self, url: str, repo: Path, discard: bool, orca_cli: str | None = None
    ) -> int:
        issue = self.connection.execute(
            "SELECT * FROM issues WHERE url=?", (url,)
        ).fetchone()
        if issue is None:
            raise WatcherError(f"unknown Issue URL: {url}")
        if issue["status"] not in STOPPED_STATES:
            raise WatcherError("only a stopped Issue can be retried")
        row = self.connection.execute(
            "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?",
            (issue["node_id"], issue["attempts"]),
        ).fetchone()
        attempt = dict(row) if row else {}
        blocked = destructive_cleanup_blocker(attempt, orca_cli)
        if blocked:
            raise WatcherError(blocked)
        if discard:
            cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if row:
                self.connection.execute(
                    "UPDATE attempts SET status='rejected', pid=NULL WHERE node_id=? "
                    "AND attempt_number=?",
                    (issue["node_id"], issue["attempts"]),
                )
            self.connection.execute(
                """UPDATE issues SET status='retry-pending', lease_started_at=NULL,
                lease_owner=NULL,
                   pid=NULL, summary=NULL, returncode=NULL, log_path=NULL WHERE
                   node_id=?""",
                (issue["node_id"],),
            )
            self._event(issue["node_id"], "retry_requested", {"discarded": discard})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return int(issue["attempts"]) + 1

    def discard(
        self, url: str, repo: Path, orca_cli: str | None = None
    ) -> dict[str, Any]:
        issue = self.connection.execute(
            "SELECT * FROM issues WHERE url=?", (url,)
        ).fetchone()
        if issue is None:
            raise WatcherError(f"unknown Issue URL: {url}")
        if issue["status"] in RESOLVED_DEPENDENCY_STATES:
            raise WatcherError("an accepted or merged Issue cannot be discarded")
        row = self.connection.execute(
            "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?",
            (issue["node_id"], issue["attempts"]),
        ).fetchone()
        if row is None:
            raise WatcherError("Issue has no recorded attempt to discard")
        attempt = dict(row)
        blocked = destructive_cleanup_blocker(attempt, orca_cli)
        if blocked:
            raise WatcherError(blocked)
        cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
        summary = "explicitly discarded after confirming no live worker"
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "UPDATE attempts SET status='discarded', pid=NULL, summary=? "
                "WHERE node_id=? AND attempt_number=?",
                (summary, issue["node_id"], issue["attempts"]),
            )
            self.connection.execute(
                "UPDATE issues SET status='discarded', pid=NULL, summary=? WHERE "
                "node_id=?",
                (summary, issue["node_id"]),
            )
            self._event(issue["node_id"], "discarded", {"attempt": issue["attempts"]})
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        return {
            "status": "discarded",
            "url": url,
            "attempt": int(issue["attempts"]),
            "summary": summary,
        }

    def accept(
        self, url: str, repo: Path, target_branch: str, orca_cli: str | None = None
    ) -> dict[str, str]:
        issue = self.connection.execute(
            "SELECT * FROM issues WHERE url=?", (url,)
        ).fetchone()
        if issue is None or issue["status"] != "ready-for-review":
            raise WatcherError("Issue must be ready-for-review before acceptance")
        attempt = dict(
            self.connection.execute(
                "SELECT * FROM attempts WHERE node_id=? AND attempt_number=?",
                (issue["node_id"], issue["attempts"]),
            ).fetchone()
        )
        if git(repo, "branch", "--show-current") != target_branch:
            raise WatcherError(f"target branch {target_branch} is not checked out")
        if git(repo, "status", "--porcelain"):
            raise WatcherError("target worktree must be clean before merging")
        worktree_value = attempt.get("worktree_path")
        registered = (
            isinstance(worktree_value, str)
            and Path(worktree_value).is_absolute()
            and Path(worktree_value).resolve() in worktree_paths(repo)
        )
        if registered:
            validate_attempt(repo, attempt, url=url)
            result = command(
                [
                    "git",
                    "-C",
                    str(repo),
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    attempt["head_sha"],
                ],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
            if result.returncode:
                raise WatcherError(result.stderr.strip() or "local merge failed")
        else:
            validate_already_merged_attempt(repo, attempt, url)
        close_github_issue(url)
        self._update(
            issue["node_id"],
            issue["attempts"],
            "accepted",
            {"summary": "merged locally and closed Issue"},
            "accepted",
        )
        response = {
            "status": "accepted",
            "target_branch": target_branch,
            "head": git(repo, "rev-parse", "HEAD"),
            "issue": "closed",
        }
        try:
            cleanup_attempt(repo, attempt, force=False, orca_cli=orca_cli)
        except WatcherError as exc:
            response["cleanup_warning"] = str(exc)
        return response

    def prune(
        self,
        repo: Path,
        older_than_hours: float = 24.0,
        dry_run: bool = False,
        orca_cli: str | None = None,
        at: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if older_than_hours < 0:
            raise WatcherError("older_than_hours must be non-negative")
        current = at or now()
        cutoff_seconds = older_than_hours * 3600.0
        rows = self.connection.execute(
            """SELECT attempts.*, issues.issue_number, issues.status AS issue_status,
                      issues.attempts AS latest_attempt, issues.url
               FROM attempts JOIN issues USING(node_id)
               WHERE attempts.status IN ('failed', 'discarded', 'rejected')
                 AND attempts.worktree_path IS NOT NULL
               ORDER BY issues.issue_number, attempts.attempt_number"""
        ).fetchall()
        candidates: list[dict[str, Any]] = []
        pruned: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in rows:
            attempt = dict(row)
            if (
                attempt["attempt_number"] == attempt["latest_attempt"]
                and attempt["issue_status"] in PROTECTED_ISSUE_STATES
            ):
                continue
            worktree_path = Path(attempt["worktree_path"])
            branch = attempt.get("branch")
            branch_exists = (
                bool(branch)
                and command(
                    [
                        "git",
                        "-C",
                        str(repo),
                        "show-ref",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{branch}",
                    ],
                    timeout=COMMAND_TIMEOUT_SECONDS,
                ).returncode
                == 0
            )
            if not worktree_path.exists() and not branch_exists:
                continue
            ref_time = attempt.get("last_heartbeat") or attempt.get("lease_started_at")
            if not ref_time:
                continue
            age_seconds = (current - parse_time(ref_time)).total_seconds()
            if age_seconds < cutoff_seconds:
                continue
            try:
                blocked = destructive_cleanup_blocker(attempt, orca_cli)
            except WatcherError as exc:
                blocked = str(exc)
            if blocked:
                skipped.append(
                    {
                        "url": attempt["url"],
                        "attempt": attempt["attempt_number"],
                        "reason": blocked,
                    }
                )
                continue
            entry = {
                "url": attempt["url"],
                "issue_number": attempt["issue_number"],
                "attempt": attempt["attempt_number"],
                "status": attempt["status"],
                "worktree_path": attempt["worktree_path"],
                "branch": branch,
                "age_hours": round(age_seconds / 3600.0, 2),
                "failure_patch_path": attempt.get("failure_patch_path"),
            }
            candidates.append(entry)
            if dry_run:
                continue
            patch_path = attempt.get("failure_patch_path")
            if not patch_path and worktree_path.is_dir():
                patch_path = export_failure_patch(repo, self.path, attempt)
                if patch_path:
                    entry["failure_patch_path"] = patch_path
                    self.connection.execute("BEGIN IMMEDIATE")
                    try:
                        self.connection.execute(
                            "UPDATE attempts SET failure_patch_path=? WHERE "
                            "node_id=? AND attempt_number=?",
                            (patch_path, attempt["node_id"], attempt["attempt_number"]),
                        )
                        self.connection.execute("COMMIT")
                    except Exception:
                        self.connection.execute("ROLLBACK")
                        raise
            try:
                cleanup_attempt(repo, attempt, force=True, orca_cli=orca_cli)
            except WatcherError as exc:
                skipped.append(
                    {
                        "url": attempt["url"],
                        "attempt": attempt["attempt_number"],
                        "reason": str(exc),
                    }
                )
                continue
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self._event(
                    attempt["node_id"],
                    "pruned",
                    {
                        "attempt": attempt["attempt_number"],
                        "worktree_path": attempt["worktree_path"],
                        "failure_patch_path": patch_path,
                    },
                )
                self.connection.execute("COMMIT")
            except Exception:
                self.connection.execute("ROLLBACK")
                raise
            pruned.append(entry)
        return {
            "status": "dry-run" if dry_run else "pruned",
            "older_than_hours": older_than_hours,
            "candidates": candidates,
            "pruned": pruned,
            "skipped": skipped,
        }

    def snapshot(self) -> dict[str, Any]:
        issues = [
            dict(row)
            for row in self.connection.execute(
                "SELECT * FROM issues ORDER BY created_at, issue_number"
            )
        ]
        repo_statuses: dict[str, dict[int, str]] = {}
        for issue in issues:
            repo_statuses.setdefault(issue["repository"], {})[
                int(issue["issue_number"])
            ] = str(issue["status"])
        status_counts: dict[str, int] = {}
        waiting_on_dependencies = 0
        for issue in issues:
            deps = normalize_depends_on(issue.get("depends_on"))
            issue["depends_on"] = deps
            waiting = (
                [
                    dep
                    for dep in deps
                    if repo_statuses.get(issue["repository"], {}).get(dep)
                    not in RESOLVED_DEPENDENCY_STATES
                ]
                if issue["status"] in {"queued", "retry-pending"} and deps
                else []
            )
            issue["waiting_on"] = waiting
            if waiting:
                waiting_on_dependencies += 1
            status_counts[issue["status"]] = status_counts.get(issue["status"], 0) + 1
            issue["attempt_history"] = [
                dict(row)
                for row in self.connection.execute(
                    "SELECT * FROM attempts WHERE node_id=? ORDER BY attempt_number",
                    (issue["node_id"],),
                )
            ]
        return {
            "schema_version": LEDGER_VERSION,
            "summary": {
                "total": len(issues),
                "by_status": status_counts,
                "waiting_on_dependencies": waiting_on_dependencies,
            },
            "issues": issues,
        }

    def _event(self, node_id: str, kind: str, detail: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO events(node_id, at, kind, detail) VALUES (?, ?, ?, ?)",
            (
                node_id,
                iso(),
                kind,
                json.dumps(detail, ensure_ascii=False, sort_keys=True),
            ),
        )


def destructive_cleanup_blocker(attempt: dict[str, Any], cli: str | None) -> str | None:
    alive = orca_platform.process_alive(int(attempt.get("pid") or 0))
    if alive is None:
        return "could not confirm local worker liveness"
    if alive:
        return "the recorded worker is still running"
    dispatch_id = attempt.get("orca_dispatch_id")
    if dispatch_id and cli:
        try:
            state = orca_call(
                {"orca": {"cli": cli}},
                "orchestration",
                "worker-show",
                "--dispatch",
                dispatch_id,
            )
        except OrcaCommandError as exc:
            if nested_value(exc.response, ("error", "code")) != "not_found":
                raise
        else:
            if worker_state(state) == "running":
                return "the recorded Orca worker is still running"
    return None


def command(
    argv: list[str],
    cwd: Path | None = None,
    *,
    timeout: int,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ if env is None else env)
    is_github = Path(argv[0]).name.lower() in {"gh", "gh.exe"}
    if is_github:
        environment.setdefault("GODEBUG", "http2client=0")
    retries = 2 if is_github else 0
    while True:
        try:
            result = subprocess.run(
                argv,
                cwd=cwd,
                env=environment,
                check=False,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise WatcherError(f"{argv[0]} command timeout after {timeout}s") from exc
        except OSError as exc:
            raise WatcherError(f"cannot run {argv[0]}: {exc}") from exc
        if not retries or result.returncode == 0 or "EOF" not in result.stderr:
            return result
        retries -= 1


def github_issue_state(url: str) -> str:
    result = command(
        ["gh", "issue", "view", url, "--json", "state,url"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "could not read GitHub Issue state")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh issue view returned invalid JSON") from exc
    if (
        not isinstance(value, dict)
        or value.get("url") != url
        or value.get("state") not in {"OPEN", "CLOSED"}
    ):
        raise WatcherError("gh issue view returned an unexpected Issue")
    return str(value["state"])


def close_github_issue(url: str) -> None:
    if github_issue_state(url) == "CLOSED":
        return
    result = command(
        ["gh", "issue", "close", url, "--reason", "completed"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode and github_issue_state(url) != "CLOSED":
        raise WatcherError(result.stderr.strip() or "GitHub Issue close failed")
    if github_issue_state(url) != "CLOSED":
        raise WatcherError("GitHub Issue remained open after close")


def nested_value(value: Any, *paths: tuple[str, ...]) -> Any:
    for path in paths:
        current = value
        for key in path:
            if not isinstance(current, dict) or key not in current:
                break
            current = current[key]
        else:
            if current is not None:
                return current
    return None


def string_content(value: Any) -> str:
    values: list[str] = []
    if isinstance(value, str):
        values.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            values.append(string_content(item))
    elif isinstance(value, list):
        for item in value:
            values.append(string_content(item))
    return "\n".join(item for item in values if item)


def named_values(value: Any, names: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names and isinstance(item, str):
                found.append(item.lower())
            found.extend(named_values(item, names))
    elif isinstance(value, list):
        for item in value:
            found.extend(named_values(item, names))
    return found


def find_worktree(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        identity = value.get("id") or value.get("worktreeId")
        path = value.get("path") or value.get("worktreePath")
        if isinstance(identity, str) and isinstance(path, str) and "::" in identity:
            return value
        for item in value.values():
            found = find_worktree(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_worktree(item)
            if found:
                return found
    return {}


def find_worktree_id(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("worktreeId", "worktree_id", "workspace"):
            identity = value.get(key)
            if isinstance(identity, str) and "::" in identity:
                return identity
            if isinstance(identity, dict):
                nested_id = identity.get("id") or identity.get("worktreeId")
                if isinstance(nested_id, str) and "::" in nested_id:
                    return nested_id
        if value.get("kind") == "worktree":
            identity = value.get("id")
            if isinstance(identity, str) and "::" in identity:
                return identity
        for item in value.values():
            found = find_worktree_id(item)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_worktree_id(item)
            if found:
                return found
    return None


def find_named_string(value: Any, names: set[str]) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names and isinstance(item, str) and item:
                return item
            found = find_named_string(item, names)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = find_named_string(item, names)
            if found:
                return found
    return None


def local_path_style() -> PathStyle:
    return "windows" if orca_platform.IS_WINDOWS else "posix"


def execution_path(value: str, style: PathStyle) -> PurePosixPath | PureWindowsPath:
    return PureWindowsPath(value) if style == "windows" else PurePosixPath(value)


def orca_target(config: dict[str, Any]) -> OrcaTarget:
    target = config.get("orca_target")
    if isinstance(target, OrcaTarget):
        return target
    cli = config.get("orca", {}).get("cli")
    return OrcaTarget(orca_platform.resolve_orca_cli(cli), local_path_style())


def orca_call(config: dict[str, Any], *args: str) -> dict[str, Any]:
    target = orca_target(config)
    result = command(
        target.argv(*args), env=target.env(os.environ), timeout=COMMAND_TIMEOUT_SECONDS
    )
    try:
        value = json.loads(result.stdout or result.stderr)
    except json.JSONDecodeError as exc:
        raise OrcaCommandError(
            result.stderr.strip() or "Orca returned invalid JSON", {}
        ) from exc
    if not isinstance(value, dict):
        raise OrcaCommandError("Orca returned a non-object response", {})
    if result.returncode or value.get("ok") is False:
        message = nested_value(value, ("error", "message"))
        raise OrcaCommandError(
            message or result.stderr.strip() or "Orca command failed", value
        )
    return value


def git(repo: Path, *args: str) -> str:
    result = command(["git", "-C", str(repo), *args], timeout=COMMAND_TIMEOUT_SECONDS)
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "Git command failed")
    return result.stdout.strip()


def worktree_paths(repo: Path) -> set[Path]:
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in git(repo, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    }


def validate_attempt(
    repo: Path,
    attempt: dict[str, Any],
    *,
    require_repair_ledger: bool = True,
    url: str | None = None,
) -> None:
    required = ("run_id", "worktree_path", "branch", "base_sha", "head_sha")
    if any(
        not isinstance(attempt.get(key), str) or not attempt[key] for key in required
    ):
        raise WatcherError("successful receipt is missing worktree evidence")
    worktree = Path(attempt["worktree_path"])
    if (
        not worktree.is_absolute()
        or worktree.resolve() == repo.resolve()
        or worktree.resolve() not in worktree_paths(repo)
    ):
        raise WatcherError("receipt worktree is not a registered isolated worktree")
    if (
        not attempt.get("orca_worktree_id")
        and not attempt["branch"].startswith("repair/")
    ) or git(worktree, "branch", "--show-current") != attempt["branch"]:
        raise WatcherError("receipt branch does not match a repair worktree")
    if git(worktree, "rev-parse", "HEAD") != attempt["head_sha"]:
        raise WatcherError("receipt head SHA does not match the worktree")
    if git(worktree, "status", "--porcelain"):
        raise WatcherError("receipt worktree is not clean")
    if (
        git(repo, "rev-parse", f"{attempt['base_sha']}^{{commit}}")
        != attempt["base_sha"]
    ):
        raise WatcherError("receipt base SHA is invalid")
    if not require_repair_ledger:
        if attempt["head_sha"] == attempt["base_sha"]:
            raise WatcherError("lite receipt has no new commits beyond base SHA")
        return
    state = repair_run_state(repo, attempt["run_id"])
    if (
        state.get("base_sha") != attempt["base_sha"]
        or (url is not None and state.get("source_url") != url)
        or attempt["head_sha"] not in commit_receipt_shas(state.get("receipts"))
        or state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}
    ):
        raise WatcherError("repair run ledger does not confirm a reviewed local result")


def commit_receipt_shas(receipts: object) -> set[str]:
    if not isinstance(receipts, dict):
        return set()
    return {
        item["value"]
        for item in receipts.values()
        if isinstance(item, dict)
        and item.get("kind") == "commit"
        and isinstance(item.get("value"), str)
    }


def validate_already_merged_attempt(
    repo: Path, attempt: dict[str, Any], url: str
) -> None:
    required = ("run_id", "worktree_path", "branch", "base_sha", "head_sha")
    if any(
        not isinstance(attempt.get(key), str) or not attempt[key] for key in required
    ):
        raise WatcherError("successful receipt is missing worktree evidence")
    for name in ("base_sha", "head_sha"):
        if git(repo, "rev-parse", f"{attempt[name]}^{{commit}}") != attempt[name]:
            raise WatcherError(f"receipt {name.removesuffix('_sha')} SHA is invalid")
    state = load_repair_run_state(repo, attempt["run_id"])
    if (
        state.get("base_sha") != attempt["base_sha"]
        or state.get("source_url") != url
        or attempt["head_sha"] not in commit_receipt_shas(state.get("receipts"))
        or state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}
    ):
        raise WatcherError("repair run ledger does not confirm a reviewed local result")
    head_sha = attempt["head_sha"]
    if not isinstance(head_sha, str):
        raise WatcherError("successful receipt is missing a head SHA")
    merged = command(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", head_sha, "HEAD"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if merged.returncode:
        raise WatcherError("recorded head is not merged into the target branch")


def repair_run_state(repo: Path, run_id: str) -> dict[str, Any]:
    state = load_repair_run_state(repo, run_id)
    common = git_common_dir(repo)
    recorded_repo = Path(state.get("repository", "")).resolve()
    try:
        same_git_repository = git_common_dir(recorded_repo) == common
    except (WatcherError, OSError):
        same_git_repository = False
    if recorded_repo != repo.resolve() and not same_git_repository:
        raise WatcherError("repair run ledger belongs to a different run or repository")
    return state


def load_repair_run_state(repo: Path, run_id: str) -> dict[str, Any]:
    try:
        uuid.UUID(run_id)
    except ValueError as exc:
        raise WatcherError("receipt run ID is not a UUID") from exc
    common = git_common_dir(repo)
    state_path = common / "issue-repair" / "runs" / run_id / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        raise WatcherError("repair run ledger is missing or invalid") from exc
    if state.get("run_id") != run_id:
        raise WatcherError("repair run ledger belongs to a different run")
    return state


def git_common_dir(repo: Path) -> Path:
    value = Path(git(repo, "rev-parse", "--git-common-dir"))
    return (value if value.is_absolute() else repo / value).resolve()


def export_failure_patch(
    repo: Path, state_db: Path, attempt: dict[str, Any]
) -> str | None:
    worktree_value = attempt.get("worktree_path")
    if not isinstance(worktree_value, str) or not worktree_value:
        return None
    worktree = Path(worktree_value)
    if not worktree.is_dir():
        return None
    sections: list[str] = []
    try:
        base_sha = attempt.get("base_sha")
        if isinstance(base_sha, str) and base_sha:
            committed = command(
                ["git", "-C", str(worktree), "diff", f"{base_sha}..HEAD"],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
            if committed.returncode == 0 and committed.stdout.strip():
                sections.append(
                    f"# Committed diff ({base_sha}..HEAD)\n{committed.stdout}"
                )
        unstaged = command(
            ["git", "-C", str(worktree), "diff", "HEAD"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if unstaged.returncode == 0 and unstaged.stdout.strip():
            sections.append(f"# Working tree diff (HEAD)\n{unstaged.stdout}")
        status = command(
            ["git", "-C", str(worktree), "status", "--short"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if status.returncode == 0 and status.stdout.strip():
            sections.append(f"# Working tree status\n{status.stdout}")
    except OSError:
        return None
    if not sections:
        return None
    patch_dir = state_db.parent / "patches"
    patch_dir.mkdir(parents=True, exist_ok=True)
    issue_num = attempt.get("issue_number", "unknown")
    attempt_num = attempt.get("attempt_number", 0)
    patch_path = patch_dir / f"issue-{issue_num}-attempt-{attempt_num}.patch"
    patch_path.write_text("\n".join(sections).rstrip() + "\n", encoding="utf-8")
    return str(patch_path)


def cleanup_attempt(
    repo: Path, attempt: dict[str, Any], force: bool, orca_cli: str | None = None
) -> None:
    worktree_value, branch = attempt.get("worktree_path"), attempt.get("branch")
    if not worktree_value and not branch:
        return
    if not worktree_value or not branch or not attempt.get("run_id"):
        raise WatcherError("recorded attempt lacks a complete cleanup identity")
    worktree = Path(worktree_value)
    branch_exists = (
        command(
            [
                "git",
                "-C",
                str(repo),
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
            ],
            timeout=COMMAND_TIMEOUT_SECONDS,
        ).returncode
        == 0
    )
    orca_worktree_id = attempt.get("orca_worktree_id")
    if orca_worktree_id and orca_cli:
        if not worktree.exists() and not branch_exists:
            return
        busy = busy_terminal(attempt, orca_cli)
        if busy:
            raise WatcherError(
                f"Orca terminal {busy} is working in this worktree again; wait for it "
                "to finish or close it first"
            )
        orca_call(
            {"orca": {"cli": orca_cli}},
            "worktree",
            "rm",
            "--worktree",
            f"id:{orca_worktree_id}",
            "--force",
        )
        return
    if not branch.startswith("repair/"):
        raise WatcherError("refusing to delete a non-repair branch")
    if not worktree.is_absolute() or worktree.resolve() == repo.resolve():
        raise WatcherError("refusing to remove an unsafe worktree path")
    registered = worktree.resolve() in worktree_paths(repo)
    if not registered and not branch_exists:
        return
    if not registered:
        raise WatcherError(
            "recorded worktree is no longer registered; inspect it manually"
        )
    if git(worktree, "branch", "--show-current") != branch:
        raise WatcherError("recorded worktree and branch do not match")
    if worktree_value:
        argv = ["git", "-C", str(repo), "worktree", "remove"]
        if force:
            argv.append("--force")
        result = command([*argv, str(worktree)], timeout=COMMAND_TIMEOUT_SECONDS)
        if result.returncode:
            raise WatcherError(result.stderr.strip() or "failed to remove worktree")
    if branch:
        if branch_exists:
            result = command(
                ["git", "-C", str(repo), "branch", "-D" if force else "-d", branch],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
            if result.returncode:
                raise WatcherError(
                    result.stderr.strip() or "failed to delete repair branch"
                )


def github_login() -> str:
    result = command(
        ["gh", "api", "user", "--jq", ".login"], timeout=COMMAND_TIMEOUT_SECONDS
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "gh api user failed")
    return result.stdout.strip()


def repository_metadata(repository: dict[str, Any]) -> dict[str, Any]:
    result = command(
        [
            "gh",
            "repo",
            "view",
            repository["repository"],
            "--json",
            "id,nameWithOwner,isArchived,hasIssuesEnabled",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(
            result.stderr.strip() or f"failed to inspect {repository['repository']}"
        )
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh repo view returned invalid JSON") from exc
    if not isinstance(metadata, dict):
        raise WatcherError("gh repo view returned a non-object response")
    canonical_slug = metadata.get("nameWithOwner")
    if not isinstance(canonical_slug, str) or (
        canonical_slug.lower() != repository["repository"].lower()
    ):
        raise WatcherError(
            f"repository canonical name mismatch: {metadata.get('nameWithOwner')}"
        )
    if metadata.get("isArchived") or not metadata.get("hasIssuesEnabled"):
        raise WatcherError(
            f"repository is archived or Issues are disabled: {repository['repository']}"
        )
    if repository.get("repository_id") and repository["repository_id"] != metadata.get(
        "id"
    ):
        raise WatcherError(f"repository node ID mismatch: {repository['repository']}")
    return metadata


def list_issues(
    repository: dict[str, Any], login: str, created_through: dt.datetime | None = None
) -> list[dict[str, Any]]:
    repository_metadata(repository)
    slug = repository["repository"]
    author = login if repository["author"] == "@me" else repository["author"]
    result = command(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            slug,
            "--state",
            "open",
            "--limit",
            "1000",
            "--author",
            author,
            "--json",
            "id,number,url,title,body,author,labels,createdAt,updatedAt",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or f"failed to list Issues for {slug}")
    try:
        values = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh issue list returned invalid JSON") from exc
    if not isinstance(values, list) or any(
        not isinstance(item, dict) for item in values
    ):
        raise WatcherError("gh issue list returned an unexpected response")
    labels = set(repository.get("labels", []))
    eligible = []
    for issue in values:
        created = parse_time(issue["createdAt"])
        actual_labels = {item.get("name") for item in issue.get("labels", [])}
        if (
            (issue.get("author") or {}).get("login", "").lower() == author.lower()
            and labels.issubset(actual_labels)
            and (created_through is None or created <= created_through)
        ):
            issue["repository"] = slug
            issue["depends_on"] = parse_issue_dependencies(
                str(issue.get("body", "")), slug
            )
            eligible.append(issue)
    return eligible


def poll(config: dict[str, Any], ledger: Ledger) -> dict[str, Any]:
    login, observed, enqueued = github_login(), 0, 0
    for repository in config["repositories"]:
        boundary = now()
        for issue in list_issues(repository, login, created_through=boundary):
            observed += 1
            enqueued += int(ledger.enqueue(issue))
    return {"observed": observed, "enqueued": enqueued}


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _valid_receipt_dict(payload: str) -> dict[str, Any] | None:
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if (
        isinstance(value, dict)
        and isinstance(value.get("status"), str)
        and value["status"] in CHILD_STATES
        and isinstance(value.get("summary"), str)
    ):
        return value
    return None


def is_placeholder_receipt(receipt: dict[str, Any]) -> bool:
    return (
        receipt.get("run_id") == "<assigned run ID>"
        or receipt.get("worktree_path") == "<absolute worktree path>"
        or receipt.get("branch") == "<assigned branch>"
    )


def parse_receipt(output: str) -> dict[str, Any] | None:
    cleaned = strip_ansi(output)
    lines = cleaned.splitlines()
    parsed: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(lines):
        match = RECEIPT_START.match(raw_line)
        if not match:
            continue
        first_chunk = match.group(1).rstrip()
        direct = _valid_receipt_dict(first_chunk)
        if direct is not None:
            parsed.append(direct)
            continue
        # Terminal output (e.g. PTY fallback for antigravity/claude/codex) often
        # soft-wraps long JSON receipt lines across multiple indented rows.
        parts = [first_chunk]
        for cont in lines[idx + 1 : idx + 31]:
            stripped = cont.strip()
            if not stripped or "AUTOPILOT_RESULT" in stripped:
                break
            parts.append(stripped)
            for joiner in ("", " "):
                candidate = _valid_receipt_dict(joiner.join(parts))
                if candidate is not None:
                    parsed.append(candidate)
                    break
            else:
                continue
            break
    if parsed:
        return parsed[-1]
    return None


def recover_receipt_from_repair_ledger(
    repository: dict[str, Any] | None,
    attempt: dict[str, Any],
) -> dict[str, Any] | None:
    """Recover a receipt from the durable repair ledger when a completed worker's
    terminal output was unavailable, truncated, or raced against `worker_done`. A
    recovered success still passes `validate_attempt`; BLOCKED only yields needs-human.
    """
    if repository is None:
        return None
    run_id = attempt.get("run_id")
    worktree_path = attempt.get("worktree_path")
    branch = attempt.get("branch")
    if not all(isinstance(v, str) and v for v in (run_id, worktree_path, branch)):
        return None
    worktree = Path(str(worktree_path))
    if not worktree.is_dir():
        return None
    try:
        state = repair_run_state(repository["repo_path"], str(run_id))
    except WatcherError:
        return None
    if state.get("state") == "BLOCKED":
        events = state.get("events")
        note = next(
            (
                item.get("note")
                for item in reversed(events if isinstance(events, list) else [])
                if isinstance(item, dict) and item.get("next_state") == "BLOCKED"
            ),
            None,
        )
        return {
            "status": "needs-human",
            "summary": note or "repair ledger is BLOCKED and needs a human decision",
            "run_id": str(run_id),
            "worktree_path": str(worktree_path),
            "branch": str(branch),
        }
    if state.get("state") not in {"REVIEW", "AWAIT_PUBLICATION_APPROVAL"}:
        return None
    base_sha = state.get("base_sha")
    if not isinstance(base_sha, str) or not base_sha:
        return None
    try:
        head_sha = git(worktree, "rev-parse", "HEAD")
    except WatcherError:
        return None
    receipts = state.get("receipts")
    if not isinstance(receipts, dict):
        receipts = {}
    if head_sha not in commit_receipt_shas(receipts):
        return None
    summary = ""
    verification = receipts.get("verification")
    if isinstance(verification, dict) and isinstance(verification.get("value"), str):
        summary = verification["value"].strip()
    if not summary:
        try:
            summary = git(worktree, "log", "-1", "--format=%s")
        except WatcherError:
            summary = "Verified repair ledger result ready for review"
    return {
        "status": "ready-for-review",
        "summary": summary or "Verified repair ledger result ready for review",
        "run_id": str(run_id),
        "worktree_path": str(worktree_path),
        "branch": str(branch),
        "base_sha": base_sha,
        "head_sha": head_sha,
    }


def invalid_receipt_summary(output: str) -> str:
    cleaned = strip_ansi(output)
    candidates = [
        line.strip()
        for line in cleaned.splitlines()
        if "AUTOPILOT_RESULT" in line and "<assigned run ID>" not in line
    ]
    if not candidates:
        return "Orca worker returned no valid AUTOPILOT_RESULT receipt"
    line = candidates[-1]
    if line.startswith("AUTOPILOT_RESULT "):
        return (
            "invalid AUTOPILOT_RESULT receipt: missing required colon after the prefix"
        )
    if line.startswith("AUTOPILOT_RESULT:"):
        if not line.startswith("AUTOPILOT_RESULT: "):
            return (
                "invalid AUTOPILOT_RESULT receipt: expected the literal prefix "
                "`AUTOPILOT_RESULT: `"
            )
        try:
            json.loads(line.removeprefix("AUTOPILOT_RESULT: "))
        except json.JSONDecodeError:
            return "invalid AUTOPILOT_RESULT receipt: payload is invalid JSON"
    return (
        "invalid AUTOPILOT_RESULT receipt: expected one exact standalone receipt line"
    )


def verified_receipt(
    receipt: dict[str, Any] | None,
    repository: dict[str, Any],
    run: dict[str, Any],
    output: str = "",
    *,
    worker_mode: str = "standard",
) -> tuple[str, str, dict[str, Any]]:
    if receipt is None:
        return "failed", invalid_receipt_summary(output), {}
    status = (
        "ready-for-review"
        if receipt["status"] in {"succeeded", "ready-for-review"}
        else receipt["status"]
    )
    identity = {key: receipt.get(key) for key in ("run_id", "worktree_path", "branch")}
    expected = {key: run.get(key) for key in identity}
    if identity != expected:
        return (
            "needs-human",
            "receipt does not match the coordinator-assigned run, worktree, and branch",
            {},
        )
    fields = {"base_sha": receipt.get("base_sha"), "head_sha": receipt.get("head_sha")}
    if status == "ready-for-review":
        try:
            validate_attempt(
                repository["repo_path"],
                {**expected, **fields, "orca_worktree_id": run.get("orca_worktree_id")},
                require_repair_ledger=(worker_mode != "lite"),
                url=run.get("url"),
            )
        except WatcherError as exc:
            return "needs-human", f"unverified success receipt: {exc}", fields
    return status, receipt["summary"], fields if status == "ready-for-review" else {}


def prompt_for(run: dict[str, Any], config: dict[str, Any]) -> str:
    policy = config.get("policy", {})
    publication = policy.get("publication", "auto-merge")
    worker_mode = policy.get("worker_mode", "standard")
    commit_receipt = (
        "After each commit, get its SHA with `git rev-parse HEAD` and run "
        "`python <repair>/scripts/run_state.py receipt "
        f"--run-id {run['run_id']} --kind commit --key <sha> --value <sha>` "
        "with that SHA in both places. "
    )
    conflict_ctx = run.get("conflict_context")
    if isinstance(conflict_ctx, dict) and conflict_ctx.get("pr_url"):
        pr_url = str(conflict_ctx["pr_url"])
        head_branch = str(conflict_ctx.get("head_branch") or "")
        base_branch = str(conflict_ctx.get("base_branch") or "main")
        round_num = int(conflict_ctx.get("round") or 1)
        if worker_mode == "lite":
            return (
                "GitHub Issue Autopilot lite PR conflict-resolution mode for "
                f"{run['url']} "
                f"(attempt {run['attempt_number']}, conflict resolution round "
                f"{round_num}). "
                f"Use run ID {run['run_id']} and the current Orca-managed worktree "
                "and branch. "
                f"An existing PR ({pr_url}) on branch `{head_branch}` has merge "
                f"conflicts with `{base_branch}`. "
                "Do not re-implement the Issue from scratch, do not spawn a separate "
                "reviewer subagent, "
                "and do not run repair-ledger ceremonies. Instead: "
                "1) run `git fetch origin`; "
                "2) align your current isolated worktree branch with "
                f"`origin/{head_branch}` "
                "(for example `git reset --hard origin/"
                + head_branch
                + "`) and record that commit SHA as `base_sha`; "
                f"3) merge `origin/{base_branch}` into your current branch (`git "
                f"merge origin/{base_branch}`), "
                "resolve all merge conflicts preserving both Issue "
                f"#{run['issue_number']} and latest `{base_branch}` changes, "
                "and commit cleanly; "
                "4) run relevant tests to verify the resolved code. "
                f"The coordinator will push your verified commit to `{head_branch}` "
                f"to update {pr_url} and auto-merge once checks pass. "
                "Do not push, create a new PR, merge, close, comment, or relabel "
                "Issues yourself. "
                "Finish with exactly one single-line receipt using the literal "
                "prefix `AUTOPILOT_RESULT: `. "
                "Example (replace the placeholders):\n"
                "AUTOPILOT_RESULT: "
                '{"status":"needs-human","summary":"explain why","run_id":"<assigned '
                'run ID>",'
                '"worktree_path":"<absolute worktree path>","branch":"<assigned '
                'branch>"}\n'
                "Then send the Orca worker_done required by the injected dispatch. "
                "Success uses ready-for-review and includes "
                "summary, run_id, absolute worktree_path, branch, base_sha, and "
                "head_sha. Other statuses are needs-human, "
                "blocked, or failed."
            )
        return (
            f"Use $github-issue-repair {run['url']} in GitHub Issue Autopilot PR "
            "conflict-resolution mode "
            f"(attempt {run['attempt_number']}, conflict resolution round "
            f"{round_num}). "
            f"Use repair run ID {run['run_id']} and the current Orca-managed worktree "
            "and branch. "
            f"An existing PR ({pr_url}) on branch `{head_branch}` has merge conflicts "
            f"with `{base_branch}`. "
            f"Do not re-implement the Issue from scratch. Instead: "
            f"1) run `git fetch origin`; "
            "2) align your current isolated worktree branch with "
            f"`origin/{head_branch}` (for example `git reset --hard "
            f"origin/{head_branch}`) "
            f"and record that commit as your repair run `base_sha`; "
            f"3) merge `origin/{base_branch}` into your current branch (`git merge "
            f"origin/{base_branch}`), "
            "resolve all merge conflicts while preserving both the Issue "
            f"#{run['issue_number']} changes and the latest `{base_branch}` changes, "
            "and commit the conflict resolution cleanly; "
            f"{commit_receipt}"
            "4) run targeted and relevant broader tests plus an independent review "
            "of the resolved diff, "
            f"and transition the repair ledger to AWAIT_PUBLICATION_APPROVAL. "
            "Update the active Orca worktree comment at conflict-resolution and test "
            "checkpoints. "
            f"The coordinator will push your verified commit to `{head_branch}` to "
            f"update {pr_url} and auto-merge once checks pass. "
            "Do not push, create a new PR, merge, close, comment, or relabel Issues "
            "yourself. "
            "Finish with exactly one single-line receipt using the literal prefix "
            "`AUTOPILOT_RESULT: `. "
            "Example (replace the placeholders):\n"
            "AUTOPILOT_RESULT: "
            '{"status":"needs-human","summary":"explain why","run_id":"<assigned run '
            'ID>",'
            '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
            "Then send the Orca worker_done required by the injected dispatch. "
            "Success uses ready-for-review and includes "
            "summary, run_id, absolute worktree_path, branch, base_sha, and "
            "head_sha. Other statuses are needs-human, "
            "blocked, or failed."
        )
    if publication == "auto-merge":
        handoff_note = (
            "The coordinator will push your verified commit, open a PR, verify PR "
            "checks, and auto-merge "
            "once checks pass. Do not push, create a PR, merge, close, comment, or "
            "relabel Issues yourself. "
        )
    elif publication == "pr-only":
        handoff_note = (
            "The coordinator will push your verified commit and open a PR for review. "
            "Do not push, create a PR, merge, close, comment, or relabel Issues "
            "yourself. "
        )
    else:
        handoff_note = (
            "Never push, create a PR, merge, close, comment, label, release, or "
            "deploy. "
        )
    if worker_mode == "lite":
        return (
            f"GitHub Issue Autopilot lite single-session mode for {run['url']} "
            f"(attempt {run['attempt_number']}). "
            f"Use run ID {run['run_id']} and the current Orca-managed worktree and "
            "branch. "
            "The dispatcher verified this open Issue against its repository, current "
            "open state, author, and labels. "
            "Work directly in this single session: do not spawn an independent "
            "reviewer subagent and do not run "
            "repair-ledger ceremonies. This mode has no reviewed-commit receipt. "
            "Instead: "
            f"1) read the Issue with `gh issue view {run['url']}` and record the "
            "starting `git rev-parse HEAD` as `base_sha`; "
            "2) implement one bounded local change at risk no greater than "
            f"{policy.get('max_risk', 'medium')} in this isolated worktree; "
            "3) run relevant tests/checks and ensure the working tree is clean; "
            "4) commit only the isolated task changes cleanly and record the final "
            "`git rev-parse HEAD` as `head_sha`. "
            "Stop on ambiguity, unsafe work, dependency upgrades, migrations, "
            "security/auth/payment changes, "
            "public API changes, destructive operations, or a broad diff. "
            f"{handoff_note}"
            "Finish with exactly one single-line receipt using the literal prefix "
            "`AUTOPILOT_RESULT: `. "
            "Example (replace the placeholders):\n"
            "AUTOPILOT_RESULT: "
            '{"status":"needs-human","summary":"explain why","run_id":"<assigned run '
            'ID>",'
            '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
            "Then send the Orca worker_done required by the injected dispatch. "
            "Success uses ready-for-review and includes "
            "summary, run_id, absolute worktree_path, branch, base_sha, and "
            "head_sha. Other statuses are needs-human, "
            "blocked, or failed."
        )
    return (
        f"Use $github-issue-repair {run['url']} in GitHub Issue Autopilot mode for "
        "attempt "
        f"{run['attempt_number']}. Use repair run ID {run['run_id']} and the current "
        "Orca-managed worktree and branch. "
        "The dispatcher verified this open Issue against its repository, "
        "current open state, author, and labels. Implement one bounded local package "
        "at risk no greater than "
        f"{policy.get('max_risk', 'medium')} in the isolated Orca worktree and verify "
        "it independently. "
        "Update the active Orca worktree comment at investigation, implementation, "
        "and test checkpoints. "
        "Stop on ambiguity, unsafe work, expansion, dependency upgrades, migrations, "
        "security/auth/payment changes, "
        f"public API changes, destructive operations, or a broad diff. {handoff_note}"
        f"Commit only the isolated task changes. {commit_receipt}"
        "Finish with exactly one single-line receipt "
        "using the literal prefix `AUTOPILOT_RESULT: `. Example (replace the "
        "placeholders):\n"
        "AUTOPILOT_RESULT: "
        '{"status":"needs-human","summary":"explain why","run_id":"<assigned run ID>",'
        '"worktree_path":"<absolute worktree path>","branch":"<assigned branch>"}\n'
        "Then send the Orca worker_done required by the injected dispatch. Success "
        "uses ready-for-review and includes "
        "summary, run_id, absolute worktree_path, branch, base_sha, and head_sha. "
        "Other statuses are needs-human, "
        "blocked, or failed."
    )


def select_agent(issue: dict[str, Any], config: dict[str, Any]) -> str:
    labels = sorted(
        {
            item.get("name", "")
            for item in issue.get("labels", [])
            if isinstance(item, dict) and item.get("name", "").startswith("agent:")
        }
    )
    if len(labels) > 1:
        raise WatcherError(f"multiple agent labels conflict: {', '.join(labels)}")
    agent = labels[0].split(":", 1)[1] if labels else config["orca"]["default_agent"]
    if not agent or agent not in config["orca"]["allowed_agents"]:
        raise WatcherError(
            f"agent is not allowed for this repository: {agent or '<empty>'}"
        )
    return agent


def ensure_orca_run(config: dict[str, Any], ledger: Ledger) -> str:
    run_id = ledger.metadata("orca_run_id")
    if run_id:
        orca_call(config, "orchestration", "run-use", "--id", run_id)
        return run_id
    response = orca_call(
        config,
        "orchestration",
        "run-create",
        "--objective",
        "Supervise eligible GitHub Issue Autopilot repair worktrees",
    )
    run_id = nested_value(
        response, ("result", "run", "id"), ("result", "runId"), ("result", "id")
    )
    if not isinstance(run_id, str) or not run_id:
        raise WatcherError("Orca did not return an orchestration Run ID")
    ledger.set_metadata("orca_run_id", run_id)
    return run_id


PI_WORKFLOW_PREAMBLE = (
    "Before taking any task action, apply `/skill:dynamic-work-flow-guide` and "
    "use it to plan the work below. If that skill is unavailable, say so and "
    "continue without claiming it ran. Every instruction and constraint below "
    "still applies.\n\n"
)


def task_spec_for(
    run: dict[str, Any], config: dict[str, Any], agent: str | None
) -> str:
    prompt = prompt_for(run, config)
    return PI_WORKFLOW_PREAMBLE + prompt if agent == "pi" else prompt


def create_orca_task(
    config: dict[str, Any], run_id: str, run: dict[str, Any], agent: str | None
) -> str:
    response = orca_call(
        config,
        "orchestration",
        "task-create",
        "--run",
        run_id,
        "--task-title",
        f"#{run['issue_number']} {run['title']}",
        "--display-name",
        f"#{run['issue_number']} {run['title']}",
        "--spec",
        task_spec_for(run, config, agent),
    )
    task_id = nested_value(
        response, ("result", "task", "id"), ("result", "taskId"), ("result", "id")
    )
    if not isinstance(task_id, str) or not task_id:
        raise WatcherError("Orca did not return a Task ID")
    return task_id


def preferred_worktree_base_branch(repo: Path) -> str | None:
    branch_result = command(
        ["git", "-C", str(repo), "branch", "--show-current"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if branch_result.returncode != 0:
        return None
    branch = branch_result.stdout.strip()
    if not branch:
        return None
    upstream_result = command(
        [
            "git",
            "-C",
            str(repo),
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{u}",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if upstream_result.returncode != 0:
        return branch
    upstream = upstream_result.stdout.strip()
    if not upstream:
        return branch
    counts = command(
        [
            "git",
            "-C",
            str(repo),
            "rev-list",
            "--left-right",
            "--count",
            f"{upstream}...{branch}",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if counts.returncode != 0:
        return None
    parts = counts.stdout.strip().split()
    if len(parts) != 2:
        return None
    try:
        behind = int(parts[0])
        ahead = int(parts[1])
    except ValueError:
        return None
    return branch if ahead > 0 and behind == 0 else None


def create_blocked_worktree(
    config: dict[str, Any],
    repository: dict[str, Any],
    run: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    base_branch = preferred_worktree_base_branch(repository["repo_path"])
    extra = ("--base-branch", base_branch) if base_branch else ()
    response = orca_call(
        config,
        "worktree",
        "create",
        "--repo",
        f"path:{repository['repo_path']}",
        "--name",
        f"issue-{run['issue_number']}-attempt-{run['attempt_number']}",
        "--parent-worktree",
        f"path:{repository['repo_path']}",
        "--issue",
        str(run["issue_number"]),
        "--comment",
        f"Needs human: {summary}",
        "--setup",
        config["orca"]["setup"],
        *extra,
    )
    worktree = nested_value(response, ("result", "worktree"), ("result",))
    return worktree if isinstance(worktree, dict) else {}


def checked_worktree(
    worktree: dict[str, Any],
    style: PathStyle,
    expected_id: str | None = None,
) -> dict[str, Any]:
    identity = worktree.get("id") or worktree.get("worktreeId")
    path = worktree.get("path") or worktree.get("worktreePath")
    if not isinstance(identity, str) or not isinstance(path, str):
        raise OrcaEvidenceError("Orca worker receipt omitted worktree identity or path")
    try:
        parsed = WorktreeId.parse(identity)
    except ValueError as exc:
        raise OrcaEvidenceError("Orca returned an invalid worktree identity") from exc
    if not execution_path(path, style).is_absolute() or not same_path(
        parsed.path, path, style
    ):
        raise OrcaEvidenceError("Orca worktree identity and path do not match")
    if expected_id is not None:
        expected = WorktreeId.parse(expected_id)
        if parsed.repo_id != expected.repo_id or not same_path(
            parsed.path, expected.path, style
        ):
            raise OrcaEvidenceError("Orca showed a different worktree identity")
    return worktree


def local_worktree_from_id(worktree_id: str, style: PathStyle) -> dict[str, Any] | None:
    path = WorktreeId.parse(worktree_id).path
    if style != local_path_style() or not execution_path(path, style).is_absolute():
        return None
    candidate = Path(path)
    if not candidate.is_dir():
        return None
    try:
        branch = git(candidate, "branch", "--show-current")
    except WatcherError:
        return None
    return {"id": worktree_id, "path": path, "branch": branch} if branch else None


def resolve_worker_worktree(
    config: dict[str, Any], response: dict[str, Any]
) -> dict[str, Any] | None:
    worktree = nested_value(
        response,
        ("result", "worktree"),
        ("result", "worker", "worktree"),
        ("result", "placement", "worktree"),
    )
    style = orca_target(config).path_style
    if isinstance(worktree, dict):
        return checked_worktree(worktree, style)
    worktree_id = find_worktree_id(response)
    if not worktree_id:
        return None
    local = local_worktree_from_id(worktree_id, style)
    if local is not None:
        return local
    shown = orca_call(config, "worktree", "show", "--worktree", f"id:{worktree_id}")
    resolved = nested_value(shown, ("result", "worktree"), ("result",))
    return (
        checked_worktree(resolved, style, worktree_id)
        if isinstance(resolved, dict)
        else None
    )


def dispatch_one(
    config: dict[str, Any], ledger: Ledger, run_id: str, run: dict[str, Any]
) -> dict[str, Any]:
    attempt = run["attempt_number"]
    repository = next(
        (
            item
            for item in config["repositories"]
            if item["repository"] == run["repository"]
        ),
        None,
    )
    if repository is None:
        ledger.finish(
            run["node_id"], attempt, "blocked", summary="repository removed from policy"
        )
        return {"url": run["url"], "status": "blocked"}
    repair_run_id = str(uuid.uuid4())
    run["run_id"] = repair_run_id
    conflict_ctx = ledger.conflict_context_for_attempt(run["node_id"], attempt)
    if conflict_ctx is not None:
        run["conflict_context"] = conflict_ctx
    agent: str | None = None
    task_id: str | None = None
    dispatch_id: str | None = None
    dispatch_identity_verified = False
    stalled_dispatch_verified = False
    worker_started = False
    worktree: dict[str, Any] | None = None
    try:
        current = {item["id"]: item for item in list_issues(repository, github_login())}
        issue = current.get(run["node_id"])
        if issue is None:
            ledger.finish(
                run["node_id"],
                attempt,
                "blocked",
                summary="Issue is no longer open or eligible",
                run_id=repair_run_id,
            )
            return {"url": run["url"], "status": "blocked"}
        # A dependency merged outside Autopilot may not be in the local refs yet.
        if conflict_ctx is not None or run.get("depends_on"):
            command(
                ["git", "-C", str(repository["repo_path"]), "fetch", "origin"],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
        try:
            spec_agent: str | None = select_agent(issue, config)
        except WatcherError:
            spec_agent = None  # select_agent below re-raises once the task exists
        candidate_task_id = create_orca_task(config, run_id, run, spec_agent)
        ledger.ensure_orca_identity_available(
            run["node_id"], attempt, "orca_task_id", candidate_task_id
        )
        task_id = candidate_task_id
        agent = select_agent(issue, config)
        work_type = "pr-conflict" if conflict_ctx is not None else "issue-repair"
        overrides = config["orca"].get("work_type_launch", {}).get(work_type, {})
        # An override replaces the general setting as a whole, effort included.
        launch = overrides.get(agent) or config["orca"].get("agent_launch", {}).get(
            agent, {}
        )
        launch_args = []
        if model := launch.get("model"):
            launch_args.extend(("--model", model))
            if effort := launch.get("effort"):
                launch_args.extend(("--effort", effort))
        base_branch = preferred_worktree_base_branch(repository["repo_path"])
        base_args = ("--base-branch", base_branch) if base_branch else ()
        start_comment = (
            f"Resolving PR #{conflict_ctx.get('pr_number')} conflicts ({agent})"
            if conflict_ctx is not None
            else f"Starting {agent}"
        )
        response = orca_call(
            config,
            "orchestration",
            "worker-start",
            "--run",
            run_id,
            "--task",
            task_id,
            "--worktree",
            "new-child",
            "--repo",
            f"path:{repository['repo_path']}",
            *base_args,
            "--name",
            f"issue-{run['issue_number']}-attempt-{attempt}",
            "--display-name",
            f"#{run['issue_number']} {run['title']}",
            "--comment",
            start_comment,
            "--agent",
            agent,
            "--setup",
            config["orca"]["setup"],
            "--timeout-ms",
            "60000",
            *launch_args,
        )
        worker_started = True
        dispatch_id = nested_value(
            response,
            ("result", "dispatch", "id"),
            ("result", "dispatchId"),
            ("result", "worker", "dispatchId"),
        )
        if not isinstance(dispatch_id, str) or not dispatch_id:
            raise OrcaEvidenceError("Orca worker receipt omitted its Dispatch identity")
        ledger.ensure_orca_identity_available(
            run["node_id"], attempt, "orca_dispatch_id", dispatch_id
        )
        dispatch_identity_verified = True
        worktree = resolve_worker_worktree(config, response)
        if not isinstance(worktree, dict):
            raise OrcaEvidenceError("Orca worker receipt omitted its worktree identity")
        worktree_id = worktree.get("id") or worktree.get("worktreeId")
        worktree_path = worktree.get("path") or worktree.get("worktreePath")
        branch = str(worktree.get("branch", "")).removeprefix("refs/heads/")
        if not all(
            isinstance(value, str) and value
            for value in (worktree_id, worktree_path, branch)
        ):
            raise OrcaEvidenceError(
                "Orca worker receipt omitted worktree path or branch"
            )
        ledger.assign_orca(
            run["node_id"],
            attempt,
            run_id=repair_run_id,
            agent_id=agent,
            orca_task_id=task_id,
            orca_dispatch_id=dispatch_id,
            orca_worktree_id=worktree_id,
            worktree_path=worktree_path,
            branch=branch,
        )
        orca_call(
            config,
            "worktree",
            "set",
            "--worktree",
            f"id:{worktree_id}",
            "--issue",
            str(run["issue_number"]),
            "--workspace-status",
            "in-progress",
            "--comment",
            f"{agent}: investigating",
        )
        return {
            "url": run["url"],
            "attempt": attempt,
            "status": "running",
            "agent": agent,
            "orca_task_id": task_id,
            "orca_dispatch_id": dispatch_id,
            "orca_worktree_id": worktree_id,
        }
    except WatcherError as exc:
        summary = str(exc)
        residual_dispatch = (
            find_named_string(exc.response, {"dispatchId", "dispatch_id"})
            if isinstance(exc, OrcaCommandError)
            else None
        )
        stalled = (
            find_named_string(exc.response, {"lastError", "last_error"})
            if isinstance(exc, OrcaCommandError)
            else None
        ) == "agent_prompt_stalled"
        blocked = (
            find_worktree(exc.response) if isinstance(exc, OrcaCommandError) else {}
        )
        if worker_started:
            if worktree is not None:
                blocked = worktree
            if isinstance(dispatch_id, str) and dispatch_id:
                residual_dispatch = dispatch_id
        if dispatch_identity_verified and residual_dispatch is not None:
            try:
                orca_call(
                    config,
                    "orchestration",
                    "worker-stop",
                    "--dispatch",
                    residual_dispatch,
                )
            except WatcherError as stop_error:
                summary = (
                    f"{summary}; failed to fence the new Orca worker: {stop_error}"
                )
        if not blocked and isinstance(exc, OrcaCommandError):
            residual_worktree_id = find_worktree_id(exc.response)
            if residual_worktree_id:
                blocked = (
                    local_worktree_from_id(
                        residual_worktree_id,
                        orca_target(config).path_style,
                    )
                    or {}
                )
        if (
            stalled
            and residual_dispatch
            and blocked
            and task_id is not None
            and agent is not None
        ):
            worktree_id = blocked.get("id") or blocked.get("worktreeId")
            worktree_path = blocked.get("path") or blocked.get("worktreePath")
            branch = str(blocked.get("branch", "")).removeprefix("refs/heads/")
            if all(
                isinstance(value, str) and value
                for value in (worktree_id, worktree_path, branch)
            ):
                try:
                    ledger.ensure_orca_identity_available(
                        run["node_id"], attempt, "orca_dispatch_id", residual_dispatch
                    )
                    stalled_dispatch_verified = True
                    ledger.assign_orca(
                        run["node_id"],
                        attempt,
                        run_id=repair_run_id,
                        agent_id=agent,
                        orca_task_id=task_id,
                        orca_dispatch_id=residual_dispatch,
                        orca_worktree_id=worktree_id,
                        worktree_path=worktree_path,
                        branch=branch,
                    )
                except OrcaIdentityError as identity_error:
                    summary = str(identity_error)
                    if stalled_dispatch_verified:
                        try:
                            orca_call(
                                config,
                                "orchestration",
                                "worker-stop",
                                "--dispatch",
                                residual_dispatch,
                            )
                        except WatcherError as stop_error:
                            summary = (
                                f"{summary}; failed to fence the new Orca worker: "
                                f"{stop_error}"
                            )
                    failure_fields = {
                        "summary": summary,
                        "run_id": repair_run_id,
                        "orca_task_id": task_id,
                    }
                    if stalled_dispatch_verified:
                        failure_fields["orca_dispatch_id"] = residual_dispatch
                    ledger.finish(
                        run["node_id"],
                        attempt,
                        "needs-human",
                        validate_orca=True,
                        **failure_fields,
                    )
                    return {
                        "url": run["url"],
                        "attempt": attempt,
                        "status": "needs-human",
                        "summary": summary,
                    }
                return {
                    "url": run["url"],
                    "attempt": attempt,
                    "status": "running",
                    "agent": agent,
                    "orca_task_id": task_id,
                    "orca_dispatch_id": residual_dispatch,
                    "orca_worktree_id": worktree_id,
                    "warning": (
                        "Orca readiness timed out after the Agent received its prompt"
                    ),
                }
        if (
            not blocked
            and not worker_started
            and not isinstance(exc, OrcaIdentityError)
        ):
            try:
                blocked = create_blocked_worktree(config, repository, run, summary)
            except WatcherError:
                blocked = {}
        worktree_id = blocked.get("id") or blocked.get("worktreeId")
        fields = {"summary": summary, "run_id": repair_run_id}
        if isinstance(task_id, str):
            fields["orca_task_id"] = task_id
        dispatch_safe = dispatch_identity_verified
        if residual_dispatch and not dispatch_safe:
            try:
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "orca_dispatch_id", residual_dispatch
                )
                dispatch_safe = True
            except OrcaIdentityError as identity_error:
                summary = str(identity_error)
                fields["summary"] = summary
                blocked = {}
                worktree_id = None
        if residual_dispatch and dispatch_safe:
            fields["orca_dispatch_id"] = residual_dispatch
        if isinstance(worktree_id, str):
            worktree_path = blocked.get("path") or blocked.get("worktreePath")
            try:
                if not isinstance(worktree_path, str) or not worktree_path:
                    raise OrcaIdentityError("Orca worktree_path is missing")
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "orca_worktree_id", worktree_id
                )
                ledger.ensure_orca_identity_available(
                    run["node_id"], attempt, "worktree_path", worktree_path
                )
                fields["orca_worktree_id"] = worktree_id
                fields["worktree_path"] = worktree_path
                fields["branch"] = str(blocked.get("branch", "")).removeprefix(
                    "refs/heads/"
                )
            except OrcaIdentityError as identity_error:
                summary = str(identity_error)
                fields["summary"] = summary
        ledger.finish(
            run["node_id"], attempt, "needs-human", validate_orca=True, **fields
        )
        return {
            "url": run["url"],
            "attempt": attempt,
            "status": "needs-human",
            "summary": summary,
            "orca_worktree_id": worktree_id,
        }


def worker_state(value: dict[str, Any]) -> str:
    states = set(
        named_values(
            value, {"outcome", "status", "state", "taskStatus", "dispatchStatus"}
        )
    )
    if states.intersection({"failed", "stopped", "blocked", "cancelled"}):
        return "failed"
    if states.intersection({"succeeded", "completed", "settled"}):
        return "completed"
    return "running"


def worker_activity(show: dict[str, Any]) -> str | None:
    """What the agent in a worker's terminal is doing, or None when Orca cannot say."""
    value = nested_value(
        show, ("result", "activity"), ("result", "projection", "stage", "activity")
    )
    if not isinstance(value, str) or value == "unknown":
        return None
    return "idle" if value == "done" else value


def worker_exited(show: dict[str, Any]) -> bool:
    value = nested_value(
        show,
        ("result", "projection", "liveness", "verdict"),
        ("result", "liveness"),
    )
    return isinstance(value, str) and value.startswith("exited")


def worker_waiting(show: dict[str, Any]) -> bool | None:
    """Whether an unsettled worker waits for a human; None when Orca cannot say."""
    if worker_exited(show):
        return False
    wait = nested_value(
        show, ("result", "waitingOnHuman"), ("result", "observation", "agentWait")
    )
    attention = nested_value(
        show,
        ("result", "attention"),
        ("result", "projection", "attention", "categories"),
    )
    activity = worker_activity(show)
    if (
        (wait and wait != "unknown")
        or (
            isinstance(attention, list)
            and {"input", "approval", "guidance"}.intersection(attention)
        )
        # Idle without worker_done: the agent ended its turn on a question.
        or activity in {"idle", "waiting", "blocked", "permission"}
    ):
        return True
    return None if activity is None or wait == "unknown" else False


def busy_terminal(attempt: dict[str, Any], orca_cli: str) -> str | None:
    dispatch_id = attempt.get("orca_dispatch_id")
    if not dispatch_id:
        return None
    try:
        show = orca_call(
            {"orca": {"cli": orca_cli}},
            "orchestration",
            "worker-show",
            "--dispatch",
            dispatch_id,
        )
    except OrcaCommandError as exc:
        if nested_value(exc.response, ("error", "code")) != "not_found":
            raise
        return None
    if worker_exited(show) or worker_activity(show) in {None, "idle"}:
        return None
    return find_named_string(show, {"terminal", "agentTerminalHandle"}) or dispatch_id


def release_idle_worker(config: dict[str, Any], dispatch_id: str) -> None:
    """Close a finished worker's terminal unless someone started a new turn in it."""
    try:
        show = orca_call(
            config, "orchestration", "worker-show", "--dispatch", dispatch_id
        )
    except WatcherError:
        return
    if worker_exited(show) or worker_activity(show) == "idle":
        orca_call(config, "orchestration", "worker-release", "--dispatch", dispatch_id)


def valid_pre_merge_timeout(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def run_pre_merge_commands(
    worktree: Path | None,
    commands: list[str],
    *,
    pre_merge: Mapping[str, Any] | None = None,
) -> str | None:
    if not commands:
        return None
    if pre_merge is None or pre_merge.get("allow_same_user_credentials") is not True:
        return "blocked: pre_merge_disabled"
    timeout = pre_merge.get("timeout_seconds")
    if not isinstance(timeout, int) or not valid_pre_merge_timeout(timeout):
        return "blocked: pre_merge.timeout_seconds must be a positive integer"
    if worktree is None or not worktree.is_dir():
        return "blocked: pre-merge worktree is unavailable"
    for cmd in commands:
        try:
            result = command(
                orca_platform.shell_argv(cmd), cwd=worktree, timeout=timeout
            )
        except WatcherError as exc:
            return f"pre-merge verification failed (`{cmd}`): {exc}"
        if result.returncode != 0:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"exit code {result.returncode}"
            )
            return f"pre-merge verification failed (`{cmd}`): {detail[:240]}"
    return None


def repo_pr_url(slug: str, url: str) -> None:
    pattern = rf"https://github\.com/{re.escape(slug)}/pull/[0-9]+"
    # The slug is escaped and the rest of the pattern is fixed.
    # pi-lens-ignore: python-unsafe-regex
    if not re.fullmatch(pattern, url, re.I):
        raise WatcherError(f"PR URL does not belong to {slug}")


def find_existing_open_pr(repository: str, branch: str) -> dict[str, Any] | None:
    result = command(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url,isCrossRepository",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "failed to check existing open PRs")
    try:
        items = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise WatcherError("gh pr list returned invalid JSON") from exc
    if isinstance(items, list):
        for item in items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("url"), str)
                and isinstance(item.get("number"), int)
                and item.get("isCrossRepository") is not True
            ):
                repo_pr_url(repository, item["url"])
                return {"pr_number": item["number"], "pr_url": item["url"]}
    return None


def verify_publication_issue(
    repository: dict[str, Any], attempt: dict[str, Any]
) -> None:
    slug = repository["repository"]
    result = command(
        [
            "gh",
            "issue",
            "view",
            str(attempt["issue_number"]),
            "--repo",
            slug,
            "--json",
            "id,state,labels,updatedAt",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or "failed to recheck Issue")
    try:
        issue = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("Issue recheck returned invalid JSON") from exc
    if not isinstance(issue, dict) or issue.get("state") != "OPEN":
        raise WatcherError("Issue is no longer open")
    if attempt.get("node_id") and issue.get("id") != attempt["node_id"]:
        raise WatcherError("Issue identity changed before publication")
    labels = issue.get("labels")
    actual = (
        {
            item["name"]
            for item in labels
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        if isinstance(labels, list)
        else set()
    )
    required = repository.get("labels", [])
    if not required or not set(required).issubset(actual):
        raise WatcherError("Issue no longer has the required labels")
    updated_at = attempt.get("issue_updated_at")
    if not updated_at or issue.get("updatedAt") != updated_at:
        raise WatcherError("Issue changed since it was approved for this attempt")


def verify_publication_remote(worktree: Path, slug: str, *, push: bool) -> None:
    args = ["remote", "get-url", "--all"]
    if push:
        args.append("--push")
    urls = git(worktree, *args, "origin").splitlines()
    allowed = {
        f"{prefix}{slug.lower()}{suffix}"
        for prefix in (
            "https://github.com/",
            "git@github.com:",
            "ssh://git@github.com/",
        )
        for suffix in ("", ".git")
    }
    if len(urls) != 1 or urls[0].lower() not in allowed:
        direction = "push" if push else "fetch"
        raise WatcherError(f"origin {direction} URL does not match {slug}")


def publication_head(attempt: dict[str, Any]) -> str:
    head = attempt.get("head_sha")
    if not isinstance(head, str) or not COMMIT_SHA.fullmatch(head):
        raise WatcherError("verified publication head SHA is missing or invalid")
    return head


def push_verified_head(
    worktree: Path, slug: str, branch: str, head: str, *, previous: str | None = None
) -> None:
    verify_publication_remote(worktree, slug, push=True)
    ref = f"refs/heads/{branch}"
    args = ["push", "--no-follow-tags", "--recurse-submodules=no"]
    if previous is not None:
        args.append(f"--force-with-lease={ref}:{previous}")
    result = command(
        ["git", "-C", str(worktree), *args, "origin", f"{head}:{ref}"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(
            result.stderr.strip()
            or result.stdout.strip()
            or f"git push failed for {branch}"
        )


def publish_attempt_pr(
    config: dict[str, Any],
    repository: dict[str, Any],
    attempt: dict[str, Any],
    summary: str,
) -> dict[str, Any]:
    worktree = Path(str(attempt["worktree_path"]))
    branch = str(attempt["branch"])
    slug = str(repository["repository"])
    head = publication_head(attempt)
    repository_metadata(repository)
    verify_publication_issue(repository, attempt)
    push_verified_head(worktree, slug, branch, head)
    existing = find_existing_open_pr(slug, branch)
    if existing is not None:
        return existing
    issue_num = attempt["issue_number"]
    title = f"{attempt.get('title') or f'Fix issue #{issue_num}'} (#{issue_num})"
    body = (
        f"Closes #{issue_num}\n\n"
        f"## Automated Repair Summary\n\n"
        f"{summary}\n\n"
        f"- Issue: {attempt['url']}\n"
        f"- Attempt: {attempt['attempt_number']}\n"
        f"- Branch: `{branch}`\n"
        f"- Base SHA: `{attempt.get('base_sha') or ''}`\n"
        f"- Head SHA: `{attempt.get('head_sha') or ''}`\n"
    )
    created = command(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            slug,
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if created.returncode:
        existing = find_existing_open_pr(slug, branch)
        if existing is not None:
            return existing
        raise WatcherError(
            created.stderr.strip() or created.stdout.strip() or "gh pr create failed"
        )
    existing = find_existing_open_pr(slug, branch)
    if existing is not None:
        return existing
    pr_url = next(
        (
            line.strip()
            for line in reversed(created.stdout.splitlines())
            if line.strip().startswith("https://github.com/")
        ),
        "",
    )
    if not pr_url:
        raise WatcherError("gh pr create did not return a PR URL")
    repo_pr_url(slug, pr_url)
    pr_view = github_pr_view(pr_url)
    return {"pr_number": pr_view["number"], "pr_url": pr_url}


def github_pr_view(pr_url: str) -> dict[str, Any]:
    result = command(
        [
            "gh",
            "pr",
            "view",
            pr_url,
            "--json",
            "number,url,state,mergeable,mergeStateStatus,headRefOid,"
            "baseRefName,headRefName,isCrossRepository",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise WatcherError(result.stderr.strip() or f"gh pr view failed for {pr_url}")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("gh pr view returned invalid JSON") from exc
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("state"), str)
        or not isinstance(value.get("number"), int)
    ):
        raise WatcherError("gh pr view returned an unexpected payload")
    return value


def try_clean_merge_pr_conflict(
    worktree: Path,
    head_branch: str,
    base_branch: str,
    pre_merge_commands: list[str],
    *,
    repository: dict[str, Any],
    attempt: dict[str, Any],
    pre_merge: Mapping[str, Any] | None = None,
) -> str | None:
    """Update the verified PR branch with a deterministic, checked base merge."""
    if not head_branch or not base_branch or not worktree.is_dir():
        return None
    slug = repository["repository"]
    old_head = publication_head(attempt)
    try:
        if (
            git(worktree, "status", "--porcelain")
            or git(worktree, "rev-parse", "HEAD") != old_head
        ):
            return None
        repository_metadata(repository)
        fetch_publication_base(worktree, slug, base_branch)
    except WatcherError:
        return None
    merge = command(
        ["git", "-C", str(worktree), "merge", "--no-edit", "FETCH_HEAD"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if merge.returncode != 0:
        command(
            ["git", "-C", str(worktree), "merge", "--abort"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        return None
    try:
        head = git(worktree, "rev-parse", "HEAD")
        failure = run_pre_merge_commands(
            worktree, pre_merge_commands, pre_merge=pre_merge
        )
        if failure is not None:
            raise WatcherError(failure)
        if git(worktree, "rev-parse", "HEAD") != head:
            raise WatcherError("worktree head changed during pre-merge checks")
        verify_publication_issue(repository, attempt)
        push_verified_head(worktree, slug, head_branch, head, previous=old_head)
    except WatcherError:
        command(
            ["git", "-C", str(worktree), "reset", "--hard", old_head],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        return None
    return head


def fetch_publication_base(worktree: Path, slug: str, branch: str) -> None:
    verify_publication_remote(worktree, slug, push=False)
    git(
        worktree,
        "fetch",
        "--no-tags",
        "--recurse-submodules=no",
        "origin",
        f"refs/heads/{branch}",
    )


def publish_conflict_resolution_pr(
    config: dict[str, Any],
    repository: dict[str, Any],
    attempt: dict[str, Any],
    conflict_ctx: dict[str, Any],
) -> dict[str, Any]:
    worktree = Path(str(attempt["worktree_path"]))
    head_branch = str(conflict_ctx.get("head_branch") or "")
    base_branch = str(conflict_ctx.get("base_branch") or "main")
    pr_url = str(conflict_ctx.get("pr_url") or "")
    pr_number = conflict_ctx.get("pr_number")
    if not head_branch or not pr_url:
        raise WatcherError("conflict resolution context is missing PR branch or URL")
    slug = repository["repository"]
    repo_pr_url(slug, pr_url)
    head = publication_head(attempt)
    previous_head = publication_head(conflict_ctx)
    repository_metadata(repository)
    fetch_publication_base(worktree, slug, base_branch)
    ancestor = command(
        ["git", "-C", str(worktree), "merge-base", "--is-ancestor", "FETCH_HEAD", head],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if ancestor.returncode != 0:
        raise WatcherError(
            f"conflict resolution commit does not incorporate origin/{base_branch}"
        )
    verify_publication_issue(repository, attempt)
    push_verified_head(worktree, slug, head_branch, head, previous=previous_head)
    if not isinstance(pr_number, int):
        pr_view = github_pr_view(pr_url)
        pr_number = pr_view["number"]
    return {"pr_number": pr_number, "pr_url": pr_url}


def evaluate_pr_checks(slug: str, head: str, required: list[str]) -> tuple[str, str]:
    if not required:
        return "pending", "configure policy.required_checks"
    states: dict[str, set[str]] = {name: set() for name in required}
    for endpoint, key in (("check-runs", "check_runs"), ("status", "statuses")):
        try:
            result = command(
                [
                    "gh",
                    "api",
                    f"repos/{slug}/commits/{head}/{endpoint}",
                    "--paginate",
                    "--slurp",
                ],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
            pages = json.loads(result.stdout) if not result.returncode else None
        except (WatcherError, json.JSONDecodeError):
            pages = None
        if isinstance(pages, dict):
            pages = [pages]
        if (
            not isinstance(pages, list)
            or not pages
            or any(
                not isinstance(page, dict) or not isinstance(page.get(key), list)
                for page in pages
            )
        ):
            return "pending", f"could not verify {endpoint} for the recorded head"
        for page in pages:
            for item in page[key]:
                if not isinstance(item, dict):
                    continue
                if endpoint == "status":
                    name = item.get("context")
                    state = item.get("state")
                else:
                    name = item.get("name")
                    state = (
                        item.get("conclusion")
                        if item.get("status") == "completed"
                        else None
                    )
                if isinstance(name, str) and name in states:
                    states[name].add(state.upper() if isinstance(state, str) else "")
    failed = [name for name, seen in states.items() if seen & CI_FAILURE_CONCLUSIONS]
    if failed:
        return "failed", f"CI checks failed: {', '.join(failed[:5])}"
    pending = [name for name, seen in states.items() if seen != {"SUCCESS"}]
    if pending:
        return "pending", f"waiting for CI checks: {', '.join(pending[:5])}"
    return "passed", f"all {len(states)} required CI check(s) passed"


def merge_github_pr(pr_url: str, method: str, head_sha: str) -> None:
    if not head_sha:
        raise WatcherError("PR head SHA is unknown; refusing to merge an unpinned head")
    flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}[method]
    # Pin the merge to the head CI was evaluated on, so a later push cannot slip in.
    result = command(
        [
            "gh",
            "pr",
            "merge",
            pr_url,
            flag,
            "--delete-branch",
            "--match-head-commit",
            head_sha,
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    confirmed = github_pr_view(pr_url)
    if result.returncode and (
        confirmed.get("state") != "MERGED" or confirmed.get("headRefOid") != head_sha
    ):
        raise WatcherError(
            result.stderr.strip() or result.stdout.strip() or "gh pr merge failed"
        )
    if confirmed.get("state") != "MERGED" or confirmed.get("headRefOid") != head_sha:
        raise WatcherError("PR merge could not be confirmed for the verified SHA")


def _git_operation_in_progress(repo: Path) -> bool:
    for marker in (
        "MERGE_HEAD",
        "REBASE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-merge",
        "rebase-apply",
    ):
        resolved = command(
            ["git", "-C", str(repo), "rev-parse", "--git-path", marker],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if resolved.returncode != 0:
            continue
        raw = resolved.stdout.strip()
        if not raw:
            continue
        marker_path = Path(raw)
        if not marker_path.is_absolute():
            marker_path = (repo / marker_path).resolve()
        if marker_path.exists():
            return True
    return False


def _resolve_local_base_branch(
    repo: Path, base_branch: str | None = None
) -> str | None:
    if isinstance(base_branch, str) and base_branch.strip():
        return base_branch.strip().removeprefix("refs/heads/")
    remote_head = command(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if remote_head.returncode == 0:
        ref = remote_head.stdout.strip()
        if ref.startswith("origin/") and len(ref) > len("origin/"):
            return ref.removeprefix("origin/")
    current = command(
        ["git", "-C", str(repo), "branch", "--show-current"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if current.returncode == 0:
        branch = current.stdout.strip()
        if branch:
            return branch
    return None


def _extract_merge_tree_conflicts(output: str) -> list[str]:
    conflicts: list[str] = []
    for line in output.splitlines():
        match = re.search(r"CONFLICT \([^)]*\):.*?\bin\s+(.+)$", line.strip())
        if match:
            path = match.group(1).strip()
            if path and path not in conflicts:
                conflicts.append(path)
    return conflicts


def active_local_dev_lock(
    repo: Path,
    *,
    at: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Return active local direct-dev lock metadata if present and not expired."""
    try:
        lock_path = git_common_dir(repo) / LOCAL_DEV_LOCK_FILENAME
    except WatcherError:
        return None
    if not lock_path.is_file():
        return None
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    current = at or now()
    started_raw = payload.get("started_at")
    if isinstance(started_raw, str) and started_raw.strip():
        try:
            started_dt = parse_time(started_raw)
            if (current - started_dt).total_seconds() > LOCAL_DEV_LOCK_TTL_SECONDS:
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return None
        except ValueError:
            pass
    return payload


def local_main_busy_reason(
    repo: Path,
    base_branch: str | None = None,
    *,
    at: dt.datetime | None = None,
) -> str | None:
    """Return a human-readable reason to defer auto-merge when local base branch is
    actively edited."""
    if not repo.is_dir():
        return None
    lock = active_local_dev_lock(repo, at=at)
    if lock is not None:
        title = str(lock.get("title") or "").strip()
        return (
            f"active local direct-dev session ({title[:60]})"
            if title
            else "active local direct-dev session"
        )
    branch = _resolve_local_base_branch(repo, base_branch)
    if not branch:
        return None
    current_res = command(
        ["git", "-C", str(repo), "branch", "--show-current"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    current_branch = current_res.stdout.strip() if current_res.returncode == 0 else ""
    if current_branch != branch:
        return None
    dirty = command(
        ["git", "-C", str(repo), "status", "--porcelain"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if dirty.returncode == 0 and (
        dirty.stdout.strip() or _git_operation_in_progress(repo)
    ):
        return f"local {branch} working tree has uncommitted changes"
    remote_ref = f"refs/remotes/origin/{branch}"
    local_ref = f"refs/heads/{branch}"
    counts = command(
        [
            "git",
            "-C",
            str(repo),
            "rev-list",
            "--left-right",
            "--count",
            f"{local_ref}...{remote_ref}",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if counts.returncode == 0:
        parts = counts.stdout.strip().split()
        if len(parts) == 2:
            try:
                ahead = int(parts[0])
                if ahead > 0:
                    return f"local {branch} has {ahead} unpushed commit(s)"
            except ValueError:
                pass
    return None


def sync_local_base_branch(
    repo: Path,
    base_branch: str | None = None,
    *,
    fetch: bool = True,
) -> dict[str, Any]:
    """Deterministically sync local base_branch with origin/<base_branch>.

    Fast-forwards when local is strictly behind, and automatically rebases
    diverged local commits when the working tree is clean and a read-only
    merge-tree preflight proves there are zero conflicts. Never uses AI, never
    force-resets, never overwrites uncommitted changes, and never leaves a
    conflicted rebase in progress.
    """
    if not repo.is_dir():
        return {"status": "skipped", "reason": "repository path not found"}
    if active_local_dev_lock(repo) is not None:
        return {
            "status": "local-dev-skipped",
            "reason": "active local direct-dev session",
        }
    if fetch:
        fetched = command(
            ["git", "-C", str(repo), "fetch", "origin"], timeout=COMMAND_TIMEOUT_SECONDS
        )
        if fetched.returncode != 0:
            return {
                "status": "fetch-failed",
                "reason": fetched.stderr.strip()
                or fetched.stdout.strip()
                or "git fetch origin failed",
            }
    branch = _resolve_local_base_branch(repo, base_branch)
    if not branch:
        return {"status": "skipped", "reason": "unknown base branch"}
    remote_ref = f"refs/remotes/origin/{branch}"
    local_ref = f"refs/heads/{branch}"
    if (
        command(
            ["git", "-C", str(repo), "rev-parse", "--verify", remote_ref],
            timeout=COMMAND_TIMEOUT_SECONDS,
        ).returncode
        != 0
    ):
        return {
            "status": "skipped",
            "branch": branch,
            "reason": f"origin/{branch} not found",
        }
    if (
        command(
            ["git", "-C", str(repo), "rev-parse", "--verify", local_ref],
            timeout=COMMAND_TIMEOUT_SECONDS,
        ).returncode
        != 0
    ):
        return {
            "status": "skipped",
            "branch": branch,
            "reason": f"local branch {branch} not found",
        }
    counts = command(
        [
            "git",
            "-C",
            str(repo),
            "rev-list",
            "--left-right",
            "--count",
            f"{local_ref}...{remote_ref}",
        ],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if counts.returncode != 0:
        return {
            "status": "skipped",
            "branch": branch,
            "reason": "failed to compare local and remote refs",
        }
    parts = counts.stdout.strip().split()
    if len(parts) != 2:
        return {
            "status": "skipped",
            "branch": branch,
            "reason": "unexpected rev-list output",
        }
    try:
        ahead, behind = int(parts[0]), int(parts[1])
    except ValueError:
        return {
            "status": "skipped",
            "branch": branch,
            "reason": "non-integer rev-list counts",
        }
    if behind == 0:
        return {"status": "up-to-date", "branch": branch, "ahead": ahead, "behind": 0}
    current_result = command(
        ["git", "-C", str(repo), "branch", "--show-current"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    current_branch = (
        current_result.stdout.strip() if current_result.returncode == 0 else ""
    )
    if ahead > 0:
        if current_branch != branch:
            return {
                "status": "diverged",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "conflict": False,
                "reason": (
                    f"local {branch} has {ahead} unpushed commit(s) and is {behind} "
                    f"behind origin/{branch} while {current_branch or 'detached HEAD'}"
                    " is checked out"
                ),
            }
        dirty = command(
            ["git", "-C", str(repo), "status", "--porcelain"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if (
            dirty.returncode != 0
            or dirty.stdout.strip()
            or _git_operation_in_progress(repo)
        ):
            return {
                "status": "dirty-skipped",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "reason": (
                    "working tree has uncommitted changes or an in-progress git "
                    "operation"
                ),
            }
        preflight = command(
            ["git", "-C", str(repo), "merge-tree", "--write-tree", "HEAD", remote_ref],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if preflight.returncode != 0:
            conflict_files = _extract_merge_tree_conflicts(
                f"{preflight.stdout}\n{preflight.stderr}"
            )
            return {
                "status": "diverged",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "conflict": True,
                "conflict_files": conflict_files,
                "reason": (
                    f"local {branch} has {ahead} unpushed commit(s) that conflict "
                    f"with origin/{branch}"
                ),
            }
        rebased = command(
            ["git", "-C", str(repo), "rebase", remote_ref],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if rebased.returncode == 0:
            return {
                "status": "synced",
                "branch": branch,
                "ahead": ahead,
                "behind": behind,
                "mode": "auto-rebase",
            }
        command(
            ["git", "-C", str(repo), "rebase", "--abort"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        return {
            "status": "diverged",
            "branch": branch,
            "ahead": ahead,
            "behind": behind,
            "conflict": True,
            "reason": rebased.stderr.strip()
            or rebased.stdout.strip()
            or "auto-rebase aborted due to conflict",
        }
    if current_branch == branch:
        dirty = command(
            ["git", "-C", str(repo), "status", "--porcelain"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if (
            dirty.returncode != 0
            or dirty.stdout.strip()
            or _git_operation_in_progress(repo)
        ):
            return {
                "status": "dirty-skipped",
                "branch": branch,
                "behind": behind,
                "reason": (
                    "working tree has uncommitted changes or an in-progress git "
                    "operation"
                ),
            }
        merged = command(
            ["git", "-C", str(repo), "merge", "--ff-only", remote_ref],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        if merged.returncode == 0:
            return {
                "status": "synced",
                "branch": branch,
                "behind": behind,
                "mode": "ff-merge",
            }
        return {
            "status": "failed",
            "branch": branch,
            "behind": behind,
            "reason": merged.stderr.strip()
            or merged.stdout.strip()
            or "git merge --ff-only failed",
        }
    updated_ref = command(
        ["git", "-C", str(repo), "branch", "-f", branch, remote_ref],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if updated_ref.returncode == 0:
        return {
            "status": "synced",
            "branch": branch,
            "behind": behind,
            "mode": "ref-ff",
        }
    return {
        "status": "skipped",
        "branch": branch,
        "behind": behind,
        "reason": updated_ref.stderr.strip()
        or updated_ref.stdout.strip()
        or f"cannot update {branch}",
    }


def reconcile_pull_requests(
    config: dict[str, Any],
    ledger: Ledger,
    at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    policy = config.get("policy", {})
    publication = policy.get("publication", "auto-merge")
    merge_method = policy.get("merge_method", "squash")
    require_ci = bool(policy.get("require_ci", True))
    required_checks = policy.get("required_checks", [])
    sync_local_branch = bool(policy.get("sync_local_branch", True))
    pre_merge_commands = list(policy.get("pre_merge_commands", []))
    orca_cli = config.get("orca", {}).get("cli")
    current = at or now()
    updated: list[dict[str, Any]] = []
    synced_repos: set[Path] = set()
    for attempt in ledger.open_pr_attempts():
        pr_url = attempt.get("pr_url")
        if not pr_url:
            continue
        repository = next(
            (
                item
                for item in config["repositories"]
                if item["repository"] == attempt["repository"]
            ),
            None,
        )
        if repository is None:
            continue
        try:
            repo_pr_url(repository["repository"], pr_url)
            pr = github_pr_view(pr_url)
        except WatcherError:
            continue
        pr_state = str(pr.get("state", "")).upper()
        head: str | None = None
        if pr_state == "MERGED" or (pr_state == "OPEN" and publication == "auto-merge"):
            try:
                head = publication_head(attempt)
                if pr.get("headRefOid") != head or pr.get("isCrossRepository") is True:
                    raise WatcherError("PR head disagrees with verified repo and SHA")
            except WatcherError as exc:
                summary = f"automatic PR merge refused ({pr_url}): {exc}"
                ledger.finish(
                    attempt["node_id"],
                    attempt["attempt_number"],
                    "needs-human",
                    summary=summary,
                )
                updated.append(
                    {
                        "url": attempt["url"],
                        "status": "needs-human",
                        "pr_url": pr_url,
                        "summary": summary,
                    }
                )
                continue
        if pr_state == "MERGED":
            try:
                close_github_issue(attempt["url"])
            except WatcherError:
                pass
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                "merged",
                summary=f"PR merged: {pr_url}",
                merged_at=iso(current),
            )
            try:
                cleanup_attempt(
                    repository["repo_path"], attempt, force=True, orca_cli=orca_cli
                )
            except WatcherError:
                pass
            base_branch = str(pr.get("baseRefName") or "").strip() or None
            if sync_local_branch:
                local_sync = sync_local_base_branch(
                    repository["repo_path"], base_branch, fetch=True
                )
                synced_repos.add(Path(repository["repo_path"]))
            else:
                command(
                    ["git", "-C", str(repository["repo_path"]), "fetch", "origin"],
                    timeout=COMMAND_TIMEOUT_SECONDS,
                )
                local_sync = {"status": "disabled"}
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "merged",
                    "pr_url": pr_url,
                    "local_sync": local_sync,
                }
            )
            continue
        if pr_state == "CLOSED":
            summary = f"PR was closed without merging: {pr_url}"
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                "needs-human",
                summary=summary,
            )
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(
                        config,
                        "worktree",
                        "set",
                        "--worktree",
                        f"id:{attempt['orca_worktree_id']}",
                        "--workspace-status",
                        "in-review",
                        "--comment",
                        f"needs-human: {summary[:180]}",
                    )
                except WatcherError:
                    pass
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "needs-human",
                    "pr_url": pr_url,
                    "summary": summary,
                }
            )
            continue
        if pr_state != "OPEN" or publication != "auto-merge" or head is None:
            continue
        mergeable = str(pr.get("mergeable") or "").upper()
        merge_status = str(pr.get("mergeStateStatus") or "").upper()
        if mergeable == "CONFLICTING" or merge_status == "DIRTY":
            max_conflicts = int(policy.get("max_conflict_resolutions", 2))
            conflict_count = ledger.conflict_resolution_count(attempt["node_id"])
            base_branch = str(pr.get("baseRefName") or "main")
            head_branch = str(pr.get("headRefName") or attempt.get("branch") or "")
            if max_conflicts > 0 and conflict_count < max_conflicts and head_branch:
                worktree_value = attempt.get("worktree_path")
                clean_head = (
                    try_clean_merge_pr_conflict(
                        Path(str(worktree_value)),
                        head_branch,
                        base_branch,
                        pre_merge_commands,
                        repository=repository,
                        attempt=attempt,
                        pre_merge=config.get("pre_merge"),
                    )
                    if isinstance(worktree_value, str) and worktree_value
                    else None
                )
                if clean_head:
                    summary = (
                        f"PR cleanly merged origin/{base_branch} and pushed update "
                        f"({pr_url})"
                    )
                    ledger._update(
                        attempt["node_id"],
                        attempt["attempt_number"],
                        "pr-open",
                        {"head_sha": clean_head, "summary": summary},
                        "pr_conflict_auto_merged",
                    )
                    updated.append(
                        {
                            "url": attempt["url"],
                            "status": "pr-open",
                            "pr_url": pr_url,
                            "summary": summary,
                        }
                    )
                    continue
                round_number = conflict_count + 1
                summary = (
                    f"PR has merge conflicts against {base_branch} ({pr_url}); "
                    "queued automatic conflict resolution "
                    f"({round_number}/{max_conflicts})"
                )
                ledger.requeue_pr_conflict(
                    attempt["node_id"],
                    int(attempt["attempt_number"]),
                    attempt.get("pr_number") or pr.get("number"),
                    pr_url,
                    head_branch,
                    base_branch,
                    head,
                    summary,
                    round_number,
                )
                if attempt.get("orca_worktree_id"):
                    try:
                        orca_call(
                            config,
                            "worktree",
                            "set",
                            "--worktree",
                            f"id:{attempt['orca_worktree_id']}",
                            "--workspace-status",
                            "in-review",
                            "--comment",
                            f"conflict-requeued: {summary[:170]}",
                        )
                    except WatcherError:
                        pass
                updated.append(
                    {
                        "url": attempt["url"],
                        "status": "retry-pending",
                        "pr_url": pr_url,
                        "summary": summary,
                    }
                )
                continue
            if max_conflicts > 0 and conflict_count >= max_conflicts:
                summary = (
                    f"PR still has merge conflicts after {conflict_count} automatic "
                    "resolution "
                    f"attempt(s) ({pr_url}); manual resolution required"
                )
            else:
                summary = (
                    f"PR has merge conflicts ({pr_url}); manual resolution or retry "
                    "required"
                )
            patch_path = export_failure_patch(
                repository["repo_path"], ledger.path, attempt
            )
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                "needs-human",
                summary=summary,
                failure_patch_path=patch_path or attempt.get("failure_patch_path"),
            )
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(
                        config,
                        "worktree",
                        "set",
                        "--worktree",
                        f"id:{attempt['orca_worktree_id']}",
                        "--workspace-status",
                        "in-review",
                        "--comment",
                        f"needs-human: {summary[:180]}",
                    )
                except WatcherError:
                    pass
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "needs-human",
                    "pr_url": pr_url,
                    "summary": summary,
                }
            )
            continue
        if mergeable == "UNKNOWN":
            continue
        if require_ci:
            ci_state, ci_detail = evaluate_pr_checks(
                repository["repository"], head, required_checks
            )
            if ci_state == "pending":
                updated.append(
                    {
                        "url": attempt["url"],
                        "status": "pr-open",
                        "pr_url": pr_url,
                        "reason": ci_detail,
                    }
                )
                continue
            if ci_state == "failed":
                summary = f"PR blocked by {ci_detail} ({pr_url})"
                patch_path = export_failure_patch(
                    repository["repo_path"], ledger.path, attempt
                )
                ledger.finish(
                    attempt["node_id"],
                    attempt["attempt_number"],
                    "needs-human",
                    summary=summary,
                    failure_patch_path=patch_path or attempt.get("failure_patch_path"),
                )
                if attempt.get("orca_worktree_id"):
                    try:
                        orca_call(
                            config,
                            "worktree",
                            "set",
                            "--worktree",
                            f"id:{attempt['orca_worktree_id']}",
                            "--workspace-status",
                            "in-review",
                            "--comment",
                            f"needs-human: {summary[:180]}",
                        )
                    except WatcherError:
                        pass
                updated.append(
                    {
                        "url": attempt["url"],
                        "status": "needs-human",
                        "pr_url": pr_url,
                        "summary": summary,
                    }
                )
                continue
        else:
            LOGGER.warning("Skipping CI gate (%s): policy.require_ci is false", pr_url)
        worktree_value = attempt.get("worktree_path")
        worktree = (
            Path(worktree_value)
            if isinstance(worktree_value, str) and worktree_value
            else None
        )
        failure = run_pre_merge_commands(
            worktree, pre_merge_commands, pre_merge=config.get("pre_merge")
        )
        if failure is not None:
            patch_path = export_failure_patch(
                repository["repo_path"], ledger.path, attempt
            )
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                "needs-human",
                summary=failure,
                failure_patch_path=patch_path or attempt.get("failure_patch_path"),
            )
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "needs-human",
                    "pr_url": pr_url,
                    "summary": failure,
                }
            )
            continue
        base_branch_for_guard = str(pr.get("baseRefName") or "").strip() or None
        busy_reason = local_main_busy_reason(
            Path(repository["repo_path"]), base_branch_for_guard, at=current
        )
        if busy_reason:
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "pr-open",
                    "pr_url": pr_url,
                    "deferred_merge": True,
                    "reason": f"auto-merge deferred: {busy_reason}",
                }
            )
            continue
        try:
            merge_github_pr(pr_url, merge_method, head)
        except WatcherError as exc:
            summary = f"automatic PR merge failed ({pr_url}): {exc}"
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                "needs-human",
                summary=summary,
            )
            updated.append(
                {
                    "url": attempt["url"],
                    "status": "needs-human",
                    "pr_url": pr_url,
                    "summary": summary,
                }
            )
            continue
        try:
            close_github_issue(attempt["url"])
        except WatcherError:
            pass
        ledger.finish(
            attempt["node_id"],
            attempt["attempt_number"],
            "merged",
            summary=f"PR automatically verified and merged: {pr_url}",
            merged_at=iso(current),
        )
        try:
            cleanup_attempt(
                repository["repo_path"], attempt, force=True, orca_cli=orca_cli
            )
        except WatcherError:
            pass
        base_branch = str(pr.get("baseRefName") or "").strip() or None
        if sync_local_branch:
            local_sync = sync_local_base_branch(
                repository["repo_path"], base_branch, fetch=True
            )
            synced_repos.add(Path(repository["repo_path"]))
        else:
            command(
                ["git", "-C", str(repository["repo_path"]), "fetch", "origin"],
                timeout=COMMAND_TIMEOUT_SECONDS,
            )
            local_sync = {"status": "disabled"}
        updated.append(
            {
                "url": attempt["url"],
                "status": "merged",
                "pr_url": pr_url,
                "local_sync": local_sync,
            }
        )
    if sync_local_branch:
        for repository in config.get("repositories", []):
            repo_path = Path(repository["repo_path"])
            if repo_path not in synced_repos:
                sync_local_base_branch(repo_path, None, fetch=False)
                synced_repos.add(repo_path)
    return updated


def reconcile_workers(
    config: dict[str, Any],
    ledger: Ledger,
    at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    current = at or now()
    worker_timeout = int(config.get("worker_timeout_seconds", 2700))
    heartbeat_timeout = int(config.get("heartbeat_timeout_seconds", 900))
    max_attempts = int(config.get("max_attempts", ledger.max_attempts))
    completed: list[dict[str, Any]] = []
    for attempt in ledger.active_attempts():
        dispatch_id = attempt.get("orca_dispatch_id")
        if not dispatch_id:
            continue
        try:
            show = orca_call(
                config, "orchestration", "worker-show", "--dispatch", dispatch_id
            )
        except WatcherError:
            continue
        state = worker_state(show)
        repository = next(
            (
                item
                for item in config["repositories"]
                if item["repository"] == attempt["repository"]
            ),
            None,
        )
        if state == "running":
            since = attempt.get("waiting_since")
            waited = float(attempt.get("waited_seconds") or 0)
            if since:
                waited += (current - parse_time(since)).total_seconds()
            waiting = worker_waiting(show)
            if waiting is None:
                waiting = bool(since)
            if waiting and waited < MAX_HUMAN_WAIT_SECONDS:
                if not since:
                    ledger.begin_human_wait(
                        attempt["node_id"], attempt["attempt_number"], current
                    )
                continue
            last_hb_str = attempt.get("last_heartbeat") or attempt.get(
                "lease_started_at"
            )
            if since:
                ledger.end_human_wait(
                    attempt["node_id"], attempt["attempt_number"], current, waited
                )
                last_hb_str = iso(current)
            try:
                probe = orca_call(
                    config,
                    "orchestration",
                    "worker-read",
                    "--dispatch",
                    dispatch_id,
                    "--source",
                    "auto",
                    "--limit",
                    "50",
                )
                probe_text = string_content(probe)
                if probe_text:
                    digest = hashlib.sha256(probe_text.encode("utf-8")).hexdigest()
                    if digest != attempt.get("output_digest") or not attempt.get(
                        "last_heartbeat"
                    ):
                        ledger.heartbeat(
                            attempt["node_id"],
                            attempt["attempt_number"],
                            at=current,
                            output_digest=digest,
                        )
                        last_hb_str = iso(current)
            except WatcherError:
                pass
            started_str = attempt.get("lease_started_at")
            elapsed = (
                (current - parse_time(started_str)).total_seconds() - waited
                if started_str
                else 0.0
            )
            silent = (
                (current - parse_time(last_hb_str)).total_seconds()
                if last_hb_str
                else elapsed
            )
            timeout_reason: str | None = None
            # A worker still printing may run over, but spinners also print.
            limit = worker_timeout * 4 if heartbeat_timeout > 0 else worker_timeout
            if worker_timeout > 0 and elapsed > limit:
                timeout_reason = (
                    f"worker exceeded hard timeout of {limit}s "
                    f"({int(elapsed)}s elapsed)"
                )
            elif heartbeat_timeout > 0 and silent > heartbeat_timeout:
                timeout_reason = (
                    f"worker heartbeat stalled for {int(silent)}s without new output "
                    f"(limit {heartbeat_timeout}s)"
                )
            if timeout_reason is None:
                continue
            stop_failed: str | None = None
            try:
                orca_call(
                    config, "orchestration", "worker-stop", "--dispatch", dispatch_id
                )
            except WatcherError as exc:
                stop_failed = str(exc)
            patch_path = (
                export_failure_patch(repository["repo_path"], ledger.path, attempt)
                if repository is not None
                else None
            )
            extra: dict[str, Any] = {}
            if patch_path:
                extra["failure_patch_path"] = patch_path
            if stop_failed:
                status = "needs-human"
                summary = f"{timeout_reason}; failed to stop Orca worker: {stop_failed}"
            elif int(attempt["attempt_number"]) >= max_attempts:
                status = "needs-human"
                summary = (
                    f"{timeout_reason}; worker stopped after reaching max attempts "
                    f"({max_attempts})"
                )
            else:
                status = "failed"
                summary = f"{timeout_reason}; worker stopped"
            ledger.finish(
                attempt["node_id"],
                attempt["attempt_number"],
                status,
                summary=summary,
                **extra,
            )
            if attempt.get("orca_worktree_id"):
                try:
                    orca_call(
                        config,
                        "worktree",
                        "set",
                        "--worktree",
                        f"id:{attempt['orca_worktree_id']}",
                        "--workspace-status",
                        "in-review",
                        "--comment",
                        f"{status}: {summary[:180]}",
                    )
                except WatcherError:
                    pass
            if not stop_failed:
                try:
                    orca_call(
                        config,
                        "orchestration",
                        "worker-release",
                        "--dispatch",
                        dispatch_id,
                    )
                except WatcherError:
                    pass
            completed.append(
                {
                    "url": attempt["url"],
                    "status": status,
                    "summary": summary,
                    **({"failure_patch_path": patch_path} if patch_path else {}),
                }
            )
            continue
        receipt = None
        receipt_output = ""
        worker_mode = config.get("policy", {}).get("worker_mode", "standard")
        last_error = find_named_string(show, {"lastError", "last_error"})
        if state == "failed" and last_error == "agent_prompt_stalled":
            try:
                output = orca_call(
                    config,
                    "orchestration",
                    "worker-read",
                    "--dispatch",
                    dispatch_id,
                    "--source",
                    "auto",
                    "--limit",
                    "200",
                )
                receipt_output = string_content(output)
                receipt = parse_receipt(receipt_output)
                if receipt is not None and is_placeholder_receipt(receipt):
                    receipt = None
            except WatcherError:
                continue
            if receipt is None:
                non_placeholder_lines = [
                    line.strip()
                    for line in strip_ansi(receipt_output).splitlines()
                    if line.strip().startswith("AUTOPILOT_RESULT")
                    and "<assigned run ID>" not in line
                ]
                if not non_placeholder_lines:
                    continue
            state = "completed"
        elif state == "failed":
            try:
                output = orca_call(
                    config,
                    "orchestration",
                    "worker-read",
                    "--dispatch",
                    dispatch_id,
                    "--source",
                    "auto",
                    "--limit",
                    "200",
                )
                receipt_output = string_content(output)
                receipt = parse_receipt(receipt_output)
                if receipt is not None and is_placeholder_receipt(receipt):
                    receipt = None
            except WatcherError:
                receipt = None
            if receipt is None and worker_mode != "lite":
                recovered = recover_receipt_from_repair_ledger(repository, attempt)
                if recovered is not None and recovered["status"] == "needs-human":
                    receipt = recovered
            if receipt is not None:
                state = "completed"
        default_fail_summary = (
            f"Orca worker failed ({last_error})"
            if last_error
            else "Orca worker failed or stopped"
        )
        status, summary, evidence = "failed", default_fail_summary, {}
        if state == "completed":
            if receipt is None and not receipt_output:
                try:
                    output = orca_call(
                        config,
                        "orchestration",
                        "worker-read",
                        "--dispatch",
                        dispatch_id,
                        "--source",
                        "auto",
                        "--limit",
                        "200",
                    )
                    receipt_output = string_content(output)
                    receipt = parse_receipt(receipt_output)
                    if receipt is not None and is_placeholder_receipt(receipt):
                        receipt = None
                except WatcherError:
                    receipt = None
            if repository is None:
                repository = next(
                    item
                    for item in config["repositories"]
                    if item["repository"] == attempt["repository"]
                )
            if receipt is None and worker_mode != "lite":
                receipt = recover_receipt_from_repair_ledger(repository, attempt)
            status, summary, evidence = verified_receipt(
                receipt,
                repository,
                attempt,
                output=receipt_output,
                worker_mode=worker_mode,
            )
        if status == "ready-for-review" and repository is not None:
            publication = config.get("policy", {}).get("publication", "auto-merge")
            if publication in {"pr-only", "auto-merge"}:
                pre_merge_commands = list(
                    config.get("policy", {}).get("pre_merge_commands", [])
                )
                worktree_value = attempt.get("worktree_path")
                worktree = (
                    Path(worktree_value)
                    if isinstance(worktree_value, str) and worktree_value
                    else None
                )
                failure = run_pre_merge_commands(
                    worktree, pre_merge_commands, pre_merge=config.get("pre_merge")
                )
                if failure is not None:
                    status = (
                        "blocked"
                        if failure.startswith("blocked: ")
                        else "needs-human"
                        if int(attempt["attempt_number"]) >= max_attempts
                        else "failed"
                    )
                    summary = failure
                else:
                    merged_attempt = {**attempt, **evidence}
                    conflict_ctx = ledger.conflict_context_for_attempt(
                        attempt["node_id"], int(attempt["attempt_number"])
                    )
                    try:
                        if conflict_ctx is not None:
                            pr_info = publish_conflict_resolution_pr(
                                config, repository, merged_attempt, conflict_ctx
                            )
                        else:
                            pr_info = publish_attempt_pr(
                                config, repository, merged_attempt, summary
                            )
                    except WatcherError as exc:
                        status = "needs-human"
                        summary = f"automatic PR publication failed: {exc}"
                    else:
                        status = "pr-open"
                        evidence = {**evidence, **pr_info}
                        if conflict_ctx is not None:
                            summary = (
                                "PR conflict resolved and updated "
                                f"({pr_info['pr_url']}): {summary}"
                            )
                        else:
                            summary = f"PR opened ({pr_info['pr_url']}): {summary}"
        if status in {"failed", "needs-human", "blocked"} and repository is not None:
            patch_path = export_failure_patch(
                repository["repo_path"], ledger.path, attempt
            )
            if patch_path:
                evidence = {**evidence, "failure_patch_path": patch_path}
        ledger.finish(
            attempt["node_id"],
            attempt["attempt_number"],
            status,
            summary=summary,
            **evidence,
        )
        if attempt.get("orca_worktree_id"):
            orca_call(
                config,
                "worktree",
                "set",
                "--worktree",
                f"id:{attempt['orca_worktree_id']}",
                "--workspace-status",
                "in-review",
                "--comment",
                f"{status}: {summary[:180]}",
            )
        # A human still has to read or answer the others, so their terminal stays.
        if status not in {"failed", "needs-human", "blocked"}:
            release_idle_worker(config, dispatch_id)
        completed.append(
            {
                "url": attempt["url"],
                "status": status,
                "summary": summary,
                **({"pr_url": evidence["pr_url"]} if "pr_url" in evidence else {}),
            }
        )
    return completed


def external_dependency_checker() -> Callable[[str, int], bool]:
    cache: dict[tuple[str, int], bool] = {}

    def check(repository: str, issue_number: int) -> bool:
        key = (repository, issue_number)
        if key not in cache:
            url = f"https://github.com/{repository}/issues/{issue_number}"
            try:
                cache[key] = github_issue_state(url) == "CLOSED"
            except WatcherError:
                cache[key] = False
        return cache[key]

    return check


def work_available(
    config: dict[str, Any], ledger: Ledger, run_id: str
) -> list[dict[str, Any]]:
    checker = external_dependency_checker()
    return [
        dispatch_one(config, ledger, run_id, run)
        for run in ledger.claim_many(
            config["max_concurrent_workers"], is_dependency_satisfied=checker
        )
    ]


def doctor(config: dict[str, Any]) -> dict[str, Any]:
    cli = orca_target(config).cli
    try:
        orca_available = (
            Path(cli).is_file() and os.access(cli, os.X_OK)
            if Path(cli).is_absolute()
            else shutil.which(cli) is not None
        )
    except OSError:
        orca_available = False
    result: dict[str, Any] = {
        "gh": shutil.which("gh") is not None,
        "orca": orca_available,
        "repositories": [],
    }
    result["gh_auth"] = (
        result["gh"]
        and command(
            ["gh", "api", "user", "--silent"], timeout=COMMAND_TIMEOUT_SECONDS
        ).returncode
        == 0
    )
    result["orca_runtime"] = False
    if result["orca"]:
        try:
            status = orca_call(config, "status")
            result["orca_runtime"] = (
                nested_value(status, ("result", "runtime", "state")) == "ready"
            )
        except WatcherError:
            pass
    for item in config["repositories"]:
        root = command(
            ["git", "-C", str(item["repo_path"]), "rev-parse", "--show-toplevel"],
            timeout=COMMAND_TIMEOUT_SECONDS,
        )
        check = {
            "repository": item["repository"],
            "repo_path": str(item["repo_path"]),
            "git_root": root.returncode == 0
            and Path(root.stdout.strip()).resolve() == item["repo_path"],
        }
        try:
            repository_metadata(item)
            check["github"] = True
        except WatcherError as exc:
            check["github"], check["error"] = False, str(exc)
        result["repositories"].append(check)
    result["ok"] = bool(
        result["gh"]
        and result["gh_auth"]
        and result["orca"]
        and result["orca_runtime"]
        and all(item["git_root"] and item["github"] for item in result["repositories"])
    )
    return result


def scheduler_enabled(config: dict[str, Any]) -> bool:
    if config.get("schema_version") == 2:
        return True
    scheduler = config["scheduler"]
    response = orca_call(config, "automations", "show", scheduler["automation_id"])
    enabled = nested_value(
        response,
        ("result", "automation", "enabled"),
        ("result", "enabled"),
        ("automation", "enabled"),
        ("enabled",),
    )
    if not isinstance(enabled, bool):
        raise WatcherError("Orca Automation status omitted enabled state")
    return enabled


def runtime_workspace_error(config: dict[str, Any]) -> str | None:
    repository = config["repositories"][0]
    path = Path(repository["repo_path"])
    root = command(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        timeout=COMMAND_TIMEOUT_SECONDS,
    )
    if root.returncode or Path(root.stdout.strip()).resolve() != path.resolve():
        return "repository path is missing or is not the configured Git root"
    status = orca_call(config, "status")
    if nested_value(status, ("result", "runtime", "state")) != "ready":
        raise WatcherError("Orca runtime is not ready")
    try:
        orca_call(config, "repo", "show", "--repo", f"path:{path}")
    except WatcherError:
        return "repository is no longer registered in Orca"
    return None


def pause_for_missing_workspace(config: dict[str, Any], reason: str) -> dict[str, Any]:
    scheduler = config.get("scheduler", {})
    identifier = scheduler.get("automation_id")
    if not identifier:
        raise WatcherError("Orca Automation ID is missing")
    orca_call(config, "automations", "edit", identifier, "--disabled")
    return {
        "status": "paused-missing-workspace",
        "reason": reason,
        "automation_id": identifier,
        "state_preserved": True,
    }


def repository_for_issue(config: dict[str, Any], url: str) -> dict[str, Any]:
    repository = next(
        (
            item
            for item in config["repositories"]
            if url.startswith(f"https://github.com/{item['repository']}/issues/")
        ),
        None,
    )
    if repository is None:
        raise WatcherError("Issue URL does not belong to a configured repository")
    return repository


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description=__doc__)
    commands = main.add_subparsers(dest="command_name", required=True)
    for name in (
        "doctor",
        "poll",
        "work",
        "once",
        "run",
        "status",
        "retry",
        "discard",
        "accept",
        "prune",
    ):
        sub = commands.add_parser(name)
        sub.add_argument("--config", type=Path, required=True)
        if name in {"retry", "discard", "accept"}:
            sub.add_argument("--issue-url", required=True)
        if name == "retry":
            sub.add_argument("--discard-worktree", action="store_true")
        if name == "accept":
            sub.add_argument("--target-branch", required=True)
        if name == "prune":
            sub.add_argument("--older-than-hours", type=float, default=24.0)
            sub.add_argument("--dry-run", action="store_true")
    return main


def coordinator_lock(config_path: Path) -> BinaryIO | None:
    path = config_path.parent / orca_platform.COORDINATOR_LOCK_FILENAME
    # A liveness check or an exiting coordinator can hold the lock briefly.
    for _ in range(20):
        if lock := orca_platform.try_lock(path):
            return lock
        time.sleep(0.25)
    return None


def main() -> int:
    args = parser().parse_args()
    lock: BinaryIO | None = None
    try:
        config = load_config(args.config)
        if args.command_name == "doctor":
            result, code = doctor(config), 0
            code = 0 if result["ok"] else 2
        else:
            with Ledger(
                config["state_db"],
                config["lease_timeout_seconds"],
                int(config.get("max_attempts", 2)),
                path_style=orca_target(config).path_style,
            ) as ledger:
                if args.command_name == "status":
                    result, code = ledger.snapshot(), 0
                elif args.command_name == "retry":
                    repository = repository_for_issue(config, args.issue_url)
                    number = ledger.retry(
                        args.issue_url,
                        repository["repo_path"],
                        args.discard_worktree,
                        config["orca"]["cli"],
                    )
                    result, code = (
                        {
                            "status": "retry-pending",
                            "url": args.issue_url,
                            "next_attempt": number,
                        },
                        0,
                    )
                elif args.command_name == "discard":
                    repository = repository_for_issue(config, args.issue_url)
                    result, code = (
                        ledger.discard(
                            args.issue_url,
                            repository["repo_path"],
                            config["orca"]["cli"],
                        ),
                        0,
                    )
                elif args.command_name == "accept":
                    repository = repository_for_issue(config, args.issue_url)
                    result, code = (
                        ledger.accept(
                            args.issue_url,
                            repository["repo_path"],
                            args.target_branch,
                            config["orca"]["cli"],
                        ),
                        0,
                    )
                elif args.command_name == "prune":
                    repository = config["repositories"][0]
                    result, code = (
                        ledger.prune(
                            repository["repo_path"],
                            older_than_hours=args.older_than_hours,
                            dry_run=args.dry_run,
                            orca_cli=config["orca"]["cli"],
                        ),
                        0,
                    )
                elif args.command_name == "poll":
                    result, code = poll(config, ledger), 0
                elif args.command_name == "work":
                    run_id = ensure_orca_run(config, ledger)
                    result, code = (
                        {
                            "completed": reconcile_workers(config, ledger),
                            "pull_requests": reconcile_pull_requests(config, ledger),
                            "started": work_available(config, ledger, run_id),
                        },
                        0,
                    )
                elif args.command_name == "once":
                    run_id = ensure_orca_run(config, ledger)
                    result, code = (
                        {
                            "detection": poll(config, ledger),
                            "completed": reconcile_workers(config, ledger),
                            "pull_requests": reconcile_pull_requests(config, ledger),
                        },
                        0,
                    )
                    result["started"] = work_available(config, ledger, run_id)
                else:
                    run_id = None
                    result, code = {"status": "already-running"}, 0
                    lock = coordinator_lock(args.config)
                    if lock and sys.stdout.isatty():
                        # autopilot_admin finds the coordinator by this title;
                        # cmd.exe replaces the title Orca gave the tab.
                        sys.stdout.write("\x1b]0;Issue Autopilot Coordinator\x07")
                        sys.stdout.flush()
                    while lock:
                        missing = runtime_workspace_error(config)
                        if missing:
                            result = pause_for_missing_workspace(config, missing)
                            break
                        try:
                            active_scheduler = scheduler_enabled(config)
                        except WatcherError as exc:
                            result = {
                                "status": "scheduler-unavailable",
                                "error": str(exc),
                            }
                            code = 2
                            break
                        if not active_scheduler:
                            result = {"status": "scheduler-paused"}
                            break
                        try:
                            run_id = run_id or ensure_orca_run(config, ledger)
                            value = {
                                "detection": poll(config, ledger),
                                "completed": reconcile_workers(config, ledger),
                                "pull_requests": reconcile_pull_requests(
                                    config, ledger
                                ),
                            }
                            value["started"] = work_available(config, ledger, run_id)
                            print(json.dumps(value, ensure_ascii=False), flush=True)
                        except (
                            WatcherError,
                            OSError,
                            ValueError,
                            json.JSONDecodeError,
                            sqlite3.Error,
                        ) as exc:
                            print(
                                json.dumps(
                                    {"status": "error", "error": str(exc)},
                                    ensure_ascii=False,
                                ),
                                file=sys.stderr,
                                flush=True,
                            )
                        time.sleep(config["poll_interval_seconds"])
    except (
        WatcherError,
        OSError,
        ValueError,
        json.JSONDecodeError,
        sqlite3.Error,
    ) as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    finally:
        if lock:
            lock.close()
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return code


def _utf8_output() -> None:
    # Piped output on Windows uses a legacy code page that cannot encode the UI text.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _utf8_output()
    raise SystemExit(main())
