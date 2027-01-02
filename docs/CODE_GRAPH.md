# Code graph and project hub: sub-PRD and implementation plan

**Status:** phase 0 (prove the map) was approved and built on 2027-01-01. The first
[Gate 0](#gates) was **not passed**: package links are good enough, route links are not. So teams now
[state their service links](#stated-service-links), and Gate 0 was changed and measured again. The
maintainer accepted it as **passed** on 2027-01-01. Of phase 1, only CG-1a
is approved, and its server side is built (2027-01-02). The rest is still a proposal; two core changes are approved for phase 1.
First written 2026-12-30 against `main` at 792e6dc (0.13.0); rewritten 2026-12-31 around coordination across projects.
**Work package prefix:** `CG-*`. Companion to [ROADMAP.md](ROADMAP.md) and [DESIGN.md](DESIGN.md).

**In one paragraph.** The project hub is an **optional add-on** to Arango Agentic Memory. It does two
things and joins them. It **maps** how many repositories depend on each other: packages, APIs, events and
tables. It **coordinates** the people and agents working on them: who is active, what they are changing,
and where each project stands. Joined, it can say: "You are changing `POST /invoices`. Two other
repositories call it, and Dana's agent is working in one of them now."

**The core's goal does not change.** Arango Agentic Memory stays what it is: persistent, shared memory for
AI agents. The hub is a separate package that uses it, and it can be built with no core changes. Where a core
change would improve the whole project, this plan may propose one. **Each proposal is reviewed and approved
by the maintainer before any work on it starts.** [Section 2](#2-additive-by-design) has the rules and the
[current proposals](#proposed-core-changes).

| Read this | For |
|---|---|
| [1–2](#1-problem-and-goals) | Why, goals, and how the core is protected and changed |
| [3–5](#3-users) | Who it is for, use cases, full feature list |
| [6](#6-what-the-trials-showed) | Measurements the design rests on |
| [7–12](#7-architecture) | How it works: storage, map, coordination, updates, API |
| [13–15](#13-mcp-tools) | What people and agents use: MCP tools, Claude Code plugin, web hub |
| [16–18](#16-security-and-privacy) | Security, configuration, operations |
| [19](#19-testing-and-evaluation) | Tests, targets and the three go/no-go gates |
| [20–21](#20-work-packages) | Everything to build, in order, and every existing file it touches |
| [22–25](#22-risks) | Risks, decisions, out of scope, and the proposed core changes in detail |

---

## 1. Problem and goals

Large systems are split across many repositories, and more of the work is now done by several people,
each running several agents. Four things are hard to know:

1. **What depends on what.** "Which other repositories break if this API changes?" No single checkout
   can answer that.
2. **Who is doing what right now.** Two agents can change both sides of the same API on the same
   afternoon without knowing it.
3. **Where each project stands.** Status is spread over commits, pull requests, issues, chat and
   finished agent sessions.
4. **What was decided, and why.** Each new session, agent or colleague starts without it.

Existing tools each cover part of this. A language server knows one checkout. An issue tracker knows
tasks, but not dependencies. Claude Code's [agent teams](https://code.claude.com/docs/en/agent-teams) keep
their team and task files on one machine, and its
[session messaging](https://code.claude.com/docs/en/cross-session-messaging) connects one person's own
sessions. The gap is **across people, projects and repositories**, and it is where the two halves of this
plan meet.

### Goals

| ID | Goal | How we will know |
|---|---|---|
| G1 | Map dependencies between repositories correctly, with evidence | Map accuracy ([E1](#e1-map-accuracy)) |
| G2 | Show who is working on what, across people and agents, while it is happening | Status questions in [E2](#e2-coordination-benefit) |
| G3 | Warn about conflicting work before it is merged | Broken dependents and duplicate work in E2 |
| G4 | Give each project a status that can be trusted | Every status shows its source and age; stale status is marked |
| G5 | Let the next person or agent start with the right context | Handoff questions in E2 |
| G6 | Show all of it in one visual place | A read-only page before Gate 1; people complete set tasks in the full web hub after it |
| G7 | Be safe with private code and fair to the people shown | No source stored, repository permissions enforced, no per-person scores |
| G8 | Keep the core's goal, and change its code only with approval | The boundary tests in [section 2](#2-additive-by-design) |

### Not goals

- Replacing Claude Code, its language servers, or any other coding tool.
- Replacing GitHub issues or another tracker. The hub links to them and adds what they lack.
- Running or scheduling agents. That stays with the harness, such as Claude Code or an orchestrator.
- Proving that a change is safe. The hub gives evidence; people and tests decide.
- Changing what the memory core is for.

### Principles

1. **Additive.** The hub depends on the core. The core never depends on the hub.
2. **Warn, do not block.** A wrong or old warning must never stop someone working.
3. **Evidence before opinion.** Status comes from commits, pull requests, checks and sessions first, and
   from what someone typed second. Both are shown, with their age.
4. **Everything live expires.** Sessions crash and laptops close. Nothing stays "in progress" because a
   goodbye message was missed.
5. **Say how sure we are, and what we cannot see.** Every link is confirmed, likely or a candidate, and
   says why. "Nobody is reported" is never written as "nobody is working".
6. **Read structure from files, not with an LLM.** It is repeatable and costs no tokens.
   [One study on Java codebases](https://arxiv.org/abs/2601.08773) found syntax-derived graphs gave more
   reliable coverage at much lower indexing cost than LLM-extracted ones.
7. **Source stays where it is.** The hub stores names, locations and hashes. It does not store file
   contents, prompts or transcripts.
8. **Measured.** A feature that shows no gain stays opt-in or is removed.

---

## 2. Additive by design

The hub is its own package, in a new top-level `hub/` folder of this repository.

| | Core (today) | Hub (new) |
|---|---|---|
| Purpose | Persistent, shared memory for AI agents | Project map and coordination |
| Python package | `arango-memory` | `arango-memory-hub` |
| Process and API | `/v1/*` | Its own process, `/hub/v1/*` |
| MCP server | Unchanged, same 11 tools | Its own server and tools |
| Collections | Unchanged | New ones, all named `hub_*` |
| Container image | Unchanged | Its own image |
| Release tag | `v*` | `hub-v*`, so neither release triggers the other |

### The rules, and the test that enforces each

| # | Rule | Test in CI |
|---|---|---|
| A1 | The core never imports, calls or mentions the hub in code | A search of `core/src` finds nothing |
| A2 | The core's API, MCP tools, settings and defaults change only through an [approved proposal](#proposed-core-changes) | A hub pull request that touches `core/` fails; `openapi.json` and the core's tool list stay identical |
| A3 | The hub writes only to `hub_*` collections | Core collections are identical before and after the hub's test suite |
| A4 | The hub saves memories only through the core's public API, with the caller's own credential | The hub's code has no write to a core collection |
| A5 | The hub reads core collections only to show linked memories, in one function, under the core's rules for who may read which agent, including name patterns such as `research::*` | Permission tests; a contract test fails if the fields it reads change |
| A6 | Hub failures never affect memory | With the hub stopped, every core test passes and agents keep their memory tools |
| A7 | Removing the hub leaves no trace | `uninstall` drops the `hub_*` collections; the core's doctor reports the same as before |
| A8 | The hub never holds up a core release | Hub tests run on core changes as a report, not as a required check |

**The database can enforce A3 and A5 too.** By default the hub shares the core's database login, so only the
tests stand behind these rules. In production, give it its own login:

1. An administrator runs `arango-memory-hub migrate`, which creates and upgrades the `hub_*` collections.
2. The running hub gets read access to the database and write access to each `hub_*` collection.
3. Each core collection gets an explicit `none`, except `memories`, which stays readable until
   [CC-3](#cc-3-read-memories-by-id) exists.

A trial on ArangoDB 3.12.9 confirmed that this blocks writes to `memories`. It also showed a trap: `none` on
the wildcard `*` does **not** protect core collections. Each needs its own entry, and `doctor` checks for
missing ones.

### What the hub reuses

It imports the core package for the database connection pool, sign-in checks, agent rules and credential
redaction. It calls the core's API for `/v1/store` and `/v1/prime`. These parts of the core are not a
published interface, so the hub pins a core version range and tests against it.

### Proposed core changes

Core changes are allowed when they improve the project as a whole. They follow these steps:

1. **Propose.** Add a row below: what changes, who benefits without the hub, the risk, and what happens if
   the answer is no.
2. **Review and approve.** The maintainer decides on each one separately. Approving a hub phase does not
   approve a core change. **No work starts before a yes.**
3. **Build on its own.** A separate pull request with its own tests, released with the core. Existing
   behavior and defaults stay the same, and the core still never mentions the hub.

If something new comes up during the work, it is added here and waits for a decision. The hub uses the
fallback until then.

| ID | Proposed change | Helps the core by | If not approved | Useful before | Status |
|---|---|---|---|---|---|
| CC-1 | Let an operator list add-on collections, so a tenant purge clears them too. Today the purge uses fixed lists | Making one purge command complete for any add-on | The hub has its own `erase`; operators run two commands | CG-2a | Decided later, before hosting for others |
| CC-2 | Keep the caller's verified identity (token subject or key fingerprint) on the sign-in record, also when a delegate key acts for a user. Today it holds only tenant, scope and agents | Allowing an audit trail of who stored or deleted a memory | The hub works out the person itself | CG-1b | Approved for phase 1 |
| CC-3 | Read memories by id, in a new `POST /v1/memories/batch`, under the existing agent rules. Today `GET /v1/memories` only lists | Letting any client open a memory it holds a reference to | The hub reads the collection directly, in one function (A5) | CG-1m | Approved for phase 1 |
| CC-4 | Document sign-in checks, agent rules, redaction and the connection pool as a supported Python interface | Giving every add-on a stable base | The hub pins a core version range and tests against it | After CG-1b | Decided later, after CG-1b |

None of them is required. [Section 25](#25-proposed-core-changes-in-detail) describes each one. If CC-3
is approved, rule A5 becomes stricter: the hub no longer reads core collections at all.

### What stays true in the core's roadmap

[ROADMAP.md](ROADMAP.md#explicitly-out-of-scope-decided-with-reasons) keeps job claiming, status and
scheduling out of the memory core. That decision stands. Claims and status live in the hub, and they
describe work rather than schedule it.

---

## 3. Users

| User | Situation | Needs first |
|---|---|---|
| Solo developer | Several repositories, several agent sessions at once | One view of all projects; no clashes between sessions |
| Developer on a team | Changes one part of a larger system | Who depends on this, and who else is working near it |
| Tech lead | Responsible for several connected projects | Status that is current, blocked work, risky changes |
| Platform or shared-library team | Many others depend on their code | Who uses what, and a way to tell them about changes |
| Coding agent | Runs inside any of the above | A short briefing, clear warnings, few tools |
| Operator | Runs the core and the hub | Limits, health checks, erasure, permissions |

---

## 4. Use cases

"Phase" is where the use case first works end to end ([section 20](#20-work-packages)).

### Coordinating work

| ID | Use case | Example question | Phase |
|---|---|---|---|
| UC-1 | See who is working on what | "Who is active on billing right now, and on what?" | 1 |
| UC-2 | Avoid clashing changes | "Is anyone changing this API or something that uses it?" | 1 |
| UC-3 | Claim a piece of work | "I'm changing the invoice API this afternoon." | 1 |
| UC-4 | Run several agents at once | "Which of my sessions are working, waiting or finished?" | 1 |
| UC-5 | Hand work over | "Pick up where the last agent stopped." | 1 |
| UC-6 | Assign work | "Give the web change to Dana's agent." | 1 |
| UC-7 | Tell others about a change | "Let everyone who uses this route know it is changing." | 2 |
| UC-8 | Avoid duplicate work | "Is someone already fixing this?" | 1, better in 2 |
| UC-9 | Coordinate one change across repositories | "What has to land first, and what is still open?" | 2 |

### Understanding connected projects

| ID | Use case | Example question | Phase |
|---|---|---|---|
| UC-10 | See the whole system | "Show every repository in this product and how they connect." | 1 |
| UC-11 | Change a shared library | "Which projects use this package, and which versions?" | 1 |
| UC-12 | Change an API | "Who calls `POST /invoices`?" | 1 |
| UC-13 | Change a table or event | "Who reads this column or consumes this message?" | 2 |
| UC-14 | Plan a migration | "Which projects can move first?" | 1 |
| UC-15 | Review a pull request | "What does this affect outside this repository?" | 2 |
| UC-16 | See exactly which code is affected | "Which functions call this, in every repository?" | 3 |
| UC-17 | Check unfinished work | "What do my uncommitted changes affect?" | 3 |

### Knowing the status and the reasons

| ID | Use case | Example question | Phase |
|---|---|---|---|
| UC-18 | Get a project's status | "Where is the payments project, and what is blocking it?" | 1, better in 2 |
| UC-19 | Catch up after time away | "What changed since Friday?" | 1 |
| UC-20 | Return to an old project | "What was I doing here, and what was left?" | 1 |
| UC-21 | Recall a decision | "Why does this service cache for an hour?" | 1 |
| UC-22 | Onboard a person or agent | "Explain this product, its parts and its current work." | 2 |
| UC-23 | Investigate an incident | "What does this depend on, and what changed this week?" | 2 |

### Running an organization

| ID | Use case | Example question | Phase |
|---|---|---|---|
| UC-24 | Find the owner | "Who should review a change here?" | 4 |
| UC-25 | Respond to a vulnerable package | "Which projects use it?" | 4 |
| UC-26 | Check architecture rules | "Does the web app call the database service directly?" | 4 |
| UC-27 | Redirect a running agent | "Ask that agent to pause; the API is about to change." | 5 |

### Worked example

The product has three repositories: `billing` serves an API, and `web` and `reports` call it.

1. Ana asks Claude to add a required field to `POST /invoices` in `billing`.
2. When the session started, the plugin told the hub "Ana's agent, `billing`, branch `invoice-tax`". The
   agent got a four-line briefing: project status, who is active, open handoffs, one linked decision.
3. The agent asks `hub_impact` about the route. Answer: `web` and `reports` call it, with file and line.
   Dana's agent is active in `web`, editing the file that makes the call.
4. The agent claims the route. The claim is saved and never refused. Its result says who overlaps.
5. Dana's agent sees one line with its next prompt: "`POST /invoices` in `billing` is being changed by
   Ana's agent; your current file calls it."
6. Ana makes the field optional first, so nothing breaks, and stores that decision. It goes into the
   memory core, linked to the route.
7. Ana's agent finishes with a handoff: what is done, what is left, and a work item for `web`.
8. On the web page, the map shows the changing route in the middle of its two callers, and the status list
   shows "`billing` done, `web` in progress, `reports` not started".

---

## 5. Features

**Must** = phases 0–1, including what follows Gate 1. **Should** = team use (phases 2–4). **Could** = later, on
demand.

### Map

| ID | Feature | Priority | Package |
|---|---|---|---|
| F-1 | Find the components in each repository: every service, library or app it contains | Must | CG-0b |
| F-2 | Read package manifests and lockfiles, with versions | Must | CG-0b |
| F-3 | Find HTTP routes that are served and the calls made to them | Must | CG-0c |
| F-4 | Link components through packages and through the service links that teams state, with evidence. Calls that the scanner finds are evidence or suggestions | Must | CG-0d, CG-0f |
| F-5 | Let a person confirm or reject a link, and keep that answer | Must | CG-1d |
| F-6 | Update from the command line or CI, reading only what changed | Must | CG-1a |
| F-7 | Show what uses an item, what it uses, and the path between two components | Must | CG-1d |
| F-8 | Find message topics, gRPC, GraphQL, tables, environment variables and images | Should | CG-2e |
| F-9 | Detect that a route, package or schema changed in a way that can break its users | Should | CG-2d |
| F-10 | Function-level links inside and across repositories | Should | CG-3a–CG-3d |
| F-11 | Impact of uncommitted changes | Should | CG-3e |
| F-12 | Owners, and history of links | Should | CG-4c |
| F-13 | Known vulnerabilities in used packages | Should | CG-4b |
| F-14 | Architecture overview and rules | Should | CG-4d |
| F-15 | Read documents and decision records | Should | CG-4f |
| F-16 | Go, SQL, Java, C#, Rust and shell | Could | CG-5c |
| F-17 | Import compiler-grade indexes | Could | CG-5d |
| F-18 | Links seen at run time | Could | CG-5e |
| F-19 | Code search, and similar code across repositories | Could | CG-5f, CG-5g |

### Coordination

| ID | Feature | Priority | Package |
|---|---|---|---|
| F-20 | Projects that span repositories, with goals, milestones and members | Must | CG-1c |
| F-21 | Live sessions: which person and agent, in which repository and branch, working or waiting | Must | CG-1e |
| F-49 | A coverage note on every answer about who is active | Must | CG-1e |
| F-22 | Claims on an API, package, folder or work item, which expire on their own | Must | CG-1f |
| F-23 | Overlap warnings based on the map, not only on the same file | Must | CG-1f |
| F-24 | Work items with an assignee and links to issues | Must | CG-1g |
| F-25 | Project status with source, age and reasons | Must | CG-1g |
| F-26 | Activity feed and "what changed since" | Must | CG-1g |
| F-27 | Handoffs that the next agent receives automatically | Must | CG-1g |
| F-28 | Status from GitHub: pushes, pull requests, issues and checks | Should | CG-2a–CG-2c |
| F-29 | Change notices to those affected | Should | CG-2d |
| F-30 | Decisions and findings linked to projects, components and APIs | Must | CG-1m |
| F-31 | Pull request comment with outside impact and overlapping work | Should | CG-2f |
| F-32 | Requests to a running agent: pause, look at this, take this work | Could | CG-5b |
| F-33 | Items that need a person's approval before an agent edits them | Could | CG-5b |
| F-34 | Other issue trackers | Could | CG-5i |

### Ways to use it

| ID | Feature | Priority | Package |
|---|---|---|---|
| F-35 | MCP tools for any MCP client | Must | CG-1h |
| F-36 | Claude Code plugin: automatic presence, briefing, warnings, skills | Must | CG-1i |
| F-37 | Read-only web page: map, who is active, status, overlaps | Must | CG-1j |
| F-47 | Full web hub: all views, editing, live updates | Must | CG-1n |
| F-38 | Command line | Must | CG-1a |
| F-39 | Published event format, so any harness can report | Must | CG-1e |
| F-40 | Ready-made connections for other harnesses, and an OpenTelemetry receiver | Could | CG-5a |
| F-41 | TypeScript client | Could | CG-5h |

### Running it safely

| ID | Feature | Priority | Package |
|---|---|---|---|
| F-42 | Separate package, with tests that guard the core | Must | CG-0a |
| F-43 | People with several linked sign-ins, and roles | Must | CG-1b |
| F-48 | Restricted repositories: per-repository permissions | Must | CG-1o |
| F-44 | Erase a repository, a person or a tenant; uninstall completely | Must | CG-1k |
| F-45 | Limits, health checks and metrics | Must | CG-1k |
| F-46 | Permissions copied from GitHub | Should | CG-4a |

---

## 6. What the trials showed

Throwaway trials on 2026-12-30 and 2026-12-31 tested the riskiest assumptions. The code is not kept. They
ran on one laptop, on this repository and on synthetic data, so treat the numbers as direction, not proof.

### Linking projects

This repository holds six projects that use each other, which makes it a small but real test. The five
links between them were confirmed by hand.

| Question | Result |
|---|---|
| Are package manifests enough to map dependencies? | **No. They show 2 of the 5 links.** The other 3 are HTTP calls. One project has no manifest at all |
| Can calls be matched to the routes they reach? | All 26 routes were found, and 45 call sites were matched to them by path. A check by hand found all 45 to be real calls |
| Is the HTTP method known? | Directly for 20 of the 45. The other 25 go through the client's own helper functions, which the reader must follow |
| Is searching for route text enough? | No. It also finds 32 places that are not calls, such as generated types and explanations |
| Do all links carry the same certainty? | No. The only HTTP call behind one link is to `/health`, a path most services have, so it can only be a candidate |
| How are routes declared? | All 26 use a function call (`add_api_route`), not a decorator. A reader that only knows decorators would find none |

**Design consequences.** API links belong in the first release, not later. Matching must understand call
arguments and simple helper functions. Common paths such as `/health` never make a link by themselves.
This is one Python service with Python and TypeScript callers, so [Gate 0](#gates) needs several unrelated
systems.

### Coordinating

ArangoDB 3.12.9, with 200 repositories, 5,000 shared items, 31,083 links, 1,000 sessions and 2,000 claims.

| Question | Result |
|---|---|
| Can two agents claim the same thing at the same moment and both miss it? | **Checking first and then writing: neither was warned in 499 of 500 simultaneous pairs. Writing first and then checking: 0 of 500** |
| Do expired claims disappear on time? | Not by themselves. All 50 were still stored 3 seconds after expiry, as [ArangoDB documents](https://docs.arangodb.com/3.12/index-and-search/indexing/working-with-indexes/ttl-indexes/). A query that checks the time returned none |
| Is "who uses this, who claimed it, who is active there" fast? | Yes. Median 2.2 ms, 95% within 5.6 ms, slowest 15.4 ms (database time only) |
| Can the whole map be computed on each page view? | It took 487 ms for 18,998 links, so it should be stored after each update, not computed each time |

**Design consequences.** Save a claim first, then look for overlaps. Always compare the expiry time in the
query. Store the map summary.

### Checking the review of this plan

On 2026-12-31 an outside review of this plan was checked against the code, and its testable claims were
tried. ArangoDB 3.12.9, 8 writers, 800 events per run, one laptop.

| Question | Result |
|---|---|
| Can a reader that follows a sequence number miss events? | **Yes, if the number is taken in one step and the event written in another: 221 of 800 missed.** Doing both in one query: 0 missed, at about 1,300 events a second |
| Does following a timestamp work? | Not alone: 330 of 800 missed. Reading again from 2 seconds back and dropping repeats: 0 missed |
| How many routes would an edit claim, if editing a file claims every route in it? | Over the last 64 commits to this repository's `app.py`: a median of **22 routes**. Counting only routes whose registration or handler changed: **1** |
| Is the handler enough? | Not always. In 4 of the 64 commits, a changed request or response model affected routes whose handlers were untouched |
| Is it safe to clear the Git LFS filter when cloning unknown code? | No. If LFS is marked required, as its installer does, checkout fails. A bare clone reads files without running any filter |

**Design consequences.** Number and event are written together. Edits claim routes by the lines they touch,
including the models a route uses. The worker never checks files out.

### Reading functions (for phase 3)

| Question | Result |
|---|---|
| Is parsing fast enough? | 301 Python, TypeScript and JavaScript files (47,961 lines) in 0.47 s, none with errors: 2,898 symbols and 15,206 calls |
| Can names identify functions? | No. 206 of 2,339 short names belong to more than one symbol |
| Are links to functions correct? (Python, 1,442 internal calls, compared with a static analyser) | Named directly: 1,207 of 1,208 correct, 84% of calls found. Adding declared types: 122 of 122 correct, 92% found. Guessing from a unique name: 52% of 164 correct |
| Is impact fast at scale? (200,000 symbols, 1,000,000 links) | Three levels and up to 2,000 results: median 16–18 ms, slowest 55 ms. Almost without a limit: still running after 64 s |
| How big are the facts? | 1.9 MB of JSON, 217 KB compressed, for this repository |
| How many files need re-linking after one file changes? | If every name in it changed: median 4, 95th percentile 72, worst 168 of 301 |
| How should names be searched? | Split into words: 41% found in the top 10, against 4% for whole names |

**Design consequences.** Guessed links are shown apart from confirmed ones. Every query has a limit. Only
changed names trigger re-linking. This code is thoroughly typed; untyped code will probably do worse, and
**TypeScript function links have not been measured**.

---

## 7. Architecture

```
 WHO REPORTS                          HUB (new, optional)                     ArangoDB
 ┌───────────────────────────┐      ┌────────────────────────────┐       ┌───────────────┐
 │ Reader (CLI or CI)        │─────▶│ /hub/v1                    │──────▶│ hub_*         │
 │   facts, never source     │      │  map · projects · sessions │       │ collections   │
 │ Claude Code plugin        │─────▶│  claims · status · notices │       │               │
 │   session events          │      └───────┬────────────▲───────┘       │ ───────────── │
 │ GitHub App (phase 2)      │─────▶        │ save and   │ linked        │ core          │
 │   pushes, PRs, checks     │              │ brief      │ memories      │ collections   │
 └───────────────────────────┘      ┌───────▼────────────┴───────┐       │ (unchanged)   │
 WHO ASKS                           │ CORE (unchanged)  /v1      │──────▶│               │
   agents (hub MCP tools)           └────────────────────────────┘       └───────────────┘
   people (web hub, CLI)
```

- **Same database, separate collections.** A link from a memory to a project is then an ordinary graph
  edge. `HUB_DATABASE` can point elsewhere for those who want full separation; linked memories are then
  unavailable.
- **One hub process** serves the API, the web hub and live updates. A second role, `worker`, handles
  GitHub from phase 2.
- **The reader runs where the code already is**, on a developer's machine or in CI. The hub never needs
  the source.
- **A person can use it alone.** `docker compose --profile hub up` adds one container beside the core.

### Layout

| Path | Holds |
|---|---|
| `hub/pyproject.toml` | Package `arango-memory-hub`; extra `reader` (parsers), extra `mcp` |
| `hub/src/arango_memory_hub/schema.py` | `hub_*` collections, indexes, own schema version |
| `…/identity.py` | People, roles, repository permissions |
| `…/facts.py` | Facts format, validation, path rules |
| `…/read/files.py`, `read/manifests.py`, `read/routes.py`, `read/contracts.py` | What to read, and how |
| `…/read/python.py`, `read/typescript.py` | One reader per language |
| `…/link.py` | Turns facts into links with a certainty |
| `…/runs.py` | Index runs: compare, stage, publish |
| `…/map.py` | Map queries and stored summaries |
| `…/projects.py`, `work.py`, `handoffs.py` | Projects, work items, handoffs |
| `…/presence.py`, `claims.py` | Sessions, claims, overlaps |
| `…/status.py` | Signals and status rules |
| `…/events.py`, `notices.py` | Activity, live updates, notices |
| `…/memory.py` | The only file that talks to the core |
| `…/github.py`, `worker.py` | GitHub App and background work |
| `…/erase.py`, `doctor.py` | Erasure, uninstall, health checks |
| `…/api/`, `mcp.py`, `cli.py` | The three ways in |
| `hub/web/` | Web hub source; the built files ship inside the package |
| `hub/plugin/` | Claude Code plugin |
| `hub/tests/`, `hub/eval/` | Tests, boundary tests and evaluations |

---

## 8. Data model

### Map

| Collection | One document per | Main fields |
|---|---|---|
| `hub_repos` | Repository | canonical remote URL, other known URLs, GitHub id, name, default branch, access (`tenant` or `restricted`), indexed commit, reader version, status |
| `hub_components` | Service, library or app inside a repository | stable id, former ids, repository, folder, name, kind, language, how it was found |
| `hub_packages` | Package | ecosystem, name, [package URL](https://github.com/package-url/purl-spec) |
| `hub_contracts` | Route, topic, RPC method, GraphQL field, table, environment variable or image | type, normalized key, serving component if there is one, file and line ranges of its registration, handler and models, shape hash |
| `hub_files` | File that contributed facts | path, content hash, language, read status |
| `hub_calls` | Outgoing call or use, before linking | file, line, method, path, base URL hint, outcome |
| `hub_links` (edge) | Component → package or contract | kind (`publishes`, `depends_on`, `serves`, `calls`, `reads`, `writes`, `emits`, `consumes`), certainty, reason, version, up to 20 locations |
| `hub_map_links` | Stored component-to-component summary | from, to, through what, certainty, counts |
| `hub_link_choices` | A person's confirm or reject | link key, choice, who, when |
| `hub_changes` | Change to a component, contract or link in one run | commit, item, change, before and after summary |

### Coordination

| Collection | One document per | Main fields |
|---|---|---|
| `hub_people` | Person | handle, display name, role, visibility choice |
| `hub_credentials` | Sign-in linked to a person | issuer and subject, or key fingerprint; person; when linked |
| `hub_projects` | Project | name, goal, milestones, lead, members, declared status with author and time |
| `hub_sessions` | Agent session | person, agent name, harness, repository, branch, base commit, title, state, changed paths, last seen, expiry |
| `hub_claims` | Claim | item, intent, person, session, note, origin (`stated` or `inferred`), created, expires |
| `hub_work_items` | Work item | title, project, items affected, assignee, state, link to issue, blocked by |
| `hub_handoffs` | Handoff | from session, project, repository, branch, commit, done, left, questions, taken by, core agent id, memory |
| `hub_signals` | Latest evidence of one kind | project or component, kind, value, source link, observed time |
| `hub_notices` | Notice to one receiver | reason, item, from, receiver, state, expiry |
| `hub_events` | Something that happened | sequence, time, kind, actor, item, project |
| `hub_relations` (edge) | Lasting relation | `includes` (project → repository or component), `member_of`, `about`, `blocks` |
| `hub_memory_links` (edge) | Memory → project, component, contract or work item | `decided`, `about`, `fixed`, `ruled_out`; also tenant and core agent id |

### Later and internal

| Collection | Use | Phase |
|---|---|---|
| `hub_runs`, `hub_staging` | Index runs and uploaded facts that wait to be published | 1 |
| `hub_meta` | Schema version | 0 |
| `hub_deliveries` | GitHub delivery ids already handled | 2 |
| `hub_pulls` | Open pull requests and the items they touch | 2 |
| `hub_symbols`, `hub_refs`, `hub_symbol_links` (edge) | Function-level detail | 3 |

**An item** is anything that can be claimed, linked or watched: a component, a contract, a package, a
folder in a repository, or a work item.

**Why components, not only repositories.** One repository can hold several projects. This one holds six.
A map of repositories would show it as a single dot.

**Live state is looked up by field, not by graph edge.** Sessions and claims change all the time, and the
trial measured this form. Lasting relations and dependencies are edges.

### Identity

| Item | Key is a hash of |
|---|---|
| Repository | tenant + [canonical remote URL](#one-repository-one-record) at first registration. The GitHub id is stored too, so a rename keeps the same repository |
| Component | tenant + repository + [stable id](#stable-component-ids). Folder and kind are not part of it |
| Route | tenant + serving component + method + normalized path |
| Topic, table, environment variable, image | tenant + type + name, plus the server or namespace when known |
| Session | tenant + harness + harness session id + agent id |
| Symbol (phase 3) | tenant + repository + path + qualified name + kind + ordinal for repeats |

Two services can both serve `GET /users`, so a route belongs to the component that serves it. Topics and
tables often have no single owner, so they are shared meeting points.

### One repository, one record

`git@github.com:Acme/Billing.git`, `https://github.com/acme/billing` and a CI address with a token in it are
the same repository. Before anything is stored or compared:

1. Remove any user name, password or token, the scheme, a default port, a trailing `/` and `.git`.
2. Turn the short SSH form into `host/path`.
3. Lowercase the host. Lowercase the path only for hosts known to ignore case, such as GitHub. Other Git
   servers may treat `Acme` and `acme` as different.
4. If SSH uses a local nickname for the host, resolve it with `ssh -G`.

Other addresses for the same repository can be added by hand. A fork is a separate repository. A checkout
with no remote must be given a name.

### Stable component ids

A component gets its id when it is first seen, from its package name or folder. Later runs find it again by,
in order: `id` in `.arango-hub.yml`, package name, then folder. So moving a folder or adding a
`package.json` keeps its links, choices, projects and decisions.

If nothing matches, the old component is marked missing for 30 days and is not deleted. A person can join it
to the new one, and its former id keeps working.

### Indexes

| Collection | Fields | Used by |
|---|---|---|
| `hub_links` | `_to`, `kind`, storing `_from`, certainty, repository | Who uses this |
| `hub_links` | `_from`, `kind`, storing `_to`, certainty | What this uses |
| `hub_claims` | `tenant_id`, `item`, `expires_at` | Overlaps |
| `hub_sessions` | `tenant_id`, `repo`, `seen_at` | Who is active |
| `hub_credentials` | `tenant_id`, `issuer`, `subject`, unique | Finding the person |
| `hub_events` | `tenant_id`, `sequence`; `tenant_id`, `project`, `time` | Live updates; activity |
| `hub_calls` | `tenant_id`, `method`, `path` | Matching calls when a new service appears |
| Live collections | time to live on the expiry time | Clean-up only. Queries always check the time themselves |

**Named graph.** `hub_graph` joins components, contracts, packages, projects and people. It opens in
ArangoDB's own graph viewer, which is useful before the web hub exists. `hub_memory_links` is not part of
it, because one end is a core collection.

**Links to memories can lose their memory.** The core can purge or expire a memory at any time, and it does
not know about hub edges. So reads skip a link whose memory is gone, and a daily clean-up removes it.

**Schema creation.** The hub creates its collections when it starts, with its own version in `hub_meta`.
Map data can always be rebuilt from Git, so an upgrade may re-index it. Projects, choices, handoffs and
memory links cannot be rebuilt, so they always get a real migration.

---

## 9. Building the map

### What is read

1. Start from Git's own file list, so ignored files never appear.
2. Apply exclusions from the repository's `.arango-hub.yml`.
3. Skip vendored folders, minified files, type declarations, protobuf output, binaries, symlinks and files over 1 MB.
4. Never open files that usually hold secrets, such as `.env*`, private keys and credential files.

### Finding components

| Sign | Example |
|---|---|
| A package manifest | `package.json`, `pyproject.toml`, `go.mod` |
| A container file or Compose service | `services: billing:` |
| A route-serving application with neither | A folder with a FastAPI or Express application |
| Stated in `.arango-hub.yml` | Used when the signs are wrong or missing |

### Finding routes and calls

| Part | First release | Rules |
|---|---|---|
| Served routes | FastAPI, Flask, Flask-RESTX, Django, Express, NestJS, Next.js, Go (standard library and common routers); OpenAPI files | Read decorators **and** function-call registration. Join router prefixes |
| Calls | `httpx`, `requests`, `fetch`, `axios` | The path must be an argument of a call. Text elsewhere does not count |
| Helper functions | The project's own `get(path)` or `post(path)` wrappers | Follow a helper that passes its argument on to a known client, up to four steps |
| Relative addresses and gateways | Next.js rewrites, Vite proxy settings, and `rewrites` in `.arango-hub.yml` | `fetch("/api/invoices")` follows the rewrite to the real service and path. Settings files are read, never run, so only literal values count |
| Paths | `/users/${id}`, `/users/{user_id}` | Both become `/users/{}`. Query strings are dropped |

Only the path pattern, method and base URL's variable name are stored. Other string values are never kept.

### Facts format

One record per file, with a format version. Shortened example:

```json
{
  "facts_version": 1,
  "path": "src/api/invoices.ts",
  "content_hash": "sha256:…",
  "component": "apps/web",
  "serves": [],
  "calls": [{
    "type": "route", "method": "POST", "path": "/invoices",
    "base": "env:BILLING_URL", "via": "helper:postJson", "line": 42
  }]
}
```

### Certainty

| Level | Meaning | Examples |
|---|---|---|
| **Confirmed** | Stated somewhere, or checked by a person | Dependency in a manifest whose publisher is known; a service link stated in `calls`; a person confirmed it |
| **Likely** | One good match, service not identified | Method and path match a route in exactly one component |
| **Candidate** | Several matches, or something is missing | Two services serve the path; the method is unknown; the path is built at run time; a common path such as `/health` |

- Warnings and notices use confirmed and likely **package** links, and **stated** service links. A call that the
  scanner found never warns on its own, whatever its certainty: it is evidence for a stated link, or a
  suggestion ([stated service links](#stated-service-links)).
- A variable that deployment files set only for another component gives a likely link, not a confirmed one.
- A base address may hold the first part of a path, such as `/api/v1`. Then the link is at most likely.
- A service is identified by its base URL variable, a Compose or cluster service name, a rewrite rule, or the
  `services` list in `.arango-hub.yml`. An OpenAPI server entry makes a call at most likely.
- A person's answer is kept across updates until the code at that place changes.
- Calls that match nothing are kept, so the link appears when the other repository is added.
- Version differences are shown. If `web` pins version 1.2 of a library that is now at 2.0, the answer
  says so.

### Function-level detail (phase 3)

Phase 3 reads functions, classes and calls with
[tree-sitter](https://tree-sitter.github.io/tree-sitter/), one pinned grammar per language. The linker
tries each step in order and stops at the first match.

| Step | Example | Certainty |
|---|---|---|
| 1. Same scope, class or file, including inherited methods | `self.save()` | Confirmed |
| 2. Imported name, following re-exports | `from shared.money import Money` | Confirmed |
| 3. Declared or constructed type of the receiver | `store: Store` … `store.save()` | Confirmed |
| 4. Import from a package another repository publishes | `import { fmt } from "@acme/ui"` | Confirmed if exactly one export matches |
| 5. Only one symbol in the repository has this name | `thing.recalculate()` | Candidate |
| 6. Several possible targets | `x.save()` | No link; kept with a count |
| 7. External, built-in or not found | `len(x)` | Package use only, or kept as unresolved |

A call to a base method can reach any implementation, so the impact of an implementation includes callers
of the method it overrides. Line numbers are not part of a symbol's key, so moving code inside a file keeps
its links.

---

## 10. Coordination

### Four levels of control

| Level | What the hub does | Phase |
|---|---|---|
| **See** | Shows sessions, claims, work, status and the map | 1 |
| **Warn** | Tells the people and agents affected by an overlap or change | 1–2 |
| **Ask** | Assigns work, requests a handoff or a review. The receiver decides | 1–2 |
| **Act** | Passes a pause, redirect or start request to a harness that supports it, with a person's approval | 5 |

The hub never blocks a commit, edit or merge by default.

### People and agents

- A **person** can have several sign-ins, such as company sign-in in the browser and an API key in Claude
  Code. Each is one record in `hub_credentials`: an OIDC issuer and subject, or a key fingerprint. To link a
  second one, a person creates a short-lived code with the first and enters it with the second. An admin can
  link or unlink too.
- A sign-in belongs to one person at most. A key used by several people is shown as a shared key and cannot
  be linked to a person.
- The core's own sign-in record holds no person, so the hub keeps this itself.
- **Remote MCP needs care.** The core's remote MCP server calls the API with one shared *delegate* key and
  passes on tenant, scope and agents, but not the user. Copying that would turn every remote user into one
  person. Until the user is passed on ([CC-2](#cc-2-who-the-caller-is)), a delegated call to the hub may read,
  but may not claim, assign or report a session.
- An **agent** always belongs to a person or a named service, so there is someone to ask.
- **Roles:** viewer, member, lead (edits projects and assignments), admin (permissions and erasure).
- On one machine with no sign-in set up, everything belongs to one local person. The hub refuses to listen
  on a network address without sign-in.

### Sessions

| State | Meaning | Reported by |
|---|---|---|
| Working | Something happened recently | Any event |
| Waiting | It needs a person, for example to approve something | Notification event |
| Idle | The agent finished its turn | Stop event |
| Ended | The session closed | Session-end event |
| Lost | Nothing was heard for 15 minutes while working | Worked out by the hub |

- A new state or a newly touched file is sent at once. Signs of life are sent at most once a minute, in the
  background.
- **The end of a session is a hint, not a guarantee.** Claude Code gives session-end hooks
  [1.5 seconds by default](https://code.claude.com/docs/en/hooks), and a crash sends nothing. So expiry
  does the real work.
- Sub-agents appear under their parent session.
- Each session keeps its own local state, keyed by session id. Several sessions in
  [Git worktrees](https://git-scm.com/docs/git-worktree) of one repository are therefore separate, while the
  remote address, which worktrees share, puts them in the same repository.
- The hub stores changed file paths, not contents, commands, prompts or replies.

### What the hub cannot see

Sharing is opt-in, so silence proves nothing. "Nobody is active in `web`" would be dangerous if two of five
people have not turned sharing on. Every answer about activity therefore carries a coverage note:

| Coverage | Meaning | Wording |
|---|---|---|
| `partial` | More people changed this repository in the last 30 days than share from it, or a branch or pull request is moving with no session behind it | "No shared session in `web`. At least 2 recent contributors are not sharing, so check before you change it" |
| `unknown` | Nothing to compare with | "No shared session in `web`. The hub cannot tell whether others are working there" |
| `no known gap` | Every recent contributor shares | "No shared session in `web`" |

- There is no "complete". The hub never says that nobody is working there.
- In phase 1 the reader sends only the **number** of recent commit authors, never names or addresses. From
  phase 2, open pull requests and pushes make this better.
- People who do not share are counted, never named. In a team of two or three a count can still point to
  someone, so the setup guide says so.

### Claims

A claim says "I am changing this", for an item, for a limited time.

1. Save the claim. It is never refused.
2. Then look for overlaps and return them. The [trial](#coordinating) shows why the order matters.
3. Both sides learn about the overlap. The hub shows who was first and does not pick a winner.

| Overlap | Meaning | Shown |
|---|---|---|
| Same | The same item, or one folder inside the other | At once, to both |
| Dependent | Someone is changing, or working in, something that uses it or that it uses | At once, to both |
| Nearby | Same component, different part | Only when asked |

- **Stated** claims are made by a person or agent. They last 2 hours and are renewed while the session is
  active.
- **Inferred** claims come from edits, last 30 minutes, are labelled, and never override a stated one. What
  they claim depends on the lines touched:
  - The edit touches a route's registration, its handler, or a request or response model it uses: that route.
  - Anything else in the file: the file only, which counts as *nearby* and warns nobody.
  - The file cannot be read: the file only.
- The plugin works this out on the person's machine from the current file, because line numbers in the index
  belong to the default branch. It sends the names of the routes, not the lines or the code.
- A session never overlaps with itself. Another session of the same person does, and is shown as "your other
  session", because one person running several agents needs that warning too.
- Claims end when the session ends, when their pull request merges, or when they expire.

### Work items

If an issue exists, the work item is a link to it. The hub creates its own only for work that has none,
such as a follow-up an agent found. An item can name the components and APIs it affects, what it is blocked
by, and an assignee. **Assigning is a suggestion.** It appears in the assignee's briefing. It starts
nothing.

### Status

Each project page shows two things side by side:

- **Declared:** what the lead wrote, with name and date.
- **Observed:** signals, each with a source and an age.

| Signal | Source | Phase |
|---|---|---|
| Active sessions, claims, handoffs | Plugin and tools | 1 |
| Work items open, blocked, done | Hub | 1 |
| Last indexed commit | Reader | 1 |
| Commits, pull requests, reviews | GitHub | 2 |
| Issues and milestones | GitHub | 2 |
| Checks and releases | GitHub | 2 |
| Contract changes that dependents have not handled | Map | 2 |

A small set of fixed rules turns signals into one label, and the reasons are always shown:

| Label | Rule |
|---|---|
| Blocked | A work item is blocked, or a required check on the default branch has failed for a day |
| Needs attention | A breaking change has dependents that have not handled it, a claim conflict is open, or a handoff has waited 2 days |
| Active | There was work in the last 7 days and none of the above |
| Quiet | Nothing for 7 days |
| Unknown | The sources are missing or too old to say |

Rules, not an LLM, decide the label. If the declared and observed status disagree, both are shown.

### Handoffs and briefings

**A handoff** records what is done, what is left, open questions, the branch and the commit. The hub keeps
the short structured part. The full account is saved to the memory core through `/v1/store`, so it can be
found later like any other memory.

**Saving to the core.** Handoffs and decisions are stored with `sync: true`. Without it the core answers with
the memory's id before the memory exists, and a failed write would leave a link to nothing. The hub creates
the link only after the core says `committed`. If the core fails, the hub keeps its own part, marks it "not
yet in memory" and tries again. Repeating is safe, because the same content gets the same id.

**A briefing** is what a new session receives. It joins two sources, in at most 1,500 tokens:

1. From the hub: project status, who is active nearby with the coverage note, claims, open handoffs, assigned
   work, and linked decisions.
2. From the core: `/v1/prime` for the task, unchanged.

If the core is unreachable, the hub part is still returned, and the other way round.

### Notices

- A notice is created when an item changes that the receiver uses, is working on, or watches.
- **The hub writes the sentence** from structured fields. Any note a person or agent added is quoted,
  shortened and marked as theirs. This matters because one agent's text would otherwise become another
  agent's instructions.
- At most three notices are given to a session at once, the most serious first. Repeats are merged.
- Wording is factual ("this route changed in commit 4f1c2ab"), as Claude Code's
  [guidance for hook text](https://code.claude.com/docs/en/hooks) recommends.
- A person can mute a project, an item or a kind of notice.

---

## 11. Keeping it current

### The map

```
start run ─▶ send file list with hashes ─▶ hub replies "send these" ─▶ send facts in batches
          ─▶ finish ─▶ link ─▶ publish ─▶ update map summary ─▶ record changes ─▶ send notices
```

- **Same result either way.** Every run declares the full file list, so an incremental run ends in the
  same state as a full one. A test proves this with random edits.
- **The client reads the whole checkout and sends only what is new.** A file's facts also depend on other
  files, such as a router's prefix that is set elsewhere. So the hash is of a file's facts, not of the file.
- **Resumable.** Uploaded facts wait in `hub_staging`. A repeated batch replaces itself.
- **The latest run of a repository counts.** Starting one replaces any that is still open.
- **Publishing is one transaction.** Readers see the old map or the new one. If another repository
  published in between, the work starts again from the new state.
- **Other repositories are re-linked too** when a route or package they use appears, changes or goes away.
  Each run links the whole tenant again and writes only what differs. With 13 real repositories and 24,000
  files this took one to three seconds.

| Trigger | Who | Phase |
|---|---|---|
| `arango-memory-hub index` | A person, or the plugin with consent | 1 |
| CI step on push to the default branch | A team | 1 |
| GitHub push event | An organization | 2 |
| Daily check against the default branch | Worker, to catch missed events | 2 |

The map describes the **default branch**. Open branches and pull requests are shown as work in progress on
top of it, never mixed into it. From phase 3, uncommitted changes can be sent with a question as a
temporary overlay that is not saved.

### Live state

- Sessions, claims and notices are updated by events and expire without them.
- **Before Gate 1**, the read-only page asks for changes every few seconds. That is enough to judge the idea.
- **The full web hub** receives [server-sent events](https://fastapi.tiangolo.com/tutorial/server-sent-events/),
  which need FastAPI 0.135 or later in the hub's own package.
  - Each event and its sequence number are written in **one query** that updates a counter per tenant. A
    later number can then never appear before an earlier one. Conflicts are retried.
  - Each hub process follows that number. A browser that reconnects sends the last one it saw.
  - Permissions are checked for each event sent. A stream closes after 15 minutes and reconnects, so removed
    access or an ended sign-in takes effect.
- GitHub is followed through events rather than polling, as
  [GitHub recommends](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api).

### Every answer is dated

Map answers state the commit they are based on. Status answers state when each signal was observed. A
source that has not reported for longer than expected is marked, not hidden.

---

## 12. Queries and API

### How "what does this affect" works

1. Find the item. If the name matches several, return the choices instead of picking one.
2. Fetch what uses it directly through package links and stated service links, limited to repositories the
   caller may read. Suggested links are listed apart.
3. Continue step by step up to `depth` (default 2, maximum 5), without repeating a component.
4. Stop at the result limit (default 200, maximum 2,000) or the time limit.
5. Add who is active in, or has claimed, each affected component.
6. Rank by distance, certainty, and whether someone is working there now.

### Every map answer has the same shape

```json
{
  "item": { "kind": "route", "component": "billing", "name": "POST /invoices" },
  "based_on": [{ "repo": "acme/billing", "commit": "4f1c2ab", "status": "current" }],
  "affected": [{
    "component": "web", "repo": "acme/web", "certainty": "confirmed", "distance": 1,
    "evidence": [{ "path": "src/api/invoices.ts", "line": 42 }],
    "active": [{ "person": "dana", "agent": "claude-code", "state": "working", "seen": "2m" }]
  }],
  "coverage": { "web": "partial", "not_sharing_at_least": 2 },
  "suggested": 1,
  "stated_nothing": ["docs"],
  "not_covered": { "unmatched_calls": 2, "unread_languages": ["go"] },
  "truncated": false
}
```

If some results are in repositories the caller cannot read, the answer leaves them out and does not reveal
their names or number. An administrator can turn on a plain "some results are hidden" note.

### Endpoints

All under `/hub/v1`.

| Endpoint | Purpose | Package |
|---|---|---|
| `POST /repos`, `GET /repos`, `DELETE /repos/{id}` | Register, list, remove a repository | CG-1a, CG-1k |
| `POST /repos/{id}/runs`, `POST /runs/{id}/manifest`, `/files`, `/finish`, `GET /runs/{id}` | Index run | CG-1a |
| `GET /map` | Component map for a project or the tenant, limited in size | CG-1d |
| `GET /items`, `GET /items/{key}` | Find an item; show its users, uses and activity | CG-1d |
| `POST /impact`, `POST /path` | What it affects; how A reaches B | CG-1d |
| `GET /links/review`, `POST /links/{key}/choice` | Links to confirm; confirm or reject | CG-1d |
| `GET /me`, `GET /people`, `PUT /people/{handle}` | Identity, roles, visibility | CG-1b |
| `POST /projects`, `GET /projects`, `GET`, `PATCH /projects/{id}` | Projects | CG-1c |
| `POST /events` | Session events from any harness, in batches | CG-1e |
| `GET /sessions` | Who is active | CG-1e |
| `POST /claims`, `GET /claims`, `DELETE /claims/{key}` | Claims and overlaps | CG-1f |
| `POST /work`, `GET /work`, `PATCH /work/{id}` | Work items and assignment | CG-1g |
| `POST /handoffs`, `GET /handoffs`, `POST /handoffs/{id}/take` | Handoffs | CG-1g |
| `GET /projects/{id}/status`, `GET /activity` | Status with reasons; what changed since | CG-1g |
| `POST /brief` | Briefing for a new session | CG-1g |
| `POST /credentials/link` | Link a second sign-in to the same person | CG-1b |
| `POST /web/session`, `DELETE /web/session` | Browser sign-in and sign-out | CG-1j |
| `GET /stream` | Live updates | CG-1n |
| `GET /notices`, `POST /notices/{id}/read`, `PUT /watches` | Notices and muting | CG-1f, CG-2d |
| `POST /github/events` | GitHub deliveries (worker) | CG-2a |
| `POST /decisions`, `GET /decisions` | Save through the core and link; list | CG-1m |
| `GET /symbols`, `POST /symbol-impact`, `POST /diff-impact` | Function-level questions | CG-3c, CG-3e |
| `GET /architecture`, `POST /rules/check` | Overview and rules | CG-4d |
| `POST /vulnerabilities/check` | Known vulnerabilities | CG-4b |
| `POST /requests`, `POST /requests/{id}/answer` | Requests to a running agent | CG-5b |

---

## 13. MCP tools

The hub has its own MCP server, `arango-memory-hub mcp`. The core's MCP server and its 11 tools stay as
they are. A client can use either or both.

| Tool | Answers | Package |
|---|---|---|
| `hub_brief` | What do I need to know before I start here? | CG-1h |
| `hub_status` | Where does this project stand, and why? | CG-1h |
| `hub_who` | Who is working on what? | CG-1h |
| `hub_impact` | What uses this, and is anyone working there? | CG-1h |
| `hub_map` | How are these projects connected? | CG-1h |
| `hub_claim` | I am changing this. Does it overlap with anyone? | CG-1h |
| `hub_release` | I am done with this | CG-1h |
| `hub_work` | List, create, assign or update work items | CG-1h |
| `hub_handoff` | Leave a handoff, or take one | CG-1h |
| `hub_activity` | What changed since a given time? | CG-1h |
| `hub_index` | Index or refresh this checkout (local only) | CG-1h |
| `hub_decide` | Save a decision and link it | CG-1h |
| `hub_symbol_impact` | Which functions are affected, including by my uncommitted changes? | CG-3c, CG-3e |

**Rules for every tool**

- Accept plain input such as `POST /invoices`, `owner/repo`, a file path or a project name.
- Answer in about 1,500 tokens by default, with a hard limit of 8,000. Claude Code
  [warns above 10,000](https://code.claude.com/docs/en/mcp).
- Put the most urgent fact first. Text written by people, agents or repositories is marked as quoted.
- Errors say what to do next, for example "not indexed: run `hub_index`".

**Two ways to connect.** Local (stdio) knows the working folder and can index. Remote (HTTP) passes on the
caller's own credential and answers from what is indexed.

---

## 14. Agent connections

### Event format

The hub accepts a small, published event format, so no part of it depends on one harness.

| Event | Main fields |
|---|---|
| `session.started`, `session.active`, `session.waiting`, `session.idle`, `session.ended` | harness, session id, agent name, repository, branch, commit |
| `files.changed` | paths, and the names of the routes touched |
| `task.started`, `task.finished` | title, optional issue link |
| `agent.started`, `agent.finished` | parent session, agent type |

Unknown fields are refused, so nothing private is sent by accident. Events carry an id, and a repeated
event changes nothing.

### Claude Code plugin

A new plugin in `hub/plugin/`, installable from this repository.

| Part | What it does | Package |
|---|---|---|
| Settings | Hub address, credential (marked sensitive), what to share | CG-1i |
| Local reader | Works out which routes an edit touches, in the current worktree | CG-1i |
| MCP server entry | Starts the hub's local MCP server | CG-1i |
| Session-start hook | Reports the session; adds a short briefing | CG-1i |
| Prompt hook | Adds new notices, at most three | CG-1i |
| After-edit hook | On the first edit of a file, asks the hub whether it overlaps with someone and adds a warning if so. Later edits are reported in the background | CG-1i |
| Notification, stop, sub-agent, task and session-end hooks | Keep the session's state right | CG-1i |
| Skill `check-in` | Briefing, claim, and what to watch for | CG-1i |
| Skill `cross-repo-change` | Impact, claims, work items per repository, order of changes | CG-1i |
| Skill `hand-off` | Writes a good handoff | CG-1i |
| Skill `project-status` | Status across projects, with sources | CG-1i |

**Platform facts that shape this**

- At launch, `SessionStart` runs before MCP servers are available, so that hook is a
  [command that calls the hub directly](https://code.claude.com/docs/en/hooks).
- Text from a hook on an edit reaches Claude beside the edit's result, not before it. An overlap warning
  therefore arrives just after the first edit. Claiming first avoids that.
- Task events do not fire in every kind of session, so nothing depends on them.
- In non-interactive runs, background hooks are stopped when the run ends. Short runs may be reported late
  or not at all.
- If the hub is slow or down, hooks give up within a second and the session continues normally.
- **Nothing is reported until the person turns sharing on.** The first run shows exactly what is sent.

### With language servers

Claude Code offers [language server plugins](https://code.claude.com/docs/en/plugins/code-intelligence) for
exact definitions and references in the open project. The hub does not compete with them. The skills tell
the agent to use the language server inside a project and the hub across projects.

### Other harnesses

- **Any MCP client** gets all the tools in phase 1. Its presence is then known only while it uses them.
- **Any program** can send the events above.
- **OpenTelemetry (phase 5).** Claude Code can already export
  [session and repository details](https://code.claude.com/docs/en/monitoring-usage) this way. A receiver
  would add presence without a plugin.
- **Control (phase 5).** Pause, redirect and start requests need a harness that accepts them. Each
  connection states what it supports, and the hub offers only that.

---

## 15. Web hub

It comes in two steps, both served by the hub, so there is nothing else to deploy.

1. **Before Gate 1: one read-only page (CG-1j).** The map, who is active, project status and overlaps, with
   the coverage note. It is enough to see the system and run the pilot.
2. **After Gate 1: the full web hub (CG-1n).** A single-page application with all the views below, using the
   same graph drawing library as the Due-Diligence Room demo.

**Browser sign-in.** The browser never keeps an API key or token. The hub exchanges a company sign-in, or a
key typed once, for a session cookie that scripts cannot read (`HttpOnly`, `Secure`, `SameSite=Lax`).
Requests that change something also need a matching origin and a token against cross-site requests. A cookie
also solves a browser limit: its built-in event stream cannot send an `Authorization` header.

| View | Shows | Phase |
|---|---|---|
| **Map** | Components and their links. Filter by project, kind and certainty. Mark who is active, what is claimed and what has changed | Read-only before Gate 1 |
| **Project** | Declared and observed status with reasons, members, milestones, work, sessions, handoffs, its part of the map | After Gate 1 |
| **All projects** | One row per project: label, reasons, active people, last change | Read-only before Gate 1 |
| **Activity** | What happened, by project, person or item; "since I was last here" | After Gate 1 |
| **Item** | A route, package or component: users, uses, claims, changes, decisions | After Gate 1 |
| **Overlaps** | Open conflicts between claims, sessions and pull requests | Read-only before Gate 1, pull requests in 2 |
| **Links to confirm** | Candidates with their evidence; confirm or reject | After Gate 1 |
| **My work** | My sessions, claims, assignments, notices and sharing choices | After Gate 1 |
| **Function detail** | Symbols and impact inside a component | 3 |

**Rules**

- The map never loads everything. Above 150 components it groups by project and opens on demand.
- Everything on the map is also available as a table, and state is never shown by color alone.
- Every number links to its evidence.
- Actions in the full web hub: edit a project, create and assign work, claim and release, take a handoff,
  confirm a link. Until then, people do these from the command line or through their agent. Anything that changes another person's work says so first.
- There is no ranking of people and no per-person activity total.

---

## 16. Security and privacy

| Threat | Protection | Package |
|---|---|---|
| Private source leaks through the hub | Only facts are stored. The dry run shows exactly what would be sent | CG-0b, CG-1a |
| Secrets in code are indexed | Secret files are never opened. String values are not kept, except route patterns and names | CG-0b, CG-0c |
| A caller learns about a repository they should not see | Every query takes a list of permitted repositories. It applies to the map, counts, sessions, claims, notices, activity, live updates and linked memories. The argument is there from the first query; [restricted repositories](#restricted-repositories) arrive after Gate 1 | CG-1b, CG-1o |
| One agent's text instructs another agent | The hub writes notices from fields. Free text is short, stripped of control characters and marked as quoted. Skills tell the agent to treat it as information | CG-1f, CG-1h |
| False claims or status | Every record carries the signed-in person. Only a lead edits a project. Observed status needs a source | CG-1b, CG-1g |
| Someone reports as another person | The person comes from the credential, never from the event | CG-1b, CG-1e |
| Hostile repository attacks the reader | Never build, import or run it, including settings files such as `next.config.js`. Limits on size, depth, time and memory. Paths with `..` or absolute paths are refused | CG-0b |
| Forged or repeated GitHub events | Signature checked on the raw body before parsing. Delivery ids are remembered | CG-2a |
| Stolen GitHub credentials | Private key held only by the worker. Tokens last an hour, read-only except for the optional comment. Never logged | CG-2a |
| Web session misuse | Session cookie that scripts cannot read; no key or token in browser storage; origin and token checks; strict content policy | CG-1j |
| Secrets or personal data typed into notes | Claim notes, handoffs, work titles, branch names, project text and base addresses pass through the core's `redact_regex` before they are saved. It catches known key formats, email addresses and card-like numbers. It does not catch names or phone numbers | CG-1e, CG-1f, CG-1g |
| "Nobody is working there" is believed when it is not known | Coverage note on every such answer | CG-1e |
| Overload | Limits on files, events, claims, notices and query size | CG-1k |

### Restricted repositories

The first release is for a team whose members may all see the same repositories. Until CG-1o is finished, the
hub **refuses** to register a repository as restricted. It never accepts one and shows it to everyone.

Hidden repositories can also leak indirectly. CG-1o must test each of these:

| Leak | Rule |
|---|---|
| A call disappears from "unmatched" because a hidden repository serves it | For this caller it still counts as unmatched |
| A shared topic, table or route names its hidden owner | The owner is removed from the answer |
| A project is "blocked" because of a hidden repository | Label and reasons are worked out from what the caller may see, and never cached for everyone |
| The stored map summary shows a link to a hidden component | Both ends must be permitted |
| The coverage note counts contributors to a hidden repository | Only permitted repositories are counted |

### Fair to the people shown

Showing who is working on what is useful, and it can also feel like being watched. These are rules, not
settings:

- Sharing is turned on by each person, on each machine, and they can see what was sent.
- A person can appear as "someone in this team". Overlap warnings still work.
- Session details are deleted after 30 days by default. Only the project's history remains, without
  per-session detail.
- No scores, rankings, hours, keystrokes, token counts or prompts.
- The operations guide advises telling the team before turning the hub on.

**Erasure.** Removing a repository deletes everything read from it. Removing a person deletes their
sessions, claims and notices, and replaces their name in history. Tenant erase removes all hub data. A
memory linked to an erased item stays in the core, where the core's own forget rules apply. A memory
forgotten in the core disappears from the hub at once, because the hub does not copy it.

**Loss of access.** If a repository is removed from the GitHub App, reads stop at once and its data is
deleted after a grace period (default 7 days).

---

## 17. Configuration

All settings belong to the hub and start with `HUB_`. It also reads the core's existing connection and
sign-in settings, so one credential works for both. The plan needs no new core setting.

| Setting | Default | Meaning |
|---|---|---|
| `HUB_HOST`, `HUB_PORT` | `127.0.0.1`, `8090` | Where the hub listens |
| `HUB_CORE_URL` | `http://localhost:8080` | The memory core. Empty means no memory features |
| `HUB_DATABASE` | the core's database | Where `hub_*` collections live |
| `HUB_DB_USER`, `HUB_DB_PASSWORD` | the core's login | A database login of its own, recommended in production |
| `HUB_SESSION_LOST_MINUTES` | `15` | Silence before a working session is marked lost |
| `HUB_CLAIM_MINUTES`, `HUB_INFERRED_CLAIM_MINUTES` | `120`, `30` | How long claims last without renewal |
| `HUB_SESSION_RETENTION_DAYS` | `30` | When session details are deleted |
| `HUB_HISTORY_DAYS` | `365` | How long map changes and project events are kept |
| `HUB_MAX_REPOS`, `HUB_MAX_FILES` | `500`, `50000` | Per tenant; per repository |
| `HUB_QUERY_TIMEOUT_SECONDS` | `5` | Return what was found by then, marked as cut |
| `HUB_PURGE_GRACE_DAYS` | `7` | Delay before deleting a disconnected repository |
| `HUB_GITHUB_APP_ID`, `HUB_GITHUB_PRIVATE_KEY`, `HUB_GITHUB_WEBHOOK_SECRET` | none | Worker only |
| `HUB_GITHUB_API_URL` | public GitHub | For a self-hosted GitHub server |
| `HUB_SYMBOLS` | `false` | Function-level detail (phase 3) |
| `HUB_VULNERABILITY_SOURCE` | `none` | `osv` turns on the check (phase 4) |

### Repository file `.arango-hub.yml` (optional)

```yaml
exclude: ["fixtures/**", "legacy/**"]
components:
  - path: "services/billing"
    id: "billing"                              # keeps links when the folder moves
    name: "Billing"
calls:                                         # the services that this repository calls
  - from: "services/billing"                   # left out: the root folder
    to: "acme/users"
services: { "BILLING_URL": "acme/billing" }   # which component a base URL points to
rewrites:                                      # what a gateway or proxy does
  - from: "/api/billing/*"
    to: "acme/billing:/*"
publishes: ["pypi:acme-money"]                # when it cannot be read from the manifest
rules:                                         # phase 4
  - deny: "web -> database"
    reason: "Go through the billing service."
```

This file is repository content, so it can only narrow or describe what is read. It cannot raise limits or
change access.

---

## 18. Operations

| Area | What is added |
|---|---|
| Commands | `arango-memory-hub serve · migrate · worker · mcp · index · status · who · claim · project · links · erase · uninstall · doctor` |
| Doctor checks | Hub schema, core reachable and in the supported version range, stuck runs, repositories behind, silent sources, links with a missing end, core collections the hub's own login can still read or write |
| Metrics | Events received and refused, active sessions, overlaps found, notices sent and muted, run length, links by certainty, query time |
| Schedules | Expiry clean-up, retention, daily freshness check, map summary rebuild |
| Deployment | One more container, from its own image. Compose profile `hub`. The core's image is unchanged |
| Backup | Projects, choices, handoffs and memory links cannot be rebuilt, so include `hub_*` in database backups |
| Docs | `hub/README.md`, `docs/hub/` guides for setup, operations, privacy and the plugin |

---

## 19. Testing and evaluation

### Tests in CI (no keys needed)

| Type | Covers |
|---|---|
| **Boundary** | Rules A1 to A8 in [section 2](#2-additive-by-design) |
| Reader fixtures | Components, manifests, routes, calls and helper functions, including broken files |
| Linker fixtures | Each certainty level: a match, a near miss, an ambiguous case, common paths |
| Update equivalence | Random edits: an incremental run must equal a full run |
| Claims | Simultaneous claims are never both unaware; expiry by query time; nested folders; renewals |
| Presence | Lost, repeated, late and out-of-order events; several worktrees at once; coverage notes |
| Live order | Many writers and several hub processes: no reader misses an event |
| Identity | Same repository from every address form; moved and changed components; several sign-ins for one person; delegated calls |
| Core outage | A failed or repeated save leaves no link without a memory |
| Status rules | Each label and its reasons, missing sources, disagreement between declared and observed |
| Permissions | Two tenants, and restricted repositories: nothing leaks through any endpoint, live update or notice |
| Erasure | Every `hub_*` collection is covered, or the build fails |
| Hostile input | Path tricks, huge files, control characters, instruction-like notes |
| Web hub | Main tasks in a browser, keyboard use, contrast |
| Plugin | Manifest validation; hooks with the hub down, slow and refusing |

### Evaluations

#### E1: map accuracy

Compare the map with one made by hand, for at least three unrelated public multi-repository or multi-service
systems using Python and TypeScript. The maintainer sees the list before work starts. Report correct
links and links found, by kind and certainty.

The three systems must differ, because demo projects are tidier than real ones. Between them they must
include:

1. one repository with several Python and TypeScript services;
2. several repositories, with a front end behind a gateway or rewrite, or a generated API client;
3. routes that are not decorators, and the project's own HTTP helper functions.

At least two must be software that people really run, not a demonstration.

#### E2: coordination benefit

A set of connected fixture repositories, and at least 12 scripted situations in which two or more agents
work at once: both sides of one API, a shared library upgrade, a duplicate fix, a handoff, a blocked
project, and some with no conflict at all. In at least two, one of three agents does not share, to see
whether the others are misled by silence. Three setups:

1. agents on their own;
2. agents with GitHub issues and a shared notes file;
3. agents with the hub.

Measure broken dependents, duplicate work, correct answers to "who" and "where does it stand" questions,
needless warnings, tokens and time, with at least three runs each.

These are paid model calls. Run one situation first to estimate the cost, then get approval for a fixed
spending limit that the runner enforces. Recorded runs can be replayed in CI for free. A replay shows that
the hub and the test still work; it does not show how a model would behave now.

Measure hook time with 50 ms of added round-trip network delay, not only on one
machine. A new secure connection needs several round trips, so it uses up much of the 300 ms.

#### E3: a real pilot

At least two people and three connected repositories, doing their normal work for at least two weeks and 20
agent sessions. If fewer than five real overlaps occur, extend it, because the result would mean little.

Record overlaps found, how many were useful, how often status or coverage was wrong, and how often sharing
was turned off or a kind of notice muted. With so few people, these totals can point to one person, so only
the pilot group sees them.

#### E4: function-level accuracy (phase 3)

Compare links with an independent analyser on at least three open-source projects per language, typed and
untyped. Then break functions on purpose, run the tests, and see how many failing tests the impact answer
had listed.

#### E5: speed and scale

Repeat the trials through the real API, then on real repositories.

### Targets

Only the claim and overlap-lookup rows (database only) have trial
evidence behind them.

| Measure | Target |
|---|---|
| Confirmed package links that are correct | at least 98% |
| Likely package links that are correct | at least 90% |
| Package links found, confirmed or likely | at least 95% |
| Suggested service links that are correct | at least 90% over all measured systems |
| Real service links that teams stated | at least 90%, in the pilot |
| Stated service links that are out of date | at most 1 in 20, after the pilot |
| Simultaneous claims where both sides are unaware | 0 |
| Overlap lookup | 95% within 150 ms at the API |
| Event to visible | 95% within 10 s on the read-only page, 3 s in the full web hub |
| Events missed by a live reader | 0 |
| Answers that treat silence as "nobody is working there" | 0 |
| Needless warnings | at most 1 in 5 |
| Status answers that are right | at least 90% |
| Added time per hook that Claude waits for, with 50 ms network delay | 95% within 300 ms, never more than 1 s |
| Effect on the core's own tests and speed | none |

### Gates

| Gate | After | Continue only if | Otherwise |
|---|---|---|---|
| **0: Is the map right?** | CG-0f | Every row of the [table below](#gate-0-measured-again) is met. Changed on 2027-01-01, after the first version was not passed | Improve matching. Do not build coordination on a wrong map |
| **1: Does it help people and agents work together?** | CG-1l | In E2, broken dependents and duplicate work together fall by at least half against the better of the other two setups, warnings and silence meet their targets, and the pilot group wants to keep it. Service links warn only if at least 90% of the real ones are stated, and at most 1 in 20 is out of date after the pilot; otherwise only package links warn | Stop. Keep the map as a stand-alone tool, or remove the hub. The core is unaffected |
| **2: Is it safe to host?** | CG-2a | Independent security review passed; no permission leak in tests; erasure verified; privacy guide written | Local and single-team use only |

**The first Gate 0 was not passed (2027-01-01).** It also asked for 80% of route links to be found. Measured on Plane, Polar, and Label Studio with its SDK and ML
backend, and then on Dify, which was kept aside as a fair check. Package links met every target on all four.
Route links were correct when made (118 of 120 judged on the first three), but too few were found: 84%, 98%
and **67%**, and **none** of 42 on Dify. The reader did not know Flask-RESTX servers, typed API contracts, Go servers
or calls through a table of endpoints. The first three were added in a second round. Dify then scored 42 of 42, but
it no longer counts as a fair check, and Label Studio is still at 67%.

Flagsmith, seven repositories mapped by hand before their first scan, was the second fair check. **Packages: 9 of 9.
Routes: 0 of 46.** All 46 routes were read on the server's side, but the calls were not: 29 use RTK Query, 10 go
through the project's own helper, 2 keep the address on an object, and 5 were read but not linked to the right
service, because an API description counted as a server. The one confirmed route link named the wrong component.

So package links can be relied on. Links from calls to routes cannot, on a system the scanner has not been
improved on: both fair checks scored zero. Details and limits: [hub/eval](../hub/eval/README.md).

Gate 1 is the important one. A hub nobody trusts, or that warns too often, is worse than none.

### Stated service links

**Status: approved and built on 2027-01-01** (CG-0f).

**Be clear about what this does.** It changes a gate after failing it. The reason is not that 80% was too strict. It
is that the hub should not depend on guessing something the team already knows. The old result stays on record, and
the new gate does not claim that the scanner finds calls.

**Why it is practical.** The 234 calls mapped by hand on the five systems come from only **22 pairs** of caller and
service, 3 to 6 per system. The maps are samples, so a real system may have a few more.

#### What a team writes

One new key in the caller's `.arango-hub.yml`:

```yaml
calls:
  - from: "frontend"              # a component of this repository; left out = the root folder
    to: "flagsmith/api"           # named as in `services` and `rewrites`
  - from: "worker"
    to: "acme/billing"
    routes: ["POST /invoices"]    # optional: only these
  - from: "docs"
    to: []                        # an empty list: calls no other service
```

- A repository states only what **it** calls. It cannot state that somebody else calls it.
- **Nothing stated means unknown**, never "calls nothing". Answers say which components have stated nothing.
- A name that fits no component, or several, is reported and makes no link. It is never guessed.
- An entry with an unknown key is refused. A misspelled `from` would otherwise speak for the root folder.
- A target the reader may not see is shown as "one link not visible to you", without its name. This comes with
  the hub's permissions in phase 1; the command line shows whoever runs it their own checkouts.
- In a public repository this file is public. The guide says not to name private services in it.

#### What each kind of link may do

| Link | Certainty | Warns people | Counted in "what does this affect" |
|---|---|---|---|
| Package link from a manifest | Confirmed or likely, as now | Yes | Yes |
| Service link stated in the file, or confirmed by a person | Confirmed | Yes | Yes |
| Call found by the scanner, **between two components whose link is stated** | Evidence for that link | Adds the file and line to the warning | Yes |
| Call found by the scanner, link **not** stated | Suggestion, whatever its certainty is today | **No** | Apart, under "suggested" |

- When a route changes in a way that can break callers, every component that states a link to that service is told
  once. The notice says whether a call to that route was seen: "web calls this service; a call to this route was
  seen at src/api.ts:42", or "no call to this route was seen, which does not prove there is none".
- If `routes` is given, only changes to those routes are sent. This is the team's choice, because a forgotten route
  then stays silent.
- An API description no longer makes a link confirmed. That rule gave the only confirmed route link of the
  evaluation, and it was wrong.

#### Help with writing it

- `arango-memory-hub suggest .` prints the lines it would add, each with the calls that support it. It never edits
  the file. Agents can run it and propose the lines in a pull request.
- `scan` reports stated links whose target is gone, and suggestions that are not stated yet. That is how an old
  file is noticed. The scanner can miss calls, so "no call was seen" never marks a stated link as wrong.

#### Gate 0, measured again

| Measure | Target | Result, 2027-01-01 |
|---|---|---|
| Package links: found, and correct | at least 95%, and 98%, per system | 234 of 234, and all correct |
| Stated links that are valid and appear on the map | all | 22 of 22 |
| Wrong, ambiguous or missing names that are reported and make no link | all, tested with planted mistakes | 128 of 128 |
| Warnings that rest only on a suggestion | 0 | 0 |
| Suggested links between components that are correct | at least 90% over the five systems together; one system has too few to judge alone | **22 of 24, 92%. One of them is borderline; without it, 21 of 24, 88%** |
| Service links the scanner would have suggested | reported, **no target** | 16 of 22: all on four systems, none of 6 on Flagsmith |

**The suggestions row depends on one judgement.** Polar's SDK generator never calls the API itself, but it holds
hand-written SDK code that does. It is counted as correct, as such templates were in the earlier maps. Details:
[hub/eval](../hub/eval/README.md).

This gate mostly proves that stated links are handled properly. It **cannot** prove that teams state them fully and
keep them right. So Gate 1 gets two more conditions, measured in the pilot:

- at least 90% of the real service links are stated, checked with the owners of each component;
- after the pilot, at most 1 in 20 stated links is out of date.

If either fails, service links stay out of warnings and the hub works with package links only.

#### What it costs, and what it gives up

- Each team keeps a short file, and a forgotten line is a missed warning. The scanner only softens this.
- Warnings about a changed route can reach a caller that does not use it. "Needless warnings, at most 1 in 5" stays
  a Gate 1 target and now matters more.
- Scanner work stops here. RTK Query, project helpers and other call styles would only improve suggestions, so each
  waits for a real user who needs it.

#### Work package

**CG-0f. Stated service links** (M, after CG-0e)
- *Build:* the `calls` key and its checks; stated links in the linker; the rules in the table above; `suggest`;
  reports of stale names and unstated links; the guide.
- *Done when:* the new Gate 0 table is measured on the five pinned systems, with their stated links written
  from the hand-made maps; older files without `calls` read as before; the order of repositories changes nothing.

No change to `core/`. Phase 1 still needs its own approval after Gate 0.

---

## 20. Work packages

Conventions follow [ROADMAP.md](ROADMAP.md): branch → pull request → squash-merge, with keyless CI
green. **Sizes are scope, not time:** S = one small pull request, M = one normal pull request, L = split
into several.

### Overview

| # | ID | Track | Item | Size | Depends on |
|---|----|-------|------|------|-----------|
| 1 | CG-0a | Base | Hub package, schema, boundary tests | M | — |
| 2 | CG-0b | Map | Facts format, file rules, components and manifests | L | CG-0a |
| 3 | CG-0c | Map | Routes served and called | L | CG-0b |
| 4 | CG-0d | Map | Linker with certainty | M | CG-0b, CG-0c |
| 5 | CG-0e | Map | Map accuracy evaluation → first Gate 0, not passed | M | CG-0d |
| 5a | CG-0f | Map | [Stated service links](#stated-service-links) → **Gate 0** | M | CG-0e |
| 6 | CG-1a | Map | Index runs, command line, CI step | L | CG-0d |
| 7 | CG-1b | Base | People, linked sign-ins, roles | M | CG-0a |
| 8 | CG-1c | Coordination | Projects | M | CG-1a, CG-1b |
| 9 | CG-1d | Map | Map queries and link review | M | CG-1a, CG-1b |
| 10 | CG-1e | Coordination | Event format and live sessions | M | CG-1b |
| 11 | CG-1f | Coordination | Claims, overlaps and first notices | L | CG-1d, CG-1e |
| 12 | CG-1g | Coordination | Work, status, activity, handoffs, briefing | L | CG-1c, CG-1f |
| 13 | CG-1m | Coordination | Decisions linked to projects and items | M | CG-1d, CG-1g |
| 14 | CG-1h | Access | MCP server and tools | M | CG-1f, CG-1g, CG-1m |
| 15 | CG-1i | Access | Claude Code plugin | L | CG-1h |
| 16 | CG-1j | Access | Read-only web page | M | CG-1f, CG-1g |
| 17 | CG-1k | Base | Erasure, uninstall, limits, health, docs, release | M | CG-1f, CG-1g |
| 18 | CG-1l | Coordination | Coordination evaluation and pilot → **Gate 1** | L | CG-1i, CG-1j, CG-1k |
| 19 | CG-1n | Access | Full web hub | L | CG-1j, CG-1l |
| 20 | CG-1o | Base | Restricted repositories | L | CG-1b, CG-1l |
| 21 | CG-2a | Base | Worker and GitHub App → **Gate 2** | L | CG-1a, CG-1k, CG-1o |
| 22 | CG-2b | Coordination | Issues and pull requests as work | L | CG-2a |
| 23 | CG-2c | Coordination | Checks and releases in status | M | CG-2a |
| 24 | CG-2d | Both | Contract changes and notices | L | CG-1f |
| 25 | CG-2e | Map | Topics, RPC, GraphQL, tables, environment, images | L | CG-1a |
| 26 | CG-2f | Both | Pull request comment | M | CG-2b, CG-2d |
| 27 | CG-3a | Map | Function readers for Python and TypeScript | L | CG-1a |
| 28 | CG-3b | Map | Function linker and accuracy evaluation | L | CG-3a |
| 29 | CG-3c | Map | Function impact | L | CG-3b, CG-1d |
| 30 | CG-3d | Map | Function links across repositories | M | CG-3b |
| 31 | CG-3e | Both | Impact of uncommitted changes | L | CG-3c |
| 32 | CG-4a | Base | Permissions from GitHub, sign-in for remote MCP | L | CG-2a |
| 33 | CG-4b | Map | Vulnerable packages | M | CG-1d |
| 34 | CG-4c | Map | History and owners | M | CG-1a |
| 35 | CG-4d | Map | Architecture overview and rules | L | CG-1d |
| 36 | CG-4e | Base | Load and scale test | M | CG-2a |
| 37 | CG-4f | Both | Documents and decision records | M | CG-1m |
| 38 | CG-5a | Access | Other harnesses and OpenTelemetry | L | CG-1e |
| 39 | CG-5b | Coordination | Requests to running agents, approvals | L | CG-1i, CG-1f |
| 40 | CG-5c | Map | More languages | L | CG-3b |
| 41 | CG-5d | Map | Compiler index import | M | CG-3b |
| 42 | CG-5e | Map | Links seen at run time | L | CG-1d |
| 43 | CG-5f | Map | Code search | M | CG-3a |
| 44 | CG-5g | Map | Similar code across repositories | M | CG-5f |
| 45 | CG-5h | Access | TypeScript client | M | CG-1g |
| 46 | CG-5i | Coordination | Other issue trackers | M | CG-2b |

**Can run in parallel.** After CG-0a: the map packages (CG-0b onward) and people (CG-1b). After CG-1a
and CG-1b: projects, map queries and sessions. After Gate 1: CG-1n, CG-1o, and phases 3 and 4 are mostly
independent. Phase 2 starts with the GitHub App, which needs CG-1o.

**First release, up to Gate 1 (phase 1A):** items 1–18. A trusted team with several connected repositories
gets the map, live sessions, claims, status, handoffs, linked decisions, the plugin and a read-only page,
all without a GitHub App.

**After Gate 1 (phase 1B):** items 19 and 20, the full web hub and restricted repositories. They are the
largest parts that Gate 1 does not need, so they wait until coordination has proved useful.

**If only the map is wanted first:** items 1–7 and 9 give that alone.

### Phase 0: prove the map

**CG-0a. Hub package, schema and boundary tests**
- *Build:* `hub/` with its own `pyproject.toml` and lock file; `ensure_hub_schema()`; settings; health
  endpoint; container image; Compose profile `hub`; a CI job of its own.
- *Boundary tests first:* rules A1, A2, A3, A6 and A7 are written before any feature.
- *Done when:* the hub starts and creates only `hub_*` collections; uninstalling removes them; every core
  test passes unchanged with the hub installed, running and stopped; the core image is identical in content.

**CG-0b. Facts, components and manifests**
- *Build:* facts models and validation; Git file listing, ignore rules and secret-file exclusion; component
  detection; `pyproject.toml`, `setup.cfg`, `setup.py` (parsed, never run), `requirements*.txt`, `uv.lock`, `poetry.lock`, `package.json`, npm, pnpm and
  Yarn lockfiles, `go.mod`; workspaces; local path dependencies; declared and locked versions;
  [canonical repository addresses](#one-repository-one-record); [stable component ids](#stable-component-ids).
- *Done when:* the components of this repository are found, including the example with no manifest once it is
  named in `.arango-hub.yml`; a planted `.env` and private key are never opened; reading twice gives
  identical output; SSH, HTTPS and token addresses, and a worktree, give one repository; moving a folder or
  adding a manifest keeps the component's id.

**CG-0c. Routes served and called**
- *Build:* served routes for the frameworks in [section 9](#finding-routes-and-calls), by decorator and by
  function call; router prefixes; OpenAPI files; client calls with method, path and base URL hint; helper
  functions up to four steps; rewrites and proxy settings; line ranges of each route's registration,
  handler and models.
- *Done when:* on this repository it finds all 26 routes and all 45 call sites from the trial, with the
  method for every one that goes through the client's helpers; text that only mentions a route makes no
  link; a path built at run time is reported as not covered; a relative call through a declared rewrite reaches
  the right route.

**CG-0d. Linker with certainty**
- *Build:* package and route matching, service identification, common-path list, reasons, evidence, stored
  unmatched calls.
- *Done when:* all five known links in this repository appear with the right certainty; the `/health` link
  is only a candidate; adding repositories in any order gives the same map.

**CG-0e. Map accuracy evaluation**
- *Build:* E1, with systems pinned by commit and the hand-made maps stored beside them.
- *Done when:* results by kind and certainty are recorded, and Gate 0 is decided.

### Phase 1: shared map and live work

**CG-1a. Index runs, command line and CI step**
- *Build:* the run in [section 11](#11-keeping-it-current); staging; publishing; re-linking of other
  repositories; map summary; change records from the first run; `index`, `status` and `--dry-run`; a small
  reusable GitHub Action that runs `index` on the default branch.
- *Done when:* incremental equals full in randomized tests; a run stopped at any point can be repeated; two
  runs at once leave one correct result; the dry run sends nothing; a pull request from a fork gets no
  secret.

**CG-1b. People, linked sign-ins and roles**
- *Build:* people with several credentials, using the core's existing verification; linking and unlinking;
  roles; limits on delegated calls. **Every query function takes the permitted repositories as a required
  argument from the first day.** Until CG-1o, that is every repository of the tenant.
- *Done when:* one person using company sign-in and an API key is one person everywhere; a sign-in cannot
  belong to two people; a linking code works once and expires; a delegated call cannot claim or report; a
  query without the permission argument fails the build; registering a restricted repository is refused; the
  hub refuses a network address without sign-in.

**CG-1c. Projects**
- *Build:* projects that include repositories or single components; goal, milestones, lead, members,
  declared status; suggested projects from connected parts of the map; `project` on the command line.
- *Done when:* a component can belong to two projects; a project the viewer may only partly see shows only
  that part.

**CG-1d. Map queries and link review**
- *Build:* `GET /map`, items, impact, path; limits, ranking and the answer shape; confirm and reject, also as
  `links` on the command line.
- *Done when:* an ambiguous name returns choices; cycles and very widely used packages end cleanly; anything
  cut is reported; a rejected link stays rejected after re-indexing.

**CG-1e. Event format and live sessions**
- *Build:* the published format and its JSON schema; batch endpoint; session states; loss detection;
  sub-agents; retention; the [coverage note](#what-the-hub-cannot-see).
- *Done when:* repeated, late and out-of-order events give the same state; a killed session becomes lost on
  time; an event with an unknown field is refused; the person always comes from the credential; two sessions
  in two worktrees stay separate; no answer about activity can be built without a coverage note.

**CG-1f. Claims, overlaps and first notices**
- *Build:* claims on any item; write-then-check; same, dependent and nearby overlaps; inferred claims from
  the lines touched; renewal; notices to both sides; the event counter from [section 11](#live-state).
- *Done when:* the simultaneous-claim test passes 1,000 times with neither side unaware; an expired claim is
  never returned, even before the database removes it; an overlap across two repositories is found from the
  map; repeated overlaps make one notice; editing a comment in a file with 26 routes claims none of them;
  editing one handler, or a model it uses, claims that route.

**CG-1g. Work, status, activity, handoffs and briefing**
- *Build:* work items and assignment; signals and the rules in [section 10](#status); activity since a time;
  handoffs saved through the core; briefing joined with `/v1/prime`.
- *Done when:* every status label lists its reasons and their age; a handoff left by one agent is in the next
  agent's briefing and can be found through the core's normal search; with the core down, the hub's part
  still works.

**CG-1m. Decisions linked to projects and items**
- *Build:* save a decision through the core with the caller's credential, then link it to projects,
  components, contracts and work; linked decisions in briefings, items and impact; a note when the item
  changed after the decision; clean-up of links whose memory is gone. `hub_decide` itself comes with CG-1h.
- *Why before Gate 1:* it is the main reason to build this on a memory core, and the
  [worked example](#worked-example) depends on it.
- *Done when:* a decision stored by one agent appears when a permitted agent looks at that API; the core's
  agent rules still apply; forgetting the memory in the core removes it from every hub answer; an old
  decision is shown with a warning, never hidden; a failed save never leaves a link without a memory.

**CG-1h. MCP server and tools**
- *Build:* the hub's own server, stdio and HTTP; the first 12 tools; trimming; quoted-content marking.
- *Done when:* both servers run side by side in one client; the core's server is unchanged; no answer
  exceeds the hard limit.

**CG-1i. Claude Code plugin**
- *Build:* manifest, settings, hooks and four skills from [section 14](#claude-code-plugin); consent on first
  use; a view of what was sent.
- *Done when:* a clean machine can install, connect, share and receive a warning by following the guide;
  with the hub stopped, the session shows no error and no noticeable delay; nothing is sent before consent;
  prompts, commands and file contents never appear in captured traffic; sessions in two worktrees of one
  repository each get their own warnings.

**CG-1j. Read-only web page**
- *Build:* one page with the map, who is active, project status and overlaps; browser sign-in with a session
  cookie; refresh every few seconds.
- *Done when:* a new claim appears within the target; the coverage note is visible wherever activity is; no
  key or token is in browser storage; everything on the map is also in a table.

**CG-1k. Erasure, limits, health, docs and release**
- *Build:* erase a repository, a person or a tenant; uninstall; limits; doctor; metrics; guides; release job
  on `hub-v*` tags.
- *Done when:* after erasure no trace remains in any `hub_*` collection; a core release does not build or
  publish the hub, and the other way round.

**CG-1l. Coordination evaluation and pilot**
- *Build:* E2 fixtures, situations and report; the E3 pilot.
- *Done when:* Gate 1 is decided and recorded, whatever the result.

**CG-1n. Full web hub** (after Gate 1)
- *Build:* the remaining views in [section 15](#15-web-hub); editing; live updates.
- *Done when:* two browsers on two hub processes and an agent see a new claim within the target, and no event
  is missed under load; the map stays usable at 1,000 components; the main tasks work by keyboard; a viewer
  cannot edit; removing access closes a stream within 15 minutes.

**CG-1o. Restricted repositories** (after Gate 1)
- *Build:* restricted repositories; key and claim lists of repositories, held by the hub; the rules in
  [section 16](#restricted-repositories).
- *Done when:* leak tests pass on every endpoint, live update and notice, including each indirect leak;
  a new endpoint without a leak test fails the build.

### Phase 2: status from real events

**CG-2a. Worker and GitHub App**
- *Build:* `worker` role; durable queue with leases; app sign-in; events for push, pull request, issues,
  checks, installation, repository rename, transfer and deletion; first index on install; daily check; a
  guide for creating the app.
- *Design notes from GitHub's documentation:*
  - Reply [within 10 seconds](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks):
    check the signature, queue the work and return.
  - [Installation tokens last one hour](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app)
    and their format is changing, so never check their length.
  - Each event needs its own [read permission](https://docs.github.com/en/webhooks/webhook-events-and-payloads):
    contents, pull requests, issues and checks. Someone who only wants the map grants contents alone.
  - Clones are temporary, bare and one commit deep, without submodules, and are read in a separate, limited
    process. Files are read straight from Git's store and never checked out, so no hook or filter from a
    repository or from the machine's settings can run. Only HTTPS is allowed.
  - For a small push, reading the changed files through GitHub's API may avoid a clone. Use it only if it
    measures faster within the request limit.
- *Done when:* a push updates the map with no manual step; forged, repeated and out-of-order events are
  harmless; killing the worker loses nothing; uninstalling stops reads at once; Gate 2 is passed.

**CG-2b. Issues and pull requests as work**
- *Build:* issues, sub-issues, dependencies and milestones as work items; pull requests with the items they
  touch; matching of sessions to pull requests by branch; claims released on merge.
- *Done when:* an issue is never copied into a second, separate record; closing it on GitHub closes it here;
  two open pull requests on both sides of one API appear as an overlap.

**CG-2c. Checks and releases in status**
- *Build:* default-branch checks, releases and tags as signals.
- *Done when:* a broken default branch changes the label with a link to the failed check; a repository with
  no checks says "unknown", not "fine".

**CG-2d. Contract changes and notices**
- *Build:* compare each run with the last: route removed, method or path changed, required field added,
  package major version, schema change; judge from OpenAPI or type definitions where they exist; list
  dependents that have not handled it; notices, watches and muting.
- *Done when:* a removed route notifies exactly the components that call it; an added optional field
  notifies nobody; a change that cannot be judged is labelled "changed", not "breaking".

**CG-2e. Other contracts**
- *Build:* message topics, protobuf and gRPC, GraphQL, SQL tables from migrations and queries, environment
  variables, container images, Compose files.
- *Done when:* each type has a two-repository fixture and its own accuracy result. Each can ship alone, most
  requested first.

**CG-2f. Pull request comment**
- *Build:* one comment, updated in place: components affected elsewhere, overlapping work, linked decisions.
  Needs permission to write to pull requests, so it is a separate choice.
- *Done when:* nothing is posted when there is nothing useful to say; nothing from a repository the pull
  request's readers cannot see is included.

### Phase 3: down to the function

**CG-3a. Function readers.** *Build:* functions, classes, methods, types, imports, re-exports, calls,
annotations and tests for Python, TypeScript, TSX and JavaScript. *Done when:* fixtures match exactly;
broken files are read partly; no string values appear in the facts.

**CG-3b. Function linker and accuracy.** *Build:* the steps in
[section 9](#function-level-detail-phase-3), inheritance, stored references for re-linking, and E4.
*Done when:* the trial's Python figures are matched or beaten; confirmed links are at least 98% correct per
language; TypeScript is measured; guessed links are never shown as confirmed.

**CG-3c. Function impact.** *Build:* level-by-level search over a covering index, budgets, tests in their own
list, and `hub_symbol_impact`. *Done when:* 95% within 300 ms at the API for three levels and 200 results at
1 million links; in E4, at least 85% of truly affected tests are listed.

**CG-3d. Function links across repositories.** *Build:* imports matched to exported symbols in the publishing
repository; version-mismatch notes. *Done when:* renaming an exported function shows its callers in two other
repositories, in either indexing order.

**CG-3e. Impact of uncommitted changes.** *Build:* facts for changed files sent with the question; added,
removed, signature-changed and body-changed symbols; the same for a pull request. *Done when:* an uncommitted
rename shows its callers; nothing from it is saved; claims can name the exact functions being changed.

### Phase 4: organization

**CG-4a. Permissions from GitHub.** *Build:* match a signed-in person to the repositories they can read on
GitHub; refresh and expire; OAuth sign-in for the remote MCP server, passing the user on as well as the tenant
([CC-2](#cc-2-who-the-caller-is)).
*Done when:* losing access on GitHub removes it here within the refresh period; access that cannot be
confirmed is refused.

**CG-4b. Vulnerable packages.** *Build:* [OSV](https://google.github.io/osv.dev/post-v1-querybatch/) lookups
for public packages, off by default; import of a software bill of materials, including GitHub's
[request-then-fetch export](https://docs.github.com/en/rest/dependency-graph/sboms). *Done when:* internal
package names are never sent; the answer separates "declared" from "imported".

**CG-4c. History and owners.** *Build:* when a link appeared or went away; owners from the repository's own
owners file; suggested reviewers. *Done when:* "what changed this week around billing" is answered with
commits; commit authors are not stored.

**CG-4d. Architecture overview and rules.** *Build:* areas, most-used components, cycles, and allow or deny
rules between components, with an exit code for CI and a baseline for existing violations. *Done when:* a
planted cycle and a planted violation are found with file, line and reason.

**CG-4e. Load and scale.** *Build:* E5 with 500 repositories and 1,000 sessions; a sizing table. *Done when:*
recommended limits are backed by measurements, and the core's own speed is unchanged beside a busy hub.

**CG-4f. Documents and decision records.** *Build:* Markdown decision records and "why" comments, linked to
the items they name. *Done when:* a decision record naming a route appears on that route's page.

### Phase 5: harness control and wider, on demand

| ID | Build | Done when |
|---|---|---|
| CG-5a | Connections for other harnesses; an OpenTelemetry receiver that keeps only the fields in the event format | A session from a second harness appears beside a Claude Code session |
| CG-5b | Requests to pause, redirect or start; items that need approval, using the harness's own approval prompt; a full record of who asked and who agreed | Nothing acts without a person's approval; an unsupported request says so; a refused request changes nothing |
| CG-5c | Go and SQL, then Java, C#, Rust and shell, for routes and for functions | Each passes the accuracy targets, or is labelled experimental |
| CG-5d | Import of [SCIP](https://github.com/scip-code/scip) indexes | Accuracy rises on a project where syntax alone does poorly |
| CG-5e | Service-to-service links from OpenTelemetry traces | A call built at run time appears as confirmed |
| CG-5f | Search by name, words and, if wanted, meaning | It clearly beats plain keyword search on a fixed set of questions |
| CG-5g | Similar functions across repositories | A reviewed sample shows useful matches |
| CG-5h | Typed TypeScript client for `/hub/v1` | The same questions work from a TypeScript agent |
| CG-5i | One more issue tracker, chosen by demand | Work stays in one place, with no second copy to maintain |

---

## 21. What changes in the existing repository

Everything new lives in `hub/` and `docs/hub/`. These existing files change, and none of them is core code:

| File | Change | Package |
|---|---|---|
| `docker-compose.yml` | A `hub` service behind the `hub` profile. `docker compose up` behaves as before | CG-0a |
| `.github/workflows/ci.yml` | A separate hub job, and the boundary tests | CG-0a |
| `.github/workflows/` | A new hub release workflow. `release.yml` is not changed | CG-1k |
| `.claude-plugin/marketplace.json` | New file, so the plugin installs from this repository | CG-1i |
| `docs/README.md`, `docs/ROADMAP.md` | Links to this plan and, later, to the hub's guides | now, CG-1k |
| `README.md` | One line under a new "Optional add-ons" heading, once released. The project's description stays | CG-1k |

**Core code: nothing without approval.** The plan works with `core/src` as it is. The four
[proposed core changes](#proposed-core-changes) would touch it, each in its own pull request and only after
the maintainer approves it.

---

## 22. Risks

| Risk | Effect | Response |
|---|---|---|
| The hub slowly turns the project into something else | The core's purpose blurs | Rules A1 to A8 tested in CI; every core change approved first; separate package, release and docs; core priorities come first |
| The map is wrong or full of gaps | False or missing warnings | Gate 0 before coordination; certainty levels; people can correct links |
| Teams forget to state a service link, or leave an old one | A missed or needless warning | "Nothing stated" is shown as unknown; `suggest` and `scan` point at differences; two conditions at Gate 1 |
| Too many warnings | People turn it off | Only package links and stated service links warn; limits and muting; needless warnings measured at Gate 1 |
| Status goes stale | It is trusted when it should not be, then never again | Evidence first, ages shown, expiry everywhere, an "unknown" label |
| Only part of a team shares | Silence looks safe when it is not, which is worse than having no hub | Coverage note on every answer about activity; tested at Gate 1 with an agent that does not share |
| People feel watched | The team refuses it, rightly | Opt-in sharing, no scores, short retention, visible data; a rule, not a setting |
| It becomes a second issue tracker | Double work | Issues are linked, never copied; own items only when no issue exists |
| Agents ignore it | No benefit | Hooks report and warn without the agent having to remember; E2 measures it |
| One agent misleads another through the hub | Wrong or harmful actions | The hub writes notices from fields; free text is quoted and short |
| Harness features change | Broken presence | A small own event format; a thin plugin; tests against current versions |
| Core internals change under the hub | Hub breaks | Pinned version range, contract tests, reported on core changes without blocking them |
| Private code exposure | Serious harm | Facts only; permissions as a required argument; Gate 2 |
| Scope is large | Half-finished feature | The full web hub and restricted repositories wait for Gate 1; each phase is useful alone; the map can stand without the rest |

---

## 23. Decisions

### Decided by the maintainer

| # | Decision | Answer |
|---|---|---|
| D1 | Where the hub lives | This repository, in `hub/`, as a separate package. The plan and code are public |
| D2 | Core changes | Allowed when they improve the whole project. Each is reviewed and approved before any work |
| D3 | First users | A small trusted team whose members may all see the same repositories. Restricted repositories therefore wait until after Gate 1 |
| D4 | What the hub does about overlaps | Warns only. Optional approvals come in phase 5 |
| D5 | Where tasks live | In GitHub issues. The hub adds only what has no issue |
| D6 | How people are shown | By handle, opt-in, 30 days of session detail, no per-person totals |
| D7 | Systems for Gate 0 | Public open-source systems. The maintainer sees the list first |
| D8 | Name | Project Hub, package `arango-memory-hub` |
| D13 | When the full web hub is built | After Gate 1. The first release has a read-only page with the map, who is active, status and overlaps |
| D9 | Start building phase 0 | Yes, on 2027-01-01. Phase 0 only; Gate 0 decides what follows |
| D14 | Service links | Teams state them in `calls`; what the scanner finds never warns; new Gate 0 and two new Gate 1 conditions; build CG-0f (2027-01-01) |
| D15 | Is [Gate 0](#gate-0-measured-again) passed? | Yes (2027-01-01), with the borderline case known |
| D16 | Start phase 1 | CG-1a only (2027-01-02), after the phase 0 pull requests are merged. Each later package is asked for separately |
| D10 | Core changes | [CC-2](#cc-2-who-the-caller-is) and [CC-3](#cc-3-read-memories-by-id) approved, to be built only once phase 1 is approved. [CC-1](#cc-1-a-purge-that-covers-add-ons) and [CC-4](#cc-4-a-supported-interface-for-add-ons) are decided later |
| D11 | Budget for the coordination test | One situation first, asked for when phase 1 reaches it; then a fixed limit that the runner enforces |
| D12 | Who runs the GitHub App | Each organization runs its own |

### Still open

| # | Decision | Recommendation | Needed before |
|---|---|---|---|
| D10 | CC-1, a purge that covers add-ons | Decide before hosting for others | CG-2a |
| D10 | CC-4, a supported interface | Wait for what CG-1b shows | After CG-1b |

---

## 24. Out of scope

- Any change to the memory core's purpose, and any core change that has not been approved.
- Scheduling, running or hosting agents. Phase 5 passes requests to a harness that does.
- A general issue tracker, chat, or time tracking.
- Measuring people's performance.
- Automatic refactoring or code generation from the map.
- Data-flow or taint analysis for security research.
- A complete map for every branch or every past commit.
- Automatic updates from Git hosts other than GitHub. The command line works with any Git repository.
- A shared hosted service run by this project.

---

## 25. Proposed core changes in detail

**Status: CC-2 and CC-3 approved on 2027-01-01, to be built only once phase 1 is approved. CC-1 and CC-4 are
decided later. Nothing is started.** The descriptions of today's behavior come from the code at 792e6dc.

### CC-1: a purge that covers add-ons

- *Today:* `purge()` in `security/forget.py` removes a tenant's data from fixed lists of collections. One of
  them, `_SIDE_COLLECTIONS`, already exists for data owned by an adapter, but only the core can add to it.
- *Change:* a core setting, `PURGE_EXTRA_COLLECTIONS`, empty by default. A hard purge also removes that
  tenant's documents from the listed collections and adds them to the returned counts.
- *Two kinds of purge:* a **tenant** purge clears every listed collection. An **agent** purge clears only
  documents that carry that `agent_id`. Most hub data belongs to a repository or a person, not to a core
  agent, so it stays. Handoffs and memory links do carry `agent_id`, so they go.
- *Rules:* every document in a listed collection must carry `tenant_id`. A core collection in the list is
  refused at startup. A missing collection counts as zero.
- *Not covered:* a soft forget. The hub hides linked memories by itself once the core marks them forgotten.
- *Risk:* it deletes more data than before, but only where an operator lists a collection.
- *Done when:* with the setting empty, results are identical to today; with it set, one tenant's rows go and
  another tenant's stay; an agent purge leaves no memory link behind.
- *Size:* S. *Decide at:* CG-2a, before hosting for others.

### CC-2: who the caller is

- *Today:* `Principal` in `security/auth.py` holds the tenant, scope and allowed agents. `verify_jwt`
  checks the whole token and then drops the subject. The remote MCP server verifies the user, then calls the
  core with a delegate key and passes on tenant, scope and agents only.
- *Change:*
  - Optional `issuer` and `subject` fields on `Principal`: the token's `iss` and `sub`, or a SHA-256
    fingerprint for an API key. They are empty in open mode.
  - Optional `X-On-Behalf-Of-Issuer` and `X-On-Behalf-Of-Subject` headers, sent by the remote MCP server.
    They are accepted only with a delegate key, like the existing three headers, and refused from anyone else.
  - A delegated call without them is marked as the delegate, never as a person.
- *Rules:* neither field allows or refuses anything in the core, is returned by the API, or is logged. The
  fingerprint is safe only for long random keys, which the docs must state.
- *Not covered:* an audit log. That would be its own proposal, and this makes it possible.
- *Risk:* whoever holds the delegate key can name any user. It can already name any agent it is allowed, so
  this widens what a stolen delegate key can fake. The subject is personal data, so any later use needs a
  retention rule.
- *Done when:* each kind of credential gives the expected result; two remote users are told apart; the
  headers are refused without a delegate key; every existing sign-in test passes unchanged; no subject or key
  appears in logs or responses.
- *Size:* M. *Decide at:* the start of phase 1, before CG-1b.

### CC-3: read memories by id

- *Today:* `GET /v1/memories` lists live memories, oldest first, up to 500. A client that holds an id cannot
  ask for that memory.
- *Change:* a new `POST /v1/memories/batch` that takes up to 100 ids in the request body. An id is 68
  characters, so 100 of them in a web address would be about 7 KB. That is close to common server limits, and
  the ids would end up in access logs.
- *Rules:* the same limits as the list: same tenant, only agents the caller may read, not forgotten, not
  expired. An id that is missing or not permitted is left out, with no difference between the two.
- *Agent patterns:* a caller may be allowed `research::*`. The list endpoint handles this because the caller
  names agents first and `agent_allowed()` checks them. Here no agents are named, so each memory found must
  be checked with `agent_allowed()`. Comparing for equality would wrongly hide permitted memories. The
  hub's own reading function (A5) must do the same until this exists.
- *Also changes:* `openapi.json`, the TypeScript client's generated types, and `docs/api.md`.
- *Risk:* a mistake in the agent rules would expose a memory, so the permission tests are the main work.
- *Done when:* the list endpoint is unchanged; callers with exact names, with patterns and with no limit each
  get exactly what they may read; another tenant's, another agent's, forgotten and expired memories are
  never returned.
- *If approved:* rule A5 becomes "the hub reads no core collection", and the database can enforce it.
- *Size:* S. *Decide at:* before CG-1m, which now comes in phase 1.

### CC-4: a supported interface for add-ons

- *Today:* the package exports only its version. An add-on has to import internal modules, which can change
  in any release.
- *Change:* a small module, `arango_memory.addon`, that re-exports the connection pool, `require_principal`,
  `Principal`, `agent_allowed` and `redact_regex`, with a short guide.
- *Rules:* no logic moves. A name in this module is removed only after one minor release with a deprecation
  notice.
- *Risk:* it is a promise. Those few parts become harder to change later.
- *Done when:* a test fails if a name or its parameters change; the guide's example runs in CI.
- *Why wait:* the right interface is not known yet. `require_principal` reads one shared settings object,
  allows a fixed list of open paths, and accepts only an `Authorization` header. The hub can work with the
  first two, by using the same settings and protecting only its own routes. Its browser sign-in uses a
  cookie, though, so CG-1b will show which parts must become options.
- *Size:* S. *Decide at:* after CG-1b.
