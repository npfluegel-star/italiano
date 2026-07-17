"""Italiano -- a production-biased Italian trainer.

Runs under launchd on :8780 so it's a bookmark away, always. If studying
requires opening a terminal, it won't happen in week five.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import os
import random
import sqlite3
import re
import threading
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.requests import Request
from pydantic import BaseModel

import db
import milan_set
import onramp
import remediation
import scheduler as scheduler_mod
from grading import Verdict, grade, grade_sentence, normalize
from scheduler import (
    MATURE_STABILITY_DAYS,
    card_to_row,
    measured_retention,
    new_allowance,
    productive_count,
    rating_for,
    row_to_card,
    scheduler,
)

app = FastAPI(title="Lessico")

# This machine's backup agent label. install.sh derives it from $(whoami) and
# sets it in the plist; the fallback is only for a dev run outside launchd.
# Hardcoding it put `com.nick.italiano-backup` -- another person's name -- into a
# shell command in a user-facing error banner, where it was also the wrong
# command for anyone but him.
BACKUP_AGENT = os.environ.get("LESSICO_BACKUP_AGENT", "")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

FSRS = scheduler()
_content = None
_content_ino = None
_progress = None
_lexicon: set[str] = set()


def content():
    """Content connection, transparently reopened if the pipeline rebuilt it.

    merge.py unlinks and recreates content.db, so a cached connection ends up
    pinned to a deleted inode and keeps serving the old deck -- with no error,
    for as long as the service stays up. Watching the inode makes a rebuild
    take effect without a restart, and drops the stale lexicon with it.
    """
    global _content, _content_ino, _lexicon
    ino = db.content_inode()
    if _content is None or ino != _content_ino:
        if _content is not None:
            _content.close()
        _content = db.connect_content()
        _content_ino = ino
        _lexicon = set()
    return _content


def progress():
    global _progress
    if _progress is None:
        _progress = db.connect_progress()
    return _progress


# The progress() connection is a single shared handle (check_same_thread=False)
# and FastAPI runs each sync endpoint in its own threadpool thread. Two threads
# operating the same sqlite connection at once corrupt it -- `InterfaceError` on
# an INSERT, and worse, a `SELECT * FROM card` that silently returns nothing so a
# graded answer VANISHES with a 404 he can't understand. A double-Enter or two
# open tabs is enough. Serialize the write endpoints on one lock: single-user,
# so the throughput cost is nil and the corruption is gone. functools.wraps
# keeps the real signature so FastAPI still injects the request models.
_write_lock = threading.Lock()


def _serialized(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _write_lock:
            return fn(*args, **kwargs)
    return wrapper


def lexicon() -> set[str]:
    global _lexicon
    if not _lexicon:
        _lexicon = {r[0] for r in content().execute("SELECT word FROM lexicon")}
    return _lexicon


def today() -> str:
    return dt.date.today().isoformat()


@app.exception_handler(FileNotFoundError)
def _no_content(request: Request, exc: FileNotFoundError):
    """content.db is missing -- say so, and say what to do.

    The app deliberately does NOT crash here: launchd would restart it into a
    loop, and progress.db (the irreplaceable half) is fine. A 500 with a blank
    page is technically correct and useless; this is a page he can act on.
    """
    return HTMLResponse(
        "<body style='font:15px ui-monospace,monospace;padding:3rem;max-width:44rem;"
        "background:#16150f;color:#f0ede6'>"
        "<h2 style='font-weight:600'>content.db is missing</h2>"
        "<p>The deck (words, sentences, verb forms) isn't there. Your "
        "<b>progress is safe</b> &mdash; it lives in a separate file and nothing "
        "here touches it.</p>"
        # Was `cd ~/italiano/pipeline && ./rebuild.sh --fast`. Two problems, both
        # only visible from someone else's machine: the path is this machine's,
        # and --fast is BROKEN -- build_alternates.py sits outside every FAST
        # guard, calls `claude -p`, and with no `claude` on PATH raises an
        # uncaught FileNotFoundError that `set -euo pipefail` turns into a dead
        # run. Recommending it as the recovery path was recommending a crash.
        #
        # The deck ships as a file. Restoring it is `gunzip`, not a 2.5-hour
        # rebuild that needs an Anthropic subscription.
        "<pre style='background:#0a0c06;padding:1rem;border-radius:3px'>"
        "gunzip -k data/content.db.gz</pre>"
        "<p style='color:#8a857c'>Then reload. If you don't have the "
        "<code>.gz</code>, ask whoever sent you this for it &mdash; it's the "
        "42MB deck file. Rebuilding it from scratch takes ~2.5h and needs "
        "Claude Code plus an Anthropic subscription; you almost certainly want "
        "the file.</p>"
        "</body>", status_code=503)


@app.get("/health")
def health():
    return {"ok": True, "words": content().execute("SELECT COUNT(*) FROM word").fetchone()[0]}


@app.get("/api/alerts")
def api_alerts():
    """Surface a failing backup IN THE UI, not in a log file.

    backup.py's own comment admits the failure mode: "a stack trace in a log
    nobody reads". A backup that has been silently failing for a week is
    indistinguishable from one that works, right up until the day you need it.
    """
    alerts = []
    diag = db.DATA_DIR / "DIAGNOSIS_FAILING"
    if diag.exists():
        try:
            d = diag.read_text().strip().splitlines()
            dwhen, dwhy = (d[0] if d else "?"), (d[1] if len(d) > 1 else "")
        except OSError:
            dwhen, dwhy = "?", ""
        alerts.append({
            "kind": "diagnosis",
            "text": "Error diagnosis has stopped — new mistakes aren't being analyzed "
                    "and targeted practice won't adapt.",
            "detail": dwhy,
            "since": dwhen,
            "agent": BACKUP_AGENT,
        })
    sentinel = db.DATA_DIR / "BACKUP_FAILING"
    if not sentinel.exists():
        return {"alerts": alerts}
    try:
        detail = sentinel.read_text().strip().splitlines()
        when = detail[0] if detail else "?"
        why = detail[1] if len(detail) > 1 else ""
    except OSError:
        when, why = "?", ""
    return {"alerts": alerts + [{
        "kind": "backup",
        "text": "Backups are failing — your progress is not being saved anywhere else.",
        "detail": why,
        "since": when,
        # The app has to know its OWN launchd label. The banner used to render
        # `launchctl kickstart ... com.nick.italiano-backup` -- another person's
        # name, in a shell command, inside the product, and simply the wrong
        # command on any machine but that one. install.sh derives the label from
        # $(whoami) and sets this in the plist.
        "agent": BACKUP_AGENT,
    }]}


PERSON_LABEL = {
    (1, "singular"): "io", (2, "singular"): "tu", (3, "singular"): "lui/lei",
    (1, "plural"): "noi", (2, "plural"): "voi", (3, "plural"): "loro",
}


def day_index() -> int:
    """DAYS STUDIED, not days elapsed. Drives the tense ladder's date nudge.

    This counted calendar days since the first review, which unlocks tenses for
    time you didn't spend: study once, get busy for a fortnight, come back --
    and the passato prossimo opens on your SECOND session, on top of a presente
    you've seen for one day. The nudge exists because Milan doesn't wait; it is
    not supposed to punish a gap by burying you.
    """
    row = progress().execute("SELECT COUNT(*) c FROM day").fetchone()
    return max(0, (row["c"] if row else 0) - 1)


def _conj_key(lemma, mood, tense, person, num, cond):
    k = f"conj:{lemma}:{mood}:{tense}:{person}{num[0]}"
    return f"{k}:{cond}" if cond else k


def _new_conjugation(p, c):
    """Introduce the next conjugation cell, if a tense is open and one is due.

    Every irregular, PLUS one regular verb per conjugation class. Once you know
    the -are presente you know every regular -are verb, so drilling all 466 of
    them is exactly the wasted review this app exists to escape -- but drilling
    NONE of them means never once producing `parlo / parli / parla`, the most
    common pattern in the language, which is what this docstring used to claim
    was handled while the query filtered `irregular = 1` and served no regular
    verb at all. See pipeline/src/mark_carriers.py.
    """
    tenses = scheduler_mod.unlocked_tenses(p, day_index())
    seen = {r[0] for r in p.execute("SELECT item_key FROM card WHERE card_type='conjugate'")}

    # Serve the OPENEST tense -- the unlocked one with the fewest cards so far --
    # rather than the first. Taking them in ladder order exhausts the presente
    # before ever reaching the passato prossimo, and with ~200 irregulars x 6
    # cells that's ~1200 cards away: the tense unlocks correctly and then
    # starves, which looks identical to the gate being broken.
    counts = {}
    for key in seen:
        parts = key.split(":")
        if len(parts) > 3:
            counts[(parts[2], parts[3])] = counts.get((parts[2], parts[3]), 0) + 1

    # Weighted by LADDER POSITION, not "fewest cards so far".
    #
    # "Serve the openest tense" was added to stop the presente exhausting before
    # the passato prossimo ever appeared. It overcorrected into the opposite and
    # worse bug: a freshly-unlocked tense sits at 0, so it is ALWAYS the openest
    # and takes 100% of the stream -- and the next tense unlocks before it ever
    # catches up. Simulated over the 48 days to Milan at ~12 cells/day:
    #
    #   presente cells:  d14 = 168   d28 = 168   d38 = 168   d48 = 168
    #
    # Zero new presente cells for 34 days, having taught 168 of its ~1,174 --
    # while the tense the whole deck is built on sat idle and the futuro got
    # taught instead.
    #
    # The ladder already states the priority (presente -> passato prossimo ->
    # condizionale -> imperfetto -> futuro; see scheduler.TENSE_LADDER), so the
    # weight is 1/position: no invented numbers, just the order he already
    # chose. Measured: presente 168 -> 252, and every tense keeps advancing.
    weight = {(m, t): 1.0 / (i + 1)
              for i, (m, t, _d, _l) in enumerate(scheduler_mod.TENSE_LADDER)}
    # Remediation: bias toward tenses his DIAGNOSED errors say he's weak on, so
    # study minutes follow the measured weakness. Empty when nothing recurs, so
    # this is a no-op until his real errors accrue. Higher weight -> lower
    # counts/weight sort key -> served sooner.
    boosts = remediation.tense_boosts(p)
    if boosts:
        weight = {k: v * boosts.get(k, 1.0) for k, v in weight.items()}
    tenses = sorted(
        tenses,
        key=lambda t: counts.get((t[0], t[1]), 0) / weight.get((t[0], t[1]), 1.0))

    for mood, tense, label in tenses:
        rows = c.execute(
            """
            SELECT f.lemma, f.mood, f.tense, f.person, f.num, f.condition, f.form,
                   v.rank, w.gloss
            FROM verb_form_cond f
            JOIN verb v ON v.lemma = f.lemma
            JOIN word w ON w.lemma = f.lemma
            WHERE f.mood=? AND f.tense=? AND v.rank IS NOT NULL
              AND (v.irregular=1 OR v.pattern_carrier=1)
            ORDER BY v.rank, CASE f.num WHEN 'singular' THEN 0 ELSE 1 END, f.person
            """,
            (mood, tense),
        ).fetchall()
        for r in rows:
            key = _conj_key(r["lemma"], r["mood"], r["tense"], r["person"], r["num"],
                            r["condition"])
            if key in seen:
                continue
            # Teach the table before testing a cell from it. Registered here, at
            # the moment this verb+tense is first reached, so _pick_next serves
            # the paradigm on the next call and the cell after that.
            pk = _paradigm_key(r["lemma"], r["mood"], r["tense"])
            p.execute(
                "INSERT OR IGNORE INTO onramp (item_key, step) VALUES (?, 'meet')",
                (pk,))
            cur = p.execute(
                "INSERT INTO card (item_key, card_type, state) VALUES (?, 'conjugate', 0)",
                (key,))
            p.commit()
            card = p.execute("SELECT * FROM card WHERE id=?", (cur.lastrowid,)).fetchone()
            return card, r, label
    return None, None, None


def _conj_payload(card, r, label, gender="m"):
    cond = f" ({r['condition']})" if r["condition"] else ""
    # The hint and the length must describe the answer SHE'll be graded on.
    # `sono andato` and `sono andata` are the same length here, but the rule that
    # keeps them in step is "derive both from one form", not "they happen to
    # match" -- a feminine plural (`siamo andate`) is the same length too, and
    # relying on that coincidence is how the hint and the target drift apart.
    form = _gendered(r["form"], r["agrees"] if "agrees" in r.keys() else 0, gender)
    return {
        "card_id": card["id"],
        # Self-describing, like the word and sentence payloads. This carried
        # neither, so the UI's `r.card_type === 'produce_sentence'` check worked
        # only because `undefined` happens to be falsy -- correct by accident --
        # and nothing downstream could tell a conjugation card from a word one.
        "card_type": card["card_type"],
        "item_key": card["item_key"],
        "prompt": f"{r['lemma']}{cond}",
        "glosses": [r["gloss"]],
        "pos": f"{label} · {PERSON_LABEL[(r['person'], r['num'])]}",
        "gender": None,
        "rank": r["rank"],
        "hint": f"{form[0]}{'·' * (len(form) - 1)}",
        "length": len(form),
    }


def _sentence_target(r, gender: str) -> str:
    """The sentence as this speaker would say it.

    `it_f` is set only where a woman's wording genuinely differs and the sentence
    is about HER -- 43 of 1,299. Everywhere else it's NULL and everyone gets the
    same sentence.
    """
    if gender == "f":
        try:
            return r["it_f"] or r["it"]
        except (IndexError, KeyError):
            return r["it"]          # deck predates gender_sentences.py
    return r["it"]


def _sentence_accepts(c, r, gender: str):
    """(what she's graded against, everything else that's accepted).

    Extracted so it can be tested. Inline, the "accept the other gender too"
    rule was unreachable from a test -- and a test that rebuilt the list by hand
    proved only that the test could rebuild a list.
    """
    target = _sentence_target(r, gender)
    alts = [x[0] for x in c.execute(
        "SELECT text FROM sentence_alt WHERE sentence_id=?", (r["id"],))]
    # The OTHER gender is always accepted. `sono nato` and `sono nata` are both
    # correct Italian; only one is correct about her, and being wrong about that
    # must never cost a card.
    for variant in (r["it"], _sentence_target(r, "f")):
        if variant and variant != target and variant not in alts:
            alts.append(variant)
    return target, alts


def _speaker(p) -> str:
    """The installed user's gender, defaulting to masculine until asked.

    Defaulting is not neutral -- it just means one of them is wrong by default.
    But the deck IS composed masculine, so 'm' is the no-op default and the
    first-run question is what makes it a choice rather than an assumption.
    """
    return scheduler_mod.speaker_gender(p) or "m"


def _gendered(form: str, agrees: int, gender: str) -> str:
    """The form as the speaker would actually say it about themselves.

    `agrees` is set by compose.py on essere compounds only -- avere never agrees
    (`ho parlato` for everyone), so most rows pass through untouched.
    """
    if not agrees:
        return form
    return scheduler_mod.agree_gender(form, gender)


def _conj_row(c, item_key):
    parts = item_key.split(":")
    _, lemma, mood, tense, pn = parts[:5]
    cond = parts[5] if len(parts) > 5 else None
    person, num = int(pn[0]), "singular" if pn[1] == "s" else "plural"
    return c.execute(
        "SELECT f.lemma, f.mood, f.tense, f.person, f.num, f.condition, f.form, "
        "       f.agrees, v.rank, w.gloss "
        "FROM verb_form_cond f JOIN verb v ON v.lemma=f.lemma JOIN word w ON w.lemma=f.lemma "
        "WHERE f.lemma=? AND f.mood=? AND f.tense=? AND f.person=? AND f.num=? "
        "AND f.condition IS ?",
        (lemma, mood, tense, person, num, cond),
    ).fetchone()


def _is_imported(p, item_key) -> bool:
    return p.execute(
        "SELECT 1 FROM known_import WHERE item_key=?", (item_key,)).fetchone() is not None


# A word earns its sentences once its production card is holding. Sentences
# before then would test the word AND the sentence at once, and fail you for
# the wrong reason.
SENTENCE_UNLOCK_STABILITY = 14.0


_milan_held_out: set[str] | None = None


def _held_out_keys() -> set[str]:
    """The Milan-Set held-out prompts, loaded once.

    These sentences are the uncontaminated readiness probe; letting even one
    into the SRS rotation would train the very set that's meant to measure
    transfer, quietly destroying the metric. So they are excluded from
    introduction here, at the single choke point that mints sentence cards.
    """
    global _milan_held_out
    if _milan_held_out is None:
        _milan_held_out = milan_set.held_out_keys()
    return _milan_held_out


def _new_sentence(p, c):
    """Introduce a sentence for a word whose production card has matured."""
    ready = [r["item_key"] for r in p.execute(
        "SELECT item_key FROM card WHERE card_type='produce_word' AND state=2 "
        "AND stability >= ? ORDER BY stability DESC", (SENTENCE_UNLOCK_STABILITY,))]
    if not ready:
        return None, None, None
    seen = {r[0] for r in p.execute(
        "SELECT item_key FROM card WHERE card_type='produce_sentence'")}
    qs = ",".join("?" * len(ready))
    rows = c.execute(
        f"SELECT s.id, s.item_key, s.kind, s.it, s.en, s.focus, w.rank, w.lemma "
        f"FROM sentence s JOIN word w ON w.item_key = s.item_key "
        f"WHERE s.item_key IN ({qs}) ORDER BY w.rank, s.kind", ready).fetchall()
    held_out = _held_out_keys()
    for r in rows:
        # Never introduce a Milan-Set sentence -- it's a held-out readiness
        # probe, not training material.
        if r["en"] in held_out:
            continue
        key = f"sent:{r['id']}"
        if key in seen:
            continue
        cur = p.execute(
            "INSERT INTO card (item_key, card_type, state) VALUES (?, 'produce_sentence', 0)",
            (key,))
        p.commit()
        card = p.execute("SELECT * FROM card WHERE id=?", (cur.lastrowid,)).fetchone()
        return card, r, "new"
    return None, None, None


def _sentence_row(c, item_key):
    sid = int(item_key.split(":")[1])
    return c.execute(
        "SELECT s.id, s.item_key, s.kind, s.it, s.it_f, s.en, s.focus, "
        "       w.rank, w.lemma "
        "FROM sentence s JOIN word w ON w.item_key = s.item_key WHERE s.id=?",
        (sid,)).fetchone()


_PUNCT_EDGE = re.compile(r"^[¡¿\"'(]+|[.,!?;:\"')]+$")


def _word_bank(c, it: str, n_decoys: int = 4) -> list[str]:
    """Scrambled tokens of the answer, plus decoys.

    Decoys are load-bearing. Without them the bank IS the answer -- every token
    gets used, so word order is the only thing left to guess and the card stops
    being production at all.

    Tokens are stripped of case and edge punctuation, and that matters more than
    it looks: a bank of ['Loro', 'sono', 'con', 'noi.'] hands over the sentence
    frame for free -- the capital marks the first word and the full stop marks
    the last, so two of four positions are solved before you think. The grader
    normalises case and punctuation anyway, so nothing is lost by hiding them.
    """
    toks = [_PUNCT_EDGE.sub("", t).lower() for t in it.split()]
    toks = [t for t in toks if t]
    have = set(toks)
    pool = [r[0] for r in c.execute(
        "SELECT lemma FROM word WHERE rank <= 400 ORDER BY RANDOM() LIMIT ?", (n_decoys * 4,))]
    decoys = [w.lower() for w in pool if w.lower() not in have][:n_decoys]
    bank = toks + decoys
    random.shuffle(bank)
    return bank


def _sentence_payload(card, r, c, gender="m"):
    # The word bank and the hint are built from the sentence SHE'll be graded
    # on. Built from `r["it"]` they'd hand her a bank containing `nato` while
    # the answer is `nata` -- an unwinnable card, and a crueller version of the
    # bug being fixed.
    it = _sentence_target(r, gender)
    return {
        "card_id": card["id"],
        "card_type": "produce_sentence",
        "prompt": r["en"],
        "glosses": [r["lemma"]],
        "pos": (f"sentence · {r['focus']}" if r["focus"] else "sentence · practical"),
        "gender": None,
        "rank": r["rank"],
        "kind_tag": r["kind"],
        "bank": _word_bank(c, it),
        "hint": " ".join(w[0] + "·" * (len(w) - 1) for w in it.split()),
        "length": len(it),
    }


def _onramp_pending(p, c):
    """The next step of a word mid-introduction, if any -- INTERLEAVED across the
    block, not one word to completion.

    Not SRS-scheduled: the ramp is a one-time introduction, and putting it in
    the review queue would spend the day's budget re-teaching words he's met.

    Order by step PROGRESSION first (meet < recognize < assemble), so a whole
    block is met before any word is recognized, and recognized before any is
    assembled -- the retrieval gap that back-to-back steps on one word don't give.
    Ordering by step (not updated_at) is immune to clock granularity: datetime('now')
    is only second-precise, so rapidly answered same-second steps would otherwise
    tie and hammer one word through its ramp. updated_at then item_key break ties
    within a step for a stable, deterministic cycle.
    """
    # `conj:` keys live in this table too (the paradigm meet) but resolve against
    # verb_form_cond, not `word` -- without this filter the lookup below misses
    # and the row is deleted as stale, silently un-teaching every paradigm.
    row = p.execute(
        "SELECT item_key, step FROM onramp WHERE step != 'done' "
        "AND item_key NOT LIKE 'conj:%' "
        f"ORDER BY {onramp.step_case_sql()}, updated_at, item_key "
        "LIMIT 1").fetchone()
    if not row:
        return None
    w = c.execute("SELECT * FROM word WHERE item_key=?", (row["item_key"],)).fetchone()
    if not w:
        p.execute("DELETE FROM onramp WHERE item_key=?", (row["item_key"],))
        p.commit()
        return None
    return row["step"], w


def _paradigm_key(lemma, mood, tense):
    return f"conj:{lemma}:{mood}:{tense}"


def _tense_label(mood, tense):
    """"presente", "passato prossimo"... from the ladder, not a second list.

    scheduler.TENSE_LADDER already carries the human name for every tense the
    drill can open. A local copy here would be a second source of truth that
    drifts the moment one is edited.
    """
    for m, t, _day, label in scheduler_mod.TENSE_LADDER:
        if (m, t) == (mood, tense):
            return label
    return f"{tense} {mood}"


def _paradigm_pending(p, c):
    """A verb+tense whose table he hasn't been shown yet.

    onramp.py's own first line: "without this, first exposure to a word IS a test
    you lose... brutal on day one." Conjugation cards were exactly that, and
    nobody noticed because the ramp only ever covered `produce_word`. Card 4 of
    day 1 was `essere · presente · io`, hint `s···`, for a form never taught:
    a guaranteed Again, then a 60-second relearning loop, ~12 times.

    A conjugation cell is not a word, so it doesn't get a word's 4-step ramp. You
    don't learn `sono` alone -- you learn `sono/sei/è/siamo/siete/sono` as one
    table, which is how every grammar and Conjugemos teaches it. So the unit
    taught is the PARADIGM, once per verb+tense, and the individual cells are
    then drilled from it.
    """
    row = p.execute(
        "SELECT item_key FROM onramp WHERE step != 'done' AND item_key LIKE 'conj:%' "
        "ORDER BY updated_at LIMIT 1").fetchone()
    if not row:
        return None
    _, lemma, mood, tense = row["item_key"].split(":")
    cells = c.execute(
        "SELECT person, num, form, condition, agrees FROM verb_form_cond WHERE lemma=? "
        "AND mood=? AND tense=? AND condition IS NULL "
        "ORDER BY CASE num WHEN 'singular' THEN 0 ELSE 1 END, person",
        (lemma, mood, tense)).fetchall()
    if not cells:
        # The tense was rebuilt out from under it. Drop the row rather than
        # serve an empty table.
        p.execute("DELETE FROM onramp WHERE item_key=?", (row["item_key"],))
        p.commit()
        return None
    w = c.execute("SELECT gloss FROM word WHERE lemma=?", (lemma,)).fetchone()
    return {
        "key": row["item_key"], "lemma": lemma, "mood": mood, "tense": tense,
        "gloss": w["gloss"] if w else "",
        "label": _tense_label(mood, tense),
        # The table he reads must be the table he'll be graded on.
        "cells": [{"person": r["person"], "num": r["num"],
                   "form": _gendered(r["form"], r["agrees"], _speaker(p)),
                   "who": PERSON_LABEL[(r["person"], r["num"])]} for r in cells],
    }


def _study_extras(c, item_key):
    """Example sentences + confusable-contrast note for the rich study screen.

    Best-effort: a content.db without the example/contrast tables (a minimal test
    fixture, or a deck built before this pipeline) yields empty, and the study
    screen degrades to the bare gloss it showed before. Examples come easiest-first
    (lowest max_rank) so the first ones he reads use only words he's met.
    """
    out = {"examples": [], "confusable": None}
    try:
        out["examples"] = [
            {"it": r["it"], "en": r["en"], "ts": r["target_start"], "te": r["target_end"]}
            for r in c.execute(
                "SELECT it, en, target_start, target_end FROM example "
                "WHERE item_key=? ORDER BY max_rank, id LIMIT 3", (item_key,)).fetchall()]
    except sqlite3.OperationalError:
        pass
    try:
        row = c.execute("SELECT note FROM contrast WHERE item_key=? LIMIT 1",
                        (item_key,)).fetchone()
        if row and row["note"]:
            out["confusable"] = row["note"]
    except sqlite3.OperationalError:
        pass
    return out


def _examples_for(c, item_key, need_span=False):
    """The word's examples (it, en, span), easiest-first. When need_span, prefer
    ones whose target is locatable so a cloze can actually blank it."""
    try:
        rows = c.execute(
            "SELECT it, en, target_start, target_end FROM example "
            "WHERE item_key=? ORDER BY max_rank, id", (item_key,)).fetchall()
    except sqlite3.OperationalError:
        return []
    return rows


def _locate_target(it, ts, te, lemma):
    """(start, end) of the target word in `it`: the pre-marked span if present,
    else the first token matching the lemma (accent-folded; prefix for an
    inflection like andato<-andare). None if it can't be found."""
    if ts is not None and te is not None and te > ts and te <= len(it):
        return ts, te
    lem = onramp.strip_accents(lemma.lower())
    stem = lem[:max(4, len(lem) - 2)]
    for m in re.finditer(r"[A-Za-zÀ-ÿ']+", it):
        tok = onramp.strip_accents(m.group().lower())
        if tok == lem or (len(lem) >= 4 and tok.startswith(stem)):
            return m.start(), m.end()
    return None


def _comprehend_options(c, w):
    """4 English options for the comprehend card: the correct gloss plus, for a
    blur-word, its CONFUSABLE siblings' glosses (so the card doubles as a contrast
    test), else rank-neighbours."""
    correct = w["gloss"]
    opts = []
    try:
        row = c.execute("SELECT members_json FROM contrast WHERE item_key=? LIMIT 1",
                        (w["item_key"],)).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        for lemma in json.loads(row["members_json"]):
            g = c.execute("SELECT gloss FROM word WHERE lemma=? LIMIT 1", (lemma,)).fetchone()
            if g and g["gloss"] and g["gloss"] != correct and g["gloss"] not in opts:
                opts.append(g["gloss"])
    if len(opts) < 3:
        opts += [d for d in onramp.distractors(c, w["item_key"], correct, n=3)
                 if d not in opts]
    opts = opts[:3] + [correct]
    random.shuffle(opts)
    return opts


def _comprehend_payload(card, w, c, p):
    exs = _examples_for(c, w["item_key"])
    ex = random.choice(exs) if exs else None
    return {
        "card_type": "comprehend", "card_id": card["id"],
        "lemma": w["lemma"], "rank": w["rank"],
        "context": ex["it"] if ex else None,
        "prompt": f"What does “{w['lemma']}” mean here?" if ex
                  else f"What does “{w['lemma']}” mean?",
        "options": _comprehend_options(c, w),
    }


def _apply_payload(card, w, c, p):
    """A cloze: an example with the target blanked, English shown, he types it."""
    for ex in _examples_for(c, w["item_key"], need_span=True):
        span = _locate_target(ex["it"], ex["target_start"], ex["target_end"], w["lemma"])
        if span:
            s, e = span
            return {
                "card_type": "apply", "card_id": card["id"],
                "lemma": w["lemma"], "rank": w["rank"],
                "before": ex["it"][:s], "after": ex["it"][e:],
                "answer_len": e - s, "en": ex["en"],
                "hint": ex["it"][s] + "·" * (e - s - 1),
            }
    # no blank-able example -> fall back to plain production from the gloss
    return {
        "card_type": "apply", "card_id": card["id"], "lemma": w["lemma"],
        "rank": w["rank"], "before": "", "after": "", "answer_len": len(w["lemma"]),
        "en": w["gloss"], "hint": w["lemma"][0] + "·" * (len(w["lemma"]) - 1),
    }


def _apply_target(c, item_key, lemma):
    """The exact surface form the apply cloze expects (the blanked token), or the
    lemma when there's no locatable example. Must match what _apply_payload blanks."""
    w = c.execute("SELECT lemma FROM word WHERE item_key=?", (item_key,)).fetchone()
    for ex in _examples_for(c, item_key, need_span=True):
        span = _locate_target(ex["it"], ex["target_start"], ex["target_end"], lemma)
        if span:
            return ex["it"][span[0]:span[1]]
    return lemma


def _mint_context_cards(p, c, item_key):
    """First time a word is produced, mint its depth-appropriate recurring context
    cards (comprehend/apply) so the deeper encounter recurs spaced. Best-effort:
    a bare deck (no word_depth/example tables) mints nothing -> unchanged."""
    try:
        row = c.execute("SELECT depth_band FROM word_depth WHERE item_key=?",
                        (item_key,)).fetchone()
    except sqlite3.OperationalError:
        return
    band = row["depth_band"] if row else None
    has_ex = bool(_examples_for(c, item_key))
    plan = scheduler_mod.card_plan(band, has_ex)
    now = dt.datetime.now(dt.UTC)
    for i, ctype in enumerate(plan):
        # staggered due so a deep word's context cards trickle in over the session
        # rather than hitting as a wall the moment he first produces it.
        due = (now + dt.timedelta(minutes=12 * (i + 1))).isoformat()
        p.execute("INSERT OR IGNORE INTO card (item_key, card_type, state, due) "
                  "VALUES (?,?,0,?)", (item_key, ctype, due))


def _onramp_payload(step, w, p, c):
    base = {
        "card_type": f"onramp_{step}",
        "item_key": w["item_key"],
        "lemma": w["lemma"],
        "gloss": w["gloss"],
        "glosses": json.loads(w["glosses_json"]),
        "gender": w["gender"],
        "pos": w["pos"],
        "ipa": w["ipa"],
        "rank": w["rank"],
        "step": step,
        "step_no": onramp.STEPS.index(step) + 1,
        "step_of": len(onramp.STEPS) - 1,
        "imported": _is_imported(p, w["item_key"]),
    }
    if step == "meet":
        # The encoding screen -- the "spend real time with the word" fix. Show it
        # in real sentences and, for a blur-word, how it differs from its
        # look-alikes. Absent for a bare deck -> the old gloss-only meet.
        base.update(_study_extras(c, w["item_key"]))
    elif step == "recognize":
        opts = onramp.distractors(c, w["item_key"], w["gloss"]) + [w["gloss"]]
        random.shuffle(opts)
        base["options"] = opts
    elif step == "assemble":
        base["tiles"] = onramp.tiles(w["lemma"])
    return base


def _resolve_card(c, card):
    """The content row for a card, or None if the deck no longer has it.

    One lookup for all three key formats, so a stale key is handled the same way
    everywhere -- the bug was that only ONE of three call sites checked.
    """
    t = card["card_type"]
    if t == "conjugate":
        return _conj_row(c, card["item_key"])
    if t == "produce_sentence":
        return _sentence_row(c, card["item_key"])
    return c.execute("SELECT * FROM word WHERE item_key=?", (card["item_key"],)).fetchone()


def _pick_next():
    """Due reviews first, then new words -- continuously, no daily cap. Pauses
    only at the block edge; 'done' means the deck is genuinely exhausted."""
    p, c = progress(), content()
    now = dt.datetime.now(dt.UTC).isoformat()

    # Asked once, before anything is taught. It has to come first: the very
    # first card can be an essere compound, and there is no honest way to render
    # `sono andat_` while we decide.
    if scheduler_mod.speaker_gender(p) is None:
        return None, None, "ask_gender"

    pending = _onramp_pending(p, c)
    if pending:
        return None, pending, "onramp"

    # Before ANY card is served -- including the unanswered-card path below.
    # _new_conjugation registers the paradigm and returns the cell in the same
    # call, so that cell is sitting there as state=0/due=NULL. If the paradigm
    # didn't come first the cell would be re-served on the next tick and he'd
    # meet the test before the table, which is the whole bug.
    par = _paradigm_pending(p, c)
    if par:
        return None, par, "paradigm"

    # An UNANSWERED card (state=0, due IS NULL) is invisible to BOTH paths: the
    # due query needs `due IS NOT NULL`, and the new-word scan skips anything
    # already in `seen`. So refreshing the page with a card on screen orphaned
    # it forever -- and drill.html calls /api/next on every load, so one refresh
    # cost one word, silently, starting with `essere` at rank #1. Re-serve it.
    pending = p.execute(
        "SELECT * FROM card WHERE state=0 AND due IS NULL ORDER BY id LIMIT 1"
    ).fetchone()
    if pending:
        row = _resolve_card(c, pending)
        if row is not None:
            return pending, row, "new"
        p.execute("DELETE FROM card WHERE id=?", (pending["id"],))   # stale content
        p.commit()

    # A word whose ramp is DONE but has no production card yet -> mint ONE (in
    # rank order) and serve it, BEFORE the review loop below. The new-word scan
    # further down also mints these, but it sits AFTER reviews, so whenever a
    # review is due (an Again card from any wrong answer is due immediately, so:
    # always, mid-session) the scan was starved -- a fully-taught word got no
    # card and 'seen'/'new today' froze at the last count. One at a time keeps the
    # single-unanswered-card invariant; _onramp_pending above still finishes the
    # rest of the block's ramp first, so the meet/recognize/assemble/produce
    # interleave holds.
    ramped = [r[0] for r in p.execute(
        "SELECT item_key FROM onramp WHERE step='done' AND item_key NOT LIKE 'conj:%' "
        "AND item_key NOT IN (SELECT item_key FROM card WHERE card_type='produce_word')"
    )]
    if ramped:
        marks = ",".join("?" * len(ramped))
        wr = c.execute(
            f"SELECT * FROM word WHERE item_key IN ({marks}) ORDER BY rank LIMIT 1",
            ramped).fetchone()
        if wr:
            cur = p.execute("INSERT INTO card (item_key, card_type, state) "
                            "VALUES (?, 'produce_word', 0)", (wr["item_key"],))
            p.commit()
            card = p.execute("SELECT * FROM card WHERE id=?", (cur.lastrowid,)).fetchone()
            return card, wr, "new"
        # onramp rows whose lemma a rebuild dropped -> retire them so they don't
        # loop here forever (mirrors the orphan quarantine elsewhere).
        p.executemany("DELETE FROM onramp WHERE item_key=?", [(k,) for k in ramped])
        p.commit()

    # No daily review cap. It used to hard-stop the day at REVIEW_BUDGET_PER_DAY
    # (500) so a missed-day spike didn't become a 2-hour session -- but at the
    # tighter cadence the cap BOUND every day, and worse, its backlog throttle
    # (see new_allowance) then choked new-word intake, so he learned far fewer
    # words. Nick's call: remove it -- on the days he has hours he wants to clear
    # the whole queue, and he can always just stop. Overdue reviews still come
    # back due; if he genuinely falls behind, his retention drops and
    # new_allowance throttles intake on THAT signal instead of on pile size.

    # The block edge. Checked AFTER the pending-card paths above -- a card
    # already on screen must never be stranded by a boundary landing on it --
    # and BEFORE any new work is chosen, so the edge is where he expects it.
    if scheduler_mod.block_full(p):
        return None, None, "block_done"

    # Loop, don't LIMIT 1. A single card whose lemma a rebuild dropped would
    # otherwise be re-picked forever as the oldest-due, fall through to the
    # new-word branch, and starve EVERY review permanently while the due counter
    # climbed. apply_review drops ~500 lemmas as normal workflow.
    for due in p.execute(
        "SELECT * FROM card WHERE due IS NOT NULL AND due <= ? ORDER BY due LIMIT 50",
        (now,),
    ).fetchall():
        row = _resolve_card(c, due)
        if row is not None:
            return due, row, "review"
        # Quarantine the orphan so it can't block the queue again, exactly as
        # _onramp_pending already does for its own stale rows.
        p.execute("UPDATE card SET due=NULL, state=9 WHERE id=?", (due["id"],))
        p.commit()

    row = p.execute(
        "SELECT new_introduced, conj_introduced, sent_introduced FROM day WHERE date=?",
        (today(),)).fetchone()
    introduced = row["new_introduced"] if row else 0
    conj_today = row["conj_introduced"] if row else 0
    sent_today = row["sent_introduced"] if row else 0
    # No daily new-word cap. This used to `return "done"` once introduced reached
    # new_allowance -- a hard wall that ended the day and stopped him practicing.
    # Nick's call: never stop him. New words now flow continuously; the accepted
    # cost is a heavier review load ("make the review more difficult"). The only
    # pause is the block edge above, which he chooses to take or push straight
    # past. "done" now means genuinely nothing left to serve (deck exhausted).
    # new_allowance is still recorded per answer as an advisory pace, not a gate.

    # Interleave: ~1 conjugation cell per 4 words, ~1 sentence per 5. Verbs are
    # useless without their forms and forms are useless without verbs, so the
    # pools advance together rather than one waiting on the other.
    #
    # A RATIO against each pool's own counter, not `introduced % 4`. The modulo
    # version worked only while `introduced` counted every card type. The moment
    # words got their own budget it counted words only -- so it stopped advancing
    # whenever a conjugation cell was served, `introduced % 4 == 3` stayed true,
    # and the same branch fired forever: a measured 370 conjugation cards and 3
    # words in one day. A ratio can't stick, because serving from a pool always
    # advances that pool's own count.
    #
    # These are ratios, not caps. Words are capped by the adaptive throttle; the
    # other pools ride the word budget, so 50 words/day yields ~12 conjugation
    # cells and ~10 sentences -- ~70 new cards, which is the trade he took.
    # (n+1)*4 <= introduced, not n*4 < introduced: the latter is true at
    # introduced=1 and would serve a conjugation cell as the SECOND card of day
    # one, before he has met four verbs. This fires at word 4, 8, 12 -- the same
    # rhythm the old `introduced % 4 == 3` had, without the shared counter that
    # made it stick.
    if (conj_today + 1) * 4 <= introduced:
        card, r, label = _new_conjugation(p, c)
        if card:
            # _new_conjugation registers the paradigm AND returns the cell in the
            # same call, so returning the cell here serves it COLD and the table
            # only appears on the next tick -- the exact bug, one screen later.
            # Serve the table instead; the cell is state=0/due=NULL and the
            # unanswered-card path above re-serves it once he's read it.
            par = _paradigm_pending(p, c)
            if par:
                return None, par, "paradigm"
            return card, r, ("new", label)

    # ...sentences only once a word has matured enough to earn one (see
    # _new_sentence), so this pool stays empty for the first ~2 weeks and the
    # ratio simply doesn't fire.
    if (sent_today + 1) * 5 <= introduced:
        card, r, _ = _new_sentence(p, c)
        if card:
            return card, r, "new_sentence"

    seen = {r[0] for r in p.execute("SELECT item_key FROM card WHERE card_type='produce_word'")}
    words = c.execute("SELECT * FROM word ORDER BY rank").fetchall()
    for idx, w in enumerate(words):
        if w["item_key"] in seen:
            continue
        # A brand-new word gets taught before it gets tested. Words he imported
        # from Duolingo skip the teaching and start at assemble -- he's met
        # them; re-teaching would spend the budget on his easiest words.
        ramp = p.execute(
            "SELECT step FROM onramp WHERE item_key=?", (w["item_key"],)).fetchone()
        if ramp is None:
            # Introduce a whole BLOCK at once, not just this word. We only reach
            # here when _onramp_pending found nothing pending, so the previous
            # block is finished -- start the next one. _onramp_pending then
            # interleaves the block's steps. No allowance cap on the block (the
            # daily new-word wall was removed); block after block flows until the
            # deck is exhausted, paused only at the block edge he chooses to take.
            room = scheduler_mod.ONRAMP_BLOCK
            first = None
            for w2 in words[idx:]:
                if room <= 0:
                    break
                if w2["item_key"] in seen:
                    continue
                if p.execute("SELECT 1 FROM onramp WHERE item_key=?",
                             (w2["item_key"],)).fetchone():
                    continue
                step2 = onramp.next_step(None, _is_imported(p, w2["item_key"]))
                p.execute("INSERT INTO onramp (item_key, step) VALUES (?,?)",
                          (w2["item_key"], step2))
                if first is None:
                    first = (step2, w2)
                room -= 1
            p.commit()
            return None, first, "onramp"
        if ramp["step"] != "done":
            return None, (ramp["step"], w), "onramp"

        cur = p.execute(
            "INSERT INTO card (item_key, card_type, state) VALUES (?, 'produce_word', 0)",
            (w["item_key"],),
        )
        p.commit()
        card = p.execute("SELECT * FROM card WHERE id=?", (cur.lastrowid,)).fetchone()
        return card, w, "new"

    card, r, label = _new_conjugation(p, c)
    if card:
        return card, r, ("new", label)
    return None, None, "done"


class RampStep(BaseModel):
    item_key: str
    correct: bool = True


class SpeakerGender(BaseModel):
    gender: str


@app.post("/api/speaker")
@_serialized
def api_speaker(s: SpeakerGender):
    """Answer the one question the app cannot avoid asking.

    Italian makes you declare your gender every time you say what you did.
    There's no neutral default -- there's only asking, or getting it wrong for
    half the people who use this.
    """
    try:
        scheduler_mod.set_speaker_gender(progress(), s.gender)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return api_next()


class ParadigmSeen(BaseModel):
    key: str


@app.post("/api/paradigm")
@_serialized
def api_paradigm(s: ParadigmSeen):
    """He's read the table. Stop showing it and start drilling its cells.

    One-way and one-time, like the word ramp: this is an introduction, not a
    review. Re-teaching a paradigm he's met would spend the day's budget on the
    thing he already looked at.
    """
    p = progress()
    n = p.execute(
        "UPDATE onramp SET step='done', updated_at=datetime('now') "
        "WHERE item_key=? AND item_key LIKE 'conj:%'", (s.key,)).rowcount
    p.commit()
    if not n:
        return JSONResponse({"error": "no such paradigm"}, status_code=404)
    return api_next()


@app.post("/api/onramp")
@_serialized
def api_onramp(s: RampStep):
    """Advance a word along the teaching ramp.

    A wrong RECOGNIZE answer repeats the step rather than advancing -- the ramp
    exists to make the link land, and waving him through a failed check would
    just move the failure to the SRS card a moment later.
    """
    p = progress()
    row = p.execute("SELECT step FROM onramp WHERE item_key=?", (s.item_key,)).fetchone()
    if not row:
        return JSONResponse({"error": "not on the ramp"}, status_code=404)
    if not s.correct:
        p.execute("UPDATE onramp SET updated_at=datetime('now') WHERE item_key=?",
                  (s.item_key,))
        p.commit()
        return {"step": row["step"], "repeated": True}
    nxt = onramp.next_step(row["step"], _is_imported(p, s.item_key))
    p.execute("UPDATE onramp SET step=?, updated_at=datetime('now') WHERE item_key=?",
              (nxt, s.item_key))
    p.commit()
    return {"step": nxt, "repeated": False}


@app.get("/api/next")
def api_next():
    card, w, kind = _pick_next()
    if kind == "onramp":
        step, word = w
        return {"kind": "learn", **_onramp_payload(step, word, progress(), content())}
    if kind == "ask_gender":
        return {"kind": "ask_gender"}
    if kind == "paradigm":
        return {"kind": "paradigm", **w}
    if kind == "block_done":
        return {"kind": "block_done",
                **scheduler_mod.block_summary(progress(), content()),
                **api_stats()}
    if card is None:
        # Why it's over matters. "Today's intake is spent" and "you've hit the
        # review cap and there are still 200 due" are different facts, and the
        # second one is the difference between him thinking he's finished and
        # him thinking he's failed.
        #
        # ...and WHEN it's over matters too. FSRS learning steps are 60s/600s,
        # so a card answered correctly is due again in TEN MINUTES -- not "later
        # today". The screen said "Fatto. Reviews return as they fall due" while
        # twenty cards were due in three minutes, with no countdown and no poll.
        # He closes the tab; those cards never get their second learning rep and
        # are overdue tomorrow. Tell him how long, and let the page come back.
        soonest = progress().execute(
            "SELECT MIN(due) d FROM card WHERE due IS NOT NULL").fetchone()
        wait = None
        if soonest and soonest["d"]:
            try:
                delta = (dt.datetime.fromisoformat(soonest["d"])
                         - dt.datetime.now(dt.UTC)).total_seconds()
                wait = max(0, int(delta))
            except ValueError:
                wait = None
        return {"kind": "done", "reason": kind, "next_due_in": wait, **api_stats()}

    if card["card_type"] == "produce_sentence":
        return {"kind": "new" if kind == "new_sentence" else "review",
                **_sentence_payload(card, w, content(), _speaker(progress()))}

    if card["card_type"] == "conjugate":
        label = kind[1] if isinstance(kind, tuple) else _conj_label(card["item_key"])
        # `state == 0` means never answered -- it IS new, however it reached us.
        # The tuple only marks the path _new_conjugation took, and now that every
        # cell waits behind its paradigm and returns via the unanswered-card
        # path, the tuple test called every first-ever conjugation card a
        # "Review". Ask the card, not the route.
        return {"kind": "new" if card["state"] == 0 else "review",
                "card_type": "conjugate",
                **_conj_payload(card, w, label, _speaker(progress()))}

    if card["card_type"] == "comprehend":
        return {"kind": "review", **_comprehend_payload(card, w, content(), progress())}
    if card["card_type"] == "apply":
        return {"kind": "review", **_apply_payload(card, w, content(), progress())}

    return {
        "kind": kind,
        "card_type": "produce_word",
        "card_id": card["id"],
        "prompt": w["gloss"],
        "glosses": json.loads(w["glosses_json"]),
        "pos": w["pos"],
        "gender": w["gender"],
        "rank": w["rank"],
        "hint": f"{w['lemma'][0]}{'·' * (len(w['lemma']) - 1)}",
        "length": len(w["lemma"]),
    }


class Answer(BaseModel):
    card_id: int
    answer: str
    used_hint: bool = False
    duration_ms: int | None = None


def _conj_label(item_key: str) -> str:
    parts = item_key.split(":")
    mood, tense = parts[2], parts[3]
    for m, t, _day, label in scheduler_mod.TENSE_LADDER:
        if (m, t) == (mood, tense):
            return label
    return f"{mood} {tense}"


def _teach_and_store(c, p, review_id: int, answer: str, target: str) -> list:
    """Diagnose WHY a wrong answer is wrong, STORE it, and RETURN teaching lines
    to show him now. Deterministic morphology lookup -- fast and local, so it
    runs synchronously on the answer path without breaking the instant/offline
    property (the async concern was the LLM residual, not this).

    Best-effort: diagnosis must never gate the study loop, so a failure lights
    the DIAGNOSIS_FAILING sentinel (surfaced in /api/alerts -- the signature
    silent-failure mode stays lit) and returns [], leaving grading untouched.
    Runs under the api_answer write lock, on the shared connections.
    """
    import diagnose
    sentinel = db.DATA_DIR / "DIAGNOSIS_FAILING"
    try:
        rows = diagnose.diagnose_sentence(answer, target, c)
        if rows:
            p.executemany(
                "INSERT INTO diagnosis (review_id, class, detail, token_pos) "
                "VALUES (?,?,?,?)",
                [(review_id, d["cls"], d.get("detail"), d.get("token_pos")) for d in rows],
            )
        sentinel.unlink(missing_ok=True)
        return diagnose.teach_lines(rows, c)
    except Exception as e:
        try:
            sentinel.write_text(
                dt.datetime.now(dt.UTC).isoformat() + "\n" + repr(e)[:200])
        except OSError:
            pass
        return []


@app.post("/api/answer")
@_serialized
def api_answer(a: Answer):
    p, c = progress(), content()
    card_row = p.execute("SELECT * FROM card WHERE id=?", (a.card_id,)).fetchone()
    if not card_row:
        return JSONResponse({"error": "no such card"}, status_code=404)

    if card_row["card_type"] == "produce_sentence":
        r = _sentence_row(c, card_row["item_key"])
        if not r:
            return JSONResponse({"error": "no such sentence"}, status_code=404)
        # Grade against the sentence SHE would say. `it_f` exists only for
        # first-person self-statements (gender_sentences.py); everywhere else
        # it's NULL and third-person agreement stays strictly graded, which is
        # what the sentence card is for.
        #
        # The masculine is already in sentence_alt, so both are always accepted
        # -- she is never reset, whichever she types.
        target, alts = _sentence_accepts(c, r, _speaker(p))
        glosses, gender = [r["lemma"]], None
    elif card_row["card_type"] == "conjugate":
        r = _conj_row(c, card_row["item_key"])
        if not r:
            return JSONResponse({"error": "no such form"}, status_code=404)
        # Teach HER form; accept HIS too. The card is graded against whichever
        # gender she chose, and the other one is an accepted alternate rather
        # than an error, because `sono andato` and `sono andata` are both
        # correct Italian -- only one of them is correct about HER.
        #
        # Accepting both is the safety property. Before this, a woman typing
        # `sono andata` got correct_typo -> Rating.Hard (her identity filed as a
        # misspelling) and the override button never rendered, because the card
        # "passed". She could not even contest it.
        target = _gendered(r["form"], r["agrees"], _speaker(p))
        other = _gendered(r["form"], r["agrees"], "m" if _speaker(p) == "f" else "f")
        alts = [other] if other != target else []
        glosses = [r["gloss"]]
        gender = None
    elif card_row["card_type"] == "comprehend":
        # Multiple choice: the answer is the gloss he picked, graded against the
        # right one. grade() gives an exact pick CORRECT and a wrong pick WRONG --
        # the MC options are distinct glosses, so typo tolerance never fires.
        w = c.execute("SELECT * FROM word WHERE item_key=?", (card_row["item_key"],)).fetchone()
        target, glosses, gender, alts = w["gloss"], json.loads(w["glosses_json"]), None, []
    elif card_row["card_type"] == "apply":
        # Cloze production: the blanked surface form is the answer; accept the
        # lemma too (using the word in context matters more than a perfect
        # conjugation, which the conjugate/sentence cards drill strictly).
        w = c.execute("SELECT * FROM word WHERE item_key=?", (card_row["item_key"],)).fetchone()
        target = _apply_target(c, card_row["item_key"], w["lemma"])
        alts = [w["lemma"]] if w["lemma"] != target else []
        glosses, gender = json.loads(w["glosses_json"]), w["gender"]
    else:
        w = c.execute("SELECT * FROM word WHERE item_key=?", (card_row["item_key"],)).fetchone()
        alts = [r[0] for r in c.execute("SELECT text FROM alternate WHERE word_id=?", (w["id"],))]
        target, glosses, gender = w["lemma"], json.loads(w["glosses_json"]), w["gender"]

    grader = grade_sentence if card_row['card_type'] == 'produce_sentence' else grade
    res = grader(a.answer, target, alternates=alts, lexicon=lexicon())
    fast = bool(a.duration_ms and a.duration_ms < 3000)
    # Fast->Easy only counts once the card has actually matured -- a just-learned
    # word is answered fast every time and shouldn't jump to an 11-day interval.
    mature = (card_row["stability"] or 0) >= MATURE_STABILITY_DAYS
    rating = rating_for(res.verdict, used_wordbank=a.used_hint, fast=fast,
                        error_count=res.error_count, mature=mature)

    fcard = row_to_card(card_row)
    before = json.dumps(fcard.to_dict())
    now = dt.datetime.now(dt.UTC)
    fcard, _ = FSRS.review_card(fcard, rating, review_datetime=now)
    vals = card_to_row(fcard)
    # A single-token sentence miss is graded Hard (keep the stability) but must
    # not be scheduled months out -- clamp it back to a few days. See near_miss_due.
    near_miss = (card_row["card_type"] == "produce_sentence" and not res.passed
                 and res.error_count == 1)
    vals["due"] = scheduler_mod.near_miss_due(vals["due"], now, near_miss)

    p.execute(
        "UPDATE card SET state=?, step=?, stability=?, difficulty=?, due=?, last_review=? WHERE id=?",
        (vals["state"], vals["step"], vals["stability"], vals["difficulty"],
         vals["due"], vals["last_review"], a.card_id),
    )
    cur = p.execute(
        "INSERT INTO review (card_id, rating, verdict, answer, duration_ms, used_wordbank, "
        "stability_after, card_before_json) VALUES (?,?,?,?,?,?,?,?)",
        (a.card_id, int(rating), res.verdict.value, a.answer, a.duration_ms,
         int(a.used_hint), vals["stability"], before),
    )
    # Teach WHY it was wrong, don't just re-drill it. For a wrong sentence or
    # conjugation, diagnose the error (auxiliary / gender-agreement / tense /
    # person / word / pronoun) synchronously -- it's a fast local lookup -- so
    # the graded screen can explain the miss AND it's stored for remediation.
    teach = []
    if (not res.passed and normalize(a.answer)
            and card_row["card_type"] in ("produce_sentence", "conjugate")):
        teach = _teach_and_store(c, p, cur.lastrowid, a.answer, target)
    # Word cards: a wrong but REAL word (the cosa/casa confusion the grader flags
    # WRONG_WORD, never a typo). The lesson is just what HE wrote means -- so
    # enrich the "you typed" line with it inline (see the UI) rather than a whole
    # teach panel that would only re-state the correction already on screen.
    typed_gloss = None
    if (card_row["card_type"] == "produce_word"
            and res.verdict == Verdict.WRONG_WORD and normalize(a.answer)):
        import diagnose
        # Resolve the meaning of what he typed -- a lemma (cosa -> "thing") OR a
        # conjugated verb form (vado -> "to go (form of andare)"), so a wrong verb
        # teaches too, not just a wrong noun.
        typed_gloss = diagnose.word_gloss(c, normalize(a.answer))
    # Only WORDS count against the word budget.
    #
    # This counted every new card, so the 50/day ceiling was 50 CARDS: ~12 went
    # to conjugation cells and ~8 to sentences, leaving ~30 words. Simulated over
    # the 48 days to Milan with real FSRS, that capped him at 1,536 words ever
    # shown and ~1,054 productive -- against a documented promise of 1,500-1,700.
    # The tax wasn't a decision, it was two `%` operators in _pick_next.
    #
    # Now the pools have their own budgets: 50 words + ~12 conjugation + ~8
    # sentences = ~70 new cards/day, which restores ~1,700 as reachable. Nick
    # took that trade explicitly, knowing it costs ~90-110 min/day by week 6.
    if card_row["state"] == 0:
        col = {"produce_word": "new_introduced",
               "conjugate": "conj_introduced",
               "produce_sentence": "sent_introduced"}.get(card_row["card_type"])
        if col:
            allowed, ret = new_allowance(p)
            p.execute(
                f"INSERT INTO day (date, {col}, allowance, retention) VALUES (?,1,?,?) "
                f"ON CONFLICT(date) DO UPDATE SET {col} = {col} + 1, "
                f"allowance=excluded.allowance, retention=excluded.retention",
                (today(), allowed, ret),
            )
        # First time he PRODUCES a word -> mint its depth-appropriate recurring
        # context cards so the deeper encounter comes back spaced ("context
        # recurs"). Adaptive: a concrete noun gets none, a verb/connector gets
        # comprehend (+apply if deep). Bare deck -> nothing (unchanged).
        if card_row["card_type"] == "produce_word":
            _mint_context_cards(p, c, card_row["item_key"])
    p.commit()

    return {
        "verdict": res.verdict.value,
        "passed": res.passed,
        "correction": res.correction,
        "note": res.note,
        "answer_was": target,
        "gender": gender,
        "glosses": glosses,
        "next_due_days": round((fcard.due - dt.datetime.now(dt.UTC)).total_seconds() / 86400, 2),
        # The UI plots this against MATURE_STABILITY_DAYS so the per-card state
        # and the headline "can produce" count read as one instrument.
        "stability": round(vals["stability"], 2) if vals["stability"] else None,
        # Why it was wrong, in plain language -- so a miss teaches, not just drills.
        "teach": teach,
        # The meaning of a wrong-but-real word he typed (cosa -> "thing"), shown
        # inline on the "you typed" line to clear the confusion without a
        # duplicate panel. None unless it was a wrong_word he confused.
        "typed_gloss": typed_gloss,
    }


class Override(BaseModel):
    card_id: int


@app.post("/api/block/next")
@_serialized
def api_block_next():
    """He finished a block and wants another. Moves the boundary forward.

    A POST, not a query param: it's a state change, and it has to persist. If the
    boundary lived in the page, a reload would reopen a block he already closed
    -- silently taking back the one thing this screen exists to give him.
    """
    scheduler_mod.ack_block(progress())
    return api_next()


@app.post("/api/override")
@_serialized
def api_override(o: Override):
    """'I was actually right' -- re-rate the last review as Good.

    Single-user app: he's the only one he could be cheating, and a grader that
    can't be overruled is a grader that gets rage-quit. The override is logged
    rather than hidden, so a later pass can mine what the grader keeps getting
    wrong.
    """
    p = progress()
    card_row = p.execute("SELECT * FROM card WHERE id=?", (o.card_id,)).fetchone()
    if not card_row:
        return JSONResponse({"error": "no such card"}, status_code=404)

    last = p.execute(
        "SELECT * FROM review WHERE card_id=? ORDER BY ts DESC LIMIT 1", (o.card_id,)
    ).fetchone()
    if not last:
        return JSONResponse({"error": "no review to override"}, status_code=400)
    if last["overridden"]:
        return JSONResponse({"error": "already overridden"}, status_code=400)

    from fsrs import Card, Rating

    # Rewind to the exact pre-review state, then re-fold with Good. Applying
    # Good on top of the penalised card instead would leave difficulty inflated
    # by the very review we're retracting.
    fcard = Card.from_dict(json.loads(last["card_before_json"]))
    fcard, _ = FSRS.review_card(fcard, Rating.Good, review_datetime=dt.datetime.now(dt.UTC))
    vals = card_to_row(fcard)

    p.execute(
        "UPDATE card SET state=?, step=?, stability=?, difficulty=?, due=?, last_review=? WHERE id=?",
        (vals["state"], vals["step"], vals["stability"], vals["difficulty"],
         vals["due"], vals["last_review"], o.card_id),
    )
    # Keep the grader's original verdict; the point of logging the override is
    # to preserve WHAT it got wrong. Re-fold the rating to Good, flag it.
    p.execute(
        "UPDATE review SET rating=?, stability_after=?, overridden=1 WHERE id=?",
        (int(Rating.Good), vals["stability"], last["id"]),
    )
    p.commit()
    return {"ok": True, "next_due_days": round(
        (fcard.due - dt.datetime.now(dt.UTC)).total_seconds() / 86400, 2)}


@app.get("/api/stats")
def api_stats():
    p = progress()
    allowed, ret = new_allowance(p)
    row = p.execute("SELECT new_introduced FROM day WHERE date=?", (today(),)).fetchone()
    now = dt.datetime.now(dt.UTC).isoformat()
    # EVERY card type, not just produce_word. _pick_next serves conjugation and
    # sentence cards too -- ~40% of what he's handed -- so a produce_word-only
    # count showed 360 while the queue held 600. He'd grind to the number, expect
    # "Fatto", and the drill would keep going. In an app whose own UI reads
    # "Measured, not scored", the measurement has to be the real one.
    due_n = p.execute(
        "SELECT COUNT(*) n FROM card WHERE due IS NOT NULL AND due<=?",
        (now,),
    ).fetchone()["n"]
    seen = p.execute("SELECT COUNT(*) n FROM card WHERE card_type='produce_word'").fetchone()["n"]
    total = content().execute("SELECT COUNT(*) n FROM word").fetchone()["n"]
    return {
        "total": total,
        # Directly measured, not a composite: cards whose FSRS stability has
        # actually passed the mature threshold.
        "productive": productive_count(p),
        "seen": seen,
        "due": due_n,
        "new_today": row["new_introduced"] if row else 0,
        "allowance": allowed,
        "retention": round(ret, 3) if ret is not None else None,
        "mature_days": MATURE_STABILITY_DAYS,
        # His recent error classes, surfaced so the diagnosis signal is visible
        # (not written to a table nothing reads). Empty until he makes mistakes.
        "weak_spots": remediation.weak_spots(p),
    }


class MilanAnswer(BaseModel):
    session: str
    en: str
    answer: str
    duration_ms: int | None = None


def _milan_sentence(c, en: str):
    return c.execute(
        "SELECT id, item_key, kind, it, it_f, en, focus FROM sentence WHERE en=?",
        (en,)).fetchone()


@app.get("/milan", response_class=HTMLResponse)
def milan_page(request: Request):
    return templates.TemplateResponse(request, "milan.html", {})


@app.post("/api/milan/start")
def api_milan_start():
    """Begin a cold test. The session id groups this run's results; nothing is
    written until he answers, so opening the page costs nothing."""
    total = len(milan_set.held_out_keys())
    # URL-safe session id (no '+'/':' that a query string would mangle): the id
    # travels as a query param on every /next and /summary call.
    session = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%f")
    return {"session": session, "total": total}


@app.get("/api/milan/next")
def api_milan_next(session: str):
    """The next held-out sentence he hasn't answered this session, or the
    readiness summary when the set is exhausted. Order is the committed key
    order, so a resumed session picks up where it left off."""
    c, p = content(), progress()
    answered = {r["sentence_key"] for r in p.execute(
        "SELECT sentence_key FROM milan_result WHERE session=?", (session,))}
    keys = sorted(milan_set.held_out_keys())
    for en in keys:
        if en not in answered:
            return {"en": en, "done": len(answered), "total": len(keys)}
    return {"finished": True, "readiness": milan_set.readiness(p, session)}


@app.get("/api/milan/summary")
def api_milan_summary(session: str):
    """Readiness for whatever's been answered this session -- used by 'Stop &
    score', which can fire before the set is exhausted."""
    return {"readiness": milan_set.readiness(progress(), session)}


@app.post("/api/milan/answer")
@_serialized
def api_milan_answer(m: MilanAnswer):
    """Grade a cold answer with the REAL grader and record it. No FSRS, no card
    state -- the Milan Set is a measurement, not a lesson, and it must never
    contaminate the deck it's measuring."""
    c, p = content(), progress()
    r = _milan_sentence(c, m.en)
    if not r:
        return JSONResponse({"error": "not a held-out sentence"}, status_code=404)
    target, alts = _sentence_accepts(c, r, _speaker(p) or "m")
    res = grade_sentence(m.answer, target, alternates=alts, lexicon=lexicon())
    milan_set.record_result(p, m.en, res.verdict.value, m.duration_ms, m.session)
    return {"passed": res.passed, "verdict": res.verdict.value,
            "clean": res.verdict.value in ("correct", "correct_accent"),
            "correct": target, "note": res.note}


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "drill.html", {"stats": api_stats()})
