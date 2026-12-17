# -*- coding: utf-8 -*-
"""Headless Windows 11 WinRT Toast notifier using PowerShell AUMID and XML escaping."""

from __future__ import annotations

import base64
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from ..config import AppSettings
from ..models import DailyDigest
from ..paths import DigestPaths, build_paths

POWERSHELL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
_XML_ATTR_ENTITIES = {'"': "&quot;", "'": "&apos;"}


@dataclass(frozen=True)
class ToastResult:
    """Outcome and reproducible payload of a Toast notification dispatch."""

    sent: bool
    launch_uri: str
    xml: str
    command: list[str]
    error: str | None = None


def _xml_text(value: str) -> str:
    return xml_escape(" ".join(str(value or "").splitlines()).strip())


def _xml_attr(value: str) -> str:
    return xml_escape(str(value or ""), _XML_ATTR_ENTITIES)


def _truncate(text: str, limit: int = 90) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def is_protocol_registered(scheme: str = "qqdigest") -> bool:
    """Return True when HKCU URI protocol ``scheme`` is registered on Windows."""
    if os.name != "nt" or not scheme:
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{scheme}"):
            return True
    except OSError:
        return False


def _resolve_html_launch_uri(
    html_path: Path,
    scheme: str = "qqdigest",
    digest_date: str | None = None,
) -> str:
    if scheme and is_protocol_registered(scheme):
        if digest_date:
            return f"{scheme}://date/{digest_date}"
        return f"{scheme}://open"
    return html_path.resolve().as_uri()


def _build_obsidian_uri(vault_name: str, vault_rel_path: str) -> str:
    vault_q = quote(vault_name.strip(), safe="")
    file_q = quote(vault_rel_path.strip().lstrip("/").replace("\\", "/"), safe="/")
    return f"obsidian://open?vault={vault_q}&file={file_q}"


def build_digest_toast_xml(
    digest: DailyDigest,
    html_path: Path,
    *,
    scheme: str = "qqdigest",
    obsidian_vault_name: str | None = None,
    obsidian_rel_path: str | None = None,
    use_protocol_override: bool | None = None,
) -> tuple[str, str]:
    """Build escaped WinRT Toast XML and return ``(xml_string, launch_uri)``."""
    use_protocol = (
        use_protocol_override
        if use_protocol_override is not None
        else bool(scheme and is_protocol_registered(scheme))
    )
    if use_protocol:
        launch_uri = f"{scheme}://date/{digest.digest_date}" if digest.digest_date else f"{scheme}://open"
    else:
        launch_uri = html_path.resolve().as_uri()

    vault_name = (obsidian_vault_name or "").strip()
    actions = [
        f'    <action activationType="protocol" arguments="{_xml_attr(launch_uri)}" content="打开图文日报" />',
    ]
    if vault_name:
        rel_path = (obsidian_rel_path or "digests/latest.md").strip() or "digests/latest.md"
        obsidian_uri = _build_obsidian_uri(vault_name, rel_path)
        actions.append(
            f'    <action activationType="protocol" arguments="{_xml_attr(obsidian_uri)}" content="Obsidian 查看" />'
        )
    actions_xml = "\n".join(actions)

    title = f"QQ 群日报 · {digest.digest_date}"
    if digest.highlights.urgent_notices:
        line1 = f"必看：{digest.highlights.urgent_notices[0]}"
    elif digest.highlights.top_useful_takeaway:
        line1 = f"干货：{digest.highlights.top_useful_takeaway}"
    else:
        line1 = digest.highlights.no_urgent_notice_message

    if digest.highlights.top_fun_highlight:
        line2 = f"一乐：{digest.highlights.top_fun_highlight}"
    else:
        u_cnt = len(digest.useful_entries)
        f_cnt = len(digest.fun_entries)
        line2 = f"有益 {u_cnt} 条 · 有趣 {f_cnt} 条 · 点击休息 2 分钟"

    xml_str = (
        f'<toast launch="{_xml_attr(launch_uri)}" activationType="protocol">\n'
        "  <visual>\n"
        '    <binding template="ToastGeneric">\n'
        f"      <text>{_xml_text(_truncate(title, 60))}</text>\n"
        f"      <text>{_xml_text(_truncate(line1, 88))}</text>\n"
        f"      <text>{_xml_text(_truncate(line2, 88))}</text>\n"
        "    </binding>\n"
        "  </visual>\n"
        "  <actions>\n"
        f"{actions_xml}\n"
        "  </actions>\n"
        "</toast>"
    )
    return xml_str, launch_uri


def build_error_toast_xml(
    title: str,
    message: str,
    *,
    launch_uri: str | None = None,
) -> str:
    """Build escaped WinRT Toast XML for unattended errors (e.g. login_required)."""
    launch_attr = (
        f' launch="{_xml_attr(launch_uri)}" activationType="protocol"'
        if launch_uri
        else ""
    )
    return (
        f"<toast{launch_attr}>\n"
        "  <visual>\n"
        '    <binding template="ToastGeneric">\n'
        f"      <text>{_xml_text(_truncate(title, 64))}</text>\n"
        f"      <text>{_xml_text(_truncate(message, 120))}</text>\n"
        "    </binding>\n"
        "  </visual>\n"
        "</toast>"
    )


def build_powershell_toast_command(
    toast_xml: str,
    app_id: str = POWERSHELL_AUMID,
) -> list[str]:
    """Construct hidden PowerShell ``-EncodedCommand`` invocation for WinRT Toast."""
    xml_b64 = base64.b64encode(toast_xml.encode("utf-8")).decode("ascii")
    app_id_ps = app_id.replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
        f"$xmlText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{xml_b64}'))\n"
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
        "$doc.LoadXml($xmlText)\n"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($doc)\n"
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{app_id_ps}').Show($toast)\n"
    )
    encoded_cmd = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-EncodedCommand",
        encoded_cmd,
    ]


def _dispatch_toast(toast_xml: str, launch_uri: str, dry_run: bool) -> ToastResult:
    cmd = build_powershell_toast_command(toast_xml)
    if dry_run or os.name != "nt":
        return ToastResult(sent=False, launch_uri=launch_uri, xml=toast_xml, command=cmd)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return ToastResult(
                sent=False,
                launch_uri=launch_uri,
                xml=toast_xml,
                command=cmd,
                error=err,
            )
        return ToastResult(sent=True, launch_uri=launch_uri, xml=toast_xml, command=cmd)
    except Exception as exc:
        return ToastResult(
            sent=False,
            launch_uri=launch_uri,
            xml=toast_xml,
            command=cmd,
            error=str(exc),
        )


def send_digest_toast(
    digest: DailyDigest,
    settings: AppSettings | None = None,
    paths: DigestPaths | None = None,
    *,
    html_path: Path | None = None,
    dry_run: bool = False,
) -> ToastResult:
    """Send Windows Toast notification summarizing the newly built daily digest."""
    resolved_paths = paths or build_paths(settings.runtime_data_dir if settings else None)
    target_html = html_path or resolved_paths.digest_html_for(digest.digest_date)
    scheme = settings.notify.protocol_scheme if settings else "qqdigest"
    vault_name = settings.notify.obsidian_vault_name if settings else None
    rel_path = settings.notify.obsidian_rel_path if settings else None

    if settings is not None and not settings.notify.enable_toast:
        xml_str, launch_uri = build_digest_toast_xml(
            digest,
            target_html,
            scheme=scheme,
            obsidian_vault_name=vault_name,
            obsidian_rel_path=rel_path,
        )
        return ToastResult(
            sent=False,
            launch_uri=launch_uri,
            xml=xml_str,
            command=[],
            error="toast_disabled",
        )

    xml_str, launch_uri = build_digest_toast_xml(
        digest,
        target_html,
        scheme=scheme,
        obsidian_vault_name=vault_name,
        obsidian_rel_path=rel_path,
    )
    return _dispatch_toast(xml_str, launch_uri, dry_run=dry_run)


def send_error_toast(
    title: str,
    message: str,
    *,
    launch_uri: str | None = None,
    dry_run: bool = False,
) -> ToastResult:
    """Send Windows Toast alert on unattended errors (e.g. QQ login_required)."""
    xml_str = build_error_toast_xml(title, message, launch_uri=launch_uri)
    return _dispatch_toast(xml_str, launch_uri or "", dry_run=dry_run)


def create_shortcut(
    target_path: Path,
    shortcut_path: Path,
    *,
    arguments: str = "",
    working_dir: Path | None = None,
    description: str = "",
    icon_location: str = "",
) -> Path:
    """Create or update a Windows ``.lnk`` shortcut via hidden PowerShell COM."""
    if os.name != "nt":
        raise RuntimeError("Windows shortcuts can only be created on Windows.")

    def _ps_quote(val: str) -> str:
        return val.replace("'", "''")

    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = str(working_dir or target_path.parent)
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "$shell = New-Object -ComObject WScript.Shell",
        f"$sc = $shell.CreateShortcut('{_ps_quote(str(shortcut_path))}')",
        f"$sc.TargetPath = '{_ps_quote(str(target_path))}'",
        f"$sc.WorkingDirectory = '{_ps_quote(work_dir)}'",
    ]
    if arguments:
        lines.append(f"$sc.Arguments = '{_ps_quote(arguments)}'")
    if description:
        lines.append(f"$sc.Description = '{_ps_quote(description)}'")
    if icon_location:
        lines.append(f"$sc.IconLocation = '{_ps_quote(icon_location)}'")
    lines.append("$sc.Save()")

    encoded = base64.b64encode("\n".join(lines).encode("utf-16-le")).decode("ascii")
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-EncodedCommand",
            encoded,
        ],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return shortcut_path
