"""Platform boundary for commands issued by an Orca runtime."""

from __future__ import annotations

import ctypes
import ntpath
import os
import posixpath
import re
import shlex
import socket
import sys
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

IS_WINDOWS = sys.platform == "win32"
PathStyle = Literal["posix", "windows"]
RUNTIME_FILES: tuple[str, ...] = (
    "autopilot_admin.py",
    "issue_watcher.py",
    "orca_platform.py",
)


COORDINATOR_LOCK_FILENAME = "coordinator.lock"
PI_EFFORTS = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
WORK_TYPES = (
    "issue-repair",
    "pr-conflict",
    "issue-handoff",
    "local-dev",
    "branch-sync",
)


def validate_agent_launch(value: object, name: str = "orca.agent_launch") -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    for agent, launch in value.items():
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError(f"{name} keys must be non-empty agent IDs")
        field = f"{name}.{agent}"
        if not isinstance(launch, dict):
            raise ValueError(f"{field} must be an object")
        model = launch.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"{field}.model must be a non-empty string")
        if agent == "pi" and not re.fullmatch(r"[^/\s]+/[^/\s]+(?:/[^/\s]+)*", model):
            raise ValueError(f"{field}.model must use provider/id format")
        if "effort" in launch:
            effort = launch["effort"]
            if not isinstance(effort, str) or not effort.strip():
                raise ValueError(f"{field}.effort must be a non-empty string")
            if agent == "pi" and effort not in PI_EFFORTS:
                levels = ", ".join(sorted(PI_EFFORTS))
                raise ValueError(f"{field}.effort must be one of {levels}")


def validate_work_type_launch(value: object) -> None:
    if not isinstance(value, dict):
        raise ValueError("orca.work_type_launch must be an object")
    for work_type, launch in value.items():
        if work_type not in WORK_TYPES:
            known = ", ".join(WORK_TYPES)
            raise ValueError(
                f"orca.work_type_launch.{work_type} is unknown; use one of {known}"
            )
        validate_agent_launch(launch, f"orca.work_type_launch.{work_type}")


class UnsafeCommandArgument(ValueError):
    """An argument cannot safely appear in a Windows scheduled command."""


def scheduled_command(argv: Sequence[str]) -> str:
    if not IS_WINDOWS:
        return shlex.join(argv)

    quoted = []
    for arg in argv:
        if any(char in arg for char in '"%!\r\n\x00'):
            raise UnsafeCommandArgument(
                "Unsafe character in Windows scheduled command argument"
            )
        # The native argv parser consumes a backslash before the closing quote.
        trailing = len(arg) - len(arg.rstrip("\\"))
        quoted.append('"' + arg + "\\" * trailing + '"')
    return " ".join(quoted)


def shell_argv(command: str) -> list[str]:
    if IS_WINDOWS:
        return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/s", "/c", command]
    return ["/bin/sh", "-c", command]


def process_alive(pid: int) -> bool | None:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (OSError, OverflowError):
            return None
        return True

    if pid > 0xFFFFFFFF:
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER indicates an absent process.
        return False if ctypes.get_last_error() == 87 else None
    try:
        status = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(status)):
            return None
        return status.value == 259  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(handle)


def try_lock(path: Path) -> BinaryIO | None:
    """Lock path until the returned handle closes; the OS frees it on process death."""
    handle = path.open("a+b")
    try:
        if sys.platform == "win32":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        handle.close()
        return None
    except OSError:
        handle.close()
        raise
    return handle


def resolve_orca_cli(configured: str | None) -> str:
    return (
        os.environ.get("ORCA_CLI_COMMAND")
        or configured
        or ("orca-ide" if sys.platform.startswith("linux") else "orca")
    )


def host_identity() -> str:
    return f"{socket.gethostname()}|{sys.platform}"


@dataclass(frozen=True)
class OrcaTarget:
    cli: str
    path_style: PathStyle

    def argv(self, *args: str) -> list[str]:
        return [self.cli, *args, "--json"]

    def env(self, base: Mapping[str, str]) -> dict[str, str]:
        return {
            key: value
            for key, value in base.items()
            if key.upper() not in {"ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE"}
        }


@dataclass(frozen=True)
class WorktreeId:
    repo_id: str
    path: str

    @classmethod
    def parse(cls, value: str) -> WorktreeId:
        repo_id, sep, path = value.partition("::")
        if not sep:
            raise ValueError("worktree ID must contain '::'")
        return cls(repo_id, path)


def same_path(a: str, b: str, style: PathStyle) -> bool:
    if style == "windows":
        left = ntpath.normcase(ntpath.normpath(a))
        return left == ntpath.normcase(ntpath.normpath(b))
    return posixpath.normpath(a) == posixpath.normpath(b)
