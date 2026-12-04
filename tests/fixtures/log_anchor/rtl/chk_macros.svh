`ifndef CHK_MACROS_SVH
`define CHK_MACROS_SVH
`define CHK_IMPLIES(name, clk, rst, a, c) \
  name: assert property (@(posedge clk) disable iff (rst) (a) |-> (c)) \
    else $error(`"name failed`");
`endif
