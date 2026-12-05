import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { PaperSurface } from "../components/PaperSurface";
import { ConcentricRings } from "../components/ConcentricRings";
import { Card } from "../components/Card";
import { Button } from "../components/Button";
import { MixCassette } from "../components/exchange/MixCassette";
import { ExchangeTrackRow } from "../components/exchange/ExchangeTrackRow";
import { ApiError, getExchangeMix, openExchangeMix, type ExchangeMix } from "../services/api";
import { respondPath } from "../utils/exchange";
import { PlaylistsSection } from "../components/playlists/PlaylistsSection";
import { PlaylistRow } from "../components/playlists/PlaylistRow";
import { ServiceMark } from "../components/playlists/ServiceMark";
import { PlaylistLink } from "../components/playlists/PlaylistAction";
import { MusicNoteIcon } from "../components/MusicNoteIcon";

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

            <div className="mt-6 flex justify-center">
              <MixCassette theme={mix.theme} width={280} />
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

            {mix.youtube_playlist_url ? (
              <PlaylistsSection>
                <PlaylistRow
                  service="youtube"
                  mark={<ServiceMark service="youtube" />}
                  status={
                    mix.youtube_track_count >= mix.tracks.length
                      ? `all ${mix.tracks.length} songs`
                      : `${mix.youtube_track_count} of ${mix.tracks.length} songs`
                  }
                  action={
                    <PlaylistLink href={mix.youtube_playlist_url} label="open playlist in youtube">
                      <MusicNoteIcon />
                      open playlist
                    </PlaylistLink>
                  }
                />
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
