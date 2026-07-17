"""The last two decisions before day 1.

1. NO DAILY NEW-WORD CAP. Words used to get their own 50/day ceiling (a fix for
   an earlier bug where conjugation/sentence cards ate a shared budget). Nick then
   removed the cap entirely: it must NEVER stop him practising -- if he wants to
   keep going he keeps going, and a heavier review load is the accepted cost. New
   words now flow continuously, paused only at the block edge he chooses to take.
   What survives from the old fix is the interleave RATIO: conjugation cells still
   ride ~1-per-4-words and don't run away (the bug was 370 conj cards in a day).

2. ONE PATTERN CARRIER PER REGULAR CLASS. The drill filtered `irregular = 1`, so
   `parlare`(#31), `credere`(#29) and `dormire`(#253) were never drilled: 48 days
   without once producing `parlo/parli/parla`. Duolingo drills it relentlessly.
"""

import sqlite3
from pathlib import Path

import pytest

DB = Path(__file__).parent.parent / "data" / "content.db"
pytestmark = pytest.mark.skipif(not DB.exists(), reason="content.db not built")


@pytest.fixture(scope="module")
def db():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


class TestWordBudget:
    """Drive the REAL API for a whole day. Unit tests cannot see this bug.

    When `new_introduced` started counting words only, the interleave
    (`introduced % 4 == 3`) stopped advancing the moment a conjugation cell was
    served -- so the branch stayed true and fired forever: 370 conjugation cards
    and 3 words in one day, from a one-line change that every unit test passed.
    Only replaying a real day through /api/next showed it.
    """

    @pytest.fixture(scope="class")
    def day(self, tmp_path_factory):
        import os
        import shutil
        import sys
        tmp = tmp_path_factory.mktemp("data")
        shutil.copy(DB, tmp / "content.db")
        os.environ["ITALIANO_DATA"] = str(tmp)
        for m in ("main", "db", "scheduler"):
            sys.modules.pop(m, None)
        import main
        import scheduler
        from fastapi.testclient import TestClient

        # /api/next asks the speaker-gender question before it teaches anything;
        # an unanswered fixture never reaches a card. Covered in test_gender.py.
        scheduler.set_speaker_gender(main.progress(), "m")
        c = TestClient(main.app)
        kinds = {"produce_word": 0, "conjugate": 0, "produce_sentence": 0}
        hit_done = False
        # 400 calls -- well past where the old 50/day cap would have said "done".
        for _ in range(400):
            r = c.get("/api/next").json()
            k = r.get("kind")
            if k == "done":
                hit_done = True
                break
            if k == "block_done":
                c.post("/api/block/next")
                continue
            if k == "learn":
                c.post("/api/onramp",
                       json={"item_key": r["item_key"], "correct": True})
                continue
            if k == "paradigm":
                # The verb's table, shown once before its cells are drilled.
                c.post("/api/paradigm", json={"key": r["key"]})
                continue
            if r.get("card_type") in kinds:
                kinds[r["card_type"]] += 1
            c.post("/api/answer", json={"card_id": r["card_id"], "answer": "zzz",
                                        "used_hint": False, "duration_ms": 5000})
        kinds["hit_done"] = hit_done
        yield kinds
        os.environ.pop("ITALIANO_DATA", None)
        for m in ("main", "db", "scheduler"):
            sys.modules.pop(m, None)

    def test_no_daily_cap_never_stops_him(self, day):
        # The decision: practice must never hit a daily wall. Over 400 calls he
        # blows well past the old 50-word ceiling and is never handed "done".
        assert not day["hit_done"], "the app stopped him -- a daily cap is back"
        assert day["produce_word"] > 50, \
            f"only {day['produce_word']} words in 400 calls -- intake is capped again"

    def test_conjugation_rides_the_budget_without_eating_it(self, day):
        # ~1 per 4 words, uncapped. The interleave-runaway bug produced 370 in a
        # day; this pins that conj tracks the ratio and never eats the words.
        w, cj = day["produce_word"], day["conjugate"]
        assert cj < w, f"{cj} conj vs {w} words -- conjugation is eating the stream"
        assert w // 6 <= cj <= w // 3, \
            f"{cj} conj against {w} words is off the ~1-per-4 ratio (interleave stuck)"

    def test_sentences_do_not_appear_before_anything_has_matured(self, day):
        # SENTENCE_UNLOCK_STABILITY is 14 days: structurally impossible on day 1.
        # If these appear now, the gate is broken.
        assert day["produce_sentence"] == 0


class TestPatternCarriers:
    def test_each_regular_class_has_exactly_one_carrier(self, db):
        rows = db.execute(
            "SELECT conj_class, COUNT(*) c FROM verb WHERE pattern_carrier=1 "
            "GROUP BY conj_class").fetchall()
        got = {r["conj_class"]: r["c"] for r in rows}
        assert got == {"are": 1, "ere": 1, "ire": 1}, \
            f"a conjugation class he never practises: {got}"

    def test_the_canonical_models_are_the_carriers(self, db):
        for lemma in ("parlare", "credere", "dormire"):
            r = db.execute("SELECT pattern_carrier, rank, irregular FROM verb "
                           "WHERE lemma=?", (lemma,)).fetchone()
            assert r and r["pattern_carrier"] == 1, f"{lemma} is not drillable"
            assert r["irregular"] == 0, f"{lemma} is flagged irregular -- not a pattern"
            assert r["rank"] is not None, f"{lemma} is not in the deck"

    def test_a_carrier_has_a_complete_present(self, db):
        # A holed carrier teaches the hole to every verb in its class.
        for lemma in ("parlare", "credere", "dormire"):
            n = db.execute(
                "SELECT COUNT(DISTINCT person || num) c FROM verb_form_cond "
                "WHERE lemma=? AND mood='indicative' AND tense='present'",
                (lemma,)).fetchone()["c"]
            assert n == 6, f"{lemma} present indicative has {n}/6 cells"

    def test_parlare_conjugates_correctly(self, db):
        # The single most common pattern in Italian. If this is wrong, the whole
        # -are class (326 deck verbs) is wrong.
        want = {(1, "singular"): "parlo", (2, "singular"): "parli",
                (3, "singular"): "parla", (1, "plural"): "parliamo",
                (2, "plural"): "parlate", (3, "plural"): "parlano"}
        got = {(r["person"], r["num"]): r["form"] for r in db.execute(
            "SELECT person, num, form FROM verb_form_cond WHERE lemma='parlare' "
            "AND mood='indicative' AND tense='present'")}
        assert got == want, f"the -are pattern is wrong: {got}"

    def test_the_drill_query_actually_serves_them(self, db):
        """The bug was in the QUERY, not the data. Pin the query.

        `_new_conjugation` filtered `v.irregular = 1` while its own docstring
        claimed "one representative per class carries the pattern". The data can
        be perfect and he still never sees `parlo` if this filter is wrong.
        """
        n = db.execute("""
            SELECT COUNT(DISTINCT f.lemma) c
            FROM verb_form_cond f
            JOIN verb v ON v.lemma = f.lemma
            JOIN word w ON w.lemma = f.lemma
            WHERE f.mood='indicative' AND f.tense='present'
              AND v.rank IS NOT NULL AND (v.irregular=1 OR v.pattern_carrier=1)
              AND f.lemma IN ('parlare','credere','dormire')
        """).fetchone()["c"]
        assert n == 3, f"the drill query serves only {n}/3 carriers"

    def test_we_did_not_start_drilling_every_regular_verb(self, db):
        # The other failure mode: 466 regulars x 6 cells x 5 tenses is ~14,000
        # cards, dwarfing the 2,524-word deck. That IS the wasted review.
        n = db.execute("SELECT COUNT(*) c FROM verb WHERE rank IS NOT NULL "
                       "AND (irregular=1 OR pattern_carrier=1)").fetchone()["c"]
        assert n < 230, f"{n} verbs are drillable -- the regular classes leaked in"

    def test_the_isc_subclass_is_still_handled_separately(self, db):
        # finire -> finisco is a distinct pattern; it's flagged irregular and
        # drilled on its own. Marking carriers must not disturb that.
        r = db.execute("SELECT irregular, pattern_carrier FROM verb "
                       "WHERE lemma='finire'").fetchone()
        assert r["irregular"] == 1, "the -isc- class lost its own drill"
        assert r["pattern_carrier"] == 0
