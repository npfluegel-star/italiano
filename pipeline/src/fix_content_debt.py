"""Hand-adjudicated content defects an adversarial audit found. Deterministic.

Every one of these was found by reading the actual Italian, not by a rule -- so
there is nothing to derive and no heuristic to generalise. They're pinned here
as a closed, explained list, and re-applied after every rebuild, because a
rebuild regenerates all of this from kaikki and the LLM passes and would quietly
bring each one back.

The POS fixes RE-KEY words (`item_key` is `word:<lemma>:<pos>` and it's the join
to progress.db), so this must run while progress.db is still empty, or the cards
detach. Same now-or-never window fix_nouns.py used. It also carries
`known_import` and `sentence` rows across, which fix_nouns had to learn the hard
way.
"""

import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent.parent
DB = Path(sys.argv[1]) if len(sys.argv) > 1 else BASE / "data" / "content.db"
PROGRESS = BASE / "data" / "progress.db"

# (lemma, new_pos, why). kaikki files these under a POS that contradicts the
# gloss the deck actually teaches -- merge.py picks POS by gloss count and
# breaks ties on Wiktionary's section order, so a word with more noun senses
# than verb senses lands as a noun even when the deck teaches the verb.
POS_FIX = [
    ("piacere", "verb", "rank 56, glossed 'to like, to be pleasing to (mi piace)' — a verb"),
    ("grande", "adj", "rank 126, 'big, large; great' — an adjective, not an adverb"),
    ("militare", "noun", "'soldier, serviceman; (adj.) military' — the deck teaches the noun"),
    ("avvenire", "verb", "'to happen, occur; (noun) the future' — the deck teaches the verb"),
]

# (lemma, new_gloss, why)
GLOSS_FIX = [
    ("ghiacciare", "to freeze, to ice over",
     "was 'ice (frozen water)' — that's the NOUN ghiaccio, which is its own card "
     "at rank 1409. The card asked for a noun and expected a verb."),
]

# Cards that aren't lemmas at all: imperative+clitic forms. (`esserci`,
# `andarsene`, `farcela`, `metterci` ARE legitimate pronominal lemmas and stay.)
DROP_WORDS = [
    ("vattene", "imperative+clitic of andarsene, not a lemma"),
    ("credimi", "imperative+clitic of credere, not a lemma"),
]

# Sentences that are correct Italian and still must go.
DROP_SENTENCES = [
    (1072, "`La scopo io, tu non la scopi mai.` means 'I'll sweep it, you never "
           "sweep it' — but `scopare` is glossed 'to fuck (vulgar); literally to "
           "sweep' and out of context `La scopo io` reads to any Italian as "
           "'I'll fuck her.' #1071 (`Devo scopare la casa`) is fine: the "
           "explicit object disambiguates."),
]

# (lemma, alternate_text, why) — accepting these teaches a false equivalence.
DROP_ALTERNATES = [
    ("colpito", "battuto",
     "gloss is 'hit, shot, struck'. `battuto` is beaten/defeated — never shot."),
]


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    done = []

    for lemma, pos, why in POS_FIX:
        r = conn.execute("SELECT id, item_key, pos FROM word WHERE lemma=?",
                         (lemma,)).fetchone()
        if r is None or r["pos"] == pos:
            continue
        new_key = f"word:{lemma}:{pos}"
        # Carry the dependants. A re-key that orphans a sentence is a card whose
        # content silently vanishes.
        conn.execute("UPDATE sentence SET item_key=? WHERE item_key=?",
                     (new_key, r["item_key"]))
        conn.execute("UPDATE word SET pos=?, item_key=? WHERE id=?",
                     (pos, new_key, r["id"]))
        # A verb has no plural, and re-filing a noun->verb strands the noun's.
        # `piacere` kept `piaceri` and tripped the deck's own no-verb-plural
        # invariant -- caught by an existing test, not by me.
        if pos == "verb":
            conn.execute("UPDATE word SET plural=NULL, gender=NULL WHERE id=?",
                         (r["id"],))
        done.append(f"  pos    {lemma:12} {r['pos']:5} -> {pos:5}  ({why})")

    for lemma, gloss, why in GLOSS_FIX:
        n = conn.execute("UPDATE word SET gloss=? WHERE lemma=? AND gloss!=?",
                         (gloss, lemma, gloss)).rowcount
        if n:
            done.append(f"  gloss  {lemma:12} -> {gloss!r}")

    for lemma, why in DROP_WORDS:
        r = conn.execute("SELECT id, item_key FROM word WHERE lemma=?",
                         (lemma,)).fetchone()
        if r is None:
            continue
        conn.execute("DELETE FROM sentence WHERE item_key=?", (r["item_key"],))
        conn.execute("DELETE FROM alternate WHERE word_id=?", (r["id"],))
        conn.execute("DELETE FROM word WHERE id=?", (r["id"],))
        done.append(f"  drop   {lemma:12} ({why})")

    for sid, why in DROP_SENTENCES:
        conn.execute("DELETE FROM sentence_alt WHERE sentence_id=?", (sid,))
        if conn.execute("DELETE FROM sentence WHERE id=?", (sid,)).rowcount:
            done.append(f"  drop   sentence #{sid}")

    for lemma, text, why in DROP_ALTERNATES:
        n = conn.execute(
            "DELETE FROM alternate WHERE text=? AND word_id="
            "(SELECT id FROM word WHERE lemma=?)", (text, lemma)).rowcount
        if n:
            done.append(f"  unlink {lemma} -/-> {text}  ({why})")

    # Re-rank densely. Dropping a card leaves holes, and `rank` is compared as a
    # NUMBER by the i+1 sentence window and the on-ramp neighbourhood -- so holes
    # quietly widen every window that spans one. drop_inflections.py re-ranks
    # after ITS drops for the same reason, and the deck pins the invariant
    # (test_ranks_are_dense_and_ordered), which is what caught this.
    rows = conn.execute("SELECT id FROM word ORDER BY rank").fetchall()
    conn.executemany("UPDATE word SET rank=? WHERE id=?",
                     [(i, r["id"]) for i, r in enumerate(rows, 1)])
    conn.commit()

    for line in done:
        print(line, file=sys.stderr)
    print(f"\napplied {len(done)} adjudications; deck re-ranked 1..{len(rows)}",
          file=sys.stderr)

    orphans = conn.execute(
        "SELECT COUNT(*) c FROM sentence WHERE item_key NOT IN "
        "(SELECT item_key FROM word)").fetchone()["c"]
    if orphans:
        sys.exit(f"FATAL: {orphans} sentences orphaned by a re-key")

    # A re-key detaches progress.db rows keyed on the old POS. Report it loudly:
    # silently losing his imported words is exactly the kind of thing that looks
    # like nothing happened.
    if PROGRESS.exists():
        p = sqlite3.connect(f"file:{PROGRESS}?mode=ro", uri=True)
        try:
            keys = {r[0] for r in conn.execute("SELECT item_key FROM word")}
            lost = [r[0] for r in p.execute("SELECT item_key FROM known_import")
                    if r[0] not in keys]
            if lost:
                print(f"\n  {len(lost)} known_import rows detached by the re-key:",
                      file=sys.stderr)
                for k in lost:
                    print(f"    {k}", file=sys.stderr)
                print("  re-attach with pipeline/src/import_known.py, or by lemma.",
                      file=sys.stderr)
        except sqlite3.OperationalError:
            pass


if __name__ == "__main__":
    main()
