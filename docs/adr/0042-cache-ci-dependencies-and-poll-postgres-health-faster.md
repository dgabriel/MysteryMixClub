# ADR 0042: Cache CI dependencies and poll the test Postgres's health faster

**Status:** Accepted
**Date:** 2026-12-05

## Context

`MysteryMixClub-nfxr.1` (epic `MysteryMixClub-nfxr`). After ADR 0041 made the
backend suite parallel, CI wall time was about 2.5 minutes, set by the slowest
of three parallel jobs (one run, PR #428):

| Job | Time | Biggest steps |
| --- | --- | --- |
| Backend | 145 s | pytest 82 s, start containers 20 s, `pip install` 17 s |
| Frontend | 104 s | `npm ci` 54 s, tests 28 s |
| Flaught | 101 s | `npm ci` 56 s, `pip install` 10 s |

Most of Frontend and Flaught was installing the same `node_modules`, and the
backend's container start included up to 10 s of waiting for the next health
poll after Postgres was already ready. Every job still has to run on every PR
(the owner's standing decision: no path-based job skipping).

## Decision

1. **`node_modules` cache** (Frontend and Flaught share one key): restored with
   `actions/cache`, keyed by the exact `frontend/package-lock.json` hash and
   Node major version. On a hit `npm ci` is skipped; a hit is the tree `npm ci`
   produced for that exact lockfile.
2. **Backend virtualenv cache**: `backend/.venv` keyed by the exact Python
   version, the `pyproject.toml` hash and the ISO week. `pyproject.toml` pins
   ranges, not a lockfile, so the weekly roll bounds how stale a cached
   resolution can get (new releases, security fixes included, arrive within a
   week); any pyproject or Python change rebuilds immediately. `setup-python`'s
   pip download cache stays for misses.
3. **Postgres health polling every 2 s** (retries raised to keep the same ~50 s
   ceiling) instead of every 10 s.
4. **pytest stays `-n auto`** (4 workers on the standard runner).

## Consequences

Cache-hit runs, three samples each after all changes (see the correction below: as first shipped, a new PR's first run never hit):

| Job | Before (PR #428) | After |
| --- | --- | --- |
| Backend | 145 s | 99-118 s |
| Frontend | 104 s | 39-61 s |
| Flaught | 101 s | 45-64 s |
| Start containers | 20 s | 8-10 s |

CI wall time is now set by Backend at roughly 1 m 40 s to 2 m (it was 4.1 min
median before ADR 0041). A cache-miss run (first run after a lockfile,
pyproject or weekly change) costs about what CI cost before plus ~5 s to save
the caches.

- **Worker count tuning was inconclusive.** `-n 8 --dist worksteal` took
  62-93 s for pytest; `-n auto` took 56-84 s across six runs of identical code.
  The spread between runs of the same configuration is larger than any
  difference between configurations, so the simpler setting stays. Re-test only
  with many more samples or a different runner size.
- **Cache trust:** the Flaught job holds secrets and now runs code restored
  from cache. GitHub scopes cache writes to the ref that made them: a PR can
  write only to its own branch's scope, and restores read the PR's scope then
  the base branch's. Keys are content hashes of lockfiles, so a PR cannot
  substitute a different tree for another branch's key. Same-repo PRs are
  already trusted with the code that job runs; fork PRs get no secrets.
- A corrupted or bad cache is fixed by changing the key (or deleting the cache
  in the Actions UI); the next run rebuilds.
- Remaining backend time is mostly pytest itself plus fixed overhead
  (container start, checkout, mypy). Next candidates, if wanted: a larger
  runner, or a session-scoped event loop with pooled connections (ADR 0041).

## Revisit if

The repo adds a Python lockfile (then key the venv on it and drop the weekly
roll), Node's major version changes in CI, or Backend creeps back above
2 minutes.

## Correction (2026-12-05, `MysteryMixClub-nfxr.2`)

The timings above were measured on **re-runs** of one PR, which restore that
PR's own caches. As first shipped, no other run could use them: `ci.yml` runs
only on pull requests, GitHub scopes each cache to the ref that saved it
(`refs/pull/N/merge`), and a run can restore only from its own ref, its base
branch or the default branch (`main`), never from another PR. Nothing ever
saved to `develop` or `main`, so **the first CI run of every new PR missed**
and paid full installs (PR #430: Frontend 1 m 30 s, Flaught 1 m 44 s). Later
pushes to the same PR did hit.

Fix: `.github/workflows/warm-caches.yml` builds the same keys on push to
`develop` and `main`, and weekly on `main` (scheduled runs use the default
branch, whose caches every PR can read; Monday 00:30 UTC follows the ISO-week
roll of the virtualenv key). On a hit it installs and saves nothing. It runs
only on trusted branches, so the cache-trust reasoning above is unchanged.
Verified after merge: `warm-caches.yml`'s first run on `develop` saved all
three caches under `refs/heads/develop`. The **first** CI run of a brand-new PR
(#432) then restored node_modules in Frontend and Flaught and the virtualenv in
Backend, skipped every install, and took Backend 86 s, Frontend 49 s, Flaught
39 s. Until `warm-caches.yml` reaches `main` through a promotion, the weekly
scheduled refresh does not run (scheduled workflows use the default branch);
pushes to `develop` keep the caches current meanwhile.
