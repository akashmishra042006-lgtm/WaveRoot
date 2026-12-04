`timescale 1ns/1ps
// Two instances of one checker: the source line alone cannot tell them apart.
module pulse_chk (
  input logic clk,
  input logic rst_n,
  input logic req,
  input logic ack
);
  req_gets_ack: assert property (@(posedge clk) disable iff (!rst_n) req |-> ack);
endmodule

module pair_tb;
  logic clk = 1'b0;
  logic rst_n = 1'b0;
  logic req0 = 1'b0;
  logic ack0 = 1'b0;
  logic req1 = 1'b0;
  logic ack1 = 1'b0;
  pulse_chk u0 (.clk(clk), .rst_n(rst_n), .req(req0), .ack(ack0));
  pulse_chk u1 (.clk(clk), .rst_n(rst_n), .req(req1), .ack(ack1));
  always #5 clk = ~clk;
  initial begin
    $dumpfile("dump.vcd");
    $dumpvars(0, pair_tb);
    repeat (2) @(negedge clk);
    rst_n = 1'b1;
    @(negedge clk);
    req0 = 1'b1;
    ack0 = 1'b1;
    @(negedge clk);
    req0 = 1'b0;
    ack0 = 1'b0;
    req1 = 1'b1;  // u1 requests without an acknowledge
    @(negedge clk);
    req1 = 1'b0;
    repeat (3) @(negedge clk);
    $finish;
  end
endmodule
