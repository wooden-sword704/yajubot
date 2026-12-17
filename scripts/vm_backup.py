"""VM 内で完結するローカルフルバックアップスクリプト。

稼働中の yajubot.db（WAL モード）から sqlite3.Connection.backup() で整合スナップショットを取り、
.env・data/.log_key・role_toggle_backups 等とまとめて暗号化 7z（省メモリ設定）として
data/db_backups/ に世代管理で保存する。

使い方:
    uv run python scripts/vm_backup.py
    uv run python scripts/vm_backup.py --keep 30
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

JST = timezone(timedelta(hours=9))
DEFAULT_KEEP_GENERATIONS = 30


def _find_7z_executable() -> str:
    env_path = os.environ.get("BACKUP_7Z_PATH", "").strip()
    if env_path and Path(env_path).is_file():
        return env_path

    found = shutil.which("7z") or shutil.which("7za")
    if found:
        return found

    candidates = (
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    )
    for c in candidates:
        if Path(c).is_file():
            return c

    raise RuntimeError(
        "7z 実行ファイルが見つかりません。Ubuntu では `sudo apt-get install -y p7zip-full` で導入してください。"
    )


def _collect_backup_files(project_dir: Path, stage_dir: Path) -> int:
    """非 Git 管理ファイルを stage_dir へ収集し、収集したファイル数を返す。"""
    count = 0
    data_dir = project_dir / "data"
    stage_data = stage_dir / "data"

    db_src = data_dir / "yajubot.db"
    if db_src.is_file():
        stage_data.mkdir(parents=True, exist_ok=True)
        db_dst = stage_data / "yajubot.db"
        src_conn = sqlite3.connect(f"file:{db_src}?mode=ro", uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(db_dst)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        count += 1

    for rel in (
        Path(".env"),
        Path("data") / ".log_key",
        Path("data") / "role_toggle_backup.json",
    ):
        src = project_dir / rel
        if src.is_file():
            dst = stage_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            count += 1

    rt_dir = data_dir / "role_toggle_backups"
    if rt_dir.is_dir():
        rt_dst = stage_data / "role_toggle_backups"
        shutil.copytree(rt_dir, rt_dst, dirs_exist_ok=True)
        count += sum(1 for p in rt_dst.rglob("*") if p.is_file())

    return count


def _prune_old_backups(backup_dir: Path, keep: int) -> list[Path]:
    if keep <= 0:
        return []
    archives = sorted(
        backup_dir.glob("yajubot_backup_*.7z"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed: list[Path] = []
    for old in archives[keep:]:
        old.unlink()
        removed.append(old)
    return removed


def run_vm_backup(
    *,
    project_dir: Path | None = None,
    keep: int = DEFAULT_KEEP_GENERATIONS,
    allow_unencrypted: bool = False,
) -> Path:
    root = (project_dir or Path(__file__).resolve().parent.parent).resolve()
    load_dotenv(root / ".env")

    seven_zip = _find_7z_executable()
    password = os.environ.get("BACKUP_7Z_PASSWORD", "").strip()
    if not password and not allow_unencrypted:
        raise RuntimeError(
            "BACKUP_7Z_PASSWORD が .env に設定されていません。暗号化なしで実行する場合は --allow-unencrypted を指定してください。"
        )

    backup_dir = root / "data" / "db_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass

    timestamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    archive_path = backup_dir / f"yajubot_backup_{timestamp}.7z"
    tmp_archive = backup_dir / f".tmp_yajubot_backup_{timestamp}_{os.getpid()}.7z"

    try:
        with tempfile.TemporaryDirectory(prefix="yajubot_bk_") as tmp:
            stage_dir = Path(tmp)
            file_count = _collect_backup_files(root, stage_dir)
            if file_count == 0:
                raise RuntimeError("バックアップ対象のファイルが1つも見つかりませんでした。")

            # 1GB RAM 環境向けにメモリ使用量を抑えた LZMA2 設定（-md=8m -mmt=1）
            sz_cmd = [
                seven_zip,
                "a",
                "-t7z",
                "-m0=lzma2",
                "-mx=7",
                "-md=8m",
                "-mmt=1",
                "-ms=on",
            ]
            if password:
                sz_cmd.extend([f"-p{password}", "-mhe=on"])
            sz_cmd.extend([str(tmp_archive), "."])

            res = subprocess.run(
                sz_cmd,
                cwd=str(stage_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"7z 圧縮に失敗しました (code {res.returncode}):\n{res.stderr or res.stdout}"
                )

        os.replace(tmp_archive, archive_path)
        try:
            os.chmod(archive_path, 0o600)
        except OSError:
            pass
    finally:
        if tmp_archive.exists():
            try:
                tmp_archive.unlink()
            except OSError:
                pass

    removed = _prune_old_backups(backup_dir, keep)
    size_bytes = archive_path.stat().st_size
    print(f"Backup created: {archive_path} ({size_bytes:,} bytes)")
    if removed:
        print(f"Pruned {len(removed)} old backup(s) (keep={keep}).")
    return archive_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="VM 内で yajubot の非 Git データを暗号化 7z バックアップします。"
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP_GENERATIONS,
        help=f"保持する最大世代数（デフォルト: {DEFAULT_KEEP_GENERATIONS}、0以下で無制限）",
    )
    parser.add_argument(
        "--allow-unencrypted",
        action="store_true",
        help="BACKUP_7Z_PASSWORD 未設定時でも無暗号化で作成する",
    )
    args = parser.parse_args()
    run_vm_backup(keep=args.keep, allow_unencrypted=args.allow_unencrypted)


if __name__ == "__main__":
    main()
