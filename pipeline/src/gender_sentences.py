"""Give first-person sentences a feminine reading, so a woman isn't told she's
wrong about her own life.

`grade_sentence` deliberately catches `andato`/`andata`, and it is RIGHT to: for
third person ("Maria è andata"), typing `andato` really is an agreement error and
that's what the card exists to teach. So the grader must not be loosened. But for
a FIRST-PERSON self-statement the same rule punishes the truth:

    "I was born in London."   ->  Sono nato a Londra.
    she types                     Sono nata a Londra.     (correct — about her)
    she gets                      wrong_word -> Again -> the card RESETS
                                  "'nata' is a word, but not the one here"

So the variant is stored PER SENTENCE: only the sentence knows whether its
participle agrees with the speaker or with somebody else.

WHY AN LLM AND NOT A RULE. I wrote the rule first -- "a participle after a
1st-singular `sono`" -- with a stoplist of words that don't agree. It produced 58
variants, 14 of them fabricated Italian:

    Questi giorni sono molto belli.   ->  sono MOLTA belli     (adverb, invariable)
    Sono contro, non voglio farlo.    ->  Sono CONTRA          (preposition)
    Non so dove sono adesso.          ->  ADESSA               (adverb)
    Sono molto contento di essere qui ->  MOLTA contento       (agreed the adverb,
                                                                not the adjective)
    Sono rimasto colpito da...        ->  rimasta COLPITO      (only half agreed)

Italian is full of invariable adverbs and prepositions ending in -o, and a
stoplist can't enumerate them. Worse, the rule can't tell WHOSE the subject is:
`Questi giorni sono...` is not about the speaker at all. A wrong `it_f` teaches
bad Italian to fix a fairness bug, which is a strictly worse trade than leaving
it -- so this asks something that knows the language.

Cached by sentence text: re-runs are free and offline.
"""

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent.parent
DB = Path(sys.argv[1]) if len(sys.argv) > 1 else BASE / "data" / "content.db"
BATCH = 25

PROMPT = """You are an Italian grammarian. For each sentence, decide whether it \
is a FIRST-PERSON SINGULAR statement about the SPEAKER whose wording changes if \
the speaker is a woman.

If YES, give the sentence exactly as a WOMAN would say it about herself.
If NO, give null.

Rules:
- Only the speaker's own agreement changes. `Maria è andata`, `Questi giorni \
sono belli`, `I medici sono dentro` are NOT about the speaker -> null.
- `sono` is both "I am/went" and "they are/went". If the subject is THEY -> null.
- Invariable words never change: molto, troppo, poco, contro, dietro, adesso, \
dopo, sotto, sopra, ecco, subito... If the only -o word is invariable -> null.
- Change EVERY word that agrees with the speaker, not just the first: \
`Sono rimasto colpito` -> `Sono rimasta colpita`; `sono stato chiaro` -> \
`sono stata chiara`; `Sono molto contento` -> `Sono molto contenta` (molto is \
invariable, contento agrees).
- Keep punctuation, capitalisation and every other word identical.

Return ONLY a JSON array, one object per input, same order:
[{"id": 9, "f": "Sono stata qui, ma non ho potuto."}, {"id": 194, "f": null}]

Sentences:
"""


def ask(rows):
    payload = "\n".join(f'{{"id": {r["id"]}, "it": {json.dumps(r["it"])}}}'
                        for r in rows)
    r = subprocess.run(["claude", "-p", PROMPT + payload],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f"  claude failed: {r.stderr[:120]}", file=sys.stderr)
        return []
    i, j = r.stdout.find("["), r.stdout.rfind("]")
    if i < 0 or j < 0:
        print(f"  no JSON: {r.stdout[:120]}", file=sys.stderr)
        return []
    try:
        return json.loads(r.stdout[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  bad JSON: {e}", file=sys.stderr)
        return []


def main():
    if not shutil.which("claude"):
        # Loud, and NOT fatal: the deck is still correct without this, just
        # unfair to a female speaker. Dying here would take the whole rebuild
        # down over an optional pass -- the exact bug `rebuild.sh --fast` has.
        print("  claude not on PATH -- skipping the feminine readings. "
              "A female speaker will be marked wrong on ~35 first-person "
              "sentences until this runs.", file=sys.stderr)
        return

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("ALTER TABLE sentence ADD COLUMN it_f TEXT")
    except sqlite3.OperationalError:
        pass  # already there -- CREATE TABLE IF NOT EXISTS never migrates

    # Only sentences that could possibly be about the speaker. Everything else
    # is not worth an LLM call and must stay strictly graded.
    cands = conn.execute(
        "SELECT id, it FROM sentence WHERE it_f IS NULL AND ("
        "  it GLOB '*[Ss]ono *' OR it GLOB '*[Mm]i sono *' OR it GLOB '*[Mm]e ne sono *')"
    ).fetchall()
    print(f"  {len(cands)} candidate sentences -> "
          f"{(len(cands) + BATCH - 1) // BATCH} claude calls", file=sys.stderr)

    n = 0
    for i in range(0, len(cands), BATCH):
        batch = cands[i:i + BATCH]
        for v in ask(batch):
            fem = v.get("f")
            if not fem or not isinstance(fem, str):
                continue
            orig = next((b["it"] for b in batch if b["id"] == v.get("id")), None)
            if not orig or fem == orig:
                continue
            # Same word count, or it rewrote the sentence rather than agreeing it.
            if len(fem.split()) != len(orig.split()):
                print(f"  #{v['id']} REJECTED (word count): {fem!r}", file=sys.stderr)
                continue
            conn.execute("UPDATE sentence SET it_f=? WHERE id=?", (fem, v["id"]))
            # ...and accept it outright. Accepting both is the safety property:
            # even on a card whose teaching side is wrong, she is never reset.
            conn.execute(
                "INSERT OR IGNORE INTO sentence_alt (sentence_id, text) VALUES (?,?)",
                (v["id"], fem))
            n += 1
        conn.commit()

    print(f"\n{n} first-person sentences given a feminine reading", file=sys.stderr)
    for r in conn.execute(
            "SELECT id, it, it_f FROM sentence WHERE it_f IS NOT NULL ORDER BY id LIMIT 8"):
        print(f"  #{r['id']:<5} {r['it'][:38]:40} -> {r['it_f'][:38]}", file=sys.stderr)


if __name__ == "__main__":
    main()
