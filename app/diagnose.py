"""Deterministic error diagnosis for wrong sentence answers -- no LLM.

When a typed answer is wrong, the grader records ONE flat verdict and nothing
about WHY. This module diagnoses the error CLASS by lookup against content.db
morphology: was it the wrong auxiliary, a gender/number agreement slip, a tense
or person error, an object-pronoun (clitic) mistake, or a genuinely different
word? That class is the raw material for targeted remediation later.

Classes: auxiliary, agreement, tense, person, lexeme, clitic, other
(plus word_count at the sentence level when the word counts disagree).

THE KEY GOTCHA (found by testing the prototype against the real deck):
finite tense/person cells (which live in verb_form) MUST be checked BEFORE the
participle-agreement vowel-ending heuristic. `parli`/`parlo` share a stem and
differ only in the final vowel, so the agreement rule would grab them -- but
they are two finite indicative cells, i.e. a PERSON error, not participle
agreement. Participles (`andato`/`andata`) are NOT in verb_form (they live in
verb.participle), so they correctly fall through to the agreement rule. That
ordering is load-bearing; the mutation tests in test_diagnosis.py prove it.

Read-only on content.db. Never touches progress.db.

KNOWN LIMITATIONS (measured by the audit; all degrade gracefully -- a wrong or
coarse label, never a crash, and remediation only auto-acts on auxiliary +
agreement which are the solid classes):
  * ELISION (~6.8% of deck sentences): normalize() strips apostrophes, so an
    answer that elides differently from the target (`lo ho` vs `l'ho`) mismatches
    the token count and falls back to the non-actionable `word_count` rather than
    naming the clitic/elision. Honest fallback, not a wrong label.
  * LEXEME MINIMAL PAIRS (porto/porta, torto/torta): a wrong noun that differs
    only by its final vowel can be grabbed by the agreement/person rules instead
    of `lexeme`. The grader still marks it wrong; only the CLASS is coarse.
  * MOOD is never a class: a subjunctive-vs-indicative miss scatters into
    person/lexeme. Low frequency at this level.
  * BOTH-AUX verbs: the auxiliary rule fires even when both essere and avere are
    grammatical (transitivity-dependent); the detail is phrased factually so it
    never teaches a false "needs X" (see rule 1).
"""

from __future__ import annotations

import re
import sqlite3

import db
from grading import normalize

# ---------------------------------------------------------------------------
# Loaded once at import from content.db (as the validated prototype does).
# ---------------------------------------------------------------------------


def _load_forms(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    """form -> list of (lemma, mood, tense, person, num) for every finite cell."""
    idx: dict[str, list[tuple]] = {}
    for r in conn.execute(
        "SELECT lemma, mood, tense, person, num, form FROM verb_form"
    ):
        idx.setdefault(r["form"].lower(), []).append(
            (r["lemma"], r["mood"], r["tense"], r["person"], r["num"])
        )
    return idx


def _load_aux(conn: sqlite3.Connection, lemma: str) -> set[str]:
    """Present-indicative forms of an auxiliary -- the forms used to build
    compound tenses. Derived from the deck, not hardcoded, so a swap in the
    mutation test is meaningful."""
    return {
        r["form"].lower()
        for r in conn.execute(
            "SELECT form FROM verb_form "
            "WHERE lemma = ? AND mood = 'indicative' AND tense = 'present'",
            (lemma,),
        )
    }


# Participle / adjective agreement endings. The four gender-number vowels.
PART_ENDINGS = ("o", "a", "i", "e")


def _load_participles(conn: sqlite3.Connection) -> set[str]:
    """Every past participle AND its four gender/number variants.

    verb.participle stores the masculine singular (visto, andato, detto). We add
    vista/visti/viste etc. so a participle is recognised whichever agreement form
    appears. This set exists to fix a measured 19.5% misclassification: the most
    common participles (visto, detto, dato, capito) are HOMOGRAPHS of some
    obscure verb's finite cell (vistare, dettare, datare, capitare), so the
    finite tense/person rule grabbed a real gender-agreement slip and called it
    'person'. Knowing want is a participle routes it to agreement instead.
    """
    parts: set[str] = set()
    for r in conn.execute(
        "SELECT DISTINCT participle FROM verb "
        "WHERE participle IS NOT NULL AND participle != ''"
    ):
        p = r["participle"].lower()
        parts.add(p)
        if p and p[-1] in PART_ENDINGS:
            stem = p[:-1]
            parts.update(stem + e for e in PART_ENDINGS)
    return parts


_conn = db.connect_content()
try:
    FORMS: dict[str, list[tuple]] = _load_forms(_conn)
    ESSERE: set[str] = _load_aux(_conn, "essere")
    AVERE: set[str] = _load_aux(_conn, "avere")
    PARTICIPLES: set[str] = _load_participles(_conn)
except sqlite3.OperationalError:
    # A minimal content.db (a hand-built test fixture, say) can lack verb_form /
    # verb. Degrade rather than crash on import: lemma glossing (word_gloss) and
    # the lexeme class still work; the morphology-based classes (tense/person/
    # auxiliary/agreement) simply fall back to the coarse `other`/`lexeme`.
    FORMS, ESSERE, AVERE, PARTICIPLES = {}, set(), set(), set()

# Enclitic object/reflexive pronouns, longest first so stripping is greedy.
# Combined forms (glielo, melo, ...) precede the simple ones.
_CLITIC_COMBOS = [
    "glielo", "gliela", "glieli", "gliele", "gliene",
    "melo", "mela", "meli", "mele", "mene",
    "telo", "tela", "teli", "tele", "tene",
    "celo", "cela", "celi", "cele", "cene",
    "velo", "vela", "veli", "vele", "vene",
    "selo", "sela", "seli", "sele", "sene",
]
_CLITIC_SIMPLE = ["gli", "mi", "ti", "ci", "vi", "si", "lo", "la", "li", "le", "ne"]
_CLITICS = sorted(_CLITIC_COMBOS + _CLITIC_SIMPLE, key=len, reverse=True)
_CLITIC_SET = set(_CLITIC_COMBOS + _CLITIC_SIMPLE)


def _split_enclitic(tok: str) -> tuple[str, str] | None:
    """Split an infinitive+enclitic form: farlo -> ('far', 'lo').

    Conservative on purpose: we only recognise the attachment when the stem
    ends in 'r' (i.e. it is an infinitive with its final -e dropped: fare+lo ->
    farlo, vedere+lo -> vederlo, dire+lo -> dirlo). This is the strongly
    signalled case. It deliberately does NOT try to split gerund/imperative
    attachments (fallo, dammi -- which double a consonant) or a word that merely
    happens to end in a clitic string (mela = apple, stem 'me' does not end in
    'r', so it is left alone). Returns None when no confident split exists.
    """
    for c in _CLITICS:
        if tok.endswith(c) and len(tok) > len(c):
            stem = tok[: -len(c)]
            if len(stem) >= 2 and stem.endswith("r"):
                return stem, c
    return None


def diagnose_token(got: str, want: str, content_conn: sqlite3.Connection):
    """Classify a single wrong token. Returns (cls, detail) or None if got==want.

    Order matters -- see the module docstring's KEY GOTCHA.
    """
    g, w = got.lower(), want.lower()
    if g == w:
        return None

    # 1. AUXILIARY: both are auxiliary forms, but from different families. The
    #    detail is phrased factually ("where this sentence takes X"), NOT as a
    #    grammar verdict ("needs X") -- ~634 verbs take BOTH auxiliaries depending
    #    on transitivity (è salito / ha salito are both correct), and this per-
    #    token rule can't see the verb, so it must not teach that one is required.
    if (g in ESSERE | AVERE) and (w in ESSERE | AVERE):
        gf = "essere" if g in ESSERE else "avere"
        wf = "essere" if w in ESSERE else "avere"
        if gf != wf:
            return ("auxiliary", f"used {gf} ({g}) where this sentence takes {wf} ({w})")

    # 1b. PARTICIPLE AGREEMENT -- before the finite-cell rule, but ONLY when the
    #     target token is a known participle. Most common participles (visto,
    #     detto, dato, capito) are homographs of an obscure verb's finite cell,
    #     so rule 2 below would mislabel a real gender/number slip as 'person'
    #     (measured 19.5% of the deck's participles). Guarded by w-is-a-participle
    #     so parlo/parli (NOT participles) still fall through to the person rule.
    if (
        w in PARTICIPLES
        and len(g) == len(w)
        and g[:-1] == w[:-1]
        and g[-1] in PART_ENDINGS
        and w[-1] in PART_ENDINGS
    ):
        return ("agreement", f"{g} -> {w} (gender/number ending)")

    # 2. TENSE / PERSON -- BEFORE the general agreement heuristic. Both are finite
    #    cells (in verb_form) of the same lemma. parli/parlo share a stem and
    #    differ by a final vowel, so the agreement heuristic below would grab
    #    them; but they are two finite cells, a person error. Real participle
    #    pairs were already caught in 1b above.
    gcells = FORMS.get(g, [])
    wcells = FORMS.get(w, [])
    wl = {c[0] for c in wcells}
    same_lemma = [c for c in gcells if c[0] in wl]
    if same_lemma and wcells:
        gc = same_lemma[0]
        wc = next(c for c in wcells if c[0] == gc[0])
        if gc[2] != wc[2]:
            return ("tense", f"{g} is {gc[2]}, needs {wc[2]} ({w})")
        if gc[3] != wc[3] or gc[4] != wc[4]:
            return (
                "person",
                f"{g} is person {gc[3]}/{gc[4]}, needs {wc[3]}/{wc[4]} ({w})",
            )

    # 3. CLITIC (token level): infinitive+enclitic forms with the SAME infinitive
    #    stem but a DIFFERENT enclitic pronoun -- farlo/farne, dirlo/dirmi. We
    #    require the stems to match and the difference to be more than a final
    #    vowel (g[:-1] != w[:-1]); a pure final-vowel difference like farlo/farla
    #    is left to the agreement rule, since that is object-gender, not a
    #    pronoun swap. Conservative: fires only on a genuine pronoun change.
    gs, ws = _split_enclitic(g), _split_enclitic(w)
    if gs and ws and gs[0] == ws[0] and gs[1] != ws[1] and g[:-1] != w[:-1]:
        return ("clitic", f"same verb '{gs[0]}e', clitic {gs[1]} vs {ws[1]}")

    # 4. AGREEMENT: participle/adjective o/a/i/e ending (andato/andata). Anything
    #    reaching here that fits the ending pattern is agreement, not a finite
    #    verb error -- the finite cells were already handled in rule 2.
    if (
        len(g) == len(w)
        and g[:-1] == w[:-1]
        and g[-1] in PART_ENDINGS
        and w[-1] in PART_ENDINGS
    ):
        return ("agreement", f"{g} -> {w} (gender/number ending)")

    # 5. LEXEME: got is a real Italian word, just a different one (casa/cosa).
    if g in FORMS or content_conn.execute(
        "SELECT 1 FROM lexicon WHERE word = ?", (g,)
    ).fetchone():
        return ("lexeme", f"'{g}' is a real word, not '{w}'")

    # 6. OTHER: not in any table -- a non-word, or a relationship this
    #    deterministic module genuinely cannot name. Honest fallback.
    return ("other", f"{g} != {w} (unclassifiable by lookup)")


# ---------------------------------------------------------------------------
# Sentence level
# ---------------------------------------------------------------------------


def _expand_clitics(tokens: list[str]) -> list[str]:
    """Detach recognised enclitics so a reorder can be compared as a multiset:
    ['devo', 'farlo'] -> ['devo', 'fare', 'lo']."""
    out: list[str] = []
    for t in tokens:
        s = _split_enclitic(t)
        if s:
            out.extend([s[0] + "e", s[1]])
        else:
            out.append(t)
    return out


def _clitic_positions(seq: list[str]) -> set[int]:
    return {i for i, x in enumerate(seq) if x in _CLITIC_SET}


def diagnose_sentence(answer: str, target: str, content_conn: sqlite3.Connection):
    """Diagnose every differing token between answer and target.

    Returns a list of {token_pos, got, want, cls, detail}. Does NOT short-circuit
    -- a 3-error sentence yields 3 diagnoses. Special single-entry returns:
      * word_count  -- the answer and target have different word counts
      * clitic      -- a pure clitic reorder / attachment (positional alignment
                       would be meaningless, so it is reported as one finding)
    """
    at = normalize(answer).split()
    tt = normalize(target).split()

    if at == tt:
        return []

    # Clitic reorder / attachment: the same tokens (once enclitics are detached)
    # in a different order, where a clitic pronoun actually moved or attached.
    ge, we = _expand_clitics(at), _expand_clitics(tt)
    if sorted(ge) == sorted(we):
        clitic_present = any(x in _CLITIC_SET for x in ge)
        attachment = len(ge) != len(at) or len(we) != len(tt)
        moved = _clitic_positions(ge) != _clitic_positions(we)
        if clitic_present and (attachment or moved):
            return [
                {
                    "token_pos": None,
                    "got": " ".join(at),
                    "want": " ".join(tt),
                    "cls": "clitic",
                    "detail": f"clitic reorder/attachment: "
                    f"'{' '.join(at)}' vs '{' '.join(tt)}'",
                }
            ]

    if len(at) != len(tt):
        return [
            {
                "token_pos": None,
                "got": " ".join(at),
                "want": " ".join(tt),
                "cls": "word_count",
                "detail": f"{len(at)} words, expected {len(tt)}",
            }
        ]

    out = []
    for i, (g, w) in enumerate(zip(at, tt)):
        if g == w:
            continue
        d = diagnose_token(g, w, content_conn)
        if d is None:
            continue
        cls, detail = d
        out.append(
            {"token_pos": i, "got": g, "want": w, "cls": cls, "detail": detail}
        )
    return out


# ---------------------------------------------------------------------------
# Teaching: turn raw diagnoses into what to SHOW him when he's wrong.
# ---------------------------------------------------------------------------

_TEACH_LABEL = {
    "auxiliary": "Auxiliary", "agreement": "Agreement", "tense": "Tense",
    "person": "Person", "lexeme": "Word", "clitic": "Pronoun",
    "word_count": "Structure", "other": "Check",
}

# The transferable RULE per error class -- one clear sentence, so a miss teaches
# the pattern, not just this instance. Static and curated (correct Italian
# grammar), never generated. None where there's no general rule (a wrong word is
# vocabulary, not a rule). tense rules are keyed by the tense the answer NEEDED.
_TEACH_RULE = {
    "auxiliary": "Motion/change verbs (andare, nascere, restare…) take essere; "
                 "most others take avere.",
    "agreement": "With essere, the participle agrees with the subject: -o/-a/-i/-e.",
    "person":    "Match the ending to the subject: io, tu, lui/lei, noi, voi, loro.",
    "clitic":    "Pronouns go before a conjugated verb (lo vedo), attach to an "
                 "infinitive (vederlo).",
}
_TENSE_RULE = {
    "present":   "Presente: now, or in general.",
    "perfect":   "Passato prossimo: a completed past action.",
    "imperfect": "Imperfetto: ongoing or habitual past — what was happening.",
    "future":    "Futuro: what will happen.",
}


def _teach_rule(d: dict) -> str | None:
    cls = d.get("cls")
    if cls == "tense":
        # detail reads "<got> is <tenseA>, needs <tenseB> (<want>)": key on tenseB.
        for key, rule in _TENSE_RULE.items():
            if f"needs {key}" in (d.get("detail") or ""):
                return rule
        return None
    return _TEACH_RULE.get(cls)


def _first_sense(gloss: str) -> str:
    """Just the first sense -- 'thing, matter' -> 'thing'. Keeps the line tight."""
    return re.split(r"[;,]", gloss)[0].strip()


def word_gloss(content_conn: sqlite3.Connection, word: str) -> str | None:
    """The English meaning of a typed Italian word, for 'X actually means Y'.

    Tries the lemma table first (cosa -> 'thing'), then resolves a conjugated verb
    form to its lemma and glosses that (vado -> andare -> 'to go'). First sense
    only, so it stays tight. None when the word carries no gloss we can name.
    """
    if not word:
        return None
    w = word.strip().lower()
    row = content_conn.execute("SELECT gloss FROM word WHERE lemma=?", (w,)).fetchone()
    if row and row[0]:
        return _first_sense(row[0])
    cells = FORMS.get(w)
    if cells:
        r2 = content_conn.execute("SELECT gloss FROM word WHERE lemma=?",
                                  (cells[0][0],)).fetchone()
        if r2 and r2[0]:
            return _first_sense(r2[0])
    return None


def _teach_text(d: dict) -> str:
    """The specific correction for one error, TIGHT -- an arrow, not a sentence.
    The transferable rule (_teach_rule) carries the 'why', so this never repeats
    it. Grounded in the diagnosis; no invented grammar."""
    cls = d.get("cls")
    got, want = d.get("got"), d.get("want")
    if cls == "auxiliary":
        gf = "essere" if got in ESSERE else "avere"
        wf = "essere" if want in ESSERE else "avere"
        return f"{gf} ({got}) → {wf} ({want})"
    if cls == "tense":
        m = re.search(r"is (\w+), needs (\w+)", d.get("detail") or "")
        return f"{m.group(1)} → {m.group(2)} ({want})" if m else f"{got} → {want}"
    if cls == "person":
        return f"{got} → {want}"
    if cls == "agreement":
        return f"{want}, not {got}"
    if cls == "lexeme":
        gg, wg = d.get("got_gloss"), d.get("want_gloss")
        if gg and wg:
            return f"“{got}” means {gg} — you want “{want}” ({wg})"
        if gg:
            return f"“{got}” means {gg} — you want “{want}”"
        return f"“{got}” means something else — it’s “{want}”"
    if cls == "clitic":
        return f"word order — “{want}”"
    if cls == "word_count":
        return "a word is missing or extra"
    return f"“{got}” → “{want}”"


def teach_lines(diagnoses: list[dict], content_conn: sqlite3.Connection | None = None) -> list[dict]:
    """[{class, label, text, rule}] for the graded screen -- one teaching line
    per error: the specific correction (text) AND the transferable rule (rule),
    so a wrong answer teaches the pattern, not just this instance. rule is None
    where there's no general rule to give (e.g. a wrong word is vocabulary).

    When content_conn is given, a wrong-WORD (lexeme) error is enriched with what
    the typed word actually MEANS -- 'cosa means thing, you want casa (house)' --
    so a wrong verb/word teaches the vocabulary, not just flags it."""
    out = []
    for d in diagnoses:
        if d.get("cls") == "lexeme" and content_conn is not None:
            d = {**d,
                 "got_gloss": word_gloss(content_conn, d.get("got") or ""),
                 "want_gloss": word_gloss(content_conn, d.get("want") or "")}
        out.append({"class": d.get("cls", "other"),
                    "label": _TEACH_LABEL.get(d.get("cls"), "Check"),
                    "text": _teach_text(d),
                    "rule": _teach_rule(d)})
    return out
