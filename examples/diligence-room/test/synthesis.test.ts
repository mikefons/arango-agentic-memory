import { describe, expect, it } from "vitest";
import { MockLanguageModelV4 } from "ai/test";
import { expandEvidence, indexBriefing, makeMemoWriter, memoHeadline, runSynthesis } from "../lib/agents/synthesis";
import type { Memo, MemoWriter } from "../lib/agents/synthesis";

const MEMO: Memo = {
  target: "Northwind Robotics",
  recommendation: "proceed_with_conditions",
  thesis: "Promising automation play, but the reported numbers overstate the business.",
  findings: [
    {
      title: "ARR materially overstated",
      kind: "risk",
      detail: "The deck's $8.0M ARR is contradicted by the audited $5.2M.",
      evidence: ["deck: $8.0M (Jan)", "audited filing: $5.2M (Mar)"],
      confidence: 0.9,
    },
    {
      title: "Undisclosed litigation",
      kind: "risk",
      detail: "Management claimed no litigation; court records show Vertex's $1.4M suit.",
      evidence: ["management Q&A", "court record 2026-01-28"],
      confidence: 0.85,
    },
    {
      title: "Real automation demand",
      kind: "strength",
      detail: "Multiple reference customers deploying.",
      evidence: ["customer list"],
      confidence: 0.5,
    },
  ],
};

describe("runSynthesis (memo writer injected)", () => {
  it("fails, and never calls the writer, on an empty briefing", async () => {
    let calls = 0;
    const write = async () => {
      calls += 1;
      throw new Error("should not be called");
    };
    await expect(runSynthesis("   \n", write)).rejects.toThrow(/briefing is empty/);
    expect(calls).toBe(0);
  });

  it("passes the briefing to the writer and returns its memo", async () => {
    let seen = "";
    const write: MemoWriter = async (briefing) => {
      seen = briefing;
      return MEMO;
    };
    const memo = await runSynthesis("BRIEFING TEXT", write);
    expect(seen).toBe("BRIEFING TEXT");
    expect(memo.target).toBe("Northwind Robotics");
    expect(memo.findings).toHaveLength(3);
  });
});

describe("memo shape", () => {
  it("leads with risks and each finding carries an evidence chain", () => {
    // Red flags should be representable and cite evidence.
    const risks = MEMO.findings.filter((f) => f.kind === "risk");
    expect(risks.length).toBeGreaterThanOrEqual(2);
    for (const f of MEMO.findings) {
      expect(f.evidence.length, f.title).toBeGreaterThan(0);
      expect(f.confidence).toBeGreaterThan(0);
      expect(f.confidence).toBeLessThanOrEqual(1);
    }
  });

  it("headline summarizes the verdict and risk count", () => {
    expect(memoHeadline(MEMO)).toBe("Northwind Robotics: proceed with conditions — 2 risk(s) flagged.");
  });
});

describe("indexBriefing + expandEvidence (DR-7)", () => {
  const briefing = [
    "## Red-team disputes",
    "- RED-TEAM (temporal_drift): Northwind ARR — audited $5.2M supersedes $8.0M.",
    "- RED-TEAM (contradiction): Litigation — Vertex sued Northwind for $1.4M.",
    "",
    "## Relevant history",
    "- Northwind ARR — reported: $5.2M. Source: Brayton & Kell LLP (as of 2026-03-10).",
  ].join("\n");

  it("numbers bullet lines cleanly while preserving section headers", () => {
    const { numbered, items } = indexBriefing(briefing);
    expect(items).toHaveLength(3);
    expect(numbered).toContain("## Red-team disputes");
    expect(numbered).toContain("[1] RED-TEAM (temporal_drift): Northwind ARR");
    expect(numbered).toContain("[2] RED-TEAM (contradiction): Litigation");
    expect(numbered).toContain("[3] Northwind ARR — reported: $5.2M.");
  });

  it("expands valid 1-based indices verbatim and drops duplicates and out-of-range ids", () => {
    const { items } = indexBriefing(briefing);
    expect(expandEvidence([3, 1, 3, 0, 99, -2], items)).toEqual([items[2], items[0]]);
  });

  it("makeMemoWriter expands evidence_ids from the model into verbatim memory strings", async () => {
    const mockModel = new MockLanguageModelV4({
      doGenerate: async () => ({
        content: [
          {
            type: "text" as const,
            text: JSON.stringify({
              target: "Northwind Robotics",
              recommendation: "pass",
              thesis: "Materially overstated ARR and undisclosed litigation.",
              risks: [
                { title: "Overstated ARR", detail: "Audited is $5.2M.", evidence_ids: [1, 3], confidence: 0.95 },
              ],
              strengths: [],
            }),
          },
        ],
        finishReason: { unified: "stop" as const, raw: "stop" },
        usage: {
          inputTokens: { total: 200, noCache: 200, cacheRead: 0, cacheWrite: 0 },
          outputTokens: { total: 80, text: 80, reasoning: 0 },
        },
        warnings: [],
      }),
    });

    const write = makeMemoWriter(mockModel);
    const memo = await write(briefing);
    expect(memo.findings).toHaveLength(1);
    expect(memo.findings[0].kind).toBe("risk");
    expect(memo.findings[0].evidence).toEqual([
      "RED-TEAM (temporal_drift): Northwind ARR — audited $5.2M supersedes $8.0M.",
      "Northwind ARR — reported: $5.2M. Source: Brayton & Kell LLP (as of 2026-03-10).",
    ]);
  });
});
