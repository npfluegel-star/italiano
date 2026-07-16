"""Phase 2 remediation: spend his minutes where the diagnosis says he's weak.

The honest, conservative version. Rather than invent new drill types against
zero data (the plan's named risk -- a taxonomy designed on hypotheticals), this
RE-WEIGHTS the existing, proven conjugation interleave toward diagnosed weak
classes. Auxiliary and agreement errors both point at the passato prossimo
(essere/avere choice + participle agreement -- the hard Milan skill), so when
they recur, its cells get served sooner. Everything else is recorded for the
weekly review and later data-driven tuning, not acted on blind.

Inert at zero data: no diagnoses -> no boosts -> the ladder is unchanged. It
activates only as his real errors accrue, which is exactly when it should.
"""
import sqlite3
from pathlib import Path

import pytest

import remediation

SCHEMA = (Path(__file__).parent / "schema_progress.sql").read_text()


@pytest.fixture
def p():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


_seq = [0]


def _diagnose(conn, cls, n, days_ago=0):
    """n diagnosis rows of one class, attached to real review rows."""
    for _ in range(n):
        _seq[0] += 1
        cur = conn.execute(
            "INSERT INTO card (item_key, card_type, state) VALUES (?, 'produce_sentence', 2)",
            (f"sent:{_seq[0]}",))
        rv = conn.execute(
            "INSERT INTO review (card_id, rating, verdict, ts) "
            "VALUES (?, 1, 'wrong', datetime('now', ?))",
            (cur.lastrowid, f"-{days_ago} days"))
        conn.execute(
            "INSERT INTO diagnosis (review_id, class, detail) VALUES (?,?,'x')",
            (rv.lastrowid, cls))
    conn.commit()


class TestInertWithoutData:
    def test_no_diagnoses_no_boost(self, p):
        assert remediation.tense_boosts(p) == {}

    def test_below_threshold_no_boost(self, p):
        _diagnose(p, "auxiliary", 2)   # under the min_count floor
        assert remediation.tense_boosts(p) == {}


class TestActivatesOnRecurringWeakness:
    def test_recurring_aux_boosts_passato_prossimo(self, p):
        _diagnose(p, "auxiliary", 4)
        boosts = remediation.tense_boosts(p)
        assert boosts.get(("indicative", "perfect"), 1.0) > 1.0, \
            "recurring aux errors must bias toward passato prossimo"

    def test_agreement_also_boosts_passato_prossimo(self, p):
        _diagnose(p, "agreement", 4)
        assert remediation.tense_boosts(p).get(("indicative", "perfect"), 1.0) > 1.0

    def test_aux_and_agreement_combine_to_reach_threshold(self, p):
        _diagnose(p, "auxiliary", 2)
        _diagnose(p, "agreement", 2)   # 2+2 >= 3 together
        assert remediation.tense_boosts(p).get(("indicative", "perfect"), 1.0) > 1.0

    def test_a_lexeme_error_does_not_boost_a_tense(self, p):
        # Lexeme errors aren't a conjugation weakness -- they must not move the
        # passato prossimo weight. (They're recorded for the weekly review.)
        _diagnose(p, "lexeme", 6)
        assert remediation.tense_boosts(p) == {}

    def test_old_errors_age_out(self, p):
        _diagnose(p, "auxiliary", 6, days_ago=60)   # outside the window
        assert remediation.tense_boosts(p) == {}


class TestErrorClassCounts:
    def test_counts_by_class(self, p):
        _diagnose(p, "auxiliary", 3)
        _diagnose(p, "tense", 2)
        counts = remediation.error_class_counts(p)
        assert counts.get("auxiliary") == 3 and counts.get("tense") == 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


class TestWeakSpotsAreVisible:
    """The audit found 5 of 7 diagnosis classes were written to a table nothing
    read -- 'recorded for the weekly review' was vapor. weak_spots() surfaces
    ALL classes (including the not-yet-auto-acted ones) so the signal is fed back.
    """

    def test_empty_without_data(self, p):
        assert remediation.weak_spots(p) == []

    def test_ranks_all_classes_including_non_acted(self, p):
        _diagnose(p, "person", 5)      # NOT auto-acted, but must still surface
        _diagnose(p, "auxiliary", 2)
        ws = remediation.weak_spots(p)
        assert ws[0]["class"] == "person" and ws[0]["count"] == 5
        assert ws[0]["label"], "each weak spot has a human-readable label"
        assert {w["class"] for w in ws} == {"person", "auxiliary"}
