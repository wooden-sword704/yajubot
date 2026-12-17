"""VM 内ローカルバックアップスクリプト (scripts/vm_backup.py) のテスト。"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.vm_backup import _find_7z_executable, _prune_old_backups, run_vm_backup


class VmBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project_dir = Path(self._tmp.name)
        self.data_dir = self.project_dir / "data"
        self.data_dir.mkdir(parents=True)

        # WAL モードのテスト用 SQLite DB を作成（未チェックポイントデータを含む）
        db_path = self.data_dir / "yajubot.db"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, val TEXT);")
        conn.execute("INSERT INTO sample (val) VALUES ('wal_value');")
        conn.commit()
        conn.close()

        (self.project_dir / ".env").write_text(
            "DISCORD_TOKEN=dummy\nBACKUP_7Z_PASSWORD=TestBackupPass123!\n",
            encoding="utf-8",
        )
        (self.data_dir / ".log_key").write_text("dummy_key", encoding="utf-8")
        rt_dir = self.data_dir / "role_toggle_backups"
        rt_dir.mkdir()
        (rt_dir / "role_toggle_backup_2026-12-17.json").write_text("{}", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_run_vm_backup_creates_encrypted_archive_with_wal_data(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BACKUP_7Z_PASSWORD", None)
            archive = run_vm_backup(project_dir=self.project_dir, keep=5)

        self.assertTrue(archive.is_file())
        self.assertEqual(archive.parent, self.data_dir / "db_backups")

        seven_zip = _find_7z_executable()
        with tempfile.TemporaryDirectory() as extract_dir:
            res = subprocess.run(
                [seven_zip, "x", "-y", "-pTestBackupPass123!", f"-o{extract_dir}", str(archive)],
                capture_output=True,
                text=True,
                shell=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr or res.stdout)

            extracted_db = Path(extract_dir) / "data" / "yajubot.db"
            self.assertTrue(extracted_db.is_file())
            self.assertTrue((Path(extract_dir) / ".env").is_file())
            self.assertTrue((Path(extract_dir) / "data" / ".log_key").is_file())

            conn = sqlite3.connect(extracted_db)
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                rows = conn.execute("SELECT val FROM sample").fetchall()
                self.assertEqual(rows, [("wal_value",)])
            finally:
                conn.close()

    def test_prune_old_backups_keeps_latest_n(self) -> None:
        bk_dir = self.data_dir / "db_backups"
        bk_dir.mkdir()
        for i in range(5):
            p = bk_dir / f"yajubot_backup_2026120{i}_000000.7z"
            p.write_bytes(b"dummy")
            os.utime(p, (1000 + i, 1000 + i))

        removed = _prune_old_backups(bk_dir, keep=3)
        self.assertEqual(len(removed), 2)
        remaining = sorted(p.name for p in bk_dir.glob("yajubot_backup_*.7z"))
        self.assertEqual(
            remaining,
            [
                "yajubot_backup_20261202_000000.7z",
                "yajubot_backup_20261203_000000.7z",
                "yajubot_backup_20261204_000000.7z",
            ],
        )


if __name__ == "__main__":
    unittest.main()
