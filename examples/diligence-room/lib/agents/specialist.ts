/**
 * The specialist orchestrator (DR-1). Runs one specialist over its slice of the data room:
 * for each document, extract claim triples and write each to the Room's shared memory under
 * the specialist's own `agent_id` (MA-2 provenance) with the document's reliability prior
 * (CC-*). Both the extractor and the store fn are injected, so this is fully unit-testable
 * without an LLM or a running core.
 */

import { mapLimit } from "../concurrency";
import type {
  SpecialistConfig,
  SpecialistRun,
  ExtractFn,
  StoreClaimFn,
  StoreClaimsFn,
} from "./types";

// Per-document extraction is an independent LLM call, so run the slice concurrently (bounded)
// rather than one doc at a time — that serial loop was the slow part of a run (the app-level
// version of the core's IN-7 extraction pool). Override the fan-out with
// DILIGENCE_EXTRACT_CONCURRENCY; keep it modest so a big data room doesn't trip provider limits.
const EXTRACT_CONCURRENCY = Number(process.env.DILIGENCE_EXTRACT_CONCURRENCY ?? 5);

// Fallback per-claim write concurrency when a caller injects `store` instead of `storeMany`.
const STORE_CONCURRENCY = Number(process.env.DILIGENCE_STORE_CONCURRENCY ?? 4);

export type SpecialistDeps =
  | { extract: ExtractFn; storeMany: StoreClaimsFn; store?: StoreClaimFn }
  | { extract: ExtractFn; store: StoreClaimFn; storeMany?: StoreClaimsFn };

export async function runSpecialist(
  config: SpecialistConfig,
  deps: SpecialistDeps,
): Promise<SpecialistRun> {
  // Extract every document concurrently; `mapLimit` preserves input order, so the claim list
  // (and the order writes start in) stays deterministic doc order.
  const perDoc = await mapLimit(config.docs, EXTRACT_CONCURRENCY, async (doc) => ({
    doc,
    triples: await deps.extract(doc, config.mandate),
  }));

  const entries = perDoc.flatMap(({ doc, triples }) =>
    triples.map((triple) => ({ doc, triple })),
  );
  const claims: SpecialistRun["claims"] = entries.map(({ doc, triple }) => ({
    doc: doc.id,
    triple,
  }));

  if (entries.length > 0) {
    if (deps.storeMany) {
      await deps.storeMany(config.id, entries);
    } else if (deps.store) {
      await mapLimit(entries, STORE_CONCURRENCY, ({ doc, triple }) =>
        deps.store!(config.id, doc, triple),
      );
    }
  }

  return {
    specialist: config.id,
    docsRead: config.docs.length,
    claimsWritten: claims.length,
    claims,
  };
}
