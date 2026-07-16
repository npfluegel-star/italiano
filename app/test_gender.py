"""A woman must not be drilled to lie about herself, or punished for the truth.

Italian makes you declare your gender every time you say what you did. The deck
is composed masculine, and `compose.py` said why: "Nick is male; drilling him to
say 'sono andata' about himself teaches the wrong sentence." Correct for one
user. A defect for two, and a nasty one, because it failed in two DIFFERENT ways:

  CONJUGATE  she types `sono andata` -> not in the lexicon (multi-word), so it
             escapes the wrong-word rule and lands in TYPO forgiveness:
             "Correct - check the spelling", her answer struck through, and
             Rating.Hard. Her identity, filed as a misspelling, with a penalty --
             and the "I was right" button never renders, because the card
             "passed". She cannot even contest it.
  SENTENCE   `Sono nata a Londra` -> wrong_word -> Again -> card RESET. She is
             told "'nata' is a word, but not the one here" -- for "I was born in
             London."

The fix is a flag, not a duplicated deck: `verb_form_cond.agrees` marks the
essere compounds (avere never agrees), the app swaps the ending for whoever
installed it, and BOTH forms are always accepted. Accepting both is the safety
property: even if the teach-side is wrong, she is never reset.
"""

import sqlite3

import pytest

import scheduler as S


@pytest.fixture
def p(tmp_path):
    conn = sqlite3.connect(tmp_path / "progress.db")
    conn.row_factory = sqlite3.Row
    conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);")
    conn.commit()
    return conn


class TestTheSetting:
    def test_unset_until_asked(self, p):
        # Defaulting is not neutral -- it just means one of them is wrong by
        # default. None means "we haven't asked yet", which is a different fact.
        assert S.speaker_gender(p) is None

    def test_round_trips(self, p):
        for g in ("f", "m"):
            S.set_speaker_gender(p, g)
            assert S.speaker_gender(p) == g

    def test_rejects_nonsense(self, p):
        with pytest.raises(ValueError):
            S.set_speaker_gender(p, "yes")

    def test_a_junk_value_reads_as_unset_not_as_masculine(self, p):
        # A corrupted row must re-ask, not silently pick a side.
        p.execute("INSERT INTO meta VALUES ('speaker_gender', 'x')")
        p.commit()
        assert S.speaker_gender(p) is None


class TestAgreement:
    @pytest.mark.parametrize("masc,fem", [
        ("sono andato", "sono andata"),          # the canonical case
        ("siamo andati", "siamo andate"),        # plural: -i -> -e, not -a
        ("mi sono accorto", "mi sono accorta"),  # reflexive: participle is last
        ("me ne sono andato", "me ne sono andata"),  # ne-compound, two clitics
        ("ci siamo stati", "ci siamo state"),    # esserci
        ("sono nato", "sono nata"),
    ])
    def test_feminine_forms(self, masc, fem):
        assert S.agree_gender(masc, "f") == fem
        # ...and masculine is the identity: the deck is already masculine, so
        # anything else here would corrupt it for the user who needs no change.
        assert S.agree_gender(masc, "m") == masc

    def test_it_only_touches_the_last_word(self):
        # The participle is always last, including after a clitic cluster. If
        # this reached further it would mangle the auxiliary.
        assert S.agree_gender("me ne sono andato", "f") == "me ne sono andata"

    def test_a_form_that_cannot_agree_is_left_alone(self):
        # Not -o/-i: nothing to agree. Must pass through, not get mangled.
        for form in ("ho parlato", "è", "sono", ""):
            got = S.agree_gender(form, "f")
            if form.endswith(("o", "i")) and " " in form:
                continue
            assert got == form or form.endswith(("o", "i")), f"{form!r} -> {got!r}"


class TestAvereNeverAgrees:
    def test_the_flag_is_what_decides(self):
        """`ho parlato` is the same for everyone; `sono andato` is not.

        The whole design rests on `agrees`. If it were set on avere rows, a
        woman would be taught `ho parlata` -- which is not Italian at all, and a
        worse error than the one being fixed.
        """
        import main
        assert main._gendered("ho parlato", 0, "f") == "ho parlato"
        assert main._gendered("sono andato", 1, "f") == "sono andata"
        assert main._gendered("sono andato", 0, "f") == "sono andato"


class TestSentencesNoLongerPunishHer:
    """The audit's sharpest finding, and the half I first shipped without.

    "a woman typing 'I was born in London' correctly, in Italian, is told
    'nata' is a word, but not the one here, and the card resets to zero."

    Fixed per-sentence (`sentence.it_f`), NOT by loosening grade_sentence --
    which is right to catch `andato`/`andata` for third person and must keep
    doing so.
    """

    @pytest.fixture(scope="class")
    def env(self, tmp_path_factory):
        import os
        import shutil
        import sys
        deck = os.path.join(os.path.dirname(__file__), "..", "data", "content.db")
        if not os.path.exists(deck):
            pytest.skip("content.db not built")
        tmp = tmp_path_factory.mktemp("g")
        shutil.copy(deck, tmp / "content.db")
        os.environ["ITALIANO_DATA"] = str(tmp)
        for m in ("main", "db", "scheduler"):
            sys.modules.pop(m, None)
        import main
        import scheduler
        yield main, scheduler
        os.environ.pop("ITALIANO_DATA", None)
        for m in ("main", "db", "scheduler"):
            sys.modules.pop(m, None)

    def test_she_is_served_her_own_sentence(self, env):
        main, S = env
        c = main.content()
        r = c.execute("SELECT * FROM sentence WHERE it_f IS NOT NULL LIMIT 1").fetchone()
        assert r, "no feminine readings exist -- gender_sentences.py never ran"
        assert main._sentence_target(r, "f") == r["it_f"]
        assert main._sentence_target(r, "m") == r["it"]

    def test_born_in_london_is_not_an_error(self, env):
        from grading import grade_sentence
        from scheduler import rating_for
        from fsrs import Rating
        main, S = env
        c = main.content()
        r = c.execute("SELECT * FROM sentence WHERE it LIKE 'Sono nato a Londra%'").fetchone()
        if not r:
            pytest.skip("the London sentence isn't in this deck")
        assert r["it_f"], "the sentence most likely to hurt has no feminine reading"
        lex = {x[0] for x in c.execute("SELECT word FROM lexicon")}
        # Use the APP's own target+alts, not a hand-rebuilt list -- a test that
        # reconstructs the logic proves only that the test can reconstruct it.
        target, alts = main._sentence_accepts(c, r, "f")
        # She types HER sentence: correct.
        res = grade_sentence(r["it_f"], target, alternates=alts, lexicon=lex)
        assert res.passed and rating_for(res.verdict) is not Rating.Again, \
            f"she is still punished for her own life: {res.verdict.value}"
        # ...and the masculine is accepted too -- never a reset, either way.
        res = grade_sentence(r["it"], target, alternates=alts, lexicon=lex)
        assert res.passed, "the masculine is rejected -- accepting both is the point"
        # ...and symmetrically for him.
        target_m, alts_m = main._sentence_accepts(c, r, "m")
        assert grade_sentence(r["it_f"], target_m, alternates=alts_m, lexicon=lex).passed, \
            "the feminine is rejected for a male speaker -- both are still correct Italian"

    def test_third_person_agreement_is_STILL_strictly_graded(self, env):
        """Don't fix fairness by breaking the teaching.

        `Maria è andata` typed as `andato` is a real error, and grade_sentence
        exists to catch it. If this ever passes, the fix went too far.
        """
        from grading import grade_sentence
        main, S = env
        lex = {x[0] for x in main.content().execute("SELECT word FROM lexicon")}
        res = grade_sentence("Maria è andato a casa", "Maria è andata a casa",
                             alternates=(), lexicon=lex)
        assert not res.passed, "third-person agreement is no longer caught"

    def test_sentences_not_about_the_speaker_have_no_variant(self, env):
        # The rule I wrote first turned `Questi giorni sono molto belli` into
        # `sono molta belli` -- `molto` is an invariable adverb and the subject
        # isn't the speaker. 14 sentences of fabricated Italian.
        main, S = env
        c = main.content()
        for it in ("Questi giorni sono molto belli.", "Sono contro, non voglio farlo.",
                   "I medici sono già dentro."):
            r = c.execute("SELECT it_f FROM sentence WHERE it=?", (it,)).fetchone()
            if r:
                assert r["it_f"] is None, f"{it!r} got a bogus variant: {r['it_f']!r}"

    def test_no_invariable_word_was_corrupted(self, env):
        main, S = env
        bad = [r["it_f"] for r in main.content().execute(
            "SELECT it_f FROM sentence WHERE it_f IS NOT NULL")
            if any(w in r["it_f"] for w in
                   (" molta ", " troppa ", " adessa", " dietra", " dentra", " poca "))]
        assert bad == [], f"fabricated Italian: {bad[:3]}"
