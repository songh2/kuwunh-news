"""작업계획서 8장 인수시험 7개 영역 전체 자동화 테스트 스위트."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from newsletter.backup import backup_sqlite_db, verify_backup_restore_and_rebuild
from newsletter.cli import process_unclustered_documents
from newsletter.collectors import (
    CollectedItem,
    add_manual_link,
    run_live_collection,
    store_collected_item,
)
from newsletter.compliance import (
    ComplianceError,
    DEFAULT_BLOCKED_TOKENS,
    can_send_to_external_ai,
    verify_summary_against_source,
)
from newsletter.config import AppConfig
from newsletter.db import Database
from newsletter.dispatcher import (
    DeliveryTransportError,
    approve_and_reserve_deliveries,
    confirm_kakao_manual_delivery,
    create_correction_revision,
    dispatch_reserved_deliveries,
)
from newsletter.renderer import load_revision_bundle, render_kakao_copy_text, render_mobile_html
from newsletter.review_bot import ReviewPermissionError, StaleRevisionError, apply_item_edit, diff_revisions
from newsletter.scoring import TaxonomyScorer
from newsletter.summarizer import build_issue_draft, summarize_event_with_policy


class AcceptanceTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="newsletter_accept_"))
        self.repo_root = Path(__file__).resolve().parents[1]
        self.cfg = AppConfig(
            base_dir=self.repo_root,
            env="test",
            db_path=self.tmp / "test.db",
            output_dir=self.tmp / "output",
            backup_dir=self.tmp / "backups",
            log_dir=self.tmp / "logs",
            source_registry_path=self.repo_root / "config/source_registry.json",
            taxonomy_path=self.repo_root / "config/taxonomy.json",
            primary_editor_ids={100001},
            deputy_editor_ids={100002},
            tg_allowed_channel_ids={"-1000000000001"},
            tg_dry_run=True,
            daily_budget_krw=100.0,
        )
        self.cfg.ensure_dirs()
        self.db = Database(self.cfg.db_path)
        self.db.init_schema()
        self.db.sync_sources_from_registry(self.cfg.source_registry_path)
        self.scorer = TaxonomyScorer(self.cfg.taxonomy_path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. 편집 유용성: 제외어 감점 + 노동 신호 복원 + 소수 지부 보존
    def test_01_editorial_usefulness_demotion_restore_and_small_branch(self) -> None:
        plain_admission = {
            "title": "2027학년도 수시 경쟁률 발표 안내",
            "excerpt": "각 대학 수시 모집 경쟁률이 집계되었다.",
        }
        r_plain = self.scorer.score_document(plain_admission)
        self.assertFalse(r_plain.should_include)

        labor_admission = {
            "title": "수시 일정 변경에 따른 입학업무 직원 연장근로 및 수당 대책",
            "excerpt": "국립대 대학회계직·공무직 입학업무 담당자의 연장근로와 수당 보전 방안이 논의되었다.",
        }
        r_labor = self.scorer.score_document(labor_admission)
        self.assertTrue(r_labor.should_include)
        self.assertTrue(r_labor.restored_from_demotion)

        small_branch = {
            "title": "국립금오공과대학교 대학회계직 수당 개선 단체교섭 개시",
            "excerpt": "금오공대 지부에서 대학회계직 처우개선 교섭을 시작했다.",
        }
        r_small = self.scorer.score_document(small_branch)
        self.assertTrue(r_small.should_include)
        self.assertEqual(r_small.section_code, "branch_field")
        self.assertIn("국립금오공과대학교", r_small.universities)

    # 2. 근거 정확성: 원문 미확인 수치·확정 표현·발췌 부족 검출
    def test_02_evidence_accuracy_and_hallucination_guard(self) -> None:
        flags = verify_summary_against_source(
            source_title="거점국립대 지원 대상 3개교 선정",
            source_excerpt="교육부가 세 대학을 지원 대상으로 발표했다. 대학 한 곳당 약 700억 원이다.",
            summary_text="대학당 950억 원 지원과 함께 임금 인상 확정 및 12월 20일까지 지급된다.",
            branch_check_note="12월 10일까지 회신 바랍니다.",
        )
        joined = " ".join(flags)
        self.assertIn("원문 미확인 수치/기한", joined)
        self.assertIn("원문 근거 없는 확정 표현", joined)
        self.assertIn("회신 기한 자동 삽입", joined)

        short_flags = verify_summary_against_source("제목만 있음", "", "요약", "확인")
        self.assertTrue(any("발췌 분량 부족" in f for f in short_flags))

    # 3. 중복과 후속: 전재 묶기, 별개 대학 분리, URL 수정 판본, 단계 변화 후속, 반론 보존
    def test_03_dedup_reprint_separate_univ_followup_and_rebuttal(self) -> None:
        base_doc = "https://official.test/board/view"
        d1, _ = store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_press",
                raw_url=f"{base_doc}?boardID=294&boardSeq=20001&utm_source=test",
                title="거점국립대 육성사업 예산안 편성 및 인력 충원 검토",
                excerpt="교육부는 부산대학교와 전남대학교 거점국립대 예산안 편성 및 인력 충원 검토 계획을 발표했다.",
                speaker_label="교육부 발표",
            ),
        )
        d2, _ = store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_explain",
                raw_url=f"{base_doc}?boardID=340&boardSeq=20002",
                title="거점국립대 육성사업 예산안 편성 및 인력 충원 검토 안내",
                excerpt="교육부는 부산대학교와 전남대학교 거점국립대 예산안 편성 및 인력 충원 검토 계획을 발표했다.",
                speaker_label="교육부 발표",
            ),
        )
        d3, _ = store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_press",
                raw_url=f"{base_doc}?boardID=294&boardSeq=20003",
                title="강원대학교 육성사업 예산안 편성 및 인력 충원 검토",
                excerpt="강원대학교 자체 예산안 및 대학회계직 인력 충원 검토가 진행 중이다.",
                speaker_label="교육부 발표",
            ),
        )
        d1_same, st_upd = store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_press",
                raw_url=f"{base_doc}?boardID=294&boardSeq=20001",
                title="거점국립대 육성사업 예산안 편성 및 인력 충원 검토",
                excerpt="교육부는 부산대학교와 전남대학교 거점국립대 예산안 편성 및 인력 충원 검토 계획을 수정 발표했다.",
                modified_at="2026-12-06",
                speaker_label="교육부 발표",
            ),
        )
        self.assertEqual(d1, d1_same)
        self.assertEqual(st_upd, "updated_version")

        d4, _ = store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_press",
                raw_url=f"{base_doc}?boardID=294&boardSeq=20004",
                title="거점국립대 육성사업 예산 확정 및 인력 충원 확정",
                excerpt="교육부는 부산대학교와 전남대학교 거점국립대 육성사업 예산이 최종 확정되었다고 밝혔다.",
                speaker_label="교육부 발표",
            ),
        )
        d5, _ = store_collected_item(
            self.db,
            CollectedItem(
                source_id="union_hq_manual",
                raw_url="https://union.test/pnu-rebuttal-1",
                title="거점국립대 육성사업 예산안 편성 및 인력 충원 검토에 대한 대학 측 해명",
                excerpt="대학 측 설명에 따르면 인력 충원 규모는 아직 확정되지 않았다고 반박했다.",
                speaker_label="대학 측 설명",
            ),
        )

        res = process_unclustered_documents(self.db, self.cfg)
        actions = {a["doc_id"]: a["cluster"]["action"] for a in res["accepted"]}
        self.assertEqual(actions[d2], "merged_reprint")
        self.assertIn(actions[d3], {"created_new", "created_pending_merge_review"})
        self.assertEqual(actions[d4], "followup_created")
        self.assertEqual(actions[d5], "perspective_rebuttal")

        conn = self.db.connect()
        try:
            ver_cnt = conn.execute("SELECT COUNT(*) FROM raw_document_versions WHERE doc_id = ?", (d1,)).fetchone()[0]
            self.assertEqual(ver_cnt, 1)
            ev1 = conn.execute("SELECT reprint_count, independent_count FROM events WHERE representative_doc_id = ?", (d1,)).fetchone()
            self.assertEqual(ev1["reprint_count"], 1)
            self.assertEqual(ev1["independent_count"], 2)
        finally:
            conn.close()

    # 4. 권한과 비공개: 미허가 출처, 차단 제공처, 내부 메모 AI 차단, 무권한 승인, 구판 만료, OG 비유출
    def test_04_permissions_privacy_and_stale_revision(self) -> None:
        with self.assertRaises(ComplianceError):
            store_collected_item(
                self.db,
                CollectedItem(
                    source_id="regional_press_pending",
                    raw_url="https://regional.test/news/1",
                    title="미검증 언론 기사",
                    excerpt="본문",
                ),
            )

        blocked_token = DEFAULT_BLOCKED_TOKENS[0]
        with self.assertRaises(ComplianceError):
            store_collected_item(
                self.db,
                CollectedItem(
                    source_id="moe_press",
                    raw_url=f"https://search.{blocked_token}.com/api/item",
                    title="차단 제공처 검색 결과",
                    excerpt="검색 발췌",
                ),
            )

        conn = self.db.connect()
        moe_src = dict(conn.execute("SELECT * FROM sources WHERE source_id = 'moe_press'").fetchone())
        conn.close()
        ok_memo, _ = can_send_to_external_ai(moe_src, {"title": "교섭", "excerpt": "내용", "is_internal_memo": 1})
        self.assertFalse(ok_memo)
        sample_phone = "010-" + "0000" + "-0000"
        ok_phone, _ = can_send_to_external_ai(moe_src, {"title": "제보", "excerpt": f"연락처 {sample_phone}", "is_internal_memo": 0})
        self.assertFalse(ok_phone)

        add_manual_link(
            self.db,
            "https://official.test/board/view?boardID=294&boardSeq=30001",
            "국립대학 총인건비 및 수당 제도 개선 안내",
            "국립대학 대학회계직·공무직 총인건비 기준이 안내되었다.",
        )
        process_unclustered_documents(self.db, self.cfg)
        draft = build_issue_draft(self.db, self.cfg, "2026-12-06", "TEST-PERM-01")
        issue_id = draft["issue_id"]

        with self.assertRaises(ReviewPermissionError):
            dispatch_reserved_deliveries(self.db, self.cfg, issue_id, 1)

        with self.assertRaises(ReviewPermissionError):
            approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 999999, "-1000000000001")

        with self.assertRaises(ReviewPermissionError):
            approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 100001, "-1000000000001", chat_type="group")

        with self.assertRaises(ReviewPermissionError):
            approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 100001, "-1009999999999")

        apply_item_edit(self.db, self.cfg, issue_id, 1, 100001, 1, "edit_title", "수정된 제목")
        with self.assertRaises(StaleRevisionError):
            approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 100001, "-1000000000001")

        bundle = load_revision_bundle(self.db, issue_id, 2)
        html_out = render_mobile_html(bundle, self.cfg, is_public_edition=False)
        self.assertIn("noindex, nofollow", html_out)
        self.assertNotIn("og:description", html_out)

    # 5. 발송과 복구: 중복 승인, 응답 유실(확인 필요), 429 재시도, 정정, 백업 복원
    def test_05_dispatch_idempotency_uncertain_retry_correction_and_backup(self) -> None:
        add_manual_link(
            self.db,
            "https://official.test/board/view?boardID=294&boardSeq=40001",
            "국립대학 교직원 수당 지급 기준 발표",
            "국립대학 교직원 수당 관련 기준이 발표되었다.",
        )
        process_unclustered_documents(self.db, self.cfg)
        draft = build_issue_draft(self.db, self.cfg, "2026-12-06", "TEST-DISP-01")
        issue_id = draft["issue_id"]

        a1 = approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 100001, "-1000000000001")
        a2 = approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 1, 100001, "-1000000000001")
        self.assertFalse(a1["already_approved"])
        self.assertTrue(a2["already_approved"])

        calls = {"count": 0}

        def uncertain_sender(_cfg, _dest, _text):
            calls["count"] += 1
            raise DeliveryTransportError("timeout after send", uncertain_outcome=True)

        d_res1 = dispatch_reserved_deliveries(self.db, self.cfg, issue_id, 1, telegram_sender=uncertain_sender)
        tg_row1 = next(r for r in d_res1["deliveries"] if r["channel"] == "telegram")
        self.assertEqual(tg_row1["status"], "needs_verification")
        self.assertEqual(calls["count"], 1)

        d_res2 = dispatch_reserved_deliveries(self.db, self.cfg, issue_id, 1, telegram_sender=uncertain_sender)
        tg_row2 = next(r for r in d_res2["deliveries"] if r["channel"] == "telegram")
        self.assertTrue(tg_row2["skipped"])
        self.assertEqual(calls["count"], 1)

        corr = create_correction_revision(
            self.db,
            self.cfg,
            issue_id=issue_id,
            editor_id=100001,
            reason="수당 적용 기준일 표기 정정",
            item_order=1,
            corrected_headline="국립대학 교직원 수당 지급 기준 발표(정정)",
        )
        self.assertEqual(corr["to_revision_no"], 2)
        approve_and_reserve_deliveries(self.db, self.cfg, issue_id, 2, 100001, "-1000000000001")

        retry_state = {"n": 0}

        def flaky_429_sender(_cfg, _dest, _text):
            retry_state["n"] += 1
            if retry_state["n"] == 1:
                raise DeliveryTransportError("429", retry_after=1)
            return {"ok": True, "message_id": "tg-msg-200"}

        d_corr = dispatch_reserved_deliveries(
            self.db, self.cfg, issue_id, 2, telegram_sender=flaky_429_sender, sleep_fn=lambda _: None
        )
        tg_corr = next(r for r in d_corr["deliveries"] if r["channel"] == "telegram")
        self.assertEqual(tg_corr["status"], "sent")
        self.assertEqual(tg_corr["external_message_id"], "tg-msg-200")

        k_res = confirm_kakao_manual_delivery(self.db, self.cfg, issue_id, 2, 100001)
        self.assertEqual(k_res["status"], "manual_confirmed")

        bk = backup_sqlite_db(self.cfg.db_path, self.cfg.backup_dir)
        ver = verify_backup_restore_and_rebuild(bk, self.cfg)
        self.assertEqual(ver["integrity_check"], "ok")
        self.assertTrue(ver["existing_deliveries_untouched"])

    # 6. 운영 예외: 기사 없는 날, 전체 소스 장애(last_success_at 불변), 대리 편집자 승계, 일 예산 소진 폴백
    def test_06_operational_exceptions(self) -> None:
        empty_draft = build_issue_draft(self.db, self.cfg, "2026-12-06", "TEST-EMPTY-01")
        self.assertEqual(empty_draft["item_count"], 0)

        def always_fail(_url, _timeout):
            raise ConnectionError("network down")

        col_res = run_live_collection(self.db, self.cfg, http_get=always_fail)
        self.assertEqual(col_res["overall_status"], "total_failure")
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT last_success_at, last_status FROM sources WHERE source_id = 'moe_press'").fetchone()
            self.assertIsNone(row["last_success_at"])
            self.assertEqual(row["last_status"], "failed")
        finally:
            conn.close()

        add_manual_link(
            self.db,
            "https://official.test/board/view?boardID=294&boardSeq=50001",
            "국립대학 산학협력단 직원 처우개선 논의",
            "산학협력단 직원 처우개선 협의가 시작되었다.",
        )
        process_unclustered_documents(self.db, self.cfg)
        d = build_issue_draft(self.db, self.cfg, "2026-12-06", "TEST-DEPUTY-01")
        edit_res = apply_item_edit(self.db, self.cfg, d["issue_id"], 1, 100002, 1, "edit_check", "대리 편집자 확인사항 보강")
        self.assertEqual(edit_res["to_revision_no"], 2)

        self.cfg.llm_provider = "gemini"
        self.db.log_cost("2026-12-06", "summarize", "gemini-2.5-pro", 1000, 500, 150.0, 200)
        conn = self.db.connect()
        ev = dict(conn.execute("SELECT * FROM events LIMIT 1").fetchone())
        doc = dict(conn.execute("SELECT * FROM raw_documents WHERE doc_id = ?", (ev["representative_doc_id"],)).fetchone())
        src = dict(conn.execute("SELECT * FROM sources WHERE source_id = 'moe_press'").fetchone())
        conn.close()
        _, mode = summarize_event_with_policy(self.db, self.cfg, ev, doc, src, [], "2026-12-06")
        self.assertEqual(mode, "fallback_budget")

    # 7. 독자 경험: 모바일 HTML 구조, 외부 이미지 핫링크 0건, 1줄 수정 diff
    def test_07_reader_experience_and_targeted_edit(self) -> None:
        add_manual_link(
            self.db,
            "https://official.test/board/view?boardID=340&boardSeq=107179",
            "거점국립대 지원 대상 3개교 선정",
            "교육부가 부산대학교·전남대학교·충남대학교 세 대학을 지원 대상으로 발표했다. 대학 한 곳당 약 700억 원이다.",
        )
        process_unclustered_documents(self.db, self.cfg)
        d = build_issue_draft(self.db, self.cfg, "2026-12-06", "TEST-UX-01")
        apply_item_edit(self.db, self.cfg, d["issue_id"], 1, 100001, 1, "edit_title", "거점국립대 지원 대상 3개교 선정(부산·전남·충남대)")
        diffs = diff_revisions(self.db, d["issue_id"], 1, 2)
        self.assertEqual(len(diffs), 1)
        self.assertIn("headline", diffs[0]["diffs"])

        bundle = load_revision_bundle(self.db, d["issue_id"], 2)
        html_out = render_mobile_html(bundle, self.cfg)
        kakao_out = render_kakao_copy_text(bundle, self.cfg)
        self.assertIn("discover-card", html_out)
        self.assertIn("card-media", html_out)
        self.assertIn("관련 사진", html_out)
        self.assertIn("원문 보기", html_out)
        self.assertIn("지부 확인사항", html_out)
        self.assertIn("boardSeq=107179", kakao_out)


    # 8. Gemini API(generateContent) 연동: Light/High 라우팅, 비용 집계, 캐시, 장애 시 안전 폴백
    def test_08_gemini_api_routing_cost_cache_and_fallback(self) -> None:
        self.cfg.llm_provider = "gemini"
        self.cfg.llm_api_key = "test-api-key"
        self.cfg.llm_light_model = "gemini-4-hydrogen"
        self.cfg.llm_high_model = "gemini-4-neon"

        store_collected_item(
            self.db,
            CollectedItem(
                source_id="moe_press",
                raw_url="https://official.test/board/view?boardID=294&boardSeq=88001",
                title="거점국립대 혁신사업 예산 700억 원 배정",
                excerpt="교육부는 부산대학교 등 거점국립대 지원 규모가 대학당 약 700억 원이라고 발표했다.",
                speaker_label="교육부 발표",
            ),
        )
        process_unclustered_documents(self.db, self.cfg)
        conn = self.db.connect()
        ev = dict(conn.execute("SELECT * FROM events LIMIT 1").fetchone())
        doc = dict(conn.execute("SELECT * FROM raw_documents WHERE doc_id = ?", (ev["representative_doc_id"],)).fetchone())
        src = dict(conn.execute("SELECT * FROM sources WHERE source_id = 'moe_press'").fetchone())
        conn.close()

        called_models: list[str] = []

        def fake_gemini(_api_key, model_name, _prompt, _timeout):
            called_models.append(model_name)
            return {
                "parsed": {
                    "headline": "거점국립대 혁신사업 대학당 약 700억 원 배정",
                    "confirmed_facts": "교육부는 부산대학교 등 거점국립대 지원 규모를 대학당 약 700억 원으로 발표했다.",
                    "branch_check_note": "해당 지부는 세부 사업계획서 내 인건비 반영 여부를 확인할 수 있습니다.",
                    "category_tag": "대학재정",
                    "target_label": "부산대학교",
                },
                "input_tokens": 500,
                "output_tokens": 120,
            }

        card1, mode1 = summarize_event_with_policy(
            self.db, self.cfg, ev, doc, src, [], "2026-12-06", llm_caller=fake_gemini
        )
        self.assertEqual(mode1, "gemini_live")
        # 700억 원(고위험 수치) 포함이므로 High 모델(gemini-4-neon)로 라우팅
        self.assertEqual(called_models[-1], "gemini-4-neon")
        self.assertIn("700억 원", card1["confirmed_facts"])
        self.assertGreater(self.db.get_daily_spent_krw("2026-12-06"), 0.0)

        # 동일 문서 재호출 시 캐시 적중(API 재호출 0회)
        _, mode2 = summarize_event_with_policy(
            self.db, self.cfg, ev, doc, src, [], "2026-12-06", llm_caller=fake_gemini
        )
        self.assertEqual(mode2, "cache_hit")
        self.assertEqual(len(called_models), 1)

        # API 오류 시 규칙 기반 안전 요약으로 자동 폴백
        doc_other = dict(doc)
        doc_other["body_hash"] = "different-hash-for-error-test"

        def failing_gemini(_api_key, _model_name, _prompt, _timeout):
            raise ConnectionError("API unreachable")

        card_err, mode_err = summarize_event_with_policy(
            self.db, self.cfg, ev, doc_other, src, [], "2026-12-06", llm_caller=failing_gemini
        )
        self.assertEqual(mode_err, "fallback_llm_error")
        self.assertTrue(any("규칙 요약 자동 전환" in f for f in card_err["verification_flags"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
