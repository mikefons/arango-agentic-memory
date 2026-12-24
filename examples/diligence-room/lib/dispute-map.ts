/**
 * Dispute ⇄ graph mapping (DR-3d) — kept pure so the cross-highlight is unit-testable.
 *
 * The red-team's disputes are prose ("Northwind ARR", winner "$5.2M (audited)", loser
 * "$8.0M (deck)"). The evidence graph is entities. The canned graph names the disputed values
 * ("$8.0M", "$5.2M"), but a live core may not: on spaCy it extracts only companies, people and
 * places, never amounts. So a node matches on the dispute's subject and values, or, if it is a named
 * party, on that name appearing in the summary ("Court record shows Vertex's $1.4M suit").
 */

import type { Dispute, DisputeKind } from "./agents/redteam";
import type { GraphViewNode } from "./room-state";

/** Presentation metadata per dispute kind (feed badge + accent). */
export interface DisputeKindMeta {
  label: string;
  glyph: string;
  /** CSS var name for the accent (defined in globals.css). */
  tone: "contradiction" | "temporal" | "reliability" | "related" | "stale";
}

export const DISPUTE_KIND: Record<DisputeKind, DisputeKindMeta> = {
  contradiction: { label: "Contradiction", glyph: "⚡", tone: "contradiction" },
  temporal_drift: { label: "Superseded", glyph: "↻", tone: "temporal" },
  reliability: { label: "Low-trust source", glyph: "◑", tone: "reliability" },
  related_party: { label: "Related party", glyph: "⚭", tone: "related" },
  stale: { label: "Stale", glyph: "◔", tone: "stale" },
};

// Tokens too common to be discriminating (the target itself + function words).
const STOP = new Set([
  "northwind",
  "robotics",
  "the",
  "a",
  "an",
  "of",
  "vs",
  "over",
  "and",
  "or",
  "is",
  "to",
  "by",
  "no",
  "not",
  "its",
  "on",
  "in",
  "at",
  "revenue", // too broad — "net revenue retention" vs "Orion Retail revenue"
]);

/** Normalize a phrase into discriminating tokens: lowercased, punctuation-stripped, len ≥ 2. */
export function terms(text: string): Set<string> {
  const out = new Set<string>();
  for (const raw of text.toLowerCase().split(/[^a-z0-9.]+/)) {
    const tok = raw.replace(/^\.+|\.+$/g, ""); // trim stray dots, keep internal (5.2m)
    if (tok.length >= 2 && !STOP.has(tok)) out.add(tok);
  }
  return out;
}

/** Drop the parenthetical source attribution — "$8.0M (deck)" → "$8.0M" — so a shared source
 *  word (deck, audit, management) doesn't bleed the highlight onto unrelated same-source claims. */
function stripSource(s: string): string {
  return s.replace(/\([^)]*\)/g, " ");
}

/** The dispute's discriminating terms — subject + the winner/loser *values* (source stripped). */
export function disputeTerms(d: Dispute): Set<string> {
  const t = new Set<string>();
  for (const part of [d.subject, stripSource(d.winner ?? ""), stripSource(d.loser ?? "")]) {
    for (const tok of terms(part)) t.add(tok);
  }
  return t;
}

const PARTY_LABELS = new Set(["Organization", "Person", "Location"]);

/** Capitalized words of the summary, so "Vertex's suit" names Vertex but "deck" names nothing. */
function namesIn(summary: string): Set<string> {
  return terms((summary.match(/\b[A-Z][A-Za-z0-9]+/g) ?? []).join(" "));
}

/** Graph nodes the dispute touches: a shared discriminating token, or a party the summary names
 *  by the first word of its name (prose says "Orion", the graph says "Orion Retail"). */
export function disputeNodeIds(d: Dispute, nodes: GraphViewNode[]): Set<string> {
  const want = disputeTerms(d);
  const named = namesIn(d.summary);
  const hits = new Set<string>();
  for (const n of nodes) {
    const nodeTerms = [...terms(n.name)];
    const first = nodeTerms[0];
    if (
      nodeTerms.some((tok) => want.has(tok)) ||
      (first !== undefined && PARTY_LABELS.has(n.label) && named.has(first))
    ) {
      hits.add(n.id);
    }
  }
  return hits;
}

/** The nodes to light, or null to leave the graph as it is: with no match, dimming everything
 *  outside the cluster would blank the whole graph. */
export function highlightIds(d: Dispute | null | undefined, nodes: GraphViewNode[]): Set<string> | null {
  if (!d) return null;
  const ids = disputeNodeIds(d, nodes);
  return ids.size > 0 ? ids : null;
}
