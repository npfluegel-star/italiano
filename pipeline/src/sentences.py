"""Generate the sentence pool: practical Milan phrases + grammar vehicles.

Nick: "You need to build sentences. That's actually how my brain learns these
words well." Two pools, tagged and interleaved.

THE i+1 CONSTRAINT is the whole trick. A sentence for the word at rank N may
only use words at rank <= N (plus function words, which aren't in the deck but
are unavoidable). That guarantees the sentence is parseable when he meets it:
by the time a word's production card matures, he has almost certainly met
everything more frequent than it, because the deck is frequency-ordered.

Without the constraint, generation happily writes "vorrei prenotare un tavolo
per stasera" for `volere` at rank 8 -- three words he won't meet for months, so
the card tests four things and teaches none.

TWO POOLS:
  practical  -- ordering, directions, shops, apologising. What Milan taxes.
  grammar    -- exists to exercise one structure: essere vs avere, agreement,
                clitic placement. What makes the conjugation drills transfer.

Runs claude -p in parallel (4 workers); ~800 words in batches of 12.
"""

import json
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
OUT = BASE / "build" / "sentences.json"

TOP = 800          # only the words worth knowing this well
BATCH = 12
WORKERS = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS sentence (
    id         INTEGER PRIMARY KEY,
    item_key   TEXT NOT NULL,       -- the word this sentence belongs to
    kind       TEXT NOT NULL,       -- practical | grammar
    it         TEXT NOT NULL,
    en         TEXT NOT NULL,       -- the PROMPT: he produces the Italian
    focus      TEXT,                -- grammar only: what it exercises
    max_rank   INTEGER,             -- highest deck rank used (i+1 audit)
    UNIQUE(item_key, kind, it)
);
CREATE INDEX IF NOT EXISTS idx_sent ON sentence(item_key);

CREATE TABLE IF NOT EXISTS sentence_alt (
    sentence_id INTEGER NOT NULL REFERENCES sentence(id) ON DELETE CASCADE,
    text        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sent_alt ON sentence_alt(sentence_id);
"""

PROMPT = """You write drill sentences for an English speaker moving to Milan in 7 weeks. \
He sees the ENGLISH and must produce the ITALIAN, so the English must be natural \
English, not a word-for-word gloss of the Italian.

For EACH target word below, write exactly TWO sentences:

1. kind "practical" — something he would actually say or hear in Milan: ordering, \
directions, shops, trains, apologising, small talk. Must contain the target word.
2. kind "grammar" — exists to exercise ONE structure, named in "focus": \
essere-vs-avere, gender agreement, plural agreement, clitic placement, \
adjective position, or verb conjugation. Must contain the target word.

HARD VOCABULARY CONSTRAINT — this is the important one:
Each target is given with a frequency rank. Your sentence may ONLY use content \
words that are AT LEAST as common as the target (i.e. rank <= the target's rank). \
Articles, prepositions, pronouns and conjunctions are always allowed \
(il, la, un, di, a, da, in, con, per, che, non, e, mi, ti, si, ci, lo, ne...).
If you cannot write a natural sentence under that constraint, write a SHORTER, \
simpler one. Do not reach for a rarer word.

Also give "alts": 1-3 other fully acceptable Italian renderings of the same \
English (different word order, a common synonym). Empty list if none.

Keep sentences SHORT — 4 to 9 words. He types these on a laptop.

Return ONLY a JSON array, no prose:
[{"lemma":"...","kind":"practical","it":"...","en":"...","alts":["..."]},
 {"lemma":"...","kind":"grammar","it":"...","en":"...","focus":"essere-vs-avere","alts":[]}]

Targets:
"""

WORD_RE = re.compile(r"[a-zàèéìòùA-ZÀÈÉÌÒÙ']+")


def call_claude(payload: str, tag: str) -> list:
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
    conn.executescript(SCHEMA)

    words = conn.execute(
        "SELECT item_key, lemma, pos, gloss, rank FROM word ORDER BY rank LIMIT ?",
        (TOP,)).fetchall()

    # rank of every deck word + every surface form, for the i+1 audit
    rank_of = {}
    for r in conn.execute("SELECT lemma, rank, forms_json FROM word"):
        rank_of[r["lemma"]] = r["rank"]
        for f in json.loads(r["forms_json"] or "[]"):
            rank_of.setdefault(f, r["rank"])
    for r in conn.execute("SELECT lemma, rank FROM verb WHERE rank IS NOT NULL"):
        rank_of.setdefault(r["lemma"], r["rank"])
    for r in conn.execute("SELECT f.form, v.rank FROM verb_form_cond f "
                          "JOIN verb v ON v.lemma=f.lemma WHERE v.rank IS NOT NULL"):
        for tok in WORD_RE.findall(r["form"].lower()):
            rank_of.setdefault(tok, r["rank"])

    batches = [words[i:i + BATCH] for i in range(0, len(words), BATCH)]
    print(f"{len(words)} words -> {len(batches)} batches, {WORKERS} workers", file=sys.stderr)

    def run(idx_batch):
        idx, batch = idx_batch
        payload = "\n".join(
            f'- {w["lemma"]} [{w["pos"]}] rank={w["rank"]} means="{w["gloss"]}"'
            for w in batch)
        got = call_claude(payload, f"batch {idx+1}")
        print(f"  batch {idx+1}/{len(batches)}: {len(got)} sentences", file=sys.stderr)
        return got

    out = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for got in ex.map(run, enumerate(batches)):
            out.extend(got)

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"\ngenerated {len(out)} raw sentences -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
