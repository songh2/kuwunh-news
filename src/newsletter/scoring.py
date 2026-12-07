"""지부·직종·고용형태·노동현안 분류 및 우선순위 평가 모듈.

- 제외어는 즉시 탈락시키지 않고 감점에만 사용한다.
- 노동 신호가 함께 감지되면 검토 후보로 복원한다.
- 기관·교수단체·대학 측 발언은 주체를 명시한다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class ScoringResult:
    universities: list[str]
    job_groups: list[str]
    labor_signals: list[str]
    demotion_hits: list[str]
    restored_from_demotion: bool
    speaker_label: str
    stage: str
    category: str
    section_code: str
    priority_score: float
    should_include: bool
    drop_reason: str = ""


class TaxonomyScorer:
    def __init__(self, taxonomy_path: Path):
        self.data = json.loads(Path(taxonomy_path).read_text(encoding="utf-8"))
        self.universities = self.data.get("universities", [])
        self.job_groups = self.data.get("job_groups", [])
        self.labor_signals = self.data.get("labor_priority_signals", [])
        self.demotion_keywords = self.data.get("demotion_keywords", [])
        self.speaker_markers = self.data.get("speaker_markers", [])
        self.stage_keywords: dict[str, int] = self.data.get("stage_keywords", {})

    def detect_universities(self, text: str) -> list[str]:
        found: list[str] = []
        for u in self.universities:
            names = [u["official_name"]] + list(u.get("aliases", []))
            if any(name in text for name in names):
                found.append(u["official_name"])
        return found

    def detect_job_groups(self, text: str) -> list[str]:
        found: list[str] = []
        for j in self.job_groups:
            aliases = [j["label"]] + list(j.get("aliases", []))
            if any(a in text for a in aliases):
                found.append(j["label"])
        return found

    def detect_stage(self, text: str) -> str:
        # 부정 표현("확정되지", "미확정" 등)에 포함된 단계 키워드는 오탐을 막기 위해 제외한다.
        negated_cleaned = text
        for neg in ("미확정", "확정되지", "확정 안", "의결되지", "통과되지", "시행되지", "선정되지", "시행령", "시행규칙"):
            negated_cleaned = negated_cleaned.replace(neg, "")
        matched: list[tuple[int, str]] = []
        for kw, rank in self.stage_keywords.items():
            if kw in negated_cleaned:
                matched.append((rank, kw))
        if not matched:
            return "발표"
        matched.sort(key=lambda x: x[0], reverse=True)
        return matched[0][1]

    def detect_speaker(self, text: str, default_speaker: str = "") -> str:
        for m in self.speaker_markers:
            if m["pattern"] in text:
                return m["label"]
        return default_speaker or "출처 확인 필요"

    def score_document(self, doc: dict[str, Any]) -> ScoringResult:
        text = f"{doc.get('title', '')} {doc.get('excerpt', '')}"
        univs = self.detect_universities(text)
        jobs = self.detect_job_groups(text)
        signals = [kw for kw in self.labor_signals if kw in text]
        demotions = [kw for kw in self.demotion_keywords if kw in text]
        stage = self.detect_stage(text)
        speaker = self.detect_speaker(text, doc.get("speaker_label", ""))

        # 점수 계산: 지부/직종 영향 + 노동 신호 + 공식 정책/재정 신호
        score = 0.0
        score += min(len(univs), 3) * 18.0
        score += min(len(jobs), 3) * 20.0
        score += min(len(signals), 5) * 14.0

        # 제외어는 감점에만 적용하고, 노동 신호나 직종 신호가 있으면 복원한다.
        restored = False
        if demotions:
            if signals or jobs:
                score -= len(demotions) * 6.0
                restored = True
            else:
                score -= len(demotions) * 25.0

        # 직접 관련성이 있는 고등교육·국립대 키워드
        is_higher_ed = any(
            k in text
            for k in (
                "국립대", "국립대학", "거점국립대", "고등교육", "대학", "산학협력단",
                "공무직", "대학회계", "조교", "전국대학노동조합",
            )
        )
        # 공공기관(국립대) 단체협약 활용 정책 및 노동법률·노동위원회 판정 핵심 신호
        labor_law_revision_terms = (
            "개정 근로기준법", "근로기준법", "휴게시간", "반차", "난임치료휴가",
            "육아기 단축", "육아휴직", "육아 단축근무", "출산전후휴가", "배우자 출산휴가",
            "직장 내 성희롱", "직장 내 괴롭힘", "남녀고용평등법", "기간제법",
            "산업안전보건법", "노조법", "제대군인법", "근로자퇴직급여",
        )
        is_direct_labor_law_revision = any(k in text for k in labor_law_revision_terms)
        is_public_labor_or_law = bool(signals) and (
            is_direct_labor_law_revision
            or any(
                k in text
                for k in (
                    "공공부문", "공공기관", "공무원", "단체협약", "단체교섭", "임금교섭",
                    "노동위원회", "중앙노동위원회", "중노위", "지방노동위원회", "지노위",
                    "부당해고", "부당노동행위", "차별시정", "교섭단위", "원청 사용자성",
                    "통상임금", "최저임금", "취업규칙", "임금체계",
                    "정년연장", "호봉", "경력 인정", "의무복무",
                    "퇴직급여", "산업안전", "중대재해",
                )
            )
        )
        # 조합원에게 즉시 적용되는 근로기준법·노동관계법령 개정 안내는 최우선 가산
        if is_direct_labor_law_revision:
            score += 26.0
        if doc.get("source_id") in {"moel_policy_data", "moe_policy_univ"} and (signals or is_direct_labor_law_revision):
            score += 18.0
        if not is_higher_ed and not is_public_labor_or_law and not univs and not jobs:
            return ScoringResult(
                universities=univs,
                job_groups=jobs,
                labor_signals=signals,
                demotion_hits=demotions,
                restored_from_demotion=False,
                speaker_label=speaker,
                stage=stage,
                category="기타",
                section_code="reference",
                priority_score=0.0,
                should_include=False,
                drop_reason="국공립대·고등교육·공공부문 노동법률 관련성 없음",
            )

        if demotions and not (signals or jobs) and score < 10.0:
            return ScoringResult(
                universities=univs,
                job_groups=jobs,
                labor_signals=signals,
                demotion_hits=demotions,
                restored_from_demotion=False,
                speaker_label=speaker,
                stage=stage,
                category="일반안내",
                section_code="reference",
                priority_score=score,
                should_include=False,
                drop_reason=f"노동 신호 없는 감점 대상({', '.join(demotions)})",
            )

        # 분야 분류
        if any(k in text for k in ("노동위원회", "중노위", "지노위", "부당해고", "부당노동행위", "차별시정", "교섭단위", "원청 사용자성", "대법원", "행정법원", "판결", "판정")):
            category = "노동법률·판정"
        elif is_direct_labor_law_revision or any(k in text for k in ("고등교육법", "시행령", "의안", "국무회의", "규제특례", "통폐합", "통합")):
            category = "법령·제도"
        elif any(k in text for k in ("예산", "회계", "인건비", "수당", "임금", "호봉", "통상임금", "최저임금", "지원 대상", "억 원", "조 원")):
            category = "대학재정"
        elif any(k in text for k in ("단체교섭", "임금교섭", "단체협약", "고용승계", "전보", "연장근로", "처우개선", "공무직위원회", "단축근무", "정년연장", "경력 인정")):
            category = "노동·교섭"
        else:
            category = "고등교육"

        # 편집 순서(섹션) 배정
        # ① action_today ② national_policy ③ branch_field ④ followup_correction (reference는 하단)
        if is_direct_labor_law_revision and score >= 28.0:
            section_code = "action_today"
        elif any(k in text for k in ("마감", "입법예고", "시행령", "국무회의 통과", "예산", "선정")) and score >= 28.0:
            section_code = "action_today" if ("예산" in text or "선정" in text or "연장근로" in text) else "national_policy"
        elif univs and (jobs or signals):
            section_code = "branch_field"
        elif signals or jobs:
            section_code = "national_policy"
        else:
            section_code = "reference"

        # 소수 지부 단일 현장 현안도 전국 파급력이 작다는 이유로 탈락시키지 않는다.
        should_include = score >= 14.0 or bool(univs and (jobs or signals))
        drop_reason = "" if should_include else "우선순위 기준 미달(참고 후보)"

        return ScoringResult(
            universities=univs,
            job_groups=jobs,
            labor_signals=signals,
            demotion_hits=demotions,
            restored_from_demotion=restored,
            speaker_label=speaker,
            stage=stage,
            category=category,
            section_code=section_code,
            priority_score=round(score, 2),
            should_include=should_include,
            drop_reason=drop_reason,
        )
