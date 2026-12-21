# @arango-memory/client

Typed TypeScript client for the memory core's HTTP API. Server-side only: it carries the API
key. No runtime dependencies; Node 20.3 or newer.

```bash
npm install @arango-memory/client
```

```ts
import { ArangoMemoryError, MemoryClient } from '@arango-memory/client';

const memory = new MemoryClient({
  baseUrl: process.env.CORE_URL!,
  apiKey: process.env.CORE_API_KEY,
});

const ctx = { tenant_id: 'acme', agent_id: 'support' };
await memory.store({ content: 'Prefers email over phone.', ctx, sync: true });
const { context } = await memory.retrieve({ query: 'How to contact them?', ctx });
```

This finds the memory by meaning, so the core needs real embeddings (`EMBEDDING_PROVIDER=openai`
and `OPENAI_API_KEY`). With its keyless default it matches words only: ask for "email or phone".

- One method per route. Request and response fields are the API's own names; see
  [the API reference](https://github.com/mikefons/arango-agentic-memory/blob/main/docs/api.md).
- Failures throw `ArangoMemoryError` (`reason`: `http`, `timeout`, `aborted`, `network`).
  Nothing is retried and there is no fallback.
- Every call has a deadline (default 10 s). Pass `{ timeoutMs, signal }` as the last argument
  to override it; slow routes such as `dream` usually need more.
- Writes fill in `ctx.access_level: 'write'`. `forget` does not: pass it yourself.
- For AI SDK middleware, use [`@arango-memory/vercel`](https://github.com/mikefons/arango-agentic-memory/blob/main/docs/adapters/vercel.md).

## Types

For contributors, in the repository:

`src/schema.ts` is generated from `openapi.json`, which is exported from the core. After an
API change:

```bash
cd core && python scripts/export_openapi.py
cd ../packages/client && npm run generate
```

Some responses (entities, graph, steps, ontology) are only loosely typed by the API, so their
items are plain objects.
