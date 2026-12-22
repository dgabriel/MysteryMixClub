import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { PaperSurface } from "../components/PaperSurface";
import { ConcentricRings } from "../components/ConcentricRings";
import { Card } from "../components/Card";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { Cassette } from "../components/Cassette";
import { ExchangeTrackRow } from "../components/exchange/ExchangeTrackRow";
import { ApiError, getExchangeThread, type ExchangeThread } from "../services/api";
import { formatShortDate, respondPath } from "../utils/exchange";

type View = "mixes" | "songs";

/**
 * One ongoing exchange with one person (MysteryMixClub-ucsmr6.5): their mixes
 * both ways, newest first, and every song shared so far. A mix you received
 * but haven't opened stays a surprise: the server leaves its songs out of the
 * shared list until you open it.
 */
export function ExchangeThreadRoute() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [thread, setThread] = useState<ExchangeThread | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<View>("mixes");

  useEffect(() => {
    if (!id) return;
    void (async () => {
      try {
        setThread(await getExchangeThread(id));
      } catch (err) {
        setError(
          err instanceof ApiError && err.status === 404
            ? "this thread doesn't exist, or isn't yours."
            : "couldn't load this thread. try again.",
        );
      }
    })();
  }, [id]);

  const toggleClass = (v: View) =>
    `min-h-6 font-mono text-label uppercase tracking-mono ${
      view === v
        ? "text-ink underline underline-offset-[6px]"
        : "text-ink-muted hover:text-ink-accent"
    }`;

  return (
    <PaperSurface nested>
      <main className="mx-auto w-full max-w-lg px-4 pt-8 pb-16 sm:px-8">
        <Button variant="link" onPaper type="button" onClick={() => navigate("/exchange")}>
          all mixes
        </Button>

        {error ? (
          <p role="alert" className="mt-6 text-sm leading-[1.72] text-ink">
            {error}
          </p>
        ) : thread === null ? (
          <div className="mt-12 flex justify-center">
            <ConcentricRings size={64} spinning onPaper />
          </div>
        ) : (
          <>
            <p className="mt-6 font-mono text-mini uppercase tracking-mono-caps text-ink-muted">
              mixes with
            </p>
            <h1 className="mt-1 font-display text-[1.75rem] font-extrabold uppercase leading-[0.9] tracking-display-snug text-ink">
              {thread.other.display_name}
            </h1>

            <div className="mt-6">
              {thread.send.can_send ? (
                <Button type="button" onClick={() => navigate(respondPath(thread.id))}>
                  send them a mix
                </Button>
              ) : (
                <p className="text-sm leading-[1.72] text-ink-muted">{thread.send.message}</p>
              )}
            </div>

            <div role="group" aria-label="show" className="mt-8 flex gap-6">
              <button
                type="button"
                aria-pressed={view === "mixes"}
                onClick={() => setView("mixes")}
                className={toggleClass("mixes")}
              >
                mixes ({thread.mixes.length})
              </button>
              <button
                type="button"
                aria-pressed={view === "songs"}
                onClick={() => setView("songs")}
                className={toggleClass("songs")}
              >
                shared songs ({thread.shared_songs.length})
              </button>
            </div>

            {view === "mixes" ? (
              <ul className="mt-6 space-y-4">
                {thread.mixes.map((m) => {
                  const unopened = !m.from_me && m.opened_at === null;
                  return (
                    <li key={m.id}>
                      <Card className="transition-[box-shadow,transform] duration-150 hover:-translate-y-0.5 hover:shadow-z3">
                        <button
                          type="button"
                          onClick={() => navigate(`/exchange/mixes/${m.id}`)}
                          className="flex w-full items-center gap-4 text-left"
                        >
                          <div className="w-[148px] shrink-0">
                            <Cassette />
                          </div>
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="font-mono text-mini uppercase tracking-mono-caps text-subtle-foreground">
                                {m.from_me ? "you sent" : `from ${thread.other.display_name}`} ·{" "}
                                {formatShortDate(m.created_at)}
                              </span>
                              {unopened ? <Badge variant="accent">new</Badge> : null}
                            </div>
                            <h2 className="mt-1 truncate font-display text-[1.125rem] font-bold uppercase leading-tight tracking-display-snug">
                              {m.theme}
                            </h2>
                            <p className="mt-1 font-mono text-meta text-subtle-foreground">
                              {m.track_count} songs
                              {m.from_me ? (m.opened_at ? " · opened" : " · not opened yet") : ""}
                            </p>
                          </div>
                        </button>
                      </Card>
                    </li>
                  );
                })}
              </ul>
            ) : thread.shared_songs.length === 0 ? (
              <p className="mt-6 text-sm leading-[1.72] text-ink">
                no shared songs yet. open a mix to add its songs here.
              </p>
            ) : (
              <Card className="mt-6">
                <ul className="divide-y divide-hairline-soft">
                  {thread.shared_songs.map((s) => (
                    <li
                      key={`${s.mix_id}-${s.track.position}`}
                      className="py-4 first:pt-0 last:pb-0"
                    >
                      <ExchangeTrackRow
                        track={s.track}
                        caption={`${s.from_me ? "you sent" : "they sent"} · ${s.mix_theme}`}
                      />
                    </li>
                  ))}
                </ul>
              </Card>
            )}
          </>
        )}
      </main>
    </PaperSurface>
  );
}
