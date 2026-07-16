"""Eval for the sentence grader and the word bank.

Nick: "You need to build sentences. That's actually how my brain learns these
words well." So these are the cards that matter most, and the grader for them
is NOT the word grader -- running that over a whole sentence forgives agreement
errors as typos, which is the one thing a sentence card exists to catch.
"""

import pytest

from grading import Verdict, grade, grade_sentence

# Stand-in lexicon; the app loads the real one (588k words) from content.db.
LEX = {
    "sono", "andato", "andata", "andati", "io", "tu", "ho", "hai", "parlato",
    "casa", "cosa", "molto", "bene", "non", "posso", "fare", "per", "lei",
    "buono", "buona", "il", "la", "un", "una", "caffè", "caffe", "vorrei",
}


class TestExactAndForgiving:
    def test_exact(self):
        assert grade_sentence("sono andato io", "sono andato io", lexicon=LEX).verdict \
            == Verdict.CORRECT

    def test_case_and_punctuation_ignored(self):
        r = grade_sentence("Sono andato io.", "sono andato io", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT

    def test_accents_forgiven_across_the_sentence(self):
        r = grade_sentence("vorrei un caffe", "vorrei un caffè", lexicon=LEX)
        assert r.passed and r.verdict == Verdict.CORRECT_ACCENT
        assert r.correction == "vorrei un caffè"

    def test_alternate_word_order_accepted(self):
        r = grade_sentence("lo faccio io", "io lo faccio",
                           alternates=["lo faccio io"], lexicon=LEX)
        assert r.verdict == Verdict.CORRECT

    def test_typo_in_one_word_forgiven(self):
        r = grade_sentence("sono andatoo io", "sono andato io", lexicon=LEX)
        assert r.passed and r.verdict == Verdict.CORRECT_TYPO


class TestAgreementIsNotATypo:
    """The reason sentences need their own grader.

    "sono andato io" vs "sono andata io" is ONE edit, and the whole string isn't
    in the lexicon — so the word grader forgives it as a typo. It's a gender
    agreement error, i.e. precisely what the card is testing.
    """

    def test_gender_agreement_fails(self):
        r = grade_sentence("sono andata io", "sono andato io", lexicon=LEX)
        assert not r.passed
        assert r.verdict == Verdict.WRONG_WORD

    def test_number_agreement_fails(self):
        r = grade_sentence("sono andati io", "sono andato io", lexicon=LEX)
        assert not r.passed

    def test_the_word_grader_would_have_forgiven_it(self):
        # Nails WHY the sentence grader exists: prove the naive path is wrong.
        naive = grade("sono andata io", "sono andato io", lexicon=LEX)
        assert naive.passed, "if this ever fails, the sentence grader may be redundant"
        strict = grade_sentence("sono andata io", "sono andato io", lexicon=LEX)
        assert not strict.passed

    def test_wrong_auxiliary_fails(self):
        # "ho andato" instead of "sono andato" — the whole essere/avere point.
        r = grade_sentence("ho andato io", "sono andato io", lexicon=LEX)
        assert not r.passed


class TestShape:
    def test_missing_word_fails(self):
        r = grade_sentence("sono andato", "sono andato io", lexicon=LEX)
        assert not r.passed
        assert "expected 3" in (r.note or "")

    def test_extra_word_fails(self):
        assert not grade_sentence("sono andato io oggi", "sono andato io", lexicon=LEX).passed

    def test_empty_fails(self):
        assert not grade_sentence("", "sono andato io", lexicon=LEX).passed

    def test_completely_different_fails(self):
        assert not grade_sentence("ho parlato bene", "sono andato io", lexicon=LEX).passed


class TestWordBank:
    def test_bank_has_decoys(self):
        import sqlite3
        from pathlib import Path
        db = Path(__file__).parent.parent / "data" / "content.db"
        if not db.exists():
            pytest.skip("content.db not built")
        import main
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        it = "vorrei un caffè"
        bank = main._word_bank(c, it)
        for tok in it.split():
            assert tok in bank, f"{tok!r} missing from its own bank"
        # Without decoys every token gets used, so word order is all that's left
        # to guess and the card stops being production at all.
        assert len(bank) > len(it.split())


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


class TestBankLeaks:
    """The bank must not hand over the sentence frame."""

    def _bank(self):
        import sqlite3
        from pathlib import Path
        db = Path(__file__).parent.parent / "data" / "content.db"
        if not db.exists():
            pytest.skip("content.db not built")
        import main
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        return main._word_bank(c, "Loro sono con noi.")

    def test_no_capital_marks_the_first_word(self):
        bank = self._bank()
        assert all(t == t.lower() for t in bank), \
            "a capitalised token tells you which word starts the sentence"

    def test_no_punctuation_marks_the_last_word(self):
        bank = self._bank()
        assert all(not t.endswith((".", ",", "!", "?")) for t in bank), \
            "a trailing full stop tells you which word ends the sentence"

    def test_all_answer_tokens_present(self):
        bank = self._bank()
        for t in ["loro", "sono", "con", "noi"]:
            assert t in bank
