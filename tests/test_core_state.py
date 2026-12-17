# -*- coding: utf-8 -*-
"""Unit tests for paths, domain models, configuration allowlists, and state store."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.dont_write_bytecode = True

from qq_digest.config import GroupsRegistry, load_groups, load_settings, save_groups
from qq_digest.models import (
    DailyDigest,
    FunCategory,
    FunEntry,
    GroupConfig,
    GroupProfile,
    MediaKind,
    MediaRef,
    MediaStatus,
    NormalizedMessage,
    QuietGroupSummary,
    ResolvedMedia,
    RunReceipt,
    SHANGHAI_TZ,
    TopHighlight,
    UsefulCategory,
    UsefulEntry,
    UsefulImportance,
)
from qq_digest.paths import (
    DEFAULT_PROJECT_ROOT,
    atomic_write_text,
    build_paths,
    resolve_data_root,
    resolve_qce_export_staging_dir,
    resolve_qce_resources_dir,
)
from qq_digest.state import (
    DigestState,
    RunLockError,
    StateCorruptedError,
    StateStore,
)


def test_paths_isolated_from_vault(isolated_env: dict[str, Path]) -> None:
    paths = build_paths()
    assert paths.data_root == isolated_env["data_dir"].resolve()
    assert paths.project_root == isolated_env["project_dir"].resolve()
    paths.ensure_runtime_dirs()
    assert paths.state_dir.is_dir()
    assert paths.media_staging_dir.is_dir()
    assert paths.raw_dir.is_dir()
    assert not paths.digests_dir.exists()


def test_default_data_root_outside_vault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("QQ_DIGEST_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    root = resolve_data_root()
    assert root == (tmp_path / "LocalApp" / "qq-group-digest").resolve()
    assert DEFAULT_PROJECT_ROOT not in root.parents


def test_atomic_write_text_utf8_no_bom(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "sample.md"
    atomic_write_text(target, "# 日报\n内容")
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.decode("utf-8") == "# 日报\n内容"
    assert list(target.parent.glob("*.tmp")) == []


def test_models_normalization_and_roundtrip() -> None:
    group = GroupConfig(chat_id=123456, name="测试群", profile=GroupProfile.STUDY_NOTICE)
    assert group.chat_id == "123456"

    media = MediaRef(media_id="m1", md5="  ABCDEF0123456789ABCDEF0123456789 ")
    assert media.md5 == "abcdef0123456789abcdef0123456789"

    naive_dt = datetime(2026, 12, 15, 20, 30, 0)
    msg = NormalizedMessage(
        message_id="msg-1",
        chat_id="123456",
        chat_name="测试群",
        profile=GroupProfile.STUDY_NOTICE,
        timestamp=naive_dt,
        sender_name="课代表",
        text="明天交作业",
        media_refs=[media],
    )
    assert msg.timestamp.tzinfo == SHANGHAI_TZ

    digest = DailyDigest(
        digest_date="2026-12-15",
        generated_at=naive_dt,
        window_start=naive_dt - timedelta(hours=24),
        window_end=naive_dt,
        stats={"monitored_groups": 1, "total_messages": 10},
        highlights=TopHighlight(urgent_notices=["明天交作业"]),
        useful_entries=[
            UsefulEntry(
                entry_id="u1",
                title="编译原理作业截止",
                summary="明晚 23:59 前提交实验报告",
                category=UsefulCategory.NOTICE_DDL,
                importance=UsefulImportance.URGENT,
                chat_id="123456",
                chat_name="测试群",
                media_ids=["m1"],
            )
        ],
        fun_entries=[
            FunEntry(
                entry_id="f1",
                title="群友经典发言",
                summary="关于复习状态的自嘲",
                category=FunCategory.QUOTABLE,
                chat_id="123456",
                chat_name="测试群",
            )
        ],
        quiet_groups=[
            QuietGroupSummary(
                chat_id="999",
                chat_name="静默课程群",
                profile=GroupProfile.STUDY_NOTICE,
                status_label="quiet",
                one_liner="0条 · 静默",
            )
        ],
        media_map={
            "m1": ResolvedMedia(
                media_id="m1",
                kind=MediaKind.IMAGE,
                status=MediaStatus.RESOLVED,
                tier="local_cache",
                detected_format="webp",
                byte_size=1234,
                asset_rel_path="assets/2026-12-15/abc.webp",
            )
        },
    )
    restored = DailyDigest.model_validate_json(digest.model_dump_json())
    assert restored.digest_date == "2026-12-15"
    assert restored.useful_entries[0].importance == UsefulImportance.URGENT
    assert restored.media_map["m1"].status == MediaStatus.RESOLVED

    receipt = RunReceipt(
        run_id="r1",
        command="run",
        started_at=naive_dt,
        finished_at=naive_dt,
        digest_date="2026-12-15",
        status="success",
        cursor_advanced=True,
    )
    assert receipt.started_at.tzinfo == SHANGHAI_TZ


def test_real_repo_configs_validate_cleanly() -> None:
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    assert settings.ai.text_primary.model == "qwen3.5-plus"
    assert settings.ai.text_primary.extra_body == {"enable_thinking": False}
    assert settings.ai.vlm_primary.model == "qwen3-vl-plus"
    assert [fb.model for fb in settings.ai.text_fallbacks] == ["deepseek-flash", "kimi-k2.6"]
    assert settings.ai.text_fallbacks[1].temperature is None
    assert settings.media.assets_retention_days == 21
    assert settings.media.max_assets_mb == 150
    assert settings.schedule.daily_time == "21:00"
    assert settings.schedule.timezone == "Asia/Shanghai"
    assert settings.notify.protocol_scheme == "qqdigest"

    groups_path = DEFAULT_PROJECT_ROOT / "config" / "groups.yaml"
    if groups_path.is_file():
        registry = load_groups(groups_path)
        assert registry.unlisted_policy == "skip"
        assert not registry.is_allowed("999999999999")
        for skipped in registry.groups:
            if skipped.profile == GroupProfile.SKIP or not skipped.enabled:
                assert not registry.is_allowed(skipped.chat_id)

    staging = resolve_qce_export_staging_dir()
    assert staging.parent.name == "exports"
    assert resolve_qce_resources_dir().name == "images"


def test_groups_registry_allowlist_denylist_and_save(tmp_path: Path) -> None:
    reg = GroupsRegistry(
        denylist_chat_ids=["222"],
        groups=[
            GroupConfig(chat_id="111", name="课程群", profile=GroupProfile.STUDY_NOTICE),
            GroupConfig(chat_id="222", name="屏蔽群", profile=GroupProfile.FUN_SOCIAL),
            GroupConfig(chat_id="333", name="跳过群", profile=GroupProfile.SKIP),
            GroupConfig(chat_id="444", name="停用群", profile=GroupProfile.TECH_CURATED, enabled=False),
        ],
    )
    assert [g.chat_id for g in reg.active_groups()] == ["111"]
    assert reg.is_allowed("111") is True
    assert reg.is_allowed("222") is False
    assert reg.is_allowed("333") is False
    assert reg.is_allowed("444") is False
    assert reg.is_allowed("555") is False

    out = save_groups(reg, tmp_path / "groups.yaml")
    reloaded = load_groups(out)
    assert [g.chat_id for g in reloaded.active_groups()] == ["111"]

    with pytest.raises(ValidationError):
        GroupsRegistry(
            groups=[
                GroupConfig(chat_id="111", name="A"),
                GroupConfig(chat_id="111", name="B"),
            ]
        )


def test_state_store_cursor_dedup_and_corruption(tmp_path: Path) -> None:
    store = StateStore(
        state_file=tmp_path / "state" / "digest_state.json",
        lock_file=tmp_path / "state" / "run.lock",
        seen_ring_size=3,
    )
    state = store.load()
    assert state == DigestState()

    t1 = datetime(2026, 12, 15, 10, 0, tzinfo=SHANGHAI_TZ)
    t2 = datetime(2026, 12, 15, 11, 0, tzinfo=SHANGHAI_TZ)
    t3 = datetime(2026, 12, 15, 12, 0, tzinfo=SHANGHAI_TZ)
    t4 = datetime(2026, 12, 15, 13, 0, tzinfo=SHANGHAI_TZ)

    batch1 = [
        NormalizedMessage(message_id="m1", chat_id="g1", chat_name="G", timestamp=t1),
        NormalizedMessage(message_id="m2", chat_id="g1", chat_name="G", timestamp=t2),
        NormalizedMessage(message_id="m2", chat_id="g1", chat_name="G", timestamp=t2),
    ]
    unseen1 = store.filter_unseen(state, "g1", batch1)
    assert [m.message_id for m in unseen1] == ["m1", "m2"]

    store.advance_group_cursor(state, "g1", unseen1, run_at=t2)
    store.mark_digest_completed(state, "2026-12-15", t2)
    store.save(state)

    reloaded = store.load()
    assert reloaded.last_digest_date == "2026-12-15"
    since = store.get_fetch_since(reloaded, "g1", default_since=t1, overlap_minutes=5)
    assert since == t2 - timedelta(minutes=5)
    clamped_since = store.get_fetch_since(
        reloaded,
        "g1",
        default_since=t1,
        overlap_minutes=5,
        floor_since=t2,
    )
    assert clamped_since == t2

    batch2 = [
        NormalizedMessage(message_id="m2", chat_id="g1", chat_name="G", timestamp=t2),
        NormalizedMessage(message_id="m3", chat_id="g1", chat_name="G", timestamp=t3),
        NormalizedMessage(message_id="m4", chat_id="g1", chat_name="G", timestamp=t4),
    ]
    unseen2 = store.filter_unseen(reloaded, "g1", batch2)
    assert [m.message_id for m in unseen2] == ["m3", "m4"]

    store.advance_group_cursor(reloaded, "g1", unseen2, run_at=t4)
    # Bounded ring size = 3 keeps latest 3 IDs [m2, m3, m4]
    assert reloaded.groups["g1"].seen_msg_ids == ["m2", "m3", "m4"]

    # Monotonic cursor does not regress when an older batch is passed
    store.advance_group_cursor(
        reloaded,
        "g1",
        [NormalizedMessage(message_id="m0", chat_id="g1", chat_name="G", timestamp=t1)],
        run_at=t4,
    )
    assert datetime.fromisoformat(reloaded.groups["g1"].last_msg_ts) == t4

    # Corrupt state must raise explicit error rather than silently resetting
    store.state_file.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(StateCorruptedError):
        store.load()


def test_state_store_run_lock_and_stale_recovery(tmp_path: Path) -> None:
    store = StateStore(
        state_file=tmp_path / "state" / "digest_state.json",
        lock_file=tmp_path / "state" / "run.lock",
    )
    with store.acquire_run_lock():
        assert store.lock_file.exists()
        with pytest.raises(RunLockError):
            with store.acquire_run_lock():
                pass
    assert not store.lock_file.exists()

    # Simulate crashed dead PID lockfile -> should recover cleanly
    store.lock_file.parent.mkdir(parents=True, exist_ok=True)
    store.lock_file.write_text(
        json.dumps({"pid": 99999999, "started_at": datetime.now(SHANGHAI_TZ).isoformat()}),
        encoding="utf-8",
    )
    with store.acquire_run_lock():
        assert store.lock_file.exists()
    assert not store.lock_file.exists()


def test_v3_models_and_feedback_store_tables_migration_and_settings(tmp_path: Path) -> None:
    import sqlite3

    from qq_digest.feedback import (
        DEFAULT_CURATION,
        DEFAULT_SHORTCUTS,
        Feedback,
        FeedbackStore,
        ReadingPreferences,
    )

    naive_dt = datetime(2026, 12, 16, 10, 0, 0)
    msg = NormalizedMessage(
        message_id="m_at",
        chat_id="101",
        chat_name="课程群",
        timestamp=naive_dt,
        text="@测试员 收到请回复",
        mentions_me=True,
    )
    assert msg.mentions_me is True
    assert NormalizedMessage(message_id="m_def", chat_id="101", chat_name="课程群", timestamp=naive_dt).mentions_me is False

    entry = UsefulEntry(
        entry_id="u_at",
        title="点名确认",
        summary="需要回复收到",
        chat_id="101",
        chat_name="课程群",
        mentions_me=True,
        needs_reply=True,
        self_participated=False,
    )
    restored_entry = UsefulEntry.model_validate_json(entry.model_dump_json())
    assert restored_entry.mentions_me is True
    assert restored_entry.needs_reply is True
    assert restored_entry.self_participated is False

    # Seed legacy v2 SQLite tables first to verify additive migration preserves all existing data.
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    db_path = state_dir / "feedback.sqlite3"
    legacy_fb = Feedback(
        key="a" * 24,
        day="2026-12-15",
        anchor="useful-u1",
        kind="useful",
        group="101",
        name="课程群",
        category="notice_ddl",
        title="旧通知",
        vote=1,
        saved=True,
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE feedback (key TEXT PRIMARY KEY, changed INTEGER, payload TEXT)")
        conn.execute("CREATE TABLE read_days (day TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE appearance (name TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO feedback VALUES (?, ?, ?)", (legacy_fb.key, 123, legacy_fb.model_dump_json()))
        conn.execute("INSERT INTO read_days VALUES ('2026-12-15')")
        conn.execute("INSERT INTO appearance VALUES ('theme', 'dark')")

    store = FeedbackStore(state_dir)
    # Existing data intact
    assert [f.key for f in store.read()] == [legacy_fb.key]
    assert store.read_days() == ["2026-12-15"]
    assert store.appearance() == {"theme": "dark"}

    # Defaults before writing settings
    settings_init = store.get_settings()
    assert settings_init["shortcuts"] == DEFAULT_SHORTCUTS
    assert settings_init["curation"] == DEFAULT_CURATION

    # Triage confirm -> global todo upsert -> toggle done -> dismiss -> reset
    triage_map, todos = store.apply_triage(
        "k1",
        "confirm",
        {
            "notice_key": "101:m1",
            "chat_id": "101",
            "chat_name": "编译原理课程群",
            "title": "实验四截止",
            "summary": "周五 18:00 前提交",
            "deadline_text": "周五 18:00",
            "source_day": "2026-12-16",
            "anchor": "useful-u1",
            "needs_reply": True,
        },
    )
    assert triage_map == {"k1": "confirmed"}
    assert len(todos) == 1
    assert todos[0].id == "k1"
    assert todos[0].notice_key == "101:m1"
    assert todos[0].needs_reply is True
    assert todos[0].done is False

    todos_done = store.update_todo("k1", "toggle_done")
    assert todos_done[0].done is True
    with pytest.raises(LookupError):
        store.update_todo("nonexistent", "toggle_done")

    # Dismissing another notice adds a gentle negative signal without breaking ReadingPreferences
    triage_map2, todos2 = store.apply_triage(
        "k2",
        "dismiss",
        {"chat_id": "202", "title": "拼车广告推广", "category": "life_info", "source_day": "2026-12-16"},
    )
    assert triage_map2 == {"k1": "confirmed", "k2": "dismissed"}
    assert len(todos2) == 1
    prefs = ReadingPreferences([], dismissed_items=store.read_dismissed_triage())
    neg_entry = UsefulEntry(
        entry_id="u_ad",
        title="拼车广告推广通知",
        summary="欢迎拼车",
        chat_id="202",
        chat_name="水群",
        category=UsefulCategory.LIFE_INFO,
    )
    assert prefs.entry_score(neg_entry) < 0

    # Resetting k1 removes both triage and todo
    triage_map3, todos3 = store.apply_triage("k1", "reset")
    assert "k1" not in triage_map3
    assert todos3 == []

    # Settings validation: swap allowed, duplicates rejected, curation validated, scoped reset works
    swapped = store.save_settings(shortcuts={"next_item": "k", "prev_item": "j"})
    assert swapped["shortcuts"]["next_item"] == "k"
    assert swapped["shortcuts"]["prev_item"] == "j"
    with pytest.raises(ValueError):
        store.save_settings(shortcuts={"next_item": "t"})  # collides with toggle_theme

    updated_cu = store.save_settings(
        curation={
            "skip_self_participated": False,
            "block_carpool_ads": True,
            "custom_mute_keywords": ["  拼车 ", "拼车", "代写"],
        }
    )
    assert updated_cu["curation"]["skip_self_participated"] is False
    assert updated_cu["curation"]["custom_mute_keywords"] == ["拼车", "代写"]

    reset_sc = store.save_settings(reset="shortcuts")
    assert reset_sc["shortcuts"] == DEFAULT_SHORTCUTS
    assert reset_sc["curation"]["skip_self_participated"] is False

    reset_all = store.save_settings(reset=True)
    assert reset_all["shortcuts"] == DEFAULT_SHORTCUTS
    assert reset_all["curation"] == DEFAULT_CURATION

    # Existing legacy data still untouched!
    assert [f.key for f in store.read()] == [legacy_fb.key]
    assert store.read_days() == ["2026-12-15"]
    assert store.appearance() == {"theme": "dark"}


def test_shared_art_assets_and_view_context_contracts(tmp_path: Path) -> None:
    import shutil

    from qq_digest.models import FileRef, NoticeAmendment, NoticeEvidence
    from qq_digest.paths import DigestPaths
    from qq_digest.render._view import build_render_context
    from qq_digest.render.html_renderer import render_html_digest

    project_dir = tmp_path / "project"
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", project_dir / "templates")
    paths = DigestPaths(project_root=project_dir, data_root=tmp_path / "runtime")
    now = datetime(2026, 12, 16, 20, 0, tzinfo=SHANGHAI_TZ)

    # 1. Quiet day -> "今日太平 · 宜安心复习"
    quiet_digest = DailyDigest(
        digest_date="2026-12-16",
        generated_at=now,
        window_start=now - timedelta(hours=24),
        window_end=now,
        stats={"shares_omitted_media_only": 3},
    )
    ctx_quiet = build_render_context(quiet_digest, paths, paths.digest_html_for("2026-12-16"))
    assert ctx_quiet["stamp_text"] == "今日太平 · 宜安心复习"
    assert ctx_quiet["shares_omitted_count"] == 3
    assert ctx_quiet["inbox_cards"] == []

    # 2. Needs reply -> "点名待复", included in inbox_cards with notice_key & ics_data
    reply_entry = UsefulEntry(
        entry_id="u_reply",
        title="助教点名核对名单",
        summary="请今天 22:00 前回复确认",
        category=UsefulCategory.QA_DISCUSSION,
        importance=UsefulImportance.REFERENCE,
        chat_id="101",
        chat_name="编译原理课程群",
        deadline_text="明天 18:30",
        source_message_ids=["m99"],
        mentions_me=True,
        needs_reply=True,
    )
    reply_digest = quiet_digest.model_copy(update={"useful_entries": [reply_entry]})
    ctx_reply = build_render_context(reply_digest, paths, paths.digest_html_for("2026-12-16"))
    assert ctx_reply["stamp_text"] == "点名待复"
    assert len(ctx_reply["inbox_cards"]) == 1
    card = ctx_reply["inbox_cards"][0]
    assert card["notice_key"] == "101:m99"
    assert card["needs_reply"] is True
    assert card["ics_data"] is not None
    assert card["ics_data"]["date"] == "20261217"
    assert card["ics_data"]["start_time"] == "183000"
    assert card["ics_data"]["all_day"] is False

    # 3. Course resource without needs_reply or amendment -> "今日有新卷宗"
    file_entry = UsefulEntry(
        entry_id="u_file",
        title="期末复习课件",
        summary="已上传群文件",
        category=UsefulCategory.COURSE_RESOURCE,
        importance=UsefulImportance.IMPORTANT,
        chat_id="101",
        chat_name="编译原理课程群",
        files=[FileRef(file_name="review.pdf", ext="pdf")],
    )
    ctx_file = build_render_context(
        quiet_digest.model_copy(update={"useful_entries": [file_entry]}),
        paths,
        paths.digest_html_for("2026-12-16"),
    )
    assert ctx_file["stamp_text"] == "今日有新卷宗"

    # 4. Cross-day amendment -> "改期急件"
    ev = NoticeEvidence(digest_date="2026-12-15", chat_id="101", chat_name="编译原理课程群", message_ids=["m1"], excerpt="原定周五")
    amend = NoticeAmendment(
        amendment_id="amend-1",
        notice_key="101:m1",
        chat_id="101",
        chat_name="编译原理课程群",
        title="作业改期",
        status="confirmed_reschedule",
        previous_deadline="周五 18:00",
        effective_deadline="周日 18:00",
        summary="改期至周日",
        origin_evidence=ev,
        match_basis="reply_id",
    )
    ctx_amend = build_render_context(
        reply_digest.model_copy(update={"notice_amendments": [amend]}),
        paths,
        paths.digest_html_for("2026-12-16"),
    )
    assert ctx_amend["stamp_text"] == "改期急件"
    assert ctx_amend["amendment_rows"][0]["status_label"] == "改期急件"
    assert ctx_amend["amendment_rows"][0]["ics_data"]["start_time"] == "180000"

    # 5. render_html_digest copies shared art assets next to output_path.parent once
    res = render_html_digest(reply_digest, paths)
    shared_dir = paths.digests_dir / "assets" / "shared"
    for fname in ("campus-day.webp", "campus-night.webp", "chat-avatars.webp"):
        assert (shared_dir / fname).is_file()
        assert (shared_dir / fname).stat().st_size > 0
    mtime_before = (shared_dir / "campus-day.webp").stat().st_mtime_ns
    render_html_digest(reply_digest, paths)
    assert (shared_dir / "campus-day.webp").stat().st_mtime_ns == mtime_before
    assert res.dated_path.is_file()


@pytest.mark.parametrize("customized", [False, True])
def test_old_reader_shortcuts_upgrade_without_losing_custom_keys(tmp_path: Path, customized: bool) -> None:
    import sqlite3

    from qq_digest.feedback import DEFAULT_SHORTCUTS, FeedbackStore

    legacy = {
        "next_item": "j", "prev_item": "k", "open_search": "/",
        "prev_day": "[", "next_day": "]", "toggle_save": "s",
        "toggle_like": "l", "confirm_notice": "e", "dismiss_notice": "x",
        "toggle_theme": "t", "open_settings": ",",
    }
    if customized:
        legacy.update(next_item="Q", prev_day="w")
    store = FeedbackStore(tmp_path)
    store.save_settings(reset=True)
    with sqlite3.connect(store.path) as db:
        db.execute(
            "INSERT INTO user_settings (key, value, updated_at) VALUES ('shortcuts', ?, 0)",
            (json.dumps(legacy),),
        )

    migrated = store.get_shortcuts()
    if customized:
        assert migrated["next_item"] == "q"
        assert migrated["prev_day"] == "w"
        assert migrated["toggle_like"] == "l"
        assert migrated["toggle_dislike"] != "w"
    else:
        assert migrated == DEFAULT_SHORTCUTS
        assert {action: migrated[action] for action in (
            "prev_day", "next_day", "prev_section", "next_section", "toggle_like",
            "toggle_dislike", "open_comment", "confirm_notice", "dismiss_notice",
        )} == {
            "prev_day": "-", "next_day": "=", "prev_section": "[", "next_section": "]",
            "toggle_like": "q", "toggle_dislike": "w", "open_comment": "e",
            "confirm_notice": "a", "dismiss_notice": "x",
        }
    assert len(set(migrated.values())) == len(DEFAULT_SHORTCUTS)
    with pytest.raises(ValueError, match="Duplicate"):
        store.save_settings(shortcuts={"open_comment": migrated["prev_section"]})
    assert store.save_settings(shortcuts={"open_settings": ";"})["shortcuts"] == {
        **migrated, "open_settings": ";",
    }


def test_load_settings_merges_local_override_and_missing_groups_message(tmp_path: Path) -> None:
    import yaml

    from qq_digest.ingest.qce_client import QceClient

    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    base_cfg = yaml.safe_load((DEFAULT_PROJECT_ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    settings_path = cfg_dir / "settings.yaml"
    settings_path.write_text(yaml.safe_dump(base_cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    local_path = cfg_dir / "settings.local.yaml"
    local_path.write_text(
        yaml.safe_dump(
            {
                "schedule": {"daily_time": "22:30"},
                "notify": {"obsidian_vault_name": "StudyVault", "obsidian_rel_path": "QQ/latest.md"},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    merged = load_settings(settings_path)
    assert merged.schedule.daily_time == "22:30"
    assert merged.schedule.timezone == "Asia/Shanghai"
    assert merged.notify.obsidian_vault_name == "StudyVault"
    assert merged.notify.obsidian_rel_path == "QQ/latest.md"

    base_only = load_settings(settings_path, include_local=False)
    assert base_only.schedule.daily_time == "21:00"
    assert base_only.notify.obsidian_vault_name is None

    with pytest.raises(FileNotFoundError, match=r"groups\.example\.yaml|groups-sync"):
        load_groups(cfg_dir / "groups.yaml")

    example_reg = load_groups(DEFAULT_PROJECT_ROOT / "config" / "groups.example.yaml")
    assert example_reg.unlisted_policy == "skip"
    assert len(example_reg.active_groups()) == 3

    import httpx

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "success": True,
                "data": {"groups": [{"groupCode": "100001", "groupName": "测试群", "memberCount": 42}]},
            },
        )
    )
    with httpx.Client(base_url="http://127.0.0.1:40653", transport=transport) as hc:
        qce = QceClient(http_client=hc, token_override="dummy")
        groups = qce.list_groups()
        assert len(groups) == 1 and groups[0]["groupCode"] == "100001"
