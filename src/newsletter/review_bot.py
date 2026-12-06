"""텔레그램 1:1 편집·검수 워크플로우 및 판본 관리 모듈.

- 지정 편집자(primary_editor)와 대리 편집자(deputy_editor)의 숫자형 ID와 개인 대화만 허용한다.
- 기사 번호 단위 편집: 원문 보기 · 제외/복구 · 제목 수정 · 확인사항 수정 · 본부 요청 전환 · 대표 기사 선택
- 수정할 때마다 새 판(revision_no + 1)을 생성하고 변경 전후 diff를 반환하며, 이전 판의 승인 버튼은 만료한다.
"""

from __future__ import annotations

import json
from typing import Any

from .config import AppConfig, now_kst_iso
from .db import Database
from .renderer import load_revision_bundle


class ReviewPermissionError(PermissionError):
    """권한 없는 편집자 또는 비허용 대화 유형 요청 시 발생."""


class StaleRevisionError(ValueError):
    """만료된 이전 판본에 대한 승인·편집 시도 시 발생."""


def verify_editor_access(cfg: AppConfig, editor_id: int, chat_type: str = "private") -> str:
    if chat_type != "private":
        raise ReviewPermissionError("편집·승인은 관리자 1:1 개인 대화(private)에서만 가능합니다.")
    role = cfg.editor_role(int(editor_id))
    if not role:
        raise ReviewPermissionError(f"허가되지 않은 편집자 ID입니다: {editor_id}")
    return role


def build_telegram_review_keyboard(issue_id: int, revision_no: int, item_order: int, is_excluded: bool) -> dict[str, Any]:
    """텔레그램 인라인 키보드(JSON 직렬화 가능) 구조를 생성한다."""
    toggle_label = "복구" if is_excluded else "제외"
    return {
        "inline_keyboard": [
            [
                {"text": "원문 보기", "callback_data": f"view:{issue_id}:{revision_no}:{item_order}"},
                {"text": toggle_label, "callback_data": f"toggle:{issue_id}:{revision_no}:{item_order}"},
                {"text": "대표 기사", "callback_data": f"feature:{issue_id}:{revision_no}:{item_order}"},
            ],
            [
                {"text": "제목 수정(답장)", "callback_data": f"edit_title:{issue_id}:{revision_no}:{item_order}"},
                {"text": "확인사항 수정(답장)", "callback_data": f"edit_check:{issue_id}:{revision_no}:{item_order}"},
            ],
        ]
    }


def build_approval_keyboard(issue_id: int, revision_no: int, destination: str) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [
                {
                    "text": f"제{revision_no}판 승인 및 발송 예약",
                    "callback_data": f"approve:{issue_id}:{revision_no}:{destination}",
                }
            ]
        ]
    }


def apply_item_edit(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    expected_revision_no: int,
    editor_id: int,
    item_order: int,
    operation: str,
    new_value: str = "",
    chat_type: str = "private",
) -> dict[str, Any]:
    """기사 단위 수정을 새 판본(revision_no + 1)으로 기록하고 이전 판을 만료한다.

    operation:
      - 'exclude' | 'restore'
      - 'edit_title'
      - 'edit_check'
      - 'set_hq_request' | 'set_editor_suggestion'
      - 'set_featured'
    """
    role = verify_editor_access(cfg, editor_id, chat_type=chat_type)
    ts = now_kst_iso()

    with db.transaction() as conn:
        issue = conn.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
        if not issue:
            raise ValueError(f"존재하지 않는 호입니다: {issue_id}")
        current_rev_no = int(issue["current_revision_no"])
        if current_rev_no != expected_revision_no:
            raise StaleRevisionError(
                f"이미 만료된 판본(제{expected_revision_no}판)입니다. 최신 판(제{current_rev_no}판)에서 작업해 주세요."
            )

        old_rev = conn.execute(
            "SELECT * FROM issue_revisions WHERE issue_id = ? AND revision_no = ?",
            (issue_id, current_rev_no),
        ).fetchone()
        old_items = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM revision_items WHERE revision_id = ? ORDER BY item_order ASC",
                (old_rev["revision_id"],),
            ).fetchall()
        ]
        target = next((i for i in old_items if int(i["item_order"]) == int(item_order)), None)
        if not target:
            raise ValueError(f"기사 번호 {item_order}을 찾을 수 없습니다.")

        before_snapshot = {
            "item_order": target["item_order"],
            "headline": target["headline"],
            "branch_check_note": target["branch_check_note"],
            "action_type": target["action_type"],
            "excluded": bool(target["excluded"]),
            "is_featured": bool(target["is_featured"]),
        }

        # 이전 판본 만료 처리
        conn.execute(
            "UPDATE issue_revisions SET status = 'superseded' WHERE revision_id = ?",
            (old_rev["revision_id"],),
        )

        new_rev_no = current_rev_no + 1
        change_desc = f"기사 #{item_order} {operation}"
        cur_rev = conn.execute(
            """
            INSERT INTO issue_revisions (
                issue_id, revision_no, parent_revision_no, status, created_by, change_summary, created_at
            ) VALUES (?, ?, ?, 'active_review', ?, ?, ?)
            """,
            (issue_id, new_rev_no, current_rev_no, f"{role}:{editor_id}", change_desc, ts),
        )
        new_rev_id = int(cur_rev.lastrowid)

        after_snapshot = dict(before_snapshot)
        for it in old_items:
            row = dict(it)
            is_target = int(row["item_order"]) == int(item_order)
            if operation == "set_featured":
                row["is_featured"] = 1 if is_target else 0
                if is_target:
                    after_snapshot["is_featured"] = True
            elif is_target:
                if operation == "exclude":
                    row["excluded"] = 1
                    after_snapshot["excluded"] = True
                elif operation == "restore":
                    row["excluded"] = 0
                    after_snapshot["excluded"] = False
                elif operation == "edit_title":
                    if not new_value.strip():
                        raise ValueError("수정할 제목이 비어 있습니다.")
                    row["headline"] = new_value.strip()
                    after_snapshot["headline"] = row["headline"]
                elif operation == "edit_check":
                    if not new_value.strip():
                        raise ValueError("수정할 확인사항이 비어 있습니다.")
                    row["branch_check_note"] = new_value.strip()
                    after_snapshot["branch_check_note"] = row["branch_check_note"]
                elif operation == "set_hq_request":
                    row["action_type"] = "hq_request"
                    after_snapshot["action_type"] = "hq_request"
                elif operation == "set_editor_suggestion":
                    row["action_type"] = "editor_suggestion"
                    after_snapshot["action_type"] = "editor_suggestion"
                else:
                    raise ValueError(f"지원하지 않는 편집 작업입니다: {operation}")

            conn.execute(
                """
                INSERT INTO revision_items (
                    revision_id, event_id, item_order, section_code, is_featured, excluded,
                    category_tag, target_label, headline, confirmed_facts, branch_check_note,
                    action_type, speaker_attribution, evidence_summary, evidence_url,
                    evidence_dates, image_url, image_credit, verification_flags_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rev_id,
                    row["event_id"],
                    row["item_order"],
                    row["section_code"],
                    row["is_featured"],
                    row["excluded"],
                    row["category_tag"],
                    row["target_label"],
                    row["headline"],
                    row["confirmed_facts"],
                    row["branch_check_note"],
                    row["action_type"],
                    row["speaker_attribution"],
                    row["evidence_summary"],
                    row["evidence_url"],
                    row["evidence_dates"],
                    row.get("image_url", ""),
                    row.get("image_credit", ""),
                    row["verification_flags_json"],
                    ts,
                ),
            )

        conn.execute(
            "UPDATE issues SET current_revision_no = ?, status = 'review', updated_at = ? WHERE issue_id = ?",
            (new_rev_no, ts, issue_id),
        )

    db.log_audit(
        "revision_edited",
        f"{role}:{editor_id}",
        {
            "issue_id": issue_id,
            "from_revision": current_rev_no,
            "to_revision": new_rev_no,
            "operation": operation,
            "before": before_snapshot,
            "after": after_snapshot,
        },
    )

    return {
        "issue_id": issue_id,
        "from_revision_no": current_rev_no,
        "to_revision_no": new_rev_no,
        "operation": operation,
        "before": before_snapshot,
        "after": after_snapshot,
    }


def diff_revisions(db: Database, issue_id: int, rev_a: int, rev_b: int) -> list[dict[str, Any]]:
    """두 판본 사이의 항목별 변경 전후를 반환한다."""
    ba = load_revision_bundle(db, issue_id, rev_a)
    bb = load_revision_bundle(db, issue_id, rev_b)
    map_a = {int(i["item_order"]): i for i in ba["items"]}
    map_b = {int(i["item_order"]): i for i in bb["items"]}
    changes: list[dict[str, Any]] = []

    for order in sorted(set(map_a) | set(map_b)):
        ia = map_a.get(order)
        ib = map_b.get(order)
        if not ia or not ib:
            changes.append({"item_order": order, "change": "added_or_removed"})
            continue
        item_diffs: dict[str, dict[str, Any]] = {}
        for field in ("headline", "branch_check_note", "action_type", "excluded", "is_featured"):
            if ia[field] != ib[field]:
                item_diffs[field] = {"before": ia[field], "after": ib[field]}
        if item_diffs:
            changes.append({"item_order": order, "diffs": item_diffs})
    return changes
