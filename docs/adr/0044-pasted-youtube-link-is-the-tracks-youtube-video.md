# ADR 0044: A pasted YouTube link is the track's YouTube video

**Status:** Accepted
**Date:** 2026-12-22

## Context

A player can paste a YouTube link into the find card instead of searching. The
resolver (`app/services/link_resolver.py`) reads the video's title through
oEmbed, cleans it, and searches the catalog for a match, because a submission
needs an ISRC and the catalog is where ISRCs come from (§8 of the technical
design). When that search hits, the catalog's top result becomes the track.

Two things went wrong on that path, and the second is what players noticed:

1. **The pasted video id was dropped.** The resolver returned only the catalog
   identity. Nothing downstream knew which video the player had pasted.
2. **The YouTube link was a guess.** `POST /songs/resolve` then called
   `youtube.video_id_for(title, artist)`, a YouTube Data API `search.list`
   lookup on the catalog title, and stored whatever it ranked first as
   `submissions.youtube_video_id`. That id drives the mix's YouTube list
   (`watch_videos`) and the exchange list. A player who pasted a specific live
   take, a specific remaster upload, or a fan video got a different video in the
   mix, sometimes a different recording altogether.

The same path also accepted a YouTube URL that names no video at all (a
playlist, a channel, an `@handle`), asked oEmbed about it, and searched the
catalog for the playlist's title as if it were a song.

## Decision

**The video in a pasted YouTube link is authoritative for YouTube. The catalog
still drives every other platform.**

- When a pasted YouTube URL matches a catalog track, the track keeps the catalog
  identity (ISRC, title, artist, album), so Spotify and Apple Music resolve
  exactly as before. Its YouTube video is the exact pasted id. `search.list` is
  not called at all.
- A YouTube URL with no extractable video id (playlist, channel, handle, home
  page) is rejected with a 400 before oEmbed is called. The extractor also
  recognises `/shorts/`, `/live/` and `/embed/` paths and
  `youtube-nocookie.com/embed/`, so those resolve like a watch link.
- `POST /songs/resolve` reports `youtube_video_id_origin`: `"pasted"` for a
  pasted id (a catalog hit, or a source-only YouTube track), `"api"` for one
  `search.list` found, null when there is no id. The client echoes `"pasted"`
  back on submit.
- `submissions.youtube_video_id_origin` records it. `'pasted'` rows are
  **exempt from ADR 0016's 30-day retention sweep.** A pasted id is something
  the user typed in, not YouTube API Data, which is the same reasoning ADR 0016
  already applies to a `youtube:<id>` source_key. NULL means API-sourced or
  legacy, and it still expires.
- The origin is written on every submit and every replace, so swapping a pasted
  song for a searched one clears the exemption rather than carrying it onto an
  API-sourced id.

## Consequences

**Forward-only.** Submissions made before this change cannot be repaired. The
pasted URL was never stored, so there is no way to know which video a player
originally pasted. Those rows keep their guessed id, with a NULL origin, and
age out through the retention sweep like any other API-sourced id.

**Saves `search.list` quota.** Every pasted YouTube link that hits the catalog
now costs zero `search.list` calls instead of one, against a budget of 100 a
day (ADR 0015).

**The origin is asserted by the client.** The server can't prove an id was
pasted, since the URL isn't sent on submit. This doesn't open a retention gap:
any client could get the same row by pasting that video's URL, which makes the
id user-supplied either way.

**The exchange is unchanged.** `direct_mix_tracks.youtube_video_id` already
takes the id echoed from resolve, so the pasted video flows into a sent mix with
no schema change. It gets no origin column, because no retention sweep covers
`direct_mix_tracks` today. That gap predates this decision and is out of scope
here.

**A pasted video may not be the canonical recording.** If a player pastes a
cover or a live version that the catalog maps to the studio ISRC, Spotify and
Apple get the studio track while YouTube plays what was pasted. That is
deliberate: the player chose that video, and the catalog match is the closest
the other platforms can get. So it isn't silent, the resolve response carries
display-only `pasted_video_title` and `catalog_match_uncertain`, and the find
card can say "matched as X on Spotify/Apple". The check is deliberately
conservative: both sides are normalized (accents, case, punctuation, a trailing
"feat." segment), and title and artist each agree if one contains the other on
whole words. It also fires when the raw video title carries a version word
(cover, remix, live, acoustic, sped up, slowed, instrumental, karaoke,
nightcore, reverb, mashup, bootleg, demo) that the catalog title lacks, because
title cleanup strips "(Acoustic Cover)" or "(X Remix)" before the search. It
fires on a cover, a remix or a different song, not on formatting noise such as
"(Official Video)", "(Lyrics)" or "(Remastered)". It is a hint, not a gate, and
is never persisted.

**Known limits of the match check.** All are display-only: the worst case is a
note that shows when it shouldn't, or doesn't show when it should.

- An upload titled "Title - Artist" (reversed) is split the wrong way and
  false-flags.
- A non-Latin title against a romanized catalog title false-flags, and a CJK
  title written without spaces defeats whole-word containment.
- A short catalog title contained in a longer one by the same artist ("Love"
  against "Love Story") doesn't flag.
- A title that starts with "Ft." can normalize to empty, which counts as
  agreeing.
- A same-artist live or alternate version whose video title has no marker word
  doesn't flag.

## Revisit if

- YouTube's policies are read, or clarified by Google's audit team, as treating
  a user-supplied video id stored alongside API-derived data as API Data.
- The pasted URL starts being stored, which would make the client-asserted
  origin checkable on the server and would let older rows be repaired.
- A client-asserted origin becomes a real problem. One option: resolve returns
  an HMAC over the pasted video id, keyed with a server secret, and submit
  accepts `youtube_video_id_origin: "pasted"` only with a valid signature. That
  makes the origin verifiable without storing the URL, at the cost of one more
  field on both payloads.
