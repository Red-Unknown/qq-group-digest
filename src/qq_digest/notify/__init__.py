# -*- coding: utf-8 -*-
"""Windows WinRT Toast notifications and desktop shortcut helpers."""

from .win_toast import (
    POWERSHELL_AUMID,
    ToastResult,
    build_digest_toast_xml,
    build_error_toast_xml,
    build_powershell_toast_command,
    create_shortcut,
    is_protocol_registered,
    send_digest_toast,
    send_error_toast,
)

__all__ = [
    "POWERSHELL_AUMID",
    "ToastResult",
    "build_digest_toast_xml",
    "build_error_toast_xml",
    "build_powershell_toast_command",
    "create_shortcut",
    "is_protocol_registered",
    "send_digest_toast",
    "send_error_toast",
]
