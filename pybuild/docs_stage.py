"""Stage pure GitHub-Flavored Markdown docs into a Sphinx build tree.

Tracked documentation under ``docs/`` (and component READMEs such as
``hps/README.md``) stays 100% pure GFM Markdown with zero Sphinx/MyST-only
syntax.  Ninja runs ``python -m pybuild.docs_stage`` to populate
``build/docs/src/`` with:

* Copies of ``docs/**/*.md`` (and configured component READMEs) adapted for
  Sphinx (GitHub alerts -> MyST admonitions, historical provenance banners on
  ``history/**``, and safe handling of links that escape the docs root);
* Generated Markdown pages rendered from ``build.py`` (e.g. platform map);
* Hidden Sphinx ``{toctree}`` directives appended only to the staged root
  ``index.md`` according to ``docs-site/nav.toml``.

Unchanged staged files are not rewritten so Sphinx incremental builds stay
fast.  Every ``.md`` file under ``docs/`` must be referenced by ``nav.toml``
so no page can silently become orphaned.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import tomllib
from pathlib import Path, PurePosixPath

from pybuild.config.project import find_project_root, load_project
from pybuild.mapgen import render_platform_markdown
from pybuild.ninja.emitter import write_if_changed

_ALERT_MAP = {
    "NOTE": "note",
    "TIP": "tip",
    "IMPORTANT": "important",
    "WARNING": "warning",
    "CAUTION": "caution",
}

_ALERT_START_RE = re.compile(r"^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$")
_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})")
_MD_LINK_RE = re.compile(r"(?<!\!)\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _convert_gfm_alerts(text: str) -> str:
    """Convert GitHub-style blockquote alerts into MyST admonitions."""
    lines = text.splitlines()
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(2)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            out.append(line)
            i += 1
            continue

        if not in_fence:
            am = _ALERT_START_RE.match(line)
            if am:
                admon = _ALERT_MAP[am.group(1)]
                body: list[str] = []
                i += 1
                while i < len(lines) and lines[i].startswith(">"):
                    stripped = lines[i][1:]
                    if stripped.startswith(" "):
                        stripped = stripped[1:]
                    body.append(stripped)
                    i += 1
                out.append(f":::{{{admon}}}")
                out.extend(body)
                out.append(":::")
                continue

        out.append(line)
        i += 1
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _rewrite_links(
    text: str,
    *,
    source_path: Path,
    dest_rel: PurePosixPath,
    repo_root: Path,
    source_to_dest: dict[Path, PurePosixPath],
    generated_dests: set[PurePosixPath],
) -> str:
    """Rewrite markdown links cleanly for the staged Sphinx source tree.

    - Links resolving to another tracked doc or staged README are rewritten to
      the exact relative path inside ``build/docs/src/``.
    - Links targeting generated staged pages (e.g. ``generated-platform-map.md``)
      are preserved as-is.
    - Links to tracked repo files outside the staged docs (e.g. ``AGENTS.md``
      or ``src/main.spade``) are rendered as inline code spans so Sphinx ``-W``
      never emits broken-link warnings.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def repl(match: re.Match[str]) -> str:
        label = match.group(1)
        target = match.group(2)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            return match.group(0)
        path_part, sep, frag = target.partition("#")
        if not path_part:
            return match.group(0)

        # Resolve against original source_path in the repository first so
        # external READMEs (e.g. hps/README.md) never collide with unrelated
        # files in their staged destination directory.
        resolved = (source_path.parent / path_part).resolve()
        if resolved in source_to_dest:
            target_dest = source_to_dest[resolved]
            rel = os.path.relpath(str(target_dest), str(dest_rel.parent)).replace(os.sep, "/")
            return f"[{label}]({rel}{sep}{frag})"

        # Allow explicit links to generated pages in the staged tree
        cand_staged = PurePosixPath(
            os.path.normpath(str(dest_rel.parent / path_part)).replace(os.sep, "/")
        )
        if not str(cand_staged).startswith("..") and cand_staged in generated_dests:
            return match.group(0)

        # Escapes the docs tree into the repository (e.g. source code or config file)
        try:
            rel_repo = resolved.relative_to(repo_root.resolve()).as_posix()
            if label.strip("`") == rel_repo or label.strip("`") == Path(rel_repo).name:
                return f"`{rel_repo}`"
            return f"{label} (`{rel_repo}`)"
        except ValueError:
            return match.group(0)

    for line in lines:
        fm = _FENCE_RE.match(line)
        if fm:
            marker = fm.group(2)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            out.append(line)
            continue
        if in_fence:
            out.append(line)
        else:
            out.append(_MD_LINK_RE.sub(repl, line))
    return "".join(out)


def _inject_history_banner(text: str, banner: str) -> str:
    """Insert a MyST note banner right after the first H1 heading."""
    lines = text.splitlines()
    banner_block = ["", ":::{note}", banner, ":::", ""]
    for idx, line in enumerate(lines):
        if line.startswith("# "):
            return "\n".join(lines[: idx + 1] + banner_block + lines[idx + 1 :]) + "\n"
    return "\n".join(banner_block[1:] + lines) + "\n"


def _render_toctrees(sections: list[dict]) -> str:
    blocks = [""]
    for sec in sections:
        caption = sec["caption"]
        pages = sec["pages"]
        blocks.append("```{toctree}")
        blocks.append(":maxdepth: 2")
        blocks.append(":hidden:")
        blocks.append(f":caption: {caption}")
        blocks.append("")
        for page in pages:
            blocks.append(page.removesuffix(".md"))
        blocks.append("```")
        blocks.append("")
    return "\n".join(blocks)


def load_nav(nav_path: Path) -> dict:
    with nav_path.open("rb") as fh:
        return tomllib.load(fh)


def nav_input_files(repo_root: Path, nav_path: Path) -> tuple[Path, ...]:
    """Return every tracked input file that staging depends on (for Ninja)."""
    nav = load_nav(nav_path)
    inputs: list[Path] = [nav_path]
    docs_root = repo_root / "docs"
    if docs_root.is_dir():
        inputs.extend(sorted(docs_root.rglob("*.md")))
    for ext in nav.get("external_pages", ()):
        src = repo_root / ext["source"]
        if src.is_file():
            inputs.append(src)
    return tuple(sorted(set(inputs)))


def stage_docs(
    repo_root: Path,
    nav_path: Path,
    out_dir: Path,
    *,
    stamp_path: Path | None = None,
) -> list[Path]:
    """Stage docs into ``out_dir`` and return all written/expected paths."""
    nav = load_nav(nav_path)
    site_cfg = nav.get("site", {})
    root_rel = PurePosixPath(site_cfg.get("root", "index.md"))
    history_prefix = site_cfg.get("history_prefix", "history/")
    history_banner = site_cfg.get("history_banner", "")
    sections = nav.get("sections", [])

    docs_root = repo_root / "docs"
    external_pages = nav.get("external_pages", [])
    generated_pages = nav.get("generated_pages", [])

    # Build complete inventory of staged destinations and original sources
    source_to_dest: dict[Path, PurePosixPath] = {}
    dest_to_source: dict[PurePosixPath, Path] = {}

    for md in sorted(docs_root.rglob("*.md")):
        rel = PurePosixPath(md.relative_to(docs_root).as_posix())
        resolved = md.resolve()
        source_to_dest[resolved] = rel
        dest_to_source[rel] = resolved

    for ext in external_pages:
        src = (repo_root / ext["source"]).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"External doc source missing: {ext['source']}")
        dest = PurePosixPath(ext["dest"])
        source_to_dest[src] = dest
        dest_to_source[dest] = src

    generated_dests: dict[PurePosixPath, str] = {}
    for gen in generated_pages:
        dest = PurePosixPath(gen["dest"])
        generated_dests[dest] = gen["generator"]

    staged_dests = set(dest_to_source) | set(generated_dests)

    # Verify nav.toml covers every file under docs/ (and has no missing entries)
    nav_pages = {root_rel}
    for sec in sections:
        for page in sec["pages"]:
            p = PurePosixPath(page)
            if p not in staged_dests:
                raise FileNotFoundError(
                    f"nav.toml references '{page}', which does not exist in docs/, "
                    "external_pages, or generated_pages"
                )
            nav_pages.add(p)

    orphans = sorted(
        str(p) for p in staged_dests if p not in nav_pages
    )
    if orphans:
        raise ValueError(
            "Unlisted docs files missing from docs-site/nav.toml: "
            + ", ".join(orphans)
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    expected_files: set[Path] = set()
    staged_hashes: list[str] = []

    # Render generated pages from build.py
    project = load_project(repo_root)
    for dest, kind in sorted(generated_dests.items()):
        if kind == "platform_map":
            raw = render_platform_markdown(project.platform_map)
        else:
            raise ValueError(f"Unknown docs generator: {kind!r}")
        rendered = _convert_gfm_alerts(raw)
        target = out_dir / dest.as_posix()
        write_if_changed(target, rendered)
        expected_files.add(target.resolve())
        digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        staged_hashes.append(f"{digest}  {dest.as_posix()}")

    # Stage tracked Markdown files & external READMEs
    for dest, src in sorted(dest_to_source.items()):
        text = src.read_text(encoding="utf-8")
        text = _rewrite_links(
            text,
            source_path=src,
            dest_rel=dest,
            repo_root=repo_root,
            source_to_dest=source_to_dest,
            generated_dests=set(generated_dests),
        )
        text = _convert_gfm_alerts(text)
        if history_banner and dest.as_posix().startswith(history_prefix):
            text = _inject_history_banner(text, history_banner)
        if dest == root_rel:
            text = text.rstrip() + "\n" + _render_toctrees(sections)
        target = out_dir / dest.as_posix()
        write_if_changed(target, text)
        expected_files.add(target.resolve())
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        staged_hashes.append(f"{digest}  {dest.as_posix()}")

    # Prune stale staged files removed from docs/ or nav.toml
    for existing in list(out_dir.rglob("*.md")):
        if existing.resolve() not in expected_files:
            existing.unlink()

    if stamp_path is not None:
        stamp_body = "\n".join(sorted(staged_hashes)) + "\n"
        write_if_changed(stamp_path, stamp_body)

    return sorted(expected_files)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="pybuild.docs_stage",
        description="Stage pure GFM docs into a Sphinx build tree.",
    )
    ap.add_argument("--root", default=None, help="repo root (default: auto-detect)")
    ap.add_argument("--nav", default="docs-site/nav.toml", help="navigation manifest")
    ap.add_argument("--out", default="build/docs/src", help="staged Sphinx source dir")
    ap.add_argument("--stamp", default=None, help="optional Ninja stamp file to write")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve() if args.root else find_project_root()
    nav_path = (root / args.nav).resolve()
    out_dir = (root / args.out).resolve()
    stamp = (root / args.stamp).resolve() if args.stamp else None
    stage_docs(root, nav_path, out_dir, stamp_path=stamp)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
