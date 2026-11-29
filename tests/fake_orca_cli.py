"""Process fixture for Orca JSON calls and host-local automation lifecycle."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Union

_GLOBAL = {"--help", "--json", "--environment", "--pairing-code"}
_AUTOMATION = {
    "--agent", "--base-branch", "--by", "--day", "--disabled", "--effort", "--enabled",
    "--extra-agent-args", "--fresh-session", "--host", "--missed-run-grace-minutes",
    "--model", "--name", "--on", "--once", "--precheck", "--precheck-timeout",
    "--project",
    "--project-host-setup", "--prompt", "--provider", "--repo", "--results-to",
    "--reuse-session", "--runs-in", "--schedule", "--setup", "--source-context",
    "--time", "--timezone", "--trigger",
    "--workspace", "--workspace-mode",
}
_ALLOWED_FLAGS = {
    "automations create": _AUTOMATION | {"--bot", "--item"},
    "automations edit": _AUTOMATION | {"--id"},
    "automations show": {"--id"},
    "automations remove": {"--id"},
    "automations list": set(),
}
_SWITCHES = {"--help", "--json", "--enabled", "--disabled", "--once", "--reuse-session",
             "--fresh-session"}
_NUMBERS = {"--precheck-timeout", "--missed-run-grace-minutes"}
FlagValue = Union[str, bool, int]


def _error(code: str, message: str, status: int = 1) -> int:
    envelope = {
        "id": "fixture", "ok": False, "error": {"code": code, "message": message},
        "_meta": {"runtimeId": "fixture-runtime"},
    }
    print(json.dumps(envelope))
    return status


def _success(result: dict[str, Any]) -> int:
    print(json.dumps({"id": "fixture", "ok": True, "result": result,
                      "_meta": {"runtimeId": "fixture-runtime"}}))
    return 0


def _flags(args: list[str], allowed: set[str]) -> dict[str, FlagValue]:
    flags: dict[str, FlagValue] = {}
    tokens = iter(args)
    for token in tokens:
        name, sep, value = token.partition("=")
        if name not in allowed:
            raise ValueError(f"Unknown flag: {name}")
        if not sep:
            if name in _SWITCHES:
                flags[name] = True
                continue
            argument = next(tokens, None)
            if argument is None or argument.startswith("--"):
                raise ValueError(f"Missing argument: {name}")
            value = argument
        if name in _NUMBERS:
            try:
                flags[name] = int(value)
            except ValueError as exc:
                raise ValueError(f"Expected number: {name}") from exc
        else:
            flags[name] = value
    return flags


def _automation(
    root: Path, host: str, command: str, positional: list[str],
    flags: dict[str, FlagValue],
) -> int:
    state = root / "orca-automations.json"
    stored = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    hosts = stored.setdefault("hosts", {})
    rows: dict[str, dict[str, Any]] = hosts.setdefault(host, {})
    action = command.split()[1]
    identifier = str(flags.get("--id", positional[0] if positional else ""))
    if action == "list":
        return _success({"automations": list(rows.values())})
    if action == "create":
        # Keep ids distinct even after a deletion and across host stores.
        next_id = stored.get("next_id", 1)
        stored["next_id"] = next_id + 1
        identifier = f"automation-{next_id}"
        rows[identifier] = {"id": identifier, "enabled": True}
    elif identifier not in rows:
        return _error("not_found", f"Automation {identifier} is absent on {host}")
    if action == "show":
        return _success({"automation": rows[identifier]})
    row = rows[identifier]
    if action == "remove":
        del rows[identifier]
    else:
        for name, value in flags.items():
            if name in {"--enabled", "--disabled"}:
                row["enabled"] = name == "--enabled"
            elif name in {"--reuse-session", "--fresh-session"}:
                row["reuseSession"] = name == "--reuse-session"
            elif name in {"--trigger", "--schedule"}:
                row["trigger"] = value
            elif name not in _GLOBAL | {"--id"}:
                key = name[2:].split("-")
                field = key[0] + "".join(word.capitalize() for word in key[1:])
                row[field] = value
    state.write_text(json.dumps(stored), encoding="utf-8")
    return _success({"automation": row})


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent
    settings = json.loads((root / "orca-scenario.json").read_text(encoding="utf-8"))
    host = os.environ.get("FAKE_ORCA_HOST") or str(settings["host"])
    flags_start = (i for i, arg in enumerate(argv) if arg.startswith("--"))
    first_flag = next(flags_start, len(argv))
    words = argv[:first_flag]
    key = " ".join(words)
    command = " ".join(words[:2])
    env_names = ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE")
    env = {name: os.environ.get(name) for name in env_names}
    call = {"argv": argv, "key": key, "host": host, "env": env}
    with (root / "orca-calls.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(call), file=stream)

    flags = {}
    if command in _ALLOWED_FLAGS:
        try:
            flags = _flags(argv[first_flag:], _GLOBAL | _ALLOWED_FLAGS[command])
        except ValueError as exc:
            return _error("invalid_argument", str(exc), 2)

    responses = settings["responses"]
    reply = responses.get(key, responses.get(command))
    if reply == "remote_runtime_unavailable":
        return _error("remote_runtime_unavailable", "Fixture runtime unavailable")
    if reply is not None:
        envelope = reply.get("stdout", reply)
        exit_code = int(reply.get("exit_code", 0 if envelope.get("ok", True) else 1))
        print(json.dumps(envelope))
        return exit_code
    if command in _ALLOWED_FLAGS:
        return _automation(root, host, command, words[2:], flags)
    return _error("invalid_argument", f"No fixture for {key}", 2)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
