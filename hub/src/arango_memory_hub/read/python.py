"""Python source → `syntax.Module`."""

from __future__ import annotations

from functools import lru_cache

import tree_sitter_python
from tree_sitter import Language, Node, Parser

from .syntax import (
    MAX_DEPTH,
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
    Param,
    Seq,
    Spread,
)


@lru_cache(maxsize=1)
def _language() -> Language:
    return Language(tree_sitter_python.language())


def text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node else ""


def read_python(path: str, data: bytes) -> Module:
    root = Parser(_language()).parse(data).root_node
    reader = _Reader(Module(path, "python", partial=root.has_error))
    reader.block(root, "", None, 0)
    return reader.module


class _Reader:
    def __init__(self, module: Module) -> None:
        self.module = module
        self._seen: dict[int, Expr | None] = {}
        self._lambdas = 0

    # --- statements ---------------------------------------------------------------------------

    def block(self, node: Node, scope: str, cls: str | None, depth: int) -> None:
        if depth > MAX_DEPTH:
            self.module.partial = True
            return
        for child in node.named_children:
            self.statement(child, scope, cls, depth)

    def statement(self, node: Node, scope: str, cls: str | None, depth: int) -> None:
        kind = node.type
        if kind == "function_definition":
            self._function(node, scope, cls, [], depth)
        elif kind == "class_definition":
            self._class(node, scope, [], depth)
        elif kind == "decorated_definition":
            decorators = []
            for child in node.named_children:
                if child.type == "decorator":
                    decorators.append(self.expr(child.named_children[0], scope))
                    self.block(child, scope, None, depth + 1)
            inner = node.child_by_field_name("definition")
            if inner and inner.type == "function_definition":
                self._function(inner, scope, cls, decorators, depth)
            elif inner:
                self._class(inner, scope, decorators, depth)
        elif kind in ("import_statement", "import_from_statement"):
            self._import(node)
        elif kind == "assignment":
            self._assign(node, scope, cls)
            self.block(node, scope, None, depth + 1)
        elif kind == "augmented_assignment":
            self._extend(node, scope)
            self.block(node, scope, None, depth + 1)
        elif kind == "named_expression":
            name = text(node.child_by_field_name("name"))
            self._bind(scope, name, self._field(node, "value", scope))
            self.block(node, scope, None, depth + 1)
        elif kind == "as_pattern" and node.named_child_count == 2:
            value, alias = node.named_children
            self._bind(scope, text(alias), self.expr(value, scope))
            self.block(value, scope, None, depth + 1)
            if value.type == "call":
                self._record(value, scope)
        elif kind == "return_statement":
            if scope in self.module.functions and node.named_children:
                returned = self.expr(node.named_children[0], scope)
                self.module.functions[scope].returns.append(returned)
            self.block(node, scope, None, depth + 1)
        elif kind == "lambda":
            self.expr(node, scope)
        else:
            if kind == "call":
                self._record(node, scope)
            # `cls` survives `if` and `try` inside a class body, but not expressions.
            keep = cls if kind.endswith(("_statement", "_clause", "block")) else None
            self.block(node, scope, keep, depth + 1)

    def _record(self, node: Node, scope: str) -> None:
        call = self.expr(node, scope)
        if isinstance(call, Call):
            self.module.calls.append((scope, call))

    def _function(
        self,
        node: Node,
        scope: str,
        cls: str | None,
        decorators: list[Expr | None],
        depth: int,
    ) -> None:
        around = cls or scope
        name = (around + "." if around else "") + text(node.child_by_field_name("name"))
        params = self._params(node.child_by_field_name("parameters"), scope)
        self.module.functions[name] = Function(
            name, scope, cls or self._class_of(scope), params,
            node.start_point[0] + 1, node.end_point[0] + 1, decorators,
            return_types=_type_names(node, "return_type"),
        )  # fmt: skip
        body = node.child_by_field_name("body")
        for part in (node.child_by_field_name("parameters"), body):
            if part:
                self.block(part, name, None, depth + 1)

    def _class_of(self, scope: str) -> str | None:
        function = self.module.functions.get(scope)
        return function.cls if function else None

    def _params(self, node: Node | None, scope: str) -> list[Param]:
        params = []
        for child in node.named_children if node else []:
            if child.type == "identifier":
                params.append(Param(text(child)))
            elif child.type in ("typed_parameter", "typed_default_parameter", "default_parameter"):
                name = child.child_by_field_name("name") or child.named_children[0]
                if name.type != "identifier":
                    continue  # *args and **kwargs
                default = self._field(child, "value", scope)
                injected = b"Depends(" in (child.text or b"")
                params.append(Param(text(name), default, _type_names(child), injected=injected))
        return params

    def _class(
        self, node: Node, scope: str, decorators: list[Expr | None], depth: int
    ) -> None:
        name = (scope + "." if scope else "") + text(node.child_by_field_name("name"))
        above = node.child_by_field_name("superclasses")
        bases = [
            self.expr(child, scope)
            for child in (above.named_children if above else [])
            if child.type != "keyword_argument"
        ]
        self.module.classes[name] = Class(
            name, bases, node.start_point[0] + 1, node.end_point[0] + 1, decorators
        )
        if body := node.child_by_field_name("body"):
            self.block(body, scope, name, depth + 1)

    def _import(self, node: Node) -> None:
        imports = self.module.imports
        if node.type == "import_statement":
            for child in node.children_by_field_name("name"):
                if child.type == "aliased_import":
                    module = text(child.child_by_field_name("name"))
                    imports[text(child.child_by_field_name("alias"))] = (module, "*")
                else:
                    top = text(child).split(".")[0]
                    imports.setdefault(top, (top, "*"))
            return
        source = text(node.child_by_field_name("module_name"))
        if any(child.type == "wildcard_import" for child in node.named_children):
            self.module.star_imports.append(source)
        for child in node.children_by_field_name("name"):
            if child.type == "aliased_import":
                name = text(child.child_by_field_name("name"))
                imports[text(child.child_by_field_name("alias"))] = (source, name)
            else:
                imports[text(child)] = (source, text(child))

    def _bind(self, scope: str, name: str, value: Expr | None) -> None:
        self.module.names.setdefault((scope, name), []).append(value)

    def _assign(self, node: Node, scope: str, cls: str | None) -> None:
        target, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if target is None:
            return
        value = self.expr(right, scope) if right else None
        if target.type == "identifier":
            if cls:
                owner = self.module.classes[cls]
                owner.types[text(target)] = _type_names(node)
                if right:
                    owner.attributes.setdefault(text(target), []).append((scope, value))
            elif right:
                self._bind(scope, text(target), value)
        elif target.type == "attribute" and text(target.child_by_field_name("object")) == "self":
            if owner_name := self._class_of(scope):
                name = text(target.child_by_field_name("attribute"))
                owner = self.module.classes[owner_name]
                owner.attributes.setdefault(name, []).append((scope, value))
                if node.child_by_field_name("type"):
                    owner.types[name] = _type_names(node)
        elif target.type in ("pattern_list", "tuple_pattern"):
            whole = any(c.type == "list_splat_pattern" for c in target.named_children)
            for n, child in enumerate(target.named_children):
                if child.type == "identifier":
                    part = None if whole or value is None else Item(value, Lit(str(n)))
                    self._bind(scope, text(child), part)

    def _extend(self, node: Node, scope: str) -> None:
        """`x += y`, for text and for lists."""
        target = node.child_by_field_name("left")
        if target is None or target.type != "identifier":
            return
        known = self.module.names.get((scope, text(target)))
        right = self._field(node, "right", scope)
        if known and text(node.child_by_field_name("operator")) == "+=":
            known[-1] = Join([known[-1], right])

    # --- expressions --------------------------------------------------------------------------

    def _field(self, node: Node, name: str, scope: str, depth: int = 0) -> Expr | None:
        child = node.child_by_field_name(name)
        return self.expr(child, scope, depth) if child else None

    def expr(self, node: Node, scope: str, depth: int = 0) -> Expr | None:
        if node.id not in self._seen:
            if depth > MAX_DEPTH:
                self.module.partial = True
                return None
            self._seen[node.id] = self._expr(node, scope, depth + 1)
        return self._seen[node.id]

    def _expr(self, node: Node, scope: str, depth: int) -> Expr | None:
        kind = node.type
        if kind == "identifier":
            return Name(text(node))
        if kind == "string":
            return self._string(node, scope, depth)
        if kind in ("concatenated_string", "binary_operator"):
            if kind == "binary_operator":
                operator = text(node.child_by_field_name("operator"))
                if operator == "%":
                    return self._percent(node, scope, depth)
                if operator != "+":
                    return None
            return Join([self.expr(c, scope, depth) for c in node.named_children])
        if kind == "attribute":
            return Attr(self._field(node, "object", scope, depth), _attribute(node))
        if kind == "subscript":
            key = self._field(node, "subscript", scope, depth)
            if _attribute_path(node.child_by_field_name("value")) in _ENVIRON:
                return Env(key.text) if isinstance(key, Lit) else None
            return Item(self._field(node, "value", scope, depth), key)
        if kind == "call":
            return self._call(node, scope, depth)
        if kind in ("await", "parenthesized_expression") and node.named_child_count:
            return self.expr(node.named_children[0], scope, depth)
        if kind == "boolean_operator":
            sides = [self._field(node, side, scope, depth) for side in ("left", "right")]
            if text(node.child_by_field_name("operator")) != "or":
                return sides[1]
            first = sides[0]
            if isinstance(first, Env) and first.default is None:
                return Env(first.name, sides[1])
            return Either(sides)
        if kind == "conditional_expression" and node.named_child_count == 3:
            yes, _, no = node.named_children
            return Either([self.expr(yes, scope, depth), self.expr(no, scope, depth)])
        if kind in ("list", "tuple", "set"):
            return Seq([
                Spread(self.expr(c.named_children[0], scope, depth))
                if c.type == "list_splat" and c.named_children
                else self.expr(c, scope, depth)
                for c in node.named_children if c.type != "comment"
            ])  # fmt: skip
        if kind == "dictionary":
            fields: list[tuple[str, Expr | None]] = []
            spread = []
            for child in node.named_children:
                if child.type == "pair":
                    key = self._field(child, "key", scope, depth)
                    if isinstance(key, Lit):
                        fields.append((key.text, self._field(child, "value", scope, depth)))
                elif child.type == "dictionary_splat":
                    spread.append(self.expr(child.named_children[0], scope, depth))
            return Obj(fields, spread, node.start_point[0] + 1)
        if kind == "lambda":
            self._lambdas += 1
            name = (scope + "." if scope else "") + f"<lambda {self._lambdas}>"
            params = self._params(node.child_by_field_name("parameters"), scope)
            function = Function(
                name, scope, self._class_of(scope), params,
                node.start_point[0] + 1, node.end_point[0] + 1,
            )  # fmt: skip
            self.module.functions[name] = function
            if body := node.child_by_field_name("body"):
                function.returns.append(self.expr(body, name, depth))
                self.statement(body, name, None, depth)
            return Func(name)
        return None

    def _string(self, node: Node, scope: str, depth: int) -> Expr:
        parts: list[Expr | None] = []
        for child in node.named_children:
            if child.type == "string_content":
                parts.append(Lit(text(child)))
            elif child.type == "interpolation":
                parts.append(self._field(child, "expression", scope, depth))
        if all(isinstance(part, Lit) for part in parts):
            return Lit("".join(part.text for part in parts if isinstance(part, Lit)))
        return Join(parts)

    def _percent(self, node: Node, scope: str, depth: int) -> Expr | None:
        """`"%s/users/%d" % (base, n)`"""
        left = self._field(node, "left", scope, depth)
        right = self._field(node, "right", scope, depth)
        if not isinstance(left, Lit):
            return None
        values = iter(right.items if isinstance(right, Seq) else [right])
        parts: list[Expr | None] = []
        for n, piece in enumerate(left.text.replace("%d", "%s").split("%s")):
            if n:
                parts.append(next(values, None))
            parts.append(Lit(piece))
        return Join(parts)

    def _call(self, node: Node, scope: str, depth: int) -> Expr | None:
        function = node.child_by_field_name("function")
        arguments = node.child_by_field_name("arguments")
        args: list[Expr | None] = []
        named: dict[str, Expr | None] = {}
        for child in arguments.named_children if arguments else []:
            if child.type == "keyword_argument":
                value = self._field(child, "value", scope, depth)
                named[text(child.child_by_field_name("name"))] = value
            elif child.type == "dictionary_splat":
                named["**"] = self.expr(child.named_children[0], scope, depth)
            elif child.type != "comment":
                args.append(self.expr(child, scope, depth))
        path = _attribute_path(function)
        if path in _GETENV and args and isinstance(args[0], Lit):
            return Env(args[0].text, args[1] if len(args) > 1 else named.get("default"))
        return Call(
            self.expr(function, scope, depth) if function else None,
            args, named, node.start_point[0] + 1, node.end_point[0] + 1,
        )  # fmt: skip


_ENVIRON = {"os.environ", "environ"}
_GETENV = {"os.environ.get", "environ.get", "os.getenv", "getenv"}


def _attribute(node: Node) -> str:
    return text(node.child_by_field_name("attribute"))


def _attribute_path(node: Node | None) -> str:
    return text(node) if node and node.type in ("identifier", "attribute") else ""


_BUILT_IN = {"Optional", "Annotated", "Union", "List", "Sequence", "None", "list", "str", "int",
             "bool", "float", "dict", "Any"}  # fmt: skip


def _type_names(node: Node, where: str = "type") -> tuple[str, ...]:
    """Names in an annotation: `list[Item] | None` gives `Item`."""
    annotation = node.child_by_field_name(where)
    found: list[str] = []
    waiting = [annotation] if annotation else []
    while waiting:
        current = waiting.pop()
        if current.type in ("identifier", "attribute"):
            if text(current) not in _BUILT_IN:
                found.append(text(current))
        elif current.type == "string":  # a forward reference
            found.append(text(current).strip("\"'"))
        elif current.type != "call":
            waiting.extend(current.named_children)
    return tuple(found[:8])
