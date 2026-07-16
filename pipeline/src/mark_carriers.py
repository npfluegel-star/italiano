"""Mark one regular verb per conjugation class as a drillable pattern carrier.

main.py's conjugation drill filters `v.irregular = 1`, so of 670 ranked verbs it
served only the 204 irregulars -- and `parlare` (#31), `credere` (#29) and
`dormire` (#253) were NEVER drilled. He would have finished 48 days without once
producing `parlo / parli / parla / parliamo / parlate / parlano`, the single most
common pattern in the language. Duolingo drills it relentlessly.

`_new_conjugation`'s docstring already CLAIMED this was handled -- "one
representative per class carries the pattern" -- while the code did not do it.
That's the third docstring in this project describing behaviour that wasn't
there, so this file exists to make the claim true rather than to restate it.

Why not just drill all 670: 466 regular verbs x 6 cells x 5 tenses is ~14,000
cards, dwarfing the 2,524-word deck. Once you know the -are present you know
every regular -are verb; drilling them all is exactly the wasted review the app
exists to escape. One carrier per class costs ~18 cards per tense.

The carriers are the canonical textbook models, not the highest-ranked regulars
(which are `pensare`/`vedere`/`sentire`). Both work -- any regular verb of a
class carries its pattern -- but these are the ones every grammar and every
reference uses, so what he drills matches what he'll look up.

The -isc- verbs (`finire` -> finisco, `capire`, `preferire`) are a distinct
sub-class and are already flagged irregular, so they're already drilled. That
classification is correct and this must not disturb it.
"""

import sqlite3
import sys
from pathlib import Path

DB = Path(sys.argv[1]) if len(sys.argv) > 1 else \
    Path(__file__).parent.parent.parent / "data" / "content.db"

CARRIERS = {"are": "parlare", "ere": "credere", "ire": "dormire"}


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("ALTER TABLE verb ADD COLUMN pattern_carrier INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # already there

    conn.execute("UPDATE verb SET pattern_carrier = 0")
    marked, problems = [], []
    for cls, lemma in CARRIERS.items():
        r = conn.execute(
            "SELECT lemma, rank, irregular, conj_class FROM verb WHERE lemma=?",
            (lemma,)).fetchone()
        if r is None or r["rank"] is None:
            problems.append(f"{lemma}: not a ranked deck verb")
            continue
        if r["irregular"]:
            # It would already be drilled, and it would not be a REGULAR pattern.
            problems.append(f"{lemma}: flagged irregular -- cannot carry {cls}")
            continue
        # A carrier with a hole teaches the hole to every verb in its class.
        cells = conn.execute(
            "SELECT COUNT(DISTINCT person || num) c FROM verb_form_cond "
            "WHERE lemma=? AND mood='indicative' AND tense='present'",
            (lemma,)).fetchone()["c"]
        if cells != 6:
            problems.append(f"{lemma}: present indicative has {cells}/6 cells")
            continue
        conn.execute("UPDATE verb SET pattern_carrier = 1 WHERE lemma = ?", (lemma,))
        marked.append((cls, lemma, r["rank"]))

    conn.commit()
    for cls, lemma, rank in marked:
        n = conn.execute(
            "SELECT COUNT(*) c FROM verb WHERE rank IS NOT NULL AND irregular = 0 "
            "AND conj_class = ?", (cls,)).fetchone()["c"]
        print(f"  -{cls:4} carrier {lemma:10} #{rank:<4} stands for {n} regular verbs",
              file=sys.stderr)

    if problems:
        # Loud, not silent. A missing carrier is a whole conjugation class he
        # never practises, and it would look exactly like everything being fine.
        for p in problems:
            print(f"  PROBLEM  {p}", file=sys.stderr)
        sys.exit(f"FATAL: {len(problems)} class(es) have no pattern carrier")

    if len(marked) != len(CARRIERS):
        sys.exit(f"FATAL: marked {len(marked)}/{len(CARRIERS)} carriers")
    print(f"\nmarked {len(marked)} pattern carriers", file=sys.stderr)


if __name__ == "__main__":
    main()
