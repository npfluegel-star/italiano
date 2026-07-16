"""The review budget: a missed day must cost a normal day, not a double one.

The app throttled NEW cards and never capped REVIEWS, which are 80-90% of the
load. The governor was on the wrong pedal. Simulated over 48 days at 50
words/day and a 75% pass rate (real fsrs, real interleave):

    steady state    median 332/day, p90 461, MAX 486
    3-day gap @d26  632 reps on the return day (~115 min) vs 367 normal

`main.py`'s `LIMIT 50` looked like a cap and is a page size -- the loop refills
it. So there was no bound at all.

These tests pin BOTH halves of the fix, because either alone leaves the hole:
  * the review cap stops the spike;
  * the backlog gate stops NEW words being poured on top of a queue he already
    can't clear -- which is how a 3-day gap becomes a fortnight of debt.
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


def add_reviews_today(conn, n):
    for i in range(n):
        conn.execute(
            "INSERT INTO review (card_id, ts, rating, stability_after) "
            "VALUES (1, datetime('now'), 3, 10.0)")
    conn.commit()


class TestReviewBudget:
    def test_a_fresh_day_has_the_full_budget(self, p):
        assert S.review_budget_left(p) == S.REVIEW_BUDGET_PER_DAY

    def test_budget_decrements_with_work_done(self, p):
        add_reviews_today(p, 120)
        assert S.review_budget_left(p) == S.REVIEW_BUDGET_PER_DAY - 120

    def test_budget_floors_at_zero_and_never_goes_negative(self, p):
        add_reviews_today(p, S.REVIEW_BUDGET_PER_DAY + 250)
        assert S.review_budget_left(p) == 0

    def test_yesterdays_reviews_do_not_count_against_today(self, p):
        # The cap is per-DAY. If it leaked across days it would ratchet shut and
        # look exactly like the app deciding he was finished forever.
        p.execute("INSERT INTO review (card_id, ts, rating, stability_after) "
                  "VALUES (1, datetime('now','-1 day'), 3, 10.0)")
        p.commit()
        assert S.review_budget_left(p) == S.REVIEW_BUDGET_PER_DAY

    def test_the_budget_does_not_bind_on_a_normal_day(self, p):
        # The whole point: he ACCEPTED ~90-110 min/day. The cap must not shrink
        # that. Simulated steady-state maximum is 486 reps; the cap sits above
        # it, so a normal day is never clipped.
        assert S.REVIEW_BUDGET_PER_DAY > 486, (
            "cap is below the simulated steady-state max -- it would create "
            "permanent debt on a day he did everything right")


class TestBacklogGate:
    def test_a_normal_queue_is_not_backlogged(self, p):
        add_due(p, 100)
        assert not S.backlogged(p)
        assert S.new_allowance(p)[0] == S.MAX_NEW_PER_DAY

    def test_a_gap_sized_queue_is_backlogged(self, p):
        # The measured 3-day-gap return: 632 due.
        add_due(p, 632)
        assert S.backlogged(p)

    def test_backlog_throttles_new_words_to_the_floor(self, p):
        add_due(p, 632)
        allowed, _ = S.new_allowance(p)
        assert allowed == S.MIN_NEW_PER_DAY, (
            "new words are still pouring in on top of a backlog he can't clear")

    def test_backlog_gate_fires_on_day_one_when_retention_cannot(self, p):
        """The reason the gate is on the backlog and not on retention.

        `measured_retention` needs a card at stability >= 7 reviewed TWICE, and
        the FSRS trajectory can't reach that before ~day 11. So retention is
        None -- and the allowance a flat 50 -- for the first week and a half, no
        matter how badly he's doing. The retention gate is structurally
        incapable of firing during exactly the window where 50/day buries him.
        The backlog is observable immediately.
        """
        add_due(p, 632)
        assert S.measured_retention(p) is None, "fixture no longer models day 1"
        allowed, ret = S.new_allowance(p)
        assert ret is None
        assert allowed == S.MIN_NEW_PER_DAY, (
            "with no retention signal yet, a 632-card backlog still yields the "
            "full 50/day -- the day-11 dead zone is unfixed")

    def test_no_backlog_and_no_history_still_gives_the_full_ceiling(self, p):
        # Don't over-correct: day 1 with an empty queue must still be 50.
        assert S.new_allowance(p)[0] == S.MAX_NEW_PER_DAY
