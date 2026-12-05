"""record Phil's missed votes on Slamlumni the Third, mix 1 (one-off data fix)

Revision ID: b7d2e4f19c3a
Revises: a3f5c9e17b24
Create Date: 2026-12-05 00:00:00.000000

MysteryMixClub-p5q4. A member missed voting on "This Playlist Is Murder"
(Slamlumni the Third, mystery mix 1) after it closed. Reopening voting in-app
was built and reverted (#420/#421); the agreed fix is to record his ballot
directly. A migration is the only sanctioned route to prod data (no prod
SSH), so this is one.

Deploy-safe by design: every guard that fails emits a NOTICE and skips,
never raises. Staging, local and test databases don't have this club, so it is
a no-op there. Idempotent: does nothing if he already has votes on the mix.
Results are computed from `votes` at read time, so nothing else needs
updating.
"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b7d2e4f19c3a"
down_revision: Union[str, Sequence[str], None] = "a3f5c9e17b24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_UPGRADE_SQL = r"""
DO $$
DECLARE
  picks text[] := ARRAY[
    'country death song', 'little sadie', 'psycho',
    'murder was the case', 'the rake''s song'
  ];
  v_club uuid; v_mix uuid; v_cap int; v_state text;
  v_phil uuid; v_vibing boolean; n int; t text;
BEGIN
  SELECT count(*) INTO n FROM clubs WHERE name ILIKE 'slamlumni the third';
  IF n <> 1 THEN
    RAISE NOTICE 'p5q4: % clubs named Slamlumni the Third; skipping', n;
    RETURN;
  END IF;
  SELECT id INTO v_club FROM clubs WHERE name ILIKE 'slamlumni the third';

  SELECT id, votes_per_player, state INTO v_mix, v_cap, v_state
  FROM mixes WHERE club_id = v_club AND mix_number = 1;
  IF v_mix IS NULL OR v_state <> 'closed' THEN
    RAISE NOTICE 'p5q4: mix 1 missing or not closed (%); skipping', v_state;
    RETURN;
  END IF;
  IF array_length(picks, 1) > v_cap THEN
    RAISE NOTICE 'p5q4: 5 picks exceed votes_per_player %; skipping', v_cap;
    RETURN;
  END IF;

  SELECT count(*) INTO n
  FROM club_members cm JOIN users u ON u.id = cm.user_id
  WHERE cm.club_id = v_club AND cm.removed_at IS NULL
    AND u.display_name ILIKE '%phil%';
  IF n <> 1 THEN
    RAISE NOTICE 'p5q4: % active members match "phil"; skipping', n;
    RETURN;
  END IF;
  SELECT cm.user_id, cm.vibe_mode INTO v_phil, v_vibing
  FROM club_members cm JOIN users u ON u.id = cm.user_id
  WHERE cm.club_id = v_club AND cm.removed_at IS NULL
    AND u.display_name ILIKE '%phil%';

  -- Same eligibility as cast_votes: stance comes from his own submission if
  -- he has one, else his membership; vibers don't vote.
  SELECT participation_mode = 'vibing' INTO v_vibing
  FROM submissions WHERE mix_id = v_mix AND user_id = v_phil LIMIT 1;
  IF v_vibing IS NULL THEN
    SELECT vibe_mode INTO v_vibing FROM club_members
    WHERE club_id = v_club AND user_id = v_phil;
  END IF;
  IF v_vibing THEN
    RAISE NOTICE 'p5q4: member is vibing on this mix; skipping';
    RETURN;
  END IF;

  IF EXISTS (SELECT 1 FROM votes WHERE mix_id = v_mix AND voter_id = v_phil) THEN
    RAISE NOTICE 'p5q4: member already has votes on this mix; skipping';
    RETURN;
  END IF;

  FOREACH t IN ARRAY picks LOOP
    SELECT count(*) INTO n FROM submissions
    WHERE mix_id = v_mix AND lower(replace(title, '’', '''')) = t;
    IF n <> 1 THEN
      RAISE NOTICE 'p5q4: title "%" matched % submissions; skipping', t, n;
      RETURN;
    END IF;
  END LOOP;

  IF EXISTS (
    SELECT 1 FROM submissions
    WHERE mix_id = v_mix AND user_id = v_phil
      AND lower(replace(title, '’', '''')) = ANY (picks)
  ) THEN
    RAISE NOTICE 'p5q4: a pick is the member''s own song; skipping';
    RETURN;
  END IF;

  INSERT INTO votes (id, mix_id, voter_id, submission_id, weight)
  SELECT gen_random_uuid(), v_mix, v_phil, s.id, 1
  FROM submissions s
  WHERE s.mix_id = v_mix AND lower(replace(s.title, '’', '''')) = ANY (picks);
  GET DIAGNOSTICS n = ROW_COUNT;
  RAISE NOTICE 'p5q4: inserted % votes', n;
END $$;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    # Data fix only; nothing structural to undo. Removing the votes would need
    # the same lookups and is a deliberate decision, not a schema rollback.
    pass
