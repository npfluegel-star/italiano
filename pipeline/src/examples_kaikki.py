"""Tier A of the example-sentence pipeline: re-parse example sentences that are
ALREADY in the kaikki dump, for free, from the file already on disk.

Every kaikki sense can carry `examples[]`, each with `text` (Italian),
`translation` (English), and `bold_text_offsets` -- character offsets that mark
the headword span in the Italian. That last field is the gift: the target word
is already located, so the study screen can bold it with zero runtime work and
the audit's "does this sentence use its target?" check is free.

We keep only real, usable examples: modern prose (not the Dante quotations
kaikki files under `ref`/type=quotation), short enough to read on a laptop, with
a translation. Everything else -- source selection, i+1 audit, dedup, item_key
resolution -- happens in load_examples.py, exactly as sentences.py hands off to
load_sentences.py. This script only extracts.

Output: build/examples_kaikki.json, a flat list of
  {"lemma","pos","it","en","bs","be","source":"kaikki"}
where bs/be are the target span (from the first bold offset) or null.
"""

import json
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
RAW = BASE / "raw" / "kaikki-it.jsonl"
OUT = BASE / "build" / "examples_kaikki.json"

# Same content POS the deck is built from (kaikki_index.KEEP_POS). Examples on
# articles/prepositions are noise; the deck never learns those as words.
KEEP_POS = {"noun", "verb", "adj", "adv", "num", "intj", "phrase", "conj"}

MAX_WORDS = 11        # a study example he'll actually read, not a paragraph
MAX_CHARS = 80
PER_ENTRY = 5         # cap per (lemma,pos); load_examples picks the best few


def usable(ex: dict) -> bool:
    """A modern, short, translated example -- not a literary citation."""
    text, tran = ex.get("text"), ex.get("translation")
    if not text or not tran:
        return False
    # `ref` = a sourced quotation (Dante, Manzoni...). type "quotation" likewise.
    # Archaic and long; wrong register for a beginner. Keep only plain examples.
    if ex.get("ref") or ex.get("type") == "quotation":
        return False
    if "\n" in text or len(text) > MAX_CHARS:
        return False
    if len(text.split()) > MAX_WORDS:
        return False
    return True


def main():
    out = []
    n = kept = 0
    for line in RAW.open(encoding="utf-8"):
        n += 1
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        word, pos = d.get("word"), d.get("pos")
        if not word or pos not in KEEP_POS:
            continue
        seen_here = 0
        for s in d.get("senses") or []:
            # form-of entries carry the same examples as their lemma; skip them so
            # a form doesn't duplicate the lemma's examples under a non-deck key.
            if "form-of" in (s.get("tags") or []):
                continue
            for ex in s.get("examples") or []:
                if seen_here >= PER_ENTRY:
                    break
                if not usable(ex):
                    continue
                offs = ex.get("bold_text_offsets") or []
                bs = be = None
                if offs and isinstance(offs[0], (list, tuple)) and len(offs[0]) == 2:
                    bs, be = int(offs[0][0]), int(offs[0][1])
                out.append({
                    "lemma": word, "pos": pos,
                    "it": ex["text"].strip(), "en": ex["translation"].strip(),
                    "bs": bs, "be": be, "source": "kaikki",
                })
                seen_here += 1
                kept += 1
        if n % 100000 == 0:
            print(f"  {n} lines, {kept} examples...", file=sys.stderr)

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"scanned {n} lines -> {kept} raw kaikki examples -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
