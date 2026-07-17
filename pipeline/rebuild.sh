#!/usr/bin/env bash
# Rebuild content.db end-to-end, in the order that's actually correct.
#
# The order is not obvious and I got it wrong the first time: the review drops
# ghost lemmas and clitic artifacts (smetterla, saperlo, amicarsi), so running
# the verb steps BEFORE the review spends claude -p calls conjugating words that
# are about to be deleted, and inflates the completeness figure with junk verbs.
#
# Never touches progress.db.
#
#   ./rebuild.sh          full rebuild (~2.5h: the review and the sentences dominate)
#   ./rebuild.sh --fast   skip the LLM passes (deck will contain known junk)

set -euo pipefail
cd "$(dirname "$0")"

FAST=0
[[ "${1:-}" == "--fast" ]] && FAST=1

KAIKKI=raw/kaikki-it.jsonl
FREQ=raw/it_50k.txt
mkdir -p raw build

say() { printf '\n\033[1m== %s\033[0m\n' "$1"; }

say "1/6  sources"
# -C - matters: this file is 761MB and the connection does drop mid-way.
if [[ ! -s "$KAIKKI" ]] || [[ "$(stat -f%z "$KAIKKI")" -lt 761177438 ]]; then
  curl -fL -C - -o "$KAIKKI" \
    https://kaikki.org/dictionary/Italian/kaikki.org-dictionary-Italian.jsonl
else
  echo "  kaikki present ($(du -h "$KAIKKI" | cut -f1))"
fi
[[ -s "$FREQ" ]] || curl -fL -o "$FREQ" \
  https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/it/it_50k.txt
echo "  frequency present ($(wc -l < "$FREQ" | tr -d ' ') lines)"

say "2/6  index  (kaikki -> lemmatizer + dictionary + accent arbiter)"
python3 src/kaikki_index.py

say "3/6  merge  (fold accents, resolve lemmas -> 3200 candidates)"
python3 src/merge.py

if [[ $FAST -eq 0 ]]; then
  say "4/6  review (claude -p over all 3200 — SLOW, ~75 min)"
  python3 src/review_deck.py

  say "5/6  apply  (drop + regloss + re-rank -> top 2500 survivors)"
  # The import runs BEFORE the trim, against the full 3200 candidate pool, so
  # words he already knows can be resolved and then exempted from the cutoff.
  # After the trim it's too late -- they're already gone.
  if [[ -f ../data/duolingo-297.txt ]]; then
    python3 src/import_known.py ../data/duolingo-297.txt
  fi
  python3 src/apply_review.py
  # ...and re-add the ones the cutoff still excluded (gelateria #14071 etc),
  # then re-import so they resolve into known_import.
  if [[ -f ../data/duolingo-297.txt ]]; then
    python3 src/extend_deck.py ../data/duolingo-297.txt
    python3 src/import_known.py ../data/duolingo-297.txt
  fi
else
  echo; echo "  --fast: SKIPPING review+apply. The deck will contain ghost lemmas"
  echo "  (amicarsi<-amico, testare<-testa), participles hijacking counts, and"
  echo "  'Used as a copula. to be' at rank 1. Fine for a smoke test, not for study."
fi

# Deterministic, and it runs even under --fast: it's a regex and a join, not an
# LLM pass, and leaving it out ships cards whose prompt names their own answer
# ("beautiful, pretty (feminine of bello)"). Must precede the verb steps and the
# sentences so nothing downstream is built for a word that's about to go.
python3 src/drop_inflections.py

say "6/6  verbs  (conjugation, auxiliary, composition, verification)"
# Order is load-bearing: conjugation creates the tables; fill_participles and
# verify_aux only FILL gaps kaikki left; compose needs both settled before it
# builds the passato prossimo.
#
# extract_aux FIRST -- conjugation.py reads build/aux_wiktionary.json, and if
# it's absent or stale every compound tense in the deck is built on the wrong
# auxiliary. It used to be an inline one-liner that did `aux_map[word] = ...`,
# which kept the LAST etymology and taught "ho partito" at rank 70.
python3 src/extract_aux.py
python3 src/conjugation.py
if [[ $FAST -eq 0 ]]; then
  python3 src/fill_participles.py     # ~10 verbs kaikki never linked (morire -> morto)
  python3 src/verify_aux.py           # adjudicate essere/avere where tags can't
fi
# Adjudications BEFORE compose: they correct the auxiliary, and compose reads it.
# Applying them after leaves piacere's perfect uncomposed (it was still 'both').
python3 src/apply_adjudications.py
python3 src/compose.py                # passato prossimo = aux + participle (+agreement)
python3 src/apply_adjudications.py    # again: verb_form_cond is rebuilt by compose
if [[ $FAST -eq 0 ]]; then
  python3 src/verify_verbs.py
  python3 src/verify_gender.py        # gender must match the SENSE in the gloss
fi
# AFTER verify_gender: fix_nouns reads its decisions (a gender it cleared is a
# decision, not a gap) and finishes the job it started -- verify_gender detects
# common-gender nouns and then drops them (`if want == "both": continue`).
# Re-files POS too, so it must precede anything joining on item_key.
python3 src/fix_nouns.py              # gender/plural/POS: il-la collega, le ossa
python3 src/apply_adjudications.py    # replay ALL decisions incl. noun_adjudicated
python3 src/mark_carriers.py          # parlare/credere/dormire carry the regular patterns
# Hand-adjudicated defects an audit found by READING the Italian -- piacere
# (#56) filed as a noun, `ghiacciare` glossed as the noun `ice`, a sentence
# that reads as obscene out of context. Nothing to derive; a rebuild would
# bring every one of them back.
# BEFORE build_alternates: the POS re-files (piacere noun->verb, grande
# adv->adj) change which words collide, and build_alternates groups by POS.
python3 src/fix_content_debt.py
python3 src/build_alternates.py       # qui/qua must not mark each other wrong
# ...and AGAIN after it. build_alternates REGENERATES the alternate table from
# scratch, so it re-adds colpito->battuto ("beaten" is not "shot") every time.
# Same shape as apply_adjudications above, same reason, and a test caught it.
python3 src/fix_content_debt.py

if [[ $FAST -eq 0 ]]; then
  say "7/7  sentences (practical + grammar, i+1 constrained — SLOW: ~60 min)"
  python3 src/sentences.py            # generate, 4 parallel claude -p workers
  python3 src/load_sentences.py       # AUDIT against i+1, then load
  # AFTER load_sentences: it DELETEs and reloads the sentence table, so the
  # feminine readings have to be regenerated on top. Same shape as
  # apply_adjudications. Skips itself (loudly) with no `claude` on PATH rather
  # than killing the rebuild.
  python3 src/gender_sentences.py    # so a woman isn't told she's wrong about herself
  # The dominant friction: ~1 sentence card in 3-4 rejected a CORRECT answer.
  # Enumerates what's right (tu/Lei/voi, dropped possessives, bisogna vs
  # dobbiamo) rather than loosening the grader. Cached; skips itself loudly
  # with no `claude` on PATH.
  python3 src/widen_alternates.py    # accept every correct answer, not just one
fi

# The word-in-context learning layer: example sentences (both languages, target
# marked), confusable-contrast notes, and the per-word depth signal. Built AFTER
# the deck settles so ranks/POS are final. Corpus tiers are free; the LLM tiers
# fill only the measured coverage gap and are FAST-gated.
say "8/8  examples + contrast + depth (word-in-context layer)"
python3 src/examples_kaikki.py         # free: re-parse kaikki example sentences
python3 src/examples_tatoeba.py        # free: mine Tatoeba EN-IT (downloads once)
if [[ $FAST -eq 0 ]]; then
  python3 src/examples_llm.py          # LLM fill ONLY the gap (measured ~175 words)
fi
python3 src/load_examples.py           # AUDIT (i+1) + load all example tiers
if [[ $FAST -eq 0 ]]; then
  python3 src/contrast.py              # confusable-contrast notes (claude -p, cached)
fi
python3 src/depth.py                   # adaptive-depth signal (reads contrast)

say "done"
python3 - <<'PY'
import sqlite3, pathlib
db = pathlib.Path(__file__).resolve().parent.parent / "data" / "content.db"
c = sqlite3.connect(db); c.row_factory = sqlite3.Row
q = lambda s: c.execute(s).fetchone()[0]
print(f"  words       {q('SELECT COUNT(*) FROM word')}")
print(f"  lexicon     {q('SELECT COUNT(*) FROM lexicon')}   (the grader's cosa/casa arbiter)")
print(f"  verbs       {q('SELECT COUNT(*) FROM verb')}")
print(f"  verb_forms  {q('SELECT COUNT(*) FROM verb_form')}")
try:
    n = q("SELECT COUNT(*) FROM verb_verify WHERE verdict='CONFLICT'")
    if n:
        print(f"\n  {n} conflicts need YOUR call:")
        print("    sqlite3 data/content.db \"SELECT * FROM verb_verify WHERE verdict='CONFLICT'\"")
except sqlite3.OperationalError:
    pass
print("\n  restart the app to pick it up (or don't — it watches the inode):")
print("    launchctl kickstart -k gui/$(id -u)/com.nick.italiano")
PY
