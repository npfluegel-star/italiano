"""Tier C: LLM fill for the words the corpus tiers couldn't cover to >=2 examples.

Corpus-first is the rule (kaikki + Tatoeba are real usage), so this runs LAST and
ONLY for the gap: words left with fewer than TARGET audited examples after Tiers
A+B. In practice that's ~175 words, not the whole deck — the coverage measurement
(load_examples.py --report) is what keeps this small and cheap.

Clones sentences.py: claude -p, 4 workers, batches of 12, cache to build JSON,
same i+1 discipline (a reading example for the word at rank N uses only words at
rank <= N so it's parseable when he meets it). load_examples.py then audits these
exactly like the corpus tiers — no free pass for being LLM-written.

Output: build/examples_llm.json — {"lemma","pos","it","en","source":"llm"}.
"""

import json
import sqlite3
import sys
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
OUT = BASE / "build" / "examples_llm.json"

TARGET = 2         # bring every word to at least this many examples
BATCH = 12
WORKERS = 4

PROMPT = """You write short READING examples for an English speaker learning Italian \
for a move to Milan. For each target Italian word below, write TWO example sentences \
that USE that exact word (any inflection is fine), each with a natural English translation.

HARD VOCABULARY CONSTRAINT (the important one): each target has a frequency rank. \
Your sentence may use ONLY content words at least as common as the target \
(rank <= the target's rank). Articles, prepositions, pronouns and conjunctions are \
always fine (il, la, un, di, a, da, in, con, per, che, non, e, ma, mi, ti, si, lo, ne, però, quando...). \
If you can't write a natural sentence under that limit, write a SHORTER, simpler one. \
Never reach for a rarer word.

Keep them SHORT (4 to 9 words), everyday, and unambiguous about what the target means.

Return ONLY a JSON array, no prose:
[{"lemma":"...","it":"...","en":"..."}, {"lemma":"...","it":"...","en":"..."}]

Targets:
"""


def call(payload, tag):
    try:
        r = subprocess.run(["claude", "-p", PROMPT + payload],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        print(f"  {tag}: timeout", file=sys.stderr)
        return []
    if r.returncode != 0:
        print(f"  {tag}: claude failed", file=sys.stderr)
        return []
    txt = r.stdout
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        return []
    try:
        return json.loads(txt[i:j + 1])
    except json.JSONDecodeError:
        return []


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    gap = conn.execute(
        """SELECT w.lemma, w.pos, w.gloss, w.rank
           FROM word w
           LEFT JOIN (SELECT item_key, COUNT(*) c FROM example GROUP BY item_key) e
             ON e.item_key = w.item_key
           WHERE COALESCE(e.c, 0) < ?
           ORDER BY w.rank""", (TARGET,)).fetchall()
    print(f"{len(gap)} words under {TARGET} examples -> LLM fill", file=sys.stderr)
    if not gap:
        OUT.write_text("[]")
        return

    pos_of = {r["lemma"]: r["pos"] for r in gap}
    batches = [gap[i:i + BATCH] for i in range(0, len(gap), BATCH)]

    def run(idx_batch):
        idx, batch = idx_batch
        payload = "\n".join(
            f'- {w["lemma"]} [{w["pos"]}] rank={w["rank"]} means="{w["gloss"]}"'
            for w in batch)
        got = call(payload, f"batch {idx+1}")
        print(f"  batch {idx+1}/{len(batches)}: {len(got)}", file=sys.stderr)
        return got

    out = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for got in ex.map(run, enumerate(batches)):
            for s in got:
                lem = s.get("lemma")
                if lem in pos_of and s.get("it") and s.get("en"):
                    out.append({"lemma": lem, "pos": pos_of[lem],
                                "it": s["it"], "en": s["en"], "source": "llm"})
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"\ngenerated {len(out)} llm examples -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
