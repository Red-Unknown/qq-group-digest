# -*- coding: utf-8 -*-
"""Shared view-model preparation, safe URL/media resolution, and labels for renderers."""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse

from ..feedback import DEFAULT_CURATION, DEFAULT_SHORTCUTS, entry_key
from ..models import (
    DailyDigest,
    ForwardLine,
    FunCategory,
    GroupProfile,
    MediaStatus,
    QuoteTurn,
    ResolvedMedia,
    SHANGHAI_TZ,
    UsefulCategory,
    UsefulImportance,
)
from ..paths import DigestPaths

USEFUL_CATEGORY_LABELS: dict[UsefulCategory, str] = {
    UsefulCategory.NOTICE_DDL: "通知与DDL",
    UsefulCategory.COURSE_RESOURCE: "课程与资料",
    UsefulCategory.TECH_TOOL: "技术与工具",
    UsefulCategory.LIFE_INFO: "生活与信息",
    UsefulCategory.QA_DISCUSSION: "问答讨论",
}

IMPORTANCE_LABELS: dict[UsefulImportance, str] = {
    UsefulImportance.URGENT: "必看",
    UsefulImportance.IMPORTANT: "重要",
    UsefulImportance.REFERENCE: "参考",
}

FUN_CATEGORY_LABELS: dict[FunCategory, str] = {
    FunCategory.BANTER: "接梗名场面",
    FunCategory.MEME_COMBO: "图文神配合",
    FunCategory.QUOTABLE: "群友金句",
    FunCategory.STORY: "日常趣闻",
    FunCategory.PICTURE: "一图一乐",
    FunCategory.FORWARD: "聊天记录分享",
}

PROFILE_LABELS: dict[GroupProfile, str] = {
    GroupProfile.STUDY_NOTICE: "课程/通知",
    GroupProfile.TECH_CURATED: "技术/工具",
    GroupProfile.FUN_SOCIAL: "日常/趣闻",
    GroupProfile.SKIP: "已跳过",
}

STATUS_LABELS: dict[str, str] = {
    "digested": "已提炼",
    "filtered_noise": "已降噪",
    "quiet": "静默",
    "skipped": "已跳过",
    "error": "异常",
}

AMENDMENT_STATUS_LABELS: dict[str, str] = {
    "confirmed_reschedule": "改期急件",
    "retracted": "已撤回",
    "conflict": "待核对",
    "coverage_incomplete": "报备不全",
}

_WEEKDAY_MAP = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_ICS_YMD_RE = re.compile(r"(20\d{2})\s*[-./年]\s*(0?[1-9]|1[0-2])\s*[-./月]\s*([12]\d|3[01]|0?[1-9])")
_ICS_MD_RE = re.compile(r"(?<!\d)(0?[1-9]|1[0-2])\s*(?:[-./]|月)\s*([12]\d|3[01]|0?[1-9])(?:\s*[日号])?(?![\d./])")
_ICS_WEEKDAY_RE = re.compile(r"(本|这|下)?(?:周|星期)([一二三四五六日天])")
_ICS_CLOCK_COLON_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*[:：]\s*([0-5]\d)")
_ICS_CLOCK_ZH_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*点(?:(半)|([0-5]?\d)\s*分?)?")
_ICS_PM_CUE_RE = re.compile(r"下午|晚上|今晚|明晚|傍晚|晚间")


def _build_ics_data(
    title: str,
    summary: str,
    chat_name: str,
    deadline_text: str | None,
    issue_date: date,
    uid: str,
) -> dict[str, Any] | None:
    """Build structured calendar fields from a grounded deadline phrase for client-side .ics export."""
    raw = (deadline_text or "").strip()
    if not raw:
        return None

    target_date: date | None = None
    m_ymd = _ICS_YMD_RE.search(raw)
    if m_ymd:
        try:
            target_date = date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
        except ValueError:
            target_date = None
    if target_date is None:
        m_md = _ICS_MD_RE.search(raw)
        if m_md:
            month, day_num = int(m_md.group(1)), int(m_md.group(2))
            year = issue_date.year + (1 if month < issue_date.month - 6 else 0)
            try:
                target_date = date(year, month, day_num)
            except ValueError:
                target_date = None
    if target_date is None:
        if any(tok in raw for tok in ("后天",)):
            target_date = issue_date + timedelta(days=2)
        elif any(tok in raw for tok in ("明天", "明晚", "明日", "明早")):
            target_date = issue_date + timedelta(days=1)
        elif any(tok in raw for tok in ("今天", "今晚", "今日", "今早")):
            target_date = issue_date
    if target_date is None:
        m_wd = _ICS_WEEKDAY_RE.search(raw)
        if m_wd:
            prefix, wd_char = m_wd.group(1), m_wd.group(2)
            target_wd = _WEEKDAY_MAP[wd_char]
            if prefix == "下":
                delta = (7 - issue_date.weekday()) + target_wd
            else:
                delta = (target_wd - issue_date.weekday()) % 7
            target_date = issue_date + timedelta(days=delta)
    if target_date is None:
        target_date = issue_date

    hour: int | None = None
    minute = 0
    m_colon = _ICS_CLOCK_COLON_RE.search(raw)
    if m_colon:
        hour = int(m_colon.group(1))
        minute = int(m_colon.group(2))
    else:
        m_zh = _ICS_CLOCK_ZH_RE.search(raw)
        if m_zh:
            hour = int(m_zh.group(1))
            if m_zh.group(2):
                minute = 30
            elif m_zh.group(3):
                minute = int(m_zh.group(3))
            if hour is not None and 1 <= hour <= 11 and _ICS_PM_CUE_RE.search(raw):
                hour += 12

    if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
        start_time = f"{hour:02d}{minute:02d}00"
        all_day = False
    else:
        start_time = ""
        all_day = True

    return {
        "title": title,
        "description": f"[{chat_name}] {summary}" if chat_name else summary,
        "location": chat_name,
        "deadline_text": raw,
        "date": target_date.strftime("%Y%m%d"),
        "start_time": start_time,
        "all_day": all_day,
        "uid": f"{uid}@qq-group-digest",
    }


@dataclass(frozen=True)
class MediaView:
    """Renderer-ready media descriptor guaranteeing no broken image links."""

    media_id: str
    available: bool
    src: str = ""
    is_animated: bool = False
    detected_format: str = ""
    caption: str = ""
    ocr_text: str = ""
    reason: str = ""
    width: int | None = None
    height: int | None = None


def safe_http_url(url: str | None) -> str | None:
    """Allow only http/https links in rendered output to prevent XSS URI schemes."""
    if not url:
        return None
    cleaned = url.strip()
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return None
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return cleaned
    return None


def _locate_existing_asset(media: ResolvedMedia, paths: DigestPaths, output_path: Path) -> Path | None:
    candidates: list[Path] = []
    if media.asset_abs_path:
        candidates.append(Path(media.asset_abs_path))
    if media.asset_rel_path:
        candidates.append(paths.digests_dir / media.asset_rel_path)
        candidates.append(output_path.parent / media.asset_rel_path)
    if media.staging_path:
        candidates.append(Path(media.staging_path))

    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate.resolve()
        except OSError:
            continue
    return None


def _format_output_src(asset_file: Path, output_path: Path, allow_file_uri: bool) -> str:
    try:
        rel = os.path.relpath(asset_file, start=output_path.parent.resolve())
        return Path(rel).as_posix()
    except ValueError:
        if allow_file_uri:
            return asset_file.as_uri()
        return asset_file.as_posix()


def _iter_forward_lines(
    lines: Sequence[ForwardLine],
    depth: int = 0,
    max_depth: int = 4,
) -> Iterator[ForwardLine]:
    if depth > max_depth:
        return
    for line in lines:
        yield line
        if line.nested_lines:
            yield from _iter_forward_lines(line.nested_lines, depth + 1, max_depth)


def build_media_views(
    digest: DailyDigest,
    paths: DigestPaths,
    output_path: Path,
    allow_file_uri: bool = True,
) -> dict[str, MediaView]:
    """Verify every referenced media item exists on disk before rendering an image tag."""
    views: dict[str, MediaView] = {}
    all_ids: set[str] = set(digest.media_map.keys())
    if digest.highlights.top_fun_media_id:
        all_ids.add(digest.highlights.top_fun_media_id)
    for entry in digest.useful_entries:
        all_ids.update(entry.media_ids)
        for turn in entry.quote_turns:
            all_ids.update(turn.media_ids)
            if turn.forward_lines:
                for fl in _iter_forward_lines(turn.forward_lines):
                    all_ids.update(fl.media_ids)
    for entry in digest.fun_entries:
        all_ids.update(entry.media_ids)
        for turn in entry.quote_turns:
            all_ids.update(turn.media_ids)
            if turn.forward_lines:
                for fl in _iter_forward_lines(turn.forward_lines):
                    all_ids.update(fl.media_ids)
    for record in digest.shared_chats:
        for fl in _iter_forward_lines(record.lines):
            all_ids.update(fl.media_ids)

    for media_id in sorted(all_ids):
        vlm = digest.vlm_annotations.get(media_id)
        caption = (vlm.caption if vlm else "").strip()
        ocr_text = (vlm.ocr_text if vlm else "").strip()
        media = digest.media_map.get(media_id)

        if media is None:
            views[media_id] = MediaView(
                media_id=media_id,
                available=False,
                caption=caption,
                ocr_text=ocr_text,
                reason="未解析媒体资源",
            )
            continue

        if media.status == MediaStatus.SKIPPED:
            # Intentionally skipped low-signal stickers/reaction spam should not render
            # as broken/unavailable badges or inflate images_unavailable counts.
            continue

        if media.status != MediaStatus.RESOLVED:
            views[media_id] = MediaView(
                media_id=media_id,
                available=False,
                caption=caption,
                ocr_text=ocr_text,
                reason=media.reason or "图片未缓存或已过期",
            )
            continue

        existing = _locate_existing_asset(media, paths, output_path)
        if existing is None:
            views[media_id] = MediaView(
                media_id=media_id,
                available=False,
                caption=caption,
                ocr_text=ocr_text,
                reason=media.reason or "本地图片文件缺失",
            )
            continue

        views[media_id] = MediaView(
            media_id=media_id,
            available=True,
            src=_format_output_src(existing, output_path, allow_file_uri=allow_file_uri),
            is_animated=media.is_animated or media.detected_format.lower() == "gif",
            detected_format=media.detected_format.upper(),
            caption=caption,
            ocr_text=ocr_text,
            width=media.width,
            height=media.height,
        )
    return views


def format_file_size(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _count_missing_pics(
    lines: Sequence[ForwardLine],
    media: dict[str, MediaView],
    depth: int = 0,
    max_depth: int = 4,
) -> int:
    if depth > max_depth:
        return 0
    total = 0
    for line in lines:
        resolved_n = sum(1 for mid in line.media_ids if mid in media and media[mid].available)
        expected = max(
            len(line.media_ids),
            line.text.count("[图片]") + line.text.count("[图片/表情]"),
            line.missing_image_count + resolved_n,
        )
        total += max(0, expected - resolved_n)
        if line.nested_lines:
            total += _count_missing_pics(line.nested_lines, media, depth + 1, max_depth)
    return total


def _iter_row_photos(rows: Sequence[dict[str, Any]]) -> Iterator[MediaView]:
    for row in rows:
        for photo in row["photos"]:
            yield photo
        if row["nested_rows"]:
            yield from _iter_row_photos(row["nested_rows"])


def _first_share_teaser(rows: Sequence[dict[str, Any]]) -> str:
    for row in rows:
        if row["body"] and not row["missing"] and len(row["body"]) > 4:
            return str(row["body"])
        if row["nested_rows"]:
            nested_teaser = _first_share_teaser(row["nested_rows"])
            if nested_teaser:
                return nested_teaser
    return ""


def _has_row_content(rows: Sequence[dict[str, Any]]) -> bool:
    for row in rows:
        if not row["missing"] and (row["body"] or row["photos"]):
            return True
        if row["nested_rows"] and _has_row_content(row["nested_rows"]):
            return True
    return False


def _chat_view(
    turns: Sequence[QuoteTurn] | Sequence[ForwardLine],
    media: dict[str, MediaView],
    avatars: dict[str, int],
    *,
    depth: int = 0,
    max_depth: int = 3,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, turn in enumerate(turns):
        name = turn.sender or "群友"
        if name not in avatars:
            start = hashlib.sha256(name.encode()).digest()[0] % 16
            avatars[name] = next(((start + n) % 16 for n in range(16) if (start + n) % 16 not in avatars.values()), start)
        slot = avatars[name]
        reply_name = turn.reply_sender if isinstance(turn, QuoteTurn) else ""
        body = turn.text.strip()
        if reply_name and turn.is_reply:
            body = re.sub(r"^@" + re.escape(reply_name) + r"[\s\u200b]+", "", body, count=1)
        photos = [media[k] for k in turn.media_ids if k in media and media[k].available]

        nested_rows: list[dict[str, Any]] = []
        nested_title = ""
        nested_total: int | None = None
        nested_expanded = False
        nested_missing_pics = 0
        if depth < max_depth:
            if isinstance(turn, ForwardLine) and turn.nested_lines:
                nested_rows = _chat_view(turn.nested_lines, media, {}, depth=depth + 1, max_depth=max_depth)
                nested_title = turn.nested_title or "嵌套聊天记录"
                nested_total = turn.nested_total
                nested_expanded = turn.nested_expanded
                nested_missing_pics = _count_missing_pics(turn.nested_lines, media)
                body = body.replace("[嵌套聊天记录]", "").strip()
            elif isinstance(turn, QuoteTurn) and turn.forward_lines:
                nested_rows = _chat_view(turn.forward_lines, media, {}, depth=depth + 1, max_depth=max_depth)
                nested_title = turn.forward_title or "聊天记录分享"
                nested_total = turn.forward_total
                nested_expanded = turn.forward_expanded
                nested_missing_pics = _count_missing_pics(turn.forward_lines, media)

        token_pics = body.count("[图片]") + body.count("[图片/表情]")
        if photos:
            body = body.replace("[图片/表情]", "").replace("[图片]", "").strip()
        image_count = body.count("[图片]") + body.count("[图片/表情]")
        if image_count and not body.replace("[图片]", "").replace("[图片/表情]", "").strip():
            body = "[图片]"
        missing = (
            not photos
            and not nested_rows
            and body in ("[图片]", "[图片/表情]", "[视频]", "[嵌套聊天记录]", "[文件]", "[语音]", "[JSON消息]")
        )
        if missing:
            step_repeats = max(
                token_pics,
                len(turn.media_ids),
                turn.missing_image_count if isinstance(turn, ForwardLine) else 0,
                1,
            )
            if (
                isinstance(turn, ForwardLine)
                and rows
                and rows[-1]["missing"]
                and rows[-1]["body"] == body
                and rows[-1]["name"] == name
            ):
                rows[-1]["repeats"] += step_repeats
                continue
            missing_photos = 0
            repeats = step_repeats
        else:
            if isinstance(turn, ForwardLine):
                expected_pics = max(len(turn.media_ids), token_pics, turn.missing_image_count + len(photos))
                missing_photos = max(0, expected_pics - len(photos))
            else:
                missing_photos = sum(1 for k in turn.media_ids if k in media and not media[k].available)
            repeats = max(image_count, 1)

        rows.append(dict(
            turn=turn,
            index=index,
            name=name,
            body=body,
            photos=photos,
            missing=missing,
            missing_photos=missing_photos,
            repeats=repeats,
            nested_rows=nested_rows,
            nested_title=nested_title,
            nested_total=nested_total,
            nested_expanded=nested_expanded,
            nested_missing_pics=nested_missing_pics,
            avatar=f"{slot % 4 * 100 / 3:.3f}% {slot // 4 * 100 / 3:.3f}%",
            mine=isinstance(turn, QuoteTurn) and turn.is_self,
            reply_name=reply_name,
            reply_text=turn.reply_text if isinstance(turn, QuoteTurn) else "",
            reply_index=turn.reply_index if isinstance(turn, QuoteTurn) else None,
        ))
    return rows


def build_render_context(
    digest: DailyDigest,
    paths: DigestPaths,
    output_path: Path,
    allow_file_uri: bool = True,
) -> dict[str, Any]:
    """Assemble normalized template context shared by HTML and Markdown renderers."""
    media_views = build_media_views(digest, paths, output_path, allow_file_uri=allow_file_uri)
    resolved_count = sum(1 for v in media_views.values() if v.available)
    unavailable_count = sum(1 for v in media_views.values() if not v.available)

    stats = dict(digest.stats)
    if "monitored_groups" not in stats and "groups_monitored" in stats:
        stats["monitored_groups"] = stats["groups_monitored"]
    if "active_groups" not in stats and "groups_active" in stats:
        stats["active_groups"] = stats["groups_active"]
    if "total_messages" not in stats and "raw_messages" in stats:
        stats["total_messages"] = stats["raw_messages"]

    stats.setdefault("useful_count", len(digest.useful_entries))
    stats.setdefault("fun_count", len(digest.fun_entries))
    stats.setdefault("monitored_groups", len(digest.quiet_groups))
    stats.setdefault("active_groups", sum(1 for g in digest.quiet_groups if g.raw_count > 0))
    stats.setdefault("total_messages", sum(g.raw_count for g in digest.quiet_groups))
    stats["images_resolved"] = resolved_count
    stats["images_unavailable"] = unavailable_count

    issue_date = date.fromisoformat(digest.digest_date)
    useful_category_counts: dict[str, int] = {cat.value: 0 for cat in UsefulCategory}
    useful_cards: list[dict[str, Any]] = []
    for entry in sorted(
        digest.useful_entries,
        key=lambda e: (
            {
                UsefulImportance.URGENT: 0,
                UsefulImportance.IMPORTANT: 1,
                UsefulImportance.REFERENCE: 2,
            }.get(e.importance, 9),
            0 if e.needs_reply else 1,
            0 if e.deadline_text else 1,
        ),
    ):
        useful_category_counts[entry.category.value] = (
            useful_category_counts.get(entry.category.value, 0) + 1
        )
        safe_links = []
        for link in entry.links:
            safe_url = safe_http_url(link.url)
            if safe_url:
                safe_links.append({"url": safe_url, "title": link.title or safe_url})
        files = [
            {
                "file_name": f.file_name,
                "size_text": format_file_size(f.file_size),
                "ext": f.ext.upper() if f.ext else "",
            }
            for f in entry.files
        ]
        notice_key = (
            f"{entry.chat_id}:{sorted(entry.source_message_ids)[0]}"
            if entry.source_message_ids
            else ""
        )
        useful_cards.append(
            {
                "entry": entry,
                "key": entry_key(entry, digest.digest_date),
                "notice_key": notice_key,
                "anchor": f"useful-{entry.entry_id}",
                "source_day": digest.digest_date,
                "needs_reply": bool(entry.needs_reply),
                "mentions_me": bool(entry.mentions_me),
                "self_participated": bool(entry.self_participated),
                "source_message_ids": list(entry.source_message_ids),
                "category_value": entry.category.value,
                "category_label": USEFUL_CATEGORY_LABELS.get(entry.category, entry.category.value),
                "importance_value": entry.importance.value,
                "importance_label": IMPORTANCE_LABELS.get(entry.importance, entry.importance.value),
                "safe_links": safe_links,
                "files": files,
                "media_items": [media_views[mid] for mid in entry.media_ids if mid in media_views],
            }
        )

    fun_cards: list[dict[str, Any]] = []
    for entry in digest.fun_entries:
        fun_cards.append(
            {
                "entry": entry,
                "key": entry_key(entry, digest.digest_date),
                "category_value": entry.category.value,
                "category_label": FUN_CATEGORY_LABELS.get(entry.category, entry.category.value),
                "media_items": [media_views[mid] for mid in entry.media_ids if mid in media_views],
            }
        )

    # One message can cover several topics. Never apply a vote to a sibling card.
    key_counts = Counter(card["key"] for card in useful_cards + fun_cards)
    avatars: dict[str, dict[str, int]] = {}
    for card in useful_cards + fun_cards:
        if key_counts[card["key"]] > 1:
            card["key"] = entry_key(card["entry"], digest.digest_date, disambiguate=True)
        entry = card["entry"]
        card["chat_rows"] = _chat_view(entry.quote_turns, media_views, avatars.setdefault(entry.chat_id, {}))

    for card in useful_cards:
        entry = card["entry"]
        card["ics_data"] = _build_ics_data(
            entry.title,
            entry.summary,
            entry.chat_name,
            entry.deadline_text,
            issue_date,
            card["key"],
        )
        origin_excerpt = (
            "\n".join(t.text.strip() for t in entry.quote_turns if t.text.strip())[:400]
            or entry.summary[:400]
        )
        card["triage_item"] = {
            "notice_key": card["notice_key"],
            "chat_id": entry.chat_id,
            "chat_name": entry.chat_name,
            "title": entry.title,
            "summary": entry.summary,
            "deadline_text": entry.deadline_text or "",
            "previous_deadlines": [],
            "amendment_status": "",
            "origin_excerpt": origin_excerpt,
            "update_excerpt": "",
            "source_day": digest.digest_date,
            "anchor": card["anchor"],
            "needs_reply": card["needs_reply"],
            "category": entry.category.value,
            "source_message_ids": card["source_message_ids"],
        }

    shares = []
    for record in digest.shared_chats:
        rows = _chat_view(record.lines, media_views, avatars.setdefault(record.chat_id, {}))
        teaser = _first_share_teaser(rows)
        if not teaser:
            images = sum(1 for _ in _iter_row_photos(rows))
            teaser = f"可查看 {images} 张图片" if images else "仅含媒体或嵌套卡片，请到 QQ 查看原记录"
        missing_pics = _count_missing_pics(record.lines, media_views)
        shares.append(dict(
            record=record,
            rows=rows,
            teaser=teaser[:85],
            missing_pics=missing_pics,
            has_content=_has_row_content(rows),
        ))
    shares.sort(key=lambda item: not item["has_content"])

    quiet_counts = {"digested": 0, "filtered_noise": 0, "quiet": 0, "skipped": 0, "error": 0}
    quiet_rows: list[dict[str, Any]] = []
    error_groups: list[dict[str, Any]] = []
    for g in digest.quiet_groups:
        quiet_counts[g.status_label] = quiet_counts.get(g.status_label, 0) + 1
        row = {
            "group": g,
            "profile_label": PROFILE_LABELS.get(g.profile, g.profile.value),
            "status_label_zh": STATUS_LABELS.get(g.status_label, g.status_label),
        }
        quiet_rows.append(row)
        if g.status_label == "error":
            error_groups.append(row)

    top_fun_media = (
        media_views.get(digest.highlights.top_fun_media_id)
        if digest.highlights.top_fun_media_id
        else None
    )

    # Media triage can decode more assets than the final edit actually shows.
    displayed = {m.src for card in useful_cards + fun_cards for m in card["media_items"] if m.available}
    displayed.update(m.src for card in useful_cards + fun_cards for m in _iter_row_photos(card["chat_rows"]))
    displayed.update(m.src for share in shares for m in _iter_row_photos(share["rows"]))
    if top_fun_media and top_fun_media.available:
        displayed.add(top_fun_media.src)
    stats["images_displayed"] = len(displayed)
    groups = {e.chat_id: e.chat_name for e in [*digest.useful_entries, *digest.fun_entries]}
    groups.update({record.chat_id: record.chat_name for record in digest.shared_chats})
    alerts = [card for card in useful_cards if card["entry"].is_notice]
    inbox_cards = [card for card in useful_cards if card["entry"].is_notice or card["entry"].needs_reply]

    is_degraded = digest.mode != "ai_full" or bool(digest.degraded_reason)
    amendment_rows = [
        {
            "item": item,
            "status_label": AMENDMENT_STATUS_LABELS.get(item.status, item.status),
            "is_warning": item.status in {"conflict", "coverage_incomplete"},
            "key": item.amendment_id,
            "notice_key": item.notice_key,
            "ics_data": _build_ics_data(
                item.title,
                item.summary,
                item.chat_name,
                item.effective_deadline,
                issue_date,
                item.amendment_id,
            ),
            "triage_item": {
                "notice_key": item.notice_key,
                "chat_id": item.chat_id,
                "chat_name": item.chat_name,
                "title": item.title,
                "summary": item.summary,
                "deadline_text": item.effective_deadline or "",
                "previous_deadlines": [item.previous_deadline] if item.previous_deadline else [],
                "amendment_status": item.status,
                "origin_excerpt": item.origin_evidence.excerpt,
                "update_excerpt": item.update_evidence.excerpt if item.update_evidence else "",
                "source_day": digest.digest_date,
                "anchor": f"useful-{item.linked_entry_id}" if item.linked_entry_id else "cross-day-amendments",
                "needs_reply": False,
                "category": "notice_ddl",
                "source_message_ids": list(item.origin_evidence.message_ids),
            },
        }
        for item in digest.notice_amendments
    ]
    shares_omitted_count = int(digest.stats.get("shares_omitted_media_only", 0) or 0)
    if amendment_rows:
        stamp_text = "改期急件"
    elif any(c["needs_reply"] for c in useful_cards):
        stamp_text = "点名待复"
    elif inbox_cards or any(c["files"] for c in useful_cards) or useful_cards:
        stamp_text = "今日有新卷宗"
    else:
        stamp_text = "今日太平 · 宜安心复习"

    win_start = digest.window_start.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M")
    win_end = digest.window_end.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M")
    gen_at = digest.generated_at.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")

    cluster_input: list[dict[str, Any]] = []
    for card in useful_cards:
        entry = card["entry"]
        cluster_input.append(
            {
                "entry_key": card["key"],
                "day": digest.digest_date,
                "kind": "useful",
                "entry_id": entry.entry_id,
                "anchor": card["anchor"],
                "title": entry.title,
                "summary": entry.summary,
                "category": card["category_value"],
                "importance": card["importance_value"],
                "chat_id": entry.chat_id,
                "chat_name": entry.chat_name,
                "timestamp_range": entry.timestamp_range,
                "deadline_text": entry.deadline_text or "",
                "is_notice": bool(entry.is_notice),
                "needs_reply": bool(entry.needs_reply),
                "source_message_ids": list(entry.source_message_ids),
                "action_items": list(entry.action_items),
                "links": list(card["safe_links"]),
                "files": list(card["files"]),
                "media": [{"media_id": m.media_id, "src": m.src} for m in card["media_items"] if m.available],
                "quote_turns": [{"sender": t.sender, "text": t.text} for t in entry.quote_turns],
            }
        )
    for card in fun_cards:
        entry = card["entry"]
        cluster_input.append(
            {
                "entry_key": card["key"],
                "day": digest.digest_date,
                "kind": "fun",
                "entry_id": entry.entry_id,
                "anchor": f"fun-{entry.entry_id}",
                "title": entry.title,
                "summary": entry.summary,
                "category": card["category_value"],
                "importance": "reference",
                "chat_id": entry.chat_id,
                "chat_name": entry.chat_name,
                "timestamp_range": entry.timestamp_range,
                "deadline_text": "",
                "is_notice": False,
                "needs_reply": False,
                "source_message_ids": list(entry.source_message_ids),
                "action_items": [],
                "links": [],
                "files": [],
                "media": [{"media_id": m.media_id, "src": m.src} for m in card["media_items"] if m.available],
                "quote_turns": [{"sender": t.sender, "text": t.text} for t in entry.quote_turns],
                "punchline": entry.punchline or "",
                "topic": entry.topic or "",
            }
        )
    from ..clustering import cluster_entries

    all_clusters = cluster_entries(cluster_input, reference_day=digest.digest_date)
    useful_clusters = [c for c in all_clusters if c.get("kind") == "useful"]
    fun_clusters = [c for c in all_clusters if c.get("kind") == "fun"]
    raw_useful = len(useful_cards)
    raw_fun = len(fun_cards)
    clustered_useful = len(useful_clusters)
    clustered_fun = len(fun_clusters)
    cluster_hints = {
        "useful": useful_clusters,
        "fun": fun_clusters,
        "stats": {
            "raw_useful": raw_useful,
            "clustered_useful": clustered_useful,
            "raw_fun": raw_fun,
            "clustered_fun": clustered_fun,
            "dedup_saved": max(0, (raw_useful - clustered_useful) + (raw_fun - clustered_fun)),
        },
    }
    resource_hints = {
        "file_count": sum(len(c["files"]) for c in useful_cards),
        "link_count": sum(len(c["safe_links"]) for c in useful_cards),
        "image_count": resolved_count,
        "forward_count": len(shares),
    }

    return {
        "digest": digest,
        "is_degraded": is_degraded,
        "window_label": f"{win_start} ~ {win_end}",
        "generated_label": gen_at,
        "issue_date": issue_date,
        "weekday": "一二三四五六日"[issue_date.weekday()],
        "entry_groups": sorted(groups.items(), key=lambda item: item[1]),
        "alert_cards": alerts,
        "inbox_cards": inbox_cards,
        "shares_omitted_count": shares_omitted_count,
        "stamp_text": stamp_text,
        "default_shortcuts": dict(DEFAULT_SHORTCUTS),
        "default_curation": {
            "skip_self_participated": bool(DEFAULT_CURATION["skip_self_participated"]),
            "block_carpool_ads": bool(DEFAULT_CURATION["block_carpool_ads"]),
            "custom_mute_keywords": list(DEFAULT_CURATION["custom_mute_keywords"]),
        },
        "useful_pick": next((c for c in useful_cards if c["entry"].entry_id == digest.highlights.top_useful_entry_id), None),
        "fun_pick": next((c for c in fun_cards if c["entry"].entry_id == digest.highlights.top_fun_entry_id), None),
        "stats": stats,
        "media_views": media_views,
        "top_fun_media": top_fun_media,
        "useful_cards": useful_cards,
        "useful_category_counts": useful_category_counts,
        "useful_category_tabs": [
            {"value": cat.value, "label": USEFUL_CATEGORY_LABELS[cat], "count": useful_category_counts[cat.value]}
            for cat in UsefulCategory
        ],
        "fun_cards": fun_cards,
        "shares": shares,
        "quiet_rows": quiet_rows,
        "quiet_counts": quiet_counts,
        "error_groups": error_groups,
        "amendment_rows": amendment_rows,
        "cluster_hints": cluster_hints,
        "resource_hints": resource_hints,
    }
