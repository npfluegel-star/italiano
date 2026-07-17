"""Apply review.json to content.db: drop, regloss, re-rank, trim to 2500.

The deck is built to 3200 candidates because the review drops ~15%; trimming to
2500 AFTER the drops means the deck is 2500 good cards rather than 2500 cards of
which 375 are junk.

Nothing is silently deleted. Every drop and regloss is written to a `review`
table in content.db so the decision is inspectable and reversible -- the LLM
proposed, this records, Nick can overrule.
"""

import json
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
REVIEW = BASE / "build" / "review.json"
KEEP = 2500

# Connectors Nick wants to LEARN but the reviewer drops as "function words".
# `perché/quando/quindi/dunque/cioè/comunque/infatti/inoltre` already survive as
# adverbs; these pure conjunctions do not, yet they're exactly the glue that makes
# him sound fluent ("...ma non posso", "...mentre aspetto"). They carry real
# corpus frequency, so they earn honest ranks from the count-DESC re-rank below --
# no invented numbers. Protected here from BOTH the drop verdict and the top-2500
# trim, and flagged is_connector so the app teaches them in context, not as bare
# EN->IT flashcards (a connector alone is nearly unlearnable). Curated, not
# derived -- which handful to force in is a judgement call.
CONNECTOR_ALLOWLIST = {
    "ma": "but", "però": "but, however", "mentre": "while, whereas",
    "tuttavia": "however, nevertheless", "anzi": "rather, on the contrary",
    "oppure": "or, or else", "eppure": "and yet", "sebbene": "although",
    "benché": "although, though", "perciò": "so, therefore",
}

AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_log (
    lemma    TEXT,
    pos      TEXT,
    verdict  TEXT,
    old_gloss TEXT,
    new_gloss TEXT,
    why      TEXT
);
"""


def _known_words() -> list[str]:
    """Lemmas he imported from Duolingo, if any. Read-only on progress.db.

    Only the item_key is stored (word:<lemma>:<pos>), and that's deliberate --
    it's the stable key, so this survives a content rebuild.
    """
    p = Path(__file__).parent.parent.parent / "data" / "progress.db"
    if not p.exists():
        return []
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        return [r[0].split(":")[1] for r in
                c.execute("SELECT item_key FROM known_import")]
    except sqlite3.OperationalError:
        return []          # no import yet


def main():
    verdicts = json.loads(REVIEW.read_text())
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(AUDIT_SCHEMA)
    conn.execute("DELETE FROM review_log")

    before = conn.execute("SELECT COUNT(*) FROM word").fetchone()[0]

    by_lemma = {}
    for v in verdicts:
        if v.get("lemma"):
            by_lemma[v["lemma"]] = v

    dropped = reglossed = 0
    for row in conn.execute("SELECT id, lemma, pos, gloss FROM word").fetchall():
        v = by_lemma.get(row["lemma"])
        if not v:
            continue
        verdict = v.get("verdict")
        if row["lemma"] in CONNECTOR_ALLOWLIST:
            verdict = None      # never drop/regloss a connector we're forcing in
        if verdict == "drop":
            conn.execute(
                "INSERT INTO review_log (lemma,pos,verdict,old_gloss,new_gloss,why) "
                "VALUES (?,?,?,?,NULL,?)",
                (row["lemma"], row["pos"], "drop", row["gloss"], v.get("why")),
            )
            conn.execute("DELETE FROM word WHERE id=?", (row["id"],))
            dropped += 1
        elif verdict == "regloss" and v.get("gloss"):
            conn.execute(
                "INSERT INTO review_log (lemma,pos,verdict,old_gloss,new_gloss,why) "
                "VALUES (?,?,?,?,?,?)",
                (row["lemma"], row["pos"], "regloss", row["gloss"], v["gloss"], v.get("why")),
            )
            # glosses_json goes too, not just the prompt. The reviewer already
            # merges the senses worth keeping ("to do, to make"), so the raw
            # list behind it is what it replaced -- leaving it meant a clean
            # prompt ("to be") sitting above an "also means:" line reading
            # "Used as a copula. Denotes absolute time."
            conn.execute(
                "UPDATE word SET gloss=?, glosses_json=? WHERE id=?",
                (v["gloss"], json.dumps([v["gloss"]], ensure_ascii=False), row["id"]))
            reglossed += 1

    # Re-rank the survivors by frequency, then trim.
    rows = conn.execute("SELECT id FROM word ORDER BY count DESC").fetchall()
    for new_rank, r in enumerate(rows, 1):
        conn.execute("UPDATE word SET rank=? WHERE id=?", (new_rank, r["id"]))

    # Words he already knows are EXEMPT from the trim. They're his starting
    # point, and several are exactly what Milan asks for -- farmacia, gelateria,
    # cappuccino, cornetto -- they just aren't top-2500 by SUBTITLE frequency,
    # because films discuss pharmacies less than people do. Cutting a word he
    # already owns, to make room for one he doesn't, is backwards. They cost
    # almost nothing: he knows them, so they mature in two or three reps.
    # Connectors we're forcing in survive the trim too, even if subtitle
    # frequency would rank some (sebbene, benché) past the cutoff.
    keep_extra = list(_known_words()) + list(CONNECTOR_ALLOWLIST)
    conn.execute(
        "UPDATE word SET is_connector=1 WHERE lemma IN (%s)"
        % ",".join("?" * len(CONNECTOR_ALLOWLIST)), tuple(CONNECTOR_ALLOWLIST))
    if keep_extra:
        qs = ",".join("?" * len(keep_extra))
        n_saved = conn.execute(
            f"SELECT COUNT(*) c FROM word WHERE rank > ? AND lemma IN ({qs})",
            (KEEP, *keep_extra)).fetchone()["c"]
        conn.execute(
            f"DELETE FROM word WHERE rank > ? AND lemma NOT IN ({qs})",
            (KEEP, *keep_extra))
        print(f"kept {n_saved} words past the cutoff because he already knows them",
              file=sys.stderr)
    else:
        conn.execute("DELETE FROM word WHERE rank > ?", (KEEP,))
    conn.commit()
    conn.execute("VACUUM")

    after = conn.execute("SELECT COUNT(*) FROM word").fetchone()[0]
    print(f"reviewed  {len(verdicts)}", file=sys.stderr)
    print(f"  dropped    {dropped}", file=sys.stderr)
    print(f"  reglossed  {reglossed}", file=sys.stderr)
    print(f"{before} -> {after} words (trimmed to top {KEEP} survivors)", file=sys.stderr)

    print("\n=== top 30 after review ===", file=sys.stderr)
    for r in conn.execute("SELECT rank, lemma, pos, gloss FROM word ORDER BY rank LIMIT 30"):
        print(f"  {r['rank']:>4}  {r['lemma']:<14} {r['pos']:<6} {r['gloss'][:48]}", file=sys.stderr)


if __name__ == "__main__":
    main()
