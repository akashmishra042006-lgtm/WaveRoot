// Documents bundled with the viewer. Every entry is labeled with what it is;
// opening one never launches a simulation.

import mockFifo from "../../tests/fixtures/mock_fifo_failure.json";
import mockFifoSource from "../../tests/fixtures/mock_fifo_wrap.sv?raw";
import realFifoFail from "../fixtures/real_fifo_fail.json";
import realFifoPass from "../fixtures/real_fifo_pass.json";
import realFifoSelfCheck from "../fixtures/real_fifo_fail_selfcheck.json";
import realAluX from "../fixtures/real_alu_x.json";
import realAluXUnlocalized from "../fixtures/real_alu_x_unlocalized.json";
import fifoMutantRtl from "../../benchmarks/case_01_fifo_wrap/rtl/mutant/fifo.sv?raw";
import aluMutantRtl from "../../benchmarks/case_04_alu_xprop/rtl/mutant/alu.sv?raw";
import realTimeout from "../fixtures/real_fifo_timeout.json";
import inconclusive from "../fixtures/inconclusive.json";
import sourceUnavailable from "../fixtures/source_unavailable.json";
import largeTime from "../fixtures/large_time.json";
import assertions from "../fixtures/assertions.json";
import mockClusters from "../../tests/fixtures/cluster/mock_cluster_report.json";

export interface Sample {
  id: string;
  label: string;
  group: "sample" | "real" | "state";
  document: unknown;
}

export const SAMPLES: readonly Sample[] = [
  { id: "mock-fifo", label: "Mock FIFO failure (synthetic)", group: "sample", document: mockFifo },
  { id: "mock-clusters", label: "Mock regression clusters, 12 failing runs (synthetic)", group: "sample", document: mockClusters },
  { id: "real-fifo-fail", label: "FIFO mutant, real Verilator run: the wrap bit is not toggled", group: "real", document: realFifoFail },
  { id: "real-fifo-selfcheck", label: "FIFO mutant, benchmark self-check (real run): same bug, checked by the testbench", group: "real", document: realFifoSelfCheck },
  { id: "real-fifo-pass", label: "FIFO correct, real Verilator run: no bug, passes", group: "real", document: realFifoPass },
  { id: "real-alu-x", label: "ALU unknown value, real Icarus run: a register is never reset", group: "real", document: realAluX },
  { id: "real-alu-x-unlocalized", label: "ALU unknown value, real run without causal analysis: same bug, not localized", group: "real", document: realAluXUnlocalized },
  { id: "real-timeout", label: "FIFO run that timed out (real infrastructure error)", group: "real", document: realTimeout },
  { id: "state-inconclusive", label: "Inconclusive (synthetic)", group: "state", document: inconclusive },
  { id: "state-source", label: "Source unavailable (synthetic)", group: "state", document: sourceUnavailable },
  { id: "state-large", label: "Timestamps above 2^53 (synthetic)", group: "state", document: largeTime },
  { id: "state-assertions", label: "Candidate assertions (synthetic)", group: "state", document: assertions },
];

export const GROUP_LABELS: Record<Sample["group"], string> = {
  sample: "Sample data",
  real: "Bundled real run records",
  state: "Interface state samples",
};

/** Source text shipped with the viewer for the bundled samples. Its hash is
 * computed at load time and must match the report; it is not trusted by name. */
export const BUNDLED_SOURCES: readonly { name: string; text: string }[] = [
  { name: "tests/fixtures/mock_fifo_wrap.sv", text: mockFifoSource },
  // RTL behind the bundled real records, so their suspects open on verified source.
  { name: "benchmarks/case_01_fifo_wrap/rtl/mutant/fifo.sv", text: fifoMutantRtl },
  { name: "benchmarks/case_04_alu_xprop/rtl/mutant/alu.sv", text: aluMutantRtl },
];
