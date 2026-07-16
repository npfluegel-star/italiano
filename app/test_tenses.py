"""Eval for the tense unlock ladder.

Nick knows only the presente and wants the rest "over time", so this decides
what he studies and when. Mastery-gated AND date-nudged: mastery alone can stall
forever, a date alone dumps passato prossimo on him while the presente is shaky.
"""

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from scheduler import (
    TENSE_LADDER,
    UNLOCK_MIN_CARDS,
    tense_retention,
    unlocked_tenses,
)

SCHEMA = (Path(__file__).parent / "schema_progress.sql").read_text()


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def drill(conn, mood, tense, n, correct, mature=True):
    """n conjugation cards for a tense, `correct` of them passing on the review
    the mastery gate counts.

    mature=True (default): each card gets a WARMUP review first (an earlier ts,
    stability_after=10), so the counted review's stability GOING IN is already
    >= MATURE_STABILITY_DAYS and thus counts toward mastery. This is what genuine
    retention looks like -- a cell that held across a night, not a first answer.
    mature=False: a single fresh review per card, stability_before NULL, which
    the (fixed) gate must IGNORE -- answering 60 brand-new cells right once is
    not mastery, it's the bug sim.py caught.
    """
    for i in range(n):
        cur = conn.execute(
            "INSERT INTO card (item_key, card_type, state, stability) "
            "VALUES (?, 'conjugate', 2, 10)",
            (f"conj:v{i}:{mood}:{tense}:1s",))
        cid = cur.lastrowid
        if mature:
            conn.execute(
                "INSERT INTO review (card_id, rating, verdict, stability_after, ts) "
                "VALUES (?, 3, 'x', 10, datetime('now', '-2 days'))", (cid,))
        conn.execute(
            "INSERT INTO review (card_id, rating, verdict, stability_after, ts) "
            "VALUES (?,?,?,10, datetime('now', '-1 day'))",
            (cid, 3 if i < correct else 1, "x"))
    conn.commit()


class TestLadderShape:
    def test_presente_is_first_and_ungated(self):
        assert TENSE_LADDER[0][:2] == ("indicative", "present")
        assert TENSE_LADDER[0][2] is None, "he already knows it — never gate it"

    def test_passato_prossimo_is_second(self):
        # It's where the essere/avere work pays off, and it's how you say what
        # you did. Textbook order would put imperfetto here; Milan wouldn't.
        assert TENSE_LADDER[1][:2] == ("indicative", "perfect")

    def test_condizionale_before_imperfetto(self):
        # vorrei/potrei is most of what makes you sound civil in a shop.
        labels = [t[3] for t in TENSE_LADDER]
        assert labels.index("condizionale") < labels.index("imperfetto")


class TestUnlock:
    def test_day_zero_gives_only_presente(self, conn):
        out = unlocked_tenses(conn, day_index=0)
        assert [t[2] for t in out] == ["presente"]

    def test_mastery_opens_the_next_tense_early(self, conn):
        # 100% on 60 presente reviews of MATURE cells (retained across a night),
        # on day 2 — well before the day-14 nudge. Genuine mastery still unlocks
        # early; the fix only stops FRESH correctness from counting.
        drill(conn, "indicative", "present", 60, 60)
        out = unlocked_tenses(conn, day_index=2)
        assert "passato prossimo" in [t[2] for t in out]

    def test_fresh_cells_are_not_mastery(self, conn):
        # The confirmed bug (app/sim.py): 60 brand-new presente cells each
        # answered right ONCE, never retained overnight, must NOT read as mastery
        # and unlock passato prossimo on day 2. Immature reviews don't count.
        drill(conn, "indicative", "present", 60, 60, mature=False)
        out = unlocked_tenses(conn, day_index=2)
        assert [t[2] for t in out] == ["presente"], \
            "answering fresh cells right once is not mastery — that was the bug"

    def test_poor_mastery_holds_the_gate(self, conn):
        drill(conn, "indicative", "present", 60, 30)   # 50%
        out = unlocked_tenses(conn, day_index=2)
        assert [t[2] for t in out] == ["presente"], "shaky presente must not unlock more"

    def test_date_nudge_opens_it_anyway(self, conn):
        # Same shaky 50%, but it's day 20. Milan doesn't wait.
        drill(conn, "indicative", "present", 60, 30)
        out = unlocked_tenses(conn, day_index=20)
        assert "passato prossimo" in [t[2] for t in out]

    def test_thin_evidence_is_not_mastery(self, conn):
        # 100% but only 5 reviews — noise, not proof.
        drill(conn, "indicative", "present", 5, 5)
        assert 5 < UNLOCK_MIN_CARDS
        out = unlocked_tenses(conn, day_index=2)
        assert [t[2] for t in out] == ["presente"]

    def test_ladder_does_not_skip_ahead(self, conn):
        # Day 30 would nudge open both PP (14) and condizionale (24), but the
        # ladder is ordered — you don't get condizionale without PP first.
        out = unlocked_tenses(conn, day_index=30)
        labels = [t[2] for t in out]
        assert labels[:2] == ["presente", "passato prossimo"]
        i = labels.index("passato prossimo")
        assert all(l in labels[:i + 1] for l in ["presente"])

    def test_unlock_is_sticky(self, conn):
        drill(conn, "indicative", "present", 60, 60)
        unlocked_tenses(conn, day_index=2)
        # Retention then collapses. The tense must NOT re-lock: cards already
        # carry SRS state and orphaning them mid-deck loses real history.
        conn.execute("DELETE FROM review")
        conn.commit()
        out = unlocked_tenses(conn, day_index=3)
        assert "passato prossimo" in [t[2] for t in out]


class TestTenseRetention:
    def test_none_without_history(self, conn):
        assert tense_retention(conn, "indicative", "present") == (None, 0)

    def test_counts_only_its_own_tense(self, conn):
        drill(conn, "indicative", "present", 10, 10)
        drill(conn, "indicative", "perfect", 10, 0)
        assert tense_retention(conn, "indicative", "present") == (1.0, 10)
        assert tense_retention(conn, "indicative", "perfect") == (0.0, 10)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
