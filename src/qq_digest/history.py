# -*- coding: utf-8 -*-
"""Local v4 SQLite history store, lossless HTML parser, search, omnibus, and shell refresher."""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Sequence

from .clustering import _compute_content_hash, cluster_entries, normalize_title, normalize_url
from .models import DailyDigest
from .paths import atomic_write_text
from .render._view import FUN_CATEGORY_LABELS, IMPORTANCE_LABELS, USEFUL_CATEGORY_LABELS, format_file_size

_DATED_HTML_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SIZE_SUFFIX_RE = re.compile(r"^(.*?)\s*·\s*(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB))$", re.I)
_VOID_HTML_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            starts.append(idx + 1)
    return starts


def _char_offset(starts: Sequence[int], lineno: int, col: int) -> int:
    if lineno <= 0 or lineno > len(starts):
        return 0
    return starts[lineno - 1] + col


def _attr_map(attrs: Sequence[tuple[str, str | None]]) -> dict[str, str]:
    return {k: (v or "") for k, v in attrs}


def _has_class(attr_dict: dict[str, str], cls_name: str) -> bool:
    return cls_name in attr_dict.get("class", "").split()


def _extract_img_srcs(html_text: str) -> list[str]:
    class _ImgParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.srcs: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "img":
                amap = _attr_map(attrs)
                self.srcs.append(amap.get("src", ""))

    p = _ImgParser()
    p.feed(html_text)
    p.close()
    return p.srcs


def _extract_card_parity(html_text: str) -> tuple[int, list[str], list[str]]:
    class _ParityParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.keys: list[str] = []
            self.imgs: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            amap = _attr_map(attrs)
            if tag == "article" and _has_class(amap, "card"):
                self.keys.append(amap.get("data-key", ""))
            elif tag == "img":
                self.imgs.append(amap.get("src", ""))

    p = _ParityParser()
    p.feed(html_text)
    p.close()
    return len(p.keys), p.keys, p.imgs


class _ChatTurnsParser(HTMLParser):
    """Parse .chat-room HTML into structured quote_turns without altering original HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.turns: list[dict[str, Any]] = []
        self._stack: list[tuple[str, dict[str, str]]] = []
        self._in_turn_depth: int | None = None
        self._current_turn: dict[str, Any] | None = None
        self._capture_target: str | None = None
        self._capture_depth: int | None = None
        self._buf: list[str] = []

    def _start_capture(self, target: str) -> None:
        self._capture_target = target
        self._capture_depth = len(self._stack)
        self._buf = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = _attr_map(attrs)
        if tag == "img" and self._current_turn is not None:
            src = amap.get("src", "")
            if src:
                self._current_turn["photos"].append({"src": src, "caption": amap.get("alt", "")})
        if tag in _VOID_HTML_TAGS:
            return
        self._stack.append((tag, amap))
        depth = len(self._stack)

        if tag == "div" and _has_class(amap, "turn") and self._in_turn_depth is None:
            self._in_turn_depth = depth
            self._current_turn = {
                "sender": "",
                "text": "",
                "timestamp": "",
                "is_self": _has_class(amap, "mine"),
                "is_reply": _has_class(amap, "reply"),
                "reply_sender": "",
                "reply_text": "",
                "photos": [],
            }
            return

        if self._current_turn is None:
            return

        if tag == "strong" and len(self._stack) >= 2 and _has_class(self._stack[-2][1], "speaker"):
            self._start_capture("sender")
        elif tag == "time" and len(self._stack) >= 2 and _has_class(self._stack[-2][1], "speaker"):
            self._start_capture("timestamp")
        elif tag == "div" and _has_class(amap, "bubble") and not self._current_turn["text"]:
            self._start_capture("text")
        elif tag == "div" and _has_class(amap, "chat-missing") and not self._current_turn["text"]:
            self._start_capture("text")

    def handle_data(self, data: str) -> None:
        if self._capture_target is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_HTML_TAGS:
            return
        depth = len(self._stack)
        if self._capture_target is not None and depth == self._capture_depth:
            val = "".join(self._buf).strip()
            if self._current_turn is not None:
                self._current_turn[self._capture_target] = val
            self._capture_target = None
            self._capture_depth = None
            self._buf = []

        if self._in_turn_depth is not None and depth == self._in_turn_depth:
            if self._current_turn is not None:
                self.turns.append(self._current_turn)
            self._current_turn = None
            self._in_turn_depth = None

        if self._stack:
            self._stack.pop()


def _parse_chat_turns(chat_room_html: str) -> list[dict[str, Any]]:
    if not chat_room_html:
        return []
    parser = _ChatTurnsParser()
    parser.feed(chat_room_html)
    parser.close()
    return parser.turns


class _DigestHTMLParser(HTMLParser):
    """Lossless stdlib HTMLParser for v3/v4 YYYY-MM-DD.html digest files."""

    def __init__(self, html_text: str, day: str) -> None:
        super().__init__(convert_charrefs=True)
        self.html_text = html_text
        self.starts = _line_starts(html_text)
        self.day = day

        self.cover_stamp = ""
        self.stats: dict[str, int] = {}
        self.error_groups: list[str] = []
        self.quiet_rows: list[dict[str, str]] = []
        self.amendments: list[dict[str, Any]] = []
        self.entries: list[dict[str, Any]] = []
        self.shared_chats: list[dict[str, Any]] = []

        self._stack: list[tuple[str, dict[str, str]]] = []
        self._capture: tuple[str, int, list[str]] | None = None

        # Active card state
        self._card_depth: int | None = None
        self._card: dict[str, Any] | None = None
        self._chat_room_depth: int | None = None
        self._chat_room_start: int = 0
        self._in_resources_depth: int | None = None
        self._in_actions_depth: int | None = None
        self._in_media_depth: int | None = None
        self._current_media: dict[str, Any] | None = None
        self._current_link_href: str | None = None

        # Active share-item state
        self._share_depth: int | None = None
        self._share: dict[str, Any] | None = None

        # Active amendment state
        self._amend_depth: int | None = None
        self._amend: dict[str, Any] | None = None

        # Active quiet row state
        self._in_quiet_table = False
        self._quiet_row: list[str] | None = None

        # Active error banner
        self._error_depth: int | None = None
        self._in_coverage = False

    def _begin_cap(self, key: str) -> None:
        self._capture = (key, len(self._stack), [])

    def _finish_cap(self) -> tuple[str, str] | None:
        if self._capture is None:
            return None
        key, _, buf = self._capture
        self._capture = None
        return key, "".join(buf).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = _attr_map(attrs)
        if tag == "img" and self._current_media is not None and self._chat_room_depth is None:
            if not self._current_media["src"]:
                self._current_media["src"] = amap.get("src", "")
            if not self._current_media["caption"]:
                self._current_media["caption"] = amap.get("alt", "")
        if tag in _VOID_HTML_TAGS:
            return
        self._stack.append((tag, amap))
        depth = len(self._stack)

        # Cover stamp & coverage
        if amap.get("id") == "cover-stamp":
            self._begin_cap("cover_stamp")
            return
        if tag == "div" and _has_class(amap, "coverage"):
            self._in_coverage = True
            return
        if self._in_coverage and tag == "span":
            self._begin_cap("coverage_span")
            return

        # Error banner
        if tag == "div" and _has_class(amap, "banner") and _has_class(amap, "error"):
            self._error_depth = depth
            return
        if self._error_depth is not None and tag == "div" and depth > self._error_depth + 1:
            self._begin_cap("error_group")
            return

        # Quiet table
        if tag == "table" and _has_class(amap, "quiet-table"):
            self._in_quiet_table = True
            return
        if self._in_quiet_table and tag == "tr":
            self._quiet_row = []
            return
        if self._quiet_row is not None and tag == "td":
            self._begin_cap("quiet_td")
            return

        # Amendments
        if tag == "article" and _has_class(amap, "amendment-item") and self._amend_depth is None:
            self._amend_depth = depth
            self._amend = {
                "status": amap.get("data-status", ""),
                "chat_name": "",
                "title": "",
                "summary": "",
                "deadline": "",
                "linked_entry_id": "",
            }
            return
        if self._amend is not None:
            if tag == "span" and _has_class(amap, "meta-group"):
                self._begin_cap("amend_group")
            elif tag == "strong" and len(self._stack) >= 2 and _has_class(self._stack[-2][1], "meta"):
                self._begin_cap("amend_title")
            elif tag == "a" and _has_class(amap, "amendment-jump"):
                self._amend["linked_entry_id"] = amap.get("href", "").lstrip("#")
            elif tag == "p" and _has_class(amap, "amendment-summary"):
                self._begin_cap("amend_summary")
            elif tag == "span" and _has_class(amap, "due"):
                self._begin_cap("amend_deadline")
            return

        # Shared chats
        if tag == "details" and _has_class(amap, "share-item") and self._share_depth is None:
            self._share_depth = depth
            self._share = {
                "day": self.day,
                "chat_id": amap.get("data-group", ""),
                "chat_name": "",
                "shared_by": "",
                "timestamp": "",
                "teaser": "",
                "stat_text": "",
                "quote_html": "",
            }
            return
        if self._share is not None:
            if tag == "div" and _has_class(amap, "chat-room") and self._chat_room_depth is None:
                self._chat_room_depth = depth
                self._chat_room_start = _char_offset(self.starts, *self.getpos())
                return
            if self._chat_room_depth is not None:
                return
            if tag == "span" and _has_class(amap, "share-meta"):
                self._begin_cap("share_meta")
            elif tag == "strong" and len(self._stack) >= 2 and self._stack[-2][0] == "summary":
                self._begin_cap("share_teaser")
            elif tag == "span" and _has_class(amap, "share-stat"):
                self._begin_cap("share_stat")
            return

        # Main Digest Cards
        if tag == "article" and _has_class(amap, "card") and self._card_depth is None:
            self._card_depth = depth
            kind = amap.get("data-kind") or ("useful" if _has_class(amap, "useful-card") else "fun")
            self._card = {
                "entry_key": amap.get("data-key", ""),
                "day": self.day,
                "anchor": amap.get("id", ""),
                "kind": kind,
                "category": amap.get("data-category", ""),
                "category_label": "",
                "importance": "reference",
                "importance_label": "参考",
                "is_notice": amap.get("data-notice") == "1",
                "needs_reply": amap.get("data-needs-reply") == "1",
                "chat_id": amap.get("data-group", ""),
                "chat_name": "",
                "timestamp_range": "",
                "title": "",
                "summary": "",
                "punchline": "",
                "deadline_text": "",
                "action_items": [],
                "files": [],
                "links": [],
                "media": [],
                "quote_turns": [],
                "quote_html": "",
                "source_message_ids": [],
            }
            return

        if self._card is None:
            return

        if tag == "div" and _has_class(amap, "chat-room") and self._chat_room_depth is None:
            self._chat_room_depth = depth
            self._chat_room_start = _char_offset(self.starts, *self.getpos())
            return
        if self._chat_room_depth is not None:
            return

        if tag == "b" and _has_class(amap, "level"):
            for imp in ("urgent", "important", "reference"):
                if _has_class(amap, imp):
                    self._card["importance"] = imp
                    break
            self._begin_cap("card_imp")
        elif tag == "span" and _has_class(amap, "category"):
            self._begin_cap("card_cat")
        elif tag == "span" and _has_class(amap, "meta-group"):
            self._begin_cap("card_group")
        elif tag == "time" and len(self._stack) >= 2 and _has_class(self._stack[-2][1], "meta"):
            self._begin_cap("card_time")
        elif tag == "h3":
            self._begin_cap("card_title")
        elif tag == "div" and _has_class(amap, "due"):
            self._begin_cap("card_due")
        elif tag == "p" and _has_class(amap, "card-summary"):
            self._begin_cap("card_summary")
        elif tag == "blockquote" and _has_class(amap, "punchline"):
            self._begin_cap("card_punchline")
        elif tag == "ul" and _has_class(amap, "actions"):
            self._in_actions_depth = depth
        elif self._in_actions_depth is not None and tag == "li":
            self._begin_cap("card_action")
        elif tag == "div" and _has_class(amap, "resources"):
            self._in_resources_depth = depth
        elif self._in_resources_depth is not None:
            if tag == "span" and _has_class(amap, "resource"):
                self._begin_cap("card_file")
            elif tag == "a" and _has_class(amap, "resource"):
                self._current_link_href = amap.get("href", "")
                self._begin_cap("card_link")
        elif tag == "figure" and _has_class(amap, "media-card"):
            self._in_media_depth = depth
            self._current_media = {"src": "", "caption": "", "is_animated": False}
        elif self._current_media is not None:
            if tag == "button" and _has_class(amap, "media-trigger"):
                self._current_media["src"] = amap.get("data-lightbox-src", "")
                self._current_media["caption"] = amap.get("data-lightbox-caption", "")
            elif tag == "span" and _has_class(amap, "gif-tag"):
                self._current_media["is_animated"] = True
            elif tag == "figcaption":
                self._begin_cap("media_caption")

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._capture[2].append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID_HTML_TAGS:
            return
        depth = len(self._stack)

        # Finish capture if at matching depth
        if self._capture is not None and depth == self._capture[1]:
            key, val = self._finish_cap()  # type: ignore[misc]
            if key == "cover_stamp":
                self.cover_stamp = val
            elif key == "coverage_span":
                nums = re.findall(r"\d+", val)
                if "监测群聊" in val and nums:
                    self.stats["monitored_groups"] = int(nums[0])
                elif "活跃群聊" in val and nums:
                    self.stats["active_groups"] = int(nums[0])
                elif "扫描消息" in val and nums:
                    self.stats["total_messages"] = int(nums[0])
            elif key == "error_group" and val:
                self.error_groups.append(val)
            elif key == "quiet_td" and self._quiet_row is not None:
                self._quiet_row.append(val)
            elif key == "amend_group" and self._amend is not None:
                self._amend["chat_name"] = val
            elif key == "amend_title" and self._amend is not None:
                self._amend["title"] = val
            elif key == "amend_summary" and self._amend is not None:
                self._amend["summary"] = val
            elif key == "amend_deadline" and self._amend is not None:
                self._amend["deadline"] = val
            elif key == "share_meta" and self._share is not None:
                # e.g. "群名 · 分享者 12-14 21:00"
                parts = [p.strip() for p in val.split("·", 1)]
                self._share["chat_name"] = parts[0] if parts else ""
                if len(parts) > 1:
                    m_ts = re.search(r"(\d{2}-\d{2}\s+\d{2}:\d{2}|\d{2}:\d{2})$", parts[1])
                    if m_ts:
                        self._share["timestamp"] = m_ts.group(1)
                        self._share["shared_by"] = parts[1][: m_ts.start()].strip()
                    else:
                        self._share["shared_by"] = parts[1]
            elif key == "share_teaser" and self._share is not None:
                self._share["teaser"] = val
            elif key == "share_stat" and self._share is not None:
                self._share["stat_text"] = val
            elif self._card is not None:
                if key == "card_imp":
                    self._card["importance_label"] = val
                elif key == "card_cat":
                    self._card["category_label"] = val
                elif key == "card_group":
                    self._card["chat_name"] = val
                elif key == "card_time":
                    self._card["timestamp_range"] = val
                elif key == "card_title":
                    self._card["title"] = val
                elif key == "card_due":
                    self._card["deadline_text"] = re.sub(r"^截止\s*", "", val).strip()
                elif key == "card_summary":
                    self._card["summary"] = val
                elif key == "card_punchline":
                    self._card["punchline"] = val
                elif key == "card_action" and val:
                    self._card["action_items"].append(val)
                elif key == "card_file" and val:
                    m_sz = _SIZE_SUFFIX_RE.match(val)
                    if m_sz:
                        fname, size_txt = m_sz.group(1).strip(), m_sz.group(2).strip()
                    else:
                        fname, size_txt = val, ""
                    self._card["files"].append({
                        "file_name": fname,
                        "size_text": size_txt,
                        "has_local_file": False,
                    })
                elif key == "card_link" and self._current_link_href:
                    self._card["links"].append({
                        "url": self._current_link_href,
                        "title": val or self._current_link_href,
                    })
                    self._current_link_href = None
                elif key == "media_caption" and self._current_media is not None and val:
                    self._current_media["caption"] = val

        # Close .chat-room outerHTML capture
        if self._chat_room_depth is not None and depth == self._chat_room_depth:
            pos = _char_offset(self.starts, *self.getpos())
            close_end = self.html_text.find(">", pos)
            end_idx = (close_end + 1) if close_end != -1 else (pos + len(f"</{tag}>"))
            raw_room = self.html_text[self._chat_room_start : end_idx]
            if self._card is not None:
                self._card["quote_html"] = raw_room
                self._card["quote_turns"] = _parse_chat_turns(raw_room)
            elif self._share is not None:
                self._share["quote_html"] = raw_room
            self._chat_room_depth = None
            self._chat_room_start = 0

        if self._in_media_depth is not None and depth == self._in_media_depth:
            if self._card is not None and self._current_media is not None and self._current_media["src"]:
                self._card["media"].append(self._current_media)
            self._current_media = None
            self._in_media_depth = None

        if self._in_resources_depth is not None and depth == self._in_resources_depth:
            self._in_resources_depth = None

        if self._in_actions_depth is not None and depth == self._in_actions_depth:
            self._in_actions_depth = None

        if self._card_depth is not None and depth == self._card_depth:
            if self._card is not None:
                if not self._card["entry_key"]:
                    seed = f"{self.day}:{self._card['kind']}:{self._card['anchor']}:{self._card['title']}"
                    self._card["entry_key"] = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
                self._card["content_hash"] = _compute_content_hash(self._card)
                self.entries.append(self._card)
            self._card = None
            self._card_depth = None

        if self._share_depth is not None and depth == self._share_depth:
            if self._share is not None:
                self.shared_chats.append(self._share)
            self._share = None
            self._share_depth = None

        if self._amend_depth is not None and depth == self._amend_depth:
            if self._amend is not None:
                self.amendments.append(self._amend)
            self._amend = None
            self._amend_depth = None

        if self._quiet_row is not None and tag == "tr":
            if len(self._quiet_row) >= 6:
                self.quiet_rows.append({
                    "chat_name": self._quiet_row[0],
                    "profile_label": self._quiet_row[1],
                    "raw_count": self._quiet_row[2],
                    "filtered_count": self._quiet_row[3],
                    "useful_fun": self._quiet_row[4],
                    "status_text": self._quiet_row[5],
                })
            self._quiet_row = None

        if self._in_quiet_table and tag == "table":
            self._in_quiet_table = False

        if self._error_depth is not None and depth == self._error_depth:
            self._error_depth = None

        if self._in_coverage and tag == "div":
            self._in_coverage = False

        if self._stack:
            self._stack.pop()


def _parse_digest_html(html_text: str, day: str) -> _DigestHTMLParser:
    parser = _DigestHTMLParser(html_text, day)
    parser.feed(html_text)
    parser.close()
    return parser


def _digest_to_records(digest: DailyDigest) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Convert a DailyDigest model into normalized entry & shared_chat dicts."""
    from .feedback import entry_key as compute_entry_key

    day = digest.digest_date
    entries: list[dict[str, Any]] = []
    seen_keys: dict[str, int] = {}

    for u in digest.useful_entries:
        ek = compute_entry_key(u, day)
        if ek in seen_keys:
            ek = compute_entry_key(u, day, disambiguate=True)
        seen_keys[ek] = 1
        media_list = []
        for mid in u.media_ids:
            rm = digest.media_map.get(mid)
            vlm = digest.vlm_annotations.get(mid)
            if rm and rm.asset_rel_path:
                media_list.append({
                    "src": rm.asset_rel_path,
                    "caption": (vlm.caption if vlm else "") or "",
                    "sha256": rm.sha256,
                    "is_animated": rm.is_animated,
                })
        rec = {
            "entry_key": ek,
            "day": day,
            "anchor": f"useful-{u.entry_id}",
            "kind": "useful",
            "category": u.category.value,
            "category_label": USEFUL_CATEGORY_LABELS.get(u.category, u.category.value),
            "importance": u.importance.value,
            "importance_label": IMPORTANCE_LABELS.get(u.importance, u.importance.value),
            "is_notice": bool(u.is_notice),
            "needs_reply": bool(u.needs_reply),
            "chat_id": u.chat_id,
            "chat_name": u.chat_name,
            "timestamp_range": u.timestamp_range,
            "title": u.title,
            "summary": u.summary,
            "punchline": "",
            "deadline_text": u.deadline_text or "",
            "action_items": list(u.action_items),
            "files": [
                {
                    "file_name": f.file_name,
                    "size_text": format_file_size(f.file_size),
                    "has_local_file": False,
                }
                for f in u.files
            ],
            "links": [{"url": lk.url, "title": lk.title or lk.url} for lk in u.links],
            "media": media_list,
            "quote_turns": [t.model_dump(mode="json") for t in u.quote_turns],
            "quote_html": "",
            "source_message_ids": list(u.source_message_ids),
        }
        rec["content_hash"] = _compute_content_hash(rec)
        entries.append(rec)

    for f in digest.fun_entries:
        ek = compute_entry_key(f, day)
        if ek in seen_keys:
            ek = compute_entry_key(f, day, disambiguate=True)
        seen_keys[ek] = 1
        media_list = []
        for mid in f.media_ids:
            rm = digest.media_map.get(mid)
            vlm = digest.vlm_annotations.get(mid)
            if rm and rm.asset_rel_path:
                media_list.append({
                    "src": rm.asset_rel_path,
                    "caption": (vlm.caption if vlm else "") or "",
                    "sha256": rm.sha256,
                    "is_animated": rm.is_animated,
                })
        rec = {
            "entry_key": ek,
            "day": day,
            "anchor": f"fun-{f.entry_id}",
            "kind": "fun",
            "category": f.category.value,
            "category_label": FUN_CATEGORY_LABELS.get(f.category, f.category.value),
            "importance": "reference",
            "importance_label": "参考",
            "is_notice": False,
            "needs_reply": False,
            "chat_id": f.chat_id,
            "chat_name": f.chat_name,
            "timestamp_range": f.timestamp_range,
            "title": f.title,
            "summary": f.summary,
            "punchline": f.punchline,
            "deadline_text": "",
            "action_items": [],
            "files": [],
            "links": [],
            "media": media_list,
            "quote_turns": [t.model_dump(mode="json") for t in f.quote_turns],
            "quote_html": "",
            "source_message_ids": list(f.source_message_ids),
        }
        rec["content_hash"] = _compute_content_hash(rec)
        entries.append(rec)

    shares: list[dict[str, Any]] = []
    for sc in digest.shared_chats:
        teaser = next((ln.text.strip() for ln in sc.lines if ln.text.strip()), "")[:85]
        shares.append({
            "day": day,
            "chat_id": sc.chat_id,
            "chat_name": sc.chat_name,
            "shared_by": sc.shared_by,
            "timestamp": sc.timestamp,
            "teaser": teaser or sc.title or "聊天记录分享",
            "stat_text": f"{len(sc.lines)} 条",
            "quote_html": "",
        })

    meta = {
        "stats": dict(digest.stats),
        "error_groups": [g.chat_name for g in digest.quiet_groups if g.status_label == "error"],
        "quiet_rows": [
            {
                "chat_name": g.chat_name,
                "profile_label": g.profile.value,
                "raw_count": str(g.raw_count),
                "filtered_count": str(g.filtered_bot_count + g.filtered_noise_count),
                "useful_fun": f"{g.useful_count} / {g.fun_count}",
                "status_text": g.one_liner or g.error_message or g.status_label,
            }
            for g in digest.quiet_groups
        ],
        "amendments": [a.model_dump(mode="json") for a in digest.notice_amendments],
        "cover_stamp": "",
    }
    return entries, shares, meta


class HistoryStore:
    """SQLite-backed v4 history index, topic clustering, search, resource center, and omnibus builder."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / "history.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        db.execute(
            "CREATE TABLE IF NOT EXISTS editions ("
            "day TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, indexed_at INTEGER, "
            "cover_stamp TEXT, stats_json TEXT, error_groups_json TEXT, quiet_rows_json TEXT, amendments_json TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS entries ("
            "entry_key TEXT PRIMARY KEY, day TEXT NOT NULL, seq_order INTEGER NOT NULL, "
            "anchor TEXT NOT NULL, kind TEXT NOT NULL, category TEXT, category_label TEXT, "
            "importance TEXT, importance_label TEXT, is_notice INTEGER, needs_reply INTEGER, "
            "chat_id TEXT, chat_name TEXT, timestamp_range TEXT, title TEXT, summary TEXT, "
            "punchline TEXT, deadline_text TEXT, content_hash TEXT, payload_json TEXT)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_entries_day ON entries(day, seq_order)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS shared_chats ("
            "id TEXT PRIMARY KEY, day TEXT NOT NULL, chat_id TEXT, chat_name TEXT, "
            "shared_by TEXT, timestamp TEXT, teaser TEXT, stat_text TEXT, quote_html TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS topic_tracking ("
            "topic_id TEXT PRIMARY KEY, title TEXT, status TEXT, followed_at INTEGER, "
            "updated_at INTEGER, last_seen_day TEXT, last_update_day TEXT, last_entry_count INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS topic_overrides ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, payload_json TEXT NOT NULL, created_at INTEGER NOT NULL)"
        )
        return db

    def _store_edition(
        self,
        day: str,
        entries: Sequence[dict[str, Any]],
        shares: Sequence[dict[str, Any]],
        meta: dict[str, Any],
        *,
        mtime_ns: int = 0,
        size: int = 0,
    ) -> None:
        now = _now_ms()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR REPLACE INTO editions "
                "(day, mtime_ns, size, indexed_at, cover_stamp, stats_json, error_groups_json, quiet_rows_json, amendments_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    day,
                    mtime_ns,
                    size,
                    now,
                    str(meta.get("cover_stamp") or ""),
                    json.dumps(meta.get("stats") or {}, ensure_ascii=False),
                    json.dumps(meta.get("error_groups") or [], ensure_ascii=False),
                    json.dumps(meta.get("quiet_rows") or [], ensure_ascii=False),
                    json.dumps(meta.get("amendments") or [], ensure_ascii=False),
                ),
            )
            db.execute("DELETE FROM entries WHERE day = ?", (day,))
            for idx, e in enumerate(entries):
                payload = {
                    "action_items": list(e.get("action_items") or ()),
                    "files": list(e.get("files") or ()),
                    "links": list(e.get("links") or ()),
                    "media": list(e.get("media") or ()),
                    "quote_turns": list(e.get("quote_turns") or ()),
                    "quote_html": str(e.get("quote_html") or ""),
                    "source_message_ids": list(e.get("source_message_ids") or ()),
                }
                db.execute(
                    "INSERT OR REPLACE INTO entries "
                    "(entry_key, day, seq_order, anchor, kind, category, category_label, "
                    "importance, importance_label, is_notice, needs_reply, chat_id, chat_name, "
                    "timestamp_range, title, summary, punchline, deadline_text, content_hash, payload_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(e["entry_key"]),
                        day,
                        idx,
                        str(e.get("anchor") or ""),
                        str(e.get("kind") or "useful"),
                        str(e.get("category") or ""),
                        str(e.get("category_label") or ""),
                        str(e.get("importance") or "reference"),
                        str(e.get("importance_label") or "参考"),
                        1 if e.get("is_notice") else 0,
                        1 if e.get("needs_reply") else 0,
                        str(e.get("chat_id") or ""),
                        str(e.get("chat_name") or ""),
                        str(e.get("timestamp_range") or ""),
                        str(e.get("title") or ""),
                        str(e.get("summary") or ""),
                        str(e.get("punchline") or ""),
                        str(e.get("deadline_text") or ""),
                        str(e.get("content_hash") or ""),
                        json.dumps(payload, ensure_ascii=False),
                    ),
                )
            db.execute("DELETE FROM shared_chats WHERE day = ?", (day,))
            for idx, sc in enumerate(shares):
                db.execute(
                    "INSERT OR REPLACE INTO shared_chats "
                    "(id, day, chat_id, chat_name, shared_by, timestamp, teaser, stat_text, quote_html) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"{day}:{idx}",
                        day,
                        str(sc.get("chat_id") or ""),
                        str(sc.get("chat_name") or ""),
                        str(sc.get("shared_by") or ""),
                        str(sc.get("timestamp") or ""),
                        str(sc.get("teaser") or ""),
                        str(sc.get("stat_text") or ""),
                        str(sc.get("quote_html") or ""),
                    ),
                )

    def index_html_file(self, html_path: Path) -> int:
        """Parse and index a single YYYY-MM-DD.html file."""
        day = html_path.stem
        if not _DATED_HTML_RE.fullmatch(day):
            raise ValueError(f"Expected YYYY-MM-DD.html filename, got {html_path.name}")
        st = html_path.stat()
        text = html_path.read_text(encoding="utf-8")
        parsed = _parse_digest_html(text, day)
        meta = {
            "cover_stamp": parsed.cover_stamp,
            "stats": parsed.stats,
            "error_groups": parsed.error_groups,
            "quiet_rows": parsed.quiet_rows,
            "amendments": parsed.amendments,
        }
        self._store_edition(
            day,
            parsed.entries,
            parsed.shared_chats,
            meta,
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
        )
        return len(parsed.entries)

    def index_digest(self, digest: DailyDigest, *, html_path: Path | None = None) -> None:
        """Index a compiled DailyDigest model (and merge quote_html/mtime if html_path is given)."""
        entries, shares, meta = _digest_to_records(digest)
        mtime_ns = 0
        size = 0
        if html_path is not None and html_path.is_file():
            st = html_path.stat()
            mtime_ns = st.st_mtime_ns
            size = st.st_size
            parsed = _parse_digest_html(html_path.read_text(encoding="utf-8"), digest.digest_date)
            html_by_key = {e["entry_key"]: e for e in parsed.entries}
            for e in entries:
                he = html_by_key.get(e["entry_key"])
                if he and he.get("quote_html"):
                    e["quote_html"] = he["quote_html"]
            if parsed.shared_chats:
                shares = parsed.shared_chats
            if parsed.cover_stamp:
                meta["cover_stamp"] = parsed.cover_stamp
        self._store_edition(digest.digest_date, entries, shares, meta, mtime_ns=mtime_ns, size=size)

    def sync_digests_dir(self, digests_dir: Path) -> dict[str, int]:
        """Idempotently sync all YYYY-MM-DD.html files whose mtime/size changed."""
        scanned = 0
        indexed = 0
        skipped = 0
        if not digests_dir.is_dir():
            return {"scanned": 0, "indexed": 0, "skipped": 0}

        existing: dict[str, tuple[int, int]] = {}
        if self.path.is_file():
            with closing(self._connect()) as db:
                for day, mtime_ns, size in db.execute("SELECT day, mtime_ns, size FROM editions"):
                    existing[str(day)] = (int(mtime_ns or 0), int(size or 0))

        for path in sorted(digests_dir.glob("????-??-??.html")):
            if not _DATED_HTML_RE.fullmatch(path.stem):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            scanned += 1
            prev = existing.get(path.stem)
            if prev is not None and prev == (st.st_mtime_ns, st.st_size):
                skipped += 1
                continue
            self.index_html_file(path)
            indexed += 1
        return {"scanned": scanned, "indexed": indexed, "skipped": skipped}

    def list_days(self) -> list[str]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            return [str(r[0]) for r in db.execute("SELECT day FROM editions ORDER BY day")]

    def get_edition(self, day: str) -> dict[str, Any] | None:
        if not self.path.is_file():
            return None
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT day, mtime_ns, size, indexed_at, cover_stamp, stats_json, "
                "error_groups_json, quiet_rows_json, amendments_json FROM editions WHERE day = ?",
                (day,),
            ).fetchone()
            if not row:
                return None
            counts = dict(
                db.execute(
                    "SELECT kind, COUNT(*) FROM entries WHERE day = ? GROUP BY kind", (day,)
                ).fetchall()
            )
        return {
            "day": row[0],
            "mtime_ns": row[1],
            "size": row[2],
            "indexed_at": row[3],
            "cover_stamp": row[4] or "",
            "stats": json.loads(row[5] or "{}"),
            "error_groups": json.loads(row[6] or "[]"),
            "quiet_rows": json.loads(row[7] or "[]"),
            "amendments": json.loads(row[8] or "[]"),
            "useful_count": int(counts.get("useful", 0)),
            "fun_count": int(counts.get("fun", 0)),
        }

    def get_entries(
        self,
        days: Sequence[str] | None = None,
        *,
        kind: str | None = None,
        group: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if days is not None:
            day_list = [str(d) for d in days if d]
            if not day_list:
                return []
            clauses.append(f"day IN ({','.join('?' for _ in day_list)})")
            params.extend(day_list)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if group:
            clauses.append("(chat_id = ? OR chat_name = ?)")
            params.extend([group, group])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT entry_key, day, anchor, kind, category, category_label, importance, "
            "importance_label, is_notice, needs_reply, chat_id, chat_name, timestamp_range, "
            "title, summary, punchline, deadline_text, content_hash, payload_json "
            f"FROM entries {where} ORDER BY day ASC, seq_order ASC"
        )
        with closing(self._connect()) as db:
            rows = db.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            payload = json.loads(r[18] or "{}")
            results.append({
                "entry_key": r[0],
                "day": r[1],
                "anchor": r[2],
                "kind": r[3],
                "category": r[4] or "",
                "category_label": r[5] or "",
                "importance": r[6] or "reference",
                "importance_label": r[7] or "参考",
                "is_notice": bool(r[8]),
                "needs_reply": bool(r[9]),
                "chat_id": r[10] or "",
                "chat_name": r[11] or "",
                "timestamp_range": r[12] or "",
                "title": r[13] or "",
                "summary": r[14] or "",
                "punchline": r[15] or "",
                "deadline_text": r[16] or "",
                "content_hash": r[17] or "",
                "action_items": payload.get("action_items", []),
                "files": payload.get("files", []),
                "links": payload.get("links", []),
                "media": payload.get("media", []),
                "quote_turns": payload.get("quote_turns", []),
                "quote_html": payload.get("quote_html", ""),
                "source_message_ids": payload.get("source_message_ids", []),
            })
        return results

    def get_shared_chats(
        self,
        days: Sequence[str] | None = None,
        *,
        group: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if days is not None:
            day_list = [str(d) for d in days if d]
            if not day_list:
                return []
            clauses.append(f"day IN ({','.join('?' for _ in day_list)})")
            params.extend(day_list)
        if group:
            clauses.append("(chat_id = ? OR chat_name = ?)")
            params.extend([group, group])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT id, day, chat_id, chat_name, shared_by, timestamp, teaser, stat_text, quote_html "
            f"FROM shared_chats {where} ORDER BY day DESC, id ASC"
        )
        with closing(self._connect()) as db:
            rows = db.execute(sql, params).fetchall()
        return [
            {
                "id": r[0],
                "day": r[1],
                "chat_id": r[2] or "",
                "chat_name": r[3] or "",
                "shared_by": r[4] or "",
                "timestamp": r[5] or "",
                "teaser": r[6] or "",
                "stat_text": r[7] or "",
                "quote_html": r[8] or "",
            }
            for r in rows
        ]

    # ---- Tracking & Overrides ----

    def get_tracking_map(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT topic_id, title, status, followed_at, updated_at, "
                "last_seen_day, last_update_day, last_entry_count FROM topic_tracking"
            ).fetchall()
        return {
            str(r[0]): {
                "topic_id": str(r[0]),
                "title": str(r[1] or ""),
                "status": str(r[2] or "tracking"),
                "followed_at": int(r[3] or 0),
                "updated_at": int(r[4] or 0),
                "last_seen_day": str(r[5] or ""),
                "last_update_day": str(r[6] or ""),
                "last_entry_count": int(r[7] or 0),
            }
            for r in rows
        }

    def set_topic_tracking(
        self,
        topic_id: str,
        action: str,
        *,
        title: str = "",
        last_seen_day: str = "",
        last_update_day: str = "",
        last_entry_count: int = 0,
    ) -> dict[str, Any]:
        tid = (topic_id or "").strip()
        if not tid:
            raise ValueError("topic_id is required")
        if action not in {"follow", "unfollow", "end"}:
            raise ValueError(f"Unsupported tracking action: {action!r}")

        now = _now_ms()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action == "unfollow":
                db.execute("DELETE FROM topic_tracking WHERE topic_id = ?", (tid,))
                return {"topic_id": tid, "status": "none", "followed_at": 0}
            status = "tracking" if action == "follow" else "ended"
            existing = db.execute(
                "SELECT title, followed_at, last_seen_day, last_update_day, last_entry_count "
                "FROM topic_tracking WHERE topic_id = ?",
                (tid,),
            ).fetchone()
            followed_at = int(existing[1]) if (existing and existing[1]) else now
            eff_title = title or (str(existing[0]) if existing else tid)
            eff_seen = last_seen_day or (str(existing[2]) if existing else "")
            eff_upd = last_update_day or (str(existing[3]) if existing else "")
            eff_cnt = last_entry_count or (int(existing[4]) if existing else 0)
            db.execute(
                "INSERT OR REPLACE INTO topic_tracking "
                "(topic_id, title, status, followed_at, updated_at, last_seen_day, last_update_day, last_entry_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, eff_title, status, followed_at, now, eff_seen, eff_upd, eff_cnt),
            )
            return {
                "topic_id": tid,
                "title": eff_title,
                "status": status,
                "followed_at": followed_at,
                "updated_at": now,
                "last_seen_day": eff_seen,
                "last_update_day": eff_upd,
                "last_entry_count": eff_cnt,
            }

    def list_overrides(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, action, payload_json, created_at FROM topic_overrides ORDER BY id ASC"
            ).fetchall()
        return [
            {
                "id": int(r[0]),
                "action": str(r[1]),
                "payload": json.loads(r[2] or "{}"),
                "created_at": int(r[3] or 0),
            }
            for r in rows
        ]

    def add_override(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in {"split", "merge", "reset"}:
            raise ValueError(f"Unsupported override action: {action!r}")
        now = _now_ms()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if act == "reset":
                tid = str(payload.get("topic_id") or payload.get("from_topic_id") or "").strip()
                if tid:
                    all_rows = db.execute("SELECT id, payload_json FROM topic_overrides").fetchall()
                    for rid, raw_p in all_rows:
                        p = json.loads(raw_p or "{}")
                        if tid in {p.get("topic_id"), p.get("from_topic_id"), p.get("target_topic_id"), p.get("source_topic_id")}:
                            db.execute("DELETE FROM topic_overrides WHERE id = ?", (rid,))
                else:
                    db.execute("DELETE FROM topic_overrides")
                return {"action": "reset", "ok": True}

            cur = db.execute(
                "INSERT INTO topic_overrides (action, payload_json, created_at) VALUES (?, ?, ?)",
                (act, json.dumps(payload, ensure_ascii=False), now),
            )
            return {
                "id": int(cur.lastrowid or 0),
                "action": act,
                "payload": dict(payload),
                "created_at": now,
            }

    # ---- Clustered Views, Search, Resources, Omnibus ----

    def get_clustered_day(self, day: str) -> dict[str, Any]:
        entries = self.get_entries(days=[day])
        all_days = self.list_days()
        prior_days = [d for d in all_days if d < day]
        prior_entries = self.get_entries(days=prior_days) if prior_days else []
        clusters = cluster_entries(
            entries,
            overrides=self.list_overrides(),
            tracking_map=self.get_tracking_map(),
            reference_day=day,
            prior_days_entries=prior_entries,
        )
        useful = [c for c in clusters if c["kind"] == "useful"]
        fun = [c for c in clusters if c["kind"] == "fun"]
        raw_useful = sum(1 for e in entries if e["kind"] == "useful")
        raw_fun = sum(1 for e in entries if e["kind"] == "fun")
        return {
            "day": day,
            "useful": useful,
            "fun": fun,
            "stats": {
                "raw_useful": raw_useful,
                "clustered_useful": len(useful),
                "raw_fun": raw_fun,
                "clustered_fun": len(fun),
                "dedup_saved": (raw_useful + raw_fun) - (len(useful) + len(fun)),
            },
        }

    def get_clustered_range(
        self,
        start_day: str,
        end_day: str,
        *,
        days_subset: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        all_days = self.list_days()
        if days_subset is not None:
            target_days = sorted({d for d in days_subset if d in set(all_days)})
        else:
            target_days = [d for d in all_days if (not start_day or d >= start_day) and (not end_day or d <= end_day)]
        entries = self.get_entries(days=target_days)
        ref_day = target_days[-1] if target_days else ""
        prior_days = [d for d in all_days if target_days and d < target_days[0]]
        prior_entries = self.get_entries(days=prior_days) if prior_days else []
        clusters = cluster_entries(
            entries,
            overrides=self.list_overrides(),
            tracking_map=self.get_tracking_map(),
            reference_day=ref_day,
            prior_days_entries=prior_entries,
        )
        useful = [c for c in clusters if c["kind"] == "useful"]
        fun = [c for c in clusters if c["kind"] == "fun"]
        raw_useful = sum(1 for e in entries if e["kind"] == "useful")
        raw_fun = sum(1 for e in entries if e["kind"] == "fun")
        return {
            "days": target_days,
            "start_day": target_days[0] if target_days else start_day,
            "end_day": target_days[-1] if target_days else end_day,
            "useful": useful,
            "fun": fun,
            "stats": {
                "raw_useful": raw_useful,
                "clustered_useful": len(useful),
                "raw_fun": raw_fun,
                "clustered_fun": len(fun),
                "dedup_saved": (raw_useful + raw_fun) - (len(useful) + len(fun)),
            },
        }

    def query_resources(
        self,
        *,
        resource_type: str = "all",
        group: str = "",
        start_day: str = "",
        end_day: str = "",
        q: str = "",
        sort: str = "time",
    ) -> dict[str, Any]:
        days = [
            d for d in self.list_days()
            if (not start_day or d >= start_day) and (not end_day or d <= end_day)
        ]
        entries = self.get_entries(days=days, group=group or None)
        shares = self.get_shared_chats(days=days, group=group or None)

        all_items: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str]] = set()

        for e in entries:
            for f in e.get("files") or ():
                fname = str(f.get("file_name") or "").strip()
                if not fname:
                    continue
                k = ("file", fname, e["day"])
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                all_items.append({
                    "id": f"file:{e['entry_key']}:{fname}",
                    "type": "file",
                    "title": fname,
                    "size_text": str(f.get("size_text") or ""),
                    "has_local_file": bool(f.get("has_local_file", False)),
                    "url": "",
                    "media_src": "",
                    "day": e["day"],
                    "chat_id": e["chat_id"],
                    "chat_name": e["chat_name"],
                    "anchor": e["anchor"],
                    "entry_key": e["entry_key"],
                    "entry_title": e["title"],
                    "quote_html": e.get("quote_html", ""),
                })
            for lk in e.get("links") or ():
                url = str(lk.get("url") or "").strip()
                if not url:
                    continue
                norm_u = normalize_url(url) or url
                k = ("link", norm_u, e["day"])
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                all_items.append({
                    "id": f"link:{e['entry_key']}:{norm_u[:32]}",
                    "type": "link",
                    "title": str(lk.get("title") or url),
                    "size_text": "",
                    "has_local_file": False,
                    "url": url,
                    "media_src": "",
                    "day": e["day"],
                    "chat_id": e["chat_id"],
                    "chat_name": e["chat_name"],
                    "anchor": e["anchor"],
                    "entry_key": e["entry_key"],
                    "entry_title": e["title"],
                    "quote_html": e.get("quote_html", ""),
                })
            for m in e.get("media") or ():
                src = str(m.get("src") or "").strip()
                if not src:
                    continue
                k = ("image", src, e["day"])
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                all_items.append({
                    "id": f"image:{e['entry_key']}:{src}",
                    "type": "image",
                    "title": str(m.get("caption") or e["title"] or "图片"),
                    "size_text": "",
                    "has_local_file": True,
                    "url": "",
                    "media_src": src,
                    "day": e["day"],
                    "chat_id": e["chat_id"],
                    "chat_name": e["chat_name"],
                    "anchor": e["anchor"],
                    "entry_key": e["entry_key"],
                    "entry_title": e["title"],
                    "quote_html": e.get("quote_html", ""),
                })

        for sc in shares:
            all_items.append({
                "id": f"forward:{sc['id']}",
                "type": "forward",
                "title": sc["teaser"] or "聊天记录分享",
                "size_text": sc["stat_text"],
                "has_local_file": False,
                "url": "",
                "media_src": "",
                "day": sc["day"],
                "chat_id": sc["chat_id"],
                "chat_name": sc["chat_name"],
                "anchor": "shared-chats",
                "entry_key": "",
                "entry_title": f"{sc['chat_name']} · {sc['shared_by']}",
                "quote_html": sc["quote_html"],
            })

        # Filter by search query before counting type facets
        q_low = (q or "").strip().lower()
        if q_low:
            all_items = [
                it for it in all_items
                if q_low in f"{it['title']} {it['url']} {it['chat_name']} {it['entry_title']}".lower()
            ]

        counts = {
            "all": len(all_items),
            "file": sum(1 for it in all_items if it["type"] == "file"),
            "link": sum(1 for it in all_items if it["type"] == "link"),
            "image": sum(1 for it in all_items if it["type"] == "image"),
            "forward": sum(1 for it in all_items if it["type"] == "forward"),
        }
        groups_facet = sorted({(it["chat_id"], it["chat_name"]) for it in all_items if it["chat_name"]}, key=lambda x: x[1])
        days_facet = sorted({it["day"] for it in all_items if it["day"]}, reverse=True)

        filtered = all_items if resource_type == "all" else [it for it in all_items if it["type"] == resource_type]
        if sort == "count":
            filtered.sort(key=lambda it: (it["type"], -len(it["title"]), it["day"]), reverse=False)
        else:
            filtered.sort(key=lambda it: (it["day"], it["id"]), reverse=True)

        _TYPE_LABELS = {"file": "文件", "link": "链接", "image": "图片", "forward": "合并转发"}
        for it in filtered:
            it["resource_id"] = it["id"]
            it["type_label"] = _TYPE_LABELS.get(it["type"], it["type"])
            it["summary"] = it["entry_title"]
            it["occurrences"] = [{"day": it["day"], "chat_name": it["chat_name"], "anchor": it["anchor"]}]

        return {
            "items": filtered,
            "counts": counts,
            "facets": {
                "groups": [{"chat_id": gid, "chat_name": gname} for gid, gname in groups_facet],
                "days": days_facet,
            },
        }

    def _resolve_scope_days(self, scope: str, current_day: str, start_day: str, end_day: str) -> list[str]:
        all_days = self.list_days()
        if not all_days:
            return []
        ref = current_day if current_day in all_days else all_days[-1]
        if scope == "current":
            return [ref]
        if scope == "3d":
            idx = all_days.index(ref)
            return all_days[max(0, idx - 2) : idx + 1]
        if scope == "7d":
            idx = all_days.index(ref)
            return all_days[max(0, idx - 6) : idx + 1]
        if scope == "30d":
            idx = all_days.index(ref)
            return all_days[max(0, idx - 29) : idx + 1]
        if scope == "custom":
            return [d for d in all_days if (not start_day or d >= start_day) and (not end_day or d <= end_day)]
        return all_days

    def search(
        self,
        *,
        q: str,
        scope: str = "current",
        current_day: str = "",
        start_day: str = "",
        end_day: str = "",
        item_type: str = "all",
        view: str = "topic",
        group: str = "",
    ) -> dict[str, Any]:
        query = (q or "").strip()
        days = self._resolve_scope_days(scope, current_day, start_day, end_day)
        entries = self.get_entries(days=days, group=group or None)
        q_low = query.lower()

        matched: list[dict[str, Any]] = []
        for e in entries:
            if item_type == "file" and not e.get("files"):
                continue
            if item_type == "link" and not e.get("links"):
                continue
            if item_type == "image" and not e.get("media"):
                continue
            if item_type == "quote" and not e.get("quote_turns"):
                continue

            if not q_low:
                matched.append(e)
                continue

            haystack_parts = [e["title"], e["summary"], e["punchline"], e["chat_name"], e["deadline_text"]]
            if item_type in {"all", "topic", "quote"}:
                for t in e.get("quote_turns") or ():
                    haystack_parts.append(f"{t.get('sender', '')} {t.get('text', '')}")
            if item_type in {"all", "file"}:
                for f in e.get("files") or ():
                    haystack_parts.append(str(f.get("file_name") or ""))
            if item_type in {"all", "link"}:
                for lk in e.get("links") or ():
                    haystack_parts.append(f"{lk.get('title', '')} {lk.get('url', '')}")
            if item_type in {"all", "image"}:
                for m in e.get("media") or ():
                    haystack_parts.append(str(m.get("caption") or ""))

            if q_low in " ".join(haystack_parts).lower():
                matched.append(e)

        clusters = cluster_entries(
            matched,
            overrides=self.list_overrides(),
            tracking_map=self.get_tracking_map(),
            reference_day=days[-1] if days else "",
        )
        groups_matched = sorted({e["chat_name"] for e in matched if e["chat_name"]})
        if view == "time":
            timeline = sorted(matched, key=lambda e: (e["day"], e["timestamp_range"]), reverse=True)
        else:
            timeline = []
        return {
            "query": query,
            "scope": scope,
            "days": days,
            "view": view,
            "item_type": item_type,
            "clusters": clusters,
            "topics": clusters,
            "timeline": timeline,
            "summary": {
                "topic_count": len(clusters),
                "record_count": len(matched),
                "group_count": len(groups_matched),
            },
        }

    def build_omnibus(
        self,
        *,
        preset: str = "3d",
        current_day: str = "",
        start_day: str = "",
        end_day: str = "",
        read_days: Sequence[str] = (),
        todos: Sequence[dict[str, Any]] = (),
        triage_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        all_days = self.list_days()
        read_set = set(read_days)
        if preset == "today":
            target_days = [current_day] if current_day in all_days else (all_days[-1:] if all_days else [])
        elif preset == "unread":
            target_days = [d for d in all_days if d not in read_set]
        elif preset in {"3d", "7d", "custom"}:
            target_days = self._resolve_scope_days(preset, current_day, start_day, end_day)
        else:
            target_days = self._resolve_scope_days("3d", current_day, start_day, end_day)

        missing_days: list[str] = []
        if len(target_days) >= 2 and preset != "unread":
            d_cur = date.fromisoformat(target_days[0])
            d_end = date.fromisoformat(target_days[-1])
            target_set = set(target_days)
            while d_cur <= d_end:
                iso = d_cur.isoformat()
                if iso not in target_set:
                    missing_days.append(iso)
                d_cur += timedelta(days=1)

        incomplete_days: list[str] = []
        for d in target_days:
            ed = self.get_edition(d)
            if ed and ed.get("error_groups"):
                incomplete_days.append(d)

        clustered = self.get_clustered_range(
            target_days[0] if target_days else start_day,
            target_days[-1] if target_days else end_day,
            days_subset=target_days,
        )
        useful_clusters = clustered["useful"]
        fun_clusters = clustered["fun"]
        all_clusters = useful_clusters + fun_clusters

        tracked_updates = [
            c for c in all_clusters
            if c["tracking"]["status"] == "tracking"
        ]
        highlights = [c for c in useful_clusters if c["is_notice"] or c["importance"] == "urgent"][:6]
        if not highlights:
            highlights = useful_clusters[:5]

        t_map = triage_map or {}
        pending_inbox = [
            c for c in useful_clusters
            if (c["is_notice"] or c["needs_reply"]) and t_map.get(c["primary_entry_key"]) not in {"confirmed", "dismissed"}
        ]
        all_groups = sorted({g for c in all_clusters for g in c["groups"]})

        notices_active = [
            c for c in useful_clusters
            if c["is_notice"] and t_map.get(c["primary_entry_key"]) not in {"confirmed", "dismissed"}
        ]
        notices_collapsed = [
            c for c in useful_clusters
            if c["is_notice"] and t_map.get(c["primary_entry_key"]) in {"confirmed", "dismissed"}
        ]
        unread_days = [d for d in target_days if d not in read_set]
        _PRESET_LABELS = {
            "today": "今日合刊",
            "3d": "三日合刊",
            "7d": "七日合刊",
            "unread": "未读合刊",
            "custom": "自定义合刊",
        }
        short_label = _PRESET_LABELS.get(preset, "多日合刊")
        s_day = target_days[0] if target_days else ""
        e_day = target_days[-1] if target_days else ""
        omni_title = f"{s_day} — {e_day} · {short_label}" if s_day and e_day and s_day != e_day else (f"{s_day} · {short_label}" if s_day else short_label)

        return {
            "preset": preset,
            "title": omni_title,
            "short_label": short_label,
            "days": target_days,
            "start_day": s_day,
            "end_day": e_day,
            "unread_days": unread_days,
            "missing_days": missing_days,
            "incomplete_days": incomplete_days,
            "stats": {
                "day_count": len(target_days),
                "group_count": len(all_groups),
                "topic_count": len(all_clusters),
                "useful_count": len(useful_clusters),
                "fun_count": len(fun_clusters),
                "dedup_saved": clustered["stats"]["dedup_saved"],
            },
            "highlights": highlights,
            "tracked_updates": tracked_updates,
            "notices_active": notices_active,
            "notices_collapsed": notices_collapsed,
            "pending_inbox_count": len(pending_inbox),
            "todos_count": len(todos),
            "useful": useful_clusters,
            "fun": fun_clusters,
            "shared_chats": self.get_shared_chats(days=target_days),
        }

    def list_topics(
        self,
        *,
        filter_mode: str = "all",
        current_day: str = "",
    ) -> dict[str, Any]:
        all_days = self.list_days()
        ref_day = current_day or (all_days[-1] if all_days else "")
        entries = self.get_entries(days=all_days)
        t_map = self.get_tracking_map()
        clusters = cluster_entries(
            entries,
            overrides=self.list_overrides(),
            tracking_map=t_map,
            reference_day=ref_day,
        )
        tracked = [c for c in clusters if c["tracking"]["status"] in {"tracking", "ended"}]
        if filter_mode == "tracking":
            items = [c for c in tracked if c["tracking"]["status"] == "tracking"]
        elif filter_mode == "updated":
            items = [c for c in tracked if c["tracking"]["display_state"] == "updated"]
        elif filter_mode == "ended":
            items = [c for c in tracked if c["tracking"]["status"] == "ended"]
        else:
            items = tracked if tracked else clusters

        for c in items:
            tr = t_map.get(c["topic_id"], {})
            c["status"] = c["tracking"]["status"]
            c["display_state"] = c["tracking"]["display_state"]
            c["last_seen_day"] = str(tr.get("last_seen_day") or "")
            c["last_update_day"] = str(tr.get("last_update_day") or c["last_day"])
            c["latest_summary"] = c["composite_summary"]

        return {
            "filter": filter_mode,
            "current_day": ref_day,
            "items": items,
            "topics": items,
            "counts": {
                "all": len(tracked),
                "tracking": sum(1 for c in tracked if c["tracking"]["status"] == "tracking"),
                "updated": sum(1 for c in tracked if c["tracking"]["display_state"] == "updated"),
                "ended": sum(1 for c in tracked if c["tracking"]["status"] == "ended"),
            },
        }


def _extract_tag_block(html_text: str, start_marker: str, open_tag: str, close_tag: str) -> tuple[int, int] | None:
    pos = html_text.find(start_marker)
    if pos == -1:
        return None
    open_idx = html_text.rfind(open_tag, 0, pos + len(start_marker))
    if open_idx == -1:
        return None
    depth = 0
    cursor = open_idx
    while cursor < len(html_text):
        next_open = html_text.find(open_tag, cursor)
        next_close = html_text.find(close_tag, cursor)
        if next_close == -1:
            return None
        if next_open != -1 and next_open < next_close:
            depth += 1
            cursor = next_open + len(open_tag)
        else:
            depth -= 1
            end_idx = next_close + len(close_tag)
            if depth <= 0:
                return open_idx, end_idx
            cursor = end_idx
    return None


def _render_style_block(templates_dir: Path, orig_style: str) -> str:
    reader_css = (templates_dir / "reader.css").read_text(encoding="utf-8")
    chat_css = (templates_dir / "chat.css").read_text(encoding="utf-8")
    court_css = (templates_dir / "court.css").read_text(encoding="utf-8")
    art_lines: list[str] = []
    for cls in (".sky-day", ".sky-night", ".chat-avatar"):
        m = re.search(rf"({re.escape(cls)}\s*\{{[^}}]+\}})", orig_style)
        if m:
            art_lines.append("    " + m.group(1))
    art_block = "\n".join(art_lines)
    return f"<style>\n{reader_css}\n{art_block}\n{chat_css}\n{court_css}\n  </style>"


def _render_script_block(templates_dir: Path) -> str:
    parts: list[str] = []
    for name in ("calendar.js", "feedback.js", "reader.js", "v4_workspace.js"):
        fpath = templates_dir / name
        if fpath.is_file():
            parts.append(fpath.read_text(encoding="utf-8"))
    joined = "\n".join(parts)
    return f"<script>\n{joined}\n  </script>"


def _expand_tpl_icons(block: str) -> str:
    return re.sub(
        r"\{\{\s*icon\('([^']+)'(?:,\s*'([^']+)')?\)\s*\}\}",
        lambda m: f'<svg class="icon {m.group(2) or ""}" aria-hidden="true" focusable="false"><use href="#i-{m.group(1)}"/></svg>',
        block,
    )


def _render_calendar_panel_from_template(templates_dir: Path) -> str | None:
    tpl_path = templates_dir / "digest.html.j2"
    if not tpl_path.is_file():
        return None
    tpl = tpl_path.read_text(encoding="utf-8")
    span = _extract_tag_block(tpl, 'id="calendar-panel"', "<section", "</section>")
    if not span:
        return None
    block = tpl[span[0] : span[1]]
    week_row = "".join(f"<span>{d}</span>" for d in "一二三四五六日")
    block = re.sub(r"\{%\s*for\s+d\s+in\s+'一二三四五六日'\s*%\}.*?\{%\s*endfor\s*%\}", week_row, block, flags=re.S)
    return _expand_tpl_icons(block)


def _render_saved_zone_from_template(templates_dir: Path) -> str | None:
    tpl_path = templates_dir / "digest.html.j2"
    if not tpl_path.is_file():
        return None
    tpl = tpl_path.read_text(encoding="utf-8")
    span = _extract_tag_block(tpl, 'id="zone-saved"', "<section", "</section>")
    if not span:
        return None
    return _expand_tpl_icons(tpl[span[0] : span[1]])


def _inject_v4_mounts(new_html: str, tpl_text: str) -> str:
    # 1. Inline SVG symbols (#i-dots, #i-layers)
    for sym_id in ("i-dots", "i-layers"):
        if f'id="{sym_id}"' not in new_html:
            m_sym = re.search(rf'(<symbol\s+id="{sym_id}"[^>]*>.*?</symbol>)', tpl_text, re.S)
            if m_sym:
                new_html = re.sub(
                    r'(id="i-gate"[^>]*>.*?</symbol>\s*</svg>)',
                    lambda m: m.group(1).replace("</svg>", f"  {m_sym.group(1)}\n  </svg>"),
                    new_html,
                    count=1,
                    flags=re.S,
                )

    # 2. #search-scope-bar inside <header class="topbar">
    if 'id="search-scope-bar"' not in new_html:
        span = _extract_tag_block(tpl_text, 'id="search-scope-bar"', "<div", "</div>")
        if span:
            bar_html = _expand_tpl_icons(tpl_text[span[0] : span[1]])
            if '<div id="reading-progress"' in new_html:
                new_html = new_html.replace(
                    '<div id="reading-progress" aria-hidden="true"></div>',
                    f'<div id="reading-progress" aria-hidden="true"></div>\n    {bar_html}',
                    1,
                )
            elif "</header>" in new_html:
                new_html = new_html.replace("</header>", f"    {bar_html}\n  </header>", 1)

    # 3. #omnibus-home inside #homepage
    if 'id="omnibus-home"' not in new_html:
        span = _extract_tag_block(tpl_text, 'id="omnibus-home"', "<section", "</section>")
        if span:
            omni_html = _expand_tpl_icons(tpl_text[span[0] : span[1]])
            new_html = re.sub(
                r'(<div\b[^>]*\bid="homepage"[^>]*>)',
                lambda m: f"{m.group(1)}\n      {omni_html}",
                new_html,
                count=1,
            )

    # 4. .zone-scope-strip + .v4-cluster-pane inside #zone-useful and #zone-fun
    strip_span = _extract_tag_block(tpl_text, 'class="zone-scope-strip"', "<div", "</div>")
    pane_span = _extract_tag_block(tpl_text, 'class="split-pane v4-cluster-pane"', "<div", "</div>")
    if strip_span and pane_span:
        raw_mount = _expand_tpl_icons(
            tpl_text[strip_span[0] : strip_span[1]] + "\n        " + tpl_text[pane_span[0] : pane_span[1]]
        )
        for kind, title in (("useful", "正事折子"), ("fun", "坊间趣闻")):
            if f'data-v4-split="{kind}"' in new_html:
                continue
            mount_html = raw_mount.replace("{{ kind }}", kind).replace("{{ title }}", title)
            zone_span = _extract_tag_block(new_html, f'id="zone-{kind}"', "<section", "</section>")
            if zone_span:
                zone_sub = new_html[zone_span[0] : zone_span[1]]
                title_span = _extract_tag_block(zone_sub, 'class="section-title"', "<div", "</div>")
                if title_span:
                    insert_at = zone_span[0] + title_span[1]
                    new_html = new_html[:insert_at] + "\n        " + mount_html + new_html[insert_at:]

    # 5. #zone-search before #zone-saved
    if 'id="zone-search"' not in new_html:
        span = _extract_tag_block(tpl_text, 'id="zone-search"', "<section", "</section>")
        if span:
            search_html = _expand_tpl_icons(tpl_text[span[0] : span[1]])
            m_saved = re.search(r'<section\b[^>]*\bid="zone-saved"[^>]*>', new_html)
            if m_saved:
                new_html = new_html[: m_saved.start()] + search_html + "\n\n    " + new_html[m_saved.start() :]

    # 6. #topic-merge-dialog before #chat-window
    if 'id="topic-merge-dialog"' not in new_html:
        span = _extract_tag_block(tpl_text, 'id="topic-merge-dialog"', "<dialog", "</dialog>")
        if span:
            dlg_html = _expand_tpl_icons(tpl_text[span[0] : span[1]])
            m_chat = re.search(r'<dialog\b[^>]*\bid="chat-window"[^>]*>', new_html)
            if m_chat:
                new_html = new_html[: m_chat.start()] + dlg_html + "\n\n  " + new_html[m_chat.start() :]

    return new_html


def refresh_html_shell(
    html_path: Path,
    templates_dir: Path,
    all_days: Sequence[str],
) -> dict[str, Any]:
    """Refresh CSS/JS/v4 shell of an existing HTML digest while preserving every card/img/.chat-room."""
    orig_html = html_path.read_text(encoding="utf-8")
    orig_count, orig_keys, orig_imgs = _extract_card_parity(orig_html)

    new_html = orig_html

    # 1. Refresh main <style>...</style>
    style_m = re.search(r"<style>(.*?)</style>", new_html, re.S)
    if style_m:
        new_style = _render_style_block(templates_dir, style_m.group(1))
        new_html = new_html[: style_m.start()] + new_style + new_html[style_m.end() :]

    # 2. Update data-issues on #calendar
    issues_json = json.dumps(sorted(set(all_days)), ensure_ascii=False)
    new_html = re.sub(
        r'(<div\s+id="calendar"\s+data-issues=\')[^\']*(\'>)',
        lambda m: f"{m.group(1)}{html_lib.escape(issues_json, quote=False)}{m.group(2)}",
        new_html,
        count=1,
    )

    # 3. Refresh #calendar-panel
    cal_tpl = _render_calendar_panel_from_template(templates_dir)
    if cal_tpl:
        cal_span = _extract_tag_block(new_html, 'id="calendar-panel"', "<section", "</section>")
        if cal_span:
            new_html = new_html[: cal_span[0]] + cal_tpl + new_html[cal_span[1] :]

    # 4. Refresh #zone-saved
    saved_tpl = _render_saved_zone_from_template(templates_dir)
    if saved_tpl:
        saved_span = _extract_tag_block(new_html, 'id="zone-saved"', "<section", "</section>")
        if saved_span:
            new_html = new_html[: saved_span[0]] + saved_tpl + new_html[saved_span[1] :]

    # 5. Ensure all v4 mount containers & dialogs from digest.html.j2 exist
    tpl_text = (templates_dir / "digest.html.j2").read_text(encoding="utf-8")
    new_html = _inject_v4_mounts(new_html, tpl_text)

    # 6. Refresh final <script>...</script> before </body>
    last_script_start = new_html.rfind("<script>")
    last_script_end = new_html.rfind("</script>")
    if last_script_start != -1 and last_script_end > last_script_start:
        new_script = _render_script_block(templates_dir)
        new_html = new_html[:last_script_start] + new_script + new_html[last_script_end + len("</script>") :]

    # Strict parity check
    new_count, new_keys, new_imgs = _extract_card_parity(new_html)
    if new_count != orig_count or new_keys != orig_keys or new_imgs != orig_imgs:
        raise ValueError(
            f"HTML parity check failed for {html_path.name}: "
            f"cards {orig_count}->{new_count}, keys_match={orig_keys == new_keys}, imgs_match={orig_imgs == new_imgs}"
        )

    updated = new_html != orig_html
    if updated:
        atomic_write_text(html_path, new_html)

    return {
        "path": str(html_path),
        "card_count": orig_count,
        "img_count": len(orig_imgs),
        "updated": updated,
    }
