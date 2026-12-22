from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(default="")
    secret_key: str = Field(default="")
    resend_api_key: str = Field(default="")
    youtube_api_key: str = Field(default="")
    # Spotify app credentials for per-user OAuth playlist creation (MYS-83).
    # Server-side only; the client secret must never reach the browser.
    spotify_client_id: str = Field(default="")
    spotify_client_secret: str = Field(default="")
    # Where Spotify redirects after consent. Must match a redirect URI registered
    # on the Spotify app dashboard exactly, per environment.
    spotify_redirect_uri: str = Field(default="")
    # UUID of the app user whose spotify_connections row is the shared/dedicated
    # MysteryMixClub Spotify account (MYS-169). Spotify's Development Mode caps
    # the app at ~25 allowlisted accounts, so per-user OAuth playlist creation
    # (MYS-83) is dormant: every mix's playlist is created PUBLIC by this one
    # account and shared as a link. Empty = playlist generation is unavailable.
    spotify_playlist_account_user_id: str = Field(default="")
    # Apple Music developer-token credentials (MYS-104/MYS-105). Server-side only:
    # the MusicKit .p8 private key is a secret that signs the ES256 developer token
    # identifying the app to Apple's Music API. Team ID + Key ID come from the Apple
    # Developer portal. Empty (any of the three) = Apple Music features are off.
    apple_music_team_id: str = Field(default="")
    apple_music_key_id: str = Field(default="")
    # PEM contents of the MusicKit .p8 key. Deploy secrets may store it single-line
    # with literal "\n" escapes; the token service normalizes both forms.
    apple_music_private_key: str = Field(default="")
    # Where song search / pasted-link resolution get canonical ISRCs
    # (MysteryMixClub-etjx, ADR 0039). "apple" asks Apple Music's catalog for
    # candidate ISRCs and enriches them through Deezer; "deezer" skips Apple
    # entirely. "apple" with no Apple credentials configured behaves like
    # "deezer", and any Apple failure falls back to it per request, so flipping
    # this to "deezer" is the switch-back, with no code change or redeploy.
    song_search_provider: Literal["apple", "deezer"] = "apple"
    # Apple's catalog is per-storefront (ISO 3166 alpha-2). Used for picker
    # searches, which have no user region; a pasted Apple URL brings its own.
    song_search_apple_storefront: str = Field(default="us")
    # Google Sign-In OAuth client (MysteryMixClub-ali8, ADR 0007). Server-side
    # only; the client secret must never reach the browser. Empty (any of the
    # three) = Google Sign-In is off and its endpoints 404, the same "hidden
    # when unconfigured" behavior Apple Music uses. Each environment needs its
    # own OAuth client — never share a secret across staging and prod.
    google_client_id: str = Field(default="")
    google_client_secret: str = Field(default="")
    # Must exactly match a redirect URI registered on the Google OAuth client,
    # pointing at this API's /auth/google/callback.
    google_redirect_uri: str = Field(default="")
    # Sign in with Apple (MysteryMixClub-4vii.9, Guideline 4.8). Native-only:
    # the app's own ASAuthorizationController hands the plugin an identity
    # token directly, so unlike Google there is no redirect_uri and no client
    # secret to hold server-side -- verification only needs the bundle id
    # Apple's identity token's `aud` claim must match, which is public, the
    # same value hardcoded in the iOS project's product ids and entitlements.
    apple_sign_in_bundle_id: str = Field(default="com.mysterymixclub.app")
    # Push notifications / APNs (MysteryMixClub-4vii.25, IOS-04). Server-side
    # only: the .p8 private key signs the ES256 provider-authentication JWT
    # APNs requires on every push request. Reuses apple_music_team_id for the
    # Team ID rather than a separate field -- it's account-wide, not specific
    # to either key. Empty (either of these two, or the team id) = push is off
    # and registration/send calls no-op, same "hidden when unconfigured"
    # pattern as Apple Music and Google Sign-In.
    apple_push_key_id: str = Field(default="")
    # PEM contents of the APNs Auth Key (.p8). Deploy secrets may store it
    # single-line with literal "\n" escapes; the token service normalizes
    # both forms (same as apple_music_private_key).
    apple_push_private_key: str = Field(default="")
    allowed_origins: str = Field(default="")
    environment: Literal["development", "staging", "production"] = "development"
    app_base_url: str = Field(default="https://mysterymixclub.com")
    # Public base URL of the API itself, used to build links that must hit the
    # backend directly (e.g. the one-click email-unsubscribe endpoint). Falls
    # back to app_base_url when unset (same-host deployments that proxy /api).
    api_base_url: str = Field(default="")
    # Overrides the From address on all outbound email when set. Leave empty in
    # staging/prod to use the per-purpose defaults (login@ / notifications@) on
    # the verified domain. Locally, set to a sender Resend will accept without a
    # verified domain, e.g. onboarding@resend.dev (delivers only to your own
    # Resend account email until mysterymixclub.com is verified).
    email_from: str = Field(default="")
    # Comma-separated platform-admin identity (MYS-128): these emails may eject
    # bad actors via the /admin endpoints and see is_platform_admin on /users/me.
    # NOT a login gate — sign-in is open to existing users + valid invite links.
    # Normalized via seed_admin_email_set.
    seed_admin_emails: str = Field(default="")
    # Guideline 1.2 moderation contact: receives one email per filed member
    # content report (MysteryMixClub-4vii.48) and is the address published to
    # Apple in the App Review notes. NOT member-facing.
    moderation_contact_email: str = Field(default="info@mysterymixclub.com")

    # Hard cap on total (non-deleted) accounts for the controlled beta (MYS-127);
    # new sign-ups are blocked at the cap, existing users unaffected. 0 = unlimited.
    max_users: int = Field(default=1500)
    # ----------------------------------------------------------------------- #
    # Feature flags
    #
    # App-level toggles, flipped per-environment via env vars (no redeploy).
    # Conventions: name the boolean flag clearly, default it OFF (safe in prod),
    # keep any companion config beside it, and document every flag in
    # docs/feature-flags.md (+ .env.example, + the DO app specs if used in a
    # deployed env). Add new flags below this banner.
    # ----------------------------------------------------------------------- #

    # Staging email sink: when on, every outbound email is redirected to
    # email_test_recipient instead of the real recipient — lets staging be
    # flipped between real delivery and a test inbox. If on but no recipient is
    # set, email is suppressed (fail-safe). See docs/feature-flags.md.
    email_redirect_to_test: bool = Field(default=False)
    email_test_recipient: str = Field(default="")

    # Public waitlist (MYS-215, temporary — pre-launch access-request flow).
    # When on, the login page and POST /waitlist accept join requests; when
    # off, /waitlist routes 404 and the frontend falls back to the "email us"
    # copy. No companion config. See docs/feature-flags.md.
    waitlist_enabled: bool = Field(default=False)

    # Person-to-person mystery mixes (MysteryMixClub-ucsmr6). When on, members
    # can send a themed mix to one person by email, with threads, responses and
    # shared songs; /exchange routes and the client entry points appear. When
    # off, /exchange routes 404 and the client hides the feature. No companion
    # config. See docs/feature-flags.md and docs/prd/mystery-mix-exchange.md.
    mix_exchange_enabled: bool = Field(default=False)

    # YouTube id retention sweep (MysteryMixClub-l4cv, ADR 0016). When on,
    # app.jobs.expire_youtube_ids clears cached submissions.youtube_video_id
    # values older than 30 days, as YouTube API Services Developer Policies
    # III.E.4(d) requires. Ships OFF so the job is inert until an environment
    # deliberately turns it on — with the flag off the timer may fire and the
    # job simply exits without touching a row. No companion config. See
    # docs/feature-flags.md.
    youtube_retention_sweep_enabled: bool = Field(default=False)

    # Inbound mail forwarding (MYS-242): Resend Inbound receives every address
    # at mysterymixclub.com (MX on the apex, ADR 0003) and POSTs a webhook per
    # message; the route verifies it and relays the content on. The signing
    # secret is generated by Resend only after the webhook endpoint is created
    # in its dashboard, so this stays empty (route 503s) until that's done.
    resend_webhook_secret: str = Field(default="")
    inbound_email_forward_to: str = Field(default="mysterymixclubspotify@gmail.com")

    @field_validator("database_url")
    @classmethod
    def _normalize_async_driver(cls, value: str) -> str:
        # DO managed Postgres emits a bare postgresql:// (or postgres://) URL, but
        # the app and alembic use async engines that require the +asyncpg driver.
        # Prefix swap only; the rest (userinfo/host/port/path/query) is preserved
        # verbatim. Note: asyncpg ignores libpq's sslmode= param; rewriting it to
        # asyncpg's ssl= form is tracked separately and intentionally not done here.
        if value.startswith("postgresql+"):
            return value
        if value.startswith("postgresql://"):
            return "postgresql+asyncpg://" + value[len("postgresql://") :]
        if value.startswith("postgres://"):
            return "postgresql+asyncpg://" + value[len("postgres://") :]
        return value

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def seed_admin_email_set(self) -> set[str]:
        return {
            email.strip().lower() for email in self.seed_admin_emails.split(",") if email.strip()
        }

    @property
    def secure_cookies(self) -> bool:
        """Set the Secure flag on auth cookies in every HTTPS environment.
        Local development is the only environment served over plain HTTP."""
        return self.environment != "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
