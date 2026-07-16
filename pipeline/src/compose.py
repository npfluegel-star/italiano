"""Compose the passato prossimo from aux + participle, into verb_form.

This is the payoff for the auxiliary work: `ho parlato` vs `sono andato`.

Two things the libraries get wrong and this doesn't:

  * AUXILIARY. verbecc picks from a hardcoded 15-verb list, so it emits
    "ho tornato" and "ho piaciuto". We use Wiktionary's per-verb tag.
  * AGREEMENT. essere-verbs agree the participle with the subject:
    sono andato / siamo andati. avere-verbs never do: ho parlato / abbiamo parlato.
    mlconjug3 emits no auxiliary at all, so it can't even reach this question.

Verbs listing BOTH auxiliaries are resolved by their conditions rather than
deferred wholesale -- deferring them dropped `tornare` and `piacere`, i.e. the
exact cases this project exists to get right. Measured shape of the 76 in-deck
"both" verbs:

  30  essere[intransitive] + avere[transitive]   tornare, passare, finire
      -> BOTH are real Italian. Compose both; the CONDITION disambiguates, so
         the card asks "tornare (intransitive)" and the answer is unambiguous.
  14  essere[] + avere[]                         potere, volere, dovere, sapere
      -> genuinely undecidable: these are the modals, which take the auxiliary
         of the verb they GOVERN (sono potuto andare / ho potuto mangiare).
         Needs context. Real linguistics, not a data gap.
   5  essere[] + avere[transitive]               arrivare, morire, mancare
      -> unconditioned beats conditioned: essere is the default reading.
   1  avere[] + essere[traditional, uncommon]    vivere
      -> the restrictive tags disqualify essere: "ho vissuto".

Gender: masculine by default. Nick is male; drilling him to say "sono andata"
about himself teaches the wrong sentence.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from conjugation import cliticise, pronominal_kind  # noqa: E402

DB = Path(os.environ.get("ITAL_DB")
          or Path(__file__).parent.parent.parent / "data" / "content.db")

SCHEMA = """
ALTER TABLE verb ADD COLUMN needs_context INTEGER NOT NULL DEFAULT 0;
"""

# `tornare` has two correct passato prossimo forms distinguished ONLY by
# transitivity, so the condition has to be part of the key -- and part of the
# prompt, or the card is unanswerable.
COND_SCHEMA = """
CREATE TABLE IF NOT EXISTS verb_form_cond (
    lemma     TEXT NOT NULL,
    mood      TEXT NOT NULL,
    tense     TEXT NOT NULL,
    person    INTEGER NOT NULL,
    num       TEXT NOT NULL,
    condition TEXT,
    form      TEXT NOT NULL,
    -- 1 when the participle agrees with the SUBJECT, i.e. essere-aux compounds:
    -- `sono andato/andata`. avere never agrees (`ho parlato` for everyone), so
    -- most rows are 0.
    --
    -- A flag, not a row per gender: the deck ships prebuilt and masculine, and
    -- the app swaps the ending for whoever installed it. Duplicating 4,248 rows
    -- to encode one boolean about the person reading them would put a property
    -- of the USER into the CONTENT.
    agrees    INTEGER NOT NULL DEFAULT 0
);
-- COALESCE, not a plain UNIQUE(...condition). SQLite treats every NULL as
-- DISTINCT in a unique index, so `UNIQUE(..., condition)` never dedupes the
-- unconditioned rows -- and INSERT OR IGNORE then silently inserts a copy on
-- every run. compose.py is re-run constantly, so the table had 325,727
-- duplicate groups: every single form stored twice, doubling on each rebuild,
-- with no error and no constraint violation to notice.
CREATE UNIQUE INDEX IF NOT EXISTS idx_vfc_uniq
    ON verb_form_cond(lemma, mood, tense, person, num, COALESCE(condition, ''));
CREATE INDEX IF NOT EXISTS idx_vfc ON verb_form_cond(lemma, tense);
"""

SLOTS = [(1, "singular"), (2, "singular"), (3, "singular"),
         (1, "plural"), (2, "plural"), (3, "plural")]

# Tags that mark a reading as not-current-standard. A reading whose tags are
# ALL restrictive is disqualified: vivere's essere is "traditional, uncommon",
# so "ho vissuto" is the answer.
#
# `error-unknown-tag` is NOT in here, and putting it here was a real bug.
# wiktextract emits it when it cannot parse a qualifier -- the qualifier itself
# survives in the form's `raw_tags`, which extract_aux.py used to throw away:
#
#     volare   essere  tags=[error-unknown-tag]  raw_tags=["in extended figurative senses"]
#     fallire  essere  tags=[error-unknown-tag]  raw_tags=['in the meanings "to fail']
#     correre  essere  tags=[error-unknown-tag, goal]      raw_tags=None
#
# It is a PARSE FAILURE, not a statement about Italian. Treating it as evidence
# of archaism silently disqualified whole readings on the strength of a bug in
# a third-party parser: correre's essere and avere are BOTH tagged with it, so
# correre survived only by accident. A parse failure is an absence of evidence;
# it must not decide anything.
RESTRICTIVE = {"traditional", "uncommon", "rare", "also", "archaic",
               "literary", "regional", "dated", "obsolete"}

# Carries no information about the language -- strip before judging anything.
PARSE_NOISE = {"error-unknown-tag"}

# Tags that genuinely select between readings, and can therefore appear in a
# card prompt to make it answerable. `goal` is one of these: correre is essere
# for motion-to-a-goal (sono corso a casa) and avere otherwise (ho corso una
# maratona). It was being swallowed -- not in CONDITION, so it labelled nothing
# and correre collapsed to a bare, unconditional "sono corso".
CONDITION = {"transitive", "intransitive", "impersonal", "reflexive", "goal"}

# A reading tagged BOTH transitivities spans the whole space, so the tags do not
# narrow it at all. Sorted-and-joined, that is what such a condition looks like.
SPAN = "intransitive transitive"

# Wiktionary saying outright which reading is the usual one.
PREFERRED = {"usually"}


def readings(aux_json: str):
    """[(aux, condition|None), ...] worth drilling, or [] if undecidable."""
    raw = json.loads(aux_json) if aux_json else {}
    out = []
    for aux, tags in raw.items():
        tags = set(tags) - PARSE_NOISE
        if tags and tags <= RESTRICTIVE:
            continue                       # disqualified reading
        cond = sorted(tags & CONDITION)
        out.append((aux, " ".join(cond) if cond else None, bool(tags & PREFERRED)))
    plain = [(a, c) for a, c, _ in out]
    if len(out) <= 1:
        return plain
    unconditioned = [r for r in out if r[1] is None]
    conditioned = [r for r in out if r[1] is not None]
    if unconditioned and conditioned:
        # An empty tag list means UNSPECIFIED, not "applies always". The
        # difference is the whole of `servire`:
        #
        #   morire   essere []            avere [transitive]
        #   servire  essere []            avere [intransitive, transitive]
        #
        # Identical shape, opposite answers. For morire the rival is pinned to
        # ONE narrow slice, so the untagged essere is the general reading and
        # wins -- sono morto. For servire the rival covers BOTH transitivities,
        # i.e. the entire space, so avere is the general reading and the
        # untagged essere is the narrow one (Wiktionary's own raw_tags say so:
        # avere 'in the meaning "to serve"' vs essere 'in the intransitive
        # meanings "to be useful/necessary"'). Preferring the untagged reading
        # there produced `sono servito` -- "I was useful" -- for rank 109.
        #
        # A spanning condition cannot go in a card prompt either: "servire
        # (intransitive transitive)" narrows nothing. Emit it unlabelled.
        spanning = [r for r in conditioned if r[1] == SPAN]
        if spanning:
            return [(spanning[0][0], None)] if len(spanning) == 1 else []
        # One reading applies always, the other only in a narrow case.
        # The unconditioned one is what he'll say. (morire -> sono morto)
        return [(a, c) for a, c, _ in unconditioned] if len(unconditioned) == 1 else []
    if len(unconditioned) > 1:
        # Both apply always -> the modals. Unless Wiktionary marks one `usually`
        # (volare: avere usually, essere only "in extended figurative senses"),
        # in which case it has told us which one he'll say.
        usual = [r for r in unconditioned if r[2]]
        return [(usual[0][0], None)] if len(usual) == 1 else []
    if len({c for _, c, _ in conditioned}) < len(conditioned):
        return []                          # same condition, two auxes -> unusable
    # tornare: essere/intr + avere/trans. correre: essere/goal + avere/trans.
    return [(a, c) for a, c, _ in conditioned]


def agree(participle: str, num: str, gender: str = "m") -> str:
    """Agree an essere-verb participle with the subject's number AND gender.

    Every Italian past participle ends -o in the masculine singular (andato,
    fatto, detto, visto, stato, morto), so the four forms are regular:

        m.sg andato   m.pl andati
        f.sg andata   f.pl andate

    Gender used to be hardcoded masculine, with the reason stated honestly in
    this file: "Nick is male; drilling him to say 'sono andata' about himself
    teaches the wrong sentence." Right for one user; a defect for two. A woman
    was drilled to say `sono andato` about herself, and the grader marked her
    correct `sono andata` as a MISSPELLING (Rating.Hard) -- her own identity,
    filed as a typo, with the override button hidden because it "passed".

    The deck stays masculine on disk and the APP picks the ending per user (see
    the `agrees` column): the deck ships prebuilt, and the person who installs
    it chooses their gender afterwards.
    """
    if not participle.endswith("o"):
        return participle
    stem = participle[:-1]
    if gender == "f":
        return stem + ("e" if num == "plural" else "a")
    return stem + ("i" if num == "plural" else "o")


def resolve(lemma, aux, aux_json, adjudicated):
    """The readings to compose for one verb, adjudication first.

    apply_adjudications.py rewrites verb.aux from `aux_adjudicated` and says in
    its own header to run LAST, after compose -- so on that ordering compose has
    already composed from the raw kaikki reading and the adjudication reaches
    verb.aux and nothing else. The decision then exists in the table, is visible
    in `verb`, and is absent from `verb_form_cond`, which is the only table the
    drill reads. Consulting the table HERE makes the decision authoritative
    whichever order the two run in, and it survives a rebuild because
    conjugation.py drops `verb`/`verb_form` but never `aux_adjudicated`.
    """
    adj = adjudicated.get(lemma)
    if adj in ("essere", "avere"):
        return [(adj, None)]
    if adj in ("governed", "both"):
        return []                          # decided to BE undecidable
    if aux == "both":
        return readings(aux_json)
    return [(aux, None)]


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.executescript(COND_SCHEMA)
    # CREATE TABLE IF NOT EXISTS above is a NO-OP on an existing deck, so a
    # column added to COND_SCHEMA never reaches one -- it only appears in a
    # database built from scratch. Same trap that hid `blocks_ack` from
    # progress.db. Migrate explicitly.
    try:
        conn.execute("ALTER TABLE verb_form_cond "
                     "ADD COLUMN agrees INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # already there

    conn.execute("DELETE FROM verb_form WHERE tense='perfect'")
    # Clear ALL of verb_form_cond, not just the perfect rows. The copy below is
    # INSERT OR IGNORE, so a surviving row is never updated -- corrected forms
    # were written to verb_form and silently failed to propagate. That's how the
    # clitic fix (accorgersi -> mi accorgo) landed in one table and not the one
    # the drill actually reads.
    conn.execute("DELETE FROM verb_form_cond")
    conn.execute("UPDATE verb SET needs_context=0")

    verbs = conn.execute(
        "SELECT lemma, aux, aux_json, participle FROM verb "
        "WHERE rank IS NOT NULL AND participle IS NOT NULL AND aux IS NOT NULL"
    ).fetchall()

    # The auxiliaries' own present tense, from the same verified table.
    auxforms = {}
    for a in ("essere", "avere"):
        cells = {}
        for r in conn.execute(
            "SELECT person, num, form FROM verb_form WHERE lemma=? "
            "AND mood='indicative' AND tense='present'", (a,)):
            cells[(r["person"], r["num"])] = r["form"]
        auxforms[a] = cells
        if len(cells) != 6:
            sys.exit(f"FATAL: {a} present is incomplete ({len(cells)}/6) -- "
                     f"every compound tense in the deck depends on it")

    adjudicated = {}
    if conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name='aux_adjudicated'").fetchone():
        adjudicated = {r["lemma"]: r["aux"]
                       for r in conn.execute("SELECT lemma, aux FROM aux_adjudicated")}

    n_comp = n_ctx = n_dual = 0
    for v in verbs:
        rs = resolve(v["lemma"], v["aux"], v["aux_json"], adjudicated)
        if not rs:
            conn.execute("UPDATE verb SET needs_context=1 WHERE lemma=?", (v["lemma"],))
            n_ctx += 1
            continue
        if len(rs) > 1:
            n_dual += 1
        kind, _ = pronominal_kind(v["lemma"])
        for aux, cond in rs:
            for person, num in SLOTS:
                a = auxforms[aux][(person, num)]
                pp = agree(v["participle"], num) if aux == "essere" else v["participle"]
                form = f"{a} {pp}"
                if kind and kind != "fixed":
                    # A pronominal verb ALWAYS takes essere in the compound, and
                    # the clitic goes BEFORE the auxiliary, not welded to the
                    # participle: `mi sono accorto`, never `sono accortomi`.
                    # Welding it is how `esserci` became "sono statoci" -- a
                    # non-word whose agreement also died (siamo statoci).
                    a_ess = auxforms["essere"][(person, num)]
                    pp_ag = agree(v["participle"], num)
                    form = cliticise(f"{a_ess} {pp_ag}", kind, person, num, v["lemma"],
                                     check=False)
                conn.execute(
                    "INSERT OR REPLACE INTO verb_form_cond "
                    "(lemma, mood, tense, person, num, condition, form, agrees) "
                    "VALUES (?,'indicative','perfect',?,?,?,?,?)",
                    (v["lemma"], person, num, cond, form,
                     1 if (aux == "essere" or (kind and kind != "fixed")) else 0))
                if cond is None:
                    # Unconditioned readings also live in the plain table so the
                    # simple drill can ignore conditions entirely.
                    conn.execute(
                        "INSERT OR REPLACE INTO verb_form "
                        "(lemma, mood, tense, person, num, form) "
                        "VALUES (?,'indicative','perfect',?,?,?)",
                        (v["lemma"], person, num, form))
        n_comp += 1

    # verb_form_cond is the SINGLE table the drill reads, so every drillable
    # tense has to land in it -- not just the composed ones. Leaving the simple
    # tenses in verb_form only meant the card selector queried for the presente,
    # found nothing, and silently served no conjugation cards at all: two tables,
    # one query, no error.
    conn.execute(
        "INSERT OR IGNORE INTO verb_form_cond "
        "(lemma, mood, tense, person, num, condition, form) "
        "SELECT lemma, mood, tense, person, num, NULL, form "
        "FROM verb_form WHERE tense != 'perfect'")

    conn.commit()
    print(f"composed passato prossimo for {n_comp} verbs", file=sys.stderr)
    print(f"  of which dual-reading (condition in the prompt): {n_dual}", file=sys.stderr)
    print(f"deferred {n_ctx} to context cards (modals — aux of the governed verb)", file=sys.stderr)
    n_all = conn.execute("SELECT COUNT(*) c FROM verb_form_cond").fetchone()["c"]
    print(f"verb_form_cond now holds {n_all} drillable forms (all tenses)", file=sys.stderr)

    print("\n=== the cases every library gets wrong ===", file=sys.stderr)
    for lemma in ["parlare", "andare", "tornare", "piacere", "essere", "fare",
                  "venire", "morire", "vivere", "passare", "potere", "arrivare"]:
        rows = conn.execute(
            "SELECT person, num, condition, form FROM verb_form_cond WHERE lemma=? "
            "AND tense='perfect' AND person=1 AND num='singular'", (lemma,)).fetchall()
        if not rows:
            r = conn.execute("SELECT aux, needs_context FROM verb WHERE lemma=?", (lemma,)).fetchone()
            why = ("needs context (modal: takes the governed verb's aux)"
                   if r and r["needs_context"] else "not a deck verb")
            print(f"  {lemma:10} -- {why}", file=sys.stderr)
            continue
        for r in rows:
            cond = f"  ({r['condition']})" if r["condition"] else ""
            print(f"  {lemma:10} io -> {r['form']}{cond}", file=sys.stderr)

    print("\n=== agreement check (essere agrees, avere never does) ===", file=sys.stderr)
    for lemma in ["andare", "parlare"]:
        for r in conn.execute(
            "SELECT person, num, form FROM verb_form WHERE lemma=? AND tense='perfect' "
            "ORDER BY CASE num WHEN 'singular' THEN 0 ELSE 1 END, person", (lemma,)):
            print(f"  {lemma:9} {r['person']}{r['num'][0]}  {r['form']}", file=sys.stderr)


if __name__ == "__main__":
    main()
