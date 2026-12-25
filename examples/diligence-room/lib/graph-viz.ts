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
  /** What the line says, best supported first; empty when there is nothing to add to it. */
  relations: string[];
  directed: boolean;
  belief: number;
}

/** Fold the graph's relations into lines to draw. A pair with a typed relation drops its generic
 *  one, which would only draw a second, unlabelled line under it. */
export function drawnEdges(edges: GraphViewEdge[]): DrawnEdge[] {
  const pair = (e: GraphViewEdge) => [e.source, e.target].sort().join("|");
  const typedPairs = new Set(edges.filter((e) => !GENERIC.has(e.relationship)).map(pair));
  const lines = new Map<string, { edge: DrawnEdge; labels: Map<string, number> }>();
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
      line = { edge: { source: e.source, target: e.target, directed, belief: 0, relations: [] }, labels: new Map() };
      lines.set(key, line);
    }
    line.edge.belief = Math.max(line.edge.belief, e.belief);
    if (!generic && !UNLABELLED.has(e.relationship)) {
      const name = e.relationship.replaceAll("_", " ");
      line.labels.set(name, Math.max(line.labels.get(name) ?? 0, e.belief));
    }
  }
  return [...lines.values()].map(({ edge, labels }) => ({
    ...edge,
    relations: [...labels].sort(([a, x], [b, y]) => y - x || a.localeCompare(b)).map(([name]) => name),
  }));
}

/** The label on the canvas: two relations at most, then how many more there are. */
export function shortLabel(relations: string[]): string {
  const more = relations.length - 2;
  return relations.slice(0, 2).join(" · ") + (more > 0 ? ` +${more}` : "");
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

/** The visible part of a line: border to border. */
export function lineBetween(from: Box, to: Box) {
  return { a: borderPoint(from, to), b: borderPoint(to, from) };
}

/** Places to try along a line, as a share of its length: near the middle first. */
const LABEL_STOPS = [0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74, 0.18, 0.82];
const LABEL_HEIGHT = 18;
const LABEL_CHAR_WIDTH = 5.8; // 11px UI font
const LABEL_GAP = 3;

function overlaps(p: Box, q: Box): boolean {
  return (
    p.x < q.x + q.width + LABEL_GAP &&
    q.x < p.x + p.width + LABEL_GAP &&
    p.y < q.y + q.height + LABEL_GAP &&
    q.y < p.y + p.height + LABEL_GAP
  );
}

export interface LabelledLine {
  id: string;
  source: string;
  target: string;
  text: string;
  belief: number;
}

/** Where each label goes on its line, clear of every box and every other label. The best supported
 *  relations choose first; a label with no free place is left out. */
export function placeLabels(lines: LabelledLine[], boxes: Map<string, Box>): Map<string, number> {
  const taken = [...boxes.values()];
  const placed = new Map<string, number>();
  for (const line of [...lines].sort((p, q) => q.belief - p.belief)) {
    const from = boxes.get(line.source);
    const to = boxes.get(line.target);
    if (!from || !to) continue;
    const { a, b } = lineBetween(from, to);
    const width = line.text.length * LABEL_CHAR_WIDTH + 10;
    for (const at of LABEL_STOPS) {
      const x = a.x + (b.x - a.x) * at - width / 2;
      const y = a.y + (b.y - a.y) * at - LABEL_HEIGHT / 2;
      const spot = { x, y, width, height: LABEL_HEIGHT };
      if (taken.some((t) => overlaps(spot, t))) continue;
      taken.push(spot);
      placed.set(line.id, at);
      break;
    }
  }
  return placed;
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
