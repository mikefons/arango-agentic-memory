/**
 * Content for the "How it works" page: one real claim (Northwind's ARR) followed from the documents
 * to the memo. Pure data and helpers. The snippets are shortened from the code they name, and
 * test/explainer.test.ts checks each `anchors` line against that file so they cannot drift.
 */

import { RELIABILITY } from "./fixtures/reliability";
import { GOLDEN_DISPUTES, GOLDEN_MEMO } from "./fixtures/golden/run";
import searchJson from "./fixtures/golden/search.json";

export type Layer = "agents" | "core" | "database";

export const LAYERS: { id: Layer; label: string }[] = [
  { id: "agents", label: "Agent code" },
  { id: "core", label: "Core API" },
  { id: "database", label: "Database query" },
];

export interface Snippet {
  code: string;
  /** Repo-relative file the snippet is shortened from. */
  source: string;
  /** Text that must appear in both the snippet and `source`. */
  anchors: string[];
}

export type NodeId =
  | "financial" | "legal" | "technical" | "market" | "redteam" | "synthesis"
  | "queue" | "embed" | "extract" | "read"
  | "deck-claim" | "audit-claim" | "arr" | "deck-value" | "audit-value" | "northwind" | "dispute";

export type FlowTone = "write" | "store" | "finding";

export interface Flow {
  path: string;
  tone: FlowTone;
}

export type Activity = "documents" | "belief" | "search" | "finding" | "evidence";

export interface ExplainerStep {
  id: string;
  title: string;
  /** What is happening, for the diagram's caption. */
  action: string;
  body: string;
  activity?: Activity;
  /** The layer whose code shows first. */
  layer: Layer;
  snippets: Partial<Record<Layer, Snippet>>;
  active: NodeId[];
  flows: Flow[];
}

const ROOM = "examples/diligence-room/lib";
const CORE = "core/src/arango_memory";

export const STEPS: ExplainerStep[] = [
  {
    id: "read",
    title: "Two documents, two different answers",
    action: "Agents read",
    body:
      "Northwind Robotics wants $40M. Its pitch deck and its audited accounts disagree about annual " +
      "recurring revenue (ARR). The Financial agent reads both and pulls out short, checkable claims. " +
      "It doesn’t have to settle the conflict.",
    activity: "documents",
    layer: "agents",
    snippets: {
      agents: {
        source: `${ROOM}/agents/extract.ts`,
        anchors: ["output: Output.object({ schema: ClaimSchema }),", "instructions: SYSTEM,", "await generateText({"],
        code: `const { output } = await generateText({
  model,
  output: Output.object({ schema: ClaimSchema }),
  instructions: SYSTEM,
  prompt: \`Mandate: \${mandate}\\n\\n\${doc.text}\`,
});

// → { subject: "Northwind Robotics FY2025 ARR",
//     predicate: "closed at", value: "$8.0M" }`,
      },
    },
    active: ["financial"],
    flows: [
      { path: "M190 28 L52 54", tone: "write" },
      { path: "M250 28 L62 58", tone: "write" },
    ],
  },
  {
    id: "write",
    title: "The agent hands its claims to the core",
    action: "Agent writes",
    body:
      "All of the agent’s claims go in one request. Each carries who found it, when it was true and how " +
      "far to trust the source. The core queues them and answers straight away, so four specialists can " +
      "write at once.",
    layer: "core",
    snippets: {
      agents: {
        source: `${ROOM}/core.ts`,
        anchors: ["content: claimText(claim),", "source_reliability: claim.source_reliability,", "memory().storeMany("],
        code: `await memory().storeMany({
  ctx: { tenant_id: "room:northwind",
         agent_id: "financial", access_level: "write" },
  items: claims.map((claim) => ({
    content: claimText(claim),
    source_reliability: claim.source_reliability,
    event_time: claim.as_of,
  })),
  sync: false,
});`,
      },
      core: {
        source: `${CORE}/api/app.py`,
        anchors: ["/v1/store_many", "source_reliability", "event_time"],
        code: `POST /v1/store_many
{ "ctx": { "tenant_id": "room:northwind",
           "agent_id": "financial", "access_level": "write" },
  "items": [
    { "content": "Northwind Robotics FY2025 ARR — closed at: $8.0M. …",
      "source_reliability": ${RELIABILITY.pitch_deck}, "event_time": "2026-01-15" },
    { "content": "Northwind Robotics total recognized revenue … $5.2M …",
      "source_reliability": ${RELIABILITY.audited_filing}, "event_time": "2026-03-10" }
  ] }

// ← { "status": "queued", "count": 2, … }`,
      },
    },
    active: ["financial", "queue"],
    flows: [{ path: "M40 90 L58 134", tone: "write" }],
  },
  {
    id: "store",
    title: "Sentences become a graph",
    action: "Core stores",
    body:
      "A worker embeds each claim, extracts the names and figures in it, and saves everything to ArangoDB. " +
      "Documents, vectors and graph edges live in one database. Both ARR claims stay on record, each with " +
      "its date and source.",
    activity: "belief",
    layer: "database",
    snippets: {
      database: {
        source: `${CORE}/ingest/entities.py`,
        anchors: ["UPSERT { _key: row.key }", "mention_count: OLD.mention_count + row.count,", "IN entities", "INSERT doc INTO mentions"],
        code: `FOR row IN @rows
  UPSERT { _key: row.key }
  INSERT row.doc
  UPDATE {
    mention_count: OLD.mention_count + row.count,
    reliability_sum: OLD.reliability_sum + row.rel_sum,
    belief: OLD.confidence * (1 - POW(1 - @base,
              OLD.reliability_sum + row.rel_sum))
  } IN entities

// link each claim to what it names
FOR doc IN @mentions
  INSERT doc INTO mentions`,
      },
    },
    active: ["queue", "embed", "extract", "deck-claim", "audit-claim", "arr", "deck-value", "audit-value", "northwind"],
    flows: [
      { path: "M110 152 L118 152", tone: "write" },
      { path: "M216 152 L223 152", tone: "write" },
      { path: "M155 170 L75 238", tone: "store" },
      { path: "M272 170 L240 288", tone: "store" },
    ],
  },
  {
    id: "flush",
    title: "Nobody reads until every write has landed",
    action: "Core waits",
    body:
      "Writes are queued, so the next agent could arrive too early and miss a claim. The room calls flush, " +
      "which waits for the queue to empty and the search index to catch up. Then the core ranks the " +
      "entities and groups related ones.",
    layer: "core",
    snippets: {
      agents: {
        source: `${ROOM}/agents/live.ts`,
        anchors: ["await Promise.allSettled([salience(roomId), community(roomId)]);"],
        code: `await flush(roomId, "synthesis", 30000);

await Promise.allSettled([salience(roomId), community(roomId)]);`,
      },
      core: {
        source: `${CORE}/api/app.py`,
        anchors: ["/v1/flush", "timeout_ms", '"flushed"'],
        code: `POST /v1/flush
{ "ctx": { "tenant_id": "room:northwind",
           "agent_id": "synthesis" },
  "timeout_ms": 30000 }

// ← { "status": "flushed", "pending": 0 }`,
      },
      database: {
        source: `${CORE}/retrieve/search.py`,
        anchors: ["SEARCH doc.tenant_id == @tenant_id OPTIONS {", "waitForSync: true"],
        code: `FOR doc IN memory_search_view
  SEARCH doc.tenant_id == @tenant_id OPTIONS { waitForSync: true }
  LIMIT 1 RETURN 1`,
      },
    },
    active: ["queue", "deck-claim", "audit-claim"],
    flows: [
      { path: "M52 170 L52 236", tone: "store" },
      { path: "M78 236 L78 172", tone: "write" },
    ],
  },
  {
    id: "challenge",
    title: "The red-team sees what everyone wrote",
    action: "Red-team reads, then writes",
    body:
      "The red-team never opens the documents. It lists every specialist’s claims from shared memory, so a " +
      "search ranking can’t hide one. It spots that the later, audited figure replaces the deck’s, then " +
      "saves that finding for the next agent.",
    activity: "finding",
    layer: "database",
    snippets: {
      agents: {
        source: `${ROOM}/core.ts`,
        anchors: ["const { memories } = await memory().memories({", "agent_ids: SPECIALIST_AGENTS,"],
        code: `const { memories } = await memory().memories({
  tenant_id: "room:northwind",
  agent_ids: SPECIALIST_AGENTS,
  limit: 250,
});
const disputes = await find(memories);
await storeClaims(roomId, "redteam", findings, { note: true });`,
      },
      core: {
        source: `${CORE}/api/app.py`,
        anchors: ["/v1/memories", "agent_ids", "limit"],
        code: `GET /v1/memories?tenant_id=room:northwind
    &agent_ids=financial&agent_ids=legal
    &agent_ids=technical&agent_ids=market&limit=250

// ← { "memories": [
//     { "text": "Northwind Robotics FY2025 ARR — closed at: $8.0M. …",
//       "agent_id": "financial", … }, … ] }`,
      },
      database: {
        source: `${CORE}/memory_api.py`,
        anchors: ["FOR m IN memories", "FILTER m.tenant_id == @tenant_id AND m.invalid_at == null", "SORT m.created_at ASC, m._key ASC", "LIMIT @limit"],
        code: `FOR m IN memories
  FILTER m.tenant_id == @tenant_id AND m.invalid_at == null
  FILTER m.agent_id IN @agent_ids
  SORT m.created_at ASC, m._key ASC
  LIMIT @limit
  RETURN { id: m._key, text: m.text,
           agent_id: m.agent_id, event_time: m.event_time }`,
      },
    },
    active: ["redteam", "read", "queue", "deck-claim", "audit-claim", "dispute"],
    flows: [
      { path: "M100 236 L350 172", tone: "store" },
      { path: "M372 134 L336 90", tone: "store" },
      { path: "M312 90 L90 134", tone: "finding" },
      { path: "M100 170 L302 226", tone: "finding" },
    ],
  },
  {
    id: "search",
    title: "Three searches build one briefing",
    action: "Synthesis reads",
    body:
      "Synthesis asks for what matters to the investment decision. The core searches by keyword, by meaning " +
      "and by graph connection, then merges the three rankings. The red-team’s findings are added in full. " +
      "Here is the same search on a simpler question.",
    activity: "search",
    layer: "database",
    snippets: {
      agents: {
        source: `${ROOM}/core.ts`,
        anchors: ['agent_ids: ["redteam"],', "memory().prime(", 'opts: { mode: "lite", k: 40, max_memory_tokens: 3000 },'],
        code: `const [found, primed] = await Promise.all([
  memory().memories({
    tenant_id,
    agent_ids: ["redteam"],
  }),
  memory().prime({
    task: "Assess whether to invest in Northwind Robotics. …",
    ctx: { tenant_id, agent_id: "synthesis", read_agent_ids },
    opts: { mode: "lite", k: 40, max_memory_tokens: 3000 },
  }),
]);`,
      },
      core: {
        source: `${CORE}/api/app.py`,
        anchors: ["/v1/prime", "max_memory_tokens"],
        code: `POST /v1/prime
{ "task": "Assess whether to invest in Northwind Robotics. …",
  "ctx": { "tenant_id": "room:northwind",
           "agent_id": "synthesis", "read_agent_ids": […] },
  "opts": { "mode": "lite", "k": 40,
            "max_memory_tokens": 3000 } }

// ← { "context": "…", "hits": [
//     { "text": "…", "source": "bm25+vector" }, … ] }`,
      },
      database: {
        source: `${CORE}/retrieve/search.py`,
        anchors: [
          "FOR start IN @seed_ids",
          "FOR entity IN 1..1 OUTBOUND start mentions",
          "FOR related, redge, p IN 0..@hops ANY entity relates_to",
          "FOR mem IN 1..1 INBOUND related mentions",
          "AND mem._key NOT IN @seed_keys",
        ],
        code: `// Graph search: start from the best hits, walk outward
FOR start IN @seed_ids
  FOR entity IN 1..1 OUTBOUND start mentions
    FOR related, redge, p IN 0..@hops ANY entity relates_to
      FOR mem IN 1..1 INBOUND related mentions
        FILTER mem.tenant_id == @tenant_id
           AND mem._key NOT IN @seed_keys
        COLLECT key = mem._key
          AGGREGATE hops = MIN(LENGTH(p.edges))
        SORT hops
        RETURN key`,
      },
    },
    active: ["synthesis", "read", "deck-claim", "audit-claim", "dispute", "arr", "deck-value", "audit-value", "northwind"],
    flows: [
      { path: "M100 344 L355 172", tone: "store" },
      { path: "M352 226 L375 172", tone: "store" },
      { path: "M385 134 L400 90", tone: "store" },
    ],
  },
  {
    id: "memo",
    title: "Every line of the memo leads back to a source",
    action: "Synthesis writes",
    body:
      "The model cites evidence by number, and the code swaps each number for the exact text from memory. " +
      "A number that isn’t in the briefing is dropped, so the memo can’t cite evidence that was never " +
      "stored. The verdict goes back to memory too.",
    activity: "evidence",
    layer: "agents",
    snippets: {
      agents: {
        source: `${ROOM}/agents/synthesis.ts`,
        anchors: ["for (const id of ids) {", "seen.add(id);", "out.push(items[id - 1]);"],
        code: `for (const id of ids) {
  if (id < 1 || id > items.length || seen.has(id)) continue;
  seen.add(id);
  out.push(items[id - 1]); // exact text from shared memory
}`,
      },
      core: {
        source: `${CORE}/api/app.py`,
        anchors: ["/v1/store", "source_reliability", "pin"],
        code: `POST /v1/store
{ "content": "Northwind Robotics — memo:verdict: …",
  "ctx": { "tenant_id": "room:northwind",
           "agent_id": "synthesis", "access_level": "write" },
  "source_reliability": 0.9, "pin": true, "sync": false }`,
      },
    },
    active: ["synthesis", "queue", "deck-claim", "audit-claim", "dispute"],
    flows: [{ path: "M390 90 L95 134", tone: "write" }],
  },
];

/** The ARR contradiction as the canned run tells it. */
export const ARR_DISPUTE = GOLDEN_DISPUTES[0];
export const ARR_FINDING = GOLDEN_MEMO.findings[0];
/** Which claim node each of ARR_FINDING's evidence lines points at. */
export const ARR_EVIDENCE_NODES: NodeId[] = ["deck-claim", "audit-claim"];

/** Belief from corroboration, as the core computes it: 1 − (1 − base)^Σreliability, base 0.5. */
export function beliefFrom(reliabilities: number[]): number {
  return 1 - 0.5 ** reliabilities.reduce((sum, r) => sum + r, 0);
}

export type Arm = "keyword" | "meaning" | "graph";
export const ARMS: { id: Arm; label: string }[] = [
  { id: "keyword", label: "Keyword" },
  { id: "meaning", label: "Meaning" },
  { id: "graph", label: "Graph" },
];

export interface SearchRow {
  agent: string;
  text: string;
  /** The claim's position in each search that found it. */
  ranks: Partial<Record<Arm, number>>;
}

interface SearchRecording {
  recorded: string;
  question: string;
  claims: { agent: string; text: string }[];
  results: Record<string, { claim: number; ranks: Partial<Record<Arm, number>> }[]>;
}

const RECORDING = searchJson as SearchRecording;
export const SEARCH_QUESTION = RECORDING.question;

/** The recorded top results with only `on` switched on. Graph search starts from what the other two
 *  find, so on its own it returns nothing. */
export function searchResults(on: ReadonlySet<Arm>): SearchRow[] {
  const key = ARMS.filter((a) => on.has(a.id)).map((a) => a.id).join("+");
  return (RECORDING.results[key] ?? []).map(({ claim, ranks }) => ({ ...RECORDING.claims[claim], ranks }));
}

export type TokenKind = "comment" | "string" | "keyword" | "plain";
const TOKEN =
  /(\/\/.*)|("[^"\n]*")|\b(FOR|IN|FILTER|SORT|LIMIT|RETURN|UPSERT|INSERT|UPDATE|INTO|COLLECT|AGGREGATE|OPTIONS|SEARCH|AND|OUTBOUND|INBOUND|ANY|ASC|POST|GET|const|await|for|if|continue)\b/g;

/** Split a snippet into coloured runs. Joining the texts gives the snippet back. */
export function tokenize(code: string): { kind: TokenKind; text: string }[] {
  const out: { kind: TokenKind; text: string }[] = [];
  let at = 0;
  for (const m of code.matchAll(TOKEN)) {
    if (m.index > at) out.push({ kind: "plain", text: code.slice(at, m.index) });
    out.push({ kind: m[1] ? "comment" : m[2] ? "string" : "keyword", text: m[0] });
    at = m.index + m[0].length;
  }
  if (at < code.length) out.push({ kind: "plain", text: code.slice(at) });
  return out;
}
