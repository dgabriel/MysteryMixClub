/** Small shared helpers for the person-to-person mystery mix screens
 *  (MysteryMixClub-ucsmr6). */

export function formatShortDate(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

/** Where "send one back" goes: compose, pinned to the thread, with the theme
 *  offered for reuse (a response may keep it or set its own). */
export function respondPath(threadId: string, theme?: string): string {
  const params = new URLSearchParams({ thread: threadId });
  if (theme) params.set("theme", theme);
  return `/exchange/new?${params.toString()}`;
}

/** "all 3 songs" / "2 of 3 songs", worded like every other playlist row. */
export function songCount(matched: number, total: number): string {
  return matched >= total ? `all ${total} songs` : `${matched} of ${total} songs`;
}
