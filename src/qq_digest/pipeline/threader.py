# -*- coding: utf-8 -*-
"""Reply-DAG and adaptive time-gap conversation thread segmentation."""

from __future__ import annotations

from datetime import timedelta
from typing import Sequence

from ..config import PipelineSettings
from ..models import GroupConfig, GroupProfile, MessageThread, NormalizedMessage


def _gap_minutes_for(group: GroupConfig, settings: PipelineSettings) -> int:
    if group.thread_gap_minutes is not None:
        return max(1, group.thread_gap_minutes)
    if group.profile == GroupProfile.STUDY_NOTICE:
        return max(1, settings.study_thread_gap_minutes)
    return max(1, settings.default_thread_gap_minutes)


def _split_oversized_burst(
    burst: list[NormalizedMessage],
    max_size: int,
) -> list[list[NormalizedMessage]]:
    if len(burst) <= max_size:
        return [burst]

    chunks: list[list[NormalizedMessage]] = []
    start = 0
    total = len(burst)
    while start < total:
        end = min(total, start + max_size)
        if end < total:
            # Prefer not to cleave an immediate adjacent reply pair at the boundary.
            boundary_msg = burst[end]
            prev_msg = burst[end - 1]
            if (
                (boundary_msg.reply_to_id and boundary_msg.reply_to_id == prev_msg.message_id)
                or (
                    boundary_msg.reply_to_seq is not None
                    and prev_msg.msg_seq is not None
                    and boundary_msg.reply_to_seq == prev_msg.msg_seq
                )
            ) and (end - 1 - start) >= max(4, max_size // 2):
                end -= 1
        chunks.append(burst[start:end])
        start = end
    return chunks


def _merge_reply_links(
    bursts: list[list[NormalizedMessage]],
    max_size: int,
) -> list[list[NormalizedMessage]]:
    """Attach cross-burst replies to their anchor burst without creating mega-clusters."""
    id_to_burst: dict[str, int] = {}
    seq_to_burst: dict[int, int] = {}
    for b_idx, burst in enumerate(bursts):
        for msg in burst:
            id_to_burst[msg.message_id] = b_idx
            if msg.msg_seq is not None:
                seq_to_burst[msg.msg_seq] = b_idx

    moved_indices: set[int] = set()
    for b_idx in range(len(bursts)):
        if b_idx in moved_indices or not bursts[b_idx]:
            continue
        anchor_bursts: set[int] = set()
        for msg in bursts[b_idx]:
            target: int | None = None
            if msg.reply_to_id and msg.reply_to_id in id_to_burst:
                target = id_to_burst[msg.reply_to_id]
            elif msg.reply_to_seq is not None and msg.reply_to_seq in seq_to_burst:
                target = seq_to_burst[msg.reply_to_seq]
            if target is not None and target < b_idx and target not in moved_indices:
                anchor_bursts.add(target)

        if len(anchor_bursts) != 1:
            continue
        target_idx = next(iter(anchor_bursts))
        if len(bursts[target_idx]) + len(bursts[b_idx]) <= max_size:
            bursts[target_idx].extend(bursts[b_idx])
            moved_indices.add(b_idx)
            for msg in bursts[b_idx]:
                id_to_burst[msg.message_id] = target_idx
                if msg.msg_seq is not None:
                    seq_to_burst[msg.msg_seq] = target_idx

    result: list[list[NormalizedMessage]] = []
    for idx, burst in enumerate(bursts):
        if idx in moved_indices or not burst:
            continue
        burst.sort(key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))
        result.append(burst)
    return result


def segment_threads(
    messages: Sequence[NormalizedMessage],
    group: GroupConfig,
    settings: PipelineSettings | None = None,
) -> list[MessageThread]:
    """Segment a group's filtered messages into coherent reply and time-gap threads."""
    if not messages:
        return []

    cfg = settings or PipelineSettings()
    gap = timedelta(minutes=_gap_minutes_for(group, cfg))
    max_size = max(5, cfg.max_messages_per_thread)

    ordered = sorted(messages, key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))
    bursts: list[list[NormalizedMessage]] = [[ordered[0]]]
    for msg in ordered[1:]:
        if msg.timestamp - bursts[-1][-1].timestamp <= gap:
            bursts[-1].append(msg)
        else:
            bursts.append([msg])

    merged = _merge_reply_links(bursts, max_size=max_size)
    final_chunks: list[list[NormalizedMessage]] = []
    for burst in merged:
        final_chunks.extend(_split_oversized_burst(burst, max_size=max_size))

    final_chunks.sort(key=lambda chunk: (chunk[0].timestamp, chunk[0].message_id))
    return [
        build_thread(f"{group.chat_id}-t{idx:03d}", group.chat_id, group.name, group.profile, chunk)
        for idx, chunk in enumerate(final_chunks, start=1)
    ]


def build_thread(
    thread_id: str,
    chat_id: str,
    chat_name: str,
    profile: GroupProfile,
    messages: list[NormalizedMessage],
) -> MessageThread:
    """Recompute all metadata for a chronological thread or a cited subset of it."""
    speakers = [(m.sender_name or m.sender_uin or m.sender_id).strip() for m in messages]
    return MessageThread(
        thread_id=thread_id,
        chat_id=chat_id,
        chat_name=chat_name,
        profile=profile,
        start_time=messages[0].timestamp,
        end_time=messages[-1].timestamp,
        messages=messages,
        participants=list(dict.fromkeys(name for name in speakers if name)),
        media_ids=list(dict.fromkeys(r.media_id for m in messages for r in m.media_refs)),
        has_reply_chain=any(
            m.reply_to_id or m.reply_to_seq is not None or m.msg_type == "reply" for m in messages
        ),
        has_at_all=any(m.is_at_all for m in messages),
        has_files=any(m.files for m in messages),
        has_essence=any(m.is_essence for m in messages),
        char_count=sum(len(m.text) + len(m.forward_summary) + len(m.reply_preview) for m in messages),
    )
