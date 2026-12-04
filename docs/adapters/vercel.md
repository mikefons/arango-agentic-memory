# Vercel AI SDK Adapter

`@arango-memory/vercel` (`packages/vercel/`) — a thin `LanguageModelV4Middleware`
(no memory logic of its own). It (1) retrieves memory and **injects** it before a
turn, (2) durably **stores** the turn after, and (3) **captures completed tool
calls** as procedural memory. A core fault degrades to a working turn
(DESIGN.md §15/§20) and is reported to your callbacks. Talks to the core over HTTP (`/v1`).

## Install
```jsonc
// package.json — consumed via a workspace file: dep in this monorepo
{ "dependencies": { "@arango-memory/vercel": "file:../../packages/vercel", "ai": "^7.0.0" } }
```

Requires AI SDK 7 and Node 22 or later. For AI SDK 5, use `@arango-memory/vercel@0.2.0` from npm.

## Usage
```ts
import { streamText, wrapLanguageModel, convertToModelMessages } from "ai";
import { gateway } from "@ai-sdk/gateway";
import { arangoMemory } from "@arango-memory/vercel";

const model = wrapLanguageModel({
  model: gateway("anthropic/claude-sonnet-4.5"),
  middleware: arangoMemory({
    coreUrl: process.env.CORE_URL!,   // e.g. http://127.0.0.1:8080
    apiKey: process.env.CORE_API_KEY, // optional — bearer key or JWT when the core is enforced
    tenantId: "acme",
    agentId: "assistant-1",
    sessionId: "run-42",              // optional
    mode: "full",                     // "lite" | "full" (default: core's setting)
    maxMemoryTokens: 1500,            // optional
    retrieveTimeoutMs: 2500,          // optional — abort slow retrieval so a turn never hangs
    writeTimeoutMs: 10_000,           // optional — give up on a store or tool-step request
    onDegraded: (f) => console.warn("memory skipped", f.reason, f.status),
    onError: (f) => console.warn("memory write failed", f.operation, f.reason, f.status),
    // waitUntil,                     // serverless: keep background writes alive (see Notes)
    captureToolTraces: true,          // optional, default true
    captureResponses: true,           // optional, default true — store the model's reply too (MA-4)
    readAgentIds: ["assistant-1", "crew::query"], // optional — read across agents (MA-2)
    syncWrites: false,                // optional — finish the turn only after writes (MA-1)
  }),
});

const result = streamText({ model, messages: await convertToModelMessages(messages), tools });
```

## Handoff helpers (multi-agent)
Standalone functions for orchestrating a handoff between agents — not middleware:
```ts
import { prime, flush } from "@arango-memory/vercel";

// Between stages: block until agent A's writes are readable (MA-1).
await flush({ coreUrl, apiKey, tenantId: "acme", agentId: "a" });

// Starting agent B's turn: one budgeted briefing (history + entities + tool runs, MA-3),
// spanning A's shared memory.
const briefing = await prime({
  coreUrl, apiKey, task: "pick up where A left off",
  tenantId: "acme", agentId: "b", readAgentIds: ["b", "crew::query"],
});
// briefing.context → inject as system context for B's first turn.
```
Neither helper throws. `prime` returns an empty briefing on a fault or after
`timeoutMs` (default 10000). `flush` returns `{ status: "timeout" }` on a fault; its
`timeoutMs` is the core's wait for the queue (default 5000), and the request gives up
10 seconds after that.

## Notes
- **Injection:** prepends a `[MEMORY CONTEXT]` system block from `/v1/retrieve`
  (read access). No context → unchanged params.
- **Store:** best-effort `POST /v1/store` after `generate`/`stream` (write access), the
  user turn first, then the reply. By default the turn does not wait, and durability
  starts once the core has queued the write. With `captureResponses` (default on) the
  model's reply is stored too, prefixed `[assistant]` and capped at 4 kB — so a later
  agent inherits A's *conclusions*, not just its inputs (MA-4).
- **`syncWrites` (MA-1):** `generateText` returns, and a stream finishes (`onFinish`,
  `result.text`, the next tool-loop step), only after the core has answered the turn's
  writes, tool steps included. Text still streams as it arrives. This adds the core's
  commit time to the turn, and up to about two `writeTimeoutMs` when the core does not
  answer. A stream that is cancelled or never read to its end stores no reply.
- **Serverless:** a host may stop a function once it has responded, cutting off
  background writes. Pass the platform's `waitUntil` (`waitUntil` from
  `@vercel/functions`, or your runtime's equivalent) to keep it alive for them.
- **Failures:** a write that gets an error status, times out or cannot connect is
  reported to `onError`; failed retrieval goes to `onDegraded`. Each receives
  `{ operation, reason, status?, error? }`, where `reason` is `http`, `timeout` or
  `error`. Neither fails the turn, with or without `syncWrites`. A write that timed out
  may still commit. `error` is the raw exception, so check what it holds before logging
  it. Without callbacks, failures are silent.
- **Tool capture:** pairs `tool-call` + `tool-result` parts from the current turn (after
  the last user message), deduped by `toolCallId` and chained via `prev_step_key`
  → `POST /v1/step`. A LanguageModel middleware only sees a tool's outcome on the *next*
  model call, so there's an inherent one-call lag. After a failed step the rest are left
  for a later call in that turn; the failed one is not sent again by the same middleware
  instance. Earlier turns are not re-read, so an adapter built per request does not re-send
  them. A result no later call sees (the turn stopped at its step limit) is not recorded,
  and `prev_step_key` links cross turns only when one adapter instance is reused.
- Reference app: [`examples/dungeon`](../../examples/dungeon) (and the minimal
  `examples/vercel-agent`).
