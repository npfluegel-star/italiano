"""New-word intake throttles on RETENTION, not on pile size -- and there is no
daily review cap.

The earlier design (see git history) hard-capped the day at 500 reviews and cut
new-word intake to the floor whenever the due pile exceeded that cap
("backlogged"). That made sense while 500 sat above the steady-state load. It
stopped making sense at the tighter cadence (DESIRED_RETENTION 0.93 + the
maturity-gated fast path): the steady-state load now sits ABOVE 500, so the cap
bound every day and the backlog gate then choked vocabulary permanently.

Nick's call: remove the cap. On a heavy day he clears the whole queue; overdue
reviews just come back due. The honest "am I falling behind" signal is
measured_retention -- if he stops keeping up, his mature reviews fail and the
retention scale cuts intake on THAT, not on how big the (uncapped, expected)
pile is. These tests pin that new contract.
"""

import datetime as dt
import sqlite3

import pytest

import scheduler as S


@pytest.fixture
def p(tmp_path):
    """A progress.db with the real schema, seeded per-test."""
    conn = sqlite3.connect(tmp_path / "progress.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE card (
            id INTEGER PRIMARY KEY, item_key TEXT NOT NULL, card_type TEXT NOT NULL,
            state INTEGER NOT NULL DEFAULT 0, step INTEGER, stability REAL,
            difficulty REAL, due TEXT, last_review TEXT);
        CREATE TABLE review (
            id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL, ts TEXT NOT NULL
                DEFAULT (datetime('now')),
            rating INTEGER NOT NULL, verdict TEXT, answer TEXT, duration_ms INTEGER,
            used_wordbank INTEGER, stability_after REAL, card_before_json TEXT);
    """)
    conn.commit()
    return conn


def add_due(conn, n, card_type="produce_word"):
    """n cards that are due right now."""
    past = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat()
    for i in range(n):
        conn.execute(
            "INSERT INTO card (item_key, card_type, state, stability, due) "
            "VALUES (?,?,2,10.0,?)", (f"word:w{i}:noun", card_type, past))
    conn.commit()


def add_mature_reviews(conn, n, ok):
    """n mature produce_word reviews today, `ok` of them passed. Drives
    measured_retention: stability_before must be >= MATURE_STABILITY_DAYS, which
    the LAG window reads from the PRIOR review's stability_after, so seed a mature
    first review then the graded second."""
    conn.execute("INSERT INTO card (item_key, card_type, state, stability) "
                 "VALUES ('word:m:noun','produce_word',2,20.0)")
    cid = conn.execute("SELECT last_insert_rowid() r").fetchone()["r"]
    now = dt.datetime.now(dt.UTC)
    for i in range(n):
        # prior review leaves the card mature (stability_after 20)
        conn.execute(
            "INSERT INTO review (card_id, ts, rating, stability_after) VALUES (?,?,3,20.0)",
            (cid, (now - dt.timedelta(minutes=2 * i + 1)).isoformat()))
        # graded review: stability_before (LAG) == 20 >= 7 -> counts as mature
        conn.execute(
            "INSERT INTO review (card_id, ts, rating, stability_after) VALUES (?,?,?,20.0)",
            (cid, (now - dt.timedelta(minutes=2 * i)).isoformat(), 3 if i < ok else 1))
    conn.commit()


class TestNoReviewCap:
    def test_the_cap_machinery_is_gone(self):
        # The whole point of the change: there is no daily review budget anymore.
        assert not hasattr(S, "REVIEW_BUDGET_PER_DAY")
        assert not hasattr(S, "review_budget_left")
        assert not hasattr(S, "backlogged")


class TestIntakeThrottlesOnRetentionNotPile:
    def test_a_huge_due_pile_does_not_throttle_new_words(self, p):
        # The reversal: 632 due (the old "3-day gap" backlog) used to cut intake
        # to the floor. With no cap the pile is just expected load -- intake holds.
        add_due(p, 632)
        allowed, ret = S.new_allowance(p)
        assert ret is None, "no mature history yet -> retention unmeasured"
        assert allowed == S.MAX_NEW_PER_DAY, (
            "a big (uncapped, expected) pile must NOT choke vocabulary anymore")

    def test_empty_queue_no_history_gives_the_ceiling(self, p):
        assert S.new_allowance(p)[0] == S.MAX_NEW_PER_DAY

    def test_high_retention_keeps_the_ceiling(self, p):
        add_mature_reviews(p, 20, ok=19)          # 95% -- coping fine
        allowed, ret = S.new_allowance(p)
        assert ret is not None and ret >= S.RETENTION_TARGET
        assert allowed == S.MAX_NEW_PER_DAY

    def test_low_retention_throttles_intake(self, p):
        add_mature_reviews(p, 20, ok=12)          # 60% -- falling behind
        allowed, ret = S.new_allowance(p)
        assert ret is not None and ret < S.RETENTION_TARGET
        assert S.MIN_NEW_PER_DAY <= allowed < S.MAX_NEW_PER_DAY, (
            "when mature reviews start failing, intake must scale DOWN")

    def test_retention_throttle_ignores_pile_size(self, p):
        # Same failing retention, with and without a big pile -> same allowance.
        # Proves the throttle is on retention, not on the queue depth.
        add_mature_reviews(p, 20, ok=12)
        low_only = S.new_allowance(p)[0]
        add_due(p, 800)
        assert S.new_allowance(p)[0] == low_only
