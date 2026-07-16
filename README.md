# Italiano

A production-biased Italian trainer. Built for one user, one deadline: Milan, ~7 weeks.

## Why this exists

Duolingo doesn't waste your time by making you review. It wastes it by reviewing
**words you already know**, on a schedule tuned for engagement rather than your
forgetting curve. And testing out of a unit after lesson 1 gets you words you can
*read* — recognition, not production. The gap between "I know 300 words" and
"I can say 300 words" is the thing this fixes.

So the promise is not *less review*. Review **is** retention; there's no version
of 50 words/day that costs less than ~90–110 min/day by week 6 (measured by
simulation against real FSRS, not estimated). The promise is **zero wasted
review**, biased hard toward EN→IT, because that's the direction Milan taxes.

## Layout

```
pipeline/   one-time batch -> content.db   (PURE STDLIB — no venv, no deps)
app/        FastAPI + Jinja2 + sqlite3     (own venv; serves on :8780)
data/
  content.db    regenerable, read-only at runtime
  progress.db   PRECIOUS -- your SRS state. Never regenerated. Back this up.
```

The pipeline has **no dependencies at all** — it runs on system `python3`. That
wasn't the plan (spaCy was), and it's worth knowing why: kaikki's `form_of`
links turned out to be a complete, deterministic, Wiktionary-quality
inflection→lemma map, which beat spaCy's bare-token lemmatization outright
(spaCy flagged 8.4% of the top 2500 as suspect, including `vado` at rank 297).
Dropping it removed a dependency, a ~400MB ML stack, and a non-commercial
licence in one move.

The two-database split is load-bearing, not tidiness. Cards in `progress.db`
reference content by a **stable string key** (`word:andare:verb`), never an
integer id — so the pipeline can drop and rebuild `content.db` at any time
without silently rewiring weeks of SRS state onto the wrong words. There's a
test for exactly this (`test_pipeline_rebuild_cannot_touch_progress`).

`merge.py` unlinks and recreates `content.db`, which has a nasty consequence the
app has to defend against: a cached connection stays pinned to the *deleted*
inode and keeps serving the old deck — no error, no crash, just silently stale
content for as long as the service happens to be up. This bit for real (a fixed
gloss kept showing its old text until the server was bounced). `main.content()`
watches the inode and reconnects, so a rebuild takes effect without a restart.
Test: `test_content_rebuild_is_picked_up_without_restart`.

## Running

Both agents are installed and loaded. `http://localhost:8780` — bookmark it.

| agent | what |
|---|---|
| `com.nick.italiano` | the app. `RunAtLoad` + `KeepAlive` + `ThrottleInterval 10` |
| `com.nick.italiano-backup` | hourly `progress.db` snapshot, verified |

Always-on by design. If studying requires a terminal, it won't happen in week
five. Port 8780 clears :4000 (llm-gateway), the 8766–8772 Ambient block, and
:11434 (ollama). Loopback only — there's no auth, so it must never be reachable
off the machine.

```bash
launchctl kickstart -k gui/$(id -u)/com.nick.italiano   # reload after changes
tail -f ~/Library/Logs/Italiano/app.err.log
launchctl unload ~/Library/LaunchAgents/com.nick.italiano.plist   # stop for good
```

## Can it lose your progress?

No — and that's tested by attacking it, not by reasoning about it.

`progress.db` runs **WAL + synchronous=FULL**, so a committed answer is fsynced
before the HTTP response returns. Verified live: answered 6 cards, `kill -9`'d
the server mid-session with no chance to close the database, and all 6 survived
the restart. Power loss behaves the same way.

`content.db` is regenerable in a couple of hours. `progress.db` is **not
regenerable at all** — it's weeks of measured retention with no source to
rebuild it from. So it also gets **hourly snapshots** to `data/backups/`, kept
14 days, each one verified against the live database.

**To restore, copy one file:**

```bash
launchctl unload ~/Library/LaunchAgents/com.nick.italiano.plist
cp data/backups/progress-YYYY-MM-DD_HHMMSS.db data/progress.db
launchctl load ~/Library/LaunchAgents/com.nick.italiano.plist
```

Verified end-to-end: `progress.db` was overwritten with garbage until SQLite
refused it ("file is not a database"), one snapshot copied back, everything
recovered with `integrity_check: ok`.

Three details in `backup.py` that each look optional and aren't:

- **The snapshot uses SQLite's online backup API, not `cp`.** Copying a live WAL
  database can catch a torn state — the `.db` without its `-wal` — and produce a
  snapshot that restores to garbage.
- **`journal_mode=DELETE` is set AFTER the backup call, not before.** `backup()`
  copies the source's journal mode over the destination, so setting it first is
  silently undone and the snapshot grows `-wal`/`-shm` sidecars. Then copying
  "the backup" (the `.db` alone) restores a partial database — one you'd trust.
- **`verify` checks row counts against live, not just `integrity_check`.** A
  zero-row database passes an integrity check happily, and a backup that
  restores cleanly to nothing is worse than no backup at all.

### What happens when things break

| failure | behaviour | verified |
|---|---|---|
| app crashes / `kill -9` | launchd restarts it in ~10s | yes — pid changed, health OK |
| crash mid-review | committed answers all survive | yes — 6/6 after `kill -9` |
| reboot | both agents come back at login | `RunAtLoad` on both |
| `progress.db` destroyed | restore one snapshot | yes — garbage → full recovery |
| `content.db` missing | **503 with a page telling you what to run** — no crash loop, progress untouched | yes |
| backup while drilling | fine, WAL allows a concurrent reader | yes — 15 drills, 0 errors |
| import before first app start | complete `progress.db` | yes — the bug that made backups fail |

## Rebuilding content

```bash
cd pipeline
./rebuild.sh              # everything, correct order, ~80 min
./rebuild.sh --fast       # skip the LLM passes (deck will contain known junk)
```

The order is not obvious and I got it wrong the first time, which is why it's a
script rather than a list you're trusted to re-derive: `apply_review.py` must run
*before* the verb steps. The review drops ghost lemmas and clitic artifacts
(`smetterla`, `saperlo`, `amicarsi`), so verifying verbs first spends `claude -p`
calls conjugating words that are about to be deleted — and inflates the
completeness figure with junk verbs.

The steps, if you need them individually:

| step | what | time |
|---|---|---|
| `kaikki_index.py` | 761MB → `build/kaikki.pkl` — lemmatizer + dictionary + accent arbiter | ~90s |
| `merge.py` | fold accents, resolve lemmas → 3200 candidates | ~30s |
| `review_deck.py` | `claude -p` over all 3200 | **~75 min** |
| `apply_review.py` | drop + regloss + re-rank → top 2500 survivors | instant |
| `drop_inflections.py` | drop cards whose gloss names their own answer, re-rank | instant |
| `extract_aux.py` | essere/avere per verb, **first etymology wins** | ~60s |
| `conjugation.py` | `verb` + `verb_form` from kaikki | ~20s |
| `verify_verbs.py` | independent `claude -p` check of the irregulars | ~12 min |

Use `rebuild.sh` rather than running these by hand. The order is load-bearing in
ways that fail *silently*: `apply_adjudications.py` has to run both **before**
compose (it fixes the auxiliary, which compose reads) and **after** it (compose
rebuilds `verb_form_cond` from scratch, discarding the corrections). Run it once
and `divorziare` and `piacere` quietly revert to the kaikki defaults, which is
exactly what happened, twice.

`-C -` on the kaikki download matters: it's 761MB and the connection does drop.

The deck is built to **3200** and trimmed to 2500 *after* review, because the
review drops ~15%. Trimming first would leave you with 2500 cards of which ~375
are junk.

**`review_deck.py` is not optional polish.** The deterministic half gets
morphology right but cannot make semantic judgments, and the residue it leaves
is bad in a specific way: a rare reading hijacks a common word's frequency.
Without the review, rank #1 is `essere` glossed *"Used as a copula. to be"*,
`ha` is the interjection "ah!" at #9, and ghost lemmas (`amicarsi` stealing
`amico`'s count, `testare` stealing `testa`'s) sit in your top 500. Every drop
and regloss is recorded in the `review_log` table — nothing is silently deleted.

`apply_review.py` matches on **lemma**, not rank, so re-running `merge.py` after
a review is safe.

Nothing in the pipeline touches `progress.db`.

## Importing what you already know

```bash
python3 pipeline/src/import_known.py your-duolingo-words.txt
```

Takes whatever you can get out of Duolingo: one word per line, `il caffè`,
`donna, woman`, dropped accents, inflected forms. Resolves `vado`→`andare`,
`perche`→`perché`, strips articles including elided ones (`l'acqua`), and prints
what didn't match.

**Imported means MET, not MASTERED**, and the distinction is load-bearing. Those
words came from doing lesson 1 and testing out, which produces words you can
*read* — recognition, not production, which is the exact gap this app exists to
close. So they skip the teaching steps and go straight to production testing.
Produce them and FSRS matures them in two or three reps for almost nothing; fail
and they join the normal queue. Marking them mastered would hand long intervals
to precisely the words you half-know — your highest-value words — and you'd never
drill them.

## How a new word is taught

Without a ramp, first exposure to a word IS a test you lose. That's defensible
pedagogy (errorful generation beats studying-first) but it's brutal on day one
when it happens fifty times consecutively, and day one is when you quit.

So each new word walks a four-step ladder once, ~20 seconds, then enters the SRS
at production and never walks it again:

| step | what | why |
|---|---|---|
| **Meet** | `caffè (m) — coffee`, IPA | first exposure isn't a test |
| **Recognize** | `caffè` → 4-way choice of English | cheap check the link landed |
| **Assemble** | `coffee` → tap `c·a·f·f·è` tiles | a real rep, with support |
| **Produce** | `coffee` → type it | the actual skill |

The distractors are same-POS and nearby-frequency so you can't win by
elimination; the tiles carry decoys so the count doesn't leak the length; a wrong
Recognize repeats the step rather than waving you through. The ramp is **not
scheduled** — it's an introduction, not review, and putting it in the SRS queue
would spend the day's budget re-teaching.

## Sentences

Two pools, tagged and interleaved, unlocked per-word once that word's production
card passes 14 days' stability (a sentence before then tests the word AND the
sentence, and fails you for the wrong reason):

- **practical** — what Milan taxes. *"Cosa posso fare per lei?"*
- **grammar** — exists to exercise one structure, named in `focus`.
  *"Sono andato io, ma non ho potuto."* — essere and avere in one line.

**The i+1 constraint is the whole trick.** A sentence for the word at rank N may
only use words at rank ≤ N (+250 slack), so it's parseable when you meet it —
the deck is frequency-ordered, so by then you've met everything more common.
Without it the generator writes *"vorrei prenotare un tavolo per stasera"* for
`volere` at rank 8, and the card tests four unknown words while pretending to
teach one.

`load_sentences.py` **audits** this rather than trusting it, and the audit bites:
that exact sentence is rejected with `prenotare(#2421), tavolo(#873),
stasera(#294)`. Three things it has to get right or it rejects good Italian:
apostrophes split (`l'ho` → `l`+`ho`), clitics strip (`farlo` → `fare`), and
function words are exempt via kaikki's own list rather than a hand-written one
(`altro` and `mio` are obviously known, obviously not drillable, and have no rank).

Sentences are graded **token by token**, not as one string. Running the word
grader over a whole sentence forgives `sono andata io` for `sono andato io` as a
typo — one edit, and the full string isn't in the lexicon. That's a gender
agreement error, i.e. the thing the card exists to catch. There's a test that
asserts the naive path would have passed it.

## Tests

```bash
cd app && .venv/bin/python -m pytest -q
```

The grader and the throttle are behaviour-bearing, so both have frozen evals
rather than smoke tests. The cases worth knowing about:

- `cosa` → `casa` must **fail**. Distance 1, but crediting it teaches the
  confusion. Same for `caro`/`cara`, `sonno`/`sono`, `anno`/`hanno`.
- `caffe` → `caffè` must **pass**. Accents are spelling; you're optimizing to
  talk. Fighting you over a grave every day is how this app gets abandoned.
- A lapsed card must stop counting as mature, or the throttle opens exactly
  when it should close.

## Design decisions worth not re-litigating

**Accents forgiven, typos forgiven, wrong words not.** A blanket Levenshtein≤2
is actively harmful in Italian. The grader only forgives a near-miss if the
answer isn't itself a real Italian word — `lexicon` (every word Wiktionary knows)
is the arbiter. Damerau, not plain Levenshtein: transposition is the most common
typo and shouldn't cost double a dropped letter.

**50/day is a ceiling, never a quota.** The throttle scales intake by *measured*
retention on mature cards only. Including new cards would make it chase its own
tail: more intake → more new-card failures → throttle down → retention recovers →
more intake.

**The headline number is measured, not scored.** "Words you can produce: 412" =
cards whose FSRS stability actually passed 7 days. Not XP, not a streak, not a
composite index.

**kaikki does three jobs** — lemmatizer (`form_of` links), dictionary, and accent
arbiter. spaCy was in the original plan and got dropped: bare-token lemmatization
flagged 8.4% of the top 2500 (including `vado` at rank 297), and Wiktionary's
inflection data is deterministic where a model is guessing.

**The accent fold threshold is measured, not chosen.** The corpus stores `piu`
and `più` as separate entries with ~50/50 counts, so accented words rank at half
strength and burn two slots.

The obvious rule — "fold only if the unaccented form isn't a real word" — fails
in *both* directions, which is why it isn't the rule. `perche` **is** real (the
plural of `perca`, a perch) and `papa` **is** real (pope), so it refuses to fold
two of the most common words in Italian. Meanwhile it can't see that `pero`
(pear tree) at 28k occurrences is obviously `però`.

So `diagnose_accents.py` measured the actual distribution instead. When a corpus
drops accents at random, both spellings land at roughly equal counts — and that
fingerprint is sharp. Across 409 collisions, every real artifact sits in
**0.70–1.37**:

    pero/però 0.70 · caffe/caffè 0.94 · citta/città 1.00 · perche/perché 1.17

while every genuine homograph pair starts at **2.89**:

    e/è 2.89 · li/lì 2.99 · si/sì 3.16 · ne/né 26 · la/là 89 · da/dà 99

The gap between 1.37 and 2.89 is empty, so the threshold sits at 2.0 in dead
space with margin both ways. 702 folds; `perché` recovered its full 906,849 and
moved to rank 19. Re-run `diagnose_accents.py` if you ever change corpus — the
number is only as good as the distribution it was measured on.

## The auxiliary table: the plan's premise was wrong

Worth recording, because it changes what this project *is*.

The plan held that essere/avere selection in the passato prossimo (*ho parlato*
vs *sono andato*) was unserved by every option — the crown jewel that justified
building at all. The evidence looked strong: `mlconjug3` emits Italian compound
tenses as bare participles with no auxiliary at all; `verbecc` picks the
auxiliary from a **hardcoded 15-verb list** against a 7,839-verb database and so
confidently emits *"ho tornato"* and *"ho piaciuto"*; and the best Anki
conjugation deck (KOFI, 3,043 cards) excludes compound tenses outright.

All true, and all beside the point. **Wiktionary has it for 12,870 verbs**,
explicitly tagged — inside the same kaikki dump we already download for glosses:

    parlare → avére  [auxiliary]
    andare  → èssere [auxiliary]
    piacere → èssere [auxiliary]
    tornare → èssere [auxiliary, intransitive] + avére [auxiliary, transitive]

The research's strongest objection was that for ~20 verbs the auxiliary isn't a
property of the lemma at all (*ho passato l'esame* vs *sono passato di là*), so
no lemma-keyed list could ever be fully correct. That was directionally right and
numerically off by 40×: there are **815** such verbs, and Wiktionary tags every
one with its condition. It even gets the modals right (*sono potuto andare* vs
*ho potuto mangiare*).

So Stage 3 is extraction, not construction (`build/aux_wiktionary.json`, 12,585
verbs). Keep the two-source verification from the plan — Wiktionary vs an
independent `claude -p` pass, disagreements surfaced rather than auto-resolved —
but understand it's now *verifying a strong source*, not adjudicating two weak
ones.

**What this app's edge actually is**, now that the auxiliary data is free: a
grader that forgives accents but won't credit `cosa` for `casa`; a throttle
driven by measured retention; and an interface worth opening at 7am on a train.
Those are real. None of them are "this doesn't exist anywhere."

### Verification: which way the arrow points

`verify_verbs.py` re-derives the irregular paradigms independently and reconciles
against kaikki. Present-tense completeness on in-deck irregulars went **86% →
99%** (221/256 → 254/256): 1,346 cells agreed, 104 gaps filled, 14 conflicts.

The direction is the whole design. **kaikki is the strong source; the LLM is the
check.** Gaps get filled because kaikki has no opinion there — nothing is being
overruled. Conflicts are written to `verb_verify` and surfaced, never
auto-applied. That isn't caution for its own sake; the conflicts show why:

    esserci  1s   kaikki="ci sono"   claude="sono"      <- kaikki RIGHT
    esserci  3s   kaikki="c'è"       claude="è"         <- kaikki RIGHT

`esserci` is "to be there" and the `ci` is part of the verb. The check was told
to strip clitics from reflexives and over-applied it. Auto-resolving in the
LLM's favour would have destroyed `c'è` — one of the most common constructions in
Italian — to fix a hole that didn't exist.

It does catch real Wiktionary errors, though:

    divorziare 1p  kaikki="divorzio"  claude="divorziamo"   <- kaikki WRONG (that's 1sg)
    spallare   3p  kaikki="spallino"  claude="spallano"     <- kaikki gave a subjunctive

and some conflicts are neither wrong: `soddisfare` genuinely has two accepted
paradigms (`soddisfaccio` / `soddisfo`). Adjudicate from `verb_verify`; don't
assume either side.

The 104 filled cells are **single-source** (LLM only) and carry a weaker
guarantee than the 1,346 two-source agreements. They're recorded as `filled` in
`verb_verify` so that distinction stays visible rather than dissolving into the
same table as everything else.

## Known limits

- **Corpus register.** OpenSubtitles is spoken Italian, which is the right
  register — but it's *movie* dialogue, so it over-weights drama/crime vocabulary
  and profanity relative to ordering a coffee.
- **`stato` and friends.** A word that's both a lemma and an inflected form
  (`stato` = "state" the noun, and the participle of `essere`) credits its whole
  corpus count to the lemma reading, inflating its rank. Genuine ambiguity;
  unresolvable without context.
- **FSRS runs on default parameters.** The optimizer needs ~1k reviews to beat
  them, which won't happen in 7 weeks. Default FSRS still beats SM-2, but by
  less than the marketing implies.

## Licenses

Single-user local app, so all of this is fine — but it matters if ever distributed:
hermitdave CC BY-SA 3.0 · kaikki/Wiktionary CC BY-SA 4.0. The GPL-2.0 verbecc
data and the non-commercial spaCy model are both **no longer used** — kaikki
replaced them, which incidentally left the licence position much cleaner.
