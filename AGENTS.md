# Project guidance

## GitHub workflow

- Do all repository work, including documentation-only changes, on feature
  branches and submit it through pull requests; do not commit or push directly
  to the default branch. Continue on an existing PR branch when the task
  belongs to that PR. For new work, use the `codex/` branch prefix unless the
  user specifies another name.
- Rebase feature branches onto the latest base branch and use the PR rebase
  merge method (`gh pr merge --rebase`). Do not create merge commits unless a
  Git emergency requires one; document the reason when that exception applies.
- Use the `gh` CLI to inspect, create, and update pull requests. Keep PR titles
  and descriptions current with the branch contents and verified results.
- When `agent-run` is configured, prefer `agent-run git ...` and
  `agent-run gh ...` for commits, pushes, and PR changes so a GitHub App bot
  owns GitHub authentication and PR authorship. Check configured identities
  with `agent-run profiles` (offline) or `agent-run doctor`, and keep one
  stable author profile per worktree/branch (`agent-run status`,
  `agent-run assign <profile>`, or `agent-run --profile <name> ...`). Pass
  accurate `--harness` and `--model` flags (or `AGENT_RUN_HARNESS` /
  `AGENT_RUN_MODEL`) before the wrapped command for Git commit attribution
  when known; never guess a model name (omit `--model` if unknown, since
  `--model` requires `--harness`).
- For PR reviews, use `agent-run review --profile <reviewer> --pr <number|url>`
  (`--check` to verify distinct-reviewer eligibility and `reviewDecision`, or
  `-- gh pr review ...`) with a distinct GitHub App bot in a fresh review
  session with independent context. Posting a bot review proves submission
  only; GitHub branch protection and rulesets govern required approvals.
- Fall back honestly when `agent-run` or a distinct reviewer bot is
  unavailable: use the available authenticated `gh` identity for authoring or
  defer to manual human review, and report the exact identity and limitation.
  Never present a same-identity review or PR comment as independent approval.
- Do not create bot attribution manually, forge co-author or reviewer
  attribution, or bypass `agent-run` to make a commit, PR, or review appear
  bot- or reviewer-authored.
- **NEVER invoke external agent CLIs (`opencode`, `codex`, `claude`, etc.) or
  probe/try out different models or API providers unless directly and
  specifically instructed by the user.** Those CLIs can consume limited paid
  API credits (e.g., OpenRouter, AIHubMix). Always use native in-harness
  subagents for delegation, and ask the user if unsure.

## Project shape

- Keep Python as the typed source of build policy and Ninja as the command
  runner. New build steps belong in the generated Ninja graph; do not replace
  this flow with a second top-level build system.
- Use Bender for HDL dependencies and ordered, target-specific HDL source
  sets. Bender feeds the existing Ninja graph.
- The repository root is the Swim project: `swim.toml`/`swim.lock` at the
  root, Spade sources under `src/` (`src/main.spade` today), generated
  SystemVerilog at `build/spade.sv` (Ninja invokes the pinned Swim project;
  Bender consumes the generated output). `swim clean` wipes the whole shared
  `build/` directory — document that consequence before relying on it. Do
  not add non-Spade directories under `src/`: Swim treats each directory
  there as a Spade module. Keep Cocotb on the existing runner.
- The active RV64IM core and core-domain peripherals live in the `src/`
  Spade workspace (`src/main.spade`, `src/uart.spade`, `src/clint.spade`,
  etc.). Treat `rtl/ingrid` as reference material and `rtl/` as a reusable
  component library. Preserve Swim's module layout and route source ordering
  through Bender and the existing Ninja graph.
- Keep Rust HPS userspace library/CLI code under `hps` in the root Cargo
  workspace, built through the existing Python/Ninja graph. Do not replace
  its ARM Cortex-A9 cross-build with the RISC-V GCC or the Linux image cross
  compiler. Zig is reserved for software that runs on the FPGA soft core
  (`sw`), kept in the repository without forcing Zig into Cargo. See
  `docs/history/decisions/25-hps-firmware-migration-baseline.md` for the
  agreed baseline.
- Keep the reusable build-system implementation in `pybuild` (CLI under
  `pybuild/cli/`) and the project-specific description in the root
  `build.py`; pybuild loads the description from `build.py`, so values
  appear in exactly one place.
- Keep generated files under `build/` or other documented output directories.
  Edit their declarations or generators, not generated copies.

## RTL architecture

- The new core targets RV64. Architectural registers, the PC, immediates, ALU
  operands/results, and register-file values use `XLEN`.
- RV32 instruction encoding width is a separate fixed parameter
  (`INSTR_WIDTH=32`). Physical fetch/data address width is separately
  configurable as `ADDR_WIDTH`; do not infer either width from `XLEN`.
- Implement the RV64I base integer behavior and RV64 word operations with
  their required 32-bit result sign extension. Keep unsupported extensions
  and privileged behavior explicit in decode/documentation.
- Use Avalon-MM as the core-facing memory/peripheral interface. A single
  Avalon-MM master can arbitrate instruction and data requests, but can issue
  only one command at a time; define how the unselected request is held or
  stalled, how read responses are tagged, and what latency the core accepts.
- RAM may use portable inferred RTL or Quartus On-Chip Memory IP behind the
  Avalon-MM boundary. Keep vendor-specific IP outside the core interface.
  Document and verify the selected width, ports, clocks, byte enables, read
  latency, and read-during-write/collision behavior against the core contract.
  Keep memory/register maps declarative and generate their RTL/software
  constants through Ninja.
- Do not assume the reference modules in `rtl/ingrid` are the new core or its
  RAM implementation. Claim a working system only after the new core and the
  selected memory contract pass functional, program-level verification.

## C++ tooling and style

- Enforce **C++20** (`-std=c++20`, `CMAKE_CXX_STANDARD 20`,
  `CMAKE_CXX_STANDARD_REQUIRED ON`, `CMAKE_CXX_EXTENSIONS OFF`) for all C++
  code in the repository (e.g., `sim/verilator/`).
- Use **`{fmt}`** (`fmt::print`, `fmt::format`) — or **`spdlog`** when
  structured logging is needed — instead of `<iostream>`, `std::cout`,
  `std::cerr`, or `std::endl`.
- Standardize C++ builds and dependency management on **CMake (Ninja
  generator)** + **Conan 2** (`conanfile.txt` + committed `conan.lock`), kept
  hidden behind the top-level Python/Ninja build graph (`pybuild/cpp_ops.py`
  invoked via `uv run ingrid build hps-sim`, `uv run ingrid lint cpp`, and
  `uv run ingrid test hps-sim`). Do not bypass the top-level Ninja graph with
  a second standalone entry point, and never hardcode machine-specific paths.
- Keep Verilator-generated C++ isolated in its own library target with
  `SYSTEM` include directories so project C++ targets compile cleanly under
  strict warnings (`-Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror`).
- Require every C++ change to pass `uv run ingrid lint cpp` (Ninja target
  `lint-cpp`): strict C++20 compiler warnings, `clang-tidy` per `.clang-tidy`
  (`WarningsAsErrors: '*'`, driven by CMake's `compile_commands.json`),
  `clang-format --dry-run --Werror` per `.clang-format`, and `cppcheck` when
  installed.

## Build and verification

- Preserve the `uv` project, `ingrid` CLI, generated Ninja graph, and existing
  smoke flows. Typical checks are `uv run pytest`, `uv run ingrid test`,
  `uv run ingrid lint cpp`, and `uv run ingrid build firmware`.
- Keep cocotb tests runnable under Verilator and Questa. Questa remains
  license-gated; report that blocker instead of silently substituting another
  simulator.
- Keep the Rust HPS library/CLI ARM Cortex-A9 cross-build and compile-check
  path, and the Zig soft-core firmware build path.
- Keep RTL source ordering explicit through Bender targets; package files
  must precede modules that import them.
- A lint result is not functional verification. A built SD image and static
  partition/filesystem checks are not evidence of a DE10-Nano hardware boot.
  State which level was actually checked.

## Platform and scope boundaries

- Do not invent Platform Designer HPS component parameters, bridge choices,
  pin assignments, address maps, or IRQ assignments. Keep
  `qsys-hps-revision-1` blocked until those facts are confirmed.
- Keep unagreed next-stage architectural features — including Sv39 MMU core
  integration (while `src/mmu.spade` remains standalone), write-back or
  set-associative cache upgrades (`v1`), multi-hart coherence, and Linux
  execution on the soft core — documented as roadmap items. Do not implement
  them before their architecture and verification plan are agreed.
- Never write to an SD card or program hardware as a side effect of a build,
  test, or validation command. Keep flashing and board boot explicit.
- Keep first-boot credentials machine-local and out of source control.

## Documentation maintenance

- Keep every file under `docs/` in **pure GitHub-Flavored Markdown** so docs
  remain cleanly readable by humans, GitHub, and coding agents. Do not put
  Sphinx/MyST-only directives (`{toctree}`, `{ref}`, `:::{note}`) inside
  `docs/`. Standard ```` ```mermaid ```` fences, GFM tables, GitHub alerts
  (`> [!NOTE]`), and relative `.md` links are rendered by the separate Sphinx
  pipeline (`docs-site/` → `build/docs/html/` via Ninja).
- Maintain the strict separation between **living docs** and **history**:
  - **Living docs** (`docs/getting-started/`, `docs/architecture/`,
    `docs/core-overview/`, `docs/subsystems/`, `docs/features/`) describe how
    the system works *today*. Keep living docs continuously up to date in the
    **same task or PR** whenever implementation work changes core ISA
    behavior, microarchitecture/FSM states, memory/coherence/MMU semantics,
    Avalon-MM signaling, memory/IRQ maps, QSys wiring, HPS CLI behavior, or
    Zig firmware/kernel structure. Do not leave stale banners, outdated scope
    claims, or deferred doc debt contradicting the body text or code.
  - **New living docs for nontrivial features:** whenever a nontrivial
    feature or subsystem is added and lacks a dedicated living doc, create a
    pure-GFM living doc under the appropriate `docs/` section in the same
    PR, register it in `docs-site/nav.toml` and `docs/index.md` (plus any
    section index such as `docs/core-overview/index.md`), and verify the site
    builds cleanly with zero warnings via `uv run ingrid build docs` (requires
    `uv sync --group docs`).
  - **Historical records** (`docs/history/decisions/`,
    `docs/history/experiments/`, `docs/history/bringup-log/`) are immutable
    point-in-time records of design audits, architectural decisions, timing
    and Fmax experiments, performance baselines, and hardware bring-up runs.
    Never rewrite existing history to match newer behavior; instead, capture
    valuable engineering lessons, design trade-offs, timing/resource
    observations, and board runs in new numbered/dated entries under
    `docs/history/`, record the milestone in `docs/history/changelog.md`, and
    cite exact commit SHAs and actual verification levels (lint vs.
    simulation vs. Quartus STA vs. live silicon).
- Keep declarative memory and register constants in `build.py`
  (`PlatformMapConfig`). Do not copy-paste generated register tables by hand
  when `pybuild.mapgen` renders the authoritative view into the docs build.
- Keep subsystem `README.md` files (`hps/README.md`, `sw/zig/README.md`,
  `rtl/ingrid/README.md`, `platform/ghrd/ip/ingrid_mailbox/README.md`, etc.)
  accurate next to their code — the Sphinx staging step pulls them into the
  documentation site without duplicating them.
- When adding, renaming, or removing any page under `docs/`, update
  `docs-site/nav.toml` (and `docs/index.md` / `docs/history/changelog.md` as
  appropriate) and verify the site builds cleanly without warnings via
  `uv run ingrid build docs` (requires `uv sync --group docs`).
