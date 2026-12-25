import unittest
from pathlib import Path
from unittest import mock

import scripts.verify_submission as verifier


class ConRonJobsTest(unittest.TestCase):
    def test_a_profile_without_a_count_uses_the_default(self):
        with mock.patch.dict(verifier.VERIFICATION_LIMITS, clear=False):
            verifier.VERIFICATION_LIMITS.pop("con_ron_jobs", None)
            self.assertEqual(verifier.con_ron_jobs(), verifier.DEFAULT_CON_RON_JOBS)
        self.assertEqual(verifier.DEFAULT_CON_RON_JOBS, 2)

    def test_the_profile_count_reaches_con_ron(self):
        captured = {}

        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            raise verifier.subprocess.TimeoutExpired(argv, 1)

        with mock.patch.dict(verifier.VERIFICATION_LIMITS, {"con_ron_jobs": 32}), \
             mock.patch.object(verifier, "sandboxed_run", side_effect=fake_run), \
             mock.patch.object(verifier, "_remaining_seconds", return_value=None), \
             mock.patch.object(verifier, "_replay_executable_paths", return_value=[]), \
             mock.patch.object(verifier, "system_readable_paths", return_value=[]):
            import tempfile
            with tempfile.TemporaryDirectory() as raw:
                result = verifier.replay_checker(
                    "con-ron", binary=Path("/toolchain/bin/con-ron"),
                    solution_export=Path(raw) / "solution.export", scratch=Path(raw) / "scratch",
                    lean_prefix=Path("/toolchain"), environment={}, tools={}, timeout=60,
                )
        self.assertIn("--jobs=32", captured["argv"])
        self.assertEqual(result["argv"], ["/toolchain/bin/con-ron", "--jobs=32", "--verified"])

    def test_retry_stack_shares_memory_across_the_profile_workers(self):
        with mock.patch.object(verifier, "effective_memory_bytes", return_value=200 * 1024**3):
            with mock.patch.dict(verifier.VERIFICATION_LIMITS, {"con_ron_jobs": 32}):
                many = verifier.con_ron_retry_stack_kb()
            with mock.patch.dict(verifier.VERIFICATION_LIMITS, {"con_ron_jobs": 2}):
                few = verifier.con_ron_retry_stack_kb()
        # 200 GiB / (2 * 32) is about 3.1 GiB, under the 4 GiB ceiling.
        self.assertEqual(many, 200 * 1024**3 // 64 // 1024)
        self.assertEqual(few, verifier.CON_RON_RETRY_STACK_BYTES // 1024)

    def test_retry_stack_shares_memory_across_the_retry_workers(self):
        with mock.patch.object(verifier, "effective_memory_bytes", return_value=200 * 1024**3), \
             mock.patch.dict(verifier.VERIFICATION_LIMITS, {"con_ron_jobs": 32}):
            halved = verifier.con_ron_retry_stack_kb(16)
            self.assertEqual(verifier.con_ron_retry_jobs({"reason": "capacity", "resource": "oom"}), 16)
            self.assertEqual(verifier.con_ron_retry_jobs({"reason": "capacity", "resource": "timeout"}), 32)
            self.assertEqual(verifier.con_ron_retry_jobs({"reason": "stack-overflow"}), 32)
        # 200 GiB / (2 * 16) is 6.25 GiB, so the 4 GiB ceiling applies.
        self.assertEqual(halved, verifier.CON_RON_RETRY_STACK_BYTES // 1024)


if __name__ == "__main__":
    unittest.main()
