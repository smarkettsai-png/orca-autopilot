"""CI install smoke: build the full bundle, install it to a temp tree, run shims."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# build_release.py requires the tag to match the updater VERSION file.
VERSION_FILE = ROOT / "github-issue-workflow-update" / "VERSION"
TAG = "v" + VERSION_FILE.read_text(encoding="utf-8").strip()
SKILLS = (
    "github-issue-handoff",
    "github-issue-repair",
    "github-issue-autopilot",
    "github-issue-workflow-update",
)


def run(argv: list[str], cwd: Path | None = None) -> None:
    print("$ " + " ".join(argv), flush=True)
    subprocess.run(argv, cwd=cwd, check=True)


def extract(archive: Path, dest: Path) -> None:
    # Members are filtered or validated before extraction.
    with tarfile.open(archive) as bundle:  # nosemgrep
        if hasattr(tarfile, "data_filter"):
            bundle.extractall(dest, filter="data")
        else:
            root = dest.resolve()
            for member in bundle.getmembers():
                target = (root / member.name).resolve()
                if root not in target.parents or member.issym() or member.islnk():
                    raise SystemExit(f"unsafe archive member: {member.name}")
            bundle.extractall(dest)  # noqa: S202 - members validated above


def shim(bin_dir: Path, name: str) -> list[str]:
    if os.name == "nt":
        return ["cmd.exe", "/d", "/c", str(bin_dir / f"{name}.cmd")]
    return [str(bin_dir / name)]


def main() -> int:
    temp = Path(tempfile.mkdtemp(prefix="orca-autopilot-smoke-"))
    try:
        dist, src = temp / "dist", temp / "src"
        installed, bin_dir, skills = temp / "installed", temp / "bin", temp / "skills"
        commit = os.environ.get("GITHUB_SHA", "0" * 40)
        run(
            [
                sys.executable,
                str(ROOT / "scripts" / "build_release.py"),
                "--tag",
                TAG,
                "--commit",
                commit,
                "--output",
                str(dist),
            ]
        )
        bundle = f"github-issue-workflow-full-{TAG}"
        extract(dist / f"{bundle}.tar.gz", src)
        run(
            [
                sys.executable,
                str(src / bundle / "scripts" / "orca-autopilot"),
                "--install",
                "--no-plugin",
                "--no-refresh-runtimes",
                "--install-dir",
                str(installed),
                "--bin-dir",
                str(bin_dir),
                "--skills-dir",
                str(skills),
            ]
        )
        shutil.rmtree(src)
        for name in ("orca-autopilot", "orca-board"):
            run([*shim(bin_dir, name), "--help"])
        missing = [s for s in SKILLS if not (skills / s / "SKILL.md").is_file()]
        if missing:
            print("missing skills: " + ", ".join(missing), file=sys.stderr)
            return 1
        run(["bun", "test", str(installed / "orca-plugin" / "src")])
        return 0
    finally:
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
