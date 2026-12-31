const std = @import("std");

pub fn build(b: *std.Build) void {
    const optimize = b.option(
        std.lang.Optimize,
        "optimize",
        "Optimization mode for the freestanding kernel ELF",
    ) orelse .small;
    const platform_zig = b.option(
        []const u8,
        "platform_zig",
        "Path to generated ingrid_platform.zig (relative to kernel/)",
    ) orelse "../build/generated/ingrid_platform.zig";

    // Target the Ingrid Spade RV64IMAC + Zbb + Zicsr + Zicntr S-mode core:
    // keep 64-bit I, M, A (Zaamo+Zalrsc), C (Zca), Zbb, Zicsr, Zicntr;
    // keep floating-point F/D disabled.
    const rv64im_target = b.resolveTargetQuery(.{
        .cpu_arch = .riscv64,
        .os_tag = .freestanding,
        .abi = .none,
        .cpu_model = .{ .explicit = &std.Target.riscv.cpu.baseline_rv64 },
        .cpu_features_sub = std.Target.riscv.featureSet(&.{
            .d,
            .f,
        }),
        .cpu_features_add = std.Target.riscv.featureSet(&.{
            .i,
            .m,
            .a,
            .zaamo,
            .zalrsc,
            .c,
            .zca,
            .zbb,
            .zicsr,
            .zicntr,
        }),
    });

    const platform_mod = b.createModule(.{
        .root_source_file = b.path(platform_zig),
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
    });

    const kernel_lib_mod = b.createModule(.{
        .root_source_file = b.path("src/lib.zig"),
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .imports = &.{
            .{ .name = "platform", .module = platform_mod },
        },
    });

    const root_mod = b.createModule(.{
        .root_source_file = b.path("src/main.zig"),
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .unwind_tables = .none,
        .strip = false,
        .imports = &.{
            .{ .name = "kernel", .module = kernel_lib_mod },
            .{ .name = "platform", .module = platform_mod },
        },
    });

    const exe = b.addExecutable(.{
        .name = "kernel.elf",
        .root_module = root_mod,
    });
    exe.entry = .disabled;
    exe.bundle_compiler_rt = false;
    exe.link_function_sections = true;
    exe.setLinkerScript(b.path("link.ld"));

    b.installArtifact(exe);

    // OpenSBI S-mode kernel target (`0x8020_0000`, `-mcmodel=medium`, dynamic
    // FDT + SiFive PLIC + SBI v2.0 DBCN/TIME/SRST). Built alongside the legacy
    // BRAM M-monitor `kernel.elf` (`0x8000_0000`) so existing tests stay green
    // during the OpenSBI transition.
    const opensbi_root_mod = b.createModule(.{
        .root_source_file = b.path("src/main_opensbi.zig"),
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .unwind_tables = .none,
        .strip = false,
        .imports = &.{
            .{ .name = "kernel", .module = kernel_lib_mod },
            .{ .name = "platform", .module = platform_mod },
        },
    });
    const opensbi_exe = b.addExecutable(.{
        .name = "kernel-opensbi.elf",
        .root_module = opensbi_root_mod,
    });
    opensbi_exe.entry = .disabled;
    opensbi_exe.bundle_compiler_rt = false;
    opensbi_exe.link_function_sections = true;
    opensbi_exe.setLinkerScript(b.path("link_opensbi.ld"));

    const install_opensbi_elf = b.addInstallArtifact(opensbi_exe, .{});
    const opensbi_bin = b.addObjCopy(opensbi_exe.getEmittedBin(), .{
        .format = .binary,
    });
    const install_opensbi_bin = b.addInstallBinFile(opensbi_bin.getOutput(), "kernel-opensbi.bin");
    b.getInstallStep().dependOn(&install_opensbi_elf.step);
    b.getInstallStep().dependOn(&install_opensbi_bin.step);

    const opensbi_step = b.step(
        "opensbi",
        "Build OpenSBI S-mode kernel ELF and raw binary (linked at 0x8020_0000)",
    );
    opensbi_step.dependOn(&install_opensbi_elf.step);
    opensbi_step.dependOn(&install_opensbi_bin.step);

    // Host-native unit tests for hardware-independent kernel modules.
    const host_target = b.graph.host;
    const host_platform_mod = b.createModule(.{
        .root_source_file = b.path(platform_zig),
        .target = host_target,
        .optimize = .debug,
    });
    const host_lib_mod = b.createModule(.{
        .root_source_file = b.path("src/lib.zig"),
        .target = host_target,
        .optimize = .debug,
        .imports = &.{
            .{ .name = "platform", .module = host_platform_mod },
        },
    });
    const unit_tests = b.addTest(.{
        .root_module = host_lib_mod,
    });
    const run_unit_tests = b.addRunArtifact(unit_tests);

    // Freestanding RV64IMAC+Zbb+Zicntr cross-compile check for `frame_alloc.zig`:
    // forces semantic analysis and codegen of every public Allocator method on
    // Ingrid's exact freestanding target (zero host/OS/libc/FP dependencies).
    const rv64_frame_alloc_mod = b.createModule(.{
        .root_source_file = b.path("src/frame_alloc.zig"),
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .imports = &.{
            .{ .name = "platform", .module = platform_mod },
        },
    });
    const wf = b.addWriteFiles();
    const rv64_check_src = wf.add(
        "check_frame_alloc_rv64.zig",
        \\const fa = @import("frame_alloc");
        \\
        \\export fn checkFrameAllocDdrStart() u64 {
        \\    return fa.platformDdrRange().start;
        \\}
        \\
        \\export fn checkFrameAllocContract(meta_ptr: [*]u8, meta_len: usize) u32 {
        \\    const range = fa.platformDdrRange();
        \\    const req = fa.Allocator.requiredMetadataBytes(range) catch return 1;
        \\    if (meta_len < req) return 2;
        \\    var alloc = fa.Allocator.init(meta_ptr[0..meta_len], range, &.{}) catch return 3;
        \\    const run = alloc.allocRun(1, 1) catch return 4;
        \\    alloc.freeRun(run) catch return 5;
        \\    return alloc.stats().free_pages;
        \\}
        \\
    );
    const rv64_check_mod = b.createModule(.{
        .root_source_file = rv64_check_src,
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .unwind_tables = .none,
        .imports = &.{
            .{ .name = "frame_alloc", .module = rv64_frame_alloc_mod },
        },
    });
    const rv64_frame_alloc_obj = b.addObject(.{
        .name = "frame_alloc_rv64_check",
        .root_module = rv64_check_mod,
    });
    const check_freestanding_step = b.step(
        "check-frame-alloc-freestanding",
        "Cross-compile frame_alloc.zig for freestanding RV64IMAC+Zbb+Zicntr (-mcmodel=medium)",
    );
    check_freestanding_step.dependOn(&rv64_frame_alloc_obj.step);

    const test_step = b.step("test", "Run host-native kernel library unit tests");
    test_step.dependOn(&run_unit_tests.step);
    test_step.dependOn(&rv64_frame_alloc_obj.step);

    // Dedicated behavioral contract test suite for the Physical-Frame Allocator
    // exercise (`kernel/src/frame_alloc_test.zig`). Compiles cleanly against
    // the stubbed `frame_alloc.zig` and fails with `error.Unimplemented` until
    // the allocator is implemented.
    const host_frame_alloc_mod = b.createModule(.{
        .root_source_file = b.path("src/frame_alloc.zig"),
        .target = host_target,
        .optimize = .debug,
        .imports = &.{
            .{ .name = "platform", .module = host_platform_mod },
        },
    });
    const frame_alloc_test_mod = b.createModule(.{
        .root_source_file = b.path("src/frame_alloc_test.zig"),
        .target = host_target,
        .optimize = .debug,
        .imports = &.{
            .{ .name = "platform", .module = host_platform_mod },
            .{ .name = "frame_alloc", .module = host_frame_alloc_mod },
        },
    });
    const frame_alloc_tests = b.addTest(.{
        .root_module = frame_alloc_test_mod,
    });
    const run_frame_alloc_tests = b.addRunArtifact(frame_alloc_tests);
    const frame_alloc_test_step = b.step(
        "test-frame-alloc",
        "Run physical-frame allocator behavioral contract test suite on host",
    );
    frame_alloc_test_step.dependOn(&run_frame_alloc_tests.step);

    // Freestanding RV64 cross-compile check for `mmu.zig` + `fdt.zig` + `plic.zig` + `opensbi.zig`.
    const rv64_mmu_check_src = wf.add(
        "check_mmu_rv64.zig",
        \\const k = @import("kernel");
        \\
        \\export fn checkMmuAndOpenSbiContract(dtb_addr: u64, root_phys: u64) u64 {
        \\    _ = k.opensbi.probeExtension(k.opensbi.eid_dbcn);
        \\    const dtb_slice = k.fdt.sliceFromAddr(dtb_addr) catch return 1;
        \\    const cfg = k.fdt.parseBootConfig(dtb_slice, dtb_addr) catch return 2;
        \\    if (cfg.plic) |p| {
        \\        const plic = k.plic.Plic.init(p.base, k.plic.default_s_context, p.ndev orelse 4);
        \\        plic.setThreshold(0);
        \\    }
        \\    const satp = k.mmu.Satp.sv39(root_phys) catch return 3;
        \\    return satp.toU64();
        \\}
        \\
    );
    const rv64_mmu_check_mod = b.createModule(.{
        .root_source_file = rv64_mmu_check_src,
        .target = rv64im_target,
        .optimize = optimize,
        .code_model = .medium,
        .unwind_tables = .none,
        .imports = &.{
            .{ .name = "kernel", .module = kernel_lib_mod },
        },
    });
    const rv64_mmu_obj = b.addObject(.{
        .name = "mmu_opensbi_rv64_check",
        .root_module = rv64_mmu_check_mod,
    });
    const check_mmu_step = b.step(
        "check-mmu-freestanding",
        "Cross-compile mmu/fdt/plic/opensbi for freestanding RV64IMAC+Zbb+Zicntr (-mcmodel=medium)",
    );
    check_mmu_step.dependOn(&rv64_mmu_obj.step);
    test_step.dependOn(&rv64_mmu_obj.step);

    // Dedicated behavioral contract test suite for the Sv39 MMU exercise
    // (`kernel/src/mmu_test.zig`). Compiles cleanly against stubbed `mmu.zig`
    // and fails loudly with `error.Unimplemented` until implemented.
    const host_mmu_mod = b.createModule(.{
        .root_source_file = b.path("src/mmu.zig"),
        .target = host_target,
        .optimize = .debug,
        .imports = &.{
            .{ .name = "platform", .module = host_platform_mod },
        },
    });
    const mmu_test_mod = b.createModule(.{
        .root_source_file = b.path("src/mmu_test.zig"),
        .target = host_target,
        .optimize = .debug,
        .imports = &.{
            .{ .name = "mmu", .module = host_mmu_mod },
        },
    });
    const mmu_tests = b.addTest(.{
        .root_module = mmu_test_mod,
    });
    const run_mmu_tests = b.addRunArtifact(mmu_tests);
    const mmu_test_step = b.step(
        "test-mmu",
        "Run Sv39 MMU behavioral contract test suite on host",
    );
    mmu_test_step.dependOn(&run_mmu_tests.step);
}
