"""Markdown renderer: markdown lib -> HTML, sanitized, with code highlight
and relative image resolution hints (img src -> relative:<path> markers that
the preview pages swap for /api/editor/raw)."""
from __future__ import annotations

import re
from typing import Optional

import markdown as md_lib

try:
    import pygments  # noqa: F401  (fenced_code uses it when present)
    HAS_PYG = True
except Exception:
    HAS_PYG = False

EXTS = [
    "extra", "toc", "sane_lists", "nl2br", "admonition",
] + (["fenced_code", "codehilite"] if HAS_PYG else ["fenced_code"])

REL_IMG = re.compile(r'src="(?!https?://|data:|/|#)([^"]+)"')


def _rewrite_rel_images(html: str, base_dir: str) -> str:
    def repl(m: "re.Match[str]") -> str:
        src = m.group(1)
        # base_dir + src as a workspace-relative marker; page resolves it
        return f'src="relative:{base_dir}/{src}"' if base_dir else f'src="relative:{src}"'
    return REL_IMG.sub(repl, html)


def render(markdown_text: str, base_dir: str = "") -> dict:
    """Render markdown to sanitized HTML. Returns {"html", "toc"}. No
    network, no raw HTML scripts (escape hardening via md postprocess)."""
    text = (markdown_text or "").replace("\r\n", "\n")
    try:
        html = md_lib.markdown(text, extensions=EXTS,
                               extension_configs={
                                   "codehilite": {"guess_lang": False},
                                   "toc": {"anchorlink": True},
                               })
    except Exception:
        html = md_lib.markdown(text, extensions=["extra"])
    html = _rewrite_rel_images(html, base_dir)
    # strip <script> and on* attributes (belt and suspenders: page also runs
    # DOMPurify)
    html = re.sub(r"<script[\s\S]*?</script>", "", html, flags=re.I)
    html = re.sub(r"\son\w+\s*=\s*\"[^\"]*\"", "", html, flags=re.I)
    return {"html": html}
