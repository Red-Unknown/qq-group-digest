# -*- coding: utf-8 -*-
"""Self-contained HTML magazine renderer using Jinja2 autoescape=True."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..models import DailyDigest
from ..paths import DigestPaths, atomic_write_bytes, atomic_write_text, build_paths, issue_dates
from ._view import build_render_context

_SHARED_ART_FILES: dict[str, str] = {
    "day": "campus-day.webp",
    "night": "campus-night.webp",
    "avatars": "chat-avatars.webp",
}


def ensure_shared_art_assets(templates_dir: Path, output_dir: Path) -> dict[str, str]:
    """Copy shared cover/avatar illustrations once into ``<output_dir>/assets/shared/``."""
    art_dir = templates_dir / "art"
    shared_dir = output_dir / "assets" / "shared"
    art_urls: dict[str, str] = {}
    for key, filename in _SHARED_ART_FILES.items():
        src = art_dir / filename
        if not src.is_file():
            continue
        dst = shared_dir / filename
        data = src.read_bytes()
        needs_write = True
        if dst.is_file():
            try:
                if dst.stat().st_size == len(data) and dst.read_bytes() == data:
                    needs_write = False
            except OSError:
                needs_write = True
        if needs_write:
            atomic_write_bytes(dst, data)
        art_urls[key] = f"assets/shared/{filename}"
    return art_urls


@dataclass(frozen=True)
class HtmlRenderResult:
    """Paths written during HTML rendering."""

    dated_path: Path
    latest_path: Path | None
    images_resolved: int
    images_unavailable: int


def _create_jinja_env(templates_dir: Path) -> Environment:
    return Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(enabled_extensions=("html", "j2", "xml"), default=True),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def render_digest_html_string(
    digest: DailyDigest,
    paths: DigestPaths,
    output_path: Path,
) -> tuple[str, int, int]:
    """Render a ``DailyDigest`` into a self-contained HTML string."""
    env = _create_jinja_env(paths.templates_dir)
    template = env.get_template("digest.html.j2")
    context = build_render_context(digest, paths, output_path, allow_file_uri=True)
    days = issue_dates(output_path.parent)
    context["issue_dates"] = sorted({*days, digest.digest_date})
    art_urls = ensure_shared_art_assets(paths.templates_dir, output_path.parent)
    context["art_urls"] = art_urls
    # Keep base64 covers/avatars only as lazy fallback if an older template references them.
    avatars_file = paths.templates_dir / "art" / "chat-avatars.webp"
    context["avatars"] = (
        base64.b64encode(avatars_file.read_bytes()).decode("ascii") if avatars_file.is_file() else ""
    )
    context["covers"] = {
        name: (
            base64.b64encode((paths.templates_dir / "art" / f"campus-{name}.webp").read_bytes()).decode("ascii")
            if (paths.templates_dir / "art" / f"campus-{name}.webp").is_file()
            else ""
        )
        for name in ("day", "night")
    }
    html = template.render(**context)
    return (
        html,
        int(context["stats"]["images_resolved"]),
        int(context["stats"]["images_unavailable"]),
    )


def render_html_digest(
    digest: DailyDigest,
    paths: DigestPaths | None = None,
    *,
    output_path: Path | None = None,
    write_latest: bool = True,
) -> HtmlRenderResult:
    """Atomically render dated and optional ``latest.html`` outputs (UTF-8 no BOM)."""
    resolved_paths = paths or build_paths()
    if output_path is None:
        resolved_paths.ensure_vault_digest_dirs(digest.digest_date)
        dated_target = resolved_paths.digest_html_for(digest.digest_date)
    else:
        dated_target = output_path.resolve()

    html_dated, resolved_n, unavail_n = render_digest_html_string(
        digest, resolved_paths, dated_target
    )
    atomic_write_text(dated_target, html_dated)

    latest_target: Path | None = None
    if write_latest and output_path is None:
        latest_target = resolved_paths.latest_html
        atomic_write_text(latest_target, html_dated)

    return HtmlRenderResult(
        dated_path=dated_target,
        latest_path=latest_target,
        images_resolved=resolved_n,
        images_unavailable=unavail_n,
    )
