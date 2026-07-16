"""Fill the handful of past participles kaikki simply doesn't link.

kaikki has no past participle for `morire` -- `morto` exists as its own entry but
was never linked back to the verb. That's a data gap, not a parsing bug, and it
costs the passato prossimo of a rank-162 verb ("sono morto").

Only 10 of 666 in-deck verbs are affected, so this is one batched call, and it
only ever FILLS -- it never overwrites a participle kaikki already has. Same rule
as verify_verbs.py: gaps get filled, existing data doesn't get overruled.
"""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

DB = Path(__file__).parent.parent.parent / "data" / "content.db"

PROMPT = """Give the PAST PARTICIPLE (participio passato) of each Italian verb below, \
in standard modern Italian.

- Masculine singular form only (andato, fatto, visto, morto).
- For pronominal/reflexive lemmas (-si, -sene, -ci), give the participle of the \
BARE verb without the clitic: mettersi -> "messo", andarsene -> "andato".
- If a verb genuinely has no past participle, use null.

Return ONLY a JSON array, no prose:
[{"lemma":"...","participle":"..."}]

Verbs:
"""


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT lemma, rank FROM verb WHERE rank IS NOT NULL AND participle IS NULL "
        "ORDER BY rank").fetchall()
    if not rows:
        print("no missing participles", file=sys.stderr)
        return
    print(f"{len(rows)} in-deck verbs missing a past participle", file=sys.stderr)

    payload = "\n".join(f"- {r['lemma']}" for r in rows)
    r = subprocess.run(["claude", "-p", PROMPT + payload],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        sys.exit(f"claude failed: {r.stderr[:200]}")
    txt = r.stdout
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        sys.exit(f"no JSON array: {txt[:200]}")
    got = json.loads(txt[i:j + 1])

    n = 0
    for g in got:
        lemma, pp = g.get("lemma"), g.get("participle")
        if not lemma or not pp:
            continue
        # Fill only. Never overwrite -- kaikki is the stronger source.
        cur = conn.execute(
            "UPDATE verb SET participle=? WHERE lemma=? AND participle IS NULL",
            (pp.strip().lower(), lemma))
        if cur.rowcount:
            n += 1
            print(f"  {lemma:<14} -> {pp}", file=sys.stderr)
    conn.commit()

    left = conn.execute(
        "SELECT COUNT(*) c FROM verb WHERE rank IS NOT NULL AND participle IS NULL"
    ).fetchone()["c"]
    print(f"\nfilled {n}; {left} still without a participle", file=sys.stderr)


if __name__ == "__main__":
    main()
