"""Add the words Nick already knows that the frequency cutoff excluded.

His 297 Duolingo words include ~44 that are real Italian but deep outside the
top 2500 BY SUBTITLE FREQUENCY:

    banana #3836 · farmacia #5066 · cappuccino #6853
    pallacanestro #10771 · pompelmo #13399 · gelateria #14071

That gap is the whole critique of themed units in one line: Duolingo taught him
`gelateria` at rank 14,071 before he had covered most of the top 1,000 spoken
words. Films discuss ice cream parlours less often than people do, so subtitle
frequency under-rates exactly the shop vocabulary a visitor needs.

Widening the deck to rank 14,000 would be absurd. But he already OWNS these, so
dropping them to make room for words he doesn't own is backwards, and they cost
almost nothing -- he knows them, so FSRS matures them in two or three reps.

They're appended after the frequency-ranked 2500 and tagged source='duolingo',
so the deck stays honestly ordered and the extension stays visible.
"""

import json
import pickle
import sqlite3
import sys
import unicodedata
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
PROGRESS = BASE.parent / "data" / "progress.db"
PKL = BASE / "build" / "kaikki.pkl"

DRILL_POS = {"noun", "verb", "adj", "adv", "intj", "phrase"}


def deaccent(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


REVIEW_PROMPT = """These Italian words are being added to an EN->IT production deck \
for someone moving to Milan. He sees the English gloss and must produce the Italian. \
The glosses below came straight from Wiktionary and are often the wrong SENSE for a \
card: `pasta` arrives as "paste" when it plainly wants "pasta".

For each, give the gloss that is the primary everyday meaning in modern Italian, \
phrased as a natural card prompt. Keep it short.

Return ONLY a JSON array, no prose:
[{"lemma":"...","gloss":"..."}]

Words:
"""


def _review_added(conn, added):
    """Regloss the added words. Reports failure LOUDLY.

    This silently did nothing for a whole round because the 300s timeout was too
    short for a 40-word batch and the exception was swallowed by a bare `pass`.
    A skipped review looked exactly like a review that found nothing to change --
    so `pasta` kept the gloss "paste" and `sciare` kept "to row or steer
    backwards" (a nautical sense) and nothing complained.
    """
    import subprocess
    payload = "\n".join(f'- {l} [{p}] currently "{g}"' for l, p, g in added)
    try:
        r = subprocess.run(["claude", "-p", REVIEW_PROMPT + payload],
                           capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        print("  WARNING: gloss review timed out — added words keep RAW Wiktionary "
              "glosses (pasta -> 'paste'). Re-run to fix.", file=sys.stderr)
        return 0
    if r.returncode != 0:
        print(f"  WARNING: gloss review failed: {r.stderr[:120]}", file=sys.stderr)
        return 0
    txt = r.stdout
    i, j = txt.find("["), txt.rfind("]")
    if i < 0 or j < 0:
        print(f"  WARNING: no JSON in gloss review: {txt[:120]}", file=sys.stderr)
        return 0
    try:
        got = json.loads(txt[i:j + 1])
    except json.JSONDecodeError as e:
        print(f"  WARNING: gloss review returned bad JSON: {e}", file=sys.stderr)
        return 0
    n = 0
    for g in got:
        if g.get("lemma") and g.get("gloss"):
            cur = conn.execute(
                "UPDATE word SET gloss=?, glosses_json=? WHERE lemma=? AND source='duolingo'",
                (g["gloss"], json.dumps([g["gloss"]], ensure_ascii=False), g["lemma"]))
            n += cur.rowcount
    conn.commit()
    print(f"  reglossed {n}/{len(added)} added words", file=sys.stderr)
    return n


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: extend_deck.py <wordlist.txt>")
    sys.path.insert(0, str(Path(__file__).parent))
    from import_known import parse

    words = [w for w in parse(Path(sys.argv[1])) if " " not in w]
    ix = pickle.loads(PKL.read_bytes())
    lemmas, forms = ix["lemmas"], ix["forms"]
    function_words = ix["function_words"]

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("ALTER TABLE word ADD COLUMN source TEXT")
    except sqlite3.OperationalError:
        pass

    have = {deaccent(r["lemma"]) for r in conn.execute("SELECT lemma FROM word")}
    dropped = {r["lemma"] for r in conn.execute(
        "SELECT lemma FROM review_log WHERE verdict='drop'")}
    max_rank = conn.execute("SELECT MAX(rank) m FROM word").fetchone()["m"] or 0

    added, skipped = [], []
    for w in words:
        d = deaccent(w)
        if d in have:
            continue
        # Respect the review. It dropped `io`, `ma`, `no`, `non`, `pizza`, `ah`,
        # `roma` for good reasons ("identical to English; zero learning value"),
        # and knowing a word is not an argument for drilling it.
        if w in dropped:
            skipped.append((w, "review dropped it"))
            continue
        if w in function_words:
            skipped.append((w, "function word — absorbed, not drilled"))
            continue

        # Resolve to a lemma the way the deck does.
        lemma = w
        if not any((lemma, p) in lemmas for p in DRILL_POS):
            for t in forms.get(w, ()):
                if any((t, p) in lemmas for p in DRILL_POS):
                    lemma = t
                    break
        # Re-check the RESOLVED lemma against the drop list, not just the raw
        # word. `amica` resolves to `amicarsi` -- a ghost lemma the review killed
        # precisely because its whole frequency was stolen from `amico`. Checking
        # only the input word lets the ghost back in through the side door.
        if lemma in dropped:
            skipped.append((w, f"resolves to {lemma}, which the review dropped"))
            continue

        cands = [(p, d2) for (l, p), d2 in lemmas.items()
                 if l == lemma and p in DRILL_POS]
        if not cands:
            skipped.append((w, "no usable Wiktionary entry"))
            continue
        if deaccent(lemma) in have:
            continue
        pos, data = max(cands, key=lambda pd: len(pd[1]["glosses"]))

        max_rank += 1
        conn.execute(
            "INSERT OR IGNORE INTO word (item_key, rank, lemma, pos, gloss, glosses_json, "
            "gender, plural, ipa, audio, count, forms_json, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,0,'[]','duolingo')",
            (f"word:{lemma}:{pos}", max_rank, lemma, pos, data["glosses"][0],
             json.dumps(data["glosses"][:4], ensure_ascii=False), data["gender"],
             data["plural"], data["ipa"], data["audio"]))
        have.add(deaccent(lemma))
        added.append((lemma, pos, data["glosses"][0]))
    conn.commit()

    # These bypassed review_deck.py, so they carry RAW Wiktionary glosses -- and
    # raw glosses are exactly what the review exists to fix. `pasta` arrives as
    # "paste", which is a real sense and the wrong card. One batch, ~40 words.
    if added:
        _review_added(conn, added)

    # Close the rank gaps. apply_review exempts known words from the trim, so
    # they keep their ORIGINAL ranks (~2600) while everything else is 1..2500 --
    # leaving 182 holes, and extend_deck then appends past the max. Relative
    # order is what rank means here, so re-rank densely and the holes go away.
    rows = conn.execute(
        "SELECT id FROM word ORDER BY CASE WHEN source='duolingo' THEN 1 ELSE 0 END, rank"
    ).fetchall()
    for new_rank, r in enumerate(rows, 1):
        conn.execute("UPDATE word SET rank=? WHERE id=?", (new_rank, r["id"]))
    conn.commit()

    print(f"added {len(added)} words he already knows but the cutoff excluded",
          file=sys.stderr)
    for lemma, pos, gloss in added[:20]:
        cur = conn.execute("SELECT gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
        now = cur["gloss"] if cur else gloss
        mark = "  ->" if now != gloss else "   ="
        print(f"  {lemma:16} {pos:6} {gloss[:32]:<34}{mark} {now[:34]}", file=sys.stderr)
    if skipped:
        print(f"\nskipped {len(skipped)}:", file=sys.stderr)
        for w, why in skipped[:10]:
            print(f"  {w:16} {why}", file=sys.stderr)
    n = conn.execute("SELECT COUNT(*) c FROM word").fetchone()["c"]
    print(f"\ndeck is now {n} words", file=sys.stderr)
    print("Re-run import_known.py so these resolve into known_import.", file=sys.stderr)


if __name__ == "__main__":
    main()
