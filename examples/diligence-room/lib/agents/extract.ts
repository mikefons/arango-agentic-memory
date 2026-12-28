/**
 * The LLM-backed claim extractor (DR-1). Given a document and a specialist's mandate, pull
 * out `{subject, predicate, value}` triples. Uses AI SDK `generateText` with a Zod object output
 * so the output is structured, not free text. This is the only place the model is invoked;
 * `runSpecialist` takes an `ExtractFn`, so tests inject a deterministic fake instead.
 */

import { generateText, Output, type LanguageModel } from "ai";
import { z } from "zod";
import type { SourceDoc } from "../fixtures/types";
import { agentCallOptions } from "../model";
import type { ExtractFn, Triple } from "./types";

/** Cap claims per document so a live run stays lean — a bloated claim pool slows the red-team's
 *  single cross-examination call to a crawl. Override with DILIGENCE_MAX_CLAIMS_PER_DOC. */
const MAX_CLAIMS_PER_DOC = Number(process.env.DILIGENCE_MAX_CLAIMS_PER_DOC ?? 6);

const ClaimSchema = z.object({
  claims: z
    .array(
      z.object({
        subject: z
          .string()
          .describe("The entity the claim is about, e.g. 'Northwind Robotics ARR'"),
        predicate: z.string().describe("A short relation, e.g. 'reported', 'is', 'owns'"),
        value: z.string().describe("The asserted fact/value, e.g. '$5.2M' or 'no litigation'"),
      }),
    )
    .describe("The distinct factual claims stated in the document."),
});

const SYSTEM =
  "You are a due-diligence analyst extracting verifiable claims from a source document. " +
  "Return only claims the document actually asserts — do not infer, speculate, or add outside " +
  "knowledge. Keep each claim atomic: one subject, one predicate, one value. A list the text gives " +
  "together is one value: write 'main suppliers — are: A, B, and C', never one 'main supplier — is' " +
  "claim per name, which would read as claims that contradict each other. Use the exact " +
  "figures and names from the text, but always write a company's or person's full name, even where " +
  "the text shortens it ('Northwind Robotics', not 'Northwind'; 'Orion Retail', not 'Orion'), and " +
  "state who is related to whom ('CFO of Northwind Robotics', not 'CFO'). Be selective: surface only the most material claims a " +
  "partner must know — specific figures, dates, named parties, and anything that could change " +
  "the investment decision. Skip boilerplate and restatements.";

/** Build an ExtractFn bound to a model. */
export function makeExtractor(model: LanguageModel): ExtractFn {
  return async (doc: SourceDoc, mandate: string): Promise<Triple[]> => {
    const { output } = await generateText({
      model,
      output: Output.object({ schema: ClaimSchema }),
      instructions: SYSTEM,
      ...agentCallOptions(),
      prompt:
        `Mandate: ${mandate}\n\n` +
        `Document (${doc.type}, source: ${doc.source}, as of ${doc.as_of}):\n${doc.text}\n\n` +
        `Extract at most the ${MAX_CLAIMS_PER_DOC} most material claims relevant to the mandate.`,
    });
    // Hard cap regardless of what the model returns.
    return output.claims.slice(0, MAX_CLAIMS_PER_DOC);
  };
}
