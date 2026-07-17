"""The learn on-ramp: how a new word is taught before it's tested.

Without this, first exposure to a word IS a test you lose -- prompt, type
something, fail, see the answer. That's defensible pedagogy (errorful generation
beats studying-first for retention) but it's brutal on day one when it happens
fifty times consecutively, and day one is when abandonment risk peaks.

Duolingo's actual sequence, stripped of pictures:

    MEET       caffè (m) · coffee · /kafˈfɛ/        first exposure isn't a test
    RECOGNIZE  caffè -> ?  4-way choice of English  cheap check the link landed
    ASSEMBLE   coffee -> ?  tap c·a·f·f·è tiles     a real rep, with support
    PRODUCE    coffee -> ?  type it                 the actual skill

~20 seconds per word, then it enters the SRS at PRODUCE and never walks the
ramp again. The ramp is NOT scheduled -- it's a one-time introduction, not
review. Spending SRS budget re-teaching words is exactly the waste we're here
to remove.

Imported (Duolingo-met) words skip MEET and RECOGNIZE: he's seen them, and
re-teaching them would burn the budget on his easiest words. He still has to
ASSEMBLE and PRODUCE, because meeting a word is not producing it.
"""

from __future__ import annotations

import random
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Step:
    """A teaching step. `order` drives the interleave ordering AND the progress
    dots, so the SQL CASE and the step list derive from here instead of each
    hardcoding it -- the four-sites-out-of-sync problem this registry removes."""
    name: str
    order: int


# The single source of truth for the teaching-step ORDER. "done" is the terminal
# sentinel (a word that reaches it leaves the ramp for the SRS), not a step.
STEPS_REGISTRY = [Step("meet", 0), Step("recognize", 1), Step("assemble", 2)]
STEPS = [s.name for s in STEPS_REGISTRY] + ["done"]
# What an imported word starts at: it skips being taught, not being tested.
IMPORTED_START = "assemble"


def step_case_sql(col: str = "step") -> str:
    """`CASE step WHEN 'meet' THEN 0 ... ELSE N END`, generated from the registry,
    so _onramp_pending's interleave ordering can never drift from STEPS_REGISTRY."""
    whens = " ".join(f"WHEN '{s.name}' THEN {s.order}" for s in STEPS_REGISTRY)
    return f"CASE {col} {whens} ELSE {len(STEPS_REGISTRY)} END"


def next_step(current: str | None, imported: bool) -> str:
    if current is None:
        return IMPORTED_START if imported else "meet"
    i = STEPS.index(current)
    return STEPS[min(i + 1, len(STEPS) - 1)]


def distractors(conn, item_key: str, gloss: str, n: int = 3) -> list[str]:
    """Wrong English options for the RECOGNIZE step.

    Drawn from nearby-frequency words of the same POS. Nearby matters: a rare
    word among three obvious ones is answerable without knowing any Italian,
    which teaches nothing and inflates the sense of progress.
    """
    row = conn.execute(
        "SELECT rank, pos FROM word WHERE item_key=?", (item_key,)).fetchone()
    if not row:
        return []
    rows = conn.execute(
        "SELECT gloss FROM word WHERE pos=? AND item_key != ? "
        "AND rank BETWEEN ? AND ? ORDER BY ABS(rank - ?) LIMIT 40",
        (row["pos"], item_key, max(1, row["rank"] - 200), row["rank"] + 200, row["rank"]),
    ).fetchall()
    pool = [r["gloss"] for r in rows if r["gloss"] != gloss]
    random.shuffle(pool)
    return pool[:n]


def tiles(answer: str) -> list[str]:
    """Letter tiles for ASSEMBLE, shuffled, with a couple of decoys.

    Decoys matter: without them the tile count leaks the answer's length and
    the last few tiles place themselves by elimination.
    """
    letters = list(answer.replace(" ", ""))
    alphabet = "abcdefghilmnopqrstuvz"
    decoy_n = 2 if len(letters) <= 6 else 3
    decoys = []
    while len(decoys) < decoy_n:
        ch = random.choice(alphabet)
        if ch not in letters or letters.count(ch) < 2:
            decoys.append(ch)
    out = letters + decoys
    random.shuffle(out)
    return out


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s)
                   if unicodedata.category(c) != "Mn")
