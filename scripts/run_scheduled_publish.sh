#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="/Users/hohyun/Documents/소식지자동화/daily-newsletter"
PYTHON_BIN="/opt/homebrew/bin/python3.12"
LOG_DIR="${PROJECT_DIR}/logs"
mkdir -p "${LOG_DIR}"
LOG_FILE="${LOG_DIR}/scheduled_publish.log"

cd "${PROJECT_DIR}"

{
  echo "============================================================"
  echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] 국공립대본부 노동 이슈 정기 실행 시작"

  # 1) 최신 기사 수집 + Gemini 4 요약 + docs/index.html 생성 + 텔레그램(@kuwunh_news) 포토카드 발송
  PYTHONPATH=src "${PYTHON_BIN}" -m newsletter.cli daily-run --auto-publish

  # 2) GitHub Pages(docs/) 자동 커밋 및 푸시 (원격 저장소 origin이 연결된 경우)
  if git remote get-url origin >/dev/null 2>&1; then
    if [[ -n "$(git status --porcelain docs/)" ]]; then
      git add docs/
      git commit -m "Publish 국공립대본부 노동 이슈 ($(date '+%Y-%m-%d'))"
      git push origin main
      echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] GitHub Pages(docs/) 푸시 완료"
    else
      echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] docs/ 변경사항 없음 (푸시 생략)"
    fi
  else
    echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] Git origin 원격 저장소가 아직 연결되지 않아 로컬 docs/ 생성만 완료"
  fi

  echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] 정기 실행 완료"
} >> "${LOG_FILE}" 2>&1
