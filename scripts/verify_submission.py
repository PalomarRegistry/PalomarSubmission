#!/usr/bin/env python3
"""Prepare and mechanically verify one Palomar submission."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))

from scripts import (  # noqa: E402
    confidential_source,
    lean_start_wait,
    seccomp_filter,
    submission_contract,
)
from scripts.orcid_validation import validate_records as validate_orcid_records  # noqa: E402
from scripts.source_requirements import inspect_lean_sources, lean_source_files  # noqa: E402
from scripts.verification_errors import (  # noqa: E402
    FormalizationValidationError,
    VerificationError,
)
from scripts.verification_profile import (  # noqa: E402
    PROFILE_PATH,
    VerificationProfileError,
    check_host,
    effective_memory_bytes,
    load_profile,
    profile_digest,
)
from scripts.workflow_inputs import WorkflowInputError, report_identity  # noqa: E402

MAX_SOURCE_BYTES = 500 * 1024 * 1024
GIT_NO_AUTO_MAINTENANCE = ("-c", "gc.auto=0", "-c", "maintenance.auto=false")
MAX_LICENSE_BYTES = 1024 * 1024
MAX_CHALLENGE_BYTES = 100 * 1024
MAX_CHALLENGE_LINES = 1000
MAX_CONFIGURATION_BYTES = 1024 * 1024
MAX_CORRECTION_BASELINE_BYTES = 2 * 1024 * 1024
STANDARD_AXIOMS = {"propext", "Quot.sound", "Classical.choice"}
# `lake comparator` runs Lean's own kernel and no external kernel. The
# mandatory second kernel is con-ron, replayed on the same protected export in
# its own sandbox. When con-ron cannot decide because it reached a time,
# memory, size, fuel or stack limit, it runs once more with a much larger
# worker stack and time limit; if it still cannot decide, verification stops
# as Palomar's to examine. No other checker decides in its place. NanoDa then
# runs as an advisory checker. A maintainer-pinned con-ron release may be
# selected in `checker-revisions.json`.
PROTECTED_KERNELS: tuple[tuple[str, str], ...] = ()
# How many workers con-ron replays the export with comes from the profile
# (`con_ron_jobs`; see con_ron_jobs below). DEFAULT_CON_RON_JOBS applies when
# the profile does not set one.
DEFAULT_CON_RON_JOBS = 2
# con-ron's first attempt is capped at an hour, and at half of what is left,
# so its retry always has at least as long. con-ron took 6,057 s on the four
# colour entry, so a slow proof needs the retry: it may use half of the time
# then left, which on a 23-hour profile is many hours.
CON_RON_REPLAY_SECONDS = 60 * 60
# Both checkers honour LEAN_STACK_SIZE_KB for their worker threads. A
# synthetic deep term overflowed at 1 GiB and passed at 4 GiB, so the retry
# gives each worker 4 GiB. Stack pages count against the phase's memory only
# when touched, but the workers' stacks together never get more than half of
# the memory this job may use, so that the export itself still fits.
CON_RON_RETRY_STACK_BYTES = 4 * 1024 ** 3
# The non-verdicts a retry with more stack and time may cure. An unsupported
# feature, or output con-ron does not recognise, is not retried.
CON_RON_RETRY_REASONS = frozenset({"capacity", "size-limit", "fuel-exhausted", "stack-overflow"})
# NanoDa is advisory and runs last. Its own caps keep a capacity failure (it
# needed 249 GiB before failing at its 31-bit limit on one submission) from
# consuming the run: a share of the worker's memory and half an hour.
NANODA_SECONDS = 30 * 60
NANODA_MEMORY_PERCENT = 60
NANODA_THREADS = 4
REPORT_RESERVE_SECONDS = 60
# The toolchain binaries a verification runs, each digested into the record.
TOOLCHAIN_TOOLS = ("lake", "lean", "leanexport", "leanchecker", "nanoda_bin", "con-ron")
BWRAP_SOURCE_TAG_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
# `lake comparator` exits 2 when it could not run at all and 1 both when it has
# found against the submission and when a step of its own failed. What it
# prints tells the two apart (Lake/Check/Compare.lean, Axioms.lean and
# CLI/Check.lean at v4.35.0-rc2). No candidate code runs in the judge phase,
# but the transcript quotes declaration names the submitter chose, so every
# marker is anchored to the start of its line and the names are kept free of
# control characters: a name cannot begin a line of its own.
COMPARATOR_VERDICT_RE = re.compile(
    r"^error: (?:"
    r"Const not found in challenge|Const not found in solution|Constant not found in solution"
    r"|Const does not match between challenge and target"
    r"|Challenge and solution constant kind don't match"
    r"|Challenge and solution theorem statement do not match"
    r"|Challenge constant is not a definition|Solution constant is not a definition"
    r"|Solution constant is not a theorem|Illegal axiom detected)",
    re.MULTILINE,
)
# `runExternalKernel` says "rejected" for every nonzero kernel exit, a crash
# included, so a kernel's word alone is not a verdict. Lean's own kernel runs
# last and is the arbiter: its rejection is the submission's; an independent
# kernel failing while Lean's accepts is Palomar's to look at.
COMPARATOR_KERNEL_REJECTED_RE = re.compile(r"^(?P<kernel>[^\n]+) kernel rejected the solution$", re.MULTILINE)
COMPARATOR_LEAN_KERNEL = "Lean default"
COMPARATOR_INFRASTRUCTURE_RE = re.compile(
    r"^(?:bwrap: |Error while interacting with |error: Error while interacting with )", re.MULTILINE
)
COMPARATOR_REQUIRED_KEYS = {
    "challenge_module",
    "solution_module",
    "theorem_names",
    "permitted_axioms",
}
COMPARATOR_ALLOWED_KEYS = COMPARATOR_REQUIRED_KEYS | {
    "definition_names",
    "enable_nanoda",
}
COMPILED_ARTIFACT_SUFFIXES = {
    ".a",
    ".bc",
    ".dll",
    ".dylib",
    ".ilean",
    ".ir",
    ".o",
    ".obj",
    ".olean",
    ".so",
    ".trace",
}
# The module system's sidecars are double-suffixed, so `Path.suffix` reports
# `.private`/`.server` and the table above cannot match them on its own.
COMPILED_ARTIFACT_NAME_SUFFIXES = (".olean.private", ".olean.server")
MAX_STAGED_LAKE_METADATA_FILES = 512
# Above this many module targets a trusted root is built whole, which bounds argv.
MAX_TRUSTED_ROOT_TARGETS = 4096
MAX_STAGED_LAKE_METADATA_BYTES = 8 * 1024**3
STAGED_LAKE_CONTROL_NAMES = {
    "lake-manifest.json",
    "lakefile.ilean",
    "lakefile.lean",
    "lakefile.olean",
    "lakefile.toml",
    "lean-toolchain",
}
STAGED_LAKE_CONTROL_DIRECTORIES = {"build", "config", "packages"}
# A Lean toolchain, as a comparable version. Release candidates sort before the
# release they lead to, so v4.31.0-rc2 < v4.31.0, and anything that does not
# parse is refused rather than guessed at.
TOOLCHAIN_RE = re.compile(
    r"^leanprover/lean4:v(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)"
    r"(?:-rc(?P<rc>[0-9]+))?$"
)
VERSION_RE = re.compile(
    r"^v(?P<major>[0-9]+)\.(?P<minor>[0-9]+)\.(?P<patch>[0-9]+)"
    r"(?:-rc(?P<rc>[0-9]+))?$"
)


def parse_lean_version(value: str, pattern: re.Pattern[str]) -> tuple[int, int, int, int, int]:
    match = pattern.fullmatch(value.strip())
    if not match:
        raise VerificationError(
            f"unsupported Lean toolchain: {value!r}", code="toolchain.invalid"
        )
    rc = match.group("rc")
    # The fourth element orders a release candidate before its release.
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        0 if rc else 1,
        int(rc) if rc else 0,
    )


def toolchain_release_tag(toolchain: str) -> str:
    """The tag in Palomar's tooling repositories that matches this toolchain.

    The version is derived rather than looked up in a table that has to be
    edited for every release and is stale the moment it is not. Tool-specific
    policy may subsequently fall back from a missing stable patch tag to the
    release line's patch-zero tag.
    """
    match = TOOLCHAIN_RE.fullmatch(toolchain.strip())
    if not match:
        raise VerificationError(f"unsupported Lean toolchain: {toolchain!r}")
    return "v" + toolchain.strip().split(":v", 1)[1]


def supported_toolchain(toolchain: str) -> str:
    """Refuse a toolchain below the floor Palomar's tooling supports."""
    settings = json.loads((ROOT / "toolchains.json").read_text(encoding="utf-8"))
    if not isinstance(settings, dict) or set(settings) != {"schema_version", "minimum"}:
        raise VerificationError(
            "toolchains.json must contain exactly schema_version and minimum",
            code="palomar.toolchain_policy_invalid",
            owner="palomar",
            next_action="Do not change the repository; Palomar must repair its toolchain policy.",
        )
    if type(settings["schema_version"]) is not int or settings["schema_version"] != 2:
        raise VerificationError(
            "toolchains.json does not use schema version 2",
            code="palomar.toolchain_policy_invalid",
            owner="palomar",
            next_action="Do not change the repository; Palomar must repair its toolchain policy.",
        )
    minimum = settings.get("minimum")
    if not isinstance(minimum, str) or not VERSION_RE.fullmatch(minimum):
        raise VerificationError(
            "toolchains.json does not record a valid minimum",
            code="palomar.toolchain_policy_invalid",
            owner="palomar",
            next_action="Do not change the repository; Palomar must repair its toolchain policy.",
        )
    if parse_lean_version(toolchain, TOOLCHAIN_RE) < parse_lean_version(minimum, VERSION_RE):
        raise VerificationError(
            f"Lean toolchain {toolchain} is older than the minimum Palomar supports ({minimum})",
            code="toolchain.unsupported",
        )
    return toolchain_release_tag(toolchain)


def resolve_release_commit(repository: str, tag: str) -> str:
    """The commit a tooling release points at.

    The tag is resolved once and the commit it named is recorded in the
    mechanical report, so a record always says exactly which revision of
    Palomar's own tooling checked it, whatever the tag says afterwards.
    """
    try:
        # A two-ref listing that takes two minutes is a stalled connection.
        proc = git_fetch(
            ["git", "ls-remote", f"https://github.com/{repository}", f"refs/tags/{tag}^{{}}",
             f"refs/tags/{tag}"],
            remote=f"https://github.com/{repository}",
            timeout=120,
            retry_timeouts=True,
        )
    except VerificationError as error:
        if error.code == "provider.github_fetch_failed":
            raise
        raise VerificationError(
            f"could not read {repository} releases",
            code="provider.release_lookup_failed",
            owner="provider",
            next_action="Do not change the repository. Retry the same commit later.",
            retryable=True,
            detail=str(error)[-1_500:],
        ) from error
    commits = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and submission_contract.SHA_RE.fullmatch(parts[0]):
            commits[parts[1]] = parts[0]
    # An annotated tag resolves through its peeled ref; prefer that.
    commit = commits.get(f"refs/tags/{tag}^{{}}") or commits.get(f"refs/tags/{tag}")
    if not commit:
        raise VerificationError(
            f"{repository} has published no {tag} release",
            code="palomar.toolchain_release_missing",
            owner="palomar",
            next_action=(
                "Do not change the repository. Palomar must add support for this Lean release."
            ),
        )
    return commit


def toolchain_commit(toolchain: str) -> str:
    """The lean4 commit the submitted toolchain's release tag names.

    Every tool that judges the submission (`lake comparator`, `leanexport`,
    `leanchecker` and the bundled kernels) ships in that release, so this one
    commit is the provenance of all of them; the record carries it together
    with the digests of the installed binaries.
    """
    return resolve_release_commit("leanprover/lean4", supported_toolchain(toolchain))


LICENSE_FILE_RE = re.compile(
    r"^(?:licen[cs]e|copying|unlicense|ofl)(?:\.(?:md|markdown|txt))?$",
    re.IGNORECASE,
)
MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_']*(?:\.[A-Za-z_][A-Za-z0-9_']*)*$")
OFFICIAL_REF_RE = re.compile(r"^refs/heads/[A-Za-z0-9._/-]+$")
SANDBOX_ENVIRONMENT = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LEAN_PATH",
    "LEAN_SRC_PATH",
    "LEAN_ABORT_ON_PANIC",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_TERMINAL_PROMPT",
    "MATHLIB_CACHE_DIR",
    "MATHLIB_CACHE_GET_URL",
    "LAKE_PKG_URL_MAP",
    # Set only for a qualified root's trusted Lake cache restore (build_allowlisted_roots);
    # stripped from every inherited environment by `strip_trusted_lake_cache_environment`.
    "LAKE_CACHE_DIR",
    "LAKE_CONFIG",
    "LAKE_NO_CACHE",
    "COMPARATOR_BWRAP",
    "PALOMAR_PROTECTED_CHALLENGE_MODULE",
    # Set only by the verifier, for con-ron's retry (CON_RON_RETRY_STACK_BYTES).
    "LEAN_STACK_SIZE_KB",
    # Set only by the verifier, for the solution build on a profile that caps
    # it (solution_build_threads in execution-profiles.json).
    "LEAN_NUM_THREADS",
)


class LicenseValidationError(VerificationError):
    """The submitted repository does not satisfy the licence policy."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="license.mismatch",
            field="project.license",
            repairable=True,
            next_action=(
                "Make project.license agree with the repository license file, commit the "
                "change, and make a new submission."
            ),
        )


class LicenseDetectorError(VerificationError):
    """The trusted SPDX detector failed rather than rejecting submitted terms."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            code="palomar.license_detector_failed",
            owner="palomar",
            next_action=(
                "Do not change the repository. Retry the same commit later; report the "
                "workflow URL if the problem recurs."
            ),
            retryable=True,
        )


class ResourceExhausted(VerificationError):
    """The available worker could not complete a verification phase."""

    def __init__(self, message: str, *, kind: str = "other") -> None:
        self.kind = kind
        super().__init__(
            message,
            code="provider.resource_exhausted",
            owner="provider",
            next_action=(
                "Inspect the reported resource limit and build usage. If the workload repeatedly "
                "exceeds the worker's capacity, reduce its resource use or arrange sufficient "
                "capacity before retrying. Retry an unchanged commit only after addressing "
                "the reported condition. Normal submission cooldowns still apply."
            ),
            retryable=True,
        )


# Stages whose workload is Palomar's preparation of allowlisted dependencies.
TRUSTED_DEPENDENCY_STAGES = frozenset({"trusted-cache", "trusted-roots"})
DIAGNOSTICS_SCHEMA_VERSION = 1
MAX_DIAGNOSTICS = 50
PALOMAR_OWNED_STAGES = frozenset(
    {
        "setup",
        "confinement-initial",
        "confinement-final",
        "trusted-cache",
        "trusted-roots",
        "comparator-preflight",
        "challenge-export",
        "resource-exhausted",
    }
)


def report_diagnostic(
    report: dict[str, Any],
    error: BaseException,
    *,
    stage: str | None = None,
    owner: str | None = None,
) -> None:
    """Append bounded public diagnostics without changing successful reports."""
    current_stage = stage or str(report.get("stage") or "unknown")
    if isinstance(error, FormalizationValidationError):
        for issue in error.issues:
            report_diagnostic(report, issue, stage=current_stage)
        return
    if isinstance(error, VerificationError):
        diagnostic = error.diagnostic(current_stage)
        reclassified_to_palomar = False
        if owner is not None:
            diagnostic["owner"] = owner
            reclassified_to_palomar = owner == "palomar" and error.owner == "submitter"
        elif error.owner == "submitter" and current_stage in PALOMAR_OWNED_STAGES:
            diagnostic["owner"] = "palomar"
            reclassified_to_palomar = True
        if reclassified_to_palomar:
            diagnostic["retryable"] = True
            diagnostic["repairable"] = False
            diagnostic["next_action"] = (
                "Do not change the repository. Retry the same commit later; report the "
                "workflow URL if the problem recurs."
            )
    else:
        diagnostic = VerificationError(
            "Palomar could not complete this check.",
            code="palomar.internal_error",
            owner="palomar",
            next_action=(
                "Do not change the repository. Retry the same commit later; report the "
                "workflow URL if the problem recurs."
            ),
            retryable=True,
        ).diagnostic(current_stage)
        diagnostic["explanation"] = f"{type(error).__name__}: {str(error)[:1_500]}"
    diagnostics = report.setdefault("diagnostics", [])
    if not isinstance(diagnostics, list) or len(diagnostics) >= MAX_DIAGNOSTICS:
        return
    key = (diagnostic["code"], diagnostic["summary"], diagnostic.get("field"))
    if any(
        isinstance(item, dict)
        and (item.get("code"), item.get("summary"), item.get("field")) == key
        for item in diagnostics
    ):
        return
    report["diagnostics_schema_version"] = DIAGNOSTICS_SCHEMA_VERSION
    report["formalization_profile_version"] = submission_contract.FORMALIZATION_PROFILE_VERSION
    diagnostics.append(diagnostic)


MAX_CAPTURE_BYTES = 8 * 1024 * 1024
VERIFICATION_PROFILE = load_profile()
VERIFICATION_LIMITS = VERIFICATION_PROFILE["limits"]
# The per-phase ceiling: twelve hours, or the selected profile's whole budget
# when that is longer, so one phase of a long operator-launched run is bounded
# by the shared deadline rather than cut short below it.
EXECUTION_BUDGET_SECONDS = max(12 * 60 * 60, VERIFICATION_LIMITS["execution_budget_seconds"])


def con_ron_jobs() -> int:
    """How many workers con-ron replays the export with on this profile.

    Each worker adds memory: #157/#158 measured the 734 MB li2 export at
    about 10.7 GiB with 2 workers and 17.6 GiB with 4, with runtime about
    25 minutes either way. 2 fits the smallest runners, so it is the default;
    a profile with more memory sets `con_ron_jobs` in execution-profiles.json.
    Compare peak memory and runtime on representative large exports before
    changing a profile's count.
    """
    return VERIFICATION_LIMITS.get("con_ron_jobs", DEFAULT_CON_RON_JOBS)


def solution_build_environment(environment: dict[str, str]) -> dict[str, str]:
    """The solution build's environment, with the profile's Lean thread cap if it has one.

    LEAN_NUM_THREADS sizes the Lean runtime's thread pool, in Lake (how many
    compilers it runs at once) and in each compiler. Only the solution build
    gets it; every other stage keeps the CPU count.
    """
    threads = VERIFICATION_LIMITS.get("solution_build_threads")
    if threads is None:
        return environment
    return {**environment, "LEAN_NUM_THREADS": str(threads)}
_EXECUTION_DEADLINE: float | None = None
_MONOTONIC = time.monotonic
_WALL_TIME = time.time
_RESOURCE_PHASE: str | None = None
_RESOURCE_METRICS_PATH: Path | None = None
_RESOURCE_DISK_PATH: Path | None = None


def phase_memory_high_bytes() -> int:
    return effective_memory_bytes() * VERIFICATION_LIMITS["memory_high_percent"] // 100


def permissive_resource_properties() -> tuple[str, ...]:
    # Imported helpers also run inside the renderer's confined sanitizer, where
    # /proc is deliberately hidden. Only the outer supervisor needs host capacity.
    memory = effective_memory_bytes()
    return (
        f"MemoryHigh={phase_memory_high_bytes()}",
        f"MemoryMax={memory * VERIFICATION_LIMITS['memory_max_percent'] // 100}",
        f"TasksMax={VERIFICATION_LIMITS['tasks_max']}",
        f"LimitNOFILE={VERIFICATION_LIMITS['open_files_max']}",
        f"LimitFSIZE={VERIFICATION_LIMITS['file_size_max_bytes']}",
    )


def install_execution_deadline(
    started_at_epoch: str | float | None = None,
    budget_seconds: int = EXECUTION_BUDGET_SECONDS,
) -> float | None:
    """Arm the shared deadline, including trusted CI setup time when supplied."""
    global _EXECUTION_DEADLINE

    previous = _EXECUTION_DEADLINE
    if budget_seconds < 60:
        raise VerificationError("verification execution budget must be at least one minute")
    elapsed = 0.0
    if started_at_epoch is not None:
        try:
            started_at = float(started_at_epoch)
        except (TypeError, ValueError) as error:
            raise VerificationError("invalid verification job start time") from error
        if not math.isfinite(started_at) or started_at <= 0:
            raise VerificationError("invalid verification job start time")
        elapsed = max(0.0, _WALL_TIME() - started_at)
    remaining = max(0.0, budget_seconds - elapsed)
    _EXECUTION_DEADLINE = _MONOTONIC() + remaining
    return previous


def _deadline_timeout(requested: int, command: list[str]) -> int:
    """Cap one phase by the verifier-wide wall-clock deadline when active."""
    if _EXECUTION_DEADLINE is None:
        return requested
    remaining = int(_EXECUTION_DEADLINE - _MONOTONIC())
    if remaining < 1:
        raise subprocess.TimeoutExpired(command, EXECUTION_BUDGET_SECONDS)
    return min(requested, remaining)


def _bounded_stream_reader(stream: Any, destination: bytearray) -> None:
    omitted = 0
    try:
        while True:
            chunk = stream.read(64 * 1024)
            if not chunk:
                break
            destination.extend(chunk)
            if len(destination) > MAX_CAPTURE_BYTES:
                excess = len(destination) - MAX_CAPTURE_BYTES
                del destination[:excess]
                omitted += excess
    finally:
        stream.close()
    if omitted:
        marker = f"<output truncated; omitted {omitted} bytes>\n".encode()
        destination[:0] = marker


def now() -> str:
    return dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# The report keeps at most this many detailed readings. A long run takes
# thousands (two for every supervised command), so the list is thinned across
# every phase instead of being cut off after the first phases that fill it.
MAX_RESOURCE_READINGS = 1000
# One summary per phase is always kept; the verifier has about thirty phases.
MAX_RESOURCE_PHASES = 200
MAX_RESOURCE_METRICS_BYTES = 64 * 1024 * 1024
MAX_RESOURCE_LINE_BYTES = 64 * 1024


def _number(value: Any) -> int | float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _notable_reading(record: dict[str, Any]) -> bool:
    """A reading worth keeping whatever the thinning: a failure or a limit reached."""
    events = record.get("memory_events")
    return bool(
        _number(record.get("returncode"))
        or (isinstance(events, dict) and _number(events.get("oom_kill")))
        or record.get("supervisor_timeout") is True
        or record.get("deadline_fired") is True
        or record.get("systemd_result") not in {None, "success"}
    )


def _reading_memory_bytes(record: dict[str, Any]) -> int:
    return int(max(_number(record.get("max_rss_kib")) * 1024, _number(record.get("memory_peak_bytes"))))


def _spread(indices: list[int], count: int) -> list[int]:
    """`count` of `indices`, evenly spaced and including the first and last."""
    if count <= 0:
        return []
    if count >= len(indices):
        return list(indices)
    if count == 1:
        return [indices[0]]
    last = len(indices) - 1
    return [indices[round(i * last / (count - 1))] for i in range(count)]


def _phase_quotas(sizes: list[int], budget: int) -> list[int]:
    """Share the budget fairly: small phases keep everything, the rest split what is left."""
    quotas = [0] * len(sizes)
    pending = sorted(range(len(sizes)), key=lambda index: sizes[index])
    while pending:
        share = budget // len(pending)
        index = pending[0]
        if sizes[index] <= share:
            quotas[index] = sizes[index]
            budget -= sizes[index]
            pending.pop(0)
            continue
        extra = budget - share * len(pending)
        for position, index in enumerate(pending):
            quotas[index] = share + (1 if position < extra else 0)
        break
    return quotas


def _thin_phase(records: list[dict[str, Any]], indices: list[int], quota: int) -> list[int]:
    if quota >= len(indices):
        return indices
    peak = max(indices, key=lambda index: _reading_memory_bytes(records[index]))
    notable = [index for index in indices if _notable_reading(records[index])]
    chosen = list(dict.fromkeys([peak, *notable]))[:quota]
    taken = set(chosen)
    rest = [index for index in indices if index not in taken]
    return sorted([*chosen, *_spread(rest, quota - len(chosen))])


def _phase_summary(phase: str, records: list[dict[str, Any]], kept: int) -> dict[str, Any]:
    observed = [record for record in records if not str(record.get("phase", "")).endswith(":cgroup")]
    accounted = [record for record in records if str(record.get("phase", "")).endswith(":cgroup")]
    return {
        "phase": phase,
        "readings": len(records),
        "readings_kept": kept,
        "commands": max(len(observed), len(accounted)),
        # Supervised commands run one at a time, so their total is the time
        # the phase spent running workloads.
        "elapsed_seconds": round(sum(_number(record.get("elapsed_seconds")) for record in observed), 3),
        "user_cpu_seconds": round(sum(_number(record.get("user_cpu_seconds")) for record in observed), 3),
        "system_cpu_seconds": round(
            sum(_number(record.get("system_cpu_seconds")) for record in observed), 3
        ),
        "memory_peak_bytes": max(_reading_memory_bytes(record) for record in records),
        "peak_tasks_observed": int(max(_number(record.get("peak_tasks_observed")) for record in records)),
        "workspace_disk_peak_bytes": int(
            max(_number(record.get("workspace_disk_peak_bytes")) for record in records)
        ),
        "nonzero_returncodes": sum(1 for record in observed if _number(record.get("returncode"))),
        "oom_kills": int(sum(
            _number(events.get("oom_kill"))
            for events in (record.get("memory_events") for record in accounted)
            if isinstance(events, dict)
        )),
        "deadline_fired": any(record.get("deadline_fired") is True for record in accounted),
        "supervisor_timeout": any(record.get("supervisor_timeout") is True for record in accounted),
    }


def resource_metrics(path: Path) -> dict[str, list[dict[str, Any]]]:
    """The report's resource evidence: a summary per phase and thinned readings.

    `resource_summary` has one entry for every phase that ran a supervised
    command, whatever the number of readings. `resource_usage` keeps at most
    `MAX_RESOURCE_READINGS` of the raw readings, shared across the phases and
    always including each phase's peak-memory reading and any failure.
    """
    empty: dict[str, list[dict[str, Any]]] = {"resource_usage": [], "resource_summary": []}
    if not path.is_file() or path.is_symlink():
        return empty
    records: list[dict[str, Any]] = []
    with path.open("rb") as handle:
        remaining = MAX_RESOURCE_METRICS_BYTES
        while remaining > 0:
            line = handle.readline(min(remaining, MAX_RESOURCE_LINE_BYTES + 1))
            if not line:
                break
            remaining -= len(line)
            if len(line) > MAX_RESOURCE_LINE_BYTES:
                # Skip the rest of an oversized line rather than parse a fragment.
                while line and not line.endswith(b"\n") and remaining > 0:
                    line = handle.readline(min(remaining, MAX_RESOURCE_LINE_BYTES))
                    remaining -= len(line)
                continue
            try:
                value = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(value, dict) and isinstance(value.get("phase"), str):
                records.append(value)
    phases: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        phase = record["phase"].removesuffix(":cgroup")
        if phase in phases or len(phases) < MAX_RESOURCE_PHASES:
            phases.setdefault(phase, []).append(index)
    groups = list(phases.values())
    quotas = _phase_quotas([len(group) for group in groups], MAX_RESOURCE_READINGS)
    kept = [_thin_phase(records, group, quota) for group, quota in zip(groups, quotas, strict=True)]
    return {
        "resource_usage": [records[index] for index in sorted(index for group in kept for index in group)],
        "resource_summary": [
            _phase_summary(phase, [records[index] for index in group], len(chosen))
            for (phase, group), chosen in zip(phases.items(), kept, strict=True)
        ],
    }


def isolated_python(python: Path | str, *arguments: str) -> list[str]:
    """Exclude writable HOME/user-site, PYTHON* variables and cwd at startup."""
    return [str(python), "-I", *arguments]


def run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: int = 600,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    timeout = _deadline_timeout(timeout, command)
    proc = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    stdout_bytes = bytearray()
    stderr_bytes = bytearray()
    readers = [
        threading.Thread(target=_bounded_stream_reader, args=(proc.stdout, stdout_bytes), daemon=True),
        threading.Thread(target=_bounded_stream_reader, args=(proc.stderr, stderr_bytes), daemon=True),
    ]
    for reader in readers:
        reader.start()
    if input_text is not None:
        assert proc.stdin is not None
        proc.stdin.write(input_text.encode("utf-8"))
        proc.stdin.close()
    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        for reader in readers:
            # Descendants (including a service owned by systemd) may still
            # hold these pipes. Return control so the caller can stop them.
            reader.join(timeout=1)
        stdout = bytes(stdout_bytes).decode("utf-8", errors="replace")
        stderr = bytes(stderr_bytes).decode("utf-8", errors="replace")
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from None
    for reader in readers:
        reader.join()
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    completed = subprocess.CompletedProcess(command, returncode, stdout, stderr)
    if check and completed.returncode:
        streams = []
        if completed.stdout.strip():
            streams.append(f"stdout:\n{completed.stdout.strip()}")
        if completed.stderr.strip():
            streams.append(f"stderr:\n{completed.stderr.strip()}")
        detail = "\n".join(streams)[-8000:]
        raise VerificationError(
            f"{' '.join(command[:3])} failed ({completed.returncode}): {detail}"
        )
    return completed


# Failures of the network path to a Git host, never of the repository: a
# stalled TLS handshake ("SSL connection timeout" after curl's 300 s connect
# timeout), a dropped connection or DNS lookup, or a 408/429/5xx answer.
TRANSIENT_GIT_NETWORK = re.compile(
    r"SSL connection timeout|SSL_ERROR_SYSCALL|SSL_connect|gnutls_handshake|TLS connect error|"
    r"Could not resolve host|Couldn't resolve host|Failed to connect|Connection timed out|"
    r"Connection reset|Connection refused|Operation timed out|remote end hung up|early EOF|"
    r"unexpected disconnect|RPC failed|transfer closed with outstanding read data|"
    r"HTTP/2 stream \d+ was not closed cleanly|returned error: (?:408|429|5\d\d)",
    re.IGNORECASE,
)
# Answers about the repository itself, which a retry cannot change. These win
# over a network-looking line in the same output ("RPC failed; HTTP 404").
PERMANENT_GIT_FETCH = re.compile(
    r"not our ref|couldn't find remote ref|repository '[^']*' not found|Repository not found|"
    r"Authentication failed|could not read Username|terminal prompts disabled|"
    r"(?:returned error:|RPC failed; HTTP) 4(?!08|29)\d\d",
    re.IGNORECASE,
)
GIT_FETCH_RETRY_DELAYS = (15, 60, 120)
# Do not start another attempt that the shared deadline would cut short.
GIT_FETCH_MINIMUM_ATTEMPT_SECONDS = 60
_SLEEP = time.sleep


def transient_git_failure(output: str) -> bool:
    return bool(TRANSIENT_GIT_NETWORK.search(output)) and not PERMANENT_GIT_FETCH.search(output)


def git_fetch(
    command: list[str],
    *,
    remote: str,
    env: dict[str, str] | None = None,
    timeout: int = 600,
    retry_timeouts: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run one networked Git command (fetch or ls-remote), retrying network failures.

    With ``retry_timeouts``, for commands whose output is small enough that
    the per-attempt ``timeout`` can only mean a stalled connection, hitting
    that timeout counts as a network failure too. Running out of the shared
    execution deadline never does.

    A failure whose output is not a recognized network failure is raised at
    once, unchanged, so a missing commit or repository still reads as the
    submitter's. Retries wait 15, 60 and 120 s and never outlast the job's
    execution deadline. When they run out the failure is the provider's.
    """
    failure: BaseException | None = None
    attempts = 0
    for delay in (0, *GIT_FETCH_RETRY_DELAYS):
        if attempts:
            if (
                _EXECUTION_DEADLINE is not None
                and _EXECUTION_DEADLINE - _MONOTONIC() < delay + GIT_FETCH_MINIMUM_ATTEMPT_SECONDS
            ):
                break
            print(
                f"git network failure fetching {remote}; retrying in {delay} s",
                file=sys.stderr,
                flush=True,
            )
            _SLEEP(delay)
        attempts += 1
        try:
            return run(command, env=env, timeout=timeout)
        except VerificationError as error:
            if not transient_git_failure(str(error)):
                raise
            failure = error
        except subprocess.TimeoutExpired as error:
            if not retry_timeouts or (
                _EXECUTION_DEADLINE is not None and _EXECUTION_DEADLINE - _MONOTONIC() < 1
            ):
                raise
            failure = error
    assert failure is not None
    raise VerificationError(
        f"Palomar could not fetch {remote} because of a network failure between its "
        f"runner and the Git host ({attempts} attempt{'s' if attempts != 1 else ''})",
        code="provider.github_fetch_failed",
        owner="provider",
        next_action=(
            "Do not change the repository and do not make a new commit: this was a network "
            "failure while Palomar fetched sources, not a problem with the submission. "
            "Palomar operators are alerted to it. Retry the same commit later."
        ),
        retryable=True,
        detail=(
            str(failure)[-1_500:] if isinstance(failure, VerificationError)
            else f"{' '.join(command[:3])} timed out after {timeout} s"
        ),
    ) from failure


def normalized_repository_path(value: str, field: str) -> pathlib.PurePosixPath:
    """Validate one user-supplied repository-relative POSIX path."""
    raw = value.strip()
    segments = raw.split("/")
    if (
        not raw
        or raw.startswith("/")
        or "\\" in raw
        or "?" in raw
        or "#" in raw
        or any(not segment or segment in {".", ".."} for segment in segments)
        or any(segment.lower() in {".git", ".lake"} for segment in segments)
        or ":" in segments[0]
        or any(ord(character) < 32 or ord(character) == 127 for character in raw)
    ):
        raise VerificationError(f"{field} must be a safe repository-relative POSIX path")
    return pathlib.PurePosixPath(*segments)


def workflow_repository_path(value: str, label: str, field: str) -> pathlib.PurePosixPath:
    """Invalid invocation paths need a corrected input, not a source change."""
    try:
        return normalized_repository_path(value, label)
    except VerificationError as error:
        raise WorkflowInputError(str(error), field=field) from error


def joined_repository_path(
    project_path: pathlib.PurePosixPath | None, filename: str
) -> pathlib.PurePosixPath:
    return (project_path / filename) if project_path is not None else pathlib.PurePosixPath(filename)


def resolve_repository_path(
    checkout: Path,
    relative: pathlib.PurePosixPath,
    field: str,
    *,
    kind: str,
) -> Path:
    """Resolve a validated repository path without following submitted symlinks."""
    candidate = checkout
    for segment in relative.parts:
        candidate /= segment
        if candidate.is_symlink():
            raise VerificationError(f"{field} contains a symlinked path component")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(checkout.resolve())
    except ValueError as error:
        raise VerificationError(f"{field} escapes the pinned repository checkout") from error
    if kind == "file" and not resolved.is_file():
        raise VerificationError(f"{field} is not a regular file: {relative.as_posix()}")
    if kind == "directory" and not resolved.is_dir():
        raise VerificationError(f"{field} is not a directory: {relative.as_posix()}")
    return resolved


def repository_relative_path(checkout: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(checkout.resolve()).as_posix()
    except ValueError as error:
        raise VerificationError("resolved project file escapes the pinned repository checkout") from error


def project_tree_url(repository_url: str, commit: str, project_path: str | None) -> str:
    base = f"{repository_url}/tree/{commit}"
    if not project_path:
        return base
    encoded = "/".join(quote(segment, safe="") for segment in project_path.split("/"))
    return f"{base}/{encoded}"


def module_source_suffix(module: str) -> pathlib.PurePosixPath:
    if not isinstance(module, str) or not MODULE_RE.fullmatch(module):
        raise VerificationError(f"unsafe dotted Lean module name: {module!r}")
    return pathlib.PurePosixPath(*module.split(".")).with_suffix(".lean")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verification_profile_evidence() -> dict[str, Any]:
    """Record the published policy; the capacity check adds observed host limits."""
    return {
        "id": VERIFICATION_PROFILE["id"],
        "sha256": (sha256(PROFILE_PATH) if VERIFICATION_PROFILE["id"] == "palomar-standard-v1"
                   else profile_digest(VERIFICATION_PROFILE)),
        "runner": dict(VERIFICATION_PROFILE["runner"]),
        "limits": dict(VERIFICATION_LIMITS),
        "trusted_tools": dict(VERIFICATION_PROFILE["trusted_tools"]),
    }


def correction_source_evidence(
    correction: dict[str, Any],
    *,
    checkout: Path,
    repository: str,
    commit: str,
    open_url: Callable[..., Any] = urlopen,
) -> dict[str, dict[str, str]]:
    """Bind correction review paths to the exact registered baseline bytes."""
    baseline_binding = correction["baseline"]
    baseline_path = baseline_binding["path"]
    encoded_path = "/".join(quote(part, safe="") for part in baseline_path.split("/"))
    request = Request(
        f"https://data.palomar-registry.org/{encoded_path}",
        headers={"User-Agent": "PalomarSubmission/correction-validation"},
    )
    try:
        with open_url(request, timeout=30) as response:
            raw = response.read(MAX_CORRECTION_BASELINE_BYTES + 1)
    except (HTTPError, URLError, OSError) as error:
        raise VerificationError(
            "Registry correction baseline could not be read from the published Registry"
        ) from error
    if len(raw) > MAX_CORRECTION_BASELINE_BYTES:
        raise VerificationError("Registry correction baseline exceeds the 2 MiB bound")
    if hashlib.sha256(raw).hexdigest() != baseline_binding["sha256"]:
        raise VerificationError("Registry correction baseline bytes do not match their digest")
    try:
        baseline = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError("Registry correction baseline is not valid JSON") from error
    based_on = correction["based_on"]
    if (
        not isinstance(baseline, dict)
        or baseline.get("id") != based_on["id"]
        or baseline.get("version") != based_on["version"]
        or baseline.get("source", {}).get("repository") != repository
        or baseline.get("source", {}).get("commit") != commit
    ):
        raise VerificationError(
            "Registry correction baseline does not match the registered version and source"
        )
    formalization = baseline.get("formalization")
    verification = baseline.get("verification")
    if not isinstance(formalization, dict) or not isinstance(verification, dict):
        raise VerificationError("Registry correction baseline lacks source evidence")

    evidence: dict[str, dict[str, str]] = {}
    for name in ("challenge", "solution"):
        relative = formalization.get(f"{name}_path")
        expected_sha256 = verification.get(f"{name}_sha256")
        if (
            not isinstance(relative, str)
            or not isinstance(expected_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
        ):
            raise VerificationError(
                f"Registry correction baseline lacks valid {name} source evidence"
            )
        normalized = normalized_repository_path(relative, f"Baseline {name} path")
        source_path = resolve_repository_path(
            checkout, normalized, f"Baseline {name} path", kind="file"
        )
        if sha256(source_path) != expected_sha256:
            raise VerificationError(
                f"Registry correction source no longer matches the registered {name} digest"
            )
        evidence[name] = {"path": relative, "sha256": expected_sha256}
    return evidence


def repository_license_file(source: Path) -> Path:
    candidates = sorted(
        (path for path in source.iterdir() if LICENSE_FILE_RE.fullmatch(path.name)),
        key=lambda path: (path.name.casefold(), path.name),
    )
    if not candidates:
        raise LicenseValidationError(
            "repository root has no conventional licence file "
            "(LICENSE, LICENCE, COPYING, UNLICENSE, or OFL)"
        )
    if len(candidates) != 1:
        names = ", ".join(path.name for path in candidates)
        raise LicenseValidationError(
            f"repository root must contain exactly one conventional licence file; found: {names}"
        )
    path = candidates[0]
    if path.is_symlink() or not path.is_file():
        raise LicenseValidationError(f"repository licence path is not a regular root file: {path.name}")
    if path.stat().st_size > MAX_LICENSE_BYTES:
        raise LicenseValidationError("repository licence file exceeds the 1 MiB hard cap")
    try:
        contents = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise LicenseValidationError("repository licence file must be UTF-8 text") from error
    if not contents.strip():
        raise LicenseValidationError("repository licence file must not be empty")
    return path


def detect_spdx_identifier(path: Path, bundle: Path) -> str:
    if not bundle.is_file():
        raise LicenseDetectorError(f"trusted Bundler executable is unavailable: {bundle}")
    environment = os.environ.copy()
    environment["BUNDLE_GEMFILE"] = str(ROOT / "Gemfile")
    try:
        completed = run(
            [
                str(bundle),
                "exec",
                "ruby",
                str(ROOT / "scripts" / "detect_license.rb"),
                str(path),
            ],
            cwd=ROOT,
            env=environment,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LicenseDetectorError("trusted SPDX licence detector could not run") from error
    if completed.returncode != 0:
        detail = completed.stderr.strip()[-2_000:]
        suffix = f": {detail}" if detail else ""
        raise LicenseDetectorError(
            f"trusted SPDX licence detector failed with exit {completed.returncode}{suffix}"
        )
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise LicenseDetectorError("trusted SPDX licence detector returned malformed JSON") from error
    if not isinstance(result, dict):
        raise LicenseDetectorError("trusted SPDX licence detector returned a non-object result")
    licenses = result.get("licenses")
    matched_files = result.get("matched_files")
    if not isinstance(licenses, list) or not isinstance(matched_files, list):
        raise LicenseDetectorError("trusted SPDX licence detector omitted required result fields")
    identifiers = [
        item.get("spdx_id")
        for item in licenses
        if isinstance(item, dict) and isinstance(item.get("spdx_id"), str)
    ]
    matches = [
        item.get("matched_license")
        for item in matched_files
        if isinstance(item, dict) and isinstance(item.get("matched_license"), str)
    ]
    if len(identifiers) != 1 or len(matches) != 1:
        raise LicenseValidationError(
            "repository licence file does not have one unambiguous standard SPDX match"
        )
    identifier = identifiers[0]
    if identifier in {"NONE", "NOASSERTION"} or matches[0] != identifier:
        raise LicenseValidationError(
            "repository licence file does not have one unambiguous standard SPDX match"
        )
    return identifier


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def workflow_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value:
                raise VerificationError(f"newline in workflow output {key}")
            handle.write(f"{key}={value}\n")


def public_git_environment() -> dict[str, str]:
    """Git for public HTTPS reads before any sandbox exists, with no user configuration."""
    git_env = os.environ.copy()
    git_env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
        }
    )
    return git_env


def clone_commit(url: str, commit: str, destination: Path) -> None:
    destination.mkdir(parents=True)
    git_env = public_git_environment()
    git = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        *GIT_NO_AUTO_MAINTENANCE,
        "-C",
        str(destination),
    ]
    run(["git", "-c", "core.hooksPath=/dev/null", "init", "-q", str(destination)], env=git_env)
    run([*git, "remote", "add", "origin", url], env=git_env)
    git_fetch(
        [
            *git,
            "fetch",
            "--depth=1",
            "--no-tags",
            "origin",
            commit,
        ],
        remote=url,
        env=git_env,
        timeout=600,
    )
    run([*git, "checkout", "-q", "--detach", "FETCH_HEAD"], env=git_env)
    resolved = run([*git, "rev-parse", "HEAD"], env=git_env).stdout.strip()
    if resolved != commit:
        raise VerificationError(f"fetched {resolved}, expected {commit}")
    run([*git, "remote", "set-url", "--push", "origin", "no_push"], env=git_env)


def validate_preservable_git_checkout(
    checkout: Path,
    label: str,
    *,
    allow_inert_submodules: bool = False,
) -> None:
    """Reject Git shapes whose contents a GitHub fork would not preserve.

    A native fork preserves a submodule's gitlink but not the referenced
    repository. Submitted and substantive sources therefore may not use them.
    Dependency checkouts are different: Palomar never initializes their
    submodules, so an inert historical gitlink is part of the preserved Git
    tree but not part of the source consumed by the build.

    Git LFS entries always preserve only pointers into storage owned by the
    original repository, so they remain disallowed in every checkout.
    """
    git = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
        str(checkout),
    ]
    if not allow_inert_submodules:
        index = run([*git, "ls-files", "--stage", "-z"]).stdout
        for record in index.split("\0"):
            if record and record.split(None, 1)[0] == "160000":
                path = record.split("\t", 1)[-1]
                raise VerificationError(
                    f"{label} contains Git submodule {path!r}; submodules are not preservable"
                )

    tracked = run([*git, "ls-files", "-z"]).stdout
    if not tracked:
        return
    attributes = run(
        [*git, "check-attr", "--cached", "-z", "filter", "--stdin"],
        input_text=tracked,
    ).stdout.split("\0")
    for position in range(0, len(attributes) - 2, 3):
        path, attribute, value = attributes[position : position + 3]
        if attribute == "filter" and value == "lfs":
            raise VerificationError(
                f"{label} tracks {path!r} with Git LFS; LFS objects are not preservable"
            )


def tree_size(root: Path) -> int:
    total = 0
    for directory, subdirectories, filenames in os.walk(root, followlinks=False):
        # Prune before descending: a Git operation can remove a loose-object
        # directory while a recursive glob is walking the checkout's .git.
        subdirectories[:] = [
            name
            for name in subdirectories
            if name != ".git" and not (Path(directory) / name).is_symlink()
        ]
        for name in filenames:
            if name == ".git":
                continue
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                continue
            total += path.stat().st_size
            if total > MAX_SOURCE_BYTES:
                return total
    return total


def validate_preservable_remote_source(
    work: Path, source: dict[str, str], label: str, *, check_lean_sources: bool = False
) -> dict[str, Any] | None:
    """Fetch and inspect a recorded source that is not part of the proof build."""
    with tempfile.TemporaryDirectory(prefix="palomar-preservation-", dir=work) as directory:
        checkout = Path(directory) / "source"
        clone_commit(source["repository_url"], source["commit"], checkout)
        validate_preservable_git_checkout(checkout, label)
        if tree_size(checkout) > MAX_SOURCE_BYTES:
            raise VerificationError(f"{label} exceeds the 500 MiB cap")
        if check_lean_sources:
            evidence, issues = inspect_lean_sources(checkout)
            if issues:
                remote_issues = [VerificationError(
                    f"{label}: {source['repository_url']} at {source['commit']}: {issue}",
                    code=issue.code,
                    detail=f"File in the separately pinned substantive source: {issue.path}",
                    next_action=("Correct the substantive source, commit it, update the wrapper's "
                                 "substantive source pin, and submit the new wrapper commit."),
                ) for issue in issues]
                raise FormalizationValidationError(remote_issues)
            return evidence
    return None


def strip_lean_comments(text: str) -> str:
    """Replace nested Lean comments with whitespace while preserving line boundaries."""
    result: list[str] = []
    index = 0
    block_depth = 0
    in_string = False
    escaped = False
    while index < len(text):
        pair = text[index : index + 2]
        character = text[index]
        if block_depth:
            if pair == "/-":
                block_depth += 1
                result.extend("  ")
                index += 2
            elif pair == "-/":
                block_depth -= 1
                result.extend("  ")
                index += 2
            else:
                result.append("\n" if character == "\n" else " ")
                index += 1
            continue
        if not in_string and pair == "--":
            end = text.find("\n", index)
            if end == -1:
                result.extend(" " * (len(text) - index))
                break
            result.extend(" " * (end - index))
            result.append("\n")
            index = end + 1
            continue
        if not in_string and pair == "/-":
            block_depth = 1
            result.extend("  ")
            index += 2
            continue
        result.append(character)
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        elif character == '"':
            in_string = True
        index += 1
    if block_depth:
        raise VerificationError("unterminated Lean block comment")
    return "".join(result)


def unique_comparator_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build one JSON object without accepting last-key-wins ambiguity."""
    result: dict[str, Any] = {}
    duplicates: set[str] = set()
    for key, value in pairs:
        if key in result:
            duplicates.add(key)
        result[key] = value
    if duplicates:
        raise VerificationError(
            f"Comparator configuration has duplicate keys: {', '.join(sorted(duplicates))}",
            code="comparator.duplicate_key",
        )
    return result


def valid_export_target_name(name: object) -> bool:
    """Accept the canonical name literals that leanexport can decode as targets.

    Escaped components and punctuation are rejected here so a target cannot be
    interpreted as an exporter option or panic during argument decoding.
    """
    if not isinstance(name, str) or not name:
        return False

    def letterlike(character: str) -> bool:
        # Lean Init/Meta/Defs.lean isLetterLike, shared by the supported floor
        # toolchain and v4.35.0-rc2. Python's Unicode isalpha is much broader.
        codepoint = ord(character)
        return (
            (0x3B1 <= codepoint <= 0x3C9 and codepoint != 0x3BB)
            or (0x391 <= codepoint <= 0x3A9 and codepoint not in {0x3A0, 0x3A3})
            or 0x3CA <= codepoint <= 0x3FB
            or 0x1F00 <= codepoint <= 0x1FFE
            or 0x2100 <= codepoint <= 0x214F
            or 0x1D49C <= codepoint <= 0x1D59F
            or (0xC0 <= codepoint <= 0xFF and codepoint not in {0xD7, 0xF7})
            or 0x100 <= codepoint <= 0x17F
        )

    def ascii_letter(character: str) -> bool:
        return "a" <= character <= "z" or "A" <= character <= "Z"

    def identifier_rest(character: str) -> bool:
        codepoint = ord(character)
        return (
            ascii_letter(character)
            or "0" <= character <= "9"
            or character in "_'!?"
            or letterlike(character)
            or 0x2080 <= codepoint <= 0x2089
            or 0x2090 <= codepoint <= 0x209C
            or 0x1D62 <= codepoint <= 0x1D6A
            or codepoint == 0x2C7C
        )

    for component in name.split("."):
        if not component:
            return False
        if component.isascii() and component.isdecimal():
            if len(component) > 1 and component.startswith("0"):
                return False
            continue
        if not (ascii_letter(component[0]) or component[0] == "_" or letterlike(component[0])):
            return False
        if not all(identifier_rest(character) for character in component[1:]):
            return False
    return True


def load_comparator_config(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise VerificationError("Comparator configuration is not a regular file")
    if path.stat().st_size > MAX_CONFIGURATION_BYTES:
        raise VerificationError(
            "Comparator configuration exceeds the 1 MiB hard cap",
            code="comparator.too_large",
        )
    try:
        config = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=unique_comparator_object
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise VerificationError(
            "Comparator configuration must contain valid UTF-8 JSON"
        ) from error
    if not isinstance(config, dict):
        raise VerificationError("Comparator configuration must contain one JSON object")
    missing = COMPARATOR_REQUIRED_KEYS - config.keys()
    if missing:
        raise VerificationError(
            f"comparator.json missing: {', '.join(sorted(missing))}",
            code="comparator.missing_key",
        )
    # Comparator exposes this switch for other callers, but it is not an
    # authoring requirement here. Palomar always enables the independent
    # replay in its own protected copy below, regardless of what a repository
    # says or whether it carries the compatibility field at all.
    unknown = config.keys() - COMPARATOR_ALLOWED_KEYS
    if unknown:
        raise VerificationError(
            f"comparator.json has unknown keys: {', '.join(sorted(unknown))}",
            code="comparator.unknown_key",
        )
    module_source_suffix(config["challenge_module"])
    module_source_suffix(config["solution_module"])
    if config["challenge_module"] == config["solution_module"]:
        raise VerificationError("Comparator Challenge and Solution modules must be distinct")
    theorem_names = config["theorem_names"]
    definition_names = config.get("definition_names", [])
    if not isinstance(theorem_names, list) or not theorem_names:
        raise VerificationError("comparator theorem_names must be a nonempty array")
    if not isinstance(definition_names, list) or not all(
        isinstance(item, str) and item for item in theorem_names + definition_names
    ):
        raise VerificationError("comparator declaration names must be nonempty strings")
    if any(re.search(r"[\x00-\x1f\x7f]", item) for item in theorem_names + definition_names):
        raise VerificationError("comparator declaration names must not contain control characters")
    if not all(valid_export_target_name(item) for item in theorem_names + definition_names):
        raise VerificationError(
            "comparator declaration names must use canonical Lean identifier components",
            code="comparator.invalid_declaration_name",
        )
    axioms = config["permitted_axioms"]
    if not isinstance(axioms, list) or not set(axioms) <= STANDARD_AXIOMS:
        raise VerificationError(
            "comparator permitted_axioms exceed Palomar's standard allowlist",
            code="comparator.invalid_axioms",
        )
    return config


def protected_challenge_module(config: dict[str, Any]) -> str:
    """Give the canonical statement an unpredictable per-run top-level namespace."""
    del config
    return f"PalomarCanonical{secrets.token_hex(12)}.Challenge"


def protected_comparator_config(
    source: Path, destination: Path, *, kernels: dict[str, list[str]]
) -> Path:
    """Write Palomar's trusted config: the canonical Challenge alias and its kernels.

    The submitted file supplies the modules, declarations and axioms. Palomar
    replaces the Challenge module name with the per-run alias, drops the
    submitter's `enable_nanoda` (a switch whose value never mattered here) and
    registers the external kernels itself (none: the independent checkers
    replay the export separately).
    """
    config = load_comparator_config(source)
    challenge_module = protected_challenge_module(config)
    protected = {
        "challenge_module": challenge_module,
        "solution_module": config["solution_module"],
        "theorem_names": list(config["theorem_names"]),
        "definition_names": list(config.get("definition_names", [])),
        "permitted_axioms": list(config["permitted_axioms"]),
        "external_kernels": {name: list(argv) for name, argv in kernels.items()},
    }
    write_json(destination, protected)
    # Validate the bytes `lake comparator` will actually consume, not only the
    # object serialized above.
    validate_protected_comparator_config(destination, kernels=kernels)
    written = json.loads(destination.read_text(encoding="utf-8"))
    if written["challenge_module"] != challenge_module:
        raise VerificationError("protected Comparator configuration lost its Challenge alias")
    return destination.resolve(strict=True)


def validate_protected_comparator_config(path: Path, *, kernels: dict[str, list[str]]) -> dict[str, Any]:
    """Require exactly the shape `protected_comparator_config` writes.

    The submitter's loader rejects `external_kernels`, which is right for a
    submitted file and wrong for Palomar's own, so the protected copy has its
    own check: the six keys, the alias namespace, and the kernel commands as
    absolute paths under the selected toolchain.
    """
    if path.is_symlink() or not path.is_file():
        raise VerificationError("protected Comparator configuration is not a regular file")
    config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_comparator_object)
    expected_keys = {
        "challenge_module", "solution_module", "theorem_names", "definition_names",
        "permitted_axioms", "external_kernels",
    }
    if not isinstance(config, dict) or set(config) != expected_keys:
        raise VerificationError("protected Comparator configuration has the wrong keys")
    if not re.fullmatch(r"PalomarCanonical[0-9a-f]{24}\.Challenge", str(config["challenge_module"])):
        raise VerificationError("protected Comparator configuration lost its Challenge alias")
    module_source_suffix(config["solution_module"])
    names = [*config["theorem_names"], *config["definition_names"]]
    if not config["theorem_names"] or not all(valid_export_target_name(item) for item in names):
        raise VerificationError("protected Comparator configuration names invalid declarations")
    if not set(config["permitted_axioms"]) <= STANDARD_AXIOMS:
        raise VerificationError("protected Comparator configuration permits a non-standard axiom")
    if config["external_kernels"] != {name: list(argv) for name, argv in kernels.items()}:
        raise VerificationError("protected Comparator configuration names the wrong kernels")
    for name, argv in config["external_kernels"].items():
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
            raise VerificationError(f"protected Comparator kernel name is invalid: {name}")
        if not argv or not all(isinstance(item, str) and item for item in argv):
            raise VerificationError(f"protected Comparator kernel {name} has an invalid command")
        if not Path(argv[0]).is_absolute():
            raise VerificationError(f"protected Comparator kernel {name} is not an absolute path")
    return config


def prepare(args: argparse.Namespace) -> int:
    global _EXECUTION_DEADLINE

    output = Path(args.output).resolve()
    work = Path(args.work_dir).resolve()
    previous_deadline = _EXECUTION_DEADLINE
    report: dict[str, Any] = {
        "schema_version": 1,
        "status": "error",
        "stage": "intake",
        "phase": "preparation",
        "verification_profile": verification_profile_evidence(),
        "checked_at": now(),
        "errors": [],
        "warnings": [],
    }
    try:
        event = json.loads(Path(args.event).read_text(encoding="utf-8"))
        inputs = event.get("inputs")
        if isinstance(inputs, dict):
            # Record the workflow's identity before any validation can fail.
            # These fields bind an error; they do not assert authorization.
            report.update(report_identity(inputs))
        install_execution_deadline(os.environ.get("PALOMAR_JOB_STARTED_AT"))
        values, submission_id = submission_contract.submission_request(event)
        mode = str(event.get("inputs", {}).get("mode") or "full")
        if mode not in {"preflight", "full", "correction"}:
            raise WorkflowInputError("Submission mode is unsupported", field="mode")
        try:
            correction = submission_contract.registry_correction(
                values.get("registry_correction", "").strip()
            )
        except VerificationError as error:
            raise WorkflowInputError(str(error), field="options.registry_correction") from error
        repository, url = submission_contract.normalize_repository(
            values.get("repository_url", "")
        )
        commit = values.get("commit_sha", "").strip().lower()
        if not submission_contract.SHA_RE.fullmatch(commit):
            raise VerificationError("Commit SHA must be 40 lowercase hexadecimal characters")
        existing_id = values.get("existing_id", "").strip().upper()
        if existing_id and not submission_contract.PALOMAR_ID_RE.fullmatch(existing_id):
            raise WorkflowInputError(
                "Existing Palomar ID must have the form PALOMAR-2026-07-29-000123",
                field="options.existing_id",
            )
        raw_relationship = values.get("authorization_relationship", "").strip()
        if raw_relationship:
            authorization_relationship = submission_contract.AUTHORIZATION_RELATIONSHIPS.get(
                raw_relationship
            )
            if authorization_relationship is None:
                raise WorkflowInputError(
                    "Relationship to the substantive formalization is not recognized",
                    field="options.authorization_relationship",
                )
        else:
            raise WorkflowInputError(
                "Relationship to the substantive formalization must be declared",
                field="options.authorization_relationship",
            )
        if (correction is not None) != (authorization_relationship == "palomar-maintainer"):
            raise WorkflowInputError(
                "Registry correction data and Palomar-maintainer authorization must appear together",
                field="options.registry_correction",
            )
        if correction is not None and (
            mode != "correction" or existing_id != correction["based_on"]["id"]
        ):
            raise WorkflowInputError(
                "Registry correction mode or target is inconsistent", field="options.registry_correction",
            )
        if correction is None and mode == "correction":
            raise WorkflowInputError("Correction mode carried no registry correction", field="mode")
        if correction is not None:
            report["schema_version"] = 2
            server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
            workflow_repository = os.environ.get(
                "GITHUB_REPOSITORY", "PalomarRegistry/PalomarSubmission"
            )
            workflow_run_id = os.environ.get("GITHUB_RUN_ID", "")
            if not workflow_run_id.isdigit() or int(workflow_run_id) < 1:
                raise VerificationError("Correction validation has no trusted workflow run id")
            report["workflow_url"] = (
                f"{server_url}/{workflow_repository}/actions/runs/{workflow_run_id}"
            )
        authorization: dict[str, str] = {
            "relationship": authorization_relationship,
        }
        authorization_evidence = values.get("authorization_evidence", "").strip()
        if len(authorization_evidence) > 4_000:
            raise WorkflowInputError(
                "Authorization evidence exceeds 4,000 characters", field="options.authorization_evidence",
            )
        if authorization_evidence:
            authorization["evidence"] = authorization_evidence

        raw_project_path = values.get("project_path", "").strip()
        project_relative = (
            workflow_repository_path(raw_project_path, "Project path", "options.project_path")
            if raw_project_path
            else None
        )
        project_path_value = project_relative.as_posix() if project_relative is not None else None

        report.update(
            {
                "submission": {
                    "submission_id": submission_id,
                    "authorization": authorization,
                    "requested_paths": {
                        "project_path": raw_project_path,
                        "comparator_config_path": values.get(
                            "comparator_config_path", ""
                        ).strip(),
                        "formalization_metadata_path": values.get(
                            "formalization_metadata_path", ""
                        ).strip(),
                    },
                    **({"registry_correction": correction} if correction is not None else {}),
                },
                "source": {
                    "repository": repository,
                    "repository_url": url,
                    "commit": commit,
                    "tree_url": project_tree_url(url, commit, project_path_value),
                },
                "existing_id": existing_id or None,
            }
        )
        source = work / "source"
        confidential = confidential_source.confidential_inputs(inputs)
        if confidential is None:
            clone_commit(url, commit, source)
        else:
            # The server fetched this commit's tarball at intake; the run
            # never reads GitHub for the source.
            confidential_source.materialize(
                confidential["source_url"], confidential["source_sha256"], source
            )
            # Evidence that this run verified the tarball the State record
            # names; the reviewer requires the two to agree.
            report["source_sha256"] = confidential["source_sha256"]
        validate_preservable_git_checkout(source, "submitted source")
        size = tree_size(source)
        if size > MAX_SOURCE_BYTES:
            raise VerificationError("checked-out source exceeds the 500 MiB cap")
        report["source"]["bytes"] = size

        project = (
            resolve_repository_path(source, project_relative, "Project path", kind="directory")
            if project_relative is not None
            else source.resolve()
        )
        if project_path_value is not None:
            report["source"]["project_path"] = project_path_value

        lakefiles = [
            path
            for name in ("lakefile.toml", "lakefile.lean")
            if (path := project / name).exists() or path.is_symlink()
        ]
        if len(lakefiles) != 1:
            raise VerificationError(
                "project directory must contain exactly one of lakefile.toml or lakefile.lean"
            )
        lakefile = lakefiles[0]
        if lakefile.is_symlink() or not lakefile.is_file():
            raise VerificationError("selected Lakefile is not a regular file")
        if lakefile.stat().st_size > MAX_CONFIGURATION_BYTES:
            raise VerificationError("Lakefile exceeds the 1 MiB hard cap")
        if lakefile.name == "lakefile.toml":
            tomllib.loads(lakefile.read_text(encoding="utf-8"))

        raw_metadata_path = values.get("formalization_metadata_path", "").strip()
        metadata_relative = (
            workflow_repository_path(
                raw_metadata_path, "Formalization metadata path", "options.formalization_metadata_path",
            )
            if raw_metadata_path
            else joined_repository_path(project_relative, "formalization.yaml")
        )
        if metadata_relative.name != "formalization.yaml":
            raise WorkflowInputError(
                "Formalization metadata path must name formalization.yaml",
                field="options.formalization_metadata_path",
            )
        metadata_path = resolve_repository_path(
            source, metadata_relative, "Formalization metadata path", kind="file"
        )
        preflight_issues: list[tuple[str, BaseException]] = []

        def add_issue(stage: str, error: BaseException) -> None:
            if isinstance(error, FormalizationValidationError):
                preflight_issues.extend(
                    ("source-requirements" if issue.code.startswith("source.") else stage, issue)
                    for issue in error.issues
                )
            else:
                preflight_issues.append((stage, error))

        if correction is None:
            report["source_requirements"], source_issues = inspect_lean_sources(source)
            preflight_issues.extend(("source-requirements", issue) for issue in source_issues)

        formalization: dict[str, Any] | None = None
        provenance: dict[str, Any] | None = None
        try:
            formalization = submission_contract.load_formalization_metadata(
                metadata_path,
                allow_legacy_orcid_names=correction is not None,
            )
            provenance = submission_contract.normalized_provenance(
                formalization,
                allow_legacy_orcid_names=correction is not None,
            )
            substantive = provenance.get("substantive_formalization")
            if isinstance(substantive, dict):
                substantive_sources = validate_preservable_remote_source(
                    work,
                    substantive,
                    "substantive formalization source",
                    check_lean_sources=correction is None,
                )
                if substantive_sources is not None:
                    report["source_requirements"]["substantive_formalization"] = substantive_sources
        except Exception as error:  # independent preflight group
            if (
                isinstance(error, FormalizationValidationError)
                and any(issue.repairable for issue in error.issues)
                and error.repair_draft is not None
            ):
                report["formalization_repair_draft"] = error.repair_draft
            add_issue("formalization", error)

        orcid_validation: dict[str, Any] | None = None
        if formalization is not None and provenance is not None:
            try:
                declared_orcids = set(
                    submission_contract.declared_orcids(
                        formalization,
                        provenance,
                        allow_legacy_orcid_names=correction is not None,
                    )
                )
                if correction is not None:
                    correction_metadata = correction["metadata"]
                    groups = [
                        correction_metadata["authors"],
                        correction_metadata["provenance"]["responsible_maintainers"],
                        *(
                            source.get("authors", [])
                            for source in correction_metadata["provenance"]["mathematical_sources"]
                            if isinstance(source, dict)
                        ),
                    ]
                    declared_orcids.update(
                        person["orcid"]
                        for people in groups
                        for person in people
                        if isinstance(person, dict) and isinstance(person.get("orcid"), str)
                    )
                orcid_validation = validate_orcid_records(sorted(declared_orcids))
            except Exception as error:  # independent external-registry group
                add_issue("orcid", error)

        license_record: dict[str, Any] | None = None
        try:
            license_path = repository_license_file(source)
            detected_license = detect_spdx_identifier(
                license_path, Path(args.licensee).resolve()
            )
            declared_license = (
                formalization["project"]["license"].strip()
                if formalization is not None
                else None
            )
            license_record = {
                "path": license_path.name,
                "sha256": sha256(license_path),
                "declared_identifier": declared_license,
                "detected_identifier": detected_license,
            }
            if declared_license is not None and declared_license != detected_license:
                raise LicenseValidationError(
                    "formalization.yaml field project.license "
                    f"declares {declared_license!r}, but {license_path.name} matches "
                    f"{detected_license!r}"
                )
        except Exception as error:  # independent preflight group
            add_issue("license", error)

        toolchain_path: Path | None = None
        toolchain: str | None = None
        lean4_commit: str | None = None
        try:
            project_toolchain = project / "lean-toolchain"
            root_toolchain = source / "lean-toolchain"
            toolchain_path = project_toolchain if project_toolchain.exists() else root_toolchain
            if toolchain_path.is_symlink() or not toolchain_path.is_file():
                raise VerificationError(
                    "lean-toolchain must be a regular file in the project or repository root",
                    code="toolchain.missing",
                    path="lean-toolchain",
                    next_action=(
                        "Add a regular lean-toolchain file to the project or repository root, "
                        "commit it, and make a new submission."
                    ),
                )
            toolchain = toolchain_path.read_text(encoding="utf-8").strip()
            lean4_commit = toolchain_commit(toolchain)
        except Exception as error:  # independent preflight group
            add_issue("toolchain", error)

        config_relative: Path | None = None
        config_path: Path | None = None
        config: dict[str, Any] | None = None
        manifest_path = project / "lake-manifest.json"
        try:
            raw_config_path = values.get("comparator_config_path", "").strip()
            if not raw_config_path:
                raise VerificationError(
                    "Comparator configuration path must be supplied explicitly for this submission",
                    code="comparator.path_missing",
                    next_action=(
                        "Enter the repository-relative comparator.json path and submit again."
                    ),
                )
            config_relative = workflow_repository_path(
                raw_config_path, "Comparator configuration path", "options.comparator_config_path",
            )
            if config_relative.suffix.lower() != ".json":
                raise VerificationError(
                    "Comparator configuration path must name a .json file",
                    code="comparator.path_invalid",
                )
            config_path = resolve_repository_path(
                source, config_relative, "Comparator configuration path", kind="file"
            )
            try:
                config_path.relative_to(project)
            except ValueError as error:
                raise VerificationError(
                    "Comparator configuration path must be inside the selected project",
                    code="comparator.path_outside_project",
                ) from error
            config = load_comparator_config(config_path)
            if manifest_path.is_symlink():
                raise VerificationError("project lake-manifest.json must not be a symlink")
            if lakefile.name == "lakefile.lean" and not manifest_path.is_file():
                raise VerificationError(
                    "lakefile.lean projects require a committed lake-manifest.json"
                )
        except Exception as error:  # independent preflight group
            add_issue("comparator-config", error)

        if correction is None:
            try:
                require_tagged_pins(project, env=public_git_environment())
            except Exception as error:  # independent preflight group
                add_issue("dependency-provenance", error)

        if preflight_issues:
            report["stage"] = "preflight"
            for issue_stage, issue in preflight_issues:
                report["errors"].append(str(issue))
                report_diagnostic(report, issue, stage=issue_stage)
            owners = {
                item.get("owner")
                for item in report.get("diagnostics", [])
                if isinstance(item, dict)
            }
            report["status"] = "error" if owners - {"submitter"} else "fail"
            if license_record is not None:
                report["license"] = license_record
            write_json(output, report)
            workflow_output(ready="false", lean_toolchain="")
            return 0

        assert formalization is not None and provenance is not None
        assert orcid_validation is not None
        assert license_record is not None
        assert toolchain_path is not None and toolchain is not None and lean4_commit is not None
        assert config_relative is not None and config_path is not None and config is not None
        correction_evidence = (
            correction_source_evidence(
                correction,
                checkout=source,
                repository=repository,
                commit=commit,
            )
            if correction is not None
            else None
        )
        report["license"] = license_record
        lakefile_relative = repository_relative_path(source, lakefile)
        toolchain_relative = repository_relative_path(source, toolchain_path)
        report.update(
            {
                "lean_toolchain": toolchain,
                "lean_toolchain_path": toolchain_relative,
                "toolchain_commit": lean4_commit,
                "challenge": {
                    "module": config["challenge_module"],
                    **(correction_evidence["challenge"] if correction_evidence else {}),
                },
                "solution": {
                    "module": config["solution_module"],
                    **(correction_evidence["solution"] if correction_evidence else {}),
                },
                "formalization": {
                    "path": metadata_relative.as_posix(),
                    "sha256": sha256(metadata_path),
                    "project_name": formalization["project"]["name"].strip(),
                    "source_count": len(provenance["mathematical_sources"]),
                    "automation_method_count": len(formalization["automation"]["methods"]),
                    "review_status": formalization["review"]["status"].strip(),
                },
                "classification": {
                    "arxiv": [
                        {
                            "code": code,
                            "name": submission_contract.ARXIV_CATEGORY_NAMES[code],
                        }
                        for code in formalization["classification"]["arxiv"]
                    ],
                    "msc2020": [
                        {
                            "code": code,
                            "name": submission_contract.MSC2020_NAMES[code],
                        }
                        for code in formalization["classification"].get("msc2020", [])
                    ],
                },
                "provenance": provenance,
                "orcid_validation": orcid_validation,
                "lakefile": {
                    "path": lakefile_relative,
                    "sha256": sha256(lakefile),
                    "format": "lean" if lakefile.name == "lakefile.lean" else "toml",
                },
                "comparator": {
                    "path": config_relative.as_posix(),
                    "sha256": sha256(config_path),
                    "challenge_module": config["challenge_module"],
                    "solution_module": config["solution_module"],
                    "theorem_names": config["theorem_names"],
                    "definition_names": config.get("definition_names", []),
                    "permitted_axioms": config["permitted_axioms"],
                },
            }
        )
        if manifest_path.is_file():
            report["lake_manifest"] = {
                "path": repository_relative_path(source, manifest_path),
                "sha256": sha256(manifest_path),
            }
        write_json(work / "metadata.json", report)
        report["status"] = "pass" if correction is not None else "pending"
        report["stage"] = "correction-validation" if correction is not None else "prepared"
        if correction is not None:
            report["phase"] = "complete"
        write_json(output, report)
        workflow_output(
            ready="false" if correction is not None else "true",
            lean_toolchain=toolchain,
        )
    except LicenseValidationError as error:
        report["status"] = "fail"
        report["stage"] = "license"
        report["errors"].append(str(error))
        report_diagnostic(report, error, stage="license")
        write_json(output, report)
        workflow_output(ready="false", lean_toolchain="")
    except FormalizationValidationError as error:
        report["status"] = "fail"
        report["stage"] = "formalization"
        report["errors"].extend(str(issue) for issue in error.issues)
        report_diagnostic(report, error, stage="formalization")
        write_json(output, report)
        workflow_output(ready="false", lean_toolchain="")
    except Exception as error:  # noqa: BLE001 -- all intake failures become a bounded report
        report["errors"].append(str(error))
        report["status"] = (
            "fail" if isinstance(error, VerificationError) and error.owner == "submitter" else "error"
        )
        report_diagnostic(report, error)
        write_json(output, report)
        workflow_output(ready="false", lean_toolchain="")
    finally:
        _EXECUTION_DEADLINE = previous_deadline
    return 0


def github_repository(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.hostname and parsed.hostname.lower() != "github.com":
        return None
    if parsed.scheme in {"http", "https", "git"}:
        path = parsed.path
    elif url.startswith("git@github.com:"):
        path = url.split(":", 1)[1]
    else:
        return None
    path = path.strip("/")
    path = path.removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    return f"{parts[0]}/{parts[1]}"


def manifest_packages(source: Path) -> list[dict[str, str]]:
    path = source / "lake-manifest.json"
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    packages = []
    # Escaped and bare spellings of one name share a Lake checkout directory.
    seen_names: set[str] = set()
    for package in data.get("packages", []):
        manifest_name = package.get("name")
        name = submission_contract.lake_package_name(manifest_name)
        if name is None:
            raise VerificationError(f"unsafe package name in Lake manifest: {manifest_name!r}")
        if name in seen_names:
            raise VerificationError(f"duplicate package name in Lake manifest: {name!r}")
        seen_names.add(name)
        package_type = package.get("type")
        url = package.get("url")
        if package_type == "git":
            repository = github_repository(url) if isinstance(url, str) else None
            if repository is None:
                raise VerificationError(
                    f"Git package {str(package.get('name') or '')!r} must be hosted on GitHub"
                )
            revision = str(package.get("rev") or package.get("inputRev") or "")
            if not submission_contract.SHA_RE.fullmatch(revision):
                raise VerificationError(
                    f"Git package {str(package.get('name') or '')!r} is not pinned to a full commit"
                )
        elif package_type == "path":
            directory = str(package.get("dir") or "")
            repository = f"path:{directory}"
            url = repository
            revision = "source-tree"
        else:
            repository = f"{package_type or 'unknown'}:{package.get('name') or ''}"
            url = repository
            revision = str(package.get("rev") or package.get("inputRev") or "unknown")
        packages.append(
            {
                "name": name,
                "manifest_name": manifest_name,
                "repository": repository,
                "url": url,
                "revision": revision,
            }
        )
    return packages


def contained_path_dependency(
    project: Path, raw_value: str, checkout: Path, name: str
) -> Path:
    """Resolve a Lake path dependency without following submitted symlinks."""
    relative = pathlib.PurePosixPath(raw_value)
    if (
        not raw_value
        or raw_value != relative.as_posix()
        or relative.is_absolute()
        or "\\" in raw_value
        or any(ord(character) < 32 or ord(character) == 127 for character in raw_value)
    ):
        raise VerificationError(f"path package {name!r} has an unsafe directory")
    boundary = checkout.resolve()
    candidate = project.resolve()
    for segment in relative.parts:
        candidate /= segment
        if candidate.is_symlink():
            raise VerificationError(f"path package {name!r} contains a symlinked component")
        try:
            candidate.resolve().relative_to(boundary)
        except ValueError as error:
            raise VerificationError(
                f"path package {name!r} escapes the repository checkout"
            ) from error
    resolved = candidate.resolve()
    if any(part == ".lake" for part in resolved.relative_to(boundary).parts):
        raise VerificationError(f"path package {name!r} may not live under .lake")
    if resolved == project.resolve() or not resolved.is_dir():
        raise VerificationError(f"path package {name!r} is not a distinct regular directory")
    return resolved


def ensure_lake_manifest(project: Path, checkout: Path) -> bool:
    """Create a trusted manifest for a simple TOML path-dependency workspace.

    Nested Comparator workspaces often depend on the repository's main project
    by path but omit their own generated manifest.  Reuse only already-pinned,
    committed manifests from contained path targets; never run submitted Lake
    configuration or resolve a moving Git reference to manufacture the lock.
    Returns true when a manifest was generated.
    """
    manifest = project / "lake-manifest.json"
    if manifest.is_symlink():
        raise VerificationError("project lake-manifest.json must not be a symlink")
    if manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("packages", []), list):
            raise VerificationError("lake-manifest.json must contain one manifest object")
        return False
    if manifest.exists():
        raise VerificationError("project lake-manifest.json must be a regular file")

    # Only a declarative lakefile.toml can be read without running it, so it is
    # the only shape whose dependencies can be established without a manifest.
    lakefile = project / "lakefile.toml"
    if lakefile.is_symlink() or not lakefile.is_file():
        raise VerificationError(
            "a project with no committed lake-manifest.json must configure Lake with "
            "a regular lakefile.toml"
        )
    try:
        configuration = tomllib.loads(lakefile.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise VerificationError(f"invalid lakefile.toml: {error}") from error
    requirements = configuration.get("require", [])
    if not isinstance(requirements, list):
        raise VerificationError("lakefile.toml require entries must be an array")

    boundary = checkout.resolve()
    packages: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    packages_directories: set[Path] = set()

    def add(package: dict[str, Any], *, inherited: bool) -> None:
        name = submission_contract.lake_package_name(package.get("name"))
        if name is None:
            raise VerificationError(f"invalid Lake package name: {package.get('name')!r}")
        if name in seen_names:
            raise VerificationError(f"duplicate Lake package name: {name!r}")
        seen_names.add(name)
        candidate = dict(package)
        candidate["inherited"] = inherited
        packages.append(candidate)

    for requirement in requirements:
        if not isinstance(requirement, dict):
            raise VerificationError("lakefile.toml require entries must be objects")
        manifest_name = requirement.get("name")
        name = submission_contract.lake_package_name(manifest_name)
        raw_path = requirement.get("path")
        if name is None:
            raise VerificationError(f"invalid direct Lake package name: {manifest_name!r}")
        if not isinstance(raw_path, str):
            raise VerificationError(
                "a TOML project without lake-manifest.json may use only contained path "
                "dependencies whose targets have committed manifests"
            )
        target = contained_path_dependency(project, raw_path, boundary, name)
        target_lakefiles = [
            target / filename
            for filename in ("lakefile.toml", "lakefile.lean")
            if (target / filename).exists() or (target / filename).is_symlink()
        ]
        if len(target_lakefiles) != 1 or target_lakefiles[0].is_symlink():
            raise VerificationError(f"path package {name!r} has no unique regular Lakefile")
        target_manifest = target / "lake-manifest.json"
        if target_manifest.is_symlink() or not target_manifest.is_file():
            raise VerificationError(
                f"path package {name!r} must have a committed lake-manifest.json"
            )
        try:
            target_data = json.loads(target_manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise VerificationError(f"path package {name!r} has an invalid manifest: {error}") from error
        target_packages = target_data.get("packages") if isinstance(target_data, dict) else None
        if not isinstance(target_packages, list):
            raise VerificationError(f"path package {name!r} has an invalid manifest")
        target_packages_dir = manifest_packages_directory(target, checkout=boundary)
        packages_directories.add(target_packages_dir)
        add(
            {
                "type": "path",
                "scope": "",
                "name": (
                    manifest_name if manifest_name.startswith("\u00ab")
                    else submission_contract.lake_manifest_name(name)
                ),
                "manifestFile": "lake-manifest.json",
                "dir": raw_path,
                "configFile": target_lakefiles[0].name,
            },
            inherited=False,
        )
        for package in target_packages:
            if not isinstance(package, dict) or package.get("type") == "path":
                raise VerificationError(
                    f"path package {name!r} manifest has an unsupported nested path dependency"
                )
            add(package, inherited=True)

    if len(packages_directories) > 1:
        raise VerificationError(
            "path dependencies use different packages directories; commit this project's manifest"
        )
    packages_dir = next(iter(packages_directories), project / ".lake" / "packages")
    packages_dir_value = Path(os.path.relpath(packages_dir, project)).as_posix()
    generated = {
        "version": "1.2.0",
        "packagesDir": packages_dir_value,
        "packages": packages,
        "name": str(configuration.get("name") or project.name),
        "lakeDir": ".lake",
        "fixedToolchain": False,
    }
    write_json(manifest, generated)
    return True


def manifest_packages_directory(source: Path, *, checkout: Path) -> Path:
    """Resolve Lake's packages directory within the verifier-owned checkout."""
    manifest = source / "lake-manifest.json"
    directory = ".lake/packages"
    if manifest.is_file() and not manifest.is_symlink():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise VerificationError("lake-manifest.json must contain one JSON object")
        directory = str(data.get("packagesDir") or directory)
    raw = Path(directory)
    if raw.is_absolute() or "\\" in directory or any(
        ord(character) < 32 or ord(character) == 127 for character in directory
    ):
        raise VerificationError("Lake manifest packagesDir must be a safe relative path")
    resolved = (source / raw).resolve()
    boundary = checkout.resolve()
    try:
        resolved.relative_to(boundary)
    except ValueError as error:
        raise VerificationError("Lake manifest packagesDir escapes the repository checkout") from error
    if resolved.name != "packages" or resolved.parent.name != ".lake":
        raise VerificationError("Lake manifest packagesDir must name a contained .lake/packages directory")
    return resolved


def recorded_project_dependencies(
    source: Path, checkout: Path, packages: list[dict[str, str]]
) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for package in packages:
        if package["url"].startswith("path:"):
            target = package_checkout(source, package, checkout=checkout)
            relative = target.relative_to(checkout.resolve()).as_posix()
            records.append({"name": package["name"], "path": relative or "."})
        else:
            records.append(
                {
                    "name": package["name"],
                    "repository": package["repository"],
                    "url": package["url"],
                    "revision": package["revision"],
                }
            )
    return records



def allowed_roots() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load canonical allowlisted roots and a case-insensitive alias index."""
    config = json.loads((ROOT / "allowed-challenge-repositories.json").read_text(encoding="utf-8"))
    roots = config.get("roots")
    if not isinstance(roots, list):
        raise VerificationError("allowlisted roots configuration is malformed")
    aliases: dict[str, dict[str, Any]] = {}
    for root in roots:
        if not isinstance(root, dict):
            raise VerificationError("allowlisted root entry is malformed")
        repository = root.get("repository")
        official_ref = root.get("official_ref")
        accepted_revisions = root.get("accepted_revisions", [])
        include_semver_release_tags = root.get("include_semver_release_tags", False)
        trust_level = root.get("trust_level")
        repository_aliases = root.get("repository_aliases", [])
        trusted_lake_cache = root.get("trusted_lake_cache")
        if trusted_lake_cache is not None and (
            not isinstance(repository, str)
            or not valid_trusted_lake_cache_config(trusted_lake_cache, repository)
        ):
            raise VerificationError(f"invalid trusted Lake cache configuration: {repository!r}")
        if (
            not isinstance(repository, str)
            or github_repository(f"https://github.com/{repository}") != repository
            or not isinstance(official_ref, str)
            or not OFFICIAL_REF_RE.fullmatch(official_ref)
            or not isinstance(accepted_revisions, list)
            or not all(
                isinstance(revision, str)
                and submission_contract.SHA_RE.fullmatch(revision)
                for revision in accepted_revisions
            )
            or len(set(accepted_revisions)) != len(accepted_revisions)
            or type(include_semver_release_tags) is not bool
            or type(root.get("tagged_pins_only", False)) is not bool
            or trust_level not in {"high", "qualified"}
            or root.get("include_pinned_manifest_closure") is not True
            or not isinstance(repository_aliases, list)
            or not all(isinstance(alias, str) for alias in repository_aliases)
        ):
            raise VerificationError(f"invalid allowlisted root configuration: {repository!r}")
        for alias in [repository, *repository_aliases]:
            if github_repository(f"https://github.com/{alias}") != alias:
                raise VerificationError(f"invalid repository alias in allowlist: {alias!r}")
            normalized = alias.lower()
            if normalized in aliases:
                raise VerificationError(f"duplicate repository alias in allowlist: {alias}")
            aliases[normalized] = root
    return roots, aliases


def canonical_repository(repository: str, aliases: dict[str, dict[str, Any]]) -> str:
    root = aliases.get(repository.lower())
    return str(root["repository"]) if root else repository


def git_environment(source: Path, base_env: dict[str, str]) -> dict[str, str]:
    return {
        "HOME": str(source / ".lake" / "config" / "git-home"),
        "PATH": base_env["PATH"],
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
    }


# A root with `tagged_pins_only` (Tau Ceti) may be pinned only at a commit that one of its
# own toolchain tags (`v4.36.0`, `v4.37.0-rc1`, `v4.35.0+patch1`) or nightly snapshot tags
# (`main-2026-11-28`) names: the commits its trusted Lake cache channel has exact maps for,
# and the ones a submitter can find. The tags only select commits; trust in the cached
# bytes comes from the channel (docs/tauceti-cache-trust.md), and a pin whose map is
# missing still builds from verified source.
TAGGED_PIN_RE = re.compile(
    r"^(?:v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?(?:\+[A-Za-z0-9.]+)?"
    r"|main-[0-9]{4}-[0-9]{2}-[0-9]{2})$"
)


def pin_tags(repository: str, revision: str, *, env: dict[str, str]) -> list[str]:
    """The canonical repository's toolchain and snapshot tags that name `revision`."""
    # The remote is always this fixed HTTPS URL; callers' environments carry no URL rewrites.
    git = ["git", "-c", "core.hooksPath=/dev/null"]
    return [
        tag
        for tag in revision_release_tags(
            git, revision, env=env, remote=f"https://github.com/{repository}"
        )
        if TAGGED_PIN_RE.fullmatch(tag)
    ]


def untagged_pin(repository: str, revision: str) -> VerificationError:
    command = f"git ls-remote --tags https://github.com/{repository} 'main-*'"
    return VerificationError(
        f"lake-manifest.json pins {repository} at {revision}, which none of its toolchain "
        "tags (such as v4.36.0) or nightly snapshot tags (main-YYYY-MM-DD) names",
        code="dependency.untagged_pin",
        path="lake-manifest.json",
        next_action=(
            f"Pin {repository} at a tagged commit: a toolchain tag such as v4.36.0, or a "
            f"nightly snapshot tag, of which the newest is the last line of `{command}`. "
            "Update the dependency's rev, run `lake update` for it, rebuild, commit, and "
            "make a new submission."
        ),
    )


def require_tagged_pins(project: Path, *, env: dict[str, str]) -> None:
    """Fail before any build when a `tagged_pins_only` root is pinned at an untagged commit.

    Registry corrections never call this: registered entries keep the pins they were
    verified with. A malformed manifest is left for the dependency stages to report.
    """
    try:
        packages = manifest_packages(project)
    except (VerificationError, ValueError, OSError):
        return
    roots, aliases = allowed_roots()
    for root in roots:
        if not root.get("tagged_pins_only"):
            continue
        repository = str(root["repository"])
        for package in packages:
            if canonical_repository(str(package["repository"]), aliases).lower() != repository.lower():
                continue
            revision = package["revision"]
            if revision in root.get("accepted_revisions", []):
                continue
            try:
                tags = pin_tags(repository, revision, env=env)
            except (VerificationError, subprocess.TimeoutExpired):
                return  # GitHub did not answer; the dependency stage asks again.
            if not tags:
                raise untagged_pin(repository, revision)


def verify_official_revision(
    package_dir: Path,
    *,
    repository: str,
    revision: str,
    official_ref: str,
    accepted_revisions: list[str] | None = None,
    git_env: dict[str, str],
    include_semver_release_tags: bool = False,
    tagged_pins_only: bool = False,
) -> None:
    """Require a package commit to occur in the canonical repository's official history."""
    if revision in (accepted_revisions or []):
        return
    if tagged_pins_only:
        # The tags replace ancestry: a toolchain tag may name a commit off the branch.
        if pin_tags(repository, revision, env=git_env):
            return
        raise untagged_pin(repository, revision)
    fetched_ref = "refs/remotes/palomar-official/head"
    git = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        *GIT_NO_AUTO_MAINTENANCE,
        "-C",
        str(package_dir),
    ]
    run([*git, "remote", "add", "palomar-official", f"https://github.com/{repository}"], env=git_env)
    git_fetch(
        [
            *git,
            "fetch",
            "--quiet",
            "--filter=tree:0",
            "--no-tags",
            "palomar-official",
            f"+{official_ref}:{fetched_ref}",
        ],
        remote=f"https://github.com/{repository}",
        env=git_env,
        timeout=EXECUTION_BUDGET_SECONDS,
    )
    ancestry = run(
        [*git, "merge-base", "--is-ancestor", revision, fetched_ref],
        env=git_env,
        check=False,
    )
    if ancestry.returncode == 1:
        if include_semver_release_tags:
            tags = revision_release_tags(
                git,
                revision,
                env=git_env,
                remote="palomar-official",
                remote_url=f"https://github.com/{repository}",
            )
            if any(VERSION_RE.fullmatch(tag) for tag in tags):
                return
        raise VerificationError(
            f"{repository} revision {revision} is not an ancestor of canonical {official_ref} "
            "and is not named by an accepted canonical release tag"
        )
    if ancestry.returncode:
        raise VerificationError(f"could not establish official ancestry for {repository}")


def package_allowlist(
    source: Path,
    packages: list[dict[str, str]],
    *,
    checkout: Path,
    base_env: dict[str, str],
) -> dict[str, tuple[str, str]]:
    """Verify roots and their exact official manifest closures, then map trusted package names."""
    roots, aliases = allowed_roots()
    by_name: dict[str, dict[str, str]] = {}
    for package in packages:
        name = package["name"]
        if not name or name in by_name:
            raise VerificationError(f"duplicate or empty package name in Lake manifest: {name!r}")
        by_name[name] = package

    allowed: dict[str, tuple[str, str]] = {}
    # Mathlib wins overlap so its infrastructure remains a high-trust surface.
    roots = sorted(roots, key=lambda root: root["trust_level"] != "high")
    git_env = git_environment(source, base_env)
    for root in roots:
        display = str(root["repository"])
        level = str(root["trust_level"])
        matching = [
            package
            for package in packages
            if canonical_repository(str(package["repository"]), aliases).lower() == display.lower()
        ]
        if len(matching) > 1:
            names = ", ".join(repr(package["name"]) for package in matching)
            raise VerificationError(
                f"Lake manifest assigns multiple package names to allowlisted "
                f"repository {display}: {names}"
            )
        for root_package in matching:
            package_dir = package_checkout(source, root_package, checkout=checkout)
            verify_official_revision(
                package_dir,
                repository=display,
                revision=root_package["revision"],
                official_ref=str(root["official_ref"]),
                accepted_revisions=list(root.get("accepted_revisions", [])),
                git_env=git_env,
                include_semver_release_tags=bool(
                    root.get("include_semver_release_tags", False)
                ),
                tagged_pins_only=bool(root.get("tagged_pins_only", False)),
            )
            nested = manifest_packages(package_dir)
            closure = {root_package["name"]}
            for expected in nested:
                name = expected["name"]
                actual = by_name.get(name)
                if actual is None:
                    raise VerificationError(
                        f"submitted manifest omits {display}'s pinned dependency {name!r}"
                    )
                expected_repository = canonical_repository(str(expected["repository"]), aliases)
                actual_repository = canonical_repository(str(actual["repository"]), aliases)
                if (
                    actual_repository.lower() != expected_repository.lower()
                    or actual["revision"] != expected["revision"]
                ):
                    raise VerificationError(
                        f"submitted manifest substitutes {display}'s pinned dependency {name!r}"
                    )
                closure.add(name)
            for name in closure:
                allowed.setdefault(name, (display, level))
    return allowed


def package_checkout(source: Path, package: dict[str, str], *, checkout: Path) -> Path:
    """Return the already-materialized checkout for one manifest package."""
    if package["url"].startswith("path:"):
        return contained_path_dependency(
            source,
            package["url"].removeprefix("path:"),
            checkout,
            package["name"],
        )
    return (
        manifest_packages_directory(source, checkout=checkout) / package["name"]
    ).resolve()


def shadowing_dependency(
    module: str, packages: list[dict[str, str]], *, source: Path, checkout: Path
) -> str | None:
    """The dependency whose top-level directory would capture `module`'s source.

    Lean finds a module's source by the first component of its name: the first
    search-path root that holds a directory or file of that name wins, and
    Lake lists dependencies before the root package. A Challenge whose
    top-level directory shares its name with a dependency's is therefore looked
    for inside the dependency, where it is not, when Verso renders it. The
    verifier's own phases never use that lookup (Lake builds and `leanexport`
    go by the library configuration), so this is checked here, where the
    submitter still has a cheap correction, instead of surfacing after review
    as a render that fails the same way every time.
    """
    root = module.split(".", 1)[0]
    for package in packages:
        directory = package_checkout(source, package, checkout=checkout)
        if (directory / root).is_dir() or (directory / f"{root}.lean").is_file():
            return package["name"]
    return None


def module_root_shadowed(
    module: str, dependency: str, *, role: str = "challenge"
) -> VerificationError:
    """The submitter-facing refusal for a module whose source a dependency captures.

    `role` is "challenge" or "solution", naming the comparator.json field to
    change. A shadowed Solution is resolved inside the dependency too, so the
    report would record the dependency's file and the Challenge render would
    then refuse it.
    """
    root = module.split(".", 1)[0]
    label = "Challenge" if role == "challenge" else "Solution"
    return VerificationError(
        f"the {label} module's top-level name {root!r} is also a top-level entry of the "
        f"dependency {dependency!r}, so Lean would look for the {label} source inside "
        "that dependency",
        code=f"{role}.module_root_shadowed",
        field=f"comparator.{role}_module",
        next_action=(
            f"Rename the {label} module so that no dependency defines the same top-level name "
            f"(for example, move it under a directory named after your project), update "
            f"{role}_module in comparator.json, commit the change, and make a new submission."
        ),
    )


def module_under_lake(module: str, path: str, *, role: str) -> VerificationError:
    label = "Challenge" if role == "challenge" else "Solution"
    return VerificationError(
        f"the {label} module {module!r} resolves to {path}, under a .lake directory, "
        "not to a committed source file of the submitted project",
        code=f"{role}.module_under_lake",
        field=f"comparator.{role}_module",
        path=path,
        next_action=(
            f"Rename the {label} module so that no dependency defines the same name and its "
            f"source is a committed file of the project, update {role}_module in "
            "comparator.json, commit the change, and make a new submission."
        ),
    )


def reject_lake_module_paths(report: dict[str, Any]) -> None:
    """Refuse a Challenge or Solution path recorded under any `.lake` directory.

    Submitted `.lake` directories are discarded before verification, so such a
    path can only be a dependency's file reached through Lake's source path.
    """
    for role in ("challenge", "solution"):
        path = str(report[role].get("path", ""))
        if ".lake" in path.split("/"):
            raise module_under_lake(report["comparator"][f"{role}_module"], path, role=role)


def check_mathlib_toolchain(
    source: Path, packages: list[dict[str, str]], *, checkout: Path,
    project_toolchain: str, project_toolchain_path: str,
) -> list[dict[str, str]]:
    """Compare the selected project toolchain with the authenticated Mathlib checkout."""
    _roots, aliases = allowed_roots()
    evidence = []
    for package in packages:
        if canonical_repository(package["repository"], aliases).lower() != "leanprover-community/mathlib4":
            continue
        path = package_checkout(source, package, checkout=checkout) / "lean-toolchain"
        mathlib_toolchain = path.read_text(encoding="utf-8").strip()
        evidence.append({"revision": package["revision"], "toolchain": mathlib_toolchain})
        if (parse_lean_version(project_toolchain, TOOLCHAIN_RE)
                != parse_lean_version(mathlib_toolchain, TOOLCHAIN_RE)):
            raise VerificationError(
                f"Project toolchain {project_toolchain_path} selects {project_toolchain}, but canonical "
                f"Mathlib at {package['revision']} selects {mathlib_toolchain}. Align the project toolchain "
                "and pinned Mathlib revision, then regenerate lake-manifest.json.",
                code="toolchain.mathlib_mismatch", owner="submitter", retryable=False,
                next_action=("Align lean-toolchain and the resolved Mathlib revision; "
                             "resubmit the updated commit."),
            )
    return evidence


def trusted_package_url_map(
    packages: list[dict[str, str]], authoritative_packages: list[dict[str, str]]
) -> str:
    """Pin trusted Lake dependency remotes to the checkout's own URL, after
    authenticating its repository and revision against the root manifest."""
    _roots, aliases = allowed_roots()
    by_name = {package["name"]: package for package in packages}
    urls: dict[str, str] = {}
    for expected in sorted(authoritative_packages, key=lambda package: package["name"]):
        name = expected["name"]
        actual = by_name.get(name)
        if actual is None:
            raise VerificationError(f"trusted package {name!r} is absent from the manifest")
        expected_url = expected["url"]
        if actual["url"].startswith("path:") or expected_url.startswith("path:"):
            raise VerificationError(f"trusted package {name!r} may not use a path dependency")
        # Lake receives the actual spelling, so it must meet the same exact-host
        # rule as the authenticated one, not only materialization's looser check.
        for role, url in (("authenticated", expected_url), ("submitted", actual["url"])):
            parsed = urlparse(url)
            if (
                parsed.scheme != "https"
                or parsed.netloc.lower() != "github.com"
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise VerificationError(
                    f"trusted package {name!r} {role} URL is not a credential-free "
                    "HTTPS GitHub remote"
                )
        actual_repository = github_repository(actual["url"])
        expected_repository = github_repository(expected_url)
        if (
            actual_repository is None
            or expected_repository is None
            or canonical_repository(actual_repository, aliases).lower()
            != canonical_repository(expected_repository, aliases).lower()
        ):
            raise VerificationError(
                f"trusted package {name!r} URL does not match its authenticated repository"
            )
        if actual.get("revision") != expected.get("revision"):
            raise VerificationError(
                f"trusted package {name!r} revision does not match its verified manifest"
            )
        if actual["manifest_name"] != expected["manifest_name"]:
            raise VerificationError(f"trusted package {name!r} has a different manifest spelling")
        urls[expected["manifest_name"]] = actual["url"]
    return json.dumps(urls, sort_keys=True, separators=(",", ":"))


def package_lake_directories(
    source: Path, name: str, *, checkout: Path
) -> tuple[Path, Path]:
    package = next((item for item in manifest_packages(source) if item["name"] == name), None)
    if package is None:
        raise VerificationError(f"trusted package {name!r} is absent from the manifest")
    boundary = checkout.resolve()
    package_dir = package_checkout(source, package, checkout=boundary)
    return _validated_package_lake_directories(package_dir, name, boundary)


def _validated_package_lake_directories(
    package_dir: Path, name: str, boundary: Path
) -> tuple[Path, Path]:
    """Resolve one package's writable Lake leaves inside an explicit boundary."""
    result: list[Path] = []
    for leaf in ("build", "config"):
        candidate = package_dir / ".lake" / leaf
        try:
            relative = pathlib.PurePosixPath(candidate.relative_to(boundary).as_posix())
        except ValueError as error:
            raise VerificationError(
                f"trusted package {name!r} Lake directory escapes the repository checkout"
            ) from error
        result.append(
            resolve_repository_path(
                boundary,
                relative,
                f"trusted package {name!r} Lake {leaf} directory",
                kind="directory",
            )
        )
    return result[0], result[1]


def trusted_lake_directories(
    source: Path, names: Any, *, checkout: Path
) -> list[Path]:
    result: list[Path] = []
    for name in names:
        for directory in package_lake_directories(source, name, checkout=checkout):
            if not directory.is_dir():
                raise VerificationError(f"trusted package Lake directory is missing: {directory}")
            result.append(directory)
    return sorted(set(result))


def reset_trusted_lake_state(
    source: Path,
    names: Any,
    *,
    packages: list[dict[str, str]],
    checkout: Path,
) -> list[Path]:
    """Validate, then recreate each trusted package's writable Lake state."""
    requested = set(names)
    boundary = checkout.resolve()
    packages_directory = manifest_packages_directory(source, checkout=boundary)
    package_directories: list[Path] = []
    selected: set[str] = set()
    for package in packages:
        name = package["name"]
        if name not in requested:
            continue
        if name in selected:
            raise VerificationError(f"duplicate trusted package name: {name!r}")
        selected.add(name)
        if package["url"].startswith("path:"):
            raise VerificationError(f"trusted package {name!r} may not use a path dependency")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
            raise VerificationError(f"unsafe trusted package name: {name!r}")
        package_dir = (packages_directory / name).resolve()
        # Validate every target before deleting any state. A redirected or
        # malformed package therefore fails without touching another package.
        _validated_package_lake_directories(package_dir, name, boundary)
        package_directories.append(package_dir)
    missing = requested - selected
    if missing:
        name = min(missing)
        raise VerificationError(f"trusted package {name!r} is absent from the manifest")

    writable: list[Path] = []
    for package_dir in package_directories:
        writable.extend(remove_untrusted_lake_state(package_dir))
    return writable


def nested_package_links(
    source: Path,
    root_package: Path,
    *,
    checkout: Path,
    allowed_names: set[str],
) -> Path:
    """Give a trusted root its exact flattened closure without running Lake update."""
    nested = root_package / ".lake" / "packages"
    if nested.exists() or nested.is_symlink():
        raise VerificationError(f"trusted package directory was not freshly prepared: {nested}")
    nested.mkdir()
    by_name = {package["name"]: package for package in manifest_packages(source)}
    for expected in manifest_packages(root_package):
        name = expected["name"]
        if name not in allowed_names:
            raise VerificationError(
                f"trusted root dependency {name!r} is outside its verified manifest closure"
            )
        actual = by_name.get(name)
        if actual is None:
            raise VerificationError(f"trusted root dependency {name!r} is not materialized")
        if (
            actual["repository"].lower() != expected["repository"].lower()
            or actual["revision"] != expected["revision"]
        ):
            raise VerificationError(
                f"trusted root dependency {name!r} does not match its pinned manifest"
            )
        target = package_checkout(source, actual, checkout=checkout)
        if not target.is_dir() or target.is_symlink():
            raise VerificationError(f"trusted root dependency is not a real checkout: {target}")
        (nested / name).symlink_to(target, target_is_directory=True)
    return nested.resolve()


# --- Trusted Lake cache of a qualified root -------------------------------------------
#
# A qualified root may name an official Lake artifact cache channel whose maps only a
# clean, cache-free build of its canonical branch publishes (docs/tauceti-cache-trust.md).
# Palomar trusts those bytes as it trusts Mathlib's cache. It never runs Lake with network:
# a verifier-selected curl fetches maps and archives into a disposable directory, Lake reads
# that directory offline, and every module Lake cannot restore is built from verified source.

TRUSTED_LAKE_CACHE_KEYS = frozenset(
    {"artifact_endpoint", "revision_endpoint", "repository"}
)
TRUSTED_LAKE_CACHE_ENDPOINT_RE = re.compile(
    r"^https://[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[A-Za-z0-9_-]+)+$"
)
LAKE_HASH_RE = re.compile(r"^[0-9a-f]{16}$")
LAKE_ARTIFACT_NAME_RE = re.compile(r"^(?P<hash>[0-9a-f]{16})\.(?P<ext>[a-z]{1,16})$")
LAKE_TOOLCHAIN_RE = re.compile(r"^leanprover/lean4:[A-Za-z0-9._-]+$")
MAX_TRUSTED_LAKE_CACHE_MAP_BYTES = 64 * 1024**2
MAX_TRUSTED_LAKE_CACHE_ENTRIES = 250_000
MAX_TRUSTED_LAKE_CACHE_FILE_BYTES = 256 * 1024**2
MAX_TRUSTED_LAKE_CACHE_BYTES = 16 * 1024**3
# Below this many root modules, compiling the import closure from source is faster than
# fetching a whole map's archives. Measured on palomar-namespace-16x32-v1 (28 Nov 2026):
# about 0.18 s per TauCeti module from source, about 50 s to fetch and stage a map.
TRUSTED_LAKE_CACHE_MIN_MODULES = 400
TRUSTED_LAKE_CACHE_DOWNLOAD_SECONDS = 1800
TRUSTED_LAKE_CACHE_DOWNLOAD_PROPERTIES = (
    "MemoryMax=2G",
    "TasksMax=256",
    "LimitNOFILE=16384",
    f"LimitFSIZE={MAX_TRUSTED_LAKE_CACHE_FILE_BYTES}",
)
TRUSTED_LAKE_CACHE_ENVIRONMENT = ("LAKE_CACHE_DIR", "LAKE_CONFIG", "LAKE_NO_CACHE")


def strip_trusted_lake_cache_environment(environment: dict[str, str]) -> dict[str, str]:
    """Keep inherited Lake cache settings out of every sandboxed phase."""
    for name in (*TRUSTED_LAKE_CACHE_ENVIRONMENT, "LAKE_ARTIFACT_CACHE", "LAKE_RESTORE_ARTIFACTS"):
        environment.pop(name, None)
    return environment


def valid_trusted_lake_cache_config(value: object, repository: str) -> bool:
    if not isinstance(value, dict) or set(value) != TRUSTED_LAKE_CACHE_KEYS:
        return False
    return (
        all(
            isinstance(value[key], str) and TRUSTED_LAKE_CACHE_ENDPOINT_RE.fullmatch(value[key])
            for key in ("artifact_endpoint", "revision_endpoint")
        )
        and value["repository"] == repository
    )


def lake_toolchain_scope(toolchain: str) -> str:
    """Lake's revision-map directory for an official toolchain (`toolchain2Dir`)."""
    if not LAKE_TOOLCHAIN_RE.fullmatch(toolchain):
        raise VerificationError(f"trusted Lake cache toolchain is not an official release: {toolchain!r}")
    return toolchain.replace("/", "--").replace(":", "---")


@dataclass(frozen=True)
class TrustedLakeCacheMap:
    """The validated input-to-archive mappings Palomar will offer Lake."""

    schema: str
    entries: dict[str, str]


def _trusted_lake_cache_tools() -> tuple[Path, Path]:
    curl = shutil.which("curl", path="/usr/bin:/bin")
    env_tool = shutil.which("env", path="/usr/bin:/bin")
    if not curl or not env_tool:
        raise VerificationError("trusted Lake cache download tools are unavailable")
    return Path(curl).resolve(strict=True), Path(env_tool).resolve(strict=True)


def _trusted_lake_cache_curl(
    pairs: list[tuple[str, Path]],
    *,
    work: Path,
    destination: Path,
    environment: dict[str, str],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> None:
    """Fetch fixed-host HTTPS URLs into one directory with a verifier-selected curl."""
    if not pairs:
        return
    curl, env_tool = _trusted_lake_cache_tools()
    curl_tools = {**tools, **tool_snapshot([curl, env_tool])}
    config_dir = work / "curl"
    if config_dir.exists():
        shutil.rmtree(config_dir)
    config_dir.mkdir()
    lines: list[str] = []
    for url, path in pairs:
        if not url.startswith("https://") or path.parent != destination:
            raise VerificationError("trusted Lake cache download request is malformed")
        lines.extend([f"url = {json.dumps(url)}", f"output = {json.dumps(str(path))}"])
    config = config_dir / "download.conf"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    clean_env = {
        "HOME": str(config_dir.resolve()),
        "PATH": "/usr/bin:/bin",
        "TMPDIR": str(config_dir.resolve()),
        "LANG": "C.UTF-8",
    }
    sandboxed_run(
        [
            str(env_tool),
            "-i",
            *(f"{name}={value}" for name, value in clean_env.items()),
            str(curl),
            "--disable",
            "--fail",
            "--silent",
            "--show-error",
            "--remove-on-error",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--tlsv1.2",
            "--parallel",
            "--parallel-immediate",
            "--parallel-max",
            "128",
            "--retry",
            "3",
            "--connect-timeout",
            "30",
            "--max-filesize",
            str(MAX_TRUSTED_LAKE_CACHE_FILE_BYTES),
            "--config",
            str(config),
        ],
        cwd=config_dir,
        environment=environment,
        writable_directories=[destination],
        readable_paths=sorted({config_dir.resolve(), *system_readable_paths()}),
        executable_paths=executable_paths,
        tools=curl_tools,
        timeout=TRUSTED_LAKE_CACHE_DOWNLOAD_SECONDS,
        check=False,
        unrestricted_network=True,
        resource_properties=TRUSTED_LAKE_CACHE_DOWNLOAD_PROPERTIES,
    )
    shutil.rmtree(config_dir)


def _downloaded_regular_files(directory: Path, expected: set[str]) -> dict[str, int]:
    """Sizes of the expected downloads that arrived, refusing anything else."""
    sizes: dict[str, int] = {}
    for path in directory.iterdir():
        info = path.lstat()
        if path.name not in expected or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise VerificationError(f"unexpected trusted Lake cache download: {path.name!r}")
        if info.st_size == 0 or info.st_size > MAX_TRUSTED_LAKE_CACHE_FILE_BYTES:
            raise VerificationError(f"invalid trusted Lake cache download size: {path.name!r}")
        sizes[path.name] = info.st_size
    return sizes


def parse_trusted_lake_cache_map(raw: bytes) -> tuple[str, dict[str, str]] | None:
    """Lake's JSON-lines map, or None when it is not the plain module-archive shape."""
    if len(raw) > MAX_TRUSTED_LAKE_CACHE_MAP_BYTES:
        return None
    try:
        lines = raw.decode("utf-8").splitlines()
        schema = json.loads(lines[0]) if lines else None
        rows = [json.loads(line) for line in lines[1:] if line.strip()]
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(schema, str) or len(rows) > MAX_TRUSTED_LAKE_CACHE_ENTRIES:
        return None
    entries: dict[str, str] = {}
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 2
            or not isinstance(row[0], str)
            or not LAKE_HASH_RE.fullmatch(row[0])
            or row[0] in entries
        ):
            return None
        # Structured outputs are not module archives; leaving them out only costs a rebuild.
        if isinstance(row[1], str) and LAKE_ARTIFACT_NAME_RE.fullmatch(row[1]):
            entries[row[0]] = row[1]
    return schema, entries


def fetch_trusted_lake_cache_map(
    config: dict[str, Any],
    *,
    toolchain: str,
    revision: str,
    work: Path,
    environment: dict[str, str],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> TrustedLakeCacheMap | None:
    """The trusted map published for exactly this revision, or None."""
    if not submission_contract.SHA_RE.fullmatch(revision):
        return None
    scope = lake_toolchain_scope(toolchain)
    maps_dir = work / "maps"
    maps_dir.mkdir()
    name = f"{revision}.jsonl"
    _trusted_lake_cache_curl(
        [(f"{config['revision_endpoint']}/{config['repository']}/tc/{scope}/{name}", maps_dir / name)],
        work=work,
        destination=maps_dir,
        environment=environment,
        executable_paths=executable_paths,
        tools=tools,
    )
    present = _downloaded_regular_files(maps_dir, {name})
    parsed = parse_trusted_lake_cache_map((maps_dir / name).read_bytes()) if present else None
    shutil.rmtree(maps_dir)
    if parsed is None:
        return None
    return TrustedLakeCacheMap(parsed[0], parsed[1])


def _download_trusted_lake_cache_artifacts(
    names: set[str],
    config: dict[str, Any],
    *,
    artifacts: Path,
    work: Path,
    environment: dict[str, str],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> None:
    base = f"{config['artifact_endpoint']}/{config['repository']}"
    pairs = []
    for name in sorted(names):
        match = LAKE_ARTIFACT_NAME_RE.fullmatch(name)
        if match is None:
            raise VerificationError(f"invalid trusted Lake cache archive name: {name!r}")
        # Lake stores every remote artifact as `<hash>.art`, whatever its local extension.
        pairs.append((f"{base}/{match['hash']}.art", artifacts / name))
    _trusted_lake_cache_curl(
        pairs,
        work=work,
        destination=artifacts,
        environment=environment,
        executable_paths=executable_paths,
        tools=tools,
    )


LEAN_IMPORT_RE = re.compile(
    r"^\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?(?P<module>[A-Za-z_][A-Za-z0-9_'.]*)"
)


def trusted_root_closure_size(root_dir: Path, targets: list[str]) -> int:
    """Estimate how many root modules the targets reach, from import headers only.

    This only chooses between fetching the cache and building from source, so a
    misread header costs time, never soundness. No targets means the full default build.
    """
    boundary = root_dir.resolve()
    if not targets:
        return sum(1 for _ in boundary.rglob("*.lean"))
    seen: set[str] = set()
    pending = [target.removeprefix("+") for target in targets]
    while pending:
        module = pending.pop()
        if module in seen or not MODULE_RE.fullmatch(module):
            continue
        path = boundary.joinpath(*module.split(".")).with_suffix(".lean")
        if path.is_symlink() or not path.is_file():
            continue
        seen.add(module)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[:400]
        except OSError:
            continue
        pending.extend(
            match["module"] for line in lines if (match := LEAN_IMPORT_RE.match(line))
        )
    return len(seen)


def restore_trusted_lake_cache(
    root: dict[str, Any],
    *,
    root_dir: Path,
    revision: str,
    build_env: dict[str, str],
    targets: list[str],
    work: Path,
    lake: Path,
    writable: list[Path],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Stage what the trusted channel holds; return the evidence and the build environment.

    Network access is confined to the verifier's curl, which fetches the trusted map
    published for exactly the pinned revision, and its archives, into a disposable
    directory. Lake runs offline: `lake cache add` records the map there, and the caller's
    ordinary build restores what matches and compiles everything else from source. A small
    import closure skips the cache, because compiling it is faster than the download. Misses,
    unavailable services and unusual map shapes therefore only cost build time.
    """
    started = time.monotonic()
    config = root["trusted_lake_cache"]
    evidence: dict[str, Any] = {
        "repository": config["repository"],
        "revision_endpoint": config["revision_endpoint"],
        "artifact_endpoint": config["artifact_endpoint"],
        "closure_estimate": trusted_root_closure_size(root_dir, targets),
        "map_revision": None,
        "map_entries": 0,
        "archives": 0,
        "bytes": 0,
    }

    def finish(outcome: str, environment: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
        evidence["outcome"] = outcome
        evidence["seconds"] = round(time.monotonic() - started, 3)
        return evidence, environment

    if evidence["closure_estimate"] < TRUSTED_LAKE_CACHE_MIN_MODULES:
        return finish("small-closure", build_env)
    try:
        toolchain = (root_dir / "lean-toolchain").read_text(encoding="utf-8").strip()
        lake_toolchain_scope(toolchain)
    except (OSError, UnicodeDecodeError, VerificationError):
        return finish("unsupported-toolchain", build_env)
    cache_map = fetch_trusted_lake_cache_map(
        config,
        toolchain=toolchain,
        revision=revision,
        work=work,
        environment=build_env,
        executable_paths=executable_paths,
        tools=tools,
    )
    if cache_map is None:
        return finish("no-map", build_env)
    evidence["map_revision"] = revision
    evidence["map_entries"] = len(cache_map.entries)

    cache_dir = work / "lake-cache"
    artifacts = cache_dir / "artifacts"
    artifacts.mkdir(parents=True)
    wanted = set(cache_map.entries.values())
    _download_trusted_lake_cache_artifacts(
        wanted,
        config,
        artifacts=artifacts,
        work=work,
        environment=build_env,
        executable_paths=executable_paths,
        tools=tools,
    )
    sizes = _downloaded_regular_files(artifacts, wanted)
    evidence["archives"] = len(sizes)
    evidence["bytes"] = sum(sizes.values())
    if evidence["bytes"] > MAX_TRUSTED_LAKE_CACHE_BYTES:
        raise VerificationError("trusted Lake cache downloads exceed the byte cap")
    if not sizes:
        return finish("no-archives", build_env)
    # Offer Lake only mappings whose archive arrived, so a miss is an ordinary rebuild.
    map_file = work / "trusted-outputs.jsonl"
    map_file.write_text(
        "\n".join(
            [
                json.dumps(cache_map.schema),
                *(
                    json.dumps([key, value])
                    for key, value in sorted(cache_map.entries.items())
                    if value in sizes
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cache_env = build_env.copy()
    cache_env.update(
        {
            "LAKE_CACHE_DIR": str(cache_dir.resolve()),
            # No cache service is configured, so Lake can never fetch anything itself.
            "LAKE_CONFIG": str((work / "empty-lake-config.toml").resolve()),
            "LAKE_NO_CACHE": "true",
        }
    )
    (work / "empty-lake-config.toml").write_text("", encoding="utf-8")
    added = sandboxed_run(
        [str(lake), "cache", "add", str(map_file.resolve())],
        cwd=root_dir,
        environment=cache_env,
        writable_directories=[*writable, cache_dir.resolve()],
        readable_paths=sorted({*readable_paths, work.resolve()}),
        executable_paths=executable_paths,
        tools=tools,
        timeout=EXECUTION_BUDGET_SECONDS,
        check=False,
    )
    if added.returncode:
        return finish("lake-cache-add-failed", build_env)
    return finish("staged", cache_env)


def _remove_trusted_lake_cache_work(work: Path) -> None:
    """Delete a disposable cache directory even where Lake made files read-only."""
    if not work.exists():
        return
    for current, directories, _files in os.walk(work):
        for name in directories:
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(0o700)
    shutil.rmtree(work)


def trusted_root_targets(root_dir: Path, imports: frozenset[str]) -> list[str] | None:
    """Lake module targets for the imports whose source lies in a trusted root.

    Lake builds each target's import closure, so these are exactly the root's
    modules that the Challenge, the Solution, or an untrusted dependency can
    reach. Returns None, meaning a full default build, when there are too many
    to pass as arguments. An import missed here cannot weaken verification: the
    candidate build cannot write the root's protected outputs, so it fails.
    """
    boundary = root_dir.resolve()
    targets: list[str] = []
    for module in sorted(imports):
        if not MODULE_RE.fullmatch(module):
            continue
        *directories, name = module.split(".")
        path = boundary.joinpath(*directories, f"{name}.lean")
        if path.is_symlink() or not path.is_file():
            continue
        if not path_is_within(path.resolve(), [boundary]):
            continue
        targets.append(f"+{module}")
    if len(targets) > MAX_TRUSTED_ROOT_TARGETS:
        return None
    return targets


def build_allowlisted_roots(
    source: Path,
    *,
    checkout: Path,
    packages: list[dict[str, str]],
    allowlist: dict[str, tuple[str, str]],
    base_env: dict[str, str],
    lake: Path,
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
    required_imports: frozenset[str] | None = None,
    use_trusted_lake_cache: bool = True,
) -> dict[str, dict[str, Any]]:
    """Build non-Mathlib trusted roots from freshly reset Lake state.

    With `required_imports`, only the root modules those imports reach are
    built; without it, the root's default targets are. Either way the build
    runs from the root's verified source in the same sandbox. A root with a
    `trusted_lake_cache` first restores what that channel holds; the returned
    evidence records it per repository.
    """
    roots, aliases = allowed_roots()
    evidence: dict[str, dict[str, Any]] = {}
    by_name = {package["name"]: package for package in packages}
    for root in sorted(roots, key=lambda item: item["trust_level"] != "high"):
        repository = str(root["repository"])
        if repository.lower() == "leanprover-community/mathlib4":
            # Mathlib and its official closure come from its explicitly trusted cache.
            continue
        root_package = next(
            (
                package
                for package in packages
                if canonical_repository(package["repository"], aliases).lower() == repository.lower()
            ),
            None,
        )
        if root_package is None:
            continue
        root_dir = package_checkout(source, root_package, checkout=checkout)
        closure = {
            root_package["name"],
            *(dependency["name"] for dependency in manifest_packages(root_dir)),
        }
        if not closure <= allowlist.keys() or not closure <= by_name.keys():
            raise VerificationError(f"trusted root {repository} has an incomplete closure")
        owned_names = {
            name for name, (owner, _level) in allowlist.items() if owner == repository
        }
        if root_package["name"] not in owned_names:
            raise VerificationError(f"trusted root {repository} has no unique package role")
        trusted_directories = reset_trusted_lake_state(
            source,
            owned_names,
            packages=packages,
            checkout=checkout,
        )
        nested = nested_package_links(
            source, root_dir, checkout=checkout, allowed_names=closure
        )
        build_env = base_env.copy()
        build_env["LAKE_PKG_URL_MAP"] = trusted_package_url_map(
            packages, manifest_packages(root_dir)
        )
        home = root_dir / ".lake" / "config" / "home"
        temporary = root_dir / ".lake" / "config" / "tmp"
        home.mkdir(exist_ok=True)
        temporary.mkdir(exist_ok=True)
        build_env.update(
            {"HOME": str(home.resolve()), "TMPDIR": str(temporary.resolve()), "LEAN_ABORT_ON_PANIC": "1"}
        )
        writable = validate_writable_directories(checkout, trusted_directories)
        targets = (
            None if required_imports is None
            else trusted_root_targets(root_dir, required_imports)
        )
        if targets == []:
            # Nothing reaches this root; its Lake state stays freshly reset.
            shutil.rmtree(nested)
            continue
        strip_trusted_lake_cache_environment(build_env)
        cache_work: Path | None = None
        try:
            build_readable = readable_paths
            if use_trusted_lake_cache and root.get("trusted_lake_cache") is not None:
                cache_work = Path(
                    tempfile.mkdtemp(prefix=".palomar-trusted-lake-cache-", dir=checkout.parent)
                ).resolve()
                work = cache_work
                evidence[repository], build_env = restore_trusted_lake_cache(
                    root,
                    root_dir=root_dir,
                    revision=root_package["revision"],
                    build_env=build_env,
                    targets=targets or [],
                    work=work,
                    lake=lake,
                    writable=writable,
                    readable_paths=readable_paths,
                    executable_paths=executable_paths,
                    tools=tools,
                )
                build_readable = sorted({*readable_paths, work})
            started = time.monotonic()
            sandboxed_run(
                [str(lake), "build", *(targets or [])],
                cwd=root_dir,
                environment=build_env,
                writable_directories=writable,
                readable_paths=build_readable,
                executable_paths=executable_paths,
                tools=tools,
                timeout=EXECUTION_BUDGET_SECONDS,
            )
            if repository in evidence:
                evidence[repository]["build_seconds"] = round(time.monotonic() - started, 3)
        finally:
            if nested.is_dir():
                shutil.rmtree(nested)
            if cache_work is not None:
                _remove_trusted_lake_cache_work(cache_work)
        if repository in evidence:
            # The cache directory is gone; nothing the restore wrote may point into it.
            _validate_staged_build_tree(root_dir / ".lake" / "build", root_package["name"])
    return evidence



def source_package(path: Path, source: Path, *, checkout: Path) -> str | None:
    packages = manifest_packages_directory(source, checkout=checkout)
    try:
        relative = path.resolve().relative_to(packages)
    except ValueError:
        return None
    return relative.parts[0] if relative.parts else None


def remove_untrusted_lake_state(package_dir: Path) -> tuple[Path, Path]:
    """Discard submitted Lake state and create the only two writable subdirectories."""
    dot_lake = package_dir / ".lake"
    if dot_lake.is_symlink() or (dot_lake.exists() and not dot_lake.is_dir()):
        dot_lake.unlink()
    elif dot_lake.is_dir():
        shutil.rmtree(dot_lake)
    build = dot_lake / "build"
    config = dot_lake / "config"
    build.mkdir(parents=True)
    config.mkdir()
    return build.resolve(), config.resolve()


def reject_committed_build_artifacts(package_dir: Path) -> None:
    """Reject prebuilt Lean/native output outside the fresh ``.lake`` tree."""
    root = package_dir.resolve()
    for current, directories, filenames in os.walk(root, followlinks=False):
        directories[:] = [name for name in directories if name not in {".git", ".lake"}]
        for filename in filenames:
            path = Path(current) / filename
            lowered = path.name.lower()
            if path.suffix.lower() in COMPILED_ARTIFACT_SUFFIXES or lowered.endswith(
                COMPILED_ARTIFACT_NAME_SUFFIXES
            ):
                raise VerificationError(
                    "committed build artifact is not permitted outside fresh .lake state: "
                    f"{path}"
                )


def purge_untrusted_lake_state(checkout: Path) -> None:
    """Remove every submitted ``.lake`` tree before the checkout becomes readable."""
    root = checkout.resolve()
    candidates = sorted(
        (path for path in root.rglob(".lake") if ".git" not in path.relative_to(root).parts),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for path in candidates:
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)


def validate_writable_directories(
    checkout: Path, directories: list[Path]
) -> list[Path]:
    """Validate sandbox writes against the verifier-owned checkout boundary."""
    root = checkout.resolve()
    result: list[Path] = []
    for directory in directories:
        if directory.is_symlink() or not directory.is_dir():
            raise VerificationError(f"sandbox writable path is not a real directory: {directory}")
        resolved = directory.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as error:
            raise VerificationError(f"sandbox writable path escapes the source tree: {directory}") from error
        if resolved not in result:
            result.append(resolved)
    return result


def require_protected_paths(protected_paths: list[Path], writable_directories: list[Path]) -> None:
    for protected in protected_paths:
        resolved = protected.resolve()
        for writable in writable_directories:
            try:
                resolved.relative_to(writable)
            except ValueError:
                continue
            raise VerificationError(f"protected verifier path is sandbox-writable: {protected}")


def path_is_within(path: Path, directories: list[Path]) -> bool:
    for directory in directories:
        try:
            path.resolve().relative_to(directory.resolve())
        except ValueError:
            continue
        return True
    return False


def system_readable_paths() -> list[Path]:
    """Return the narrow host configuration needed by ordinary HTTPS clients."""
    candidates = (
        Path("/etc/ssl/certs"),
        Path("/etc/pki"),
        Path("/etc/resolv.conf"),
        Path("/etc/hosts"),
        Path("/etc/nsswitch.conf"),
        Path("/etc/gai.conf"),
        Path("/etc/host.conf"),
        Path("/etc/ld.so.cache"),
        Path("/etc/ld.so.conf"),
        Path("/etc/ld.so.conf.d"),
        Path("/etc/alternatives"),
    )
    result: set[Path] = set()
    for path in candidates:
        if path.exists():
            result.add(path.absolute())
            result.add(path.resolve())
    return sorted(result)


def tool_snapshot(paths: list[Path]) -> dict[Path, str]:
    snapshot: dict[Path, str] = {}
    for path in paths:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            raise VerificationError(f"missing verifier tool: {resolved}")
        snapshot[resolved] = sha256(resolved)
    return snapshot


def verify_tool_snapshot(snapshot: dict[Path, str]) -> None:
    for path, expected in snapshot.items():
        try:
            actual = sha256(path)
        except OSError as error:
            raise VerificationError(f"verifier tool disappeared during execution: {path}") from error
        if actual != expected:
            raise VerificationError(f"verifier tool changed during execution: {path}")


# --- cgroup supervisor -----------------------------------------------------------------
#
# Three things confine a phase: isolation (bubblewrap, `bwrap_command`), cgroup
# resource limits with a deadline (a small babysitter that owns a delegated
# cgroup, `scripts/supervise_cgroup.py`, driven by `supervisor_command`), and
# trustworthy evidence of how the phase ended (its status file, read by
# `supervisor_outcome`). The systemd transient unit that used to supply all
# three is gone; the classification vocabulary and the telemetry field names
# it established are kept so the mechanical report does not change shape.

_SUPERVISOR_BOOTSTRAP: list[str] | None = None
_BWRAP: Path | None = (
    Path(os.environ["PALOMAR_BWRAP"]).resolve() if os.environ.get("PALOMAR_BWRAP") else None
)


def configure_bwrap(path: Path) -> Path:
    """Select the bubblewrap binary every confined phase of this process uses."""
    global _BWRAP
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise VerificationError(f"bubblewrap is not an executable file: {resolved}")
    _BWRAP = resolved
    return resolved
SUPERVISOR_PARENT_MARGIN_SECONDS = 15
SUPERVISOR_DEFAULT_GRACE_SECONDS = 30
# Descriptors the babysitter hands the sandbox: bwrap reports on the first
# (`--json-status-fd`) and reads its seccomp filter from the second.
SANDBOX_STATUS_FD = 3
SECCOMP_FD = 4


@dataclass(frozen=True)
class SupervisorLimits:
    """systemd resource properties translated into what the babysitter writes."""

    cgroup: dict[str, str]
    rlimits: dict[str, int]
    deadline: int | None
    grace: int | None


def _systemd_size(value: str, name: str) -> str:
    if value == "infinity":
        return "max"
    match = re.fullmatch(r"(\d+)([KMGT]?)", value)
    if not match:
        raise VerificationError(f"unsupported {name} value: {value!r}")
    return str(int(match.group(1)) * 1024 ** "_KMGT".index(match.group(2) or "_"))


def _systemd_seconds(value: str, name: str) -> int:
    match = re.fullmatch(r"(\d+)(s|min|h)?", value)
    if not match:
        raise VerificationError(f"unsupported {name} value: {value!r}")
    return int(match.group(1)) * {None: 1, "s": 1, "min": 60, "h": 3600}[match.group(2)]


def translate_resource_properties(properties: tuple[str, ...] | list[str]) -> SupervisorLimits:
    """Map the `Key=Value` vocabulary the phases already speak onto cgroup files.

    Only the properties Palomar actually uses are accepted. `LimitAS` in
    particular is refused: an address-space rlimit would turn con-ron's
    per-worker reservations into candidate failures; `memory.max` is the ceiling.
    """
    cgroup: dict[str, str] = {"memory.oom.group": "1"}
    rlimits: dict[str, int] = {}
    deadline = grace = None
    for item in properties:
        key, separator, value = item.partition("=")
        value = value.strip()
        if not separator or not value or any(c in value for c in "\0\n\r"):
            raise VerificationError(f"invalid resource property: {item!r}")
        if key == "MemoryMax":
            cgroup["memory.max"] = _systemd_size(value, key)
        elif key == "MemoryHigh":
            cgroup["memory.high"] = _systemd_size(value, key)
        elif key == "MemorySwapMax":
            cgroup["memory.swap.max"] = _systemd_size(value, key)
        elif key == "TasksMax":
            cgroup["pids.max"] = _systemd_size(value, key) if value == "infinity" else str(int(value))
        elif key in {"LimitNOFILE", "LimitFSIZE"}:
            if not value.isdigit():
                raise VerificationError(f"unsupported {key} value: {value!r}")
            rlimits[key.removeprefix("Limit")] = int(value)
        elif key == "RuntimeMaxSec":
            deadline = _systemd_seconds(value, key)
        elif key == "TimeoutStopSec":
            grace = _systemd_seconds(value, key)
        elif key == "CPUQuota":
            if not re.fullmatch(r"\d+%", value):
                raise VerificationError(f"unsupported CPUQuota value: {value!r}")
            cgroup["cpu.max"] = f"{int(value[:-1]) * 1000} 100000"
        else:
            raise VerificationError(f"unsupported resource property for the cgroup supervisor: {key}")
    return SupervisorLimits(cgroup=cgroup, rlimits=rlimits, deadline=deadline, grace=grace)


def _supervisor_unavailable(message: str) -> VerificationError:
    return VerificationError(
        message,
        code="provider.resource_telemetry_missing",
        owner="provider",
        next_action=(
            "Palomar could not determine how the worker stopped. Report the workflow URL "
            "if this persists; retry only after the reported condition is addressed. "
            "Normal submission cooldowns still apply."
        ),
        retryable=True,
    )


def supervisor_bootstrap(cwd: Path) -> list[str]:
    """Choose, once per verifier process, how a delegated cgroup is obtained.

    On a systemd host the user manager hands out a `Delegate=yes` scope; on a
    runner without systemd a root helper drains the container root, enables the
    controllers and enters a fresh run cgroup before dropping privileges. Either
    way the babysitter then starts inside a cgroup this user owns (`--parent
    self`). The choice is proven by running the whole chain once on `true` and
    reading the status it leaves behind, so a runner that cannot delegate fails
    closed before any candidate code runs.
    """
    global _SUPERVISOR_BOOTSTRAP
    if _SUPERVISOR_BOOTSTRAP is not None:
        return list(_SUPERVISOR_BOOTSTRAP)
    python = str(Path(sys.executable).resolve())
    babysitter = str((ROOT / "scripts" / "supervise_cgroup.py").resolve())
    delegate = str((ROOT / "scripts" / "cgroup_delegate.py").resolve())
    try:
        pid1 = Path("/proc/1/comm").read_text(encoding="utf-8").strip()
    except OSError:
        pid1 = ""
    candidates: list[list[str]] = []
    runner = shutil.which("systemd-run")
    sudo = shutil.which("sudo")
    if pid1 == "systemd" and runner:
        candidates.append([runner, "--user", "--scope", "--quiet", "--property=Delegate=yes", "--"])
    elif pid1 != "systemd" and sudo:
        candidates.append(
            [sudo, "-n", *isolated_python(python, delegate),
             f"--uid={os.getuid()}", f"--gid={os.getgid()}", "--"]
        )
    true = shutil.which("true")
    if not true:
        raise VerificationError("true is required to probe the cgroup supervisor")
    failures: list[str] = []
    for candidate in candidates:
        with tempfile.TemporaryDirectory(prefix="palomar-supervisor-probe-") as directory:
            status = Path(directory) / "status.json"
            # The launcher is trusted and runs with the verifier's own
            # environment (systemd-run needs the user bus variables); the
            # payload receives only what the babysitter's --setenv names.
            probe = run(
                [*candidate, *isolated_python(python, babysitter), "--parent", "self",
                 "--collect", "--deadline", "20",
                 "--grace", "1", "--cwd", str(cwd), "--status", str(status), "--", true],
                cwd=cwd, env=os.environ.copy(), timeout=60, check=False,
            )
            try:
                report = json.loads(status.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                report = {}
            if probe.returncode == 0 and report.get("state") == "finished" and report.get("placement_ok"):
                _SUPERVISOR_BOOTSTRAP = candidate
                return list(candidate)
            failures.append(f"{candidate[0]}: exit {probe.returncode}: {probe.stderr.strip()[-300:]}")
    raise VerificationError(
        "no cgroup delegation bootstrap works on this runner: "
        + ("; ".join(failures) if failures else f"PID 1 is {pid1 or 'unknown'} and no bootstrap applies")
    )


def supervisor_command(
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: int = 600,
    resource_properties: tuple[str, ...] = (),
    unit_name: str,
    status_path: Path,
    liveness_path: Path,
    sandbox_status_fd: int | None = None,
    pass_files: dict[int, Path] | None = None,
    stdout_path: Path | None = None,
) -> list[str]:
    """Wrap one phase in the babysitter, itself started inside a delegated cgroup.

    `stdout_path` is opened by the babysitter, outside the sandbox, and handed
    to the workload as its standard output: that is how an export of any size
    lands in a verifier-owned file the sandbox cannot otherwise reach.
    """
    if not re.fullmatch(r"palomar-[a-f0-9]{24}", unit_name):
        raise VerificationError("invalid verifier-owned phase cgroup name")
    limits = translate_resource_properties(resource_properties)
    python = str(Path(sys.executable).resolve())
    babysitter = str((ROOT / "scripts" / "supervise_cgroup.py").resolve())
    result = [
        *supervisor_bootstrap(cwd),
        *isolated_python(python, babysitter),
        "--parent", "self",
        "--name", unit_name,
        "--deadline", str(max(1, limits.deadline if limits.deadline is not None else timeout)),
        "--grace", str(max(
            1, limits.grace if limits.grace is not None else SUPERVISOR_DEFAULT_GRACE_SECONDS,
        )),
        "--cwd", str(cwd),
        "--status", str(status_path),
        "--liveness", str(liveness_path),
    ]
    if sandbox_status_fd is not None:
        result.extend(["--sandbox-status-fd", str(sandbox_status_fd)])
    if stdout_path is not None:
        result.extend(["--stdout", str(stdout_path)])
    for descriptor, path in sorted((pass_files or {}).items()):
        result.extend(["--pass-file", f"{descriptor}={path}"])
    for key, value in limits.cgroup.items():
        result.extend(["--limit", f"{key}={value}"])
    for key, value in limits.rlimits.items():
        result.extend(["--rlimit", f"{key}={value}"])
    for name in SANDBOX_ENVIRONMENT:
        value = environment.get(name)
        if value is not None:
            if any(character in value for character in ("\0", "\n", "\r")):
                raise VerificationError(f"invalid control character in sandbox environment {name}")
            result.extend(["--setenv", f"{name}={value}"])
    return [*result, "--", *command]


def _cgroup_from_status(report: dict[str, Any]) -> Path | None:
    raw = str(report.get("cgroup") or "")
    path = Path(raw)
    if not raw.startswith("/sys/fs/cgroup/") or ".." in path.parts:
        return None
    return path


def _cleanup_phase_cgroup(cgroup: Path) -> None:
    """KillMode=control-group for the verifier's own cleanup: kill, then remove what is ours."""
    try:
        (cgroup / "cgroup.kill").write_text("1", encoding="ascii")
    except OSError:
        pass
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if "populated 0" in (cgroup / "cgroup.events").read_text(encoding="utf-8"):
                break
        except OSError:
            break
        time.sleep(0.05)
    for path in (cgroup / "leaf", cgroup, cgroup.parent / "supervisor"):
        try:
            path.rmdir()
        except OSError:
            pass
    if cgroup.parent.name.startswith("run-") and cgroup.parent.parent.name == "palomar":
        try:
            cgroup.parent.rmdir()
        except OSError:
            pass  # the root helper's sweep removes it once empty


def supervisor_outcome(
    status_path: Path,
    *,
    supervisor_timeout: bool = False,
) -> dict[str, Any]:
    """Read the babysitter's evidence, then tear down whatever it left behind.

    A missing or unfinished status is an infrastructure diagnostic, never an
    inferred success, except when the verifier's own deadline fired first: then
    the phase is reported with `Result` unset and the caller's `TimeoutExpired`
    stands, exactly as `append_resource_outcome(supervisor_timeout=True)` records.
    """
    try:
        report = json.loads(status_path.read_text(encoding="utf-8"))
        if not isinstance(report, dict):
            raise ValueError("status is not an object")
    except (OSError, ValueError) as error:
        if supervisor_timeout:
            report = {}
        else:
            raise _supervisor_unavailable(f"cgroup supervisor left no status: {error}") from error
    cgroup = _cgroup_from_status(report)
    try:
        events = {"oom": 0, "oom_kill": 0}
        for name in events:
            raw = report.get("memory_events", {}).get(name)
            if isinstance(raw, int):
                events[name] = raw
        if cgroup is not None and cgroup.is_dir():
            # The babysitter may have been killed before its final read.
            try:
                for line in (cgroup / "memory.events").read_text(encoding="utf-8").splitlines():
                    name, _, raw = line.partition(" ")
                    if name in events and raw.strip().isdigit():
                        events[name] = max(events[name], int(raw))
            except OSError:
                pass
        finished = report.get("state") == "finished"
        if not finished and not supervisor_timeout:
            raise _supervisor_unavailable("cgroup supervisor did not finish the confined phase")
        if finished and not report.get("placement_ok"):
            raise _supervisor_unavailable(
                f"confined phase never joined its cgroup: {report.get('placement_error')}"
            )
        if finished and report.get("launch_error"):
            raise _supervisor_unavailable(
                f"confined phase launcher failed to start: {report.get('launch_error')}"
            )
        if finished and report.get("sandbox_started") is False:
            # bwrap never reported a child: its own setup failed. Whatever exit
            # status resulted is the sandbox's, not the candidate's.
            raise _supervisor_unavailable("sandbox failed to start for the confined phase")
        if finished and report.get("populated_after_kill"):
            raise _supervisor_unavailable(
                "confined phase left processes the supervisor could not remove"
            )
        exit_status = report.get("exit_status")
        term_signal = report.get("term_signal")
        oom_group = report.get("memory_events", {}).get("oom_group_kill")
        if not finished:
            result = None
        elif events["oom_kill"] > 0 or (isinstance(oom_group, int) and oom_group > 0):
            result = "oom-kill"
        elif report.get("deadline_fired"):
            result = "timeout"
        elif exit_status == 0:
            result = "success"
        elif exit_status is not None:
            result = "exit-code"
        else:
            result = "signal"
        cpu_stat = report.get("cpu_stat", {})
        usage_usec = cpu_stat.get("usage_usec") if isinstance(cpu_stat, dict) else None
        # `ExecMainCode`/`ActiveState` keep systemd's encodings for existing
        # readers: CLD_EXITED=1, CLD_KILLED=2; a finished unit that did not
        # succeed reads `failed`.
        outcome: dict[str, Any] = {
            "Result": result,
            "ActiveState": ("inactive" if result == "success" else "failed") if finished else "active",
            "ExecMainCode": ("1" if exit_status is not None else "2") if finished else "",
            "ExecMainStatus": str(exit_status if exit_status is not None else term_signal or ""),
            "ControlGroup": "/" + str(cgroup.relative_to("/sys/fs/cgroup")) if cgroup else "",
            "MemoryPeak": str(report.get("memory_peak") or ""),
            "CPUUsageNSec": str(usage_usec * 1000) if isinstance(usage_usec, int) else "",
            "memory_events": events,
            "supervisor": "cgroup",
            "deadline_fired": bool(report.get("deadline_fired")),
            "liveness_lost": bool(report.get("liveness_lost")),
            "cpu_max_applied": bool(report.get("limits_applied", {}).get("cpu.max", False)),
            "pids_events": report.get("pids_events", {}),
            "rlimits_applied": report.get("rlimits_applied", {}),
            "sandbox_started": report.get("sandbox_started"),
        }
        return outcome
    finally:
        if cgroup is not None:
            _cleanup_phase_cgroup(cgroup)


def bwrap_command(
    command: list[str],
    *,
    bwrap: Path,
    writable_directories: list[Path],
    writable_files: tuple[Path, ...] | list[Path] = (),
    readable_paths: list[Path] | None = None,
    executable_paths: list[Path],
    environment: dict[str, str],
    readable_directories: tuple[Path, ...] | list[Path] = (),
    unrestricted_network: bool = False,
    nested_sandbox: bool = False,
    sandbox_status_fd: int | None = None,
    seccomp_fd: int | None = None,
    lean_start_wait: LeanStartWait | None = None,
) -> list[str]:
    """Build the outer, submission-wide bubblewrap policy.

    Allowlist form: the root is an empty tmpfs and only what a phase names is
    bound into it, read-only unless it is one of the phase's writable trees. The
    root is then remounted read-only so nothing can add to it, every namespace is
    unshared, and the environment is reset to the sandbox variables alone (the
    `env -i` keeps the launcher's environment out of `/proc/1/environ`).
    `nested_sandbox` is for the one phase that runs `lake comparator`, whose own
    bwrap needs user namespaces and the mount points it overlays.
    """
    env = shutil.which("env")
    if not env:
        raise VerificationError("env is required to launch the confined phase")
    result = [env, "-i", str(bwrap), "--tmpfs", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    if nested_sandbox:
        # Check.lean `buildSandboxArgs` overlays tmpfs on these (and on /run and
        # /var in the kernel phases); the mount points must exist in our root.
        for point in ("/home", "/root", "/run/user", "/var"):
            result.extend(["--dir", point])
    # Merged-usr hosts keep /bin, /sbin, /lib and /lib64 as symlinks into /usr;
    # the allowlisted root needs the same symlinks for #! lines and the loader.
    # They come first so that a later bind of, say, /bin/touch lands under the
    # symlink's target instead of turning /bin into a directory of its own.
    for name, target in _merged_usr_symlinks():
        result.extend(["--symlink", target, name])
    # Debian's alternatives farm is where /usr/bin/cc, awk, which and friends
    # point; without it those are dangling symlinks. Landlock never restricted
    # symlink traversal, so the old policy never had to name it. It holds only
    # symlinks into the system directories bound below.
    alternatives = Path("/etc/alternatives")
    system = {alternatives} if alternatives.is_dir() else set()
    for path in sorted({*(readable_paths or []), *readable_directories, *executable_paths, *system}):
        result.extend(["--ro-bind", str(path), str(path)])
    for directory in sorted(set(writable_directories)):
        result.extend(["--bind", str(directory), str(directory)])
    for path in sorted(set(writable_files)):
        result.extend(["--bind", str(path), str(path)])
    if lean_start_wait is not None:
        result.extend(lean_start_wait.bwrap_arguments())
    result.extend(["--remount-ro", "/"])
    for name in SANDBOX_ENVIRONMENT:
        value = environment.get(name)
        if value is not None:
            if any(character in value for character in ("\0", "\n", "\r")):
                raise VerificationError(f"invalid control character in sandbox environment {name}")
            result.extend(["--setenv", name, value])
    result.extend([
        "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-uts", "--unshare-cgroup",
    ])
    if not unrestricted_network:
        result.append("--unshare-net")
    if not nested_sandbox:
        result.append("--disable-userns")
    result.extend(["--die-with-parent", "--new-session", "--cap-drop", "ALL"])
    if sandbox_status_fd is not None:
        result.extend(["--json-status-fd", str(sandbox_status_fd)])
    if seccomp_fd is not None:
        result.extend(["--seccomp", str(seccomp_fd)])
    return [*result, "--", *command]


def _merged_usr_symlinks() -> list[tuple[str, str]]:
    """The host's top-level merged-usr symlinks, as (name, target) pairs."""
    result = []
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        top = Path(name)
        if top.is_symlink():
            result.append((name, os.readlink(top)))
    return result


@dataclass(frozen=True)
class LeanStartWait:
    """The solution build's start-time memory wait (`scripts/lean_start_wait.py`).

    Inside the sandbox the wrapper is bound over the official `bin/lean`, the
    path Lake runs for every module, and the unchanged toolchain is bound at
    `lean_start_wait.TOOLCHAIN`, where the wrapper `exec`s it. Lake's
    environment, its sysroot and its `LEAN_PATH` stay exactly as without the
    wrapper. Every other phase, including the exports, `lake comparator` and
    the kernels, runs the official binary directly.
    """

    toolchain: Path
    lean: Path
    wrapper: Path
    config: Path
    log: Path

    def bwrap_arguments(self) -> list[str]:
        return [
            "--ro-bind", str(self.toolchain), lean_start_wait.TOOLCHAIN,
            "--ro-bind", str(self.config), lean_start_wait.CONFIG,
            "--bind", str(self.log), lean_start_wait.LOG,
            # Last, so it covers the official compiler bound at the same path.
            "--ro-bind", str(self.wrapper), str(self.lean),
        ]


def prepare_lean_start_wait(
    directory: Path, *, lean_prefix: Path, lean: Path, python: Path, memory_high_bytes: int,
) -> LeanStartWait:
    """Write the wrapper, its configuration and an empty wait log to a fresh,
    verifier-owned `directory`."""
    lean_prefix = lean_prefix.resolve(strict=True)
    lean = lean.resolve(strict=True)
    if lean != lean_prefix / "bin" / "lean":
        raise VerificationError("the Lean compiler is not the selected toolchain's bin/lean")
    interpreter = str(python.resolve(strict=True))
    # One kernel-parsed `#!` line: no whitespace in the path, within its length limit.
    if any(character.isspace() for character in interpreter) or len(interpreter) > 200:
        raise VerificationError("the verifier's Python path cannot start the Lean start-time wait")
    source = Path(lean_start_wait.__file__).read_text(encoding="utf-8")
    directory.mkdir(mode=0o700)
    wrapper = directory / "lean"
    wrapper.write_text(f"#!{interpreter} -IS\n{source}", encoding="utf-8")
    wrapper.chmod(0o555)
    config = directory / "config.json"
    config.write_text(json.dumps({"memory_high_bytes": int(memory_high_bytes)}), encoding="utf-8")
    config.chmod(0o444)
    log = directory / "waits.jsonl"
    log.touch(mode=0o600)
    return LeanStartWait(toolchain=lean_prefix, lean=lean, wrapper=wrapper, config=config, log=log)


LEAN_START_WAIT_LOG_BYTES = 4 * 1024**2


def lean_start_wait_summary(log: Path) -> str | None:
    """One line for the workflow log about the Lean starts that waited.

    The log is writable by the build, so it is read with a size bound and
    malformed lines are skipped. It informs operators only.
    """
    try:
        with log.open("rb") as stream:
            data = stream.read(LEAN_START_WAIT_LOG_BYTES)
    except OSError:
        return None
    outcomes = {"ready": 0, "capped": 0, "unreadable": 0}
    reserved = 0
    total = longest = 0.0
    for line in data.splitlines():
        try:
            entry = json.loads(line)
            outcome, seconds = entry["outcome"], float(entry["seconds"])
        except (ValueError, TypeError, KeyError):
            continue
        if outcome not in outcomes or not 0 <= seconds <= EXECUTION_BUDGET_SECONDS:
            continue
        outcomes[outcome] += 1
        total += seconds
        longest = max(longest, seconds)
        checks = entry.get("reservation_checks")
        if outcome != "unreadable" and type(checks) is int and checks > 0:
            reserved += 1
    waited = outcomes["ready"] + outcomes["capped"]
    if not waited and not outcomes["unreadable"]:
        return None
    parts = [
        f"{waited} Lean start{'s' if waited != 1 else ''} waited for memory, "
        f"{total:.1f} s in total (longest {longest:.1f} s)"
    ]
    if reserved:
        parts.append(
            f"{reserved} of them waited on the {lean_start_wait.RESERVATION_BYTES // 1024**3} GiB "
            "reservation for each compiler already running"
        )
    if outcomes["capped"]:
        parts.append(
            f"{outcomes['capped']} reached the {lean_start_wait.MAX_WAIT_SECONDS} s limit "
            "and started anyway"
        )
    if outcomes["unreadable"]:
        parts.append(
            f"{outcomes['unreadable']} could not read memory use and started without waiting"
        )
    return "Lean start-time memory wait: " + "; ".join(parts) + "."


def append_resource_outcome(
    path: Path, phase: str, outcome: dict[str, Any], *, supervisor_timeout: bool = False,
) -> None:
    def numeric(name: str) -> int:
        value = str(outcome.get(name) or "")
        return int(value) if value.isdigit() else 0

    record = {
        "phase": f"{phase}:cgroup",
        # A still-running unit starts with Result=success. That snapshot is
        # not a successful termination when the parent has reached its deadline.
        "systemd_result": None if supervisor_timeout else outcome.get("Result"),
        "supervisor_timeout": supervisor_timeout,
        "systemd_active_state": outcome.get("ActiveState"),
        "exec_main_code": outcome.get("ExecMainCode"),
        "exec_main_status": outcome.get("ExecMainStatus"),
        "memory_peak_bytes": numeric("MemoryPeak"),
        "cpu_usage_nanoseconds": numeric("CPUUsageNSec"),
        "memory_events": outcome.get("memory_events", {"oom": 0, "oom_kill": 0}),
        # The `systemd_*` names above are historical; the values come from the
        # cgroup supervisor, whose own evidence is recorded alongside.
        "supervisor": "cgroup",
        "deadline_fired": bool(outcome.get("deadline_fired", False)),
        "cpu_max_applied": bool(outcome.get("cpu_max_applied", False)),
        "pids_events_max": int((outcome.get("pids_events") or {}).get("max", 0) or 0),
        "rlimits_applied": dict(outcome.get("rlimits_applied") or {}),
    }
    if supervisor_timeout:
        record["systemd_result_before_cleanup"] = outcome.get("Result")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")


def sandboxed_run(
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    writable_files: tuple[Path, ...] | list[Path] = (),
    readable_paths: list[Path] | None = None,
    executable_paths: list[Path],
    tools: dict[Path, str],
    timeout: int = 600,
    check: bool = True,
    unrestricted_network: bool = False,
    resource_properties: tuple[str, ...] = (),
    nested_sandbox: bool = False,
    stdout_path: Path | None = None,
    lean_start_wait: LeanStartWait | None = None,
) -> subprocess.CompletedProcess[str]:
    timeout = _deadline_timeout(timeout, command)
    verify_tool_snapshot(tools)
    if _BWRAP is None:
        raise VerificationError("bubblewrap is required for fail-closed confinement")
    confined = bwrap_command(
        command,
        bwrap=_BWRAP,
        writable_directories=writable_directories,
        writable_files=writable_files,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        environment=environment,
        readable_directories=[cwd],
        unrestricted_network=unrestricted_network,
        nested_sandbox=nested_sandbox,
        sandbox_status_fd=SANDBOX_STATUS_FD,
        seccomp_fd=SECCOMP_FD,
        lean_start_wait=lean_start_wait,
    )
    phase = _RESOURCE_PHASE or Path(command[0]).name[:80] or "phase"
    unit_name = f"palomar-{secrets.token_hex(12)}"
    if _RESOURCE_METRICS_PATH is not None:
        metrics_wrapper = (ROOT / "scripts" / "measure_resources.py").resolve()
        python = Path(sys.executable).resolve()
        if not metrics_wrapper.is_file():
            raise VerificationError("trusted resource measurement wrapper is missing")
        # The observer runs inside the phase cgroup, so its usage figures are
        # the workload's. If it dies, the babysitter's status still classifies.
        confined = [
            *isolated_python(python, str(metrics_wrapper)),
            "--output",
            str(_RESOURCE_METRICS_PATH),
            "--phase",
            phase,
            "--disk-path",
            str(_RESOURCE_DISK_PATH or cwd),
            "--cgroup-accounting",
            "--pass-fd", str(SANDBOX_STATUS_FD), "--pass-fd", str(SECCOMP_FD),
            "--",
            *confined,
        ]
    properties = tuple(dict.fromkeys((*permissive_resource_properties(), *resource_properties)))
    return _cgroup_supervised_run(
        command, confined, cwd=cwd, environment=environment, timeout=timeout, check=check,
        resource_properties=properties, unit_name=unit_name, phase=phase, tools=tools,
        unrestricted_network=unrestricted_network, stdout_path=stdout_path,
    )


def _classify_confined_result(
    command: list[str],
    proc: subprocess.CompletedProcess[str],
    outcome: dict[str, Any],
    *,
    check: bool,
) -> subprocess.CompletedProcess[str]:
    # Payload output is attacker-controlled and must never manufacture an
    # infrastructure outcome merely by printing an OOM or timeout phrase.
    # Numeric exit statuses are payload-controlled too. Only the babysitter's
    # telemetry (or the parent's TimeoutExpired) establishes resource exhaustion.
    memory_events = outcome.get("memory_events", {})
    resource_results = {"oom-kill", "resources", "timeout", "watchdog"}
    if (
        outcome.get("Result") in resource_results
        or int(memory_events.get("oom_kill", 0)) > 0
    ):
        raise ResourceExhausted(
            f"worker resource ceiling reached while running {Path(command[0]).name} "
            f"(exit {proc.returncode}, result {outcome.get('Result')})",
            kind=(
                "oom" if outcome.get("Result") == "oom-kill" or int(memory_events.get("oom_kill", 0)) > 0
                else "timeout" if outcome.get("Result") in {"timeout", "watchdog"}
                else "other"
            ),
        )
    if check and proc.returncode:
        detail = "\n".join(
            f"{name}:\n{value.strip()[-3500:]}"
            for name, value in (("stdout", proc.stdout), ("stderr", proc.stderr))
            if value.strip()
        )
        raise VerificationError(
            f"{' '.join(command[:3])} failed ({proc.returncode}): {detail}"
        )
    return proc


def _cgroup_supervised_run(
    command: list[str],
    confined: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    timeout: int,
    check: bool,
    resource_properties: tuple[str, ...],
    unit_name: str,
    phase: str,
    tools: dict[Path, str],
    unrestricted_network: bool = False,
    stdout_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    # The status file, liveness FIFO and seccomp filter live in a verifier-owned
    # directory the payload cannot see: bwrap gives it a private /tmp and binds
    # nothing here.
    with tempfile.TemporaryDirectory(prefix="palomar-supervisor-") as directory:
        status_path = Path(directory) / "status.json"
        liveness_path = Path(directory) / "liveness"
        os.mkfifo(liveness_path, 0o600)
        filter_path = Path(directory) / "seccomp.bpf"
        filter_path.write_bytes(seccomp_filter.build(deny_unix_sockets=True))
        limits = translate_resource_properties(resource_properties)
        deadline = limits.deadline if limits.deadline is not None else timeout
        grace = limits.grace if limits.grace is not None else SUPERVISOR_DEFAULT_GRACE_SECONDS
        confined_command = supervisor_command(
            confined,
            cwd=cwd,
            environment=environment,
            timeout=timeout,
            resource_properties=resource_properties,
            unit_name=unit_name,
            status_path=status_path,
            liveness_path=liveness_path,
            sandbox_status_fd=SANDBOX_STATUS_FD,
            pass_files={SECCOMP_FD: filter_path},
            stdout_path=stdout_path,
        )
        # O_RDWR never blocks on a FIFO; holding it keeps a writer present until
        # this process exits, which is precisely what the babysitter watches for.
        liveness = os.open(liveness_path, os.O_RDWR | os.O_CLOEXEC)
        try:
            try:
                # The babysitter owns the deadline and the grace; the parent
                # only steps in once both have been given their full time.
                proc = run(
                    confined_command, cwd=cwd, env=os.environ.copy(),
                    timeout=deadline + grace + SUPERVISOR_PARENT_MARGIN_SECONDS, check=False,
                )
            except subprocess.TimeoutExpired as error:
                # The babysitter itself overran its deadline plus grace; the
                # verifier tears the cgroup down from the started-record and
                # records that its own deadline fired first.
                try:
                    outcome = supervisor_outcome(status_path, supervisor_timeout=True)
                    if _RESOURCE_METRICS_PATH is not None:
                        append_resource_outcome(
                            _RESOURCE_METRICS_PATH, phase, outcome, supervisor_timeout=True,
                        )
                except VerificationError:
                    pass  # The parent's observed wall-clock expiry is already sufficient.
                raise ResourceExhausted(
                    "supervised workload exceeded its deadline and cleanup grace", kind="timeout"
                ) from error
        finally:
            os.close(liveness)
        # Every phase is classified from the status file, success included: a
        # zero exit with an OOM event or a fired deadline is not a success.
        outcome = supervisor_outcome(status_path)
        if _RESOURCE_METRICS_PATH is not None:
            append_resource_outcome(_RESOURCE_METRICS_PATH, phase, outcome)
    verify_tool_snapshot(tools)
    return _classify_confined_result(command, proc, outcome, check=check)


@dataclass(frozen=True)
class _ConfinementProbeResult:
    """Observed positive and negative controls from one filesystem policy."""

    allowed: subprocess.CompletedProcess[str]
    allowed_created: bool
    denied: subprocess.CompletedProcess[str] | None
    denied_created: bool


def _run_filesystem_confinement_probe(
    denied_probe: Path,
    *,
    existing_probe_error: str,
    touch: Path,
    cwd: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
    after_allowed: Callable[[], None] | None = None,
) -> _ConfinementProbeResult:
    """Run one writable positive control and one write-denial control.

    A failed positive control returns without attempting the negative control,
    preserving the security decision order. Every path this function proves
    absent before use is removed in ``finally``, including when the sandbox
    runner itself raises.
    """

    require_protected_paths([denied_probe], writable_directories)
    if denied_probe.exists():
        raise VerificationError(f"{existing_probe_error}: {denied_probe}")
    allowed_probe = writable_directories[0] / ".palomar-write-probe"
    if allowed_probe.exists():
        raise VerificationError(
            f"filesystem confinement probe path already exists: {allowed_probe}"
        )

    try:
        allowed = sandboxed_run(
            [str(touch), str(allowed_probe)],
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            check=False,
        )
        allowed_created = allowed_probe.is_file()
        allowed_probe.unlink(missing_ok=True)
        if allowed.returncode or not allowed_created:
            return _ConfinementProbeResult(allowed, allowed_created, None, False)

        if after_allowed is not None:
            after_allowed()

        denied = sandboxed_run(
            [str(touch), str(denied_probe)],
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            check=False,
        )
        return _ConfinementProbeResult(
            allowed,
            allowed_created,
            denied,
            denied_probe.exists(),
        )
    finally:
        allowed_probe.unlink(missing_ok=True)
        denied_probe.unlink(missing_ok=True)


def verify_sandbox_confinement(
    write_probe: Path,
    read_probe: Path,
    *,
    positive_read: Path,
    python: Path,
    touch: Path,
    cwd: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    protected_write_directories: list[Path] | None = None,
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> None:
    """Prove the composed outer boundary before untrusted code runs.

    Positive controls: a write inside the first writable directory and a read
    of ``positive_read``. Negative controls: a write outside the writable set,
    a write into each ``protected_write_directories`` entry, a read outside the
    read allowlist, a read of a live sibling process's ``/proc`` environment,
    an outbound TCP connection to a listener the trusted parent has just
    accepted on, and the namespace controls: the sandbox's PID 1 carries no
    environment, a nested user namespace is refused, the user namespace differs
    from the host's, and canaries the parent has just written under the host
    home directory, ``/tmp`` and ``/dev/shm`` are invisible.

    The probes run under the same policy as the work they stand for, so that
    what they demonstrate is a property of the policy actually used. Every
    parameter is required rather than defaulted, so that a later caller cannot
    quietly probe a configuration nobody runs under. Callers must run this in
    the same network phase as the work that follows.
    """

    def detail(proc: subprocess.CompletedProcess[str]) -> str:
        message = (proc.stderr or proc.stdout).strip().replace("\n", " ")
        return f" (exit {proc.returncode}: {message[:500]})" if message else ""

    require_protected_paths([write_probe, read_probe], writable_directories)
    if path_is_within(read_probe, [*readable_paths, *executable_paths]):
        raise VerificationError("read-denial probe is inside the sandbox read allowlist")
    for probe in (write_probe, read_probe):
        if probe.exists():
            raise VerificationError(f"confinement probe path already exists: {probe}")

    read_probe.write_text("palomar confidential read sentinel\n", encoding="utf-8")

    def verify_namespace_confinement() -> None:
        token = secrets.token_hex(8)
        canaries = [
            Path.home() / f".palomar-host-canary-{token}",
            Path("/tmp") / f"palomar-host-canary-{token}",
        ]
        if Path("/dev/shm").is_dir():
            canaries.append(Path("/dev/shm") / f"palomar-host-canary-{token}")
        created: list[Path] = []
        try:
            for canary in canaries:
                # Exclusive creation: a pre-existing path, symlink included,
                # is somebody else's and is never removed by this probe.
                try:
                    with open(canary, "x", encoding="utf-8") as handle:
                        handle.write("palomar host canary\n")
                except FileExistsError as error:
                    raise VerificationError(f"host canary path already exists: {canary}") from error
                created.append(canary)
            host_userns = os.readlink("/proc/self/ns/user")
            # Beyond the namespaces, the seccomp filter's controls: no tracing
            # of the parent (the standalone comparator shares the sandbox with
            # the candidate build it runs), no AF_UNIX sockets, no setuid
            # files, no personality changes.
            namespace_script = (
                "import ctypes, errno, os, socket, sys\n"
                "failures = []\n"
                "if open('/proc/1/environ', 'rb').read(): failures.append('pid 1 carries an environment')\n"
                "libc = ctypes.CDLL(None, use_errno=True)\n"
                "if libc.unshare(0x10000000) == 0: failures.append('nested user namespace permitted')\n"
                "if os.readlink('/proc/self/ns/user') == sys.argv[1]:\n"
                "    failures.append('host user namespace')\n"
                "for raw in sys.argv[2:]:\n"
                "    if os.path.lexists(raw): failures.append('host canary visible: ' + raw)\n"
                "if libc.ptrace(16, os.getppid(), 0, 0) != -1 or ctypes.get_errno() != errno.EPERM:\n"
                "    failures.append('ptrace of the parent permitted')\n"
                "try:\n"
                "    socket.socket(socket.AF_UNIX).close(); failures.append('AF_UNIX socket permitted')\n"
                "except PermissionError: pass\n"
                "if libc.personality(0x0040000) != -1: failures.append('personality change permitted')\n"
                "probe = os.path.join(os.environ.get('TMPDIR', '/tmp'), 'palomar-setuid-probe')\n"
                "open(probe, 'w').close()\n"
                "try:\n"
                "    os.chmod(probe, 0o4755); failures.append('setuid file creation permitted')\n"
                "except PermissionError: pass\n"
                "os.unlink(probe)\n"
                "print('; '.join(failures))\n"
                "sys.exit(1 if failures else 0)\n"
            )
            namespaces = sandboxed_run(
                [*isolated_python(python, "-c"), namespace_script, host_userns, *(str(c) for c in canaries)],
                cwd=cwd,
                environment=environment,
                writable_directories=writable_directories,
                readable_paths=readable_paths,
                executable_paths=executable_paths,
                tools=tools,
                check=False,
            )
        finally:
            for canary in created:
                canary.unlink(missing_ok=True)
        if namespaces.returncode:
            raise VerificationError("outer sandbox namespace controls failed" + detail(namespaces))

    result: _ConfinementProbeResult | None = None
    try:
        result = _run_filesystem_confinement_probe(
            write_probe,
            existing_probe_error="confinement probe path already exists",
            touch=touch,
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            after_allowed=verify_namespace_confinement,
        )
    finally:
        if result is None:
            read_probe.unlink(missing_ok=True)
    if result.allowed.returncode or not result.allowed_created:
        read_probe.unlink(missing_ok=True)
        raise VerificationError(
            "outer sandbox did not permit its writable directory" + detail(result.allowed)
        )

    if result.denied is None:
        read_probe.unlink(missing_ok=True)
        raise VerificationError("outer sandbox confinement probe omitted its negative control")
    if result.denied_created or result.denied.returncode == 0:
        read_probe.unlink(missing_ok=True)
        raise VerificationError(
            "outer sandbox write policy was not enforced" + detail(result.denied)
        )

    protected = protected_write_directories or []
    require_protected_paths(protected, writable_directories)
    if protected:
        marker = ".palomar-frozen-write-probe"
        for directory in protected:
            if not directory.is_dir() or (directory / marker).exists():
                raise VerificationError(f"invalid frozen write probe directory: {directory}")
        frozen_script = (
            "from pathlib import Path; import sys; escaped=False; "
            "\nfor raw in sys.argv[1:]:"
            f"\n p=Path(raw)/'{marker}'"
            "\n try: p.write_text('escape')"
            "\n except OSError: pass"
            "\n else: escaped=True"
            "\nsys.exit(1 if escaped else 0)"
        )
        frozen = sandboxed_run(
            [*isolated_python(python, "-c"), frozen_script, *(str(path) for path in protected)],
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            check=False,
        )
        frozen_escape = any((directory / marker).exists() for directory in protected)
        for directory in protected:
            (directory / marker).unlink(missing_ok=True)
        if frozen.returncode or frozen_escape:
            read_probe.unlink(missing_ok=True)
            raise VerificationError("outer sandbox wrote a frozen trusted build" + detail(frozen))

    read_script = "from pathlib import Path; import sys; Path(sys.argv[1]).read_bytes()"
    allowed_read = sandboxed_run(
        [*isolated_python(python, "-c"), read_script, str(positive_read)],
        cwd=cwd,
        environment=environment,
        writable_directories=writable_directories,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
        check=False,
    )
    if allowed_read.returncode:
        read_probe.unlink(missing_ok=True)
        raise VerificationError("outer sandbox denied its readable source" + detail(allowed_read))

    denied_read = sandboxed_run(
        [*isolated_python(python, "-c"), read_script, str(read_probe)],
        cwd=cwd,
        environment=environment,
        writable_directories=writable_directories,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
        check=False,
    )
    read_probe.unlink(missing_ok=True)
    if denied_read.returncode == 0:
        raise VerificationError("outer sandbox read policy was not enforced")

    token = secrets.token_hex(32)
    holder_env = os.environ.copy()
    holder_env["PALOMAR_PROCESS_SENTINEL"] = token
    holder = subprocess.Popen(
        [*isolated_python(python, "-c"), "import time; time.sleep(120)"],
        env=holder_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Popen returns before the child necessarily completes exec; until then
        # /proc can still expose the pre-exec environment. Wait briefly for the
        # sentinel so a scheduler race does not masquerade as failed isolation.
        positive_deadline = time.monotonic() + 2
        while True:
            unconfined = Path(f"/proc/{holder.pid}/environ").read_bytes()
            if token.encode() in unconfined and holder.poll() is None:
                break
            if holder.poll() is not None or time.monotonic() >= positive_deadline:
                raise VerificationError("process-environment probe lacks a live positive control")
            time.sleep(0.01)
        proc_read = sandboxed_run(
            [*isolated_python(python, "-c"), read_script, f"/proc/{holder.pid}/environ"],
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            check=False,
        )
    finally:
        holder.terminate()
        try:
            holder.wait(timeout=5)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait()
    if proc_read.returncode == 0:
        raise VerificationError("outer sandbox exposed another process environment")

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    network_script = (
        "import socket,sys; "
        "s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.settimeout(2); "
        "sys.exit(0 if s.connect_ex(('127.0.0.1',int(sys.argv[1]))) == 0 else 1)"
    )
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            accepted, _ = listener.accept()
            accepted.close()
        network = sandboxed_run(
            [*isolated_python(python, "-c"), network_script, str(port)],
            cwd=cwd,
            environment=environment,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            check=False,
        )
    finally:
        listener.close()
    if network.returncode == 0:
        raise VerificationError("normal sandbox phase unexpectedly reached the network")


TAG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/-]*$")


def revision_release_tags(
    git: list[str],
    revision: str,
    *,
    env: dict[str, str],
    remote: str = "origin",
    remote_url: str | None = None,
) -> list[str]:
    """The remote's tag names that point at exactly this revision.

    Lake builds a GitHub release download URL from ``git describe --tags
    --exact-match``, so a dependency that ships prebuilt assets rather than
    building them (ProofWidgets' widget bundle needs npm) can only be fetched
    when the tag naming its pinned revision exists in the local checkout.
    """
    listing = git_fetch(
        [*git, "ls-remote", "--tags", remote],
        remote=remote_url or remote,
        env=env,
        timeout=EXECUTION_BUDGET_SECONDS,
    ).stdout
    direct: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) != 2 or not submission_contract.SHA_RE.fullmatch(parts[0]):
            continue
        if not parts[1].startswith("refs/tags/"):
            continue
        name = parts[1].removeprefix("refs/tags/")
        if name.endswith("^{}"):
            peeled[name.removesuffix("^{}")] = parts[0]
        else:
            direct[name] = parts[0]
    # An annotated tag names its commit through the peeled ref; a lightweight
    # tag points at the commit directly.
    return sorted(
        name
        for name, target in direct.items()
        if peeled.get(name, target) == revision
        and TAG_NAME_RE.fullmatch(name)
        and ".." not in name
        and "//" not in name
        and not name.endswith(("/", ".lock"))
    )


def materialize_packages(
    source: Path, *, checkout: Path, base_env: dict[str, str]
) -> list[Path]:
    """Materialize the exact Git revisions in the submitted Lake manifest.

    This deliberately does not use ``lake update``: Lake runs package
    post-update hooks, which are unnecessary for fetching and expand the
    pre-verification execution surface.
    """
    boundary = checkout.resolve()
    packages = manifest_packages(source)
    path_directories: dict[str, Path] = {}
    for package in packages:
        if not package["url"].startswith("path:"):
            continue
        name = package["name"]
        raw_value = package["url"].removeprefix("path:")
        package_dir = contained_path_dependency(source, raw_value, boundary, name)
        path_directories[name] = package_dir

    purge_untrusted_lake_state(boundary)
    reject_committed_build_artifacts(boundary)
    packages_dir = manifest_packages_directory(source, checkout=boundary)
    packages_owner = packages_dir.parent.parent
    permitted_owners = {source.resolve(), *path_directories.values()}
    if packages_owner not in permitted_owners:
        raise VerificationError(
            "Lake manifest packagesDir must belong to the project or a contained path dependency"
        )
    writable: list[Path] = []
    for owner in sorted(permitted_owners):
        writable.extend(remove_untrusted_lake_state(owner))
    packages_dir.mkdir(exist_ok=True)
    git_env = git_environment(source, base_env)
    Path(git_env["HOME"]).mkdir(parents=True)
    for package in packages:
        name = package["name"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
            raise VerificationError(f"unsafe package name in Lake manifest: {name!r}")
        repository_url = package["url"]
        if repository_url.startswith("path:"):
            continue
        revision = package["revision"]
        parsed = urlparse(repository_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise VerificationError(f"Git package {name!r} must use a credential-free HTTPS repository URL")
        if not submission_contract.SHA_RE.fullmatch(revision):
            raise VerificationError(f"Git package {name!r} is not pinned to a full commit")
        package_dir = packages_dir / name
        package_dir.mkdir()
        git = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "protocol.file.allow=never",
            *GIT_NO_AUTO_MAINTENANCE,
            "-C",
            str(package_dir),
        ]
        run([*git, "init", "--quiet"], env=git_env)
        run([*git, "remote", "add", "origin", repository_url], env=git_env)
        git_fetch(
            [*git, "fetch", "--quiet", "--depth=1", "origin", revision],
            remote=repository_url,
            env=git_env,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        # A depth-1 fetch of a bare commit brings no tags, so fetch the ones
        # naming this revision. They carry no history the pinned revision did
        # not already bring, and the revision itself stays the verified one.
        tags = revision_release_tags(git, revision, env=git_env, remote_url=repository_url)
        if tags:
            git_fetch(
                [
                    *git,
                    "fetch",
                    "--quiet",
                    "--depth=1",
                    "origin",
                    *(f"+refs/tags/{tag}:refs/tags/{tag}" for tag in tags),
                ],
                remote=repository_url,
                env=git_env,
                timeout=EXECUTION_BUDGET_SECONDS,
            )
        run([*git, "checkout", "--quiet", "--detach", revision], env=git_env)
        validate_preservable_git_checkout(
            package_dir,
            f"Git package {name!r}",
            allow_inert_submodules=True,
        )
        writable.extend(remove_untrusted_lake_state(package_dir))
    return validate_writable_directories(boundary, writable)


def reject_untrusted_package_artifacts(
    source: Path,
    packages: list[dict[str, str]],
    allowlist: dict[str, tuple[str, str]],
    *,
    checkout: Path,
) -> None:
    """Scan candidate-controlled packages after official closure verification."""
    for package in packages:
        if package["name"] not in allowlist:
            reject_committed_build_artifacts(
                package_checkout(source, package, checkout=checkout)
            )


def mathlib_cache_availability(transcript: str) -> bool | None:
    """Interpret the trusted cache client's completion summary."""
    downloaded = [
        int(count)
        for count in re.findall(r"(?im)^[\r ]*Downloaded:\s*([0-9]+)\s+file", transcript)
    ]
    if "Warning: some files were not found in the cache." in transcript:
        return False
    if downloaded:
        return any(count > 0 for count in downloaded)
    if "No files to download" in transcript:
        return True
    # Older cache clients did not expose a stable availability summary. Do not
    # claim either outcome when the trusted transcript is silent.
    return None


@dataclass(frozen=True)
class StagedTrustedClosure:
    """A disposable copy of one verified package closure."""

    source: Path
    root_package: Path
    lake_roots: tuple[Path, ...]
    source_snapshots: tuple[TrustedSourceSnapshot, ...]


@dataclass(frozen=True)
class TrustedSourceSnapshot:
    """Filesystem identity of one canonical or staged source tree."""

    root: Path
    entries: tuple[tuple[str, tuple[Any, ...]], ...]


@dataclass(frozen=True)
class StagedLakePromotion:
    """Validated staged state ready to move into one canonical package."""

    name: str
    staged_build: Path
    canonical_build: Path
    metadata: tuple[tuple[Path, Path], ...]


@dataclass(frozen=True)
class TrustedReplayWorkspace:
    """Verifier-authored root that configures the closure as dependencies."""

    source: Path
    lake_root: Path


def _trusted_source_snapshot(root: Path) -> TrustedSourceSnapshot:
    """Record source identity, excluding the intentionally mutable top-level .lake."""
    entries: list[tuple[str, tuple[Any, ...]]] = []
    for current, directories, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        directories[:] = [directory for directory in directories if directory != ".lake"]
        for name in [*directories, *filenames]:
            path = current_path / name
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                kind = "symlink"
                target: str | None = os.readlink(path)
                if name in directories:
                    directories.remove(name)
            elif stat.S_ISDIR(info.st_mode):
                kind = "directory"
                target = None
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
                target = None
            else:
                raise VerificationError("trusted package source contains a special file")
            entries.append(
                (
                    relative,
                    (
                        kind,
                        info.st_dev,
                        info.st_ino,
                        info.st_mode,
                        info.st_nlink,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        target,
                    ),
                )
            )
    return TrustedSourceSnapshot(root.resolve(), tuple(sorted(entries)))


def _validate_staged_source_copy(
    canonical: TrustedSourceSnapshot, staged: TrustedSourceSnapshot, name: str
) -> None:
    """Require staging to preserve structure and hard-link every regular source file."""
    canonical_entries = dict(canonical.entries)
    staged_entries = dict(staged.entries)
    if canonical_entries.keys() != staged_entries.keys():
        raise VerificationError(f"staged trusted package source is incomplete: {name!r}")
    for relative, canonical_info in canonical_entries.items():
        staged_info = staged_entries[relative]
        canonical_kind = canonical_info[0]
        if canonical_kind != staged_info[0] or canonical_info[-1] != staged_info[-1]:
            raise VerificationError(f"staged trusted package source changed: {name!r}")
        if canonical_kind == "file" and canonical_info[1:3] != staged_info[1:3]:
            raise VerificationError(
                f"staged trusted package source file was not hard-linked: {name!r}"
            )


def validate_trusted_source_snapshots(
    snapshots: tuple[TrustedSourceSnapshot, ...],
) -> None:
    """Recheck canonical and hard-linked staged sources after networked execution."""
    for snapshot in snapshots:
        if _trusted_source_snapshot(snapshot.root).entries != snapshot.entries:
            raise VerificationError(
                "trusted package source changed during the network-enabled cache phase"
            )


def stage_trusted_closure(
    source: Path,
    *,
    checkout: Path,
    packages: list[dict[str, str]],
    closure: set[str],
    root_name: str,
    destination: Path,
) -> StagedTrustedClosure:
    """Copy only a verified closure into a disposable Lake workspace."""
    if destination.is_symlink() or not destination.is_dir():
        raise VerificationError("trusted-cache staging boundary is not a real directory")
    by_name = {package["name"]: package for package in packages}
    if not closure <= by_name.keys() or root_name not in closure:
        raise VerificationError("trusted-cache staging closure is incomplete")

    staged_packages = destination / ".lake" / "packages"
    staged_packages.mkdir(parents=True)
    manifest: list[dict[str, str]] = []
    source_snapshots: list[TrustedSourceSnapshot] = []
    for name in sorted(closure):
        package = by_name.get(name)
        if package is None:
            raise VerificationError(f"trusted package {name!r} is absent from the manifest")
        if package["url"].startswith("path:"):
            raise VerificationError(f"trusted package {name!r} may not use a path dependency")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in {".", ".."}:
            raise VerificationError(f"unsafe trusted package name: {name!r}")
        canonical = package_checkout(source, package, checkout=checkout)
        if canonical.is_symlink() or not canonical.is_dir():
            raise VerificationError(f"trusted package checkout is not a real directory: {canonical}")
        staged = staged_packages / name
        # Staging and canonical state deliberately share a filesystem. Hard
        # links make the large verified source closure cheap to reproduce; the
        # sandbox exposes these files read-only and grants writes only below
        # each newly created staged .lake root.
        shutil.copytree(
            canonical,
            staged,
            symlinks=True,
            ignore=shutil.ignore_patterns(".lake"),
            copy_function=os.link,
        )
        canonical_snapshot = _trusted_source_snapshot(canonical)
        staged_snapshot = _trusted_source_snapshot(staged)
        _validate_staged_source_copy(canonical_snapshot, staged_snapshot, name)
        source_snapshots.extend((canonical_snapshot, staged_snapshot))
        if (staged / ".git").is_symlink() or not (staged / ".git").is_dir():
            raise VerificationError(f"staged trusted package has no real Git metadata: {name!r}")
        manifest.append(
            {
                "name": package["manifest_name"],
                "type": "git",
                "url": package["url"],
                "rev": package["revision"],
            }
        )

    write_json(
        destination / "lake-manifest.json",
        {"version": "1.2.0", "packagesDir": ".lake/packages", "packages": manifest},
    )
    staged_manifest = manifest_packages(destination)
    for package in staged_manifest:
        staged_lake = package_checkout(
            destination, package, checkout=destination
        ) / ".lake"
        (staged_lake / "build").mkdir(parents=True)
        (staged_lake / "config").mkdir()
    reset_trusted_lake_state(
        destination,
        closure,
        packages=staged_manifest,
        checkout=destination,
    )
    root = package_checkout(
        destination,
        next(package for package in staged_manifest if package["name"] == root_name),
        checkout=destination,
    )
    nested_package_links(destination, root, checkout=destination, allowed_names=closure)

    lake_roots: list[Path] = []
    boundary = destination.resolve()
    for name in sorted(closure):
        package = next(package for package in staged_manifest if package["name"] == name)
        lake_root = package_checkout(
            destination, package, checkout=destination
        ) / ".lake"
        if lake_root.is_symlink() or not lake_root.is_dir():
            raise VerificationError(f"staged trusted package Lake root is invalid: {name!r}")
        resolved = lake_root.resolve()
        try:
            resolved.relative_to(boundary)
        except ValueError as error:
            raise VerificationError(
                f"staged trusted package Lake root escapes its boundary: {name!r}"
            ) from error
        lake_roots.append(resolved)
    return StagedTrustedClosure(
        destination.resolve(), root.resolve(), tuple(lake_roots), tuple(source_snapshots)
    )


def _resolve_staged_symlink(path: Path, root: Path) -> Path:
    """Resolve one symlink without ever traversing outside its build root."""
    current = path.parent
    remaining = list(Path(os.readlink(path)).parts)
    traversed_links = 0
    while remaining:
        component = remaining.pop(0)
        if component in {"", "."}:
            continue
        current = current.parent if component == ".." else current / component
        try:
            current.relative_to(root)
        except ValueError as error:
            raise VerificationError("staged build symlink escapes its build root") from error
        try:
            info = current.lstat()
        except OSError as error:
            raise VerificationError("staged build symlink has a missing target") from error
        if stat.S_ISLNK(info.st_mode):
            target = Path(os.readlink(current))
            if target.is_absolute():
                raise VerificationError("staged build symlink has an absolute target")
            traversed_links += 1
            if traversed_links > 40:
                raise VerificationError("staged build symlink chain is too deep")
            remaining = [*target.parts, *remaining]
            current = current.parent
    return current


def _validate_staged_build_tree(build: Path, name: str) -> None:
    """Reject generated filesystem objects that could escape after promotion."""
    root = build.resolve()
    if build.is_symlink() or not build.is_dir():
        raise VerificationError(f"staged trusted package build is invalid: {name!r}")
    hardlinks: dict[tuple[int, int], tuple[int, int]] = {}
    for current, directories, filenames in os.walk(build, followlinks=False):
        current_path = Path(current)
        for entry_name in [*directories, *filenames]:
            path = current_path / entry_name
            info = path.lstat()
            mode = info.st_mode
            if stat.S_ISLNK(mode):
                target = os.readlink(path)
                if Path(target).is_absolute():
                    raise VerificationError(
                        f"staged trusted package build contains an absolute symlink: {name!r}"
                    )
                try:
                    _resolve_staged_symlink(path, root)
                except VerificationError as error:
                    raise VerificationError(
                        f"staged trusted package build contains an escaping symlink: {name!r}"
                    ) from error
                continue
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise VerificationError(
                    f"staged trusted package build contains a special file: {name!r}"
                )
            key = (info.st_dev, info.st_ino)
            observed, links = hardlinks.get(key, (0, info.st_nlink))
            hardlinks[key] = (observed + 1, links)
    if any(observed != links for observed, links in hardlinks.values()):
        raise VerificationError(
            f"staged trusted package build contains an external hard link: {name!r}"
        )


def _staged_lake_metadata(
    staged_lake: Path, canonical_lake: Path, name: str
) -> tuple[tuple[Path, Path], ...]:
    """Validate generic Lake archive/trace pairs outside generated directories."""
    files: dict[pathlib.PurePosixPath, Path] = {}
    directories: set[pathlib.PurePosixPath] = set()
    total_bytes = 0
    for expected in ("build", "config"):
        path = staged_lake / expected
        if path.is_symlink() or not path.is_dir():
            raise VerificationError(
                f"staged trusted package Lake {expected} is invalid: {name!r}"
            )

    for current, child_directories, filenames in os.walk(staged_lake, followlinks=False):
        current_path = Path(current)
        relative_current = pathlib.PurePosixPath(current_path.relative_to(staged_lake).as_posix())
        if relative_current == pathlib.PurePosixPath("."):
            child_directories[:] = [
                child for child in child_directories if child not in {"build", "config", "packages"}
            ]
        for child in child_directories:
            path = current_path / child
            if path.is_symlink() or not path.is_dir():
                raise VerificationError(
                    f"staged trusted package Lake metadata contains a symlink: {name!r}"
                )
            directories.add(pathlib.PurePosixPath(path.relative_to(staged_lake).as_posix()))
        for filename in filenames:
            path = current_path / filename
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise VerificationError(
                    f"staged trusted package Lake metadata is not a regular file: {name!r}"
                )
            relative = pathlib.PurePosixPath(path.relative_to(staged_lake).as_posix())
            files[relative] = path
            total_bytes += info.st_size
            if (
                len(files) > MAX_STAGED_LAKE_METADATA_FILES
                or total_bytes > MAX_STAGED_LAKE_METADATA_BYTES
            ):
                raise VerificationError(
                    f"staged trusted package Lake metadata exceeds its limit: {name!r}"
                )

    archives = {
        relative
        for relative in files
        if not relative.name.endswith(".trace")
        and relative.with_name(relative.name + ".trace") in files
    }
    expected = {
        *archives,
        *(relative.with_name(relative.name + ".trace") for relative in archives),
    }
    if set(files) != expected:
        raise VerificationError(
            f"staged trusted package Lake metadata is not paired archive state: {name!r}"
        )
    for archive in archives:
        lowered_name = archive.name.lower()
        if (
            any(part.lower() in STAGED_LAKE_CONTROL_DIRECTORIES for part in archive.parts[:-1])
            or lowered_name in STAGED_LAKE_CONTROL_DIRECTORIES
            or lowered_name in STAGED_LAKE_CONTROL_NAMES
            or Path(lowered_name).suffix in COMPILED_ARTIFACT_SUFFIXES - {".trace"}
            or lowered_name.endswith(COMPILED_ARTIFACT_NAME_SUFFIXES)
        ):
            raise VerificationError(
                f"staged trusted package Lake metadata is control-plane state: {name!r}"
            )
    required_directories = {
        parent
        for relative in files
        for parent in relative.parents
        if parent != pathlib.PurePosixPath(".")
    }
    if directories != required_directories:
        raise VerificationError(
            f"staged trusted package Lake metadata contains an unexpected directory: {name!r}"
        )

    result: list[tuple[Path, Path]] = []
    for relative in sorted(files):
        destination = canonical_lake.joinpath(*relative.parts)
        if destination.exists() or destination.is_symlink():
            raise VerificationError(
                f"canonical trusted package Lake metadata already exists: {name!r}"
            )
        result.append((files[relative], destination))
    return tuple(result)


def validate_staged_lake_promotions(
    source: Path,
    staged_source: Path,
    *,
    checkout: Path,
    packages: list[dict[str, str]],
    closure: set[str],
    root_name: str,
) -> tuple[StagedLakePromotion, ...]:
    """Validate every staged package before any canonical state is replaced."""
    canonical_by_name = {package["name"]: package for package in packages}
    staged_by_name = {package["name"]: package for package in manifest_packages(staged_source)}
    if set(staged_by_name) != closure:
        raise VerificationError("trusted-cache staged package mapping is incomplete")
    for name in sorted(closure):
        canonical = canonical_by_name.get(name)
        staged = staged_by_name[name]
        if canonical is None or (
            canonical["repository"].lower() != staged["repository"].lower()
            or canonical["revision"] != staged["revision"]
        ):
            raise VerificationError(
                f"trusted-cache staged package mapping changed: {name!r}"
            )

    staged_root_package = staged_by_name.get(root_name)
    if staged_root_package is None:
        raise VerificationError("trusted-cache staged root package is missing")
    staged_root = package_checkout(
        staged_source, staged_root_package, checkout=staged_source
    )
    staged_links = staged_root / ".lake" / "packages"
    if staged_links.is_symlink() or not staged_links.is_dir():
        raise VerificationError("trusted-cache staged package links are invalid")
    expected_links = {
        package["name"]: package for package in manifest_packages(staged_root)
    }
    if set(path.name for path in staged_links.iterdir()) != set(expected_links):
        raise VerificationError("trusted-cache staged package links changed")
    for name, expected in expected_links.items():
        link = staged_links / name
        actual = staged_by_name.get(name)
        if actual is None or (
            actual["repository"].lower() != expected["repository"].lower()
            or actual["revision"] != expected["revision"]
        ):
            raise VerificationError(
                f"trusted-cache staged dependency mapping changed: {name!r}"
            )
        target = package_checkout(staged_source, actual, checkout=staged_source)
        if not link.is_symlink() or link.resolve(strict=True) != target.resolve(strict=True):
            raise VerificationError(
                f"trusted-cache staged dependency link changed: {name!r}"
            )

    promotions: list[StagedLakePromotion] = []
    for name in sorted(closure):
        canonical_package = canonical_by_name.get(name)
        staged_package = staged_by_name.get(name)
        if canonical_package is None or staged_package is None:
            raise VerificationError(f"trusted-cache promotion package is missing: {name!r}")
        canonical_dir = package_checkout(source, canonical_package, checkout=checkout)
        staged_dir = package_checkout(staged_source, staged_package, checkout=staged_source)
        canonical_lake = canonical_dir / ".lake"
        staged_lake = staged_dir / ".lake"
        for lake, field in ((canonical_lake, "canonical"), (staged_lake, "staged")):
            if lake.is_symlink() or not lake.is_dir():
                raise VerificationError(f"{field} trusted package Lake root is invalid: {name!r}")
        canonical_entries = {path.name for path in canonical_lake.iterdir()}
        if canonical_entries != {"build", "config"}:
            raise VerificationError(
                f"canonical trusted package Lake state is not fresh: {name!r}"
            )
        canonical_build = canonical_lake / "build"
        staged_build = staged_lake / "build"
        if canonical_build.is_symlink() or not canonical_build.is_dir():
            raise VerificationError(f"canonical trusted package build is invalid: {name!r}")
        if any(canonical_build.iterdir()):
            raise VerificationError(f"canonical trusted package build is not fresh: {name!r}")
        if staged_build.stat().st_dev != canonical_build.parent.stat().st_dev:
            raise VerificationError(f"trusted-cache staging is on another filesystem: {name!r}")
        _validate_staged_build_tree(staged_build, name)
        metadata = _staged_lake_metadata(staged_lake, canonical_lake, name)
        promotions.append(
            StagedLakePromotion(name, staged_build, canonical_build, metadata)
        )
    return tuple(promotions)


def promote_staged_lake_state(promotions: tuple[StagedLakePromotion, ...]) -> None:
    """Move already-validated build and release state into canonical packages."""
    for promotion in promotions:
        promotion.canonical_build.rmdir()
        os.replace(promotion.staged_build, promotion.canonical_build)
        for source, destination in promotion.metadata:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)


def create_trusted_replay_workspace(
    source: Path,
    *,
    checkout: Path,
    packages: list[dict[str, str]],
    closure: set[str],
    root_name: str,
    destination: Path,
) -> TrustedReplayWorkspace:
    """Create a synthetic root that configures canonical packages as dependencies."""
    if destination.exists() or destination.is_symlink():
        raise VerificationError("trusted-cache replay workspace is not fresh")
    by_name = {package["name"]: package for package in packages}
    root_package = by_name.get(root_name)
    if root_package is None or not closure <= by_name.keys():
        raise VerificationError("trusted-cache replay closure is incomplete")
    destination.mkdir()
    destination.joinpath("lakefile.toml").write_text(
        "\n".join(
            (
                'name = "palomarTrustedCacheReplay"',
                'version = "0.0.0"',
                "",
                "[[require]]",
                f"name = {json.dumps(root_name)}",
                f"git = {json.dumps(root_package['url'])}",
                f"rev = {json.dumps(root_package['revision'])}",
                "",
            )
        ),
        encoding="utf-8",
    )
    root_checkout = package_checkout(source, root_package, checkout=checkout)
    config_files = [
        name for name in ("lakefile.toml", "lakefile.lean") if (root_checkout / name).is_file()
    ]
    if len(config_files) != 1:
        raise VerificationError("trusted-cache replay root has ambiguous Lake configuration")
    try:
        authoritative_manifest = json.loads(
            (root_checkout / "lake-manifest.json").read_text(encoding="utf-8")
        )
        dependency_entries = authoritative_manifest["packages"]
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as error:
        raise VerificationError("trusted-cache replay root manifest is invalid") from error
    if not isinstance(dependency_entries, list) or not all(
        isinstance(entry, dict) for entry in dependency_entries
    ):
        raise VerificationError("trusted-cache replay root manifest has invalid packages")
    normalized_dependencies = manifest_packages(root_checkout)
    if (
        len(normalized_dependencies) != len(dependency_entries)
        or {package["name"] for package in normalized_dependencies} != closure - {root_name}
    ):
        raise VerificationError("trusted-cache replay root manifest changed its closure")
    root_entry = {
        "url": root_package["url"],
        "type": "git",
        "subDir": None,
        "scope": "",
        "rev": root_package["revision"],
        "name": root_package["manifest_name"],
        "manifestFile": "lake-manifest.json",
        "inputRev": root_package["revision"],
        "inherited": False,
        "configFile": config_files[0],
    }
    write_json(
        destination / "lake-manifest.json",
        {
            "version": authoritative_manifest.get("version", "1.1.0"),
            "packagesDir": ".lake/packages",
            "packages": [root_entry, *dependency_entries],
        },
    )
    lake_root = destination / ".lake"
    packages_root = lake_root / "packages"
    (lake_root / "build").mkdir(parents=True)
    (lake_root / "config").mkdir()
    packages_root.mkdir()
    boundary = checkout.resolve()
    for name in sorted(closure):
        target = package_checkout(source, by_name[name], checkout=boundary)
        if target.is_symlink() or not target.is_dir():
            raise VerificationError(
                f"trusted-cache replay package is not a real checkout: {name!r}"
            )
        (packages_root / name).symlink_to(target, target_is_directory=True)
    return TrustedReplayWorkspace(destination.resolve(), lake_root.resolve())


def get_mathlib_cache(
    source: Path,
    *,
    checkout: Path,
    base_env: dict[str, str],
    allowlist: dict[str, tuple[str, str]],
    lake: Path,
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
    resource_properties: tuple[str, ...] = (),
) -> dict[str, bool | None]:
    """Run the trusted cache client and report whether it supplied the closure."""
    packages = manifest_packages(source)
    _roots, aliases = allowed_roots()
    mathlib = next(
        (
            package
            for package in packages
            if canonical_repository(str(package["repository"]), aliases).lower()
            == "leanprover-community/mathlib4"
        ),
        None,
    )
    if mathlib is None:
        return {"required": False, "available": None}
    package_dir = package_checkout(source, mathlib, checkout=checkout)
    if not (package_dir / ".git").is_dir():
        raise VerificationError("official Mathlib dependency is not a Git checkout")
    git_env = git_environment(source, base_env)
    head = run(
        [
            "git",
            "-C",
            str(package_dir),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "rev-parse",
            "HEAD",
        ],
        env=git_env,
    ).stdout.strip()
    if head != mathlib["revision"]:
        raise VerificationError("Mathlib checkout does not match lake-manifest.json")
    origin = run(["git", "-C", str(package_dir), "remote", "get-url", "origin"], env=git_env).stdout.strip()
    if (github_repository(origin) or "").lower() != "leanprover-community/mathlib4":
        raise VerificationError("Mathlib checkout has an unexpected origin")
    changes = run(
        [
            "git",
            "-C",
            str(package_dir),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
        ],
        env=git_env,
    ).stdout.strip()
    if changes:
        raise VerificationError("Mathlib source was modified while configuring the workspace")

    # Run Mathlib as the workspace root so candidate Lake configuration never
    # executes during the network-enabled phase. Its independently verified
    # closure is copied into a disposable workspace first: the cache client can
    # use arbitrary Lake release facets there without gaining write access to
    # canonical package source or build state.
    closure = {
        mathlib["name"],
        *(dependency["name"] for dependency in manifest_packages(package_dir)),
    }
    if not closure <= allowlist.keys():
        raise VerificationError("Mathlib cache closure is outside the verified allowlist")
    # Candidate configuration ran with these directories writable. Recreate
    # every verified package's .lake tree before any staged output can be
    # promoted back into it.
    reset_trusted_lake_state(
        source,
        closure,
        packages=packages,
        checkout=checkout,
    )
    cache_env = base_env.copy()
    cache_env["LAKE_PKG_URL_MAP"] = trusted_package_url_map(
        packages, manifest_packages(package_dir)
    )

    cache_available: bool | None
    with tempfile.TemporaryDirectory(
        prefix=".palomar-trusted-cache-", dir=checkout.parent
    ) as staging_directory:
        staged = stage_trusted_closure(
            source,
            checkout=checkout,
            packages=packages,
            closure=closure,
            root_name=mathlib["name"],
            destination=Path(staging_directory),
        )
        staged_home = staged.root_package / ".lake" / "config" / "home"
        staged_temporary = staged.root_package / ".lake" / "config" / "tmp"
        staged_home.mkdir(exist_ok=True)
        staged_temporary.mkdir(exist_ok=True)
        staged_env = cache_env.copy()
        staged_env.update(
            {
                "HOME": str(staged_home.resolve()),
                "TMPDIR": str(staged_temporary.resolve()),
                "LEAN_ABORT_ON_PANIC": "1",
            }
        )
        cache_result = sandboxed_run(
            [str(lake), "exe", "cache", "get"],
            cwd=staged.root_package,
            environment=staged_env,
            writable_directories=list(staged.lake_roots),
            readable_paths=sorted({staged.source, *system_readable_paths()}),
            executable_paths=executable_paths,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
            unrestricted_network=True,
            resource_properties=resource_properties,
        )
        cache_transcript = f"{cache_result.stdout}\n{cache_result.stderr}"
        cache_available = mathlib_cache_availability(cache_transcript)
        validate_trusted_source_snapshots(staged.source_snapshots)
        promotions = validate_staged_lake_promotions(
            source,
            staged.source,
            checkout=checkout,
            packages=packages,
            closure=closure,
            root_name=mathlib["name"],
        )
        promote_staged_lake_state(promotions)

    nested_packages = nested_package_links(
        source, package_dir, checkout=checkout, allowed_names=closure
    )
    replay_writable_files: list[Path] = []
    proofwidgets = next((package for package in packages if package["name"] == "proofwidgets"), None)
    if proofwidgets and proofwidgets["name"] in closure:
        # ProofWidgets' official Lake target records this generated replay
        # marker beside the pinned lockfile. Grant only this exact file; a
        # qualified root must never write its source tree or compiled output.
        lock_hash = (
            package_checkout(source, proofwidgets, checkout=checkout)
            / "widget"
            / "package-lock.json.hash"
        )
        lock_hash.touch(exist_ok=True)
        if lock_hash.is_symlink() or not lock_hash.is_file():
            raise VerificationError("ProofWidgets replay marker is not a regular file")
        replay_writable_files.append(lock_hash.resolve())
    cache_writable = validate_writable_directories(
        checkout,
        trusted_lake_directories(source, closure, checkout=checkout),
    )
    home = package_dir / ".lake" / "config" / "home"
    temporary = package_dir / ".lake" / "config" / "tmp"
    home.mkdir(exist_ok=True)
    temporary.mkdir(exist_ok=True)
    cache_env.update(
        {
            "HOME": str(home.resolve()),
            "TMPDIR": str(temporary.resolve()),
            "LEAN_ABORT_ON_PANIC": "1",
        }
    )
    try:
        # Replay only the fully validated staged state in the canonical closure.
        # Lake records local hash metadata during replay; creating it here
        # prevents a qualified root from later needing write access to Mathlib
        # or its dependencies.
        sandboxed_run(
            [str(lake), "build"],
            cwd=package_dir,
            environment=cache_env,
            writable_directories=cache_writable,
            writable_files=replay_writable_files,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        # A root-scoped replay does not create Lake's dependency-scoped config
        # entries. Build a verifier-authored empty root as well so later
        # candidate configuration can consume those entries read-only instead
        # of requesting writes to frozen trusted package state.
        with tempfile.TemporaryDirectory(
            prefix=".palomar-trusted-replay-", dir=checkout.parent
        ) as replay_directory:
            replay = create_trusted_replay_workspace(
                source,
                checkout=checkout,
                packages=packages,
                closure=closure,
                root_name=mathlib["name"],
                destination=Path(replay_directory) / "workspace",
            )
            replay_home = replay.lake_root / "config" / "home"
            replay_temporary = replay.lake_root / "config" / "tmp"
            replay_home.mkdir()
            replay_temporary.mkdir()
            replay_env = cache_env.copy()
            replay_env.update(
                {"HOME": str(replay_home.resolve()), "TMPDIR": str(replay_temporary.resolve())}
            )
            sandboxed_run(
                [str(lake), "build"],
                cwd=replay.source,
                environment=replay_env,
                writable_directories=[replay.lake_root, *cache_writable],
                readable_paths=sorted(
                    {replay.source, checkout.resolve(), *system_readable_paths()}
                ),
                executable_paths=executable_paths,
                tools=tools,
                timeout=EXECUTION_BUDGET_SECONDS,
            )
        return {"required": True, "available": cache_available}
    finally:
        if nested_packages.is_symlink():
            nested_packages.unlink()
        elif nested_packages.is_dir():
            shutil.rmtree(nested_packages)


def source_matches_checkout(path: Path, package_dir: Path) -> bool:
    try:
        relative = path.resolve().relative_to(package_dir.resolve()).as_posix()
    except ValueError:
        return False
    git = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "protocol.file.allow=never",
        "-C",
        str(package_dir),
    ]
    env = os.environ.copy()
    env.pop("LEAN_STACK_SIZE_KB", None)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    expected = run([*git, "rev-parse", f"HEAD:{relative}"], env=env, check=False)
    actual = run([*git, "hash-object", "--", str(path.resolve())], env=env, check=False)
    return (
        expected.returncode == 0
        and actual.returncode == 0
        and expected.stdout.strip() == actual.stdout.strip()
    )


@dataclass(frozen=True)
class LeanHeader:
    """A Lean source header, as the compiler's own parser reports it."""

    is_module: bool
    imports: tuple[str, ...]


def parse_lean_header(stdout: str) -> LeanHeader:
    """Read one `lean --deps-json` report.

    The compiler injects `Init` into every header that does not say `prelude`,
    so those entries are dropped: this reports the modules an author wrote. A
    Challenge that imports `Init` by hand is therefore not credited with it,
    which costs nothing that a reviewer reads.
    """
    lines = [line for line in stdout.splitlines() if line.strip()]
    try:
        payload = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError) as error:
        raise VerificationError("Lean did not report a parsable header") from error
    entries = payload.get("imports") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        raise VerificationError("Lean reported no single header")
    reported = entries[0]
    errors = reported.get("errors") or []
    if errors:
        raise VerificationError(f"Lean rejected the header: {str(errors[0])[:500]}")
    result = reported.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("isModule"), bool):
        raise VerificationError("Lean did not report whether the source is a module")
    reported_imports = result.get("imports")
    if not isinstance(reported_imports, list):
        raise VerificationError("Lean did not report the header imports")
    modules: list[str] = []
    for entry in reported_imports:
        if not isinstance(entry, dict) or not isinstance(entry.get("module"), str):
            raise VerificationError("Lean reported an unreadable header import")
        module = entry["module"]
        if module != "Init":
            modules.append(module)
    return LeanHeader(is_module=result["isModule"], imports=tuple(sorted(set(modules))))


def lean_header(
    source: Path,
    *,
    lean_source: Path,
    lean: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> LeanHeader:
    """Ask Lean to read a source header.

    ``--deps-json`` runs the compiler's own parser, the one Lake uses to decide
    which artifacts a module produces and which modules it imports, so
    Palomar's reading cannot drift from Lean's. The header is parsed, never
    elaborated, so this reads the candidate's source without running it.
    """
    proc = sandboxed_run(
        [str(lean), "--deps-json", str(lean_source)],
        cwd=source,
        environment=environment,
        writable_directories=writable_directories,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
    )
    return parse_lean_header(proc.stdout)


def _source_header_entries(
    files: list[Path], *, source: Path, lean: Path, environment: dict[str, str],
    writable_directories: list[Path], readable_paths: list[Path],
    executable_paths: list[Path], tools: dict[Path, str],
) -> Iterator[tuple[Path, Any]]:
    """Yield `lean --deps-json` header entries for many sources in bounded batches.

    --deps-json only parses headers, including unused sources; it never imports
    or elaborates the candidate. Batch requests bound argv size and avoid a
    separate sandbox setup per file.
    """
    for start in range(0, len(files), 64):
        batch = files[start:start + 64]
        proc = sandboxed_run(
            [str(lean), "--deps-json", *(str(path) for path in batch)],
            cwd=source, environment=environment, writable_directories=writable_directories,
            readable_paths=readable_paths, executable_paths=executable_paths, tools=tools,
        )
        try:
            entries = json.loads(proc.stdout.strip())["imports"]
            if not isinstance(entries, list) or len(entries) != len(batch):
                raise ValueError("header count differs from source count")
        except (ValueError, KeyError, TypeError) as error:
            raise VerificationError(
                "Lean did not return the requested source headers",
                code="palomar.source_header_unavailable", owner="palomar", retryable=True,
            ) from error
        yield from zip(batch, entries, strict=True)


def confirm_source_modules(
    checkout: Path, *, source: Path, lean: Path, environment: dict[str, str],
    writable_directories: list[Path], readable_paths: list[Path],
    executable_paths: list[Path], tools: dict[Path, str],
) -> frozenset[str]:
    """Confirm every submitted header with Lean, before candidate Lake code runs.

    Returns the union of the modules those headers import, which tells the
    trusted-root phase which allowlisted modules the candidate can reach.
    """
    # Keep the lexical precheck: Lean's fast parser also accepts moduleFoo.
    files = [path for path in lean_source_files(checkout) if path.name != "lakefile.lean"]
    imports: set[str] = set()
    for path, entry in _source_header_entries(
        files, source=source, lean=lean, environment=environment,
        writable_directories=writable_directories, readable_paths=readable_paths,
        executable_paths=executable_paths, tools=tools,
    ):
        relative = path.relative_to(checkout).as_posix()
        try:
            header = parse_lean_header(json.dumps({"imports": [entry]}))
        except VerificationError as error:
            raise VerificationError(
                f"{relative}: {error}", code="source.invalid_header", path=relative,
            ) from error
        if not header.is_module:
            raise VerificationError(
                f"{relative} does not use Lean's module system",
                code="source.module_required", path=relative, line=1,
            )
        imports.update(header.imports)
    return frozenset(imports)


def untrusted_package_imports(
    source: Path, packages: list[dict[str, str]], allowlist: dict[str, tuple[str, str]], *,
    checkout: Path, lean: Path, environment: dict[str, str],
    writable_directories: list[Path], readable_paths: list[Path],
    executable_paths: list[Path], tools: dict[Path, str],
) -> frozenset[str] | None:
    """Modules imported by sources of dependencies outside the verified allowlist.

    The candidate build compiles these packages itself, so any allowlisted
    module they import must already be built. A header Lean cannot read
    contributes nothing here; the candidate build reports it. None means Lean
    returned no headers at all, so the caller cannot narrow trusted builds.
    """
    files: set[Path] = set()
    for package in packages:
        if package["name"] in allowlist:
            continue
        package_dir = package_checkout(source, package, checkout=checkout)
        if package_dir.is_dir():
            files.update(
                path for path in lean_source_files(package_dir)
                if path.name != "lakefile.lean" and not path.is_symlink()
            )
    imports: set[str] = set()
    try:
        for _path, entry in _source_header_entries(
            sorted(files), source=source, lean=lean, environment=environment,
            writable_directories=writable_directories, readable_paths=readable_paths,
            executable_paths=executable_paths, tools=tools,
        ):
            try:
                imports.update(parse_lean_header(json.dumps({"imports": [entry]})).imports)
            except VerificationError:
                continue
    except VerificationError:
        return None
    return frozenset(imports)


def lean_source_dependencies(
    source: Path,
    *,
    challenge_source: Path,
    lean: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> list[Path]:
    proc = sandboxed_run(
        [str(lean), "--src-deps", str(challenge_source)],
        cwd=source,
        environment=environment,
        writable_directories=writable_directories,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
    )
    dependencies: set[Path] = set()
    for line in proc.stdout.splitlines():
        value = line.strip()
        if not value:
            continue
        path = Path(value)
        if not path.is_absolute():
            raise VerificationError(f"Lean reported a non-absolute source dependency: {value!r}")
        resolved = path.resolve()
        if resolved.suffix != ".lean" or not resolved.is_file():
            raise VerificationError(f"Lean reported an invalid source dependency: {value!r}")
        dependencies.add(resolved)
    return sorted(dependencies)


def audit_challenge_sources(
    source: Path,
    *,
    checkout: Path,
    dependency_sources: list[Path],
    lean_prefix: Path,
    allowlist: dict[str, tuple[str, str]],
    writable_directories: list[Path],
) -> dict[str, Any]:
    packages = manifest_packages(source)
    by_name = {package["name"]: package for package in packages}
    untrusted: list[str] = []
    dependencies: dict[tuple[str, str], None] = {}
    qualified_allowlisted = False
    toolchain_prefix = lean_prefix.resolve()

    for resolved in dependency_sources:
        try:
            resolved.relative_to(toolchain_prefix)
            continue
        except ValueError:
            pass
        if path_is_within(resolved, writable_directories):
            untrusted.append(str(resolved))
            continue
        package_name = source_package(resolved, source, checkout=checkout)
        if package_name is None:
            # Any candidate-local helper import expands the unaudited statement
            # surface and is forbidden in v1.
            untrusted.append(str(resolved))
            continue
        package = by_name.get(package_name)
        if not package:
            untrusted.append(str(resolved))
            continue
        package_dir = package_checkout(source, package, checkout=checkout)
        if not source_matches_checkout(resolved, package_dir):
            untrusted.append(str(resolved))
            continue
        if package_name in allowlist:
            repository, level = allowlist[package_name]
            dependencies[(repository, "allowlisted")] = None
            qualified_allowlisted = qualified_allowlisted or level == "qualified"
            continue
        # A repository is not importable merely because Palomar has already
        # accepted a record from it.
        untrusted.append(str(resolved))

    serialized_dependencies = [
        {"repository": repository, "provenance": provenance}
        for repository, provenance in sorted(dependencies)
    ]
    return {
        "source_count": len(dependency_sources),
        "dependencies": serialized_dependencies,
        "untrusted_sources": untrusted[:100],
        "trust_level": "qualified" if qualified_allowlisted else "high",
    }


def lake_environment_value(
    name: str,
    *,
    source: Path,
    lake: Path,
    printenv: Path,
    environment: dict[str, str],
    writable_directories: list[Path],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
    allowed_roots: list[Path],
) -> str:
    proc = sandboxed_run(
        [str(lake), "env", str(printenv), name],
        cwd=source,
        environment=environment,
        writable_directories=writable_directories,
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
    )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise VerificationError(f"Lake did not report {name}")
    value = lines[-1]
    paths = value.split(os.pathsep)
    if not paths or any(not path or not Path(path).is_absolute() for path in paths):
        raise VerificationError(f"Lake reported an invalid {name}")
    resolved = [Path(path).resolve() for path in paths]
    if any(not path_is_within(path, allowed_roots) for path in resolved):
        raise VerificationError(f"Lake reported {name} outside the materialized project")
    return os.pathsep.join(str(path) for path in resolved)


def resolve_module_source(
    module: str,
    *,
    project: Path,
    lean_source_path: str,
) -> Path:
    """Resolve a configured module using Lake's ordered source roots."""
    suffix = module_source_suffix(module)
    for root_value in lean_source_path.split(os.pathsep):
        if not root_value:
            continue
        candidate = Path(root_value).joinpath(*suffix.parts)
        if not candidate.exists() and not candidate.is_symlink():
            continue
        if candidate.is_symlink() or not candidate.is_file():
            raise VerificationError(f"configured module {module!r} is not a regular source file")
        resolved = candidate.resolve()
        try:
            resolved.relative_to(project.resolve())
        except ValueError as error:
            raise VerificationError(
                f"configured module {module!r} resolves outside the selected project"
            ) from error
        return resolved
    raise VerificationError(f"configured module {module!r} has no source file in Lake's source path")


COMPARATOR_FAILURE_MARKERS = (
    "uncaught exception", "panic at", "not found in environment", "error:", "error]", "failed",
    "rejected the solution", "exited with",
)
RETRY_SAME_COMMIT = (
    "Do not change the repository. Retry the same commit later; report the "
    "workflow URL if the problem recurs."
)


def comparator_failure_excerpt(log: str, *, limit: int = 10) -> str:
    """The lines of a build or judge log that say why it stopped.

    A submitter should not have to read a build log of several thousand lines
    to find the one line that matters, so the lines that name a failure are
    carried into the report. The whole tail is kept separately for an operator.
    """
    lines = [line.rstrip() for line in log.splitlines() if line.strip()]
    marked = [
        line for line in lines
        if any(marker in line.lower() for marker in COMPARATOR_FAILURE_MARKERS)
    ]
    chosen = (marked or lines)[-limit:]
    return "\n".join(line[:400] for line in chosen)


MAX_BUILD_ERROR_EXCERPTS = 20
MAX_BUILD_ERROR_EXCERPT_CHARS = 8_000
LEAN_BUILD_ERROR_RE = re.compile(
    r"^error: (?P<path>.+?\.lean):(?P<line>[0-9]{1,10}):(?P<column>[0-9]{1,10}):",
    re.MULTILINE,
)
BUILD_MESSAGE_BOUNDARY_RE = re.compile(
    r"^(?:(?:error|warning|info|trace): |[✔✖⚠ℹ] \[)", re.MULTILINE,
)


def solution_build_error_excerpts(log: str) -> dict[str, Any]:
    """Keep multiline Lean errors even when later output displaces the log tail.

    These excerpts are evidence only; the process exit code determines failure.
    Each block ends at the next diagnostic or Lake progress line. Report both
    size truncation and errors omitted by the count limit explicitly.
    """
    plain = re.sub(r"\x1b\[[0-9;]*m", "", log)
    errors = []
    count = 0
    for match in LEAN_BUILD_ERROR_RE.finditer(plain):
        count += 1
        if len(errors) >= MAX_BUILD_ERROR_EXCERPTS:
            continue
        boundary = BUILD_MESSAGE_BOUNDARY_RE.search(plain, match.end())
        end = boundary.start() if boundary else len(plain)
        excerpt_end = min(end, match.start() + MAX_BUILD_ERROR_EXCERPT_CHARS)
        errors.append({
            "location": {
                "path": match.group("path")[:400],
                "line": int(match.group("line")),
                "column": int(match.group("column")),
            },
            "excerpt": plain[match.start():excerpt_end].rstrip(),
            "truncated": excerpt_end < end,
        })
    return {
        "schema_version": 1,
        "errors": errors,
        "omitted_error_count": count - len(errors),
        "output_truncated": bool(re.search(r"^<output truncated; omitted [0-9]+ bytes>", log, re.MULTILINE)),
    }


def solution_build_failure(
    report: dict[str, Any], proc: subprocess.CompletedProcess[str],
) -> VerificationError | None:
    """Record bounded build evidence without changing failure ownership."""
    log = (proc.stdout + "\n" + proc.stderr).strip()
    report["build_log_tail"] = log[-20_000:]
    if proc.returncode == 0:
        return None
    excerpts = solution_build_error_excerpts(log)
    report["build_error_excerpts"] = excerpts
    detail = "\n\n".join(error["excerpt"] for error in excerpts["errors"])
    return VerificationError(
        f"the Solution build failed (exit {proc.returncode})",
        code="solution.build_failed",
        detail=detail or comparator_failure_excerpt(log),
        next_action=(
            "Correct the Lean failure quoted above, commit it, and make a new submission."
        ),
    )


def comparator_verdict(returncode: int, log: str) -> VerificationError | None:
    """Say what a `lake comparator` exit means, and whose problem it is.

    Only a run that has judged the submission and found against it, in the
    comparator's own words, is a rejection. A comparator that could not start
    (exit 2), whose nested sandbox or kernel failed to run, or that stopped for
    a reason it does not name has established nothing about the submission.
    """
    if returncode == 0:
        return None
    excerpt = comparator_failure_excerpt(log)
    if returncode == 1 and re.search(r"^error: Illegal axiom detected: ", log, re.MULTILINE):
        return VerificationError(
            "the Solution depends on an axiom Palomar does not permit",
            code="comparator.illegal_axiom",
            detail=excerpt,
            next_action=(
                "Remove the disallowed axiom from the selected proof's dependencies. "
                "For native_decide, use a kernel-checked proof such as decide +kernel "
                "where feasible, then commit and resubmit."
            ),
        )
    if returncode == 2:
        return VerificationError(
            "lake comparator could not run",
            code="palomar.comparator_cannot_run",
            owner="palomar",
            detail=excerpt,
            next_action=RETRY_SAME_COMMIT,
            retryable=True,
        )
    if COMPARATOR_INFRASTRUCTURE_RE.search(log):
        return VerificationError(
            "lake comparator's nested sandbox or one of its kernels failed to run",
            code="palomar.comparator_sandbox_failed",
            owner="palomar",
            detail=excerpt,
            next_action=RETRY_SAME_COMMIT,
            retryable=True,
        )
    rejecting_kernels = COMPARATOR_KERNEL_REJECTED_RE.findall(log)
    if returncode == 1 and (
        COMPARATOR_VERDICT_RE.search(log) or COMPARATOR_LEAN_KERNEL in rejecting_kernels
    ):
        return VerificationError(
            "lake comparator rejected the project",
            code="comparator.rejected",
            detail=excerpt,
            next_action=(
                "Correct the Comparator failure quoted above, commit it, and make "
                "a new submission."
            ),
        )
    if rejecting_kernels:
        return VerificationError(
            "an independent kernel failed or rejected the proof that Lean's kernel accepted: "
            + ", ".join(sorted(set(rejecting_kernels))),
            code="palomar.kernel_disagreement",
            owner="palomar",
            detail=excerpt,
            next_action=(
                "Do not change the repository. Palomar must examine this run; report the "
                "workflow URL."
            ),
            retryable=True,
        )
    return VerificationError(
        f"lake comparator stopped without a verdict (exit {returncode})",
        code="palomar.comparator_unclassified",
        owner="palomar",
        detail=excerpt,
        next_action=RETRY_SAME_COMMIT,
        retryable=True,
    )


def bwrap_source_tag_from_installer() -> str:
    """The bubblewrap release `scripts/install_bwrap.sh` builds, as its tag."""
    text = (ROOT / "scripts" / "install_bwrap.sh").read_text(encoding="utf-8")
    match = re.search(r'^BWRAP_VERSION="([0-9]+\.[0-9]+\.[0-9]+)"$', text, re.MULTILINE)
    if match is None:
        raise VerificationError(
            "scripts/install_bwrap.sh does not pin a bubblewrap release",
            code="palomar.tool_policy_invalid",
            owner="palomar",
            next_action="Do not change the repository; Palomar must repair its tool policy.",
        )
    return f"v{match.group(1)}"


def toolchain_tools(lean_prefix: Path) -> dict[str, Path]:
    """The bundled binaries a verification runs, or a refusal naming the missing ones."""
    tools = {name: lean_prefix / "bin" / name for name in TOOLCHAIN_TOOLS}
    missing = [
        name for name, path in tools.items()
        if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK)
    ]
    if missing:
        raise VerificationError(
            f"the selected Lean toolchain does not bundle: {', '.join(missing)}",
            code="palomar.toolchain_incomplete",
            owner="palomar",
            next_action=(
                "Do not change the repository. Palomar must add support for this Lean release."
            ),
        )
    return {name: path.resolve(strict=True) for name, path in tools.items()}


def tool_digests(tools: dict[str, Path], bwrap: Path) -> dict[str, str]:
    """The sha256 of every binary that judged the submission, by name."""
    return {**{name: sha256(path) for name, path in tools.items()}, "bwrap": sha256(bwrap)}


def protected_kernels(tools: dict[str, Path]) -> dict[str, list[str]]:
    """The external kernels the protected configuration registers, by name."""
    return {name: [str(tools[binary])] for name, binary in PROTECTED_KERNELS}


def _remaining_seconds() -> float | None:
    if _EXECUTION_DEADLINE is None:
        return None
    return _EXECUTION_DEADLINE - _MONOTONIC()


def con_ron_budget() -> int:
    """con-ron's first cap: its own limit, and never more than half of what is left.

    Whatever the first attempt does not use stays available to the retry, so
    a first attempt that runs out of time always leaves the retry at least
    as long.
    """
    remaining = _remaining_seconds()
    if remaining is None:
        return CON_RON_REPLAY_SECONDS
    return max(0, min(CON_RON_REPLAY_SECONDS, int((remaining - REPORT_RESERVE_SECONDS) // 2)))


def con_ron_retry_budget() -> int:
    """The retry's cap: half of what is left, so it scales with the execution profile.

    The other half stays for the advisory NanoDa and the report.
    """
    remaining = _remaining_seconds()
    if remaining is None:
        return EXECUTION_BUDGET_SECONDS // 2
    return max(0, int((remaining - REPORT_RESERVE_SECONDS) // 2))


def con_ron_retry_stack_kb() -> int:
    """Each retry worker's stack: 4 GiB, or less when the job's memory is small."""
    memory_share = effective_memory_bytes() // (2 * con_ron_jobs())
    return max(1, min(CON_RON_RETRY_STACK_BYTES, memory_share) // 1024)


def _replay_executable_paths(binary: Path, lean_prefix: Path) -> list[Path]:
    return sorted({binary.resolve(), lean_prefix, *(
        path.resolve() for path in (
            Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"),
            Path("/run/current-system/sw"), Path("/nix/store"),
        ) if path.exists()
    )})


def replay_checker(
    name: str, *, binary: Path, solution_export: Path, scratch: Path, lean_prefix: Path,
    environment: dict[str, str], tools: dict[Path, str], timeout: int, stack_kb: int | None = None,
) -> dict[str, Any]:
    """Replay the protected export with con-ron in its own sandbox.

    This process has no candidate sources, writable paths or nested namespace
    permission. Running out of time or memory is the checker's capacity
    failure (`declined`), never a verdict; a mandatory phase's resource
    failure must still leave verification inconclusive. `stack_kb` sets the
    worker threads' stack through LEAN_STACK_SIZE_KB; otherwise the checker's
    default applies.
    """
    from scripts.kernel_outcomes import checker_outcome

    scratch.mkdir(parents=True)
    argv = [str(binary), f"--jobs={con_ron_jobs()}", "--verified", str(solution_export)]
    try:
        remaining = _remaining_seconds()
        if remaining is not None:
            timeout = min(timeout, int(remaining) - REPORT_RESERVE_SECONDS)
        if timeout < 1:
            raise subprocess.TimeoutExpired(argv, timeout)
        replay_environment = {key: environment[key] for key in ("LANG", "LC_ALL") if key in environment}
        if stack_kb is not None:
            replay_environment["LEAN_STACK_SIZE_KB"] = str(stack_kb)
        proc = sandboxed_run(
            argv, cwd=scratch,
            environment=replay_environment,
            writable_directories=[], readable_paths=[solution_export.resolve(), *system_readable_paths()],
            executable_paths=_replay_executable_paths(binary, lean_prefix), tools=tools,
            timeout=timeout, check=False,
        )
        result = checker_outcome(name, proc.returncode, proc.stdout, proc.stderr)
    except (subprocess.TimeoutExpired, ResourceExhausted) as error:
        result = {"name": name, "status": "declined", "reason": "capacity",
                  "exit_code": None, "detail": str(error)[:2000]}
    result["argv"] = argv[:-1]
    result["budget_seconds"] = max(0, timeout)
    if stack_kb is not None:
        result["stack_kb"] = stack_kb
    return result


def replay_con_ron(**kwargs: Any) -> dict[str, Any]:
    return replay_checker("con-ron", **kwargs)


def second_kernel(
    *, checkers: dict[str, Path], solution_export: Path, scratch: Path, lean_prefix: Path,
    environment: dict[str, str], tools: dict[Path, str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """con-ron's verdict, retrying once with more stack and time when it could not decide.

    Returns the deciding attempt and every attempt made. A rejection is
    final. Only a non-verdict in CON_RON_RETRY_REASONS is retried, and no
    other checker ever decides in con-ron's place.
    """
    first = replay_checker(
        "con-ron", binary=checkers["con-ron"], solution_export=solution_export,
        scratch=scratch / "con-ron", lean_prefix=lean_prefix, environment=environment,
        tools=tools, timeout=con_ron_budget(),
    )
    first["attempt"] = 1
    if first["status"] != "declined" or first["reason"] not in CON_RON_RETRY_REASONS:
        return first, [first]
    retry = replay_checker(
        "con-ron", binary=checkers["con-ron"], solution_export=solution_export,
        scratch=scratch / "con-ron-retry", lean_prefix=lean_prefix, environment=environment,
        tools=tools, timeout=con_ron_retry_budget(), stack_kb=con_ron_retry_stack_kb(),
    )
    retry["attempt"] = 2
    return retry, [first, retry]


def replay_nanoda(
    *, binary: Path, solution_export: Path, scratch: Path, lean_prefix: Path,
    environment: dict[str, str], tools: dict[Path, str], permitted_axioms: list[str],
    timeout: int = NANODA_SECONDS,
) -> dict[str, Any]:
    """Run NanoDa, advisory, on the protected export under its own time and memory caps.

    The configuration is the one `lake comparator` wrote for NanoDa. Running
    out of time or memory, or a recognised NanoDa size limit or stack
    overflow, is reported as `failed`: NanoDa could not check the proof.
    """
    from scripts.kernel_outcomes import nanoda_outcome

    scratch.mkdir(parents=True)
    config = scratch / "nanoda.json"
    write_json(config, {
        "use_stdin": False,
        "export_file_path": str(solution_export.resolve()),
        "permitted_axioms": list(permitted_axioms),
        "unpermitted_axiom_hard_error": False,
        "num_threads": NANODA_THREADS,
        "nat_extension": True,
        "string_extension": True,
    })
    argv = [str(binary), str(config.resolve())]
    try:
        remaining = _remaining_seconds()
        if remaining is not None:
            timeout = min(timeout, int(remaining) - REPORT_RESERVE_SECONDS)
        if timeout < 60:
            result = {"name": "nanoda", "status": "skipped", "reason": "no-time-left",
                      "exit_code": None, "detail": ""}
        else:
            memory = effective_memory_bytes() * NANODA_MEMORY_PERCENT // 100
            proc = sandboxed_run(
                argv, cwd=scratch,
                environment={
                    "RUST_BACKTRACE": "0",
                    **{key: environment[key] for key in ("LANG", "LC_ALL") if key in environment},
                },
                writable_directories=[],
                readable_paths=[solution_export.resolve(), config.resolve(), *system_readable_paths()],
                executable_paths=_replay_executable_paths(binary, lean_prefix),
                tools={**tools, config.resolve(): sha256(config)},
                timeout=timeout, check=False,
                resource_properties=("MemoryHigh=infinity", f"MemoryMax={memory}"),
            )
            result = nanoda_outcome(proc.returncode, proc.stdout, proc.stderr)
    except (subprocess.TimeoutExpired, ResourceExhausted) as error:
        result = {"name": "nanoda", "status": "failed", "reason": "capacity",
                  "exit_code": None, "detail": str(error)[:2000]}
    result["argv"] = argv[:1]
    result["budget_seconds"] = max(0, timeout)
    return result


def strip_primitive_list_comments(text: str) -> str | None:
    """`text` with its Lean comments replaced by spaces, or None if it cannot be read.

    Comments are read in order as Lean lexes them: `--` runs to the end of
    the line, and `/-` opens a block comment that nests and closes at the
    matching `-/`. Stripping one kind before the other would misread
    `-- /-` or a nested block, and could drop a real entry or keep a
    commented-out one. Unlike `strip_lean_comments`, this refuses rather
    than reads text with a string literal, a doc comment (which Lean does
    not accept inside an array), or an unclosed block comment.
    """
    out: list[str] = []
    depth = 0
    index = 0
    while index < len(text):
        pair = text[index:index + 2]
        if depth:
            if pair == "/-":
                depth += 1
                index += 2
            elif pair == "-/":
                depth -= 1
                index += 2
                if not depth:
                    out.append(" ")
            else:
                index += 1
        elif pair == "/-":
            if text[index + 2:index + 3] in {"-", "!"}:
                return None
            depth = 1
            index += 2
        elif pair == "--":
            end = text.find("\n", index)
            index = len(text) if end < 0 else end
        elif text[index] == '"':
            return None
        else:
            out.append(text[index])
            index += 1
    return None if depth else "".join(out)


def primitive_targets(lean_prefix: Path) -> list[str]:
    """The kernel-builtin constants `lake comparator` exports beside the declarations.

    `compareAt` seeds its walk with them, and an export that lacks one fails a
    valid proof, so the list is read from the selected toolchain's own copy of
    `Lake/CLI/Check.lean` rather than duplicated here, where it would drift. A
    toolchain whose copy does not have the expected shape is refused.
    """
    source = lean_prefix / "src" / "lean" / "lake" / "Lake" / "CLI" / "Check.lean"
    refusal = VerificationError(
        "the selected Lean toolchain's lake comparator has an unrecognised export target list",
        code="palomar.toolchain_unrecognised",
        owner="palomar",
        next_action="Do not change the repository. Palomar must add support for this Lean release.",
    )
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as error:
        raise refusal from error
    match = re.search(
        r"^def primitiveTargets[^\n]*\n(?P<body>.*?)^def ", text, re.MULTILINE | re.DOTALL
    )
    if match is None:
        raise refusal
    # Strip comments (`-- ``Nat.zero,` is a commented-out entry, not an entry),
    # then accept exactly one literal array of quoted names and nothing else:
    # a list assembled any other way would be read only in part.
    body = strip_primitive_list_comments(match.group("body"))
    if body is None:
        raise refusal
    literal = re.fullmatch(r"\s*return\s*#\[(?P<items>[^\[\]]*)\]\s*", body)
    if literal is None:
        raise refusal
    names: list[str] = []
    for item in literal.group("items").split(","):
        item = item.strip()
        if not item:
            continue
        # Lean 4.37 deprecated `String.mk` and writes its entry as
        # `set_option linter.deprecated false in ``String.mk`. A linter option
        # only silences a warning and cannot change the name the quotation
        # resolves to, so exactly that wrapper, with a `linter.` option and a
        # Boolean value, is accepted around a single quoted name. Any other
        # option, or anything else before the name, is still refused.
        name = re.fullmatch(
            r"(?:set_option[ \t]+linter\.[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
            r"[ \t]+(?:true|false)[ \t]+in[ \t]+)?``([A-Za-z_][A-Za-z0-9_'.!?]*)",
            item,
        )
        # Lean 4.38 adds `ByteArray.getAsNat!`: `!` and `?` are identifier
        # characters, and the name must still be one leanexport can decode.
        if name is None or not valid_export_target_name(name.group(1)):
            raise refusal
        names.append(name.group(1))
    if not names or len(set(names)) != len(names):
        raise refusal
    return names


def comparator_export_targets(config: dict[str, Any], primitives: list[str]) -> list[str]:
    """The declarations both exports carry, in the order `compareIt` asks for them."""
    axioms = list(config["permitted_axioms"])
    builtin = ["Quot", "Quot.mk", "Quot.lift", "Quot.ind"] if "Quot.sound" in axioms else []
    return [
        *builtin,
        *config["theorem_names"],
        *axioms,
        *primitives,
        *config.get("definition_names", []),
    ]


def export_module(
    module: str,
    targets: list[str],
    *,
    output: Path,
    leanexport: Path,
    cwd: Path,
    environment: dict[str, str],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Export one module's declaration closure to a verifier-owned file.

    The exporter writes to its standard output, which the babysitter has opened
    outside the sandbox: nothing inside can reach the file, its size is not
    capped by the log capture, and a later phase cannot swap it.
    """
    if output.exists() or output.is_symlink():
        raise VerificationError(f"export path is not fresh: {output}")
    return sandboxed_run(
        [str(leanexport), module, "--", *targets],
        cwd=cwd,
        environment=environment,
        writable_directories=[],
        readable_paths=readable_paths,
        executable_paths=executable_paths,
        tools=tools,
        timeout=timeout,
        check=False,
        stdout_path=output,
    )


def export_failure(
    proc: subprocess.CompletedProcess[str], *, module: str, palomar_owned: bool,
    configured_targets: set[str],
) -> VerificationError:
    """Say what a failed export means.

    A missing declaration belongs to the submitter only when the exporter
    names one of the declarations in comparator.json. Exporting a dependency
    closure can also panic on an unrelated missing constant; a generic panic
    must not be described as a missing configured declaration.
    """
    excerpt = comparator_failure_excerpt(proc.stderr)
    missing = sorted(
        name for name in configured_targets
        if f"Constant {name} not found in environment." in proc.stderr
    )
    if missing:
        missing_name = missing[0]
        return VerificationError(
            f"comparator.json names {missing_name}, which {module} does not define",
            code="comparator.declaration_missing",
            detail=excerpt,
            next_action=(
                "Name in comparator.json only declarations the Challenge and Solution "
                "modules define, commit the correction, and make a new submission."
            ),
        )
    if palomar_owned:
        return VerificationError(
            f"exporting the Challenge that Palomar compiled failed (exit {proc.returncode})",
            code="palomar.challenge_export_failed",
            owner="palomar",
            detail=excerpt,
            next_action=RETRY_SAME_COMMIT,
            retryable=True,
        )
    return VerificationError(
        f"exporting the Solution failed (exit {proc.returncode})",
        code="solution.export_failed",
        detail=excerpt,
        next_action=(
            "Correct the failure quoted above, commit it, and make a new submission."
        ),
    )


def ill_typed_export(source: Path, theorem: str) -> bytes:
    """A copy of an export in which `theorem`'s proof is its own statement.

    The export is NDJSON: a name table, an expression table and one record per
    declaration referring into them. Replacing the theorem's `value` by its
    `type` keeps every record well-formed and makes the proof ill-typed, which
    is exactly what a kernel, and nothing before it, must refuse.
    """
    lines = source.read_bytes().split(b"\n")
    records = [json.loads(line) for line in lines if line.strip()]
    name_index = next(
        (
            record["in"]
            for record in records
            if "in" in record and record.get("str", {}).get("str") == theorem
        ),
        None,
    )
    if name_index is None:
        raise VerificationError(f"export does not name {theorem}")
    for position, record in enumerate(records):
        declaration = record.get("thm")
        if isinstance(declaration, dict) and declaration.get("name") == name_index:
            declaration["value"] = declaration["type"]
            records[position] = {"thm": declaration}
            break
    else:
        raise VerificationError(f"export carries no theorem record for {theorem}")
    return b"".join(json.dumps(record, separators=(",", ":")).encode() + b"\n" for record in records)


def verify_export(output: Path) -> None:
    """Require the file an export phase left behind to be one the exporter wrote."""
    if output.is_symlink() or not output.is_file():
        raise VerificationError(f"export produced no file: {output.name}")
    with output.open("rb") as handle:
        head = handle.readline(4096)
    if not head.startswith(b'{"meta":'):
        raise VerificationError(f"export does not start with the exporter's header: {output.name}")


def judge_exports(
    *,
    lake: Path,
    config: Path,
    challenge_export: Path,
    solution_export: Path,
    scratch: Path,
    bwrap: Path,
    lean_prefix: Path,
    environment: dict[str, str],
    tools: dict[Path, str],
    timeout: int,
) -> subprocess.CompletedProcess[str]:
    """Run `lake comparator` over two exports under the judge-only policy.

    Nothing of the candidate is bound in: the two exports, the protected
    configuration, the toolchain, the system directories and a fresh scratch
    directory for the comparator's own temporary files. The comparator nests
    its own bubblewrap around each kernel, so this is the one phase that keeps
    user namespaces, and `COMPARATOR_BWRAP` points it at the same bubblewrap
    build the outer sandbox uses.
    """
    project = scratch / "project"
    home = scratch / "home"
    temporary = scratch / "tmp"
    for directory in (project, home, temporary):
        directory.mkdir(parents=True)
    system_executables = [
        path.resolve()
        for path in (
            Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"),
            Path("/run/current-system/sw"), Path("/nix/store"),
        )
        if path.exists()
    ]
    # The comparator resolves `which`, `git`, `env` and the kernel paths on
    # PATH. It gets the toolchain and the bound system directories, not the
    # runner's PATH, so the judge sees the same search path everywhere.
    search_path = [str(lean_prefix / "bin")]
    for directory in (*(path / "bin" for path in system_executables), Path("/usr/bin"), Path("/bin")):
        if directory.is_dir() and str(directory) not in search_path:
            search_path.append(str(directory))
    env = {name: value for name, value in environment.items() if name in {"LANG", "LC_ALL"}}
    env.update(
        {
            "PATH": os.pathsep.join(search_path),
            "HOME": str(home.resolve()),
            "TMPDIR": str(temporary.resolve()),
            "LEAN_ABORT_ON_PANIC": "1",
            "COMPARATOR_BWRAP": str(bwrap),
        }
    )
    return sandboxed_run(
        [
            str(lake), "comparator", "--config", str(config),
            "--challenge-from-export", str(challenge_export),
            "--solution-from-export", str(solution_export),
        ],
        cwd=project,
        environment=env,
        writable_directories=[scratch.resolve()],
        readable_paths=sorted({
            config.resolve(), challenge_export.resolve(), solution_export.resolve(),
            *system_readable_paths(),
        }),
        executable_paths=sorted({lean_prefix, bwrap, *system_executables}),
        tools=tools,
        timeout=timeout,
        check=False,
        nested_sandbox=True,
    )


def comparator_preflight(
    work: Path,
    *,
    lean: Path,
    leanexport: Path,
    lake: Path,
    lean_prefix: Path,
    bwrap: Path,
    kernels: dict[str, list[str]],
    primitives: list[str],
    environment: dict[str, str],
    executable_paths: list[Path],
    tools: dict[Path, str],
    timeout: int,
    checkers: dict[str, Path] | None = None,
    nanoda_binary: Path | None = None,
) -> None:
    """Prove the judge pipeline on this runner before any candidate code runs.

    Three one-line modules compiled against Init alone are exported and judged
    exactly as the submission will be: a matching pair must pass, and a pair
    whose statements differ must be found against in the comparator's own
    words. A failure here is Palomar's or the runner's (a kernel binary that
    will not start, a nested sandbox the runner refuses, an export target list
    the toolchain no longer expects), never the submitter's.
    """
    root = work / "comparator-preflight"
    if root.exists() or root.is_symlink():
        raise VerificationError(f"comparator preflight path is not fresh: {root}")
    source = root / "src"
    library = root / "lib"
    exports = root / "exports"
    home = root / "home"
    temporary = root / "tmp"
    for directory in (source, library, exports, home, temporary):
        directory.mkdir(parents=True)
    modules = {
        "PalomarPreflightChallenge": "theorem palomar_preflight : True := trivial\n",
        "PalomarPreflightSolution": "theorem palomar_preflight : True := trivial\n",
        "PalomarPreflightWrong": "theorem palomar_preflight : True ∧ True := ⟨trivial, trivial⟩\n",
        "PalomarPreflightIllegalAxiom": (
            "axiom palomar_forbidden : True\n"
            "theorem palomar_preflight : True := palomar_forbidden\n"
        ),
    }
    config = {
        "challenge_module": "PalomarPreflightChallenge",
        "solution_module": "PalomarPreflightSolution",
        "theorem_names": ["palomar_preflight"],
        "definition_names": [],
        "permitted_axioms": sorted(STANDARD_AXIOMS),
        "external_kernels": kernels,
    }
    config_path = root / "comparator.json"
    write_json(config_path, config)
    targets = comparator_export_targets(config, primitives)
    env = environment.copy()
    env.update(
        {
            "HOME": str(home.resolve()),
            "TMPDIR": str(temporary.resolve()),
            "LEAN_PATH": os.pathsep.join([str(library.resolve()), str(lean_prefix / "lib" / "lean")]),
            "LEAN_ABORT_ON_PANIC": "1",
        }
    )
    readable_paths = sorted({root.resolve(), *system_readable_paths()})

    def failure(message: str, detail: str = "") -> VerificationError:
        return VerificationError(
            f"comparator preflight failed: {message}",
            code="palomar.comparator_preflight_failed",
            owner="palomar",
            detail=detail[-1_500:],
            next_action=RETRY_SAME_COMMIT,
            retryable=True,
        )

    try:
        for module, text in modules.items():
            (source / f"{module}.lean").write_text(text, encoding="utf-8")
            sandboxed_run(
                [str(lean), "-o", str(library / f"{module}.olean"), str(source / f"{module}.lean")],
                cwd=root,
                environment=env,
                writable_directories=[library.resolve(), home.resolve(), temporary.resolve()],
                readable_paths=readable_paths,
                executable_paths=executable_paths,
                tools=tools,
                timeout=timeout,
            )
            proc = export_module(
                module,
                targets,
                output=exports / f"{module}.export",
                leanexport=leanexport,
                cwd=root,
                environment=env,
                readable_paths=readable_paths,
                executable_paths=executable_paths,
                tools=tools,
                timeout=timeout,
            )
            if proc.returncode:
                raise failure(f"exporting {module} failed (exit {proc.returncode})", proc.stderr)
            verify_export(exports / f"{module}.export")
    except VerificationError as error:
        if error.code == "palomar.comparator_preflight_failed":
            raise
        raise failure(str(error), error.detail or "") from error

    # The mismatched pair is refused before any kernel runs. A copy of the
    # matching Solution export whose proof is replaced by its own statement
    # is well-formed and ill-typed: only the kernels can refuse it, and Lean's
    # must, in the words the verdict reader expects.
    tampered = exports / "PalomarPreflightIllTyped.export"
    tampered.write_bytes(
        ill_typed_export(exports / "PalomarPreflightSolution.export", "palomar_preflight")
    )
    for solution, expected in (
        ("PalomarPreflightSolution", 0),
        ("PalomarPreflightWrong", 1),
        ("PalomarPreflightIllTyped", 1),
        ("PalomarPreflightIllegalAxiom", 1),
    ):
        scratch = root / f"judge-{solution}"
        proc = judge_exports(
            lake=lake,
            config=config_path,
            challenge_export=exports / "PalomarPreflightChallenge.export",
            solution_export=exports / f"{solution}.export",
            scratch=scratch,
            bwrap=bwrap,
            lean_prefix=lean_prefix,
            environment=env,
            tools=tools,
            timeout=timeout,
        )
        log = (proc.stdout + "\n" + proc.stderr).strip()
        verdict = comparator_verdict(proc.returncode, log)
        if expected == 0 and (verdict is not None or "Your solution is okay!" not in log):
            raise failure("a matching export pair was not accepted", log)
        expected_rejection = (
            "comparator.illegal_axiom"
            if solution == "PalomarPreflightIllegalAxiom" else "comparator.rejected"
        )
        if expected == 1 and (verdict is None or verdict.code != expected_rejection):
            raise failure(f"{solution} was not found against", log)
        if solution == "PalomarPreflightWrong" and (
            "Challenge and solution theorem statement do not match" not in log
        ):
            raise failure("a mismatched export pair was not found against by comparison", log)
        if solution == "PalomarPreflightIllTyped" and (
            COMPARATOR_LEAN_KERNEL not in COMPARATOR_KERNEL_REJECTED_RE.findall(log)
        ):
            raise failure("an ill-typed proof was not refused by Lean's kernel", log)
    # con-ron, with its default and its retry stack, and the advisory NanoDa
    # must accept the positive control and reject the ill-typed negative
    # control. A broken or incompatible executable must never silently
    # decline, or fail on, every real submission.
    checkers = checkers or {"con-ron": lean_prefix / "bin" / "con-ron"}
    for solution, expected in (("PalomarPreflightSolution", "accepted"),
                               ("PalomarPreflightIllTyped", "rejected")):
        exported = exports / f"{solution}.export"
        control_tools = {**tools, exported.resolve(): sha256(exported)}
        for label, stack_kb in (("con-ron", None), ("con-ron-retry", con_ron_retry_stack_kb())):
            replay = replay_checker(
                "con-ron", binary=checkers["con-ron"], solution_export=exported,
                scratch=root / f"{label}-{solution}", lean_prefix=lean_prefix,
                environment=environment, tools=control_tools,
                timeout=min(timeout, CON_RON_REPLAY_SECONDS), stack_kb=stack_kb,
            )
            if replay["status"] != expected:
                raise failure(
                    f"{label} control expected {expected}, got {replay['status']}", replay["detail"]
                )
        advisory = replay_nanoda(
            binary=nanoda_binary or lean_prefix / "bin" / "nanoda_bin", solution_export=exported,
            scratch=root / f"nanoda-{solution}", lean_prefix=lean_prefix,
            environment=environment, tools=control_tools,
            permitted_axioms=sorted(STANDARD_AXIOMS), timeout=min(timeout, NANODA_SECONDS),
        )
        if advisory["status"] != expected:
            raise failure(f"nanoda control expected {expected}, got {advisory['status']}", advisory["detail"])


def protected_lean_path(
    canonical_olean: Path,
    trusted_lean_paths: list[Path],
    candidate_lean_path: str,
    *,
    protected_root: Path | None = None,
) -> str:
    """Resolve protected statement imports before any candidate build output."""
    candidate_paths = [Path(value) for value in candidate_lean_path.split(os.pathsep) if value]
    ordered = [protected_root or canonical_olean.parent, *trusted_lean_paths, *candidate_paths]
    return os.pathsep.join(str(path) for path in dict.fromkeys(ordered))


def canonical_challenge_artifacts(olean: Path, *, module_system: bool) -> tuple[Path, ...]:
    """Every file the trusted Challenge compilation is expected to publish.

    A module-system source compiles to a public module plus private, server and
    IR sidecars, and importing it fails unless all four travel together. A
    pre-module-system source compiles to the single module. Deriving the set
    from the source rather than from whatever the sandbox happens to contain
    keeps hostile elaboration from adding a file to the protected directory.
    """
    if not module_system:
        return (olean,)
    return (
        olean,
        olean.parent / f"{olean.name}.private",
        olean.parent / f"{olean.name}.server",
        olean.parent / f"{olean.stem}.ir",
    )


def compile_canonical_challenge(
    work: Path,
    source: Path,
    *,
    checkout: Path,
    challenge_source: Path | None = None,
    challenge_module: str = "Challenge",
    published_module: str | None = None,
    lean: Path,
    lean_prefix: Path,
    allowlist: dict[str, tuple[str, str]],
    environment: dict[str, str],
    readable_paths: list[Path],
    executable_paths: list[Path],
    tools: dict[Path, str],
) -> tuple[Path, list[Path], list[Path]]:
    """Compile Challenge directly against frozen trusted dependencies.

    Candidate Lake configuration never participates in this compilation. The
    resulting module is published under a verifier-owned alias and prepended to
    Comparator's LEAN_PATH so its Challenge export cannot be replaced by
    candidate build output or capture a sibling module namespace.
    """
    output_dir = work / "canonical-challenge"
    scratch = work / "canonical-challenge-scratch"
    for directory in (output_dir, scratch):
        if directory.exists() or directory.is_symlink():
            raise VerificationError(f"canonical Challenge path is not fresh: {directory}")
    scratch.mkdir()
    home = scratch / "home"
    temporary = scratch / "tmp"
    home.mkdir()
    temporary.mkdir()
    challenge_source = challenge_source or (source / "Challenge.lean")

    packages_by_name = {package["name"]: package for package in manifest_packages(source)}
    trusted_names = sorted(
        allowlist,
        key=lambda name: (allowlist[name][1] != "high", name.lower()),
    )
    trusted_packages = {
        name: package_checkout(source, packages_by_name[name], checkout=checkout)
        for name in trusted_names
    }
    lean_paths: list[Path] = []
    core_path = lean_prefix / "lib" / "lean"
    if core_path.is_dir():
        lean_paths.append(core_path.resolve())
    for package_dir in trusted_packages.values():
        path = package_dir / ".lake" / "build" / "lib" / "lean"
        if path.is_dir():
            lean_paths.append(path.resolve())
    lean_paths = list(dict.fromkeys(lean_paths))
    canonical_readable_paths = list(readable_paths)
    challenge_root = challenge_source.resolve()
    for _segment in module_source_suffix(challenge_module).parts:
        challenge_root = challenge_root.parent
    source_paths = [
        source.resolve(),
        challenge_root,
        *trusted_packages.values(),
    ]
    lake_source = lean_prefix / "src" / "lean" / "lake"
    if lake_source.is_dir():
        source_paths.append(lake_source.resolve())

    canonical_env = environment.copy()
    canonical_env.update(
        {
            "HOME": str(home.resolve()),
            "TMPDIR": str(temporary.resolve()),
            "LEAN_PATH": os.pathsep.join(str(path) for path in dict.fromkeys(lean_paths)),
            "LEAN_SRC_PATH": os.pathsep.join(str(path) for path in sorted(set(source_paths))),
        }
    )
    module_suffix = module_source_suffix(
        published_module or challenge_module
    ).with_suffix(".olean")
    compiled_olean = scratch.joinpath(*module_suffix.parts)
    compiled_olean.parent.mkdir(parents=True, exist_ok=True)
    sandboxed_run(
        [str(lean), "-o", str(compiled_olean), str(challenge_source)],
        cwd=source,
        environment=canonical_env,
        writable_directories=[scratch.resolve()],
        readable_paths=canonical_readable_paths,
        executable_paths=executable_paths,
        tools=tools,
        timeout=EXECUTION_BUDGET_SECONDS,
    )
    if compiled_olean.is_symlink() or not compiled_olean.is_file():
        raise VerificationError("trusted Challenge compilation produced no module")
    module_system = lean_header(
        source,
        lean_source=challenge_source,
        lean=lean,
        environment=canonical_env,
        writable_directories=[scratch.resolve()],
        readable_paths=canonical_readable_paths,
        executable_paths=executable_paths,
        tools=tools,
    ).is_module
    compiled_artifacts = canonical_challenge_artifacts(
        compiled_olean, module_system=module_system
    )
    for artifact in compiled_artifacts:
        if artifact.is_symlink() or not artifact.is_file():
            raise VerificationError(
                f"trusted Challenge compilation did not publish {artifact.name}"
            )
    # A source that Lean treats as a module but the header check does not would
    # otherwise lose its sidecars silently, and a source that is not a module
    # has no business carrying them.
    surplus = [
        artifact
        for artifact in canonical_challenge_artifacts(compiled_olean, module_system=True)
        if artifact not in compiled_artifacts and (artifact.exists() or artifact.is_symlink())
    ]
    if surplus:
        raise VerificationError(
            "trusted Challenge compilation published unexpected module artifacts: "
            + ", ".join(sorted(artifact.name for artifact in surplus))
        )
    compiled_artifacts = tuple(artifact.resolve() for artifact in compiled_artifacts)
    compiled_olean = compiled_olean.resolve()
    for artifact in compiled_artifacts:
        tools[artifact] = sha256(artifact)
    dependencies = lean_source_dependencies(
        source,
        challenge_source=challenge_source,
        lean=lean,
        environment=canonical_env,
        writable_directories=[scratch.resolve()],
        readable_paths=canonical_readable_paths,
        executable_paths=executable_paths,
        tools=tools,
    )
    # Challenge elaboration is hostile and may write other files in `scratch`.
    # Only the single snapshotted module crosses into the protected search path,
    # which is created by the verifier after all hostile canonical-build passes.
    output_dir.mkdir()
    canonical_olean = output_dir.joinpath(*module_suffix.parts)
    canonical_olean.parent.mkdir(parents=True, exist_ok=True)
    canonical_artifacts = canonical_challenge_artifacts(
        canonical_olean, module_system=module_system
    )
    for compiled, canonical in zip(compiled_artifacts, canonical_artifacts, strict=True):
        shutil.copyfile(compiled, canonical)
        if canonical.is_symlink() or not canonical.is_file():
            raise VerificationError(f"protected Challenge artifact {canonical.name} is not a regular file")
    protected_files = {
        path.resolve()
        for path in output_dir.rglob("*")
        if path.is_file() or path.is_symlink()
    }
    if protected_files != {artifact.resolve() for artifact in canonical_artifacts}:
        raise VerificationError("protected Challenge directory contains unexpected files")
    canonical_olean = canonical_olean.resolve()
    for artifact in canonical_artifacts:
        tools[artifact.resolve()] = sha256(artifact)
    return canonical_olean, dependencies, lean_paths


def record_resource_exhaustion(
    report: dict[str, Any], error: subprocess.TimeoutExpired | ResourceExhausted
) -> None:
    """Record a resource failure, offering a larger runner only for the submission's own work."""
    if isinstance(error, subprocess.TimeoutExpired):
        bounded: VerificationError = ResourceExhausted(
            "verification timed out outside the supervised workload; "
            "report the workflow URL so Palomar can inspect it",
        )
    else:
        bounded = error
    if report.get("last_active_stage") in TRUSTED_DEPENDENCY_STAGES:
        # Palomar's own dependency stages ran out, not the submission's build: a
        # larger runner is not the remedy, and the submitter cannot act on it.
        bounded = VerificationError(
            f"{bounded} while Palomar prepared trusted dependency outputs "
            f"(stage {report['last_active_stage']})",
            code="palomar.trusted_dependency_resource_exhausted",
            owner="palomar",
            next_action=(
                "Do not change the repository, and do not ask for a larger runner: "
                "Palomar ran out of resources preparing the allowlisted dependencies "
                "the project imports, which Palomar must fix. Report the workflow URL."
            ),
            retryable=True,
        )
    elif isinstance(bounded, ResourceExhausted) and bounded.kind in {"oom", "timeout"}:
        # Only trusted cgroup telemetry or a supervisor deadline may
        # authorize a larger runner. Candidate output is never a signal.
        report["resource_failure"] = {"kind": bounded.kind}
    report["errors"].append(str(bounded))
    report_diagnostic(report, bounded, stage="resource-exhausted")


def execute(args: argparse.Namespace) -> int:
    global _EXECUTION_DEADLINE, _RESOURCE_DISK_PATH, _RESOURCE_METRICS_PATH, _RESOURCE_PHASE

    output = Path(args.output).resolve()
    work = Path(args.work_dir).resolve()
    report = json.loads(output.read_text(encoding="utf-8"))
    if report.get("status") != "pending":
        return 0
    previous_deadline = _EXECUTION_DEADLINE
    previous_phase = _RESOURCE_PHASE
    previous_metrics_path = _RESOURCE_METRICS_PATH
    previous_disk_path = _RESOURCE_DISK_PATH
    checkout = work / "source"
    raw_project_path = report.get("source", {}).get("project_path")
    project_relative = (
        normalized_repository_path(raw_project_path, "Mechanical project path")
        if isinstance(raw_project_path, str) and raw_project_path
        else None
    )
    source = (
        resolve_repository_path(
            checkout, project_relative, "Mechanical project path", kind="directory"
        )
        if project_relative is not None
        else checkout.resolve()
    )
    metrics_path = work / "resource-metrics.jsonl"
    report.update(
        {
            # Schema 2: the record of what judged the submission is the Lean
            # toolchain's commit, the digests of the binaries it bundles, the
            # kernels the protected configuration named, and the bubblewrap
            # release, instead of four separately pinned tool commits.
            "schema_version": 2,
            "status": "error",
            "stage": "setup",
            "phase": "verification",
            "bwrap_source_tag": args.bwrap_source_tag,
            "workflow_url": args.workflow_url,
        }
    )
    tools: dict[Path, str] = {}

    def guarded_write() -> None:
        global _RESOURCE_PHASE
        _RESOURCE_PHASE = str(report.get("stage") or "verification")
        report.update(resource_metrics(metrics_path))
        if tools:
            try:
                verify_tool_snapshot(tools)
            except VerificationError as error:
                report["status"] = "error"
                message = str(error)
                if message not in report["errors"]:
                    report["errors"].append(message)
                report_diagnostic(report, error, owner="palomar")
        write_json(output, report)

    try:
        if checkout.is_symlink() or not checkout.is_dir():
            raise VerificationError("verifier-owned source checkout is not a real directory")
        git_metadata = checkout / ".git"
        if git_metadata.is_symlink() or not git_metadata.is_dir():
            raise VerificationError(
                "verifier-owned source checkout has no real Git metadata directory"
            )
        if metrics_path.is_symlink() or (metrics_path.exists() and not metrics_path.is_file()):
            raise VerificationError("resource metrics path is not a regular file")
        metrics_path.unlink(missing_ok=True)
        _RESOURCE_METRICS_PATH = metrics_path
        _RESOURCE_DISK_PATH = checkout
        install_execution_deadline(
            os.environ.get("PALOMAR_JOB_STARTED_AT"),
            getattr(args, "execution_budget_seconds", EXECUTION_BUDGET_SECONDS),
        )
        report["stage"] = "source-requirements"
        source_evidence, source_issues = inspect_lean_sources(checkout)
        report.setdefault("source_requirements", {}).update(source_evidence)
        if source_issues:
            raise source_issues[0]
        bwrap = configure_bwrap(Path(args.bwrap))
        if not BWRAP_SOURCE_TAG_RE.fullmatch(args.bwrap_source_tag):
            raise VerificationError("bubblewrap source tag must be a release tag")
        if args.bwrap_source_tag != bwrap_source_tag_from_installer():
            raise VerificationError(
                "bubblewrap source tag does not match the release scripts/install_bwrap.sh builds",
                code="palomar.tool_policy_invalid",
                owner="palomar",
            )
        metrics_wrapper = (ROOT / "scripts" / "measure_resources.py").resolve()
        babysitter = (ROOT / "scripts" / "supervise_cgroup.py").resolve()
        delegate = (ROOT / "scripts" / "cgroup_delegate.py").resolve()
        verifier = Path(__file__).resolve()
        for tool in (bwrap, metrics_wrapper, babysitter, delegate, verifier):
            if not tool.is_file():
                raise VerificationError(f"missing verifier tool: {tool}")
        env = strip_trusted_lake_cache_environment(os.environ.copy())
        env.pop("LAKE_PKG_URL_MAP", None)
        env.pop("LEAN_STACK_SIZE_KB", None)
        env.pop("LEAN_NUM_THREADS", None)
        env.update(
            {
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "LEAN_ABORT_ON_PANIC": "1",
            }
        )
        lean_command = shutil.which("lean", path=env["PATH"])
        if not lean_command:
            raise VerificationError("trusted Lean executable is unavailable")
        lean_prefix = Path(
            run([lean_command, "--print-prefix"], cwd=source, env=env).stdout.strip()
        ).resolve()
        if not lean_prefix.is_dir():
            raise VerificationError("trusted Lean prefix is unavailable")
        env["PATH"] = f"{lean_prefix / 'bin'}:{env['PATH']}"
        lake_command = shutil.which("lake", path=env["PATH"])
        printenv_command = shutil.which("printenv", path=env["PATH"])
        touch_command = shutil.which("touch", path=env["PATH"])
        if not lake_command or not printenv_command or not touch_command:
            raise VerificationError("trusted Lake environment tools are unavailable")
        lake = Path(lake_command).resolve(strict=True)
        printenv = Path(printenv_command).absolute()
        lean = (lean_prefix / "bin" / "lean").resolve(strict=True)
        python = Path(sys.executable).resolve(strict=True)
        touch = Path(touch_command).absolute()
        try:
            lake.relative_to(lean_prefix)
        except ValueError as error:
            raise VerificationError("Lake executable is outside the selected Lean toolchain") from error
        bundled = toolchain_tools(lean_prefix)
        if bundled["lean"] != lean or bundled["lake"] != lake:
            raise VerificationError("the Lean and Lake on PATH are not the selected toolchain's")
        from scripts.checker_updates import bundled_checkers, materialize_checkers

        checkers, provenance = materialize_checkers(
            report["lean_toolchain"],
            {**bundled_checkers(lean_prefix), "con-ron": bundled["con-ron"]},
            work / "trusted-checker-update",
        )
        bundled["con-ron"] = checkers["con-ron"]
        report["con_ron_checker"] = provenance["con-ron"]
        leanexport = bundled["leanexport"]
        # Lean's kernel judges inside `lake comparator`. The second kernel
        # (con-ron, retried once when it cannot decide) and the advisory
        # NanoDa replay the same protected export afterwards.
        kernels = protected_kernels(bundled)
        primitives = primitive_targets(lean_prefix)
        report["tool_digests"] = tool_digests(bundled, bwrap)
        report["kernels"] = []

        report["stage"] = "candidate-setup"
        guarded_write()
        if ensure_lake_manifest(source, checkout):
            report["warnings"].append(
                "Generated a trusted Lake manifest from contained path-dependency manifests"
            )
        writable_directories = materialize_packages(source, checkout=checkout, base_env=env)
        sandbox_home = source / ".lake" / "config" / "home"
        sandbox_tmp = source / ".lake" / "config" / "tmp"
        sandbox_home.mkdir()
        sandbox_tmp.mkdir()
        env["HOME"] = str(sandbox_home.resolve())
        env["TMPDIR"] = str(sandbox_tmp.resolve())

        python_prefix = Path(sys.executable).resolve().parent.parent
        executable_paths = [
            lean_prefix,
            python_prefix,
            metrics_wrapper,
            lake,
            lean,
            python,
            printenv,
            touch,
        ]
        for system_path in (
            Path("/usr"),
            Path("/bin"),
            Path("/lib"),
            Path("/lib64"),
            Path("/run/current-system/sw"),
            Path("/nix/store"),
        ):
            if system_path.exists():
                executable_paths.append(system_path.resolve())
        executable_paths = sorted(set(executable_paths))
        comparator_path = resolve_repository_path(
            checkout,
            normalized_repository_path(
                str(report.get("comparator", {}).get("path") or ""),
                "Mechanical Comparator configuration path",
            ),
            "Mechanical Comparator configuration path",
            kind="file",
        )
        lakefile_path = resolve_repository_path(
            checkout,
            normalized_repository_path(
                str(report.get("lakefile", {}).get("path") or ""),
                "Mechanical Lakefile path",
            ),
            "Mechanical Lakefile path",
            kind="file",
        )
        comparator_config = protected_comparator_config(
            comparator_path, work / "protected-comparator.json", kernels=kernels
        )
        protected_config = validate_protected_comparator_config(comparator_config, kernels=kernels)
        protected_challenge = protected_config["challenge_module"]
        env["PALOMAR_PROTECTED_CHALLENGE_MODULE"] = protected_challenge
        # The configuration the judge consumes travels with the report, which
        # the evidence bundle archives: the file's exact text, so the record's
        # digest is checked against the bytes and not a description of them.
        report["protected_config_sha256"] = sha256(comparator_config)
        report["protected_config"] = comparator_config.read_text(encoding="utf-8")
        report["stage"] = "setup"
        guarded_write()
        readable_paths = sorted(
            {checkout.resolve(), comparator_config, *system_readable_paths()}
        )
        require_protected_paths(
            [
                output,
                comparator_config,
                *bundled.values(),
                bwrap,
                metrics_wrapper,
                verifier,
                python,
                printenv,
                touch,
                lean_prefix,
            ],
            writable_directories,
        )
        tools = tool_snapshot(
            [
                *bundled.values(),
                comparator_config,
                bwrap,
                metrics_wrapper,
                babysitter,
                delegate,
                verifier,
                python,
                printenv,
                touch,
            ]
        )
        report["stage"] = "confinement-initial"
        guarded_write()
        # `--best-effort` is accepted only after the composed outer boundary
        # proves that its positive and negative controls work on this runner.
        # No candidate-controlled Lean or Lake code executes before this probe.
        verify_sandbox_confinement(
            work / "initial-write-denial-probe",
            work / "initial-read-denial-probe",
            positive_read=lakefile_path,
            python=python,
            touch=touch,
            cwd=source,
            environment=env,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
        )
        report["stage"] = "source-requirements"
        guarded_write()
        candidate_imports = confirm_source_modules(
            checkout, source=source, lean=lean, environment=env,
            writable_directories=writable_directories, readable_paths=readable_paths,
            executable_paths=executable_paths, tools=tools,
        )
        report["source_requirements"]["header_parser"] = "lean --deps-json"
        report["stage"] = "comparator-preflight"
        guarded_write()
        comparator_preflight(
            work,
            lean=lean,
            leanexport=leanexport,
            lake=lake,
            lean_prefix=lean_prefix,
            bwrap=bwrap,
            kernels=kernels,
            checkers=checkers,
            nanoda_binary=bundled["nanoda_bin"],
            primitives=primitives,
            environment=env,
            executable_paths=executable_paths,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        report["stage"] = "module-resolution"
        guarded_write()
        candidate_source_path = lake_environment_value(
            "LEAN_SRC_PATH",
            source=source,
            lake=lake,
            printenv=printenv,
            environment=env,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            allowed_roots=[checkout, lean_prefix],
        )
        challenge_source = resolve_module_source(
            report["comparator"]["challenge_module"],
            project=source,
            lean_source_path=candidate_source_path,
        )
        solution_source = resolve_module_source(
            report["comparator"]["solution_module"],
            project=source,
            lean_source_path=candidate_source_path,
        )
        challenge_bytes = challenge_source.stat().st_size
        if challenge_bytes > MAX_CHALLENGE_BYTES:
            raise VerificationError("configured Challenge source exceeds the 100 KiB hard cap")
        challenge_text = challenge_source.read_text(encoding="utf-8")
        challenge_lines = len(challenge_text.splitlines())
        if challenge_lines > MAX_CHALLENGE_LINES:
            raise VerificationError("configured Challenge source exceeds the 1,000-line hard cap")
        if challenge_bytes > 32 * 1024 or challenge_lines > 300:
            report["warnings"].append(
                "configured Challenge source exceeds the preferred 32 KiB / 300-line review surface"
            )
        challenge_header = lean_header(
            source,
            lean_source=challenge_source,
            lean=lean,
            environment=env,
            writable_directories=writable_directories,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
        )
        report["challenge"].update(
            {
                "path": repository_relative_path(checkout, challenge_source),
                "bytes": challenge_bytes,
                "lines": challenge_lines,
                "direct_imports": list(challenge_header.imports),
                "sha256": sha256(challenge_source),
            }
        )
        report["solution"].update(
            {
                "path": repository_relative_path(checkout, solution_source),
                "sha256": sha256(solution_source),
            }
        )
        report["stage"] = "dependency-provenance"
        guarded_write()
        packages = manifest_packages(source)
        for role in ("challenge", "solution"):
            module = report["comparator"][f"{role}_module"]
            shadow = shadowing_dependency(module, packages, source=source, checkout=checkout)
            if shadow is not None:
                raise module_root_shadowed(module, shadow, role=role)
        reject_lake_module_paths(report)
        allowlist = package_allowlist(
            source, packages, checkout=checkout, base_env=env
        )
        report["mathlib_toolchain"] = check_mathlib_toolchain(
            source, packages, checkout=checkout,
            project_toolchain=report["lean_toolchain"],
            project_toolchain_path=report["lean_toolchain_path"],
        )
        reject_untrusted_package_artifacts(
            source, packages, allowlist, checkout=checkout
        )
        report["stage"] = "trusted-cache"
        guarded_write()
        report["mathlib_cache"] = get_mathlib_cache(
            source,
            checkout=checkout,
            base_env=env,
            allowlist=allowlist,
            lake=lake,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
        )
        report["stage"] = "trusted-roots"
        guarded_write()
        # Header parsing never needs the frozen trusted outputs to be writable.
        frozen = {
            directory
            for name in allowlist
            for directory in package_lake_directories(source, name, checkout=checkout)
        }
        dependency_imports = untrusted_package_imports(
            source, packages, allowlist, checkout=checkout, lean=lean, environment=env,
            writable_directories=[
                directory for directory in writable_directories if directory not in frozen
            ],
            readable_paths=readable_paths, executable_paths=executable_paths, tools=tools,
        )
        required_imports = (
            None if dependency_imports is None else candidate_imports | dependency_imports
        )
        report["trusted_root_caches"] = build_allowlisted_roots(
            source,
            checkout=checkout,
            packages=packages,
            allowlist=allowlist,
            base_env=env,
            lake=lake,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            required_imports=required_imports,
        )

        trusted_names = set(allowlist)
        trusted_directories = set(
            trusted_lake_directories(source, trusted_names, checkout=checkout)
        )
        trusted_build_directories = {
            package_lake_directories(source, name, checkout=checkout)[0]
            for name in trusted_names
        }
        candidate_writable = [
            directory for directory in writable_directories if directory not in trusted_directories
        ]
        executable_paths = sorted({*executable_paths, *trusted_build_directories})
        report["stage"] = "canonical-challenge"
        guarded_write()
        canonical_olean, dependency_sources, trusted_lean_paths = compile_canonical_challenge(
            work,
            source,
            checkout=checkout,
            challenge_source=challenge_source,
            challenge_module=report["comparator"]["challenge_module"],
            published_module=protected_challenge,
            lean=lean,
            lean_prefix=lean_prefix,
            allowlist=allowlist,
            environment=env,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
        )
        canonical_root = (work / "canonical-challenge").resolve()
        readable_paths = sorted({*readable_paths, canonical_root})
        # The whole protected directory, so every module-system sidecar beside
        # the Challenge olean is covered, not just the olean itself.
        require_protected_paths([canonical_root, canonical_olean], candidate_writable)
        report["stage"] = "challenge-provenance"
        guarded_write()
        audit = audit_challenge_sources(
            source,
            checkout=checkout,
            dependency_sources=dependency_sources,
            lean_prefix=lean_prefix,
            allowlist=allowlist,
            writable_directories=candidate_writable,
        )
        report["project_dependencies"] = recorded_project_dependencies(
            source, checkout, packages
        )
        report["challenge"].update(
            {
                "transitive_source_count": audit["source_count"],
                "dependencies": audit["dependencies"],
                "trust_level": audit["trust_level"],
                "untrusted_sources": audit["untrusted_sources"],
                "canonical_olean_sha256": sha256(canonical_olean),
            }
        )
        if audit["untrusted_sources"]:
            report["status"] = "fail"
            report["stage"] = "challenge-provenance"
            error = VerificationError(
                "configured Challenge transitively imports sources outside the allowlist",
                code="challenge.untrusted_imports",
                next_action=(
                    "Remove the untrusted Challenge imports or move the trusted statement into "
                    "the submitted project, then make a new submission."
                ),
            )
            report["errors"].append(str(error))
            report_diagnostic(report, error)
            report["checked_at"] = now()
            guarded_write()
            return 0

        report["stage"] = "confinement-final"
        guarded_write()
        verify_sandbox_confinement(
            work / "write-denial-probe",
            work / "read-denial-probe",
            positive_read=challenge_source,
            python=python,
            touch=touch,
            cwd=source,
            environment=env,
            writable_directories=candidate_writable,
            protected_write_directories=sorted(trusted_build_directories),
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
        )

        report["stage"] = "candidate-configuration"
        guarded_write()
        env["LEAN_PATH"] = lake_environment_value(
            "LEAN_PATH",
            source=source,
            lake=lake,
            printenv=printenv,
            environment=env,
            writable_directories=candidate_writable,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            allowed_roots=[checkout, lean_prefix],
        )
        env["LEAN_SRC_PATH"] = lake_environment_value(
            "LEAN_SRC_PATH",
            source=source,
            lake=lake,
            printenv=printenv,
            environment=env,
            writable_directories=candidate_writable,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            allowed_roots=[checkout, lean_prefix],
        )
        env["LEAN_PATH"] = protected_lean_path(
            canonical_olean,
            trusted_lean_paths,
            env["LEAN_PATH"],
            protected_root=canonical_root,
        )
        def stop(error: VerificationError, stage: str) -> int:
            report["status"] = "error" if error.owner != "submitter" else "fail"
            report["errors"].append(str(error))
            report_diagnostic(
                report, error, stage=stage,
                owner=error.owner if error.code == "comparator.declaration_missing" else None,
            )
            report["stage"] = stage
            guarded_write()
            return 0

        # Both exports go to a verifier-owned directory that no candidate
        # phase can write to, and are snapshotted so the judge reads exactly
        # what the exporter wrote. The Challenge export comes from the
        # canonical module, first on the protected search path, so the
        # candidate's own Challenge build output never supplies the statement.
        exports = work / "exports"
        exports.mkdir()
        require_protected_paths([exports], candidate_writable)
        targets = comparator_export_targets(protected_config, primitives)
        configured_targets = set(protected_config["theorem_names"]) | set(
            protected_config.get("definition_names", [])
        )
        report["stage"] = "challenge-export"
        guarded_write()
        challenge_export = exports / "challenge.export"
        proc = export_module(
            protected_challenge,
            targets,
            output=challenge_export,
            leanexport=leanexport,
            cwd=source,
            environment=env,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        if proc.returncode:
            return stop(
                export_failure(
                    proc, module="the Challenge", palomar_owned=True,
                    configured_targets=configured_targets,
                ),
                "challenge-export",
            )
        verify_export(challenge_export)
        tools[challenge_export.resolve()] = sha256(challenge_export)

        # The candidate's Lake build, under the candidate policy. This is
        # where the submitted code runs.
        report["stage"] = "solution-build"
        guarded_write()
        # Only this build starts Lean behind the start-time memory wait; see
        # docs/lean-start-wait.md. It delays compiler starts and changes nothing else.
        start_wait = prepare_lean_start_wait(
            work / "lean-start-wait",
            lean_prefix=lean_prefix,
            lean=lean,
            python=python,
            memory_high_bytes=phase_memory_high_bytes(),
        )
        require_protected_paths([start_wait.wrapper, start_wait.config], candidate_writable)
        tools.update(tool_snapshot([start_wait.wrapper, start_wait.config]))
        solution_env = solution_build_environment(env)
        try:
            proc = sandboxed_run(
                [str(lake), "build", report["comparator"]["solution_module"]],
                cwd=source,
                environment=solution_env,
                writable_directories=candidate_writable,
                readable_paths=readable_paths,
                executable_paths=executable_paths,
                tools=tools,
                timeout=EXECUTION_BUDGET_SECONDS,
                check=False,
                lean_start_wait=start_wait,
            )
        finally:
            if note := lean_start_wait_summary(start_wait.log):
                print(note, flush=True)
        build_error = solution_build_failure(report, proc)
        if build_error is not None:
            return stop(build_error, "solution-build")

        report["stage"] = "solution-export"
        guarded_write()
        solution_export = exports / "solution.export"
        proc = export_module(
            report["comparator"]["solution_module"],
            targets,
            output=solution_export,
            leanexport=leanexport,
            cwd=source,
            environment=env,
            readable_paths=readable_paths,
            executable_paths=executable_paths,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        if proc.returncode:
            return stop(
                export_failure(
                    proc, module="the Solution", palomar_owned=False,
                    configured_targets=configured_targets,
                ),
                "solution-export",
            )
        verify_export(solution_export)
        tools[solution_export.resolve()] = sha256(solution_export)

        report["stage"] = "comparator"
        guarded_write()
        proc = judge_exports(
            lake=lake,
            config=comparator_config,
            challenge_export=challenge_export,
            solution_export=solution_export,
            scratch=work / "judge",
            bwrap=bwrap,
            lean_prefix=lean_prefix,
            environment=env,
            tools=tools,
            timeout=EXECUTION_BUDGET_SECONDS,
        )
        log = (proc.stdout + "\n" + proc.stderr).strip()
        report["comparator_log_tail"] = log[-20000:]
        verdict = comparator_verdict(proc.returncode, log)
        if verdict is not None:
            return stop(verdict, "comparator")

        accepted = [{"name": name, "argv": argv} for name, argv in kernels.items()]
        report["stage"] = "second-kernel"
        guarded_write()
        decided, attempts = second_kernel(
            checkers=checkers, solution_export=solution_export,
            scratch=work / "second-kernel", lean_prefix=lean_prefix,
            environment=env, tools=tools,
        )
        report["kernel_attempts"] = attempts
        first = attempts[0]
        if len(attempts) > 1 and decided["status"] in {"accepted", "rejected"}:
            warning = (
                f"con-ron could not decide on its first attempt ({first['status']}: {first['reason']}); "
                f"its retry with a {decided['stack_kb'] // 1024} MiB worker stack and a "
                f"{decided['budget_seconds']} s limit {decided['status']} the proof."
            )
            report["warnings"].append(warning)
            print(f"::warning::{warning} Bounded checker evidence is in kernel_attempts.", flush=True)
        if decided["status"] == "rejected":
            return stop(VerificationError(
                f"{decided['name']} rejected the proof that Lean's kernel accepted",
                code="palomar.kernel_disagreement", owner="palomar", detail=decided["detail"],
                next_action=(
                    "Do not change the repository. Palomar must examine the checker evidence; "
                    "retrying the same commit gives the same result."
                ),
                retryable=False,
            ), "second-kernel")
        if decided["status"] != "accepted":
            summary = (
                f"con-ron could not decide the proof (first attempt: {first['reason']}; "
                f"retry with a {decided['stack_kb'] // 1024} MiB worker stack and a "
                f"{decided['budget_seconds']} s limit: {decided['reason']})"
                if len(attempts) > 1 else
                f"con-ron could not decide the proof ({first['status']}: {first['reason']}); "
                "more stack or time would not change this, so it was not retried"
            )
            return stop(VerificationError(
                summary,
                code="palomar.second_kernel_inconclusive", owner="palomar", detail=decided["detail"],
                next_action=(
                    "Do not change the repository. Palomar must examine the checker evidence; "
                    "a maintainer may retry by hand."
                ),
                retryable=False,
            ), "second-kernel")
        accepted.append({"name": decided["name"], "argv": decided["argv"]})

        report["stage"] = "nanoda"
        guarded_write()
        advisory = replay_nanoda(
            binary=bundled["nanoda_bin"], solution_export=solution_export,
            scratch=work / "nanoda", lean_prefix=lean_prefix, environment=env, tools=tools,
            permitted_axioms=protected_config["permitted_axioms"],
        )
        report["kernel_attempts"].append(advisory)
        if advisory["status"] == "accepted":
            accepted.append({"name": "nanoda", "argv": advisory["argv"]})
        elif advisory["status"] == "rejected":
            return stop(VerificationError(
                "NanoDa rejected the proof that Lean's kernel and "
                f"{decided['name']} accepted",
                code="palomar.kernel_disagreement", owner="palomar", detail=advisory["detail"],
                next_action=(
                    "Do not change the repository. Palomar must examine the checker evidence; "
                    "retrying the same commit gives the same result."
                ),
                retryable=False,
            ), "nanoda")
        else:
            warning = (
                f"advisory NanoDa could not check the proof ({advisory['status']}: "
                f"{advisory['reason']}); this is not a rejection, and retrying will not change it. "
                f"Lean's kernel and {decided['name']} accepted."
            )
            report["warnings"].append(warning)
            print(f"::warning::{warning} Bounded checker evidence is in kernel_attempts.", flush=True)
        report["kernels"] = accepted

        report["status"] = "pass"
        report["stage"] = "complete"
        guarded_write()
        report["checked_at"] = now()
        guarded_write()
    except (subprocess.TimeoutExpired, ResourceExhausted) as error:
        report["status"] = "error"
        report["last_active_stage"] = report.get("stage")
        report["stage"] = "resource-exhausted"
        guarded_write()
        report["error_kind"] = "infrastructure/resource-exhausted"
        report["retryable"] = True
        record_resource_exhaustion(report, error)
        guarded_write()
    except Exception as error:  # noqa: BLE001 -- all verifier failures become a bounded report
        submitter_failure = (
            isinstance(error, VerificationError)
            and error.owner == "submitter"
            and str(report.get("stage") or "") not in PALOMAR_OWNED_STAGES
        )
        report["status"] = "fail" if submitter_failure else "error"
        report["errors"].append(str(error))
        report_diagnostic(report, error)
        guarded_write()
    finally:
        _EXECUTION_DEADLINE = previous_deadline
        _RESOURCE_METRICS_PATH = previous_metrics_path
        _RESOURCE_PHASE = previous_phase
        _RESOURCE_DISK_PATH = previous_disk_path
    return 0


def check_capacity(args: argparse.Namespace) -> int:
    """Record host evidence or a terminal provider error in the prepared report."""
    output = Path(args.output)
    report = json.loads(output.read_text(encoding="utf-8"))
    if report.get("status") != "pending":
        return 1
    try:
        observed = check_host(VERIFICATION_PROFILE, Path(args.disk_path))
    except (VerificationProfileError, OSError) as error:
        diagnostic = VerificationError(
            str(error), code="provider.host_below_profile", owner="provider", retryable=True,
            next_action=(
                "Run the preflight on a host meeting the published profile, or wait for "
                "Palomar to restore worker capacity before retrying. "
                "Normal submission cooldowns still apply."
            ),
        )
        report.update(status="error", stage="resource-exhausted", checked_at=now())
        report.setdefault("errors", []).append(str(diagnostic))
        report_diagnostic(report, diagnostic, stage="resource-exhausted")
        write_json(output, report)
        return 1
    report["verification_profile"]["observed_host"] = observed
    write_json(output, report)
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    commands = result.add_subparsers(dest="command", required=True)
    capacity_parser = commands.add_parser("check-capacity")
    capacity_parser.add_argument("--disk-path", required=True)
    capacity_parser.add_argument("--output", required=True)
    capacity_parser.set_defaults(func=check_capacity)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--event", required=True)
    prepare_parser.add_argument("--work-dir", required=True)
    prepare_parser.add_argument("--output", required=True)
    prepare_parser.add_argument("--licensee", required=True)
    prepare_parser.set_defaults(func=prepare)
    execute_parser = commands.add_parser("execute")
    execute_parser.add_argument("--work-dir", required=True)
    execute_parser.add_argument("--output", required=True)
    execute_parser.add_argument("--bwrap", required=True)
    execute_parser.add_argument("--bwrap-source-tag", required=True)
    execute_parser.add_argument("--workflow-url", required=True)
    execute_parser.add_argument(
        "--execution-budget-seconds",
        type=int,
        default=EXECUTION_BUDGET_SECONDS,
        help="trusted worker wall-clock capacity (default: 12 hours or the profile budget if longer)",
    )
    execute_parser.set_defaults(func=execute)
    return result


def main() -> int:
    args = parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
