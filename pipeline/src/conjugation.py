"""Extract Italian conjugation + auxiliary from kaikki into content.db.

This replaces the plan's Stage 3 entirely. The plan said auxiliary selection was
"the novel part -- unserved by every option", based on real evidence: mlconjug3
emits compound tenses as bare participles with no auxiliary at all, verbecc
picks from a hardcoded 15-verb list against a 7,839-verb database (so it emits
"ho tornato" and "ho piaciuto"), and the best Anki conjugation deck excludes
compound tenses outright.

All true. All beside the point: Wiktionary tags the auxiliary for 12,870 verbs,
including all 815 transitivity-dependent ones ("ho passato l'esame" vs "sono
passato di la`"), and it was inside the kaikki dump we already download for
glosses. So this is extraction, not construction -- and verbecc drops out of the
project along with its GPL-2.0 data and its 200MB of pinned scikit-learn.

TWO PARSING GOTCHAS, both load-bearing:

1. Mood/tense tagging is INCONSISTENT.
       vado  -> ['indicative', 'present']   mood + tense
       andro`-> ['future']                  tense only, mood implied
       andrei-> ['conditional']             mood only, tense implied
   Filtering on `'indicative' in tags` silently loses all 48,865 future forms.

2. Auxiliary forms carry stress marks -- `essere` / `avere` -- which are
   pronunciation aids, not spelling. They must be stripped or every compound
   tense comes out misspelled.
"""

import json
import os
import pickle
import sqlite3
import sys
import unicodedata
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = Path(os.environ.get("ITAL_DB") or BASE.parent / "data" / "content.db")
PKL = BASE / "build" / "kaikki.pkl"
AUX_JSON = BASE / "build" / "aux_wiktionary.json"

# Forms Wiktionary itself marks as not-current-standard-Italian. `vo` is a real
# first-person of `andare` -- tagged literary+regional. Drilling it would be
# teaching him to sound like a 19th-century novel.
#
# These tags DEMOTE a form, they do not delete it -- see the fallback in main().
# The rule only makes sense as "prefer the standard sibling": `vo` loses to
# `vado`. When there is no sibling, dropping the form doesn't remove an archaism
# from the deck, it removes the CELL from the deck, and a hole is worse than a
# dated form because nothing ever complains about it.
EXCLUDE_TAGS = {"archaic", "literary", "obsolete", "regional", "rare", "dated", "poetic"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS verb (
    lemma       TEXT PRIMARY KEY,
    conj_class  TEXT,              -- are | ere | ire
    participle  TEXT,              -- past participle
    aux         TEXT,              -- essere | avere | both
    aux_json    TEXT,              -- {"essere":["intransitive"],"avere":["transitive"]}
    irregular   INTEGER NOT NULL DEFAULT 0,
    rank        INTEGER,           -- frequency rank from the word table, if present
    -- Set by compose.py: no single auxiliary is derivable (true modals), so a
    -- mechanical card would have to pick one and teach a falsehood.
    needs_context INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS verb_form (
    lemma   TEXT NOT NULL,
    mood    TEXT NOT NULL,         -- indicative | subjunctive | conditional | imperative
    tense   TEXT NOT NULL,         -- present | imperfect | future | historic
    person  INTEGER NOT NULL,      -- 1 | 2 | 3
    num     TEXT NOT NULL,         -- singular | plural
    form    TEXT NOT NULL,
    UNIQUE(lemma, mood, tense, person, num)
);
CREATE INDEX IF NOT EXISTS idx_vf ON verb_form(lemma, mood, tense);
"""

PERSON = {"first-person": 1, "second-person": 2, "third-person": 3}

# ---------------------------------------------------------------------------
# PRONOMINAL VERBS. kaikki lists the forms of the BARE stem, so `accorgersi`
# comes back as accorgo/accorgi/accorge -- and `accorgere` DOES NOT EXIST as a
# standalone verb (0 hits in our own 588k lexicon). Shipping that drills a
# non-word as the answer.
#
# The clitic is part of the verb, and it INFLECTS with the person:
#   -si   reflexive    accorgersi -> mi accorgo, ti accorgi, si accorge...
#   -sene ne-compound  andarsene  -> me ne vado, te ne vai, se ne va...
#   -ci   ci-compound  metterci   -> ci metto, ci metti, ci mette   (invariant)
#
# This is the same bug that was caught for `esserci` and fixed for `esserci`
# ALONE. Nine sibling verbs stayed broken. Generalise it.
REFLEXIVE = {1: {"singular": "mi", "plural": "ci"},
             2: {"singular": "ti", "plural": "vi"},
             3: {"singular": "si", "plural": "si"}}
NE_COMPOUND = {1: {"singular": "me ne", "plural": "ce ne"},
               2: {"singular": "te ne", "plural": "ve ne"},
               3: {"singular": "se ne", "plural": "se ne"}}

PRONOMINAL_SUFFIX = ("arsene", "ersene", "irsene", "arsi", "ersi", "irsi",
                     "arci", "erci", "irci", "arla", "erla", "irla",
                     "arlo", "erlo", "irlo", "arne", "erne", "irne")


def pronominal_kind(lemma: str):
    """('reflexive'|'ne'|'ci'|None, bare_infinitive)."""
    for suf, kind in (("sene", "ne"), ("si", "reflexive"), ("ci", "ci"),
                      ("la", "fixed"), ("lo", "fixed"), ("ne", "fixed")):
        if lemma.endswith(suf) and len(lemma) > len(suf) + 2:
            bare = lemma[: -len(suf)]
            # andarsene -> andar -> andare; accorgersi -> accorger -> accorgere
            if bare.endswith("r"):
                return kind, bare + "e"
            if kind in ("reflexive", "ne"):
                return kind, bare + "e" if not bare.endswith("e") else bare
    return None, lemma


_CLITIC_WORDS = {"mi", "ti", "si", "ci", "vi", "ne", "me", "te", "ce", "ve", "c'", "s'"}
_ENCLITIC = ("mi", "ti", "si", "ci", "vi", "ne", "lo", "la", "li", "le",
             "sene", "mene", "tene", "cene", "vene")


def already_cliticised(form: str, lemma: str) -> bool:
    """Does the form already carry its clitic?

    kaikki is INCONSISTENT about this and the difference is invisible until you
    look: `esserci` comes back as "c'è"/"ci sono" (clitic present) while
    `accorgersi` comes back as "accorgo" (bare), and imperatives arrive with the
    clitic welded on the end ("divertiamoci"). Prefixing blindly produced
    "ci ci sono" and "ci divertiamoci".
    """
    first = form.split()[0].lower() if form.split() else ""
    if first in _CLITIC_WORDS or form.lower().startswith(("c'", "s'", "l'")):
        return True
    # Enclitic: divertiamoci, andiamocene, siediti.
    bare = form.split()[-1].lower()
    stem = lemma[:3].lower()
    if bare.startswith(stem):
        for e in sorted(_ENCLITIC, key=len, reverse=True):
            if bare.endswith(e) and len(bare) > len(e) + 3:
                return True
    return False


def strip_participle_clitic(f: str, lemma: str) -> str:
    """Unweld a clitic from a participle: esserci's `statoci` -> `stato`.

    ONLY for pronominal lemmas. Running this on every participle is a
    catastrophe hiding in plain sight, because kaikki supplies the AGREEING
    forms too, and a participle agreeing in the masculine/feminine plural ends
    in exactly the letters a clitic does:

        uccisi  -> "si"? -> ucci       uccidere is not pronominal
        girati  -> "ti"? -> gira       girare is not pronominal
        prese   -> "se"? -> pr         prendere is not pronominal

    I shipped exactly that. Note it's the PLURALS that collide -- the masculine
    singular (`ucciso`, `girato`) ends in -o and is never at risk, so a test
    built only from -o forms passes with this whole guard deleted. It's the
    forms list that's dangerous, not the participle we end up storing.

    The lemma is the only reliable signal that a clitic should be there at all.
    """
    kind, _ = pronominal_kind(lemma)
    if not kind:
        return f
    for cl in ("sene", "mene", "tene", "cene", "vene",
               "ci", "si", "mi", "ti", "vi", "ne", "la", "lo", "le", "li"):
        if f.endswith(cl) and len(f) > len(cl) + 3:
            return f[: -len(cl)]
    return f


def cliticise(form: str, kind: str, person: int, num: str, lemma: str,
              check: bool = True) -> str:
    """Put the clitic back on a bare form.

    `check` guards against doubling forms kaikki already cliticised. Pass
    check=False when the caller BUILT the form and knows it's bare -- compose.py
    does, and the detection misfires there: `accorti` and `andati` are
    participles ending in -ti, which the enclitic test reads as the clitic `ti`,
    so "ci siamo accorti" came out as "siamo accorti".
    """
    if check and already_cliticised(form, lemma):
        return form
    if kind == "reflexive":
        cl = REFLEXIVE[person][num]
    elif kind == "ne":
        cl = NE_COMPOUND[person][num]
    elif kind == "ci":
        cl = "ci"                      # invariant: ci metto, ci metti, ci mette
    else:
        return form
    # ci + è -> c'è ; mi/ti/si don't elide before a verb.
    if cl == "ci" and form[:1] in "eè":
        return f"c'{form}"
    return f"{cl} {form}"


def strip_stress(s: str) -> str:
    """`essere` -> essere. Wiktionary marks stress; Italian orthography doesn't."""
    return unicodedata.normalize(
        "NFC",
        "".join(c for c in unicodedata.normalize("NFD", s)
                if unicodedata.category(c) != "Mn"),
    )


def mood_tense(tags: set) -> list[tuple[str, str]]:
    """Normalise kaikki's inconsistent mood/tense tagging. Returns ALL cells.

    Returns a LIST, not one answer, because a single form legitimately fills
    more than one cell. `andiamo` is tagged {indicative, subjunctive, present,
    first-person, plural} -- in Italian the 1st-person-plural present indicative
    and present subjunctive are the same word, so Wiktionary merges them.
    An if/elif chain picking the first match files `andiamo` as subjunctive and
    silently deletes the "we" form from the present indicative of EVERY verb in
    the language: andiamo, parliamo, siamo, abbiamo, facciamo.

    Also encodes the tagging inconsistency: `future` carries no mood tag and
    `conditional` carries no tense tag, so neither can be found by looking for
    the other half of the pair.
    """
    if tags & {"participle", "gerund", "infinitive"}:
        return []
    out = []
    if "conditional" in tags:
        out.append(("conditional", "present"))
    if "subjunctive" in tags:
        out.append(("subjunctive", "imperfect" if "imperfect" in tags else "present"))
    if "imperative" in tags:
        out.append(("imperative", "present"))
    if "future" in tags:
        out.append(("indicative", "future"))       # no mood tag on these
    if "historic" in tags:
        out.append(("indicative", "historic"))     # passato remoto
    if "indicative" in tags:
        if "imperfect" in tags:
            out.append(("indicative", "imperfect"))
        elif "present" in tags:
            out.append(("indicative", "present"))
    elif not (tags & {"subjunctive", "conditional", "imperative", "future", "historic"}):
        # Bare tense with no mood tag: mood is implied indicative. Same shape as
        # the `future` gotcha. `fai` is tagged {present, second-person,
        # singular} with no `indicative`, so requiring the mood tag drops the
        # 2nd-person singular present of fare/dare/stare/andare -- the exact
        # forms you use most in speech.
        if "imperfect" in tags:
            out.append(("indicative", "imperfect"))
        elif "present" in tags:
            out.append(("indicative", "present"))
    return out


# Regular paradigms, used only to DECIDE IRREGULARITY -- never to generate a
# form we ship. Knowing which verbs are irregular is what lets the drill skip
# the other ~2000: once you know -are presente you know every regular -are verb,
# and drilling them individually is exactly the wasted review we're escaping.
REGULAR = {
    "are": {("indicative", "present"): ["o", "i", "a", "iamo", "ate", "ano"],
            ("indicative", "imperfect"): ["avo", "avi", "ava", "avamo", "avate", "avano"]},
    "ere": {("indicative", "present"): ["o", "i", "e", "iamo", "ete", "ono"],
            ("indicative", "imperfect"): ["evo", "evi", "eva", "evamo", "evate", "evano"]},
    "ire": {("indicative", "present"): ["o", "i", "e", "iamo", "ite", "ono"],
            ("indicative", "imperfect"): ["ivo", "ivi", "iva", "ivamo", "ivate", "ivano"]},
}
SLOTS = [(1, "singular"), (2, "singular"), (3, "singular"),
         (1, "plural"), (2, "plural"), (3, "plural")]


def conj_class(lemma: str) -> str | None:
    for c in ("are", "ere", "ire"):
        if lemma.endswith(c):
            return c
    return None


def is_irregular(lemma: str, paradigm: dict) -> bool:
    cls = conj_class(lemma)
    if not cls:
        return True
    stem = lemma[:-3]
    for key, endings in REGULAR[cls].items():
        for (p, n), end in zip(SLOTS, endings):
            got = paradigm.get((*key, p, n))
            if got and got != stem + end:
                return True
    return False


def build_paradigm(lemma: str, forms, freq: dict):
    """(paradigm, participles, stats) for one lemma's kaikki forms.

    Factored out of main() so the repair path derives cells with exactly this
    logic rather than a second copy of it that drifts. Returns the BARE forms:
    cliticisation and participle de-inflection stay in main().
    """
    paradigm, demoted, participles = {}, {}, []
    stats = {"skipped": 0, "lastresort": 0}
    for f, tags in forms:
        ts = set(tags)
        excluded = bool(ts & EXCLUDE_TAGS)
        if "participle" in ts and "past" in ts:
            if excluded:
                stats["skipped"] += 1
                continue
            if "masculine" in ts or not (ts & {"feminine", "plural"}):
                participles.append(strip_participle_clitic(f, lemma))
            continue
        cells = mood_tense(ts)
        if not cells:
            continue
        # ALL the persons, for the same reason mood_tense returns ALL the cells,
        # and this half of the bug outlived the fix to the other half.
        #
        # Italian's subjunctive is syncretic in the singular -- che io faccia,
        # che tu faccia, che lui faccia -- and Wiktionary says so in one entry:
        #   faccia   [first-person, second-person, third-person, singular,
        #             subjunctive, present]
        # `next(t for t in ts if t in PERSON)` took ONE of those three. The
        # other two cells were then never filled and the drill simply never
        # asked them. 16,417 entries carry more than one person tag.
        #
        # Worse, `ts` is a SET of STRINGS, and Python randomises string hashes
        # per process, so WHICH person won was decided by the interpreter's hash
        # seed: PYTHONHASHSEED=0 files `abbandoni` under io, seed=1 under tu.
        # The holes therefore MOVED between rebuilds, which is why pinning one
        # cell in a test could pass on one run and fail on the next for no
        # visible reason.
        persons = sorted(PERSON[t] for t in ts if t in PERSON)
        # No form in Italian is both singular and plural; when Wiktionary tags
        # both it is garble ("second-person plural and form second-person
        # singular ... of sapere"), and the plural reading is the real one.
        n = "plural" if "plural" in ts else "singular" if "singular" in ts else None
        if not persons or not n:
            continue
        # An excluded form is a LAST RESORT, not a deletion. Wiktionary mistags
        # current standard Italian often enough that a blanket drop punches
        # holes in the present tense: `cerco` -- the 1sg of rank-67 cercare, a
        # word Nick says daily -- is the ONLY candidate for its cell and arrives
        # tagged {Tuscany, obsolete}. Dropping it left cercare with no `cerco`
        # in any mood, so typing the right answer scored WRONG_WORD and reset
        # the card. Same for parere's `pare` ("mi pare"), bisognare's `bisogna`.
        target = demoted if excluded else paradigm
        if excluded:
            stats["skipped"] += 1
        for mt in cells:
            for p in persons:
                # Two things arbitrate a contested cell, in this order.
                #
                # SPECIFICITY first. An entry naming one person claims THIS
                # cell; an entry naming three makes a blanket claim on all of
                # them, and Wiktionary mistags those: `sorprenda` (really the
                # subjunctive) is tagged indicative-present-1st/2nd/3rd, and
                # `desti` blanket-claims destare's imperfect subjunctive. Both
                # are commoner in the corpus than the correct `sorprendo` and
                # `destassi`, so frequency alone hands the cell to the wrong
                # word -- a regression this fix would otherwise have INTRODUCED
                # by letting blanket claims reach two more cells each.
                #
                # FREQUENCY second, between equally specific claims: fare's
                # 1st-person-plural present offers `facciamo` (standard),
                # `faciamo` and `famo`, all bare-tagged, and Wiktionary does not
                # mark the losers. Taking whichever arrived first taught
                # `faciamo` -- a misspelling. The corpus knows which one
                # Italians actually say.
                key = (*mt, p, n)
                rank_f = (-len(persons), freq.get(f, 0))
                prev = target.get(key)
                if prev is None or rank_f > prev[1]:
                    target[key] = (f, rank_f)

    # Fill ONLY the cells that would otherwise be empty. A standard sibling
    # always wins (vado beats vo); an excluded form is used when the choice is
    # between it and nothing.
    for key, val in demoted.items():
        if key not in paradigm:
            paradigm[key] = val
            stats["lastresort"] += 1
    return {k: v[0] for k, v in paradigm.items()}, participles, stats


def load_freq() -> dict:
    """Corpus counts, used to arbitrate between competing forms for one cell."""
    out = {}
    p = BASE / "raw" / "it_50k.txt"
    for line in p.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isalpha():
            out[parts[0].lower()] = int(parts[1])
    return out


def main():
    ix = pickle.loads(PKL.read_bytes())
    vf, lemma_words = ix["verb_forms"], ix["lemma_words"]
    aux_map = json.loads(AUX_JSON.read_text()) if AUX_JSON.exists() else {}
    freq = load_freq()

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("DELETE FROM verb")
    conn.execute("DELETE FROM verb_form")

    # Deliberately NOT filtered on pos='verb'. The word table's POS comes from
    # whichever kaikki reading had the most senses, and it is sometimes wrong:
    # `piacere` sits at rank 56 tagged `noun`. The deck review even caught it
    # ("Verb dominates; noun reading mislabelled") but apply_review only rewrites
    # glosses, so the bad POS survived and silently excluded piacere -- one of
    # the flagship essere verbs -- from every conjugation drill.
    #
    # Filtering here is unnecessary anyway: this loop only ever sees lemmas that
    # kaikki has VERB FORMS for, so a genuine noun can't sneak in.
    ranks = {r["lemma"]: r["rank"] for r in conn.execute("SELECT lemma, rank FROM word")}

    n_verb = n_form = n_irr = 0
    skipped_tagged = n_lastresort = 0
    for lemma, forms in vf.items():
        if lemma not in lemma_words:
            continue
        paradigm, participles, stats = build_paradigm(lemma, forms, freq)
        skipped_tagged += stats["skipped"]
        n_lastresort += stats["lastresort"]

        # Put the clitic back. kaikki lists the BARE stem's forms, so
        # `accorgersi` arrives as accorgo/accorgi/accorge -- and `accorgere`
        # does not exist as a standalone verb (0 hits in our own lexicon). This
        # was caught for `esserci` and fixed for `esserci` alone; nine siblings
        # shipped 231 cells of non-words.
        kind, _bare = pronominal_kind(lemma)
        if kind and kind != "fixed":
            paradigm = {k: cliticise(v, kind, k[2], k[3], lemma)
                        for k, v in paradigm.items()}

        # A plural participle under a singular auxiliary: "ho uccisi", "ho
        # girati". kaikki tagged uccisi/girati/riguardati as bare past
        # participles with no number, so the masculine-singular filter above let
        # them through -- and because the SAME wrong form is used for all six
        # persons, a singular-vs-plural consistency check reads it as correct.
        # Consistently wrong looks exactly like right.
        #
        # Every Italian past participle is -o in the masculine singular, so an
        # -i/-e/-a form is an inflection: prefer a sibling that ends -o.
        if participles:
            sing = [p for p in participles if p.endswith("o")]
            if sing:
                participles = sing + [p for p in participles if not p.endswith("o")]
            elif participles[0][-1] in "iea":
                # No -o sibling at all: de-inflect the one we have.
                participles = [participles[0][:-1] + "o"] + participles

        if not paradigm:
            continue

        raw_aux = aux_map.get(lemma) or {}
        clean_aux = {strip_stress(k).lower(): v for k, v in raw_aux.items()
                     if strip_stress(k).lower() in ("essere", "avere")}
        aux = ("both" if len(clean_aux) > 1
               else next(iter(clean_aux), None))

        irr = is_irregular(lemma, paradigm)
        n_irr += irr
        conn.execute(
            "INSERT OR REPLACE INTO verb (lemma, conj_class, participle, aux, aux_json, "
            "irregular, rank) VALUES (?,?,?,?,?,?,?)",
            (lemma, conj_class(lemma), participles[0] if participles else None,
             aux, json.dumps(clean_aux, ensure_ascii=False) if clean_aux else None,
             int(irr), ranks.get(lemma)),
        )
        n_verb += 1
        for (mood, tense, p, n), form in paradigm.items():
            conn.execute(
                "INSERT OR IGNORE INTO verb_form (lemma, mood, tense, person, num, form) "
                "VALUES (?,?,?,?,?,?)", (lemma, mood, tense, p, n, form))
            n_form += 1

    conn.commit()
    print(f"verbs {n_verb}  forms {n_form}  irregular {n_irr}", file=sys.stderr)
    print(f"skipped {skipped_tagged} archaic/literary/regional forms", file=sys.stderr)
    print(f"  of which {n_lastresort} kept as the ONLY candidate for their cell "
          f"(cerco, pare, bisogna: a hole is worse than a dated tag)", file=sys.stderr)

    print("\n=== paradigm check: andare, presente ===", file=sys.stderr)
    for r in conn.execute(
        "SELECT person, num, form FROM verb_form WHERE lemma='andare' "
        "AND mood='indicative' AND tense='present' ORDER BY num DESC, person"):
        print(f"  {r['person']}{r['num'][0]}  {r['form']}", file=sys.stderr)

    print("\n=== auxiliary (every one of these verbecc gets WRONG) ===", file=sys.stderr)
    for w in ["parlare", "andare", "tornare", "piacere", "passare", "vivere", "essere"]:
        r = conn.execute("SELECT aux, aux_json, participle FROM verb WHERE lemma=?", (w,)).fetchone()
        print(f"  {w:10} aux={str(r['aux']):6} pp={str(r['participle']):10} {r['aux_json'] or ''}"
              if r else f"  {w:10} ABSENT", file=sys.stderr)

    # A paradigm with a hole in it is worse than a missing verb: the drill just
    # never asks that cell, and nothing complains. This is how `andiamo` went
    # missing from every verb in the language and still looked fine.
    print("\n=== paradigm completeness (6/6 cells) for in-deck verbs ===", file=sys.stderr)
    holes = []
    for mood, tense in [("indicative", "present"), ("indicative", "imperfect"),
                        ("indicative", "future"), ("conditional", "present")]:
        row = conn.execute(
            "SELECT COUNT(*) c FROM (SELECT v.lemma FROM verb v "
            " JOIN verb_form f ON f.lemma=v.lemma AND f.mood=? AND f.tense=? "
            " WHERE v.rank IS NOT NULL GROUP BY v.lemma HAVING COUNT(*)=6)",
            (mood, tense)).fetchone()
        tot_v = conn.execute(
            "SELECT COUNT(DISTINCT v.lemma) c FROM verb v JOIN verb_form f "
            " ON f.lemma=v.lemma AND f.mood=? AND f.tense=? WHERE v.rank IS NOT NULL",
            (mood, tense)).fetchone()["c"]
        pct = 100 * row["c"] / tot_v if tot_v else 0
        flag = "" if pct > 95 else "   <-- HOLES"
        print(f"  {mood:12} {tense:10} complete {row['c']}/{tot_v} ({pct:.0f}%){flag}", file=sys.stderr)
        if pct <= 95:
            holes.append((mood, tense))

    print("\n=== irregularity (drill these; skip the regular ~2000) ===", file=sys.stderr)
    n = conn.execute("SELECT COUNT(*) c FROM verb WHERE irregular=1 AND rank IS NOT NULL").fetchone()["c"]
    tot = conn.execute("SELECT COUNT(*) c FROM verb WHERE rank IS NOT NULL").fetchone()["c"]
    print(f"  in-deck verbs: {tot}, of which irregular: {n}", file=sys.stderr)
    for r in conn.execute("SELECT lemma, irregular FROM verb WHERE rank IS NOT NULL "
                          "ORDER BY rank LIMIT 14"):
        print(f"  {r['lemma']:12} {'IRREGULAR' if r['irregular'] else 'regular'}", file=sys.stderr)


if __name__ == "__main__":
    main()
