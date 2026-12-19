"""Delay starting Lean while the solution build's memory is nearly full.

The verifier installs this file, behind a `#!<python> -IS` line, over the
toolchain's `bin/lean` inside the solution-build sandbox only, and binds the
unchanged toolchain at `TOOLCHAIN` (see `lean_start_wait_binds` in
verify_submission.py). Lake's scheduling is unchanged: Lake still decides which
module to compile and when, and this program only delays the moment the official
compiler starts. It then `exec`s that compiler with the same argv, the
environment it was itself started with, the same stdin/stdout/stderr and the
same process id, so Lean's exit status and signals reach Lake exactly as before.
It writes nothing to stdout or stderr.

Before a compile it waits, in random 1 to 5 second sleeps, while memory use is
above the threshold `memory_limit_percent` computes or within
`LIMIT_HEADROOM_BYTES` of the phase's memory.high. It never waits more than
`MAX_WAIT_SECONDS` in total, and never waits at all when memory cannot be read.
Metadata probes (`--version`, `--print-prefix` and the like) never wait.

A start that waited, or that could not read memory, appends one JSON line to
`LOG`, which the verifier summarises in the workflow log. The file is
diagnostic only: nothing that decides acceptance reads it.
"""

from __future__ import annotations

import json
import math
import os
import random
import signal
import sys
import time

# Fixed paths inside the solution-build sandbox, bound by the verifier.
ROOT = "/run/palomar-lean-start-wait"
TOOLCHAIN = f"{ROOT}/toolchain"
LEAN = f"{TOOLCHAIN}/bin/lean"
CONFIG = f"{ROOT}/config.json"
LOG = f"{ROOT}/waits.jsonl"
MEMINFO = "/proc/meminfo"

# Twice this is kept free before another Lean may start. Measured on
# 2026-12-19 with Lean v4.36.0: the largest peak RSS of any module in a
# 1,236-module generated project whose Solution build ran out of memory on the
# 16 CPU / 32 GiB profile was 8.2 GiB (median 1.8 GiB), rounded up to 9 GiB.
# Peak RSS counts the shared, mmapped Mathlib .olean pages too, so this
# overstates what one more compiler adds. See docs/lean-start-wait.md.
WORST_FILE_RSS_BYTES = 9 * 1024**3
# Below this share of capacity a Lean never waits, however small the runner.
MEMORY_FLOOR_PERCENT = 60
# Also wait while fewer bytes than this remain below the phase's memory.high.
LIMIT_HEADROOM_BYTES = 2 * 1024**3
# A Lean that has waited this long starts anyway: the wait only ever delays.
MAX_WAIT_SECONDS = 600
MIN_SLEEP_SECONDS = 1.0
MAX_SLEEP_SECONDS = 5.0
# Lake asks for these during discovery; they compile nothing.
PROBES = (
    ["--version"], ["-v"], ["--help"], ["-h"], ["--githash"],
    ["--print-prefix"], ["--print-libdir"],
)
# Python ignores these at startup and the ignored disposition would survive
# `exec`. Lake's children start with both at their defaults.
RESET_SIGNALS = ("SIGPIPE", "SIGXFSZ")


def memory_limit_percent(capacity: int) -> int:
    """The used share of `capacity`, in percent, above which a Lean waits.

    Reserves strictly more than twice the worst measured file (rounded down,
    less one point), never below `MEMORY_FLOOR_PERCENT`.
    """
    return max(MEMORY_FLOOR_PERCENT, math.floor(100 - 200 * WORST_FILE_RSS_BYTES / capacity) - 1)


def read_meminfo(path: str = MEMINFO) -> tuple[int, int]:
    """MemTotal and MemAvailable, in bytes."""
    fields = {}
    with open(path, encoding="ascii") as stream:
        for line in stream:
            name, _, value = line.partition(":")
            if name in ("MemTotal", "MemAvailable"):
                fields[name] = int(value.split()[0]) * 1024
    total, available = fields["MemTotal"], fields["MemAvailable"]
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("implausible /proc/meminfo")
    return total, available


def read_capacity(path: str = CONFIG) -> int | None:
    """The phase's memory.high in bytes, as the verifier recorded it, else None."""
    try:
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream).get("memory_high_bytes")
    except (OSError, ValueError, AttributeError):
        return None
    return value if type(value) is int and value > 0 else None


def must_wait(total: int, available: int, memory_high: int | None) -> bool:
    capacity = min(total, memory_high) if memory_high else total
    used = total - available
    return (
        100 * used > memory_limit_percent(capacity) * capacity
        or capacity - used < LIMIT_HEADROOM_BYTES
    )


def wait_for_memory(
    *,
    meminfo: str = MEMINFO,
    config: str = CONFIG,
    max_wait: float = MAX_WAIT_SECONDS,
    sleep=time.sleep,
    clock=time.monotonic,
) -> dict | None:
    """Wait until memory allows another compiler; return a log record, or None
    when the start did not wait. Never raises and never waits past `max_wait`."""
    started = clock()
    checks = 0
    memory_high = read_capacity(config)
    while True:
        checks += 1
        try:
            total, available = read_meminfo(meminfo)
            waiting = must_wait(total, available, memory_high)
        except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError) as error:
            # Fail safe: unreadable pressure never holds the build.
            return {
                "outcome": "unreadable",
                "seconds": round(clock() - started, 3),
                "checks": checks,
                "error": type(error).__name__,
            }
        waited = clock() - started
        if not waiting:
            if checks == 1:
                return None
            return {"outcome": "ready", "seconds": round(waited, 3), "checks": checks}
        if waited >= max_wait:
            return {"outcome": "capped", "seconds": round(waited, 3), "checks": checks}
        sleep(min(random.uniform(MIN_SLEEP_SECONDS, MAX_SLEEP_SECONDS), max(0.0, max_wait - waited)))


def record(entry: dict, path: str = LOG) -> None:
    """Append one line; a failure to record never affects the compile."""
    try:
        line = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode()
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC)
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, TypeError):
        pass


def original_environment() -> dict[bytes, bytes]:
    """The environment this process was started with.

    Python may add LC_CTYPE to its own environment at startup (PEP 538), so
    the kernel's copy of the initial block is the authority. /proc is always
    mounted in the sandbox; the fallback is only for a host without it.
    """
    try:
        with open("/proc/self/environ", "rb") as stream:
            block = stream.read()
    except OSError:
        return dict(os.environb)
    environment = {}
    for item in block.split(b"\0"):
        name, separator, value = item.partition(b"=")
        if separator and name and name not in environment:
            environment[name] = value
    return environment


def exec_lean(lean: str, argv: list[str]) -> None:
    for name in RESET_SIGNALS:
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, signal.SIG_DFL)
    os.execve(lean, argv, original_environment())


def main(
    argv: list[str] | None = None,
    *,
    lean: str = LEAN,
    log: str = LOG,
    wait=wait_for_memory,
) -> int:
    argv = list(sys.argv if argv is None else argv)
    if argv[1:] not in PROBES:
        try:
            entry = wait()
        except Exception:  # noqa: BLE001 - nothing here may stop the compile
            entry = {"outcome": "unreadable", "seconds": 0, "checks": 0, "error": "internal"}
        if entry is not None:
            record(entry, log)
    try:
        exec_lean(lean, argv)
    except OSError as error:
        # Only reached when the official compiler itself cannot be started.
        os.write(2, f"palomar: could not start {lean}: {error.strerror}\n".encode())
        return 127
    return 127  # pragma: no cover - execve does not return


if __name__ == "__main__":
    sys.exit(main())
