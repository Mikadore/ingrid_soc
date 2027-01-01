"""The ``ingrid`` CLI (Typer + Rich).

Commands:
    ingrid doctor [--target soc|firmware|linux|sd-image|all]
    ingrid graph [soc|firmware|image|all] [--list]
    ingrid build [soc|spade|firmware|hps|hps-sim|hps-sim-cosim|linux|sd-image|docs] [--dry-run] [-j N]
    ingrid lint [rtl|cpp|all]
    ingrid test [smoke|spade|spade-archive-sv|hps|hps-sim|hps-sim-cosim|sw|lint|lint-cpp|all] [--sim verilator|questa]
    ingrid sources list|status|fetch
    ingrid deploy        (planned -- reports blockers, does nothing)
    ingrid test-hardware (planned -- reports blockers, does nothing)

Deployment, hardware programming and SD-card writes only ever happen in
commands whose name says so; none of the commands above perform them.
"""

from __future__ import annotations

import enum
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from pybuild import __version__, sources_ops
from pybuild.config.project import ProjectConfig, find_project_root, load_project
from pybuild.config.sources import RefKind
from pybuild.config.toml import load_build_overrides
from pybuild.errors import IngridError, ToolOverrideError
from pybuild.ninja import graph as graph_gen
from pybuild.ninja.model import GenerationResult
from pybuild.ninja.runner import run_ninja
from pybuild.reporting import (
    build_blockers_report,
    env_table,
    error_panel,
    graph_report,
    package_versions,
    sources_table,
    target_panel,
)
from pybuild.sim import runner as sim_runner
from pybuild.tools.resolve import ToolInventory
from pybuild.tools.spec import TargetId, ToolId

app = typer.Typer(
    name="ingrid",
    help="Typed Python build system for the ingrid SoC (DE10-Nano): "
    "Python owns the build policy, a generated Ninja graph runs the edges.",
    no_args_is_help=True,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
)

sources_app = typer.Typer(help="Pinned source checkouts (fetching is explicit).", no_args_is_help=True)
app.add_typer(sources_app, name="sources")

console = Console()


class DoctorScope(enum.StrEnum):
    ALL = "all"
    SOC = "soc"
    SPADE = "spade"
    FIRMWARE = "firmware"
    HPS = "hps"
    LINUX = "linux"
    SD_IMAGE = "sd-image"
    DOCS = "docs"


class GraphGroup(enum.StrEnum):
    ALL = "all"
    SOC = "soc"
    SPADE = "spade"
    FIRMWARE = "firmware"
    HPS = "hps"
    IMAGE = "image"
    DOCS = "docs"


class BuildTarget(enum.StrEnum):
    SOC = "soc"
    SPADE = "spade"
    FIRMWARE = "firmware"
    DTB = "dtb"
    OPENSBI = "opensbi"
    LINUX_RV64 = "linux-rv64"
    HPS = "hps"
    HPS_SIM = "hps-sim"
    HPS_SIM_COSIM = "hps-sim-cosim"
    LINUX = "linux"
    SD_IMAGE = "sd-image"
    DOCS = "docs"


class LintScope(enum.StrEnum):
    RTL = "rtl"
    CPP = "cpp"
    ALL = "all"


class TestSuite(enum.StrEnum):
    ALL = "all"
    SMOKE = "smoke"
    SPADE = "spade"
    # Explicit opt-in suite for the archived SV twin comparison only; never
    # included in `spade` or `all`.
    ARCHIVE_SV = "spade-archive-sv"
    HPS = "hps"
    HPS_SIM = "hps-sim"
    HPS_SIM_COSIM = "hps-sim-cosim"
    SW = "sw"
    LINT = "lint"
    LINT_CPP = "lint-cpp"


class SimChoice(enum.StrEnum):
    VERILATOR = "verilator"
    QUESTA = "questa"


ToolOpt = Annotated[
    Optional[list[str]],
    typer.Option(
        "--tool",
        help="Per-tool override for this invocation: NAME=PATH (repeatable). "
        "Names are the tool ids, e.g. --tool mkimage=/usr/bin/mkimage.",
    ),
]


# ---------------------------------------------------------------------------
# shared plumbing
# ---------------------------------------------------------------------------


def _project() -> ProjectConfig:
    try:
        return load_project(find_project_root())
    except IngridError as exc:
        error_panel(console, "not an ingrid project", str(exc))
        raise typer.Exit(code=1) from None


def _parse_tool_overrides(values: Optional[list[str]]) -> dict[ToolId, Path]:
    overrides: dict[ToolId, Path] = {}
    for value in values or ():
        if "=" not in value:
            raise ToolOverrideError(f"--tool expects NAME=PATH, got '{value}'")
        name, _, path = value.partition("=")
        try:
            tool_id = ToolId(name.strip())
        except ValueError:
            valid = ", ".join(sorted(t.value for t in ToolId))
            raise ToolOverrideError(f"unknown tool '{name.strip()}' (valid ids: {valid})") from None
        overrides[tool_id] = Path(path.strip()).expanduser()
    return overrides


def _inventory(project: ProjectConfig, tool_overrides: Optional[list[str]]) -> ToolInventory:
    try:
        overrides = _parse_tool_overrides(tool_overrides)
    except IngridError as exc:
        error_panel(console, "bad --tool override", str(exc))
        raise typer.Exit(code=1) from None
    file_overrides = load_build_overrides(project.root)
    return ToolInventory(
        root=project.root,
        cli_overrides=overrides,
        file_overrides=file_overrides.tools,
        container_name="localhost/" + project.image.container_name,
    )


def _generate(project: ProjectConfig, inv: ToolInventory, write: bool = True) -> GenerationResult:
    if write:
        return graph_gen.generate(project, inv)
    manifest, targets = graph_gen.build_graph(project, inv)
    from pybuild.ninja.emitter import render

    return GenerationResult(
        path=project.ninja_file,
        changed=False,
        content=render(manifest),
        targets=targets,
        aliases=tuple(a.name for a in manifest.aliases),
        edge_count=len(manifest.edges),
    )


def _blockers_panel(blockers, header: str) -> Panel:
    lines = [Text(header)]
    for b in blockers:
        lines.append(Text(f"[{b.kind.value}] {b.message}", style="red"))
        if b.remedy:
            lines.append(Text(f"  → {b.remedy}", style="dim"))
    return Panel(Text.assemble(*lines), title="BLOCKED", border_style="red")


def _require_ninja(inv: ToolInventory) -> tuple[str, ...]:
    resolved = inv.resolve(ToolId.NINJA)
    if not resolved.found:
        error_panel(
            console,
            "ninja not found",
            "The generated build graph is executed by Ninja.\n"
            + (resolved.spec.missing_hint or "Install ninja and re-run."),
        )
        raise typer.Exit(code=1)
    return resolved.argv()


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"ingrid {__version__}")
        raise typer.Exit()


@app.callback()
def root_callback(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Print the ingrid version and exit."),
    ] = False,
) -> None:
    """ingrid: typed Python build system; Ninja executes the generated edges."""


@app.command()
def doctor(
    targets: Annotated[
        Optional[list[DoctorScope]],
        typer.Option("--target", help="Check only these targets (repeatable). Default: all."),
    ] = None,
    tool: ToolOpt = None,
) -> None:
    """Report tool/dependency health per target; never downloads or mutates.

    Required tools missing for a requested target make doctor exit 1;
    optional tools are reported but never fatal.  Open decisions are
    reported separately: they block builds, not the environment check.
    """
    project = _project()
    inv = _inventory(project, tool)

    wanted: list[TargetId]
    scopes = targets or [DoctorScope.ALL]
    if DoctorScope.ALL in scopes:
        wanted = [TargetId.SOC, TargetId.SPADE, TargetId.FIRMWARE, TargetId.HPS, TargetId.LINUX, TargetId.SD_IMAGE]
    else:
        wanted = [TargetId(s.value) for s in scopes]

    py = inv.version(ToolId.PYTHON).version or sys.version.split()[0]
    from rich.console import Group

    header = Text(f"project root: {project.root}\ningrid {__version__} / python {py}")
    console.print(Panel(Group(header, Text(""), env_table(inv)), title="ingrid doctor", border_style="blue"))

    missing_required: list[str] = []
    for target in wanted:
        console.print()
        console.print(target_panel(project, inv, target))
        for spec, _detail in inv.missing_required(target):
            missing_required.append(f"{spec.id.value} ({target.value})")

    console.print()
    console.print(Panel(sources_table(project), title="pinned sources", border_style="cyan"))
    resolved = [d for d in project.decisions if d.resolution is not None]
    if resolved:
        table = Table(box=None, show_header=False, pad_edge=False)
        table.add_column("d", overflow="fold")
        for d in resolved:
            table.add_row(Text.assemble(
                Text("RESOLVED ", style="bold green"),
                Text(d.title + "\n"),
                Text(d.resolution + "\n", style="dim"),
                Text(f"({d.docs})", style="dim"),
            ))
        console.print()
        console.print(Panel(table, title="decisions now resolved", border_style="green"))
    console.print()
    pkgs = "\n".join(f"{name} {version}" for name, version in package_versions())
    console.print(Panel(Text(pkgs), title="python environment (venv)", border_style="cyan"))

    console.print()
    if missing_required:
        console.print(
            f"[red]missing required dependencies:[/red] {', '.join(missing_required)}"
        )
        console.print(
            "[dim]Optional tools and open decisions above are advisory; only "
            "missing required tools affect this exit code.[/dim]"
        )
        raise typer.Exit(code=1)
    console.print("[green]all required dependencies for the requested targets are present[/green]")


@app.command()
def graph(
    group: Annotated[
        GraphGroup,
        typer.Argument(help="Which target group to display/introspect."),
    ] = GraphGroup.ALL,
    list_: Annotated[bool, typer.Option("--list", help="Print a plain, script-friendly target list.")] = False,
    no_generate: Annotated[
        bool,
        typer.Option("--no-generate", help="Compute the graph but do not write build/build.ninja."),
    ] = False,
    tool: ToolOpt = None,
) -> None:
    """(Re)generate build/build.ninja and show targets, outputs and blockers."""
    project = _project()
    inv = _inventory(project, tool)
    result = _generate(project, inv, write=not no_generate)
    if list_:
        for name, target in result.targets.items():
            outs = ";".join(target.outputs)
            print(f"{name}\t{target.state}\t{outs}")
        return
    graph_report(console, result, project, [group.value])


@app.command()
def build(
    target: Annotated[BuildTarget, typer.Argument(help="What to build.")] = BuildTarget.SOC,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show the ninja commands without running them.")] = False,
    jobs: Annotated[int, typer.Option("--jobs", "-j", help="Parallel jobs for ninja (default: ninja decides).")] = 0,
    keep_going: Annotated[bool, typer.Option("--keep-going", "-k", help="Keep building independent targets on failure.")] = False,
    tool: ToolOpt = None,
) -> None:
    """Build a target through the generated Ninja graph (fails early, precisely)."""
    project = _project()
    inv = _inventory(project, tool)
    result = _generate(project, inv)

    if target in (BuildTarget.HPS_SIM, BuildTarget.DTB, BuildTarget.OPENSBI, BuildTarget.LINUX_RV64):
        alias = {
            BuildTarget.HPS_SIM: graph_gen.ALIAS_HPS_SIM,
            BuildTarget.DTB: graph_gen.ALIAS_DTB,
            BuildTarget.OPENSBI: graph_gen.ALIAS_OPENSBI,
            BuildTarget.LINUX_RV64: graph_gen.ALIAS_LINUX_RV64,
        }[target]
        single_target = result.targets.get(alias)
        if single_target is None or not single_target.ready:
            blockers = single_target.blockers if single_target is not None else ()
            build_blockers_report(console, target.value, blockers)
            raise typer.Exit(code=1)
    elif target is BuildTarget.HPS_SIM_COSIM:
        alias = graph_gen.ALIAS_HPS_SIM_COSIM
        sim_target = result.targets.get(alias)
        if sim_target is None or not sim_target.ready:
            blockers = sim_target.blockers if sim_target is not None else ()
            build_blockers_report(console, target.value, blockers)
            raise typer.Exit(code=1)
    else:
        group = TargetId(target.value)
        if not graph_gen.group_ready(result.targets, group):
            blockers = graph_gen.group_blockers(result.targets, group)
            build_blockers_report(console, target.value, blockers)
            raise typer.Exit(code=1)
        alias = group.value

    if alias not in result.aliases:
        error_panel(
            console,
            "internal inconsistency",
            f"target '{alias}' is ready but has no ninja alias; "
            "this is a bug in the graph generator.",
        )
        raise typer.Exit(code=1)
    ninja_argv = _require_ninja(inv)
    rc = run_ninja(
        project.root,
        str(project.ninja_file),
        [alias],
        ninja_argv,
        dry_run=dry_run,
        jobs=jobs,
        keep_going=keep_going,
    )
    raise typer.Exit(code=rc)


@app.command()
def lint(
    scope: Annotated[
        LintScope,
        typer.Argument(help="Which lint suite to run (default: rtl)."),
    ] = LintScope.RTL,
    dry_run: Annotated[bool, typer.Option("--dry-run", "-n", help="Show the ninja commands without running them.")] = False,
    tool: ToolOpt = None,
) -> None:
    """Run RTL and/or C++20 linters through the generated Ninja graph."""
    project = _project()
    inv = _inventory(project, tool)
    result = _generate(project, inv)

    if scope is LintScope.RTL:
        aliases = [graph_gen.ALIAS_LINT]
    elif scope is LintScope.CPP:
        aliases = [graph_gen.ALIAS_LINT_CPP]
    else:
        aliases = [graph_gen.ALIAS_LINT, graph_gen.ALIAS_LINT_CPP]

    missing = [a for a in aliases if a not in result.aliases]
    if missing:
        blockers = []
        for name in missing:
            target = result.targets.get(name)
            if target is not None:
                for b in target.blockers:
                    if b not in blockers:
                        blockers.append(b)
        console.print(_blockers_panel(blockers, f"lint targets not buildable: {', '.join(missing)}\n"))
        raise typer.Exit(code=1)

    ninja_argv = _require_ninja(inv)
    rc = run_ninja(
        project.root,
        str(project.ninja_file),
        aliases,
        ninja_argv,
        dry_run=dry_run,
    )
    raise typer.Exit(code=rc)


@app.command()
def test(
    suite: Annotated[TestSuite, typer.Argument(help="Which test suite to run.")] = TestSuite.ALL,
    sim: Annotated[SimChoice, typer.Option("--sim", help="Simulator for the cocotb smoke tests.")] = SimChoice.VERILATOR,
    tool: ToolOpt = None,
) -> None:
    """Run test suites through the generated Ninja test edges."""
    project = _project()
    inv = _inventory(project, tool)
    result = _generate(project, inv)

    aliases: list[str]
    if suite is TestSuite.SMOKE:
        aliases = [f"test-smoke-{sim.value}"]
    elif suite is TestSuite.SPADE:
        # Active generated Spade core/unit suites only. The archived
        # SystemVerilog twin is deliberately excluded (opt-in
        # `spade-archive-sv` below).
        aliases = [f"test-spade-{sim.value}"]
    elif suite is TestSuite.ARCHIVE_SV:
        # Explicit opt-in archived SV twin comparison (rtl/archive/spade_sv/).
        aliases = [f"test-archive-spade-sv-{sim.value}"]
    elif suite is TestSuite.SW:
        aliases = ["test-sw"]
    elif suite is TestSuite.HPS:
        aliases = ["test-hps-rust"]
    elif suite is TestSuite.HPS_SIM:
        aliases = [graph_gen.ALIAS_TEST_HPS_SIM]
    elif suite is TestSuite.HPS_SIM_COSIM:
        aliases = [graph_gen.ALIAS_TEST_HPS_SIM_COSIM]
    elif suite is TestSuite.LINT:
        aliases = ["lint"]
    elif suite is TestSuite.LINT_CPP:
        aliases = [graph_gen.ALIAS_LINT_CPP]
    else:
        aliases = [f"test-smoke-{sim.value}", "test-sw", "test-hps-rust", "lint"]

    if sim is SimChoice.QUESTA and any(
        a.startswith(("test-smoke-questa", "test-spade-questa", "test-archive-spade-sv-questa"))
        for a in aliases
    ):
        problems = sim_runner.check_questa_prereqs(inv)
        if problems:
            body = "\n".join(problems)
            error_panel(console, "test smoke --sim questa: BLOCKED", body)
            raise typer.Exit(code=1)

    missing = [a for a in aliases if a not in result.aliases]
    if missing:
        blockers = []
        for name in missing:
            target = result.targets.get(name)
            if target is not None:
                blockers.extend(target.blockers)
        console.print(_blockers_panel(blockers, f"test targets not buildable: {', '.join(missing)}\n"))
        raise typer.Exit(code=1)

    ninja_argv = _require_ninja(inv)
    rc = run_ninja(project.root, str(project.ninja_file), aliases, ninja_argv)
    raise typer.Exit(code=rc)


# ---------------------------------------------------------------------------
# sources
# ---------------------------------------------------------------------------


@sources_app.command("list")
def sources_list() -> None:
    """List pinned source checkouts and their status."""
    project = _project()
    console.print(Panel(sources_table(project), title="pinned sources", border_style="cyan"))


@sources_app.command("status")
def sources_status() -> None:
    """Show each source's checkout state (read-only; never fetches)."""
    project = _project()
    git_tool = ToolInventory(root=project.root).resolve(ToolId.GIT)
    for src in project.sources:
        dest = project.root / str(src.dest)
        if not src.is_resolved:
            console.print(f"[yellow]{src.name}[/yellow]: unresolved — {src.unresolved_reason}")
            continue
        if not dest.is_dir():
            console.print(
                f"[yellow]{src.name}[/yellow]: not fetched at {src.dest} "
                f"(run: ingrid sources fetch {src.name})"
            )
            continue
        if not git_tool.found:
            console.print(f"[yellow]{src.name}[/yellow]: fetched at {src.dest} (git missing; cannot verify HEAD)")
            continue
        head = _git(git_tool.path, dest, ["rev-parse", "HEAD"]).strip()
        tag = _git(git_tool.path, dest, ["describe", "--tags", "--exact-match", "HEAD"]).strip()
        at = f"HEAD {head}" + (f" (tag {tag})" if tag else "")
        expected = src.ref.value if src.ref else "?"
        ok = tag == expected or (src.ref is not None and src.ref.kind is RefKind.COMMIT and head == expected)
        style = "green" if ok else "yellow"
        console.print(f"[{style}]{src.name}[/{style}]: {at} at {src.dest}")


@sources_app.command("fetch")
def sources_fetch(
    source: Annotated[
        Optional[str],
        typer.Option("--source", help="Fetch only this source (default: every resolved one)."),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the planned commands without running them.")] = False,
    tool: ToolOpt = None,
) -> None:
    """Fetch pinned sources (explicit; never triggered by doctor/build/test)."""
    project = _project()
    inv = _inventory(project, tool)
    git_tool = inv.resolve(ToolId.GIT)
    if not git_tool.found:
        error_panel(console, "git not found", git_tool.spec.missing_hint)
        raise typer.Exit(code=1)

    names = [s.name for s in project.sources]
    if source is not None and source not in names:
        error_panel(console, "unknown source", f"unknown source '{source}' (known: {', '.join(names)})")
        raise typer.Exit(code=1)

    failures: list[str] = []
    unresolved: list[str] = []
    mirror_map = load_build_overrides(project.root).source_mirrors
    for src in project.sources:
        if source is not None and src.name != source:
            continue
        if not src.is_resolved:
            # unresolved sources are skipped, not failures: they are open
            # decisions, reported by ingrid graph / doctor.
            unresolved.append(src.name)
            console.print(f"[yellow]{src.name}[/yellow]: unresolved — {src.unresolved_reason}")
            continue
        dest = project.root / str(src.dest)
        mirror = mirror_map.get(src.name)
        if mirror is not None and src.mirror_env:
            console.print(f"[dim]{src.name}: reusing local mirror {mirror} (objects; worktree at {src.dest})[/dim]")
            result = sources_ops.fetch_from_mirror(str(git_tool.path), src, mirror, dest, dry_run=dry_run)
        else:
            result = sources_ops.fetch_checkout(str(git_tool.path), src, dest, dry_run=dry_run)
        if result.ok:
            console.print(f"[green]{result.message}[/green]")
        else:
            failures.append(src.name)
            console.print(f"[red]{result.message}[/red]")
    if unresolved and source is None:
        console.print(
            f"[yellow]skipped unresolved sources:[/yellow] {', '.join(unresolved)} (see ingrid graph / docs/06)"
        )
    if failures:
        error_panel(console, "fetch failed", f"failed: {', '.join(sorted(set(failures)))}")
        raise typer.Exit(code=1)


def _git(git_path: str, cwd: Path, args: list[str]) -> str:
    proc = subprocess.run(
        [git_path, "-C", str(cwd), *args],
        capture_output=True,
        text=True,
    )
    return proc.stdout if proc.returncode == 0 else ""


# ---------------------------------------------------------------------------
# planned commands: honest blockers, no fake success
# ---------------------------------------------------------------------------


@app.command("deploy")
def deploy(
    image: Annotated[Optional[Path], typer.Option(help="(planned) SD-card image to deploy.")] = None,
    device: Annotated[Optional[Path], typer.Option(help="(planned) Target block device, e.g. /dev/sdX.")] = None,
) -> None:
    """Deploy artifacts to the board / write an SD image (planned, not in v2)."""
    body = (
        "'ingrid deploy' is not implemented in version 2.\n\n"
        "Planned backend: copy build artifacts to the DE10-Nano over SSH, or "
        "write the source-built image to an explicitly given device.\n\n"
        "Nothing was written, flashed, or copied. Deployment only ever happens "
        "through this explicit command.\n"
        "The source-built image IS buildable now (uv run ingrid build sd-image); "
        "flashing it to a physical card stays a separate, explicit manual step."
    )
    error_panel(console, "deploy: NOT IMPLEMENTED (v2)", body)
    raise typer.Exit(code=2)


@app.command("test-hardware")
def test_hardware(
    host: Annotated[Optional[str], typer.Option(help="(planned) board address for over-SSH hardware tests.")] = None,
) -> None:
    """Run hardware smoke tests on the DE10-Nano (planned, not in v1)."""
    body = (
        "'ingrid test-hardware' is not implemented in version 1.\n\n"
        "Planned backend: FPGA-manager configfs overlay application + UIO "
        "register/IRQ smoke tests against the running HPS Linux over SSH.\n\n"
        "Blockers today: the first QSys/HPS revision is not settled "
        "(decision 'qsys-hps-revision-1') and the modern SD image is not "
        "built yet — see docs/05 and docs/06."
    )
    error_panel(console, "test-hardware: NOT IMPLEMENTED (v1)", body)
    raise typer.Exit(code=2)


@app.command("_regenerate", hidden=True)
def _regenerate(tool: ToolOpt = None) -> None:
    """Regenerate build/build.ninja quietly (used by the Ninja regeneration rule)."""
    err = Console(stderr=True)
    try:
        project = load_project(find_project_root())
        inv = _inventory(project, tool)
        graph_gen.generate(project, inv)
    except IngridError as exc:
        err.print(f"ingrid _regenerate failed: {exc}")
        raise SystemExit(1) from None


def main() -> None:
    """Console-script entry point."""
    try:
        app()
    except IngridError as exc:
        err = Console(stderr=True)
        error_panel(err, "ingrid error", str(exc))
        raise SystemExit(1) from None


if __name__ == "__main__":  # pragma: no cover
    main()
