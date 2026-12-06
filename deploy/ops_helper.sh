#!/usr/bin/env bash
set -euo pipefail

PLIST_NAME="kr.union.publicuniv.newsletter.daily.plist"
PLIST_DEST="$HOME/Library/LaunchAgents/$PLIST_NAME"
LABEL="kr.union.publicuniv.newsletter.daily"
UID_NUM="$(id -u)"

case "${1:-status}" in
  pause)
    echo "[운영] 스케줄러 일시정지: $LABEL"
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    ;;
  resume)
    echo "[운영] 스케줄러 재개: $LABEL"
    if [[ ! -f "$PLIST_DEST" ]]; then
      echo "오류: $PLIST_DEST 파일이 없습니다. deploy/*.plist.example을 먼저 복사하세요." >&2
      exit 1
    fi
    launchctl bootstrap "gui/$UID_NUM" "$PLIST_DEST"
    ;;
  status)
    launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null || echo "미등록 또는 일시정지 상태: $LABEL"
    ;;
  *)
    echo "사용법: $0 {status|pause|resume}" >&2
    exit 1
    ;;
esac
