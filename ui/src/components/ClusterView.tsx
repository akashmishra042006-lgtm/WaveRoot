// Phase 3 cluster report: failing regression runs grouped by root cause (spec §18).
//
// The ranked table lists RTL root causes; runs that were not localized are
// shown apart, never as a root cause. A suggested assertion is labeled as a
// candidate unless the report says a tool validated it. Opening a cluster's
// representative report loads it into the single-failure debugger.
//
// Clusters whose cones drive the same register link to each other (spec
// §18.3.6). The link is shown, never merged: it may be one bug that Track B
// ranked differently by seed, or two bugs in one register.

import { Fragment, useEffect, useState } from "react";
import type { ClusterMember, ClusterReport, DriftStatus, FailureCluster, SignatureKind } from "../model/cluster";
import { formatTime } from "../model/values";

// The store's rules (spec §18.4.3). A run "clears" a failure when every test that
// failed with it was run and passed; a test that was not run clears nothing.
const DRIFT: Record<DriftStatus, { label: string; title: string }> = {
  new: { label: "New", title: "Not seen in the earlier runs it was compared with" },
  persistent: { label: "Persistent", title: "Failed in an earlier run, and no later run has cleared it" },
  flaky: { label: "Flaky", title: "Failed in an earlier run, was cleared by a later one, and fails again" },
  resolved: { label: "Resolved", title: "Failed in an earlier run; every test that failed with it passes now" },
  unknown: { label: "No history", title: "No earlier run was consulted" },
};

const BUCKET_LABELS: Record<SignatureKind, string> = {
  root_cause: "Root cause",
  unlocalized: "Not localized",
  compile_error: "Build failed",
  timeout: "Analysis timed out",
};

const VALIDATION_TEXT = {
  candidate: "Candidate, not validated",
  validated: "Validated",
  failed: "Failed validation",
  unsupported: "Validation unsupported",
} as const;

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

function DriftPill({ status }: { status: DriftStatus }) {
  const d = DRIFT[status];
  return <span className={`badge drift drift-${status}`} title={d.title} data-testid="drift">{d.label}</span>;
}

function suspectText(m: ClusterMember): string | null {
  return m.top_suspect_file !== null && m.top_suspect_line !== null ? `${m.top_suspect_file}:${m.top_suspect_line}` : null;
}

function Members({ cluster }: { cluster: FailureCluster }) {
  const own = cluster.signature.signature_id;
  const localized = cluster.signature.kind === "root_cause";
  return (
    <div className="table-scroll">
      <table className="cluster-members" data-testid="members">
        <caption className="sr-only">Runs in this cluster</caption>
        <thead>
          <tr>
            <th scope="col">Test</th>
            <th scope="col">Artifact</th>
            <th scope="col">First failure</th>
            <th scope="col">{localized ? "Top suspect" : "Detail"}</th>
            {localized && <th scope="col">Signature</th>}
          </tr>
        </thead>
        <tbody>
          {cluster.members.map((m) => {
            const isRep = m.test_name === cluster.representative_member.test_name &&
              m.artifact_path === cluster.representative_member.artifact_path;
            return (
              <tr key={`${m.test_name}/${m.artifact_path}`} data-testid="member">
                <td>{m.test_name}{isRep && <span className="badge rep" title="The run this cluster links to">representative</span>}</td>
                <td><code>{m.artifact_path}</code></td>
                <td>{m.fail_time_ps === null ? <span className="muted">not recorded</span> : formatTime(m.fail_time_ps)}</td>
                <td>{localized ? <code>{suspectText(m)}</code> : m.detail}</td>
                {localized && (
                  <td>
                    <code>{m.signature_id}</code>
                    {m.signature_id !== own && (
                      <span className="badge merged" data-testid="merged" title="A near-duplicate signature merged into this cluster">merged</span>
                    )}
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

type Ranked = { rank: number; cluster: FailureCluster };

function SameRegister({ others, onOpen }: { others: Ranked[]; onOpen: (id: string) => void }) {
  return (
    <div data-testid="same-register">
      <dt>Same register</dt>
      <dd>
        <ul className="same-register">
          {others.map(({ rank, cluster }) => (
            <li key={cluster.signature.signature_id}>
              <button type="button" onClick={() => onOpen(cluster.signature.signature_id)}
                data-testid="same-register-link">
                #{rank} {cluster.signature.human_label}
              </button>{" "}
              <span className="meta">{plural(cluster.blast_radius, "run")} · <code>{cluster.signature.signature_id}</code></span>
            </li>
          ))}
        </ul>
        <span className="muted">
          Not merged: this may be one bug ranked at different lines in different runs, or {others.length === 1 ? "two bugs" : "several bugs"} in one register.
        </span>
      </dd>
    </div>
  );
}

function CauseDetail({ cluster, others, onOpen, onInspect, live }: {
  cluster: FailureCluster;
  others: Ranked[];
  onOpen: (id: string) => void;
  onInspect: (c: FailureCluster) => void;
  live: boolean;
}) {
  const cone = cluster.signature.normalized_cone;
  const sva = cluster.suggested_sva;
  // Line numbers are not part of a signature (spec §18.2.3): after a line shift,
  // members of this signature can point outside the representative's span.
  const otherLines = cone
    ? [...new Set(cluster.members
        .filter((m) => m.signature_id === cluster.signature.signature_id && m.top_suspect_line !== null &&
          (m.top_suspect_line < cone.line_start || m.top_suspect_line > cone.line_end))
        .map((m) => m.top_suspect_line as number))].sort((a, b) => a - b)
    : [];
  return (
    <div className="cause-detail" data-testid="cause-detail">
      {cone && (
        <dl className="cause-fields">
          <div><dt>Statement</dt><dd><code data-testid="cone-statement">{cone.statement_text}</code></dd></div>
          <div><dt>Where</dt><dd><code>{cone.rtl_file}:{cone.line_start}{cone.line_end !== cone.line_start ? `-${cone.line_end}` : ""}</code> in <code>{cone.module_name}</code>
            {otherLines.length > 0 && (
              <span className="muted where-note" data-testid="where-other-lines">
                These are the representative run&apos;s lines. Some runs point at line{otherLines.length > 1 ? "s" : ""} {otherLines.join(", ")}: line numbers can shift between commits without changing the cause.
              </span>
            )}
          </dd></div>
          <div><dt>Drives</dt><dd><code>{cone.signal_stem}</code></dd></div>
          {others.length > 0 && <SameRegister others={others} onOpen={onOpen} />}
          {cone.active_predicates.length > 0 && (
            <div><dt>Under</dt><dd>{cone.active_predicates.map((p) => <code key={p.line} className="pred">{p.text}</code>)}</dd></div>
          )}
          <div><dt>Class</dt><dd>{cone.archetype.replaceAll("_", " ")}</dd></div>
          <div><dt>Modules</dt><dd>{cluster.affected_modules.join(", ")}</dd></div>
          <div><dt>First seen</dt><dd>{cluster.first_seen_commit ? <code>{cluster.first_seen_commit}</code> : <span className="muted">{cluster.drift_status === "unknown" ? "no history" : "commit not recorded"}</span>}</dd></div>
        </dl>
      )}
      {sva && (
        <div className="cluster-sva" data-testid="cluster-sva">
          <span className={`badge sva-${sva.validation}`} data-testid="sva-validation">
            {VALIDATION_TEXT[sva.validation]}{sva.tool ? ` (${sva.tool})` : ""}
          </span>
          <pre><code>{sva.text}</code></pre>
        </div>
      )}
      <Members cluster={cluster} />
      {cluster.representative_report_path && (
        <p className="inspect">
          <button type="button" className="primary" onClick={() => onInspect(cluster)} data-testid="inspect">
            Inspect the representative run…
          </button>{" "}
          {live ? (
            <span className="muted">Loads <code>{cluster.representative_report_path}</code> from the local service.</span>
          ) : (
            <span className="muted">Open <code>{cluster.representative_report_path}</code> from the artifacts directory.</span>
          )}
        </p>
      )}
    </div>
  );
}

function Kpi({ value, label, tone, testId }: { value: string; label: string; tone?: string; testId: string }) {
  return (
    <div className={`kpi${tone ? ` kpi-${tone}` : ""}`} data-testid={testId}>
      <span className="kpi-value">{value}</span>
      <span className="kpi-label">{label}</span>
    </div>
  );
}

export function ClusterView({ report, onInspect, live = false }: {
  report: ClusterReport;
  onInspect: (c: FailureCluster) => void;
  /** The report came from the local service, which also serves representatives. */
  live?: boolean;
}) {
  const [open, setOpen] = useState<string | null>(null);
  const causes = report.clusters.filter((c) => c.signature.kind === "root_cause");
  const buckets = report.clusters.filter((c) => c.signature.kind !== "root_cause");
  const fresh = causes.filter((c) => c.drift_status === "new");
  const freshRuns = fresh.reduce((n, c) => n + c.blast_radius, 0);
  const notLocalized = report.total_artifacts - report.localized_count;
  const widest = Math.max(1, ...causes.map((c) => c.blast_radius));
  const toggle = (id: string) => setOpen((cur) => (cur === id ? null : id));
  const rankOf = new Map(causes.map((c, i) => [c.signature.signature_id, { rank: i + 1, cluster: c }]));
  const linked = (c: FailureCluster): Ranked[] =>
    c.same_register_as.map((id) => rankOf.get(id)).filter((r): r is Ranked => r !== undefined);
  // Following a same-register link collapses this cause and opens the other,
  // so focus moves to the other cause's toggle rather than being lost.
  const [focusId, setFocusId] = useState<string | null>(null);
  const follow = (id: string) => {
    setOpen(id);
    setFocusId(id);
  };
  useEffect(() => {
    if (focusId === null) return;
    document.getElementById(`cause-toggle-${focusId}`)?.focus();
    setFocusId(null);
  }, [focusId]);

  return (
    <section className="clusters" aria-labelledby="clusters-title" data-testid="cluster-view">
      <div className="clusters-head">
        <h1 id="clusters-title">Regression clusters</h1>
        <span className="meta" data-testid="cluster-run">
          run <code>{report.run_id}</code>
          {report.commit_sha && <> · commit <code>{report.commit_sha}</code></>}
          {report.branch && <> · {report.branch}</>}
          {" · "}{report.created_at_utc}
        </span>
        {report.provenance.kind === "synthetic_fixture" ? (
          <span className="badge sample" data-testid="sample-badge">Sample data · {report.provenance.case_id ?? "fixture"}</span>
        ) : (
          <span className="badge real">Cluster report</span>
        )}
      </div>
      {report.provenance.kind === "synthetic_fixture" && (
        <p className="fixture-note" data-testid="fixture-note">Sample data: {report.provenance.note}</p>
      )}

      {report.scanned_artifacts === 0 ? (
        <section className="outcome outcome-error" role="alert" data-testid="cluster-empty">
          <h2>No artifacts were scanned</h2>
          <p>The batch found nothing to analyze, so it says nothing about whether the regression passed. Check the artifacts path.</p>
        </section>
      ) : report.total_artifacts === 0 ? (
        <section className="outcome outcome-pass" data-testid="cluster-pass">
          <h2>No failing runs</h2>
          <p>0 of {report.scanned_artifacts} scanned runs failed.</p>
        </section>
      ) : (
        <div className="kpis" data-testid="kpis">
          <Kpi testId="kpi-failing" tone="fail" value={`${report.total_artifacts} of ${report.scanned_artifacts}`} label="scanned runs failed" />
          <Kpi testId="kpi-causes" value={String(causes.length)} label={causes.length === 1 ? "root cause" : "root causes"} />
          <Kpi testId="kpi-new" tone={fresh.length ? "fail" : undefined} value={String(fresh.length)}
            label={fresh.length ? `new since the last run (${plural(freshRuns, "run")})` : "new since the last run"} />
          <Kpi testId="kpi-unlocalized" tone={notLocalized ? "warn" : undefined} value={String(notLocalized)} label="runs not localized" />
        </div>
      )}

      {causes.length > 0 && (
        <section aria-labelledby="causes-title" className="panel">
          <h2 id="causes-title">Root causes, by number of failing runs</h2>
          <div className="table-scroll">
            <table className="causes" data-testid="causes">
              <caption className="sr-only">Root causes ranked by blast radius</caption>
              <thead>
                <tr>
                  <th scope="col">#</th>
                  <th scope="col">Cause</th>
                  <th scope="col">History</th>
                  <th scope="col">Runs</th>
                  <th scope="col">Top suspect</th>
                  <th scope="col"><span className="sr-only">Details</span></th>
                </tr>
              </thead>
              <tbody>
                {causes.map((c, i) => {
                  const id = c.signature.signature_id;
                  const expanded = open === id;
                  return (
                    <Fragment key={id}>
                      <tr data-testid="cause" className={expanded ? "selected" : undefined}>
                        <td>{i + 1}</td>
                        <td>
                          <span className="cause-label">{c.signature.human_label}</span>
                          <span className="meta"> <code title="Signature id">{id}</code>
                            {c.merged_signature_ids.length > 0 && ` · ${plural(c.merged_signature_ids.length, "near-duplicate")} merged`}
                            {c.same_register_as.length > 0 && (
                              <span data-testid="same-register-note" title="Drives the same register; shown, not merged">
                                {" · same register as "}{linked(c).map((r) => `#${r.rank}`).join(", ")}
                              </span>
                            )}</span>
                        </td>
                        <td><DriftPill status={c.drift_status} /></td>
                        <td>
                          <span className="blast" aria-hidden="true"><span style={{ width: `${(100 * c.blast_radius) / widest}%` }} /></span>
                          <span data-testid="blast">{plural(c.blast_radius, "run")}</span>
                        </td>
                        <td><code>{suspectText(c.representative_member)}</code></td>
                        <td>
                          <button type="button" id={`cause-toggle-${id}`} aria-expanded={expanded} aria-controls={`cause-${id}`}
                            onClick={() => toggle(id)} data-testid="cause-toggle">
                            {expanded ? "Hide" : "Details"}
                          </button>
                        </td>
                      </tr>
                      {expanded && (
                        <tr id={`cause-${id}`} className="cause-row">
                          <td colSpan={6}><CauseDetail cluster={c} others={linked(c)} onOpen={follow} onInspect={onInspect} live={live} /></td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {buckets.length > 0 && (
        <section aria-labelledby="buckets-title" className="panel outcome-limited" data-testid="buckets">
          <h2 id="buckets-title">Not localized ({plural(notLocalized, "run")})</h2>
          <p>These runs failed, but no root cause was found for them. They are not counted as root causes.</p>
          {buckets.map((c) => (
            <details key={c.signature.signature_id} data-testid="bucket">
              <summary>
                <strong>{BUCKET_LABELS[c.signature.kind]}</strong>
                {c.signature.human_label !== BUCKET_LABELS[c.signature.kind] && `: ${c.signature.human_label}`}
                {" · "}{plural(c.blast_radius, "run")}{" "}
                <DriftPill status={c.drift_status} />
              </summary>
              <Members cluster={c} />
            </details>
          ))}
        </section>
      )}

      {report.resolved.length > 0 && (
        <section aria-labelledby="resolved-title" className="panel" data-testid="resolved">
          <h2 id="resolved-title">Resolved since the last run</h2>
          <p>Each failed in an earlier run, and every test that failed with it passes now.</p>
          <ul>
            {report.resolved.map((r) => (
              <li key={r.signature_id} data-testid="resolved-item">
                <span className="badge drift drift-resolved">Resolved</span> {r.human_label}{" "}
                <span className="meta">
                  <code>{r.signature_id}</code> · {plural(r.last_blast_radius, "run")} last time
                  {r.last_seen_commit && <> at <code>{r.last_seen_commit}</code></>}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  );
}
