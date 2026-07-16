"""Tests for the Milan Set held-out readiness metric.

The failure mode of this whole project is SILENT bugs -- green code that's
subtly wrong -- so every assertion here is paired (in the report, and in spirit)
with a check that it FAILS when the behavior is broken. The mutation checks are
the point: an assertion that can't fail proves nothing.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import db  # noqa: E402
import milan_set  # noqa: E402
from grading import Verdict  # noqa: E402


# --------------------------------------------------------------------------- #
# Selection: deterministic, exactly 100, and the committed file is faithful.
# --------------------------------------------------------------------------- #

def _fake_content(ens):
    """An in-memory content.db with just the `sentence` columns we key on."""
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute(
        "CREATE TABLE sentence (id INTEGER PRIMARY KEY, item_key TEXT, "
        "kind TEXT, it TEXT, en TEXT)"
    )
    for i, (en, it) in enumerate(ens, start=1):
        c.execute(
            "INSERT INTO sentence (id, item_key, kind, it, en) VALUES (?,?,?,?,?)",
            (i, f"word:w{i}:noun", "practical", it, en),
        )
    c.commit()
    return c


def test_select_keys_is_deterministic():
    ens = [(f"prompt number {i}", f"frase {i}") for i in range(500)]
    c = _fake_content(ens)
    first = milan_set.select_keys(c)
    second = milan_set.select_keys(c)
    assert first == second
    assert len(first) == 100
    # Order-independent: shuffling the DB row order must not change the set,
    # because selection is keyed on sha1(en), not on id or scan order.
    c2 = _fake_content(list(reversed(ens)))
    assert set(milan_set.select_keys(c2)) == set(first)


def test_select_keys_matches_sha1_rule():
    """The rule really is 'first 100 by sha1 hexdigest' -- not just 'some 100'."""
    import hashlib
    ens = [(f"prompt number {i}", f"frase {i}") for i in range(500)]
    c = _fake_content(ens)
    got = milan_set.select_keys(c)
    expected = sorted(
        (en for en, _ in ens),
        key=lambda e: hashlib.sha1(e.encode("utf-8")).hexdigest(),
    )[:100]
    assert got == expected


def test_committed_file_matches_select_keys_on_real_content():
    """The committed txt is exactly what select_keys produces on the real deck.

    This is the reproducibility guarantee: the blob is auditable, not magic.
    """
    content_db = db.CONTENT_DB
    if not content_db.exists():
        pytest.skip("content.db not present")
    c = db.connect_content()
    fresh = milan_set.select_keys(c)
    committed = [
        line for line in milan_set.KEYS_FILE.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert committed == fresh
    assert len(committed) == 100


def test_exactly_100_held_out_and_deck_stays_drillable():
    content_db = db.CONTENT_DB
    if not content_db.exists():
        pytest.skip("content.db not present")
    keys = milan_set.held_out_keys()
    assert len(keys) == 100
    c = db.connect_content()
    total = c.execute("SELECT COUNT(*) FROM sentence").fetchone()[0]
    qs = ",".join("?" * len(keys))
    excluded = c.execute(
        f"SELECT COUNT(*) FROM sentence WHERE en IN ({qs})", tuple(keys)
    ).fetchone()[0]
    # ~1,199 remain drillable (1299 - 100). Duplicate-en prompts could push
    # `excluded` slightly above 100, so assert the floor that matters: the vast
    # majority of the deck is still trainable.
    assert total - excluded >= 1190
    assert excluded >= 100


# --------------------------------------------------------------------------- #
# Exclusion: a held-out sentence is NEVER introduced into the SRS rotation.
# Drives the real main.py _new_sentence choke point.
# --------------------------------------------------------------------------- #

def test_held_out_sentence_never_introduced(tmp_path, monkeypatch):
    """A matured word whose only sentence is held out yields no new card.

    This exercises the exact code path main.py uses to mint sentence cards.
    """
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
    for m in ["db", "main", "milan_set"]:
        sys.modules.pop(m, None)
    import milan_set as ms
    import main  # noqa: F401

    held = "THIS EXACT PROMPT IS HELD OUT FOR THE TEST"
    other = "this prompt is fine to drill"

    # Force a known held-out set regardless of the committed file.
    import main as main_mod
    main_mod._milan_held_out = {held}

    # content.db stand-in with two sentences on the same matured word: one held
    # out, one not.
    content = sqlite3.connect(":memory:")
    content.row_factory = sqlite3.Row
    content.execute(
        "CREATE TABLE word (item_key TEXT PRIMARY KEY, rank INTEGER, lemma TEXT)"
    )
    content.execute(
        "CREATE TABLE sentence (id INTEGER PRIMARY KEY, item_key TEXT, "
        "kind TEXT, it TEXT, en TEXT, focus TEXT)"
    )
    content.execute("INSERT INTO word VALUES ('word:mangiare:verb', 1, 'mangiare')")
    content.execute(
        "INSERT INTO sentence VALUES (1,'word:mangiare:verb','practical','Mangio.',?, NULL)",
        (held,),
    )
    content.execute(
        "INSERT INTO sentence VALUES (2,'word:mangiare:verb','practical','Mangio ora.',?, NULL)",
        (other,),
    )
    content.commit()

    # progress.db with a matured production card for the word, so it's eligible.
    prog = main_mod.progress()
    prog.execute(
        "INSERT INTO card (item_key, card_type, state, stability) "
        "VALUES ('word:mangiare:verb', 'produce_word', 2, 9999)"
    )
    prog.commit()

    card, r, kind = main_mod._new_sentence(prog, content)
    # It must pick the NON-held-out sentence, never the held-out one.
    assert r is not None
    assert r["en"] == other
    assert r["id"] == 2

    # Now hold out BOTH: nothing should be introducible.
    prog.execute("DELETE FROM card WHERE card_type='produce_sentence'")
    prog.commit()
    main_mod._milan_held_out = {held, other}
    card2, r2, kind2 = main_mod._new_sentence(prog, content)
    assert card2 is None and r2 is None


# --------------------------------------------------------------------------- #
# Results storage + readiness. clean_pct is the inflation guard.
# --------------------------------------------------------------------------- #

def _progress(tmp_path, monkeypatch):
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
    for m in ["db", "main"]:
        sys.modules.pop(m, None)
    import db as db_mod
    return db_mod.connect_progress()


def test_record_result_sets_clean_flag_correctly(tmp_path, monkeypatch):
    p = _progress(tmp_path, monkeypatch)
    cases = [
        (Verdict.CORRECT, 1),
        (Verdict.CORRECT_ACCENT, 1),
        (Verdict.CORRECT_TYPO, 0),   # passes the scheduler, NOT clean
        (Verdict.WRONG_WORD, 0),
        (Verdict.WRONG, 0),
    ]
    for i, (v, _) in enumerate(cases):
        milan_set.record_result(p, f"k{i}", v, 1000, "s1")
    rows = {r["verdict"]: r["clean"] for r in p.execute(
        "SELECT verdict, clean FROM milan_result")}
    for v, expected_clean in cases:
        assert rows[v.value] == expected_clean, f"{v} clean should be {expected_clean}"


def test_readiness_clean_pct_counts_only_clean(tmp_path, monkeypatch):
    """clean_pct = correct/correct_accent only. correct_typo must NOT count.

    Mutation target: this is the inflation guard. If the clean rule is widened
    to include correct_typo, clean_pct jumps from 50 to 75 and this fails.
    """
    p = _progress(tmp_path, monkeypatch)
    verdicts = [
        Verdict.CORRECT,        # clean
        Verdict.CORRECT_ACCENT, # clean
        Verdict.CORRECT_TYPO,   # passes but NOT clean
        Verdict.WRONG,          # not clean
    ]
    for i, v in enumerate(verdicts):
        milan_set.record_result(p, f"k{i}", v, 1000, "sess")
    rd = milan_set.readiness(p, "sess")
    assert rd["n"] == 4
    # 2 of 4 are clean. If correct_typo wrongly counted, this would be 75.
    assert rd["clean_pct"] == 50.0


def test_readiness_median_latency(tmp_path, monkeypatch):
    p = _progress(tmp_path, monkeypatch)
    # Durations 100, 200, 300, 400, 500 -> median 300. An odd count so the
    # median is an actual data point, and unsorted insert order to prove we sort.
    for i, d in enumerate([300, 100, 500, 200, 400]):
        milan_set.record_result(p, f"k{i}", Verdict.CORRECT, d, "lat")
    rd = milan_set.readiness(p, "lat")
    assert rd["median_latency_ms"] == 300
    assert rd["n"] == 5

    # Even count -> mean of the two middle values.
    p.execute("DELETE FROM milan_result")
    p.commit()
    for i, d in enumerate([100, 200, 300, 400]):
        milan_set.record_result(p, f"e{i}", Verdict.CORRECT, d, "even")
    rd2 = milan_set.readiness(p, "even")
    assert rd2["median_latency_ms"] == 250  # (200+300)/2


def test_readiness_defaults_to_latest_session(tmp_path, monkeypatch):
    p = _progress(tmp_path, monkeypatch)
    # Older session: all clean. Newer: none clean. Latest must win.
    p.execute(
        "INSERT INTO milan_result (sentence_key, ts, session, verdict, clean, duration_ms) "
        "VALUES ('a','2026-07-01 10:00:00','old','correct',1,100)")
    p.execute(
        "INSERT INTO milan_result (sentence_key, ts, session, verdict, clean, duration_ms) "
        "VALUES ('b','2026-07-08 10:00:00','new','wrong',0,900)")
    p.commit()
    rd = milan_set.readiness(p)  # no session -> latest
    assert rd["n"] == 1
    assert rd["clean_pct"] == 0.0  # the NEW session, not the old clean one


def test_readiness_empty_is_safe(tmp_path, monkeypatch):
    p = _progress(tmp_path, monkeypatch)
    rd = milan_set.readiness(p)
    assert rd == {"clean_pct": None, "median_latency_ms": None, "n": 0, "enough": False}


def test_migration_creates_table_idempotently(tmp_path, monkeypatch):
    """connect_progress twice must not error and must leave milan_result usable."""
    monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
    for m in ["db", "main"]:
        sys.modules.pop(m, None)
    import db as db_mod
    p1 = db_mod.connect_progress()
    cols = {r["name"] for r in p1.execute("PRAGMA table_info(milan_result)")}
    assert {"sentence_key", "session", "verdict", "clean", "duration_ms"} <= cols
    p1.close()
    # Reconnect: schema executescript + _migrate must both be no-ops here.
    p2 = db_mod.connect_progress()
    p2.execute("INSERT INTO milan_result (sentence_key, session, verdict, clean) "
               "VALUES ('x','s','correct',1)")
    p2.commit()
    assert p2.execute("SELECT COUNT(*) FROM milan_result").fetchone()[0] == 1
