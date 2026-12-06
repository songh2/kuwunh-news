"""모바일 HTML 소식지, 텔레그램 본문, 카카오톡 전달문 렌더러.

웹·텔레그램·카카오톡 모두 동일한 확정 판(issue_revisions + revision_items) 데이터에서 생성한다.
- 기존 국공립대본부 템플릿(네이비 #0f1b2d, 포인트 레드 #c8392b, 골드 #e8a020, 라이트 #f5f3ee)의 시각 정체성을 계승한다.
- 언론사 og:image 핫링크를 사용하지 않고 본부 제작 표지와 텍스트 카드를 기본으로 한다.
- 비공개판에서는 OG 메타태그로 본문이나 인증 토큰을 노출하지 않는다.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
from pathlib import Path
from typing import Any

from .config import AppConfig
from .db import Database

SECTION_META = [
    ("action_today", "01", "오늘 확인할 일"),
    ("national_policy", "02", "전국 공통 정책·재정"),
    ("branch_field", "03", "지부·지역 현장"),
    ("followup_correction", "04", "지난 호 후속·정정"),
    ("reference", "05", "참고 · 고등교육 일반"),
]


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


def render_mobile_html(bundle: dict[str, Any], cfg: AppConfig, is_public_edition: bool = False) -> str:
    """모바일 우선·글자 확대·사진 미표시 환경에서도 가독성이 유지되는 HTML 소식지를 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    esc = html_lib.escape

    # 비공개판은 무해한 공통 제목만 노출(본문·인증 토큰 OG 유출 금지)
    og_block = ""
    if is_public_edition and cfg.web_public_mode and cfg.web_base_url:
        page_url = f"{cfg.web_base_url.rstrip('/')}/{issue['issue_number']}.html"
        og_block = (
            f'<meta property="og:title" content="{esc(cfg.org_name)} 소식지 {esc(issue["issue_number"])}">\n'
            f'<meta property="og:type" content="article">\n'
            f'<meta property="og:url" content="{esc(page_url)}">\n'
            f'<meta property="og:description" content="{esc(issue["issue_date"])} 발행 · 국공립대 정책·노동 현안 브리핑">\n'
        )
    else:
        og_block = '<meta name="robots" content="noindex, nofollow">\n'

    # 대표 기사(첫 화면 핵심 1건)
    featured = next((i for i in active if i["is_featured"]), active[0] if active else None)

    sections_html: list[str] = []
    if not active:
        sections_html.append(
            """
            <section class="empty-box" aria-label="안내">
              <h2>금일 선별된 신규 현안이 없습니다</h2>
              <p>수집 장애 여부와 출처 상태를 먼저 확인해 주세요. 편집자 수동 입력으로 긴급 현안을 추가할 수 있습니다.</p>
            </section>
            """
        )
    else:
        for sec_code, sec_num, sec_title in SECTION_META:
            sec_items = [i for i in active if i["section_code"] == sec_code]
            if not sec_items:
                continue  # 자료가 있는 난만 표시
            cards_html: list[str] = []
            for it in sec_items:
                action_badge = "본부 요청" if it["action_type"] == "hq_request" else "지부 확인사항 · 편집 제안"
                action_cls = "badge-hq" if it["action_type"] == "hq_request" else "badge-suggest"
                featured_cls = " card-featured" if featured and it["item_id"] == featured["item_id"] else ""
                cards_html.append(
                    f"""
                    <article class="card{featured_cls}">
                      <div class="card-meta">
                        <span class="tag-cat">{esc(it['category_tag'])}</span>
                        <span class="tag-target">{esc(it['target_label'])}</span>
                      </div>
                      <h3 class="card-headline">{esc(it['headline'])}</h3>
                      <div class="card-block">
                        <div class="block-label">확인된 내용 <span class="speaker">({esc(it['speaker_attribution'])})</span></div>
                        <p>{esc(it['confirmed_facts'])}</p>
                      </div>
                      <div class="card-block check-box">
                        <div class="block-label"><span class="{action_cls}">{action_badge}</span></div>
                        <p>{esc(it['branch_check_note'])}</p>
                      </div>
                      <div class="card-evidence">
                        <span class="ev-meta">근거: {esc(it['evidence_summary'])} · {esc(it['evidence_dates'])}</span>
                        <a class="ev-link" href="{esc(it['evidence_url'])}" target="_blank" rel="noopener noreferrer">원자료 바로 열기 ↗</a>
                      </div>
                    </article>
                    """
                )
            sections_html.append(
                f"""
                <section class="issue-section">
                  <div class="sec-head">
                    <span class="sec-num">{sec_num}</span>
                    <h2>{esc(sec_title)}</h2>
                  </div>
                  {''.join(cards_html)}
                </section>
                """
            )

    correction_banner = ""
    if bundle["corrections"]:
        latest_corr = bundle["corrections"][0]
        correction_banner = (
            f'<div class="correction-banner" role="status">'
            f'<strong>정정 안내 (제{rev["revision_no"]}판)</strong> · '
            f'{esc(latest_corr["reason"])} ({esc(latest_corr["created_at"][:16])})'
            f"</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
{og_block}<title>{esc(cfg.org_name)} 지부장 소식지 {esc(issue['issue_number'])}</title>
<style>
  :root {{
    --navy: #0f1b2d;
    --navy-soft: #1a3a5c;
    --accent: #c8392b;
    --gold: #e8a020;
    --bg: #f5f3ee;
    --card: #ffffff;
    --ink: #1a202c;
    --muted: #4a5568;
    --border: #d4cfc6;
  }}
  * {{ box-sizing: border-box; }}
  html {{ font-size: 16px; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
    line-height: 1.65;
    -webkit-text-size-adjust: 100%;
  }}
  .wrap {{ max-width: 680px; margin: 0 auto; padding-bottom: 48px; }}
  .cover {{
    background: linear-gradient(150deg, var(--navy) 0%, var(--navy-soft) 100%);
    color: #fff;
    padding: 28px 20px 24px;
    border-bottom: 4px solid var(--accent);
  }}
  .cover-top {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    font-size: 0.85rem;
    color: rgba(255,255,255,0.8);
  }}
  .cover-badge {{
    background: var(--accent);
    color: #fff;
    font-weight: 700;
    padding: 3px 10px;
    border-radius: 3px;
    font-size: 0.8rem;
  }}
  .cover h1 {{
    margin: 14px 0 8px;
    font-size: 1.6rem;
    line-height: 1.3;
    letter-spacing: -0.02em;
  }}
  .cover-sub {{
    margin: 0;
    font-size: 0.92rem;
    color: rgba(255,255,255,0.88);
    border-left: 3px solid var(--gold);
    padding-left: 10px;
  }}
  .correction-banner {{
    background: #fff5f5;
    border-bottom: 2px solid var(--accent);
    color: #7b1e16;
    padding: 12px 20px;
    font-size: 0.92rem;
  }}
  .content {{ padding: 16px; }}
  .issue-section {{ margin-bottom: 28px; }}
  .sec-head {{
    display: flex;
    align-items: baseline;
    gap: 10px;
    border-bottom: 2px solid var(--navy);
    padding-bottom: 6px;
    margin-bottom: 14px;
  }}
  .sec-num {{
    color: var(--accent);
    font-weight: 800;
    font-size: 0.9rem;
  }}
  .sec-head h2 {{
    margin: 0;
    font-size: 1.15rem;
    color: var(--navy);
  }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 16px;
    margin-bottom: 14px;
  }}
  .card-featured {{
    border-left: 5px solid var(--accent);
    box-shadow: 0 2px 8px rgba(15,27,45,0.08);
  }}
  .card-meta {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 8px;
    font-size: 0.82rem;
  }}
  .tag-cat {{
    background: var(--navy);
    color: #fff;
    padding: 2px 8px;
    border-radius: 4px;
    font-weight: 700;
  }}
  .tag-target {{
    background: #edf2f7;
    color: var(--navy);
    padding: 2px 8px;
    border-radius: 4px;
    font-weight: 600;
  }}
  .card-headline {{
    margin: 0 0 12px;
    font-size: 1.12rem;
    line-height: 1.4;
    color: var(--navy);
  }}
  .card-block {{ margin-bottom: 10px; }}
  .card-block p {{ margin: 4px 0 0; font-size: 0.98rem; }}
  .block-label {{ font-size: 0.85rem; font-weight: 700; color: var(--navy-soft); }}
  .speaker {{ font-weight: 400; color: var(--muted); }}
  .check-box {{
    background: #faf7f0;
    border: 1px solid #e6dcc8;
    border-radius: 6px;
    padding: 10px 12px;
  }}
  .badge-suggest {{ color: #8c5a00; }}
  .badge-hq {{ color: var(--accent); }}
  .card-evidence {{
    margin-top: 12px;
    padding-top: 10px;
    border-top: 1px dashed var(--border);
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 0.85rem;
    color: var(--muted);
  }}
  .ev-link {{
    display: inline-block;
    color: var(--navy-soft);
    font-weight: 700;
    text-decoration: underline;
    word-break: break-all;
  }}
  .empty-box {{
    background: #fff;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 24px 18px;
  }}
  footer {{
    margin-top: 24px;
    padding: 18px 20px;
    background: var(--navy);
    color: rgba(255,255,255,0.82);
    font-size: 0.82rem;
  }}
</style>
</head>
<body>
<div class="wrap">
  <header class="cover">
    <div class="cover-top">
      <span class="cover-badge">{esc(cfg.org_name)}</span>
      <span>{esc(issue['issue_date'])} · {esc(issue['issue_number'])} (제{rev['revision_no']}판)</span>
    </div>
    <h1>지부장 정책·노동현안 브리핑</h1>
    <p class="cover-sub">{esc(cfg.target_audience)} · 오늘 달라진 점과 지부 확인사항</p>
  </header>
  {correction_banner}
  <main class="content">
    {''.join(sections_html)}
  </main>
  <footer>
    <div><strong>{esc(cfg.org_name)}</strong> · 비공개 지부장 열람용</div>
    <div>모든 기사는 확인된 공식·허가 원자료에 근거하며, '편집 제안'은 본부 공식 지침이 아닌 지부 실무 확인용 안내입니다.</div>
  </footer>
</div>
</body>
</html>
"""


def render_telegram_message(bundle: dict[str, Any], cfg: AppConfig, is_draft: bool = False) -> str:
    """텔레그램 채널 게시용 또는 1:1 검수용 텍스트를 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    header_tag = "[초안 검수]" if is_draft else "[지부장 브리핑]"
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
        for idx, it in enumerate(sec_items, start=1):
            action_label = "본부 요청" if it["action_type"] == "hq_request" else "지부 확인사항(편집 제안)"
            star = "★ " if it["is_featured"] else ""
            lines.append(f"{star}[{it['category_tag']} · {it['target_label']}] {it['headline']}")
            lines.append(f"- 확인된 내용({it['speaker_attribution']}): {it['confirmed_facts']}")
            lines.append(f"- {action_label}: {it['branch_check_note']}")
            lines.append(f"- 근거({it['evidence_dates']}): {it['evidence_url']}")
            if is_draft and it["verification_flags"]:
                lines.append(f"  [검수표시] {' / '.join(it['verification_flags'])}")
            lines.append("")

    return "\n".join(lines).strip()


def render_kakao_copy_text(bundle: dict[str, Any], cfg: AppConfig) -> str:
    """카카오톡 단체방 수동 전달용 복사 텍스트를 생성한다."""
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]
    lines = [
        f"[{cfg.org_name}] 지부장 소식지 {issue['issue_number']} (제{rev['revision_no']}판, {issue['issue_date']})",
        "",
    ]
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
