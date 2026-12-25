#!/bin/bash
# Set up (or update) Palomar's shared BAIF slots for the palomar-baif-shared-16x32-v1 profile.
# Run as root, from a copy of ops/baif-runner, after ../setup-host.sh (which installs the pinned
# runner, the packages and the large runner): `bash shared/setup-shared.sh`. It is idempotent and
# starts nothing: `ctl start` starts the slots, `ctl stop` stops them.
#
# Each slot is its own unprivileged user, palomar-shared-<n>, so a job can never see or signal
# another slot's processes or files, and the yield rule of the riemann-hypothesis tenant
# (grh-yield, which matches only the large runner's user and unit) does not fire for it. Nothing
# here reads, writes, stops or restarts anything of the other tenants or of the large runner.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ -x /opt/palomar-runner/actions-runner/run.sh ] || { echo "run ../setup-host.sh first" >&2; exit 1; }

# One slot per entry, <slot>:<cpuset>. Sixteen CPUs each on NUMA node 0, which overlaps the
# riemann-hypothesis trusted runners (pr1, pr2) and fork runners (f1, f2) and Tau Ceti's builds:
# those keep their cpusets and the kernel shares the CPUs by weight. Change only together with
# that tenant's owner; the profile needs at least 16 CPUs per slot.
SLOTS=${PALOMAR_SHARED_SLOTS:-"1:0-15 2:16-31 3:32-47 4:48-63"}
# The profile's minimum_host_memory_bytes (28 GiB) is below this, as on a 16x32 Namespace runner.
MEMORY_MAX=32G
# Each slot's home is a fresh image of this size per job (the profile's free-workspace floor is
# 20 GiB). The loop refuses to make one unless lib.sh's headroom stays free besides.
DISK_SIZE=${PALOMAR_SHARED_DISK_SIZE:-48G}
# Tasks per slot, for the host's PID space; the verifier's own supervisor caps the workload lower.
TASKS_MAX=65536

# shellcheck source=lib.sh
. "$here/lib.sh"

export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq --no-install-recommends e2fsprogs util-linux >/dev/null

install -d -m 0755 -o root -g root "$PS_OPT" "$PS_OPT/slots"
install -m 0644 -o root -g root "$here/lib.sh" "$PS_OPT/lib.sh"
install -m 0755 -o root -g root "$here/loop.sh" "$PS_OPT/loop.sh"
install -m 0755 -o root -g root "$here/ctl" "$PS_OPT/ctl"
install -m 0755 -o root -g root "$here/job-started.sh" "$PS_OPT/job-started.sh"
install -d -m 0700 -o root -g root "$PS_STATE" "$PS_STATE/images"
rm -f "$PS_OPT"/slots/*.env

deny4="" deny6=""
for d in $PS_DENY_NETS; do
  if [[ $d == *:* ]]; then deny6+=" $d"; else deny4+=" $d"; fi
done
wants=""
for entry in $SLOTS; do
  slot=${entry%%:*} cpus=${entry#*:}
  [[ $slot =~ ^[1-8]$ && $cpus =~ ^[0-9,-]+$ ]] || { echo "bad slot entry $entry" >&2; exit 1; }
  [ "$(ps_cpu_count "$cpus")" -ge 16 ] || { echo "slot $slot needs at least 16 CPUs" >&2; exit 1; }
  printf '# Palomar shared BAIF slot %s (setup-shared.sh).\nCPUS=%s\nMEMORY_MAX=%s\nDISK_SIZE=%s\n' \
    "$slot" "$cpus" "$MEMORY_MAX" "$DISK_SIZE" > "$PS_OPT/slots/$slot.env"
  U=palomar-shared-$slot
  H=/home/$U
  # The user: no sudo, no password, no other groups, no cron or at jobs.
  if ! id "$U" >/dev/null 2>&1; then
    useradd --create-home --home-dir "$H" --shell /bin/bash --user-group "$U"
  fi
  passwd -l "$U" >/dev/null
  chmod 0700 "$H"
  if id -nG "$U" | tr ' ' '\n' | grep -qvx "$U"; then
    echo "$U must not be in any group but its own" >&2; exit 1
  fi
  for f in /etc/cron.deny /etc/at.deny; do
    grep -qx "$U" "$f" 2>/dev/null || echo "$U" >> "$f"
  done
  uid=$(id -u "$U")
  install -d -m 0700 -o root -g root "$PS_STATE/$slot" "$PS_STATE/$slot/spool"

  # The user's slice holds the runner's unit (loop.sh) and the user manager whose scopes the
  # verifier runs in, so these bind both: the slot's CPUs, memory, no swap, tasks, and no
  # metadata service, private addresses or loopback.
  install -d -m 0755 "/etc/systemd/system/user-$uid.slice.d"
  cat > "/etc/systemd/system/user-$uid.slice.d/50-palomar-shared.conf" <<EOT
# Palomar shared BAIF slot $slot (PalomarSubmission ops/baif-runner/shared/setup-shared.sh).
[Slice]
AllowedCPUs=$cpus
MemoryMax=$MEMORY_MAX
MemorySwapMax=0
TasksMax=$TASKS_MAX
IPAddressDeny=$PS_DENY_NETS
IPAddressAllow=$PS_ALLOW_NETS
EOT
  install -d -m 0755 "/etc/systemd/system/user@$uid.service.d"
  cat > "/etc/systemd/system/user@$uid.service.d/50-palomar-shared.conf" <<EOT
# Palomar shared BAIF slot $slot (PalomarSubmission ops/baif-runner/shared/setup-shared.sh).
[Service]
OOMScoreAdjust=500
EOT

  # Bubblewrap's AppArmor profile for the one path this slot's job builds it at, granting only
  # `userns`, exactly what scripts/install_bwrap.sh would load.
  printf '%s\n' 'abi <abi/4.0>,' 'include <tunables/global>' \
    "profile palomar-shared-bwrap-$slot $H/runner/_work/_temp/bwrap-bin/bwrap flags=(unconfined) {" '  userns,' '}' \
    > "/etc/apparmor.d/palomar-shared-bwrap-$slot"
  apparmor_parser -r "/etc/apparmor.d/palomar-shared-bwrap-$slot"
  wants+=" palomar-shared-runner@$slot.service"
done

# The same addresses for every slot user's sockets, whichever cgroup they are in.
{
  echo '#!/bin/bash'
  echo 'set -e'
  for entry in $SLOTS; do
    uid=$(id -u "palomar-shared-${entry%%:*}")
    for a in $PS_ALLOW_NETS; do
      echo "iptables -C OUTPUT -d $a -m owner --uid-owner $uid -j ACCEPT 2>/dev/null || iptables -I OUTPUT -d $a -m owner --uid-owner $uid -j ACCEPT"
    done
    for d in $deny4; do
      echo "iptables -C OUTPUT -d $d -m owner --uid-owner $uid -j REJECT 2>/dev/null || iptables -A OUTPUT -d $d -m owner --uid-owner $uid -j REJECT"
    done
    for d in $deny6; do
      echo "ip6tables -C OUTPUT -d $d -m owner --uid-owner $uid -j REJECT 2>/dev/null || ip6tables -A OUTPUT -d $d -m owner --uid-owner $uid -j REJECT"
    done
  done
} > /usr/local/sbin/palomar-shared-firewall
chmod 0755 /usr/local/sbin/palomar-shared-firewall
cat > /etc/systemd/system/palomar-shared-firewall.service <<'EOT'
[Unit]
Description=Block the metadata service, private ranges and loopback for Palomar's shared slot users
Before=network-pre.target
Wants=network-pre.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/palomar-shared-firewall
[Install]
WantedBy=multi-user.target
EOT

cat > /etc/systemd/system/palomar-shared-runner@.service <<'EOT'
[Unit]
Description=Palomar shared BAIF slot %i (one ephemeral just-in-time runner per job)
After=network-online.target palomar-shared-firewall.service
Wants=network-online.target
Requires=palomar-shared-firewall.service
PartOf=palomar-shared-runner.target
StartLimitIntervalSec=0
[Service]
ExecStart=/opt/palomar-runner/shared/loop.sh %i
ExecStopPost=/opt/palomar-runner/shared/loop.sh --cleanup %i
Restart=always
RestartSec=30
TimeoutStopSec=120
KillMode=mixed
EOT
cat > /etc/systemd/system/palomar-shared-runner.target <<EOT
[Unit]
Description=Palomar shared BAIF slots (palomar-baif-shared-16x32-v1)
Wants=$wants
[Install]
WantedBy=multi-user.target
EOT

systemctl daemon-reload
systemctl enable --now palomar-shared-firewall.service
echo "set up shared slots: $SLOTS; memory $MEMORY_MAX, disk $DISK_SIZE each; not started (ctl start)"
