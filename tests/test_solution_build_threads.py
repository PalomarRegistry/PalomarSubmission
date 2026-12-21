import re
import unittest
from pathlib import Path
from unittest import mock

import scripts.verify_submission as verifier


class SolutionBuildThreadsTest(unittest.TestCase):
    def test_uncapped_profile_keeps_the_environment(self):
        environment = {"PATH": "/usr/bin"}
        with mock.patch.dict(verifier.VERIFICATION_LIMITS, clear=False):
            verifier.VERIFICATION_LIMITS.pop("solution_build_threads", None)
            self.assertIs(verifier.solution_build_environment(environment), environment)

    def test_capped_profile_sets_lean_num_threads_on_a_copy(self):
        environment = {"PATH": "/usr/bin"}
        with mock.patch.dict(verifier.VERIFICATION_LIMITS, {"solution_build_threads": 32}):
            capped = verifier.solution_build_environment(environment)
        self.assertEqual(capped, {"PATH": "/usr/bin", "LEAN_NUM_THREADS": "32"})
        self.assertEqual(environment, {"PATH": "/usr/bin"})

    def test_the_sandbox_passes_the_cap_through(self):
        common = dict(
            bwrap=Path("/usr/bin/bwrap"), writable_directories=[], readable_paths=[],
            executable_paths=[], environment={"PATH": "/usr/bin", "LEAN_NUM_THREADS": "32"},
        )
        with mock.patch.object(verifier.shutil, "which", return_value="/usr/bin/env"):
            command = verifier.bwrap_command(["lake", "build"], **common)
        index = command.index("LEAN_NUM_THREADS")
        self.assertEqual(command[index - 1:index + 2], ["--setenv", "LEAN_NUM_THREADS", "32"])

    def test_only_the_solution_build_gets_the_cap(self):
        source = Path(verifier.__file__).read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"solution_build_environment\(", source)), 2)
        build = source.index('report["stage"] = "solution-build"')
        export = source.index('report["stage"] = "solution-export"')
        call = source.index("solution_env = solution_build_environment(env)")
        self.assertTrue(build < call < export)
        self.assertEqual(source.count("environment=solution_env"), 1)
        self.assertTrue(call < source.index("environment=solution_env") < export)
        # The host's own value never reaches any stage.
        self.assertIn('env.pop("LEAN_NUM_THREADS", None)', source)


if __name__ == "__main__":
    unittest.main()
