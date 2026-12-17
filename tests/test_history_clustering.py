# -*- coding: utf-8 -*-
"""Tests for v4 local history index, 3-layer clustering, overrides, search, omnibus, and shell refresh."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

import pytest

from qq_digest.clustering import cluster_entries
from qq_digest.history import HistoryStore, refresh_html_shell
from qq_digest.models import (
    DailyDigest,
    FileRef,
    ForwardedChat,
    ForwardLine,
    FunCategory,
    FunEntry,
    GroupProfile,
    LinkRef,
    MediaStatus,
    QuietGroupSummary,
    QuoteTurn,
    ResolvedMedia,
    SHANGHAI_TZ,
    UsefulCategory,
    UsefulEntry,
    UsefulImportance,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = PROJECT_ROOT / "templates"


def _make_entry(
    key: str,
    day: str,
    title: str,
    summary: str = "",
    *,
    kind: str = "useful",
    category: str = "tech_tool",
    importance: str = "reference",
    is_notice: bool = False,
    chat_id: str = "1001",
    chat_name: str = "测试群A",
    deadline_text: str = "",
    links: list[dict[str, str]] | None = None,
    files: list[dict[str, object]] | None = None,
    media: list[dict[str, object]] | None = None,
    source_message_ids: list[str] | None = None,
) -> dict[str, object]:
    return {
        "entry_key": key,
        "day": day,
        "anchor": f"{kind}-{key}",
        "kind": kind,
        "category": category,
        "category_label": category,
        "importance": importance,
        "importance_label": importance,
        "is_notice": is_notice,
        "needs_reply": False,
        "chat_id": chat_id,
        "chat_name": chat_name,
        "timestamp_range": "10:00 - 10:15",
        "title": title,
        "summary": summary or title,
        "punchline": "",
        "deadline_text": deadline_text,
        "action_items": [],
        "files": files or [],
        "links": links or [],
        "media": media or [],
        "quote_turns": [{"sender": "群友", "text": summary or title, "timestamp": "10:05"}],
        "quote_html": "",
        "source_message_ids": source_message_ids or [],
    }


def test_cluster_exact_layer1_signals() -> None:
    e_url1 = _make_entry(
        "k1", "2026-12-14", "工具 A 推荐", "推荐一个网站",
        links=[{"url": "https://example.com/tool?utm_source=qq", "title": "Tool"}],
    )
    e_url2 = _make_entry(
        "k2", "2026-12-15", "另一个标题", "群友也发了这个链接",
        chat_id="1002", chat_name="测试群B",
        links=[{"url": "https://example.com/tool/", "title": "Tool"}],
    )
    e_title1 = _make_entry(
        "k3", "2026-12-14", "如果你的老婆长这样", "图一乐",
        kind="fun", category="picture", chat_id="2001", chat_name="趣闻群",
    )
    e_title2 = _make_entry(
        "k4", "2026-12-16", "如果你的老婆长这样", "图一乐",
        kind="fun", category="picture", chat_id="2002", chat_name="另一个群",
    )
    # Must never merge across useful vs fun even with identical title
    e_cross = _make_entry(
        "k5", "2026-12-16", "如果你的老婆长这样", "正事版",
        kind="useful", category="life_info", chat_id="2003", chat_name="正事群",
    )

    clusters = cluster_entries([e_url1, e_url2, e_title1, e_title2, e_cross])
    by_key = {s["entry_key"]: c for c in clusters for s in c["sources"]}

    assert by_key["k1"]["topic_id"] == by_key["k2"]["topic_id"]
    assert by_key["k1"]["match_layer"] == "exact"
    assert by_key["k3"]["topic_id"] == by_key["k4"]["topic_id"]
    assert by_key["k5"]["topic_id"] != by_key["k3"]["topic_id"]


def test_cluster_aspect_separation_and_notice_merging() -> None:
    entries = [
        _make_entry("g1", "2026-12-12", "OpenAI发布GPT-6.3 Astra：支持音视频理解", "发布新模型"),
        _make_entry("g2", "2026-12-12", "用户实测 GPT-6.3 表现良好", "实测 GPT-6.3 能力优于 6.2", chat_id="1002", chat_name="群B"),
        _make_entry("g3", "2026-12-16", "长效 Key 市场价格回落至 85 元", "90 天质保长效 Key 价格下降", chat_id="1003", chat_name="群C"),
        _make_entry("d1", "2026-12-14", "DSH Go 0.3.0 更新致插件大面积失效", "插件不兼容需要回滚"),
        _make_entry("d2", "2026-12-16", "DSH Go 更新后插件市场功能异常", "插件市场无法加载报错", chat_id="1002", chat_name="群B"),
        _make_entry("d3", "2026-12-16", "DSH Go 2.0.0 更新公告：多Agent控制台上线", "正式发布 2.0.0 新功能", chat_id="1003", chat_name="群C"),
        _make_entry("n1", "2026-12-14", "优秀学院学生会评选大会参会通知", "周五下午举行", category="notice_ddl", is_notice=True, deadline_text="12月18日 14:00"),
        _make_entry("n2", "2026-12-16", "关于12月18日（本周五）2026年度优秀院会评选大会的时间与地点调整", "地点改至礼堂", category="notice_ddl", is_notice=True, deadline_text="12月18日 15:00"),
        _make_entry("f1", "2026-12-14", "瑞幸联名导致取餐需等三小时", "瑞幸联动太火", kind="fun", category="story", chat_id="100000006", chat_name="测试游戏群"),
        _make_entry("f2", "2026-12-14", "瑞幸？", "群友接梗瑞幸", kind="fun", category="banter", chat_id="100000006", chat_name="测试游戏群"),
    ]

    clusters = cluster_entries(entries, reference_day="2026-12-16")
    by_key = {s["entry_key"]: c for c in clusters for s in c["sources"]}

    # GPT-6.3 Astra capability/release merges, pricing stays separate
    assert by_key["g1"]["topic_id"] == by_key["g2"]["topic_id"]
    assert by_key["g3"]["topic_id"] != by_key["g1"]["topic_id"]
    assert by_key["g3"]["aspect"] == "pricing_quota"

    # DSH troubleshoot merges separately from DSH 2.0.0 release
    assert by_key["d1"]["topic_id"] == by_key["d2"]["topic_id"]
    assert by_key["d1"]["aspect"] == "troubleshoot"
    assert by_key["d3"]["topic_id"] != by_key["d1"]["topic_id"]
    assert by_key["d3"]["aspect"] == "release_feature"

    # Notice event merges across days with latest effective deadline
    assert by_key["n1"]["topic_id"] == by_key["n2"]["topic_id"]
    assert by_key["n1"]["deadline_text"] == "12月18日 15:00"
    assert len(by_key["n1"]["today_progress"]) >= 1

    # Fun same-group same-entity merges
    assert by_key["f1"]["topic_id"] == by_key["f2"]["topic_id"]

    # Verify exact TopicCluster keys
    expected_keys = {
        "topic_id", "title", "kind", "category", "category_label", "importance",
        "importance_label", "is_notice", "needs_reply", "deadline_text", "first_day",
        "last_day", "days", "groups", "group_count", "record_count", "image_count",
        "resource_count", "is_cluster", "aspect", "entities", "composite_summary",
        "today_progress", "viewpoints", "resources", "sources", "tracking",
        "can_split", "merge_candidates", "primary_entry_key", "primary_anchor",
        "primary_day", "match_layer",
    }
    assert expected_keys.issubset(set(by_key["g1"].keys()))


def test_cluster_overrides_split_and_merge() -> None:
    e1 = _make_entry("s1", "2026-12-14", "DSH Go 0.3.0 更新致插件大面积失效", "插件失效")
    e2 = _make_entry("s2", "2026-12-15", "DSH Go 更新后插件市场功能异常", "插件异常", chat_id="1002", chat_name="群B")
    e3 = _make_entry("s3", "2026-12-16", "DSH Go 2.0.0 更新公告", "发布 2.0.0", chat_id="1003", chat_name="群C")

    base = cluster_entries([e1, e2, e3])
    by_key = {s["entry_key"]: c["topic_id"] for c in base for s in c["sources"]}
    assert by_key["s1"] == by_key["s2"]
    assert by_key["s3"] != by_key["s1"]

    # Split s2 out, and merge s3 into s1's topic
    overrides = [
        {"action": "split", "from_topic_id": by_key["s1"], "entry_key": "s2"},
        {"action": "merge", "source_topic_id": by_key["s3"], "target_topic_id": by_key["s1"]},
    ]
    after = cluster_entries([e1, e2, e3], overrides=overrides)
    after_by_key = {s["entry_key"]: c["topic_id"] for c in after for s in c["sources"]}
    assert after_by_key["s2"] != after_by_key["s1"]
    assert after_by_key["s3"] == after_by_key["s1"]


def test_history_store_sync_search_resources_omnibus_tracking(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    digests_dir = tmp_path / "digests"
    digests_dir.mkdir(parents=True)

    # Copy two real digests into temp digests_dir for isolated parsing test
    for name in ("2026-12-14.html", "2026-12-16.html"):
        shutil.copy2(PROJECT_ROOT / "digests" / name, digests_dir / name)

    store = HistoryStore(state_dir)
    res1 = store.sync_digests_dir(digests_dir)
    assert res1 == {"scanned": 2, "indexed": 2, "skipped": 0}

    # Idempotent second sync skips unchanged files
    res2 = store.sync_digests_dir(digests_dir)
    assert res2 == {"scanned": 2, "indexed": 0, "skipped": 2}
    assert store.list_days() == ["2026-12-14", "2026-12-16"]

    ed16 = store.get_edition("2026-12-16")
    assert ed16 is not None
    assert ed16["useful_count"] == 23
    assert ed16["fun_count"] == 8

    # Lossless .chat-room HTML preserved
    entries16 = store.get_entries(days=["2026-12-16"])
    assert any('<div class="chat-room">' in e["quote_html"] for e in entries16)

    # Resources query: filename-only records must have has_local_file=False
    r_files = store.query_resources(resource_type="file")
    for fitem in r_files["items"]:
        assert fitem["has_local_file"] is False
    assert r_files["counts"]["all"] > 0

    # Clustered range merges cross-day topics (e.g. 优秀院会评选大会, 如果你的老婆长这样)
    rng = store.get_clustered_range("2026-12-14", "2026-12-16")
    assert rng["stats"]["dedup_saved"] > 0

    # Tracking lifecycle
    first_tid = rng["useful"][0]["topic_id"]
    first_title = rng["useful"][0]["title"]
    tr = store.set_topic_tracking(first_tid, "follow", title=first_title, last_seen_day="2026-12-14")
    assert tr["status"] == "tracking"
    topics_res = store.list_topics(filter_mode="tracking", current_day="2026-12-16")
    assert any(t["topic_id"] == first_tid for t in topics_res["items"])
    store.set_topic_tracking(first_tid, "end")
    assert store.list_topics(filter_mode="ended")["counts"]["ended"] == 1
    store.set_topic_tracking(first_tid, "unfollow")
    assert store.get_tracking_map() == {}

    # Search
    sr = store.search(q="DSH", scope="all", current_day="2026-12-16")
    assert sr["summary"]["topic_count"] >= 1
    assert sr["summary"]["record_count"] >= 1

    # Omnibus detects missing 2026-12-15 between 12-14 and 12-16
    omni = store.build_omnibus(preset="3d", current_day="2026-12-16", read_days=["2026-12-14"])
    assert omni["missing_days"] == ["2026-12-15"]
    assert omni["stats"]["day_count"] == 2


def test_history_store_index_digest_model(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "state")
    now = datetime(2026, 12, 17, 10, 0, tzinfo=SHANGHAI_TZ)
    digest = DailyDigest(
        digest_date="2026-12-17",
        generated_at=now,
        window_start=now,
        window_end=now,
        useful_entries=[
            UsefulEntry(
                entry_id="u1",
                title="期末复习资料整理",
                summary="群友上传了复习提纲 PDF",
                category=UsefulCategory.COURSE_RESOURCE,
                importance=UsefulImportance.IMPORTANT,
                chat_id="9001",
                chat_name="课程群",
                files=[FileRef(file_name="review.pdf", file_size=2048, ext="pdf")],
                links=[LinkRef(url="https://example.edu/notes", title="课程主页")],
                quote_turns=[QuoteTurn(sender="班长", text="复习提纲已传群文件", timestamp="09:30")],
                source_message_ids=["m1"],
            )
        ],
        fun_entries=[
            FunEntry(
                entry_id="f1",
                title="早八人现状",
                summary="群友集体起不来",
                category=FunCategory.BANTER,
                chat_id="9002",
                chat_name="水群",
            )
        ],
        shared_chats=[
            ForwardedChat(
                chat_id="9001",
                chat_name="课程群",
                shared_by="学委",
                timestamp="09:40",
                lines=[ForwardLine(sender="助教", text="周五答疑")],
            )
        ],
        quiet_groups=[
            QuietGroupSummary(
                chat_id="9001",
                chat_name="课程群",
                profile=GroupProfile.STUDY_NOTICE,
                raw_count=10,
                useful_count=1,
                status_label="digested",
            )
        ],
        media_map={
            "img1": ResolvedMedia(
                media_id="img1",
                status=MediaStatus.RESOLVED,
                asset_rel_path="assets/2026-12-17/abc.webp",
            )
        },
    )
    store.index_digest(digest)
    assert store.list_days() == ["2026-12-17"]
    res = store.query_resources()
    assert res["counts"]["file"] == 1
    assert res["counts"]["link"] == 1
    assert res["counts"]["forward"] == 1


def test_refresh_html_shell_preserves_parity_and_no_bom(tmp_path: Path) -> None:
    target = tmp_path / "2026-12-16.html"
    shutil.copy2(PROJECT_ROOT / "digests" / "2026-12-16.html", target)

    result = refresh_html_shell(
        target,
        TEMPLATES_DIR,
        ["2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16"],
    )
    assert result["card_count"] == 31
    assert result["img_count"] == 19
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    refreshed = raw.decode("utf-8")
    for marker in (
        'id="search-scope-bar"',
        'id="omnibus-home"',
        'data-v4-split="useful"',
        'data-v4-split="fun"',
        'data-scope-strip="useful"',
        'data-scope-strip="fun"',
        'id="zone-search"',
        'id="topic-merge-dialog"',
        'id="i-dots"',
        'id="i-layers"',
    ):
        assert marker in refreshed, f"Missing v4 mount: {marker}"
