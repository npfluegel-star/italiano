-- progress.db -- PRECIOUS. Never regenerated. This is the irreplaceable half.
--
-- Cards reference content by a STABLE STRING key (word:andare:verb), never by
-- an integer id into content.db. content.db gets rebuilt whenever the pipeline
-- improves, and integer ids would shift -- silently rewiring weeks of SRS state
-- onto the wrong words. The string key is the seam that makes the two-database
-- split actually safe rather than merely tidy.

CREATE TABLE IF NOT EXISTS card (
    id          INTEGER PRIMARY KEY,
    item_key    TEXT NOT NULL,   -- word:<lemma>:<pos> | conj:<lemma>:<tense>:<person> | sent:<id>
    card_type   TEXT NOT NULL,   -- produce_word | recognize | produce_sentence | conjugate | conjugate_context

    -- FSRS Card state, mirrored as columns rather than a JSON blob so the
    -- scheduler queue and the "words you can produce" count are plain SQL.
    state       INTEGER NOT NULL DEFAULT 0,   -- 0=new 1=learning 2=review 3=relearning
    step        INTEGER,
    stability   REAL,
    difficulty  REAL,
    due         TEXT,                          -- ISO8601 UTC
    last_review TEXT,

    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(item_key, card_type)
);

CREATE INDEX IF NOT EXISTS idx_card_due  ON card(due) WHERE due IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_card_type ON card(card_type, state);

-- Every review, kept forever. The answer text is stored deliberately: it's the
-- only record of HOW he gets things wrong, and it's what a later pass would
-- need to mine confusion pairs or tune the grader against real data.
CREATE TABLE IF NOT EXISTS review (
    id            INTEGER PRIMARY KEY,
    card_id       INTEGER NOT NULL REFERENCES card(id) ON DELETE CASCADE,
    ts            TEXT NOT NULL DEFAULT (datetime('now')),
    rating        INTEGER NOT NULL,     -- FSRS 1=Again 2=Hard 3=Good 4=Easy
    verdict       TEXT NOT NULL,        -- grader verdict
    answer        TEXT,
    duration_ms   INTEGER,
    used_wordbank INTEGER NOT NULL DEFAULT 0,
    -- stability AFTER this review, denormalised so retention history is
    -- reconstructable without replaying the scheduler.
    stability_after REAL,
    -- Full FSRS card state BEFORE this review. FSRS state is a fold over
    -- history, so "I was actually right" can only be applied exactly by
    -- rewinding to the pre-review state and re-folding with Good. Without
    -- this, an override leaves difficulty inflated by a review we retracted.
    card_before_json TEXT,
    -- Set when he overrode "I was actually right". The rating is re-folded to
    -- Good and stability_after updated, but `verdict` KEEPS the grader's
    -- original call -- this flag is how a later pass finds the rows the grader
    -- got wrong, instead of them being erased.
    overridden    INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_review_ts   ON review(ts);
CREATE INDEX IF NOT EXISTS idx_review_card ON review(card_id, ts);

-- Daily new-word budget. The adaptive throttle reads/writes this.
CREATE TABLE IF NOT EXISTS day (
    date            TEXT PRIMARY KEY,   -- YYYY-MM-DD local
    new_introduced  INTEGER NOT NULL DEFAULT 0,
    allowance       INTEGER,            -- what the throttle allowed that day
    retention       REAL,               -- measured mature retention that day
    -- Blocks he has finished AND chosen to continue past, today. The block
    -- boundary is (reviews_today - blocks_ack * BLOCK_SIZE) >= BLOCK_SIZE.
    --
    -- It lives in the DB, not in the page, because the boundary has to survive
    -- a closed laptop: the one thing this screen exists to give him is the
    -- feeling of having FINISHED something, and a reload that silently reopens
    -- a block he already closed takes that back.
    blocks_ack      INTEGER NOT NULL DEFAULT 0,
    -- Each pool counts its OWN intake. new_introduced counts words only, so
    -- driving the conjugation/sentence interleave off it sticks: it stops
    -- advancing the moment a non-word is served, and the same branch fires
    -- forever. (Measured: 370 conjugation cards and 3 words in one day.)
    conj_introduced INTEGER NOT NULL DEFAULT 0,
    sent_introduced INTEGER NOT NULL DEFAULT 0
);

-- Which tenses are unlocked. Mastery-gated, date-nudged.
CREATE TABLE IF NOT EXISTS tense_unlock (
    tense       TEXT PRIMARY KEY,
    unlocked_at TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Words Nick already met in Duolingo, imported from a hand-made list.
-- MET, not mastered: his Duolingo words are recognition-level (lesson 1, then
-- test out), so these skip the teaching steps but still get production-tested
-- from scratch. Marking them mastered would give long intervals to exactly the
-- words he half-knows.
CREATE TABLE IF NOT EXISTS known_import (
    item_key TEXT PRIMARY KEY,
    source   TEXT,
    raw      TEXT,
    added_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The Milan Set cold test. ~100 sentences held out of training forever (keyed
-- on the stable English prompt, see milan_set.py); a weekly cold pass over them
-- measures TRANSFER, the honest predictor of whether he speaks in Milan. One
-- row per answer. `clean` is 1 ONLY for correct / correct_accent -- a typo that
-- merely "passed" the scheduler is not producible, and the readiness number
-- must not inflate on it. `session` groups one weekly run.
CREATE TABLE IF NOT EXISTS milan_result (
    id           INTEGER PRIMARY KEY,
    sentence_key TEXT NOT NULL,           -- the en prompt string
    ts           TEXT NOT NULL DEFAULT (datetime('now')),
    session      TEXT NOT NULL,           -- groups one weekly test run
    verdict      TEXT NOT NULL,           -- grader verdict
    clean        INTEGER NOT NULL,        -- 1 iff CORRECT or CORRECT_ACCENT
    duration_ms  INTEGER
);

-- WHY a sentence answer was wrong. One row per bad token, written asynchronously
-- off the hot path (diagnose.py, deterministic lookup, no LLM). class is one of
-- auxiliary|agreement|tense|person|lexeme|clitic|word_count|other. Keyed on the
-- review it explains -- this is the raw material a later pass mines per error
-- class to drive targeted remediation.
CREATE TABLE IF NOT EXISTS diagnosis (
    id         INTEGER PRIMARY KEY,
    review_id  INTEGER NOT NULL REFERENCES review(id) ON DELETE CASCADE,
    class      TEXT NOT NULL,
    detail     TEXT,
    token_pos  INTEGER,
    method     TEXT NOT NULL DEFAULT 'deterministic'
);
CREATE INDEX IF NOT EXISTS idx_diagnosis_review ON diagnosis(review_id);
CREATE INDEX IF NOT EXISTS idx_diagnosis_class  ON diagnosis(class);

-- The learn on-ramp. A new word walks Meet -> Recognize -> Assemble -> Produce
-- once, then enters the SRS at production. Without this, first exposure to a
-- word is a test you fail -- fine for the testing effect, brutal on day one
-- when it happens fifty times in a row.
CREATE TABLE IF NOT EXISTS onramp (
    item_key   TEXT PRIMARY KEY,
    step       TEXT NOT NULL,          -- meet | recognize | assemble | done
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
