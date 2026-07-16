"""Map the hermitdave frequency list onto kaikki lemmas and build content.db.

Three problems get solved in one pass:

1. LEMMATIZATION. The raw list is surface forms -- the `andare` family alone
   occupies 12 slots in the top 1800 (va, andare, andiamo, vai, vado, andato,
   andata, andate, vanno, andati, andava, andro). kaikki's form_of links
   resolve them deterministically, from Wiktionary rather than a model guessing
   at bare tokens.

2. ACCENT FOLDING. The corpus stores accented and unaccented variants as
   separate entries with roughly 50/50 counts (piu 394k / piu` 424k), so every
   accented word ranks about half as high as it should and burns two slots.
   We fold -- but ONLY where the unaccented form is not itself a real word.
   `piu` isn't Italian; `e`, `da`, `la`, `si`, `ne`, `se`, `pero` are, and
   folding those would merge genuinely different words.

3. FUNCTION-WORD FILTERING. You don't drill `di` as a flashcard; you absorb it
   from sentences. Content words only.
"""

import json
import pickle
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

BASE = Path(__file__).parent.parent
BUILD = BASE / "build"
RAW = BASE / "raw" / "it_50k.txt"
OUT_DB = BASE.parent / "data" / "content.db"
SCHEMA = (BASE / "schema_content.sql").read_text()

TOP_N = 3200  # review drops ~15%; trim to 2500 survivors after

# POS worth drilling. kaikki POS vocabulary.
DRILL_POS = {"noun", "verb", "adj", "adv", "intj", "phrase"}

# --- accent fold thresholds, measured rather than guessed (diagnose_accents.py) ---
#
# When a corpus drops accents at random, both spellings end up with roughly
# EQUAL counts, and that fingerprint turns out to be sharp. Across 409 collisions
# above the count floor, every real accent-drop artifact lands in 0.70-1.37:
#   pero/pero` 0.70 · caffe/caffe` 0.94 · citta/citta` 1.00 · perche/perche` 1.17
# while genuine homograph pairs start at 2.89 and run to 11441:
#   e/e` 2.89 · li/li` 2.99 · si/si` 3.16 · ne/ne` 26 · la/la` 89 · da/da` 99
# The gap between 1.37 and 2.89 is empty, so 2.0 sits in dead space with margin
# both ways.
#
# This subsumes the naive "is the unaccented form a real word?" test, which was
# too conservative in both directions: `perche` IS real (plural of perca, a
# perch) and `papa` IS real (pope), yet 489k and 71k occurrences are obviously
# `perche`` and `papa`` -- movie subtitles do not discuss fish and popes that often.
FOLD_RATIO_LO, FOLD_RATIO_HI = 0.5, 2.0
FOLD_MIN_COUNT = 5000


def deaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def load_freq():
    out = {}
    for line in RAW.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isalpha():
            out[parts[0].lower()] = int(parts[1])
    return out


def fold_target(word, freq, ix):
    """If `word` is an accent-dropped spelling, return the real spelling.

    Runs BEFORE lemma/form resolution: a spelling artifact isn't a word to be
    resolved, it's a word to be corrected first.
    """
    if deaccent(word) != word:
        return None  # already accented
    count = freq.get(word, 0)
    variants = {
        v for v in ix["deaccent_map"].get(word, set())
        if v != word and deaccent(v) == word
    }
    if not variants:
        return None
    acc = max(variants, key=lambda v: freq.get(v, 0))
    acc_count = freq.get(acc, 0)

    # A. Not Italian at all -> the accented spelling is the only reading. (piu, gia)
    if word not in ix["all_words"]:
        return acc if acc_count > 0 else None

    # B. Real word, but the counts show the split fingerprint. (perche, papa, pero)
    if count >= FOLD_MIN_COUNT and acc_count >= FOLD_MIN_COUNT:
        if FOLD_RATIO_LO <= count / acc_count <= FOLD_RATIO_HI:
            return acc
    return None


def resolve(word, freq, ix):
    """Surface form -> [(lemma, how), ...]. Empty if we can't place it.

    Returns a LIST because a surface form is often genuinely two words, and
    picking one loses the other. `porta` is both "door" (noun) and "he/she
    carries" (portare). Lemma-first would drop `portare`; form-first would drop
    the door -- a word you actually need in Milan. So credit both readings and
    let the frequency ranking sort it out; the cost is some double-counting
    among words that are all top-ranked anyway.
    """
    lemmas, forms = ix["lemma_words"], ix["forms"]
    how = ""

    # 0. Repair the spelling before trying to resolve it -- an accent-dropped
    #    token isn't a word to look up, it's a word to correct first.
    acc = fold_target(word, freq, ix)
    if acc is not None:
        word, how = acc, "fold+"

    out = []
    if word in lemmas:
        out.append((word, how + "lemma"))

    # A form can be ambiguous (vai -> andare|vaiare, sai -> sapere|saio); break
    # the tie on the candidate's own corpus frequency. `vaiare` and `saio` are
    # near-absent; `andare` and `sapere` are top-200.
    if word in forms:
        cands = [t for t in forms[word] if t in lemmas and t != word]
        if cands:
            out.append((max(cands, key=lambda t: freq.get(t, 0)), how + "form"))

    if not out:
        return [], "unresolved"
    return out, "+".join(h for _, h in out)


def main():
    ix = pickle.loads((BUILD / "kaikki.pkl").read_bytes())
    lemmas = ix["lemmas"]

    freq = load_freq()
    print(f"read {len(freq)} surface forms", file=sys.stderr)

    agg = defaultdict(lambda: {"count": 0, "forms": []})
    how_counts = defaultdict(int)
    unresolved = []
    folds = []

    for word, count in sorted(freq.items(), key=lambda kv: -kv[1]):
        acc = fold_target(word, freq, ix)
        if acc is not None:
            folds.append((count, word, acc, freq.get(acc, 0)))
        targets, how = resolve(word, freq, ix)
        how_counts[how] += 1
        if not targets:
            unresolved.append((word, count))
            continue
        for lemma, _ in targets:
            agg[lemma]["count"] += count
            agg[lemma]["forms"].append(word)

    print(f"\n=== accent folds applied: {len(folds)} ===", file=sys.stderr)
    print("(every one of these is a corpus spelling artifact, not a word)", file=sys.stderr)
    for count, w, acc, ac in sorted(folds, key=lambda f: -f[0])[:20]:
        print(f"  {w:<12}{count:>9}  ->  {acc:<12}{ac:>9}   ratio {count/max(ac,1):.2f}", file=sys.stderr)

    print("\nresolution:", file=sys.stderr)
    for h, n in sorted(how_counts.items(), key=lambda kv: -kv[1]):
        print(f"  {h:20} {n:6}", file=sys.stderr)

    # Pick the best POS per lemma: prefer the drillable one with the most senses.
    ranked = []
    for lemma, rec in agg.items():
        cands = [(p, d) for (w, p), d in lemmas.items() if w == lemma and p in DRILL_POS]
        if not cands:
            continue
        pos, data = max(cands, key=lambda pd: len(pd[1]["glosses"]))
        ranked.append((rec["count"], lemma, pos, data, rec["forms"]))

    ranked.sort(key=lambda r: -r[0])
    top = ranked[:TOP_N]
    print(f"\n{len(agg)} lemmas aggregated -> {len(ranked)} drillable -> top {len(top)}", file=sys.stderr)

    OUT_DB.parent.mkdir(parents=True, exist_ok=True)
    if OUT_DB.exists():
        OUT_DB.unlink()
    conn = sqlite3.connect(OUT_DB)
    conn.executescript(SCHEMA)

    for i, (count, lemma, pos, data, forms_) in enumerate(top, 1):
        conn.execute(
            "INSERT INTO word (item_key, rank, lemma, pos, gloss, glosses_json, gender, "
            "plural, ipa, audio, count, forms_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"word:{lemma}:{pos}",
                i,
                lemma,
                pos,
                data["glosses"][0],
                json.dumps(data["glosses"], ensure_ascii=False),
                data["gender"],
                data["plural"],
                data["ipa"],
                data["audio"],
                count,
                json.dumps(sorted(set(forms_))[:12], ensure_ascii=False),
            ),
        )

    # The grader's arbiter: every real Italian word we know of.
    conn.executemany(
        "INSERT OR IGNORE INTO lexicon (word) VALUES (?)",
        ((w,) for w in ix["all_words"]),
    )
    conn.commit()

    nlex = conn.execute("SELECT COUNT(*) FROM lexicon").fetchone()[0]
    print(f"wrote {len(top)} words + {nlex} lexicon entries -> {OUT_DB}", file=sys.stderr)

    print("\n=== top 25 ===", file=sys.stderr)
    for r in conn.execute("SELECT rank, lemma, pos, gloss, count FROM word ORDER BY rank LIMIT 25"):
        print(f"  {r[0]:>4}  {r[1]:<14} {r[2]:<6} {r[4]:>9}  {r[3][:44]}", file=sys.stderr)

    print("\n=== accent-fold audit (these should be single, high-ranked entries) ===", file=sys.stderr)
    for w in ["più", "perché", "così", "già", "può", "città", "verità", "però"]:
        r = conn.execute(
            "SELECT rank, lemma, count, forms_json FROM word WHERE lemma=?", (w,)
        ).fetchone()
        print(f"  {w:9} {'#'+str(r[0]) if r else 'ABSENT':<7} {r[2] if r else '':>9}  folded={r[3] if r else ''}", file=sys.stderr)

    print("\n=== safety: these must NOT have merged ===", file=sys.stderr)
    for a, b in [("e", "è"), ("da", "dà"), ("la", "là"), ("si", "sì"), ("pero", "però")]:
        ra = conn.execute("SELECT rank,count FROM word WHERE lemma=?", (a,)).fetchone()
        rb = conn.execute("SELECT rank,count FROM word WHERE lemma=?", (b,)).fetchone()
        print(f"  {a:6}={'#'+str(ra[0]) if ra else 'filtered':<10} {b:6}={'#'+str(rb[0]) if rb else 'filtered'}", file=sys.stderr)

    print(f"\ntop 15 unresolved by count:", file=sys.stderr)
    for w, c in sorted(unresolved, key=lambda x: -x[1])[:15]:
        print(f"  {w:<16} {c:>9}", file=sys.stderr)

    conn.close()


if __name__ == "__main__":
    main()
