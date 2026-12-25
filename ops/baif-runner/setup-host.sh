#!/bin/bash
# Set up (or update) Palomar's operator-provided runner on the BAIF machine. Run as root, from a
# copy of this directory: `bash setup-host.sh`. It is idempotent and starts nothing: the runner
# loop starts when mint-jit.sh spools a configuration and stops when the spool is empty.
#
# The host is the CI host for leanprover-community/riemann-hypothesis (/opt/rh-runner,
# rh-runner@*.service, ghrunner-* users, /var/lib/rh-runner, /etc/rh-runner). Nothing here
# reads, writes, stops or restarts any of those; Palomar's runner has its own user, unit, spool,
# firewall rules, runner copy and hook.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
U=palomar-runner
H=/home/$U
LABEL=palomar-baif-c8a-48xlarge-v1
# The profile's minimum_host_memory_bytes is exactly this (200 GiB): the verifier sees it as
# memory.max on an ancestor cgroup.
MEMORY_MAX=200G
VERSION=2.338.2
SHA256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }

# Packages the workflows expect from a GitHub- or Namespace-hosted Ubuntu 24.04 image: a
# compiler and bubblewrap's build dependencies (preinstalled so the job needs no sudo), Git,
# curl and archive tools for elan, Lake and the Mathlib cache, and the libraries the prebuilt
# Ruby that ruby/setup-ruby installs links against. Installing them changes nothing the
# riemann-hypothesis runners rely on.
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  build-essential ca-certificates curl git jq unzip zip zstd xz-utils file \
  pkg-config meson ninja-build libcap-dev \
  libyaml-0-2 libyaml-dev libssl-dev libffi-dev zlib1g-dev libgmp-dev \
  python3 python3-venv apparmor dbus-user-session iptables >/dev/null

# The user: no sudo, no password, no other groups.
if ! id "$U" >/dev/null 2>&1; then
  useradd --create-home --home-dir "$H" --shell /bin/bash --user-group "$U"
fi
passwd -l "$U" >/dev/null
chmod 0700 "$H"
if id -nG "$U" | tr ' ' '\n' | grep -qvx "$U"; then
  echo "$U must not be in any group but its own" >&2; exit 1
fi
uid=$(id -u "$U")

# The pristine runner, owned by root. loop.sh copies it into the fresh home for each job.
install -d -m 0755 /opt/palomar-runner
if [ "$(cat /opt/palomar-runner/actions-runner/.version 2>/dev/null)" != "$VERSION" ]; then
  tmp=$(mktemp -d)
  curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/runner.tar.gz" \
    "https://github.com/actions/runner/releases/download/v$VERSION/actions-runner-linux-x64-$VERSION.tar.gz"
  echo "$SHA256  $tmp/runner.tar.gz" | sha256sum --check --quiet
  rm -rf /opt/palomar-runner/actions-runner.new
  mkdir /opt/palomar-runner/actions-runner.new
  tar -xzf "$tmp/runner.tar.gz" -C /opt/palomar-runner/actions-runner.new
  rm -f "$tmp/runner.tar.gz"
  rmdir "$tmp"
  /opt/palomar-runner/actions-runner.new/bin/installdependencies.sh >/dev/null
  echo "$VERSION" > /opt/palomar-runner/actions-runner.new/.version
  chown -R root:root /opt/palomar-runner/actions-runner.new
  chmod -R go-w /opt/palomar-runner/actions-runner.new
  rm -rf /opt/palomar-runner/actions-runner
  mv /opt/palomar-runner/actions-runner.new /opt/palomar-runner/actions-runner
fi
install -m 0755 -o root -g root "$here/loop.sh" /opt/palomar-runner/loop.sh
install -m 0755 -o root -g root "$here/job-started.sh" /opt/palomar-runner/job-started.sh
printf '%s\n' "$LABEL" > /opt/palomar-runner/label

# The spool of one-time runner configurations: root only.
install -d -m 0700 -o root -g root /var/lib/palomar-runner /var/lib/palomar-runner/spool
# setup-ruby's prebuilt Rubies are only relocatable to the hosted tool cache path. Nothing else
# on this host uses it; loop.sh empties it after every job.
install -d -m 0755 -o "$U" -g "$U" /opt/hostedtoolcache

# Bubblewrap's AppArmor profile (Ubuntu 24.04 restricts unprivileged user namespaces), exactly
# what scripts/install_bwrap.sh would load, for the one path the job builds bubblewrap at:
# RUNNER_TEMP/bwrap-bin/bwrap with RUNNER_TEMP=$H/runner/_work/_temp. It grants only `userns`.
printf '%s\n' 'abi <abi/4.0>,' 'include <tunables/global>' \
  "profile palomar-bwrap $H/runner/_work/_temp/bwrap-bin/bwrap flags=(unconfined) {" '  userns,' '}' \
  > /etc/apparmor.d/palomar-bwrap
apparmor_parser -r /etc/apparmor.d/palomar-bwrap

# The user's slice holds the runner's unit (loop.sh) and the user manager whose scopes the
# verifier runs in, so its limits bind both: the memory ceiling, no swap, and no metadata
# service or private addresses.
install -d -m 0755 "/etc/systemd/system/user-$uid.slice.d"
cat > "/etc/systemd/system/user-$uid.slice.d/50-palomar-runner.conf" <<EOT
# Palomar's BAIF runner (PalomarSubmission ops/baif-runner/setup-host.sh).
[Slice]
MemoryMax=$MEMORY_MAX
MemorySwapMax=0
IPAddressDeny=169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 fd00::/8 fe80::/10
EOT
# Processes the user manager starts get the job's OOM score too.
install -d -m 0755 "/etc/systemd/system/user@$uid.service.d"
cat > "/etc/systemd/system/user@$uid.service.d/50-palomar-runner.conf" <<EOT
# Palomar's BAIF runner (PalomarSubmission ops/baif-runner/setup-host.sh).
[Service]
OOMScoreAdjust=500
EOT


# The same addresses for the user's sockets, whichever cgroup they are in.
cat > /usr/local/sbin/palomar-runner-firewall <<EOT
#!/bin/bash
set -e
for d in 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10; do
  iptables -C OUTPUT -d \$d -m owner --uid-owner $uid -j REJECT 2>/dev/null || iptables -A OUTPUT -d \$d -m owner --uid-owner $uid -j REJECT
done
for d in fd00::/8 fe80::/10; do
  ip6tables -C OUTPUT -d \$d -m owner --uid-owner $uid -j REJECT 2>/dev/null || ip6tables -A OUTPUT -d \$d -m owner --uid-owner $uid -j REJECT
done
EOT
chmod 0755 /usr/local/sbin/palomar-runner-firewall
cat > /etc/systemd/system/palomar-runner-firewall.service <<EOT
[Unit]
Description=Block the metadata service and private ranges for uid $U
Before=network-pre.target palomar-runner.service
Wants=network-pre.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/palomar-runner-firewall
[Install]
WantedBy=multi-user.target
EOT

# No cron or at jobs for the runner user, so nothing outlives a job.
for f in /etc/cron.deny /etc/at.deny; do
  grep -qx "$U" "$f" 2>/dev/null || echo "$U" >> "$f"
done

# Started by mint-jit.sh, never enabled: it exits once the spool is empty.
cat > /etc/systemd/system/palomar-runner.service <<'EOT'
[Unit]
Description=Palomar operator-provided runner (one ephemeral job per spooled configuration)
After=network-online.target palomar-runner-firewall.service
Wants=network-online.target
Requires=palomar-runner-firewall.service
[Service]
ExecStart=/opt/palomar-runner/loop.sh
Restart=on-failure
RestartSec=10
EOT

# unattended-upgrades runs needrestart, which restarts every service using an upgraded
# library. Restarting the runner units kills the job in progress, possibly many hours in.
# Each runner is ephemeral, so the next job loads the new libraries anyway.
install -d -m 0755 /etc/needrestart/conf.d
cat > /etc/needrestart/conf.d/palomar-runner.conf <<'EOT'
# Palomar's BAIF runner (PalomarSubmission ops/baif-runner/setup-host.sh).
$nrconf{override_rc}{qr(^palomar-runner)} = 0;
EOT

systemctl daemon-reload
systemctl enable --now palomar-runner-firewall.service
echo "set up palomar-runner.service: runner $(cat /opt/palomar-runner/actions-runner/.version), user $U, uid $uid, label $LABEL, memory $MEMORY_MAX"
