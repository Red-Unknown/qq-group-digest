"""On-demand, loopback-only reader for the desktop launcher. No resident service."""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
import sqlite3
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .feedback import Feedback, FeedbackConflict, FeedbackStore, ReadingPreferences
from .history import HistoryStore
from .paths import DigestPaths, issue_dates
from .pipeline.amendments import NoticeLedgerStore
from .state import StateCorruptedError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SEARCH_SCOPES = {"current", "3d", "7d", "30d", "all", "custom"}
_SEARCH_TYPES = {"all", "topic", "quote", "file", "link", "image"}
_SEARCH_VIEWS = {"topic", "time"}
_OMNIBUS_PRESETS = {"today", "3d", "7d", "unread", "custom"}
_RESOURCE_TYPES = {"all", "file", "link", "image", "forward"}
_RESOURCE_SORTS = {"time", "count"}
_TOPIC_FILTERS = {"all", "tracking", "updated", "ended"}
_FOLLOW_ACTIONS = {"follow", "unfollow", "end"}
_OVERRIDE_ACTIONS = {"split", "merge", "reset"}

_REPORT = re.compile(r"(?:latest|\d{4}-\d{2}-\d{2})\.html")
_IMAGE = re.compile(
    r"assets/(?:shared|\d{4}-\d{2}-\d{2})/[a-zA-Z0-9_-]+\.(?:png|gif|jpe?g|webp|svg)",
    re.I,
)
_MIME_OVERRIDES = {
    ".html": "text/html; charset=utf-8",
    ".webp": "image/webp",
    ".png": "image/png",
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
}


class ReaderServer(ThreadingHTTPServer):
    def __init__(self, paths: DigestPaths):
        self.root = paths.digests_dir.resolve()
        self.store = FeedbackStore(paths.state_dir)
        self.history = HistoryStore(paths.state_dir)
        self.ledger_file = paths.notice_ledger_file
        self._history_sync_lock = threading.Lock()
        self._history_sync_sig: tuple[tuple[str, int], ...] | None = None
        self.prefix = "/" + secrets.token_hex(24) + "/"
        self.last_use = time.monotonic()
        super().__init__(("127.0.0.1", 0), ReaderHandler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.timeout = 10

    def ensure_history_synced(self) -> None:
        days = issue_dates(self.root)
        sig_items: list[tuple[str, int]] = []
        for day in days:
            path = self.root / f"{day}.html"
            try:
                sig_items.append((day, path.stat().st_mtime_ns))
            except OSError:
                continue
        sig = tuple(sig_items)
        with self._history_sync_lock:
            if self._history_sync_sig == sig:
                return
            self.history.sync_digests_dir(self.root)
            self._history_sync_sig = sig

    def link(self, target: Path) -> str:
        return self.origin + self.prefix + target.resolve().relative_to(self.root).as_posix()

    def synced_todos(self) -> list[dict[str, Any]]:
        if self.ledger_file.is_file():
            try:
                ledger = NoticeLedgerStore(self.ledger_file).load()
                return [t.model_dump(mode="json") for t in self.store.sync_todos_with_ledger(ledger)]
            except (OSError, ValueError, StateCorruptedError):
                pass
        return [t.model_dump(mode="json") for t in self.store.list_todos()]


class ReaderHandler(BaseHTTPRequestHandler):
    server: ReaderServer
    timeout = 8

    def log_message(self, *args: object) -> None:
        # Do not log private file names, feedback, or the temporary session URL.
        pass

    def _route(self) -> str:
        if self.headers.get("Host") != self.server.origin[7:]:
            return ""
        path = urlsplit(self.path).path
        return path.removeprefix(self.server.prefix) if path.startswith(self.server.prefix) else ""

    def _reply(self, status: int, body: bytes = b"", mime: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.end_headers()
        if body:
            self.wfile.write(body)
        if status == 200:
            self.server.last_use = time.monotonic()

    def _query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.path).query, keep_blank_values=False)

    def _qparam(self, query: dict[str, list[str]], name: str, default: str = "") -> str:
        vals = query.get(name)
        return vals[0].strip() if vals else default

    def do_GET(self) -> None:
        route = self._route()
        if route == "ping":
            self._reply(200, b'{"ok":true}')
            return
        if route in {"feedback", "calendar", "preferences", "todos", "settings"}:
            try:
                if route == "calendar":
                    data: Any = {"days": issue_dates(self.server.root), "read": self.server.store.read_days()}
                elif route == "preferences":
                    prefs = ReadingPreferences(
                        self.server.store.read(limit=200),
                        dismissed_items=self.server.store.read_dismissed_triage(limit=200),
                    )
                    data = {"signals": len(prefs.signals), "labels": prefs.labels}
                elif route == "todos":
                    data = {
                        "triage": self.server.store.get_triage_map(),
                        "todos": self.server.synced_todos(),
                    }
                elif route == "settings":
                    data = self.server.store.get_settings()
                else:
                    data = [item.model_dump(mode="json") for item in self.server.store.read()]
                self._reply(200, json.dumps(data, ensure_ascii=False).encode())
            except (OSError, sqlite3.Error, ValueError):
                self._reply(503)
            return
        if route in {"clusters", "search", "omnibus", "resources", "topics"}:
            try:
                query = self._query()
                if route == "clusters":
                    day = self._qparam(query, "day")
                    if not day:
                        days = issue_dates(self.server.root)
                        day = days[-1] if days else ""
                    if day and not _DATE_RE.fullmatch(day):
                        self._reply(400)
                        return
                    self.server.ensure_history_synced()
                    data = self.server.history.get_clustered_day(day)
                elif route == "search":
                    q = self._qparam(query, "q")
                    scope = self._qparam(query, "scope", "current")
                    day = self._qparam(query, "day")
                    start = self._qparam(query, "start")
                    end = self._qparam(query, "end")
                    item_type = self._qparam(query, "type", "all")
                    view = self._qparam(query, "view", "topic")
                    group = self._qparam(query, "group")
                    if (
                        scope not in _SEARCH_SCOPES
                        or item_type not in _SEARCH_TYPES
                        or view not in _SEARCH_VIEWS
                        or (day and not _DATE_RE.fullmatch(day))
                        or (start and not _DATE_RE.fullmatch(start))
                        or (end and not _DATE_RE.fullmatch(end))
                    ):
                        self._reply(400)
                        return
                    self.server.ensure_history_synced()
                    data = self.server.history.search(
                        q=q,
                        scope=scope,
                        current_day=day,
                        start_day=start,
                        end_day=end,
                        item_type=item_type,
                        view=view,
                        group=group,
                    )
                elif route == "omnibus":
                    preset = self._qparam(query, "preset", "3d")
                    day = self._qparam(query, "day")
                    start = self._qparam(query, "start")
                    end = self._qparam(query, "end")
                    if (
                        preset not in _OMNIBUS_PRESETS
                        or (day and not _DATE_RE.fullmatch(day))
                        or (start and not _DATE_RE.fullmatch(start))
                        or (end and not _DATE_RE.fullmatch(end))
                    ):
                        self._reply(400)
                        return
                    self.server.ensure_history_synced()
                    data = self.server.history.build_omnibus(
                        preset=preset,
                        current_day=day,
                        start_day=start,
                        end_day=end,
                        read_days=self.server.store.read_days(),
                        todos=self.server.synced_todos(),
                        triage_map=self.server.store.get_triage_map(),
                    )
                elif route == "resources":
                    rtype = self._qparam(query, "type", "all")
                    group = self._qparam(query, "group")
                    start = self._qparam(query, "start")
                    end = self._qparam(query, "end")
                    q = self._qparam(query, "q")
                    sort = self._qparam(query, "sort", "time")
                    if (
                        rtype not in _RESOURCE_TYPES
                        or sort not in _RESOURCE_SORTS
                        or (start and not _DATE_RE.fullmatch(start))
                        or (end and not _DATE_RE.fullmatch(end))
                    ):
                        self._reply(400)
                        return
                    self.server.ensure_history_synced()
                    data = self.server.history.query_resources(
                        resource_type=rtype,
                        group=group,
                        start_day=start,
                        end_day=end,
                        q=q,
                        sort=sort,
                    )
                else:
                    filter_mode = self._qparam(query, "filter", "all")
                    day = self._qparam(query, "day")
                    if filter_mode not in _TOPIC_FILTERS or (day and not _DATE_RE.fullmatch(day)):
                        self._reply(400)
                        return
                    self.server.ensure_history_synced()
                    data = self.server.history.list_topics(filter_mode=filter_mode, current_day=day)
                self._reply(200, json.dumps(data, ensure_ascii=False).encode())
            except (OSError, sqlite3.Error, ValueError):
                self._reply(503)
            return
        if not (_REPORT.fullmatch(route) or _IMAGE.fullmatch(route)):
            self._reply(404)
            return
        try:
            path = (self.server.root / route).resolve()
            if not path.is_relative_to(self.server.root) or not path.is_file():
                self._reply(404)
                return
            mime = _MIME_OVERRIDES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]
            content = path.read_bytes()
            if path.suffix == ".html":
                # Each launch uses a fresh port. Apply saved choices before the first paint.
                try:
                    appearance = self.server.store.appearance()
                except (OSError, sqlite3.Error):
                    appearance = {}
                if appearance:
                    attrs = "".join(f' data-{key}="{value}"' for key, value in appearance.items())
                    content = content.replace(b'<html lang="zh-CN">', f'<html lang="zh-CN"{attrs}>'.encode(), 1)
            self._reply(200, content, mime or "application/octet-stream")
        except OSError:
            self._reply(404)

    def do_POST(self) -> None:
        route = self._route()
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 256 * 1024:
                self._reply(413)
                return
            # Drain a bounded body before replying. Closing with unread bytes can reset a Windows socket.
            body = self.rfile.read(length)
            if (
                route not in {
                    "feedback",
                    "read",
                    "read/batch",
                    "appearance",
                    "triage",
                    "todo",
                    "settings",
                    "topics/follow",
                    "topics/override",
                }
                or self.headers.get("Origin") != self.server.origin
            ):
                self._reply(403)
                return
            if self.headers.get_content_type() != "application/json":
                self._reply(415)
                return
            if route == "appearance":
                choice = json.loads(body)
                if not isinstance(choice, dict) or set(choice) != {"name", "value"}:
                    self._reply(400)
                    return
                self.server.store.set_appearance(choice["name"], choice["value"])
                self._reply(200, b"{}")
                return
            if route == "read":
                day = json.loads(body)
                if not isinstance(day, str) or day not in issue_dates(self.server.root):
                    self._reply(400)
                    return
                self.server.store.mark_read(day)
                self._reply(200, b"{}")
                return
            if route == "read/batch":
                payload = json.loads(body)
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {"days"}
                    or not isinstance(payload["days"], list)
                    or not 0 < len(payload["days"]) <= 366
                ):
                    self._reply(400)
                    return
                valid_days = set(issue_dates(self.server.root))
                cleaned_days: list[str] = []
                for raw_day in payload["days"]:
                    if not isinstance(raw_day, str) or raw_day.strip() not in valid_days:
                        self._reply(400)
                        return
                    cleaned_days.append(raw_day.strip())
                read = self.server.store.mark_read_batch(cleaned_days)
                self._reply(200, json.dumps({"ok": True, "read": read}, ensure_ascii=False).encode())
                return
            if route == "topics/follow":
                payload = json.loads(body)
                if (
                    not isinstance(payload, dict)
                    or not {"topic_id", "action"}.issubset(payload)
                    or not set(payload).issubset(
                        {"topic_id", "action", "title", "last_seen_day", "last_update_day", "last_entry_count"}
                    )
                ):
                    self._reply(400)
                    return
                topic_id = payload.get("topic_id")
                action = payload.get("action")
                title = payload.get("title", "")
                last_seen_day = payload.get("last_seen_day", "")
                last_update_day = payload.get("last_update_day", "")
                last_entry_count = payload.get("last_entry_count", 0)
                if (
                    not isinstance(topic_id, str)
                    or not 0 < len(topic_id.strip()) <= 160
                    or action not in _FOLLOW_ACTIONS
                    or not isinstance(title, str)
                    or len(title) > 256
                    or not isinstance(last_seen_day, str)
                    or not isinstance(last_update_day, str)
                    or isinstance(last_entry_count, bool)
                    or not isinstance(last_entry_count, int)
                    or last_entry_count < 0
                ):
                    self._reply(400)
                    return
                self.server.ensure_history_synced()
                tracking = self.server.history.set_topic_tracking(
                    topic_id.strip(),
                    action,
                    title=title.strip(),
                    last_seen_day=last_seen_day.strip(),
                    last_update_day=last_update_day.strip(),
                    last_entry_count=last_entry_count,
                )
                self._reply(200, json.dumps({"ok": True, "tracking": tracking}, ensure_ascii=False).encode())
                return
            if route == "topics/override":
                payload = json.loads(body)
                if (
                    not isinstance(payload, dict)
                    or "action" not in payload
                    or not set(payload).issubset({"action", "topic_id", "target_topic_id", "entry_key"})
                ):
                    self._reply(400)
                    return
                action = payload.get("action")
                if action not in _OVERRIDE_ACTIONS:
                    self._reply(400)
                    return
                clean_payload: dict[str, str] = {}
                for field_name in ("topic_id", "target_topic_id", "entry_key"):
                    if field_name in payload and payload[field_name] is not None:
                        val = payload[field_name]
                        if not isinstance(val, str) or len(val.strip()) > 160:
                            self._reply(400)
                            return
                        clean_payload[field_name] = val.strip()
                if action == "split" and (not clean_payload.get("topic_id") or not clean_payload.get("entry_key")):
                    self._reply(400)
                    return
                if action == "merge" and (
                    not clean_payload.get("topic_id") or not clean_payload.get("target_topic_id")
                ):
                    self._reply(400)
                    return
                if action == "reset" and not (clean_payload.get("topic_id") or clean_payload.get("entry_key")):
                    self._reply(400)
                    return
                self.server.ensure_history_synced()
                override = self.server.history.add_override(action, clean_payload)
                self._reply(200, json.dumps({"ok": True, "override": override}, ensure_ascii=False).encode())
                return
            if route == "triage":
                payload = json.loads(body)
                if (
                    not isinstance(payload, dict)
                    or not {"key", "action"}.issubset(payload)
                    or not set(payload).issubset({"key", "action", "item"})
                ):
                    self._reply(400)
                    return
                triage, _ = self.server.store.apply_triage(
                    payload["key"],
                    payload["action"],
                    payload.get("item"),
                )
                reply_data = {"triage": triage, "todos": self.server.synced_todos()}
                self._reply(200, json.dumps(reply_data, ensure_ascii=False).encode())
                return
            if route == "todo":
                payload = json.loads(body)
                if not isinstance(payload, dict) or set(payload) != {"id", "action"}:
                    self._reply(400)
                    return
                self.server.store.update_todo(payload["id"], payload["action"])
                reply_data = {"todos": self.server.synced_todos()}
                self._reply(200, json.dumps(reply_data, ensure_ascii=False).encode())
                return
            if route == "settings":
                payload = json.loads(body)
                if (
                    not isinstance(payload, dict)
                    or not payload
                    or not set(payload).issubset({"shortcuts", "curation", "action", "scope", "reset"})
                ):
                    self._reply(400)
                    return
                reset_val: Any = False
                if "action" in payload:
                    if payload["action"] != "reset":
                        self._reply(400)
                        return
                    reset_val = payload.get("scope", "all")
                elif "reset" in payload:
                    reset_val = payload["reset"]
                updated = self.server.store.save_settings(
                    shortcuts=payload.get("shortcuts"),
                    curation=payload.get("curation"),
                    reset=reset_val,
                )
                self._reply(200, json.dumps(updated, ensure_ascii=False).encode())
                return
            item = Feedback.model_validate_json(body)
            saved = self.server.store.save(item)
            self._reply(200, saved.model_dump_json().encode())
        except FeedbackConflict:
            self._reply(409)
        except LookupError:
            self._reply(404)
        except ValueError:
            self._reply(400)
        except (OSError, sqlite3.Error):
            self._reply(503)


def open_reader(paths: DigestPaths, target: Path) -> None:
    """Serve only while the desktop reader is being used. Exit after 30 idle minutes."""
    with ReaderServer(paths) as server:
        if not webbrowser.open(server.link(target)):
            raise OSError("无法打开默认浏览器")
        while time.monotonic() - server.last_use < 30 * 60:
            server.handle_request()

