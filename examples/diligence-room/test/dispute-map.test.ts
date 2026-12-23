import { describe, expect, it } from "vitest";
import { DISPUTE_KIND, disputeNodeIds, disputeTerms, highlightIds, terms } from "../lib/dispute-map";
import { toGraphView, type GraphViewNode } from "../lib/room-state";
import { GOLDEN_DISPUTES, GOLDEN_GRAPH } from "../lib/fixtures/golden/run";
import type { Dispute } from "../lib/agents/redteam";

const view = toGraphView(GOLDEN_GRAPH, { limit: 24 });
const nameOf = (ids: Set<string>) => view.nodes.filter((n) => ids.has(n.id)).map((n) => n.name);

describe("terms", () => {
  it("lowercases, drops punctuation + short tokens, keeps money/percent tokens", () => {
    const t = terms("$5.2M (audited)");
    expect(t.has("5.2m")).toBe(true);
    expect(t.has("audited")).toBe(true);
  });

  it("drops the target name + function words", () => {
    const t = terms("Northwind Robotics is a");
    expect(t.has("northwind")).toBe(false);
    expect(t.has("robotics")).toBe(false);
    expect(t.size).toBe(0);
  });
});

describe("disputeTerms — source stripping", () => {
  it("ignores the parenthetical source so a shared source word doesn't bleed", () => {
    const d: Dispute = {
      subject: "Navigation technology",
      kind: "reliability",
      summary: "…",
      winner: "open-source fork, 97.5% (audit)",
      loser: "proprietary, 99.9% (deck)",
      confidence: 0.8,
    };
    const t = disputeTerms(d);
    expect(t.has("deck")).toBe(false); // came only from "(deck)"
    expect(t.has("proprietary")).toBe(true);
    expect(t.has("navigation")).toBe(true);
  });
});

describe("disputeNodeIds — golden disputes", () => {
  it("lights the ARR cluster for the ARR temporal drift", () => {
    const arr = GOLDEN_DISPUTES.find((d) => d.subject === "Northwind ARR")!;
    const names = nameOf(disputeNodeIds(arr, view.nodes));
    expect(names).toContain("Northwind ARR");
    expect(names).toContain("Deck ARR");
    expect(names).toContain("Audited ARR");
  });

  it("does not bleed the navigation dispute onto the ARR nodes", () => {
    const nav = GOLDEN_DISPUTES.find((d) => d.subject === "Navigation technology")!;
    const names = nameOf(disputeNodeIds(nav, view.nodes));
    expect(names).toContain("Northwind navigation");
    expect(names).not.toContain("Deck ARR");
    expect(names).not.toContain("Audited ARR");
  });

  it("every golden dispute matches at least one visible node", () => {
    for (const d of GOLDEN_DISPUTES) {
      expect(disputeNodeIds(d, view.nodes).size).toBeGreaterThan(0);
    }
  });

  it("returns an empty set when nothing matches", () => {
    const d: Dispute = { subject: "Nonexistent widget XYZ", kind: "stale", summary: "", confidence: 0.5 };
    expect(disputeNodeIds(d, view.nodes).size).toBe(0);
  });
});

// Names and labels the core's spaCy extractor produced from this data room: no amounts.
const LIVE_NODES: GraphViewNode[] = (
  [
    ["Northwind Robotics", "Organization"],
    ["Halcyon Grocers", "Organization"],
    ["Vertex Foods", "Organization"],
    ["Orion Retail", "Location"],
    ["Ridgeline Ventures", "Organization"],
    ["Marcus Cole", "Person"],
    ["Brayton & Kell LLP", "Organization"],
    ["the Superior Court", "Organization"],
    ["SLAM", "Organization"],
  ] as const
).map(([name, label]) => ({ id: name, name, label, belief: 0.5, salience: 0.5, community: 0 }));

describe("disputeNodeIds — a live graph, which has no amounts", () => {
  const lit = (subject: string) =>
    [...disputeNodeIds(GOLDEN_DISPUTES.find((d) => d.subject === subject)!, LIVE_NODES)].sort();

  it("lights the companies the summary names", () => {
    expect(lit("Litigation")).toEqual(["Vertex Foods"]);
    expect(lit("Halcyon Grocers deal")).toEqual(["Halcyon Grocers"]);
    expect(lit("Orion Retail revenue")).toEqual(["Orion Retail", "Ridgeline Ventures"]);
  });

  it("does not dim the graph when a dispute names no party in it", () => {
    const arr = GOLDEN_DISPUTES.find((d) => d.subject === "Northwind ARR")!;
    expect(lit("Northwind ARR")).toEqual([]);
    expect(highlightIds(arr, LIVE_NODES)).toBeNull();
    expect(highlightIds(null, LIVE_NODES)).toBeNull();
    expect(highlightIds(arr, view.nodes)?.size).toBeGreaterThan(0);
  });
});

describe("DISPUTE_KIND", () => {
  it("has metadata for every dispute kind used in the golden run", () => {
    for (const d of GOLDEN_DISPUTES) {
      expect(DISPUTE_KIND[d.kind]).toBeDefined();
      expect(DISPUTE_KIND[d.kind].label.length).toBeGreaterThan(0);
    }
  });
});
