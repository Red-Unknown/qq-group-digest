# -*- coding: utf-8 -*-
"""Unit tests for prefiltering, threading, VLM normalization, AI failover, and synthesis."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

sys.dont_write_bytecode = True

from qq_digest.ai import (
    AiAllProvidersFailedError,
    AiClient,
    build_media_context,
    prepare_image_for_vlm,
    synthesize_digest_detailed,
    triage_media_with_vlm,
)
from qq_digest.config import AiProviderConfig, AiSettings, AppSettings, PipelineSettings
from qq_digest.models import (
    FileRef,
    GroupConfig,
    GroupProfile,
    LinkRef,
    MediaKind,
    MediaRef,
    MediaStatus,
    NormalizedMessage,
    ResolvedMedia,
    SHANGHAI_TZ,
    UsefulImportance,
)
from qq_digest.pipeline import (
    prefilter_messages,
    segment_threads,
    select_global_candidate_media,
)


def _ts(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 15, hour, minute, tzinfo=SHANGHAI_TZ)


def _make_settings() -> AppSettings:
    return AppSettings(
        ai=AiSettings(
            text_primary=AiProviderConfig(
                name="dashscope-qwen",
                base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                api_key_env="TEST_DASHSCOPE_KEY",
                model="qwen3.5-plus",
                temperature=0.2,
                extra_body={"enable_thinking": False},
            ),
            text_fallbacks=[
                AiProviderConfig(
                    name="deepseek",
                    base_url="https://api.deepseek.com/v1",
                    api_key_env="TEST_DEEPSEEK_KEY",
                    model="deepseek-flash",
                    temperature=0.2,
                ),
                AiProviderConfig(
                    name="moonshot-kimi",
                    base_url="https://api.moonshot.cn/v1",
                    api_key_env="TEST_KIMI_KEY",
                    model="kimi-k2.6",
                    temperature=None,
                ),
            ],
            vlm_primary=AiProviderConfig(
                name="dashscope-vlm",
                base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                api_key_env="TEST_DASHSCOPE_KEY",
                model="qwen3-vl-plus",
                temperature=0.1,
            ),
        )
    )


def _make_completion(content: str, tokens: int = 120) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(total_tokens=tokens),
    )


def test_prefilter_preserves_reply_anchors_and_study_substance() -> None:
    study_group = GroupConfig(
        chat_id="100000003",
        name="数据库系统原理",
        profile=GroupProfile.STUDY_NOTICE,
        mute_keywords=["[AI客服]"],
    )
    tech_group = GroupConfig(
        chat_id="100000001",
        name="测试售后群",
        profile=GroupProfile.TECH_CURATED,
        mute_keywords=["[AI客服]"],
    )

    msgs = [
        NormalizedMessage(
            message_id="m1",
            chat_id=study_group.chat_id,
            chat_name=study_group.name,
            profile=study_group.profile,
            timestamp=_ts(9, 0),
            sender_name="同学A",
            text="哈哈",  # Normally filler, MUST stay because m2 replies to it!
        ),
        NormalizedMessage(
            message_id="m2",
            chat_id=study_group.chat_id,
            chat_name=study_group.name,
            profile=study_group.profile,
            timestamp=_ts(9, 1),
            sender_name="课代表",
            msg_type="reply",
            reply_to_id="m1",
            text="实验三今晚 23:59 截止提交",
        ),
        NormalizedMessage(
            message_id="m3",
            chat_id=study_group.chat_id,
            chat_name=study_group.name,
            profile=study_group.profile,
            timestamp=_ts(9, 2),
            sender_name="同学B",
            text="收到",
        ),
        NormalizedMessage(
            message_id="m4",
            chat_id=study_group.chat_id,
            chat_name=study_group.name,
            profile=study_group.profile,
            timestamp=_ts(9, 3),
            sender_name="助教",
            text="203",  # Substantive digit/room token in study_notice!
        ),
        NormalizedMessage(
            message_id="m5",
            chat_id=study_group.chat_id,
            chat_name=study_group.name,
            profile=study_group.profile,
            timestamp=_ts(9, 4),
            sender_name="老师",
            is_at_all=True,
            text="收到",  # @all must NEVER be dropped even with short text
        ),
    ]
    res = prefilter_messages(msgs, study_group)
    kept_ids = [m.message_id for m in res.kept_messages]
    assert kept_ids == ["m1", "m2", "m4", "m5"]
    assert res.filtered_noise_count == 1

    tech_msgs = [
        NormalizedMessage(
            message_id="t1",
            chat_id=tech_group.chat_id,
            chat_name=tech_group.name,
            profile=tech_group.profile,
            timestamp=_ts(10, 0),
            sender_name="机器人",
            text="[AI客服] 您好请问有什么可以帮您",
        ),
        NormalizedMessage(
            message_id="t2",
            chat_id=tech_group.chat_id,
            chat_name=tech_group.name,
            profile=tech_group.profile,
            timestamp=_ts(10, 1),
            sender_name="群友",
            msg_type="image",
            media_refs=[MediaRef(media_id="sticker-1", kind=MediaKind.STICKER)],
        ),
        NormalizedMessage(
            message_id="t3",
            chat_id=tech_group.chat_id,
            chat_name=tech_group.name,
            profile=tech_group.profile,
            timestamp=_ts(10, 2),
            sender_name="大佬",
            msg_type="image",
            text="这是报错堆栈截图",
            media_refs=[MediaRef(media_id="img-1", kind=MediaKind.IMAGE)],
        ),
    ]
    tech_res = prefilter_messages(tech_msgs, tech_group)
    assert [m.message_id for m in tech_res.kept_messages] == ["t3"]
    assert tech_res.filtered_bot_count == 1
    assert tech_res.filtered_noise_count == 1
    assert [r.media_id for r in tech_res.candidate_media] == ["img-1"]

    global_picks = select_global_candidate_media([res, tech_res], max_images=10)
    assert global_picks == [(tech_group.chat_id, tech_res.candidate_media[0])]


def test_threader_reply_dag_and_adaptive_gap() -> None:
    study_group = GroupConfig(
        chat_id="g1", name="编译原理", profile=GroupProfile.STUDY_NOTICE
    )
    social_group = GroupConfig(
        chat_id="g2", name="测试闲聊群", profile=GroupProfile.FUN_SOCIAL
    )

    # 30-minute gap stays merged in study_notice (45m threshold) but splits in fun_social (20m)
    msgs = [
        NormalizedMessage(
            message_id="a1", chat_id="g1", chat_name="编译原理", profile=GroupProfile.STUDY_NOTICE,
            timestamp=_ts(10, 0), sender_name="老师", text="上午发了课件",
        ),
        NormalizedMessage(
            message_id="a2", chat_id="g1", chat_name="编译原理", profile=GroupProfile.STUDY_NOTICE,
            timestamp=_ts(10, 30), sender_name="同学", text="请问在哪下载",
        ),
        # 2 hours later, replies to a1 -> pulled into same thread since combined <= max_messages_per_thread
        NormalizedMessage(
            message_id="a3", chat_id="g1", chat_name="编译原理", profile=GroupProfile.STUDY_NOTICE,
            timestamp=_ts(12, 30), sender_name="助教", msg_type="reply", reply_to_id="a1", text="在群文件里",
        ),
    ]
    study_threads = segment_threads(msgs, study_group, PipelineSettings())
    assert len(study_threads) == 1
    assert [m.message_id for m in study_threads[0].messages] == ["a1", "a2", "a3"]
    assert study_threads[0].has_reply_chain is True

    social_msgs = [
        NormalizedMessage(
            message_id="s1", chat_id="g2", chat_name="测试闲聊群", profile=GroupProfile.FUN_SOCIAL,
            timestamp=_ts(10, 0), sender_name="甲", text="早饭吃啥",
        ),
        NormalizedMessage(
            message_id="s2", chat_id="g2", chat_name="测试闲聊群", profile=GroupProfile.FUN_SOCIAL,
            timestamp=_ts(10, 30), sender_name="乙", text="午饭吃啥",
        ),
    ]
    social_threads = segment_threads(social_msgs, social_group, PipelineSettings())
    assert len(social_threads) == 2


def test_vlm_gif_frame0_normalization_and_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gif_path = tmp_path / "meme.gif"
    frame0 = Image.new("RGBA", (2200, 1100), (255, 0, 0, 128))
    frame1 = Image.new("RGBA", (2200, 1100), (0, 255, 0, 255))
    frame0.save(gif_path, save_all=True, append_images=[frame1], loop=0)
    orig_bytes = gif_path.read_bytes()

    data_url = prepare_image_for_vlm(gif_path, max_edge=1024)
    assert data_url.startswith("data:image/jpeg;base64,")
    assert gif_path.read_bytes() == orig_bytes  # Original animated GIF stays untouched

    # Verify VLM call & SHA-256 caching
    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds-key")
    calls: list[dict[str, object]] = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return _make_completion('{"tag":"funny_meme","caption":"红色沙雕动图","ocr_text":"笑死","confidence":0.9}')

    def factory(provider, api_key):
        return SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))

    settings = _make_settings()
    client = AiClient(settings.ai, client_factory=factory, max_retries_per_provider=0)
    media_map = {
        "m1": ResolvedMedia(
            media_id="m1",
            kind=MediaKind.IMAGE,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            sha256="abc123",
            detected_format="gif",
            is_animated=True,
            byte_size=len(orig_bytes),
            asset_abs_path=str(gif_path),
        )
    }

    anns1, used1 = triage_media_with_vlm(
        media_map, client, state_dir=tmp_path, media_context={"m1": "群聊笑话"}, no_ai=False
    )
    assert anns1["m1"].tag == "funny_meme"
    assert anns1["m1"].caption == "红色沙雕动图"
    assert len(calls) == 1
    assert "dashscope-vlm" in used1

    # Second run with same sha256 hits vlm_cache.json with ZERO extra API calls
    anns2, _ = triage_media_with_vlm(media_map, client, state_dir=tmp_path, no_ai=False)
    assert anns2["m1"].tag == "funny_meme"
    assert len(calls) == 1


def test_ai_client_extra_body_and_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds")
    monkeypatch.setenv("TEST_DEEPSEEK_KEY", "dummy-dk")
    monkeypatch.setenv("TEST_KIMI_KEY", "dummy-km")

    seen_calls: list[tuple[str, dict[str, object]]] = []

    def factory(provider, api_key):
        class Completions:
            def create(self, **kwargs):
                seen_calls.append((provider.name, kwargs))
                if provider.name in ("dashscope-qwen", "deepseek"):
                    raise TimeoutError("simulated timeout")
                return _make_completion('```json\n{"ok": true}\n```', tokens=42)

        return SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    settings = _make_settings()
    client = AiClient(
        settings.ai,
        client_factory=factory,
        max_retries_per_provider=0,
        retry_backoff_seconds=0.0,
    )
    resp = client.complete_text_json("sys", "user")
    assert resp.data == {"ok": True}
    assert resp.provider_used == "moonshot-kimi/kimi-k2.6"

    # Verify DashScope got extra_body, DeepSeek did NOT, and Kimi omitted temperature=None
    assert seen_calls[0][1]["extra_body"] == {"enable_thinking": False}
    assert "extra_body" not in seen_calls[1][1]
    assert "temperature" not in seen_calls[2][1]

    # When all providers fail, raise AiAllProvidersFailedError without leaking secret values
    def always_fail(provider, api_key):
        class Completions:
            def create(self, **kwargs):
                raise RuntimeError("upstream 503")

        return SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    failing_client = AiClient(
        settings.ai, client_factory=always_fail, max_retries_per_provider=0, retry_backoff_seconds=0.0
    )
    with pytest.raises(AiAllProvidersFailedError) as exc_info:
        failing_client.complete_text_json("sys", "user")
    assert "dummy-ds" not in str(exc_info.value)
    assert "dummy-dk" not in str(exc_info.value)


def test_synthesizer_grounding_and_deterministic_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings()
    study_group = GroupConfig(chat_id="g1", name="算法设计与分析", profile=GroupProfile.STUDY_NOTICE)
    fun_group = GroupConfig(chat_id="g2", name="测试闲聊群", profile=GroupProfile.FUN_SOCIAL)
    quiet_group = GroupConfig(chat_id="g3", name="编译原理", profile=GroupProfile.STUDY_NOTICE)
    skip_group = GroupConfig(chat_id="g4", name="测试交易群", profile=GroupProfile.SKIP, enabled=False)
    groups = [study_group, fun_group, quiet_group, skip_group]

    m1 = NormalizedMessage(
        message_id="u-msg-1",
        chat_id="g1",
        chat_name="算法设计与分析",
        profile=GroupProfile.STUDY_NOTICE,
        timestamp=_ts(14, 0),
        sender_name="老师",
        is_at_all=True,
        text="本周五前提交实验二报告 https://course.example.com/lab2",
        files=[FileRef(file_name="Lab2.pdf", file_size=2048)],
        links=[LinkRef(url="https://course.example.com/lab2")],
    )
    m2 = NormalizedMessage(
        message_id="f-msg-1",
        chat_id="g2",
        chat_name="测试闲聊群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(15, 0),
        sender_name="阿强",
        text="写完代码发现少写个分号",
        media_refs=[MediaRef(media_id="meme-1", kind=MediaKind.IMAGE)],
    )
    m3 = NormalizedMessage(
        message_id="f-msg-2",
        chat_id="g2",
        chat_name="测试闲聊群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(15, 1),
        sender_name="阿珍",
        msg_type="reply",
        reply_to_id="f-msg-1",
        reply_preview="写完代码发现少写个分号",
        reply_sender="阿强",
        text="经典永流传",
    )

    pf1 = prefilter_messages([m1], study_group)
    pf2 = prefilter_messages([m2, m3], fun_group)
    pf3 = prefilter_messages([], quiet_group)
    threads = {
        "g1": segment_threads(pf1.kept_messages, study_group, settings.pipeline),
        "g2": segment_threads(pf2.kept_messages, fun_group, settings.pipeline),
    }

    fake_img = tmp_path / "meme.webp"
    Image.new("RGB", (100, 100), (10, 20, 30)).save(fake_img, format="WEBP")
    media_map = {
        "meme-1": ResolvedMedia(
            media_id="meme-1",
            kind=MediaKind.IMAGE,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            sha256="deadbeef",
            detected_format="webp",
            byte_size=fake_img.stat().st_size,
            asset_rel_path="assets/2026-12-15/deadbeef.webp",
            asset_abs_path=str(fake_img),
        )
    }

    ctx = build_media_context(threads)
    assert "meme-1" in ctx

    # 1) Deterministic fallback (--no-ai)
    fb_res = synthesize_digest_detailed(
        digest_date="2026-12-15",
        window_start=_ts(0, 0),
        window_end=_ts(23, 59),
        groups=groups,
        prefilter_results={"g1": pf1, "g2": pf2, "g3": pf3},
        threads_by_group=threads,
        media_map=media_map,
        vlm_annotations={},
        settings=settings,
        no_ai=True,
    )
    assert fb_res.digest.mode == "extractive_fallback"
    assert len(fb_res.digest.useful_entries) == 1
    assert fb_res.digest.useful_entries[0].importance == UsefulImportance.URGENT
    assert fb_res.digest.useful_entries[0].files[0].file_name == "Lab2.pdf"
    assert len(fb_res.digest.fun_entries) == 1
    assert fb_res.digest.fun_entries[0].media_ids == ["meme-1"]
    assert len(fb_res.digest.quiet_groups) == 4
    assert {q.chat_id: q.status_label for q in fb_res.digest.quiet_groups} == {
        "g1": "digested",
        "g2": "digested",
        "g3": "quiet",
        "g4": "skipped",
    }

    # 2) AI mode rejects hallucinated media_ids & preserves real files/quotes
    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds")

    def ai_factory(provider, api_key):
        class Completions:
            def create(self, **kwargs):
                return _make_completion(
                    json.dumps(
                        {
                            "useful": [
                                {
                                    "thread_id": "g1-t001",
                                    "chat_id": "g1",
                                    "title": "实验二周五截止",
                                    "summary": "请提交实验二报告并查看群文件 Lab2.pdf",
                                    "category": "course_resource",
                                    "importance": "urgent",
                                    "deadline_text": "本周五前",
                                    "media_ids": ["HALLUCINATED_ID"],
                                }
                            ],
                            "fun": [
                                {
                                    "thread_id": "g2-t001",
                                    "chat_id": "g2",
                                    "title": "少写分号名场面",
                                    "summary": "阿强代码忘写分号引发吐槽",
                                    "category": "meme_combo",
                                    "punchline": "经典永流传",
                                    "media_ids": ["meme-1", "FAKE_ID"],
                                }
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    ai_client = AiClient(settings.ai, client_factory=ai_factory, max_retries_per_provider=0)
    ai_res = synthesize_digest_detailed(
        digest_date="2026-12-15",
        window_start=_ts(0, 0),
        window_end=_ts(23, 59),
        groups=groups,
        prefilter_results={"g1": pf1, "g2": pf2, "g3": pf3},
        threads_by_group=threads,
        media_map=media_map,
        vlm_annotations={},
        settings=settings,
        ai_client=ai_client,
        no_ai=False,
    )
    assert ai_res.digest.mode == "ai_full"
    assert ai_res.ai_provider_used == "dashscope-qwen/qwen3.5-plus"
    assert ai_res.digest.useful_entries[0].media_ids == []
    assert ai_res.digest.useful_entries[0].files[0].file_name == "Lab2.pdf"
    assert ai_res.digest.fun_entries[0].media_ids == ["meme-1"]
    assert ai_res.digest.highlights.top_fun_media_id == "meme-1"


def test_threader_oversized_split_and_prefilter_echo_collapse() -> None:
    group = GroupConfig(chat_id="g5", name="AI交流群", profile=GroupProfile.TECH_CURATED)
    base = datetime(2026, 12, 15, 11, 0, tzinfo=SHANGHAI_TZ)

    # 4 consecutive identical spam lines should collapse to 2 kept + 2 filtered
    echo_msgs = [
        NormalizedMessage(
            message_id=f"e{i}",
            chat_id="g5",
            chat_name="AI交流群",
            profile=GroupProfile.TECH_CURATED,
            timestamp=base + timedelta(seconds=i * 10),
            sender_name=f"群友{i}",
            text="好家伙这也太离谱了",
        )
        for i in range(4)
    ]
    pf = prefilter_messages(echo_msgs, group)
    assert len(pf.kept_messages) == 2
    assert pf.filtered_noise_count == 2

    # 12-message burst with max_messages_per_thread=6 where msg[6] replies to msg[5]
    burst = [
        NormalizedMessage(
            message_id=f"b{i}",
            chat_id="g5",
            chat_name="AI交流群",
            profile=GroupProfile.TECH_CURATED,
            timestamp=base + timedelta(minutes=i),
            sender_name=f"u{i}",
            msg_type="reply" if i == 6 else "text",
            reply_to_id="b5" if i == 6 else None,
            text=f"技术讨论第{i}条",
        )
        for i in range(12)
    ]
    threads = segment_threads(
        burst,
        group,
        PipelineSettings(default_thread_gap_minutes=20, max_messages_per_thread=6),
    )
    assert len(threads) >= 2
    # b5 and b6 should stay in the same chunk instead of being cleaved apart
    b5_thread = next(t for t in threads if any(m.message_id == "b5" for m in t.messages))
    assert any(m.message_id == "b6" for m in b5_thread.messages)


def test_synthesizer_partial_fallback_and_missing_vlm_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings()
    g1 = GroupConfig(chat_id="g1", name="课程群", profile=GroupProfile.STUDY_NOTICE)
    g2 = GroupConfig(chat_id="g2", name="水群", profile=GroupProfile.FUN_SOCIAL)

    # Create 2 batches across g1 & g2 by setting huge char_count on g1's messages
    m1 = NormalizedMessage(
        message_id="m1",
        chat_id="g1",
        chat_name="课程群",
        profile=GroupProfile.STUDY_NOTICE,
        timestamp=_ts(9, 0),
        sender_name="老师",
        text="通知：" + ("复习要点" * 2600),
    )
    m2 = NormalizedMessage(
        message_id="m2",
        chat_id="g2",
        chat_name="水群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(10, 0),
        sender_name="甲",
        text="今天食堂不错",
        media_refs=[MediaRef(media_id="img2", kind=MediaKind.IMAGE)],
    )
    m3 = NormalizedMessage(
        message_id="m3",
        chat_id="g2",
        chat_name="水群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(10, 1),
        sender_name="乙",
        msg_type="reply",
        reply_to_id="m2",
        text="确实香",
    )

    pf1 = prefilter_messages([m1], g1)
    pf2 = prefilter_messages([m2, m3], g2)
    threads = {
        "g1": segment_threads(pf1.kept_messages, g1, settings.pipeline),
        "g2": segment_threads(pf2.kept_messages, g2, settings.pipeline),
    }

    img_path = tmp_path / "canteen.png"
    Image.new("RGB", (64, 64), (200, 180, 120)).save(img_path, format="PNG")
    media_map = {
        "img2": ResolvedMedia(
            media_id="img2",
            kind=MediaKind.IMAGE,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            sha256="canteen123",
            detected_format="png",
            byte_size=img_path.stat().st_size,
            asset_abs_path=str(img_path),
        )
    }

    # Missing VLM key gracefully returns tag="unprocessed"
    monkeypatch.delenv("TEST_DASHSCOPE_KEY", raising=False)
    monkeypatch.delenv("TEST_DEEPSEEK_KEY", raising=False)
    monkeypatch.delenv("TEST_KIMI_KEY", raising=False)
    no_key_client = AiClient(settings.ai, max_retries_per_provider=0, retry_backoff_seconds=0.0)
    anns, vlm_used = triage_media_with_vlm(media_map, no_key_client, state_dir=tmp_path)
    assert anns["img2"].tag == "unprocessed"
    assert vlm_used == ""

    # Batch 1 succeeds, Batch 2 fails -> ai_partial_fallback preserves both groups!
    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds")
    call_idx = {"n": 0}

    def partial_factory(provider, api_key):
        class Completions:
            def create(self, **kwargs):
                call_idx["n"] += 1
                if call_idx["n"] == 1:
                    return _make_completion(
                        json.dumps(
                            {
                                "useful": [
                                    {
                                        "thread_id": "g1-t001",
                                        "chat_id": "g1",
                                        "title": "课程复习要点通知",
                                        "summary": "老师发布了复习要点。",
                                        "category": "notice_ddl",
                                        "importance": "important",
                                    }
                                ],
                                "fun": [],
                            },
                            ensure_ascii=False,
                        )
                    )
                raise TimeoutError("batch 2 timeout")

        return SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    partial_client = AiClient(
        settings.ai, client_factory=partial_factory, max_retries_per_provider=0, retry_backoff_seconds=0.0
    )
    res = synthesize_digest_detailed(
        digest_date="2026-12-15",
        window_start=_ts(0, 0),
        window_end=_ts(23, 59),
        groups=[g1, g2],
        prefilter_results={"g1": pf1, "g2": pf2},
        threads_by_group=threads,
        media_map=media_map,
        vlm_annotations=anns,
        settings=settings,
        ai_client=partial_client,
        no_ai=False,
    )
    assert res.digest.mode == "ai_partial_fallback"
    assert len(res.digest.useful_entries) == 1
    assert len(res.digest.fun_entries) == 1
    assert res.digest.fun_entries[0].media_ids == ["img2"]


def test_synthesizer_excludes_skipped_media_and_emits_canonical_stats(tmp_path: Path) -> None:
    settings = _make_settings()
    g1 = GroupConfig(chat_id="g1", name="课程群", profile=GroupProfile.STUDY_NOTICE)
    g2 = GroupConfig(chat_id="g2", name="水群", profile=GroupProfile.FUN_SOCIAL)
    g3 = GroupConfig(chat_id="g3", name="跳过群", profile=GroupProfile.SKIP, enabled=False)

    m1 = NormalizedMessage(
        message_id="u1",
        chat_id="g1",
        chat_name="课程群",
        profile=GroupProfile.STUDY_NOTICE,
        timestamp=_ts(9, 0),
        sender_name="老师",
        is_at_all=True,
        text="作业今晚截止提交",
        media_refs=[
            MediaRef(media_id="skip-sticker", kind=MediaKind.STICKER),
            MediaRef(media_id="unavail-img", kind=MediaKind.IMAGE),
        ],
    )
    m2 = NormalizedMessage(
        message_id="f1",
        chat_id="g2",
        chat_name="水群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(10, 0),
        sender_name="甲",
        text="看这个表情包",
        media_refs=[MediaRef(media_id="skip-meme", kind=MediaKind.STICKER)],
    )
    m3 = NormalizedMessage(
        message_id="f2",
        chat_id="g2",
        chat_name="水群",
        profile=GroupProfile.FUN_SOCIAL,
        timestamp=_ts(10, 1),
        sender_name="乙",
        msg_type="reply",
        reply_to_id="f1",
        text="确实好笑",
    )

    pf1 = prefilter_messages([m1], g1)
    pf2 = prefilter_messages([m2, m3], g2)
    threads = {
        "g1": segment_threads(pf1.kept_messages, g1, settings.pipeline),
        "g2": segment_threads(pf2.kept_messages, g2, settings.pipeline),
    }
    media_map = {
        "skip-sticker": ResolvedMedia(
            media_id="skip-sticker",
            kind=MediaKind.STICKER,
            status=MediaStatus.SKIPPED,
            reason="未入选精选配图",
        ),
        "unavail-img": ResolvedMedia(
            media_id="unavail-img",
            kind=MediaKind.IMAGE,
            status=MediaStatus.UNAVAILABLE,
            reason="本地未缓存且导出失败",
        ),
        "skip-meme": ResolvedMedia(
            media_id="skip-meme",
            kind=MediaKind.STICKER,
            status=MediaStatus.SKIPPED,
            reason="未入选精选配图",
        ),
    }

    res = synthesize_digest_detailed(
        digest_date="2026-12-15",
        window_start=_ts(0, 0),
        window_end=_ts(23, 59),
        groups=[g1, g2, g3],
        prefilter_results={"g1": pf1, "g2": pf2},
        threads_by_group=threads,
        media_map=media_map,
        vlm_annotations={},
        settings=settings,
        no_ai=True,
    )
    # Canonical template stats keys must be populated accurately
    assert res.digest.stats["monitored_groups"] == 2
    assert res.digest.stats["active_groups"] == 2
    assert res.digest.stats["total_messages"] == 3
    assert res.digest.stats["images_resolved"] == 0
    assert res.digest.stats["images_unavailable"] == 1

    # SKIPPED media IDs must never appear on entries or quote turns; UNAVAILABLE may remain
    assert res.digest.useful_entries[0].media_ids == ["unavail-img"]
    assert all(
        "skip-sticker" not in turn.media_ids
        for turn in res.digest.useful_entries[0].quote_turns
    )
    assert res.digest.fun_entries[0].media_ids == []
    assert all(
        "skip-meme" not in turn.media_ids
        for turn in res.digest.fun_entries[0].quote_turns
    )


def test_synthesizer_deduplicates_ai_items_and_tightens_chat_id_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _make_settings()
    g1 = GroupConfig(chat_id="100000001", name="测试售后群", profile=GroupProfile.TECH_CURATED)

    # Two distinct time-gap threads in the same group
    m1 = NormalizedMessage(
        message_id="m-a1",
        chat_id="100000001",
        chat_name="测试售后群",
        profile=GroupProfile.TECH_CURATED,
        timestamp=_ts(10, 0),
        sender_name="甲",
        text="新版支持多长的上下文？",
    )
    m2 = NormalizedMessage(
        message_id="m-a2",
        chat_id="100000001",
        chat_name="测试售后群",
        profile=GroupProfile.TECH_CURATED,
        timestamp=_ts(10, 1),
        sender_name="乙",
        msg_type="reply",
        reply_to_id="m-a1",
        text="可以开启 1M 上下文了",
    )
    m3 = NormalizedMessage(
        message_id="m-b1",
        chat_id="100000001",
        chat_name="测试售后群",
        profile=GroupProfile.TECH_CURATED,
        timestamp=_ts(18, 24),
        sender_name="丙",
        text="这段到这里就该结束了",
    )
    m4 = NormalizedMessage(
        message_id="m-b2",
        chat_id="100000001",
        chat_name="测试售后群",
        profile=GroupProfile.TECH_CURATED,
        timestamp=_ts(19, 5),
        sender_name="丁",
        msg_type="reply",
        reply_to_id="m-b1",
        text="全员复读机启动",
    )

    pf = prefilter_messages([m1, m2, m3, m4], g1)
    threads = {"100000001": segment_threads(pf.kept_messages, g1, settings.pipeline)}
    assert len(threads["100000001"]) == 2

    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds")

    def dup_factory(provider, api_key):
        class Completions:
            def create(self, **kwargs):
                return _make_completion(
                    json.dumps(
                        {
                            "useful": [
                                {
                                    "thread_id": "100000001-t001",
                                    "chat_id": "100000001",
                                    "title": "新版支持 1M 上下文",
                                    "summary": "群友演示如何开启 1M 上下文。",
                                    "category": "qa_discussion",
                                    "importance": "reference",
                                },
                                {
                                    "thread_id": "100000001-t001",
                                    "chat_id": "100000001",
                                    "title": "新版支持 1M 上下文",
                                    "summary": "群友演示如何开启 1M 上下文。",
                                    "category": "qa_discussion",
                                    "importance": "reference",
                                },
                            ],
                            "fun": [
                                {
                                    "thread_id": "100000001-t002",
                                    "chat_id": "100000001",
                                    "title": "全员复读同一句话",
                                    "summary": "群友复读同一句话。",
                                    "category": "banter",
                                    "punchline": "全员复读机启动",
                                },
                                {
                                    "thread_id": "100000001-t002",
                                    "chat_id": "100000001",
                                    "title": "全员复读同一句话（二）",
                                    "summary": "群友复读同一句话。",
                                    "category": "banter",
                                    "punchline": "全员复读机启动",
                                },
                                # Mismatched thread_id with same chat_id falls back to unclaimed t001, not t002 again;
                                # and a 4th mismatched item when all threads are claimed is dropped cleanly!
                                {
                                    "thread_id": "typo-tid-3",
                                    "chat_id": "100000001",
                                    "title": "上午的超长上下文玩笑",
                                    "summary": "甲乙笑谈比课本还长的上下文。",
                                    "category": "banter",
                                },
                                {
                                    "thread_id": "typo-tid-4",
                                    "chat_id": "100000001",
                                    "title": "不应被塞进同一线程的第四条",
                                    "summary": "所有线程已被认领时应安全丢弃。",
                                    "category": "banter",
                                },
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

        return SimpleNamespace(chat=SimpleNamespace(completions=Completions()))

    client = AiClient(settings.ai, client_factory=dup_factory, max_retries_per_provider=0)
    res = synthesize_digest_detailed(
        digest_date="2026-12-15",
        window_start=_ts(0, 0),
        window_end=_ts(23, 59),
        groups=[g1],
        prefilter_results={"100000001": pf},
        threads_by_group=threads,
        media_map={},
        vlm_annotations={},
        settings=settings,
        ai_client=client,
        no_ai=False,
    )
    assert len(res.digest.useful_entries) == 1
    assert [f.title for f in res.digest.fun_entries] == [
        "上午的超长上下文玩笑",
        "全员复读同一句话",
    ]
    assert res.digest.fun_entries[0].entry_id.startswith("f-100000001-t001-")
    assert res.digest.fun_entries[1].entry_id.startswith("f-100000001-t002-")


def test_vlm_gate_demotes_generic_reaction_stickers_from_live_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_DASHSCOPE_KEY", "dummy-ds-key")
    img_path = tmp_path / "sticker.webp"
    Image.new("RGB", (240, 240), (240, 220, 80)).save(img_path, format="WEBP")

    # Seed legacy vlm_cache.json with a misclassified generic reaction sticker ("困成死鱼")
    cache_file = tmp_path / "vlm_cache.json"
    cache_file.write_text(
        json.dumps(
            {
                "cached-fish-sha": {
                    "tag": "funny_meme",
                    "caption": "一个翻白眼张嘴的黄色表情包，配文‘困成死鱼’，表达极度疲惫或无语状态。",
                    "ocr_text": "困成死鱼",
                    "confidence": 0.95,
                    "model_used": "dashscope-vlm/qwen3-vl-plus",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class FakeCompletions:
        def create(self, **kwargs):
            return _make_completion(
                json.dumps(
                    {
                        "tag": "funny_meme",
                        "caption": "戴墨镜、叉腰持杯的企鹅卡通形象，下方配文‘有点意思’，具调侃意味。",
                        "ocr_text": "有点意思",
                        "standalone": True,
                        "title": "有点意思",
                        "confidence": 0.95,
                    },
                    ensure_ascii=False,
                )
            )

    settings = _make_settings()
    client = AiClient(
        settings.ai,
        client_factory=lambda p, k: SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions())),
        max_retries_per_provider=0,
    )
    media_map = {
        "m-cached": ResolvedMedia(
            media_id="m-cached",
            kind=MediaKind.STICKER,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            sha256="cached-fish-sha",
            detected_format="webp",
            byte_size=img_path.stat().st_size,
            asset_abs_path=str(img_path),
        ),
        "m-live": ResolvedMedia(
            media_id="m-live",
            kind=MediaKind.STICKER,
            status=MediaStatus.RESOLVED,
            tier="local_cache",
            sha256="live-penguin-sha",
            detected_format="webp",
            byte_size=img_path.stat().st_size,
            asset_abs_path=str(img_path),
        ),
    }

    anns, _ = triage_media_with_vlm(media_map, client, state_dir=tmp_path, no_ai=False)
    assert anns["m-cached"].tag == "reaction"
    assert anns["m-cached"].standalone is False
    assert anns["m-live"].tag == "reaction"
    assert anns["m-live"].standalone is False
