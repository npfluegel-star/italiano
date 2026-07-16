"""The Milan cold-test HTTP flow, against the real deck.

Proves the loop the UI drives: start -> next held-out sentence -> grade cold
(no FSRS, no card state) -> record -> readiness. The held-out set must never
leak into the deck it measures, so this also checks a cold answer writes NO card.
"""
import sys
from pathlib import Path

import pytest

REAL_CONTENT = Path(__file__).parent.parent / "data" / "content.db"


@pytest.fixture
def client(tmp_path, monkeypatch):
    if not REAL_CONTENT.exists():
        pytest.skip("content.db not built")
    (tmp_path / "content.db").symlink_to(REAL_CONTENT)
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
    for m in ("main", "db", "milan_set"):
        sys.modules.pop(m, None)
    import main
    from starlette.testclient import TestClient
    with TestClient(main.app) as c:
        c._main = main
        yield c
    for m in ("main", "db", "milan_set"):
        sys.modules.pop(m, None)


def test_start_reports_the_held_out_total(client):
    r = client.post("/api/milan/start").json()
    assert r["total"] == 100 and r["session"]


def test_next_serves_a_held_out_sentence(client):
    import milan_set
    session = client.post("/api/milan/start").json()["session"]
    r = client.get("/api/milan/next", params={"session": session}).json()
    assert r["en"] in milan_set.held_out_keys()
    assert r["total"] == 100 and r["done"] == 0


def test_clean_answer_scores_and_records_but_writes_no_card(client):
    main = client._main
    session = client.post("/api/milan/start").json()["session"]
    en = client.get("/api/milan/next", params={"session": session}).json()["en"]
    # answer with the exact target Italian -> clean
    r = client.get("/api/milan/next", params={"session": session}).json()
    it = main.content().execute("SELECT it FROM sentence WHERE en=?", (en,)).fetchone()["it"]
    res = client.post("/api/milan/answer",
                      json={"session": session, "en": en, "answer": it}).json()
    assert res["passed"] and res["clean"], f"exact answer should be clean: {res}"
    # recorded...
    n = main.progress().execute(
        "SELECT COUNT(*) c FROM milan_result WHERE session=?", (session,)).fetchone()["c"]
    assert n == 1
    # ...and it NEVER contaminates the deck: no card, no review.
    cards = main.progress().execute("SELECT COUNT(*) c FROM card").fetchone()["c"]
    assert cards == 0, "the Milan Set must not create deck cards"


def test_next_advances_past_an_answered_sentence(client):
    main = client._main
    session = client.post("/api/milan/start").json()["session"]
    en = client.get("/api/milan/next", params={"session": session}).json()["en"]
    client.post("/api/milan/answer", json={"session": session, "en": en, "answer": "x"})
    nxt = client.get("/api/milan/next", params={"session": session}).json()
    assert nxt.get("en") != en and nxt.get("done") == 1


def test_summary_returns_readiness(client):
    main = client._main
    session = client.post("/api/milan/start").json()["session"]
    en = client.get("/api/milan/next", params={"session": session}).json()["en"]
    it = main.content().execute("SELECT it FROM sentence WHERE en=?", (en,)).fetchone()["it"]
    client.post("/api/milan/answer", json={"session": session, "en": en, "answer": it})
    rd = client.get("/api/milan/summary", params={"session": session}).json()["readiness"]
    assert rd["n"] == 1 and rd["clean_pct"] == 100.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


def test_reanswer_does_not_double_count(client):
    session = client.post("/api/milan/start").json()["session"]
    en = client.get("/api/milan/next", params={"session": session}).json()["en"]
    client.post("/api/milan/answer", json={"session": session, "en": en, "answer": "x"})
    client.post("/api/milan/answer", json={"session": session, "en": en, "answer": "y"})
    rd = client.get("/api/milan/summary", params={"session": session}).json()["readiness"]
    assert rd["n"] == 1, f"one sentence answered twice must count once, got n={rd['n']}"


def test_latency_is_over_clean_answers_only(client):
    import milan_set
    p = client._main.progress()
    milan_set.record_result(p, "k_wrong", "wrong", 200, "S")
    milan_set.record_result(p, "k_clean", "correct", 9000, "S")
    rd = milan_set.readiness(p, "S")
    assert rd["median_latency_ms"] == 9000, \
        f"speed must be over clean answers only, got {rd['median_latency_ms']}"
    assert rd["clean_pct"] == 50.0


def test_small_sample_is_flagged_provisional(client):
    import milan_set
    p = client._main.progress()
    for i in range(3):
        milan_set.record_result(p, f"k{i}", "correct", 1000, "T")
    rd = milan_set.readiness(p, "T")
    assert rd["n"] == 3 and rd["enough"] is False, "a 3-answer sample must be provisional"
