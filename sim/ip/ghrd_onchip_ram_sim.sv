// Simulation wrapper for the GHRD on-chip RAM Platform Designer IP.
//
// DUT top for sim/test/test_ghrd_onchip_ram.py. It binds the generated
// synthesis module of the saved system's dual-port on-chip RAM
// (build/ghrd/soc_system/synthesis/submodules/
// soc_system_onchip_memory2_0.v, produced by `ninja platform-generate`)
// and exposes its two Avalon-MM memory ports under s1/s2 names that match
// the Platform Designer slave names. Port s1 is the HPS-side port
// (mm_bridge_0.m0 in the GHRD) and port s2 is the shell-side port
// (ingrid_spade_core.avm).
//
// Simulation-only control inputs of the vendor module are tied to the
// values the GHRD connections imply: ports always enabled (clken/clken2
// high), no freeze, no reset, no reset request. The generated module has
// fixed widths (14-bit word address, 64-bit data, 8 byte enables); if the
// saved Platform Designer system changes the RAM configuration, this
// wrapper and its cocotb bench must be revisited with it.
//
// The vendor module instantiates `altsyncram`, which resolves from
// Questa's precompiled altera_mf_ver library (-L altera_mf_ver). There is
// no in-tree Verilator model, so this suite is Questa-only.
//
// Mixed-port read-during-write for this configuration is OLD_DATA
// (defined by the IP). Same-edge writes to the same word from both ports
// remain an undefined collision: the bench never relies on their result.
module ghrd_onchip_ram_sim (
    input logic clk,

    // slave s1 (HPS path in the GHRD)
    input  logic        s1_chipselect,
    input  logic [13:0] s1_address,      // 64-bit word address
    input  logic        s1_write,
    input  logic [63:0] s1_writedata,
    input  logic [7:0]  s1_byteenable,
    output logic [63:0] s1_readdata,

    // slave s2 (shell path in the GHRD)
    input  logic        s2_chipselect,
    input  logic [13:0] s2_address,      // 64-bit word address
    input  logic        s2_write,
    input  logic [63:0] s2_writedata,
    input  logic [7:0]  s2_byteenable,
    output logic [63:0] s2_readdata
);

    soc_system_onchip_memory2_0 u_ram (
        .clk        (clk),
        .clken      (1'b1),
        .clken2     (1'b1),
        .freeze     (1'b0),
        .reset      (1'b0),
        .reset_req  (1'b0),

        // slave s1
        .chipselect (s1_chipselect),
        .address    (s1_address),
        .write      (s1_write),
        .writedata  (s1_writedata),
        .byteenable (s1_byteenable),
        .readdata   (s1_readdata),

        // slave s2
        .chipselect2 (s2_chipselect),
        .address2    (s2_address),
        .write2      (s2_write),
        .writedata2  (s2_writedata),
        .byteenable2 (s2_byteenable),
        .readdata2   (s2_readdata)
    );
endmodule
