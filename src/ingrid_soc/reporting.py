"""Rich rendering for CLI output (panels, tables, trees).

Rendering is separated from command logic so the CLI stays testable and
the output stays consistent across commands.  All dynamic text that
enters markup-mode ``console.print`` calls is escaped -- tool paths,
blocker messages and decisions may contain characters that look like
rich markup tags.
"""

from __future__ import annotations

from collections.abc import Sequence
from rich import box
from rich.console import Console, Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ingrid_soc.config.project import ProjectConfig
from ingrid_soc.ninja.model import Blocker, GenerationResult, TargetResult
from ingrid_soc.tools.resolve import ToolInventory
from ingrid_soc.tools.spec import RequirementKind, TargetId


def error_panel(console: Console, title: str, body: str) -> None:
    console.print(Panel(Text(body), title=title, border_style="red"))


def info_panel(console: Console, title: str, body: str) -> None:
    console.print(Panel(Text(body), title=title, border_style="blue"))


def tool_table(inv: ToolInventory, target: TargetId) -> Table:
    table = Table(box=box.SIMPLE_HEAVY, show_header=True, expand=False)
    table.add_column("Tool", style="bold")
    table.add_column("Role")
    table.add_column("Status", justify="center")
    table.add_column("Version")
    table.add_column("Origin / path", overflow="fold")
    for spec, resolved, kind in inv.tools_for_target(target):
        version = ""
        if resolved.found:
            v = inv.version(spec.id)
            version = v.version or (v.error or "unknown")
        role = "required" if kind is RequirementKind.REQUIRED else "optional"
        origin = resolved.origin.value.replace("-", " ") if resolved.origin else ""
        if resolved.found:
            if resolved.container_exe is not None or resolved.path is None:
                where = Text(f"{origin}: {resolved.detail}" if resolved.origin else resolved.detail,
                             overflow="fold")
            else:
                where = Text(f"{origin}: {resolved.path}" if origin else str(resolved.path),
                             overflow="fold")
        else:
            note = inv.policy_note(spec.id)
            where = Text(note, style="dim yellow") if note else Text("", overflow="fold")
        table.add_row(
            Text(spec.description),
            Text(role, style="bold" if role == "required" else "dim"),
            Text("ok", style="green") if resolved.found else Text("missing", style="red"),
            Text(version, overflow="fold"),
            where,
        )
    return table


def blockers_table(blockers: Sequence[Blocker]) -> Table:
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column("kind", style="bold red", width=20)
    table.add_column("message", overflow="fold")
    for b in blockers:
        msg = Text(b.message)
        if b.remedy:
            msg = Text.assemble(msg, Text.from_markup(f"\n[dim]→ {escape(b.remedy)}[/dim]"))
        table.add_row(Text(f"[{b.kind.value}]"), msg)
    return table


def target_panel(project: ProjectConfig, inv: ToolInventory, target: TargetId) -> Panel:
    parts: list = [tool_table(inv, target)]
    decisions = [d for d in project.decisions if target in d.blocks]
    if decisions:
        t = Table(box=None, show_header=False, pad_edge=False)
        t.add_column("d", overflow="fold")
        for d in decisions:
            t.add_row(
                Text.assemble(
                    Text("OPEN DECISION ", style="bold yellow"),
                    Text(d.title + "\n"),
                    Text(d.detail + "\n"),
                    Text.from_markup(f"[dim]→ recommendation: {escape(d.recommendation)} (see {escape(d.docs)})[/dim]"),
                )
            )
        parts.append(Text(""))
        parts.append(t)
    missing = [spec.id.value for spec, _ in inv.missing_required(target)]
    if missing:
        title = f"target {target.value}  —  missing required: {', '.join(missing)}"
        style = "red"
    else:
        title = f"target {target.value}  —  tools ok"
        style = "green"
    return Panel(Group(*parts), title=title, border_style=style)


def sources_table(project: ProjectConfig) -> Table:
    table = Table(box=box.SIMPLE_HEAVY, show_header=True)
    table.add_column("Source", style="bold")
    table.add_column("Repo", overflow="fold")
    table.add_column("Pinned ref")
    table.add_column("Dest")
    table.add_column("Status")
    for src in project.sources:
        fetched = (project.root / str(src.dest)).exists()
        ref = f"commit {src.ref.value[:12]}" + (f" (tag {src.tag})" if src.tag else "")
        if not src.is_resolved:
            status = Text("unresolved (open decision)", style="yellow")
        elif fetched:
            status = Text("fetched", style="green")
        else:
            status = Text("not fetched (ingrid sources fetch)", style="yellow")
        table.add_row(
            Text(src.name),
            Text(src.repo or "—"),
            Text(ref if src.ref else "—"),
            Text(str(src.dest)),
            status,
        )
    return table


def env_table(inv: ToolInventory) -> Table:
    table = Table(box=None, show_header=False, pad_edge=False)
    table.add_column("n", style="dim", width=22)
    table.add_column("v", overflow="fold")
    interesting = (
        "INGRID_ROOT",
        "QUARTUS_ROOTDIR",
        "QUESTA_HOME",
        "SALT_LICENSE_SERVER",
    )
    for name in interesting:
        val = inv.env.get(name)
        if val:
            table.add_row(Text(name), Text(val))
    for key in sorted(inv.env):
        if key.startswith("INGRID_TOOL_"):
            table.add_row(Text(key), Text(inv.env[key]))
    if table.row_count == 0:
        table.add_row(Text("(none set)"), Text(""))
    return table


def package_versions() -> list[tuple[str, str]]:
    from importlib import metadata

    out = []
    for dist in ("cocotb", "cocotbext-axi", "cocotb-bus", "typer", "rich"):
        try:
            out.append((dist, metadata.version(dist)))
        except metadata.PackageNotFoundError:  # pragma: no cover
            out.append((dist, "not installed"))
    return out


def graph_report(
    console: Console,
    result: GenerationResult,
    project: ProjectConfig,
    groups: Sequence[str],
) -> None:
    console.print(
        Panel(
            Text(
                f"{result.path}  ({result.edge_count} edges, "
                f"{'regenerated' if result.changed else 'unchanged'})\n"
                f"ninja usage: ninja -f {result.path} <target>"
            ),
            title="generated ninja graph",
            border_style="cyan",
        )
    )
    for group in groups:
        console.print()
        console.rule(f"[bold]group: {escape(group)}")
        for name, target in result.targets.items():
            if not _in_group(target, group):
                continue
            _print_target(console, name, target)
    console.print()
    aliases = ", ".join(result.aliases) if result.aliases else "(none)"
    console.print(f"[dim]ready ninja targets: {escape(aliases)}[/dim]")
    console.print(f"[dim]introspection: ninja -f {result.path} -t targets | -t query <target>[/dim]")


def _in_group(target: TargetResult, group: str) -> bool:
    if group == "all":
        return True
    if group == "image":
        return target.group in (TargetId.LINUX, TargetId.SD_IMAGE)
    return target.group is not None and target.group.value == group


def _print_target(console: Console, name: str, target: TargetResult) -> None:
    if target.ready:
        state = "[green]ready[/green]"
    else:
        state = "[red]blocked[/red]"
    console.print(f"[bold]{escape(name)}[/bold] {state} — {escape(target.description)}")
    if target.outputs:
        console.print(f"  [dim]outputs: {escape(', '.join(target.outputs))}[/dim]")
    for b in target.blockers:
        console.print(f"  [red]{escape(f'[{b.kind.value}]')}[/red] {escape(b.message)}")
        if b.remedy:
            console.print(f"    [dim]→ {escape(b.remedy)}[/dim]")


def build_blockers_report(
    console: Console, group_label: str, blockers: Sequence[Blocker]
) -> None:
    title = f"build {group_label}: BLOCKED"
    body = Table(box=None, show_header=False)
    body.add_column("k", style="bold red", no_wrap=True)
    body.add_column("m", overflow="fold")
    for b in blockers:
        msg = Text(b.message)
        if b.remedy:
            msg = Text.assemble(msg, Text.from_markup(f"\n[red]→ {escape(b.remedy)}[/red]"))
        body.add_row(Text(f"[{b.kind.value}]"), msg)
    console.print(Panel(body, title=title, border_style="red"))
    console.print(
        "[dim]Nothing was built and nothing was downloaded; resolve the "
        "blockers above or pick a different target.[/dim]"
    )
