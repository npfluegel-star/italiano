"""Verb-data defects found by audit: auxiliary choice, and holes in the paradigm.

Every test here failed before the fix it guards -- see the mutation notes in the
report. The DB tests read whatever ITAL_DB points at (default data/content.db)
and SKIP rather than fail when the repair has not been applied to it yet, so
this file never blocks a DB it hasn't been run against.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "pipeline" / "src"))

from compose import readings, resolve  # noqa: E402
from conjugation import PERSON, build_paradigm, mood_tense  # noqa: E402

DB = Path(os.environ.get("ITAL_DB")
          or Path(__file__).parent.parent / "data" / "content.db")


@pytest.fixture(scope="module")
def db():
    if not DB.exists():
        pytest.skip(f"no content db at {DB}")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def cell(db, lemma, mood, tense, person, num):
    r = db.execute(
        "SELECT form FROM verb_form_cond WHERE lemma=? AND mood=? AND tense=? "
        "AND person=? AND num=? AND condition IS NULL",
        (lemma, mood, tense, person, num)).fetchone()
    return r["form"] if r else None


def repaired(db):
    """Has repair_verb_data.py been run against this DB?"""
    return bool(db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                           "AND name='verb_form_backfill'").fetchone())


# --------------------------------------------------------------------------
# 1. AUXILIARY. readings() is pure, so these are unconditional.
# --------------------------------------------------------------------------

class TestAuxiliaryReadings:
    def test_servire_is_avere_not_essere(self):
        """`sono servito` means "I was useful". Milan says `ho servito`.

        avere carries BOTH transitivities, so it is the general reading and the
        untagged essere is the narrow one. Wiktionary's own raw_tags agree:
        avere 'in the meaning "to serve"', essere 'in the intransitive meanings
        "to be useful/necessary"'.
        """
        assert readings('{"avere": ["intransitive", "transitive"], "essere": []}') \
            == [("avere", None)]

    def test_servire_condition_is_not_in_the_prompt(self):
        """A reading spanning both transitivities narrows nothing.

        "servire (intransitive transitive)" is not an answerable card prompt,
        and a conditioned reading never reaches the plain verb_form table.
        """
        (_aux, cond), = readings(
            '{"avere": ["intransitive", "transitive"], "essere": []}')
        assert cond is None

    def test_morire_still_prefers_the_untagged_reading(self):
        """Same SHAPE as servire, opposite answer -- the rival is one narrow slice."""
        assert readings('{"essere": [], "avere": ["transitive"]}') == [("essere", None)]

    @pytest.mark.parametrize("lemma,aux_json,want", [
        ("tornare", '{"essere": ["intransitive"], "avere": ["transitive"]}',
         [("essere", "intransitive"), ("avere", "transitive")]),
        ("passare", '{"essere": ["intransitive"], "avere": ["transitive"]}',
         [("essere", "intransitive"), ("avere", "transitive")]),
        ("arrivare", '{"essere": [], "avere": ["transitive"]}', [("essere", None)]),
        ("vivere", '{"avere": [], "essere": ["traditional", "uncommon"]}',
         [("avere", None)]),
        ("prendere", '{"avere": [], "essere": ["also"]}', [("avere", None)]),
        ("potere", '{"avere": [], "essere": []}', []),
        ("volere", '{"avere": [], "essere": []}', []),
        ("dovere", '{"avere": [], "essere": []}', []),
        ("sapere", '{"avere": [], "essere": []}', []),
    ])
    def test_the_cases_that_were_already_right_stay_right(self, lemma, aux_json, want):
        assert readings(aux_json) == want, lemma

    def test_correre_surfaces_both_readings_with_labels(self):
        """`ho corso stamattina` is the everyday use; `sono corso` is motion-to-goal.

        `goal` is a real selecting condition and was being swallowed -- not in
        CONDITION, so it labelled nothing and correre collapsed to a bare,
        unconditional `sono corso`.
        """
        got = readings('{"essere": ["error-unknown-tag", "goal"], '
                       '"avere": ["error-unknown-tag", "transitive"]}')
        assert got == [("essere", "goal"), ("avere", "transitive")]

    def test_error_unknown_tag_never_disqualifies_a_reading(self):
        """It is a wiktextract PARSE FAILURE, not evidence about Italian.

        In RESTRICTIVE it silently deleted whole readings on the strength of a
        third-party parser bug.
        """
        # Sole tag: the reading must survive rather than vanish.
        assert readings('{"avere": ["error-unknown-tag"]}') == [("avere", None)]
        # And it must not turn a real condition into a disqualification.
        assert readings('{"essere": ["error-unknown-tag", "intransitive"]}') \
            == [("essere", "intransitive")]

    def test_volare_prefers_the_reading_wiktionary_calls_usual(self):
        """avere is tagged `usually`; essere only "in extended figurative senses"."""
        assert readings('{"avere": ["usually"], "essere": ["error-unknown-tag"]}') \
            == [("avere", None)]

    def test_fallire_is_deferred_as_genuinely_ambiguous(self):
        """Its own deck gloss is "to fail; to go bankrupt" -- two auxiliaries.

        `ho fallito` (an attempt) vs `sono fallito` (a business). The card cannot
        be answered, so it is not asked. Previously it answered `ho fallito` only
        because a parse error had disqualified essere.
        """
        assert readings('{"avere": [], "essere": ["error-unknown-tag"]}') == []


class TestAdjudicationWins:
    """apply_adjudications says it runs LAST, after compose -- so on that order a
    decision reached verb.aux and never reached verb_form_cond, the only table
    the drill reads. resolve() consults the table during composition instead."""

    def test_adjudicated_aux_overrides_kaikki(self):
        assert resolve("piacere", "both", '{"essere": [], "avere": []}',
                       {"piacere": "essere"}) == [("essere", None)]

    def test_governed_defers_to_context(self):
        assert resolve("potere", "both", '{"avere": ["transitive"]}',
                       {"potere": "governed"}) == []

    def test_unadjudicated_verbs_fall_through_to_readings(self):
        assert resolve("morire", "both", '{"essere": [], "avere": ["transitive"]}',
                       {}) == [("essere", None)]


# --------------------------------------------------------------------------
# 2. PARADIGM HOLES. build_paradigm() is pure too.
# --------------------------------------------------------------------------

class TestSyncreticPersons:
    def test_a_form_claiming_three_persons_fills_all_three(self):
        """che io faccia / che tu faccia / che lui faccia -- one entry, three cells.

        `next(t for t in ts if t in PERSON)` took ONE and left two holes. This is
        the same bug mood_tense() returns a LIST to avoid, on the person axis.
        """
        forms = [("faccia", ["first-person", "second-person", "third-person",
                             "singular", "subjunctive", "present", "form-of"])]
        par, _pp, _s = build_paradigm("fare", forms, {})
        for p in (1, 2, 3):
            assert par[("subjunctive", "present", p, "singular")] == "faccia"

    def test_person_assignment_is_deterministic(self):
        """`ts` is a set of STRINGS and Python randomises string hashes per
        process, so `next(...)` picked a person by hash seed: the holes MOVED
        between rebuilds."""
        tags = ["first-person", "second-person", "third-person", "singular",
                "subjunctive", "present", "form-of"]
        par, _pp, _s = build_paradigm("fare", [("faccia", tags)], {})
        assert sorted(k[2] for k in par) == [1, 2, 3]

    def test_a_specific_claim_beats_a_syncretic_one_regardless_of_frequency(self):
        """`sorprenda` is really the subjunctive but is tagged
        indicative-present-1st/2nd/3rd, and it is commoner in the corpus than
        the correct `sorprendo`. Frequency alone hands io the wrong word."""
        forms = [
            ("sorprendo", ["first-person", "singular", "indicative", "present",
                           "form-of"]),
            ("sorprenda", ["first-person", "second-person", "third-person",
                           "singular", "indicative", "present", "form-of"]),
        ]
        freq = {"sorprenda": 9999, "sorprendo": 1}
        par, _pp, _s = build_paradigm("sorprendere", forms, freq)
        assert par[("indicative", "present", 1, "singular")] == "sorprendo"

    def test_frequency_still_arbitrates_equally_specific_claims(self):
        """fare offers facciamo/faciamo/famo for one cell, none marked."""
        forms = [
            ("faciamo", ["first-person", "plural", "indicative", "present", "form-of"]),
            ("facciamo", ["first-person", "plural", "indicative", "present", "form-of"]),
        ]
        par, _pp, _s = build_paradigm("fare", forms, {"facciamo": 500, "faciamo": 2})
        assert par[("indicative", "present", 1, "plural")] == "facciamo"


class TestExcludedFormsAreDemotedNotDeleted:
    def test_a_standard_sibling_still_wins(self):
        """`vo` is a real 1sg of andare, tagged literary+regional. `vado` wins."""
        forms = [
            ("vado", ["first-person", "singular", "indicative", "present", "form-of"]),
            ("vo", ["first-person", "singular", "indicative", "present", "form-of",
                    "literary", "regional"]),
        ]
        par, _pp, _s = build_paradigm("andare", forms, {})
        assert par[("indicative", "present", 1, "singular")] == "vado"

    def test_an_excluded_form_fills_a_cell_that_would_be_empty(self):
        """`cerco` -- rank 67, said daily -- is the ONLY candidate for its cell and
        arrives tagged {Tuscany, obsolete}. Dropping it is not removing an
        archaism from the deck, it is removing the CELL from the deck."""
        forms = [("cerco", ["first-person", "singular", "indicative", "present",
                            "form-of", "obsolete"])]
        par, stats = build_paradigm("cercare", forms, {})[0], None
        assert par[("indicative", "present", 1, "singular")] == "cerco"

    def test_the_rescue_is_counted_not_silent(self):
        forms = [("cerco", ["first-person", "singular", "indicative", "present",
                            "form-of", "obsolete"])]
        _par, _pp, stats = build_paradigm("cercare", forms, {})
        assert stats["lastresort"] == 1


# --------------------------------------------------------------------------
# 3. THE REAL DATA. These are the ones that actually protect the drill.
# --------------------------------------------------------------------------

class TestComposedAuxiliariesInDb:
    def test_servire_does_not_teach_sono_servito(self, db):
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        got = cell(db, "servire", "indicative", "perfect", 1, "singular")
        assert got != "sono servito"
        assert got == "ho servito"

    def test_correre_offers_both_auxiliaries_with_conditions(self, db):
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        rows = db.execute(
            "SELECT condition, form FROM verb_form_cond WHERE lemma='correre' "
            "AND tense='perfect' AND person=1 AND num='singular'").fetchall()
        got = {r["condition"]: r["form"] for r in rows}
        assert got == {"goal": "sono corso", "transitive": "ho corso"}

    @pytest.mark.parametrize("lemma,want", [
        ("morire", "sono morto"),
        ("vivere", "ho vissuto"),
        ("andare", "sono andato"),
        ("parlare", "ho parlato"),
        ("piacere", "sono piaciuto"),
    ])
    def test_the_flagship_cases_are_unharmed(self, db, lemma, want):
        assert cell(db, lemma, "indicative", "perfect", 1, "singular") == want

    @pytest.mark.parametrize("lemma", ["potere", "volere", "dovere", "sapere"])
    def test_modals_still_need_context(self, db, lemma):
        r = db.execute("SELECT needs_context FROM verb WHERE lemma=?",
                       (lemma,)).fetchone()
        assert r["needs_context"] == 1

    def test_no_ranked_verb_composes_an_error_tag_into_a_condition(self, db):
        rows = db.execute(
            "SELECT DISTINCT condition FROM verb_form_cond "
            "WHERE condition LIKE '%error%'").fetchall()
        assert rows == []


class TestParadigmHolesInDb:
    """The named lemmas AND the class. A defect fixed for three lemmas and not
    generalised is this project's standing failure mode."""

    def test_sapere_has_sapete(self, db):
        """Rank 9. wiktextract filed `sapete` as a LEMMA -- full morphology, no
        form-of link, lemma only in raw_tags ("of sapere")."""
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        assert cell(db, "sapere", "indicative", "present", 2, "plural") == "sapete"

    def test_cercare_has_cerco(self, db):
        """Rank 67. It was in NO mood at all, so typing the right answer scored
        WRONG_WORD and reset the card."""
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        assert cell(db, "cercare", "indicative", "present", 1, "singular") == "cerco"

    def test_cerco_exists_somewhere_in_the_verb_forms(self, db):
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        n = db.execute("SELECT count(*) c FROM verb_form WHERE form='cerco'"
                       ).fetchone()["c"]
        assert n >= 1

    def test_parere_has_pare(self, db):
        """"mi pare" -- rank 169, and the 3sg is the only form he'll ever say."""
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        assert cell(db, "parere", "indicative", "present", 3, "singular") == "pare"

    def test_no_drilled_verb_is_holed_except_the_known_upstream_gaps(self, db):
        """The CLASS, not the three named lemmas -- and an honest residue.

        These lemmas are NOT fixable from kaikki: it has no verb-form entry for
        the missing cell at all, because the form collides with a noun/adjective
        and only the nominal reading was emitted --

            consigli  = "plural of consiglio"   (never 2sg of consigliare)
            salite    = "plural of salita"      (never 2pl of salire)
            lanci     = "plural of lancio"
            pubblica  = "feminine of pubblico"

        Deriving them would mean GENERATING forms, which this pipeline
        deliberately never does (REGULAR exists only to decide irregularity) --
        and the regular paradigm gets them wrong anyway: consigliare's stem +
        "i" is "consiglii", which is exactly why they are flagged irregular.

        Pinned as a closed set so a NEW hole fails this test instead of joining
        a tolerated percentage.
        """
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        known = {"salire", "consigliare", "sparire"}
        holed = {r["lemma"] for r in db.execute(
            "SELECT v.lemma FROM verb v LEFT JOIN verb_form f ON f.lemma=v.lemma "
            " AND f.mood='indicative' AND f.tense='present' "
            "WHERE v.rank IS NOT NULL AND v.irregular=1 AND v.rank <= 700 "
            "GROUP BY v.lemma HAVING count(f.form) < 6")}
        assert holed <= known, f"NEW hole in a drilled verb: {holed - known}"

    def test_the_named_defects_are_no_longer_holed(self, db):
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        holed = {r["lemma"] for r in db.execute(
            "SELECT v.lemma FROM verb v LEFT JOIN verb_form f ON f.lemma=v.lemma "
            " AND f.mood='indicative' AND f.tense='present' "
            "WHERE v.rank IS NOT NULL GROUP BY v.lemma HAVING count(f.form) < 6")}
        assert {"sapere", "cercare", "parere", "testimoniare"} & holed == set()

    def test_the_subjunctive_singular_is_not_hollow(self, db):
        """Syncretic across io/tu/lui in every Italian verb, and exactly ZERO
        ranked verbs had a complete present subjunctive before the fix."""
        if not repaired(db):
            pytest.skip("repair_verb_data.py not applied to this DB")
        n = db.execute(
            "SELECT count(*) c FROM (SELECT v.lemma FROM verb v "
            " JOIN verb_form f ON f.lemma=v.lemma AND f.mood='subjunctive' "
            "   AND f.tense='present' "
            " WHERE v.rank IS NOT NULL GROUP BY v.lemma HAVING count(*)=6)"
            ).fetchone()["c"]
        assert n > 500, f"only {n} ranked verbs have a complete present subjunctive"
