# -*- coding: utf-8 -*-
"""Normalize QCE raw messages, essence entries, and qqdata JSONL into ``NormalizedMessage``."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Literal

from ..models import (
    FileRef,
    ForwardLine,
    GroupConfig,
    LinkRef,
    MediaKind,
    MediaRef,
    NormalizedMessage,
    SHANGHAI_TZ,
)

# Stop URLs before whitespace, HTML/quote delimiters, CJK characters, and fullwidth punctuation (e.g. `｜`).
_URL_RE = re.compile(
    r"https?://[^\s<>\"'\]）)\u2000-\u206f\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]+",
    re.IGNORECASE,
)
_MARKETFACE_CDN_RE = re.compile(r"^[A-Za-z0-9_-]{2,}$")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _extract_urls(text: str, source: str = "text") -> list[LinkRef]:
    seen: set[str] = set()
    links: list[LinkRef] = []
    for match in _URL_RE.findall(text or ""):
        url = match.rstrip(".,;:!?|()[]，。；：！？｜")
        if url and url not in seen:
            seen.add(url)
            links.append(LinkRef(url=url, source=source))
    return links


def _text_mentions_name(text: str, name: str) -> bool:
    token = (name or "").strip()
    if len(token) < 2 or not text:
        return False
    return f"@{token}" in text or f"＠{token}" in text


def _merge_links(*collections_of_links: Iterable[LinkRef]) -> list[LinkRef]:
    by_url: dict[str, LinkRef] = {}
    for coll in collections_of_links:
        for link in coll:
            existing = by_url.get(link.url)
            if existing is None or (not existing.title and link.title):
                by_url[link.url] = link
    return list(by_url.values())


def _marketface_cdn_url(emoji_id: str | None) -> str | None:
    if not emoji_id or not _MARKETFACE_CDN_RE.match(emoji_id):
        return None
    prefix = emoji_id[:2]
    return f"https://gxh.vip.qq.com/club/item/parcel/item/{prefix}/{emoji_id}/raw300.gif"


def _parse_forward_xml(xml_text: str) -> str:
    if not xml_text:
        return "[合并转发]"
    try:
        root = ET.fromstring(xml_text)
        titles = [
            (el.text or "").strip()
            for el in root.iter()
            if el.tag.lower() in ("title", "summary") and (el.text or "").strip()
        ]
        if titles:
            return " | ".join(titles[:40])[:4000]
    except ET.ParseError:
        pass
    cleaned = _TAG_STRIP_RE.sub(" ", xml_text)
    collapsed = " ".join(cleaned.split())
    return collapsed[:160] if collapsed else "[合并转发]"


def forward_preview(summary: str) -> tuple[list[ForwardLine], int | None]:
    """Read the visible lines and any declared count, including older daily caches."""
    lines = []
    total = None
    for part in summary.split(" | "):
        for row in part.splitlines():
            row = row.strip()
            count = re.fullmatch(r"(?:点击)?(?:查看|共)\s*(\d{1,6})\s*条(?:转发)?(?:消息|聊天记录)", row)
            if count:
                total = int(count[1])
                continue
            if not row or row in ("[合并转发]", "[聊天记录]") or row.endswith("的聊天记录"):
                continue
            pair = re.match(r"^([^:：]{1,60})[:：]\s*(.+)$", row)
            if pair and not row.startswith(("http:", "https:")):
                lines.append(ForwardLine(sender=pair[1].strip(), text=pair[2].strip()))
            else:
                lines.append(ForwardLine(text=row))
    return lines[:40], total


def _ark_forward(ark: dict[str, Any]) -> str:
    try:
        payload = json.loads(str(ark.get("bytesData") or ""))
    except ValueError:
        return ""
    if not isinstance(payload, dict) or payload.get("app") != "com.tencent.multimsg":
        return ""
    meta = payload.get("meta")
    detail = meta.get("detail") if isinstance(meta, dict) else None
    if not isinstance(detail, dict):
        return "[合并转发]"
    news = detail.get("news")
    parts = [str(line["text"]) for line in news[:40] if isinstance(line, dict) and line.get("text")] if isinstance(news, list) else []
    if detail.get("summary"):
        parts.append(str(detail["summary"]))
    return " | ".join(parts)[:4000] or "[合并转发]"


def _parse_ark_element(ark: dict[str, Any]) -> tuple[str, list[LinkRef]]:
    raw_bytes = str(ark.get("bytesData") or "").strip()
    if not raw_bytes:
        return "[卡片消息]", []
    try:
        payload = json.loads(raw_bytes)
    except json.JSONDecodeError:
        return "[卡片消息]", _extract_urls(raw_bytes, source="ark")

    if not isinstance(payload, dict):
        return "[卡片消息]", []
    prompt = str(payload.get("prompt") or "").strip()
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    links: list[LinkRef] = []
    title_parts: list[str] = []

    for section in meta.values():
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or section.get("desc") or "").strip()
        jump_url = str(section.get("jumpUrl") or section.get("qqdocurl") or section.get("url") or "").strip()
        if title:
            title_parts.append(title)
        if jump_url.startswith(("http://", "https://")):
            links.append(LinkRef(url=jump_url, title=title or prompt, source="ark"))

    if not links:
        links = _extract_urls(raw_bytes, source="ark")

    label = title_parts[0] if title_parts else (prompt or "[卡片消息]")
    return f"[卡片: {label}]", links


def _extract_plain_text_from_elements(elements: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if isinstance(el.get("textElement"), dict):
            content = str(el["textElement"].get("content") or "")
            if content:
                parts.append(content)
        elif isinstance(el.get("faceElement"), dict):
            ft = str(el["faceElement"].get("faceText") or "").strip()
            parts.append(ft or f"[表情#{el['faceElement'].get('faceIndex', '')}]")
        elif isinstance(el.get("picElement"), dict):
            parts.append("[图片]")
        elif isinstance(el.get("marketFaceElement"), dict):
            parts.append(str(el["marketFaceElement"].get("faceName") or "[表情]"))
    return "".join(parts).strip()


def _detect_spam(
    group: GroupConfig,
    text: str,
    forward_summary: str,
    msg_type: str,
    sender_uin: str,
    media_refs: list[MediaRef],
    files: list[FileRef],
    recalled: bool,
) -> tuple[bool, str]:
    if recalled:
        return True, "recalled"
    if msg_type == "system":
        return True, "system_gray_tip"
    haystack = f"{text}\n{forward_summary}".lower()
    for kw in group.mute_keywords:
        token = kw.strip()
        if token and token.lower() in haystack:
            return True, f"mute_keyword:{token}"
    if sender_uin in ("", "0") and not text.strip() and not media_refs and not files and not forward_summary:
        return True, "empty_zero_uin"
    return False, ""


def _pick_qce_sender_name(raw: dict[str, Any]) -> str:
    for key in ("sendMemberName", "sendRemarkName", "sendNickName", "senderUin", "senderUid"):
        val = str(raw.get(key) or "").strip()
        if val and val != "0":
            return val
    return "未知成员"


def _extract_reply_context(
    reply_el: dict[str, Any],
    records: list[Any],
) -> tuple[str | None, int | None, str, str]:
    reply_seq = _safe_int(reply_el.get("replayMsgSeq"))
    reply_id = str(reply_el.get("replayMsgId") or "").strip()
    if reply_id in ("", "0"):
        reply_id = str(reply_el.get("sourceMsgIdInRecords") or "").strip()
    reply_id_out: str | None = reply_id if reply_id and reply_id != "0" else None

    elems_text = "".join(
        str(item.get("textElemContent") or "")
        for item in (reply_el.get("sourceMsgTextElems") or [])
        if isinstance(item, dict)
    ).strip()
    preview = elems_text or str(reply_el.get("sourceMsgText") or "").strip()
    reply_sender = ""

    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec_id = str(rec.get("msgId") or "").strip()
        rec_seq = _safe_int(rec.get("msgSeq"))
        if ((reply_id_out and rec_id == reply_id_out) or (reply_seq and rec_seq == reply_seq)
                or (len(records) == 1 and not reply_id_out and not reply_seq)):
            if not reply_id_out and rec_id:
                reply_id_out = rec_id
            reply_sender = _pick_qce_sender_name(rec)
            if not preview:
                preview = _extract_plain_text_from_elements(list(rec.get("elements") or []))
            break

    return reply_id_out, reply_seq, preview[:200], reply_sender


def normalize_qce_message(
    raw: dict[str, Any],
    group: GroupConfig,
    *,
    is_essence: bool = False,
    my_uin: str = "",
    my_nickname: str = "",
) -> NormalizedMessage:
    """Parse a raw QCE ``/api/messages/fetch`` dict into ``NormalizedMessage``."""
    msg_id = str(raw.get("msgId") or raw.get("id") or "")
    msg_seq = _safe_int(raw.get("msgSeq") or raw.get("seq"))
    ts_sec = _safe_int(raw.get("msgTime")) or 0
    timestamp = datetime.fromtimestamp(ts_sec, tz=SHANGHAI_TZ)

    sender_uid = str(raw.get("senderUid") or "")
    sender_uin = str(raw.get("senderUin") or "")
    sender_name = _pick_qce_sender_name(raw)
    clean_my_uin = str(my_uin or "").strip()
    clean_my_nick = str(my_nickname or "").strip()
    is_self = (raw.get("isSelf") is True) or (clean_my_uin not in ("", "0") and sender_uin == clean_my_uin)
    chat_name = str(raw.get("peerName") or group.name or group.chat_id)
    records = list(raw.get("records") or [])
    elements = [e for e in (raw.get("elements") or []) if isinstance(e, dict)]

    text_parts: list[str] = []
    media_refs: list[MediaRef] = []
    files: list[FileRef] = []
    ark_links: list[LinkRef] = []
    forward_summary = ""
    is_at_all = False
    mentions_me = False

    has_reply = False
    reply_to_id: str | None = None
    reply_to_seq: int | None = None
    reply_preview = ""
    reply_sender = ""
    seen_types: set[str] = set()

    for idx, el in enumerate(elements):
        if isinstance(el.get("textElement"), dict):
            te = el["textElement"]
            content = str(te.get("content") or "")
            if content:
                text_parts.append(content)
            at_type = _safe_int(te.get("atType"))
            if at_type == 1 or "@全体成员" in content:
                is_at_all = True
            elif at_type == 2 and not is_self:
                at_uin = str(te.get("atNtUin") or te.get("atUin") or "").strip()
                at_uid = str(te.get("atNtUid") or te.get("atUid") or "").strip()
                if clean_my_uin not in ("", "0") and (at_uin == clean_my_uin or at_uid == clean_my_uin):
                    mentions_me = True
                elif _text_mentions_name(content, clean_my_nick):
                    mentions_me = True
            seen_types.add("text")

        elif isinstance(el.get("replyElement"), dict):
            has_reply = True
            seen_types.add("reply")
            reply_to_id, reply_to_seq, reply_preview, reply_sender = _extract_reply_context(
                el["replyElement"], records
            )

        elif isinstance(el.get("picElement"), dict):
            pe = el["picElement"]
            seen_types.add("image")
            file_name = str(pe.get("fileName") or "")
            md5 = str(pe.get("md5HexStr") or pe.get("originImageMd5") or Path(file_name).stem).lower()
            thumb_map = pe.get("thumbPath") if isinstance(pe.get("thumbPath"), dict) else {}
            hint = str(pe.get("sourcePath") or thumb_map.get("720") or thumb_map.get("0") or "").strip() or None
            sub_type = _safe_int(pe.get("picSubType")) or 0
            kind = MediaKind.STICKER if sub_type == 1 else MediaKind.IMAGE
            emoji_mall = pe.get("emojiMall") if isinstance(pe.get("emojiMall"), dict) else {}
            media_refs.append(
                MediaRef(
                    media_id=f"{group.chat_id}_{msg_id}_{idx}",
                    kind=kind,
                    md5=md5,
                    file_name=file_name,
                    file_size=_safe_int(pe.get("fileSize")),
                    width=_safe_int(pe.get("picWidth")),
                    height=_safe_int(pe.get("picHeight")),
                    source_url=str(pe.get("originImageUrl") or "").strip() or None,
                    local_hint_path=hint,
                    emoji_id=str(emoji_mall.get("emojiId") or "") or None,
                    package_id=str(emoji_mall.get("packageId") or "") or None,
                    summary=str(pe.get("summary") or "").strip(),
                )
            )

        elif isinstance(el.get("marketFaceElement"), dict):
            mf = el["marketFaceElement"]
            seen_types.add("marketface")
            face_name = str(mf.get("faceName") or "").strip()
            emoji_id = str(mf.get("emojiId") or "").strip()
            pkg_id = str(mf.get("emojiPackageId") or "").strip()
            # Never pass dynamicFacePath (encrypted proprietary blob); staticFacePath (*_aio.png) is valid PNG.
            static_hint = str(mf.get("staticFacePath") or "").strip() or None
            media_refs.append(
                MediaRef(
                    media_id=f"{group.chat_id}_{msg_id}_{idx}",
                    kind=MediaKind.MARKETFACE,
                    md5=emoji_id.lower() if len(emoji_id) == 32 else "",
                    file_name=f"{emoji_id}_aio.png" if emoji_id else "",
                    width=_safe_int(mf.get("imageWidth")),
                    height=_safe_int(mf.get("imageHeight")),
                    source_url=_marketface_cdn_url(emoji_id),
                    local_hint_path=static_hint,
                    emoji_id=emoji_id or None,
                    package_id=pkg_id or None,
                    summary=face_name,
                )
            )
            if face_name:
                text_parts.append(face_name if face_name.startswith("[") else f"[{face_name}]")

        elif isinstance(el.get("multiForwardMsgElement"), dict):
            seen_types.add("forward")
            mf_el = el["multiForwardMsgElement"]
            forward_summary = _parse_forward_xml(str(mf_el.get("xmlContent") or ""))
            text_parts.append(f"[合并转发: {forward_summary}]")

        elif isinstance(el.get("arkElement"), dict):
            shared = _ark_forward(el["arkElement"])
            if shared:
                seen_types.add("forward")
                forward_summary = shared
                text_parts.append(f"[合并转发: {shared}]")
                continue
            seen_types.add("ark")
            ark_text, extracted = _parse_ark_element(el["arkElement"])
            text_parts.append(ark_text)
            ark_links.extend(extracted)

        elif isinstance(el.get("fileElement"), dict):
            seen_types.add("file")
            fe = el["fileElement"]
            fname = str(fe.get("fileName") or "未命名文件").strip()
            files.append(
                FileRef(
                    file_name=fname,
                    file_size=_safe_int(fe.get("fileSize")),
                    file_id=str(fe.get("fileUuid") or ""),
                    ext=Path(fname).suffix.lstrip(".").lower(),
                )
            )
            text_parts.append(f"[文件: {fname}]")

        elif isinstance(el.get("faceElement"), dict):
            seen_types.add("face")
            ft = str(el["faceElement"].get("faceText") or "").strip()
            if ft:
                text_parts.append(ft)

        elif isinstance(el.get("videoElement"), dict):
            seen_types.add("video")
            vname = str(el["videoElement"].get("fileName") or "视频").strip()
            text_parts.append(f"[视频: {vname}]")

        elif isinstance(el.get("pttElement"), dict):
            seen_types.add("audio")
            text_parts.append("[语音]")

        elif isinstance(el.get("grayTipElement"), dict):
            seen_types.add("system")
            gt = el["grayTipElement"]
            xml_c = (gt.get("xmlElement") or {}).get("content") if isinstance(gt.get("xmlElement"), dict) else ""
            json_gt = gt.get("jsonGrayTipElement") if isinstance(gt.get("jsonGrayTipElement"), dict) else {}
            snippet = str(xml_c or json_gt.get("recentAbstract") or "").strip()
            if snippet:
                text_parts.append(_TAG_STRIP_RE.sub("", snippet).strip())

    text = "".join(text_parts).strip()
    if not is_self and not mentions_me and _text_mentions_name(text, clean_my_nick):
        mentions_me = True
    links = _merge_links(_extract_urls(text, source="text"), ark_links)

    if has_reply:
        msg_type: Literal[
            "text", "image", "reply", "forward", "file", "video", "audio", "marketface", "ark", "system", "unknown"
        ] = "reply"
    elif "forward" in seen_types:
        msg_type = "forward"
    elif "file" in seen_types and "text" not in seen_types:
        msg_type = "file"
    elif "ark" in seen_types and "text" not in seen_types:
        msg_type = "ark"
    elif "system" in seen_types and len(seen_types) == 1:
        msg_type = "system"
    elif "video" in seen_types and "text" not in seen_types:
        msg_type = "video"
    elif "audio" in seen_types and "text" not in seen_types:
        msg_type = "audio"
    elif "marketface" in seen_types and "text" not in seen_types:
        msg_type = "marketface"
    elif "image" in seen_types and "text" not in seen_types:
        msg_type = "image"
    elif "text" in seen_types or "face" in seen_types or text:
        msg_type = "text"
    else:
        msg_type = "unknown"

    recalled = str(raw.get("recallTime") or "0") not in ("", "0")
    is_bot_or_spam, spam_reason = _detect_spam(
        group, text, forward_summary, msg_type, sender_uin, media_refs, files, recalled
    )

    forward_lines, forward_total = forward_preview(forward_summary)
    return NormalizedMessage(
        message_id=msg_id,
        msg_seq=msg_seq,
        chat_id=group.chat_id,
        chat_name=chat_name,
        profile=group.profile,
        timestamp=timestamp,
        sender_id=sender_uid,
        sender_uin=sender_uin,
        sender_name=sender_name,
        is_self=is_self,
        mentions_me=mentions_me,
        msg_type=msg_type,
        text=text,
        reply_to_id=reply_to_id,
        reply_to_seq=reply_to_seq,
        reply_preview=reply_preview,
        reply_sender=reply_sender,
        media_refs=media_refs,
        files=files,
        links=links,
        forward_summary=forward_summary,
        forward_lines=forward_lines,
        forward_total=forward_total,
        is_at_all=is_at_all,
        is_essence=is_essence,
        is_bot_or_spam=is_bot_or_spam,
        spam_reason=spam_reason,
        raw_source="qce",
    )


def normalize_essence_item(raw: dict[str, Any], group: GroupConfig) -> NormalizedMessage:
    """Convert a ``GET /api/groups/{code}/essence`` item into ``NormalizedMessage``."""
    seq = _safe_int(raw.get("msgSeq")) or 0
    ts_sec = _safe_int(raw.get("senderTime")) or _safe_int(raw.get("addDigestTime")) or 0
    timestamp = datetime.fromtimestamp(ts_sec, tz=SHANGHAI_TZ)
    sender_uin = str(raw.get("senderUin") or "")
    sender_name = str(raw.get("senderNick") or sender_uin or "未知成员").strip()
    msg_id = f"essence_{group.chat_id}_{seq}_{raw.get('msgRandom', '')}"

    text_parts: list[str] = []
    media_refs: list[MediaRef] = []
    links: list[LinkRef] = []

    for idx, item in enumerate(raw.get("content") or []):
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type") or "").lower()
        data = item.get("data") if isinstance(item.get("data"), dict) else {}
        if itype == "text":
            text_parts.append(str(data.get("text") or ""))
        elif itype == "image":
            url = str(data.get("url") or "").strip() or None
            media_refs.append(
                MediaRef(
                    media_id=f"{msg_id}_{idx}",
                    kind=MediaKind.IMAGE,
                    source_url=url,
                    file_name=Path(url.split("?")[0]).name if url else "",
                )
            )
        elif "share" in data or data.get("share_url") or data.get("share_title"):
            title = str(data.get("share_title") or data.get("share_summary") or "").strip()
            surl = str(data.get("share_url") or "").strip()
            if title:
                text_parts.append(f"[精华分享] {title}")
            if surl.startswith(("http://", "https://")):
                links.append(LinkRef(url=surl, title=title, source="essence"))

    text = " ".join(p.strip() for p in text_parts if p.strip())
    links = _merge_links(_extract_urls(text, source="essence"), links)

    return NormalizedMessage(
        message_id=msg_id,
        msg_seq=seq or None,
        chat_id=group.chat_id,
        chat_name=group.name,
        profile=group.profile,
        timestamp=timestamp,
        sender_id="",
        sender_uin=sender_uin,
        sender_name=sender_name,
        msg_type="text" if text else ("image" if media_refs else "unknown"),
        text=text,
        media_refs=media_refs,
        links=links,
        is_at_all="@全体成员" in text,
        is_essence=True,
        raw_source="qce",
    )


def normalize_qqdata_message(
    raw: dict[str, Any],
    group: GroupConfig,
    *,
    my_uin: str = "",
    my_nickname: str = "",
) -> NormalizedMessage:
    """Parse a ``qqdata get`` JSONL message into ``NormalizedMessage``."""
    msg_id = str(raw.get("message_id") or "")
    ts_str = str(raw.get("timestamp") or "")
    try:
        timestamp = datetime.fromisoformat(ts_str)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=SHANGHAI_TZ)
    except ValueError:
        timestamp = datetime.now(SHANGHAI_TZ)

    sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
    sender_uid = str(sender.get("uid") or "")
    sender_uin = str(sender.get("uin") or "")
    sender_name = str(sender.get("name") or "").strip()
    if not sender_name or sender_name == "0":
        sender_name = sender_uin if sender_uin and sender_uin != "0" else "未知成员"

    text = str(raw.get("text") or "").strip()
    raw_type = str(raw.get("type") or "text")
    allowed_types = {
        "text", "image", "reply", "forward", "file", "video", "audio", "marketface", "ark", "system", "unknown"
    }
    msg_type = raw_type if raw_type in allowed_types else "unknown"

    media_refs: list[MediaRef] = []
    files: list[FileRef] = []
    for idx, res in enumerate(raw.get("resources") or []):
        if not isinstance(res, dict):
            continue
        rtype = str(res.get("type") or "").lower()
        fname = str(res.get("file_name") or "").strip()
        fsize = _safe_int(res.get("file_size"))
        url = str(res.get("url") or "").strip() or None
        if rtype == "image":
            stem = Path(fname).stem.lower()
            md5 = stem if len(stem) == 32 else ""
            media_refs.append(
                MediaRef(
                    media_id=f"{group.chat_id}_{msg_id}_{idx}",
                    kind=MediaKind.IMAGE,
                    md5=md5,
                    file_name=fname,
                    file_size=fsize,
                    source_url=url,
                )
            )
        elif rtype == "file" and fname:
            files.append(
                FileRef(
                    file_name=fname,
                    file_size=fsize,
                    ext=Path(fname).suffix.lstrip(".").lower(),
                )
            )

    reply_to = raw.get("reply_to")
    reply_to_id = str(reply_to) if isinstance(reply_to, str) and reply_to else None
    reply_preview = ""
    if isinstance(reply_to, dict):
        reply_to_id = str(reply_to.get("message_id") or "") or None
        reply_preview = str(reply_to.get("text") or "")[:200]

    forward_summary = str(raw.get("forward_summary") or text) if msg_type == "forward" else ""
    forward_lines, forward_total = forward_preview(forward_summary)
    links = _extract_urls(text, source="text")
    is_bot_or_spam, spam_reason = _detect_spam(
        group, text, forward_summary, msg_type, sender_uin, media_refs, files, recalled=False
    )

    clean_my_uin = str(my_uin or "").strip()
    clean_my_nick = str(my_nickname or "").strip()
    is_self = (raw.get("is_self") is True) or (clean_my_uin not in ("", "0") and sender_uin == clean_my_uin)
    mentions_me = (not is_self) and _text_mentions_name(text, clean_my_nick)
    if not is_self and not mentions_me and clean_my_uin not in ("", "0"):
        raw_ats = raw.get("at_uins") or raw.get("mentions") or []
        if isinstance(raw_ats, list) and any(str(x).strip() == clean_my_uin for x in raw_ats):
            mentions_me = True

    return NormalizedMessage(
        message_id=msg_id,
        chat_id=group.chat_id,
        chat_name=str(raw.get("chat_name") or group.name),
        profile=group.profile,
        timestamp=timestamp,
        sender_id=sender_uid,
        sender_uin=sender_uin,
        sender_name=sender_name,
        is_self=is_self,
        mentions_me=mentions_me,
        msg_type=msg_type,  # type: ignore[arg-type]
        text=text,
        reply_to_id=reply_to_id,
        reply_preview=reply_preview,
        reply_sender=str(reply_to.get("sender_name") or "") if isinstance(reply_to, dict) else "",
        forward_summary=forward_summary,
        forward_lines=forward_lines,
        forward_total=forward_total,
        media_refs=media_refs,
        files=files,
        links=links,
        is_at_all="@全体成员" in text,
        is_bot_or_spam=is_bot_or_spam,
        spam_reason=spam_reason,
        raw_source="qqdata",
    )


def normalize_messages(
    raw_messages: Iterable[dict[str, Any]],
    group: GroupConfig,
    *,
    source: Literal["qce", "qqdata"] = "qce",
    my_uin: str = "",
    my_nickname: str = "",
) -> list[NormalizedMessage]:
    """Normalize a batch of raw messages and sort chronologically."""
    fn = normalize_qce_message if source == "qce" else normalize_qqdata_message
    normalized: list[NormalizedMessage] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        msg = fn(item, group, my_uin=my_uin, my_nickname=my_nickname)
        if msg.message_id:
            normalized.append(msg)

    # Also detect group-card @mentions using any self sender_name seen in this group.
    self_names = {
        m.sender_name.strip()
        for m in normalized
        if m.is_self and m.sender_name and m.sender_name.strip() not in ("", "未知成员", "0")
    }
    if my_nickname and my_nickname.strip():
        self_names.add(my_nickname.strip())
    if self_names:
        for m in normalized:
            if not m.is_self and not m.mentions_me:
                if any(_text_mentions_name(m.text, name) for name in self_names):
                    m.mentions_me = True

    normalized.sort(key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))
    return normalized
