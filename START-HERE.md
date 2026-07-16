# Italiano — everything you need

**Open `http://localhost:8780`. Bookmark it. That's the whole thing.**

Both launchd agents are installed and running. It comes back after a reboot and
after a crash. Nothing to start.

---

## What it is

An EN→IT **production** drill. You see English, you type Italian. That direction
is the entire point: your 297 Duolingo words are recognition-level (lesson 1,
then test out), so you can *read* them. Milan will ask you to *say* them.

The promise is **not** less review — review IS retention, and there's no version
of 50 words/day that costs under ~90–110 min by week 6. The promise is **zero wasted
review**: every minute goes to a word you're about to forget, not one you know.

## What's in it

| | |
|---|---|
| 2,524 words | frequency-ranked from spoken Italian (OpenSubtitles), reviewed |
| 1,302 sentences | 597 practical + 705 grammar, unlocked per word |
| 329,975 verb forms | 670 verbs with the passato prossimo composed; 207 drilled (204 irregular + parlare/credere/dormire, which carry the regular patterns) |
| 232 of your words | imported from Duolingo, marked MET (41 rescued into the deck) |

## A card, start to finish

A new word is **taught before it's tested** — 4 steps, ~20 seconds, once:

**Meet** (`caffè (m) · coffee · /kafˈfɛ/`) → **Recognize** (4-way choice) →
**Assemble** (tap `c·a·f·f·è`) → **Produce** (type it).

Then it's in the SRS forever and never walks the ramp again. Your 232 Duolingo
words skip Meet and Recognize — you've met them — but still get production-tested.
If you can produce them they mature in 2–3 reps and cost you nothing.

**Keys:** `Enter` checks / advances · `⌥H` hint · `Backspace` undoes a tile ·
accent buttons above the keyboard.

## What the grader does and doesn't forgive

| you type | for | result |
|---|---|---|
| `caffe` | caffè | **pass** — accents are spelling; you're optimizing to talk |
| `vorrrei` | vorrei | **pass** — typo, shows you the spelling |
| `vedree` | vedere | **pass** — transposition is one edit, not two |
| `cosa` | casa | **fail** — *"'cosa' is a word, but not this one"* |
| `sono andata io` | sono andato io | **fail** — agreement, not a typo |

That last pair is the design. `cosa`/`casa` is one edit apart; crediting it would
teach you the confusion. A word only gets typo-forgiveness if it **isn't itself a
real Italian word** — the 588k-word lexicon is the arbiter.

Hit **"I was right"** if you disagree. It rewinds the penalty exactly (not
stacked on top) and logs the override, so the grader's mistakes are inspectable.

## The numbers on screen

- **can produce** — the only one that matters. Cards whose FSRS stability
  actually passed 7 days. Directly measured, not a score I invented. No XP, no
  streak, on purpose.
- **new today x/50** — 50 is a **ceiling, not a target**. If your measured
  retention on mature cards drops below 85%, it throttles down (floor 10). You
  can't argue with it and shouldn't want to.
- **retention** — mature cards only. New-card failures deliberately don't count,
  or the throttle would chase its own tail.

Honest expectation: this depends on YOUR pass rate, and the number is now
simulated (app/sim.py), not guessed. At a ~75% pass rate — the realistic
default — expect **~1,320–1,480 genuinely productive words by September**. The
older "~1,500–1,700" figure turns out to require an ~82% pass rate; the
simulator reproduces it only for a stronger learner. 50 new/day ≠ 50 retained,
and at 75% pass the throttle holds new words to ~38–41/day (mature retention
sits below the 85% target). The app reports the real number rather than
flattering you — and now so does this doc.

## Tenses unlock as you go

You know the presente. The rest arrive when you're ready — mastery-gated (prior
tense holding ~90% over 40+ reviews) **or** date-nudged, whichever fires first,
because Milan doesn't wait:

`presente` → `passato prossimo` (d14) → `condizionale` (d24) → `imperfetto` (d34)
→ `futuro` (d42)

Passato prossimo is second on purpose — it's how you say what you did, and it's
where the essere/avere work pays off. Condizionale third because `vorrei`/`potrei`
is most of what makes you sound civil rather than blunt in a shop.

Conjugation drills the **204 irregular** verbs plus one carrier per regular
class — `parlare` (-are, stands for 326 deck verbs), `credere` (-ere, 119),
`dormire` (-ire, 21). Once you know `-are` presente you know every regular `-are`
verb; drilling all 466 is the wasted review we're escaping. The `-isc-` verbs
(`finire` → finisco) are a separate pattern and are drilled in their own right.

---

## Can it lose your progress?

**No, and that's tested by attack rather than argued.**

`progress.db` is WAL + `synchronous=FULL` — your answer is fsynced before the
HTTP response returns. Verified: 6 cards answered, `kill -9` mid-session, all 6
survived. Power loss behaves identically.

It's also snapshotted **hourly** to `data/backups/`, kept 14 days, each verified
against live. Verified: overwrote progress.db with garbage until SQLite refused
it, restored from one snapshot, everything came back with `integrity_check: ok`.

### If something goes wrong

| symptom | do this |
|---|---|
| page won't load | `launchctl kickstart -k gui/$(id -u)/com.nick.italiano` |
| "content.db is missing" page | `cd ~/italiano/pipeline && ./rebuild.sh --fast` |
| progress looks wrong / lost | restore, below |
| want to see what happened | `tail -f ~/Library/Logs/Italiano/app.err.log` |

**Restore your progress** (the whole procedure is one `cp`):

```bash
launchctl unload ~/Library/LaunchAgents/com.nick.italiano.plist
ls ~/italiano/data/backups/                                  # pick one
cp ~/italiano/data/backups/progress-YYYY-MM-DD_HHMMSS.db ~/italiano/data/progress.db
launchctl load ~/Library/LaunchAgents/com.nick.italiano.plist
```

**Rebuild the deck as often as you like — your SRS history is safe.** Cards
reference content by a stable string key (`word:andare:verb`), never an integer
id, so a rebuild can't rewire your history onto the wrong words.

Precisely: exactly one pipeline script opens `progress.db` for writing —
`import_known.py`, and only to `CREATE TABLE IF NOT EXISTS` and `INSERT OR
IGNORE INTO known_import`. It never touches `card` or `review`. Verified by
seeding a sentinel card + review, running the whole known-word chain, and
confirming both survived byte-for-byte. Everything else in `pipeline/` either
reads it read-only (`apply_review.py`, to exempt your words from the trim) or
never opens it at all.

---

## Only if you want to change things

```bash
cd ~/italiano/pipeline
./rebuild.sh --fast     # deck only, ~3 min. Skips the LLM passes; KNOWN JUNK.
./rebuild.sh            # everything, ~2.5h (deck review + sentence generation)
```

`--fast` leaves ghost lemmas and raw glosses ("Used as a copula" at rank 1). Fine
for a smoke test, not for study.

**Add more known words:** append to `data/duolingo-297.txt`, then
`python3 src/import_known.py ../data/duolingo-297.txt`.

**Tune the drill** — `app/scheduler.py`:
`MAX_NEW_PER_DAY` (50) · `RETENTION_TARGET` (0.85) · `MATURE_STABILITY_DAYS` (7)
· `TENSE_LADDER`. Restart after: `launchctl kickstart -k gui/$(id -u)/com.nick.italiano`

**Tests:** `cd app && .venv/bin/python -m pytest -q` (349)

---

## Things worth knowing that aren't obvious

**The corpus is movie subtitles.** That's the right register — it's spoken
Italian, not written — but it's *drama*, so ~1.7% of sentences are crude
(`puttana` sits at rank 416). Real profanity is ~9 of 1,307.

**Your Duolingo list measured Duolingo.** It taught you `gelateria` (#14,071 in
spoken Italian), `pompelmo` (#13,399), `pallacanestro` (#10,771) — before most of
the top 1,000 words. Themed units optimize lesson coherence, not what Milan asks.
I kept those 41 anyway, ranked last, because you own them and `farmacia` matters
more than its subtitle frequency suggests.

**`piacere` conjugates to `sono piaciuto`** — correct Italian, wrong card. It's an
experiencer verb, so what you need is `mi è piaciuto`. Mechanical conjugation
can't express that; the sentences cover it. Conjugemos has the same blind spot.

**FSRS runs on default parameters.** Its optimizer needs ~1k reviews to beat them,
which won't happen in 7 weeks. Default FSRS still beats SM-2, by less than the
marketing implies.

**The essere/avere table wasn't novel after all.** The plan said it was the crown
jewel — unserved by every library. Wiktionary has it for 12,870 verbs, including
all 815 transitivity-dependent ones, inside a file the research told me to
download for a different reason. The app's real edge is narrower than I sold you:
a grader that won't credit `cosa` for `casa`, a retention-driven throttle, and an
interface you'll open. All real. None unique.
