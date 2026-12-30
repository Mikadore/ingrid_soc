# Physical-Frame Allocator Exercise (`kernel/src/frame_alloc.zig`)

This document describes the post-acceptance **Physical-Frame Allocator**
implementation exercise for Ingrid's freestanding Zig kernel (`kernel/`),
designed to manage 4 KiB physical page frames across Ingrid's verified **64 MiB
DDR3 main-memory window** (`[0x8000_0000, 0x8400_0000)` = `16,384` pages) or
any page-aligned physical region.

> [!NOTE]
> **Implementation Status:** `kernel/src/frame_alloc.zig` intentionally exports
> the locked public interface and `error.Unimplemented` stubs only. The
> allocator internals are left unimplemented for you to build and verify
> against the host-side contract test suite in
> `kernel/src/frame_alloc_test.zig`.

---

## 1. Architectural Independence

The frame allocator is intentionally pure, deterministic, and standalone:

- **Cache-independent:** makes no assumptions about whether `ingrid_cache_seam`
  is pass-through (`HAS_CACHE_STORAGE = 0`) or backed by a future on-chip L1
  cache.
- **MMU-independent:** manages flat physical addresses (`PhysAddr = u64`) under
  both today's `satp=Bare` S-mode kernel and future Sv39 page-table allocation
  (including `alignment_pages = 512` for 2 MiB megapages).
- **Freestanding & allocation-free:** uses caller-supplied metadata memory
  (`metadata: []u8`), performs zero heap allocations or syscalls, and compiles
  identically on the host and on Ingrid's `riscv64-freestanding`
  (`RV64IMAC + Zbb + Zicntr`, `-mcmodel=medium`) target.
- **Declarative platform range:** `platformDdrRange()` sources
  `[platform.ddr.core_base, platform.ddr.core_end)` directly from generated
  `build/generated/ingrid_platform.zig` (never hardcoded).

---

## 2. Locked Public Interface

Defined in `kernel/src/frame_alloc.zig`:

```zig
pub const PageSize: usize = 4096;
pub const PhysAddr = u64;
pub const PhysRange = struct { start: PhysAddr, end: PhysAddr }; // half-open [start, end)
pub const PageRun = struct { base: PhysAddr, count: u32 };
pub const Stats = struct {
    total_pages: u32,
    free_pages: u32,
    reserved_pages: u32,
    allocated_pages: u32,
};

pub const InitError = error{
    InvalidRange,
    UnalignedRange,
    RangeTooLarge,
    MetadataTooSmall,
    Unimplemented,
};

pub const AllocError = error{
    InvalidCount,
    InvalidAlignment,
    OutOfMemory,
    Unimplemented,
};

pub const FreeError = error{
    InvalidRun,
    UnalignedAddress,
    OutOfRange,
    ReservedPage,
    NotAllocated,
    Unimplemented,
};

pub fn platformDdrRange() PhysRange;

pub const Allocator = struct {
    pub fn requiredMetadataBytes(managed: PhysRange) InitError!usize;
    pub fn init(metadata: []u8, managed: PhysRange, reserved: []const PhysRange) InitError!Allocator;
    pub fn allocRun(self: *Allocator, count: u32, alignment_pages: u32) AllocError!PageRun;
    pub fn freeRun(self: *Allocator, run: PageRun) FreeError!void;
    pub fn stats(self: *const Allocator) Stats;
};
```

---

## 3. Behavioral Contract Summary

| Method | Required Behavior |
|---|---|
| `requiredMetadataBytes(managed)` | Rejects empty/inverted (`start >= end`, `InvalidRange`), unaligned (`UnalignedRange`), or `> maxInt(u32)` pages (`RangeTooLarge`). Returns minimum `metadata.len` needed for `managed`. |
| `init(metadata, managed, reserved)` | Validates `managed` and `metadata.len >= requiredMetadataBytes(managed)` (`MetadataTooSmall`). Initializes/clears metadata itself (does not assume zeroed input). For each `r` in `reserved`: `r.start > r.end` -> `InvalidRange`; `r.start == r.end` -> no-op; otherwise intersects `[r.start, r.end)` with `managed` and marks every touched 4 KiB page permanently reserved (counting overlaps once). |
| `allocRun(count, alignment_pages)` | `count == 0` -> `InvalidCount`; `alignment_pages == 0` or not power-of-two -> `InvalidAlignment`. Returns the lowest-address (**first-fit**) contiguous free run whose physical `base` satisfies `base % (alignment_pages * PageSize) == 0` (overflow-safe). Returns `OutOfMemory` with state unchanged if no run fits. |
| `freeRun(run)` | `run.count == 0` -> `InvalidRun`; unaligned `base` -> `UnalignedAddress`; out-of-range or `u64` wrap -> `OutOfRange`; any reserved page -> `ReservedPage`; any free/double-freed page -> `NotAllocated`. **Atomic**: validates the entire run before mutating any page. Supports splitting multi-page runs and automatic coalescing on reuse. |
| `stats()` | Always satisfies `free_pages + reserved_pages + allocated_pages == total_pages` after `init` and after every operation (success or failure). |

### Suggested Compact Design

A two-bitmap design (1 bit `allocated`, 1 bit `reserved` per page) needs only
`2 * ceil(total_pages / 8)` bytes of metadata: for Ingrid's 64 MiB DDR3
(`16,384` pages), that is **`4,096` bytes — a single 4 KiB page** that can live
directly inside managed DDR3 with its physical page passed in `reserved`.

---

## 4. Verification Commands

Run purely on the host (no DE10-Nano hardware, QEMU, or Verilator required):

```bash
# 1. Run the behavioral contract suite (fails with error.Unimplemented until implemented)
cd kernel && ../toolchain/zig-0.17.1/zig build test-frame-alloc

# 2. Verify freestanding RV64IMAC + Zbb + Zicntr (-mcmodel=medium) cross-compilation
cd kernel && ../toolchain/zig-0.17.1/zig build check-frame-alloc-freestanding

# 3. Run the default repository kernel host test suite (always green)
ninja -f build/build.ninja test-kernel-host
```

The contract test suite (`kernel/src/frame_alloc_test.zig`) verifies:

1. Exact region boundaries (`platformDdrRange()` 64 MiB = 16,384 pages, single-page region, high 64-bit boundary).
2. Unaligned, cross-page, overlapping, adjacent, empty, inverted, superset, and partly/fully out-of-range reservations.
3. Metadata sizing, undersized/dirty buffers, invalid ranges, and `u64`/`u32` overflow defenses.
4. First-fit placement, fragmentation, coalescing, sub-run splitting, and physical-address power-of-two alignments (including 2 MiB megapages).
5. Invalid, double, reserved, out-of-range, and atomic mixed-run frees.
6. `Stats` invariants and self-hosted metadata living inside managed RAM.
7. A deterministic 600-operation randomized sequence cross-checked against a self-contained reference model.
