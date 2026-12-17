# -*- coding: utf-8 -*-
"""Cross-day notice reschedule, retraction, conflict, and coverage reconciliation."""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from ..models import (
    DailyDigest,
    NormalizedMessage,
    NoticeAmendment,
    NoticeEvidence,
    SHANGHAI_TZ,
    UsefulEntry,
)
from ..paths import atomic_write_text
from ..state import StateCorruptedError

_CLOCK = r"(?:[01]?\d|2[0-3])\s*(?:[:：][0-5]\d|点(?:半|[0-5]?\d分?)?)"
_CAL_DATE = (
    r"(?:(?<![a-zA-Z0-9./-])(?:\d{4}[-./])?(?:0?[1-9]|1[0-2])[-./](?:[12]\d|3[01]|0?[1-9])(?![\d./])"
    r"|(?<!\d)(?:\d{4}\s*年\s*)?(?:0?[1-9]|1[0-2])\s*月\s*(?:[12]\d|3[01]|0?[1-9])\s*[日号]?)"
)
_WEEKDAY = r"(?:本|下|这)?(?:周|星期)[一二三四五六日天]"
_REL_DAY = r"(?:今[天早晚日]|明[天早晚日]|后天)"
_EXPLICIT_DATE = rf"(?:{_CAL_DATE}|{_WEEKDAY})"
_EXPLICIT_TIME_RE = re.compile(
    rf"{_EXPLICIT_DATE}(?:\s*(?:上午|下午|中午|晚上|早上)?\s*{_CLOCK})?|(?<!\d){_CLOCK}"
)
_RELATIVE_ONLY_RE = re.compile(rf"{_REL_DAY}(?:\s*(?:上午|下午|中午|晚上|早上)?\s*{_CLOCK})?")

_UNCERTAIN_RE = re.compile(
    r"[?？]|可能|大概|好像|听说|是不是|吧(?:\s|$|[。！!？?])|猜|未定|待定|暂定|还没定|吗(?:\s|$|[。！!？?])"
)
_RETRACTION_RE = re.compile(
    r"(?:(?:已|正式|现|全部)?(?:取消|撤回|作废)|不再(?:提交|要求|召开|举行)|不用交|无需提交|取消本次)"
)
_CHANGE_CUE_RE = re.compile(
    r"(?:改(?:期|为|到|在|至)|调(?:整)?(?:为|到|至)|延(?:期|长)(?:为|到|至)|顺延(?:为|到|至)"
    r"|提前(?:半小时|至|到)?|推迟(?:至|到)?|变更(?:为|到|至))"
)
_ANY_AMEND_CUE_RE = re.compile(
    r"改期|改为|改到|调整为|提前|推迟|延期|顺延|变更为|取消|撤回|作废|暂缓|不再|不用交|无需提交"
)

_EVENT_KEY_RE = re.compile(
    r"(?:(?:作业|实验|报告|项目|任务|测验|考试|答辩|课程设计)\s*[甲乙丙丁戊己庚辛壬癸A-Za-z0-9一二三四五六七八九十]+|"
    r"[\u4e00-\u9fff]{2,8}(?:评选|大会))"
)
_GENERIC_EVENT_KEYS = {"作业", "通知", "报告", "实验", "项目", "任务", "考试", "测验", "答辩"}


class TrackedNoticeSnapshot(BaseModel):
    """Non-recursive pre-today baseline enabling idempotent same-day reruns."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["active", "rescheduled", "retracted", "conflict"] = "active"
    effective_deadline: str | None = None
    previous_deadlines: list[str] = Field(default_factory=list)
    latest: NoticeEvidence
    source_message_ids: list[str] = Field(default_factory=list)
    source_msg_seqs: list[int] = Field(default_factory=list)
    last_digest_date: str


class TrackedNotice(BaseModel):
    """Persisted notice state tracked across daily digest editions."""

    model_config = ConfigDict(extra="ignore")

    notice_key: str
    chat_id: str
    chat_name: str
    title: str
    event_key: str = ""
    status: Literal["active", "rescheduled", "retracted", "conflict"] = "active"
    effective_deadline: str | None = None
    previous_deadlines: list[str] = Field(default_factory=list)
    origin: NoticeEvidence
    latest: NoticeEvidence
    source_message_ids: list[str] = Field(default_factory=list)
    source_msg_seqs: list[int] = Field(default_factory=list)
    last_digest_date: str
    prior_day_snapshot: TrackedNoticeSnapshot | None = None


class NoticeLedger(BaseModel):
    """External cross-day notice ledger stored in ``state/notice_ledger.json``."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    last_committed_date: str | None = None
    notices: dict[str, TrackedNotice] = Field(default_factory=dict)


class NoticeLedgerStore:
    """Atomic loader/saver for the external cross-day notice ledger."""

    def __init__(self, ledger_file: Path, retention_days: int = 45) -> None:
        self.ledger_file = ledger_file
        self.retention_days = retention_days

    def load(self) -> NoticeLedger:
        if not self.ledger_file.exists():
            return NoticeLedger()
        try:
            raw_text = self.ledger_file.read_text(encoding="utf-8")
            return NoticeLedger.model_validate_json(raw_text)
        except Exception as exc:
            raise StateCorruptedError(
                f"Corrupted notice ledger at {self.ledger_file}: {exc}"
            ) from exc

    def save(self, ledger: NoticeLedger) -> None:
        anchor_str = ledger.last_committed_date
        if anchor_str and self.retention_days > 0:
            try:
                cutoff = date.fromisoformat(anchor_str) - timedelta(days=self.retention_days)
                cutoff_str = cutoff.isoformat()
                ledger.notices = {
                    k: v
                    for k, v in ledger.notices.items()
                    if v.last_digest_date >= cutoff_str
                }
            except ValueError:
                pass
        payload = json.dumps(ledger.model_dump(mode="json"), ensure_ascii=False, indent=2)
        atomic_write_text(self.ledger_file, payload)


def _norm_space(text: str | None) -> str:
    return re.sub(r"\s+", "", text or "")


def _extract_event_key(text: str) -> str:
    for match in _EVENT_KEY_RE.finditer(text or ""):
        candidate = re.sub(r"\s+", "", match.group(0))
        if candidate and candidate not in _GENERIC_EVENT_KEYS:
            return candidate
    return ""


def _extract_explicit_time(text: str) -> str | None:
    match = _EXPLICIT_TIME_RE.search(text or "")
    return match.group(0).strip() if match else None


def _has_relative_only_time(text: str) -> bool:
    if re.search(_EXPLICIT_DATE, text or ""):
        return False
    return bool(_RELATIVE_ONLY_RE.search(text or ""))


def _evidence_from_messages(
    digest_date: str,
    chat_id: str,
    chat_name: str,
    msgs: Sequence[NormalizedMessage],
    deadline_text: str | None = None,
    fallback_excerpt: str = "",
) -> NoticeEvidence:
    ordered = sorted(msgs, key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))
    msg_ids = [m.message_id for m in ordered if m.message_id]
    msg_seqs = [m.msg_seq for m in ordered if m.msg_seq is not None]
    last = ordered[-1] if ordered else None
    excerpt = "\n".join(m.text.strip() for m in ordered if m.text.strip()) or fallback_excerpt
    return NoticeEvidence(
        digest_date=digest_date,
        chat_id=chat_id,
        chat_name=chat_name,
        message_ids=msg_ids,
        msg_seqs=msg_seqs,
        sender=(last.sender_name or "") if last else "",
        timestamp=last.timestamp.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M") if last else "",
        excerpt=excerpt[:400],
        deadline_text=deadline_text,
    )


def _match_basis(
    msg: NormalizedMessage,
    notice: TrackedNotice,
) -> Literal["reply_id", "reply_seq", "reply_preview", "event_id"] | None:
    if msg.chat_id != notice.chat_id or msg.is_bot_or_spam:
        return None
    preview = msg.reply_preview.strip()
    if "撤回" in preview:
        preview = ""

    if msg.reply_to_id and msg.reply_to_id in notice.source_message_ids and "撤回" not in msg.reply_preview:
        return "reply_id"

    if (
        msg.reply_to_seq is not None
        and msg.reply_to_seq in notice.source_msg_seqs
        and "撤回" not in msg.reply_preview
    ):
        known_senders = {s for s in (notice.origin.sender, notice.latest.sender) if s}
        if msg.reply_sender and known_senders and msg.reply_sender not in known_senders:
            return None
        return "reply_seq"

    if len(preview) >= 6 and (
        preview in notice.origin.excerpt or preview in notice.latest.excerpt
    ):
        return "reply_preview"

    if _ANY_AMEND_CUE_RE.search(msg.text or "") and notice.event_key:
        msg_event_key = _extract_event_key(msg.text or "")
        if msg_event_key and msg_event_key == notice.event_key:
            return "event_id"

    return None


def _snapshot_of(notice: TrackedNotice) -> TrackedNoticeSnapshot:
    return TrackedNoticeSnapshot(
        status=notice.status,
        effective_deadline=notice.effective_deadline,
        previous_deadlines=list(notice.previous_deadlines),
        latest=notice.latest.model_copy(deep=True),
        source_message_ids=list(notice.source_message_ids),
        source_msg_seqs=list(notice.source_msg_seqs),
        last_digest_date=notice.last_digest_date,
    )


def _restore_from_snapshot(notice: TrackedNotice) -> TrackedNotice:
    snap = notice.prior_day_snapshot
    if snap is None:
        return notice
    return notice.model_copy(
        update={
            "status": snap.status,
            "effective_deadline": snap.effective_deadline,
            "previous_deadlines": list(snap.previous_deadlines),
            "latest": snap.latest.model_copy(deep=True),
            "source_message_ids": list(snap.source_message_ids),
            "source_msg_seqs": list(snap.source_msg_seqs),
            "last_digest_date": snap.last_digest_date,
        }
    )


def _find_linked_entry_id(
    useful_entries: Sequence[UsefulEntry],
    chat_id: str,
    update_msg_ids: set[str],
) -> str | None:
    if not update_msg_ids:
        return None
    for entry in useful_entries:
        if entry.chat_id == chat_id and (set(entry.source_message_ids) & update_msg_ids):
            return entry.entry_id
    return None


def reconcile_cross_day_notices(
    *,
    digest: DailyDigest,
    messages_by_group: Mapping[str, Sequence[NormalizedMessage]],
    group_errors: Mapping[str, str],
    ledger: NoticeLedger,
) -> tuple[list[NoticeAmendment], NoticeLedger]:
    """Reconcile today's messages against prior-day tracked notices deterministically."""
    next_ledger = ledger.model_copy(deep=True)
    digest_date = digest.digest_date

    # Reset same-day baseline for idempotent reruns; drop notices originally from >= today.
    cleaned_notices: dict[str, TrackedNotice] = {}
    for key, notice in next_ledger.notices.items():
        if notice.origin.digest_date >= digest_date:
            continue
        if notice.last_digest_date == digest_date and notice.prior_day_snapshot is not None:
            cleaned_notices[key] = _restore_from_snapshot(notice)
        else:
            cleaned_notices[key] = notice.model_copy(
                update={"prior_day_snapshot": _snapshot_of(notice)}
            )
    next_ledger.notices = cleaned_notices

    amendments: list[NoticeAmendment] = []
    consumed_update_msg_ids: set[tuple[str, str]] = set()

    for key, notice in list(next_ledger.notices.items()):
        if notice.status not in {"active", "rescheduled", "conflict"}:
            continue

        if notice.chat_id in group_errors:
            amendments.append(
                NoticeAmendment(
                    amendment_id=f"amend-{digest_date}-{len(amendments) + 1}",
                    notice_key=notice.notice_key,
                    chat_id=notice.chat_id,
                    chat_name=notice.chat_name,
                    title=notice.title,
                    status="coverage_incomplete",
                    previous_deadline=notice.effective_deadline,
                    effective_deadline=notice.effective_deadline,
                    summary=(
                        f"「{notice.chat_name}」今日抓取不完整，无法确认「{notice.title}」"
                        f"是否有改期或撤回，暂保留原时间（{notice.effective_deadline or '见原通知'}），请回 QQ 核对。"
                    ),
                    origin_evidence=notice.latest,
                    update_evidence=None,
                    linked_entry_id=None,
                    match_basis="group_error",
                )
            )
            continue

        candidates = sorted(
            messages_by_group.get(notice.chat_id, ()),
            key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id),
        )
        matched: list[tuple[NormalizedMessage, Literal["reply_id", "reply_seq", "reply_preview", "event_id"]]] = []
        for msg in candidates:
            basis = _match_basis(msg, notice)
            if basis is not None:
                matched.append((msg, basis))

        if not matched:
            continue

        retractions: list[tuple[NormalizedMessage, Literal["reply_id", "reply_seq", "reply_preview", "event_id"]]] = []
        reschedules: list[tuple[NormalizedMessage, Literal["reply_id", "reply_seq", "reply_preview", "event_id"], str]] = []
        conflicts: list[tuple[NormalizedMessage, Literal["reply_id", "reply_seq", "reply_preview", "event_id"], str]] = []

        for msg, basis in matched:
            text = (msg.text or "").strip()
            uncertain = bool(_UNCERTAIN_RE.search(text))
            has_retract = bool(_RETRACTION_RE.search(text))
            has_change = bool(_CHANGE_CUE_RE.search(text))

            if has_retract and not uncertain:
                retractions.append((msg, basis))
                continue

            if has_change:
                if uncertain:
                    conflicts.append((msg, basis, "存在未确认的改期猜测"))
                    continue
                if _has_relative_only_time(text):
                    conflicts.append((msg, basis, "含相对日期“明天/后天”且未给出明确日期"))
                    continue
                new_time = _extract_explicit_time(text)
                if new_time and _norm_space(new_time) != _norm_space(notice.effective_deadline):
                    reschedules.append((msg, basis, new_time))
                    continue

            if uncertain and _EXPLICIT_TIME_RE.search(text):
                conflicts.append((msg, basis, "含未确认的截止时间猜测"))

        if not retractions and not reschedules and not conflicts:
            continue

        matched_ids = {m.message_id for m, _ in matched if m.message_id}
        for mid in matched_ids:
            consumed_update_msg_ids.add((notice.chat_id, mid))
        linked_entry_id = _find_linked_entry_id(digest.useful_entries, notice.chat_id, matched_ids)

        last_retract = retractions[-1] if retractions else None
        last_reschedule = reschedules[-1] if reschedules else None

        # Decide final cross-day status deterministically.
        if last_retract and (
            last_reschedule is None or last_retract[0].timestamp >= last_reschedule[0].timestamp
        ):
            msg, basis = last_retract
            prev_dl = notice.effective_deadline
            upd_ev = _evidence_from_messages(digest_date, notice.chat_id, notice.chat_name, [msg], None)
            amendments.append(
                NoticeAmendment(
                    amendment_id=f"amend-{digest_date}-{len(amendments) + 1}",
                    notice_key=notice.notice_key,
                    chat_id=notice.chat_id,
                    chat_name=notice.chat_name,
                    title=notice.title,
                    status="retracted",
                    previous_deadline=prev_dl,
                    effective_deadline=None,
                    summary=f"「{notice.title}」已明确撤回/取消（原 {prev_dl or '原安排'} 作废）。",
                    origin_evidence=notice.latest,
                    update_evidence=upd_ev,
                    linked_entry_id=linked_entry_id,
                    match_basis=basis,
                )
            )
            if prev_dl and prev_dl not in notice.previous_deadlines:
                notice.previous_deadlines.append(prev_dl)
            notice.status = "retracted"
            notice.effective_deadline = None
            notice.latest = upd_ev
        else:
            distinct_times = {_norm_space(t): t for _, _, t in reschedules}
            # Allow a later confirmed reschedule that explicitly replies to an earlier same-day reschedule.
            superseded_same_day = False
            if len(distinct_times) > 1 and last_reschedule is not None:
                earlier_ids = {m.message_id for m, _, _ in reschedules[:-1]}
                if last_reschedule[0].reply_to_id in earlier_ids:
                    superseded_same_day = True

            if len(distinct_times) == 1 or superseded_same_day:
                msg, basis, new_time = last_reschedule  # type: ignore[misc]
                prev_dl = notice.effective_deadline
                upd_ev = _evidence_from_messages(digest_date, notice.chat_id, notice.chat_name, [msg], new_time)
                amendments.append(
                    NoticeAmendment(
                        amendment_id=f"amend-{digest_date}-{len(amendments) + 1}",
                        notice_key=notice.notice_key,
                        chat_id=notice.chat_id,
                        chat_name=notice.chat_name,
                        title=notice.title,
                        status="confirmed_reschedule",
                        previous_deadline=prev_dl,
                        effective_deadline=new_time,
                        summary=(
                            f"「{notice.title}」已明确改期为 {new_time}"
                            + (f"（原 {prev_dl} 已替代）" if prev_dl else "")
                            + "。"
                        ),
                        origin_evidence=notice.latest,
                        update_evidence=upd_ev,
                        linked_entry_id=linked_entry_id,
                        match_basis=basis,
                    )
                )
                if prev_dl and prev_dl not in notice.previous_deadlines:
                    notice.previous_deadlines.append(prev_dl)
                notice.status = "rescheduled"
                notice.effective_deadline = new_time
                notice.latest = upd_ev
            else:
                conflict_msg, basis, reason = (
                    (conflicts[-1][0], conflicts[-1][1], conflicts[-1][2])
                    if conflicts
                    else (reschedules[-1][0], reschedules[-1][1], "存在多个互相冲突的新时间")
                )
                prev_dl = notice.effective_deadline
                upd_ev = _evidence_from_messages(
                    digest_date, notice.chat_id, notice.chat_name, [conflict_msg], None
                )
                amendments.append(
                    NoticeAmendment(
                        amendment_id=f"amend-{digest_date}-{len(amendments) + 1}",
                        notice_key=notice.notice_key,
                        chat_id=notice.chat_id,
                        chat_name=notice.chat_name,
                        title=notice.title,
                        status="conflict",
                        previous_deadline=prev_dl,
                        effective_deadline=prev_dl,
                        summary=(
                            f"「{notice.title}」出现待确认变更（{reason}），暂保留原有效时间"
                            f"（{prev_dl or '见原通知'}），请核对原话。"
                        ),
                        origin_evidence=notice.latest,
                        update_evidence=upd_ev,
                        linked_entry_id=linked_entry_id,
                        match_basis=basis,
                    )
                )
                notice.status = "conflict"
                notice.latest = upd_ev

        notice.last_digest_date = digest_date
        for mid in matched_ids:
            if mid not in notice.source_message_ids:
                notice.source_message_ids.append(mid)
        for msg, _ in matched:
            if msg.msg_seq is not None and msg.msg_seq not in notice.source_msg_seqs:
                notice.source_msg_seqs.append(msg.msg_seq)
        next_ledger.notices[key] = notice

    # Register today's new trackable notices (skipping entries purely consumed as updates).
    for entry in digest.useful_entries:
        if not (entry.is_notice or entry.deadline_text):
            continue
        if not entry.source_message_ids:
            continue
        entry_pairs = {(entry.chat_id, mid) for mid in entry.source_message_ids}
        if entry_pairs and entry_pairs.issubset(consumed_update_msg_ids):
            continue

        group_msgs = {
            m.message_id: m for m in messages_by_group.get(entry.chat_id, ()) if m.message_id
        }
        src_msgs = [group_msgs[mid] for mid in entry.source_message_ids if mid in group_msgs]
        if not src_msgs:
            continue

        effective_dl = entry.deadline_text
        if not effective_dl:
            joined = " ".join(m.text for m in src_msgs)
            if not _has_relative_only_time(joined):
                effective_dl = _extract_explicit_time(joined)

        event_key = _extract_event_key(f"{entry.title} " + " ".join(m.text for m in src_msgs))
        if not effective_dl and not (entry.is_notice and event_key):
            continue

        notice_key = f"{entry.chat_id}:{sorted(entry.source_message_ids)[0]}"
        evidence = _evidence_from_messages(
            digest_date,
            entry.chat_id,
            entry.chat_name,
            src_msgs,
            deadline_text=effective_dl,
            fallback_excerpt=entry.summary,
        )
        next_ledger.notices[notice_key] = TrackedNotice(
            notice_key=notice_key,
            chat_id=entry.chat_id,
            chat_name=entry.chat_name,
            title=entry.title,
            event_key=event_key,
            status="active",
            effective_deadline=effective_dl,
            previous_deadlines=[],
            origin=evidence,
            latest=evidence,
            source_message_ids=list(evidence.message_ids),
            source_msg_seqs=list(evidence.msg_seqs),
            last_digest_date=digest_date,
            prior_day_snapshot=None,
        )

    next_ledger.last_committed_date = digest_date
    return amendments, next_ledger
