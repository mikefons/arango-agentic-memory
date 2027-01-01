# Arango Memory Hub

An **optional add-on** to [Arango Agentic Memory](https://github.com/mikefons/arango-agentic-memory).
It is being built to map how several repositories depend on each other and to help the people and agents
working on them coordinate. The plan is in
[CODE_GRAPH.md](https://github.com/mikefons/arango-agentic-memory/blob/main/docs/CODE_GRAPH.md).

**Status: early development, not released.** Phase 0 builds the map reader and measures how accurate it is.

The hub runs as its own process, keeps its data in its own `hub_*` collections, and can be removed without
a trace. The memory core does not know it exists.

## Commands

| Command | Does |
|---|---|
| `arango-memory-hub scan PATH...` | Shows the components of some checkouts and how they depend on each other. Stores nothing and needs no database, only the `reader` extra |
| `arango-memory-hub serve` | Runs the hub on port 8090 and creates its collections if they are missing |
| `arango-memory-hub migrate` | Creates or upgrades the collections, for when the running hub's login may not |
| `arango-memory-hub uninstall` | Lists what would be deleted. `--yes` deletes the `hub_*` collections |

`docker compose --profile hub up` runs it beside the core.

## Settings

The hub reads the core's `ARANGO_*` connection settings and these:

| Setting | Default | Meaning |
|---|---|---|
| `HUB_HOST`, `HUB_PORT` | `127.0.0.1`, `8090` | Where it listens |
| `HUB_DATABASE` | the core's database | Where the `hub_*` collections live |
| `HUB_DB_USER`, `HUB_DB_PASSWORD` | the core's login | A database login of its own |

## Development

```bash
cd hub
make sync
make ci
```
