# Lean start-time memory wait

Generated projects with about a thousand modules can run the Solution build out
of memory. Lake starts as many compilers as the runner has CPUs, and when many
large modules run together their combined memory passes the phase's 98% ceiling,
so the cgroup supervisor kills the build. The Solution build therefore starts
each Lean compiler behind a short wait, ported from TauCeti's Lean wrapper
(the `tauceti-lean` script in TauCetiWorker), that holds a new compiler back while
memory is nearly full.

## What it does

[`scripts/lean_start_wait.py`](../scripts/lean_start_wait.py) runs in place of
the toolchain's `bin/lean`. Before a compile it reads `/proc/meminfo`, counts
the compilers already running, and waits, in random 1 to 5 second sleeps, while
any of these holds:

- memory use (`MemTotal - MemAvailable`) is above
  `max(60, floor(100 - 200 * WORST_FILE_RSS_BYTES / capacity) - 1)` percent of
  capacity, which keeps strictly more than twice the worst measured file free;
- memory use plus 2 GiB for each compiler already running is above that same
  threshold; or
- fewer than 2 GiB remain below the phase's `memory.high`.

Capacity is the smaller of `MemTotal` and the phase's `memory.high` (95% of the
runner's effective memory), which the verifier writes to the wrapper's
configuration. It then `exec`s the official compiler.

The wait only ever delays a start:

- Metadata probes (`--version`, `-v`, `--help`, `-h`, `--githash`,
  `--print-prefix`, `--print-libdir`) never wait.
- A start never waits more than 600 seconds in total; after that it starts
  anyway.
- If memory use cannot be read, the compiler starts at once.

Lake's scheduling is unchanged. A waiting wrapper holds the Lake job that
started it, exactly as the compiler would.

The per-compile reservation is there for Lake's opening wave. Lake starts as
many compilers as there are CPUs at once, and a compiler that has just started
uses almost no memory yet, so memory use alone admits the whole wave, whose
growth then passes the ceiling together. Setting aside 2 GiB for each compiler
already running (the median module measured below peaked at 1.8 GiB) admits
the wave only as far as memory allows. The sandbox has its own process
namespace, so `/proc` lists only this build. A running compiler's executable is
`lean`, while a start that is still waiting is the Python interpreter, so only
compilers are counted; where a process's executable link cannot be read, its
first argument, the `bin/lean` path Lake ran, identifies a compiler. If `/proc`
cannot be read, the count is zero.

Each check holds an exclusive lock on the wait log. A start that is admitted
keeps the lock until it becomes the compiler: the descriptor is close-on-exec,
so the kernel releases it during `exec`, after the process's executable link
names `lean` and before the compiler runs. Simultaneous starts are therefore admitted one at a
time, each counting the ones before it, and the compiler inherits no extra
descriptor. A start that must wait releases the lock while it sleeps.

Compilers already running are never paused, and a compiler may still grow past
its reservation, so the wait makes running out of memory less likely without
ruling it out.

## What stays the same

The wrapper `exec`s the official compiler with the argv it received (including
`argv[0]`), the environment block it was itself started with (read from
`/proc/self/environ`, so nothing Python's startup adds reaches Lean), the same
stdin, stdout and stderr, and the same process id. Lean's exit status and any
signal reach Lake as they would without it. Python ignores `SIGPIPE` and
`SIGXFSZ` at startup, so the wrapper restores both to their defaults, which is
how Lake starts its compilers. The wrapper writes nothing to stdout or stderr.
It adds no options: TauCeti's optional `-DElab.async=false` and its timing
socket are not part of this port, and neither is its CPU check, because each
Palomar runner runs one build whose Lake already keeps every CPU busy.

TauCeti points Lake at a copied toolchain through `LEAN` and
`LAKE_OVERRIDE_LEAN`. Palomar does not change Lake's environment at all. Inside
the Solution build's sandbox only, `bwrap` binds:

| Sandbox path | Source |
| --- | --- |
| `<toolchain>/bin/lean` | the wrapper, read-only, over the official compiler |
| `/run/palomar-lean-start-wait/toolchain` | the unchanged toolchain, read-only |
| `/run/palomar-lean-start-wait/config.json` | `{"memory_high_bytes": ...}`, read-only |
| `/run/palomar-lean-start-wait/waits.jsonl` | an empty, writable wait log |

Lake sees the same sysroot, `LEAN_PATH` and environment as before, and runs
`<toolchain>/bin/lean` as before. The wrapper then starts
`/run/palomar-lean-start-wait/toolchain/bin/lean`, the same file, from the
second location. The one visible difference is that Lean locates its own
installation from its executable path, so `lean --print-prefix` in this build
reports `/run/palomar-lean-start-wait/toolchain`. Both paths hold identical
files, and Lake's `LEAN_PATH` comes first, so compiled artifacts are byte for
byte the same; the sandbox integration test builds a project both ways and
compares every file under `.lake/build`.

Every other phase runs the official binary directly. That includes the
Challenge compilation, the exports, `lake comparator`, the Lean, con-ron and
NanoDa kernel checks, and everything else that decides acceptance.

## The worst-file constant

`WORST_FILE_RSS_BYTES` is 9 GiB. It comes from a measurement on 2026-12-19 with
Lean v4.36.0 of the generated project behind one of the Solution builds that
ran out of memory on the 16 CPU / 32 GiB profile (1,236 modules, a Mathlib
dependency, built from the Mathlib cache). The largest peak RSS of any single
module was 8.2 GiB (`LonelyRunner/LRC7/P13.lean`; the next largest was 4.0 GiB)
and the median was 1.8 GiB. Peak RSS includes the shared,
memory-mapped Mathlib `.olean` pages, which the cgroup charges once rather than
per compiler, so it overstates what one more compiler adds. The constant rounds
the worst file up to a whole GiB.

With that constant, a new compiler waits once memory use passes these shares of
capacity:

| Profile | Capacity (95% of memory) | Waits above |
| --- | --- | --- |
| 8 CPU / 16 GiB | about 15 GiB | 60% (the floor) |
| 16 CPU / 32 GiB | about 30 GiB | 60% (the floor) |
| 32 CPU / 64 GiB | about 60 GiB | 68 to 69% |

The constant is fixed in the wrapper. The wait never holds a compiler back
while memory is free, so a project with larger modules is no worse off than
before; it is only less protected.

## What the build log shows

Each start that waited, or that could not read memory use, appends one JSON
line to the wait log. After the Solution build, whether it succeeded, failed or
was stopped for resources, the verifier prints one line to the workflow log,
for example:

```text
Lean start-time memory wait: 37 Lean starts waited for memory, 812.4 s in total (longest 95.1 s).
```

It adds how many of those starts waited on the per-compile reservation, how many
reached the 600 second limit, and how many could not read memory use, when
there are any. Nothing is printed when no start waited.
The build can write to the log, so the verifier reads at most 4 MiB of it,
skips malformed lines and uses it for this line only. It is not part of the
report and does not affect the outcome.
