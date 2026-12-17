# -*- coding: utf-8 -*-
"""Obsidian Markdown companion renderer with relative asset links."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html import escape
from pathlib import Path
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader

from ..models import DailyDigest
from ..paths import DigestPaths, atomic_write_text, build_paths
from ._view import build_render_context


@dataclass(frozen=True)
class MarkdownRenderResult:
    """Paths written during Obsidian Markdown rendering."""

    dated_path: Path
    latest_path: Path | None
    images_resolved: int
    images_unavailable: int


def _md_escape_alt(text: str) -> str:
    # Chat text is data. In particular, do not turn pasted images, HTML or wiki
    # transclusions into active embeds when opening the note in Obsidian.
    line = " ".join(str(text or "").splitlines()).strip()
    return re.sub(r"([\\\[\]*_`])", r"\\\1", escape(line, quote=False))


def _md_escape_cell(text: str) -> str:
    return _md_escape_alt(text).replace("|", "\\|")


def _yaml_quote(text: str) -> str:
    escaped = str(text or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def _create_md_env(templates_dir: Path) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["md_alt"] = _md_escape_alt
    env.filters["md_text"] = _md_escape_alt
    env.filters["md_link"] = lambda url: quote(url, safe=":/?#@!$&'*+,;=%-._~")
    env.filters["md_cell"] = _md_escape_cell
    env.filters["yaml_quote"] = _yaml_quote
    return env


def render_digest_markdown_string(
    digest: DailyDigest,
    paths: DigestPaths,
    output_path: Path,
) -> tuple[str, int, int]:
    """Render a ``DailyDigest`` into Obsidian Markdown text."""
    env = _create_md_env(paths.templates_dir)
    template = env.get_template("digest.md.j2")
    context = build_render_context(digest, paths, output_path, allow_file_uri=False)
    markdown_text = template.render(**context)
    if not markdown_text.endswith("\n"):
        markdown_text += "\n"
    return (
        markdown_text,
        int(context["stats"]["images_resolved"]),
        int(context["stats"]["images_unavailable"]),
    )


def render_markdown_digest(
    digest: DailyDigest,
    paths: DigestPaths | None = None,
    *,
    output_path: Path | None = None,
    write_latest: bool = True,
) -> MarkdownRenderResult:
    """Atomically render dated and optional ``latest.md`` outputs (UTF-8 no BOM)."""
    resolved_paths = paths or build_paths()
    if output_path is None:
        resolved_paths.ensure_vault_digest_dirs(digest.digest_date)
        dated_target = resolved_paths.digest_md_for(digest.digest_date)
    else:
        dated_target = output_path.resolve()

    md_dated, resolved_n, unavail_n = render_digest_markdown_string(
        digest, resolved_paths, dated_target
    )
    atomic_write_text(dated_target, md_dated)

    latest_target: Path | None = None
    if write_latest and output_path is None:
        latest_target = resolved_paths.latest_md
        atomic_write_text(latest_target, md_dated)

    return MarkdownRenderResult(
        dated_path=dated_target,
        latest_path=latest_target,
        images_resolved=resolved_n,
        images_unavailable=unavail_n,
    )
