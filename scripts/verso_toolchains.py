#!/usr/bin/env python3
"""Palomar's Lean versions for Challenge rendering, and their pinned Verso.

A Challenge is rendered with a Verso built by the submission's own Lean, so
each Lean version needs its own Verso. ``verso-toolchains.json`` maps Lean
versions to a pinned commit on a ``palomar/<tag>`` branch of
PalomarRegistry/verso: the upstream Verso release for that version plus the
``required_fixes`` it predates, cherry-picked with ``git cherry-pick -x``.

The manifest's ``window`` lists the Lean versions with guaranteed fixes,
computed from outside facts:

- the two most recent stable Lean releases;
- the most recent release candidate, unless a stable release is as new;
- the toolchain of Mathlib master's ``lean-toolchain``;
- the toolchain of Tau Ceti main's ``lean-toolchain``.

Every window version has a branch carrying every required fix. Branches are
never retired: a version that leaves the window keeps its entry and its
branch, and keeps rendering with the fixes it has; only new required fixes
stop being mandatory for it. Each entry's ``fixes`` lists exactly the required
fixes its commit contains. A Lean version with no entry renders on the plain
upstream Verso release, on a best-effort basis.

``window`` prints the window as it is today. ``check`` verifies that the
manifest's window is today's, that every window version contains every
required fix, that each entry's ``fixes`` is exactly what its commit contains,
that every ``palomar/*`` branch of the fork has an entry, and, given a
baseline manifest, that no entry or recorded fix was removed. ``matrix`` prints
the entries for CI to render the fork's fixtures with. ``window`` and
``check`` read Git over HTTPS only, so they need no GitHub API quota.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))

from scripts.verification_errors import VerificationError  # noqa: E402

MANIFEST_PATH = ROOT / "verso-toolchains.json"
FORK_REPOSITORY = "PalomarRegistry/verso"
UPSTREAM_REPOSITORY = "leanprover/verso"
LEAN4_REPOSITORY = "leanprover/lean4"
# Each repository's default branch whose lean-toolchain joins the window.
TOOLCHAIN_SOURCES = (
    ("Mathlib master", "leanprover-community/mathlib4", "master"),
    ("Tau Ceti main", "TauCetiProject/TauCeti", "main"),
)
TAG_RE = re.compile(
    r"^v(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)(?:-rc(?P<rc>[0-9]+))?$"
)
TOOLCHAIN_PREFIX = "leanprover/lean4:"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MANIFEST_KEYS = {
    "schema_version", "repository", "upstream_repository", "window", "required_fixes", "toolchains",
}
FIX_KEYS = {"commit", "pull_request", "summary"}
ENTRY_KEYS = {"branch", "base_tag", "base_commit", "commit", "fixes"}


class ManifestError(ValueError):
    """The manifest itself is malformed: a Palomar fault, never a submitter's."""


def version_key(tag: str) -> tuple[int, int, int, int, int]:
    """Order release tags; a release candidate sorts before its release."""
    match = TAG_RE.fullmatch(tag)
    if match is None:
        raise ValueError(f"not a Lean release tag: {tag!r}")
    rc = match.group("rc")
    return (
        int(match.group("major")), int(match.group("minor")), int(match.group("patch")),
        0 if rc else 1, int(rc) if rc else 0,
    )


def is_stable(tag: str) -> bool:
    match = TAG_RE.fullmatch(tag)
    return match is not None and match.group("rc") is None


def toolchain_tag(toolchain: str) -> str | None:
    """The release tag a ``lean-toolchain`` names, or None if it names no release."""
    value = toolchain.strip()
    if not value.startswith(TOOLCHAIN_PREFIX):
        return None
    tag = value[len(TOOLCHAIN_PREFIX):]
    return tag if TAG_RE.fullmatch(tag) else None


def load_manifest(path: Path = MANIFEST_PATH) -> dict[str, Any]:
    """Read and strictly validate verso-toolchains.json."""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ManifestError(f"{path.name} is unreadable: {error}") from error
    if not isinstance(value, dict) or set(value) != MANIFEST_KEYS:
        raise ManifestError(f"{path.name} must contain exactly {sorted(MANIFEST_KEYS)}")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ManifestError(f"{path.name} does not use schema version 1")
    if value["repository"] != FORK_REPOSITORY or value["upstream_repository"] != UPSTREAM_REPOSITORY:
        raise ManifestError(f"{path.name} names an unexpected Verso repository")
    fixes = value["required_fixes"]
    if not isinstance(fixes, list):
        raise ManifestError("required_fixes must be a list")
    seen: set[str] = set()
    for fix in fixes:
        if (
            not isinstance(fix, dict) or set(fix) != FIX_KEYS
            or not isinstance(fix["commit"], str) or not SHA_RE.fullmatch(fix["commit"])
            or type(fix["pull_request"]) is not int or fix["pull_request"] < 1
            or not isinstance(fix["summary"], str) or not fix["summary"].strip()
        ):
            raise ManifestError("each required fix needs a full upstream commit, pull_request and summary")
        if fix["commit"] in seen:
            raise ManifestError(f"required fix {fix['commit']} is listed twice")
        seen.add(fix["commit"])
    toolchains = value["toolchains"]
    if not isinstance(toolchains, dict) or not toolchains:
        raise ManifestError("toolchains must be a non-empty object")
    for tag, entry in toolchains.items():
        if not TAG_RE.fullmatch(tag):
            raise ManifestError(f"toolchain key {tag!r} is not a Lean release tag")
        if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
            raise ManifestError(f"{tag} must contain exactly {sorted(ENTRY_KEYS)}")
        if entry["branch"] != f"palomar/{tag}":
            raise ManifestError(f"{tag} must pin branch palomar/{tag}")
        if not isinstance(entry["base_tag"], str) or not TAG_RE.fullmatch(entry["base_tag"]):
            raise ManifestError(f"{tag} base_tag is not a Lean release tag")
        if entry["base_tag"] != tag and not patch_zero_fallback(tag, entry["base_tag"]):
            raise ManifestError(
                f"{tag} may only build on its own Verso release or, for a stable patch "
                "release, its release line's patch-zero release"
            )
        for key in ("base_commit", "commit"):
            if not isinstance(entry[key], str) or not SHA_RE.fullmatch(entry[key]):
                raise ManifestError(f"{tag} {key} must be a full lowercase commit id")
        listed = entry["fixes"]
        if (
            not isinstance(listed, list) or len(set(listed)) != len(listed)
            or not all(isinstance(fix, str) and fix in seen for fix in listed)
        ):
            raise ManifestError(f"{tag} fixes must list distinct commits from required_fixes")
    window = value["window"]
    if (
        not isinstance(window, list) or not window
        or not all(isinstance(tag, str) and tag in toolchains for tag in window)
        or window != sorted(set(window), key=version_key)
    ):
        raise ManifestError("window must list distinct toolchains entries in release order")
    return value


def patch_zero_fallback(tag: str, base_tag: str) -> bool:
    match = TAG_RE.fullmatch(tag)
    return (
        match is not None and match.group("rc") is None and int(match.group("patch")) > 0
        and base_tag == f"v{match.group('major')}.{match.group('minor')}.0"
    )


def supported_tags(manifest: dict[str, Any]) -> list[str]:
    """Every Lean version with a pinned fork commit, in release order."""
    return sorted(manifest["toolchains"], key=version_key)


def window_tags(manifest: dict[str, Any]) -> list[str]:
    """The Lean versions whose renders get every required fix."""
    return list(manifest["window"])


def checked_manifest() -> dict[str, Any]:
    """The checked-in manifest; a broken one is Palomar's fault."""
    try:
        return load_manifest()
    except ManifestError as error:
        raise VerificationError(
            str(error),
            code="palomar.verso_manifest_invalid",
            owner="palomar",
            next_action="Do not change the repository; Palomar must repair verso-toolchains.json.",
        ) from error


def pinned_entry(toolchain: str, manifest: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The pinned Verso fork entry for a toolchain, or None for best-effort rendering."""
    if manifest is None:
        manifest = checked_manifest()
    tag = toolchain_tag(toolchain)
    return manifest["toolchains"].get(tag) if tag is not None else None


# Computing the window.


def git_output(*argv: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", *argv], cwd=cwd, check=True, capture_output=True, text=True, timeout=600,
    ).stdout


def lean_release_tags(remote: str = f"https://github.com/{LEAN4_REPOSITORY}") -> list[str]:
    tags = set()
    for line in git_output("ls-remote", "--tags", remote).splitlines():
        ref = line.split("\t")[-1].removesuffix("^{}")
        name = ref.removeprefix("refs/tags/")
        if TAG_RE.fullmatch(name):
            tags.add(name)
    return sorted(tags, key=version_key)


def default_branch_toolchain(repository: str, branch: str) -> str:
    """Read one branch's lean-toolchain with a shallow fetch: no API quota."""
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        git_output("init", "--quiet", cwd=work)
        git_output("fetch", "--quiet", "--depth=1", f"https://github.com/{repository}",
                   f"refs/heads/{branch}", cwd=work)
        return git_output("show", "FETCH_HEAD:lean-toolchain", cwd=work).strip()


def compute_window(tags: list[str], toolchains: dict[str, str]) -> dict[str, list[str]]:
    """The supported release tags, each with the reasons it is supported."""
    releases = sorted((t for t in tags if TAG_RE.fullmatch(t)), key=version_key)
    stable = [t for t in releases if is_stable(t)]
    window: dict[str, list[str]] = {}
    for tag in stable[-2:]:
        window.setdefault(tag, []).append("one of the two most recent stable Lean releases")
    candidates = [t for t in releases if not is_stable(t)]
    if candidates:
        newest = candidates[-1]
        if not stable or version_key(stable[-1]) < version_key(newest):
            window.setdefault(newest, []).append("the most recent Lean release candidate")
    for label, toolchain in toolchains.items():
        tag = toolchain_tag(toolchain)
        if tag is None:
            raise ValueError(f"{label} uses {toolchain!r}, which is not a Lean release")
        window.setdefault(tag, []).append(f"the Lean version of {label}")
    return {tag: window[tag] for tag in sorted(window, key=version_key)}


def current_window() -> dict[str, list[str]]:
    toolchains = {
        label: default_branch_toolchain(repository, branch)
        for label, repository, branch in TOOLCHAIN_SOURCES
    }
    return compute_window(lean_release_tags(), toolchains)


# Checking the manifest against the fork.


@dataclass
class Repository:
    """A local clone holding the fork's palomar branches and upstream's history."""

    path: Path

    def git(self, *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *argv], cwd=self.path, check=check, capture_output=True, text=True, timeout=600,
        )

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        result = self.git("merge-base", "--is-ancestor", ancestor, descendant, check=False)
        if result.returncode not in (0, 1):
            raise RuntimeError(result.stderr.strip())
        return result.returncode == 0

    def resolve(self, ref: str) -> str | None:
        result = self.git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        return result.stdout.strip() or None

    def patch_id(self, commit: str) -> str | None:
        diff = self.git("show", "--format=", commit).stdout
        result = subprocess.run(
            ["git", "patch-id", "--stable"], cwd=self.path, input=diff,
            capture_output=True, text=True, check=True,
        )
        return result.stdout.split()[0] if result.stdout.strip() else None


def fetch_repositories(directory: Path, fork: str, upstream: str) -> Repository:
    repository = Repository(directory)
    repository.git("init", "--quiet", "--bare")
    repository.git("fetch", "--quiet", "--no-tags", fork, "+refs/heads/palomar/*:refs/fork/palomar/*")
    repository.git("fetch", "--quiet", "--no-tags", upstream,
                   "+refs/heads/main:refs/upstream/main", "+refs/tags/*:refs/tags/*")
    return repository


def fix_evidence(
    repository: Repository, fix: str, base: str, commit: str, carried: list[str]
) -> str | None:
    """How this fork commit contains an upstream fix, or None if it does not."""
    if repository.is_ancestor(fix, base):
        return "in the release"
    marker = f"(cherry picked from commit {fix})"
    for candidate in carried:
        if marker in repository.git("log", "-1", "--format=%B", candidate).stdout:
            return f"cherry-picked as {candidate[:12]}"
    wanted = repository.patch_id(fix)
    for candidate in carried:
        if wanted is not None and repository.patch_id(candidate) == wanted:
            return f"same patch as {candidate[:12]}"
    return None


def contained_fixes(
    repository: Repository, fixes: list[dict[str, Any]], base: str, commit: str
) -> dict[str, str]:
    """Each required fix this fork commit contains, with how it contains it."""
    carried = repository.git("rev-list", "--reverse", f"{base}..{commit}").stdout.split()
    found = {}
    for fix in fixes:
        how = fix_evidence(repository, fix["commit"], base, commit, carried)
        if how is not None:
            found[fix["commit"]] = how
    return found


def manifest_problems(
    manifest: dict[str, Any], repository: Repository
) -> tuple[list[str], list[str]]:
    """Problems with the pinned fork commits, and a line of evidence per entry.

    Every entry must name its branch's head, build on its upstream release,
    carry only cherry-picks of required fixes, and list in ``fixes`` exactly
    the required fixes it contains. A window entry must contain all of them;
    an entry outside the window keeps the fixes it has. Every ``palomar/*``
    branch of the fork must have an entry, since branches are never retired.
    """
    problems: list[str] = []
    evidence: list[str] = []
    fixes = manifest["required_fixes"]
    window = set(window_tags(manifest))
    for fix in fixes:
        if repository.resolve(fix["commit"]) is None:
            problems.append(f"required fix {fix['commit']} is not an upstream commit")
        elif not repository.is_ancestor(fix["commit"], "refs/upstream/main"):
            problems.append(f"required fix {fix['commit']} is not on upstream main")
    branches = {
        ref.removeprefix("refs/fork/")
        for ref in repository.git("for-each-ref", "--format=%(refname)", "refs/fork/palomar/").stdout.split()
    }
    listed_branches = {entry["branch"] for entry in manifest["toolchains"].values()}
    for branch in sorted(branches - listed_branches):
        problems.append(
            f"the fork has {branch}, but verso-toolchains.json has no entry for it; "
            "branches are never retired, so restore its entry"
        )
    for tag in supported_tags(manifest):
        entry = manifest["toolchains"][tag]
        commit, base = entry["commit"], entry["base_commit"]
        branch_head = repository.resolve(f"refs/fork/{entry['branch']}")
        if branch_head is None:
            problems.append(f"{tag}: the fork has no branch {entry['branch']}")
            continue
        if branch_head != commit:
            problems.append(
                f"{tag}: {entry['branch']} is at {branch_head[:12]}, but the manifest pins {commit[:12]}"
            )
        upstream_base = repository.resolve(f"refs/tags/{entry['base_tag']}")
        if upstream_base != base:
            problems.append(f"{tag}: upstream {entry['base_tag']} is not {base[:12]}")
            continue
        if entry["base_tag"] != tag and repository.resolve(f"refs/tags/{tag}") is not None:
            problems.append(f"{tag}: upstream has its own {tag} release, so the branch must build on it")
        if repository.resolve(commit) is None or not repository.is_ancestor(base, commit):
            problems.append(f"{tag}: {commit[:12]} does not build on {entry['base_tag']}")
            continue
        toolchain = repository.git("show", f"{commit}:lean-toolchain", check=False).stdout.strip()
        if toolchain != f"{TOOLCHAIN_PREFIX}{entry['base_tag']}":
            problems.append(f"{tag}: {commit[:12]} builds with {toolchain!r}")
        found = contained_fixes(repository, fixes, base, commit)
        in_window = tag in window
        for fix in fixes:
            label = f"upstream {fix['commit'][:12]} (verso#{fix['pull_request']}, {fix['summary']})"
            if fix["commit"] in found:
                if fix["commit"] not in entry["fixes"]:
                    problems.append(
                        f"{tag}: {entry['branch']} contains {label}, but its fixes do not list it"
                    )
            elif in_window:
                problems.append(f"{tag}: {entry['branch']} lacks {label}")
            elif fix["commit"] in entry["fixes"]:
                problems.append(f"{tag}: its fixes list {label}, which {entry['branch']} lacks")
        listed = {fix["commit"] for fix in fixes}
        carried = repository.git("rev-list", "--reverse", f"{base}..{commit}").stdout.split()
        for candidate in carried:
            body = repository.git("log", "-1", "--format=%B", candidate).stdout
            picked = re.findall(r"\(cherry picked from commit ([0-9a-f]{40})\)", body)
            if not picked or not set(picked) <= listed:
                problems.append(
                    f"{tag}: {candidate[:12]} on {entry['branch']} is not a cherry-pick of a required fix"
                )
        number = {fix["commit"]: fix["pull_request"] for fix in fixes}
        status = "in the window" if in_window else "outside the window, kept"
        evidence.append(
            f"{tag} ({status}): {commit[:12]} on {entry['base_tag']}; "
            + ("; ".join(f"verso#{number[fix]} {how}" for fix, how in found.items()) or "no required fixes")
        )
    return problems, evidence


def window_problems(manifest: dict[str, Any], window: dict[str, list[str]]) -> list[str]:
    """Differences between the manifest's window and today's computed one.

    A version leaving the window stays in ``toolchains``; only ``window``
    changes. A version entering it needs an entry with every required fix.
    """
    problems = []
    recorded = set(window_tags(manifest))
    for tag in sorted(set(window) - recorded, key=version_key):
        where = "an entry" if tag in manifest["toolchains"] else "no entry"
        problems.append(
            f"{tag} is in the support window ({'; '.join(window[tag])}), but not in the manifest's "
            f"window, and has {where} in toolchains"
        )
    for tag in sorted(recorded - set(window), key=version_key):
        problems.append(
            f"{tag} has left the support window: remove it from the manifest's window, "
            "and keep its toolchains entry"
        )
    return problems


def baseline_problems(manifest: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Entries or recorded fixes that the baseline manifest has and this one dropped.

    Branches are never retired and a version only gains fixes, so each
    baseline entry must remain, on the same branch and release, listing at
    least the fixes it listed.
    """
    problems = []
    toolchains = baseline.get("toolchains")
    if not isinstance(toolchains, dict):
        return problems
    for tag, old in sorted(toolchains.items()):
        entry = manifest["toolchains"].get(tag)
        if entry is None:
            problems.append(f"{tag} was removed from verso-toolchains.json; branches are never retired")
            continue
        if not isinstance(old, dict):
            continue
        for key in ("branch", "base_tag"):
            if key in old and old[key] != entry[key]:
                problems.append(f"{tag}: {key} changed from {old[key]!r} to {entry[key]!r}")
        dropped = [fix for fix in old.get("fixes", []) if fix not in entry["fixes"]]
        for fix in dropped:
            problems.append(
                f"{tag}: upstream {fix[:12]} was dropped from its fixes; a version only gains fixes"
            )
    return problems


def ci_matrix(manifest: dict[str, Any]) -> list[dict[str, str]]:
    """One fixture render per entry: every pinned commit must keep building."""
    return [
        {"tag": tag, "commit": manifest["toolchains"][tag]["commit"]}
        for tag in supported_tags(manifest)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    window_command = commands.add_parser("window", help="print today's support window")
    window_command.add_argument("--json", action="store_true")
    matrix_command = commands.add_parser("matrix", help="print each entry as a JSON CI matrix")
    matrix_command.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    check_command = commands.add_parser("check", help="check the manifest against the window and fork")
    check_command.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    check_command.add_argument("--baseline", type=Path,
                               help="an earlier verso-toolchains.json whose entries must remain")
    check_command.add_argument("--fork", default=f"https://github.com/{FORK_REPOSITORY}")
    check_command.add_argument("--upstream", default=f"https://github.com/{UPSTREAM_REPOSITORY}")
    check_command.add_argument("--skip-window", action="store_true",
                               help="check the fork commits only")
    check_command.add_argument("--report", type=Path, help="also write the result as Markdown here")
    arguments = parser.parse_args(argv)

    if arguments.command == "window":
        window = current_window()
        if arguments.json:
            print(json.dumps(window, indent=2))
        else:
            for tag, reasons in window.items():
                print(f"{tag}: {'; '.join(reasons)}")
        return 0

    manifest = load_manifest(arguments.manifest)
    if arguments.command == "matrix":
        print(json.dumps(ci_matrix(manifest)))
        return 0

    problems: list[str] = []
    window: dict[str, list[str]] = {}
    if not arguments.skip_window:
        window = current_window()
        problems.extend(window_problems(manifest, window))
    if arguments.baseline is not None:
        baseline = json.loads(arguments.baseline.read_text(encoding="utf-8"))
        problems.extend(baseline_problems(manifest, baseline if isinstance(baseline, dict) else {}))
    with tempfile.TemporaryDirectory() as directory:
        repository = fetch_repositories(Path(directory), arguments.fork, arguments.upstream)
        fork_problems, evidence = manifest_problems(manifest, repository)
    problems.extend(fork_problems)

    lines = []
    if window:
        lines.append("Support window computed today:")
        lines.extend(f"- {tag}: {'; '.join(reasons)}" for tag, reasons in window.items())
        lines.append("")
    lines.append("Pinned Verso commits:")
    lines.extend(f"- {line}" for line in evidence)
    lines.append("")
    if problems:
        lines.append("Problems:")
        lines.extend(f"- {problem}" for problem in problems)
    else:
        lines.append(
            "verso-toolchains.json matches the support window, every window branch has every "
            "fix, and every branch keeps the fixes it lists."
        )
    text = "\n".join(lines) + "\n"
    print(text, end="")
    if arguments.report:
        arguments.report.write_text(text, encoding="utf-8")
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
