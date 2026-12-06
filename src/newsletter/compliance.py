"""출처 이용조건 검증, 비공개 보호 및 근거 정합성 검사 모듈."""

from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import urlparse

DEFAULT_BLOCKED_TOKENS = ("naver",)

# 외부 모델 입력 또는 공유 카드에 들어가면 안 되는 민감/내부 표식
INTERNAL_SENSITIVE_MARKERS = (
    "대외비",
    "내부 교섭 메모",
    "비공개 협상",
    "제보자 신원",
    "제보자 실명",
)

PHONE_PATTERN = re.compile(r"01[016789]-?\d{3,4}-?\d{4}")
NUMBER_PATTERN = re.compile(r"\d+(?:[.,]\d+)*\s*(?:억\s*원|조\s*원|만\s*원|천\s*원|원|명|개교|건|%|년|월|일)")
DEFINITIVE_CLAIMS = ("임금 인상 확정", "전원 확정", "필수 제출 마감", "즉시 시행 확정")


class ComplianceError(PermissionError):
    """이용조건 또는 비공개 정책 위반 시 발생."""


ALLOWED_OFFICIAL_BLOG_PATHS = (
    "/we-korea",
    "/we-korea.xml",
)


def is_blocked_url(url: str, blocked_tokens: Iterable[str] = DEFAULT_BLOCKED_TOKENS) -> bool:
    if not url:
        return False
    lower = url.lower()
    parsed = urlparse(lower)
    host = parsed.netloc
    path = parsed.path or ""
    # 문화체육관광부 대한민국 정책브리핑 공식 블로그(we-korea) RSS·게시글은 공식 정부 출처로 허용한다.
    if host.endswith("blog.naver.com") and any(
        path == allowed or path.startswith(f"{allowed}/") for allowed in ALLOWED_OFFICIAL_BLOG_PATHS
    ):
        return False
    for token in blocked_tokens:
        t = token.lower().strip()
        if not t:
            continue
        if t in host and ("openapi" in host or "search" in host or "/api" in path or host.endswith(f"{t}.com")):
            return True
    return False


def assert_source_permission(source_row: dict[str, Any], action: str) -> None:
    """출처대장에 기록된 권한이 명시적으로 true일 때만 작업을 허용한다."""
    if not source_row:
        raise ComplianceError("출처대장에 등록되지 않은 출처입니다.")

    url = source_row.get("url", "")
    if is_blocked_url(url):
        raise ComplianceError(f"정책상 제외된 제공처입니다: {url}")

    if not source_row.get("terms_verified_at"):
        raise ComplianceError(
            f"이용조건 확인일이 비어 있어 '{action}' 작업을 중단합니다: {source_row.get('source_id')}"
        )

    flag_map = {
        "collect": "allow_collect",
        "store_excerpt": "allow_store_excerpt",
        "ai_input": "allow_ai_input",
        "summarize": "allow_summarize",
        "image_use": "allow_image_use",
    }
    col = flag_map.get(action)
    if not col:
        raise ComplianceError(f"알 수 없는 권한 작업입니다: {action}")

    if not bool(source_row.get(col)):
        raise ComplianceError(
            f"출처 '{source_row.get('source_id')}'에 '{action}' 권한이 허용되지 않았습니다."
        )


def can_send_to_external_ai(source_row: dict[str, Any], doc_row: dict[str, Any]) -> tuple[bool, str]:
    """외부 AI 모델 입력 가능 여부를 반환한다."""
    try:
        assert_source_permission(source_row, "ai_input")
    except ComplianceError as exc:
        return False, str(exc)

    if doc_row.get("is_internal_memo"):
        return False, "내부 교섭 메모·비공개 제보는 외부 모델 입력에서 제외합니다."

    if doc_row.get("has_third_party_rights"):
        return False, "제3자 권리 표시가 있는 자료는 외부 모델 입력에서 제외합니다."

    combined = f"{doc_row.get('title', '')} {doc_row.get('excerpt', '')}"
    for marker in INTERNAL_SENSITIVE_MARKERS:
        if marker in combined:
            return False, f"민감 내부 표식('{marker}')이 감지되어 외부 모델 입력을 차단합니다."

    if PHONE_PATTERN.search(combined):
        return False, "휴대전화 번호 패턴이 감지되어 외부 모델 입력을 차단합니다."

    return True, "ok"


def sanitize_public_card_text(text: str) -> str:
    """카드 출력 전 휴대전화 번호 등 민감 패턴을 마스킹한다."""
    return PHONE_PATTERN.sub("[연락처 보호]", text or "")


def verify_summary_against_source(
    source_title: str,
    source_excerpt: str,
    summary_text: str,
    branch_check_note: str,
) -> list[str]:
    """요약문에 원문에 없는 숫자·기한·과도한 확정 표현이 있는지 검사한다."""
    flags: list[str] = []
    source_blob = f"{source_title} {source_excerpt}"
    source_nums = {re.sub(r"\s+", "", m) for m in NUMBER_PATTERN.findall(source_blob)}
    summary_nums = {re.sub(r"\s+", "", m) for m in NUMBER_PATTERN.findall(summary_text)}

    unverified_nums = sorted(summary_nums - source_nums)
    if unverified_nums:
        flags.append(f"원문 미확인 수치/기한 감지: {', '.join(unverified_nums)}")

    for phrase in DEFINITIVE_CLAIMS:
        if phrase in summary_text and phrase not in source_blob:
            flags.append(f"원문 근거 없는 확정 표현 감지: {phrase}")

    if not source_excerpt or len(source_excerpt.strip()) < 25:
        flags.append("원문 발췌 분량 부족 — 편집자 원문 직접 대조 필요")

    if "까지 회신" in branch_check_note and "회신" not in source_blob:
        flags.append("원문에 없는 회신 기한 자동 삽입 의심")

    return flags
