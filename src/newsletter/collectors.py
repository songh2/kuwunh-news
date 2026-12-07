"""공식 출처 수집기 및 수동 입력 모듈.

- 교육부 공식 게시판(HTML 파싱)
- 국회사무처 의안정보 통합 API(XML 파싱, 설정된 엔드포인트 사용)
- 편집자 수동 링크 및 자체 작성문 입력
- 로컬 검증 공식 자료 스냅샷 적재 (오프라인 시험/견본 제작용)
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

from .compliance import ComplianceError, assert_source_permission, is_blocked_url
from .config import AppConfig, now_kst_iso
from .db import Database

# 기사 식별 및 정상 페이지 접속에 필수인 쿼리 파라미터는 모두 보존한다.
PRESERVED_QUERY_KEYS = {
    "boardID",
    "boardSeq",
    "lev",
    "m",
    "s",
    "opType",
    "billId",
    "billNo",
    "id",
    "seq",
    "idx",
    "no",
    "nttId",
    "bbsId",
    "articleNo",
    "idxno",
    "aid",
    "art_id",
    "news_seq",
    "bbs_seq",
    "newsId",
}


def normalize_url(url: str) -> str:
    """기사 식별 쿼리(boardID, boardSeq 등)를 유지하면서 URL을 정규화한다."""
    raw = (url or "").strip()
    if not raw or raw == "manual":
        return raw
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    filtered = sorted((k, v) for k, v in query_pairs if k in PRESERVED_QUERY_KEYS)
    query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def compute_body_hash(title: str, excerpt: str) -> str:
    normalized = re.sub(r"\s+", " ", f"{title}\n{excerpt}".strip())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


@dataclass
class CollectedItem:
    source_id: str
    raw_url: str
    title: str
    excerpt: str = ""
    external_id: str = ""
    published_at: str = ""
    modified_at: str = ""
    license_note: str = ""
    has_third_party_rights: bool = False
    is_internal_memo: bool = False
    speaker_label: str = ""
    image_url: str = ""
    image_credit: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class _ArticleImageExtractor(HTMLParser):
    """원문 HTML에서 og:image, twitter:image 또는 본문 대표 이미지를 추출한다."""

    SKIP_PATTERNS = (
        "logo", "icon", "favicon", "btn_", "banner", "blank", "spacer", "mark", "sns_",
        "j6_cofbog", "news.google.com", "noimage", "no_image", "default_og", "og_default",
        "taegeuk", "/images/layout/", "/images/common/", "eg_flag", "kogl", "opentype",
        "symbol", "emblem", "img_flag",
    )

    def __init__(self, page_url: str) -> None:
        super().__init__()
        self.page_url = page_url
        self.og_image: str = ""
        self.twitter_image: str = ""
        self.content_images: list[str] = []

    def _abs(self, raw: str) -> str:
        val = (raw or "").strip()
        if not val or val.startswith("data:"):
            return ""
        return urllib.parse.urljoin(self.page_url, val)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        if t == "meta":
            prop = amap.get("property", "").lower()
            name = amap.get("name", "").lower()
            content = amap.get("content", "")
            if prop == "og:image" and content and not self.og_image:
                cand = self._abs(content)
                if cand and not any(s in cand.lower() for s in self.SKIP_PATTERNS):
                    self.og_image = cand
            elif name in {"twitter:image", "twitter:image:src"} and content and not self.twitter_image:
                cand = self._abs(content)
                if cand and not any(s in cand.lower() for s in self.SKIP_PATTERNS):
                    self.twitter_image = cand
        elif t == "img":
            src = amap.get("src", "") or amap.get("data-src", "")
            abs_url = self._abs(src)
            if not abs_url:
                return
            lower = abs_url.lower()
            if any(skip in lower for skip in self.SKIP_PATTERNS):
                return
            if any(ext in lower for ext in (".jpg", ".jpeg", ".png", ".webp", "/upload/board/")):
                self.content_images.append(abs_url)


def extract_article_image_url(html_text: str, page_url: str) -> tuple[str, str]:
    """원문 HTML에서 가장 관련성 높은 대표 이미지 URL과 출처 라벨을 반환한다."""
    parser = _ArticleImageExtractor(page_url)
    parser.feed(html_text or "")
    # 교육부 게시물 첨부/본문 이미지(/upload/board/)가 있으면 최우선
    for img in parser.content_images:
        if "/upload/board/" in img.lower():
            return img, "원문 게시물 이미지"
    if parser.og_image:
        return parser.og_image, "원문 대표 이미지(og:image)"
    if parser.twitter_image:
        return parser.twitter_image, "원문 대표 이미지"
    if parser.content_images:
        return parser.content_images[0], "원문 본문 이미지"
    return "", ""


class _BoardLinkParser(HTMLParser):
    """공식 게시판 목록 HTML에서 게시물 링크와 제목을 추출한다."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict[str, str]] = []
        self._in_a = False
        self._href = ""
        self._text_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = dict(attrs)
            href = attr_map.get("href") or ""
            onclick = attr_map.get("onclick") or ""
            if "viewRenew.do" in href or "fn_view" in onclick or "boardSeq=" in href:
                self._in_a = True
                self._href = href or onclick
                self._text_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_a:
            self._text_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._in_a:
            title = re.sub(r"\s+", " ", "".join(self._text_buf)).strip()
            if title and len(title) >= 4:
                self.items.append({"href": self._href, "title": html_lib.unescape(title)})
            self._in_a = False
            self._href = ""
            self._text_buf = []


def default_http_get(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "PublicUnivUnionNewsletter/0.1",
            "Accept-Language": "ko-KR,ko;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def parse_moe_board_html(source_row: dict[str, Any], html_text: str, limit: int = 15) -> list[CollectedItem]:
    """교육부 게시판 HTML 텍스트를 파싱해 CollectedItem 목록을 반환한다."""
    parser = _BoardLinkParser()
    parser.feed(html_text)

    parsed_src = urllib.parse.urlsplit(source_row["url"])
    qs = dict(urllib.parse.parse_qsl(parsed_src.query))
    board_id = qs.get("boardID", "")
    menu_m = qs.get("m", "020402")
    base_origin = f"{parsed_src.scheme}://{parsed_src.netloc}" if parsed_src.netloc else ""

    items: list[CollectedItem] = []
    seen_seq: set[str] = set()
    for row in parser.items:
        href = row["href"]
        seq_match = re.search(r"boardSeq=(\d+)", href) or re.search(r"['\"](\d{5,})['\"]", href)
        if not seq_match:
            continue
        seq = seq_match.group(1)
        if seq in seen_seq:
            continue
        seen_seq.add(seq)
        full_url = f"{base_origin}/boardCnts/viewRenew.do?boardID={board_id}&boardSeq={seq}&lev=0&m={menu_m}&s=moe"
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=full_url,
                external_id=f"moe:{board_id}:{seq}",
                title=row["title"],
                excerpt="",
                license_note="교육부 누리집 공공누리 확인 필요(개별 게시물 기준)",
                speaker_label="교육부 발표",
            )
        )
        if len(items) >= limit:
            break
    return items



def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html_lib.unescape(cleaned)).strip()


def _parse_rss_date(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    m = re.search(r"(20\d{2})-(\d{2})-(\d{2})", val)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(val)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return val[:10]


def parse_moel_board_html(source_row: dict[str, Any], html_text: str, limit: int = 15) -> list[CollectedItem]:
    """고용노동부 보도자료(enewsList.do) HTML 목록에서 기사 제목·등록일·상세 링크를 추출한다."""
    parsed_src = urllib.parse.urlsplit(source_row["url"])
    base_origin = f"{parsed_src.scheme}://{parsed_src.netloc}" if parsed_src.netloc else "https://www.moel.go.kr"
    items: list[CollectedItem] = []
    seen_seq: set[str] = set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text or "", re.S):
        if "enewsView.do" not in tr:
            continue
        seq_m = re.search(r"news_seq=(\d+)", tr)
        a_m = re.search(r"enewsView\.do[^>]*>(.*?)</a>", tr, re.S)
        if not seq_m or not a_m:
            continue
        seq = seq_m.group(1)
        if seq in seen_seq:
            continue
        seen_seq.add(seq)
        title = _strip_html(a_m.group(1))
        if len(title) < 4:
            continue
        dt_m = re.search(r"(202\d)[.-](\d{2})[.-](\d{2})", tr)
        pub = f"{dt_m.group(1)}-{dt_m.group(2)}-{dt_m.group(3)}" if dt_m else ""
        full_url = f"{base_origin}/news/enews/report/enewsView.do?news_seq={seq}"
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=full_url,
                external_id=f"moel:{seq}",
                title=title,
                excerpt="",
                published_at=pub,
                modified_at=pub,
                license_note="고용노동부 누리집 보도자료(공공누리 출처표시)",
                speaker_label="고용노동부 발표",
            )
        )
        if len(items) >= limit:
            break
    return items


def parse_moel_policy_board_html(source_row: dict[str, Any], html_text: str, limit: int = 15) -> list[CollectedItem]:
    """고용노동부 정책자료실(policydata/list.do) HTML 목록에서 실무 안내 자료를 추출한다."""
    parsed_src = urllib.parse.urlsplit(source_row["url"])
    base_origin = f"{parsed_src.scheme}://{parsed_src.netloc}" if parsed_src.netloc else "https://www.moel.go.kr"
    items: list[CollectedItem] = []
    seen_seq: set[str] = set()
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text or "", re.S):
        if "bbs_seq=" not in tr:
            continue
        seq_m = re.search(r"bbs_seq=(\d+)", tr)
        a_m = re.search(r"<a[^>]+href=\"[^\"]*bbs_seq=\d+[^\"]*\"[^>]*>(.*?)</a>", tr, re.S)
        if not seq_m or not a_m:
            continue
        seq = seq_m.group(1)
        if seq in seen_seq:
            continue
        seen_seq.add(seq)
        title = _strip_html(a_m.group(1))
        if len(title) < 4:
            continue
        dt_m = re.search(r"(202\d)[.-](\d{2})[.-](\d{2})", tr)
        pub = f"{dt_m.group(1)}-{dt_m.group(2)}-{dt_m.group(3)}" if dt_m else ""
        full_url = f"{base_origin}/policy/policydata/view.do?bbs_seq={seq}"
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=full_url,
                external_id=f"moel_policy:{seq}",
                title=title,
                excerpt="",
                published_at=pub,
                modified_at=pub,
                license_note="고용노동부 정책자료실(공공누리 출처표시)",
                speaker_label="고용노동부 정책자료",
            )
        )
        if len(items) >= limit:
            break
    return items


def parse_korea_kr_board_html(source_row: dict[str, Any], html_text: str, limit: int = 15) -> list[CollectedItem]:
    """대한민국 정책브리핑(korea.kr) 정책뉴스 목록에서 기사 제목·요약·등록일·상세 링크를 추출한다."""
    parsed_src = urllib.parse.urlsplit(source_row["url"])
    base_origin = f"{parsed_src.scheme}://{parsed_src.netloc}" if parsed_src.netloc else "https://www.korea.kr"
    items: list[CollectedItem] = []
    seen_ids: set[str] = set()
    for m in re.finditer(r"policyNewsView\.do\?newsId=(\d+)[^\"']*[\"'][^>]*>(.*?)</a>", html_text or "", re.S):
        nid = m.group(1)
        if nid in seen_ids:
            continue
        raw_text = _strip_html(m.group(2))
        if len(raw_text) < 8:
            continue
        seen_ids.add(nid)
        parts = re.split(r"\s{2,}", raw_text, maxsplit=1)
        title = parts[0][:120].strip()
        excerpt = parts[1][:300].strip() if len(parts) > 1 else ""
        ctx = (html_text or "")[m.end() : m.end() + 400]
        dt_m = re.search(r"(202\d)[.-](\d{2})[.-](\d{2})", ctx)
        pub = f"{dt_m.group(1)}-{dt_m.group(2)}-{dt_m.group(3)}" if dt_m else ""
        full_url = f"{base_origin}/news/policyNewsView.do?newsId={nid}"
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=full_url,
                external_id=f"korea_kr:{nid}",
                title=title,
                excerpt=excerpt,
                published_at=pub,
                modified_at=pub,
                license_note="대한민국 정책브리핑(공공누리 출처표시)",
                speaker_label="대한민국 정책브리핑",
            )
        )
        if len(items) >= limit:
            break
    return items


def resolve_rss_endpoint(source_row: dict[str, Any]) -> str:
    raw_url = (source_row.get("url") or "").strip()
    if raw_url.startswith("gnews:"):
        q = raw_url[len("gnews:"):].strip()
        if "when:" not in q and "after:" not in q:
            q = f"({q}) when:14d"
        params = urllib.parse.urlencode({"q": q, "hl": "ko", "gl": "KR", "ceid": "KR:ko"})
        return f"https://news.google.com/rss/search?{params}"
    if raw_url.startswith("blogrss:"):
        blog_id = raw_url[len("blogrss:"):].strip().strip("/")
        blog_host = "rss.blog." + "naver.com"
        return f"https://{blog_host}/{blog_id}.xml"
    if raw_url and not raw_url.startswith("http"):
        return f"https://{raw_url}"
    return raw_url


def parse_rss_xml(source_row: dict[str, Any], xml_text: str, limit: int = 20) -> list[CollectedItem]:
    """RSS 2.0 및 Atom 피드에서 언론사 기사 메타데이터(제목·리드문·링크·대표이미지)를 추출한다."""
    root = ET.fromstring(xml_text)
    items: list[CollectedItem] = []
    org = source_row.get("organization") or "언론 보도"

    nodes = root.findall(".//item")
    is_atom = False
    if not nodes:
        nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    for node in nodes:
        if is_atom:
            ns = "{http://www.w3.org/2005/Atom}"
            title = _strip_html(node.findtext(f"{ns}title") or "")
            link_el = node.find(f"{ns}link")
            link = (link_el.attrib.get("href") if link_el is not None else "") or ""
            desc = _strip_html(node.findtext(f"{ns}summary") or node.findtext(f"{ns}content") or "")
            pub = _parse_rss_date(node.findtext(f"{ns}updated") or node.findtext(f"{ns}published") or "")
            press_name = org
            img_url = ""
        else:
            title = _strip_html(node.findtext("title") or "")
            link = (node.findtext("link") or "").strip()
            desc = _strip_html(node.findtext("description") or "")
            pub = _parse_rss_date(node.findtext("pubDate") or "")
            src_el = node.find("source")
            press_name = _strip_html(src_el.text) if (src_el is not None and src_el.text) else org
            # 구글 뉴스 RSS 제목 끝의 " - 언론사명" 정리
            if source_row.get("collector_type") == "google_news_rss" and f" - {press_name}" in title:
                title = title.rsplit(f" - {press_name}", 1)[0].strip()
            img_url = ""
            enc = node.find("enclosure")
            if enc is not None and (enc.attrib.get("type") or "").startswith("image"):
                img_url = enc.attrib.get("url", "")
            if not img_url:
                for child in node:
                    if child.tag.endswith("content") or child.tag.endswith("thumbnail"):
                        cand = child.attrib.get("url", "")
                        if cand:
                            img_url = cand
                            break

        if not title or not link:
            continue
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=link,
                external_id=hashlib.sha1(link.encode("utf-8")).hexdigest()[:16],
                title=title,
                excerpt=desc[:320],
                published_at=pub,
                modified_at=pub,
                license_note=f"{press_name} RSS 메타데이터·원문 링크 유입",
                speaker_label=f"{press_name} 보도",
                image_url=img_url,
                image_credit=f"원문 대표 이미지 · {press_name}" if img_url else "",
            )
        )
        if len(items) >= limit:
            break
    return items


def parse_assembly_bill_xml(source_row: dict[str, Any], xml_text: str) -> list[CollectedItem]:
    """국회사무처 의안정보 API XML 응답을 파싱한다."""
    root = ET.fromstring(xml_text)
    items: list[CollectedItem] = []
    for node in root.findall(".//item"):
        bill_id = (node.findtext("billId") or "").strip()
        bill_no = (node.findtext("billNo") or "").strip()
        bill_name = (node.findtext("billName") or "").strip()
        propose_dt = (node.findtext("proposeDt") or "").strip()
        proc_stage = (node.findtext("procStageCd") or node.findtext("generalResult") or "발의").strip()
        detail_link = (node.findtext("detailLink") or "").strip() or source_row["url"]
        if not bill_name:
            continue
        items.append(
            CollectedItem(
                source_id=source_row["source_id"],
                raw_url=detail_link,
                external_id=bill_id or bill_no,
                title=f"[의안 {bill_no}] {bill_name}" if bill_no else bill_name,
                excerpt=f"의안번호 {bill_no}, 제안일 {propose_dt}, 현재 확인된 처리단계: {proc_stage}.",
                published_at=propose_dt,
                license_note="공공데이터포털 국회사무처 의안정보 통합 API",
                speaker_label="국회 의안",
                metadata={"bill_id": bill_id, "bill_no": bill_no, "proc_stage": proc_stage},
            )
        )
    return items


def store_collected_item(db: Database, item: CollectedItem) -> tuple[int, str]:
    """수집 문서를 권한 검증 후 저장한다.

    같은 정규 URL의 내용이 바뀌면 raw_document_versions에 판본으로 보존한다.
    반환: (doc_id, status ['inserted', 'updated_version', 'unchanged'])
    """
    if is_blocked_url(item.raw_url):
        raise ComplianceError(f"차단된 제공처 URL입니다: {item.raw_url}")

    conn = db.connect()
    try:
        src = conn.execute("SELECT * FROM sources WHERE source_id = ?", (item.source_id,)).fetchone()
        if not src:
            raise ComplianceError(f"미등록 출처입니다: {item.source_id}")
        source_dict = dict(src)
    finally:
        conn.close()

    assert_source_permission(source_dict, "collect")
    excerpt_to_store = item.excerpt
    if excerpt_to_store and not bool(source_dict.get("allow_store_excerpt")):
        excerpt_to_store = ""

    canonical = normalize_url(item.raw_url)
    body_hash = compute_body_hash(item.title, excerpt_to_store)
    ts = now_kst_iso()

    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM raw_documents WHERE canonical_url = ?",
            (canonical,),
        ).fetchone()

        if existing:
            if existing["body_hash"] == body_hash and existing["title"] == item.title:
                return int(existing["doc_id"]), "unchanged"

            new_ver = int(existing["revision_count"]) + 1
            conn.execute(
                """
                INSERT INTO raw_document_versions (
                    doc_id, version_no, title, excerpt, body_hash, modified_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    existing["doc_id"],
                    int(existing["revision_count"]),
                    existing["title"],
                    existing["excerpt"],
                    existing["body_hash"],
                    existing["modified_at"],
                    ts,
                ),
            )
            conn.execute(
                """
                UPDATE raw_documents
                SET title = ?, excerpt = ?, body_hash = ?, modified_at = ?,
                    collected_at = ?, revision_count = ?, license_note = ?,
                    has_third_party_rights = ?, is_internal_memo = ?, speaker_label = ?,
                    image_url = ?, image_credit = ?, raw_metadata_json = ?
                WHERE doc_id = ?
                """,
                (
                    item.title,
                    excerpt_to_store,
                    body_hash,
                    item.modified_at or ts[:10],
                    ts,
                    new_ver,
                    item.license_note,
                    int(item.has_third_party_rights),
                    int(item.is_internal_memo),
                    item.speaker_label,
                    item.image_url,
                    item.image_credit,
                    json.dumps(item.metadata, ensure_ascii=False),
                    existing["doc_id"],
                ),
            )
            return int(existing["doc_id"]), "updated_version"

        cur = conn.execute(
            """
            INSERT INTO raw_documents (
                source_id, external_id, canonical_url, raw_url, title, excerpt,
                body_hash, published_at, modified_at, collected_at, revision_count,
                license_note, has_third_party_rights, is_internal_memo,
                speaker_label, image_url, image_credit, raw_metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.source_id,
                item.external_id,
                canonical,
                item.raw_url,
                item.title,
                excerpt_to_store,
                body_hash,
                item.published_at,
                item.modified_at,
                ts,
                item.license_note,
                int(item.has_third_party_rights),
                int(item.is_internal_memo),
                item.speaker_label,
                item.image_url,
                item.image_credit,
                json.dumps(item.metadata, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid), "inserted"


def ingest_snapshot_file(db: Database, snapshot_path: Path) -> dict[str, Any]:
    """실제 공식 출처에서 확인·보존한 JSON 스냅샷을 DB에 적재한다."""
    payload = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    items_raw = payload.get("documents", [])
    moe_tpl = payload.get("moe_view_template", "")
    inserted = 0
    updated = 0
    unchanged = 0
    blocked: list[dict[str, str]] = []

    for entry in items_raw:
        entry_url = entry.get("url")
        if not entry_url and entry.get("url_host") and entry.get("url_path"):
            scheme = entry.get("url_scheme", "https")
            entry_url = f"{scheme}://{entry['url_host']}{entry['url_path']}"
        if not entry_url and moe_tpl and entry.get("board_id") and entry.get("board_seq"):
            entry_url = moe_tpl.format(
                board_id=entry["board_id"],
                board_seq=entry["board_seq"],
                menu_m=entry.get("menu_m", "020402"),
            )
        img_url = entry.get("image_url", "")
        if not img_url and entry.get("image_host") and entry.get("image_path"):
            img_url = f"https://{entry['image_host']}{entry['image_path']}"
        item = CollectedItem(
            source_id=entry["source_id"],
            raw_url=entry_url or "",
            external_id=entry.get("external_id", ""),
            title=entry["title"],
            excerpt=entry.get("excerpt", ""),
            published_at=entry.get("published_at", ""),
            modified_at=entry.get("modified_at", ""),
            license_note=entry.get("license_note", ""),
            has_third_party_rights=bool(entry.get("has_third_party_rights", False)),
            is_internal_memo=bool(entry.get("is_internal_memo", False)),
            speaker_label=entry.get("speaker_label", ""),
            image_url=img_url,
            image_credit=entry.get("image_credit", ""),
            metadata=entry.get("metadata", {}),
        )
        try:
            _, st = store_collected_item(db, item)
            if st == "inserted":
                inserted += 1
            elif st == "updated_version":
                updated += 1
            else:
                unchanged += 1
        except ComplianceError as exc:
            blocked.append({"title": item.title, "reason": str(exc)})

    ts = now_kst_iso()
    with db.transaction() as conn:
        for sid in {e["source_id"] for e in items_raw}:
            conn.execute(
                """
                UPDATE sources
                SET last_attempt_at = ?, last_success_at = ?, last_status = 'ok', last_error = NULL
                WHERE source_id = ? AND enabled = 1
                """,
                (ts, ts, sid),
            )
        conn.execute(
            """
            INSERT INTO collection_runs (
                started_at, finished_at, overall_status, total_sources,
                succeeded_sources, failed_sources, new_documents, summary_json
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                ts,
                ts,
                "new_items" if (inserted + updated) > 0 else "no_new_items",
                len({e["source_id"] for e in items_raw}),
                len({e["source_id"] for e in items_raw}),
                inserted + updated,
                json.dumps(
                    {"mode": "verified_snapshot", "inserted": inserted, "updated": updated, "blocked": blocked},
                    ensure_ascii=False,
                ),
            ),
        )

    return {
        "status": "new_items" if (inserted + updated) > 0 else "no_new_items",
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "blocked": blocked,
    }


def add_manual_link(
    db: Database,
    url: str,
    title: str,
    why_important: str,
    published_at: str = "",
    speaker_label: str = "편집자 확인",
    is_internal_memo: bool = False,
) -> tuple[int, str]:
    """편집자 수동 링크 또는 지부장 제보(원문 링크 + 왜 중요한가 한 줄)를 등록한다."""
    item = CollectedItem(
        source_id="union_hq_manual",
        raw_url=url,
        title=title,
        excerpt=why_important,
        published_at=published_at or now_kst_iso()[:10],
        license_note="편집자 독립 확인 사실 및 출처 링크",
        is_internal_memo=is_internal_memo,
        speaker_label=speaker_label,
        metadata={"manual_entry": True},
    )
    return store_collected_item(db, item)


def run_live_collection(
    db: Database,
    cfg: AppConfig,
    limit_per_source: int = 15,
    http_get: Callable[[str, int], str] = default_http_get,
) -> dict[str, Any]:
    """활성화된 공식 출처를 순회 수집한다.

    출처 장애 시 해당 출처의 last_success_at은 앞으로 옮기지 않고,
    'no_new_items' / 'partial_failure' / 'total_failure' / 'new_items'를 구분한다.
    """
    started_at = now_kst_iso()
    t0 = time.monotonic()
    conn = db.connect()
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM sources WHERE enabled = 1").fetchall()]
    finally:
        conn.close()

    runnable = [r for r in rows if r["collector_type"] in {"moe_board", "moel_board", "moel_policy_board", "korea_kr_board", "assembly_bill_api", "rss_feed", "google_news_rss"}]
    succeeded = 0
    failed = 0
    new_docs = 0
    per_source: list[dict[str, Any]] = []
    gnews_calls = 0

    for src in runnable:
        attempt_ts = now_kst_iso()
        try:
            assert_source_permission(src, "collect")
            src_limit = 25 if src["source_id"] in {"labortoday_rss", "mcst_policy_blog_rss"} else limit_per_source
            if src["collector_type"] == "moe_board":
                body = http_get(src["url"], 12)
                collected = parse_moe_board_html(src, body, limit=src_limit)
            elif src["collector_type"] == "moel_board":
                body = http_get(src["url"], 12)
                collected = parse_moel_board_html(src, body, limit=src_limit)
            elif src["collector_type"] == "moel_policy_board":
                body = http_get(src["url"], 12)
                collected = parse_moel_policy_board_html(src, body, limit=src_limit)
            elif src["collector_type"] == "korea_kr_board":
                body = http_get(src["url"], 12)
                collected = parse_korea_kr_board_html(src, body, limit=src_limit)
            elif src["collector_type"] in {"rss_feed", "google_news_rss"}:
                if src["collector_type"] == "google_news_rss" and gnews_calls > 0:
                    time.sleep(0.8)
                if src["collector_type"] == "google_news_rss":
                    gnews_calls += 1
                endpoint = resolve_rss_endpoint(src)
                body = http_get(endpoint, 12)
                collected = parse_rss_xml(src, body, limit=src_limit)
            elif src["collector_type"] == "assembly_bill_api":
                if not cfg.assembly_bill_api_key:
                    raise RuntimeError("ASSEMBLY_BILL_API_KEY가 설정되지 않았습니다.")
                params = urllib.parse.urlencode(
                    {
                        "serviceKey": cfg.assembly_bill_api_key,
                        "numOfRows": str(limit_per_source),
                        "pageNo": "1",
                        "committee_nm": "교육위원회",
                    }
                )
                body = http_get(f"{src['url']}?{params}", 12)
                collected = parse_assembly_bill_xml(src, body)
            else:
                continue

            src_new = 0
            for item in collected:
                # 라이브 수집 시 원문 페이지에서 og:image / 본문 대표 이미지를 자동 추출
                if not item.image_url and item.raw_url.startswith("http") and "news.google.com/" not in item.raw_url:
                    try:
                        detail_html = http_get(item.raw_url, 8)
                        extracted_img, extracted_credit = extract_article_image_url(detail_html, item.raw_url)
                        if extracted_img:
                            item.image_url = extracted_img
                            item.image_credit = extracted_credit
                    except Exception:
                        pass
                _, st = store_collected_item(db, item)
                if st in {"inserted", "updated_version"}:
                    src_new += 1
                    new_docs += 1

            succeeded += 1
            with db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE sources
                    SET last_attempt_at = ?, last_success_at = ?, last_status = 'ok', last_error = NULL
                    WHERE source_id = ?
                    """,
                    (attempt_ts, attempt_ts, src["source_id"]),
                )
            per_source.append({"source_id": src["source_id"], "status": "ok", "new": src_new, "fetched": len(collected)})
        except Exception as exc:
            failed += 1
            with db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE sources
                    SET last_attempt_at = ?, last_status = 'failed', last_error = ?
                    WHERE source_id = ?
                    """,
                    (attempt_ts, str(exc), src["source_id"]),
                )
            per_source.append({"source_id": src["source_id"], "status": "failed", "error": str(exc)})

    if len(runnable) > 0 and failed == len(runnable):
        overall = "total_failure"
    elif failed > 0:
        overall = "partial_failure"
    elif new_docs == 0:
        overall = "no_new_items"
    else:
        overall = "new_items"

    finished_at = now_kst_iso()
    elapsed_ms = int((time.monotonic() - t0) * 1000)
    summary = {
        "overall_status": overall,
        "total_sources": len(runnable),
        "succeeded_sources": succeeded,
        "failed_sources": failed,
        "new_documents": new_docs,
        "per_source": per_source,
        "elapsed_ms": elapsed_ms,
    }
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO collection_runs (
                started_at, finished_at, overall_status, total_sources,
                succeeded_sources, failed_sources, new_documents, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at,
                finished_at,
                overall,
                len(runnable),
                succeeded,
                failed,
                new_docs,
                json.dumps(summary, ensure_ascii=False),
            ),
        )
    db.log_cost(started_at[:10], "collect", "rule_only", 0, 0, 0.0, elapsed_ms)
    return summary
