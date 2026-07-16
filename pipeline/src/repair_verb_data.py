"""Repair verb data in an EXISTING content.db, without a full kaikki rebuild.

Three defect classes, all of which left the deck holding a hole or a falsehood
and none of which raised a single error:

  1. AUXILIARY. compose.readings() preferred an untagged reading over a
     conditioned one, which is right for morire (essere always, avere only
     transitively) and wrong for servire (avere covers BOTH transitivities and
     is the general reading) -- rank 109 taught `sono servito`, "I was useful".
     Fixed in compose.py; this script just recomposes.

  2. CELLS DROPPED BY EXCLUDE_TAGS. An archaic/regional tag DEMOTES a form; it
     must not DELETE the cell. `cerco` -- rank 67, said daily -- is tagged
     {Tuscany, obsolete} upstream and is the only candidate for its cell, so
     cercare shipped with no `cerco` in any mood and the right answer scored
     WRONG_WORD. Fixed in conjugation.build_paradigm(); this script re-derives
     the affected cells with that fixed logic.

  3. INFLECTIONS FILED AS LEMMAS. `sapete` (rank 9) carries full morphology but
     no form-of link -- its lemma survives only in raw_tags ("of sapere") -- so
     kaikki_index filed it as a lemma and the voi-form of "to know" was simply
     absent. Fixed in kaikki_index.py; this script recovers it straight from the
     raw dump so an existing DB does not need the 761MB index rebuilt.

Fills HOLES only: a cell that already has a form is never overwritten, because
some of them were adjudicated by verify_verbs/apply_review and this must not
silently revert those the way conjugation.py reverts things.

Every recovered cell is recorded in `verb_form_backfill`, which
apply_adjudications.py re-applies after a rebuild. conjugation.py DELETEs and
rebuilds `verb`/`verb_form`, so a fix that lives only in those tables is not a
fix, it's a note.

Idempotent. Run against a copy first:

    ITAL_DB=/tmp/ital-work/verb.db python3 pipeline/src/repair_verb_data.py
"""

import argparse
import json
import os
import pickle
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from conjugation import (build_paradigm, cliticise, load_freq,  # noqa: E402
                         pronominal_kind)

BASE = Path(__file__).parent.parent
PKL = BASE / "build" / "kaikki.pkl"
RAW = BASE / "raw" / "kaikki-it.jsonl"

BACKFILL_SCHEMA = """
CREATE TABLE IF NOT EXISTS verb_form_backfill (
    lemma  TEXT NOT NULL,
    mood   TEXT NOT NULL,
    tense  TEXT NOT NULL,
    person INTEGER NOT NULL,
    num    TEXT NOT NULL,
    form   TEXT NOT NULL,
    why    TEXT,
    UNIQUE(lemma, mood, tense, person, num)
);
"""

PERSON_TAGS = {"first-person", "second-person", "third-person"}
RAW_OF = re.compile(r"^of\s+([\w'àèéìòù]+)$", re.I)


def recover_from_raw(wanted):
    """{lemma: [(form, tags)]} for inflections wiktextract filed as lemmas.

    The `sapete` class -- see module docstring. Strict on purpose: the entry has
    to declare itself a "verb form" in its headword line AND name its lemma in
    raw_tags. The loose version ('any verb entry with a person tag') matches 42
    entries, 41 of which are defective verbs -- nevicare, accadere, prudere are
    real lemmas that only exist in the third person -- and rescuing those files
    `nevicare` as an inflection of `snow`.
    """
    out = {}
    if not RAW.exists():
        print(f"  ! {RAW.name} absent -- skipping raw recovery", file=sys.stderr)
        return out
    for line in RAW.open(encoding="utf-8"):
        if '"verb form"' not in line:          # cheap prefilter over 761MB
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("pos") != "verb":
            continue
        senses = d.get("senses") or []
        if not senses:
            continue
        s0 = senses[0]
        tags = set(s0.get("tags") or [])
        if "form-of" in tags or s0.get("form_of"):
            continue                            # already linked; not this class
        if not (tags & PERSON_TAGS):
            continue
        if not any(str(h.get("args", {}).get("2", "")) == "verb form"
                   for h in (d.get("head_templates") or [])):
            continue
        lemma = None
        for rt in s0.get("raw_tags") or []:
            m = RAW_OF.match(rt.strip())
            if m:
                lemma = m.group(1)
                break
        if not lemma or lemma not in wanted:
            continue
        out.setdefault(lemma, []).append((d["word"], sorted(tags | {"form-of"})))
    return out


def derive(conn):
    """[(lemma, mood, tense, person, num, form, why)] for every EMPTY cell we can fill."""
    ix = pickle.loads(PKL.read_bytes())
    vf = ix["verb_forms"]
    freq = load_freq()

    ranked = [r[0] for r in conn.execute(
        "SELECT lemma FROM verb WHERE rank IS NOT NULL")]
    have = {(r[0], r[1], r[2], r[3], r[4]) for r in conn.execute(
        "SELECT lemma, mood, tense, person, num FROM verb_form")}

    print("  scanning raw dump for inflections filed as lemmas...", file=sys.stderr)
    rescued = recover_from_raw(set(ranked))
    for lemma, extra in rescued.items():
        print(f"    recovered {[f for f, _ in extra]} -> {lemma}", file=sys.stderr)

    rows = []
    for lemma in ranked:
        forms = list(vf.get(lemma) or [])
        forms += rescued.get(lemma, [])
        if not forms:
            continue
        paradigm, _participles, _stats = build_paradigm(lemma, forms, freq)

        # Mirror conjugation.main(): a pronominal verb's forms arrive bare.
        kind, _bare = pronominal_kind(lemma)
        if kind and kind != "fixed":
            paradigm = {k: cliticise(v, kind, k[2], k[3], lemma)
                        for k, v in paradigm.items()}

        for (mood, tense, p, n), form in paradigm.items():
            if (lemma, mood, tense, p, n) in have:
                continue                        # never overwrite an existing cell
            why = ("recovered: only candidate for the cell, or an inflection "
                   "wiktextract filed as a lemma")
            rows.append((lemma, mood, tense, p, n, form, why))
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("db", nargs="?",
                    default=os.environ.get("ITAL_DB")
                    or str(BASE.parent / "data" / "content.db"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        sys.exit(f"no such db: {db}")
    print(f"repairing {db}", file=sys.stderr)

    conn = sqlite3.connect(db)
    conn.executescript(BACKFILL_SCHEMA)

    rows = derive(conn)
    print(f"  {len(rows)} empty cells recoverable across "
          f"{len({r[0] for r in rows})} ranked verbs", file=sys.stderr)
    for r in sorted(rows)[:12]:
        print(f"    {r[0]:14} {r[1]:11} {r[2]:9} {r[3]}{r[4][0]}  -> {r[5]}",
              file=sys.stderr)

    if args.dry_run:
        print("  --dry-run: nothing written", file=sys.stderr)
        return

    for r in rows:
        conn.execute(
            "INSERT OR REPLACE INTO verb_form_backfill "
            "(lemma, mood, tense, person, num, form, why) VALUES (?,?,?,?,?,?,?)", r)
    conn.commit()

    # Apply to verb_form. compose.py rebuilds verb_form_cond from verb_form, so
    # running it next propagates these into the only table the drill reads.
    n = 0
    for lemma, mood, tense, p, num, form, _why in rows:
        cur = conn.execute(
            "INSERT OR IGNORE INTO verb_form (lemma, mood, tense, person, num, form) "
            "VALUES (?,?,?,?,?,?)", (lemma, mood, tense, p, num, form))
        n += cur.rowcount
    conn.commit()
    print(f"  wrote {n} cells into verb_form (+{len(rows)} recorded in "
          f"verb_form_backfill)", file=sys.stderr)

    # Recompose: picks up the aux fixes AND copies the backfilled simple tenses
    # into verb_form_cond.
    os.environ["ITAL_DB"] = str(db)
    import compose
    compose.DB = db
    compose.main()


if __name__ == "__main__":
    main()
