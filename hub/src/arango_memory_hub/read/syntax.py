"""The parts of a source file that matter for finding routes and calls, the same for every
language. `python.py` and `typescript.py` produce it; `evaluate.py` and `routes.py` use it."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field


class Expr:
    """An expression. Anything not modelled is `None`."""

    __slots__ = ()


@dataclass(eq=False, slots=True)
class Lit(Expr):
    text: str


@dataclass(eq=False, slots=True)
class Join(Expr):
    """Text put together from parts, or lists added together."""

    parts: list[Expr | None]


@dataclass(eq=False, slots=True)
class Env(Expr):
    """An environment variable."""

    name: str
    default: Expr | None = None


@dataclass(eq=False, slots=True)
class Name(Expr):
    id: str


@dataclass(eq=False, slots=True)
class Attr(Expr):
    of: Expr | None
    name: str


@dataclass(eq=False, slots=True)
class Item(Expr):
    of: Expr | None
    key: Expr | None


@dataclass(eq=False, slots=True)
class Call(Expr):
    func: Expr | None
    args: list[Expr | None]
    named: dict[str, Expr | None]
    line: int
    end: int
    type_names: tuple[str, ...] = ()  # `create<Client>()`


@dataclass(eq=False, slots=True)
class Obj(Expr):
    fields: list[tuple[str, Expr | None]]
    spread: list[Expr | None]
    line: int


@dataclass(eq=False, slots=True)
class Seq(Expr):
    items: list[Expr | None]


@dataclass(eq=False, slots=True)
class Spread(Expr):
    """`*others` inside a list."""

    of: Expr | None


@dataclass(eq=False, slots=True)
class Passed(Expr):
    """An argument somewhere in `*args, **kwargs`, which the function passes on."""

    name: str


@dataclass(eq=False, slots=True)
class Either(Expr):
    """One of several, decided when the program runs."""

    options: list[Expr | None]


@dataclass(eq=False, slots=True)
class Func(Expr):
    """A function written in place. `name` is its key in `Module.functions`."""

    name: str


@dataclass(eq=False, slots=True)
class Param:
    name: str
    default: Expr | None = None
    type_names: tuple[str, ...] = ()
    # Names taken out of an object parameter: `({ path, method = "GET" }) => …`
    fields: dict[str, tuple[str, Expr | None]] = field(default_factory=dict)
    injected: bool = False  # filled by the framework, not by the request


@dataclass(eq=False, slots=True)
class Function:
    name: str  # dotted, with the functions and classes around it
    scope: str  # the function around it, or "" for the module
    cls: str | None
    params: list[Param]
    line: int
    end: int
    decorators: list[Expr | None] = field(default_factory=list)
    returns: list[Expr | None] = field(default_factory=list)
    return_types: tuple[str, ...] = ()


@dataclass(eq=False, slots=True)
class Class:
    name: str
    bases: list[Expr | None]
    line: int
    end: int
    decorators: list[Expr | None] = field(default_factory=list)
    # Attribute → where it is set and to what, from the class body and from `self.x = …`.
    attributes: dict[str, list[tuple[str, Expr | None]]] = field(default_factory=dict)
    types: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(eq=False, slots=True)
class Module:
    path: str
    language: str  # "python" or "typescript"
    # Local name → (module, name in it). "*" is the module itself, "default" its default export.
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)
    star_imports: list[str] = field(default_factory=list)
    functions: dict[str, Function] = field(default_factory=dict)
    classes: dict[str, Class] = field(default_factory=dict)
    # (function, name) → everything assigned to that name there.
    names: dict[tuple[str, str], list[Expr | None]] = field(default_factory=dict)
    # TypeScript: (function, name) → names in the declared type of that variable, and type alias →
    # names in it. `typeof x` is kept as "typeof x".
    declared: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)
    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Exported name → expression, for the forms that are not plain definitions.
    exports: dict[str, Expr | None] = field(default_factory=dict)
    exported: set[str] = field(default_factory=set)
    calls: list[tuple[str, Call]] = field(default_factory=list)
    objects: list[tuple[str, Obj]] = field(default_factory=list)
    partial: bool = False

    def scopes(self, scope: str) -> Iterator[str]:
        """The function itself, the ones around it, and the module."""
        while scope:
            yield scope
            function = self.functions.get(scope)
            scope = function.scope if function else ""
        yield ""


# Code nested deeper than this is generated or hostile. What is below is left out.
MAX_DEPTH = 150
