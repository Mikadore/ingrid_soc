"""Tests for the pure-Markdown docs layout, Sphinx staging, and Ninja docs graph."""

from __future__ import annotations

import re
from pathlib import Path

from pybuild.docs_stage import load_nav, stage_docs

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = REPO_ROOT / "docs"
NAV_PATH = REPO_ROOT / "docs-site" / "nav.toml"


class TestPureMarkdownDocs:
    def test_docs_contain_no_sphinx_myst_directives(self) -> None:
        """All tracked files under docs/ must remain pure GitHub-Flavored Markdown."""
        forbidden = re.compile(r"(```\{toctree\}|```\{ref\}|^:::\{)", re.MULTILINE)
        md_files = sorted(DOCS_ROOT.rglob("*.md"))
        assert md_files, "expected markdown docs under docs/"
        for path in md_files:
            text = path.read_text(encoding="utf-8")
            assert not forbidden.search(text), (
                f"{path.relative_to(REPO_ROOT)} contains Sphinx/MyST-specific syntax; "
                "keep docs/ pure GFM Markdown"
            )

    def test_nav_manifest_and_staging_succeed(self, tmp_path: Path) -> None:
        nav = load_nav(NAV_PATH)
        assert nav["site"]["root"] == "index.md"
        out_dir = tmp_path / "src"
        stamp = tmp_path / "stage.stamp"
        written = stage_docs(REPO_ROOT, NAV_PATH, out_dir, stamp_path=stamp)
        assert stamp.is_file()
        assert len(written) >= 35

        # Root index gets hidden toctrees only in staged output
        staged_index = (out_dir / "index.md").read_text(encoding="utf-8")
        assert "```{toctree}" in staged_index
        assert "```{toctree}" not in (DOCS_ROOT / "index.md").read_text(encoding="utf-8")

        # Generated platform map rendered from build.py
        gen_map = (out_dir / "architecture/generated-platform-map.md").read_text(encoding="utf-8")
        assert "0x00020000" in gen_map
        assert "0x00020100" in gen_map
        assert "0x00020200" in gen_map

        # External component READMEs staged without duplicating source files
        assert (out_dir / "subsystems/hps/ingrid-hps-cli.md").is_file()
        assert (out_dir / "subsystems/firmware/zig-library.md").is_file()

        # History pages receive automatic provenance banner in staged output
        staged_hist = (out_dir / "history/decisions/01-audit-old-work.md").read_text(encoding="utf-8")
        assert ":::{note}" in staged_hist
        assert "Historical record" in staged_hist

        # Re-staging with identical inputs preserves stamp mtime (for Ninja restat)
        mtime_before = stamp.stat().st_mtime_ns
        stage_docs(REPO_ROOT, NAV_PATH, out_dir, stamp_path=stamp)
        assert stamp.stat().st_mtime_ns == mtime_before

    def test_mermaid_viewer_config_and_ninja_inputs(self) -> None:
        """Sphinx Mermaid config pins light theme + custom pan/zoom viewer tracked by Ninja."""
        conf_ns: dict[str, object] = {}
        conf_path = REPO_ROOT / "docs-site" / "conf.py"
        exec(compile(conf_path.read_text(encoding="utf-8"), str(conf_path), "exec"), conf_ns)

        assert conf_ns["mermaid_light_theme"] == "base"
        assert conf_ns["mermaid_dark_theme"] == "base"
        assert conf_ns["mermaid_fullscreen"] is False
        assert conf_ns["mermaid_d3_zoom"] is False
        assert conf_ns["mermaid_height"] == "auto"

        viewer_js = REPO_ROOT / "docs-site" / "_static" / "mermaid-viewer.js"
        assert viewer_js.is_file()

        from pybuild.config.project import load_project
        from pybuild.ninja.graph import build_graph
        from pybuild.tools import ToolInventory

        project = load_project(REPO_ROOT)
        inv = ToolInventory(root=project.root)
        manifest, targets = build_graph(project, inv)
        if targets["docs-html"].ready:
            html_edges = [e for e in manifest.edges if e.rule == "SPHINX_BUILD"]
            assert len(html_edges) == 1
            implicit = {str(p) for p in html_edges[0].implicit}
            assert "docs-site/_static/custom.css" in implicit
            assert "docs-site/_static/mermaid-viewer.js" in implicit

    def test_mermaid_sequence_diagrams_have_no_unescaped_semicolons(self) -> None:
        """Mermaid 11 treats ';' as a statement separator inside sequenceDiagram text."""
        fence_re = re.compile(r"```mermaid\n(.*?)```", re.DOTALL)
        for path in sorted(DOCS_ROOT.rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            for idx, match in enumerate(fence_re.finditer(text), start=1):
                lines = match.group(1).splitlines()
                if not lines or lines[0].strip() != "sequenceDiagram":
                    continue
                for lineno, line in enumerate(lines, start=1):
                    assert ";" not in line, (
                        f"{path.relative_to(REPO_ROOT)} mermaid #{idx} line {lineno} "
                        f"contains ';' inside a sequenceDiagram (breaks Mermaid 11 parser): {line!r}"
                    )
