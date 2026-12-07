`timescale 1ns/1ps
module tb;
  logic clk = 0, rst_n = 0;
  logic [3:0] q;
  counter dut (.clk, .rst_n, .q);
endmodule
