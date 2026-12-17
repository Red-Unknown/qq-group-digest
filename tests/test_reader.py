"""Exercise feedback across issues, including actual loopback writes from an offline desktop browser."""

from __future__ import annotations

import json
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from qq_digest.ai import synthesize_digest_detailed
from qq_digest.config import load_settings
from qq_digest.feedback import Comment, Feedback, FeedbackConflict, FeedbackStore, ReadingPreferences
from qq_digest.models import (
    DailyDigest, ForwardedChat, ForwardLine, FunEntry, GroupConfig, GroupProfile, NormalizedMessage, QuoteTurn, SHANGHAI_TZ,
    TopHighlight, UsefulEntry,
)
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths, issue_dates
from qq_digest.pipeline import prefilter_messages, segment_threads
from qq_digest.reader import ReaderServer
from qq_digest.render import render_html_digest

NOW = datetime(2026, 12, 31, 21, tzinfo=SHANGHAI_TZ)
GROUP = GroupConfig(chat_id="101", name="技术群", profile=GroupProfile.TECH_CURATED)


def previous(**changes) -> Feedback:
    defaults = dict(key="a" * 24, day="2026-12-31", anchor="useful-old", name=GROUP.name,
                    kind="useful", group=GROUP.chat_id, category="tech_tool", title="编译调试工具")
    return Feedback(**{**defaults, **changes})


def next_issue(history, *, cap=40, prompts=None):
    """Same candidates on a later date, independent of old entry IDs and timestamps."""
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    settings.ai.max_threads_per_group = cap
    titles = ["离线绘画工具", "编译调试实践", "教室临时变更"]
    messages = [NormalizedMessage(
        message_id=f"new-{i}", chat_id=GROUP.chat_id, chat_name=GROUP.name, profile=GROUP.profile,
        timestamp=NOW + timedelta(hours=6 + i), text=title, is_at_all=i == 2, is_essence=i == 2,
    ) for i, title in enumerate(titles)]
    pf = prefilter_messages(messages, GROUP)
    threads = segment_threads(messages, GROUP, settings.pipeline)

    def complete(system, prompt):
        if prompts is not None:
            prompts.append((system, prompt))
        return SimpleNamespace(provider_used="fixture", data={
            "useful": [dict(chat_id=GROUP.chat_id, thread_id=t.thread_id, source_lines=[1],
                            importance="urgent" if title == "教室临时变更" else "reference",
                            title=title, category="tech_tool", summary=title)
                       for t, title in zip(threads, titles) if "thread_id=" + t.thread_id in prompt],
            "fun": [],
        })

    return synthesize_digest_detailed(
        digest_date="2027-01-01", window_start=NOW, window_end=NOW + timedelta(days=1),
        groups=[GROUP], prefilter_results={"101": pf}, threads_by_group={"101": threads},
        media_map={}, vlm_annotations={}, settings=settings, preferences=ReadingPreferences(history),
        ai_client=SimpleNamespace(has_text_provider=lambda: True, complete_text_json=complete),
    ).digest


def test_feedback_changes_next_issue_selection_order_and_writing_without_leaking_notes(tmp_path):
    store = FeedbackStore(tmp_path)
    assert store.read() == [] and not store.path.exists()
    baseline = next_issue(store.read(), cap=2)
    assert [e.title for e in baseline.useful_entries] == ["教室临时变更", "离线绘画工具"]
    private = "这个很有用，太长了，请给出处。私人标识 88731"
    item = store.save(previous(vote=1, saved=True, comments=[Comment(text=private, at=NOW)]))
    prompts = []
    result = next_issue(store.read(), cap=2, prompts=prompts)
    assert [e.title for e in result.useful_entries] == ["教室临时变更", "编译调试实践"]
    assert "只写一句话" in prompts[0][0] and "直接来源" in prompts[0][0]
    assert "88731" not in str(prompts) and "编译调试工具" not in str(prompts)
    assert result.highlights.top_useful_entry_id == result.useful_entries[1].entry_id
    assert next_issue(store.read()).useful_entries[1].title == "编译调试实践"
    assert next_issue([previous(saved=True)]).useful_entries[1].title == "编译调试实践"
    assert next_issue([previous(comments=[Comment(text="想看更多，喜欢这类", at=NOW)])]).useful_entries[1].title == "编译调试实践"
    assert next_issue([previous(vote=-1, title="离线绘画")]).useful_entries[1].title == "编译调试实践"
    avoid = previous(title="离线绘画", comments=[Comment(text="不喜欢，少推这类", at=NOW)])
    assert next_issue([avoid]).useful_entries[1].title == "编译调试实践"
    avoid = previous(title="离线绘画", comments=[Comment(text="不太感兴趣", at=NOW)])
    assert next_issue([avoid]).useful_entries[1].title == "编译调试实践"
    assert next_issue([previous(vote=-1, title="教室临时变更")], cap=1).useful_entries[0].title == "教室临时变更"
    store.save(item.model_copy(update={"vote": 0, "saved": False, "comments": []}))
    assert store.read() == []
    assert next_issue(store.read()).useful_entries[1].title == "离线绘画工具"


def test_concurrent_updates_are_not_silently_lost(tmp_path):
    store = FeedbackStore(tmp_path)
    store.save(previous(vote=1))
    with pytest.raises(FeedbackConflict):
        store.save(previous(vote=-1))
    assert store.read()[0].vote == 1
    original = store.read()[0]
    store.save(original.model_copy(update={"vote": 0}))
    store.save(previous(saved=True))
    with pytest.raises(FeedbackConflict):
        store.save(original.model_copy(update={"vote": -1}))
    assert store.read()[0].saved and not store.read()[0].vote
    store.mark_read("2026-12-31")
    store.mark_read("2026-12-31")
    assert store.read_days() == ["2026-12-31"]


def make_issues(tmp_path):
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)
    for n in range(2):
        when = NOW + timedelta(days=n)
        entries = [UsefulEntry(
            entry_id=f"u{n}-{i}", title=f"第 {n + 1} 天的编译调试 {i}", summary="检查构建参数",
            chat_id="101" if i < 4 else "202", chat_name="技术群" if i < 4 else "生活群",
            category="notice_ddl" if i < 4 else "life_info",
            importance="urgent" if i < 4 else "reference",
            quote_turns=[QuoteTurn(sender="甲", text=f"原话专用词{i}")],
            source_message_ids=[f"msg{n}-{i}"],
        ) for i in range(5)]
        digest = DailyDigest(
            digest_date=when.date().isoformat(), generated_at=when,
            window_start=when - timedelta(days=1), window_end=when, mode="ai_full",
            highlights=TopHighlight(urgent_notices=[e.title for e in entries[:4]],
                                    top_useful_entry_id=entries[-1].entry_id),
            useful_entries=entries,
        )
        render_html_digest(digest, paths)
    return paths


@contextmanager
def serving(paths):
    with ReaderServer(paths) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def test_loopback_reader_only_exposes_reports_and_requires_its_own_origin(tmp_path):
    paths = make_issues(tmp_path)
    (paths.digests_dir / "2026-02-30.html").write_text("invalid", encoding="utf-8")
    assert issue_dates(paths.digests_dir) == ["2026-12-31", "2027-01-01"]
    with serving(paths) as server, httpx.Client(trust_env=False) as client:
        base = server.origin + server.prefix
        assert client.get(base + "calendar").json()["read"] == []
        assert client.get(base + "latest.html").status_code == 200
        assert not server.store.read_days()  # fetching/preloading is not a read
        assert client.get(server.origin + "/latest.html").status_code == 404
        assert client.get(base + "latest.md").status_code == 404
        assert client.get(base + "feedback", headers={"Host": "not-the-reader"}).status_code == 404
        assert client.post(base + "read", json="2026-12-31").status_code == 403
        headers = {"Origin": server.origin}
        assert client.post(base + "read", headers=headers, json="2025-01-01").status_code == 400
        assert client.post(base + "feedback", headers=headers, json={"note": "private"}).status_code == 400
        assert client.post(base + "feedback", headers=headers, content="{}").status_code == 415
        for name, value in [("motion", "fast"), ("theme", 'dark" onclick="alert(1)'), ("other", "dark")]:
            assert client.post(base + "appearance", headers=headers, json={"name": name, "value": value}).status_code == 400
        assert server.store.appearance() == {}
        assert not server.store.read()


def test_desktop_calendar_filter_motion_and_review_round_trip(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    errors, external = [], []
    with serving(paths) as server, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1300, "height": 840})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith(server.origin) else None)
        page.goto(server.link(paths.latest_html))
        page.wait_for_selector("#storage-mode.ready")
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")
        pw.expect(page.locator("#unread-count")).to_have_text("1")
        assert server.store.read_days() == ["2027-01-01"]
        page.click("#calendar-button")
        assert page.locator("#next-unread").get_attribute("href") == "2026-12-31.html"
        page.click("#prev-month")
        unseen = page.locator('[data-date="2026-12-31"]')
        assert "unread" in unseen.get_attribute("class")
        assert unseen.evaluate("e => getComputedStyle(e,'::after').backgroundColor") == "rgb(41, 121, 255)"
        assert not page.locator('[data-date="2026-12-30"]').count()
        unseen.click()
        page.wait_for_selector('body[data-day="2026-12-31"]')
        page.wait_for_selector("#storage-mode.ready")
        pw.expect(page.locator("#unread-count")).to_have_text("0")
        assert server.store.read_days() == ["2026-12-31", "2027-01-01"]
        page.click("#calendar-button")
        assert page.is_visible("#all-read") and not page.is_visible("#next-unread")
        page.keyboard.press("Escape")
        assert page.evaluate("document.activeElement.id") == "calendar-button"

        # Open Settings -> Activity tab to toggle motion off
        page.click("#settings-toggle")
        page.click('[data-settings-tab="activity"]')
        page.click("#motion-toggle")
        assert page.get_attribute("html", "data-motion") == "off"
        page.click("#settings-close")

        # Click inbox title to jump to card in Master-Detail right pane
        page.click('[data-view-tab="inbox"]')
        page.locator('#inbox-list .inbox-item[data-jump-target="useful-u0-3"] .inbox-title').click()
        assert page.evaluate("document.activeElement.id") == "useful-u0-3"
        assert page.locator("#useful-u0-3").bounding_box()["y"] >= 66
        page.keyboard.press("/")
        page.keyboard.insert_text("原话专用词4")
        assert page.locator(".master-item:visible").count() == 1
        assert page.locator(".card:visible").count() == 1
        assert page.evaluate("CSS.highlights.get('matches').size") >= 1
        assert page.locator(".card:visible .quote-drawer").evaluate("el => el.open")
        page.select_option("#group-filter", "101")
        assert page.is_visible("#no-matches")
        page.click("#no-matches button")
        page.click('[data-useful-cat="life_info"]')
        assert page.locator(".master-item:visible").count() == 1
        assert page.locator(".card:visible").count() == 1
        page.click('[data-view-tab="all"]')
        page.locator(".feature-card a").first.click()
        assert page.locator(".master-item:visible").count() == 5
        card = page.locator("#useful-u0-4")
        assert card.is_visible()
        card.locator('[data-act="like"]').click()
        card.locator('[data-act="like"][aria-pressed="true"]').wait_for()
        card.locator('[data-act="dislike"]').click()
        card.locator('[data-act="dislike"][aria-pressed="true"]').wait_for()
        assert card.locator('[data-act="like"]').get_attribute("aria-pressed") == "false"
        card.locator('[data-act="save"]').click()
        card.locator('[data-act="save"][aria-pressed="true"]').wait_for()
        card.locator('[data-act="comment"]').click()
        note = "请多讲步骤 <img src=x> 私人评论"
        card.locator("textarea").fill(note)
        card.locator("textarea").press("Control+Enter")
        assert card.locator(".comment p").inner_text() == note
        assert not card.locator(".comments img").count()
        assert note not in paths.digest_html_for("2026-12-31").read_text(encoding="utf-8")

        page.click("#calendar-button")
        page.click("#latest-day")
        page.wait_for_selector('body[data-day="2027-01-01"]')
        page.wait_for_selector("#storage-mode.ready")
        assert page.get_attribute("html", "data-motion") == "off"
        # Clean Saved view contains saved item ONLY (no comment text / preference rules mixed in)
        page.click('[data-view-tab="saved"]')
        assert page.locator("#saved-list .saved-card").count() == 1
        assert note not in page.locator("#zone-saved").inner_text()

        # Check learned preference summary in Settings -> Curation and comment in Settings -> Activity
        page.click("#settings-toggle")
        page.click('[data-settings-tab="curation"]')
        pw.expect(page.locator("#preference-summary")).to_contain_text("补充步骤与背景")
        page.click('[data-settings-tab="activity"]')
        assert page.locator("#activity-history .comment p").inner_text() == note
        page.click("#activity-history .history-link")
        page.wait_for_selector('body[data-day="2026-12-31"]')
        page.wait_for_selector("#storage-mode.ready")
        assert page.url.endswith("#useful-u0-4")
        card.locator('[data-act="comment"]').click()
        card.locator(".comment button").click()
        card.locator(".comment").wait_for(state="detached")
        assert not server.store.read()[0].comments
        assert not external and not errors
        browser.close()


def test_offline_feedback_import_survives_headline_and_anchor_changes(tmp_path):
    """Imported comments stay attached to the evidence, never a reused position in the list."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    old = paths.digest_html_for("2026-12-31")
    with serving(paths) as server, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1350, "height": 900})
        page.set_default_timeout(6000)
        page.goto(old.as_uri())
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")
        assert page.locator("#storage-mode").inner_text() == "仅存本页"
        page.click('[data-view-tab="useful"]')
        page.click('.master-item[data-target="useful-u0-4"]')
        card = page.locator("#useful-u0-4")
        card.locator('[data-act="save"]').click()
        card.locator('[data-act="comment"]').click()
        card.locator("textarea").fill("希望多讲步骤。")
        card.locator("textarea").press("Control+Enter")
        page.click("#settings-toggle")
        page.click('[data-settings-tab="activity"]')
        with page.expect_download() as download:
            page.click("#export-feedback")
        export = tmp_path / "offline.json"
        download.value.save_as(export)
        assert len(json.loads(export.read_text(encoding="utf-8"))) == 1
        assert not server.store.read() and not server.store.read_days()

        def rerender(include_original):
            entries = [
                UsefulEntry(entry_id="u0-4", title="另一条消息", summary="新消息占据旧位置",
                            chat_id="202", chat_name="生活群", source_message_ids=["other"]),
            ]
            if include_original:
                entries.append(UsefulEntry(
                    entry_id="new", title="标题重新拟写", summary="与原条目来源相同",
                    chat_id="202", chat_name="生活群", source_message_ids=["msg0-4"],
                ))
            render_html_digest(DailyDigest(
                digest_date="2026-12-31", generated_at=NOW,
                window_start=NOW - timedelta(days=1), window_end=NOW,
                useful_entries=entries,
            ), paths, write_latest=False)

        rerender(True)
        page.goto(server.link(paths.latest_html))
        page.wait_for_selector("#storage-mode.ready")
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")
        page.click("#settings-toggle")
        page.click('[data-settings-tab="activity"]')
        page.set_input_files("#import-feedback input", export)
        page.wait_for_selector("#activity-history .history-link")
        assert page.locator("#activity-history .comment p").inner_text() == "希望多讲步骤。"
        page.set_input_files("#import-feedback input", export)
        pw.expect(page.locator("#feedback-toast")).to_contain_text("导入 0 条")
        assert len(server.store.read()) == 1
        page.click("#activity-history .history-link")
        page.wait_for_url("**/2026-12-31.html#useful-new")
        assert page.locator('#useful-new [data-act="save"]').get_attribute("aria-pressed") == "true"
        page.click('.master-item[data-target="useful-u0-4"]')
        assert page.locator('#useful-u0-4 [data-act="save"]').get_attribute("aria-pressed") == "false"
        rerender(False)
        page.goto(server.link(paths.latest_html))
        page.wait_for_selector("#storage-mode.ready")
        page.click('[data-view-tab="saved"]')
        page.click("#saved-list .history-link")
        page.wait_for_selector("#saved-list span.history-link")
        assert "原折子已更新" in page.locator("#saved-list .history-link").inner_text()
        assert not page.locator("#saved-list a").count()
        page.click("#settings-toggle")
        page.click('[data-settings-tab="activity"]')
        assert page.locator("#activity-history .comment p").inner_text() == "希望多讲步骤。"
        browser.close()


def test_two_topics_using_same_source_line_have_independent_votes(tmp_path):
    from qq_digest.render._view import build_render_context

    paths = DigestPaths(tmp_path, tmp_path / "runtime")
    digest = DailyDigest(
        digest_date="2026-12-31", generated_at=NOW, window_start=NOW - timedelta(days=1), window_end=NOW,
        useful_entries=[UsefulEntry(
            entry_id=f"u{i}", title=title, summary=title, chat_id="202", chat_name="生活群",
            source_message_ids=["shared"],
        ) for i, title in enumerate(["用餐时间调整", "图书馆闭馆通知"])],
    )
    context = build_render_context(digest, paths, paths.latest_html)
    assert len({card["key"] for card in context["useful_cards"]}) == 2


def test_animation_can_be_replayed_paused_and_remembered_across_desktop_launches(tmp_path):
    """User choices survive the random port. System motion reduction always takes precedence."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    original = paths.latest_html.read_bytes()
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        with serving(paths) as server:
            page = browser.new_page(color_scheme="light", reduced_motion="no-preference")
            page.set_default_timeout(5500)
            page.goto(server.link(paths.latest_html))
            page.keyboard.press("Escape")
            page.locator("#court-curtain").wait_for(state="hidden")
            page.click("#replay")
            plane = page.locator("#plane")
            pw.expect(plane).to_have_attribute("opacity", "1")
            position = plane.get_attribute("transform")
            pw.expect(plane).not_to_have_attribute("transform", position)
            assert page.locator("#tail").get_attribute("d")
            # The burst can be animated yet invisible if scaling overwrites the SVG translation.
            offset = page.evaluate("""async () => {
                const route = document.querySelector("#route"), burst = document.querySelector("#arrival");
                const end = route.getPointAtLength(route.getTotalLength()).matrixTransform(route.getScreenCTM());
                const timeout = performance.now() + 3500;
                while (performance.now() < timeout) {
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    if (Number(getComputedStyle(burst).opacity) > .25) {
                        const r = burst.getBoundingClientRect();
                        return Math.hypot(r.x + r.width / 2 - end.x, r.y + r.height / 2 - end.y);
                    }
                }
                return null;
            }""")
            assert offset is not None and offset < 1
            with page.expect_response(lambda r: r.url.endswith("/appearance") and r.status == 200):
                page.click("#theme-toggle")
            page.click("#settings-toggle")
            page.click('[data-settings-tab="activity"]')
            with page.expect_response(lambda r: r.url.endswith("/appearance") and r.status == 200):
                page.click("#motion-toggle")
            page.click("#settings-close")
            assert server.store.appearance() == {"theme": "dark", "motion": "off"}
            assert not page.is_visible("#replay") and not page.locator("#tail").get_attribute("d")
            page.close()

        with serving(paths) as server:
            page = browser.new_page(color_scheme="light", reduced_motion="no-preference")
            page.set_default_timeout(5500)
            page.goto(server.link(paths.latest_html))
            assert page.get_attribute("html", "data-theme") == "dark"
            assert not page.is_visible("#replay")
            page.click("#settings-toggle")
            page.click('[data-settings-tab="activity"]')
            with page.expect_response(lambda r: r.url.endswith("/appearance") and r.status == 200):
                page.click("#motion-toggle")
            page.click("#settings-close")
            assert page.is_visible("#replay")
            page.click("#settings-toggle")
            page.click('[data-settings-tab="activity"]')
            page.emulate_media(reduced_motion="reduce")
            page.wait_for_selector("#motion-toggle:disabled")
            page.click("#settings-close")
            assert not page.is_visible("#replay")
            assert not page.locator("#tail").get_attribute("d")
            page.reload()
            assert page.get_attribute("html", "data-motion") == "off"
            assert server.store.appearance()["motion"] == "on"
            assert paths.latest_html.read_bytes() == original
        browser.close()


def test_chapter_shortcuts_target_only_the_visible_selection(tmp_path):
    """A hidden chapter, offscreen queue or text editor must never receive a stray review."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)
    digest = DailyDigest(
        digest_date="2026-12-31", generated_at=NOW, window_start=NOW - timedelta(days=1), window_end=NOW,
        useful_entries=[UsefulEntry(
            entry_id=f"u{i}", title=f"编译作业第{i}条", summary="复习计划" + "本周提交。" * 35,
            chat_id="101", chat_name="课程群", category="notice_ddl", importance="urgent",
            source_message_ids=[f"msg{i}"],
        ) for i in range(18)],
        fun_entries=[FunEntry(
            entry_id="f1", title="复习计划里的橘猫", summary="今天又来旁听了。",
            chat_id="202", chat_name="校园群", category="meme_combo", source_message_ids=["cat"],
        )],
    )
    render_html_digest(digest, paths)
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 512}, reduced_motion="reduce")
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(paths.latest_html.as_uri())
        press = page.keyboard.press

        def check_page(name):
            assert page.locator("[data-zone]:visible").evaluate_all("els => els.map(e => e.dataset.zone)") == [name]
            assert page.locator(".view-tabs [aria-pressed=true]").get_attribute("data-view-tab") == name
            assert page.evaluate("document.documentElement.scrollHeight === innerHeight && scrollY === 0")

        check_page("all")
        press("q")
        assert not page.locator('[data-act="like"][aria-pressed=true]').count()
        press("]")
        check_page("inbox")
        for _ in range(10):
            press("j")
        press("x")
        focused = page.locator(".inbox-item.is-focused")
        pw.expect(focused).to_be_in_viewport()
        assert focused.get_attribute("data-jump-target") == "useful-u11"
        press("a")
        pw.expect(page.locator("#todo-list")).to_contain_text("作业第11条")
        press("q")
        pw.expect(focused.locator('[data-review="like"]')).to_have_attribute("aria-pressed", "true")
        press("e")
        check_page("useful")
        field = page.locator("#useful-u12 textarea")
        pw.expect(field).to_be_focused()
        page.keyboard.type("qwe[]")
        assert field.input_value() == "qwe[]"
        press("Control+Enter")
        pw.expect(page.locator("#useful-u12 .comment p")).to_have_text("qwe[]")
        press("Escape")
        press("w")
        for act, value in [("like", "false"), ("dislike", "true")]:
            pw.expect(page.locator(f'#useful-u12 [data-act="{act}"]')).to_have_attribute("aria-pressed", value)
        press("w")
        assert not page.locator('[data-act="dislike"][aria-pressed=true]').count()
        press("]")
        check_page("fun")
        press("q")
        assert page.locator('[data-act="like"][aria-pressed=true]').count() == 1
        assert page.is_visible('#fun-f1 [data-act="like"][aria-pressed=true]')
        press("]")
        check_page("all")
        press("[")
        check_page("fun")
        press("[")
        check_page("useful")
        assert page.is_visible("#useful-u12")

        page.fill("#search", "第17条")
        press("Escape")
        pw.expect(page.locator(".master-item.is-active:visible")).to_be_in_viewport()
        pw.expect(page.locator("#useful-u17 h3")).to_be_in_viewport()
        pw.expect(page.locator("#useful-u17 .feedback")).to_be_in_viewport()
        page.click('.master-item[data-target="useful-u17"]')
        press("j")
        pw.expect(page.locator('.master-item[data-target="useful-u0"]')).to_be_focused()
        check_page("useful")
        page.fill("#search", "复习计划")
        page.click("#search-other")
        check_page("fun")
        assert page.input_value("#search") == "复习计划"
        page.click("#reset")
        page.click("#calendar-button")
        press("]")
        check_page("fun")
        press("Escape")
        page.click("#home")
        page.set_viewport_size({"width": 320, "height": 640})
        assert page.locator("#shuffle").evaluate(
            "e => e.getBoundingClientRect().bottom <= e.closest('#cover').getBoundingClientRect().bottom"
        )
        page.click(".open-mail")
        assert page.is_visible("#zone-inbox") and page.is_hidden("#cover")
        assert not errors
        browser.close()


def test_compact_reader_keeps_the_story_in_view_across_rotation(tmp_path):
    """Keep long stories readable without stacking a duplicate heading and a closed chat shelf."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)
    digest = DailyDigest(
        digest_date="2026-12-31", generated_at=NOW, window_start=NOW - timedelta(days=1), window_end=NOW,
        mode="extractive_fallback", degraded_reason="本期模型不可用，已保留原文。",
        fun_entries=[FunEntry(
            entry_id=f"f{i}", title=f"校园来客 {i}", summary="图书馆里又来了一位旁听生。",
            chat_id="202", chat_name="校园随手拍", category="meme_combo", source_message_ids=[f"cat{i}"],
            quote_turns=[QuoteTurn(sender="同学", text=f"靠窗的座位 {j}") for j in range(n)],
        ) for i, n in enumerate([5, 25, 1, 2, 2, 2, 2, 2, 2, 2])],
        shared_chats=[ForwardedChat(
            chat_id="202", chat_name="校园随手拍", shared_by="小林", timestamp="12-31 10:00",
            lines=[ForwardLine(sender="同学", text="转发内容")], expanded=True, total=1,
        )],
    )
    render_html_digest(digest, paths)
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1272, "height": 694}, reduced_motion="reduce")
        page.set_default_timeout(4000)
        page.goto(paths.latest_html.as_uri())
        page.click('[data-view-tab="fun"]')
        assert page.is_visible("#zone-fun .master-list")
        assert page.is_hidden("#shared-chats")
        assert page.locator("#fun-f0").evaluate("""card => {
            const start = card.getBoundingClientRect().top;
            const end = card.querySelector('.feedback').getBoundingClientRect().top;
            return start < 105 && end - start > innerHeight * .74;
        }""")
        page.set_viewport_size({"width": 710, "height": 1195})
        assert page.is_hidden("#zone-fun .master-list")
        pw.expect(page.locator("#fun-f0 .turn").last).to_be_in_viewport(ratio=1)
        page.select_option("#item-index", "fun-f1")
        assert page.is_visible("#fun-f1")
        assert page.locator("#fun-f1 .thread").evaluate("el => el.scrollHeight <= el.clientHeight + 1")
        pane = page.locator("#zone-fun .detail-pane")
        assert pane.evaluate("el => el.scrollHeight > el.clientHeight")
        pane.evaluate("el => el.scrollTop = el.scrollHeight")
        pw.expect(page.locator("#fun-f1 .turn").last).to_be_in_viewport(ratio=1)
        pw.expect(page.locator("#fun-f1 .feedback")).to_be_in_viewport(ratio=1)
        assert page.evaluate("scrollY === 0 && document.documentElement.scrollHeight === innerHeight")
        page.keyboard.press("j")
        assert page.is_visible("#fun-f2") and pane.evaluate("el => el.scrollTop") == 0
        page.set_viewport_size({"width": 390, "height": 844})
        page.click("#filter-toggle")
        page.click('[data-focus="share"]')
        assert page.is_visible(".share-item") and page.is_hidden("#fun-f2")
        page.click("#reset")
        assert page.is_visible("#fun-f2") and page.is_hidden("#shared-chats")
        page.click("footer .degraded")
        pw.expect(page.locator("#generation-note")).to_have_text(digest.degraded_reason)
        pw.expect(page.locator("#generation-note")).to_be_in_viewport()
        page.keyboard.press("]")
        assert page.is_visible("#zone-fun")
        page.keyboard.press("Escape")
        page.select_option("#item-index", "fun-f9")
        page.set_viewport_size({"width": 1272, "height": 694})
        pw.expect(page.locator('.master-item.is-active[data-target="fun-f9"]')).to_be_in_viewport()
        browser.close()


def test_reader_restores_offline_keys_and_respects_motion_preferences(tmp_path):
    """An old local setting must not send a reader to yesterday or turn E into a triage action."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(reduced_motion="no-preference")
        page.set_default_timeout(4000)
        page.goto(paths.latest_html.as_uri())
        page.evaluate("""() => localStorage.setItem("qq-digest-settings-v3", JSON.stringify({
          shortcuts: { prev_day: "[", next_day: "]", toggle_like: "l", confirm_notice: "e", toggle_save: "v" }
        }))""")
        page.reload()
        page.keyboard.press("]")
        assert page.is_visible("#zone-inbox")
        page.keyboard.press("e")
        pw.expect(page.locator(".card:visible textarea")).to_be_focused()
        assert page.locator("#todo-list .todo-item").count() == 0
        page.keyboard.press("Escape")
        page.keyboard.press("v")
        pw.expect(page.locator('.card:visible [data-act="save"]')).to_have_attribute("aria-pressed", "true")
        pw.expect(page.locator('.card:visible [data-key-hint="toggle_save"]')).to_have_text("V")
        page.click('[data-view-tab="all"]')
        gear = page.locator("#settings-toggle .icon")
        gear.hover()
        page.wait_for_function("getComputedStyle(document.querySelector('#settings-toggle .icon')).rotate === '35deg'")
        page.emulate_media(reduced_motion="reduce")
        page.wait_for_function("document.documentElement.dataset.motion === 'off'")
        assert gear.evaluate("e => getComputedStyle(e).rotate") == "none"
        assert not page.locator("#replay").is_visible()
        page.keyboard.press("-")
        page.wait_for_selector('body[data-day="2026-12-31"]')
        browser.close()


def test_v3_master_detail_inbox_triage_todo_clean_saved_and_settings(tmp_path):
    """End-to-end verification of v3 Morning Court Reader: Master-Detail, Inbox->Global Todo, Clean Saved, Settings/Shortcuts."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)
    entries = [
        UsefulEntry(
            entry_id="u1", title="编译原理大作业截止", summary="明晚前提交源码包。",
            chat_id="101", chat_name="编译原理群", category="notice_ddl", importance="urgent",
            deadline_text="明天 23:59", mentions_me=True, needs_reply=True,
            quote_turns=[QuoteTurn(sender="助教", text="@你 请确认分组名单")],
            source_message_ids=["m1"],
        ),
        UsefulEntry(
            entry_id="u2", title="微机接口实验课调换", summary="本周四实验调到周五下午。",
            chat_id="102", chat_name="微机接口群", category="notice_ddl", importance="urgent",
            deadline_text="周五 14:00",
            quote_turns=[QuoteTurn(sender="老师", text="实验改到周五下午两点")],
            source_message_ids=["m2"],
        ),
        UsefulEntry(
            entry_id="u3", title="开源 LLM 推理优化笔记", summary="整理了量化和批处理对比。",
            chat_id="103", chat_name="技术交流群", category="tech_tool", importance="reference",
            quote_turns=[QuoteTurn(sender="群友A", text="实测吞吐翻倍")],
            source_message_ids=["m3"],
        ),
    ]
    digest = DailyDigest(
        digest_date="2026-12-31", generated_at=NOW,
        window_start=NOW - timedelta(days=1), window_end=NOW, mode="ai_full",
        highlights=TopHighlight(urgent_notices=[entries[0].title, entries[1].title], top_useful_entry_id="u3"),
        useful_entries=entries,
    )
    render_html_digest(digest, paths)
    errors, external = [], []
    with serving(paths) as server, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1360, "height": 900})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith(server.origin) else None)

        page.goto(server.link(paths.latest_html))
        page.wait_for_selector("#storage-mode.ready")
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")

        # 1. Cover vermilion seal & Morning Court copy
        pw.expect(page.locator("#cover-stamp")).to_have_text("点名待复")
        assert page.is_visible("#cover")
        assert page.is_hidden("#zone-inbox")

        # 2. Inbox Triage -> Global Todo Board (confirm + undo + re-confirm + dismiss -> Inbox Zero)
        page.click('[data-view-tab="inbox"]')
        assert page.locator(".badge-reply").first.is_visible()
        pw.expect(page.locator("#inbox-pending-count")).to_have_text("2")
        pw.expect(page.locator("#cover-cta-label")).to_have_text("批阅 2 件待批奏折")
        with page.expect_response(lambda r: r.url.endswith("/triage") and r.status == 200):
            page.keyboard.press("a")
        pw.expect(page.locator("#inbox-pending-count")).to_have_text("1")
        pw.expect(page.locator("#cover-cta-label")).to_have_text("批阅 1 件待批奏折")
        pw.expect(page.locator("#todo-active-count")).to_have_text("1")
        pw.expect(page.locator("#todo-list .todo-item")).to_have_count(1)

        # Undo via toast button restores back to inbox
        with page.expect_response(lambda r: r.url.endswith("/triage") and r.status == 200):
            page.locator("#feedback-toast .toast-undo").click()
        pw.expect(page.locator("#inbox-pending-count")).to_have_text("2")
        pw.expect(page.locator("#cover-cta-label")).to_have_text("批阅 2 件待批奏折")
        pw.expect(page.locator("#todo-active-count")).to_have_text("0")

        # Confirm first (a), dismiss second (x) -> Inbox Zero stamp visible!
        with page.expect_response(lambda r: r.url.endswith("/triage") and r.status == 200):
            page.keyboard.press("a")
        with page.expect_response(lambda r: r.url.endswith("/triage") and r.status == 200):
            page.keyboard.press("x")
        pw.expect(page.locator("#inbox-pending-count")).to_have_text("0")
        pw.expect(page.locator("#cover-cta-label")).to_have_text("今日待批已清 · 查览待办")
        assert page.is_visible("#inbox-zero")
        pw.expect(page.locator("#inbox-zero")).to_contain_text("今日退朝 · 奏折已清")

        # Toggle todo done + .ics export + delete
        todo_row = page.locator("#todo-list .todo-item").first
        with page.expect_download() as dl:
            todo_row.locator(".ics-btn").click()
        ics_file = tmp_path / "todo.ics"
        dl.value.save_as(ics_file)
        assert "BEGIN:VEVENT" in ics_file.read_text(encoding="utf-8")

        with page.expect_response(lambda r: r.url.endswith("/todo") and r.status == 200):
            todo_row.locator(".todo-check").click()
        pw.expect(page.locator("#todo-active-count")).to_have_text("0")
        page.click('[data-todo-filter="all"]')
        pw.expect(page.locator("#todo-list .todo-item.is-done")).to_have_count(1)
        with page.expect_response(lambda r: r.url.endswith("/todo") and r.status == 200):
            page.locator("#todo-list .todo-del").click()
        pw.expect(page.locator("#todo-list .todo-item")).to_have_count(0)

        # 3. Master-Detail Split-Pane (zero page jump + J/K + Clean Saved vs Activity)
        page.click('[data-view-tab="useful"]')
        assert page.is_visible("#useful-u1")
        assert page.locator("#useful-u1 .quote-drawer").evaluate("el => el.open") is True
        y0 = page.evaluate("window.scrollY")
        page.keyboard.press("j")
        assert page.is_visible("#useful-u2") and page.is_hidden("#useful-u1")
        assert page.evaluate("window.scrollY") == y0

        # Like u1, comment on u2, save ONLY u3
        page.keyboard.press("k")
        page.locator('#useful-u1 [data-act="like"]').click()
        page.locator('#useful-u1 [data-act="like"][aria-pressed="true"]').wait_for()
        page.keyboard.press("j")
        page.locator('#useful-u2 [data-act="comment"]').click()
        page.locator('#useful-u2 textarea').fill("实验改期收到")
        page.locator('#useful-u2 textarea').press("Control+Enter")
        page.locator('#useful-u2 .comment').wait_for()
        # Pressing 'j' while focused inside textarea must NOT hijack typing or switch cards
        page.keyboard.press("j")
        assert page.is_visible("#useful-u2") and page.is_hidden("#useful-u3")
        # Escape blurs textarea, then 'j' advances cleanly to u3
        page.keyboard.press("Escape")
        page.keyboard.press("j")
        assert page.is_visible("#useful-u3")
        page.keyboard.press("s")
        page.locator('#useful-u3 [data-act="save"][aria-pressed="true"]').wait_for()

        # Verify 御览藏书 (#zone-saved) shows ONLY u3 (zero likes/comments mixed in!)
        page.click('[data-view-tab="saved"]')
        pw.expect(page.locator("#saved-list .saved-card")).to_have_count(1)
        pw.expect(page.locator("#saved-list")).to_contain_text("开源 LLM 推理优化笔记")
        assert "编译原理大作业截止" not in page.locator("#zone-saved").inner_text()
        assert "实验改期收到" not in page.locator("#zone-saved").inner_text()

        # 4. Settings Modal (shortcut ',', custom keybinding, conflict detection, input guard, curation)
        page.keyboard.press(",")
        assert page.is_visible("#settings-dialog")

        # Duplicate conflict detection: try binding toggle_theme to 'j' (already next_item)
        page.click('[data-shortcut-action="toggle_theme"]')
        page.keyboard.press("j")
        assert page.is_visible("#shortcut-conflict")
        pw.expect(page.locator("#shortcut-conflict")).to_contain_text("占用")

        # Bind toggle_theme to 'm' -> persists via POST /settings
        with page.expect_response(lambda r: r.url.endswith("/settings") and r.status == 200):
            page.keyboard.press("m")
        pw.expect(page.locator('[data-shortcut-action="toggle_theme"]')).to_have_text("m")
        assert server.store.get_shortcuts()["toggle_theme"] == "m"

        # Curation tab toggles + custom mute keyword
        page.click('[data-settings-tab="curation"]')
        with page.expect_response(lambda r: r.url.endswith("/settings") and r.status == 200):
            page.click("#toggle-skip-self")
        page.fill("#mute-keyword-input", "拼车广告")
        with page.expect_response(lambda r: r.url.endswith("/settings") and r.status == 200):
            page.click('#mute-keyword-form button[type="submit"]')
        cur = server.store.get_curation_settings()
        assert cur["skip_self_participated"] is False
        assert "拼车广告" in cur["custom_mute_keywords"]

        # Activity tab contains Likes & Comments (moved out of Saved)
        page.click('[data-settings-tab="activity"]')
        pw.expect(page.locator("#activity-history")).to_contain_text("编译原理大作业截止")
        pw.expect(page.locator("#activity-history")).to_contain_text("实验改期收到")
        page.click("#settings-close")

        # Verify input focus guard: typing 'm' in search MUST NOT toggle theme!
        theme_before = page.get_attribute("html", "data-theme")
        page.click("#search")
        page.keyboard.type("m")
        assert page.get_attribute("html", "data-theme") == theme_before
        page.keyboard.press("Escape")

        # Outside input, custom shortcut 'm' toggles theme!
        page.keyboard.press("m")
        page.wait_for_function("old => document.documentElement.dataset.theme !== old", arg=theme_before)

        # Reload verifies custom shortcut persists, then reset defaults back to 't'
        page.reload()
        page.wait_for_selector("#storage-mode.ready")
        page.keyboard.press(",")
        pw.expect(page.locator('[data-shortcut-action="toggle_theme"]')).to_have_text("m")
        with page.expect_response(lambda r: r.url.endswith("/settings") and r.status == 200):
            page.click("#reset-shortcuts")
        pw.expect(page.locator('[data-shortcut-action="toggle_theme"]')).to_have_text("t")
        page.click("#settings-close")

        # 5. Mobile 390x844 responsive zero-overflow & non-overlapping primary tabs
        page.set_viewport_size({"width": 390, "height": 844})
        page.click('[data-view-tab="all"]')
        assert page.is_hidden("#zone-useful .master-list")
        tab_rects = page.evaluate(
            """() => Array.from(document.querySelectorAll('.view-tabs button'))
                .map(b => { const r = b.getBoundingClientRect(); return { x: r.x, w: r.width }; })"""
        )
        assert len(tab_rects) == 4
        assert page.is_visible('.bar-tools [data-view-tab="saved"]')
        assert page.is_visible('.bar-tools [data-view-tab="quiet"]')
        for i in range(len(tab_rects) - 1):
            assert tab_rects[i]["x"] + tab_rects[i]["w"] <= tab_rects[i + 1]["x"] + 0.5
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")

        assert not external and not errors
        browser.close()


def test_morning_court_opening_ceremony_esc_skip_replay_and_date_suppression(tmp_path):
    """Opening ceremony waits for a single click to part the palace gates, skips on Esc, suppresses on date switch/reload/deep link/reduced motion, and replays on demand."""
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    errors, external = [], []
    with serving(paths) as server, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)

        # 1. Fresh entry stays poised until user clicks the palace gates.
        ctx = browser.new_context(viewport={"width": 1360, "height": 840}, reduced_motion="no-preference")
        page = ctx.new_page()
        page.set_default_timeout(5500)
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("request", lambda r: external.append(r.url) if not r.url.startswith(server.origin) else None)

        page.goto(server.link(paths.latest_html), wait_until="domcontentloaded")
        pw.expect(page.locator("#court-curtain")).to_be_visible()
        assert page.get_attribute("html", "data-court") == "opening"
        pw.expect(page.locator("#court-skip")).to_be_visible()
        pw.expect(page.locator(".court-motto")).to_have_text("有事启奏 · 恭请上朝")
        pw.expect(page.locator(".court-enter-cue")).to_have_text("单击启殿 · 上朝")

        # Remains open without auto-closing prematurely, and stray shortcuts don't switch tabs behind gates.
        page.wait_for_timeout(1200)
        assert page.get_attribute("html", "data-court") == "opening"
        page.keyboard.press("]")
        assert page.get_attribute("body", "data-view") in (None, "all")

        # Single mouse click anywhere on the palace gates triggers unlocking -> parting -> clean completion.
        page.click("#court-curtain", position={"x": 680, "y": 420})
        page.wait_for_function("() => document.documentElement.dataset.court === 'parting'", timeout=1500)
        pw.expect(page.locator("#court-curtain")).to_be_hidden(timeout=2200)
        assert page.get_attribute("html", "data-court") is None
        assert page.is_visible("#cover")

        # 2. Same-tab date switch ('-') and reload must NOT replay the ceremony.
        page.keyboard.press("-")
        page.wait_for_selector('body[data-day="2026-12-31"]')
        assert page.get_attribute("html", "data-court") is None
        assert page.is_hidden("#court-curtain")
        page.reload(wait_until="domcontentloaded")
        assert page.get_attribute("html", "data-court") is None
        assert page.is_hidden("#court-curtain")

        # 3. Manual replay from cover waits again and skips immediately on Esc.
        page.click("#replay-court")
        pw.expect(page.locator("#court-curtain")).to_be_visible()
        assert page.get_attribute("html", "data-court") == "opening"
        page.keyboard.press("Escape")
        pw.expect(page.locator("#court-curtain")).to_be_hidden(timeout=1200)
        assert page.get_attribute("html", "data-court") is None

        # 4. Manual replay from Settings closes modal, returns to homepage, and skip button dismisses cleanly.
        page.click('[data-view-tab="useful"]')
        page.click("#settings-toggle")
        page.click('[data-settings-tab="activity"]')
        page.click("#settings-replay-court")
        assert page.is_hidden("#settings-dialog")
        assert page.get_attribute("body", "data-view") == "all"
        pw.expect(page.locator("#court-curtain")).to_be_visible()
        page.click("#court-skip")
        pw.expect(page.locator("#court-curtain")).to_be_hidden(timeout=1200)

        # 5. Enter key also opens the palace gates ceremonially.
        page.click("#replay-court")
        pw.expect(page.locator("#court-curtain")).to_be_visible()
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.documentElement.dataset.court === 'parting'", timeout=1500)
        pw.expect(page.locator("#court-curtain")).to_be_hidden(timeout=2200)
        ctx.close()

        # 6. Deep link (#zone-useful) suppresses auto-play immediately.
        ctx_deep = browser.new_context(viewport={"width": 1360, "height": 840}, reduced_motion="no-preference")
        page_deep = ctx_deep.new_page()
        page_deep.goto(server.link(paths.latest_html) + "#zone-useful", wait_until="domcontentloaded")
        assert page_deep.get_attribute("html", "data-court") is None
        assert page_deep.is_hidden("#court-curtain")
        assert page_deep.is_visible("#zone-useful")
        ctx_deep.close()

        # 7. System reduced motion suppresses ceremony and hides cover replay button.
        ctx_red = browser.new_context(viewport={"width": 1360, "height": 840}, reduced_motion="reduce")
        page_red = ctx_red.new_page()
        page_red.goto(server.link(paths.latest_html), wait_until="domcontentloaded")
        assert page_red.get_attribute("html", "data-court") is None
        assert page_red.is_hidden("#court-curtain")
        assert page_red.is_hidden("#replay-court")
        ctx_red.close()

        assert not external and not errors
        browser.close()


def test_reader_ping_refreshes_last_use(tmp_path):
    import urllib.error
    import urllib.request

    paths = make_issues(tmp_path)
    with serving(paths) as server:
        server.last_use = 0.0
        with urllib.request.urlopen(f"{server.origin}{server.prefix}ping") as resp:
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ok": True}
        assert server.last_use > 0.0

        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"{server.origin}/wrong-prefix/ping")
        assert err.value.code == 404


def test_disconnected_reader_shows_clear_disconnect_toast_not_busy(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    paths = make_issues(tmp_path)
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 720})
        page.set_default_timeout(5000)
        with serving(paths) as server:
            page.goto(server.link(paths.latest_html), wait_until="domcontentloaded")
            page.keyboard.press("Escape")
            page.locator("#court-curtain").wait_for(state="hidden")
            page.wait_for_selector("#storage-mode.ready")
            page.click('[data-view-tab="useful"]')

        # Server has now exited (simulating 30-min idle shutdown).
        page.click('.card:not([hidden]) [data-act="save"]')
        pw.expect(page.locator("#storage-mode")).to_have_text("反馈未连接 · 重试")
        assert "ready" not in (page.get_attribute("#storage-mode", "class") or "")
        pw.expect(page.locator("#feedback-toast")).to_contain_text("已断开")
        assert "正在读取或保存反馈" not in (page.locator("#feedback-toast").text_content() or "")

        # Subsequent click must still report disconnected, never stuck on "正在读取或保存反馈".
        page.click('.card:not([hidden]) [data-act="save"]')
        pw.expect(page.locator("#feedback-toast")).to_contain_text("已断开")
        assert "正在读取或保存反馈" not in (page.locator("#feedback-toast").text_content() or "")
        browser.close()



