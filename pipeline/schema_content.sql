-- content.db -- regenerable, read-only at runtime.
-- Rebuild this freely; progress.db must never be touched by the pipeline.

CREATE TABLE IF NOT EXISTS word (
    id           INTEGER PRIMARY KEY,
    item_key     TEXT NOT NULL UNIQUE,   -- word:<lemma>:<pos> -- the stable join to progress.db
    rank         INTEGER NOT NULL,
    lemma        TEXT NOT NULL,
    pos          TEXT NOT NULL,
    gloss        TEXT NOT NULL,          -- primary EN translation, the card prompt
    glosses_json TEXT NOT NULL,          -- all senses
    gender       TEXT,
    plural       TEXT,
    ipa          TEXT,
    audio        TEXT,
    count        INTEGER NOT NULL,       -- summed corpus frequency (accent-folded)
    forms_json   TEXT,                   -- surface forms that folded into this lemma
    is_connector INTEGER NOT NULL DEFAULT 0,  -- a glue word (ma/però/mentre) taught IN CONTEXT
    UNIQUE(lemma, pos)
);

CREATE INDEX IF NOT EXISTS idx_word_rank ON word(rank);

-- Accepted alternate answers for EN->IT production. Generated at pipeline time.
CREATE TABLE IF NOT EXISTS alternate (
    word_id INTEGER NOT NULL REFERENCES word(id) ON DELETE CASCADE,
    text    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alternate_word ON alternate(word_id);

-- Reading/context example sentences per word (Italian + English), for the
-- richer "study" encoding screen and the recurring comprehension/apply cards.
-- DISTINCT from `sentence`: those are EN->IT production prompts; these show BOTH
-- languages with the target span marked (target_start/target_end index into `it`).
-- Sourced corpus-first (kaikki examples / Tatoeba) then LLM-filled. Owned+reloaded
-- by load_examples.py, which self-creates this table (merge.py drops content.db).
CREATE TABLE IF NOT EXISTS example (
    id           INTEGER PRIMARY KEY,
    item_key     TEXT NOT NULL,       -- the word this example belongs to
    it           TEXT NOT NULL,
    en           TEXT NOT NULL,
    source       TEXT NOT NULL,       -- kaikki | tatoeba | llm
    target_start INTEGER,             -- char offset of the target span in `it`
    target_end   INTEGER,
    max_rank     INTEGER,             -- highest deck rank used (i+1 audit)
    UNIQUE(item_key, it)
);
CREATE INDEX IF NOT EXISTS idx_example ON example(item_key);

-- Every real Italian word form we know of. This is NOT the study deck -- it's
-- the grader's arbiter for "is this a typo or a different real word?"
-- (cosa vs casa). Without it the grader has to fail closed.
CREATE TABLE IF NOT EXISTS lexicon (
    word TEXT PRIMARY KEY
);
