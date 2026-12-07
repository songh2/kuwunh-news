"""모바일 HTML 소식지(Perplexity Discover 다크모드 포토 피드), 텔레그램 본문, 카카오톡 전달문 렌더러.

웹·텔레그램·카카오톡 모두 동일한 확정 판(issue_revisions + revision_items) 데이터에서 생성한다.
- Perplexity Discover 스타일의 다크모드(#191A1A 캔버스, #202222 카드, #20B8CD 틸 포인트, 1px 미세 보더, 16:9 메인 포토 카드, 하단 원 글 출처 바)를 적용한다.
- 언론사 og:image 핫링크는 금지하며, 권리·라이선스가 확인된 config/stock_images.json 풀에서 카테고리/키워드별로 매칭하고 '자료사진'을 표시한다.
- 이미지 로드 실패 시 다크 에디토리얼 그라데이션 카드로 즉시 폴백한다.
- 비공개판에서는 OG 메타태그로 본문이나 인증 토큰을 노출하지 않는다.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import AppConfig
from .db import Database

SECTION_META = [
    ("action_today", "01", "오늘 확인할 일"),
    ("national_policy", "02", "전국 공통 정책·재정"),
    ("branch_field", "03", "지부·지역 현장"),
    ("followup_correction", "04", "지난 호 후속·정정"),
    ("reference", "05", "참고 · 고등교육 일반"),
]

SECTION_LABEL_MAP = {code: label for code, _, label in SECTION_META}


def _load_stock_pool(cfg: AppConfig) -> dict[str, Any]:
    pool_path = cfg.base_dir / "config" / "stock_images.json"
    if not pool_path.exists():
        return {"default_key": "default", "pool": {}}
    return json.loads(pool_path.read_text(encoding="utf-8"))


BAD_DIRECT_IMAGE_PATTERNS = (
    "j6_cofbog",
    "news.google.com",
    "taegeuk",
    "/images/layout/",
    "/images/common/",
    "eg_flag",
    "kogl",
    "opentype",
    "logo",
    "icon",
)


def _match_stock_image(item: dict[str, Any], stock_data: dict[str, Any], used_keys: set[str]) -> dict[str, str]:
    # 1순위: 원문 기사/게시물에서 직접 추출했거나 기사에 직접 연결된 관련 사진 (구글 뉴스 로고·정부 레이아웃 아이콘 제외)
    direct_url = (item.get("image_url") or "").strip()
    if direct_url and not any(bad in direct_url.lower() for bad in BAD_DIRECT_IMAGE_PATTERNS):
        return {
            "url": direct_url,
            "alt": f"{item.get('headline', '')} 관련 이미지",
            "credit": (item.get("image_credit") or "원문 관련 이미지").strip(),
            "fallback_gradient": "linear-gradient(135deg, #16242b 0%, #1e3742 58%, #121517 100%)",
        }

    # 2순위: 원문에 이미지가 없을 때 기사 대상 대학·기관·주제에 맞는 한국 공공·대학 관련 사진 매칭
    pool: dict[str, dict[str, Any]] = stock_data.get("pool", {})
    default_key = stock_data.get("default_key", "")
    blob = f"{item.get('category_tag', '')} {item.get('target_label', '')} {item.get('headline', '')} {item.get('confirmed_facts', '')}"

    scored: list[tuple[int, int, str]] = []
    for key, info in pool.items():
        hits = sum(1 for kw in info.get("keywords", []) if kw in blob)
        freshness_bonus = 1 if key not in used_keys else 0
        # 아직 쓰지 않은 관련 사진을 우선 배정해 같은 사진이 연속 중복되지 않게 한다.
        scored.append((freshness_bonus, hits, key))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    chosen_key = scored[0][2] if scored else (default_key if default_key in pool else "")
    if chosen_key:
        used_keys.add(chosen_key)
        entry = pool[chosen_key]
        img_url = entry.get("url", "")
        if not img_url and entry.get("host") and entry.get("path"):
            img_url = f"https://{entry['host']}{entry['path']}"
        return {
            "url": img_url,
            "alt": entry.get("alt", "관련 자료사진"),
            "credit": entry.get("credit", "관련 자료사진"),
            "fallback_gradient": entry.get(
                "fallback_gradient",
                "linear-gradient(135deg, #182328 0%, #22353d 60%, #141617 100%)",
            ),
        }
    return {
        "url": "",
        "alt": "자료사진",
        "credit": "자료사진",
        "fallback_gradient": "linear-gradient(135deg, #182328 0%, #22353d 60%, #141617 100%)",
    }


def _extract_domain_label(url: str, fallback: str = "공식 출처") -> tuple[str, str]:
    if not url or url == "manual":
        return "본", fallback
    host = (urlparse(url).netloc or "").replace("www.", "").replace("m.", "")
    press_map = [
        ("news.unn.net", "대", "한국대학신문"),
        ("labortoday.co.kr", "노", "매일노동뉴스"),
        ("kyosu.net", "교", "교수신문"),
        ("ihalla.com", "한", "한라일보"),
        ("imaeil.com", "매", "매일신문"),
        ("busan.com", "부", "부산일보"),
        ("kwnews.co.kr", "강", "강원일보"),
        ("hani.co.kr", "한", "한겨레"),
        ("khan.co.kr", "경", "경향신문"),
        ("yna.co.kr", "연", "연합뉴스"),
        ("moe.go.kr", "교", "교육부"),
        ("assembly.go.kr", "국", "국회사무처"),
        ("data.go.kr", "국", "국회사무처"),
    ]
    for domain, badge, name in press_map:
        if domain in host:
            return badge, f"{name} · {host}"
    clean_fallback = (fallback or "").replace(" 보도", "").replace(" 발표", "").strip()
    if clean_fallback:
        return clean_fallback[0], f"{clean_fallback} · {host}"
    initial = host[0].upper() if host else "원"
    return initial, host or fallback


def load_revision_bundle(db: Database, issue_id: int, revision_no: int | None = None) -> dict[str, Any]:
    """지정 호·판본의 메타데이터와 활성 항목 목록을 읽어온다."""
    conn = db.connect()
    try:
        issue = conn.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
        if not issue:
            raise ValueError(f"존재하지 않는 호입니다: issue_id={issue_id}")
        rev_no = revision_no or int(issue["current_revision_no"])
        revision = conn.execute(
            "SELECT * FROM issue_revisions WHERE issue_id = ? AND revision_no = ?",
            (issue_id, rev_no),
        ).fetchone()
        if not revision:
            raise ValueError(f"존재하지 않는 판입니다: issue_id={issue_id}, revision_no={rev_no}")

        items = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM revision_items
                WHERE revision_id = ?
                ORDER BY is_featured DESC, item_order ASC
                """,
                (revision["revision_id"],),
            ).fetchall()
        ]
        for it in items:
            it["verification_flags"] = json.loads(it.get("verification_flags_json") or "[]")

        corrections = [
            dict(c)
            for c in conn.execute(
                "SELECT * FROM corrections WHERE issue_id = ? ORDER BY correction_id DESC",
                (issue_id,),
            ).fetchall()
        ]
        return {
            "issue": dict(issue),
            "revision": dict(revision),
            "items": items,
            "active_items": [i for i in items if not i["excluded"]],
            "corrections": corrections,
        }
    finally:
        conn.close()


def compute_bundle_hash(bundle: dict[str, Any]) -> str:
    canonical = {
        "issue_number": bundle["issue"]["issue_number"],
        "revision_no": bundle["revision"]["revision_no"],
        "items": [
            {
                "item_order": i["item_order"],
                "section_code": i["section_code"],
                "is_featured": i["is_featured"],
                "headline": i["headline"],
                "confirmed_facts": i["confirmed_facts"],
                "branch_check_note": i["branch_check_note"],
                "action_type": i["action_type"],
                "evidence_url": i["evidence_url"],
            }
            for i in bundle["active_items"]
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _render_photo_card(
    item: dict[str, Any],
    img_info: dict[str, str],
    is_hero: bool,
) -> str:
    esc = html_lib.escape
    sec_label = SECTION_LABEL_MAP.get(item["section_code"], "주요 브리핑")
    action_badge = "본부 요청" if item["action_type"] == "hq_request" else "지부 확인사항 · 편집 제안"
    action_cls = "check-badge-hq" if item["action_type"] == "hq_request" else "check-badge-suggest"
    initial, source_host = _extract_domain_label(item["evidence_url"], item["speaker_attribution"])

    card_cls = "discover-card hero-card" if is_hero else "discover-card feed-card"
    top_pill = "TOP BRIEF · " + sec_label if is_hero else sec_label

    img_tag = ""
    if img_info["url"]:
        loading = "eager" if is_hero else "lazy"
        img_tag = f'<img class="cover-photo" src="{esc(img_info["url"])}" alt="{esc(img_info["alt"])}" loading="{loading}" referrerpolicy="no-referrer">'

    return f"""
    <article class="{card_cls}" data-section="{esc(item['section_code'])}">
      <div class="card-media" style="background: {esc(img_info['fallback_gradient'])};">
        {img_tag}
        <div class="media-scrim"></div>
        <span class="media-pill">{esc(top_pill)}</span>
        <span class="media-credit">{esc(img_info['credit'])}</span>
      </div>

      <div class="card-body">
        <div class="card-tags">
          <span class="tag-cat">{esc(item['category_tag'])}</span>
          <span class="tag-dot">·</span>
          <span class="tag-target">{esc(item['target_label'])}</span>
        </div>

        <h2 class="card-title">{esc(item['headline'])}</h2>

        <p class="card-summary">{esc(item['confirmed_facts'])}</p>

        <div class="insight-box">
          <div class="insight-head">
            <span class="insight-icon" aria-hidden="true">✦</span>
            <span class="{action_cls}">{esc(action_badge)}</span>
          </div>
          <p class="insight-text">{esc(item['branch_check_note'])}</p>
        </div>
      </div>

      <footer class="card-source-bar">
        <div class="source-meta">
          <span class="source-avatar" aria-hidden="true">{esc(initial)}</span>
          <div class="source-text">
            <span class="source-name">{esc(source_host)}</span>
            <span class="source-date">{esc(item['evidence_dates'])} · {esc(item['speaker_attribution'])}</span>
          </div>
        </div>
        <a class="source-link" href="{esc(item['evidence_url'])}" target="_blank" rel="noopener noreferrer">
          원문 보기 <span aria-hidden="true">↗</span>
        </a>
      </footer>
    </article>
    """


def render_mobile_html(bundle: dict[str, Any], cfg: AppConfig, is_public_edition: bool = False) -> str:
    """Perplexity Discover 다크모드 포토 피드 스타일의 모바일/웹 소식지 HTML을 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    esc = html_lib.escape

    if is_public_edition and cfg.web_public_mode and cfg.web_base_url:
        page_url = f"{cfg.web_base_url.rstrip('/')}/{issue['issue_number']}.html"
        og_block = (
            f'<meta property="og:title" content="국공립대본부 노동 이슈 {esc(issue["issue_number"])}">\n'
            f'<meta property="og:type" content="article">\n'
            f'<meta property="og:url" content="{esc(page_url)}">\n'
            f'<meta property="og:description" content="{esc(issue["issue_date"])} 발행 · 국공립대 정책·노동 현안 브리핑">\n'
        )
    else:
        og_block = '<meta name="robots" content="noindex, nofollow">\n'

    stock_data = _load_stock_pool(cfg)
    used_keys: set[str] = set()

    present_sections: list[tuple[str, str]] = []
    for code, _, label in SECTION_META:
        if any(i["section_code"] == code for i in active):
            present_sections.append((code, label))

    filter_pills_html = f'<button class="filter-pill is-active" data-filter="all" type="button">전체 ({len(active)})</button>'
    for code, label in present_sections:
        cnt = sum(1 for i in active if i["section_code"] == code)
        filter_pills_html += f'<button class="filter-pill" data-filter="{esc(code)}" type="button">{esc(label)} ({cnt})</button>'

    hero_html = ""
    feed_cards_html: list[str] = []

    if not active:
        hero_html = """
        <section class="empty-state" aria-label="안내">
          <div class="empty-icon">✦</div>
          <h2>금일 선별된 신규 현안이 없습니다</h2>
          <p>수집 장애 여부와 출처 상태를 먼저 확인해 주세요. 편집자 수동 입력으로 긴급 현안을 추가할 수 있습니다.</p>
        </section>
        """
    else:
        featured = next((i for i in active if i["is_featured"]), active[0])
        hero_img = _match_stock_image(featured, stock_data, used_keys)
        hero_html = _render_photo_card(featured, hero_img, is_hero=True)

        others = [i for i in active if i["item_id"] != featured["item_id"]]
        for it in others:
            img_info = _match_stock_image(it, stock_data, used_keys)
            feed_cards_html.append(_render_photo_card(it, img_info, is_hero=False))

    correction_banner = ""
    if bundle["corrections"]:
        latest_corr = bundle["corrections"][0]
        correction_banner = (
            f'<div class="correction-bar" role="status">'
            f'<span class="corr-tag">정정판 · 제{rev["revision_no"]}판</span>'
            f'<span>{esc(latest_corr["reason"])} ({esc(latest_corr["created_at"][:16])})</span>'
            f"</div>"
        )

    feed_grid_section = ""
    if feed_cards_html:
        feed_grid_section = f'<section class="feed-grid" aria-label="주요 브리핑 피드">{"".join(feed_cards_html)}</section>'

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
{og_block}<title>국공립대본부 노동 이슈 · {esc(issue['issue_number'])}</title>
<style>
  :root {{
    --bg-canvas: #191a1a;
    --bg-surface: #202222;
    --bg-elevated: #262929;
    --border-subtle: rgba(255, 255, 255, 0.08);
    --border-strong: rgba(255, 255, 255, 0.14);
    --teal: #20b8cd;
    --teal-soft: rgba(32, 184, 205, 0.13);
    --teal-border: rgba(32, 184, 205, 0.34);
    --amber: #f0b44c;
    --red-alert: #e5534b;
    --text-primary: #ececec;
    --text-secondary: #b7bcbc;
    --text-muted: #848a8a;
    --radius-card: 16px;
    --radius-sm: 10px;
    --radius-pill: 999px;
  }}

  *, *::before, *::after {{ box-sizing: border-box; }}
  html {{ font-size: 16px; background: var(--bg-canvas); color-scheme: dark; }}
  body {{
    margin: 0;
    background: var(--bg-canvas);
    color: var(--text-primary);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Pretendard", "Noto Sans KR", sans-serif;
    line-height: 1.65;
    -webkit-font-smoothing: antialiased;
    -webkit-text-size-adjust: 100%;
  }}

  /* ── TOP STICKY BAR (Perplexity Discover Style) ── */
  .topbar {{
    position: sticky;
    top: 0;
    z-index: 30;
    background: rgba(25, 26, 26, 0.88);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border-bottom: 1px solid var(--border-subtle);
  }}
  .topbar-inner {{
    max-width: 860px;
    margin: 0 auto;
    padding: 14px 20px 12px;
  }}
  .brand-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }}
  .brand-left {{
    display: flex;
    align-items: center;
    gap: 10px;
  }}
  .brand-mark {{
    width: 30px;
    height: 30px;
    border-radius: 9px;
    background: var(--teal-soft);
    border: 1px solid var(--teal-border);
    color: var(--teal);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    font-size: 15px;
    font-weight: 700;
    flex-shrink: 0;
  }}
  .brand-title {{
    margin: 0;
    font-family: "AppleMyungjo", "NanumMyeongjo", Georgia, serif;
    font-size: 1.18rem;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--text-primary);
  }}
  .brand-org {{
    font-size: 0.76rem;
    color: var(--text-muted);
    display: block;
    line-height: 1.25;
  }}
  .issue-meta-pill {{
    font-size: 0.78rem;
    color: var(--text-secondary);
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-pill);
    padding: 5px 12px;
    white-space: nowrap;
  }}
  .issue-meta-pill strong {{ color: var(--teal); font-weight: 600; }}

  /* ── FILTER PILLS ── */
  .filter-bar {{
    display: flex;
    gap: 8px;
    overflow-x: auto;
    padding-top: 12px;
    scrollbar-width: none;
  }}
  .filter-bar::-webkit-scrollbar {{ display: none; }}
  .filter-pill {{
    appearance: none;
    border: 1px solid var(--border-subtle);
    background: transparent;
    color: var(--text-secondary);
    border-radius: var(--radius-pill);
    padding: 6px 13px;
    font-size: 0.82rem;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: all 0.18s ease;
    font-family: inherit;
  }}
  .filter-pill:hover {{
    background: var(--bg-surface);
    color: var(--text-primary);
    border-color: var(--border-strong);
  }}
  .filter-pill.is-active {{
    background: var(--teal-soft);
    color: var(--teal);
    border-color: var(--teal-border);
    font-weight: 600;
  }}

  /* ── MAIN CONTAINER ── */
  .container {{
    max-width: 860px;
    margin: 0 auto;
    padding: 22px 20px 56px;
  }}

  .correction-bar {{
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    background: rgba(229, 83, 75, 0.12);
    border: 1px solid rgba(229, 83, 75, 0.35);
    border-radius: var(--radius-sm);
    padding: 10px 14px;
    margin-bottom: 18px;
    font-size: 0.86rem;
    color: #f6b8b4;
  }}
  .corr-tag {{
    background: var(--red-alert);
    color: #fff;
    font-size: 0.74rem;
    font-weight: 700;
    padding: 2px 8px;
    border-radius: var(--radius-pill);
  }}

  /* ── DISCOVER PHOTO CARDS ── */
  .discover-card {{
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-card);
    overflow: hidden;
    display: flex;
    flex-direction: column;
    transition: border-color 0.2s ease, transform 0.2s ease;
  }}
  .discover-card:hover {{
    border-color: var(--teal-border);
    transform: translateY(-2px);
  }}
  .discover-card.is-hidden {{ display: none; }}

  .hero-card {{
    margin-bottom: 20px;
  }}

  .card-media {{
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    overflow: hidden;
  }}
  .card-media img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
    transition: transform 0.45s ease;
  }}
  .discover-card:hover .card-media img {{
    transform: scale(1.025);
  }}
  .media-scrim {{
    position: absolute;
    inset: 0;
    background: linear-gradient(
      to bottom,
      rgba(25, 26, 26, 0.14) 0%,
      rgba(25, 26, 26, 0.04) 45%,
      rgba(25, 26, 26, 0.76) 100%
    );
    pointer-events: none;
  }}
  .media-pill {{
    position: absolute;
    top: 14px;
    left: 14px;
    background: rgba(25, 26, 26, 0.8);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    color: var(--teal);
    border: 1px solid var(--teal-border);
    border-radius: var(--radius-pill);
    padding: 4px 11px;
    font-size: 0.73rem;
    font-weight: 600;
    letter-spacing: 0.02em;
  }}
  .media-credit {{
    position: absolute;
    right: 12px;
    bottom: 10px;
    background: rgba(16, 17, 17, 0.76);
    color: rgba(236, 236, 236, 0.78);
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 0.68rem;
  }}

  .card-body {{
    padding: 20px 22px 16px;
    flex: 1;
    display: flex;
    flex-direction: column;
  }}
  .hero-card .card-body {{
    padding: 24px 26px 18px;
  }}

  .card-tags {{
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 10px;
    font-size: 0.78rem;
  }}
  .tag-cat {{
    color: var(--teal);
    font-weight: 600;
  }}
  .tag-dot {{ color: var(--text-muted); }}
  .tag-target {{ color: var(--text-muted); font-weight: 500; }}

  .card-title {{
    margin: 0 0 12px;
    font-family: "AppleMyungjo", "NanumMyeongjo", Georgia, serif;
    font-size: 1.18rem;
    font-weight: 700;
    line-height: 1.42;
    letter-spacing: -0.02em;
    color: var(--text-primary);
  }}
  .hero-card .card-title {{
    font-size: 1.5rem;
    line-height: 1.36;
  }}

  .card-summary {{
    margin: 0 0 16px;
    font-size: 0.94rem;
    color: var(--text-secondary);
    line-height: 1.7;
  }}
  .hero-card .card-summary {{
    font-size: 0.98rem;
  }}

  /* ── INSIGHT / BRANCH CHECK BOX (Perplexity Answer Callout) ── */
  .insight-box {{
    margin-top: auto;
    background: var(--bg-elevated);
    border: 1px solid var(--border-subtle);
    border-left: 3px solid var(--teal);
    border-radius: var(--radius-sm);
    padding: 12px 14px;
  }}
  .insight-head {{
    display: flex;
    align-items: center;
    gap: 6px;
    margin-bottom: 5px;
    font-size: 0.78rem;
    font-weight: 600;
  }}
  .insight-icon {{ color: var(--teal); font-size: 0.85rem; }}
  .check-badge-suggest {{ color: var(--amber); }}
  .check-badge-hq {{ color: #ff8078; }}
  .insight-text {{
    margin: 0;
    font-size: 0.86rem;
    color: var(--text-primary);
    line-height: 1.62;
  }}

  /* ── SOURCE FOOTER BAR (Perplexity Citation Chip) ── */
  .card-source-bar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 13px 22px;
    border-top: 1px solid var(--border-subtle);
    background: rgba(255, 255, 255, 0.015);
  }}
  .hero-card .card-source-bar {{
    padding: 14px 26px;
  }}
  .source-meta {{
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }}
  .source-avatar {{
    width: 28px;
    height: 28px;
    border-radius: 50%;
    background: var(--bg-elevated);
    border: 1px solid var(--border-strong);
    color: var(--teal);
    font-size: 0.76rem;
    font-weight: 700;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }}
  .source-text {{
    display: flex;
    flex-direction: column;
    min-width: 0;
  }}
  .source-name {{
    font-size: 0.8rem;
    font-weight: 600;
    color: var(--text-primary);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .source-date {{
    font-size: 0.73rem;
    color: var(--text-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .source-link {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    color: var(--teal);
    background: var(--teal-soft);
    border: 1px solid var(--teal-border);
    border-radius: var(--radius-pill);
    padding: 6px 13px;
    font-size: 0.78rem;
    font-weight: 600;
    text-decoration: none;
    white-space: nowrap;
    transition: background 0.18s ease;
  }}
  .source-link:hover {{
    background: rgba(32, 184, 205, 0.24);
  }}

  /* ── FEED GRID (2-column on desktop, 1-column on mobile) ── */
  .feed-grid {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 18px;
  }}

  .empty-state {{
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: var(--radius-card);
    padding: 40px 24px;
    text-align: center;
  }}
  .empty-icon {{ font-size: 1.8rem; color: var(--teal); margin-bottom: 10px; }}
  .empty-state h2 {{ margin: 0 0 8px; font-size: 1.15rem; }}
  .empty-state p {{ margin: 0; color: var(--text-secondary); font-size: 0.92rem; }}

  .page-footer {{
    margin-top: 32px;
    padding-top: 20px;
    border-top: 1px solid var(--border-subtle);
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 0.78rem;
    color: var(--text-muted);
  }}
  .page-footer strong {{ color: var(--text-secondary); }}

  @media (max-width: 720px) {{
    .topbar-inner {{ padding: 12px 16px 10px; }}
    .container {{ padding: 16px 14px 44px; }}
    .feed-grid {{ grid-template-columns: 1fr; gap: 16px; }}
    .hero-card .card-body, .card-body {{ padding: 18px 18px 14px; }}
    .hero-card .card-title {{ font-size: 1.28rem; }}
    .hero-card .card-source-bar, .card-source-bar {{ padding: 12px 18px; }}
  }}
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand-row">
        <div class="brand-left">
          <span class="brand-mark" aria-hidden="true">✦</span>
          <div>
            <span class="brand-org">{esc(cfg.org_name)} · {esc(cfg.target_audience)}</span>
            <h1 class="brand-title">국공립대본부 노동 이슈</h1>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <div class="issue-meta-pill">
            {esc(issue['issue_date'])} · <strong>{esc(issue['issue_number'])}</strong> (제{rev['revision_no']}판)
          </div>
          {('<a class="source-link" href="archive/index.html" style="padding:5px 11px;font-size:0.76rem;">지난 호 ↗</a>' if is_public_edition else '')}
        </div>
      </div>
      <nav class="filter-bar" aria-label="분야 필터">
        {filter_pills_html}
      </nav>
    </div>
  </header>

  <main class="container">
    {correction_banner}
    {hero_html}
    {feed_grid_section}

    <footer class="page-footer">
      <div><strong>{esc(cfg.org_name)}</strong> · 국공립대본부 노동 이슈 · <a href="{'https://' + 't.me/kuwunh_news'}" target="_blank" rel="noopener noreferrer" style="color:var(--teal);text-decoration:none;font-weight:600;">📢 텔레그램 채널 구독하기 ↗</a></div>
      <div>모든 브리핑은 이용 조건이 확인된 공식·허가 원자료에 근거하며, '편집 제안'은 지부 실무 점검용 안내입니다. 카드 상단 이미지는 원문에서 추출한 대표 이미지 또는 기사 대상 기관·주제와 직접 관련된 사진입니다.</div>
    </footer>
  </main>

  <script>
    (function () {{
      var pills = document.querySelectorAll('.filter-pill');
      var cards = document.querySelectorAll('.discover-card');
      pills.forEach(function (btn) {{
        btn.addEventListener('click', function () {{
          pills.forEach(function (p) {{ p.classList.remove('is-active'); }});
          btn.classList.add('is-active');
          var target = btn.getAttribute('data-filter');
          cards.forEach(function (card) {{
            if (target === 'all' || card.getAttribute('data-section') === target) {{
              card.classList.remove('is-hidden');
            }} else {{
              card.classList.add('is-hidden');
            }}
          }});
        }});
      }});
      document.querySelectorAll('img.cover-photo').forEach(function (img) {{
        img.addEventListener('error', function () {{
          img.style.display = 'none';
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def render_telegram_message(bundle: dict[str, Any], cfg: AppConfig, is_draft: bool = False) -> str:
    """텔레그램 채널 게시용 또는 1:1 검수용 텍스트를 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    header_tag = "[초안 검수]" if is_draft else "[국공립대본부 노동 이슈]"
    lines = [
        f"{header_tag} {cfg.org_name}",
        f"호수: {issue['issue_number']} (제{rev['revision_no']}판) · 발행일: {issue['issue_date']} · 포함 {len(active)}건",
        "",
    ]
    if bundle["corrections"]:
        lines.append(f"※ 정정 안내: {bundle['corrections'][0]['reason']}")
        lines.append("")

    if not active:
        lines.append("금일 선별된 신규 현안이 없습니다. 수집 상태를 확인해 주세요.")
        return "\n".join(lines)

    for sec_code, _, sec_title in SECTION_META:
        sec_items = [i for i in active if i["section_code"] == sec_code]
        if not sec_items:
            continue
        lines.append(f"■ {sec_title}")
        for it in sec_items:
            action_label = "본부 요청" if it["action_type"] == "hq_request" else "지부 확인사항(편집 제안)"
            star = "★ " if it["is_featured"] else ""
            lines.append(f"{star}[{it['category_tag']} · {it['target_label']}] {it['headline']}")
            lines.append(f"- 확인된 내용({it['speaker_attribution']}): {it['confirmed_facts']}")
            lines.append(f"- {action_label}: {it['branch_check_note']}")
            lines.append(f"- 근거({it['evidence_dates']}): {it['evidence_url']}")
            if is_draft and it["verification_flags"]:
                lines.append(f"  [검수표시] {' / '.join(it['verification_flags'])}")
            lines.append("")

    lines.append("📢 국공립대본부 노동 이슈 구독하기: " + "https://" + "t.me/kuwunh_news")
    return "\n".join(lines).strip()


def render_kakao_copy_text(bundle: dict[str, Any], cfg: AppConfig) -> str:
    """카카오톡 단체방 수동 전달용 복사 텍스트를 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    lines = [
        f"[{cfg.org_name}] 국공립대본부 노동 이슈 {issue['issue_number']} (제{rev['revision_no']}판, {issue['issue_date']})",
    ]
    if cfg.web_base_url:
        lines.append(f"🌐 웹 소식지(포토 피드) 바로 보기: {cfg.web_base_url.rstrip('/')}/")
    lines.append("")
    if bundle["corrections"]:
        lines.append(f"[정정판] {bundle['corrections'][0]['reason']}")
        lines.append("")

    if not active:
        lines.append("오늘 새로 공유할 공식 현안이 없습니다.")
        return "\n".join(lines)

    for idx, it in enumerate(active, start=1):
        action_label = "본부 요청" if it["action_type"] == "hq_request" else "지부 확인사항(편집 제안)"
        lines.append(f"{idx}. [{it['category_tag']} · {it['target_label']}] {it['headline']}")
        lines.append(f"   · 내용: {it['confirmed_facts']}")
        lines.append(f"   · {action_label}: {it['branch_check_note']}")
        lines.append(f"   · 원문: {it['evidence_url']}")
        lines.append("")

    lines.append("📢 국공립대본부 노동 이슈 텔레그램 구독하기: " + "https://" + "t.me/kuwunh_news")
    lines.append("※ 본 전달문은 비공개 지부장 공유용입니다. (전달 완료 후 본부 기록에 확인 표시)")
    return "\n".join(lines).strip()


def export_revision_outputs(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    revision_no: int | None = None,
) -> dict[str, Path]:
    """동일 확정 판 데이터에서 모바일 HTML, 텔레그램 본문, 카카오 전달문을 파일로 내보낸다."""
    bundle = load_revision_bundle(db, issue_id, revision_no)
    issue_num = bundle["issue"]["issue_number"]
    rev_no = bundle["revision"]["revision_no"]
    out_dir = cfg.output_dir / f"{issue_num}_rev{rev_no}"
    out_dir.mkdir(parents=True, exist_ok=True)

    html_path = out_dir / f"{issue_num}_rev{rev_no}.html"
    tg_path = out_dir / f"{issue_num}_rev{rev_no}_telegram.txt"
    kakao_path = out_dir / f"{issue_num}_rev{rev_no}_kakao.txt"

    html_path.write_text(render_mobile_html(bundle, cfg, is_public_edition=False), encoding="utf-8")
    tg_path.write_text(render_telegram_message(bundle, cfg, is_draft=False), encoding="utf-8")
    kakao_path.write_text(render_kakao_copy_text(bundle, cfg), encoding="utf-8")

    return {"html": html_path, "telegram": tg_path, "kakao": kakao_path}
