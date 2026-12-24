/**
 * Pure visual mappings for the evidence graph (DR-3b) — kept out of the React components so
 * the "what maps to what" is unit-testable. Node size = salience, accent hue = community
 * (related parties share a hue), belief drives a meter + border strength.
 */

import type { GraphViewEdge } from "./room-state";

/** Drawn without an arrow: the core's base types, stored without a direction, and types that
 *  hold both ways. */
const UNDIRECTED = new Set([
  "associated_with", "caused_by", "occurred_during", "subtopic_of", "relates_to",
  "related_party_of", "contracted_with", "competes_with",
]);
/** The ones that only say two entities appeared together. */
const GENERIC = new Set(["associated_with", "relates_to"]);

/** Typed, but the box it points at already says "Metric". */
const UNLABELLED = new Set(["has_metric"]);

/** One line on the canvas: every relation that runs the same way between two entities, plus the
 *  ones that hold both ways. */
export interface DrawnEdge {
  source: string;
  target: string;
  /** "customer of · sued", or undefined when there is nothing to add to the line. */
  label?: string;
  directed: boolean;
  belief: number;
}

/** Fold the graph's relations into lines to draw. A pair with a typed relation drops its generic
 *  one, which would only draw a second, unlabelled line under it. */
export function drawnEdges(edges: GraphViewEdge[]): DrawnEdge[] {
  const pair = (e: GraphViewEdge) => [e.source, e.target].sort().join("|");
  const typedPairs = new Set(edges.filter((e) => !GENERIC.has(e.relationship)).map(pair));
  const lines = new Map<string, { edge: DrawnEdge; labels: Set<string> }>();
  const arrowOf = new Map<string, string>(); // pair → its first arrow, which takes undirected labels
  const isDirected = (e: GraphViewEdge) => !UNDIRECTED.has(e.relationship);
  for (const e of [...edges.filter(isDirected), ...edges.filter((e) => !isDirected(e))]) {
    const generic = GENERIC.has(e.relationship);
    if (generic && typedPairs.has(pair(e))) continue;
    const directed = isDirected(e);
    const key = directed ? `${e.source}>${e.target}` : (arrowOf.get(pair(e)) ?? pair(e));
    if (directed && !arrowOf.has(pair(e))) arrowOf.set(pair(e), key);
    let line = lines.get(key);
    if (!line) {
      line = { edge: { source: e.source, target: e.target, directed, belief: 0 }, labels: new Set() };
      lines.set(key, line);
    }
    line.edge.belief = Math.max(line.edge.belief, e.belief);
    if (!generic && !UNLABELLED.has(e.relationship)) line.labels.add(e.relationship.replaceAll("_", " "));
  }
  return [...lines.values()].map(({ edge, labels }) =>
    labels.size > 0 ? { ...edge, label: [...labels].sort().join(" · ") } : edge,
  );
}

export interface Box {
  x: number;
  y: number;
  width: number;
  height: number;
}

/** Where the line from `box`'s centre to `other`'s centre leaves `box`. */
export function borderPoint(box: Box, other: Box): { x: number; y: number } {
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const dx = other.x + other.width / 2 - cx;
  const dy = other.y + other.height / 2 - cy;
  if (dx === 0 && dy === 0) return { x: cx, y: cy };
  const scale = Math.min(box.width / 2 / Math.abs(dx || 1e-9), box.height / 2 / Math.abs(dy || 1e-9));
  return { x: cx + dx * scale, y: cy + dy * scale };
}

/** Analyst-palette community hues. Index wraps, so any community count is safe. */
export const COMMUNITY_PALETTE = [
  "#4f8ef7", // blue
  "#a879f0", // violet
  "#f2a13d", // amber
  "#37c2a8", // teal
  "#ec6a9c", // pink
  "#6ee29b", // green
  "#e5675f", // red
  "#8ea2b8", // slate
] as const;

export function communityHue(community: number): string {
  const n = COMMUNITY_PALETTE.length;
  return COMMUNITY_PALETTE[(((community % n) + n) % n)];
}

const MIN_W = 132;
const MAX_W = 240;
export const NODE_HEIGHT = 48;

/** Node width in px, scaled by salience (PageRank) — central entities read as bigger. */
export function nodeWidth(salience: number): number {
  return Math.round(MIN_W + clamp01(salience) * (MAX_W - MIN_W));
}

/** Belief as a percentage (for the confidence meter under each node). */
export function beliefPct(belief: number): number {
  return Math.round(clamp01(belief) * 100);
}

/** Border opacity 0.35..1 — higher-belief entities look more solid. */
export function beliefBorderAlpha(belief: number): number {
  return 0.35 + clamp01(belief) * 0.65;
}

function clamp01(x: number): number {
  return Math.max(0, Math.min(1, x));
}
