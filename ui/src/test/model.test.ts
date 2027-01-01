import { describe, expect, it } from "vitest";
import mockFifo from "../../../tests/fixtures/mock_fifo_failure.json";
import { loadDocument, parseTime, ValidationError } from "../model/validate";
import { formatTime, formatValue, toHex } from "../model/values";
import { segments, timeToX, valueAt, xToTime } from "../model/waveform";
import { initialSelection, reduce } from "../state/selection";

describe("values", () => {
  it("never turns unknown bits into numbers", () => {
    expect(toHex("xxxxxxxx")).toBe("xx");
    expect(toHex("0101xxxx")).toBe("5x");
    expect(toHex("01x1")).toBe("X");
    expect(toHex("zzzz0001")).toBe("z1");
    expect(formatValue({ width: 4, bits: "01x1" }, "udec")).toBeNull();
    expect(formatValue({ width: 4, bits: "01x1" }, "sdec")).toBeNull();
  });

  it("formats signed values as a display transform", () => {
    expect(formatValue({ width: 16, bits: "1000000000000000" }, "sdec")).toBe("-32768");
    expect(formatValue({ width: 16, bits: "0100010010000000" }, "sdec")).toBe("17536");
  });

  it("keeps wide vectors exact", () => {
    const bits = "1".repeat(100);
    expect(formatValue({ width: 100, bits }, "udec")).toBe(((1n << 100n) - 1n).toString());
  });
});

describe("timestamps", () => {
  it("accepts canonical decimals exactly, including above 2^53", () => {
    expect(parseTime("9007199254740993", "t")).toBe(9007199254740993n);
    expect(parseTime(55000, "t")).toBe(55000n);
  });

  it("formats exact picoseconds with thousands separators, never through a float", () => {
    expect(formatTime(0n)).toBe("0 ps");
    expect(formatTime(999n)).toBe("999 ps");
    expect(formatTime(1000n)).toBe("1,000 ps");
    expect(formatTime(55000n)).toBe("55,000 ps");
    expect(formatTime(85350000n)).toBe("85,350,000 ps");
    expect(formatTime(9007199254740993n)).toBe("9,007,199,254,740,993 ps"); // above 2^53, exact
  });

  it.each([["007"], ["-1"], ["1e3"], ["1.0"], [1.5], [2 ** 60], [true], ["9".repeat(40)]])("rejects %s", (v) => {
    expect(() => parseTime(v, "t")).toThrow(ValidationError);
  });
});

describe("validation", () => {
  it("rejects unknown fields", () => {
    const bad = structuredClone(mockFifo) as Record<string, unknown>;
    (bad.report as Record<string, unknown>).confidence = 0.9;
    expect(() => loadDocument(bad)).toThrow(/unknown field "confidence"/);
  });

  it("rejects suspect ranks that are not 1..N", () => {
    const bad = structuredClone(mockFifo);
    bad.report.suspects[1]!.rank = 3;
    expect(() => loadDocument(bad)).toThrow(/ranks must be exactly 1..N/);
  });

  it("reads a repair search, and rejects a candidate that is not a suspect", () => {
    const good = structuredClone(mockFifo) as unknown as { report: Record<string, unknown> & typeof mockFifo.report };
    const location = good.report.suspects.find((s) => s.location !== null)!.location!;
    const candidate = { location, signal_path: "tb.dut.wptr", one_execution: true, active_cycles: 1, observed_cycles: 5 };
    good.report.repairs = { complete: true, open_loop: false, candidates: [candidate] };
    expect(() => loadDocument(good)).toThrow(/forbids repairs/);
    good.report.schema_version = 2;
    expect(loadDocument(good).report?.repairs?.candidates[0]).toMatchObject({ one_execution: true, every_execution: [], slice_rank: null });
    expect(loadDocument(structuredClone(mockFifo)).report?.repairs).toBeNull();
    good.report.repairs = { complete: true, open_loop: false, candidates: [{ ...candidate, location: { ...location, line: 1, end_line: 1 } }] };
    expect(() => loadDocument(good)).toThrow(/must also be a suspect/);
  });

  it("checks the repair version, change names and open-loop evidence", () => {
    const report = structuredClone(mockFifo.report);
    const location = report.suspects.find((s) => s.location !== null)!.location!;
    const check = (open_loop: boolean, every_execution: string[]) => loadDocument({
      ...mockFifo, report: { ...report, schema_version: 2, repairs: { complete: true, open_loop, candidates: [
        { location, signal_path: "tb.dut.wptr", one_execution: false, active_cycles: 1, observed_cycles: 5, every_execution },
      ] } },
    });
    expect(() => loadDocument({ ...mockFifo, report: { ...report, schema_version: 2 } })).toThrow(/requires repairs/);
    expect(() => check(false, ["bit 0"])).toThrow(/requires open_loop/);
    expect(() => check(true, ["bit 01"])).toThrow(/invalid repair change/);
    expect(() => check(true, ["condition", "condition"])).toThrow(/duplicate repair change/);
    expect(check(true, ["bit 0", "bit 10"]).report?.repairs?.open_loop).toBe(true);
  });

  it("rejects a repair search whose lines or slice ranks do not match the suspects", () => {
    const report = (change: (candidates: Record<string, unknown>[], suspects: typeof mockFifo.report.suspects) => void) => {
      const doc = structuredClone(mockFifo) as unknown as { report: Record<string, unknown> & typeof mockFifo.report };
      const located = doc.report.suspects.filter((s) => s.location !== null);
      const candidates = located.slice(0, 2).map((s) => (
        { location: s.location, signal_path: "tb.dut.wptr", one_execution: true, active_cycles: 1, observed_cycles: 5, slice_rank: s.rank as number | null }));
      change(candidates, doc.report.suspects);
      doc.report.schema_version = 2;
      doc.report.repairs = { complete: true, open_loop: false, candidates };
      return doc;
    };
    expect(loadDocument(report(() => {})).report?.repairs?.candidates).toHaveLength(2);
    expect(() => loadDocument(report((c) => { c[1]!.location = c[0]!.location; }))).toThrow(/duplicate repair candidate/);
    expect(() => loadDocument(report((c, s) => { s[1]!.location = s[0]!.location; c.pop(); }))).toThrow(/must be one suspect/);
    expect(() => loadDocument(report((c) => { c[1]!.slice_rank = c[0]!.slice_rank; }))).toThrow(/distinct ranks/);
    // One candidate was added by the search, so the slice listed one suspect fewer.
    expect(() => loadDocument(report((c, s) => { c[0]!.slice_rank = null; c[1]!.slice_rank = s.length; }))).toThrow(/distinct ranks/);
  });

  it("rejects an anchor node whose value differs from the failure's actual", () => {
    const bad = structuredClone(mockFifo);
    bad.report.nodes[0]!.value = { width: 1, bits: "1" };
    expect(() => loadDocument(bad)).toThrow(/anchor node value differs/);
  });

  it("rejects a sequential edge that is not before -> settled at one edge", () => {
    const bad = structuredClone(mockFifo);
    const e03 = bad.report.edges.find((e) => e.id === "e03")!;
    e03.source = "wptr.c2.settled";
    expect(() => loadDocument(bad)).toThrow(/sequential edge runs from before to settled/);
  });

  it("rejects a combinational edge across observations that is not a carry", () => {
    const bad = structuredClone(mockFifo);
    const e01 = bad.report.edges.find((e) => e.id === "e01")!;
    e01.source = "wptr.c2.settled";
    expect(() => loadDocument(bad)).toThrow(/combinational edge stays in one observation/);
  });

  it("rejects an additional mismatch at a different observation", () => {
    const bad = structuredClone(mockFifo);
    const other = bad.comparison.additional_mismatches[0]!;
    other.observation = { ...other.observation, cycle: 4, time_ps: "65000" };
    expect(() => loadDocument(bad)).toThrow(/share the failing observation/);
  });

  it("rejects an anchor node that does not match the failure", () => {
    const bad = structuredClone(mockFifo);
    bad.report.anchor_node_id = "wptr.c3.settled";
    expect(() => loadDocument(bad)).toThrow(/anchor node does not match/);
  });
});

describe("waveform math", () => {
  const doc = loadDocument(mockFifo);
  const wave = doc.report!.waveform!;
  const full = wave.signals.find((s) => s.signal_path === "tb.dut.full")!;

  it("reads settled values with exact edge semantics", () => {
    const at = (t: bigint) => {
      const v = valueAt(wave, full, t);
      return v.kind === "value" ? v.value.bits : v.kind;
    };
    expect(at(wave.start_ps)).toBe(full.initial?.bits);
    expect(at(wave.end_ps)).toBe("outside");
  });

  it("maps pixels to times without float drift on large absolute times", () => {
    const big = 1n << 60n;
    const win = { start: big, end: big + 1000n };
    expect(xToTime(0, win, 1000)).toBe(big);
    expect(xToTime(500, win, 1000)).toBe(big + 500n);
    expect(timeToX(big + 250n, win, 1000)).toBe(250);
  });

  it("covers the whole window with segments", () => {
    const win = { start: wave.start_ps, end: wave.end_ps };
    const segs = segments(wave, full, win, 1n);
    expect(segs[0]?.start).toBe(win.start);
    expect(segs.at(-1)?.end).toBe(win.end);
  });
});

describe("selection rules", () => {
  const doc = loadDocument(mockFifo);

  it("starts focused on the failure and its anchor node", () => {
    const sel = initialSelection(doc);
    expect(sel.selectedNodeId).toBe("full.c3.settled");
    expect(sel.cursorTime).toBe(55000n);
  });

  it("rule 3: a cursor time with no exact node clears node and suspect but keeps the signal", () => {
    let sel = reduce(doc, initialSelection(doc), { type: "selectSuspect", id: "s1" });
    sel = reduce(doc, sel, { type: "setCursor", time: 55001n });
    expect(sel.selectedNodeId).toBeNull();
    expect(sel.selectedSuspectId).toBeNull();
    expect(sel.selectedSignalId).toBe("tb.dut.wptr");
  });

  it("rule 3: an exact node at the cursor is selected with its suspect", () => {
    let sel = reduce(doc, initialSelection(doc), { type: "selectNode", id: "push.c3.before" });
    sel = reduce(doc, sel, { type: "setCursor", time: 55000n, signal: "tb.dut.wptr" });
    // Phase "before" is kept from the previous selection: wptr.c3.before, not settled.
    expect(sel.selectedNodeId).toBe("wptr.c3.before");
    expect(sel.selectedSuspectId).toBeNull();
  });

  it("rule 4: jump-to-failure never picks a nearby node when the anchor is absent", () => {
    const noAnchor = { ...doc, report: { ...doc.report!, anchor_node_id: null } };
    const sel = reduce(noAnchor, initialSelection(noAnchor), { type: "jumpToFailure" });
    expect(sel.selectedNodeId).toBeNull();
    expect(sel.cursorTime).toBe(55000n);
    expect(sel.selectedSignalId).toBe("tb.dut.full");
  });
});

describe("ten-cycle viewport from observed clock edges", () => {
  it("uses exact recorded edges with irregular periods above 2^53", async () => {
    const { tenCycleWindow } = await import("../model/waveform");
    const base = 1n << 60n;
    const rising = Array.from({length:15},(_,i)=>base+BigInt(i*i+10*i+10));
    const wave = {start_ps:base,end_ps:base+1000n,unavailable:[],signals:[{signal_path:"tb.clk",width:1,initial:{width:1,bits:"0"},samples:rising.flatMap(t=>[{time_ps:t,value:{width:1,bits:"1"}},{time_ps:t+1n,value:{width:1,bits:"0"}}])}]};
    expect(tenCycleWindow(wave,"tb.clk",rising[7]!)).toEqual({start:rising[2],end:rising[12]});
    expect(tenCycleWindow(wave,"tb.clk",rising[14]!)).toEqual({start:base,end:base+1000n});
    expect(tenCycleWindow({...wave,unavailable:[{start_ps:rising[5]!+2n,end_ps:rising[6]!-1n}]},"tb.clk",rising[7]!)).toEqual({start:base,end:base+1000n});
    expect(tenCycleWindow(wave,"missing",rising[7]!)).toEqual({start:base,end:base+1000n});
  });
});

it("leaves a visible gap rather than holding a known value across dumpoff", async () => {
  const { segments } = await import("../model/waveform");
  const signal = {signal_path:"tb.a",width:1,initial:{width:1,bits:"1"},samples:[{time_ps:8n,value:{width:1,bits:"1"}}]};
  const wave = {start_ps:0n,end_ps:10n,signals:[signal],unavailable:[{start_ps:3n,end_ps:8n}]};
  expect(segments(wave,signal,{start:0n,end:10n},0n).map(s=>[s.start,s.end,s.value?.bits??null])).toEqual([[0n,3n,"1"],[3n,8n,null],[8n,10n,"1"]]);
});
describe("run record adapter kinds", () => {
  it("rejects an unknown comparison kind instead of showing it unlabeled", async () => {
    const { loadDocument } = await import("../model/validate");
    const { SAMPLES } = await import("../samples");
    const real = structuredClone(SAMPLES.find((x) => x.id === "real-fifo-fail")!.document) as Record<string, any>;
    expect(() => loadDocument(real)).not.toThrow();
    real.comparison_adapter.kind = "made_up";
    expect(() => loadDocument(real)).toThrow(/comparison_adapter.kind/);
  });
});
