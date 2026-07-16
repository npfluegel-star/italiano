"""Audit generated sentences against the i+1 constraint, then load them.

The generator is told to use only words at-or-above the target's frequency rank.
It mostly complies, but "mostly" isn't a plan -- an unaudited pool means cards
that test four unknown words while pretending to teach one. So every sentence is
scored here and violations are rejected, not trusted.

Function words are exempt: articles, prepositions, clitics and conjunctions
aren't in the deck (you absorb them, you don't drill them) so they can't be
ranked and must never count against a sentence.
"""

import json
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = BASE.parent / "data" / "content.db"
SRC = BASE / "build" / "sentences.json"

# Slack: a sentence may reach this far past its target's rank before we reject
# it. Zero would throw away good sentences over one slightly-rarer word, and the
# deck is frequency-ordered so nearby ranks are met within days of each other.
SLACK = 250

SCHEMA = """
CREATE TABLE IF NOT EXISTS sentence (
    id         INTEGER PRIMARY KEY,
    item_key   TEXT NOT NULL,       -- the word this sentence belongs to
    kind       TEXT NOT NULL,       -- practical | grammar
    it         TEXT NOT NULL,
    en         TEXT NOT NULL,       -- the PROMPT: he produces the Italian
    focus      TEXT,                -- grammar only: what it exercises
    max_rank   INTEGER,             -- highest deck rank used (i+1 audit)
    UNIQUE(item_key, kind, it)
);
CREATE INDEX IF NOT EXISTS idx_sent ON sentence(item_key);

CREATE TABLE IF NOT EXISTS sentence_alt (
    sentence_id INTEGER NOT NULL REFERENCES sentence(id) ON DELETE CASCADE,
    text        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sent_alt ON sentence_alt(sentence_id);
"""

# Never counted. Not in the deck by design -- grammar you absorb from sentences
# rather than drill as flashcards -- so they have no rank to compare.
FUNCTION = {
    "il", "lo", "la", "i", "gli", "le", "l", "un", "uno", "una",
    "di", "a", "da", "in", "con", "su", "per", "tra", "fra",
    "del", "dello", "della", "dei", "degli", "delle", "dell",
    "al", "allo", "alla", "ai", "agli", "alle", "all",
    "dal", "dallo", "dalla", "dai", "dagli", "dalle", "dall",
    "nel", "nello", "nella", "nei", "negli", "nelle", "nell",
    "sul", "sullo", "sulla", "sui", "sugli", "sulle", "sull",
    "col", "coi", "e", "ed", "o", "ma", "che", "se", "non", "ne", "ci", "vi",
    "mi", "ti", "si", "lo", "li", "ce", "me", "te", "glielo", "gliela",
    "io", "tu", "lui", "lei", "noi", "voi", "loro", "questo", "questa",
    "questi", "queste", "quello", "quella", "quelli", "quelle", "c", "n",
}

WORD_RE = re.compile(r"[a-zàèéìòùáéíóú]+")   # apostrophe SPLITS: l'ho -> l, ho

# Populated in main() once the rank index exists; proper_nouns() consults it
# to decide whether a sentence-initial capital is a name or a real word.
_KNOWN: set = set()

# Clitics that attach to a verb: farlo = fare+lo, dirmi = dire+mi, andarsene.
# The deck review drops these as artifacts (they aren't lemmas), so they read as
# unknown words and sink perfectly ordinary sentences. Strip and re-check.
CLITICS = ["glielo", "gliela", "gliene", "sene", "melo", "mela", "telo", "tela",
           "celo", "cela", "velo", "vela", "lo", "la", "li", "le", "mi", "ti",
           "ci", "vi", "ne", "si", "gli"]


def deaccent(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


# Italian truncates words before other words, and none of the results are lemmas
# or forms, so each reads as an unknown word and sinks an ordinary sentence:
#   far vedere · bel giorno · buon modo · quell'uomo · Signor Rossi
TRUNCATED = {
    "bel": "bello", "bei": "belli", "begli": "begli", "buon": "buono",
    "gran": "grande", "san": "santo", "quel": "quello", "quell": "quello",
    "qual": "quale", "signor": "signore", "dott": "dottore", "nessun": "nessuno",
    "alcun": "alcuno", "ciascun": "ciascuno", "un": "uno", "suo": "suo",
}


def truncations(tok: str):
    out = []
    if tok in TRUNCATED:
        out.append(TRUNCATED[tok])
    # Infinitives truncate before another verb: "far vedere", "andar via".
    if tok.endswith("r"):
        out.append(tok + "e")
    return out


def declitic(tok: str):
    """farlo -> fare-ish stems to try. Longest clitic first."""
    out = []
    for c in CLITICS:
        if tok.endswith(c) and len(tok) > len(c) + 1:
            stem = tok[: -len(c)]
            out.append(stem)
            # farlo -> far -> fare; dirmi -> dir -> dire
            if stem.endswith("r"):
                out += [stem + "e", stem + "si"]
            # fallo -> fal -> fa (imperative + doubled consonant), dimmi -> dim -> di
            if len(stem) > 1 and stem[-1] == stem[-2:-1]:
                out.append(stem[:-1])
            out.append(stem + "e")
    return out


def load_function_words():
    """Every word Wiktionary calls an article/det/pron/prep/particle.

    These are deliberately absent from the deck -- grammar you absorb, not
    flashcards -- so a hand-written exempt list is guaranteed to be incomplete.
    `altro` and `mio` are the ones that caught me: obviously known, obviously
    not drillable, and scored as i+1 violations because they had no rank.
    """
    try:
        import pickle
        ix = pickle.loads((BASE / "build" / "kaikki.pkl").read_bytes())
        fw = {w.lower() for w in ix["function_words"]}
        return fw | {deaccent(w) for w in fw}
    except (FileNotFoundError, KeyError):
        return set()


def build_ranks(conn):
    """(rank_of, lemma_of) for every surface string we might see.

    lemma_of is what makes "does this sentence contain its target?" answerable.
    A substring test on the LEMMA rejects every verb sentence in the pool, since
    verbs turn up conjugated: `essere` appears as "sono"/"è", never as "essere".
    That check threw away 26 of 48 sentences including the best one in the set --
    "Sono andato io, ma non ho potuto" -- which is essere AND avere in one line.
    """
    # lemma_of maps to a SET, not one lemma. Italian surface forms are routinely
    # ambiguous and first-wins loses the second reading every time:
    #   stato   -> essere (participle) AND stare (participle)
    #   lavoro  -> lavoro (noun, "work") AND lavorare ("I work")
    #   andata  -> andare (participle) AND andata (noun, "one-way trip")
    # With setdefault, "Sono stato qui" fails the does-it-contain-`stare` check
    # and a perfectly good sentence is thrown away.
    rank, lemma_of = {}, {}

    def put(k, v, lemma):
        k = k.lower().strip("'")
        if not k:
            return
        if k not in rank or v < rank[k]:
            rank[k] = v
        lemma_of.setdefault(k, set()).add(lemma)
        d = deaccent(k)
        rank.setdefault(d, v)
        lemma_of.setdefault(d, set()).add(lemma)

    for r in conn.execute("SELECT lemma, rank, forms_json, plural FROM word"):
        put(r["lemma"], r["rank"], r["lemma"])
        for f in json.loads(r["forms_json"] or "[]"):
            put(f, r["rank"], r["lemma"])
        # Noun plurals frequently have NO form_of entry in kaikki -- `giorni`
        # links to nothing. They live in the LEMMA's own forms field instead,
        # which the indexer already pulls out as `plural`. Without this,
        # "Questi giorni sono molto belli" reads as having an unknown word.
        if r["plural"]:
            put(r["plural"], r["rank"], r["lemma"])

    # forms_json is CAPPED AT 12 per word by merge.py -- a debugging breadcrumb,
    # not an index. kaikki has the complete inflection map; use it, and follow
    # TWO hops: `piccole` -> `piccola` -> `piccolo`, because the intermediate
    # feminine form is usually not itself a deck lemma.
    try:
        import pickle
        ix = pickle.loads((BASE / "build" / "kaikki.pkl").read_bytes())
        forms_map = ix["forms"]
        deck = {r["lemma"]: r["rank"] for r in conn.execute("SELECT lemma, rank FROM word")}
        for form, targets in forms_map.items():
            hit = None
            for t in targets:
                if t in deck:
                    hit = t
                    break
                for t2 in forms_map.get(t, ()):     # second hop
                    if t2 in deck:
                        hit = t2
                        break
                if hit:
                    break
            if hit:
                put(form, deck[hit], hit)
    except (FileNotFoundError, KeyError):
        pass
    # Every inflected verb form inherits its lemma's rank AND maps back to it:
    # "vado" is as known as "andare", and it IS andare.
    for r in conn.execute(
        "SELECT f.form, f.lemma, v.rank FROM verb_form_cond f "
        "JOIN verb v ON v.lemma=f.lemma WHERE v.rank IS NOT NULL"):
        for tok in WORD_RE.findall(r["form"].lower()):
            put(tok, r["rank"], r["lemma"])
    for r in conn.execute("SELECT lemma, participle, rank FROM verb WHERE rank IS NOT NULL"):
        put(r["lemma"], r["rank"], r["lemma"])
        pp = r["participle"]
        if pp:
            put(pp, r["rank"], r["lemma"])
            # ALL FOUR genders/numbers. conjugation.py keeps only the masculine
            # singular, but an essere-verb sentence is exactly where the others
            # show up -- "lei è andata", "sono partite". Without these, every
            # feminine-subject sentence for the flagship essere verbs
            # (andare/venire/partire) fails the contains-target check and gets
            # thrown away.
            if pp.endswith("o"):
                for suffix in ("a", "i", "e"):
                    put(pp[:-1] + suffix, r["rank"], r["lemma"])
    return rank, lemma_of


def contains_target(it: str, lemma: str, lemma_of: dict) -> bool:
    """Does the sentence actually use its target word, in any inflection?"""
    want = deaccent(lemma.lower())
    for tok in WORD_RE.findall(it.lower()):
        for cand in [tok, *declitic(tok), *truncations(tok)]:
            if deaccent(cand) == want:
                return True
            got = lemma_of.get(cand) or lemma_of.get(deaccent(cand)) or set()
            if any(deaccent(g.lower()) == want for g in got):
                return True
    return False


def lookup(tok: str, rank: dict):
    """Rank of a token: bare, then de-cliticised, then de-truncated."""
    for cand in [tok, *declitic(tok), *truncations(tok)]:
        r = rank.get(cand) or rank.get(deaccent(cand))
        if r is not None:
            return r
    return None


def proper_nouns(it: str) -> set:
    """Capitalised words mid-sentence: Milano, Italia, Marco.

    They have no deck rank and never will, so an unranked-means-violation rule
    throws out "Non sono mai stato a Milano" -- a sentence about the actual
    destination of the actual trip. Sentence-initial words are excluded, since
    every sentence starts capitalised.
    """
    toks = it.split()
    out = {re.sub(r"[^\w']", "", t).lower()
           for t in toks[1:] if t[:1].isupper()}
    # A sentence-initial capital is ambiguous -- every sentence starts with one.
    # But "Anna non è sicura" opens with a name, so include the first token when
    # it's capitalised AND unknown to the deck.
    if toks and toks[0][:1].isupper():
        first = re.sub(r"[^\w']", "", toks[0]).lower()
        if first and first not in _KNOWN:
            out.add(first)
    return out


def score(it: str, target_rank: int, rank: dict, exempt: set):
    """(max_rank_used, [offending words]). Unknown words count as unranked."""
    worst, bad = 0, []
    proper = proper_nouns(it)
    for tok in WORD_RE.findall(it.lower()):
        if not tok or len(tok) == 1 or tok in FUNCTION or tok in exempt or tok in proper:
            continue
        r = lookup(tok, rank)
        if r is None:
            bad.append(tok)          # not in the deck at all
            continue
        worst = max(worst, r)
        if r > target_rank + SLACK:
            bad.append(f"{tok}(#{r})")
    return worst, bad


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    # Own the schema here. merge.py DROPS and recreates content.db, which takes
    # the sentence tables with it -- they were created by sentences.py, which
    # doesn't re-run on a reload. So loading after any rebuild died on "no such
    # table: sentence_alt". (The previous line pointed at a _sentence_schema.sql
    # that never existed, so the whole schema step was a silent no-op.)
    conn.executescript(SCHEMA)
    conn.execute("DELETE FROM sentence_alt")
    conn.execute("DELETE FROM sentence")

    rank, lemma_of = build_ranks(conn)
    exempt = load_function_words()
    globals()['_KNOWN'] = set(rank) | exempt | FUNCTION
    keys = {r["lemma"]: (r["item_key"], r["rank"])
            for r in conn.execute("SELECT lemma, item_key, rank FROM word")}

    raw = json.loads(SRC.read_text())
    kept = rejected = 0
    reasons = []
    for s in raw:
        lemma, kind, it, en = s.get("lemma"), s.get("kind"), s.get("it"), s.get("en")
        if not (lemma and kind and it and en) or lemma not in keys:
            rejected += 1
            continue
        item_key, target_rank = keys[lemma]
        if not contains_target(it, lemma, lemma_of):
            # The sentence must actually use its target, in ANY inflection --
            # else it's drilling something else under this word's name.
            rejected += 1
            reasons.append((lemma, kind, it, ["target word absent"]))
            continue
        worst, bad = score(it, target_rank, rank, exempt)
        if bad:
            rejected += 1
            reasons.append((lemma, kind, it, bad))
            continue
        # Normalise focus tags: the generator emits both "plural agreement" and
        # "plural-agreement" for the same thing, which splits the stats and any
        # future per-focus scheduling.
        focus = (s.get("focus") or "").strip().lower().replace(" ", "-") or None
        cur = conn.execute(
            "INSERT OR IGNORE INTO sentence (item_key, kind, it, en, focus, max_rank) "
            "VALUES (?,?,?,?,?,?)",
            (item_key, kind, it, en, focus, worst))
        if cur.lastrowid:
            for a in (s.get("alts") or [])[:3]:
                conn.execute("INSERT INTO sentence_alt (sentence_id, text) VALUES (?,?)",
                             (cur.lastrowid, a))
        kept += 1
    conn.commit()

    tot = kept + rejected
    print(f"kept {kept}/{tot} ({100*kept/max(tot,1):.0f}%)  rejected {rejected}", file=sys.stderr)
    print(f"  slack: a sentence may reach {SLACK} ranks past its target", file=sys.stderr)
    print(f"  exempt: {len(exempt)} function words (from kaikki, not hand-listed)", file=sys.stderr)
    if reasons:
        print(f"\n=== rejected (first 15) ===", file=sys.stderr)
        for lemma, kind, it, bad in reasons[:15]:
            print(f"  {lemma:<10} [{kind:9}] {it[:44]:<46} {bad[:3]}", file=sys.stderr)

    n = conn.execute("SELECT COUNT(*) c FROM sentence").fetchone()["c"]
    na = conn.execute("SELECT COUNT(*) c FROM sentence_alt").fetchone()["c"]
    byk = dict(conn.execute("SELECT kind, COUNT(*) FROM sentence GROUP BY kind").fetchall())
    print(f"\nloaded {n} sentences ({byk}) + {na} alternates", file=sys.stderr)


if __name__ == "__main__":
    main()
