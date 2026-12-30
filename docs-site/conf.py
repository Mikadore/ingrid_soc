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

# Pinned client-side Mermaid rendering + custom light RTD-harmonized theme.
# Interactive pan/zoom and fullscreen browsing are handled by
# _static/mermaid-viewer.js instead of sphinxcontrib-mermaid's built-in modal.
mermaid_version = "11.12.1"
mermaid_light_theme = "base"
mermaid_dark_theme = "base"
mermaid_fullscreen = False
mermaid_d3_zoom = False
mermaid_height = "auto"
mermaid_init_config = {
    "startOnLoad": False,
    "themeVariables": {
        "fontFamily": '"Lato", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
        "fontSize": "14px",
        "background": "#ffffff",
        "primaryColor": "#eaf4fc",
        "primaryTextColor": "#1b2a38",
        "primaryBorderColor": "#2980b9",
        "secondaryColor": "#f1f5f9",
        "secondaryTextColor": "#1e293b",
        "secondaryBorderColor": "#64748b",
        "tertiaryColor": "#f8fafc",
        "tertiaryTextColor": "#1e293b",
        "tertiaryBorderColor": "#94a3b8",
        "clusterBkg": "#f8fafc",
        "clusterBorder": "#94a3b8",
        "titleColor": "#1b2a38",
        "lineColor": "#475569",
        "edgeLabelBackground": "#ffffff",
        "nodeBorder": "#2980b9",
        "mainBkg": "#eaf4fc",
        "actorBkg": "#eaf4fc",
        "actorBorder": "#2980b9",
        "actorTextColor": "#1b2a38",
        "actorLineColor": "#94a3b8",
        "signalColor": "#334155",
        "signalTextColor": "#1e293b",
        "noteBkgColor": "#fef9e7",
        "noteBorderColor": "#d4ac0d",
        "noteTextColor": "#3d3105",
        "labelBoxBkgColor": "#f1f5f9",
        "labelBoxBorderColor": "#94a3b8",
        "labelTextColor": "#1e293b",
        "loopTextColor": "#1e293b",
        "activationBorderColor": "#2980b9",
        "activationBkgColor": "#d6eaf8",
        "transitionColor": "#475569",
        "transitionLabelColor": "#1e293b",
        "stateLabelColor": "#1b2a38",
        "stateBkg": "#eaf4fc",
        "compositeBackground": "#f8fafc",
        "compositeTitleBackground": "#e2e8f0",
    },
    "flowchart": {
        "curve": "basis",
        "padding": 14,
        "nodeSpacing": 36,
        "rankSpacing": 48,
        "wrappingWidth": 260,
        "subGraphTitleMargin": {"top": 10, "bottom": 16},
        "useMaxWidth": True,
    },
    "state": {
        "padding": 10,
        "dividerMargin": 10,
        "sizeUnit": 5,
        "nodeSpacing": 36,
        "rankSpacing": 44,
        "useMaxWidth": True,
    },
    "sequence": {
        "diagramMarginX": 24,
        "diagramMarginY": 16,
        "actorMargin": 48,
        "boxMargin": 10,
        "noteMargin": 12,
        "messageMargin": 36,
        "mirrorActors": True,
        "useMaxWidth": True,
    },
}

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
    """Register Pygments lexers and load the interactive Mermaid viewer early."""
    from pygments.lexers.c_cpp import CLexer
    from pygments.lexers.rust import RustLexer

    app.add_lexer("spade", RustLexer)
    app.add_lexer("ld", CLexer)
    # Load before sphinxcontrib-mermaid (priority 500) so data-theme="light"
    # is set synchronously before Mermaid detects prefers-color-scheme.
    app.add_js_file("mermaid-viewer.js", priority=100)

