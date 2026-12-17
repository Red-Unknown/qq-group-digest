# -*- coding: utf-8 -*-
"""Headless pythonw.exe daily entrypoint running ``qq_digest.cli run --since-cursor``.

Invoked by the Windows Scheduled Task (``QQGroupDailyDigest``) and the Desktop
shortcut. Forwards any CLI arguments directly to ``qq_digest.cli.main``
(including ``--help`` / ``-h``), logs execution results to ``logs/daily.log``,
and triggers a Windows error Toast on uncaught exceptions.
"""

from __future__ import annotations

import os
import sys
import traceback
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from qq_digest import configure_utf8_stdio  # noqa: E402
from qq_digest.paths import build_paths  # noqa: E402

configure_utf8_stdio()


def _write_log(logs_dir: Path, message: str) -> Path:
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "daily.log"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(f"[{stamp}] {message}\n")
    return log_path


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("QQ_DIGEST_PROJECT_ROOT", str(PROJECT_ROOT))
    paths = build_paths()
    paths.ensure_runtime_dirs()
    cli_args = list(argv) if argv is not None else (sys.argv[1:] or ["run", "--since-cursor"])

    try:
        from qq_digest.cli import main as cli_main

        rc = cli_main(cli_args)
        _write_log(paths.logs_dir, f"Finished args={cli_args} exit_code={rc}")
        return rc
    except Exception as exc:
        tb = traceback.format_exc()
        log_path = _write_log(
            paths.logs_dir,
            f"Uncaught exception in run_daily.pyw ({type(exc).__name__}: {exc})\n{tb}",
        )
        try:
            from qq_digest.notify import send_error_toast

            send_error_toast(
                "QQ 群日报定时任务异常",
                f"{type(exc).__name__}: {exc}（详情见 {log_path.name}）",
            )
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
