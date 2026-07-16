"""Snapshot progress.db. The only irreplaceable thing in this project.

content.db can be rebuilt from scratch in a couple of hours. progress.db cannot
be rebuilt at all -- it's weeks of measured retention, and there is no source to
regenerate it from. WAL + synchronous=FULL protect it against crashes and power
loss (proven: kill -9 mid-session loses nothing), but they do NOT protect against
a bad disk, an accidental rm, or SQLite corruption. Only a copy does.

Uses SQLite's ONLINE BACKUP API rather than cp: a plain file copy of a live WAL
database can capture a torn state -- the .db without its -wal, or a -wal mid
checkpoint -- and produce a snapshot that restores to garbage. The backup API
takes a consistent snapshot of a database being written to.

    python3 backup.py            snapshot now, prune old ones
    python3 backup.py --verify   snapshot, then prove it restores and is intact
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import sys
from pathlib import Path

import db

BACKUP_DIR = db.DATA_DIR / "backups"
KEEP_DAILY = 14
KEEP_HOURLY = 48        # the last 2 days at full hourly resolution

# A snapshot with this much less data than the previous one is refused rather
# than blessed. Real loss between two hourly runs is impossible -- reviews only
# ever accumulate -- so a big drop means the LIVE database is the casualty, and
# that is exactly when the old snapshot must be protected instead of pruned.
SHRINK_LIMIT = 0.9


def snapshot() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out = BACKUP_DIR / f"progress-{stamp}.db"
    # Second-resolution names COLLIDE: two runs in the same second wrote the
    # same file, so the second silently overwrote the first -- destroying the
    # very predecessor `verify` needs as its baseline, and defeating the
    # shrink check exactly when two snapshots are taken close together.
    n = 0
    while out.exists():
        n += 1
        out = BACKUP_DIR / f"progress-{stamp}-{n}.db"

    src = sqlite3.connect(f"file:{db.PROGRESS_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(out)
    with dst:
        src.backup(dst)          # online backup API: consistent on a live DB
    src.close()

    # A snapshot must be ONE self-contained file. Left in WAL mode it spawns
    # -wal/-shm sidecars, and then copying "the backup" (the .db alone) restores
    # a partial database -- a backup you'd trust and shouldn't.
    #
    # This MUST come after backup(): the backup API copies the SOURCE's journal
    # mode over the destination, so setting DELETE beforehand is silently undone
    # and the sidecars come back.
    dst.execute("PRAGMA journal_mode = DELETE")
    dst.execute("VACUUM")
    dst.close()
    for sidecar in (out.with_name(out.name + "-wal"), out.with_name(out.name + "-shm")):
        if sidecar.exists():
            sidecar.unlink()
    out.chmod(0o600)
    return out


def _counts(path: Path):
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return (c.execute("SELECT COUNT(*) FROM card").fetchone()[0],
                c.execute("SELECT COUNT(*) FROM review").fetchone()[0])
    except sqlite3.DatabaseError:
        return None
    finally:
        c.close()


def previous_snapshot(exclude: Path | None = None):
    """The newest existing snapshot other than `exclude`. The real baseline."""
    snaps = sorted(BACKUP_DIR.glob("progress-*.db"))
    snaps = [s for s in snaps if s != exclude]
    return snaps[-1] if snaps else None


def verify(path: Path) -> tuple[bool, str]:
    """Prove the snapshot is intact, non-empty, and hasn't SHRUNK.

    The baseline is the PREVIOUS SNAPSHOT, not live -- and that distinction is
    the whole point. Comparing to live is a copy-fidelity check, not a sanity
    check: if live has been wiped, an empty snapshot "matches live" and gets
    blessed OK. This already happened here (a 6-card snapshot pruned, a 0-card
    one certified) and would have destroyed the only recovery path silently.

    It also fixes the inverted signal: comparing to live FAILS a perfectly good
    snapshot whenever he answers a card mid-backup, so the only alarm he'd ever
    see was a false one -- training him to ignore the real one.
    """
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            return False, f"integrity_check: {ok}"
        # Report a malformed database rather than raising. An unhandled
        # OperationalError here kills the launchd job AFTER the snapshot is
        # already on disk -- a broken backup exists and the only sign is a
        # stack trace in a log nobody reads.
        tables = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        missing = {"card", "review"} - tables
        if missing:
            return False, f"missing {sorted(missing)} — schema not applied"
        cards = c.execute("SELECT COUNT(*) FROM card").fetchone()[0]
        reviews = c.execute("SELECT COUNT(*) FROM review").fetchone()[0]
    except sqlite3.DatabaseError as e:
        return False, f"unreadable: {e}"
    finally:
        c.close()

    prev = previous_snapshot(exclude=path)
    if prev is None:
        # First ever snapshot: nothing to compare to. Empty is legitimate here
        # (he hasn't drilled yet), so accept it but say so plainly.
        return True, (f"{cards} cards, {reviews} reviews — first snapshot"
                      + (" (empty — he hasn't started yet)" if cards == 0 else ""))

    pc = _counts(prev)
    if pc is None:
        return True, f"{cards} cards, {reviews} reviews (previous unreadable)"
    prev_cards, prev_reviews = pc

    # Reviews only ever accumulate. A drop means LIVE lost data, not that the
    # copy failed -- so refuse, and let prune() keep the older good snapshot.
    if prev_cards > 0 and cards < prev_cards * SHRINK_LIMIT:
        return False, (f"SHRANK: {cards}c/{reviews}r vs {prev.name} "
                       f"{prev_cards}c/{prev_reviews}r — live may have been wiped; "
                       f"NOT pruning, older snapshots preserved")
    return True, f"{cards} cards, {reviews} reviews (prev {prev_cards}c/{prev_reviews}r)"


def prune():
    """Keep the last KEEP_HOURLY snapshots AND one per day for KEEP_DAILY days.

    Keeping only one per day made the hourly job pointless: each run deleted the
    previous hour's, so the real recovery point was YESTERDAY and a bad event
    cost up to 24h of drilling. Hourly resolution for the last 2 days, then
    dailies.
    """
    snaps = sorted(BACKUP_DIR.glob("progress-*.db"))
    keep = set(snaps[-KEEP_HOURLY:])            # recent, at full resolution
    by_day: dict[str, Path] = {}
    for s in snaps:
        by_day[s.stem.split("_")[0]] = s        # newest of each day
    keep |= set(sorted(by_day.values())[-KEEP_DAILY:])
    dropped = 0
    for s in snaps:
        if s not in keep:
            s.unlink()
            dropped += 1
    # Sweep orphaned sidecars from older snapshots (pre-DELETE-mode ones left
    # -wal/-shm behind, and prune's *.db glob never saw them).
    for junk in list(BACKUP_DIR.glob("*.db-wal")) + list(BACKUP_DIR.glob("*.db-shm")):
        junk.unlink()
    return len(keep), dropped


FAIL_SENTINEL = db.DATA_DIR / "BACKUP_FAILING"


def main():
    if not db.PROGRESS_DB.exists():
        print("no progress.db yet — nothing to back up", file=sys.stderr)
        return
    out = snapshot()
    size = out.stat().st_size if out.exists() else 0
    print(f"snapshot {out.name} ({size:,} bytes)", file=sys.stderr)

    # VERIFY BEFORE PRUNE. The other order deletes the good snapshot and only
    # then discovers the new one is junk -- which is precisely how the single
    # recovery path here got destroyed while the log said "verify: OK".
    ok, msg = verify(out)
    print(f"verify: {'OK' if ok else 'FAILED'} — {msg}", file=sys.stderr)

    if not ok:
        # Keep EVERYTHING. The older snapshots are now the only good copies.
        FAIL_SENTINEL.write_text(f"{dt.datetime.now().isoformat()}\n{msg}\n")
        print("NOT pruning — older snapshots are the only good copies now",
              file=sys.stderr)
        print(f"wrote {FAIL_SENTINEL.name} (the app shows this as a banner)",
              file=sys.stderr)
        sys.exit(1)

    if FAIL_SENTINEL.exists():
        FAIL_SENTINEL.unlink()
    kept, dropped = prune()
    print(f"keeping {kept} snapshots ({KEEP_HOURLY}h + {KEEP_DAILY}d), pruned {dropped}",
          file=sys.stderr)


if __name__ == "__main__":
    main()
