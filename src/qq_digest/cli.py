# -*- coding: utf-8 -*-
"""CLI entrypoint (``qq-digest``) orchestrating ingest, pipeline, media, AI, render, and notify."""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

from jinja2 import TemplateError

from . import __version__, configure_utf8_stdio
from .ai import (
    AiClient,
    build_media_context,
    hydrate_digest_sibling_media,
    synthesize_digest_detailed,
    triage_media_with_vlm,
)
from .config import AppSettings, GroupsRegistry, load_groups, load_settings, save_groups
from .feedback import DEFAULT_CURATION, FeedbackStore, ReadingPreferences
from .history import HistoryStore, refresh_html_shell
from .ingest import (
    QceClient,
    QceError,
    QceLoginRequiredError,
    QqLoginRequiredError,
    QqdataCli,
    QqdataCommandError,
    QqdataError,
    normalize_essence_item,
    normalize_messages,
)
from .ingest.forwards import expand_shared_chats
from .media import (
    MediaResolver,
    prune_external_runtime,
    prune_vault_assets,
)
from .models import (
    DailyDigest,
    ForwardLine,
    GroupConfig,
    GroupProfile,
    MediaKind,
    MediaStatus,
    NormalizedMessage,
    RunReceipt,
    SHANGHAI_TZ,
)
from .notify import is_protocol_registered, send_digest_toast, send_error_toast
from .paths import (
    DigestPaths,
    atomic_write_bytes,
    atomic_write_text,
    build_paths,
    issue_dates,
    resolve_qce_export_staging_dir,
    resolve_qce_resources_dir,
    resolve_qce_security_file,
    resolve_qq_nt_data_root,
)
from .pipeline import (
    NoticeLedger,
    NoticeLedgerStore,
    PrefilterResult,
    prefilter_messages,
    reconcile_cross_day_notices,
    segment_threads,
    select_global_candidate_media,
)
from .render import render_digest_html_string, render_digest_markdown_string
from .state import DigestState, RunLockError, StateCorruptedError, StateStore

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)


def _default_ai_factory(settings: AppSettings) -> AiClient:
    return AiClient(settings.ai)


def _filter_supported_kwargs(fn: Callable[..., Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Forward optional keyword arguments only when supported by the target callable."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return dict(extra)
    return {k: v for k, v in extra.items() if k in sig.parameters}


@dataclass
class CliDeps:
    """Injectable collaborators enabling deterministic end-to-end CLI testing."""

    qqdata_factory: Callable[[], QqdataCli] = QqdataCli
    qce_factory: Callable[[AppSettings], QceClient] | None = None
    resolver_factory: Callable[[AppSettings, DigestPaths, QceClient | None], MediaResolver] | None = None
    ai_factory: Callable[[AppSettings], AiClient] = _default_ai_factory
    toast_sender: Callable[..., Any] = send_digest_toast
    error_toast_sender: Callable[..., Any] = send_error_toast
    now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI_TZ)


def _default_qce_factory(settings: AppSettings) -> QceClient:
    return QceClient(
        base_url=settings.ingest.qce_base_url,
        security_file=resolve_qce_security_file(settings.ingest.qce_security_file),
        export_staging_dir=resolve_qce_export_staging_dir(settings.ingest.qce_export_staging_dir),
        qce_resources_dir=resolve_qce_resources_dir(),
        sequential_delay_ms=settings.ingest.sequential_delay_ms,
    )


def _default_resolver_factory(
    settings: AppSettings,
    paths: DigestPaths,
    qce_client: QceClient | None,
) -> MediaResolver:
    return MediaResolver(
        settings=settings,
        paths=paths,
        qce_client=qce_client,
        nt_data_root=resolve_qq_nt_data_root(settings.ingest.qq_nt_data_root),
    )


def _parse_date(text: str) -> date:
    if not _DATE_RE.fullmatch(text.strip()):
        raise ValueError(f"日期格式必须为 YYYY-MM-DD，实际收到: {text!r}")
    return datetime.strptime(text.strip(), "%Y-%m-%d").date()


def _report_window(now: datetime, requested: str | None, hours: int) -> tuple[str, datetime, datetime]:
    """Return the Shanghai edition date and the bounds used for collection.

    Today's window ends at the supplied clock time. A historical window is
    anchored to the following Shanghai midnight, with an inclusive end just
    before that midnight. The lookback is still ``hours``, not always one day.
    """
    today = now.astimezone(SHANGHAI_TZ).date()
    day = _parse_date(requested) if requested else today
    if day > today:
        raise ValueError("不能生成未来日期的日报")
    if hours < 1:
        raise ValueError("--hours 必须为正整数")
    if day == today:
        return day.isoformat(), now - timedelta(hours=hours), now
    midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), SHANGHAI_TZ)
    return day.isoformat(), midnight - timedelta(hours=hours), midnight - timedelta(microseconds=1)


def _day_cache_path(paths: DigestPaths, digest_date: str) -> Path:
    return paths.raw_dir / f"day_cache_{digest_date}.json"


def _load_day_cache(cache_path: Path) -> dict[str, list[NormalizedMessage]]:
    """Load prior same-day messages before merging an incremental fetch.

    Each stored message must have an ID and belong to its group's cache key.
    Raise rather than return an empty cache on invalid or missing input: an
    incremental batch alone cannot safely replace an already published issue.
    """
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not raw:
            raise ValueError("invalid cache")
        out: dict[str, list[NormalizedMessage]] = {}
        for cid, items in raw.items():
            if not isinstance(items, list):
                raise ValueError("invalid group")
            out[cid] = [NormalizedMessage.model_validate(x) for x in items]
            if any(m.chat_id != cid or not m.message_id for m in out[cid]):
                raise ValueError("message does not belong to this group")
        return out
    except (OSError, ValueError) as exc:
        raise StateCorruptedError(
            "当日缓存缺失或损坏，已保留原日报。请用 run --hours 24 --force 重新抓取完整时段。"
        ) from exc


def _save_day_cache(cache_path: Path, msgs_by_group: dict[str, list[NormalizedMessage]]) -> None:
    payload = {
        cid: [msg.model_dump(mode="json") for msg in msgs]
        for cid, msgs in msgs_by_group.items()
    }
    atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False))


def _merge_message_lists(
    existing: Sequence[NormalizedMessage],
    incoming: Sequence[NormalizedMessage],
) -> list[NormalizedMessage]:
    by_id: dict[str, NormalizedMessage] = {}
    for msg in existing:
        if msg.message_id:
            by_id[msg.message_id] = msg
    for msg in incoming:
        if msg.message_id:
            by_id[msg.message_id] = msg
    return sorted(by_id.values(), key=lambda m: (m.timestamp, m.msg_seq or 0, m.message_id))


def _filter_recent_essence(
    raw_items: Sequence[dict[str, Any]],
    group: GroupConfig,
    since_dt: datetime,
    until_dt: datetime,
) -> list[NormalizedMessage]:
    since_ts = int(since_dt.timestamp())
    until_ts = int(until_dt.timestamp()) + 1
    kept: list[NormalizedMessage] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        sender_t = int(item.get("senderTime") or 0)
        digest_t = int(item.get("addDigestTime") or 0)
        effective_t = max(sender_t, digest_t)
        if effective_t and (effective_t < since_ts or effective_t > until_ts):
            continue
        kept.append(normalize_essence_item(item, group))
    return kept


def _collect_forward_line_media_ids(lines: Sequence[ForwardLine], depth: int = 0) -> set[str]:
    if depth > 4:
        return set()
    ids: set[str] = set()
    for line in lines:
        ids.update(line.media_ids)
        if line.nested_lines:
            ids.update(_collect_forward_line_media_ids(line.nested_lines, depth + 1))
    return ids


def _verify_images(digest: DailyDigest, html_path: Path, html_text: str) -> None:
    referenced_ids: set[str] = set()
    if digest.highlights.top_fun_media_id:
        referenced_ids.add(digest.highlights.top_fun_media_id)
    for entry in digest.useful_entries:
        referenced_ids.update(entry.media_ids)
        for turn in entry.quote_turns:
            referenced_ids.update(turn.media_ids)
            if turn.forward_lines:
                referenced_ids.update(_collect_forward_line_media_ids(turn.forward_lines))
    for entry in digest.fun_entries:
        referenced_ids.update(entry.media_ids)
        for turn in entry.quote_turns:
            referenced_ids.update(turn.media_ids)
            if turn.forward_lines:
                referenced_ids.update(_collect_forward_line_media_ids(turn.forward_lines))
    for card in digest.shared_chats:
        referenced_ids.update(_collect_forward_line_media_ids(card.lines))

    for mid in referenced_ids:
        resolved = digest.media_map.get(mid)
        if resolved is None or resolved.status != MediaStatus.RESOLVED:
            continue
        candidates = [
            Path(resolved.asset_abs_path) if resolved.asset_abs_path else None,
            (html_path.parent / resolved.asset_rel_path) if resolved.asset_rel_path else None,
            Path(resolved.staging_path) if resolved.staging_path else None,
        ]
        if not any(p is not None and p.is_file() and p.stat().st_size > 0 for p in candidates):
            raise RuntimeError(f"已解析图片资产落盘校验失败: {mid}")

    for match in _IMG_SRC_RE.finditer(html_text):
        src = match.group(1).strip()
        if not src or src.startswith(("data:", "http://", "https://", "file://")):
            continue
        resolved_img = (html_path.parent / src).resolve()
        if not resolved_img.is_file() or resolved_img.stat().st_size <= 0:
            raise RuntimeError(f"HTML 中存在失效图片路径: {src}")


def _publish_digest(
    digest: DailyDigest, paths: DigestPaths, html_path: Path, md_path: Path, write_latest: bool,
) -> tuple[int, int]:
    """Render and validate both formats before replacing any report file.

    Each replacement is atomic on its own; the HTML/Markdown set is not a
    filesystem transaction. On a handled write failure, attempt to restore
    files already replaced, including the latest aliases when requested.
    Return the HTML renderer's counts of resolved and missing images.
    """
    html, resolved, missing = render_digest_html_string(digest, paths, html_path)
    md, _, _ = render_digest_markdown_string(digest, paths, md_path)
    if not html.strip() or not md.strip():
        raise RuntimeError("日报模板生成了空内容")
    _verify_images(digest, html_path, html)
    outputs = {html_path: html.encode(), md_path: md.encode()}
    if write_latest:
        outputs[paths.latest_html] = outputs[html_path]
        outputs[paths.latest_md] = outputs[md_path]
    previous = {p: p.read_bytes() if p.is_file() else None for p in outputs}
    written = []
    try:
        for path, data in outputs.items():
            atomic_write_bytes(path, data)
            written.append(path)
            if path.stat().st_size != len(data):
                raise OSError("日报落盘长度与内容不符")
    except OSError:
        for path in reversed(written):
            if previous[path] is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, previous[path])
        raise
    return resolved, missing


def _write_receipt_and_log(paths: DigestPaths, receipt: RunReceipt) -> None:
    try:
        paths.ensure_runtime_dirs()
        receipt_file = paths.receipts_dir / f"{receipt.run_id}.json"
        atomic_write_text(receipt_file, json.dumps(receipt.model_dump(mode="json"), ensure_ascii=False, indent=2))
        log_line = (
            f"[{receipt.finished_at.isoformat()}] cmd={receipt.command} date={receipt.digest_date} "
            f"status={receipt.status} exit={receipt.exit_code} groups={receipt.groups_succeeded}/{receipt.groups_attempted} "
            f"msgs={receipt.messages_ingested} dedup={receipt.messages_deduped} "
            f"img_ok={receipt.images_resolved} img_fail={receipt.images_unavailable} "
            f"cursor_advanced={receipt.cursor_advanced} toast={receipt.toast_sent}"
        )
        if receipt.error_summary:
            log_line += f" err={receipt.error_summary[:180]}"
        log_file = paths.logs_dir / "runs.log"
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(log_line + "\n")
    except Exception:
        pass


def _select_target_groups(registry: GroupsRegistry, requested_ids: Sequence[str] | None) -> list[GroupConfig]:
    active = registry.active_groups()
    if not requested_ids:
        if not active:
            raise ValueError("没有启用的白名单群聊，已保留现有日报")
        return active
    wanted: list[str] = []
    seen: set[str] = set()
    for raw_id in requested_ids:
        cid = str(raw_id).strip()
        if not cid or cid in seen:
            continue
        if not registry.is_allowed(cid):
            raise ValueError(f"群聊 {cid} 不在 allowlist 中或已禁用/列入 denylist，拒绝读取")
        seen.add(cid)
        wanted.append(cid)
    active_map = {g.chat_id: g for g in active}
    if not wanted:
        raise ValueError("请指定有效的白名单群号")
    return [active_map[cid] for cid in wanted if cid in active_map]


def _notify_login_required(
    settings: AppSettings,
    deps: CliDeps,
    *,
    no_notify: bool,
    preview_mode: bool,
) -> bool:
    if preview_mode or no_notify or not settings.notify.enable_failure_toast:
        return False
    res = deps.error_toast_sender(
        "QQ 群日报暂停：请扫码",
        "桌面 QQ 登录态失效或已离线，请打开 QQ 扫码登录后重新生成日报。",
    )
    return bool(getattr(res, "sent", False))


def _notify_failure(
    settings: AppSettings,
    deps: CliDeps,
    title: str,
    message: str,
    *,
    no_notify: bool,
    preview_mode: bool,
) -> bool:
    if preview_mode or no_notify or not settings.notify.enable_failure_toast:
        return False
    res = deps.error_toast_sender(title, message)
    return bool(getattr(res, "sent", False))


def _build_and_render_single_digest(
    *,
    command: str,
    digest_date: str,
    window_start: datetime,
    window_end: datetime,
    target_groups: list[GroupConfig],
    settings: AppSettings,
    paths: DigestPaths,
    store: StateStore,
    state: DigestState,
    deps: CliDeps,
    preview_mode: bool,
    force: bool,
    no_notify: bool,
    no_ai: bool,
    use_cursor: bool,
    write_latest: bool,
    advance_cursors: bool,
    explicit_group_filter: bool,
) -> int:
    """Run one edition from group collection through rendering and publication.

    A filtered run is a separate edition: it cannot replace the full feed
    or advance its cursors. A preview renders outside the Vault without
    advancing cursors, but still uses the configured collection path.
    Publish successfully before committing formal-run collection state.
    """
    started_at = deps.now_fn()
    run_id = f"{started_at.strftime('%Y%m%d_%H%M%S')}_{command}_{uuid.uuid4().hex[:6]}"
    qqdata_cli = deps.qqdata_factory()
    qce_factory = deps.qce_factory or _default_qce_factory
    resolver_factory = deps.resolver_factory or _default_resolver_factory
    if explicit_group_filter:
        # A subset is a separate edition. It must not acknowledge the full feed.
        write_latest = advance_cursors = False
        no_notify = True

    def _finish_error(status: str, exit_code: int, msg: str, *, toast_sent: bool = False) -> int:
        receipt = RunReceipt(
            run_id=run_id,
            command=command,  # type: ignore[arg-type]
            started_at=started_at,
            finished_at=deps.now_fn(),
            digest_date=digest_date,
            status=status,  # type: ignore[arg-type]
            exit_code=exit_code,
            groups_attempted=len(target_groups),
            cursor_advanced=False,
            toast_sent=toast_sent,
            error_summary=msg[:240],
        )
        _write_receipt_and_log(paths, receipt)
        return exit_code

    # 1. Health gate: qqdata health first; exit 3 -> "请扫码" Toast & abort without cursor advance.
    qqdata_available = True
    my_uin = ""
    my_nickname = ""
    try:
        health = qqdata_cli.ensure_ready(
            cold_start_retries=settings.ingest.cold_start_retries,
            cold_start_wait_seconds=settings.ingest.cold_start_wait_seconds,
        )
        my_uin = str(getattr(health, "uin", "") or "").strip()
        my_nickname = str(getattr(health, "nickname", "") or "").strip().strip("()（）").strip()
    except QqLoginRequiredError as exc:
        sent = _notify_login_required(settings, deps, no_notify=no_notify, preview_mode=preview_mode)
        print(f"[ABORT] {exc}", file=sys.stderr)
        return _finish_error("aborted_login_required", 3, str(exc), toast_sent=sent)
    except QqdataCommandError:
        qqdata_available = False

    qce_client = qce_factory(settings)
    qce_ready = False
    try:
        qce_client.__enter__()
        try:
            qce_client.wait_for_ready(
                cold_start_retries=settings.ingest.cold_start_retries,
                cold_start_wait_seconds=settings.ingest.cold_start_wait_seconds,
            )
            qce_ready = True
        except QceLoginRequiredError as exc:
            sent = _notify_login_required(settings, deps, no_notify=no_notify, preview_mode=preview_mode)
            print(f"[ABORT] {exc}", file=sys.stderr)
            return _finish_error("aborted_login_required", 3, str(exc), toast_sent=sent)
        except QceError as exc:
            if not qqdata_available or not settings.ingest.enable_qqdata_fallback:
                sent = _notify_failure(
                    settings,
                    deps,
                    "QQ 群日报抓取失败",
                    f"QCE 服务不可用且无法回退 qqdata：{exc}",
                    no_notify=no_notify,
                    preview_mode=preview_mode,
                )
                print(f"[ERROR] {exc}", file=sys.stderr)
                return _finish_error("failed", 4, str(exc), toast_sent=sent)

        # 2. Sequential fetch + essence + normalize per allowlisted group.
        raw_unseen_by_group: dict[str, list[NormalizedMessage]] = {}
        essence_by_group: dict[str, list[NormalizedMessage]] = {}
        group_errors: dict[str, str] = {}
        messages_ingested = 0
        messages_deduped = 0

        for group in target_groups:
            group_since = window_start
            if use_cursor and not force and not preview_mode:
                floor_dt = started_at - timedelta(hours=settings.ingest.max_cursor_catchup_hours)
                group_since = store.get_fetch_since(
                    state,
                    group.chat_id,
                    default_since=window_start,
                    overlap_minutes=settings.ingest.cursor_overlap_minutes,
                    floor_since=floor_dt,
                )

            normalized_batch: list[NormalizedMessage] | None = None
            last_err: str | None = None

            if qce_ready:
                try:
                    raw_qce = qce_client.fetch_messages(
                        group.chat_id,
                        group_since,
                        window_end,
                        page_size=settings.ingest.page_size,
                    )
                    norm_kwargs = _filter_supported_kwargs(
                        normalize_messages,
                        {"my_uin": my_uin, "my_nickname": my_nickname},
                    )
                    normalized_batch = normalize_messages(raw_qce, group, source="qce", **norm_kwargs)
                except QceLoginRequiredError as exc:
                    sent = _notify_login_required(
                        settings, deps, no_notify=no_notify, preview_mode=preview_mode
                    )
                    print(f"[ABORT] {exc}", file=sys.stderr)
                    return _finish_error("aborted_login_required", 3, str(exc), toast_sent=sent)
                except QceError as exc:
                    last_err = str(exc)

            if normalized_batch is None and settings.ingest.enable_qqdata_fallback:
                try:
                    raw_jsonl, truncated = qqdata_cli.fetch_group_jsonl(
                        group.chat_id,
                        group_since,
                        window_end,
                        paths.raw_dir / f"{digest_date}_{group.chat_id}.jsonl",
                    )
                    if truncated:
                        raise QqdataCommandError("qqdata 拆分时间段后仍有截断，已保留上次读取位置")
                    norm_kwargs = _filter_supported_kwargs(
                        normalize_messages,
                        {"my_uin": my_uin, "my_nickname": my_nickname},
                    )
                    normalized_batch = normalize_messages(raw_jsonl, group, source="qqdata", **norm_kwargs)
                    last_err = None
                except QqLoginRequiredError as exc:
                    sent = _notify_login_required(
                        settings, deps, no_notify=no_notify, preview_mode=preview_mode
                    )
                    print(f"[ABORT] {exc}", file=sys.stderr)
                    return _finish_error("aborted_login_required", 3, str(exc), toast_sent=sent)
                except QqdataError as exc:
                    last_err = str(exc)

            if normalized_batch is None:
                group_errors[group.chat_id] = last_err or "抓取失败"
                raw_unseen_by_group[group.chat_id] = []
                continue

            # Keep strictly inside [group_since, window_end] and filter against cursor ring when incremental.
            lo_bound = group_since.replace(microsecond=0)
            hi_bound = window_end.replace(microsecond=999999)
            bounded = [
                m for m in normalized_batch if lo_bound <= m.timestamp <= hi_bound
            ]
            if use_cursor and not force and not preview_mode:
                unseen = store.filter_unseen(state, group.chat_id, bounded)
                messages_deduped += max(0, len(bounded) - len(unseen))
            else:
                unseen = _merge_message_lists([], bounded)
                messages_deduped += max(0, len(bounded) - len(unseen))

            raw_unseen_by_group[group.chat_id] = unseen
            messages_ingested += len(unseen)

            if qce_ready and group.include_essence:
                try:
                    raw_essence = qce_client.get_group_essence(group.chat_id)
                    essence_msgs = _filter_recent_essence(raw_essence, group, window_start, window_end)
                    if essence_msgs:
                        essence_by_group[group.chat_id] = essence_msgs
                except QceError:
                    pass

        if target_groups and len(group_errors) == len(target_groups):
            first_err = next(iter(group_errors.values()))
            sent = _notify_failure(
                settings,
                deps,
                "QQ 群日报抓取失败",
                f"所有目标群聊均抓取失败（共 {len(group_errors)} 个群）：{first_err}",
                no_notify=no_notify,
                preview_mode=preview_mode,
            )
            print(f"[ERROR] All target groups failed to ingest: {first_err}", file=sys.stderr)
            return _finish_error("failed", 4, first_err, toast_sent=sent)

        # No new messages is not enough to skip: a pin may have changed, a
        # previously failed group may have recovered, or an output may be missing.
        dated_html = paths.digest_html_for(digest_date)
        dated_md = paths.digest_md_for(digest_date)
        day_cache_file = _day_cache_path(paths, digest_date)
        same_day = command == "run" and advance_cursors and state.last_digest_date == digest_date
        cached = _load_day_cache(day_cache_file) if same_day and not force else {}
        essence_ids = sorted(m.message_id for msgs in essence_by_group.values() for m in msgs)
        if (
            same_day
            and use_cursor
            and not force
            and not group_errors
            and messages_ingested == 0
            and state.last_essence_ids == essence_ids
            and set(cached) == {g.chat_id for g in target_groups}
            and all(cid in state.groups and state.groups[cid].last_status == "ok" for cid in cached)
            and paths.latest_html.is_file() and paths.latest_html.stat().st_size > 0
            and paths.latest_md.is_file() and paths.latest_md.stat().st_size > 0
            and dated_html.is_file()
            and dated_html.stat().st_size > 0
            and dated_md.is_file()
            and dated_md.stat().st_size > 0
        ):
            print(f"[SKIP] {digest_date} 无新增消息且当日日报已就绪，保持现有产物不变。")
            receipt = RunReceipt(
                run_id=run_id,
                command="run",
                started_at=started_at,
                finished_at=deps.now_fn(),
                digest_date=digest_date,
                status="success",
                exit_code=0,
                groups_attempted=len(target_groups),
                groups_succeeded=len(target_groups),
                messages_ingested=0,
                messages_deduped=messages_deduped,
                html_path=str(dated_html),
                md_path=str(dated_md),
                cursor_advanced=False,
                toast_sent=False,
            )
            _write_receipt_and_log(paths, receipt)
            return 0

        # Merge same-day previously cached normalized messages so intraday reruns never drop earlier hours.
        render_msgs_by_group = {
            group.chat_id: _merge_message_lists(
                cached.get(group.chat_id, []), raw_unseen_by_group.get(group.chat_id, [])
            )
            for group in target_groups
        }

        # Resolve only the cards in the selected, allowlisted groups, after excluding muted senders.
        messages = [m for batch in render_msgs_by_group.values() for m in batch]
        for msg in messages:
            if my_uin not in ("", "0") and msg.sender_uin == my_uin:
                msg.is_self = True
            if my_nickname and not msg.is_self and f"@{my_nickname}" in (msg.text or ""):
                msg.mentions_me = True
        if qce_ready:
            expand_shared_chats(messages, qce_client)

        fb_store = FeedbackStore(paths.state_dir)
        try:
            history = fb_store.read(limit=200)
            dismissed_triage = fb_store.read_dismissed_triage(limit=200)
            curation_settings = fb_store.get_curation_settings()
        except (OSError, sqlite3.Error, ValueError):
            print("[WARN] 无法读取个人反馈，本期采用默认排序。", file=sys.stderr)
            history = []
            dismissed_triage = []
            curation_settings = {
                "skip_self_participated": bool(DEFAULT_CURATION["skip_self_participated"]),
                "block_carpool_ads": bool(DEFAULT_CURATION["block_carpool_ads"]),
                "custom_mute_keywords": list(DEFAULT_CURATION["custom_mute_keywords"]),
            }

        # 3. Prefilter + Threader.
        prefilter_results: dict[str, PrefilterResult] = {}
        threads_by_group: dict[str, list[Any]] = {}
        all_kept_msgs: list[NormalizedMessage] = []
        pf_extra_kwargs = _filter_supported_kwargs(
            prefilter_messages,
            {
                "block_carpool_ads": bool(curation_settings.get("block_carpool_ads", True)),
                "custom_mute_keywords": list(curation_settings.get("custom_mute_keywords") or []),
            },
        )

        for group in target_groups:
            pf = prefilter_messages(render_msgs_by_group.get(group.chat_id, []), group, **pf_extra_kwargs)
            prefilter_results[group.chat_id] = pf
            threads_by_group[group.chat_id] = segment_threads(pf.kept_messages, group, settings.pipeline)
            all_kept_msgs.extend(pf.kept_messages)

        for emsgs in essence_by_group.values():
            all_kept_msgs.extend(emsgs)

        selected_pairs = select_global_candidate_media(
            list(prefilter_results.values()),
            max_images=settings.media.max_images_per_digest,
        )
        selected_media_ids = {ref.media_id for _, ref in selected_pairs}
        for emsgs in essence_by_group.values():
            for em in emsgs:
                for ref in em.media_refs:
                    selected_media_ids.add(ref.media_id)

        # 4. Media resolve / magic-byte sniff + 5. VLM Gate + AI Synthesize + sibling hydration.
        with resolver_factory(settings, paths, qce_client if qce_ready else None) as resolver:
            media_map = resolver.resolve_messages_media(
                all_kept_msgs,
                digest_date,
                selected_media_ids=selected_media_ids,
                preview_mode=preview_mode,
            )

            # 5. VLM Gate + AI Synthesize (with deterministic extractive fallback).
            ai_client = None if no_ai else deps.ai_factory(settings)
            media_ctx = build_media_context(threads_by_group)
            vlm_annotations, vlm_provider_used = triage_media_with_vlm(
                media_map,
                ai_client,
                state_dir=paths.state_dir,
                media_context=media_ctx,
                max_images=settings.ai.max_vlm_images_per_run,
                no_ai=no_ai,
            )

            synth_extra_kwargs = _filter_supported_kwargs(
                synthesize_digest_detailed,
                {
                    "skip_self_participated": bool(curation_settings.get("skip_self_participated", True)),
                    "block_carpool_ads": bool(curation_settings.get("block_carpool_ads", True)),
                    "custom_mute_keywords": list(curation_settings.get("custom_mute_keywords") or []),
                },
            )
            prefs = ReadingPreferences(history, dismissed_items=dismissed_triage)
            if paths.history_db_file.is_file():
                try:
                    tracking_map = HistoryStore(paths.state_dir).get_tracking_map()
                    active_titles = [
                        str(meta.get("title") or tid).strip()[:40]
                        for tid, meta in tracking_map.items()
                        if isinstance(meta, dict) and meta.get("status", "tracking") == "tracking"
                    ]
                    active_titles = [t for t in active_titles if t][:12]
                    if active_titles:
                        prefs.guidance += (
                            "\n当前追踪话题（如今日有新进展请优先保留并交代最新变化）："
                            + "、".join(active_titles)
                        )
                except (OSError, sqlite3.Error, ValueError):
                    pass
            synth = synthesize_digest_detailed(
                digest_date=digest_date,
                window_start=window_start,
                window_end=window_end,
                groups=target_groups,
                prefilter_results=prefilter_results,
                threads_by_group=threads_by_group,
                media_map=media_map,
                vlm_annotations=vlm_annotations,
                settings=settings,
                ai_client=ai_client,
                essence_by_group=essence_by_group,
                no_ai=no_ai,
                group_errors=group_errors,
                preferences=prefs,
                **synth_extra_kwargs,
            )
            digest = synth.digest

            # Post-synthesis sibling media hydration for displayed messages & curated shared chats.
            msg_index = {(m.chat_id, m.message_id): m for m in all_kept_msgs}
            displayed_msgs: dict[tuple[str, str], NormalizedMessage] = {}
            for entry in [*digest.useful_entries, *digest.fun_entries]:
                for mid in entry.source_message_ids:
                    src = msg_index.get((entry.chat_id, mid))
                    if src is not None:
                        displayed_msgs[(entry.chat_id, mid)] = src
            for share in digest.shared_chats:
                if share.source_message_id:
                    src = msg_index.get((share.chat_id, share.source_message_id))
                    if src is not None:
                        displayed_msgs[(share.chat_id, share.source_message_id)] = src

            normal_msgs: list[NormalizedMessage] = []
            forward_msgs: list[NormalizedMessage] = []
            normal_extra_ids: set[str] = set()
            forward_extra_ids: set[str] = set()
            for src in displayed_msgs.values():
                if not src.media_refs:
                    continue
                is_fwd = bool(src.forward_summary or src.forward_lines)
                per_msg_cap = 18 if is_fwd else 9
                wanted_for_msg: list[str] = []
                for ref in src.media_refs[:per_msg_cap]:
                    if ref.kind not in (MediaKind.IMAGE, MediaKind.STICKER, MediaKind.MARKETFACE):
                        continue
                    prev = media_map.get(ref.media_id)
                    ann = vlm_annotations.get(ref.media_id)
                    if ann is not None and ann.tag == "noise":
                        continue
                    if prev is not None and prev.status in (MediaStatus.RESOLVED, MediaStatus.UNAVAILABLE):
                        continue
                    wanted_for_msg.append(ref.media_id)
                if wanted_for_msg:
                    if is_fwd:
                        forward_msgs.append(src)
                        forward_extra_ids.update(wanted_for_msg)
                    else:
                        normal_msgs.append(src)
                        normal_extra_ids.update(wanted_for_msg)

            combined_extra: dict[str, Any] = {}
            if normal_msgs and normal_extra_ids:
                norm_kwargs = _filter_supported_kwargs(
                    resolver.resolve_messages_media,
                    {
                        "selected_media_ids": normal_extra_ids,
                        "preview_mode": preview_mode,
                        "existing_media": media_map,
                        "max_images_override": 40,
                    },
                )
                combined_extra.update(resolver.resolve_messages_media(normal_msgs, digest_date, **norm_kwargs))
            if forward_msgs and forward_extra_ids:
                fwd_kwargs = _filter_supported_kwargs(
                    resolver.resolve_messages_media,
                    {
                        "selected_media_ids": forward_extra_ids,
                        "preview_mode": preview_mode,
                        "existing_media": {**media_map, **combined_extra},
                        "max_images_override": 40,
                        "max_export_windows_per_group": 4,
                        "qce_timeout_seconds": 20.0,
                    },
                )
                combined_extra.update(resolver.resolve_messages_media(forward_msgs, digest_date, **fwd_kwargs))
            if combined_extra:
                hydrate_digest_sibling_media(digest, msg_index, combined_extra, vlm_annotations)

        ledger_store = NoticeLedgerStore(paths.notice_ledger_file)
        try:
            prior_ledger = ledger_store.load()
        except StateCorruptedError:
            if not preview_mode and advance_cursors:
                raise
            prior_ledger = NoticeLedger()
        amendments, next_ledger = reconcile_cross_day_notices(
            digest=digest,
            messages_by_group=render_msgs_by_group,
            group_errors=group_errors,
            ledger=prior_ledger,
        )
        digest.notice_amendments = amendments
        digest.stats["amendments_count"] = len(amendments)
        if any(a.status == "coverage_incomplete" for a in amendments):
            digest.highlights.no_urgent_notice_message = (
                "部分群今日抓取不完整，跨日通知状态无法确认，请回 QQ 核对。"
            )

        # 6. Resolve the edition before rendering so that relative media URLs stay valid.
        name = digest_date
        out = paths.preview_dir if preview_mode else paths.digests_dir
        if explicit_group_filter and not preview_mode:
            scope = json.dumps(sorted(g.chat_id for g in target_groups))
            name += "-" + hashlib.sha256(scope.encode()).hexdigest()[:12]
            out = paths.digests_dir / "filtered"
        html_target, md_target = out / f"{name}.html", out / f"{name}.md"
        try:
            resolved, missing = _publish_digest(digest, paths, html_target, md_target, write_latest)
        except (TemplateError, RuntimeError, OSError) as exc:
            message = f"日报发布失败（{type(exc).__name__}），游标未推进。请检查模板和文件占用。"
            print(f"[ERROR] {message}", file=sys.stderr)
            sent = _notify_failure(settings, deps, "QQ 群日报发布失败", message,
                                   no_notify=no_notify, preview_mode=preview_mode)
            return _finish_error("failed", 1, message, toast_sent=sent)

        if not preview_mode and not explicit_group_filter:
            try:
                HistoryStore(paths.state_dir).index_digest(digest, html_path=html_target)
            except (OSError, sqlite3.Error, ValueError) as exc:
                print(f"[WARN] 历史索引更新失败：{exc}", file=sys.stderr)

        # 7. Only after verified render: advance state cursors + dispatch WinRT Toast.
        cursor_advanced = False
        if not preview_mode and advance_cursors:
            if command == "run" and not explicit_group_filter:
                _save_day_cache(day_cache_file, render_msgs_by_group)
                state.last_essence_ids = essence_ids
            for group in target_groups:
                if group.chat_id in group_errors:
                    store.advance_group_cursor(
                        state,
                        group.chat_id,
                        [],
                        run_at=started_at,
                        status="error",
                    )
                else:
                    store.advance_group_cursor(
                        state,
                        group.chat_id,
                        raw_unseen_by_group.get(group.chat_id, []),
                        run_at=started_at,
                        status="ok",
                    )
            store.mark_digest_completed(state, digest_date, deps.now_fn())
            store.save(state)
            ledger_store.save(next_ledger)
            if fb_store.path.is_file():
                try:
                    fb_store.sync_todos_with_ledger(next_ledger)
                except (OSError, sqlite3.Error, ValueError):
                    pass
            cursor_advanced = True
        elif not explicit_group_filter and command == "backfill":
            if state.last_digest_date is None or digest_date >= state.last_digest_date:
                _save_day_cache(day_cache_file, render_msgs_by_group)
                state.last_essence_ids = essence_ids
                store.mark_digest_completed(state, digest_date, deps.now_fn())
                store.save(state)

        if not preview_mode and not explicit_group_filter:
            prune_vault_assets(
                paths.assets_root,
                retention_days=settings.media.assets_retention_days,
                max_assets_mb=settings.media.max_assets_mb,
                keep_dates={digest_date, state.last_digest_date or digest_date},
                now=started_at,
            )
            prune_external_runtime(
                paths,
                raw_retention_days=settings.media.raw_retention_days,
                staging_retention_days=settings.media.staging_retention_days,
                max_staging_mb=settings.media.max_staging_mb,
                now=started_at,
            )

        toast_sent = False
        if not preview_mode and not no_notify and settings.notify.enable_toast:
            toast_res = deps.toast_sender(
                digest,
                settings=settings,
                paths=paths,
                html_path=html_target,
            )
            toast_sent = bool(getattr(toast_res, "sent", False))

        final_status = "partial_fallback" if (digest.mode != "ai_full" or group_errors) else "success"
        receipt = RunReceipt(
            run_id=run_id,
            command=command,  # type: ignore[arg-type]
            started_at=started_at,
            finished_at=deps.now_fn(),
            digest_date=digest_date,
            status=final_status,  # type: ignore[arg-type]
            exit_code=0,
            groups_attempted=len(target_groups),
            groups_succeeded=len(target_groups) - len(group_errors),
            groups_failed=sorted(group_errors.keys()),
            messages_ingested=messages_ingested,
            messages_deduped=messages_deduped,
            images_resolved=resolved,
            images_unavailable=missing,
            ai_provider_used=synth.ai_provider_used,
            vlm_provider_used=vlm_provider_used,
            html_path=str(html_target),
            md_path=str(md_target),
            cursor_advanced=cursor_advanced,
            toast_sent=toast_sent,
        )
        _write_receipt_and_log(paths, receipt)

        prefix = "[PREVIEW]" if preview_mode else "[OK]"
        print(
            f"{prefix} {digest_date} | mode={digest.mode} | useful={len(digest.useful_entries)} "
            f"fun={len(digest.fun_entries)} | img={resolved}/{resolved + missing} "
            f"| html={html_target}"
        )
        return 0
    finally:
        qce_client.__exit__(None, None, None)


def _cmd_run(args: argparse.Namespace, deps: CliDeps) -> int:
    paths = build_paths()
    settings = load_settings(paths.settings_file)
    paths = build_paths(configured_data_dir=settings.runtime_data_dir, project_root=paths.project_root)
    paths.ensure_runtime_dirs()

    registry = load_groups(paths.groups_file)
    target_groups = _select_target_groups(registry, args.group)
    store = StateStore(
        paths.state_file,
        paths.lock_file,
        seen_ring_size=settings.pipeline.seen_msg_ring_size,
    )

    now = deps.now_fn()
    hours = args.hours if args.hours is not None else settings.ingest.default_lookback_hours
    digest_date, window_start, window_end = _report_window(now, args.date, hours)
    live = digest_date == now.astimezone(SHANGHAI_TZ).date().isoformat()
    use_cursor = live and (args.since_cursor or (args.hours is None and not args.group))

    try:
        with store.acquire_run_lock():
            state = store.load()
            return _build_and_render_single_digest(
                command="run",
                digest_date=digest_date,
                window_start=window_start,
                window_end=window_end,
                target_groups=target_groups,
                settings=settings,
                paths=paths,
                store=store,
                state=state,
                deps=deps,
                preview_mode=False,
                force=bool(args.force),
                no_notify=bool(args.no_notify),
                no_ai=bool(args.no_ai),
                use_cursor=use_cursor,
                write_latest=live,
                advance_cursors=live,
                explicit_group_filter=bool(args.group),
            )
    except (RunLockError, StateCorruptedError) as exc:
        _notify_failure(
            settings,
            deps,
            "QQ 群日报运行受阻",
            str(exc),
            no_notify=bool(args.no_notify),
            preview_mode=False,
        )
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def _cmd_preview(args: argparse.Namespace, deps: CliDeps) -> int:
    paths = build_paths()
    settings = load_settings(paths.settings_file)
    paths = build_paths(configured_data_dir=settings.runtime_data_dir, project_root=paths.project_root)
    paths.ensure_runtime_dirs()

    registry = load_groups(paths.groups_file)
    target_groups = _select_target_groups(registry, args.group)
    store = StateStore(
        paths.state_file,
        paths.lock_file,
        seen_ring_size=settings.pipeline.seen_msg_ring_size,
    )

    now = deps.now_fn()
    digest_date, window_start, window_end = _report_window(now, args.date, args.hours)

    return _build_and_render_single_digest(
        command="preview",
        digest_date=digest_date,
        window_start=window_start,
        window_end=window_end,
        target_groups=target_groups,
        settings=settings,
        paths=paths,
        store=store,
        state=DigestState(),
        deps=deps,
        preview_mode=True,
        force=True,
        no_notify=True,
        no_ai=bool(args.no_ai),
        use_cursor=False,
        write_latest=False,
        advance_cursors=False,
        explicit_group_filter=bool(args.group),
    )


def _cmd_backfill(args: argparse.Namespace, deps: CliDeps) -> int:
    from_d = _parse_date(args.from_date)
    to_d = _parse_date(args.to_date)
    if to_d < from_d:
        raise ValueError("--to 日期不能早于 --from 日期")

    paths = build_paths()
    settings = load_settings(paths.settings_file)
    paths = build_paths(configured_data_dir=settings.runtime_data_dir, project_root=paths.project_root)
    paths.ensure_runtime_dirs()

    registry = load_groups(paths.groups_file)
    target_groups = _select_target_groups(registry, args.group)
    store = StateStore(
        paths.state_file,
        paths.lock_file,
        seen_ring_size=settings.pipeline.seen_msg_ring_size,
    )

    now = deps.now_fn()
    today_str = now.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
    end_str = to_d.strftime("%Y-%m-%d")
    if end_str > today_str:
        raise ValueError("不能补跑未来日期")

    try:
        with store.acquire_run_lock():
            state = store.load()
            cur = from_d
            while cur <= to_d:
                day_str = cur.strftime("%Y-%m-%d")
                day_start = datetime(cur.year, cur.month, cur.day, 0, 0, 0, tzinfo=SHANGHAI_TZ)
                day_end = datetime(cur.year, cur.month, cur.day, 23, 59, 59, tzinfo=SHANGHAI_TZ)
                if day_str == today_str and now < day_end:
                    day_end = now

                should_update_latest = (
                    day_str == end_str
                    and (not paths.latest_html.exists() or day_str >= today_str or (state.last_digest_date or "") <= day_str)
                )
                rc = _build_and_render_single_digest(
                    command="backfill",
                    digest_date=day_str,
                    window_start=day_start,
                    window_end=day_end,
                    target_groups=target_groups,
                    settings=settings,
                    paths=paths,
                    store=store,
                    state=state,
                    deps=deps,
                    preview_mode=False,
                    force=bool(args.force),
                    no_notify=bool(args.no_notify) or (day_str != end_str),
                    no_ai=bool(args.no_ai),
                    use_cursor=False,
                    write_latest=should_update_latest,
                    advance_cursors=False,
                    explicit_group_filter=bool(args.group),
                )
                if rc != 0:
                    return rc
                cur += timedelta(days=1)
        return 0
    except (RunLockError, StateCorruptedError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


def _dir_stats(folder: Path) -> tuple[int, float]:
    if not folder.is_dir():
        return 0, 0.0
    count = 0
    total = 0
    for root, _, files in os.walk(folder):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
                count += 1
            except OSError:
                pass
    return count, round(total / (1024 * 1024), 2)


def _check_scheduled_task_status(task_name: str) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "registered": False, "state": "non-windows"}
    escaped_name = task_name.replace("'", "''")
    ps_cmd = (
        f"$t = Get-ScheduledTask -TaskName '{escaped_name}' -ErrorAction SilentlyContinue; "
        "if ($null -eq $t) { '{\"registered\":false}' } else { "
        "$info = Get-ScheduledTaskInfo -TaskName $t.TaskName -ErrorAction SilentlyContinue; "
        "$obj = @{registered=$true; state=[string]$t.State; "
        "last_run=if($info){[string]$info.LastRunTime}else{''}; "
        "next_run=if($info){[string]$info.NextRunTime}else{''}}; "
        "$obj | ConvertTo-Json -Compress }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            if isinstance(data, dict):
                return data
    except Exception as exc:
        return {"registered": False, "error": type(exc).__name__}
    return {"registered": False}


def _cmd_doctor(args: argparse.Namespace, deps: CliDeps) -> int:
    paths = build_paths()
    settings = load_settings(paths.settings_file)
    paths = build_paths(configured_data_dir=settings.runtime_data_dir, project_root=paths.project_root)
    groups_file_exists = paths.groups_file.is_file()
    registry = load_groups(paths.groups_file) if groups_file_exists else GroupsRegistry()

    qqdata_cli = deps.qqdata_factory()
    qqdata_status: dict[str, Any] = {"ok": False, "login_required": False, "detail": ""}
    try:
        hres = qqdata_cli.health(repair=False)
        qqdata_status = {
            "ok": bool(hres.reachable and hres.authenticated and hres.online and not hres.needs_login),
            "reachable": hres.reachable,
            "authenticated": hres.authenticated,
            "online": hres.online,
            "login_required": hres.needs_login,
            "mode": hres.mode,
        }
    except QqLoginRequiredError as exc:
        qqdata_status = {"ok": False, "login_required": True, "detail": str(exc)}
    except QqdataError as exc:
        qqdata_status = {"ok": False, "login_required": False, "detail": str(exc)}

    sec_file = resolve_qce_security_file(settings.ingest.qce_security_file)
    sec_exists = sec_file.is_file()
    sec_has_token = False
    if sec_exists:
        try:
            sec_payload = json.loads(sec_file.read_text(encoding="utf-8"))
            sec_has_token = bool(str(sec_payload.get("accessToken") or "").strip())
        except Exception:
            sec_has_token = False

    qce_factory = deps.qce_factory or _default_qce_factory
    qce_http_status: dict[str, Any] = {"ok": False}
    try:
        with qce_factory(settings) as qce_cli:
            hdata = qce_cli.get_health()
            qce_http_status = {
                "ok": str(hdata.get("status") or "").lower() == "healthy" and hdata.get("online") is not False,
                "status": hdata.get("status"),
                "online": hdata.get("online"),
            }
    except QceError as exc:
        qce_http_status = {"ok": False, "detail": str(exc)}

    env_keys: dict[str, bool] = {}
    for cfg in [settings.ai.text_primary, *settings.ai.text_fallbacks, settings.ai.vlm_primary]:
        env_keys[cfg.api_key_env] = bool(os.environ.get(cfg.api_key_env, "").strip())

    nt_root = resolve_qq_nt_data_root(settings.ingest.qq_nt_data_root)
    assets_count, assets_mb = _dir_stats(paths.assets_root)
    runtime_count, runtime_mb = _dir_stats(paths.data_root)
    protocol_ok = is_protocol_registered(settings.notify.protocol_scheme)
    task_status = _check_scheduled_task_status(settings.schedule.task_name)

    report: dict[str, Any] = {
        "python": {
            "version": sys.version.split()[0],
            "executable": sys.executable,
            "utf8_mode": bool(getattr(sys.flags, "utf8_mode", 0)) or os.environ.get("PYTHONUTF8") == "1",
        },
        "qqdata_health": qqdata_status,
        "qce_http_health": qce_http_status,
        "qce_security_file": {
            "path": str(sec_file),
            "exists": sec_exists,
            "access_token_present": sec_has_token,
        },
        "api_keys_present": env_keys,
        "nt_data": {
            "found": nt_root is not None,
            "path": str(nt_root) if nt_root is not None else None,
        },
        "storage": {
            "assets_dir": str(paths.assets_root),
            "assets_files": assets_count,
            "assets_mb": assets_mb,
            "assets_cap_mb": settings.media.max_assets_mb,
            "runtime_dir": str(paths.data_root),
            "runtime_files": runtime_count,
            "runtime_mb": runtime_mb,
        },
        "protocol": {
            "scheme": settings.notify.protocol_scheme,
            "registered": protocol_ok,
        },
        "scheduled_task": {
            "task_name": settings.schedule.task_name,
            **task_status,
        },
        "groups": {
            "exists": groups_file_exists,
            "configured_total": len(registry.groups),
            "active_total": len(registry.active_groups()),
            "unlisted_policy": registry.unlisted_policy,
        },
    }

    data_source_ok = bool(qqdata_status.get("ok") or qce_http_status.get("ok"))
    critical_ok = (
        data_source_ok
        and sec_exists
        and sec_has_token
        and any(env_keys.values())
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"qq-digest doctor v{__version__}")
        print(f"  [PASS] Python {report['python']['version']} ({report['python']['executable']})")
        if qqdata_status.get("ok"):
            q_label = "PASS"
        elif qce_http_status.get("ok"):
            q_label = "WARN"
        else:
            q_label = "FAIL"
        print(f"  [{q_label}] qqdata health (optional): {qqdata_status}")
        h_label = "PASS" if qce_http_status.get("ok") else "FAIL"
        print(f"  [{h_label}] QCE HTTP health: {qce_http_status}")
        s_label = "PASS" if (sec_exists and sec_has_token) else "FAIL"
        print(f"  [{s_label}] QCE security file: exists={sec_exists}, token_present={sec_has_token} ({sec_file})")
        k_summary = ", ".join(f"{k}={v}" for k, v in env_keys.items())
        k_label = "PASS" if any(env_keys.values()) else "WARN"
        print(f"  [{k_label}] API keys present: {k_summary}")
        nt_label = "PASS" if nt_root is not None else "WARN"
        print(f"  [{nt_label}] nt_data path: {nt_root}")
        cap_label = "PASS" if assets_mb <= settings.media.max_assets_mb else "WARN"
        print(
            f"  [{cap_label}] Vault assets: {assets_mb:.2f} MB / {settings.media.max_assets_mb} MB "
            f"({assets_count} files); external runtime: {runtime_mb:.2f} MB"
        )
        p_label = "PASS" if protocol_ok else "WARN"
        print(f"  [{p_label}] HKCU {settings.notify.protocol_scheme}:// protocol registered={protocol_ok}")
        t_reg = bool(task_status.get("registered"))
        t_label = "PASS" if t_reg else "WARN"
        print(f"  [{t_label}] ScheduledTask {settings.schedule.task_name}: {task_status}")
        if not groups_file_exists:
            print(
                f"  [WARN] Groups allowlist missing: {paths.groups_file} "
                "(copy config/groups.example.yaml or run groups-sync)"
            )
        else:
            print(
                f"  [PASS] Groups allowlist: {report['groups']['active_total']} active / "
                f"{report['groups']['configured_total']} configured (unlisted={registry.unlisted_policy})"
            )

    return 0 if critical_ok else 1


def _cmd_groups_sync(args: argparse.Namespace, deps: CliDeps) -> int:
    paths = build_paths()
    settings = load_settings(paths.settings_file)
    groups_existed = paths.groups_file.is_file()
    registry = load_groups(paths.groups_file) if groups_existed else GroupsRegistry()
    qqdata_cli = deps.qqdata_factory()

    live_groups: list[dict[str, Any]]
    try:
        live_groups = qqdata_cli.list_groups()
    except QqLoginRequiredError as exc:
        print(f"[ABORT] {exc}", file=sys.stderr)
        return 3
    except QqdataError as qq_exc:
        qce_factory = deps.qce_factory or _default_qce_factory
        try:
            with qce_factory(settings) as qce_cli:
                live_groups = qce_cli.list_groups()
        except QceLoginRequiredError as exc:
            print(f"[ABORT] {exc}", file=sys.stderr)
            return 3
        except QceError as qce_exc:
            print(f"[ERROR] {qq_exc}; QCE 回退失败: {qce_exc}", file=sys.stderr)
            return 4

    by_id = {g.chat_id: g for g in registry.groups}
    added = 0
    updated = 0

    for item in live_groups:
        cid = str(item.get("groupCode") or item.get("chat_id") or item.get("group_id") or "").strip()
        if not cid:
            continue
        name = str(item.get("groupName") or item.get("name") or cid).strip()
        raw_members = item.get("memberCount") if "memberCount" in item else item.get("member_count")
        try:
            member_count = int(raw_members) if raw_members is not None else None
        except (TypeError, ValueError):
            member_count = None

        existing = by_id.get(cid)
        if existing is not None:
            changed = False
            if name and existing.name != name:
                existing.name = name
                changed = True
            if member_count is not None and existing.member_count != member_count:
                existing.member_count = member_count
                changed = True
            if changed:
                updated += 1
        else:
            # Strict opt-in: newly discovered groups are added as SKIP + disabled.
            new_group = GroupConfig(
                chat_id=cid,
                name=name,
                profile=GroupProfile.SKIP,
                enabled=False,
                member_count=member_count,
                include_essence=False,
            )
            registry.groups.append(new_group)
            by_id[cid] = new_group
            added += 1

    if not args.dry_run and (added > 0 or updated > 0 or not groups_existed):
        save_groups(registry, paths.groups_file)

    mode_tag = "DRY-RUN" if args.dry_run else "OK"
    print(f"[{mode_tag}] groups-sync: discovered={len(live_groups)}, updated={updated}, added_as_skip={added}")
    return 0


def _cmd_index_history(args: argparse.Namespace, deps: CliDeps) -> int:
    paths = build_paths()
    settings = load_settings(paths.settings_file)
    paths = build_paths(configured_data_dir=settings.runtime_data_dir, project_root=paths.project_root)
    paths.ensure_runtime_dirs()

    days = issue_dates(paths.digests_dir)
    refreshed = 0
    if args.refresh_html:
        for day in days:
            html_path = paths.digest_html_for(day)
            if html_path.is_file():
                refresh_html_shell(html_path, paths.templates_dir, days)
                refreshed += 1
        if paths.latest_html.is_file():
            refresh_html_shell(paths.latest_html, paths.templates_dir, days)
            refreshed += 1

    summary = HistoryStore(paths.state_dir).sync_digests_dir(paths.digests_dir)
    print(
        f"[OK] index-history: days={len(days)} refreshed={refreshed} "
        f"summary={json.dumps(summary, ensure_ascii=False)}"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qq-digest",
        description="Automated daily illustrated QQ group digest CLI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Generate and publish daily digest into Vault.")
    p_run.add_argument("--hours", type=int, default=None, help="Lookback hours when overriding cursor.")
    p_run.add_argument("--since-cursor", action="store_true", help="Use incremental per-group cursor.")
    p_run.add_argument("--date", default=None, help="Past dates end at local midnight and leave the live cursor unchanged.")
    p_run.add_argument("--group", action="append", default=None, help="Write a separate filtered edition without advancing cursors.")
    p_run.add_argument("--force", action="store_true", help="Re-render even if no new unseen messages.")
    p_run.add_argument("--no-notify", action="store_true", help="Disable Windows Toast notification.")
    p_run.add_argument("--no-ai", action="store_true", help="Use deterministic extractive fallback without AI.")

    p_preview = sub.add_parser("preview", help="Dry-run to external preview dir (never mutates Vault or cursor).")
    p_preview.add_argument("--hours", type=int, default=24, help="Lookback hours (default: 24).")
    p_preview.add_argument("--date", default=None, help="Target preview date (YYYY-MM-DD).")
    p_preview.add_argument("--group", action="append", default=None, help="Filter to specific allowlisted chat_id.")
    p_preview.add_argument("--no-ai", action="store_true", help="Use deterministic extractive fallback without AI.")

    p_backfill = sub.add_parser("backfill", help="Backfill per-day digests across a date range.")
    p_backfill.add_argument("--from", dest="from_date", required=True, help="Start date (YYYY-MM-DD).")
    p_backfill.add_argument("--to", dest="to_date", required=True, help="End date (YYYY-MM-DD).")
    p_backfill.add_argument("--group", action="append", default=None, help="Write a separate filtered edition without replacing full reports.")
    p_backfill.add_argument("--force", action="store_true", help="Force regeneration.")
    p_backfill.add_argument("--no-notify", action="store_true", help="Disable Windows Toast notification.")
    p_backfill.add_argument("--no-ai", action="store_true", help="Use deterministic extractive fallback without AI.")

    p_doctor = sub.add_parser("doctor", help="Check Python, qqdata, QCE, API keys, storage, protocol, and task.")
    p_doctor.add_argument("--json", action="store_true", help="Output structured JSON diagnostics.")

    p_sync = sub.add_parser("groups-sync", help="Refresh config/groups.yaml names/counts safely (new=skip).")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview changes without saving groups.yaml.")

    p_idx = sub.add_parser("index-history", help="Sync historical HTML digests into history.sqlite3.")
    p_idx.add_argument("--refresh-html", action="store_true", help="Upgrade HTML shells across dated and latest reports.")

    return parser


def main(argv: Sequence[str] | None = None, *, deps: CliDeps | None = None) -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    resolved_deps = deps or CliDeps()

    try:
        if args.command == "run":
            return _cmd_run(args, resolved_deps)
        if args.command == "preview":
            return _cmd_preview(args, resolved_deps)
        if args.command == "backfill":
            return _cmd_backfill(args, resolved_deps)
        if args.command == "doctor":
            return _cmd_doctor(args, resolved_deps)
        if args.command == "groups-sync":
            return _cmd_groups_sync(args, resolved_deps)
        if args.command == "index-history":
            return _cmd_index_history(args, resolved_deps)
        parser.print_help()
        return 2
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
