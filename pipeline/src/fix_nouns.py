"""Repair the noun data: gender, plural, and the POS a noun got filed under.

Every defect here traces to ONE root cause in kaikki_index.py, and it is not
the etymology bug (that one is fixed; `build/kaikki.pkl` already has temi,
pianeti, barbe). It is this:

    gender  <- first sense tagged masculine/feminine, first etymology
    plural  <- first form tagged `plural`, first etymology

Two independent "take the first match" scans over two unrelated lists, and
NEITHER reads the gender tag that kaikki puts ON the plural form itself. So:

  * `collega` has senses tagged BOTH masculine and feminine (it's common
    gender: il collega / la collega) and forms colleghi(m) + colleghe(f). Scan
    one takes `feminine`, scan two takes `colleghi`. The row that comes out --
    feminine with a masculine plural -- is a word that does not exist.
  * `osso` is masculine but its plural `ossa` is tagged feminine. The form
    survives, the tag is thrown away, and the card teaches "gli ossa rotti".
  * `dito` lists diti(m) before dita(f-collective). First-wins takes `diti`
    while the gloss says "finger (on a hand)", which is `le dita`.

So this is NOT a rebuild-from-the-fresh-index job. The fresh index reproduces
dito->diti exactly, and it actively REGRESSES `riso`: kaikki's first etymology
is "laughter" (risa), the deck teaches "rice" (risi), and the old clobbering
bug was keeping the LAST etymology, which happened to be right. A naive rebuild
would trade a lucky right answer for a principled wrong one.

The rules below are therefore all sense-aware, and the gate that makes them
safe is verify_gender.py's own logic: THE GENDER IS THE ARBITER OF WHICH SENSE
THE INDEX IS TALKING ABOUT. Where the index's gender disagrees with the deck's
gender, the index is describing a different word and none of its data may be
copied (`metro` = la metro the subway, not il metro the unit; `radio` = la
radio, not il radio the element). That single condition is what protects
verify_gender's 60 decisions without this script needing to know what they were.

Decisions are written to `noun_adjudicated` and replayed by
apply_adjudications.py, because a fix that a rebuild reverts is not a fix.

Usage:  fix_nouns.py [DB_PATH] [--apply|--dry-run]
        ITALIANO_DB=/path/to.db fix_nouns.py
"""

import argparse
import json
import os
import pickle
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
DEFAULT_DB = BASE.parent / "data" / "content.db"
PKL = BASE / "build" / "kaikki.pkl"

# Rendered verbatim by drill.html as `pos · {gender}` and `Gender: {gender}`.
#
# A separate column would be tidier, but main.py is the only thing that reaches
# the card and it passes `gender` straight through -- so a new column would be
# invisible, and invisible is how every other bug in this data survived. The
# string IS the teaching surface.
COMMON = "masculine or feminine"          # il/la collega
M_TO_F = "masculine (plural is feminine)"  # l'osso -> le ossa

# --- Judgment calls. Each one is a choice between two REAL Italian plurals,
# --- resolved against the sense in the gloss. No rule can do this; that is
# --- exactly why verify_gender.py asked instead of deriving.
ADJUDICATED_PLURALS = {
    # lemma:      (plural,    gender,  why)
    "dito":       ("dita",    M_TO_F,  "gloss is 'finger (on a hand)' = le dita (f). "
                                       "`i diti` is only fingers counted separately."),
    "miglio":     ("miglia",  M_TO_F,  "gloss is 'mile' = le miglia (f). `i migli` is "
                                       "the plural of miglio = millet (etymology 2)."),
    "braccio":    ("braccia", M_TO_F,  "kaikki lists NO plural for etymology 1, so the "
                                       "row had none. Body arms = le braccia (f); "
                                       "`i bracci` is arms of a chair/river/crane."),
    "bacio":      ("baci",    None,    "`bacii` is the plural of bacio = shade "
                                       "(etymology 2). The gloss is 'kiss' = i baci."),
}

# Filed under the wrong POS by merge.py, verified one by one against the gloss.
# merge.py picks the POS with the most glosses and ties are broken by whatever
# order Wiktionary happened to use, so `madre` (1 adj gloss, 1 noun gloss) is an
# adjective. gender/plural are then read off the WINNING entry -- and adjective
# entries mostly carry no gender tag -- which is why these show no gender.
# It also puts them outside verify_gender.py, which only looks at pos='noun'.
REFILE_AS_NOUN = {
    "madre": "gloss 'mother' is the noun; the adj is 'casa madre' (parent company)",
    "volto": "gloss 'face (of a person)'; the adj is the participle of volgere",
    "tipo": "gloss 'type, kind; guy'; the adv is 'tipo...' = 'like...'",
    "minuto": "gloss 'minute (unit of time)'; the adj is 'tiny, minute'",
    "occhio": "gloss 'eye'; the intj is 'occhio!' = 'watch out!'",
    "medico": "gloss 'doctor, physician'; the adj is 'medical'",
    "aereo": "gloss 'airplane, plane'; the adj is 'aerial'",
    "silenzio": "gloss 'silence, quiet'; the intj is 'silenzio!'",
    "esercito": "gloss 'army'",
    "torto": "gloss 'fault, wrong (avere torto)'; the adj is the participle of torcere",
    "dubbio": "gloss 'doubt'; the adj is 'doubtful'",
    "tenente": "gloss 'lieutenant (military rank)'",
    "inferno": "gloss 'hell'",
    "peso": "gloss 'weight'; the adj is a participle of pesare",
    "insegnante": "gloss 'teacher'",
    "prigioniero": "gloss says '(noun)' outright: 'prisoner, captive (noun)'",
    "debito": "gloss 'debt'; the adj is 'due, owed'",
    "parco": "gloss 'park (public green space)'; the adj is 'frugal, sparing'",
    "sito": "gloss 'site, website'; the adj is 'situated'",
    "gelato": "gloss 'ice cream'; the adj is 'frozen'",
    "materiale": "gloss 'material (substance, stuff)'; the adj is 'material, physical'",
    "orario": "gloss 'schedule, timetable'; the adj is 'hourly'",
    "schiavo": "gloss 'slave'",
    "guerriero": "gloss 'warrior'",
    "dipendente": "gloss 'employee'; the adj is 'dependent'",
    "vincitore": "gloss 'winner'",
    "passeggero": "gloss leads with the noun and marks the other '(adj) fleeting'",
    "adolescente": "gloss 'teenager, adolescent'",
    "mandarino": "gloss 'mandarin, tangerine (the fruit)'; the adj is 'Mandarin'",
    "terrorista": "gloss 'terrorist (person)' -- review_deck marked the noun sense",
    "professionista": "gloss 'professional, expert (a person)' -- likewise",
}

# Deliberately NOT touched, recorded so the next pass doesn't "fix" them:
#   riso     db `risi` is RIGHT for the gloss 'rice'. The fresh index says
#            `risa`, which is the plural of riso = laughter. Leave it.
#   metro    db feminine/NULL. The index says masculine/`metri` -- that is il
#            metro, the unit. La metro (subway) is invariable. Filling it would
#            undo verify_gender.
#   radio    same shape: the index's `radi` is the plural of il radio (radius).
#   grande / minore / raccolto / estraneo / paziente / egoista
#            their glosses are genuinely the adjective, or genuinely both.
LEAVE_ALONE = {"riso", "metro", "radio", "grande", "minore", "raccolto",
               "estraneo", "paziente", "egoista"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS noun_adjudicated (
    lemma   TEXT PRIMARY KEY,
    was_pos TEXT,       -- POS a rebuild produces; NULL if the POS is unchanged
    pos     TEXT,       -- POS the row should carry
    gender  TEXT,
    plural  TEXT,
    rule    TEXT,
    why     TEXT
);"""


def first_noun_entries(conn, pkl):
    """(word, 'noun') entries from the fixed index, for deck words only."""
    ix = pickle.loads(Path(pkl).read_bytes())
    lemmas = ix["lemmas"]
    deck = {r[0] for r in conn.execute("SELECT lemma FROM word")}
    return {w: d for (w, p), d in lemmas.items() if p == "noun" and w in deck}, lemmas


def kaikki_plural_genders(raw, deck):
    """lemma -> {plural_form: set(tags)} from the FIRST noun etymology.

    The pickle throws the form's own tags away -- that discarded tag is the
    whole bug -- so the gender of a plural has to come from the raw JSONL.
    """
    out = {}
    if not Path(raw).exists():
        return out
    with open(raw, encoding="utf-8") as fh:
        for line in fh:
            if '"noun"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            w = d.get("word")
            if w not in deck or d.get("pos") != "noun" or w in out:
                continue
            senses = d.get("senses") or []
            if not senses or "form-of" in (senses[0].get("tags") or []):
                continue
            gtags = {t for s in senses for t in (s.get("tags") or [])
                     if t in ("masculine", "feminine")}
            forms = {}
            for f in d.get("forms") or []:
                tags = set(f.get("tags") or [])
                if "plural" not in tags or not f.get("form"):
                    continue
                if {"first-person", "second-person", "third-person"} & tags:
                    continue
                forms.setdefault(f["form"], tags)
            out[w] = {"gtags": gtags, "forms": forms}
    return out


def decide(conn, pkl=PKL, raw=None):
    """Return {lemma: dict(...)} of every decision. Pure -- writes nothing."""
    nouns, all_lemmas = first_noun_entries(conn, pkl)
    deck = {r["lemma"]: dict(r) for r in conn.execute(
        "SELECT lemma, pos, gender, plural, gloss, item_key FROM word")}
    # verify_gender.py's two verdicts, and BOTH are decisions this file must
    # respect:
    #   gv_decided  it re-read the gender off the gloss   (auto -> feminine)
    #   gv_cleared  it judged the word isn't a noun in the sense being taught
    #               and REMOVED the gender ("na"): `debole` is glossed "weak",
    #               an adjective, so showing any gender is noise.
    # An empty `now` is not a missing decision, it is the decision. Reading only
    # the non-empty ones treats a deliberate blank as a gap to be filled, and R3
    # duly handed `debole` a gender back.
    have_gv = conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                           "AND name='gender_verify'").fetchone()
    gv_decided, gv_cleared = set(), set()
    if have_gv:
        for r in conn.execute("SELECT lemma, now FROM gender_verify"):
            (gv_decided if r[1] else gv_cleared).add(r[0])
    gv = gv_decided
    raw = raw or (BASE / "raw" / "kaikki-it.jsonl")
    rawix = kaikki_plural_genders(raw, set(deck))

    # R6 decides the POS, and the gender/plural rules only apply to nouns -- so
    # the POS has to be settled BEFORE they run, or a word re-filed as a noun
    # gets skipped by exactly the checks it was being re-filed to receive.
    # `insegnante` is the case: adj -> noun -> and it's common gender (l'insegnante
    # m/f), which R3 would miss entirely if it read the stale POS.
    eff_pos = {l: w["pos"] for l, w in deck.items()}
    for lemma in REFILE_AS_NOUN:
        if lemma in eff_pos:
            eff_pos[lemma] = "noun"

    out = {}

    def record(lemma, rule, why, **kw):
        d = out.setdefault(lemma, {"lemma": lemma, "was_pos": None, "pos": None,
                                   "gender": None, "plural": None,
                                   "rule": [], "why": []})
        d.update({k: v for k, v in kw.items() if v is not None})
        d["rule"].append(rule)
        d["why"].append(why)

    for lemma, w in deck.items():
        if lemma in LEAVE_ALONE:
            continue
        e = nouns.get(lemma)
        pos = eff_pos[lemma]

        # R1  Fill a missing plural from the index -- but ONLY when the index's
        #     gender matches the deck's. A gender disagreement means the index
        #     is describing a different sense, and its plural belongs to that
        #     sense, not this card. This is the condition that keeps metro and
        #     radio (verify_gender's work) untouched.
        if (pos == "noun" and not w["plural"] and e and e["plural"]
                and w["gender"] and e["gender"] and w["gender"] == e["gender"]):
            record(lemma, "R1", f"plural was NULL; index agrees on gender "
                                f"({w['gender']}) so its sense matches the gloss",
                   plural=e["plural"])

        # R2  verify_gender re-decided this word's gender against the gloss and
        #     the fixed index now agrees -- so the index's FIRST etymology is
        #     the taught sense, and the stored plural (from the etymology that
        #     used to clobber it) is stale. tema/pianeta/barba.
        if (pos == "noun" and lemma in gv and e and w["plural"]
                and e["plural"] and w["plural"] != e["plural"]
                and w["gender"] and w["gender"] == e["gender"]):
            record(lemma, "R2", f"verify_gender set gender={w['gender']} from the "
                                f"gloss and the de-clobbered index agrees, so "
                                f"{w['plural']!r} is the old etymology's plural",
                   plural=e["plural"])

        # R3  Common gender. kaikki tags the SAME sense both masculine and
        #     feminine; the index keeps whichever came first. verify_gender
        #     actually detects these -- its prompt names il/la testimone -- and
        #     then drops them: `if not want or want == "both": continue`. So
        #     they were found and never written. This finishes that job.
        r = rawix.get(lemma)
        if (pos == "noun" and r and {"masculine", "feminine"} <= r["gtags"]
                and lemma not in gv_decided and lemma not in gv_cleared):
            m = [f for f, t in r["forms"].items() if "feminine" not in t]
            f_ = [f for f, t in r["forms"].items() if "feminine" in t]
            pl = f"{m[0]} / {f_[0]}" if m and f_ else None
            record(lemma, "R3",
                   "kaikki tags this sense BOTH masculine and feminine "
                   "(il/la " + lemma + "); the index kept only the first",
                   gender=COMMON, plural=pl)

        # R4  Masculine singular, feminine plural. Self-selecting: fires only
        #     when the plural ALREADY STORED is a form kaikki tags feminine, so
        #     the archaic/Latin/other-word plurals it also lists (dei, fili,
        #     muri, membri, pugna, cervella) can't trigger it.
        if (pos == "noun" and w["gender"] == "masculine" and w["plural"]
                and r and "feminine" in r["forms"].get(w["plural"], set())):
            record(lemma, "R4",
                   f"kaikki tags the plural {w['plural']!r} FEMININE; the index "
                   f"reads the form and discards the tag, so the card said "
                   f"masculine and he'd write 'gli {w['plural']} rotti'",
                   gender=M_TO_F)

    # R5  Judgment: two real plurals, resolved against the gloss.
    for lemma, (plural, gender, why) in ADJUDICATED_PLURALS.items():
        if lemma in deck:
            record(lemma, "R5", why, plural=plural, gender=gender)

    # R6  Wrong POS. Re-keys item_key, so it also moves the word's sentences.
    for lemma, why in REFILE_AS_NOUN.items():
        w = deck.get(lemma)
        if not w or w["pos"] == "noun":
            continue
        e = nouns.get(lemma)
        kw = {"pos": "noun", "was_pos": w["pos"]}
        # Now that it IS a noun, it may take the noun entry's gender/plural --
        # under R1's gate: only where nothing already decided otherwise.
        if e and not w["gender"] and lemma not in out:
            kw["gender"], kw["plural"] = e["gender"], e["plural"]
        record(lemma, "R6", why, **kw)

    for d in out.values():
        d["rule"] = "+".join(d["rule"])
        d["why"] = "; ".join(d["why"])
    return out


def apply(conn, decisions):
    """Write decisions to noun_adjudicated AND to word/sentence. Idempotent."""
    conn.executescript(SCHEMA)
    n_word = n_sent = 0
    for d in decisions.values():
        conn.execute(
            "INSERT OR REPLACE INTO noun_adjudicated "
            "(lemma, was_pos, pos, gender, plural, rule, why) VALUES (?,?,?,?,?,?,?)",
            (d["lemma"], d["was_pos"], d["pos"], d["gender"], d["plural"],
             d["rule"], d["why"]))
        n_word += _patch(conn, d)[0]
        n_sent += _patch.last_sent
    conn.commit()
    return n_word, n_sent


def _patch(conn, d):
    """Apply ONE decision to word (+ sentence, if the item_key moves)."""
    _patch.last_sent = 0
    row = conn.execute("SELECT id, pos, item_key FROM word WHERE lemma=?",
                       (d["lemma"],)).fetchone()
    if not row:
        return 0, 0
    wid, pos, old_key = row[0], row[1], row[2]
    sets, vals = [], []
    if d["gender"] is not None:
        sets.append("gender=?"), vals.append(d["gender"])
    if d["plural"] is not None:
        sets.append("plural=?"), vals.append(d["plural"])
    if d["pos"] and d["pos"] != pos:
        new_key = f"word:{d['lemma']}:{d['pos']}"
        sets += ["pos=?", "item_key=?"]
        vals += [d["pos"], new_key]
        # item_key is the join. Moving the word without its sentences would
        # orphan them silently -- which is the failure mode this whole file is
        # about, so it happens in the same transaction.
        cur = conn.execute("UPDATE sentence SET item_key=? WHERE item_key=?",
                           (new_key, old_key))
        _patch.last_sent = cur.rowcount
    if not sets:
        return 0, 0
    vals.append(wid)
    conn.execute(f"UPDATE word SET {', '.join(sets)} WHERE id=?", vals)
    return 1, _patch.last_sent


_patch.last_sent = 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("db", nargs="?",
                    default=os.environ.get("ITALIANO_DB", str(DEFAULT_DB)))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    print(f"db: {a.db}", file=sys.stderr)

    decisions = decide(conn)
    by_rule = {}
    for d in decisions.values():
        by_rule.setdefault(d["rule"], []).append(d["lemma"])
    print(f"\n{len(decisions)} decisions:", file=sys.stderr)
    for rule in sorted(by_rule):
        print(f"  {rule:12} {len(by_rule[rule]):3}  {', '.join(sorted(by_rule[rule])[:8])}"
              f"{' ...' if len(by_rule[rule]) > 8 else ''}", file=sys.stderr)

    if a.dry_run:
        print("\n--dry-run: nothing written", file=sys.stderr)
        return
    n_word, n_sent = apply(conn, decisions)
    print(f"\npatched {n_word} word rows, re-keyed {n_sent} sentences", file=sys.stderr)
    print(f"left alone on purpose: {', '.join(sorted(LEAVE_ALONE))}", file=sys.stderr)


if __name__ == "__main__":
    main()
