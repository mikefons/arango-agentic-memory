"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useEdgesState,
  useNodesInitialized,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import ELK, { type ElkNode } from "elkjs/lib/elk.bundled.js";
import { RelationEdge, type RelationFlowEdge } from "./RelationEdge";
import { EvidenceNode, type EvidenceFlowNode } from "./EvidenceNode";
import { NODE_HEIGHT, communityHue, drawnEdges, nodeWidth, placeLabels, shortLabel } from "@/lib/graph-viz";
import { highlightIds } from "@/lib/dispute-map";
import type { Dispute } from "@/lib/agents/redteam";
import { graphTopologyKey, nextGraph, type GraphView, type GraphViewNode } from "@/lib/room-state";

/** How often a live graph reloads during a run. Claims are committed in the background, so the
 *  end of a phase says little about when they become readable. */
const RELOAD_MS = 4000;

/** Edge stroke opacity from belief (dim → solid). */
function edgeOpacity(belief: number): number {
  return 0.35 + belief * 0.5;
}

const nodeTypes = { evidence: EvidenceNode };
const edgeTypes = { relation: RelationEdge };
const elk = new ELK();

const ELK_OPTS = {
  // Stress gives a compact, evenly-spread layout for knowledge graphs (force sprawls).
  "elk.algorithm": "org.eclipse.elk.stress",
  "org.eclipse.elk.stress.desiredEdgeLength": "190",
};
// Stress places points, not boxes, so a second pass moves the boxes that overlap apart.
const ELK_SPREAD = { "elk.algorithm": "org.eclipse.elk.sporeOverlap", "elk.spacing.nodeNode": "56" };

async function layout(view: GraphView): Promise<Record<string, { x: number; y: number }>> {
  if (view.nodes.length === 0) return {};
  const g: ElkNode = {
    id: "root",
    layoutOptions: ELK_OPTS,
    children: view.nodes.map((n) => ({ id: n.id, width: nodeWidth(n.salience), height: NODE_HEIGHT })),
    edges: drawnEdges(view.edges).map((e, i) => ({ id: `e${i}`, sources: [e.source], targets: [e.target] })),
  };
  const placed = await elk.layout(g);
  const res = await elk.layout({ ...placed, layoutOptions: ELK_SPREAD, edges: [] });
  const pos: Record<string, { x: number; y: number }> = {};
  for (const c of res.children ?? []) pos[c.id] = { x: c.x ?? 0, y: c.y ?? 0 };
  return pos;
}

function Inner({
  roomId,
  canned,
  refreshKey,
  polling,
  activeDispute,
}: {
  roomId?: string;
  canned: boolean;
  refreshKey?: string | number;
  polling: boolean;
  activeDispute?: Dispute | null;
}) {
  const [nodes, setNodes, onNodesChange] = useNodesState<EvidenceFlowNode>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<RelationFlowEdge>([]);
  const [view, setView] = useState<GraphView | null>(null);
  const lastTopologyRef = useRef<string>("");
  const fittedRef = useRef(false);
  const rf = useReactFlow();
  const initialized = useNodesInitialized();

  // Fit once when a room's graph first becomes populated (or after switching room/canned),
  // rather than hijacking the user's pan/zoom on every 4-second live poll.
  useEffect(() => {
    if (initialized && nodes.length > 0 && !fittedRef.current) {
      fittedRef.current = true;
      rf.fitView({ padding: 0.16, duration: 500 });
    }
  }, [initialized, nodes.length, rf]);

  // Another room's graph, or the sample, is never kept on screen in place of this one.
  useEffect(() => {
    setView(null);
    lastTopologyRef.current = "";
    fittedRef.current = false;
  }, [roomId, canned]);

  useEffect(() => {
    let current = true; // a slower, older response must not replace a newer graph
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      const qs = canned ? "canned=1" : `roomId=${encodeURIComponent(roomId ?? "")}`;
      try {
        const res = await fetch(`/api/room/graph?${qs}&limit=34`, { cache: "no-store" });
        const loaded = (await res.json()) as GraphView;
        if (current) setView((shown) => nextGraph(shown, loaded));
      } catch {
        // keep the graph on screen; the next reload tries again
      }
      if (current && polling) timer = setTimeout(load, RELOAD_MS);
    };
    void load();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [roomId, canned, refreshKey, polling]);

  useEffect(() => {
    if (!view) return;
    const buildEdges = (v: GraphView): RelationFlowEdge[] =>
      drawnEdges(v.edges).map((e, i) => ({
        id: `e${i}`,
        source: e.source,
        target: e.target,
        type: "relation",
        data: { belief: e.belief, relations: e.relations },
        markerEnd: e.directed ? { type: MarkerType.ArrowClosed, color: "#7f90a8" } : undefined,
        style: {
          stroke: e.relations.length ? "#7f90a8" : "#3a4453",
          strokeWidth: e.relations.length ? 1.4 : 1,
          opacity: edgeOpacity(e.belief),
        },
      }));

    const topology = graphTopologyKey(view);
    if (topology === lastTopologyRef.current) {
      // Only metrics (belief / salience / community) changed — update node/edge data in place
      // without re-running ELK or scrambling existing positions.
      const byId = new Map(view.nodes.map((n) => [n.id, n]));
      setNodes((prev) =>
        prev.map((nd) => {
          const updated = byId.get(nd.id);
          return updated ? { ...nd, data: { ...nd.data, node: updated } } : nd;
        }),
      );
      setEdges(buildEdges(view));
      return;
    }

    let alive = true;
    void layout(view).then((pos) => {
      if (!alive) return;
      lastTopologyRef.current = topology;
      if (view.nodes.length === 0) fittedRef.current = false;
      setNodes(
        view.nodes.map((n: GraphViewNode) => ({
          id: n.id,
          type: "evidence",
          position: pos[n.id] ?? { x: 0, y: 0 },
          data: { node: n, dimmed: false },
        })),
      );
      setEdges(buildEdges(view));
    });
    return () => {
      alive = false;
    };
  }, [view, setNodes, setEdges]);

  // Derive cross-highlighting and label placement synchronously from current nodes/edges +
  // activeDispute, so async poll/layout updates can never race and wipe out an active highlight.
  const highlight = useMemo(
    () => (view ? highlightIds(activeDispute, view.nodes) : null),
    [activeDispute, view],
  );

  const displayNodes = useMemo(
    () =>
      nodes.map((nd) => ({
        ...nd,
        data: {
          ...nd.data,
          dimmed: highlight ? !highlight.has(nd.id) : false,
          active: highlight ? highlight.has(nd.id) : false,
        },
      })),
    [nodes, highlight],
  );

  // Placed from the boxes' current positions, so labels stay clear when a box is dragged.
  const displayEdges = useMemo(() => {
    const styled = edges.map((e) => {
      const { belief = 0, relations = [] } = e.data ?? {};
      const lit = highlight ? highlight.has(e.source) && highlight.has(e.target) : true;
      return {
        ...e,
        data: { belief, relations, faded: !lit },
        style: { ...e.style, opacity: highlight ? (lit ? 0.95 : 0.05) : edgeOpacity(belief) },
      };
    });
    const boxes = new Map(
      nodes.map((n) => [
        n.id,
        {
          ...n.position,
          width: n.measured?.width ?? nodeWidth(n.data.node.salience),
          height: n.measured?.height ?? NODE_HEIGHT,
        },
      ]),
    );
    const places = placeLabels(
      styled.flatMap(({ id, source, target, data }) =>
        data && data.relations.length > 0 && !data.faded
          ? [{ id, source, target, text: shortLabel(data.relations), belief: data.belief }]
          : [],
      ),
      boxes,
    );
    return styled.map((e) => (e.data ? { ...e, data: { ...e.data, labelAt: places.get(e.id) } } : e));
  }, [nodes, edges, highlight]);

  return (
    <ReactFlow
      nodes={displayNodes}
      edges={displayEdges}
      onNodesChange={onNodesChange}
      onEdgesChange={onEdgesChange}
      nodeTypes={nodeTypes}
      edgeTypes={edgeTypes}
      fitView
      minZoom={0.2}
      proOptions={{ hideAttribution: true }}
    >
      <Background color="#1e2430" gap={22} />
      <Controls showInteractive={false} />
      <MiniMap
        pannable
        bgColor="#0e131c"
        style={{ backgroundColor: "#0e131c", border: "1px solid #1e2634", borderRadius: 6 }}
        nodeColor={(n) => communityHue((n.data as { node?: GraphViewNode })?.node?.community ?? 0)}
        maskColor="rgba(10,14,20,0.7)"
      />
    </ReactFlow>
  );
}

export function EvidenceGraph({
  roomId,
  canned = true,
  refreshKey,
  polling = false,
  activeDispute,
}: {
  roomId?: string;
  canned?: boolean;
  refreshKey?: string | number;
  /** Keep reloading, because the room is being written to. */
  polling?: boolean;
  activeDispute?: Dispute | null;
}) {
  const legend = useMemo(
    () => [
      { k: "size", label: "size = salience (centrality)" },
      { k: "hue", label: "hue = community (related parties)" },
      { k: "meter", label: "bar = belief (corroboration)" },
      { k: "edge", label: "arrow = typed relationship" },
    ],
    [],
  );
  return (
    <div className="ev-graph">
      <ReactFlowProvider>
        <Inner roomId={roomId} canned={canned} refreshKey={refreshKey} polling={polling} activeDispute={activeDispute} />
      </ReactFlowProvider>
      <div className="ev-legend">
        {legend.map((l) => (
          <span key={l.k} className="ev-legend-item">
            {l.label}
          </span>
        ))}
      </div>
    </div>
  );
}
