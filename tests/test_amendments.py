# -*- coding: utf-8 -*-
"""Synthetic 2-day tests for cross-day reschedule, retraction, conflict, and ledger safety."""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

sys.dont_write_bytecode = True

import qq_digest.cli as cli_mod
from qq_digest.cli import CliDeps, main as cli_main
from qq_digest.config import load_settings
from qq_digest.ingest.qce_client import QceApiError
from qq_digest.ingest.qqdata_cli import QqdataHealthResult
from qq_digest.models import (
    DailyDigest,
    GroupConfig,
    GroupProfile,
    NormalizedMessage,
    NoticeAmendment,
    NoticeEvidence,
    SHANGHAI_TZ,
    UsefulCategory,
    UsefulEntry,
    UsefulImportance,
)
from qq_digest.notify.win_toast import ToastResult
from qq_digest.paths import DEFAULT_PROJECT_ROOT, DigestPaths, atomic_write_text
from qq_digest.pipeline import (
    NoticeLedger,
    NoticeLedgerStore,
    prefilter_messages,
    reconcile_cross_day_notices,
    segment_threads,
)
from qq_digest.ai import synthesize_digest_detailed
from qq_digest.render import render_html_digest, render_markdown_digest

GROUP_A = GroupConfig(chat_id="101", name="编译原理课程群", profile=GroupProfile.STUDY_NOTICE)
GROUP_B = GroupConfig(chat_id="202", name="操作系统课程群", profile=GroupProfile.STUDY_NOTICE)
DAY1 = datetime(2026, 12, 15, 10, 0, tzinfo=SHANGHAI_TZ)
DAY2 = datetime(2026, 12, 16, 10, 0, tzinfo=SHANGHAI_TZ)


def _msg(
    mid: str,
    text: str,
    ts: datetime,
    *,
    group: GroupConfig = GROUP_A,
    seq: int = 1,
    sender: str = "助教",
    msg_type: str = "text",
    reply_to_id: str | None = None,
    reply_to_seq: int | None = None,
    reply_preview: str = "",
    reply_sender: str = "",
    is_at_all: bool = False,
) -> NormalizedMessage:
    return NormalizedMessage(
        message_id=mid,
        msg_seq=seq,
        chat_id=group.chat_id,
        chat_name=group.name,
        profile=group.profile,
        timestamp=ts,
        sender_name=sender,
        msg_type=msg_type,  # type: ignore[arg-type]
        text=text,
        reply_to_id=reply_to_id,
        reply_to_seq=reply_to_seq,
        reply_preview=reply_preview,
        reply_sender=reply_sender,
        is_at_all=is_at_all,
    )


def _compile_day(
    digest_date: str,
    window_start: datetime,
    window_end: datetime,
    groups: list[GroupConfig],
    msgs_by_group: dict[str, list[NormalizedMessage]],
    *,
    group_errors: dict[str, str] | None = None,
) -> DailyDigest:
    settings = load_settings(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml")
    pfs = {
        g.chat_id: prefilter_messages(msgs_by_group.get(g.chat_id, []), g)
        for g in groups
    }
    threads = {
        g.chat_id: segment_threads(pfs[g.chat_id].kept_messages, g, settings.pipeline)
        for g in groups
    }
    return synthesize_digest_detailed(
        digest_date=digest_date,
        window_start=window_start,
        window_end=window_end,
        groups=groups,
        prefilter_results=pfs,
        threads_by_group=threads,
        media_map={},
        vlm_annotations={},
        settings=settings,
        no_ai=True,
        group_errors=group_errors or {},
    ).digest


def test_confirmed_reschedule_via_explicit_reply_updates_effective_deadline():
    day1_msg = _msg("m1", "通知：作业甲周五 18:00 截止，请按时提交。", DAY1, seq=10, is_at_all=True)
    d1 = _compile_day("2026-12-15", DAY1, DAY1.replace(hour=23), [GROUP_A], {"101": [day1_msg]})
    amends1, ledger1 = reconcile_cross_day_notices(
        digest=d1, messages_by_group={"101": [day1_msg]}, group_errors={}, ledger=NoticeLedger()
    )
    assert not amends1
    assert len(ledger1.notices) == 1
    tracked = next(iter(ledger1.notices.values()))
    assert tracked.effective_deadline == "周五 18:00"

    day2_msg = _msg(
        "m2",
        "作业甲改为周日 18:00 截止，请互相转告。",
        DAY2,
        seq=20,
        msg_type="reply",
        reply_to_id="m1",
        reply_to_seq=10,
        reply_sender="助教",
    )
    d2 = _compile_day("2026-12-16", DAY2, DAY2.replace(hour=23), [GROUP_A], {"101": [day2_msg]})
    amends2, ledger2 = reconcile_cross_day_notices(
        digest=d2, messages_by_group={"101": [day2_msg]}, group_errors={}, ledger=ledger1
    )
    assert len(amends2) == 1
    a = amends2[0]
    assert a.status == "confirmed_reschedule"
    assert a.previous_deadline == "周五 18:00"
    assert a.effective_deadline == "周日 18:00"
    assert a.match_basis == "reply_id"
    assert a.origin_evidence.message_ids == ["m1"]
    assert a.update_evidence is not None and a.update_evidence.message_ids == ["m2"]
    assert ledger2.notices[tracked.notice_key].effective_deadline == "周日 18:00"
    assert ledger2.notices[tracked.notice_key].previous_deadlines == ["周五 18:00"]


def test_confirmed_retraction_beats_same_day_speculation_and_speculation_alone_is_conflict():
    day1_msg = _msg("m1", "通知：作业甲周五 18:00 截止。", DAY1, seq=10, is_at_all=True)
    d1 = _compile_day("2026-12-15", DAY1, DAY1.replace(hour=23), [GROUP_A], {"101": [day1_msg]})
    _, ledger1 = reconcile_cross_day_notices(
        digest=d1, messages_by_group={"101": [day1_msg]}, group_errors={}, ledger=NoticeLedger()
    )

    retract_msg = _msg(
        "m2", "作业甲取消提交，原截止时间作废。", DAY2, seq=21, msg_type="reply", reply_to_id="m1"
    )
    spec_msg = _msg(
        "m3", "周日可能改吧？", DAY2 + timedelta(minutes=10), seq=22, msg_type="reply", reply_to_id="m1", sender="同学甲"
    )
    d2 = _compile_day(
        "2026-12-16", DAY2, DAY2.replace(hour=23), [GROUP_A], {"101": [retract_msg, spec_msg]}
    )
    amends2, ledger2 = reconcile_cross_day_notices(
        digest=d2, messages_by_group={"101": [retract_msg, spec_msg]}, group_errors={}, ledger=ledger1
    )
    assert len(amends2) == 1
    assert amends2[0].status == "retracted"
    assert amends2[0].effective_deadline is None
    assert amends2[0].previous_deadline == "周五 18:00"
    assert next(iter(ledger2.notices.values())).status == "retracted"

    # Standalone speculation must NOT overwrite old effective deadline.
    d2_spec = _compile_day("2026-12-16", DAY2, DAY2.replace(hour=23), [GROUP_A], {"101": [spec_msg]})
    amends_spec, ledger_spec = reconcile_cross_day_notices(
        digest=d2_spec, messages_by_group={"101": [spec_msg]}, group_errors={}, ledger=ledger1
    )
    assert len(amends_spec) == 1
    assert amends_spec[0].status == "conflict"
    assert amends_spec[0].effective_deadline == "周五 18:00"
    assert next(iter(ledger_spec.notices.values())).effective_deadline == "周五 18:00"


def test_ambiguous_relative_tomorrow_is_never_guessed():
    day1_msg = _msg("m1", "通知：作业甲周五 18:00 截止。", DAY1, seq=10, is_at_all=True)
    d1 = _compile_day("2026-12-15", DAY1, DAY1.replace(hour=23), [GROUP_A], {"101": [day1_msg]})
    _, ledger1 = reconcile_cross_day_notices(
        digest=d1, messages_by_group={"101": [day1_msg]}, group_errors={}, ledger=NoticeLedger()
    )

    rel_msg = _msg("m2", "作业甲改到明天 18:00 截止。", DAY2, seq=20, msg_type="reply", reply_to_id="m1")
    d2 = _compile_day("2026-12-16", DAY2, DAY2.replace(hour=23), [GROUP_A], {"101": [rel_msg]})
    amends2, ledger2 = reconcile_cross_day_notices(
        digest=d2, messages_by_group={"101": [rel_msg]}, group_errors={}, ledger=ledger1
    )
    assert len(amends2) == 1
    assert amends2[0].status == "conflict"
    assert amends2[0].effective_deadline == "周五 18:00"
    assert next(iter(ledger2.notices.values())).effective_deadline == "周五 18:00"


def test_no_cross_group_merge_and_bare_title_similarity_does_not_link():
    day1_msg = _msg("m1", "通知：作业甲周五 18:00 截止。", DAY1, group=GROUP_A, seq=10, is_at_all=True)
    d1 = _compile_day("2026-12-15", DAY1, DAY1.replace(hour=23), [GROUP_A, GROUP_B], {"101": [day1_msg]})
    _, ledger1 = reconcile_cross_day_notices(
        digest=d1, messages_by_group={"101": [day1_msg], "202": []}, group_errors={}, ledger=NoticeLedger()
    )

    # Group B mentions the exact same homework name -> must NOT amend Group A.
    other_group_msg = _msg("b1", "作业甲改为周日 18:00 截止。", DAY2, group=GROUP_B, seq=50, is_at_all=True)
    # Group A generic unrelated message without reply or event_id -> must NOT falsely link.
    same_group_unrelated = _msg("a2", "今天大家复习得怎么样，作业挺多的。", DAY2, group=GROUP_A, seq=51)
    d2 = _compile_day(
        "2026-12-16",
        DAY2,
        DAY2.replace(hour=23),
        [GROUP_A, GROUP_B],
        {"101": [same_group_unrelated], "202": [other_group_msg]},
    )
    amends2, _ = reconcile_cross_day_notices(
        digest=d2,
        messages_by_group={"101": [same_group_unrelated], "202": [other_group_msg]},
        group_errors={},
        ledger=ledger1,
    )
    assert amends2 == []


def test_group_collection_failure_emits_coverage_incomplete_and_keeps_deadline():
    day1_msg = _msg("m1", "通知：作业甲周五 18:00 截止。", DAY1, seq=10, is_at_all=True)
    d1 = _compile_day("2026-12-15", DAY1, DAY1.replace(hour=23), [GROUP_A], {"101": [day1_msg]})
    _, ledger1 = reconcile_cross_day_notices(
        digest=d1, messages_by_group={"101": [day1_msg]}, group_errors={}, ledger=NoticeLedger()
    )

    d2 = _compile_day("2026-12-16", DAY2, DAY2.replace(hour=23), [GROUP_A], {"101": []}, group_errors={"101": "QCE timeout"})
    amends2, ledger2 = reconcile_cross_day_notices(
        digest=d2, messages_by_group={"101": []}, group_errors={"101": "QCE timeout"}, ledger=ledger1
    )
    assert len(amends2) == 1
    assert amends2[0].status == "coverage_incomplete"
    assert amends2[0].effective_deadline == "周五 18:00"
    assert amends2[0].match_basis == "group_error"
    assert next(iter(ledger2.notices.values())).effective_deadline == "周五 18:00"


def _seed_cli_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project_dir = tmp_path / "vault_project"
    data_dir = tmp_path / "external_runtime"
    (project_dir / "config").mkdir(parents=True, exist_ok=True)
    shutil.copy2(DEFAULT_PROJECT_ROOT / "config" / "settings.yaml", project_dir / "config" / "settings.yaml")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", project_dir / "templates")
    atomic_write_text(
        project_dir / "config" / "groups.yaml",
        (
            "schema_version: 1\n"
            'unlisted_policy: "skip"\n'
            "denylist_chat_ids: []\n"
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
        ),
    )
    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(project_dir))
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(data_dir))
    return project_dir, data_dir


class _MockQqdata:
    def ensure_ready(self, **_: Any) -> QqdataHealthResult:
        return QqdataHealthResult(reachable=True, authenticated=True, online=True, uin="12345")


class _MockQce:
    def __init__(self, batches: dict[str, list[dict[str, Any]]]) -> None:
        self.batches = batches

    def __enter__(self) -> "_MockQce":
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def wait_for_ready(self, **_: Any) -> dict[str, Any]:
        return {"status": "healthy", "online": True}

    def fetch_messages(self, chat_id: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return list(self.batches.get(chat_id, []))

    def get_group_essence(self, *_: Any) -> list[dict[str, Any]]:
        return []


def test_cli_commit_boundaries_idempotent_rerun_and_publish_failure_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    project_dir, data_dir = _seed_cli_workspace(tmp_path, monkeypatch)
    day1_raw = {
        "msgId": "m1",
        "msgSeq": "10",
        "msgTime": str(int(DAY1.timestamp())),
        "sendNickName": "助教",
        "elements": [{"textElement": {"content": "通知：作业甲周五 18:00 截止。", "atType": 1}}],
    }
    day2_raw = {
        "msgId": "m2",
        "msgSeq": "20",
        "msgTime": str(int(DAY2.timestamp())),
        "sendNickName": "助教",
        "elements": [
            {"replyElement": {"replayMsgId": "m1", "replayMsgSeq": 10, "sourceMsgText": "通知：作业甲周五 18:00 截止。"}},
            {"textElement": {"content": "作业甲改为周日 18:00 截止。", "atType": 0}},
        ],
    }
    now_ref = {"now": DAY1.replace(hour=21)}
    qce_ref = {"batches": {"101": [day1_raw], "202": []}}

    deps = CliDeps(
        qqdata_factory=_MockQqdata,  # type: ignore[arg-type]
        qce_factory=lambda _s: _MockQce(qce_ref["batches"]),  # type: ignore[arg-type]
        toast_sender=lambda *a, **kw: ToastResult(sent=True, launch_uri="", xml="", command=[]),
        now_fn=lambda: now_ref["now"],
    )

    # Day 1 official run commits ledger.
    assert cli_main(["run", "--hours", "24", "--no-ai", "--no-notify"], deps=deps) == 0
    ledger_path = data_dir / "state" / "notice_ledger.json"
    assert ledger_path.is_file()
    ledger_d1 = NoticeLedgerStore(ledger_path).load()
    assert ledger_d1.last_committed_date == "2026-12-15"
    assert next(iter(ledger_d1.notices.values())).effective_deadline == "周五 18:00"

    # Day 2 preview, --group, and backfill must NOT mutate official ledger.
    now_ref["now"] = DAY2.replace(hour=21)
    qce_ref["batches"] = {"101": [day2_raw], "202": []}
    assert cli_main(["preview", "--hours", "24", "--no-ai"], deps=deps) == 0
    assert cli_main(["run", "--hours", "24", "--group", "101", "--no-ai", "--no-notify"], deps=deps) == 0
    assert cli_main(["backfill", "--from", "2026-12-16", "--to", "2026-12-16", "--no-ai", "--no-notify"], deps=deps) == 0
    ledger_after_unofficial = NoticeLedgerStore(ledger_path).load()
    assert ledger_after_unofficial.last_committed_date == "2026-12-15"
    assert next(iter(ledger_after_unofficial.notices.values())).effective_deadline == "周五 18:00"

    # Publish failure on Day 2 must NOT advance digest_state.json or notice_ledger.json.
    state_before = (data_dir / "state" / "digest_state.json").read_text(encoding="utf-8")
    ledger_before = ledger_path.read_text(encoding="utf-8")

    def _fail_publish(*_: Any, **__: Any) -> tuple[int, int]:
        raise OSError("disk full")

    monkeypatch.setattr(cli_mod, "_publish_digest", _fail_publish)
    assert cli_main(["run", "--hours", "24", "--force", "--no-ai", "--no-notify"], deps=deps) == 1
    assert (data_dir / "state" / "digest_state.json").read_text(encoding="utf-8") == state_before
    assert ledger_path.read_text(encoding="utf-8") == ledger_before

    # Restore publish, run Day 2 twice (idempotent rerun) -> zero duplicate amendments.
    monkeypatch.undo()
    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(project_dir))
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(data_dir))
    assert cli_main(["run", "--hours", "24", "--force", "--no-ai", "--no-notify"], deps=deps) == 0
    html_once = (project_dir / "digests" / "2026-12-16.html").read_text(encoding="utf-8")
    assert html_once.count('class="amendment-item ') == 1
    assert "周日 18:00" in html_once
    assert cli_main(["run", "--hours", "24", "--force", "--no-ai", "--no-notify"], deps=deps) == 0
    html_twice = (project_dir / "digests" / "2026-12-16.html").read_text(encoding="utf-8")
    assert html_twice.count('class="amendment-item ') == 1
    ledger_d2 = NoticeLedgerStore(ledger_path).load()
    assert ledger_d2.last_committed_date == "2026-12-16"
    assert next(iter(ledger_d2.notices.values())).previous_deadlines == ["周五 18:00"]


def test_cross_day_amendments_render_cleanly_in_html_md_and_chromium(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")
    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    shutil.copytree(DEFAULT_PROJECT_ROOT / "templates", paths.templates_dir)

    origin = NoticeEvidence(
        digest_date="2026-12-15",
        chat_id="101",
        chat_name="编译原理课程群",
        message_ids=["m1"],
        sender="助教",
        timestamp="12-15 10:00",
        excerpt="作业甲周五 18:00 截止",
        deadline_text="周五 18:00",
    )
    update = NoticeEvidence(
        digest_date="2026-12-16",
        chat_id="101",
        chat_name="编译原理课程群",
        message_ids=["m2"],
        sender="助教",
        timestamp="12-16 09:30",
        excerpt="作业甲改为周日 18:00 截止",
        deadline_text="周日 18:00",
    )
    digest = DailyDigest(
        digest_date="2026-12-16",
        generated_at=DAY2,
        window_start=DAY2,
        window_end=DAY2.replace(hour=23),
        useful_entries=[
            UsefulEntry(
                entry_id="u1",
                title="作业甲改为周日截止",
                summary="明确改期至周日 18:00。",
                category=UsefulCategory.NOTICE_DDL,
                importance=UsefulImportance.URGENT,
                chat_id="101",
                chat_name="编译原理课程群",
                timestamp_range="09:30",
                deadline_text="周日 18:00",
                source_message_ids=["m2"],
            )
        ],
        notice_amendments=[
            NoticeAmendment(
                amendment_id="a1",
                notice_key="101:m1",
                chat_id="101",
                chat_name="编译原理课程群",
                title="作业甲截止通知",
                status="confirmed_reschedule",
                previous_deadline="周五 18:00",
                effective_deadline="周日 18:00",
                summary="「作业甲截止通知」已明确改期为 周日 18:00（原 周五 18:00 已替代）。",
                origin_evidence=origin,
                update_evidence=update,
                linked_entry_id="u1",
                match_basis="reply_id",
            ),
            NoticeAmendment(
                amendment_id="a2",
                notice_key="101:m9",
                chat_id="101",
                chat_name="编译原理课程群",
                title="实验二提交",
                status="retracted",
                previous_deadline="周六 12:00",
                effective_deadline=None,
                summary="「实验二提交」已明确撤回/取消（原 周六 12:00 作废）。",
                origin_evidence=origin,
                update_evidence=update,
                match_basis="reply_id",
            ),
            NoticeAmendment(
                amendment_id="a3",
                notice_key="101:m10",
                chat_id="101",
                chat_name="编译原理课程群",
                title="期中测验安排",
                status="conflict",
                previous_deadline="下周三 14:00",
                effective_deadline="下周三 14:00",
                summary="出现待确认变更，暂保留原有效时间（下周三 14:00）。",
                origin_evidence=origin,
                update_evidence=update,
                match_basis="reply_id",
            ),
            NoticeAmendment(
                amendment_id="a4",
                notice_key="202:m11",
                chat_id="202",
                chat_name="操作系统课程群",
                title="实验三通知",
                status="coverage_incomplete",
                previous_deadline="周日 20:00",
                effective_deadline="周日 20:00",
                summary="今日抓取不完整，暂保留原时间（周日 20:00）。",
                origin_evidence=origin,
                update_evidence=None,
                match_basis="group_error",
            ),
        ],
    )

    html_path = render_html_digest(digest, paths).dated_path
    md_text = render_markdown_digest(digest, paths).dated_path.read_text(encoding="utf-8")
    assert "跨日变更与核对" in md_text
    assert "作业甲周五 18:00 截止" in md_text
    assert "作业甲改为周日 18:00 截止" in md_text

    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        errors: list[str] = []
        for vw, vh in [(1280, 860), (390, 844)]:
            page = browser.new_page(viewport={"width": vw, "height": vh}, reduced_motion="reduce")
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(html_path.as_uri())
            page.click('[data-view-tab="inbox"]')
            assert page.locator("#cross-day-amendments .amendment-item").count() == 4
            page.locator("#cross-day-amendments .amendment-evidence summary").first.click()
            assert "作业甲周五 18:00 截止" in page.locator("#cross-day-amendments .evidence-box").first.inner_text()
            overflow = page.evaluate("() => document.documentElement.scrollWidth > document.documentElement.clientWidth")
            assert not overflow, f"Horizontal overflow at {vw}x{vh}"
            page.close()
        browser.close()
        assert not errors


def test_global_todos_sync_with_cross_day_ledger_reschedule_retract_and_conflict(tmp_path: Path):
    import threading
    import httpx

    from qq_digest.feedback import FeedbackStore
    from qq_digest.pipeline.amendments import TrackedNotice
    from qq_digest.reader import ReaderServer

    paths = DigestPaths(tmp_path / "project", tmp_path / "runtime")
    paths.digests_dir.mkdir(parents=True, exist_ok=True)
    fb = FeedbackStore(paths.state_dir)

    # Confirm 4 todos: (1) direct notice_key reschedule, (2) source_message_ids fallback retraction,
    # (3) same-group title fallback conflict, (4) different-group same title MUST NOT match!
    fb.apply_triage(
        "t_resched",
        "confirm",
        {
            "notice_key": "101:m1",
            "chat_id": "101",
            "chat_name": "编译原理课程群",
            "title": "作业甲截止",
            "deadline_text": "周五 18:00",
            "source_day": "2026-12-15",
            "anchor": "useful-u1",
        },
    )
    fb.apply_triage(
        "t_retract",
        "confirm",
        {
            "notice_key": "",
            "chat_id": "101",
            "chat_name": "编译原理课程群",
            "title": "实验二提交",
            "deadline_text": "周六 12:00",
            "source_day": "2026-12-15",
            "source_message_ids": ["m9"],
        },
    )
    fb.apply_triage(
        "t_conflict",
        "confirm",
        {
            "notice_key": "",
            "chat_id": "101",
            "chat_name": "编译原理课程群",
            "title": "期中测验安排",
            "deadline_text": "下周三 14:00",
            "source_day": "2026-12-15",
        },
    )
    fb.apply_triage(
        "t_other_group",
        "confirm",
        {
            "notice_key": "",
            "chat_id": "202",
            "chat_name": "操作系统课程群",
            "title": "期中测验安排",
            "deadline_text": "下周四 10:00",
            "source_day": "2026-12-15",
        },
    )

    origin1 = NoticeEvidence(digest_date="2026-12-15", chat_id="101", chat_name="编译原理课程群", message_ids=["m1"], excerpt="原定周五 18:00 截止")
    latest1 = NoticeEvidence(digest_date="2026-12-16", chat_id="101", chat_name="编译原理课程群", message_ids=["m2"], excerpt="改期至周日 18:00 截止", deadline_text="周日 18:00")
    origin2 = NoticeEvidence(digest_date="2026-12-15", chat_id="101", chat_name="编译原理课程群", message_ids=["m9"], excerpt="原定周六 12:00 提交")
    latest2 = NoticeEvidence(digest_date="2026-12-16", chat_id="101", chat_name="编译原理课程群", message_ids=["m10"], excerpt="实验二已取消提交")
    origin3 = NoticeEvidence(digest_date="2026-12-15", chat_id="101", chat_name="编译原理课程群", message_ids=["m20"], excerpt="原定下周三 14:00 测验")
    latest3 = NoticeEvidence(digest_date="2026-12-16", chat_id="101", chat_name="编译原理课程群", message_ids=["m21"], excerpt="听说可能改成周五？")

    ledger = NoticeLedger(
        last_committed_date="2026-12-16",
        notices={
            "101:m1": TrackedNotice(
                notice_key="101:m1",
                chat_id="101",
                chat_name="编译原理课程群",
                title="作业甲截止",
                status="rescheduled",
                effective_deadline="周日 18:00",
                previous_deadlines=["周五 18:00"],
                origin=origin1,
                latest=latest1,
                source_message_ids=["m1", "m2"],
                last_digest_date="2026-12-16",
            ),
            "101:m9": TrackedNotice(
                notice_key="101:m9",
                chat_id="101",
                chat_name="编译原理课程群",
                title="实验二提交",
                status="retracted",
                effective_deadline=None,
                previous_deadlines=["周六 12:00"],
                origin=origin2,
                latest=latest2,
                source_message_ids=["m9", "m10"],
                last_digest_date="2026-12-16",
            ),
            "101:m20": TrackedNotice(
                notice_key="101:m20",
                chat_id="101",
                chat_name="编译原理课程群",
                title="期中测验安排",
                status="conflict",
                effective_deadline="下周三 14:00",
                previous_deadlines=[],
                origin=origin3,
                latest=latest3,
                source_message_ids=["m20", "m21"],
                last_digest_date="2026-12-16",
            ),
        },
    )
    NoticeLedgerStore(paths.notice_ledger_file).save(ledger)

    # Verify GET /todos via ReaderServer auto-syncs all rows from notice_ledger.json!
    with ReaderServer(paths) as server, httpx.Client(trust_env=False) as client:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            resp = client.get(server.origin + server.prefix + "todos")
            assert resp.status_code == 200
            payload = resp.json()
            by_id = {t["id"]: t for t in payload["todos"]}

            assert by_id["t_resched"]["deadline_text"] == "周日 18:00"
            assert by_id["t_resched"]["previous_deadlines"] == ["周五 18:00"]
            assert by_id["t_resched"]["amendment_status"] == "confirmed_reschedule"
            assert "改期至周日" in by_id["t_resched"]["update_excerpt"]

            assert by_id["t_retract"]["deadline_text"] == ""
            assert by_id["t_retract"]["previous_deadlines"] == ["周六 12:00"]
            assert by_id["t_retract"]["amendment_status"] == "retracted"
            assert "已取消" in by_id["t_retract"]["update_excerpt"]

            assert by_id["t_conflict"]["deadline_text"] == "下周三 14:00"
            assert by_id["t_conflict"]["amendment_status"] == "conflict"
            assert "可能改成周五" in by_id["t_conflict"]["update_excerpt"]

            # Different group with same title MUST remain untouched!
            assert by_id["t_other_group"]["deadline_text"] == "下周四 10:00"
            assert by_id["t_other_group"]["amendment_status"] == ""
        finally:
            server.shutdown()
            worker.join()
