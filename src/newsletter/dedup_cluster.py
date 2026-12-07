"""중복 기사 묶기 및 후속 보도·별개 사건 분리 엔진.

- 동일 보도자료 전재: 대표 사건 아래 reprint로 묶음 (독립 근거로 중복 계산하지 않음)
- 별개 대학 사건: 제목 유사도가 높아도 대상 대학이 다르면 분리 유지
- 단계 변화(검토 -> 의결, 예산안 -> 확정, 노조 요구 -> 대학 답변): 후속 사건(is_followup_of)으로 연결
- 독자 취재·반론: 관점(independent_reporting / rebuttal)을 event_perspectives에 보존
- 경계 점수(0.35~0.55): 자동 병합을 유보하고 needs_manual_review=1 표시
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .config import now_kst_iso
from .db import Database
from .scoring import ScoringResult, TaxonomyScorer

REBUTTAL_MARKERS = ("반론", "반박", "해명", "설명자료", "대학 측", "입장 발표", "답변")
INDEPENDENT_MARKERS = ("단독", "현장", "인터뷰", "르포", "확인 결과")

# 동일 사안이 여러 채널에 중복 올라올 때 대표 출처 우선순위
# (소관 부처 상세 정책자료실 > 소관 부처 보도자료·의안 > 정부 통합 정책브리핑 > 전문지 > 일반 언론)
SOURCE_AUTHORITY_RANK: dict[str, int] = {
    "moel_policy_data": 100,
    "moe_policy_univ": 100,
    "moel_press": 85,
    "moe_press": 85,
    "moe_explain": 85,
    "assembly_bills": 85,
    "korea_kr_policy": 70,
    "mcst_policy_blog_rss": 65,
    "labortoday_law_rss": 58,
    "labortoday_rss": 55,
    "unn_rss": 55,
    "kyosu_rss": 55,
    "google_news_public_labor_rss": 40,
    "google_news_union_rss": 40,
    "google_news_univ_policy_rss": 40,
}


def source_authority_rank(source_id: str) -> int:
    return SOURCE_AUTHORITY_RANK.get(source_id or "", 20)


def char_ngrams(text: str, n: int = 3) -> set[str]:
    cleaned = re.sub(r"[^0-9A-Za-z가-힣]", "", text or "")
    if len(cleaned) < n:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + n] for i in range(len(cleaned) - n + 1)}


def jaccard_3gram(a: str, b: str) -> float:
    sa = char_ngrams(a, 3)
    sb = char_ngrams(b, 3)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _event_key_for(title: str, universities: list[str], stage: str) -> str:
    seed = f"{','.join(sorted(universities))}|{stage}|{re.sub(r'\\s+', '', title)[:40]}"
    return hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]


def cluster_document_into_events(
    db: Database,
    scorer: TaxonomyScorer,
    doc: dict[str, Any],
    score: ScoringResult,
) -> dict[str, Any]:
    """문서 1건을 기존 사건과 비교해 병합·후속연결·신규생성 중 하나를 결정한다."""
    conn = db.connect()
    try:
        existing_events = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY event_id DESC LIMIT 100").fetchall()]
        existing_link = conn.execute(
            "SELECT * FROM event_perspectives WHERE doc_id = ?",
            (doc["doc_id"],),
        ).fetchone()
    finally:
        conn.close()

    if existing_link:
        return {"action": "already_linked", "event_id": int(existing_link["event_id"])}

    doc_univs = set(score.universities)
    doc_text = f"{doc['title']} {doc.get('excerpt', '')}"
    stage_ranks = scorer.stage_keywords
    doc_stage_rank = stage_ranks.get(score.stage, 0)

    best_match: tuple[float, dict[str, Any]] | None = None
    for ev in existing_events:
        ev_univs = set(json.loads(ev["target_universities_json"]))
        # 핵심 규칙: 대상 대학이 명확히 다르면 제목이 비슷해도 절대 병합하지 않는다.
        if doc_univs and ev_univs and doc_univs.isdisjoint(ev_univs):
            continue

        sim = jaccard_3gram(doc["title"], ev["title"])
        if best_match is None or sim > best_match[0]:
            best_match = (sim, ev)

    ts = now_kst_iso()

    if best_match is not None:
        sim, ev = best_match
        ev_stage = ev["stage"]
        ev_stage_rank = stage_ranks.get(ev_stage, 0)
        is_rebuttal = any(k in doc_text for k in REBUTTAL_MARKERS) and (
            doc.get("speaker_label", "") != "" and doc.get("speaker_label") not in ev["title"]
        )
        is_independent = any(k in doc_text for k in INDEPENDENT_MARKERS)

        # 1) 반론·독자 취재 -> 같은 사건 아래 관점으로 보존 (독립 취재 수 증가)
        if sim >= 0.35 and (is_rebuttal or is_independent):
            rel = "rebuttal" if is_rebuttal else "independent_reporting"
            with db.transaction() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO event_perspectives (
                        event_id, doc_id, relation_type, speaker_label, key_point, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ev["event_id"], doc["doc_id"], rel, score.speaker_label, doc.get("excerpt", "")[:240], ts),
                )
                conn.execute(
                    "UPDATE events SET independent_count = independent_count + 1, updated_at = ? WHERE event_id = ?",
                    (ts, ev["event_id"]),
                )
            return {
                "action": f"perspective_{rel}",
                "event_id": int(ev["event_id"]),
                "similarity": round(sim, 3),
            }

        # 2) 단계가 진전된 경우 -> 후속 사건으로 신규 생성하고 is_followup_of 연결
        if sim >= 0.30 and ev_stage != score.stage and doc_stage_rank > ev_stage_rank:
            with db.transaction() as conn:
                ekey = _event_key_for(doc["title"], score.universities, score.stage)
                cur = conn.execute(
                    """
                    INSERT INTO events (
                        event_key, title, category, section_code, stage,
                        target_universities_json, target_job_groups_json,
                        is_followup_of, priority_score, needs_manual_review,
                        representative_doc_id, reprint_count, independent_count,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 'followup_correction', ?, ?, ?, ?, ?, 0, ?, 0, 1, ?, ?)
                    """,
                    (
                        f"{ekey}_{doc['doc_id']}",
                        doc["title"],
                        score.category,
                        score.stage,
                        json.dumps(score.universities, ensure_ascii=False),
                        json.dumps(score.job_groups, ensure_ascii=False),
                        ev["event_id"],
                        score.priority_score + 10.0,
                        doc["doc_id"],
                        ts,
                        ts,
                    ),
                )
                new_ev_id = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO event_perspectives (
                        event_id, doc_id, relation_type, speaker_label, key_point, created_at
                    ) VALUES (?, ?, 'followup', ?, ?, ?)
                    """,
                    (new_ev_id, doc["doc_id"], score.speaker_label, doc.get("excerpt", "")[:240], ts),
                )
            return {
                "action": "followup_created",
                "event_id": new_ev_id,
                "parent_event_id": int(ev["event_id"]),
                "similarity": round(sim, 3),
            }

        # 3) 높은 유사도 + 동일 단계 -> 중복 묶기 (소관 부처 정책자료실 등 공식 권위 출처가 더 높으면 대표 문서 승격)
        if sim >= 0.55 and ev_stage == score.stage:
            with db.transaction() as conn:
                rep_row = conn.execute(
                    "SELECT source_id FROM raw_documents WHERE doc_id = ?",
                    (ev["representative_doc_id"],),
                ).fetchone()
                rep_rank = source_authority_rank(rep_row["source_id"] if rep_row else "")
                new_rank = source_authority_rank(doc.get("source_id", ""))
                if new_rank > rep_rank:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO event_perspectives (
                            event_id, doc_id, relation_type, speaker_label, key_point, created_at
                        ) VALUES (?, ?, 'primary', ?, ?, ?)
                        """,
                        (ev["event_id"], doc["doc_id"], score.speaker_label, "공식 원출처 승격", ts),
                    )
                    conn.execute(
                        """
                        UPDATE events
                        SET representative_doc_id = ?, title = ?, priority_score = MAX(priority_score, ?),
                            reprint_count = reprint_count + 1, updated_at = ?
                        WHERE event_id = ?
                        """,
                        (doc["doc_id"], doc["title"], score.priority_score, ts, ev["event_id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO event_perspectives (
                            event_id, doc_id, relation_type, speaker_label, key_point, created_at
                        ) VALUES (?, ?, 'reprint', ?, ?, ?)
                        """,
                        (ev["event_id"], doc["doc_id"], score.speaker_label, "동일 자료 전재", ts),
                    )
                    conn.execute(
                        "UPDATE events SET reprint_count = reprint_count + 1, updated_at = ? WHERE event_id = ?",
                        (ts, ev["event_id"]),
                    )
            return {
                "action": "merged_reprint",
                "event_id": int(ev["event_id"]),
                "similarity": round(sim, 3),
            }

        # 4) 경계 점수(0.35 <= sim < 0.55) -> 자동 병합 유보, 신규 사건 + 수동 검토 표시
        if 0.35 <= sim < 0.55:
            return _create_new_event(db, doc, score, ts, needs_manual_review=True, similarity=sim)

    return _create_new_event(db, doc, score, ts, needs_manual_review=False, similarity=0.0)


def _create_new_event(
    db: Database,
    doc: dict[str, Any],
    score: ScoringResult,
    ts: str,
    needs_manual_review: bool,
    similarity: float,
) -> dict[str, Any]:
    ekey = f"{_event_key_for(doc['title'], score.universities, score.stage)}_{doc['doc_id']}"
    with db.transaction() as conn:
        cur = conn.execute(
            """
            INSERT INTO events (
                event_key, title, category, section_code, stage,
                target_universities_json, target_job_groups_json,
                is_followup_of, priority_score, needs_manual_review,
                representative_doc_id, reprint_count, independent_count,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0, 1, ?, ?)
            """,
            (
                ekey,
                doc["title"],
                score.category,
                score.section_code,
                score.stage,
                json.dumps(score.universities, ensure_ascii=False),
                json.dumps(score.job_groups, ensure_ascii=False),
                score.priority_score,
                int(needs_manual_review),
                doc["doc_id"],
                ts,
                ts,
            ),
        )
        ev_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO event_perspectives (
                event_id, doc_id, relation_type, speaker_label, key_point, created_at
            ) VALUES (?, ?, 'primary', ?, ?, ?)
            """,
            (ev_id, doc["doc_id"], score.speaker_label, doc.get("excerpt", "")[:240], ts),
        )
    return {
        "action": "created_pending_merge_review" if needs_manual_review else "created_new",
        "event_id": ev_id,
        "similarity": round(similarity, 3),
    }
