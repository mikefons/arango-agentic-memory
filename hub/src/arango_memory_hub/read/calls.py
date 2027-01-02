"""Finds HTTP calls, including the ones that go through the project's own helper functions."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, replace

from ..facts import RouteCall
from .evaluate import (
    ClassValue,
    Context,
    Contract,
    External,
    FunctionValue,
    Hole,
    Instance,
    Made,
    Parameter,
    Project,
    Record,
    Text,
    Texts,
    Value,
    argument,
    function_key,
    passed_on,
)
from .paths import METHODS, PARAMETER, normal
from .syntax import Attr, Call, Expr, Lit, Name, Obj

HELPER_STEPS = 4

_VERBS = {method.lower(): method for method in METHODS} | {method: method for method in METHODS}
_BY_ARGUMENT = ("request", "stream", "build_request")  # the method is an argument
_MODULES = {"httpx", "requests", "axios", "ky", "got", "superagent", "aiohttp"}
_FETCH = {
    "fetch", "window.fetch", "globalThis.fetch", "global.fetch", "self.fetch", "node-fetch",
    "cross-fetch", "cross-fetch.fetch", "isomorphic-fetch", "undici.fetch", "undici.request",
    "ofetch.ofetch", "ofetch.$fetch", "$fetch", "axios", "ky", "got",
    "urllib.request.urlopen", "urllib.request.Request", "Request",
}  # fmt: skip
_CLIENTS = {
    "httpx.Client", "httpx.AsyncClient", "requests.Session", "requests.session",
    "requests.sessions.Session", "aiohttp.ClientSession", "axios.create", "ky.create",
    "ky.extend", "got.extend", "openapi-fetch", "openapi-fetch.createClient", "axios.Axios",
}  # fmt: skip
_CLIENT_TYPES = {
    "Client", "AsyncClient", "Session", "ClientSession", "AxiosInstance", "AxiosStatic",
    "HttpClient", "HttpService", "KyInstance", "Got",
}  # fmt: skip
_BASE_NAMES = ("base_url", "baseURL", "baseUrl", "prefixUrl")
# A receiver that is not resolved counts as a client only by such a name, with a path in hand.
_CLIENT_NAME = re.compile(r"(^|_)(client|http|api|session|axios|requests?|fetcher|rest)$", re.I)
_CAMEL_CLIENT = re.compile(r"(Client|Http|Api|API|Session|Axios|Fetcher)$")
_PATH_NAME = re.compile(r"(path|url|uri|endpoint|route|href|resource|suffix)$", re.I)
_BASE_NAME = re.compile(r"(url|uri|base|host|api|endpoint|origin|server|address|addr|root)", re.I)
_ADDRESS = re.compile(r"^(?:https?|wss?)://", re.I)

# What is done with a route of a contract when it is called. `queryKey` only names a cache entry.
_CONTRACT_USES = {
    "", "call", "query", "mutate", "mutation", "queryOptions", "mutationOptions",
    "infiniteOptions", "streamedOptions", "liveOptions", "useQuery", "useMutation",
    "useInfiniteQuery", "useSuspenseQuery", "useSuspenseInfiniteQuery", "fetchQuery",
    "prefetchQuery", "ensureQueryData",
}  # fmt: skip

MethodValue = str | Hole | None


@dataclass(frozen=True, slots=True)
class _Request:
    method: MethodValue
    url: Text
    via: str
    context: Context
    line: int


@dataclass(frozen=True, slots=True)
class _Found:
    base: list[str]
    path: str


@dataclass(frozen=True, slots=True)
class _Helper:
    """The path comes from a parameter of `function`, so the callers decide it."""

    function: str


_NOT_KNOWN = "the address is put together when the program runs"


class CallFinder:
    def __init__(self, project: Project) -> None:
        self._project = project
        self.found: dict[str, list[RouteCall]] = defaultdict(list)
        # Function → the places that call it.
        self._callers: dict[str, list[tuple[Context, Call, FunctionValue]]] = defaultdict(list)

    def run(self) -> dict[str, list[RouteCall]]:
        waiting: list[_Request] = []
        for module in self._project.modules.values():
            for scope, call in module.calls:
                context = Context(module, scope)
                target = self._project.value(call.func, context)
                if isinstance(target, FunctionValue):
                    self._callers[function_key(target)].append((context, call, target))
                waiting.extend(self._request(call, target, context))
        for step in range(HELPER_STEPS + 1):
            following: list[_Request] = []
            seen: set[tuple[object, ...]] = set()
            for request in waiting:
                answer = self._by_literal(request) or _take_apart(request)
                if not isinstance(answer, _Helper):
                    self._report(request, answer)
                    continue
                callers = self._callers.get(answer.function, [])
                if not callers or step == HELPER_STEPS:
                    self._report(request, None)
                    continue
                for context, call, target in callers:
                    for bound in self._bind(request, context, call, target):
                        key = (id(bound.context.module), bound.line, bound.method, bound.url)
                        if key not in seen:
                            seen.add(key)
                            following.append(bound)
            waiting = following
        return self.found

    def _by_literal(self, request: _Request) -> _Helper | None:
        """`write("store")` and `write("step")` around `post(`/v1/${operation}`)`: the callers
        say which routes these are."""
        for part in request.url:
            if not isinstance(part, Hole) or part.kind != "param" or part.field:
                continue
            callers = self._callers.get(part.function, [])
            given = [self._given(part, c, call, target) for c, call, target in callers]
            if given and all(isinstance(expr, Lit) for expr, _, _ in given):
                return _Helper(part.function)
        return None

    def _report(self, request: _Request, answer: _Found | None) -> None:
        method = request.method if isinstance(request.method, str) else None
        call = RouteCall(
            method=method if method in METHODS else None,  # type: ignore[arg-type]
            path=answer.path if answer else None,
            base=answer.base if answer else [],
            via=request.via[:200],
            line=request.line,
            missing=None if answer else _NOT_KNOWN,
        )
        calls = self.found[request.context.module.path]
        if call not in calls:
            calls.append(call)

    # --- direct calls -------------------------------------------------------------------------

    def _request(self, call: Call, target: Value | None, context: Context) -> Iterator[_Request]:
        if isinstance(target, Contract):
            yield from self._by_contract(call, target, context)
            return
        described = self._client_call(call, target, context)
        if described is None:
            return
        method, url, base, via = described
        # A browser sends a bare path to its own server. Any other client has a base address,
        # so its name is kept as the hint.
        named = _receiver(call) if via.startswith("client.") else ""
        for option in self._texts(url, context) or ((),):
            for start in self._base(base, context):
                if named and not start and option and (
                    str(option[0]).startswith("/") or _path_first(call)
                ):
                    start = (Hole("name", named),)
                yield _Request(method, _joined(start, option), via, context, call.line)

    def _by_contract(self, call: Call, client: Contract, context: Context) -> Iterator[_Request]:
        """`api.users.byId.get(…)`, where the contract says method and path."""
        route = self._project.contract_route(client)
        if route is None or client.use.removeprefix("experimental_") not in _CONTRACT_USES:
            return
        if client.link and client.link.by.rsplit(".", 1)[-1] == "RPCLink":
            return  # it posts to addresses of its own, not to the routes in the contract
        method, path = route[0], PARAMETER.sub("{}", route[1])
        start = self._server(client.link)
        yield _Request(method, _joined(start, (path,)), "contract", context, call.line)

    def _server(self, link: Made | None) -> Text:
        """The address in `new OpenAPILink(contract, { url })` or `initClient(c, { baseUrl })`."""
        options = next((a for a in link.call.args if isinstance(a, Obj)), None) if link else None
        given = [v for k, v in options.fields if k in ("url", "baseUrl")] if options else []
        if not link or not given:
            return (Hole("name", "base"),)
        address, context = given[0], link.context
        value = self._project.value(address, context)
        if isinstance(value, FunctionValue) and value.function.returns:
            address = value.function.returns[0]
            context = Context(value.context.module, value.function.name)
        func = address.func if isinstance(address, Call) else None
        if isinstance(address, Call) and isinstance(func, Name) and func.id == "URL":
            address = address.args[0] if address.args else None
        found = self._texts(address, context)
        return found[0] if found else (Hole("name", "base"),)

    def _texts(self, url: Expr | None, context: Context) -> list[Text]:
        found = self._project.texts(url, context) or ()
        mine = {
            f"{context.module.path}#{scope}" for scope in context.module.scopes(context.scope)
        }
        # A parameter of some other function, such as a constructor, is only a name here.
        return [
            tuple(
                Hole("name", part.field or part.name)
                if isinstance(part, Hole) and part.kind == "param" and part.function not in mine
                else part
                for part in option
            )
            for option in found
        ]

    def _base(self, made: Made | None, context: Context) -> list[Text]:
        if made is None:
            return [()]
        expr: Expr | None = next(
            (made.call.named[n] for n in _BASE_NAMES if n in made.call.named), None
        )
        if expr is None and made.by.startswith("aiohttp") and made.call.args:
            expr = made.call.args[0]
        if expr is not None:
            return self._texts(expr, made.context)[:2] or [()]
        for arg in made.call.args:
            options = self._project.value(arg, made.context)
            if isinstance(options, Record):
                for name in _BASE_NAMES:
                    value = self._project.field(options, name)
                    given = next((v for k, v in options.obj.fields if k == name), None)
                    if texts := self._project.as_texts(value, given):
                        return list(texts[:2])
        return [()]

    def _client_call(
        self, call: Call, target: Value | None, context: Context
    ) -> tuple[MethodValue, Expr | None, Made | None, str] | None:
        """Method, address, the client made for it, and what it is called. None for other calls."""
        args, named = call.args, call.named
        first = args[0] if args else named.get("url")
        if isinstance(target, External):
            if target.name in _FETCH and (args or named):
                record = self._project.value(first, context)
                if isinstance(record, Record):  # axios({ url, method })
                    return self._described(record, None, target.name, None)
                options = args[1] if len(args) > 1 else None
                return self._option_method(options, context, named), first, None, target.name
            module, _, verb = target.name.rpartition(".")
            if module in _MODULES:
                return self._by_verb(verb, call, None, context, target.name)
            if target.name in _CLIENTS:
                return None
        if isinstance(call.func, Attr):
            receiver = self._project.value(call.func.of, context)
            verb = call.func.name
            if isinstance(receiver, Made) and receiver.by in _CLIENTS:
                return self._by_verb(verb, call, receiver, context, f"{receiver.by}.{verb}")
            if self._is_client_type(receiver):
                return self._by_verb(verb, call, None, context, f"client.{verb}")
            if (
                verb in METHODS and context.module.language == "typescript"
                and self._is_path(first, context)
            ):  # `api.GET("/users")`, as openapi-fetch writes it, whatever the client is called
                return self._by_verb(verb, call, None, context, f"client.{verb}")
            if self._seems_client(call.func.of, receiver) and (
                self._is_path(first, context)
                or (_path_first(call) and self._is_relative(first, context))
            ):
                return self._by_verb(verb, call, None, context, f"client.{verb}")
        if self._seems_fetch(call.func, target) and self._is_path(first, context):
            options = args[1] if len(args) > 1 else None
            return self._option_method(options, context, named), first, None, "fetch"
        if isinstance(target, Made) and target.by in _CLIENTS:  # const api = axios.create()
            options = args[1] if len(args) > 1 else None
            return self._option_method(options, context, named), first, target, target.by
        # `request({ method: "GET", url: "/users" })`, as generated clients write it.
        for arg in args:
            if isinstance(arg, Obj) and any(key == "url" for key, _ in arg.fields):
                verb = call.func.name if isinstance(call.func, Attr) else ""
                record = Record(arg, context)
                if verb not in _VERBS and not any(key == "method" for key, _ in arg.fields):
                    continue
                if self._is_path(next(v for k, v in arg.fields if k == "url"), context):
                    return self._described(record, None, "request object", _VERBS.get(verb))
        return None

    def _by_verb(
        self, verb: str, call: Call, made: Made | None, context: Context, via: str
    ) -> tuple[MethodValue, Expr | None, Made | None, str] | None:
        args, named = call.args, call.named
        if verb in _VERBS:
            first = passed_on(call, "url", 0)
            record = self._project.value(first, context) if isinstance(first, Obj) else None
            if isinstance(record, Record):
                return self._described(record, made, via, _VERBS[verb])
            return _VERBS[verb], first, made, via
        if verb in _BY_ARGUMENT:
            if len(args) == 1 and isinstance(
                record := self._project.value(args[0], context), Record
            ):
                return self._described(record, made, via, None)
            if _path_first(call):
                return self._method(named["method"], context), args[0], made, via
            method = args[0] if args else named.get("method")
            url = passed_on(call, "url", 1)
            return self._method(method, context), url, made, via
        return None

    def _described(
        self, record: Record, made: Made | None, via: str, method: str | None
    ) -> tuple[MethodValue, Expr | None, Made | None, str] | None:
        url = next((v for k, v in reversed(record.obj.fields) if k == "url"), None)
        if url is None:
            return None
        given = next((v for k, v in reversed(record.obj.fields) if k == "method"), None)
        known: MethodValue = method
        if given is not None:
            known = self._method(given, record.context)
        return known or "GET", url, made, via

    def _method(self, expr: Expr | None, context: Context) -> MethodValue:
        options = self._texts(expr, context) if expr is not None else []
        if len(options) == 1 and len(options[0]) == 1:
            part = options[0][0]
            if isinstance(part, str):
                return part.upper()
            return part if part.kind == "param" else None
        return None

    def _option_method(
        self, options: Expr | None, context: Context, named: dict[str, Expr | None]
    ) -> MethodValue:
        """The method in `fetch(url, { method })`. GET when there is none."""
        if "method" in named:
            return self._method(named["method"], context)
        if options is None:
            return "GET"
        value = self._project.value(options, context)
        if isinstance(value, Record):
            return self._record_method(value)
        if isinstance(value, Parameter) and not value.field:
            return Hole("param", value.name, function=_of(value), field="method")
        return None

    def _record_method(self, record: Record) -> MethodValue:
        found = self._project.field(record, "method")
        if found is None:
            unknown = [
                s for s in record.obj.spread
                if not isinstance(self._project.value(s, record.context), (Record, Parameter))
            ]  # fmt: skip
            has_key = any(key == "method" for key, _ in record.obj.fields)
            return None if unknown or has_key else "GET"
        if isinstance(found, Parameter):
            return Hole("param", found.name, function=_of(found), field=found.field)
        if isinstance(found, Texts) and len(found.options) == 1 and len(found.options[0]) == 1:
            part = found.options[0][0]
            return part.upper() if isinstance(part, str) else None
        return None

    def _is_client_type(self, value: Value | None) -> bool:
        if isinstance(value, Parameter) and not value.field:
            types = next((p.type_names for p in value.function.params if p.name == value.name), ())
            return any(t.rsplit(".", 1)[-1] in _CLIENT_TYPES for t in types)
        if isinstance(value, External):  # a declared field: `private http: HttpClient`
            return "." in value.name and value.name.rsplit(".", 1)[-1] in _CLIENT_TYPES
        if isinstance(value, (Instance, ClassValue)):
            return self._project.library_base(value) in _CLIENTS
        return False

    def _seems_client(self, receiver: Expr | None, value: Value | None) -> bool:
        if isinstance(value, (Instance, FunctionValue, ClassValue)) or (
            isinstance(value, Made) and not isinstance(receiver, (Name, Attr))
        ):
            return False
        if isinstance(value, Made) and _SERVER.search(value.by):
            return False
        name = receiver.id if isinstance(receiver, Name) else ""
        if isinstance(receiver, Attr):
            name = receiver.name.lstrip("#")
        return bool(_CLIENT_NAME.search(name) or _CAMEL_CLIENT.search(name))

    def _seems_fetch(self, func: Expr | None, value: Value | None) -> bool:
        """`fetch` given as an option or a parameter."""
        name = func.id if isinstance(func, Name) else func.name if isinstance(func, Attr) else ""
        return bool(re.search(r"(^#?|_)fetch(er|Impl|Fn)?$|Fetch$", name)) and (
            value is None or isinstance(value, (Parameter, External))
        )

    def _is_path(self, expr: Expr | None, context: Context) -> bool:
        if isinstance(expr, Lit):
            return expr.text.startswith("/") or bool(_ADDRESS.match(expr.text))
        for option in self._texts(expr, context):
            text = "".join(p if isinstance(p, str) else "\0" for p in option)
            if re.match(r"^\0?/\w|^https?://", text):
                return True
        return False

    def _is_relative(self, expr: Expr | None, context: Context) -> bool:
        return any(
            option and isinstance(option[0], str) and re.match(r"^[\w.-]+/", option[0])
            for option in self._texts(expr, context)
        )

    # --- helpers ------------------------------------------------------------------------------

    def _bind(
        self, request: _Request, context: Context, call: Call, target: FunctionValue
    ) -> Iterator[_Request]:
        """The helper's request, with this caller's arguments in place of its parameters."""
        key = function_key(target)
        options: list[Text] = [()]
        for part in request.url:
            if isinstance(part, Hole) and part.kind == "param" and part.function == key:
                given = self._argument(part, context, call, target)
            else:
                given = [(part,)]
            options = [(*head, *tail) for head in options for tail in given][:4]
        method = request.method
        if isinstance(method, Hole) and method.function == key:
            method = self._argument_method(method, context, call, target)
        name = target.function.name.rsplit(".", 1)[-1].lstrip("#")
        for option in options:
            yield replace(
                request, method=method, url=option, via=f"helper:{name}", context=context,
                line=call.line,
            )  # fmt: skip

    def _given(
        self, hole: Hole, context: Context, call: Call, target: FunctionValue
    ) -> tuple[Expr | None, Context, bool]:
        """The expression passed for a parameter, where it is written, and whether it is there."""
        expr, given = argument(target.function, call, hole.name)
        return expr, context if given or expr is None else target.context, given

    def _argument(
        self, hole: Hole, context: Context, call: Call, target: FunctionValue
    ) -> list[Text]:
        expr, where, given = self._given(hole, context, call, target)
        if hole.field:
            value = self._project.member(self._project.value(expr, where), hole.field, 1)
            fields = next(
                (p.fields for p in target.function.params if p.name == hole.name and p.fields), {}
            )
            default = next((d for key, d in fields.values() if key == hole.field), None)
            if value is None and default is not None:
                value = self._project.value(default, target.context)
            return list(self._project.as_texts(value) or ((Hole("name", hole.field),),))
        if expr is None and not given:
            return [()]  # left out, like a query string
        return self._texts(expr, where) or [(Hole("name", hole.name),)]

    def _argument_method(
        self, hole: Hole, context: Context, call: Call, target: FunctionValue
    ) -> MethodValue:
        expr, where, given = self._given(hole, context, call, target)
        if hole.field != "method":
            return self._method(expr, where)
        if expr is None:
            return None if given else "GET"
        return self._option_method(expr, where, {})


_SERVER = re.compile(r"(Router|FastAPI|Flask|Blueprint|express|fastify|Hono|TestClient)$")


def _receiver(call: Call) -> str:
    of = call.func.of if isinstance(call.func, Attr) else None
    return of.id if isinstance(of, Name) else of.name.lstrip("#") if isinstance(of, Attr) else ""


def _path_first(call: Call) -> bool:
    """`client.request("api/users/", method="GET")`, as some generated Python clients write it."""
    verb = call.func.name if isinstance(call.func, Attr) else ""
    return verb in _BY_ARGUMENT and len(call.args) == 1 and "method" in call.named


def _of(value: Parameter) -> str:
    return f"{value.context.module.path}#{value.function.name}"


def _joined(base: Text, url: Text) -> Text:
    if not base:
        return url
    if url and isinstance(url[0], str) and _ADDRESS.match(url[0]):
        return url
    slash = () if url and isinstance(url[0], str) and url[0].startswith("/") else ("/",)
    return (*base, *slash, *url)


def _host(text: str) -> str:
    return text.rpartition("@")[2].lower()


def _take_apart(request: _Request) -> _Found | _Helper | None:
    """Splits an address into the server and the path."""
    parts = [p for p in request.url if p != ""]
    for position in range(len(parts) - 1, 0, -1):
        part = parts[position]
        if isinstance(part, str) and _ADDRESS.match(part.lstrip("/")):
            # `new URL("http://api/v1", origin)`: a whole address replaces what is before it.
            parts = [part.lstrip("/"), *parts[position + 1 :]]
            break
    base: list[str] = []
    prefix = ""
    relative = False
    if not parts:
        return None
    first = parts.pop(0)
    if isinstance(first, str) and (match := _ADDRESS.match(first)):
        rest = first[match.end() :]
        host, slash, tail = rest.partition("/")
        while not slash and parts:  # "http://" + host + ":" + port + "/users"
            part = parts.pop(0)
            if isinstance(part, Hole):
                if not host:
                    base += _hints(part)
                    host = "\0"
            else:
                more, slash, tail = part.partition("/")
                host += more if host != "\0" else ""
        if host not in ("", "\0"):
            base.append("host:" + _host(host.rstrip(":")))
        parts.insert(0, "/" + tail)
    elif isinstance(first, str):
        if not first.startswith("/"):
            return None
        relative = True
        parts.insert(0, first)
    else:
        following = parts[0] if parts else None
        starts_path = isinstance(following, str) and following.startswith(("/", "?"))
        if first.kind == "param" and not starts_path:
            return _Helper(first.function)
        if not parts and first.kind != "env":
            return None
        if isinstance(following, str) and not starts_path:
            if first.kind != "env" and not _BASE_NAME.search(first.name):
                return None
            parts[0] = "/" + following
        base += _hints(first)
        if address := _ADDRESS.match(first.default):
            host, _, tail = first.default[address.end() :].partition("/")
            base.append("host:" + _host(host))
            prefix = "/" + tail.rstrip("/") if tail.strip("/") else ""
        elif first.default.startswith("/"):
            prefix = first.default.rstrip("/")

    path = prefix
    for position, part in enumerate(parts):
        if isinstance(part, str):
            if position and path.endswith("\0") and part[:1] not in ("/", "?", "#"):
                path = path[:-1] + "{}"
            path = path.replace("\0", "{}") + part
            if re.search(r"[?#]", part):
                break
            continue
        opens = path in ("", prefix) or not path.endswith("/")
        if part.kind == "param" and (_PATH_NAME.search(part.field or part.name) or not path):
            return _Helper(part.function)
        if not path and not relative:
            return None  # the whole path is unknown
        if opens and path.endswith("{}"):
            continue
        # Right after a name it is mostly a query string: `/search${query}`. Kept only if the
        # path goes on behind it.
        path += "\0" if opens else "{}"
    known = normal(path.replace("\0", ""), served=False)
    return _Found(base, known) if known else None


def _hints(hole: Hole) -> list[str]:
    name = hole.field or hole.name
    return [f"{'env' if hole.kind == 'env' else 'name'}:{name}"[:200]] if name else []
