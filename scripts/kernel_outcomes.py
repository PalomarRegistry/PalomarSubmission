"""Interpret trusted checker outcomes without trusting declaration-name text."""

from __future__ import annotations

import re
from typing import Any

# con-ron and con-leche share one exit-code contract (`--help` of both at
# v4.37.0-rc2): 0 accepted, 1 rejected (a declaration is invalid), 2 declined
# (an unsupported feature, or for con-ron a machine-word size limit), 3 bad
# usage, malformed input or an internal failure. con-leche words a rejection
# "invalid:" and some declines "not implemented yet:"; con-ron 4.37 also
# words some rejections "invalid:".
VERDICT_WORDS = ("accepted ", "rejected: ", "invalid: ", "declined: ", "not implemented yet: ", "error: ")
CHECKERS = ("con-ron", "con-leche")
# The Rust runtime's own words when a thread exhausts its stack. They are
# printed by the runtime, not by the checker's verdict code.
STACK_OVERFLOW_RE = re.compile(
    r"^(?:thread '[^'\n]*' has overflowed its stack|fatal runtime error: stack overflow)", re.MULTILINE
)


def _clean(log: str) -> str:
    return "".join(c for c in log.strip() if c in "\n\t" or ord(c) >= 32)[-2000:]


def checker_outcome(name: str, returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Exit 1 always rejects; only a recognised verdict line accepts.

    Names inside diagnostics are untrusted even though the process is trusted.
    An injected second verdict never changes the exit code's meaning, and an
    unknown or internal error is never promoted to a successful verification.
    The statuses are `accepted`, `rejected`, `declined` (the checker could
    not decide: an unsupported feature, a size limit, fuel or stack) and
    `error`. Only `accepted` and `rejected` are verdicts.
    """
    if name not in CHECKERS:
        raise ValueError(f"unknown checker: {name}")
    # The checker writes its verdict on stderr, and its acceptance count on
    # stdout on some releases. Only one verdict across both streams is valid.
    log = stdout + "\n" + stderr
    status_line = re.compile(
        "^" + re.escape(name) + ": (?:" + "|".join(re.escape(word) for word in VERDICT_WORDS) + ")",
        re.MULTILINE,
    )
    matches = list(status_line.finditer(log))
    status = "error"
    reason = "unrecognized-checker-result"
    line = log[matches[0].start():].splitlines()[0] if len(matches) == 1 else ""
    if returncode == 0 and re.fullmatch(
        re.escape(name) + r": accepted [0-9]+ declarations \(--verified\)(?: t=[0-9.]+s)?", line
    ):
        status, reason = "accepted", "complete"
    elif returncode == 2 and line:
        detail = line.split(": ", 1)[1]
        if detail.startswith(("declined: ", "not implemented yet: ")):
            status = "declined"
            # con-ron's own machine-word limit (`CheckError::Native`) is a
            # size limit of the port, not a feature con-leche lacks.
            reason = "size-limit" if "does not fit a 64-bit word" in detail else "unsupported-feature"
    elif returncode == 3 and line.startswith(f"{name}: error: fuel exhausted: "):
        status, reason = "declined", "fuel-exhausted"
    elif returncode != 1 and STACK_OVERFLOW_RE.search(stderr):
        status, reason = "declined", "stack-overflow"
    if returncode == 1:
        status, reason = "rejected", "invalid-declaration"
    return {
        "name": name, "status": status, "reason": reason,
        "exit_code": returncode, "detail": _clean(log),
    }


def con_ron_outcome(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    return checker_outcome("con-ron", returncode, stdout, stderr)


# nanoda is advisory. Its type errors are Rust panics (exit 101), as are some
# of its crashes, so only these positively recognised capacity and runtime
# failures are reported as failures rather than rejections.
NANODA_CAPACITY_RE = re.compile(
    r"\bindex [0-9]+ exceeds 31-bit capacity|^memory allocation of [0-9]+ bytes failed", re.MULTILINE
)


def nanoda_outcome(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Classify an advisory nanoda run.

    `accepted` is exit 0. `failed` is a recognised size limit or stack
    overflow: nanoda could not check the proof, which says nothing about it.
    `declined` is nanoda's own refusal of the export's shape (exit 2,
    "Declined:"). Anything else nonzero is a `rejected`.
    """
    log = stdout + "\n" + stderr
    if returncode == 0:
        status, reason = "accepted", "complete"
    elif NANODA_CAPACITY_RE.search(stderr):
        status, reason = "failed", "size-limit"
    elif STACK_OVERFLOW_RE.search(stderr):
        status, reason = "failed", "stack-overflow"
    elif returncode == 2 and re.search(r"^Declined: ", stderr, re.MULTILINE):
        status, reason = "declined", "unsupported-input"
    else:
        status, reason = "rejected", "nonzero-exit"
    return {
        "name": "nanoda", "status": status, "reason": reason,
        "exit_code": returncode, "detail": _clean(log),
    }
