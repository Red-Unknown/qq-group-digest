# -*- coding: utf-8 -*-
"""Black-box wrapper around the local ``qqdata`` CLI for health checks, group discovery, and fallback fetch."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from ..models import SHANGHAI_TZ

_LOGIN_LINE_RE = re.compile(r"当前\s*QQ[:：]\s*(\d+)\s*(.*)")


class QqdataError(RuntimeError):
    """Base exception for ``qqdata`` CLI failures."""


class QqLoginRequiredError(QqdataError):
    """Raised on exit code 3 when desktop QQ needs QR scan login."""


class QqdataAmbiguousError(QqdataError):
    """Raised on exit code 2 when target group/contact query matches multiple items."""

    def __init__(self, message: str, matches: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.matches = matches or []


class QqdataCommandError(QqdataError):
    """Raised on exit code 4 or unexpected non-zero ``qqdata`` failure."""


@dataclass(frozen=True)
class QqdataHealthResult:
    """Structured result parsed from ``qqdata health``."""

    reachable: bool
    authenticated: bool
    online: bool
    uin: str = ""
    nickname: str = ""
    mode: str = ""
    raw_output: str = ""
    exit_code: int = 0
    needs_login: bool = False
    matches: list[dict[str, Any]] = field(default_factory=list)


def _utf8_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _parse_json_from_text(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _parse_health_stdout(stdout: str) -> tuple[bool, bool, bool, str, str, str]:
    reachable = "qce reachable: pass" in stdout.lower()
    authenticated = "authenticated: pass" in stdout.lower()
    online = "qq online: true" in stdout.lower()
    mode = ""
    mode_match = re.search(r"mode=([a-zA-Z0-9_-]+)", stdout)
    if mode_match:
        mode = mode_match.group(1)
    uin, nick = "", ""
    qq_match = _LOGIN_LINE_RE.search(stdout)
    if qq_match:
        uin = qq_match.group(1).strip()
        nick = qq_match.group(2).strip()
    return reachable, authenticated, online, uin, nick, mode


class QqdataCli:
    """Safe black-box ``qqdata`` CLI adapter resolving ``qqdata.CMD`` on Windows."""

    def __init__(
        self,
        executable: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._explicit_executable = executable
        self._runner = runner or subprocess.run

    def resolve_executable(self) -> str:
        """Resolve ``qqdata`` path (necessary on Windows where ``qqdata`` is ``qqdata.CMD``)."""
        if self._explicit_executable:
            return self._explicit_executable
        resolved = shutil.which("qqdata")
        if not resolved:
            raise QqdataCommandError(
                "未在 PATH 中找到 qqdata CLI（可选组件；若仅使用 QCE HTTP 服务可忽略）"
            )
        return resolved

    def _run(self, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        exe = self.resolve_executable()
        try:
            return self._runner(
                [exe, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_utf8_subprocess_env(),
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise QqdataCommandError(f"qqdata {' '.join(args)} 超时 ({timeout}s)") from exc
        except OSError as exc:
            raise QqdataCommandError(f"执行 qqdata 失败: {exc}") from exc

    def _raise_for_special_exit(self, proc: subprocess.CompletedProcess[str], cmd_label: str) -> None:
        payload = _parse_json_from_text(proc.stderr or "") or _parse_json_from_text(proc.stdout or "")
        status = str((payload or {}).get("status") or "").lower()
        if proc.returncode == 3 or status == "login_required":
            raise QqLoginRequiredError("QQ 登录态失效，请先打开 QQ 客户端扫码登录后重试")
        if proc.returncode == 2 or status == "ambiguous":
            matches = list((payload or {}).get("matches") or [])
            raise QqdataAmbiguousError(f"qqdata {cmd_label} 目标存在歧义", matches=matches)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise QqdataCommandError(f"qqdata {cmd_label} 失败 (exit={proc.returncode}): {detail[:300]}")

    def health(self, repair: bool = False, timeout: float = 30.0) -> QqdataHealthResult:
        """Run ``qqdata health`` (or ``qqdata health --repair``)."""
        args = ["health", "--repair"] if repair else ["health"]
        proc = self._run(args, timeout=timeout)
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        payload = _parse_json_from_text(proc.stderr or "") or _parse_json_from_text(proc.stdout or "")
        status = str((payload or {}).get("status") or "").lower()

        if proc.returncode == 3 or status == "login_required":
            return QqdataHealthResult(
                reachable=False,
                authenticated=False,
                online=False,
                raw_output=combined,
                exit_code=proc.returncode,
                needs_login=True,
            )
        if proc.returncode != 0:
            self._raise_for_special_exit(proc, " ".join(args))

        reachable, authenticated, online, uin, nick, mode = _parse_health_stdout(proc.stdout or "")
        return QqdataHealthResult(
            reachable=reachable,
            authenticated=authenticated,
            online=online,
            uin=uin,
            nickname=nick,
            mode=mode,
            raw_output=combined,
            exit_code=proc.returncode,
            needs_login=False,
        )

    def ensure_ready(
        self,
        cold_start_retries: int = 3,
        cold_start_wait_seconds: float = 5.0,
    ) -> QqdataHealthResult:
        """Check ``qqdata health``, repair once if unreachable, and wait through cold start."""
        res = self.health(repair=False)
        if res.needs_login:
            raise QqLoginRequiredError("QQ 登录态失效，请先扫码登录桌面 QQ")
        if res.reachable and res.authenticated and res.online:
            return res

        repaired = self.health(repair=True, timeout=60.0)
        if repaired.needs_login:
            raise QqLoginRequiredError("QQ 登录态失效，请先扫码登录桌面 QQ")
        if repaired.reachable and repaired.authenticated and repaired.online:
            return repaired

        for _ in range(max(0, cold_start_retries)):
            time.sleep(max(0.5, cold_start_wait_seconds))
            retry_res = self.health(repair=False)
            if retry_res.needs_login:
                raise QqLoginRequiredError("QQ 登录态失效，请先扫码登录桌面 QQ")
            if retry_res.reachable and retry_res.authenticated and retry_res.online:
                return retry_res

        raise QqdataCommandError(
            f"QCE 服务未就绪 (reachable={repaired.reachable}, auth={repaired.authenticated}, online={repaired.online})"
        )

    def list_groups(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        """Return compact group roster from ``qqdata groups --compact``."""
        proc = self._run(["groups", "--compact"], timeout=timeout)
        if proc.returncode != 0:
            self._raise_for_special_exit(proc, "groups --compact")
        text = (proc.stdout or "").strip()
        start = text.find("[")
        if start == -1:
            raise QqdataCommandError("qqdata groups --compact 未返回 JSON 数组")
        try:
            data = json.loads(text[start:])
        except json.JSONDecodeError as exc:
            raise QqdataCommandError(f"解析 qqdata groups 输出失败: {exc}") from exc
        if not isinstance(data, list):
            raise QqdataCommandError("qqdata groups --compact 返回格式非列表")
        return [item for item in data if isinstance(item, dict)]

    def fetch_group_jsonl(
        self,
        chat_id: str,
        since: datetime,
        until: datetime,
        output_file: Path,
        fetch_all: bool = True,
        timeout: float = 45.0,
        _depth: int = 0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch group messages via ``qqdata get --output <file>`` with 4000-cap bisection."""
        since_local = since.astimezone(SHANGHAI_TZ)
        until_local = until.astimezone(SHANGHAI_TZ)
        if until_local <= since_local:
            return [], False

        output_file.parent.mkdir(parents=True, exist_ok=True)
        args = [
            "get",
            "--group",
            str(chat_id),
            "--since",
            since_local.strftime("%Y-%m-%dT%H:%M:%S"),
            "--until",
            until_local.strftime("%Y-%m-%dT%H:%M:%S"),
            "--output",
            str(output_file),
        ]
        if fetch_all:
            args.append("--all")

        proc = self._run(args, timeout=timeout)
        if proc.returncode != 0:
            self._raise_for_special_exit(proc, f"get --group {chat_id}")

        rows: list[dict[str, Any]] = []
        if output_file.is_file():
            for line in output_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)

        stderr_meta = _parse_json_from_text(proc.stderr or "")
        stderr_truncated = bool(stderr_meta and stderr_meta.get("truncated"))
        # Phase 1 finding: qqdata get --all may silently cap at 4000 rows without stderr notice.
        hit_silent_cap = len(rows) >= 4000
        truncated = stderr_truncated or hit_silent_cap

        if truncated and _depth < 4 and (until_local - since_local) > timedelta(hours=1):
            mid = since_local + (until_local - since_local) / 2
            left_file = output_file.with_name(f"{output_file.stem}_l{_depth}.jsonl")
            right_file = output_file.with_name(f"{output_file.stem}_r{_depth}.jsonl")
            left_rows, left_trunc = self.fetch_group_jsonl(
                chat_id, since_local, mid, left_file, fetch_all=fetch_all, timeout=timeout, _depth=_depth + 1
            )
            right_rows, right_trunc = self.fetch_group_jsonl(
                chat_id, mid, until_local, right_file, fetch_all=fetch_all, timeout=timeout, _depth=_depth + 1
            )
            merged: dict[str, dict[str, Any]] = {}
            for row in [*left_rows, *right_rows]:
                msg_id = str(row.get("message_id") or "")
                if msg_id:
                    merged[msg_id] = row
            deduped = sorted(
                merged.values(),
                key=lambda r: (str(r.get("timestamp") or ""), str(r.get("message_id") or "")),
            )
            return deduped, (left_trunc or right_trunc)

        return rows, truncated
