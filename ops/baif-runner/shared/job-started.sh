#!/usr/bin/env bash
# Job-started hook for Palomar's shared BAIF slots (palomar-baif-shared-16x32-v1).
#
# The runner calls this (ACTIONS_RUNNER_HOOK_JOB_STARTED) after GitHub assigns it a job and before
# the job's first step. It lives on the host (/opt/palomar-runner/shared, root-owned), outside
# anything a pull request can edit, and admits only the Submission Server's dispatch of
# submission.yml's verify job on main. Renders never come here: the catalogue's render map sends
# a render inheriting this profile to Namespace. A pull_request, push, schedule or branch
# dispatch that names the label is refused even if it rewrote every workflow and the catalogue
# in its own tree.
#
# Refusing must not merely fail this step: the runner treats the hook as a step with an always()
# condition and still evaluates the job's later steps, so an `if: always()` step would run. A
# refusal therefore kills the runner's own processes (they belong to this same unprivileged
# user) before this script returns, and no step of the refused job ever starts. loop.sh then
# wipes the slot as after any job.
set -euo pipefail

repository=PalomarRegistry/PalomarSubmission
workflows="$repository/.github/workflows"
event="${GITHUB_EVENT_NAME:-}"
workflow_ref="${GITHUB_WORKFLOW_REF:-}"
job="${GITHUB_JOB:-}"

refuse() {
  echo "::error::Palomar shared BAIF slot refused this job: $1 (event=$event repository=${GITHUB_REPOSITORY:-} workflow_ref=$workflow_ref job=$job)" >&2
  /usr/bin/pkill -KILL -u "$(id -u)" -f "$HOME/runner/bin/Runner\.(Worker|Listener)" || true
  sleep infinity
}

[[ "$event" == workflow_dispatch ]] || refuse "only workflow_dispatch may use this runner"
[[ "${GITHUB_REPOSITORY:-}" == "$repository" ]] || refuse "foreign repository"
[[ "${GITHUB_REF:-}" == refs/heads/main ]] || refuse "only the main branch may use this runner"
case "$workflow_ref:$job" in
  "$workflows/submission.yml@refs/heads/main:verify") ;;
  *) refuse "workflow and job are not approved for this runner" ;;
esac
echo "Palomar shared BAIF slot accepted $workflow_ref job $job"
