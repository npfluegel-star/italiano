"""Independently re-derive irregular paradigms and reconcile against kaikki.

Why this exists, stated honestly: kaikki gets 221/256 in-deck irregular verbs
complete in the present. The other 35 have holes that wiktextract's own data
cannot fix -- `sapete` has no form_of and carries contradictory plural+singular
tags; `cerco` is tagged obsolete+Tuscany despite being standard modern Italian.
Chasing those one entry at a time is fighting a data source that is simply wrong
in places.

This is the plan's two-source design, and it matters that it runs in the RIGHT
direction: kaikki is the strong source, this is the check. Agreement is accepted
silently; DISAGREEMENT IS SURFACED, never auto-resolved -- an LLM confidently
overwriting Wiktionary would be worse than the hole it was filling. Only gaps
(cells kaikki has no opinion on) get filled from this pass.

Keyless via `claude -p`, matching the rest of the pipeline. No API key.
"""

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
OUT = BASE / "build" / "verb_verify.json"
BATCH = 12

CELLS = ["1s", "2s", "3s", "1p", "2p", "3p"]

PROMPT = """You are an authority on Italian verb morphology. For each verb below, \
give the COMPLETE present indicative (indicativo presente), all six persons, in \
STANDARD MODERN Italian as spoken in Milan today.

Rules:
- Standard contemporary Italian only. NOT archaic, NOT literary, NOT regional/Tuscan.
  (e.g. andare 1s is "vado", never "vo"; fare 1p is "facciamo", never "faciamo" or "famo".)
- Include accents exactly where they belong (è, dà, può).
- If a verb is genuinely impersonal/defective and lacks a person (piovere, accadere,
  bisognare), use null for that cell — do not invent one.
- Reflexive lemmas (ending -arsi/-ersi/-irsi): give the verb form WITHOUT the clitic
  pronoun (amicarsi -> "amico", not "mi amico").

Return ONLY a JSON array, no prose:
[{"lemma":"...","1s":"...","2s":"...","3s":"...","1p":"...","2p":"...","3p":"..."}]

Verbs:
"""


def call_claude(payload: str) -> list:
    r = subprocess.run(["claude", "-p", PROMPT + payload],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f"  claude failed: {r.stderr[:160]}", file=sys.stderr)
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

    # Only the irregulars, only the ones in the deck -- the regular ~2000 are
    # covered by their class pattern and are not drilled individually.
    targets = [r["lemma"] for r in conn.execute(
        "SELECT lemma FROM verb WHERE rank IS NOT NULL AND irregular=1 ORDER BY rank")]
    print(f"verifying {len(targets)} in-deck irregular verbs", file=sys.stderr)

    have = {}
    for lemma in targets:
        cells = {}
        for r in conn.execute(
            "SELECT person, num, form FROM verb_form WHERE lemma=? "
            "AND mood='indicative' AND tense='present'", (lemma,)):
            cells[f"{r['person']}{r['num'][0]}"] = r["form"]
        have[lemma] = cells

    got = []
    for i in range(0, len(targets), BATCH):
        chunk = targets[i:i + BATCH]
        payload = "\n".join(f"- {l}" for l in chunk)
        print(f"  {i+1}-{i+len(chunk)}...", file=sys.stderr)
        got.extend(call_claude(payload))

    by_lemma = {g["lemma"]: g for g in got if g.get("lemma")}

    filled, agree, disagree = [], 0, []
    for lemma, cells in have.items():
        pred = by_lemma.get(lemma)
        if not pred:
            continue
        for cell in CELLS:
            p = (pred.get(cell) or "").strip().lower() or None
            k = cells.get(cell)
            if k and p:
                if k == p:
                    agree += 1
                else:
                    disagree.append((lemma, cell, k, p))
            elif p and not k:
                filled.append((lemma, cell, p))

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS verb_verify (
            lemma TEXT, cell TEXT, kaikki TEXT, claude TEXT, verdict TEXT
        );""")
    conn.execute("DELETE FROM verb_verify")

    # Gaps: kaikki has no opinion, so there is nothing to overrule. Fill.
    for lemma, cell, form in filled:
        person, num = int(cell[0]), "singular" if cell[1] == "s" else "plural"
        conn.execute(
            "INSERT OR IGNORE INTO verb_form (lemma, mood, tense, person, num, form) "
            "VALUES (?,'indicative','present',?,?,?)", (lemma, person, num, form))
        conn.execute("INSERT INTO verb_verify VALUES (?,?,NULL,?,'filled')",
                     (lemma, cell, form))

    # Conflicts: two sources disagree. NOT auto-resolved -- recorded for Nick.
    for lemma, cell, k, p in disagree:
        conn.execute("INSERT INTO verb_verify VALUES (?,?,?,?,'CONFLICT')",
                     (lemma, cell, k, p))
    conn.commit()

    OUT.write_text(json.dumps(got, ensure_ascii=False, indent=1))
    print(f"\nagree     {agree}", file=sys.stderr)
    print(f"filled    {len(filled)}  (kaikki had no form -- gap, not an overrule)", file=sys.stderr)
    print(f"CONFLICT  {len(disagree)}  (recorded in verb_verify, NOT auto-applied)", file=sys.stderr)

    if disagree:
        print("\n=== conflicts — kaikki vs independent pass — YOUR CALL ===", file=sys.stderr)
        for lemma, cell, k, p in disagree[:25]:
            print(f"  {lemma:<14} {cell}  kaikki={k:<14} claude={p}", file=sys.stderr)

    row = conn.execute("""
        SELECT COUNT(*) c FROM (SELECT v.lemma FROM verb v JOIN verb_form f ON f.lemma=v.lemma
        WHERE f.mood='indicative' AND f.tense='present' AND v.rank IS NOT NULL AND v.irregular=1
        GROUP BY v.lemma HAVING COUNT(*)=6)""").fetchone()["c"]
    tot = conn.execute(
        "SELECT COUNT(*) c FROM verb WHERE rank IS NOT NULL AND irregular=1").fetchone()["c"]
    print(f"\nin-deck irregulars with a complete present: {row}/{tot} "
          f"({100*row/tot:.0f}%)  [was 221/256, 86%]", file=sys.stderr)


if __name__ == "__main__":
    main()
