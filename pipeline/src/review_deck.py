"""Review the top-N deck entries with `claude -p` and flag the bad ones.

The pipeline is deterministic Wiktionary data, which gets the morphology right
but can't make semantic judgments. Residue it leaves behind:

  * `ha`  -> "ah! (usually ironic)"   -- a rare interjection colliding with the
                                         third-person of `avere`
  * `io`  -> "ego, self"              -- the noun reading of the pronoun "I"
  * `ma`  -> tagged noun, glossed "but"

Regexes can't settle those; they're judgments about which reading a frequency
count actually represents. This pass makes them, and everything it flags is
reported for adjudication rather than silently dropped -- the LLM proposes,
the deck records, Nick decides.

Keyless via `claude -p`, batched. No API key, no gateway (which is keyless-broken
anyway), no network dependency at drill time.
"""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

DB = Path(__file__).parent.parent.parent / "data" / "content.db"
OUT = Path(__file__).parent.parent / "build" / "review.json"
TOP = 3200
BATCH = 50

PROMPT = """You are auditing an Italian vocabulary deck built for an English speaker \
who is moving to Milan in 7 weeks. Cards are EN->IT production: he sees the English \
gloss and must produce the Italian word.

The deck was built from an OpenSubtitles frequency list joined to Wiktionary. It is \
deterministic, so morphology is reliable, but it cannot make semantic judgments. \
Known failure modes:
 - A rare reading of a word hijacks the frequency of a common one. e.g. `ha` glossed \
"ah! (an ironic interjection)" when 1.6M occurrences are really the verb `avere`.
 - A pronoun/particle survives via an obscure noun reading. e.g. `io` glossed "ego, self".
 - The gloss is technically right but useless as a card prompt (too abstract, \
circular, or unanswerable from English alone).
 - The part of speech is mislabelled.

For EACH entry below, return a verdict:
 - "keep"   : good card, gloss is the primary meaning at this frequency
 - "regloss": right word, wrong/poor gloss -> supply a better one in `gloss`
 - "drop"   : should not be a vocabulary card at all (function word, artifact, \
wrong reading hijacking the count)

Judge the GLOSS against what the word actually means at this frequency in spoken \
Italian. Be strict about `drop`: this is his study time.

Return ONLY a JSON array, one object per entry, no prose:
[{"lemma": "...", "pos": "...", "verdict": "keep|regloss|drop", "gloss": "...", \
"why": "<8 words, only if not keep>"}]

Entries:
"""


def call_claude(payload: str) -> list:
    r = subprocess.run(
        ["claude", "-p", PROMPT + payload],
        capture_output=True, text=True, timeout=600,
    )
    if r.returncode != 0:
        print(f"  claude failed: {r.stderr[:200]}", file=sys.stderr)
        return []
    txt = r.stdout.strip()
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        print(f"  no JSON array in output: {txt[:160]}", file=sys.stderr)
        return []
    try:
        return json.loads(txt[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  bad JSON: {e}", file=sys.stderr)
        return []


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT rank, lemma, pos, gloss, glosses_json, count FROM word "
        "ORDER BY rank LIMIT ?", (TOP,)
    ).fetchall()

    verdicts = []
    for start in range(0, len(rows), BATCH):
        chunk = rows[start:start + BATCH]
        payload = "\n".join(
            f'{r["rank"]}. {r["lemma"]} [{r["pos"]}] freq={r["count"]} '
            f'gloss="{r["gloss"]}" all={json.loads(r["glosses_json"])[:3]}'
            for r in chunk
        )
        print(f"reviewing {start + 1}-{start + len(chunk)}...", file=sys.stderr)
        verdicts.extend(call_claude(payload))

    OUT.write_text(json.dumps(verdicts, ensure_ascii=False, indent=1))

    drops = [v for v in verdicts if v.get("verdict") == "drop"]
    regloss = [v for v in verdicts if v.get("verdict") == "regloss"]
    print(f"\n{len(verdicts)} reviewed of top {TOP}", file=sys.stderr)
    print(f"  keep    {len(verdicts) - len(drops) - len(regloss)}", file=sys.stderr)
    print(f"  regloss {len(regloss)}", file=sys.stderr)
    print(f"  drop    {len(drops)}", file=sys.stderr)

    print("\n=== proposed DROPs ===", file=sys.stderr)
    for v in drops:
        print(f"  {v['lemma']:<14} {v.get('why','')}", file=sys.stderr)
    print("\n=== proposed REGLOSS (first 25) ===", file=sys.stderr)
    for v in regloss[:25]:
        print(f"  {v['lemma']:<14} -> {v.get('gloss','')[:40]:<42} {v.get('why','')}", file=sys.stderr)
    print(f"\nwrote {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
