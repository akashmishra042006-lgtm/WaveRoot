`timescale 1ns/1ps
module converge_tb;
  logic x = 1'b0;
  logic en = 1'b0;
  // Retriggers itself forever once enabled: the time step never settles.
  always @(x or en) if (en) x <= ~x;
  initial begin
    #12 en = 1'b1;
    #20 $finish;
  end
endmodule
