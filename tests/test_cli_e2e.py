# -*- coding: utf-8 -*-
"""End-to-end CLI, scheduling script, URI launcher, and Vault hygiene tests."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from PIL import Image

sys.dont_write_bytecode = True

from qq_digest.ai import AiClient
from qq_digest.cli import CliDeps, main as cli_main
from qq_digest.config import AppSettings, load_groups, load_settings
from qq_digest.ingest.qce_client import ExportMediaResult, QceUnavailableError
from qq_digest.ingest.qqdata_cli import (
    QqLoginRequiredError,
    QqdataCommandError,
    QqdataHealthResult,
)
from qq_digest.models import GroupProfile, SHANGHAI_TZ
from qq_digest.notify.win_toast import ToastResult
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths, atomic_write_text
from qq_digest.state import StateStore


def _load_script_module(name: str, script_path: Path) -> ModuleType:
    loader = importlib.machinery.SourceFileLoader(name, str(script_path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _make_gif_bytes() -> bytes:
    f1 = Image.new("RGB", (32, 32), (240, 60, 60)).convert("P")
    f2 = Image.new("RGB", (32, 32), (60, 200, 90)).convert("P")
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=80, loop=0)
    return buf.getvalue()


def _seed_project_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project_dir = tmp_path / "vault_project"
    data_dir = tmp_path / "external_runtime"
    (project_dir / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml", project_dir / "config" / "settings.yaml")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", project_dir / "templates")

    # Seed minimal 2-group allowlist + 1 skip group
    groups_yaml = (
        "schema_version: 1\n"
        'unlisted_policy: "skip"\n'
        'denylist_chat_ids:\n'
        '  - "999"\n'
        "groups:\n"
        '  - chat_id: "101"\n'
        '    name: "编译原理课程群"\n'
        '    profile: "study_notice"\n'
        "    enabled: true\n"
        "    include_essence: true\n"
        '  - chat_id: "202"\n'
        '    name: "弱智水群"\n'
        '    profile: "fun_social"\n'
        "    enabled: true\n"
        "    include_essence: false\n"
        '  - chat_id: "303"\n'
        '    name: "跳过广告群"\n'
        '    profile: "skip"\n'
        "    enabled: false\n"
    )
    atomic_write_text(project_dir / "config" / "groups.yaml", groups_yaml)

    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(project_dir))
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(data_dir))
    return project_dir, data_dir


class FakeQqdataCli:
    def __init__(self, *, login_required: bool = False, fail_health: bool = False) -> None:
        self.login_required = login_required
        self.fail_health = fail_health
        self.groups_payload: list[dict[str, Any]] = [
            {"groupCode": "101", "groupName": "编译原理课程群（新）", "memberCount": 125},
            {"groupCode": "404", "groupName": "未加入白名单新群", "memberCount": 55},
        ]
        self.jsonl_rows_by_group: dict[str, list[dict[str, Any]]] = {}

    def health(self, repair: bool = False, timeout: float = 30.0) -> QqdataHealthResult:
        if self.login_required:
            raise QqLoginRequiredError("请扫码登录")
        if self.fail_health:
            raise QqdataCommandError("qqdata health failed")
        return QqdataHealthResult(
            reachable=True,
            authenticated=True,
            online=True,
            uin="10001",
            nickname="Tester",
            mode="plugin",
        )

    def ensure_ready(self, cold_start_retries: int = 3, cold_start_wait_seconds: float = 5.0) -> QqdataHealthResult:
        return self.health(repair=False)

    def list_groups(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        if self.login_required:
            raise QqLoginRequiredError("请扫码登录")
        return list(self.groups_payload)

    def fetch_group_jsonl(
        self,
        chat_id: str,
        since: datetime,
        until: datetime,
        output_file: Path,
        fetch_all: bool = True,
        timeout: float = 45.0,
    ) -> tuple[list[dict[str, Any]], bool]:
        if chat_id in self.jsonl_rows_by_group:
            return list(self.jsonl_rows_by_group[chat_id]), False
        raise QqdataCommandError(f"qqdata fallback failed for {chat_id}")


class FakeQceClient:
    def __init__(
        self,
        messages_by_group: dict[str, list[dict[str, Any]]] | None = None,
        essence_by_group: dict[str, list[dict[str, Any]]] | None = None,
        *,
        failing_groups: set[str] | None = None,
        login_required: bool = False,
        unavailable: bool = False,
    ) -> None:
        self.messages_by_group = messages_by_group or {}
        self.essence_by_group = essence_by_group or {}
        self.failing_groups = failing_groups or set()
        self.login_required = login_required
        self.unavailable = unavailable
        self.fetch_calls: list[str] = []

    def __enter__(self) -> "FakeQceClient":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def get_health(self) -> dict[str, Any]:
        if self.unavailable:
            raise QceUnavailableError("QCE offline")
        return {"status": "healthy", "online": not self.login_required}

    def wait_for_ready(self, cold_start_retries: int = 3, cold_start_wait_seconds: float = 5.0) -> dict[str, Any]:
        if self.login_required:
            from qq_digest.ingest.qce_client import QceLoginRequiredError

            raise QceLoginRequiredError("QCE offline login required")
        return self.get_health()

    def fetch_messages(
        self,
        chat_id: str,
        since: datetime,
        until: datetime,
        *,
        page_size: int = 100,
        max_windows: int = 40,
    ) -> list[dict[str, Any]]:
        self.fetch_calls.append(chat_id)
        if chat_id in self.failing_groups:
            raise QceUnavailableError(f"Simulated QCE failure on {chat_id}")
        return list(self.messages_by_group.get(chat_id, []))

    def get_group_essence(self, chat_id: str) -> list[dict[str, Any]]:
        return list(self.essence_by_group.get(chat_id, []))

    def export_media_for_window(
        self,
        chat_id: str,
        start_sec: int,
        end_sec: int,
        dest_dir: Path,
        **_: Any,
    ) -> ExportMediaResult:
        return ExportMediaResult(task_id="fake-task")


class _FakeUsage:
    total_tokens = 88


class _FakeChoiceMsg:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeChoice:
    def __init__(self, content: str) -> None:
        self.message = _FakeChoiceMsg(content)


class _FakeCompletion:
    def __init__(self, content: str) -> None:
        self.choices = [_FakeChoice(content)]
        self.usage = _FakeUsage()


class _FakeCompletionsApi:
    def __init__(self, payload_builder: Any) -> None:
        self._builder = payload_builder

    def create(self, **kwargs: Any) -> _FakeCompletion:
        return _FakeCompletion(json.dumps(self._builder(kwargs), ensure_ascii=False))


class _FakeChatApi:
    def __init__(self, payload_builder: Any) -> None:
        self.completions = _FakeCompletionsApi(payload_builder)


class _FakeOpenAiClient:
    def __init__(self, payload_builder: Any) -> None:
        self.chat = _FakeChatApi(payload_builder)


def _make_qce_text_msg(
    msg_id: str,
    ts: datetime,
    sender: str,
    text: str,
    *,
    seq: int = 1,
    at_all: bool = False,
    elements_extra: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    elems: list[dict[str, Any]] = [
        {"textElement": {"content": text, "atType": 1 if at_all else 0}}
    ]
    if elements_extra:
        elems.extend(elements_extra)
    return {
        "msgId": msg_id,
        "msgSeq": seq,
        "msgTime": str(int(ts.timestamp())),
        "senderUid": f"u_{sender}",
        "senderUin": "12345",
        "sendMemberName": sender,
        "elements": elems,
        "records": [],
    }


def test_cli_run_enforces_lock_and_login_required_without_advancing_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    fixed_now = datetime(2026, 12, 15, 21, 0, 0, tzinfo=SHANGHAI_TZ)
    error_toasts: list[tuple[str, str]] = []

    def fake_err_toast(title: str, message: str, **_: Any) -> ToastResult:
        error_toasts.append((title, message))
        return ToastResult(sent=True, launch_uri="", xml="<toast/>", command=["powershell.exe"])

    deps_login = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(login_required=True),
        qce_factory=lambda s: FakeQceClient(login_required=True),
        error_toast_sender=fake_err_toast,
        now_fn=lambda: fixed_now,
    )
    rc = cli_main(["run", "--since-cursor"], deps=deps_login)
    assert rc == 3
    assert len(error_toasts) == 1
    assert "请扫码" in error_toasts[0][0]
    assert not (project_dir / "digests").exists()
    assert not (data_dir / "state" / "digest_state.json").exists()
    receipts = list((data_dir / "logs" / "receipts").glob("*.json"))
    assert len(receipts) == 1
    receipt_data = json.loads(receipts[0].read_text(encoding="utf-8"))
    assert receipt_data["status"] == "aborted_login_required"
    assert receipt_data["cursor_advanced"] is False

    # Verify RunLock blocks concurrent execution
    store = StateStore(data_dir / "state" / "digest_state.json", data_dir / "state" / "run.lock")
    with store.acquire_run_lock():
        rc_locked = cli_main(["run", "--since-cursor"], deps=deps_login)
        assert rc_locked == 1


def test_cli_run_end_to_end_idempotency_media_render_cursor_and_toast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-dashscope-dummy-not-real")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)

    fixed_now = datetime(2026, 12, 15, 21, 0, 0, tzinfo=SHANGHAI_TZ)
    nt_data = tmp_path / "nt_data"
    ori_dir = nt_data / "Pic" / "2026-12" / "Ori"
    ori_dir.mkdir(parents=True, exist_ok=True)

    # Real GIF89a saved with lying .jpg extension in local QQ cache!
    gif_md5 = "0123456789abcdef0123456789abcdef"
    (ori_dir / f"{gif_md5}.jpg").write_bytes(_make_gif_bytes())

    t1 = fixed_now - timedelta(hours=3)
    t2 = fixed_now - timedelta(hours=2)
    t3 = fixed_now - timedelta(minutes=30)

    msgs_101 = [
        _make_qce_text_msg(
            "m101_1",
            t1,
            "助教",
            "@全体成员 明晚23:59前提交编译原理实验三报告，见群文件。",
            seq=10,
            at_all=True,
            elements_extra=[
                {"fileElement": {"fileName": "Lab3说明.pdf", "fileSize": 204800, "fileUuid": "f1"}},
                {"picElement": {"md5HexStr": gif_md5, "fileName": f"{gif_md5}.jpg", "picSubType": 0}},
            ],
        )
    ]
    msgs_202 = [
        _make_qce_text_msg(
            "m202_1",
            t2,
            "群友A",
            "早八赶不上直接滑铲进教室",
            seq=20,
            elements_extra=[
                {"picElement": {"md5HexStr": "ffffffffffffffffffffffffffffffff", "fileName": "missing.png", "picSubType": 0}}
            ],
        ),
        _make_qce_text_msg("m202_2", t2 + timedelta(minutes=1), "群友B", "笑死，门卫大爷以为你在练体操", seq=21),
    ]

    qce_mock = FakeQceClient(messages_by_group={"101": msgs_101, "202": msgs_202})

    def ai_payload_builder(kwargs: dict[str, Any]) -> dict[str, Any]:
        messages = kwargs.get("messages") or []
        user_content = messages[-1]["content"]
        if isinstance(user_content, list):
            return {"tag": "useful_info", "caption": "实验三流程图动图", "ocr_text": "Lab3", "confidence": 0.95}
        # Find thread_ids in prompt text
        import re as _re

        tids = _re.findall(r"thread_id=(\S+)\s+chat_id=(\S+)", str(user_content))
        useful = []
        fun = []
        for tid, cid in tids:
            if cid == "101":
                useful.append(
                    {
                        "thread_id": tid,
                        "chat_id": cid,
                        "title": "实验三报告明晚截止",
                        "summary": "助教通知明晚23:59前提交实验三报告。",
                        "category": "notice_ddl",
                        "importance": "urgent",
                        "deadline_text": "明晚 23:59",
                        "action_items": ["提交实验三报告"],
                        "media_ids": [f"101_m101_1_2"],
                    }
                )
            elif cid == "202":
                fun.append(
                    {
                        "thread_id": tid,
                        "chat_id": cid,
                        "title": "早八滑铲进教室名场面",
                        "summary": "群友吐槽赶早八动作过于标准。",
                        "category": "banter",
                        "punchline": "门卫以为在练体操",
                        "media_ids": [f"202_m202_1_1"],
                    }
                )
        return {"useful": useful, "fun": fun}

    sent_toasts: list[str] = []

    def fake_toast(digest: Any, **kwargs: Any) -> ToastResult:
        sent_toasts.append(digest.digest_date)
        return ToastResult(sent=True, launch_uri="qqdigest://date/2026-12-15", xml="<toast/>", command=["ps"])

    def fake_resolver(settings: AppSettings, paths: DigestPaths, qce: Any) -> Any:
        from qq_digest.media import MediaResolver

        return MediaResolver(settings=settings, paths=paths, qce_client=qce, nt_data_root=nt_data)

    deps = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(),
        qce_factory=lambda s: qce_mock,
        resolver_factory=fake_resolver,
        ai_factory=lambda s: AiClient(s.ai, client_factory=lambda p, k: _FakeOpenAiClient(ai_payload_builder)),
        toast_sender=fake_toast,
        now_fn=lambda: fixed_now,
    )

    rc = cli_main(["run", "--hours", "24"], deps=deps)
    assert rc == 0
    assert sent_toasts == ["2026-12-15"]

    html_path = project_dir / "digests" / "2026-12-15.html"
    md_path = project_dir / "digests" / "2026-12-15.md"
    latest_html = project_dir / "digests" / "latest.html"
    latest_md = project_dir / "digests" / "latest.md"
    for f in (html_path, md_path, latest_html, latest_md):
        assert f.is_file()
        raw_bytes = f.read_bytes()
        assert len(raw_bytes) > 0
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    html_text = html_path.read_text(encoding="utf-8")
    assert "实验三报告明晚截止" in html_text
    assert ".gif" in html_text  # magic-byte sniffer overrode lying .jpg!
    assert "图片不可用" in html_text

    assets_day = list((project_dir / "digests" / "assets" / "2026-12-15").iterdir())
    assert len(assets_day) == 1
    assert assets_day[0].suffix == ".gif"

    # Cursor advanced strictly after verified render
    state_data = json.loads((data_dir / "state" / "digest_state.json").read_text(encoding="utf-8"))
    assert state_data["last_digest_date"] == "2026-12-15"
    assert state_data["groups"]["101"]["last_msg_id"] == "m101_1"
    assert state_data["groups"]["202"]["last_msg_id"] == "m202_2"

    # Rerun 2: same-day --since-cursor with 0 new messages -> idempotent fast-path skip
    rc2 = cli_main(["run", "--since-cursor"], deps=deps)
    assert rc2 == 0
    assert len(sent_toasts) == 1  # No duplicate toast on no-op skip
    assert len(list((project_dir / "digests" / "assets" / "2026-12-15").iterdir())) == 1

    # Rerun 3: 1 new message arrives later same day -> merges day cache + preserves earlier items without duplicates
    msgs_101.append(_make_qce_text_msg("m101_2", t3, "课代表", "实验三模板已更新，请重新下载", seq=11))
    now_later = fixed_now + timedelta(minutes=15)
    deps_later = CliDeps(
        qqdata_factory=deps.qqdata_factory,
        qce_factory=deps.qce_factory,
        resolver_factory=deps.resolver_factory,
        ai_factory=deps.ai_factory,
        toast_sender=fake_toast,
        now_fn=lambda: now_later,
    )
    rc3 = cli_main(["run", "--since-cursor"], deps=deps_later)
    assert rc3 == 0
    assert len(sent_toasts) == 2
    assert len(list((project_dir / "digests" / "assets" / "2026-12-15").iterdir())) == 1
    updated_state = json.loads((data_dir / "state" / "digest_state.json").read_text(encoding="utf-8"))
    assert updated_state["groups"]["101"]["last_msg_id"] == "m101_2"
    assert updated_state["groups"]["101"]["seen_msg_ids"].count("m101_1") == 1


def test_cli_run_all_groups_failed_aborts_without_advancing_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    fixed_now = datetime(2026, 12, 15, 21, 0, 0, tzinfo=SHANGHAI_TZ)
    err_toasts: list[str] = []

    deps = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(),
        qce_factory=lambda s: FakeQceClient(failing_groups={"101", "202"}),
        error_toast_sender=lambda t, m, **kw: (err_toasts.append(t) or ToastResult(sent=True, launch_uri="", xml="", command=[])),
        now_fn=lambda: fixed_now,
    )
    rc = cli_main(["run", "--hours", "24"], deps=deps)
    assert rc == 4
    assert len(err_toasts) == 1
    assert not (project_dir / "digests" / "latest.html").exists()
    assert not (data_dir / "state" / "digest_state.json").exists()


def test_cli_preview_isolated_outside_vault_and_rejects_unlisted_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    fixed_now = datetime(2026, 12, 15, 21, 0, 0, tzinfo=SHANGHAI_TZ)
    nt_data = tmp_path / "nt_data"
    ori_dir = nt_data / "Pic" / "2026-12" / "Ori"
    ori_dir.mkdir(parents=True, exist_ok=True)
    gif_md5 = "abcdefabcdefabcdefabcdefabcdefab"
    (ori_dir / f"{gif_md5}.png").write_bytes(_make_gif_bytes())

    msgs_101 = [
        _make_qce_text_msg(
            "m_prev_1",
            fixed_now - timedelta(hours=1),
            "老师",
            "周五随堂测验，请带计算器 https://example.edu/quiz",
            seq=1,
            elements_extra=[
                {"picElement": {"md5HexStr": gif_md5, "fileName": f"{gif_md5}.png", "picSubType": 0}}
            ],
        )
    ]
    toast_calls: list[str] = []
    deps = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(),
        qce_factory=lambda s: FakeQceClient(messages_by_group={"101": msgs_101}),
        resolver_factory=lambda s, p, q: __import__("qq_digest.media", fromlist=["MediaResolver"]).MediaResolver(
            settings=s, paths=p, qce_client=q, nt_data_root=nt_data
        ),
        toast_sender=lambda d, **kw: toast_calls.append(d.digest_date),
        now_fn=lambda: fixed_now,
    )

    rc = cli_main(["preview", "--hours", "24", "--group", "101", "--no-ai"], deps=deps)
    assert rc == 0
    assert toast_calls == []
    assert not (project_dir / "digests").exists()
    assert not (data_dir / "state" / "digest_state.json").exists()
    preview_html = data_dir / "preview" / "2026-12-15.html"
    preview_md = data_dir / "preview" / "2026-12-15.md"
    assert preview_html.is_file()
    assert preview_md.is_file()
    assert "随堂测验" in preview_html.read_text(encoding="utf-8")
    assert any((data_dir / "preview" / "assets" / "2026-12-15").iterdir())

    # Verify default CliDeps().ai_factory accepts AppSettings cleanly (regression test for #26)
    real_settings = load_settings(project_dir / "config" / "settings.yaml")
    default_ai = CliDeps().ai_factory(real_settings)
    assert isinstance(default_ai, AiClient)
    assert default_ai.settings == real_settings.ai
    assert default_ai.vlm_providers()[0].model == real_settings.ai.vlm_primary.model

    # Run preview WITHOUT overriding ai_factory (with no API keys set -> exercises default ai_factory -> fallback)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)
    deps_default_ai = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(),
        qce_factory=lambda s: FakeQceClient(messages_by_group={"101": msgs_101}),
        resolver_factory=deps.resolver_factory,
        toast_sender=deps.toast_sender,
        now_fn=lambda: fixed_now,
    )
    rc_default_ai = cli_main(["preview", "--hours", "24", "--group", "101"], deps=deps_default_ai)
    assert rc_default_ai == 0

    # Reject unlisted / denylisted / skipped groups strictly
    assert cli_main(["preview", "--group", "999", "--no-ai"], deps=deps) == 2
    assert cli_main(["preview", "--group", "303", "--no-ai"], deps=deps) == 2
    assert cli_main(["preview", "--group", "888888", "--no-ai"], deps=deps) == 2


def test_cli_backfill_groups_sync_and_doctor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    fixed_now = datetime(2026, 12, 15, 21, 0, 0, tzinfo=SHANGHAI_TZ)
    sec_file = tmp_path / "qce_security.json"
    secret_token = "SUPER_SECRET_QCE_TOKEN_987654321"
    sec_file.write_text(json.dumps({"accessToken": secret_token}), encoding="utf-8")

    # Point settings.yaml to our temp qce_security_file
    s_text = (project_dir / "config" / "settings.yaml").read_text(encoding="utf-8")
    s_text = s_text.replace("qce_security_file: null", f'qce_security_file: "{sec_file.as_posix()}"')
    atomic_write_text(project_dir / "config" / "settings.yaml", s_text)

    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-secret-value-never-print")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_API_KEY", raising=False)

    d1 = datetime(2026, 12, 13, 14, 0, tzinfo=SHANGHAI_TZ)
    d2 = datetime(2026, 12, 14, 15, 0, tzinfo=SHANGHAI_TZ)
    qce_mock = FakeQceClient(
        messages_by_group={
            "101": [
                _make_qce_text_msg("bf1", d1, "老师", "12月13日课堂作业通知", seq=1),
                _make_qce_text_msg("bf2", d2, "老师", "12月14日实验安排通知", seq=2),
            ]
        }
    )
    deps = CliDeps(
        qqdata_factory=lambda: FakeQqdataCli(),
        qce_factory=lambda s: qce_mock,
        now_fn=lambda: fixed_now,
    )

    rc_bf = cli_main(
        ["backfill", "--from", "2026-12-13", "--to", "2026-12-14", "--no-ai", "--no-notify"],
        deps=deps,
    )
    assert rc_bf == 0
    assert (project_dir / "digests" / "2026-12-13.html").is_file()
    assert (project_dir / "digests" / "2026-12-14.html").is_file()
    assert (project_dir / "digests" / "latest.html").is_file()

    # groups-sync updates existing metadata and inserts new group strictly as skip/disabled
    rc_sync = cli_main(["groups-sync"], deps=deps)
    assert rc_sync == 0
    reg = load_groups(project_dir / "config" / "groups.yaml")
    g101 = reg.get_group("101")
    g404 = reg.get_group("404")
    assert g101 is not None and g101.name == "编译原理课程群（新）" and g101.member_count == 125
    assert g404 is not None and g404.profile == GroupProfile.SKIP and g404.enabled is False
    assert not reg.is_allowed("404")

    # doctor --json checks everything and NEVER prints QCE token or API keys
    capsys.readouterr()
    rc_doc = cli_main(["doctor", "--json"], deps=deps)
    out = capsys.readouterr().out
    assert rc_doc == 0
    doc_payload = json.loads(out)
    assert doc_payload["qce_security_file"]["exists"] is True
    assert doc_payload["qce_security_file"]["access_token_present"] is True
    assert doc_payload["api_keys_present"]["DASHSCOPE_API_KEY"] is True
    assert doc_payload["api_keys_present"]["DEEPSEEK_API_KEY"] is False
    assert secret_token not in out
    assert "sk-secret-value-never-print" not in out


def test_scripts_open_digest_run_daily_and_ps1_hygiene(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_dir, data_dir = _seed_project_workspace(tmp_path, monkeypatch)
    digests_dir = project_dir / "digests"
    digests_dir.mkdir(parents=True, exist_ok=True)
    latest_html = digests_dir / "latest.html"
    dated_html = digests_dir / "2026-12-14.html"
    latest_html.write_text("<html>latest</html>", encoding="utf-8")
    dated_html.write_text("<html>2026-12-14</html>", encoding="utf-8")

    open_mod = _load_script_module("open_digest_mod", DEFAULT_PROJECT_ROOT / "scripts" / "open_digest.pyw")
    assert open_mod.resolve_target_html("qqdigest://open", digests_dir) == latest_html
    assert open_mod.resolve_target_html("qqdigest://date/2026-12-14", digests_dir) == dated_html
    assert open_mod.resolve_target_html("qqdigest://date/2026-12-99", digests_dir) == latest_html
    assert open_mod.resolve_target_html("qqdigest://date/../../etc/passwd", digests_dir) == latest_html
    latest_html.write_bytes(b"")
    (digests_dir / "2026-12-99.html").write_bytes(b"invalid date")
    (digests_dir / "2026-12-15.html").write_bytes(b"")
    assert open_mod.resolve_target_html("qqdigest://open", digests_dir) == dated_html
    assert open_mod.resolve_target_html("qqdigest://date/2026-12-99", digests_dir) == dated_html

    launched: list[Path] = []
    monkeypatch.setattr(open_mod, "launch_target", lambda p: launched.append(p))
    monkeypatch.setattr(open_mod, "PROJECT_ROOT", project_dir)
    assert open_mod.main(["qqdigest://date/2026-12-14"]) == 0
    assert launched == [dated_html]
    with pytest.raises(SystemExit) as help_exc:
        open_mod.main(["--help"])
    assert help_exc.value.code == 0

    # Verify run_daily.pyw catches uncaught exception -> writes log + triggers error toast
    run_daily_mod = _load_script_module("run_daily_mod", DEFAULT_PROJECT_ROOT / "scripts" / "run_daily.pyw")
    monkeypatch.setattr(run_daily_mod, "PROJECT_ROOT", project_dir)
    toast_hits: list[tuple[str, str]] = []
    import qq_digest.cli as cli_mod
    import qq_digest.notify as notify_mod

    monkeypatch.setattr(cli_mod, "main", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom-crash")))
    monkeypatch.setattr(
        notify_mod,
        "send_error_toast",
        lambda title, msg, **kw: toast_hits.append((title, msg)),
    )
    assert run_daily_mod.main(["run", "--since-cursor"]) == 1
    assert len(toast_hits) == 1
    assert "boom-crash" in toast_hits[0][1]
    assert (data_dir / "logs" / "daily.log").is_file()

    # Verify all PowerShell scripts obey PS 5.1 syntax (no &&, no Out-File, no BOM)
    for ps1_name in ("install_task.ps1", "run_daily.ps1"):
        ps1_path = DEFAULT_PROJECT_ROOT / "scripts" / ps1_name
        raw = ps1_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {ps1_path}"
        text = raw.decode("utf-8")
        assert "&&" not in text
        assert "Out-File" not in text

    if os.name == "nt":
        ps_check = (
            "$errors = $null; $tokens = $null; "
            "foreach ($f in @("
            f"'{(DEFAULT_PROJECT_ROOT / 'scripts' / 'install_task.ps1').as_posix()}', "
            f"'{(DEFAULT_PROJECT_ROOT / 'scripts' / 'run_daily.ps1').as_posix()}'"
            ")) { "
            "$null = [System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$tokens, [ref]$errors); "
            "if ($errors.Count -gt 0) { throw ($errors | Out-String) } }"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_check],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr

        for ps1_name in ("install_task.ps1", "run_daily.ps1"):
            help_proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(DEFAULT_PROJECT_ROOT / "scripts" / ps1_name),
                    "-Help",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            assert help_proc.returncode == 0, help_proc.stderr
            assert ps1_name in help_proc.stdout


def _daily_deps(qce, qqdata=None, *, hour=21):
    return CliDeps(
        qqdata_factory=lambda: qqdata or FakeQqdataCli(),
        qce_factory=lambda s: qce,
        now_fn=lambda: datetime(2026, 12, 15, hour, 0, 0, tzinfo=SHANGHAI_TZ),
        toast_sender=lambda *a, **kw: pytest.fail("Unexpected live notification"),
        error_toast_sender=lambda *a, **kw: pytest.fail("Unexpected failure notification"),
    )


def test_truncated_fallback_and_recovery_without_new_messages(tmp_path, monkeypatch):
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    fixed = datetime(2026, 12, 15, 19, tzinfo=SHANGHAI_TZ)
    qce = FakeQceClient(messages_by_group={"101": [
        _make_qce_text_msg("lab", fixed, "助教", "今晚 23:30 前交实验报告", at_all=True),
    ]}, failing_groups={"202"})
    fallback = FakeQqdataCli()
    fallback.fetch_group_jsonl = lambda *a, **kw: ([{
        "message_id": "truncated", "timestamp": fixed.isoformat(), "text": "部分消息，不能推进游标",
    }], True)
    deps = _daily_deps(qce, fallback)
    args = ["run", "--no-ai", "--no-notify"]
    assert cli_main(args, deps=deps) == 0
    store = StateStore(data/"state/digest_state.json", data/"state/run.lock")
    assert store.load().groups["202"].last_msg_id is None
    assert store.load().groups["202"].last_status == "error"
    assert store.load().groups["101"].last_msg_id == "lab"
    assert "抓取不完整" in (project/"digests/latest.html").read_text(encoding="utf-8")

    # The recovered group really is quiet. An unconditional no-new-messages skip
    # would permanently preserve the previous error banner.
    qce.failing_groups.clear()
    assert cli_main(args, deps=deps) == 0
    assert store.load().groups["202"].last_status == "ok"
    assert "抓取不完整" not in (project/"digests/latest.html").read_text(encoding="utf-8")
    assert "实验报告" in (project/"digests/latest.md").read_text(encoding="utf-8")


def test_scoped_reports_cannot_replace_all_groups_or_consume_their_cursor(tmp_path, monkeypatch):
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    now = datetime(2026, 12, 15, 18, tzinfo=SHANGHAI_TZ)
    qce = FakeQceClient(messages_by_group={"101": [
        _make_qce_text_msg("a", now, "老师", "明晚前提交报告", at_all=True),
    ]})
    deps = _daily_deps(qce)
    flags = ["--no-ai", "--no-notify"]
    assert cli_main(["run", *flags], deps=deps) == 0
    outputs = [data/"state/digest_state.json", data/"raw/day_cache_2026-12-15.json",
               *(project/"digests").glob("*.html"), *(project/"digests").glob("*.md")]
    before = {f: f.read_bytes() for f in outputs}
    qce.messages_by_group["101"].append(_make_qce_text_msg(
        "b", now + timedelta(hours=1), "老师", "调课到周四", seq=2, at_all=True,
    ))
    for cmd in (["run"], ["backfill", "--from", "2026-12-15", "--to", "2026-12-15"]):
        assert cli_main([*cmd, "--group", "101", *flags], deps=deps) == 0
        assert all(f.read_bytes() == old for f, old in before.items())
    assert "调课到周四" in next((project/"digests/filtered").glob("*.md")).read_text(encoding="utf-8")
    assert cli_main(["run", *flags], deps=deps) == 0
    assert "调课到周四" in (project/"digests/latest.md").read_text(encoding="utf-8")


def test_corrupt_daily_cache_does_not_replace_a_good_report_with_just_the_delta(tmp_path, monkeypatch):
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    now = datetime(2026, 12, 15, 17, tzinfo=SHANGHAI_TZ)
    qce = FakeQceClient(messages_by_group={"101": [
        _make_qce_text_msg("lab", now, "老师", "实验报告请尽快提交", at_all=True),
    ]})
    deps = _daily_deps(qce)
    args = ["run", "--no-ai", "--no-notify"]
    assert cli_main(args, deps=deps) == 0
    cache = data/"raw/day_cache_2026-12-15.json"
    cache.write_text('{"101": [', encoding="utf-8")
    qce.messages_by_group["101"].append(_make_qce_text_msg(
        "new", now + timedelta(hours=2), "老师", "教室变更通知", seq=2, at_all=True,
    ))
    state = data/"state/digest_state.json"
    before = state.read_bytes()
    assert cli_main(args, deps=deps) != 0
    assert state.read_bytes() == before
    assert "实验报告" in (project/"digests/latest.md").read_text(encoding="utf-8")
    assert cli_main([*args, "--force", "--hours", "24"], deps=deps) == 0
    assert "教室变更" in (project/"digests/latest.md").read_text(encoding="utf-8")


def test_empty_delta_must_not_hide_a_new_pin_or_lose_latest(tmp_path, monkeypatch):
    project, _ = _seed_project_workspace(tmp_path, monkeypatch)
    qce = FakeQceClient()
    deps = _daily_deps(qce)
    args = ["run", "--no-ai", "--no-notify"]
    assert cli_main(args, deps=deps) == 0
    qce.essence_by_group["101"] = [{
        "msgSeq": 11, "senderNick": "助教", "senderTime": int(deps.now_fn().timestamp()) - 120,
        "content": [{"type": "text", "data": {"text": "新增精华：期末报告提交位置"}}],
    }]
    assert cli_main(args, deps=deps) == 0
    assert "新增精华" in (project/"digests/latest.md").read_text(encoding="utf-8")
    (project/"digests/latest.html").unlink()
    assert cli_main(args, deps=deps) == 0
    assert (project/"digests/latest.html").is_file()


def test_calendar_history_uses_the_selected_day_without_relabeling_live_messages(tmp_path, monkeypatch):
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    day = datetime(2026, 12, 14, 0, tzinfo=SHANGHAI_TZ)
    qce = FakeQceClient(messages_by_group={"101": [
        _make_qce_text_msg("old", day - timedelta(seconds=1), "老师", "上一天通知", at_all=True),
        _make_qce_text_msg("early", day, "老师", "零点新通知", seq=2, at_all=True),
        _make_qce_text_msg("late", day + timedelta(days=1, seconds=-1), "老师", "晚间通知", seq=3, at_all=True),
        _make_qce_text_msg("new", day + timedelta(days=1), "老师", "下一天通知", seq=4, at_all=True),
    ]})
    deps = _daily_deps(qce)
    assert cli_main(["run", "--no-ai", "--no-notify"], deps=deps) == 0
    latest = project / "digests/latest.html"
    state = data / "state/digest_state.json"
    initial = latest.read_bytes(), state.read_bytes()
    for cmd, folder in (["run", "--no-notify"], project / "digests"), (["preview"], data / "preview"):
        assert cli_main([*cmd, "--date", "2026-12-14", "--no-ai"], deps=deps) == 0
        md = (folder / "2026-12-14.md").read_text(encoding="utf-8")
        assert "上一天通知" not in md and "下一天通知" not in md
        assert "零点新通知" in md and "晚间通知" in md
        assert initial == (latest.read_bytes(), state.read_bytes())
    assert cli_main(["run", "--date", "2026-12-18", "--no-notify"], deps=deps) == 2
    assert not (project / "digests/2026-12-18.html").exists()


def test_failed_markdown_render_keeps_previous_published_pair_and_cursor(tmp_path, monkeypatch):
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    qce = FakeQceClient()
    deps = _daily_deps(qce)
    args = ["run", "--no-ai", "--no-notify"]
    assert cli_main(args, deps=deps) == 0
    originals = [data / "state/digest_state.json", data / "raw/day_cache_2026-12-15.json",
                 *(project / "digests").glob("*.html"), *(project / "digests").glob("*.md")]
    before = {p: p.read_bytes() for p in originals}
    qce.messages_by_group["101"] = [_make_qce_text_msg(
        "new", deps.now_fn() - timedelta(minutes=3), "老师", "正在提交的通知", at_all=True,
    )]
    (project / "templates/digest.md.j2").write_text("{% broken %}", encoding="utf-8")
    assert cli_main(args, deps=deps) != 0
    assert all(p.read_bytes() == saved for p, saved in before.items())
    assert not list((project / "digests").rglob("*.tmp"))


def test_partial_file_write_restores_both_earlier_editions(tmp_path, monkeypatch):
    from qq_digest import cli
    from qq_digest.models import DailyDigest

    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    paths = DigestPaths(project, data)
    day = "2026-12-15"
    when = datetime(2026, 12, 15, 19, tzinfo=SHANGHAI_TZ)
    digest = DailyDigest(digest_date=day, generated_at=when, window_start=when-timedelta(days=1), window_end=when)
    html, md = paths.digest_html_for(day), paths.digest_md_for(day)
    for path in (paths.latest_html, paths.latest_md, html, md):
        atomic_write_text(path, "earlier-" + path.name)
    original_write = cli.atomic_write_bytes

    def unavailable(path, content):
        if path == paths.latest_md:
            raise PermissionError("simulated lock on the final output")
        original_write(path, content)

    monkeypatch.setattr(cli, "atomic_write_bytes", unavailable)
    with pytest.raises(PermissionError):
        cli._publish_digest(digest, paths, html, md, True)
    for path in (paths.latest_html, paths.latest_md, html, md):
        assert path.read_text(encoding="utf-8") == "earlier-" + path.name


def test_next_cli_digest_uses_feedback_from_the_desktop_reader(tmp_path, monkeypatch):
    """A real browser interaction must affect the next publication, even without an AI key."""
    import threading

    from qq_digest.reader import ReaderServer

    pw = pytest.importorskip("playwright.sync_api")
    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    paths = DigestPaths(project, data)
    morning = datetime(2026, 12, 15, 8, tzinfo=SHANGHAI_TZ)
    source = FakeQceClient(messages_by_group={"101": [
        _make_qce_text_msg("old", morning - timedelta(days=1), "助教", "编译调试工具的配置笔记，含示例。"),
        _make_qce_text_msg("first", morning, "助教", "绘画素材的目录结构和使用方法。"),
        _make_qce_text_msg("second", morning + timedelta(hours=4), "助教", "编译调试工具的常见问题和解决步骤。"),
        _make_qce_text_msg("alert", morning + timedelta(hours=8), "老师", "明早更换教室，请去三楼。", at_all=True),
    ]})
    deps = _daily_deps(source)
    run = ["run", "--hours", "24", "--no-notify", "--no-ai"]
    assert cli_main([*run, "--date", "2026-12-14"], deps=deps) == 0
    assert cli_main(["preview", "--hours", "24", "--no-ai"], deps=deps) == 0

    private = "很有用，多推这类。仅供自己查看的标记 91374"
    with ReaderServer(paths) as server, pw.sync_playwright() as playwright:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(reduced_motion="reduce")
            page.set_default_timeout(6000)
            page.goto((paths.preview_dir / "2026-12-15.html").as_uri())
            assert "绘画素材" in page.locator(".feature-card.useful strong").inner_text()
            page.goto(server.link(paths.digest_html_for("2026-12-14")))
            page.wait_for_selector("#storage-mode.ready")
            page.click('[data-view-tab="useful"]')
            page.click('[data-act="like"]')
            page.wait_for_selector('[data-act="like"][aria-pressed=true]')
            page.click('[data-act="comment"]')
            page.locator("textarea").fill(private)
            page.locator("textarea").press("Control+Enter")
            pw.expect(page.locator("#zone-useful .comment p")).to_have_text(private)
            assert server.store.read()[0].vote == 1

            assert cli_main(run, deps=deps) == 0
            page.goto(server.link(paths.latest_html))
            page.wait_for_selector("#storage-mode.ready")
            assert "编译调试" in page.locator(".feature-card.useful strong").inner_text()
            page.click('[data-view-tab="inbox"]')
            assert "更换教室" in page.locator("#inbox-list .inbox-title").inner_text()
            assert page.locator(".card [data-act='like'][aria-pressed='true']").count() == 0
            page.click('[data-view-tab="useful"]')
            assert "绘画素材" in page.locator("#zone-useful").inner_text()
            for edition in (paths.latest_html, paths.latest_md, paths.digest_html_for("2026-12-14")):
                assert "91374" not in edition.read_text(encoding="utf-8")
        finally:
            browser.close()
            server.shutdown()
            worker.join()


def test_reader_v3_endpoints_shared_assets_and_cli_curation_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import threading
    import httpx

    from qq_digest.feedback import DEFAULT_CURATION, DEFAULT_SHORTCUTS, FeedbackStore
    from qq_digest.reader import ReaderServer

    project, data = _seed_project_workspace(tmp_path, monkeypatch)
    paths = DigestPaths(project, data)
    now = datetime(2026, 12, 15, 20, 0, tzinfo=SHANGHAI_TZ)

    # Seed a message mentioning our nickname (Tester) from FakeQqdataCli
    qce = FakeQceClient(
        messages_by_group={
            "101": [
                _make_qce_text_msg("m_mention", now - timedelta(hours=1), "助教", "@Tester 看到请回复确认实验分组", seq=1, at_all=True),
            ]
        }
    )
    deps = _daily_deps(qce)
    assert cli_main(["run", "--hours", "24", "--no-ai", "--no-notify"], deps=deps) == 0

    # Shared art assets must exist next to digests/ and feedback DB must NOT be created needlessly
    for fname in ("campus-day.webp", "campus-night.webp", "chat-avatars.webp"):
        assert (project / "digests" / "assets" / "shared" / fname).is_file()
    assert not (data / "state" / "feedback.sqlite3").exists()

    # Day cache should have captured mentions_me from my_nickname ("Tester")
    cached_raw = json.loads((data / "raw" / "day_cache_2026-12-15.json").read_text(encoding="utf-8"))
    assert cached_raw["101"][0]["mentions_me"] is True

    # Also preview writes shared art assets under preview/assets/shared/
    assert cli_main(["preview", "--hours", "24", "--no-ai"], deps=deps) == 0
    assert (data / "preview" / "assets" / "shared" / "campus-day.webp").is_file()

    # Exercise all new ReaderServer endpoints + security checks
    with ReaderServer(paths) as server, httpx.Client(trust_env=False) as client:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = server.origin + server.prefix
            headers = {"Origin": server.origin}

            # Shared art serving works; traversal blocked
            r_art = client.get(base + "assets/shared/campus-day.webp")
            assert r_art.status_code == 200
            assert r_art.headers["content-type"].startswith("image/webp")
            assert client.get(base + "assets/shared/../../config/groups.yaml").status_code == 404
            assert client.get(base + "todos", headers={"Host": "evil.local"}).status_code == 404

            # GET /todos empty initially
            r_todos = client.get(base + "todos")
            assert r_todos.status_code == 200
            assert r_todos.json() == {"triage": {}, "todos": []}

            # POST /triage requires Origin + JSON + valid body
            assert client.post(base + "triage", json={"key": "k1", "action": "confirm"}).status_code == 403
            assert client.post(base + "triage", headers=headers, content="{}").status_code == 415
            assert client.post(base + "triage", headers=headers, json={"key": "k1", "action": "confirm"}).status_code == 400

            r_confirm = client.post(
                base + "triage",
                headers=headers,
                json={
                    "key": "k1",
                    "action": "confirm",
                    "item": {
                        "notice_key": "101:m_mention",
                        "chat_id": "101",
                        "chat_name": "编译原理课程群",
                        "title": "确认实验分组",
                        "summary": "@Tester 回复确认",
                        "source_day": "2026-12-15",
                        "anchor": "useful-u1",
                        "needs_reply": True,
                    },
                },
            )
            assert r_confirm.status_code == 200
            body_confirm = r_confirm.json()
            assert body_confirm["triage"] == {"k1": "confirmed"}
            assert len(body_confirm["todos"]) == 1 and body_confirm["todos"][0]["done"] is False

            # POST /todo toggle_done + 404 on unknown + delete
            r_toggle = client.post(base + "todo", headers=headers, json={"id": "k1", "action": "toggle_done"})
            assert r_toggle.status_code == 200
            assert r_toggle.json()["todos"][0]["done"] is True
            assert client.post(base + "todo", headers=headers, json={"id": "missing", "action": "toggle_done"}).status_code == 404
            r_del = client.post(base + "todo", headers=headers, json={"id": "k1", "action": "delete"})
            assert r_del.status_code == 200
            assert r_del.json()["todos"] == []

            # GET /settings & POST /settings + reset
            r_set = client.get(base + "settings")
            assert r_set.status_code == 200
            assert r_set.json()["shortcuts"] == DEFAULT_SHORTCUTS
            assert r_set.json()["curation"] == DEFAULT_CURATION

            r_save = client.post(
                base + "settings",
                headers=headers,
                json={
                    "shortcuts": {"next_item": "n"},
                    "curation": {"skip_self_participated": False, "custom_mute_keywords": ["拼车"]},
                },
            )
            assert r_save.status_code == 200
            assert r_save.json()["shortcuts"]["next_item"] == "n"
            assert r_save.json()["curation"]["skip_self_participated"] is False
            assert r_save.json()["curation"]["custom_mute_keywords"] == ["拼车"]

            # Duplicate shortcut rejected with 400
            assert client.post(base + "settings", headers=headers, json={"shortcuts": {"prev_item": "n"}}).status_code == 400

            # Reset action restores defaults
            r_reset = client.post(base + "settings", headers=headers, json={"action": "reset", "scope": "all"})
            assert r_reset.status_code == 200
            assert r_reset.json()["shortcuts"] == DEFAULT_SHORTCUTS
            assert r_reset.json()["curation"] == DEFAULT_CURATION
        finally:
            server.shutdown()
            worker.join()

    # Verify CLI reads saved curation settings cleanly without error
    FeedbackStore(paths.state_dir).save_settings(
        curation={"skip_self_participated": True, "block_carpool_ads": True, "custom_mute_keywords": ["广告"]}
    )
    assert cli_main(["run", "--hours", "24", "--force", "--no-ai", "--no-notify"], deps=deps) == 0


def test_doctor_and_groups_sync_work_with_qce_only_and_no_groups_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "proj"
    data = tmp_path / "data"
    (proj / "config").mkdir(parents=True)
    shutil.copy2(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml", proj / "config" / "settings.yaml")
    sec_file = tmp_path / "security.json"
    sec_file.write_text(json.dumps({"accessToken": "test-secret-token"}), encoding="utf-8")

    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(proj))
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(data))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")

    class _NoQqdata:
        def health(self, repair: bool = False) -> QqdataHealthResult:
            raise QqdataCommandError("qqdata not installed")

        def list_groups(self) -> list[dict[str, Any]]:
            raise QqdataCommandError("qqdata not installed")

    class _MockQce:
        def __init__(self, *_: Any, **__: Any) -> None:
            pass

        def __enter__(self) -> "_MockQce":
            return self

        def __exit__(self, *_: Any) -> None:
            pass

        def get_health(self) -> dict[str, Any]:
            return {"status": "healthy", "online": True}

        def list_groups(self) -> list[dict[str, Any]]:
            return [{"groupCode": "888001", "groupName": "新同步群", "memberCount": 25}]

    import qq_digest.cli as cli_mod

    monkeypatch.setattr(cli_mod, "resolve_qce_security_file", lambda *_: sec_file)

    deps = CliDeps(
        qqdata_factory=_NoQqdata,
        qce_factory=lambda settings: _MockQce(),
    )

    assert cli_main(["doctor", "--json"], deps=deps) == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["qce_http_health"]["ok"] is True
    assert doc_payload["groups"]["exists"] is False

    assert cli_main(["groups-sync"], deps=deps) == 0
    sync_out = capsys.readouterr().out
    assert "added_as_skip=1" in sync_out
    created = load_groups(proj / "config" / "groups.yaml")
    assert len(created.groups) == 1
    assert created.groups[0].chat_id == "888001"
    assert created.groups[0].profile == GroupProfile.SKIP
    assert created.groups[0].enabled is False
