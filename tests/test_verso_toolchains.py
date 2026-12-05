import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import verso_toolchains
from scripts.verso_toolchains import (
    ManifestError,
    Repository,
    baseline_problems,
    compute_window,
    load_manifest,
    manifest_problems,
    window_problems,
)

ROOT = Path(__file__).resolve().parent.parent


class WindowTests(unittest.TestCase):
    TAGS = [
        "v4.34.0", "v4.34.1", "v4.35.0-rc4", "v4.35.0", "v4.36.0-rc2", "v4.36.0",
        "v4.37.0-rc1", "v4.37.0-rc2", "nightly-2026-12-01", "v4.37.0-m1",
    ]

    def test_two_stable_releases_the_newest_candidate_and_the_two_projects(self):
        window = compute_window(
            self.TAGS,
            {
                "Mathlib master": "leanprover/lean4:v4.37.0-rc2",
                "Tau Ceti main": "leanprover/lean4:v4.37.0-rc1\n",
            },
        )
        self.assertEqual(list(window), ["v4.35.0", "v4.36.0", "v4.37.0-rc1", "v4.37.0-rc2"])
        self.assertEqual(window["v4.37.0-rc1"], ["the Lean version of Tau Ceti main"])
        self.assertEqual(
            window["v4.37.0-rc2"],
            ["the most recent Lean release candidate", "the Lean version of Mathlib master"],
        )

    def test_a_candidate_is_dropped_once_its_release_is_out(self):
        tags = [*self.TAGS, "v4.37.0"]
        window = compute_window(tags, {"Mathlib master": "leanprover/lean4:v4.37.0"})
        self.assertEqual(list(window), ["v4.36.0", "v4.37.0"])

    def test_a_patch_release_counts_as_a_stable_release(self):
        window = compute_window(["v4.35.0", "v4.36.0", "v4.36.1"], {})
        self.assertEqual(list(window), ["v4.36.0", "v4.36.1"])

    def test_a_project_on_an_older_release_keeps_it_supported(self):
        window = compute_window(self.TAGS, {"Tau Ceti main": "leanprover/lean4:v4.34.1"})
        self.assertEqual(window["v4.34.1"], ["the Lean version of Tau Ceti main"])

    def test_a_project_on_a_nightly_is_reported(self):
        with self.assertRaisesRegex(ValueError, "not a Lean release"):
            compute_window(self.TAGS, {"Tau Ceti main": "leanprover/lean4:nightly-2026-12-01"})

    def test_differences_from_the_manifests_window_are_named(self):
        manifest = load_manifest()
        window = {tag: ["listed"] for tag in manifest["window"]}
        self.assertEqual(window_problems(manifest, window), [])
        newest = manifest["window"][-1]
        oldest = manifest["window"][0]
        del window[oldest]
        window["v99.0.0"] = ["the most recent Lean release candidate"]
        problems = window_problems(manifest, window)
        self.assertEqual(len(problems), 2)
        self.assertIn("v99.0.0 is in the support window", problems[0])
        self.assertIn("has no entry in toolchains", problems[0])
        self.assertIn(f"{oldest} has left the support window", problems[1])
        self.assertIn("keep its toolchains entry", problems[1])
        self.assertNotIn(newest, " ".join(problems))

    def test_entries_outside_the_window_are_kept(self):
        manifest = load_manifest()
        kept = set(manifest["toolchains"]) - set(manifest["window"])
        self.assertTrue(kept)
        window = {tag: ["listed"] for tag in manifest["window"]}
        self.assertEqual(window_problems(manifest, window), [])


class ManifestTests(unittest.TestCase):
    def write(self, value):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "verso-toolchains.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_the_checked_in_manifest_is_valid(self):
        manifest = load_manifest()
        self.assertEqual(manifest["repository"], "PalomarRegistry/verso")
        self.assertEqual(
            [fix["pull_request"] for fix in manifest["required_fixes"]], [1043, 1071, 1089]
        )

    def test_malformed_manifests_are_refused(self):
        valid = load_manifest()
        tag = verso_toolchains.supported_tags(valid)[0]
        mutations = {
            "unknown key": lambda m: m.update(extra=1),
            "other repository": lambda m: m.update(repository="leanprover/verso"),
            "short fix": lambda m: m["required_fixes"][0].update(commit="cb7dc84d"),
            "duplicate fix": lambda m: m["required_fixes"].append(m["required_fixes"][0]),
            "other branch": lambda m: m["toolchains"][tag].update(branch="main"),
            "unrelated base": lambda m: m["toolchains"][tag].update(base_tag="v4.30.0"),
            "short commit": lambda m: m["toolchains"][tag].update(commit="5136a4b2"),
            "unknown fix": lambda m: m["toolchains"][tag].update(fixes=["0" * 40]),
            "repeated fix": lambda m: m["toolchains"][tag]["fixes"].append(
                m["toolchains"][tag]["fixes"][0]
            ),
            "window without entry": lambda m: m["window"].append("v99.0.0"),
            "unordered window": lambda m: m["window"].reverse(),
            "empty window": lambda m: m.update(window=[]),
            "not a release": lambda m: m["toolchains"].update(
                {"nightly-2026-12-01": m["toolchains"][tag]}
            ),
        }
        for name, mutate in mutations.items():
            with self.subTest(name):
                value = copy.deepcopy(valid)
                mutate(value)
                with self.assertRaises(ManifestError):
                    load_manifest(self.write(value))

    def test_a_stable_patch_release_may_build_on_patch_zero(self):
        value = copy.deepcopy(load_manifest())
        entry = dict(value["toolchains"]["v4.36.0"], branch="palomar/v4.36.1")
        value["toolchains"]["v4.36.1"] = entry
        self.assertIn("v4.36.1", load_manifest(self.write(value))["toolchains"])
        value["toolchains"]["v4.37.0-rc3"] = dict(
            value["toolchains"]["v4.37.0-rc2"], branch="palomar/v4.37.0-rc3"
        )
        with self.assertRaises(ManifestError):
            load_manifest(self.write(value))

    def test_ci_renders_a_fixture_with_the_fork(self):
        """The reusable render fixture exercises a pinned fork commit."""
        toolchain = (ROOT / "tests" / "fixtures" / "reusable-preflight" / "lean-toolchain").read_text()
        self.assertIn(verso_toolchains.toolchain_tag(toolchain), load_manifest()["toolchains"])

    def test_the_ci_matrix_has_every_entry(self):
        manifest = load_manifest()
        matrix = verso_toolchains.ci_matrix(manifest)
        self.assertEqual([item["tag"] for item in matrix], verso_toolchains.supported_tags(manifest))
        self.assertEqual(
            [item["commit"] for item in matrix],
            [manifest["toolchains"][item["tag"]]["commit"] for item in matrix],
        )


class BaselineTests(unittest.TestCase):
    """Branches are never retired, and a version only gains fixes."""

    def test_the_same_manifest_has_no_problems(self):
        manifest = load_manifest()
        self.assertEqual(baseline_problems(manifest, copy.deepcopy(manifest)), [])

    def test_a_first_manifest_has_no_baseline(self):
        self.assertEqual(baseline_problems(load_manifest(), {}), [])

    def test_a_removed_entry_is_reported(self):
        baseline = load_manifest()
        manifest = copy.deepcopy(baseline)
        tag = verso_toolchains.supported_tags(manifest)[0]
        del manifest["toolchains"][tag]
        problems = baseline_problems(manifest, baseline)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"{tag} was removed", problems[0])

    def test_a_dropped_fix_is_reported_and_an_added_one_is_not(self):
        baseline = load_manifest()
        tag = verso_toolchains.supported_tags(baseline)[0]
        manifest = copy.deepcopy(baseline)
        dropped = manifest["toolchains"][tag]["fixes"].pop()
        problems = baseline_problems(manifest, baseline)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"upstream {dropped[:12]} was dropped", problems[0])
        self.assertEqual(baseline_problems(baseline, manifest), [])

    def test_a_moved_branch_is_reported(self):
        baseline = load_manifest()
        tag = verso_toolchains.supported_tags(baseline)[0]
        manifest = copy.deepcopy(baseline)
        manifest["toolchains"][tag]["branch"] = "palomar/elsewhere"
        self.assertIn("branch changed", baseline_problems(manifest, baseline)[0])


def git(cwd, *argv):
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *argv],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class ForkTests(unittest.TestCase):
    """A small upstream with two fixes after a release, and a fork of it."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.upstream = root / "upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "--quiet", "-b", "main")
        (self.upstream / "lean-toolchain").write_text("leanprover/lean4:v4.40.0\n")
        (self.upstream / "Main.lean").write_text("def a := 1\n\ndef b := 2\n")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "--quiet", "-m", "release")
        git(self.upstream, "tag", "v4.40.0")
        self.base = git(self.upstream, "rev-parse", "HEAD")
        (self.upstream / "Main.lean").write_text("def a := 10\n\ndef b := 2\n")
        git(self.upstream, "commit", "--quiet", "-am", "fix a")
        self.fix_a = git(self.upstream, "rev-parse", "HEAD")
        (self.upstream / "Main.lean").write_text("def a := 10\n\ndef b := 20\n")
        git(self.upstream, "commit", "--quiet", "-am", "fix b")
        self.fix_b = git(self.upstream, "rev-parse", "HEAD")

        self.fork = root / "fork"
        git(root, "clone", "--quiet", str(self.upstream), str(self.fork))
        git(self.fork, "switch", "--quiet", "-c", "palomar/v4.40.0", "v4.40.0")
        git(self.fork, "cherry-pick", "-x", self.fix_a)
        self.repository = Repository(root / "check")
        self.repository.path.mkdir()
        self.root = root

    def manifest(self, fixes, *, listed=None, window=("v4.40.0",)):
        commit = git(self.fork, "rev-parse", "HEAD")
        return {
            "window": list(window),
            "required_fixes": [
                {"commit": fix, "pull_request": number, "summary": f"fix {number}"}
                for number, fix in enumerate(fixes, start=1)
            ],
            "toolchains": {
                "v4.40.0": {
                    "branch": "palomar/v4.40.0",
                    "base_tag": "v4.40.0",
                    "base_commit": self.base,
                    "commit": commit,
                    "fixes": list(fixes if listed is None else listed),
                }
            },
        }

    def check(self, fixes, **kwargs):
        verso_toolchains.fetch_repositories(self.repository.path, str(self.fork), str(self.upstream))
        return manifest_problems(self.manifest(fixes, **kwargs), self.repository)

    def test_a_cherry_picked_fix_is_found_by_its_trailer(self):
        problems, evidence = self.check([self.fix_a])
        self.assertEqual(problems, [])
        self.assertIn("verso#1 cherry-picked as", evidence[0])

    def test_a_missing_fix_is_reported_in_the_window(self):
        problems, _ = self.check([self.fix_a, self.fix_b], listed=[self.fix_a])
        self.assertEqual(len(problems), 1)
        self.assertIn(f"palomar/v4.40.0 lacks upstream {self.fix_b[:12]}", problems[0])

    def test_outside_the_window_a_branch_keeps_the_fixes_it_has(self):
        git(self.upstream, "tag", "v4.41.0", self.fix_b)
        problems, evidence = self.check([self.fix_a, self.fix_b], listed=[self.fix_a], window=())
        self.assertEqual(problems, [])
        self.assertIn("outside the window, kept", evidence[0])

    def test_outside_the_window_listed_fixes_must_be_there(self):
        problems, _ = self.check([self.fix_a, self.fix_b], window=())
        self.assertEqual(len(problems), 1)
        self.assertIn(f"its fixes list upstream {self.fix_b[:12]}", problems[0])

    def test_a_contained_fix_must_be_listed(self):
        problems, _ = self.check([self.fix_a], listed=[])
        self.assertEqual(len(problems), 1)
        self.assertIn("but its fixes do not list it", problems[0])

    def test_a_fork_branch_without_an_entry_is_reported(self):
        git(self.fork, "branch", "palomar/v4.39.0", "v4.40.0")
        problems, _ = self.check([self.fix_a])
        self.assertEqual(len(problems), 1)
        self.assertIn("the fork has palomar/v4.39.0", problems[0])
        self.assertIn("never retired", problems[0])

    def test_a_fix_in_the_release_needs_no_cherry_pick(self):
        git(self.upstream, "tag", "v4.41.0", self.fix_b)
        git(self.fork, "fetch", "--quiet", "origin", "--tags")
        git(self.fork, "switch", "--quiet", "-C", "palomar/v4.41.0", "v4.41.0")
        manifest = self.manifest([self.fix_a, self.fix_b])
        manifest["toolchains"] = {
            "v4.41.0": {
                "branch": "palomar/v4.41.0",
                "base_tag": "v4.41.0",
                "base_commit": self.fix_b,
                "commit": self.fix_b,
                "fixes": [self.fix_a, self.fix_b],
            }
        }
        manifest["window"] = ["v4.41.0"]
        git(self.fork, "branch", "-D", "palomar/v4.40.0")
        # The fork's lean-toolchain still names v4.40.0, which is reported too.
        verso_toolchains.fetch_repositories(self.repository.path, str(self.fork), str(self.upstream))
        problems, evidence = manifest_problems(manifest, self.repository)
        self.assertEqual(
            problems, [f"v4.41.0: {self.fix_b[:12]} builds with 'leanprover/lean4:v4.40.0'"]
        )
        self.assertIn("verso#1 in the release; verso#2 in the release", evidence[0])

    def test_the_same_patch_without_a_trailer_is_accepted(self):
        git(self.fork, "cherry-pick", self.fix_b)
        problems, evidence = self.check([self.fix_a, self.fix_b])
        # It is accepted as the fix, but is still not a recorded cherry-pick.
        self.assertIn("verso#2 same patch as", evidence[0])
        self.assertEqual(len(problems), 1)
        self.assertIn("is not a cherry-pick of a required fix", problems[0])

    def test_an_unlisted_commit_on_a_branch_is_reported(self):
        (self.fork / "Extra.lean").write_text("def c := 3\n")
        git(self.fork, "add", ".")
        git(self.fork, "commit", "--quiet", "-m", "extra")
        problems, _ = self.check([self.fix_a])
        self.assertEqual(len(problems), 1)
        self.assertIn("is not a cherry-pick of a required fix", problems[0])

    def test_a_branch_that_moved_from_its_pin_is_reported(self):
        manifest = self.manifest([self.fix_a])
        git(self.fork, "cherry-pick", "-x", self.fix_b)
        verso_toolchains.fetch_repositories(self.repository.path, str(self.fork), str(self.upstream))
        problems, _ = manifest_problems(manifest, self.repository)
        self.assertEqual(len(problems), 1)
        self.assertIn("but the manifest pins", problems[0])


if __name__ == "__main__":
    unittest.main()
