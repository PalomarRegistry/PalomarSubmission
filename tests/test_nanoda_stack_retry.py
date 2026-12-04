import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.kernel_outcomes import nanoda_stack_overflow
from scripts.verification_errors import VerificationError
from scripts.verify_submission import check_nanoda_retry, load_comparator_config, write_json

STACK_ABORT = (
    "nanoda kernel rejected the solution\n"
    "Lean default kernel accepts the solution\n"
    "thread 'thread_3' (6) has overflowed its stack\n"
    "fatal runtime error: stack overflow, aborting\n"
    "error: nanoda exited with 134\n"
)


class NanoDaStackRetryTests(unittest.TestCase):
    def test_only_the_complete_worker_abort_signature_qualifies(self):
        self.assertTrue(nanoda_stack_overflow(1, STACK_ABORT))
        for line in STACK_ABORT.splitlines(keepends=True):
            with self.subTest(line=line):
                self.assertFalse(nanoda_stack_overflow(1, STACK_ABORT.replace(line, "")))
        for status in (0, 2, 137):
            self.assertFalse(nanoda_stack_overflow(status, STACK_ABORT))
        self.assertFalse(nanoda_stack_overflow(1, STACK_ABORT.replace("134", "1")))
        self.assertFalse(nanoda_stack_overflow(1, STACK_ABORT.replace("thread_3", "main")))

    def retry(self, root):
        binary = root / "trusted" / "nanoda_bin"
        export = root / "exports" / "solution.export"
        fixtures = root / "comparator-preflight" / "exports"
        fixtures.mkdir(parents=True)
        for name in ("PalomarPreflightSolution.export", "PalomarPreflightIllTyped.export"):
            (fixtures / name).write_bytes(b'{"meta":{}}\n')
        return check_nanoda_retry(
            binary=binary, solution_export=export, work=root,
            permitted_axioms=["propext"], lean_prefix=root / "lean",
            environment={"LANG": "C", "RUST_MIN_STACK": "1"}, tools={export: "a" * 64},
        )

    def test_serial_stack_is_trusted_config_and_the_same_export_is_required(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            results = [subprocess.CompletedProcess([], n, "", "") for n in (0, 101, 0)]
            with patch("scripts.verify_submission.sandboxed_run", side_effect=results) as run:
                report = self.retry(root)
            self.assertEqual(run.call_count, 3)
            for call in run.call_args_list:
                invocation = call.args[0]
                config = Path(invocation[1])
                values = json.loads(config.read_text(encoding="utf-8"))
                self.assertEqual(values["num_threads"], 1)
                self.assertEqual(values["stack_size_bytes"], 1024**3)
                self.assertFalse(values["use_stdin"])
                self.assertEqual(call.kwargs["writable_directories"], [])
                self.assertFalse(call.kwargs.get("unrestricted_network", False))
                self.assertFalse(call.kwargs.get("nested_sandbox", False))
                self.assertEqual(call.kwargs["environment"], {"LANG": "C"})
                self.assertIn(config, call.kwargs["tools"])
            self.assertEqual(
                report["configuration"]["export_file_path"], str(root / "exports" / "solution.export")
            )
            self.assertEqual(report["configuration"]["permitted_axioms"], ["propext"])

    def test_control_failure_or_retry_rejection_never_passes(self):
        for outcomes, calls, code in (
            ([(1, "")], 1, "palomar.comparator_preflight_failed"),
            ([(0, ""), (0, "")], 2, "palomar.comparator_preflight_failed"),
            ([(0, ""), (134, "stack overflow")], 2, "palomar.comparator_preflight_failed"),
            ([(0, ""), (1, "bwrap: failure")], 2, "palomar.comparator_preflight_failed"),
            ([(0, ""), (101, ""), (1, "")], 3, "palomar.kernel_disagreement"),
            ([(0, ""), (101, ""), (134, "stack overflow")], 3, "palomar.kernel_disagreement"),
        ):
            with self.subTest(outcomes=outcomes), tempfile.TemporaryDirectory() as raw:
                results = [subprocess.CompletedProcess([], n, "", error) for n, error in outcomes]
                with (
                    patch("scripts.verify_submission.sandboxed_run", side_effect=results) as run,
                    self.assertRaises(VerificationError) as error,
                ):
                    self.retry(Path(raw))
                self.assertEqual(run.call_count, calls)
                self.assertEqual(error.exception.code, code)

    def test_submitters_cannot_choose_stack_or_worker_count(self):
        config = {
            "challenge_module": "Challenge", "solution_module": "Solution",
            "theorem_names": ["result"], "permitted_axioms": ["propext"],
        }
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "comparator.json"
            for key, value in (("stack_size_bytes", 1024**3), ("num_threads", 1)):
                write_json(path, {**config, key: value})
                with self.assertRaisesRegex(VerificationError, "unknown keys"):
                    load_comparator_config(path)
