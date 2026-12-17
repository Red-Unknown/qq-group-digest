# -*- coding: utf-8 -*-
"""Comprehensive tests for ingest (qqdata_cli, qce_client, normalize) and media resolver."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image

sys.dont_write_bytecode = True

from qq_digest.config import load_settings
from qq_digest.ingest.normalize import (
    normalize_essence_item,
    normalize_messages,
    normalize_qce_message,
    normalize_qqdata_message,
)
from qq_digest.ingest.qce_client import QceClient
from qq_digest.ingest.qqdata_cli import (
    QqLoginRequiredError,
    QqdataAmbiguousError,
    QqdataCli,
    QqdataCommandError,
)
from qq_digest.media.resolver import (
    MediaResolver,
    prune_external_runtime,
    prune_vault_assets,
    sniff_image_bytes,
    sniff_image_file,
)
from qq_digest.models import (
    GroupConfig,
    GroupProfile,
    MediaKind,
    MediaStatus,
    SHANGHAI_TZ,
)
from qq_digest.paths import DEFAULT_PROJECT_ROOT, build_paths


def _make_png_bytes(width: int = 80, height: int = 60, color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_animated_gif_bytes(width: int = 40, height: int = 40) -> bytes:
    f1 = Image.new("RGB", (width, height), (255, 0, 0)).convert("P")
    f2 = Image.new("RGB", (width, height), (0, 255, 0)).convert("P")
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=80, loop=0)
    return buf.getvalue()


def test_qqdata_cli_exit_codes_and_bisection(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "health" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="QCE reachable: PASS (mode=plugin)\nauthenticated: PASS\nQQ online: True\n当前 QQ: 1000000001 测试\n",
                stderr="",
            )
        if "groups" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='[{"groupCode":"123","groupName":"测试群","memberCount":10}]',
                stderr="",
            )
        # get command: simulate truncation on full window, clean halves on split
        out_idx = cmd.index("--output") + 1
        out_path = Path(cmd[out_idx])
        if "_l0" not in out_path.name and "_r0" not in out_path.name:
            out_path.write_text(
                json.dumps({"message_id": "m1", "timestamp": "2026-12-15T10:00:00+08:00"}) + "\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr='{"truncated": true}')
        msg_id = "m_left" if "_l0" in out_path.name else "m_right"
        ts = "2026-12-15T06:00:00+08:00" if "_l0" in out_path.name else "2026-12-15T18:00:00+08:00"
        out_path.write_text(
            json.dumps({"message_id": msg_id, "timestamp": ts}) + "\n",
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    cli = QqdataCli(executable="qqdata.CMD", runner=fake_runner)
    health = cli.ensure_ready()
    assert health.reachable and health.authenticated and health.online
    assert health.uin == "1000000001"
    assert cli.list_groups()[0]["groupCode"] == "123"

    t0 = datetime(2026, 12, 15, 0, 0, tzinfo=SHANGHAI_TZ)
    t1 = datetime(2026, 12, 15, 23, 0, tzinfo=SHANGHAI_TZ)
    rows, trunc = cli.fetch_group_jsonl("123", t0, t1, tmp_path / "dump.jsonl")
    assert trunc is False
    assert [r["message_id"] for r in rows] == ["m_left", "m_right"]

    # Exit 2 -> ambiguous
    cli_amb = QqdataCli(
        executable="qqdata.CMD",
        runner=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 2, stdout="", stderr='{"status":"ambiguous","matches":[{"groupCode":"1"}]}'
        ),
    )
    with pytest.raises(QqdataAmbiguousError) as exc_info:
        cli_amb.list_groups()
    assert len(exc_info.value.matches) == 1

    # Exit 3 -> login_required
    cli_login = QqdataCli(
        executable="qqdata.CMD",
        runner=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 3, stdout="", stderr='{"status":"login_required"}'
        ),
    )
    with pytest.raises(QqLoginRequiredError):
        cli_login.ensure_ready()

    # Exit 4 -> failed
    cli_fail = QqdataCli(
        executable="qqdata.CMD",
        runner=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 4, stdout="", stderr='{"status":"failed","reason":"boom"}'
        ),
    )
    with pytest.raises(QqdataCommandError):
        cli_fail.list_groups()


def test_qce_client_ms_pagination_essence_and_export_cleanup(tmp_path: Path) -> None:
    sec_file = tmp_path / "security.json"
    secret_token = "secret_test_token_never_logged"
    sec_file.write_text(json.dumps({"accessToken": secret_token}), encoding="utf-8")

    staging_root = tmp_path / "Documents" / "QQChatExporter" / "exports" / "_qq_digest_staging"
    qce_res_dir = tmp_path / ".qq-chat-exporter" / "resources" / "images"
    qce_res_dir.mkdir(parents=True, exist_ok=True)
    pre_existing = qce_res_dir / "keep_old_image.jpg"
    pre_existing.write_bytes(_make_png_bytes())

    fetch_calls: list[dict] = []
    export_calls: list[dict] = []
    deleted_tasks: list[str] = []
    png_bytes = _make_png_bytes(120, 90)
    target_md5 = "0123456789abcdef0123456789abcdef"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"success": True, "data": {"status": "healthy", "online": True}})

        assert request.headers.get("Authorization") == f"Bearer {secret_token}"
        assert request.headers.get("X-Access-Token") == secret_token

        if request.url.path == "/api/messages/fetch":
            body = json.loads(request.content.decode("utf-8"))
            fetch_calls.append(body)
            # Verify filter times are unix MILLISECONDS (>= 1e12)
            assert body["filter"]["startTime"] > 1_000_000_000_000
            assert body["filter"]["endTime"] > 1_000_000_000_000

            if len(fetch_calls) == 1:
                # Simulate 500 cap hit, newest-first descending timestamps
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "totalCount": 500,
                            "currentPage": 1,
                            "totalPages": 1,
                            "hasNext": False,
                            "messages": [
                                {"msgId": "m3", "msgSeq": "3", "msgTime": "1797340900", "elements": []},
                                {"msgId": "m2", "msgSeq": "2", "msgTime": "1797340800", "elements": []},
                            ],
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "totalCount": 2,
                        "currentPage": 1,
                        "totalPages": 1,
                        "hasNext": False,
                        "messages": [
                            {"msgId": "m2", "msgSeq": "2", "msgTime": "1797340800", "elements": []},
                            {"msgId": "m1", "msgSeq": "1", "msgTime": "1797340700", "elements": []},
                        ],
                    },
                },
            )

        if request.url.path == "/api/groups/100000010/essence":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "messages": [{"msgSeq": 88, "senderNick": "课代表", "senderTime": 1797340800, "content": [{"type": "text", "data": {"text": "精华通知"}}]}],
                        "totalCount": 1,
                        "groupCode": "100000010",
                    },
                },
            )

        if request.url.path == "/api/messages/export":
            body = json.loads(request.content.decode("utf-8"))
            export_calls.append(body)
            # Verify filter times are unix SECONDS (< 1e11)
            assert body["filter"]["startTime"] < 10_000_000_000
            out_dir = Path(body["options"]["outputDir"])
            img_out = out_dir / "resources" / "images"
            img_out.mkdir(parents=True, exist_ok=True)
            img_file = img_out / f"{target_md5}_{target_md5.upper()}.jpg"
            img_file.write_bytes(png_bytes)
            (out_dir / "export.json").write_text(json.dumps({"messages": [{"id": "m2"}]}), encoding="utf-8")
            # Simulate QCE side-effect copy in ~/.qq-chat-exporter/resources/images/
            (qce_res_dir / img_file.name).write_bytes(png_bytes)
            return httpx.Response(200, json={"success": True, "data": {"taskId": "task_xyz"}})

        if request.url.path == "/api/tasks/task_xyz":
            if request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": {
                            "status": "completed",
                            "resourceSummary": {"attempted": 1, "downloaded": 1, "failed": 0},
                        },
                    },
                )
            if request.method == "DELETE":
                deleted_tasks.append("task_xyz")
                return httpx.Response(200, json={"success": True})

        return httpx.Response(404)

    http_client = httpx.Client(base_url="http://127.0.0.1:40653", transport=httpx.MockTransport(handler))
    client = QceClient(
        security_file=sec_file,
        export_staging_dir=staging_root,
        qce_resources_dir=qce_res_dir,
        sequential_delay_ms=0,
        http_client=http_client,
    )

    since = datetime.fromtimestamp(1797340600, tz=SHANGHAI_TZ)
    until = datetime.fromtimestamp(1797341000, tz=SHANGHAI_TZ)
    msgs = client.fetch_messages("100000008", since, until)
    assert [m["msgId"] for m in msgs] == ["m1", "m2", "m3"]
    assert len(fetch_calls) == 2
    assert fetch_calls[1]["filter"]["endTime"] == 1797340800 * 1000

    essence = client.get_group_essence("100000010")
    assert len(essence) == 1

    dest_dir = tmp_path / "external_media_staging"
    exp = client.export_media_for_window("100000007", 1797340790, 1797340810, dest_dir)
    assert exp.downloaded_count == 1
    assert target_md5 in exp.exported_files_by_md5
    assert exp.exported_files_by_md5[target_md5].is_file()
    # Cleanup verification: task deleted, staging removed, QCE new copy removed, pre-existing kept
    assert deleted_tasks == ["task_xyz"]
    assert not staging_root.exists()
    assert pre_existing.is_file()
    assert not (qce_res_dir / f"{target_md5}_{target_md5.upper()}.jpg").exists()


def test_normalize_qce_and_qqdata_all_element_types(tmp_path: Path) -> None:
    study_group = GroupConfig(
        chat_id="100000009",
        name="算法设计与分析",
        profile=GroupProfile.STUDY_NOTICE,
        mute_keywords=["[AI客服]"],
    )
    raw_qce = {
        "msgId": "771999",
        "msgSeq": "42",
        "msgTime": "1797340800",
        "senderUid": "u_1",
        "senderUin": "10001",
        "sendMemberName": "助教",
        "peerName": "算法设计与分析",
        "records": [
            {
                "msgId": "771990",
                "msgSeq": "40",
                "sendNickName": "同学A",
                "elements": [{"textElement": {"content": "请问第11讲PPT在哪下？"}}],
            }
        ],
        "elements": [
            {"replyElement": {"replayMsgId": "0", "replayMsgSeq": "40", "sourceMsgText": ""}},
            {"textElement": {"content": "@全体成员 请看课件 https://example.edu/slides ", "atType": 1}},
            {
                "picElement": {
                    "picSubType": 1,
                    "fileName": "ABCDEF0123456789ABCDEF0123456789.jpg",
                    "fileSize": "12345",
                    "picWidth": 300,
                    "picHeight": 300,
                    "md5HexStr": "abcdef0123456789abcdef0123456789",
                    "originImageUrl": "/download?appid=1407&fileid=xyz",
                }
            },
            {
                "marketFaceElement": {
                    "faceName": "[肘击]",
                    "emojiId": "ab12cd34ef56",
                    "emojiPackageId": 209590,
                    "staticFacePath": str(tmp_path / "static_aio.png"),
                    "dynamicFacePath": str(tmp_path / "encrypted_blob"),
                }
            },
            {"fileElement": {"fileName": "第十一讲-分支限界.pptx", "fileSize": "3111689", "fileUuid": "/f1"}},
            {
                "arkElement": {
                    "bytesData": json.dumps(
                        {
                            "app": "com.tencent.tuwen.lua",
                            "prompt": "[分享] 竞赛通知",
                            "meta": {"news": {"title": "竞赛报名官网", "jumpUrl": "https://hhu.edu.cn/contest"}},
                        }
                    )
                }
            },
            {
                "multiForwardMsgElement": {
                    "xmlContent": "<msg><title>群聊的聊天记录</title><summary>A: 明天机试</summary></msg>"
                }
            },
        ],
    }

    norm = normalize_qce_message(raw_qce, study_group)
    assert norm.msg_type == "reply"
    assert norm.is_at_all is True
    assert norm.reply_to_id == "771990"
    assert norm.reply_to_seq == 40
    assert norm.reply_sender == "同学A"
    assert "PPT在哪下" in norm.reply_preview
    assert len(norm.files) == 1 and norm.files[0].ext == "pptx"
    assert {l.url for l in norm.links} == {"https://example.edu/slides", "https://hhu.edu.cn/contest"}
    assert "明天机试" in norm.forward_summary
    assert len(norm.media_refs) == 2
    assert norm.media_refs[0].kind == MediaKind.STICKER
    mf = norm.media_refs[1]
    assert mf.kind == MediaKind.MARKETFACE
    assert mf.local_hint_path == str(tmp_path / "static_aio.png")
    assert mf.source_url == "https://gxh.vip.qq.com/club/item/parcel/item/ab/ab12cd34ef56/raw300.gif"

    bot_msg = normalize_qce_message(
        {
            "msgId": "772000",
            "msgTime": "1797340801",
            "senderUin": "255",
            "elements": [{"textElement": {"content": "[AI客服] 请前往官网充值"}}],
        },
        study_group,
    )
    assert bot_msg.is_bot_or_spam is True
    assert "mute_keyword" in bot_msg.spam_reason

    ess = normalize_essence_item(
        {
            "msgSeq": 99,
            "senderUin": "123",
            "senderNick": "班长",
            "senderTime": 1797340800,
            "content": [{"type": "text", "data": {"text": "考试时间 https://hhu.edu.cn/exam"}}],
        },
        study_group,
    )
    assert ess.is_essence is True
    assert ess.links[0].url == "https://hhu.edu.cn/exam"

    qq_row = normalize_qqdata_message(
        {
            "message_id": "999",
            "timestamp": "2026-12-15T12:00:00+08:00",
            "chat_id": "100000009",
            "chat_name": "算法设计与分析",
            "sender": {"uid": "u1", "uin": "111", "name": "张三"},
            "type": "image",
            "text": "",
            "reply_to": None,
            "resources": [{"type": "image", "file_name": "ABCDEF0123456789ABCDEF0123456789.jpg", "file_size": "500", "url": None}],
        },
        study_group,
    )
    assert qq_row.raw_source == "qqdata"
    assert qq_row.media_refs[0].md5 == "abcdef0123456789abcdef0123456789"


def test_sniffer_3tier_media_resolver_and_pruning(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    paths = build_paths()
    paths.ensure_runtime_dirs()

    nt_data = isolated_env["data_dir"] / "fake_nt_data"
    pic_ori = nt_data / "Pic" / "2026-12" / "Ori"
    pic_ori.mkdir(parents=True, exist_ok=True)
    mf_dir = nt_data / "Emoji" / "marketface" / "1001"
    mf_dir.mkdir(parents=True, exist_ok=True)

    # Lying extension: animated GIF89a saved as .jpg
    gif_md5 = "11111111111111111111111111111111"
    gif_bytes = _make_animated_gif_bytes(60, 60)
    lying_gif = pic_ori / f"{gif_md5}.jpg"
    lying_gif.write_bytes(gif_bytes)

    sniffed_gif = sniff_image_file(lying_gif)
    assert sniffed_gif is not None
    assert sniffed_gif.format_name == "gif"
    assert sniffed_gif.is_animated is True

    # Lying extension: PNG saved as _720.jpg; plus encrypted marketface blob rejected
    png_md5 = "22222222222222222222222222222222"
    pic_thumb = nt_data / "Pic" / "2026-12" / "Thumb"
    pic_thumb.mkdir(parents=True, exist_ok=True)
    (pic_thumb / f"{png_md5}_720.jpg").write_bytes(_make_png_bytes(1600, 800))

    encrypted_blob = mf_dir / "bad_blob"
    encrypted_blob.write_bytes(b"\xb8\xb6\xb9\xc7\xc6\x9e\x37\xff\x00\x11")
    assert sniff_image_file(encrypted_blob) is None
    assert sniff_image_bytes(b"") is None

    # Mock QCE export for Tier 2 uncached muted-group image
    uncached_md5 = "33333333333333333333333333333333"
    sec_file = isolated_env["data_dir"] / "sec.json"
    sec_file.write_text(json.dumps({"accessToken": "tok"}), encoding="utf-8")
    qce_staging = isolated_env["data_dir"] / "qce_staging"
    qce_res = isolated_env["data_dir"] / "qce_res"

    def mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/messages/export":
            body = json.loads(request.content.decode("utf-8"))
            out_dir = Path(body["options"]["outputDir"]) / "resources" / "images"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / f"{uncached_md5}_{uncached_md5.upper()}.jpg").write_bytes(_make_png_bytes(200, 100))
            return httpx.Response(200, json={"success": True, "data": {"taskId": "t1"}})
        if request.url.path == "/api/tasks/t1":
            if request.method == "GET":
                return httpx.Response(200, json={"success": True, "data": {"status": "completed", "resourceSummary": {"downloaded": 1}}})
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404)

    qce_client = QceClient(
        security_file=sec_file,
        export_staging_dir=qce_staging,
        qce_resources_dir=qce_res,
        sequential_delay_ms=0,
        http_client=httpx.Client(base_url="http://127.0.0.1:40653", transport=httpx.MockTransport(mock_handler)),
    )

    # Marketface CDN mock (returns 404 for .gif, 200 PNG for .png fallback)
    def cdn_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("raw300.png"):
            return httpx.Response(200, content=_make_png_bytes(100, 100))
        return httpx.Response(404)

    cdn_http = httpx.Client(transport=httpx.MockTransport(cdn_handler))

    group = GroupConfig(chat_id="100000007", name="测试闲聊群", profile=GroupProfile.FUN_SOCIAL)
    msgs = [
        normalize_qce_message(
            {
                "msgId": "1",
                "msgTime": "1797340800",
                "senderUin": "1",
                "elements": [{"picElement": {"md5HexStr": gif_md5, "fileName": f"{gif_md5.upper()}.jpg"}}],
            },
            group,
        ),
        normalize_qce_message(
            {
                "msgId": "2",
                "msgTime": "1797340805",
                "senderUin": "2",
                "elements": [{"picElement": {"md5HexStr": png_md5, "fileName": f"{png_md5.upper()}.jpg"}}],
            },
            group,
        ),
        normalize_qce_message(
            {
                "msgId": "3",
                "msgTime": "1797340810",
                "senderUin": "3",
                "elements": [{"picElement": {"md5HexStr": uncached_md5, "fileName": f"{uncached_md5.upper()}.jpg"}}],
            },
            group,
        ),
        normalize_qce_message(
            {
                "msgId": "4",
                "msgTime": "1797340815",
                "senderUin": "4",
                "elements": [
                    {
                        "marketFaceElement": {
                            "faceName": "[表情]",
                            "emojiId": "abcd1234",
                            "dynamicFacePath": str(encrypted_blob),
                        }
                    }
                ],
            },
            group,
        ),
        normalize_qce_message(
            {
                "msgId": "5",
                "msgTime": "1797340950",
                "senderUin": "5",
                "elements": [
                    {
                        "picElement": {
                            "md5HexStr": "44444444444444444444444444444444",
                            "fileName": "44444444444444444444444444444444.jpg",
                        }
                    }
                ],
            },
            group,
        ),
    ]

    with MediaResolver(settings, paths, qce_client=qce_client, nt_data_root=nt_data, http_client=cdn_http) as resolver:
        resolved = resolver.resolve_messages_media(msgs, "2026-12-15")

    r_gif = resolved["100000007_1_0"]
    assert r_gif.status == MediaStatus.RESOLVED
    assert r_gif.tier == "local_cache"
    assert r_gif.detected_format == "gif"
    assert r_gif.is_animated is True
    assert r_gif.asset_rel_path is not None and r_gif.asset_rel_path.endswith(".gif")
    assert Path(r_gif.asset_abs_path or "").is_file()

    r_png = resolved["100000007_2_0"]
    assert r_png.status == MediaStatus.RESOLVED
    assert r_png.width == 1400 and r_png.height == 700
    assert r_png.detected_format == "webp"

    r_qce = resolved["100000007_3_0"]
    assert r_qce.status == MediaStatus.RESOLVED
    assert r_qce.tier == "qce_export"

    r_mf = resolved["100000007_4_0"]
    assert r_mf.status == MediaStatus.RESOLVED
    assert r_mf.tier == "remote_url"

    r_miss = resolved["100000007_5_0"]
    assert r_miss.status == MediaStatus.UNAVAILABLE
    assert r_miss.reason != ""

    # Pruner test: keeps today's assets, removes expired folders
    old_dir = paths.assets_root / "2026-10-01"
    old_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "old.webp").write_bytes(b"123456")
    pruned = prune_vault_assets(
        paths.assets_root,
        retention_days=21,
        max_assets_mb=150,
        keep_dates={"2026-12-15"},
        now=datetime(2026, 12, 15, 21, 0, tzinfo=SHANGHAI_TZ),
    )
    assert pruned["removed_dirs"] == 1
    assert not old_dir.exists()
    assert paths.assets_dir_for("2026-12-15").is_dir()

    # External runtime pruning test
    old_raw = paths.raw_dir / "old.jsonl"
    old_raw.write_text("{}", encoding="utf-8")
    old_ts = (datetime(2026, 12, 1, tzinfo=SHANGHAI_TZ)).timestamp()
    os.utime(old_raw, (old_ts, old_ts))
    ext_pruned = prune_external_runtime(
        paths,
        raw_retention_days=7,
        now=datetime(2026, 12, 15, 21, 0, tzinfo=SHANGHAI_TZ),
    )
    assert ext_pruned["removed_files"] >= 1
    assert not old_raw.exists()


def test_media_preview_isolation_dedup_and_oversized_gif_fallback(isolated_env: dict[str, Path]) -> None:
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    settings.media.max_gif_bytes = 50  # Force fallback to static WebP frame-0
    paths = build_paths()
    paths.ensure_runtime_dirs()

    nt_data = isolated_env["data_dir"] / "nt_data"
    ori_dir = nt_data / "Pic" / "2026-12" / "Ori"
    ori_dir.mkdir(parents=True, exist_ok=True)
    md5_hex = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    (ori_dir / f"{md5_hex}.jpg").write_bytes(_make_animated_gif_bytes(80, 80))

    group = GroupConfig(chat_id="100000010", name="测试宿舍群", profile=GroupProfile.STUDY_NOTICE)
    msgs = [
        normalize_qce_message(
            {"msgId": str(i), "msgTime": "1797340800", "senderUin": "1", "elements": [{"picElement": {"md5HexStr": md5_hex, "fileName": f"{md5_hex.upper()}.jpg"}}]},
            group,
        )
        for i in (1, 2)
    ]

    with MediaResolver(settings, paths, qce_client=None, nt_data_root=nt_data) as resolver:
        resolved = resolver.resolve_messages_media(msgs, "2026-12-15", preview_mode=True)

    r1 = resolved["100000010_1_0"]
    r2 = resolved["100000010_2_0"]
    assert r1.status == MediaStatus.RESOLVED and r2.status == MediaStatus.RESOLVED
    assert r1.is_animated is False and r1.detected_format == "webp"
    assert r1.asset_abs_path == r2.asset_abs_path
    assert paths.preview_dir in Path(r1.asset_abs_path or "").parents
    assert not paths.digests_dir.exists()


@pytest.mark.parametrize("windows", [1, 5])
def test_qce_truncated_window_never_returns_partial_success(windows):
    from qq_digest.ingest.qce_client import QceApiError

    def handler(request):
        return httpx.Response(200, json={"data": {
            "totalCount": 500, "messages": [{"msgId": "one", "msgTime": "1797340800"}],
            "hasNext": False, "totalPages": 1,
        }})

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(handler)) as http:
        client = QceClient(http_client=http, token_override="fixture", sequential_delay_ms=0)
        start = datetime.fromtimestamp(1797340600, tz=SHANGHAI_TZ)
        # Includes the case where 500+ messages fall into a single timestamp.
        with pytest.raises(QceApiError, match="截断"):
            client.fetch_messages("101", start, start + timedelta(hours=2), max_windows=windows)


def test_normalize_clean_urls_and_at_me_detection() -> None:
    group = GroupConfig(chat_id="100000008", name="测试技术群", profile=GroupProfile.TECH_CURATED)

    # Fullwidth `｜` and Chinese characters must NEVER be swallowed into extracted URLs.
    dirty_url_msg = normalize_qce_message(
        {
            "msgId": "u1",
            "msgTime": "1797340800",
            "senderUin": "999",
            "sendNickName": "Black",
            "elements": [
                {
                    "textElement": {
                        "content": "@全体成员 \nhttps://wzyp.cn/item/ik57h9｜首车头车｜21点踢｜报1h智商，详见https://example.org/docs中文说明",
                        "atType": 1,
                    }
                }
            ],
        },
        group,
    )
    assert [l.url for l in dirty_url_msg.links] == [
        "https://wzyp.cn/item/ik57h9",
        "https://example.org/docs",
    ]

    # @me detection via atType==2 + atUin/atNtUin AND via @nickname / learned group card
    study_group = GroupConfig(chat_id="100000004", name="测试项目小组", profile=GroupProfile.STUDY_NOTICE)
    raw_batch = [
        {
            "msgId": "m1",
            "msgTime": "1797340800",
            "senderUin": "1000000001",
            "sendMemberName": "黛玉葬花",
            "elements": [{"textElement": {"content": "好的我来负责记录"}}],
        },
        {
            "msgId": "m2",
            "msgTime": "1797340810",
            "senderUin": "20001",
            "sendMemberName": "班长",
            "elements": [
                {"textElement": {"content": "@某同学 ", "atType": 2, "atNtUin": "1000000001"}},
                {"textElement": {"content": "请在群里回复收到"}},
            ],
        },
        {
            "msgId": "m3",
            "msgTime": "1797340820",
            "senderUin": "20002",
            "sendMemberName": "团支书",
            "elements": [{"textElement": {"content": "请各位代表@黛玉葬花 看到后回复收到"}}],
        },
    ]
    batch = normalize_messages(raw_batch, study_group, source="qce", my_uin="1000000001", my_nickname="测试号")
    by_id = {m.message_id: m for m in batch}
    assert by_id["m1"].is_self is True and by_id["m1"].mentions_me is False
    assert by_id["m2"].is_self is False and by_id["m2"].mentions_me is True
    assert by_id["m3"].is_self is False and by_id["m3"].mentions_me is True

    # qqdata fallback also supports my_uin / my_nickname
    qq_at_me = normalize_qqdata_message(
        {
            "message_id": "q1",
            "timestamp": "2026-12-16T12:00:00+08:00",
            "sender": {"uid": "u2", "uin": "20002", "name": "班长"},
            "type": "text",
            "text": "请@黛玉葬花 确认一下名单 https://hhu.edu.cn/list｜截止明晚",
        },
        study_group,
        my_uin="1000000001",
        my_nickname="黛玉葬花",
    )
    assert qq_at_me.mentions_me is True
    assert [l.url for l in qq_at_me.links] == ["https://hhu.edu.cn/list"]


def test_media_resolver_palette_transparency_and_corrupted_asset_repair(
    isolated_env: dict[str, Path],
) -> None:
    from qq_digest.media.resolver import materialize_asset
    from qq_digest.models import MediaRef

    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    assets_dir = isolated_env["data_dir"] / "assets_out"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Create a palette ("P") PNG with transparency (common for QQ stickers/memes)
    src_png = isolated_env["data_dir"] / "palette_sticker.png"
    im = Image.new("P", (64, 64), 0)
    im.putpalette([0, 0, 0, 220, 40, 40] + [0] * (256 * 3 - 6))
    for y in range(16, 48):
        for x in range(16, 48):
            im.putpixel((x, y), 1)
    im.save(src_png, format="PNG", transparency=0)

    ref = MediaRef(media_id="pal-1", kind=MediaKind.STICKER)
    res1 = materialize_asset(src_png, ref, assets_dir, "assets/2026-12-16", settings.media, tier="local_cache")
    assert res1.status == MediaStatus.RESOLVED
    out_file = Path(res1.asset_abs_path or "")
    assert out_file.is_file()
    with Image.open(out_file) as decoded:
        assert decoded.format == "WEBP"
        assert "A" in decoded.getbands()
        assert decoded.getpixel((0, 0))[3] == 0
        assert decoded.getpixel((32, 32))[3] == 255

    # Corrupt the cached output file with non-zero garbage bytes; materialize_asset MUST repair it!
    out_file.write_bytes(b"NOT_A_VALID_WEBP_FILE_AT_ALL")
    res2 = materialize_asset(src_png, ref, assets_dir, "assets/2026-12-16", settings.media, tier="local_cache")
    assert res2.status == MediaStatus.RESOLVED
    assert sniff_image_file(out_file) is not None

