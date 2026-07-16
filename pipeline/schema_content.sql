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
    UNIQUE(lemma, pos)
);

CREATE INDEX IF NOT EXISTS idx_word_rank ON word(rank);

-- Accepted alternate answers for EN->IT production. Generated at pipeline time.
CREATE TABLE IF NOT EXISTS alternate (
    word_id INTEGER NOT NULL REFERENCES word(id) ON DELETE CASCADE,
    text    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alternate_word ON alternate(word_id);

-- Every real Italian word form we know of. This is NOT the study deck -- it's
-- the grader's arbiter for "is this a typo or a different real word?"
-- (cosa vs casa). Without it the grader has to fail closed.
CREATE TABLE IF NOT EXISTS lexicon (
    word TEXT PRIMARY KEY
);
