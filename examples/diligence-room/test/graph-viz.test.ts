import { describe, expect, it } from "vitest";
import {
  COMMUNITY_PALETTE,
  beliefBorderAlpha,
  beliefPct,
  borderPoint,
  communityHue,
  drawnEdges,
  nodeWidth,
} from "../lib/graph-viz";

describe("communityHue", () => {
  it("is stable, distinct per community, and wraps safely", () => {
    expect(communityHue(0)).toBe(COMMUNITY_PALETTE[0]);
    expect(communityHue(1)).not.toBe(communityHue(0));
    // wraps past the palette length without throwing / returning undefined
    expect(communityHue(COMMUNITY_PALETTE.length)).toBe(COMMUNITY_PALETTE[0]);
    expect(communityHue(-1)).toBe(COMMUNITY_PALETTE[COMMUNITY_PALETTE.length - 1]);
  });
});

describe("nodeWidth", () => {
  it("is monotonic in salience and bounded", () => {
    expect(nodeWidth(0)).toBe(132);
    expect(nodeWidth(1)).toBe(240);
    expect(nodeWidth(0.5)).toBeGreaterThan(nodeWidth(0));
    expect(nodeWidth(0.5)).toBeLessThan(nodeWidth(1));
    // clamps out-of-range input
    expect(nodeWidth(2)).toBe(240);
    expect(nodeWidth(-1)).toBe(132);
  });
});

describe("belief mappings", () => {
  it("beliefPct is a clamped 0..100 integer", () => {
    expect(beliefPct(0)).toBe(0);
    expect(beliefPct(0.84)).toBe(84);
    expect(beliefPct(1.5)).toBe(100);
  });
  it("beliefBorderAlpha rises with belief within [0.35,1]", () => {
    expect(beliefBorderAlpha(0)).toBeCloseTo(0.35);
    expect(beliefBorderAlpha(1)).toBeCloseTo(1);
    expect(beliefBorderAlpha(0.5)).toBeGreaterThan(beliefBorderAlpha(0));
  });
});

describe("drawnEdges", () => {
  const edge = (source: string, target: string, relationship: string, belief = 0.5) => ({
    source, target, relationship, belief,
  });

  it("draws one labelled arrow for the relations that run the same way", () => {
    expect(drawnEdges([edge("v", "n", "sued", 0.4), edge("v", "n", "customer_of", 0.7)])).toEqual([
      { source: "v", target: "n", label: "customer of · sued", directed: true, belief: 0.7 },
    ]);
  });

  it("keeps opposite directions apart", () => {
    expect(drawnEdges([edge("v", "n", "sued"), edge("n", "v", "sued")])).toHaveLength(2);
  });

  it("drops the generic relation of a pair that has a typed one, whichever way it is stored", () => {
    const lines = drawnEdges([edge("o", "r", "associated_with"), edge("r", "o", "owns")]);
    expect(lines.map((l) => [l.source, l.target, l.label])).toEqual([["r", "o", "owns"]]);
  });

  it("draws a type that holds both ways once, without an arrow", () => {
    expect(drawnEdges([edge("a", "b", "contracted_with"), edge("b", "a", "contracted_with")])).toEqual([
      { source: "a", target: "b", label: "contracted with", directed: false, belief: 0.5 },
    ]);
  });

  it("adds a both-ways type to the pair's arrow instead of a second line", () => {
    expect(drawnEdges([edge("n", "h", "contracted_with"), edge("h", "n", "customer_of")])).toEqual([
      { source: "h", target: "n", label: "contracted with · customer of", directed: true, belief: 0.5 },
    ]);
  });

  it("leaves a metric unlabelled but keeps its arrow", () => {
    const [line] = drawnEdges([edge("n", "arr", "has_metric")]);
    expect(line).toMatchObject({ directed: true });
    expect(line.label).toBeUndefined();
  });

  it("draws a base relation without a direction, and a generic one without a label", () => {
    expect(drawnEdges([edge("a", "b", "caused_by")])[0]).toMatchObject({ label: "caused by", directed: false });
    const [generic] = drawnEdges([edge("a", "b", "associated_with")]);
    expect(generic.directed).toBe(false);
    expect(generic.label).toBeUndefined();
  });
});

describe("borderPoint", () => {
  const box = { x: 0, y: 0, width: 100, height: 40 };
  it("leaves through the side that faces the other box", () => {
    expect(borderPoint(box, { ...box, x: 300 })).toEqual({ x: 100, y: 20 });
    expect(borderPoint(box, { ...box, y: -300 }).y).toBeCloseTo(0);
  });
  it("stays at the centre when the two share one", () => {
    expect(borderPoint(box, box)).toEqual({ x: 50, y: 20 });
  });
});
