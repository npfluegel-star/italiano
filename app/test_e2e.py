"""End-to-end: drill against a real content.db through the real HTTP API.

This is the plan's verification section as code -- a full session, state
surviving a restart, and the pipeline being unable to touch progress.db.
"""

import json
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

SCHEMA_CONTENT = (Path(__file__).parent.parent / "pipeline" / "schema_content.sql").read_text()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A throwaway data dir with a tiny hand-built content.db."""
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))

    c = sqlite3.connect(tmp_path / "content.db")
    c.executescript(SCHEMA_CONTENT)
    words = [
        ("word:casa:noun", 1, "casa", "noun", "house", ["house", "home"], "feminine"),
        ("word:caffè:noun", 2, "caffè", "noun", "coffee", ["coffee"], "masculine"),
        ("word:andare:verb", 3, "andare", "verb", "to go", ["to go"], None),
        ("word:però:adv", 4, "però", "adv", "however", ["however", "but"], None),
    ]
    for key, rank, lemma, pos, gloss, glosses, gender in words:
        c.execute(
            "INSERT INTO word (item_key, rank, lemma, pos, gloss, glosses_json, gender, count) "
            "VALUES (?,?,?,?,?,?,?,100)",
            (key, rank, lemma, pos, gloss, json.dumps(glosses), gender),
        )
    for w in ["casa", "cosa", "caffè", "andare", "però", "pero", "caro", "cara"]:
        c.execute("INSERT OR IGNORE INTO lexicon (word) VALUES (?)", (w,))
    c.commit()
    c.close()

    # Import late so db.py reads the patched env var.
    for m in ["main", "db"]:
        import sys
        sys.modules.pop(m, None)
    import main
    import scheduler
    from fastapi.testclient import TestClient

    # Answer the one-time speaker-gender question. /api/next asks it before it
    # teaches anything -- Italian marks who you are in the past tense and there
    # is no neutral default -- so an unanswered fixture never reaches a card.
    # These tests model an established user; the question itself is covered in
    # test_gender.py.
    scheduler.set_speaker_gender(main.progress(), "m")

    return TestClient(main.app), tmp_path, main


def walk_ramp(client):
    """Advance past any teaching steps and return the next real card.

    A new word is now TAUGHT before it's tested (meet -> recognize -> assemble),
    and words are introduced a BLOCK at a time with their steps interleaved, so
    the tests have to walk the whole block's ramp exactly as he would.
    """
    for _ in range(60):
        r = client.get("/api/next").json()
        if r.get("kind") != "learn":
            return r
        client.post("/api/onramp", json={"item_key": r["item_key"], "correct": True})
    raise AssertionError("ramp never terminated")


def ramp_sequence(client, n=60):
    """Answer every learn step correct, recording (step, item_key), until a real
    card is served. Returns (sequence, first_real_card)."""
    seq = []
    for _ in range(n):
        r = client.get("/api/next").json()
        if r.get("kind") != "learn":
            return seq, r
        seq.append((r["step"], r["item_key"]))
        client.post("/api/onramp", json={"item_key": r["item_key"], "correct": True})
    raise AssertionError("ramp never terminated")


def advance_to_step(client, want_step, want_key=None, n=60):
    """Answer steps correct until one at `want_step` (and, if given, `want_key`)
    is served; return it WITHOUT answering it (so the caller can inspect or fail
    it)."""
    for _ in range(n):
        r = client.get("/api/next").json()
        assert r.get("kind") == "learn", \
            f"reached {r.get('kind')} before any {want_step} step"
        if r["step"] == want_step and (want_key is None or r["item_key"] == want_key):
            return r
        client.post("/api/onramp", json={"item_key": r["item_key"], "correct": True})
    raise AssertionError(f"step {want_step} never reached")


def test_health(env):
    client, _, _ = env
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["words"] == 4


class TestContextCards:
    """B2/B3: recurring comprehend/apply cards, gated by adaptive depth. Minted
    when a word is first PRODUCED, sized to its depth band, only when it has the
    content to support them. A bare deck mints nothing (unchanged)."""

    def _seed(self, tmp, band):
        cdb = sqlite3.connect(tmp / "content.db")
        cdb.executescript(
            "CREATE TABLE IF NOT EXISTS word_depth (item_key TEXT PRIMARY KEY, depth_band TEXT);"
            "CREATE TABLE IF NOT EXISTS contrast (id INTEGER PRIMARY KEY, cluster_key TEXT,"
            " item_key TEXT, note TEXT, members_json TEXT);")
        cdb.execute("INSERT OR REPLACE INTO word_depth VALUES ('word:casa:noun',?)", (band,))
        cdb.execute("INSERT INTO example (item_key,it,en,source,target_start,target_end,"
                    "max_rank) VALUES ('word:casa:noun','La casa è grande.','The house "
                    "is big.','kaikki',3,7,1)")
        cdb.commit(); cdb.close()

    def _produce_casa(self, client):
        r = walk_ramp(client)                      # first produce card, rank 1 = casa
        assert r["prompt"] == "house"
        client.post("/api/answer", json={"card_id": r["card_id"], "answer": "casa"})

    def _types(self, main):
        return {row[0] for row in main.progress().execute(
            "SELECT card_type FROM card WHERE item_key='word:casa:noun'")}

    def test_deep_word_mints_comprehend_and_apply(self, env):
        client, tmp, main = env
        self._seed(tmp, "deep")
        self._produce_casa(client)
        assert self._types(main) == {"produce_word", "comprehend", "apply"}

    def test_standard_word_mints_only_comprehend(self, env):
        client, tmp, main = env
        self._seed(tmp, "standard")
        self._produce_casa(client)
        assert self._types(main) == {"produce_word", "comprehend"}

    def test_quick_word_mints_nothing_extra(self, env):
        client, tmp, main = env
        self._seed(tmp, "quick")
        self._produce_casa(client)
        assert self._types(main) == {"produce_word"}

    def test_bare_deck_mints_nothing(self, env):
        # no word_depth table at all -> graceful, produce-only (today's behaviour)
        client, tmp, main = env
        self._produce_casa(client)
        assert self._types(main) == {"produce_word"}

    def test_comprehend_mc_grades_and_recurs(self, env):
        client, tmp, main = env
        self._seed(tmp, "standard")
        self._produce_casa(client)
        p = main.progress()
        cid = p.execute("SELECT id FROM card WHERE card_type='comprehend'").fetchone()[0]
        p.execute("UPDATE card SET due=datetime('now','-1 min') WHERE id=?", (cid,)); p.commit()
        r = client.get("/api/next").json()
        assert r["card_type"] == "comprehend" and "house" in r["options"]
        a = client.post("/api/answer", json={"card_id": cid, "answer": "house"}).json()
        assert a["passed"] and a["verdict"] == "correct"
        # a wrong pick fails
        p.execute("UPDATE card SET state=0, due=datetime('now','-1 min') WHERE id=?", (cid,)); p.commit()
        a2 = client.post("/api/answer", json={"card_id": cid, "answer": "coffee"}).json()
        assert not a2["passed"]


class TestStudyScreen:
    """The enriched MEET/study screen: the word shown in real example sentences
    (target span marked) + a confusable-contrast note. Degrades to the old
    gloss-only meet when the content.db has no example/contrast tables."""

    def test_meet_has_no_extras_on_a_bare_deck(self, env):
        client, _, _ = env
        r = client.get("/api/next").json()
        assert r["step"] == "meet"
        assert r.get("examples") == [] and r.get("confusable") is None

    def test_meet_shows_examples_and_contrast_when_present(self, env):
        client, tmp, main = env
        cdb = sqlite3.connect(tmp / "content.db")
        # `example` is in schema_content.sql; `contrast` self-creates in the
        # pipeline, so create it here.
        cdb.executescript("""
            CREATE TABLE IF NOT EXISTS contrast (id INTEGER PRIMARY KEY,
                cluster_key TEXT, item_key TEXT, note TEXT, members_json TEXT);
        """)
        cdb.execute("INSERT INTO example (item_key, it, en, source, target_start, "
                    "target_end, max_rank) VALUES ('word:casa:noun','La casa è "
                    "grande.','The house is big.','kaikki',3,7,1)")
        cdb.execute("INSERT INTO contrast (cluster_key, item_key, note, members_json) "
                    "VALUES ('casa|cosa','word:casa:noun','**casa** — house (una casa)"
                    "\n**cosa** — thing (una cosa)','[\"casa\",\"cosa\"]')")
        cdb.commit(); cdb.close()
        r = client.get("/api/next").json()
        assert r["step"] == "meet" and r["lemma"] == "casa"
        assert len(r["examples"]) == 1
        assert r["examples"][0]["it"] == "La casa è grande."
        assert r["examples"][0]["ts"] == 3 and r["examples"][0]["te"] == 7, \
            "target span must reach the JS so it can bold the word"
        assert r["confusable"] and "cosa" in r["confusable"], \
            "the blur-word contrast must reach the study screen"


class TestStepRegistry:
    """The step ORDER lives in one place now (onramp.STEPS_REGISTRY); the SQL
    CASE that interleaves the block derives from it instead of hardcoding it.
    These pin that they can't drift apart -- the silent-drift failure mode the
    registry exists to kill."""

    def test_steps_list_matches_registry(self, env):
        import onramp
        assert onramp.STEPS == [s.name for s in onramp.STEPS_REGISTRY] + ["done"]

    def test_case_sql_orders_by_registry(self, env):
        import onramp
        sql = onramp.step_case_sql()
        # the WHEN order must be exactly the registry order, each mapped to its rank
        for s in onramp.STEPS_REGISTRY:
            assert f"WHEN '{s.name}' THEN {s.order}" in sql
        assert sql.endswith(f"ELSE {len(onramp.STEPS_REGISTRY)} END")
        # a reordered registry must change the SQL (mutation-catch)
        ranks = [s.order for s in onramp.STEPS_REGISTRY]
        assert ranks == sorted(ranks), "registry not in ascending order"


class TestOnRamp:
    """The teaching ladder. Without it, first exposure to a word is a test he
    loses — fine for the testing effect, brutal fifty times on day one."""

    def test_new_word_is_taught_before_tested(self, env):
        client, _, _ = env
        r = client.get("/api/next").json()
        assert r["kind"] == "learn"
        assert r["step"] == "meet", "a brand-new word must not open as a test"
        assert r["lemma"] == "casa" and r["gloss"] == "house"

    def test_block_is_not_capped_by_the_daily_allowance(self, env, monkeypatch):
        # The daily new-word cap was removed -- a block is NOT throttled by the
        # allowance. Even with MAX_NEW_PER_DAY forced to 3, the first block still
        # gathers a full ONRAMP_BLOCK (here bounded only by the 4 fixture words).
        client, _, main = env
        import scheduler
        monkeypatch.setattr(scheduler, "MAX_NEW_PER_DAY", 3)
        client.get("/api/next")                       # triggers the first block
        rows = main.progress().execute(
            "SELECT COUNT(*) c FROM onramp WHERE item_key NOT LIKE 'conj:%'"
        ).fetchone()["c"]
        assert rows == min(scheduler.ONRAMP_BLOCK, 4), \
            f"block was throttled by the allowance: created {rows} rows"

    def test_block_is_met_together_then_steps_interleave(self, env):
        # New words come in a BLOCK: the whole block is MET before any word is
        # recognized, and recognized before any is assembled -- so producing a
        # word is separated from meeting it by the rest of the block (the whole
        # point of the change). Not four screens of one word back-to-back.
        client, _, _ = env
        seq, first = ramp_sequence(client)
        steps = [s for s, _ in seq]
        # the four fixture words are all met first
        assert steps[:4] == ["meet"] * 4, steps
        assert len({k for s, k in seq if s == "meet"}) == 4, "block didn't gather 4 words"
        # progression is monotonic: every meet precedes every recognize precedes
        # every assemble. That is the interleave.
        rank = {"meet": 0, "recognize": 1, "assemble": 2}
        ranks = [rank[s] for s in steps]
        assert ranks == sorted(ranks), f"steps not interleaved by progression: {steps}"
        # ...and only after the block ramps is the first real production card
        # served, in rank order (casa = house).
        assert first["kind"] == "new" and first["card_type"] == "produce_word"
        assert first["prompt"] == "house"

    def test_recognize_offers_real_distractors(self, env):
        # Target a noun (casa): distractors are same-POS, and the 4-word fixture
        # has only one verb, so a verb's recognize legitimately has no peers.
        client, _, _ = env
        r = advance_to_step(client, "recognize", want_key="word:casa:noun")
        assert r["gloss"] in r["options"]
        assert len(r["options"]) >= 2

    def test_wrong_recognize_repeats_the_step(self, env):
        client, _, _ = env
        r = advance_to_step(client, "recognize")
        out = client.post("/api/onramp",
                          json={"item_key": r["item_key"], "correct": False}).json()
        assert out["repeated"] and out["step"] == "recognize", \
            "waving a failed check through just moves the failure to the SRS card"

    def test_assemble_tiles_contain_the_answer_plus_decoys(self, env):
        client, _, _ = env
        r = advance_to_step(client, "assemble")
        answer = r["lemma"]
        tiles = list(r["tiles"])
        for ch in answer:
            assert ch in tiles, f"tile {ch!r} missing for {answer!r}"
        assert len(tiles) > len(answer), "decoys stop the tile count leaking the length"

    def test_imported_words_skip_teaching_but_not_testing(self, env):
        client, tmp, main = env
        p = main.progress()
        p.execute("INSERT INTO known_import (item_key, source, raw) "
                  "VALUES ('word:casa:noun','duolingo','casa')")
        p.commit()
        # casa is imported -> it must skip meet/recognize and only be ASSEMBLEd,
        # even though it's introduced alongside non-imported words in the block.
        seq, _ = ramp_sequence(client)
        casa_steps = [s for s, k in seq if k == "word:casa:noun"]
        assert casa_steps == ["assemble"], \
            f"an imported word must not be re-taught, got steps {casa_steps}"
        # ...but he still has to produce it. Met is not mastered: its ramp reaches
        # 'done', which is what mints the produce_word card.
        assert p.execute("SELECT step FROM onramp WHERE item_key='word:casa:noun'")\
                .fetchone()["step"] == "done"


class TestRampedWordIsNotStarved:
    """A word whose ramp is DONE but whose produce card wasn't minted must get
    that card AHEAD of due reviews. It used to be minted only by the new-word
    scan, which runs AFTER the review loop -- so whenever a review was due (an
    Again card from any wrong answer is due immediately) the mint was starved,
    the fully-taught word sat in limbo with no card, and seen/new_today froze at
    the last count. Found live: 5 words ramped, 0 produce cards, dashboard at 50."""

    def test_ramped_word_mints_its_card_before_a_due_review(self, env):
        client, tmp, main = env
        p = main.progress()
        # casa (rank 1): fully ramped, but NO produce card yet.
        p.execute("INSERT INTO onramp (item_key, step) VALUES ('word:casa:noun','done')")
        # caffè: a review that is due right now.
        p.execute("INSERT INTO card (item_key, card_type, state, stability, difficulty, due) "
                  "VALUES ('word:caffè:noun','produce_word',2,10,5,?)",
                  ("2020-01-01T00:00:00+00:00",))
        p.commit()
        r = client.get("/api/next").json()
        assert r["kind"] == "new" and r.get("prompt") == "house", \
            f"the ramped word was starved by the review: got {r.get('kind')}"
        assert p.execute("SELECT 1 FROM card WHERE item_key='word:casa:noun' "
                         "AND card_type='produce_word'").fetchone(), "card was not minted"

    def test_only_one_card_is_minted_at_a_time(self, env):
        # Two ramped-but-unminted words -> still only ONE unanswered card exists
        # (the single-orphan invariant); the second mints on the next tick.
        client, tmp, main = env
        p = main.progress()
        p.execute("INSERT INTO onramp (item_key, step) VALUES ('word:casa:noun','done')")
        p.execute("INSERT INTO onramp (item_key, step) VALUES ('word:caffè:noun','done')")
        p.commit()
        client.get("/api/next")
        orphans = p.execute("SELECT COUNT(*) c FROM card WHERE state=0 AND due IS NULL")\
                   .fetchone()["c"]
        assert orphans == 1, f"{orphans} unanswered cards -- should mint one at a time"


class TestQueueCannotLoseCards:
    """Two ways the queue silently ate cards. Both found by an adversarial audit,
    both invisible to the suite, both live in the running app."""

    def test_refresh_does_not_orphan_the_card_on_screen(self, env):
        # /api/next INSERTs the card before serving it (state=0, due=NULL).
        # The due query needs `due IS NOT NULL` and the new-word scan skips
        # anything already seen -- so an unanswered card was unreachable by
        # BOTH paths, forever. drill.html calls /api/next on every page load,
        # so one refresh = one word lost, starting with `essere` at rank #1.
        client, tmp, main = env
        first = walk_ramp(client)
        assert first["card_id"]
        for _ in range(3):                       # three refreshes, no answers
            again = walk_ramp(client)
            assert again["card_id"] == first["card_id"], "refresh orphaned the card"
        orphans = main.progress().execute(
            "SELECT COUNT(*) c FROM card WHERE state=0 AND due IS NULL").fetchone()["c"]
        assert orphans <= 1, f"{orphans} unreachable cards"

    def test_one_stale_key_does_not_starve_every_review(self, env):
        """A card whose lemma a rebuild dropped must not block the whole queue.

        _pick_next took `ORDER BY due LIMIT 1` and fell through to new-words if
        the lookup failed -- so it re-picked the same orphan forever and served
        ZERO reviews while the due counter climbed. apply_review drops ~500
        lemmas as normal workflow, so this was one rebuild away.
        """
        client, tmp, main = env
        p = main.progress()
        now = "2020-01-01T00:00:00+00:00"
        # one stale card (lemma not in the deck) + one healthy card, both due
        p.execute("INSERT INTO card (item_key, card_type, state, stability, difficulty, due) "
                  "VALUES ('word:GHOST:noun','produce_word',2,10,5,?)", (now,))
        p.execute("INSERT INTO card (item_key, card_type, state, stability, difficulty, due) "
                  "VALUES ('word:casa:noun','produce_word',2,10,5,?)",
                  ("2020-01-02T00:00:00+00:00",))
        p.commit()

        r = client.get("/api/next").json()
        assert r["kind"] == "review", f"stale key starved the queue: got {r['kind']}"
        assert r["prompt"] == "house", "should have skipped the ghost to the real card"
        # ...and the ghost is quarantined so it can't block again
        left = p.execute("SELECT COUNT(*) c FROM card WHERE item_key='word:GHOST:noun' "
                         "AND due IS NOT NULL").fetchone()["c"]
        assert left == 0, "the stale card is still due — it will block again"


def test_full_session(env):
    client, tmp, _ = env

    r = walk_ramp(client)
    assert r["kind"] == "new"
    assert r["prompt"] == "house"          # EN -> IT: the prompt is English
    assert r["rank"] == 1
    assert r["hint"] == "c···"             # first letter + length, not the answer

    a = client.post("/api/answer", json={"card_id": r["card_id"], "answer": "casa"}).json()
    assert a["passed"] and a["verdict"] == "correct"

    # accents forgiven
    r = walk_ramp(client)
    assert r["prompt"] == "coffee"
    a = client.post("/api/answer", json={"card_id": r["card_id"], "answer": "caffe"}).json()
    assert a["passed"], "a missing grave must not fail him"
    assert a["verdict"] == "correct_accent"
    assert a["correction"] == "caffè"

    # wrong word, not a typo
    r = walk_ramp(client)
    assert r["prompt"] == "to go"
    a = client.post("/api/answer", json={"card_id": r["card_id"], "answer": "andata"}).json()
    assert not a["passed"]

    st = client.get("/api/stats").json()
    assert st["seen"] == 3
    assert st["new_today"] == 3
    assert st["productive"] == 0, "nothing is mature after one review"


def test_hint_marks_unlearned(env):
    client, tmp, main = env
    r = walk_ramp(client)
    a = client.post("/api/answer", json={
        "card_id": r["card_id"], "answer": "casa", "used_hint": True,
    }).json()
    assert a["passed"], "the answer was still right"
    p = main.progress()
    rating = p.execute("SELECT rating FROM review ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert rating == 1, "reaching for the hint must re-drill it (Again) even when correct"


def test_override_rewinds_exactly(env):
    client, tmp, main = env
    r = walk_ramp(client)
    cid = r["card_id"]
    client.post("/api/answer", json={"card_id": cid, "answer": "cosa"})  # wrong word

    p = main.progress()
    after_fail = p.execute("SELECT difficulty FROM card WHERE id=?", (cid,)).fetchone()[0]

    ov = client.post("/api/override", json={"card_id": cid})
    assert ov.status_code == 200
    after_ov = p.execute("SELECT difficulty FROM card WHERE id=?", (cid,)).fetchone()[0]
    assert after_ov < after_fail, "override must rewind the penalty, not stack on top of it"

    # The rating is re-folded to Good, but the grader's ORIGINAL verdict must
    # survive -- overwriting it destroys the one record of what the grader got
    # wrong, on exactly the rows a later pass most wants to mine.
    v = p.execute("SELECT verdict, rating, overridden FROM review ORDER BY id DESC LIMIT 1").fetchone()
    assert v["rating"] == 3, "override re-folds to Good"
    assert v["overridden"] == 1, "the retraction must be flagged"
    assert v["verdict"] == "wrong_word", \
        f"the grader's original verdict must survive the override, got {v['verdict']!r}"

    assert client.post("/api/override", json={"card_id": cid}).status_code == 400


def test_state_survives_restart(env):
    client, tmp, main = env
    r = walk_ramp(client)
    client.post("/api/answer", json={"card_id": r["card_id"], "answer": "casa"})

    import importlib
    import sys
    for m in ["main", "db"]:
        sys.modules.pop(m, None)
    import main as main2
    from fastapi.testclient import TestClient

    c2 = TestClient(main2.app)
    st = c2.get("/api/stats").json()
    assert st["seen"] == 1, "SRS state must survive a service restart"
    assert st["new_today"] == 1


def test_pipeline_rebuild_cannot_touch_progress(env):
    """The load-bearing property of the two-database split."""
    client, tmp, main = env
    r = walk_ramp(client)
    client.post("/api/answer", json={"card_id": r["card_id"], "answer": "casa"})
    before = main.progress().execute("SELECT COUNT(*) FROM card").fetchone()[0]
    assert before == 1

    # Simulate a pipeline re-run: content.db is dropped and rebuilt from scratch.
    (tmp / "content.db").unlink()
    c = sqlite3.connect(tmp / "content.db")
    c.executescript(SCHEMA_CONTENT)
    # ...and ids come back DIFFERENT, which is exactly why cards key on strings.
    c.execute(
        "INSERT INTO word (id, item_key, rank, lemma, pos, gloss, glosses_json, count) "
        "VALUES (999,'word:casa:noun',1,'casa','noun','house','[\"house\"]',100)"
    )
    c.commit()
    c.close()

    after = main.progress().execute("SELECT COUNT(*) FROM card").fetchone()[0]
    assert after == before, "a content rebuild must never touch progress.db"

    key = main.progress().execute("SELECT item_key FROM card").fetchone()[0]
    assert key == "word:casa:noun", "the stable key still resolves despite the id change"


def test_content_rebuild_is_picked_up_without_restart(env):
    """merge.py unlinks and recreates content.db.

    A cached connection would stay pinned to the deleted inode and serve the
    OLD deck indefinitely -- no error, no crash, just silently stale content
    for as long as the service happens to be up. This bit for real: `avere`
    kept showing a fixed-and-rebuilt gloss's old text until the server was
    bounced.
    """
    client, tmp, main = env
    assert client.get("/health").json()["words"] == 4

    (tmp / "content.db").unlink()
    c = sqlite3.connect(tmp / "content.db")
    c.executescript(SCHEMA_CONTENT)
    c.execute(
        "INSERT INTO word (item_key, rank, lemma, pos, gloss, glosses_json, count) "
        "VALUES ('word:nuovo:adj',1,'nuovo','adj','new','[\"new\"]',100)"
    )
    c.execute("INSERT INTO lexicon (word) VALUES ('nuovo')")
    c.commit()
    c.close()

    assert client.get("/health").json()["words"] == 1, "rebuild must be visible without a restart"
    assert walk_ramp(client)["prompt"] == "new"
    assert "nuovo" in main.lexicon(), "the stale lexicon must be dropped with the connection"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))
