"""Materialise the connector allowlist into content.db, then re-rank.

On a FULL rebuild the connectors survive naturally: indexing keeps them (conj is
in KEEP_POS) and apply_review.py now protects them from the drop/trim. But the
current content.db was built before that change, so they're missing. This step
adds any absent connector with its real corpus count (honest rank from the same
count-DESC ordering apply_review uses -- no invented numbers), flags is_connector,
and re-ranks the whole deck so ranks stay a clean 1..N sequence.

Idempotent: connectors already present are just ensured is_connector=1 + reglossed.
Safe on progress.db -- that keys on item_key, never rank, so a re-rank can't
orphan a card.
"""

import json
import sqlite3
import sys
from pathlib import Path

from apply_review import CONNECTOR_ALLOWLIST

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
FREQ = BASE / "raw" / "it_50k.txt"


def counts():
    """lemma -> corpus count, from the frequency list."""
    out = {}
    for line in FREQ.open(encoding="utf-8"):
        parts = line.split()
        if len(parts) >= 2 and parts[0] in CONNECTOR_ALLOWLIST:
            out[parts[0]] = int(parts[1])
    return out


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    # is_connector column may predate this build; add if missing (the db.py idiom).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(word)")}
    if "is_connector" not in cols:
        conn.execute("ALTER TABLE word ADD COLUMN is_connector INTEGER NOT NULL DEFAULT 0")

    freq = counts()
    added = 0
    for lemma, gloss in CONNECTOR_ALLOWLIST.items():
        row = conn.execute("SELECT id FROM word WHERE lemma=?", (lemma,)).fetchone()
        if row:
            conn.execute("UPDATE word SET is_connector=1, gloss=?, glosses_json=? WHERE id=?",
                         (gloss, json.dumps([gloss], ensure_ascii=False), row["id"]))
            continue
        cnt = freq.get(lemma)
        if not cnt:
            print(f"  {lemma}: no corpus count, skipped", file=sys.stderr)
            continue
        conn.execute(
            "INSERT INTO word (item_key, rank, lemma, pos, gloss, glosses_json, "
            "count, forms_json, is_connector) VALUES (?,?,?,?,?,?,?,?,1)",
            (f"word:{lemma}:conj", 999999, lemma, "conj", gloss,
             json.dumps([gloss], ensure_ascii=False), cnt, "[]"))
        added += 1

    # Re-rank the whole deck by frequency, exactly as apply_review does, so the
    # connectors slot into their honest frequency position and ranks stay 1..N.
    for new_rank, r in enumerate(
            conn.execute("SELECT id FROM word ORDER BY count DESC").fetchall(), 1):
        conn.execute("UPDATE word SET rank=? WHERE id=?", (new_rank, r["id"]))
    conn.commit()

    n = conn.execute("SELECT COUNT(*) FROM word WHERE is_connector=1").fetchone()[0]
    print(f"added {added} connectors; {n} flagged is_connector", file=sys.stderr)
    for r in conn.execute("SELECT lemma, rank, count FROM word WHERE is_connector=1 "
                          "ORDER BY rank"):
        print(f"  {r['lemma']:<10} rank {r['rank']:<5} count {r['count']}", file=sys.stderr)


if __name__ == "__main__":
    main()
