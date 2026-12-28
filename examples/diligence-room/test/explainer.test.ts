import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  ARMS, ARR_DISPUTE, ARR_EVIDENCE_NODES, ARR_FINDING, STEPS,
  beliefFrom, searchResults, tokenize, type Arm,
} from "../lib/explainer";
import { GOLDEN_GRAPH } from "../lib/fixtures/golden/run";
import { DATA_ROOM, RELIABILITY } from "../lib/fixtures";

const repoFile = (path: string) => readFileSync(fileURLToPath(new URL(`../../../${path}`, import.meta.url)), "utf8");
const snippets = STEPS.flatMap((s) => Object.values(s.snippets).map((snippet) => ({ step: s.id, snippet })));

describe("explainer snippets", () => {
  it.each(snippets)("$step: $snippet.source still contains the code shown", ({ snippet }) => {
    const source = repoFile(snippet.source);
    expect(snippet.anchors.length).toBeGreaterThan(0);
    for (const anchor of snippet.anchors) {
      expect(snippet.code).toContain(anchor);
      // f-string queries double their braces
      expect(source.replaceAll("{{", "{").replaceAll("}}", "}")).toContain(anchor);
    }
  });

  it("opens every step on a layer that has code", () => {
    for (const s of STEPS) expect(s.snippets[s.layer], s.id).toBeDefined();
  });

  it("tokenizes without losing text", () => {
    for (const { snippet } of snippets) {
      expect(tokenize(snippet.code).map((t) => t.text).join("")).toBe(snippet.code);
    }
  });
});

describe("explainer facts", () => {
  it("quotes the data room", () => {
    const text = (id: string) => DATA_ROOM.find((d) => d.id === id)?.text;
    expect(text("deck-financials")).toContain("closed FY2025 at $8.0M ARR, up 3x year over year");
    expect(text("filing-q4")).toContain("was $5.2M on an annualized (ARR) basis");
  });

  it("computes the belief the core stored in the golden graph", () => {
    const stored = (name: string) => GOLDEN_GRAPH.nodes.find((n) => n.name === name)?.belief;
    expect(beliefFrom([RELIABILITY.pitch_deck])).toBeCloseTo(stored("$8.0M")!, 6);
    expect(beliefFrom([RELIABILITY.audited_filing])).toBeCloseTo(stored("$5.2M")!, 6);
    expect(beliefFrom([RELIABILITY.pitch_deck, RELIABILITY.audited_filing])).toBeCloseTo(stored("ARR")!, 6);
  });

  it("follows the ARR finding", () => {
    expect(ARR_DISPUTE.subject).toBe("Northwind ARR");
    expect(ARR_FINDING.evidence).toHaveLength(ARR_EVIDENCE_NODES.length);
    expect(ARR_FINDING.evidence[0]).toContain("$8.0M");
    expect(ARR_FINDING.evidence[1]).toContain("$5.2M");
  });
});

describe("searchResults", () => {
  const results = (...on: Arm[]) => searchResults(new Set(on));

  it("has a recording for every usable combination, naming only the searches that are on", () => {
    for (const on of [["keyword"], ["meaning"], ["keyword", "meaning"], ["keyword", "graph"], ["meaning", "graph"], ARMS.map((a) => a.id)] as Arm[][]) {
      const rows = results(...on);
      expect(rows.length, on.join("+")).toBeGreaterThan(0);
      for (const r of rows) for (const arm of Object.keys(r.ranks)) expect(on).toContain(arm);
    }
  });

  it("returns nothing without keyword or meaning to start from", () => {
    expect(results("graph")).toEqual([]);
    expect(results()).toEqual([]);
  });

  // The page's notes say these two things.
  it("graph leaves the full search's top results alone and fills in when meaning is off", () => {
    expect(results("keyword", "meaning", "graph").map((r) => r.text)).toEqual(results("keyword", "meaning").map((r) => r.text));
    expect(results("keyword", "graph").some((r) => r.ranks.graph)).toBe(true);
    expect(results("meaning", "graph").some((r) => r.ranks.graph)).toBe(true);
  });
});
