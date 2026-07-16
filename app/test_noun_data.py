"""Assertions about noun gender/plural/POS in the REAL content.db.

Every case is a card that taught a falsehood. The bar is not "the row changed",
it's "he can no longer be taught the wrong thing", so the tests are written as
the ERROR he would have made -- *gli ossa rotti*, *la collega ... i colleghi* --
rather than as the value the fix happens to write.

Honours ITALIANO_DB so it can run against a scratch copy.

Run: app/.venv/bin/python -m pytest app/test_noun_data.py
"""

import os
import sqlite3
from pathlib import Path

import pytest

DB = Path(os.environ.get(
    "ITALIANO_DB", Path(__file__).parent.parent / "data" / "content.db"))
pytestmark = pytest.mark.skipif(not DB.exists(), reason="content.db not built")


@pytest.fixture(scope="module")
def db():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


def word(db, lemma):
    return db.execute(
        "SELECT lemma, pos, gender, plural, gloss, item_key FROM word WHERE lemma=?",
        (lemma,)).fetchone()


class TestWrongPlurals:
    """`teme` is *he fears*. It was on a card as the plural of `tema`."""

    def test_the_clobbered_etymologies_are_fixed(self, db):
        # kaikki emits one line per etymology and the indexer kept the LAST, so
        # these plurals came off a different word than the gloss teaches.
        for lemma, want in (("tema", "temi"), ("pianeta", "pianeti"),
                            ("barba", "barbe"), ("bacio", "baci")):
            r = word(db, lemma)
            assert r and r["plural"] == want, \
                f"{lemma}: plural={r['plural'] if r else None!r}, want {want!r}"

    def test_plurals_match_the_sense_in_the_gloss(self, db):
        # Not an etymology bug -- kaikki lists BOTH and the indexer takes the
        # first, ignoring the gloss. `i diti` and `le dita` are both real; only
        # one is "finger (on a hand)".
        for lemma, want in (("dito", "dita"), ("miglio", "miglia"),
                            ("braccio", "braccia")):
            r = word(db, lemma)
            assert r and r["plural"] == want, \
                f"{lemma} is glossed {r['gloss'] if r else '?'!r} -> plural must be {want!r}"

    def test_riso_was_left_alone(self, db):
        # The guard on over-correcting. The fresh index says `risa`, which is
        # the plural of riso = LAUGHTER. This deck teaches "rice" = i risi.
        r = word(db, "riso")
        assert r and r["plural"] == "risi", \
            f"riso is glossed {r['gloss']!r}; `risa` is the plural of the laughter sense"

    def test_nouns_in_a_pluralise_by_their_gender(self, db):
        # The rule that catches this whole class WITHOUT naming its members.
        # A noun in -a takes -i if masculine (il tema -> i temi) and -e if
        # feminine (la barba -> le barbe). All three shipped bugs break it:
        # tema->teme, pianeta->pianete, barba->barbi. It is a real rule, not a
        # tendency, which is why it can be asserted.
        #
        # (The first draft of this test asserted "no plural is also a verb
        # form". `teme` IS temere's 3sg -- but so is `lavori`, and `lavoro` ->
        # `lavori` is correct. It flagged 247 rows, all but 3 of them fine. A
        # test that fires on everything discriminates nothing.)
        EXCEPT = {
            # Latin neuter plurals: l'arma -> le armi, l'ala -> le ali. Feminine
            # with an -i plural, and genuinely so.
            "arma": "armi", "ala": "ali",
        }
        bad = []
        for r in db.execute(
                "SELECT lemma, gender, plural, gloss FROM word "
                "WHERE pos='noun' AND plural IS NOT NULL AND lemma LIKE '%a'"):
            if EXCEPT.get(r["lemma"]) == r["plural"]:
                continue
            g, p = (r["gender"] or ""), r["plural"]
            if "or feminine" in g:          # common gender shows both plurals
                continue
            if g.startswith("masculine") and not p.endswith("i"):
                bad.append(f"{r['lemma']}(m)->{p}, want -i")
            elif g == "feminine" and not p.endswith("e"):
                bad.append(f"{r['lemma']}(f)->{p}, want -e")
        assert bad == [], f"-a nouns pluralised against their gender: {bad}"


class TestCommonGender:
    """`la collega` + `i colleghi` is not a word. It was 6 cards."""

    NAMED = ["idiota", "collega", "artista", "giornalista", "pilota", "autista"]

    def test_not_asserted_feminine_with_a_masculine_plural(self, db):
        # The internal contradiction, stated as itself: a feminine noun cannot
        # have `colleghe` as its plural and be shown `colleghi`.
        bad = []
        for lemma in self.NAMED:
            r = word(db, lemma)
            assert r, f"{lemma} missing"
            if r["gender"] == "feminine":
                bad.append(f"{lemma}={r['gender']}/{r['plural']}")
        assert bad == [], \
            f"common-gender nouns still asserted feminine: {bad}"

    def test_the_card_teaches_both_articles(self, db):
        # He is going to Milan and will say `il mio collega` about a man. The
        # card has to admit that. `gender` is what reaches him -- drill.html
        # renders it verbatim -- so the honesty has to live in that string.
        for lemma in self.NAMED:
            r = word(db, lemma)
            assert "masculine" in r["gender"] and "feminine" in r["gender"], \
                f"{lemma}: gender={r['gender']!r} hides one of il/la {lemma}"

    def test_both_plurals_are_shown(self, db):
        for lemma, want in (("collega", "colleghi / colleghe"),
                            ("artista", "artisti / artiste")):
            r = word(db, lemma)
            assert r["plural"] == want, f"{lemma}: {r['plural']!r}, want {want!r}"

    def test_generalises_past_the_named_six(self, db):
        # The class is bigger than the report. If only the named 6 were fixed,
        # the fix was a note, not a rule.
        n = db.execute(
            "SELECT COUNT(*) c FROM word WHERE pos='noun' AND gender LIKE '%or feminine%'"
        ).fetchone()["c"]
        assert n >= 20, f"only {n} common-gender nouns marked; the 6 were special-cased"


class TestMasculineSingularFemininePlural:
    """`gli ossa rotti`. The form was right and the gender tag was thrown away."""

    NAMED = ["osso", "uovo", "ginocchio", "labbro", "paio", "braccio"]

    def test_the_plural_is_marked_feminine(self, db):
        for lemma in self.NAMED:
            r = word(db, lemma)
            assert r, f"{lemma} missing"
            assert "feminine" in (r["gender"] or ""), \
                f"le {r['plural']}: gender={r['gender']!r} -- he'd write 'gli {r['plural']} rotti'"

    def test_the_singular_is_still_masculine(self, db):
        # The opposite over-correction: `l'osso` IS masculine. Flipping the
        # column to plain "feminine" trades one wrong card for another.
        for lemma in self.NAMED:
            r = word(db, lemma)
            assert r["gender"].startswith("masculine"), \
                f"{lemma}: gender={r['gender']!r} -- l'{lemma} is masculine in the singular"

    def test_braccio_has_a_plural_at_all(self, db):
        r = word(db, "braccio")
        assert r["plural"] == "braccia", f"braccio plural={r['plural']!r}"

    def test_regular_masculine_plurals_are_untouched(self, db):
        # kaikki also lists archaic/Latin/other-word feminine plurals (le fila,
        # le mura, le membra, i pugna, le cervella). The rule must not have
        # swept those in: `muro` is glossed "wall" = i muri, plain masculine.
        for lemma in ("muro", "filo", "membro", "pugno", "cervello", "sacco", "dio"):
            r = word(db, lemma)
            if r:
                assert r["gender"] in (None, "masculine"), \
                    f"{lemma} is glossed {r['gloss']!r}: gender={r['gender']!r} over-corrected"


class TestVerifyGenderIsNotClobbered:
    """verify_gender.py judged gender against the GLOSS. It wins."""

    def test_sense_specific_genders_survive(self, db):
        # The fresh index says masculine for all three -- il metro (the unit),
        # il radio (the element), l'auto (a genre of drama). It is wrong and
        # this pass must not "correct" toward it.
        for lemma in ("auto", "metro", "radio"):
            r = word(db, lemma)
            assert r and r["gender"] == "feminine", \
                f"{lemma}: {r['gender'] if r else None!r} -- the index's gender is another sense"

    def test_no_plural_copied_from_a_sense_with_a_different_gender(self, db):
        # metro/radio have no plural in the deck and must stay that way: the
        # index's `metri` and `radi` are the plurals of the masculine words.
        for lemma in ("metro", "radio"):
            r = word(db, lemma)
            assert r["plural"] is None, \
                f"{lemma}: plural={r['plural']!r} was copied off the wrong sense"

    def test_deliberately_cleared_genders_stay_cleared(self, db):
        # verify_gender's "na" verdict: not a noun in this sense, so a gender
        # is noise. An empty `now` is a decision, not a gap -- reading it as a
        # gap is how `debole` ("weak") got handed a gender back.
        cleared = [r["lemma"] for r in db.execute(
            "SELECT lemma FROM gender_verify WHERE now IS NULL OR now=''")]
        assert cleared, "gender_verify has no cleared rows -- fixture is wrong"
        bad = [f"{r['lemma']}={r['gender']}" for r in db.execute(
            "SELECT lemma, gender FROM word WHERE gender IS NOT NULL AND lemma IN "
            f"({','.join('?' * len(cleared))})", cleared)]
        assert bad == [], f"verify_gender cleared these on purpose: {bad}"


class TestPos:
    """`madre` was an adjective. gender/plural come off the winning POS entry."""

    def test_obvious_nouns_are_nouns(self, db):
        for lemma in ("madre", "aereo", "minuto", "volto", "tipo", "medico",
                      "occhio", "gelato", "parco"):
            r = word(db, lemma)
            assert r and r["pos"] == "noun", \
                f"{lemma} is glossed {r['gloss'] if r else '?'!r} but pos={r['pos'] if r else None!r}"

    def test_refiled_nouns_gained_the_gender_they_were_missing(self, db):
        # The point of the re-file. merge.py reads gender off the winning entry
        # and adjective entries carry no gender tag, so `l'aereo` showed none --
        # and verify_gender never saw it either, because it only reads pos='noun'.
        for lemma in ("aereo", "minuto", "volto", "tipo", "medico", "occhio"):
            r = word(db, lemma)
            assert r["gender"], f"{lemma} re-filed as a noun but still has no gender"

    def test_item_key_matches_pos(self, db):
        # item_key is word:<lemma>:<pos> and is the join to progress.db. A
        # re-file that doesn't rewrite it splits the row from its own history.
        bad = [r["item_key"] for r in db.execute(
            "SELECT item_key, lemma, pos FROM word "
            "WHERE item_key != 'word:'||lemma||':'||pos")]
        assert bad == [], f"item_key out of sync with pos: {bad[:5]}"

    def test_no_sentence_was_orphaned_by_a_refile(self, db):
        # sentence.item_key joins to word.item_key. Re-keying the word without
        # its sentences detaches them silently -- and silent is the whole
        # problem with this dataset.
        n = db.execute("SELECT COUNT(*) c FROM sentence s "
                       "LEFT JOIN word w ON w.item_key = s.item_key "
                       "WHERE w.id IS NULL").fetchone()["c"]
        assert n == 0, f"{n} sentences orphaned"

    def test_adjectives_that_are_really_adjectives_stayed(self, db):
        # The over-correction guard: these have a noun reading in kaikki too,
        # but the gloss being taught is the adjective.
        for lemma in ("grande", "minore", "estraneo", "egoista"):
            r = word(db, lemma)
            if r:
                assert r["pos"] != "noun" or lemma == "grande", \
                    f"{lemma} is glossed {r['gloss']!r} -- that's the adjective"


class TestDurability:
    """A decision that a rebuild reverts is a note, not a fix."""

    def test_every_decision_is_recorded_for_replay(self, db):
        n = db.execute("SELECT COUNT(*) c FROM noun_adjudicated").fetchone()["c"]
        assert n > 50, f"noun_adjudicated has {n} rows; rebuilds will revert the fix"

    def test_the_table_agrees_with_the_word_table(self, db):
        # If they drift, apply_adjudications.py would silently undo the fix on
        # the next rebuild -- which is exactly how divorziare regressed.
        bad = [r["lemma"] for r in db.execute("""
            SELECT n.lemma FROM noun_adjudicated n JOIN word w ON w.lemma = n.lemma
            WHERE (n.gender IS NOT NULL AND w.gender IS NOT n.gender)
               OR (n.plural IS NOT NULL AND w.plural IS NOT n.plural)
               OR (n.pos    IS NOT NULL AND w.pos    IS NOT n.pos)""")]
        assert bad == [], f"noun_adjudicated disagrees with word: {bad[:5]}"
