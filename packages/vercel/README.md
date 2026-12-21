# @arango-memory/vercel

Vercel AI SDK middleware that gives a model persistent memory from the
[ArangoDB Agentic Memory](https://github.com/mikefons/arango-agentic-memory) core. Before a turn it
retrieves memory and adds it to the prompt; afterwards it stores the turn and any tool calls. If the
core is down, the turn still works, without memory.

Requires AI SDK 7, Node 22 or later, and a running core.

```bash
npm install @arango-memory/vercel ai
```

```ts
import { generateText, wrapLanguageModel } from 'ai';
import { gateway } from '@ai-sdk/gateway';
import { arangoMemory } from '@arango-memory/vercel';

const model = wrapLanguageModel({
  model: gateway('anthropic/claude-sonnet-4.5'),
  middleware: arangoMemory({
    coreUrl: process.env.CORE_URL!, // e.g. http://127.0.0.1:8080
    apiKey: process.env.CORE_API_KEY, // only if the core requires one
    tenantId: 'acme',
    agentId: 'assistant-1',
  }),
});

const { text } = await generateText({ model, prompt: 'What do you know about me?' });
```

Every option, the `prime` and `flush` handoff helpers, and notes on serverless hosts:
[the adapter guide](https://github.com/mikefons/arango-agentic-memory/blob/main/docs/adapters/vercel.md).
