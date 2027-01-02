"""Finds the HTTP routes that the code answers, and gateway rules in settings files."""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from ..facts import Place, Rewrite, Serve
from .evaluate import (
    ClassValue,
    Context,
    External,
    FunctionValue,
    Hole,
    Instance,
    Items,
    Made,
    ModuleValue,
    Parameter,
    Project,
    Record,
    Text,
    Texts,
    Value,
    function_key,
)
from .parse import mapping, strings
from .paths import METHODS, PARAMETER, from_regex, normal
from .syntax import Attr, Call, Class, Expr, Function, Lit, Module, Name, Obj, Seq

_VERBS = {m.lower(): m for m in METHODS}
_ROUTERS = {
    "FastAPI": "fastapi", "APIRouter": "fastapi",
    "Flask": "flask", "Blueprint": "flask", "Quart": "flask", "APIFlask": "flask",
}  # fmt: skip
# Libraries whose `Api` and `Namespace` hold routes written as classes.
_RESTFUL = {"flask_restx", "flask_restful", "flask_restplus"}
_EXPRESS = {"express", "express.Router", "express.default", "express.express"}
_APP_NAME = re.compile(r"(^|_)(app|application|router|server|api|blueprint|bp)$|(App|Router)$")
_NEXT_FILE = re.compile(r"^(?:src/)?(?:app/(.*?)/?route|pages/(api(?:/.*)?))\.[cm]?[jt]sx?$")
MAX_PREFIXES = 20


@dataclass(frozen=True, slots=True)
class _Route:
    router: str
    methods: tuple[str | None, ...]
    path: str
    framework: str
    place: Place
    handler: Place | None
    models: tuple[Place, ...]


class RouteFinder:
    def __init__(self, project: Project, next_folders: Iterable[str] = ()) -> None:
        self._project = project
        self._next = sorted(next_folders, key=len, reverse=True)
        self._own: dict[str, str] = {}  # router → its own prefix
        self._mounts: dict[str, list[tuple[str, str, bool]]] = defaultdict(list)
        self._routes: list[_Route] = []
        self._parts: set[str] = set()  # Django lists that other lists take in
        self.found: dict[str, list[Serve]] = defaultdict(list)

    def run(self) -> dict[str, list[Serve]]:
        for module in self._project.modules.values():
            for function in list(module.functions.values()):
                for decorator in function.decorators:
                    self._decorated(module, function, decorator)
            for cls in module.classes.values() if module.language == "python" else ():
                for decorator in cls.decorators:
                    self._class_decorated(module, cls, decorator)
            for scope, call in module.calls:
                self._registered(call, Context(module, scope))
            self._next_file(module)
        self._nest()
        self._django()
        for route in self._routes:
            for prefix in self._prefixes(route.router, ()):
                self._add(route, prefix)
        return self.found

    def _add(self, route: _Route, prefix: str) -> None:
        path = normal(f"{prefix}/{route.path}", served=True)
        if path is None:
            return
        for method in route.methods:
            serve = Serve(
                method=method,  # type: ignore[arg-type]
                path=path, framework=route.framework, registration=route.place,
                handler=route.handler, models=list(route.models),
            )  # fmt: skip
            if serve not in self.found[route.place.path]:
                self.found[route.place.path].append(serve)

    # --- routers ------------------------------------------------------------------------------

    def _router(self, value: Value | None) -> tuple[str, str] | None:
        """The identity and framework of a router or application."""
        by, call, where = "", None, None
        if isinstance(value, Made):
            by, call, where = value.by, value.call, value.context
        elif isinstance(value, Instance):  # a subclass of a router
            by, call, where = (
                self._project.library_base(value) or "", value.call, value.made_in
            )  # fmt: skip
        if call and where:
            framework = _ROUTERS.get(by.rsplit(".", 1)[-1])
            if framework is None and by in _EXPRESS:
                framework = "express"
            key = f"{where.module.path}@{id(call)}"
            library, _, kind = by.partition(".")
            if library in _RESTFUL and kind in ("Api", "Namespace"):
                framework = "flask"
                if key not in self._own:
                    self._restful(key, kind, call, where)
            if framework is None:
                return None
            if key not in self._own:
                given = call.named.get("prefix") or call.named.get("url_prefix")
                self._own[key] = self._path(given, where) or ""
            return key, framework
        if isinstance(value, Parameter) and not value.field:
            types = next((p.type_names for p in value.function.params if p.name == value.name), ())
            kinds = [_ROUTERS[t] for t in (n.rsplit(".", 1)[-1] for n in types) if t in _ROUTERS]
            is_script = value.context.module.language == "typescript"
            if kinds or _APP_NAME.search(value.name):
                framework = kinds[0] if kinds else ("express" if is_script else "fastapi")
                # The same router as the one passed in, wherever this function is called.
                owner = function_key(FunctionValue(value.function, value.context))
                return f"{owner}({value.name})", framework
        return None

    def _restful(self, key: str, kind: str, call: Call, where: Context) -> None:
        """`Api(app, prefix="/v1")` and `Namespace("users", path="/people")`"""
        args, named = call.args, call.named
        if kind == "Namespace":
            given = named.get("path") or (args[2] if len(args) > 2 else None)
            name = args[0] if args else named.get("name")
            self._own[key] = self._path(given, where) or f"/{self._path(name, where) or ''}"
            return
        self._own[key] = self._path(named.get("prefix"), where) or ""
        parent = self._router(self._project.value(args[0] if args else named.get("app"), where))
        if parent and parent[0] != key:
            self._mounts[key].append((parent[0], "", False))

    def _prefixes(self, router: str, above: tuple[str, ...]) -> list[str]:
        own = self._own.get(router, "")
        mounts = self._mounts.get(router)
        if not mounts or router in above:
            return [own]
        found = []
        for parent, prefix, replaces in mounts:
            for start in self._prefixes(parent, (*above, router)):
                found.append(f"{start}/{prefix}" + ("" if replaces else f"/{own}"))
        return list(dict.fromkeys(found))[:MAX_PREFIXES]

    def _path(self, expr: Expr | None, context: Context) -> str | None:
        """A path with defaults filled in. None if it is not known."""
        options = self._project.texts(expr, context) if expr is not None else None
        if not options or (len(options[0]) == 1 and not _is_known(options[0])):
            return None
        return "".join(
            part if isinstance(part, str) else (part.default or ("{}" if n else ""))
            for n, part in enumerate(options[0])
        )

    def _paths(self, expr: Expr | None, context: Context) -> list[str]:
        if isinstance(expr, Seq):
            return [path for item in expr.items for path in self._paths(item, context)]
        path = self._path(expr, context)
        return [] if path is None else [path]

    def _names(self, expr: Expr | None, context: Context) -> tuple[str | None, ...]:
        value = self._project.value(expr, context)
        found: list[str | None] = []
        for item, where in value.items if isinstance(value, Items) else ():
            options = self._project.texts(item, where) or ()
            name = options[0][0] if options and options[0] else None
            if isinstance(name, str) and name.upper() in METHODS:
                found.append(name.upper())
        return tuple(found) or (None,)

    # --- FastAPI, Flask, Express ----------------------------------------------------------------

    def _decorated(self, module: Module, function: Function, decorator: Expr | None) -> None:
        if not isinstance(decorator, Call) or not isinstance(decorator.func, Attr):
            return
        verb = decorator.func.name
        if verb not in _VERBS and verb not in ("route", "api_route"):
            return
        context = Context(module, function.scope)
        router = self._router(self._project.value(decorator.func.of, context))
        if router is None or module.language != "python":
            return
        if verb in _VERBS:
            methods: tuple[str | None, ...] = (_VERBS[verb],)
        else:
            given = decorator.named.get("methods")
            methods = self._names(given, context) if given else ("GET",)
        expr = (
            decorator.args[0] if decorator.args
            else decorator.named.get("path") or decorator.named.get("rule")
        )  # fmt: skip
        inside = FunctionValue(function, context)
        for path in self._paths(expr, context):
            self._routes.append(
                _Route(
                    router[0], methods, path, router[1],
                    Place(path=module.path, start=decorator.line, end=decorator.end),
                    _place(inside), self._models(inside, decorator, context),
                )
            )  # fmt: skip

    def _class_decorated(self, module: Module, cls: Class, decorator: Expr | None) -> None:
        """`@users.route("/<int:id>", "/me")` on a class with a method for each verb."""
        if not isinstance(decorator, Call) or _last_name(decorator.func) != "route":
            return
        context = Context(module, cls.name.rpartition(".")[0])
        router = (
            self._router(self._project.value(decorator.func.of, context))
            if isinstance(decorator.func, Attr) else None
        )  # fmt: skip
        if router:
            self._class_route(
                router, ClassValue(cls, context), decorator.args, decorator, context
            )

    def _class_route(
        self, router: tuple[str, str], view: ClassValue, paths: Sequence[Expr | None],
        call: Call, context: Context,
    ) -> None:  # fmt: skip
        methods = tuple(dict.fromkeys(self._class_methods(view, 0))) or (None,)
        for path in (p for expr in paths for p in self._paths(expr, context)):
            self._routes.append(
                _Route(
                    router[0], methods, path, router[1],
                    Place(path=context.module.path, start=call.line, end=call.end),
                    _place(view), (),
                )
            )  # fmt: skip

    def _registered(self, call: Call, context: Context) -> None:
        target = self._project.value(call.func, context)
        if isinstance(target, FunctionValue):
            self._passed_on(call, target, context)
        if not isinstance(call.func, Attr):
            return
        verb = call.func.name
        router = self._router(self._project.value(call.func.of, context))
        if router is None:
            self._chained(call, context)
            return
        key, framework = router
        args, named = call.args, call.named
        if verb in ("include_router", "register_blueprint", "mount") and (args or named):
            child = args[1 if verb == "mount" else 0] if len(args) > (verb == "mount") else None
            inner = self._router(self._project.value(child, context))
            given = named.get("prefix") or named.get("url_prefix")
            if verb == "mount":
                given = args[0]
            if inner and inner[0] != key:
                prefix = self._path(given, context) or ""
                replaces = verb == "register_blueprint" and given is not None
                self._mounts[inner[0]].append((key, prefix, replaces))
        elif verb == "add_namespace" and args:
            inner = self._router(self._project.value(args[0], context))
            given = args[1] if len(args) > 1 else named.get("path")
            if inner and inner[0] != key:
                prefix = self._path(given, context) or ""
                self._mounts[inner[0]].append((key, prefix, bool(prefix)))
        elif verb == "init_app" and args and framework == "flask":
            outer = self._router(self._project.value(args[0], context))
            if outer and outer[0] != key:
                self._mounts[key].append((outer[0], "", False))
        elif verb == "add_resource" and args:
            resource = self._project.value(args[0], context)
            if isinstance(resource, ClassValue):
                self._class_route(router, resource, args[1:], call, context)
        elif verb == "use" and framework == "express":
            paths = self._paths(args[0], context) if args else []
            for arg in args[1:] if paths else args:
                inner = self._router(self._project.value(arg, context))
                for prefix in paths or [""]:
                    if inner and inner[0] != key:
                        self._mounts[inner[0]].append((key, prefix, False))
        elif verb in ("add_api_route", "add_url_rule"):
            handler = named.get("endpoint") if verb == "add_api_route" else named.get("view_func")
            position = 1 if verb == "add_api_route" else 2
            handler = args[position] if len(args) > position else handler
            expr = args[0] if args else named.get("path") or named.get("rule")
            methods = self._names(named["methods"], context) if "methods" in named else None
            value = self._project.value(handler, context)
            if methods is None:
                methods = self._view_methods(handler, context) or ("GET",)
            self._route(key, methods, expr, framework, call, value, context)
        elif framework == "express" and (verb in _VERBS or verb == "all") and len(args) > 1:
            self._route(
                key, (_VERBS.get(verb),), args[0], framework, call,
                self._project.value(args[-1], context), context,
            )  # fmt: skip

    def _chained(self, call: Call, context: Context) -> None:
        """`router.route("/users").get(list).post(create)`"""
        assert isinstance(call.func, Attr)
        verb, inner = call.func.name, call.func.of
        if verb not in _VERBS and verb != "all":
            return
        while isinstance(inner, Call) and isinstance(inner.func, Attr):
            if inner.func.name == "route":
                router = self._router(self._project.value(inner.func.of, context))
                if router and router[1] == "express" and inner.args and call.args:
                    self._route(
                        router[0], (_VERBS.get(verb),), inner.args[0], "express", call,
                        self._project.value(call.args[-1], context), context,
                    )  # fmt: skip
                return
            inner = inner.func.of

    def _route(
        self, router: str, methods: tuple[str | None, ...], expr: Expr | None, framework: str,
        call: Call, handler: Value | None, context: Context,
    ) -> None:  # fmt: skip
        for path in self._paths(expr, context):
            if re.search(r"[\\^]", PARAMETER.sub("", path)):
                continue  # a regular expression
            # `line` is where a chained call starts, so the last line says more.
            place = Place(path=context.module.path, start=call.line, end=call.end)
            models: tuple[Place, ...] = ()
            if isinstance(handler, FunctionValue):
                models = self._models(handler, call, context)
            self._routes.append(
                _Route(router, methods, path, framework, place, _place(handler), models)
            )

    def _passed_on(self, call: Call, target: FunctionValue, context: Context) -> None:
        """`register_routes(app)`: the parameter stands for the router passed in."""
        params = target.function.params
        for index, param in enumerate(params):
            arg = call.args[index] if index < len(call.args) else call.named.get(param.name)
            if arg is None:
                continue
            inside = Context(target.context.module, target.function.name)
            inner = self._router(Parameter(target.function, target.context, param.name))
            outer = self._router(self._project.value(arg, context))
            if inner and outer and inner[0] != outer[0] and inside.module:
                self._mounts[inner[0]].append((outer[0], "", False))

    def _models(
        self, handler: FunctionValue, registration: Call, context: Context
    ) -> tuple[Place, ...]:
        """Request and response classes of this repository that the route uses."""
        names = [n for p in handler.function.params if not p.injected
                 for n in p.type_names]
        names += handler.function.return_types
        inside = Context(handler.context.module, handler.function.scope)
        values = [self._project.value(_dotted(name), inside) for name in names]
        if "response_model" in registration.named:
            model = registration.named["response_model"]
            values.append(self._project.value(model, context))
        found = dict.fromkeys(
            Place(path=v.context.module.path, start=v.cls.line, end=v.cls.end)
            for v in values if isinstance(v, ClassValue)
        )  # fmt: skip
        return tuple(found)[:10]

    # --- Django -------------------------------------------------------------------------------

    def _django(self) -> None:
        tables = {
            m.path: m for m in self._project.modules.values()
            if m.language == "python" and ("", "urlpatterns") in m.names
        }  # fmt: skip
        included: set[str] = set()
        found: list[tuple[str, str, _Route]] = []
        inner: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for path, module in tables.items():
            value = self._project.value(Name("urlpatterns"), Context(module, ""))
            self._patterns(value, "", path, found, inner, included, 0)
        # A table that no other one includes is a starting point.
        def prefixes(path: str, above: tuple[str, ...]) -> list[str]:
            if path not in included:
                # A list that another one takes in (`[*user_urls, *team_urls]`) is read there.
                return [] if path in self._parts else [""]
            if path in above:
                return [""]
            return [
                start + prefix
                for parent, prefix in inner[path]
                for start in prefixes(parent, (*above, path))
            ][:MAX_PREFIXES]

        for path, prefix, route in found:
            for start in prefixes(path, ()):
                self._add(route, start + prefix)

    def _patterns(
        self, value: Value | None, prefix: str, table: str,
        found: list[tuple[str, str, _Route]], inner: dict[str, list[tuple[str, str]]],
        included: set[str], depth: int,
    ) -> None:  # fmt: skip
        if not isinstance(value, Items) or depth > 10:
            return
        for item, context in value.items:
            if context.module.path != table:
                self._parts.add(context.module.path)
            if not isinstance(item, Call) or len(item.args) < 2:
                continue
            target = self._project.value(item.func, context)
            kind = target.name.rsplit(".", 1)[-1] if isinstance(target, External) else ""
            pattern = self._path(item.args[0], context)
            if kind in ("re_path", "url") and pattern is not None:
                pattern = from_regex(pattern)
            if kind not in ("path", "re_path", "url") or pattern is None:
                continue
            view = item.args[1]
            if isinstance(view, Call) and _last_name(view.func) == "include" and view.args:
                what = view.args[0]
                if isinstance(what, Seq) and what.items and not isinstance(what.items[0], Call):
                    what = what.items[0]  # include((patterns, "app"))
                if isinstance(what, Attr) and what.name == "urls":
                    self._rest_router(what.of, context, prefix + pattern, table, found)
                    continue
                other = self._project.value(what, context)
                if isinstance(what, Lit):
                    module = self._project.find_module(context.module.path, what.text)
                    other = ModuleValue(module) if module else None
                if isinstance(other, ModuleValue):
                    included.add(other.module.path)
                    inner[other.module.path].append((table, prefix + pattern))
                else:
                    self._patterns(
                        other, prefix + pattern, table, found, inner, included, depth + 1
                    )
                continue
            handler = self._project.value(
                view.func.of
                if isinstance(view, Call) and _last_name(view.func) == "as_view"
                and isinstance(view.func, Attr)
                else view,
                context,
            )  # fmt: skip
            place = Place(path=context.module.path, start=item.line, end=item.end)
            route = _Route(
                "", self._view_methods(view, context) or (None,), pattern, "django", place,
                _place(handler), (),
            )  # fmt: skip
            found.append((table, prefix, route))

    def _rest_router(
        self, router: Expr | None, context: Context, prefix: str, table: str,
        found: list[tuple[str, str, _Route]],
    ) -> None:  # fmt: skip
        """`router.register("users", UserViewSet)` in Django REST framework."""
        wanted = self._project.value(router, context)
        if not isinstance(wanted, Made):
            return
        module = wanted.context.module
        for scope, call in module.calls:
            if _last_name(call.func) != "register" or not isinstance(call.func, Attr):
                continue
            here = Context(module, scope)
            receiver = self._project.value(call.func.of, here)
            if not isinstance(receiver, Made) or receiver.call is not wanted.call or not call.args:
                continue
            name = self._path(call.args[0], here)
            view = self._project.value(call.args[1], here) if len(call.args) > 1 else None
            if name is None:
                continue
            place = Place(path=module.path, start=call.line, end=call.end)
            shapes: list[tuple[str, tuple[str | None, ...]]] = [
                (f"{name}/", ("GET", "POST")),
                (f"{name}/{{pk}}/", ("GET", "PUT", "PATCH", "DELETE")),
            ]
            if isinstance(view, ClassValue):
                bases = {_last_name(b) for b in view.cls.bases}
                if "ReadOnlyModelViewSet" in bases:
                    shapes = [(shapes[0][0], ("GET",)), (shapes[1][0], ("GET",))]
                elif "ModelViewSet" not in bases:
                    shapes = [(shape, (None,)) for shape, _ in shapes]
                shapes += self._actions(view, name)
            for shape, methods in shapes:
                route = _Route("", methods, shape, "django", place, _place(view), ())
                found.append((table, prefix, route))

    def _actions(
        self, view: ClassValue, name: str
    ) -> Iterator[tuple[str, tuple[str | None, ...]]]:
        for function in view.context.module.functions.values():
            if function.cls != view.cls.name:
                continue
            for decorator in function.decorators:
                if isinstance(decorator, Call) and _last_name(decorator.func) == "action":
                    own = function.name.rsplit(".", 1)[-1]
                    path = self._path(decorator.named.get("url_path"), view.context) or own
                    one = _last_name(decorator.named.get("detail")) != "False"
                    given = decorator.named.get("methods")
                    methods = self._names(given, view.context) if given else ("GET",)
                    yield f"{name}/{'{pk}/' if one else ''}{path}/", methods

    def _view_methods(self, view: Expr | None, context: Context) -> tuple[str | None, ...]:
        """Methods that a Django or Flask view answers, when it says so."""
        if isinstance(view, Call) and isinstance(view.func, Attr) and view.func.name == "as_view":
            # `as_view({"get": "list"})`, and `as_view(http_method_names=["get"])`
            if view.args and isinstance(view.args[0], Obj):
                return tuple(
                    _VERBS[key] for key, _ in view.args[0].fields if key in _VERBS
                )
            if "http_method_names" in view.named:
                return self._names(view.named["http_method_names"], context)
            cls = self._project.value(view.func.of, context)
            return tuple(dict.fromkeys(self._class_methods(cls, 0)))
        value = self._project.value(view, context)
        for decorator in value.function.decorators if isinstance(value, FunctionValue) else ():
            call = decorator if isinstance(decorator, Call) else None
            name = _last_name(call.func if call else decorator)
            if name in ("api_view", "require_http_methods") and call and call.args:
                return self._names(call.args[0], context)
            if name in ("require_GET", "require_safe"):
                return ("GET",)
            if name == "require_POST":
                return ("POST",)
        return ()

    def _class_methods(self, cls: Value | None, depth: int) -> Iterator[str]:
        """What a view class answers: its own methods, and the ones it inherits."""
        if isinstance(cls, External):
            last = cls.name.rsplit(".", 1)[-1]
            yield from (method for word, method in _GENERIC_VIEWS if word in last)
        if not isinstance(cls, ClassValue) or depth > 10:
            return
        for verb, method in _VERBS.items():
            if f"{cls.cls.name}.{verb}" in cls.context.module.functions:
                yield method
        for base in cls.cls.bases:
            yield from self._class_methods(self._project.value(base, cls.context), depth + 1)

    # --- NestJS -------------------------------------------------------------------------------

    def _nest(self) -> None:
        prefixes: dict[str, str] = {}
        for module in self._project.modules.values():
            for scope, call in module.calls:
                if _last_name(call.func) == "setGlobalPrefix" and call.args:
                    folder = posixpath.dirname(posixpath.dirname(module.path)) or "."
                    prefixes[folder] = self._path(call.args[0], Context(module, scope)) or ""
        for module in self._project.modules.values():
            context = Context(module, "")
            for cls in module.classes.values():
                for decorator in cls.decorators:
                    if isinstance(decorator, Call) and _last_name(decorator.func) == "Controller":
                        holders = [
                            f for f in prefixes if f == "." or module.path.startswith(f + "/")
                        ]
                        start = prefixes[max(holders, key=len)] if holders else ""
                        self._controller(cls.name, decorator, context, start)

    def _controller(self, name: str, decorator: Call, context: Context, start: str) -> None:
        given = decorator.args[0] if decorator.args else None
        value = self._project.value(given, context)
        if isinstance(value, Record):
            given = next((v for k, v in value.obj.fields if k == "path"), None)
        module = context.module
        for function in module.functions.values():
            if function.cls != name:
                continue
            for mark in function.decorators:
                verb = _last_name(mark.func) if isinstance(mark, Call) else ""
                if not isinstance(mark, Call) or (verb.lower() not in _VERBS and verb != "All"):
                    continue
                handler = FunctionValue(function, context)
                place = Place(path=module.path, start=mark.line, end=mark.end)
                models = self._models(handler, mark, context)
                methods = (_VERBS.get(verb.lower()),)
                for top in self._paths(given, context) or [""]:
                    for path in self._paths(mark.args[0], context) if mark.args else [""]:
                        route = _Route(
                            "", methods, f"{top}/{path}", "nestjs", place, _place(handler), models
                        )
                        self._add(route, start)

    # --- Next.js ------------------------------------------------------------------------------

    def _next_file(self, module: Module) -> None:
        folder = next((f for f in self._next if f == "." or module.path.startswith(f + "/")), None)
        if folder is None or module.language != "typescript":
            return
        inside = module.path if folder == "." else module.path[len(folder) + 1 :]
        match = _NEXT_FILE.match(inside)
        if not match:
            return
        if match[2] is not None:
            path = re.sub(r"/index$", "", match[2])
            handlers: list[tuple[str | None, str]] = [(None, "default")]
        else:
            path = "/".join(
                s for s in match[1].split("/") if not re.match(r"^(\(.*\)|@.*)$", s)
            )
            exported = module.exported | set(module.exports)
            handlers = [(method, method) for method in METHODS if method in exported]
        base = self._next_base(folder)
        for method, name in handlers:
            handler = self._project.exported(module, name, 1)
            place = _place(handler) or Place(path=module.path, start=1, end=1)
            self._add(_Route("", (method,), path, "nextjs", place, place, ()), base)

    def _next_base(self, folder: str) -> str:
        for module in _settings(self._project, folder, "next.config"):
            for scope, obj in module.objects:
                for key, value in obj.fields:
                    if key == "basePath":
                        return self._path(value, Context(module, scope)) or ""
        return ""


_GENERIC_VIEWS = (
    ("List", "GET"), ("Retrieve", "GET"), ("Create", "POST"), ("Update", "PUT"),
    ("Update", "PATCH"), ("Destroy", "DELETE"),
)  # fmt: skip


def _is_known(text: Text) -> bool:
    return any(isinstance(part, str) or part.default for part in text)


def _last_name(expr: Expr | None) -> str:
    if isinstance(expr, Call):
        return _last_name(expr.func)
    if isinstance(expr, Name):
        return expr.id
    return expr.name if isinstance(expr, Attr) else ""


def _dotted(name: str) -> Expr:
    first, *rest = name.split(".")
    expr: Expr = Name(first)
    for part in rest:
        expr = Attr(expr, part)
    return expr


def _place(value: Value | None) -> Place | None:
    if isinstance(value, FunctionValue):
        function = value.function
        return Place(path=value.context.module.path, start=function.line, end=function.end)
    if isinstance(value, ClassValue):
        return Place(path=value.context.module.path, start=value.cls.line, end=value.cls.end)
    return None


# --- OpenAPI --------------------------------------------------------------------------------------


def read_openapi(path: str, document: Any, text: str) -> list[Serve]:
    """Routes that an OpenAPI or Swagger file describes."""
    top = mapping(document)
    paths = mapping(top.get("paths"))
    if not paths or not ({"openapi", "swagger"} & set(top)):
        return []
    prefix = top.get("basePath") if isinstance(top.get("basePath"), str) else ""
    servers = top.get("servers")
    if isinstance(servers, list) and servers:
        url = mapping(servers[0]).get("url")
        if isinstance(url, str) and "{" not in url:
            prefix = re.sub(r"^\w+://[^/]*", "", url)
    lines: dict[str, int] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if match := re.match(r"""^\s*["']?(/[^"'\s]*)["']?\s*:""", line):
            lines.setdefault(match[1], number)
    found = []
    for route, operations in paths.items():
        full = normal(f"{prefix}/{route}", served=True)
        if full is None:
            continue
        place = Place(path=path, start=lines.get(route, 1), end=lines.get(route, 1))
        for verb in mapping(operations):
            if verb in _VERBS:
                found.append(
                    Serve(
                        method=_VERBS[verb],  # type: ignore[arg-type]
                        path=full, source="openapi", framework="openapi", registration=place,
                    )
                )  # fmt: skip
    return found


def openapi_hosts(document: Any) -> list[str]:
    top = mapping(document)
    servers = top.get("servers")
    urls = [mapping(s).get("url") for s in servers] if isinstance(servers, list) else []
    if isinstance(top.get("host"), str):
        urls.append(f"https://{top['host']}")
    found = {
        match[1].lower()
        for url in strings(urls)
        if (match := re.match(r"^https?://(?:[^/@]*@)?([\w.-]+)", url))
    }
    return sorted(found - {"localhost", "127.0.0.1", "0.0.0.0", "example.com", "api.example.com"})


# --- gateway rules --------------------------------------------------------------------------------


def _settings(project: Project, folder: str, stem: str) -> list[Module]:
    return [
        m for m in project.modules.values()
        if (posixpath.dirname(m.path) or ".") == folder
        and PurePosixPath(m.path).name.startswith(stem + ".")
    ]  # fmt: skip


def _rule(match: str, base: Sequence[str], path: str, line: int) -> Rewrite | None:
    """Next.js writes the rest of a path as `:path*`, Vite means it without saying so."""
    rest = re.compile(r":\w+\*|\(\.\*\)|\$1|\*+")
    left = normal(rest.sub("{*}", match), served=True)
    right = normal(rest.sub("{*}", path), served=True)
    if left is None or right is None:
        return None
    return Rewrite(
        match=left.replace("{*}", "*"), base=list(base), path=right.replace("{*}", "*"), line=line
    )


def _target(text: Text) -> tuple[list[str], str] | None:
    """The server and path that a rule points to."""
    base: list[str] = []
    parts = list(text)
    path = ""
    if parts and isinstance(parts[0], Hole):
        hole = parts.pop(0)
        assert isinstance(hole, Hole)
        base.append(f"{'env' if hole.kind == 'env' else 'name'}:{hole.name}")
        path = hole.default
    path += "".join(part if isinstance(part, str) else "{}" for part in parts)
    if match := re.match(r"^\w+://(?:[^/@]*@)?([^/]+)(.*)$", path):
        base.append("host:" + match[1].lower())
        path = match[2]
    return (base, path or "/") if base else None


def find_rewrites(project: Project) -> dict[str, list[Rewrite]]:
    found: dict[str, list[Rewrite]] = defaultdict(list)
    for module in project.modules.values():
        name = PurePosixPath(module.path).name
        if name.startswith("next.config."):
            for scope, obj in module.objects:
                fields = dict(obj.fields)
                if not {"source", "destination"} <= set(fields) or "permanent" in fields:
                    continue
                context = Context(module, scope)
                source = project.texts(fields["source"], context) or ()
                for option in project.texts(fields["destination"], context) or ():
                    target = _target(option)
                    if target and source and isinstance(source[0][0], str):
                        rule = _rule(source[0][0], *target, obj.line)
                        found[module.path] += [rule] if rule else []
        elif name.startswith("vite.config."):
            for scope, obj in module.objects:
                context = Context(module, scope)
                proxy = project.value(dict(obj.fields).get("proxy"), context)
                if isinstance(proxy, Record):
                    found[module.path] += _vite_rules(project, proxy)
    return found


def _vite_rules(project: Project, proxy: Record) -> Iterator[Rewrite]:
    for match, expr in proxy.obj.fields:
        value = project.value(expr, proxy.context)
        strips = ""
        if isinstance(value, Record):
            for key, rewrite in value.obj.fields:
                if key == "rewrite":
                    strips = _stripped(project, rewrite, proxy.context)
            value = project.field(value, "target")
        if not isinstance(value, Texts) or not match.startswith("/"):
            continue
        target = _target(value.options[0])
        if target:
            kept = match.removeprefix(strips) if strips else match
            path = f"{target[1].rstrip('/')}/{kept.strip('/')}/*"
            if rule := _rule(match.rstrip("/") + "/*", target[0], path, proxy.obj.line):
                yield rule


def _stripped(project: Project, rewrite: Expr | None, context: Context) -> str:
    """The prefix that `(path) => path.replace(/^\\/api/, "")` removes."""
    value = project.value(rewrite, context)
    for expr in value.function.returns if isinstance(value, FunctionValue) else ():
        if isinstance(expr, Call) and _last_name(expr.func) == "replace" and len(expr.args) == 2:
            pattern, by = expr.args
            if isinstance(pattern, Lit) and isinstance(by, Lit) and by.text in ("", "/"):
                plain = from_regex(pattern.text.strip("/").replace("\\/", "/"))
                return plain or ""
    return ""


def hosting_rewrites(document: Any) -> list[Rewrite]:
    """Rules in `vercel.json`."""
    found = []
    rules = mapping(document).get("rewrites")
    for rule in map(mapping, rules if isinstance(rules, list) else []):
        pair = strings([rule.get("source"), rule.get("destination")])
        target = _target((pair[1],)) if len(pair) == 2 else None
        if target and (made := _rule(pair[0], *target, 1)):
            found.append(made)
    return found
