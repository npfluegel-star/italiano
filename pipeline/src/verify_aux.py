"""Adjudicate the verbs whose auxiliary the tags alone can't decide.

Wiktionary lists both auxiliaries with no conditions for ~17 in-deck verbs.
For potere/volere/dovere/sapere that is REAL: modals take the auxiliary of the
verb they govern (sono potuto andare / ho potuto mangiare), so no single answer
exists and a context card is the honest handling.

But the same shape also catches verbs where Wiktionary is merely being loose.
`piacere` sits at rank 56 with {essere:[], avere:[]} — and "mi è piaciuto" is
universal. Lumping it in with the modals and calling them all "modals" was my
error, and it cost a core Milan phrase.

So: ask. A verb that is genuinely modal keeps needs_context; one with a dominant
auxiliary gets it. This only touches verbs kaikki has ALREADY declined to
decide — it never overrules a decision kaikki actually made.
"""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

# Same rule compose.py uses, so "undecidable" means one thing in one place.
# Importing it also removes an ordering trap: this used to read the
# needs_context column, which compose.py creates -- so it could only run AFTER
# the thing it's supposed to inform.
sys.path.insert(0, str(Path(__file__).parent))
from compose import readings  # noqa: E402

DB = Path(__file__).parent.parent.parent / "data" / "content.db"

PROMPT = """For each Italian verb below, decide which auxiliary it takes in the \
passato prossimo in standard modern spoken Italian.

Answer one of:
 - "essere"  : takes essere (sono andato, mi è piaciuto)
 - "avere"   : takes avere (ho parlato)
 - "governed": it is a MODAL/servile verb whose auxiliary depends on the verb it \
governs, so there is no single answer (potere, volere, dovere, sapere: \
"sono potuto andare" but "ho potuto mangiare")
 - "both"    : genuinely takes either depending on transitivity, with no dominant \
everyday reading

Be strict about "governed" — reserve it for true modals. Most verbs have a clear \
dominant auxiliary even if a dictionary lists both.

Return ONLY a JSON array, no prose:
[{"lemma":"...","aux":"essere|avere|governed|both","why":"<6 words>"}]

Verbs:
"""


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [
        r for r in conn.execute(
            "SELECT lemma, rank, aux_json FROM verb "
            "WHERE rank IS NOT NULL AND aux='both' ORDER BY rank")
        if not readings(r["aux_json"])          # the conditions can't decide it
    ]
    if not rows:
        print("nothing undecided", file=sys.stderr)
        return
    print(f"adjudicating {len(rows)} verbs kaikki left undecided", file=sys.stderr)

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

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS aux_adjudicated (
            lemma TEXT PRIMARY KEY, aux TEXT, why TEXT
        );""")
    conn.execute("DELETE FROM aux_adjudicated")

    resolved = governed = 0
    for g in got:
        lemma, aux, why = g.get("lemma"), g.get("aux"), g.get("why", "")
        if not lemma or aux not in ("essere", "avere", "governed", "both"):
            continue
        conn.execute("INSERT OR REPLACE INTO aux_adjudicated VALUES (?,?,?)",
                     (lemma, aux, why))
        if aux in ("essere", "avere"):
            # A dominant reading exists -> it can be drilled mechanically.
            conn.execute("UPDATE verb SET aux=? WHERE lemma=? AND aux='both'",
                         (aux, lemma))
            resolved += 1
            print(f"  {lemma:<12} -> {aux:<8} {why}", file=sys.stderr)
        else:
            governed += 1
            print(f"  {lemma:<12} -- stays context-only ({aux}): {why}", file=sys.stderr)
    conn.commit()

    print(f"\nresolved {resolved} to a single auxiliary", file=sys.stderr)
    print(f"{governed} genuinely need context (true modals / real ambiguity)", file=sys.stderr)
    print("\nRe-run compose.py to build their passato prossimo.", file=sys.stderr)


if __name__ == "__main__":
    main()
