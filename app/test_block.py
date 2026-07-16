"""The bounded block: a finishable unit, because an unbounded one gets abandoned.

Nick does ~15-question, ~4-minute Duolingo lessons -- one lesson, then he tests
out of the unit. It is the only tool that ever stuck for him. This app offered
"everything due + 50 new": 45-105 minutes, no end, and a two-line done screen.
An audit put this above every content fix: the highest-leverage adherence lever
is CLOSURE, and it must be delivered with no streak, no XP, no score.

These pin the mechanism. The block edge has to be:
  * durable   -- it survives a reload, or a closed block silently reopens and
                 the screen takes back the thing it just gave him;
  * per-day   -- it resets, or yesterday's blocks shrink today's first one;
  * honest    -- the summary counts the log, and says nothing that would be
                 false on a bad day.
"""

import datetime as dt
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
        CREATE TABLE day (
            date TEXT PRIMARY KEY, new_introduced INTEGER NOT NULL DEFAULT 0,
            allowance INTEGER, retention REAL,
            blocks_ack INTEGER NOT NULL DEFAULT 0);
    """)
    conn.commit()
    return conn


def answer(conn, n, verdict="correct", stability=2.0, ctype="produce_word",
           lemma=None, days_ago=0):
    """n answered cards, as the app would leave them."""
    for i in range(n):
        cur = conn.execute(
            "INSERT INTO card (item_key, card_type, state, stability) VALUES (?,?,2,?)",
            (f"word:{lemma or 'w%d' % i}:noun", ctype, stability))
        conn.execute(
            "INSERT INTO review (card_id, ts, rating, verdict, stability_after) "
            "VALUES (?, datetime('now', ?), 3, ?, ?)",
            (cur.lastrowid, f"-{days_ago} days", verdict, stability))
    conn.commit()


class TestBlockBoundary:
    def test_a_fresh_block_is_not_full(self, p):
        assert S.cards_this_block(p) == 0
        assert not S.block_full(p)

    def test_the_block_fills(self, p):
        answer(p, S.BLOCK_SIZE - 1)
        assert not S.block_full(p), "ended a card early"
        answer(p, 1)
        assert S.block_full(p)

    def test_acking_opens_the_next_block(self, p):
        answer(p, S.BLOCK_SIZE)
        assert S.block_full(p)
        S.ack_block(p)
        assert not S.block_full(p), "acking did not move the boundary"
        assert S.cards_this_block(p) == 0

    def test_the_boundary_is_durable(self, p):
        """The whole point. It must survive a reload.

        If the edge lived in the page, closing the laptop mid-session and coming
        back would reopen a block he already finished -- silently taking back the
        one thing this screen exists to give him.
        """
        answer(p, S.BLOCK_SIZE)
        S.ack_block(p)
        answer(p, 3)
        reopened = sqlite3.connect(p.execute("PRAGMA database_list").fetchone()[2])
        reopened.row_factory = sqlite3.Row
        assert S.cards_this_block(reopened) == 3
        assert S.blocks_ack(reopened) == 1

    def test_yesterdays_blocks_do_not_shrink_todays(self, p):
        # blocks_ack is keyed by date. If it leaked, a good yesterday would make
        # today's first block end early -- or never end at all.
        answer(p, S.BLOCK_SIZE, days_ago=1)
        p.execute("INSERT INTO day (date, blocks_ack) "
                  "VALUES (date('now','-1 day'), 1)")
        p.commit()
        assert S.cards_this_block(p) == 0
        assert S.blocks_ack(p) == 0

    def test_the_block_never_goes_negative(self, p):
        # ack without the reviews to back it (a double-POST, a manual edit)
        # must not make cards_this_block negative and wedge the drill open.
        S.ack_block(p)
        S.ack_block(p)
        assert S.cards_this_block(p) == 0
        assert not S.block_full(p)

    def test_block_size_is_a_real_unit(self, p):
        # ~20 typed answers x ~11s ~= 4 minutes -- the unit he actually repeats.
        # Bigger than a Duolingo lesson in count because a card here is typed
        # production, not a tap.
        assert 12 <= S.BLOCK_SIZE <= 25


class TestBlockSummary:
    def test_it_counts_only_this_block(self, p):
        answer(p, S.BLOCK_SIZE, verdict="correct")
        S.ack_block(p)
        answer(p, 5, verdict="wrong")
        s = S.block_summary(p)
        assert s["cards"] == 5
        assert s["verdicts"] == {"wrong": 5}, \
            f"the previous block leaked into this summary: {s['verdicts']}"
        assert s["blocks_done"] == 2

    def test_matured_words_are_measured_not_asserted(self, p):
        # "6 words crossed 7 days" is the only claim worth making, and it has to
        # be true: only cards actually at/over the maturity line count.
        answer(p, 3, stability=S.MATURE_STABILITY_DAYS + 1, lemma="andare")
        answer(p, 4, stability=2.0, lemma="parlare")
        s = S.block_summary(p)
        assert [w["lemma"] for w in s["matured"]] == ["andare"], \
            f"claimed {s['matured']}"

    def test_matured_words_carry_their_english(self, tmp_path, p):
        """The screen shows the words BIG with their gloss beside them.

        Without the deck the summary returns bare lemmas and the design silently
        degrades to a column of Italian with an empty column next to it -- which
        is what shipped the first time I wired this.
        """
        c = sqlite3.connect(tmp_path / "content.db")
        c.row_factory = sqlite3.Row
        c.executescript(
            "CREATE TABLE word (item_key TEXT, lemma TEXT, gloss TEXT);"
            "INSERT INTO word VALUES ('word:andare:noun','andare','to go');")
        answer(p, 1, stability=S.MATURE_STABILITY_DAYS + 1, lemma="andare")
        s = S.block_summary(p, c)
        assert s["matured"] == [{"lemma": "andare", "gloss": "to go"}]

    def test_only_his_own_sentences_are_shown(self, tmp_path, p):
        # "And you built these" must be his output, not a sample of what he
        # could have built -- and a sentence he got WRONG isn't something he
        # built.
        c = sqlite3.connect(tmp_path / "content.db")
        c.row_factory = sqlite3.Row
        c.executescript(
            "CREATE TABLE word (item_key TEXT, lemma TEXT, gloss TEXT);"
            "CREATE TABLE sentence (id INTEGER PRIMARY KEY, en TEXT, it TEXT);"
            "INSERT INTO sentence VALUES (1,'This one is for me.','Questo è per me.');"
            "INSERT INTO sentence VALUES (2,'I do not have it on me.','Non ce l''ho con me.');")
        cur = p.execute("INSERT INTO card (item_key, card_type, state, stability) "
                        "VALUES ('sent:1','produce_sentence',2,3.0)")
        p.execute("INSERT INTO review (card_id, rating, verdict, stability_after) "
                  "VALUES (?,3,'correct',3.0)", (cur.lastrowid,))
        cur = p.execute("INSERT INTO card (item_key, card_type, state, stability) "
                        "VALUES ('sent:2','produce_sentence',2,3.0)")
        p.execute("INSERT INTO review (card_id, rating, verdict, stability_after) "
                  "VALUES (?,1,'wrong',3.0)", (cur.lastrowid,))
        p.commit()
        s = S.block_summary(p, c)
        assert s["sentences"] == [{"en": "This one is for me.", "it": "Questo è per me."}], \
            f"a sentence he got wrong was presented as something he built: {s['sentences']}"

    def test_a_bad_block_reports_honestly(self, p):
        # Nothing here may flatter him. A block of all-wrong says so.
        answer(p, S.BLOCK_SIZE, verdict="wrong", stability=0.1)
        s = S.block_summary(p)
        assert s["matured"] == []
        assert s["verdicts"] == {"wrong": S.BLOCK_SIZE}

    def test_summary_carries_what_now(self, p):
        # The screen must be able to answer "what now?" without inventing
        # anything: how many reviews are still due. (There is no daily budget
        # anymore -- the cap was removed -- so no budget_left field.)
        answer(p, S.BLOCK_SIZE)
        s = S.block_summary(p)
        assert "reviews_left" in s
        assert "budget_left" not in s


class TestTheTwoNumbersAgree:
    """The block screen and the readout must not contradict each other.

    They did. The block announced "you can produce these 6 now" directly above a
    readout reading CAN PRODUCE 0 -- because productive_count also requires a
    second retrieval on a DIFFERENT day (one 3-second Easy answer lands at
    stability 8.3 on a word seen once), while the block counted stability alone.

    Two numbers disagreeing on one screen is exactly how "MEASURED, NOT SCORED"
    stops being true. The block reports what IT measured -- crossed 7 days --
    and leaves the harder claim to the headline.
    """

    def test_the_block_can_show_words_the_headline_does_not_count_yet(self, p):
        # Day 1: stability is over the line, but only one day of retrieval. The
        # block may show the word; the headline may not count it. Both are right.
        answer(p, 1, stability=S.MATURE_STABILITY_DAYS + 1, lemma="essere")
        assert len(S.block_summary(p)["matured"]) == 1
        assert S.productive_count(p) == 0, \
            "the strict headline metric regressed -- it would now flatter him"

    def test_they_converge_once_he_has_really_learned_it(self, p):
        # Second retrieval, second day: now both agree.
        cur = p.execute("INSERT INTO card (item_key, card_type, state, stability) "
                        "VALUES ('word:essere:verb','produce_word',2,9.0)")
        for days_ago in (2, 0):
            p.execute("INSERT INTO review (card_id, ts, rating, verdict, stability_after) "
                      "VALUES (?, datetime('now', ?), 3, 'correct', 9.0)",
                      (cur.lastrowid, f"-{days_ago} days"))
        p.commit()
        assert S.productive_count(p) == 1
        assert len(S.block_summary(p)["matured"]) >= 1


class TestNoScoring:
    def test_the_summary_contains_no_streak_or_score(self, p):
        """He said no streaks/XP twice, and the footer promises MEASURED, NOT SCORED.

        A guard, not a formality: a session-end screen is exactly where a
        motivational metric gets added later "just to be encouraging".
        """
        answer(p, S.BLOCK_SIZE)
        s = S.block_summary(p)
        banned = {"streak", "xp", "score", "points", "level", "gems", "hearts",
                  "combo", "rank_up", "badge"}
        assert not (banned & set(s)), f"scoring crept into the summary: {banned & set(s)}"


class TestTheBlockScreenIsNeverEmptyOnDayOne:
    """The closure screen must have something true to say on day 1.

    Measured against this app's real FSRS parameters: a first correct answer
    scores Good -> stability 2.31. Only a sub-3-second Easy reaches 8.30. So on
    day 1-2 NOTHING can cross the 7-day line unless he answers faster than he
    can think — and the block screen, the app's designated adherence mechanism,
    read "Nothing crossed 7 days this block" on the two days adherence matters
    most.

    The fix is a second, also-true fact — not a softer threshold. `matured`
    still means 7 days; the headline still means 7 days plus two distinct days.
    """

    def test_a_realistic_day_one_block_still_says_something(self, p):
        # Every card answered correctly, none mature: the normal day-1 shape.
        answer(p, S.BLOCK_SIZE, verdict="correct", stability=2.31)
        s = S.block_summary(p)
        assert s["matured"] == [], "fixture doesn't model day 1"
        assert s["produced"], \
            "day 1 closure screen is empty — the one screen that must not be"

    def test_produced_never_double_counts_a_matured_word(self, p):
        # A word can't be in both lists, or the screen shows it twice.
        answer(p, 2, stability=S.MATURE_STABILITY_DAYS + 1, lemma="andare")
        answer(p, 3, stability=2.0, lemma="parlare")
        s = S.block_summary(p)
        mats = {w["lemma"] for w in s["matured"]}
        prods = {w["lemma"] for w in s["produced"]}
        assert not (mats & prods), f"a word is in both lists: {mats & prods}"

    def test_a_wrong_answer_is_not_something_you_produced(self, p):
        answer(p, 5, verdict="wrong", stability=0.21)
        # rating is 3 in the helper, so force the failure rating explicitly.
        p.execute("UPDATE review SET rating = 1")
        p.commit()
        s = S.block_summary(p)
        assert s["produced"] == [], "a failed card counted as produced"

    def test_the_thresholds_did_not_move(self, p):
        # The whole point: this adds a fact, it does not lower a bar.
        assert S.MATURE_STABILITY_DAYS == 7.0
        answer(p, 1, stability=2.31, lemma="essere")
        assert S.block_summary(p)["matured"] == [], \
            "2.31 stability counted as matured — the 7-day line moved"
