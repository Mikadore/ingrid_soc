"""Standalone Sphinx configuration for Ingrid SoC documentation.

All tracked documentation under ``docs/`` remains 100% pure GitHub-Flavored
Markdown.  Ninja invokes ``python -m pybuild.docs_stage`` to stage pure
Markdown, component READMEs, and generated platform maps into
``build/docs/src/``, and then runs ``sphinx-build`` with this config to emit
a self-contained static HTML site under ``build/docs/html/`` using the MIT-
licensed ``sphinx-rtd-theme`` (no Read the Docs cloud integration).
"""

from __future__ import annotations

project = "Ingrid SoC"
copyright = "Ingrid SoC contributors"
author = "Ingrid SoC contributors"

extensions = [
    "myst_parser",
    "sphinxcontrib.mermaid",
]

# Pure GFM Markdown support + Mermaid fences without MyST-only markup in docs/
myst_enable_extensions = [
    "colon_fence",
    "deflist",
    "strikethrough",
    "tasklist",
]
myst_heading_anchors = 4
myst_fence_as_directive = ["mermaid"]

# Use bundled client-side Mermaid rendering without external CDN surprises
mermaid_version = "11.4.0"

source_suffix = {
    ".md": "markdown",
}
root_doc = "index"

# Read the Docs theme (classic cocotb pre-2.0 look), 100% standalone static HTML
html_theme = "sphinx_rtd_theme"
html_theme_options = {
    "navigation_depth": 4,
    "collapse_navigation": False,
    "sticky_navigation": True,
    "includehidden": True,
    "titles_only": False,
    "prev_next_buttons_location": "bottom",
}
html_title = "Ingrid SoC Documentation"
html_static_path = ["_static"]
html_css_files = ["custom.css"]
html_show_sourcelink = False
html_show_sphinx = False

# Legacy historical notes occasionally jump heading levels (e.g. H1 -> H3),
# use GFM strikethrough (HTML-only), or contain placeholder syntax in code
# blocks (e.g. `<BASE_OFFSET>` in DTS templates). Keep strict warnings on all
# links, toctrees, and MyST structure.
suppress_warnings = [
    "myst.header",
    "myst.strikethrough",
    "misc.highlighting_failure",
]


def setup(app) -> None:
    """Register friendly Pygments lexers for Spade and GNU ld snippets."""
    from pygments.lexers.c_cpp import CLexer
    from pygments.lexers.rust import RustLexer

    app.add_lexer("spade", RustLexer)
    app.add_lexer("ld", CLexer)

