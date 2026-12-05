"""Which database this test process uses (ADR 0041).

Imported by conftest before the app, because importing this module is what
points the app's module-level engine at the right database.

Under pytest-xdist each worker (gw0, gw1, ...) gets its own database,
``mysterymixclub_test_gw0`` and so on, created on first use by conftest's
``_schema`` fixture: workers sharing one database deadlock. A plain serial run
keeps using ``mysterymixclub_test`` exactly as before. The app builds a
module-level engine from ``DATABASE_URL`` at import, so under xdist that is
pointed at the worker's database here, before the app is imported.
"""

import os

XDIST_WORKER = os.environ.get("PYTEST_XDIST_WORKER")
TEST_DATABASE_NAME = "mysterymixclub_test" + (f"_{XDIST_WORKER}" if XDIST_WORKER else "")
TEST_SERVER_URL = "postgresql+asyncpg://mmc:mmc@localhost:5432"
TEST_ASYNC_DATABASE_URL = f"{TEST_SERVER_URL}/{TEST_DATABASE_NAME}"

if XDIST_WORKER:
    os.environ["DATABASE_URL"] = TEST_ASYNC_DATABASE_URL
