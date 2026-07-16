"""Populate `alternate`: other Italian words that answer the same English prompt.

WHY THIS MATTERS MORE THAN IT LOOKS
-----------------------------------
Cards are EN->IT production: he sees a gloss, he types the Italian. The grader
(`app/grading.py`) accepts `[target] + alternates` and NOTHING else. Every other
real Italian word is WRONG or WRONG_WORD -- and `app/scheduler.py` maps BOTH to
`Rating.Again`, which RESETS the FSRS card.

So a missing alternate does not merely mark him wrong. He types a word that is
correct, the app calls it wrong, and then destroys the card's history. That is
the fastest way to get an app deleted.

    prompt "really, in fact"   target davvero   he types veramente  -> WRONG, reset
    prompt "now"               target adesso    he types ora        -> WRONG, reset
    prompt "nothing"           target niente    he types nulla      -> WRONG, reset

WHY THE OLD RULE UNDER-GROUPED (54 rows for 2524 words)
--------------------------------------------------------
The previous version keyed on the ENTIRE normalised gloss, so it only ever
linked words whose whole prompt string was byte-identical. `davvero`
("really, in fact") and `veramente` ("really, indeed, actually, truly") never
matched, and 94% of real collisions stayed uncovered.

That whole-gloss rule was itself a fix for a real earlier bug: keying on
individual senses grouped five unrelated words because each gloss contained
"etc". So the fix cannot be "just match senses" -- that reintroduces it.

WHY NO DETERMINISTIC RULE CAN WORK HERE
---------------------------------------
Sense-matching alone is not rescuable by tightening the rule, because the
failures are English polysemy and are invisible to every available signal:

    'race'  razza[noun] "race, breed (of animal)"  vs  gara[noun] "race, contest"
    'hand'  mano[noun] "hand"                      vs  consegnare[verb] "to hand over"
    'only'  solo[adj] "only, just"                 vs  unico[adj] "only, sole, single"

`razza`/`gara` share a sense, share a POS, and both hold it at sense 0. Every
deterministic feature says "group them"; they are not interchangeable.

And the obvious guards are actively wrong in this data:
  * POS is NOISY. `proprio` is tagged adj but is adverbial in "really";
    `ora` is tagged noun ("now; hour"); `avvenire` is tagged noun. Gating on
    same-POS would REJECT proprio/davvero, ora/adesso and avvenire/succedere --
    three of the cases we must cover. Yet meglio[adv]/migliore[adj] must stay
    split. POS predicts nothing on its own.
  * Sense position is NOISY. `stare` holds "to stay" at sense 1, and
    stare/restare/rimanere is a group we want.
  * "Shared by >6 words = junk" (the old guard) is now a near no-op: exactly
    ONE sense ('just') is shared by >6 words, and it is half-legitimate
    (solo/soltanto/solamente really are "just").

So: senses generate CANDIDATES, and an LLM adjudicates each candidate. The
deterministic layer is deliberately loose (recall); the LLM is the precision
layer. This is the same keyless `claude -p` pattern as `review_deck.py`.

WHAT GETS EXCLUDED, AND WHY
---------------------------
The adjudicator rejected 1288 of 2192 directions (59%). The classes it removes:
  * English puns -- the same English STRING, different SENSE. razza/gara
    ("race"), mano/consegnare ("hand"), fonte/salto ("spring"),
    arrabbiato/matto ("mad"), bello/buono ("nice"). This is the big one.
  * Real POS differences that would teach a grammar error: meglio/migliore
    ("better", adv vs adj), probabile/probabilmente, colore/colorare.
  * Near-synonyms that are not actually swappable: solo/unico ("ho solo tre
    euro", never "ho unico tre euro"), esperto/professionista, giacca/cappotto.
It does NOT reject a word for being narrower than the prompt: the prompt "now;
hour" lists several senses and he cannot know which one is wanted, so `adesso`
must be accepted. That mistake is what made the first pass useless.

WHY THREE VOTES
---------------
The adjudicator is only 85.3% self-consistent (measured: re-running the same
criterion over a random 150 pairs reproduced 256/300 directional verdicts). The
disagreement is not uniform -- it lands almost entirely on genuinely borderline
pairs. So each pair is judged VOTES times and the majority wins; 18% of pairs
come back split, and those are printed rather than hidden.

DIRECTION
---------
Judged per DIRECTION, because the grader is directional: `alternate.word_id` is
the word whose PROMPT is on screen, and `text` is what he may type instead.
"Is `proprio` ok when the prompt is davvero's gloss?" and the reverse are two
different questions with two different prompts, so they get two verdicts.

CACHING / REPRODUCIBILITY
-------------------------
Every adjudication is cached to `pipeline/build/alternates_verified.json`, keyed
by the exact gloss text it was made about. So this is a one-time cost: re-runs,
and the run against the real content.db, are offline and deterministic. If a
gloss changes, that pair is re-adjudicated automatically.

If the LLM is unavailable and there are unadjudicated pairs, we ABORT rather
than write. Guessing in either direction is worse than leaving today's data
alone: unverified alternates teach real errors.

USAGE
-----
    python build_alternates.py                      # real data/content.db
    python build_alternates.py --db /tmp/x/alt.db   # scratch copy
    python build_alternates.py --dry-run            # adjudicate + report, no write
    python build_alternates.py --report             # coverage audit only, no LLM
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
DEFAULT_DB = ROOT / "data" / "content.db"
CACHE = Path(__file__).parent.parent / "build" / "alternates_verified.json"

BATCH = 25          # pairs per claude -p call
WORKERS = 5         # concurrent claude -p calls
TOP = 200           # "top-N" for the coverage report

# Independent adjudications per pair; majority wins.
#
# Measured, not guessed: re-running the SAME criterion over a random 150 pairs
# reproduced only 85.3% of the directional verdicts (256/300). The noise is not
# spread evenly -- clear pairs (razza/gara, niente/nulla) are stable, and the
# disagreement concentrates on genuinely borderline judgments where two fluent
# speakers might also differ (bicchiere/tazza "glass vs cup", forza/potenza
# "strength vs power", girare/agitare "stir vs shake"). One sample of a coin
# flip is not an answer, so take three and use the majority. Splits are recorded
# so the borderline calls stay auditable instead of looking decisive.
VOTES = 3

# Bump when the adjudication CRITERION changes, to invalidate cached verdicts
# that were made under the old one. (Cheap to forget, expensive to debug: the
# cache is keyed by gloss text, so without this a reworded prompt silently keeps
# every stale verdict.)
#   v1: first pass -- wrongly required B to cover EVERY sense in A's prompt,
#       which rejected adesso/ora and davvero/proprio.
#   v2: pun test (same English string != same sense) made primary and explicit,
#       sense-subset generosity made secondary.
PROMPT_VERSION = 2

PAREN = re.compile(r"\([^)]*\)")

# Senses that carry no meaning and would group unrelated words. This is the
# guard the old comment was worried about ("five unrelated words grouped
# because each gloss contained 'etc'"). Kept deliberately SHORT: the LLM is the
# real filter, and over-stoplisting silently drops legitimate groups -- 'so'
# looks like junk but cosi/allora/dunque/talmente is a genuine group.
JUNK_SENSES = {
    "etc", "etcetera", "et cetera", "eg", "ie", "e g", "i e",
    "esp", "especially", "also", "used", "usually", "often", "sometimes",
    "someone", "something", "somebody", "sth", "sb", "oneself", "itself",
    "informal", "formal", "literally", "figuratively", "colloquial", "slang",
    "variant", "form", "plural", "singular", "feminine", "masculine",
    "of", "the", "an", "or", "and", "as", "at", "in", "on", "it", "to",
}
MIN_SENSE_LEN = 2      # kills single letters and stray particles
MAX_GROUP = 8          # a sense shared by more than this is not a real sense

PROMPT = """You are auditing the ANSWER KEY of an Italian vocabulary drill built for an \
English speaker who is moving to Milan. Your judgment is the only thing standing between him \
and an app that punishes him for being right.

Cards are EN->IT production. He sees an English PROMPT -- which is the target word's full gloss \
string, shown to him VERBATIM -- and types the Italian word. The grader accepts the target plus \
a list of "alternates", and nothing else. Anything else is marked WRONG and his spaced-repetition \
card is RESET to zero.

So: a MISSING alternate tells him a correct answer is wrong and destroys his progress on that card. \
A WRONG alternate teaches him a real Italian error. Both are real costs. Be accurate, not generous \
and not stingy.

Each PAIR below is two Italian words that share an English sense. Judge EACH DIRECTION separately:
  "b_for_a": the card shows prompt A_GLOSS (the expected answer is A). He types B. Must B be ACCEPTED?
  "a_for_b": the card shows prompt B_GLOSS (the expected answer is B). He types A. Must A be ACCEPTED?

Apply these two steps IN ORDER. Step 1 decides most pairs and OVERRIDES step 2.

STEP 1 -- THE PUN TEST. Do this first, and let it win.
These two glosses share an English word. Ask: does that English word MEAN THE SAME THING in both \
glosses? English is riddled with homonyms and this deck is full of them, so the answer is often NO. \
If the shared English word denotes DIFFERENT things in the two glosses, answer FALSE in BOTH \
directions and stop -- the words are not synonyms at all, they merely collided in English.

  mettere "to put, to set" vs stabilire "to establish, to set" -> FALSE. Both contain "to set", but \
mettere's "set" means to PLACE an object down, and stabilire's "set" means to ESTABLISH/FIX (a date, \
a rule). Different meanings, so `stabilire` is NOT an answer to "to put, to set".
  razza "race, breed (of animal)" vs gara "race, contest" -> FALSE (ethnicity vs competition).
  mano "hand" vs consegnare "to give, hand over" -> FALSE (body part vs handing something over).
  fonte "spring (of water)" vs salto "jump, spring" -> FALSE.
  arrabbiato "angry, mad" vs matto "crazy, mad" -> FALSE (mad=angry vs mad=insane).
A shared English STRING is not a shared SENSE. This is the single most important judgment you make.

STEP 2 -- only if the shared word means the SAME thing in both glosses.
A gloss lists SEVERAL senses ("now; hour" / "only, just; alone" / "to be (in a place or state); to \
stay"). He sees that whole string and has NO WAY to know which listed sense the card wants. So:

  ACCEPT B if B correctly and idiomatically renders the shared sense.

B does NOT have to cover the prompt's OTHER senses. B being NARROWER than the prompt is normal and \
is NOT a reason to reject. "now; hour" + he types `adesso` -> ACCEPT (adesso renders "now", which is \
listed; that adesso cannot mean "hour" is IRRELEVANT -- he was never told the card wanted "hour"). \
"only, just; alone" + `soltanto` -> ACCEPT. "to be (in a place or state); to stay" + `rimanere` -> \
ACCEPT ("to stay" is listed and rimanere renders it).

Rejecting a word because it "misses one of the other senses in the prompt" is the most common \
mistake on this task after failing the pun test. Do not make it.

Still answer FALSE at step 2 when:
 - Swapping them would produce a real grammar error: meglio (adverb "better") vs migliore \
(adjective "better") -- "e meglio cosi" vs "il migliore" are not interchangeable -> FALSE.
 - They are not truly synonyms for the shared sense even though it is the same sense: unico \
"sole/single" vs solo "only/just" -- "ho solo tre euro" is right, "ho unico tre euro" is not.

Answer TRUE for genuinely interchangeable synonyms, INCLUDING when one is narrower: \
davvero/veramente/proprio "really"; adesso/ora "now"; niente/nulla "nothing"; \
succedere/capitare/accadere "to happen"; nemmeno/neanche "not even"; soltanto/solamente/solo "only"; \
stare/restare/rimanere "to stay". ALL of these must be TRUE IN BOTH DIRECTIONS.

IMPORTANT: the part-of-speech tags in this data are NOISY and you should not trust them. \
`proprio` is tagged adj but is adverbial in the "really" sense; `ora` is tagged noun because of \
"hour"; `avvenire` is tagged noun but means "to happen". Judge the WORDS AS USED, not the tags. \
(But a REAL adverb/adjective difference like meglio/migliore is still disqualifying.)

Return ONLY a JSON array, one object per pair id, no prose:
[{"id": 1, "b_for_a": true, "a_for_b": false, "why": "<max 8 words>"}]

PAIRS:
"""


def senses(gloss: str) -> list[str]:
    """Split a gloss into its individual English senses.

    "to be (in a place or state); to stay" -> ["to be", "to stay"]
    """
    g = PAREN.sub(" ", gloss.lower())
    out = []
    for s in re.split(r"[,;/]| - |—", g):
        s = re.sub(r"[^a-z\s']", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        if s and s not in out:
            out.append(s)
    return out


def sense_key(s: str) -> str | None:
    """Normalised, junk-guarded grouping key for one sense, or None to drop it."""
    s = s.strip()
    if s in JUNK_SENSES:
        return None
    bare = re.sub(r"^to\s+", "", s)
    if len(bare) < MIN_SENSE_LEN or bare in JUNK_SENSES:
        return None
    return s


def candidate_pairs(rows) -> dict[tuple[int, int], list[str]]:
    """All (word_a, word_b) that share at least one non-junk sense.

    Deliberately loose -- recall is this layer's only job. The LLM decides.
    """
    by_sense: dict[str, list] = defaultdict(list)
    for r in rows:
        for s in senses(r["gloss"]):
            k = sense_key(s)
            if k:
                by_sense[k].append(r)

    pairs: dict[tuple[int, int], list[str]] = defaultdict(list)
    for s, ws in by_sense.items():
        if not (2 <= len(ws) <= MAX_GROUP):
            continue
        for i, a in enumerate(ws):
            for b in ws[i + 1:]:
                if a["id"] == b["id"]:
                    continue
                key = (a["id"], b["id"]) if a["id"] < b["id"] else (b["id"], a["id"])
                pairs[key].append(s)
    return pairs


def cache_key(a, b) -> str:
    """Keyed by gloss text AND criterion version, so that either an edited gloss
    or a changed adjudication criterion invalidates the affected verdicts."""
    return (f"v{PROMPT_VERSION}|{a['lemma']}|{a['pos']}|{a['gloss']}"
            f"||{b['lemma']}|{b['pos']}|{b['gloss']}")


def call_claude(payload: str) -> list:
    try:
        r = subprocess.run(
            ["claude", "-p", PROMPT + payload],
            capture_output=True, text=True, timeout=900,
        )
    except subprocess.TimeoutExpired:
        print("  claude timed out", file=sys.stderr)
        return []
    if r.returncode != 0:
        print(f"  claude failed: {r.stderr[:200]}", file=sys.stderr)
        return []
    txt = r.stdout.strip()
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        print(f"  no JSON array: {txt[:160]}", file=sys.stderr)
        return []
    try:
        return json.loads(txt[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  bad JSON: {e}", file=sys.stderr)
        return []


def tally(v: dict) -> dict:
    """Fold a pair's votes into a majority verdict."""
    votes = v["votes"]
    n = len(votes)
    ba = sum(bool(x["b_for_a"]) for x in votes)
    ab = sum(bool(x["a_for_b"]) for x in votes)
    v["b_for_a"] = ba * 2 > n
    v["a_for_b"] = ab * 2 > n
    v["split"] = bool(0 < ba < n or 0 < ab < n)   # the adjudicator disagreed with itself
    v["why"] = votes[-1].get("why", "")
    return v


def adjudicate(todo, cache):
    """Run ONE round of LLM verification over `todo`, appending a vote per pair."""
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    print(f"adjudicating {len(todo)} pairs in {len(batches)} calls "
          f"({WORKERS} concurrent)...", file=sys.stderr)

    def run(bi_batch):
        bi, batch = bi_batch
        lines = []
        for n, (a, b, shared) in enumerate(batch, 1):
            lines.append(
                f'{n}. A={a["lemma"]} [{a["pos"]}] A_GLOSS="{a["gloss"]}"\n'
                f'   B={b["lemma"]} [{b["pos"]}] B_GLOSS="{b["gloss"]}"\n'
                f'   shared sense(s): {", ".join(shared)}'
            )
        out = call_claude("\n".join(lines))
        print(f"  batch {bi + 1}/{len(batches)}: {len(out)}/{len(batch)} verdicts",
              file=sys.stderr)
        return batch, out

    done = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for batch, out in ex.map(run, enumerate(batches)):
            for v in out:
                try:
                    idx = int(v["id"]) - 1
                except (KeyError, ValueError, TypeError):
                    continue
                if not (0 <= idx < len(batch)):
                    continue
                a, b, shared = batch[idx]
                e = cache.setdefault(cache_key(a, b), {
                    "a": a["lemma"], "b": b["lemma"], "shared": shared, "votes": [],
                })
                e["votes"].append({
                    "b_for_a": bool(v.get("b_for_a")),
                    "a_for_b": bool(v.get("a_for_b")),
                    "why": str(v.get("why", ""))[:80],
                })
                tally(e)
                done += 1
    return done


def load_cache() -> dict:
    """Load cached adjudications made under the CURRENT criterion.

    Verdicts from an older PROMPT_VERSION are dropped, not migrated: they answer
    a different question. Single-verdict entries from before vote-counting are
    kept and counted as one vote.
    """
    if not CACHE.exists():
        return {}
    out = {}
    for k, v in json.loads(CACHE.read_text()).items():
        if not k.startswith(f"v{PROMPT_VERSION}|"):
            continue
        if "votes" not in v:
            v["votes"] = [{"b_for_a": v.get("b_for_a"), "a_for_b": v.get("a_for_b"),
                           "why": v.get("why", "")}]
        out[k] = tally(v)
    return out


def save_cache(cache: dict):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1, sort_keys=True))


def report(rows, pairs, cache, conn):
    """Coverage audit: how many collisions are adjudicated, and how many of the
    ACCEPTED ones actually made it into `alternate`."""
    have = defaultdict(set)
    for r in conn.execute("SELECT word_id, text FROM alternate"):
        have[r["word_id"]].add(r["text"])
    byid = {r["id"]: r for r in rows}

    tot = top = unadj = top_unadj = uncov = top_uncov = 0
    for (ia, ib), shared in pairs.items():
        a, b = byid[ia], byid[ib]
        is_top = a["rank"] <= TOP or b["rank"] <= TOP
        tot += 1
        top += is_top
        v = cache.get(cache_key(a, b))
        if v is None:
            unadj += 1
            top_unadj += is_top
            continue
        missing = ((v["b_for_a"] and b["lemma"] not in have[ia])
                   or (v["a_for_b"] and a["lemma"] not in have[ib]))
        if missing:
            uncov += 1
            top_uncov += is_top
    print(f"\n=== coverage ===", file=sys.stderr)
    print(f"  candidate collision pairs      {tot:5d}   (top-{TOP}: {top})", file=sys.stderr)
    print(f"  unadjudicated                  {unadj:5d}   (top-{TOP}: {top_unadj})", file=sys.stderr)
    print(f"  accepted but MISSING from db   {uncov:5d}   (top-{TOP}: {top_uncov})", file=sys.stderr)
    return top_unadj + top_uncov


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("ITALIANO_DB", str(DEFAULT_DB)),
                    help="content.db to write (default: the real one)")
    ap.add_argument("--dry-run", action="store_true", help="adjudicate but do not write")
    ap.add_argument("--report", action="store_true", help="audit only; no LLM, no write")
    args = ap.parse_args()

    print(f"db: {args.db}", file=sys.stderr)
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, lemma, pos, gloss, rank FROM word").fetchall()
    byid = {r["id"]: r for r in rows}

    pairs = candidate_pairs(rows)
    cache = load_cache()
    print(f"{len(rows)} words -> {len(pairs)} candidate collision pairs; "
          f"{len(cache)} cached adjudications", file=sys.stderr)

    if args.report:
        report(rows, pairs, cache, conn)
        return

    for rnd in range(VOTES):
        todo = [(byid[ia], byid[ib], shared) for (ia, ib), shared in pairs.items()
                if len(cache.get(cache_key(byid[ia], byid[ib]), {}).get("votes", [])) <= rnd]
        if not todo:
            continue
        print(f"\n--- vote {rnd + 1}/{VOTES} ---", file=sys.stderr)
        got = adjudicate(todo, cache)
        save_cache(cache)
        if got < len(todo):
            # Fail closed. An unverified alternate teaches a real error; writing
            # a partial set silently would be worse than leaving the db alone.
            print(f"\nABORT: {len(todo) - got} pairs unadjudicated (claude -p "
                  f"unavailable?). Nothing written. Re-run to resume -- votes "
                  f"already obtained are cached.", file=sys.stderr)
            sys.exit(1)

    short = [k for k in (cache_key(byid[ia], byid[ib]) for ia, ib in pairs)
             if len(cache[k]["votes"]) < VOTES]
    if short:
        print(f"\nABORT: {len(short)} pairs have <{VOTES} votes. Nothing written.",
              file=sys.stderr)
        sys.exit(1)

    accepted = []   # (target_word_id, typed_lemma)
    rejected = 0
    for (ia, ib) in pairs:
        a, b = byid[ia], byid[ib]
        v = cache[cache_key(a, b)]
        if v["b_for_a"]:
            accepted.append((ia, b["lemma"]))
        else:
            rejected += 1
        if v["a_for_b"]:
            accepted.append((ib, a["lemma"]))
        else:
            rejected += 1

    if args.dry_run:
        print(f"\n[dry-run] would write {len(accepted)} alternates "
              f"({rejected} directions rejected)", file=sys.stderr)
        return

    before = conn.execute("SELECT COUNT(*) c FROM alternate").fetchone()["c"]
    conn.execute("DELETE FROM alternate")
    conn.executemany("INSERT INTO alternate (word_id, text) VALUES (?,?)", accepted)
    conn.commit()

    n_words = conn.execute(
        "SELECT COUNT(DISTINCT word_id) c FROM alternate").fetchone()["c"]
    print(f"\nalternate: {before} -> {len(accepted)} rows across {n_words} words "
          f"({rejected} directions rejected as non-synonyms)", file=sys.stderr)

    splits = [cache[cache_key(byid[ia], byid[ib])] for ia, ib in pairs
              if cache[cache_key(byid[ia], byid[ib])]["split"]]
    print(f"\n{len(splits)} pairs were a SPLIT vote ({len(splits) / len(pairs) * 100:.0f}%) "
          f"-- decided by majority, genuinely borderline:", file=sys.stderr)
    for v in splits[:12]:
        print(f'  {v["a"]:14}<->{v["b"]:14} '
              f'{sum(x["b_for_a"] for x in v["votes"])}/{len(v["votes"])} & '
              f'{sum(x["a_for_b"] for x in v["votes"])}/{len(v["votes"])}  {v["why"]}',
              file=sys.stderr)

    report(rows, pairs, cache, conn)

    print("\n=== now accepted (was WRONG + card reset) ===", file=sys.stderr)
    for lemma in ("davvero", "adesso", "niente", "solo", "succedere", "nemmeno",
                  "stare", "meglio"):
        r = conn.execute("SELECT id, gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
        if not r:
            continue
        alts = [x[0] for x in conn.execute(
            "SELECT text FROM alternate WHERE word_id=?", (r["id"],))]
        print(f'  {lemma:11} "{r["gloss"][:38]:38}" <- {", ".join(sorted(alts)) or "(none)"}',
              file=sys.stderr)


if __name__ == "__main__":
    main()
