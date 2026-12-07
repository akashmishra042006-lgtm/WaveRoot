// Assertions kept in a separate include file.
inc_full: assert property (@(posedge clk) disable iff (!rst_n)
    (count == 3'(DEPTH)) |-> full);
