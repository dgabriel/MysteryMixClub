/**
 * The generated cover for a person-to-person mystery mix (MysteryMixClub-ucsmr6.7):
 * a cassette tape with the mix's theme written on its label. Album art is
 * never used as a default cover (docs/prd/mystery-mix-exchange.md §5).
 *
 * Same tape as `CassetteAvatar` (one drawing language for "cassette" in the
 * app), drawn larger on a `card` shell with `shadow-art`: that shadow's 1px
 * ring is what lets a dark object read on a near-black page, per the motif
 * rule, so there is no border.
 *
 * The theme is HTML laid over the SVG's label area, not SVG `<text>`: viewBox
 * scaling would drop it below the legible floor at small sizes (the same reason
 * chart ticks are HTML, ADR 0008). Below `LABEL_MIN_WIDTH` the label text is
 * omitted, because the theme is always shown in text beside a small cover.
 *
 * Strokes are computed so they render at ~1.25px whatever the size, inside the
 * style guide's 1-1.5px line band.
 */

const VIEW_W = 44;
const VIEW_H = 28;
const LABEL_MIN_WIDTH = 120;
const TARGET_STROKE_PX = 1.25;

function Reel({ cx, cy, sw }: { cx: number; cy: number; sw: number }) {
  const holes = Array.from({ length: 6 }, (_, i) => {
    const a = (i * Math.PI * 2) / 6;
    return [cx + 4 * Math.cos(a), cy + 4 * Math.sin(a)] as const;
  });
  return (
    <g strokeWidth={sw}>
      <circle cx={cx} cy={cy} r={6} />
      {holes.map(([hx, hy], i) => (
        <circle key={i} cx={hx} cy={hy} r={0.85} fill="currentColor" stroke="none" />
      ))}
      <circle cx={cx} cy={cy} r={2} />
    </g>
  );
}

export function MixCassette({
  theme,
  width = 240,
  className = "",
}: {
  theme: string;
  /** Rendered width in px; height follows the tape's 44:28 proportion. */
  width?: number;
  className?: string;
}) {
  const height = Math.round((width * VIEW_H) / VIEW_W);
  const sw = (TARGET_STROKE_PX * VIEW_W) / width;
  const showLabel = width >= LABEL_MIN_WIDTH;
  return (
    <div
      role="img"
      aria-label={`cassette cover: ${theme}`}
      className={`relative shrink-0 rounded-tile bg-card text-muted-foreground shadow-art ${className}`}
      style={{ width, height }}
    >
      <svg
        viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
        className="absolute inset-0 h-full w-full"
        fill="none"
        stroke="currentColor"
        strokeWidth={sw}
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        {/* Label: the one lighter surface on the tape, where the theme is written. */}
        <rect x="2.5" y="2.5" width="39" height="10" rx="1" className="fill-panel" />
        <Reel cx={12.5} cy={19} sw={sw} />
        <Reel cx={31.5} cy={19} sw={sw} />
        <rect x="18.5" y="14.5" width="7" height="7" rx="0.75" />
        <rect x="3" y="24.5" width="3.5" height="2.5" rx="0.5" />
        <rect x="9" y="24.5" width="3.5" height="2.5" rx="0.5" />
        <rect x="28.5" y="24.5" width="3.5" height="2.5" rx="0.5" />
        <rect x="37.5" y="24.5" width="3.5" height="2.5" rx="0.5" />
      </svg>
      {showLabel ? (
        <div
          className="absolute flex items-center overflow-hidden px-[4%]"
          style={{
            left: `${(2.5 / VIEW_W) * 100}%`,
            top: `${(2.5 / VIEW_H) * 100}%`,
            width: `${(39 / VIEW_W) * 100}%`,
            height: `${(10 / VIEW_H) * 100}%`,
          }}
        >
          <span
            className="line-clamp-2 font-display font-bold uppercase leading-[0.95] tracking-display-snug text-foreground"
            style={{ fontSize: Math.max(12, Math.round(width * 0.065)) }}
          >
            {theme}
          </span>
        </div>
      ) : null}
    </div>
  );
}
