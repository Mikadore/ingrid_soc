// Hand-written SystemVerilog twin of src/memory_unit.spade
// (ingrid_spade_memory, plus the flat ingrid_spade_memory_dut boundary).
//
// One captured request at a time; responses remain valid until consumed.
// Reset requires the Avalon slave to discard any earlier in-flight
// response. The request/response handshake uses the Spade `Rv` convention:
// the consumer drives `ready` (here: the *_ready request outputs and the
// *_rsp_ready response inputs), the producer drives payload+valid.
//
// Faithful translation of every Spade state, gate and corner case:
// data requests win arbitration over fetch requests, the captured command
// stays stable under waitrequest, reads may respond on the acceptance edge
// or later, unsupported/misaligned access widths fault locally without bus
// traffic, and responses are buffered until the consumer accepts them.
/* verilator lint_off UNUSEDSIGNAL */
module ingrid_sv_memory (
    input  logic        clk,
    input  logic        rst,
    // Fetch request (Rv): payload+valid in, ready out.
    input  logic        fetch_valid,
    input  logic [31:0] fetch_address,
    output logic        fetch_ready,
    // Data request (Rv): payload+valid in, ready out.
    input  logic        data_valid,
    input  logic [31:0] data_address,
    input  logic [63:0] data_write_data,
    input  logic [3:0]  data_op,
    output logic        data_ready,
    // Fetch response (Rv): payload+valid out, ready in.
    input  logic        fetch_rsp_ready,
    output logic        fetch_rsp_valid,
    output logic [31:0] fetch_instruction,
    output logic        fetch_fault,
    // Data response (Rv): payload+valid out, ready in.
    input  logic        data_rsp_ready,
    output logic        data_rsp_valid,
    output logic [63:0] data_result,
    output logic        data_fault,
    // Avalon-MM master.
    input  logic        waitrequest,
    input  logic [63:0] readdata,
    input  logic        readdatavalid,
    output logic [31:0] address,
    output logic        read,
    output logic        write,
    output logic [63:0] writedata,
    output logic [7:0]  byteenable
);
    import ingrid_sv_pkg::*;

    // MemoryState: declaration-order encoding (Idle=0 .. Respond=3).
    localparam logic [1:0] M_IDLE     = 2'd0;
    localparam logic [1:0] M_ISSUE    = 2'd1;
    localparam logic [1:0] M_WAITREAD = 2'd2;
    localparam logic [1:0] M_RESPOND  = 2'd3;

    logic [1:0] state;
    logic [1:0] next_state;
    logic       idle;
    logic       issuing;
    logic       waiting;
    logic       responding;

    // Captured pending request (Option<BusRequest>).
    logic        pending_valid;
    logic        pending_is_fetch;
    logic [31:0] pending_address;
    logic [63:0] pending_write_data;
    logic [3:0]  pending_op;
    logic        pending_valid_q;
    logic        pending_is_fetch_q;
    logic [31:0] pending_address_q;
    logic [63:0] pending_write_data_q;
    logic [3:0]  pending_op_q;

    logic        selected_valid;
    logic        selected_is_fetch;
    logic [31:0] selected_address;
    logic [63:0] selected_write_data;
    logic [3:0]  selected_op;
    logic        capture;  // `accepted` payload is Some

    logic [31:0] address_r;
    logic [3:0]  op;
    logic [63:0] write_data;
    logic        fetching;
    logic [3:0]  width;
    logic        valid_request;
    logic        store;
    logic [2:0]  offset;
    logic [5:0]  shift;
    logic [7:0]  mask;
    logic        issue_accepted;
    logic        read_arrived;
    logic        completion;
    logic        fault;
    logic [63:0] instr_shifted;
    logic [31:0] instr_word;
    logic [63:0] response_data;
    logic        response_taken;

    logic [31:0] saved_fetch_instr;
    logic        saved_fetch_fault;
    logic [63:0] saved_data;
    logic        saved_data_fault;

    // --- BusRequest selection: Data wins a simultaneous request -------------
    always_comb begin
        selected_valid = fetch_valid || data_valid;
        selected_is_fetch = !data_valid;
        if (data_valid) begin
            selected_address    = data_address;
            selected_write_data = data_write_data;
            selected_op         = data_op;
        end else begin
            selected_address    = fetch_address;
            selected_write_data = 64'b0;
            selected_op         = MOP_NONE;
        end
    end

    // Consumer ready lines of the two request channels: data wins priority,
    // so the fetch channel's ready also requires no simultaneous data request.
    assign fetch_ready = idle && !rst && !data_valid;
    assign data_ready  = idle && !rst;

    // `accepted = selected.with_readiness(idle && !rst)`: a transfer captures
    // the request locally; Avalon accepts it later.
    assign capture = idle && !rst && selected_valid;

    always_ff @(posedge clk) begin
        if (rst) begin
            pending_valid_q      <= 1'b0;
            pending_is_fetch_q   <= 1'b0;
            pending_address_q    <= 32'b0;
            pending_write_data_q <= 64'b0;
            pending_op_q         <= MOP_NONE;
        end else begin
            pending_valid_q      <= capture ? 1'b1 : pending_valid_q;
            pending_is_fetch_q   <= capture ? selected_is_fetch : pending_is_fetch_q;
            pending_address_q    <= capture ? selected_address : pending_address_q;
            pending_write_data_q <= capture ? selected_write_data : pending_write_data_q;
            pending_op_q         <= capture ? selected_op : pending_op_q;
        end
    end

    assign pending_valid      = pending_valid_q;
    assign pending_is_fetch   = pending_is_fetch_q;
    assign pending_address    = pending_address_q;
    assign pending_write_data = pending_write_data_q;
    assign pending_op         = pending_op_q;

    // (address, op, write_data, fetching) from the pending request; the None
    // arm yields zeros like the Spade match.
    always_comb begin
        if (pending_valid && pending_is_fetch) begin
            address_r  = pending_address;
            op         = MOP_LWU;
            write_data = 64'b0;
            fetching   = 1'b1;
        end else if (pending_valid) begin
            address_r  = pending_address;
            op         = pending_op;
            write_data = pending_write_data;
            fetching   = 1'b0;
        end else begin
            address_r  = 32'b0;
            op         = MOP_NONE;
            write_data = 64'b0;
            fetching   = 1'b0;
        end
    end

    // Instructions are 4 bytes even though the Avalon word is 8 bytes;
    // unsupported data widths report size 0 and fault locally.
    always_comb begin
        case (op)
            MOP_LB, MOP_LBU, MOP_SB: width = 4'd1;
            MOP_LH, MOP_LHU, MOP_SH: width = 4'd2;
            MOP_LW, MOP_LWU, MOP_SW: width = 4'd4;
            MOP_LD, MOP_SD:          width = 4'd8;
            default:                 width = 4'd0;
        endcase
        if (fetching) begin
            width = 4'd4;
        end
    end

    // A naturally aligned access has all address bits below its size cleared.
    // Unsupported widths are never issued as bus commands.
    always_comb begin
        case (width)
            4'd1:    valid_request = 1'b1;
            4'd2:    valid_request = (address_r[0] == 1'b0);
            4'd4:    valid_request = (address_r[1:0] == 2'b00);
            4'd8:    valid_request = (address_r[2:0] == 3'b000);
            default: valid_request = 1'b0;
        endcase
    end

    always_comb begin
        case (op)
            MOP_SB, MOP_SH, MOP_SW, MOP_SD: store = 1'b1;
            default:                        store = 1'b0;
        endcase
    end
    wire store_cmd = !fetching && store;

    // The low three address bits choose a byte lane within the 64-bit word.
    assign offset = address_r[2:0];
    // Multiplying the byte offset by eight gives the bit shift for data.
    assign shift = {offset, 3'b000};

    always_comb begin
        case (width)
            4'd1:    mask = 8'h01;
            4'd2:    mask = 8'h03;
            4'd4:    mask = 8'h0F;
            4'd8:    mask = 8'hFF;
            default: mask = 8'h00;
        endcase
    end

    // Clear address bits [2:0] to address the containing 8-byte Avalon word.
    assign address = address_r & 32'hFFFF_FFF8;
    // The captured request holds these signals stable while waitrequest is
    // high (and during reset).
    assign read       = issuing && valid_request && !store_cmd && !rst;
    assign write      = issuing && valid_request && store_cmd && !rst;
    assign byteenable = mask << offset;
    // Place the least-significant bytes of store data in the selected lanes.
    assign writedata  = write_data << shift;

    // With waitrequestAllowance=0, the command transfers on this clock edge.
    assign issue_accepted = issuing && valid_request && !waitrequest && !rst;
    // A read may return on the acceptance edge or after one or more cycles.
    assign read_arrived = (waiting || (issue_accepted && !store_cmd)) && readdatavalid && !rst;
    // Fault locally, acknowledge an accepted store, or deliver a read result.
    assign completion = (issuing && !valid_request && !rst) || (issue_accepted && store_cmd) || read_arrived;
    assign fault = !valid_request;

    // A valid instruction offset is 0 or 4, selecting the low or high half.
    assign instr_shifted = readdata >> shift;
    assign instr_word = instr_shifted[31:0];

    // load_result is only consumed for data reads.
    always_comb begin
        if (read_arrived && !fetching) begin
            response_data = sv_load_result(readdata, offset, op);
        end else begin
            response_data = 64'b0;
        end
    end

    assign response_taken = responding && (fetching ? fetch_rsp_ready : data_rsp_ready);

    // --- buffered responses -------------------------------------------------
    always_ff @(posedge clk) begin
        if (rst) begin
            saved_fetch_instr <= 32'b0;
            saved_fetch_fault <= 1'b0;
            saved_data        <= 64'b0;
            saved_data_fault  <= 1'b0;
        end else begin
            saved_fetch_instr <= completion
                ? (read_arrived ? instr_word : 32'b0)
                : saved_fetch_instr;
            saved_fetch_fault <= completion ? fault : saved_fetch_fault;
            saved_data        <= completion ? response_data : saved_data;
            saved_data_fault  <= completion ? fault : saved_data_fault;
        end
    end

    // --- state machine ------------------------------------------------------
    always_comb begin
        case (state)
            M_IDLE:     next_state = capture        ? M_ISSUE    : M_IDLE;
            M_ISSUE:    next_state = completion     ? M_RESPOND
                                   : issue_accepted ? M_WAITREAD : M_ISSUE;
            M_WAITREAD: next_state = completion     ? M_RESPOND  : M_WAITREAD;
            M_RESPOND:  next_state = response_taken ? M_IDLE     : M_RESPOND;
            default:    next_state = M_IDLE;
        endcase
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            state <= M_IDLE;
        end else begin
            state <= next_state;
        end
    end

    assign idle       = (state == M_IDLE);
    assign issuing    = (state == M_ISSUE);
    assign waiting    = (state == M_WAITREAD);
    assign responding = (state == M_RESPOND);

    // Avalon has no response-ready signal, so results are buffered for
    // stalled consumers; valid is reported independently of ready.
    assign fetch_rsp_valid   = responding && fetching;
    assign data_rsp_valid    = responding && !fetching;
    assign fetch_instruction = saved_fetch_instr;
    assign fetch_fault       = saved_fetch_fault;
    assign data_result       = saved_data;
    assign data_fault        = saved_data_fault;

    // src/memory_unit.spade: load_result(word, offset, op).
    function automatic logic [63:0] sv_load_result(
        input logic [63:0] word,
        input logic [2:0]  lane,
        input logic [3:0]  mop
    );
        logic [5:0]  lane_shift;
        logic [63:0] value;
        lane_shift = {lane, 3'b000};
        value = word >> lane_shift;
        case (mop)
            MOP_LB:  return {{56{value[7]}},  value[7:0]};
            MOP_LBU: return {56'b0, value[7:0]};
            MOP_LH:  return {{48{value[15]}}, value[15:0]};
            MOP_LHU: return {48'b0, value[15:0]};
            MOP_LW:  return {{32{value[31]}}, value[31:0]};
            MOP_LWU: return {32'b0, value[31:0]};
            MOP_LD:  return value;
            default: return 64'b0;
        endcase
    endfunction

/* verilator lint_on UNUSEDSIGNAL */
endmodule
