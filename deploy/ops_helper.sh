#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="/Users/hohyun/Documents/소식지자동화/daily-newsletter"
PLIST_SRC="$BASE_DIR/deploy/kr.union.publicuniv.newsletter.plist.example"
PLIST_NAME="kr.union.publicuniv.newsletter.daily.plist"
PLIST_DEST="$HOME/Library/LaunchAgents/$PLIST_NAME"
LABEL="kr.union.publicuniv.newsletter.daily"
UID_NUM="$(id -u)"

case "${1:-status}" in
  install)
    mkdir -p "$HOME/Library/LaunchAgents" "$BASE_DIR/logs"
    cp "$PLIST_SRC" "$PLIST_DEST"
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$PLIST_DEST"
    echo "[완료] 매주 화·목요일 오전 08:30 KST 자동 큐레이션 스케줄러 등록: $PLIST_DEST"
    ;;
  pause)
    echo "[운영] 스케줄러 일시정지: $LABEL"
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    ;;
  resume)
    echo "[운영] 스케줄러 재개: $LABEL"
    if [[ ! -f "$PLIST_DEST" ]]; then
      echo "오류: $PLIST_DEST 파일이 없습니다. 먼저 '$0 install'을 실행하세요." >&2
      exit 1
    fi
    launchctl bootstrap "gui/$UID_NUM" "$PLIST_DEST"
    ;;
  status)
    launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null || echo "미등록 또는 일시정지 상태: $LABEL"
    ;;
  *)
    echo "사용법: $0 {install|status|pause|resume}" >&2
    exit 1
    ;;
esac
