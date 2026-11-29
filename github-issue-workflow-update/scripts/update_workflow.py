#!/usr/bin/env python3
"""Check and transactionally install the latest stable GitHub Issue Workflow release."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, NamedTuple, TypedDict

RELEASE_SOURCE = Path(__file__).resolve().parents[1] / "release-source.json"
PRODUCT = "github-issue-workflow"
MANAGED_SKILLS = (
    "github-issue-handoff",
    "github-issue-repair",
    "github-issue-autopilot",
    "github-issue-workflow-update",
)
VERSION_PATTERN = re.compile(r"^(?:v)?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 5000
CHUNK_BYTES = 64 * 1024


class ReleaseSource(NamedTuple):
    repository: str
    signer_workflow: str


class Release(TypedDict):
    tag: str
    version: str
    archive_name: str
    archive_url: str
    checksum_url: str


class UpdateError(RuntimeError):
    def __init__(self, message: str, partial_update: bool = False) -> None:
        super().__init__(message)
        self.partial_update = partial_update


def version_tuple(value: str) -> tuple[int, int, int]:
    match = VERSION_PATTERN.fullmatch(value.strip())
    if not match:
        raise UpdateError(f"invalid semantic version: {value}")
    try:
        return int(match[1]), int(match[2]), int(match[3])
    except ValueError as exc:
        raise UpdateError(f"invalid semantic version: {value}") from exc


def version_text(value: str) -> str:
    major, minor, patch = version_tuple(value)
    return f"{major}.{minor}.{patch}"


def github_token() -> str | None:
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        return token
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        result = subprocess.run(
            [gh, "auth", "token"],
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def download(url: str, output: BinaryIO, accept: str) -> None:
    headers = {"Accept": accept, "User-Agent": "github-issue-workflow-update/1"}
    request = urllib.request.Request(url, headers=headers)
    if urllib.parse.urlparse(url).hostname == "api.github.com":
        token = github_token()
        if token:
            # Authorization must never follow a redirect to another host.
            request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            length = response.headers.get("Content-Length")
            if length and int(length) > MAX_DOWNLOAD_BYTES:
                raise UpdateError("release asset exceeds the download limit")
            total = 0
            while chunk := response.read(CHUNK_BYTES):
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise UpdateError("release asset exceeds the download limit")
                output.write(chunk)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise UpdateError(f"cannot download {url}: {exc}") from exc


def request_bytes(url: str, accept: str = "application/octet-stream") -> bytes:
    output = io.BytesIO()
    download(url, output, accept)
    return output.getvalue()


def release_source() -> ReleaseSource:
    try:
        value = json.loads(RELEASE_SOURCE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpdateError(f"cannot read {RELEASE_SOURCE}: {exc}") from exc
    if not isinstance(value, dict):
        raise UpdateError(f"invalid release source in {RELEASE_SOURCE}")
    repository = value.get("repository")
    signer = value.get("signer_workflow")
    if repository is None:
        raise UpdateError(f"network updates are disabled in {RELEASE_SOURCE}")
    if not isinstance(repository, str) or not re.fullmatch(
        r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repository
    ):
        raise UpdateError(f"invalid repository in {RELEASE_SOURCE}")
    owner, repo = repository.lower().split("/")
    if repo in {".", ".."} or (owner, repo) == ("niall-young", "orca-autopilot"):
        raise UpdateError(f"invalid fork repository in {RELEASE_SOURCE}")
    if not isinstance(signer, str) or not re.fullmatch(
        r"\.github/workflows/[a-zA-Z0-9_.-]+\.ya?ml", signer
    ):
        raise UpdateError(f"invalid signer workflow in {RELEASE_SOURCE}")
    return ReleaseSource(repository, signer)


def latest_release(source: ReleaseSource | None = None) -> Release:
    if source is None:
        source = release_source()
    release_api = f"https://api.github.com/repos/{source.repository}/releases/latest"
    try:
        value = json.loads(request_bytes(release_api, "application/vnd.github+json"))
    except ValueError as exc:
        raise UpdateError("GitHub returned invalid release metadata") from exc
    if not isinstance(value, dict) or value.get("draft") or value.get("prerelease"):
        raise UpdateError("latest GitHub release is not a stable published release")
    tag = value.get("tag_name")
    version = version_text(str(tag))
    if not isinstance(tag, str) or tag != f"v{version}":
        raise UpdateError("release tag must use vMAJOR.MINOR.PATCH")
    assets = value.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("release metadata has no assets")
    archive_name = f"{PRODUCT}-{tag}.tar.gz"
    checksum_name = f"{archive_name}.sha256"
    urls: dict[str, str] = {}
    for item in assets:
        if not isinstance(item, dict):
            continue
        name, url = item.get("name"), item.get("browser_download_url")
        if isinstance(name, str) and isinstance(url, str):
            urls[name] = url
    if archive_name not in urls or checksum_name not in urls:
        raise UpdateError("release is missing the workflow archive or checksum")
    prefix = f"https://github.com/{source.repository}/releases/download/{tag}/"
    if any(urls[name] != prefix + name for name in (archive_name, checksum_name)):
        raise UpdateError("release assets are outside the official repository")
    return {
        "tag": tag,
        "version": version,
        "archive_name": archive_name,
        "archive_url": urls[archive_name],
        "checksum_url": urls[checksum_name],
    }


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def attestation_digests(value: object) -> Iterator[str]:
    if not isinstance(value, list):
        return
    for result in value:
        if not isinstance(result, dict):
            continue
        verification = result.get("verificationResult")
        statement = (
            verification.get("statement") if isinstance(verification, dict) else None
        )
        subjects = statement.get("subject") if isinstance(statement, dict) else None
        if not isinstance(subjects, list):
            continue
        for subject in subjects:
            digest = subject.get("digest") if isinstance(subject, dict) else None
            sha256 = digest.get("sha256") if isinstance(digest, dict) else None
            if isinstance(sha256, str):
                yield sha256


def verify_attestation(
    archive: Path, digest: str, source: ReleaseSource, tag: str
) -> None:
    gh = shutil.which("gh")
    if gh is None:
        raise UpdateError("GitHub CLI (gh) is required for release attestation")
    fork, signer = source
    argv = [
        gh,
        "attestation",
        "verify",
        str(archive),
        "--repo",
        fork,
        "--signer-workflow",
        f"{fork}/{signer}",
        "--source-ref",
        f"refs/tags/{tag}",
        "--format",
        "json",
    ]
    try:
        result = subprocess.run(argv, capture_output=True, check=False, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("release attestation verification timed out") from exc
    except OSError as exc:
        raise UpdateError(
            f"cannot run GitHub CLI for release attestation: {exc}"
        ) from exc
    if result.returncode:
        raise UpdateError(
            f"release attestation verification failed (gh exit {result.returncode})"
        )
    try:
        value = json.loads(result.stdout)
    except ValueError as exc:
        raise UpdateError("release attestation returned invalid JSON") from exc
    if digest not in attestation_digests(value):
        raise UpdateError("release attestation does not contain the archive digest")


def parse_checksum(data: bytes, archive_name: str) -> str:
    try:
        line = data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise UpdateError("release checksum is not UTF-8") from exc
    match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?([^\s]+)", line)
    if not match or match.group(2) != archive_name:
        raise UpdateError("release checksum file is malformed")
    return match.group(1).lower()


def safe_member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    # Reject names that can escape or alias other entries on Windows.
    if (
        re.search(r'[\\:<>"|?*\x00-\x1f]', name)
        or path.is_absolute()
        or not path.parts
        or any(
            part in {".", ".."}
            or part.endswith((".", " "))
            or PureWindowsPath(part).is_reserved()
            for part in path.parts
        )
    ):
        raise UpdateError(f"unsafe archive path: {name}")
    return path


def unpack_and_validate(
    archive: Path | bytes,
    destination: Path,
    release: Release,
) -> Path:
    expected_root = f"{PRODUCT}-v{release['version']}"
    mode = "r:gz"
    try:
        opened = (
            tarfile.open(fileobj=io.BytesIO(archive), mode=mode)
            if isinstance(archive, bytes)
            else tarfile.open(archive, mode=mode)
        )
        with opened:
            members: list[tarfile.TarInfo] = []
            total = 0
            names: set[str] = set()
            for member in opened:
                if len(members) == MAX_ARCHIVE_MEMBERS:
                    raise UpdateError("release archive contains too many entries")
                path = safe_member_path(member.name)
                if path.parts[0] != expected_root:
                    raise UpdateError(
                        "release archive has an unexpected root directory"
                    )
                identity = path.as_posix().casefold()
                if identity in names:
                    raise UpdateError(f"duplicate archive entry: {member.name}")
                names.add(identity)
                if not (member.isdir() or member.isfile()) or member.size < 0:
                    raise UpdateError(f"unsupported archive entry: {member.name}")
                total += member.size
                if total > MAX_UNPACKED_BYTES:
                    raise UpdateError("release archive exceeds the unpacked size limit")
                members.append(member)
            if not members:
                raise UpdateError("release archive is empty")
            if hasattr(tarfile, "data_filter"):
                opened.extractall(destination, members=members, filter="data")
            else:
                # The member checks above also protect Python 3.9 without data_filter.
                for member in members:
                    relative = safe_member_path(member.name)
                    target = destination.joinpath(*relative.parts)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = opened.extractfile(member)
                    if source is None:
                        raise UpdateError(f"cannot read archive entry: {member.name}")
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise UpdateError(f"cannot extract release archive: {exc}") from exc

    bundle = destination / expected_root
    manifest_path = bundle / "release-manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UpdateError("release manifest is missing or invalid") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("product") != PRODUCT
    ):
        raise UpdateError("release manifest identity is invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", str(manifest.get("commit", ""))):
        raise UpdateError("release manifest commit is invalid")
    if version_text(str(manifest.get("version"))) != release["version"]:
        raise UpdateError("release tag and manifest version do not match")
    if manifest.get("tag") != release["tag"]:
        raise UpdateError("release manifest tag does not match")
    if manifest.get("managed_skills") != list(MANAGED_SKILLS):
        raise UpdateError("release manifest skill allowlist does not match")
    expected_top = {*MANAGED_SKILLS, "release-manifest.json"}
    if {path.name for path in bundle.iterdir()} != expected_top:
        raise UpdateError("release archive contains unexpected top-level files")
    hashes = manifest.get("files")
    if not isinstance(hashes, dict):
        raise UpdateError("release manifest file hashes are invalid")
    actual_files = {
        path.relative_to(bundle).as_posix(): path
        for skill in MANAGED_SKILLS
        for path in (bundle / skill).rglob("*")
        if path.is_file()
    }
    if set(hashes) != set(actual_files):
        raise UpdateError("release manifest file list does not match the archive")
    for relative, path in actual_files.items():
        actual = file_digest(path)
        if hashes[relative] != actual:
            raise UpdateError(f"release file hash mismatch: {relative}")
    for skill in MANAGED_SKILLS:
        if not (bundle / skill / "SKILL.md").is_file():
            raise UpdateError(f"release is missing {skill}/SKILL.md")
    installed_version = (
        (bundle / "github-issue-workflow-update" / "VERSION")
        .read_text(encoding="utf-8")
        .strip()
    )
    if version_text(installed_version) != release["version"]:
        raise UpdateError("updater VERSION does not match the release")
    return bundle


def installed_version(skills_root: Path) -> str | None:
    path = skills_root / "github-issue-workflow-update" / "VERSION"
    if not path.is_file():
        return None
    try:
        return version_text(path.read_text(encoding="utf-8"))
    except (OSError, UpdateError):
        return None


def run_runtime_refresh(admin: Path, dry_run: bool) -> dict[str, Any]:
    argv = [sys.executable, "-X", "utf8", str(admin), "refresh-runtimes", "--all"]
    if dry_run:
        argv.append("--dry-run")
    result = subprocess.run(
        argv, check=False, encoding="utf-8", errors="replace", capture_output=True
    )
    raw = result.stdout.strip() or result.stderr.strip()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UpdateError(
            raw or "Autopilot runtime refresh returned invalid JSON"
        ) from exc
    if not isinstance(value, dict):
        raise UpdateError("Autopilot runtime refresh returned an invalid result")
    if result.returncode or value.get("status") == "error":
        message = str(value.get("error") or "Autopilot runtime refresh failed")
        raise UpdateError(message, partial_update="rollback errors:" in message)
    return value


def lock_path() -> Path:
    return Path.home() / ".orca-autopilot" / "update.lock"


def lock_owner(lock: Path) -> str:
    try:
        return (lock / "owner.json").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return "owner unavailable"


@contextmanager
def update_lock() -> Iterator[None]:
    lock = lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(lock)
    except FileExistsError as exc:
        raise UpdateError(f"update lock held at {lock}: {lock_owner(lock)}") from exc
    acquired = lock.stat()
    try:
        owner = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "tool": PRODUCT,
            "started": datetime.now(timezone.utc).isoformat(),
        }
        (lock / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
        yield
    finally:
        try:
            if os.path.samestat(acquired, lock.stat()):
                shutil.rmtree(lock)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise UpdateError(f"cannot release update lock {lock}: {exc}") from exc


def force_unlock() -> dict[str, Any]:
    lock = lock_path()
    try:
        before = lock.stat()
    except FileNotFoundError:
        return {"status": "already-unlocked", "lock": str(lock)}
    owner = lock_owner(lock)
    print(
        f"Lock {lock}: {owner}\nType yes to confirm the owner is gone:", file=sys.stderr
    )
    if sys.stdin.readline().strip() != "yes":
        raise UpdateError("lock removal requires confirmation that the owner is gone")
    try:
        changed = not os.path.samestat(before, lock.stat()) or lock_owner(lock) != owner
        if changed:
            raise UpdateError(f"update lock changed during confirmation: {lock}")
        shutil.rmtree(lock)
    except OSError as exc:
        raise UpdateError(f"cannot remove update lock {lock}: {exc}") from exc
    return {"status": "unlocked", "lock": str(lock)}


class SkillSwap(NamedTuple):
    target: Path
    staged: Path
    backup: Path


def remove_trees(paths: Iterator[Path]) -> list[str]:
    errors: list[str] = []
    for path in paths:
        if not path.exists():
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            errors.append(f"cannot remove {path}: {exc}")
    return errors


def rollback_skills(swapped: list[SkillSwap]) -> list[str]:
    errors: list[str] = []
    for target, staged, backup in reversed(swapped):
        try:
            if target.exists() and not staged.exists():
                os.replace(target, staged)
            if backup.exists():
                os.replace(backup, target)
        except OSError as exc:
            errors.append(f"cannot restore {target}; backup path {backup}: {exc}")
    return errors


def install_bundle(skills_root: Path, bundle: Path, version: str) -> dict[str, Any]:
    current = installed_version(skills_root)
    if current is not None and version_tuple(current) > version_tuple(version):
        raise UpdateError("refusing to downgrade a newer installed version")
    staged: list[SkillSwap] = []
    swapped: list[SkillSwap] = []
    pid = os.getpid()
    admin = Path("github-issue-autopilot", "scripts", "autopilot_admin.py")
    preflight = run_runtime_refresh(bundle / admin, dry_run=True)
    try:
        for skill in MANAGED_SKILLS:
            swap = SkillSwap(
                skills_root / skill,
                skills_root / f"{skill}.new-{pid}",
                skills_root / f"{skill}.old-{pid}",
            )
            for path in swap[1:]:
                if os.path.lexists(path):
                    raise UpdateError(
                        f"existing update artifact requires recovery: {path}"
                    )
            if swap.target.is_symlink() or (
                swap.target.exists() and not swap.target.is_dir()
            ):
                raise UpdateError(
                    f"managed skill path is not a directory: {swap.target}"
                )
            staged.append(swap)
            shutil.copytree(
                bundle / skill,
                swap.staged,
                ignore=shutil.ignore_patterns(
                    "__pycache__",
                    "*.pyc",
                    "*.pyo",
                ),
            )
        for swap in staged:
            swapped.append(swap)
            if swap.target.exists():
                os.replace(swap.target, swap.backup)
            os.replace(swap.staged, swap.target)
        # Admin owns and can roll back runtime files and the Automation schedule.
        refreshed = run_runtime_refresh(skills_root / admin, dry_run=False)
    except (OSError, UpdateError, KeyboardInterrupt) as exc:
        errors = rollback_skills(swapped)
        errors.extend(remove_trees(swap.staged for swap in staged))
        if errors:
            raise UpdateError(
                f"update failed: {exc}; {'; '.join(errors)}", partial_update=True
            ) from exc
        message = "update rolled back" if swapped else "update failed before swap"
        partial = isinstance(exc, UpdateError) and exc.partial_update
        raise UpdateError(f"{message}: {exc}", partial_update=partial) from exc
    errors = remove_trees(swap.backup for swap in swapped)
    if errors:
        raise UpdateError(
            "updated, but backup cleanup failed: " + "; ".join(errors),
            partial_update=True,
        )
    return {
        "status": "updated",
        "previous_version": current,
        "installed_version": version,
        "autopilot_preflight": preflight.get("installations", 0),
        "autopilot_refreshed": refreshed.get("installations", 0),
        "restart_conversation_recommended": True,
    }


def check(skills_root: Path) -> dict[str, Any]:
    source = release_source()
    release = latest_release(source)
    current = installed_version(skills_root)
    available = current is None or version_tuple(release["version"]) > version_tuple(
        current
    )
    return {
        "status": "update-available" if available else "up-to-date",
        "installed_version": current,
        "latest_version": release["version"],
        "source": source.repository,
    }


def apply(skills_root: Path, source_from: Path | None = None) -> dict[str, Any]:
    skills_root = skills_root.resolve()
    if not skills_root.is_dir():
        raise UpdateError("current Agent skill root does not exist")
    if (skills_root / ".git").exists():
        raise UpdateError(
            "refusing to update a source checkout; use an Agent skill root"
        )
    if source_from is not None:
        bundle = source_from.expanduser().resolve()
        if bundle == skills_root:
            raise UpdateError("local source must differ from the installed skill root")
        current = installed_version(bundle)
        if current is None or any(
            not (bundle / name / "SKILL.md").is_file() for name in MANAGED_SKILLS
        ):
            raise UpdateError(
                f"local source does not contain the workflow skills: {bundle}"
            )
        with update_lock():
            return install_bundle(skills_root, bundle, current)
    source = release_source()
    release = latest_release(source)
    with tempfile.TemporaryDirectory(prefix=".issue-workflow-update-") as raw:
        transaction = Path(raw)
        archive = transaction / release["archive_name"]
        with archive.open("wb") as stream:
            download(release["archive_url"], stream, "application/octet-stream")
        expected = parse_checksum(request_bytes(release["checksum_url"]), archive.name)
        actual = file_digest(archive)
        if actual != expected:
            raise UpdateError("release archive checksum mismatch")
        verify_attestation(archive, actual, source, release["tag"])
        with update_lock():
            bundle = unpack_and_validate(archive, transaction / "staged", release)
            return install_bundle(skills_root, bundle, release["version"])


def parser() -> argparse.ArgumentParser:
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("operation", choices=("check", "apply"), nargs="?")
    value.add_argument(
        "--source-from", type=Path, help="apply from a trusted local source"
    )
    value.add_argument(
        "--force-unlock", action="store_true", help="confirm lock removal"
    )
    value.add_argument(
        "--skills-root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help=argparse.SUPPRESS,
    )
    return value


def main() -> int:
    options = parser()
    args = options.parse_args()
    if args.force_unlock:
        if args.operation or args.source_from:
            options.error("--force-unlock must be used on its own")
    elif not args.operation or (args.source_from and args.operation != "apply"):
        options.error("specify check or apply; --source-from requires apply")
    try:
        if args.force_unlock:
            result = force_unlock()
        elif args.operation == "check":
            result = check(args.skills_root)
        else:
            result = apply(args.skills_root, args.source_from)
    except (OSError, UpdateError) as exc:
        partial = isinstance(exc, UpdateError) and exc.partial_update
        status = (
            "partial-update"
            if partial
            else "rolled-back"
            if str(exc).startswith("update rolled back:")
            else "blocked"
        )
        result = {"status": status, "error": str(exc), "partial_update": partial}
        print(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _utf8_output() -> None:
    # Piped output on Windows uses a legacy code page that cannot encode the UI text.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and stream.encoding.lower() != "utf-8":
            stream.reconfigure(encoding="utf-8", errors="replace")


if __name__ == "__main__":
    _utf8_output()
    raise SystemExit(main())
