# shellcheck shell=bash disable=SC2034
# Shared definitions for Palomar's shared BAIF slots (sourced by loop.sh and ctl; root only).
#
# Each slot is one unprivileged user (palomar-shared-<slot>) that runs one ephemeral
# just-in-time runner at a time for the palomar-baif-shared-16x32-v1 profile: 16 pinned CPUs,
# a 32 GiB ceiling and its own disk image, the same shape as the default Namespace tier.
# Nothing here reads, writes, stops or signals anything of the other tenants on this host
# (rh-runner*, ghrunner-*, grh*, lerunner-*, lean-eval-*, tcbuild, kernel-eval) or of the large
# Palomar runner (palomar-runner, palomar-runner.service), which it only checks for.

PS_OPT=/opt/palomar-runner/shared
PS_STATE=/var/lib/palomar-shared
PS_LABEL=palomar-baif-shared-16x32-v1
# Runner names minted by mint-jit.sh refill: palomar-baif-shared-<slot>-<UTC timestamp>.
PS_NAME_RE='^palomar-baif-shared-[1-8]-[0-9]{8}T[0-9]{6}Z$'
# Discard spooled configurations older than this: GitHub deletes a just-in-time runner that has
# not connected for a day.
PS_SPOOL_MAX_AGE=$((20 * 3600))
# Recycle a registered runner that has had no job for this long (fresh runner, fresh config).
PS_IDLE_MAX=$((20 * 3600))
# The profile's job timeout is 350 minutes; the loop kills a job this long after it started.
PS_JOB_MAX_MIN=360
# Instance metadata, private ranges and host loopback. Only systemd-resolved's stub stays
# reachable, for DNS. The same list is the per-uid firewall (setup-shared.sh).
PS_DENY_NETS="169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 127.0.0.0/8 ::1/128 fc00::/7 fe80::/10"
PS_ALLOW_NETS="127.0.0.53/32 127.0.0.54/32"
# Free space the images' file system keeps for the other tenants after a slot's image is made.
# LeanEval's own slots need about 200G free to recreate their images, so do not lower this
# without checking theirs.
PS_DISK_HEADROOM_G=200
# The large Palomar runner (ops/baif-runner/loop.sh). While it runs, the slots start no new
# runner and stop an idle one, so a 200 GiB job never shares the host with four more.
PS_BIG_UNIT=palomar-runner.service

ps_log() { echo "$(date -u +%FT%TZ) $*"; }

# Sets SLOT, U, H, SPOOL, RUN, IMG, JOB_UNIT, LOOP_UNIT and the slot's CPUS, MEMORY_MAX, DISK_SIZE.
ps_load_slot() {
  SLOT=$1
  [[ $SLOT =~ ^[1-8]$ && -r $PS_OPT/slots/$SLOT.env ]] || { echo "unknown slot '$SLOT'" >&2; return 1; }
  CPUS="" MEMORY_MAX="" DISK_SIZE=""
  # shellcheck disable=SC1090
  . "$PS_OPT/slots/$SLOT.env"
  [[ $CPUS =~ ^[0-9,-]+$ && $MEMORY_MAX =~ ^[0-9]+G$ && $DISK_SIZE =~ ^[0-9]+G$ ]] \
    || { echo "bad $SLOT.env" >&2; return 1; }
  U=palomar-shared-$SLOT
  H=/home/$U
  SPOOL=$PS_STATE/$SLOT/spool
  IMG=$PS_STATE/images/$SLOT.img
  RUN=/run/palomar-shared-$SLOT
  JOB_UNIT=palomar-shared-job-$SLOT.service
  LOOP_UNIT=palomar-shared-runner@$SLOT.service
}

ps_slots() {
  local f
  for f in "$PS_OPT"/slots/*.env; do
    [ -e "$f" ] || continue
    f=${f##*/}
    echo "${f%.env}"
  done
}

# The number of CPUs in a cpuset list such as 0-15,32.
ps_cpu_count() {
  local n=0 part
  for part in ${1//,/ }; do
    if [[ $part == *-* ]]; then n=$((n + ${part#*-} - ${part%-*} + 1)); else n=$((n + 1)); fi
  done
  echo "$n"
}

ps_big_job_active() { systemctl is-active --quiet "$PS_BIG_UNIT"; }

# systemd-run properties of a slot's job unit (after ps_load_slot). The runner and every process
# the job starts run in this unit, as the slot user, in the user's slice, whose drop-in
# (setup-shared.sh) carries the CPUs, memory, swap, task and address limits, so they also bind
# the scopes the slot user's manager hands the verifier.
#
# The large runner's settings, which were measured on this host, plus what LeanEval's slots use
# and bubblewrap tolerates. Not ProtectProc, ProtectKernelTunables or ProtectKernelLogs: their
# /proc overmounts stop bubblewrap mounting a fresh /proc, and a hidden PID 1 sends the verifier
# down its non-systemd path. /run/user/$uid (which ProtectHome hides) is bound back for the user
# manager's bus. The verifier's sandbox binds the visible host filesystem read-only, so the
# InaccessiblePaths list is what keeps other tenants' files out of its reach.
ps_job_props() {
  local uid
  uid=$(id -u "$U")
  local -a p=(
    -p "Description=Palomar shared BAIF job runner, slot $SLOT ($PS_LABEL)"
    -p "BindsTo=$LOOP_UNIT" -p "After=$LOOP_UNIT"
    -p "WorkingDirectory=$H/runner"
    -p "EnvironmentFile=$RUN/job.env"
    -p "Environment=HOME=$H" -p "Environment=USER=$U" -p "Environment=LANG=C.UTF-8"
    -p "Environment=PATH=/usr/local/bin:/usr/bin:/bin"
    -p "Environment=XDG_RUNTIME_DIR=/run/user/$uid"
    -p "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus"
    -p "Environment=ACTIONS_RUNNER_HOOK_JOB_STARTED=$PS_OPT/job-started.sh"
    -p "Environment=RUNNER_TOOL_CACHE=/opt/hostedtoolcache" -p "Environment=AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache"
    -p "Environment=ImageOS=ubuntu24"
    -p "OOMScoreAdjust=500" -p "OOMPolicy=continue"
    -p "LimitNOFILE=1048576" -p "LimitSTACK=infinity" -p "LimitCORE=0"
    # Filesystem: read-only system, other homes hidden, the slot's own disk image as home and as
    # /opt/hostedtoolcache (setup-ruby's prebuilt Rubies only work from that path; the large
    # runner's copy, which its loop empties, is never visible here).
    -p "ProtectSystem=strict" -p "ProtectHome=tmpfs" -p "BindPaths=$H" -p "BindPaths=/run/user/$uid"
    -p "BindPaths=$H/toolcache:/opt/hostedtoolcache"
    -p "PrivateTmp=yes" -p "TemporaryFileSystem=/run/lock:mode=1777"
    -p "InaccessiblePaths=/srv $PS_STATE /var/lib/palomar-runner -/etc/rh-buildq -/etc/rh-runner -/var/lib/rh-runner -/opt/rh-buildq -/opt/rh-runner -/var/lib/lean-eval-runner -/opt/lean-eval-runner -/var/lib/grh-yield -/root -/var/backups -/var/lib/private -/var/lib/cloud -/var/lib/amazon -/var/snap -/snap -/run/snapd.socket -/run/snapd-snap.socket -/run/lxd-installer.socket -/run/acpid.socket"
    -p "PrivateDevices=yes" -p "PrivateIPC=yes"
    # Not ProtectControlGroups: the verifier's supervisor writes to its delegated cgroup.
    -p "ProtectKernelModules=yes" -p "ProtectClock=yes"
    -p "NoNewPrivileges=yes" -p "RestrictSUIDSGID=yes" -p "LockPersonality=yes" -p "RestrictRealtime=yes"
    -p "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK"
    -p "IPAddressDeny=$PS_DENY_NETS" -p "IPAddressAllow=$PS_ALLOW_NETS"
    -p "KillMode=control-group" -p "SendSIGKILL=yes" -p "TimeoutStopSec=30"
    # Backstop only: loop.sh enforces PS_JOB_MAX_MIN from the moment the job starts.
    -p "RuntimeMaxSec=$((PS_IDLE_MAX + PS_JOB_MAX_MIN * 60 + 3600))"
    -p "StandardOutput=journal" -p "StandardError=journal"
    -p "LogRateLimitIntervalSec=30s" -p "LogRateLimitBurst=1000"
  )
  printf '%s\0' "${p[@]}"
}

# Kill everything the slot user runs, stop its user manager, recreate its disk image (a fresh,
# empty ext4 file system) and mount it as the home directory. Nothing of the previous job remains.
ps_wipe() {
  local avail need dev uid
  uid=$(id -u "$U")
  systemctl stop "$JOB_UNIT" 2>/dev/null || true
  systemctl reset-failed "$JOB_UNIT" 2>/dev/null || true
  loginctl disable-linger "$U" 2>/dev/null || true
  systemctl stop "user@$uid.service" 2>/dev/null || true
  # Anything of the uid outside the unit: kill(-1) sent as the slot user itself, so the kernel
  # lets it reach only that user's processes (no PID-reuse race with other tenants).
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -u "$U" >/dev/null || break
    setpriv --reuid="$U" --regid="$U" --clear-groups --no-new-privs /bin/kill -KILL -- -1 2>/dev/null || true
    sleep 1
  done
  if mountpoint -q "$H"; then
    umount "$H" 2>/dev/null || umount -l "$H"
  fi
  losetup -j "$IMG" -O NAME --noheadings 2>/dev/null | while read -r dev; do losetup -d "$dev" || true; done
  find /dev/shm /tmp /var/tmp -xdev -user "$U" -delete 2>/dev/null || true
  install -d -m 0700 -o root -g root "$PS_STATE/images"
  rm -f "$IMG"
  # Reserve the whole image up front (not sparse), and only with room to spare for the other
  # tenants, so a full slot can never fill the shared file system.
  avail=$(df -BG --output=avail "$PS_STATE/images" | tail -1 | tr -dc 0-9)
  need=$(( ${DISK_SIZE%G} + PS_DISK_HEADROOM_G ))
  if [ "$avail" -lt "$need" ]; then
    ps_log "slot $SLOT: only ${avail}G free, need ${need}G; not recreating the image"
    return 1
  fi
  install -m 0600 /dev/null "$IMG"
  fallocate -l "$DISK_SIZE" "$IMG" || { rm -f "$IMG"; return 1; }
  mkfs.ext4 -q -F -m 0 -O ^has_journal -E nodiscard,lazy_itable_init=1 -L "palomar-shared-$SLOT" "$IMG" || return 1
  install -d -m 0700 -o root -g root "$H"
  dev=$(losetup --find --show --nooverlap --direct-io=on "$IMG") || return 1
  mount -o nodev,nosuid,noatime "$dev" "$H" || { losetup -d "$dev"; return 1; }
  rmdir "$H/lost+found" 2>/dev/null || true
  chown "$U:$U" "$H"
  chmod 0700 "$H"
  install -d -m 0700 -o "$U" -g "$U" "$H/toolcache"
}
