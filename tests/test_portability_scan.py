"""Auxiliary portability checks, scoped to the files each migration unit owns."""

from __future__ import annotations

import ast
import json
import re
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests" / "fixtures" / "ownership.json"
UPSTREAM = "Niall-Young/orca-autopilot"
UNIT_IDS = {"U1", "U2", "U3", "U4", "U5a", "U5b", "U7a", "U7b"}
FORBIDDEN = {
    "macOS scheduler": r"\b(?:launchctl|LaunchAgents|plistlib)\b",
    "os.getuid": r"\bos\.getuid\b",
    "shell=True": r"\bshell\s*=\s*True\b",
    "absolute temporary directory": r"(?<![\w/])/tmp\b",
    "hardcoded home or drive path": r"(?i:C:\\)|/home/",
    "command -v": r"\bcommand\s+-v\b",
    "list2cmdline": r"\blist2cmdline\b",
}
# Only literal-looking Node uses count. Variables such as `for node in ...` are valid.
NODE_LITERAL = re.compile(r"(?:['\"`]\s*node\s+|[;&|]\s*node\s+|\bthen\s+node\s+)")
WINDOWS_LITERAL = r"['\"](?:nt|win32)['\"]"
WINDOWS_EXPR = r"(?:os\.name|sys\.platform|process\.platform)"
TS_GUARD = re.compile(
    r"\bif\s*\(\s*(?:(?P<positive>isWindows|IS_WINDOWS)|"
    rf"(?P<negative>!\s*(?:isWindows|IS_WINDOWS))|{WINDOWS_EXPR}\s*"
    rf"(?P<op>===|!==|==|!=)\s*{WINDOWS_LITERAL})\s*\)\s*\{{"
)
TS_BRACES = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|"
    r'"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|[{}]'
)


def _manifest() -> dict[str, Any]:
    with MANIFEST.open(encoding="utf-8") as stream:
        return json.load(stream)


def _windows_condition(test: ast.expr) -> bool | None:
    """Return the condition's value on Windows when it identifies the platform."""
    if isinstance(test, ast.Name) and test.id == "IS_WINDOWS":
        return True
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _windows_condition(test.operand)
        return None if value is None else not value
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, right = test.left, test.comparators[0]
        left_name = ast.unparse(left)
        if (left_name, getattr(right, "value", None)) in {
            ("os.name", "nt"),
            ("sys.platform", "win32"),
        }:
            if isinstance(test.ops[0], ast.Eq):
                return True
            if isinstance(test.ops[0], ast.NotEq):
                return False
    return None


def _guarded_python_symlinks(source: str) -> set[int]:
    guarded: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.If):
            continue
        on_windows = _windows_condition(node.test)
        if on_windows is None:
            continue
        for statement in node.orelse if on_windows else node.body:
            for child in ast.walk(statement):
                if isinstance(child, ast.Attribute) and child.attr == "symlink_to":
                    guarded.add(child.lineno)
    return guarded


def _block_end(source: str, start: int) -> int:
    depth = 0
    for match in TS_BRACES.finditer(source, start):
        if match[0] == "{":
            depth += 1
        elif match[0] == "}":
            depth -= 1
            if depth == 0:
                return match.start()
    return start


def _guarded_ts_symlinks(source: str) -> set[int]:
    guarded: set[int] = set()
    for match in TS_GUARD.finditer(source):
        start = match.end() - 1
        end = _block_end(source, start)
        if not (match["negative"] or (match["op"] or "").startswith("!")):
            alternate = re.match(r"\s*else\s*\{", source[end + 1 :])
            if alternate is None:
                continue
            start = end + alternate.end()
            end = _block_end(source, start)
        for current in re.finditer(r"\bsymlinkSync\s*\(", source[start:end]):
            guarded.add(source.count("\n", 0, start + current.start()) + 1)
    return guarded


def _scan(path: str, source: str) -> list[str]:
    patterns = FORBIDDEN.copy()
    if path != "github-issue-autopilot/scripts/orca_platform.py":
        patterns["os.kill"] = r"\bos\.kill\s*\("
    if path.startswith("tests/") or path.endswith(".test.ts"):
        patterns["hardcoded shell"] = r"/bin/sh\b"
    if path.endswith(".ts"):
        patterns["Python command literal"] = r"['\"]python3['\"]"
        patterns["POSIX null device"] = r"/dev/null\b"
    if not path.endswith("/platform.ts"):
        patterns["xdg-open"] = r"\bxdg-open\b"
    if path.endswith(".ts"):
        symlink = r"\bsymlinkSync\s*\("
        guarded = _guarded_ts_symlinks(source) if re.search(symlink, source) else set()
    elif path.endswith(".py") or path == "scripts/orca-autopilot":
        symlink = r"\.symlink_to\s*\("
        guarded = (
            _guarded_python_symlinks(source) if re.search(symlink, source) else set()
        )
    else:
        symlink, guarded = None, set()

    findings = []
    for line_number, line in enumerate(source.splitlines(), 1):
        names = [name for name, pattern in patterns.items() if re.search(pattern, line)]
        attribution = path == "README.md" and line == f"Upstream: {UPSTREAM}"
        if UPSTREAM in line and not attribution:
            names.append("upstream repository")
        if NODE_LITERAL.search(line) or re.search(r"\bwhich\(['\"]node['\"]\)", line):
            names.append("Node runner")
        if symlink and re.search(symlink, line) and line_number not in guarded:
            names.append("unguarded symlink")
        if names:
            findings.append(f"{path}:{line_number}: {', '.join(names)}")
    return findings


class PortabilityScan(unittest.TestCase):
    def _scan_unit(self, unit_id: str) -> None:
        unit = _manifest()[unit_id]
        findings = []
        for entry in unit["owned_paths"]:
            relative = entry["path"]
            path = ROOT / relative
            if entry["new"] and not unit["merged"] and not path.exists():
                continue
            findings.extend(_scan(relative, path.read_text(encoding="utf-8")))
        self.assertFalse(findings, "\n" + "\n".join(findings))

    def test_U1(self) -> None:
        self._scan_unit("U1")

    def test_U2(self) -> None:
        self._scan_unit("U2")

    def test_U3(self) -> None:
        self._scan_unit("U3")

    def test_U4(self) -> None:
        self._scan_unit("U4")

    def test_U5a(self) -> None:
        self._scan_unit("U5a")

    def test_U5b(self) -> None:
        self._scan_unit("U5b")

    def test_U7a(self) -> None:
        self._scan_unit("U7a")

    def test_U7b(self) -> None:
        self._scan_unit("U7b")

    def test_ownership_manifest(self) -> None:
        manifest = _manifest()
        self.assertEqual(set(manifest), UNIT_IDS)
        owners: dict[tuple[bool, str], str] = {}
        for unit_id, unit in manifest.items():
            dependency = unit["dependency"]
            others = manifest.keys() - {unit_id}
            self.assertTrue(dependency is None or dependency in others)
            self.assertTrue(unit["base_ref"])
            self.assertIsInstance(unit["merged"], bool)
            unit_paths = {entry["path"]: entry["new"] for entry in unit["owned_paths"]}
            self.assertEqual(len(unit_paths), len(unit["owned_paths"]))
            upstream_paths = manifest[dependency]["owned_paths"] if dependency else []
            gate_paths = {entry["path"]: entry["new"] for entry in upstream_paths}
            gate_paths.update(unit_paths)
            for entry in unit["gate_test_files"]:
                path = entry["path"]
                self.assertIn(path, gate_paths)
                self.assertEqual(entry["new"], gate_paths[path])
                pending = entry["new"] and not unit["merged"]
                self.assertTrue((ROOT / path).is_file() or pending)
            for path, new in unit_paths.items():
                with self.subTest(unit=unit_id, path=path):
                    self.assertIsInstance(new, bool)
                    pending = new and not unit["merged"]
                    self.assertTrue((ROOT / path).is_file() or pending)
                    key = dependency is not None, path
                    self.assertNotIn(key, owners, f"Already owned by {owners.get(key)}")
                    owners[key] = unit_id

    def test_release_workflow_pins(self) -> None:
        directory = ROOT / ".github" / "workflows"
        if not (directory / "ci.yml").is_file():
            self.skipTest("P2 creates ci.yml and pins the existing release workflow")
        uses = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)", re.MULTILINE)
        permissions_write = re.compile(
            r"^permissions:\s*(?:write-all|\{[^}]*contents:\s*write)"
        )
        for path in sorted(directory.glob("*.yml")):
            with self.subTest(workflow=path.name):
                lines = path.read_text(encoding="utf-8").splitlines()
                in_top_permissions = False
                for line in lines:
                    if re.match(r"^\w", line):
                        in_top_permissions = line.startswith("permissions:")
                        self.assertIsNone(permissions_write.search(line))
                    if in_top_permissions:
                        self.assertNotRegex(line, r"^\s+contents:\s*write\b")
                    if match := uses.match(line):
                        target = match[1].strip("'\"")
                        # Local reusable workflows run from the same commit.
                        if not target.startswith("./"):
                            self.assertRegex(target, r"@[0-9a-f]{40}$")
                    if path.name == "release.yml":
                        code = line.split("#", 1)[0]
                        self.assertNotRegex(code, r"\bworkflow_dispatch\b")

    def test_release_source(self) -> None:
        path = ROOT / "github-issue-workflow-update" / "release-source.json"
        with path.open(encoding="utf-8") as stream:
            source = json.load(stream)
        repository = source["repository"]
        if repository is not None:
            self.assertRegex(repository, r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
            self.assertNotEqual(repository.casefold(), UPSTREAM.casefold())
        self.assertEqual(source["signer_workflow"], ".github/workflows/release.yml")

    def test_text_io_declares_encoding(self) -> None:
        # Without encoding=, Windows reads text with the locale code page (e.g. cp950).
        skipped = {"tests", "node_modules", ".archify", "dist"}
        paths = [ROOT / "scripts" / "orca-autopilot"] + [
            path
            for path in ROOT.rglob("*.py")
            if not skipped & set(path.relative_to(ROOT).parts)
        ]
        findings = []
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                text_call = isinstance(func, ast.Attribute) and func.attr in {
                    "read_text",
                    "write_text",
                }
                builtin_open = isinstance(func, ast.Name) and func.id == "open"
                # subprocess text mode decodes output with the locale code page too.
                text_mode = any(
                    k.arg in {"text", "universal_newlines"}
                    and isinstance(k.value, ast.Constant)
                    and k.value.value is True
                    for k in node.keywords
                )
                if not (text_call or builtin_open or text_mode):
                    continue
                mode = node.args[1:2] + [
                    k.value for k in node.keywords if k.arg == "mode"
                ]
                if builtin_open and any(
                    isinstance(m, ast.Constant) and "b" in str(m.value) for m in mode
                ):
                    continue
                if not any(k.arg == "encoding" for k in node.keywords):
                    findings.append(
                        f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"
                    )
        self.assertFalse(findings, "\n" + "\n".join(findings))
