"""The Milan Set -- a held-out readiness metric.

The app measures "productive words", but that number is contaminated: every
word it counts has been drilled, so it measures memorization of the deck rather
than TRANSFER. What actually predicts whether Nick opens his mouth in Milan --
instead of defaulting to English the moment a barista looks impatient -- is
whether he can produce a sentence he has NEVER drilled, cold, and quickly.

So we hold out exactly 100 sentences from training FOREVER and never let them
into the SRS rotation. A weekly cold test of that set gives two honest numbers:

    * clean_pct       -- % producible on a CLEAN pass (no near-miss credit)
    * median_latency  -- speed; hesitation is what makes the barista switch to
                         English, so a correct-but-slow answer is a partial win

Keying: content.db is regenerable and its integer sentence ids are NOT stable
across rebuilds. The held-out set is therefore keyed on the stable English
prompt string (`sentence.en`) and the list is a COMMITTED file
(milan_set_keys.txt) so it survives every rebuild. select_keys() is the
deterministic rule that produced that file, kept here so the file is
reproducible and auditable rather than a mystery blob.
"""

from __future__ import annotations

import hashlib
import statistics
from pathlib import Path

from grading import Verdict

KEYS_FILE = Path(__file__).parent / "milan_set_keys.txt"

# Exactly this many sentences are held out of training forever.
HELD_OUT_N = 100

# Verdicts that count as genuinely producible. This is the inflation guard:
# the scheduler may forgive a typo to keep a card's interval, but the readiness
# number must not -- a near-miss he'd have to correct at the counter is not a
# sentence he can produce.
CLEAN_VERDICTS = {Verdict.CORRECT.value, Verdict.CORRECT_ACCENT.value}


def select_keys(content_conn) -> list[str]:
    """The 100 held-out `en` prompts, chosen deterministically.

    Sort every DISTINCT `en` string by the hex sha1 of its UTF-8 bytes and take
    the first 100. sha1 of the content -- not the integer id, not row order --
    is what makes this reproducible across a content.db rebuild that renumbers
    every row. Same content, same 100, every time.
    """
    ens = [r[0] for r in content_conn.execute("SELECT DISTINCT en FROM sentence")]
    ens.sort(key=lambda e: hashlib.sha1(e.encode("utf-8")).hexdigest())
    return ens[:HELD_OUT_N]


def held_out_keys() -> set[str]:
    """The committed held-out set, loaded from milan_set_keys.txt.

    The committed file -- not select_keys() at runtime -- is the source of
    truth, so the set is fixed even if the selection rule or the deck ever
    changes. select_keys() only has to have produced it once.
    """
    if not KEYS_FILE.exists():
        return set()
    return {
        line.rstrip("\n")
        for line in KEYS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def held_out_sentences(content_conn) -> list:
    """The held-out sentences (id, en, it) for the weekly cold test.

    One row per held-out `en`. A handful of `en` prompts appear on two rows in
    the deck; we take the lowest id so the test is stable and the count matches
    the held-out key count exactly.
    """
    keys = held_out_keys()
    if not keys:
        return []
    qs = ",".join("?" * len(keys))
    return content_conn.execute(
        f"SELECT MIN(id) AS id, en, it FROM sentence "
        f"WHERE en IN ({qs}) GROUP BY en ORDER BY id",
        tuple(keys),
    ).fetchall()


def record_result(progress_conn, sentence_key, verdict, duration_ms, session) -> None:
    """Record one cold-test answer.

    `clean` is set iff the grader called it CORRECT or CORRECT_ACCENT. A
    CORRECT_TYPO "passes" the scheduler but is deliberately NOT clean here --
    readiness must not inflate on answers he'd have had to fix out loud.
    """
    v = verdict.value if isinstance(verdict, Verdict) else str(verdict)
    clean = 1 if v in CLEAN_VERDICTS else 0
    # One row per (session, sentence): a double-submit (the UI double-Enter race)
    # or a deliberate re-answer must REPLACE, not accumulate -- otherwise one
    # sentence answered twice inflates n and skews clean_pct. Last answer wins.
    progress_conn.execute(
        "DELETE FROM milan_result WHERE session=? AND sentence_key=?",
        (session, sentence_key),
    )
    progress_conn.execute(
        "INSERT INTO milan_result "
        "(sentence_key, session, verdict, clean, duration_ms) VALUES (?,?,?,?,?)",
        (sentence_key, session, v, clean, duration_ms),
    )
    progress_conn.commit()


# A weekly readiness % over a handful of answers is noise -- 8/10 reads as "80%
# ready" off 10% of the set. Below this the number is provisional; the UI says so.
MIN_MEANINGFUL_N = 20


def readiness(progress_conn, session=None) -> dict:
    """Readiness for the latest (or a given) cold-test session.

    Returns {clean_pct, median_latency_ms, n, enough}:
        clean_pct         -- percent of answers that were CLEAN (correct /
                             correct_accent). ONLY clean passes count; a
                             correct_typo does not. This is the honest number.
        median_latency_ms -- median duration over the CLEAN answers only. A wrong
                             answer's latency is noise: the metric is how fast he
                             can PRODUCE, and a fast miss isn't production. Mixing
                             them flattered his speed.
        n                 -- answers in the session (one per sentence; re-answers
                             replace, see record_result).
        enough            -- n >= MIN_MEANINGFUL_N; below that the % is provisional.
    """
    if session is None:
        row = progress_conn.execute(
            "SELECT session FROM milan_result ORDER BY ts DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return {"clean_pct": None, "median_latency_ms": None, "n": 0, "enough": False}
        session = row[0]

    rows = progress_conn.execute(
        "SELECT clean, duration_ms FROM milan_result WHERE session=?", (session,)
    ).fetchall()
    n = len(rows)
    if n == 0:
        return {"clean_pct": None, "median_latency_ms": None, "n": 0, "enough": False}

    clean_count = sum(1 for r in rows if r["clean"])
    clean_pct = 100.0 * clean_count / n

    # Speed over CLEAN answers only -- what he can actually produce.
    durations = sorted(
        r["duration_ms"] for r in rows if r["clean"] and r["duration_ms"] is not None)
    median_latency_ms = statistics.median(durations) if durations else None

    return {"clean_pct": clean_pct, "median_latency_ms": median_latency_ms,
            "n": n, "enough": n >= MIN_MEANINGFUL_N}
