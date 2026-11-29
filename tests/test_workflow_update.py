from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock
from urllib.request import Request

from support import FakeGh, load_script

ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = ROOT / "github-issue-workflow-update" / "scripts" / "update_workflow.py"
BUILD_SCRIPT = ROOT / "scripts" / "build_release.py"


UPDATE = load_script(UPDATE_SCRIPT, "workflow_update")
BUILD = load_script(BUILD_SCRIPT, "build_release")
FORK = "smarkettsai-png/orca-autopilot"
SIGNER = ".github/workflows/release.yml"


class WorkflowUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        # resolve(): CI temp paths are 8.3 short names; the code sees long ones.
        self.root = Path(self.temporary.name).resolve()

        self.addCleanup(self.temporary.cleanup)
        self.home = self.root / "家"
        self.home.mkdir()
        self.enter_environment()

    def enter_environment(self) -> None:
        environment = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "GITHUB_TOKEN": "fake-token",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def release_asset(self) -> tuple[dict[str, str], bytes, bytes]:
        output = self.root / "dist"
        version = (
            (ROOT / "github-issue-workflow-update" / "VERSION").read_text().strip()
        )
        tag = f"v{version}"
        archive, checksum = BUILD.build(tag, "a" * 40, output)
        release = {
            "tag": tag,
            "version": version,
            "archive_name": archive.name,
            "archive_url": "https://example.test/archive",
            "checksum_url": "https://example.test/checksum",
        }
        return release, archive.read_bytes(), checksum.read_bytes()

    def legacy_skills(self) -> Path:
        skills = self.root / "skills"
        skills.mkdir()
        for name in UPDATE.MANAGED_SKILLS:
            target = skills / name
            target.mkdir()
            (target / "SKILL.md").write_text(f"local {name}\n", encoding="utf-8")
        (skills / "github-issue-workflow-update" / "VERSION").write_text("0.0.9\n")
        return skills

    @staticmethod
    def snapshot(skills: Path) -> dict[str, bytes]:
        return {
            path.relative_to(skills).as_posix(): path.read_bytes()
            for path in skills.rglob("*")
            if path.is_file()
        }

    @staticmethod
    def attestation(digest: str) -> list[dict[str, object]]:
        return [
            {
                "verificationResult": {
                    "statement": {"subject": [{"digest": {"sha256": digest}}]}
                }
            }
        ]

    @contextmanager
    def network(
        self,
        *,
        fork: str | None = FORK,
        asset_repo: str | None = None,
        verification: object = "valid",
        missing_gh: bool = False,
        timeout: bool = False,
        stream_limit: int | None = None,
    ) -> Iterator[tuple[FakeGh, dict[str, str], mock.MagicMock]]:
        release, archive, checksum = self.release_asset()
        name = release["archive_name"]
        origin = asset_repo or fork or FORK
        prefix = f"https://github.com/{origin}/releases/download/{release['tag']}/"
        metadata = {
            "tag_name": release["tag"],
            "assets": [
                {"name": asset, "browser_download_url": prefix + asset}
                for asset in (name, name + ".sha256")
            ],
        }
        source = self.root / "release-source.json"
        source.write_text(
            json.dumps({"repository": fork, "signer_workflow": SIGNER}),
            encoding="utf-8",
        )
        reply = (
            self.attestation(hashlib.sha256(archive).hexdigest())
            if verification == "valid"
            else verification
        )
        fake = FakeGh(self.root / "fake gh", {"attestation verify": reply})
        payload = {prefix + name: archive, prefix + name + ".sha256": checksum}

        def urlopen(request: Request, *, timeout: int) -> io.BytesIO:
            url = request.full_url
            data = (
                json.dumps(metadata).encode()
                if url.endswith("/releases/latest")
                else payload[url]
            )
            return Response(data)

        class Response(io.BytesIO):
            headers: dict[str, str] = {}

            def read(self, size: int | None = -1, /) -> bytes:
                if stream_limit is not None and self.getvalue() == archive:
                    # Exercise multiple reads with an omitted Content-Length.
                    size = 11 if size is None or size < 0 else min(size, 11)
                return super().read(size)

        with ExitStack() as stack:
            stack.enter_context(mock.patch.object(UPDATE, "RELEASE_SOURCE", source))
            stack.enter_context(
                mock.patch.object(UPDATE.tempfile, "tempdir", str(self.root))
            )
            requested = stack.enter_context(
                mock.patch.object(UPDATE.urllib.request, "urlopen", side_effect=urlopen)
            )
            stack.enter_context(
                mock.patch.object(
                    UPDATE.shutil,
                    "which",
                    return_value=None if missing_gh else fake.cli,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    UPDATE, "run_runtime_refresh", return_value={"installations": 0}
                )
            )
            if timeout:
                stack.enter_context(
                    mock.patch.object(
                        UPDATE.subprocess,
                        "run",
                        side_effect=subprocess.TimeoutExpired("gh", 120),
                    )
                )
            if stream_limit is not None:
                # Keep metadata/checksum below the cap while the archive exceeds it.
                self.assertLess(len(json.dumps(metadata).encode()), stream_limit)
                self.assertLess(stream_limit, len(archive))
                stack.enter_context(
                    mock.patch.object(UPDATE, "MAX_DOWNLOAD_BYTES", stream_limit)
                )
            yield fake, release, requested

    def assert_rejected(self, skills: Path, message: str) -> None:
        before = self.snapshot(skills)
        lock = self.home / ".orca-autopilot" / "update.lock"
        previous_lock = lock.exists(), self.snapshot(lock)
        with self.assertRaisesRegex(UPDATE.UpdateError, message):
            UPDATE.apply(skills)
        self.assertEqual(before, self.snapshot(skills))
        self.assertEqual(previous_lock, (lock.exists(), self.snapshot(lock)))
        self.assertFalse(list(skills.glob("*.new-*")))
        self.assertFalse(list(skills.glob("*.old-*")))
        self.assertFalse(list(self.root.glob(".issue-workflow-update-*")))

    def test_null_fork_refuses_network_update(self) -> None:
        with self.network(fork=None) as (fake, _, requested):
            self.assert_rejected(self.legacy_skills(), "release-source.json")
        requested.assert_not_called()
        self.assertEqual([], fake.calls())

    def test_upstream_asset_rejected(self) -> None:
        upstream = "Niall-Young" + "/orca-autopilot"
        with self.network(asset_repo=upstream) as (fake, _, requested):
            self.assert_rejected(
                self.legacy_skills(), "outside the official repository"
            )
        self.assertEqual(1, requested.call_count)
        self.assertEqual([], fake.calls())

    def test_checksum_ok_no_attestation_rejected(self) -> None:
        with self.network(verification=[]) as (fake, _, _):
            self.assert_rejected(self.legacy_skills(), "attestation")
        self.assertEqual(1, len(fake.calls()))

    def test_invalid_attestation_json_rejected(self) -> None:
        with self.network(verification={"stdout": "invalid JSON"}):
            self.assert_rejected(self.legacy_skills(), "attestation.*invalid JSON")

    def test_wrong_signer_rejected(self) -> None:
        with self.network(verification={"exit_code": 1}) as (fake, _, _):
            self.assert_rejected(self.legacy_skills(), "attestation")
        argv = fake.calls()[0]["argv"]
        self.assertEqual(f"{FORK}/{SIGNER}", argv[argv.index("--signer-workflow") + 1])

    def test_digest_mismatch_rejected(self) -> None:
        with self.network(verification=self.attestation("0" * 64)):
            self.assert_rejected(self.legacy_skills(), "attestation.*digest")

    def test_gh_timeout_rejected(self) -> None:
        with self.network(timeout=True):
            self.assert_rejected(self.legacy_skills(), "attestation.*timed out")

    def test_gh_missing_rejected(self) -> None:
        with self.network(missing_gh=True):
            self.assert_rejected(self.legacy_skills(), "GitHub CLI")

    def test_download_stream_aborts_over_limit(self) -> None:
        with self.network(stream_limit=2048) as (fake, _, _):
            self.assert_rejected(self.legacy_skills(), "download limit")
        self.assertEqual([], fake.calls())

    def test_extract_limit_before_change(self) -> None:
        # The contract permits up to 200 MiB, independently of the download cap.
        self.assertEqual(200 * 1024 * 1024, UPDATE.MAX_UNPACKED_BYTES)
        for limit in ("MAX_UNPACKED_BYTES", "MAX_ARCHIVE_MEMBERS"):
            with (
                self.subTest(limit=limit),
                self.network(),
                mock.patch.object(UPDATE, limit, 1),
            ):
                skills = self.root / "skills"
                if not skills.exists():
                    skills = self.legacy_skills()
                self.assert_rejected(skills, "unpacked size limit|too many entries")

    def test_concurrent_lock_refused(self) -> None:
        lock = self.home / ".orca-autopilot" / "update.lock"
        lock.mkdir(parents=True)
        owner = {
            "pid": 17,
            "tool": "full-installer",
            "host": "fixture",
            "started": "now",
        }
        (lock / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
        with self.network() as (fake, _, _):
            self.assert_rejected(self.legacy_skills(), "full-installer")
        self.assertEqual(1, len(fake.calls()))
        self.assertEqual(
            owner, json.loads((lock / "owner.json").read_text(encoding="utf-8"))
        )

    def test_force_unlock_requires_owner_confirmation(self) -> None:
        lock = self.home / ".orca-autopilot" / "update.lock"
        lock.mkdir(parents=True)
        (lock / "owner.json").write_text('{"pid": 17}', encoding="utf-8")
        with mock.patch.object(UPDATE.sys, "stderr", io.StringIO()):
            with (
                mock.patch.object(UPDATE.sys, "stdin", io.StringIO("no\n")),
                self.assertRaisesRegex(UPDATE.UpdateError, "requires confirmation"),
            ):
                UPDATE.force_unlock()
            self.assertTrue(lock.exists())
            with mock.patch.object(UPDATE.sys, "stdin", io.StringIO("yes\n")):
                self.assertEqual("unlocked", UPDATE.force_unlock()["status"])
        self.assertFalse(lock.exists())
        self.assertEqual("already-unlocked", UPDATE.force_unlock()["status"])

    def test_source_from_installs_with_network_disabled(self) -> None:
        skills = self.legacy_skills()
        release, archive, _ = self.release_asset()
        bundle = UPDATE.unpack_and_validate(archive, self.root / "unpacked", release)
        with self.network(fork=None) as (fake, _, requested):
            result = UPDATE.apply(skills, source_from=bundle)
        self.assertEqual("updated", result["status"])
        self.assertEqual(release["version"], UPDATE.installed_version(skills))
        requested.assert_not_called()
        self.assertEqual([], fake.calls())

    def test_fork_asset_accepted_and_installed(self) -> None:
        skills = self.legacy_skills()
        with self.network() as (fake, release, requested):
            result = UPDATE.apply(skills)
        self.assertEqual(release["version"], UPDATE.installed_version(skills))
        self.assertEqual("updated", result["status"])
        self.assertEqual(
            f"https://api.github.com/repos/{FORK}/releases/latest",
            requested.call_args_list[0].args[0].full_url,
        )
        (call,) = fake.calls()
        argv = call["argv"]
        self.assertEqual(["attestation", "verify"], argv[:2])
        self.assertEqual(
            [
                "--repo",
                FORK,
                "--signer-workflow",
                f"{FORK}/{SIGNER}",
                "--source-ref",
                f"refs/tags/{release['tag']}",
                "--format",
                "json",
            ],
            argv[3:],
        )
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())
        self.assertFalse(list(skills.glob("*.old-*")))

    @contextmanager
    def failed_swap(
        self, skills: Path, *, fail_restore: bool = False
    ) -> Iterator[None]:
        replace = os.replace

        def fail(source: Path, dest: Path) -> None:
            if source == skills / "github-issue-handoff" and ".old-" in dest.name:
                self.assertEqual(
                    set(UPDATE.MANAGED_SKILLS),
                    {child.name.split(".new-")[0] for child in skills.glob("*.new-*")},
                )
            if dest == skills / "github-issue-repair" and ".new-" in source.name:
                raise OSError("fixture swap failure")
            if (
                fail_restore
                and dest == skills / "github-issue-handoff"
                and ".old-" in source.name
            ):
                raise OSError("fixture rename-back failure")
            replace(source, dest)

        with self.network(), mock.patch.object(UPDATE.os, "replace", side_effect=fail):
            yield

    def test_failed_swap_restores_previous_tree(self) -> None:
        skills = self.legacy_skills()
        with self.failed_swap(skills):
            self.assert_rejected(skills, "fixture swap failure")
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_rename_back_failure_keeps_old_dir(self) -> None:
        skills = self.legacy_skills()
        with (
            self.failed_swap(skills, fail_restore=True),
            self.assertRaises(UPDATE.UpdateError) as failure,
        ):
            UPDATE.apply(skills)
        (old,) = skills.glob("github-issue-handoff.old-*")
        self.assertIn(str(old), str(failure.exception))
        self.assertTrue(failure.exception.partial_update)
        self.assertEqual("local github-issue-handoff\n", (old / "SKILL.md").read_text())
        self.assertFalse(list(skills.glob("*.new-*")))
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_existing_backup_is_preserved(self) -> None:
        skills = self.legacy_skills()
        backup = skills / f"github-issue-repair.old-{os.getpid()}"
        backup.mkdir()
        (backup / "SKILL.md").write_text("recover this\n", encoding="utf-8")
        before = self.snapshot(skills)
        with (
            self.network(),
            self.assertRaisesRegex(UPDATE.UpdateError, "requires recovery"),
        ):
            UPDATE.apply(skills)
        self.assertEqual(before, self.snapshot(skills))
        self.assertFalse(list(skills.glob("*.new-*")))
        self.assertFalse((self.home / ".orca-autopilot" / "update.lock").exists())

    def test_release_bundle_round_trip(self) -> None:
        release, archive, checksum = self.release_asset()
        expected = UPDATE.parse_checksum(checksum, release["archive_name"])
        self.assertEqual(hashlib.sha256(archive).hexdigest(), expected)
        bundle = UPDATE.unpack_and_validate(archive, self.root / "unpacked", release)
        self.assertEqual(
            release["version"],
            (bundle / "github-issue-workflow-update" / "VERSION").read_text().strip(),
        )
        self.assertTrue(
            (
                bundle / "github-issue-autopilot" / "scripts" / "autopilot_admin.py"
            ).is_file()
        )

    def test_unpack_rejects_path_traversal(self) -> None:
        import gzip
        import io
        import tarfile

        buffer = io.BytesIO()
        with (
            gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed,
            tarfile.open(fileobj=compressed, mode="w") as archive,
        ):
            info = tarfile.TarInfo("../escape")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
        release = {"version": "0.1.0", "tag": "v0.1.0"}
        with self.assertRaisesRegex(UPDATE.UpdateError, "unsafe archive path"):
            UPDATE.unpack_and_validate(
                buffer.getvalue(), self.root / "unpacked", release
            )

    def test_unpack_rejects_windows_separators_before_writing(self) -> None:
        import io
        import tarfile

        root = f"{UPDATE.PRODUCT}-v0.1.0"
        for name in (root + "/..\\..\\escaped.txt", root + "/C:escaped.txt"):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
                info = tarfile.TarInfo(name)
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
            with self.assertRaisesRegex(UPDATE.UpdateError, "unsafe archive path"):
                UPDATE.unpack_and_validate(
                    buffer.getvalue(),
                    self.root / "a" / "b" / "unpacked",
                    {"version": "0.1.0", "tag": "v0.1.0"},
                )
        self.assertFalse((self.root / "a" / "escaped.txt").exists())

    def test_apply_overwrites_managed_skills_and_refreshes_runtimes(self) -> None:
        skills = self.legacy_skills()
        responses = [
            {"status": "ready", "installations": 2},
            {"status": "refreshed", "installations": 2},
        ]
        with (
            self.network() as (_, release, _),
            mock.patch.object(UPDATE, "run_runtime_refresh", side_effect=responses),
        ):
            result = UPDATE.apply(skills)
        self.assertEqual("updated", result["status"])
        self.assertEqual(2, result["autopilot_refreshed"])
        self.assertEqual(release["version"], UPDATE.installed_version(skills))
        self.assertNotIn(
            "local github-issue-handoff",
            (skills / "github-issue-handoff" / "SKILL.md").read_text(),
        )

    def test_apply_reinstalls_same_version_to_remove_local_drift(self) -> None:
        skills = self.legacy_skills()
        with (
            self.network() as (_, release, _),
            mock.patch.object(
                UPDATE,
                "run_runtime_refresh",
                side_effect=[
                    {"status": "ready", "installations": 0},
                    {"status": "refreshed", "installations": 0},
                ],
            ),
        ):
            (skills / "github-issue-workflow-update" / "VERSION").write_text(
                release["version"] + "\n",
                encoding="utf-8",
            )
            result = UPDATE.apply(skills)
        self.assertEqual("updated", result["status"])
        self.assertNotIn(
            "local github-issue-handoff",
            (skills / "github-issue-handoff" / "SKILL.md").read_text(),
        )

    def test_apply_restores_every_skill_when_runtime_refresh_fails(self) -> None:
        skills = self.legacy_skills()
        with (
            self.network(),
            mock.patch.object(
                UPDATE,
                "run_runtime_refresh",
                side_effect=[
                    {"status": "ready", "installations": 1},
                    UPDATE.UpdateError("runtime verification failed"),
                ],
            ),
        ):
            self.assert_rejected(skills, "rolled back")
        self.assertEqual("0.0.9", UPDATE.installed_version(skills))
        for name in UPDATE.MANAGED_SKILLS:
            self.assertEqual(
                f"local {name}\n", (skills / name / "SKILL.md").read_text()
            )

    def test_apply_refuses_to_replace_a_source_checkout(self) -> None:
        checkout = self.legacy_skills()
        (checkout / ".git").mkdir()
        with self.network() as (_, _, requested):
            self.assert_rejected(checkout, "source checkout")
        requested.assert_not_called()

    def test_latest_release_requires_stable_assets(self) -> None:
        metadata = {
            "tag_name": "v0.1.0",
            "draft": False,
            "prerelease": True,
            "assets": [],
        }
        with (
            mock.patch.object(
                UPDATE, "request_bytes", return_value=json.dumps(metadata).encode()
            ),
            self.assertRaisesRegex(UPDATE.UpdateError, "stable published release"),
        ):
            UPDATE.latest_release(UPDATE.ReleaseSource(FORK, SIGNER))

    def test_latest_release_accepts_only_official_asset_urls(self) -> None:
        prefix = f"https://github.com/{FORK}/releases/download/v0.1.0/"
        archive = "github-issue-workflow-v0.1.0.tar.gz"
        assets = [
            {"name": name, "browser_download_url": prefix + name}
            for name in (archive, archive + ".sha256")
        ]
        metadata = {"tag_name": "v0.1.0", "assets": assets}
        source = UPDATE.ReleaseSource(FORK, SIGNER)
        with mock.patch.object(
            UPDATE,
            "request_bytes",
            return_value=json.dumps(metadata).encode(),
        ):
            result = UPDATE.latest_release(source)
        self.assertEqual("0.1.0", result["version"])

        assets[0]["browser_download_url"] = "https://example.test/archive"
        with (
            mock.patch.object(
                UPDATE, "request_bytes", return_value=json.dumps(metadata).encode()
            ),
            self.assertRaisesRegex(
                UPDATE.UpdateError, "outside the official repository"
            ),
        ):
            UPDATE.latest_release(source)

    def test_github_token_prefers_env_and_falls_back_to_gh_cli(self) -> None:
        with (
            mock.patch.dict("os.environ", {"GITHUB_TOKEN": "env-token"}, clear=True),
            mock.patch.object(UPDATE.shutil, "which") as which_mock,
        ):
            self.assertEqual("env-token", UPDATE.github_token())
            which_mock.assert_not_called()

        completed = mock.Mock(returncode=0, stdout="gh-cli-token\n", stderr="")
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            mock.patch.object(UPDATE.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(
                UPDATE.subprocess, "run", return_value=completed
            ) as run_mock,
        ):
            self.assertEqual("gh-cli-token", UPDATE.github_token())
            run_mock.assert_called_once()

        failed = mock.Mock(returncode=1, stdout="", stderr="not logged in")
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            mock.patch.object(UPDATE.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(UPDATE.subprocess, "run", return_value=failed),
        ):
            self.assertIsNone(UPDATE.github_token())

    def test_request_bytes_sends_auth_header_only_to_github_api(self) -> None:
        class DummyResponse(io.BytesIO):
            headers = {"Content-Length": "2"}

        captured: list[Request] = []

        def fake_urlopen(request: Request, *, timeout: int) -> DummyResponse:
            captured.append(request)
            return DummyResponse(b"ok")

        with (
            mock.patch.object(UPDATE, "github_token", return_value="secret-token"),
            mock.patch.object(
                UPDATE.urllib.request, "urlopen", side_effect=fake_urlopen
            ),
        ):
            self.assertEqual(
                b"ok",
                UPDATE.request_bytes(
                    f"https://api.github.com/repos/{FORK}/releases/latest"
                ),
            )
            self.assertEqual(
                b"ok",
                UPDATE.request_bytes(
                    f"https://github.com/{FORK}/releases/download/v0.1.0/a.sha256"
                ),
            )
        self.assertEqual("Bearer secret-token", captured[0].get_header("Authorization"))
        self.assertIsNone(captured[1].get_header("Authorization"))
        redirected = UPDATE.urllib.request.HTTPRedirectHandler().redirect_request(
            captured[0], None, 302, "Found", {}, "https://other.example/target"
        )
        self.assertIsNone(redirected.get_header("Authorization"))


if __name__ == "__main__":
    unittest.main()
