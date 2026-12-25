import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.verification_profile import (
    PROFILE_PATH,
    VerificationProfileError,
    check_host,
    load_profile,
)


class VerificationProfileTests(unittest.TestCase):
    def test_hosted_profile_is_closed_and_current(self):
        profile = load_profile("palomar-standard-v1")
        self.assertEqual(profile["id"], "palomar-standard-v1")
        self.assertEqual(profile["runner"]["label"], "ubuntu-24.04")
        self.assertEqual(
            profile,
            json.loads(PROFILE_PATH.read_text(encoding="utf-8")),
        )

    def test_host_capacity_is_checked_before_candidate_execution(self):
        profile = load_profile()
        with tempfile.TemporaryDirectory() as temporary, mock.patch(
            "scripts.verification_profile.platform.machine", return_value="x86_64"
        ), mock.patch(
            "scripts.verification_profile.host_memory_bytes",
            return_value=profile["limits"]["minimum_host_memory_bytes"] - 1,
        ), self.assertRaisesRegex(VerificationProfileError, "profile requires"):
            check_host(profile, Path(temporary))

    def test_an_omitted_selection_follows_the_catalogue_default(self):
        from scripts.verification_profile import default_profile_id
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(load_profile()["id"], default_profile_id())
            catalogue = json.loads(Path("execution-profiles.json").read_text())
            self.assertEqual(default_profile_id(), catalogue["default"])

    def test_namespace_profile_and_the_hosted_profile_are_both_selectable(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            profile = load_profile("palomar-namespace-16x32-v1")
            self.assertEqual(profile["id"], "palomar-namespace-16x32-v1")
            self.assertEqual(profile["runner"]["provider"], "namespace")
            self.assertEqual(profile["runner"]["labels"][1], "namespace-features:container.privileged=true")
            self.assertEqual(profile["limits"]["execution_budget_seconds"], 19800)
            self.assertEqual(profile["limits"]["job_timeout_minutes"], 350)
            self.assertEqual(profile["limits"]["minimum_host_memory_bytes"], 28 * 1024**3)
            self.assertEqual(load_profile("palomar-standard-v1")["runner"]["provider"], "github-hosted")
            with self.assertRaisesRegex(VerificationProfileError, "not approved"):
                load_profile("arbitrary-runner")
        with mock.patch.dict("os.environ", {"PALOMAR_EXECUTION_PROFILE": "palomar-standard-v1"}):
            self.assertEqual(load_profile()["id"], "palomar-standard-v1")

    def test_larger_profile_requires_32_effective_cpus_and_64_gib_class_memory(self):
        profile = load_profile("palomar-namespace-32x64-v1")
        self.assertEqual(profile["limits"]["execution_budget_seconds"], 19800)
        self.assertEqual(profile["limits"]["minimum_host_memory_bytes"], 60 * 1024**3)
        self.assertIn("32x64", profile["runner"]["label"])
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch("scripts.verification_profile.platform.machine", return_value="x86_64"), \
             mock.patch("scripts.verification_profile.effective_cpu_count", return_value=16), \
             self.assertRaisesRegex(VerificationProfileError, "requires 32"):
            check_host(profile, Path(raw))

    def test_resolver_outputs_carry_the_render_timeout(self):
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw) / "out"
            subprocess.run(
                [sys.executable, "scripts/verification_profile.py", "--resolve",
                 "--profile", "palomar-standard-v1"],
                check=True, env={**os.environ, "GITHUB_OUTPUT": str(output)},
            )
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["timeout"], "350")
        self.assertEqual(values["render_timeout"], "360")
        self.assertEqual(values["budget"], "19800")

    def test_renders_inheriting_the_default_profile_run_on_the_8x16_runner(self):
        def resolve(profile):
            with tempfile.TemporaryDirectory() as raw:
                output = Path(raw) / "out"
                subprocess.run(
                    [sys.executable, "scripts/verification_profile.py", "--resolve",
                     "--render", "--profile", profile],
                    check=True, env={**os.environ, "GITHUB_OUTPUT": str(output)},
                )
                return dict(line.split("=", 1) for line in output.read_text().splitlines())

        values = resolve("palomar-namespace-16x32-v1")
        self.assertEqual(json.loads(values["labels"])[0],
                         "nscloud-ubuntu-24.04-amd64-8x16-with-features")
        # The request still names the inherited profile, and its timeout holds.
        self.assertEqual(values["profile"], "palomar-namespace-16x32-v1")
        self.assertEqual(values["render_timeout"], "360")
        larger = resolve("palomar-namespace-32x64-v1")
        self.assertEqual(json.loads(larger["labels"])[0],
                         "nscloud-ubuntu-24.04-amd64-32x64-with-features")
        hosted = resolve("palomar-standard-v1")
        self.assertEqual(hosted["profile"], "palomar-standard-v1")
        workflow = Path(".github/workflows/render-challenge.yml").read_text()
        self.assertIn("scripts/verification_profile.py --resolve --render", workflow)
        self.assertNotIn("--render", Path(".github/workflows/submission.yml").read_text())

    def test_aws_profile_is_operator_launched_large_memory_capacity(self):
        profile = load_profile("palomar-aws-r7i-16xlarge-v1")
        runner = profile["runner"]
        self.assertEqual(runner["provider"], "aws-self-hosted")
        # One unique label, the profile id: no Namespace or hosted label can match.
        self.assertEqual(runner["labels"], ["palomar-aws-r7i-16xlarge-v1"])
        self.assertEqual(runner["minimum_cpus"], 64)
        self.assertEqual(profile["limits"]["minimum_host_memory_bytes"], 480 * 1024**3)
        self.assertEqual(profile["limits"]["job_timeout_minutes"], 24 * 60)
        self.assertEqual(profile["limits"]["execution_budget_seconds"], 23 * 60 * 60)
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch("scripts.verification_profile.platform.machine", return_value="x86_64"), \
             mock.patch("scripts.verification_profile.effective_cpu_count", return_value=32), \
             self.assertRaisesRegex(VerificationProfileError, "requires 64"):
            check_host(profile, Path(raw))

    def test_aws_profile_resolves_only_for_a_dispatch_in_this_repository(self):
        from scripts.verification_profile import require_operator_dispatch
        aws = load_profile("palomar-aws-r7i-16xlarge-v1")
        dispatch = {"GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REPOSITORY": "PalomarRegistry/PalomarSubmission"}
        require_operator_dispatch(aws, dispatch)
        for name, environment in {
            "pull request": {**dispatch, "GITHUB_EVENT_NAME": "pull_request"},
            "pull request target": {**dispatch, "GITHUB_EVENT_NAME": "pull_request_target"},
            "push": {**dispatch, "GITHUB_EVENT_NAME": "push"},
            "schedule": {**dispatch, "GITHUB_EVENT_NAME": "schedule"},
            "foreign reusable caller": {**dispatch, "GITHUB_REPOSITORY": "someone/fork"},
            "no event": {},
        }.items():
            with self.subTest(name=name), self.assertRaisesRegex(VerificationProfileError, "operator-only"):
                require_operator_dispatch(aws, environment)
        # Namespace and hosted profiles are unaffected.
        require_operator_dispatch(load_profile("palomar-namespace-32x64-v1"), {})
        require_operator_dispatch(load_profile("palomar-standard-v1"), {})
        with tempfile.TemporaryDirectory() as raw:
            completed = subprocess.run(
                [sys.executable, "scripts/verification_profile.py", "--resolve",
                 "--profile", "palomar-aws-r7i-16xlarge-v1"],
                env={**os.environ, "GITHUB_OUTPUT": str(Path(raw) / "out"),
                     "GITHUB_EVENT_NAME": "pull_request",
                     "GITHUB_REPOSITORY": "PalomarRegistry/PalomarSubmission"},
                capture_output=True, text=True,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertFalse((Path(raw) / "out").exists())
            output = Path(raw) / "dispatched"
            subprocess.run(
                [sys.executable, "scripts/verification_profile.py", "--resolve",
                 "--profile", "palomar-aws-r7i-16xlarge-v1"],
                check=True, env={**os.environ, "GITHUB_OUTPUT": str(output), **dispatch},
            )
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(json.loads(values["labels"]), ["palomar-aws-r7i-16xlarge-v1"])
        self.assertEqual(values["timeout"], "1440")
        self.assertEqual(values["render_timeout"], "1450")
        self.assertEqual(values["budget"], "82800")

    def test_baif_profile_is_operator_provided_shared_capacity(self):
        from scripts.verification_profile import require_operator_dispatch
        identifier = "palomar-baif-c8a-48xlarge-v1"
        profile = load_profile(identifier)
        runner = profile["runner"]
        self.assertEqual(runner["provider"], "baif-self-hosted")
        self.assertEqual(runner["labels"], [identifier])
        # All of the shared host's CPUs, unpinned, and its 200 GiB slice ceiling.
        self.assertEqual(runner["minimum_cpus"], 192)
        self.assertEqual(profile["limits"]["minimum_host_memory_bytes"], 200 * 1024**3)
        self.assertEqual(profile["limits"]["job_timeout_minutes"], 24 * 60)
        self.assertEqual(profile["limits"]["execution_budget_seconds"], 23 * 60 * 60)
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch("scripts.verification_profile.platform.machine", return_value="x86_64"), \
             mock.patch("scripts.verification_profile.effective_cpu_count", return_value=191), \
             self.assertRaisesRegex(VerificationProfileError, "requires 192"):
            check_host(profile, Path(raw))
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch("scripts.verification_profile.platform.machine", return_value="x86_64"), \
             mock.patch("scripts.verification_profile.effective_cpu_count", return_value=192), \
             mock.patch("scripts.verification_profile.effective_memory_bytes",
                        return_value=200 * 1024**3 - 1), \
             self.assertRaisesRegex(VerificationProfileError, "memory bytes"):
            check_host(profile, Path(raw))
        dispatch = {"GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REPOSITORY": "PalomarRegistry/PalomarSubmission"}
        require_operator_dispatch(profile, dispatch)
        for name, environment in {
            "pull request": {**dispatch, "GITHUB_EVENT_NAME": "pull_request"},
            "push": {**dispatch, "GITHUB_EVENT_NAME": "push"},
            "foreign reusable caller": {**dispatch, "GITHUB_REPOSITORY": "someone/fork"},
        }.items():
            with self.subTest(name=name), self.assertRaisesRegex(VerificationProfileError, "operator-only"):
                require_operator_dispatch(profile, environment)
        with tempfile.TemporaryDirectory() as raw:
            output = Path(raw) / "dispatched"
            subprocess.run(
                [sys.executable, "scripts/verification_profile.py", "--resolve", "--profile", identifier],
                check=True, env={**os.environ, "GITHUB_OUTPUT": str(output), **dispatch},
            )
            values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(json.loads(values["labels"]), [identifier])
        self.assertEqual(values["provider"], "baif-self-hosted")
        self.assertEqual(values["timeout"], "1440")
        self.assertEqual(values["budget"], "82800")

    def test_baif_shared_profile_matches_the_default_namespace_tier(self):
        from scripts.verification_profile import require_operator_dispatch
        identifier = "palomar-baif-shared-16x32-v1"
        profile = load_profile(identifier)
        default = load_profile("palomar-namespace-16x32-v1")
        runner = profile["runner"]
        self.assertEqual(runner["provider"], "baif-self-hosted")
        # Its own label: neither the large BAIF profile nor a render takes its runners.
        self.assertEqual(runner["labels"], [identifier])
        self.assertEqual(runner["minimum_cpus"], 16)
        for limit in ("minimum_host_memory_bytes", "job_timeout_minutes", "execution_budget_seconds"):
            self.assertEqual(profile["limits"][limit], default["limits"][limit], limit)
        self.assertNotIn("solution_build_threads", profile["limits"])
        self.assertNotIn("con_ron_jobs", profile["limits"])
        with tempfile.TemporaryDirectory() as raw, \
             mock.patch("scripts.verification_profile.platform.machine", return_value="x86_64"), \
             mock.patch("scripts.verification_profile.effective_cpu_count", return_value=15), \
             self.assertRaisesRegex(VerificationProfileError, "requires 16"):
            check_host(profile, Path(raw))
        with self.assertRaisesRegex(VerificationProfileError, "operator-only"):
            require_operator_dispatch(profile, {"GITHUB_EVENT_NAME": "pull_request",
                                                "GITHUB_REPOSITORY": "PalomarRegistry/PalomarSubmission"})
        dispatch = {"GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REPOSITORY": "PalomarRegistry/PalomarSubmission"}
        for render, labels in ((False, [identifier]),
                               (True, ["nscloud-ubuntu-24.04-amd64-8x16-with-features",
                                       "namespace-features:container.privileged=true"])):
            with self.subTest(render=render), tempfile.TemporaryDirectory() as raw:
                output = Path(raw) / "dispatched"
                subprocess.run(
                    [sys.executable, "scripts/verification_profile.py", "--resolve", "--profile", identifier,
                     *(["--render"] if render else [])],
                    check=True, env={**os.environ, "GITHUB_OUTPUT": str(output), **dispatch},
                )
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(json.loads(values["labels"]), labels)
                self.assertEqual(values["profile"], identifier)
                self.assertEqual(values["timeout"], "350")

    def test_long_profile_budget_raises_the_per_phase_ceiling(self):
        code = (
            "from scripts import verify_submission as v; "
            "print(v.EXECUTION_BUDGET_SECONDS)"
        )
        ceilings = {}
        for profile in ("palomar-namespace-16x32-v1", "palomar-aws-r7i-16xlarge-v1"):
            ceilings[profile] = int(subprocess.run(
                [sys.executable, "-c", code], check=True, capture_output=True, text=True,
                env={**os.environ, "PALOMAR_EXECUTION_PROFILE": profile},
            ).stdout.strip())
        self.assertEqual(ceilings["palomar-namespace-16x32-v1"], 12 * 60 * 60)
        self.assertEqual(ceilings["palomar-aws-r7i-16xlarge-v1"], 82800)

    def test_trusted_downloads_follow_the_exported_budget(self):
        from scripts import trusted_download, trusted_git_fetch
        for module in (trusted_download, trusted_git_fetch):
            with self.subTest(module=module.__name__):
                with mock.patch.dict("os.environ", {}, clear=True):
                    self.assertEqual(module.job_budget_seconds(), 19800)
                with mock.patch.dict("os.environ", {"PALOMAR_EXECUTION_BUDGET_SECONDS": "82800"}):
                    self.assertEqual(module.job_budget_seconds(), 82800)

    def test_runner_hook_admits_exactly_the_profile_driven_dispatch_jobs(self):
        import re

        import yaml
        hook = Path("ops/aws-runner/job-started.sh").read_text()
        admitted = set(re.findall(r'"\$workflows/([a-z-]+\.yml)@refs/heads/main:([a-z_]+)"\)', hook))
        selecting = set()
        for path in Path(".github/workflows").glob("*.yml"):
            workflow = yaml.safe_load(path.read_text())
            triggers = workflow.get(True, workflow.get("on"))
            for name, job in workflow["jobs"].items():
                if job.get("runs-on") == "${{ fromJSON(needs.profile.outputs.labels) }}":
                    self.assertIn("workflow_dispatch", triggers, path.name)
                    selecting.add((path.name, name))
        self.assertEqual(admitted, selecting)
        self.assertIn('[[ "$event" == workflow_dispatch ]]', hook)
        self.assertIn('[[ "${GITHUB_REF:-}" == refs/heads/main ]]', hook)
        # A failed hook step does not stop later `if: always()` steps, so a
        # refusal must take the runner down before it returns.
        refuse = hook.split("refuse() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("pkill -KILL", refuse)
        self.assertIn("poweroff", refuse)
        self.assertNotIn("exit", refuse)

    def test_baif_runner_hook_admits_only_verify_and_render_dispatches(self):
        import re
        hook = Path("ops/baif-runner/job-started.sh").read_text()
        admitted = set(re.findall(r'"\$workflows/([a-z-]+\.yml)@refs/heads/main:([a-z_]+)"\)', hook))
        self.assertEqual(admitted, {("submission.yml", "verify"), ("render-challenge.yml", "render")})
        self.assertIn('[[ "$event" == workflow_dispatch ]]', hook)
        self.assertIn('[[ "${GITHUB_REF:-}" == refs/heads/main ]]', hook)
        # No root on a shared host: a refusal kills this user's runner instead
        # of powering anything off, and never returns.
        refuse = hook.split("refuse() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("pkill -KILL -u", refuse)
        self.assertNotIn("sudo", hook)
        self.assertNotIn("poweroff", hook)
        self.assertNotIn("exit", refuse)
        # The loop installs exactly this hook, and the host keeps the profile's ceiling.
        loop = Path("ops/baif-runner/loop.sh").read_text()
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/palomar-runner/job-started.sh", loop)
        setup = Path("ops/baif-runner/setup-host.sh").read_text()
        profile = load_profile("palomar-baif-c8a-48xlarge-v1")
        self.assertIn(f"LABEL={profile['id']}", setup)
        self.assertEqual(profile["limits"]["minimum_host_memory_bytes"], 200 * 1024**3)
        self.assertIn("MEMORY_MAX=200G", setup)

    def test_baif_shared_slot_hook_admits_only_verify_dispatches(self):
        import re
        hook = Path("ops/baif-runner/shared/job-started.sh").read_text()
        admitted = set(re.findall(r'"\$workflows/([a-z-]+\.yml)@refs/heads/main:([a-z_]+)"\)', hook))
        self.assertEqual(admitted, {("submission.yml", "verify")})
        self.assertIn('[[ "$event" == workflow_dispatch ]]', hook)
        self.assertIn('[[ "${GITHUB_REF:-}" == refs/heads/main ]]', hook)
        refuse = hook.split("refuse() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("pkill -KILL -u", refuse)
        self.assertNotIn("sudo", hook)
        self.assertNotIn("exit", refuse)
        # The slots run the shared label, under the slot hook, in the 16x32 tier's shape.
        lib = Path("ops/baif-runner/shared/lib.sh").read_text()
        self.assertIn("PS_LABEL=palomar-baif-shared-16x32-v1", lib)
        self.assertIn("ACTIONS_RUNNER_HOOK_JOB_STARTED=$PS_OPT/job-started.sh", lib)
        self.assertIn("PS_OPT=/opt/palomar-runner/shared", lib)
        setup = Path("ops/baif-runner/shared/setup-shared.sh").read_text()
        self.assertIn("MEMORY_MAX=32G", setup)
        floor = load_profile("palomar-baif-shared-16x32-v1")["limits"]["minimum_host_memory_bytes"]
        self.assertGreater(32 * 1024**3, floor)
        # A render never reaches a slot.
        catalogue = json.loads(Path("execution-profiles.json").read_text())
        self.assertEqual(catalogue["render"]["palomar-baif-shared-16x32-v1"], "palomar-namespace-8x16-v1")

    def test_only_the_baif_profile_caps_solution_build_threads(self):
        catalogue = json.loads(Path("execution-profiles.json").read_text())
        capped = {
            name for name, profile in catalogue["profiles"].items()
            if "solution_build_threads" in profile["limits"]
        }
        self.assertEqual(capped, {"palomar-baif-c8a-48xlarge-v1"})
        self.assertEqual(
            load_profile("palomar-baif-c8a-48xlarge-v1")["limits"]["solution_build_threads"], 32,
        )
        self.assertNotIn("solution_build_threads", load_profile("palomar-namespace-16x32-v1")["limits"])

    def test_con_ron_jobs_grow_with_profile_memory(self):
        catalogue = json.loads(Path("execution-profiles.json").read_text())
        jobs = {
            name: profile["limits"].get("con_ron_jobs", 2)
            for name, profile in catalogue["profiles"].items()
        }
        self.assertEqual(jobs, {
            "palomar-namespace-8x16-v1": 2,
            "palomar-namespace-16x32-v1": 2,
            "palomar-namespace-32x64-v1": 8,
            "palomar-aws-r7i-16xlarge-v1": 32,
            "palomar-baif-c8a-48xlarge-v1": 32,
            "palomar-baif-shared-16x32-v1": 2,
        })
        self.assertEqual(load_profile("palomar-baif-c8a-48xlarge-v1")["limits"]["con_ron_jobs"], 32)

    def test_catalogue_is_validated_by_shape(self):
        from scripts.verification_profile import load_catalogue
        good = json.loads(Path("execution-profiles.json").read_text())
        namespace = good["profiles"]["palomar-namespace-16x32-v1"]
        aws = good["profiles"]["palomar-aws-r7i-16xlarge-v1"]
        baif = good["profiles"]["palomar-baif-c8a-48xlarge-v1"]
        feature = "namespace-features:container.privileged=true"
        bad_cases = {
            "unknown default": {**good, "default": "palomar-other-v1"},
            "foreign label": {**good, "profiles": {"palomar-x-v1": {
                **namespace,
                "runner": {**namespace["runner"], "label": "ubuntu-24.04",
                           "labels": ["ubuntu-24.04", feature]},
            }}},
            "aws label differs from its id": {**good, "profiles": {"palomar-aws-other-v1": aws}},
            "aws with namespace feature": {**good, "profiles": {"palomar-aws-r7i-16xlarge-v1": {
                **aws, "runner": {**aws["runner"], "labels": [aws["runner"]["label"], feature]},
            }}},
            "aws without cpu floor": {**good, "profiles": {"palomar-aws-r7i-16xlarge-v1": {
                **aws, "runner": {k: v for k, v in aws["runner"].items() if k != "minimum_cpus"},
            }}},
            "aws as default": {**good, "default": "palomar-aws-r7i-16xlarge-v1"},
            "baif as default": {**good, "default": "palomar-baif-c8a-48xlarge-v1"},
            "baif label under the aws provider": {**good, "profiles": {"palomar-baif-c8a-48xlarge-v1": {
                **baif, "runner": {**baif["runner"], "provider": "aws-self-hosted"},
            }}},
            "aws label under the baif provider": {**good, "profiles": {"palomar-aws-r7i-16xlarge-v1": {
                **aws, "runner": {**aws["runner"], "provider": "baif-self-hosted"},
            }}},
            "unknown provider": {**good, "profiles": {"palomar-namespace-16x32-v1": {
                **namespace, "runner": {**namespace["runner"], "provider": "self-hosted"},
            }}},
            "render to operator capacity": {**good, "render": {
                "palomar-namespace-16x32-v1": "palomar-aws-r7i-16xlarge-v1",
            }},
            "render to an unknown profile": {**good, "render": {
                "palomar-namespace-16x32-v1": "palomar-namespace-4x8-v1",
            }},
            "render from the large baif profile": {**good, "render": {
                "palomar-baif-c8a-48xlarge-v1": "palomar-namespace-8x16-v1",
            }},
            "render from the shared baif profile to operator capacity": {**good, "render": {
                "palomar-baif-shared-16x32-v1": "palomar-baif-c8a-48xlarge-v1",
            }},
            "render from the hosted profile": {**good, "render": {
                "palomar-standard-v1": "palomar-namespace-8x16-v1",
            }},
            "render map is not an object": {**good, "render": ["palomar-namespace-8x16-v1"]},
            "unknown top-level key": {**good, "renders": {}},
            "budget over timeout": {**good, "profiles": {"palomar-namespace-16x32-v1": {
                **namespace,
                "limits": {"minimum_host_memory_bytes": 1, "job_timeout_minutes": 1,
                           "execution_budget_seconds": 61},
            }}},
            "unknown limit": {**good, "profiles": {"palomar-baif-c8a-48xlarge-v1": {
                **baif, "limits": {**baif["limits"], "solution_build_jobs": 32},
            }}},
            "zero thread cap": {**good, "profiles": {"palomar-baif-c8a-48xlarge-v1": {
                **baif, "limits": {**baif["limits"], "solution_build_threads": 0},
            }}},
            "thread cap is not an integer": {**good, "profiles": {"palomar-baif-c8a-48xlarge-v1": {
                **baif, "limits": {**baif["limits"], "solution_build_threads": "32"},
            }}},
            "zero con-ron jobs": {**good, "profiles": {"palomar-baif-c8a-48xlarge-v1": {
                **baif, "limits": {**baif["limits"], "con_ron_jobs": 0},
            }}},
        }
        load_catalogue()
        for name, catalogue in bad_cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as raw, \
                 mock.patch("scripts.verification_profile.CATALOGUE_PATH", Path(raw) / "c.json"):
                (Path(raw) / "c.json").write_text(json.dumps(catalogue))
                with self.assertRaises(VerificationProfileError):
                    load_catalogue()

    def test_effective_capacity_observes_parent_cgroup_limits(self):
        from scripts.verification_profile import effective_cpu_count, effective_memory_bytes
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            child = root / "child"
            child.mkdir()
            (root / "memory.max").write_text(str(32 * 1024**3))
            (child / "memory.max").write_text("max")
            (root / "cpu.max").write_text("1600000 100000")
            (child / "cpu.max").write_text("max 100000")
            with mock.patch("scripts.verification_profile.cgroup_directories", return_value=[child, root]), \
                 mock.patch("scripts.verification_profile.host_memory_bytes", return_value=128 * 1024**3), \
                 mock.patch("scripts.verification_profile.os.sched_getaffinity", return_value=set(range(64))):
                self.assertEqual(effective_memory_bytes(), 32 * 1024**3)
                self.assertEqual(effective_cpu_count(), 16)


if __name__ == "__main__":
    unittest.main()
