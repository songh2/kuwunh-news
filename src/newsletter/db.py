"""SQLite 데이터베이스 스키마 및 트랜잭션 계층.

원문(raw_documents), 사건(events), 기사별 관점(event_perspectives),
일자별 발행본(issues / issue_revisions / revision_items),
승인(approvals), 발송 예약·결과(deliveries), 정정 이력(corrections)을 분리한다.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .config import now_kst_iso

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    organization TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    collector_type TEXT NOT NULL,
    terms_basis TEXT NOT NULL,
    terms_verified_at TEXT NOT NULL DEFAULT '',
    allow_collect INTEGER NOT NULL DEFAULT 0,
    allow_store_excerpt INTEGER NOT NULL DEFAULT 0,
    allow_ai_input INTEGER NOT NULL DEFAULT 0,
    allow_summarize INTEGER NOT NULL DEFAULT 0,
    allow_image_use INTEGER NOT NULL DEFAULT 0,
    retention_days INTEGER NOT NULL DEFAULT 365,
    enabled INTEGER NOT NULL DEFAULT 0,
    last_success_at TEXT,
    last_attempt_at TEXT,
    last_status TEXT NOT NULL DEFAULT 'never',
    last_error TEXT,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS raw_documents (
    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES sources(source_id),
    external_id TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL UNIQUE,
    raw_url TEXT NOT NULL,
    title TEXT NOT NULL,
    excerpt TEXT NOT NULL DEFAULT '',
    body_hash TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',
    modified_at TEXT NOT NULL DEFAULT '',
    collected_at TEXT NOT NULL,
    revision_count INTEGER NOT NULL DEFAULT 1,
    license_note TEXT NOT NULL DEFAULT '',
    has_third_party_rights INTEGER NOT NULL DEFAULT 0,
    is_internal_memo INTEGER NOT NULL DEFAULT 0,
    speaker_label TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    image_credit TEXT NOT NULL DEFAULT '',
    raw_metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS raw_document_versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id INTEGER NOT NULL REFERENCES raw_documents(doc_id),
    version_no INTEGER NOT NULL,
    title TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    body_hash TEXT NOT NULL,
    modified_at TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '고등교육',
    section_code TEXT NOT NULL DEFAULT 'national_policy',
    stage TEXT NOT NULL DEFAULT '발표',
    target_universities_json TEXT NOT NULL DEFAULT '[]',
    target_job_groups_json TEXT NOT NULL DEFAULT '[]',
    is_followup_of INTEGER REFERENCES events(event_id),
    priority_score REAL NOT NULL DEFAULT 0.0,
    needs_manual_review INTEGER NOT NULL DEFAULT 0,
    representative_doc_id INTEGER REFERENCES raw_documents(doc_id),
    reprint_count INTEGER NOT NULL DEFAULT 0,
    independent_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_perspectives (
    perspective_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL REFERENCES events(event_id),
    doc_id INTEGER NOT NULL REFERENCES raw_documents(doc_id),
    relation_type TEXT NOT NULL,
    speaker_label TEXT NOT NULL DEFAULT '',
    key_point TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(event_id, doc_id)
);

CREATE TABLE IF NOT EXISTS issues (
    issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_date TEXT NOT NULL,
    issue_number TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'draft',
    current_revision_no INTEGER NOT NULL DEFAULT 1,
    approved_revision_no INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS issue_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER NOT NULL REFERENCES issues(issue_id),
    revision_no INTEGER NOT NULL,
    parent_revision_no INTEGER,
    status TEXT NOT NULL DEFAULT 'draft',
    created_by TEXT NOT NULL DEFAULT 'system',
    change_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(issue_id, revision_no)
);

CREATE TABLE IF NOT EXISTS revision_items (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    revision_id INTEGER NOT NULL REFERENCES issue_revisions(revision_id),
    event_id INTEGER REFERENCES events(event_id),
    item_order INTEGER NOT NULL,
    section_code TEXT NOT NULL,
    is_featured INTEGER NOT NULL DEFAULT 0,
    excluded INTEGER NOT NULL DEFAULT 0,
    category_tag TEXT NOT NULL DEFAULT '대학정책',
    target_label TEXT NOT NULL DEFAULT '국공립대 공통',
    headline TEXT NOT NULL,
    confirmed_facts TEXT NOT NULL,
    branch_check_note TEXT NOT NULL DEFAULT '',
    action_type TEXT NOT NULL DEFAULT 'editor_suggestion',
    speaker_attribution TEXT NOT NULL DEFAULT '',
    evidence_summary TEXT NOT NULL DEFAULT '',
    evidence_url TEXT NOT NULL,
    evidence_dates TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    image_credit TEXT NOT NULL DEFAULT '',
    verification_flags_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER NOT NULL REFERENCES issues(issue_id),
    revision_no INTEGER NOT NULL,
    editor_id INTEGER NOT NULL,
    editor_role TEXT NOT NULL,
    target_channel TEXT NOT NULL,
    target_destination TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    approved_at TEXT NOT NULL,
    UNIQUE(issue_id, revision_no)
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER NOT NULL REFERENCES issues(issue_id),
    revision_no INTEGER NOT NULL,
    channel TEXT NOT NULL,
    destination TEXT NOT NULL,
    status TEXT NOT NULL,
    external_message_id TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    payload_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(issue_id, revision_no, channel, destination)
);

CREATE TABLE IF NOT EXISTS corrections (
    correction_id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER NOT NULL REFERENCES issues(issue_id),
    from_revision_no INTEGER NOT NULL,
    to_revision_no INTEGER NOT NULL,
    reason TEXT NOT NULL,
    affected_channels_json TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_cache (
    cache_key TEXT PRIMARY KEY,
    model_name TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cost_logs (
    cost_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    stage TEXT NOT NULL,
    model_name TEXT NOT NULL DEFAULT 'rule_only',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_krw REAL NOT NULL DEFAULT 0.0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    overall_status TEXT NOT NULL,
    total_sources INTEGER NOT NULL DEFAULT 0,
    succeeded_sources INTEGER NOT NULL DEFAULT 0,
    failed_sources INTEGER NOT NULL DEFAULT 0,
    new_documents INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
"""


class Database:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA_SQL)
            conn.commit()
        finally:
            conn.close()

    def sync_sources_from_registry(self, registry_path: Path) -> int:
        data = json.loads(Path(registry_path).read_text(encoding="utf-8"))
        sources = data.get("sources", [])
        count = 0
        with self.transaction() as conn:
            for src in sources:
                perms = src.get("permissions", {})
                conn.execute(
                    """
                    INSERT INTO sources (
                        source_id, organization, name, url, collector_type,
                        terms_basis, terms_verified_at,
                        allow_collect, allow_store_excerpt, allow_ai_input,
                        allow_summarize, allow_image_use, retention_days, enabled, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        organization=excluded.organization,
                        name=excluded.name,
                        url=excluded.url,
                        collector_type=excluded.collector_type,
                        terms_basis=excluded.terms_basis,
                        terms_verified_at=excluded.terms_verified_at,
                        allow_collect=excluded.allow_collect,
                        allow_store_excerpt=excluded.allow_store_excerpt,
                        allow_ai_input=excluded.allow_ai_input,
                        allow_summarize=excluded.allow_summarize,
                        allow_image_use=excluded.allow_image_use,
                        retention_days=excluded.retention_days,
                        enabled=excluded.enabled,
                        notes=excluded.notes
                    """,
                    (
                        src["source_id"],
                        src["organization"],
                        src["name"],
                        src.get("url", ""),
                        src["collector_type"],
                        src.get("terms_basis", ""),
                        src.get("terms_verified_at", ""),
                        int(bool(perms.get("allow_collect", False))),
                        int(bool(perms.get("allow_store_excerpt", False))),
                        int(bool(perms.get("allow_ai_input", False))),
                        int(bool(perms.get("allow_summarize", False))),
                        int(bool(perms.get("allow_image_use", False))),
                        int(src.get("retention_days", 365)),
                        int(bool(src.get("enabled", False))),
                        src.get("notes", ""),
                    ),
                )
                count += 1
        return count

    def log_audit(self, event_type: str, actor: str, detail: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_logs (event_type, actor, detail_json, created_at) VALUES (?, ?, ?, ?)",
                (event_type, actor, json.dumps(detail, ensure_ascii=False), now_kst_iso()),
            )

    def log_cost(
        self,
        run_date: str,
        stage: str,
        model_name: str = "rule_only",
        input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_krw: float = 0.0,
        elapsed_ms: int = 0,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO cost_logs (
                    run_date, stage, model_name, input_tokens, output_tokens,
                    estimated_krw, elapsed_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_date,
                    stage,
                    model_name,
                    input_tokens,
                    output_tokens,
                    estimated_krw,
                    elapsed_ms,
                    now_kst_iso(),
                ),
            )

    def get_daily_spent_krw(self, run_date: str) -> float:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(estimated_krw), 0.0) AS total FROM cost_logs WHERE run_date = ?",
                (run_date,),
            ).fetchone()
            return float(row["total"]) if row else 0.0
        finally:
            conn.close()
