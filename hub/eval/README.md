# Is the map right? (Gate 0)

The scanner's links, compared with maps made by hand on public systems. The targets are in
[CODE_GRAPH.md](../../docs/CODE_GRAPH.md).

**Result, 2027-01-01: not passed.** Package links meet every target. Route links are correct when they
are made, but too many are missed: on Label Studio, and on all of Dify, the system kept aside as a fair check.

| System | Packages found (≥ 95%) | Package links correct | Routes found (≥ 80%) | Likely route links correct (≥ 90%) |
|---|---|---|---|---|
| Plane | 67 of 67 | 67 of 67 | 46 of 55, 84% | 39 of 40 |
| Polar | 56 of 56 | 56 of 56 | 45 of 46, 98% | 40 of 40 |
| Label Studio, its SDK and ML backend | 31 of 31 | 31 of 31 | **30 of 45, 67%** | 39 of 40 |
| Dify (fair check) | 71 of 71 | 71 of 71 | **0 of 42** | 2 of 2 |

No system produced a *confirmed* route link, so the 98% target for those was **not tested**. A route link is
confirmed only when settings or a hub file say which service is meant.

## Read the first three rows with care

They were scored after fixing what the first scan got wrong, on the same systems. The first scan found 2 of
55, 0 of 46 and 2 of 45 routes, and 3 of 31 of Label Studio's packages (`results/first/`). The fixes are
general, with no rule for one project, but only Dify shows how the scanner does on code it was not
improved on. Nothing was changed after Dify was scanned.

Support for clients that take the path first (`client.request("api/x", method="GET")`) was also added before the
first scan, because it was seen in Label Studio's SDK while choosing the systems.

## What is missed

| Cause | Calls missed |
|---|---|
| **Flask-RESTX** routes (`@namespace.route` on a `Resource` class) are not read. Dify's server declares over 1,300 | 38 of Dify's 42 |
| **Typed contracts** are not followed: `consoleQuery.apps.byAppId.get()` names a route without writing it | 23 of the same 38 |
| **Go** servers are not read | 4 of Dify's 42 |
| **Calls by name** through a table of endpoints: `api.callApi("updateProject")` | 14 of Label Studio's 15 |
| A part of the path that is chosen at run time, or set in a subclass | most of Plane's 9 |

All 19 calls in the Dify sample that write out their path were read correctly. They have no link because the
server's side was not read.

Both wrong links have one cause: a fixed word was matched with a route that only takes an id there, such as
`/memberships/filter-schema` with `/memberships/<int:user_pk>`.

## How it was done

1. `systems.json` pins each repository to a commit. None of their code is stored here.
2. `sample.py` draws call sites by plain text search with a fixed seed, never with the scanner.
3. Each site, and every package link, was mapped by reading the code (`maps/`), and committed **before** the
   first scan of that system.
4. `score.py` scans, compares, and draws up to 40 route links of each certainty to judge (`verdicts/`).
5. `maps/uncounted.tsv` lists true package links that the maps left out: templates and default settings.

**Limits.** The same agent made the maps, the scanner and the verdicts. Route links are sampled: with 40 judged,
39 correct means roughly 87% to 100%. Text search cannot find a call written in a way nobody thought of.

## Run it

Clone the repositories of `systems.json` at their commits into one folder, then, from `hub/`:

```bash
python eval/score.py plane CHECKOUTS
```
