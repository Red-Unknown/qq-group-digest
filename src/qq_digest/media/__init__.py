# -*- coding: utf-8 -*-
"""3-tier media resolution, magic-byte sniffing, optimization, and pruning."""

from .resolver import (
    MediaResolver,
    NtDataIndex,
    SniffedImage,
    materialize_asset,
    prune_external_runtime,
    prune_vault_assets,
    sniff_image_bytes,
    sniff_image_file,
)

__all__ = [
    "MediaResolver",
    "NtDataIndex",
    "SniffedImage",
    "materialize_asset",
    "prune_external_runtime",
    "prune_vault_assets",
    "sniff_image_bytes",
    "sniff_image_file",
]
