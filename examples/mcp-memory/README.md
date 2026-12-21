# MCP memory — a shared brain across sessions

The `arango-memory` core ships a standard **MCP server** (`python -m arango_memory.mcp`, 11
tools over stdio). This example demonstrates the one thing MCP uniquely shows: an assistant's
memory is a **service**, not something baked into one app or one context window. Drop the server
into Claude Desktop / Cursor / Windsurf and your assistant remembers you **across sessions** — and
across clients.

It proves the three capabilities the [LongMemEval benchmark](../../docs/DESIGN.md) measures:

| you say (session 1) | you ask later (session 2, empty context) | capability |
|---|---|---|
| "I'm allergic to shellfish." | "What am I allergic to?" → *shellfish* | **persistence** |
| "My sister Mira is visiting." | "Remind me who Mira is?" → *your sister* | **entity graph** |
| "I moved from Munich to Berlin in March." | "Am I still living in Munich?" → **Berlin** | **supersession** |

The money moment is the last one: both "Munich" and "Berlin" are stored, so a naive vector store
can surface the stale answer. This one says **Berlin** — the newer memory, ranked over the old one
by the graph (exactly the `knowledge-update` gain the benchmark isolates).

## Run the headless demo (90 seconds)

**1. Start a core** (ArangoDB + the API) from the repo root:

```bash
docker compose up
```

Real embeddings (`EMBEDDING_PROVIDER=openai` + `OPENAI_API_KEY` in `core/.env`) make retrieval
semantic. They're recommended but **not required** for this demo: each recall query carries a
light lexical anchor that also appears in its target memory, so BM25 alone surfaces the right
memory even on a cold core whose vector index hasn't trained yet (see the note below).

**2. Install `arango-memory` locally** (into a venv). `scenario.py` is an MCP *client* that
**spawns a local `python -m arango_memory.mcp` server process** (see the diagram below), so the
package must be importable in the environment that runs the script — even though the core itself
runs in Docker:

```bash
# from the repo root
python -m venv .venv && source .venv/bin/activate
pip install -e "./core[mcp]"          # brings in mcp + httpx too
# (or, with uv:  uv sync --project core --extra mcp)
```

**3. Run the scenario** (from this directory, with that env active):

```bash
python scenario.py                    # talks to the core at http://localhost:8080
# point elsewhere:  ARANGO_MEMORY_CORE_URL=http://host:8080 python scenario.py
```

It drives the **real MCP server over stdio** — the same way Claude Desktop does — as two separate
sessions, each spawning its own server process:

```
── Session 1 · a fresh MCP server process — STORE ──
  → store  "I'm allergic to shellfish."
  → store  "My sister Mira is visiting next week."
  → store  "I moved from Munich to Berlin in March."
  ✓ committed + flushed

── Session 2 · a DIFFERENT server process, empty context — RECALL ──
  » "What am I allergic to?"
     ✓ recalled: I'm allergic to shellfish.
       └ persistence — recalled in a brand-new session with empty context
  » "Remind me who Mira is?"
     ✓ recalled: My sister Mira is visiting next week.
       └ entity graph — resolves the person across mentions
  » "Am I still living in Munich?"
     ✓ recalled: I moved from Munich to Berlin in March.
       └ supersession — the move to Berlin superseded Munich

✓ session 2 recalled 3/3 with zero shared context
```

Two different server processes shared nothing but the backend — so the memory clearly lived
there the whole time, not in any window.

## Run it live in Claude Desktop

1. Copy the block from [`claude_desktop_config.json`](./claude_desktop_config.json) into your
   Claude Desktop config, replacing `ABS/PATH/TO` with this repo's absolute path. (Cursor /
   Windsurf: see [`cursor_config.md`](./cursor_config.md).)
2. **Fully quit and reopen** Claude Desktop. The `arango-memory` tools appear under 🔌.
3. In a chat: *"Quick notes about me: I'm allergic to shellfish, my sister Mira visits next week,
   and I moved from Munich to Berlin in March."* → Claude calls `store`.
4. **Quit Claude Desktop, reopen it, start a new chat** — a cold context. Ask: *"Where should we
   get dinner, and where do I live these days?"* → Claude calls `search` and answers with the
   shellfish avoidance and **Berlin**.
5. Show the receipts: ask *"list the entities you know about me"* (the `list_entities` tool) to
   reveal the `Mira` person-node and the graph it built — proof it's real state, not a prompt trick.

## How it works

```
scenario.py ──stdio (MCP)──▶ python -m arango_memory.mcp ──HTTP──▶ core API ──▶ ArangoDB
 (MCP client)                (the MCP server, 11 tools)         (/v1/store,/retrieve,…)
```

The server is a thin stdio→HTTP wrapper ([`core/src/arango_memory/mcp/`](../../core/src/arango_memory/mcp/)),
so the memory is genuinely shared: any client, any host, pointed at the same core with the same
`tenant_id`, reads and writes one brain.

The store→recall sequence lives in `scenario.py` as transport-agnostic `run_store` / `run_recall`
functions, and is smoke-tested keyless in
[`core/tests/test_mcp.py`](../../core/tests/test_mcp.py) (`test_personal_assistant_recall_across_sessions`)
so the example can't rot.

## Honest notes

- **Robust to a cold vector index.** On a fresh core the vector index reports `deferred` in
  `/health` — the IVF index only trains once a tenant has many vectors, far more than these three,
  so until it warms retrieval is BM25 plus, with real embeddings, an exact scan. The recall queries each share an anchor word with
  their target memory (`allergic`, `Mira`, `Munich`), so BM25 alone surfaces the right memory even
  cold; real `openai` embeddings then add semantic matching on top. (The CI smoke test likewise uses
  keyword-overlapping queries so it's deterministic under the keyless `FakeEmbedder`.)
- **Supersession is ranking, not a hard edge here.** "Berlin" wins because it's the newer memory
  and the graph ranks it above the stale "Munich" mention; the older fact is retained, not
  deleted. (Explicit bi-temporal `Supersedes` edges + Dream State consolidation are a core
  feature — see DESIGN §13 — but aren't exposed as an MCP tool.)
- **Auth.** The core runs open by default; set `ARANGO_MEMORY_API_KEY` only if you've enabled it.
- **Troubleshooting.** `ModuleNotFoundError: mcp` / `httpx` / `arango_memory` → step 2 was skipped
  or the wrong environment is active (the script and the server subprocess it spawns both need
  `arango-memory[mcp]`). `✗ core not reachable` → the core from step 1 isn't up, or
  `ARANGO_MEMORY_CORE_URL` points at the wrong host.
