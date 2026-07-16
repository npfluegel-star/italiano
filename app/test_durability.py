"""Eval for the one thing that cannot be rebuilt: progress.db.

content.db regenerates from scratch in a couple of hours. progress.db is weeks
of measured retention with no source to regenerate it from. These assert the
properties that make it safe, and each one was verified against the live service
by attacking it -- kill -9 mid-session, overwriting the file with garbage,
backing up while drilling.
"""

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))


class TestPragmas:
    """WAL + synchronous=FULL is what makes a committed answer survive kill -9."""

    def test_wal_and_full_sync(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "main"]:
            sys.modules.pop(m, None)
        import db
        c = db.connect_progress()
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        # 2 = FULL: fsync on every commit. Anything less trades your answers
        # for speed you cannot perceive at one review per eight seconds.
        assert c.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    def test_progress_is_owner_only(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "main"]:
            sys.modules.pop(m, None)
        import db
        db.connect_progress()
        assert oct(db.PROGRESS_DB.stat().st_mode)[-3:] == "600"


class TestBackup:
    def _seed(self, path):
        c = sqlite3.connect(path)
        c.executescript((Path(__file__).parent / "schema_progress.sql").read_text())
        for i in range(25):
            cur = c.execute(
                "INSERT INTO card (item_key, card_type, state, stability) "
                "VALUES (?, 'produce_word', 2, 30)", (f"word:w{i}:noun",))
            c.execute("INSERT INTO review (card_id, rating, verdict, stability_after) "
                      "VALUES (?,3,'correct',30)", (cur.lastrowid,))
        c.commit(); c.close()

    def test_snapshot_is_a_single_self_contained_file(self, tmp_path, monkeypatch):
        # A snapshot left in WAL mode spawns -wal/-shm sidecars, and then copying
        # "the backup" (the .db alone) restores a PARTIAL database -- a backup
        # you'd trust and shouldn't. The journal_mode must be set AFTER the
        # backup call, because backup() copies the source's mode over it.
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        self._seed(db.PROGRESS_DB)
        out = backup.snapshot()
        assert out.exists()
        assert not out.with_name(out.name + "-wal").exists(), "sidecar -wal leaked"
        assert not out.with_name(out.name + "-shm").exists(), "sidecar -shm leaked"
        c = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def test_verify_refuses_a_snapshot_that_shrank(self, tmp_path, monkeypatch):
        """THE disaster. It already happened here, and the log proves it:

            verify: OK — 6 cards, 6 reviews — matches live   <- good
            keeping 1 daily snapshots, pruned 1              <- the 6-card one DELETED
            verify: OK — 0 cards, 0 reviews — matches live   <- blessed

        verify compared to LIVE, so an emptied live blessed an empty snapshot,
        and prune had already destroyed the only good copy. The baseline must be
        the PREVIOUS SNAPSHOT: reviews only ever accumulate, so a shrink means
        live is the casualty and the old snapshots must be protected.
        """
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        self._seed(db.PROGRESS_DB)
        good = backup.snapshot()
        ok, msg = backup.verify(good)
        assert ok, msg

        # live gets wiped; the next hourly snapshot is empty
        c = sqlite3.connect(db.PROGRESS_DB)
        c.execute("DELETE FROM review"); c.execute("DELETE FROM card")
        c.commit(); c.close()
        empty = backup.snapshot()
        ok, msg = backup.verify(empty)
        assert not ok, "an emptied snapshot must NOT verify against a full predecessor"
        assert "SHRANK" in msg
        assert good.exists(), "the good snapshot must survive"

    def test_first_snapshot_may_legitimately_be_empty(self, tmp_path, monkeypatch):
        # He hasn't drilled yet. Empty is correct here, and refusing it would
        # cry wolf on day one.
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        db.connect_progress()
        out = backup.snapshot()
        ok, msg = backup.verify(out)
        assert ok and "first snapshot" in msg

    def test_restore_recovers_everything(self, tmp_path, monkeypatch):
        """The whole point. A backup nobody has restored is not a backup."""
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        self._seed(db.PROGRESS_DB)
        snap = backup.snapshot()

        db.PROGRESS_DB.write_bytes(b"NOT A DATABASE" * 400)   # total loss
        with pytest.raises(sqlite3.DatabaseError):
            sqlite3.connect(f"file:{db.PROGRESS_DB}?mode=ro", uri=True) \
                   .execute("SELECT COUNT(*) FROM review")

        shutil.copy(snap, db.PROGRESS_DB)                      # the whole procedure
        c = sqlite3.connect(f"file:{db.PROGRESS_DB}?mode=ro", uri=True)
        assert c.execute("SELECT COUNT(*) FROM review").fetchone()[0] == 25
        assert c.execute("SELECT COUNT(*) FROM card").fetchone()[0] == 25
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def test_prune_keeps_hourly_AND_daily(self, tmp_path, monkeypatch):
        """One-per-day made the hourly job pointless.

        Each run deleted the previous hour's snapshot, so the real recovery
        point was YESTERDAY and any accident cost up to 24h of drilling. Keep
        the last 48 at full hourly resolution AND one per day for 14 days.
        """
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        self._seed(db.PROGRESS_DB)
        backup.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        # 30 days x 4/day = 120 snapshots
        for day in range(1, 31):
            for hour in (6, 10, 14, 18):
                (backup.BACKUP_DIR / f"progress-2026-06-{day:02d}_{hour:02d}0000.db").touch()
        kept, dropped = backup.prune()
        left = sorted(p.name for p in backup.BACKUP_DIR.glob("progress-*.db"))
        assert kept + dropped == 120

        # Three bands, at 4 snapshots/day:
        #   days 19-30  the last KEEP_HOURLY(48) snapshots -> every one kept
        #   days 17-18  inside KEEP_DAILY(14) but past the hourly window -> 1/day
        #   day  <=16   beyond 14 days -> gone
        today = [n for n in left if n.startswith("progress-2026-06-30")]
        assert len(today) == 4, "the last day must keep every hourly snapshot"

        daily_only = [n for n in left if n.startswith("progress-2026-06-17")]
        assert len(daily_only) == 1, \
            f"a day past the hourly window keeps 1, kept {len(daily_only)}"

        ancient = [n for n in left if n.startswith("progress-2026-06-05")]
        assert ancient == [], "beyond 14 days should be pruned"


class TestRestoreNeedsARestart:
    """Restoring progress.db by `cp` alone is NOT enough, and it looks like it is.

    The app caches its progress connection, so replacing the FILE leaves the
    running process pinned to the deleted inode: it keeps serving the old state
    while the disk holds the new one, with no error. content.db has an inode
    watch for exactly this; progress.db deliberately does not, because it should
    never be swapped underneath a live app -- which makes the unload/load step in
    the restore procedure load-bearing, not ceremony.
    """

    def test_progress_connection_is_cached(self):
        # This asserts the PROPERTY that makes the restart necessary. If someone
        # later adds an inode watch to progress too, this test should be deleted
        # along with the restart step in START-HERE.md -- together, not one alone.
        src = (Path(__file__).parent / "main.py").read_text()
        prog = src.split("def progress()")[1].split("def ")[0]
        assert "content_inode" not in prog, \
            "progress() now watches the inode -- update the restore procedure too"
        assert "_progress is None" in prog, "progress() should cache"

    def test_restore_procedure_says_to_restart(self):
        doc = (Path(__file__).parent.parent / "START-HERE.md").read_text()
        i = doc.find("Restore your progress")
        assert i > 0, "START-HERE.md must document the restore"
        block = doc[i:i + 700]
        assert "unload" in block and "load" in block, \
            "restore must unload/load — a bare cp leaves the app on the old inode"


class TestServiceConfig:
    """The plist is the difference between 'a bookmark' and 'a terminal command'.

    Parsed with plistlib, not string-matched: asserting on XML whitespace tests
    the formatter, not the config, and breaks the moment someone reflows a line.
    """

    # The TEMPLATES, not the rendered plists at the repo root.
    #
    # These used to read the repo-root plists and assert this machine's home
    # directory -- so the first `pytest` a friend runs reports 5 fake failures,
    # on a machine where those files correctly do not exist. The INVARIANTS are
    # real (restarts on crash, loopback-only, hourly verified backup); only the
    # target was personal. install.sh renders these with the running user's
    # $HOME and a label derived from $(whoami).
    APP = "com.USER.lessico.plist.template"
    BACKUP = "com.USER.lessico-backup.plist.template"

    def _plist(self, name):
        import plistlib
        p = Path(__file__).parent.parent / "deploy" / name
        assert p.exists(), f"deploy/{name} missing"
        return plistlib.loads(p.read_bytes())

    def test_app_restarts_on_crash_and_at_login(self):
        d = self._plist(self.APP)
        assert d["KeepAlive"] is True, "must come back from a crash"
        assert d["RunAtLoad"] is True, "must come back after a reboot"
        assert d.get("ThrottleInterval", 0) >= 10, "a crash loop must not hammer the CPU"

    def test_app_is_loopback_only(self):
        # No auth, single user. It must never be reachable off the machine.
        args = self._plist(self.APP)["ProgramArguments"]
        assert "127.0.0.1" in args
        assert "0.0.0.0" not in args

    def test_backup_agent_runs_hourly_and_verifies(self):
        d = self._plist(self.BACKUP)
        assert d["StartInterval"] == 3600
        assert d["RunAtLoad"] is True
        assert "--verify" in d["ProgramArguments"], "an unverified backup is a guess"

    def test_data_dir_is_set_explicitly(self):
        # launchd does not inherit the shell env. Without this the service
        # writes progress.db somewhere else entirely and his history vanishes.
        for name in (self.APP, self.BACKUP):
            env = self._plist(name)["EnvironmentVariables"]
            # install.sh substitutes __REPO__ with the real path.
            assert env["ITALIANO_DATA"] == "__REPO__/data", \
                "the data dir is hardcoded again -- it must be templated"
            assert "/opt/homebrew/bin" in env["PATH"]

    def test_ports_avoid_the_other_services(self):
        args = self._plist(self.APP)["ProgramArguments"]
        assert "8780" in args
        # :4000 llm-gateway · :8765-8772 Ambient · :11434 ollama
        for taken in ["4000", "8765", "8766", "8770", "8771", "8772", "11434"]:
            assert taken not in args


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v", "--tb=short"]))


class TestPartialDatabase:
    """import_known.py can run BEFORE the app has ever started.

    It used to create progress.db with only its own known_import table, so the
    hourly backup wrote a snapshot of a half-formed database and then died on
    "no such table: card" -- a broken backup on disk, and the only evidence a
    stack trace in a log nobody reads.
    """

    def test_the_live_progress_db_is_complete(self):
        """The real database, as the import left it.

        This is the claim that matters: whatever order he ran things in, the
        progress.db sitting on disk right now has every table the app and the
        backup need.
        """
        p = Path(__file__).parent.parent / "data" / "progress.db"
        if not p.exists():
            pytest.skip("no progress.db yet")
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        tables = {t[0] for t in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for need in ("card", "review", "known_import", "day", "onramp", "tense_unlock"):
            assert need in tables, f"progress.db is missing `{need}`"

    def test_import_applies_the_full_schema(self):
        # import_known.py can run before the app ever starts. It must therefore
        # create a COMPLETE progress.db, not just its own table -- otherwise the
        # hourly backup snapshots a half-formed database and dies on
        # "no such table: card", leaving a broken backup and a log nobody reads.
        src = (Path(__file__).parent.parent / "pipeline" / "src" /
               "import_known.py").read_text()
        assert "schema_progress.sql" in src, \
            "import_known must apply the app's full schema"

    def test_verify_reports_a_schemaless_snapshot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ITALIANO_DATA", str(tmp_path))
        for m in ["db", "backup"]:
            sys.modules.pop(m, None)
        import db, backup
        db.connect_progress()
        bad = tmp_path / "half.db"
        c = sqlite3.connect(bad)
        c.execute("CREATE TABLE known_import (item_key TEXT PRIMARY KEY)")
        c.commit(); c.close()
        ok, msg = backup.verify(bad)
        assert not ok
        assert "missing" in msg, f"should name what's missing, got: {msg}"
