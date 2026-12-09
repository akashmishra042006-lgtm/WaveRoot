import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError, TERMINAL, fetchDeclaredSources,
  type ApiClient, type CaseInfo, type ClusterBranch, type JobInfo,
} from "../api/client";
import type { SourceText } from "../model/sources";

type Service =
  | { kind: "checking" }
  | { kind: "offline"; message: string }
  | { kind: "unauthorized" }
  | { kind: "online"; cases: CaseInfo[] };

interface Props {
  client: ApiClient;
  pollMs?: number;
  /** A finished or cancelled job's run record, plus any verified source text. */
  onResult: (record: unknown, sources: SourceText[], problems: string[]) => void;
  /** A report is open: show service problems in one line. */
  compact?: boolean;
  /** A branch's latest stored cluster report (unvalidated), and that branch. */
  onClusters?: (report: unknown, branch: string | null) => void;
}

const SERVE_COMMAND = "uv run waveroot serve --dev";

/** Runs a benchmark through the local service. The service being absent is a
 * normal state: saved reports still open without it. */
export function RunPanel({ client, pollMs = 300, onResult, compact = false, onClusters }: Props) {
  const [service, setService] = useState<Service>({ kind: "checking" });
  const [caseId, setCaseId] = useState("");
  const [variant, setVariant] = useState<"correct" | "mutant">("mutant");
  const [schedule, setSchedule] = useState("");
  const [comparison, setComparison] = useState<"track-a" | "self-check">("track-a");
  const [submitting, setSubmitting] = useState(false);
  const submissionPending = useRef(false);
  const [job, setJob] = useState<JobInfo | null>(null);
  const [error, setError] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const live = useRef(true);

  const connect = useCallback(async () => {
    setService({ kind: "checking" });
    setError("");
    try {
      await client.health();
      const cases = await client.cases();
      if (!live.current) return;
      setService({ kind: "online", cases });
      const first = cases[0];
      if (first) {
        setCaseId(first.case_id);
        setSchedule(first.schedules[0] ?? "");
      }
    } catch (err) {
      if (!live.current) return;
      if (err instanceof ApiError && err.status === 401) {
        setService({ kind: "unauthorized" });
        return;
      }
      setService({
        kind: "offline",
        message: err instanceof ApiError ? err.message : `Unexpected error: ${String(err)}`,
      });
    }
  }, [client]);

  useEffect(() => {
    live.current = true;
    void connect();
    return () => {
      live.current = false;
      clearTimeout(timer.current);
    };
  }, [connect]);

  const finish = useCallback(async (done: JobInfo) => {
    setJob(done);
    if (done.state === "failed") {
      setError(done.message ?? "The job failed.");
      return;
    }
    // A job cancelled before it started has no run record; that is not an error.
    if (done.state === "cancelled") {
      try {
        const record = await client.result(done.id);
        if (live.current) onResult(record, [], []);
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 409) && live.current) {
          setError(err instanceof Error ? err.message : String(err));
        }
      }
      return;
    }
    try {
      const record = await client.result(done.id);
      const { texts, problems } = await fetchDeclaredSources(client, done.id, record);
      if (live.current) onResult(record, texts, problems);
    } catch (err) {
      if (live.current) setError(err instanceof Error ? err.message : String(err));
    }
  }, [client, onResult]);

  const poll = useCallback((id: string) => {
    timer.current = setTimeout(async () => {
      try {
        const next = await client.job(id);
        if (!live.current) return;
        if (TERMINAL.includes(next.state)) await finish(next);
        else {
          setJob(next);
          poll(id);
        }
      } catch (err) {
        if (!live.current) return;
        setError(err instanceof Error ? err.message : String(err));
        setJob(null);
        if (err instanceof ApiError && err.kind === "offline") setService({ kind: "offline", message: err.message });
      }
    }, pollMs);
  }, [client, finish, pollMs]);

  const run = async () => {
    if (submissionPending.current) return;
    submissionPending.current = true;
    setSubmitting(true);
    setError("");
    try {
      const started = await client.createJob({ case_id: caseId, variant, schedule, comparison });
      if (!live.current) return;
      setJob(started);
      poll(started.id);
    } catch (err) {
      if (!live.current) return;
      setError(err instanceof Error ? err.message : String(err));
      if (err instanceof ApiError && err.kind === "offline") setService({ kind: "offline", message: err.message });
    } finally {
      submissionPending.current = false;
      if (live.current) setSubmitting(false);
    }
  };

  const cancel = async () => {
    if (!job) return;
    try {
      const reply = await client.cancel(job.id);
      // Never step back over a newer state the poll already saw.
      setJob((current) => (current && TERMINAL.includes(current.state) ? current : reply));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const [loadingClusters, setLoadingClusters] = useState(false);
  // Several branches have a latest report: the user picks one, it is never guessed.
  const [branches, setBranches] = useState<ClusterBranch[] | null>(null);
  const [branchPick, setBranchPick] = useState(0);
  const loadBranch = async (branch: string | null) => {
    const report = await client.latestClusters(branch);
    if (live.current) {
      setBranches(null);
      onClusters?.(report, branch);
    }
  };
  const openClusters = async () => {
    if (!onClusters) return;
    setError("");
    setLoadingClusters(true);
    try {
      if (branches !== null) {
        const pick = branches[branchPick];
        if (pick) await loadBranch(pick.branch);
        return;
      }
      const heads = await client.clusterBranches();
      if (!live.current) return;
      if (heads.length === 0) {
        setError("No cluster report has been stored yet: run uv run waveroot cluster ARTIFACTS_DIR first.");
      } else if (heads.length === 1) {
        await loadBranch(heads[0]!.branch);
      } else {
        setBranchPick(0);
        setBranches(heads);
      }
    } catch (err) {
      if (live.current) setError(err instanceof ApiError ? err.message : `Unexpected error: ${String(err)}`);
    } finally {
      if (live.current) setLoadingClusters(false);
    }
  };

  const active = job !== null && !TERMINAL.includes(job.state);
  const selected = service.kind === "online" ? service.cases.find((c) => c.case_id === caseId) : undefined;

  return (
    <section className="run-panel" aria-label="Run an analysis" data-testid="run-panel">
      {service.kind === "checking" && <p role="status" data-testid="service-checking">Checking for the local analysis service…</p>}
      {service.kind === "offline" && compact && (
        // A report is open: one line, so the evidence stays on the first screen.
        <div role="status" className="service-compact" data-testid="service-offline" title={service.message}>
          <strong>Analysis service offline.</strong> To run analyses, start it with <code>{SERVE_COMMAND}</code>.{" "}
          <button type="button" onClick={() => void connect()} data-testid="service-retry">Try again</button>
        </div>
      )}
      {service.kind === "offline" && !compact && (
        <div role="alert" data-testid="service-offline">
          <strong>Analysis service not available.</strong> {service.message}{" "}
          <span>Start it with <code>{SERVE_COMMAND}</code>. Saved reports still open without it.</span>{" "}
          <button type="button" onClick={() => void connect()} data-testid="service-retry">Try again</button>
        </div>
      )}
      {service.kind === "unauthorized" && (
        <div role="alert" data-testid="service-unauthorized">
          <strong>Analysis service needs its access token.</strong>{" "}
          <span>Open this page with the <code>?api=...#token=...</code> link that <code>serve</code> prints;
          the token is new each time the service starts. Saved reports still open without it.</span>{" "}
          <button type="button" onClick={() => void connect()} data-testid="service-retry">Try again</button>
        </div>
      )}
      {service.kind === "online" && (
        <div className="run-controls">
          <label className="select"><span>Benchmark</span>
            <select value={caseId} disabled={active || submitting} data-testid="run-case"
              onChange={(e) => {
                setCaseId(e.target.value);
                setSchedule(service.cases.find((c) => c.case_id === e.target.value)?.schedules[0] ?? "");
              }}>
              {service.cases.map((c) => <option key={c.case_id} value={c.case_id}>{c.case_id}</option>)}
            </select>
          </label>
          <label className="select"><span>Variant</span>
            <select value={variant} disabled={active || submitting} data-testid="run-variant"
              onChange={(e) => setVariant(e.target.value as "correct" | "mutant")}>
              <option value="mutant">mutant (injected bug)</option><option value="correct">correct (original design)</option>
            </select>
          </label>
          <label className="select"><span>Schedule</span>
            <select value={schedule} disabled={active || submitting} data-testid="run-schedule" onChange={(e) => setSchedule(e.target.value)}>
              {(selected?.schedules ?? []).map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          </label>
          <label className="select"><span>Comparison</span>
            <select value={comparison} disabled={active || submitting} data-testid="run-comparison"
              onChange={(e) => setComparison(e.target.value as "track-a" | "self-check")}>
              <option value="track-a">Track A waveform engine</option>
              <option value="self-check">Benchmark self-check</option>
            </select>
          </label>
          <button type="button" className="primary" disabled={active || submitting || !caseId || !schedule} onClick={() => void run()} data-testid="run-start">
            {submitting ? "Submitting…" : "Run analysis"}
          </button>
          <button type="button" disabled={!active || job?.state === "cancelling"} onClick={() => void cancel()} data-testid="run-cancel">
            Cancel
          </button>
          {onClusters && branches !== null && (
            <label className="select"><span>Cluster report of</span>
              <select value={branchPick} onChange={(e) => setBranchPick(Number(e.target.value))} data-testid="cluster-branch">
                {branches.map((b, i) => (
                  <option key={b.branch ?? ""} value={i}>
                    {b.branch ?? "(no branch)"} · {b.created_at_utc}
                  </option>
                ))}
              </select>
            </label>
          )}
          {onClusters && (
            <button type="button" disabled={loadingClusters} onClick={() => void openClusters()} data-testid="open-clusters"
              title="The report the last waveroot cluster run stored for a branch">
              {loadingClusters ? "Loading…" : branches !== null ? "Open" : "Open latest cluster report"}
            </button>
          )}
          {job && (
            <span role="status" data-testid="run-state">
              {job.case_id} {job.variant}/{job.schedule}: {job.state}
            </span>
          )}
        </div>
      )}
      {error && <p className="run-error" role="alert" data-testid="run-error">{error}</p>}
    </section>
  );
}
