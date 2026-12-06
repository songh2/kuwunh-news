# 전국대학노동조합 국공립대본부 지부장 소식지 자동화 시스템

국공립대본부 소속 지부장이 휴대전화에서 **오늘 달라진 정책·재정·노동현안, 영향 받는 대학·직종, 지부 확인사항과 원자료 링크**를 즉시 확인할 수 있도록 지원하는 Python + SQLite 기반 소식지 자동화 시스템입니다.

## 핵심 설계 원칙
- **이용조건 우선:** `config/source_registry.json`에 권한(`allow_collect`, `allow_ai_input` 등)이 확인된 공식·허가 출처만 처리합니다. 네이버 검색 API 및 미확인 크롤링은 정책적으로 차단합니다.
- **근거 연결 및 검수 의무:** 모든 카드는 원자료 링크와 발표·수정일을 분리 기록하며, 관리자 1:1 승인 전에는 어떤 채널로도 자동 발송하지 않습니다.
- **중복 발송 0건 & 장애 복구:** SQLite 단일 트랜잭션과 `(issue_id, revision_no, channel, destination)` 고유 제약으로 중복 게시를 방지하고, 전송 후 응답 유실 시 `needs_verification`으로 분류합니다.
- **무의존성 표준 라이브러리:** macOS Mac mini에서 `/opt/homebrew/bin/python3.12` 표준 라이브러리만으로 안정적으로 실행됩니다.

## 빠른 실행 안내

작업 경로: `/Users/hohyun/Documents/소식지자동화/daily-newsletter`

```bash
# 1) DB 초기화 및 출처대장 동기화
PYTHONPATH=src /opt/homebrew/bin/python3.12 -m newsletter.cli init-db

# 2) 실제 공식 자료 스냅샷 기반 비공개 견본·수정·시험발송·백업검증 일괄 실행
PYTHONPATH=src /opt/homebrew/bin/python3.12 -m newsletter.cli run-sample

# 3) 인수시험 7개 영역 전체 실행
/opt/homebrew/bin/python3.12 -m unittest discover -s tests -v

# 4) 운영 상태·비용·발송 집계 확인
PYTHONPATH=src /opt/homebrew/bin/python3.12 -m newsletter.cli status
```

## 정기 운영 (macOS launchd)
1. `.env.example`을 `.env`로 복사하고 전용 봇 토큰·편집자 숫자 ID·허용 채널 ID를 입력합니다(법률자문 AI 봇과 분리).
2. `deploy/kr.union.publicuniv.newsletter.plist.example`을 `~/Library/LaunchAgents/kr.union.publicuniv.newsletter.daily.plist`로 복사합니다.
3. `./deploy/ops_helper.sh resume`으로 활성화하고, 일시정지는 `./deploy/ops_helper.sh pause`를 사용합니다.
