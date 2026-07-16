"""Accept every Italian a competent learner could correctly produce from the
English prompt.

THE dominant friction in the app, measured by two independent audits: roughly
one sentence card in three or four rejects an answer that is correct Italian.
`grade_sentence` (app/grading.py) is exact-match against target+alternates, then
positional tokens requiring identical word count -- so under-determination isn't
a soft penalty, it's a hard rejection, and a hard rejection is `Rating.Again`:
the card RESETS. Being marked wrong when you're right is the single fastest way
to stop trusting a grader, and the fastest way back to Duolingo.

Two defect classes, one cause -- correct Italian that isn't in the accept-set:

  REGISTER      English "you" carries no register OR number. Italian has three.
                "Could you give me a hand?" accepted only `Mi può dare una mano?`
                -- `Mi puoi dare una mano?` rejected. ~131 sentences are locked
                to one of tu/Lei/voi. An audit hand-counted them because REGEX
                CANNOT: bare `può` is formal address AND literally "he/she", and
                impersonal `si` is neither. My own regex found 7 of ~39.

  UNDER-SPEC    "I left my phone" -> `Ho lasciato il telefono` (possessive
                dropped; `il mio telefono` rejected). "We need to leave early"
                -> `Bisogna partire presto` (`Dobbiamo partire presto`
                rejected). "I'm not coming" -> `Non vado` (`Non vengo` --
                the literal, correct answer -- rejected).

The mechanism already exists: ~30 sentences carry cross-register alternates
(#79 has both `Tu sei di qui` and `Lei è di qui`). It was just applied
inconsistently. This applies it everywhere.

NOT loosening the grader. `grade_sentence` is right to catch `andato`/`andata`
and wrong-word swaps -- that's what the card teaches. The fix is to enumerate
what's CORRECT, not to stop checking.

Cached by (sentence, prompt version): re-runs are free and offline.
"""

import json
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = Path(sys.argv[1]) if len(sys.argv) > 1 else BASE.parent / "data" / "content.db"
CACHE = BASE / "build" / "widen_cache.json"
BATCH = 20
WORKERS = 4
PROMPT_VERSION = 2          # bump to invalidate the cache

PROMPT = """You are an Italian examiner marking a translation drill. The learner \
sees ENGLISH and types ITALIAN. You are given the English prompt and the ONE \
answer currently accepted.

List every OTHER Italian sentence a competent learner could correctly produce \
FROM THAT EXACT ENGLISH. These will be accepted as correct, so they must be \
genuinely right.

Include:
- The other REGISTER and NUMBER when English "you" doesn't specify: tu / Lei / \
voi. "Can you help me?" -> puoi / può / potete.
- Correct possessive variants when English says "my/your" and the Italian drops \
it (or vice versa): `il telefono` / `il mio telefono`.
- Correct subject-pronoun variants: Italian drops them; `Non è riuscita` and \
`Lei non è riuscita` are both right.
- Genuine synonym constructions for the same English: "We need to" -> \
`Dobbiamo` / `Bisogna`. "I'm not coming" -> `Non vengo` / `Non vado`.
- Natural word-order variants, including clitic position: `Posso farlo` / \
`Lo posso fare`.

Do NOT include (these are REAL failures from the last run — each one would be marked CORRECT and would teach the learner an error):
- Anything ungrammatical. `Ci sono altri tipi?` -> `Ce ne sono altri tipi?` is WRONG: `ne` cannot co-occur with the explicit noun it stands for.
- Anything that ADDS a word the English doesn't say. "affects me closely" -> `mi riguarda MOLTO da vicino` (adds "very"); "are very important" -> `sono molto importanti DAVVERO` (adds "really"). If it isn't in the English, it isn't an accepted answer.
- Unnatural word order. `alla prossima fermata` is Italian; `alla fermata prossima` is not. Only reorder where a native actually would.
- Anything that changes the meaning, register of the CONTENT (not the address), or drops information the English carries. If the English says "sir", keep it.
- Gender variants of the speaker (handled elsewhere).
- Trivial punctuation or capitalisation changes (already forgiven).

When unsure, LEAVE IT OUT. A missing alternate costs one rejected answer; a wrong one silently teaches bad Italian to every future review. Returning [] is correct and common.

Return ONLY a JSON array, same order, one object per input. Empty list is a \
valid and common answer:
[{"id": 246, "alts": ["Mi puoi dare una mano?", "Mi potete dare una mano?"]}, \
{"id": 3, "alts": []}]

Items:
"""


def load_cache():
    if CACHE.exists():
        try:
            d = json.loads(CACHE.read_text())
            if d.get("v") == PROMPT_VERSION:
                return d.get("by_text", {})
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def ask(batch):
    payload = "\n".join(
        json.dumps({"id": r["id"], "en": r["en"], "accepted": r["it"]},
                   ensure_ascii=False) for r in batch)
    try:
        p = subprocess.run(["claude", "-p", PROMPT + payload],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        print("  batch timed out", file=sys.stderr)
        return []
    if p.returncode != 0:
        print(f"  claude failed: {p.stderr[:100]}", file=sys.stderr)
        return []
    i, j = p.stdout.find("["), p.stdout.rfind("]")
    if i < 0 or j < 0:
        return []
    try:
        return json.loads(p.stdout[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  bad JSON: {e}", file=sys.stderr)
        return []


def main():
    if not shutil.which("claude"):
        # Loud, not fatal. The deck is usable without this -- just stricter than
        # it should be. Dying here would take the rebuild down over an optional
        # pass, which is the exact bug `rebuild.sh --fast` has.
        print("  claude not on PATH -- skipping. ~1 sentence card in 3-4 will "
              "reject a correct answer until this runs.", file=sys.stderr)
        return

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, en, it FROM sentence ORDER BY id").fetchall()
    cache = load_cache()

    todo = [r for r in rows if r["it"] not in cache]
    print(f"  {len(rows)} sentences, {len(rows) - len(todo)} cached, "
          f"{len(todo)} to adjudicate -> {(len(todo) + BATCH - 1) // BATCH} calls, "
          f"{WORKERS} workers", file=sys.stderr)

    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    if batches:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for batch, out in zip(batches, ex.map(ask, batches)):
                by_id = {r["id"]: r for r in batch}
                for v in out:
                    r = by_id.get(v.get("id"))
                    if not r:
                        continue
                    alts = [a for a in (v.get("alts") or [])
                            if isinstance(a, str) and a.strip()]
                    cache[r["it"]] = alts
                CACHE.parent.mkdir(exist_ok=True)
                CACHE.write_text(json.dumps(
                    {"v": PROMPT_VERSION, "by_text": cache}, ensure_ascii=False))

    added = skipped = 0
    for r in rows:
        have = {x[0] for x in conn.execute(
            "SELECT text FROM sentence_alt WHERE sentence_id=?", (r["id"],))}
        for a in cache.get(r["it"], []):
            a = a.strip()
            # Never accept the target twice, and never accept something that
            # isn't a sentence. A degenerate alt (identical to the target) is a
            # row that does nothing; a wildly different word count is the model
            # having rewritten the sentence rather than varied it.
            if not a or a == r["it"] or a in have:
                continue
            if abs(len(a.split()) - len(r["it"].split())) > 4:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO sentence_alt (sentence_id, text) VALUES (?,?)",
                (r["id"], a))
            have.add(a)
            added += 1
    conn.commit()

    n = conn.execute("SELECT COUNT(*) c FROM sentence_alt").fetchone()["c"]
    cov = conn.execute(
        "SELECT COUNT(DISTINCT sentence_id) c FROM sentence_alt").fetchone()["c"]
    print(f"\n  +{added} alternates ({skipped} rejected as rewrites)", file=sys.stderr)
    print(f"  sentence_alt: {n} rows over {cov}/{len(rows)} sentences "
          f"({n / max(len(rows), 1):.2f} per sentence)", file=sys.stderr)


if __name__ == "__main__":
    main()
