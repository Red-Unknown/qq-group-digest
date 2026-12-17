"""The reader should get a few comprehensible stories, not a reseller's status feed."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from qq_digest.ai import synthesize_digest_detailed
from qq_digest.config import load_settings
from qq_digest.feedback import ReadingPreferences
from qq_digest.ingest.forwards import expand_shared_chats, shared_chat_cards
from qq_digest.ingest.normalize import normalize_qce_message, normalize_qqdata_message
from qq_digest.ingest.qce_client import QceApiError
from qq_digest.models import (
    ForwardedChat, ForwardLine, FunCategory, FunEntry, GroupConfig, MediaRef, NormalizedMessage,
    QuoteTurn, ResolvedMedia, SHANGHAI_TZ, UsefulEntry, VlmAnnotation,
)
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths
from qq_digest.pipeline import prefilter_messages, segment_threads, select_global_candidate_media
from qq_digest.pipeline.editorial import curate_fun, curate_useful, tech_signal
from qq_digest.render import render_html_digest, render_markdown_digest

TECH = GroupConfig(chat_id="10", name="产品售后群", profile="tech_curated")
SOCIAL = GroupConfig(chat_id="20", name="晚自习搭子", profile="fun_social")
CLASS = GroupConfig(chat_id="30", name="课程群", profile="study_notice")
NOW = datetime(2026, 12, 16, 12, tzinfo=SHANGHAI_TZ)
KEEP = ["Deepseek-V4.1-Flash 限时免费及 1M 上下文支持", "OpenAI 合并 ChatGPT 聊天与工作模式"]
DROP = ["Codex A 组 503 及 429 报错排查方案", "平台拥挤降级说明及官网访问故障处理", "OpenAI 官方状态页报错监控"]


def message(n, text, group=SOCIAL, **kwargs):
    return NormalizedMessage(
        message_id="id" + str(n), msg_seq=n, timestamp=NOW + timedelta(seconds=n), text=text,
        chat_id=group.chat_id, chat_name=group.name, profile=group.profile,
        sender_name=kwargs.pop("sender_name", "甲" if n % 2 else "乙"), **kwargs,
    )


def digest_for(
    messages,
    output=None,
    *,
    group=SOCIAL,
    photos=None,
    annotations=None,
    skip_self_participated=True,
    block_carpool_ads=True,
    custom_mute_keywords=(),
):
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    pf = prefilter_messages(
        messages,
        group,
        block_carpool_ads=block_carpool_ads,
        custom_mute_keywords=custom_mute_keywords,
    )
    return synthesize_digest_detailed(
        digest_date=NOW.date().isoformat(), window_start=NOW, window_end=NOW + timedelta(hours=1),
        groups=[group], prefilter_results={group.chat_id: pf},
        threads_by_group={group.chat_id: segment_threads(pf.kept_messages, group, settings.pipeline)},
        media_map=photos or {}, vlm_annotations=annotations or {}, settings=settings, no_ai=output is None,
        ai_client=SimpleNamespace(has_text_provider=lambda: True,
                                  complete_text_json=lambda *_: SimpleNamespace(provider_used="fixture", data=output)),
        skip_self_participated=skip_self_participated,
        block_carpool_ads=block_carpool_ads,
        custom_mute_keywords=custom_mute_keywords,
    ).digest


@pytest.mark.parametrize("title", DROP + ["GPT 调用错误率已恢复正常", "VIP 分组异常，切换分组重试"])
def test_support_traffic_never_becomes_an_urgent_tech_highlight(title):
    assert tech_signal(title) < 0
    assert not prefilter_messages([message(1, title, TECH)], TECH).kept_messages
    contact = UsefulEntry(entry_id="1", title=title, summary=title, chat_id="10", chat_name=TECH.name,
                          category="notice_ddl", importance="urgent")
    assert not curate_useful([contact], {"10": TECH})
    # The scope is the topic and the technical profile, not the mere presence of a number.
    assert curate_useful([contact.model_copy(update={"chat_id": "30"})], {"30": CLASS})


@pytest.mark.parametrize("title", KEEP)
def test_product_news_from_the_very_same_support_group_remains_visible(title):
    messages = [message(i, s, TECH) for i, s in enumerate([*DROP, title], 1)]
    response = {"useful": [dict(thread_id="10-t001", chat_id="10", source_lines=[1], title=title,
                                summary=title, importance="urgent", category="notice_ddl")]}
    digest = digest_for(messages, response, group=TECH)
    assert [e.title for e in digest.useful_entries] == [title]
    assert digest.useful_entries[0].source_message_ids == ["id4"]
    assert digest.highlights.top_useful_entry_id and not digest.highlights.urgent_notices


def test_reply_sequence_restores_context_without_inserting_the_other_conversation():
    msgs = [
        message(1, "我梦见窗外地动山摇。", sender_name="阿鱼"),
        message(2, "无关的另一局游戏。", sender_name="旁人"),
        message(3, "@阿鱼 对不起，我翻了个身。", sender_name="小满", msg_type="reply", reply_to_seq=1,
                reply_to_id="different-id-in-qq", reply_sender="阿鱼", is_self=True),
        message(4, "原来是你！", sender_name="阿鱼", msg_type="reply", reply_to_id="id3", reply_to_seq=3),
    ]
    item = dict(thread_id="20-t001", chat_id="20", title="一场地震的真相", summary="梦醒后群友认领了震源。",
                source_lines=[3, 4], punchline="这不是任何人的原话")
    for output in (None, {"fun": [item]}):
        scene = digest_for(msgs, output, skip_self_participated=False).fun_entries[0]
        assert "id1" in scene.source_message_ids and "id2" not in scene.source_message_ids
        assert scene.quote_turns[1].reply_index == 0
        assert scene.quote_turns[1].reply_text == msgs[0].text
        assert scene.quote_turns[1].text == msgs[2].text and not scene.punchline


def test_long_uncited_or_low_value_chatter_cannot_become_a_six_line_story():
    messages = [message(n, "日常闲聊" + str(n)) for n in range(30)]
    digest = digest_for(messages, {"fun": [{"thread_id": "20-t001", "chat_id": "20", "title": "乱接六句"}]})
    assert not digest.fun_entries and not digest_for(messages).fun_entries


def test_do_not_resurrect_a_withdrawn_message_or_link_a_different_sender():
    for preview, sender in [("[原消息已被撤回]", "甲"), ("提到天气", "其他人")]:
        msgs = [message(1, "不能擅自补进来的那句话"), message(2, "我看到了", msg_type="reply",
                reply_to_seq=1, reply_sender=sender, reply_preview=preview), message(3, "是这样吗")]
        item = dict(thread_id="20-t001", chat_id="20", title="答疑", summary="围绕一则消息", source_lines=[2, 3])
        scene = digest_for(msgs, {"fun": [item]}).fun_entries[0]
        assert "id1" not in scene.source_message_ids
        assert scene.quote_turns[0].reply_index is None and scene.quote_turns[0].reply_text == preview


def test_repeated_protagonist_event_and_overlapping_evidence_do_not_fill_the_issue():
    def story(i, subject, topic):
        return FunEntry(entry_id=str(i), title=subject, summary=subject, topic=topic, chat_id="20", chat_name=SOCIAL.name,
                        source_message_ids=[str(i)], quote_turns=[QuoteTurn(sender="夜跑小白鲸", text="这是真事。")])
    candidates = [story(i, "小白鲸第" + str(i) + "次被调侃", "场景" + str(i)) for i in range(14)]
    candidates += [story(20, "沉睡的地震仪", "地震"), story(21, "翻了个身", "地震")]
    featured = curate_fun(candidates, {"20": SOCIAL}, {}, ReadingPreferences([]))
    assert len(featured) == 2
    assert sum("小白鲸" in e.title for e in featured) == 1 and any(e.topic == "地震" for e in featured)


def test_funny_photos_survive_empty_ai_output_while_reactions_and_duplicates_do_not():
    refs = ["fun", "copy", "reaction", "context", "gone", "low"]
    photos = {k: ResolvedMedia(media_id=k, sha256="fun" if k=="copy" else k, status="unavailable" if k=="gone" else "resolved") for k in refs}
    annotations = {k: VlmAnnotation(media_id=k, tag="reaction" if k=="reaction" else "funny_meme",
                   standalone=k!="context", title="校园猫占座", caption="猫咪在黑板旁指着点名册", confidence=.3 if k=="low" else .96) for k in refs}
    messages = [message(i, "", msg_type="image", media_refs=[MediaRef(media_id=k)]) for i,k in enumerate(refs,1)]
    for output in (None, {"useful": [], "fun": []}):
        digest = digest_for(messages, output, photos=photos, annotations=annotations)
        assert len(digest.fun_entries) == 1
        scene = digest.fun_entries[0]
        assert scene.category == FunCategory.PICTURE and scene.media_ids == ["fun"]
        assert scene.source_message_ids == ["id1"] and scene.quote_turns[0].media_ids == ["fun"]
        assert digest.highlights.top_fun_media_id == "fun"


def test_school_material_stays_first_without_using_every_remaining_slot_for_support_groups():
    def candidates(group, count):
        return prefilter_messages([message(i, "", group, media_refs=[MediaRef(media_id=f"{group.chat_id}-{i}")])
                                  for i in range(count)], group)
    result = select_global_candidate_media([candidates(TECH, 6), candidates(SOCIAL, 2), candidates(CLASS,1)], max_images=3)
    assert [g for g,_ in result] == ["30", "10", "20"]


def test_forward_previews_come_from_actual_xml_ark_and_qqdata_lines():
    xml = "<msg><title>群聊的聊天记录</title>" + "".join(f"<title>甲: 对话{i}</title>" for i in range(6)) + "<summary>查看9条转发消息</summary></msg>"
    ark = {"app": "com.tencent.multimsg", "meta": {"detail": {
        "news": [{"text":"乙：还在吗"}, {"text":"甲：在的"}], "summary":"查看6条转发消息"}}}
    xml_msg, ark_msg = [normalize_qce_message({"msgId":str(i),"msgTime":int(NOW.timestamp()),"elements":[elem]},SOCIAL)
                        for i,elem in enumerate([{"multiForwardMsgElement":{"xmlContent":xml}},
                                                {"arkElement":{"bytesData":json.dumps(ark)}}],1)]
    assert len(xml_msg.forward_lines)==6 and xml_msg.forward_total==9
    assert ark_msg.msg_type=="forward" and ark_msg.forward_lines[1].text=="在的"
    backup=normalize_qqdata_message({"message_id":"x","timestamp":NOW.isoformat(),"type":"forward",
                                    "text":"甲: 转发了 | 乙: 好的"}, SOCIAL)
    assert len(backup.forward_lines)==2
    assert not any(c.expanded for c in shared_chat_cards([xml_msg,ark_msg,backup]))


def test_shared_history_cannot_absorb_other_messages_and_falls_back_to_preview():
    m = message(1,"[合并转发]",msg_type="forward",forward_summary="甲: 一句预览")
    def exported(mid, text):
        return {"id":mid,"content":{"elements":[{"type":"forward","data":{"messageCount":3,"messages":[
            {"sender":{"name":"甲"},"content":{"text":text}},
            {"sender":{"name":"乙"},"recalled":True,"content":{"text":"撤回消息"}},
            {"sender":{"name":"丙"},"content":{"elements":[{"type":"forward","data":{}}],"text":"不展开更深一层"}},
        ]}}]}}
    def export(*a,**kw):
        assert a[-1] is None and a[0]==SOCIAL.chat_id
        return SimpleNamespace(messages=[exported("other","另一条转发"),exported(m.message_id,"实际第一行")])
    failed=m.model_copy(deep=True)
    client=SimpleNamespace(export_media_for_window=export)
    assert expand_shared_chats([m],client)==1 and expand_shared_chats([m],client)==0
    assert [line.text for line in m.forward_lines]==["实际第一行","[嵌套聊天记录]"]
    assert m.forward_expanded and m.forward_total==3
    def fail(*a,**kw):
        raise QceApiError("unavailable")
    assert expand_shared_chats([failed],SimpleNamespace(export_media_for_window=fail))==0
    assert shared_chat_cards([failed])[0].lines[0].text=="一句预览"


def test_screenshot_only_product_update_is_recovered_when_chat_model_drops_it():
    msg = message(1, "", TECH, media_refs=[MediaRef(media_id="release")], msg_type="image")
    entry = digest_for([msg], {"useful": [], "fun": []}, group=TECH, photos={
        "release": ResolvedMedia(media_id="release", status="resolved", sha256="update"),
    }, annotations={
        "release": VlmAnnotation(media_id="release", tag="useful_info", confidence=.95,
                                 caption=KEEP[1], ocr_text=KEEP[1]),
    })
    assert len(entry.useful_entries) == 1 and entry.useful_entries[0].media_ids == ["release"]
    assert entry.useful_entries[0].source_message_ids == ["id1"] and not entry.highlights.urgent_notices
    assert entry.highlights.top_useful_entry_id == entry.useful_entries[0].entry_id


def test_chat_view_uses_separate_quotes_and_local_avatars_in_both_sizes(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    paths=DigestPaths(tmp_path/"project",tmp_path/"runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT/"templates",paths.templates_dir)
    lines = [
        message(1, "毕业照怎么站？", sender_name="阿鱼"),
        message(2, "我带上四年没缺过勤的电脑。", sender_name="木木"),
        message(3, "@木木 那就请它站到讲台上。", sender_name="阿鱼", is_self=True,
                reply_sender="木木",reply_to_seq=2,reply_to_id="wrong",msg_type="reply"),
    ]
    item = dict(thread_id="20-t001", chat_id="20", source_lines=[1,2,3], title="给电脑排座次",summary="四年的好同学")
    digest=digest_for(lines, {"fun":[item]}, skip_self_participated=False)
    digest.shared_chats=[ForwardedChat(
        chat_id="20",chat_name=SOCIAL.name,shared_by="小路",timestamp="12-16 12:30",expanded=True,total=3,
        lines=[ForwardLine(sender="一个很长的名字"*6,text="萤火虫 <img src=x>"),ForwardLine(sender="乙",text="[图片]"),
               ForwardLine(sender="乙",text="[图片]")],
    )]
    target=render_html_digest(digest,paths).dated_path
    md=render_markdown_digest(digest,paths).dated_path.read_text("utf8")
    assert "引用 木木" in md and "群友分享的聊天记录" in md and "<img src=x>" not in md
    with pw.sync_playwright() as p:
        b=p.chromium.launch()
        page=b.new_page(viewport={"width":1280,"height":850},reduced_motion="reduce")
        page.set_default_timeout(5500)
        errors=[]
        page.on("pageerror",lambda err:errors.append(str(err)))
        page.goto(target.as_uri())
        page.click('[data-view-tab="fun"]')
        if not page.locator('.quote-drawer').first.evaluate('el => el.open'):
            page.click('.quote-drawer summary')
        avatars = page.locator(".chat-avatar:visible").evaluate_all("els=>els.map(e=>getComputedStyle(e).backgroundPosition)")
        assert len(avatars)==3 and avatars[0]==avatars[2] and avatars[0]!=avatars[1]
        assert page.locator(".mine .bubble").inner_text()=="那就请它站到讲台上。"
        assert page.locator(".mine .reply-ref").get_attribute("data-parent")=="1"
        assert page.locator(".mine .bubble").bounding_box()["x"]>page.locator(".quote-drawer .bubble").first.bounding_box()["x"]
        page.click(".quote-drawer .chat-pop")
        page.click("#chat-window .reply-ref")
        assert page.locator("#chat-window .located .bubble").inner_text()==lines[1].text
        page.keyboard.press("Escape")
        page.wait_for_selector("#chat-window",state="hidden")
        page.click('[data-focus="share"]')
        assert page.is_visible(".share-item") and not page.is_visible(".fun-card")
        page.fill("#search","萤火虫")
        assert page.is_visible(".share-item .thread") and not page.is_visible("#no-matches")
        assert not page.locator(".share-item img").count()
        assert "× 2" in page.locator(".share-item .chat-missing").inner_text()
        page.click(".share-item .chat-pop")
        assert page.locator("#chat-window .thread").evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        page.click("#chat-window .chat-close")
        page.click("#reset")
        assert page.is_visible(".fun-card") and not errors
        b.close()


def test_carpool_at_all_ads_are_blocked_in_tech_and_fun_while_study_at_all_survives():
    spam_samples = [
        "@全体成员 https://wzyp.cn/item/ik57h9｜首车头车｜21点踢｜报1h智商",
        "@全体成员 https://wzyp.cn/item/zd5qka ｜二车过夜｜9点踢｜保半小时智商",
        "@全体成员 20号到期的母号 质保1h智商 发卡上车链接 拼车秒上",
    ]
    for group in (TECH, SOCIAL):
        msgs = [message(i, txt, group, is_at_all=True) for i, txt in enumerate(spam_samples, 1)]
        digest = digest_for(msgs, None, group=group)
        assert not digest.useful_entries
        assert not digest.fun_entries
        assert not digest.highlights.urgent_notices

    # Custom mute keyword also blocks non-study @all ads cleanly.
    muted_msg = message(9, "@全体成员 限时优惠独家内推渠道", TECH, is_at_all=True)
    digest_muted = digest_for([muted_msg], None, group=TECH, custom_mute_keywords=["独家内推"])
    assert not digest_muted.useful_entries

    # STUDY_NOTICE @all announcements must never be dropped by carpool filter.
    study_notice = message(10, "@全体成员 明晚 18:00 前提交数据库实验报告", CLASS, is_at_all=True)
    study_digest = digest_for([study_notice], None, group=CLASS)
    assert len(study_digest.useful_entries) == 1
    assert study_digest.useful_entries[0].is_notice is True

    # Reseller bulk account-pricing & 2x/5x Team tier chatter must be dropped in TECH_CURATED.
    reseller_msgs = [
        message(11, "十起38 百起30 千起25 万起20", TECH, sender_name="Black"),
        message(12, "现在资格号拉闸，涨了", TECH, sender_name="Black"),
        message(13, "只有5xteam才是周限", TECH, sender_name="Black"),
    ]
    reseller_ai = {
        "useful": [
            {
                "thread_id": "10-t001",
                "chat_id": "10",
                "source_lines": [1, 2],
                "title": "AI 账号价格普涨及供货现状",
                "summary": "卖家 Black 称资格号拉闸，Team 账号十起 38 元且无现货。",
                "category": "tech_tool",
                "importance": "important",
            },
            {
                "thread_id": "10-t001",
                "chat_id": "10",
                "source_lines": [3],
                "title": "2x Team 额度与时效确认",
                "summary": "仅 5x Team 版本提供周限长效服务。",
                "category": "tech_tool",
                "importance": "reference",
            },
        ],
        "fun": [],
    }
    assert not prefilter_messages(reseller_msgs, TECH, block_carpool_ads=True).kept_messages
    assert not curate_useful(
        [
            UsefulEntry(
                entry_id="r1",
                title="AI 账号价格普涨及供货现状",
                summary="群内卖家 Black 指出因资格号拉闸，Team 账号价格已上涨（十起 38 元）。",
                chat_id="10",
                chat_name=TECH.name,
            ),
            UsefulEntry(
                entry_id="r2",
                title="2x Team 额度与时效确认",
                summary="卖家强调仅 5x Team 版本提供周限长效服务。",
                chat_id="10",
                chat_name=TECH.name,
            ),
        ],
        {"10": TECH},
    )
    assert not digest_for(reseller_msgs, reseller_ai, group=TECH).useful_entries

    # Replies quoting a wzyp.cn carpool ad via reply_preview and 3rd-car/long-term carpool chatter are also dropped,
    # and TECH_CURATED chatter without @me never becomes NOTICE_DDL / is_notice in the school inbox.
    reply_carpool = message(
        14,
        "谁有5x长效车带母我包车",
        TECH,
        msg_type="reply",
        reply_preview="@全体成员 https://wzyp.cn/item/zd5qka｜二车｜自测ok｜不保降智",
        reply_sender="Black",
    )
    assert not prefilter_messages([reply_carpool], TECH, block_carpool_ads=True).kept_messages
    assert not digest_for([reply_carpool], None, group=TECH).useful_entries

    tech_urgent_chatter = message(15, "刚到10点就卖完了，刚刚还是库存少量，12-18到期", TECH)
    d_tech = digest_for([tech_urgent_chatter], None, group=TECH)
    assert all(not e.is_notice for e in d_tech.useful_entries)
    assert not d_tech.highlights.urgent_notices


def test_forwards_omit_media_only_shells_and_cap_curated_substantive_shares():
    media_shells = [
        message(1, "[合并转发]", SOCIAL, msg_type="forward",
                forward_summary="群聊的聊天记录 | 哗啦啦: [图片][图片][图片] | 查看18条转发消息"),
        message(2, "[合并转发]", SOCIAL, msg_type="forward",
                forward_summary="群聊的聊天记录 | 乙: [嵌套聊天记录] | 乙: [图片] | 查看2条转发消息"),
        message(3, "[合并转发]", SOCIAL, msg_type="forward",
                forward_summary="群聊的聊天记录 | 丙: 嗯 | 丙: 好 | 查看2条转发消息"),
    ]
    substantive = [
        message(10 + i, "[合并转发]", SOCIAL, msg_type="forward",
                forward_summary=f"群聊的聊天记录 | 甲: [图片] 讨论第{i}个开源工具实测体验 | 乙: 确实比旧版快不少 | 查看4条转发消息")
        for i in range(7)
    ]
    digest = digest_for([*media_shells, *substantive], {"useful": [], "fun": []}, group=SOCIAL)
    assert digest.stats["shares_omitted_media_only"] == 3
    assert len(digest.shared_chats) == 5
    for card in digest.shared_chats:
        assert all("[图片]" not in line.text for line in card.lines)
        assert any("开源工具实测体验" in line.text for line in card.lines)


def test_generic_reaction_stickers_are_demoted_and_top_fun_prefers_multi_turn_banter():
    photos = {
        "fish": ResolvedMedia(media_id="fish", sha256="fish", status="resolved"),
        "duck": ResolvedMedia(media_id="duck", sha256="duck", status="resolved"),
    }
    annotations = {
        "fish": VlmAnnotation(
            media_id="fish",
            tag="funny_meme",
            standalone=None,
            title="困成死鱼",
            caption="一个翻白眼张嘴的黄色表情包，配文‘困成死鱼’，表达极度疲惫或无语状态。",
            ocr_text="困成死鱼",
            confidence=0.95,
        ),
        "duck": VlmAnnotation(
            media_id="duck",
            tag="funny_meme",
            standalone=True,
            title="雪地鸭群列队出行",
            caption="雪地上用雪堆出一只大鸭子带领一群小鸭子的造型，富有童趣。",
            ocr_text="",
            confidence=0.95,
        ),
    }
    msgs = [
        message(1, "", msg_type="image", media_refs=[MediaRef(media_id="fish")]),
        message(2, "", msg_type="image", media_refs=[MediaRef(media_id="duck")]),
        message(3, "明天高数是不是要随堂测验啊？", sender_name="阿鱼"),
        message(4, "不是明天，是刚才那节课已经考完了。", sender_name="木木", msg_type="reply", reply_to_id="id3"),
    ]
    ai_out = {
        "useful": [],
        "fun": [
            {
                "thread_id": "20-t001",
                "chat_id": "20",
                "source_lines": [3, 4],
                "title": "随堂测验迟到一整节",
                "summary": "阿鱼问明天是不是要随堂测验，木木淡定回复刚才已经考完了。",
                "category": "banter",
                "punchline": "不是明天，是刚才那节课已经考完了。",
            }
        ],
    }
    digest = digest_for(msgs, ai_out, group=SOCIAL, photos=photos, annotations=annotations)
    titles = [e.title for e in digest.fun_entries]
    assert "困成死鱼" not in titles
    assert "雪地鸭群列队出行" in titles
    assert "随堂测验迟到一整节" in titles
    assert digest.highlights.top_fun_entry_id is not None
    top_fun = next(e for e in digest.fun_entries if e.entry_id == digest.highlights.top_fun_entry_id)
    assert top_fun.title == "随堂测验迟到一整节"
    assert len(top_fun.quote_turns) >= 2


def test_nested_forward_preview_expanded_and_multi_image_forward_parsing(tmp_path):
    from qq_digest.ai.synthesizer import hydrate_digest_sibling_media
    from qq_digest.media.resolver import MediaResolver
    from qq_digest.models import MediaStatus

    m_nested_preview = message(1, "[合并转发]", SOCIAL, msg_type="forward", forward_summary="羽: [聊天记录]")
    m_nested_expanded = message(2, "[合并转发]", SOCIAL, msg_type="forward", forward_summary="甲: [聊天记录]")
    m_multi_img_fwd = message(3, "[合并转发]", SOCIAL, msg_type="forward", forward_summary="祈楪辰: 时间管理大师")

    md5s = [f"{i:032x}" for i in range(1, 10)]
    nested_img_md5 = "a" * 32

    def export(chat_id, start_sec, end_sec, dest_dir, **kw):
        rows = [
            {
                    "id": m_nested_preview.message_id,
                    "content": {
                        "elements": [
                            {
                                "type": "forward",
                                "data": {
                                    "title": "群聊的聊天记录",
                                    "messageCount": 3,
                                    "messages": [
                                        {
                                            "sender": {"name": "羽"},
                                            "content": {
                                                "text": "[转发消息: 57条]\n  凌波城黎明: 医院来了对夫妻",
                                                "elements": [
                                                    {
                                                        "type": "forward",
                                                        "data": {
                                                            "title": "群聊的聊天记录",
                                                            "summary": "查看57条转发消息",
                                                            "preview": [
                                                                "凌波城黎明: 医院来了对夫妻",
                                                                "凌波城黎明: 查了半天发现搞笑的事",
                                                            ],
                                                            "messageCount": 57,
                                                            "messages": [],
                                                        },
                                                    }
                                                ],
                                            },
                                        },
                                        {"sender": {"name": "牢大飞侠"}, "content": {"text": "两人学历可能不会太高"}},
                                        {"sender": {"name": "乙"}, "content": {"elements": [{"type": "forward", "data": {}}]}},
                                    ],
                                },
                            }
                        ]
                    },
                },
                {
                    "id": m_nested_expanded.message_id,
                    "content": {
                        "elements": [
                            {
                                "type": "forward",
                                "data": {
                                    "title": "外层记录",
                                    "messageCount": 1,
                                    "messages": [
                                        {
                                            "sender": {"name": "甲"},
                                            "content": {
                                                "elements": [
                                                    {
                                                        "type": "forward",
                                                        "data": {
                                                            "title": "内层展开记录",
                                                            "messageCount": 1,
                                                            "messages": [
                                                                {
                                                                    "sender": {"name": "内层甲"},
                                                                    "content": {
                                                                        "elements": [
                                                                            {"type": "text", "data": {"text": "内层带图消息"}},
                                                                            {"type": "image", "data": {"md5": nested_img_md5, "filename": "nested.jpg"}},
                                                                        ]
                                                                    },
                                                                }
                                                            ],
                                                        },
                                                    }
                                                ]
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                },
                {
                    "id": m_multi_img_fwd.message_id,
                    "content": {
                        "elements": [
                            {
                                "type": "forward",
                                "data": {
                                    "title": "九图转发",
                                    "messageCount": 1,
                                    "messages": [
                                        {
                                            "sender": {"name": "祈楪辰"},
                                            "content": {
                                                "elements": [{"type": "text", "data": {"text": "时间管理大师"}}]
                                                + [{"type": "image", "data": {"md5": m_hex, "filename": f"{m_hex.upper()}.jpg"}} for m_hex in md5s]
                                            },
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                },
        ]
        return SimpleNamespace(messages=rows)

    client = SimpleNamespace(export_media_for_window=export)
    assert expand_shared_chats([m_nested_preview, m_nested_expanded, m_multi_img_fwd], client) == 3

    # 1. Nested preview & empty fallback
    assert len(m_nested_preview.forward_lines[0].nested_lines) == 2
    assert m_nested_preview.forward_lines[0].nested_total == 57
    assert m_nested_preview.forward_lines[0].nested_expanded is False
    assert m_nested_preview.forward_lines[0].text == ""
    assert m_nested_preview.forward_lines[2].text == "[嵌套聊天记录]"

    # 2. 2-level expanded nested forward with nested image ref (extracted via data["md5"])
    assert m_nested_expanded.forward_lines[0].nested_expanded is True
    assert m_nested_expanded.forward_lines[0].nested_lines[0].text == "内层带图消息[图片]"
    assert len(m_nested_expanded.forward_lines[0].nested_lines[0].media_ids) == 1
    assert any(r.md5 == nested_img_md5 for r in m_nested_expanded.media_refs)

    # 3. 9-image forward preserves all 9 MediaRefs (not capped at 3)
    assert len(m_multi_img_fwd.media_refs) == 9
    assert [r.md5 for r in m_multi_img_fwd.media_refs] == md5s

    # 4. Curate keeps nested preview even if outer lines only had nested card
    only_nested_msg = message(4, "[合并转发]", SOCIAL, msg_type="forward", forward_summary="羽: [聊天记录]")
    only_nested_msg.forward_lines = [m_nested_preview.forward_lines[0]]
    cards = shared_chat_cards([only_nested_msg])
    assert len(cards) == 1
    assert len(cards[0].lines[0].nested_lines) == 2

    # 5. Multi-image normal message: _standalone_pictures groups, _ground_ai_batch expands siblings,
    #    MediaResolver reuses MD5, and hydrate_digest_sibling_media hydrates skipped sibling images.
    from io import BytesIO
    from PIL import Image

    nt_data = tmp_path / "nt_data"
    ori = nt_data / "Pic" / "2026-12" / "Ori"
    ori.mkdir(parents=True, exist_ok=True)
    img_md5s = [f"{100 + i:032x}" for i in range(4)]
    for idx_i, hx in enumerate(img_md5s):
        buf = BytesIO()
        Image.new("RGB", (60, 60), (20 * idx_i, 80, 140)).save(buf, format="PNG")
        (ori / f"{hx}.jpg").write_bytes(buf.getvalue())

    multi_msg = message(
        10,
        "一刀一刀燃烧刀",
        SOCIAL,
        media_refs=[MediaRef(media_id=f"20_id10_{i}", md5=hx, file_name=f"{hx}.jpg") for i, hx in enumerate(img_md5s)],
    )
    multi_msg_dup = message(
        11,
        "同款图再发一次",
        SOCIAL,
        media_refs=[MediaRef(media_id="20_id11_0", md5=img_md5s[0], file_name=f"{img_md5s[0]}.jpg")],
    )
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    paths = DigestPaths(tmp_path / "proj", tmp_path / "rt")
    paths.ensure_runtime_dirs()

    with MediaResolver(settings, paths, qce_client=None, nt_data_root=nt_data) as resolver:
        initial_media = resolver.resolve_messages_media(
            [multi_msg, multi_msg_dup],
            "2026-12-16",
            selected_media_ids={"20_id10_0"},
        )
        assert initial_media["20_id10_0"].status == MediaStatus.RESOLVED
        # MD5 reuse: 20_id11_0 shares MD5 with 20_id10_0 so it resolves immediately without consuming budget
        assert initial_media["20_id11_0"].status == MediaStatus.RESOLVED
        assert initial_media["20_id10_1"].status == MediaStatus.SKIPPED

        anns = {
            "20_id10_0": VlmAnnotation(
                media_id="20_id10_0",
                tag="funny_meme",
                standalone=True,
                title="四连图整活",
                caption="群友连发四张整活图",
                confidence=0.95,
            )
        }
        digest = digest_for([multi_msg], {"useful": [], "fun": []}, group=SOCIAL, photos=initial_media, annotations=anns)
        assert len(digest.fun_entries) == 1
        assert digest.fun_entries[0].media_ids == ["20_id10_0"]

        # Hydrate remaining sibling refs (20_id10_1..3) without VLM
        extra_ids = {f"20_id10_{i}" for i in range(1, 4)}
        extra_media = resolver.resolve_messages_media(
            [multi_msg],
            "2026-12-16",
            selected_media_ids=extra_ids,
            existing_media=initial_media,
            max_images_override=40,
        )
        hydrate_digest_sibling_media(digest, {("20", multi_msg.message_id): multi_msg}, extra_media, anns)
        assert digest.fun_entries[0].media_ids == [f"20_id10_{i}" for i in range(4)]
        assert digest.fun_entries[0].quote_turns[0].media_ids == [f"20_id10_{i}" for i in range(4)]
        assert digest.media_map["20_id10_3"].status == MediaStatus.RESOLVED
