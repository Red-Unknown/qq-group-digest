# -*- coding: utf-8 -*-
"""HTML magazine and Obsidian Markdown companion renderers."""

from .html_renderer import HtmlRenderResult, render_digest_html_string, render_html_digest
from .md_renderer import MarkdownRenderResult, render_digest_markdown_string, render_markdown_digest

__all__ = [
    "HtmlRenderResult",
    "MarkdownRenderResult",
    "render_digest_html_string",
    "render_digest_markdown_string",
    "render_html_digest",
    "render_markdown_digest",
]
