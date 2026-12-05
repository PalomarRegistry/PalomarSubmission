"""Materialize maintainer-pinned con-ron and con-leche updates independently of the compiler.

Only the manifest shipped with this verifier can select an update. Submitted
Lake files, environment variables and configuration cannot choose a checker.
Both checkers of an update come from one official Lean release, so con-leche
is always the reference implementation con-ron is proved to match.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts.trusted_download import (
    DownloadAuthenticationError,
    DownloadPermanentError,
    DownloadTransientError,
    download,
)
from scripts.verification_errors import VerificationError

MANIFEST = Path(__file__).resolve().parent.parent / "checker-revisions.json"
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?")


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate checker manifest key: {key}")
        result[key] = value
    return result


CHECKERS = ("con-ron", "con-leche")


def revision_manifest() -> dict[str, dict[str, Any]]:
    document = json.loads(MANIFEST.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if set(document) != {"schema_version", "checkers"} or document["schema_version"] != 2:
        raise ValueError("unsupported checker revision manifest")
    revisions = document["checkers"]
    if not isinstance(revisions, dict):
        raise ValueError("checker revisions must be keyed by exact source toolchain")
    for source, revision in revisions.items():
        if not source.startswith("leanprover/lean4:") or not TAG.fullmatch(source.split(":")[-1]):
            raise ValueError("invalid checker source toolchain")
        if not isinstance(revision, dict) or set(revision) != {
            "release_tag", "release_commit", "archive_sha256", "binary_sha256",
        }:
            raise ValueError("invalid checker revision fields")
        if not isinstance(revision["release_tag"], str) or not TAG.fullmatch(revision["release_tag"]):
            raise ValueError("invalid checker release tag")
        for field, length in (("release_commit", 40), ("archive_sha256", 64)):
            if not isinstance(revision[field], str) or not re.fullmatch(
                r"[0-9a-f]{" + str(length) + "}", revision[field]
            ):
                raise ValueError(f"invalid checker {field}")
        binaries = revision["binary_sha256"]
        if not isinstance(binaries, dict) or set(binaries) != set(CHECKERS) or not all(
            isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in binaries.values()
        ):
            raise ValueError("invalid checker binary_sha256")
    return revisions


def selected_revision(toolchain: str) -> dict[str, Any] | None:
    return revision_manifest().get(toolchain)


def verify_release_commits(resolve: Callable[[str, str], str]) -> None:
    """CI authenticates every mapped release, including non-fixture toolchains."""
    releases = {(value["release_tag"], value["release_commit"]) for value in revision_manifest().values()}
    for tag, commit in sorted(releases):
        if resolve("leanprover/lean4", tag) != commit:
            raise ValueError(f"pinned checker release commit disagrees with the official tag {tag}")


def bundled_checkers(lean_prefix: Path) -> dict[str, Path | None]:
    """The toolchain's own checker executables, or None where it bundles none."""
    found: dict[str, Path | None] = {}
    for name in CHECKERS:
        path = lean_prefix / "bin" / name
        usable = not path.is_symlink() and path.is_file() and os.access(path, os.X_OK)
        found[name] = path.resolve(strict=True) if usable else None
    return found


def materialize_checkers(
    toolchain: str, bundled: dict[str, Path | None], destination: Path
) -> tuple[dict[str, Path], dict[str, dict[str, Any]]]:
    """Return each checker's executable and public provenance; never fall back on failure.

    A toolchain the manifest names gets both checkers from the one pinned
    release. Any other toolchain must bundle both itself.
    """
    archive = None
    try:
        revision = selected_revision(toolchain)
        if revision is None:
            missing = [name for name in CHECKERS if bundled.get(name) is None]
            if missing:
                raise VerificationError(
                    f"the selected Lean toolchain does not bundle: {', '.join(missing)}",
                    code="palomar.toolchain_incomplete",
                    owner="palomar",
                    next_action=(
                        "Do not change the repository. Palomar must add support for this Lean release."
                    ),
                )
            return (
                {name: bundled[name] for name in CHECKERS},  # type: ignore[misc]
                {name: {"kind": "bundled", "source_toolchain": toolchain} for name in CHECKERS},
            )
        if platform.system() != "Linux" or platform.machine() != "x86_64":
            raise ValueError("pinned checker updates currently require Linux x86_64")
        destination.mkdir(parents=True, exist_ok=False)
        release = revision["release_tag"]
        stem = f"lean-{release.removeprefix('v')}-linux"
        url = f"https://github.com/leanprover/lean4/releases/download/{release}/{stem}.tar.zst"
        archive = destination / "release.tar.zst"
        download(url, archive, revision["archive_sha256"], max_bytes=700 * 1024 * 1024)
        executables: dict[str, Path] = {}
        provenance: dict[str, dict[str, Any]] = {}
        for name in CHECKERS:
            # The archive is authenticated before parsing, and only this exact
            # member is written to stdout. tar never extracts paths onto the host.
            completed = subprocess.run(
                ["tar", "--zstd", "-xOf", str(archive), "--", f"{stem}/bin/{name}"],
                capture_output=True, check=True, timeout=300,
            )
            binary = completed.stdout
            expected = revision["binary_sha256"][name]
            if hashlib.sha256(binary).hexdigest() != expected:
                raise DownloadAuthenticationError(f"{name} binary checksum mismatch")
            executable = destination / name
            executable.write_bytes(binary)
            executable.chmod(0o555)
            executables[name] = executable.resolve()
            provenance[name] = {
                "kind": "maintainer-pinned-release", "source_toolchain": toolchain,
                "release_tag": release, "release_commit": revision["release_commit"],
                "archive_sha256": revision["archive_sha256"], "binary_sha256": expected,
                "archive_url": url,
            }
        return executables, provenance
    except VerificationError:
        raise
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, RuntimeError) as error:
        # Never leave one authenticated checker beside a failed one.
        for name in CHECKERS:
            (destination / name).unlink(missing_ok=True)
        code, retryable = "palomar.checker_policy_invalid", False
        if isinstance(error, DownloadAuthenticationError):
            code = "palomar.checker_authentication_failed"
        elif isinstance(error, (DownloadTransientError, subprocess.TimeoutExpired)):
            code, retryable = "provider.checker_download_failed", True
        elif isinstance(error, DownloadPermanentError):
            code = "provider.checker_download_refused"
        elif isinstance(error, subprocess.CalledProcessError):
            code = "palomar.checker_install_failed"
        raise VerificationError(
            "Palomar could not authenticate the selected checker update",
            code=code, owner="provider" if code.startswith("provider.") else "palomar",
            detail=str(error)[:1500],
            next_action=(
                "Do not change the repository. Retry the same commit later."
                if retryable
                else "Palomar must repair its pinned checker release; do not change the submission."
            ),
            retryable=retryable,
        ) from error
    finally:
        if archive is not None:
            archive.unlink(missing_ok=True)
