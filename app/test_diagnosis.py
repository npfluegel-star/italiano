"""Frozen eval for the deterministic error-diagnosis module.

Modelled on test_grading.py: these cases encode real morphological decisions,
not coverage-for-coverage's-sake. Labels come from content.db morphology plus
judgement -- never from an LLM.

The important half is the ORDERING TRAP: finite person/tense pairs that share a
stem and differ only in a final vowel (parli/parlo, mangi/mangio, dormi/dormo)
MUST classify as person/tense, NEVER as agreement. Genuine participle agreement
(andato/andata) must classify as agreement. If the finite check were removed --
or ordered after the agreement heuristic -- the trap cases would silently flip
to agreement. The TestMutations class breaks each rule and proves the relevant
assertion fails, so the guards are demonstrably load-bearing.

This project's failure mode is SILENT bugs, so the honest limits of the
deterministic approach are asserted too (see TestOtherAndLimits): where lookup
alone genuinely cannot name the error, we return `other`, and that is exactly
where an async LLM residual would be needed.
"""

import pytest

import db
import diagnose
from diagnose import diagnose_sentence, diagnose_token


@pytest.fixture(scope="module")
def conn():
    c = db.connect_content()
    yield c
    c.close()


# ---------------------------------------------------------------------------
# TOKEN-LEVEL FROZEN SET  (got, want, expected_class)
# ---------------------------------------------------------------------------

AUXILIARY = [
    ("ho", "sono", "auxiliary"),        # avere -> essere (1sg)
    ("sono", "ho", "auxiliary"),        # essere -> avere (1sg)
    ("ha", "è", "auxiliary"),           # avere -> essere (3sg)
    ("è", "ha", "auxiliary"),           # essere -> avere (3sg)
    ("hai", "sei", "auxiliary"),        # 2sg
    ("sei", "hai", "auxiliary"),        # 2sg
    ("hanno", "sono", "auxiliary"),     # 3pl avere -> essere
    ("abbiamo", "siamo", "auxiliary"),  # 1pl
    ("siamo", "abbiamo", "auxiliary"),  # 1pl
    ("avete", "siete", "auxiliary"),    # 2pl
]

# Genuine participle agreement: participles are NOT in verb_form, so these fall
# through the finite check to the vowel-ending agreement rule.
AGREEMENT = [
    ("andato", "andata", "agreement"),   # m -> f sg
    ("andata", "andato", "agreement"),   # f -> m sg
    ("andati", "andate", "agreement"),   # m -> f pl  (andate IS a finite cell,
                                         #  but the GOT token andati is not)
    ("andato", "andati", "agreement"),   # sg -> pl
    ("stato", "stata", "agreement"),
    ("stata", "stato", "agreement"),
    ("stati", "state", "agreement"),     # state IS a finite cell; got stati isn't
    ("venuto", "venuta", "agreement"),
    ("nato", "nata", "agreement"),
    ("arrivato", "arrivata", "agreement"),
]

# THE ORDERING TRAP: finite cells sharing a stem, differing by a final vowel.
# These look exactly like agreement pairs but are person/tense errors.
PERSON = [
    ("parli", "parlo", "person"),      # 2sg -> 1sg present  (TRAP)
    ("parlo", "parli", "person"),      # 1sg -> 2sg          (TRAP)
    ("mangi", "mangio", "person"),     # 2sg -> 1sg          (TRAP)
    ("dormi", "dormo", "person"),      # 2sg -> 1sg          (TRAP)
    ("vedi", "vedo", "person"),        # 2sg -> 1sg          (TRAP)
    ("capisci", "capisco", "person"),  # 2sg -> 1sg          (TRAP)
    ("bevi", "bevo", "person"),        # 2sg -> 1sg          (TRAP)
    ("fai", "fa", "person"),           # 2sg -> 3sg fare
    ("hai", "ha", "person"),           # both avere: NOT auxiliary, a person error
    ("sei", "è", "person"),            # both essere: NOT auxiliary, a person error
]

TENSE = [
    ("parlo", "parlavo", "tense"),     # present -> imperfect, 1sg (TRAP-ish)
    ("parlavo", "parlo", "tense"),     # imperfect -> present, 1sg
    ("mangio", "mangiavo", "tense"),
    ("dormo", "dormivo", "tense"),
    ("vedo", "vedevo", "tense"),
    ("bevo", "bevevo", "tense"),
]

# Real Italian words, just the wrong one (the casa/cosa family).
LEXEME = [
    ("casa", "cosa", "lexeme"),
    ("cosa", "casa", "lexeme"),
    ("cane", "gatto", "lexeme"),
    ("caro", "cane", "lexeme"),        # prefix differs -> not agreement
    ("mangiato", "partito", "lexeme"), # two participles, different lemmas
    ("vino", "pane", "lexeme"),
    ("libro", "tavolo", "lexeme"),
    ("rosso", "verde", "lexeme"),      # length differs -> not agreement
    ("bianco", "nero", "lexeme"),
    ("porta", "cosa", "lexeme"),
]

# Object-pronoun (clitic) swap on an attached infinitive: same verb, different
# pronoun, differing by more than a final vowel.
CLITIC = [
    ("farlo", "farne", "clitic"),      # lo -> ne
    ("farlo", "farmi", "clitic"),      # lo -> mi
    ("farli", "farmi", "clitic"),      # li -> mi
    ("dirlo", "dirmi", "clitic"),      # lo -> mi
    ("dirlo", "dirci", "clitic"),      # lo -> ci
    ("vederlo", "vederne", "clitic"),  # lo -> ne
    ("farci", "farne", "clitic"),      # ci -> ne
]

FROZEN_TOKENS = AUXILIARY + AGREEMENT + PERSON + TENSE + LEXEME + CLITIC


@pytest.mark.parametrize("got,want,expected", FROZEN_TOKENS)
def test_frozen_token_classification(got, want, expected, conn):
    d = diagnose_token(got, want, conn)
    assert d is not None, f"{got}->{want} classified as None"
    assert d[0] == expected, f"{got}->{want}: got {d[0]!r}, want {expected!r} ({d[1]})"


class TestOrderingTrapExplicit:
    """The whole reason the prototype hit 8/8: finite BEFORE agreement.

    Each of these pairs would be grabbed by the vowel-ending agreement heuristic
    (same prefix, final vowel differs) if it ran first. They must be person/tense.
    """

    @pytest.mark.parametrize("got,want", [
        ("parli", "parlo"), ("mangi", "mangio"), ("dormi", "dormo"),
        ("vedi", "vedo"), ("bevi", "bevo"),
    ])
    def test_finite_person_never_agreement(self, got, want, conn):
        cls = diagnose_token(got, want, conn)[0]
        assert cls == "person", f"{got}->{want} must be person, not {cls}"
        assert cls != "agreement"

    def test_finite_tense_never_agreement(self, conn):
        assert diagnose_token("parlo", "parlavo", conn)[0] == "tense"

    def test_real_agreement_still_agreement(self, conn):
        # The contrast: a real participle pair, same shape, IS agreement.
        assert diagnose_token("andato", "andata", conn)[0] == "agreement"


class TestCorrect:
    """got == want -> None (nothing to diagnose)."""

    @pytest.mark.parametrize("tok", ["casa", "ho", "andato", "parlo", "farlo"])
    def test_identical_token_is_none(self, tok, conn):
        assert diagnose_token(tok, tok, conn) is None


class TestOtherAndLimits:
    """Honesty about where the deterministic approach cannot classify.

    These document exactly the residual an async LLM would have to cover.
    """

    def test_nonword_is_other(self, conn):
        # A string in no table: lookup can name nothing. Honest `other`.
        d = diagnose_token("xqzzt", "casa", conn)
        assert d[0] == "other"

    def test_second_nonword_is_other(self, conn):
        assert diagnose_token("blarg", "vino", conn)[0] == "other"

    def test_standalone_clitic_swap_reads_as_lexeme_NOT_clitic(self, conn):
        # LIMITATION: a bare (unattached) object-pronoun swap lo->gli has no
        # infinitive stem to key on, so _split_enclitic returns None and the
        # deterministic module can only see two different real words. It reports
        # `lexeme`, not `clitic`. Naming this as a pronoun error needs an LLM.
        assert diagnose_token("lo", "gli", conn)[0] == "lexeme"

    def test_adverb_pair_misreads_as_agreement(self, conn):
        # LIMITATION: qua/qui (here/here) are two adverbs that happen to share a
        # prefix and differ by a final vowel, so the agreement heuristic claims
        # them. Deterministic morphology cannot tell this from real gender
        # agreement -- an accepted, documented false-agreement.
        assert diagnose_token("qua", "qui", conn)[0] == "agreement"

    def test_farlo_farla_is_agreement_not_clitic(self, conn):
        # A pure final-vowel clitic difference (object gender) is deliberately
        # LEFT to the agreement rule, not called `clitic`. Conservative by
        # design: we only name `clitic` on a genuine pronoun (consonant) change.
        assert diagnose_token("farlo", "farla", conn)[0] == "agreement"


# ---------------------------------------------------------------------------
# WHOLE-SENTENCE FROZEN CASES
# ---------------------------------------------------------------------------


class TestSentenceCorrect:
    def test_exact_match_empty(self, conn):
        assert diagnose_sentence("sono andato a casa", "sono andato a casa", conn) == []

    def test_accent_and_case_only_empty(self, conn):
        # normalize() lowercases and strips punctuation; a case/punct-only diff
        # tokenizes identically -> no diagnoses.
        assert diagnose_sentence("Sono Andato a casa.", "sono andato a casa", conn) == []


class TestSentenceSingleError:
    def test_single_agreement(self, conn):
        r = diagnose_sentence("sono andato a casa", "sono andata a casa", conn)
        assert len(r) == 1
        assert r[0]["token_pos"] == 1
        assert r[0]["cls"] == "agreement"
        assert r[0]["got"] == "andato" and r[0]["want"] == "andata"

    def test_single_auxiliary(self, conn):
        r = diagnose_sentence("ho andato a scuola", "sono andato a scuola", conn)
        assert len(r) == 1
        assert r[0]["token_pos"] == 0 and r[0]["cls"] == "auxiliary"

    def test_single_person(self, conn):
        r = diagnose_sentence("parli italiano", "parlo italiano", conn)
        assert len(r) == 1
        assert r[0]["cls"] == "person"

    def test_single_tense(self, conn):
        r = diagnose_sentence("dormo bene", "dormivo bene", conn)
        assert len(r) == 1
        assert r[0]["cls"] == "tense"

    def test_single_lexeme(self, conn):
        r = diagnose_sentence("bevo vino", "bevo pane", conn)
        assert len(r) == 1
        assert r[0]["token_pos"] == 1 and r[0]["cls"] == "lexeme"


class TestSentenceMultiError:
    """The point of not short-circuiting: N errors -> N diagnoses."""

    def test_three_errors_three_diagnoses(self, conn):
        # ho/sono (aux) + mangi/mangio (person) + casa/cosa (lexeme)
        r = diagnose_sentence("ho mangi casa", "sono mangio cosa", conn)
        assert len(r) == 3
        classes = [d["cls"] for d in r]
        assert classes == ["auxiliary", "person", "lexeme"]
        assert [d["token_pos"] for d in r] == [0, 1, 2]

    def test_two_errors_aux_and_agreement(self, conn):
        r = diagnose_sentence("ho andata", "sono andato", conn)
        assert len(r) == 2
        assert [d["cls"] for d in r] == ["auxiliary", "agreement"]

    def test_two_errors_aux_and_person(self, conn):
        r = diagnose_sentence("ho parlo bene", "sono parli bene", conn)
        assert len(r) == 2
        assert [d["cls"] for d in r] == ["auxiliary", "person"]


class TestSentenceWordCount:
    def test_word_count_mismatch(self, conn):
        r = diagnose_sentence("vado casa", "vado a casa", conn)
        assert len(r) == 1
        assert r[0]["cls"] == "word_count"
        assert r[0]["detail"] == "2 words, expected 3"

    def test_word_count_longer(self, conn):
        r = diagnose_sentence("vado a casa oggi", "vado a casa", conn)
        assert len(r) == 1 and r[0]["cls"] == "word_count"


class TestSentenceClitic:
    def test_clitic_attachment_reorder(self, conn):
        # "lo devo fare" vs "devo farlo": same tokens, clitic attaches + moves.
        r = diagnose_sentence("lo devo fare", "devo farlo", conn)
        assert len(r) == 1
        assert r[0]["cls"] == "clitic"

    def test_clitic_attachment_reorder_2(self, conn):
        r = diagnose_sentence("lo voglio vedere", "voglio vederlo", conn)
        assert len(r) == 1 and r[0]["cls"] == "clitic"

    def test_non_clitic_reorder_is_not_clitic(self, conn):
        # LIMITATION: a pure content-word reorder (no clitic involved) is not a
        # clitic error. Positional alignment can only see two mismatched tokens
        # and reports them as lexeme -- it cannot see that it was a reorder.
        r = diagnose_sentence("casa mia", "mia casa", conn)
        assert all(d["cls"] != "clitic" for d in r)


# ---------------------------------------------------------------------------
# MUTATION TESTS -- break each rule, prove the relevant frozen assertion fails.
# ---------------------------------------------------------------------------


class TestMutations:
    """Each test mutates one guard and asserts the classification CHANGES,
    proving the guard in diagnose.py is load-bearing (not decorative).

    Reported in the final summary; run with the rest of the suite.
    """

    def test_removing_finite_index_breaks_the_ordering_trap(self, conn, monkeypatch):
        # MUTATION: empty the verb_form index -> the finite tense/person check
        # can never fire, so the agreement heuristic (which runs later) grabs the
        # trap pairs. parli/parlo would then MISCLASSIFY as agreement.
        assert diagnose_token("parli", "parlo", conn)[0] == "person"  # baseline
        monkeypatch.setattr(diagnose, "FORMS", {})
        mutated = diagnose_token("parli", "parlo", conn)[0]
        assert mutated == "agreement", (
            "expected the trap to flip to agreement once the finite index is "
            f"gone, got {mutated!r}"
        )
        assert mutated != "person", "the person label survived a broken guard"

    def test_swapping_aux_sets_breaks_auxiliary(self, conn, monkeypatch):
        # MUTATION: empty both auxiliary sets -> ho/sono can no longer be seen as
        # cross-family aux forms. It falls through to lexeme.
        assert diagnose_token("ho", "sono", conn)[0] == "auxiliary"  # baseline
        monkeypatch.setattr(diagnose, "ESSERE", set())
        monkeypatch.setattr(diagnose, "AVERE", set())
        mutated = diagnose_token("ho", "sono", conn)[0]
        assert mutated != "auxiliary", (
            f"auxiliary label survived emptying the aux sets, got {mutated!r}"
        )

    def test_removing_agreement_endings_breaks_agreement(self, conn, monkeypatch):
        # MUTATION: empty PART_ENDINGS -> the vowel-ending heuristic can't fire,
        # so andato/andata (real words, in the lexicon) falls to lexeme.
        assert diagnose_token("andato", "andata", conn)[0] == "agreement"  # baseline
        monkeypatch.setattr(diagnose, "PART_ENDINGS", ())
        mutated = diagnose_token("andato", "andata", conn)[0]
        assert mutated != "agreement", (
            f"agreement label survived emptying PART_ENDINGS, got {mutated!r}"
        )

    def test_removing_clitics_breaks_clitic(self, conn, monkeypatch):
        # MUTATION: empty the clitic list -> farlo/farne can't be split, so the
        # token-level clitic rule can't fire (both fall to lexeme/other).
        assert diagnose_token("farlo", "farne", conn)[0] == "clitic"  # baseline
        monkeypatch.setattr(diagnose, "_CLITICS", [])
        mutated = diagnose_token("farlo", "farne", conn)[0]
        assert mutated != "clitic", (
            f"clitic label survived emptying the clitic list, got {mutated!r}"
        )

    def test_sentence_clitic_needs_the_clitic_list(self, conn, monkeypatch):
        # MUTATION: empty the clitic list AND the set -> the sentence-level clitic
        # reorder detector can't recognise the attachment, so "lo devo fare" vs
        # "devo farlo" degrades to a word_count mismatch (3 vs 2 words).
        assert diagnose_sentence("lo devo fare", "devo farlo", conn)[0]["cls"] == "clitic"
        monkeypatch.setattr(diagnose, "_CLITICS", [])
        monkeypatch.setattr(diagnose, "_CLITIC_SET", set())
        mutated = diagnose_sentence("lo devo fare", "devo farlo", conn)
        assert mutated[0]["cls"] != "clitic", (
            f"sentence clitic survived emptying the clitic list, got {mutated!r}"
        )


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


class TestParticipleHomographsAreAgreementNotPerson:
    """The FATAL the audit found: the most common past participles (visto, detto,
    dato, capito, preso) are HOMOGRAPHS of an obscure verb's finite cell
    (vistare, dettare, datare, capitare, presare), so the finite tense/person
    rule grabbed a real gender/number slip and called it 'person' -- which
    remediation discards. Measured 19.5% of the deck's participles before the
    fix. The PARTICIPLES guard (rule 1b) routes them to agreement.
    """

    HOMOGRAPHS = ["visto", "detto", "dato", "capito", "preso", "fatto", "messo"]

    def test_homograph_participles_classify_as_agreement(self, conn):
        for p in self.HOMOGRAPHS:
            got = p[:-1] + "a"   # masculine -> feminine flip = agreement error
            d = diagnose_token(got, p, conn)
            assert d and d[0] == "agreement", \
                f"{got}/{p} should be agreement, got {d[0] if d else None}"

    def test_non_participle_conjugation_pairs_still_person(self, conn):
        # The guard must be tight: parlo/parli are NOT participles, so they must
        # still be a person error, not agreement (the original KEY GOTCHA).
        for got, want in [("parli", "parlo"), ("mangi", "mangio"), ("dormi", "dormo")]:
            d = diagnose_token(got, want, conn)
            assert d and d[0] == "person", \
                f"{got}/{want} must stay person, got {d[0] if d else None}"

    def test_the_fix_needs_the_participle_set(self, conn, monkeypatch):
        # Mutation: empty PARTICIPLES -> the homograph falls to the finite rule
        # and is mislabeled person again.
        assert diagnose_token("vista", "visto", conn)[0] == "agreement"  # baseline
        monkeypatch.setattr(diagnose, "PARTICIPLES", set())
        assert diagnose_token("vista", "visto", conn)[0] == "person"     # bug returns

    def test_agreement_rate_at_scale(self, conn):
        # Every deck participle, feminine-flipped, must classify as agreement.
        parts = [r["participle"].lower() for r in conn.execute(
            "SELECT DISTINCT participle FROM verb WHERE participle LIKE '%o'")]
        n = ok = 0
        for p in parts:
            got = p[:-1] + "a"
            if got == p:
                continue
            n += 1
            d = diagnose_token(got, p, conn)
            if d and d[0] == "agreement":
                ok += 1
        assert n > 1000 and ok / n >= 0.99, f"only {ok}/{n} participles classified agreement"


class TestWordMeaningOnWrongWord:
    """Nick's ask: when he types another real word/verb, say what it MEANS
    ('cosa means thing'), not just that it's wrong. word_gloss resolves both a
    lemma and a conjugated verb form; teach_lines injects it into the lexeme line."""

    def test_gloss_of_a_lemma(self, conn):
        assert diagnose.word_gloss(conn, "cosa") == "thing"
        assert diagnose.word_gloss(conn, "casa") == "house"

    def test_gloss_of_a_conjugated_verb_form(self, conn):
        # a form he'd actually type, resolved through to its lemma's meaning
        assert diagnose.word_gloss(conn, "vado") == "to go"
        assert diagnose.word_gloss(conn, "faccio") == "to do"

    def test_unknown_word_has_no_gloss(self, conn):
        assert diagnose.word_gloss(conn, "zzqx") is None
        assert diagnose.word_gloss(conn, "") is None

    def test_lexeme_teach_line_names_the_meaning(self, conn):
        rows = diagnose_sentence("cosa", "casa", conn)
        text = diagnose.teach_lines(rows, conn)[0]["text"]
        assert "cosa" in text and "thing" in text and "casa" in text
        assert "means something else" not in text, "should name the meaning, not hedge"

    def test_wrong_verb_form_in_a_sentence_names_its_meaning(self, conn):
        rows = diagnose_sentence("vado la spesa", "faccio la spesa", conn)
        text = " ".join(t["text"] for t in diagnose.teach_lines(rows, conn))
        assert "to go" in text and "to do" in text, f"verb meaning not surfaced: {text}"

    def test_lexeme_line_falls_back_gracefully_without_a_conn(self, conn):
        # No content_conn -> no enrichment, but never a crash: the hedge stands.
        rows = diagnose_sentence("cosa", "casa", conn)
        text = diagnose.teach_lines(rows)[0]["text"]   # note: no conn passed
        assert "casa" in text
