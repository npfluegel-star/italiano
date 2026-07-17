"""Audit and load reading/context examples into content.db `example`.

Consumes whatever example tiers have been generated -- build/examples_kaikki.json
(Tier A, free), build/examples_tatoeba.json (Tier B), build/examples_llm.json
(Tier C) -- audits each against the same i+1 constraint the drill sentences use,
dedups, keeps the best few per word, and loads them.

Reuses load_sentences.py's rank machinery verbatim (build_ranks / contains_target
/ score / deaccent) -- the audit question is identical ("does this sentence use
its target, and only words the learner has met?"), so it must not fork.

ONE deliberate difference from the production drill: READING tolerates a rarer
word better than PRODUCTION does (you can infer an unknown word from context you
can't yet produce), so the slack is larger. We still record max_rank per example
so the app serves the 2-3 easiest first.

Run with --report to print coverage WITHOUT writing -- the gate that decides
whether the LLM tier is even needed, measured not guessed.
"""

import json
import sqlite3
import sys
from pathlib import Path

import load_sentences as ls

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"

# Reading slack (vs the drill's 250). A study example may reach this far past the
# target's rank: context carries an unknown word that a production prompt couldn't.
SLACK = 600
PER_WORD = 3
SOURCE_PRIORITY = {"kaikki": 0, "tatoeba": 1, "llm": 2}   # real usage first

SRCS = ["examples_kaikki.json", "examples_tatoeba.json", "examples_llm.json"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS example (
    id           INTEGER PRIMARY KEY,
    item_key     TEXT NOT NULL,
    it           TEXT NOT NULL,
    en           TEXT NOT NULL,
    source       TEXT NOT NULL,
    target_start INTEGER,
    target_end   INTEGER,
    max_rank     INTEGER,
    UNIQUE(item_key, it)
);
CREATE INDEX IF NOT EXISTS idx_example ON example(item_key);
"""


def load_raw():
    raw = []
    for name in SRCS:
        p = BASE / "build" / name
        if p.exists():
            got = json.loads(p.read_text())
            raw.extend(got)
            print(f"  {name}: {len(got)} raw", file=sys.stderr)
    return raw


def main():
    report_only = "--report" in sys.argv
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    rank, lemma_of = ls.build_ranks(conn)
    exempt = ls.load_function_words()
    ls._KNOWN = set(rank) | exempt | ls.FUNCTION
    # (lemma,pos) -> (item_key, rank). pos matters: cosa is noun AND pronoun.
    keys = {(r["lemma"], r["pos"]): (r["item_key"], r["rank"])
            for r in conn.execute("SELECT lemma, pos, item_key, rank FROM word")}

    raw = load_raw()
    # audit -> candidate rows per item_key
    cand = {}          # item_key -> list of (priority, max_rank, row)
    kept = rejected = 0
    reasons = []
    seen_it = set()    # (item_key, folded it) dedup across sources
    for e in raw:
        lemma, pos, it, en = e.get("lemma"), e.get("pos"), e.get("it"), e.get("en")
        src = e.get("source", "llm")
        if not (lemma and it and en) or (lemma, pos) not in keys:
            rejected += 1
            continue
        item_key, target_rank = keys[(lemma, pos)]
        folded = ls.deaccent(it.lower())
        if (item_key, folded) in seen_it:
            continue
        if not ls.contains_target(it, lemma, lemma_of):
            rejected += 1
            reasons.append((lemma, it, ["target absent"]))
            continue
        worst, bad = ls.score(it, target_rank + (SLACK - ls.SLACK), rank, exempt)
        if bad:
            rejected += 1
            reasons.append((lemma, it, bad))
            continue
        seen_it.add((item_key, folded))
        cand.setdefault(item_key, []).append(
            (SOURCE_PRIORITY.get(src, 9), worst, e))
        kept += 1

    # coverage BEFORE writing -- the LLM-budget gate
    def cov_at(n):
        return sum(1 for v in cand.values() if len(v) >= n)
    tot = kept + rejected
    print(f"\naudited: kept {kept}/{tot} ({100*kept/max(tot,1):.0f}%)  "
          f"slack {SLACK}", file=sys.stderr)
    print(f"coverage: {len(cand)}/2522 words with >=1, {cov_at(2)} with >=2, "
          f"{cov_at(3)} with >=3", file=sys.stderr)
    bysrc = {}
    for rows in cand.values():
        for pr, _, e in rows:
            bysrc[e.get("source")] = bysrc.get(e.get("source"), 0) + 1
    print(f"kept by source: {bysrc}", file=sys.stderr)
    if reasons:
        print("=== rejected (first 12) ===", file=sys.stderr)
        for lemma, it, bad in reasons[:12]:
            print(f"  {lemma:<12} {it[:44]:<46} {bad[:3]}", file=sys.stderr)

    if report_only:
        print("\n--report: nothing written.", file=sys.stderr)
        return

    conn.execute("DELETE FROM example")
    n = 0
    for item_key, rows in cand.items():
        rows.sort(key=lambda t: (t[0], t[1]))     # source priority, then easiest
        for pr, worst, e in rows[:PER_WORD]:
            conn.execute(
                "INSERT OR IGNORE INTO example "
                "(item_key, it, en, source, target_start, target_end, max_rank) "
                "VALUES (?,?,?,?,?,?,?)",
                (item_key, e["it"], e["en"], e.get("source", "llm"),
                 e.get("bs"), e.get("be"), worst))
            n += 1
    conn.commit()
    print(f"\nloaded {n} examples", file=sys.stderr)


if __name__ == "__main__":
    main()
