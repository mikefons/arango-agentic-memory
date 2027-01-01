# Is the map right? (Gate 0)

## The gate as it is now: teams state service links

**Measured 2027-01-01** (`gate.py`, `results/fourth/`). The maintainer changed the gate after the first version,
described further down, was not passed, and accepted this result as passed, knowing the borderline case below.

| System | Packages found, all correct | Stated links on the map | Planted mistakes reported | Suggested links correct | Mapped links it would suggest |
|---|---|---|---|---|---|
| Plane | 67 of 67 | 4 of 4 | 21 of 21 | 5 of 5 | 4 of 4 |
| Polar | 56 of 56 | 3 of 3 | 18 of 18 | 7 of 8 | 3 of 3 |
| Label Studio, its SDK and ML backend | 31 of 31 | 5 of 5 | 31 of 31 | 6 of 6 | 5 of 5 |
| Dify | 71 of 71 | 4 of 4 | 21 of 21 | 4 of 4 | 4 of 4 |
| Flagsmith | 9 of 9 | 6 of 6 | 37 of 37 | **0 of 1** | **0 of 6** |
| **Together** | 234 of 234 | 22 of 22 | 128 of 128 | **22 of 24, 92%** (target 90%) | 16 of 22 |

No warning rested only on a suggestion, and none was made when nothing was stated.

**Read these results with care:**

- **Suggestions pass by one judgement.** Polar's SDK generator does not call the API, but it holds hand-written SDK code
  that does. It is counted as correct, as templates were in `maps/uncounted.tsv`. Without it: 21 of 24, 88%. With so few
  links, the true share could be anywhere from about 75% to 98%.
- The two wrong ones: a call to Discord's `/users/@me`, taken for a back-office route, and Flagsmith's edge proxy,
  linked to the folder that holds the API description instead of the service.
- Flagsmith is the only row whose calls the scanner was not improved on. There it suggested none of the real links.
- `stated/` was written from the maps. So "22 of 22" shows that stated links are handled, **not** that a team would
  state them all. Only the pilot can show that.
- The measures were committed before the first run, except the planted shared names, added when no system had any.

## The first version of the gate

The scanner's links, compared with maps made by hand on public systems. The targets are in
[CODE_GRAPH.md](../../docs/CODE_GRAPH.md).

**Not passed.** Package links meet every target. Nearly all route links that are
made are correct, but too many are missed: on Label Studio, and on **both** systems used as a fair
check. Dify and Flagsmith each scored zero on their first scan.

| System | Packages found (≥ 95%) | Package links correct | Routes found (≥ 80%) | Likely route links correct (≥ 90%) |
|---|---|---|---|---|
| Plane | 67 of 67 | 67 of 67 | 46 of 55, 84% | 39 of 40 |
| Polar | 56 of 56 | 56 of 56 | 45 of 46, 98% | 40 of 40 |
| Label Studio, its SDK and ML backend | 31 of 31 | 31 of 31 | **30 of 45, 67%** | 39 of 40 |
| Dify (fair check, first scan) | 71 of 71 | 71 of 71 | **0 of 42** | 2 of 2 |
| Flagsmith (second fair check, first scan) | 9 of 9 | 9 of 9 | **0 of 46** | none made |

Only one *confirmed* route link was made on any system, on Flagsmith, and it names the **wrong component**: the
98% target for those is not met there, and hardly tested. A route link is confirmed only when settings, an API
description or a hub file say which service is meant.

## Read the first three rows with care

They were scored after fixing what the first scan got wrong, on the same systems. The first scan found 2 of
55, 0 of 46 and 2 of 45 routes, and 3 of 31 of Label Studio's packages (`results/first/`). The fixes are
general, with no rule for one project, but only Dify shows how the scanner does on code it was not
improved on. That row is its first and only fair scan. Flagsmith's row is the same kind of check, made after the
second round below.

Support for clients that take the path first (`client.request("api/x", method="GET")`) was also added before the
first scan, because it was seen in Label Studio's SDK while choosing the systems.

## Second round: three readers added

Flask-RESTX servers, Go servers and typed contracts are now read, and a default host under a component's own home page
(`api.dify.ai` under `dify.ai`) is no longer taken for a stranger's. Scored again on the same systems
(`results/second/`):

| System | Routes found | Likely route links correct |
|---|---|---|
| Plane | 46 of 55, 84% | 39 of 40 (31 of them newly drawn) |
| Polar | 45 of 46, 98% | 40 of 40 |
| Label Studio, its SDK and ML backend | **30 of 45, 67%** | 39 of 40 |
| Dify, **after fixing what it showed** | 42 of 42 | 40 of 40 (all newly drawn) |

Package links did not change. **This does not pass the gate.** Dify is no longer a fair check, because the readers were written
while looking at it. Label Studio is still below the target. What counts next is the first scan of a
system that nobody has scanned, mapped by hand and committed beforehand.

Known gaps in the new readers: calls made *from* Go, Go routes registered from a table or through a project's own
router type, and contracts other than oRPC and ts-rest.

## Third round: Flagsmith, mapped before its first scan

Seven repositories nobody had scanned. Choices made while mapping, before any result was known:

- A client library's call is mapped to Flagsmith's own API, also where the library's default address is a hosted
  service with closed code: the API declares the same paths. The edge proxy answers some of them too. A link only
  to the proxy does not count as found.
- A route counts when the public code registers its path, also when the view behind it is in a private package
  (change requests, roles). A path registered only inside a private package (SAML) is "no such route".
- "run time" marks a shared helper whose address comes from its callers.

**Result: packages 9 of 9, routes 0 of 46** (`results/third/`). The scanner was not changed after that scan.

The server side was read well: the scanner lists all 46 mapped routes, in a Django project it had never seen. The
calling side was not:

| Cause | Calls missed |
|---|---|
| **RTK Query**: `builder.query({ query: () => ({ url: "…" }) })` is not read as a call | 29 |
| The project's **own helper**: `data.get(url)`, `this.getJSON(url)`, `self._get_json_response(url=…)` | 10 |
| The address is built in the constructor and kept on the object | 2 |
| Call read, but the repository's **API description** counts as one more server for the same route, so the link is only a candidate | 3 |
| Call read, but linked to the folder that holds the API description, not to the service (the wrong confirmed link) | 1 |
| Call read, but the caller ships its own copy of the API description, so it seems to call itself | 1 |

**What two fair checks say together.** Package links held up on all five systems. Reading servers needed new work
for Dify and none for Flagsmith. Calls are the weak side: each team wraps them in its own way, so a new system can
score zero until somebody adds a reader for its style. Scores after such a fix say little about the next system.

## What the first round missed

| Cause | Calls missed |
|---|---|
| **Flask-RESTX** routes (`@namespace.route` on a `Resource` class) were not read. Dify's server declares over 1,300 | 38 of Dify's 42 |
| **Typed contracts** were not followed: `consoleQuery.apps.byAppId.get()` names a route without writing it | 23 of the same 38 |
| **Go** servers were not read | 4 of Dify's 42 |
| **Calls by name** through a table of endpoints: `api.callApi("updateProject")` | 14 of Label Studio's 15 |
| A part of the path that is chosen at run time, or set in a subclass | most of Plane's 9 |

The last two rows are still missed. All 19 calls in the Dify sample that write out their path were read correctly
in the first scan. They had no link because the server's side was not read.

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

`gate.py` measures the gate as it is now, and `score.py` the first version. Both take the same arguments.

Clone the repositories of `systems.json` at their commits into one folder, then, from `hub/`:

```bash
python eval/score.py plane CHECKOUTS
```
