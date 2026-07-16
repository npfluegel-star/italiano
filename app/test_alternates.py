"""Assertions about `alternate` coverage against the REAL built content.db.

The bug these exist to prevent is not "he gets marked wrong". It is worse and
quieter: the grader accepts ONLY [target] + alternates, so a correct synonym is
graded WRONG/WRONG_WORD, and `scheduler.rating_for` maps both to `Rating.Again`
-- which RESETS the FSRS card. He types a right answer and the app deletes his
progress on it. `alternate` had 54 rows for 2524 words, so this fired constantly.

So these tests drive the REAL grader over the REAL data, and go one step further
and assert the SCHEDULER consequence, because "passed" is not the point -- "his
card survives" is the point.

Points at data/content.db by default; override with ITALIANO_DB to test a
scratch copy:

    ITALIANO_DB=/tmp/ital-work/alt.db .venv/bin/python -m pytest test_alternates.py
"""

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from grading import Verdict, grade
from scheduler import Rating, rating_for

sys.path.insert(0, str(Path(__file__).parent.parent / "pipeline" / "src"))
import build_alternates as BA  # noqa: E402

DB = Path(os.environ.get("ITALIANO_DB", Path(__file__).parent.parent / "data" / "content.db"))
pytestmark = pytest.mark.skipif(not DB.exists(), reason="content.db not built")

TOP = 200


@pytest.fixture(scope="module")
def db():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


@pytest.fixture(scope="module")
def lexicon(db):
    return {r[0] for r in db.execute("SELECT word FROM lexicon")}


def word(db, lemma):
    r = db.execute("SELECT id, lemma, gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
    assert r is not None, f"{lemma} not in deck"
    return r


def alts(db, lemma):
    w = word(db, lemma)
    return [r[0] for r in db.execute(
        "SELECT text FROM alternate WHERE word_id=?", (w["id"],))]


def typed(db, lexicon, target_lemma, answer):
    """Grade `answer` on the card whose PROMPT is target_lemma's gloss."""
    return grade(answer, target_lemma, alternates=alts(db, target_lemma), lexicon=lexicon)


class TestNamedCollisions:
    """The exact cases from the audit. Each one was WRONG + card-reset before."""

    @pytest.mark.parametrize("target,answer", [
        ("davvero", "proprio"),      # prompt "really, in fact"
        ("davvero", "veramente"),
        ("davvero", "realmente"),
        ("veramente", "davvero"),
        ("ora", "adesso"),           # prompt "now; hour"
        ("adesso", "ora"),           # prompt "now"
        ("niente", "nulla"),         # prompt "nothing"
        ("nulla", "niente"),
        ("succedere", "capitare"),   # prompt "to happen, to occur"
        ("succedere", "accadere"),
        ("solo", "soltanto"),        # prompt "only, just; alone"
        ("solo", "solamente"),
        ("soltanto", "solo"),        # the audit flagged this gap specifically
        ("stare", "restare"),
        ("stare", "rimanere"),
        ("nemmeno", "neanche"),      # prompt "not even"
        ("neanche", "nemmeno"),
    ])
    def test_synonym_is_accepted(self, db, lexicon, target, answer):
        r = typed(db, lexicon, target, answer)
        assert r.passed, (
            f'prompt "{word(db, target)["gloss"]}" (target {target}): '
            f"typed {answer!r} -> {r.verdict.value}, expected accept. "
            f"alternates={alts(db, target)}"
        )

    @pytest.mark.parametrize("target,answer", [
        ("davvero", "proprio"),
        ("ora", "adesso"),
        ("niente", "nulla"),
        ("stare", "rimanere"),
    ])
    def test_synonym_does_not_reset_the_card(self, db, lexicon, target, answer):
        """The actual harm. `passed` is incidental; not-Again is the point."""
        r = typed(db, lexicon, target, answer)
        assert rating_for(r.verdict) is not Rating.Again, (
            f"typing {answer!r} for {target} resets the FSRS card"
        )


class TestNonSynonymsStayRejected:
    """The fix must not degenerate into 'accept any word that shares a gloss'.

    These share an English gloss but are NOT interchangeable, and crediting them
    would teach a real Italian error -- the exact thing the whole-gloss rule was
    protecting against. They are the reason this pipeline adjudicates candidates
    instead of trusting the shared sense.
    """

    @pytest.mark.parametrize("target,answer,why", [
        ("meglio", "migliore", "adverb vs adjective"),
        ("migliore", "meglio", "adjective vs adverb"),
        ("solo", "unico", "only/just vs sole/single"),
        ("razza", "gara", "race: ethnicity vs competition"),
        ("mano", "consegnare", "hand: noun vs hand over"),
        ("mettere", "stabilire", "set: place vs establish"),
    ])
    def test_not_accepted(self, db, lexicon, target, answer, why):
        r = typed(db, lexicon, target, answer)
        assert not r.passed, (
            f"{answer!r} accepted for {target} ({why}) -- teaches a real error"
        )


class TestCoverage:
    def test_alternates_are_bidirectional(self, db):
        """If B answers A's prompt it does not follow that A answers B's, but a
        one-sided link caused by a BUILD bug (only inserting for one member of a
        group) would show up as a lopsided total. Assert instead that every
        alternate text is a real deck lemma -- a typo'd insert is silent."""
        lemmas = {r[0] for r in db.execute("SELECT lemma FROM word")}
        bad = [(r["word_id"], r["text"]) for r in
               db.execute("SELECT word_id, text FROM alternate")
               if r["text"] not in lemmas]
        assert not bad, f"alternates that are not deck lemmas: {bad[:10]}"

    def test_no_alternate_equals_its_own_target(self, db):
        dupes = db.execute(
            "SELECT w.lemma FROM alternate a JOIN word w ON w.id=a.word_id "
            "WHERE a.text = w.lemma").fetchall()
        assert not dupes, f"self-referential alternates: {[d[0] for d in dupes]}"

    def test_no_uncovered_collision_in_top_200(self, db):
        """THE regression test for this bug.

        Every candidate collision touching a top-200 word must have been
        adjudicated, and every direction that was ACCEPTED must be present in
        the db. An unadjudicated collision is the 94%-uncovered state we started
        in; an accepted-but-absent one means the build dropped a verdict.
        """
        rows = db.execute("SELECT id, lemma, pos, gloss, rank FROM word").fetchall()
        byid = {r["id"]: r for r in rows}
        pairs = BA.candidate_pairs(rows)
        cache = BA.load_cache()

        have = {}
        for r in db.execute("SELECT word_id, text FROM alternate"):
            have.setdefault(r["word_id"], set()).add(r["text"])

        unadjudicated, missing = [], []
        for (ia, ib) in pairs:
            a, b = byid[ia], byid[ib]
            if a["rank"] > TOP and b["rank"] > TOP:
                continue
            v = cache.get(BA.cache_key(a, b))
            if v is None:
                unadjudicated.append(f'{a["lemma"]}/{b["lemma"]}')
                continue
            if v["b_for_a"] and b["lemma"] not in have.get(ia, ()):
                missing.append(f'{b["lemma"]} missing from {a["lemma"]}')
            if v["a_for_b"] and a["lemma"] not in have.get(ib, ()):
                missing.append(f'{a["lemma"]} missing from {b["lemma"]}')

        assert not unadjudicated, (
            f"{len(unadjudicated)} top-{TOP} collisions never adjudicated "
            f"(run pipeline/src/build_alternates.py): {unadjudicated[:10]}")
        assert not missing, (
            f"{len(missing)} adjudicated-accepted alternates absent from db: "
            f"{missing[:10]}")

    def test_coverage_is_not_trivially_small(self, db):
        """Guards against a silent regression to the old whole-gloss rule, which
        produced 54 rows for 2524 words (94% of collisions uncovered)."""
        n = db.execute("SELECT COUNT(*) c FROM alternate").fetchone()["c"]
        words = db.execute(
            "SELECT COUNT(DISTINCT word_id) c FROM alternate").fetchone()["c"]
        assert n > 800, f"only {n} alternates -- did build_alternates regress?"
        assert words > 500, f"only {words} words have alternates"
