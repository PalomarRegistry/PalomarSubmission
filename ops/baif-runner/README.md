# Operator-provided runner on the BAIF machine

This directory runs the runner for the operator-only
`palomar-baif-c8a-48xlarge-v1` execution profile on the BAIF machine (`ssh
rh-baif`), one job per spooled configuration. It serves the same projects as
[`ops/aws-runner`](../aws-runner/README.md): a submission that has already
failed on `palomar-namespace-32x64-v1`, or whose measured resource use rules
out both Namespace tiers. [`SECURITY.md`](../../SECURITY.md) ("The
operator-provided BAIF runner") states the containment and trigger model; this
file is the procedure.

- `setup-host.sh` (root, on the host) installs the packages the workflows
  expect, the `palomar-runner` user, the pinned Actions runner under
  `/opt/palomar-runner`, the job-started hook, bubblewrap's AppArmor profile,
  the user's slice limits, its firewall rules and `palomar-runner.service`. It
  is idempotent and starts no runner.
- `loop.sh` (`palomar-runner.service`) runs one ephemeral runner per
  configuration in `/var/lib/palomar-runner/spool`, oldest first, each in a
  fresh home with a fresh user manager, wiping the user after every job. With
  the spool empty it exits.
- `job-started.sh` is the runner's job-started hook. It refuses every job that
  is not a `workflow_dispatch` on `main` of `submission.yml` (`verify`) or
  `render-challenge.yml` (`render`) by killing the runner before any step
  starts.
- `mint-jit.sh` (on the operator's workstation) mints one just-in-time
  configuration with the operator's `gh` login, spools it on the host over
  `ssh` and starts the loop (`spool`); shows the loop, job unit, spool and
  registered runners (`status`); and deletes offline registrations
  (`cleanup`).

## Machine

The BAIF machine is an AWS c8a.48xlarge: 192 vCPU (two AMD EPYC 9R45 sockets,
one thread per core), 384 GiB (`MemTotal` about 371 GiB), Ubuntu 24.04, about
1.6 TiB free disk. It is the CI host for leanprover-community/riemann-hypothesis
(`/opt/rh-runner`: six `rh-pr-fork` runners at 40 GiB and three
`rh-pr-trusted` runners at 80 GiB, each pinned to a cpuset). Their measured use
is low, around 11 to 15 GiB and a load of about 10. Nothing here changes them:
Palomar has its own user, unit, spool, runner copy, hook and firewall rules, and
`loop.sh` signals only `palomar-runner` processes.

The profile's choices, and why:

- **CPUs: all 192, unpinned** (`minimum_cpus` 192). The riemann-hypothesis
  runners are pinned, mostly idle, and their jobs are short; an unpinned job
  uses whatever they leave. `lake build` scales with cores, while the
  comparator's kernel replay is mostly one thread, so pinning Palomar to a
  share would slow the build and not the comparator. Timings are therefore
  comparable with other runs only roughly.
- **Solution build: 32 Lean threads** (`solution_build_threads` 32, passed to
  that build alone as `LEAN_NUM_THREADS`). Lake runs one compiler per thread in
  the Lean runtime's pool, and each compiler sizes its own pool the same way, so
  uncapped the build runs 192 compilers of 192 threads each. Large projects'
  compilers reach 6 to 15 GB each, far past 200 GiB at that width; the slice
  then sits at its memory limit, throttled rather than killed, and makes almost
  no progress. 32 keeps the build well parallel inside the memory, alongside the
  start-time memory wait (`docs/lean-start-wait.md`). Every other stage keeps
  all 192 CPUs.
- **Memory: 200 GiB** (`MemoryMax=200G` on the `palomar-runner` user's slice,
  and `minimum_host_memory_bytes` exactly 200 GiB). That is more than three
  times the 64 GiB tier, and leaves about 170 GiB of physical memory for the
  riemann-hypothesis runners, roughly ten times what they use. Their own limits
  add up to 480 GiB, more than the machine has, so they rely on actual use
  being low either way; the Palomar job runs with `OOMScoreAdjust=500` so that
  if the host as a whole runs short the kernel ends it first. Swap is off for
  the slice. Do not raise the ceiling without checking their use and asking
  the machine's owner.
- **Time: a 1,440-minute job and an 82,800-second budget**, as on the AWS
  profile, inside the 24-hour lifetime of a job's `GITHUB_TOKEN`. The job unit
  has a 25-hour `RuntimeMaxSec` as a backstop.
- **Host upgrades**: `unattended-upgrades` runs `needrestart`, which restarts
  services that use an upgraded library. `setup-host.sh` excludes the
  `palomar-runner*` units, because a restart kills the job in progress. The
  user manager the verifier runs under is already excluded by needrestart's
  defaults.
- **Disk**: the job works in the runner's home on the root filesystem, which
  has far more than the profile's 20 GiB free-workspace floor.

There is no cost per run; the machine runs anyway.

## What the job user can and cannot do

`palomar-runner` has no sudo, no password, no other groups and no cron or at
jobs. The runner's unit has `NoNewPrivileges`, a read-only system except its
home and `/opt/hostedtoolcache`, other users' homes hidden, the
riemann-hypothesis spool and buildq credentials and Palomar's own spool
inaccessible, and no route to instance metadata or private addresses. A
lingering user manager is started for each job, because the verifier asks it
for a `Delegate=yes` scope (as on the hosted and AWS runners); its scopes are
outside the runner's unit, so the slice drop-in carries the memory, swap and
address limits and per-user `iptables` rules cover the addresses too. After
each job `loop.sh` disables lingering, stops the user manager, kills every
process the user owns, and deletes its home, its files in `/tmp`, `/var/tmp`
and `/dev/shm`, and the tool cache.

The two workflow steps that use root on disposable runners do not on this host:
`Free disk space` is skipped for the `baif-self-hosted` provider, and the
bubblewrap step installs `meson ninja-build libcap-dev pkg-config` only when
they are missing (here they are preinstalled). `setup-host.sh` loads
bubblewrap's AppArmor profile for the fixed path
`/home/palomar-runner/runner/_work/_temp/bwrap-bin/bwrap`, so
`scripts/install_bwrap.sh` finds user namespaces already working and loads
nothing.

Compatibility cold builds (`compatibility.yml`) are not admitted here.

## Procedure

Prerequisites: root `ssh` to the host as `rh-baif` (or set
`PALOMAR_BAIF_HOST`), and a `gh` login that can administer this repository's
runners.

1. Once, and after changing anything in this directory: copy it to the host and
   run `bash setup-host.sh` there as root.
2. Spool a runner for the job: `ops/baif-runner/mint-jit.sh spool`. The loop
   starts, registers the runner (it shows `online` in `mint-jit.sh status`) and
   waits for a job. A configuration unused for 20 hours is discarded.
3. Queue the verification from a PalomarServer checkout, as a Technical
   Maintainer (dry run first, then with `--apply`):

   ```bash
   node tools/retry-verification.mjs --id <submission-id> \
     --profile palomar-baif-c8a-48xlarge-v1 --reason "<why>"
   node tools/retry-verification.mjs --id <submission-id> \
     --profile palomar-baif-c8a-48xlarge-v1 --reason "<why>" --apply
   ```

   The server's dispatcher sends the `workflow_dispatch`; the `verify` job runs
   on the host. Run one submission at a time: the loop runs one job at a time,
   and a second queued job waits for its own configuration, which GitHub
   cancels after 24 hours in the queue.
4. Once mechanical verification passes, Reviewer dispatches
   `render-challenge.yml` with the same profile. Its `render` job waits for a
   runner: spool another configuration (step 2) when it is queued.
5. `mint-jit.sh status` should show the loop inactive, an empty spool and no
   `palomar-baif-` runners; `mint-jit.sh cleanup` removes any registration a
   killed runner left behind.

While a job runs, `mint-jit.sh status` shows the slice's current and peak
memory, and `journalctl -u palomar-runner -u palomar-runner-job` on the host
shows the loop and runner logs.

## Shared slots for routine verification (trial)

`shared/` runs up to four concurrent jobs of the `palomar-baif-shared-16x32-v1`
profile, the default Namespace tier's shape on this host: 16 pinned CPUs, a
32 GiB ceiling (the profile's floor is the 16x32 tier's 28 GiB) and a fresh
48 GiB disk image per job. The Submission Server routes a capped share of
routine verification to this label and moves a job that no slot has picked up
within a few minutes back to `palomar-namespace-16x32-v1`, so the slots never
have to be up for verification to proceed. Renders inheriting the profile run
on Namespace (the catalogue's render map), so they never take a slot.

- Each slot is its own user, `palomar-shared-<n>`, with its own home image,
  user slice (CPUs, memory, no swap, tasks, address filter), user manager,
  firewall rules, AppArmor profile for its bubblewrap path, spool
  (`/var/lib/palomar-shared/<n>/spool`) and unit
  (`palomar-shared-runner@<n>.service`, job unit `palomar-shared-job-<n>`).
  Slots cannot see each other's files or signal each other's processes.
- `shared/job-started.sh` admits only `submission.yml`'s `verify` job
  dispatched on `main`; everything else is refused as on the large runner.
- While `palomar-runner.service` (the large runner) is active the slots start
  no runner and stop an idle one, so a 200 GiB job never shares the host with
  four more; queued routine jobs fall back to Namespace meanwhile.
- The riemann-hypothesis yield rule (`grh-yield`) matches only the large
  runner's user and unit, so the slots do not stop that tenant's work. Their
  CPUs (0 to 63 by default) overlap its pinned runners and Tau Ceti's builds;
  the kernel shares them by weight.
- The workstation timer (`workstation/palomar-baif-refill.timer`) runs
  `mint-jit.sh refill` every minute: it asks the host which running slots have
  no runner (`shared/ctl need`, no GitHub request) and mints one configuration
  for each with the operator's `gh` login. The host still holds no GitHub
  credential.

Setup, once and after changing `shared/`: copy this directory to the host and
run `bash setup-host.sh`, then `bash shared/setup-shared.sh`, as root. Start
with `/opt/palomar-runner/shared/ctl start` on the host and enable the timer on
the workstation; `ctl status` shows each slot. The slot images need
`4 x 48 GiB` free besides the 200 GiB headroom the loop keeps for the other
tenants, so check `df -h /` first.

Stop: `/opt/palomar-runner/shared/ctl stop` on the host stops every slot at
once (a running job is killed) and keeps them stopped across reboots; disable
the workstation timer; and turn the Server's routing off (see PalomarServer's
operator notes). Jobs already queued for the label move to Namespace on the
Server's next reconciliation pass. `mint-jit.sh cleanup` removes the offline
registrations stopped slots leave behind.

## Maintenance

The runner is pinned (`VERSION` and `SHA256` in `setup-host.sh`, the same
release as the riemann-hypothesis runners). GitHub stops assigning jobs to a
runner more than 30 days behind the latest release, so bump the pin, with the
checksum from the release notes, and rerun `setup-host.sh` when a runner
registers but never receives its job.
