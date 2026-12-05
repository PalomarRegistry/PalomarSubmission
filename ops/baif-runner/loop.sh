#!/bin/bash
# Run Palomar's operator-provided runners on the BAIF machine, one job at a time (root;
# palomar-runner.service).
#
# For each spooled one-time runner configuration (oldest first; mint-jit.sh fills the spool
# from the operator's workstation): give the palomar-runner user a fresh home with a fresh copy
# of the runner, start that user's systemd user manager (the verifier asks it for a delegated
# cgroup scope), run the runner in a transient unit until it has run its one job, then stop the
# user manager, kill whatever the job left running and delete the home, temporary files and
# tool cache. With the spool empty the loop exits and the service stops, so nothing of
# Palomar's runs on the host between operator retries.
#
# This shares the host with the riemann-hypothesis runners (/opt/rh-runner) and touches none of
# their users, units, spools or files. Memory, swap and network limits for the job live on the
# palomar-runner user's slice (setup-host.sh), so they cover both the runner's unit and the
# scopes the user manager creates.
set -uo pipefail
U=palomar-runner
H=/home/$U
SPOOL=/var/lib/palomar-runner/spool
RUN=/run/palomar-runner
JOB_UNIT=palomar-runner-job
TOOL_CACHE=/opt/hostedtoolcache
MAX_AGE=$((20 * 3600))  # GitHub deletes a just-in-time runner that has not connected for a day.
uid=$(id -u "$U") || exit 1

log() { echo "$(date -u +%FT%TZ) $*"; }

wipe() {
  loginctl disable-linger "$U" 2>/dev/null || true
  systemctl stop "user@$uid.service" 2>/dev/null || true
  local pids
  pids=$(pgrep -u "$U" || true)
  if [ -n "$pids" ]; then
    # shellcheck disable=SC2086
    kill -KILL $pids 2>/dev/null || true
    sleep 1
  fi
  rm -rf --one-file-system "$H"
  install -d -m 0700 -o "$U" -g "$U" "$H"
  find "$TOOL_CACHE" -xdev -mindepth 1 -delete 2>/dev/null || true
  install -d -m 0755 -o "$U" -g "$U" "$TOOL_CACHE"
  find /dev/shm /tmp /var/tmp -xdev -user "$U" -delete 2>/dev/null || true
}

install -d -m 0700 -o root -g root "$RUN"
wipe
while true; do
  config=""
  # shellcheck disable=SC2010 # the names are checked by the pattern
  for f in $(ls -1 "$SPOOL" 2>/dev/null | grep -E '^[0-9]+-[0-9]+\.jit$' | sort -n); do
    created=${f%%-*}
    if [ $(( $(date +%s) - created )) -lt "$MAX_AGE" ]; then
      config=$SPOOL/$f
      break
    fi
    log "discarding stale configuration $f"
    rm -f "$SPOOL/$f"
  done
  if [ -z "$config" ]; then
    log "spool empty; stopping"
    exit 0
  fi
  name=$(basename "$config" .jit)
  # Use each configuration once, even if the runner fails to start.
  umask 077
  printf 'ACTIONS_RUNNER_INPUT_JITCONFIG=%s\n' "$(cat "$config")" > "$RUN/job.env"
  rm -f "$config"
  umask 022
  cp -a /opt/palomar-runner/actions-runner "$H/runner"
  chown -R "$U:$U" "$H/runner"
  loginctl enable-linger "$U"
  for _ in $(seq 60); do [ -S "/run/user/$uid/bus" ] && break; sleep 1; done
  if [ ! -S "/run/user/$uid/bus" ]; then
    log "user manager for $U did not start; dropping $name"
    rm -f "$RUN/job.env"
    wipe
    continue
  fi
  log "starting runner $name"
  # Unlike the riemann-hypothesis units this has no ProtectProc, ProtectKernelTunables or
  # ProtectKernelLogs: their /proc overmounts stop bubblewrap mounting a fresh /proc, and a hidden
  # PID 1 makes the verifier take its non-systemd path. /run/user/$uid (which ProtectHome hides)
  # is bound back for the user manager's bus.
  # Runs in the user's slice, under its memory ceiling. All CPUs, unpinned, shared with the
  # riemann-hypothesis runners. The OOM score makes the kernel end this job first if the host
  # as a whole runs short.
  systemd-run --unit="$JOB_UNIT" --slice="user-$uid.slice" --quiet --wait --collect \
    --uid="$U" --gid="$U" \
    -p WorkingDirectory="$H/runner" -p EnvironmentFile="$RUN/job.env" \
    -p Environment="HOME=$H" -p Environment="USER=$U" -p Environment="LANG=C.UTF-8" \
    -p Environment="PATH=/usr/local/bin:/usr/bin:/bin" \
    -p Environment="XDG_RUNTIME_DIR=/run/user/$uid" \
    -p Environment="DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus" \
    -p Environment="ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/palomar-runner/job-started.sh" \
    -p Environment="RUNNER_TOOL_CACHE=$TOOL_CACHE" -p Environment="AGENT_TOOLSDIRECTORY=$TOOL_CACHE" \
    -p Environment="ImageOS=ubuntu24" \
    -p PrivateTmp=yes -p NoNewPrivileges=yes -p ProtectSystem=strict \
    -p ProtectHome=tmpfs -p BindPaths="$H" -p BindPaths="/run/user/$uid" -p ReadWritePaths="$TOOL_CACHE" \
    -p InaccessiblePaths=/srv -p InaccessiblePaths=-/etc/rh-buildq \
    -p InaccessiblePaths=-/var/lib/rh-runner -p InaccessiblePaths=/var/lib/palomar-runner \
    -p PrivateDevices=yes -p ProtectKernelModules=yes -p ProtectClock=yes -p RestrictSUIDSGID=yes \
    -p IPAddressDeny="169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 fd00::/8 fe80::/10" \
    -p LimitNOFILE=1048576 -p LimitSTACK=infinity -p TasksMax=infinity -p OOMScoreAdjust=500 \
    -p KillMode=control-group -p RuntimeMaxSec=25h \
    -p StandardOutput=journal -p StandardError=journal \
    "$H/runner/run.sh"
  log "runner $name exited $?"
  rm -f "$RUN/job.env"
  wipe
done
