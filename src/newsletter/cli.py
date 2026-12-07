"""국공립대본부 지부장 소식지 자동화 시스템 CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .backup import backup_sqlite_db, verify_backup_restore_and_rebuild
from .collectors import add_manual_link, ingest_snapshot_file, run_live_collection
from .config import AppConfig, now_kst
from .db import Database
from .dedup_cluster import cluster_document_into_events
from .dispatcher import (
    approve_and_reserve_deliveries,
    confirm_kakao_manual_delivery,
    create_correction_revision,
    dispatch_reserved_deliveries,
    send_latest_preview_to_telegram,
)
from .renderer import export_revision_outputs, load_revision_bundle
from .review_bot import apply_item_edit, diff_revisions
from .scoring import TaxonomyScorer
from .summarizer import build_issue_draft
from .web_publisher import publish_web_site


def process_unclustered_documents(db: Database, cfg: AppConfig) -> dict[str, Any]:
    """미분류 원문을 스코어링·클러스터링하고 채택/탈락 사유를 기록한다."""
    scorer = TaxonomyScorer(cfg.taxonomy_path)
    conn = db.connect()
    try:
        docs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT d.* FROM raw_documents d
                LEFT JOIN event_perspectives ep ON ep.doc_id = d.doc_id
                WHERE ep.doc_id IS NULL
                ORDER BY d.doc_id ASC
                """
            ).fetchall()
        ]
    finally:
        conn.close()

    accepted: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for doc in docs:
        if doc["is_internal_memo"]:
            dropped.append({"doc_id": doc["doc_id"], "title": doc["title"], "reason": "내부 교섭 메모(자동 카드 제외)"})
            continue
        score = scorer.score_document(doc)
        if not score.should_include:
            dropped.append(
                {
                    "doc_id": doc["doc_id"],
                    "title": doc["title"],
                    "score": score.priority_score,
                    "reason": score.drop_reason,
                }
            )
            continue
        cluster_res = cluster_document_into_events(db, scorer, doc, score)
        accepted.append(
            {
                "doc_id": doc["doc_id"],
                "title": doc["title"],
                "section": score.section_code,
                "score": score.priority_score,
                "restored_from_demotion": score.restored_from_demotion,
                "cluster": cluster_res,
            }
        )
    return {"accepted": accepted, "dropped": dropped}


def build_status_report(db: Database) -> dict[str, Any]:
    """일일 장애 요약, 출처별 상태, 채널별 발송 집계, 비용 집계를 반환한다."""
    conn = db.connect()
    try:
        sources = [
            dict(r)
            for r in conn.execute(
                "SELECT source_id, name, enabled, last_status, last_success_at, last_error FROM sources ORDER BY source_id"
            ).fetchall()
        ]
        latest_run = conn.execute("SELECT * FROM collection_runs ORDER BY run_id DESC LIMIT 1").fetchone()
        deliveries = [
            dict(r)
            for r in conn.execute(
                """
                SELECT channel, status, COUNT(*) AS cnt
                FROM deliveries
                GROUP BY channel, status
                ORDER BY channel, status
                """
            ).fetchall()
        ]
        costs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT stage, model_name, COUNT(*) AS calls,
                       SUM(input_tokens) AS in_tok, SUM(output_tokens) AS out_tok,
                       ROUND(SUM(estimated_krw), 2) AS total_krw,
                       SUM(elapsed_ms) AS total_ms
                FROM cost_logs
                GROUP BY stage, model_name
                """
            ).fetchall()
        ]
    finally:
        conn.close()

    return {
        "sources": sources,
        "latest_collection_run": dict(latest_run) if latest_run else None,
        "delivery_summary": deliveries,
        "cost_summary": costs,
    }


def cmd_run_sample(cfg: AppConfig, db: Database, snapshot_path: Path) -> dict[str, Any]:
    """1단계·2단계 첫 납품물(비공개 견본 1판 -> 편집자 수정 2판 -> 차이 비교 -> 시험 발송 -> 백업 검증)을 일괄 실행한다."""
    db.init_schema()
    db.sync_sources_from_registry(cfg.source_registry_path)

    ingest_res = ingest_snapshot_file(db, snapshot_path)
    cluster_res = process_unclustered_documents(db, cfg)

    issue_date = now_kst().strftime("%Y-%m-%d")
    issue_number = f"SAMPLE-{now_kst().strftime('%Y%m%d')}-01"
    draft_res = build_issue_draft(db, cfg, issue_date, issue_number)
    issue_id = draft_res["issue_id"]

    rev1_paths = export_revision_outputs(db, cfg, issue_id, 1)

    # 담당자(주 편집자 100001) 수정 시뮬레이션: 1번 기사 제목 보강 + 확인사항을 본부 확인용으로 다듬기
    rev1_bundle = load_revision_bundle(db, issue_id, 1)
    first_item = rev1_bundle["active_items"][0]
    primary_editor = sorted(cfg.primary_editor_ids)[0]
    edit1 = apply_item_edit(
        db,
        cfg,
        issue_id=issue_id,
        expected_revision_no=1,
        editor_id=primary_editor,
        item_order=int(first_item["item_order"]),
        operation="edit_title",
        new_value=f"[핵심] {first_item['headline']}",
    )
    deputy_editor = sorted(cfg.deputy_editor_ids)[0] if cfg.deputy_editor_ids else primary_editor
    edit2 = apply_item_edit(
        db,
        cfg,
        issue_id=issue_id,
        expected_revision_no=2,
        editor_id=deputy_editor,
        item_order=int(first_item["item_order"]),
        operation="edit_check",
        new_value=f"{first_item['branch_check_note']} (본부·지부 공동 점검 권고)",
    )

    diffs = diff_revisions(db, issue_id, 1, 3)

    # 최신 판(3판) 승인 및 시험 채널(dry_run) 발송
    dest_channel = sorted(cfg.tg_allowed_channel_ids)[0]
    approval = approve_and_reserve_deliveries(
        db,
        cfg,
        issue_id=issue_id,
        expected_revision_no=3,
        editor_id=primary_editor,
        telegram_destination=dest_channel,
    )
    dispatch = dispatch_reserved_deliveries(db, cfg, issue_id, 3)
    kakao_confirm = confirm_kakao_manual_delivery(db, cfg, issue_id, 3, primary_editor)

    # 백업 및 임시 복원 검증
    backup_file = backup_sqlite_db(cfg.db_path, cfg.backup_dir)
    restore_verify = verify_backup_restore_and_rebuild(backup_file, cfg)

    return {
        "mode": "dry_run_sample" if cfg.tg_dry_run else "live_channel",
        "ingest": ingest_res,
        "clustering": {
            "accepted_count": len(cluster_res["accepted"]),
            "dropped_count": len(cluster_res["dropped"]),
            "accepted": cluster_res["accepted"],
            "dropped": cluster_res["dropped"],
        },
        "draft_rev1": {**draft_res, "outputs": {k: str(v) for k, v in rev1_paths.items()}},
        "edits": [edit1, edit2],
        "diff_rev1_to_rev3": diffs,
        "approval": approval,
        "dispatch": dispatch,
        "kakao_manual_confirm": kakao_confirm,
        "backup_restore_verify": restore_verify,
        "status_report": build_status_report(db),
    }



def _resolve_default_since_date(db: Database, issue_date: str) -> str:
    """직전 발행 호가 있으면 그 발행일 이후, 없으면 최근 7일(화·목 주기) 기준일을 반환한다."""
    from datetime import date, timedelta
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT MAX(issue_date) AS last_date FROM issues WHERE status IN ('approved', 'published')"
        ).fetchone()
        if row and row["last_date"]:
            return str(row["last_date"])
    finally:
        conn.close()
    dt = date.fromisoformat(issue_date)
    return (dt - timedelta(days=7)).isoformat()


def cmd_daily_run(
    cfg: AppConfig,
    db: Database,
    *,
    auto_publish: bool = False,
    fallback_snapshot: Path | None = None,
    since_date: str | None = None,
    until_date: str | None = None,
) -> dict[str, Any]:
    """매일 오전 08:30 KST 실행용 일괄 파이프라인.

    1) 활성화된 언론사 RSS + 교육부 공식 자료 수집
    2) 중복 제거·후속 분리·노동현안 스코어링
    3) 오늘 호수(DAILY-YYYYMMDD) 초안 및 모바일 HTML·텔레그램·카카오 전달문 생성
    4) auto_publish=True일 때 지정 채널로 원자적 승인·발송 (기본 False: 관리자 검수 대기)
    """
    db.init_schema()
    db.sync_sources_from_registry(cfg.source_registry_path)

    collect_res = run_live_collection(db, cfg)
    used_fallback = False
    if collect_res["new_documents"] == 0 and fallback_snapshot and fallback_snapshot.exists():
        # 테스트/네트워크 미연결 환경에서 지정 시 스냅샷 보조 적재
        ingest_snapshot_file(db, fallback_snapshot)
        used_fallback = True

    cluster_res = process_unclustered_documents(db, cfg)
    issue_date = now_kst().strftime("%Y-%m-%d")
    issue_number = f"DAILY-{now_kst().strftime('%Y%m%d')}"
    eff_since = since_date or _resolve_default_since_date(db, issue_date)
    eff_until = until_date or issue_date
    draft_res = build_issue_draft(
        db,
        cfg,
        issue_date,
        issue_number,
        since_date=eff_since,
        until_date=eff_until,
        exclude_previously_published=True,
    )
    issue_id = draft_res["issue_id"]
    rev_no = draft_res["revision_no"]
    outputs = export_revision_outputs(db, cfg, issue_id, rev_no)
    web_pub = publish_web_site(db, cfg, issue_id, rev_no) if draft_res["item_count"] > 0 else None

    result: dict[str, Any] = {
        "issue_date": issue_date,
        "issue_number": issue_number,
        "date_window": {"since": eff_since, "until": eff_until},
        "revision_no": rev_no,
        "collection": collect_res,
        "used_fallback_snapshot": used_fallback,
        "accepted_count": len(cluster_res["accepted"]),
        "dropped_count": len(cluster_res["dropped"]),
        "item_count": draft_res["item_count"],
        "outputs": {k: str(v) for k, v in outputs.items()},
        "web_publish": web_pub,
        "publish_mode": "auto_publish" if (auto_publish or cfg.auto_publish) else "awaiting_editor_approval",
        "tg_dry_run": cfg.tg_dry_run,
    }

    if (auto_publish or cfg.auto_publish) and draft_res["item_count"] > 0:
        editor_id = sorted(cfg.primary_editor_ids)[0]
        dest_channel = sorted(cfg.tg_allowed_channel_ids)[0]
        approval = approve_and_reserve_deliveries(
            db,
            cfg,
            issue_id=issue_id,
            expected_revision_no=rev_no,
            editor_id=editor_id,
            telegram_destination=dest_channel,
        )
        dispatch = dispatch_reserved_deliveries(db, cfg, issue_id, rev_no)
        result["approval"] = approval
        result["dispatch"] = dispatch

    return result


def cmd_scheduled_publish(cfg: AppConfig, db: Database) -> dict[str, Any]:
    """launchd 화·목 08:30 정기 실행용 순수 Python 엔트리포인트 (/bin/bash TCC 차단 우회)."""
    import subprocess

    result = cmd_daily_run(cfg, db, auto_publish=True)
    git_status: dict[str, Any] = {"pushed": False, "reason": "no_remote"}
    try:
        remote = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cfg.base_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        if remote.returncode == 0 and remote.stdout.strip():
            diff = subprocess.run(
                ["git", "status", "--porcelain", "docs/"],
                cwd=str(cfg.base_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if diff.stdout.strip():
                subprocess.run(["git", "add", "docs/"], cwd=str(cfg.base_dir), check=True)
                subprocess.run(
                    ["git", "commit", "-m", f"Publish 국공립대본부 노동 이슈 ({result['issue_date']})"],
                    cwd=str(cfg.base_dir),
                    check=True,
                )
                push = subprocess.run(
                    ["git", "push", "origin", "main"],
                    cwd=str(cfg.base_dir),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                git_status = {
                    "pushed": push.returncode == 0,
                    "stderr": push.stderr.strip()[:200] if push.returncode != 0 else "",
                }
            else:
                git_status = {"pushed": False, "reason": "no_docs_changes"}
    except Exception as exc:
        git_status = {"pushed": False, "error": str(exc)}
    result["git_pages_deploy"] = git_status
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="newsletter", description="국공립대본부 지부장 소식지 자동화 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="SQLite 스키마 초기화 및 출처대장 동기화")
    sub.add_parser("collect", help="활성화된 공식 출처 라이브 수집 실행")

    p_snap = sub.add_parser("ingest-snapshot", help="검증된 공식 자료 JSON 스냅샷 적재")
    p_snap.add_argument("path", help="스냅샷 JSON 파일 경로")

    p_man = sub.add_parser("add-manual", help="편집자 수동 링크 또는 제보 등록")
    p_man.add_argument("--url", required=True)
    p_man.add_argument("--title", required=True)
    p_man.add_argument("--why", required=True, help="왜 중요한가 한 줄 요약")
    p_man.add_argument("--internal", action="store_true", help="내부 메모 여부(외부 AI·카드 제외)")

    p_draft = sub.add_parser("build-draft", help="미분류 문서 클러스터링 및 일일 초안 생성")
    p_draft.add_argument("--issue-number", required=True)
    p_draft.add_argument("--date", default=now_kst().strftime("%Y-%m-%d"))

    sub.add_parser("status", help="출처 상태·발송 집계·비용 요약 출력")
    sub.add_parser("backup-verify", help="SQLite 백업 및 임시 복원·재생성 검증")

    p_daily = sub.add_parser("daily-run", help="매일 08:30 KST 정기 수집·큐레이션·초안(옵션 시 자동 발송)")
    p_daily.add_argument("--auto-publish", action="store_true", help="승인 후 지정 텔레그램 채널에 즉시 발송")
    p_daily.add_argument("--fallback-snapshot", default="", help="신규 수집 0건 시 사용할 보조 스냅샷 경로(시험용)")
    p_daily.add_argument("--since", default="", help="수집 기사 발행일 하한 (YYYY-MM-DD, 미지정 시 직전 발행일 이후)")
    p_daily.add_argument("--until", default="", help="수집 기사 발행일 상한 (YYYY-MM-DD, 미지정 시 오늘)")

    sub.add_parser("publish-web", help="최신 소식지를 GitHub Pages용 docs/index.html 및 docs/archive/로 내보내기")
    sub.add_parser("scheduled-publish", help="launchd 화·목 08:30 정기 수집·텔레그램 발송·GitHub Pages 자동 푸시")

    p_preview = sub.add_parser("push-preview", help="최신 소식지 본문 및 HTML 파일을 텔레그램 봇으로 즉시 발송")
    p_preview.add_argument("--chat-id", default="", help="대상 chat_id (미지정 시 최근 /start 사용자 자동 감지)")

    p_sample = sub.add_parser("run-sample", help="실제 공식 자료 기반 비공개 견본·수정·시험발송 일괄 실행")
    p_sample.add_argument(
        "--snapshot",
        default="data/verified_official_2026_12.json",
        help="공식 자료 스냅샷 경로",
    )

    args = parser.parse_args(argv)
    cfg = AppConfig.load()
    cfg.ensure_dirs()
    db = Database(cfg.db_path)

    if args.command == "init-db":
        db.init_schema()
        n = db.sync_sources_from_registry(cfg.source_registry_path)
        print(json.dumps({"initialized": True, "db_path": str(cfg.db_path), "sources_synced": n}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "collect":
        res = run_live_collection(db, cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ingest-snapshot":
        res = ingest_snapshot_file(db, Path(args.path))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "add-manual":
        doc_id, st = add_manual_link(db, args.url, args.title, args.why, is_internal_memo=args.internal)
        print(json.dumps({"doc_id": doc_id, "status": st}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-draft":
        cl = process_unclustered_documents(db, cfg)
        dr = build_issue_draft(db, cfg, args.date, args.issue_number)
        paths = export_revision_outputs(db, cfg, dr["issue_id"], dr["revision_no"])
        print(
            json.dumps(
                {"clustering": cl, "draft": dr, "outputs": {k: str(v) for k, v in paths.items()}},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "status":
        print(json.dumps(build_status_report(db), ensure_ascii=False, indent=2))
        return 0

    if args.command == "backup-verify":
        bk = backup_sqlite_db(cfg.db_path, cfg.backup_dir)
        ver = verify_backup_restore_and_rebuild(bk, cfg)
        print(json.dumps(ver, ensure_ascii=False, indent=2))
        return 0

    if args.command == "daily-run":
        fb = Path(args.fallback_snapshot) if args.fallback_snapshot else None
        if fb and not fb.is_absolute():
            fb = (cfg.base_dir / fb).resolve()
        res = cmd_daily_run(cfg, db, auto_publish=args.auto_publish, fallback_snapshot=fb, since_date=args.since or None, until_date=args.until or None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "publish-web":
        res = publish_web_site(db, cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "scheduled-publish":
        res = cmd_scheduled_publish(cfg, db)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "push-preview":
        res = send_latest_preview_to_telegram(db, cfg, chat_id=args.chat_id or None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "run-sample":
        snap = Path(args.snapshot)
        if not snap.is_absolute():
            snap = (cfg.base_dir / snap).resolve()
        res = cmd_run_sample(cfg, db, snap)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
