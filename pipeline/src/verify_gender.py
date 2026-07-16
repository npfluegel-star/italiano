"""Check every deck noun's gender against the gloss it's taught with.

Gender is shown on the card, so a wrong one is taught directly -- and it's
unrecoverable once learned. 18 words were wrong: `la fragola` served as
masculine, `l'auto` as masculine, `il pianeta` as feminine.

Root cause was upstream (kaikki emits one line per etymology and the indexer
kept the LAST, so the fruit `fragola` was clobbered by a colour sense), but
"take the first etymology" is NOT the fix either -- it's wrong for `metro`
("subway" = la metro, feminine, while the first entry is il metro the unit) and
for `radio`. The gender has to match THE SENSE BEING TAUGHT, which is a
judgment about the gloss, not a rule about the data.

So: ask, with the gloss as context. Only nouns, only where a gender exists.
Disagreements are applied here because unlike the verb paradigms there's no
competing authority -- kaikki's own tags are what produced the error.
"""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

DB = Path(__file__).parent.parent.parent / "data" / "content.db"
BATCH = 60

PROMPT = """For each Italian noun below you get the gloss it is being TAUGHT with. \
Give the grammatical gender OF THAT SENSE.

This matters: some nouns have different genders in different senses.
  metro  "subway"        -> feminine  (la metro)   but "metre" is il metro
  radio  "radio"         -> feminine  (la radio)   but the chemical is il radio
  fine   "end"           -> feminine  (la fine)    but "aim" is il fine
  fronte "forehead"      -> feminine  (la fronte)  but "front" is il fronte

Answer for the SENSE IN THE GLOSS, not the word in general.
 - "masculine" / "feminine"
 - "both" only when the noun genuinely takes either FOR THIS SENSE (il/la testimone)
 - "na" if it isn't really a noun in this sense (an adjective, an adverb)

Return ONLY a JSON array, no prose:
[{"lemma":"...","gender":"masculine|feminine|both|na"}]

Nouns:
"""


def call(payload):
    r = subprocess.run(["claude", "-p", PROMPT + payload],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f"  claude failed: {r.stderr[:120]}", file=sys.stderr)
        return []
    txt = r.stdout
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        print(f"  no JSON: {txt[:120]}", file=sys.stderr)
        return []
    try:
        return json.loads(txt[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  bad JSON: {e}", file=sys.stderr)
        return []


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gender_verify (
            lemma TEXT PRIMARY KEY, was TEXT, now TEXT, gloss TEXT
        );""")
    conn.execute("DELETE FROM gender_verify")

    rows = conn.execute(
        "SELECT lemma, gender, gloss, rank FROM word "
        "WHERE gender IS NOT NULL AND pos='noun' ORDER BY rank").fetchall()
    print(f"checking {len(rows)} nouns that show a gender", file=sys.stderr)

    got = []
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        payload = "\n".join(f'- {r["lemma"]}  taught as: "{r["gloss"][:60]}"' for r in chunk)
        print(f"  {i+1}-{i+len(chunk)}...", file=sys.stderr)
        got.extend(call(payload))

    by = {g["lemma"]: g.get("gender") for g in got if g.get("lemma")}
    fixed, cleared, agree = [], [], 0
    for r in rows:
        want = by.get(r["lemma"])
        if not want or want == "both":
            continue
        if want == "na":
            # Not a noun in this sense -- showing a gender is noise.
            conn.execute("UPDATE word SET gender=NULL WHERE lemma=?", (r["lemma"],))
            conn.execute("INSERT OR REPLACE INTO gender_verify VALUES (?,?,?,?)",
                         (r["lemma"], r["gender"], None, r["gloss"]))
            cleared.append(r["lemma"])
        elif want != r["gender"]:
            conn.execute("UPDATE word SET gender=? WHERE lemma=?", (want, r["lemma"]))
            conn.execute("INSERT OR REPLACE INTO gender_verify VALUES (?,?,?,?)",
                         (r["lemma"], r["gender"], want, r["gloss"]))
            fixed.append((r["rank"], r["lemma"], r["gender"], want, r["gloss"]))
        else:
            agree += 1
    conn.commit()

    print(f"\nagree   {agree}", file=sys.stderr)
    print(f"FIXED   {len(fixed)}", file=sys.stderr)
    print(f"cleared {len(cleared)} (not a noun in this sense)", file=sys.stderr)
    if fixed:
        print("\n=== corrected (he was being taught the first one) ===", file=sys.stderr)
        for rank, lemma, was, now, gloss in sorted(fixed):
            print(f"  #{rank:<5} {lemma:14} {was:10} -> {now:10} {gloss[:34]}", file=sys.stderr)


if __name__ == "__main__":
    main()
