#!/bin/bash
# Run one of Palomar's shared BAIF slots forever (root; palomar-shared-runner@<slot>.service).
#
#   loop.sh <slot>             the loop
#   loop.sh --cleanup <slot>   stop the slot's job unit and wipe the slot (ExecStopPost)
#
# For each job: take the oldest one-time runner configuration from the slot's spool (filled by
# `mint-jit.sh refill` on the operator's workstation; this host holds no GitHub credential), give
# the slot user a freshly made disk image as its home with a fresh copy of the pinned runner,
# start that user's systemd user manager (the verifier asks it for a delegated cgroup scope), and
# run the runner in a hardened transient unit until its one job ends. Then kill everything of the
# slot user and recreate the disk image. The runner's job-started hook (job-started.sh) admits
# only a server dispatch of submission.yml's verify job and kills the runner otherwise.
#
# While the large Palomar runner (palomar-runner.service) is active the slot starts no runner and
# stops an idle one; a job already running finishes. The loop enforces the job's time limit from
# the moment the job starts (the runner's Runner.Worker process appears), so an idle wait before
# the job does not count against it.
set -uo pipefail
# shellcheck source=lib.sh
. /opt/palomar-runner/shared/lib.sh

if [ "${1:-}" = --cleanup ]; then
  ps_load_slot "${2:-}" || exit 1
  rm -f "$RUN/job.env" "$RUN/current"
  ps_wipe
  exit 0
fi

ps_load_slot "${1:-}" || exit 1
uid=$(id -u "$U") || exit 1
install -d -m 0700 -o root -g root "$RUN" "$PS_STATE/$SLOT" "$SPOOL"
rm -f "$RUN/job.env" "$RUN/current"
ps_wipe || { ps_log "slot $SLOT: wipe failed"; exit 1; }
ps_log "slot $SLOT ready ($PS_LABEL, CPUs $CPUS, memory $MEMORY_MAX, disk $DISK_SIZE)"

take_config() {
  local f created now
  now=$(date +%s)
  # shellcheck disable=SC2010 # names are checked by the pattern
  for f in $(ls -1 "$SPOOL" 2>/dev/null | grep -E '^[0-9]+-palomar-baif-shared-[1-8]-[0-9]{8}T[0-9]{6}Z\.jit$' | sort -n); do
    created=${f%%-*}
    if [ $((now - created)) -lt "$PS_SPOOL_MAX_AGE" ]; then
      echo "$SPOOL/$f"
      return 0
    fi
    ps_log "slot $SLOT: discarding stale configuration $f" >&2
    rm -f "$SPOOL/$f"
  done
  return 1
}

while true; do
  if ps_big_job_active; then
    sleep 30
    continue
  fi
  config=$(take_config) || { sleep 5; continue; }
  name=$(basename "$config" .jit)
  name=${name#*-}
  if ! [[ $name =~ $PS_NAME_RE && $name == palomar-baif-shared-$SLOT-* ]]; then
    ps_log "slot $SLOT: dropping configuration for another slot: $name"
    rm -f "$config"
    continue
  fi
  # Use each configuration once, even if the runner fails to start.
  umask 077
  printf '%s\n' "$name" > "$RUN/current"
  printf 'ACTIONS_RUNNER_INPUT_JITCONFIG=%s\n' "$(tr -d '\n' < "$config")" > "$RUN/job.env"
  rm -f "$config"
  umask 022
  cp -a /opt/palomar-runner/actions-runner "$H/runner"
  chown -R "$U:$U" "$H/runner"
  loginctl enable-linger "$U"
  for _ in $(seq 60); do [ -S "/run/user/$uid/bus" ] && break; sleep 1; done
  if [ ! -S "/run/user/$uid/bus" ]; then
    ps_log "slot $SLOT: user manager for $U did not start; dropping $name"
    rm -f "$RUN/job.env"
    ps_wipe || exit 1
    rm -f "$RUN/current"
    continue
  fi
  mapfile -d '' props < <(ps_job_props)
  ps_log "slot $SLOT: starting runner $name"
  if ! systemd-run --unit="$JOB_UNIT" --slice="user-$uid.slice" --quiet --collect \
      --uid="$U" --gid="$U" "${props[@]}" "$H/runner/run.sh"; then
    ps_log "slot $SLOT: could not start $JOB_UNIT"
  fi
  started=$(date +%s)
  job_start=""
  while systemctl is-active --quiet "$JOB_UNIT"; do
    now=$(date +%s)
    if [ -z "$job_start" ]; then
      wpid=$(pgrep -o -u "$U" -f "^$H/runner/bin/Runner\.Worker" || true)
      if [ -n "$wpid" ]; then
        age=$(ps -o etimes= -p "$wpid" | tr -d ' ')
        job_start=$((now - ${age:-0}))
        ps_log "slot $SLOT: runner $name started a job"
      elif ps_big_job_active; then
        ps_log "slot $SLOT: the large runner is active; stopping idle runner $name"
        systemctl stop "$JOB_UNIT"
        break
      elif [ $((now - started)) -ge "$PS_IDLE_MAX" ]; then
        ps_log "slot $SLOT: runner $name idle for $PS_IDLE_MAX s; recycling"
        systemctl stop "$JOB_UNIT"
        break
      fi
    elif [ $((now - job_start)) -ge $((PS_JOB_MAX_MIN * 60)) ]; then
      ps_log "slot $SLOT: job of $name exceeded $PS_JOB_MAX_MIN min; killing"
      systemctl stop "$JOB_UNIT"
      break
    fi
    sleep 10
  done
  ps_log "slot $SLOT: runner $name finished${job_start:+ after $(( $(date +%s) - job_start )) s of job}"
  rm -f "$RUN/job.env"
  if ! ps_wipe; then
    ps_log "slot $SLOT: wipe failed; restarting the slot"
    exit 1
  fi
  rm -f "$RUN/current"
done
