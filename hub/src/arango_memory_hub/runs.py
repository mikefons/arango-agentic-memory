"""Index runs: one repository's facts come in, and the tenant's whole map is brought up to date
(docs/CODE_GRAPH.md section 11).

Facts wait in `hub_staging` until the run is finished. Publishing first works out the new map
without holding anything, and then writes it in one transaction, but only if nobody else
published in between. Otherwise it starts again. So readers never see half a map, and of two runs
at once, both end up in it.
"""

from __future__ import annotations

import random
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, TypeVar, cast

from arango.database import StandardDatabase, TransactionDatabase
from arango.exceptions import ArangoServerError
from pydantic import Field

from .components import keep_ids
from .derive import DERIVED, Doc, Documents, documents, key, repo_key
from .errors import Conflict, NotFound
from .facts import Component, Fact, FileFacts, RepoPath, RepositoryFacts, RepositoryHead
from .link import link
from .schema import META_COLLECTION

MAX_FILES = 50_000
STAGING_SECONDS = 24 * 3600
MISSING_SECONDS = 30 * 24 * 3600
_BATCH = 1_000
_ATTEMPTS = 30
_DAY = 24 * 3600
_WRITE_CONFLICT = {1200, 1210}  # the second: another transaction inserted the same key
_LOCK_TIMEOUT = {18}
# Changes to these are recorded. The others follow from them, or only hold line numbers.
_RECORDED = ("hub_components", "hub_contracts", "hub_map_links")

T = TypeVar("T")
FactsHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Manifest(Fact):
    """Every file of the run, so the hub also learns which ones are gone."""

    head: RepositoryHead
    files: dict[RepoPath, FactsHash] = Field(max_length=MAX_FILES)


class Published(Fact):
    run: str
    commit: str | None
    components: int
    files_changed: int
    map_changes: int
    problems: int


def _query(
    db: StandardDatabase | TransactionDatabase, text: str, **bind: Any
) -> Iterator[Any]:
    if "at_collection" in bind:
        bind["@collection"] = bind.pop("at_collection")
    cursor = db.aql.execute(text, bind_vars=bind)
    return iter(cast("Iterable[Any]", cursor))


# --- repositories -----------------------------------------------------------------------------


def register(db: StandardDatabase, tenant: str, address: str) -> Doc:
    """Safe to repeat."""
    db.collection("hub_repos").insert(
        {
            "_key": repo_key(tenant, address), "tenant_id": tenant, "address": address,
            "access": "tenant", "registered_at": time.time(),
        },
        overwrite_mode="ignore", silent=True,
    )  # fmt: skip
    return repository(db, tenant, repo_key(tenant, address))


_REPO_FIELDS = """{id: r._key, address: r.address, commit: r.commit, indexed_at: r.indexed_at,
    problems: r.problems || [], components: LENGTH(
        FOR c IN hub_components FILTER c.tenant_id == r.tenant_id AND c.repo == r._key
            AND c.missing_since == null RETURN 1)}"""


def repositories(db: StandardDatabase, tenant: str) -> list[Doc]:
    return list(_query(
        db, f"""FOR r IN hub_repos FILTER r.tenant_id == @tenant SORT r.address
            RETURN {_REPO_FIELDS}""",
        tenant=tenant,
    ))  # fmt: skip


def repository(db: StandardDatabase, tenant: str, repo: str) -> Doc:
    text = f"""FOR r IN hub_repos FILTER r._key == @repo AND r.tenant_id == @tenant
        RETURN {_REPO_FIELDS}"""
    for found in _query(db, text, repo=repo, tenant=tenant):
        return cast(Doc, found)
    raise NotFound("no such repository")


# --- a run ------------------------------------------------------------------------------------


def start(db: StandardDatabase, tenant: str, repo: str, history_days: int) -> str:
    """The run that a repository names as its current one counts. Every other open one is
    replaced. Nothing else may say so, or two that start at once could replace each other."""
    repository(db, tenant, repo)
    run, now = uuid.uuid4().hex, time.time()
    db.collection("hub_runs").insert({
        "_key": run, "tenant_id": tenant, "repo": repo, "state": "open",
        "started_at": now, "expires_at": now + history_days * _DAY,
    })  # fmt: skip

    def claim() -> None:
        list(_query(
            db, "UPDATE @repo WITH {current_run: @run} IN hub_repos", repo=repo, run=run
        ))  # fmt: skip

    _again(claim)
    return run


def get_run(db: StandardDatabase, tenant: str, run: str) -> Doc:
    text = """FOR r IN hub_runs FILTER r._key == @run AND r.tenant_id == @tenant
        LET repo = DOCUMENT("hub_repos", r.repo)
        RETURN {id: r._key, repo: r.repo, commit: r.commit, result: r.result, state:
            r.state == "open" AND repo.current_run != r._key ? "replaced" : r.state}"""
    for found in _query(db, text, run=run, tenant=tenant):
        return cast(Doc, found)
    raise NotFound("no such run")


def _open(db: StandardDatabase, tenant: str, run: str) -> Doc:
    found = get_run(db, tenant, run)
    if found["state"] != "open":
        raise Conflict(f"this run is {found['state']}")
    return found


def declare(db: StandardDatabase, tenant: str, run: str, manifest: Manifest) -> list[str]:
    """Takes the file list. Returns the paths whose facts the hub does not have."""
    repo = _open(db, tenant, run)["repo"]
    listed = {"_key": key("manifest", run), "manifest": manifest.model_dump_json()}
    _stage(db, tenant, repo, [listed])
    return _missing(db, tenant, repo, manifest)


def _missing(db: StandardDatabase, tenant: str, repo: str, manifest: Manifest) -> list[str]:
    have = set(_query(
        db, """FOR c IN UNION(
            (FOR f IN hub_files FILTER f.tenant_id == @tenant AND f.repo == @repo
                RETURN [f.path, f.hash]),
            (FOR s IN hub_staging FILTER s.tenant_id == @tenant AND s.repo == @repo
                AND s.hash != null AND s.expires_at > @now RETURN [s.path, s.hash]))
            RETURN CONCAT(c[1], c[0])""",
        tenant=tenant, repo=repo, now=time.time() + 600,
    ))  # fmt: skip
    return [path for path, digest in manifest.files.items() if digest + path not in have]


def receive(db: StandardDatabase, tenant: str, run: str, files: Sequence[FileFacts]) -> None:
    """Sending a batch again replaces it."""
    repo = _open(db, tenant, run)["repo"]
    docs = []
    for file in files:
        facts, digest = file.packed()
        docs.append({
            "_key": key(tenant, repo, file.path, digest), "path": file.path, "hash": digest,
            "facts": facts, "matters": file.matters(),
        })  # fmt: skip
    _stage(db, tenant, repo, docs)


def _stage(db: StandardDatabase, tenant: str, repo: str, docs: Sequence[Doc]) -> None:
    extra = {"tenant_id": tenant, "repo": repo, "expires_at": time.time() + STAGING_SECONDS}
    _again(lambda: _put(db, "hub_staging", [{**doc, **extra} for doc in docs]))


def finish(db: StandardDatabase, tenant: str, run: str, history_days: int) -> Published:
    """Publishes the run. Finishing it again returns the same result."""

    def attempt() -> Published:
        found = get_run(db, tenant, run)
        if found["state"] == "published":
            return Published.model_validate(found["result"])
        if found["state"] != "open":
            raise Conflict(f"this run is {found['state']}")
        return _Publication(db, tenant, found, history_days).publish()

    return _again(attempt)


def remove(db: StandardDatabase, tenant: str, repo: str) -> None:
    """Deletes everything that was read from a repository, and links the others without it."""
    repository(db, tenant, repo)
    _again(lambda: _Publication(db, tenant, {"repo": repo, "id": None}, history_days=1).remove())


# --- publishing ---------------------------------------------------------------------------------


class _Moved(Exception):
    """Somebody else published in between."""


def _again(work: Callable[[], T]) -> T:
    """Repeats `work` while others get in its way."""
    for attempt in range(_ATTEMPTS):
        try:
            return work()
        except _Moved:
            pass
        except ArangoServerError as exc:
            if exc.error_code not in _WRITE_CONFLICT | _LOCK_TIMEOUT:
                raise
        time.sleep(random.uniform(0, min(0.05 * 2**attempt, 2)))  # noqa: S311
    raise Conflict("the map is changing too often; try again")


@contextmanager
def _transaction(db: StandardDatabase, *collections: str) -> Iterator[TransactionDatabase]:
    transaction = db.begin_transaction(write=list(collections))
    try:
        yield transaction
    except BaseException:
        transaction.abort_transaction()
        raise
    transaction.commit_transaction()


def _put(
    db: StandardDatabase | TransactionDatabase, collection: str, docs: Sequence[Doc]
) -> None:
    for first in range(0, len(docs), _BATCH):
        list(_query(
            db, """FOR d IN @docs INSERT d INTO @@collection OPTIONS {overwriteMode: "replace"}""",
            docs=docs[first : first + _BATCH], at_collection=collection,
        ))  # fmt: skip


def _drop(db: TransactionDatabase, collection: str, keys: Sequence[str]) -> None:
    for first in range(0, len(keys), _BATCH):
        list(_query(
            db, "FOR k IN @keys REMOVE k IN @@collection OPTIONS {ignoreErrors: true}",
            keys=keys[first : first + _BATCH], at_collection=collection,
        ))  # fmt: skip


@dataclass
class _Changed:
    put: dict[str, list[Doc]] = field(default_factory=lambda: defaultdict(list))
    drop: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    records: list[Doc] = field(default_factory=list)


class _Publication:
    def __init__(self, db: StandardDatabase, tenant: str, run: Doc, history_days: int) -> None:
        self._db, self._tenant, self._run = db, tenant, run
        self._repo: str = run["repo"]
        self._history_days = history_days
        self._now = time.time()
        self._removing = False
        self._revision_key = key(tenant, "revision")

    def publish(self) -> Published:
        revision = self._revision()
        staged = self._db.collection("hub_staging").get(key("manifest", self._run["id"]))
        if staged is None:
            raise Conflict("this run has no file list; send it first")
        manifest = Manifest.model_validate_json(cast(Doc, staged)["manifest"])
        if missing := _missing(self._db, self._tenant, self._repo, manifest):
            raise Conflict(f"facts are missing for {len(missing)} files; send the file list again")

        self._run["commit"] = commit = manifest.head.commit
        files, arrived, gone = self._files(manifest)
        components = self._same_ids(manifest.head.components)
        head = manifest.head.model_copy(update={"components": components})
        everything = self._others()
        before = next(r for r in everything if r["_key"] == self._repo)
        mine = {**before, "head": head.model_dump_json(exclude_defaults=True)}
        changed, problems = self._compare(
            [mine if r["_key"] == self._repo else r for r in everything],
            files, first="head" not in before,
        )  # fmt: skip
        changed.put["hub_files"] += arrived
        changed.drop["hub_files"] += gone
        result = Published(
            run=self._run["id"], commit=commit, components=len(components),
            files_changed=len(arrived) + len(gone), map_changes=len(changed.records),
            problems=len(problems.get(self._repo, [])),
        )  # fmt: skip
        update = {"head": mine["head"], "commit": commit, "indexed_at": self._now}
        with self._writing(revision) as db:
            # Nothing matches if a later run has started, or the repository is gone.
            mark = """FOR r IN hub_repos FILTER r._key == @repo AND r.current_run == @run
                UPDATE r WITH @update IN hub_repos RETURN 1"""
            bind = {"repo": self._repo, "run": self._run["id"], "update": update}
            if not list(_query(db, mark, **bind)):
                raise _Moved
            self._write(db, changed, problems)
            db.collection("hub_runs").update({
                "_key": self._run["id"], "state": "published", "finished_at": self._now,
                "commit": commit,
                "result": result.model_dump(),
            })  # fmt: skip
            list(_query(
                db, """FOR s IN hub_staging FILTER s.tenant_id == @tenant AND s.repo == @repo
                    REMOVE s IN hub_staging OPTIONS {ignoreErrors: true}""",
                tenant=self._tenant, repo=self._repo,
            ))  # fmt: skip
        return result

    def remove(self) -> None:
        revision = self._revision()
        left = [r for r in self._others() if r["_key"] != self._repo]
        self._removing = True
        changed, problems = self._compare(left, [], first=False)
        changed.records = []  # they would name the repository that was just removed
        with self._writing(revision) as db:
            self._write(db, changed, problems)
            for collection in ("hub_files", "hub_runs", "hub_staging"):
                list(_query(
                    db, """FOR d IN @@collection FILTER d.tenant_id == @tenant AND d.repo == @repo
                        REMOVE d IN @@collection""",
                    tenant=self._tenant, repo=self._repo, at_collection=collection,
                ))  # fmt: skip
            list(_query(
                db, """FOR c IN hub_changes FILTER c.tenant_id == @tenant AND @repo IN c.repos
                    REMOVE c IN hub_changes""",
                tenant=self._tenant, repo=self._repo,
            ))  # fmt: skip
            _drop(db, "hub_repos", [self._repo])

    # --- reading ----------------------------------------------------------------------------------

    def _revision(self) -> int:
        meta = self._db.collection(META_COLLECTION)
        found = cast("Doc | None", meta.get(self._revision_key))
        if found is None:
            meta.insert(
                {"_key": self._revision_key, "revision": 0}, overwrite_mode="ignore", silent=True
            )
            return 0
        return int(found["revision"])

    def _files(self, manifest: Manifest) -> tuple[list[FileFacts], list[Doc], list[str]]:
        """The repository's files now, the documents to write, and the keys to drop."""
        old = {
            d["path"]: d for d in _query(
                self._db, """FOR f IN hub_files FILTER f.tenant_id == @tenant AND f.repo == @repo
                    RETURN {_key: f._key, path: f.path, hash: f.hash,
                            facts: f.matters ? f.facts : null}""",
                tenant=self._tenant, repo=self._repo,
            )
        }  # fmt: skip
        wanted = [
            key(self._tenant, self._repo, path, digest)
            for path, digest in manifest.files.items()
            if path not in old or old[path]["hash"] != digest
        ]
        arrived = []
        for first in range(0, len(wanted), _BATCH):
            arrived += [
                {**doc, "_key": key(self._tenant, "file", self._repo, doc["path"])}
                for doc in _query(
                    self._db, """FOR k IN @keys LET s = DOCUMENT("hub_staging", k)
                        FILTER s != null RETURN KEEP(s, "tenant_id", "repo", "path", "hash",
                            "facts", "matters")""",
                    keys=wanted[first : first + _BATCH],
                )
            ]  # fmt: skip
        if len(arrived) != len(wanted):
            raise _Moved  # staged facts expired, or another run published them
        fresh = {doc["path"]: doc for doc in arrived}
        texts = [
            fresh[path]["facts"] if path in fresh else old[path]["facts"] for path in manifest.files
        ]
        gone = [doc["_key"] for path, doc in old.items() if path not in manifest.files]
        return [FileFacts.model_validate_json(t) for t in texts if t], arrived, gone

    def _same_ids(self, found: list[Component]) -> list[Component]:
        """A component that moved keeps its id, also if it was missing for a while."""
        known = [
            Component.model_validate_json(facts) for facts in _query(
                self._db, """FOR c IN hub_components
                    FILTER c.tenant_id == @tenant AND c.repo == @repo SORT c._key RETURN c.facts""",
                tenant=self._tenant, repo=self._repo,
            )
        ]  # fmt: skip
        return keep_ids(known, found)[0]

    def _others(self) -> list[Doc]:
        return list(_query(
            self._db, """FOR r IN hub_repos FILTER r.tenant_id == @tenant SORT r._key
                RETURN KEEP(r, "_key", "address", "head", "problems")""",
            tenant=self._tenant,
        ))  # fmt: skip

    def _compare(
        self, repos: Sequence[Doc], files: list[FileFacts], *, first: bool
    ) -> tuple[_Changed, dict[str, list[Doc]]]:
        """Links everything again, and finds what differs from the stored map."""
        by_repo: dict[str, list[FileFacts]] = defaultdict(list)
        by_repo[self._repo] = files
        for repo, facts in _query(
            self._db, """FOR f IN hub_files
                FILTER f.tenant_id == @tenant AND f.repo != @repo AND f.matters
                SORT f.repo, f.path RETURN [f.repo, f.facts]""",
            tenant=self._tenant, repo=self._repo,
        ):  # fmt: skip
            by_repo[repo].append(FileFacts.model_validate_json(facts))
        indexed = [r for r in repos if r.get("head")]
        facts = [
            RepositoryFacts.model_construct(
                **dict(RepositoryHead.model_validate_json(r["head"])),
                repository=r["address"], files=by_repo[r["_key"]],
            )
            for r in indexed
        ]  # fmt: skip
        found = link(facts)
        changed = self._difference(documents(self._tenant, facts, found), first=first)

        problems: dict[str, list[Doc]] = {r["_key"]: [] for r in indexed}
        for problem in found.problems:
            problems[repo_key(self._tenant, problem.repository)].append(
                problem.model_dump(exclude={"repository"}, mode="json")
            )
        stored = {r["_key"]: r.get("problems") for r in repos}
        return changed, {
            repo: now for repo, now in problems.items()
            if repo == self._repo or stored[repo] != now
        }  # fmt: skip

    def _difference(self, now: Documents, *, first: bool) -> _Changed:
        changed = _Changed()
        if first:
            changed.records.append(self._record("repository", self._repo, None, {}, [self._repo]))
        for collection in DERIVED:
            recorded = collection in _RECORDED and not (first and collection != "hub_map_links")
            before = {
                d["_key"]: d for d in _query(
                    self._db, """FOR d IN @@collection FILTER d.tenant_id == @tenant
                        RETURN KEEP(d, "_key", "digest", "summary", "missing_since", "repo",
                            "to_repo")""",
                    tenant=self._tenant, at_collection=collection,
                )
            }  # fmt: skip
            for identity, doc in now[collection].items():
                old = before.pop(identity, None)
                back = bool(old and old.get("missing_since"))
                if old and not back and old["digest"] == doc["digest"]:
                    continue
                changed.put[collection].append(doc)
                was = old["summary"] if old and not back and recorded else None
                if recorded and was != doc["summary"]:
                    changed.records.append(
                        self._record(collection, identity, was, doc["summary"], _repos(doc))
                    )
            for identity, old in before.items():
                since = old.get("missing_since")
                if self._removing and old.get("repo") == self._repo:
                    changed.drop[collection].append(identity)
                elif collection == "hub_components" and not since:
                    # Kept for a while, because the component may come back in another folder.
                    changed.put[collection].append({"_key": identity, "missing_since": self._now})
                elif not since or self._now - since > MISSING_SECONDS:
                    changed.drop[collection].append(identity)
                if recorded and not since:
                    changed.records.append(
                        self._record(collection, identity, old["summary"], None, _repos(old))
                    )
        return changed

    def _record(
        self, what: str, identity: str, before: Doc | None, after: Doc | None, repos: list[str]
    ) -> Doc:
        kind: Literal["added", "changed", "removed"] = (
            "added" if before is None else "removed" if after is None else "changed"
        )
        return {
            "tenant_id": self._tenant, "item": f"{what}/{identity}", "what": what, "kind": kind,
            "before": before, "after": after, "repos": repos, "run": self._run["id"],
            "commit": self._run.get("commit"), "at": self._now,
            "expires_at": self._now + self._history_days * _DAY,
        }  # fmt: skip

    # --- writing ----------------------------------------------------------------------------------

    @contextmanager
    def _writing(self, revision: int) -> Iterator[TransactionDatabase]:
        with _transaction(
            self._db, META_COLLECTION, "hub_repos", "hub_files", "hub_runs", "hub_staging",
            "hub_changes", *DERIVED,
        ) as db:  # fmt: skip
            # Two writers touch this one document, so the database lets only one of them through.
            bump = """FOR m IN hub_meta FILTER m._key == @key AND m.revision == @revision
                UPDATE m WITH {revision: @revision + 1} IN hub_meta RETURN 1"""
            if not list(_query(db, bump, key=self._revision_key, revision=revision)):
                raise _Moved
            yield db

    def _write(
        self, db: TransactionDatabase, changed: _Changed, problems: dict[str, list[Doc]]
    ) -> None:
        for collection, keys in changed.drop.items():
            _drop(db, collection, keys)
        for collection, docs in changed.put.items():
            whole = [d for d in docs if "missing_since" not in d]
            _put(db, collection, whole)
            if len(whole) < len(docs):
                list(_query(
                    db, "FOR d IN @docs UPDATE d IN @@collection",
                    docs=[d for d in docs if "missing_since" in d], at_collection=collection,
                ))  # fmt: skip
        _put(db, "hub_changes", changed.records)
        list(_query(
            db, """FOR p IN @problems UPDATE p IN hub_repos OPTIONS {mergeObjects: false}""",
            problems=[{"_key": repo, "problems": now} for repo, now in problems.items()],
        ))  # fmt: skip


def _repos(doc: Doc) -> list[str]:
    return sorted({doc[name] for name in ("repo", "to_repo") if doc.get(name)})
