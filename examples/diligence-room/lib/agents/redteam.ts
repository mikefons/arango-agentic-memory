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
import { terms } from "../dispute-map";
import { llmStats, type LlmCallStats, type OnLlmCall } from "./llm-stats";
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

/** Records all disputes in one bulk write (`POST /v1/store_many`). */
export type RecordDisputesFn = (disputes: Dispute[]) => Promise<void>;

export interface RedTeamRun {
  claimsReviewed: number;
  disputes: Dispute[];
}

interface DisputeGroup {
  kinds: readonly [DisputeKind, ...DisputeKind[]];
  guidance: string;
}

// DR-7: split red-team into three balanced parallel calls over the full claim pool. Each sees
// every specialist's claims (keeping full cross-specialist visibility) while cutting output tokens
// per call by ~3x, bringing wall time well under the 60s abort limit.
const DISPUTE_GROUPS: readonly DisputeGroup[] = [
  {
    kinds: ["contradiction"],
    guidance:
      "- contradiction: two claims assert incompatible values for the same subject, even if the " +
      "matter is still open. A source that is silent or vague about it contradicts nothing.",
  },
  {
    kinds: ["temporal_drift", "reliability"],
    guidance:
      "- temporal_drift: a later-dated source supersedes an earlier claim (prefer the later/audited one).\n" +
      "- reliability: a low-trust source (blog, management deck) overstates vs a high-trust one (audited filing, signed contract).",
  },
  {
    kinds: ["related_party", "stale"],
    guidance:
      "- related_party: a 'customer' or counterparty is secretly owned by or affiliated with an investor/officer.\n" +
      "- stale: a dated count of the company's current operations (sites, regions, staff) that no later " +
      "source confirms or refutes — flag as unverified-current.",
  },
];

function schemaForGroup(kinds: readonly [DisputeKind, ...DisputeKind[]]) {
  return z.object({
    disputes: z
      .array(
        z.object({
          subject: z.string().describe("The entity the dispute concerns, e.g. 'Northwind ARR'"),
          kind: z.enum(kinds),
          summary: z.string().describe("One concise sentence: what the discrepancy is and the resolution."),
          winner: z.string().optional().describe("The value/claim to trust."),
          loser: z.string().optional().describe("The value/claim it supersedes or contradicts."),
          confidence: z.number().min(0).max(1),
        }),
      )
      .describe("Every material discrepancy of the requested kind(s) found across the claims."),
    // Read by nobody: it gives the model somewhere to put these. Without it, it files them as disputes
    // with an invented opposing claim.
    unconfirmed: z
      .array(z.string())
      .describe("Subjects of claims that only lack support, with no claim in the list against them."),
  });
}

function systemForGroup(group: DisputeGroup): string {
  return (
    "You are the red-team on a due-diligence deal. You are given the claims that specialist " +
    "analysts wrote to shared memory, each tagged with its source and an 'as of' date. Report ONLY " +
    `discrepancies of kind: ${group.kinds.join(", ")}.\n` +
    `${group.guidance}\n` +
    "A claim that merely lacks support, with no claim in the list against it, is not a dispute: put it " +
    "under unconfirmed. A denial that another source contradicts is a dispute, never unconfirmed.\n" +
    "Only raise disputes grounded in the claims provided. For each, name the winner and loser and " +
    "your confidence. Keep each summary to one concise sentence. Do not invent facts."
  );
}

/** True when two disputes concern the same subject (discriminating-term overlap). */
function overlappingSubject(a: string, b: string): boolean {
  const ta = terms(a);
  const tb = terms(b);
  if (ta.size === 0 || tb.size === 0) return a.trim().toLowerCase() === b.trim().toLowerCase();
  for (const t of ta) {
    if (tb.has(t)) return true;
  }
  return false;
}

/** Deduplicate disputes of the same kind targeting the same subject, keeping the higher-confidence
 *  (then longer-summary) entry. Distinct kinds on the same subject are kept intact. */
export function dedupeDisputes(disputes: Dispute[]): Dispute[] {
  const kept: Dispute[] = [];
  for (const d of disputes) {
    const idx = kept.findIndex((k) => k.kind === d.kind && overlappingSubject(k.subject, d.subject));
    if (idx === -1) {
      kept.push(d);
      continue;
    }
    const prev = kept[idx];
    if (d.confidence > prev.confidence || (d.confidence === prev.confidence && d.summary.length > prev.summary.length)) {
      kept[idx] = d;
    }
  }
  return kept.sort((a, b) => b.confidence - a.confidence);
}

/** Combine per-group LLM stats into one wall-time + summed-tokens summary for logs. */
function combineStats(wallMs: number, parts: LlmCallStats[]): LlmCallStats {
  const inVals = parts.map((p) => p.inputTokens).filter((v): v is number => v !== undefined);
  const outVals = parts.map((p) => p.outputTokens).filter((v): v is number => v !== undefined);
  const finishReason =
    parts.find((p) => p.finishReason === "length")?.finishReason ??
    parts.find((p) => p.finishReason && p.finishReason !== "stop")?.finishReason ??
    parts[0]?.finishReason;
  return {
    ms: wallMs,
    inputTokens: inVals.length > 0 ? inVals.reduce((a, b) => a + b, 0) : undefined,
    outputTokens: outVals.length > 0 ? outVals.reduce((a, b) => a + b, 0) : undefined,
    finishReason,
  };
}

/** Build a DisputeFinder bound to a model (DR-7: 3 parallel category groups over the full pool). */
export function makeDisputeFinder(model: LanguageModel, onCall?: OnLlmCall): DisputeFinder {
  return async (claims: ClaimRecord[]): Promise<Dispute[]> => {
    const rendered = claims
      .map((c, i) => `${i + 1}. [${c.agent_id ?? "?"}] ${c.text}`)
      .join("\n");
    const started = Date.now();
    try {
      const results = await Promise.all(
        DISPUTE_GROUPS.map(async (group) => {
          const callStart = Date.now();
          const result = await generateText({
            model,
            output: Output.object({ schema: schemaForGroup(group.kinds) }),
            instructions: systemForGroup(group),
            ...agentCallOptions(),
            // Each parallel group returns ~1/3 of the disputes, so 4096 is generous headroom.
            maxOutputTokens: 4096,
            prompt: `Claims in shared memory:\n${rendered}\n\nFind every ${group.kinds.join(" / ")} dispute.`,
          });
          return {
            disputes: result.output.disputes as Dispute[],
            stats: llmStats(Date.now() - callStart, result),
          };
        }),
      );
      onCall?.(combineStats(Date.now() - started, results.map((r) => r.stats)));
      return dedupeDisputes(results.flatMap((r) => r.disputes));
    } catch (err) {
      // Never swallow a red-team failure into []: an empty dispute list would pass redteam as "ok"
      // and let synthesis write a clean memo with zero cross-examination. Log and propagate so the
      // workflow marks redteam failed and skips synthesis.
      console.error("[red-team] dispute finder failed:", err);
      throw err;
    }
  };
}

/** Run the red-team: gather claims → find disputes → record them as findings. */
export async function runRedTeam(
  deps:
    | { claims: ClaimRecord[]; find: DisputeFinder; recordMany: RecordDisputesFn; record?: RecordDisputeFn }
    | { claims: ClaimRecord[]; find: DisputeFinder; record: RecordDisputeFn; recordMany?: RecordDisputesFn },
): Promise<RedTeamRun> {
  // An empty pool means the specialists' claims are not readable yet (typically the core's write
  // queue has not drained), not that the deal is clean. Reporting "0 disputes" there would look
  // like a result, so fail the step instead and let the run say why.
  if (deps.claims.length === 0) {
    throw new Error(
      "no claims in shared memory — the specialists' writes may not have committed (is the core's write queue draining?)",
    );
  }
  const disputes = await deps.find(deps.claims);
  if (disputes.length > 0) {
    if (deps.recordMany) {
      await deps.recordMany(disputes);
    } else if (deps.record) {
      // Fallback per-dispute concurrency when a caller injects `record` instead of `recordMany`.
      await mapLimit(disputes, 4, (d) => deps.record!(d));
    }
  }
  return { claimsReviewed: deps.claims.length, disputes };
}

/** Canonical memory content for a recorded dispute (inherited by synthesis, MA-4). */
export function disputeText(d: Dispute): string {
  const vs = d.winner && d.loser ? ` Trust "${d.winner}" over "${d.loser}".` : "";
  return `RED-TEAM (${d.kind}): ${d.subject} — ${d.summary}${vs}`;
}
