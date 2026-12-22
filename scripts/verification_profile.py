#!/usr/bin/env python3
"""Load and validate Palomar's published verification resource policy."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
PROFILE_PATH = ROOT / "verification-profile.json"
CATALOGUE_PATH = ROOT / "execution-profiles.json"


class VerificationProfileError(RuntimeError):
    pass


HOSTED_PROFILE = "palomar-standard-v1"
NAMESPACE_LABEL_RE = re.compile(r"^nscloud-ubuntu-24\.04-amd64-\d+x\d+-with-features$")
NAMESPACE_FEATURE_LABEL = "namespace-features:container.privileged=true"
# An operator-launched, ephemeral EC2 runner registered to this repository
# only. Its one label is the profile id, so no other profile or workflow label
# can match it, and the profile names the vCPU count the instance must expose.
AWS_PROVIDER = "aws-self-hosted"
# An operator-provided runner on the BAIF machine, a host it shares with
# another project's CI (ops/baif-runner). The same rules hold: one label, the
# profile id, a CPU floor, and dispatch-only resolution. The workflows also skip
# the steps that need root there (see the `provider` output).
BAIF_PROVIDER = "baif-self-hosted"
# The shared BAIF slots (ops/baif-runner/shared): up to a few concurrent jobs,
# each confined to 16 CPUs and 32 GiB like the default Namespace tier, which
# the Submission Server routes a capped share of routine verification to and
# falls back from to Namespace. Same provider and dispatch-only rule; its own
# label, so it never takes the large BAIF profile's runner or the reverse.
BAIF_SHARED_PROFILE = "palomar-baif-shared-16x32-v1"
OPERATOR_LABELS = {
    AWS_PROVIDER: re.compile(r"^palomar-aws-[a-z0-9-]+-v\d+$"),
    BAIF_PROVIDER: re.compile(r"^palomar-baif-[a-z0-9-]+-v\d+$"),
}
CANONICAL_REPOSITORY = "PalomarRegistry/PalomarSubmission"
CATALOGUE_LIMITS = {"minimum_host_memory_bytes", "job_timeout_minutes", "execution_budget_seconds"}
# Optional. Caps the Lean thread pool (LEAN_NUM_THREADS) for the solution
# build only, which bounds how many compilers Lake runs at once and how many
# threads each one uses. Without it both follow the CPU count, which on a
# 192-CPU host runs far more compilers than the profile's memory holds.
# Optional. How many workers con-ron, the mandatory second kernel, replays
# the export with. Memory grows with each worker, so a profile without it
# keeps the 2 that fit the smallest runners; larger profiles set more.
OPTIONAL_CATALOGUE_LIMITS = {"solution_build_threads", "con_ron_jobs"}


def _runner_is_approved(identifier: str, runner: Any) -> bool:
    if not isinstance(runner, dict) or runner.get("architecture") != "x86_64":
        return False
    if runner.get("provider") == "namespace":
        return (
            set(runner) == {"provider", "label", "labels", "architecture"}
            and bool(NAMESPACE_LABEL_RE.fullmatch(str(runner["label"])))
            and runner["labels"] == [runner["label"], NAMESPACE_FEATURE_LABEL]
        )
    if runner.get("provider") in OPERATOR_LABELS:
        return (
            set(runner) == {"provider", "label", "labels", "architecture", "minimum_cpus"}
            and runner["label"] == identifier
            and bool(OPERATOR_LABELS[runner["provider"]].fullmatch(identifier))
            and runner["labels"] == [identifier]
            and type(runner["minimum_cpus"]) is int
            and runner["minimum_cpus"] > 0
        )
    return False


def load_catalogue() -> dict[str, Any]:
    """The approved execution profiles beside the hosted one, validated by shape."""
    catalogue = json.loads(CATALOGUE_PATH.read_text(encoding="utf-8"))
    if (
        not isinstance(catalogue, dict)
        or catalogue.get("schema_version") != 1
        or not isinstance(catalogue.get("default"), str)
        or not isinstance(catalogue.get("profiles"), dict)
    ):
        raise VerificationProfileError("approved execution profile catalogue is malformed")
    for identifier, selected in catalogue["profiles"].items():
        if not re.fullmatch(r"palomar-[a-z0-9-]+-v\d+", identifier) or identifier == HOSTED_PROFILE:
            raise VerificationProfileError(f"execution profile id is malformed: {identifier}")
        runner = selected.get("runner") if isinstance(selected, dict) else None
        limits = selected.get("limits") if isinstance(selected, dict) else None
        if (
            set(selected) != {"runner", "limits"}
            or not _runner_is_approved(identifier, runner)
            or not isinstance(limits, dict)
            or not CATALOGUE_LIMITS <= set(limits) <= CATALOGUE_LIMITS | OPTIONAL_CATALOGUE_LIMITS
            or any(type(value) is not int or value <= 0 for value in limits.values())
            or limits["execution_budget_seconds"] > limits["job_timeout_minutes"] * 60
        ):
            raise VerificationProfileError(f"approved execution profile is malformed: {identifier}")
    # Rendering builds one Challenge file against an accepted source, under a
    # fixed 12 GiB sandbox, whatever tier verification needed. This optional
    # map moves it to a smaller Namespace runner. Its target is always a
    # Namespace profile, so a render never reaches operator-launched capacity.
    # Its source is a Namespace profile or the shared BAIF slots' profile: a
    # render inheriting that one leaves the host, so it never takes a slot's
    # runner from routine verification. The source's timeout may not exceed
    # the target's, so the inherited render timeout stays a Namespace one.
    render = catalogue.get("render", {})
    if set(catalogue) - {"schema_version", "default", "profiles", "render"} or not isinstance(render, dict):
        raise VerificationProfileError("approved execution profile catalogue is malformed")
    for source, target in render.items():
        source_profile = catalogue["profiles"].get(source, {})
        target_profile = catalogue["profiles"].get(target, {})
        if (
            target_profile.get("runner", {}).get("provider") != "namespace"
            or source_profile.get("runner", {}).get("provider") != "namespace"
            and source != BAIF_SHARED_PROFILE
            or source_profile.get("limits", {}).get("job_timeout_minutes", 0)
            > target_profile.get("limits", {}).get("job_timeout_minutes", 0)
        ):
            raise VerificationProfileError(
                f"render runner mapping must name approved Namespace profiles: {source}"
            )
    if catalogue["default"] != HOSTED_PROFILE and catalogue["default"] not in catalogue["profiles"]:
        raise VerificationProfileError("approved execution profile catalogue default is not approved")
    default_runner = catalogue["profiles"].get(catalogue["default"], {}).get("runner", {})
    if default_runner.get("provider") in OPERATOR_LABELS:
        # Operator-launched capacity can never be what an omitted selection means.
        raise VerificationProfileError("an operator-launched profile cannot be the catalogue default")
    return catalogue


def require_operator_dispatch(profile: dict[str, Any], environment: Any = os.environ) -> None:
    """Refuse to hand an operator-launched runner's label to anything but a dispatch here.

    Only someone with write access can dispatch a workflow in this repository,
    and the Submission Server dispatches only what a Technical Maintainer
    recorded. A pull request, push, schedule or another repository's reusable
    call never resolves the label, even through a repository variable. A pull
    request that edits this check or names the label directly is stopped on
    the runner itself by its job-started hook (ops/aws-runner, ops/baif-runner).
    """
    if profile["runner"]["provider"] not in OPERATOR_LABELS:
        return
    if (
        environment.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or environment.get("GITHUB_REPOSITORY") != CANONICAL_REPOSITORY
    ):
        raise VerificationProfileError(
            f"execution profile {profile['id']} is operator-only: it resolves only for a "
            f"workflow_dispatch in {CANONICAL_REPOSITORY}"
        )


def default_profile_id() -> str:
    return load_catalogue()["default"]


def load_profile(identifier: str | None = None) -> dict[str, Any]:
    identifier = identifier or os.environ.get("PALOMAR_EXECUTION_PROFILE") or default_profile_id()
    value = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "id",
        "runner",
        "limits",
        "trusted_tools",
        "cache_policy",
    }:
        raise VerificationProfileError("verification profile has an invalid top-level shape")
    if value["schema_version"] != 1 or value["id"] != "palomar-standard-v1":
        raise VerificationProfileError("verification profile identity is unsupported")
    runner = value["runner"]
    if not isinstance(runner, dict) or set(runner) != {"provider", "label", "architecture"}:
        raise VerificationProfileError("verification profile runner is invalid")
    limits = value["limits"]
    expected_limits = {
        "job_timeout_minutes",
        "execution_budget_seconds",
        "memory_high_percent",
        "memory_max_percent",
        "minimum_workspace_free_bytes",
        "tasks_max",
        "open_files_max",
        "file_size_max_bytes",
        "minimum_host_memory_bytes",
    }
    if not isinstance(limits, dict) or set(limits) != expected_limits:
        raise VerificationProfileError("verification profile limits are invalid")
    if any(type(limits[name]) is not int or limits[name] <= 0 for name in expected_limits):
        raise VerificationProfileError("verification profile limits must be positive integers")
    if not (limits["memory_high_percent"] < limits["memory_max_percent"] <= 100):
        raise VerificationProfileError("memory_high_percent must be below memory_max_percent")
    if limits["execution_budget_seconds"] > limits["job_timeout_minutes"] * 60:
        raise VerificationProfileError("execution budget exceeds the job timeout")
    # What judges a submission is the submitted toolchain itself (at or above
    # the floor) and the bubblewrap release the trusted phase builds; the
    # profile names both so the record's provenance and the policy agree.
    tools = value["trusted_tools"]
    expected_tools = {"toolchain_floor", "bwrap_source_tag"}
    if not isinstance(tools, dict) or set(tools) != expected_tools:
        raise VerificationProfileError("verification profile trusted tools are invalid")
    if not all(isinstance(tools[name], str) for name in expected_tools):
        raise VerificationProfileError("verification profile trusted tools must be strings")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-rc[0-9]+)?", tools["toolchain_floor"]):
        raise VerificationProfileError("verification profile toolchain_floor is not a release tag")
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tools["bwrap_source_tag"]):
        raise VerificationProfileError("verification profile bwrap_source_tag is not a release tag")
    if identifier != HOSTED_PROFILE:
        catalogue = load_catalogue()
        selected = catalogue["profiles"].get(identifier)
        if not isinstance(selected, dict):
            raise VerificationProfileError("execution profile is not approved")
        value["id"] = identifier
        value["runner"] = selected["runner"]
        value["limits"].update(selected["limits"])
    return value


def profile_digest(profile: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cgroup_directories() -> list[Path]:
    """The process's cgroup-v2 ancestors, including a namespaced mount root."""
    root = Path("/sys/fs/cgroup")
    try:
        relative = next(
            line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")
        )
        if ".." in Path(relative).parts:
            return [root]
        leaf = root / relative.lstrip("/")
        return [leaf, *[parent for parent in leaf.parents if parent == root or root in parent.parents]]
    except (OSError, StopIteration):
        return [root]


def effective_memory_bytes() -> int:
    limits = [host_memory_bytes()]
    for directory in cgroup_directories():
        try:
            raw = (directory / "memory.max").read_text().strip()
            if raw.isdigit():
                limits.append(int(raw))
        except OSError:
            continue
    return min(limits)


def effective_cpu_count() -> float:
    cpus = float(len(os.sched_getaffinity(0)))
    for directory in cgroup_directories():
        try:
            quota, period = (directory / "cpu.max").read_text().split()
            if quota.isdigit() and int(period) > 0:
                cpus = min(cpus, int(quota) / int(period))
        except (OSError, ValueError):
            continue
    return cpus


def host_memory_bytes() -> int:
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
    raise VerificationProfileError("could not read host memory capacity")


def check_host(profile: dict[str, Any], disk_path: Path) -> dict[str, int | float | str]:
    runner = profile["runner"]
    limits = profile["limits"]
    architecture = platform.machine()
    accepted_architectures = {"x86_64": {"x86_64", "amd64"}}
    if architecture.lower() not in accepted_architectures.get(runner["architecture"], set()):
        raise VerificationProfileError(
            f"runner architecture {architecture!r} does not satisfy {runner['architecture']}"
        )
    cpus = effective_cpu_count()
    if runner["provider"] == "namespace":
        required_cpus = int(runner["label"].split("-amd64-", 1)[1].split("x", 1)[0])
        if cpus < required_cpus:
            raise VerificationProfileError(
                f"runner has {cpus} effective CPUs; Namespace profile requires {required_cpus}"
            )
    elif runner["provider"] in OPERATOR_LABELS and cpus < runner["minimum_cpus"]:
        raise VerificationProfileError(
            f"runner has {cpus} effective CPUs; profile requires {runner['minimum_cpus']}"
        )
    memory = effective_memory_bytes()
    if memory < limits["minimum_host_memory_bytes"]:
        raise VerificationProfileError(
            f"runner has {memory} memory bytes; profile requires {limits['minimum_host_memory_bytes']}"
        )
    workspace = shutil.disk_usage(disk_path).free
    if workspace < limits["minimum_workspace_free_bytes"]:
        raise VerificationProfileError(
            f"runner has {workspace} free workspace bytes; profile requires "
            f"{limits['minimum_workspace_free_bytes']}"
        )
    return {
        "architecture": architecture,
        "effective_cpus": cpus,
        "memory_bytes": memory,
        "workspace_free_bytes": workspace,
        "memory_high_bytes": memory * limits["memory_high_percent"] // 100,
        "memory_max_bytes": memory * limits["memory_max_percent"] // 100,
    }


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--disk-path", type=Path)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--resolve", action="store_true")
    parser.add_argument(
        "--render", action="store_true",
        help="resolve the runner for a Challenge render inheriting this profile",
    )
    args = parser.parse_args()
    profile = load_profile(args.profile)
    if args.resolve:
        require_operator_dispatch(profile)
        runner = profile["runner"]
        if args.render:
            # Only the runner changes. The timeout still follows the inherited
            # profile, and the render request keeps naming that profile.
            mapped = load_catalogue().get("render", {}).get(profile["id"])
            if mapped is not None:
                runner = load_profile(mapped)["runner"]
        labels = runner.get("labels", [runner["label"]])
        outputs = {
            "labels": json.dumps(labels),
            # Steps that need root on a disposable runner (freeing disk space)
            # are skipped on a shared host by provider.
            "provider": runner["provider"],
            "profile": profile["id"],
            "digest": profile_digest(profile),
            "timeout": str(profile["limits"]["job_timeout_minutes"]),
            # Rendering starts from an accepted submission whose build the
            # budget already bounds; it gets the verification timeout plus a
            # margin. Computed here because workflow expressions cannot add.
            "render_timeout": str(profile["limits"]["job_timeout_minutes"] + 10),
            "budget": str(profile["limits"]["execution_budget_seconds"]),
        }
        with open(os.environ["GITHUB_OUTPUT"], "a") as handle:
            for name, value in outputs.items():
                handle.write(f"{name}={value}\n")
        return 0
    if args.disk_path is None:
        parser.error("--disk-path is required unless resolving a profile")
    observed = check_host(profile, args.disk_path)
    print(json.dumps({"profile": profile["id"], "observed": observed}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
