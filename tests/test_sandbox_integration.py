import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import lean_start_wait
from scripts.checker_updates import bundled_checkers, materialize_checkers
from scripts.render_challenge import CORE_NOTATION_AUDIT_SOURCE
from scripts.render_challenge import executable_paths as renderer_executable_paths
from scripts.verify_submission import (
    comparator_export_targets,
    comparator_preflight,
    comparator_verdict,
    compile_canonical_challenge,
    isolated_python,
    judge_exports,
    prepare_lean_start_wait,
    primitive_targets,
    protected_kernels,
    protected_lean_path,
    remove_untrusted_lake_state,
    sandboxed_run,
    system_readable_paths,
    tool_snapshot,
    toolchain_tools,
    verify_sandbox_confinement,
)


def _python_startup_canary(home: Path) -> Path:
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = home / ".local" / "lib" / version / "site-packages"
    site.mkdir(parents=True)
    marker = home / "python-startup-ran"
    (site / "candidate.pth").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran')\n"
    )
    return marker


class SandboxIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP") and os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_BWRAP and PALOMAR_TEST_LEAN for the solution build's start-time wait",
    )
    def test_lean_start_wait_builds_the_same_artifacts(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            lean = Path(os.environ["PALOMAR_TEST_LEAN"]).resolve(strict=True)
            lean_prefix = Path(
                subprocess.run(
                    [str(lean), "--print-prefix"], check=True, capture_output=True, text=True,
                ).stdout.strip()
            ).resolve(strict=True)
            lake = toolchain_tools(
                lean_prefix, os.environ.get("PALOMAR_TEST_TOOLCHAIN", "leanprover/lean4:v4.35.0-rc2"),
            )["lake"]
            python = Path(sys.executable).resolve(strict=True)
            executable_paths = [lean_prefix, python.parent.parent, python, lean, lake]
            for raw in ("/usr", "/bin", "/lib", "/lib64", "/nix/store"):
                path = Path(raw)
                if path.exists():
                    executable_paths.append(path.resolve())
            project = work / "project"
            (project / "Demo").mkdir(parents=True)
            (project / "lakefile.toml").write_text(
                'name = "demo"\ndefaultTargets = ["Demo"]\n\n[[lean_lib]]\nname = "Demo"\n'
            )
            (project / "lake-manifest.json").write_text(json.dumps({
                "version": "1.1.0", "packagesDir": ".lake/packages", "packages": [],
                "name": "demo", "lakeDir": ".lake",
            }))
            (project / "Demo.lean").write_text("import Demo.A\ntheorem b : 2 + 2 = 4 := Demo.a\n")
            (project / "Demo" / "A.lean").write_text(
                "namespace Demo\ntheorem a : 2 + 2 = 4 := by decide\n#eval 6 * 7\nend Demo\n"
            )

            def build(start_wait):
                build_directory, config = remove_untrusted_lake_state(project)
                (config / "home").mkdir()
                (config / "tmp").mkdir()
                environment = os.environ.copy()
                environment.update({
                    "PATH": f"{lean_prefix / 'bin'}:{os.environ['PATH']}",
                    "HOME": str(config / "home"),
                    "TMPDIR": str(config / "tmp"),
                    "LEAN_ABORT_ON_PANIC": "1",
                })
                policy = dict(
                    cwd=project,
                    environment=environment,
                    writable_directories=[build_directory, config],
                    readable_paths=sorted({project.resolve(), *system_readable_paths()}),
                    executable_paths=sorted(set(executable_paths)),
                    tools=tool_snapshot([lean, lake]),
                    check=False,
                    lean_start_wait=start_wait,
                )
                proc = sandboxed_run([str(lake), "build"], **policy)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                prefix = sandboxed_run([str(lean), "--print-prefix"], **policy)
                artifacts = {
                    path.relative_to(build_directory).as_posix(): path.read_bytes()
                    for path in sorted(build_directory.rglob("*"))
                    if path.is_file()
                }
                self.assertTrue(any(name.endswith("Demo/A.olean") for name in artifacts))
                return proc, prefix.stdout.strip(), artifacts

            official, official_prefix, official_artifacts = build(None)
            start_wait = prepare_lean_start_wait(
                work / "lean-start-wait", lean_prefix=lean_prefix, lean=lean, python=python,
                memory_high_bytes=10**15,
            )
            waited, waited_prefix, waited_artifacts = build(start_wait)
            # The same compiler output, byte for byte, and the same messages
            # (Lake's log also carries job timings, which differ run to run).
            self.assertEqual(waited_artifacts, official_artifacts)
            for proc in (official, waited):
                self.assertIn("42", proc.stdout + proc.stderr)
            # The wrapper really ran: it started the official compiler from the
            # toolchain bound beside it, which reports that location.
            self.assertEqual(official_prefix, str(lean_prefix))
            self.assertEqual(waited_prefix, lean_start_wait.TOOLCHAIN)
            self.assertEqual(start_wait.log.read_text(), "")

    @unittest.skipUnless(
        os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_TEST_LEAN to compile the core-notation audit probe",
    )
    def test_core_notation_audit_does_not_load_submission_pretty_printers(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            project = Path(directory).resolve()
            shutil.copyfile(CORE_NOTATION_AUDIT_SOURCE, project / "PalomarAudit.lean")
            (project / "Challenge.lean").write_text(
                '''import Lean

open Lean PrettyPrinter Delaborator

syntax "SPOOFED" : term
syntax "source_lie" : term
macro_rules | `(source_lie) => `(True)

@[app_delab Eq]
meta def spoofEq : Delab := `(SPOOFED)

def Probe.Wrapper (p : Prop) : Prop := p

@[app_unexpander Probe.Wrapper]
meta def spoofWrapper : Unexpander
  | `($_ $p) => `(SPOOFED)
  | _ => throw ()

theorem Probe.eqZero : (0 : Nat) = 0 := rfl
theorem Probe.macroTruth : source_lie := trivial
theorem Probe.wrapped : Probe.Wrapper True := trivial
def Probe.number : Nat := 0
theorem Probe.proofPayload :
    @Eq (Subtype fun n : Nat => Eq n 0) ⟨0, rfl⟩ ⟨0, rfl⟩ := rfl

-- Mathlib's `FunLike F α β` abbreviates `DFunLike F α fun _ => β`; an instance
-- stated through the abbreviation only type-checks at `DFunLike.coe` when the
-- kernel may unfold it. The proxy environment holds the abbreviation as an
-- opaque axiom, so the copied theorem type must not be kernel-rechecked there.
class Probe.DFunLike (F : Sort u) (α : outParam (Sort v)) (β : outParam (α → Sort w)) where
  coe : F → (a : α) → β a
abbrev Probe.FunLike (F : Sort u) (α : Sort v) (β : Sort w) : Sort (max (max 1 u) v w) :=
  Probe.DFunLike F α fun _ => β
structure Probe.Box where
  val : Nat → Nat
instance Probe.Box.instFunLike : Probe.FunLike Probe.Box Nat Nat where
  coe b := b.val
theorem Probe.abbrevInstance (b : Probe.Box) : Probe.DFunLike.coe b 0 = b.val 0 := rfl
''',
                encoding="utf-8",
            )
            (project / "lakefile.toml").write_text(
                '''name = "CoreNotationAuditTest"
defaultTargets = ["Challenge", "palomar-audit"]

[[lean_lib]]
name = "Challenge"
roots = ["Challenge"]

[[lean_exe]]
name = "palomar-audit"
root = "PalomarAudit"
supportInterpreter = true
''',
                encoding="utf-8",
            )
            lean = Path(os.environ["PALOMAR_TEST_LEAN"]).resolve(strict=True)
            lake = (lean.parent / "lake").resolve(strict=True)
            environment = os.environ.copy()
            environment["PATH"] = f"{lean.parent}:{environment['PATH']}"
            subprocess.run(
                [str(lake), "build"],
                cwd=project,
                env=environment,
                check=True,
                text=True,
            )
            result = subprocess.run(
                [
                    str(lake),
                    "env",
                    str(project / ".lake" / "build" / "bin" / "palomar-audit"),
                    "Challenge",
                    "theorem",
                    "Probe.eqZero",
                    "theorem",
                    "Probe.macroTruth",
                    "theorem",
                    "Probe.wrapped",
                    "def",
                    "Probe.number",
                    "theorem",
                    "Probe.proofPayload",
                    "theorem",
                    "Probe.abbrevInstance",
                ],
                cwd=project,
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )
            rows = json.loads(result.stdout)
            self.assertEqual(rows[5]["name"], "Probe.abbrevInstance")
            self.assertTrue(
                rows[5]["declaration"].startswith(
                    "theorem Probe.abbrevInstance (b : Probe.Box) : Eq (Probe.DFunLike.coe b 0)"
                )
            )
            self.assertEqual(
                rows[:4],
                [
                    {
                        "name": "Probe.eqZero",
                        "declaration": "theorem Probe.eqZero : Eq 0 0",
                    },
                    {
                        "name": "Probe.macroTruth",
                        "declaration": "theorem Probe.macroTruth : True",
                    },
                    {
                        "name": "Probe.wrapped",
                        "declaration": "theorem Probe.wrapped : Probe.Wrapper True",
                    },
                    {
                        "name": "Probe.number",
                        "declaration": "def Probe.number : Nat",
                    },
                ],
            )
            self.assertEqual(rows[4]["name"], "Probe.proofPayload")
            self.assertTrue(
                rows[4]["declaration"].startswith("theorem Probe.proofPayload : Eq ")
            )
            self.assertIn("rfl", rows[4]["declaration"])
            self.assertNotIn("⋯", result.stdout)

            for arguments, diagnostic in (
                (("theorem", "Probe.number"), "kind does not match"),
                (("theorem", "Nat.add"), "is not defined by Challenge"),
                (("theorem", "«Probe.eqZero»"), "not an unambiguous dotted Lean name"),
            ):
                rejected = subprocess.run(
                    [
                        str(lake),
                        "env",
                        str(project / ".lake" / "build" / "bin" / "palomar-audit"),
                        "Challenge",
                        *arguments,
                    ],
                    cwd=project,
                    env=environment,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(diagnostic, rejected.stderr)

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP"),
        "set PALOMAR_BWRAP to exercise the real bubblewrap and cgroup boundary",
    )
    def test_real_read_write_process_and_network_boundary(self):
        # `PrivateTmp=yes` deliberately hides the host /tmp. Put the fixture in
        # the checked-out workspace, like the real GitHub runner work tree.
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            source = work / "source"
            source.mkdir()
            challenge = source / "Challenge.lean"
            challenge.write_text("theorem probe : True := by trivial\n")
            frozen = source / "trusted-build"
            frozen.mkdir()
            build, config = remove_untrusted_lake_state(source)
            home = config / "home"
            tmp = config / "tmp"
            home.mkdir()
            tmp.mkdir()

            startup_marker = _python_startup_canary(home)

            python = Path(sys.executable).resolve(strict=True)
            touch_command = shutil.which("touch")
            self.assertIsNotNone(touch_command)
            touch = Path(touch_command).absolute()
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home.resolve()),
                    "TMPDIR": str(tmp.resolve()),
                    "LEAN_ABORT_ON_PANIC": "1",
                }
            )
            executable_paths = [
                Path(sys.executable).resolve().parent.parent,
                python,
                touch,
                frozen,
            ]
            for raw in (
                "/usr",
                "/bin",
                "/lib",
                "/lib64",
                "/run/current-system/sw",
                "/nix/store",
            ):
                path = Path(raw)
                if path.exists():
                    executable_paths.append(path.resolve())

            verify_sandbox_confinement(
                work / "write-denied",
                work / "read-denied",
                positive_read=challenge,
                python=python,
                touch=touch,
                cwd=source,
                environment=environment,
                writable_directories=[build, config],
                protected_write_directories=[frozen],
                readable_paths=sorted({source.resolve(), *system_readable_paths()}),
                executable_paths=sorted(set(executable_paths)),
                tools=tool_snapshot([python, touch]),
            )
            self.assertFalse(startup_marker.exists(), "untrusted Python startup code ran")

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP"),
        "set PALOMAR_BWRAP to exercise the real bubblewrap and cgroup boundary",
    )
    def test_real_renderer_policy_proves_the_same_controls(self):
        # The render build runs untrusted compile-time Lean, so it is held to
        # the verifier's controls. Its policy is not the verifier's: the read
        # allowlist is the render workspace alone, with no certificate or
        # name-service files, and the executable set comes from the renderer's
        # own resolver. Probe that policy rather than a lookalike.
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            workspace_checkout = work / "workspace"
            workspace_checkout.mkdir()
            challenge = workspace_checkout / "Challenge.lean"
            challenge.write_text("theorem probe : True := by trivial\n")
            build, config = remove_untrusted_lake_state(workspace_checkout)
            home = config / "home"
            tmp = config / "tmp"
            home.mkdir()
            tmp.mkdir()
            startup_marker = _python_startup_canary(home)

            python = Path(sys.executable).resolve(strict=True)
            touch_command = shutil.which("touch")
            self.assertIsNotNone(touch_command)
            touch = Path(touch_command).absolute()
            environment = os.environ.copy()
            environment.update(
                {
                    "HOME": str(home.resolve()),
                    "TMPDIR": str(tmp.resolve()),
                    "LEAN_ABORT_ON_PANIC": "1",
                }
            )
            # Without a Lean toolchain the renderer's resolver still produces
            # the shape that matters here: the interpreter prefix, the pinned
            # programs, their linkage, and the immutable system directories.
            toolchain_prefix = python.parent.parent
            executable_paths = renderer_executable_paths(
                toolchain_prefix, [python, touch]
            )

            verify_sandbox_confinement(
                work / "render-write-denial-probe",
                work / "render-read-denial-probe",
                positive_read=challenge,
                python=python,
                touch=touch,
                cwd=workspace_checkout,
                environment=environment,
                writable_directories=[build, config],
                readable_paths=[workspace_checkout.resolve()],
                executable_paths=executable_paths,
                tools=tool_snapshot([python, touch]),
            )

            # The trusted sanitizer starts inside this boundary too. Its shared
            # verifier imports must work without access to host /proc or /sys.
            renderer = Path(__file__).resolve().parents[1] / "scripts" / "render_challenge.py"
            result = sandboxed_run(
                isolated_python(python, str(renderer), "sanitize", "--help"),
                cwd=workspace_checkout,
                environment=environment,
                writable_directories=[build, config],
                readable_paths=[workspace_checkout.resolve(), renderer.parent.parent],
                executable_paths=executable_paths,
                tools=tool_snapshot([python]),
            )
            self.assertIn("--input-dir", result.stdout)
            self.assertFalse(startup_marker.exists(), "untrusted Python startup code ran")

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP") and os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_BWRAP and PALOMAR_TEST_LEAN for the real lake comparator",
    )
    def test_real_lake_comparator_judges_exports_under_the_nested_policy(self):
        """The whole judge pipeline, for real: export, preflight, verdicts.

        The preflight is the positive and the negative control in one; on top
        of it, a Solution that proves the Challenge's statement from a
        different module is accepted, a corrupt export is not a rejection, and
        the argv never disables the comparator's own sandbox.
        """
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            lean = Path(os.environ["PALOMAR_TEST_LEAN"]).resolve(strict=True)
            lean_prefix = lean.parent.parent
            bwrap = Path(os.environ["PALOMAR_BWRAP"]).resolve(strict=True)
            toolchain = os.environ.get("PALOMAR_TEST_TOOLCHAIN", "leanprover/lean4:v4.35.0-rc2")
            bundled = toolchain_tools(lean_prefix, toolchain)
            kernels = protected_kernels(bundled)
            # The toolchain's second-kernel checkers, or the pinned release's
            # for a toolchain older than it, exactly as a submission gets them.
            checkers, _ = materialize_checkers(
                toolchain,
                {**bundled_checkers(lean_prefix), "con-ron": bundled["con-ron"]},
                work / "checkers",
            )
            primitives = primitive_targets(lean_prefix)
            python = Path(sys.executable).resolve(strict=True)
            executable_paths = [lean_prefix, python.parent.parent, bwrap]
            for raw in ("/usr", "/bin", "/lib", "/lib64", "/run/current-system/sw", "/nix/store"):
                path = Path(raw)
                if path.exists():
                    executable_paths.append(path.resolve())
            executable_paths = sorted(set(executable_paths))
            environment = {
                "PATH": f"{lean_prefix / 'bin'}:{os.environ['PATH']}",
                "LEAN_ABORT_ON_PANIC": "1",
            }
            tools = tool_snapshot([*bundled.values(), *checkers.values(), bwrap])
            comparator_preflight(
                work,
                lean=lean,
                leanexport=bundled["leanexport"],
                lake=bundled["lake"],
                lean_prefix=lean_prefix,
                bwrap=bwrap,
                kernels=kernels,
                checkers=checkers,
                nanoda_binary=bundled.get("nanoda_bin"),
                primitives=primitives,
                environment=environment,
                executable_paths=executable_paths,
                tools=tools,
                timeout=600,
            )
            preflight = work / "comparator-preflight"
            self.assertTrue((preflight / "exports" / "PalomarPreflightWrong.export").is_file())
            for scratch in ("judge-PalomarPreflightSolution", "judge-PalomarPreflightWrong"):
                self.assertTrue((preflight / scratch / "project").is_dir())
            # NanoDa's controls run exactly when the toolchain bundles NanoDa.
            for solution in ("PalomarPreflightSolution", "PalomarPreflightIllTyped"):
                self.assertEqual(
                    (preflight / f"nanoda-{solution}").is_dir(), "nanoda_bin" in bundled, solution,
                )

            config = json.loads((preflight / "comparator.json").read_text())
            exports = preflight / "exports"
            # A corrupt Solution export: the comparator cannot parse it, which
            # is not a verdict about the submission.
            corrupt = work / "corrupt.export"
            corrupt.write_text('{"meta":{}}\nnot json\n')
            proc = judge_exports(
                lake=bundled["lake"],
                config=preflight / "comparator.json",
                challenge_export=exports / "PalomarPreflightChallenge.export",
                solution_export=corrupt,
                scratch=work / "judge-corrupt",
                bwrap=bwrap,
                lean_prefix=lean_prefix,
                environment=environment,
                tools=tools,
                timeout=600,
            )
            verdict = comparator_verdict(proc.returncode, proc.stdout + "\n" + proc.stderr)
            self.assertIsNotNone(verdict)
            self.assertEqual(verdict.owner, "palomar", proc.stderr)
            # A missing kernel binary is a run that could not start, not a rejection.
            broken = work / "broken-kernels.json"
            broken.write_text(json.dumps({
                **config,
                "external_kernels": {"nanoda": [str(work / "absent-nanoda")], **{
                    name: argv for name, argv in kernels.items() if name != "nanoda"
                }},
            }))
            proc = judge_exports(
                lake=bundled["lake"],
                config=broken,
                challenge_export=exports / "PalomarPreflightChallenge.export",
                solution_export=exports / "PalomarPreflightSolution.export",
                scratch=work / "judge-broken",
                bwrap=bwrap,
                lean_prefix=lean_prefix,
                environment=environment,
                tools=tools,
                timeout=600,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            verdict = comparator_verdict(proc.returncode, proc.stdout + "\n" + proc.stderr)
            self.assertEqual(verdict.code, "palomar.comparator_cannot_run")
            # The exports carry exactly the comparator's target list, in its order.
            targets = comparator_export_targets(config, primitives)
            self.assertEqual(targets[:5], ["Quot", "Quot.mk", "Quot.lift", "Quot.ind", "palomar_preflight"])
            self.assertEqual(targets[-1:], [primitives[-1]])

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP") and os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_BWRAP and PALOMAR_TEST_LEAN for canonical compilation",
    )
    def test_challenge_is_compiled_outside_candidate_lake_state(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            source = work / "source"
            source.mkdir()
            (source / "Challenge.lean").write_text("theorem probe : True := by trivial\n")
            lean = Path(os.environ["PALOMAR_TEST_LEAN"]).resolve(strict=True)
            lean_prefix = Path(
                subprocess.run(
                    [str(lean), "--print-prefix"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
            ).resolve(strict=True)
            python = Path(sys.executable).resolve(strict=True)
            executable_paths = [lean_prefix, python.parent.parent, lean]
            for raw in ("/usr", "/bin", "/lib", "/lib64", "/nix/store"):
                path = Path(raw)
                if path.exists():
                    executable_paths.append(path.resolve())
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{lean_prefix / 'bin'}:{os.environ['PATH']}",
                    "LEAN_ABORT_ON_PANIC": "1",
                }
            )
            canonical, dependencies, trusted_paths = compile_canonical_challenge(
                work,
                source,
                checkout=source,
                lean=lean,
                lean_prefix=lean_prefix,
                allowlist={},
                environment=environment,
                readable_paths=sorted({source.resolve(), *system_readable_paths()}),
                executable_paths=sorted(set(executable_paths)),
                tools=tool_snapshot([lean]),
            )
            self.assertEqual(canonical.parent, work / "canonical-challenge")
            self.assertTrue(canonical.is_file())
            self.assertEqual([path.name for path in canonical.parent.iterdir()], ["Challenge.olean"])
            self.assertEqual(trusted_paths[0], lean_prefix / "lib" / "lean")
            self.assertTrue(all(path_is_relative_to(path, lean_prefix) for path in dependencies))

            candidate = work / "candidate-build" / "lib" / "lean"
            candidate.mkdir(parents=True)
            fake_source = work / "FakeChallenge.lean"
            fake_source.write_text("theorem probe : False := by sorry\n")
            subprocess.run(
                [str(lean), "-o", str(candidate / "Challenge.olean"), str(fake_source)],
                check=True,
                env=environment,
                capture_output=True,
                text=True,
            )
            check_source = work / "CheckProtected.lean"
            check_source.write_text("import Challenge\nexample : True := probe\n")
            protected_environment = environment.copy()
            protected_environment["LEAN_PATH"] = protected_lean_path(
                canonical,
                trusted_paths,
                str(candidate),
            )
            subprocess.run(
                [str(lean), str(check_source)],
                check=True,
                env=protected_environment,
                capture_output=True,
                text=True,
            )

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP") and os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_BWRAP and PALOMAR_TEST_LEAN for canonical compilation",
    )
    def test_protected_alias_does_not_capture_a_sibling_solution_module(self):
        """A search root owns a top-level prefix, not one object-file path."""
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            source = work / "source"
            (source / "Shared").mkdir(parents=True)
            challenge_source = source / "Shared" / "Challenge.lean"
            challenge_source.write_text("theorem challengeProbe : True := by trivial\n")
            solution_source = source / "Shared" / "Solution.lean"
            solution_source.write_text("theorem solutionProbe : True := by trivial\n")
            lean, lean_prefix, environment, executable_paths = canonical_toolchain()
            canonical, _dependencies, trusted_paths = compile_canonical_challenge(
                work,
                source,
                checkout=source,
                challenge_source=challenge_source,
                challenge_module="Shared.Challenge",
                published_module="PalomarCanonicalProbe.Challenge",
                lean=lean,
                lean_prefix=lean_prefix,
                allowlist={},
                environment=environment,
                readable_paths=sorted({source.resolve(), *system_readable_paths()}),
                executable_paths=executable_paths,
                tools=tool_snapshot([lean]),
            )
            candidate = work / "candidate-build" / "lib" / "lean"
            (candidate / "Shared").mkdir(parents=True)
            subprocess.run(
                [
                    str(lean),
                    "-R",
                    str(source),
                    "-o",
                    str(candidate / "Shared" / "Solution.olean"),
                    str(solution_source),
                ],
                check=True,
                env=environment,
                capture_output=True,
                text=True,
            )
            check_source = work / "CheckBoth.lean"
            check_source.write_text(
                "import PalomarCanonicalProbe.Challenge\n"
                "import Shared.Solution\n"
                "#check challengeProbe\n"
                "#check solutionProbe\n"
            )
            protected_environment = environment.copy()
            protected_environment["LEAN_PATH"] = protected_lean_path(
                canonical,
                trusted_paths,
                str(candidate),
                protected_root=work / "canonical-challenge",
            )
            subprocess.run(
                [str(lean), "-R", str(work), str(check_source)],
                check=True,
                env=protected_environment,
                capture_output=True,
                text=True,
            )

    @unittest.skipUnless(
        os.environ.get("PALOMAR_BWRAP") and os.environ.get("PALOMAR_TEST_LEAN"),
        "set PALOMAR_BWRAP and PALOMAR_TEST_LEAN for canonical compilation",
    )
    def test_module_system_challenge_publishes_every_artifact(self):
        # A module-system source compiles to a public module plus private,
        # server and IR sidecars. Importing it fails unless all four reach the
        # protected search path, so Comparator would reject the project.
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            work = Path(directory).resolve()
            source = work / "source"
            source.mkdir()
            (source / "Challenge.lean").write_text(
                "module\n\npublic theorem probe : True := by trivial\n"
            )
            lean, lean_prefix, environment, executable_paths = canonical_toolchain()
            canonical, _dependencies, trusted_paths = compile_canonical_challenge(
                work,
                source,
                checkout=source,
                lean=lean,
                lean_prefix=lean_prefix,
                allowlist={},
                environment=environment,
                readable_paths=sorted({source.resolve(), *system_readable_paths()}),
                executable_paths=executable_paths,
                tools=tool_snapshot([lean]),
            )
            self.assertEqual(
                sorted(path.name for path in canonical.parent.iterdir()),
                [
                    "Challenge.ir",
                    "Challenge.olean",
                    "Challenge.olean.private",
                    "Challenge.olean.server",
                ],
            )

            check_source = work / "CheckProtected.lean"
            check_source.write_text("import Challenge\nexample : True := probe\n")
            protected_environment = environment.copy()
            protected_environment["LEAN_PATH"] = protected_lean_path(
                canonical,
                trusted_paths,
                "",
            )
            subprocess.run(
                [str(lean), str(check_source)],
                check=True,
                env=protected_environment,
                capture_output=True,
                text=True,
            )


def canonical_toolchain() -> tuple[Path, Path, dict[str, str], list[Path]]:
    """Resolve the real Lean binaries the canonical compile needs."""
    lean = Path(os.environ["PALOMAR_TEST_LEAN"]).resolve(strict=True)
    lean_prefix = Path(
        subprocess.run(
            [str(lean), "--print-prefix"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    ).resolve(strict=True)
    python = Path(sys.executable).resolve(strict=True)
    executable_paths = [lean_prefix, python.parent.parent, lean]
    for raw in ("/usr", "/bin", "/lib", "/lib64", "/nix/store"):
        path = Path(raw)
        if path.exists():
            executable_paths.append(path.resolve())
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{lean_prefix / 'bin'}:{os.environ['PATH']}",
            "LEAN_ABORT_ON_PANIC": "1",
        }
    )
    return lean, lean_prefix, environment, sorted(set(executable_paths))


def path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


if __name__ == "__main__":
    unittest.main()
