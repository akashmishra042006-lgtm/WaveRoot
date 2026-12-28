// Phase 3 cluster view (P3C-05). Data: the hand-authored cluster fixture in
// tests/fixtures/cluster (synthetic, as the view labels it), and the bundled
// real FIFO run record as an example of a single-failure report.

import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import axe from "axe-core";
import { describe, expect, it, vi } from "vitest";
import { ApiClient, ApiError } from "../api/client";
import { App } from "../App";
import { parseClusterReport } from "../model/cluster";
import { ValidationError } from "../model/validate";
import mockClusters from "../../../tests/fixtures/cluster/mock_cluster_report.json";
import realFifoFail from "../../fixtures/real_fifo_fail.json";

type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any

const fixture = (): Json => structuredClone(mockClusters) as Json;

function rejects(doc: Json, message: RegExp) {
  expect(() => parseClusterReport(doc)).toThrow(ValidationError);
  expect(() => parseClusterReport(doc)).toThrow(message);
}

/** The fixture with its second cause moved onto the first cause's register
 * (same file, module, signal and archetype at another line), linked both ways
 * as §18.3.6 requires: a same-register split. */
function sameRegisterSplit(): Json {
  const doc = fixture();
  const [a, b] = doc.clusters;
  const coneA = a.signature.normalized_cone;
  const coneB = b.signature.normalized_cone;
  Object.assign(coneB, { rtl_file: coneA.rtl_file, module_name: coneA.module_name,
    signal_stem: coneA.signal_stem, archetype: coneA.archetype, line_start: 40, line_end: 40 });
  b.affected_modules = a.affected_modules;
  for (const m of [...b.members, b.representative_member]) {
    if (m.signature_id === b.signature.signature_id) Object.assign(m, { top_suspect_file: coneA.rtl_file, top_suspect_line: 40 });
  }
  a.same_register_as = [b.signature.signature_id];
  b.same_register_as = [a.signature.signature_id];
  return doc;
}

async function openClusters(user: ReturnType<typeof userEvent.setup>, doc: Json = fixture()) {
  const file = new File([JSON.stringify(doc)], "clusters.json", { type: "application/json" });
  await user.upload(screen.getByTestId("file-input"), file);
  return screen.findByTestId("cluster-view");
}

describe("cluster report validation", () => {
  it("accepts the contract fixture", () => {
    const report = parseClusterReport(fixture());
    expect(report.clusters.map((c) => c.blast_radius)).toEqual([7, 3, 2]);
    expect(report.clusters[0]!.members[0]!.fail_time_ps).toBe(85000n); // exact, as BigInt
    expect(report.resolved[0]!.signature_id).toBe("8b03862f9ac8bd66");
  });

  it("refuses another cluster schema version", () => {
    const doc = fixture();
    doc.schema_version = 2;
    rejects(doc, /unsupported cluster schema_version 2/);
  });

  it("refuses counts that do not add up", () => {
    const doc = fixture();
    doc.timeout_count = 1;
    rejects(doc, /per-status counts must match/);
    const scanned = fixture();
    scanned.scanned_artifacts = 11;
    rejects(scanned, /scanned_artifacts must be at least total_artifacts/);
  });

  it("refuses a blast radius that is not the member count", () => {
    const doc = fixture();
    doc.clusters[0].blast_radius = 8;
    rejects(doc, /blast_radius must equal the number of members/);
  });

  it("refuses clusters out of rank order", () => {
    const doc = fixture();
    [doc.clusters[0], doc.clusters[1]] = [doc.clusters[1], doc.clusters[0]];
    rejects(doc, /sorted by blast_radius descending/);
  });

  it("refuses a member that does not fit its cluster", () => {
    const doc = fixture();
    const m = doc.clusters[2].members[0];
    Object.assign(m, { status: "localized", top_suspect_file: "a.sv", top_suspect_line: 1, detail: null });
    doc.localized_count += 1;
    doc.timeout_count -= 1;
    rejects(doc, /localized member cannot join a timeout cluster|representative_member must be one of the members/);
  });

  it("refuses a member with the cluster's signature in another file", () => {
    const doc = fixture();
    const first = doc.clusters[0].members[0];
    first.top_suspect_file = "rtl/other.sv";
    doc.clusters[0].representative_member = first;
    rejects(doc, /top suspect in the cone's file/);
  });

  it("accepts one signature at different lines (lines are not hashed)", () => {
    const doc = fixture();
    // The fixture's cone spans lines 37-38; line 47 is outside it, as after an
    // edit above the bug that keeps the signature.
    for (const m of doc.clusters[0].members.slice(1)) m.top_suspect_line += 10;
    expect(parseClusterReport(doc).clusters[0]?.blast_radius).toBe(7);
  });

  it("refuses merged ids that do not match the members", () => {
    const doc = fixture();
    doc.clusters[1].merged_signature_ids = [];
    rejects(doc, /merged_signature_ids must list exactly/);
  });

  it("refuses malformed ids, paths and unknown fields", () => {
    const id = fixture();
    id.clusters[0].signature.signature_id = "6D7B64F593559025";
    rejects(id, /16-digit lowercase hex/);
    const path = fixture();
    path.clusters[0].representative_report_path = "/abs/causal_report.json";
    rejects(path, /normalized relative POSIX path/);
    const extra = fixture();
    extra.clusters[0].confidence = 0.9;
    rejects(extra, /unknown field "confidence"/);
  });

  it("recomputes same-register links from the cones (spec §18.3.6)", () => {
    expect(parseClusterReport(fixture()).clusters.every((c) => c.same_register_as.length === 0)).toBe(true);
    const stale = fixture();
    stale.clusters[0].same_register_as = [stale.clusters[1].signature.signature_id];
    rejects(stale, /same_register_as must list exactly the other clusters that drive the same register/);
    const bucket = fixture();
    bucket.clusters[2].same_register_as = [bucket.clusters[0].signature.signature_id];
    rejects(bucket, /only root_cause clusters drive a register/);
  });

  it("refuses a resolved entry that is also a current cluster", () => {
    const doc = fixture();
    doc.resolved[0].signature_id = doc.clusters[0].signature.signature_id;
    doc.resolved[0].signature = null;
    rejects(doc, /resolved signature cannot also be a current cluster/);
  });
});

describe("cluster view", () => {
  it("opens from the bundled samples, labeled as synthetic", async () => {
    const user = userEvent.setup();
    render(<App />);
    const select = screen.getByTestId("sample-select");
    const option = within(select).getByRole("option", { name: /Mock regression clusters/ }) as HTMLOptionElement;
    await user.selectOptions(select, option.value);
    const view = await screen.findByTestId("cluster-view");
    expect(within(view).getByTestId("sample-badge")).toHaveTextContent("phase3_mock_cluster");
    expect(within(view).getByTestId("fixture-note")).toHaveTextContent("Not analysis output");
  });

  it("summarizes the batch and ranks root causes by blast radius", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user);
    expect(within(view).getByTestId("kpi-failing")).toHaveTextContent("12 of 40");
    expect(within(view).getByTestId("kpi-causes")).toHaveTextContent("2root causes");
    expect(within(view).getByTestId("kpi-new")).toHaveTextContent("1new since the last run (3 runs)");
    expect(within(view).getByTestId("kpi-unlocalized")).toHaveTextContent("2runs not localized");
    const causes = within(view).getAllByTestId("cause");
    expect(causes).toHaveLength(2); // the timeout bucket is not a root cause
    expect(causes[0]).toHaveTextContent("FIFO write pointer drops its wrap bit");
    expect(within(causes[0]!).getByTestId("drift")).toHaveTextContent("Persistent");
    expect(within(causes[0]!).getByTestId("blast")).toHaveTextContent("7 runs");
    expect(causes[0]).toHaveTextContent("tests/fixtures/mock_fifo_wrap.sv:37");
    expect(within(causes[1]!).getByTestId("drift")).toHaveTextContent("New");
    expect(causes[1]).toHaveTextContent("1 near-duplicate merged");
  });

  it("shows unlocalized runs apart, with their reason, and the resolved signatures", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user);
    const buckets = within(view).getByTestId("buckets");
    expect(buckets).toHaveTextContent("Not localized (2 runs)");
    expect(buckets).toHaveTextContent("Analysis timed out");
    expect(within(buckets).getAllByTestId("member")[0]).toHaveTextContent("backward slice exceeded the 120 s per-trace limit");
    expect(within(view).getByTestId("resolved-item")).toHaveTextContent("MAC wide sum overflow (mac.sv:21)");
    expect(within(view).getByTestId("resolved-item")).toHaveTextContent("4 runs last time");
  });

  it("explains each drift status by the store's rules (spec §18.4.3)", async () => {
    const user = userEvent.setup();
    const doc = fixture();
    doc.clusters[1].drift_status = "flaky";
    doc.clusters[1].first_seen_commit = null;
    render(<App />);
    const view = await openClusters(user, doc);
    const title = (el: HTMLElement) => within(el).getByTestId("drift").getAttribute("title");
    const causes = within(view).getAllByTestId("cause");
    expect(title(causes[0]!)).toBe("Failed in an earlier run, and no later run has cleared it");
    expect(title(causes[1]!)).toBe("Failed in an earlier run, was cleared by a later one, and fails again");
    // Absent is not resolved: a test that was not run clears nothing.
    expect(within(view).getByTestId("resolved")).toHaveTextContent("every test that failed with it passes now");
    expect(view).not.toHaveTextContent("absent now");
  });

  it("does not say a failure with history has none when its first commit was not recorded", async () => {
    const user = userEvent.setup();
    const doc = fixture();
    doc.clusters[0].first_seen_commit = null; // persistent
    render(<App />);
    const view = await openClusters(user, doc);
    const cause = within(view).getAllByTestId("cause")[0]!;
    await user.click(within(cause).getAllByRole("button")[0]!);
    expect(view).toHaveTextContent("First seencommit not recorded");
    expect(view).not.toHaveTextContent("First seenno history");
  });

  it("says when members point outside the representative's lines, and only then", async () => {
    const user = userEvent.setup();
    render(<App />);
    // Both bounds are inclusive: runs at 37 and at 38 are inside the cone's 37-38.
    const inside = fixture();
    inside.clusters[0].members[1].top_suspect_line = 38;
    let view = await openClusters(user, inside);
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    expect(within(view).queryByTestId("where-other-lines")).not.toBeInTheDocument();

    // A merged near-duplicate has its own signature and lines, so it never counts.
    const merged = fixture();
    const skid = merged.clusters[1];
    const nearDuplicate = skid.members.find((m: Json) => m.signature_id !== skid.signature.signature_id);
    nearDuplicate.top_suspect_line = 60;
    view = await openClusters(user, merged);
    await user.click(within(view).getAllByTestId("cause-toggle")[1]!);
    expect(within(view).queryByTestId("where-other-lines")).not.toBeInTheDocument();

    // Same signature after a line shift: the cone spans 37-38, two runs now point at 47.
    const doc = fixture();
    for (const m of doc.clusters[0].members.slice(5)) m.top_suspect_line = 47;
    view = await openClusters(user, doc);
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    const note = within(view).getByTestId("where-other-lines");
    expect(note).toHaveTextContent("These are the representative run's lines. Some runs point at line 47");
    const results = await axe.run(within(view).getByTestId("cause-detail"), { rules: { "color-contrast": { enabled: false } } });
    expect(results.violations).toEqual([]);
  });

  it("expands a cause to its members, merged ids and candidate assertion", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user);
    const [fifo, skid] = within(view).getAllByTestId("cause-toggle");
    await user.click(fifo!);
    expect(fifo).toHaveAttribute("aria-expanded", "true");
    const detail = within(view).getByTestId("cause-detail");
    expect(within(detail).getAllByTestId("member")).toHaveLength(7);
    expect(within(detail).getByTestId("cone-statement")).toHaveTextContent("if (wptr[1:0] == 2'b11) wptr <= {wptr[2], 2'b00};");
    expect(within(detail).getByTestId("sva-validation")).toHaveTextContent("Candidate, not validated");
    expect(within(detail).getAllByTestId("member")[0]).toHaveTextContent("85,000 ps");

    await user.click(skid!);
    expect(fifo).toHaveAttribute("aria-expanded", "false");
    const skidDetail = within(view).getByTestId("cause-detail");
    expect(within(skidDetail).getAllByTestId("merged")).toHaveLength(1);
    expect(within(skidDetail).queryByTestId("cluster-sva")).not.toBeInTheDocument();
  });

  it("links causes that drive the same register, without merging them (spec §18.3.6)", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user, sameRegisterSplit());
    const causes = within(view).getAllByTestId("cause");
    expect(causes).toHaveLength(2); // still two causes: a link, never a merge
    expect(within(causes[0]!).getByTestId("same-register-note")).toHaveTextContent("same register as #2");
    expect(within(causes[1]!).getByTestId("same-register-note")).toHaveTextContent("same register as #1");

    const [first, second] = within(view).getAllByTestId("cause-toggle");
    await user.click(first!);
    const detail = within(view).getByTestId("cause-detail");
    const field = within(detail).getByTestId("same-register");
    expect(field).toHaveTextContent("#2 Skid buffer drops a held beat");
    expect(field).toHaveTextContent("3 runs");
    expect(field).toHaveTextContent("Not merged: this may be one bug ranked at different lines in different runs, or two bugs in one register.");
    expect((await axe.run(detail)).violations).toEqual([]);

    // Following the link opens the other cause and moves focus to it.
    await user.click(within(field).getByTestId("same-register-link"));
    expect(first).toHaveAttribute("aria-expanded", "false");
    expect(second).toHaveAttribute("aria-expanded", "true");
    expect(second).toHaveFocus();
    expect(within(within(view).getByTestId("cause-detail")).getByTestId("same-register")).toHaveTextContent("#1 FIFO write pointer drops its wrap bit");
  });

  it("shows no same-register link when no two causes share a register", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user);
    expect(within(view).queryByTestId("same-register-note")).not.toBeInTheDocument();
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    expect(within(view).queryByTestId("same-register")).not.toBeInTheDocument();
  });

  it("says when every scanned run passed, and when nothing was scanned", async () => {
    const user = userEvent.setup();
    render(<App />);
    const pass: Json = { ...fixture(), clusters: [], resolved: [], total_artifacts: 0, localized_count: 0, timeout_count: 0 };
    let view = await openClusters(user, pass);
    expect(within(view).getByTestId("cluster-pass")).toHaveTextContent("0 of 40 scanned runs failed.");
    view = await openClusters(user, { ...pass, scanned_artifacts: 0 });
    expect(within(view).getByTestId("cluster-empty")).toHaveTextContent("No artifacts were scanned");
  });

  it("renders nothing from an invalid cluster report", async () => {
    const user = userEvent.setup();
    render(<App />);
    const doc = fixture();
    doc.clusters[0].blast_radius = 99;
    await user.upload(screen.getByTestId("file-input"), new File([JSON.stringify(doc)], "c.json"));
    expect(await screen.findByTestId("load-error")).toHaveTextContent("blast_radius must equal the number of members");
    expect(screen.queryByTestId("cluster-view")).not.toBeInTheDocument();
  });

  it("opens the representative run and returns to the clusters", async () => {
    const user = userEvent.setup();
    render(<App />);
    // The fixture's representative paths are illustrative; point the first cluster
    // at the bundled real FIFO record's failure time so a real report can stand in.
    const doc = fixture();
    const record = realFifoFail as Json;
    const time = String(record.causal.failure.observation.time_ps);
    for (const m of [doc.clusters[0].representative_member, doc.clusters[0].members[0]]) m.fail_time_ps = time;
    let view = await openClusters(user, doc);
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    await user.click(within(view).getByTestId("inspect"));
    await user.upload(screen.getByTestId("inspect-input"), new File([JSON.stringify(record)], "report.json"));
    expect(await screen.findByTestId("failure-strip")).toBeInTheDocument();
    expect(screen.getByTestId("breadcrumb")).toHaveTextContent("Representative run of FIFO write pointer drops its wrap bit");
    // The drill-down reaches the dependency graph and the waveform (Phase 3 gate G6).
    expect(screen.getByTestId("flow-graph")).toBeInTheDocument();
    expect(screen.queryByTestId("graph-empty")).not.toBeInTheDocument();
    expect(screen.getAllByTestId(/^node-/).length).toBeGreaterThan(0);
    expect(screen.getByTestId("wave-tracks")).toBeInTheDocument();
    expect(screen.queryByTestId("waveform-none")).not.toBeInTheDocument();
    expect(screen.queryByTestId("signal-missing")).not.toBeInTheDocument();
    expect(screen.getByTestId("failure-marker-time")).toHaveTextContent("55,000 ps"); // the real record's failure time
    await user.click(screen.getByTestId("back-to-clusters"));
    view = await screen.findByTestId("cluster-view");
    expect(within(view).getAllByTestId("cause")).toHaveLength(2);
  });

  it("refuses a report that is not the representative run, keeping the clusters", async () => {
    const user = userEvent.setup();
    render(<App />);
    const view = await openClusters(user);
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    await user.click(within(view).getByTestId("inspect"));
    await user.upload(screen.getByTestId("inspect-input"), new File([JSON.stringify(realFifoFail)], "report.json"));
    expect(await screen.findByText("representative run of this cluster first fails at 85,000 ps", { exact: false, selector: "p.toast" })).toBeInTheDocument();
    expect(screen.getByTestId("cluster-view")).toBeInTheDocument();
    expect(screen.queryByTestId("failure-strip")).not.toBeInTheDocument();
  });

  it.each(["dark", "light"])("has no axe violations in the %s theme", async (theme) => {
    const user = userEvent.setup();
    document.documentElement.dataset.theme = theme;
    const { container } = render(<App />);
    const view = await openClusters(user);
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    // jsdom cannot compute rendered colours, so contrast is not checked here.
    const results = await axe.run(container, { rules: { "color-contrast": { enabled: false } } });
    expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`)).toEqual([]);
    delete document.documentElement.dataset.theme;
  });
});

describe("cluster reports from the local service", () => {
  const CASES = [{ case_id: "case_01_fifo_wrap", variants: ["correct", "mutant"], schedules: ["directed"], simulator: "verilator", modes: ["cycle"] }];

  const MAIN = { branch: "main", run_id: "nightly-2026-12-07", created_at_utc: "2026-12-07T06:00:00Z" };
  const FEATURE = { branch: "feature/fifo", run_id: "feature-run", created_at_utc: "2026-12-08T06:00:00Z" };

  function liveClient(over: Record<string, unknown> = {}): ApiClient {
    return {
      base: "http://127.0.0.1:8765",
      health: vi.fn().mockResolvedValue(undefined),
      cases: vi.fn().mockResolvedValue(CASES),
      clusterBranches: vi.fn().mockResolvedValue([MAIN]),
      latestClusters: vi.fn().mockResolvedValue(fixture()),
      representative: vi.fn().mockResolvedValue(realFifoFail),
      ...over,
    } as unknown as ApiClient;
  }

  /** The fixture, with the FIFO cluster's representative at the real record's failure time. */
  function matching(): Json {
    const doc = fixture();
    const time = String((realFifoFail as Json).causal.failure.observation.time_ps);
    for (const m of [doc.clusters[0].representative_member, doc.clusters[0].members[0]]) m.fail_time_ps = time;
    return doc;
  }

  it("opens the latest report and fetches the representative by signature id", async () => {
    const user = userEvent.setup();
    const client = liveClient({ latestClusters: vi.fn().mockResolvedValue(matching()) });
    render(<App client={client} />);
    await user.click(await screen.findByTestId("open-clusters"));
    const view = await screen.findByTestId("cluster-view");
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    expect(within(view).getByTestId("cause-detail")).toHaveTextContent("from the local service");
    await user.click(within(view).getByTestId("inspect"));
    expect(await screen.findByTestId("failure-strip")).toBeInTheDocument();
    expect(client.latestClusters).toHaveBeenCalledWith("main");
    expect(client.representative).toHaveBeenCalledWith("6d7b64f593559025", "main");
    expect(screen.getByTestId("breadcrumb")).toHaveTextContent("FIFO write pointer drops its wrap bit");
    await user.click(screen.getByTestId("back-to-clusters"));
    expect(await screen.findByTestId("cluster-view")).toBeInTheDocument();
  });

  it("refuses a served representative that is not that run", async () => {
    const user = userEvent.setup();
    render(<App client={liveClient()} />);
    await user.click(await screen.findByTestId("open-clusters"));
    const view = await screen.findByTestId("cluster-view");
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    await user.click(within(view).getByTestId("inspect"));
    expect(await screen.findByText("first fails at 85,000 ps", { exact: false, selector: "p.toast" })).toBeInTheDocument();
    expect(screen.getByTestId("cluster-view")).toBeInTheDocument();
  });

  it("shows the service's reason when the representative is unavailable", async () => {
    const user = userEvent.setup();
    const representative = vi.fn().mockRejectedValue(
      new ApiError("the representative report is not available", "refused", 404, "REPORT_UNAVAILABLE"));
    render(<App client={liveClient({ representative })} />);
    await user.click(await screen.findByTestId("open-clusters"));
    const view = await screen.findByTestId("cluster-view");
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    await user.click(within(view).getByTestId("inspect"));
    expect(await screen.findByText("the representative report is not available", { exact: false, selector: "p.toast" })).toBeInTheDocument();
  });

  it("says when no cluster report is stored", async () => {
    const user = userEvent.setup();
    const client = liveClient({ clusterBranches: vi.fn().mockResolvedValue([]) });
    render(<App client={client} />);
    await user.click(await screen.findByTestId("open-clusters"));
    expect(await screen.findByTestId("run-error")).toHaveTextContent("No cluster report has been stored yet");
    expect(client.latestClusters).not.toHaveBeenCalled();
    expect(screen.queryByTestId("cluster-view")).not.toBeInTheDocument();
  });

  it("asks which branch when several have a report, and keeps that branch for the representative", async () => {
    const user = userEvent.setup();
    const feature = { ...matching(), run_id: "feature-run", branch: "feature/fifo" };
    const client = liveClient({
      clusterBranches: vi.fn().mockResolvedValue([FEATURE, MAIN]),
      latestClusters: vi.fn().mockResolvedValue(feature),
    });
    render(<App client={client} />);
    await user.click(await screen.findByTestId("open-clusters"));
    const pick = await screen.findByTestId("cluster-branch");
    expect(client.latestClusters).not.toHaveBeenCalled(); // never guessed
    expect(within(pick).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "feature/fifo · 2026-12-08T06:00:00Z", "main · 2026-12-07T06:00:00Z",
    ]);
    await user.click(screen.getByTestId("open-clusters"));
    const view = await screen.findByTestId("cluster-view");
    expect(client.latestClusters).toHaveBeenCalledWith("feature/fifo");
    expect(screen.queryByTestId("cluster-branch")).not.toBeInTheDocument();
    await user.click(within(view).getAllByTestId("cause-toggle")[0]!);
    await user.click(within(view).getByTestId("inspect"));
    expect(await screen.findByTestId("failure-strip")).toBeInTheDocument();
    expect(client.representative).toHaveBeenCalledWith("6d7b64f593559025", "feature/fifo");
  });

  it("validates a served report like a file", async () => {
    const user = userEvent.setup();
    const bad = fixture();
    bad.total_artifacts = 3;
    render(<App client={liveClient({ latestClusters: vi.fn().mockResolvedValue(bad) })} />);
    await user.click(await screen.findByTestId("open-clusters"));
    expect(await screen.findByTestId("load-error")).toHaveTextContent("total_artifacts must equal the number of members");
  });

  it("the client names ids only, with the token", async () => {
    const fetchImpl = vi.fn().mockImplementation(() => Promise.resolve(new Response("{}", { status: 200 })));
    const client = new ApiClient("http://127.0.0.1:8765", fetchImpl as unknown as typeof fetch, "t".repeat(40));
    await client.latestClusters();
    await client.representative("6d7b64f593559025");
    await client.latestClusters("feature/fifo");
    await client.representative("6d7b64f593559025", null);
    expect(fetchImpl.mock.calls.map((c) => c[0])).toEqual([
      "http://127.0.0.1:8765/api/clusters/latest",
      "http://127.0.0.1:8765/api/clusters/6d7b64f593559025/representative",
      "http://127.0.0.1:8765/api/clusters/latest?branch=feature%2Ffifo",
      "http://127.0.0.1:8765/api/clusters/6d7b64f593559025/representative?branch=",
    ]);
    expect((fetchImpl.mock.calls[0]![1] as RequestInit).headers).toEqual({ Authorization: `Bearer ${"t".repeat(40)}` });
    await expect(client.representative("../latest")).rejects.toThrow("Not a signature id");
    expect(fetchImpl).toHaveBeenCalledTimes(4);
  });
});
