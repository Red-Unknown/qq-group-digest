# -*- coding: utf-8 -*-
"""Incremental state cursors, dedup ring buffers, and single-instance run lock."""

from __future__ import annotations

import ctypes
import json
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Sequence

from pydantic import BaseModel, ConfigDict, Field

from .models import NormalizedMessage, SHANGHAI_TZ
from .paths import atomic_write_text


class StateCorruptedError(RuntimeError):
    """Raised when ``digest_state.json`` cannot be parsed safely."""


class RunLockError(RuntimeError):
    """Raised when another active ``qq-digest`` run already holds ``run.lock``."""


class GroupCursorState(BaseModel):
    """Per-group incremental extraction checkpoint and dedup ring."""

    model_config = ConfigDict(extra="ignore")

    chat_id: str
    last_msg_ts: str | None = None
    last_msg_id: str | None = None
    last_msg_seq: int | None = None
    seen_msg_ids: list[str] = Field(default_factory=list)
    last_run_at: str | None = None
    last_status: str = "never"


class DigestState(BaseModel):
    """Persistent incremental state stored strictly outside the Obsidian Vault."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    last_digest_date: str | None = None
    last_successful_run_at: str | None = None
    last_essence_ids: list[str] = Field(default_factory=list)
    groups: dict[str, GroupCursorState] = Field(default_factory=dict)
    seen_image_hashes: dict[str, str] = Field(default_factory=dict)


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` belongs to a currently running OS process."""
    if pid <= 0:
        return False
    if os.name == "nt":
        synchronize = 0x00100000
        process_query_limited_info = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(synchronize | process_query_limited_info, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _parse_iso(ts_text: str) -> datetime:
    dt = datetime.fromisoformat(ts_text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt


class StateStore:
    """Manages atomic state persistence, deduplication, and single-instance locking."""

    def __init__(
        self,
        state_file: Path,
        lock_file: Path,
        seen_ring_size: int = 2000,
        max_image_hashes: int = 5000,
        stale_lock_seconds: int = 7200,
    ) -> None:
        self.state_file = state_file
        self.lock_file = lock_file
        self.seen_ring_size = seen_ring_size
        self.max_image_hashes = max_image_hashes
        self.stale_lock_seconds = stale_lock_seconds

    def load(self) -> DigestState:
        """Load state from disk or return a fresh ``DigestState`` on first run."""
        if not self.state_file.exists():
            return DigestState()
        try:
            raw_text = self.state_file.read_text(encoding="utf-8")
            return DigestState.model_validate_json(raw_text)
        except Exception as exc:
            raise StateCorruptedError(
                f"Corrupted state file at {self.state_file}: {exc}"
            ) from exc

    def save(self, state: DigestState) -> None:
        """Atomically persist state as UTF-8 JSON without BOM."""
        if len(state.seen_image_hashes) > self.max_image_hashes:
            keep = list(state.seen_image_hashes.items())[-self.max_image_hashes :]
            state.seen_image_hashes = dict(keep)
        payload = json.dumps(state.model_dump(mode="json"), ensure_ascii=False, indent=2)
        atomic_write_text(self.state_file, payload)

    def get_fetch_since(
        self,
        state: DigestState,
        chat_id: str,
        default_since: datetime,
        overlap_minutes: int = 5,
        floor_since: datetime | None = None,
    ) -> datetime:
        """Return incremental fetch start timestamp with overlap buffer.

        When ``cursor.last_msg_ts`` exists, backs up by ``overlap_minutes`` so
        boundary messages are re-checked via ``filter_unseen``. Optional
        ``floor_since`` clamps overly stale cursors (e.g., on daily runs).
        """
        cursor = state.groups.get(chat_id)
        if cursor is None or not cursor.last_msg_ts:
            return default_since
        cursor_dt = _parse_iso(cursor.last_msg_ts)
        buffered = cursor_dt - timedelta(minutes=max(0, overlap_minutes))
        if floor_since is not None:
            return max(buffered, floor_since)
        return buffered

    def filter_unseen(
        self,
        state: DigestState,
        chat_id: str,
        messages: Sequence[NormalizedMessage],
    ) -> list[NormalizedMessage]:
        """Deduplicate messages against both the persisted ring and within the batch."""
        cursor = state.groups.get(chat_id)
        seen = set(cursor.seen_msg_ids) if cursor else set()
        result: list[NormalizedMessage] = []
        for msg in messages:
            if msg.message_id in seen:
                continue
            seen.add(msg.message_id)
            result.append(msg)
        return result

    def advance_group_cursor(
        self,
        state: DigestState,
        chat_id: str,
        messages: Sequence[NormalizedMessage],
        run_at: datetime,
        status: str = "ok",
    ) -> None:
        """Update one group's run status and, if supplied, acknowledge messages.

        An empty batch records the run time and status without moving the
        message watermark or changing the seen-ID ring. For nonempty batches
        the watermark never goes backwards and dedup history stays bounded.
        This only changes the in-memory state; the caller decides when to save.
        """
        cursor = state.groups.get(chat_id) or GroupCursorState(chat_id=chat_id)
        cursor.last_run_at = run_at.astimezone(SHANGHAI_TZ).isoformat()
        cursor.last_status = status

        if messages:
            ordered = sorted(messages, key=lambda m: (m.timestamp, m.message_id))
            newest = ordered[-1]
            current_dt = _parse_iso(cursor.last_msg_ts) if cursor.last_msg_ts else None
            if current_dt is None or newest.timestamp >= current_dt:
                cursor.last_msg_ts = newest.timestamp.astimezone(SHANGHAI_TZ).isoformat()
                cursor.last_msg_id = newest.message_id
                if newest.msg_seq is not None:
                    cursor.last_msg_seq = newest.msg_seq

            ring = list(cursor.seen_msg_ids)
            ring_set = set(ring)
            for msg in ordered:
                if msg.message_id not in ring_set:
                    ring.append(msg.message_id)
                    ring_set.add(msg.message_id)
            if len(ring) > self.seen_ring_size:
                ring = ring[-self.seen_ring_size :]
            cursor.seen_msg_ids = ring

        state.groups[chat_id] = cursor

    def mark_digest_completed(
        self,
        state: DigestState,
        digest_date: str,
        finished_at: datetime,
    ) -> None:
        """Record digest completion metadata prior to saving state."""
        state.last_digest_date = digest_date
        state.last_successful_run_at = finished_at.astimezone(SHANGHAI_TZ).isoformat()

    def _try_break_stale_lock(self) -> bool:
        try:
            payload = json.loads(self.lock_file.read_text(encoding="utf-8"))
        except Exception:
            try:
                age = datetime.now(timezone.utc).timestamp() - self.lock_file.stat().st_mtime
                if age > self.stale_lock_seconds:
                    self.lock_file.unlink(missing_ok=True)
                    return True
            except OSError:
                pass
            return False

        pid = int(payload.get("pid") or 0)
        if pid and _is_pid_alive(pid):
            started = payload.get("started_at", "unknown")
            started_dt = None
            try:
                started_dt = _parse_iso(str(started))
            except Exception:
                started_dt = None
            if started_dt is not None:
                age = (datetime.now(SHANGHAI_TZ) - started_dt).total_seconds()
                if age <= self.stale_lock_seconds:
                    return False
            else:
                return False

        self.lock_file.unlink(missing_ok=True)
        return True

    @contextmanager
    def acquire_run_lock(self) -> Iterator[Path]:
        """Acquire exclusive process lockfile; recover stale dead-PID locks safely."""
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "started_at": datetime.now(SHANGHAI_TZ).isoformat(),
            },
            ensure_ascii=False,
        ).encode("utf-8")

        for _ in range(2):
            try:
                fd = os.open(self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._try_break_stale_lock():
                    continue
                raise RunLockError(f"Another qq-digest run is active (lock: {self.lock_file})")
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            break
        else:
            raise RunLockError(f"Unable to acquire run lock: {self.lock_file}")

        try:
            yield self.lock_file
        finally:
            try:
                current = json.loads(self.lock_file.read_text(encoding="utf-8"))
                if int(current.get("pid") or 0) == os.getpid():
                    self.lock_file.unlink(missing_ok=True)
            except FileNotFoundError:
                pass
            except Exception:
                self.lock_file.unlink(missing_ok=True)
