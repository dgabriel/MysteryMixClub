import logging
import sys

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import (
    admin,
    apple_music,
    auth,
    blocks,
    clubs,
    exchange,
    health,
    invites,
    mixes,
    notes,
    notifications,
    reports,
    spotify,
    submissions,
    users,
    votes,
    waitlist,
    webhooks,
)
from app.config import get_settings
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.routers import songs


def _configure_dev_logging() -> None:
    """Surface ``app.*`` logs on stdout in development.

    Without this, uvicorn's default logging config swallows INFO records from
    the application loggers, so the console magic-link sender's output is never
    shown. Magic-link tokens are stored hashed, so that log line is the only
    way to obtain a sign-in link locally. Idempotent and dev-only.
    """
    logger = logging.getLogger("app")
    if logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def create_app() -> FastAPI:
    settings = get_settings()
    if settings.environment == "development":
        _configure_dev_logging()
    app = FastAPI(title="MysteryMixClub API", version="0.0.0")

    app.add_middleware(SecurityHeadersMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins or ["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router, prefix="/api/v1")
    app.include_router(auth.router, prefix="/api/v1")
    app.include_router(users.router, prefix="/api/v1")
    app.include_router(clubs.router, prefix="/api/v1")
    app.include_router(invites.router, prefix="/api/v1")
    app.include_router(mixes.router, prefix="/api/v1")
    app.include_router(submissions.router, prefix="/api/v1")
    app.include_router(votes.router, prefix="/api/v1")
    app.include_router(notes.router, prefix="/api/v1")
    app.include_router(reports.router, prefix="/api/v1")
    app.include_router(blocks.router, prefix="/api/v1")
    app.include_router(notifications.router, prefix="/api/v1")
    app.include_router(spotify.router, prefix="/api/v1")
    app.include_router(apple_music.router, prefix="/api/v1")
    app.include_router(songs.router, prefix="/api/v1")
    app.include_router(admin.router, prefix="/api/v1")
    app.include_router(waitlist.router, prefix="/api/v1")
    app.include_router(webhooks.router, prefix="/api/v1")
    app.include_router(exchange.router, prefix="/api/v1")

    return app


app = create_app()
