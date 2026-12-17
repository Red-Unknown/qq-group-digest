"""A digest entry must be traceable to the right discussion, even when AI misses a notice."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from qq_digest.ai import synthesize_digest_detailed
from qq_digest.config import load_settings
from qq_digest.models import FileRef, GroupConfig, GroupProfile, LinkRef, NormalizedMessage, SHANGHAI_TZ
from qq_digest.paths import DEFAULT_PROJECT_ROOT
from qq_digest.pipeline import prefilter_messages, segment_threads

GROUP = GroupConfig(chat_id="101", name="课程群", profile=GroupProfile.STUDY_NOTICE)
DAY = datetime(2026, 12, 15, tzinfo=SHANGHAI_TZ)
ITEM = {"thread_id": "101-t001", "chat_id": "101", "importance": "important"}


def msg(mid, text, hour=10, **kwargs):
    return NormalizedMessage(
        chat_id=GROUP.chat_id, chat_name=GROUP.name, profile=GROUP.profile,
        message_id=mid, timestamp=DAY.replace(hour=hour),
        sender_name=kwargs.pop("sender_name", "助教"), text=text, **kwargs,
    )


def summarize(
    messages,
    response=None,
    *,
    limit=40,
    prompts=None,
    errors=None,
    skip_self_participated=True,
):
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    settings.ai.max_threads_per_group = limit
    pf = prefilter_messages(messages, GROUP)

    def complete(system, prompt):
        if prompts is not None:
            prompts.append((system, prompt))
        return SimpleNamespace(provider_used="fixture", data=response)

    return synthesize_digest_detailed(
        digest_date="2026-12-15", window_start=DAY, window_end=DAY.replace(hour=23, minute=59),
        groups=[GROUP], prefilter_results={"101": pf},
        threads_by_group={"101": segment_threads(pf.kept_messages, GROUP, settings.pipeline)},
        media_map={}, vlm_annotations={}, settings=settings, no_ai=response is None, group_errors=errors,
        ai_client=SimpleNamespace(has_text_provider=lambda: True, complete_text_json=complete),
        skip_self_participated=skip_self_participated,
    ).digest


def test_topics_in_one_thread_get_only_their_own_quotes_links_and_files():
    messages = [
        msg("a", "请看第一讲课件", files=[FileRef(file_name="第一讲.pdf")]),
        msg("b", "明晚 23:59 前提交报告", links=[LinkRef(url="https://example.edu/form")]),
    ]
    prompts = []
    digest = summarize(messages, {"useful": [
        dict(ITEM, title="课件上传", summary="第一讲课件已上传", source_lines=[1]),
        dict(ITEM, title="报告提交", summary="请在表单提交报告", source_lines=[2, 2],
             deadline_text="下周一 10:00", action_items="错误格式"),
    ], "fun": []}, prompts=prompts)
    assert "source_lines" in prompts[0][0] and "[L2]" in prompts[0][1]
    by_name = {e.title: e for e in digest.useful_entries}
    assert set(by_name) == {"课件上传", "报告提交"}
    slide, report = by_name["课件上传"], by_name["报告提交"]
    assert slide.source_message_ids == ["a"] and not slide.links
    assert report.source_message_ids == ["b"] and not report.files
    assert len(slide.quote_turns) == len(report.quote_turns) == 1
    assert report.links[0].url.endswith("/form")
    assert report.deadline_text == "明晚 23:59" and not report.action_items
    # Put the due report first, then use the second feature for a distinct recommendation.
    assert digest.useful_entries[0] == report
    assert slide.entry_id == digest.highlights.top_useful_entry_id


@pytest.mark.parametrize("invalid", [
    {"chat_id": "202"}, {"source_lines": [99]}, {"source_lines": [0, 1]},
    {"source_lines": [True]}, {"source_lines": []}, {"source_lines": "1"},
])
def test_wrong_chat_or_bad_line_is_not_a_license_to_quote_other_messages(invalid):
    item = {**ITEM, "title": "错误归属", **invalid}
    digest = summarize(
        [msg("n", "通知：实验课调课至周四", is_at_all=True)],
        {"useful": [item], "fun": [item]},
    )
    assert not digest.fun_entries
    assert [e.source_message_ids for e in digest.useful_entries] == [["n"]]
    assert "错误归属" not in digest.useful_entries[0].title
    assert digest.highlights.urgent_notices


@pytest.mark.parametrize("response", [
    {}, {"useful": "invalid"}, {"useful": [], "fun": []}, {"useful": [None], "fun": []},
])
def test_empty_or_malformed_completion_and_budget_cannot_hide_important_messages(response):
    digest = summarize([
        msg("a", "明晚 20:00 前交实验报告", 9, is_at_all=True),
        msg("b", "资料上传", 13, files=[FileRef(file_name="实验要求.pdf")]),
        msg("c", "通知：明天停课", 16),
    ], response, limit=1)
    assert {m for e in digest.useful_entries for m in e.source_message_ids} == {"a", "b", "c"}
    assert sum(bool(e.files) for e in digest.useful_entries) == 1
    assert digest.mode != "ai_full" and digest.highlights.urgent_notices


def test_partial_ai_coverage_recovers_omitted_notice_without_duplicate_file():
    messages = [
        msg("a", "课程资料", files=[FileRef(file_name="课件.pdf")]),
        msg("b", "考试地点改为教一 302", is_at_all=True),
    ]
    item = dict(ITEM, title="学习资料", summary="课件已上传", source_lines=[1])
    digest = summarize(messages, {"useful": [item], "fun": []})
    assert sorted(e.source_message_ids for e in digest.useful_entries) == [["a"], ["b"]]
    assert digest.useful_entries[0].importance.value == "urgent"
    assert "教一" in digest.highlights.urgent_notices[0]
    assert digest.mode == "ai_partial_fallback"


def test_same_title_different_sessions_and_deadlines_are_not_duplicates():
    messages = [msg("a", "周五前提交报告", 9), msg("b", "周六前提交代码", 17)]
    response = {"useful": [
        dict(ITEM, thread_id=f"101-t00{i}", title="提交提醒", summary=m.text, source_lines=[1])
        for i, m in enumerate(messages, 1)
    ], "fun": []}
    digest = summarize(messages, response)
    assert {e.deadline_text for e in digest.useful_entries} == {"周五", "周六"}
    assert len(digest.highlights.urgent_notices) == 2


@pytest.mark.parametrize(("text", "expected"), [
    ("今天课程主要介绍进程同步，课件已更新", None),
    ("本周五下午 3 点在教一上课", None),
    ("明天前往教学楼领取教材", None),
    ("已发布工具 v3.5.2 的使用说明", None),
    ("明天截止吗？还没确定", None),
    ("原定周五截止已取消，请等待新通知", None),
    ("今天答疑，作业截止时间为 12 月 20 日 22:00。", "12 月 20 日 22:00"),
    ("请在本周五下午 3 点前提交实验报告", "本周五下午 3 点"),
    ("报告最晚明晚23:59提交", "明晚23:59"),
    ("报名截止：2026-12-20 18:00", "2026-12-20 18:00"),
    ("交报告截止到12/20 18:00", "12/20 18:00"),
])
def test_deadlines_need_an_explicit_due_context_in_both_modes(text, expected):
    message = msg("a", text, is_at_all=True)
    item = dict(ITEM, title="课程消息", summary="请查看原文", deadline_text="无依据的时间")
    for response in (None, {"useful": [item], "fun": []}):
        digest = summarize([message], response)
        assert digest.useful_entries[0].deadline_text == expected


def test_ambiguous_thread_and_invented_time_must_not_be_published_as_fact():
    messages = [msg("a", "周五前交报告", 9), msg("b", "周六前交代码", 17)]
    digest = summarize(messages, {"useful": [
        dict(ITEM, thread_id="bad", title="错配的资料", summary="不明归属"),
        dict(ITEM, title="报告下周一截止", summary="下周一 15:30 截止。", source_lines=[1]),
    ], "fun": []})
    assert all("错配" not in e.title and "15:30" not in e.summary for e in digest.useful_entries)
    assert len(digest.useful_entries) == 2


def test_no_ai_leads_with_notice_after_chat_and_does_not_repeat_file_name():
    messages = [msg(str(i), f"先聊会无关话题{i}") for i in range(6)] + [
        msg("z", "调课到周三 [文件: 新安排.pdf]", is_at_all=True, files=[FileRef(file_name="新安排.pdf")]),
    ]
    entry = summarize(messages).useful_entries[0]
    assert "调课" in entry.title and "调课" in entry.summary
    assert entry.summary.count("新安排.pdf") == 1
    assert sum("调课" in t.text for t in entry.quote_turns) == 1


@pytest.mark.parametrize(("original", "false_summary"), [
    ("明天 15:00 开始上课，教室不变", "作业明天 15:00 截止"),
    ("今晚 19:00 截止", "请在 9:00 前提交"),
    ("周五截止。以上截止时间作废，具体时间另行通知。", "周五截止"),
])
def test_reference_to_a_real_time_cannot_turn_it_into_an_invented_deadline(original, false_summary):
    message = msg("a", original, is_at_all=True)
    item = dict(ITEM, title="项目变更", summary=false_summary, source_lines=[1])
    digest = summarize([message], {"useful": [item], "fun": []})
    assert all(e.summary != false_summary for e in digest.useful_entries)
    assert digest.useful_entries[0].quote_turns[0].text == original
    assert digest.useful_entries[0].deadline_text == ("今晚 19:00" if "19:00" in original else None)


def test_ordinary_lesson_notes_are_neither_a_notice_nor_a_deadline():
    digest = summarize([msg("a", "今天上课主要介绍文件系统，复习时可以对照教材。")])
    assert digest.useful_entries and not digest.useful_entries[0].is_notice
    assert not digest.highlights.urgent_notices


def test_failed_group_prevents_an_unqualified_all_clear():
    digest = summarize([], errors={"101": "抓取不完整"})
    assert "抓取不完整" in digest.highlights.top_useful_takeaway
    assert "安心" not in digest.highlights.no_urgent_notice_message


def test_headline_can_abbreviate_the_day_without_losing_the_exact_time():
    original = msg("a", "请在明晚23:59前交作业。")
    item = dict(ITEM, title="作业明晚截止", summary="请在明晚 23:59 前提交。", source_lines=[1])
    digest = summarize([original], {"useful": [item], "fun": []})
    assert digest.mode == "ai_full"
    assert digest.useful_entries[0].title == "作业明晚截止"
    assert digest.useful_entries[0].deadline_text == "明晚23:59"


def test_skip_self_participated_and_unread_at_me_needs_reply():
    # 1) Pure self-shared file is suppressed when skip_self_participated=True,
    #    and deprioritized for top_useful when skip_self_participated=False.
    own_pdf = msg(
        "s1",
        "[文件: 数据库系统教程.pdf]",
        hour=10,
        sender_name="黛玉葬花",
        is_self=True,
        files=[FileRef(file_name="数据库系统教程.pdf")],
    )
    other_note = msg("o1", "老师上传了复习大纲链接，重点看第三章和第五章。", hour=15, sender_name="课代表")
    d_skip = summarize([own_pdf, other_note], None, skip_self_participated=True)
    assert all("s1" not in e.source_message_ids for e in d_skip.useful_entries)
    assert any("o1" in e.source_message_ids for e in d_skip.useful_entries)

    d_keep = summarize([own_pdf, other_note], None, skip_self_participated=False)
    own_entry = next(e for e in d_keep.useful_entries if "s1" in e.source_message_ids)
    other_entry = next(e for e in d_keep.useful_entries if "o1" in e.source_message_ids)
    assert own_entry.self_participated is True
    assert d_keep.highlights.top_useful_entry_id == other_entry.entry_id

    # 2) Unread @me sets mentions_me=True & needs_reply=True even if user spoke earlier!
    earlier_self = msg("u1", "我这边先把名单整理好发群里。", hour=9, sender_name="黛玉葬花", is_self=True)
    at_me = msg(
        "u2",
        "各位代表@黛玉葬花 看到后请在群里回复收到，周五 18:00 开会。",
        hour=9,
        sender_name="班长",
        mentions_me=True,
    ).model_copy(update={"timestamp": DAY.replace(hour=9, minute=5)})
    d_unread = summarize([earlier_self, at_me], None, skip_self_participated=True)
    assert len(d_unread.useful_entries) == 1
    assert d_unread.useful_entries[0].mentions_me is True
    assert d_unread.useful_entries[0].needs_reply is True

    # 3) If user already replied "收到" afterwards (even filler filtered by prefilter), needs_reply becomes False.
    self_ack = msg(
        "u3",
        "收到",
        hour=9,
        sender_name="黛玉葬花",
        is_self=True,
    ).model_copy(update={"timestamp": DAY.replace(hour=9, minute=10)})
    d_replied = summarize([at_me, self_ack], None, skip_self_participated=True)
    assert len(d_replied.useful_entries) == 1
    assert d_replied.useful_entries[0].mentions_me is True
    assert d_replied.useful_entries[0].needs_reply is False

    # 4) Self-participated thread followed by a later urgent/deadline reversal MUST NOT be skipped.
    reversal = msg(
        "r2",
        "注意：实验报告改为明晚 20:00 截止，大家别错过。",
        hour=9,
        sender_name="助教",
    ).model_copy(update={"timestamp": DAY.replace(hour=9, minute=12)})
    d_rev = summarize([earlier_self, reversal], None, skip_self_participated=True)
    assert len(d_rev.useful_entries) == 1
    assert d_rev.useful_entries[0].deadline_text == "明晚 20:00"


def test_split_date_and_due_clock_grounds_ai_summary_and_fallback_never_chops_tokens():
    notice_text = (
        "各位代表大家好！关于12月18日（本周五）2026年度优秀院会评选大会的时间与地点已正式确定，请大家留意以下最新调整：\n"
        "1️⃣ 时间提前：因近期天气原因，大会开始时间由原定的 18:30 提前至 18:00。请各位代表提前 15 分钟（即 17:45 前）到场落座。\n"
        "2️⃣ 具体地点：江宁校区 厚学楼 208。\n"
        "请各位代表@黛玉葬花 看到后在群里回复一下收到，辛苦大家啦！"
    )
    m = msg("n1", notice_text, hour=14, sender_name="samedi", mentions_me=True)

    # (a) AI combining source date ("12月18日") + grounded due clock ("17:45") must NOT be rejected!
    ai_item = dict(
        ITEM,
        title="院会评选大会提前至 18:00（厚学楼 208）",
        summary="12月18日 17:45前到江宁校区厚学楼 208 落座，大会改为 18:00 开始，请回复收到。",
        source_lines=[1],
    )
    d_ai = summarize([m], {"useful": [ai_item], "fun": []})
    assert d_ai.mode == "ai_full"
    assert len(d_ai.useful_entries) == 1
    assert d_ai.useful_entries[0].title == ai_item["title"]
    assert d_ai.useful_entries[0].deadline_text == "17:45"
    assert d_ai.useful_entries[0].needs_reply is True

    # (b) Deterministic fallback must NOT chop "2026" -> "202" or cut off key time/location details!
    d_fb = summarize([m], None)
    assert len(d_fb.useful_entries) == 1
    fb_entry = d_fb.useful_entries[0]
    assert "2026" in fb_entry.title and not fb_entry.title.endswith("202")
    assert "18:00" in fb_entry.summary and "17:45" in fb_entry.summary and "厚学楼 208" in fb_entry.summary

