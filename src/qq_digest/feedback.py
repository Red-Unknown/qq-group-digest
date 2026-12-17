"""Local reader feedback. Only fixed editorial guidance, never private comments, reaches AI."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .models import FunEntry, MessageThread, UsefulEntry

Kind = Literal["useful", "fun"]
TriageAction = Literal["confirm", "dismiss", "reset"]
TodoAction = Literal["toggle_done", "delete"]
_APPEARANCE = {"theme": ("light", "dark"), "motion": ("on", "off")}
_TRIAGE_KEY_RE = re.compile(r"^[A-Za-z0-9:_-]{1,128}$")
_SHORTCUT_RE = re.compile(r"^[\x21-\x7e]{1,20}$")
_LEDGER_STATUS_MAP = {
    "rescheduled": "confirmed_reschedule",
    "retracted": "retracted",
    "conflict": "conflict",
}

DEFAULT_SHORTCUTS: dict[str, str] = {
    "next_item": "j",
    "prev_item": "k",
    "open_search": "/",
    "prev_day": "-",
    "next_day": "=",
    "prev_section": "[",
    "next_section": "]",
    "toggle_save": "s",
    "toggle_like": "q",
    "toggle_dislike": "w",
    "open_comment": "e",
    "confirm_notice": "a",
    "dismiss_notice": "x",
    "toggle_theme": "t",
    "open_settings": ",",
}

_NEW_SHORTCUT_ACTIONS = {"prev_section", "next_section", "toggle_dislike", "open_comment"}
_PREVIOUS_KEYS = {"prev_day": "[", "next_day": "]", "toggle_like": "l", "confirm_notice": "e"}

DEFAULT_CURATION: dict[str, Any] = {
    "skip_self_participated": True,
    "block_carpool_ads": True,
    "custom_mute_keywords": [],
}


def entry_key(entry: UsefulEntry | FunEntry, day: str, *, disambiguate: bool = False) -> str:
    """Identify the original evidence even if a rerun changes the headline or position."""
    kind = "useful" if isinstance(entry, UsefulEntry) else "fun"
    identity = [day, kind, entry.chat_id, sorted(entry.source_message_ids)]
    if not entry.source_message_ids or disambiguate:
        identity.extend([entry.title, entry.entry_id])
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:24]


class Comment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=600)
    at: datetime


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str = Field(pattern=r"^[a-f0-9]{24}$")
    day: date
    anchor: str = Field(pattern=r"^(useful|fun)-[A-Za-z0-9_-]{1,150}$")
    kind: Kind
    group: str = Field(min_length=1, max_length=100)
    name: str = Field(max_length=256)
    category: str = Field(pattern=r"^[a-z_]{1,40}$")
    title: str = Field(min_length=1, max_length=256)
    vote: Literal[-1, 0, 1] = 0
    saved: bool = False
    comments: list[Comment] = Field(default_factory=list, max_length=100)
    revision: int = Field(default=0, ge=0)

    @property
    def active(self) -> bool:
        return bool(self.vote or self.saved or self.comments)


class FeedbackConflict(Exception):
    """Another tab has already changed this entry."""


class TriageItemPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    notice_key: str = Field(default="", max_length=160)
    chat_id: str = Field(default="", max_length=100)
    chat_name: str = Field(default="", max_length=256)
    title: str = Field(default="", max_length=256)
    summary: str = Field(default="", max_length=1200)
    deadline_text: str = Field(default="", max_length=160)
    previous_deadlines: list[str] = Field(default_factory=list, max_length=20)
    amendment_status: str = Field(default="", max_length=40)
    origin_excerpt: str = Field(default="", max_length=800)
    update_excerpt: str = Field(default="", max_length=800)
    source_day: str = Field(default="", max_length=20)
    day: str = Field(default="", max_length=20)
    anchor: str = Field(default="", max_length=160)
    needs_reply: bool = False
    category: str = Field(default="notice_ddl", max_length=40)
    source_message_ids: list[str] = Field(default_factory=list, max_length=40)


class GlobalTodo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    notice_key: str = ""
    chat_id: str = ""
    chat_name: str = ""
    title: str
    summary: str = ""
    deadline_text: str = ""
    previous_deadlines: list[str] = Field(default_factory=list)
    amendment_status: str = ""
    origin_excerpt: str = ""
    update_excerpt: str = ""
    source_day: str = ""
    anchor: str = ""
    needs_reply: bool = False
    done: bool = False
    created_at: int = 0
    updated_at: int = 0


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _norm_title(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _restore_shortcuts(stored: Any) -> dict[str, str]:
    if not isinstance(stored, dict):
        return dict(DEFAULT_SHORTCUTS)
    if _NEW_SHORTCUT_ACTIONS.intersection(stored):
        return _validate_shortcuts(stored)

    # The old settings store wrote a full map. Carry forward explicit edits first.
    restored = {}
    used = set()
    for action, default in DEFAULT_SHORTCUTS.items():
        key = stored.get(action)
        if not isinstance(key, str) or not _SHORTCUT_RE.fullmatch(key):
            continue
        if key.lower() != _PREVIOUS_KEYS.get(action, default) and key.lower() not in used:
            restored[action] = key
            used.add(key.lower())
    for action, key in DEFAULT_SHORTCUTS.items():
        if action not in restored and key not in used:
            restored[action] = key
            used.add(key)
    for action in DEFAULT_SHORTCUTS:
        if action not in restored:
            choices = _PREVIOUS_KEYS.get(action, "") + "abcdefghijklmnopqrstuvwxyz0123456789"
            key = next(key for key in choices if key not in used)
            restored[action] = key
            used.add(key)
    return _validate_shortcuts(restored)


def _validate_shortcuts(raw: Any, base: dict[str, str] | None = None) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("shortcuts must be an object")
    unknown = set(raw) - set(DEFAULT_SHORTCUTS)
    if unknown:
        raise ValueError(f"Unknown shortcut action: {', '.join(sorted(unknown))}")
    merged = dict(DEFAULT_SHORTCUTS)
    if base:
        merged.update(base)
    for action, value in raw.items():
        if not isinstance(value, str):
            raise ValueError(f"Shortcut for {action} must be a string")
        cleaned = value.strip()
        if not _SHORTCUT_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid shortcut key for {action}")
        merged[action] = cleaned.lower() if len(cleaned) == 1 else cleaned
    seen: dict[str, str] = {}
    for action, key in merged.items():
        norm = key.lower()
        if norm in seen:
            raise ValueError(f"Duplicate shortcut key {key!r} for {seen[norm]} and {action}")
        seen[norm] = action
    return merged


def _validate_curation(raw: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("curation must be an object")
    unknown = set(raw) - set(DEFAULT_CURATION)
    if unknown:
        raise ValueError(f"Unknown curation setting: {', '.join(sorted(unknown))}")
    merged = {
        "skip_self_participated": bool((base or DEFAULT_CURATION).get("skip_self_participated", True)),
        "block_carpool_ads": bool((base or DEFAULT_CURATION).get("block_carpool_ads", True)),
        "custom_mute_keywords": list((base or DEFAULT_CURATION).get("custom_mute_keywords", [])),
    }
    if "skip_self_participated" in raw:
        if not isinstance(raw["skip_self_participated"], bool):
            raise ValueError("skip_self_participated must be a boolean")
        merged["skip_self_participated"] = raw["skip_self_participated"]
    if "block_carpool_ads" in raw:
        if not isinstance(raw["block_carpool_ads"], bool):
            raise ValueError("block_carpool_ads must be a boolean")
        merged["block_carpool_ads"] = raw["block_carpool_ads"]
    if "custom_mute_keywords" in raw:
        kws = raw["custom_mute_keywords"]
        if not isinstance(kws, list) or len(kws) > 100:
            raise ValueError("custom_mute_keywords must be a list of at most 100 strings")
        cleaned_kws: list[str] = []
        seen_kw: set[str] = set()
        for item in kws:
            if not isinstance(item, str):
                raise ValueError("custom_mute_keywords entries must be strings")
            kw = item.strip()
            if not kw:
                continue
            if len(kw) > 64:
                raise ValueError("Keyword exceeds 64 characters")
            low = kw.lower()
            if low not in seen_kw:
                seen_kw.add(low)
                cleaned_kws.append(kw)
        merged["custom_mute_keywords"] = cleaned_kws
    return merged


def _row_to_todo(row: tuple[Any, ...]) -> GlobalTodo:
    try:
        prev = json.loads(row[7] or "[]")
        if not isinstance(prev, list):
            prev = []
    except ValueError:
        prev = []
    return GlobalTodo(
        id=str(row[0]),
        notice_key=str(row[1] or ""),
        chat_id=str(row[2] or ""),
        chat_name=str(row[3] or ""),
        title=str(row[4] or ""),
        summary=str(row[5] or ""),
        deadline_text=str(row[6] or ""),
        previous_deadlines=[str(x) for x in prev if str(x).strip()],
        amendment_status=str(row[8] or ""),
        origin_excerpt=str(row[9] or ""),
        update_excerpt=str(row[10] or ""),
        source_day=str(row[11] or ""),
        anchor=str(row[12] or ""),
        needs_reply=bool(row[13]),
        done=bool(row[14]),
        created_at=int(row[15] or 0),
        updated_at=int(row[16] or 0),
    )


class FeedbackStore:
    def __init__(self, state_dir: Path):
        self.path = state_dir / "feedback.sqlite3"

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        db.execute("CREATE TABLE IF NOT EXISTS feedback (key TEXT PRIMARY KEY, changed INTEGER, payload TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS read_days (day TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS appearance (name TEXT PRIMARY KEY, value TEXT)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS inbox_triage ("
            "key TEXT PRIMARY KEY, status TEXT, day TEXT, updated_at INTEGER, payload TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS global_todos ("
            "id TEXT PRIMARY KEY, notice_key TEXT, chat_id TEXT, chat_name TEXT, title TEXT, "
            "summary TEXT, deadline_text TEXT, previous_deadlines TEXT, amendment_status TEXT, "
            "origin_excerpt TEXT, update_excerpt TEXT, source_day TEXT, anchor TEXT, "
            "needs_reply INTEGER, done INTEGER, created_at INTEGER, updated_at INTEGER)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS user_settings ("
            "key TEXT PRIMARY KEY, value TEXT, updated_at INTEGER)"
        )
        return db

    def appearance(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with closing(self._connect()) as db:
            return {name: value for name, value in db.execute("SELECT name, value FROM appearance")
                    if value in _APPEARANCE.get(name, ())}

    def set_appearance(self, name: str, value: str) -> None:
        if not isinstance(name, str) or value not in _APPEARANCE.get(name, ()):
            raise ValueError("Unknown reader preference")
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO appearance VALUES (?, ?)", (name, value))

    def read_days(self) -> list[str]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            return [day for (day,) in db.execute("SELECT day FROM read_days ORDER BY day")]

    def mark_read(self, day: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO read_days VALUES (?)", (day,))

    def mark_read_batch(self, days: Sequence[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_day in days:
            if not isinstance(raw_day, str):
                raise ValueError("Each day must be a string")
            day = raw_day.strip()
            if not day or day in seen:
                continue
            seen.add(day)
            cleaned.append(day)
        if cleaned:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "INSERT OR IGNORE INTO read_days VALUES (?)",
                    [(day,) for day in cleaned],
                )
        return self.read_days()

    def read(self, *, limit: int = -1) -> list[Feedback]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            rows = db.execute("SELECT payload FROM feedback ORDER BY changed DESC LIMIT ?", (limit,))
            return [Feedback.model_validate_json(payload) for (payload,) in rows]

    def save(self, item: Feedback) -> Feedback:
        """Update one entry atomically, detecting stale edits across multiple reader windows."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM feedback WHERE key = ?", (item.key,)).fetchone()
            previous = Feedback.model_validate_json(row[0]) if row else None
            if item.revision != (previous.revision if previous else 0):
                raise FeedbackConflict
            if not item.active:
                db.execute("DELETE FROM feedback WHERE key = ?", (item.key,))
                return item.model_copy(update={"revision": 0})
            # A delete followed by a new save must not reuse revision 1 in a stale tab.
            # Microseconds remain exact when represented by a JavaScript Number.
            changed = time.time_ns()
            current = item.model_copy(update={"revision": max(changed // 1000, item.revision + 1)})
            db.execute(
                "INSERT OR REPLACE INTO feedback VALUES (?, ?, ?)",
                (item.key, changed, current.model_dump_json()),
            )
            return current

    # ---- Inbox triage & persistent global todos ----

    def get_triage_map(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with closing(self._connect()) as db:
            rows = db.execute("SELECT key, status FROM inbox_triage").fetchall()
            return {str(k): str(s) for k, s in rows if s in {"confirmed", "dismissed"}}

    def read_dismissed_triage(self, *, limit: int = 200) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT key, day, payload FROM inbox_triage WHERE status = 'dismissed' "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for key, day, raw_payload in rows:
            try:
                parsed = json.loads(raw_payload or "{}")
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                parsed.setdefault("key", str(key))
                parsed.setdefault("day", str(day or ""))
                items.append(parsed)
        return items

    def list_todos(self) -> list[GlobalTodo]:
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, notice_key, chat_id, chat_name, title, summary, deadline_text, "
                "previous_deadlines, amendment_status, origin_excerpt, update_excerpt, "
                "source_day, anchor, needs_reply, done, created_at, updated_at "
                "FROM global_todos ORDER BY done ASC, needs_reply DESC, updated_at DESC, created_at DESC"
            ).fetchall()
        return [_row_to_todo(row) for row in rows]

    def apply_triage(
        self,
        key: str,
        action: TriageAction,
        item: dict[str, Any] | None = None,
    ) -> tuple[dict[str, str], list[GlobalTodo]]:
        if not isinstance(key, str) or not _TRIAGE_KEY_RE.fullmatch(key.strip()):
            raise ValueError("Invalid triage key")
        cleaned_key = key.strip()
        if action not in {"confirm", "dismiss", "reset"}:
            raise ValueError("Invalid triage action")

        now = _now_ms()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action == "reset":
                db.execute("DELETE FROM inbox_triage WHERE key = ?", (cleaned_key,))
                db.execute("DELETE FROM global_todos WHERE id = ?", (cleaned_key,))
            elif action == "dismiss":
                payload_obj = TriageItemPayload.model_validate(item or {})
                day = payload_obj.source_day or payload_obj.day
                db.execute(
                    "INSERT OR REPLACE INTO inbox_triage (key, status, day, updated_at, payload) "
                    "VALUES (?, 'dismissed', ?, ?, ?)",
                    (cleaned_key, day, now, payload_obj.model_dump_json()),
                )
                db.execute("DELETE FROM global_todos WHERE id = ?", (cleaned_key,))
            else:
                if not isinstance(item, dict):
                    raise ValueError("item payload is required to confirm a notice")
                payload_obj = TriageItemPayload.model_validate(item)
                if not payload_obj.title:
                    raise ValueError("item.title must be non-empty")
                source_day = payload_obj.source_day or payload_obj.day
                db.execute(
                    "INSERT OR REPLACE INTO inbox_triage (key, status, day, updated_at, payload) "
                    "VALUES (?, 'confirmed', ?, ?, ?)",
                    (cleaned_key, source_day, now, payload_obj.model_dump_json()),
                )
                existing = db.execute(
                    "SELECT done, created_at, previous_deadlines, amendment_status, origin_excerpt, update_excerpt "
                    "FROM global_todos WHERE id = ?",
                    (cleaned_key,),
                ).fetchone()
                done = int(existing[0]) if existing else 0
                created_at = int(existing[1]) if existing else now
                prev_deadlines = list(payload_obj.previous_deadlines)
                if existing and not prev_deadlines:
                    try:
                        prev_deadlines = json.loads(existing[2] or "[]")
                    except ValueError:
                        prev_deadlines = []
                amendment_status = payload_obj.amendment_status or (str(existing[3] or "") if existing else "")
                origin_excerpt = payload_obj.origin_excerpt or (str(existing[4] or "") if existing else "")
                update_excerpt = payload_obj.update_excerpt or (str(existing[5] or "") if existing else "")
                db.execute(
                    "INSERT OR REPLACE INTO global_todos ("
                    "id, notice_key, chat_id, chat_name, title, summary, deadline_text, "
                    "previous_deadlines, amendment_status, origin_excerpt, update_excerpt, "
                    "source_day, anchor, needs_reply, done, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cleaned_key,
                        payload_obj.notice_key,
                        payload_obj.chat_id,
                        payload_obj.chat_name,
                        payload_obj.title,
                        payload_obj.summary,
                        payload_obj.deadline_text,
                        json.dumps(prev_deadlines, ensure_ascii=False),
                        amendment_status,
                        origin_excerpt,
                        update_excerpt,
                        source_day,
                        payload_obj.anchor,
                        1 if payload_obj.needs_reply else 0,
                        done,
                        created_at,
                        now,
                    ),
                )
        return self.get_triage_map(), self.list_todos()

    def update_todo(self, todo_id: str, action: TodoAction) -> list[GlobalTodo]:
        if not isinstance(todo_id, str) or not _TRIAGE_KEY_RE.fullmatch(todo_id.strip()):
            raise ValueError("Invalid todo id")
        cleaned_id = todo_id.strip()
        if action not in {"toggle_done", "delete"}:
            raise ValueError("Invalid todo action")

        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if action == "delete":
                db.execute("DELETE FROM global_todos WHERE id = ?", (cleaned_id,))
            else:
                row = db.execute("SELECT done FROM global_todos WHERE id = ?", (cleaned_id,)).fetchone()
                if row is None:
                    raise LookupError(f"Todo not found: {cleaned_id}")
                next_done = 0 if int(row[0]) else 1
                db.execute(
                    "UPDATE global_todos SET done = ?, updated_at = ? WHERE id = ?",
                    (next_done, _now_ms(), cleaned_id),
                )
        return self.list_todos()

    def sync_todos_with_ledger(self, ledger: Any) -> list[GlobalTodo]:
        """Propagate cross-day reschedule/retraction/conflict updates from NoticeLedger into global_todos."""
        if not self.path.is_file():
            return []
        notices = getattr(ledger, "notices", None)
        if not isinstance(notices, dict) or not notices:
            return self.list_todos()

        by_notice_key: dict[str, Any] = {}
        by_chat_msg_id: dict[tuple[str, str], Any] = {}
        by_chat_title: dict[tuple[str, str], Any] = {}
        for nkey, notice in notices.items():
            key_str = str(getattr(notice, "notice_key", "") or nkey)
            chat_id = str(getattr(notice, "chat_id", "") or "")
            by_notice_key[key_str] = notice
            if chat_id:
                for mid in getattr(notice, "source_message_ids", ()) or ():
                    if mid:
                        by_chat_msg_id[(chat_id, str(mid))] = notice
                ntitle = _norm_title(str(getattr(notice, "title", "") or ""))
                if ntitle:
                    by_chat_title[(chat_id, ntitle)] = notice

        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT id, notice_key, chat_id, chat_name, title, summary, deadline_text, "
                "previous_deadlines, amendment_status, origin_excerpt, update_excerpt, "
                "source_day, anchor, needs_reply, done, created_at, updated_at "
                "FROM global_todos"
            ).fetchall()
            if not rows:
                return []

            triage_payloads: dict[str, dict[str, Any]] = {}
            for tkey, raw_p in db.execute("SELECT key, payload FROM inbox_triage").fetchall():
                try:
                    parsed = json.loads(raw_p or "{}")
                    if isinstance(parsed, dict):
                        triage_payloads[str(tkey)] = parsed
                except ValueError:
                    continue

            now = _now_ms()
            for row in rows:
                todo = _row_to_todo(row)
                notice = by_notice_key.get(todo.notice_key) if todo.notice_key else None
                if notice is None and todo.chat_id:
                    tpayload = triage_payloads.get(todo.id, {})
                    for mid in tpayload.get("source_message_ids") or ():
                        notice = by_chat_msg_id.get((todo.chat_id, str(mid)))
                        if notice is not None:
                            break
                if notice is None and todo.chat_id and todo.title:
                    notice = by_chat_title.get((todo.chat_id, _norm_title(todo.title)))
                if notice is None:
                    continue

                new_notice_key = str(getattr(notice, "notice_key", "") or todo.notice_key)
                origin = getattr(notice, "origin", None)
                latest = getattr(notice, "latest", None)
                origin_text = str(getattr(origin, "excerpt", "") or "")
                latest_text = str(getattr(latest, "excerpt", "") or "")
                new_origin = origin_text or todo.origin_excerpt

                ledger_status = str(getattr(notice, "status", "active") or "active")
                mapped_status = _LEDGER_STATUS_MAP.get(ledger_status, "")

                new_status = todo.amendment_status
                new_deadline = todo.deadline_text
                new_prev = list(todo.previous_deadlines)
                new_update = todo.update_excerpt

                if mapped_status:
                    new_status = mapped_status
                    if ledger_status == "retracted":
                        new_deadline = ""
                    else:
                        eff = getattr(notice, "effective_deadline", None)
                        new_deadline = str(eff) if eff else todo.deadline_text
                    for prev_dl in getattr(notice, "previous_deadlines", ()) or ():
                        prev_str = str(prev_dl).strip()
                        if prev_str and prev_str not in new_prev:
                            new_prev.append(prev_str)
                    if (
                        todo.deadline_text
                        and todo.deadline_text != new_deadline
                        and todo.deadline_text not in new_prev
                    ):
                        new_prev.append(todo.deadline_text)
                    if latest_text:
                        new_update = latest_text

                changed = (
                    new_notice_key != todo.notice_key
                    or new_deadline != todo.deadline_text
                    or new_prev != todo.previous_deadlines
                    or new_status != todo.amendment_status
                    or new_origin != todo.origin_excerpt
                    or new_update != todo.update_excerpt
                )
                if changed:
                    db.execute(
                        "UPDATE global_todos SET notice_key = ?, deadline_text = ?, "
                        "previous_deadlines = ?, amendment_status = ?, origin_excerpt = ?, "
                        "update_excerpt = ?, updated_at = ? WHERE id = ?",
                        (
                            new_notice_key,
                            new_deadline,
                            json.dumps(new_prev, ensure_ascii=False),
                            new_status,
                            new_origin,
                            new_update,
                            now,
                            todo.id,
                        ),
                    )
        return self.list_todos()

    # ---- User settings (shortcuts + curation) ----

    def get_shortcuts(self) -> dict[str, str]:
        defaults = dict(DEFAULT_SHORTCUTS)
        if not self.path.is_file():
            return defaults
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM user_settings WHERE key = 'shortcuts'").fetchone()
        if not row or not row[0]:
            return defaults
        try:
            stored = json.loads(row[0])
            return _restore_shortcuts(stored)
        except ValueError:
            return defaults

    def get_curation_settings(self) -> dict[str, Any]:
        defaults = {
            "skip_self_participated": bool(DEFAULT_CURATION["skip_self_participated"]),
            "block_carpool_ads": bool(DEFAULT_CURATION["block_carpool_ads"]),
            "custom_mute_keywords": list(DEFAULT_CURATION["custom_mute_keywords"]),
        }
        if not self.path.is_file():
            return defaults
        with closing(self._connect()) as db:
            row = db.execute("SELECT value FROM user_settings WHERE key = 'curation'").fetchone()
        if not row or not row[0]:
            return defaults
        try:
            stored = json.loads(row[0])
            return _validate_curation(stored)
        except ValueError:
            return defaults

    def get_settings(self) -> dict[str, Any]:
        return {
            "shortcuts": self.get_shortcuts(),
            "curation": self.get_curation_settings(),
            "defaults": {
                "shortcuts": dict(DEFAULT_SHORTCUTS),
                "curation": {
                    "skip_self_participated": bool(DEFAULT_CURATION["skip_self_participated"]),
                    "block_carpool_ads": bool(DEFAULT_CURATION["block_carpool_ads"]),
                    "custom_mute_keywords": list(DEFAULT_CURATION["custom_mute_keywords"]),
                },
            },
        }

    def save_settings(
        self,
        *,
        shortcuts: dict[str, str] | None = None,
        curation: dict[str, Any] | None = None,
        reset: bool | Literal["all", "shortcuts", "curation"] = False,
    ) -> dict[str, Any]:
        now = _now_ms()
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if reset is True or reset == "all":
                db.execute("DELETE FROM user_settings WHERE key IN ('shortcuts', 'curation')")
            elif reset == "shortcuts":
                db.execute("DELETE FROM user_settings WHERE key = 'shortcuts'")
            elif reset == "curation":
                db.execute("DELETE FROM user_settings WHERE key = 'curation'")
            elif reset not in (False, None):
                raise ValueError(f"Unknown reset scope: {reset!r}")

            if shortcuts is not None:
                row = db.execute("SELECT value FROM user_settings WHERE key = 'shortcuts'").fetchone()
                base_sc = None
                if row and row[0]:
                    try:
                        base_sc = _restore_shortcuts(json.loads(row[0]))
                    except ValueError:
                        base_sc = None
                validated_sc = _validate_shortcuts(shortcuts, base=base_sc)
                db.execute(
                    "INSERT OR REPLACE INTO user_settings (key, value, updated_at) VALUES ('shortcuts', ?, ?)",
                    (json.dumps(validated_sc, ensure_ascii=False), now),
                )

            if curation is not None:
                row = db.execute("SELECT value FROM user_settings WHERE key = 'curation'").fetchone()
                base_cu = None
                if row and row[0]:
                    try:
                        base_cu = json.loads(row[0])
                    except ValueError:
                        base_cu = None
                validated_cu = _validate_curation(curation, base=base_cu if isinstance(base_cu, dict) else None)
                db.execute(
                    "INSERT OR REPLACE INTO user_settings (key, value, updated_at) VALUES ('curation', ?, ?)",
                    (json.dumps(validated_cu, ensure_ascii=False), now),
                )
        return self.get_settings()


def _terms(text: str) -> set[str]:
    """Match exact product names and adjacent Chinese characters without a remote embedding call."""
    tokens: set[str] = set()
    for part in re.findall(r"[a-z][a-z0-9+#.-]+|[\u3400-\u9fff]{2,}", text.lower()):
        if part.isascii():
            tokens.add(part.rstrip(".-"))
        else:
            tokens.update(part[i:i+2] for i in range(len(part) - 1))
    return tokens


_SHORT = re.compile(r"精简|简短|短[一点些]|太长|啰嗦|简洁|少[些点]?废话|太[水啰]|只[看说写]重点")
_DETAIL = re.compile(r"更详细|详细[点一]|展开讲|太短|补充[过细步]|多[些点说讲写].{0,4}(?:细节|过程|步骤|背景)")
_SOURCE = re.compile(r"不准|有误|错了|编造|原话|证据|来源|出处|核实|原文|幻觉|不可信")
_LESS = re.compile(r"少[看发来推]|不(?:太|怎么)?(?:喜欢|感兴趣|爱看)|不[要想爱].{0,5}(?:看|推|这类|类似)|没意思|没[有啥]?用|无聊|别[再推发]|讨厌")
_MORE = re.compile(r"多[看发来推]|爱看|喜欢|很有用|有帮助|感兴趣|多一点这种|想看")


@dataclass(frozen=True)
class _SignalTarget:
    kind: Kind
    group: str
    category: str


class ReadingPreferences:
    """Bounded, reversible tie-breaker for content selection and within-priority ranking."""

    def __init__(
        self,
        history: list[Feedback],
        *,
        dismissed_items: Sequence[dict[str, Any]] | None = None,
    ):
        self.signals = []
        self.guidance = ""
        self.labels: list[str] = []
        length = 0
        source = False
        for item in history:
            direction = 0
            for comment in item.comments:
                text = comment.text
                if _LESS.search(text):
                    direction = -1
                elif _MORE.search(text):
                    direction = 1
                if _SHORT.search(text):
                    length -= 1
                elif _DETAIL.search(text):
                    length += 1
                source = source or bool(_SOURCE.search(text))
            # A note alone is not a vote. Saving a post expresses weaker interest than a like.
            weight = 2 * item.vote + int(item.saved) + direction
            if weight:
                self.signals.append((item, weight, _terms(item.title)))
        for dismissed in dismissed_items or ():
            if not isinstance(dismissed, dict):
                continue
            title = str(dismissed.get("title") or "").strip()
            chat_id = str(dismissed.get("chat_id") or "").strip()
            category = str(dismissed.get("category") or "notice_ddl").strip() or "notice_ddl"
            if title and chat_id:
                self.signals.append((_SignalTarget(kind="useful", group=chat_id, category=category), -1, _terms(title)))
        if length < 0:
            self.labels.append("精简摘要")
            self.guidance += "\n阅读偏好：首句直接给结论，摘要尽量只写一句话。保留变化、截止时间与操作要求。"
        elif length > 0:
            self.labels.append("补充步骤与背景")
            self.guidance += "\n阅读偏好：若有依据，用两三句交代背景、关键步骤和结论。"
        if source:
            self.labels.append("强调原话与出处")
            self.guidance += "\n阅读偏好：优先引用可核实的原话和直接来源，明确标注未确认的说法。"

    def _score(self, kind: Kind, group: str, category: str, text: str) -> int:
        if not self.signals:
            return 0
        terms = _terms(text)
        score = 0
        for item, weight, previous in self.signals:
            if item.kind != kind:
                continue
            overlap = len(previous & terms)
            # Topic overlap has more influence than one shared group or category.
            match = 2 * int(group == item.group) + int(category == item.category) + 3 * min(3, overlap)
            score += weight * match
        return max(-60, min(score, 60))

    def entry_score(self, entry: UsefulEntry | FunEntry) -> int:
        kind = "useful" if isinstance(entry, UsefulEntry) else "fun"
        return self._score(kind, entry.chat_id, entry.category.value, entry.title + " " + entry.summary)

    def thread_score(self, thread: MessageThread) -> int:
        if not self.signals:
            return 0
        text = "\n".join(m.text for m in thread.messages)
        return self._score("useful", thread.chat_id, "", text) + self._score("fun", thread.chat_id, "", text)

