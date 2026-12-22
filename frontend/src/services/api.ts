/**
 * API client for the MysteryMixClub backend.
 *
 * Token storage rules (technical-design §5 / §9):
 *  - The access token lives in memory ONLY (the module-level `accessToken`
 *    variable below). It is never written to localStorage, sessionStorage, or
 *    a client-set cookie.
 *  - The refresh token is an HttpOnly cookie the browser manages; we never read
 *    or set it. Endpoints that depend on it use `credentials: 'include'` so the
 *    cookie is sent on the cross-origin (but same-site) request to :8000.
 *  - Except in the iOS build (ADR 0037): its WebView origin never gets that
 *    cookie back, so sign-in returns the refresh token in the body, it lives in
 *    the Keychain (ios/sessionStore), and goes back as `X-Refresh-Token`.
 */

import { IS_NATIVE_BUILD } from "../lib/platform";
import { clearRefreshToken, loadRefreshToken, saveRefreshToken } from "../ios/sessionStore";
import {
  reportNetworkFailure,
  reportNetworkSuccess,
  setConnectivityProbe,
} from "../lib/connectivity";

// Default to the 127.0.0.1 loopback (not "localhost"): the app keeps every
// origin on one host so the session cookie survives the Spotify OAuth redirect
// (MYS-85), and Spotify rejects "localhost" redirect URIs.
// Exported for the native iOS bridge (ADR 0032): MMCMusicPlugin.createPlaylist
// needs the same base URL this WebView is already talking to, since it
// adopts this session's access token rather than maintaining its own.
export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8000";
const AUTH_BASE = `${API_BASE_URL}/api/v1/auth`;

// How the connectivity store confirms the API answers again after a network
// failure (MysteryMixClub-ga4y): any response at all means it's reachable.
setConnectivityProbe(async () => {
  try {
    await fetch(`${API_BASE_URL}/api/v1/healthz`, { cache: "no-store" });
    return true;
  } catch {
    return false;
  }
});

/**
 * The origin to build a real, externally-shareable URL from -- an invite
 * link, or anything else meant to be pasted somewhere else entirely
 * (MysteryMixClub-jrm2). `window.location.origin` is wrong on native: it's
 * the WebView's own bundled-content address (`capacitor://localhost`), not a
 * real web URL anyone else's device or browser could open. On web,
 * `API_BASE_URL` is empty/relative by design (deploy-staging.sh builds the
 * SPA to call its own API same-origin), so `window.location.origin` is the
 * only correct source there -- and it's already exactly right, since web is
 * actually served from that origin.
 */
export function shareableOrigin(): string {
  return IS_NATIVE_BUILD ? API_BASE_URL : window.location.origin;
}

/** Password bounds the backend enforces on register/reset. Mirrored here only so
 *  the UI can hint before a round-trip — the server stays authoritative. */
export const PASSWORD_MIN_LENGTH = 8;
export const PASSWORD_MAX_LENGTH = 128;

/** In-memory access token. Lost on full page reload by design — the on-mount
 *  silent refresh restores the session from the HttpOnly cookie. */
let accessToken: string | null = null;

export function getAccessToken(): string | null {
  return accessToken;
}

export function setStoredAccessToken(token: string | null): void {
  accessToken = token;
}

type TokenResponse = {
  access_token: string;
  token_type: string;
  /** Present only on a sign-in from the iOS app (ADR 0037). */
  refresh_token?: string;
};

/** Keep the refresh token a sign-in returned to the iOS app (ADR 0037). The
 *  backend only ever returns one to the native build's origin. */
async function keepNativeRefreshToken(data: TokenResponse): Promise<void> {
  if (IS_NATIVE_BUILD && data.refresh_token) await saveRefreshToken(data.refresh_token);
}

/** The iOS app's stand-in for the refresh cookie (ADR 0037); empty on web. */
async function nativeRefreshHeaders(): Promise<Record<string, string>> {
  if (!IS_NATIVE_BUILD) return {};
  const token = await loadRefreshToken();
  return token ? { "X-Refresh-Token": token } : {};
}

/** Current user profile (GET /api/v1/users/me). A non-empty `display_name`
 *  means the user has completed onboarding; "" is the not-yet-onboarded
 *  sentinel. */
export type UserProfile = {
  id: string;
  /** Person-to-person mystery mixes feature flag (MysteryMixClub-ucsmr6).
   *  Optional so older fixtures and servers read as off. */
  mix_exchange_enabled?: boolean;
  display_name: string;
  email: string;
  preferred_service: string | null;
  /** True for platform admins (email in the server's SEED_ADMIN_EMAILS). Gates
   *  the /admin page and its nav entry. */
  is_platform_admin: boolean;
  /** True once the user has accepted the current Terms of Service / Privacy
   *  Policy (MYS-183). Drives the onboarding/consent gate. */
  tos_accepted: boolean;
  /** Whether a password is already set (MysteryMixClub-ali8.6) -- never the
   *  password itself, just presence. POST /users/me/password 409s once true. */
  has_password: boolean;
  /** Whether a Google identity is already linked (MysteryMixClub-ali8.6). */
  google_linked: boolean;
  /** Whether the account has email lifecycle/reminder notifications on
   *  (existing backend field; no frontend control has ever existed for it --
   *  today it's unsubscribe-link-only). */
  email_notifications: boolean;
  /** Push equivalents of email_notifications, independent of it and of each
   *  other (MysteryMixClub-4vii.25/28, IOS-04). Present regardless of
   *  whether the account has any registered device -- these are the
   *  preference, not "can this account currently receive a push." */
  push_lifecycle_enabled: boolean;
  push_deadline_reminders_enabled: boolean;
};

class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function readErrorMessage(res: Response): Promise<string> {
  try {
    const data = (await res.json()) as { detail?: unknown };
    if (typeof data.detail === "string") return data.detail;
  } catch {
    // Non-JSON body; fall through to a generic message.
  }
  return `request failed (${res.status})`;
}

/**
 * Request a magic link. Returns a neutral result regardless of whether the
 * email is registered — the backend responds 200 with a neutral message.
 *
 * When the request comes from a shareable invite link, pass `inviteToken` so the
 * backend can both gate signup on it (a new account requires a valid invite) and
 * carry it into the verify link to auto-join the club. The dev verify link the
 * UI builds must append `&invite=<inviteToken>` to match.
 *
 * Outside production the backend also returns `dev_token` so the UI can show a
 * clickable sign-in link for testing; it is absent in production.
 */
export async function requestMagicLink(
  email: string,
  inviteToken?: string | null,
): Promise<{ devToken: string | null }> {
  const res = await fetch(`${AUTH_BASE}/request`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // JSON.stringify drops an undefined value, so an absent invite token simply
    // isn't sent — keeping the no-invite request body identical to before.
    body: JSON.stringify({ email, invite_token: inviteToken ?? undefined }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as { dev_token?: string | null };
  return { devToken: data.dev_token ?? null };
}

/**
 * Verify a magic-link token. On success the backend sets the HttpOnly refresh
 * cookie and returns the access token. Requires `credentials: 'include'` so the
 * Set-Cookie is accepted.
 */
export async function verifyToken(
  token: string,
  invite?: string | null,
): Promise<{ access_token: string }> {
  const params = new URLSearchParams({ token });
  // A new account requires a valid invite; an existing user with an invite is
  // auto-joined to that club. Absent invite → plain verify (existing users).
  if (invite) params.set("invite", invite);
  const res = await fetch(`${AUTH_BASE}/verify?${params.toString()}`, {
    method: "GET",
    credentials: "include",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as TokenResponse;
  await keepNativeRefreshToken(data);
  return { access_token: data.access_token };
}

/**
 * Sign in with email + password (ADR 0007). On success the backend sets the
 * HttpOnly refresh cookie and returns the access token, so this needs
 * `credentials: 'include'`. Throws ApiError(401) with a single uniform detail
 * for every failure mode (wrong password, unknown email, no password set) —
 * never surface it as anything more specific than the server said.
 */
export async function login(email: string, password: string): Promise<{ access_token: string }> {
  const res = await fetch(`${AUTH_BASE}/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as TokenResponse;
  await keepNativeRefreshToken(data);
  return { access_token: data.access_token };
}

/**
 * Create a new invite-gated account with a password and sign it in (ADR 0007).
 * Unlike the magic-link flow the invite token is REQUIRED — this only ever
 * creates a new account, and every new account is invite-gated. Sets the refresh
 * cookie, so `credentials: 'include'`.
 *
 * Throws ApiError(403) when the invite is missing or invalid, ApiError(409) when
 * an account already exists for the address (both carry calm backend details).
 */
export async function register(
  email: string,
  password: string,
  inviteToken: string,
): Promise<{ access_token: string }> {
  const res = await fetch(`${AUTH_BASE}/register`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ email, password, invite_token: inviteToken }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as TokenResponse;
  await keepNativeRefreshToken(data);
  return { access_token: data.access_token };
}

/**
 * Request a password-reset link. Same neutral contract as requestMagicLink: a
 * 200 says nothing about whether the address exists or has a password, so never
 * present it as "sent". Outside production the backend also returns `dev_token`
 * so the UI can offer a clickable reset link; it is absent in production.
 */
export async function forgotPassword(email: string): Promise<{ devToken: string | null }> {
  const res = await fetch(`${AUTH_BASE}/forgot-password`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as { dev_token?: string | null };
  return { devToken: data.dev_token ?? null };
}

/**
 * Consume a reset token from the emailed link and set a new password. No session
 * comes back — the reset invalidates every existing session, so the user signs in
 * again afterwards. Throws ApiError(401) on an expired, spent, or unknown token.
 */
export async function resetPassword(token: string, password: string): Promise<{ message: string }> {
  const res = await fetch(`${AUTH_BASE}/reset-password`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, password }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { message: string };
}

/**
 * Whether Google sign-in is configured on this deployment — checked on page load
 * so an unconfigured environment never renders a button that would just 404 on
 * click. Same contract and purpose as getWaitlistEnabled(); exposes only a
 * boolean, never a credential.
 */
export async function getGoogleEnabled(): Promise<{ enabled: boolean }> {
  const res = await fetch(`${AUTH_BASE}/google/enabled`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { enabled: boolean };
}

/**
 * The URL for the "sign in with Google" affordance. Deliberately NOT a fetch:
 * the endpoint 302s to Google's consent screen, so this has to be a top-level
 * browser navigation (a real href). Google returns the browser to
 * `/login?google=<outcome>` with the refresh cookie already set.
 *
 * `inviteToken` rides through the round-trip so a brand-new account created this
 * way still passes the invite gate.
 */
export function googleLoginUrl(inviteToken?: string | null): string {
  const params = new URLSearchParams();
  if (inviteToken) params.set("invite_token", inviteToken);
  const query = params.toString();
  return `${AUTH_BASE}/google/login${query ? `?${query}` : ""}`;
}

/**
 * Redeem a one-time code from the native Google sign-in flow
 * (MysteryMixClub-4vii.21) for a real session. Mirrors verifyToken's shape:
 * called via a normal fetch from the app's own WebView so the resulting
 * refresh cookie lands in the context that will actually use it, rather
 * than relying on any cookie the ASWebAuthenticationSession's own callback
 * response might have set.
 */
export async function exchangeGoogleNativeCode(code: string): Promise<{ access_token: string }> {
  const res = await fetch(`${AUTH_BASE}/google/native-exchange`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as TokenResponse;
  await keepNativeRefreshToken(data);
  return { access_token: data.access_token };
}

/**
 * Sign in (or invite-gated sign up) with Apple (MysteryMixClub-4vii.9,
 * Guideline 4.8). Unlike Google's native fix, there's no one-time exchange
 * code here: `ASAuthorizationController` runs entirely inside the app with
 * no browser hand-off, so this call itself is already the app's own fetch
 * from its own WebView — the session is issued directly. Thrown ApiErrors
 * carry the backend's real detail string (invite-required, account-exists
 * conflict, or a generic verification failure) for the caller to show.
 */
export async function signInWithApple(
  identityToken: string,
  inviteToken?: string | null,
): Promise<{ access_token: string }> {
  const res = await fetch(`${AUTH_BASE}/apple/native-verify`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      identity_token: identityToken,
      invite_token: inviteToken ?? undefined,
    }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  const data = (await res.json()) as TokenResponse;
  await keepNativeRefreshToken(data);
  return { access_token: data.access_token };
}

/** The outcome of trying to restore the session: a fresh access token, no
 *  session to restore, or no network to ask (MysteryMixClub-ga4y), which must
 *  not be mistaken for being signed out. */
export type SessionRefresh =
  { kind: "ok"; access_token: string } | { kind: "none" } | { kind: "offline" };

export async function refreshSession(): Promise<SessionRefresh> {
  let res: Response;
  try {
    res = await fetch(`${AUTH_BASE}/refresh`, {
      method: "POST",
      credentials: "include",
      headers: await nativeRefreshHeaders(),
    });
  } catch {
    reportNetworkFailure();
    return { kind: "offline" };
  }
  reportNetworkSuccess();
  // The server rejected the session outright (logged out elsewhere, expired):
  // the iOS app's saved token is dead, so stop sending it. Any other failure
  // (offline, a 5xx) keeps it for the next try.
  if (res.status === 401 && IS_NATIVE_BUILD) await clearRefreshToken();
  if (!res.ok) return { kind: "none" };
  try {
    const data = (await res.json()) as TokenResponse;
    return { kind: "ok", access_token: data.access_token };
  } catch {
    return { kind: "none" };
  }
}

/**
 * Exchange the refresh token for a fresh access token, or null when there's no
 * usable session. A network failure also resolves to null here; callers that
 * must tell "offline" from "signed out" use refreshSession().
 */
export async function refresh(): Promise<{ access_token: string } | null> {
  const result = await refreshSession();
  return result.kind === "ok" ? { access_token: result.access_token } : null;
}

/** Invalidate the current session and clear the refresh cookie. Idempotent.
 *  The iOS app also sends its access token, so the server can still find the
 *  session if the Keychain has no refresh token to send (ADR 0037), and drops
 *  its saved token whatever the outcome. */
export async function logout(): Promise<void> {
  try {
    const headers = await nativeRefreshHeaders();
    if (IS_NATIVE_BUILD && accessToken) headers.Authorization = `Bearer ${accessToken}`;
    await fetch(`${AUTH_BASE}/logout`, {
      method: "POST",
      credentials: "include",
      headers,
    });
  } finally {
    if (IS_NATIVE_BUILD) await clearRefreshToken();
  }
}

/** Invalidate all sessions for the current user. */
export async function logoutAll(): Promise<void> {
  try {
    await fetch(`${AUTH_BASE}/logout-all`, {
      method: "POST",
      credentials: "include",
      headers: await nativeRefreshHeaders(),
    });
  } finally {
    if (IS_NATIVE_BUILD) await clearRefreshToken();
  }
}

type RequestOptions = RequestInit & {
  /** Set false to skip the silent-refresh retry (used internally to avoid loops). */
  retryOnUnauthorized?: boolean;
};

/**
 * Authenticated fetch wrapper. Attaches `Authorization: Bearer <token>` when an
 * access token is present and, on a 401, performs ONE silent refresh and retries
 * the original request with the new token. If the refresh fails, the in-memory
 * token is cleared and the 401 is surfaced to the caller (unauthenticated).
 *
 * No Bearer-protected endpoints exist yet, but this is the deliverable
 * "silent refresh on authenticated requests" and is ready for /users/me etc.
 *
 * `path` is relative to the API base, e.g. "/api/v1/users/me".
 */
export async function authenticatedRequest(
  path: string,
  options: RequestOptions = {},
): Promise<Response> {
  const { retryOnUnauthorized = true, headers, ...rest } = options;

  const buildHeaders = (): HeadersInit => {
    const merged = new Headers(headers);
    if (accessToken) merged.set("Authorization", `Bearer ${accessToken}`);
    return merged;
  };

  // A request that gets no response at all means we're offline
  // (MysteryMixClub-ga4y); any response means the API is reachable.
  const send = async (): Promise<Response> => {
    try {
      const response = await fetch(`${API_BASE_URL}${path}`, {
        ...rest,
        credentials: "include",
        headers: buildHeaders(),
      });
      reportNetworkSuccess();
      return response;
    } catch (error) {
      reportNetworkFailure();
      throw error;
    }
  };

  const res = await send();

  if (res.status !== 401 || !retryOnUnauthorized) {
    return res;
  }

  // One silent refresh attempt, then retry the original request once.
  const refreshed = await refresh();
  if (!refreshed) {
    accessToken = null;
    return res;
  }
  accessToken = refreshed.access_token;

  return send();
}

/** Register this device for push notifications (MysteryMixClub-4vii.27,
 *  IOS-04). Upsert by device_token server-side -- safe to call on every app
 *  launch and login. Throws on any non-2xx (including a 401 from an expired
 *  session): the caller reports a device as registered only if this resolves
 *  (MysteryMixClub-4vii.32). */
export async function registerPushToken(deviceToken: string): Promise<void> {
  const res = await authenticatedRequest("/api/v1/users/me/push-token", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ device_token: deviceToken }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Remove this device's push registration (called on logout -- PRD IOS-04:
 *  "remove account associations on logout or deletion"). Throws on any non-2xx
 *  so the caller can tell the registration was NOT removed. Belt and braces:
 *  the server itself drops a session's devices when that session logs out
 *  (MysteryMixClub-4vii.36, ADR 0034), so this covers a device the server's own
 *  cleanup does not reach (a row with no session). Never a user-facing error:
 *  logout proceeds either way (MysteryMixClub-4vii.32). */
export async function unregisterPushToken(deviceToken: string): Promise<void> {
  const params = new URLSearchParams({ device_token: deviceToken });
  const res = await authenticatedRequest(`/api/v1/users/me/push-token?${params.toString()}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Fetch the current user's profile. Bearer-auth via authenticatedRequest. */
export async function getMe(): Promise<UserProfile> {
  const res = await authenticatedRequest("/api/v1/users/me");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as UserProfile;
}

/** Accept the Terms of Service / Privacy Policy, optionally setting the
 *  display name in the same request (MYS-183 onboarding/consent gate). The
 *  server stamps its own acceptance timestamp — nothing client-supplied is
 *  trusted for that. Returns the updated profile. */
export async function acceptTerms(displayName?: string): Promise<UserProfile> {
  const body: Record<string, unknown> = { accept_terms: true };
  if (displayName !== undefined) body.display_name = displayName;
  const res = await authenticatedRequest("/api/v1/users/me", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as UserProfile;
}

/** Set the current user's display name (1–50 chars, trimmed server-side).
 *  Returns the updated profile. */
export async function updateDisplayName(displayName: string): Promise<UserProfile> {
  const res = await authenticatedRequest("/api/v1/users/me", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ display_name: displayName }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as UserProfile;
}

/** Set the current user's preferred streaming service (or null to clear).
 *
 *  No caller since the /profile picker was pulled on 2026-08-11 (see
 *  ProfileScreen's note). Kept deliberately: the endpoint is live, the stored
 *  value is still read everywhere to order platform links, and the control is
 *  expected back. Not dead code. */
export async function updatePreferredService(
  service: "spotify" | "youtube" | "deezer" | null,
): Promise<UserProfile> {
  const res = await authenticatedRequest("/api/v1/users/me", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ preferred_service: service }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as UserProfile;
}

/** Update any subset of the three independent notification toggles
 *  (MysteryMixClub-4vii.28, IOS-04) -- email lifecycle/reminder emails, push
 *  lifecycle updates, push deadline reminders. Each omitted field is left
 *  untouched server-side. Returns the updated profile. */
export async function updateNotificationPreferences(
  updates: Partial<{
    email_notifications: boolean;
    push_lifecycle_enabled: boolean;
    push_deadline_reminders_enabled: boolean;
  }>,
): Promise<UserProfile> {
  const res = await authenticatedRequest("/api/v1/users/me", {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(updates),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as UserProfile;
}

/** Set a password on an account that doesn't have one yet
 *  (MysteryMixClub-ali8.4/ali8.6, ADR 0007). Throws 409 (via ApiError) if one
 *  is already set -- use forgotPassword/resetPassword to change it instead. */
export async function setPassword(password: string): Promise<{ message: string }> {
  const res = await authenticatedRequest("/api/v1/users/me/password", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { message: string };
}

/** Begin linking a Google identity onto the current account
 *  (MysteryMixClub-ali8.4/ali8.6, ADR 0007): returns Google's consent URL to
 *  redirect to. Mirrors connectSpotify's shape -- an authenticated fetch
 *  call, not a direct link, since a top-level navigation can't carry the
 *  Bearer token; the caller does `window.location.href = authorize_url`
 *  itself once it has the response. */
export async function startGoogleLink(): Promise<{ authorize_url: string }> {
  const res = await authenticatedRequest("/api/v1/users/me/google/link");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { authorize_url: string };
}

/** Delete the current user's account (right to be forgotten). Throws 409 if
 *  the user organizes an active club. */
export async function deleteAccount(): Promise<void> {
  const res = await authenticatedRequest("/api/v1/users/me", { method: "DELETE" });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Fetch a JSON dump of the caller's own data (right of access / portability,
 *  MYS-185): profile, submissions, votes, notes, club memberships. Returns
 *  the raw parsed object — the caller decides what to do with it (e.g. trigger
 *  a file download), so this isn't typed beyond "some JSON object". */
export async function exportMyData(): Promise<Record<string, unknown>> {
  const res = await authenticatedRequest("/api/v1/users/me/export");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Record<string, unknown>;
}

/** A weekday name for weekly-anchor deadline mode (ADR 0021), matching the
 *  API's wire spelling exactly (never an index — Monday=0 is a storage
 *  detail the client never sees). */
export type Weekday =
  "monday" | "tuesday" | "wednesday" | "thursday" | "friday" | "saturday" | "sunday";

/** A club as returned by the backend (GET/POST /api/v1/clubs). */
export type Club = {
  id: string;
  name: string;
  description: string | null;
  organizer_id: string;
  total_mixes: number;
  votes_per_player: number;
  /** How many songs a player may submit per mix (MYS-116). Fixed at club
   *  setup; 1 = classic one-song behaviour, max 5. */
  songs_per_submission: number;
  current_mix: number;
  state: string;
  /** Admin-set default participation mode for the club (MYS-112). A member's
   *  own setting lives on their membership (getMyMembership), not here. */
  default_vibe_mode: boolean;
  /** Hour-granular deadline windows stamped onto each mix when it opens
   *  (MYS-158/160). Bounds: 4–168 hours (1 week). Only used in "duration"
   *  deadline_mode. */
  submission_window_hours: number;
  voting_window_hours: number;
  /** Alternate deadline scheme (ADR 0021): "duration" (the window-hours
   *  fields above) or "weekly_anchor" (a fixed weekday/time per phase, in
   *  `timezone`, below). */
  deadline_mode: "duration" | "weekly_anchor";
  timezone: string;
  submission_weekday: Weekday | null;
  /** "HH:MM:SS" wall-clock time in `timezone`. */
  submission_time: string | null;
  voting_weekday: Weekday | null;
  voting_time: string | null;
  created_at: string;
  completed_at: string | null;
  /** Whether *you* administer this club — the organizer or a promoted
   *  co-organizer (MYS-99). Only `GET /clubs` computes it; `null` elsewhere
   *  means "not answered here", which is deliberately not the same as `false`.
   *
   *  Do not re-derive this from `organizer_id`: that misses co-organizers, who
   *  hold full operational parity. */
  viewer_is_admin: boolean | null;
};

/** The caller's own per-club participation setting (GET/PATCH
 *  /clubs/:id/membership). Vibing is private — this is only ever the caller's
 *  own setting, never another member's. */
export type Membership = {
  club_id: string;
  user_id: string;
  vibe_mode: boolean;
};

/** A member of a club (GET /api/v1/clubs/:id/members). `is_admin` is true
 *  for the fixed organizer or anyone holding the co-organizer `"admin"` role
 *  (MYS-99). */
export type ClubMember = {
  user_id: string;
  display_name: string;
  joined_at: string;
  is_organizer: boolean;
  is_admin: boolean;
  /** MysteryMixClub-4vii.42: true when the viewer has blocked this member, so
   *  the members UI can badge the row and offer unblock. Undefined/null on
   *  responses that don't compute the viewer relation (e.g. role changes). */
  blocked_by_me?: boolean | null;
};

/** An invite (POST /api/v1/clubs/:id/invites, or POST /api/v1/admin/invites
 *  for a platform invite). ``club_id`` is null for a platform invite
 *  (MYS-182): grants signup only, no club attachment. */
export type Invite = {
  id: string;
  club_id: string | null;
  token: string;
  created_by: string;
  created_at: string;
  expires_at: string | null;
};

/** Public preview of an invite shown before joining (GET /api/v1/invites/:token).
 *  ``club_id``/``club_name``/``member_count`` are null for a platform
 *  invite (MYS-182) — there's no club to preview, just a signup grant. */
export type InvitePreview = {
  club_id: string | null;
  club_name: string | null;
  member_count: number | null;
  /** True when the viewer is already an active member of this club — the
   *  caller should redirect straight in rather than showing the join screen,
   *  most relevant on an otherwise-expired link (MYS-181). Always false for
   *  a platform invite. */
  already_member: boolean;
  /** Set when a club-less invite travels with a person-to-person mystery mix
   *  (MysteryMixClub-ucsmr6): once signed in, open that mix instead of home. */
  mix_id?: string | null;
};

/** Create a new club. Returns the created Club on 201. Only the provided
 *  fields are serialized; JSON.stringify drops undefined optional keys. */
export async function createClub(input: {
  name: string;
  total_mixes: number;
  votes_per_player?: number;
  songs_per_submission?: number;
  description?: string;
  default_vibe_mode?: boolean;
  submission_window_hours?: number;
  voting_window_hours?: number;
  deadline_mode?: "duration" | "weekly_anchor";
  timezone?: string;
  submission_weekday?: Weekday;
  submission_time?: string;
  voting_weekday?: Weekday;
  voting_time?: string;
}): Promise<Club> {
  const res = await authenticatedRequest("/api/v1/clubs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Club;
}

/** Get all clubs for the current user. */
export async function getClubs(): Promise<Club[]> {
  const res = await authenticatedRequest("/api/v1/clubs");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Club[];
}

/** Get a single club by id. */
export async function getClub(id: string): Promise<Club> {
  const res = await authenticatedRequest(`/api/v1/clubs/${id}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Club;
}

/** Get the members of a club. */
export async function getClubMembers(id: string): Promise<ClubMember[]> {
  const res = await authenticatedRequest(`/api/v1/clubs/${id}/members`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as ClubMember[];
}

/** All-time vote leaderboard for a club (MYS-157): ranked members by total
 *  votes received across all closed mixes, with 0-vote members included. */
export async function getClubLeaderboard(id: string): Promise<LeaderboardEntry[]> {
  const res = await authenticatedRequest(`/api/v1/clubs/${id}/leaderboard`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as LeaderboardEntry[];
}

// --------------------------------------------------------------------------- //
// Club song list (MysteryMixClub-ps1w.2): every song ever submitted to any of
// a club's CLOSED mixes.
// --------------------------------------------------------------------------- //

/** A note on a club song entry -- same shape as the mix reveal's ResultNote. */
export type ClubSongNote = {
  body: string;
  author_display_name: string;
  created_at: string;
};

/** A voter on a club song entry -- always populated, since every entry here
 *  belongs to an already-closed mix (MYS-173 anonymity no longer applies). */
export type ClubSongVoter = {
  user_id: string;
  display_name: string;
  weight: number;
};

/** One song ever submitted to the club, across its closed mixes only -- the
 *  club's currently active mix (open_submission/open_voting) doesn't appear
 *  here until it closes, matching GET /mixes/:id/submissions' own rule. */
export type ClubSong = {
  submission_id: string;
  user_id: string;
  submitter_display_name: string;
  mix_id: string;
  mix_number: number;
  theme: string | null;
  isrc: string | null;
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  submitter_note: string | null;
  notes: ClubSongNote[];
  vote_count: number;
  voters: ClubSongVoter[];
  created_at: string;
};

/** Get every song ever submitted to the club, newest first. Sorting/searching
 *  happen client-side over this one list, same as /users/me/submissions. */
export async function getClubSongs(clubId: string): Promise<ClubSong[]> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/submissions`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as ClubSong[];
}

/** Update a club (organizer only). An explicit null description is sent as-is;
 *  only undefined keys are dropped by JSON.stringify. Returns the updated Club. */
export async function updateClub(
  id: string,
  input: {
    name?: string;
    description?: string | null;
    total_mixes?: number;
    songs_per_submission?: number;
    votes_per_player?: number;
    default_vibe_mode?: boolean;
    submission_window_hours?: number;
    voting_window_hours?: number;
    deadline_mode?: "duration" | "weekly_anchor";
    timezone?: string;
    submission_weekday?: Weekday;
    submission_time?: string;
    voting_weekday?: Weekday;
    voting_time?: string;
  },
): Promise<Club> {
  const res = await authenticatedRequest(`/api/v1/clubs/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Club;
}

/** Get the caller's own per-club participation (vibe) setting. */
export async function getMyMembership(clubId: string): Promise<Membership> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/membership`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Membership;
}

/** Remove a member from a club (organizer only). Resolves on 204. */
export async function removeMember(clubId: string, userId: string): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/members/${userId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Promote or demote a member to/from co-organizer (MYS-99). Callable by any
 *  current admin (the fixed organizer or another co-organizer) on another
 *  active member. The backend 409s if targeting the fixed `organizer_id` user
 *  (that role isn't toggleable). Returns the updated ClubMember. */
export async function updateMemberRole(
  clubId: string,
  userId: string,
  role: "admin" | "member",
): Promise<ClubMember> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/members/${userId}/role`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ role }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as ClubMember;
}

/** Generate an invite link for a club (organizer or member). Returns the Invite. */
export async function createInvite(clubId: string): Promise<Invite> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/invites`, {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Invite;
}

/** Delete a club (organizer only). Resolves on 204. The backend returns 409
 *  when the club is in progress; the calm detail message ("cannot delete a
 *  club that is in progress") is surfaced on the thrown ApiError. */
export async function deleteClub(clubId: string): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Validate an invite token and return a public club preview. Works for
 *  anyone with the link — authenticatedRequest attaches a bearer token when
 *  one is present (so the backend can compute `already_member`) but never
 *  requires one; the endpoint accepts anonymous callers too (MYS-181). */
export async function getInvitePreview(token: string): Promise<InvitePreview> {
  const res = await authenticatedRequest(`/api/v1/invites/${encodeURIComponent(token)}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as InvitePreview;
}

/** Join a club via invite token. Returns the joined Club on 200. */
export async function acceptInvite(token: string): Promise<Club> {
  const res = await authenticatedRequest(`/api/v1/invites/${encodeURIComponent(token)}/accept`, {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Club;
}

// --------------------------------------------------------------------------- //
// Song search & resolution (MYS-44 / MYS-17). Search is powered by Deezer
// (keyless); selecting a result resolves its URL via Odesli.
// --------------------------------------------------------------------------- //

/** Streaming platforms the app surfaces, matching the backend's normalized keys. */
export type PlatformKey =
  "spotify" | "youtube" | "youtubeMusic" | "deezer" | "appleMusic" | "bandcamp";

/** A canonical, platform-agnostic song resolved from a link or a search pick.
 *  `platforms` only contains the platforms that actually have a link. */
export type ResolvedSong = {
  title: string;
  artist: string | null;
  album: string | null;
  thumbnail_url: string | null;
  isrc: string | null;
  /** Set only for a source-only track (a Bandcamp/YouTube pick with no catalog
   *  ISRC, MYS-201); null for a normal catalog track. `source_key` is the exact
   *  identity (`youtube:<id>` / `bandcamp:<artist>/<slug>`) submitted in place of
   *  an isrc; `source_url` is the reconstructed page link. */
  source: "youtube" | "bandcamp" | null;
  source_key: string | null;
  source_url: string | null;
  /** Bandcamp's numeric track id, echoed back on submit for the embedded player
   *  (MYS-204); null for everything else. */
  bandcamp_track_id: string | null;
  platforms: Partial<Record<PlatformKey, string>>;
  /** The exact YouTube video id behind `platforms.youtube`, when one resolved.
   *  Echo it back on submit so the server doesn't spend a second YouTube search
   *  on the track you just picked (MysteryMixClub-0rkm). Null when nothing
   *  resolved, in which case the youtube link is a search deep link. */
  youtube_video_id: string | null;
  /** Where `youtube_video_id` came from (ADR 0044): "pasted" when it is the
   *  exact video in a YouTube link the user pasted, "api" when a YouTube search
   *  found it, null when there is no id. */
  youtube_video_id_origin: "pasted" | "api" | null;
  /** Display only, set when a pasted YouTube link matched a catalog track
   *  (ADR 0044): the video's own title, and whether it clearly disagrees with
   *  the catalog match. Uncertain means the titles or the parsed artist don't
   *  contain one another after normalizing case, accents, punctuation and
   *  "feat.", or the video title has a version word (cover, remix, live,
   *  acoustic, sped up, slowed, instrumental, karaoke, nightcore, reverb,
   *  mashup, bootleg, demo) the catalog title lacks. Never sent on submit. */
  pasted_video_title?: string | null;
  catalog_match_uncertain?: boolean;
};

/** A single search hit (GET /api/v1/songs/search). `resolve_url` is the platform
 *  URL handed back to POST /api/v1/songs/resolve when the user picks this track. */
export type SongSearchTrack = {
  id: string;
  title: string;
  artist: string | null;
  album: string | null;
  thumbnail_url: string | null;
  isrc: string | null;
  resolve_url: string | null;
};

/** Search response: up to 10 tracks, plus a flag asking the user to add an
 *  artist when the title alone was too ambiguous. */
export type SongSearchResults = {
  results: SongSearchTrack[];
  too_many_results: boolean;
};

/** Resolve input: either a pasted platform URL, or a known song identity from a
 *  search result (skips the URL-identification step on the server).
 *
 *  `allow_source_only` opts into source-only matches (MYS-201): off (default), a
 *  Bandcamp/YouTube link with no catalog ISRC still 404s exactly as before; on,
 *  it resolves to a source-only ResolvedSong (null isrc, `source`/`source_key`
 *  set). Only the paste flow ever sets it, and only as a retry after the default
 *  resolve misses. */
export type ResolveInput =
  | { url: string; allow_source_only?: boolean }
  | {
      title: string;
      artist?: string | null;
      isrc?: string | null;
      album?: string | null;
      thumbnail_url?: string | null;
      allow_source_only?: boolean;
    };

/** Resolve a song to its cross-service platform links. Pass a pasted link
 *  (`{ url }`) or a picked search result's identity. */
export async function resolveSong(input: ResolveInput): Promise<ResolvedSong> {
  const res = await authenticatedRequest("/api/v1/songs/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as ResolvedSong;
}

/** Search Deezer by title, optionally narrowed by artist. */
export async function searchSongs(q: string, artist?: string): Promise<SongSearchResults> {
  const params = new URLSearchParams({ q });
  if (artist && artist.trim()) {
    params.set("artist", artist.trim());
  }
  const res = await authenticatedRequest(`/api/v1/songs/search?${params.toString()}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SongSearchResults;
}

// --------------------------------------------------------------------------- //
// Mixes, submissions & playlist (MYS-18 / MYS-51 / MYS-53).
// --------------------------------------------------------------------------- //

/** A mix's lifecycle state. `pending` mixes are pre-created and not yet open. */
export type MixState = "pending" | "open_submission" | "open_voting" | "closed";

/** A mix within a club. `theme` is null until the organizer names the mix
 *  (mixes are auto-created as `pending` with no theme at club creation). */
export type Mix = {
  id: string;
  club_id: string;
  mix_number: number;
  theme: string | null;
  state: MixState;
  description: string | null;
  submission_deadline: string | null;
  voting_deadline: string | null;
  votes_per_player: number;
  created_at: string;
  closed_at: string | null;
  /** Submission progress (MYS-101): songs in so far, out of the club's active
   *  members. Shown as "X of Y submitted" while submissions are open. */
  submission_count: number;
  member_count: number;
  /** Whether the current viewer has submitted / voted in this mix. Used for
   *  confirmation indicators on the club-home mix tile. */
  viewer_submitted: boolean;
  viewer_voted: boolean;
  /** Voting progress (MYS-110): distinct voters and eligible voters (playing
   *  submitters). Shown as "X of Y voted" while voting is open. */
  voted_count: number;
  voting_eligible_count: number;
  /** Who's still missing (MysteryMixClub-xfq5, ADR 0027): null until more than
   *  half the relevant group has acted, then everyone who hasn't yet. Visible
   *  to every club member, not just organizers. */
  missing_submitters: MissingMember[] | null;
  missing_voters: MissingMember[] | null;
};

/** A club member with no submission/vote yet in the current mix, surfaced
 *  once more than half the club has already acted (MysteryMixClub-xfq5). */
export type MissingMember = {
  user_id: string;
  display_name: string;
};

/** A song submitted to a mix (GET .../submissions, .../submissions/mine). */
export type SubmissionResult = {
  id: string;
  mix_id: string;
  user_id: string;
  /** Null for a source-only track (MYS-201) — `source`/`source_url` identify it
   *  instead. */
  isrc: string | null;
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  note: string | null;
  participation_mode: string;
  created_at: string;
  club_previously_submitted: boolean;
};

/** One entry in a mix's voting playlist. Anonymous for everyone but the
 *  caller: `is_own` is true for the viewer's own submission (which they can't
 *  vote for), and never reveals any other submitter. */
export type PlaylistEntry = {
  submission_id: string;
  isrc: string | null;
  /** Set for a source-only track (Bandcamp/YouTube, no catalog ISRC — MYS-201):
   *  `source` drives the "BANDCAMP ONLY"/"YOUTUBE ONLY" badge, `source_url` is
   *  the exact page link. Null for a normal catalog track. */
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  // participation_mode is intentionally absent (MYS-112): vibing is private, so
  // the voting playlist never reveals which songs are vibers'.
  platforms: Partial<Record<PlatformKey, string>>;
  preferred_url: string | null;
  is_own: boolean;
  /** The submitter's optional context note, shown to all voters (MYS-150). */
  submitter_note: string | null;
};

/** A mix's voting playlist (GET /mixes/:id/playlist). `youtube_playlist_url`
 *  is a ready-to-open `watch_videos?video_ids=...` link for the whole mix, or
 *  null when no track resolved to YouTube; `youtube_track_count` is how many
 *  tracks made it into that link (0 when null). */
export type Playlist = {
  mix_id: string;
  mix_number: number;
  theme: string | null;
  state: MixState;
  entries: PlaylistEntry[];
  youtube_playlist_url: string | null;
  youtube_track_count: number;
  /** Voting progress (MYS-102): "X of Y voted or noted · Z just vibing".
   *  `voting_eligible` = playing participants (eligible voters), `voting_acted`
   *  = those who've voted or left a note, `vibing_count` = vibing participants. */
  voting_eligible: number;
  voting_acted: number;
  vibing_count: number;
};

/** Create a mix in a club (organizer only). */
export async function createMix(
  clubId: string,
  input: {
    theme: string;
    description?: string | null;
    votes_per_player?: number;
    submission_deadline?: string | null;
    voting_deadline?: string | null;
  },
): Promise<Mix> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/mixes`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix;
}

/** Get all mixes for a club (members). */
export async function getMixes(clubId: string): Promise<Mix[]> {
  const res = await authenticatedRequest(`/api/v1/clubs/${clubId}/mixes`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix[];
}

/** Get a single mix (members). */
export async function getMix(mixId: string): Promise<Mix> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix;
}

/** Update a mix — edit fields or advance its state (organizer only). */
export async function updateMix(
  mixId: string,
  input: {
    theme?: string | null;
    description?: string | null;
    state?: MixState;
    submission_deadline?: string | null;
    voting_deadline?: string | null;
  },
): Promise<Mix> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix;
}

/** Push a mix's voting deadline to an organizer-chosen time, up to 48h past
 *  the current deadline (organizer only, MYS-180). `votingDeadline` is an ISO
 *  datetime string. Only valid while the mix is still open_voting. */
export async function extendVotingDeadline(mixId: string, votingDeadline: string): Promise<Mix> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/extend-voting`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ voting_deadline: votingDeadline }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix;
}

/** Push a mix's submission deadline out by `hours` (1..168), added to the later
 *  of the current deadline and now (organizer only, MysteryMixClub-ef7m). Only
 *  valid while the mix is open_submission. */
export async function extendSubmissionDeadline(mixId: string, hours: number): Promise<Mix> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/extend-submission`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ hours }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Mix;
}

/** The fields needed to add or replace a submitted song. Shared by submitSong
 *  (add) and editSubmission (replace one). `participation_mode` is a per-player
 *  mix stance the backend keeps uniform across all your songs (MYS-116). */
export type SubmissionInput = {
  title: string;
  artist: string;
  /** Exactly one of `isrc` / `source_key` identifies the track (MYS-201): isrc
   *  for a catalog track, source_key (`youtube:<id>` / `bandcamp:<artist>/<slug>`)
   *  for a source-only Bandcamp/YouTube pick. The backend rejects both/neither. */
  isrc?: string | null;
  source_key?: string | null;
  /** Bandcamp's numeric track id from the resolve step, echoed back for the
   *  embedded player (MYS-204); omitted for everything else. */
  bandcamp_track_id?: string | null;
  /** The video id from the resolve step. Omitting it is safe — the backend just
   *  resolves it again, which is the duplicate YouTube call this exists to
   *  avoid (MysteryMixClub-0rkm). */
  youtube_video_id?: string | null;
  /** "pasted" when `youtube_video_id` is the exact video from a pasted link,
   *  echoed from the resolve step so the server stores it as user-supplied
   *  (ADR 0044); omitted otherwise. */
  youtube_video_id_origin?: "pasted" | null;
  album?: string | null;
  album_art_url?: string | null;
  note?: string | null;
  participation_mode?: "playing" | "vibing";
};

/** Add a song to a mix (MYS-116). Mix must be open_submission; the backend
 *  returns 409 once you've reached the club's songs-per-submission cap. */
export async function submitSong(mixId: string, input: SubmissionInput): Promise<SubmissionResult> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/submissions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SubmissionResult;
}

/** Replace one of your songs in a mix wholesale (MYS-116). Setting
 *  `participation_mode` updates the stance across all your songs (uniform). */
export async function editSubmission(
  mixId: string,
  submissionId: string,
  input: SubmissionInput,
): Promise<SubmissionResult> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/submissions/${submissionId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SubmissionResult;
}

/** Update only the submitter note on an existing submission without replacing the
 *  track (MYS-150). The mix must still be open_submission. Pass null to clear. */
export async function updateSubmissionNote(
  mixId: string,
  submissionId: string,
  note: string | null,
): Promise<SubmissionResult> {
  const res = await authenticatedRequest(
    `/api/v1/mixes/${mixId}/submissions/${submissionId}/note`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ note }),
    },
  );
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SubmissionResult;
}

/** Remove one of your songs from a mix (MYS-116). Resolves on 204. */
export async function deleteSubmission(mixId: string, submissionId: string): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/submissions/${submissionId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Get your songs for a mix (MYS-116) — a list of up to the club's cap,
 *  oldest first. Empty when you haven't submitted yet. */
export async function getMySubmissions(mixId: string): Promise<SubmissionResult[]> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/submissions/mine`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SubmissionResult[];
}

/** Get a mix's anonymous voting playlist (available once voting opens). */
export async function getPlaylist(mixId: string): Promise<Playlist> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/playlist`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Playlist;
}

// --- Spotify playlist generation (MYS-83, MYS-169) ----------------------- //

/** Whether the server has Spotify configured at all, and whether the shared
 *  MysteryMixClub playlist account is connected (MYS-169) — not the calling
 *  user's own connection; no member connects their own account anymore. */
export type SpotifyStatus = {
  configured: boolean;
  connected: boolean;
};

/** Is Spotify configured, and is the shared playlist account connected? */
export async function getSpotifyStatus(): Promise<SpotifyStatus> {
  const res = await authenticatedRequest("/api/v1/spotify/status");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SpotifyStatus;
}

/** Begin the connect flow: returns the Spotify consent URL to redirect to.
 *  `returnTo` is an in-app path (e.g. the current mix) the callback lands on
 *  after consent, so the user comes back where they started.
 *
 *  Dormant (MYS-169): no mix-page UI calls this anymore now that playlist
 *  generation runs off one shared account. Kept for ops to (re)connect that
 *  shared account, and in case per-user OAuth is ever revived. */
export async function connectSpotify(returnTo?: string): Promise<{ authorize_url: string }> {
  const path = returnTo
    ? `/api/v1/spotify/connect?return_to=${encodeURIComponent(returnTo)}`
    : "/api/v1/spotify/connect";
  const res = await authenticatedRequest(path);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { authorize_url: string };
}

/** Queue status of a mix's background playlist-generation job (MYS-258, ADR
 *  0006) — null when generation has never been triggered for this mix (e.g.
 *  it hasn't opened for voting yet). */
export type PlaylistJobStatus = "queued" | "running" | "complete" | "failed";

/** Read-only: the mix's existing Spotify playlist link, or null if
 *  generation hasn't run (or hasn't matched anything) yet (MYS-169, MYS-176).
 *  Generation is automatic, triggered on the voting_open transition — this
 *  never triggers it itself. `status` (MYS-258) reflects the background job
 *  the transition enqueues; callers poll while it's queued/running. */
export async function getSpotifyPlaylistLink(mixId: string): Promise<{
  playlist_url: string | null;
  unmatched: UnmatchedTrack[];
  overflow_youtube_url: string | null;
  status: PlaylistJobStatus | null;
}> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/spotify-playlist`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as {
    playlist_url: string | null;
    unmatched: UnmatchedTrack[];
    overflow_youtube_url: string | null;
    status: PlaylistJobStatus | null;
  };
}

/** Why a mix submission didn't make an auto-generated playlist (MYS-201):
 *  `source_only` — a Bandcamp/YouTube track with no ISRC that can never match the
 *  service's catalog; `no_catalog_match` — a catalog track the service couldn't
 *  find. Drives the calm, informational gap summary near the playlist links. */
export type UnmatchedReason = "source_only" | "no_catalog_match";

export type UnmatchedTrack = {
  submission_id: string;
  title: string;
  artist: string;
  reason: UnmatchedReason;
  /** Set for a `source_only` track (Bandcamp/YouTube, no catalog ISRC — MYS-201):
   *  `source_url` links the exact page so the gap summary can offer it. Both null
   *  for a `no_catalog_match` track, which has nowhere to send the listener. */
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
};

export type ApplePlaylistResult = {
  /** Apple Music's Library, not the playlist itself — iOS can't deep-link to a
   *  library playlist (MYS-190). `playlist_name` is what locates it. Used on
   *  mobile; desktop prefers `direct_playlist_url`. */
  playlist_url: string;
  /** The exact playlist — desktop only (MYS-214). Relies on undocumented Apple
   *  web-player URL resolution that dead-ends in the native iOS app. */
  direct_playlist_url: string;
  playlist_name: string;
  track_count: number;
  total_count: number;
  unmatched: UnmatchedTrack[];
};

/** The developer token MusicKit JS needs to run Apple's sign-in popup (MYS-108).
 *  Null when Apple Music isn't configured on this deployment — a normal state,
 *  in which the caller hides the Apple option entirely. */
export async function getAppleDeveloperToken(): Promise<{ token: string | null }> {
  const res = await authenticatedRequest("/api/v1/apple-music/developer-token");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { token: string | null };
}

/** The caller's OWN Apple playlist link for a mix, or null (MYS-108).
 *  Apple library playlists can't be made public (MYS-107), so this is personal:
 *  it opens only for the user who generated it. */
export async function getApplePlaylistLink(mixId: string): Promise<{
  playlist_url: string | null;
  direct_playlist_url: string | null;
  playlist_name: string | null;
}> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/apple-playlist`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as {
    playlist_url: string | null;
    direct_playlist_url: string | null;
    playlist_name: string | null;
  };
}

/** Generate the mix's playlist in the caller's Apple Music library (MYS-108).
 *  Throws ApiError(401) when the Music User Token is expired/revoked — the
 *  caller should re-run the MusicKit popup rather than show a dead end. */
export async function createApplePlaylist(
  mixId: string,
  musicUserToken: string,
): Promise<ApplePlaylistResult> {
  // getTimezoneOffset() is minutes to add to LOCAL to get UTC — the server wants
  // the opposite, so negate it. Lets a rebuilt playlist's "[revised on HH:MM]"
  // read in the member's own clock rather than UTC.
  const tzOffsetMinutes = -new Date().getTimezoneOffset();
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/apple-playlist`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      music_user_token: musicUserToken,
      tz_offset_minutes: tzOffsetMinutes,
    }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as ApplePlaylistResult;
}

/** Get all submissions for a mix (revealed only after it closes). */
export async function getMixSubmissions(mixId: string): Promise<SubmissionResult[]> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/submissions`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as SubmissionResult[];
}

// --------------------------------------------------------------------------- //
// Mix results / reveal (MYS-23 / MYS-24). Available only once a mix is
// closed (GET /mixes/:id/results → 409 while still open).
// --------------------------------------------------------------------------- //

/** A note shown in the reveal — body + author, no edit affordances.
 *  id/author_id (MysteryMixClub-4vii.39): needed to report the note via
 *  POST /reports and to hide that action on the viewer's own. */
export type ResultNote = {
  id: string;
  author_id: string;
  body: string;
  author_display_name: string;
  created_at: string;
};

/** A voter identified on the closed-mix reveal (MYS-173). Voting stays
 *  anonymous through open_voting; this only ever appears once a mix is
 *  closed. */
export type ResultVoter = {
  user_id: string;
  display_name: string;
  /** How many of their allowance this voter put on the song (ADR 0014). One
   *  entry per voter regardless — the reveal renders "Dawn ×3". */
  weight: number;
};

/** A revealed submission: submitter named, vote total, and the notes it drew. */
export type ResultSubmission = {
  submission_id: string;
  user_id: string;
  submitter_display_name: string;
  /** Null for a source-only track (MYS-201) — `source`/`source_url` identify it
   *  instead. */
  isrc: string | null;
  /** Set for a source-only track (Bandcamp/YouTube, no catalog ISRC — MYS-201):
   *  `source` drives the "BANDCAMP ONLY"/"YOUTUBE ONLY" badge, `source_url` is the
   *  exact page link. Null for a normal catalog track. */
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  // participation_mode is intentionally absent (MYS-112): the reveal never shows
  // who vibed.
  /** Playback links so the reveal tiles are playable. */
  platforms: Partial<Record<PlatformKey, string>>;
  submitter_note: string | null;
  vote_count: number;
  notes: ResultNote[];
  /** Who voted for this song (MYS-173), name-sorted. Absent from the vibe-safe
   *  WinnerReveal/RevealPick shapes by design — a vibing viewer never sees
   *  voter identity, matching the existing no-vote-count rule (MYS-112). */
  voters: ResultVoter[];
};

/** One ranked player on the leaderboard — every submitter competes, vibers
 *  included (MYS-112). */
export type LeaderboardEntry = {
  user_id: string;
  display_name: string;
  vote_count: number;
  rank: number;
};

/** A submission that drew the most notes this mix (ties yield several). */
export type MostNotedWinner = {
  submission_id: string;
  title: string;
  artist: string;
  note_count: number;
  notes: ResultNote[];
};

/** The vibe-safe winner shape shown to a vibing viewer (MYS-112): named, no
 *  vote count. */
export type WinnerReveal = {
  submission_id: string;
  title: string;
  artist: string;
  submitter_display_name: string;
};

/** A vibe-safe pick shown to a vibing viewer (MYS-134): a submitted song with
 *  submitter + notes, but no vote count. */
export type RevealPick = {
  submission_id: string;
  submitter_display_name: string;
  title: string;
  artist: string;
  /** Set for a source-only track (Bandcamp/YouTube, no catalog ISRC — MYS-201):
   *  `source` drives the "BANDCAMP ONLY"/"YOUTUBE ONLY" badge, `source_url` is the
   *  exact page link. Null for a normal catalog track. */
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  /** Playback links so the tiles are playable. */
  platforms: Partial<Record<PlatformKey, string>>;
  submitter_note: string | null;
  notes: ResultNote[];
};

/** A closed mix's reveal (GET /mixes/:id/results). The reveal is gated by the
 *  viewer's participation mode (MYS-112): a player gets the full reveal
 *  (`submissions` + `leaderboard`); a viber (`viewer_is_vibing`) gets only
 *  `winners` + `picks` + `most_noted`, with `submissions`/`leaderboard` empty so
 *  no vote counts or rankings leak. `picks` is the unscored tracklist a viber
 *  sees (MYS-134). `most_noted.winners` is empty when the mix drew no notes. */
export type MixResults = {
  mix_id: string;
  mix_number: number;
  theme: string | null;
  state: MixState;
  viewer_is_vibing: boolean;
  submissions: ResultSubmission[];
  leaderboard: LeaderboardEntry[];
  most_noted: { note_count: number; winners: MostNotedWinner[] };
  winners: WinnerReveal[];
  picks: RevealPick[];
};

/** Get a closed mix's reveal results. Backend returns 409 while the mix is
 *  still open, surfaced here as an ApiError. */
export async function getResults(mixId: string): Promise<MixResults> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/results`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as MixResults;
}

// --------------------------------------------------------------------------- //
// My submission history (MysteryMixClub-ps1w.1): every song the caller has
// ever submitted, across every club.
// --------------------------------------------------------------------------- //

/** One song the caller has ever submitted, with the club/mix it went to.
 *  `vote_count`/`voters` are null/empty until that mix closes (MYS-173
 *  anonymity, same rule the reveal follows) -- null rather than 0 so the
 *  client can't mistake "hidden" for "actually zero votes so far". `notes`
 *  follows the same open-voting visibility GET /submissions/:id/notes already
 *  enforces: only the caller's own notes appear before the mix closes, then
 *  the full set. */
export type MySubmission = {
  submission_id: string;
  club_id: string;
  club_name: string;
  mix_id: string;
  mix_number: number;
  theme: string | null;
  state: MixState;
  isrc: string | null;
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  submitter_note: string | null;
  notes: ResultNote[];
  vote_count: number | null;
  voters: ResultVoter[];
  created_at: string;
};

/** Get the caller's full submission history, newest first. Sorting/searching
 *  happen client-side over this one list -- there's no pagination convention
 *  elsewhere in the API, and this app's invite-only, friend-group scale
 *  doesn't call for introducing one here. */
export async function getMySubmissionHistory(): Promise<MySubmission[]> {
  const res = await authenticatedRequest("/api/v1/users/me/submissions");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as MySubmission[];
}

// --------------------------------------------------------------------------- //
// Votes (MYS-20).
// --------------------------------------------------------------------------- //

/** The caller's votes for a mix (POST/GET .../votes). `submission_ids` is the
 *  full set the caller has cast; `count` mirrors its length. */
export type Votes = {
  mix_id: string;
  submission_ids: string[];
  count: number;
  votes_per_player: number;
};

/** One entry in the vote counts tally — shows the song and how many votes it has,
 *  but NOT who voted or any notes (notes revealed only at mix close). */
export type VoteCountEntry = {
  submission_id: string;
  title: string;
  artist: string;
  vote_count: number;
};

/** Vote counts for all songs in a mix (GET .../vote-counts). Shows the running
 *  tally during voting. The caller can see how many votes each song has, but
 *  notes remain hidden until the mix closes. */
export type VoteCounts = {
  mix_id: string;
  entries: VoteCountEntry[];
};

/** Replace the caller's votes for a mix with `submissionIds` (idempotent).
 *  Mix must be open_voting. Backend rejects an empty set (409). */
export async function castVotes(mixId: string, submissionIds: string[]): Promise<Votes> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/votes`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ submission_ids: submissionIds }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Votes;
}

/** Get the caller's current votes for a mix (empty when nothing is cast). */
export async function getMyVotes(mixId: string): Promise<Votes> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/votes/mine`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Votes;
}

/** Get vote counts for all songs in a mix. Shows running tally during voting
 *  without revealing notes (notes appear only after mix closes). */
export async function getVoteCounts(mixId: string): Promise<VoteCounts> {
  const res = await authenticatedRequest(`/api/v1/mixes/${mixId}/vote-counts`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as VoteCounts;
}

// --------------------------------------------------------------------------- //
// Notes (MYS-21).
// --------------------------------------------------------------------------- //

/** A note left on a submission during voting (POST/GET .../notes). Allowed only
 *  while the mix is open_voting; eligible on any song (playing or vibing). */
export type Note = {
  id: string;
  submission_id: string;
  mix_id: string;
  author_id: string;
  author_display_name: string;
  body: string;
  created_at: string;
};

/** Leave a note on a submission (body 1–280 chars). Mix must be open_voting
 *  (backend returns 409 otherwise). Returns the created Note. */
export async function addNote(submissionId: string, body: string): Promise<Note> {
  const res = await authenticatedRequest(`/api/v1/submissions/${submissionId}/notes`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ body }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Note;
}

/** Edit the caller's own note on a submission (body 1–280 chars). Mix must
 *  still be open_voting; 404s if the caller has no note yet — POST first via
 *  addNote (MYS-257: one note per player per song, PATCH is how they revise
 *  it). Returns the updated Note. */
export async function editNote(submissionId: string, body: string): Promise<Note> {
  const res = await authenticatedRequest(`/api/v1/submissions/${submissionId}/notes`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ body }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Note;
}

/** Get the notes left on a submission, ordered oldest-first. */
export async function getNotes(submissionId: string): Promise<Note[]> {
  const res = await authenticatedRequest(`/api/v1/submissions/${submissionId}/notes`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Note[];
}

// --------------------------------------------------------------------------- //
// Reports (MysteryMixClub-4vii.13) -- App Store Guideline 1.2's minimum bar
// for a UGC app: a way to flag another member's content for review. v1
// covers only notes (the one freeform, attributed surface a member sees from
// other members) and is deliberately just persistence -- no admin UI yet.
// --------------------------------------------------------------------------- //

export type ReportReason = "inappropriate_content" | "harassment" | "spam" | "other";

export async function reportNote(
  noteId: string,
  reason: ReportReason,
  detail?: string,
): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/reports`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      content_type: "note",
      content_id: noteId,
      reason,
      detail: detail || undefined,
    }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

// --------------------------------------------------------------------------- //
// Blocks (MysteryMixClub-4vii.42) -- Guideline 1.2's other half: members can
// block an abusive user, not just report their content. A block is
// one-directional and quiet: it only filters the blocker's own reads (the
// blocked member's notes disappear from every surface the blocker can see);
// the blocked member is never told and nothing changes for them. Persisted
// server-side; the read-side enforcement is the backend's, not the client's.
// --------------------------------------------------------------------------- //

/** One entry of the caller's block list (GET /api/v1/users/me/blocks). */
export type BlockedUser = {
  user_id: string;
  display_name: string;
  created_at: string;
};

export async function listBlocks(): Promise<BlockedUser[]> {
  const res = await authenticatedRequest("/api/v1/users/me/blocks");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as BlockedUser[];
}

/** Block a fellow (current or former) club member. Idempotent: re-blocking
 *  someone already blocked returns the standing block. */
export async function blockUser(userId: string): Promise<BlockedUser> {
  const res = await authenticatedRequest("/api/v1/users/me/blocks", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as BlockedUser;
}

export async function unblockUser(userId: string): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/users/me/blocks/${userId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

// --------------------------------------------------------------------------- //
// Platform admin (MYS-128). Every endpoint here is platform-admin-only; the
// backend returns 403 for non-admins. The UI gates the whole page on
// `is_platform_admin` from /users/me so these are never called by others.
// --------------------------------------------------------------------------- //

/** A user as surfaced in the admin search results (GET /api/v1/admin/users). */
export type AdminUser = {
  id: string;
  email: string;
  display_name: string;
  created_at: string;
};

/** Search users by an email substring (platform-admin only). */
export async function adminSearchUsers(email: string): Promise<AdminUser[]> {
  const res = await authenticatedRequest(`/api/v1/admin/users?email=${encodeURIComponent(email)}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as AdminUser[];
}

/** Hard-delete a user and all their data (platform-admin only). Resolves on 204.
 *  The backend returns 409 on a self-delete; that detail surfaces on the error. */
export async function adminDeleteUser(userId: string): Promise<void> {
  const res = await authenticatedRequest(`/api/v1/admin/users/${userId}`, {
    method: "DELETE",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
}

/** Generate a platform invite (MYS-182, platform-admin only): grants signup
 *  only, no club attachment. Same shareable-link shape as a club invite. */
export async function adminCreateInvite(): Promise<Invite> {
  const res = await authenticatedRequest("/api/v1/admin/invites", {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as Invite;
}

/** Platform-wide aggregate snapshot (GET /api/v1/admin/metrics). Field names
 *  are the backend's own — this response isn't aliased, so it stays snake_case.
 *  `avg_submissions_per_mix` is averaged over mixes that received at least one
 *  submission, not over every mix that exists. */
export type AdminMetrics = {
  total_users: number;
  total_clubs: number;
  active_clubs: number;
  complete_clubs: number;
  abandoned_clubs: number;
  total_mixes: number;
  pending_mixes: number;
  open_submission_mixes: number;
  open_voting_mixes: number;
  closed_mixes: number;
  total_submissions: number;
  avg_submissions_per_mix: number;
  total_votes: number;
  total_notes: number;
  waitlist_total: number;
  waitlist_pending: number;
  waitlist_invited: number;
};

/** Fetch the platform metrics snapshot (platform-admin only). */
export async function adminGetMetrics(): Promise<AdminMetrics> {
  const res = await authenticatedRequest("/api/v1/admin/metrics");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as AdminMetrics;
}

/** One day of the signup trend. `day` is a UTC calendar day, `YYYY-MM-DD`. */
export type SignupBucket = {
  day: string;
  count: number;
};

/** Daily signup counts over a trailing window, ascending oldest-first. Every
 *  day in the window is present — days with no signups come back as zero. */
export type AdminSignupTrend = {
  days: number;
  buckets: SignupBucket[];
};

/** Fetch the daily signup trend (platform-admin only). */
export async function adminGetSignupTrend(days = 30): Promise<AdminSignupTrend> {
  const res = await authenticatedRequest(`/api/v1/admin/metrics/signups?days=${days}`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as AdminSignupTrend;
}

/** A public waitlist join request (MYS-215, temporary pre-launch flow). */
export type WaitlistEntry = {
  id: string;
  email: string;
  created_at: string;
  /** Set once an admin has invited this entry; null while still waiting. */
  invited_at: string | null;
  invited_by: string | null;
};

/** Whether the waitlist form should render at all — checked on page load so
 *  a disabled waitlist never flashes a form that would just 404 on submit. */
export async function getWaitlistEnabled(): Promise<{ enabled: boolean }> {
  const res = await fetch(`${API_BASE_URL}/api/v1/waitlist/enabled`);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as { enabled: boolean };
}

/** Join the waitlist. Public, unauthenticated. Throws ApiError(409) on a
 *  duplicate email, ApiError(404) if the waitlist is currently disabled. */
export async function joinWaitlist(email: string): Promise<WaitlistEntry> {
  const res = await fetch(`${API_BASE_URL}/api/v1/waitlist`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email }),
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as WaitlistEntry;
}

/** Every waitlist entry, oldest first (platform-admin only). */
export async function adminListWaitlist(): Promise<WaitlistEntry[]> {
  const res = await authenticatedRequest("/api/v1/admin/waitlist");
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as WaitlistEntry[];
}

/** Mint a platform invite for a waitlist entry and email it (platform-admin
 *  only). Resendable — calling this again on an already-invited entry mints
 *  a fresh invite and re-stamps invited_at. */
export async function adminInviteFromWaitlist(entryId: string): Promise<WaitlistEntry> {
  const res = await authenticatedRequest(`/api/v1/admin/waitlist/${entryId}/invite`, {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as WaitlistEntry;
}

/* ------------------------------------------------------------------ */
/* Member content reports (MysteryMixClub-4vii.48.1, Guideline 1.2).   */
/* ------------------------------------------------------------------ */

/** A report participant — the reporter or the reported member. Null when the
 *  account has been purged (reports SET NULL their user FKs, 4vii.38). */
export type AdminReportParty = {
  user_id: string;
  display_name: string;
  email: string;
};

/** The reported content, resolved at read time. Null when it no longer
 *  exists; v1's only kind is "note". */
export type AdminReportContent = {
  kind: string;
  content_id: string;
  body: string;
  song_title: string | null;
  song_artist: string | null;
  /** Human label of the mix the note sits in ("mix 2 · summer slows"). */
  mix_label: string | null;
};

/** A member content report as a platform admin sees it
 *  (GET /api/v1/admin/reports). Any of the surrounding context can be null
 *  (purged accounts, deleted content, a removed club) — render those, don't
 *  drop the row. */
export type AdminReport = {
  id: string;
  reason: string;
  detail: string | null;
  status: "open" | "reviewed";
  created_at: string;
  club_id: string;
  club_name: string | null;
  reporter: AdminReportParty | null;
  reported_user: AdminReportParty | null;
  content: AdminReportContent | null;
};

export type AdminReportPage = { items: AdminReport[]; total: number };
export type AdminReportStatusFilter = "open" | "reviewed" | "all";

/** One page of member content reports, newest first (platform-admin only). */
export async function adminListReports(
  status: AdminReportStatusFilter = "open",
  offset = 0,
  limit = 50,
): Promise<AdminReportPage> {
  const res = await authenticatedRequest(
    `/api/v1/admin/reports?status=${status}&limit=${limit}&offset=${offset}`,
  );
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as AdminReportPage;
}

/** Mark a report reviewed after acting on it (platform-admin only).
 *  Idempotent — re-reviewing returns the row unchanged. */
export async function adminMarkReportReviewed(reportId: string): Promise<AdminReport> {
  const res = await authenticatedRequest(`/api/v1/admin/reports/${reportId}/review`, {
    method: "POST",
  });
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as AdminReport;
}

export { ApiError };

// --------------------------------------------------------------------------- //
// Person-to-person mystery mixes (MysteryMixClub-ucsmr6). Behind the
// MIX_EXCHANGE_ENABLED server flag; the client reads it from /users/me.
// --------------------------------------------------------------------------- //

export type ExchangePerson = { id: string; display_name: string };

export type ExchangeTrack = {
  position: number;
  isrc: string | null;
  source: "youtube" | "bandcamp" | null;
  source_url: string | null;
  title: string;
  artist: string;
  album: string | null;
  album_art_url: string | null;
  platform_links: Partial<Record<PlatformKey, string>>;
  note: string | null;
};

export type ExchangeMix = {
  id: string;
  thread_id: string | null;
  theme: string;
  note: string | null;
  sender: ExchangePerson;
  recipient: ExchangePerson | null;
  /** Only ever returned to the sender: the address they typed. */
  recipient_email: string | null;
  from_me: boolean;
  opened_at: string | null;
  created_at: string;
  tracks: ExchangeTrack[];
  /** Plays the whole mix in order on YouTube, no account needed. Null when no
   *  song has a saved video (MysteryMixClub-ucsmr6.8.1). */
  youtube_playlist_url: string | null;
  youtube_track_count: number;
  /** The unlisted Spotify playlist on the shared account
   *  (MysteryMixClub-ucsmr6.8.2). Null status = nothing to show. */
  spotify_status: "building" | "ready" | "failed" | null;
  spotify_playlist_url: string | null;
  spotify_track_count: number;
  /** The viewer's own copy in their Apple Music library, or null if they
   *  haven't built one (MysteryMixClub-ucsmr6.8.3). */
  apple_playlist: ExchangeApplePlaylist | null;
};

/** `url` opens the exact playlist on desktop only; on mobile the page names
 *  the playlist instead (MysteryMixClub-ap25). */
export type ExchangeApplePlaylist = {
  url: string;
  name: string;
  track_count: number;
};

export type ExchangeSendState = {
  can_send: boolean;
  reason: string | null;
  message: string | null;
};

export type ExchangeThreadSummary = {
  id: string;
  other: ExchangePerson;
  last_activity_at: string;
  latest_theme: string | null;
  unopened_count: number;
  send: ExchangeSendState;
};

export type ExchangePendingInvite = {
  mix_id: string;
  recipient_email: string;
  theme: string;
  created_at: string;
};

export type ExchangeInbox = { threads: ExchangeThreadSummary[]; pending: ExchangePendingInvite[] };

export type ExchangeMixSummary = {
  id: string;
  theme: string;
  note: string | null;
  from_me: boolean;
  opened_at: string | null;
  created_at: string;
  track_count: number;
};

export type ExchangeSharedSong = {
  mix_id: string;
  mix_theme: string;
  from_me: boolean;
  sent_at: string;
  track: ExchangeTrack;
};

export type ExchangeThread = {
  id: string;
  other: ExchangePerson;
  mixes: ExchangeMixSummary[];
  shared_songs: ExchangeSharedSong[];
  send: ExchangeSendState;
};

export type ExchangeCanSend = ExchangeSendState & {
  is_member: boolean;
  display_name: string | null;
};

/** A song in a mix being composed: a resolved song plus its optional note. */
export type ExchangeTrackInput = Omit<SubmissionInput, "participation_mode">;

/** Exactly one recipient: an address (anyone), or a thread you are in (a
 *  reply; the thread API never exposes the other person's address). */
export type SendMixInput = {
  recipient_email?: string;
  thread_id?: string;
  theme: string;
  note?: string | null;
  tracks: ExchangeTrackInput[];
};

async function exchangeJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await authenticatedRequest(`/api/v1/exchange${path}`, init);
  if (!res.ok) {
    throw new ApiError(res.status, await readErrorMessage(res));
  }
  return (await res.json()) as T;
}

export function getExchangeInbox(): Promise<ExchangeInbox> {
  return exchangeJson<ExchangeInbox>("/threads");
}

export function getExchangeThread(threadId: string): Promise<ExchangeThread> {
  return exchangeJson<ExchangeThread>(`/threads/${threadId}`);
}

export function getExchangeMix(mixId: string): Promise<ExchangeMix> {
  return exchangeJson<ExchangeMix>(`/mixes/${mixId}`);
}

/** Mark a received mix as opened ("seen"). Idempotent; no-op for the sender. */
export function openExchangeMix(mixId: string): Promise<ExchangeMix> {
  return exchangeJson<ExchangeMix>(`/mixes/${mixId}/open`, { method: "POST" });
}

/** Build the mix into the caller's own Apple Music library. A 401 means
 *  Apple's sign-in expired; a 422 means Apple has none of the songs. */
export function buildExchangeApplePlaylist(
  mixId: string,
  musicUserToken: string,
): Promise<ExchangeApplePlaylist> {
  return exchangeJson<ExchangeApplePlaylist>(`/mixes/${mixId}/apple-playlist`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ music_user_token: musicUserToken }),
  });
}

export function checkCanSendMix(email: string): Promise<ExchangeCanSend> {
  return exchangeJson<ExchangeCanSend>(`/can-send?email=${encodeURIComponent(email)}`);
}

/** Send a mix. A rule that says no comes back as a 409 ApiError whose message
 *  is ready to show. */
export function sendExchangeMix(
  input: SendMixInput,
): Promise<{ mix: ExchangeMix; invited: boolean }> {
  return exchangeJson<{ mix: ExchangeMix; invited: boolean }>("/mixes", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
}
