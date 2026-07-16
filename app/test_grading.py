"""Frozen eval for the grader. These cases encode real decisions, not coverage.

The casa/cosa family is the important half: those are the cases a naive
Levenshtein grader gets wrong, and getting them wrong actively teaches a
confusion rather than correcting it.
"""

import pytest

from grading import Verdict, grade, levenshtein, normalize, typo_budget

# A small stand-in lexicon. In the app this is loaded from content.db.
LEX = {
    "casa", "cosa", "caro", "cara", "caffè", "caffe", "cane", "carne",
    "vorrei", "potrei", "pero", "però", "anno", "hanno", "sono", "sonno",
    "porta", "porto", "torta", "verde", "vedere", "andare", "vado",
}


class TestExact:
    def test_exact(self):
        assert grade("vorrei", "vorrei", lexicon=LEX).verdict == Verdict.CORRECT

    def test_case_and_space_insensitive(self):
        assert grade("  VORREI  ", "vorrei", lexicon=LEX).verdict == Verdict.CORRECT

    def test_punctuation_stripped(self):
        assert grade("Vorrei!", "vorrei", lexicon=LEX).verdict == Verdict.CORRECT

    def test_alternate_accepted(self):
        r = grade("prenderei un caffè", "vorrei un caffè",
                  alternates=["prenderei un caffè"], lexicon=LEX)
        assert r.verdict == Verdict.CORRECT


class TestAccents:
    """Forgiven, always -- he's optimizing to talk, not to write."""

    def test_missing_grave_forgiven(self):
        r = grade("caffe", "caffè", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT_ACCENT
        assert r.passed
        assert r.correction == "caffè"

    def test_missing_accent_in_sentence(self):
        r = grade("vorrei un caffe", "vorrei un caffè", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT_ACCENT
        assert r.passed

    def test_accent_forgiven_even_when_unaccented_is_a_word(self):
        # `pero` (pear tree) is a real word, but if the prompt wanted `però`
        # he obviously meant `però`. Accent-stripping is a deterministic
        # transform of the target, so it never has to guess.
        r = grade("pero", "però", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT_ACCENT
        assert r.passed

    def test_wrong_accent_still_forgiven(self):
        assert grade("caffé", "caffè", lexicon=LEX).passed


class TestTypos:
    def test_nonword_typo_forgiven(self):
        r = grade("vorrrei", "vorrei", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT_TYPO
        assert r.passed
        assert r.correction == "vorrei"

    def test_transposition_forgiven(self):
        assert grade("vedree", "vedere", lexicon=LEX).passed

    def test_short_words_get_no_budget(self):
        # `cane`/`carne` distance 1, but 4 chars -> no tolerance.
        assert typo_budget("cane") == 0
        assert typo_budget("vorrei") == 1
        assert typo_budget("vorrebbero") == 2

    def test_far_answer_fails(self):
        assert grade("zzzzzz", "vorrei", lexicon=LEX).verdict == Verdict.WRONG


class TestWrongWordNotTypo:
    """The half a naive Levenshtein grader gets wrong."""

    def test_cosa_is_not_a_typo_for_casa(self):
        r = grade("cosa", "casa", lexicon=LEX)
        assert r.verdict == Verdict.WRONG_WORD
        assert not r.passed, "crediting cosa->casa teaches the confusion"

    def test_gender_swap_is_not_a_typo(self):
        r = grade("cara", "caro", lexicon=LEX)
        assert r.verdict == Verdict.WRONG_WORD
        assert not r.passed

    def test_sonno_is_not_a_typo_for_sono(self):
        # sonno = sleep, sono = I am. Distance 1.
        r = grade("sonno", "sono", lexicon=LEX)
        assert not r.passed

    def test_anno_hanno(self):
        assert not grade("anno", "hanno", lexicon=LEX).passed

    def test_porto_is_not_a_typo_for_porta(self):
        assert not grade("porto", "porta", lexicon=LEX).passed

    def test_no_lexicon_fails_closed(self):
        # Without a lexicon we cannot tell typo from wrong-word, so we must
        # NOT hand out credit.
        r = grade("cosa", "casa", lexicon=None)
        assert not r.passed


class TestPrimitives:
    def test_levenshtein(self):
        assert levenshtein("casa", "cosa") == 1
        assert levenshtein("", "abc") == 3
        assert levenshtein("abc", "abc") == 0

    def test_normalize(self):
        assert normalize("  Ciao,  Mondo! ") == "ciao mondo"

    def test_empty_answer(self):
        assert not grade("", "vorrei", lexicon=LEX).passed


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
