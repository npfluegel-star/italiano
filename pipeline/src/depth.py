"""Per-word "how much time does this word need" signal, for adaptive depth.

Nick: spend "whatever the data suggests is the optimal amount of time with a
word." The honest way to do that WITHOUT a made-up composite index (which he
rejects) is to store the real, separately-measured inputs and derive an ordinal
BAND from a transparent rule. Every column is independently auditable; there is
no opaque 0-1 score.

Inputs (all real / measured):
  sense_count   distinct senses kaikki gave (glosses_json length)
  en_polysemy   how many distinct English meanings it fans out to
  confusable_n  how many contrast-cluster look-alikes it has (from `contrast`)
  is_connector  a glue word (from `word.is_connector`)
  is_abstract   HONEST PROXY, labelled as one: pos in {conj, adv} -- no concrete
                referent to picture. Not dressed up as measured concreteness.
  rank          frequency

depth_band (the rule, transparent):
  deep      needs real encoding -- sense_count>=3 OR confusable_n>=1 OR is_connector
  quick     safe to keep fast    -- rank>1500 AND sense_count==1 AND not is_abstract
  standard  everything else

Re-run after contrast.py (confusable_n reads it). DB path via CONTENT_DB env.
"""

import json
import os
import re
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = Path(os.environ.get("CONTENT_DB", str(BASE.parent / "data" / "content.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS word_depth (
    item_key     TEXT PRIMARY KEY,
    sense_count  INTEGER NOT NULL,
    en_polysemy  INTEGER NOT NULL,
    confusable_n INTEGER NOT NULL,
    is_connector INTEGER NOT NULL,
    is_abstract  INTEGER NOT NULL,
    rank         INTEGER NOT NULL,
    depth_band   TEXT NOT NULL
);
"""

ABSTRACT_POS = {"conj", "adv"}
_SPLIT = re.compile(r"[;,/]| or ")


def en_meanings(glosses):
    """Distinct English meaning heads across all senses -- 'still, again, yet' -> 3."""
    heads = set()
    for g in glosses:
        for piece in _SPLIT.split(g.lower()):
            piece = piece.strip()
            if piece:
                heads.add(piece)
    return len(heads)


def band(sense_count, confusable_n, is_connector, is_abstract, rank):
    if sense_count >= 3 or confusable_n >= 1 or is_connector:
        return "deep"
    if rank > 1500 and sense_count == 1 and not is_abstract:
        return "quick"
    return "standard"


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("DELETE FROM word_depth")

    # confusable_n per word from the contrast table (0 if contrast not built).
    conf = {}
    try:
        for r in conn.execute("SELECT item_key, members_json FROM contrast"):
            conf[r["item_key"]] = max(conf.get(r["item_key"], 0),
                                      len(json.loads(r["members_json"])) - 1)
    except sqlite3.OperationalError:
        pass

    is_conn_col = "is_connector" in {c[1] for c in conn.execute("PRAGMA table_info(word)")}
    counts = {"deep": 0, "standard": 0, "quick": 0}
    for w in conn.execute("SELECT item_key, pos, glosses_json, rank%s FROM word"
                          % (", is_connector" if is_conn_col else "")):
        glosses = json.loads(w["glosses_json"] or "[]")
        sc = len(glosses)
        ep = en_meanings(glosses)
        cn = conf.get(w["item_key"], 0)
        conn_flag = w["is_connector"] if is_conn_col else 0
        abstract = 1 if w["pos"] in ABSTRACT_POS else 0
        b = band(sc, cn, conn_flag, abstract, w["rank"])
        counts[b] += 1
        conn.execute(
            "INSERT INTO word_depth (item_key, sense_count, en_polysemy, "
            "confusable_n, is_connector, is_abstract, rank, depth_band) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (w["item_key"], sc, ep, cn, conn_flag, abstract, w["rank"], b))
    conn.commit()
    print(f"depth bands: {counts}", file=sys.stderr)


if __name__ == "__main__":
    main()
