# -*- coding: utf-8 -*-
"""Sequential HTTP client for QCE (``http://127.0.0.1:40653``).

Never prints, logs, or persists the QCE Access Token outside local memory.
"""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from ..models import SHANGHAI_TZ
from ..paths import resolve_qce_export_staging_dir, resolve_qce_resources_dir, resolve_qce_security_file


class QceError(RuntimeError):
    """Base error for QCE HTTP operations."""


class QceUnavailableError(QceError):
    """Raised when QCE HTTP server cannot be reached or is unhealthy."""


class QceAuthError(QceError):
    """Raised when QCE security token is missing or rejected (401/403)."""


class QceLoginRequiredError(QceError):
    """Raised when QCE reports QQ desktop client is offline / needs login."""


class QceApiError(QceError):
    """Raised on non-auth HTTP or task execution errors from QCE."""


@dataclass(frozen=True)
class ExportMediaResult:
    """Result of a targeted ``POST /api/messages/export`` run."""

    task_id: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    exported_files_by_md5: dict[str, Path] = field(default_factory=dict)
    exported_files_by_name: dict[str, Path] = field(default_factory=dict)
    downloaded_count: int = 0
    failed_count: int = 0


def _read_qce_token(security_file: Path) -> str:
    if not security_file.is_file():
        raise QceAuthError(f"未找到 QCE 安全配置文件: {security_file}")
    try:
        payload = json.loads(security_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise QceAuthError(f"无法解析 QCE 安全配置文件: {exc}") from exc
    token = str(payload.get("accessToken") or "").strip()
    if not token:
        raise QceAuthError("QCE 安全配置中缺少 accessToken")
    return token


def _extract_md5_from_export_name(filename: str) -> str:
    stem = Path(filename).stem.lower()
    if "_" in stem:
        head = stem.split("_", 1)[0]
        if len(head) == 32 and all(c in "0123456789abcdef" for c in head):
            return head
    if len(stem) == 32 and all(c in "0123456789abcdef" for c in stem):
        return stem
    return ""


class QceClient:
    """Sequential QCE HTTP API client covering /health, /fetch, /essence, and /export."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:40653",
        security_file: Path | None = None,
        export_staging_dir: Path | None = None,
        qce_resources_dir: Path | None = None,
        sequential_delay_ms: int = 150,
        timeout_seconds: float = 25.0,
        http_client: httpx.Client | None = None,
        token_override: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.security_file = security_file or resolve_qce_security_file()
        self.export_staging_dir = export_staging_dir or resolve_qce_export_staging_dir()
        self.qce_resources_dir = qce_resources_dir or resolve_qce_resources_dir()
        self.sequential_delay_ms = max(0, sequential_delay_ms)
        self.timeout_seconds = timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(base_url=self.base_url, timeout=timeout_seconds)
        self._token = token_override
        self._last_request_at = 0.0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "QceClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _get_token(self) -> str:
        if not self._token:
            self._token = _read_qce_token(self.security_file)
        return self._token

    def _pace(self) -> None:
        if self.sequential_delay_ms <= 0:
            return
        now = time.monotonic()
        elapsed_ms = (now - self._last_request_at) * 1000.0
        if self._last_request_at > 0 and elapsed_ms < self.sequential_delay_ms:
            time.sleep((self.sequential_delay_ms - elapsed_ms) / 1000.0)
        self._last_request_at = time.monotonic()

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        auth: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self._pace()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if auth:
            token = self._get_token()
            headers["Authorization"] = f"Bearer {token}"
            headers["X-Access-Token"] = token
        try:
            resp = self._client.request(
                method,
                path,
                json=body,
                headers=headers,
                timeout=timeout or self.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise QceUnavailableError(f"QCE 请求连接异常 ({method} {path}): {exc}") from exc

        if resp.status_code in (401, 403):
            raise QceAuthError(f"QCE 鉴权失败 (HTTP {resp.status_code})")

        try:
            data = resp.json()
        except ValueError as exc:
            raise QceApiError(f"QCE 返回非 JSON 响应 (HTTP {resp.status_code} {path})") from exc

        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
            err = data.get("error") if isinstance(data, dict) else {}
            msg = err.get("message") if isinstance(err, dict) else str(data)
            raise QceApiError(f"QCE 接口错误 ({method} {path}, HTTP {resp.status_code}): {msg}")

        return data if isinstance(data, dict) else {"data": data}

    def get_health(self) -> dict[str, Any]:
        """Call unauthenticated ``GET /health``."""
        payload = self._request_json("GET", "/health", auth=False, timeout=10.0)
        return dict(payload.get("data") or {})

    def wait_for_ready(
        self,
        cold_start_retries: int = 3,
        cold_start_wait_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Verify QCE is healthy and online, handling post-login lazy-load waits."""
        last_exc: Exception | None = None
        for attempt in range(max(1, cold_start_retries + 1)):
            try:
                health = self.get_health()
                if health.get("online") is False:
                    raise QceLoginRequiredError("QQ 客户端未在线，请先扫码登录")
                if str(health.get("status") or "").lower() == "healthy":
                    return health
            except QceLoginRequiredError:
                raise
            except QceError as exc:
                last_exc = exc
            if attempt < cold_start_retries:
                time.sleep(max(0.5, cold_start_wait_seconds))
        if last_exc:
            raise last_exc
        raise QceUnavailableError("QCE 健康检查未通过")

    def fetch_messages(
        self,
        chat_id: str,
        since: datetime,
        until: datetime,
        *,
        page_size: int = 100,
        max_windows: int = 40,
    ) -> list[dict[str, Any]]:
        """Fetch all group messages in ``[since, until]`` handling QCE's 500-msg cap.

        ``POST /api/messages/fetch`` expects unix **milliseconds** in ``filter``,
        returns messages newest-first, and caps ``totalCount`` at 500 per query.
        """
        start_ms = int(since.astimezone(SHANGHAI_TZ).timestamp() * 1000)
        end_ms = int(until.astimezone(SHANGHAI_TZ).timestamp() * 1000)
        if end_ms <= start_ms:
            return []

        per_page = min(max(1, page_size), 100)
        seen_by_id: dict[str, dict[str, Any]] = {}
        current_end_ms = end_ms

        for _ in range(max_windows):
            if current_end_ms <= start_ms:
                break

            page = 1
            window_total_count = 0
            window_oldest_sec: int | None = None

            while True:
                payload = self._request_json(
                    "POST",
                    "/api/messages/fetch",
                    {
                        "peer": {"chatType": 2, "peerUid": str(chat_id), "guildId": ""},
                        "page": page,
                        "limit": per_page,
                        "filter": {"startTime": start_ms, "endTime": current_end_ms},
                    },
                )
                data = payload.get("data") or {}
                batch = data.get("messages") or []
                if page == 1:
                    window_total_count = int(data.get("totalCount") or 0)

                if not batch:
                    if page > 1 or window_total_count:
                        raise QceApiError("QCE 分页提前结束，消息可能被截断")
                    break

                for msg in batch:
                    if not isinstance(msg, dict):
                        continue
                    msg_id = str(msg.get("msgId") or "")
                    if msg_id:
                        seen_by_id[msg_id] = msg
                    try:
                        ts_sec = int(msg.get("msgTime") or 0)
                    except (TypeError, ValueError):
                        ts_sec = 0
                    if ts_sec > 0 and (window_oldest_sec is None or ts_sec < window_oldest_sec):
                        window_oldest_sec = ts_sec

                total_pages = int(data.get("totalPages") or 1)
                has_next = bool(data.get("hasNext"))
                if not has_next or page >= total_pages:
                    break
                page += 1

            # If QCE capped this window at 500 and hasn't reached start_ms yet, step backward.
            if window_total_count < 500:
                break
            if window_oldest_sec is None:
                raise QceApiError("QCE 满页缺少有效时间，消息可能被截断")
            next_end_ms = window_oldest_sec * 1000
            if next_end_ms >= current_end_ms or next_end_ms <= start_ms:
                raise QceApiError("QCE 在同一秒达到导出上限，消息可能被截断")
            current_end_ms = next_end_ms
        else:
            raise QceApiError("QCE 超出抓取窗口上限，消息可能被截断")

        def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
            try:
                ts = int(item.get("msgTime") or 0)
            except (TypeError, ValueError):
                ts = 0
            try:
                seq = int(item.get("msgSeq") or 0)
            except (TypeError, ValueError):
                seq = 0
            return ts, seq, str(item.get("msgId") or "")

        return sorted(seen_by_id.values(), key=_sort_key)

    def get_group_essence(self, chat_id: str) -> list[dict[str, Any]]:
        """Fetch pinned group essence messages via ``GET /api/groups/{chat_id}/essence``."""
        payload = self._request_json("GET", f"/api/groups/{chat_id}/essence")
        data = payload.get("data") or {}
        messages = data.get("messages") or []
        return [m for m in messages if isinstance(m, dict)]

    def list_groups(self) -> list[dict[str, Any]]:
        """Fetch joined group roster via ``GET /api/groups``."""
        payload = self._request_json("GET", "/api/groups")
        data = payload.get("data")
        if isinstance(data, dict):
            items = data.get("groups") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [item for item in items if isinstance(item, dict)]

    def _snapshot_qce_image_names(self) -> set[str]:
        if not self.qce_resources_dir.is_dir():
            return set()
        try:
            return {p.name for p in self.qce_resources_dir.iterdir() if p.is_file()}
        except OSError:
            return set()

    def _cleanup_qce_side_effects(
        self,
        task_id: str | None,
        run_staging_dir: Path,
        before_qce_images: set[str] | None,
    ) -> None:
        # Only this export's files are ours to clean up. Other QCE tasks can run concurrently.
        downloaded = {p.name for p in (run_staging_dir / "resources" / "images").glob("*") if p.is_file()}
        if task_id:
            try:
                self._request_json("DELETE", f"/api/tasks/{task_id}", timeout=10.0)
            except QceError:
                pass
        shutil.rmtree(run_staging_dir, ignore_errors=True)
        # Keep parent staging folder clean if empty.
        try:
            if self.export_staging_dir.is_dir() and not any(self.export_staging_dir.iterdir()):
                self.export_staging_dir.rmdir()
        except OSError:
            pass
        if before_qce_images is not None and self.qce_resources_dir.is_dir():
            try:
                for item in list(self.qce_resources_dir.iterdir()):
                    if item.is_file() and item.name in downloaded and item.name not in before_qce_images:
                        item.unlink(missing_ok=True)
            except OSError:
                pass

    def export_media_for_window(
        self,
        chat_id: str,
        start_sec: int,
        end_sec: int,
        dest_dir: Path | None,
        *,
        session_name: str = "qq_digest_media",
        poll_interval_seconds: float = 0.8,
        timeout_seconds: float = 60.0,
    ) -> ExportMediaResult:
        """Trigger QCE JSON export in ``[start_sec, end_sec]`` (unix SECONDS) to download missing images.

        With ``dest_dir=None`` only the JSON is requested, including shared chat rows.
        Otherwise copies downloaded images into external ``dest_dir``, deletes QCE task, and cleans
        ``Documents\\QQChatExporter\\exports\\_qq_digest_staging`` plus newly cached QCE copies.
        """
        run_tag = f"{chat_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
        run_staging_dir = (self.export_staging_dir / run_tag).resolve()
        run_staging_dir.mkdir(parents=True, exist_ok=True)
        # A forwarded chat can be read without downloading media or touching shared QQ caches.
        if dest_dir is not None:
            dest_dir.mkdir(parents=True, exist_ok=True)
        before_qce_images = self._snapshot_qce_image_names() if dest_dir is not None else None
        task_id: str | None = None

        try:
            body = {
                "peer": {
                    "chatType": 2,
                    "peerUid": str(chat_id),
                    "peerUin": str(chat_id),
                    "guildId": "",
                },
                "sessionName": session_name,
                "format": "JSON",
                "filter": {
                    "startTime": int(start_sec),
                    "endTime": int(end_sec),
                    "includeRecalled": False,
                },
                "options": {
                    "batchSize": 5000,
                    "includeResourceLinks": True,
                    "includeSystemMessages": False,
                    "filterPureImageMessages": False,
                    "prettyFormat": True,
                    "exportAsZip": False,
                    "embedAvatarsAsBase64": False,
                    "embedResourcesAsDataUri": False,
                    "preferGroupMemberName": True,
                    "debugExport": False,
                    "outputDir": str(run_staging_dir),
                    "skipDownloadResourceTypes": ["video", "audio", "file"] if dest_dir is not None
                    else ["video", "audio", "file", "image", "sticker", "avatar"],
                },
            }
            created = self._request_json("POST", "/api/messages/export", body, timeout=30.0)
            task_id = str((created.get("data") or {}).get("taskId") or "")
            if not task_id:
                raise QceApiError("QCE /api/messages/export 未返回 taskId")

            deadline = time.monotonic() + timeout_seconds
            task_data: dict[str, Any] = {}
            while time.monotonic() < deadline:
                polled = self._request_json("GET", f"/api/tasks/{task_id}", timeout=15.0)
                task_data = dict(polled.get("data") or {})
                status = str(task_data.get("status") or "").lower()
                if status == "completed":
                    break
                if status in ("failed", "cancelled"):
                    raise QceApiError(
                        f"QCE 导出任务 {task_id} 结束于 {status}: {task_data.get('error') or task_data.get('message')}"
                    )
                time.sleep(poll_interval_seconds)
            else:
                raise QceApiError(f"QCE 导出任务 {task_id} 超时 ({timeout_seconds}s)")

            exported_messages: list[dict[str, Any]] = []
            for json_file in sorted(run_staging_dir.glob("*.json")):
                try:
                    parsed = json.loads(json_file.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
                        exported_messages.extend(
                            m for m in parsed["messages"] if isinstance(m, dict)
                        )
                except Exception:
                    continue

            by_md5: dict[str, Path] = {}
            by_name: dict[str, Path] = {}
            img_dir = run_staging_dir / "resources" / "images"
            if dest_dir is not None and img_dir.is_dir():
                for src_file in sorted(img_dir.iterdir()):
                    if not src_file.is_file() or src_file.stat().st_size <= 0:
                        continue
                    dst_file = dest_dir / src_file.name
                    if not dst_file.exists():
                        shutil.copy2(src_file, dst_file)
                    md5 = _extract_md5_from_export_name(src_file.name)
                    if md5:
                        by_md5[md5] = dst_file
                    by_name[src_file.name.lower()] = dst_file
                    # Also index original suffix after `<md5>_`
                    if "_" in src_file.name:
                        orig_part = src_file.name.split("_", 1)[1].lower()
                        by_name[orig_part] = dst_file

            summary = task_data.get("resourceSummary") or {}
            return ExportMediaResult(
                task_id=task_id,
                messages=exported_messages,
                exported_files_by_md5=by_md5,
                exported_files_by_name=by_name,
                downloaded_count=int(summary.get("downloaded") or 0),
                failed_count=int(summary.get("failed") or 0),
            )
        finally:
            self._cleanup_qce_side_effects(task_id, run_staging_dir, before_qce_images)
