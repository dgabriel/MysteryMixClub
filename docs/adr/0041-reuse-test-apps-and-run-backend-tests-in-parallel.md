# ADR 0041: Reuse built test apps, and run the backend suite in parallel with one database per worker

**Status:** Accepted
**Date:** 2026-12-05

## Context

`MysteryMixClub-504i` (under epic `MysteryMixClub-nfxr`). The backend suite had
grown from about 1,037 tests (when `MysteryMixClub-prdicl` / ADR 0005 last
sped it up) to 1,890. It was the critical path everywhere it runs:

- **CI:** median 4.1 min wall over the last 27 green runs. Jobs run in
  parallel, so the backend job (~232 s) set the wall time on its own; pytest
  was 178 s of it. Frontend (~89 s) and Flaught (~84 s) finished long before.
- **Pre-push:** 155-160 s locally for any push touching `backend/`.

We profiled before choosing anything (`pytest --durations=0`, one serial run):

| Phase | Time | Share |
| --- | --- | --- |
| Fixture setup | 75.8 s | 49% |
| Test bodies | 73.9 s | 48% |
| Teardown | 5.4 s | 3% |

Median setup was 50 ms per test. Timing its parts in isolation:
`create_app()` ~34 ms (FastAPI analyses ~88 routes' dependencies on every
build), a new engine + connection + transaction ~18 ms (almost all of it the
Postgres connection handshake), settings and event loop ~1 ms. Test bodies
were spread evenly: the 21 tests over 0.5 s add up to 18 s.

Options weighed:

- **Reuse the built app.** It holds no per-request state; tests vary it only
  through `dependency_overrides`; none add routes or middleware. Cheap, local
  to `conftest.py`.
- **Share one engine across tests (`NullPool`).** Measured: 17.2 ms vs
  18.1 ms. Rejected: the cost is the connection, not the engine.
- **One event loop for the whole session, pooled connections.** Would remove
  the ~18 ms connect, but changes the loop model every async test relies on
  (the reason the engine is function-scoped today). Not needed after the two
  changes below; left as a future option.
- **`pytest-xdist` with one database per worker.** ADR 0005 declined xdist
  while the shared database made workers deadlock. Per-worker databases remove
  that, and CI runners have 4 CPUs.
- **Run only tests affected by a change (impact selection).** Rejected for
  now: it trades guaranteed coverage for speed, and after the two changes the
  full suite is fast enough. The pre-push hook already skips the backend
  entirely for pushes that don't touch `backend/`.
- **Skip CI jobs by changed path.** Already rejected (the owner keeps both CI
  jobs unconditional, so required checks always report).

## Decision

1. **App pool (test-only).** `tests/conftest.py` replaces `app.main.create_app`
   with a pooled version before any test module imports it. Each call returns
   an app nothing else in that test holds, with `dependency_overrides` cleared;
   an autouse fixture returns every app handed out during a test to the pool at
   teardown. Production `create_app()` and `app.main.app` are unchanged.
   `MMC_TEST_FRESH_APPS=1` falls back to a fresh app per call, for debugging a
   suspected leak.
2. **Parallel workers, one database each.** `pytest-xdist` is a dev
   dependency. Under xdist, worker `gwN` uses `mysterymixclub_test_gwN`,
   created on first use from the `postgres` maintenance database, and
   `DATABASE_URL` is pointed at it before the app is imported (the app builds
   a module-level engine at import). A plain serial run is unchanged: one
   `mysterymixclub_test`. The pre-push hook (both copies) and CI run
   `pytest -n auto`.

ADR 0005's per-test rollback isolation and relaxed durability are unchanged
and still apply inside each worker.

## Consequences

Measured locally (8 CPUs), all 1,890 tests passing in every run:

| Run | Wall time |
| --- | --- |
| Before, serial | 157 s |
| App pool, serial | 89 s |
| App pool, `-n 4` | 37-39 s (three runs) |
| App pool, `-n 4` with coverage | 45 s |
| App pool, `-n 8` | 32 s |

- Coverage is unchanged: serial and parallel runs report the identical total
  (6,690 statements, 1,366 missed locally). pytest-cov combines worker data.
- A test that mutates the app beyond `dependency_overrides` (adds a route,
  middleware or `app.state`) would leak into later tests through the pool. No
  test does this today; a new one that must should build with the real
  factory or run under `MMC_TEST_FRESH_APPS=1`.
- Two concurrent pytest runs still collide, now on the per-worker databases
  (see `docs/git-hygiene.md`). The one-run-at-a-time rule stands.
- Parallel order can surface tests that secretly depend on running after
  another. None showed up in five parallel runs; a failure that only appears
  with `-n` should be fixed in the test, not by going serial.
- Worker databases persist in the local Postgres volume between runs (they
  are rebuilt from metadata each session, like the serial one).
- Targeted iteration (`pytest tests/test_x.py`) stays serial by default;
  xdist's startup cost outweighs it for small runs.

## Revisit if

The suite passes roughly 3,000 tests or CI backend time climbs back above 3
minutes (then: session-scoped event loop with pooled connections, or impact
selection for pre-push only), or a test needs per-test app mutation.
