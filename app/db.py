"""Connections to content.db (regenerable) and progress.db (precious).

Follows the ambient/brain/store convention: raw stdlib sqlite3, schema applied
idempotently via executescript, WAL + foreign_keys + busy_timeout pragmas,
Row factory.

The two databases are deliberately separate connections rather than one ATTACHed
handle, because the asymmetry is the point: the pipeline may drop and rebuild
content.db at any time, and nothing it does should be able to reach progress.db.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DATA_DIR = Path(os.environ.get("ITALIANO_DATA", Path.home() / "italiano" / "data"))
CONTENT_DB = DATA_DIR / "content.db"
PROGRESS_DB = DATA_DIR / "progress.db"

_PROGRESS_SCHEMA = (Path(__file__).parent / "schema_progress.sql").read_text()


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")


def content_inode() -> int | None:
    """Identity of the content file, so a rebuild underneath us is detectable."""
    try:
        return CONTENT_DB.stat().st_ino
    except FileNotFoundError:
        return None


def connect_content() -> sqlite3.Connection:
    """Open content.db read-only.

    The pipeline drops and recreates this file. A cached connection would keep
    an fd on the DELETED inode and serve stale content forever -- silently, and
    for as long as the service happened to be up. Callers pair this with
    content_inode() to notice the swap and reconnect.
    """
    if not CONTENT_DB.exists():
        raise FileNotFoundError(
            f"{CONTENT_DB} missing -- run the pipeline first (pipeline/src/merge.py)"
        )
    conn = sqlite3.connect(f"file:{CONTENT_DB}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


# Columns added to progress.db AFTER it first shipped. The schema file uses
# CREATE TABLE IF NOT EXISTS, which is correct for a fresh database and a silent
# no-op for an existing one -- so a column added to the .sql file NEVER reaches
# the only database that can't be rebuilt. It would fail at runtime, on his
# machine, mid-session, on a table holding weeks of irreplaceable SRS state.
#
# (name, table, DDL). Idempotent: applied only when the column is absent.
_MIGRATIONS = [
    ("blocks_ack", "day", "ALTER TABLE day ADD COLUMN blocks_ack INTEGER NOT NULL DEFAULT 0"),
    # Each pool counts its own intake. `new_introduced` counts WORDS only now,
    # so the interleave can't be driven off it -- see _pick_next.
    ("conj_introduced", "day",
     "ALTER TABLE day ADD COLUMN conj_introduced INTEGER NOT NULL DEFAULT 0"),
    ("sent_introduced", "day",
     "ALTER TABLE day ADD COLUMN sent_introduced INTEGER NOT NULL DEFAULT 0"),
    # An override used to overwrite review.verdict with the literal "override",
    # destroying the grader's original call on exactly the rows where it was
    # wrong -- the rows a later pass most wants to mine. Now the original verdict
    # survives and this flag records the retraction.
    ("overridden", "review",
     "ALTER TABLE review ADD COLUMN overridden INTEGER NOT NULL DEFAULT 0"),
    # The Milan Set cold-test results. A NEW TABLE, so unlike the columns above
    # the schema file's CREATE TABLE IF NOT EXISTS would in fact create it on
    # the live progress.db too -- but it's listed here as well so the two paths
    # never diverge and a fresh install and an upgraded one end up identical.
    # Sentinel column is `sentence_key`: absent iff the table is absent, so this
    # runs exactly once. The (col, table, ddl) tuple is reused verbatim; only
    # the DDL happens to be a CREATE rather than an ALTER.
    ("sentence_key", "milan_result",
     "CREATE TABLE milan_result ("
     "  id INTEGER PRIMARY KEY,"
     "  sentence_key TEXT NOT NULL,"
     "  ts TEXT NOT NULL DEFAULT (datetime('now')),"
     "  session TEXT NOT NULL,"
     "  verdict TEXT NOT NULL,"
     "  clean INTEGER NOT NULL,"
     "  duration_ms INTEGER"
     ")"),
    # Error diagnosis: WHY a sentence answer was wrong, one row per bad token,
    # written asynchronously off the hot path (diagnose.py, no LLM). Keyed on
    # the review it explains, so the raw material for targeted remediation can
    # be mined per error class. Same sentinel-column migration shape.
    ("review_id", "diagnosis",
     "CREATE TABLE diagnosis ("
     "  id INTEGER PRIMARY KEY,"
     "  review_id INTEGER NOT NULL REFERENCES review(id) ON DELETE CASCADE,"
     "  class TEXT NOT NULL,"
     "  detail TEXT,"
     "  token_pos INTEGER,"
     "  method TEXT NOT NULL DEFAULT 'deterministic'"
     ")"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for col, table, ddl in _MIGRATIONS:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            conn.execute(ddl)
    conn.commit()


def connect_progress() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(PROGRESS_DB, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    conn.executescript(_PROGRESS_SCHEMA)
    _migrate(conn)
    conn.commit()
    if PROGRESS_DB.exists():
        PROGRESS_DB.chmod(0o600)
    return conn
