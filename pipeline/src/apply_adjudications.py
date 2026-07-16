"""Re-apply every human/verified decision after a rebuild.

conjugation.py DELETEs and rebuilds `verb` and `verb_form` from kaikki, so any
decision made ON TOP of that data is silently reverted. That's how `divorziare`
1p went back to "divorzio" (kaikki's 1st-person SINGULAR in the plural slot) and
`piacere` reverted to aux='both' -- both had been adjudicated, both were gone
after the next rebuild, and only a test noticed.

This is the same failure the audit named in the DATA -- "found once, fixed for
one lemma, never generalised" -- except here the thing that wasn't generalised
was the FIX ITSELF. A decision that doesn't survive a rebuild isn't a fix, it's
a note.

Idempotent. Run it last, after conjugation/compose.

Usage:  apply_adjudications.py [DB_PATH]     (or ITALIANO_DB=...)
"""

import os
import sqlite3
import sys
from pathlib import Path

DB = Path(os.environ.get("ITAL_DB")
          or Path(__file__).parent.parent.parent / "data" / "content.db")


def main(db=None):
    db = db or (sys.argv[1] if len(sys.argv) > 1
                else os.environ.get("ITALIANO_DB", str(DB)))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}

    n_aux = n_form = n_gender = 0

    # 1. Auxiliaries adjudicated by verify_aux.py (piacere -> essere, etc).
    if "aux_adjudicated" in tables:
        for r in conn.execute("SELECT lemma, aux FROM aux_adjudicated "
                              "WHERE aux IN ('essere','avere')"):
            cur = conn.execute("UPDATE verb SET aux=? WHERE lemma=? AND aux='both'",
                               (r["aux"], r["lemma"]))
            n_aux += cur.rowcount

    # 2. Verb forms where the independent check beat kaikki and Nick agreed.
    #    Only 'claude'-resolved rows: the other 8 of 9 went to kaikki and need
    #    no action.
    if "verb_verify" in tables:
        for r in conn.execute(
            "SELECT lemma, cell, claude FROM verb_verify "
            "WHERE verdict LIKE 'resolved: claude%'"):
            person, num = int(r["cell"][0]), ("singular" if r["cell"][1] == "s"
                                              else "plural")
            for t in ("verb_form", "verb_form_cond"):
                if t in tables:
                    cur = conn.execute(
                        f"UPDATE {t} SET form=? WHERE lemma=? AND mood='indicative' "
                        f"AND tense='present' AND person=? AND num=?",
                        (r["claude"], r["lemma"], person, num))
                    n_form += cur.rowcount

    # 3. Genders verified against the gloss.
    if "gender_verify" in tables:
        for r in conn.execute("SELECT lemma, now FROM gender_verify"):
            cur = conn.execute("UPDATE word SET gender=? WHERE lemma=?",
                               (r["now"], r["lemma"]))
            n_gender += cur.rowcount

    # 4. Nouns: gender, plural, and the POS the word is filed under
    #    (fix_nouns.py). LAST, because it is the only pass that can produce a
    #    gender that isn't the bare "masculine"/"feminine" enum -- "masculine
    #    (plural is feminine)" for l'osso/le ossa, "masculine or feminine" for
    #    il/la collega -- and step 3 replaying gender_verify would flatten those
    #    back if it ran after. There is no lemma in both tables today; the
    #    ordering is what keeps that from mattering later.
    n_noun = n_pos = n_sent = 0
    if "noun_adjudicated" in tables:
        for r in conn.execute("SELECT lemma, pos, gender, plural FROM noun_adjudicated"):
            w = conn.execute("SELECT id, pos, item_key FROM word WHERE lemma=?",
                             (r["lemma"],)).fetchone()
            if not w:
                continue
            sets, vals = [], []
            if r["gender"] is not None:
                sets.append("gender=?"), vals.append(r["gender"])
            if r["plural"] is not None:
                sets.append("plural=?"), vals.append(r["plural"])
            if r["pos"] and r["pos"] != w["pos"]:
                new_key = f"word:{r['lemma']}:{r['pos']}"
                sets += ["pos=?", "item_key=?"]
                vals += [r["pos"], new_key]
                # item_key is the join to sentence AND to progress.db. Move the
                # word without its sentences and they orphan silently.
                n_sent += conn.execute(
                    "UPDATE sentence SET item_key=? WHERE item_key=?",
                    (new_key, w["item_key"])).rowcount
                n_pos += 1
            if not sets:
                continue
            vals.append(w["id"])
            conn.execute(f"UPDATE word SET {', '.join(sets)} WHERE id=?", vals)
            n_noun += 1

    # 5. Cells recovered by repair_verb_data.py (see its docstring). These are
    #    HOLES -- `cerco`, `sapete`, `pare`, and the syncretic subjunctive of
    #    almost every verb -- so they are filled, never overwritten: INSERT OR
    #    IGNORE, so a form already sitting in the cell (including one step 2
    #    just adjudicated) always wins.
    #
    #    conjugation.py's fixed build_paradigm() now derives these directly, so
    #    on a full rebuild this is a no-op. It exists for the DB in front of us:
    #    a rebuild is a 761MB re-index, and a fix that only survives THAT is not
    #    one Nick can apply today.
    n_backfill = 0
    if "verb_form_backfill" in tables:
        for r in conn.execute("SELECT lemma, mood, tense, person, num, form "
                              "FROM verb_form_backfill"):
            for t in ("verb_form", "verb_form_cond"):
                if t not in tables:
                    continue
                cols = ("lemma, mood, tense, person, num, condition, form"
                        if t == "verb_form_cond"
                        else "lemma, mood, tense, person, num, form")
                vals = ([r["lemma"], r["mood"], r["tense"], r["person"], r["num"],
                         None, r["form"]] if t == "verb_form_cond"
                        else [r["lemma"], r["mood"], r["tense"], r["person"],
                              r["num"], r["form"]])
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO {t} ({cols}) "
                    f"VALUES ({','.join('?' * len(vals))})", vals)
                n_backfill += cur.rowcount

    conn.commit()
    print(f"re-applied: {n_aux} auxiliaries, {n_form} verb forms, {n_gender} genders, "
          f"{n_noun} nouns ({n_pos} re-filed POS, {n_sent} sentences re-keyed), "
          f"{n_backfill} backfilled cells",
          file=sys.stderr)

    for lemma, want in (("divorziare", "divorziamo"),):
        r = conn.execute(
            "SELECT form FROM verb_form_cond WHERE lemma=? AND mood='indicative' "
            "AND tense='present' AND person=1 AND num='plural'", (lemma,)).fetchone()
        got = r["form"] if r else None
        print(f"  {lemma} 1p = {got!r} {'OK' if got == want else 'STILL WRONG'}",
              file=sys.stderr)


if __name__ == "__main__":
    main()
