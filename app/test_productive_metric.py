"""The headline number must be the one worth betting on in Milan.

`productive_count` counted stability >= 7 AND state = 2. The fast path grades
Easy (rating_for, `fast=True`), and a first Easy answer lands at stability 8.30
-- past the threshold on a word seen ONCE, for three seconds. With 232 imported
Duolingo words the headline could have read ~25 on day 1 for words he'd fail on
day 9.

Nick's standing instruction is to rest on real findings, not flattering indexes.
An index that counts one 3-second answer as "I can produce this" is exactly the
thing he redlines -- and it's the app's only motivational signal, so inflating it
corrupts the one number he'd steer by.

The fix: retrieval on two DIFFERENT days. One answer is recognition; two,
separated by a night's forgetting, is knowledge.
"""

import sqlite3

import pytest

import scheduler as S


@pytest.fixture
def p(tmp_path):
    conn = sqlite3.connect(tmp_path / "progress.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE card (
            id INTEGER PRIMARY KEY, item_key TEXT NOT NULL, card_type TEXT NOT NULL,
            state INTEGER NOT NULL DEFAULT 0, step INTEGER, stability REAL,
            difficulty REAL, due TEXT, last_review TEXT);
        CREATE TABLE review (
            id INTEGER PRIMARY KEY, card_id INTEGER NOT NULL,
            ts TEXT NOT NULL DEFAULT (datetime('now')), rating INTEGER NOT NULL,
            verdict TEXT, answer TEXT, duration_ms INTEGER, used_wordbank INTEGER,
            stability_after REAL, card_before_json TEXT);
    """)
    conn.commit()
    return conn


def card(conn, key, stability=10.0, state=2, ctype="produce_word"):
    cur = conn.execute(
        "INSERT INTO card (item_key, card_type, state, stability) VALUES (?,?,?,?)",
        (key, ctype, state, stability))
    conn.commit()
    return cur.lastrowid


def review(conn, cid, days_ago=0, rating=3):
    conn.execute(
        "INSERT INTO review (card_id, ts, rating, stability_after) "
        "VALUES (?, datetime('now', ?), ?, 10.0)",
        (cid, f"-{days_ago} days", rating))
    conn.commit()


class TestProductiveCount:
    def test_one_fast_answer_is_not_production(self, p):
        """The whole point. Measured: a first Easy answer -> stability 8.296."""
        cid = card(p, "word:essere:verb", stability=8.296)
        review(p, cid, days_ago=0)
        assert S.productive_count(p) == 0, (
            "one sub-3-second answer still counts as a word he can produce")

    def test_two_answers_on_the_SAME_day_is_not_production(self, p):
        # FSRS learning steps are 60s/600s, so two same-day reps are routine and
        # prove nothing about overnight retention -- that's the forgetting the
        # whole app exists to measure.
        cid = card(p, "word:essere:verb", stability=10.0)
        review(p, cid, days_ago=0)
        review(p, cid, days_ago=0)
        assert S.productive_count(p) == 0, "two same-day reps counted as knowing it"

    def test_two_answers_on_different_days_is_production(self, p):
        cid = card(p, "word:essere:verb", stability=10.0)
        review(p, cid, days_ago=2)
        review(p, cid, days_ago=0)
        assert S.productive_count(p) == 1

    def test_a_failed_retrieval_does_not_count_as_one(self, p):
        # rating 1 = Again. Being shown the answer isn't retrieving it.
        cid = card(p, "word:essere:verb", stability=10.0)
        review(p, cid, days_ago=2, rating=1)
        review(p, cid, days_ago=0, rating=3)
        assert S.productive_count(p) == 0

    def test_still_requires_stability_and_state(self, p):
        # Don't lose the original gate while adding the new one.
        cid = card(p, "word:x:noun", stability=3.0)      # below MATURE
        review(p, cid, days_ago=2)
        review(p, cid, days_ago=0)
        assert S.productive_count(p) == 0

        cid2 = card(p, "word:y:noun", stability=10.0, state=1)   # still learning
        review(p, cid2, days_ago=2)
        review(p, cid2, days_ago=0)
        assert S.productive_count(p) == 0

    def test_only_produce_word_counts(self, p):
        # Conjugation and sentence cards are not "words you can produce".
        cid = card(p, "conj:essere:indicative:present:1s", ctype="conjugate")
        review(p, cid, days_ago=2)
        review(p, cid, days_ago=0)
        assert S.productive_count(p) == 0

    def test_the_imported_duolingo_case(self, p):
        """The concrete scenario: 232 imported words, day 1, all answered fast.

        These skip the on-ramp's teaching steps, so they're the MOST likely to be
        answered in under 3 seconds -- and they're his weakest, since they're
        recognition-level from testing out of Duolingo units. Under the old rule
        the headline would have jumped to ~232 before he learned anything.
        """
        for i in range(232):
            cid = card(p, f"word:w{i}:noun", stability=8.296)
            review(p, cid, days_ago=0)
        assert S.productive_count(p) == 0, (
            "day-1 headline is inflated by imported words answered fast")
