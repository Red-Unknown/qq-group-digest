# -*- coding: utf-8 -*-
"""Tests for v4 reader backend APIs, batch mark-read, render hints, and CLI history integration."""

from __future__ import annotations

import json
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from qq_digest.cli import CliDeps, main as cli_main
from qq_digest.feedback import FeedbackStore
from qq_digest.history import HistoryStore
from qq_digest.models import (
    DailyDigest,
    FileRef,
    ForwardedChat,
    ForwardLine,
    FunCategory,
    FunEntry,
    LinkRef,
    MediaKind,
    MediaStatus,
    QuoteTurn,
    ResolvedMedia,
    SHANGHAI_TZ,
    TopHighlight,
    UsefulCategory,
    UsefulEntry,
    UsefulImportance,
)
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths, atomic_write_text
from qq_digest.reader import ReaderServer
from qq_digest.render import render_html_digest
from qq_digest.render._view import build_render_context

NOW = datetime(2026, 12, 16, 21, 0, tzinfo=SHANGHAI_TZ)


@contextmanager
def _serving(paths: DigestPaths):
    with ReaderServer(paths) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def _seed_v4_issues(tmp_path: Path) -> DigestPaths:
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)
    paths.ensure_runtime_dirs()

    for offset, day_str in enumerate(["2026-12-14", "2026-12-15", "2026-12-16"]):
        when = datetime.fromisoformat(f"{day_str}T21:00:00+08:00")
        assets_dir = paths.assets_dir_for(day_str)
        assets_dir.mkdir(parents=True, exist_ok=True)
        img_path = assets_dir / f"img_{day_str}.png"
        Image.new("RGB", (24, 24), (40 + offset * 30, 120, 180)).save(img_path, format="PNG")
        media_id = f"m-{day_str}"
        media_map = {
            media_id: ResolvedMedia(
                media_id=media_id,
                kind=MediaKind.IMAGE,
                status=MediaStatus.RESOLVED,
                asset_rel_path=f"assets/{day_str}/img_{day_str}.png",
                asset_abs_path=str(img_path),
                detected_format="png",
                width=24,
                height=24,
            )
        }
        u1 = UsefulEntry(
            entry_id=f"u-{day_str}-1",
            title="GPT-6.3 Astra 实测表现" if offset < 2 else "GPT-6.3 Astra 实测补充",
            summary=f"{day_str} GPT-6.3 Astra 数学与编码实测记录。",
            category=UsefulCategory.TECH_TOOL,
            importance=UsefulImportance.IMPORTANT,
            chat_id="101",
            chat_name="技术交流群",
            timestamp_range="14:00 - 14:20",
            links=[LinkRef(url="https://example.com/gpt-astra", title="Astra Benchmark")],
            files=[FileRef(file_name="astra_notes.pdf", file_size=2048, ext="pdf")] if offset == 2 else [],
            media_ids=[media_id],
            quote_turns=[QuoteTurn(sender="Alice", text="GPT-6.3 Astra 实测推理很稳", media_ids=[media_id])],
            source_message_ids=[f"msg-{day_str}-1"],
        )
        u2 = UsefulEntry(
            entry_id=f"u-{day_str}-2",
            title=f"编译原理实验通知 {day_str}",
            summary="请按时提交实验报告。",
            category=UsefulCategory.NOTICE_DDL,
            importance=UsefulImportance.URGENT,
            chat_id="102",
            chat_name="编译原理课程群",
            timestamp_range="15:00 - 15:10",
            deadline_text="本周五 23:59",
            is_notice=True,
            needs_reply=True,
            quote_turns=[QuoteTurn(sender="助教", text="请本周五 23:59 前提交实验报告")],
            source_message_ids=[f"msg-{day_str}-2"],
        )
        f1 = FunEntry(
            entry_id=f"f-{day_str}-1",
            title=f"群友日常接梗 {day_str}",
            summary="群友把实验截图标成表情包。",
            category=FunCategory.BANTER,
            chat_id="202",
            chat_name="日常水群",
            timestamp_range="19:00",
            topic="日常接梗",
            punchline="这也行",
            quote_turns=[QuoteTurn(sender="Bob", text="这也行")],
            source_message_ids=[f"fmsg-{day_str}-1"],
        )
        shares = [
            ForwardedChat(
                chat_id="101",
                chat_name="技术交流群",
                shared_by="Alice",
                timestamp="20:00",
                title="聊天记录分享",
                lines=[ForwardLine(sender="Alice", text="转发一条实测记录")],
                source_message_id=f"fwd-{day_str}-1",
            )
        ]
        digest = DailyDigest(
            digest_date=day_str,
            generated_at=when,
            window_start=when - timedelta(hours=24),
            window_end=when,
            mode="ai_full",
            highlights=TopHighlight(
                urgent_notices=[u2.title],
                top_useful_entry_id=u1.entry_id,
                top_fun_entry_id=f1.entry_id,
            ),
            useful_entries=[u1, u2],
            fun_entries=[f1],
            shared_chats=shares,
            media_map=media_map,
        )
        render_html_digest(digest, paths, write_latest=(day_str == "2026-12-16"))
    return paths


def test_paths_history_db_file_and_batch_mark_read(tmp_path: Path) -> None:
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    assert paths.history_db_file == paths.state_dir / "history.sqlite3"

    store = FeedbackStore(paths.state_dir)
    store.mark_read("2026-12-14")
    result = store.mark_read_batch(["2026-12-16", "2026-12-14", "2026-12-15", "2026-12-15"])
    assert result == ["2026-12-14", "2026-12-15", "2026-12-16"]
    assert store.read_days() == ["2026-12-14", "2026-12-15", "2026-12-16"]

    with pytest.raises(ValueError):
        store.mark_read_batch([123])  # type: ignore[list-item]


def test_render_view_computes_cluster_and_resource_hints(tmp_path: Path) -> None:
    paths = _seed_v4_issues(tmp_path)
    when = NOW
    digest = DailyDigest(
        digest_date="2026-12-16",
        generated_at=when,
        window_start=when - timedelta(hours=24),
        window_end=when,
        useful_entries=[
            UsefulEntry(
                entry_id="u1",
                title="GPT-6.3 Astra 实测表现",
                summary="实测表现稳定。",
                category=UsefulCategory.TECH_TOOL,
                chat_id="101",
                chat_name="技术群",
                links=[LinkRef(url="https://example.com/a", title="A")],
                files=[FileRef(file_name="doc.pdf", file_size=1024, ext="pdf")],
                source_message_ids=["m1"],
            ),
            UsefulEntry(
                entry_id="u2",
                title="GPT-6.3 Astra 实测对比",
                summary="实测对比记录。",
                category=UsefulCategory.TECH_TOOL,
                chat_id="102",
                chat_name="另一群",
                links=[LinkRef(url="https://example.com/a", title="A")],
                source_message_ids=["m2"],
            ),
        ],
        fun_entries=[
            FunEntry(
                entry_id="f1",
                title="每日一乐",
                summary="笑死",
                chat_id="202",
                chat_name="水群",
                source_message_ids=["fm1"],
            )
        ],
    )
    ctx = build_render_context(digest, paths, paths.digest_html_for("2026-12-16"))
    assert "useful_cards" in ctx and "fun_cards" in ctx
    assert "cluster_hints" in ctx and "resource_hints" in ctx
    assert ctx["cluster_hints"]["stats"]["raw_useful"] == 2
    assert ctx["cluster_hints"]["stats"]["clustered_useful"] == 1
    assert ctx["cluster_hints"]["stats"]["dedup_saved"] == 1
    assert ctx["resource_hints"]["file_count"] == 1
    assert ctx["resource_hints"]["link_count"] == 2


def test_v4_reader_get_and_post_routes_and_security(tmp_path: Path) -> None:
    paths = _seed_v4_issues(tmp_path)
    with _serving(paths) as server, httpx.Client(trust_env=False) as client:
        base = server.origin + server.prefix
        headers = {"Origin": server.origin}

        # Clusters GET + CSP check
        r_clusters = client.get(base + "clusters", params={"day": "2026-12-16"})
        assert r_clusters.status_code == 200
        assert "default-src 'none'" in r_clusters.headers.get("Content-Security-Policy", "")
        cdata = r_clusters.json()
        assert cdata["day"] == "2026-12-16"
        assert cdata["stats"]["raw_useful"] == 2
        assert len(cdata["useful"]) >= 1
        first_tid = cdata["useful"][0]["topic_id"]
        first_title = cdata["useful"][0]["title"]

        # Search GET
        r_search = client.get(base + "search", params={"q": "Astra", "scope": "3d", "day": "2026-12-16"})
        assert r_search.status_code == 200
        sdata = r_search.json()
        assert sdata["summary"]["topic_count"] >= 1
        assert sdata["summary"]["record_count"] >= 2
        assert isinstance(sdata["topics"], list) and isinstance(sdata["timeline"], list)

        # Omnibus GET
        r_omni = client.get(base + "omnibus", params={"preset": "3d", "day": "2026-12-16"})
        assert r_omni.status_code == 200
        odata = r_omni.json()
        assert odata["days"] == ["2026-12-14", "2026-12-15", "2026-12-16"]
        assert odata["stats"]["day_count"] == 3
        assert len(odata["useful"]) < 6  # cross-day GPT-6.3 Astra records merged

        # Resources GET
        r_res = client.get(base + "resources", params={"type": "all", "sort": "count"})
        assert r_res.status_code == 200
        resdata = r_res.json()
        assert resdata["counts"]["file"] >= 1
        assert resdata["counts"]["link"] >= 1
        assert resdata["counts"]["image"] >= 1
        assert resdata["counts"]["forward"] >= 1
        file_items = [it for it in resdata["items"] if it["type"] == "file"]
        assert file_items and file_items[0]["has_local_file"] is False

        # Topics follow / list / end / unfollow (using multi-day topic_id from omnibus)
        follow_tid = odata["useful"][0]["topic_id"]
        follow_title = odata["useful"][0]["title"]
        assert client.post(base + "topics/follow", json={"topic_id": follow_tid, "action": "follow"}).status_code == 403
        assert (
            client.post(base + "topics/follow", headers=headers, content="{}").status_code
            == 415
        )
        r_follow = client.post(
            base + "topics/follow",
            headers=headers,
            json={"topic_id": follow_tid, "action": "follow", "title": follow_title},
        )
        assert r_follow.status_code == 200
        assert r_follow.json()["ok"] is True
        assert r_follow.json()["tracking"]["status"] == "tracking"

        r_topics = client.get(base + "topics", params={"filter": "tracking", "day": "2026-12-16"})
        assert r_topics.status_code == 200
        assert any(t["topic_id"] == follow_tid for t in r_topics.json()["topics"])

        r_end = client.post(
            base + "topics/follow",
            headers=headers,
            json={"topic_id": follow_tid, "action": "end"},
        )
        assert r_end.status_code == 200
        assert r_end.json()["tracking"]["status"] == "ended"

        # Topics override (split + reset)
        entry_key = cdata["useful"][0]["sources"][0]["entry_key"]
        r_split = client.post(
            base + "topics/override",
            headers=headers,
            json={"action": "split", "topic_id": first_tid, "entry_key": entry_key},
        )
        assert r_split.status_code == 200
        assert r_split.json()["ok"] is True
        r_reset = client.post(
            base + "topics/override",
            headers=headers,
            json={"action": "reset", "topic_id": first_tid},
        )
        assert r_reset.status_code == 200

        # Batch mark read + validation
        assert (
            client.post(
                base + "read/batch",
                headers=headers,
                json={"days": ["2026-12-14", "2099-01-01"]},
            ).status_code
            == 400
        )
        r_batch = client.post(
            base + "read/batch",
            headers=headers,
            json={"days": ["2026-12-14", "2026-12-15"]},
        )
        assert r_batch.status_code == 200
        assert r_batch.json() == {"ok": True, "read": ["2026-12-14", "2026-12-15"]}
        assert server.store.read_days() == ["2026-12-14", "2026-12-15"]

        # Invalid query/Host validation
        assert client.get(base + "search", params={"scope": "bad"}).status_code == 400
        assert client.get(base + "clusters", params={"day": "bad-date"}).status_code == 400
        assert client.get(base + "clusters", headers={"Host": "evil.example"}).status_code == 404


def test_cli_index_history_and_tracked_topic_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _seed_v4_issues(tmp_path)
    (paths.project_root / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml", paths.settings_file)
    groups_yaml = (
        "schema_version: 1\n"
        'unlisted_policy: "skip"\n'
        "groups:\n"
        '  - chat_id: "101"\n'
        '    name: "技术交流群"\n'
        '    profile: "tech_curated"\n'
        "    enabled: true\n"
    )
    atomic_write_text(paths.groups_file, groups_yaml)
    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(paths.project_root))
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(paths.data_root))

    # 1. index-history --refresh-html indexes all 3 days and refreshes shells cleanly
    rc = cli_main(["index-history", "--refresh-html"])
    assert rc == 0
    assert paths.history_db_file.is_file()
    hstore = HistoryStore(paths.state_dir)
    assert hstore.list_days() == ["2026-12-14", "2026-12-15", "2026-12-16"]
    hstore.set_topic_tracking("t-astra", "follow", title="GPT-6.3 Astra 实测")

    # 2. preview never writes to history.sqlite3
    temp_history = tmp_path / "preview_check"
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(temp_history))

    class _FakeQqdata:
        def ensure_ready(self, **_: Any) -> Any:
            return SimpleNamespace(uin="10001", nickname="Tester")

    class _FakeQce:
        def __enter__(self) -> "_FakeQce":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def wait_for_ready(self, **_: Any) -> None:
            return None

        def fetch_messages(self, chat_id: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
            ts = int(NOW.timestamp()) - 300
            return [
                {
                    "msgId": "m-1",
                    "msgSeq": 1,
                    "msgTime": str(ts),
                    "senderUid": "u_alice",
                    "senderUin": "20002",
                    "sendMemberName": "Alice",
                    "elements": [{"textElement": {"content": "GPT-6.3 Astra 今日发布了新补丁，支持更长上下文。"}}],
                    "records": [],
                },
                {
                    "msgId": "m-2",
                    "msgSeq": 2,
                    "msgTime": str(ts + 30),
                    "senderUid": "u_bob",
                    "senderUin": "20003",
                    "sendMemberName": "Bob",
                    "elements": [{"textElement": {"content": "实测新版本推理速度提升明显，链接 https://example.com/astra-patch"}}],
                    "records": [],
                },
                {
                    "msgId": "m-3",
                    "msgSeq": 3,
                    "msgTime": str(ts + 60),
                    "senderUid": "u_alice",
                    "senderUin": "20002",
                    "sendMemberName": "Alice",
                    "elements": [{"textElement": {"content": "注意旧版配置文件需要更新一下参数。"}}],
                    "records": [],
                },
            ]

        def get_group_essence(self, *_: Any) -> list[dict[str, Any]]:
            return []

    prompts: list[tuple[str, str]] = []

    class _FakeAi:
        def has_text_provider(self) -> bool:
            return True

        def has_vlm_provider(self) -> bool:
            return False

        def complete_text_json(self, system: str, prompt: str) -> Any:
            prompts.append((system, prompt))
            return SimpleNamespace(provider_used="fixture", data={"useful": [], "fun": []})

    deps = CliDeps(
        qqdata_factory=lambda: _FakeQqdata(),
        qce_factory=lambda _s: _FakeQce(),
        ai_factory=lambda _s: _FakeAi(),
        toast_sender=lambda *a, **kw: SimpleNamespace(sent=False),
        error_toast_sender=lambda *a, **kw: SimpleNamespace(sent=False),
        now_fn=lambda: NOW,
    )
    assert cli_main(["preview", "--no-ai"], deps=deps) == 0
    assert not (temp_history / "state" / "history.sqlite3").exists()

    # 3. Formal run with existing history.sqlite3 injects tracked-topic guidance and indexes digest
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(paths.data_root))
    assert cli_main(["run", "--hours", "24", "--force", "--no-notify"], deps=deps) == 0
    assert prompts and "当前追踪话题" in prompts[0][0]
    assert "GPT-6.3 Astra 实测" in prompts[0][0]


def test_v4_cluster_keyboard_shortcuts_jk_qwes(tmp_path: Path) -> None:
    sync_pw = pytest.importorskip("playwright.sync_api")
    paths = _seed_v4_issues(tmp_path)
    HistoryStore(paths.state_dir).sync_digests_dir(paths.digests_dir)

    console_errors: list[str] = []
    page_errors: list[str] = []
    with _serving(paths) as server, sync_pw.sync_playwright() as p:
        base = server.origin + server.prefix
        with httpx.Client(trust_env=False) as client:
            cdata = client.get(base + "clusters", params={"day": "2026-12-16"}).json()
            first_topic = cdata["useful"][0]
            client.post(
                base + "topics/follow",
                headers={"Origin": server.origin},
                json={"topic_id": first_topic["topic_id"], "action": "follow", "title": first_topic["title"]},
            ).raise_for_status()

        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"Headless Chromium unavailable: {exc}")

        page = browser.new_page(viewport={"width": 1360, "height": 900}, reduced_motion="reduce")
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(server.origin + server.prefix + "2026-12-16.html", wait_until="load")
        if page.locator("#court-curtain").is_visible():
            page.keyboard.press("Escape")
            page.locator("#court-curtain").wait_for(state="hidden")

        # Wait for v4 cluster view to hydrate and switch to 正事 via ] twice
        page.wait_for_function(
            "() => document.querySelectorAll('#zone-useful .v4-master-item').length >= 2"
        )
        page.keyboard.press("]")
        page.keyboard.press("]")
        assert page.locator("#zone-useful .v4-cluster-pane").is_visible()

        first_title = page.locator("#zone-useful .v4-cluster-card h3").inner_text()
        page.keyboard.press("j")
        second_title = page.locator("#zone-useful .v4-cluster-card h3").inner_text()
        assert second_title != first_title

        page.keyboard.press("k")
        assert page.locator("#zone-useful .v4-cluster-card h3").inner_text() == first_title

        # q (like), w (dislike), s (save), e (comment + Escape blur)
        page.keyboard.press("q")
        page.wait_for_function(
            "() => document.querySelector('#zone-useful .v4-cluster-card [data-act=\"like\"]')?.getAttribute('aria-pressed') === 'true'"
        )
        page.keyboard.press("w")
        page.wait_for_function(
            "() => document.querySelector('#zone-useful .v4-cluster-card [data-act=\"dislike\"]')?.getAttribute('aria-pressed') === 'true'"
        )
        page.keyboard.press("s")
        page.wait_for_function(
            "() => document.querySelector('#zone-useful .v4-cluster-card [data-act=\"save\"]')?.getAttribute('aria-pressed') === 'true'"
        )
        page.keyboard.press("e")
        assert page.locator("#zone-useful .v4-cluster-card .comments").is_visible()
        assert page.evaluate(
            "() => document.activeElement === document.querySelector('#zone-useful .v4-cluster-card textarea')"
        ) is True
        page.keyboard.press("Escape")
        assert page.evaluate(
            "() => document.activeElement !== document.querySelector('#zone-useful .v4-cluster-card textarea')"
        ) is True

        browser.close()

    assert console_errors == []
    assert page_errors == []
