import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import fetch_history as history


class ReachedMigration(Exception):
    """Stop the CLI at its first write, without fetching market data."""


class HistoryBackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "stock_cache.db"
        self.folder = self.root / "backups" / "qfq"
        self.snapshot = self.folder / "stock_cache.db.qfq-20261201-160504-172276.db"
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE daily_records (price INTEGER)")
        self.conn.execute("CREATE TABLE portfolio (qty INTEGER)")
        self.conn.execute("INSERT INTO portfolio VALUES (123)")
        self.conn.commit()
        self.migrate = Mock(side_effect=ReachedMigration)

    def run_cli(self):
        with (
            patch.object(history, "DB_PATH", str(self.db)),
            patch.object(history, "datetime", wraps=datetime) as clock,
            patch.object(history, "load_dotenv"),
            patch.dict(os.environ, TUSHARE_TOKEN="offline"),
            patch.object(sys, "argv", ["fetch_history.py", "--codes", "600000"]),
            patch.object(history.ts, "pro_api"),
            patch.object(history, "ensure_tables", self.migrate),
            redirect_stdout(io.StringIO()),
        ):
            clock.now.return_value = datetime(2026, 12, 1, 16, 5, 4, 172276)
            history.main()

    def test_creates_recoverable_snapshot_before_migration_in_dedicated_folder(self):
        self.assertGreater(Path(str(self.db) + "-wal").stat().st_size, 0)
        with self.assertRaises(ReachedMigration):
            self.run_cli()
        self.assertEqual(list(self.root.glob("stock_cache.db.qfq-*")), [])
        with closing(sqlite3.connect(self.snapshot.as_uri() + "?mode=ro", uri=True)) as copy:
            self.assertEqual(copy.execute("PRAGMA quick_check").fetchone(), ("ok",))
            self.assertEqual(copy.execute("SELECT qty FROM portfolio").fetchone(), (123,))

    def test_prunes_only_exact_expired_files_by_filename_not_mtime(self):
        self.folder.mkdir(parents=True)
        expired = "stock_cache.db.qfq-20261128-235959-999999.db"
        (self.root / expired).touch()  # Legacy root copies are managed by the operator.
        (self.folder / expired).touch()
        keep = [
            "stock_cache.db.qfq-20261129-000000-000000.db",  # Midnight two days ago.
            "stock_cache.db.qfq-20261129-235959-999999.db",
            "stock_cache.db.qfq-20261130-000000-000000.db",
            "stock_cache.db.qfq-20260230-000000-000000.db",  # Invalid date.
            "stock_cache.db.qfq-20261128-000000-1.db",       # Not the six-digit format.
            expired + "-wal", "notes.db",
        ]
        for name in keep:
            (self.folder / name).touch()
            os.utime(self.folder / name, (1, 1))
        link = self.folder / "stock_cache.db.qfq-20261120-000000-000000.db"
        link.symlink_to(self.db)
        nested = self.folder / "stock_cache.db.qfq-20261121-000000-000000.db"
        nested.mkdir()
        (nested / expired).touch()
        with self.assertRaises(ReachedMigration):
            self.run_cli()
        self.assertEqual({p.name for p in self.folder.iterdir()},
                         {*keep, link.name, nested.name, self.snapshot.name})
        self.assertTrue((self.root / expired).is_file())
        self.assertTrue((nested / expired).is_file())

    def test_backup_failure_preserves_old_copies_and_never_reaches_migration(self):
        self.folder.mkdir(parents=True)
        old = self.folder / "stock_cache.db.qfq-20261120-000000-000000.db"
        old.touch()
        broken = Mock(wraps=self.conn)
        broken.backup.side_effect = sqlite3.OperationalError("simulated disk full")
        connect = sqlite3.connect
        with patch.object(sqlite3, "connect", side_effect=lambda p: broken if Path(p) == self.db else connect(p)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "simulated disk full"):
                self.run_cli()
        self.migrate.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [old])
        self.assertEqual(list(self.root.glob("stock_cache.db.qfq-*")), [])

    def test_first_initialization_skips_backup(self):
        self.conn.execute("DROP TABLE daily_records")
        with self.assertRaises(ReachedMigration):
            self.run_cli()
        self.assertFalse(self.folder.exists())

    def test_does_not_rotate_root_copies_through_a_directory_symlink(self):
        old = self.root / "stock_cache.db.qfq-20261120-000000-000000.db"
        old.touch()
        self.folder.parent.mkdir()
        self.folder.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(OSError, "符号链接"):
            self.run_cli()
        self.migrate.assert_not_called()
        self.assertEqual(list(self.root.glob("stock_cache.db.qfq-*")), [old])

    def test_existing_snapshot_is_not_overwritten_on_timestamp_collision(self):
        self.folder.mkdir(parents=True)
        self.snapshot.write_bytes(b"previous copy")
        with self.assertRaises(FileExistsError):
            self.run_cli()
        self.migrate.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [self.snapshot])
        self.assertEqual(self.snapshot.read_bytes(), b"previous copy")
