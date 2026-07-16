"""Drop deck entries that are just an inflection of another deck entry.

Wiktionary carries `morto` as its own NOUN and `preso` as its own ADJECTIVE, so
they survive the `'form-of' not in senses[0]['tags']` filter that catches the
obvious inflections. What gives them away is the GLOSS:

    morto     dead (past participle of morire)
    bella     beautiful, pretty (feminine of bello)
    mani      hands (plural of mano)

Three things are wrong with drilling these, in ascending order of severity:

  1. The prompt hands over the answer. "beautiful, pretty (feminine of bello)"
     is not a production card, it's a spelling exercise.
  2. It's already drilled elsewhere. Every one of the 21 in the current deck is
     either a `verb.participle` (so the passato prossimo card covers it) or a
     `word.plural` (so it's stored on the base).
  3. It's UNGRADEABLE against its own sibling. `bella` and `bello` are both in
     the deck, both glossed "beautiful, ...", and build_alternates.py groups on
     the WHOLE gloss -- which differs -- so they are not alternates of each
     other. Typing `bello` for the `bella` card is marked wrong. Same collision
     as qui/qua, one layer down.

review_deck.py should have caught these and didn't: it's an LLM reading glosses
for sense quality, and circularity is a STRUCTURAL property of the gloss, not a
semantic one. It reads "dead (past participle of morire)" as a fine gloss for
`morto`, because it is one -- for a dictionary. Not for a deck that also teaches
`morire`.

Deterministic on purpose. No claude -p: this is a regex and a join, and it has
to give the same answer on every rebuild.

Runs AFTER extend_deck (so the Duolingo words are in and rankable) and BEFORE
the verb steps and sentences (so nothing downstream ever sees a dropped word).
"""

import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

DB = Path(__file__).parent.parent.parent / "data" / "content.db"

# The parenthetical Wiktionary appends to an inflection's gloss. Captures the
# base lemma so we can ask whether the deck already teaches it.
#   "(past participle of morire)"        -> morire
#   "(irregular past participle of prendere)" -> prendere
#   "(past participle of cadere, to fall)"    -> cadere
#   "(feminine of bello)"                -> bello
CIRCULAR = re.compile(
    r"\(\s*(?:irregular\s+)?(?:past\s+|present\s+)?"
    r"(?:participle|plural|singular|feminine|masculine)\s+of\s+"
    r"([a-zàèéìòóùA-Z']+)",
    re.I,
)

# Same idea, but for detecting circularity ANYWHERE in the text -- used to decide
# whether a rescued gloss is actually clean.
ANY_CIRCULAR = re.compile(
    r"\b(?:past\s+|present\s+)?(?:participle|plural|singular|feminine|masculine)"
    r"\s+of\b", re.I)


def clean_gloss(gloss: str) -> str:
    """Strip the circular parenthetical, keep the meaning. Never returns ''."""
    out = re.sub(r"\s*\((?:[^()]*)\)", "", gloss).strip(" ;,")
    return out or gloss


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")   # `alternate` cascades on word.id

    stats = Counter()
    dropped, regloss = [], []

    in_deck = {r["lemma"] for r in conn.execute("SELECT lemma FROM word")}

    for r in conn.execute("SELECT id, item_key, rank, lemma, pos, gloss FROM word"):
        m = CIRCULAR.search(r["gloss"])
        if not m:
            continue
        base = m.group(1).lower()

        if base in in_deck and base != r["lemma"]:
            # The deck already teaches the base. This row is a duplicate whose
            # prompt names its own answer.
            dropped.append((r["rank"], r["lemma"], r["pos"], base, r["gloss"]))
            stats["dropped-base-in-deck"] += 1
            conn.execute("DELETE FROM sentence WHERE item_key=?", (r["item_key"],))
            conn.execute("DELETE FROM alternate WHERE word_id=?", (r["id"],))
            conn.execute("DELETE FROM word WHERE id=?", (r["id"],))
        else:
            # The base ISN'T taught, so the word carries meaning the deck would
            # otherwise lose (a lone participle used as a real adjective). Keep
            # it -- but strip the parenthetical, or the prompt is still an
            # answer key. No such row in today's deck; this is here so the next
            # rebuild doesn't reintroduce the bug in a shape I didn't check.
            new = clean_gloss(r["gloss"])
            if ANY_CIRCULAR.search(new):
                # Nothing survives the strip -- the gloss was ONLY the
                # cross-reference ("plural of mano", no parenthetical). There's
                # no meaning left to put on a card, and the word it points at
                # isn't taught either, so there's nothing to be gained by
                # keeping it. Drop rather than abort the build: this is a data
                # oddity, not a broken pipeline.
                dropped.append((r["rank"], r["lemma"], r["pos"], base, r["gloss"]))
                stats["dropped-gloss-is-only-a-crossref"] += 1
                conn.execute("DELETE FROM sentence WHERE item_key=?", (r["item_key"],))
                conn.execute("DELETE FROM alternate WHERE word_id=?", (r["id"],))
                conn.execute("DELETE FROM word WHERE id=?", (r["id"],))
                continue
            regloss.append((r["rank"], r["lemma"], r["gloss"], new))
            stats["reglossed-base-absent"] += 1
            conn.execute("UPDATE word SET gloss=? WHERE id=?", (new, r["id"]))

    # A verb has no plural. kaikki's `forms` puts the stress-marked noi-form
    # there (siàmo, abbiàmo, facciàmo) -- 663 rows of a word that isn't Italian
    # (the spelling is `siamo`) in a column the word card is free to render.
    # Nothing reads it today. That's not a reason to keep it.
    n_plural = conn.execute(
        "UPDATE word SET plural=NULL WHERE pos='verb' AND plural IS NOT NULL"
    ).rowcount

    conn.commit()

    for k, v in stats.most_common():
        print(f"  {k:24} {v}", file=sys.stderr)
    print(f"  {'verb-plural-nulled':24} {n_plural}", file=sys.stderr)

    if dropped:
        print(f"\n=== dropped {len(dropped)} inflections of words the deck "
              f"already teaches ===", file=sys.stderr)
        for rank, lemma, pos, base, gloss in dropped:
            print(f"  #{rank:<5} {lemma:12} {pos:5} <- {base:12} {gloss[:46]}",
                  file=sys.stderr)
    if regloss:
        print(f"\n=== reglossed {len(regloss)} (base not in deck, kept) ===",
              file=sys.stderr)
        for rank, lemma, old, new in regloss:
            print(f"  #{rank:<5} {lemma:12} {old[:34]!r} -> {new!r}", file=sys.stderr)

    # Re-rank densely. Deleting rows leaves holes, and `rank` is not just an
    # ordering here -- the i+1 sentence constraint compares it as a NUMBER
    # (`rank <= target + SLACK`), so holes quietly widen every window that
    # spans one. test_ranks_are_dense_and_ordered pins this; apply_review.py
    # re-ranks for exactly the same reason after ITS drops.
    #
    # This invalidates sentence.max_rank, which is measured in old ranks. It's a
    # build-time audit artifact and nothing reads it at runtime, but a stale
    # audit number is worse than none -- so re-run load_sentences.py after this
    # (rebuild.sh already orders it that way) and it recomputes against the new
    # ranks and re-audits i+1 against the smaller deck.
    rows = conn.execute("SELECT id FROM word ORDER BY rank").fetchall()
    conn.executemany("UPDATE word SET rank=? WHERE id=?",
                     [(i, r["id"]) for i, r in enumerate(rows, 1)])
    conn.commit()

    n = conn.execute("SELECT COUNT(*) c FROM word").fetchone()["c"]
    print(f"\ndeck: {n} words, re-ranked 1..{n}", file=sys.stderr)

    left = conn.execute(
        "SELECT COUNT(*) c FROM word WHERE gloss LIKE '%participle of%' "
        "OR gloss LIKE '%plural of%' OR gloss LIKE '%feminine of%'").fetchone()["c"]
    # Now a true invariant: every branch above either drops the row or leaves a
    # non-circular gloss, so this can only fire if CIRCULAR matched a shape that
    # ANY_CIRCULAR/the LIKE below didn't. It is not a data check.
    if left:
        sys.exit(f"FATAL: {left} circular glosses survived -- the two patterns "
                 f"disagree about what 'circular' means")


if __name__ == "__main__":
    main()
