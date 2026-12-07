#!/usr/bin/env bash
# Capture real Verilator and Icarus logs, verbatim, for the log-parser fixtures.
# Usage: capture.sh <source dir> <output dir>
set -u
src="$1"
out="$2"
mkdir -p "$out"  # existing captures are overwritten file by file
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "$src"/*.sv "$src"/*.svh "$work"/
cd "$work"

# Run a simulator binary without the shell's own "Aborted" job message.
# Lower-case a name without bash 4's ${var,,}, so macOS /bin/bash 3.2 can run this.
lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

runsim() {
  python3 -c 'import subprocess, sys; r = subprocess.run(sys.argv[1:]); print(f"[exit status {r.returncode}]")' "$@" 2>&1
}

verilator --version > "$out/versions.txt"
iverilog -V 2>&1 | head -1 >> "$out/versions.txt"

run_verilator() {
  local case="$1"
  local log="$out/verilator_$(lower "$case").log"
  rm -rf obj_dir dump.vcd
  {
    echo "\$ verilator --binary --assert --trace -Wall -Wno-fatal -D${case} --top-module tb fifo_chk.sv -o sim"
    verilator --binary --assert --trace -Wall -Wno-fatal -D"${case}" --top-module tb fifo_chk.sv -o sim 2>&1
    echo "[verilator exit status $?]"
    if [ -x obj_dir/sim ]; then
      echo "\$ ./obj_dir/sim"
      runsim ./obj_dir/sim
    fi
  } > "$log" 2>&1
  if [ -f dump.vcd ]; then cp dump.vcd "$out/verilator_$(lower "$case").vcd"; fi
  continue_run "verilator_$(lower "$case")"
}

# By default Verilator aborts on the first failed assertion, before the trace
# records the failing edge. Run the same binary again with an error limit, so
# the simulation continues to $finish and the trace covers the failure.
continue_run() {
  local name="$1"
  if [ -x obj_dir/sim ]; then
    rm -f dump.vcd
    {
      echo "\$ ./obj_dir/sim +verilator+error+limit+100"
      runsim ./obj_dir/sim +verilator+error+limit+100
    } > "$out/${name}_continue.log" 2>&1
    if [ -f dump.vcd ]; then cp dump.vcd "$out/${name}_continue.vcd"; fi
  fi
}

run_icarus() {
  local case="$1"
  local log="$out/icarus_$(lower "$case").log"
  rm -f sim dump.vcd
  {
    echo "\$ iverilog -g2012 -D${case} -o sim fifo_chk.sv"
    iverilog -g2012 -D"${case}" -o sim fifo_chk.sv 2>&1
    echo "[iverilog exit status $?]"
    if [ -f sim ]; then
      echo "\$ vvp -n sim"
      runsim vvp -n sim
    fi
  } > "$log" 2>&1
  if [ -f dump.vcd ]; then cp dump.vcd "$out/icarus_$(lower "$case").vcd"; fi
}

for c in CASE_SVA_LABEL CASE_SVA_PLAIN CASE_SVA_SIMPLE CASE_IMMEDIATE CASE_IMMEDIATE_PLAIN CASE_IMMEDIATE_ELSE \
         CASE_ERROR_TASK CASE_FATAL CASE_MACRO CASE_INCLUDE CASE_COMPILE_ERROR; do
  run_verilator "$c"
done
for c in CASE_SVA_LABEL CASE_SVA_SIMPLE CASE_IMMEDIATE CASE_IMMEDIATE_PLAIN CASE_IMMEDIATE_ELSE \
         CASE_ERROR_TASK CASE_FATAL CASE_COMPILE_ERROR; do
  run_icarus "$c"
done

# Two instances of one checker module.
rm -rf obj_dir dump.vcd
{
  echo "\$ verilator --binary --assert --trace -Wno-fatal --top-module pair_tb pair_chk.sv -o sim"
  verilator --binary --assert --trace -Wno-fatal --top-module pair_tb pair_chk.sv -o sim 2>&1
  echo "[verilator exit status $?]"
  if [ -x obj_dir/sim ]; then
    echo "\$ ./obj_dir/sim"
    runsim ./obj_dir/sim
  fi
} > "$out/verilator_pair.log" 2>&1
if [ -f dump.vcd ]; then cp dump.vcd "$out/verilator_pair.vcd"; fi
continue_run verilator_pair

# A process that retriggers itself forever (Verilator runtime convergence error).
rm -rf obj_dir
{
  echo "\$ verilator --binary -Wno-fatal --top-module converge_tb converge.sv -o sim"
  verilator --binary -Wno-fatal --top-module converge_tb converge.sv -o sim 2>&1
  echo "[verilator exit status $?]"
  if [ -x obj_dir/sim ]; then
    echo "\$ ./obj_dir/sim"
    runsim ./obj_dir/sim
  fi
} > "$out/verilator_didnotconverge.log" 2>&1
echo "captured into $out"
