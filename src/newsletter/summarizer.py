"""근거 연결 요약기 및 일일 초안(호·판본) 생성 모듈.

- 원자료와 주장 문장을 1:1 연결하고, 원문에 없는 숫자·기한·확정 표현을 검사한다.
- '지부 확인사항'은 편집 제안(editor_suggestion)으로 기본 표시한다.
- 예산 초과·모델 장애·권한 제한 시 규칙 기반 안전 요약(검증 링크+사실 발췌)으로 자동 축소한다.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from .compliance import (
    can_send_to_external_ai,
    sanitize_public_card_text,
    verify_summary_against_source,
)
from .config import AppConfig, now_kst_iso
from .db import Database

PROMPT_VERSION = "v1.0-grounded-2026-12-06"
HIGH_RISK_PATTERNS = re.compile(r"(\d+\s*(?:억|조|만|원|%|명)|마감|기한|시행령|국무회의|법안|의결|임금|수당|판결)")


def _build_target_label(univs: list[str], jobs: list[str]) -> str:
    parts: list[str] = []
    if univs:
        parts.append("·".join(univs[:3]) + (" 외" if len(univs) > 3 else ""))
    if jobs:
        parts.append("·".join(jobs[:2]))
    return " / ".join(parts) if parts else "국공립대 공통"


def _rule_based_card(
    event: dict[str, Any],
    doc: dict[str, Any],
    perspectives: list[dict[str, Any]],
) -> dict[str, Any]:
    """원자료에 근거한 결정적(deterministic) 규칙 기반 카드를 생성한다."""
    univs = json.loads(event["target_universities_json"])
    jobs = json.loads(event["target_job_groups_json"])
    target_label = _build_target_label(univs, jobs)
    excerpt = (doc.get("excerpt") or "").strip()
    title = (doc.get("title") or event["title"]).strip()
    speaker = doc.get("speaker_label") or "공식 출처"

    # 확인된 내용: 원문 발췌에서 상위 2문장만 사용(원문 없는 사실 생성 금지)
    if excerpt:
        sentences = [s.strip() for s in re.split(r"(?<=[.다])\s+", excerpt) if s.strip()]
        confirmed_facts = " ".join(sentences[:2])
    else:
        confirmed_facts = f"{speaker} 기준 '{title}' 게시물이 등록되었습니다. 세부 내용은 원문 링크에서 직접 확인이 필요합니다."

    # 반론/독자 취재 관점이 붙어 있으면 별도 표시
    extra_notes = [
        f"[{p['speaker_label'] or p['relation_type']}] {p['key_point']}"
        for p in perspectives
        if p["relation_type"] in {"rebuttal", "independent_reporting"} and p.get("key_point")
    ]
    if extra_notes:
        confirmed_facts = f"{confirmed_facts} (추가 관점: {' / '.join(extra_notes[:2])})"

    # 지부 확인사항 (항상 편집 제안으로 작성, 원문에 없는 기한·임금 확정 추정 금지)
    if event["category"] == "대학재정":
        branch_check = (
            "해당 지부는 대학 사업계획서 및 세부 예산안에서 인력 충원·인건비 반영 여부를 확인할 수 있습니다. "
            "이 자료만으로 직원 임금·처우 변동 여부를 단정하기는 어렵습니다."
        )
    elif event["category"] == "법령·제도":
        branch_check = (
            f"현재 원자료에서 확인된 단계는 '{event['stage']}'입니다. "
            "소속 대학의 학칙·규정 개정 예고나 정원·인사 기준 변동 여부를 점검할 수 있습니다."
        )
    elif event["category"] == "노동·교섭":
        branch_check = (
            "적용 직종·고용형태 범위를 원자료에서 확인하고, 지부 단체협약·임금교섭 안건과의 연관성을 검토할 수 있습니다."
        )
    else:
        branch_check = "원문 자료를 확인해 소속 대학·직종 업무량이나 인력 배치에 미치는 영향을 점검할 수 있습니다."

    # 근거 날짜 표시 (발표일·수정일 분리)
    dates_parts: list[str] = []
    if doc.get("published_at"):
        dates_parts.append(f"발표·등록 {doc['published_at']}")
    if doc.get("modified_at") and doc.get("modified_at") != doc.get("published_at"):
        dates_parts.append(f"수정 {doc['modified_at']}")
    evidence_dates = " · ".join(dates_parts) if dates_parts else f"수집 {doc.get('collected_at', '')[:10]}"

    reprint_count = int(event.get("reprint_count", 0))
    independent_count = int(event.get("independent_count", 1))
    evidence_summary = f"{speaker} 원자료 (독립 근거 {independent_count}건"
    if reprint_count > 0:
        evidence_summary += f", 전재 묶음 {reprint_count}건 별도"
    evidence_summary += ")"

    flags = verify_summary_against_source(title, excerpt, confirmed_facts, branch_check)
    if HIGH_RISK_PATTERNS.search(f"{title} {excerpt}"):
        flags.append("고위험 항목(수치·법령·임금·기한) — 편집자 원문 대조 권장")
    if event.get("needs_manual_review"):
        flags.append("경계 유사도 사건 — 병합 여부 수동 확인 필요")

    return {
        "category_tag": event["category"],
        "target_label": target_label,
        "headline": sanitize_public_card_text(title),
        "confirmed_facts": sanitize_public_card_text(confirmed_facts),
        "branch_check_note": sanitize_public_card_text(branch_check),
        "action_type": "editor_suggestion",
        "speaker_attribution": speaker,
        "evidence_summary": evidence_summary,
        "evidence_url": doc.get("raw_url") or doc["canonical_url"],
        "evidence_dates": evidence_dates,
        "image_url": doc.get("image_url", ""),
        "image_credit": doc.get("image_credit", ""),
        "verification_flags": flags,
    }


def summarize_event_with_policy(
    db: Database,
    cfg: AppConfig,
    event: dict[str, Any],
    doc: dict[str, Any],
    source_row: dict[str, Any],
    perspectives: list[dict[str, Any]],
    run_date: str,
) -> tuple[dict[str, Any], str]:
    """권한·예산·캐시 정책을 준수하며 사건 카드를 생성한다.

    반환: (card_dict, mode ['rule_only', 'cache_hit', 'fallback_budget', 'fallback_permission'])
    """
    t0 = time.monotonic()
    allowed_ai, reason = can_send_to_external_ai(source_row, doc)

    # 내부 메모·권한 없는 출처·제3자 저작권 자료는 외부 AI 호출을 원천 차단하고 규칙 안전 카드로 처리
    if not allowed_ai:
        card = _rule_based_card(event, doc, perspectives)
        card["verification_flags"].append(f"외부 AI 제외: {reason}")
        db.log_cost(run_date, "summarize", "rule_only", 0, 0, 0.0, int((time.monotonic() - t0) * 1000))
        return card, "fallback_permission"

    # 일일 예산 초과 시 즉시 규칙 기반으로 축소
    spent = db.get_daily_spent_krw(run_date)
    if cfg.llm_provider != "none" and spent >= cfg.daily_budget_krw:
        card = _rule_based_card(event, doc, perspectives)
        card["verification_flags"].append(
            f"일 예산({cfg.daily_budget_krw:.0f}원) 도달로 규칙 요약 축소(사용 {spent:.0f}원)"
        )
        db.log_audit("budget_limit_fallback", "system", {"run_date": run_date, "spent_krw": spent})
        db.log_cost(run_date, "summarize", "rule_only", 0, 0, 0.0, int((time.monotonic() - t0) * 1000))
        return card, "fallback_budget"

    # 캐시 키: 내용 지문 + 모델 + 프롬프트 버전 + AI 허용 여부
    model_name = (
        cfg.llm_high_model
        if (cfg.llm_provider != "none" and HIGH_RISK_PATTERNS.search(f"{doc['title']} {doc.get('excerpt', '')}"))
        else (cfg.llm_light_model if cfg.llm_provider != "none" else "rule_only")
    )
    cache_seed = f"{doc['body_hash']}|{model_name}|{PROMPT_VERSION}|ai={int(allowed_ai)}"
    cache_key = hashlib.sha256(cache_seed.encode("utf-8")).hexdigest()

    conn = db.connect()
    try:
        cached = conn.execute("SELECT response_json FROM llm_cache WHERE cache_key = ?", (cache_key,)).fetchone()
    finally:
        conn.close()

    if cached:
        return json.loads(cached["response_json"]), "cache_hit"

    # MVP 기본값(llm_provider == 'none') 또는 API 키 미설정 시 결정적 규칙 기반 요약 실행
    card = _rule_based_card(event, doc, perspectives)
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO llm_cache (cache_key, model_name, prompt_version, response_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cache_key, model_name, PROMPT_VERSION, json.dumps(card, ensure_ascii=False), now_kst_iso()),
        )
    db.log_cost(run_date, "summarize", model_name, 0, 0, 0.0, int((time.monotonic() - t0) * 1000))
    return card, "rule_only"


def build_issue_draft(
    db: Database,
    cfg: AppConfig,
    issue_date: str,
    issue_number: str,
    max_items: int = 8,
) -> dict[str, Any]:
    """수집·클러스터링된 사건으로 일자별 초안(1판)을 생성한다.

    중요 이슈가 1건이면 1건만 싣고(건수 고정 금지), 자료가 없으면 0건 초안과 안내 상태를 반환한다.
    """
    conn = db.connect()
    try:
        events = [
            dict(r)
            for r in conn.execute(
                """
                SELECT e.*, d.doc_id, d.source_id, d.canonical_url, d.raw_url, d.title AS doc_title,
                       d.excerpt, d.body_hash, d.published_at, d.modified_at, d.collected_at,
                       d.has_third_party_rights, d.is_internal_memo, d.speaker_label,
                       d.image_url, d.image_credit
                FROM events e
                JOIN raw_documents d ON d.doc_id = e.representative_doc_id
                WHERE d.is_internal_memo = 0
                ORDER BY
                    CASE e.section_code
                        WHEN 'action_today' THEN 1
                        WHEN 'national_policy' THEN 2
                        WHEN 'branch_field' THEN 3
                        WHEN 'followup_correction' THEN 4
                        ELSE 5
                    END,
                    e.priority_score DESC,
                    e.event_id DESC
                LIMIT ?
                """,
                (max_items,),
            ).fetchall()
        ]
        sources_map = {
            r["source_id"]: dict(r)
            for r in conn.execute("SELECT * FROM sources").fetchall()
        }
        perspectives_by_event: dict[int, list[dict[str, Any]]] = {}
        for ev in events:
            persp = [
                dict(p)
                for p in conn.execute(
                    "SELECT * FROM event_perspectives WHERE event_id = ?",
                    (ev["event_id"],),
                ).fetchall()
            ]
            perspectives_by_event[int(ev["event_id"])] = persp
    finally:
        conn.close()

    ts = now_kst_iso()
    with db.transaction() as conn:
        existing_issue = conn.execute(
            "SELECT * FROM issues WHERE issue_number = ?",
            (issue_number,),
        ).fetchone()
        if existing_issue:
            issue_id = int(existing_issue["issue_id"])
            rev_no = int(existing_issue["current_revision_no"]) + 1
            conn.execute(
                "UPDATE issue_revisions SET status = 'superseded' WHERE issue_id = ? AND status IN ('draft', 'active_review')",
                (issue_id,),
            )
            conn.execute(
                "UPDATE issues SET current_revision_no = ?, status = 'review', updated_at = ? WHERE issue_id = ?",
                (rev_no, ts, issue_id),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO issues (issue_date, issue_number, status, current_revision_no, created_at, updated_at)
                VALUES (?, ?, 'review', 1, ?, ?)
                """,
                (issue_date, issue_number, ts, ts),
            )
            issue_id = int(cur.lastrowid)
            rev_no = 1

        cur_rev = conn.execute(
            """
            INSERT INTO issue_revisions (
                issue_id, revision_no, parent_revision_no, status, created_by, change_summary, created_at
            ) VALUES (?, ?, ?, 'active_review', 'system', ?, ?)
            """,
            (
                issue_id,
                rev_no,
                rev_no - 1 if rev_no > 1 else None,
                "자동 초안 생성" if rev_no == 1 else "재생성 초안",
                ts,
            ),
        )
        revision_id = int(cur_rev.lastrowid)

    created_items = 0
    modes: list[str] = []
    for idx, ev in enumerate(events, start=1):
        doc_dict = {
            "doc_id": ev["doc_id"],
            "source_id": ev["source_id"],
            "canonical_url": ev["canonical_url"],
            "raw_url": ev["raw_url"],
            "title": ev["doc_title"],
            "excerpt": ev["excerpt"],
            "body_hash": ev["body_hash"],
            "published_at": ev["published_at"],
            "modified_at": ev["modified_at"],
            "collected_at": ev["collected_at"],
            "has_third_party_rights": ev["has_third_party_rights"],
            "is_internal_memo": ev["is_internal_memo"],
            "speaker_label": ev["speaker_label"],
            "image_url": ev.get("image_url", ""),
            "image_credit": ev.get("image_credit", ""),
        }
        src_row = sources_map.get(ev["source_id"], {})
        card, mode = summarize_event_with_policy(
            db,
            cfg,
            ev,
            doc_dict,
            src_row,
            perspectives_by_event.get(int(ev["event_id"]), []),
            issue_date,
        )
        modes.append(mode)

        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO revision_items (
                    revision_id, event_id, item_order, section_code, is_featured, excluded,
                    category_tag, target_label, headline, confirmed_facts, branch_check_note,
                    action_type, speaker_attribution, evidence_summary, evidence_url,
                    evidence_dates, image_url, image_credit, verification_flags_json, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    revision_id,
                    ev["event_id"],
                    idx,
                    ev["section_code"],
                    1 if idx == 1 else 0,
                    card["category_tag"],
                    card["target_label"],
                    card["headline"],
                    card["confirmed_facts"],
                    card["branch_check_note"],
                    card["action_type"],
                    card["speaker_attribution"],
                    card["evidence_summary"],
                    card["evidence_url"],
                    card["evidence_dates"],
                    card.get("image_url", ""),
                    card.get("image_credit", ""),
                    json.dumps(card["verification_flags"], ensure_ascii=False),
                    ts,
                ),
            )
        created_items += 1

    return {
        "issue_id": issue_id,
        "issue_number": issue_number,
        "revision_id": revision_id,
        "revision_no": rev_no,
        "item_count": created_items,
        "modes": modes,
    }
