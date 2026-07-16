"""Import a list of words Nick already met in Duolingo.

    python3 src/import_known.py my-duolingo-words.txt

Accepts one word per line, or comma/tab/semicolon separated, or "italian, english"
pairs (the English is ignored -- the Italian is the key). Case and accents are
forgiven on the way in, because the point is to match a hand-made list, not to
test him on it.

WHAT "KNOWN" MEANS HERE, and it matters:

  These words are marked MET, not MASTERED. He reached them by doing Duolingo
  lesson 1 and testing out of the unit, which produces words he can READ. That's
  recognition, not production -- the exact gap this app exists to close.

  So an imported word skips the teaching steps (Meet, Recognize -- he's seen it)
  and enters the queue directly at production. If he can produce it, FSRS matures
  it in two or three reps and it costs him almost nothing. If he can't, it lands
  in the normal learning queue where it belongs.

  Marking them mastered instead would hand them long intervals immediately, so
  the words he HALF-knows -- his highest-value words -- would be the ones he
  never drills. That would quietly defeat the whole point.
"""

import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

DATA = Path(__file__).parent.parent.parent / "data"
CONTENT = DATA / "content.db"
PROGRESS = DATA / "progress.db"

SPLIT = re.compile(r"[,\t;|]")

# Duolingo lists nouns with their article; our lemmas are bare. Two forms, and
# the elided one has NO space -- "l'acqua", not "l' acqua" -- so a single
# `article\s+` pattern silently misses every vowel-initial noun he lists.
ARTICLE = re.compile(
    r"^(?:il|lo|la|i|gli|le|un|uno|una)\s+"
    r"|^(?:l|un|dell|all|nell|sull|dall|quell|bell)['’]",
    re.I,
)


def deaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


HEADER = re.compile(r"^\d+\s+words?$|^recently learned$|^#", re.I)


def clean(s: str) -> str:
    s = ARTICLE.sub("", s.strip())
    return s.strip(' "\'.').lower()


def parse(path: Path) -> list[str]:
    """Read a word list. Handles two shapes.

    PAIRED (what Duolingo's page copy-pastes as) -- blank-line-separated blocks
    where the FIRST line is Italian and the rest is the English gloss:

        buonanotte
        goodnight, good night

        troppo
        too

    Taking the first comma-field of every LINE, as the flat parser does, imports
    the English too -- and that isn't merely noise. `no`, `in`, `a`, `e` are
    words in BOTH languages, so the English glosses would silently mark real
    Italian words as known.

    FLAT -- one entry per line, optionally "italiano, english".
    """
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8").strip())
    paired = sum(1 for b in blocks if len(b.strip().splitlines()) >= 2)
    out = []

    if paired >= max(3, len(blocks) // 2):
        for b in blocks:
            lines = [l for l in b.strip().splitlines() if l.strip()]
            for l in lines:
                if HEADER.match(l.strip()):
                    continue
                out.append(clean(SPLIT.split(l)[0]))   # first line only = Italian
                break
    else:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or HEADER.match(line):
                continue
            out.append(clean(SPLIT.split(line)[0]))
    return [w for w in out if w]


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    words = parse(Path(sys.argv[1]))
    print(f"read {len(words)} entries", file=sys.stderr)

    c = sqlite3.connect(f"file:{CONTENT}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row

    # Index the deck by lemma AND by every surface form that folded into it, so
    # "vado" from his list matches the `andare` card.
    by_lemma, by_form = {}, {}
    import json
    for r in c.execute("SELECT item_key, lemma, forms_json FROM word"):
        by_lemma[deaccent(r["lemma"])] = r["item_key"]
        for f in json.loads(r["forms_json"] or "[]"):
            by_form.setdefault(deaccent(f), r["item_key"])
    # kaikki's full inflection map, so any form he lists resolves to its lemma.
    forms_to_lemma = {}
    try:
        import pickle
        ix = pickle.loads((Path(__file__).parent.parent / "build" / "kaikki.pkl").read_bytes())
        for form, targets in ix["forms"].items():
            for t in targets:
                if deaccent(t) in by_lemma:
                    forms_to_lemma.setdefault(deaccent(form), by_lemma[deaccent(t)])
                    break
    except FileNotFoundError:
        pass

    p = sqlite3.connect(PROGRESS)
    p.row_factory = sqlite3.Row
    # Apply the FULL app schema, not just our own table. Creating progress.db
    # with known_import alone leaves a half-formed database if the import runs
    # before the app has ever started -- and the hourly backup then dies on
    # "no such table: card" while still writing a snapshot, i.e. it produces a
    # backup of a broken database and reports failure only to a log file.
    schema = (Path(__file__).parent.parent.parent / "app" / "schema_progress.sql")
    if schema.exists():
        p.executescript(schema.read_text())
    else:
        p.executescript(
            "CREATE TABLE IF NOT EXISTS known_import ("
            " item_key TEXT PRIMARY KEY, source TEXT, raw TEXT,"
            " added_at TEXT NOT NULL DEFAULT (datetime('now')));")
    p.commit()

    def resolve(tok):
        d = deaccent(tok)
        return by_lemma.get(d) or by_form.get(d) or forms_to_lemma.get(d)

    hit, miss, phrases = [], [], 0
    for w in words:
        key = resolve(w)
        if key:
            hit.append((key, w))
            continue
        # Roughly 25 entries are PHRASES -- "come stai", "ho bisogno di",
        # "centro commerciale". The deck holds single lemmas, so a phrase can
        # never match whole. But he HAS met every word inside it, so credit
        # them individually rather than throwing the entry away.
        if " " in w:
            got = [resolve(t) for t in w.split()]
            got = [g for g in got if g]
            if got:
                phrases += 1
                hit.extend((g, w) for g in got)
                continue
        miss.append(w)

    for key, raw in hit:
        p.execute("INSERT OR IGNORE INTO known_import (item_key, source, raw) "
                  "VALUES (?, 'duolingo', ?)", (key, raw))
    p.commit()

    n = p.execute("SELECT COUNT(*) c FROM known_import").fetchone()["c"]
    print(f"\nmatched  {len(set(k for k, _ in hit))} distinct deck words", file=sys.stderr)
    print(f"unmatched {len(miss)}", file=sys.stderr)
    print(f"phrases split into their words: {phrases}", file=sys.stderr)
    print(f"known_import now holds {n}", file=sys.stderr)

    if miss:
        print("\n=== not in the deck (first 25) ===", file=sys.stderr)
        print("(proper nouns, words outside the top 2500, or typos)", file=sys.stderr)
        for w in miss[:25]:
            print(f"  {w}", file=sys.stderr)

    print("\nThese are marked MET, not mastered: they skip Meet/Recognize and go", file=sys.stderr)
    print("straight to production. Produce them and they mature in 2-3 reps;", file=sys.stderr)
    print("fail and they join the normal queue. Recognition isn't production.", file=sys.stderr)


if __name__ == "__main__":
    main()
