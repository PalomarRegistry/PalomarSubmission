import copy
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import checker_updates
from scripts.verification_errors import VerificationError

OLDER_TOOLCHAINS = (
    "v4.35.0-rc2", "v4.35.0-rc3", "v4.35.0-rc4", "v4.35.0",
    "v4.36.0-rc1", "v4.36.0-rc2", "v4.36.0", "v4.37.0-rc1",
)


class CheckerUpdatesTests(unittest.TestCase):
    def test_every_toolchain_older_than_the_pinned_release_gets_its_checkers(self):
        for tag in OLDER_TOOLCHAINS:
            revision = checker_updates.selected_revision(f"leanprover/lean4:{tag}")
            self.assertEqual(revision["release_tag"], "v4.37.0-rc2", tag)
            self.assertEqual(set(revision["binary_sha256"]), {"con-ron", "con-leche"})
        for source in ("leanprover/lean4:v4.37.0-rc2", "custom/lean4:v4.35.0", "v4.35.0"):
            self.assertIsNone(checker_updates.selected_revision(source))

    def test_authenticated_archive_and_binaries_are_all_required_and_errors_never_fall_back(self):
        binaries = {"con-ron": b"authenticated con-ron", "con-leche": b"authenticated con-leche"}
        revision = copy.deepcopy(checker_updates.selected_revision("leanprover/lean4:v4.35.0"))
        revision["binary_sha256"] = {
            name: hashlib.sha256(binary).hexdigest() for name, binary in binaries.items()
        }

        def download(url, destination, digest, **kwargs):
            self.assertEqual(digest, revision["archive_sha256"])
            self.assertEqual(kwargs["max_bytes"], 700 * 1024 * 1024)
            self.assertTrue(url.endswith("/v4.37.0-rc2/lean-4.37.0-rc2-linux.tar.zst"))
            destination.write_bytes(b"verified archive")

        for tampered in (None, "con-ron", "con-leche"):
            def extract(argv, tampered=tampered, **kwargs):
                name = argv[-1].rsplit("/", 1)[-1]
                content = b"different checker" if name == tampered else binaries[name]
                return subprocess.CompletedProcess(argv, 0, content, b"")

            with (
                self.subTest(tampered=tampered), tempfile.TemporaryDirectory() as raw,
                patch.object(checker_updates, "selected_revision", return_value=revision),
                patch.object(checker_updates, "download", side_effect=download),
                patch.object(checker_updates.platform, "system", return_value="Linux"),
                patch.object(checker_updates.platform, "machine", return_value="x86_64"),
                patch.object(checker_updates.subprocess, "run", side_effect=extract) as run,
            ):
                root = Path(raw)
                if tampered is None:
                    paths, provenance = checker_updates.materialize_checkers(
                        "source", {"con-ron": root / "old", "con-leche": None}, root / "new"
                    )
                    for name, binary in binaries.items():
                        self.assertEqual(paths[name].read_bytes(), binary)
                        self.assertEqual(paths[name].stat().st_mode & 0o777, 0o555)
                        self.assertEqual(
                            provenance[name]["binary_sha256"], hashlib.sha256(binary).hexdigest()
                        )
                        self.assertEqual(provenance[name]["release_tag"], "v4.37.0-rc2")
                    self.assertEqual(
                        [call.args[0][-1] for call in run.call_args_list],
                        ["lean-4.37.0-rc2-linux/bin/con-ron", "lean-4.37.0-rc2-linux/bin/con-leche"],
                    )
                else:
                    with self.assertRaises(VerificationError) as error:
                        checker_updates.materialize_checkers(
                            "source", {"con-ron": root / "old", "con-leche": None}, root / "new"
                        )
                    self.assertEqual(error.exception.code, "palomar.checker_authentication_failed")
                    self.assertFalse(error.exception.retryable)
                    self.assertFalse((root / "new" / "con-ron").exists())
                    self.assertFalse((root / "new" / "con-leche").exists())
                self.assertFalse((root / "new" / "release.tar.zst").exists())

    def test_an_unpinned_toolchain_must_bundle_both_checkers(self):
        with tempfile.TemporaryDirectory() as raw:
            prefix = Path(raw)
            (prefix / "bin").mkdir()
            for name in ("con-ron", "con-leche"):
                (prefix / "bin" / name).write_bytes(b"#!/bin/sh\n")
                os.chmod(prefix / "bin" / name, 0o755)
            found = checker_updates.bundled_checkers(prefix)
            paths, provenance = checker_updates.materialize_checkers(
                "leanprover/lean4:v4.38.0", found, prefix / "new"
            )
            self.assertEqual(paths, found)
            self.assertEqual(provenance["con-leche"]["kind"], "bundled")
            (prefix / "bin" / "con-leche").unlink()
            with self.assertRaises(VerificationError) as error:
                checker_updates.materialize_checkers(
                    "leanprover/lean4:v4.38.0", checker_updates.bundled_checkers(prefix), prefix / "new"
                )
            self.assertEqual(error.exception.code, "palomar.toolchain_incomplete")

    def test_manifest_rejects_unreviewed_fields_and_non_release_paths(self):
        document = json.loads(checker_updates.MANIFEST.read_text())
        for field, value in (
            ("release_tag", "../../candidate"), ("binary_sha256", ""), ("url", "evil"),
            ("binary_sha256", {"con-ron": "0" * 64}),
            ("binary_sha256", {"con-ron": "0" * 64, "con-leche": "0" * 64, "nanoda": "0" * 64}),
            ("binary_sha256", {"con-ron": "0" * 64, "con-leche": "../evil"}),
        ):
            broken = copy.deepcopy(document)
            broken["checkers"]["leanprover/lean4:v4.35.0"][field] = value
            with tempfile.TemporaryDirectory() as raw:
                manifest = Path(raw) / "manifest.json"
                manifest.write_text(json.dumps(broken))
                with patch.object(checker_updates, "MANIFEST", manifest), self.assertRaises(ValueError):
                    checker_updates.selected_revision("leanprover/lean4:v4.35.0")

    def test_only_temporary_provider_failures_are_retryable(self):
        failures = (
            (checker_updates.DownloadTransientError("bounded network retries exhausted"), True),
            (checker_updates.DownloadPermanentError("HTTP 404"), False),
            (checker_updates.DownloadAuthenticationError("checksum mismatch"), False),
            (ValueError("invalid manifest"), False),
        )
        for failure, retryable in failures:
            with (
                self.subTest(failure=failure), tempfile.TemporaryDirectory() as raw,
                patch.object(checker_updates.platform, "system", return_value="Linux"),
                patch.object(checker_updates.platform, "machine", return_value="x86_64"),
                patch.object(checker_updates, "download", side_effect=failure),
            ):
                with self.assertRaises(VerificationError) as error:
                    checker_updates.materialize_checkers(
                        "leanprover/lean4:v4.35.0", {}, Path(raw) / "new"
                    )
                self.assertEqual(error.exception.retryable, retryable)
        with patch.object(checker_updates.platform, "system", return_value="Darwin"):
            with self.assertRaises(VerificationError) as error:
                checker_updates.materialize_checkers("leanprover/lean4:v4.35.0", {}, Path("new"))
        self.assertEqual(error.exception.code, "palomar.checker_policy_invalid")
        self.assertFalse(error.exception.retryable)

    def test_duplicate_manifest_keys_fail_closed(self):
        with tempfile.TemporaryDirectory() as raw:
            manifest = Path(raw) / "manifest.json"
            manifest.write_text('{"schema_version":2,"checkers":{},"checkers":{}}')
            with patch.object(checker_updates, "MANIFEST", manifest), self.assertRaisesRegex(
                ValueError, "duplicate"
            ):
                checker_updates.selected_revision("leanprover/lean4:v4.35.0")

    def test_release_commit_checks_cover_updates_outside_the_cold_build_fixture(self):
        revisions = checker_updates.revision_manifest()
        revisions["leanprover/lean4:v4.35.0-rc3"] = {
            **revisions["leanprover/lean4:v4.35.0-rc3"], "release_commit": "a" * 40,
        }
        with (
            patch.object(checker_updates, "revision_manifest", return_value=revisions),
            self.assertRaisesRegex(ValueError, "disagrees"),
        ):
            checker_updates.verify_release_commits(
                lambda _repo, _tag: "97c12b4b3a30da846df0acb6ea9bedffa21428ea"
            )
