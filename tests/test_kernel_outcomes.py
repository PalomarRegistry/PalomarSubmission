import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.kernel_outcomes import checker_outcome, con_ron_outcome, nanoda_outcome
from scripts.verify_submission import (
    ResourceExhausted,
    replay_con_ron,
    replay_nanoda,
    second_kernel,
)


class CheckerOutcomesTests(unittest.TestCase):
    def test_exit_status_and_one_authentic_verdict_determine_the_outcome(self):
        cases = [
            (0, "con-ron: accepted 123 declarations (--verified)", "accepted"),
            (1, "con-ron: rejected: type mismatch [at theorem Foo] (--verified)", "rejected"),
            (1, "con-ron: invalid: recursor I.rec declares 2 motives (--verified)", "rejected"),
            (2, "con-ron: declined: in-process model of I: reflexive member I (--verified)", "declined"),
            (3, "con-ron: error: fuel exhausted: whnf loop [at theorem Foo] (--verified)", "declined"),
            (2, "con-ron: declined: non-standard axiom [at axiom bad] (--verified)", "declined"),
            (2, "con-ron: declined: a count or bound variable index does not fit a 64-bit word",
             "declined"),
            (3, "con-ron: error: kernel internal failure", "error"),
            (101, "con-ron: declined: in-process model of I", "error"),
            (0, "", "error"),
            (0, "con-ron: accepted 123 declarations (--trusted)", "error"),
            (0, "con-leche: accepted 123 declarations (--verified)", "error"),
            (1, "con-ron: declined: in-process model of I", "rejected"),
            (3, "con-ron: error: mismatch [at bad\ncon-ron: error: fuel exhausted: whnf]", "error"),
            (2, "con-ron: declined: unknown [at bad\ncon-ron: declined: in-process model of I]", "error"),
            (0, "con-ron: accepted 1 declarations (--verified)\n"
             "con-ron: accepted 2 declarations (--verified)", "error"),
            (134, "thread 'worker' has overflowed its stack\nfatal runtime error: stack overflow, aborting",
             "declined"),
        ]
        for code, log, expected in cases:
            with self.subTest(code=code, log=log):
                result = con_ron_outcome(code, "", log)
                self.assertEqual(result["status"], expected)
                self.assertLessEqual(len(result["detail"]), 2000)

    def test_size_limits_are_named_so_the_fallback_is_reported_honestly(self):
        result = con_ron_outcome(
            2, "", "con-ron: declined: a count or bound variable index does not fit a 64-bit word"
        )
        self.assertEqual((result["status"], result["reason"]), ("declined", "size-limit"))
        result = con_ron_outcome(3, "", "con-ron: error: fuel exhausted: whnfCore [at thm T] (--verified)")
        self.assertEqual((result["status"], result["reason"]), ("declined", "fuel-exhausted"))

    def test_con_leche_words_are_read_for_con_leche_only(self):
        stats = "con-leche: stats: peak RSS 0.40 GiB\n"
        cases = [
            (0, stats + "con-leche: accepted 28403 declarations (--verified)", "accepted"),
            (1, stats + "con-leche: invalid: type mismatch in theorem T [at theorem T]", "rejected"),
            (2, "con-leche: not implemented yet: non-standard axiom (foo) [at axiom foo]", "declined"),
            (2, 'con-leche: declined: definition with safety "partial" (--verified)', "declined"),
            (3, "con-leche: error: fuel exhausted: whnf [at thm T] (--verified)", "declined"),
            (0, "con-ron: accepted 28403 declarations (--verified)", "error"),
        ]
        for code, log, expected in cases:
            with self.subTest(code=code, log=log):
                self.assertEqual(checker_outcome("con-leche", code, "", log)["status"], expected)
        with self.assertRaises(ValueError):
            checker_outcome("nanoda", 0, "", "")

    def test_nanoda_capacity_failures_are_never_rejections(self):
        panic = "thread 'main' (7) panicked at src/util.rs:10:5:\n"
        cases = [
            (0, "", "accepted"),
            (101, panic + "index 2147483648 exceeds 31-bit capacity\nnote: run with RUST_BACKTRACE=1",
             "failed"),
            (134, "thread 'thread_2' has overflowed its stack\nfatal runtime error: stack overflow, aborting",
             "failed"),
            (-6, "fatal runtime error: stack overflow, aborting", "failed"),
            (101, "memory allocation of 1073741824 bytes failed", "failed"),
            (2, "Declined: Name back-reference mismatch, expected In(4), found In(5).", "declined"),
            (101, panic + "assertion failed: self.def_eq(u, v)", "rejected"),
            (1, "", "rejected"),
        ]
        for code, log, expected in cases:
            with self.subTest(code=code, log=log):
                result = nanoda_outcome(code, "", log)
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["name"], "nanoda")

    def test_only_this_optional_sandbox_phase_may_turn_capacity_into_a_decline(self):
        for failure in (ResourceExhausted("authenticated OOM telemetry"),
                        subprocess.TimeoutExpired(["con-ron"], 5)):
            with tempfile.TemporaryDirectory() as directory, mock.patch(
                "scripts.verify_submission.sandboxed_run", side_effect=failure
            ) as run:
                root = Path(directory)
                result = replay_con_ron(binary=root / "con-ron", solution_export=root / "solution.export",
                                        scratch=root / "scratch", lean_prefix=root, environment={},
                                        tools={}, timeout=10)
                self.assertEqual(result["status"], "declined")
                self.assertEqual(result["reason"], "capacity")
                self.assertEqual(run.call_args.kwargs["writable_directories"], [])
                self.assertNotIn("nested_sandbox", run.call_args.kwargs)


def completed(code: int, stderr: str) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, "", stderr)


class SecondKernelTests(unittest.TestCase):
    def run_second_kernel(self, *outcomes):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "scripts.verify_submission.sandboxed_run", side_effect=list(outcomes)
        ) as run:
            root = Path(directory)
            decided, attempts = second_kernel(
                checkers={"con-ron": root / "con-ron", "con-leche": root / "con-leche"},
                solution_export=root / "solution.export", scratch=root / "scratch",
                lean_prefix=root, environment={}, tools={},
            )
            return decided, attempts, [Path(call.args[0][0]).name for call in run.call_args_list]

    def test_a_con_ron_verdict_is_final(self):
        for code, line, status in (
            (0, "con-ron: accepted 5 declarations (--verified)", "accepted"),
            (1, "con-ron: rejected: type mismatch [at theorem T] (--verified)", "rejected"),
        ):
            with self.subTest(status=status):
                decided, attempts, ran = self.run_second_kernel(completed(code, line))
                self.assertEqual((decided["name"], decided["status"]), ("con-ron", status))
                self.assertEqual(ran, ["con-ron"])
                self.assertEqual(len(attempts), 1)

    def test_con_leche_decides_when_con_ron_cannot(self):
        accepted = completed(0, "con-leche: accepted 5 declarations (--verified)")
        for first in (
            subprocess.TimeoutExpired(["con-ron"], 5),
            ResourceExhausted("authenticated OOM telemetry", kind="oom"),
            completed(2, "con-ron: declined: a count or bound variable index does not fit a 64-bit word"),
            completed(3, "con-ron: error: fuel exhausted: whnfCore [at thm T] (--verified)"),
            completed(3, "con-ron: error: something unexpected"),
        ):
            with self.subTest(first=first):
                decided, attempts, ran = self.run_second_kernel(first, accepted)
                self.assertEqual((decided["name"], decided["status"]), ("con-leche", "accepted"))
                self.assertEqual(ran, ["con-ron", "con-leche"])
                self.assertEqual([attempt["name"] for attempt in attempts], ["con-ron", "con-leche"])

    def test_con_leche_rejection_and_non_verdict_are_reported(self):
        timeout = subprocess.TimeoutExpired(["con-ron"], 5)
        decided, _, _ = self.run_second_kernel(
            timeout, completed(1, "con-leche: invalid: type mismatch in theorem T (--verified)")
        )
        self.assertEqual(decided["status"], "rejected")
        decided, _, _ = self.run_second_kernel(timeout, subprocess.TimeoutExpired(["con-leche"], 5))
        self.assertEqual((decided["status"], decided["reason"]), ("declined", "capacity"))

    def test_con_ron_leaves_con_leche_at_least_as_long_before_the_deadline(self):
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", 10_000.0), mock.patch(
            "scripts.verify_submission._MONOTONIC", return_value=6_000.0
        ):
            from scripts.verify_submission import con_ron_budget

            self.assertEqual(con_ron_budget(), (4_000 - 60) // 2)
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", None):
            from scripts.verify_submission import CON_RON_REPLAY_SECONDS, con_ron_budget

            self.assertEqual(con_ron_budget(), CON_RON_REPLAY_SECONDS)


class AdvisoryNanodaTests(unittest.TestCase):
    def test_nanoda_runs_under_its_own_memory_cap_and_its_capacity_failures_are_reported(self):
        for outcome, status in (
            (completed(0, ""), "accepted"),
            (completed(101, "index 2147483648 exceeds 31-bit capacity"), "failed"),
            (ResourceExhausted("authenticated OOM telemetry", kind="oom"), "failed"),
            (subprocess.TimeoutExpired(["nanoda_bin"], 5), "failed"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory, mock.patch(
                "scripts.verify_submission.sandboxed_run", side_effect=[outcome]
            ) as run, mock.patch(
                "scripts.verify_submission.effective_memory_bytes", return_value=100 * 1024**3
            ):
                root = Path(directory)
                result = replay_nanoda(
                    binary=root / "nanoda_bin", solution_export=root / "solution.export",
                    scratch=root / "scratch", lean_prefix=root, environment={}, tools={},
                    permitted_axioms=["propext"],
                )
                self.assertEqual(result["status"], status)
                kwargs = run.call_args.kwargs
                self.assertIn(f"MemoryMax={60 * 1024**3}", kwargs["resource_properties"])
                self.assertEqual(kwargs["writable_directories"], [])
                self.assertLessEqual(kwargs["timeout"], 30 * 60)
                self.assertEqual(result["argv"], [str(root / "nanoda_bin")])

    def test_nanoda_is_skipped_rather_than_run_into_the_deadline(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "scripts.verify_submission.sandboxed_run"
        ) as run, mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", 1_000.0), mock.patch(
            "scripts.verify_submission._MONOTONIC", return_value=950.0
        ):
            root = Path(directory)
            result = replay_nanoda(
                binary=root / "nanoda_bin", solution_export=root / "solution.export",
                scratch=root / "scratch", lean_prefix=root, environment={}, tools={},
                permitted_axioms=[],
            )
            self.assertEqual(result["status"], "skipped")
            run.assert_not_called()
