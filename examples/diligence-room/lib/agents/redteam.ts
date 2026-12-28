/**
 * The red-team agent (DR-1c) — the demo's showstopper.
 *
 * Unlike the specialists, the red-team reads no documents. It reads the *shared memory* — every
 * specialist's claims, across their agent_ids (MA-2) — and hunts for what no single specialist
 * could see: claims that CONTRADICT each other, claims a later source SUPERSEDES, low-trust
 * claims that overstate vs a high-trust one, hidden RELATED-PARTY links, and STALE claims. Each
 * dispute it finds is written back to memory under its own agent_id (MA-4 capture) so the
 * synthesis agent inherits the reasoning, not just the raw facts.
 *
 * The LLM (dispute finder) and the core (gather + record) are both injected, so the
 * orchestration is unit-testable without a key or a running core.
 */

import { generateText, Output, type LanguageModel } from "ai";
import { z } from "zod";
import { mapLimit } from "../concurrency";
import { llmStats, type OnLlmCall } from "./llm-stats";
import { agentCallOptions } from "../model";

/** The kinds of dispute the red-team can raise (mirror the planted-defect kinds). */
export type DisputeKind =
  | "contradiction"
  | "temporal_drift"
  | "reliability"
  | "related_party"
  | "stale";

export interface Dispute {
  subject: string;
  kind: DisputeKind;
  /** What the red-team concluded — the finding the memo will carry. */
  summary: string;
  /** The claim/value the red-team trusts (higher reliability or later date), if any. */
  winner?: string;
  /** The claim/value it is superseded/contradicted by, if any. */
  loser?: string;
  /** 0..1 confidence in the finding — becomes the reliability of the recorded finding. */
  confidence: number;
}

/** A claim as seen in memory (from a retrieve hit): its text + who wrote it. */
export interface ClaimRecord {
  text: string;
  agent_id?: string;
}

/** Finds disputes across a set of claims. LLM-backed in prod, faked in tests. */
export type DisputeFinder = (claims: ClaimRecord[]) => Promise<Dispute[]>;

/** Records one dispute as a red-team finding in shared memory. */
export type RecordDisputeFn = (d: Dispute) => Promise<void>;

export interface RedTeamRun {
  claimsReviewed: number;
  disputes: Dispute[];
}

const DisputeSchema = z.object({
  disputes: z
    .array(
      z.object({
        subject: z.string().describe("The entity the dispute concerns, e.g. 'Northwind ARR'"),
        kind: z.enum(["contradiction", "temporal_drift", "reliability", "related_party", "stale"]),
        summary: z.string().describe("One sentence: what the discrepancy is and the resolution."),
        winner: z.string().optional().describe("The value/claim to trust."),
        loser: z.string().optional().describe("The value/claim it supersedes or contradicts."),
        confidence: z.number().min(0).max(1),
      }),
    )
    .describe("Every material discrepancy found across the claims."),
  // Read by nobody: it gives the model somewhere to put these. Without it, it files them as disputes
  // with an invented opposing claim.
  unconfirmed: z
    .array(z.string())
    .describe("Subjects of claims that only lack support, with no claim in the list against them."),
});

const SYSTEM =
  "You are the red-team on a due-diligence deal. You are given the claims that specialist " +
  "analysts wrote to shared memory, each tagged with its source and an 'as of' date. Find every " +
  "material discrepancy a partner must know before investing:\n" +
  "- contradiction: two claims assert incompatible values for the same subject, even if the matter " +
  "is still open. A source that is silent or vague about it contradicts nothing.\n" +
  "- temporal_drift: a later-dated source supersedes an earlier claim (prefer the later/audited one).\n" +
  "- reliability: a low-trust source (blog, management deck) overstates vs a high-trust one (audited filing, signed contract).\n" +
  "- related_party: a 'customer' or counterparty is secretly owned by or affiliated with an investor/officer.\n" +
  "- stale: a dated count of the company's current operations (sites, regions, staff) that no later " +
  "source confirms or refutes — flag as unverified-current.\n" +
  "A claim that merely lacks support, with no claim in the list against it, is not a dispute: put it " +
  "under unconfirmed. A denial that another source contradicts is a dispute, never unconfirmed.\n" +
  "Only raise disputes grounded in the claims provided. For each, name the winner and loser and " +
  "your confidence. Do not invent facts.";

/** Build a DisputeFinder bound to a model. */
export function makeDisputeFinder(model: LanguageModel, onCall?: OnLlmCall): DisputeFinder {
  return async (claims: ClaimRecord[]): Promise<Dispute[]> => {
    const rendered = claims
      .map((c, i) => `${i + 1}. [${c.agent_id ?? "?"}] ${c.text}`)
      .join("\n");
    try {
      const started = Date.now();
      const result = await generateText({
        model,
        output: Output.object({ schema: DisputeSchema }),
        instructions: SYSTEM,
        ...agentCallOptions(),
        // Bounds a runaway reply. Keep it far above a real one (about 3,300 tokens for 18
        // disputes): a reply cut off here is not valid JSON, and every dispute in it is lost.
        maxOutputTokens: 8192,
        prompt: `Claims in shared memory:\n${rendered}\n\nFind the disputes.`,
      });
      onCall?.(llmStats(Date.now() - started, result));
      return result.output.disputes;
    } catch (err) {
      // The red-team is one big structured-output call (small model, whole claim pool, 60s abort) —
      // the campaign's most fragile step. Degrade instead of hard-failing: log the real cause
      // (schema/truncation vs timeout vs provider) to the server so it's visible in the platform
      // logs, and return no disputes so the run still reaches synthesis and produces a memo.
      console.error("[red-team] dispute finder failed:", err);
      return [];
    }
  };
}

/** Run the red-team: gather claims → find disputes → record each as a finding. */
export async function runRedTeam(deps: {
  claims: ClaimRecord[];
  find: DisputeFinder;
  record: RecordDisputeFn;
}): Promise<RedTeamRun> {
  // An empty pool means the specialists' claims are not readable yet (typically the core's write
  // queue has not drained), not that the deal is clean. Reporting "0 disputes" there would look
  // like a result, so fail the step instead and let the run say why.
  if (deps.claims.length === 0) {
    throw new Error(
      "no claims in shared memory — the specialists' writes may not have committed (is the core's write queue draining?)",
    );
  }
  const disputes = await deps.find(deps.claims);
  // Findings are independent writes; record them with bounded concurrency (see specialist.ts).
  await mapLimit(disputes, 4, (d) => deps.record(d));
  return { claimsReviewed: deps.claims.length, disputes };
}

/** Canonical memory content for a recorded dispute (inherited by synthesis, MA-4). */
export function disputeText(d: Dispute): string {
  const vs = d.winner && d.loser ? ` Trust "${d.winner}" over "${d.loser}".` : "";
  return `RED-TEAM (${d.kind}): ${d.subject} — ${d.summary}${vs}`;
}
