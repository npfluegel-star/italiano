"""Assertions against the REAL built content.db.

The unit tests use hand-made fixtures, so they prove the code is right about
data they invent. These prove the code is right about the data he'll actually
study -- which is a different claim, and the one that matters. Every case here
is a bug that actually shipped at some point today.

Skipped if content.db hasn't been built yet.
"""

import json
import re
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


def gloss(db, lemma):
    r = db.execute("SELECT gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
    return r["gloss"] if r else None


class TestDeckShape:
    def test_size(self, db):
        # 2500 frequency-ranked + however many of his own known words the
        # cutoff would otherwise have thrown away (gelateria is #14071 by
        # subtitle frequency; he still knows it and still needs it in Milan).
        n = db.execute("SELECT COUNT(*) c FROM word").fetchone()["c"]
        extra = db.execute(
            "SELECT COUNT(*) c FROM word WHERE source='duolingo'").fetchone()["c"]
        assert 2500 <= n <= 2500 + extra + 50, f"deck is {n} with {extra} rescued"

    def test_rescued_words_sort_last(self, db):
        # They're real words he owns, but they are NOT top-2500 frequency, so
        # they must not push ahead of words he'll actually hear more often.
        row = db.execute(
            "SELECT MIN(rank) m FROM word WHERE source='duolingo'").fetchone()
        if row["m"] is None:
            pytest.skip("no imported words")
        assert row["m"] > 2400

    def test_ranks_are_dense_and_ordered(self, db):
        rows = [r["rank"] for r in db.execute("SELECT rank FROM word ORDER BY rank")]
        assert rows == list(range(1, len(rows) + 1)), "re-rank after drops left holes"

    def test_lexicon_is_big(self, db):
        # The grader fails closed without this; a small lexicon silently
        # disables typo-vs-wrong-word discrimination.
        n = db.execute("SELECT COUNT(*) c FROM lexicon").fetchone()["c"]
        assert n > 500_000


class TestJunkStaysOut:
    """Each of these was, at some point today, a real card in the deck."""

    def test_no_letter_names_or_musical_notes(self, db):
        # `la` was rank 4 as "A (musical note and scale)"; `e` was rank 1 as
        # "The name of the Latin script letter E/e."
        for w in ["la", "mi", "si", "ti", "e", "di", "il", "un", "lo"]:
            assert gloss(db, w) is None, f"function word `{w}` leaked back in"

    def test_no_wiktionary_meta_text(self, db):
        # `avere` at rank 2 read "to have; See Category:Italian transitive verbs"
        bad = [r["lemma"] for r in db.execute(
            "SELECT lemma FROM word WHERE gloss LIKE '%Category:%' "
            "OR gloss LIKE 'See %' OR gloss LIKE 'Synonym%'")]
        assert bad == [], f"editorial meta-text in glosses: {bad}"

    def test_no_ghost_lemmas(self, db):
        # Rare verbs that stole a common noun's frequency.
        for w in ["amicarsi", "figliare", "ideare", "testare", "mondare", "orare"]:
            assert gloss(db, w) is None, f"ghost lemma `{w}` survived"

    def test_no_clitic_artifacts(self, db):
        for w in ["farlo", "dirmi", "saperlo", "smetterla", "farmi"]:
            assert gloss(db, w) is None, f"verb+clitic `{w}` is not a lemma"


class TestAccentFold:
    def test_accented_words_recovered_their_counts(self, db):
        # The corpus splits these ~50/50, halving their rank.
        for w, floor in [("perché", 800_000), ("più", 700_000), ("così", 600_000)]:
            r = db.execute("SELECT count, forms_json FROM word WHERE lemma=?", (w,)).fetchone()
            assert r, f"{w} missing from the deck entirely"
            assert r["count"] > floor, f"{w} count {r['count']} — fold didn't apply"
            forms = json.loads(r["forms_json"])
            assert len(forms) >= 2, f"{w} folded nothing: {forms}"

    def test_genuine_homographs_did_not_merge(self, db):
        # The catastrophe the ratio test exists to prevent: `e` (and) vs `è`
        # (is), `la` (the) vs `là` (there). If either side of a pair is in the
        # deck, it must NOT carry the other's folded forms.
        for a, b in [("e", "è"), ("da", "dà"), ("la", "là"), ("si", "sì")]:
            for w in (a, b):
                r = db.execute("SELECT forms_json FROM word WHERE lemma=?", (w,)).fetchone()
                if not r:
                    continue
                forms = set(json.loads(r["forms_json"]))
                other = b if w == a else a
                assert other not in forms, f"`{other}` folded into `{w}` — different words!"


class TestGlossesAreUsablePrompts:
    def test_core_verbs_read_like_translations(self, db):
        # These are the prompts he sees most. Each was broken at some point:
        # essere was "Used as a copula. to be", dovere was "to owe",
        # dire was "to utter (produce (speech or other sounds) with one's voice)".
        expect = {
            "essere": "to be", "avere": "to have", "fare": "to do",
            "dovere": "must", "dire": "to say",
        }
        for lemma, needle in expect.items():
            g = gloss(db, lemma)
            assert g, f"{lemma} missing"
            assert needle in g.lower(), f"{lemma} glossed {g!r} — expected {needle!r}"

    def test_rank_one_is_essere(self, db):
        r = db.execute("SELECT lemma FROM word WHERE rank=1").fetchone()
        assert r["lemma"] == "essere"


class TestVerbs:
    def test_core_paradigms_are_textbook(self, db):
        expect = {
            "essere": ["sono", "sei", "è", "siamo", "siete", "sono"],
            "avere": ["ho", "hai", "ha", "abbiamo", "avete", "hanno"],
            # `facciamo` not `faciamo` -- three variants claim this cell and
            # none are tagged dialectal.
            "fare": ["faccio", "fai", "fa", "facciamo", "fate", "fanno"],
            "andare": ["vado", "vai", "va", "andiamo", "andate", "vanno"],
            "potere": ["posso", "puoi", "può", "possiamo", "potete", "possono"],
        }
        for lemma, want in expect.items():
            rows = db.execute(
                "SELECT person, num, form FROM verb_form WHERE lemma=? AND mood='indicative' "
                "AND tense='present' ORDER BY CASE num WHEN 'singular' THEN 0 ELSE 1 END, person",
                (lemma,)).fetchall()
            got = [r["form"] for r in rows]
            assert got == want, f"{lemma}: {got} != {want}"

    def test_auxiliary_where_every_library_fails(self, db):
        # verbecc emits "ho tornato" and "ho piaciuto" from a hardcoded 15-verb
        # list. mlconjug3 emits no auxiliary at all.
        # `piacere` was 'both' from Wiktionary and verify_aux resolved it to
        # essere ("experiencer verb; mi è piaciuto") -- Wiktionary was being
        # loose, not describing a real ambiguity.
        cases = {"parlare": "avere", "andare": "essere", "tornare": "both",
                 "piacere": "essere", "passare": "both"}
        for lemma, want in cases.items():
            r = db.execute("SELECT aux FROM verb WHERE lemma=?", (lemma,)).fetchone()
            assert r, f"{lemma} has no verb row"
            assert r["aux"] == want, f"{lemma} aux={r['aux']}, expected {want}"

    def test_passato_prossimo_composed(self, db):
        # The payoff: aux + participle, with agreement only for essere.
        cases = {
            ("parlare", 1, "singular"): "ho parlato",
            ("parlare", 1, "plural"): "abbiamo parlato",   # avere never agrees
            ("andare", 1, "singular"): "sono andato",
            ("andare", 1, "plural"): "siamo andati",       # essere agrees
            ("essere", 1, "singular"): "sono stato",
            ("piacere", 3, "singular"): "è piaciuto",
            ("morire", 1, "singular"): "sono morto",
            ("vivere", 1, "singular"): "ho vissuto",       # essere is 'traditional, uncommon'
        }
        for (lemma, person, num), want in cases.items():
            r = db.execute(
                "SELECT form FROM verb_form_cond WHERE lemma=? AND tense='perfect' "
                "AND person=? AND num=? AND condition IS NULL", (lemma, person, num)).fetchone()
            assert r, f"{lemma} {person}{num[0]} perfect missing"
            assert r["form"] == want, f"{lemma}: {r['form']!r} != {want!r}"

    def test_transitivity_gives_two_answers_each_labelled(self, db):
        # "ho passato l'esame" vs "sono passato di là" -- the case the research
        # said no lemma-keyed list could get right. Both exist; the CONDITION is
        # what makes a card answerable.
        rows = {r["condition"]: r["form"] for r in db.execute(
            "SELECT condition, form FROM verb_form_cond WHERE lemma='passare' "
            "AND tense='perfect' AND person=1 AND num='singular'")}
        assert rows.get("intransitive") == "sono passato"
        assert rows.get("transitive") == "ho passato"

    def test_every_unlocked_tense_is_drillable(self, db):
        # The drill reads verb_form_cond ONLY. A tense living solely in
        # verb_form is invisible to it -- which is exactly how the presente
        # served zero conjugation cards while looking fine.
        for mood, tense in [("indicative", "present"), ("indicative", "perfect"),
                            ("conditional", "present"), ("indicative", "imperfect")]:
            n = db.execute(
                "SELECT COUNT(*) c FROM verb_form_cond f JOIN verb v ON v.lemma=f.lemma "
                "WHERE f.mood=? AND f.tense=? AND v.rank IS NOT NULL AND v.irregular=1",
                (mood, tense)).fetchone()["c"]
            assert n > 100, f"{mood}/{tense} has only {n} drillable forms"

    def test_transitivity_conditions_survive(self, db):
        # "ho passato l'esame" vs "sono passato di là" -- the case the research
        # said no lemma-keyed list could ever get right.
        r = db.execute("SELECT aux_json FROM verb WHERE lemma='passare'").fetchone()
        aux = json.loads(r["aux_json"])
        assert "intransitive" in aux["essere"]
        assert "transitive" in aux["avere"]

    def test_participles_present(self, db):
        for lemma, pp in [("andare", "andato"), ("fare", "fatto"),
                          ("dire", "detto"), ("piacere", "piaciuto")]:
            r = db.execute("SELECT participle FROM verb WHERE lemma=?", (lemma,)).fetchone()
            assert r and r["participle"] == pp, f"{lemma} participle wrong"

    def test_no_archaic_forms_drilled(self, db):
        # `vo` is a real 1sg of andare -- tagged literary+regional. Drilling it
        # teaches him to sound like a 19th-century novel.
        for bad in ["vo", "faciamo", "famo"]:
            r = db.execute("SELECT lemma FROM verb_form WHERE form=? AND mood='indicative' "
                           "AND tense='present'", (bad,)).fetchone()
            assert r is None, f"archaic/dialectal `{bad}` is drillable"


class TestAdjudicatedConflicts:
    """The 9 kaikki-vs-check disagreements, and what was decided.

    8 of 9 went to kaikki. That ratio IS the argument for surfacing conflicts
    rather than auto-applying: letting the check win would have broken four
    correct forms (riavere) to fix one real error (divorziare).
    """

    def test_divorziare_plural_is_fixed(self, db):
        # kaikki filed the 1st-person SINGULAR in the plural slot. divorziare is
        # a regular -are verb, so 1p can only be divorziamo.
        r = db.execute(
            "SELECT form FROM verb_form_cond WHERE lemma='divorziare' "
            "AND mood='indicative' AND tense='present' AND person=1 AND num='plural'"
        ).fetchone()
        assert r and r["form"] == "divorziamo"

    def test_riavere_keeps_its_h_less_forms(self, db):
        # riavere (to get back) drops the h: rio`, riai, ria`, rianno. The check
        # over-regularised from avere (ho/hai/ha) and wanted riho/rihai/riha --
        # auto-applying would have corrupted four correct cells to fix nothing.
        forms = {(r["person"], r["num"]): r["form"] for r in db.execute(
            "SELECT person, num, form FROM verb_form_cond WHERE lemma='riavere' "
            "AND mood='indicative' AND tense='present'")}
        for cell, want in [((1, "singular"), "riò"), ((2, "singular"), "riai"),
                           ((3, "singular"), "rià"), ((3, "plural"), "rianno")]:
            assert forms.get(cell) == want, f"riavere {cell} should be {want}"
            assert not forms.get(cell, "").startswith("rih"), "over-regularised from avere"

    def test_every_conflict_has_a_verdict(self, db):
        n = db.execute(
            "SELECT COUNT(*) c FROM verb_verify WHERE verdict='CONFLICT'").fetchone()["c"]
        assert n == 0, f"{n} conflicts still unadjudicated"


class TestPronominalVerbs:
    """The clitic is part of the verb, not decoration.

    kaikki lists the BARE stem's forms, so `accorgersi` arrived as "accorgo" --
    and `accorgere` does not exist as a standalone verb (0 hits in our own
    lexicon). 237 served cells drilled non-words.

    This was found for `esserci`, fixed for `esserci`, and never generalised to
    its nine siblings. That's the pattern the audit named.
    """

    CASES = {
        # reflexive: the clitic INFLECTS with the person
        ("accorgersi", 1, "singular"): "mi accorgo",
        ("accorgersi", 3, "singular"): "si accorge",
        ("accorgersi", 1, "plural"): "ci accorgiamo",
        ("pentirsi", 1, "singular"): "mi pento",
        # ne-compound
        ("andarsene", 1, "singular"): "me ne vado",
        ("andarsene", 3, "singular"): "se ne va",
        # ci-compound: invariant
        ("esserci", 1, "singular"): "ci sono",
        ("esserci", 3, "singular"): "c'è",
    }

    def test_present_carries_the_clitic(self, db):
        for (lemma, person, num), want in self.CASES.items():
            r = db.execute(
                "SELECT form FROM verb_form_cond WHERE lemma=? AND mood='indicative' "
                "AND tense='present' AND person=? AND num=?", (lemma, person, num)).fetchone()
            if not r:
                continue                 # kaikki has no present for some of these
            assert r["form"] == want, f"{lemma} {person}{num[0]}: {r['form']!r} != {want!r}"

    def test_perfect_takes_essere_and_agrees_with_the_clitic_in_front(self, db):
        # A pronominal verb always takes essere, the participle agrees, and the
        # clitic goes BEFORE the auxiliary. Welding it onto the participle is
        # how `esserci` became "sono statoci" -- a non-word whose agreement also
        # died ("siamo statoci", not "stati").
        cases = {
            ("accorgersi", 1, "singular"): "mi sono accorto",
            ("accorgersi", 1, "plural"): "ci siamo accorti",
            ("andarsene", 1, "singular"): "me ne sono andato",
            ("andarsene", 1, "plural"): "ce ne siamo andati",
            ("esserci", 1, "singular"): "ci sono stato",
            ("esserci", 1, "plural"): "ci siamo stati",
            ("mettersi", 3, "singular"): "si è messo",
        }
        for (lemma, person, num), want in cases.items():
            r = db.execute(
                "SELECT form FROM verb_form_cond WHERE lemma=? AND tense='perfect' "
                "AND person=? AND num=? AND condition IS NULL",
                (lemma, person, num)).fetchone()
            assert r, f"{lemma} {person}{num[0]} perfect missing"
            assert r["form"] == want, f"{lemma}: {r['form']!r} != {want!r}"

    def test_no_doubled_clitics(self, db):
        # kaikki is INCONSISTENT: `esserci` arrives WITH its clitic ("c'è"),
        # `accorgersi` without ("accorgo"), imperatives with an enclitic
        # ("divertiamoci"). Prefixing blindly gave "ci ci sono".
        bad = [r["form"] for r in db.execute(
            "SELECT form FROM verb_form_cond WHERE form LIKE 'ci ci %' "
            "OR form LIKE 'mi mi %' OR form LIKE 'si si %' OR form LIKE 'vi vi %' "
            "OR form LIKE 'ti ti %'")]
        assert bad == [], f"doubled clitics: {bad[:5]}"

    def test_no_bare_nonwords_drilled(self, db):
        # The tell: the bare stem isn't in the 588k lexicon, so the card's
        # answer isn't Italian.
        for lemma in ("accorgersi", "pentirsi"):
            r = db.execute(
                "SELECT form FROM verb_form_cond WHERE lemma=? AND mood='indicative' "
                "AND tense='present' AND person=1 AND num='singular'", (lemma,)).fetchone()
            if r:
                assert " " in r["form"] or "'" in r["form"], \
                    f"{lemma} still drills the bare stem {r['form']!r}"


class TestAuxiliaryEtymologyClobbering:
    """kaikki emits one line per ETYMOLOGY, so `aux_map[word] = ...` kept the LAST.

    `partire` has two: entry 1 "to depart" (essere) and entry 2 "to divide"
    (avere, and archaic). A plain assignment let entry 2 win, so rank 70 taught
    **"ho partito"** -- a sentence he'd have said in Milan.

    This is the SAME bug as `il fragola`, in a different table, found weeks
    apart. Both are "kaikki's (word, pos) is not unique and I assumed it was."
    49 verbs were affected, not one.
    """

    def test_partire_takes_essere(self, db):
        r = db.execute("SELECT aux FROM verb WHERE lemma='partire'").fetchone()
        assert r and r["aux"] == "essere", "the 'to divide' etymology won again"

    def test_partire_composes_with_essere_and_agrees(self, db):
        cases = {(1, "singular"): "sono partito", (1, "plural"): "siamo partiti"}
        for (person, num), want in cases.items():
            r = db.execute(
                "SELECT form FROM verb_form_cond WHERE lemma='partire' "
                "AND tense='perfect' AND person=? AND num=? AND condition IS NULL",
                (person, num)).fetchone()
            assert r and r["form"] == want, \
                f"partire {person}{num[0]}: {r and r['form']!r} != {want!r}"

    def test_no_deck_verb_contradicts_wiktionarys_primary_etymology(self, db):
        """The general case. Fixing `partire` alone is the pattern the audit named."""
        aux_json = (Path(__file__).parent.parent / "pipeline" / "build"
                    / "aux_wiktionary.json")
        if not aux_json.exists():
            pytest.skip("aux map not built")
        primary = json.loads(aux_json.read_text())
        bad = []
        for r in db.execute("SELECT lemma, rank, aux FROM verb WHERE rank IS NOT NULL"):
            want = primary.get(r["lemma"])
            # Only the unambiguous ones: a lemma Wiktionary gives exactly one
            # auxiliary must not be drilled with the other.
            if want and set(want) == {"essere"} and r["aux"] == "avere":
                bad.append(f"{r['lemma']}(#{r['rank']})")
        assert bad == [], f"drilling avere where Wiktionary says essere only: {bad[:8]}"


class TestParticiplesAreWholeWords:
    """I broke this myself, fixing something else.

    `esserci` composed to "sono statoci", so I wrote a clitic-stripper. It ran on
    EVERY participle -- and Italian participles end in the same letters as the
    clitics, so it ate them:

        ucciso -> "si"? -> ucci        uccidere is not pronominal
        girato -> "ti"? -> gira        girare is not pronominal

    Gated on pronominal_kind() now. The lesson isn't the regex, it's that a fix
    aimed at one lemma ran against all 2,524.
    """

    def test_known_victims_are_intact(self, db):
        for lemma, want in (("uccidere", "ucciso"), ("girare", "girato"),
                            ("riguardare", "riguardato"), ("esserci", "stato")):
            r = db.execute("SELECT participle FROM verb WHERE lemma=?",
                           (lemma,)).fetchone()
            assert r and r["participle"] == want, \
                f"{lemma}: {r and r['participle']!r} != {want!r}"

    def test_every_participle_is_masculine_singular(self, db):
        # compose.py's agree() turns a final -o into -i for the plural, so a
        # participle stored as -i/-a/-e silently defeats agreement.
        bad = [f"{r['lemma']}={r['participle']}" for r in db.execute(
            "SELECT lemma, participle FROM verb WHERE rank IS NOT NULL "
            "AND participle IS NOT NULL AND participle NOT LIKE '%o'")]
        assert bad == [], f"participles that can't agree: {bad[:8]}"

    # There is deliberately no "every participle is in the lexicon" test here.
    # I wrote one, and it was worthless: `ucci`, `gira` and `riguarda` are ALL
    # in the 588k lexicon (`gira` is "he/she turns"). The stripper's output is
    # real Italian -- just the wrong word -- which is the whole reason the bug
    # was invisible. A lexicon can't arbitrate a wrong-word bug, so the guard
    # has to be structural (the -o test above) and at the unit level
    # (test_conjugation.py). Reintroducing that test would only restore the
    # false assurance.


class TestNoCircularGlosses:
    """A card whose prompt names its own answer isn't a card.

        bella   "beautiful, pretty (feminine of bello)"

    All 21 were inflections of a lemma the deck ALREADY teaches, so each was
    also a duplicate -- and ungradeable against its own sibling, since `bella`
    and `bello` have different whole glosses and so were never grouped as
    alternates. Typing `bello` for the `bella` card was marked wrong.

    review_deck.py read glosses for SENSE quality and passed these, because
    "dead (past participle of morire)" IS a good dictionary gloss. It's a bad
    deck gloss, which is a structural property, so the check is structural.
    """

    CIRCULAR = re.compile(
        r"\b(?:past |present )?(?:participle|plural|singular|feminine|masculine)"
        r"\s+of\b", re.I)

    def test_no_gloss_names_its_own_answer(self, db):
        bad = [f"#{r['rank']} {r['lemma']}: {r['gloss']}" for r in db.execute(
            "SELECT rank, lemma, gloss FROM word")
            if self.CIRCULAR.search(r["gloss"])]
        assert bad == [], f"{len(bad)} circular glosses: {bad[:5]}"

    def test_the_known_21_are_gone_and_their_bases_remain(self, db):
        # Dropping the inflection must not drop the word it inflects -- that
        # would trade a duplicate card for a missing one.
        for inflection, base in (("morto", "morire"), ("bella", "bello"),
                                 ("mani", "mano"), ("scritto", "scrivere"),
                                 ("preso", "prendere"), ("dettagli", "dettaglio")):
            assert not db.execute("SELECT 1 FROM word WHERE lemma=?",
                                  (inflection,)).fetchone(), \
                f"{inflection} is back in the deck"
            assert db.execute("SELECT 1 FROM word WHERE lemma=?", (base,)).fetchone(), \
                f"{base} went missing with its inflection"

    def test_the_dropped_words_are_still_taught_somewhere(self, db):
        # The whole justification for dropping them: they were already covered.
        for participle, verb in (("morto", "morire"), ("scritto", "scrivere"),
                                 ("preso", "prendere"), ("ucciso", "uccidere")):
            r = db.execute("SELECT participle FROM verb WHERE lemma=?",
                           (verb,)).fetchone()
            assert r and r["participle"] == participle, \
                f"dropped {participle} and {verb} doesn't teach it either"
        r = db.execute("SELECT plural FROM word WHERE lemma='mano'").fetchone()
        assert r and r["plural"] == "mani", "dropped `mani` and mano lost its plural"

    def test_verbs_have_no_plural(self, db):
        # kaikki files the stress-marked noi-form (`siàmo`) as a verb's plural.
        # It isn't a plural and `siàmo` isn't a spelling of anything.
        bad = [f"{r['lemma']}={r['plural']}" for r in db.execute(
            "SELECT lemma, plural FROM word WHERE pos='verb' AND plural IS NOT NULL")]
        assert bad == [], f"verbs carrying a 'plural': {bad[:5]}"

    def test_no_deck_word_carries_a_stress_mark(self, db):
        # Wiktionary marks stress (`èssere`, `abbiàmo`); Italian spelling does
        # not. A stress mark mid-word means a Wiktionary artifact leaked into
        # something he'd be graded against.
        bad = [f"{r['lemma']}={r['plural']}" for r in db.execute(
            "SELECT lemma, plural FROM word WHERE plural IS NOT NULL")
            if re.search(r"[àèéìòóù].", r["plural"])]
        assert bad == [], f"stress-marked plurals: {bad[:5]}"


class TestAlternates:
    """The table existed and was empty, so correct answers were marked wrong."""

    def test_populated(self, db):
        n = db.execute("SELECT COUNT(*) c FROM alternate").fetchone()["c"]
        assert n > 20, "alternate is empty — gloss collisions punish correct answers"

    def test_qui_and_qua_accept_each_other(self, db):
        # The grader told him *"'qua' is a word, but not this one"* -- confidently
        # asserting a falsehood about the very skill being trained.
        for a, b in (("qui", "qua"), ("qua", "qui")):
            r = db.execute("SELECT id FROM word WHERE lemma=?", (a,)).fetchone()
            assert r, f"{a} not in the deck"
            alts = [x[0] for x in db.execute(
                "SELECT text FROM alternate WHERE word_id=?", (r["id"],))]
            assert b in alts, f"{a} does not accept {b}"

    def test_the_over_grouping_this_guards_against_is_still_blocked(self, db):
        """Same intent as the old whole-prompt rule, mechanism the design now has.

        This used to assert that linked words share a word of their gloss. That
        was a proxy for the old build_alternates, which keyed on the WHOLE gloss
        -- and it under-grouped catastrophically: 54 rows for 2,524 words, so 94%
        of real collisions went uncovered and a correct synonym was marked
        WRONG_WORD -> Rating.Again. Typing `proprio` for "really" RESET the card.

        The rule can't be tightened into correctness, because it's wrong in both
        directions on this data: it rejects `ora`/`adesso`, `certo`/`sicuro`,
        `posto`/`luogo` -- 224 of 901 links, nearly all correct -- while a shared
        gloss word is exactly what makes `mettere`("to set")/`stabilire`("to set")
        look interchangeable when they aren't.

        So the invariant is stated directly: the pairs that must NOT be linked.
        `mettere`/`stabilire` is the case the old test was written for, and the
        adjudicator rejects it while still linking mettere<->porre.
        """
        NEVER = [
            ("mettere", "stabilire", "share 'to set', not interchangeable"),
            ("stabilire", "mettere", "the reverse direction"),
            ("meglio", "migliore", "both 'better' -- adverb vs adjective"),
            ("razza", "gara", "English pun: 'race'"),
            ("essere", "stare", "the classic distinction the whole deck teaches"),
            ("solo", "unico", "'ho solo tre euro', never 'ho unico tre euro'"),
        ]
        for a, b, why in NEVER:
            row = db.execute("SELECT id FROM word WHERE lemma=?", (a,)).fetchone()
            if row is None:
                continue
            alts = [x[0] for x in db.execute(
                "SELECT text FROM alternate WHERE word_id=?", (row["id"],))]
            assert b not in alts, f"{a} wrongly accepts {b} -- {why}"

    def test_coverage_is_not_trivially_small(self, db):
        # The failure this whole subsystem exists to prevent is a correct answer
        # resetting a card. 54 rows across 2,524 words was not coverage, it was
        # a handful of hand-picked pairs.
        n = db.execute("SELECT COUNT(*) c FROM alternate").fetchone()["c"]
        covered = db.execute(
            "SELECT COUNT(DISTINCT word_id) c FROM alternate").fetchone()["c"]
        assert n > 500, f"only {n} alternates -- collisions are going uncovered again"
        assert covered > 300, f"only {covered} words have any alternate"


class TestGender:
    """Gender is shown on the card and is unrecoverable once mislearned."""

    def test_known_wrong_ones_are_fixed(self, db):
        # kaikki emits one line per etymology; the indexer kept the LAST, so
        # `fragola` the fruit was clobbered by a colour sense and served as
        # masculine.
        for lemma, want in [("fragola", "feminine"), ("banana", "feminine"),
                            ("barba", "feminine"), ("fiamma", "feminine"),
                            ("auto", "feminine"), ("pianeta", "masculine"),
                            ("tema", "masculine"), ("moto", "feminine")]:
            r = db.execute("SELECT gender FROM word WHERE lemma=?", (lemma,)).fetchone()
            assert r, f"{lemma} missing"
            assert r["gender"] == want, f"la/il {lemma}: got {r['gender']}, want {want}"

    def test_sense_specific_genders_survived(self, db):
        # "Take the first etymology" would have BROKEN these: metro's first
        # entry is `il metro` (the unit) but the gloss taught is "subway" = la
        # metro. Gender must match the SENSE, not the data order.
        for lemma, want in [("metro", "feminine"), ("radio", "feminine")]:
            r = db.execute("SELECT gender FROM word WHERE lemma=?", (lemma,)).fetchone()
            assert r and r["gender"] == want, f"{lemma}: {r['gender'] if r else None}"


class TestNoDuplicateForms:
    def test_verb_form_cond_has_no_duplicates(self, db):
        # UNIQUE(...condition) does NOT dedupe when condition IS NULL: SQLite
        # treats every NULL as distinct, so INSERT OR IGNORE silently doubled
        # the table on every compose.py run -- 325,727 duplicate groups, no
        # error, no constraint violation. The unique index is on
        # COALESCE(condition,'') for exactly this reason.
        d = db.execute("""
            SELECT COUNT(*) c FROM (
              SELECT lemma, mood, tense, person, num, COALESCE(condition,'') k
              FROM verb_form_cond
              GROUP BY lemma, mood, tense, person, num, k HAVING COUNT(*) > 1)
        """).fetchone()["c"]
        assert d == 0, f"{d} duplicated form groups"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


class TestNoAlternateTeachesAnError:
    """An alternate that accepts wrong Italian is worse than no alternate.

    It doesn't merely fail to teach — it REWARDS the error, on the exact card
    that exists to teach against it. Both of these were LLM-generated by
    sentences.py and caught by an adversarial content audit, not by any rule:

      convincere qualcuno **a** fare  — never `di` (#1211)
      `ci` is redundant/ungrammatical with an explicit `a dire` (#172)

    These are pinned by exact string because a full rebuild regenerates the
    sentence alternates from scratch and would reintroduce them. The test is the
    only thing standing between a rebuild and the error coming back.

    Honest scope: the alternates are LLM-generated and were SAMPLED, not
    exhaustively verified. These two are the ones that were found. There is no
    claim here that no others exist.
    """

    NEVER = [
        "Devi convincere tuo padre di venire.",
        "Non ci sono riuscito a dire di no.",
    ]

    def test_known_ungrammatical_alternates_are_gone(self, db):
        for text in self.NEVER:
            n = db.execute("SELECT COUNT(*) c FROM sentence_alt WHERE text=?",
                           (text,)).fetchone()["c"]
            assert n == 0, f"an alternate rewards a grammatical error: {text!r}"

    def test_the_correct_answers_still_stand(self, db):
        # Don't fix the alternate by breaking the card.
        for sid, want in ((172, "Non sono riuscito a dire di no."),
                          (1211, "Devi convincere tuo padre a venire.")):
            r = db.execute("SELECT it FROM sentence WHERE id=?", (sid,)).fetchone()
            assert r and r["it"] == want, f"sentence {sid} changed: {r and r['it']!r}"


class TestHandAdjudicatedDefects:
    """Found by reading the Italian, not by a rule — so they must be pinned.

    Nothing here is derivable: a rebuild regenerates the deck from kaikki and the
    LLM passes and brings every one of them back. pipeline/src/fix_content_debt.py
    re-applies them; these prove it ran.
    """

    def test_pos_matches_the_gloss_the_deck_teaches(self, db):
        # merge.py picks POS by gloss count, ties broken on Wiktionary's section
        # order — so a word whose deck gloss is a verb can land as a noun.
        # `piacere` is RANK 56: high traffic, filed as a noun, glossed "to like".
        for lemma, pos in (("piacere", "verb"), ("grande", "adj"),
                           ("militare", "noun"), ("avvenire", "verb")):
            r = db.execute("SELECT pos FROM word WHERE lemma=?", (lemma,)).fetchone()
            assert r and r["pos"] == pos, \
                f"{lemma} is filed {r and r['pos']!r}, but the deck teaches a {pos}"

    def test_ghiacciare_is_a_verb_not_a_noun(self, db):
        # Was glossed "ice (frozen water)" — that's `ghiaccio`, its own card at
        # rank 1409. The card asked for a noun and expected a verb.
        g = gloss(db, "ghiacciare")
        assert g and g.startswith("to "), f"ghiacciare glossed {g!r}"

    def test_non_lemma_cards_are_gone(self, db):
        # imperative+clitic forms, not lemmas. (esserci/andarsene/farcela/
        # metterci ARE real pronominal lemmas and must stay.)
        for w in ("vattene", "credimi"):
            assert gloss(db, w) is None, f"{w} is not a lemma"
        for w in ("esserci", "andarsene"):
            r = db.execute("SELECT 1 FROM verb WHERE lemma=?", (w,)).fetchone()
            assert r, f"{w} is a real pronominal lemma and was dropped"

    def test_the_sentence_that_reads_as_obscene_is_gone(self, db):
        # "La scopo io, tu non la scopi mai." means "I'll sweep it". But
        # `scopare` is glossed "to fuck (vulgar); literally to sweep", and out of
        # context `La scopo io` reads to any Italian as "I'll fuck her."
        r = db.execute("SELECT it FROM sentence WHERE id=1072").fetchone()
        assert r is None, f"#1072 is back: {r['it']!r}"
        # #1071 has an explicit object and is fine — don't over-correct.
        r = db.execute("SELECT it FROM sentence WHERE id=1071").fetchone()
        assert r and "scopare la casa" in r["it"], "the innocent one was dropped too"

    def test_colpito_does_not_accept_battuto(self, db):
        # gloss is "hit, shot, struck"; `battuto` is beaten/defeated, never shot.
        r = db.execute("SELECT id FROM word WHERE lemma='colpito'").fetchone()
        if r is None:
            pytest.skip("colpito not in the deck")
        alts = [x[0] for x in db.execute(
            "SELECT text FROM alternate WHERE word_id=?", (r["id"],))]
        assert "battuto" not in alts, "colpito accepts battuto — teaches a false equivalence"


class TestTheAcceptSetIsWideEnough:
    """Being marked wrong when you're right is the fastest way back to Duolingo.

    Two audits measured it: ~1 sentence card in 3-4 rejected an answer that is
    correct Italian, and grade_sentence is exact-match, so a rejection is
    Rating.Again — the card RESETS. Causes: English "you" carries no register or
    number (Italian has tu/Lei/voi), dropped possessives, bisogna-vs-dobbiamo,
    unprompted emphatic pronouns.

    Fixed by ENUMERATING what's correct (pipeline/src/widen_alternates.py),
    never by loosening the grader — see TestTheGraderStillHasTeeth below, which
    is the other half of this claim and matters more.
    """

    def test_coverage_is_real(self, db):
        n = db.execute("SELECT COUNT(*) c FROM sentence_alt").fetchone()["c"]
        cov = db.execute(
            "SELECT COUNT(DISTINCT sentence_id) c FROM sentence_alt").fetchone()["c"]
        tot = db.execute("SELECT COUNT(*) c FROM sentence").fetchone()["c"]
        assert n > 3000, f"only {n} alternates — the widen pass hasn't run"
        assert cov > tot * 0.95, f"only {cov}/{tot} sentences have any alternate"

    def test_the_named_rejections_are_gone(self, db):
        """Each of these was a real, hand-found rejection of correct Italian."""
        from grading import grade_sentence
        lex = {r[0] for r in db.execute("SELECT word FROM lexicon")}
        cases = [
            ("Could you give me a hand?", "Mi puoi dare una mano?"),
            ("When are you coming back?", "Quando torni?"),
            ("What time do you open tomorrow?", "A che ora apri domani?"),
            ("We need to leave early, not late.", "Dobbiamo partire presto, non tardi."),
            ("I left my phone in the car.", "Ho lasciato il mio telefono in macchina."),
        ]
        for en, typed in cases:
            r = db.execute("SELECT id, it FROM sentence WHERE en=?", (en,)).fetchone()
            if not r:
                continue
            alts = [x[0] for x in db.execute(
                "SELECT text FROM sentence_alt WHERE sentence_id=?", (r["id"],))]
            g = grade_sentence(typed, r["it"], alternates=alts, lexicon=lex)
            assert g.passed, f"{en!r}: {typed!r} is still rejected ({g.verdict.value})"


class TestTheGraderStillHasTeeth:
    """The other half, and the one that would be easy to lose.

    Widening the accept-set is only safe if the grader still catches real errors.
    An app that accepts everything teaches nothing, and would be a worse trade
    than the rejections it fixed.
    """

    def test_the_core_claim_survives(self, db):
        from grading import grade
        lex = {r[0] for r in db.execute("SELECT word FROM lexicon")}
        for typed, target in (("cosa", "casa"), ("nonna", "nonno"), ("anno", "ano")):
            g = grade(typed, target, alternates=[], lexicon=lex)
            assert not g.passed, f"{typed}/{target} is no longer caught"

    def test_third_person_agreement_survives(self, db):
        from grading import grade_sentence
        lex = {r[0] for r in db.execute("SELECT word FROM lexicon")}
        g = grade_sentence("Maria è andato a casa", "Maria è andata a casa",
                           alternates=(), lexicon=lex)
        assert not g.passed, "agreement is no longer caught"

    def test_a_wrong_answer_on_a_widened_sentence_still_fails(self, db):
        """The direct risk of 4,000 accepted answers: accepting a wrong one."""
        import random
        from grading import grade_sentence
        lex = {r[0] for r in db.execute("SELECT word FROM lexicon")}
        rows = db.execute(
            "SELECT s.id, s.it FROM sentence s JOIN sentence_alt a ON a.sentence_id=s.id "
            "GROUP BY s.id HAVING COUNT(*) >= 3").fetchall()
        random.seed(9)
        wrongly_accepted = []
        for r in random.sample(rows, min(40, len(rows))):
            words = r["it"].split()
            if len(words) < 3:
                continue
            alts = [x[0] for x in db.execute(
                "SELECT text FROM sentence_alt WHERE sentence_id=?", (r["id"],))]
            g = grade_sentence(" ".join(words[:-1] + ["formaggio."]), r["it"],
                               alternates=alts, lexicon=lex)
            if g.passed:
                wrongly_accepted.append(r["it"])
        assert not wrongly_accepted, \
            f"the accept-set swallowed a wrong answer: {wrongly_accepted[:3]}"
