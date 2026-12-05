import type { ExchangeTrack, PlatformKey } from "../../services/api";
import { SourceBadge } from "../SourceBadge";

/** Display names for the cross-service links a track carries, in the order a
 *  listener most often wants them. Lowercase like the rest of the app's chrome. */
const SERVICES: { key: PlatformKey; label: string }[] = [
  { key: "spotify", label: "spotify" },
  { key: "appleMusic", label: "apple music" },
  { key: "youtubeMusic", label: "youtube music" },
  { key: "youtube", label: "youtube" },
  { key: "deezer", label: "deezer" },
  { key: "bandcamp", label: "bandcamp" },
];

/**
 * One song in a person-to-person mystery mix (MysteryMixClub-ucsmr6): title,
 * artist, the sender's "why this one" note, and open-on-service links.
 * Rendered inside a dark `Card`, so it uses the dark ramp; links are `link`
 * blue and underlined (blue is navigation).
 */
export function ExchangeTrackRow({
  track,
  index,
  caption,
}: {
  track: ExchangeTrack;
  /** 1-based position to show, or omitted for an unnumbered list. */
  index?: number;
  /** A small mono line above the title (e.g. who sent it, which mix). */
  caption?: string;
}) {
  const links = SERVICES.filter((s) => track.platform_links[s.key]);
  return (
    <div className="flex gap-4">
      {index !== undefined ? (
        <span className="w-6 shrink-0 pt-0.5 text-right font-mono text-meta text-muted-foreground">
          {index}
        </span>
      ) : null}
      <div className="min-w-0 flex-1">
        {caption ? (
          <p className="font-mono text-mini uppercase tracking-mono-caps text-subtle-foreground">
            {caption}
          </p>
        ) : null}
        <p className="flex flex-wrap items-center gap-2 text-sm leading-snug text-foreground">
          <span className="font-medium">{track.title}</span>
          {track.source ? <SourceBadge source={track.source} /> : null}
        </p>
        <p className="text-sm leading-snug text-muted-foreground">{track.artist}</p>
        {track.note ? (
          <p className="mt-2 border-l border-hairline pl-3 text-sm leading-[1.65] text-foreground">
            {track.note}
          </p>
        ) : null}
        {links.length > 0 ? (
          <p className="mt-2 flex flex-wrap gap-x-4 gap-y-1 font-mono text-mini uppercase tracking-mono-caps">
            {links.map((s) => (
              <a
                key={s.key}
                href={track.platform_links[s.key]}
                target="_blank"
                rel="noopener noreferrer"
                className="text-link underline underline-offset-[3px] hover:text-foreground"
              >
                {s.label}
              </a>
            ))}
          </p>
        ) : null}
      </div>
    </div>
  );
}
