"""The diagnosis hook, wired end-to-end against the REAL deck.

Phase 1 integration: a wrong SENTENCE answer, off the hot path, gets its error
class recorded per token. This tests the seam -- main._diagnose_review reading
the real morphology and writing the diagnosis table -- not the classifier
itself (that's test_diagnosis.py's job). The two together are the claim: the app
now records WHY, not just that.
"""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REAL_CONTENT = Path(__file__).parent.parent / "data" / "content.db"


@pytest.fixture
def env(tmp_path, monkeypatch):
    if not REAL_CONTENT.exists():
        pytest.skip("content.db not built")
    # Symlink the real deck (43MB -- don't copy) into a throwaway data dir; the
    # fresh progress.db lands beside it, so the live one is never touched.
    (tmp_path / "content.db").symlink_to(REAL_CONTENT)
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
    for m in ("main", "db", "diagnose"):
        sys.modules.pop(m, None)
    import main
    yield main
    for m in ("main", "db", "diagnose"):
        sys.modules.pop(m, None)


def _seed_review(main) -> int:
    """A review row to hang diagnosis off; returns its id."""
    p = main.progress()
    cur = p.execute(
        "INSERT INTO card (item_key, card_type, state) VALUES "
        "('sent:1', 'produce_sentence', 2)")
    cid = cur.lastrowid
    cur = p.execute(
        "INSERT INTO review (card_id, rating, verdict, answer) "
        "VALUES (?, 1, 'wrong', 'x')", (cid,))
    p.commit()
    return cur.lastrowid


def test_wrong_aux_is_recorded(env):
    main = env
    rid = _seed_review(main)
    # "ho andato" for "sono andato": a real auxiliary error.
    main._diagnose_review(rid, "ho andato a casa", "sono andato a casa")
    rows = main.progress().execute(
        "SELECT class, detail, token_pos FROM diagnosis WHERE review_id=?", (rid,)
    ).fetchall()
    classes = [r["class"] for r in rows]
    assert "auxiliary" in classes, f"aux error not recorded: {classes}"


def test_correct_answer_records_nothing(env):
    main = env
    rid = _seed_review(main)
    main._diagnose_review(rid, "sono andato a casa", "sono andato a casa")
    n = main.progress().execute(
        "SELECT COUNT(*) c FROM diagnosis WHERE review_id=?", (rid,)).fetchone()["c"]
    assert n == 0, "a correct answer must produce no diagnosis rows"


def test_multiple_errors_each_recorded(env):
    main = env
    rid = _seed_review(main)
    # two independent errors in one sentence: aux (ho->sono) and a lexeme swap.
    main._diagnose_review(rid, "ho andato a scuola", "sono andato a casa")
    rows = main.progress().execute(
        "SELECT class FROM diagnosis WHERE review_id=?", (rid,)).fetchall()
    assert len(rows) >= 2, f"a 2-error sentence should yield >=2 rows, got {len(rows)}"


def test_diagnosis_never_raises_on_junk(env):
    # Best-effort: garbage in must not raise (it runs in a background thread
    # after the response; an exception there would be an unhandled crash).
    main = env
    rid = _seed_review(main)
    main._diagnose_review(rid, "!!! ??? ...", "sono andato a casa")  # no exception
    # nothing asserted about rows; the point is it returned cleanly.


def test_the_wiring_fires_through_the_real_api(env):
    """The seam I'd otherwise only assume: does POST /api/answer actually
    schedule the diagnosis? TestClient runs BackgroundTasks after the response,
    so a wrong sentence answer through the real HTTP path must leave a row.
    Sentence #209 is 'Sono andato fino a casa.' -- typing 'ho' for 'sono' is a
    real auxiliary error.
    """
    import datetime as dt
    from starlette.testclient import TestClient
    main = env
    p = main.progress()
    # seed a due produce_sentence card for a real sentence (item_key = sent:<id>).
    # due must be tz-aware ISO8601 UTC, exactly as the app writes it -- a naive
    # SQLite datetime('now') would make FSRS reject the review.
    due = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat()
    last = (dt.datetime.now(dt.UTC) - dt.timedelta(days=8)).isoformat()
    p.execute("INSERT INTO card (item_key, card_type, state, step, stability, "
              "difficulty, due, last_review) VALUES "
              "('sent:209', 'produce_sentence', 2, 0, 10.0, 5.0, ?, ?)", (due, last))
    p.commit()
    cid = p.execute("SELECT id FROM card WHERE item_key='sent:209'").fetchone()["id"]

    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": "Ho andato fino a casa."})
        assert r.status_code == 200
        assert r.json()["passed"] is False, "the aux error should fail the grade"

    rows = main.progress().execute(
        "SELECT class FROM diagnosis d JOIN review r ON r.id=d.review_id "
        "WHERE r.card_id=?", (cid,)).fetchall()
    classes = [x["class"] for x in rows]
    assert "auxiliary" in classes, \
        f"the API path didn't record the aux diagnosis: {classes}"


def _seed_sentence_card(main, cid_key="sent:209"):
    import datetime as dt
    p = main.progress()
    due = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat()
    last = (dt.datetime.now(dt.UTC) - dt.timedelta(days=8)).isoformat()
    p.execute("INSERT INTO card (item_key, card_type, state, step, stability, "
              "difficulty, due, last_review) VALUES "
              "(?, 'produce_sentence', 2, 0, 10.0, 5.0, ?, ?)", (cid_key, due, last))
    p.commit()
    return p.execute("SELECT id FROM card WHERE item_key=?", (cid_key,)).fetchone()["id"]


def test_single_token_error_is_scheduled_hard_not_reset(env):
    """Phase 2, through the real API: 'Ho andato fino a casa.' for 'Sono andato
    fino a casa.' is ONE wrong token (ho/sono). Nick's call: keep the card as
    Hard (rating 2), don't reset it to Again (rating 1). Verified end to end.
    """
    from starlette.testclient import TestClient
    main = env
    cid = _seed_sentence_card(main)
    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": "Ho andato fino a casa."})
        assert r.status_code == 200
        assert r.json()["passed"] is False, "a wrong answer still shows as wrong"
    rating = main.progress().execute(
        "SELECT rating FROM review WHERE card_id=? ORDER BY id DESC LIMIT 1", (cid,)
    ).fetchone()["rating"]
    assert rating == 2, f"single-token near-miss must be Hard (2), got {rating}"


def test_two_token_errors_still_reset(env):
    """Two errors (ho/sono + andata/andato) is not a near-miss -> Again (1)."""
    from starlette.testclient import TestClient
    main = env
    cid = _seed_sentence_card(main)
    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": "Ho andata fino a casa."})
        assert r.status_code == 200
    rating = main.progress().execute(
        "SELECT rating FROM review WHERE card_id=? ORDER BY id DESC LIMIT 1", (cid,)
    ).fetchone()["rating"]
    assert rating == 1, f"two errors must still reset to Again (1), got {rating}"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
