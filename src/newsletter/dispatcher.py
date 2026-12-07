"""원자적 승인, 채널별 발송 예약·실행, 응답 유실 복구 및 정정 발행 모듈.

- SQLite 단일 트랜잭션에서 승인(approvals)과 발송 예약(deliveries)을 함께 기록한다.
- UNIQUE(issue_id, revision_no, channel, destination) 제약으로 중복 게시 0건을 보장한다.
- 텔레그램 속도 제한(429) 시 안내된 대기 시간 후 재시도한다.
- 전송 요청 후 연결 끊김/타임아웃으로 성공 여부가 불명확하면 'needs_verification'(확인 필요)으로 기록한다.
- 이미 성공한 채널은 재발송하지 않고 실패 채널만 재개한다.
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .config import AppConfig, now_kst_iso
from .db import Database
from .renderer import (
    compute_bundle_hash,
    export_revision_outputs,
    load_revision_bundle,
    render_kakao_copy_text,
    render_telegram_message,
)
from .review_bot import ReviewPermissionError, StaleRevisionError, verify_editor_access


class DeliveryTransportError(RuntimeError):
    """네트워크 오류 구분용 예외."""

    def __init__(self, message: str, *, uncertain_outcome: bool = False, retry_after: int = 0):
        super().__init__(message)
        self.uncertain_outcome = uncertain_outcome
        self.retry_after = retry_after


def default_telegram_send(
    cfg: AppConfig,
    destination: str,
    text: str,
) -> dict[str, Any]:
    """텔레그램 Bot API sendMessage 호출 (dry_run 시 모의 메시지 ID 반환)."""
    if cfg.tg_dry_run or not cfg.tg_bot_token:
        return {
            "ok": True,
            "dry_run": True,
            "message_id": f"dryrun-{int(time.time() * 1000)}",
        }

    endpoint = f"https://api.telegram.org/bot{cfg.tg_bot_token}/sendMessage"
    # 텔레그램 4096자 제한 대응: 줄 단위로 안전하게 분할 전송
    chunks: list[str] = []
    buf = ""
    for line in (text or "").splitlines(keepends=True):
        if len(buf) + len(line) > 3900 and buf:
            chunks.append(buf.strip())
            buf = line
        else:
            buf += line
    if buf.strip():
        chunks.append(buf.strip())
    if not chunks:
        chunks = ["(내용 없음)"]

    last_msg_id = ""
    try:
        for chunk in chunks:
            payload = json.dumps(
                {
                    "chat_id": destination,
                    "text": chunk,
                    "disable_web_page_preview": False,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                endpoint,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if not data.get("ok"):
                    raise DeliveryTransportError(f"Telegram API 오류: {data}")
                last_msg_id = str(data["result"]["message_id"])
        return {
            "ok": True,
            "dry_run": False,
            "message_id": last_msg_id,
            "chunks_sent": len(chunks),
        }
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 429:
            retry_after = 1
            try:
                parsed = json.loads(body)
                retry_after = int(parsed.get("parameters", {}).get("retry_after", 1))
            except Exception:
                retry_after = 1
            raise DeliveryTransportError(f"속도 제한(429): {body}", retry_after=retry_after) from exc
        raise DeliveryTransportError(f"HTTP {exc.code}: {body}") from exc
    except (TimeoutError, ConnectionError, urllib.error.URLError) as exc:
        # 요청 송신 직후 응답 유실 가능성이 있으므로 '확인 필요'로 분류
        raise DeliveryTransportError(
            f"전송 후 응답 유실/연결 끊김(채널 직접 확인 필요): {exc}",
            uncertain_outcome=True,
        ) from exc


def approve_and_reserve_deliveries(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    expected_revision_no: int,
    editor_id: int,
    telegram_destination: str,
    chat_type: str = "private",
    kakao_destination: str = "kakao_manual_group",
) -> dict[str, Any]:
    """최신 판본을 원자적으로 승인하고 채널별 발송 예약을 생성한다."""
    role = verify_editor_access(cfg, editor_id, chat_type=chat_type)
    if telegram_destination not in cfg.tg_allowed_channel_ids:
        raise ReviewPermissionError(f"허용되지 않은 목적 채널입니다: {telegram_destination}")

    bundle = load_revision_bundle(db, issue_id, expected_revision_no)
    content_hash = compute_bundle_hash(bundle)
    ts = now_kst_iso()

    try:
        with db.transaction() as conn:
            issue = conn.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
            if not issue:
                raise ValueError(f"존재하지 않는 호입니다: {issue_id}")
            if int(issue["current_revision_no"]) != expected_revision_no:
                raise StaleRevisionError(
                    f"만료된 판본(제{expected_revision_no}판)입니다. 최신 판(제{issue['current_revision_no']}판)을 확인하세요."
                )

            rev = conn.execute(
                "SELECT * FROM issue_revisions WHERE issue_id = ? AND revision_no = ?",
                (issue_id, expected_revision_no),
            ).fetchone()
            if rev["status"] == "approved":
                return {
                    "already_approved": True,
                    "issue_id": issue_id,
                    "revision_no": expected_revision_no,
                }
            if rev["status"] == "superseded":
                raise StaleRevisionError(f"이미 대체된 판본(제{expected_revision_no}판)입니다.")

            # approvals UNIQUE(issue_id, revision_no)로 동시 이중 승인 차단
            conn.execute(
                """
                INSERT INTO approvals (
                    issue_id, revision_no, editor_id, editor_role,
                    target_channel, target_destination, content_hash, approved_at
                ) VALUES (?, ?, ?, ?, 'telegram', ?, ?, ?)
                """,
                (issue_id, expected_revision_no, editor_id, role, telegram_destination, content_hash, ts),
            )
            conn.execute(
                "UPDATE issue_revisions SET status = 'approved' WHERE revision_id = ?",
                (rev["revision_id"],),
            )
            conn.execute(
                "UPDATE issues SET status = 'approved', approved_revision_no = ?, updated_at = ? WHERE issue_id = ?",
                (expected_revision_no, ts, issue_id),
            )

            # 채널별 발송 예약 (UNIQUE(issue_id, revision_no, channel, destination))
            reservations = [
                ("web_local", "local_preview", "reserved"),
                ("telegram", telegram_destination, "reserved"),
                ("kakao_copy", kakao_destination, "manual_pending"),
            ]
            for ch, dest, st in reservations:
                conn.execute(
                    """
                    INSERT INTO deliveries (
                        issue_id, revision_no, channel, destination, status,
                        attempt_count, payload_hash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (issue_id, expected_revision_no, ch, dest, st, content_hash, ts, ts),
                )
    except sqlite3.IntegrityError:
        return {
            "already_approved": True,
            "issue_id": issue_id,
            "revision_no": expected_revision_no,
        }

    db.log_audit(
        "revision_approved",
        f"{role}:{editor_id}",
        {
            "issue_id": issue_id,
            "revision_no": expected_revision_no,
            "destination": telegram_destination,
            "content_hash": content_hash,
        },
    )
    return {
        "already_approved": False,
        "issue_id": issue_id,
        "revision_no": expected_revision_no,
        "content_hash": content_hash,
    }


def dispatch_reserved_deliveries(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    revision_no: int,
    telegram_sender: Callable[[AppConfig, str, str], dict[str, Any]] = default_telegram_send,
    max_retries: int = 2,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """승인된 판본의 미완료 예약만 발송한다(이미 sent 또는 needs_verification인 채널은 건너뜀)."""
    bundle = load_revision_bundle(db, issue_id, revision_no)
    if bundle["revision"]["status"] != "approved":
        raise ReviewPermissionError("승인되지 않은 판본은 발송할 수 없습니다.")

    conn = db.connect()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM deliveries WHERE issue_id = ? AND revision_no = ? ORDER BY delivery_id ASC",
                (issue_id, revision_no),
            ).fetchall()
        ]
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    tg_text = render_telegram_message(bundle, cfg, is_draft=False)
    kakao_text = render_kakao_copy_text(bundle, cfg)
    exported_paths: dict[str, str] = {}

    for row in rows:
        ch = row["channel"]
        st = row["status"]
        if st in {"sent", "needs_verification", "manual_confirmed"}:
            results.append(
                {
                    "channel": ch,
                    "destination": row["destination"],
                    "status": st,
                    "skipped": True,
                    "external_message_id": row["external_message_id"],
                }
            )
            continue

        ts = now_kst_iso()
        if ch == "web_local":
            paths = export_revision_outputs(db, cfg, issue_id, revision_no)
            exported_paths = {k: str(v) for k, v in paths.items()}
            with db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'sent', external_message_id = ?, attempt_count = attempt_count + 1,
                        last_error = NULL, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (str(paths["html"]), ts, row["delivery_id"]),
                )
            results.append({"channel": ch, "status": "sent", "path": str(paths["html"])})
            continue

        if ch == "kakao_copy":
            # 카카오 MVP는 전달문 복사 -> 담당자 수동 공유 -> 전달 확인
            results.append(
                {
                    "channel": ch,
                    "destination": row["destination"],
                    "status": "manual_pending",
                    "copy_text_length": len(kakao_text),
                }
            )
            continue

        if ch == "telegram":
            attempts = 0
            final_status = "failed"
            msg_id: str | None = None
            last_err: str | None = None

            while attempts <= max_retries:
                attempts += 1
                try:
                    if telegram_sender is default_telegram_send and not cfg.tg_dry_run and cfg.tg_bot_token:
                        cards_res = send_telegram_photo_cards(cfg, bundle, row["destination"])
                        resp = {"ok": True, "message_id": cards_res.get("header_message_id", "")}
                    else:
                        resp = telegram_sender(cfg, row["destination"], tg_text)
                    final_status = "sent"
                    msg_id = str(resp.get("message_id", ""))
                    last_err = None
                    break
                except DeliveryTransportError as exc:
                    last_err = str(exc)
                    if exc.uncertain_outcome:
                        final_status = "needs_verification"
                        break
                    if exc.retry_after > 0 and attempts <= max_retries:
                        sleep_fn(min(exc.retry_after, 5))
                        continue
                    final_status = "failed"
                    break
                except Exception as exc:
                    last_err = str(exc)
                    final_status = "failed"
                    break

            with db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE deliveries
                    SET status = ?, external_message_id = ?, attempt_count = attempt_count + ?,
                        last_error = ?, updated_at = ?
                    WHERE delivery_id = ?
                    """,
                    (final_status, msg_id, attempts, last_err, now_kst_iso(), row["delivery_id"]),
                )
            results.append(
                {
                    "channel": ch,
                    "destination": row["destination"],
                    "status": final_status,
                    "external_message_id": msg_id,
                    "error": last_err,
                    "attempts": attempts,
                }
            )

    # 텔레그램 발송이 성공했으면 호 상태를 published로 갱신
    tg_sent = any(r["channel"] == "telegram" and r["status"] == "sent" for r in results)
    if tg_sent:
        with db.transaction() as conn:
            conn.execute(
                "UPDATE issues SET status = 'published', updated_at = ? WHERE issue_id = ?",
                (now_kst_iso(), issue_id),
            )

    return {
        "issue_id": issue_id,
        "revision_no": revision_no,
        "deliveries": results,
        "exported_paths": exported_paths,
    }


def confirm_kakao_manual_delivery(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    revision_no: int,
    editor_id: int,
    destination: str = "kakao_manual_group",
) -> dict[str, Any]:
    """담당자가 카카오톡 단체방에 수동 전달한 사실을 개별 기록한다."""
    role = verify_editor_access(cfg, editor_id, chat_type="private")
    ts = now_kst_iso()
    with db.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE deliveries
            SET status = 'manual_confirmed', external_message_id = ?, updated_at = ?
            WHERE issue_id = ? AND revision_no = ? AND channel = 'kakao_copy' AND destination = ?
            """,
            (f"confirmed_by:{role}:{editor_id}", ts, issue_id, revision_no, destination),
        )
        if cur.rowcount == 0:
            raise ValueError("확인할 카카오톡 수동 전달 예약을 찾지 못했습니다.")
    return {"issue_id": issue_id, "revision_no": revision_no, "channel": "kakao_copy", "status": "manual_confirmed"}


def create_correction_revision(
    db: Database,
    cfg: AppConfig,
    issue_id: int,
    editor_id: int,
    reason: str,
    item_order: int,
    corrected_headline: str | None = None,
    corrected_facts: str | None = None,
    corrected_check_note: str | None = None,
    affected_channels: list[str] | None = None,
) -> dict[str, Any]:
    """발행 후 오류 발견 시 정정 사유·영향 채널을 기록하고 정정판(새 판본)을 생성한다."""
    role = verify_editor_access(cfg, editor_id, chat_type="private")
    ts = now_kst_iso()
    channels = affected_channels or ["telegram", "kakao_copy", "web_local"]

    with db.transaction() as conn:
        issue = conn.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
        if not issue:
            raise ValueError(f"존재하지 않는 호입니다: {issue_id}")
        from_rev_no = int(issue["current_revision_no"])
        old_rev = conn.execute(
            "SELECT * FROM issue_revisions WHERE issue_id = ? AND revision_no = ?",
            (issue_id, from_rev_no),
        ).fetchone()
        old_items = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM revision_items WHERE revision_id = ? ORDER BY item_order ASC",
                (old_rev["revision_id"],),
            ).fetchall()
        ]
        to_rev_no = from_rev_no + 1

        cur_rev = conn.execute(
            """
            INSERT INTO issue_revisions (
                issue_id, revision_no, parent_revision_no, status, created_by, change_summary, created_at
            ) VALUES (?, ?, ?, 'active_review', ?, ?, ?)
            """,
            (issue_id, to_rev_no, from_rev_no, f"{role}:{editor_id}", f"정정판: {reason}", ts),
        )
        new_rev_id = int(cur_rev.lastrowid)

        for it in old_items:
            row = dict(it)
            if int(row["item_order"]) == int(item_order):
                if corrected_headline:
                    row["headline"] = corrected_headline.strip()
                if corrected_facts:
                    row["confirmed_facts"] = corrected_facts.strip()
                if corrected_check_note:
                    row["branch_check_note"] = corrected_check_note.strip()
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
            """
            INSERT INTO corrections (
                issue_id, from_revision_no, to_revision_no, reason,
                affected_channels_json, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (issue_id, from_rev_no, to_rev_no, reason, json.dumps(channels, ensure_ascii=False), f"{role}:{editor_id}", ts),
        )
        conn.execute(
            "UPDATE issues SET current_revision_no = ?, status = 'review', updated_at = ? WHERE issue_id = ?",
            (to_rev_no, ts, issue_id),
        )

    db.log_audit(
        "correction_created",
        f"{role}:{editor_id}",
        {
            "issue_id": issue_id,
            "from_revision_no": from_rev_no,
            "to_revision_no": to_rev_no,
            "reason": reason,
            "affected_channels": channels,
        },
    )
    return {
        "issue_id": issue_id,
        "from_revision_no": from_rev_no,
        "to_revision_no": to_rev_no,
        "reason": reason,
        "affected_channels": channels,
    }


def _tg_api_post(token: str, method: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    endpoint = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_telegram_photo_cards(
    cfg: AppConfig,
    bundle: dict[str, Any],
    target_chat: str,
) -> dict[str, Any]:
    """텔레그램에서 기사별 대표사진 + 요약 + 지부 확인사항 + [원문 보기 ↗] 인라인 버튼 카드로 발송한다."""
    import html as html_lib
    from .renderer import _load_stock_pool, _match_stock_image

    esc = html_lib.escape
    issue = bundle["issue"]
    rev = bundle["revision"]
    active = bundle["active_items"]

    # 1) 상단 호수 헤더 메시지 (+ 웹 소식지 URL이 설정된 경우 전체 보기 버튼 포함)
    header_text = (
        f"📰 <b>국공립대본부 노동 이슈</b>\n"
        f"{esc(cfg.org_name)} · {esc(issue['issue_date'])} ({esc(issue['issue_number'])} 제{rev['revision_no']}판)\n"
        f"총 <b>{len(active)}건</b>의 주요 노동·정책 현안을 카드 형식으로 전해드립니다."
    )
    header_payload: dict[str, Any] = {
        "chat_id": target_chat,
        "text": header_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if cfg.web_base_url:
        web_url = f"{cfg.web_base_url.rstrip('/')}/"
        header_payload["reply_markup"] = {
            "inline_keyboard": [[{"text": "🌐 웹 소식지(Perplexity 스타일) 전체 보기", "url": web_url}]]
        }
    header_res = _tg_api_post(cfg.tg_bot_token, "sendMessage", header_payload)

    # 2) 기사별 대표사진 + 요약 + 원문 보기 인라인 버튼 카드 발송
    stock_data = _load_stock_pool(cfg)
    used_keys: set[str] = set()
    sent_cards: list[dict[str, Any]] = []

    # 구독 링크 자동 구성 (.env에 @채널명이 있으면 해당 채널 링크 사용)
    sub_channels = [
        c.lstrip("@")
        for c in sorted(cfg.tg_allowed_channel_ids)
        if c.startswith("@") and not c.lower().endswith("_bot")
    ]
    channel_handle = sub_channels[0] if sub_channels else "kuwunh_news"
    subscribe_url = "https://" + "t.me/" + channel_handle
    subscribe_line = f'\n\n📢 <a href="{subscribe_url}">국공립대본부 노동 이슈 구독하기</a>'

    for idx, it in enumerate(active, start=1):
        img_info = _match_stock_image(it, stock_data, used_keys)
        action_label = "본부 요청" if it["action_type"] == "hq_request" else "지부 확인사항(편집 제안)"
        body_caption = (
            f"<b>{idx}. [{esc(it['category_tag'])} · {esc(it['target_label'])}]</b>\n"
            f"<b>{esc(it['headline'])}</b>\n\n"
            f"{esc(it['confirmed_facts'])}\n\n"
            f"✦ <b>{action_label}</b>\n"
            f"{esc(it['branch_check_note'])}\n\n"
            f"<i>{esc(it['speaker_attribution'])} · {esc(it['evidence_dates'])}</i>"
        )
        # 텔레그램 sendPhoto caption 상한 1024자 준수 (구독 푸터 길이 확보)
        max_body = 1000 - len(subscribe_line)
        if len(body_caption) > max_body:
            body_caption = body_caption[: max_body - 1].rstrip() + "…"
        caption = body_caption + subscribe_line

        url = (it.get("evidence_url") or "").strip()
        reply_markup = (
            {"inline_keyboard": [[{"text": "원문 보기 ↗", "url": url}]]}
            if url.startswith("http")
            else None
        )

        card_msg_id = ""
        sent_as = "photo"
        if img_info.get("url"):
            photo_payload: dict[str, Any] = {
                "chat_id": target_chat,
                "photo": img_info["url"],
                "caption": caption,
                "parse_mode": "HTML",
            }
            if reply_markup:
                photo_payload["reply_markup"] = reply_markup
            try:
                res = _tg_api_post(cfg.tg_bot_token, "sendPhoto", photo_payload)
                card_msg_id = str((res.get("result") or {}).get("message_id", ""))
            except Exception:
                sent_as = "text_fallback"

        if not card_msg_id:
            sent_as = "text_fallback"
            msg_payload: dict[str, Any] = {
                "chat_id": target_chat,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            }
            if reply_markup:
                msg_payload["reply_markup"] = reply_markup
            res = _tg_api_post(cfg.tg_bot_token, "sendMessage", msg_payload)
            card_msg_id = str((res.get("result") or {}).get("message_id", ""))

        sent_cards.append({"order": idx, "mode": sent_as, "message_id": card_msg_id})
        time.sleep(0.35)

    return {
        "header_message_id": str((header_res.get("result") or {}).get("message_id", "")),
        "cards_sent": len(sent_cards),
        "cards": sent_cards,
    }


def send_latest_preview_to_telegram(
    db: Database,
    cfg: AppConfig,
    chat_id: str | None = None,
) -> dict[str, Any]:
    """최신 호·판본을 텔레그램 포토 카드(대표사진+요약+원문 버튼)와 HTML 소식지 파일로 즉시 발송한다."""
    import uuid

    if not cfg.tg_bot_token:
        raise DeliveryTransportError("NEWSLETTER_TG_BOT_TOKEN이 설정되지 않았습니다.")

    target_chat = (chat_id or "").strip()
    if not target_chat:
        # .env에 설정된 공식 텔레그램 채널(@kuwunh_news 등)이 있으면 최우선 사용
        channels = [c for c in sorted(cfg.tg_allowed_channel_ids) if c and not c.lower().endswith("_bot")]
        if channels:
            target_chat = channels[0]
    if not target_chat:
        upd_url = f"https://api.telegram.org/bot{cfg.tg_bot_token}/getUpdates"
        with urllib.request.urlopen(upd_url, timeout=15) as resp:
            upd = json.loads(resp.read().decode("utf-8"))
        for u in reversed(upd.get("result", [])):
            msg = u.get("message") or u.get("edited_message") or u.get("channel_post")
            if msg and "chat" in msg:
                target_chat = str(msg["chat"]["id"])
                break
        if not target_chat:
            raise DeliveryTransportError("텔레그램 봇과 대화를 시작한 사용자/채널 chat_id를 찾지 못했습니다.")

    conn = db.connect()
    try:
        issue = conn.execute("SELECT * FROM issues ORDER BY issue_id DESC LIMIT 1").fetchone()
        if not issue:
            raise ValueError("발송할 생성된 소식지 호가 없습니다.")
        issue_id = int(issue["issue_id"])
        rev_no = int(issue["current_revision_no"])
        issue_number = str(issue["issue_number"])
    finally:
        conn.close()

    bundle = load_revision_bundle(db, issue_id, rev_no)
    paths = export_revision_outputs(db, cfg, issue_id, rev_no)
    cards_res = send_telegram_photo_cards(cfg, bundle, target_chat)

    # 포토 피드 웹 소식지(HTML) 파일도 함께 첨부 발송
    boundary = "----NewsletterBoundary" + uuid.uuid4().hex
    html_bytes = paths["html"].read_bytes()
    doc_filename = f"국공립대본부_노동이슈_{issue_number}.html"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{target_chat}\r\n'.encode("utf-8"),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n'
            f"국공립대본부 노동 이슈 ({issue_number} 제{rev_no}판) · 포토 피드 웹 소식지(HTML)\r\n"
        ).encode("utf-8"),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
            f'filename="{doc_filename}"\r\nContent-Type: text/html\r\n\r\n'
        ).encode("utf-8")
        + html_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{cfg.tg_bot_token}/sendDocument",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        doc_res = json.loads(resp.read().decode("utf-8"))

    return {
        "ok": True,
        "issue_number": issue_number,
        "revision_no": rev_no,
        "chat_id": target_chat,
        "cards_sent": cards_res["cards_sent"],
        "cards": cards_res["cards"],
        "document_sent": bool(doc_res.get("ok")),
        "document_message_id": str((doc_res.get("result") or {}).get("message_id", "")),
    }
