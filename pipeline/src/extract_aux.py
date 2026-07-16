"""Extract essere/avere per verb from kaikki. FIRST etymology wins.

Regenerates build/aux_wiktionary.json, which was originally built by an inline
one-liner doing `aux_map[word] = ...` -- a plain assignment. kaikki emits ONE
LINE PER ETYMOLOGY, so the last entry silently overwrote the first:

    partire  entry 1  "to depart; to leave"   -> èssere     <- the deck's sense
    partire  entry 2  "to divide; to cut"     -> avére      <- archaic, and it WON

That is how rank 70 ended up teaching "ho partito". It's the same clobbering
that made `la fragola` masculine -- one bug, two tables, found separately.

The first etymology is the primary sense and the one the deck's gloss describes,
so it leads. Merging instead would produce aux='both' for partire, which is also
wrong: partire is essere, full stop, for anything he'll say in Milan.

KNOWN LOSSY STEP, left in deliberately. `cond` below keeps f["tags"] and drops
f["raw_tags"], which is where wiktextract puts a qualifier it could not parse --
and it emits the tag `error-unknown-tag` in its place:

    volare   essere  tags=[error-unknown-tag]  raw_tags=["in extended figurative senses"]
    fallire  essere  tags=[error-unknown-tag]  raw_tags=['in the meanings "to fail']
    servire  avere   tags=[intransitive, transitive]
                     raw_tags=['in the meaning "to serve"']
             essere  tags=[]
                     raw_tags=['in the intransitive meanings "to be useful/necessary"']
    potere   essere  tags=[]
                     raw_tags=["as an auxiliary", "with main verbs taking essere"]

Those strings are the actual answer to "which auxiliary, when" -- servire's two
readings are two SENSES, not two transitivities -- so aux_json is strictly less
informative than the dump it came from. They are dropped anyway because using
them means interpreting free text ("in extended figurative senses") against the
deck's gloss, which is a language model's job, not a parser's; and because the
qualifier is often exactly the thing that CANNOT be mechanised (potere's essere
is "as an auxiliary with main verbs taking essere" -- the modal rule, which
depends on a governed verb the card doesn't have).

What matters is that the RESIDUE never decides anything: `error-unknown-tag` is
a parse failure, and compose.py used to keep it in RESTRICTIVE, so a reading was
disqualified because a third-party parser choked. It is now stripped as noise
there. If you want to do better than the current heuristics, this is the seam:
carry raw_tags through and adjudicate the verbs it names into `aux_adjudicated`.
"""

import json
import sys
import unicodedata
from collections import Counter
from pathlib import Path

BASE = Path(__file__).parent.parent
RAW = BASE / "raw" / "kaikki-it.jsonl"
OUT = BASE / "build" / "aux_wiktionary.json"


def strip_stress(s: str) -> str:
    """`èssere` -> essere. Wiktionary marks stress; Italian spelling doesn't."""
    return unicodedata.normalize(
        "NFC", "".join(c for c in unicodedata.normalize("NFD", s)
                       if unicodedata.category(c) != "Mn"))


def main():
    aux_map = {}
    seen_first = set()
    stats = Counter()
    conflicts = []

    for line in RAW.open(encoding="utf-8"):
        if '"pos": "verb"' not in line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("pos") != "verb":
            continue
        s = d.get("senses") or []
        if not s or "form-of" in (s[0].get("tags") or []):
            continue
        word = d.get("word")
        if not word:
            continue

        auxes = {}
        for f in d.get("forms") or []:
            if "auxiliary" not in (f.get("tags") or []):
                continue
            a = strip_stress(f["form"]).lower()
            if a in ("essere", "avere"):
                cond = [t for t in f["tags"] if t != "auxiliary"]
                auxes.setdefault(a, set()).update(cond)
        if not auxes:
            stats["entry-with-no-aux"] += 1
            continue

        entry = {k: sorted(v) for k, v in auxes.items()}
        if word in seen_first:
            # A later etymology. Record the disagreement, then IGNORE it.
            if set(entry) != set(aux_map[word]):
                conflicts.append((word, aux_map[word], entry,
                                  (s[0].get("glosses") or ["?"])[0][:40]))
                stats["later-etymology-differs"] += 1
            else:
                stats["later-etymology-agrees"] += 1
            continue

        seen_first.add(word)
        aux_map[word] = entry
        stats["verbs"] += 1

    OUT.write_text(json.dumps(aux_map, ensure_ascii=False, indent=1))
    print(f"wrote {len(aux_map)} verbs -> {OUT.name}", file=sys.stderr)
    for k, v in stats.most_common():
        print(f"  {k:26} {v}", file=sys.stderr)

    print(f"\n=== verbs whose LATER etymology disagreed ({len(conflicts)}) ===",
          file=sys.stderr)
    print("(the old `aux_map[word] = ...` let every one of these overwrite the "
          "primary sense)", file=sys.stderr)
    for word, first, later, gloss in conflicts[:18]:
        print(f"  {word:14} kept {str(list(first)):22} dropped {str(list(later)):20} "
              f"({gloss})", file=sys.stderr)


if __name__ == "__main__":
    main()
