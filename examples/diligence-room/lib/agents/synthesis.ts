/**
 * The synthesis agent (DR-1d) — turns the team's shared memory into the deliverable.
 *
 * It reads every red-team dispute and primes across the specialists (read_agent_ids/MA-3) to get
 * one briefing, then writes an **investment memo**: a recommendation, a thesis, and a set
 * of findings each carrying an *evidence chain* (the claims/sources behind it) — so every
 * conclusion traces back to shared, provenance-tagged memory, not the model's imagination.
 *
 * The LLM (memo writer) is injected, so orchestration is unit-testable without a key.
 */

import { generateText, Output, type LanguageModel } from "ai";
import { z } from "zod";
import { agentCallOptions } from "../model";
import { llmStats, type OnLlmCall } from "./llm-stats";

export type Recommendation = "proceed" | "proceed_with_conditions" | "pass";

export interface Finding {
  title: string;
  /** "risk" (a red flag) or "strength". */
  kind: "risk" | "strength";
  detail: string;
  /** The evidence chain: the claims/sources that ground this finding. */
  evidence: string[];
  /** 0..1 confidence, informed by source reliability + corroboration. */
  confidence: number;
}

export interface Memo {
  target: string;
  recommendation: Recommendation;
  thesis: string;
  findings: Finding[];
}

/** Writes a memo from a primed briefing. LLM-backed in prod, faked in tests. */
export type MemoWriter = (briefing: string) => Promise<Memo>;

const FindingSchema = z.object({
  title: z.string(),
  detail: z.string().describe("One or two concise sentences summarizing the finding and impact."),
  // DR-7: cite 1-based [N] indices instead of repeating claim prose — cuts output tokens ~50%
  // and guarantees every evidence chain item comes verbatim from shared memory.
  evidence_ids: z
    .array(z.number().int().min(1))
    .describe("1-based [N] indices of the briefing items that ground this finding."),
  confidence: z.number().min(0).max(1),
});

// Risks and strengths are separate lists so that "no strengths" is an empty list. In one mixed list
// the model wrote a filler strength into nearly every memo.
const MemoSchema = z.object({
  target: z.string(),
  recommendation: z.enum(["proceed", "proceed_with_conditions", "pass"]),
  thesis: z.string().describe("Two or three sentences: the investment thesis and the verdict."),
  risks: z.array(FindingSchema).describe("The material red flags, each with its evidence_ids."),
  strengths: z
    .array(FindingSchema)
    .describe("Confirmed reasons to invest, each with its evidence_ids. Empty if there are none."),
});

const SYSTEM =
  "You are the partner writing the investment memo for a due-diligence deal. You are given a " +
  "numbered briefing assembled from the deal team's shared memory: the specialists' claims and the " +
  "red-team's disputes, each tagged with [N], its source, and reliability. Write a decision-useful " +
  "memo. Ground every finding in the briefing by citing the [N] numbers in `evidence_ids` — do not " +
  "copy the claim text into evidence. Prefer audited/high-trust and later-dated facts over " +
  "management claims. Lead with the risks the red-team surfaced. A strength is a reason to invest " +
  "that still stands once every dispute is resolved, and that an auditor, a signed contract, a " +
  "customer record or an independent test supports. Give the confirmed figure, not management's. " +
  "Who owns the company, how good the records are, and what only management, a press release or a " +
  "blog says are not strengths. If nothing qualifies, list none. Do not invent facts not present " +
  "in the briefing.";

export interface IndexedBriefing {
  /** Briefing with every evidence item prefixed by `[1]`, `[2]`, … for compact citation. */
  numbered: string;
  /** 0-based array of verbatim item texts (`items[id - 1]` for 1-based `[id]`). */
  items: string[];
}

/** Number every bullet line in a briefing (`- text` → `[N] text`) so the memo model outputs short
 *  integer indices instead of repeating claim prose. Falls back to numbering non-heading lines if
 *  the briefing has no bullets. */
export function indexBriefing(briefing: string): IndexedBriefing {
  const lines = briefing.split("\n");
  const hasBullets = lines.some((l) => /^\s*-\s+/.test(l));
  const items: string[] = [];
  const numbered = lines
    .map((line) => {
      if (hasBullets) {
        const m = line.match(/^(\s*)-\s+(.+)$/);
        if (!m) return line;
        items.push(m[2].trim());
        return `${m[1]}[${items.length}] ${m[2].trim()}`;
      }
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) return line;
      items.push(trimmed);
      return `[${items.length}] ${trimmed}`;
    })
    .join("\n");
  return { numbered, items };
}

/** Expand 1-based `[N]` indices back into verbatim memory strings, deduplicating and dropping
 *  out-of-range ids so no fabricated evidence can enter the memo. */
export function expandEvidence(ids: number[], items: string[]): string[] {
  const seen = new Set<number>();
  const out: string[] = [];
  for (const id of ids) {
    if (!Number.isInteger(id) || id < 1 || id > items.length || seen.has(id)) continue;
    seen.add(id);
    out.push(items[id - 1]);
  }
  return out;
}

/** Build a MemoWriter bound to a model. */
export function makeMemoWriter(model: LanguageModel, onCall?: OnLlmCall): MemoWriter {
  return async (briefing: string): Promise<Memo> => {
    const { numbered, items } = indexBriefing(briefing);
    const started = Date.now();
    const result = await generateText({
      model,
      output: Output.object({ schema: MemoSchema }),
      instructions: SYSTEM,
      ...agentCallOptions(),
      prompt: `Deal-team briefing (from shared memory):\n${numbered}\n\nWrite the investment memo.`,
    });
    onCall?.(llmStats(Date.now() - started, result));
    const { risks, strengths, ...memo } = result.output;
    const expand = (
      list: typeof risks,
      kind: "risk" | "strength",
    ): Finding[] =>
      list.map(({ evidence_ids, ...rest }) => ({
        ...rest,
        kind,
        evidence: expandEvidence(evidence_ids, items),
      }));
    return {
      ...memo,
      findings: [...expand(risks, "risk"), ...expand(strengths, "strength")],
    };
  };
}

/** Run synthesis: turn a primed briefing into the memo. */
export async function runSynthesis(briefing: string, write: MemoWriter): Promise<Memo> {
  // A memo written from an empty briefing is invented. Fail the step instead.
  if (!briefing.trim()) {
    throw new Error("the team briefing is empty — shared memory had nothing to write a memo from");
  }
  return write(briefing);
}

/** One-line executive summary of a memo, for the war-room header / MA-4 capture. */
export function memoHeadline(memo: Memo): string {
  const risks = memo.findings.filter((f) => f.kind === "risk").length;
  return `${memo.target}: ${memo.recommendation.replace(/_/g, " ")} — ${risks} risk(s) flagged.`;
}
