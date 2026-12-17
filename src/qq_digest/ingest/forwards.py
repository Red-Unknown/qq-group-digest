"""Read shared chats from whitelisted group messages, never by following links in chat text."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, Mapping, Sequence

from ..models import (
    ForwardedChat,
    ForwardLine,
    GroupProfile,
    MediaKind,
    MediaRef,
    MediaStatus,
    NormalizedMessage,
    ResolvedMedia,
    SHANGHAI_TZ,
)
from ..pipeline.editorial import is_carpool_ad, matches_custom_mute
from .normalize import forward_preview
from .qce_client import QceClient, QceError

_MEDIA_NAME = re.compile(r"([0-9a-f]{32})\.(?:jpe?g|png|gif|webp)", re.I)
_MD5_HEX_RE = re.compile(r"^[0-9a-f]{32}$", re.I)
_PLACEHOLDER_TOKEN_RE = re.compile(
    r"\[(?:图片|多张图片|图片/表情|动画表情|表情|视频|语音|文件|聊天记录|嵌套聊天记录|合并转发|非文字消息|JSON消息|卡片消息|转发消息[^\]]*)\]",
    re.I,
)
_REPEATED_PIC_RE = re.compile(r"(?:\[图片\]\s*){2,}")


def _safe_pos_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _read_line(
    row: dict[str, Any],
    msg: NormalizedMessage,
    index_path: str | int,
    *,
    depth: int = 0,
    max_depth: int = 3,
) -> tuple[ForwardLine, list[MediaRef]]:
    content = row.get("content") or {}
    sender = row.get("sender") or {}
    label = str(sender.get("name") or sender.get("nickname") or "群友")
    parts: list[str] = []
    media: list[MediaRef] = []
    reply = False
    nested_title = ""
    nested_total: int | None = None
    nested_lines: list[ForwardLine] = []
    nested_expanded = False

    for element in content.get("elements") or []:
        if not isinstance(element, dict) or not isinstance(element.get("data"), dict):
            continue
        kind, data = element.get("type"), element["data"]
        if kind == "text" and data.get("text"):
            parts.append(str(data["text"]))
        elif kind == "reply":
            reply = True
        elif kind == "image":
            parts.append("[图片]")
            name = str(data.get("filename") or "").strip()
            raw_md5 = str(data.get("md5") or "").strip().lower()
            md5 = raw_md5 if _MD5_HEX_RE.fullmatch(raw_md5) else ""
            if not md5 and name:
                match = _MEDIA_NAME.search(name)
                if match:
                    md5 = match[1].lower()
            if md5 or name:
                sub_type = data.get("subType")
                media_kind = MediaKind.STICKER if sub_type in ("sticker", "emoji", 1) else MediaKind.IMAGE
                media.append(MediaRef(
                    media_id=f"{msg.chat_id}_{msg.message_id}_share{index_path}_{len(media)}",
                    kind=media_kind,
                    md5=md5,
                    file_name=name,
                    file_size=_safe_pos_int(data.get("size")),
                    width=_safe_pos_int(data.get("width")),
                    height=_safe_pos_int(data.get("height")),
                    source_url=str(data.get("url") or "").strip() or None,
                ))
        elif kind == "forward":
            cand_title = str(data.get("title") or "").strip()
            cand_total = _safe_pos_int(data.get("messageCount"))
            sub_rows = data.get("messages")
            sub_preview = data.get("preview")
            if depth < max_depth and isinstance(sub_rows, list) and sub_rows:
                parsed_sub: list[ForwardLine] = []
                for sub_i, sub_row in enumerate(sub_rows[:60]):
                    if not isinstance(sub_row, dict) or sub_row.get("recalled") or sub_row.get("system"):
                        continue
                    sub_line, sub_images = _read_line(
                        sub_row, msg, f"{index_path}n{sub_i}", depth=depth + 1, max_depth=max_depth
                    )
                    parsed_sub.append(sub_line)
                    media.extend(sub_images)
                if parsed_sub and not nested_lines:
                    nested_title = cand_title
                    nested_total = max(len(sub_rows), cand_total or 0)
                    nested_lines = parsed_sub
                    nested_expanded = True
                    continue
            if depth < max_depth and isinstance(sub_preview, list) and sub_preview:
                preview_blob = " | ".join(str(item).strip() for item in sub_preview if str(item).strip())
                if preview_blob:
                    p_lines, p_total = forward_preview(preview_blob)
                    if p_lines and not nested_lines:
                        nested_title = cand_title
                        if cand_total is not None:
                            nested_total = cand_total
                        elif p_total is not None:
                            nested_total = p_total
                        else:
                            _, sum_total = forward_preview(str(data.get("summary") or ""))
                            nested_total = sum_total
                        nested_lines = p_lines
                        nested_expanded = False
                        continue
            parts.append("[嵌套聊天记录]")
        elif kind in ("video", "file", "audio"):
            parts.append({"video": "[视频]", "file": "[文件]", "audio": "[语音]"}[kind])

    raw_text = "".join(parts).strip()
    if not raw_text and not nested_lines:
        raw_text = str(content.get("text") or "").strip()
    # A nested forward's flattened text can contain the whole second conversation.
    if not nested_lines and raw_text.startswith("[转发消息"):
        raw_text = "[嵌套聊天记录]"
    text = re.sub(r"\[图片:[^\]]+\]", "[图片]", raw_text.removeprefix("[回复消息]"))
    if not text and not nested_lines:
        text = "[非文字消息]"
    stamp = ""
    if row.get("timestamp"):
        ts = int(row["timestamp"])
        stamp = datetime.fromtimestamp(ts / 1000 if ts > 10**11 else ts, SHANGHAI_TZ).strftime("%m-%d %H:%M")
    return ForwardLine(
        sender=label,
        text=text[:800],
        timestamp=stamp,
        is_reply=reply,
        media_ids=[r.media_id for r in media],
        missing_image_count=0,
        nested_title=nested_title,
        nested_total=nested_total,
        nested_lines=nested_lines,
        nested_expanded=nested_expanded,
    ), media


def expand_shared_chats(
    messages: Iterable[NormalizedMessage],
    client: QceClient,
    *,
    limit: int = 12,
    max_refs_per_forward: int = 18,
) -> int:
    """One narrowly scoped export per card. Keep the original preview on any failure."""
    expanded = attempts = 0
    for msg in messages:
        if not msg.forward_summary or msg.forward_expanded or msg.is_bot_or_spam or not msg.message_id:
            continue
        if attempts >= limit:
            break
        attempts += 1
        second = int(msg.timestamp.timestamp())
        try:
            result = client.export_media_for_window(
                msg.chat_id, second - 1, second + 1, None, session_name="qq_digest_forward", timeout_seconds=15,
            )
            source = next((row for row in result.messages if str(row.get("id")) == msg.message_id), None)
            if not source or source.get("recalled"):
                continue
            cards = [e["data"] for e in source["content"]["elements"]
                     if e.get("type") == "forward" and isinstance(e.get("data"), dict)]
            if len(cards) != 1 or not isinstance(cards[0].get("messages"), list):
                continue
            rows = cards[0]["messages"]
            lines, refs = [], []
            for i, row in enumerate(rows[:120]):
                if not isinstance(row, dict) or row.get("recalled") or row.get("system"):
                    continue
                line, images = _read_line(row, msg, i)
                lines.append(line)
                refs.extend(images)
            if not lines:
                continue
            msg.forward_title = str(cards[0].get("title") or "").strip()
            msg.forward_total = max(len(rows), int(cards[0].get("messageCount") or msg.forward_total or 0))
            msg.forward_lines = lines
            msg.forward_expanded = True
            # These refs still go through the normal per-group and global image budgets.
            existing_ids = {r.media_id for r in msg.media_refs}
            for ref in refs[: max(0, max_refs_per_forward)]:
                if ref.media_id not in existing_ids:
                    existing_ids.add(ref.media_id)
                    msg.media_refs.append(ref)
            expanded += 1
        except (QceError, OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
            continue
    return expanded


def _clean_forward_prose(text: str) -> str:
    stripped = _PLACEHOLDER_TOKEN_RE.sub("", text or "")
    return re.sub(r"\s+", " ", stripped).strip()


def _resolved_line_media_ids(
    line: ForwardLine,
    media_map: Mapping[str, ResolvedMedia] | None,
) -> list[str]:
    if not line.media_ids:
        return []
    if media_map is None:
        return []
    return [
        mid
        for mid in line.media_ids
        if mid in media_map and media_map[mid].status == MediaStatus.RESOLVED
    ]


def _has_substantive_prose(lines: Sequence[ForwardLine], min_line_chars: int) -> bool:
    thresh = max(1, min_line_chars)
    for line in lines:
        if len(_clean_forward_prose(line.text)) >= thresh:
            return True
        if line.nested_lines and _has_substantive_prose(line.nested_lines, min_line_chars):
            return True
    return False


def _count_resolved_images(
    lines: Sequence[ForwardLine],
    media_map: Mapping[str, ResolvedMedia] | None,
) -> int:
    total = 0
    for line in lines:
        total += len(_resolved_line_media_ids(line, media_map))
        if line.nested_lines:
            total += _count_resolved_images(line.nested_lines, media_map)
    return total


def _flatten_forward_blob(lines: Sequence[ForwardLine]) -> list[str]:
    parts: list[str] = []
    for line in lines:
        if line.text:
            parts.append(line.text)
        if line.nested_title:
            parts.append(line.nested_title)
        if line.nested_lines:
            parts.extend(_flatten_forward_blob(line.nested_lines))
    return parts


def _clean_display_lines(
    lines: Sequence[ForwardLine],
    media_map: Mapping[str, ResolvedMedia] | None,
) -> list[ForwardLine]:
    """Strip raw ``[图片]`` noise on kept cards while keeping resolved images intact."""
    has_prose = _has_substantive_prose(lines, 1)
    cleaned: list[ForwardLine] = []
    for line in lines:
        cleaned_nested = _clean_display_lines(line.nested_lines, media_map) if line.nested_lines else []
        resolved_ids = _resolved_line_media_ids(line, media_map)
        orig_pics = max(len(line.media_ids), line.text.count("[图片]"), line.missing_image_count + len(resolved_ids))
        missing_image_count = max(0, orig_pics - len(resolved_ids))
        prose = _clean_forward_prose(line.text)

        if cleaned_nested:
            text = line.text.replace("[嵌套聊天记录]", "").strip()
            if prose and not resolved_ids:
                text = _PLACEHOLDER_TOKEN_RE.sub("", text).strip()
                text = re.sub(r"\s{2,}", " ", text)
            elif not prose and resolved_ids:
                text = "[图片]"
            elif not prose:
                text = ""
            else:
                text = _REPEATED_PIC_RE.sub("[图片] ", text).strip()
            cleaned.append(
                line.model_copy(
                    update={
                        "text": text,
                        "missing_image_count": missing_image_count,
                        "nested_lines": cleaned_nested,
                    }
                )
            )
            continue

        if not prose and not resolved_ids:
            if has_prose:
                continue
            cleaned.append(
                line.model_copy(
                    update={
                        "text": _REPEATED_PIC_RE.sub("[图片]", line.text),
                        "missing_image_count": missing_image_count,
                    }
                )
            )
            continue
        text = line.text
        if prose and not resolved_ids:
            # Remove unresolved `[图片]` / `[动画表情]` clutter so teasers stay readable.
            text = _PLACEHOLDER_TOKEN_RE.sub("", text).strip()
            text = re.sub(r"\s{2,}", " ", text)
        elif not prose and resolved_ids:
            text = "[图片]"
        else:
            text = _REPEATED_PIC_RE.sub("[图片] ", text).strip()
        cleaned.append(
            line.model_copy(
                update={
                    "text": text,
                    "missing_image_count": missing_image_count,
                    "nested_lines": cleaned_nested,
                }
            )
        )
    return cleaned or list(lines)


def refresh_shared_chats_display(
    shared_chats: Sequence[ForwardedChat],
    media_map: Mapping[str, ResolvedMedia] | None,
) -> None:
    """Refresh ``ForwardedChat.lines`` in place after post-synthesis media resolution."""
    for card in shared_chats:
        card.lines = _clean_display_lines(card.lines, media_map)


def curate_shared_chats(
    messages: Iterable[NormalizedMessage],
    *,
    media_map: Mapping[str, ResolvedMedia] | None = None,
    max_cards: int = 5,
    min_line_chars: int = 5,
    skip_self: bool = False,
    block_carpool_ads: bool = True,
    custom_mute_keywords: Sequence[str] = (),
) -> tuple[list[ForwardedChat], int]:
    """Filter out media-only/empty-shell forwards, cap count, and report omitted shells."""
    ranked: list[tuple[tuple[Any, ...], ForwardedChat]] = []
    omitted_media_only = 0

    for msg in messages:
        if not msg.forward_summary or msg.is_bot_or_spam:
            continue
        if skip_self and msg.is_self:
            continue

        lines, total = (
            (msg.forward_lines, msg.forward_total)
            if msg.forward_lines
            else forward_preview(msg.forward_summary)
        )
        flat_parts = _flatten_forward_blob(lines)
        blob = f"{msg.forward_summary}\n" + "\n".join(flat_parts)
        if custom_mute_keywords and matches_custom_mute(blob, custom_mute_keywords):
            continue
        if block_carpool_ads and msg.profile != GroupProfile.STUDY_NOTICE and is_carpool_ad(blob):
            continue

        resolved_images = _count_resolved_images(lines, media_map)
        has_substantive_text = _has_substantive_prose(lines, min_line_chars)

        if not lines or (resolved_images == 0 and not has_substantive_text):
            omitted_media_only += 1
            continue

        display_lines = _clean_display_lines(lines, media_map)
        prose_texts = [p for txt in flat_parts if (p := _clean_forward_prose(txt))]
        ts_str = msg.timestamp.astimezone(SHANGHAI_TZ).strftime("%m-%d %H:%M")
        card = ForwardedChat(
            chat_id=msg.chat_id,
            chat_name=msg.chat_name,
            shared_by=msg.sender_name or "群友",
            timestamp=ts_str,
            lines=display_lines,
            total=total,
            expanded=msg.forward_expanded,
            source_message_id=msg.message_id,
            title=msg.forward_title,
        )
        score = (
            int(resolved_images > 0),
            int(len(prose_texts) >= 2),
            min(sum(len(p) for p in prose_texts), 240),
            int(msg.forward_expanded),
            ts_str,
        )
        ranked.append((score, card))

    ranked.sort(key=lambda item: item[0], reverse=True)
    selected = [card for _, card in ranked[: max(0, max_cards)]]
    selected.sort(key=lambda card: card.timestamp, reverse=True)
    return selected, omitted_media_only


def shared_chat_cards(
    messages: Iterable[NormalizedMessage],
    *,
    media_map: Mapping[str, ResolvedMedia] | None = None,
    max_cards: int | None = None,
    skip_self: bool = False,
) -> list[ForwardedChat]:
    cards, _ = curate_shared_chats(
        messages,
        media_map=media_map,
        max_cards=max_cards if max_cards is not None else 50,
        min_line_chars=1,
        skip_self=skip_self,
        block_carpool_ads=False,
    )
    return cards
