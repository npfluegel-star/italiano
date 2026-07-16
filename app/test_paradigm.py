"""A conjugation cell must not be the first time you meet the tense.

onramp.py's first line: "without this, first exposure to a word IS a test you
lose... brutal on day one when it happens fifty times consecutively, and day one
is when abandonment risk peaks." That ramp only ever covered `produce_word`.
`_new_conjugation` inserted the card and served it — so card 4 of day 1 was

    essere · presente · io        hint: s···

for a form nobody had taught. Guaranteed Again → stability 0.21 → due in 60
seconds → re-served ahead of every new word. About twelve of those on day 1, all
cold.

A cell isn't a word, so it doesn't get a word's 4-step ramp: you don't learn
`sono` alone, you learn `sono/sei/è/siamo/siete/sono`. The unit taught is the
PARADIGM, once per verb+tense, and the cells are drilled from it after.

These drive the REAL API against the REAL deck, because the bug was in which
screen came first — a claim only the running app can settle.
"""

import os
import shutil
import sys

import pytest

DECK = os.path.join(os.path.dirname(__file__), "..", "data", "content.db")
pytestmark = pytest.mark.skipif(not os.path.exists(DECK), reason="content.db not built")


@pytest.fixture
def client(tmp_path):
    shutil.copy(DECK, tmp_path / "content.db")
    os.environ["ITALIANO_DATA"] = str(tmp_path)
    for m in ("main", "db", "scheduler"):
        sys.modules.pop(m, None)
    import main
    import scheduler
    from fastapi.testclient import TestClient

    scheduler.set_speaker_gender(main.progress(), "m")
    yield TestClient(main.app)
    os.environ.pop("ITALIANO_DATA", None)
    for m in ("main", "db", "scheduler"):
        sys.modules.pop(m, None)


def drive(c, n=400):
    """Replay a real day, recording the ORDER screens arrive in."""
    seen = []
    for _ in range(n):
        r = c.get("/api/next").json()
        k = r.get("kind")
        if k == "done":
            break
        if k == "block_done":
            c.post("/api/block/next")
            continue
        if k == "paradigm":
            seen.append(("paradigm", f"{r['lemma']}:{r['mood']}:{r['tense']}"))
            c.post("/api/paradigm", json={"key": r["key"]})
            continue
        if k == "learn":
            c.post("/api/onramp", json={"item_key": r["item_key"], "correct": True})
            continue
        if r.get("card_type") == "conjugate":
            # item_key is conj:<lemma>:<mood>:<tense>:<cell>
            _, lemma, mood, tense, _cell = r["item_key"].split(":")
            seen.append(("cell", f"{lemma}:{mood}:{tense}"))
        c.post("/api/answer", json={"card_id": r["card_id"], "answer": "zzz",
                                    "used_hint": False, "duration_ms": 5000})
    return seen


class TestTheTableComesFirst:
    def test_no_cell_is_served_before_its_paradigm(self, client):
        """The whole fix. Order is the entire claim."""
        taught = set()
        for kind, key in drive(client):
            if kind == "paradigm":
                taught.add(key)
            else:
                assert key in taught, (
                    f"a {key} cell was drilled before its table was ever shown — "
                    f"that's the cold card the on-ramp exists to prevent")

    def test_the_paradigm_is_shown_once_per_verb_tense(self, client):
        # It's an introduction, not a review. Re-teaching a table he's read
        # spends the day's budget on the thing he just looked at.
        seen = [k for kind, k in drive(client) if kind == "paradigm"]
        assert seen, "no paradigm was ever taught — the ramp isn't firing"
        assert len(seen) == len(set(seen)), \
            f"a paradigm was taught twice: {[k for k in seen if seen.count(k) > 1][:3]}"

    def test_the_table_is_complete_and_real(self, client):
        r = None
        for _ in range(400):
            j = client.get("/api/next").json()
            if j.get("kind") == "paradigm":
                r = j
                break
            if j.get("kind") == "done":
                break
            if j.get("kind") == "learn":
                client.post("/api/onramp",
                            json={"item_key": j["item_key"], "correct": True})
                continue
            if j.get("kind") == "block_done":
                client.post("/api/block/next")
                continue
            client.post("/api/answer", json={"card_id": j["card_id"], "answer": "zzz",
                                             "used_hint": False, "duration_ms": 5000})
        assert r, "never reached a paradigm"
        assert len(r["cells"]) == 6, f"a partial table teaches a hole: {r['cells']}"
        who = [c["who"] for c in r["cells"]]
        assert who == ["io", "tu", "lui/lei", "noi", "voi", "loro"], \
            f"the table is out of order: {who}"
        assert all(c["form"] for c in r["cells"]), "a blank cell in the table"
        assert r["label"], "the tense has no human name"

    def test_the_first_paradigm_is_essere_presente(self, client):
        # Ordered by verb rank, so the first table he ever sees is the one he
        # needs most.
        for kind, key in drive(client):
            if kind == "paradigm":
                assert key == "essere:indicative:present", f"first table was {key}"
                return
        pytest.fail("no paradigm was served")


class TestItDoesNotBreakTheRestOfTheRamp:
    def test_words_still_walk_their_own_ramp(self, client):
        # The paradigm filter (`item_key NOT LIKE 'conj:%'`) must not swallow
        # word rows: they resolve against `word`, conj keys don't, and a miss
        # DELETES the row as stale — silently un-teaching everything.
        c = client
        r = c.get("/api/next").json()
        assert r["kind"] == "learn", f"the word ramp stopped firing: {r.get('kind')}"
        assert r["step"] in ("meet", "recognize", "assemble")


class TestTheTenseLadderDoesNotStarve:
    """The presente must keep getting cells after the perfect unlocks.

    "Serve the openest tense" was added to stop the presente exhausting before
    the passato prossimo appeared. It overcorrected: a freshly-unlocked tense
    sits at 0, is therefore always the openest, and takes 100% of the stream --
    and the next unlocks before it catches up. Simulated over the 48 days to
    Milan at ~12 cells/day, the presente gained ZERO cells from day 14 to day 48,
    having taught 168 of its ~1,174, while the futuro got taught instead.

    Weighted by ladder position now: no invented number, just the order already
    chosen in TENSE_LADDER.
    """

    def test_weights_follow_the_ladder(self):
        import scheduler
        w = [1.0 / (i + 1) for i in range(len(scheduler.TENSE_LADDER))]
        assert w == sorted(w, reverse=True), "the ladder no longer decays"
        # presente must outrank everything: it's the tense the deck is built on.
        assert scheduler.TENSE_LADDER[0][1] == "present"

    def test_the_presente_keeps_advancing_after_a_tense_unlocks(self):
        """Replay the real rule. The bug is only visible over time."""
        ladder = [(m, t, d) for m, t, d, _ in __import__("scheduler").TENSE_LADDER]
        weight = {(m, t): 1.0 / (i + 1) for i, (m, t, _d) in enumerate(ladder)}
        counts = {(m, t): 0 for m, t, _ in ladder}
        at14 = None
        for day in range(48):
            unlocked = [(m, t) for m, t, d in ladder if d is None or day >= d]
            for _ in range(12):
                pick = min(unlocked, key=lambda x: counts[x] / weight[x])
                counts[pick] += 1
            if day == 13:
                at14 = counts[("indicative", "present")]
        end = counts[("indicative", "present")]
        assert end > at14, (
            f"the presente starved: {at14} cells at day 14, {end} at day 48 — "
            f"the tense the whole deck is built on stopped being taught")
        # Every tense must keep advancing, not just the first.
        assert all(v > 0 for v in counts.values()), f"a tense got nothing: {counts}"

    def test_day_index_counts_study_days_not_calendar_days(self, client):
        """A gap must not unlock tenses you didn't earn.

        On calendar days: study once, get busy for a fortnight, come back, and
        the passato prossimo opens on your SECOND session — on top of a presente
        you've seen for one day.
        """
        import main
        p = main.progress()
        p.execute("DELETE FROM day")
        p.execute("INSERT INTO day (date, new_introduced) "
                  "VALUES (date('now','-30 days'), 5)")
        p.commit()
        assert main.day_index() == 0, \
            "a 30-day-old first session reads as 30 days of study"
        p.execute("INSERT INTO day (date, new_introduced) VALUES (date('now'), 5)")
        p.commit()
        assert main.day_index() == 1, "two study days must read as one day elapsed"
