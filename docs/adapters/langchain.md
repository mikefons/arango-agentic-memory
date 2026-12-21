# LangChain / LangGraph Adapter

`arango_memory.langchain` — **in-process Python** (no HTTP hop): it calls the core
functions directly. Three primitives over `store`/`retrieve`/`prime`/`record_step`
(DESIGN.md §21). All projections exclude embeddings (§17).

## Install
```bash
pip install "arango-memory[langchain]"   # adds langchain-core + langgraph
```

## Primitives
```python
from langchain_core.messages import HumanMessage

from arango_memory.client import ArangoMemoryClient
from arango_memory.langchain import (
    ArangoMemoryRetriever, ArangoChatMessageHistory, ArangoMemoryNode,
)
from arango_memory.schema.collections import ensure_schema

db = ArangoMemoryClient().connect()
ensure_schema(db)   # creates the collections; safe to repeat (the core service does it at startup)

# 1) Retriever — relevant memory as LangChain Documents (+ assemble_context()).
retriever = ArangoMemoryRetriever(db=db, tenant_id="acme", agent_id="a", k=10, mode="lite")
docs = retriever.invoke("what does the user prefer?")

# 2) Chat history — durable transcript; clear() soft-deletes (WORM-preserving).
history = ArangoChatMessageHistory(db, tenant_id="acme", agent_id="a", session_id="s1")
history.add_message(HumanMessage(content="I prefer dark mode"))
history.messages   # rebuilt from the core, in order

# 3) LangGraph nodes — recall (retrieve+inject a [MEMORY CONTEXT] SystemMessage)
#    and remember (store the current turn + capture tool-call/ToolMessage pairs as steps).
node = ArangoMemoryNode(db, tenant_id="acme", agent_id="a", mode="full")
graph.add_node("prime", node.prime)     # task briefing for an agent picking up a job
graph.add_node("recall", node.recall)
graph.add_node("remember", node.remember)
```

## Shared memory and event time
- `read_agent_ids` (retriever and node) reads those agents' memory in one pass, **instead
  of** `agent_id`'s own, so include `agent_id` to keep it. Writes still go to `agent_id`.
  Each `Document`'s `agent_id` metadata names the agent that wrote it. These adapters are
  in-process, so no API credential limits the list: do not build it from user input.
- To record when a message happened, set `additional_kwargs={"event_time": "2024-03-05"}`
  (ISO 8601). History and `remember` store it; an invalid value raises `ValueError` before
  anything is written. As on `/v1/store`, repeating a turn keeps the first value.

## Notes
- `prime` and `recall` each keep one memory `SystemMessage` in the state. With
  `MessagesState` (the `add_messages` reducer) a later turn replaces it, and removes it when
  nothing is found. Blocks saved in a checkpoint by an earlier release are left as they are.
- `remember` stores the current turn only: the latest human message and what follows it,
  with that turn's tool calls. Run it at the end of every turn. To import an existing
  transcript, use `ArangoChatMessageHistory.add_messages`.
- The modern surface replaces the deprecated LangChain `BaseMemory`.
- `ArangoMemoryNode.recall` / `.remember` are plain callables — usable as
  `StateGraph` nodes (the module depends only on `langchain-core`; bring your own
  `StateGraph`).
- Tested against the real classes + a live `StateGraph` (keyless, fakes).
