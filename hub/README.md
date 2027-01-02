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
| `arango-memory-hub suggest PATH...` | Prints service links you could state, with a call that supports each. Changes nothing |
| `arango-memory-hub serve` | Runs the hub on port 8090 and creates its collections if they are missing |
| `arango-memory-hub migrate` | Creates or upgrades the collections, for when the running hub's login may not |
| `arango-memory-hub uninstall` | Lists what would be deleted. `--yes` deletes the `hub_*` collections |

`docker compose --profile hub up` runs it beside the core.

## State which services you call

Package links are read from manifests. Calls between services are not found reliably, so each repository
states its own in `.arango-hub.yml`, in its root folder:

```yaml
calls:
  - from: "web"                  # a folder, name or id in this repository; left out = the root folder
    to: "acme/billing"           # or "billing/services/api": repository, then folder
  - from: "worker"
    to: ["acme/users", "mailer"] # a plain name means this repository first
  - from: "reports"
    to: "acme/billing"
    routes: ["POST /invoices"]   # optional: only changes to these routes matter
  - from: "docs"
    to: []                       # calls no other service
```

- `scan` lists the stated links, entries that do not hold, components that stated nothing, and calls it saw that
  nobody stated. `suggest` prints lines for those. Check each one: about 1 in 10 was wrong on the systems measured.
- Give both commands the checkouts of the services you call as well. They only know what they are given.
- Nothing stated means "not known". Only stated links may ever warn anyone, so a forgotten line is a missed warning.
- If a name fits several components, give one of them an `id` under `components`.
- **In a public repository this file is public.** Do not name private services in it.

## Settings

The hub reads the core's `ARANGO_*` connection settings and these:

| Setting | Default | Meaning |
|---|---|---|
| `HUB_HOST`, `HUB_PORT` | `127.0.0.1`, `8090` | Where it listens |
| `HUB_DATABASE` | the core's database | Where the `hub_*` collections live |
| `HUB_DB_USER`, `HUB_DB_PASSWORD` | the core's login | A database login of its own |
| `HUB_HISTORY_DAYS` | `365` | How long changes to the map are kept |

**Sign-in works as in the core**, with the same `API_KEYS` and `OIDC_*` settings. Give both the same values.
Without them, anyone who can reach the hub can read and change the map.

## Development

```bash
cd hub
make sync
make ci
```
