#!/usr/bin/env python3
"""Install and operate the host-local Issue Autopilot loop for a repository."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import orca_platform

AUTOMATION_TRIGGER = "*/3 * * * *"
AUTOMATION_PRECHECK_TIMEOUT_SECONDS = 60
AUTOMATION_MISSED_RUN_GRACE_MINUTES = 5
COORDINATOR_TITLE = "Issue Autopilot Coordinator"


class AdminError(RuntimeError):
    pass


class AutomationOwnershipError(AdminError):
    pass


class OrcaCommandError(AdminError):
    def __init__(self, message: str, code: str | None) -> None:
        super().__init__(message)
        self.code = code


def command(
    argv: list[str],
    cwd: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 120,
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ if env is None else env)
    is_github = Path(argv[0]).stem == "gh"
    if is_github:
        environment.setdefault("GODEBUG", "http2client=0")
    try:
        if is_github:
            for _ in range(2):
                result = subprocess.run(
                    argv,
                    cwd=cwd,
                    env=environment,
                    check=False,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=timeout,
                )
                if result.returncode == 0 or "EOF" not in result.stderr:
                    return result
        return subprocess.run(
            argv,
            cwd=cwd,
            env=environment,
            check=False,
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdminError(f"{argv[0]} timed out after {timeout} seconds") from exc


def checked(argv: list[str], cwd: Path | None = None) -> str:
    result = command(argv, cwd)
    if result.returncode:
        raise AdminError(result.stderr.strip() or f"command failed: {argv[0]}")
    return result.stdout.strip()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def repository_root(path: Path) -> Path:
    root = Path(
        checked(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    ).resolve()
    if root != path.resolve():
        raise AdminError("repo-path must be the Git worktree root")
    return root


def git_common_dir(repo: Path) -> Path:
    common = Path(checked(["git", "-C", str(repo), "rev-parse", "--git-common-dir"]))
    return (common if common.is_absolute() else repo / common).resolve()


def repository_metadata(repo: Path) -> dict[str, Any]:
    raw = checked(
        [
            "gh",
            "repo",
            "view",
            "--json",
            "id,nameWithOwner,isArchived,hasIssuesEnabled",
        ],
        repo,
    )
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AdminError("GitHub CLI returned invalid repository JSON") from exc
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) or not value[key]
        for key in ("id", "nameWithOwner")
    ):
        raise AdminError("GitHub CLI returned incomplete repository metadata")
    if value.get("isArchived") or not value.get("hasIssuesEnabled"):
        raise AdminError("repository is archived or Issues are disabled")
    return value


def stable_key(repository_id: str) -> str:
    return hashlib.sha256(repository_id.encode("utf-8")).hexdigest()[:12]


def state_root() -> Path:
    override = os.environ.get("GITHUB_ISSUE_AUTOPILOT_STATE_ROOT")
    return (
        Path(override).expanduser().resolve()
        if override
        else Path.home() / ".local/state/github-issue-autopilot"
    )


def build_paths(repository_id: str) -> dict[str, Path | str]:
    key = stable_key(repository_id)
    root = state_root() / key
    runtime = root / "runtime"
    return {
        "key": key,
        "root": root,
        "config": root / "autopilot.json",
        "database": root / "state.sqlite3",
        "runtime": runtime,
        "runtime_admin": runtime / "autopilot_admin.py",
        "runtime_watcher": runtime / "issue_watcher.py",
    }


def read_config(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdminError(f"cannot read Autopilot configuration: {exc}") from exc
    if not isinstance(value, dict):
        raise AdminError("Autopilot configuration must be a JSON object")
    return value


def installed_configs() -> list[tuple[Path, dict[str, Any]]]:
    root = state_root()
    values: list[tuple[Path, dict[str, Any]]] = []
    if not root.is_dir():
        return values
    for path in sorted(root.glob("*/autopilot.json")):
        if path.parent.name == "archives":
            continue
        try:
            config = read_config(path)
        except AdminError:
            continue
        repositories = config.get("repositories")
        if isinstance(repositories, list) and len(repositories) == 1:
            values.append((path, config))
    return values


def config_info(config_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    repository = config["repositories"][0]
    return {
        "schema_version": config.get("schema_version"),
        "config": str(config_path),
        "repository": repository.get("repository"),
        "repository_id": repository.get("repository_id"),
        "repo_path": repository.get("repo_path"),
        "scheduler": config.get("scheduler", {}),
    }


def resolve_info(
    repo_path: Path | None = None,
    repository: str | None = None,
    repository_id: str | None = None,
) -> dict[str, Any]:
    selected = sum(
        value is not None for value in (repo_path, repository, repository_id)
    )
    if selected > 1:
        raise AdminError(
            "select the installation by only one of repo-path, repository, "
            "or repository-id"
        )
    if selected == 0:
        repo_path = Path.cwd()
    if repo_path is not None:
        return marker(repo_path)
    matches = []
    for config_path, config in installed_configs():
        info = config_info(config_path, config)
        if repository is not None and info["repository"] == repository:
            matches.append(info)
        if repository_id is not None and info["repository_id"] == repository_id:
            matches.append(info)
    if not matches:
        raise AdminError("no matching Autopilot installation was found")
    if len(matches) != 1:
        raise AdminError("multiple Autopilot installations matched; use repository-id")
    return matches[0]


def exact_git_root(path: Path) -> bool:
    if not path.is_dir():
        return False
    result = command(["git", "-C", str(path), "rev-parse", "--show-toplevel"])
    return (
        result.returncode == 0
        and Path(result.stdout.strip()).resolve() == path.resolve()
    )


def ledger_summary(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"issues": 0, "unresolved": [], "artifact_blockers": []}
    try:
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        ) as connection:
            connection.row_factory = sqlite3.Row
            issues = [
                dict(row)
                for row in connection.execute(
                    "SELECT node_id, issue_number, url, status, attempts "
                    "FROM issues ORDER BY issue_number"
                )
            ]
            unresolved_statuses = {
                "queued",
                "claimed",
                "running",
                "retry-pending",
                "ready-for-review",
                "pr-open",
                "needs-human",
            }
            unresolved = [
                item for item in issues if item["status"] in unresolved_statuses
            ]
            artifact_blockers: list[dict[str, Any]] = []
            for issue in issues:
                if issue["status"] not in {"blocked", "failed"}:
                    continue
                row = connection.execute(
                    "SELECT worktree_path FROM attempts "
                    "WHERE node_id=? AND attempt_number=?",
                    (issue["node_id"], issue["attempts"]),
                ).fetchone()
                if row and row["worktree_path"] and Path(row["worktree_path"]).exists():
                    artifact_blockers.append(issue)
            return {
                "issues": len(issues),
                "unresolved": unresolved,
                "artifact_blockers": artifact_blockers,
            }
    except sqlite3.Error as exc:
        raise AdminError(f"cannot inspect Autopilot ledger: {exc}") from exc


def build_config(
    repo: Path,
    metadata: dict[str, Any],
    login: str,
    orca: str,
    label: str,
    paths: dict[str, Path | str],
    default_agent: str,
    allowed_agents: list[str],
    *,
    max_concurrent_workers: int = 3,
    max_attempts: int = 2,
    worker_timeout_seconds: int = 2700,
    heartbeat_timeout_seconds: int = 900,
    publication: str = "auto-merge",
    merge_method: str = "squash",
    pre_merge_commands: list[str] | None = None,
    require_ci: bool = True,
    sync_local_branch: bool = True,
    worker_mode: str = "standard",
) -> dict[str, Any]:
    return {
        "schema_version": 3,
        "state_db": str(paths["database"]),
        "poll_interval_seconds": 180,
        "lease_timeout_seconds": 3000,
        "worker_timeout_seconds": max(1, worker_timeout_seconds),
        "heartbeat_timeout_seconds": max(0, heartbeat_timeout_seconds),
        "max_attempts": max(1, max_attempts),
        "max_concurrent_workers": max(1, min(3, max_concurrent_workers)),
        "pre_merge": {"allow_same_user_credentials": False},
        "policy": {
            "scope_approval": "eligible-issue",
            "publication": publication,
            "merge_method": merge_method,
            "pre_merge_commands": list(pre_merge_commands or []),
            "require_ci": bool(require_ci),
            "required_checks": [],
            "sync_local_branch": bool(sync_local_branch),
            "worker_mode": worker_mode
            if worker_mode in {"standard", "lite"}
            else "standard",
            "max_risk": "medium",
        },
        "repositories": [
            {
                "repository": metadata["nameWithOwner"],
                "repository_id": metadata["id"],
                "repo_path": str(repo),
                "author": login,
                "labels": [label],
            }
        ],
        "orca": {
            "cli": orca,
            "default_agent": default_agent,
            "allowed_agents": allowed_agents,
            "setup": "run",
        },
        "automation": {"id": None, "created_on": orca_platform.host_identity()},
        "scheduler": {
            "backend": "orca-automation",
            "automation_id": None,
            "name": f"Issue Autopilot · {metadata['nameWithOwner']} · {paths['key']}",
            "trigger": AUTOMATION_TRIGGER,
            "provider": default_agent,
            "workspace_mode": "existing",
            "session_mode": "fresh",
            "precheck_timeout_seconds": AUTOMATION_PRECHECK_TIMEOUT_SECONDS,
            "missed_run_grace_minutes": AUTOMATION_MISSED_RUN_GRACE_MINUTES,
        },
    }


def persisted_orca_cli(configured: str | None) -> str:
    cli = orca_platform.resolve_orca_cli(configured)
    # Orca's automation precheck runs without the Orca CLI on PATH.
    return shutil.which(cli) or cli


def orca_json(orca: str | None, *args: str) -> dict[str, Any]:
    cli = orca_platform.resolve_orca_cli(orca)
    style = "windows" if orca_platform.IS_WINDOWS else "posix"
    target = orca_platform.OrcaTarget(cli, style)
    result = command(target.argv(*args), env=target.env(os.environ))
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        if value.get("ok") is False:
            error = value.get("error")
            if isinstance(error, dict):
                raise OrcaCommandError(
                    error.get("message") or "Orca command failed", error.get("code")
                )
            raise OrcaCommandError("Orca command failed", None)
        if result.returncode == 0:
            return value
    raise AdminError(
        result.stderr.strip() or f"Orca returned no successful JSON response: {cli}"
    )


def configured_orca(config: dict[str, Any]) -> str | None:
    cli = config.get("orca", {}).get("cli")
    return cli if isinstance(cli, str) and cli else None


def check_automation_host(config: dict[str, Any]) -> None:
    automation = config.get("automation")
    created_on = automation.get("created_on") if isinstance(automation, dict) else None
    if not isinstance(created_on, str) or not created_on:
        raise AutomationOwnershipError(
            "Orca Automation has no creating host. Reinstall on its execution host."
        )
    current = orca_platform.host_identity()
    if current != created_on:
        raise AutomationOwnershipError(
            f"Orca Automation was created on {created_on}; run there "
            f"(current host: {current})"
        )


def configured_automation_id(config: dict[str, Any]) -> str:
    check_automation_host(config)
    identifier = config["automation"].get("id")
    if not isinstance(identifier, str) or not identifier:
        raise AdminError("Orca Automation ID is missing")
    return identifier


def scheduler_command(config_path: Path, operation: str) -> str:
    runtime_admin = config_path.parent / "runtime" / "autopilot_admin.py"
    return orca_platform.scheduled_command(
        [
            sys.executable,
            str(runtime_admin),
            operation,
            "--config",
            str(config_path),
        ]
    )


def expected_automation(
    config: dict[str, Any], config_path: Path, enabled: bool
) -> dict[str, Any]:
    scheduler = config["scheduler"]
    repository = config["repositories"][0]
    ensure = scheduler_command(config_path, "ensure")
    return {
        "name": scheduler["name"],
        "trigger": scheduler["trigger"],
        "prompt": (
            "Run the following command exactly once and return its JSON result. "
            "Do not inspect Issues, modify repository files, or perform repair work "
            "in this session.\n\n"
            f"{ensure}"
        ),
        "provider": scheduler["provider"],
        "precheck": scheduler_command(config_path, "automation-precheck"),
        "precheck_timeout_seconds": scheduler["precheck_timeout_seconds"],
        "workspace": f"path:{repository['repo_path']}",
        "workspace_mode": scheduler["workspace_mode"],
        "session_mode": scheduler["session_mode"],
        "missed_run_grace_minutes": scheduler["missed_run_grace_minutes"],
        "enabled": enabled,
    }


def automation_arguments(
    config: dict[str, Any], config_path: Path, enabled: bool
) -> list[str]:
    expected = expected_automation(config, config_path, enabled)
    return automation_spec_arguments(expected)


def automation_spec_arguments(expected: dict[str, Any]) -> list[str]:
    return [
        "--name",
        expected["name"],
        "--trigger",
        expected["trigger"],
        "--prompt",
        expected["prompt"],
        "--provider",
        expected["provider"],
        "--precheck",
        expected["precheck"],
        "--precheck-timeout",
        str(expected["precheck_timeout_seconds"]),
        "--workspace",
        expected["workspace"],
        "--workspace-mode",
        expected["workspace_mode"],
        "--reuse-session" if expected["session_mode"] == "reuse" else "--fresh-session",
        "--missed-run-grace-minutes",
        str(expected["missed_run_grace_minutes"]),
        "--enabled" if expected["enabled"] else "--disabled",
    ]


def automation_payload(value: dict[str, Any]) -> dict[str, Any]:
    result = value.get("result", {})
    if not isinstance(result, dict):
        return {}
    automation = result.get("automation", result)
    return automation if isinstance(automation, dict) else {}


def automation_id(value: dict[str, Any]) -> str | None:
    automation = automation_payload(value)
    identifier = automation.get("id") or automation.get("automationId")
    return identifier if isinstance(identifier, str) and identifier else None


def first_value(value: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in value:
            return value[name]
    return None


def normalized_automation(value: dict[str, Any]) -> dict[str, Any]:
    automation = automation_payload(value)
    schedule = first_value(automation, "trigger", "schedule", "rrule")
    if isinstance(schedule, dict):
        schedule = first_value(schedule, "expression", "cron", "value")
    workspace = first_value(automation, "workspace", "workspaceSelector")
    if isinstance(workspace, dict):
        workspace = first_value(workspace, "selector", "id", "path")
        if isinstance(workspace, str) and Path(workspace).is_absolute():
            workspace = f"path:{Path(workspace)}"  # D:/x from Orca == D:\x
    if workspace is None:
        run_context = automation.get("runContext")
        if isinstance(run_context, dict) and isinstance(run_context.get("path"), str):
            workspace = f"path:{Path(run_context['path'])}"
    session_mode = first_value(automation, "session_mode", "sessionMode")
    if session_mode is None:
        reused = first_value(automation, "reuseSession", "reuse_session")
        if isinstance(reused, bool):
            session_mode = "reuse" if reused else "fresh"
    return {
        "name": first_value(automation, "name"),
        "trigger": schedule,
        "prompt": first_value(automation, "prompt"),
        "provider": first_value(
            automation, "provider", "providerId", "agent", "agentId"
        ),
        "precheck": (
            automation.get("precheck", {}).get("command")
            if isinstance(automation.get("precheck"), dict)
            else first_value(automation, "precheck", "precheckCommand")
        ),
        "precheck_timeout_seconds": (
            automation.get("precheck", {}).get("timeoutSeconds")
            if isinstance(automation.get("precheck"), dict)
            else first_value(
                automation,
                "precheck_timeout_seconds",
                "precheckTimeoutSeconds",
                "precheckTimeout",
            )
        ),
        "workspace": workspace,
        "workspace_mode": first_value(automation, "workspace_mode", "workspaceMode"),
        "session_mode": session_mode,
        "missed_run_grace_minutes": first_value(
            automation, "missed_run_grace_minutes", "missedRunGraceMinutes"
        ),
        "enabled": bool(first_value(automation, "enabled", "isEnabled")),
    }


def scheduler_health(config_path: Path) -> dict[str, Any]:
    try:
        config = read_config(config_path)
        identifier = configured_automation_id(config)
        response = orca_json(configured_orca(config), "automations", "show", identifier)
        actual = normalized_automation(response)
        expected = expected_automation(config, config_path, enabled=True)
        configuration_keys = set(expected) - {"enabled"}
        matches = all(actual.get(key) == expected[key] for key in configuration_keys)
        errors: list[str] = []
        if not actual["enabled"]:
            errors.append("Orca Automation is paused")
        if not matches:
            errors.append("Orca Automation does not match the installed configuration")
        return {
            "ok": bool(actual["enabled"] and matches),
            "backend": "orca-automation",
            "automation_id": identifier,
            "exists": True,
            "enabled": actual["enabled"],
            "configuration_matches": matches,
            "errors": errors,
        }
    except (AdminError, OSError, KeyError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "backend": "orca-automation",
            "automation_id": None,
            "exists": False,
            "enabled": False,
            "configuration_matches": False,
            "errors": [str(exc)],
        }


def workspace_error(config: dict[str, Any]) -> str | None:
    repository = config["repositories"][0]
    path = Path(repository["repo_path"])
    if not path.is_dir():
        return "repository path is missing"
    if not exact_git_root(path):
        return "repository path is not the configured Git root"
    status = orca_json(configured_orca(config), "status")
    if status.get("result", {}).get("runtime", {}).get("state") != "ready":
        raise AdminError("Orca runtime is not ready")
    try:
        orca_json(configured_orca(config), "repo", "show", "--repo", f"path:{path}")
    except OrcaCommandError as exc:
        if exc.code != "not_found":
            raise
        return "repository is no longer registered in Orca"
    return None


def pause_missing_workspace(config: dict[str, Any], reason: str) -> dict[str, Any]:
    identifier = configured_automation_id(config)
    orca_json(configured_orca(config), "automations", "edit", identifier, "--disabled")
    try:
        close_coordinators(config)
    except AdminError:
        pass
    return {
        "status": "paused-missing-workspace",
        "run_automation": False,
        "automation_id": identifier,
        "reason": reason,
        "state_preserved": True,
    }


def automation_precheck(config_path: Path) -> dict[str, Any]:
    try:
        config = read_config(config_path)
        check_automation_host(config)
        missing = workspace_error(config)
        if missing:
            try:
                return pause_missing_workspace(config, missing)
            except AdminError as exc:
                return {
                    "status": "pause-failed-missing-workspace",
                    "run_automation": False,
                    "reason": missing,
                    "error": str(exc),
                    "state_preserved": True,
                }
        if coordinator_running(config_path):
            return {"status": "healthy", "run_automation": False}
        # Restart it here: an Agent would only spend a turn on the same command.
        coordinator = ensure_coordinator(config_path)
        if coordinator["status"] == "started":
            coordinator["status"] = "recovered"
        return {"run_automation": False, **coordinator}
    except AutomationOwnershipError as exc:
        return {
            "status": "wrong-automation-host",
            "run_automation": False,
            "error": str(exc),
        }
    except (AdminError, OSError, KeyError, json.JSONDecodeError) as exc:
        return {"status": "recovery-failed", "run_automation": False, "error": str(exc)}


def coordinator_running(config_path: Path) -> bool:
    # A tab title outlives its process; the watcher's lock does not.
    lock = orca_platform.try_lock(
        config_path.parent / orca_platform.COORDINATOR_LOCK_FILENAME
    )
    if lock is None:
        return True
    lock.close()
    return False


def is_coordinator(terminal: dict[str, Any]) -> bool:
    title = str(terminal.get("title") or "")
    # cmd.exe swaps the tab title for the running command line on Windows.
    return title == COORDINATOR_TITLE or (
        "issue_watcher.py" in title and '"run"' in title
    )


def ensure_coordinator(
    config_path: Path,
    *,
    pause_missing: bool = True,
) -> dict[str, Any]:
    config = read_config(config_path)
    check_automation_host(config)
    missing = workspace_error(config)
    if missing:
        if pause_missing:
            return pause_missing_workspace(config, missing)
        raise AdminError(missing)
    orca = configured_orca(config)
    if config["automation"].get("id") is None:
        ensure_automation(config, config_path)
    status = orca_json(orca, "status")
    if status.get("result", {}).get("runtime", {}).get("state") != "ready":
        raise AdminError("Orca runtime is not ready")
    repository = config["repositories"][0]
    worktree = f"path:{repository['repo_path']}"
    terminals = orca_json(orca, "terminal", "list", "--worktree", worktree)
    existing = [
        item
        for item in terminals.get("result", {}).get("terminals", [])
        if is_coordinator(item) and item.get("connected")
    ]
    running = coordinator_running(config_path)
    if running and not existing:
        # A coordinator whose tab was just closed can take a moment to exit.
        for _ in range(20):
            time.sleep(0.5)
            running = coordinator_running(config_path)
            if not running:
                break
    if running:
        terminal = existing[0].get("handle") if existing else None
        return {"status": "running", "terminal": terminal}
    for item in existing:
        if item.get("handle"):
            orca_json(orca, "terminal", "close", "--terminal", item["handle"])
    watcher = config_path.parent / "runtime" / "issue_watcher.py"
    argv = [sys.executable, str(watcher), "run", "--config", str(config_path)]
    launch = (
        orca_platform.scheduled_command(argv)
        if orca_platform.IS_WINDOWS
        else f"exec {shlex.join(argv)}"
    )
    # The Windows launch line uses cmd quoting; Orca's default PowerShell rejects it.
    shell = ("--shell", "cmd.exe") if orca_platform.IS_WINDOWS else ()
    created = orca_json(
        orca,
        "terminal",
        "create",
        "--worktree",
        worktree,
        "--title",
        COORDINATOR_TITLE,
        "--command",
        launch,
        *shell,
    )
    terminal = created.get("result", {}).get("terminal", created.get("result", {}))
    return {"status": "started", "terminal": terminal.get("handle")}


def ensure_label(repository: str, label: str) -> bool:
    raw = checked(
        [
            "gh",
            "label",
            "list",
            "--repo",
            repository,
            "--limit",
            "1000",
            "--json",
            "name",
        ]
    )
    try:
        labels = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AdminError("GitHub CLI returned invalid label JSON") from exc
    if not isinstance(labels, list):
        raise AdminError("GitHub CLI did not return a list of labels")
    if any(isinstance(item, dict) and item.get("name") == label for item in labels):
        return False
    checked(
        [
            "gh",
            "label",
            "create",
            label,
            "--repo",
            repository,
            "--color",
            "0E8A16",
            "--description",
            "Ready for local GitHub Issue Autopilot",
        ]
    )
    return True


def list_automations(orca: str | None) -> list[dict[str, Any]]:
    response = orca_json(orca, "automations", "list")
    result = response.get("result", {})
    items = result.get("automations", []) if isinstance(result, dict) else []
    return [item for item in items if isinstance(item, dict)]


def existing_automation(
    config: dict[str, Any],
    previous_config: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    orca = configured_orca(config)
    if previous_config.get("automation"):
        identifier = configured_automation_id(previous_config)
        try:
            return identifier, normalized_automation(
                orca_json(orca, "automations", "show", identifier)
            )
        except OrcaCommandError as exc:
            if exc.code != "not_found":
                raise
    old_id = previous_config.get("scheduler", {}).get("automation_id")
    name = config["scheduler"]["name"]
    for item in list_automations(orca):
        if item.get("name") == name or (old_id and automation_id(item) == old_id):
            raise AdminError(
                "A local Automation already exists without a verified "
                "installation identity. "
                "Remove it in Orca on its execution host, then run install again."
            )
    return None, None


def create_automation(config: dict[str, Any], config_path: Path) -> str:
    check_automation_host(config)
    orca = configured_orca(config)
    response = orca_json(
        orca,
        "automations",
        "create",
        *automation_arguments(config, config_path, enabled=False),
    )
    identifier = automation_id(response)
    if identifier is None:
        matches = [
            item
            for item in list_automations(orca)
            if item.get("name") == config["scheduler"]["name"]
        ]
        if len(matches) == 1:
            identifier = automation_id(matches[0])
    if identifier is None:
        raise AdminError("Orca did not return a unique Automation ID")
    return identifier


def record_automation(config: dict[str, Any], identifier: str) -> None:
    config["automation"] = {
        "id": identifier,
        "created_on": orca_platform.host_identity(),
    }
    # The watcher and board still consume this schema-v3 field.
    config["scheduler"]["automation_id"] = identifier


def ensure_automation(config: dict[str, Any], config_path: Path) -> None:
    if config["scheduler"].get("automation_id") is not None:
        raise AdminError("Orca Automation identity is incomplete. Run install again.")
    existing_automation(config, {})
    args = automation_arguments(config, config_path, enabled=True)
    original = config_path.read_bytes()
    identifier = create_automation(config, config_path)
    orca = configured_orca(config)
    try:
        record_automation(config, identifier)
        atomic_write(
            config_path,
            (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode(),
        )
        orca_json(orca, "automations", "edit", identifier, *args)
    except (AdminError, OSError, ValueError, KeyError):
        try:
            orca_json(orca, "automations", "remove", configured_automation_id(config))
        finally:
            atomic_write(config_path, original)
        raise


def close_coordinators(config: dict[str, Any]) -> int:
    orca = configured_orca(config)
    path = Path(config["repositories"][0]["repo_path"])
    if not path.is_dir():
        return 0
    try:
        terminals = orca_json(orca, "terminal", "list", "--worktree", f"path:{path}")
    except OrcaCommandError as exc:
        if exc.code != "not_found":
            raise
        return 0
    closed = 0
    for item in terminals.get("result", {}).get("terminals", []):
        if is_coordinator(item) and item.get("handle"):
            orca_json(orca, "terminal", "close", "--terminal", item["handle"])
            closed += 1
    return closed


def file_snapshot(paths: list[Path]) -> dict[Path, bytes | None]:
    return {path: path.read_bytes() if path.exists() else None for path in paths}


def restore_files(snapshot: dict[Path, bytes | None]) -> None:
    for path, data in snapshot.items():
        if data is None:
            if path.exists():
                path.unlink()
        else:
            atomic_write(path, data)


def populate_runtime(destination: Path) -> None:
    source = Path(__file__).resolve().parent
    for name in orca_platform.RUNTIME_FILES:
        atomic_write(destination / name, (source / name).read_bytes())


@dataclass
class RuntimeSwap:
    target: Path
    staged: bool = False
    backed_up: bool = False
    installed: bool = False

    @property
    def staging(self) -> Path:
        return self.target.with_name(f"{self.target.name}.new-{os.getpid()}")

    @property
    def backup(self) -> Path:
        return self.target.with_name(f"{self.target.name}.old-{os.getpid()}")

    def stage(self) -> None:
        if self.backup.exists() or self.backup.is_symlink():
            raise AdminError(f"preserved runtime backup exists: {self.backup}")
        self.staging.mkdir()
        self.staged = True
        populate_runtime(self.staging)

    def swap(self) -> None:
        if self.target.exists():
            self.target.rename(self.backup)
            self.backed_up = True
        self.staging.rename(self.target)
        self.staged = False
        self.installed = True

    def restore(self) -> None:
        try:
            if self.installed:
                self.target.rename(self.staging)
                self.staged = True
                self.installed = False
            if self.backed_up:
                self.backup.rename(self.target)
                self.backed_up = False
        except OSError as exc:
            detail = (
                f"; previous runtime kept at {self.backup}" if self.backed_up else ""
            )
            raise AdminError(
                f"cannot restore runtime {self.target}: {exc}{detail}"
            ) from exc

    def discard_staging(self) -> None:
        if self.staged:
            remove_temporary_runtime(self.staging)

    def discard_backup(self) -> None:
        if self.backed_up:
            remove_temporary_runtime(self.backup)


def remove_temporary_runtime(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise AdminError(f"cannot remove temporary runtime {path}: {exc}") from exc


@dataclass
class RuntimeRefresh:
    path: Path
    config: dict[str, Any]
    repository: str
    previous_args: list[str]
    expected: dict[str, Any]
    runtime: RuntimeSwap

    def call(self, action: str, *args: str) -> dict[str, Any]:
        identifier = configured_automation_id(self.config)
        return orca_json(
            configured_orca(self.config), "automations", action, identifier, *args
        )


def runtime_refresh_plan() -> list[RuntimeRefresh]:
    plans: list[RuntimeRefresh] = []
    for config_path, config in installed_configs():
        if config.get("schema_version") != 3:
            raise AdminError(f"unsupported Autopilot schema at {config_path}")
        identifier = configured_automation_id(config)
        repository = config["repositories"][0]
        repository_id = repository.get("repository_id")
        if not isinstance(repository_id, str) or not repository_id:
            raise AdminError(
                f"Autopilot repository identity is missing at {config_path}"
            )
        paths = build_paths(repository_id)
        if config_path.resolve() != Path(paths["config"]).resolve():
            raise AdminError(
                f"Autopilot configuration is outside managed state: {config_path}"
            )
        previous = normalized_automation(
            orca_json(
                configured_orca(config),
                "automations",
                "show",
                identifier,
            )
        )
        if not previous.get("name"):
            raise AdminError(
                f"Autopilot Automation cannot be read back at {config_path}"
            )
        expected = expected_automation(config, config_path, bool(previous["enabled"]))
        plans.append(
            RuntimeRefresh(
                config_path,
                config,
                repository["repository"],
                automation_spec_arguments(previous),
                expected,
                RuntimeSwap(Path(paths["runtime"])),
            )
        )
    return plans


def runtime_matches_source(runtime: Path) -> bool:
    source = Path(__file__).resolve().parent
    return all(
        (runtime / name).is_file()
        and (runtime / name).read_bytes() == (source / name).read_bytes()
        for name in orca_platform.RUNTIME_FILES
    )


def refresh_runtimes(dry_run: bool = False) -> dict[str, Any]:
    plans = runtime_refresh_plan()
    repositories = [plan.repository for plan in plans]
    if dry_run:
        return {
            "status": "ready",
            "dry_run": True,
            "installations": len(plans),
            "repositories": repositories,
        }
    touched: list[RuntimeRefresh] = []
    try:
        for plan in plans:
            plan.runtime.stage()
        for plan in plans:
            touched.append(plan)
            plan.call("edit", "--disabled")
            close_coordinators(plan.config)
        for plan in plans:
            plan.runtime.swap()
        for plan in plans:
            plan.call("edit", *automation_spec_arguments(plan.expected))
            if plan.expected["enabled"]:
                coordinator = ensure_coordinator(plan.path)
                if coordinator.get("status") not in {"started", "running"}:
                    raise AdminError(
                        f"Autopilot coordinator did not restart for {plan.repository}"
                    )
        for plan in plans:
            actual = normalized_automation(plan.call("show"))
            if actual != plan.expected or not runtime_matches_source(
                plan.runtime.target
            ):
                raise AdminError(
                    f"Autopilot runtime verification failed for {plan.repository}"
                )
    except (AdminError, OSError, ValueError, KeyError) as exc:
        rollback_errors: list[str] = []

        def rollback(action: Callable[[], object]) -> None:
            try:
                action()
            except (AdminError, OSError, ValueError, KeyError) as rollback_exc:
                rollback_errors.append(str(rollback_exc))

        for plan in reversed(touched):
            rollback(lambda: plan.call("edit", "--disabled"))
            rollback(lambda: close_coordinators(plan.config))
        for plan in reversed(plans):
            rollback(plan.runtime.restore)
            rollback(plan.runtime.discard_staging)
        for plan in reversed(touched):
            rollback(lambda: plan.call("edit", *plan.previous_args))
            if (
                plan.expected["enabled"]
                and not plan.runtime.backed_up
                and not plan.runtime.installed
            ):
                rollback(lambda: ensure_coordinator(plan.path, pause_missing=False))
        suffix = (
            f"; rollback errors: {'; '.join(rollback_errors)}"
            if rollback_errors
            else ""
        )
        raise AdminError(
            f"Autopilot runtime refresh rolled back: {exc}{suffix}"
        ) from exc
    cleanup_errors: list[str] = []
    for plan in plans:
        try:
            plan.runtime.discard_backup()
        except AdminError as exc:
            cleanup_errors.append(str(exc))
    result = {
        "status": "refreshed",
        "dry_run": False,
        "installations": len(plans),
        "repositories": repositories,
    }
    if cleanup_errors:
        result["backup_cleanup_errors"] = cleanup_errors
    return result


def install(
    repo_path: Path,
    label: str,
    default_agent: str,
    allowed_agents: list[str],
    load: bool = True,
    *,
    agent_launch: dict[str, dict[str, str]] | None = None,
    work_type_launch: dict[str, dict[str, dict[str, str]]] | None = None,
    max_concurrent_workers: int = 3,
    max_attempts: int = 2,
    worker_timeout_seconds: int = 2700,
    heartbeat_timeout_seconds: int = 900,
    publication: str = "auto-merge",
    merge_method: str = "squash",
    pre_merge_commands: list[str] | None = None,
    require_ci: bool = True,
    worker_mode: str = "standard",
    expect_repository_id: str | None = None,
) -> dict[str, Any]:
    repo = repository_root(repo_path)
    login_result = command(["gh", "api", "user", "--jq", ".login"])
    if login_result.returncode:
        raise AdminError("GitHub CLI is not authenticated")
    allowed_agents = list(dict.fromkeys([default_agent, *allowed_agents]))
    metadata = repository_metadata(repo)
    if expect_repository_id is not None and metadata["id"] != expect_repository_id:
        raise AdminError(
            f"gh resolved {metadata['nameWithOwner']}, not the expected repository; "
            "nothing was changed"
        )
    paths = build_paths(metadata["id"])
    config_path = Path(paths["config"])
    previous_config = read_config(config_path) if config_path.exists() else {}
    orca = persisted_orca_cli(configured_orca(previous_config))
    config = build_config(
        repo,
        metadata,
        login_result.stdout.strip(),
        orca,
        label,
        paths,
        default_agent,
        allowed_agents,
        max_concurrent_workers=max_concurrent_workers,
        max_attempts=max_attempts,
        worker_timeout_seconds=worker_timeout_seconds,
        heartbeat_timeout_seconds=heartbeat_timeout_seconds,
        publication=publication,
        merge_method=merge_method,
        pre_merge_commands=pre_merge_commands,
        require_ci=require_ci,
        worker_mode=worker_mode,
    )
    if agent_launch is not None:
        config["orca"]["agent_launch"] = agent_launch
    elif "agent_launch" in previous_config.get("orca", {}):
        config["orca"]["agent_launch"] = previous_config["orca"]["agent_launch"]
    previous_orca = previous_config.get("orca", {})
    if work_type_launch is not None:
        config["orca"]["work_type_launch"] = work_type_launch
    elif "work_type_launch" in previous_orca:
        config["orca"]["work_type_launch"] = previous_orca["work_type_launch"]
    # Retained settings may be hand-edited, so validate both sources.
    orca_platform.validate_agent_launch(config["orca"].get("agent_launch", {}))
    orca_platform.validate_work_type_launch(config["orca"].get("work_type_launch", {}))
    if "pre_merge" in previous_config:
        config["pre_merge"] = previous_config["pre_merge"]
    config["policy"]["required_checks"] = previous_config.get("policy", {}).get(
        "required_checks", []
    )
    schedule_args = automation_arguments(config, config_path, enabled=load)
    identifier, previous = existing_automation(config, previous_config)
    previous_args = automation_spec_arguments(previous) if previous is not None else []
    marker_path = git_common_dir(repo) / "github-issue-autopilot.json"
    snapshot = file_snapshot([config_path, marker_path])
    label_created = ensure_label(metadata["nameWithOwner"], label)
    runtime = RuntimeSwap(Path(paths["runtime"]))
    runtime.target.parent.mkdir(parents=True, exist_ok=True)
    touched = False
    try:
        runtime.stage()
        if identifier is None:
            identifier = create_automation(config, config_path)
        touched = True
        record_automation(config, identifier)
        if previous is not None:
            orca_json(orca, "automations", "edit", identifier, "--disabled")
        close_coordinators(config)
        runtime.swap()
        atomic_write(
            config_path,
            (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode(),
        )
        orca_json(orca, "automations", "edit", identifier, *schedule_args)
        marker_value = {
            "schema_version": 3,
            "config": str(config_path),
            "label": label,
            "repository_id": metadata["id"],
            "repository": metadata["nameWithOwner"],
            "automation": config["automation"],
            "scheduler": {"backend": "orca-automation", "automation_id": identifier},
        }
        atomic_write(
            marker_path,
            (json.dumps(marker_value, ensure_ascii=False, indent=2) + "\n").encode(),
        )
        if load:
            coordinator = ensure_coordinator(config_path)
        else:
            coordinator = {"status": "disabled", "terminal": None}
        health = scheduler_health(config_path)
        if not health["configuration_matches"] or health["enabled"] != load:
            raise AdminError(
                "Orca Automation failed post-install verification: "
                + "; ".join(health["errors"])
            )
        if load and coordinator["status"] not in {"running", "started"}:
            raise AdminError(
                f"Autopilot coordinator did not start: {coordinator['status']}"
            )
    except (AdminError, OSError, ValueError, KeyError) as exc:
        rollback_errors: list[str] = []

        def rollback(action: Callable[[], object]) -> None:
            try:
                action()
            except (AdminError, OSError, ValueError, KeyError) as rollback_exc:
                rollback_errors.append(str(rollback_exc))

        if touched:
            rollback(
                lambda: orca_json(
                    orca,
                    "automations",
                    "edit",
                    configured_automation_id(config),
                    "--disabled",
                )
            )
            rollback(lambda: close_coordinators(config))
        rollback(runtime.restore)
        rollback(runtime.discard_staging)
        rollback(lambda: restore_files(snapshot))
        if touched:
            if previous is None:
                rollback(
                    lambda: orca_json(
                        orca, "automations", "remove", configured_automation_id(config)
                    )
                )
            else:
                rollback(
                    lambda: orca_json(
                        orca,
                        "automations",
                        "edit",
                        configured_automation_id(config),
                        *previous_args,
                    )
                )
                if (
                    previous["enabled"]
                    and not runtime.backed_up
                    and not runtime.installed
                ):
                    rollback(
                        lambda: ensure_coordinator(config_path, pause_missing=False)
                    )
        if label_created:
            rollback_errors.append(f"GitHub label {label} was created and remains")
        suffix = "; " + "; ".join(rollback_errors) if rollback_errors else ""
        raise AdminError(f"{exc}{suffix}") from exc
    result = {
        "status": "installed",
        "repository": metadata["nameWithOwner"],
        "label": label,
        "label_created": label_created,
        "config": str(config_path),
        "scheduler": "orca-automation",
        "automation_id": identifier,
        "automation_enabled": load,
        "coordinator": coordinator,
        "default_agent": default_agent,
        "allowed_agents": allowed_agents,
    }
    try:
        runtime.discard_backup()
    except AdminError as exc:
        result["backup_cleanup_errors"] = [str(exc)]
    return result


def marker(repo_path: Path) -> dict[str, Any]:
    repo = repository_root(repo_path)
    path = git_common_dir(repo) / "github-issue-autopilot.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AdminError("Autopilot is not configured for this repository") from exc


def run_watcher(
    repo_path: Path, operation: str, extra: list[str] | None = None
) -> dict[str, Any]:
    info = marker(repo_path)
    watcher = Path(__file__).resolve().with_name("issue_watcher.py")
    argv = [
        sys.executable,
        str(watcher),
        operation,
        "--config",
        info["config"],
        *(extra or []),
    ]
    result = command(argv)
    try:
        watcher_result = json.loads(result.stdout or result.stderr)
    except json.JSONDecodeError as exc:
        raise AdminError(
            result.stderr.strip()
            or result.stdout.strip()
            or "watcher returned invalid JSON"
        ) from exc
    if result.returncode and operation != "doctor":
        raise AdminError(
            (watcher_result.get("error") if isinstance(watcher_result, dict) else None)
            or result.stderr.strip()
            or "watcher command failed"
        )
    if not isinstance(watcher_result, dict) or watcher_result.get("status") == "error":
        raise AdminError(
            watcher_result.get("error", "watcher command failed")
            if isinstance(watcher_result, dict)
            else "watcher returned invalid JSON"
        )
    return watcher_result


def doctor(repo_path: Path) -> dict[str, Any]:
    info = marker(repo_path)
    scheduler = scheduler_health(Path(info["config"]))
    if not scheduler["exists"]:
        return {"ok": False, "scheduler": scheduler}
    result = dict(run_watcher(repo_path, "doctor"))
    result["scheduler"] = scheduler
    result["ok"] = bool(result.get("ok") and scheduler["ok"])
    return result


def list_installations() -> dict[str, Any]:
    installations: list[dict[str, Any]] = []
    for config_path, config in installed_configs():
        info = config_info(config_path, config)
        path = Path(str(info["repo_path"]))
        ledger = ledger_summary(
            Path(config.get("state_db", config_path.parent / "state.sqlite3"))
        )
        scheduler = scheduler_health(config_path)
        installations.append(
            {
                "repository": info["repository"],
                "repository_id": info["repository_id"],
                "repo_path": str(path),
                "git_root": exact_git_root(path),
                "automation_id": info["scheduler"].get("automation_id"),
                "automation_exists": scheduler["exists"],
                "automation_enabled": scheduler["enabled"],
                "issues": ledger["issues"],
                "unresolved": len(ledger["unresolved"]),
                "artifact_blockers": len(ledger["artifact_blockers"]),
            }
        )
    return {"status": "ok", "installations": installations}


def stop(
    repo_path: Path | None = None,
    repository: str | None = None,
    repository_id: str | None = None,
) -> dict[str, Any]:
    info = resolve_info(repo_path, repository, repository_id)
    config = read_config(Path(info["config"]))
    identifier = configured_automation_id(config)
    orca_json(configured_orca(config), "automations", "edit", identifier, "--disabled")
    close_coordinators(config)
    return {
        "status": "stopped",
        "repository": info["repository"],
        "state_preserved": True,
        "automation_id": identifier,
        "automation_enabled": False,
    }


def uninstall(
    repo_path: Path | None = None,
    repository: str | None = None,
    repository_id: str | None = None,
) -> dict[str, Any]:
    info = resolve_info(repo_path, repository, repository_id)
    config_path = Path(info["config"])
    config = read_config(config_path)
    configured = config["repositories"][0]
    configured_id = configured.get("repository_id")
    if not isinstance(configured_id, str) or not configured_id:
        raise AdminError("repository ID is required for safe uninstall")
    paths = build_paths(configured_id)
    active_root = Path(paths["root"])
    if (
        config_path.resolve() != Path(paths["config"]).resolve()
        or active_root.parent != state_root()
    ):
        raise AdminError(
            "configuration is outside the repository-isolated state directory"
        )

    identifier = configured_automation_id(config)
    stop(repository_id=configured_id)
    ledger = ledger_summary(Path(config["state_db"]))
    blockers = [*ledger["unresolved"], *ledger["artifact_blockers"]]
    if blockers:
        labels = ", ".join(
            f"#{item['issue_number']} ({item['status']})" for item in blockers
        )
        raise AdminError(f"uninstall blocked by unresolved attempts: {labels}")

    archive_parent = state_root() / "archives"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_path = archive_parent / f"{stamp}-{paths['key']}"
    if archive_path.exists():
        raise AdminError("archive destination already exists")
    runs = orca_json(configured_orca(config), "automations", "runs", "--id", identifier)
    atomic_write(
        active_root / "automation-runs.json",
        (json.dumps(runs, ensure_ascii=False, indent=2) + "\n").encode(),
    )
    archived_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    manifest = {
        "schema_version": 1,
        "archived_at": archived_at,
        "repository": configured["repository"],
        "repository_id": configured_id,
        "repo_path": configured["repo_path"],
        "automation_id": identifier,
        "ledger": ledger,
    }
    atomic_write(
        active_root / "archive-manifest.json",
        (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode(),
    )
    orca_json(configured_orca(config), "automations", "remove", identifier)

    marker_removed = False
    repo = Path(configured["repo_path"])
    if exact_git_root(repo):
        marker_path = git_common_dir(repo) / "github-issue-autopilot.json"
        try:
            marker_path.unlink(missing_ok=True)
            marker_removed = True
        except OSError:
            marker_removed = False
    archive_parent.mkdir(parents=True, exist_ok=True)
    os.replace(active_root, archive_path)
    return {
        "status": "uninstalled",
        "repository": configured["repository"],
        "automation_removed": True,
        "state_archived": True,
        "archive": str(archive_path),
        "marker_removed": marker_removed,
        "local_repository_removed": False,
    }


def selector_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--repo-path", type=Path)
    group.add_argument("--repository")
    group.add_argument("--repository-id")


def parse_agent_launch(
    models: list[str],
    efforts: list[str],
    clear: bool,
    prefix: str = "agent",
    target: str = "AGENT",
) -> dict[str, dict[str, str]] | None:
    if not (models or efforts or clear):
        return None
    if clear and (models or efforts):
        raise AdminError(
            f"--clear-{prefix}-launch cannot be combined with model or effort"
        )
    launch: dict[str, dict[str, str]] = {}
    for field, entries in (("model", models), ("effort", efforts)):
        for entry in entries:
            agent, separator, value = entry.partition("=")
            if not separator or not agent.strip() or not value.strip():
                raise AdminError(f"--{prefix}-{field} requires {target}=VALUE")
            launch.setdefault(agent.strip(), {})[field] = value.strip()
    return launch


def parse_work_type_launch(
    models: list[str], efforts: list[str], clear: bool
) -> dict[str, dict[str, dict[str, str]]] | None:
    flat = parse_agent_launch(models, efforts, clear, "work-type", "TYPE:AGENT")
    if flat is None:
        return None
    launch: dict[str, dict[str, dict[str, str]]] = {}
    for target, values in flat.items():
        work_type, _, agent = (part.strip() for part in target.partition(":"))
        if not work_type or not agent:
            raise AdminError(
                "--work-type-model and --work-type-effort require TYPE:AGENT=VALUE"
            )
        launch.setdefault(work_type, {}).setdefault(agent, {}).update(values)
    return launch


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(description=__doc__)
    commands = main.add_subparsers(dest="operation", required=True)
    install_parser = commands.add_parser("install")
    install_parser.add_argument("--repo-path", type=Path, default=Path.cwd())
    install_parser.add_argument(
        "--expect-repository-id",
        help="stop before any change if gh resolves a different repository",
    )
    install_parser.add_argument("--label", default="agent-ready")
    install_parser.add_argument(
        "--agent", default="codex", help="repository default Orca agent ID"
    )
    install_parser.add_argument(
        "--allow-agent",
        action="append",
        default=[],
        help="additional agent:<id> label override allowed for this repository",
    )
    install_parser.add_argument(
        "--agent-model", action="append", default=[], metavar="AGENT=MODEL"
    )
    install_parser.add_argument(
        "--agent-effort", action="append", default=[], metavar="AGENT=LEVEL"
    )
    install_parser.add_argument("--clear-agent-launch", action="store_true")
    install_parser.add_argument(
        "--work-type-model", action="append", default=[], metavar="TYPE:AGENT=MODEL"
    )
    install_parser.add_argument(
        "--work-type-effort", action="append", default=[], metavar="TYPE:AGENT=LEVEL"
    )
    install_parser.add_argument("--clear-work-type-launch", action="store_true")
    install_parser.add_argument(
        "--max-concurrent",
        type=int,
        default=3,
        help="maximum concurrent Orca workers (1-3)",
    )
    install_parser.add_argument(
        "--max-attempts",
        type=int,
        default=2,
        help="maximum automatic attempts per Issue",
    )
    install_parser.add_argument(
        "--worker-timeout",
        type=int,
        default=2700,
        help="hard timeout in seconds for a running Orca worker",
    )
    install_parser.add_argument(
        "--heartbeat-timeout",
        type=int,
        default=900,
        help="stall timeout in seconds without new worker output (0 disables)",
    )
    install_parser.add_argument(
        "--publication",
        choices=("auto-merge", "pr-only", "never"),
        default="auto-merge",
        help="post-verification flow: auto-merge (default), pr-only, or never",
    )
    install_parser.add_argument(
        "--merge-method",
        choices=("squash", "merge", "rebase"),
        default="squash",
        help="GitHub PR merge strategy for auto-merge",
    )
    install_parser.add_argument(
        "--pre-merge-command",
        action="append",
        default=[],
        help="verification command to run in the worktree before PR publication/merge",
    )
    install_parser.add_argument(
        "--no-require-ci",
        action="store_true",
        help="do not wait for GitHub PR status checks before auto-merging",
    )
    install_parser.add_argument(
        "--worker-mode",
        choices=("standard", "lite"),
        default="standard",
        help="worker execution profile: standard (default) or lite "
        "(single-session, no separate reviewer)",
    )
    install_parser.add_argument(
        "--disabled",
        action="store_true",
        help="create or update the Orca Automation without enabling it",
    )
    install_parser.add_argument(
        "--no-load", action="store_true", help="deprecated alias for --disabled"
    )
    for name in ("doctor", "status"):
        sub = commands.add_parser(name)
        sub.add_argument("--repo-path", type=Path, default=Path.cwd())
    commands.add_parser("list")
    stop_parser = commands.add_parser("stop")
    selector_arguments(stop_parser)
    uninstall_parser = commands.add_parser("uninstall")
    selector_arguments(uninstall_parser)
    refresh = commands.add_parser("refresh-runtimes")
    refresh.add_argument("--all", action="store_true", required=True)
    refresh.add_argument("--dry-run", action="store_true")
    ensure = commands.add_parser("ensure")
    ensure.add_argument("--config", type=Path, required=True)
    precheck = commands.add_parser("automation-precheck")
    precheck.add_argument("--config", type=Path, required=True)
    retry = commands.add_parser("retry")
    retry.add_argument("--repo-path", type=Path, default=Path.cwd())
    retry.add_argument("--issue-url", required=True)
    retry.add_argument("--discard-worktree", action="store_true")
    discard = commands.add_parser("discard")
    discard.add_argument("--repo-path", type=Path, default=Path.cwd())
    discard.add_argument("--issue-url", required=True)
    accept = commands.add_parser("accept")
    accept.add_argument("--repo-path", type=Path, default=Path.cwd())
    accept.add_argument("--issue-url", required=True)
    accept.add_argument("--target-branch", required=True)
    prune = commands.add_parser("prune")
    prune.add_argument("--repo-path", type=Path, default=Path.cwd())
    prune.add_argument("--older-than-hours", type=float, default=24.0)
    prune.add_argument("--dry-run", action="store_true")
    return main


def main() -> int:
    args = parser().parse_args()
    try:
        if args.operation == "install":
            result = install(
                args.repo_path,
                args.label,
                args.agent,
                args.allow_agent,
                not (args.disabled or args.no_load),
                agent_launch=parse_agent_launch(
                    args.agent_model, args.agent_effort, args.clear_agent_launch
                ),
                work_type_launch=parse_work_type_launch(
                    args.work_type_model,
                    args.work_type_effort,
                    args.clear_work_type_launch,
                ),
                max_concurrent_workers=args.max_concurrent,
                max_attempts=args.max_attempts,
                worker_timeout_seconds=args.worker_timeout,
                heartbeat_timeout_seconds=args.heartbeat_timeout,
                publication=args.publication,
                merge_method=args.merge_method,
                pre_merge_commands=args.pre_merge_command,
                require_ci=not args.no_require_ci,
                worker_mode=args.worker_mode,
                expect_repository_id=args.expect_repository_id,
            )
        elif args.operation == "ensure":
            result = ensure_coordinator(args.config)
        elif args.operation == "automation-precheck":
            result = automation_precheck(args.config)
        elif args.operation == "list":
            result = list_installations()
        elif args.operation == "stop":
            result = stop(args.repo_path, args.repository, args.repository_id)
        elif args.operation == "uninstall":
            result = uninstall(args.repo_path, args.repository, args.repository_id)
        elif args.operation == "refresh-runtimes":
            result = refresh_runtimes(args.dry_run)
        elif args.operation == "doctor":
            result = doctor(args.repo_path)
        elif args.operation == "status":
            result = run_watcher(args.repo_path, args.operation)
        elif args.operation == "retry":
            extra = ["--issue-url", args.issue_url]
            if args.discard_worktree:
                extra.append("--discard-worktree")
            result = run_watcher(args.repo_path, "retry", extra)
        elif args.operation == "discard":
            result = run_watcher(
                args.repo_path, "discard", ["--issue-url", args.issue_url]
            )
        elif args.operation == "prune":
            extra = ["--older-than-hours", str(args.older_than_hours)]
            if args.dry_run:
                extra.append("--dry-run")
            result = run_watcher(args.repo_path, "prune", extra)
        else:
            result = run_watcher(
                args.repo_path,
                "accept",
                ["--issue-url", args.issue_url, "--target-branch", args.target_branch],
            )
    except (AdminError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(
            json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    if args.operation == "automation-precheck":
        return 0 if result.get("run_automation") else 1
    return 2 if args.operation == "doctor" and not result.get("ok") else 0


def _utf8_output() -> None:
    # Piped output on Windows uses a legacy code page that cannot encode the UI text.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _utf8_output()
    raise SystemExit(main())
