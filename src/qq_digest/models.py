# -*- coding: utf-8 -*-
"""Canonical Pydantic v2 domain models for ingestion, media, AI synthesis, and output."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def _ensure_tz_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=SHANGHAI_TZ)
    return value


class GroupProfile(str, Enum):
    """Ingestion and curation sensitivity tier for a QQ group."""

    STUDY_NOTICE = "study_notice"
    TECH_CURATED = "tech_curated"
    FUN_SOCIAL = "fun_social"
    SKIP = "skip"


class GroupConfig(BaseModel):
    """Per-group explicit allowlist configuration keyed by exact numeric ``chat_id``."""

    model_config = ConfigDict(extra="ignore")

    chat_id: str
    name: str
    profile: GroupProfile = GroupProfile.SKIP
    enabled: bool = True
    member_count: int | None = None
    notes: str = ""
    include_essence: bool = True
    thread_gap_minutes: int | None = None
    boost_keywords: list[str] = Field(default_factory=list)
    mute_keywords: list[str] = Field(default_factory=list)
    max_images_per_day: int | None = None

    @field_validator("chat_id", mode="before")
    @classmethod
    def _coerce_chat_id(cls, value: object) -> str:
        text = str(value).strip()
        if not text:
            raise ValueError("chat_id must be a non-empty string")
        return text


class MediaKind(str, Enum):
    IMAGE = "image"
    STICKER = "sticker"
    MARKETFACE = "marketface"
    FILE = "file"
    VIDEO = "video"
    AUDIO = "audio"
    UNKNOWN = "unknown"


class MediaStatus(str, Enum):
    PENDING = "pending"
    RESOLVED = "resolved"
    UNAVAILABLE = "unavailable"
    SKIPPED = "skipped"


class MediaRef(BaseModel):
    """Unresolved media metadata extracted from QCE or qqdata message elements."""

    model_config = ConfigDict(extra="ignore")

    media_id: str
    kind: MediaKind = MediaKind.IMAGE
    md5: str = ""
    file_name: str = ""
    file_size: int | None = None
    width: int | None = None
    height: int | None = None
    source_url: str | None = None
    local_hint_path: str | None = None
    emoji_id: str | None = None
    package_id: str | None = None
    summary: str = ""

    @field_validator("md5", mode="before")
    @classmethod
    def _normalize_md5(cls, value: object) -> str:
        if value is None:
            return ""
        return str(value).strip().lower()


class ResolvedMedia(BaseModel):
    """Verified on-disk image/sticker asset or explicit unavailability record."""

    model_config = ConfigDict(extra="ignore")

    media_id: str
    kind: MediaKind = MediaKind.IMAGE
    status: MediaStatus
    tier: Literal["local_cache", "qce_export", "remote_url", "none"] = "none"
    sha256: str = ""
    detected_format: str = ""
    is_animated: bool = False
    width: int | None = None
    height: int | None = None
    byte_size: int = 0
    staging_path: str | None = None
    asset_rel_path: str | None = None
    asset_abs_path: str | None = None
    reason: str = ""


class LinkRef(BaseModel):
    """Structured URL reference parsed from message text or QQ ark cards."""

    model_config = ConfigDict(extra="ignore")

    url: str
    title: str = ""
    source: str = "text"


class FileRef(BaseModel):
    """Group file attachment metadata (e.g. lecture slides, docs, zips)."""

    model_config = ConfigDict(extra="ignore")

    file_name: str
    file_size: int | None = None
    file_id: str = ""
    ext: str = ""


class ForwardLine(BaseModel):
    """One line actually supplied by a forwarded chat card."""

    model_config = ConfigDict(extra="ignore")

    sender: str = ""
    text: str
    timestamp: str = ""
    is_reply: bool = False
    media_ids: list[str] = Field(default_factory=list)
    missing_image_count: int = 0
    nested_title: str = ""
    nested_total: int | None = None
    nested_lines: list[ForwardLine] = Field(default_factory=list)
    nested_expanded: bool = False


ForwardLine.model_rebuild()


class ForwardedChat(BaseModel):
    """Preview supplied by QQ, distinct from messages by the group member who shared it."""

    chat_id: str
    chat_name: str
    shared_by: str
    timestamp: str
    lines: list[ForwardLine] = Field(default_factory=list)
    total: int | None = None
    expanded: bool = False
    source_message_id: str = ""
    title: str = ""


class NormalizedMessage(BaseModel):
    """Unified internal message schema independent of QCE vs qqdata origin."""

    model_config = ConfigDict(extra="ignore")

    message_id: str
    msg_seq: int | None = None
    chat_id: str
    chat_name: str
    profile: GroupProfile = GroupProfile.SKIP
    timestamp: datetime
    sender_id: str = ""
    sender_uin: str = ""
    sender_name: str = ""
    is_self: bool = False
    mentions_me: bool = False
    msg_type: Literal[
        "text",
        "image",
        "reply",
        "forward",
        "file",
        "video",
        "audio",
        "marketface",
        "ark",
        "system",
        "unknown",
    ] = "text"
    text: str = ""
    reply_to_id: str | None = None
    reply_to_seq: int | None = None
    reply_preview: str = ""
    reply_sender: str = ""
    media_refs: list[MediaRef] = Field(default_factory=list)
    files: list[FileRef] = Field(default_factory=list)
    links: list[LinkRef] = Field(default_factory=list)
    forward_summary: str = ""
    forward_title: str = ""
    forward_lines: list[ForwardLine] = Field(default_factory=list)
    forward_total: int | None = None
    forward_expanded: bool = False
    is_at_all: bool = False
    is_essence: bool = False
    is_bot_or_spam: bool = False
    spam_reason: str = ""
    raw_source: Literal["qce", "qqdata"] = "qce"

    @field_validator("chat_id", mode="before")
    @classmethod
    def _coerce_chat_id(cls, value: object) -> str:
        return str(value).strip()

    @field_validator("timestamp", mode="after")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return _ensure_tz_datetime(value)


class MessageThread(BaseModel):
    """Coherent reply/time-window conversation cluster fed to AI or fallback extractor."""

    model_config = ConfigDict(extra="ignore")

    thread_id: str
    chat_id: str
    chat_name: str
    profile: GroupProfile
    start_time: datetime
    end_time: datetime
    messages: list[NormalizedMessage] = Field(default_factory=list)
    participants: list[str] = Field(default_factory=list)
    media_ids: list[str] = Field(default_factory=list)
    has_reply_chain: bool = False
    has_at_all: bool = False
    has_files: bool = False
    has_essence: bool = False
    char_count: int = 0

    @field_validator("start_time", "end_time", mode="after")
    @classmethod
    def _normalize_bounds(cls, value: datetime) -> datetime:
        return _ensure_tz_datetime(value)


class VlmAnnotation(BaseModel):
    """Multimodal image triage result produced by VLM or fallback marker."""

    model_config = ConfigDict(extra="ignore")

    media_id: str
    sha256: str = ""
    tag: Literal["useful_info", "funny_meme", "reaction", "noise", "unprocessed"] = "unprocessed"
    caption: str = ""
    ocr_text: str = ""
    confidence: float = 0.0
    model_used: str = ""
    standalone: bool | None = None
    title: str = ""


class QuoteTurn(BaseModel):
    """Single turn inside a preserved conversation snippet."""

    model_config = ConfigDict(extra="ignore")

    sender: str
    text: str
    timestamp: str = ""
    media_ids: list[str] = Field(default_factory=list)
    is_reply: bool = False
    is_self: bool = False
    reply_sender: str = ""
    reply_text: str = ""
    reply_index: int | None = None
    source_message_id: str = ""
    forward_title: str = ""
    forward_total: int | None = None
    forward_expanded: bool = False
    forward_lines: list[ForwardLine] = Field(default_factory=list)


class UsefulCategory(str, Enum):
    NOTICE_DDL = "notice_ddl"
    COURSE_RESOURCE = "course_resource"
    TECH_TOOL = "tech_tool"
    LIFE_INFO = "life_info"
    QA_DISCUSSION = "qa_discussion"


class UsefulImportance(str, Enum):
    URGENT = "urgent"
    IMPORTANT = "important"
    REFERENCE = "reference"


class UsefulEntry(BaseModel):
    """Actionable or informative digest item with source attribution and quote trail."""

    model_config = ConfigDict(extra="ignore")

    entry_id: str
    title: str
    summary: str
    category: UsefulCategory = UsefulCategory.TECH_TOOL
    importance: UsefulImportance = UsefulImportance.REFERENCE
    chat_id: str
    chat_name: str
    timestamp_range: str = ""
    deadline_text: str | None = None
    action_items: list[str] = Field(default_factory=list)
    links: list[LinkRef] = Field(default_factory=list)
    files: list[FileRef] = Field(default_factory=list)
    key_senders: list[str] = Field(default_factory=list)
    media_ids: list[str] = Field(default_factory=list)
    quote_turns: list[QuoteTurn] = Field(default_factory=list)
    source_message_ids: list[str] = Field(default_factory=list)
    mentions_me: bool = False
    needs_reply: bool = False
    self_participated: bool = False

    @property
    def is_notice(self) -> bool:
        """Shared rule for the reading list, the text digest and the desktop notification."""
        return (
            bool(self.deadline_text)
            or self.importance == UsefulImportance.URGENT
            or self.category == UsefulCategory.NOTICE_DDL and self.importance == UsefulImportance.IMPORTANT
        )


class FunCategory(str, Enum):
    BANTER = "banter"
    MEME_COMBO = "meme_combo"
    QUOTABLE = "quotable"
    STORY = "story"
    PICTURE = "picture"
    FORWARD = "forward"


class FunEntry(BaseModel):
    """Funny highlight, meme combo, or banter snippet preserving comedic context."""

    model_config = ConfigDict(extra="ignore")

    entry_id: str
    title: str
    summary: str
    category: FunCategory = FunCategory.BANTER
    chat_id: str
    chat_name: str
    timestamp_range: str = ""
    punchline: str = ""
    topic: str = ""
    quote_turns: list[QuoteTurn] = Field(default_factory=list)
    media_ids: list[str] = Field(default_factory=list)
    source_message_ids: list[str] = Field(default_factory=list)


class QuietGroupSummary(BaseModel):
    """One-line Zero-FOMO health entry for every monitored group."""

    model_config = ConfigDict(extra="ignore")

    chat_id: str
    chat_name: str
    profile: GroupProfile
    raw_count: int = 0
    filtered_bot_count: int = 0
    filtered_noise_count: int = 0
    useful_count: int = 0
    fun_count: int = 0
    status_label: Literal["quiet", "filtered_noise", "digested", "skipped", "error"] = "quiet"
    one_liner: str = ""
    error_message: str | None = None


class TopHighlight(BaseModel):
    """30-second study-break top summary block."""

    model_config = ConfigDict(extra="ignore")

    urgent_notices: list[str] = Field(default_factory=list)
    no_urgent_notice_message: str = "今日暂无课程/班级紧急通知，安心复习！"
    top_useful_takeaway: str = ""
    top_useful_entry_id: str | None = None
    top_fun_highlight: str = ""
    top_fun_entry_id: str | None = None
    top_fun_media_id: str | None = None


AmendmentStatus = Literal["confirmed_reschedule", "retracted", "conflict", "coverage_incomplete"]


class NoticeEvidence(BaseModel):
    """Grounded message evidence supporting a tracked notice or its cross-day update."""

    model_config = ConfigDict(extra="ignore")

    digest_date: str
    chat_id: str
    chat_name: str
    message_ids: list[str] = Field(default_factory=list)
    msg_seqs: list[int] = Field(default_factory=list)
    sender: str = ""
    timestamp: str = ""
    excerpt: str = ""
    deadline_text: str | None = None


class NoticeAmendment(BaseModel):
    """Cross-day reschedule, retraction, conflict, or coverage-incomplete alert."""

    model_config = ConfigDict(extra="ignore")

    amendment_id: str
    notice_key: str
    chat_id: str
    chat_name: str
    title: str
    status: AmendmentStatus
    previous_deadline: str | None = None
    effective_deadline: str | None = None
    summary: str
    origin_evidence: NoticeEvidence
    update_evidence: NoticeEvidence | None = None
    linked_entry_id: str | None = None
    match_basis: Literal["reply_id", "reply_seq", "reply_preview", "event_id", "group_error"]


class DailyDigest(BaseModel):
    """Complete compiled daily digest ready for HTML and Obsidian Markdown rendering."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = 1
    digest_date: str
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    mode: Literal["ai_full", "ai_partial_fallback", "extractive_fallback"] = "ai_full"
    degraded_reason: str | None = None
    stats: dict[str, int] = Field(default_factory=dict)
    highlights: TopHighlight = Field(default_factory=TopHighlight)
    notice_amendments: list[NoticeAmendment] = Field(default_factory=list)
    useful_entries: list[UsefulEntry] = Field(default_factory=list)
    fun_entries: list[FunEntry] = Field(default_factory=list)
    shared_chats: list[ForwardedChat] = Field(default_factory=list)
    quiet_groups: list[QuietGroupSummary] = Field(default_factory=list)
    media_map: dict[str, ResolvedMedia] = Field(default_factory=dict)
    vlm_annotations: dict[str, VlmAnnotation] = Field(default_factory=dict)

    @field_validator("generated_at", "window_start", "window_end", mode="after")
    @classmethod
    def _normalize_dates(cls, value: datetime) -> datetime:
        return _ensure_tz_datetime(value)


class RunReceipt(BaseModel):
    """Structured audit receipt written to external runtime logs after each execution."""

    model_config = ConfigDict(extra="ignore")

    run_id: str
    command: Literal["run", "preview", "backfill"]
    started_at: datetime
    finished_at: datetime
    digest_date: str
    status: Literal["success", "partial_fallback", "aborted_login_required", "failed"]
    exit_code: int = 0
    groups_attempted: int = 0
    groups_succeeded: int = 0
    groups_failed: list[str] = Field(default_factory=list)
    messages_ingested: int = 0
    messages_deduped: int = 0
    images_resolved: int = 0
    images_unavailable: int = 0
    ai_provider_used: str = ""
    vlm_provider_used: str = ""
    html_path: str | None = None
    md_path: str | None = None
    cursor_advanced: bool = False
    toast_sent: bool = False
    error_summary: str | None = None

    @field_validator("started_at", "finished_at", mode="after")
    @classmethod
    def _normalize_times(cls, value: datetime) -> datetime:
        return _ensure_tz_datetime(value)
