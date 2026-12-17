# -*- coding: utf-8 -*-
"""Multimodal VLM triage, multi-provider AI routing, and grounded digest synthesis."""

from __future__ import annotations

from .client import AiAllProvidersFailedError, AiClient, AiClientError, AiJsonResponse
from .synthesizer import (
    SynthesisResult,
    hydrate_digest_sibling_media,
    synthesize_digest,
    synthesize_digest_detailed,
)
from .vlm_gate import build_media_context, prepare_image_for_vlm, triage_media_with_vlm

__all__ = [
    "AiAllProvidersFailedError",
    "AiClient",
    "AiClientError",
    "AiJsonResponse",
    "SynthesisResult",
    "build_media_context",
    "hydrate_digest_sibling_media",
    "prepare_image_for_vlm",
    "synthesize_digest",
    "synthesize_digest_detailed",
    "triage_media_with_vlm",
]
