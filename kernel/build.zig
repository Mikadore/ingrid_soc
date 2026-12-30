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
    const test_step = b.step("test", "Run host-native kernel library unit tests");
    test_step.dependOn(&run_unit_tests.step);
}
