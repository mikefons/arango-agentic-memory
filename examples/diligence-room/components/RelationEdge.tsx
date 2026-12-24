import { BaseEdge, EdgeLabelRenderer, useInternalNode, type Edge, type EdgeProps } from "@xyflow/react";
import { borderPoint, type Box } from "@/lib/graph-viz";

export interface RelationEdgeData extends Record<string, unknown> {
  belief: number;
  label?: string;
  faded?: boolean;
}

export type RelationFlowEdge = Edge<RelationEdgeData, "relation">;

function boxOf(node: ReturnType<typeof useInternalNode>): Box | null {
  if (!node) return null;
  const { x, y } = node.internals.positionAbsolute;
  return { x, y, width: node.measured.width ?? 0, height: node.measured.height ?? 0 };
}

/** A straight line between two boxes' borders, labelled with the relationship. */
export function RelationEdge({ id, source, target, data, style, markerEnd }: EdgeProps<RelationFlowEdge>) {
  const from = boxOf(useInternalNode(source));
  const to = boxOf(useInternalNode(target));
  if (!from || !to) return null;
  const a = borderPoint(from, to);
  const b = borderPoint(to, from);
  // Short of the middle, so the labels of two opposite arrows don't land on each other.
  const label = { x: a.x + (b.x - a.x) * 0.42, y: a.y + (b.y - a.y) * 0.42 };
  return (
    <>
      <BaseEdge id={id} path={`M ${a.x},${a.y} L ${b.x},${b.y}`} style={style} markerEnd={markerEnd} />
      {data?.label && (
        <EdgeLabelRenderer>
          <span
            className={`ev-relation${data.faded ? " ev-dimmed" : ""}`}
            style={{ transform: `translate(-50%, -50%) translate(${label.x}px, ${label.y}px)` }}
          >
            {data.label}
          </span>
        </EdgeLabelRenderer>
      )}
    </>
  );
}
