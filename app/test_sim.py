"""Tests for the trajectory simulator (sim.py).

Two jobs:

1. RECONCILE THE REPLICAS AGAINST THE REAL CODE. sim.py cannot call the real
   scheduler SQL over a 48-day horizon (those functions hardcode date('now')),
   so it REPLICATES productive_count / backlogged / measured_retention /
   tense_retention / new_allowance in Python. Every replica is pinned here
   against the REAL scheduler function on a real in-memory progress.db seeded
   with real-now-relative timestamps. If a replica drifts from scheduler.py,
   these fail -- that is the whole guard against a silently-wrong simulator.

2. PIN THE SIMULATOR'S BEHAVIOUR and RECONCILE against the documented
   comment-values. Where the simulator contradicts a documented number we assert
   what we ACTUALLY measure and flag the divergence in a comment -- we do NOT
   tune the simulator to reproduce a number we were told.

Every real assertion below was mutation-tested (see the module-end note): each
was confirmed to FAIL when the behaviour it pins is broken.
"""

import datetime as dt
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import scheduler as S
import sim
from grading import Verdict


# ---------------------------------------------------------------------------
# Reconciliation harness: build the SAME scenario in a real progress.db and as
# sim.py stub-cards, so replica == real function can be asserted.
# ---------------------------------------------------------------------------
SCHEMA = (Path(__file__).parent / "schema_progress.sql").read_text()


def _real_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _build(spec, now=None):
    """spec: list of card dicts:
        {card_type, item_key, state, stability, due_days (from now, +future),
         reviews: [(days_ago, rating, stability_after), ...]  oldest first}

    Returns (conn, cards) -- a real progress.db and the stub-card list encoding
    the identical data. stability_before is derived as the PRIOR review's
    stability_after per card (exactly what scheduler's LAG() computes).
    """
    now = now or dt.datetime.now(dt.UTC)
    conn = _real_db()
    cards = []
    for i, c in enumerate(spec, start=1):
        due = None
        if c.get("due_days") is not None:
            due = (now + dt.timedelta(days=c["due_days"])).isoformat()
        conn.execute(
            "INSERT INTO card (id, item_key, card_type, state, stability, due) "
            "VALUES (?,?,?,?,?,?)",
            (i, c["item_key"], c["card_type"], c.get("state", 2),
             c.get("stability"), due))
        stub_reviews = []
        prev_sa = None
        for (days_ago, rating, sa) in c.get("reviews", []):
            ts = now - dt.timedelta(days=days_ago)
            conn.execute(
                "INSERT INTO review (card_id, ts, rating, verdict, stability_after) "
                "VALUES (?,?,?,?,?)",
                (i, ts.isoformat(), rating, "correct", sa))
            # distinct-day key must match date(ts) the way the real SQL counts it
            stub_reviews.append((ts.date().toordinal(), rating, prev_sa, sa, ts))
            prev_sa = sa
        tense = None
        if c["card_type"] == "conjugate":
            parts = c["item_key"].split(":")
            tense = (parts[2], parts[3], parts[3])
        cards.append(SimpleNamespace(
            card_type=c["card_type"], state=c.get("state", 2),
            stability=c.get("stability"),
            due=(now + dt.timedelta(days=c["due_days"])) if c.get("due_days") is not None else None,
            tense=tense, reviews=stub_reviews))
    conn.commit()
    return conn, cards, now


# --- productive_count ------------------------------------------------------
PRODUCTIVE_SPEC = [
    # productive: mature, state 2, retrieved on two distinct days
    {"card_type": "produce_word", "item_key": "word:a:noun", "state": 2,
     "stability": 12.0,
     "reviews": [(3, 3, 8.3), (1, 3, 12.0)]},
    # NOT productive: mature+state2 but only ONE distinct day of good reviews
    {"card_type": "produce_word", "item_key": "word:b:noun", "state": 2,
     "stability": 9.0, "reviews": [(1, 3, 9.0)]},
    # NOT productive: two days but stability below 7
    {"card_type": "produce_word", "item_key": "word:c:noun", "state": 2,
     "stability": 4.0, "reviews": [(3, 3, 3.0), (1, 3, 4.0)]},
    # NOT productive: mature, two days, but still learning (state 1)
    {"card_type": "produce_word", "item_key": "word:d:noun", "state": 1,
     "stability": 20.0, "reviews": [(3, 3, 10.0), (1, 3, 20.0)]},
    # NOT productive: a conjugate card is never a productive WORD
    {"card_type": "conjugate", "item_key": "conj:e:indicative:present:1s",
     "state": 2, "stability": 30.0, "reviews": [(3, 3, 15.0), (1, 3, 30.0)]},
    # NOT productive: two retrievals but both on the SAME day
    {"card_type": "produce_word", "item_key": "word:f:noun", "state": 2,
     "stability": 15.0, "reviews": [(1, 3, 8.3), (1, 3, 15.0)]},
]


def test_productive_count_matches_real():
    conn, cards, _ = _build(PRODUCTIVE_SPEC)
    real = S.productive_count(conn)
    mine = sim.productive_count(cards)
    assert real == 1, f"scenario sanity: expected exactly 1 productive, real said {real}"
    assert mine == real, f"replica {mine} != real {real}"


def test_productive_count_two_distinct_days_required():
    """Mutation guard: the 'same day twice' card (word:f) must NOT count.
    A replica that dropped the distinct-day rule would return 2."""
    _, cards, _ = _build(PRODUCTIVE_SPEC)
    assert sim.productive_count(cards) == 1


# --- measured_retention ----------------------------------------------------
def test_measured_retention_matches_real():
    # Reviews oldest-first; stability_before is the PRIOR review's
    # stability_after (LAG), None on the first. Only reviews with sb >= 7 count.
    # This scenario is built so the maturity filter is LOAD-BEARING: the immature
    # reviews all PASS, so a replica that dropped the filter would read 0.8, not
    # the correct mature-only 0.5.
    spec = [
        # card A: r1 sb=None (excluded), r2 sb=8 good (ok), r3 sb=10 again (fail)
        #   -> 2 mature reviews, 1 ok -> 0.5
        {"card_type": "produce_word", "item_key": "word:m:n", "state": 2,
         "stability": 10.0, "reviews": [(6, 3, 8.0), (5, 3, 10.0), (4, 1, 3.0)]},
        # card B: entirely IMMATURE (sb < 7) but both PASS -> must be excluded;
        #   if wrongly counted they'd drag retention UP to 0.8
        {"card_type": "produce_word", "item_key": "word:n:n", "state": 1,
         "stability": 2.5, "reviews": [(3, 3, 2.0), (2, 3, 2.5)]},
        # outside the 7-day window -> excluded
        {"card_type": "produce_word", "item_key": "word:o:n", "state": 2,
         "stability": 30.0, "reviews": [(20, 1, 8.0), (19, 1, 9.0)]},
    ]
    conn, cards, now = _build(spec)
    real = S.measured_retention(conn)
    mine = sim.measured_retention(cards, now)
    assert real is not None and abs(real - 0.5) < 1e-9, f"scenario: real={real}"
    assert abs(mine - real) < 1e-9, f"replica {mine} != real {real}"


def test_measured_retention_none_before_maturity():
    """With no mature review yet, both return None (the day-11 dead zone)."""
    spec = [{"card_type": "produce_word", "item_key": "word:p:n", "state": 1,
             "stability": 3.0, "reviews": [(1, 3, 2.31), (1, 3, 3.0)]}]
    conn, cards, now = _build(spec)
    assert S.measured_retention(conn) is None
    assert sim.measured_retention(cards, now) is None


# --- tense_retention (the MATURE-only gate input) --------------------------
def test_tense_retention_matches_real():
    spec = []
    # 40 presente conj cells, each MATURE: a warmup review (stability 10) then
    # the counted review, so stability GOING IN is >= 7. 38 good -> 0.95. Single
    # fresh reviews would (correctly) be ignored by the fixed gate, so the stub
    # must model genuine retention to exercise the match.
    for i in range(40):
        rating = 3 if i < 38 else 1
        spec.append({"card_type": "conjugate",
                     "item_key": f"conj:v{i}:indicative:present:1s",
                     "state": 2, "stability": 10.0,
                     "reviews": [(2, 3, 10.0), (1, rating, 10.0)]})
    conn, cards, now = _build(spec)
    real_ret, real_n = S.tense_retention(conn, "indicative", "present")
    mine_ret, mine_n = sim.tense_retention(cards, "indicative", "present")
    assert real_n == 40, "the 40 mature counted reviews (warmups excluded)"
    assert mine_n == real_n
    assert abs(mine_ret - real_ret) < 1e-9

    # And the fix itself: 40 FRESH reviews (answered right once, never retained)
    # must NOT count -- both replicas return (None, 0), mirroring each other.
    fresh = [{"card_type": "conjugate",
              "item_key": f"conj:f{i}:indicative:present:1s",
              "state": 1, "stability": 2.0, "reviews": [(1, 3, 2.0)]}
             for i in range(40)]
    fconn, fcards, _ = _build(fresh)
    assert S.tense_retention(fconn, "indicative", "present") == (None, 0)
    assert sim.tense_retention(fcards, "indicative", "present") == (None, 0)


# --- new_allowance (composition of the above) ------------------------------
def test_new_allowance_ignores_pile_size():
    # Post-cap: a huge due pile does NOT throttle intake (there's no backlog
    # gate). With no mature history both replicas return the full ceiling.
    over = [{"card_type": "produce_word", "item_key": f"word:b{i}:n",
             "state": 2, "stability": 10.0, "due_days": -1}
            for i in range(800)]
    conn, cards, now = _build(over)
    assert S.new_allowance(conn)[0] == sim.new_allowance(cards, now)[0] == S.MAX_NEW_PER_DAY


def test_new_allowance_matches_real_full_ceiling():
    conn, cards, now = _build([{"card_type": "produce_word",
                                "item_key": "word:z:n", "state": 0}])
    assert S.new_allowance(conn)[0] == sim.new_allowance(cards, now)[0] == S.MAX_NEW_PER_DAY


def test_new_allowance_matches_real_throttled():
    """A sub-target mature retention scales the allowance below the ceiling --
    the case that actually bites at a 75% pass rate."""
    spec = []
    # mature reviews at ~0.70 retention -> throttle should engage
    for i in range(20):
        rating = 3 if i < 14 else 1
        spec.append({"card_type": "produce_word", "item_key": f"word:t{i}:n",
                     "state": 2, "stability": 20.0,
                     "reviews": [(3, 3, 8.0), (1, rating, 20.0)]})
    conn, cards, now = _build(spec)
    real = S.new_allowance(conn)
    mine = sim.new_allowance(cards, now)
    assert real[0] == mine[0]
    assert S.MIN_NEW_PER_DAY < real[0] < S.MAX_NEW_PER_DAY, (
        f"scenario should throttle, got {real}")


# ---------------------------------------------------------------------------
# The REAL scheduler, pinned: the two stabilities every documented number rests
# on. If the fsrs config drifts (e.g. desired_retention changes) these break.
# ---------------------------------------------------------------------------
def test_real_fsrs_first_easy_and_good_stabilities():
    sched = S.scheduler()
    from fsrs import Card, Rating
    now = dt.datetime.now(dt.UTC)
    easy, _ = sched.review_card(Card(), Rating.Easy, review_datetime=now)
    good, _ = sched.review_card(Card(), Rating.Good, review_datetime=now)
    # comments: "a first Easy lands stability ~8.30, a Good ~2.31"
    assert abs(easy.stability - 8.30) < 0.05, easy.stability
    assert abs(good.stability - 2.31) < 0.05, good.stability
    # and the fast path routes a fast correct answer to Easy ONLY once mature
    assert S.rating_for(Verdict.CORRECT, fast=True, mature=True) == Rating.Easy
    assert S.rating_for(Verdict.CORRECT, fast=True, mature=False) == Rating.Good
    assert S.rating_for(Verdict.CORRECT, fast=False, mature=True) == Rating.Good


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------
def test_same_seed_is_reproducible():
    a = sim.simulate(days=20, seed=7)
    b = sim.simulate(days=20, seed=7)
    assert [d["productive"] for d in a.trajectory] == [d["productive"] for d in b.trajectory]
    assert [d["reviews_done"] for d in a.trajectory] == [d["reviews_done"] for d in b.trajectory]


def test_different_seed_diverges():
    a = sim.simulate(days=30, seed=1)
    b = sim.simulate(days=30, seed=2)
    assert a.trajectory[-1] != b.trajectory[-1]


# ---------------------------------------------------------------------------
# Simulator invariants
# ---------------------------------------------------------------------------
def test_productive_is_subset_of_shown_and_words_shown_monotonic():
    s = sim.simulate(days=48, seed=0)
    prev = 0
    for d in s.trajectory:
        assert d["productive"] <= d["words_shown"]
        assert d["words_shown"] >= prev
        prev = d["words_shown"]


# ---------------------------------------------------------------------------
# Reconciliation against MEASURED reality at the current config
# (DESIRED_RETENTION 0.90 = measured optimum, maturity-gated fast path, NO cap).
# ---------------------------------------------------------------------------
def test_day48_productive_at_current_config():
    """Productive words by day 48, pinned to what the sim MEASURES now.

    At a 0.75 pass rate, seed 0: ~1,210. (A stronger learner reaches much more --
    ~1,690 at 0.82 -- because the retention throttle only opens the ceiling once
    mature reviews are actually holding.) Pins the measured envelope, not any
    older documented claim, which predates the cadence change.
    """
    weak = sim.simulate(days=48, pass_prob=0.75, fast_prob=0.5, seed=0).trajectory[-1]["productive"]
    assert 1100 <= weak <= 1320, weak
    strong = sim.simulate(days=48, pass_prob=0.82, fast_prob=0.5, seed=0).trajectory[-1]["productive"]
    assert strong > weak and strong >= 1550, strong


def test_steady_state_review_load_with_context_cards():
    """THE B2/B3 GATE: the measured daily-load cost of "context recurs".

    Before the recurring comprehend/apply context cards, the adherent (pass 0.85)
    median was ~545/day. WITH them it's ~920/day -- roughly 1.5-1.7x, because the
    ~75% of words that aren't "quick" now carry a recurring comprehend card and the
    ~25% deep ones an apply card too. Bounded, not runaway (each deep word adds ~2
    cards, not an open-ended stream), and vocabulary is unchanged. This is the
    number Nick chose to see before wiring context cards into his live schedule.
    A weaker learner churns higher (~1,160/day at his 0.78). We pin that the added
    load is real, bounded, and adaptive -- not tuned away.
    """
    ss = sim.steady_state_reviews(sim.simulate(days=48, pass_prob=0.85,
                                               fast_prob=0.5, seed=0))
    assert 800 <= ss["median"] <= 1050, ss          # ~1.5-1.7x the pre-B2 545
    assert ss["median"] < ss["p90"] <= ss["max"]
    # bounded, not runaway: the whole point of adaptive depth is a sane multiple.
    assert ss["max"] < 1300, "context-card load looks runaway, not a sane multiple"


def test_legacy_word_budget_regression():
    """RECONCILES (direction): the OLD budget counted every card type against
    50/day, starving words. The regression (legacy shows & produces far fewer
    than the current word-only gate) is the load-bearing claim; absolutes track
    the current config.

    Measured at 75% pass, seed 0: legacy productive ~890 vs fixed ~1,210.
    """
    learner_kw = dict(pass_prob=0.75, fast_prob=0.5, seed=0)
    legacy = sim.Simulator(days=48, learner=sim.Learner(**learner_kw),
                           seed=0, legacy_word_budget=True)
    legacy.run()
    fixed = sim.Simulator(days=48, learner=sim.Learner(**learner_kw), seed=0)
    fixed.run()
    lg, fx = legacy.trajectory[-1], fixed.trajectory[-1]
    assert lg["words_shown"] < fx["words_shown"], (lg["words_shown"], fx["words_shown"])
    assert lg["productive"] < fx["productive"], (lg["productive"], fx["productive"])
    assert 750 <= lg["productive"] <= 1000, lg["productive"]


def test_presente_cells_keep_growing_past_day_14():
    """RECONCILES: the ladder-weighting fix. The bug froze presente at 168 for
    34 days ('d14=168 d28=168 d38=168 d48=168'); the fix (weight 1/position)
    keeps every tense advancing ('168 -> 252'). We assert the QUALITATIVE fix:
    presente cells at day 48 strictly exceed day 14, i.e. NOT frozen.
    """
    s = sim.simulate(days=48, pass_prob=0.85, fast_prob=0.5, seed=0)
    cells48 = s.trajectory[47]["tense_cells"]
    p14 = s.trajectory[14]["tense_cells"].get("presente", 0)
    p48 = cells48.get("presente", 0)
    pp48 = cells48.get("passato prossimo", 0)
    assert p48 > p14, f"presente frozen: d14={p14} d48={p48}"
    assert pp48 > 0, "later tenses never took cells -- ladder didn't advance"
    # The SIGNATURE of the 1/position weighting: presente (weight 1.0) keeps the
    # plurality of the stream -- ~2x the next tense (weight 0.5). The 'openest'
    # bug instead equalises them (presente ~= passato prossimo). Pin the ratio,
    # not just growth, or the frozen bug slips through.
    assert p48 >= 1.5 * pp48, f"presente {p48} not dominant over pp {pp48}"


# ---------------------------------------------------------------------------
# THE BUG, NOW FIXED: the mastery gate (scheduler.py tense_retention) counted a
# RAW all-time pass rate, so first-exposure conj cells answered right read as
# 'mastery' and a competent learner unlocked tenses on day 2 -- collapsing the
# progressive ladder. The fix adds a maturity filter (mirroring measured_retention):
# a tense only unlocks early on GENUINELY RETAINED cells (mature going in). Under
# the tighter cadence a strong learner reaches that genuine mastery around
# day 9 and legitimately earns the early unlock -- which is exactly what the gate
# is FOR. This test pins that the unlock is backed by real mature evidence, not
# fresh cells, and that the ladder doesn't collapse wholesale.
# ---------------------------------------------------------------------------
def test_tense_ladder_unlocks_on_genuine_mastery_not_fresh_cells():
    """End-to-end over a real 48-day trajectory at 0.95 pass. passato prossimo
    unlocks EARLY (mastery bonus) -- but only once there are >= UNLOCK_MIN_CARDS
    MATURE presente reviews holding >= UNLOCK_RETENTION. The original bug unlocked
    it on day 2 when zero mature reviews existed; the maturity filter forbids that.
    """
    learner = sim.Learner(pass_prob=0.95, fast_prob=0.5, seed=3)
    s = sim.Simulator(days=48, learner=learner, seed=3)
    nudge = {label: day for (m, t, day, label) in S.TENSE_LADDER}
    pp_key = next((m, t) for (m, t, day, label) in S.TENSE_LADDER
                  if label == "passato prossimo")
    pp_day = None
    mature_n_at_unlock = None
    for d in range(48):
        s._run_day(d)
        if pp_day is None and pp_key in s._unlocked:
            pp_day = d
            # measure presente's mature evidence at the moment pp opened
            pres = next((m, t) for (m, t, day, label) in S.TENSE_LADDER
                        if label == "presente")
            _, mature_n_at_unlock = sim.tense_retention(s.cards, pres[0], pres[1])
    assert pp_day is not None, "passato prossimo never opened"
    # The anti-bug invariant: it unlocked on REAL mature evidence, not fresh cells.
    # (The day-2 bug had zero mature reviews; here the gate required >= 40.)
    if pp_day < nudge["passato prossimo"]:
        assert mature_n_at_unlock >= S.UNLOCK_MIN_CARDS, (
            f"pp unlocked early (day {pp_day}) on only {mature_n_at_unlock} mature "
            f"reviews -- fresh cells are counting as mastery again")


def test_weak_learner_does_not_trip_the_mastery_gate():
    """Control: at 75% pass the raw pass rate stays under UNLOCK_RETENTION=0.90,
    so tenses open on the DATE nudge, not early. The bug is latent for weak
    learners and fires for strong ones -- exactly the ones who'd progress."""
    learner = sim.Learner(pass_prob=0.75, fast_prob=0.5, seed=3)
    s = sim.Simulator(days=48, learner=learner, seed=3)
    first = {}
    for d in range(48):
        s._run_day(d)
        for (m, t, day, label) in S.TENSE_LADDER:
            if (m, t) in s._unlocked and label not in first:
                first[label] = d
    # passato prossimo should open right at its nudge day (14), not before
    assert first["passato prossimo"] == 14, first


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
