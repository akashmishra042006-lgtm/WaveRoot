// Phase 3 cluster report (cluster schema 1, spec §18; src/cluster/contracts.py).
//
// The viewer renders nothing it has not validated. These checks mirror the
// Python contract: unknown and missing fields are rejected, counts must add
// up, collections must be sorted and unique, and every member must fit its
// cluster. The one check not repeated here is the SHA-256 recomputation of
// signature_id, which the Python model performs when the report is written;
// the viewer checks only that each id has the right shape.

import type { CandidateAssertion, Provenance } from "./types";
import { array, count, fail, object, oneOf, parseTime, str, ValidationError } from "./validate";

export const CLUSTER_SCHEMA = 1;

export const DRIFT_STATUSES = ["new", "persistent", "flaky", "resolved", "unknown"] as const;
export const MEMBER_STATUSES = ["localized", "unlocalized", "compile_error", "timeout"] as const;
export const SIGNATURE_KINDS = ["root_cause", "unlocalized", "compile_error", "timeout"] as const;
const ARCHETYPES = [
  "x_propagation", "handshake_drop", "counter_or_ptr_wrap", "arithmetic_overflow", "control_branch", "unknown",
] as const;
const ANCHOR_SOURCES = ["cocotb_hook", "sim_log_sva", "sim_log_error", "golden_diff", "manual_cli"] as const;

export type DriftStatus = (typeof DRIFT_STATUSES)[number];
export type MemberStatus = (typeof MEMBER_STATUSES)[number];
export type SignatureKind = (typeof SIGNATURE_KINDS)[number];

const KIND_FOR_STATUS: Record<MemberStatus, SignatureKind> = {
  localized: "root_cause", unlocalized: "unlocalized", compile_error: "compile_error", timeout: "timeout",
};

export interface NormalizedCone {
  rtl_file: string;
  line_start: number;
  line_end: number;
  module_name: string;
  signal_stem: string;
  statement_text: string;
  statement_occurrence: number;
  active_predicates: { line: number; text: string }[];
  archetype: string;
}

export interface RootCauseSignature {
  kind: SignatureKind;
  signature_id: string;
  normalized_cone: NormalizedCone | null;
  fallback_key: string | null;
  human_label: string;
}

export interface ClusterMember {
  test_name: string;
  artifact_path: string;
  anchor_source: string | null;
  fail_time_ps: bigint | null;
  status: MemberStatus;
  signature_id: string;
  top_suspect_file: string | null;
  top_suspect_line: number | null;
  detail: string | null;
}

export interface FailureCluster {
  signature: RootCauseSignature;
  blast_radius: number;
  affected_modules: string[];
  drift_status: DriftStatus;
  first_seen_commit: string | null;
  representative_member: ClusterMember;
  representative_report_path: string | null;
  members: ClusterMember[];
  merged_signature_ids: string[];
  /** Spec §18.3.6: other clusters whose cone drives the same register (a display link, never a merge). */
  same_register_as: string[];
  suggested_sva: CandidateAssertion | null;
}

export interface ResolvedSignature {
  signature_id: string;
  kind: SignatureKind;
  human_label: string;
  signature: RootCauseSignature | null;
  last_seen_commit: string | null;
  last_blast_radius: number;
}

export interface ClusterReport {
  provenance: Provenance;
  run_id: string;
  commit_sha: string | null;
  branch: string | null;
  created_at_utc: string;
  scanned_artifacts: number;
  total_artifacts: number;
  localized_count: number;
  unlocalized_count: number;
  compile_error_count: number;
  timeout_count: number;
  clusters: FailureCluster[];
  resolved: ResolvedSignature[];
}

// ------------------------------------------------------------------ fields

function nullable<T>(value: unknown, parse: (v: unknown) => T): T | null {
  return value === null || value === undefined ? null : parse(value);
}

function pattern(value: unknown, re: RegExp, where: string, what: string): string {
  const s = str(value, where);
  if (!re.test(s)) fail(where, `expected ${what}`);
  return s;
}

const signatureId = (v: unknown, w: string) => pattern(v, /^[0-9a-f]{16}$/, w, "a 16-digit lowercase hex signature id");
const commitSha = (v: unknown, w: string) => pattern(v, /^[0-9a-f]{7,64}$/, w, "a lowercase hex commit sha");
const moduleName = (v: unknown, w: string) => pattern(v, /^[A-Za-z_][A-Za-z0-9_$]*$/, w, "a module name");
const identifier = (v: unknown, w: string) => pattern(v, /^[A-Za-z0-9_.:-]+$/, w, "an identifier");
const signalPath = (v: unknown, w: string) =>
  pattern(v, /^[A-Za-z_][A-Za-z0-9_$]*(\[\d+\])*(\.[A-Za-z_][A-Za-z0-9_$]*(\[\d+\])*)*$/, w, "a dotted signal path");

function relPath(value: unknown, where: string): string {
  const s = str(value, where);
  if (s.startsWith("/") || s.includes("\\") || s.includes(":") || s.split("/").some((p) => p === "" || p === "." || p === "..")) {
    fail(where, "expected a normalized relative POSIX path");
  }
  return s;
}

function utc(value: unknown, where: string): string {
  const s = pattern(value, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$/, where, "an ISO 8601 UTC timestamp ending in Z");
  const [y, mo, d] = s.slice(0, 10).split("-").map(Number) as [number, number, number];
  const date = new Date(Date.UTC(y, mo - 1, d));
  if (date.getUTCMonth() !== mo - 1 || date.getUTCDate() !== d || Number(s.slice(11, 13)) > 23 ||
      Number(s.slice(14, 16)) > 59 || Number(s.slice(17, 19)) > 59) {
    fail(where, "not a real date and time");
  }
  return s;
}

/** Normalized source text (comments removed, whitespace collapsed), as hashed. */
function sourceText(value: unknown, where: string): string {
  const s = str(value, where);
  const normalized = s.replace(/\/\*[\s\S]*?\*\//g, " ").replace(/\/\/[^\n]*/g, " ").split(/\s+/).filter(Boolean).join(" ");
  if (normalized !== s) fail(where, "source text must be normalized (comments removed, whitespace collapsed)");
  return s;
}

function sortedUnique<T>(values: readonly T[], where: string, key: (v: T) => string | number = (v) => String(v)): void {
  for (let i = 1; i < values.length; i++) {
    const a = key(values[i - 1] as T);
    const b = key(values[i] as T);
    if (!(a < b)) fail(where, "must be sorted and unique");
  }
}

function list<T>(value: unknown, where: string, parse: (v: unknown, w: string) => T, required = true): T[] {
  if (value === undefined && !required) return [];
  return array(value, where).map((v, i) => parse(v, `${where}[${i}]`));
}

// ------------------------------------------------------------------ models

function cone(value: unknown, where: string): NormalizedCone {
  const o = object(value, where, [
    "rtl_file", "line_start", "line_end", "module_name", "signal_stem", "statement_text", "statement_occurrence", "archetype",
  ], ["active_predicates"]);
  const c: NormalizedCone = {
    rtl_file: relPath(o.rtl_file, `${where}.rtl_file`),
    line_start: count(o.line_start, `${where}.line_start`, 1),
    line_end: count(o.line_end, `${where}.line_end`, 1),
    module_name: moduleName(o.module_name, `${where}.module_name`),
    signal_stem: signalPath(o.signal_stem, `${where}.signal_stem`),
    statement_text: sourceText(o.statement_text, `${where}.statement_text`),
    statement_occurrence: count(o.statement_occurrence, `${where}.statement_occurrence`),
    active_predicates: list(o.active_predicates, `${where}.active_predicates`, (v, w) => {
      const p = object(v, w, ["line", "text"]);
      return { line: count(p.line, `${w}.line`, 1), text: sourceText(p.text, `${w}.text`) };
    }, false),
    archetype: oneOf(o.archetype, ARCHETYPES, `${where}.archetype`),
  };
  if (c.line_end < c.line_start) fail(where, "line_end must not precede line_start");
  sortedUnique(c.active_predicates, `${where}.active_predicates (by line)`, (p) => p.line);
  return c;
}

function signature(value: unknown, where: string): RootCauseSignature {
  const o = object(value, where, ["schema_version", "kind", "signature_id", "human_label"], ["normalized_cone", "fallback_key"]);
  if (o.schema_version !== CLUSTER_SCHEMA) fail(where, `unsupported cluster schema_version ${JSON.stringify(o.schema_version)}`);
  const s: RootCauseSignature = {
    kind: oneOf(o.kind, SIGNATURE_KINDS, `${where}.kind`),
    signature_id: signatureId(o.signature_id, `${where}.signature_id`),
    normalized_cone: nullable(o.normalized_cone, (v) => cone(v, `${where}.normalized_cone`)),
    fallback_key: nullable(o.fallback_key, (v) => identifier(v, `${where}.fallback_key`)),
    human_label: str(o.human_label, `${where}.human_label`),
  };
  if (s.kind === "root_cause") {
    if (!s.normalized_cone) fail(where, "a root_cause signature requires a normalized_cone");
    if (s.fallback_key !== null) fail(where, "a root_cause signature carries no fallback_key");
  } else if (s.normalized_cone) {
    fail(where, `a ${s.kind} bucket carries no normalized_cone`);
  }
  return s;
}

function member(value: unknown, where: string): ClusterMember {
  const o = object(value, where, ["test_name", "artifact_path", "anchor_source", "fail_time_ps", "status", "signature_id"],
    ["top_suspect_file", "top_suspect_line", "detail"]);
  const m: ClusterMember = {
    test_name: str(o.test_name, `${where}.test_name`),
    artifact_path: relPath(o.artifact_path, `${where}.artifact_path`),
    anchor_source: nullable(o.anchor_source, (v) => oneOf(v, ANCHOR_SOURCES, `${where}.anchor_source`)),
    fail_time_ps: nullable(o.fail_time_ps, (v) => parseTime(v, `${where}.fail_time_ps`)),
    status: oneOf(o.status, MEMBER_STATUSES, `${where}.status`),
    signature_id: signatureId(o.signature_id, `${where}.signature_id`),
    top_suspect_file: nullable(o.top_suspect_file, (v) => relPath(v, `${where}.top_suspect_file`)),
    top_suspect_line: nullable(o.top_suspect_line, (v) => count(v, `${where}.top_suspect_line`, 1)),
    detail: nullable(o.detail, (v) => str(v, `${where}.detail`)),
  };
  const suspect = [m.top_suspect_file !== null, m.top_suspect_line !== null];
  if (m.status === "localized") {
    if (!suspect[0] || !suspect[1]) fail(where, "a localized member names its top suspect file and line");
  } else {
    if (suspect[0] || suspect[1]) fail(where, `a ${m.status} member has no top suspect`);
    if (m.detail === null) fail(where, `a ${m.status} member must explain itself in detail`);
  }
  return m;
}

const memberKey = (m: ClusterMember) => `${m.test_name}\u0000${m.artifact_path}`;

function sameMember(a: ClusterMember, b: ClusterMember): boolean {
  return memberKey(a) === memberKey(b) && a.anchor_source === b.anchor_source && a.fail_time_ps === b.fail_time_ps &&
    a.status === b.status && a.signature_id === b.signature_id && a.top_suspect_file === b.top_suspect_file &&
    a.top_suspect_line === b.top_suspect_line && a.detail === b.detail;
}

function candidate(value: unknown, where: string): CandidateAssertion {
  const o = object(value, where, ["id", "text", "validation"], ["tool"]);
  const a: CandidateAssertion = {
    id: str(o.id, `${where}.id`),
    text: str(o.text, `${where}.text`),
    validation: oneOf(o.validation, ["candidate", "validated", "failed", "unsupported"] as const, `${where}.validation`),
    tool: nullable(o.tool, (v) => str(v, `${where}.tool`)),
  };
  if ((a.validation === "validated" || a.validation === "failed") && !a.tool) {
    fail(where, "a validated or failed assertion must name its tool");
  }
  return a;
}

function cluster(value: unknown, where: string): FailureCluster {
  const o = object(value, where, ["signature", "blast_radius", "drift_status", "representative_member", "members"],
    ["affected_modules", "first_seen_commit", "representative_report_path", "merged_signature_ids", "same_register_as", "suggested_sva"]);
  const c: FailureCluster = {
    signature: signature(o.signature, `${where}.signature`),
    blast_radius: count(o.blast_radius, `${where}.blast_radius`, 1),
    affected_modules: list(o.affected_modules, `${where}.affected_modules`, moduleName, false),
    drift_status: oneOf(o.drift_status, DRIFT_STATUSES, `${where}.drift_status`),
    first_seen_commit: nullable(o.first_seen_commit, (v) => commitSha(v, `${where}.first_seen_commit`)),
    representative_member: member(o.representative_member, `${where}.representative_member`),
    representative_report_path: nullable(o.representative_report_path, (v) => relPath(v, `${where}.representative_report_path`)),
    members: list(o.members, `${where}.members`, member),
    merged_signature_ids: list(o.merged_signature_ids, `${where}.merged_signature_ids`, signatureId, false),
    same_register_as: list(o.same_register_as, `${where}.same_register_as`, signatureId, false),
    suggested_sva: nullable(o.suggested_sva, (v) => candidate(v, `${where}.suggested_sva`)),
  };
  const sig = c.signature;
  if (c.blast_radius !== c.members.length) fail(where, "blast_radius must equal the number of members");
  if (c.drift_status === "resolved") fail(where, "a resolved signature is listed in resolved, not as a cluster");
  sortedUnique(c.affected_modules, `${where}.affected_modules`);
  sortedUnique(c.members, `${where}.members (by test_name, artifact_path)`, memberKey);
  sortedUnique(c.merged_signature_ids, `${where}.merged_signature_ids`);
  sortedUnique(c.same_register_as, `${where}.same_register_as`);
  if (c.same_register_as.length > 0 && sig.kind !== "root_cause") fail(where, "only root_cause clusters drive a register");
  for (const m of c.members) {
    if (KIND_FOR_STATUS[m.status] !== sig.kind) fail(where, `a ${m.status} member cannot join a ${sig.kind} cluster`);
  }
  const merged = [...new Set(c.members.map((m) => m.signature_id))].filter((id) => id !== sig.signature_id).sort();
  if (merged.join() !== c.merged_signature_ids.join()) {
    fail(where, "merged_signature_ids must list exactly the members' other signature ids");
  }
  if (merged.length > 0 && sig.kind !== "root_cause") fail(where, "fallback buckets are never merged");
  if (!c.members.some((m) => sameMember(m, c.representative_member))) {
    fail(where, "representative_member must be one of the members");
  }
  if (c.representative_member.signature_id !== sig.signature_id) {
    fail(where, "the representative carries the cluster's own signature, not a merged one");
  }
  const cn = sig.normalized_cone;
  if (cn) {
    // Only the file is checked, not the line span: line numbers are not part
    // of the identity (spec §18.2.3), so one batch may hold the same bug
    // before and after a line shift, at different lines.
    for (const m of c.members) {
      if (m.signature_id === sig.signature_id && !(m.top_suspect_file === cn.rtl_file && m.top_suspect_line !== null)) {
        fail(where, "a member with the cluster's signature has its top suspect in the cone's file");
      }
    }
    if (c.representative_report_path === null) fail(where, "a root_cause cluster links its representative report");
    if (c.affected_modules.length === 0) fail(where, "a root_cause cluster names its affected modules");
  }
  if (c.drift_status === "unknown" && c.first_seen_commit !== null) {
    fail(where, "an unknown-drift cluster has no history, so no first_seen_commit");
  }
  return c;
}

function resolvedEntry(value: unknown, where: string): ResolvedSignature {
  const o = object(value, where, ["signature_id", "kind", "human_label", "last_blast_radius"], ["signature", "last_seen_commit"]);
  const r: ResolvedSignature = {
    signature_id: signatureId(o.signature_id, `${where}.signature_id`),
    kind: oneOf(o.kind, SIGNATURE_KINDS, `${where}.kind`),
    human_label: str(o.human_label, `${where}.human_label`),
    signature: nullable(o.signature, (v) => signature(v, `${where}.signature`)),
    last_seen_commit: nullable(o.last_seen_commit, (v) => commitSha(v, `${where}.last_seen_commit`)),
    last_blast_radius: count(o.last_blast_radius, `${where}.last_blast_radius`, 1),
  };
  const s = r.signature;
  if (s && (s.signature_id !== r.signature_id || s.kind !== r.kind || s.human_label !== r.human_label)) {
    fail(where, "signature_id, kind and human_label must match its signature");
  }
  return r;
}

/** True when the object has the shape of a cluster report (not yet validated). */
export function looksLikeClusterReport(value: unknown): boolean {
  return typeof value === "object" && value !== null && !Array.isArray(value) &&
    "clusters" in value && "scanned_artifacts" in value;
}

/** Validate a ClusterReport. Throws ValidationError. */
export function parseClusterReport(value: unknown, where = "cluster report"): ClusterReport {
  const o = object(value, where, [
    "schema_version", "provenance", "run_id", "commit_sha", "created_at_utc", "scanned_artifacts", "total_artifacts",
    "localized_count", "unlocalized_count", "compile_error_count", "timeout_count",
  ], ["branch", "clusters", "resolved"]);
  if (o.schema_version !== CLUSTER_SCHEMA) {
    throw new ValidationError(
      `${where}: unsupported cluster schema_version ${JSON.stringify(o.schema_version)}. ` +
        `This viewer reads cluster schema ${CLUSTER_SCHEMA}; open the report with a matching WaveRoot version.`,
    );
  }
  const po = object(o.provenance, `${where}.provenance`, ["kind", "note"], ["case_id"]);
  const report: ClusterReport = {
    provenance: {
      kind: oneOf(po.kind, ["analysis", "synthetic_fixture"] as const, `${where}.provenance.kind`),
      case_id: nullable(po.case_id, (v) => identifier(v, `${where}.provenance.case_id`)),
      note: str(po.note, `${where}.provenance.note`),
    },
    run_id: identifier(o.run_id, `${where}.run_id`),
    commit_sha: nullable(o.commit_sha, (v) => commitSha(v, `${where}.commit_sha`)),
    branch: nullable(o.branch, (v) => str(v, `${where}.branch`)),
    created_at_utc: utc(o.created_at_utc, `${where}.created_at_utc`),
    scanned_artifacts: count(o.scanned_artifacts, `${where}.scanned_artifacts`),
    total_artifacts: count(o.total_artifacts, `${where}.total_artifacts`),
    localized_count: count(o.localized_count, `${where}.localized_count`),
    unlocalized_count: count(o.unlocalized_count, `${where}.unlocalized_count`),
    compile_error_count: count(o.compile_error_count, `${where}.compile_error_count`),
    timeout_count: count(o.timeout_count, `${where}.timeout_count`),
    clusters: list(o.clusters, `${where}.clusters`, cluster, false),
    resolved: list(o.resolved, `${where}.resolved`, resolvedEntry, false),
  };
  const members = report.clusters.flatMap((c) => c.members);
  const tally: Record<MemberStatus, number> = { localized: 0, unlocalized: 0, compile_error: 0, timeout: 0 };
  for (const m of members) tally[m.status] += 1;
  if (tally.localized !== report.localized_count || tally.unlocalized !== report.unlocalized_count ||
      tally.compile_error !== report.compile_error_count || tally.timeout !== report.timeout_count) {
    fail(where, "per-status counts must match the members");
  }
  if (report.total_artifacts !== members.length) fail(where, "total_artifacts must equal the number of members");
  if (report.scanned_artifacts < report.total_artifacts) fail(where, "scanned_artifacts must be at least total_artifacts");
  if (new Set(members.map(memberKey)).size !== members.length) fail(where, "an artifact belongs to exactly one cluster");
  for (let i = 1; i < report.clusters.length; i++) {
    const a = report.clusters[i - 1] as FailureCluster;
    const b = report.clusters[i] as FailureCluster;
    if (!(a.blast_radius > b.blast_radius ||
          (a.blast_radius === b.blast_radius && a.signature.signature_id < b.signature.signature_id))) {
      fail(`${where}.clusters`, "must be sorted by blast_radius descending, then signature_id ascending");
    }
  }
  sortedUnique(report.resolved, `${where}.resolved`, (r) => r.signature_id);
  const owned = new Set<string>();
  for (const c of report.clusters) {
    for (const id of [c.signature.signature_id, ...c.merged_signature_ids]) {
      if (owned.has(id)) fail(where, "a signature id belongs to exactly one cluster");
      owned.add(id);
    }
    if (c.drift_status === "new" && report.commit_sha !== null &&
        c.first_seen_commit !== null && c.first_seen_commit !== report.commit_sha) {
      fail(where, "a new cluster is first seen at this report's commit");
    }
  }
  if (report.resolved.some((r) => owned.has(r.signature_id))) {
    fail(where, "a resolved signature cannot also be a current cluster");
  }
  // Spec §18.3.6, as NormalizedCone.driver_key(): file, module, signal, archetype.
  const drivers = new Map<string, string>();
  for (const c of report.clusters) {
    const cn = c.signature.normalized_cone;
    if (cn) drivers.set(c.signature.signature_id, JSON.stringify([cn.rtl_file, cn.module_name, cn.signal_stem, cn.archetype]));
  }
  for (const c of report.clusters) {
    const own = c.signature.signature_id;
    const expected = [...drivers].filter(([id, key]) => id !== own && key === drivers.get(own)).map(([id]) => id).sort();
    if (expected.join() !== c.same_register_as.join()) {
      fail(where, "same_register_as must list exactly the other clusters that drive the same register");
    }
  }
  return report;
}
