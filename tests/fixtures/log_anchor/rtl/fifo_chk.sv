`timescale 1ns/1ps
`include "chk_macros.svh"
module fifo_chk #(parameter int DEPTH = 4) (
  input  logic       clk,
  input  logic       rst_n,
  input  logic       push,
  output logic       full,
  output logic [2:0] count
);
  always_ff @(posedge clk) begin
    if (!rst_n) count <= '0;
    else if (push && count != 3'(DEPTH)) count <= count + 3'd1;
  end
  // Bug: full is asserted one entry late.
  assign full = (count == 3'(DEPTH + 1));

`ifdef CASE_SVA_LABEL
  fifo_full_matches_count: assert property (@(posedge clk) disable iff (!rst_n)
      (count == 3'(DEPTH)) |-> full)
    else $error("full must be high");
`endif
`ifdef CASE_SVA_PLAIN
  assert property (@(posedge clk) disable iff (!rst_n) full || count != 3'(DEPTH));
`endif
`ifdef CASE_IMMEDIATE
  always_ff @(posedge clk) begin
    if (rst_n) begin
      a_full: assert (count != 3'(DEPTH) || full);
    end
  end
`endif
`ifdef CASE_ERROR_TASK
  always_ff @(posedge clk) begin
    if (rst_n && count == 3'(DEPTH) && !full) $error("full low at count=%0d", count);
  end
`endif
`ifdef CASE_FATAL
  always_ff @(posedge clk) begin
    if (rst_n && count == 3'(DEPTH) && !full) $fatal(1, "fatal: full low");
  end
`endif
`ifdef CASE_MACRO
  `CHK_IMPLIES(m_full, clk, !rst_n, count == 3'(DEPTH), full)
`endif
`ifdef CASE_INCLUDE
  `include "fifo_asserts.svh"
`endif
`ifdef CASE_IMMEDIATE_PLAIN
  always_ff @(posedge clk) begin
    if (rst_n) assert (count != 3'(DEPTH) || full);
  end
`endif
`ifdef CASE_IMMEDIATE_ELSE
  always_ff @(posedge clk) begin
    if (rst_n) assert (count != 3'(DEPTH) || full) else $error("imm: full low");
  end
`endif
`ifdef CASE_SVA_SIMPLE
  assert property (@(posedge clk) full || count != 3'(DEPTH) || !rst_n);
`endif
`ifdef CASE_COMPILE_ERROR
  logic dbg;
  assign dbg = undeclared_rhs;
`endif
endmodule

module tb;
  logic clk = 1'b0;
  logic rst_n = 1'b0;
  logic push = 1'b0;
  logic full;
  logic [2:0] count;
  fifo_chk dut (.clk(clk), .rst_n(rst_n), .push(push), .full(full), .count(count));
  always #5 clk = ~clk;
  initial begin
    $dumpfile("dump.vcd");
    $dumpvars(0, tb);
    // Inputs change on the falling edge, away from the sampling (rising) edge.
    repeat (2) @(negedge clk);
    rst_n = 1'b1;
    push = 1'b1;
    repeat (10) @(negedge clk);
    $display("done");
    $finish;
  end
endmodule
