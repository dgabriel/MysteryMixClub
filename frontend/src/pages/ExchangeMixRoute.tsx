import { useEffect, useState, type ReactNode } from "react";
import { useNavigate, useParams } from "react-router";
import { PaperSurface } from "../components/PaperSurface";
import { ConcentricRings } from "../components/ConcentricRings";
import { Card } from "../components/Card";
import { Button } from "../components/Button";
import { Cassette } from "../components/Cassette";
import { ExchangeTrackRow } from "../components/exchange/ExchangeTrackRow";
import {
  ApiError,
  getAppleDeveloperToken,
  getExchangeMix,
  openExchangeMix,
  type ExchangeMix,
} from "../services/api";
import { nativeMusicAvailable } from "../ios/music";
import { respondPath, songCount } from "../utils/exchange";
import { ExchangeApplePlaylist } from "../components/exchange/ExchangeApplePlaylist";
import { PlaylistsSection } from "../components/playlists/PlaylistsSection";
import { PlaylistRow } from "../components/playlists/PlaylistRow";
import { ServiceMark } from "../components/playlists/ServiceMark";
import { PlaylistLink } from "../components/playlists/PlaylistAction";
import { MusicNoteIcon } from "../components/MusicNoteIcon";

// How often to re-check while the Spotify playlist is being built: the same
// plain polling as a club mix's Spotify row (ADR 0006).
const SPOTIFY_POLL_MS = 7000;

/**
 * One person-to-person mystery mix (MysteryMixClub-ucsmr6.5). Opening it as the
 * recipient marks it seen, which is what lets them send a mix back
 * (open-before-reply). Each song opens on whichever service the listener uses.
 */
export function ExchangeMixRoute() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [mix, setMix] = useState<ExchangeMix | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Apple's developer token, or null when Apple Music isn't offered here.
  const [appleToken, setAppleToken] = useState<string | null>(null);

  useEffect(() => {
    // The iOS app builds Apple playlists through its native bridge, which
    // only knows club mixes so far, so the row stays off there for now.
    if (nativeMusicAvailable()) return;
    let active = true;
    getAppleDeveloperToken()
      .then((r) => {
        if (active) setAppleToken(r.token);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!id) return;
    void (async () => {
      try {
        let loaded = await getExchangeMix(id);
        if (!loaded.from_me && loaded.opened_at === null) {
          loaded = await openExchangeMix(id);
        }
        setMix(loaded);
      } catch (err) {
        setError(
          err instanceof ApiError && err.status === 404
            ? "this mix doesn't exist, or isn't yours to see."
            : "couldn't load this mix. try again.",
        );
      }
    })();
  }, [id]);

  // While the worker builds the Spotify playlist, re-read the mix until it's
  // ready, so the link appears without a refresh.
  const spotifyBuilding = mix?.spotify_status === "building";
  useEffect(() => {
    if (!id || !spotifyBuilding) return;
    const timer = setTimeout(() => {
      getExchangeMix(id)
        .then(setMix)
        .catch(() => {});
    }, SPOTIFY_POLL_MS);
    return () => clearTimeout(timer);
  }, [id, spotifyBuilding, mix]);

  return (
    <PaperSurface nested>
      <main className="mx-auto w-full max-w-lg px-4 pt-8 pb-16 sm:px-8">
        {error ? (
          <p role="alert" className="text-sm leading-[1.72] text-ink">
            {error}
          </p>
        ) : mix === null ? (
          <div className="mt-12 flex justify-center">
            <ConcentricRings size={64} spinning onPaper />
          </div>
        ) : (
          <>
            {mix.thread_id ? (
              <Button
                variant="link"
                onPaper
                type="button"
                onClick={() => navigate(`/exchange/threads/${mix.thread_id}`)}
              >
                {mix.from_me
                  ? `mixes with ${mix.recipient?.display_name ?? "them"}`
                  : `mixes with ${mix.sender.display_name}`}
              </Button>
            ) : (
              <Button variant="link" onPaper type="button" onClick={() => navigate("/exchange")}>
                all mixes
              </Button>
            )}

            <div className="mx-auto mt-6 w-full max-w-[560px] drop-shadow-cassette">
              <Cassette title={mix.theme} />
            </div>

            <p className="mt-8 font-mono text-mini uppercase tracking-mono-caps text-ink-muted">
              {mix.from_me
                ? `you sent this to ${mix.recipient?.display_name ?? mix.recipient_email ?? "them"}`
                : `from ${mix.sender.display_name}`}
            </p>
            <h1 className="mt-1 font-display text-[1.75rem] font-extrabold uppercase leading-[0.9] tracking-display-snug text-ink">
              {mix.theme}
            </h1>
            {mix.note ? (
              <p className="mt-4 border-l-2 border-ink-hairline pl-4 text-base leading-[1.72] text-ink">
                {mix.note}
              </p>
            ) : null}

            {mix.youtube_playlist_url || mix.spotify_status || appleToken ? (
              <PlaylistsSection>
                {mix.youtube_playlist_url ? (
                  <PlaylistRow
                    service="youtube"
                    mark={<ServiceMark service="youtube" />}
                    status={songCount(mix.youtube_track_count, mix.tracks.length)}
                    action={
                      <PlaylistLink
                        href={mix.youtube_playlist_url}
                        label="open playlist in youtube"
                      >
                        <MusicNoteIcon />
                        open playlist
                      </PlaylistLink>
                    }
                  />
                ) : null}
                {mix.spotify_status ? (
                  <PlaylistRow
                    service="spotify"
                    mark={<ServiceMark service="spotify" />}
                    status={spotifyStatus(mix)}
                    action={
                      mix.spotify_playlist_url ? (
                        <PlaylistLink
                          href={mix.spotify_playlist_url}
                          label="open playlist in spotify"
                        >
                          <MusicNoteIcon />
                          open playlist
                        </PlaylistLink>
                      ) : null
                    }
                  />
                ) : null}
                {appleToken ? (
                  <ExchangeApplePlaylist
                    developerToken={appleToken}
                    mixId={mix.id}
                    playlist={mix.apple_playlist}
                    songTotal={mix.tracks.length}
                    onBuilt={(apple_playlist) => setMix({ ...mix, apple_playlist })}
                  />
                ) : null}
              </PlaylistsSection>
            ) : null}

            <Card className="mt-8">
              <ol className="divide-y divide-hairline-soft">
                {mix.tracks.map((t) => (
                  <li key={t.position} className="py-4 first:pt-0 last:pb-0">
                    <ExchangeTrackRow track={t} index={t.position + 1} />
                  </li>
                ))}
              </ol>
            </Card>

            {!mix.from_me && mix.thread_id ? (
              <div className="mt-8">
                <Button
                  type="button"
                  onClick={() => navigate(respondPath(mix.thread_id!, mix.theme))}
                >
                  send one back
                </Button>
              </div>
            ) : null}
          </>
        )}
      </main>
    </PaperSurface>
  );
}

/** A failed build reads like the club row's quiet "not built yet": it is
 *  retried later, and there is nothing the listener can do about it. */
function spotifyStatus(mix: ExchangeMix): ReactNode {
  if (mix.spotify_status === "ready") return songCount(mix.spotify_track_count, mix.tracks.length);
  return mix.spotify_status === "building" ? "building…" : "not built yet";
}
