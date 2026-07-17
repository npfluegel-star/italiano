"""Generate confusable-contrast notes: the fix for "they all blur together".

A learner meeting `però` as "however" and `ma` as "but" and `tuttavia` as
"however" has no way to tell them apart -- they're one undifferentiated blur.
The fix language teaching uses is CONTRAST: show the set together and say when
each one is right. This builds one tight, grounded note per confusable cluster,
at build time (claude -p), stored per-member so a word's study screen can look
up "here's how this differs from its look-alikes".

Clusters are CURATED (a judgement call, not derivable): the classic connector /
adverb blurs an English speaker hits, plus the ones Nick named. A later pass can
mine more from build_alternates' non-interchangeable same-sense pairs.

Versioned cache (build/contrast_verified.json keyed by members + PROMPT_VERSION),
the build_alternates idiom, so a reworded prompt regenerates and an unchanged one
is free. Fail-closed if claude is unavailable.

DB path via CONTENT_DB env (default data/content.db) so it can target a dev copy.
"""

import json
import os
import subprocess
import sqlite3
import sys
from pathlib import Path

BASE = Path(__file__).parent.parent
DB = Path(os.environ.get("CONTENT_DB", str(BASE.parent / "data" / "content.db")))
CACHE = BASE / "build" / "contrast_verified.json"
PROMPT_VERSION = 1

# Curated confusable clusters. Each is a set of lemmas an English speaker cannot
# keep apart from the glosses alone. Members not in the deck are dropped at build.
CLUSTERS = [
    ["ma", "però", "tuttavia", "eppure"],        # but / however / and yet
    ["quando", "mentre"],                          # when / while
    ["anche", "pure"],                             # also / too
    ["quindi", "allora", "dunque", "perciò"],     # so / then / therefore
    ["già", "ancora"],                             # already / still-yet
    ["sempre", "mai"],                             # always / never
    ["molto", "troppo"],                           # very / too-much
    ["sapere", "conoscere"],                       # to know (fact / person)
    ["essere", "stare"],                           # to be (state / location)
    ["portare", "prendere"],                       # to bring/carry / to take
    ["parlare", "dire", "raccontare"],            # to speak / say / tell
    ["guardare", "vedere"],                        # to look / to see
    ["sentire", "ascoltare"],                      # to hear-feel / to listen
    ["po", "poco"],                                # a bit / little
    ["adesso", "ora", "subito"],                  # now / right-away
    ["forse", "magari"],                           # maybe / if-only-perhaps
    ["ancora", "di nuovo"],                        # still-again / again
    ["sebbene", "benché", "anche se"],            # although / even though
    ["oppure", "altrimenti"],                      # or-else / otherwise
    ["prima", "presto"],                           # before-first / early-soon
]

PROMPT = """These Italian words all translate to similar English and an English \
speaker constantly confuses them. Write a TIGHT contrast note that makes the \
difference obvious.

For EACH word give ONE line: the word, then in <=12 words when to use it (vs the \
others), then a 2-5 word Italian example in parentheses. Ground it in real usage; \
do not invent a distinction that isn't real. Order from most to least common.

Return ONLY JSON, no prose:
{"lines": ["**parola** — when to use it (esempio breve)", "..."]}

Words:
"""


def call(payload, tag):
    try:
        r = subprocess.run(["claude", "-p", PROMPT + payload],
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print(f"  {tag}: timeout", file=sys.stderr)
        return None
    if r.returncode != 0:
        return None
    txt = r.stdout
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j < 0:
        return None
    try:
        return json.loads(txt[i:j + 1])
    except json.JSONDecodeError:
        return None


SCHEMA = """
CREATE TABLE IF NOT EXISTS contrast (
    id          INTEGER PRIMARY KEY,
    cluster_key TEXT NOT NULL,
    item_key    TEXT NOT NULL,
    note        TEXT NOT NULL,
    members_json TEXT NOT NULL,
    UNIQUE(item_key, cluster_key)
);
CREATE INDEX IF NOT EXISTS idx_contrast ON contrast(item_key);
"""


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # lemma -> item_key for deck members (a lemma may be >1 pos; take all)
    lk = {}
    for r in conn.execute("SELECT lemma, item_key FROM word"):
        lk.setdefault(r["lemma"], []).append(r["item_key"])

    cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
    conn.execute("DELETE FROM contrast")
    n_clusters = n_rows = 0
    for members in CLUSTERS:
        present = [m for m in members if m in lk]
        if len(present) < 2:
            continue
        ckey = "|".join(sorted(present))
        cache_key = f"v{PROMPT_VERSION}:{ckey}"
        note_lines = cache.get(cache_key)
        if note_lines is None:
            payload = "\n".join(
                f'- {m} = "{conn.execute("SELECT gloss FROM word WHERE lemma=?", (m,)).fetchone()["gloss"]}"'
                for m in present)
            got = call(payload, ckey)
            if not got or not got.get("lines"):
                print(f"  {ckey}: no note (claude unavailable/failed)", file=sys.stderr)
                continue
            note_lines = got["lines"]
            cache[cache_key] = note_lines
        note = "\n".join(note_lines)
        members_json = json.dumps(present, ensure_ascii=False)
        for m in present:
            for ik in lk[m]:
                conn.execute(
                    "INSERT OR IGNORE INTO contrast (cluster_key, item_key, note, members_json) "
                    "VALUES (?,?,?,?)", (ckey, ik, note, members_json))
                n_rows += 1
        n_clusters += 1
        print(f"  {ckey}: {len(note_lines)} lines", file=sys.stderr)

    conn.commit()
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
    print(f"\n{n_clusters} clusters -> {n_rows} member rows", file=sys.stderr)


if __name__ == "__main__":
    main()
