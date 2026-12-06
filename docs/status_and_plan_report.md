# 국공립대본부 지부장 소식지 자동화 시스템 — 현황 확인 및 운영 절차서

**기준일:** 2026-12-06 (KST)  
**작업 경로:** `/Users/hohyun/Documents/소식지자동화/daily-newsletter`

## 1. 0단계 현황 확인 결과 (읽기 전용 조사)

### 1) 기존 코드·서식 재사용표
| 기존 항목 (경로) | 확인 내용 | 재사용·보존 결정 |
|---|---|---|
| `/Users/hohyun/Documents/소식지자동화/Code.gs` | Google Forms/Sheets 기반 **지부 소개 소식지** Apps Script (2026-07-16) | 용도가 다르므로 원본 그대로 보존(미수정). |
| `/Users/hohyun/Documents/소식지자동화/템플릿.html` | 지부 소개 소식지 PDF 인쇄용 HTML 서식 | 브랜드 색상(`#0f1b2d`, `#c8392b`, `#e8a020`, `#f5f3ee`)과 정체성을 일일 모바일 소식지 CSS에 계승. 원본 보존. |
| `/Users/hohyun/Documents/소식지자동화/소식지_자동화_구현가이드_v2_검증개선판.html` | Apps Script 구현 가이드 문서 | 원본 보존. |
| `/Users/hohyun/Documents/Codex/legal-ai-bot` | 기존 법률자문 AI 봇 디렉터리 | **완전 분리** 원칙 적용 (별도 봇 토큰·DB·launchd 라벨 `kr.union.publicuniv.newsletter.daily`). |
| Python / Git 환경 | `/opt/homebrew/bin/python3.12` (3.12.13, SQLite 3.54.1), Git 2.50.1 | 외부 패키지 의존성 없이 표준 라이브러리만으로 동작하도록 설계. |

### 2) 확인된 사항 vs 미정 항목 (가정 구분)
- **확인됨:**
  - 작업 루트: `/Users/hohyun/Documents/소식지자동화/daily-newsletter` (신규 Git 저장소)
  - 공식 출처 1차 대상: 교육부 보도자료(`boardID=294`), 대학(원)교육 정책자료(`boardID=337`), 보도설명·반박(`boardID=340`) — 공공누리 제1유형(출처표시) 확인
  - 네이버 검색 API 제외: `config/source_registry.json` 및 `compliance.py`에서 정책적으로 차단
- **미정(운영 전 본부 확정 필요, 현재 시험 모드 가상값 적용):**
  - 본부 확정 소속 지부 정식 명단 및 대학별 공식 공지 URL (`config/taxonomy.json`은 공개 국공립대 참고 분류표)
  - 주 편집자·대리 편집자 실 텔레그램 숫자형 ID (`NEWSLETTER_PRIMARY_EDITOR_IDS`, `NEWSLETTER_DEPUTY_EDITOR_IDS`)
  - 비공개 시험/운영 텔레그램 채널 ID 및 전용 봇 토큰 (`NEWSLETTER_TG_BOT_TOKEN`, `NEWSLETTER_TG_ALLOWED_CHANNEL_IDS`)
  - 국회사무처 의안정보 통합 API 키 (`ASSEMBLY_BILL_API_KEY`)
  - 일일 발행 시각 및 LLM 월/일 예산 상한 (기본값: KST 08:00 발행, 일 1,500원 상한, MVP 기본 `rule_only`)
  - 지부장 전용 비공개 웹 호스팅 인증 방식 (미확정 시 로컬 검수 HTML + 비공개 메신저 완결본 유지)

## 2. 운영·일시정지·재개·복구 절차

- **일시정지:** `./deploy/ops_helper.sh pause`
- **재개:** `./deploy/ops_helper.sh resume`
- **상태 확인:** `PYTHONPATH=src /opt/homebrew/bin/python3.12 -m newsletter.cli status`
- **백업 및 임시 복원 검증:** `PYTHONPATH=src /opt/homebrew/bin/python3.12 -m newsletter.cli backup-verify`
- **장애 시 복구:**
  1. `status` 명령으로 `latest_collection_run`과 `delivery_summary`의 `needs_verification` / `failed` 건을 확인한다.
  2. `needs_verification` 건은 텔레그램 채널 실제 게시 기록을 먼저 육안 확인한 뒤 중복 게시를 방지한다.
  3. DB 손상 시 `backups/newsletter_backup_*.db` 최신본을 `data/runtime/newsletter.db`로 복사한 뒤 `status`로 무결성을 확인한다.
