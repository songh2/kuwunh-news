#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/hohyun/Documents/소식지자동화/daily-newsletter"
SRC_PLIST="${PROJECT_DIR}/deploy/kr.union.publicuniv.newsletter.plist.example"
DST_DIR="${HOME}/Library/LaunchAgents"
DST_PLIST="${DST_DIR}/kr.union.publicuniv.newsletter.daily.plist"
LABEL="kr.union.publicuniv.newsletter.daily"
UID_NUM="$(id -u)"

mkdir -p "${DST_DIR}" "${PROJECT_DIR}/logs"
cp "${SRC_PLIST}" "${DST_PLIST}"
plutil -lint "${DST_PLIST}"

# 기존 등록이 있으면 해제 후 재등록
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "${DST_PLIST}"
launchctl enable "gui/${UID_NUM}/${LABEL}"

echo "✅ 매주 화·목 오전 08:30 (KST) 자동 발송 스케줄 등록 완료:"
launchctl list | grep "${LABEL}" || true
