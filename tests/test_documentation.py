import argparse
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import verify_submission
from scripts.submission_contract import (
    OPTIONAL_FIELDS,
    PROJECT_NAME_MAXIMUM,
    REPAIRABLE_FORMALIZATION_FIELDS,
)
from scripts.verification_errors import VerificationError

ROOT = Path(__file__).resolve().parent.parent
SECURITY = (ROOT / "SECURITY.md").read_text()
WORKFLOW_TEXT = (ROOT / ".github/workflows/submission.yml").read_text()
WORKFLOW = yaml.safe_load(WORKFLOW_TEXT)


def triggers(workflow):
    # PyYAML reads a bare `on:` key as the boolean True, so ask for both.
    return workflow.get("on", workflow.get(True))


class SecurityPolicyMatchesTheWorkflowTests(unittest.TestCase):
    """SECURITY.md invites a reader to check its description of the pipeline
    against the workflow file. That invitation is only worth making if the two
    are kept in agreement, and prose does not fail on its own."""

    def test_the_workflow_has_only_the_two_documented_triggers(self):
        self.assertEqual(
            set(triggers(WORKFLOW)), {"workflow_call", "workflow_dispatch"}
        )
        self.assertIn("`workflow_dispatch` and `workflow_call`", SECURITY)

    def test_documented_reusable_call_reaches_source_fetch(self):
        readme = (ROOT / "README.md").read_text()
        example = re.search(r"```yaml\n(.*?)```", readme, re.S).group(1)
        inputs = yaml.safe_load(example)["jobs"]["palomar-preflight"]["with"]
        inputs.update(repository="owner/repo", commit="a" * 40, pipeline_commit="b" * 40)
        self.assertEqual(inputs["execution_profile"], "palomar-standard-v1")
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            event = directory / "event.json"
            event.write_text(json.dumps({"inputs": inputs}))
            report = directory / "report.json"
            with patch.object(
                verify_submission, "clone_commit", side_effect=VerificationError("source fetch reached"),
            ) as clone, patch.dict(os.environ, {
                "PALOMAR_JOB_STARTED_AT": "1", "GITHUB_OUTPUT": str(directory / "outputs"),
            }), patch.object(verify_submission, "install_execution_deadline"):
                verify_submission.prepare(argparse.Namespace(
                    event=event, work_dir=directory / "work", output=report, licensee="/not-invoked",
                ))
            clone.assert_called_once()
            self.assertEqual(json.loads(report.read_text())["errors"], ["source fetch reached"])

    def test_profile_and_verification_jobs_only_read(self):
        self.assertEqual(list(WORKFLOW["jobs"]), ["profile", "verify"])
        self.assertEqual(WORKFLOW["jobs"]["verify"]["permissions"], {"contents": "read"})
        self.assertIn("There are two jobs: `profile`", SECURITY)
        self.assertIn("`contents: read`", SECURITY)

    def test_the_dispatch_carries_no_identity_and_no_review(self):
        # The outer inputs are only half of it: `options` is a JSON object, and
        # what may be in it is the allowlist the verifier enforces. A key added
        # there is a new thing the server can send, so the claim that none of
        # them is an identity or a review has to be rechecked when it changes.
        inputs = triggers(WORKFLOW)["workflow_dispatch"]["inputs"]
        self.assertEqual(
            sorted(inputs),
            ["commit", "execution_attempt", "execution_profile", "mode", "options",
             "repository", "request_id"],
        )
        self.assertEqual(
            sorted(OPTIONAL_FIELDS),
            [
                "authorization_evidence",
                "authorization_relationship",
                "comparator_config_path",
                "existing_id",
                "formalization_metadata_path",
                "project_path",
                "registry_correction",
            ],
        )
        self.assertIn("fixed `OPTIONAL_FIELDS`", SECURITY)
        self.assertIn("There is no\ninput for the submitter's GitHub identity", SECURITY)

    def test_the_documented_wall_clock_allowance_is_the_one_dispatched(self):
        # The verifier's own default is larger than what the workflow asks for,
        # so the number a reader can check is the one the resolved profile
        # hands the command line. Hosted and Namespace profiles grant one
        # allowance; each operator-launched profile documents its own.
        self.assertIn('--execution-budget-seconds "${{ needs.profile.outputs.budget }}"', WORKFLOW_TEXT)
        catalogue = json.loads((ROOT / "execution-profiles.json").read_text())
        hosted = json.loads((ROOT / "verification-profile.json").read_text())
        budgets = {hosted["limits"]["execution_budget_seconds"]}
        budgets.update(
            p["limits"]["execution_budget_seconds"] for p in catalogue["profiles"].values()
            if p["runner"]["provider"] == "namespace"
        )
        self.assertEqual(budgets, {19800}, "SECURITY.md documents one allowance for these profiles")
        self.assertIn("19,800 seconds", SECURITY)
        for identifier, profile in catalogue["profiles"].items():
            if profile["runner"]["provider"] in ("aws-self-hosted", "baif-self-hosted"):
                limits = profile["limits"]
                self.assertIn(f"`{identifier}`", SECURITY)
                self.assertIn(f"{limits['execution_budget_seconds']:,} seconds", SECURITY)
                self.assertIn(f"{limits['job_timeout_minutes']:,}-minute job", SECURITY)

    def test_standard_profile_matches_the_workflow(self):
        profile = json.loads((ROOT / "verification-profile.json").read_text())
        job = WORKFLOW["jobs"]["verify"]
        self.assertEqual(job["runs-on"], "${{ fromJSON(needs.profile.outputs.labels) }}")
        self.assertEqual(WORKFLOW["jobs"]["profile"]["runs-on"], profile["runner"]["label"])
        self.assertEqual(job["timeout-minutes"], "${{ fromJSON(needs.profile.outputs.timeout) }}")
        floor = json.loads((ROOT / "toolchains.json").read_text())["minimum"]
        self.assertEqual(profile["trusted_tools"]["toolchain_floor"], floor)
        self.assertIn(
            f"--bwrap-source-tag {profile['trusted_tools']['bwrap_source_tag']}", WORKFLOW_TEXT
        )
        self.assertIn("`palomar-standard-v1`", SECURITY)

    def test_the_only_output_is_the_bounded_report_artifact(self):
        uploads = [
            step
            for step in WORKFLOW["jobs"]["verify"]["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        self.assertEqual(len(uploads), 3)
        artifact_name = uploads[0]["with"]["name"]
        self.assertIn("preflight-report", artifact_name)
        self.assertIn("mechanical-report", artifact_name)
        self.assertIn("inputs.request_id", artifact_name)
        self.assertIn("uploads exactly one mode-specific artifact", SECURITY)

    def test_the_formalization_profile_names_the_canonical_repair_allowlist(self):
        profile = json.loads((ROOT / "formalization-profile.json").read_text())
        repairable = {
            field
            for field, presentation in profile["fields"].items()
            if presentation.get("repairable") is True
        }
        self.assertEqual(repairable, set(REPAIRABLE_FORMALIZATION_FIELDS))
        self.assertEqual(
            profile["fields"]["project.name"]["maximum"], PROJECT_NAME_MAXIMUM
        )


if __name__ == "__main__":
    unittest.main()
