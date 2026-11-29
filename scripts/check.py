"""Run the full cross-platform gate or the checks owned by one migration unit."""

from __future__ import annotations

import argparse
import io
import json
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "orca-plugin"
RUFF_VERSION = "0.17.6"
PYRIGHT = ["npx", "--yes", "pyright@1.1.414"]
UNITTEST = [sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests"]
TSC = ["bun", "x", "tsc", "-p", "tsconfig.json", "--pretty", "false"]
BUN_INSTALL = ["bun", "install", "--frozen-lockfile"]
UNIT_IDS = ("U1", "U2", "U3", "U4", "U5a", "U5b", "U7a", "U7b")


def _run(
    command: Sequence[str],
    assess: Callable[[int, str], int] | None = None,
    *,
    cwd: Path = ROOT,
) -> int:
    executable = shutil.which(command[0])
    output = ""
    try:
        if executable is None:
            raise FileNotFoundError(command[0])
        result = subprocess.run(
            [executable, *command[1:]],
            cwd=cwd,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        exit_code = result.returncode
        output = result.stdout
        if assess:
            gate_code = assess(exit_code, output)
        else:
            gate_code = exit_code
    except OSError as exc:
        exit_code = gate_code = 1
        output = f"Cannot run {command[0]}: {exc}\n"
    gate = f" (gate exit {gate_code})" if gate_code != exit_code else ""
    print(f"{shlex.join(command)} -> exit {exit_code}{gate}", flush=True)
    if output:
        print(output.rstrip(), flush=True)
    return gate_code


def _nonempty_unittest(code: int, output: str) -> int:
    pattern = r"^Ran [1-9][0-9]* tests? in "
    if code == 0 and not re.search(pattern, output, re.MULTILINE):
        print("No unittest cases ran", flush=True)
        return 1
    return code


def _no_pyright_diagnostics(code: int, output: str) -> int:
    summary = re.search(r"^0 errors, 0 warnings,", output, re.MULTILINE)
    return code or (0 if summary else 1)


def _owned_tsc(ts_paths: list[str]) -> int:
    if not (PLUGIN / "node_modules").is_dir():
        print("SKIPPED tsc (orca-plugin/node_modules is missing) -> exit 0", flush=True)
        return 0
    if status := _run(BUN_INSTALL, cwd=PLUGIN):
        return status
    owned = {(ROOT / path).resolve() for path in ts_paths}

    def assess(code: int, output: str) -> int:
        diagnostics = re.findall(
            r"^(.+?)\(\d+,\d+\):\s*(?:error|warning) TS\d+:", output, re.MULTILINE
        )
        for diagnostic in diagnostics:
            path = Path(diagnostic)
            if (PLUGIN / path).resolve() in owned or (ROOT / path).resolve() in owned:
                return 1
        global_diagnostic = re.search(r"^error TS\d+:", output, re.MULTILINE)
        return code if code and not diagnostics and not global_diagnostic else 0

    return _run(TSC, assess, cwd=PLUGIN)


def _ruff(paths: list[str], *, optional: bool) -> int:
    if shutil.which("ruff") is None:
        if optional:
            print("SKIPPED ruff (not installed) -> exit 0", flush=True)
            return 0
        print(
            f"ruff -> exit 1 (not installed, run python -m pip install ruff=="
            f"{RUFF_VERSION})",
            flush=True,
        )
        return 1
    return _run(["ruff", "check", *paths])


def _unit(unit_id: str) -> int:
    manifest = ROOT / "tests" / "fixtures" / "ownership.json"
    try:
        with manifest.open(encoding="utf-8") as stream:
            manifest_data = json.load(stream)
        unit = manifest_data[unit_id]
    except (OSError, ValueError, KeyError) as exc:
        print(f"Read {manifest} for {unit_id} -> exit 1 ({exc})", flush=True)
        return 1
    gates: list[str] = [row["path"] for row in unit["gate_test_files"]]
    owned: list[str] = [row["path"] for row in unit["owned_paths"]]
    py_paths = [p for p in owned if p.endswith(".py") or p == "scripts/orca-autopilot"]
    ts_paths = [p for p in owned if p.endswith(".ts")]

    statuses = []
    for path in gates:
        if path.endswith(".py"):
            command = [*UNITTEST, "-p", Path(path).name]
            statuses.append(_run(command, _nonempty_unittest))
    ts_tests = [path for path in gates if path.endswith(".ts")]
    if ts_tests:
        missing = [path for path in ts_tests if not (ROOT / path).is_file()]
        if missing:
            print(
                f"bun test -> exit 1 (missing gate files: {', '.join(missing)})",
                flush=True,
            )
            statuses.append(1)
        else:
            statuses.append(_run(["bun", "test", *ts_tests]))
    if py_paths:
        statuses.append(_run([*PYRIGHT, *py_paths], _no_pyright_diagnostics))
    if ts_paths:
        statuses.append(_owned_tsc(ts_paths))
    scan = [*UNITTEST, "-p", "test_portability_scan.py", "-k", f"test_{unit_id}"]
    statuses.append(_run(scan, _nonempty_unittest))
    if py_paths:
        statuses.append(_ruff(py_paths, optional=True))
    return next((status for status in statuses if status), 0)


def _full() -> int:
    python_checks = ((UNITTEST, _nonempty_unittest), (PYRIGHT, _no_pyright_diagnostics))
    for command, assess in python_checks:
        if status := _run(command, assess):
            return status
    if status := _ruff([".", "scripts/orca-autopilot"], optional=False):
        return status
    for command in (BUN_INSTALL, TSC):
        if status := _run(command, cwd=PLUGIN):
            return status
    return _run(["bun", "test", "orca-plugin/src"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unit", choices=UNIT_IDS)
    args = parser.parse_args()
    return _unit(args.unit) if args.unit else _full()


def _utf8_output() -> None:
    # Piped output on Windows uses a legacy code page that cannot encode the UI text.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _utf8_output()
    sys.exit(main())
