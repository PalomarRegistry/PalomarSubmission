#!/usr/bin/env bash
# Operator tool for Palomar's runner on the BAIF machine. Runs on the operator's workstation.
#
#   mint-jit.sh spool     mint one just-in-time runner configuration and spool it on the host,
#                         then start the host's runner loop; one configuration runs one job
#   mint-jit.sh status    show the host's loop, job unit and spool, and registered runners
#   mint-jit.sh cleanup   delete offline runner registrations that carry the BAIF label
#
# GitHub: the authenticated `gh` account must be able to administer
# PalomarRegistry/PalomarSubmission runners. Host: `ssh` as root to PALOMAR_BAIF_HOST
# (default rh-baif). No registration token or other long-lived credential reaches the host: the
# configuration registers exactly one ephemeral runner, and it travels on ssh's standard input.
set -euo pipefail

REPOSITORY=PalomarRegistry/PalomarSubmission
LABEL=palomar-baif-c8a-48xlarge-v1
HOST="${PALOMAR_BAIF_HOST:-rh-baif}"

die() { echo "mint-jit: $*" >&2; exit 1; }

spool() {
  ssh "$HOST" test -x /opt/palomar-runner/loop.sh || die "run setup-host.sh on $HOST first"
  local name jit
  name="$LABEL-$(date -u +%Y%m%dT%H%M%SZ)"
  # A just-in-time configuration registers exactly one ephemeral runner with exactly this label.
  # Unlike a registration token it cannot enrol further runners.
  jit=$(gh api -X POST "repos/$REPOSITORY/actions/runners/generate-jitconfig" \
    -f name="$name" -F runner_group_id=1 -f "labels[]=$LABEL" -f work_folder=_work \
    --jq .encoded_jit_config)
  [[ -n "$jit" ]] || die "GitHub returned no configuration"
  # The file name starts with its creation time, which the loop uses to skip stale ones.
  printf '%s' "$jit" | ssh "$HOST" 'set -e; umask 077
    f=/var/lib/palomar-runner/spool/$(date +%s)-$$.jit
    cat > "$f.tmp"; mv "$f.tmp" "$f"
    systemctl start palomar-runner.service'
  unset jit
  echo "spooled $name on $HOST"
}

status() {
  # shellcheck disable=SC2016 # expanded on the host
  ssh "$HOST" 'systemctl is-active palomar-runner.service palomar-runner-job.service || true
    ls -1 /var/lib/palomar-runner/spool
    systemctl show palomar-runner-job.service -p MemoryCurrent -p MemoryPeak 2>/dev/null || true
    uid=$(id -u palomar-runner); systemctl show "user-$uid.slice" -p MemoryCurrent -p MemoryPeak -p MemoryMax'
  gh api "repos/$REPOSITORY/actions/runners" \
    --jq ".runners[] | select(.name | startswith(\"palomar-baif-\")) | {id,name,status,busy}"
}

cleanup() {
  local ids
  ids=$(gh api "repos/$REPOSITORY/actions/runners" \
    --jq '.runners[] | select((.name | startswith("palomar-baif-")) and .status == "offline") | .id')
  for id in $ids; do
    if gh api -X DELETE "repos/$REPOSITORY/actions/runners/$id" >/dev/null 2>&1; then
      echo "deleted offline runner $id"
    else
      echo "runner $id is still marked busy; rerun cleanup later"
    fi
  done
}

case "${1:-}" in
  spool) spool ;;
  status) status ;;
  cleanup) cleanup ;;
  *) sed -n '2,12p' "$0" >&2; exit 2 ;;
esac
