"""Process fixture for GitHub release verification and commit-specific PR gates."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any


def _response(reply: Any, state: Path) -> int:
    options = {"exit_code", "stdout", "sleep", "next_head"}
    if isinstance(reply, dict) and reply.keys() & options:
        time.sleep(float(reply.get("sleep", 0)))
        if "next_head" in reply:
            state.write_text(json.dumps(reply["next_head"]), encoding="utf-8")
        stdout = reply.get("stdout")
        status = int(reply.get("exit_code", 0))
    else:
        stdout, status = reply, 0
    if stdout is not None:
        print(stdout if isinstance(stdout, str) else json.dumps(stdout))
    return status


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent
    scenario = json.loads((root / "gh-scenario.json").read_text(encoding="utf-8"))
    with (root / "gh-calls.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps({"argv": argv}), file=stream)

    state = root / "gh-state.json"
    current_head = (json.loads(state.read_text(encoding="utf-8")) if state.exists()
                    else scenario.get("current_head"))
    command = " ".join(argv[:2])
    if command == "pr merge" and "--match-head-commit" in argv:
        index = argv.index("--match-head-commit") + 1
        if index == len(argv) or argv[index] != current_head:
            print("Head commit no longer matches", file=sys.stderr)
            return 1

    if len(argv) > 1 and argv[0] == "api":
        parts = argv[1].removeprefix("/").split("/")
        if len(parts) == 6 and parts[0] == "repos" and parts[3] == "commits":
            sha, endpoint = parts[4:]
            if endpoint in {"check-runs", "status"}:
                results = scenario.get("checks", {}).get(sha, {})
                if endpoint in results:
                    return _response(results[endpoint], state)
    keys = (" ".join(argv[:3]), command, argv[0]) if argv else ()
    for key in keys:
        if key in scenario:
            return _response(scenario[key], state)
    if command == "pr view" and current_head is not None:
        return _response({"headRefOid": current_head}, state)
    if command == "pr merge":
        return 0
    print(f"No fixture for {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
