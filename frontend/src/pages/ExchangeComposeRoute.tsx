import { useEffect, useState, type FormEvent } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { PaperSurface } from "../components/PaperSurface";
import { Card } from "../components/Card";
import { Button } from "../components/Button";
import { TextField } from "../components/TextField";
import { FormError } from "../components/FormError";
import { SongSearchCard } from "../components/songs/SongSearchCard";
import { useAuth } from "../hooks/useAuth";
import {
  ApiError,
  checkCanSendMix,
  getExchangeThread,
  sendExchangeMix,
  type ExchangeCanSend,
  type ExchangeThread,
  type ExchangeTrackInput,
  type ResolvedSong,
} from "../services/api";

const MIN_SONGS = 3;
const MAX_SONGS = 10;

/** A picked song: its API input plus a stable key for duplicates and lists. */
type Picked = { key: string; input: ExchangeTrackInput };

function toTrackInput(song: ResolvedSong, note: string): Picked {
  const input: ExchangeTrackInput = {
    title: song.title,
    artist: song.artist ?? "",
    // Exactly one identity, as for a club submission (MYS-201); a catalog track
    // echoes the video id resolve already found so the server needn't look again.
    ...(song.source_key
      ? { source_key: song.source_key, bandcamp_track_id: song.bandcamp_track_id }
      : { isrc: song.isrc, youtube_video_id: song.youtube_video_id }),
    album: song.album,
    album_art_url: song.thumbnail_url,
    note: note.trim() || null,
  };
  return { key: song.source_key ?? song.isrc ?? `${song.title}-${song.artist}`, input };
}

/**
 * Compose a person-to-person mystery mix (MysteryMixClub-ucsmr6.6).
 *
 * `?thread=<id>` pins the recipient (a reply, or another mix to someone you
 * already trade with) and `?theme=` offers the theme being answered, which the
 * sender may keep or change. Without a thread, the recipient is typed as an
 * email address and checked as soon as the field is left, so a rule that says
 * no is heard before the mix is built rather than after.
 */
export function ExchangeComposeRoute() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const threadId = params.get("thread");
  const { preferredService } = useAuth();

  const [thread, setThread] = useState<ExchangeThread | null>(null);
  const [email, setEmail] = useState("");
  const [check, setCheck] = useState<ExchangeCanSend | null>(null);
  const [theme, setTheme] = useState(params.get("theme") ?? "");
  const [note, setNote] = useState("");
  const [songNote, setSongNote] = useState("");
  const [songs, setSongs] = useState<Picked[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);

  useEffect(() => {
    if (!threadId) return;
    void (async () => {
      try {
        setThread(await getExchangeThread(threadId));
      } catch {
        setError("couldn't load who this is for. go back and try again.");
      }
    })();
  }, [threadId]);

  async function handleEmailBlur() {
    const value = email.trim();
    setCheck(null);
    if (!value.includes("@")) return;
    try {
      setCheck(await checkCanSendMix(value));
    } catch (err) {
      // A malformed address 422s; anything else is a transient failure.
      setCheck({
        can_send: false,
        reason: "invalid",
        message:
          err instanceof ApiError && err.status === 422
            ? "that doesn't look like an email address."
            : "couldn't check that address. try again.",
        is_member: false,
        display_name: null,
      });
    }
  }

  function handleAddSong(song: ResolvedSong): boolean {
    const picked = toTrackInput(song, songNote);
    if (songs.some((s) => s.key === picked.key)) {
      setError("that song is already in this mix.");
      return false;
    }
    setError(null);
    setSongs((prev) => [...prev, picked]);
    setSongNote("");
    return false; // reset the search card for the next pick
  }

  const recipientBlocked = thread ? !thread.send.can_send : check ? !check.can_send : false;
  const recipientReady = thread ? thread.send.can_send : check?.can_send === true;
  const canSubmit =
    recipientReady &&
    theme.trim().length > 0 &&
    songs.length >= MIN_SONGS &&
    songs.length <= MAX_SONGS &&
    !sending;

  // Say what's still missing beside a disabled send button, so it never sits
  // greyed out without a reason. A blocked recipient already shows its own
  // message above, so it isn't repeated here.
  const missing: string[] = [];
  if (!thread && !check) missing.push("their email");
  if (theme.trim().length === 0) missing.push("a theme");
  if (songs.length < MIN_SONGS) {
    const more = MIN_SONGS - songs.length;
    missing.push(`${more} more song${more === 1 ? "" : "s"}`);
  }
  const sendHint =
    !recipientBlocked && !sending && missing.length > 0
      ? `to send, add ${joinList(missing)}.`
      : null;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!canSubmit) return;
    setSending(true);
    setError(null);
    try {
      const result = await sendExchangeMix({
        // A reply names the thread; the server knows who is on the other side.
        ...(thread ? { thread_id: thread.id } : { recipient_email: email.trim() }),
        theme: theme.trim(),
        note: note.trim() || null,
        tracks: songs.map((s) => s.input),
      });
      navigate(`/exchange/mixes/${result.mix.id}`, {
        replace: true,
        state: { invited: result.invited },
      });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "couldn't send your mix. try again.");
      setSending(false);
    }
  }

  return (
    <PaperSurface nested>
      <main className="mx-auto w-full max-w-lg px-4 pt-8 pb-16 sm:px-8">
        <Button variant="link" onPaper type="button" onClick={() => navigate(-1)}>
          cancel
        </Button>
        <h1 className="mt-6 font-display text-[1.75rem] font-extrabold uppercase leading-[0.9] tracking-display-snug text-ink">
          make a mystery mix
        </h1>

        <form onSubmit={handleSubmit} noValidate className="mt-8 space-y-6">
          {thread ? (
            <div>
              <p className="font-mono text-mini uppercase tracking-mono-caps text-ink-muted">for</p>
              <p className="mt-1 font-display text-[1.375rem] font-bold uppercase leading-none tracking-display-snug text-ink">
                {thread.other.display_name}
              </p>
              {!thread.send.can_send && thread.send.message ? (
                <FormError onPaper>{thread.send.message}</FormError>
              ) : null}
            </div>
          ) : (
            <div>
              <TextField
                onPaper
                label="their email"
                type="email"
                autoComplete="email"
                value={email}
                onChange={(e) => {
                  setEmail(e.target.value);
                  setCheck(null);
                }}
                onBlur={handleEmailBlur}
                error={recipientBlocked ? (check?.message ?? null) : null}
              />
              {check?.can_send ? (
                <p className="mt-2 text-sm leading-[1.6] text-ink-muted">
                  {check.is_member
                    ? `this goes to ${check.display_name}.`
                    : "they're not on MysteryMixClub yet: this mix will be their invite to join."}
                </p>
              ) : null}
            </div>
          )}

          <TextField
            onPaper
            label="theme"
            value={theme}
            maxLength={80}
            onChange={(e) => setTheme(e.target.value)}
            placeholder="e.g. songs for a rainy sunday"
          />
          <TextField
            onPaper
            label="a note for them (optional)"
            value={note}
            maxLength={500}
            onChange={(e) => setNote(e.target.value)}
          />

          <section>
            <p className="font-mono text-meta uppercase tracking-mono-wide text-ink-muted">
              songs · {songs.length} of {MIN_SONGS} to {MAX_SONGS}
            </p>
            {songs.length > 0 ? (
              <Card className="mt-3">
                <ol className="divide-y divide-hairline-soft">
                  {songs.map((s, i) => (
                    <li key={s.key} className="flex items-start gap-4 py-3 first:pt-0 last:pb-0">
                      <span className="w-6 shrink-0 pt-0.5 text-right font-mono text-meta text-muted-foreground">
                        {i + 1}
                      </span>
                      <div className="min-w-0 flex-1">
                        <p className="truncate text-sm font-medium text-foreground">
                          {s.input.title}
                        </p>
                        <p className="truncate text-sm text-muted-foreground">{s.input.artist}</p>
                        {s.input.note ? (
                          <p className="mt-1 text-sm leading-[1.6] text-foreground">
                            {s.input.note}
                          </p>
                        ) : null}
                      </div>
                      <Button
                        variant="link"
                        type="button"
                        onClick={() => setSongs((prev) => prev.filter((p) => p.key !== s.key))}
                      >
                        remove
                      </Button>
                    </li>
                  ))}
                </ol>
              </Card>
            ) : null}
          </section>

          {error ? <FormError onPaper>{error}</FormError> : null}

          <div>
            <Button type="submit" disabled={!canSubmit}>
              {sending ? "sending…" : "send mix"}
            </Button>
            {sendHint ? (
              <p className="mt-3 text-sm leading-[1.6] text-ink-muted">{sendHint}</p>
            ) : null}
          </div>
        </form>

        {songs.length < MAX_SONGS ? (
          <div className="mt-10">
            <SongSearchCard
              onSubmit={handleAddSong}
              heading="add a song"
              eyebrow={`song ${songs.length + 1}`}
              submitLabel="add to mix"
              noteText={songNote}
              onNoteChange={setSongNote}
              preferredService={preferredService}
            />
          </div>
        ) : null}
      </main>
    </PaperSurface>
  );
}

/** "a", "a and b", "a, b and c" */
function joinList(items: string[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}
