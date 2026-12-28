import { describe, expect, it, vi } from "vitest";
import { MockLanguageModelV4 } from "ai/test";
import { dedupeDisputes, disputeText, makeDisputeFinder, runRedTeam } from "../lib/agents/redteam";
import type { ClaimRecord, Dispute, DisputeFinder } from "../lib/agents/redteam";

const CLAIMS: ClaimRecord[] = [
  { agent_id: "financial", text: "Northwind ARR — reported: $8.0M. Source: Northwind management (as of 2026-01-15)." },
  { agent_id: "financial", text: "Northwind ARR — reported: $5.2M. Source: Brayton & Kell LLP (as of 2026-03-10)." },
  { agent_id: "legal", text: "Northwind litigation — no material litigation. Source: Northwind management." },
  { agent_id: "legal", text: "Vertex sued Northwind on 2026-01-28. Source: court records." },
];

describe("disputeText", () => {
  it("renders a self-describing red-team finding with winner/loser", () => {
    const d: Dispute = {
      subject: "Northwind ARR",
      kind: "temporal_drift",
      summary: "The audited March figure supersedes the January deck.",
      winner: "$5.2M",
      loser: "$8.0M",
      confidence: 0.9,
    };
    const text = disputeText(d);
    expect(text).toContain("RED-TEAM (temporal_drift)");
    expect(text).toContain("Northwind ARR");
    expect(text).toContain('Trust "$5.2M" over "$8.0M"');
  });
});

describe("runRedTeam (orchestration, LLM + core injected)", () => {
  it("finds disputes across the pooled claims and records every one", async () => {
    const find: DisputeFinder = async (claims) => {
      // A fake finder that emits the two disputes latent in the CLAIMS pool.
      expect(claims.length).toBe(CLAIMS.length);
      return [
        { subject: "Northwind ARR", kind: "temporal_drift", summary: "audited supersedes deck", winner: "$5.2M", loser: "$8.0M", confidence: 0.9 },
        { subject: "Northwind litigation", kind: "contradiction", summary: "court record refutes 'no litigation'", winner: "Vertex suit", loser: "no litigation", confidence: 0.85 },
      ];
    };

    const recorded: Dispute[] = [];
    const run = await runRedTeam({ claims: CLAIMS, find, record: async (d) => void recorded.push(d) });

    expect(run.claimsReviewed).toBe(CLAIMS.length);
    expect(run.disputes).toHaveLength(2);
    expect(recorded).toHaveLength(2);
    expect(recorded.map((d) => d.kind)).toEqual(["temporal_drift", "contradiction"]);
    // The finding's reliability is its confidence — high-confidence disputes weigh more.
    expect(recorded.every((d) => d.confidence > 0 && d.confidence <= 1)).toBe(true);
  });

  it("fails, and never calls the finder, when shared memory has no claims", async () => {
    let calls = 0;
    await expect(
      runRedTeam({
        claims: [],
        find: async () => {
          calls += 1;
          return [];
        },
        record: async () => undefined,
      }),
    ).rejects.toThrow(/no claims in shared memory/);
    expect(calls).toBe(0); // no model call is made on nothing
  });

  it("records nothing when the finder sees no disputes", async () => {
    let writes = 0;
    const run = await runRedTeam({
      claims: CLAIMS,
      find: async () => [],
      record: async () => void (writes += 1),
    });
    expect(run.disputes).toHaveLength(0);
    expect(writes).toBe(0);
  });
});

describe("runRedTeam — recording", () => {
  it("records findings concurrently, each exactly once", async () => {
    const disputes: Dispute[] = Array.from({ length: 9 }, (_, i) => ({
      subject: `s${i}`, kind: "contradiction", summary: "x", confidence: 0.5,
    }));
    let inFlight = 0;
    let peak = 0;
    const seen: string[] = [];
    const run = await runRedTeam({
      claims: CLAIMS,
      find: async () => disputes,
      record: async (d) => {
        inFlight += 1;
        peak = Math.max(peak, inFlight);
        await new Promise((r) => setTimeout(r, 5));
        seen.push(d.subject);
        inFlight -= 1;
      },
    });
    expect(run.disputes).toHaveLength(9);
    expect([...seen].sort()).toEqual(disputes.map((d) => d.subject).sort());
    expect(peak).toBeGreaterThan(1);
    expect(peak).toBeLessThanOrEqual(4);
  });

  it("batches all disputes into one recordMany call and skips it when none are found", async () => {
    const disputes: Dispute[] = [
      { subject: "Northwind ARR", kind: "temporal_drift", summary: "drift", confidence: 0.9 },
      { subject: "Vertex litigation", kind: "contradiction", summary: "suit", confidence: 0.85 },
    ];
    let calls = 0;
    let recorded: Dispute[] = [];
    const run = await runRedTeam({
      claims: CLAIMS,
      find: async () => disputes,
      recordMany: async (batch) => {
        calls += 1;
        recorded = batch;
      },
    });
    expect(calls).toBe(1);
    expect(recorded).toEqual(disputes);
    expect(run.disputes).toHaveLength(2);

    let emptyCalls = 0;
    await runRedTeam({
      claims: CLAIMS,
      find: async () => [],
      recordMany: async () => {
        emptyCalls += 1;
      },
    });
    expect(emptyCalls).toBe(0);
  });
});

describe("makeDisputeFinder — error propagation", () => {
  it("propagates model/timeout errors instead of silently returning []", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    try {
      const brokenModel = new MockLanguageModelV4({
        doGenerate: async () => {
          throw new Error("AbortError: timeout");
        },
      });
      const find = makeDisputeFinder(brokenModel);
      await expect(find(CLAIMS)).rejects.toThrow(/timeout/);
    } finally {
      spy.mockRestore();
    }
  });
});

describe("dedupeDisputes", () => {
  it("merges duplicate same-kind disputes on the same subject, keeping higher confidence", () => {
    const out = dedupeDisputes([
      { subject: "Northwind ARR", kind: "temporal_drift", summary: "short", confidence: 0.7 },
      { subject: "Northwind Robotics ARR", kind: "temporal_drift", summary: "audited $5.2M supersedes $8.0M", confidence: 0.95 },
    ]);
    expect(out).toHaveLength(1);
    expect(out[0].confidence).toBe(0.95);
    expect(out[0].summary).toContain("$5.2M");
  });

  it("keeps distinct kinds on the same subject and distinct subjects of the same kind", () => {
    const out = dedupeDisputes([
      { subject: "Northwind ARR", kind: "temporal_drift", summary: "drift", confidence: 0.9 },
      { subject: "Northwind ARR", kind: "reliability", summary: "reliability", confidence: 0.8 },
      { subject: "Vertex litigation", kind: "contradiction", summary: "suit", confidence: 0.85 },
      { subject: "Net revenue retention", kind: "contradiction", summary: "nrr", confidence: 0.75 },
    ]);
    expect(out).toHaveLength(4);
    expect(out.map((d) => d.confidence)).toEqual([0.9, 0.85, 0.8, 0.75]);
  });
});

describe("makeDisputeFinder — parallel groups", () => {
  it("runs all three category groups in parallel, aggregates stats, and merges results", async () => {
    let calls = 0;
    const responses = [
      { disputes: [{ subject: "Vertex litigation", kind: "contradiction", summary: "suit", confidence: 0.9 }], unconfirmed: [] },
      { disputes: [{ subject: "Northwind ARR", kind: "temporal_drift", summary: "drift", confidence: 0.95 }], unconfirmed: [] },
      { disputes: [{ subject: "Orion Retail", kind: "related_party", summary: "affiliate", confidence: 0.85 }], unconfirmed: [] },
    ];
    const mockModel = new MockLanguageModelV4({
      doGenerate: async () => {
        const idx = calls++;
        return {
          content: [{ type: "text" as const, text: JSON.stringify(responses[idx]) }],
          finishReason: { unified: "stop" as const, raw: "stop" },
          usage: {
            inputTokens: { total: 100, noCache: 100, cacheRead: 0, cacheWrite: 0 },
            outputTokens: { total: 50, text: 50, reasoning: 0 },
          },
          warnings: [],
        };
      },
    });

    let seenStats: { inputTokens?: number; outputTokens?: number; finishReason?: string } | undefined;
    const find = makeDisputeFinder(mockModel, (s) => {
      seenStats = s;
    });
    const disputes = await find(CLAIMS);

    expect(calls).toBe(3);
    expect(disputes.map((d) => d.kind)).toEqual(["temporal_drift", "contradiction", "related_party"]);
    expect(seenStats?.inputTokens).toBe(300);
    expect(seenStats?.outputTokens).toBe(150);
    expect(seenStats?.finishReason).toBe("stop");
  });
});

