"""Second-design scouting (Phase 4 item 1): check candidates against spec §1.1
with static checks and Track B's own front end (build_design_graph).

Run from the WaveRoot repo root:  uv run python benchmarks/second_design/scout.py REPOS_DIR [name ...]
(see docs/second_design_scouting.md).
The candidate repositories are data only: they are parsed, never executed.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from src.causal.ast_graph import DesignError, build_design_graph  # noqa: E402

CANDIDATES: dict[str, tuple[str, list[str], str]] = {
    # name: (repo dir, files relative to it, top)
    "fpu_adder": ("fpu", ["adder/adder.v"], "adder"),
    "fpu_multiplier": ("fpu", ["multiplier/multiplier.v"], "multiplier"),
    "fpu_divider": ("fpu", ["divider/divider.v"], "divider"),
    "fpu_double_multiplier": ("fpu", ["double_multiplier/double_multiplier.v"], "double_multiplier"),
    "fpu_double_divider": ("fpu", ["double_divider/double_divider.v"], "double_divider"),
    "uart": ("verilog-uart", ["rtl/uart.v", "rtl/uart_rx.v", "rtl/uart_tx.v"], "uart"),
    "i2c_master": ("verilog-i2c", ["rtl/i2c_master.v"], "i2c_master"),
    "sha256_core": ("sha256", ["src/rtl/sha256_core.v", "src/rtl/sha256_k_constants.v", "src/rtl/sha256_w_mem.v"],
                    "sha256_core"),
    "aes_core": ("aes", ["src/rtl/aes_core.v", "src/rtl/aes_encipher_block.v", "src/rtl/aes_decipher_block.v",
                         "src/rtl/aes_key_mem.v", "src/rtl/aes_sbox.v", "src/rtl/aes_inv_sbox.v"], "aes_core"),
    "jpeg_core": ("core_jpeg", ["src_v/*.v"], "jpeg_core"),
}

COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


def static(text: str) -> dict[str, object]:
    code = COMMENTS.sub("", text)
    events = re.findall(r"always\s*@\s*\(([^)]*)\)", code)
    clocked = [e for e in events if "posedge" in e or "negedge" in e]
    clocks: Counter[str] = Counter()
    asynch = 0
    for e in clocked:
        terms = [t.strip() for t in re.split(r"\bor\b|,", e) if t.strip()]
        edges = [t for t in terms if t.startswith(("posedge", "negedge"))]
        if edges:
            clocks[edges[0]] += 1
        if len(edges) > 1:
            asynch += 1
    return {
        "lines": text.count("\n"),
        "clocked_blocks": len(clocked),
        "clock_edges": dict(clocks),
        "async_reset_blocks": asynch,
        "generate": len(re.findall(r"\b(generate|genvar)\b", code)),
        "for_loops": len(re.findall(r"\bfor\s*\(", code)),
        "functions": len(re.findall(r"\bfunction\b", code)),
        "initial": len(re.findall(r"\binitial\b", code)),
        "memories": len(re.findall(r"\breg\b[^;]*\]\s*\w+\s*\[", code)),
        "negedge_clock": sum(1 for e in clocked if e.strip().startswith("negedge")),
        "latch_like_always_star": len(re.findall(r"always\s*@\s*\(\s*\*\s*\)", code)),
    }


def analyse(repos: Path, name: str) -> dict[str, object]:
    repo, patterns, top = CANDIDATES[name]
    base = repos / repo
    files = sorted({p for pat in patterns for p in base.glob(pat)})
    text = "".join(p.read_text(errors="replace") for p in files)
    out: dict[str, object] = {"name": name, "top": top, "files": [str(p.relative_to(base)) for p in files],
                              **static(text)}
    try:
        graph = build_design_graph(files, root=base, top=top)
    except DesignError as error:
        out["graph"] = {"error": str(error)[:600]}
        return out
    drivers = [d for ds in graph.drivers.values() for d in ds]
    unsupported = Counter(d.unsupported for d in drivers if d.unsupported)
    clocks = Counter(d.clock.signal for d in drivers if d.clock is not None)
    out["graph"] = {
        "signals": len(graph.signals),
        "drivers": len(drivers),
        "unsupported_drivers": sum(unsupported.values()),
        "unsupported_reasons": dict(unsupported.most_common(8)),
        "clock_signals": dict(clocks),
        "diagnostics": len(graph.diagnostics),
        "diagnostic_samples": [str(d)[:160] for d in graph.diagnostics[:5]],
    }
    return out


def main() -> None:
    repos = Path(sys.argv[1])
    names = []
    for arg in sys.argv[2:] or list(CANDIDATES):
        if ":" in arg:  # ad hoc: name=repo:file1,file2:top
            name, spec = arg.split("=", 1)
            repo, files, top = spec.split(":")
            CANDIDATES[name] = (repo, files.split(","), top)
            arg = name
        names.append(arg)
    for name in names:
        print(json.dumps(analyse(repos, name)))


if __name__ == "__main__":
    main()
