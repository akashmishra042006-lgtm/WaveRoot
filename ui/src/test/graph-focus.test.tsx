import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { causalFocus, MIN_ZOOM } from "../components/Graph";
import type { CausalEdge } from "../model/types";
import mockFifo from "../../../tests/fixtures/mock_fifo_failure.json";

const edges = mockFifo.report.edges as unknown as CausalEdge[];
const ANCHOR = "full.c3.settled";
const TOP = "wptr.c3.settled";

describe("causal-path focus", () => {
  it("starts from suspect #1 when the failure itself is selected", () => {
    const focus = causalFocus(edges, ANCHOR, ANCHOR, TOP).nodes;
    // suspect #1, the failure, and suspect #1's retained inputs (the pruned arm is not context)
    expect([...focus].sort()).toEqual(["full.c3.settled", "push.c3.before", "wptr.c3.before", "wptr.c3.settled"]);
  });

  it("follows the retained path from a selected node to the failure", () => {
    const focus = causalFocus(edges, "wptr.c2.settled", ANCHOR, TOP).nodes;
    expect([...focus].sort()).toEqual(["full.c3.settled", "wptr.c2.settled", "wptr.c3.before", "wptr.c3.settled"]);
  });

  it("never uses a pruned edge as context or as a path", () => {
    const pruned = (id: string, source: string, target: string) =>
      ({ ...edges[0]!, id, source, target, branch: "pruned" }) as CausalEdge;
    const extra = [
      pruned("p-input", "pop.c3.before", TOP),                       // a pruned input of suspect #1
      pruned("p-detour", "in_valid.c3.before", "rptr.c3.settled"),   // a pruned way to a node that reaches the failure
    ];
    expect([...causalFocus([...edges, ...extra], ANCHOR, ANCHOR, TOP).nodes]).not.toContain("pop.c3.before");
    const focus = causalFocus([...edges, ...extra], "in_valid.c3.before", ANCHOR, TOP).nodes;
    expect([...focus].sort()).toEqual(["full.c3.settled", "in_valid.c3.before", "push.c3.before", "wptr.c3.settled"]);
  });

  it("caps a long path near the selected node and counts what is left out", () => {
    // A chain n0 <- n1 <- ... <- n99 (n0 is the failure); start at n99.
    const chain = Array.from({ length: 99 }, (_, i) =>
      ({ ...edges[0]!, id: `c${i}`, source: `n${i + 1}`, target: `n${i}`, branch: "retained" }) as CausalEdge);
    const { nodes, omitted } = causalFocus(chain, "n99", "n0", null, 10);
    expect(nodes.has("n99") && nodes.has("n90") && nodes.has("n0")).toBe(true);
    expect(nodes.has("n89")).toBe(false);
    expect(nodes.size).toBe(11);   // 10 path nodes nearest n99, plus the failure
    expect(omitted).toBe(89);      // n1..n89
    expect(causalFocus(chain, "n99", "n0", null).omitted).toBe(0);
  });

  it("keeps node labels at 11 px or more", () => {
    expect(12 * MIN_ZOOM).toBeGreaterThanOrEqual(11);
  });
});

describe("graph views", () => {
  it("draws the causal path by default and everything on request", async () => {
    const user = userEvent.setup();
    render(<App />);
    const select = screen.getByTestId("sample-select");
    await user.selectOptions(select, within(select).getByRole("option", { name: /FIFO mutant, real Verilator run/ }));
    const note = await screen.findByTestId("graph-path-note");
    expect(note).toHaveTextContent(/Showing \d+ of 51 nodes/);
    expect(screen.getByTestId("graph-view-path")).toHaveAttribute("aria-pressed", "true");
    await user.click(screen.getByTestId("graph-view-full"));
    expect(screen.getByTestId("graph-view-full")).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByTestId("graph-path-note")).not.toBeInTheDocument();
    // The keyboard node list always lists every node.
    expect(screen.getAllByTestId(/^node-/).length).toBeGreaterThanOrEqual(51);
  });
});
