import { useLayoutEffect, useRef, useState } from "react";

/**
 * The full-colour cassette (MysteryMixClub-ucsmr6.13): the cover for a
 * person-to-person mystery mix. Album art is never a default cover
 * (docs/prd/mystery-mix-exchange.md §5).
 *
 * Inline SVG on a 640x420 viewBox that fills its container's width, so the
 * caller sets the size by sizing the wrapper. The colours are the artwork's
 * own, like a streaming brand mark, not theme tokens.
 *
 * A `title` is written on the cream label as HTML laid over the SVG, not SVG
 * `<text>`, so it stays crisp and fits by measurement. It duplicates the
 * page's own heading, so it is hidden from screen readers; so is the drawing.
 * The ruled lines are hidden whenever a title is shown.
 */

// The label's writable area in viewBox units: x 44-596, y 42-130.
const VIEW_W = 640;
const VIEW_H = 420;
const LABEL = { left: 44, right: 596, top: 42, bottom: 130 };
const LABEL_WIDTH_SHARE = (LABEL.right - LABEL.left) / VIEW_W;
// 4% horizontal padding inside the label, each side.
const LABEL_PADDING_SHARE = 0.04;
// About 52px at 560px wide, scaling with the cassette.
const TITLE_PX_PER_WIDTH = 52 / 560;
// The smallest the title shrinks to on one line, as a share of its full size,
// before it wraps onto a second line instead.
const MIN_TITLE_SHARE = 0.6;
// Caveat's strokes reach past their advance widths (the tail of a final "y"),
// so a title measured to fit exactly would lose its last stroke to the clip.
// Both the title and its measuring copy carry this side padding, so the fit
// accounts for it.
const GLYPH_OVERHANG = "0 0.08em";
// Pen ink: the ruled lines' colour, and the handwriting's.
const INK = "#2E2B27";

type TitleFit = { fontPx: number; twoLines: boolean };

/** Fits the title on the label: full size if it fits, else shrunk on one line
 *  down to the minimum, else two lines at the minimum, ellipsis past that. */
function useTitleFit(title: string | undefined) {
  const boxRef = useRef<HTMLDivElement>(null);
  const measureRef = useRef<HTMLSpanElement>(null);
  const [fit, setFit] = useState<TitleFit>({ fontPx: 0, twoLines: false });

  useLayoutEffect(() => {
    const box = boxRef.current;
    if (!title || !box) return;

    function measure() {
      const width = box!.clientWidth;
      const full = width * TITLE_PX_PER_WIDTH;
      const room = width * LABEL_WIDTH_SHARE * (1 - 2 * LABEL_PADDING_SHARE);
      // The measuring span is set at 100px on one line, so the title's width
      // at any size is proportional to it.
      const at100 = measureRef.current?.scrollWidth ?? 0;
      const fitsAt = at100 > 0 ? (room * 100) / at100 : full;
      const min = full * MIN_TITLE_SHARE;
      setFit(
        fitsAt >= min
          ? { fontPx: Math.min(full, fitsAt), twoLines: false }
          : { fontPx: min, twoLines: true },
      );
    }

    measure();
    // Caveat arrives after first paint (font-display: swap); measure again
    // once it has, since its widths differ from the fallback's.
    void document.fonts?.ready.then(measure);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    return () => observer.disconnect();
  }, [title]);

  return { boxRef, measureRef, fit };
}

export function Cassette({ title, showLines = true }: { title?: string; showLines?: boolean }) {
  const { boxRef, measureRef, fit } = useTitleFit(title);
  const linesVisible = showLines && !title;

  return (
    <div ref={boxRef} className="relative w-full" style={{ aspectRatio: `${VIEW_W} / ${VIEW_H}` }}>
      <svg
        viewBox={`0 0 ${VIEW_W} ${VIEW_H}`}
        className="absolute inset-0 h-full w-full"
        aria-hidden="true"
        focusable="false"
      >
        <rect
          x="1"
          y="1"
          width="638"
          height="418"
          rx="14"
          fill="#2C2C2E"
          stroke="#444447"
          strokeWidth="2"
        />
        <polygon
          points="56,30 584,30 606,52 606,312 34,312 34,52"
          fill="#222224"
          stroke="#3C3C3F"
          strokeWidth="2"
        />
        <polygon points="62,42 578,42 596,60 596,300 44,300 44,60" fill="#F1E6C8" />
        {linesVisible ? (
          <g data-part="ruled-lines" stroke={INK} strokeOpacity="0.55" strokeWidth="1.5">
            <line x1="64" y1="64" x2="470" y2="64" />
            <line x1="64" y1="92" x2="470" y2="92" />
            <line x1="64" y1="118" x2="470" y2="118" />
          </g>
        ) : null}
        <rect x="44" y="130" width="552" height="38" fill="#F5A040" />
        <rect x="44" y="168" width="552" height="38" fill="#EE6A45" />
        <rect x="44" y="206" width="552" height="38" fill="#C8423F" />
        <rect x="44" y="244" width="552" height="56" fill="#3DBFAD" />
        <rect
          x="178"
          y="138"
          width="284"
          height="98"
          rx="49"
          fill="#1B1B1D"
          stroke="#101011"
          strokeWidth="3"
        />
        <circle cx="232" cy="187" r="31" fill="#F7F4EC" />
        <circle cx="408" cy="187" r="31" fill="#F7F4EC" />
        <rect x="276" y="152" width="88" height="70" fill="#3A3A3D" />
        <rect x="282" y="156" width="76" height="34" fill="#F7F4EC" />
        <polygon points="200,322 440,322 454,404 186,404" fill="#38383B" />
        <polygon points="200,322 186,404 178,404 194,322" fill="#55555A" />
        <circle cx="320" cy="342" r="8" fill="#141415" stroke="#4A4A4E" strokeWidth="2" />
        <circle cx="224" cy="380" r="9" fill="#D8D8D8" />
        <circle cx="266" cy="380" r="9" fill="#0C0C0D" />
        <circle cx="374" cy="380" r="9" fill="#0C0C0D" />
        <circle cx="416" cy="380" r="9" fill="#D8D8D8" />
        <circle cx="70" cy="364" r="14" fill="#F5A040" />
        <circle cx="570" cy="364" r="14" fill="#F5A040" />
        <circle cx="22" cy="22" r="8" fill="#161617" stroke="#55555A" strokeWidth="2" />
        <circle cx="618" cy="22" r="8" fill="#161617" stroke="#55555A" strokeWidth="2" />
        <circle cx="22" cy="398" r="8" fill="#161617" stroke="#55555A" strokeWidth="2" />
        <circle cx="618" cy="398" r="8" fill="#161617" stroke="#55555A" strokeWidth="2" />
      </svg>

      {title ? (
        <div
          aria-hidden="true"
          className="absolute flex items-center overflow-hidden"
          style={{
            left: `${(LABEL.left / VIEW_W) * 100}%`,
            right: `${((VIEW_W - LABEL.right) / VIEW_W) * 100}%`,
            top: `${(LABEL.top / VIEW_H) * 100}%`,
            height: `${((LABEL.bottom - LABEL.top) / VIEW_H) * 100}%`,
            padding: `0 ${LABEL_PADDING_SHARE * 100}%`,
          }}
        >
          <span
            data-testid="cassette-title"
            className={`min-w-0 font-hand font-bold leading-[1.1] ${
              fit.twoLines ? "line-clamp-2 break-words" : "truncate"
            }`}
            style={{ color: INK, fontSize: fit.fontPx, padding: GLYPH_OVERHANG }}
          >
            {title}
          </span>
          {/* Off-screen copy at 100px on one line, measured to size the title. */}
          <span
            ref={measureRef}
            className="pointer-events-none invisible absolute left-0 top-0 whitespace-nowrap font-hand font-bold"
            style={{ fontSize: 100, padding: GLYPH_OVERHANG }}
          >
            {title}
          </span>
        </div>
      ) : null}
    </div>
  );
}
