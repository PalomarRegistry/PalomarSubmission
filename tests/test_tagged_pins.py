import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.verify_submission as verifier
from scripts.verification_errors import VerificationError

TAUCETI = "TauCetiProject/TauCeti"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class TaggedPinTests(unittest.TestCase):
    """Tau Ceti is pinned only at a commit one of its toolchain or snapshot tags names."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        upstream = self.root / "upstream"
        upstream.mkdir()
        git(upstream, "init", "-q", "-b", "main")
        self.commits = {}
        for name in ("toolchain", "patch", "snapshot", "plain", "other-tag"):
            git(upstream, "commit", "-q", "--allow-empty", "-m", name)
            self.commits[name] = git(upstream, "rev-parse", "HEAD")
        git(upstream, "tag", "-a", "-m", "release", "v4.36.0", self.commits["toolchain"])
        git(upstream, "tag", "v4.35.0+patch1", self.commits["patch"])
        git(upstream, "tag", "main-2026-11-28", self.commits["snapshot"])
        git(upstream, "tag", "nightly-testing", self.commits["other-tag"])
        config = self.root / "gitconfig"
        config.write_text(
            f'[url "{upstream}"]\n\tinsteadOf = https://github.com/{TAUCETI}\n'
            '[protocol "file"]\n\tallow = always\n'
        )
        self.env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": str(config),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}

    def project(self, revision: str) -> Path:
        project = self.root / "project"
        project.mkdir(exist_ok=True)
        (project / "lake-manifest.json").write_text(json.dumps({"packages": [
            {"name": "TauCeti", "type": "git",
             "url": "https://github.com/TauCetiProject/TauCeti", "rev": revision},
        ]}))
        return project

    def test_toolchain_and_snapshot_tags_are_accepted(self):
        for name, tag in (("toolchain", "v4.36.0"), ("patch", "v4.35.0+patch1"),
                          ("snapshot", "main-2026-11-28")):
            with self.subTest(name=name):
                self.assertEqual(verifier.pin_tags(TAUCETI, self.commits[name], env=self.env), [tag])
                verifier.require_tagged_pins(self.project(self.commits[name]), env=self.env)

    def test_untagged_pins_fail_early_with_a_palomar_diagnostic(self):
        for name in ("plain", "other-tag"):
            with self.subTest(name=name):
                with self.assertRaises(VerificationError) as caught:
                    verifier.require_tagged_pins(self.project(self.commits[name]), env=self.env)
                error = caught.exception
                self.assertEqual(error.code, "dependency.untagged_pin")
                self.assertEqual(error.owner, "submitter")
                self.assertIn("v4.36.0", error.next_action)
                self.assertIn(
                    "git ls-remote --tags https://github.com/TauCetiProject/TauCeti 'main-*'",
                    error.next_action,
                )

    def test_historical_accepted_revisions_stay_accepted(self):
        roots, _aliases = verifier.allowed_roots()
        tauceti = next(root for root in roots if root["repository"] == TAUCETI)
        for revision in tauceti["accepted_revisions"]:
            verifier.require_tagged_pins(self.project(revision), env=self.env)

    def test_an_unreachable_github_leaves_the_check_to_the_dependency_stage(self):
        with mock.patch.object(verifier, "pin_tags",
                               side_effect=VerificationError("ls-remote failed")):
            verifier.require_tagged_pins(self.project(self.commits["plain"]), env=self.env)

    def test_provenance_accepts_tagged_commits_off_the_branch_and_nothing_else(self):
        package = self.root / "package"
        package.mkdir()
        git(package, "init", "-q")
        for name in ("toolchain", "patch", "snapshot"):
            verifier.verify_official_revision(
                package, repository=TAUCETI, revision=self.commits[name],
                official_ref="refs/heads/main", git_env=self.env, tagged_pins_only=True,
            )
        with self.assertRaises(VerificationError) as caught:
            verifier.verify_official_revision(
                package, repository=TAUCETI, revision=self.commits["plain"],
                official_ref="refs/heads/main", git_env=self.env, tagged_pins_only=True,
            )
        self.assertEqual(caught.exception.code, "dependency.untagged_pin")

    def test_only_tauceti_requires_tagged_pins(self):
        roots, _aliases = verifier.allowed_roots()
        self.assertEqual(
            [root["repository"] for root in roots if root.get("tagged_pins_only")], [TAUCETI]
        )


if __name__ == "__main__":
    unittest.main()
