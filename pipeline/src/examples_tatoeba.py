"""Tier B: mine example sentences from the Tatoeba EN-IT corpus (OPUS export).

Tatoeba is human-written, sentence-aligned, CC-BY — real usage, which is why Nick
wanted a corpus tier alongside the LLM. We download the OPUS `en-it` moses export
(two line-aligned files, ~9MB) once, then build an inverted index deck-lemma ->
short Italian sentences that contain any inflection of it, reusing the same
lemma index the audit uses so "vado" counts for `andare`.

We only PROPOSE here (short, deduped, capped per word); load_examples.py runs the
i+1 audit and picks the keepers. Tatoeba sentences skew long, so expect the audit
to reject most — that's the point of measuring coverage before the LLM tier.

Output: build/examples_tatoeba.json — {"lemma","pos","it","en","source":"tatoeba"}.
"""

import io
import json
import sqlite3
import sys
import urllib.request
import zipfile
from pathlib import Path

import load_sentences as ls

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
RAW = BASE / "raw"
OUT = BASE / "build" / "examples_tatoeba.json"
URL = "https://object.pouta.csc.fi/OPUS-Tatoeba/v2023-04-12/moses/en-it.txt.zip"

MIN_WORDS, MAX_WORDS = 3, 10      # short enough to read; the audit trims further
PER_LEMMA = 8                     # candidates per word; load_examples keeps <=3


def fetch_pairs():
    """(en, it) line-aligned pairs from the OPUS moses zip, downloaded once."""
    zpath = RAW / "tatoeba-en-it.zip"
    if not zpath.exists():
        print(f"downloading {URL} ...", file=sys.stderr)
        RAW.mkdir(exist_ok=True)
        urllib.request.urlretrieve(URL, zpath)
    z = zipfile.ZipFile(zpath)
    en_name = next(n for n in z.namelist() if n.endswith(".en"))
    it_name = next(n for n in z.namelist() if n.endswith(".it"))
    en = io.TextIOWrapper(z.open(en_name), encoding="utf-8")
    it = io.TextIOWrapper(z.open(it_name), encoding="utf-8")
    for e, i in zip(en, it):
        yield e.strip(), i.strip()


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    _, lemma_of = ls.build_ranks(conn)
    # lemma string -> [(lemma, pos)] deck entries (a lemma can be >1 POS)
    deck = {}
    for r in conn.execute("SELECT lemma, pos FROM word"):
        deck.setdefault(r["lemma"], []).append((r["lemma"], r["pos"]))

    per = {}          # lemma -> list of (it, en)
    seen = set()      # (lemma, folded it) dedup
    n = 0
    for en, it in fetch_pairs():
        n += 1
        if n % 100000 == 0:
            print(f"  {n} pairs, {sum(len(v) for v in per.values())} candidates...",
                  file=sys.stderr)
        toks = ls.WORD_RE.findall(it.lower())
        if not (MIN_WORDS <= len(toks) <= MAX_WORDS):
            continue
        # which deck lemmas does this sentence contain (any inflection)?
        hit = set()
        for tok in toks:
            for cand in [tok, *ls.declitic(tok)]:
                for lem in lemma_of.get(cand) or lemma_of.get(ls.deaccent(cand)) or ():
                    if lem in deck:
                        hit.add(lem)
        folded = ls.deaccent(it.lower())
        for lem in hit:
            if len(per.get(lem, ())) >= PER_LEMMA or (lem, folded) in seen:
                continue
            per.setdefault(lem, []).append((it, en))
            seen.add((lem, folded))

    out = []
    for lem, pairs in per.items():
        for (lemma, pos) in deck[lem]:
            for it, en in pairs:
                out.append({"lemma": lemma, "pos": pos, "it": it, "en": en,
                            "source": "tatoeba"})
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"\nscanned {n} pairs -> {len(out)} tatoeba candidates "
          f"({len(per)} lemmas) -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
