import { BaseEdge, EdgeLabelRenderer, useInternalNode, type Edge, type EdgeProps } from "@xyflow/react";
import { lineBetween, shortLabel, type Box } from "@/lib/graph-viz";

export interface RelationEdgeData extends Record<string, unknown> {
  belief: number;
  relations: string[];
  /** Where the label sits, as a share of the line's length; undefined when it has no free place. */
  labelAt?: number;
  faded?: boolean;
}

export type RelationFlowEdge = Edge<RelationEdgeData, "relation">;

function boxOf(node: ReturnType<typeof useInternalNode>): Box | null {
  if (!node) return null;
  const { x, y } = node.internals.positionAbsolute;
  return { x, y, width: node.measured.width ?? 0, height: node.measured.height ?? 0 };
}

/** A straight line between two boxes' borders, labelled with the relationship. Hovering the line
 *  names every relation, including those the label leaves out. */
export function RelationEdge({ id, source, target, data, style, markerEnd }: EdgeProps<RelationFlowEdge>) {
  const from = boxOf(useInternalNode(source));
  const to = boxOf(useInternalNode(target));
  if (!from || !to) return null;
  const { a, b } = lineBetween(from, to);
  const at = data?.labelAt;
  return (
    <>
      <g>
        {data && data.relations.length > 0 && <title>{data.relations.join(" · ")}</title>}
        <BaseEdge id={id} path={`M ${a.x},${a.y} L ${b.x},${b.y}`} style={style} markerEnd={markerEnd} />
      </g>
      {data && at !== undefined && (
        <EdgeLabelRenderer>
          <span
            className="ev-relation"
            style={{
              transform: `translate(-50%, -50%) translate(${a.x + (b.x - a.x) * at}px, ${a.y + (b.y - a.y) * at}px)`,
            }}
          >
            {shortLabel(data.relations)}
          </span>
        </EdgeLabelRenderer>
      )}
    </>
  );
}
