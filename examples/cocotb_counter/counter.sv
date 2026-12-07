module counter (input logic clk, input logic rst_n, output logic [3:0] q);
  always_ff @(posedge clk) begin
    if (!rst_n) q <= '0;
    else q <= q + 4'd2;  // bug: should count by one
  end
endmodule
