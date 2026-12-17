# -*- coding: utf-8 -*-
"""Tests for HTML/Markdown renderers, image safety, XSS escaping, and WinRT Toast."""

from __future__ import annotations

import base64
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PIL import Image

sys.dont_write_bytecode = True

from qq_digest.config import load_settings
from qq_digest.models import (
    DailyDigest,
    FileRef,
    ForwardedChat,
    ForwardLine,
    FunCategory,
    FunEntry,
    GroupProfile,
    LinkRef,
    MediaKind,
    MediaStatus,
    QuietGroupSummary,
    QuoteTurn,
    ResolvedMedia,
    SHANGHAI_TZ,
    TopHighlight,
    UsefulCategory,
    UsefulEntry,
    UsefulImportance,
    VlmAnnotation,
)
from qq_digest.notify import (
    POWERSHELL_AUMID,
    build_digest_toast_xml,
    build_error_toast_xml,
    build_powershell_toast_command,
    send_digest_toast,
    send_error_toast,
)
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths
from qq_digest.render import render_html_digest, render_markdown_digest


def _make_sample_paths(tmp_path: Path) -> DigestPaths:
    project_root = tmp_path / "vault_project"
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", project_root / "templates")
    data_root = tmp_path / "runtime_data"
    return DigestPaths(project_root=project_root, data_root=data_root)


def _write_dummy_gif_and_png(paths: DigestPaths, digest_date: str) -> tuple[Path, Path]:
    assets_dir = paths.assets_dir_for(digest_date)
    assets_dir.mkdir(parents=True, exist_ok=True)
    png_path = assets_dir / "slide01.png"
    gif_path = assets_dir / "meme01.gif"
    Image.new("RGB", (24, 18), color=(30, 120, 90)).save(png_path, format="PNG")
    f1 = Image.new("RGB", (20, 20), color=(220, 60, 90))
    f2 = Image.new("RGB", (20, 20), color=(60, 90, 220))
    f1.save(gif_path, format="GIF", save_all=True, append_images=[f2], duration=120, loop=0)
    return png_path, gif_path


def _sample_digest(
    digest_date: str,
    png_path: Path,
    gif_path: Path,
    *,
    urgent: bool = True,
    degraded: bool = False,
) -> DailyDigest:
    now = datetime(2026, 12, 15, 21, 0, tzinfo=SHANGHAI_TZ)
    return DailyDigest(
        digest_date=digest_date,
        generated_at=now,
        window_start=now - timedelta(hours=24),
        window_end=now,
        mode="extractive_fallback" if degraded else "ai_full",
        degraded_reason="API 超时已降级直出" if degraded else None,
        stats={
            "groups_monitored": 3,
            "groups_active": 2,
            "raw_messages": 128,
        },
        highlights=TopHighlight(
            urgent_notices=["编译原理今晚 23:59 前交实验报告"] if urgent else [],
            top_useful_takeaway="Qwen3.5 关闭 thinking 后响应提速 13 倍",
            top_useful_entry_id="u1",
            top_fun_highlight="群友把 GIF 当 JPG 发还被当场拆穿",
            top_fun_entry_id="f1",
            top_fun_media_id="m_gif",
        ),
        useful_entries=[
            UsefulEntry(
                entry_id="u1",
                title=("编译原理实验四截止" if urgent else "编译原理实验四参考资料") + " <script>alert(1)</script>",
                summary="请在教学平台提交 ZIP 与报告 PDF。",
                category=UsefulCategory.NOTICE_DDL if urgent else UsefulCategory.COURSE_RESOURCE,
                importance=UsefulImportance.URGENT if urgent else UsefulImportance.IMPORTANT,
                chat_id="100000002",
                chat_name="测试编译原理群",
                timestamp_range="14:10 - 14:25",
                deadline_text="今晚 23:59" if urgent else None,
                mentions_me=urgent,
                needs_reply=urgent,
                action_items=["打包实验源码与实验报告", "核对学号命名"],
                files=[
                    FileRef(
                        file_name="实验四要求_" + ("x" * 70) + ".pdf",
                        file_size=245760,
                        ext="pdf",
                    )
                ],
                links=[
                    LinkRef(
                        url="https://example.edu.cn/course/" + ("long_segment_" * 8),
                        title="课程平台_" + ("token_" * 12),
                    ),
                    LinkRef(url="javascript:alert(9)", title="恶意链接应过滤"),
                ],
                media_ids=["m_png", "m_missing", "m_skipped"],
                quote_turns=[
                    QuoteTurn(
                        sender="助教<img src=x>",
                        text="记得今晚截止！" + ("w" * 90),
                        timestamp="14:12",
                    ),
                    QuoteTurn(sender="同学A", text="收到收到", timestamp="14:14", is_reply=True),
                ],
            ),
            UsefulEntry(
                entry_id="u2",
                title="操作系统实验二参考文档",
                summary="整理了页表映射与缺页中断排查要点。",
                category=UsefulCategory.COURSE_RESOURCE,
                importance=UsefulImportance.IMPORTANT,
                chat_id="100000005",
                chat_name="测试操作系统群",
                timestamp_range="16:00 - 16:12",
                quote_turns=[
                    QuoteTurn(sender="课代表", text="已上传实验二参考文档", timestamp="16:05"),
                ],
            ),
        ],
        fun_entries=[
            FunEntry(
                entry_id="f1",
                title="群友经典接龙",
                summary="复习到一半在群里发癫。",
                category=FunCategory.MEME_COMBO,
                chat_id="100000007",
                chat_name="测试闲聊群",
                timestamp_range="20:10 - 20:16",
                punchline="原来真表情包是 60 帧 GIF",
                quote_turns=[
                    QuoteTurn(sender="甲", text="这静图怎么会动？", timestamp="20:11"),
                    QuoteTurn(sender="乙", text="因为后缀骗了你", timestamp="20:13", is_reply=True),
                ],
                media_ids=["m_gif"],
            )
        ],
        quiet_groups=[
            QuietGroupSummary(
                chat_id="100000002",
                chat_name="测试编译原理群",
                profile=GroupProfile.STUDY_NOTICE,
                raw_count=12,
                useful_count=1,
                status_label="digested",
                one_liner="提炼 1 条实验截止通知",
            ),
            QuietGroupSummary(
                chat_id="100000005",
                chat_name="测试操作系统群",
                profile=GroupProfile.STUDY_NOTICE,
                raw_count=0,
                status_label="quiet",
                one_liner="0条 · 静默",
            ),
            QuietGroupSummary(
                chat_id="100000001",
                chat_name="测试售后群",
                profile=GroupProfile.TECH_CURATED,
                raw_count=269,
                filtered_bot_count=64,
                filtered_noise_count=205,
                status_label="filtered_noise",
                one_liner="已过滤64条AI客服与水群，无重要公告",
            ),
        ],
        media_map={
            "m_png": ResolvedMedia(
                media_id="m_png",
                kind=MediaKind.IMAGE,
                status=MediaStatus.RESOLVED,
                tier="local_cache",
                detected_format="png",
                is_animated=False,
                byte_size=png_path.stat().st_size,
                asset_rel_path=f"assets/{digest_date}/slide01.png",
                asset_abs_path=str(png_path),
            ),
            "m_gif": ResolvedMedia(
                media_id="m_gif",
                kind=MediaKind.STICKER,
                status=MediaStatus.RESOLVED,
                tier="qce_export",
                detected_format="gif",
                is_animated=True,
                byte_size=gif_path.stat().st_size,
                asset_rel_path=f"assets/{digest_date}/meme01.gif",
                asset_abs_path=str(gif_path),
            ),
            "m_missing": ResolvedMedia(
                media_id="m_missing",
                kind=MediaKind.IMAGE,
                status=MediaStatus.UNAVAILABLE,
                reason="图片未缓存且已过期",
            ),
            "m_skipped": ResolvedMedia(
                media_id="m_skipped",
                kind=MediaKind.STICKER,
                status=MediaStatus.SKIPPED,
                reason="未入选精选配图",
            ),
        },
        vlm_annotations={
            "m_png": VlmAnnotation(media_id="m_png", tag="useful_info", caption="实验四提交说明截图"),
            "m_gif": VlmAnnotation(media_id="m_gif", tag="funny_meme", caption="熊猫头狂敲键盘动图"),
        },
    )


def test_render_html_and_md_mixed_media_and_xss(tmp_path: Path) -> None:
    paths = _make_sample_paths(tmp_path)
    digest_date = "2026-12-15"
    png_path, gif_path = _write_dummy_gif_and_png(paths, digest_date)
    digest = _sample_digest(digest_date, png_path, gif_path)

    html_res = render_html_digest(digest, paths)
    md_res = render_markdown_digest(digest, paths)

    assert html_res.dated_path.is_file()
    assert html_res.latest_path is not None and html_res.latest_path.is_file()
    assert html_res.images_resolved == 2
    assert html_res.images_unavailable == 1

    html_raw = html_res.dated_path.read_bytes()
    assert not html_raw.startswith(b"\xef\xbb\xbf")
    html_text = html_raw.decode("utf-8")

    # Verified media links & fallback badge; SKIPPED must NOT render as unavailable
    assert f'src="assets/{digest_date}/slide01.png"' in html_text
    assert f'src="assets/{digest_date}/meme01.gif"' in html_text
    assert 'assets/shared/campus-day.webp' in html_text
    assert 'data:image/webp;base64,' not in html_text
    assert (paths.digests_dir / "assets" / "shared" / "campus-day.webp").is_file()
    assert (paths.digests_dir / "assets" / "shared" / "campus-night.webp").is_file()
    assert (paths.digests_dir / "assets" / "shared" / "chat-avatars.webp").is_file()
    assert "[图片不可用: 图片未缓存且已过期]" in html_text
    assert "未入选精选配图" not in html_text
    assert "GIF" in html_text
    assert "点名待复" in html_text
    assert "群聊早朝" in html_text
    assert 'id="cover-stamp"' in html_text
    assert 'id="court-curtain"' in html_text
    assert 'id="court-skip"' in html_text
    assert 'id="replay-court"' in html_text
    assert 'id="settings-replay-court"' in html_text
    assert "殿前点名 · 候旨亲复" in html_text

    # Stats fallback mapping from groups_monitored/groups_active/raw_messages
    assert "监测群聊 <strong>3</strong> 个" in html_text
    assert "活跃群聊 <strong>2</strong> 个" in html_text
    assert "扫描消息 <strong>128</strong> 条" in html_text

    # XSS payloads escaped and javascript: URLs stripped
    assert "<script>alert(1)</script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "&lt;img src=x&gt;" in html_text
    assert "javascript:alert(9)" not in html_text
    assert "https://example.edu.cn/course/" in html_text

    # Zero external CDNs
    assert "cdn.jsdelivr.net" not in html_text
    assert "fonts.googleapis.com" not in html_text

    # Markdown output check
    md_raw = md_res.dated_path.read_bytes()
    assert not md_raw.startswith(b"\xef\xbb\xbf")
    md_text = md_raw.decode("utf-8")
    assert f"![实验四提交说明截图](assets/{digest_date}/slide01.png)" in md_text
    assert f"![熊猫头狂敲键盘动图](assets/{digest_date}/meme01.gif)" in md_text
    assert "[图片不可用：图片未缓存且已过期]" in md_text
    assert "未入选精选配图" not in md_text
    assert "<script>" not in md_text and "<img src=x>" not in md_text
    assert "正文用图 **2** 张" in md_text
    assert "点名待复" in md_text


def test_markdown_quotes_cannot_inject_an_embed_or_extra_task(tmp_path: Path) -> None:
    paths = _make_sample_paths(tmp_path)
    png, gif = _write_dummy_gif_and_png(paths, "2026-12-15")
    digest = _sample_digest("2026-12-15", png, gif)
    entry = digest.useful_entries[0]
    entry.quote_turns[0].text = "![追踪图](https://example.org/image) ![[私密笔记]]\n- [ ] 多出的任务"
    entry.links = [LinkRef(url="https://example.org/topic_(x)", title="说明")]
    md = render_markdown_digest(digest, paths).dated_path.read_text(encoding="utf-8")
    assert "![追踪图]" not in md and "![[私密笔记]]" not in md
    assert md.count("\n- [ ] ") == len(entry.action_items)
    assert "[说明](https://example.org/topic_%28x%29)" in md


def test_render_deleted_asset_file_falls_back_to_unavailable(tmp_path: Path) -> None:
    paths = _make_sample_paths(tmp_path)
    digest_date = "2026-12-15"
    png_path, gif_path = _write_dummy_gif_and_png(paths, digest_date)
    digest = _sample_digest(digest_date, png_path, gif_path, urgent=False, degraded=True)

    # Delete PNG file on disk even though ResolvedMedia says RESOLVED -> renderer must NOT emit broken <img>
    png_path.unlink()

    preview_html = paths.preview_dir / "preview.html"
    res = render_html_digest(digest, paths, output_path=preview_html, write_latest=False)
    assert res.latest_path is None
    assert res.images_resolved == 1
    assert res.images_unavailable == 2

    html_text = preview_html.read_text(encoding="utf-8")
    assert "slide01.png" not in html_text
    assert "[图片不可用: 本地图片文件缺失]" in html_text
    assert "今日暂无课程/班级紧急通知，安心复习！" in html_text
    assert "降级直出模式" in html_text
    assert 'class="footer-pill degraded"' in html_text
    assert '<div class="banner" role="status">' not in html_text
    # Preview mode renders valid relative path to meme01.gif inside tmp_path
    assert "meme01.gif" in html_text


def test_win_toast_xml_escaping_and_dry_run_command(tmp_path: Path) -> None:
    paths = _make_sample_paths(tmp_path)
    digest_date = "2026-12-15"
    png_path, gif_path = _write_dummy_gif_and_png(paths, digest_date)
    digest = _sample_digest(digest_date, png_path, gif_path)
    digest.highlights.urgent_notices = ['交报告 & <注意> "截止"']

    xml_str, launch_uri = build_digest_toast_xml(
        digest,
        paths.latest_html,
        use_protocol_override=True,
    )
    assert launch_uri == "qqdigest://date/2026-12-15"
    root = ET.fromstring(xml_str)
    assert root.attrib["launch"] == "qqdigest://date/2026-12-15"
    assert "&amp;" in xml_str
    assert "&lt;注意&gt;" in xml_str
    assert 'arguments="qqdigest://date/2026-12-15"' in xml_str
    assert "打开图文日报" in xml_str
    assert "Obsidian 查看" not in xml_str
    assert "obsidian://" not in xml_str

    obs_xml, _ = build_digest_toast_xml(
        digest,
        paths.latest_html,
        use_protocol_override=True,
        obsidian_vault_name="MyVault",
        obsidian_rel_path="Notes/latest.md",
    )
    ET.fromstring(obs_xml)
    assert "Obsidian 查看" in obs_xml
    assert 'arguments="obsidian://open?vault=MyVault&amp;file=Notes/latest.md"' in obs_xml

    fallback_xml, fallback_uri = build_digest_toast_xml(
        digest,
        paths.latest_html,
        use_protocol_override=False,
    )
    assert fallback_uri.startswith("file:///")
    assert ET.fromstring(fallback_xml).attrib["launch"] == fallback_uri

    err_xml = build_error_toast_xml('QQ "登录" <失效>', "请扫码 & 重试")
    ET.fromstring(err_xml)
    assert "&lt;失效&gt;" in err_xml
    assert "请扫码 &amp; 重试" in err_xml

    cmd = build_powershell_toast_command(xml_str)
    assert cmd[0] == "powershell.exe"
    assert "-WindowStyle" in cmd and "Hidden" in cmd
    assert "-EncodedCommand" in cmd
    decoded_ps = base64.b64decode(cmd[-1]).decode("utf-16-le")
    assert POWERSHELL_AUMID in decoded_ps
    assert "ToastNotificationManager" in decoded_ps

    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml", include_local=False)
    assert settings.notify.obsidian_vault_name is None
    toast_res = send_digest_toast(digest, settings, paths, dry_run=True)
    assert toast_res.sent is False
    assert toast_res.error is None
    assert "obsidian://" not in toast_res.xml
    assert len(toast_res.command) > 0

    err_res = send_error_toast("登录态失效", "请扫码恢复 QQ", dry_run=True)
    assert err_res.sent is False
    assert "请扫码恢复 QQ" in err_res.xml


def test_html_dom_interactions_and_images_in_headless_browser(tmp_path: Path) -> None:
    sync_pw = pytest.importorskip("playwright.sync_api")
    paths = _make_sample_paths(tmp_path)
    digest_date = "2026-12-15"
    png_path, gif_path = _write_dummy_gif_and_png(paths, digest_date)
    digest = _sample_digest(digest_date, png_path, gif_path)
    html_res = render_html_digest(digest, paths)

    console_errors: list[str] = []
    page_errors: list[str] = []
    with sync_pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"Headless Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1360, "height": 900})
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(html_res.latest_path.resolve().as_uri(), wait_until="load")
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")

        # All rendered <img> elements must load with naturalWidth > 0
        img_stats = page.evaluate(
            """() => Array.from(document.querySelectorAll('img'))
                .filter(img => img.id !== 'lb-img')
                .map(img => ({src: img.getAttribute('src'), complete: img.complete, w: img.naturalWidth}))"""
        )
        assert len(img_stats) == 3  # slide01 + meme01 + top_fun_media thumb
        assert all(item["complete"] and item["w"] > 0 for item in img_stats)

        # Master-Detail split pane: left master list + right sticky inspector with chat already open
        assert page.is_visible('#cover')
        assert page.is_hidden('#zone-useful') and page.is_hidden('#zone-fun')
        page.click('[data-view-tab="useful"]')
        assert page.is_visible('#zone-useful .master-list')
        assert page.is_visible('#useful-u1')
        assert page.is_hidden('#useful-u2')
        assert page.locator('#useful-u1 .quote-drawer').evaluate("el => el.open") is True

        # Clicking second master item swaps right pane immediately with zero page jump
        y_before = page.evaluate("window.scrollY")
        page.click('.master-item[data-target="useful-u2"]')
        assert page.is_visible('#useful-u2')
        assert page.is_hidden('#useful-u1')
        assert page.evaluate("window.scrollY") == y_before

        # J/K keyboard navigation in Master-Detail
        page.keyboard.press("k")
        assert page.is_visible('#useful-u1')
        assert page.is_hidden('#useful-u2')

        # Pure-JS .ics calendar export button produces valid VCALENDAR
        with page.expect_download() as dl:
            page.locator('#useful-u1 .ics-btn').click()
        ics_path = tmp_path / "reminder.ics"
        dl.value.save_as(ics_path)
        ics_text = ics_path.read_text(encoding="utf-8")
        assert "BEGIN:VCALENDAR" in ics_text and "BEGIN:VEVENT" in ics_text and "END:VCALENDAR" in ics_text

        # Theme toggle + dark mode image dimming filter check
        before_theme = page.get_attribute("html", "data-theme")
        page.click("#theme-toggle")
        page.wait_for_function("old => document.documentElement.dataset.theme !== old", arg=before_theme)
        after_theme = page.get_attribute("html", "data-theme")
        assert before_theme != after_theme
        if after_theme != "dark":
            page.click("#theme-toggle")
            page.wait_for_function("() => document.documentElement.dataset.theme === 'dark'")
        img_filter = page.locator('#useful-u1 .media-trigger img').first.evaluate("el => getComputedStyle(el).filter")
        assert "brightness(0.92)" in img_filter

        # View filter pills + auto-open quiet drawer
        page.click('[data-view-tab="quiet"]')
        assert page.is_hidden("#zone-useful")
        assert page.get_attribute("#quiet-details", "open") is not None

        page.click('[data-view-tab="all"]')
        assert page.is_visible("#cover")
        assert page.is_hidden("#zone-useful")
        assert page.is_hidden("#zone-fun")
        page.click('[data-view-tab="useful"]')

        # Lightbox open & Escape close
        page.locator(".media-trigger:visible").first.click()
        assert page.is_visible("#lightbox")
        page.keyboard.press("Escape")
        assert page.is_hidden("#lightbox")

        # Sub-category filter
        page.click('[data-useful-cat="notice_ddl"]')
        assert page.is_visible("#useful-u1")

        # Mobile width check (390x844): master-list hidden, tabs non-overlapping, zero horizontal overflow
        page.set_viewport_size({"width": 390, "height": 844})
        page.click('[data-view-tab="quiet"]')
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
        overflow = page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth")
        assert overflow is False

        browser.close()

    assert console_errors == []
    assert page_errors == []


def test_multi_image_grid_and_nested_forward_playwright(tmp_path: Path) -> None:
    sync_pw = pytest.importorskip("playwright.sync_api")
    paths = _make_sample_paths(tmp_path)
    digest_date = "2026-12-16"
    assets_dir = paths.assets_dir_for(digest_date)
    assets_dir.mkdir(parents=True, exist_ok=True)
    png_paths: list[Path] = []
    media_map: dict[str, ResolvedMedia] = {}
    for idx in range(4):
        p = assets_dir / f"grid_{idx}.png"
        Image.new("RGB", (120, 90), color=(40 * idx + 20, 110, 190)).save(p, format="PNG")
        png_paths.append(p)
        mid = f"grid_{idx}"
        media_map[mid] = ResolvedMedia(
            media_id=mid,
            kind=MediaKind.IMAGE,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            detected_format="png",
            byte_size=p.stat().st_size,
            asset_rel_path=f"assets/{digest_date}/{p.name}",
            asset_abs_path=str(p),
        )

    now = datetime(2026, 12, 16, 21, 0, tzinfo=SHANGHAI_TZ)
    digest = DailyDigest(
        digest_date=digest_date,
        generated_at=now,
        window_start=now - timedelta(hours=24),
        window_end=now,
        mode="ai_full",
        fun_entries=[
            FunEntry(
                entry_id="f_multi",
                title="四连图整活现场",
                summary="群友一次发了四张配图。",
                category=FunCategory.MEME_COMBO,
                chat_id="100000007",
                chat_name="测试闲聊群",
                timestamp_range="14:00",
                media_ids=[f"grid_{i}" for i in range(4)],
                quote_turns=[
                    QuoteTurn(
                        sender="哗啦啦",
                        text="四连图来了",
                        timestamp="14:00",
                        media_ids=[f"grid_{i}" for i in range(4)],
                    )
                ],
            )
        ],
        shared_chats=[
            ForwardedChat(
                chat_id="100000007",
                chat_name="测试闲聊群",
                shared_by="嘎嘎",
                timestamp="12-16 21:38",
                expanded=True,
                total=2,
                lines=[
                    ForwardLine(
                        sender="羽",
                        text="",
                        timestamp="12-16 21:30",
                        nested_title="内层群聊记录",
                        nested_total=57,
                        nested_expanded=False,
                        nested_lines=[
                            ForwardLine(sender="凌波城黎明", text="医院来了对小夫妻"),
                            ForwardLine(sender="凌波城黎明", text="查了半天笑死人"),
                        ],
                    ),
                    ForwardLine(sender="牢大飞侠", text="两人学历可能不会太高", timestamp="12-16 21:31"),
                ],
            )
        ],
        media_map=media_map,
    )

    html_res = render_html_digest(digest, paths)
    md_text = render_markdown_digest(digest, paths).dated_path.read_text(encoding="utf-8")
    assert "内层群聊记录" in md_text and "医院来了对小夫妻" in md_text

    console_errors: list[str] = []
    page_errors: list[str] = []
    with sync_pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover
            pytest.skip(f"Headless Chromium unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1280, "height": 850}, reduced_motion="reduce")
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(html_res.latest_path.resolve().as_uri(), wait_until="load")
        page.keyboard.press("Escape")
        page.locator("#court-curtain").wait_for(state="hidden")

        page.click('[data-view-tab="fun"]')
        grid = page.locator('#fun-f_multi .chat-photos.is-grid[data-count="4"]')
        assert grid.is_visible()
        imgs = grid.locator("img").evaluate_all(
            "els => els.map(el => ({complete: el.complete, w: el.naturalWidth}))"
        )
        assert len(imgs) == 4 and all(item["complete"] and item["w"] > 0 for item in imgs)

        # Lightbox cycles through all 4 grid images
        grid.locator(".media-trigger").first.click()
        assert page.is_visible("#lightbox")
        assert "1 / 4" in page.locator("#lb-caption").inner_text()
        page.click("#lb-next")
        assert "2 / 4" in page.locator("#lb-caption").inner_text()
        page.keyboard.press("Escape")
        assert page.is_hidden("#lightbox")

        # Nested forward card inside share-item: collapsed preview -> expand without closing outer details
        page.click('[data-focus="share"]')
        assert page.is_visible(".share-item")
        page.locator(".share-item > summary").first.click()
        assert page.locator(".share-item").first.evaluate("el => el.open") is True
        nf = page.locator(".share-item .nested-forward").first
        assert nf.is_visible()
        assert nf.evaluate("el => el.open") is False
        assert nf.locator(".nf-preview").is_visible()
        nf.locator(":scope > summary").click()
        assert nf.evaluate("el => el.open") is True
        assert page.locator(".share-item").first.evaluate("el => el.open") is True
        assert "医院来了对小夫妻" in nf.locator(".nf-thread").inner_text()

        # Works inside #chat-window pop-out and zero horizontal overflow on desktop & mobile
        page.locator(".share-item .chat-pop").first.click()
        assert page.is_visible("#chat-window")
        assert page.locator("#chat-window .thread").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        page.click("#chat-window .chat-close")
        assert page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")

        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("() => document.documentElement.scrollWidth <= document.documentElement.clientWidth")
        browser.close()

    assert console_errors == []
    assert page_errors == []

