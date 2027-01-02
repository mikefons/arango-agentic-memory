"""Routes that Go servers answer. A router is followed through groups, closures, function
arguments and struct fields, for the standard library and the common routing libraries."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache

import tree_sitter_go
from tree_sitter import Language, Node, Parser

from ..facts import Place, Serve
from .paths import METHODS, normal
from .python import text
from .syntax import MAX_DEPTH

# Import path → (framework, router types, calls that make a router)
_LIBRARIES = {
    "net/http": ("net/http", {"ServeMux"}, {"NewServeMux"}),
    "github.com/gin-gonic/gin": (
        "gin", {"Engine", "RouterGroup", "IRouter", "IRoutes"}, {"New", "Default"}
    ),
    "github.com/labstack/echo": ("echo", {"Echo", "Group"}, {"New"}),
    "github.com/go-chi/chi": ("chi", {"Router", "Mux"}, {"NewRouter", "NewMux"}),
    "github.com/gorilla/mux": ("gorilla", {"Router"}, {"NewRouter"}),
    "github.com/gofiber/fiber": ("fiber", {"App", "Router", "Group"}, {"New"}),
    "github.com/julienschmidt/httprouter": ("httprouter", {"Router"}, {"New"}),
}  # fmt: skip
_VERSION = re.compile(r"/v\d+$|\.v\d+$")
_VERBS = {name: m for m in METHODS for name in (m, m.capitalize())}
_ANY = {"Any", "All"}
_WITH_METHOD = {"Handle", "Add", "Method", "MethodFunc", "Handler", "HandlerFunc"}
_SAME_ROUTER = {"With", "Use", "StrictSlash", "UseEncodedPath", "SkipClean"}
_PLAIN_BLOCKS = {
    "block", "if_statement", "for_statement", "expression_case", "communication_case",
}  # fmt: skip
MAX_PREFIXES = 20


@dataclass(frozen=True, slots=True)
class _Router:
    """`key` says which router, `prefix` which group of it."""

    key: str
    framework: str
    prefix: str = ""


@dataclass(frozen=True, slots=True)
class _Struct:
    folder: str
    name: str


_Value = _Router | _Struct | str
_Env = dict[str, _Value]


@dataclass(eq=False, slots=True)
class _Function:
    name: str
    node: Node
    file: GoFile
    receiver: str | None = None  # the type it is a method of

    @property
    def key(self) -> str:
        return f"{self.file.folder}:{self.receiver or ''}.{self.name}"

    @property
    def place(self) -> Place:
        return _place(self.file, self.node)


@dataclass(eq=False, slots=True)
class GoFile:
    path: str
    imports: dict[str, str] = field(default_factory=dict)  # local name → import path
    constants: dict[str, Node] = field(default_factory=dict)
    functions: list[_Function] = field(default_factory=list)
    structs: dict[str, Node] = field(default_factory=dict)
    partial: bool = False

    @property
    def folder(self) -> str:
        return posixpath.dirname(self.path) or "."


@lru_cache(maxsize=1)
def _language() -> Language:
    return Language(tree_sitter_go.language())


def read_go(path: str, data: bytes) -> GoFile:
    root = Parser(_language()).parse(data).root_node
    file = GoFile(path, partial=root.has_error)
    for node in root.named_children:
        if node.type == "import_declaration":
            for spec in _each(node, "import_spec"):
                source = _literal(spec.child_by_field_name("path")) or ""
                last = _VERSION.sub("", source).rsplit("/", 1)[-1]
                file.imports[text(spec.child_by_field_name("name")) or last] = source
        elif node.type in ("const_declaration", "var_declaration"):
            for spec in (*_each(node, "const_spec"), *_each(node, "var_spec")):
                file.constants.update(_pairs(spec, "name", "value"))
        elif node.type == "type_declaration":
            for spec in _each(node, "type_spec"):
                file.structs[text(spec.child_by_field_name("name"))] = spec
        elif node.type in ("function_declaration", "method_declaration"):
            receiver = node.child_by_field_name("receiver")
            kinds = [kind for _, kind in _parameters(receiver)]
            file.functions.append(
                _Function(
                    text(node.child_by_field_name("name")), node, file,
                    _type_name(kinds[0])[1] if kinds else None,
                )
            )  # fmt: skip
    return file


# --- syntax helpers -------------------------------------------------------------------------------


def _each(node: Node, kind: str) -> Iterator[Node]:
    for child in node.named_children:
        if child.type == kind:
            yield child
        elif child.type.endswith("_list"):
            yield from _each(child, kind)


def _literal(node: Node | None) -> str | None:
    if node is None or node.type not in ("interpreted_string_literal", "raw_string_literal"):
        return None
    return "".join(text(c) for c in node.named_children)


def _pairs(node: Node, left: str, right: str) -> dict[str, Node]:
    """Names and values of `a, b := 1, 2`. With one value for several names, the first has it."""
    names = node.children_by_field_name(left)
    values = node.child_by_field_name(right)
    if len(names) == 1 and names[0].type == "expression_list":
        names = names[0].named_children
    found = [text(n) for n in names if n.is_named]
    return dict(zip(found, values.named_children if values else [], strict=False))


def _parameters(node: Node | None) -> list[tuple[str, Node | None]]:
    """Name and type of each parameter, one entry per name."""
    found: list[tuple[str, Node | None]] = []
    for child in node.named_children if node else []:
        if child.type in ("parameter_declaration", "variadic_parameter_declaration"):
            names = [text(n) for n in child.children_by_field_name("name")] or ["_"]
            found += [(name, child.child_by_field_name("type")) for name in names]
    return found


def _type_name(node: Node | None) -> tuple[str, str]:
    """`*gin.Engine` → ("gin", "Engine")"""
    while node is not None and node.type in ("pointer_type", "generic_type", "parenthesized_type"):
        node = node.child_by_field_name("type") or next(iter(node.named_children), None)
    if node is not None and node.type == "qualified_type":
        return text(node.child_by_field_name("package")), text(node.child_by_field_name("name"))
    return "", text(node) if node is not None and node.type == "type_identifier" else ""


def _place(file: GoFile, node: Node) -> Place:
    return Place(path=file.path, start=node.start_point[0] + 1, end=node.end_point[0] + 1)


def _arguments(call: Node) -> list[Node]:
    found = call.child_by_field_name("arguments")
    return [c for c in found.named_children if c.type != "comment"] if found else []


def _callee(call: Node) -> tuple[Node | None, str]:
    """`a.b.Get(…)` → (`a.b`, "Get")"""
    function = call.child_by_field_name("function")
    if function is not None and function.type == "index_expression":  # f[int](…)
        function = function.child_by_field_name("operand")
    if function is not None and function.type == "selector_expression":
        operand = function.child_by_field_name("operand")
        return operand, text(function.child_by_field_name("field"))
    return None, text(function) if function is not None and function.type == "identifier" else ""


def _bare(node: Node | None) -> Node | None:
    """Without parentheses, `&` and `*`."""
    while node is not None and node.type in ("parenthesized_expression", "unary_expression"):
        node = node.child_by_field_name("operand") or next(iter(node.named_children), None)
    return node


def _plain(path: str) -> str:
    """`{id:[0-9]{4}}` and `{path...}` in the form that `normal` knows."""
    found, depth, name = "", 0, ""
    for char in path:
        if char == "{":
            depth += 1
            name = "" if depth == 1 else name
        elif char == "}" and depth:
            depth -= 1
            if depth == 0 and name != "$":
                found += "{*}" if name.endswith(("...", ":.*", ":.+")) else "{}"
        elif depth:
            name += char
        else:
            found += char
    return found


@dataclass(frozen=True, slots=True)
class _Route:
    router: _Router
    methods: tuple[str | None, ...]
    path: str
    place: Place
    handler: Place | None


class GoRoutes:
    def __init__(self, files: list[GoFile], modules: Mapping[str, str]) -> None:
        """`modules`: the module path in each go.mod → its folder."""
        self._files = files
        self._modules = sorted(modules.items(), key=lambda m: len(m[0]), reverse=True)
        self._constants: dict[tuple[str, str], tuple[GoFile, Node]] = {}
        self._structs: dict[tuple[str, str], tuple[GoFile, Node]] = {}
        self._functions: dict[tuple[str, str], _Function] = {}
        self._methods: dict[str, list[_Function]] = defaultdict(list)
        for file in files:
            for name, node in file.constants.items():
                self._constants[file.folder, name] = (file, node)
            for name, node in file.structs.items():
                self._structs[file.folder, name] = (file, node)
            for function in file.functions:
                if function.receiver:
                    self._methods[function.name].append(function)
                else:
                    self._functions[file.folder, function.name] = function
        self._mounts: dict[str, list[_Router]] = defaultdict(list)
        self._equal: dict[str, str] = {}  # router → another name for the same router
        self._results: set[str] = set()  # functions that return a router as `http.Handler`
        self._routes: list[_Route] = []
        self._known: dict[str, list[str]] = {}  # router → its prefixes
        self._seen: dict[int, _Value | None] = {}  # values in the statement being read
        self._deep = 0
        self._read: set[int] = set()  # parts of a chain that were read with the whole chain

    def run(self) -> dict[str, list[Serve]]:
        self._pass()
        # Which functions return a router is known only after all of them were read once.
        self._mounts.clear()
        self._equal.clear()
        self._routes.clear()
        self._read.clear()
        self._pass()
        for inner in [key for key in self._mounts if self._same_key(key) != key]:
            self._mounts[self._same_key(inner)] += self._mounts.pop(inner)
        return self._found()

    def _pass(self) -> None:
        for file in self._files:
            if not any(_library(source) for source in file.imports.values()):
                continue
            for function in file.functions:
                env: _Env = {}
                for parameter in ("receiver", "parameters"):
                    self._take_in(env, function.node, parameter, function.key, file)
                self._walk(function.node.child_by_field_name("body"), env, file, function.key, 0)

    def _found(self) -> dict[str, list[Serve]]:
        found: dict[str, list[Serve]] = defaultdict(list)
        for route in self._routes:
            for prefix in self._prefixes(route.router):
                path = normal(_plain(f"{prefix}/{route.path}"), served=True)
                for method in route.methods if path else ():
                    serve = Serve(
                        method=method,  # type: ignore[arg-type]
                        path=path or "", framework=route.router.framework,
                        registration=route.place, handler=route.handler, models=[],
                    )  # fmt: skip
                    if serve not in found[route.place.path]:
                        found[route.place.path].append(serve)
        return found

    def _prefixes(self, router: _Router) -> list[str]:
        return [f"{start}/{router.prefix}" for start in self._starts(self._same_key(router.key))]

    def _starts(self, key: str) -> list[str]:
        """Where a router is mounted. Each one is worked out once."""
        if key not in self._known:
            self._known[key] = [""]  # seen again below itself
            found = [start for parent in self._mounts.get(key, ())
                     for start in self._prefixes(parent)]  # fmt: skip
            self._known[key] = list(dict.fromkeys(found))[:MAX_PREFIXES] or [""]
        return self._known[key]

    def _mount(self, inner: _Router, outer: _Router) -> None:
        if inner.key != outer.key and outer not in self._mounts[inner.key]:
            self._mounts[inner.key].append(outer)

    def _same_key(self, key: str) -> str:
        while key in self._equal:
            key = self._equal[key]
        return key

    def _same(self, one: _Router, other: _Router) -> None:
        """Two names for one router, or a name for a group of it."""
        if other.prefix.strip("/"):
            self._mount(one, other)
            return
        first, second = self._same_key(one.key), self._same_key(other.key)
        if first != second:
            self._equal[first] = second

    # --- names and types ----------------------------------------------------------------------

    def _folder(self, source: str) -> str | None:
        """The folder in this repository that an import path means."""
        for module, folder in self._modules:
            if source == module or source.startswith(module + "/"):
                return posixpath.normpath(posixpath.join(folder, source[len(module) + 1 :]))
        return None

    def _typed(self, node: Node | None, file: GoFile, key: str) -> _Value | None:
        """What a name of this type stands for. `key` is its identity if it is a router."""
        package, name = _type_name(node)
        if not name:
            return None
        if not package:
            return _Struct(file.folder, name) if (file.folder, name) in self._structs else None
        source = file.imports.get(package, "")
        if library := _library(source):
            return _Router(key, library[0]) if name in library[1] else None
        folder = self._folder(source)
        return _Struct(folder, name) if folder is not None else None

    def _take_in(
        self, env: _Env, function: Node, parameter: str, key: str, file: GoFile
    ) -> None:
        for name, kind in _parameters(function.child_by_field_name(parameter)):
            env.pop(name, None)
            if value := self._typed(kind, file, f"{key}({name})"):
                env[name] = value

    def _member(self, of: _Struct, name: str | None) -> _Value | None:
        """A field of a struct. Without a name, the router that is embedded in it."""
        known = self._structs.get((of.folder, of.name))
        body = known[1].child_by_field_name("type") if known else None
        if known is None or body is None or body.type != "struct_type":
            return None
        for declared in _each(body, "field_declaration"):
            names = [text(n) for n in declared.children_by_field_name("name")]
            kind = declared.child_by_field_name("type")
            if name in names or (not names and name in (None, _type_name(kind)[1])):
                own = name if name in names else _type_name(kind)[1]
                value = self._typed(kind, known[0], f"{of.folder}:{of.name}.{own}")
                if name is not None or isinstance(value, _Router):
                    return value
        return None

    def _function(self, call: Node, env: _Env, file: GoFile) -> list[_Function]:
        """Functions of this repository that a call may mean."""
        operand, name = _callee(call)
        if operand is None:
            found = self._functions.get((file.folder, name))
            return [found] if found and name not in env else []
        return self._named(operand, name, env, file)

    def _named(self, operand: Node, name: str, env: _Env, file: GoFile) -> list[_Function]:
        if operand.type == "identifier" and text(operand) not in env:
            source = file.imports.get(text(operand))
            if source is not None:
                folder = self._folder(source)
                found = self._functions.get((folder, name)) if folder is not None else None
                return [found] if found else []
        value = self._value(operand, env, file, 0)
        known = self._methods.get(name, [])
        if isinstance(value, _Struct):
            exact = [
                f for f in known
                if f.receiver == value.name and f.file.folder == value.folder
            ]  # fmt: skip
            if exact:
                return exact
        return [] if isinstance(value, _Router) else known

    # --- values -------------------------------------------------------------------------------

    def _value(self, node: Node | None, env: _Env, file: GoFile, depth: int) -> _Value | None:
        node = _bare(node)
        if node is None or depth > 20 or self._deep > 40:
            return None
        if node.id not in self._seen:
            # Without this, each call in `a.b().c().d()` would be worked out again for the next.
            self._deep += 1
            self._seen[node.id] = self._work_out(node, env, file, depth)
            self._deep -= 1
        return self._seen[node.id]

    def _work_out(self, node: Node, env: _Env, file: GoFile, depth: int) -> _Value | None:
        if node.type == "identifier":
            name = text(node)
            if name in env:
                return env[name]
            known = self._constants.get((file.folder, name))
            return self._value(known[1], {}, known[0], depth + 1) if known else None
        if node.type == "selector_expression":
            operand = node.child_by_field_name("operand")
            name = text(node.child_by_field_name("field"))
            if operand is not None and operand.type == "identifier" and text(operand) not in env:
                source = file.imports.get(text(operand), "")
                if source == "net/http" and name.startswith("Method"):
                    return name.removeprefix("Method").upper()
                folder = self._folder(source)
                known = self._constants.get((folder, name)) if folder is not None else None
                return self._value(known[1], {}, known[0], depth + 1) if known else None
            of = self._value(operand, env, file, depth + 1)
            if isinstance(of, _Router) and name == "RouterGroup":
                return of
            return self._member(of, name) if isinstance(of, _Struct) else None
        if node.type == "composite_literal":
            return self._typed(node.child_by_field_name("type"), file, f"{file.path}@{node.id}")
        if node.type == "call_expression":
            return self._called(node, env, file, depth)
        return self._text(node, env, file, depth)

    def _text(self, node: Node | None, env: _Env, file: GoFile, depth: int = 0) -> str | None:
        """A text. An unknown first part is left out, and a later one is `{}`."""
        node = _bare(node)
        if node is None or depth > 20:
            return None
        if (literal := _literal(node)) is not None:
            return literal
        if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
            left = self._text(node.child_by_field_name("left"), env, file, depth + 1)
            right = self._text(node.child_by_field_name("right"), env, file, depth + 1)
            if left is None and right is None:
                return None
            return (left or "") + ("{}" if right is None else right)
        if node.type == "call_expression":
            operand, name = _callee(node)
            args = _arguments(node)
            if text(operand) != "fmt" or name != "Sprintf" or not args:
                return None
            parts = re.split(r"%[sdvq]", self._text(args[0], env, file, depth + 1) or "")
            found = parts[0]
            for number, part in enumerate(parts[1:], 1):
                given = args[number] if number < len(args) else None
                known = self._text(given, env, file, depth + 1)
                found += ("{}" if found else "") if known is None else known
                found += part
            return found or None
        if node.type in ("identifier", "selector_expression"):
            value = self._value(node, env, file, depth + 1)
            return value if isinstance(value, str) else None
        return None

    def _called(self, call: Node, env: _Env, file: GoFile, depth: int) -> _Value | None:
        operand, name = _callee(call)
        args = _arguments(call)
        if operand is not None and operand.type == "identifier" and text(operand) not in env:
            library = _library(file.imports.get(text(operand), ""))
            if library:
                if name in library[2]:
                    return _Router(f"{file.path}@{call.start_byte}", library[0])
                return None
        if name == "Subrouter":
            return self._subrouter(operand, env, file)
        router = self._router(operand, env, file, depth + 1)
        if router:
            if name in _SAME_ROUTER:
                return router
            if name in ("Group", "Route") and args:
                start = self._text(args[0], env, file) or ""
                return _Router(router.key, router.framework, f"{router.prefix}/{start}")
            return None
        if known := self._text(call, env, file, depth + 1):
            return known
        functions = self._function(call, env, file)
        for function in functions if len(functions) == 1 else []:
            result = function.node.child_by_field_name("result")
            kinds = [k for _, k in _parameters(result)] if (
                result is not None and result.type == "parameter_list"
            ) else [result]  # fmt: skip
            key = f"{function.key}()"
            value = self._typed(kinds[0], function.file, key) if kinds else None
            if value:
                return value
            if key in self._results:
                # `logged(mux)` is the router that it is given.
                given = (self._router(arg, env, file, depth + 1) for arg in args)
                return next((r for r in given if r), _Router(key, "net/http"))
        return None

    def _subrouter(self, node: Node | None, env: _Env, file: GoFile) -> _Router | None:
        """`r.PathPrefix("/v1").Subrouter()`"""
        prefix = ""
        for _ in range(8):
            if router := self._router(node, env, file):
                return _Router(router.key, router.framework, f"{router.prefix}/{prefix}")
            if node is None or node.type != "call_expression":
                return None
            operand, name = _callee(node)
            args = _arguments(node)
            if name in ("PathPrefix", "Path") and args:
                prefix = f"{self._text(args[0], env, file) or ''}/{prefix}"
            node = operand
        return None

    def _router(
        self, node: Node | None, env: _Env, file: GoFile, depth: int = 0
    ) -> _Router | None:
        value = self._value(node, env, file, depth) if node is not None else None
        if isinstance(value, _Struct):
            value = self._member(value, None)
        return value if isinstance(value, _Router) else None

    def _wrapped(self, node: Node, env: _Env, file: GoFile) -> tuple[_Router, bool] | None:
        """The router in `logged(http.StripPrefix("/v1", mux))`, and if a prefix is removed."""
        stripped = False
        for _ in range(10):
            router = self._router(node, env, file)
            if router:
                return router, stripped
            bare = _bare(node)
            if bare is None or bare.type != "call_expression":
                return None
            stripped = stripped or _callee(bare)[1] == "StripPrefix"
            inner = [a for a in _arguments(bare) if a.type in (
                "identifier", "selector_expression", "call_expression", "unary_expression")]
            if not inner:
                return None
            node = next((a for a in inner if self._router(a, env, file)), inner[-1])
        return None

    # --- statements ---------------------------------------------------------------------------

    def _walk(self, node: Node | None, env: _Env, file: GoFile, scope: str, depth: int) -> None:
        if node is None:
            return
        if depth > MAX_DEPTH:
            file.partial = True
            return
        kind = node.type
        self._seen.clear()
        if kind == "func_literal":
            inside = dict(env)
            key = f"{file.path}@{node.start_byte}"
            self._take_in(inside, node, "parameters", key, file)
            self._walk(node.child_by_field_name("body"), inside, file, key, depth + 1)
            return
        if kind in _PLAIN_BLOCKS:
            env = dict(env)
        if kind == "call_expression":
            self._call(node, env, file)
        for child in node.named_children:
            self._walk(child, env, file, scope, depth + 1)
        self._seen.clear()
        if kind in ("short_var_declaration", "assignment_statement"):
            self._assign(_pairs(node, "left", "right"), env, file, node)
        elif kind == "var_spec":
            self._assign(_pairs(node, "name", "value"), env, file, node)
            if node.child_by_field_name("value") is None:
                for name in node.children_by_field_name("name"):
                    key = f"{scope}.{text(name)}"
                    if value := self._typed(node.child_by_field_name("type"), file, key):
                        env[text(name)] = value
        elif kind == "composite_literal":
            self._fields(node, env, file)
        elif kind == "return_statement" and node.named_children:
            self._returned(node.named_children[0], env, file, scope)

    def _assign(self, pairs: dict[str, Node], env: _Env, file: GoFile, node: Node) -> None:
        for name, expr in pairs.items():
            value = self._value(expr, env, file, 0)
            if "." not in name:
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = value
                continue
            left = node.child_by_field_name("left")
            for target in left.named_children if left else []:
                if text(target) == name:
                    self._put(self._value(target, env, file, 0), value)

    def _put(self, held: _Value | None, given: _Value | None) -> None:
        """A struct field is the router that is put in it."""
        if isinstance(held, _Struct):
            held = self._member(held, None)
        if isinstance(held, _Router) and isinstance(given, _Router):
            self._same(held, given)

    def _fields(self, node: Node, env: _Env, file: GoFile) -> None:
        """`&Server{router: r}`"""
        of = self._typed(node.child_by_field_name("type"), file, "")
        body = node.child_by_field_name("body")
        if not isinstance(of, _Struct) or body is None:
            return
        for element in _each(body, "keyed_element"):
            key, value = element.child_by_field_name("key"), element.child_by_field_name("value")
            if key is not None and value is not None and value.named_children:
                given = self._value(value.named_children[0], env, file, 0)
                if isinstance(given, _Router):
                    self._put(self._member(of, text(key)), given)

    def _returned(self, node: Node, env: _Env, file: GoFile, scope: str) -> None:
        first = next(iter(node.named_children), None) if node.type == "expression_list" else node
        wrapped = self._wrapped(first, env, file) if first is not None else None
        if wrapped is None:
            return
        self._results.add(f"{scope}()")
        self._same(_Router(f"{scope}()", wrapped[0].framework), wrapped[0])

    # --- calls --------------------------------------------------------------------------------

    def _call(self, call: Node, env: _Env, file: GoFile) -> None:
        if call.id in self._read:
            return
        operand, name = _callee(call)
        args = _arguments(call)
        for function in self._function(call, env, file)[:MAX_PREFIXES]:
            for (held, kind), arg in zip(
                _parameters(function.node.child_by_field_name("parameters")), args, strict=False
            ):
                inner = self._typed(kind, function.file, f"{function.key}({held})")
                outer = self._router(arg, env, file)
                if isinstance(inner, _Router) and outer:
                    self._mount(inner, outer)
        if operand is None:
            return
        default = (
            operand.type == "identifier" and text(operand) not in env
            and file.imports.get(text(operand)) == "net/http" and name in ("Handle", "HandleFunc")
        )  # fmt: skip
        router = _Router("default", "net/http") if default else self._router(operand, env, file)
        if router is None:
            self._gorilla(call, env, file)
        elif router.framework == "net/http":
            self._standard(call, router, name, args, env, file)
        elif name in ("Mount", "Use") and len(args) > 1:
            self._mounted(router, args[0], args[1], env, file)
        elif name in ("Route", "Group") and args and self._closure(router, args, env, file):
            return
        elif router.framework == "gorilla":
            self._gorilla(call, env, file)
        else:
            self._register(call, router, name, args, env, file)

    def _closure(self, router: _Router, args: list[Node], env: _Env, file: GoFile) -> bool:
        """`r.Route("/users", func(r chi.Router) { … })`"""
        inside = args[-1]
        given = self._text(args[0], env, file) or "" if len(args) > 1 else ""
        group = _Router(router.key, router.framework, f"{router.prefix}/{given}")
        if inside.type == "func_literal":
            parameters = _parameters(inside.child_by_field_name("parameters"))
            key = f"{file.path}@{inside.start_byte}"
            held = [self._typed(kind, file, f"{key}({name})") for name, kind in parameters[:1]]
        else:
            held = []
            operand, name = None, text(inside)
            if inside.type == "selector_expression":
                operand = inside.child_by_field_name("operand")
                name = text(inside.child_by_field_name("field"))
            known = self._functions.get((file.folder, name))
            functions = (
                self._named(operand, name, env, file) if operand is not None
                else [known] if known else []
            )  # fmt: skip
            for function in functions[:1]:
                for held_name, kind in _parameters(
                    function.node.child_by_field_name("parameters")
                )[:1]:
                    held = [self._typed(kind, function.file, f"{function.key}({held_name})")]
        for inner in held:
            if isinstance(inner, _Router):
                self._mount(inner, group)
                return True
        return False

    def _mounted(
        self, router: _Router, path: Node, inside: Node, env: _Env, file: GoFile
    ) -> None:
        start, inner = self._text(path, env, file), self._wrapped(inside, env, file)
        if start is not None and inner:
            start = start.removesuffix("*")
            self._mount(
                inner[0], _Router(router.key, router.framework, f"{router.prefix}/{start}")
            )

    def _standard(
        self, call: Node, router: _Router, name: str, args: list[Node], env: _Env, file: GoFile
    ) -> None:
        """`mux.HandleFunc("POST /users/{id}", …)`"""
        if name not in ("Handle", "HandleFunc") or len(args) < 2:
            return
        pattern = self._text(args[0], env, file)
        if not pattern:
            return
        method, _, path = pattern.rpartition(" ")
        path = path[path.find("/") :]  # a pattern may start with a host
        inner = self._wrapped(args[1], env, file) if name == "Handle" else None
        if inner:
            # Without StripPrefix, the routes inside say the whole path.
            start = path if inner[1] else ""
            self._mount(inner[0], _Router(router.key, "net/http", f"{router.prefix}/{start}"))
            return
        if path.endswith("/") and path != "/":
            path += "{rest...}"  # answers everything below it
        self._add(call, router, (method.strip() or None,), path, args[-1], env, file)

    def _register(
        self, call: Node, router: _Router, name: str, args: list[Node], env: _Env, file: GoFile
    ) -> None:
        methods: tuple[str | None, ...]
        if len(args) < 2:
            return
        if name in _VERBS:
            methods, path = (_VERBS[name],), args[0]
        elif name in _ANY or (router.framework == "chi" and name in ("Handle", "HandleFunc")):
            methods, path = (None,), args[0]
        elif name in _WITH_METHOD:
            methods, path = (self._text(args[0], env, file),), args[1]
        elif name == "Match":
            listed = args[0].child_by_field_name("body")
            methods = tuple(self._text(c.named_children[0], env, file)
                            for c in (listed.named_children if listed else []) if c.named_children)
            path = args[1]
        else:
            return
        known = self._text(path, env, file)
        if known is not None:
            # Echo takes middleware after the handler, and the others before it.
            at = args.index(path) + 1
            handler = args[at] if router.framework == "echo" and at < len(args) else args[-1]
            self._add(call, router, methods, known, handler, env, file)

    def _gorilla(self, call: Node, env: _Env, file: GoFile) -> None:
        """`r.HandleFunc("/users", list).Methods("GET")`, in any order."""
        chain: list[tuple[str, list[Node], Node]] = []
        current: Node | None = call
        router = None
        while current is not None and current.type == "call_expression" and len(chain) < 12:
            operand, name = _callee(current)
            chain.append((name, _arguments(current), current))
            router = self._router(operand, env, file)
            if router:
                break
            current = operand
        if router is None or router.framework != "gorilla":
            return
        path, rest, methods, handler = "", False, [], None
        for name, args, _ in reversed(chain):
            if name in ("HandleFunc", "Handle", "Path", "PathPrefix") and args:
                known = self._text(args[0], env, file)
                if known is None:
                    return
                path += "/" + known
                rest = name == "PathPrefix"
            if name == "Methods":
                methods = [self._text(a, env, file) for a in args]
            if name in ("HandleFunc", "Handle", "Handler", "HandlerFunc") and args:
                handler = args[-1]
        if handler is None:
            return
        self._read.update(node.id for _, _, node in chain)
        inner = self._wrapped(handler, env, file)
        if inner and rest:
            start = path if inner[1] else ""
            self._mount(inner[0], _Router(router.key, "gorilla", f"{router.prefix}/{start}"))
            return
        path += "/{rest...}" if rest else ""
        self._add(call, router, tuple(methods) or (None,), path, handler, env, file)

    def _add(
        self, call: Node, router: _Router, methods: tuple[str | None, ...], path: str,
        handler: Node, env: _Env, file: GoFile,
    ) -> None:  # fmt: skip
        known = tuple(m.upper() if m and m.upper() in METHODS else None for m in methods)
        place = self._handler(handler, env, file, 0)
        self._routes.append(_Route(router, known, path, _place(file, call), place))

    def _handler(self, node: Node | None, env: _Env, file: GoFile, depth: int) -> Place | None:
        """The function that answers, also inside `auth(list(service))`."""
        node = _bare(node)
        if node is None or depth > 10:
            return None
        if node.type == "func_literal":
            return _place(file, node)
        found: list[_Function] = []
        if node.type == "identifier":
            known = self._functions.get((file.folder, text(node)))
            found = [known] if known else []
        elif node.type == "selector_expression":
            operand = node.child_by_field_name("operand")
            if operand is not None:
                found = self._named(operand, text(node.child_by_field_name("field")), env, file)
        elif node.type == "call_expression":
            for arg in reversed(_arguments(node)):
                if place := self._handler(arg, env, file, depth + 1):
                    return place
            found = self._function(node, env, file)
        return found[0].place if len(found) == 1 else None


def _library(source: str) -> tuple[str, set[str], set[str]] | None:
    return _LIBRARIES.get(_VERSION.sub("", source))
