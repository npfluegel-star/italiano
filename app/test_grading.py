"""Frozen eval for the grader. These cases encode real decisions, not coverage.

The casa/cosa family is the important half: those are the cases a naive
Levenshtein grader gets wrong, and getting them wrong actively teaches a
confusion rather than correcting it.
"""

import pytest

from grading import Verdict, grade, grade_sentence, levenshtein, normalize, typo_budget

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


class TestAccentLessonNotPunishment:
    """The one accent collision that actually recurs in the deck: `è` (is) vs
    `e` (and), in 257 sentences. Measured: every conjugation collision is
    present-vs-passato-remoto (untaught), so a stray grave there is a keystroke,
    not an error -- forgiving is right. But `è`->`e` changes the meaning of the
    sentence, and today it's forgiven SILENTLY.

    Decision (Nick): teach it, don't punish it. It still PASSES -- he isn't
    marked wrong for a keystroke on a sentence he knew (that's the Duolingo
    reset the widen pass existed to kill) -- but the silence is replaced with a
    one-line note so he learns the distinction.
    """

    def test_dropped_grave_on_e_still_passes(self):
        r = grade_sentence("questo e per me", "questo è per me", lexicon=LEX)
        assert r.passed, "he knew the sentence; a dropped grave must not reset it"

    def test_dropped_grave_on_e_carries_a_lesson(self):
        r = grade_sentence("questo e per me", "questo è per me", lexicon=LEX)
        assert r.note and "è" in r.note and "e" in r.note, \
            f"the silence should become a lesson, got note={r.note!r}"

    def test_correct_sentence_has_no_lesson(self):
        r = grade_sentence("questo è per me", "questo è per me", lexicon=LEX)
        assert r.verdict == Verdict.CORRECT
        assert not (r.note and "takes the accent" in (r.note or ""))

    def test_ordinary_accent_slip_gets_no_e_lesson(self):
        # caffe/caffè is not a meaning-distinguishing pair -- no lecture.
        r = grade_sentence("vorrei un caffe", "vorrei un caffè", lexicon=LEX)
        assert r.passed
        assert not (r.note and "takes the accent" in (r.note or ""))


class TestNearMissRating:
    """Decision (Nick): one wrong token on an otherwise-correct sentence keeps
    the card (Rating.Hard), it doesn't reset it (Again) -- a full reset for a
    single slip on a sentence he clearly knew is the Duolingo feeling the widen
    pass existed to kill. TWO or more errors still reset. The diagnosed weakness
    gets its own drill regardless (Phase 2 remediation).

    The honesty guard lives elsewhere: a near-miss is still NOT `passed` (it
    shows the correction and does not count as producible on the Milan Set), so
    the readiness number can't inflate on it. This is only about the schedule.
    """

    LEXS = LEX | {"ho", "sono", "andato", "andata", "casa", "scuola", "a"}

    def test_grade_sentence_counts_a_single_error(self):
        r = grade_sentence("ho andato a casa", "sono andato a casa", lexicon=self.LEXS)
        assert not r.passed
        assert r.error_count == 1, "one wrong token -> count 1"

    def test_grade_sentence_counts_two_errors(self):
        r = grade_sentence("ho andata a casa", "sono andato a casa", lexicon=self.LEXS)
        assert r.error_count == 2, "aux + agreement -> count 2"

    def test_correct_sentence_has_zero_errors(self):
        r = grade_sentence("sono andato a casa", "sono andato a casa", lexicon=self.LEXS)
        assert r.passed and (r.error_count in (0, None))

    def test_word_count_mismatch_is_not_a_near_miss(self):
        # Wrong NUMBER of words is structural, not a one-token slip -> not softened.
        r = grade_sentence("sono a casa", "sono andato a casa", lexicon=self.LEXS)
        assert r.error_count is None, "word-count mismatch must not read as 1 error"

    def test_single_error_is_hard_not_again(self):
        from scheduler import rating_for
        from fsrs import Rating
        assert rating_for(Verdict.WRONG_WORD, error_count=1) == Rating.Hard
        assert rating_for(Verdict.WRONG, error_count=1) == Rating.Hard

    def test_two_errors_still_reset(self):
        from scheduler import rating_for
        from fsrs import Rating
        assert rating_for(Verdict.WRONG_WORD, error_count=2) == Rating.Again

    def test_word_card_without_count_is_unchanged(self):
        from scheduler import rating_for
        from fsrs import Rating
        # word cards pass no error_count -> the old Again behavior stands.
        assert rating_for(Verdict.WRONG_WORD) == Rating.Again
        assert rating_for(Verdict.WRONG) == Rating.Again

    def test_wordbank_overrides_near_miss(self):
        from scheduler import rating_for
        from fsrs import Rating
        # reaching for the bank is still Again even on a single-token miss.
        assert rating_for(Verdict.WRONG, used_wordbank=True, error_count=1) == Rating.Again

    def test_near_miss_due_clamps_the_mature_exile(self):
        # The audit's worst find: Hard on a mature card schedules a WRONG answer
        # 50-160 days out. near_miss_due caps it so a failure always relearns soon.
        import datetime as dt
        from scheduler import near_miss_due, NEAR_MISS_MAX_DAYS
        now = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
        far = (now + dt.timedelta(days=163)).isoformat()
        cap = (now + dt.timedelta(days=NEAR_MISS_MAX_DAYS)).isoformat()
        assert near_miss_due(far, now, is_near_miss=True) == cap, "exile must be clamped"

    def test_near_miss_clamp_leaves_non_near_misses_and_soon_dates_alone(self):
        import datetime as dt
        from scheduler import near_miss_due
        now = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
        far = (now + dt.timedelta(days=163)).isoformat()
        soon = (now + dt.timedelta(days=1)).isoformat()
        assert near_miss_due(far, now, is_near_miss=False) == far, "a full reset/pass is untouched"
        assert near_miss_due(soon, now, is_near_miss=True) == soon, "already-soon isn't pushed out"


class TestFastPathNeedsMaturity:
    """The measured bug: a just-learned word is answered fast EVERY time (it's
    fresh on screen), so the unguarded fast->Easy bonus rocketed it 11d -> 77d ->
    450d. Easy must require the card to have actually MATURED first. Then a fast
    answer on a young card is Good (keeps cycling), and only a fast answer on a
    card that has held earns Easy.
    """

    def test_fast_on_a_young_card_is_good_not_easy(self):
        from scheduler import rating_for
        from fsrs import Rating
        assert rating_for(Verdict.CORRECT, fast=True, mature=False) == Rating.Good

    def test_fast_on_a_mature_card_is_easy(self):
        from scheduler import rating_for
        from fsrs import Rating
        assert rating_for(Verdict.CORRECT, fast=True, mature=True) == Rating.Easy

    def test_slow_is_unaffected_by_maturity(self):
        from scheduler import rating_for
        from fsrs import Rating
        assert rating_for(Verdict.CORRECT, fast=False, mature=True) == Rating.Good
        assert rating_for(Verdict.CORRECT, fast=False, mature=False) == Rating.Good

    def test_the_just_learned_rocket_is_gone(self):
        # End to end through FSRS at the live retention: a just-learned card
        # (stability 0) answered fast now schedules days, not 11+.
        import datetime as dt
        from fsrs import Scheduler, Card, Rating
        from scheduler import rating_for, DESIRED_RETENTION
        s = Scheduler(desired_retention=DESIRED_RETENTION)
        now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        r = rating_for(Verdict.CORRECT, fast=True, mature=False)  # young + fast
        card, _ = s.review_card(Card(), r, review_datetime=now)
        days = (card.due - now).total_seconds() / 86400
        assert days <= 3, f"a just-learned fast answer still rockets to {days:.0f}d"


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
