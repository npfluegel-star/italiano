"""FSRS wrapper, verdict->rating mapping, and the adaptive new-word throttle."""

from __future__ import annotations

import datetime as dt

from fsrs import Card, Rating, Scheduler

from grading import Verdict

# Nick's stretch goal. The throttle treats this as a ceiling, never a quota.
MAX_NEW_PER_DAY = 50
MIN_NEW_PER_DAY = 10          # never stall to zero -- a floor keeps momentum
RETENTION_TARGET = 0.85       # below this, throttle intake
MATURE_STABILITY_DAYS = 7.0   # what counts as "known" for both stats and throttle

# There is no daily review cap. An earlier design hard-stopped the day at 500
# reviews (REVIEW_BUDGET_PER_DAY) to keep a missed day from costing double -- but
# at the tighter cadence (the maturity-gated fast path + DESIRED_RETENTION)
# the steady-state load sits ABOVE 500, so the cap bound every day, and its
# backlog throttle then choked new-word intake permanently. Nick's call: no cap.
# On a heavy day he'd rather clear the whole queue, and overdue reviews just come
# back due (FSRS reads the longer elapsed_days). New-word intake is throttled on
# measured_retention instead -- see new_allowance.

# The bounded block -- the single highest-leverage adherence fix in the app, and
# the one thing Duolingo does that this didn't.
#
# His revealed preference is a ~15-question, ~4-minute unit with a defined end:
# it's the only tool that ever stuck, and he does ONE lesson then tests out. This
# app offered "everything due + 50 new" -- 45 to 105 minutes with no end and a
# two-line done screen. An unbounded silent typing drill loses to a bounded
# 4-minute one every time, for someone whose track record is abandoning tools.
#
# 20, not 15: a card here is a typed production answer (~9-13s), where Duolingo's
# is often a tap. This is a closure mechanism, not a limit -- he can start another
# block immediately, and the daily budgets above are what actually bound the
# session. The point is that stopping is always available at a natural edge
# instead of only by giving up mid-queue.
#
# HONEST TIMING. The block counts GRADED cards, and the teaching ramp writes no
# review row -- so it can't see them. On day 1 a 20-card block also drags ~12 new
# words x 3 ramp screens:
#
#   20 graded x ~11s  = ~3.7 min
#  ~36 ramp   x  ~4s  = ~2.4 min   (read + one keystroke each)
#   ------------------------------
#   block 1 on day 1  ~= 6 min over ~56 screens
#
# So this is ~6 minutes early and ~4 once the ramp thins out, not a flat 4. That
# is a claim worth stating correctly rather than a mechanism worth changing:
# counting ramp screens would end block 1 after six words, and the block would
# stop being the unit he repeats. It still ENDS, which is the whole job.
BLOCK_SIZE = 20

# New words are introduced a BLOCK at a time, not one-at-a-time. A single word run
# meet -> recognize -> assemble -> produce as four consecutive screens has no
# retrieval gap: by "produce" he just saw the answer three screens ago. Introducing
# ONRAMP_BLOCK words together and then cycling their steps (meet x5, recognize x5,
# assemble x5, produce x5) puts real distance between meeting a word and producing
# it -- the interleaving that makes production stick. Capped by the daily new-word
# allowance so a block never introduces past the throttle. See main._pick_next.
ONRAMP_BLOCK = 5

# The recurring CONTEXT cards a word earns beyond produce_word, chosen by its
# adaptive depth band (word_depth.depth_band) and the content it has. "Context
# recurs" (Nick's call): these are real SRS cards that come back spaced, so the
# deeper encounter isn't a one-time intro. Kept ADAPTIVE so a concrete noun
# stays light (produce only) while a verb/connector/confusable earns more:
#   quick     -> []                       (produce_word only)
#   standard  -> [comprehend]             (understand-in-context, recurring)
#   deep      -> [comprehend, apply]      (+ cloze production in a real sentence)
# `comprehend` doubles as the recurring CONTRAST test for a blur-word: when the
# word has a confusable note its multiple-choice options are its look-alikes, so
# discriminating them is the card. Empty for a bare deck (no word_depth/examples)
# -> today's produce-only behaviour, unchanged.
CONTEXT_CARD_TYPES = ("comprehend", "apply")


def card_plan(depth_band: str | None, has_examples: bool) -> list[str]:
    if not has_examples or depth_band in (None, "quick"):
        return []
    if depth_band == "deep":
        return ["comprehend", "apply"]
    return ["comprehend"]          # standard


def speaker_gender(conn) -> str | None:
    """'m' | 'f' | None (not asked yet).

    Italian makes you declare your gender every time you say what you did:
    `sono andato` vs `sono andata`. The deck is composed masculine, which was
    right for one user and is a defect for two -- a woman was drilled to say
    `sono andato` about herself, and her correct `sono andata` came back as a
    MISSPELLING with a penalty, or on a sentence card as a reset. There is no
    version of this app that can avoid the question; it can only avoid asking it
    and get it wrong by default.
    """
    r = conn.execute("SELECT value FROM meta WHERE key='speaker_gender'").fetchone()
    return r["value"] if r and r["value"] in ("m", "f") else None


def set_speaker_gender(conn, g: str) -> None:
    if g not in ("m", "f"):
        raise ValueError(f"speaker_gender must be m or f, got {g!r}")
    conn.execute("INSERT INTO meta (key, value) VALUES ('speaker_gender', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (g,))
    conn.commit()


def agree_gender(form: str, gender: str) -> str:
    """Swap an agreeing participle's ending to the speaker's gender.

    `sono andato` -> `sono andata`;  `siamo andati` -> `siamo andate`.

    Only ever called on rows flagged `agrees` (essere compounds) -- avere never
    agrees, so `ho parlato` is the same for everyone and must not be touched.
    Operates on the LAST token: the participle is always last, including after a
    clitic (`me ne sono andato`) and after the auxiliary.

    No `num` parameter: the ending already carries it (-o singular, -i plural),
    and a second source for the same fact is a second thing to get out of sync.
    """
    if gender != "f" or not form:
        return form
    head, _, last = form.rpartition(" ")
    if not last:
        return form
    if last.endswith("o"):
        last = last[:-1] + "a"
    elif last.endswith("i"):
        last = last[:-1] + "e"
    else:
        return form                      # nothing to agree (shouldn't happen)
    return f"{head} {last}" if head else last

# The scheduler's interval target, set to the measured optimum for his current
# pass rate. The maturity-gated fast path is what actually kills the rocket; the
# interval target then trades word-count against daily load. Measured in sim.py at
# his ~78% pass rate: 0.90 is Pareto-best -- MORE words (~1,340) at LESS load
# (~620/day) than 0.93 (~1,270 words, ~965/day). The optimum SHIFTS as his pass
# rate rises (a stronger learner can afford higher retention for more reps), so
# re-measure and re-set this as the data grows -- don't leave it frozen at 0.90.
# This is ONLY the interval target; RETENTION_TARGET (0.85 throttle) and
# UNLOCK_RETENTION (0.90 ladder) are separate.
DESIRED_RETENTION = 0.90

# The tense ladder. Nick knows only the presente today and wants the rest "over
# time", so tenses unlock progressively rather than landing all at once.
#
# Mastery-gated AND date-nudged: a pure mastery gate can stall forever, and
# Milan doesn't wait. Whichever fires first opens the tense.
#
# The order is Milan-functional, not textbook: passato prossimo second (it's
# where the essere/avere work pays off and it's how you say what you did),
# condizionale third because `vorrei`/`potrei` is most of what makes you sound
# civil rather than blunt in a shop.
TENSE_LADDER = [
    ("indicative", "present",    None, "presente"),
    ("indicative", "perfect",      14, "passato prossimo"),
    ("conditional", "present",     24, "condizionale"),
    ("indicative", "imperfect",    34, "imperfetto"),
    ("indicative", "future",       42, "futuro"),
]
UNLOCK_RETENTION = 0.90   # mastery gate: prior tense must hold this
UNLOCK_MIN_CARDS = 40     # ...over at least this many reviews, or it's noise


def scheduler() -> Scheduler:
    return Scheduler(desired_retention=DESIRED_RETENTION)


# Grader verdict -> FSRS rating.
#
# CORRECT_TYPO maps to Hard rather than Good on purpose: he retrieved the right
# word but his grip on the spelling is shaky, so it should come back sooner.
# WRONG_WORD maps to Again -- a confusable near-miss is the most important kind
# of failure to re-drill, not the least.
_VERDICT_RATING = {
    Verdict.CORRECT: Rating.Good,
    Verdict.CORRECT_ACCENT: Rating.Good,
    Verdict.CORRECT_TYPO: Rating.Hard,
    Verdict.WRONG_WORD: Rating.Again,
    Verdict.WRONG: Rating.Again,
}


NEAR_MISS_MAX_DAYS = 2


def near_miss_due(due_iso: str, now: dt.datetime, is_near_miss: bool) -> str:
    """Clamp a near-miss so a WRONG answer can't be scheduled far in the future.

    A near-miss is graded Rating.Hard, which KEEPS the card's built-up stability
    -- the point, so one slip on a sentence he knew doesn't nuke months of
    retention down to zero. But Hard also ADVANCES the interval, and on a mature
    card that pushes the review 50-160+ days out (measured). That would exile the
    essere/avere and gender errors the sentence card exists to catch -- the exact
    opposite of "gentle". So we keep the stability but cap the due date: a wrong
    answer always comes back within NEAR_MISS_MAX_DAYS to be re-verified.
    """
    if not is_near_miss:
        return due_iso
    cap = now + dt.timedelta(days=NEAR_MISS_MAX_DAYS)
    due = dt.datetime.fromisoformat(due_iso)
    return cap.isoformat() if due > cap else due_iso


def rating_for(verdict: Verdict, used_wordbank: bool = False, fast: bool = False,
               error_count: int | None = None, mature: bool = False) -> Rating:
    if used_wordbank:
        # The plan is explicit: reaching for the word bank marks the card
        # unlearned. Recognising the answer among options is not retrieval.
        return Rating.Again
    r = _VERDICT_RATING[verdict]
    # Fast (<3s) -> Easy, but ONLY once the card is genuinely MATURE. A word he
    # just learned is answered fast every time -- it's fresh on screen -- so the
    # unguarded bonus rocketed just-learned cards to 11d -> 77d -> 450d (measured).
    # A fast answer on a card that has actually held (stability >= mature) is real
    # instant recall and still earns Easy; a fast answer on a young card is just
    # Good, so it keeps cycling until it has earned the long interval.
    if fast and mature and r == Rating.Good:
        return Rating.Easy
    # Near-miss softening (sentences only): exactly ONE wrong token on an
    # otherwise-correct sentence keeps the card as Hard instead of a full reset.
    # He clearly knew the sentence; a single slip shouldn't wipe it. TWO+ errors,
    # a word-count mismatch (error_count None), or a word card (also None) still
    # reset. The diagnosed weakness gets its own drill regardless. A near-miss is
    # still not `passed`, so it never counts as producible -- the schedule
    # softens, the readiness number does not.
    if r == Rating.Again and error_count == 1:
        return Rating.Hard
    return r


def row_to_card(row) -> Card:
    """Rehydrate an FSRS Card from a progress.db row.

    state==0 is a NEW card -> a fresh FSRS Card, whatever its `due`. produce_word
    and conjugate new cards carry due=NULL; the recurring context cards
    (comprehend/apply) are minted state 0 WITH a due so they enter the review
    queue, but they're still new until first answered -- FSRS reschedules from
    the fresh card, so the seeded due is only a queue position."""
    if row["state"] == 0:
        return Card()
    return Card.from_dict(
        {
            "card_id": row["id"],
            "state": row["state"],
            "step": row["step"],
            "stability": row["stability"],
            "difficulty": row["difficulty"],
            "due": row["due"],
            "last_review": row["last_review"],
        }
    )


def card_to_row(card: Card) -> dict:
    d = card.to_dict()
    return {
        "state": d["state"],
        "step": d["step"],
        "stability": d["stability"],
        "difficulty": d["difficulty"],
        "due": d["due"],
        "last_review": d["last_review"],
    }


def measured_retention(conn, days: int = 7) -> float | None:
    """Retention on MATURE cards over a rolling window.

    Mature-only is the point. Including new cards would measure how hard the
    new words are, not how well the old ones are holding -- and the throttle
    would then chase its own tail: introduce more -> more new-card failures ->
    throttle down -> fewer new cards -> retention rises -> introduce more.
    """
    since = (dt.datetime.now(dt.UTC) - dt.timedelta(days=days)).isoformat()
    # LAG gives the stability going INTO each review, which is what decides
    # whether the card was mature at the moment it was asked. An EXISTS over
    # prior reviews would instead match any card that was EVER mature -- so a
    # card that matured and then lapsed would keep counting as mature forever,
    # inflating retention and opening the throttle exactly when it should close.
    row = conn.execute(
        """
        WITH hist AS (
            SELECT r.*,
                   LAG(r.stability_after) OVER (
                       PARTITION BY r.card_id ORDER BY r.ts
                   ) AS stability_before
            FROM review r
            JOIN card c ON c.id = r.card_id
            WHERE c.card_type = 'produce_word'
        )
        SELECT COUNT(*) AS n,
               SUM(CASE WHEN rating > 1 THEN 1 ELSE 0 END) AS ok
        FROM hist
        WHERE ts >= ?
          AND stability_before >= ?
        """,
        (since, MATURE_STABILITY_DAYS),
    ).fetchone()
    if not row or not row["n"]:
        return None
    return row["ok"] / row["n"]


def reviews_done_today(conn) -> int:
    """Every review logged today, of every card type.

    No JOIN to `card`. It used no column from it and only created a way to
    undercount: main.py deletes cards whose content a rebuild dropped, and a
    joined count would silently stop charging their reviews against the budget
    -- handing him back budget he'd already spent. Count the log, which is the
    thing that actually happened.
    """
    return conn.execute(
        "SELECT COUNT(*) n FROM review WHERE date(ts) = date('now')").fetchone()["n"]


def _day_row(conn):
    return conn.execute(
        "SELECT * FROM day WHERE date = date('now')").fetchone()


def blocks_ack(conn) -> int:
    r = _day_row(conn)
    return r["blocks_ack"] if r else 0


def cards_this_block(conn) -> int:
    """Reviews done since the last block he closed."""
    return max(0, reviews_done_today(conn) - blocks_ack(conn) * BLOCK_SIZE)


def block_full(conn) -> bool:
    return cards_this_block(conn) >= BLOCK_SIZE


def ack_block(conn) -> None:
    """He finished a block and asked for another. Move the boundary."""
    conn.execute(
        "INSERT INTO day (date, blocks_ack) VALUES (date('now'), 1) "
        "ON CONFLICT(date) DO UPDATE SET blocks_ack = blocks_ack + 1")
    conn.commit()


def block_summary(conn, content=None) -> dict:
    """What the block-end screen is allowed to say. Measured, never scored.

    Every number here is counted from the review log. There is no composite, no
    streak, and nothing that would be false on a bad day -- the footer says
    "MEASURED, NOT SCORED" and that's a promise, not a slogan.

    `content` is optional so the scheduler stays testable without a deck, but
    without it the screen gets bare lemmas: the words render with no English and
    the sentences he built never appear at all. The whole design is "here is the
    Italian you now own", so pass it.
    """
    n = cards_this_block(conn)
    since = blocks_ack(conn) * BLOCK_SIZE
    rows = conn.execute(
        "SELECT r.verdict, r.rating, c.item_key, c.card_type, c.stability "
        "FROM review r JOIN card c ON c.id = r.card_id "
        "WHERE date(r.ts) = date('now') ORDER BY r.id LIMIT -1 OFFSET ?",
        (since,)).fetchall()
    verdicts = {}
    for r in rows:
        verdicts[r["verdict"]] = verdicts.get(r["verdict"], 0) + 1

    # Words that crossed the maturity line IN THIS BLOCK: the honest version of
    # "you learned 6 things", and the only claim worth making.
    keys = [r["item_key"] for r in rows
            if r["card_type"] == "produce_word"
            and (r["stability"] or 0) >= MATURE_STABILITY_DAYS]
    matured = []
    seen = set()
    for k in keys:
        if k in seen:
            continue
        seen.add(k)
        lemma, gloss = k.split(":")[1], ""
        if content is not None:
            g = content.execute(
                "SELECT gloss FROM word WHERE item_key=?", (k,)).fetchone()
            # Fall back to the lemma. item_key carries a POS, and a rebuild can
            # re-file a word (fix_nouns moved 31 of them from adj to noun), so an
            # exact-key miss is a normal event -- and it silently rendered a word
            # with an empty English column next to it, which looks like the app
            # forgot the word rather than the key drifting.
            if g is None:
                g = content.execute(
                    "SELECT gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
            if g:
                gloss = g["gloss"]
        matured.append({"lemma": lemma, "gloss": gloss})
    matured.sort(key=lambda w: w["lemma"])

    # The sentences he actually produced in this block. "And you built these" is
    # the second half of the screen's claim, and it has to be his own output --
    # not a sample of what he could have built.
    sentences = []
    if content is not None:
        for r in rows:
            if r["card_type"] != "produce_sentence" or r["rating"] <= 1:
                continue
            s = content.execute(
                "SELECT en, it FROM sentence WHERE id=?",
                (int(r["item_key"].split(":")[1]),)).fetchone()
            if s:
                sentences.append({"en": s["en"], "it": s["it"]})
    # Words he produced CORRECTLY this block, whether or not they crossed 7d.
    #
    # On day 1-2 nothing can cross 7 days unless he answers in under 3 seconds
    # (measured: Good -> stability 2.31, Easy -> 8.30), so the block screen --
    # the app's designated adherence mechanism -- read "Nothing crossed 7 days
    # this block" for a normal-paced learner, on the two days adherence matters
    # most. The empty version of the closure screen is worse than no screen.
    #
    # This is not a softer threshold: `matured` still means 7d and the headline
    # still means 7d + two days. This is a DIFFERENT, also-true fact, shown when
    # the first one has nothing to say yet.
    produced = []
    seen_p = set()
    for r in rows:
        if r["card_type"] != "produce_word" or r["rating"] <= 1:
            continue
        k = r["item_key"]
        lemma = k.split(":")[1]
        # Compare LEMMA to lemma. `matured` holds {"lemma": "andare"}; k is
        # "word:andare:verb" -- comparing them never matches, so a matured word
        # appeared in BOTH lists and the screen showed it twice.
        if lemma in seen_p or lemma in {m["lemma"] for m in matured}:
            continue
        seen_p.add(lemma)
        gloss = ""
        if content is not None:
            g = (content.execute("SELECT gloss FROM word WHERE item_key=?", (k,)).fetchone()
                 or content.execute("SELECT gloss FROM word WHERE lemma=?", (lemma,)).fetchone())
            if g:
                gloss = g["gloss"]
        produced.append({"lemma": lemma, "gloss": gloss})
    produced.sort(key=lambda w: w["lemma"])

    return {
        "cards": n,
        "verdicts": verdicts,
        "matured": matured,
        "produced": produced[:8],     # eight fills the panel; more is a wall
        "sentences": sentences[:2],   # two fit the grid; more is a wall
        "blocks_done": blocks_ack(conn) + 1,
        "reviews_left": conn.execute(
            "SELECT COUNT(*) c FROM card WHERE due IS NOT NULL AND due <= ?",
            (dt.datetime.now(dt.UTC).isoformat(),)).fetchone()["c"],
    }


def new_allowance(conn) -> tuple[int, float | None]:
    """How many new words to introduce today, and the retention it was based on.

    Returns (allowance, retention). Retention is None before there's enough
    mature history to measure, in which case we allow the full ceiling -- early
    on there's nothing to protect.
    """
    ret = measured_retention(conn)
    # Throttle on RETENTION, not on pile size. There used to be a
    # `if backlogged(conn): return MIN` here -- when due reviews exceeded a day's
    # budget, intake was cut to the floor. That made sense while the day was
    # capped at 500: a pile over 500 meant a missed day. With the cap gone
    # (Nick's call -- he'd rather clear the whole queue on a heavy day) the pile
    # is just the natural steady-state load he's chosen to carry, so gating on it
    # would permanently choke vocabulary for no reason. The honest "am I falling
    # behind" signal is measured_retention: if he stops keeping up, his mature
    # reviews start failing and the retention scale below cuts intake on THAT.
    # (Trade-off: retention is unmeasurable for ~11 days, so a missed day in the
    # first week isn't caught -- acceptable for a daily grinder; the pile still
    # comes due, it just doesn't slow new words.)
    if ret is None:
        return MAX_NEW_PER_DAY, None
    if ret >= RETENTION_TARGET:
        return MAX_NEW_PER_DAY, ret
    # Scale linearly from the floor at 50% retention up to the ceiling at target.
    span = max(RETENTION_TARGET - 0.5, 1e-6)
    frac = max(0.0, (ret - 0.5) / span)
    allowed = int(MIN_NEW_PER_DAY + frac * (MAX_NEW_PER_DAY - MIN_NEW_PER_DAY))
    return max(MIN_NEW_PER_DAY, min(MAX_NEW_PER_DAY, allowed)), ret


def tense_retention(conn, mood: str, tense: str) -> tuple[float | None, int]:
    """(retention, n) on MATURE conjugation cards for one tense. Mastery gate input.

    Mature-only, mirroring measured_retention -- and for the same reason. A raw
    pass rate here was a measured bug (confirmed by app/sim.py): a freshly
    introduced cell answered right ONCE, never retained overnight, counted as
    mastery. At an 85% pass rate that unlocked passato prossimo on day 2 instead
    of the day-14 nudge; at 95% the whole ladder collapsed -- defeating the
    progressive-unlock design for exactly the competent learners it's meant to
    pace. The gate must measure RETENTION (cells that held across a night), not
    first-exposure correctness, so we count only reviews whose stability GOING IN
    was already mature. LAG gives that per-card, same as measured_retention.

    HONEST CONSEQUENCE (measured via sim.py): a cell's first MATURE review lands
    ~day 14 -- the passato prossimo nudge day itself -- so at a realistic pace
    the DATE NUDGES drive unlocking and the mastery path is a rare bonus that
    only fires for a fast (sub-3s -> Easy) learner. The ladder is now effectively
    a sensible fixed calendar, NOT "mastery unlocks early for everyone". Good
    pacing; just not what the name implies.
    """
    row = conn.execute(
        """
        WITH hist AS (
            SELECT r.rating,
                   LAG(r.stability_after) OVER (
                       PARTITION BY r.card_id ORDER BY r.ts
                   ) AS stability_before
            FROM review r
            JOIN card c ON c.id = r.card_id
            WHERE c.card_type = 'conjugate' AND c.item_key LIKE ?
        )
        SELECT COUNT(*) n, SUM(CASE WHEN rating > 1 THEN 1 ELSE 0 END) ok
        FROM hist
        WHERE stability_before >= ?
        """,
        (f"conj:%:{mood}:{tense}:%", MATURE_STABILITY_DAYS),
    ).fetchone()
    if not row or not row["n"]:
        return None, 0
    return row["ok"] / row["n"], row["n"]


def unlocked_tenses(conn, day_index: int) -> list[tuple[str, str, str]]:
    """Which tenses are open today, as [(mood, tense, label), ...].

    A tense opens when the PREVIOUS one is holding (mastery), or when its day
    arrives (nudge) -- whichever comes first. Mastery alone can stall forever;
    the date alone would dump passato prossimo on him while the presente is
    still shaky. Once open, a tense stays open: re-locking mid-deck would
    orphan cards that already have SRS state.
    """
    out = []
    for i, (mood, tense, day, label) in enumerate(TENSE_LADDER):
        if day is None:
            out.append((mood, tense, label))
            continue
        row = conn.execute(
            "SELECT unlocked_at FROM tense_unlock WHERE tense=?", (f"{mood}:{tense}",)
        ).fetchone()
        if row and row["unlocked_at"]:
            out.append((mood, tense, label))
            continue
        prev_mood, prev_tense = TENSE_LADDER[i - 1][0], TENSE_LADDER[i - 1][1]
        ret, n = tense_retention(conn, prev_mood, prev_tense)
        mastered = ret is not None and n >= UNLOCK_MIN_CARDS and ret >= UNLOCK_RETENTION
        if mastered or day_index >= day:
            conn.execute(
                "INSERT OR REPLACE INTO tense_unlock (tense, unlocked_at) "
                "VALUES (?, datetime('now'))", (f"{mood}:{tense}",))
            conn.commit()
            out.append((mood, tense, label))
        else:
            break   # the ladder is ordered; don't skip ahead
    return out


def productive_count(conn) -> int:
    """The headline number: words he can actually produce EN->IT.

    Directly measured -- no composite, no score, no XP. But "measured" has to
    mean measured: stability >= 7 alone counted ONE sub-3-second correct answer
    as a word he can produce. The fast path grades Easy (see rating_for), and a
    first Easy answer lands at stability 8.30 -- straight past the threshold, on
    a word he saw once. With 232 imported Duolingo words the headline would have
    read ~25 on day 1, for words he'd fail on day 9.

    So it also requires retrieval on TWO DIFFERENT DAYS. One answer is evidence
    he recognised it; two, separated by a night's forgetting, is evidence he
    KNOWS it. That's the number worth betting on in Milan, and it's smaller and
    slower than the flattering one on purpose.
    """
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM card c
        WHERE c.card_type = 'produce_word'
          AND c.stability >= ?
          AND c.state = 2
          AND (SELECT COUNT(DISTINCT date(r.ts)) FROM review r
               WHERE r.card_id = c.id AND r.rating > 1) >= 2
        """,
        (MATURE_STABILITY_DAYS,),
    ).fetchone()
    return row["n"] if row else 0
