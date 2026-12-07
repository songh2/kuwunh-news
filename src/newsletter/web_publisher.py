"""GitHub Pages 정적 웹 소식지(docs/index.html + docs/archive/) 자동 생성 모듈."""

from __future__ import annotations

import html as html_lib
import json
from pathlib import Path
from typing import Any

from .config import AppConfig
from .db import Database
from .renderer import load_revision_bundle, render_mobile_html


def _render_archive_index_html(entries: list[dict[str, Any]], cfg: AppConfig) -> str:
    esc = html_lib.escape
    cards_html: list[str] = []
    for entry in entries:
        href = f"./{esc(entry['filename'])}"
        cards_html.append(
            f"""
            <a class="archive-card" href="{href}">
              <div class="archive-top">
                <span class="archive-date">{esc(entry['issue_date'])}</span>
                <span class="archive-num">{esc(entry['issue_number'])} (제{entry['revision_no']}판 · {entry['item_count']}건)</span>
              </div>
              <h2 class="archive-title">{esc(entry['top_headline'])}</h2>
              <div class="archive-action">열람하기 ↗</div>
            </a>
            """
        )

    body_content = (
        "".join(cards_html)
        if cards_html
        else '<p class="empty">아직 발행된 호가 없습니다.</p>'
    )
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="robots" content="noindex, nofollow">
<title>국공립대본부 노동 이슈 · 지난 호 아카이브</title>
<style>
  :root {{
    --bg-canvas: #191a1a;
    --bg-surface: #202222;
    --border-subtle: rgba(255, 255, 255, 0.08);
    --teal: #20b8cd;
    --teal-soft: rgba(32, 184, 205, 0.13);
    --teal-border: rgba(32, 184, 205, 0.34);
    --text-primary: #ececec;
    --text-secondary: #b7bcbc;
    --text-muted: #848a8a;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg-canvas);
    color: var(--text-primary);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Pretendard", "Noto Sans KR", sans-serif;
    line-height: 1.6;
  }}
  .topbar {{
    position: sticky;
    top: 0;
    background: rgba(25, 26, 26, 0.9);
    backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--border-subtle);
  }}
  .topbar-inner {{
    max-width: 860px;
    margin: 0 auto;
    padding: 14px 20px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }}
  .brand {{
    margin: 0;
    font-family: "AppleMyungjo", "NanumMyeongjo", Georgia, serif;
    font-size: 1.15rem;
  }}
  .sub {{
    display: block;
    font-size: 0.76rem;
    color: var(--text-muted);
  }}
  .back-btn {{
    color: var(--teal);
    background: var(--teal-soft);
    border: 1px solid var(--teal-border);
    border-radius: 999px;
    padding: 6px 14px;
    font-size: 0.82rem;
    font-weight: 600;
    text-decoration: none;
  }}
  .container {{
    max-width: 860px;
    margin: 0 auto;
    padding: 24px 20px 56px;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .archive-card {{
    display: block;
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 18px 20px;
    text-decoration: none;
    color: inherit;
    transition: border-color 0.2s ease, transform 0.2s ease;
  }}
  .archive-card:hover {{
    border-color: var(--teal-border);
    transform: translateY(-2px);
  }}
  .archive-top {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 0.8rem;
    margin-bottom: 6px;
  }}
  .archive-date {{ color: var(--teal); font-weight: 600; }}
  .archive-num {{ color: var(--text-muted); }}
  .archive-title {{
    margin: 0 0 8px;
    font-family: "AppleMyungjo", "NanumMyeongjo", Georgia, serif;
    font-size: 1.08rem;
    color: var(--text-primary);
  }}
  .archive-action {{
    font-size: 0.8rem;
    color: var(--teal);
    font-weight: 600;
  }}
  .empty {{ color: var(--text-muted); text-align: center; padding: 40px 0; }}
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div>
        <span class="sub">{esc(cfg.org_name)}</span>
        <h1 class="brand">국공립대본부 노동 이슈 · 지난 호 아카이브</h1>
      </div>
      <a class="back-btn" href="../index.html">← 최신호 보기</a>
    </div>
  </header>
  <main class="container">
    {body_content}
  </main>
</body>
</html>
"""


def publish_web_site(
    db: Database,
    cfg: AppConfig,
    issue_id: int | None = None,
    revision_no: int | None = None,
    docs_dir: Path | None = None,
) -> dict[str, Any]:
    """최신 호를 docs/index.html 및 docs/archive/<issue_number>.html로 내보내고 아카이브 목록을 갱신한다."""
    conn = db.connect()
    try:
        if issue_id is None:
            row = conn.execute("SELECT * FROM issues ORDER BY issue_id DESC LIMIT 1").fetchone()
            if not row:
                raise ValueError("배포할 소식지 호가 없습니다.")
            issue_id = int(row["issue_id"])
            revision_no = revision_no or int(row["current_revision_no"])
    finally:
        conn.close()

    bundle = load_revision_bundle(db, issue_id, revision_no)
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    issue_number = str(issue["issue_number"])
    rev_no = int(rev["revision_no"])

    target_docs = docs_dir or (cfg.base_dir / "docs")
    archive_dir = target_docs / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    # GitHub Pages 정적 서빙 및 검색엔진 비공개 보호 파일
    (target_docs / ".nojekyll").write_text("", encoding="utf-8")
    (target_docs / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")

    # 최신호(docs/index.html) 및 아카이브 호(docs/archive/DAILY-YYYYMMDD.html) 생성
    latest_html = render_mobile_html(bundle, cfg, is_public_edition=True)
    index_path = target_docs / "index.html"
    archive_filename = f"{issue_number}.html"
    archive_issue_path = archive_dir / archive_filename

    index_path.write_text(latest_html, encoding="utf-8")
    archive_issue_path.write_text(latest_html, encoding="utf-8")

    # 아카이브 메타데이터(manifest.json) 갱신 — 기존 호 누적 보존
    manifest_path = archive_dir / "manifest.json"
    entries: list[dict[str, Any]] = []
    if manifest_path.exists():
        try:
            entries = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            entries = []

    top_headline = active[0]["headline"] if active else f"{issue_number} 소식지"
    new_entry = {
        "issue_number": issue_number,
        "issue_date": str(issue["issue_date"]),
        "revision_no": rev_no,
        "item_count": len(active),
        "top_headline": top_headline,
        "filename": archive_filename,
    }
    entries = [e for e in entries if e.get("issue_number") != issue_number]
    entries.append(new_entry)
    entries.sort(key=lambda e: (e.get("issue_date", ""), e.get("issue_number", "")), reverse=True)

    manifest_path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    archive_index_path = archive_dir / "index.html"
    archive_index_path.write_text(_render_archive_index_html(entries, cfg), encoding="utf-8")

    return {
        "issue_number": issue_number,
        "revision_no": rev_no,
        "index_html": str(index_path),
        "archive_html": str(archive_issue_path),
        "archive_index_html": str(archive_index_path),
        "total_archived_issues": len(entries),
    }
