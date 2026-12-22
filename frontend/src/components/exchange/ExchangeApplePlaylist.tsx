import { useEffect, useState } from "react";
import { MusicNoteIcon } from "../MusicNoteIcon";
import { PlaylistRow } from "../playlists/PlaylistRow";
import { ServiceMark } from "../playlists/ServiceMark";
import { PlaylistButton, PlaylistLink } from "../playlists/PlaylistAction";
import { AppleMusicSignInModal } from "../playlists/AppleMusicSignIn";
import { APPLE_MUSIC_HOME_URL, isAppleMobileOS } from "../../lib/appleMusicDevice";
import {
  ApiError,
  buildExchangeApplePlaylist,
  type ExchangeApplePlaylist as Built,
} from "../../services/api";
import { AppleMusicError, authorizeAppleMusic, preloadAppleMusic } from "../../services/musickit";
import { songCount } from "../../utils/exchange";

const NOTE_CLASS = "font-mono text-sm text-ink-muted";

/**
 * A person-to-person mix built into the viewer's own Apple Music library
 * (MysteryMixClub-ucsmr6.8.3). Same flow as a club mix's Apple row: Apple
 * library playlists can't be shared (MYS-107), so each person builds their
 * own copy, and the link opens only for them. Unlike the club row, the count
 * is stored, so a later visit can still say "2 of 3 songs".
 */
export function ExchangeApplePlaylist({
  developerToken,
  mixId,
  playlist,
  songTotal,
  onBuilt,
}: {
  developerToken: string;
  mixId: string;
  playlist: Built | null;
  songTotal: number;
  onBuilt: (built: Built) => void;
}) {
  const [isMobile] = useState(isAppleMobileOS);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Warm Apple's SDK while the notice is on screen, so "continue" reaches
  // Apple's authorize with the tap's user gesture intact (MysteryMixClub-ljl5).
  useEffect(() => {
    if (asking) preloadAppleMusic(developerToken).catch(() => {});
  }, [asking, developerToken]);

  async function build() {
    setAsking(false);
    setBusy(true);
    setError(null);
    try {
      const musicUserToken = await authorizeAppleMusic(developerToken);
      onBuilt(await buildExchangeApplePlaylist(mixId, musicUserToken));
    } catch (err) {
      setError(buildError(err));
    } finally {
      setBusy(false);
    }
  }

  // A library playlist link only opens on desktop (MysteryMixClub-ap25); on
  // mobile, open Apple Music and name the playlist so it can be found.
  const href = playlist ? (isMobile ? APPLE_MUSIC_HOME_URL : playlist.url) : null;

  return (
    <PlaylistRow
      service="apple music"
      mark={<ServiceMark service="appleMusic" />}
      status={
        playlist
          ? songCount(playlist.track_count, songTotal)
          : busy
            ? "building…"
            : "builds in your library"
      }
      action={
        playlist && href ? (
          <PlaylistLink
            href={href}
            label={isMobile ? "open the apple music app" : "open playlist in apple music"}
          >
            <MusicNoteIcon />
            {isMobile ? "open apple music" : "open playlist"}
          </PlaylistLink>
        ) : (
          <PlaylistButton
            onClick={() => setAsking(true)}
            disabled={busy}
            label="build this playlist in apple music"
          >
            <MusicNoteIcon />
            {busy ? "building…" : "build playlist"}
          </PlaylistButton>
        )
      }
    >
      {!playlist ? <p className={NOTE_CLASS}>needs an apple music subscription</p> : null}
      {playlist && isMobile ? (
        <p className={NOTE_CLASS}>
          find <span className="text-ink">“{playlist.name}”</span> in your library
        </p>
      ) : null}
      {error ? <p className={NOTE_CLASS}>{error}</p> : null}
      {asking ? (
        <AppleMusicSignInModal onContinue={build} onCancel={() => setAsking(false)} />
      ) : null}
    </PlaylistRow>
  );
}

function buildError(err: unknown): string {
  if (err instanceof ApiError) {
    if (err.status === 401) return "apple music connection expired. try again.";
    if (err.status === 503) return "apple music isn't available right now.";
    if (err.status === 422) return "apple music doesn't have any of these songs.";
  }
  if (err instanceof AppleMusicError && err.kind === "sdk_blocked") {
    return "couldn't load apple music. a content or ad blocker may be blocking it.";
  }
  if (err instanceof AppleMusicError && err.kind === "authorize_failed") {
    return "apple's sign-in didn't finish. try again, and allow the window if asked.";
  }
  return "couldn't build the playlist. try again.";
}
