"""Eval for the adaptive throttle and the productive-word count.

The throttle is behaviour-bearing: it decides how much Nick studies every day.
The lapse case is the one worth encoding -- an EXISTS-based maturity check
silently counts lapsed cards as mature and opens the throttle when it should
be closing.
"""

import datetime as dt
import sqlite3
from pathlib import Path

import pytest

from scheduler import (
    MAX_NEW_PER_DAY,
    MIN_NEW_PER_DAY,
    measured_retention,
    new_allowance,
    productive_count,
    rating_for,
)
from grading import Verdict
from fsrs import Rating

SCHEMA = (Path(__file__).parent / "schema_progress.sql").read_text()


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def add_card(conn, key, stability=None, state=2):
    cur = conn.execute(
        "INSERT INTO card (item_key, card_type, state, stability, difficulty, due) "
        "VALUES (?, 'produce_word', ?, ?, 5.0, datetime('now'))",
        (key, state, stability),
    )
    return cur.lastrowid


def add_review(conn, card_id, rating, stability_after, days_ago=0):
    ts = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO review (card_id, ts, rating, verdict, stability_after) "
        "VALUES (?, ?, ?, 'x', ?)",
        (card_id, ts, rating, stability_after),
    )


class TestRatingMap:
    def test_correct_is_good(self):
        assert rating_for(Verdict.CORRECT) == Rating.Good

    def test_accent_still_good(self):
        assert rating_for(Verdict.CORRECT_ACCENT) == Rating.Good

    def test_typo_is_hard_not_good(self):
        # He got it, but the spelling is shaky -- bring it back sooner.
        assert rating_for(Verdict.CORRECT_TYPO) == Rating.Hard

    def test_wrong_word_is_again(self):
        # A confusable near-miss is the MOST important failure to re-drill.
        assert rating_for(Verdict.WRONG_WORD) == Rating.Again

    def test_wordbank_forces_again_even_when_correct(self):
        assert rating_for(Verdict.CORRECT, used_wordbank=True) == Rating.Again

    def test_fast_correct_is_easy_only_when_mature(self):
        # Fast->Easy now requires the card to have matured first (a just-learned
        # word is answered fast EVERY time and would otherwise rocket its interval;
        # see TestFastPathNeedsMaturity in test_grading.py).
        assert rating_for(Verdict.CORRECT, fast=True, mature=True) == Rating.Easy
        assert rating_for(Verdict.CORRECT, fast=True, mature=False) == Rating.Good


class TestRetention:
    def test_none_without_history(self, conn):
        assert measured_retention(conn) is None

    def test_new_cards_excluded(self, conn):
        # Only the first review of a card -> no stability_before -> not mature.
        cid = add_card(conn, "word:uno:num")
        add_review(conn, cid, Rating.Again, 1.0, days_ago=1)
        assert measured_retention(conn) is None, "new-card failures must not count"

    def test_mature_card_counted(self, conn):
        cid = add_card(conn, "word:casa:noun", stability=30)
        add_review(conn, cid, Rating.Good, 20.0, days_ago=3)
        add_review(conn, cid, Rating.Good, 30.0, days_ago=1)
        assert measured_retention(conn) == 1.0

    def test_lapsed_card_does_not_stay_mature(self, conn):
        """The bug an EXISTS-based check would have.

        Card matures (20d), lapses hard (0.5d), then fails again while
        immature. That last failure must NOT count against mature retention.
        """
        cid = add_card(conn, "word:cosa:noun", stability=0.5)
        add_review(conn, cid, Rating.Good, 20.0, days_ago=5)   # mature
        add_review(conn, cid, Rating.Again, 0.5, days_ago=3)   # lapse (counts: was mature)
        add_review(conn, cid, Rating.Again, 0.4, days_ago=1)   # immature now, must not count
        # Window: only the middle review had stability_before >= 7.
        assert measured_retention(conn) == 0.0
        n = conn.execute(
            "SELECT COUNT(*) n FROM review WHERE rating = 1"
        ).fetchone()["n"]
        assert n == 2, "both failures exist; only one is a MATURE failure"

    def test_mixed(self, conn):
        for i in range(4):
            cid = add_card(conn, f"word:w{i}:noun", stability=30)
            add_review(conn, cid, Rating.Good, 20.0, days_ago=3)
            add_review(conn, cid, Rating.Good if i < 3 else Rating.Again, 25.0, days_ago=1)
        assert measured_retention(conn) == 0.75


class TestThrottle:
    def test_full_ceiling_before_any_history(self, conn):
        allowed, ret = new_allowance(conn)
        assert allowed == MAX_NEW_PER_DAY
        assert ret is None, "nothing to protect yet"

    def test_good_retention_keeps_ceiling(self, conn):
        for i in range(10):
            cid = add_card(conn, f"word:w{i}:noun", stability=30)
            add_review(conn, cid, Rating.Good, 20.0, days_ago=3)
            add_review(conn, cid, Rating.Good, 30.0, days_ago=1)
        allowed, ret = new_allowance(conn)
        assert ret == 1.0
        assert allowed == MAX_NEW_PER_DAY

    def test_poor_retention_throttles(self, conn):
        for i in range(10):
            cid = add_card(conn, f"word:w{i}:noun", stability=30)
            add_review(conn, cid, Rating.Good, 20.0, days_ago=3)
            add_review(conn, cid, Rating.Good if i < 6 else Rating.Again, 25.0, days_ago=1)
        allowed, ret = new_allowance(conn)
        assert ret == 0.6
        assert MIN_NEW_PER_DAY <= allowed < MAX_NEW_PER_DAY

    def test_never_stalls_to_zero(self, conn):
        for i in range(10):
            cid = add_card(conn, f"word:w{i}:noun", stability=30)
            add_review(conn, cid, Rating.Good, 20.0, days_ago=3)
            add_review(conn, cid, Rating.Again, 1.0, days_ago=1)
        allowed, ret = new_allowance(conn)
        assert ret == 0.0
        assert allowed == MIN_NEW_PER_DAY, "a floor keeps momentum alive"


def retrieved_on_two_days(conn, card_id):
    """The history a mature card must actually have.

    productive_count now also requires retrieval on two DIFFERENT days, because
    stability+state alone counted one sub-3-second answer (Easy -> stability
    8.296) as a word he can produce. This fixture used to build cards with
    stability=30 and NO reviews at all -- a state that cannot exist, since
    stability is a consequence of reviewing. Giving them the history they'd
    really have keeps the test testing the maturity gates rather than the gap.
    """
    for days_ago in (2, 0):
        add_review(conn, card_id, rating=3, stability_after=10.0, days_ago=days_ago)
    conn.commit()


class TestProductiveCount:
    def test_counts_only_mature_review_cards(self, conn):
        # Same assertion as before, same discrimination: only the stability and
        # state gates decide these five. Each card carries the review history a
        # real card of its state would have.
        for key, stability, state in [
            ("word:a:noun", 30, 2),      # yes
            ("word:b:noun", 8, 2),       # yes
            ("word:c:noun", 3, 2),       # too shaky
            ("word:d:noun", None, 0),    # new
            ("word:e:noun", 30, 3),      # relearning
        ]:
            cid = add_card(conn, key, stability=stability, state=state)
            retrieved_on_two_days(conn, cid)
        assert productive_count(conn) == 2

    def test_a_single_fast_answer_is_not_production(self, conn):
        # The inflation this gate exists to stop: one Easy answer lands at
        # stability 8.296, straight past MATURE, on a word he saw for 3 seconds.
        cid = add_card(conn, "word:f:noun", stability=8.296, state=2)
        add_review(conn, cid, rating=4, stability_after=8.296)   # 4 = Easy
        conn.commit()
        assert productive_count(conn) == 0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
