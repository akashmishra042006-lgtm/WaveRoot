import { ReactFlow, Background, Controls, MarkerType, Position, useReactFlow } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { memo, useEffect, useMemo, useState, type Dispatch } from "react";
import type { CausalEdge, CausalNode, Loaded } from "../model/types";
import { describeValue, shortName, type Radix } from "../model/values";
import type { Action, Selection } from "../state/selection";
import { Panel } from "./common";
import { Limits } from "./Evidence";
import { useTokens } from "../theme";

const GRAPH_TOKENS = ["edge-comb", "edge-seq", "edge-unknown", "graph-label-bg", "graph-grid"] as const;

/** Above this many nodes the diagram is not drawn; the list is windowed. */
export const GRAPH_DRAW_LIMIT = 400;
const LIST_LIMIT = 500;
const COL_W = 235;
const ROW_H = 86;
/** Node labels are 12 px at zoom 1; never zoom out so far that they drop below 11 px. */
export const MIN_ZOOM = 11 / 12;

interface Placed {
  node: CausalNode;
  x: number;
  y: number;
}

/** Columns by time (epoch, cycle, then before < settled): cause → effect
 * reads left to right. Deterministic: rows are ordered by node id. */
function layout(nodes: CausalNode[]): { placed: Map<string, Placed>; width: number; height: number } {
  const key = (n: CausalNode) => [n.observation.epoch, n.observation.cycle, n.observation.phase === "before" ? 0 : 1] as const;
  const columns = new Map<string, CausalNode[]>();
  for (const n of nodes) {
    const k = key(n).join(":");
    columns.set(k, [...(columns.get(k) ?? []), n]);
  }
  const ordered = [...columns.entries()].sort(([a], [b]) => {
    const pa = a.split(":").map(Number);
    const pb = b.split(":").map(Number);
    for (let i = 0; i < 3; i++) if ((pa[i] ?? 0) !== (pb[i] ?? 0)) return (pa[i] ?? 0) - (pb[i] ?? 0);
    return 0;
  });
  const placed = new Map<string, Placed>();
  let tallest = 0;
  ordered.forEach(([, column], ci) => {
    column.sort((a, b) => a.id.localeCompare(b.id));
    tallest = Math.max(tallest, column.length);
    column.forEach((node, ri) => placed.set(node.id, { node, x: 20 + ci * COL_W, y: 30 + ri * ROW_H }));
  });
  return { placed, width: 40 + ordered.length * COL_W, height: 50 + tallest * ROW_H };
}

/** The nodes the default view draws: the retained path from ``start`` to the
 * failure anchor, ``start``'s direct retained inputs (context), and both ends.
 * ``start`` is the selected node, or suspect #1 when the anchor itself (or
 * nothing) is selected, so the first view always joins a cause to the failure. */
export const PATH_DRAW_LIMIT = 25;

export function causalFocus(
  edges: readonly CausalEdge[], selected: string | null, anchor: string | null, topSuspect: string | null,
  limit = Infinity,
): { nodes: Set<string>; omitted: number } {
  const start = selected && selected !== anchor ? selected : topSuspect ?? selected ?? anchor;
  const focus = new Set<string>();
  if (start) focus.add(start);
  if (anchor) focus.add(anchor);
  if (!start) return { nodes: focus, omitted: 0 };
  // Linear in the number of edges: adjacency lists and one breadth-first pass each way.
  const into = new Map<string, string[]>();
  const out = new Map<string, string[]>();
  for (const e of edges) {
    if (e.branch !== "retained") continue;
    (into.get(e.target) ?? into.set(e.target, []).get(e.target)!).push(e.source);
    (out.get(e.source) ?? out.set(e.source, []).get(e.source)!).push(e.target);
  }
  for (const id of into.get(start) ?? []) focus.add(id);
  if (!anchor) return { nodes: focus, omitted: 0 };
  const walk = (from: string, next: Map<string, string[]>, allowed?: Set<string>) => {
    const queue = [from]; // breadth-first, so nearer nodes come first
    const seen = new Set<string>(queue);
    for (let i = 0; i < queue.length; i++) {
      for (const n of next.get(queue[i]!) ?? []) {
        if (!seen.has(n) && (!allowed || allowed.has(n))) { seen.add(n); queue.push(n); }
      }
    }
    return queue;
  };
  const reaches = new Set(walk(anchor, into));     // nodes with a retained path to the anchor
  if (!reaches.has(start)) return { nodes: focus, omitted: 0 };
  // From start, staying on paths to the anchor; a long path keeps the part nearest the start.
  const path = walk(start, out, reaches).filter((id) => id !== anchor);
  path.slice(0, limit).forEach((id) => focus.add(id));
  return { nodes: focus, omitted: Math.max(0, path.length - limit) };
}

export function Graph({ doc, sel, dispatch }: { doc: Loaded; sel: Selection; dispatch: Dispatch<Action> }) {
  const [view, setView] = useState<"path" | "full">("path");
  const report = doc.report;
  const nodes = report?.nodes ?? [];
  const allEdges = report?.edges ?? [];
  const pruned = allEdges.filter((e) => e.branch === "pruned").length;
  const edges = useMemo(
    () => (sel.showPruned ? allEdges : allEdges.filter((e) => e.branch !== "pruned")),
    [allEdges, sel.showPruned],
  );
  const suspectRank = useMemo(() => {
    const m = new Map<string, number>();
    for (const s of report?.suspects ?? []) if (!m.has(s.node_id) || (m.get(s.node_id) ?? 0) > s.rank) m.set(s.node_id, s.rank);
    return m;
  }, [report]);
  const anchorId = report?.anchor_node_id ?? null;
  const topSuspect = useMemo(
    () => [...(report?.suspects ?? [])].sort((a, b) => a.rank - b.rank)[0]?.node_id ?? null, [report]);
  const focus = useMemo(
    () => causalFocus(allEdges, sel.selectedNodeId, anchorId, topSuspect, PATH_DRAW_LIMIT),
    [allEdges, sel.selectedNodeId, anchorId, topSuspect]);
  const drawn = useMemo(() => (view === "path" ? nodes.filter((n) => focus.nodes.has(n.id)) : nodes), [view, nodes, focus]);
  const drawnEdges = useMemo(() => {
    if (view === "full") return edges;
    const ids = new Set(drawn.map((n) => n.id));
    return edges.filter((e) => ids.has(e.source) && ids.has(e.target));
  }, [view, edges, drawn]);
  const oversized = drawn.length > GRAPH_DRAW_LIMIT;
  const geometry = useMemo(() => (oversized ? null : layout(drawn)), [drawn, oversized]);

  return (
    <Panel
      title="Dependency graph"
      id="graph"
      actions={
        <>
          <div className="segmented" role="group" aria-label="Graph view">
            <button type="button" aria-pressed={view === "path"} onClick={() => setView("path")} data-testid="graph-view-path">
              Causal path
            </button>
            <button type="button" aria-pressed={view === "full"} onClick={() => setView("full")} data-testid="graph-view-full">
              Full graph ({nodes.length})
            </button>
          </div>
          <label className="toggle">
            <input type="checkbox" checked={sel.showPruned} onChange={() => dispatch({ type: "togglePruned" })} />
            Show pruned branches ({pruned})
          </label>
        </>
      }
    >
      <Limits doc={doc} />
      {nodes.length === 0 ? (
        <p className="empty" data-testid="graph-empty">No dependency graph in this report.</p>
      ) : (
        <>
          <p className="legend">
            Cause → effect, left to right by time. <span className="lg-solid">Solid</span>: combinational.{" "}
            <span className="lg-dashed">Dashed</span>: sequential (before → settled at one clock edge). Edge kind,
            role, and branch are also given in text below.
          </p>
          {view === "path" && drawn.length < nodes.length && (
            <p className="hint" data-testid="graph-path-note">
              Showing {drawn.length} of {nodes.length} nodes: the path from the selected node (or suspect #1) to the
              failure, and that node's direct inputs. Choose “Full graph”, or use the node list, for all of them.
              {focus.omitted > 0 && (
                <> The path is long: {focus.omitted} node{focus.omitted === 1 ? "" : "s"} between these and the
                  failure {focus.omitted === 1 ? "is" : "are"} not drawn.</>
              )}
            </p>
          )}
          {oversized || !geometry ? (
            <p className="warning" data-testid="graph-oversized">
              {nodes.length} nodes exceed the drawing limit of {GRAPH_DRAW_LIMIT}; use the node list.
            </p>
          ) : (
            <Diagram
              geometry={geometry}
              edges={drawnEdges}
              sel={sel}
              dispatch={dispatch}
              anchorId={anchorId}
              suspectRank={suspectRank}
            />
          )}
          <NodeList nodes={nodes} edges={edges} sel={sel} dispatch={dispatch} anchorId={report?.anchor_node_id ?? null} radix={sel.radix} />
        </>
      )}
    </Panel>
  );
}

function Diagram({
  geometry, edges, sel, dispatch, anchorId, suspectRank,
}: {
  geometry: NonNullable<ReturnType<typeof layout>>;
  edges: CausalEdge[];
  sel: Selection;
  dispatch: Dispatch<Action>;
  anchorId: string | null;
  suspectRank: Map<string, number>;
}) {
  const c = useTokens(GRAPH_TOKENS);
  const active = new Set<string>();
  if (sel.selectedNodeId) {
    active.add(sel.selectedNodeId);
    // Follow retained upstream evidence; a pruned arm is never an active path.
    let changed = true;
    while (changed) {
      changed = false;
      for (const edge of edges) if (edge.branch === "retained" && active.has(edge.target) && !active.has(edge.source)) {
        active.add(edge.source); changed = true;
      }
    }
  }
  // Retained downstream propagation is highlighted only if it reaches the
  // immutable failure anchor, rather than every fan-out of the selection.
  const toAnchor = new Set<string>(anchorId ? [anchorId] : []);
  let changed = true;
  while (changed) {
    changed = false;
    for (const e of edges) if (e.branch === "retained" && toAnchor.has(e.target) && !toAnchor.has(e.source)) {
      toAnchor.add(e.source); changed = true;
    }
  }
  const downstream = new Set<string>(sel.selectedNodeId ? [sel.selectedNodeId] : []);
  changed = true;
  while (changed) {
    changed = false;
    for (const e of edges) if (e.branch === "retained" && downstream.has(e.source) && toAnchor.has(e.target) && !downstream.has(e.target)) {
      downstream.add(e.target); active.add(e.target); changed = true;
    }
  }
  const nodes = [...geometry.placed.values()].map(({node, x, y}) => ({
    id: node.id, position: {x, y}, sourcePosition: Position.Right, targetPosition: Position.Left,
    selected: node.id === sel.selectedNodeId,
    className: `signal-node ${node.id === anchorId ? "failure-node" : ""} ${active.has(node.id) ? "active-node" : "muted-node"}`,
    data: {label: <div><div className="flex items-center justify-between gap-2"><strong>{shortName(node.signal_path)}</strong><span>{node.id === anchorId ? "FAIL" : suspectRank.has(node.id) ? `#${suspectRank.get(node.id)}` : ""}</span></div><div className="node-detail">C{node.observation.cycle} · {node.observation.phase} · {node.value?.bits ?? "n/o"}</div></div>},
    ariaLabel: `${node.signal_path}, cycle ${node.observation.cycle} ${node.observation.phase}`,
  }));
  const flowEdges = edges.map(e => {
    const sequential = e.edge_type === "sequential";
    const retained = e.branch === "retained";
    const color = e.branch === "unknown" ? c["edge-unknown"] : sequential ? c["edge-seq"] : c["edge-comb"];
    const source = geometry.placed.get(e.source)?.node;
    const target = geometry.placed.get(e.target)?.node;
    const delta = source && target ? target.observation.cycle - source.observation.cycle : 0;
    // Schema-1 sequential edges cross before → settled at the SAME edge.
    // Never falsely label these as a previous cycle.
    const label = e.branch === "unknown" ? "unknown control" : sequential ? (delta ? `−${delta} cycle` : "clock edge") : delta ? `−${delta} cycle · carry` : undefined;
    return {id:e.id, source:e.source, target:e.target, type:"smoothstep", label,
      className: `branch-${e.branch}`,
      style:{stroke:color, strokeWidth:active.has(e.source) && active.has(e.target) && retained ? 2.5 : 1.4, strokeDasharray:sequential ? "7 5" : undefined, opacity:e.branch === "pruned" ? 0.18 : 1},
      labelStyle:{fill:color,fontSize:10}, labelBgStyle:{fill:c["graph-label-bg"],fillOpacity:0.95},
      markerEnd:{type:MarkerType.ArrowClosed,color},
      ariaLabel:`${e.edge_type}, ${e.branch}. ${e.reason}`,
    };
  });
  // A small path needs less height than the full graph; labels never shrink below 11 px.
  const height = Math.max(180, Math.min(390, geometry.height + 40));
  return <div className="diagram" style={{height}} data-testid="flow-graph">
    <ReactFlow nodes={nodes} edges={flowEdges} onNodeClick={(_,node)=>dispatch({type:"selectNode",id:node.id})}
      nodesDraggable={false} nodesConnectable={false} fitView fitViewOptions={{padding:0.18, minZoom:MIN_ZOOM, maxZoom:1.25}}
      minZoom={MIN_ZOOM} maxZoom={2.5} preventScrolling={false}>
      <Background color={c["graph-grid"]} gap={20}/><Controls showInteractive={false}/>
      <FitWhenDrawnNodesChange signature={[...geometry.placed.keys()].join("|")} />
    </ReactFlow>
  </div>;
}

/** Re-fit the view when a different set of nodes is drawn (the causal path
 * moved), without remounting React Flow on every selection. */
function FitWhenDrawnNodesChange({ signature }: { signature: string }) {
  const { fitView } = useReactFlow();
  useEffect(() => {
    // After React Flow has measured the new nodes.
    const id = requestAnimationFrame(() => void fitView({ padding: 0.18, minZoom: MIN_ZOOM, maxZoom: 1.25 }));
    return () => cancelAnimationFrame(id);
  }, [signature, fitView]);
  return null;
}

function NodeList({
  nodes, edges, sel, dispatch, anchorId, radix,
}: {
  nodes: CausalNode[];
  edges: CausalEdge[];
  sel: Selection;
  dispatch: Dispatch<Action>;
  anchorId: string | null;
  radix: Radix;
}) {
  const shown = nodes.slice(0, LIST_LIMIT);
  const { incoming, byId } = useMemo(() => {
    const incoming = new Map<string, CausalEdge[]>();
    for (const e of edges) incoming.set(e.target, [...(incoming.get(e.target) ?? []), e]);
    return { incoming, byId: new Map(nodes.map((n) => [n.id, n])) };
  }, [nodes, edges]);
  return (
    <details className="node-list">
      <summary>Node list ({nodes.length}{nodes.length > LIST_LIMIT ? `, showing ${LIST_LIMIT}` : ""})</summary>
      <ul>
        {shown.map((n) => (
          <NodeRow
            key={n.id}
            node={n}
            inputs={incoming.get(n.id)}
            byId={byId}
            pressed={sel.selectedNodeId === n.id}
            isAnchor={n.id === anchorId}
            radix={radix}
            dispatch={dispatch}
          />
        ))}
      </ul>
    </details>
  );
}

/** Memoized so a selection change re-renders only the rows whose state changed. */
const NodeRow = memo(function NodeRow({
  node: n, inputs, byId, pressed, isAnchor, radix, dispatch,
}: {
  node: CausalNode;
  inputs: CausalEdge[] | undefined;
  byId: Map<string, CausalNode>;
  pressed: boolean;
  isAnchor: boolean;
  radix: Radix;
  dispatch: Dispatch<Action>;
}) {
  return (
    <li>
      <button
        type="button"
        aria-pressed={pressed}
        onClick={() => dispatch({ type: "selectNode", id: n.id })}
        data-testid={`node-${n.id}`}
      >
        <code>{n.signal_path}</code> · epoch {n.observation.epoch} cycle {n.observation.cycle} {n.observation.phase} ·{" "}
        {describeValue(n.value, radix)}
        {isAnchor ? " · first failure" : ""}
      </button>
      {inputs && inputs.length > 0 && (
        <ul className="inputs">
          {inputs.map((e) => (
            <li key={e.id} data-edge={e.id} title={`${e.branch}: ${e.reason}`}>
              depends on <code>{byId.get(e.source)?.signal_path ?? e.source}</code> ({byId.get(e.source)?.observation.phase}) — {e.edge_type},{" "}
              {e.role}, {e.branch === "unknown" ? "unknown control" : e.branch}
            </li>
          ))}
        </ul>
      )}
    </li>
  );
});
