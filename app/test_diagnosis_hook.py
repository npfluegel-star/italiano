"""The diagnosis hook, wired end-to-end against the REAL deck.

Phase 1 integration: a wrong SENTENCE answer, off the hot path, gets its error
class recorded per token. This tests the seam -- main._teach_and_store reading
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
    main._teach_and_store(main.content(), main.progress(), rid, "ho andato a casa", "sono andato a casa")
    rows = main.progress().execute(
        "SELECT class, detail, token_pos FROM diagnosis WHERE review_id=?", (rid,)
    ).fetchall()
    classes = [r["class"] for r in rows]
    assert "auxiliary" in classes, f"aux error not recorded: {classes}"


def test_correct_answer_records_nothing(env):
    main = env
    rid = _seed_review(main)
    main._teach_and_store(main.content(), main.progress(), rid, "sono andato a casa", "sono andato a casa")
    n = main.progress().execute(
        "SELECT COUNT(*) c FROM diagnosis WHERE review_id=?", (rid,)).fetchone()["c"]
    assert n == 0, "a correct answer must produce no diagnosis rows"


def test_multiple_errors_each_recorded(env):
    main = env
    rid = _seed_review(main)
    # two independent errors in one sentence: aux (ho->sono) and a lexeme swap.
    main._teach_and_store(main.content(), main.progress(), rid, "ho andato a scuola", "sono andato a casa")
    rows = main.progress().execute(
        "SELECT class FROM diagnosis WHERE review_id=?", (rid,)).fetchall()
    assert len(rows) >= 2, f"a 2-error sentence should yield >=2 rows, got {len(rows)}"


def test_diagnosis_never_raises_on_junk(env):
    # Best-effort: garbage in must not raise (it runs in a background thread
    # after the response; an exception there would be an unhandled crash).
    main = env
    rid = _seed_review(main)
    main._teach_and_store(main.content(), main.progress(), rid, "!!! ??? ...", "sono andato a casa")  # no exception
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


def test_remediation_steers_conjugation_toward_the_weak_class(env):
    """Phase 2 remediation, end to end against the real deck: recurring
    auxiliary errors must bias _new_conjugation toward the passato prossimo.

    Constructed so the boost is what flips it: 3 presente cells (weight 1.0 ->
    key 3.0) vs 2 perfect cells (weight 0.5 -> key 4.0) picks PRESENTE without
    remediation; the aux boost doubles perfect's weight (key 2.0) so PERFECT
    wins. Same state, boost off vs on, opposite tense -- that's the mechanism.
    """
    import datetime as dt
    main = env
    p = main.progress()
    # passato prossimo open (skip the ladder gate for the test)
    p.execute("INSERT INTO tense_unlock (tense, unlocked_at) "
              "VALUES ('indicative:perfect', datetime('now'))")
    # 3 presente + 2 perfect conjugate cells already served
    for i in range(3):
        p.execute("INSERT INTO card (item_key, card_type, state) "
                  "VALUES (?, 'conjugate', 2)", (f"conj:v{i}:indicative:present:1s",))
    for i in range(2):
        p.execute("INSERT INTO card (item_key, card_type, state) "
                  "VALUES (?, 'conjugate', 2)", (f"conj:w{i}:indicative:perfect:1s",))
    p.commit()

    def served_tense():
        card, _r, _lbl = main._new_conjugation(p, main.content())
        if not card:
            return None
        return main._conj_row(main.content(), card["item_key"])["tense"]

    # No diagnoses yet -> presente (the ladder's default here).
    assert served_tense() == "present", "without remediation the ladder picks presente"
    # undo the card the probe just created so the state is identical
    p.execute("DELETE FROM card WHERE card_type='conjugate' AND state=0")
    p.commit()

    # Now recur auxiliary errors -> remediation should flip it to perfect.
    for i in range(4):
        cur = p.execute("INSERT INTO card (item_key, card_type, state) "
                        "VALUES (?, 'produce_sentence', 2)", (f"sent:{100+i}",))
        rv = p.execute("INSERT INTO review (card_id, rating, verdict) "
                       "VALUES (?, 1, 'wrong')", (cur.lastrowid,))
        p.execute("INSERT INTO diagnosis (review_id, class, detail) "
                  "VALUES (?, 'auxiliary', 'x')", (rv.lastrowid,))
    p.commit()
    assert served_tense() == "perfect", \
        "recurring aux errors must steer conjugation toward the passato prossimo"


def test_diagnosis_failure_is_not_silent(env):
    """The project's signature failure mode, closed for this feature: if
    diagnosis breaks, it must LIGHT AN ALERT, not fail silently and let the
    whole diagnosis->remediation chain quietly stop.
    """
    import db
    import diagnose
    main = env
    rid = _seed_review(main)
    sentinel = db.DATA_DIR / "DIAGNOSIS_FAILING"
    orig = diagnose.diagnose_sentence

    def boom(*a, **k):
        raise RuntimeError("simulated diagnosis break")
    diagnose.diagnose_sentence = boom
    try:
        main._teach_and_store(main.content(), main.progress(), rid, "ho andato", "sono andato")  # must not raise
        assert sentinel.exists(), "a diagnosis failure must drop a sentinel"
        alerts = main.api_alerts()["alerts"]
        assert any(a["kind"] == "diagnosis" for a in alerts), \
            "the failure must surface in /api/alerts, not just a file"
    finally:
        diagnose.diagnose_sentence = orig
    # ...and a subsequent SUCCESS clears it -- the chain is alive again.
    main._teach_and_store(main.content(), main.progress(), rid, "sono andato a casa", "sono andato a casa")
    assert not sentinel.exists(), "recovery must clear the alert"


def test_write_endpoints_are_serialized():
    # The concurrency guard: the shared-connection writers must run under the
    # lock so two threads can't corrupt it (silent 404 on a graded answer).
    import main
    assert hasattr(main.api_answer, "__wrapped__"), "api_answer must be serialized"
    # the lock actually serializes: a holder blocks a second acquirer
    assert main._write_lock.acquire(blocking=False)
    try:
        assert not main._write_lock.acquire(blocking=False), "lock isn't exclusive"
    finally:
        main._write_lock.release()


def test_mature_near_miss_is_not_exiled_months_out(env):
    """The audit's worst finding, end to end: a single-token miss on a MATURE
    sentence card (high stability) must come back within days, keeping its
    stability -- not be scheduled ~50-160 days out by Rating.Hard's advance.
    """
    import datetime as dt
    from starlette.testclient import TestClient
    from scheduler import NEAR_MISS_MAX_DAYS
    main = env
    p = main.progress()
    now = dt.datetime.now(dt.UTC)
    # a genuinely MATURE card: stability 46, long interval, due today
    p.execute("INSERT INTO card (item_key, card_type, state, step, stability, "
              "difficulty, due, last_review) VALUES "
              "('sent:209','produce_sentence',2,0,46.0,5.0,?,?)",
              (now.isoformat(), (now - dt.timedelta(days=46)).isoformat()))
    p.commit()
    cid = p.execute("SELECT id FROM card WHERE item_key='sent:209'").fetchone()["id"]
    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": "Ho andato fino a casa."})  # 1 aux error
        assert r.status_code == 200 and r.json()["passed"] is False
    row = main.progress().execute(
        "SELECT due, stability, rating FROM card c JOIN review r ON r.card_id=c.id "
        "WHERE c.id=? ORDER BY r.id DESC LIMIT 1", (cid,)).fetchone()
    due = dt.datetime.fromisoformat(row["due"])
    days_out = (due - now).total_seconds() / 86400
    assert days_out <= NEAR_MISS_MAX_DAYS + 0.1, \
        f"mature near-miss exiled {days_out:.0f} days out -- the bug is back"
    assert row["rating"] == 2, "still Hard (keeps stability), just not exiled"
    assert row["stability"] > 7, "stability preserved -- a known sentence isn't nuked"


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


def test_wrong_answer_returns_teaching(env):
    """The feature Nick asked for: a wrong answer TEACHES. The /api/answer
    response must carry a 'teach' explanation of the miss, not just mark it
    wrong. 'Ho andato...' for 'Sono andato...' is an auxiliary error."""
    from starlette.testclient import TestClient
    main = env
    cid = _seed_sentence_card(main)
    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": "Ho andato fino a casa."}).json()
    assert r["passed"] is False
    teach = r.get("teach") or []
    assert teach, "a wrong answer must come back with a teaching explanation"
    classes = [t["class"] for t in teach]
    assert "auxiliary" in classes, f"the aux miss wasn't taught: {teach}"
    aux = next(t for t in teach if t["class"] == "auxiliary")
    assert aux["label"] == "Auxiliary" and "essere" in aux["text"].lower(), \
        f"the teaching line isn't instructive: {aux}"
    # ...and it teaches the transferable RULE, not just this instance's fix.
    assert aux.get("rule") and "essere" in aux["rule"].lower() \
        and "motion" in aux["rule"].lower(), \
        f"the aux teaching must carry the essere/avere rule: {aux.get('rule')}"


def test_correct_answer_teaches_nothing(env):
    from starlette.testclient import TestClient
    main = env
    cid = _seed_sentence_card(main)
    it = main.content().execute(
        "SELECT it FROM sentence WHERE en='I walked all the way home.'").fetchone()
    if not it:
        import pytest; pytest.skip("sentence 209 text changed")
    with TestClient(main.app) as client:
        r = client.post("/api/answer",
                        json={"card_id": cid, "answer": it["it"]}).json()
    assert r["passed"] and (r.get("teach") or []) == [], \
        "a correct answer must teach nothing"


def test_wrong_word_teaches_the_confusion(env):
    """A wrong but REAL word (cosa for casa) must explain what HE wrote means,
    beside the target -- the whole lesson of a wrong-word miss, which the
    diagnosis engine doesn't cover for word cards."""
    import datetime as dt
    from starlette.testclient import TestClient
    main = env
    p = main.progress()
    row = main.content().execute(
        "SELECT item_key FROM word WHERE lemma='casa' LIMIT 1").fetchone()
    if not row:
        import pytest; pytest.skip("casa not in deck")
    now = dt.datetime.now(dt.UTC)
    p.execute("INSERT INTO card (item_key, card_type, state, step, stability, "
              "difficulty, due, last_review) VALUES (?, 'produce_word', 2, 0, 10.0, "
              "5.0, ?, ?)", (row["item_key"], (now - dt.timedelta(days=1)).isoformat(),
                             (now - dt.timedelta(days=10)).isoformat()))
    p.commit()
    cid = p.execute("SELECT id FROM card WHERE item_key=?", (row["item_key"],)).fetchone()["id"]
    with TestClient(main.app) as client:
        r = client.post("/api/answer", json={"card_id": cid, "answer": "cosa"}).json()
    assert r["passed"] is False
    # The confusion is cleared inline: the meaning of what he typed comes back,
    # shown on the "you typed" line -- NOT a duplicate teach panel.
    assert (r.get("typed_gloss") or "").strip(),         f"no meaning for the wrong word he typed: {r.get('typed_gloss')!r}"
    assert (r.get("teach") or []) == [], "a word confusion must not add a teach panel"


def test_a_far_wrong_word_teaches_nothing_extra(env):
    """A non-word / far miss (verdict 'wrong', not 'wrong_word') has no confusion
    to clear -- the correct answer is already shown. No bogus teach line."""
    import datetime as dt
    from starlette.testclient import TestClient
    main = env
    p = main.progress()
    row = main.content().execute(
        "SELECT item_key FROM word WHERE lemma='casa' LIMIT 1").fetchone()
    if not row:
        import pytest; pytest.skip("casa not in deck")
    now = dt.datetime.now(dt.UTC)
    p.execute("INSERT INTO card (item_key, card_type, state, step, stability, "
              "difficulty, due, last_review) VALUES (?, 'produce_word', 2, 0, 10.0, "
              "5.0, ?, ?)", (row["item_key"], (now - dt.timedelta(days=1)).isoformat(),
                             (now - dt.timedelta(days=10)).isoformat()))
    p.commit()
    cid = p.execute("SELECT id FROM card WHERE item_key=?", (row["item_key"],)).fetchone()["id"]
    with TestClient(main.app) as client:
        r = client.post("/api/answer", json={"card_id": cid, "answer": "zzzzzz"}).json()
    assert r["passed"] is False and (r.get("teach") or []) == [] and not r.get("typed_gloss")
