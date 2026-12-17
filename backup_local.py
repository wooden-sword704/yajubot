"""VM 上の非 Git 管理データ（DB・暗号鍵・.env・バックアップJSON）を安全に取得し、
ローカルで 7z 強力圧縮して保存するスクリプト。

使い方:
    uv run python backup_local.py
    uv run python backup_local.py --keep 30
"""

from __future__ import annotations

import argparse
import os
import posixpath
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import paramiko

from deploy_git import _load_deploy_env

DEFAULT_KEEP_GENERATIONS = 30

# VM 上で sqlite3.Connection.backup() を使って整合スナップショットを取るワンライナー
_REMOTE_SNAPSHOT_SCRIPT = r"""
import os
import shutil
import sqlite3
import sys

remote_dir = sys.argv[1]
stage_dir = sys.argv[2]

data_dir = os.path.join(remote_dir, "data")
os.makedirs(stage_dir, exist_ok=True)

db_src = os.path.join(data_dir, "yajubot.db")
if os.path.exists(db_src):
    db_dst = os.path.join(stage_dir, "data", "yajubot.db")
    os.makedirs(os.path.dirname(db_dst), exist_ok=True)
    src_conn = sqlite3.connect(f"file:{db_src}?mode=ro", uri=True, timeout=30.0)
    dst_conn = sqlite3.connect(db_dst)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

for rel_path in (".env", os.path.join("data", ".log_key"), os.path.join("data", "role_toggle_backup.json")):
    src = os.path.join(remote_dir, rel_path)
    if os.path.isfile(src):
        dst = os.path.join(stage_dir, rel_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)

rt_dir = os.path.join(data_dir, "role_toggle_backups")
if os.path.isdir(rt_dir):
    shutil.copytree(rt_dir, os.path.join(stage_dir, "data", "role_toggle_backups"), dirs_exist_ok=True)
"""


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
        "7z 実行ファイルが見つかりません。7-Zip をインストールするか、"
        "環境変数 BACKUP_7Z_PATH に 7z.exe のパスを指定してください。"
    )


def _sftp_download_tree(
    sftp: paramiko.SFTPClient,
    remote_root: str,
    local_root: Path,
) -> list[str]:
    downloaded: list[str] = []
    local_root.mkdir(parents=True, exist_ok=True)
    for entry in sftp.listdir_attr(remote_root):
        r_path = posixpath.join(remote_root, entry.filename)
        l_path = local_root / entry.filename
        if stat.S_ISDIR(entry.st_mode):
            downloaded.extend(_sftp_download_tree(sftp, r_path, l_path))
        else:
            sftp.get(r_path, str(l_path))
            downloaded.append(str(l_path.relative_to(local_root)))
    return downloaded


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


def run_backup(*, keep: int = DEFAULT_KEEP_GENERATIONS) -> Path:
    cfg = _load_deploy_env()
    seven_zip = _find_7z_executable()
    archive_password = os.environ.get("BACKUP_7Z_PASSWORD", "").strip()

    host = cfg["host"]
    user = cfg["user"]
    password = cfg["password"]
    ssh_key = cfg["ssh_key"]
    known_hosts = cfg["known_hosts"]
    remote_dir = cfg["remote_dir"]

    print(f"Connecting to {host} as {user}...")
    ssh = paramiko.SSHClient()
    ssh.load_system_host_keys()
    if known_hosts:
        ssh.load_host_keys(known_hosts)
    ssh.set_missing_host_key_policy(paramiko.RejectPolicy())

    connect_kwargs: dict[str, object] = {
        "username": user,
        "timeout": 30,
    }
    if ssh_key:
        connect_kwargs["key_filename"] = ssh_key
    if password:
        connect_kwargs["password"] = password

    ssh.connect(host, **connect_kwargs)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    remote_stage = f"/tmp/yajubot_backup_{timestamp}_{os.getpid()}"
    backup_dir = Path(__file__).resolve().parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    archive_path = backup_dir / f"yajubot_backup_{timestamp}.7z"

    try:
        # 1. VM 上で SQLite Online Backup + 非 Git ファイル収集
        cmd = (
            f"python3 -c {shlex.quote(_REMOTE_SNAPSHOT_SCRIPT)} "
            f"{shlex.quote(remote_dir)} {shlex.quote(remote_stage)}"
        )
        _stdin, stdout, stderr = ssh.exec_command(cmd)
        exit_status = stdout.channel.recv_exit_status()
        err_text = stderr.read().decode("utf-8", errors="replace").strip()
        if exit_status != 0:
            raise RuntimeError(
                f"Remote snapshot failed (code {exit_status}): {err_text}"
            )

        # 2. ローカル一時ディレクトリへ SFTP ダウンロード
        with tempfile.TemporaryDirectory() as local_tmp:
            stage_local = Path(local_tmp)
            sftp = ssh.open_sftp()
            try:
                _sftp_download_tree(sftp, remote_stage, stage_local)
            finally:
                sftp.close()

            # 3. 7z で強力圧縮（BACKUP_7Z_PASSWORD 設定時は AES-256 + ヘッダ暗号化）
            if archive_path.exists():
                archive_path.unlink()

            sz_cmd = [
                seven_zip,
                "a",
                "-t7z",
                "-m0=lzma2",
                "-mx=9",
                "-ms=on",
            ]
            if archive_password:
                sz_cmd.extend([f"-p{archive_password}", "-mhe=on"])
            else:
                print(
                    "[WARN] BACKUP_7Z_PASSWORD が未設定のため、無暗号化の .7z を作成します。",
                    file=sys.stderr,
                )

            sz_cmd.extend([str(archive_path), "."])
            res = subprocess.run(
                sz_cmd,
                cwd=str(stage_local),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"7z compression failed (code {res.returncode}):\n{res.stderr or res.stdout}"
                )
    finally:
        # VM 側の一時スナップショットを確実に削除
        try:
            _in, out, _err = ssh.exec_command(f"rm -rf {shlex.quote(remote_stage)}")
            out.channel.recv_exit_status()
        except Exception:
            pass
        ssh.close()

    removed = _prune_old_backups(backup_dir, keep)
    size_bytes = archive_path.stat().st_size
    print(f"Backup created: {archive_path} ({size_bytes:,} bytes)")
    if removed:
        print(f"Pruned {len(removed)} old backup(s) (keep={keep}).")
    return archive_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="VM の非 Git データを取得してローカルに 7z バックアップを作成します。"
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP_GENERATIONS,
        help=f"ローカルに保持する最大世代数（デフォルト: {DEFAULT_KEEP_GENERATIONS}、0以下で無制限）",
    )
    args = parser.parse_args()
    run_backup(keep=args.keep)


if __name__ == "__main__":
    main()
