import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.lean_start_wait as start_wait
import scripts.verify_submission as verifier
from scripts.verification_errors import VerificationError

GiB = 1024**3
SOURCE = Path(start_wait.__file__).read_text(encoding="utf-8")
# The interpreter binary itself: a launcher that sets variables before starting
# Python (as some distributions install) would add them to what the stub sees.
PYTHON = Path(os.readlink("/proc/self/exe")) if sys.platform == "linux" else Path(sys.executable)

# The stand-in for the official compiler records what it was given, prints to
# both streams, and exits with the status (or the signal) it is asked for.
STUB = r'''
import json, os, signal, sys
with open(os.environ["STUB_RECORD"], "w") as stream:
    json.dump({"args": sys.argv[1:], "pid": os.getpid(),
               "stdin": sys.stdin.read()}, stream)
sys.stdout.write("lean stdout\n")
sys.stderr.write("lean stderr\n")
sys.stdout.flush()
if os.environ.get("STUB_SIGNAL"):
    os.kill(os.getpid(), int(os.environ["STUB_SIGNAL"]))
sys.exit(int(os.environ.get("STUB_EXIT", "0")))
'''


def meminfo(total_gib: float, available_gib: float) -> str:
    return (
        f"MemTotal:       {int(total_gib * 1024**2)} kB\n"
        "MemFree:        1 kB\n"
        f"MemAvailable:   {int(available_gib * 1024**2)} kB\n"
    )


class FakeClock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class ThresholdTests(unittest.TestCase):
    def test_threshold_keeps_twice_the_worst_file_free(self):
        for capacity in (16 * GiB, 30 * GiB, 32 * GiB, 61 * GiB, 64 * GiB, 120 * GiB):
            percent = start_wait.memory_limit_percent(capacity)
            if percent > start_wait.MEMORY_FLOOR_PERCENT:
                self.assertGreater(
                    capacity * (100 - percent) / 100, 2 * start_wait.WORST_FILE_RSS_BYTES
                )

    def test_small_runners_use_the_floor(self):
        self.assertEqual(start_wait.memory_limit_percent(8 * GiB), start_wait.MEMORY_FLOOR_PERCENT)

    def test_memory_high_bounds_capacity(self):
        total = 64 * GiB
        limit = start_wait.memory_limit_percent(32 * GiB)
        used = 32 * GiB * (limit + 1) // 100
        self.assertFalse(start_wait.must_wait(total, total - used, None))
        self.assertTrue(start_wait.must_wait(total, total - used, 32 * GiB))

    def test_headroom_below_memory_high_waits(self):
        # A memory.high far below the host total: within 2 GiB of it waits.
        self.assertTrue(start_wait.must_wait(200 * GiB, 200 * GiB - 99 * GiB, 100 * GiB))
        self.assertFalse(start_wait.must_wait(200 * GiB, 200 * GiB - 10 * GiB, 100 * GiB))


class WaitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.meminfo = self.directory / "meminfo"
        self.config = self.directory / "config.json"
        self.config.write_text(json.dumps({"memory_high_bytes": 30 * GiB}))
        self.time = FakeClock()

    def wait(self, **kwargs):
        return start_wait.wait_for_memory(
            meminfo=str(self.meminfo), config=str(self.config),
            sleep=self.time.sleep, clock=self.time.clock, **kwargs,
        )

    def test_spare_memory_starts_at_once_and_records_nothing(self):
        self.meminfo.write_text(meminfo(32, 28))
        self.assertIsNone(self.wait())
        self.assertEqual(self.time.sleeps, [])

    def test_waits_in_random_sleeps_until_memory_is_free(self):
        self.meminfo.write_text(meminfo(32, 2))
        free_after = 3

        def sleep(seconds):
            self.time.sleep(seconds)
            if len(self.time.sleeps) == free_after:
                self.meminfo.write_text(meminfo(32, 28))

        entry = start_wait.wait_for_memory(
            meminfo=str(self.meminfo), config=str(self.config), sleep=sleep, clock=self.time.clock,
        )
        self.assertEqual(entry["outcome"], "ready")
        self.assertEqual(entry["checks"], free_after + 1)
        self.assertAlmostEqual(entry["seconds"], sum(self.time.sleeps), places=2)
        for seconds in self.time.sleeps:
            self.assertGreaterEqual(seconds, start_wait.MIN_SLEEP_SECONDS)
            self.assertLessEqual(seconds, start_wait.MAX_SLEEP_SECONDS)

    def test_total_wait_is_bounded(self):
        self.meminfo.write_text(meminfo(32, 1))
        entry = self.wait(max_wait=30)
        self.assertEqual(entry["outcome"], "capped")
        self.assertEqual(entry["seconds"], 30)
        self.assertAlmostEqual(sum(self.time.sleeps), 30)

    def test_default_bound(self):
        self.meminfo.write_text(meminfo(32, 1))
        entry = self.wait()
        self.assertEqual(entry["outcome"], "capped")
        self.assertEqual(entry["seconds"], start_wait.MAX_WAIT_SECONDS)

    def test_unreadable_memory_never_waits(self):
        for content in (None, "", "MemTotal: 0 kB\nMemAvailable: 0 kB\n", "MemTotal: x kB\n"):
            with self.subTest(content=content):
                if content is None:
                    self.meminfo.unlink(missing_ok=True)
                else:
                    self.meminfo.write_text(content)
                entry = self.wait()
                self.assertEqual(entry["outcome"], "unreadable")
                self.assertEqual(self.time.sleeps, [])

    def test_missing_or_malformed_config_falls_back_to_host_memory(self):
        self.meminfo.write_text(meminfo(64, 40))
        for content in (None, "{", "[]", '{"memory_high_bytes": "1"}', '{"memory_high_bytes": 0}'):
            with self.subTest(content=content):
                if content is None:
                    self.config.unlink(missing_ok=True)
                else:
                    self.config.write_text(content)
                self.assertIsNone(self.wait())
        # The same reading waits under a 30 GiB memory.high.
        self.config.write_text(json.dumps({"memory_high_bytes": 30 * GiB}))
        self.assertEqual(self.wait(max_wait=3)["outcome"], "capped")


class RunningCompilerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = Path(directory.name)
        self.meminfo = self.proc / "meminfo.txt"
        self.time = FakeClock()

    def process(self, pid, argv):
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))

    def test_counts_only_compilers_lake_started(self):
        compiler = "/toolchain/bin/lean"
        self.process(10, [compiler, "A.lean", "-o", "A.olean"])
        self.process(11, [compiler, "--githash"])
        # A start still waiting: its argv[0] is the interpreter.
        self.process(12, ["/python", "-IS", compiler, "B.lean"])
        self.process(13, [compiler + "x", "C.lean"])
        self.process(14, ["/toolchain/bin/lake", "build"])
        self.process(os.getpid(), [compiler, "D.lean"])
        (self.proc / "15").mkdir()
        (self.proc / "self").mkdir()
        self.assertEqual(start_wait.running_compilers(compiler, str(self.proc), "/real/lean"), 2)
        # The executable decides where it can be read, whatever argv[0] says.
        (self.proc / "16").mkdir()
        (self.proc / "16" / "exe").symlink_to("/real/lean")
        (self.proc / "16" / "cmdline").write_bytes(b"")
        (self.proc / "12" / "exe").symlink_to("/python")
        self.assertEqual(start_wait.running_compilers(compiler, str(self.proc), "/real/lean"), 3)

    def test_unreadable_proc_counts_nothing(self):
        self.assertEqual(start_wait.count_running("/toolchain/bin/lean", str(self.proc / "none")), 0)
        self.assertEqual(start_wait.count_running(None, str(self.proc)), 0)

    def test_reservation_reason(self):
        limit = start_wait.memory_limit_percent(30 * GiB) * 30 * GiB / 100
        used = int(limit) - 3 * GiB
        total = 32 * GiB
        self.assertIsNone(start_wait.must_wait(total, total - used, 30 * GiB, 1))
        self.assertEqual(start_wait.must_wait(total, total - used, 30 * GiB, 2), "reservation")
        self.assertEqual(start_wait.must_wait(total, total - int(limit) - GiB, 30 * GiB, 0), "memory")

    def test_running_compilers_hold_a_start_back_until_they_finish(self):
        compiler = "/toolchain/bin/lean"
        config = self.proc / "config.json"
        config.write_text(json.dumps({"memory_high_bytes": 30 * GiB}))
        self.meminfo.write_text(meminfo(32, 22))
        for pid in range(20, 28):
            self.process(pid, [compiler, f"M{pid}.lean"])

        def sleep(seconds):
            self.time.sleep(seconds)
            if len(self.time.sleeps) == 2:
                for pid in range(20, 27):
                    (self.proc / str(pid) / "cmdline").write_bytes(b"")

        entry = start_wait.wait_for_memory(
            compiler=compiler, meminfo=str(self.meminfo), config=str(config), proc=str(self.proc),
            lean="/real/lean", sleep=sleep, clock=self.time.clock,
        )
        self.assertEqual(entry["outcome"], "ready")
        self.assertEqual(entry["reservation_checks"], 2)
        self.assertEqual(entry["running"], 8)

    def test_a_check_holds_the_lock_and_releases_it_while_sleeping(self):
        log = self.proc / "waits.jsonl"
        log.touch()
        config = self.proc / "config.json"
        config.write_text("{}")
        lock = start_wait.open_log(str(log))
        other = os.open(log, os.O_WRONLY)
        self.addCleanup(os.close, lock)
        self.addCleanup(os.close, other)

        def held():
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(other, fcntl.LOCK_UN)
            return False

        states = []

        def sleep(seconds):
            states.append(held())
            self.time.sleep(seconds)
            self.meminfo.write_text(meminfo(32, 28))

        self.meminfo.write_text(meminfo(32, 1))
        entry = start_wait.wait_for_memory(
            lock=lock, meminfo=str(self.meminfo), config=str(config), sleep=sleep,
            clock=self.time.clock,
        )
        self.assertEqual(entry["outcome"], "ready")
        self.assertEqual(states, [False])
        # Admitted: still held, until exec closes the close-on-exec descriptor.
        self.assertTrue(held())
        self.assertTrue(fcntl.fcntl(lock, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)


class MainTests(unittest.TestCase):
    def test_probes_never_wait(self):
        for probe in start_wait.PROBES:
            with self.subTest(probe=probe), mock.patch.object(start_wait, "exec_lean") as exec_lean:
                wait = mock.Mock(side_effect=AssertionError("probe waited"))
                start_wait.main(["/toolchain/bin/lean", *probe], lean="/real/lean", wait=wait)
                wait.assert_not_called()
                exec_lean.assert_called_once_with("/real/lean", ["/toolchain/bin/lean", *probe])

    def test_compiles_wait_then_exec_the_same_argv(self):
        argv = ["/toolchain/bin/lean", "A.lean", "-o", "A.olean", "--json", "", "a b"]
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(start_wait, "exec_lean") as exec_lean:
            log = Path(raw) / "waits.jsonl"
            log.touch()
            entry = {"outcome": "ready", "seconds": 4.5, "checks": 2}
            seen = {}

            def wait(**kwargs):
                seen.update(kwargs)
                return entry

            start_wait.main(argv, lean="/real/lean", log=str(log), wait=wait)
            exec_lean.assert_called_once_with("/real/lean", argv)
            self.assertEqual(json.loads(log.read_text()), entry)
            # The wait counts compilers by the path Lake ran, and locks the log.
            self.assertEqual(seen["compiler"], "/toolchain/bin/lean")
            self.assertIsInstance(seen["lock"], int)

    def test_a_failing_wait_still_starts_lean(self):
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(start_wait, "exec_lean") as exec_lean:
            log = Path(raw) / "waits.jsonl"
            log.touch()
            start_wait.main(["lean", "A.lean"], lean="/real/lean", log=str(log),
                            wait=mock.Mock(side_effect=RuntimeError("boom")))
            exec_lean.assert_called_once()
            self.assertEqual(json.loads(log.read_text())["outcome"], "unreadable")

    def test_an_unwritable_log_still_starts_lean(self):
        with mock.patch.object(start_wait, "exec_lean") as exec_lean:
            start_wait.main(["lean", "A.lean"], lean="/real/lean", log="/nonexistent/waits.jsonl",
                            wait=lambda **_: {"outcome": "ready", "seconds": 1, "checks": 2})
            exec_lean.assert_called_once()


@unittest.skipUnless(sys.platform == "linux", "the wrapper reads Linux /proc")
class ExecTests(unittest.TestCase):
    """Run the real wrapper file, as the sandbox does, in front of a stub compiler."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.real = self.directory / "toolchain" / "bin" / "lean"
        self.real.parent.mkdir(parents=True)
        # A shell first, so the ignored signals are read before Python ignores
        # SIGPIPE itself; `exec` keeps the process id.
        stub = self.directory / "stub.py"
        stub.write_text(STUB)
        self.real.write_text(
            "#!/bin/sh\n"
            f"{shutil.which('grep')} '^SigIgn:' /proc/$$/status > \"$STUB_RECORD.signals\"\n"
            f"{shutil.which('cat')} /proc/$$/environ > \"$STUB_RECORD.environ\"\n"
            f"exec {PYTHON} -I {stub} \"$@\"\n"
        )
        self.real.chmod(0o755)
        self.meminfo = self.directory / "meminfo"
        self.meminfo.write_text(meminfo(32, 28))
        self.log = self.directory / "waits.jsonl"
        self.log.touch()
        self.record = self.directory / "record.json"
        source = SOURCE
        for name, value in (
            ("LEAN", str(self.real)),
            ("CONFIG", str(self.directory / "config.json")),
            ("LOG", str(self.log)),
            ("MEMINFO", str(self.meminfo)),
        ):
            source, count = re.subn(rf'^{name} = .*$', f"{name} = {value!r}", source, flags=re.M)
            self.assertEqual(count, 1, name)
        source = re.sub(r"^MAX_WAIT_SECONDS = .*$", "MAX_WAIT_SECONDS = 3", source, flags=re.M)
        self.wrapper = self.directory / "wrapper" / "lean"
        self.wrapper.parent.mkdir()
        self.wrapper.write_text(f"#!{PYTHON} -IS\n{source}")
        self.wrapper.chmod(0o555)

    def run_wrapper(self, args, *, extra=None, **kwargs):
        environment = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C",  # The locale Python would otherwise coerce (PEP 538).
            "STUB_RECORD": str(self.record),
            "ODD": "spaces and \x01 control",
            **(extra or {}),
        }
        process = subprocess.Popen(
            [str(self.wrapper), *args], env=environment, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        stdout, stderr = process.communicate(b"from lake\n", timeout=60)
        recorded = json.loads(self.record.read_text())
        recorded["environ"] = Path(f"{self.record}.environ").read_bytes()
        recorded["ignored"] = int(Path(f"{self.record}.signals").read_text().split()[1], 16)
        # What the compiler sees when Lake starts it directly, without the wrapper.
        direct = subprocess.run(
            [str(self.real), *args], env=environment, input=b"from lake\n", capture_output=True,
            timeout=60,
        )
        expected = json.loads(self.record.read_text())
        expected["environ"] = Path(f"{self.record}.environ").read_bytes()
        self.assertEqual(
            expected["environ"],
            b"".join(f"{name}={value}\0".encode() for name, value in environment.items()),
        )
        self.assertEqual((direct.stdout, direct.stderr), (stdout, stderr))
        self.assertEqual(direct.returncode, process.returncode)
        self.assertEqual(expected["args"], recorded["args"])
        return process, stdout, stderr, recorded, expected["environ"]

    def test_arguments_environment_streams_and_status_pass_through(self):
        args = ["Mod.lean", "-o", "out dir/Mod.olean", "", "--json", "-DmaxHeartbeats=0", "é"]
        process, stdout, stderr, recorded, environ = self.run_wrapper(args, extra={"STUB_EXIT": "7"})
        self.assertEqual(process.returncode, 7)
        self.assertEqual(recorded["args"], args)
        self.assertEqual(recorded["environ"], environ)
        self.assertEqual(recorded["pid"], process.pid)
        self.assertEqual(recorded["stdin"], "from lake\n")
        self.assertEqual(stdout, b"lean stdout\n")
        self.assertEqual(stderr, b"lean stderr\n")
        # Python ignores both at startup; Lean must start with the defaults.
        for name in ("SIGPIPE", "SIGXFSZ"):
            self.assertFalse(recorded["ignored"] & (1 << (getattr(signal, name) - 1)), name)
        self.assertEqual(self.log.read_text(), "")

    def test_a_signal_reaches_the_parent(self):
        process, *_ = self.run_wrapper(["Mod.lean"], extra={"STUB_SIGNAL": str(int(signal.SIGTERM))})
        self.assertEqual(process.returncode, -signal.SIGTERM)

    def test_probes_bypass_a_full_machine(self):
        self.meminfo.write_text(meminfo(32, 0.5))
        process, stdout, _, recorded, _ = self.run_wrapper(["--version"])
        self.assertEqual(process.returncode, 0)
        self.assertEqual(recorded["args"], ["--version"])
        self.assertEqual(stdout, b"lean stdout\n")
        self.assertEqual(self.log.read_text(), "")

    def test_a_full_machine_delays_a_compile_then_runs_it_and_records_the_wait(self):
        self.meminfo.write_text(meminfo(32, 0.5))
        process, stdout, stderr, recorded, _ = self.run_wrapper(["Mod.lean"], extra={"STUB_EXIT": "3"})
        self.assertEqual(process.returncode, 3)
        self.assertEqual(recorded["args"], ["Mod.lean"])
        self.assertEqual((stdout, stderr), (b"lean stdout\n", b"lean stderr\n"))
        entry = json.loads(self.log.read_text())
        self.assertEqual(entry["outcome"], "capped")
        self.assertGreaterEqual(entry["seconds"], 3)

    def test_a_running_compiler_holds_a_start_on_the_reservation(self):
        # The interpreter binary stands in for the compiler, so the processes
        # whose executable it is (this test and `running`) count as compilers.
        source = SOURCE
        for name, value in (
            ("LEAN", str(PYTHON)), ("LOG", str(self.log)), ("MEMINFO", str(self.meminfo)),
            ("CONFIG", str(self.directory / "config.json")),
        ):
            source = re.sub(rf"^{name} = .*$", f"{name} = {value!r}", source, count=1, flags=re.M)
        source = re.sub(r"^MAX_WAIT_SECONDS = .*$", "MAX_WAIT_SECONDS = 3", source, flags=re.M)
        wrapper = self.directory / "reserving" / "lean"
        wrapper.parent.mkdir()
        wrapper.write_text(f"#!{PYTHON} -IS\n{source}")
        wrapper.chmod(0o555)
        running = subprocess.Popen(
            [str(wrapper), "-c", "import time; time.sleep(60)"], executable=str(PYTHON),
        )
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        # 18 of 32 GiB used: room for one compile, but not on top of a 2 GiB
        # reservation for each compiler already running.
        self.meminfo.write_text(meminfo(32, 14))
        result = subprocess.run([str(wrapper), "-c", "pass"], env={"PATH": "/usr/bin:/bin"}, timeout=60)
        self.assertEqual(result.returncode, 0)
        entry = json.loads(self.log.read_text())
        self.assertEqual(entry["outcome"], "capped")
        self.assertGreater(entry["reservation_checks"], 0)
        self.assertGreaterEqual(entry["running"], 2)

    def test_unreadable_memory_runs_at_once(self):
        self.meminfo.unlink()
        process, _, _, recorded, _ = self.run_wrapper(["Mod.lean"])
        self.assertEqual(process.returncode, 0)
        self.assertEqual(recorded["args"], ["Mod.lean"])
        self.assertEqual(json.loads(self.log.read_text())["outcome"], "unreadable")


class VerifierIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.prefix = self.directory / "toolchain"
        (self.prefix / "bin").mkdir(parents=True)
        self.lean = self.prefix / "bin" / "lean"
        self.lean.write_text("official compiler")

    def prepare(self):
        return verifier.prepare_lean_start_wait(
            self.directory / "lean-start-wait", lean_prefix=self.prefix, lean=self.lean,
            python=Path(sys.executable), memory_high_bytes=30 * GiB,
        )

    def test_prepared_wrapper_is_the_reviewed_source_behind_an_isolated_python(self):
        prepared = self.prepare()
        text = prepared.wrapper.read_text()
        self.assertEqual(text, f"#!{Path(sys.executable).resolve()} -IS\n{SOURCE}")
        self.assertEqual(prepared.wrapper.stat().st_mode & 0o777, 0o555)
        self.assertEqual(json.loads(prepared.config.read_text()), {"memory_high_bytes": 30 * GiB})
        self.assertEqual(prepared.log.read_text(), "")
        self.assertEqual(self.lean.read_text(), "official compiler")

    def test_only_a_toolchain_compiler_is_wrapped(self):
        other = self.directory / "lean"
        other.write_text("")
        with self.assertRaises(VerificationError):
            verifier.prepare_lean_start_wait(
                self.directory / "lean-start-wait", lean_prefix=self.prefix, lean=other,
                python=Path(sys.executable), memory_high_bytes=1,
            )

    def test_bwrap_overmounts_only_bin_lean_and_binds_the_toolchain_aside(self):
        prepared = self.prepare()
        common = dict(
            bwrap=Path("/usr/bin/bwrap"), writable_directories=[self.directory / "build"],
            readable_paths=[], executable_paths=[self.prefix], environment={"PATH": "/usr/bin"},
        )
        with mock.patch.object(verifier.shutil, "which", return_value="/usr/bin/env"):
            plain = verifier.bwrap_command(["lake", "build"], **common)
            wrapped = verifier.bwrap_command(["lake", "build"], lean_start_wait=prepared, **common)
        self.assertNotIn(start_wait.ROOT, " ".join(plain))
        self.assertEqual(prepared.bwrap_arguments(), [
            "--ro-bind", str(self.prefix), start_wait.TOOLCHAIN,
            "--ro-bind", str(prepared.config), start_wait.CONFIG,
            "--bind", str(prepared.log), start_wait.LOG,
            "--ro-bind", str(prepared.wrapper), str(self.lean),
        ])
        # The same policy, environment and command, with only these binds added
        # just before the root becomes read-only.
        remount = plain.index("--remount-ro")
        self.assertEqual(wrapped, [*plain[:remount], *prepared.bwrap_arguments(), *plain[remount:]])

    def test_only_the_solution_build_uses_the_wait(self):
        source = Path(verifier.__file__).read_text(encoding="utf-8")
        calls = re.findall(r"lean_start_wait=(?!lean_start_wait\b)\w+", source)
        self.assertEqual(calls, ["lean_start_wait=start_wait"])
        build = source.index('report["stage"] = "solution-build"')
        export = source.index('report["stage"] = "solution-export"')
        self.assertTrue(build < source.index("lean_start_wait=start_wait") < export)

    def test_summary(self):
        log = self.directory / "waits.jsonl"
        log.write_text("")
        self.assertIsNone(verifier.lean_start_wait_summary(log))
        lines = [
            {"outcome": "ready", "seconds": 4.25, "checks": 2},
            {"outcome": "ready", "seconds": 10.5, "checks": 4, "reservation_checks": 3, "running": 9},
            {"outcome": "capped", "seconds": 600, "checks": 150, "reservation_checks": "x"},
            {"outcome": "unreadable", "seconds": 0, "checks": 1, "error": "OSError"},
            {"outcome": "forged", "seconds": 5},
            {"outcome": "ready", "seconds": -5},
            {"outcome": "ready", "seconds": 10**9},
        ]
        log.write_text("".join(json.dumps(line) + "\n" for line in lines) + "not json\n\xff\n")
        self.assertEqual(
            verifier.lean_start_wait_summary(log),
            "Lean start-time memory wait: 3 Lean starts waited for memory, 614.8 s in total "
            "(longest 600.0 s); 1 of them waited on the 2 GiB reservation for each compiler "
            "already running; 1 reached the 600 s limit and started anyway; "
            "1 could not read memory use and started without waiting.",
        )
        self.assertIsNone(verifier.lean_start_wait_summary(self.directory / "missing"))


if __name__ == "__main__":
    unittest.main()
