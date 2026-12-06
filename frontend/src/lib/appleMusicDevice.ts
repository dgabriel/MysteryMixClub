// Apple Music's own home page — a generic, always-resolvable destination for
// mobile (MysteryMixClub-ap25). Deliberately not a specific resource: MYS-190's
// `/library` and MYS-214/o3r8's `/library/playlist/{id}` were both tried on
// mobile and both failed — the bare library link 404s, and the direct
// playlist link shows "Item Not Available" even opened via the native Music
// app's own `music://` scheme (so it's not a Safari-session or Universal
// Links problem; the specific library resource just doesn't resolve for a
// mobile client). Desktop's web player resolves the direct link fine.
export const APPLE_MUSIC_HOME_URL = "https://music.apple.com";

/**
 * True on a mobile OS with a native Apple Music app, where the direct
 * library-playlist link cannot be trusted (MysteryMixClub-ap25 — see
 * `APPLE_MUSIC_HOME_URL` above).
 *
 * iPadOS's Safari reports as "Macintosh" in its user-agent string (Apple
 * dropped the iPad identifier to unify with desktop Safari around iOS 13),
 * so a multi-touch "Mac" is treated as an iPad, not a real desktop.
 */
export function isAppleMobileOS(): boolean {
  if (typeof navigator === "undefined") return false;
  const ua = navigator.userAgent;
  const isKnownMobile = /iPhone|iPad|iPod|Android/.test(ua);
  const isIPadReportingAsMac = /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;
  return isKnownMobile || isIPadReportingAsMac;
}
