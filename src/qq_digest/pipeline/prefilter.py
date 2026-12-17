# -*- coding: utf-8 -*-
"""Deterministic bot/spam/filler filtering and bounded candidate media selection."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from typing import Sequence

from pydantic import BaseModel, Field

from ..models import GroupConfig, GroupProfile, MediaKind, MediaRef, NormalizedMessage
from .editorial import is_carpool_ad, matches_custom_mute, tech_signal

_EXACT_FILLER_TOKENS = frozenset({
    "哈哈",
    "哈哈哈",
    "哈哈哈哈",
    "草",
    "笑死",
    "好",
    "好的",
    "好滴",
    "收到",
    "收到收到",
    "谢谢",
    "感谢",
    "谢谢老师",
    "辛苦了",
    "嗯",
    "嗯嗯",
    "哦",
    "哦哦",
    "行",
    "可以",
    "牛",
    "牛啊",
    "nb",
    "6",
    "666",
    "+1",
    "1",
    "ok",
    "okay",
    "yes",
    "no",
    "nice",
    "lol",
    "lmao",
    "xd",
    "awsl",
    "确实",
    "对",
    "对的",
    "是",
    "是的",
    "来了",
    "早",
    "早安",
    "晚安",
})

_STUDY_SUBSTANTIVE_HINTS = (
    "考",
    "交",
    "截",
    "ddl",
    "点",
    "周",
    "楼",
    "室",
    "作业",
    "实验",
    "报告",
    "课",
    "群文件",
    "通知",
    "改",
    "补",
    "调",
    "成绩",
    "签到",
    "答辩",
    "ppt",
    "pdf",
    "docx",
)

_QQ_BRACKET_TOKEN_RE = re.compile(r"\[[^\]]{1,24}\]")
_AT_MENTION_RE = re.compile(r"@\S+")
_REPEATED_NOISE_RE = re.compile(r"^(?:哈+|6+|草+|[?？!！.~。…\s]+)$")
_IMAGE_LIKE_KINDS = frozenset({MediaKind.IMAGE, MediaKind.STICKER})

DEFAULT_PROFILE_IMAGE_CAP: dict[GroupProfile, int] = {
    GroupProfile.STUDY_NOTICE: 12,
    GroupProfile.TECH_CURATED: 6,
    GroupProfile.FUN_SOCIAL: 8,
    GroupProfile.SKIP: 0,
}


class PrefilterResult(BaseModel):
    """Per-group outcome of deterministic noise filtering and media triage."""

    chat_id: str
    chat_name: str
    profile: GroupProfile
    raw_count: int = 0
    kept_messages: list[NormalizedMessage] = Field(default_factory=list)
    filtered_bot_count: int = 0
    filtered_noise_count: int = 0
    candidate_media: list[MediaRef] = Field(default_factory=list)
    dropped_media_ids: set[str] = Field(default_factory=set)
    self_timestamps: list[datetime] = Field(default_factory=list)


def _strip_non_prose_tokens(text: str) -> str:
    cleaned = _QQ_BRACKET_TOKEN_RE.sub("", text or "")
    cleaned = _AT_MENTION_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _has_alnum_or_cjk(text: str) -> bool:
    return any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in text)


def _is_filler_text(text: str, profile: GroupProfile) -> bool:
    prose = _strip_non_prose_tokens(text)
    if not prose:
        return True
    lowered = prose.lower()
    if lowered in _EXACT_FILLER_TOKENS or _REPEATED_NOISE_RE.match(lowered):
        return True
    if not _has_alnum_or_cjk(prose):
        return True
    if profile == GroupProfile.STUDY_NOTICE:
        if any(ch.isdigit() for ch in prose) or any(h in lowered for h in _STUDY_SUBSTANTIVE_HINTS):
            return False
    return False


def _matches_mute_keyword(
    msg: NormalizedMessage,
    group: GroupConfig,
    custom_mute_keywords: Sequence[str] = (),
) -> bool:
    haystack = f"{msg.text}\n{msg.forward_summary}\n{msg.reply_preview}"
    if custom_mute_keywords and matches_custom_mute(haystack, custom_mute_keywords):
        return True
    if not group.mute_keywords:
        return False
    lowered = haystack.lower()
    return any(kw.lower() in lowered for kw in group.mute_keywords if kw.strip())


def _is_protected_message(
    msg: NormalizedMessage,
    anchor_ids: set[str],
    anchor_seqs: set[int],
) -> bool:
    if (
        msg.is_at_all
        or msg.mentions_me
        or msg.is_essence
        or msg.files
        or msg.links
        or msg.forward_summary
    ):
        return True
    if msg.message_id in anchor_ids:
        return True
    if msg.msg_seq is not None and msg.msg_seq in anchor_seqs:
        return True
    return False


def _media_candidate_score(ref: MediaRef, msg: NormalizedMessage, anchor_ids: set[str]) -> int:
    score = 0
    if msg.profile == GroupProfile.STUDY_NOTICE and ref.kind == MediaKind.IMAGE:
        score += 4
    elif ref.kind == MediaKind.IMAGE:
        score += 2
    if msg.is_at_all or msg.is_essence:
        score += 3
    if msg.reply_to_id or msg.message_id in anchor_ids:
        score += 2
    if len(_strip_non_prose_tokens(msg.text)) >= 6:
        score += 1
    elif ref.kind == MediaKind.IMAGE and not msg.forward_summary:
        # An image can carry the whole joke, including a screenshot of another conversation.
        score += 1
    if ref.width is not None and ref.height is not None and ref.width < 120 and ref.height < 120:
        score -= 2
    return score


def _select_group_candidates(
    kept_messages: Sequence[NormalizedMessage],
    group: GroupConfig,
    anchor_ids: set[str],
    max_images_override: int | None = None,
) -> tuple[list[MediaRef], set[str]]:
    cap = (
        max_images_override
        if max_images_override is not None
        else (group.max_images_per_day if group.max_images_per_day is not None else DEFAULT_PROFILE_IMAGE_CAP[group.profile])
    )
    ranked: list[tuple[int, int, MediaRef]] = []
    all_media_ids: list[str] = []
    seen_dedup_keys: set[str] = set()

    for order, msg in enumerate(kept_messages):
        for ref in msg.media_refs:
            all_media_ids.append(ref.media_id)
            if ref.kind not in _IMAGE_LIKE_KINDS:
                continue
            dedup_key = f"md5:{ref.md5}" if ref.md5 else f"id:{ref.media_id}"
            if dedup_key in seen_dedup_keys:
                continue
            seen_dedup_keys.add(dedup_key)
            score = _media_candidate_score(ref, msg, anchor_ids)
            ranked.append((score, -order, ref))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [item[2] for item in ranked[: max(0, cap)]]
    selected_ids = {ref.media_id for ref in selected}
    dropped_ids = {mid for mid in all_media_ids if mid not in selected_ids}
    return selected, dropped_ids


def prefilter_messages(
    messages: Sequence[NormalizedMessage],
    group: GroupConfig,
    *,
    max_images_per_day: int | None = None,
    echo_collapse_limit: int = 2,
    block_carpool_ads: bool = True,
    custom_mute_keywords: Sequence[str] = (),
) -> PrefilterResult:
    """Filter bots, spam, and pure filler while preserving reply anchors and study notices."""
    if not messages or group.profile == GroupProfile.SKIP or not group.enabled:
        return PrefilterResult(
            chat_id=group.chat_id,
            chat_name=group.name,
            profile=group.profile,
            raw_count=len(messages),
        )

    anchor_ids = {m.reply_to_id for m in messages if m.reply_to_id}
    anchor_seqs = {m.reply_to_seq for m in messages if m.reply_to_seq is not None}

    kept: list[NormalizedMessage] = []
    bot_count = 0
    noise_count = 0
    last_echo_key: tuple[str, tuple[str, ...]] | None = None
    echo_streak = 0

    ordered = sorted(messages, key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))
    self_timestamps = [m.timestamp for m in ordered if m.is_self]
    for msg in ordered:
        haystack = f"{msg.text}\n{msg.forward_summary}\n{msg.reply_preview}\n" + " ".join(l.url for l in msg.links)
        is_custom_muted = bool(custom_mute_keywords) and matches_custom_mute(haystack, custom_mute_keywords)
        is_carpool = (
            block_carpool_ads
            and group.profile != GroupProfile.STUDY_NOTICE
            and is_carpool_ad(haystack)
        )
        is_bot = msg.is_bot_or_spam or _matches_mute_keyword(msg, group, custom_mute_keywords) or is_carpool
        if is_bot:
            # Only STUDY_NOTICE allows @all/essence/files to override generic bot/mute markers;
            # TECH_CURATED and FUN_SOCIAL must never let @all bypass spam/carpool filtering.
            if group.profile == GroupProfile.STUDY_NOTICE and not is_custom_muted and (
                msg.is_at_all or msg.is_essence or msg.files
            ) and msg.spam_reason not in ("recalled", "system_gray_tip"):
                pass
            else:
                bot_count += 1
                continue
        if (group.profile == GroupProfile.TECH_CURATED and not (msg.files or msg.media_refs or msg.forward_summary)
                and tech_signal(msg.text) < 0):
            noise_count += 1
            continue

        protected = _is_protected_message(msg, anchor_ids, anchor_seqs)
        if not protected:
            prose = _strip_non_prose_tokens(msg.text)
            image_refs = [r for r in msg.media_refs if r.kind in _IMAGE_LIKE_KINDS]

            if not prose and not image_refs:
                noise_count += 1
                continue

            if (
                not prose
                and group.profile == GroupProfile.TECH_CURATED
                and msg.reply_to_id is None
                and all(r.kind == MediaKind.STICKER for r in image_refs)
            ):
                noise_count += 1
                continue

            if not image_refs and _is_filler_text(msg.text, group.profile):
                noise_count += 1
                continue

            echo_key = (
                prose.lower(),
                tuple(r.md5 or r.file_name for r in image_refs),
            )
            if any(echo_key) and echo_key == last_echo_key:
                echo_streak += 1
                if echo_streak > max(1, echo_collapse_limit):
                    noise_count += 1
                    continue
            else:
                last_echo_key = echo_key
                echo_streak = 1
        else:
            last_echo_key = None
            echo_streak = 0

        kept.append(msg)

    candidates, dropped_ids = _select_group_candidates(
        kept,
        group,
        anchor_ids,
        max_images_override=max_images_per_day,
    )
    return PrefilterResult(
        chat_id=group.chat_id,
        chat_name=group.name,
        profile=group.profile,
        raw_count=len(messages),
        kept_messages=kept,
        filtered_bot_count=bot_count,
        filtered_noise_count=noise_count,
        candidate_media=candidates,
        dropped_media_ids=dropped_ids,
        self_timestamps=self_timestamps,
    )


def select_global_candidate_media(
    results: Sequence[PrefilterResult],
    max_images: int = 40,
) -> list[tuple[str, MediaRef]]:
    """Select globally deduplicated candidate media across groups with profile fairness."""
    if max_images <= 0:
        return []

    tier_order = ((GroupProfile.STUDY_NOTICE,), (GroupProfile.TECH_CURATED, GroupProfile.FUN_SOCIAL))
    by_tier: dict[GroupProfile, list[list[tuple[str, MediaRef]]]] = defaultdict(list)
    for res in results:
        if res.candidate_media and res.profile != GroupProfile.SKIP:
            by_tier[res.profile].append([(res.chat_id, ref) for ref in res.candidate_media])

    selected: list[tuple[str, MediaRef]] = []
    seen_keys: set[str] = set()

    for tier in tier_order:
        queues = [list(q) for profile in tier for q in by_tier.get(profile, []) if q]
        while queues and len(selected) < max_images:
            next_queues: list[list[tuple[str, MediaRef]]] = []
            for q in queues:
                if len(selected) >= max_images:
                    break
                chat_id, ref = q.pop(0)
                dedup_key = f"md5:{ref.md5}" if ref.md5 else f"id:{ref.media_id}"
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    selected.append((chat_id, ref))
                if q:
                    next_queues.append(q)
            queues = next_queues
        if len(selected) >= max_images:
            break

    return selected


def select_candidate_media_by_group(
    results: Sequence[PrefilterResult],
    max_images: int = 40,
) -> dict[str, list[MediaRef]]:
    """Group ``select_global_candidate_media`` output by ``chat_id``."""
    grouped: dict[str, list[MediaRef]] = defaultdict(list)
    for chat_id, ref in select_global_candidate_media(results, max_images=max_images):
        grouped[chat_id].append(ref)
    return dict(grouped)
