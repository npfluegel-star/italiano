"""Spend his study minutes where the diagnosis says he's weak.

The conservative, data-honest form of targeted remediation. The diagnosis layer
(diagnose.py) records WHY each sentence answer was wrong; this reads those rows
and biases the EXISTING conjugation interleave toward the weak skill, rather
than inventing new drill types against data that doesn't exist yet.

Only the passato prossimo is AUTO-ACTED on today, and deliberately: auxiliary
(essere vs avere) and participle-agreement errors are exactly the passato
prossimo, which is both the hardest and the highest-value Milan tense. The other
classes (tense, person, lexeme, clitic) are surfaced back to him as a weak-spots
readout (weak_spots(), shown via /api/stats) so the signal is visible even
before it's auto-acted -- their right auto-remediation needs his real error
distribution to design, which is the plan's whole reason for gating it.

Inert with no data: no diagnoses -> no boosts -> `_new_conjugation`'s ladder
weighting is untouched. It only starts steering once a weakness genuinely recurs.
"""

WINDOW_DAYS = 14        # how far back a weakness still counts
MIN_COUNT = 3           # errors of a class before it's a pattern, not noise
BOOST = 2.0             # how hard to bias the weak tense's ladder weight

# Diagnosis classes that map to a single, unambiguous conjugation remedy. Both
# essere/avere choice and participle agreement ARE the passato prossimo, so a
# recurring miss of either means: serve more passato prossimo.
_PASSATO_PROSSIMO_CLASSES = ("auxiliary", "agreement")
_PASSATO_PROSSIMO_CELL = ("indicative", "perfect")


def error_class_counts(conn, days: int = WINDOW_DAYS) -> dict:
    """{class: count} of diagnoses over the trailing `days`. The raw signal."""
    rows = conn.execute(
        """
        SELECT d.class AS cls, COUNT(*) AS n
        FROM diagnosis d
        JOIN review r ON r.id = d.review_id
        WHERE r.ts >= datetime('now', ?)
        GROUP BY d.class
        """,
        (f"-{days} days",),
    ).fetchall()
    return {r["cls"]: r["n"] for r in rows}


def weak_spots(conn, days: int = WINDOW_DAYS, limit: int = 4) -> list[dict]:
    """His recent error classes, most-frequent first, for a visible readout.

    Every diagnosed class shows up here -- including the ones not yet auto-acted
    (tense, person, lexeme, clitic) -- so the diagnosis signal is fed back to him
    instead of written to a table nothing reads. Empty until he makes mistakes.
    """
    counts = error_class_counts(conn, days)
    label = {"auxiliary": "essere vs avere", "agreement": "participle agreement",
             "tense": "wrong tense", "person": "wrong person",
             "lexeme": "wrong word", "clitic": "pronoun placement",
             "word_count": "sentence structure", "other": "other"}
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    return [{"class": c, "label": label.get(c, c), "count": n}
            for c, n in ranked[:limit] if n > 0]


def tense_boosts(conn, days: int = WINDOW_DAYS, min_count: int = MIN_COUNT,
                 boost: float = BOOST) -> dict:
    """{(mood, tense): multiplier} to scale `_new_conjugation`'s ladder weight.

    Empty when nothing recurs -- the caller multiplies by boost.get(k, 1.0), so
    an empty dict means the interleave is exactly as it was. Today only the
    passato prossimo is steerable; the mapping is intentionally narrow so a
    wrong guess can't quietly distort what he studies.
    """
    counts = error_class_counts(conn, days)
    pp = sum(counts.get(c, 0) for c in _PASSATO_PROSSIMO_CLASSES)
    boosts = {}
    if pp >= min_count:
        boosts[_PASSATO_PROSSIMO_CELL] = boost
    return boosts
