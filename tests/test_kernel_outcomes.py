import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.kernel_outcomes import checker_outcome, con_ron_outcome, nanoda_outcome
from scripts.verify_submission import (
    ResourceExhausted,
    con_ron_retry_description,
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

    def test_size_and_fuel_limits_are_named_so_the_retry_is_reported_honestly(self):
        result = con_ron_outcome(
            2, "", "con-ron: declined: a count or bound variable index does not fit a 64-bit word"
        )
        self.assertEqual((result["status"], result["reason"]), ("declined", "size-limit"))
        result = con_ron_outcome(3, "", "con-ron: error: fuel exhausted: whnfCore [at thm T] (--verified)")
        self.assertEqual((result["status"], result["reason"]), ("declined", "fuel-exhausted"))

    def test_con_ron_is_the_only_second_kernel(self):
        stats = "con-ron: stats: peak RSS 0.40 GiB\n"
        cases = [
            (0, stats + "con-ron: accepted 28403 declarations (--verified)", "accepted"),
            (2, "con-ron: not implemented yet: non-standard axiom (foo) [at axiom foo]", "declined"),
        ]
        for code, log, expected in cases:
            with self.subTest(code=code, log=log):
                self.assertEqual(checker_outcome("con-ron", code, "", log)["status"], expected)
        for name in ("con-leche", "nanoda"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                checker_outcome(name, 0, "", f"{name}: accepted 1 declarations (--verified)")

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
    def run_second_kernel(self, *outcomes, memory=64 * 1024 ** 3):
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "scripts.verify_submission.sandboxed_run", side_effect=list(outcomes)
        ) as run, mock.patch("scripts.verify_submission.effective_memory_bytes", return_value=memory):
            root = Path(directory)
            decided, attempts = second_kernel(
                checkers={"con-ron": root / "con-ron"},
                solution_export=root / "solution.export", scratch=root / "scratch",
                lean_prefix=root, environment={"LANG": "C.UTF-8", "HOME": "/root"}, tools={},
            )
            environments = [call.kwargs["environment"] for call in run.call_args_list]
            ran = [Path(call.args[0][0]).name for call in run.call_args_list]
            return decided, attempts, ran, environments

    def test_a_first_verdict_is_final(self):
        for code, line, status in (
            (0, "con-ron: accepted 5 declarations (--verified)", "accepted"),
            (1, "con-ron: rejected: type mismatch [at theorem T] (--verified)", "rejected"),
        ):
            with self.subTest(status=status):
                decided, attempts, ran, environments = self.run_second_kernel(completed(code, line))
                self.assertEqual((decided["name"], decided["status"]), ("con-ron", status))
                self.assertEqual(ran, ["con-ron"])
                self.assertEqual(len(attempts), 1)
                self.assertEqual(environments, [{"LANG": "C.UTF-8"}])
                self.assertNotIn("stack_kb", decided)

    def test_con_ron_retries_once_with_more_stack_and_time_when_it_cannot_decide(self):
        accepted = completed(0, "con-ron: accepted 5 declarations (--verified)")
        for first, reason in (
            (subprocess.TimeoutExpired(["con-ron"], 5), "capacity"),
            (ResourceExhausted("authenticated OOM telemetry", kind="oom"), "capacity"),
            (completed(2, "con-ron: declined: a count or bound variable index does not fit a 64-bit word"),
             "size-limit"),
            (completed(3, "con-ron: error: fuel exhausted: whnfCore [at thm T] (--verified)"),
             "fuel-exhausted"),
            (completed(134, "thread 'check-1' has overflowed its stack"), "stack-overflow"),
        ):
            with self.subTest(first=first):
                decided, attempts, ran, environments = self.run_second_kernel(first, accepted)
                self.assertEqual((decided["name"], decided["status"]), ("con-ron", "accepted"))
                self.assertEqual(ran, ["con-ron", "con-ron"])
                self.assertEqual([attempt["attempt"] for attempt in attempts], [1, 2])
                self.assertEqual(attempts[0]["reason"], reason)
                self.assertIs(attempts[1], decided)
                self.assertEqual(decided["stack_kb"], 4 * 1024 * 1024)
                self.assertEqual(environments[0], {"LANG": "C.UTF-8"})
                self.assertEqual(
                    environments[1], {"LANG": "C.UTF-8", "LEAN_STACK_SIZE_KB": str(4 * 1024 * 1024)}
                )

    def test_the_retry_stack_respects_the_job_memory(self):
        accepted = completed(0, "con-ron: accepted 5 declarations (--verified)")
        overflow = completed(134, "thread 'check-1' has overflowed its stack")
        decided, _, _, _ = self.run_second_kernel(overflow, accepted, memory=14 * 1024 ** 3)
        # Two workers' stacks together get at most half of the job's 14 GiB.
        self.assertEqual(decided["stack_kb"], 14 * 1024 ** 3 // 4 // 1024)

    def test_a_retry_after_running_out_of_memory_halves_the_workers(self):
        accepted = completed(0, "con-ron: accepted 5 declarations (--verified)")
        oom = ResourceExhausted("worker resource ceiling reached (result oom-kill)", kind="oom")
        memory = 4022 * 1024 ** 2 * 16  # the job memory that gave 8 workers 4022 MiB stacks
        with mock.patch.dict("scripts.verify_submission.VERIFICATION_LIMITS", {"con_ron_jobs": 8}), \
             mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", None):
            decided, attempts, _, environments = self.run_second_kernel(oom, accepted, memory=memory)
        self.assertEqual((attempts[0]["resource"], attempts[0]["jobs"]), ("oom", 8))
        self.assertEqual(attempts[0]["argv"][1], "--jobs=8")
        self.assertEqual((decided["jobs"], decided["argv"][1]), (4, "--jobs=4"))
        # Four workers' stacks fit under half the memory, so each gets the full 4 GiB.
        self.assertEqual(decided["stack_kb"], 4 * 1024 * 1024)
        self.assertEqual(environments[1]["LEAN_STACK_SIZE_KB"], str(4 * 1024 * 1024))
        self.assertEqual(
            con_ron_retry_description(decided),
            f"4 workers, a 4096 MiB worker stack and a {decided['budget_seconds']} s limit",
        )

    def test_the_retry_after_running_out_of_memory_keeps_at_least_one_worker(self):
        accepted = completed(0, "con-ron: accepted 5 declarations (--verified)")
        oom = ResourceExhausted("authenticated OOM telemetry", kind="oom")
        for jobs, expected in ((32, 16), (2, 1), (1, 1)):
            with self.subTest(jobs=jobs), mock.patch.dict(
                "scripts.verify_submission.VERIFICATION_LIMITS", {"con_ron_jobs": jobs}
            ):
                decided, attempts, _, _ = self.run_second_kernel(oom, accepted, memory=512 * 1024 ** 3)
                self.assertEqual(attempts[0]["jobs"], jobs)
                self.assertEqual(decided["argv"][1], f"--jobs={expected}")
        self.assertIn("1 worker, a ", con_ron_retry_description(decided))

    def test_other_non_verdicts_retry_with_the_profile_workers(self):
        accepted = completed(0, "con-ron: accepted 5 declarations (--verified)")
        for first, resource in (
            (subprocess.TimeoutExpired(["con-ron"], 5), "timeout"),
            (ResourceExhausted("deadline fired", kind="timeout"), "timeout"),
            (ResourceExhausted("systemd resources", kind="other"), "other"),
            (completed(134, "thread 'check-1' has overflowed its stack"), None),
            (completed(3, "con-ron: error: fuel exhausted: whnfCore [at thm T] (--verified)"), None),
        ):
            with self.subTest(first=first), mock.patch.dict(
                "scripts.verify_submission.VERIFICATION_LIMITS", {"con_ron_jobs": 8}
            ):
                decided, attempts, _, _ = self.run_second_kernel(first, accepted)
                self.assertEqual(attempts[0].get("resource"), resource)
                self.assertEqual((decided["jobs"], decided["argv"][1]), (8, "--jobs=8"))
                # 64 GiB shared among 8 workers' stacks: 4 GiB each.
                self.assertEqual(decided["stack_kb"], 4 * 1024 * 1024)

    def test_unsupported_features_and_unrecognised_output_are_not_retried(self):
        for first in (
            completed(2, "con-ron: declined: in-process model of I: reflexive member I (--verified)"),
            completed(3, "con-ron: error: something unexpected"),
        ):
            with self.subTest(first=first):
                decided, attempts, ran, _ = self.run_second_kernel(first)
                self.assertEqual(ran, ["con-ron"])
                self.assertEqual(len(attempts), 1)
                self.assertNotIn(decided["status"], {"accepted", "rejected"})

    def test_the_retry_verdict_or_non_verdict_is_reported(self):
        overflow = completed(134, "thread 'check-1' has overflowed its stack")
        decided, attempts, _, _ = self.run_second_kernel(
            overflow, completed(1, "con-ron: invalid: type mismatch in theorem T (--verified)")
        )
        self.assertEqual((decided["status"], decided["attempt"]), ("rejected", 2))
        decided, attempts, ran, _ = self.run_second_kernel(overflow, overflow)
        self.assertEqual((decided["status"], decided["reason"]), ("declined", "stack-overflow"))
        self.assertEqual(ran, ["con-ron", "con-ron"])
        self.assertEqual(len(attempts), 2)

    def test_the_first_attempt_leaves_the_retry_at_least_as_long_before_the_deadline(self):
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", 10_000.0), mock.patch(
            "scripts.verify_submission._MONOTONIC", return_value=6_000.0
        ):
            from scripts.verify_submission import con_ron_budget, con_ron_retry_budget

            self.assertEqual(con_ron_budget(), (4_000 - 60) // 2)
            self.assertEqual(con_ron_retry_budget(), (4_000 - 60) // 2)
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", None):
            from scripts.verify_submission import CON_RON_REPLAY_SECONDS, con_ron_budget

            self.assertEqual(con_ron_budget(), CON_RON_REPLAY_SECONDS)

    def test_the_retry_scales_with_a_long_execution_profile(self):
        # Twenty hours left on a 23-hour profile: the first attempt keeps its
        # hour, and the retry may then run for about nine and a half hours.
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", 72_000.0), mock.patch(
            "scripts.verify_submission._MONOTONIC", return_value=0.0
        ):
            from scripts.verify_submission import CON_RON_REPLAY_SECONDS, con_ron_budget, con_ron_retry_budget

            self.assertEqual(con_ron_budget(), CON_RON_REPLAY_SECONDS)
        with mock.patch("scripts.verify_submission._EXECUTION_DEADLINE", 72_000.0), mock.patch(
            "scripts.verify_submission._MONOTONIC", return_value=3_600.0
        ):
            self.assertEqual(con_ron_retry_budget(), (68_400 - 60) // 2)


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
