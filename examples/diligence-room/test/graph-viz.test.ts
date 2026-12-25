import { describe, expect, it } from "vitest";
import {
  COMMUNITY_PALETTE,
  beliefBorderAlpha,
  beliefPct,
  borderPoint,
  communityHue,
  drawnEdges,
  nodeWidth,
  placeLabels,
  shortLabel,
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
      { source: "v", target: "n", relations: ["customer of", "sued"], directed: true, belief: 0.7 },
    ]);
  });

  it("keeps opposite directions apart", () => {
    expect(drawnEdges([edge("v", "n", "sued"), edge("n", "v", "sued")])).toHaveLength(2);
  });

  it("drops the generic relation of a pair that has a typed one, whichever way it is stored", () => {
    const lines = drawnEdges([edge("o", "r", "associated_with"), edge("r", "o", "owns")]);
    expect(lines.map((l) => [l.source, l.target, l.relations])).toEqual([["r", "o", ["owns"]]]);
  });

  it("draws a type that holds both ways once, without an arrow", () => {
    expect(drawnEdges([edge("a", "b", "contracted_with"), edge("b", "a", "contracted_with")])).toEqual([
      { source: "a", target: "b", relations: ["contracted with"], directed: false, belief: 0.5 },
    ]);
  });

  it("adds a both-ways type to the pair's arrow instead of a second line", () => {
    expect(drawnEdges([edge("n", "h", "contracted_with"), edge("h", "n", "customer_of")])).toEqual([
      { source: "h", target: "n", relations: ["contracted with", "customer of"], directed: true, belief: 0.5 },
    ]);
  });

  it("leaves a metric unlabelled but keeps its arrow", () => {
    const [line] = drawnEdges([edge("n", "arr", "has_metric")]);
    expect(line).toMatchObject({ directed: true });
    expect(line.relations).toEqual([]);
  });

  it("draws a base relation without a direction, and a generic one without a label", () => {
    expect(drawnEdges([edge("a", "b", "caused_by")])[0]).toMatchObject({ relations: ["caused by"], directed: false });
    const [generic] = drawnEdges([edge("a", "b", "associated_with")]);
    expect(generic.directed).toBe(false);
    expect(generic.relations).toEqual([]);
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

describe("shortLabel", () => {
  it("names two relations and counts the rest", () => {
    expect(shortLabel(["sued"])).toBe("sued");
    expect(shortLabel(["founder of", "officer of", "shareholder of"])).toBe("founder of · officer of +1");
  });
});

describe("placeLabels", () => {
  const box = (x: number, y: number) => ({ x, y, width: 100, height: 40 });
  const line = (id: string, source: string, target: string, belief: number) => ({
    id, source, target, belief, text: "customer of",
  });

  it("moves the weaker of two labels on the same line aside", () => {
    const boxes = new Map([["a", box(0, 0)], ["b", box(500, 0)]]);
    const places = placeLabels([line("weak", "b", "a", 0.4), line("strong", "a", "b", 0.9)], boxes);
    expect(places.get("strong")).toBe(0.5);
    expect(places.get("weak")).not.toBe(0.5);
  });

  it("leaves out the weaker label when there is room for one", () => {
    const boxes = new Map([["a", box(0, 0)], ["b", box(200, 0)]]);
    const places = placeLabels([line("weak", "b", "a", 0.4), line("strong", "a", "b", 0.9)], boxes);
    expect([...places.keys()]).toEqual(["strong"]);
  });

  it("keeps labels off a box that stands on the line", () => {
    const boxes = new Map([["a", box(0, 0)], ["b", box(600, 0)], ["between", box(300, 0)]]);
    const at = placeLabels([line("l", "a", "b", 0.9)], boxes).get("l")!;
    const centre = 100 + 500 * at;
    expect(centre < 300 || centre > 400).toBe(true);
  });
});
