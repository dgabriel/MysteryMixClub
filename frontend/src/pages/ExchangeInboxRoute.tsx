import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { PaperSurface } from "../components/PaperSurface";
import { ConcentricRings } from "../components/ConcentricRings";
import { Card } from "../components/Card";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { ApiError, getExchangeInbox, type ExchangeInbox } from "../services/api";
import { formatShortDate } from "../utils/exchange";

/**
 * Person-to-person mystery mixes: the inbox (MysteryMixClub-ucsmr6.5).
 *
 * One card per person you trade mixes with, unopened first. The amber "new"
 * badge is the selective marker here: it is true of some threads and not
 * others, which is what the accent is for. Invites still waiting for someone
 * to join sit below, at a quieter rank.
 */
export function ExchangeInboxRoute() {
  const navigate = useNavigate();
  const [inbox, setInbox] = useState<ExchangeInbox | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      try {
        setInbox(await getExchangeInbox());
      } catch (err) {
        setError(err instanceof ApiError ? err.message : "couldn't load your mixes. try again.");
      }
    })();
  }, []);

  return (
    <PaperSurface nested>
      <main className="mx-auto w-full max-w-lg px-4 pt-8 pb-16 sm:px-8">
        <p className="font-mono text-mini uppercase tracking-mono-caps text-ink-muted">
          person to person
        </p>
        <h1 className="mt-1 font-display text-[1.75rem] font-extrabold uppercase leading-[0.9] tracking-display-snug text-ink">
          mystery mixes
        </h1>
        <div className="mt-6">
          <Button type="button" onClick={() => navigate("/exchange/new")}>
            send a mix
          </Button>
        </div>

        {error ? (
          <p role="alert" className="mt-6 text-sm leading-[1.72] text-ink">
            {error}
          </p>
        ) : inbox === null ? (
          <div className="mt-12 flex justify-center">
            <ConcentricRings size={64} spinning onPaper />
          </div>
        ) : (
          <>
            {inbox.threads.length === 0 ? (
              <p className="mt-8 text-sm leading-[1.72] text-ink">
                nobody has traded a mix with you yet. send one to start a thread.
              </p>
            ) : (
              <ul className="mt-8 space-y-4">
                {inbox.threads.map((t) => (
                  <li key={t.id}>
                    <Card className="transition-[box-shadow,transform] duration-150 hover:-translate-y-0.5 hover:shadow-z3">
                      <button
                        type="button"
                        onClick={() => navigate(`/exchange/threads/${t.id}`)}
                        className="block w-full text-left"
                      >
                        <div className="flex items-center justify-between gap-3">
                          <span className="font-mono text-mini uppercase tracking-mono-caps text-subtle-foreground">
                            mixes with
                          </span>
                          {t.unopened_count > 0 ? (
                            <Badge variant="accent">{t.unopened_count} new</Badge>
                          ) : (
                            <span className="font-mono text-mini text-subtle-foreground">
                              {formatShortDate(t.last_activity_at)}
                            </span>
                          )}
                        </div>
                        <h2 className="mt-2 font-display text-[1.375rem] font-bold uppercase leading-none tracking-display-snug">
                          {t.other.display_name}
                        </h2>
                        {t.latest_theme ? (
                          <p className="mt-3 truncate font-mono text-meta text-subtle-foreground">
                            latest: {t.latest_theme}
                          </p>
                        ) : null}
                      </button>
                    </Card>
                  </li>
                ))}
              </ul>
            )}

            {inbox.pending.length > 0 ? (
              <section className="mt-10">
                <h2 className="font-mono text-meta uppercase tracking-mono-wide text-ink-muted">
                  waiting for them to join
                </h2>
                <ul className="mt-4 space-y-3">
                  {inbox.pending.map((p) => (
                    <li key={p.mix_id}>
                      <Card>
                        <p className="truncate text-sm text-foreground">{p.recipient_email}</p>
                        <p className="mt-1 truncate font-mono text-meta text-subtle-foreground">
                          {p.theme} · invited {formatShortDate(p.created_at)}
                        </p>
                      </Card>
                    </li>
                  ))}
                </ul>
              </section>
            ) : null}
          </>
        )}
      </main>
    </PaperSurface>
  );
}
