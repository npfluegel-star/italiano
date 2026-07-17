"""A committed, re-runnable trajectory simulator for the Lessico trainer.

WHY THIS FILE EXISTS
--------------------
The app's headline claim -- "~1,684 productive words by Sep 1" -- and every
other forward-looking number in the code comments (steady-state review load
332/461/486, the OLD 1,536-shown/1,054-productive regression, the presente
"frozen at 168" bug) came from an ad-hoc simulation that was NEVER committed and
is now gone. Only its outputs survive, transcribed as English prose in comments.

This rebuilds that harness as a real, seedable, falsifiable file. It drives the
REAL FSRS scheduler (`scheduler.scheduler()` == `Scheduler(desired_retention=0.90)`)
and the REAL verdict->rating mapping (`scheduler.rating_for`) forward over N days
with a synthetic, parameterised learner.

DISCIPLINE (this project's failure mode is SILENT bugs -- green code that's wrong)
    * We do NOT reverse-engineer to hit 1,684. We compute the ACTUAL number and
      report divergence as a finding.
    * The policy logic (new-word allowance, review budget, block/interleave,
      tense ladder, productive-count) is REPLICATED in Python from scheduler.py,
      but every replica is pinned against the REAL scheduler SQL in test_sim.py
      (build a real in-memory progress.db, assert replica == real function). If a
      replica drifts from the real code, that reconciliation test fails.
    * Randomness is seeded; runs are reproducible.

WHAT IS REAL vs REPLICATED
    REAL   (imported + called):  fsrs.Scheduler(desired_retention=0.90) via
           scheduler.scheduler(); scheduler.rating_for(verdict, fast=..., mature=...);
           every constant (MAX_NEW_PER_DAY, BLOCK_SIZE, MATURE_STABILITY_DAYS,
           RETENTION_TARGET, MIN_NEW_PER_DAY, TENSE_LADDER, UNLOCK_RETENTION,
           UNLOCK_MIN_CARDS).
    REPLICATED (pinned by reconciliation tests): the SQL of productive_count,
           measured_retention, tense_retention, new_allowance, unlocked_tenses --
           because those functions hardcode SQLite date('now') and cannot be
           time-travelled over a 48-day horizon. There is no review cap and no
           backlog gate (both removed with the daily cap).
"""

from __future__ import annotations

import datetime as dt
import heapq
import random
import statistics
from dataclasses import dataclass, field

from fsrs import Card, Rating

import scheduler as S
from grading import Verdict

EPOCH = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


# ---------------------------------------------------------------------------
# Card model
# ---------------------------------------------------------------------------
@dataclass
class SimCard:
    cid: int
    card_type: str                    # produce_word | conjugate | produce_sentence
    fcard: Card
    tense: tuple | None = None        # (mood, tense, label) for conjugate cards
    # review history: list of (day_index, rating:int, stab_before:float|None,
    #                          stab_after:float|None, ts:datetime)
    reviews: list = field(default_factory=list)

    @property
    def state(self) -> int:
        return self.fcard.state

    @property
    def stability(self) -> float | None:
        return self.fcard.stability

    @property
    def due(self) -> dt.datetime | None:
        return self.fcard.due


# ---------------------------------------------------------------------------
# Learner model (seedable)
# ---------------------------------------------------------------------------
class Learner:
    """A synthetic learner. Every answer flows through the REAL rating_for.

    pass_prob : P(answer graded correct)                     -- comments use 0.75
    fast_prob : P(a *correct* answer was typed in <3s)       -- fast path => Easy
    typo_prob : P(a *correct* answer is a forgiven typo)     -- CORRECT_TYPO => Hard
    """

    def __init__(self, pass_prob=0.75, fast_prob=0.5, typo_prob=0.0, seed=0):
        self.pass_prob = pass_prob
        self.fast_prob = fast_prob
        self.typo_prob = typo_prob
        self.rng = random.Random(seed)

    def rate(self, mature: bool = False) -> Rating:
        if self.rng.random() < self.pass_prob:
            if self.rng.random() < self.typo_prob:
                # right idea, shaky spelling -> CORRECT_TYPO -> Hard (never fast)
                return S.rating_for(Verdict.CORRECT_TYPO)
            fast = self.rng.random() < self.fast_prob
            # fast->Easy only once the card has matured (mirrors rating_for).
            return S.rating_for(Verdict.CORRECT, fast=fast, mature=mature)
        # a confusable near-miss is the worst kind of miss -> Again
        return S.rating_for(Verdict.WRONG_WORD)


# ---------------------------------------------------------------------------
# Metric replicas -- each is pinned to the REAL scheduler SQL by test_sim.py
# ---------------------------------------------------------------------------
def productive_count(cards) -> int:
    """Replica of scheduler.productive_count().

    produce_word cards with stability >= 7 AND state == 2 AND retrieved
    (rating > 1) on >= 2 DISTINCT days.
    """
    n = 0
    for c in cards:
        if c.card_type != "produce_word":
            continue
        if (c.stability or 0) < S.MATURE_STABILITY_DAYS:
            continue
        if c.state != 2:
            continue
        days = {r[0] for r in c.reviews if r[1] > 1}
        if len(days) >= 2:
            n += 1
    return n


def measured_retention(cards, now: dt.datetime, days: int = 7) -> float | None:
    """Replica of scheduler.measured_retention().

    Retention on MATURE produce_word reviews (stability going INTO the review
    >= MATURE_STABILITY_DAYS) in the trailing `days` window. rating > 1 == ok.
    """
    since = now - dt.timedelta(days=days)
    n = ok = 0
    for c in cards:
        if c.card_type != "produce_word":
            continue
        for (dayi, rating, sb, sa, ts) in c.reviews:
            if ts < since:
                continue
            if sb is None or sb < S.MATURE_STABILITY_DAYS:
                continue
            n += 1
            if rating > 1:
                ok += 1
    if n == 0:
        return None
    return ok / n


def tense_retention(cards, mood: str, tense: str) -> tuple[float | None, int]:
    """Replica of scheduler.tense_retention(): MATURE-only pass rate + n on
    conjugate cards for one tense. The maturity filter (stability GOING IN >=
    MATURE_STABILITY_DAYS) is the fix for the early-unlock bug this harness
    confirmed -- fresh cells answered right once are not mastery. Mirrors the
    measured_retention replica above."""
    n = ok = 0
    for c in cards:
        if c.card_type != "conjugate" or c.tense is None:
            continue
        if (c.tense[0], c.tense[1]) != (mood, tense):
            continue
        for (dayi, rating, sb, sa, ts) in c.reviews:
            if sb is None or sb < S.MATURE_STABILITY_DAYS:
                continue
            n += 1
            if rating > 1:
                ok += 1
    if n == 0:
        return None, 0
    return ok / n, n


def new_allowance(cards, now: dt.datetime) -> tuple[int, float | None]:
    """Replica of scheduler.new_allowance(): retention-only throttle (the
    pile-size `backlogged` gate was removed with the daily review cap)."""
    ret = measured_retention(cards, now)
    if ret is None:
        return S.MAX_NEW_PER_DAY, None
    if ret >= S.RETENTION_TARGET:
        return S.MAX_NEW_PER_DAY, ret
    span = max(S.RETENTION_TARGET - 0.5, 1e-6)
    frac = max(0.0, (ret - 0.5) / span)
    allowed = int(S.MIN_NEW_PER_DAY + frac * (S.MAX_NEW_PER_DAY - S.MIN_NEW_PER_DAY))
    return max(S.MIN_NEW_PER_DAY, min(S.MAX_NEW_PER_DAY, allowed)), ret


# ---------------------------------------------------------------------------
# The simulator
# ---------------------------------------------------------------------------
class Simulator:
    def __init__(self, days=48, learner: Learner | None = None,
                 serve_cost_s=11, seed=0, legacy_word_budget=False):
        self.days = days
        self.learner = learner or Learner(seed=seed)
        self.serve_cost = dt.timedelta(seconds=serve_cost_s)
        # legacy_word_budget: the PRE-FIX behaviour the comments describe --
        # the 50/day ceiling counted EVERY new card type, not just words, so
        # ~12 conj + ~8 sent ate the budget and only ~30 words got in. This
        # reproduces the documented 1,536-shown / 1,054-productive regression.
        self.legacy_word_budget = legacy_word_budget
        # FSRS applies interval FUZZING via the GLOBAL random module (the real
        # app runs with fuzzing on). To make the trajectory reproducible we seed
        # the global RNG in run(). The learner keeps its OWN Random instance, so
        # fuzz and answer-generation are independent but both deterministic.
        self._fuzz_seed = seed
        self.sched = S.scheduler()          # REAL Scheduler(desired_retention=0.90)
        self.cards: list[SimCard] = []
        self._next_id = 0
        # due-heap: (due_datetime, seq, cid). Lazy-invalidated: an entry is stale
        # if its due != the card's current due.
        self._heap: list = []
        self._seq = 0
        # per-tense introduced-cell counts (label -> count)
        self.tense_counts: dict[str, int] = {}
        # persisted unlock set: once a tense opens it stays open (mirrors the
        # tense_unlock table: re-locking would orphan cards with SRS state)
        self._unlocked: set[tuple[str, str]] = set()
        self.trajectory: list[dict] = []
        # bookkeeping for the unlock-timing finding
        self.unlock_day: dict[str, int] = {}
        # word counter for the deterministic depth-band mix (B2/B3 context cards)
        self._word_i = 0

    # -- heap helpers -------------------------------------------------------
    def _push(self, c: SimCard):
        if c.due is None:
            return
        self._seq += 1
        heapq.heappush(self._heap, (c.due, self._seq, c.cid))

    def _peek_valid(self):
        """Return the SimCard with the earliest current due, or None."""
        while self._heap:
            due, _, cid = self._heap[0]
            c = self._card(cid)
            if c.due == due:
                return c
            heapq.heappop(self._heap)      # stale
        return None

    def _card(self, cid) -> SimCard:
        return self.cards[cid]

    def _new_card(self, card_type, tense=None) -> SimCard:
        c = SimCard(cid=self._next_id, card_type=card_type, fcard=Card(), tense=tense)
        self._next_id += 1
        self.cards.append(c)
        return c

    # -- one review ---------------------------------------------------------
    def _review(self, c: SimCard, day_index: int, clock: dt.datetime) -> dt.datetime:
        sb = c.stability                      # stability BEFORE (None on 1st)
        rating = self.learner.rate(mature=(sb or 0) >= S.MATURE_STABILITY_DAYS)
        c.fcard, _ = self.sched.review_card(
            c.fcard, rating, review_datetime=clock)
        c.reviews.append((day_index, int(rating), sb, c.stability, clock))
        self._push(c)
        return clock + self.serve_cost

    # -- tense ladder replica ----------------------------------------------
    def _unlocked_tenses(self, day_index: int) -> list[tuple[str, str, str]]:
        """Replica of scheduler.unlocked_tenses(): mastery-gated OR date-nudged,
        prev tense holds >= UNLOCK_RETENTION over >= UNLOCK_MIN_CARDS reviews, or
        its ladder day has arrived. Ordered; do not skip ahead. Sticky."""
        out = []
        for i, (mood, tense, day, label) in enumerate(S.TENSE_LADDER):
            if day is None:
                out.append((mood, tense, label))
                self._unlocked.add((mood, tense))
                continue
            if (mood, tense) in self._unlocked:
                out.append((mood, tense, label))
                continue
            pm, pt = S.TENSE_LADDER[i - 1][0], S.TENSE_LADDER[i - 1][1]
            ret, n = tense_retention(self.cards, pm, pt)
            mastered = (ret is not None and n >= S.UNLOCK_MIN_CARDS
                        and ret >= S.UNLOCK_RETENTION)
            if mastered or day_index >= day:
                self._unlocked.add((mood, tense))
                self.unlock_day.setdefault(
                    label, day_index if not mastered else -day_index)
                # record WHY: negative day stored means mastery-gate fired
                if label not in self.unlock_day:
                    self.unlock_day[label] = day_index
                out.append((mood, tense, label))
            else:
                break
        return out

    def _pick_tense(self, day_index) -> tuple[str, str, str] | None:
        """Weighted by 1/(ladder position) exactly like main._new_conjugation:
        serve the tense minimising count/weight so a freshly-unlocked tense does
        NOT take 100% of the stream (the presente-frozen-at-168 bug fix)."""
        tenses = self._unlocked_tenses(day_index)
        if not tenses:
            return None
        weight = {(m, t): 1.0 / (i + 1)
                  for i, (m, t, _d, _l) in enumerate(S.TENSE_LADDER)}
        tenses = sorted(
            tenses,
            key=lambda t: self.tense_counts.get(t[2], 0) / weight.get((t[0], t[1]), 1.0))
        return tenses[0]

    def _has_matured_word(self) -> bool:
        return any(c.card_type == "produce_word" and (c.stability or 0) >= S.MATURE_STABILITY_DAYS
                   for c in self.cards)

    # -- one day ------------------------------------------------------------
    def _run_day(self, day_index: int) -> dict:
        day_start = EPOCH + dt.timedelta(days=day_index)
        day_end = EPOCH + dt.timedelta(days=day_index + 1)
        clock = day_start

        reviews_today = 0
        words_today = 0            # produce_word intros (== new_introduced)
        conj_today = 0
        sent_today = 0

        while True:
            # No daily review cap (removed with scheduler's hard stop). The loop
            # drains all due-now reviews + the day's new work, then breaks at the
            # bottom when nothing is due and the allowance is spent.

            # 1) DUE NOW (due <= clock) -- reviews before new work, like _pick_next
            nxt = self._peek_valid()
            if nxt is not None and nxt.due <= clock:
                clock = self._review(nxt, day_index, clock)
                reviews_today += 1
                continue

            # 2) NEW WORK -- gated by today's allowance. The fix gates on the
            #    WORDS-only counter; legacy gated on ALL new cards combined.
            allowed, _ = new_allowance(self.cards, clock)
            gate_count = (words_today + conj_today + sent_today
                          if self.legacy_word_budget else words_today)
            if gate_count < allowed:
                # interleave: ~1 conj per 4 words, ~1 sentence per 5 words
                if (conj_today + 1) * 4 <= words_today:
                    picked = self._pick_tense(day_index)
                    if picked is not None:
                        c = self._new_card("conjugate", tense=picked)
                        self.tense_counts[picked[2]] = self.tense_counts.get(picked[2], 0) + 1
                        conj_today += 1
                        clock = self._review(c, day_index, clock)
                        reviews_today += 1
                        continue
                if (self._has_matured_word()
                        and (sent_today + 1) * 5 <= words_today):
                    c = self._new_card("produce_sentence")
                    sent_today += 1
                    clock = self._review(c, day_index, clock)
                    reviews_today += 1
                    continue
                c = self._new_card("produce_word")
                words_today += 1
                clock = self._review(c, day_index, clock)
                reviews_today += 1
                # B2/B3: when the word is first produced, mint its adaptive-depth
                # recurring CONTEXT cards, which then add to the review load. The
                # band mix is deterministic and matches the real word_depth
                # distribution (~25% deep / 50% standard / 25% quick). This is the
                # measured cost of "context recurs" -- deep words carry ~3 cards.
                band = ("deep", "standard", "standard", "quick")[self._word_i % 4]
                self._word_i += 1
                for i, ct in enumerate(S.card_plan(band, True)):
                    cc = self._new_card(ct)
                    # seed due in SIM time (a fresh Card() defaults to real now),
                    # staggered like the app, so it's picked up by the queue.
                    cc.fcard.due = clock + dt.timedelta(minutes=12 * (i + 1))
                    self._push(cc)
                continue

            # 3) No new work left. Drain learning-step churn still due TODAY
            #    (a card due in 60s/600s reappears in the same session).
            if nxt is not None and nxt.due <= day_end:
                clock = nxt.due
                clock = self._review(nxt, day_index, clock)
                reviews_today += 1
                continue

            break   # nothing due today, no allowance left -> day done

        # end-of-day snapshot
        prod = productive_count(self.cards)
        words_shown = sum(1 for c in self.cards if c.card_type == "produce_word")
        snap = {
            "day": day_index,
            "productive": prod,
            "words_shown": words_shown,
            "reviews_done": reviews_today,
            "words_new_today": words_today,
            "conj_new_today": conj_today,
            "sent_new_today": sent_today,
            "tense_cells": dict(self.tense_counts),
            "due_carryover": sum(1 for c in self.cards
                                 if c.due is not None and c.due > day_end
                                 and c.due <= day_end + dt.timedelta(days=1)),
        }
        self.trajectory.append(snap)
        return snap

    def run(self) -> list[dict]:
        random.seed(self._fuzz_seed)        # make FSRS fuzz reproducible
        for d in range(self.days):
            self._run_day(d)
        return self.trajectory


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------
def simulate(days=48, pass_prob=0.75, fast_prob=0.5, typo_prob=0.0,
             seed=0, serve_cost_s=11) -> Simulator:
    learner = Learner(pass_prob=pass_prob, fast_prob=fast_prob,
                      typo_prob=typo_prob, seed=seed)
    sim = Simulator(days=days, learner=learner, serve_cost_s=serve_cost_s,
                    seed=seed)
    sim.run()
    return sim


def steady_state_reviews(sim: Simulator, warmup=14) -> dict:
    """Review-load distribution AFTER warmup (steady state)."""
    loads = [d["reviews_done"] for d in sim.trajectory[warmup:]]
    return {
        "median": statistics.median(loads),
        "p90": _percentile(loads, 90),
        "max": max(loads),
        "min": min(loads),
    }


def _percentile(xs, p):
    if not xs:
        return 0
    s = sorted(xs)
    k = (len(s) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


if __name__ == "__main__":
    sim = simulate()
    last = sim.trajectory[-1]
    print(f"day 48 productive: {last['productive']}  words_shown: {last['words_shown']}")
    print("steady-state reviews:", steady_state_reviews(sim))
    print("tense cells @48:", last["tense_cells"])
    print("unlock days:", sim.unlock_day)
