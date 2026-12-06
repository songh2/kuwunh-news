"""SQLite 일관성 백업 및 임시 경로 복원·재생성 검증 모듈."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from .config import AppConfig, now_kst
from .db import Database
from .summarizer import build_issue_draft


def backup_sqlite_db(db_path: Path, backup_dir: Path) -> Path:
    """SQLite Online Backup API를 사용해 WAL 환경에서도 일관된 백업본을 생성한다."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_kst().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"newsletter_backup_{stamp}.db"

    src_conn = sqlite3.connect(str(db_path))
    dst_conn = sqlite3.connect(str(dest))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dest


def verify_backup_restore_and_rebuild(backup_file: Path, cfg: AppConfig) -> dict[str, Any]:
    """백업 파일을 임시 경로에 복원하고 무결성 검사 + 다음 호 초안 재생성을 검증한다."""
    with tempfile.TemporaryDirectory(prefix="newsletter_restore_test_") as tmp_dir:
        restored_db_path = Path(tmp_dir) / "restored.db"
        shutil.copy2(backup_file, restored_db_path)

        restored_db = Database(restored_db_path)
        conn = restored_db.connect()
        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            doc_count = conn.execute("SELECT COUNT(*) FROM raw_documents").fetchone()[0]
            event_count = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            prev_deliveries = conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
        finally:
            conn.close()

        # 복원 DB에서 새 호(가상 다음 호) 초안이 정상 생성되고 기존 발송 기록이 건드려지지 않는지 검증
        next_issue_num = f"RESTORE-VERIFY-{now_kst().strftime('%Y%m%d')}"
        draft = build_issue_draft(restored_db, cfg, now_kst().strftime("%Y-%m-%d"), next_issue_num)

        conn2 = restored_db.connect()
        try:
            after_deliveries = conn2.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
        finally:
            conn2.close()

        return {
            "backup_file": str(backup_file),
            "integrity_check": integrity,
            "raw_documents": int(doc_count),
            "events": int(event_count),
            "rebuilt_issue_number": draft["issue_number"],
            "rebuilt_items": draft["item_count"],
            "existing_deliveries_untouched": prev_deliveries == after_deliveries,
        }
