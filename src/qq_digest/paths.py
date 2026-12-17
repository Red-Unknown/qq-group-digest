# -*- coding: utf-8 -*-
"""Vault vs external runtime path resolution and UTF-8 atomic file helpers."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_PROJECT_ROOT = "QQ_DIGEST_PROJECT_ROOT"
ENV_DATA_DIR = "QQ_DIGEST_DATA_DIR"


def resolve_project_root(override: str | Path | None = None) -> Path:
    """Resolve the project root directory."""
    if override is not None:
        return Path(override).expanduser().resolve()
    env_val = os.environ.get(ENV_PROJECT_ROOT, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    return DEFAULT_PROJECT_ROOT


def resolve_data_root(configured_dir: str | Path | None = None) -> Path:
    """Resolve the external runtime root directory (outside the project repository).

    Priority: ``QQ_DIGEST_DATA_DIR`` env var > configured setting > ``%LOCALAPPDATA%\\qq-group-digest``.
    """
    env_val = os.environ.get(ENV_DATA_DIR, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    if configured_dir is not None and str(configured_dir).strip():
        return Path(configured_dir).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return (base / "qq-group-digest").resolve()


@dataclass(frozen=True)
class DigestPaths:
    """Strongly separated paths for project curated artifacts and external runtime data."""

    project_root: Path
    data_root: Path

    @property
    def config_dir(self) -> Path:
        return self.project_root / "config"

    @property
    def settings_file(self) -> Path:
        return self.config_dir / "settings.yaml"

    @property
    def settings_local_file(self) -> Path:
        return self.config_dir / "settings.local.yaml"

    @property
    def groups_file(self) -> Path:
        return self.config_dir / "groups.yaml"

    @property
    def templates_dir(self) -> Path:
        return self.project_root / "templates"

    @property
    def digests_dir(self) -> Path:
        return self.project_root / "digests"

    @property
    def assets_root(self) -> Path:
        return self.digests_dir / "assets"

    @property
    def latest_html(self) -> Path:
        return self.digests_dir / "latest.html"

    @property
    def latest_md(self) -> Path:
        return self.digests_dir / "latest.md"

    def assets_dir_for(self, digest_date: str) -> Path:
        return self.assets_root / digest_date

    def digest_html_for(self, digest_date: str) -> Path:
        return self.digests_dir / f"{digest_date}.html"

    def digest_md_for(self, digest_date: str) -> Path:
        return self.digests_dir / f"{digest_date}.md"

    # ---- External runtime paths (outside Obsidian Vault / Syncthing) ----

    @property
    def raw_dir(self) -> Path:
        return self.data_root / "raw"

    @property
    def media_staging_dir(self) -> Path:
        return self.data_root / "media_staging"

    @property
    def state_dir(self) -> Path:
        return self.data_root / "state"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "digest_state.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "run.lock"

    @property
    def notice_ledger_file(self) -> Path:
        return self.state_dir / "notice_ledger.json"

    @property
    def history_db_file(self) -> Path:
        return self.state_dir / "history.sqlite3"

    @property
    def preview_dir(self) -> Path:
        return self.data_root / "preview"

    @property
    def logs_dir(self) -> Path:
        return self.data_root / "logs"

    @property
    def receipts_dir(self) -> Path:
        return self.logs_dir / "receipts"

    def ensure_runtime_dirs(self) -> None:
        """Create external runtime directories without touching the Obsidian Vault."""
        for folder in (
            self.data_root,
            self.raw_dir,
            self.media_staging_dir,
            self.state_dir,
            self.preview_dir,
            self.logs_dir,
            self.receipts_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)

    def ensure_vault_digest_dirs(self, digest_date: str | None = None) -> None:
        """Create in-Vault curated digest output directories when writing a real digest."""
        self.digests_dir.mkdir(parents=True, exist_ok=True)
        self.assets_root.mkdir(parents=True, exist_ok=True)
        if digest_date:
            self.assets_dir_for(digest_date).mkdir(parents=True, exist_ok=True)


def build_paths(
    configured_data_dir: str | Path | None = None,
    project_root: str | Path | None = None,
) -> DigestPaths:
    """Build a ``DigestPaths`` instance from env vars, optional config, and defaults."""
    return DigestPaths(
        project_root=resolve_project_root(project_root),
        data_root=resolve_data_root(configured_data_dir),
    )


def issue_dates(folder: Path) -> list[str]:
    """Only real dated HTML reports can be opened from the calendar."""
    days = []
    for path in folder.glob("????-??-??.html"):
        try:
            day = date.fromisoformat(path.stem)
            if day.isoformat() == path.stem and path.is_file() and path.stat().st_size:
                days.append(path.stem)
        except (OSError, ValueError):
            continue
    return sorted(days)


def resolve_qce_security_file(configured_path: str | Path | None = None) -> Path:
    """Return the path to QCE's local security file (never read or log its token here)."""
    if configured_path is not None and str(configured_path).strip():
        return Path(configured_path).expanduser().resolve()
    return (Path.home() / ".qq-chat-exporter" / "security.json").resolve()


def resolve_qce_export_staging_dir(configured_path: str | Path | None = None) -> Path:
    """Return QCE-allowed temporary export staging directory (inside Documents\\QQChatExporter\\exports)."""
    if configured_path is not None and str(configured_path).strip():
        return Path(configured_path).expanduser().resolve()
    return (
        Path.home() / "Documents" / "QQChatExporter" / "exports" / "_qq_digest_staging"
    ).resolve()


def resolve_qce_resources_dir() -> Path:
    """Return QCE's internal resource cache dir for post-export cleanup."""
    return (Path.home() / ".qq-chat-exporter" / "resources" / "images").resolve()


def resolve_qq_nt_data_root(configured_path: str | Path | None = None) -> Path | None:
    """Discover local QQ NT media cache root without hardcoding personal UINs."""
    if configured_path is not None and str(configured_path).strip():
        candidate = Path(configured_path).expanduser().resolve()
        return candidate if candidate.is_dir() else None

    candidates: list[Path] = [Path.home() / "Documents" / "Tencent Files"]
    for drive in ("C", "D", "E", "F"):
        drive_root = Path(f"{drive}:\\")
        if not drive_root.is_dir():
            continue
        candidates.extend(
            [
                drive_root / "Tencent Files",
                drive_root / "QQ" / "Tencent Files",
                drive_root / "QQ聊天消息" / "Tencent Files",
            ]
        )

    search_roots = tuple(dict.fromkeys(candidates))
    matches: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not child.name.isdigit():
                continue
            nt_data = child / "nt_qq" / "nt_data"
            if nt_data.is_dir():
                matches.append(nt_data)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    return max(matches, key=lambda p: p.stat().st_mtime)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes via a ``*.tmp`` staging file (ignored by Syncthing)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Atomically write UTF-8 text without BOM via ``*.tmp`` + ``os.replace``."""
    atomic_write_bytes(path, content.encode(encoding))
