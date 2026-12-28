import { describe, expect, it } from "vitest";
import { runSpecialist } from "../lib/agents/specialist";
import { specialist, specialists } from "../lib/agents/specialists";
import { chooseProvider } from "../lib/model";
import { claimFromDoc } from "../lib/claims";
import type { ExtractFn, StoreClaimFn, Triple } from "../lib/agents/types";

describe("chooseProvider", () => {
  it("prefers the Gateway when its key is present, else Anthropic, else defaults", () => {
    expect(chooseProvider({ AI_GATEWAY_API_KEY: "g", ANTHROPIC_API_KEY: "a" })).toBe("gateway");
    expect(chooseProvider({ ANTHROPIC_API_KEY: "a" })).toBe("anthropic");
    expect(chooseProvider({})).toBe("gateway");
  });
});

describe("specialist configs", () => {
  it("wires all four disciplines, each reading a non-empty slice of the data room", () => {
    const ids = specialists().map((s) => s.id);
    for (const id of ["financial", "legal", "technical", "market"] as const) {
      expect(ids, id).toContain(id);
      const cfg = specialist(id)!;
      expect(cfg.docs.length, `${id} docs`).toBeGreaterThan(0);
      expect(cfg.mandate.length, `${id} mandate`).toBeGreaterThan(20);
    }
  });

  it("gives each discipline a distinct mandate focus", () => {
    expect(specialist("financial")!.mandate.toLowerCase()).toContain("revenue");
    expect(specialist("legal")!.mandate.toLowerCase()).toContain("litigation");
    expect(specialist("technical")!.mandate.toLowerCase()).toContain("uptime");
    expect(specialist("market")!.mandate.toLowerCase()).toContain("competitive");
  });

  it("returns undefined for a role that is not a data-room specialist (e.g. redteam)", () => {
    expect(specialist("redteam")).toBeUndefined();
    expect(specialist("synthesis")).toBeUndefined();
  });
});

describe("runSpecialist (orchestration, LLM + core injected)", () => {
  it("extracts per document and stores every claim under the specialist's agent id", async () => {
    const fin = specialist("financial")!;
    // Deterministic fake extractor: one triple per doc, echoing its id so we can assert.
    const extract: ExtractFn = async (doc): Promise<Triple[]> => [
      { subject: `${doc.id}-subject`, predicate: "reported", value: "x" },
    ];

    const stored: { agent: string; docId: string; reliability: number }[] = [];
    const store: StoreClaimFn = async (agentId, doc, triple) => {
      // Mirror the route's provenance wiring so the test covers claimFromDoc too.
      const claim = claimFromDoc(doc, triple);
      stored.push({ agent: agentId, docId: doc.id, reliability: claim.source_reliability });
    };

    const run = await runSpecialist(fin, { extract, store });

    expect(run.specialist).toBe("financial");
    expect(run.docsRead).toBe(fin.docs.length);
    expect(run.claimsWritten).toBe(fin.docs.length); // one triple per doc
    // Every write is under the financial agent, and carries the source doc's reliability prior.
    expect(stored.every((s) => s.agent === "financial")).toBe(true);
    expect(stored.every((s) => s.reliability > 0 && s.reliability <= 1)).toBe(true);
    // The audited filing's claim outranks the pitch deck's for trust.
    const filing = stored.find((s) => s.docId === "filing-q4");
    const deck = stored.find((s) => s.docId === "deck-financials");
    expect(filing && deck && filing.reliability > deck.reliability).toBe(true);
  });

  it("writes nothing when extraction yields no triples", async () => {
    const fin = specialist("financial")!;
    const extract: ExtractFn = async () => [];
    let writes = 0;
    const store: StoreClaimFn = async () => {
      writes += 1;
    };
    const run = await runSpecialist(fin, { extract, store });
    expect(run.claimsWritten).toBe(0);
    expect(writes).toBe(0);
  });

  it("extracts documents concurrently but stores claims in deterministic doc order", async () => {
    // The financial specialist reads >1 doc, so a serial loop would never have >1 extraction
    // in flight. Track peak concurrency to prove the slice runs in parallel now.
    const fin = specialist("financial")!;
    let inFlight = 0;
    let peak = 0;
    const extract: ExtractFn = async (doc): Promise<Triple[]> => {
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      await new Promise((r) => setTimeout(r, 5)); // hold the slot so overlap is observable
      inFlight -= 1;
      return [{ subject: `${doc.id}-s`, predicate: "reported", value: "v" }];
    };
    const storedOrder: string[] = [];
    const store: StoreClaimFn = async (_agent, doc) => {
      storedOrder.push(doc.id);
    };

    const run = await runSpecialist(fin, { extract, store });

    expect(peak).toBeGreaterThan(1); // ran in parallel, not one-at-a-time
    // …yet output is deterministic: stored in the config's document order (mapLimit preserves it)
    expect(storedOrder).toEqual(fin.docs.map((d) => d.id));
    expect(run.claimsWritten).toBe(fin.docs.length);
  });
});

describe("runSpecialist — claim writes", () => {
  it("writes claims concurrently but never more than the store concurrency at once", async () => {
    const fin = specialist("financial")!;
    const extract: ExtractFn = async (doc): Promise<Triple[]> => [
      { subject: `${doc.id}-a`, predicate: "p", value: "1" },
      { subject: `${doc.id}-b`, predicate: "p", value: "2" },
    ];
    let inFlight = 0;
    let peak = 0;
    const store: StoreClaimFn = async () => {
      inFlight += 1;
      peak = Math.max(peak, inFlight);
      await new Promise((r) => setTimeout(r, 5));
      inFlight -= 1;
    };
    const run = await runSpecialist(fin, { extract, store });
    expect(run.claimsWritten).toBe(fin.docs.length * 2);
    expect(peak).toBeGreaterThan(1);
    expect(peak).toBeLessThanOrEqual(4);
  });

  it("batches every extracted claim into one storeMany call in deterministic doc order", async () => {
    const fin = specialist("financial")!;
    const extract: ExtractFn = async (doc): Promise<Triple[]> => [
      { subject: `${doc.id}-a`, predicate: "p", value: "1" },
      { subject: `${doc.id}-b`, predicate: "p", value: "2" },
    ];
    let batchCalls = 0;
    let docIds: string[] = [];
    const run = await runSpecialist(fin, {
      extract,
      storeMany: async (agentId, entries) => {
        expect(agentId).toBe("financial");
        batchCalls += 1;
        docIds = entries.map((e) => e.doc.id);
      },
    });
    expect(batchCalls).toBe(1);
    expect(run.claimsWritten).toBe(fin.docs.length * 2);
    expect(docIds).toEqual(fin.docs.flatMap((d) => [d.id, d.id]));
  });

  it("skips storeMany when extraction yields no triples", async () => {
    const fin = specialist("financial")!;
    let batchCalls = 0;
    const run = await runSpecialist(fin, {
      extract: async () => [],
      storeMany: async () => {
        batchCalls += 1;
      },
    });
    expect(run.claimsWritten).toBe(0);
    expect(batchCalls).toBe(0);
  });
});

