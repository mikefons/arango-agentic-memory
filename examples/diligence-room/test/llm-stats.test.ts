import { describe, expect, it } from "vitest";
import { MockLanguageModelV4 } from "ai/test";
import { describeLlm, llmStats, stageLine, type LlmCallStats } from "../lib/agents/llm-stats";
import { makeDisputeFinder } from "../lib/agents/redteam";
import { makeMemoWriter } from "../lib/agents/synthesis";

describe("describeLlm", () => {
  it("reports time, tokens, generation speed and the finish reason", () => {
    expect(
      describeLlm({ ms: 8000, inputTokens: 2310, outputTokens: 800, finishReason: "stop" }),
    ).toBe("8000ms in=2310 out=800 (100 tok/s) finish=stop");
  });

  it("leaves out what the provider did not report", () => {
    expect(describeLlm({ ms: 1200 })).toBe("1200ms");
    expect(describeLlm({ ms: 0, outputTokens: 5 })).toBe("0ms out=5 (0 tok/s)");
  });
});

describe("llmStats", () => {
  it("copies usage and finish reason from a generateText result", () => {
    expect(
      llmStats(500, { usage: { inputTokens: 10, outputTokens: 4 }, finishReason: "length" }),
    ).toEqual({ ms: 500, inputTokens: 10, outputTokens: 4, finishReason: "length" });
  });
});

describe("stageLine", () => {
  it("renders one greppable line per step", () => {
    expect(
      stageLine("redteam", [
        ["gather", "5012ms (24 claims)"],
        ["llm", "7400ms"],
      ]),
    ).toBe("[campaign] redteam stages — gather: 5012ms (24 claims) | llm: 7400ms");
  });
});

function mockModel(json: unknown) {
  return new MockLanguageModelV4({
    doGenerate: async () => ({
      content: [{ type: "text" as const, text: JSON.stringify(json) }],
      finishReason: { unified: "stop" as const, raw: "stop" },
      usage: {
        inputTokens: { total: 120, noCache: 120, cacheRead: 0, cacheWrite: 0 },
        outputTokens: { total: 30, text: 30, reasoning: 0 },
      },
      warnings: [],
    }),
  });
}

it("memo writer lists risks before strengths, each with its kind", async () => {
  const f = (title: string) => ({ title, detail: "d", evidence_ids: [1], confidence: 0.8 });
  const write = makeMemoWriter(
    mockModel({
      target: "Northwind",
      recommendation: "pass",
      thesis: "t",
      strengths: [f("audited revenue")],
      risks: [f("lawsuit"), f("churn")],
    }),
  );
  expect((await write("- audit")).findings.map((x) => [x.kind, x.title])).toEqual([
    ["risk", "lawsuit"],
    ["risk", "churn"],
    ["strength", "audited revenue"],
  ]);
});

describe("the model calls report their stats without changing what they return", () => {
  it("dispute finder aggregates stats across the three parallel category groups", async () => {
    const calls: LlmCallStats[] = [];
    const find = makeDisputeFinder(mockModel({ disputes: [], unconfirmed: ["gross margin"] }), (s) => calls.push(s));
    expect(await find([{ text: "ARR is $5M", agent_id: "financial" }])).toEqual([]);
    expect(calls).toHaveLength(1);
    expect(calls[0]).toMatchObject({ inputTokens: 360, outputTokens: 90, finishReason: "stop" });
  });

  it("a reply cut off at the limit has no output, so the memo writer throws", async () => {
    const cut = new MockLanguageModelV4({
      doGenerate: async () => ({
        content: [{ type: "text" as const, text: '{"target": "North' }],
        finishReason: { unified: "length" as const, raw: "max_tokens" },
        usage: {
          inputTokens: { total: 120, noCache: 120, cacheRead: 0, cacheWrite: 0 },
          outputTokens: { total: 30, text: 30, reasoning: 0 },
        },
        warnings: [],
      }),
    });
    await expect(makeMemoWriter(cut)("briefing")).rejects.toThrow();
  });

  it("memo writer", async () => {
    const calls: LlmCallStats[] = [];
    const memo = { target: "Northwind", recommendation: "pass", thesis: "t" };
    const risk = { title: "ARR", detail: "d", evidence_ids: [1], confidence: 0.9 };
    const write = makeMemoWriter(mockModel({ ...memo, risks: [risk], strengths: [] }), (s) =>
      calls.push(s),
    );
    expect(await write("- audit")).toEqual({
      ...memo,
      findings: [{ title: "ARR", detail: "d", evidence: ["audit"], confidence: 0.9, kind: "risk" }],
    });
    expect(calls).toHaveLength(1);
    expect(calls[0].ms).toBeGreaterThanOrEqual(0);
    expect(calls[0]).toMatchObject({ inputTokens: 120, outputTokens: 30 });
  });
});
