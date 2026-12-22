# Tau Ceti cache trust note

**Decided:** 28 November 2026. Palomar trusts the compiled outputs that Tau
Ceti's trusted cache channel serves, the way it trusts Mathlib's official
cache ([`mathlib-cache-trust.md`](mathlib-cache-trust.md)).

## Decision

When a submission depends on `TauCetiProject/TauCeti`, Palomar may restore Tau
Ceti modules from the channel configured as `trusted_lake_cache` on that root
in [`allowed-challenge-repositories.json`](../allowed-challenge-repositories.json)
instead of compiling them. Restored outputs are trusted like outputs Palomar
built itself: they are frozen before candidate code runs, and they may define
what a Challenge statement means.

The trusted computing base therefore grows by:

- the `tauceti-trusted-cache` R2 bucket and the
  `trusted-cache.taucetiproject.org` custom domain, in the `tauceti` Cloudflare
  account;
- whoever can read the upload credential given to the trusted publisher
  (`LAKE_CACHE_TRUSTED_KEY` in TauCeti, a token scoped to that bucket only);
- the workflows that produce and publish the trusted outputs: TauCeti's
  `nightly-verify-schedule.yml`, and TauCetiTools' `nightly-verify.yml` and
  `publish-lake-cache.yml` at `main`, plus TauCetiTools `main` as the source of
  the setup action and staging helpers they run;
- Tau Ceti's `main` branch and the commits its toolchain tags name, whose code
  runs unsandboxed in the clean build, and the repository admins who create
  those tags;
- Mathlib's official cache, which that build reads as Palomar does, through a
  GitHub Actions cache of Mathlib's archives that TauCeti's main CI saves
  before any Tau Ceti code runs.

"Trusted cache" means this accepted trust decision. As with Mathlib, nothing
authenticates an archive against the source it was built from.

## What the channel contains, and what it excludes

Tau Ceti's cache has two channels in separate buckets. The shared one
(`cache.taucetiproject.org`) is written by merge-queue builds, which run
unmerged PR code while producing their outputs, and by main CI, which restores
from that same channel and builds incrementally on it. Tau Ceti's own nightly
check documents that a published shared map therefore has no independent
provenance, and on 24 November 2026 a merge-queue batch did publish two corrupt
archives there. Palomar never reads the shared channel.

The trusted channel (`trusted-cache.taucetiproject.org`) has one producer: the
clean build in TauCetiTools' `nightly-verify.yml`, run nightly on the head of
`main` and once for each toolchain tag (`v4.36.0`). That build restores no Tau Ceti
output from any cache (`LAKE_RESTORE_ARTIFACTS=false`, a workspace-local Lake
cache that is never fetched into), compiles every module from source, and must
pass its axiom and module-system audits. Its own `lake build -o` map and
archives are staged, and an isolated publisher job on a fresh runner uploads
them with `trusted: true`. That publisher refuses the trusted channel unless the
run is a scheduled or manual run on `main` without a source candidate, publishing
either that run's own head of `main` or the commit the named toolchain tag points
at, and an unset trusted endpoint never falls back to the shared one. So no merge-queue or
PR build contributes to a trusted map, and no trusted map is built on another
cached output.

The two channels are separate buckets with separate tokens, so the shared
channel's publishers cannot write the trusted one.

## Which TauCeti pins Palomar accepts

The channel holds an exact map for each commit it was built for, and Palomar
accepts a TauCeti pin only at those commits, as named by tags in the canonical
repository: a toolchain tag (`v4.36.0`, `v4.37.0-rc1`, `v4.35.0+patch1`) or a
nightly snapshot tag `main-YYYY-MM-DD`, which TauCeti pushes on the commit a
nightly clean build verified, only after its map is published
(`tagged_pins_only` in the allowlist). Any other pin fails in preparation,
before any build, with `dependency.untagged_pin`, telling the submitter to move
to a tagged commit and how to find the newest snapshot. Historical
`accepted_revisions` keep working, and Registry corrections do not re-check
pins, so already registered entries are unaffected.

The tags only choose commits; they are not part of the trust decision. A tag
whose map is missing (for example a toolchain tag whose clean build has not
finished) just builds from verified source.

## How the cache key relates to the bytes

Lake keys each module's outputs by a 64-bit input hash of its source, options,
toolchain and imports' input hashes, and names archives by a 64-bit content
hash. Neither is cryptographic (`Lake/Build/Trace.lean` says so), and no
signature covers a map. As with Mathlib, the key binds the name an honest client
asks for to the source; it does not bind the bytes served under that name.

Palomar reads only the map published for the pinned commit itself. The
assumption it makes is the one Lake's own incremental builds and Mathlib's
cache already make: distinct inputs that reach the same trusted channel do not
collide on a 64-bit hash.

## How Palomar consumes the channel

`build_allowlisted_roots` in
[`verify_submission.py`](../scripts/verify_submission.py) handles each
qualified root after its Lake state is reset and its exact manifest closure is
linked. For a root with `trusted_lake_cache`, before the usual build of the
imported modules:

1. If the import closure, estimated from the root's import headers, has fewer
   than 400 modules, it skips the cache and builds from source: compiling
   that many modules is faster than fetching a map's archives (about 0.18 s
   per module from source on the default 16x32 runner, against about 50 s to
   fetch and stage a whole map). The estimate only chooses the faster route.
2. A verifier-selected `curl`, run under `env -i` with `--disable`, HTTPS only,
   inside the same bubblewrap and cgroup boundary with only one fresh
   directory writable, fetches the map published for exactly the pinned
   commit, in the root's own `lean-toolchain` scope. A map that is oversized or
   not a plain module-archive map is ignored.
3. `curl` then fetches every archive that map names from the trusted
   artifact endpoint into a fresh Lake cache directory. Unexpected file names,
   links, special files or sizes fail closed; the 256 MiB per-file and 16 GiB
   total caps bound the downloads.
4. With network disabled, `lake cache add` records the mappings whose archives
   arrived in that directory. No Lake cache service is configured, so Lake
   cannot fetch anything itself.
5. The ordinary `lake build` of the imported modules then runs as before, with
   network disabled and the cache directory readable only. Lake restores what
   matches and compiles everything else from the verified source. The cache
   directory is deleted afterwards, and the build tree must contain no symlink
   or hard link that escapes it.

Lake runs without network throughout, and the candidate's Lake configuration
never runs in these phases. Inherited `LAKE_CACHE_DIR`, `LAKE_CONFIG`,
`LAKE_NO_CACHE`, `LAKE_ARTIFACT_CACHE` and `LAKE_RESTORE_ARTIFACTS` values are
removed from every phase, so only this step can point Lake at a cache. Because
the cache stays read-only during the build, Lake never writes into Mathlib's
frozen outputs, and the restored Tau Ceti outputs are frozen by the existing
write protections before the candidate runs.

A missing channel, map or archive, a toolchain Palomar cannot scope, or a Lake
version without these commands only means more is built from source. The
mechanical report records, per root, the map revisions used, the number of
entries, the closure estimate, archives and bytes fetched, and timings, under
`trusted_root_caches`, including the pinned `map_revision`.

## Failure and recovery implications

A tampered or wrong archive in the trusted channel could change what a
Challenge that imports Tau Ceti means, exactly as a tampered Mathlib archive
could. The comparator does not catch this, because both exports would read the
same compiled definitions; it does catch changes to outputs only the Solution
uses. Recovery is: remove or repair the affected trusted objects, rerun the
nightly clean build, and rerun affected verifications, identified by the map
revision recorded in their reports.

## Residual questions for cache operators

- whether R2 object versioning or retention is enabled for
  `tauceti-trusted-cache`;
- whether `trusted-cache.taucetiproject.org` should get an edge-cache rule for
  `/artifacts/` like the shared domain's.
