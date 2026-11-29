"""Shared loaders and executable test doubles for the Python scripts."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping
from importlib.machinery import SourceFileLoader
from pathlib import Path, PurePosixPath
from typing import Any

REMOTE_ROOT = PurePosixPath("/srv/orca-fixture/repo")
LOCAL_ROOT = Path(tempfile.gettempdir()) / "orca-fixture" / "repo"
_HERE = Path(__file__).resolve().parent


def load_script(path: Path | str, name: str) -> Any:
    source = Path(path).resolve()
    if not source.is_file():
        raise ImportError(f"Cannot load {name} from {source}")
    loader = SourceFileLoader(name, str(source))
    spec = importlib.util.spec_from_file_location(name, source, loader=loader)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {name} from {source}")
    sys.path.insert(0, str(source.parent))
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
        raise
    return module


def make_launcher(tmp: Path, name: str, script: Path) -> str:
    """Windows .cmd shims accept arguments without double quotes or percent signs."""
    tmp.mkdir(parents=True, exist_ok=True)
    path = tmp / (f"{name}.cmd" if os.name == "nt" else name)
    if os.name == "nt":
        content = f'@"{sys.executable}" "{script.resolve()}" %*\n'
    else:
        content = f"#!{sys.executable}\n" + script.read_text(encoding="utf-8")
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)
    if os.name != "nt":
        path.chmod(0o755)
    return str(path.resolve())


class _FakeCLI:
    def __init__(self, tmp: Path, name: str, script: str) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        source = tmp / script
        shutil.copyfile(_HERE / script, source)
        self.cli = make_launcher(tmp, name, source)
        self._scenario = tmp / f"{name}-scenario.json"
        self._log = tmp / f"{name}-calls.jsonl"

    def calls(self) -> list[dict[str, Any]]:
        if not self._log.exists():
            return []
        lines = self._log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def set(self, scenario: Mapping[str, Any]) -> None:
        self._scenario.write_text(json.dumps(dict(scenario)), encoding="utf-8")


class FakeOrca(_FakeCLI):
    """Map commands to fixture envelopes or exit_code/stdout response specs."""

    def __init__(
        self, tmp: Path, scenario: Mapping[str, Any], host: str = "server-a",
    ) -> None:
        super().__init__(tmp, "orca", "fake_orca_cli.py")
        self.host = host
        self.set(scenario)

    def set(self, scenario: Mapping[str, Any]) -> None:
        super().set({"host": self.host, "responses": dict(scenario)})


class FakeGh(_FakeCLI):
    """Map commands to responses, or set current_head and checks keyed by commit SHA."""

    def __init__(self, tmp: Path, scenario: Mapping[str, Any]) -> None:
        super().__init__(tmp, "gh", "fake_gh.py")
        self.set(scenario)

    def set(self, scenario: Mapping[str, Any]) -> None:
        super().set(scenario)
        self._scenario.with_name("gh-state.json").unlink(missing_ok=True)
