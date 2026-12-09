import { useCallback, useEffect, useMemo, useReducer, useRef, useState, type ChangeEvent, type ReactNode } from "react";
import { ClusterView } from "./components/ClusterView";
import { Assertions, SourceView, Suspects } from "./components/Evidence";
import { ApiClient, ApiError, apiBaseFromLocation } from "./api/client";
import { Graph } from "./components/Graph";
import { RunPanel } from "./components/RunPanel";
import { HOSTED_BUILD, REPO_URL } from "./hosted";
import { CopyButton } from "./components/common";
import { FailureStrip, Header, OutcomePanel, Unlocalized } from "./components/Summary";
import { Waveform } from "./components/Waveform";
import { useMediaQuery } from "./components/common";
import { looksLikeClusterReport, parseClusterReport, type ClusterReport, type FailureCluster } from "./model/cluster";
import { makeSourceText, type SourceText } from "./model/sources";
import type { Loaded } from "./model/types";
import { loadDocument, ValidationError } from "./model/validate";
import { formatTime } from "./model/values";
import { RADIX_LABELS, type Radix } from "./model/values";
import { BUNDLED_SOURCES, GROUP_LABELS, SAMPLES } from "./samples";
import { initialSelection, reduce, type Action, type Selection } from "./state/selection";
import { applyTheme, loadTheme, saveTheme, ThemeContext, type Theme } from "./theme";

/** Blob.text() where available; FileReader otherwise (older browsers, jsdom). */
function readText(file: Blob): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(file);
  });
}

type View =
  | { kind: "empty" }
  | { kind: "loading"; stage: string }
  | { kind: "error"; message: string }
  | { kind: "ready" };

interface State {
  doc: Loaded | null;
  sel: Selection;
  view: View;
  /** A cluster report, shown when no single report is open. */
  clusters: ClusterReport | null;
  /** The cluster whose representative run is open in the debugger. */
  from: FailureCluster | null;
  /** The cluster report came from the local service, for this branch (representatives are fetched there too). */
  live: { branch: string | null } | null;
}

type AppAction =
  | Action
  | { type: "loaded"; doc: Loaded; from?: FailureCluster }
  | { type: "clusters"; report: ClusterReport; live?: { branch: string | null } }
  | { type: "backToClusters" }
  | { type: "view"; view: View };

const READY: View = { kind: "ready" };

function appReducer(state: State, action: AppAction): State {
  if (action.type === "loaded") {
    // Rule 5: a new report replaces all selection state. A report opened from a
    // cluster keeps the cluster report for the way back; any other replaces it.
    const from = action.from ?? null;
    return {
      doc: action.doc, sel: initialSelection(action.doc), view: READY,
      clusters: from ? state.clusters : null, from, live: from ? state.live : null,
    };
  }
  if (action.type === "clusters") {
    return { doc: null, sel: initialSelection(null), view: READY, clusters: action.report, from: null, live: action.live ?? null };
  }
  if (action.type === "backToClusters") {
    return { ...state, doc: null, sel: initialSelection(null), view: READY, from: null };
  }
  if (action.type === "view") {
    // A failed load clears the previous report so no stale data stays visible.
    if (action.view.kind === "error") {
      return { doc: null, sel: initialSelection(null), view: action.view, clusters: null, from: null, live: null };
    }
    return { ...state, view: action.view };
  }
  return { ...state, sel: reduce(state.doc, state.sel, action) };
}

/** Parse JSON text, keeping the error message user-facing. */
function parseJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    throw new ValidationError("The file is not valid JSON.");
  }
}

/** Validate any document the viewer opens. Throws ValidationError. */
function validated(value: unknown): AppAction {
  return looksLikeClusterReport(value)
    ? { type: "clusters", report: parseClusterReport(value) }
    : { type: "loaded", doc: loadDocument(value) };
}

/** Why a loaded report is not the cluster's representative run, or null when it is. */
function notRepresentative(doc: Loaded, cluster: FailureCluster): string | null {
  const expected = cluster.representative_member.fail_time_ps;
  if (expected === null) return null;
  const actual = doc.failure?.observation.time_ps ?? null;
  if (actual === expected) return null;
  const found = actual === null ? "has no first failure" : `first fails at ${formatTime(actual)}`;
  return `That report ${found}, but the representative run of this cluster first fails at ${formatTime(expected)}. ` +
    `Open ${cluster.representative_report_path ?? "its report"} from the artifacts directory.`;
}

const TABS = [
  { id: "suspects", label: "Suspects" },
  { id: "graph", label: "Graph" },
  { id: "source", label: "Source" },
  { id: "waveform", label: "Waveforms" },
  { id: "details", label: "Assertions" },
] as const;
type TabId = (typeof TABS)[number]["id"];

const HOWTO_KEY = "waveroot.howto.dismissed";

/** Browser storage may be unavailable (private windows, blocked site data). */
function readFlag(key: string): boolean {
  try { return window.localStorage.getItem(key) === "1"; } catch { return false; }
}
function writeFlag(key: string): void {
  try { window.localStorage.setItem(key, "1"); } catch { /* the strip just reappears next time */ }
}

function HowToRead({ onDismiss }: { onDismiss: () => void }) {
  return (
    <section className="howto" aria-label="How to read this report" data-testid="howto">
      <strong>How to read this:</strong>
      <ol>
        <li><b>First failure</b>: where and exactly when the run first disagreed with the expected values.</li>
        <li><b>Ranked suspects</b>: lines that could have caused it, most likely first (evidence, not proof).</li>
        <li><b>Source, waveform, graph</b>: the evidence for the selected suspect.</li>
      </ol>
      <span className="howto-note"><i>Mutant</i>: a design with an injected bug; <i>correct</i>: the original.</span>
      <button type="button" onClick={onDismiss} data-testid="howto-dismiss">Got it</button>
    </section>
  );
}

const RUN_STEPS: readonly { title: string; command: string }[] = [
  { title: "Get the code", command: "git clone https://github.com/akashmishra042006-lgtm/WaveRoot.git && cd WaveRoot" },
  { title: "Install the simulators and dependencies (Ubuntu; macOS: brew install verilator icarus-verilog)",
    command: "sudo apt-get install -y verilator iverilog && uv sync --locked && npm --prefix ui ci" },
  { title: "Start the service, then open the link it prints (UI: npm --prefix ui run dev in a second terminal)",
    command: "uv run waveroot serve --dev" },
];

export function App({ client, hosted = HOSTED_BUILD }: { client?: ApiClient; hosted?: boolean } = {}) {
  const api = useMemo(
    () => client ?? new ApiClient(apiBaseFromLocation(typeof window === "undefined" ? "" : window.location.search)),
    [client],
  );
  const [state, dispatch] = useReducer(appReducer, {
    doc: null, sel: initialSelection(null), view: { kind: "empty" }, clusters: null, from: null, live: null,
  });
  const [sources, setSources] = useState<SourceText[]>([]);
  const [notice, setNotice] = useState("");
  const [howtoDismissed, setHowtoDismissed] = useState(() => readFlag(HOWTO_KEY));
  // Applied to <html> before the state changes, so canvas and graph colours
  // read in the next render already see the chosen theme's tokens.
  const [theme, setTheme] = useState<Theme>(() => { const t = loadTheme(); applyTheme(t); return t; });
  const toggleTheme = useCallback(() => {
    const next: Theme = theme === "light" ? "dark" : "light";
    applyTheme(next); saveTheme(next); setTheme(next);
  }, [theme]);
  const [tab, setTab] = useState<TabId>("suspects");
  const narrow = useMediaQuery("(max-width: 700px)");
  const fileInput = useRef<HTMLInputElement>(null);
  const sourceInput = useRef<HTMLInputElement>(null);
  const inspectInput = useRef<HTMLInputElement>(null);
  const inspecting = useRef<FailureCluster | null>(null);
  const { doc, sel, view, clusters, from, live } = state;

  useEffect(() => {
    let live = true;
    Promise.all(BUNDLED_SOURCES.map((s) => makeSourceText(s.name, s.text))).then((texts) => {
      if (live) setSources((prev) => [...texts, ...prev]);
    }, () => setNotice("Bundled source text could not be hashed; sources will show as unavailable."));
    return () => {
      live = false;
    };
  }, []);

  const openDocument = useCallback((value: unknown) => {
    try {
      dispatch({ type: "view", view: { kind: "loading", stage: "Validating schema" } });
      dispatch(validated(value));
      setTab("suspects");
    } catch (err) {
      const message = err instanceof ValidationError ? err.message : `Unexpected error: ${String(err)}`;
      dispatch({ type: "view", view: { kind: "error", message } });
    }
  }, []);

  const onApiResult = useCallback((record: unknown, texts: SourceText[], problems: string[]) => {
    setSources((prev) => [...prev.filter((p) => !texts.some((t) => t.sha256 === p.sha256)), ...texts]);
    openDocument(record);
    if (problems.length > 0) setNotice(`Some sources could not be loaded: ${problems.join("; ")}`);
  }, [openDocument]);

  const onFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    dispatch({ type: "view", view: { kind: "loading", stage: `Reading ${file.name}` } });
    try {
      const text = await readText(file);
      dispatch({ type: "view", view: { kind: "loading", stage: "Validating schema" } });
      dispatch(validated(parseJson(text)));
      setTab("suspects");
    } catch (err) {
      const message = err instanceof ValidationError ? err.message : `Could not read the file: ${String(err)}`;
      dispatch({ type: "view", view: { kind: "error", message } });
    }
  };

  const onApiClusters = useCallback((value: unknown, branch: string | null) => {
    try {
      dispatch({ type: "view", view: { kind: "loading", stage: "Validating schema" } });
      dispatch({ type: "clusters", report: parseClusterReport(value), live: { branch } });
    } catch (err) {
      const message = err instanceof ValidationError ? err.message : `Unexpected error: ${String(err)}`;
      dispatch({ type: "view", view: { kind: "error", message } });
    }
  }, []);

  // The representative's report replaces the cluster view only if it is that run.
  const showRepresentative = useCallback((value: unknown, cluster: FailureCluster, name: string) => {
    try {
      const loaded = loadDocument(value);
      const problem = notRepresentative(loaded, cluster);
      if (problem) {
        setNotice(problem);
        return;
      }
      dispatch({ type: "loaded", doc: loaded, from: cluster });
      setTab("suspects");
    } catch (err) {
      const message = err instanceof ValidationError ? err.message : String(err);
      setNotice(`${name} cannot be displayed: ${message}`);
    }
  }, []);

  const onInspect = useCallback((cluster: FailureCluster) => {
    if (live) {
      api.representative(cluster.signature.signature_id, live.branch).then(
        (value) => showRepresentative(value, cluster, "The representative report"),
        (err: unknown) => setNotice(err instanceof ApiError ? err.message : `Unexpected error: ${String(err)}`),
      );
      return;
    }
    inspecting.current = cluster;
    inspectInput.current?.click();
  }, [api, live, showRepresentative]);

  // The representative's report replaces the cluster view only if it is that run;
  // anything else leaves the cluster view as it was and says why.
  const onInspectFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    const cluster = inspecting.current;
    if (!file || !cluster) return;
    let value: unknown;
    try {
      value = parseJson(await readText(file));
    } catch (err) {
      setNotice(`${file.name} cannot be displayed: ${err instanceof Error ? err.message : String(err)}`);
      return;
    }
    showRepresentative(value, cluster, file.name);
  };

  const onSources = async (e: ChangeEvent<HTMLInputElement>) => {
    const files = [...(e.target.files ?? [])];
    e.target.value = "";
    const texts = await Promise.all(files.map(async (f) => makeSourceText(f.name, await readText(f))));
    setSources((prev) => [...prev, ...texts]);
    setNotice(`Added ${texts.length} source file${texts.length === 1 ? "" : "s"}; each is shown only if its SHA-256 matches the report.`);
  };

  const exportReport = () => {
    if (!doc) return;
    const blob = new Blob([JSON.stringify(doc.raw, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${doc.title.replace(/[^A-Za-z0-9_.-]+/g, "_")}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  // Only when there is evidence to inspect; an unlocalized failure is fully
  // explained by the failure strip and the "Not localized" panel.
  const hasWorkspace = doc !== null && doc.status === "fail" && doc.report !== null &&
    (doc.report.nodes.length > 0 || doc.report.waveform !== null);
  const panels: Record<TabId, ReactNode> = doc
    ? {
        suspects: <Suspects doc={doc} sel={sel} dispatch={dispatch} sources={sources} />,
        graph: <Graph doc={doc} sel={sel} dispatch={dispatch} />,
        source: <SourceView doc={doc} sel={sel} sources={sources} onNotice={setNotice} />,
        waveform: <Waveform doc={doc} sel={sel} dispatch={dispatch} />,
        details: <Assertions doc={doc} onNotice={setNotice} />,
      }
    : ({} as Record<TabId, ReactNode>);

  return (
    <ThemeContext.Provider value={theme}>
    <div className="app">
      <Header doc={doc}>
        <button type="button" onClick={() => fileInput.current?.click()}>Open report…</button>
        <input ref={fileInput} type="file" accept=".json,application/json" hidden onChange={onFile} data-testid="file-input" />
        <input ref={inspectInput} type="file" accept=".json,application/json" hidden onChange={onInspectFile} data-testid="inspect-input" />
        <label className="select">
          <span className="sr-only">Load a bundled document</span>
          <select
            value=""
            onChange={(e) => {
              const sample = SAMPLES.find((s) => s.id === e.target.value);
              if (sample) openDocument(sample.document);
            }}
            data-testid="sample-select"
          >
            <option value="">Bundled documents…</option>
            {(Object.keys(GROUP_LABELS) as (keyof typeof GROUP_LABELS)[]).map((g) => (
              <optgroup key={g} label={GROUP_LABELS[g]}>
                {SAMPLES.filter((s) => s.group === g).map((s) => (
                  <option key={s.id} value={s.id}>{s.label}</option>
                ))}
              </optgroup>
            ))}
          </select>
        </label>
        {doc && (
          <>
            <button type="button" onClick={() => sourceInput.current?.click()}>Add source files…</button>
            <input ref={sourceInput} type="file" multiple hidden onChange={onSources} data-testid="source-input" />
            <label className="select">
              <span>Radix</span>
              <select value={sel.radix} onChange={(e) => dispatch({ type: "setRadix", radix: e.target.value as Radix })} data-testid="radix" title="Auto: single bits in binary, buses in hex. The exact bits are always shown.">
                {(Object.keys(RADIX_LABELS) as Radix[]).map((r) => (
                  <option key={r} value={r}>{RADIX_LABELS[r]}</option>
                ))}
              </select>
            </label>
            <button type="button" onClick={exportReport}>Export report</button>
          </>
        )}
        <button type="button" onClick={toggleTheme} aria-pressed={theme === "light"} data-testid="theme-toggle"
          title="Switch between the dark and light colour themes">Light theme</button>
      </Header>

      <main>
        {hosted ? (
          doc ? (
            <p className="run-panel hosted-compact" data-testid="hosted-note">
              <strong>Read-only viewer</strong> of bundled real reports. To analyze your own design, install WaveRoot
              locally (<a href={REPO_URL} target="_blank" rel="noreferrer">README</a>).
            </p>
          ) : (
            <section className="run-panel" aria-label="About this viewer" data-testid="hosted-note">
              <h1 className="hosted-title">WaveRoot: find where a chip simulation first goes wrong, and why</h1>
              <p>
                <strong>Read-only viewer.</strong> These are real WaveRoot reports from Verilator and Icarus runs,
                bundled with the page; nothing is sent anywhere. Running an analysis needs the simulators on your
                own machine: see the <a href={REPO_URL} target="_blank" rel="noreferrer">README</a> to install
                WaveRoot and run <code>uv run waveroot serve</code>.
              </p>
              <button type="button" className="primary" data-testid="hosted-example"
                onClick={() => openDocument(SAMPLES.find((s) => s.id === "real-fifo-fail")?.document)}>
                Open the FIFO example
              </button>{" "}
              <button type="button" onClick={() => fileInput.current?.click()}>Open your own report.json…</button>
              <details className="run-yourself" data-testid="run-yourself">
                <summary>Run it yourself, in three steps</summary>
                <ol>
                  {RUN_STEPS.map((step) => (
                    <li key={step.command}>
                      {step.title}
                      <div className="command"><code>{step.command}</code> <CopyButton text={step.command} label="command" onResult={setNotice} /></div>
                    </li>
                  ))}
                </ol>
              </details>
            </section>
          )
        ) : (
          <RunPanel client={api} onResult={onApiResult} compact={doc !== null || clusters !== null} onClusters={onApiClusters} />
        )}
        {view.kind === "empty" && !hosted && (
          <section className="empty-state" data-testid="empty-state">
            <h1>Open a saved WaveRoot report</h1>
            <p>
              Choose a run record from <code>uv run waveroot analyze … --json</code> (or its saved{" "}
              <code>report.json</code>), a cluster report from <code>uv run waveroot cluster … --json</code>, or pick
              a bundled document. Opening a report never runs a simulation.
            </p>
            <button type="button" className="primary" onClick={() => fileInput.current?.click()}>Open report…</button>{" "}
            <button type="button" onClick={() => openDocument(SAMPLES[0]?.document)}>Load sample data (mock FIFO)</button>
          </section>
        )}
        {view.kind === "loading" && (
          <p className="loading" role="status" data-testid="loading">{view.stage}…</p>
        )}
        {view.kind === "error" && (
          <section className="outcome outcome-error" role="alert" data-testid="load-error">
            <h2>This document cannot be displayed</h2>
            <p>{view.message}</p>
            <p>Nothing from it has been rendered.</p>
          </section>
        )}
        {view.kind === "ready" && !doc && clusters && <ClusterView report={clusters} onInspect={onInspect} live={live !== null} />}
        {view.kind === "ready" && doc && (
          <>
            {from && clusters && (
              <nav className="breadcrumb" aria-label="Breadcrumb" data-testid="breadcrumb">
                <button type="button" onClick={() => dispatch({ type: "backToClusters" })} data-testid="back-to-clusters">
                  ← Back to clusters
                </button>
                <span>Representative run of <strong>{from.signature.human_label}</strong></span>
              </nav>
            )}
            {doc.fixture && (
              <p className="fixture-note" data-testid="fixture-note">
                Sample data: {doc.fixtureNote}
              </p>
            )}
            {!howtoDismissed && (
              <HowToRead onDismiss={() => { writeFlag(HOWTO_KEY); setHowtoDismissed(true); }} />
            )}
            <FailureStrip doc={doc} radix={sel.radix} dispatch={dispatch} />
            <OutcomePanel doc={doc} />
            <Unlocalized doc={doc} />
            {hasWorkspace &&
              (narrow ? (
                <div className="tabs">
                  <div role="tablist" aria-label="Panels">
                    {TABS.map((t) => (
                      <button
                        key={t.id}
                        role="tab"
                        id={`tab-${t.id}`}
                        aria-selected={tab === t.id}
                        aria-controls={`tabpanel-${t.id}`}
                        tabIndex={tab === t.id ? 0 : -1}
                        onClick={() => setTab(t.id)}
                        onKeyDown={(e) => {
                          const i = TABS.findIndex((x) => x.id === tab);
                          const next = e.key === "ArrowRight" ? TABS[(i + 1) % TABS.length] : e.key === "ArrowLeft" ? TABS[(i + TABS.length - 1) % TABS.length] : undefined;
                          if (next) {
                            setTab(next.id);
                            document.getElementById(`tab-${next.id}`)?.focus();
                          }
                        }}
                      >
                        {t.label}
                      </button>
                    ))}
                  </div>
                  <div role="tabpanel" id={`tabpanel-${tab}`} aria-labelledby={`tab-${tab}`}>
                    {panels[tab]}
                  </div>
                </div>
              ) : (
                // One screen first: suspects next to the source, the waveform right
                // below; the graph and the assertion candidates follow.
                <div className="workspace">
                  <div className="col-suspects">{panels.suspects}</div>
                  <div className="col-source">{panels.source}</div>
                  <div className="col-wave">{panels.waveform}</div>
                  <div className="col-graph">{panels.graph}</div>
                  <details className="col-details" data-testid="assertions-details">
                    <summary>
                      Candidate assertions ({doc.report?.assertions.length ?? 0})
                    </summary>
                    {panels.details}
                  </details>
                </div>
              ))}
          </>
        )}
      </main>
      <div className="sr-only" aria-live="polite" data-testid="announcer">
        {sel.announcement}
      </div>
      <div className="sr-only" aria-live="polite">{notice}</div>
      {notice && <p className="toast" role="status">{notice}</p>}
    </div>
    </ThemeContext.Provider>
  );
}
