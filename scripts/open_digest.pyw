# -*- coding: utf-8 -*-
"""Headless URI/protocol launcher for qqdigest://open and qqdigest://date/YYYY-MM-DD.

Resolves a ``qqdigest://`` URI or ``YYYY-MM-DD`` date to a local digest HTML
file (falling back to ``digests/latest.html`` or a friendly notice page) and
opens it via the local desktop reader or default browser.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from qq_digest import configure_utf8_stdio  # noqa: E402
from qq_digest.config import load_settings  # noqa: E402
from qq_digest.paths import atomic_write_text, build_paths, issue_dates  # noqa: E402
from qq_digest.reader import open_reader  # noqa: E402

configure_utf8_stdio()

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_digest_uri(raw_arg: str | None) -> tuple[str, str | None]:
    """Parse ``qqdigest://open`` or ``qqdigest://date/YYYY-MM-DD`` safely."""
    if not raw_arg:
        return ("latest", None)

    text = unquote(raw_arg.strip().strip('"').strip("'"))
    if not text:
        return ("latest", None)

    if _DATE_RE.fullmatch(text):
        return ("date", text)

    parsed = urlparse(text)
    if parsed.scheme.lower() != "qqdigest":
        return ("latest", None)

    host = parsed.netloc.strip().lower()
    segments = [seg for seg in parsed.path.split("/") if seg]

    if host in ("date", "open") and segments and _DATE_RE.fullmatch(segments[0]):
        return ("date", segments[0])
    if _DATE_RE.fullmatch(host):
        return ("date", host)
    if not host and len(segments) >= 2 and segments[0].lower() == "date" and _DATE_RE.fullmatch(segments[1]):
        return ("date", segments[1])
    return ("latest", None)


def _write_missing_digest_notice(logs_dir: Path, digests_dir: Path) -> Path:
    """Create a friendly external HTML notice when no digest has been generated yet."""
    notice_path = logs_dir / "no_digest.html"
    html = (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>尚未生成 QQ 群日报</title>"
        "<style>body{font-family:'Microsoft YaHei UI',sans-serif;max-width:640px;margin:4rem auto;"
        "padding:2rem;line-height:1.7;color:#1f2937;background:#f8fafc;}"
        ".card{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:1.5rem 2rem;}"
        "code{background:#f1f5f9;padding:0.15rem 0.4rem;border-radius:4px;}</style></head>"
        "<body><div class=\"card\"><h1>尚未生成 QQ 群日报</h1>"
        f"<p>暂未在 <code>{digests_dir}</code> 找到已生成的日报文件。</p>"
        "<p>你可以双击桌面快捷方式 <strong>立即生成QQ群日报</strong>，或在终端执行：</p>"
        "<pre><code>scripts\\run_daily.ps1 run --hours 24</code></pre>"
        "</div></body></html>"
    )
    atomic_write_text(notice_path, html)
    return notice_path


def resolve_target_html(
    raw_arg: str | None,
    digests_dir: Path,
    external_logs_dir: Path | None = None,
) -> Path:
    """Resolve the target HTML file with strict fallback to ``digests/latest.html``."""
    action, date_str = parse_digest_uri(raw_arg)
    dates = issue_dates(digests_dir)
    if action == "date" and date_str in dates:
        return digests_dir / f"{date_str}.html"

    latest_html = digests_dir / "latest.html"
    if latest_html.is_file() and latest_html.stat().st_size:
        return latest_html

    if dates:
        return digests_dir / f"{dates[-1]}.html"

    if external_logs_dir is not None:
        return _write_missing_digest_notice(external_logs_dir, digests_dir)
    return latest_html


def launch_target(target_path: Path) -> None:
    """Use the private desktop reader for reports, with a static file as a fallback."""
    paths = build_paths()
    if target_path.parent == paths.digests_dir:
        try:
            settings = load_settings(paths.settings_file)
            open_reader(build_paths(configured_data_dir=settings.runtime_data_dir), target_path)
            return
        except (OSError, ValueError):
            _append_log(paths.logs_dir, "Desktop reader unavailable. Opening offline copy.")
    if hasattr(os, "startfile"):
        os.startfile(str(target_path))
    else:
        webbrowser.open(target_path.resolve().as_uri())


def _append_log(logs_dir: Path, message: str) -> None:
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "open_digest.log"
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``open_digest.pyw``."""
    parser = argparse.ArgumentParser(
        prog="open_digest.pyw",
        description=(
            "Open a QQ group daily digest in the local desktop reader "
            "(supports qqdigest:// URIs and YYYY-MM-DD dates; falls back to latest.html)."
        ),
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Optional URI (qqdigest://open, qqdigest://date/YYYY-MM-DD) or date (YYYY-MM-DD).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parsed = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    raw_arg = parsed.target
    os.environ.setdefault("QQ_DIGEST_PROJECT_ROOT", str(PROJECT_ROOT))
    paths = build_paths()
    paths.ensure_runtime_dirs()

    try:
        target = resolve_target_html(raw_arg, paths.digests_dir, external_logs_dir=paths.logs_dir)
        launch_target(target)
        return 0
    except Exception as exc:
        _append_log(paths.logs_dir, f"Failed to open digest for arg={raw_arg!r}: {exc!r}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
