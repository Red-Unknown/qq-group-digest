# -*- coding: utf-8 -*-
"""Ingestion adapters for QCE HTTP API, qqdata CLI fallback, and normalization."""

from .normalize import (
    normalize_essence_item,
    normalize_messages,
    normalize_qce_message,
    normalize_qqdata_message,
)
from .qce_client import (
    ExportMediaResult,
    QceApiError,
    QceAuthError,
    QceClient,
    QceError,
    QceLoginRequiredError,
    QceUnavailableError,
)
from .qqdata_cli import (
    QqdataAmbiguousError,
    QqdataCli,
    QqdataCommandError,
    QqdataError,
    QqdataHealthResult,
    QqLoginRequiredError,
)

__all__ = [
    "ExportMediaResult",
    "QceApiError",
    "QceAuthError",
    "QceClient",
    "QceError",
    "QceLoginRequiredError",
    "QceUnavailableError",
    "QqLoginRequiredError",
    "QqdataAmbiguousError",
    "QqdataCli",
    "QqdataCommandError",
    "QqdataError",
    "QqdataHealthResult",
    "normalize_essence_item",
    "normalize_messages",
    "normalize_qce_message",
    "normalize_qqdata_message",
]
