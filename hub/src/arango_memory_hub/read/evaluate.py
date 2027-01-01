"""Works out what an expression stands for, across the files of one repository.

It follows names, imports, class attributes and simple functions. It never runs anything, and it
gives up (`None`) rather than guess.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Literal

from .syntax import (
    Attr,
    Call,
    Class,
    Either,
    Env,
    Expr,
    Func,
    Function,
    Item,
    Join,
    Lit,
    Module,
    Name,
    Obj,
    Passed,
    Seq,
    Spread,
)

MAX_STEPS = 24  # how far one value is followed
MAX_WORK = 3_000  # how many expressions one question may visit
MAX_TEXTS = 4  # how many alternatives of one text are kept


@dataclass(frozen=True, slots=True)
class Context:
    module: Module
    scope: str


@dataclass(frozen=True, slots=True)
class Hole:
    """A part of a text that is only known when the program runs."""

    kind: Literal["env", "name", "param"]
    name: str
    # env: the literal default. param: the function that takes it.
    default: str = ""
    function: str = ""
    field: str = ""  # `options.path` is the field `path` of the parameter `options`


Text = tuple["str | Hole", ...]


@dataclass(frozen=True, slots=True)
class Texts:
    """One or more possible texts."""

    options: tuple[Text, ...]


@dataclass(frozen=True, slots=True)
class External:
    """Something from a library or the runtime, such as `httpx.Client` or `fetch`."""

    name: str


@dataclass(frozen=True, slots=True, eq=False)
class Made:
    """What a call to something external returned, such as `httpx.Client(...)`. The call is its
    identity: two names for one router are the same router."""

    by: str
    call: Call
    context: Context


@dataclass(frozen=True, slots=True)
class FunctionValue:
    function: Function
    context: Context


@dataclass(frozen=True, slots=True)
class ClassValue:
    cls: Class
    context: Context


@dataclass(frozen=True, slots=True)
class Instance:
    cls: Class
    context: Context
    call: Call | None = None  # the call that made it, and where that was
    made_in: Context | None = None


@dataclass(frozen=True, slots=True)
class ModuleValue:
    module: Module


@dataclass(frozen=True, slots=True)
class Record:
    obj: Obj
    context: Context


@dataclass(frozen=True, slots=True)
class Items:
    items: tuple[tuple[Expr | None, Context], ...]


@dataclass(frozen=True, slots=True)
class Contract:
    """A client made from a typed contract, or one part of it: `api.users.byId.get` names a route
    that is written only in the contract."""

    of: Value
    link: Made | None  # the call that says where the server is
    prefix: str = ""
    use: str = ""  # what is called on the route: `queryOptions`, `mutate`


@dataclass(frozen=True, slots=True)
class Parameter:
    function: Function
    context: Context
    name: str
    field: str = ""


Value = (
    Texts | External | Made | FunctionValue | ClassValue | Instance | ModuleValue | Record
    | Items | Parameter | Contract
)  # fmt: skip

_JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
# Calls that leave a text as it was, as far as finding its path goes.
_SAME_TEXT = {
    "replace", "rstrip", "lstrip", "strip", "trim", "trimEnd", "trimStart", "toString", "lower",
    "toLowerCase", "encode", "decode", "removesuffix", "unicode_string", "as_posix", "replaceAll",
    "geturl",
}  # fmt: skip
_WRAPS_TEXT = {"str", "String", "AnyUrl", "HttpUrl", "AnyHttpUrl", "httpx.URL", "yarl.URL", "URL"}
# Libraries where a contract is written as an object of routes.
_CONTRACTS = ("@orpc/contract", "@ts-rest/core")
# `initClient(contract, …)`, which names its contract. Others name it in a type.
_FROM_CONTRACT = {"initClient", "initQueryClient", "initTsrReactQuery", "initTsrSolidQuery"}
_CLIENT_TYPE = re.compile(r"RouterClient$")
_KEEPS_CLIENT = re.compile(r"(Query|Utils|Client|Hooks)$")
_SETTINGS = re.compile(r"(Settings|Config)$")


def _hole(name: str) -> Texts:
    return Texts(((Hole("name", name),),))


class Project:
    """Every source file of a repository, and how they import each other."""

    def __init__(
        self,
        modules: Iterable[Module],
        aliases: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
        packages: Mapping[str, str] | None = None,
    ) -> None:
        """`aliases`: folder → TypeScript `paths`, as repository paths. `packages`: npm package
        name → folder, for packages in this repository."""
        self.modules = {m.path: m for m in sorted(modules, key=lambda m: m.path)}
        self._aliases = aliases or {}
        self._packages = packages or {}
        self._python: dict[str, list[str]] = defaultdict(list)
        for path, module in self.modules.items():
            if module.language == "python":
                parts = path.removesuffix(".py").removesuffix("/__init__").split("/")
                for start in range(len(parts)):
                    self._python[".".join(parts[start:])].append(path)
        self._left = MAX_WORK
        self._open: set[tuple[str, str, str]] = set()  # names being worked out
        self._clients: dict[tuple[str, str, str], Contract] = {}
        self.find_module = lru_cache(maxsize=None)(self._find_module)

    # --- imports ------------------------------------------------------------------------------

    def _find_module(self, importer: str, source: str) -> Module | None:
        if self.modules[importer].language == "python":
            return self._find_python(importer, source)
        if source.startswith("."):
            return self._find_script(posixpath.join(posixpath.dirname(importer), source))
        holders = [f for f in self._aliases if f == "." or importer.startswith(f + "/")]
        for folder in sorted(holders, key=len, reverse=True):
            for pattern, targets in self._aliases[folder].items():
                head, star, tail = pattern.partition("*")
                if source == pattern or (
                    star and source.startswith(head) and source.endswith(tail)
                ):
                    middle = source[len(head) : len(source) - len(tail)] if star else ""
                    for target in targets:
                        if found := self._find_script(target.replace("*", middle)):
                            return found
        for name, folder in self._packages.items():
            if source == name or source.startswith(name + "/"):
                rest = source[len(name) + 1 :]
                for start in (f"{folder}/src", folder, f"{folder}/lib"):
                    if found := self._find_script(posixpath.join(start, rest or "index")):
                        return found
        return None

    def _find_script(self, path: str) -> Module | None:
        path = posixpath.normpath(path)
        stem = re.sub(r"\.[cm]?jsx?$", "", path)  # `./a.js` is often written for `a.ts`
        tries = [path, *(stem + s for s in _JS_SUFFIXES)]
        tries += [f"{path}/index{s}" for s in _JS_SUFFIXES]
        return next((self.modules[t] for t in tries if t in self.modules), None)

    def _find_python(self, importer: str, source: str) -> Module | None:
        if source.startswith("."):
            dots = len(source) - len(source.lstrip("."))
            folder = posixpath.dirname(importer)
            for _ in range(dots - 1):
                folder = posixpath.dirname(folder)
            path = posixpath.join(folder, *filter(None, source.lstrip(".").split(".")))
            for candidate in (path + ".py", posixpath.join(path, "__init__.py")):
                if candidate in self.modules:
                    return self.modules[candidate]
            return None
        found = self._python.get(source, [])

        # The same name can exist in several services. The nearest one is meant.
        def shared(path: str) -> int:
            return len(posixpath.commonpath([posixpath.dirname(path) or ".", importer]))

        if "." not in source:  # `import utils` only reaches modules at a source root
            found = [p for p in found if self._is_top(p, source, importer)]
        return self.modules[max(found, key=shared)] if found else None

    def _is_top(self, path: str, name: str, importer: str) -> bool:
        folder = posixpath.dirname(path.removesuffix("/__init__.py"))
        return posixpath.join(folder, "__init__.py") not in self.modules and (
            importer.startswith(folder + "/") or folder in ("", ".") or folder.endswith("src")
        )

    # --- names --------------------------------------------------------------------------------

    def exported(self, module: Module, name: str, steps: int) -> Value | None:
        """`name` as another file sees it."""
        if steps > MAX_STEPS:
            return None
        context = Context(module, "")
        if name in module.exports:
            return self.value(module.exports[name], context, steps + 1)
        if name == "default" and module.language == "typescript":
            # CommonJS without a default, seen through `import x from`.
            return ModuleValue(module) if module.exports else None
        if found := self.lookup(name, context, steps + 1, outside=False):
            return found
        for source in module.star_imports:
            target = self.find_module(module.path, source)
            if target and (found := self.exported(target, name, steps + 1)):
                return found
        if module.path.endswith("__init__.py"):
            sub = self.modules.get(posixpath.join(posixpath.dirname(module.path), name + ".py"))
            return ModuleValue(sub) if sub else None
        return None

    def lookup(
        self, name: str, context: Context, steps: int, outside: bool = True
    ) -> Value | None:
        module = context.module
        if steps > MAX_STEPS:
            return None
        for scope in module.scopes(context.scope):
            here = Context(module, scope)
            assigned = module.names.get((scope, name))
            full = f"{scope}.{name}" if scope else name
            if full in module.functions:
                return FunctionValue(module.functions[full], here)
            if full in module.classes:
                return ClassValue(module.classes[full], here)
            key = (module.path, scope, name)
            if key in self._clients:
                return self._clients[key]
            if assigned and key not in self._open:
                self._open.add(key)
                try:
                    known = self._one_of(assigned, here, steps, name)
                    contract = self._contract_of_type(module.declared.get((scope, name), ()), here)
                    if contract and not isinstance(known, Contract):
                        known = Contract(contract, self._link_of(assigned[0], here))
                finally:
                    self._open.discard(key)
                if isinstance(known, Contract):
                    self._clients[key] = known
                if known is not None:
                    return known
            function = module.functions.get(scope)
            for param in function.params if function else ():
                if param.name == name and function:
                    return Parameter(function, here, name)
                if name in param.fields and function:
                    return Parameter(function, here, param.name, param.fields[name][0])
            if assigned:
                return None
        if name in module.imports:
            source, original = module.imports[name]
            return self._imported(module, source, original, steps)
        for source in module.star_imports:
            target = self.find_module(module.path, source)
            if target and (found := self.exported(target, name, steps + 1)):
                return found
        if outside and not module.names.get((context.scope, name)):
            return External(name)
        return None

    def _imported(self, module: Module, source: str, name: str, steps: int) -> Value | None:
        target = self.find_module(module.path, source)
        if target is None:
            if module.language == "python":
                if name != "*":
                    joined = source + name if source.endswith(".") else f"{source}.{name}"
                    if sub := self.find_module(module.path, joined):
                        return ModuleValue(sub)
                if source.startswith("."):
                    return None
            return External(source if name in ("*", "default") else f"{source}.{name}")
        if name == "*":
            return ModuleValue(target)
        if found := self.exported(target, name, steps + 1):
            return found
        if module.language == "python":
            joined = source + name if source.endswith(".") else f"{source}.{name}"
            if sub := self.find_module(module.path, joined):
                return ModuleValue(sub)
        return None

    def _one_of(
        self, options: Sequence[Expr | None], context: Context, steps: int, name: str
    ) -> Value | None:
        found: list[Value] = []
        for option in options[:8]:
            # `url = url.rstrip("/")` refers to what the name was before.
            if isinstance(option, Name) and option.id == name:
                continue
            value = self.value(option, context, steps + 1)
            if value is not None:
                found.append(value)
        return _merge(found) if found else None

    # --- values -------------------------------------------------------------------------------

    def value(self, expr: Expr | None, context: Context, steps: int = 0) -> Value | None:
        if steps == 0:
            self._left = MAX_WORK
        self._left -= 1
        if expr is None or steps > MAX_STEPS or self._left < 0:
            return None
        if isinstance(expr, Lit):
            return Texts(((expr.text,),))
        if isinstance(expr, Name):
            return self.lookup(expr.id, context, steps + 1)
        if isinstance(expr, Env):
            default = ""
            if expr.default is not None:
                known = self.texts(expr.default, context, steps + 1)
                if known and len(known[0]) == 1 and isinstance(known[0][0], str):
                    default = known[0][0]
                elif known and isinstance(known[0][0], Hole):
                    default = known[0][0].default
            return Texts(((Hole("env", expr.name, default),),))
        if isinstance(expr, Passed):
            function = context.module.functions.get(context.scope)
            return Parameter(function, context, "*" + expr.name) if function else None
        if isinstance(expr, Join):
            return self._joined(expr, context, steps)
        if isinstance(expr, Either):
            return self._one_of(expr.options, context, steps, "")
        if isinstance(expr, Obj):
            return Record(expr, context)
        if isinstance(expr, Seq):
            return Items(tuple(self._items(expr, context, steps)))
        if isinstance(expr, Item):
            return self._item(expr, context, steps)
        if isinstance(expr, Func):
            return FunctionValue(context.module.functions[expr.name], context)
        if isinstance(expr, Attr):
            if isinstance(expr.of, Name) and expr.of.id in ("self", "this", "cls"):
                function = context.module.functions.get(context.scope)
                if function and function.cls:
                    cls = context.module.classes[function.cls]
                    return self.member(Instance(cls, context), expr.name, steps + 1)
            return self.member(self.value(expr.of, context, steps + 1), expr.name, steps + 1)
        if isinstance(expr, Call):
            return self._called(expr, context, steps)
        return None

    def _items(
        self, expr: Seq, context: Context, steps: int
    ) -> Iterator[tuple[Expr | None, Context]]:
        for item in expr.items:
            if not isinstance(item, Spread):
                yield item, context
                continue
            inner = self.value(item.of, context, steps + 1)
            if isinstance(inner, Items):
                yield from inner.items

    def _item(self, expr: Item, context: Context, steps: int) -> Value | None:
        """`ROUTES["users"]`, and the parts of `client, user = connect()`."""
        if not isinstance(expr.key, Lit):
            return None
        key, of = expr.key.text, self.value(expr.of, context, steps + 1)
        if isinstance(of, Record):
            return self.field(of, key, steps + 1)
        if not key.isdigit():
            return None
        if isinstance(of, Items) and int(key) < len(of.items):
            item, where = of.items[int(key)]
            return self.value(item, where, steps + 1)
        if isinstance(of, Instance) and self.library_base(of, steps) == "typing.NamedTuple":
            names = list(of.cls.types)
            return self.member(of, names[int(key)], steps + 1) if int(key) < len(names) else None
        return None

    def library_base(self, of: Instance | ClassValue, steps: int = 0) -> str | None:
        """The library class that a class of this repository extends, such as `httpx.Client`."""
        if steps > MAX_STEPS:
            return None
        for base in of.cls.bases:
            above = self.value(base, of.context, steps + 1)
            if isinstance(above, External):
                return above.name
            if isinstance(above, ClassValue) and (
                found := self.library_base(above, steps + 1)
            ):
                return found
        return None

    def member(self, of: Value | None, name: str, steps: int) -> Value | None:
        if of is None or steps > MAX_STEPS:
            return None
        if isinstance(of, External):
            return External(f"{of.name}.{name}")
        if isinstance(of, ModuleValue):
            return self.exported(of.module, name, steps + 1)
        if isinstance(of, (Instance, ClassValue)):
            return self._attribute(of, name, steps)
        if isinstance(of, Record):
            return self.field(of, name, steps + 1)
        if isinstance(of, Contract):
            return self._part(of, name, steps)
        if isinstance(of, Parameter):
            if of.field:
                return None
            kinds = next((p.type_names for p in of.function.params if p.name == of.name), ())
            if contract := self._contract_of_type(kinds, of.context):
                return self._part(Contract(contract, None), name, steps)
            method = self._method_of_type(of, name, steps)
            return method or Parameter(of.function, of.context, of.name, name)
        return None

    def _method_of_type(self, of: Parameter, name: str, steps: int) -> FunctionValue | None:
        """`api.send` where the function takes `api: Client`."""
        kinds = next((p.type_names for p in of.function.params if p.name == of.name), ())
        for kind in kinds:
            cls = self.value(Name(kind), Context(of.context.module, ""), steps + 1)
            if isinstance(cls, ClassValue):
                found = self._attribute(cls, name, steps + 1)
                if isinstance(found, FunctionValue):
                    return found
        return None

    # --- typed contracts ----------------------------------------------------------------------

    def _contract_of_type(self, names: Sequence[str], context: Context) -> Value | None:
        """`ContractRouterClient<typeof contract>`, also behind type aliases."""
        if context.module.language != "typescript":
            return None
        waiting, seen = [(names, context.module)], 0
        while waiting and seen < 12:
            refs, module = waiting.pop(0)
            seen += 1
            if any(_CLIENT_TYPE.search(ref) for ref in refs):
                for ref in refs:
                    if ref.startswith("typeof "):
                        first, *rest = ref.removeprefix("typeof ").split(".")
                        expr: Expr = Name(first)
                        for part in rest:
                            expr = Attr(expr, part)
                        return self.value(expr, Context(module, ""), 1)
            for ref in refs:
                if ref in module.aliases:
                    waiting.append((module.aliases[ref], module))
                elif ref in module.imports:
                    source, original = module.imports[ref]
                    other = self.find_module(module.path, source)
                    if other and original in other.aliases:
                        waiting.append((other.aliases[original], other))
        return None

    def _link_of(self, made: Expr | None, context: Context) -> Made | None:
        """The link in `createORPCClient(link)`, which holds the server's address."""
        if not isinstance(made, Call) or not made.args:
            return None
        link = self.value(made.args[0], context, 1)
        return link if isinstance(link, Made) else None

    def _client_made(self, call: Call, target: Value | None, context: Context, steps: int
    ) -> Contract | None:
        name = _label(call.func)
        if context.module.language != "typescript" or not call.args:
            return None
        if contract := self._contract_of_type(call.type_names, context):
            return Contract(contract, self._link_of(call, context))
        if isinstance(target, External) and name in _FROM_CONTRACT:
            contract = self.value(call.args[0], context, steps + 1)
            return Contract(contract, Made(name, call, context)) if contract else None
        # `createQueryUtils(client)` has the same routes as the client.
        if _KEEPS_CLIENT.search(name) and isinstance(call.args[0], (Name, Attr)):
            client = self.value(call.args[0], context, steps + 1)
            return client if isinstance(client, Contract) else None
        return None

    def _contract_part(self, call: Call, context: Context, steps: int) -> Made | None:
        """`oc.route({ method, path }).input(…)` is a route and `c.router({ … })` a group."""
        current: Expr | None = call
        for _ in range(12):
            if not isinstance(current, Call) or not isinstance(current.func, Attr):
                return None
            kind = current.func.name
            if kind in ("route", "router") and current.args:
                root: Expr | None = current.func.of
                while isinstance(root, Call) and isinstance(root.func, Attr):
                    root = root.func.of
                library = self.value(root, context, steps + 1)
                name = (
                    library.name if isinstance(library, External)
                    else library.by if isinstance(library, Made) else ""
                )  # fmt: skip
                if name.startswith(_CONTRACTS):
                    return Made(f"contract.{kind}", current, context)
                return None
            current = current.func.of
        return None

    def _part(self, client: Contract, name: str, steps: int) -> Contract | None:
        """`client.users`, down to a route and what is done with it."""
        if client.use or self.contract_route(client):
            return replace(client, use=name) if not client.use else None
        of, prefix = client.of, client.prefix
        if isinstance(of, Made) and of.by == "contract.router":
            func, more = of.call.func, of.call.args[1:]
            before = func.of if isinstance(func, Attr) else None
            if isinstance(before, Call) and _label(before) == "prefix" and before.args:
                prefix += self._plain(before.args[0], of.context)  # oc.prefix("/v1").router(…)
            if more and isinstance(more[0], Obj):  # c.router({ … }, { pathPrefix: "/v1" })
                given = next((v for k, v in more[0].fields if k == "pathPrefix"), None)
                prefix += self._plain(given, of.context)
            inside = self.value(of.call.args[0], of.context, steps + 1)
        else:
            inside = of
        if not isinstance(inside, Record):
            return None
        found = self.field(inside, name, steps + 1)
        return Contract(found, client.link, prefix) if found is not None else None

    def _plain(self, expr: Expr | None, context: Context) -> str:
        known = self.value(expr, context, 1)
        if isinstance(known, Texts) and all(isinstance(p, str) for p in known.options[0]):
            return "".join(str(p) for p in known.options[0])
        return ""

    def contract_route(self, client: Contract) -> tuple[str, str] | None:
        """Method and path, when this part of the contract is one route."""
        of = client.of
        if isinstance(of, Made) and of.by == "contract.route":
            obj, context = of.call.args[0], of.context
        elif isinstance(of, Record):
            obj, context = of.obj, of.context
        else:
            return None
        if not isinstance(obj, Obj):
            return None
        fields = dict(obj.fields)
        path = self._plain(fields.get("path"), context)
        method = self._plain(fields.get("method"), context) or "POST"
        if not path.startswith("/") or ("method" not in fields and isinstance(of, Record)):
            return None
        return method.upper(), client.prefix + path

    def field(self, record: Record, name: str, steps: int = 0) -> Value | None:
        for key, value in reversed(record.obj.fields):
            if key == name:
                return self.value(value, record.context, steps + 1)
        for spread in reversed(record.obj.spread):
            found = self.member(self.value(spread, record.context, steps + 1), name, steps + 1)
            if found is not None:
                return found
        return None

    def _attribute(self, of: Instance | ClassValue, name: str, steps: int) -> Value | None:
        cls, module = of.cls, of.context.module
        method = f"{cls.name}.{name}"
        if method in module.functions:
            function = module.functions[method]
            if any(isinstance(d, Name) and d.id == "property" for d in function.decorators):
                inside = Context(module, method)
                return self._one_of(function.returns, inside, steps, name)
            return FunctionValue(function, Context(module, ""))
        if name in cls.attributes:
            found = [
                value
                for scope, expr in cls.attributes[name][:8]
                if (value := self.value(expr, Context(module, scope), steps + 1)) is not None
            ]
            known = _merge(found) if found else None
            if self.is_settings(of, steps):
                default = ""
                if isinstance(known, Texts) and len(known.options[0]) == 1:
                    part = known.options[0][0]
                    if isinstance(part, Hole) and part.kind == "env":
                        return known
                    default = part if isinstance(part, str) else ""
                if known is None or isinstance(known, Texts):
                    return Texts(((Hole("env", name.upper(), default),),))
            return known if known is not None else _hole(name)
        for base in cls.bases:
            above = self.value(base, of.context, steps + 1)
            if isinstance(above, ClassValue):
                found_above = self._attribute(Instance(above.cls, above.context), name, steps + 1)
                if found_above is not None:
                    return found_above
        if self.is_settings(of, steps):
            return Texts(((Hole("env", name.upper()),),))
        if kinds := cls.types.get(name):  # declared and injected, never assigned
            return self.value(Name(kinds[0]), Context(module, ""), steps + 1)
        return None

    def is_settings(self, of: Instance | ClassValue, steps: int) -> bool:
        """A class whose attributes are filled from the environment (Pydantic settings)."""
        for base in of.cls.bases:
            above = self.value(base, of.context, steps + 1)
            if isinstance(above, External) and above.name.endswith("BaseSettings"):
                return True
            if isinstance(above, ClassValue) and self.is_settings(above, steps + 1):
                return True
        return False

    def _called(self, call: Call, context: Context, steps: int) -> Value | None:
        func = call.func
        if isinstance(func, Attr) and func.name in _SAME_TEXT:
            known = self.value(func.of, context, steps + 1)
            if isinstance(known, (Texts, Parameter)):
                return known
        if isinstance(func, Attr) and func.name == "format" and isinstance(func.of, Lit):
            return self._formatted(func.of.text, call, context, steps)
        target = self.value(func, context, steps + 1)
        if client := self._client_made(call, target, context, steps):
            return client
        if target is None and context.module.language == "typescript":
            return self._contract_part(call, context, steps)
        if isinstance(target, External):
            last = target.name.rsplit(".", 1)[-1]
            if target.name == "require" and call.args and isinstance(call.args[0], Lit):
                module = self.find_module(context.module.path, call.args[0].text)
                if module is None:
                    return External(call.args[0].text)
                return self.exported(module, "default", steps + 1)
            if last == "urljoin" and len(call.args) == 2:
                return self._joined(Join(call.args), context, steps)
            if target.name == "URL" and len(call.args) == 2:
                return self._joined(Join([call.args[1], call.args[0]]), context, steps)
            if last in _WRAPS_TEXT and len(call.args) == 1:
                return self.value(call.args[0], context, steps + 1)
            return self._contract_part(call, context, steps) or Made(target.name, call, context)
        if isinstance(target, ClassValue):
            return Instance(target.cls, target.context, call, context)
        if isinstance(target, FunctionValue):
            inside = Context(target.context.module, target.function.name)
            found = [
                value
                for expr in target.function.returns[:4]
                if (value := self.value(expr, inside, steps + 2)) is not None
            ]
            if not found:
                for kind in target.function.return_types:
                    cls = self.value(Name(kind), target.context, steps + 1)
                    if isinstance(cls, ClassValue):
                        return Instance(cls.cls, cls.context)
                return None
            # `if (given) return given; return fallback`: the first may not be known here.
            filled = (self._with_arguments(v, target, call, context, steps) for v in found)
            returned = [value for value in filled if value is not None]
            return _merge(returned) if returned else None
        return None

    def _with_arguments(
        self, returned: Value, target: FunctionValue, call: Call, context: Context, steps: int
    ) -> Value | None:
        """What a function returned, with this call's arguments in place of its parameters."""
        key = function_key(target)

        def given(name: str, field: str) -> Value | None:
            expr, passed = argument(target.function, call, name)
            value = self.value(expr, context if passed else target.context, steps + 2)
            return self.member(value, field, steps + 2) if field else value

        if isinstance(returned, Parameter):
            if returned.function is not target.function:
                return None
            return given(returned.name, returned.field)
        if not isinstance(returned, Texts) or not _has_params(returned):
            return returned
        built: list[Text] = []
        for option in returned.options:
            starts: list[Text] = [()]
            for part in option:
                if isinstance(part, Hole) and part.kind == "param" and part.function == key:
                    known = self.as_texts(given(part.name, part.field))
                    more = known or ((Hole("name", part.field or part.name),),)
                else:
                    more = ((part,),)
                starts = [(*head, *tail) for head in starts for tail in more][:MAX_TEXTS]
            built += starts
        return Texts(tuple(dict.fromkeys(built))[:MAX_TEXTS])

    def _formatted(self, pattern: str, call: Call, context: Context, steps: int) -> Value | None:
        """`"{}/users/{id}".format(base, id=3)`"""
        parts: list[Expr | None] = []
        position = 0
        for n, piece in enumerate(re.split(r"(\{[^{}]*\})", pattern)):
            if n % 2 == 0:
                parts.append(Lit(piece))
                continue
            key = piece[1:-1].split(":")[0]
            if key.isdigit() or not key:
                index = int(key) if key else position
                parts.append(call.args[index] if index < len(call.args) else None)
                position += 1
            else:
                parts.append(call.named.get(key))
        return self._joined(Join(parts), context, steps)

    def _joined(self, join: Join, context: Context, steps: int) -> Value | None:
        first = self.value(join.parts[0], context, steps + 1) if join.parts else None
        if isinstance(first, Items):
            items = list(first.items)
            for part in join.parts[1:]:
                more = self.value(part, context, steps + 1)
                items.extend(more.items if isinstance(more, Items) else [])
            return Items(tuple(items))
        built: list[Text] = [()]
        for part in join.parts:
            options = self.texts(part, context, steps + 1) or ((Hole("name", _label(part)),),)
            built = [(*head, *tail) for head in built for tail in options][:MAX_TEXTS]
        return Texts(tuple(dict.fromkeys(built)))

    def texts(
        self, expr: Expr | None, context: Context, steps: int = 0
    ) -> tuple[Text, ...] | None:
        """The possible texts of an expression. None if it is not known to be a text."""
        return self.as_texts(self.value(expr, context, steps), expr)

    def as_texts(self, value: Value | None, expr: Expr | None = None) -> tuple[Text, ...] | None:
        if isinstance(value, Texts):
            return value.options
        if isinstance(value, Parameter):
            hole = Hole(
                "param", value.name, function=_key(value.function, value.context),
                field=value.field,
            )  # fmt: skip
            return ((hole,),)
        if expr is not None and _label(expr):
            return ((Hole("name", _label(expr)),),)
        return None


def _key(function: Function, context: Context) -> str:
    return f"{context.module.path}#{function.name}"


def function_key(value: FunctionValue) -> str:
    return _key(value.function, value.context)


def passed_on(call: Call, name: str, position: int) -> Expr | None:
    """An argument by name or position, also when the call only says `*args, **kwargs`."""
    given = call.named.get(name) or (call.args[position] if position < len(call.args) else None)
    return given or (Passed(name) if "**" in call.named else None)


def argument(function: Function, call: Call, name: str) -> tuple[Expr | None, bool]:
    """What a call passes for a parameter, or its default. Also whether the call passes it."""
    params = function.params
    if params and params[0].name in ("self", "cls"):
        params = params[1:]
    if name.startswith("*"):
        return passed_on(call, name[1:], len(params)), True
    for index, param in enumerate(params):
        if param.name == name:
            if name in call.named:
                return call.named[name], True
            if index < len(call.args):
                return call.args[index], True
            return param.default, False
    return None, False


def _label(expr: Expr | None) -> str:
    """The last name in an expression: `this.options.baseUrl` gives `baseUrl`."""
    if isinstance(expr, Name):
        return expr.id
    if isinstance(expr, Attr):
        return expr.name.lstrip("#")
    if isinstance(expr, Call):
        if isinstance(expr.func, Attr) and expr.func.name in _SAME_TEXT:
            return _label(expr.func.of)
        return _label(expr.func)
    return ""


def _merge(found: Sequence[Value]) -> Value:
    """One value for a name that may hold several. Texts are kept as alternatives; for a base
    address from the environment with a literal beside it, the literal is its default."""
    texts = [v for v in found if isinstance(v, Texts)]
    others = [v for v in found if not isinstance(v, Texts)]
    # `options.fetch ?? ((url) => fetch(url))`: the function says more than the option does.
    others.sort(key=lambda v: isinstance(v, (Parameter, External)))
    if others and not texts:
        return others[0]
    if others and any(isinstance(v, (Made, FunctionValue, Instance, Record)) for v in others):
        return others[0]
    options = list(dict.fromkeys(option for v in texts for option in v.options))
    env = [o for o in options if len(o) == 1 and isinstance(o[0], Hole) and o[0].kind == "env"]
    if env:
        hole = env[0][0]
        assert isinstance(hole, Hole)
        plain = [o[0] for o in options if len(o) == 1 and isinstance(o[0], str) and o[0]]
        default = hole.default or (str(plain[0]) if plain else "")
        return Texts(((Hole("env", hole.name, default),),))
    return Texts(tuple(options[:MAX_TEXTS]))


def _has_params(value: Value) -> bool:
    return isinstance(value, Parameter) or (
        isinstance(value, Texts)
        and any(isinstance(p, Hole) and p.kind == "param" for o in value.options for p in o)
    )
