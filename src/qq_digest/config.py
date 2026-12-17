# -*- coding: utf-8 -*-
"""YAML configuration loading, validation, and strict allowlist enforcement."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import GroupConfig, GroupProfile
from .paths import atomic_write_text, build_paths


class AiProviderConfig(BaseModel):
    """OpenAI-compatible endpoint and model configuration (secrets stay in env vars)."""

    model_config = ConfigDict(extra="ignore")

    name: str
    base_url: str
    api_key_env: str
    model: str
    timeout_seconds: float = 60.0
    max_tokens: int = 4096
    temperature: float | None = 0.2
    supports_json_object: bool = True
    extra_body: dict[str, Any] = Field(default_factory=dict)


class AiSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text_primary: AiProviderConfig
    text_fallbacks: list[AiProviderConfig] = Field(default_factory=list)
    vlm_primary: AiProviderConfig
    max_vlm_images_per_run: int = 36
    max_threads_per_group: int = 40


class IngestSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    qce_base_url: str = "http://127.0.0.1:40653"
    qce_security_file: str | None = None
    qce_export_staging_dir: str | None = None
    qq_nt_data_root: str | None = None
    default_lookback_hours: int = 24
    max_cursor_catchup_hours: int = 72
    cursor_overlap_minutes: int = 5
    sequential_delay_ms: int = 150
    page_size: int = 500
    cold_start_retries: int = 3
    cold_start_wait_seconds: float = 5.0
    enable_qqdata_fallback: bool = True


class PipelineSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    study_thread_gap_minutes: int = 45
    default_thread_gap_minutes: int = 20
    max_messages_per_thread: int = 40
    seen_msg_ring_size: int = 2000


class MediaSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    max_images_per_digest: int = 40
    max_image_width: int = 1400
    static_quality: int = 85
    static_format: Literal["webp", "jpeg"] = "webp"
    max_gif_bytes: int = 2_000_000
    assets_retention_days: int = 21
    max_assets_mb: int = 150
    raw_retention_days: int = 7
    staging_retention_days: int = 7
    max_staging_mb: int = 500


class ScheduleSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    timezone: str = "Asia/Shanghai"
    daily_time: str = "21:00"
    task_name: str = "QQGroupDailyDigest"


class NotifySettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enable_toast: bool = True
    enable_failure_toast: bool = True
    desktop_shortcut_name: str = "今日QQ群日报.lnk"
    protocol_scheme: str = "qqdigest"
    obsidian_vault_name: str | None = None
    obsidian_rel_path: str | None = None


class AppSettings(BaseModel):
    """Top-level application settings loaded from ``config/settings.yaml``."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    runtime_data_dir: str | None = None
    ingest: IngestSettings = Field(default_factory=IngestSettings)
    pipeline: PipelineSettings = Field(default_factory=PipelineSettings)
    media: MediaSettings = Field(default_factory=MediaSettings)
    ai: AiSettings
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    notify: NotifySettings = Field(default_factory=NotifySettings)


class GroupsRegistry(BaseModel):
    """Explicit group allowlist and denylist loaded from ``config/groups.yaml``."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    unlisted_policy: Literal["skip"] = "skip"
    denylist_chat_ids: list[str] = Field(default_factory=list)
    groups: list[GroupConfig] = Field(default_factory=list)

    @field_validator("denylist_chat_ids", mode="before")
    @classmethod
    def _coerce_denylist(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("denylist_chat_ids must be a list")
        return [str(item).strip() for item in value if str(item).strip()]

    @model_validator(mode="after")
    def _validate_unique_chat_ids(self) -> "GroupsRegistry":
        seen: set[str] = set()
        for group in self.groups:
            if group.chat_id in seen:
                raise ValueError(f"Duplicate chat_id in groups.yaml: {group.chat_id}")
            seen.add(group.chat_id)
        return self

    def get_group(self, chat_id: str) -> GroupConfig | None:
        target = str(chat_id).strip()
        for group in self.groups:
            if group.chat_id == target:
                return group
        return None

    def is_allowed(self, chat_id: str) -> bool:
        target = str(chat_id).strip()
        if target in self.denylist_chat_ids:
            return False
        group = self.get_group(target)
        if group is None:
            return False
        return group.enabled and group.profile != GroupProfile.SKIP

    def active_groups(self) -> list[GroupConfig]:
        denied = set(self.denylist_chat_ids)
        return [
            group
            for group in self.groups
            if group.enabled and group.profile != GroupProfile.SKIP and group.chat_id not in denied
        ]


def _read_yaml_mapping(path: Path) -> dict:
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root must be a mapping: {path}")
    return raw


def _deep_merge_dict(base: dict, override: dict) -> dict:
    """Recursively merge ``override`` onto ``base`` (dicts merge, scalars/lists replace)."""
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dict(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_settings(path: Path | None = None, *, include_local: bool = True) -> AppSettings:
    """Load and validate ``config/settings.yaml`` with optional ``settings.local.yaml`` override."""
    target = path or build_paths().settings_file
    merged = _read_yaml_mapping(target)
    if include_local:
        local_override = target.with_name("settings.local.yaml")
        if local_override.is_file():
            merged = _deep_merge_dict(merged, _read_yaml_mapping(local_override))
    return AppSettings.model_validate(merged)


def load_groups(path: Path | None = None) -> GroupsRegistry:
    """Load and validate ``config/groups.yaml``."""
    target = path or build_paths().groups_file
    if not target.is_file():
        raise FileNotFoundError(
            f"未找到群白名单配置文件: {target}。"
            "请先复制 config/groups.example.yaml 为 config/groups.yaml，"
            "或运行 groups-sync 自动拉取群列表。"
        )
    return GroupsRegistry.model_validate(_read_yaml_mapping(target))


def save_groups(registry: GroupsRegistry, path: Path | None = None) -> Path:
    """Persist ``config/groups.yaml`` atomically as UTF-8 without BOM."""
    target = path or build_paths().groups_file
    payload = registry.model_dump(mode="json")
    rendered = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, default_flow_style=False)
    atomic_write_text(target, rendered)
    return target
