"""TypeScript and JavaScript source → `syntax.Module`."""

from __future__ import annotations

from functools import lru_cache

import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from .python import text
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
)

_FUNCTIONS = {
    "arrow_function", "function_expression", "function_declaration", "generator_function",
    "generator_function_declaration", "method_definition", "function",
}  # fmt: skip
_CLASSES = {"class_declaration", "abstract_class_declaration", "class"}
_THROUGH = {
    "parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression",
    "await_expression", "type_assertion",
}  # fmt: skip
_ENVIRON = {"process.env", "import.meta.env", "Deno.env", "Bun.env"}


@lru_cache(maxsize=2)
def _language(plain_ts: bool) -> Language:
    # The TSX grammar reads JavaScript too, but not `<T>value`, which only .ts files may have.
    module = tree_sitter_typescript
    return Language(module.language_typescript() if plain_ts else module.language_tsx())


def read_typescript(path: str, data: bytes) -> Module:
    plain = path.endswith((".ts", ".mts", ".cts"))
    root = Parser(_language(plain)).parse(data).root_node
    reader = _Reader(Module(path, "typescript", partial=root.has_error))
    reader.walk(root, "", 0)
    return reader.module


class _Reader:
    def __init__(self, module: Module) -> None:
        self.module = module
        self._seen: dict[int, Expr | None] = {}
        self._named: dict[int, str] = {}  # function node → the name it is assigned to
        self._done: set[int] = set()
        self._unnamed = 0

    # --- statements ---------------------------------------------------------------------------

    def walk(self, node: Node, scope: str, depth: int) -> None:
        if depth > MAX_DEPTH:
            self.module.partial = True
            return
        for child in node.named_children:
            self.visit(child, scope, depth + 1)

    def visit(self, node: Node, scope: str, depth: int) -> None:
        kind = node.type
        if kind in _FUNCTIONS:
            self._function(node, scope, None, [], depth)
            return
        if kind in _CLASSES:
            self._class(node, scope, [], depth)
            return
        if kind == "import_statement":
            self._import(node)
            return
        if kind == "export_statement":
            self._export(node, scope, depth)
            return
        if kind == "variable_declarator":
            self._declare(node, scope)
            if names := _type_references(node.child_by_field_name("type")):
                self.module.declared[scope, text(node.child_by_field_name("name"))] = names
        elif kind == "type_alias_declaration":
            self.module.aliases[text(node.child_by_field_name("name"))] = _type_references(
                node.child_by_field_name("value")
            )
        elif kind in ("assignment_expression", "augmented_assignment_expression"):
            self._assign(node, scope)
        elif kind == "return_statement":
            function = self.module.functions.get(scope)
            if function and node.named_children:
                function.returns.append(self.expr(node.named_children[0], scope))
        elif kind in ("call_expression", "new_expression"):
            call = self.expr(node, scope)
            if isinstance(call, Call):
                self.module.calls.append((scope, call))
        elif kind == "object":
            found = self.expr(node, scope)
            if isinstance(found, Obj):
                self.module.objects.append((scope, found))
        self.walk(node, scope, depth)

    def _name_function(self, node: Node | None, name: str) -> None:
        if node is not None and node.type in _FUNCTIONS:
            self._named.setdefault(node.id, name)

    def _function(
        self,
        node: Node,
        scope: str,
        cls: str | None,
        decorators: list[Expr | None],
        depth: int,
    ) -> str:
        own = text(node.child_by_field_name("name")) or self._named.get(node.id)
        if own is None:
            self._unnamed += 1
            own = f"<function {self._unnamed}>"
        around = cls or scope
        name = own if own.startswith(around + ".") else (around + "." if around else "") + own
        self._named[node.id] = name
        if node.id in self._done:
            return name
        self._done.add(node.id)
        outer = self.module.functions.get(scope)
        function = Function(
            name, scope, cls or (outer.cls if outer else None), self._params(node, scope),
            node.start_point[0] + 1, node.end_point[0] + 1, decorators,
        )  # fmt: skip
        self.module.functions[name] = function
        if parameters := node.child_by_field_name("parameters"):
            self.walk(parameters, name, depth + 1)
        if body := node.child_by_field_name("body"):
            if body.type == "statement_block":
                self.walk(body, name, depth + 1)
            else:
                function.returns.append(self.expr(body, name, 0))
                self.visit(body, name, depth + 1)
        return name

    def _params(self, node: Node, scope: str) -> list[Param]:
        if single := node.child_by_field_name("parameter"):
            return [Param(text(single))]
        parameters = node.child_by_field_name("parameters")
        found: list[Param] = []
        for child in parameters.named_children if parameters else []:
            pattern = child.child_by_field_name("pattern")
            if pattern is None:
                continue
            param = Param(
                text(pattern), self._field(child, "value", scope),
                _type_names(child.child_by_field_name("type")),
            )  # fmt: skip
            if pattern.type == "object_pattern":
                param.name = f"<object {len(found)}>"
                param.fields = self._taken_apart(pattern, scope)
            found.append(param)
        return found

    def _taken_apart(self, pattern: Node, scope: str) -> dict[str, tuple[str, Expr | None]]:
        """`{ a, b: c = 2 }` → c comes from b, with a default."""
        fields: dict[str, tuple[str, Expr | None]] = {}
        for child in pattern.named_children:
            if child.type == "shorthand_property_identifier_pattern":
                fields[text(child)] = (text(child), None)
            elif child.type == "object_assignment_pattern":
                name = text(child.child_by_field_name("left"))
                fields[name] = (name, self._field(child, "right", scope))
            elif child.type == "pair_pattern":
                key, value = child.child_by_field_name("key"), child.child_by_field_name("value")
                default = None
                if value is not None and value.type == "assignment_pattern":
                    default = self._field(value, "right", scope)
                    value = value.child_by_field_name("left")
                if value is not None and value.type == "identifier":
                    fields[text(value)] = (text(key), default)
        return fields

    def _class(
        self, node: Node, scope: str, decorators: list[Expr | None], depth: int
    ) -> str:
        own = text(node.child_by_field_name("name")) or self._named.get(node.id, "<class>")
        name = (scope + "." if scope else "") + own
        for child in node.named_children:
            if child.type == "decorator":
                decorators = [*decorators, self.expr(child.named_children[0], scope)]
        bases: list[Expr | None] = []
        for child in node.named_children:
            if child.type == "class_heritage":
                for clause in child.named_children:
                    value = clause.child_by_field_name("value")
                    if clause.type == "extends_clause" and value:
                        bases.append(self.expr(value, scope))
        cls = Class(name, bases, node.start_point[0] + 1, node.end_point[0] + 1, decorators)
        self.module.classes[name] = cls
        waiting: list[Expr | None] = []
        body = node.child_by_field_name("body")
        for child in body.named_children if body else []:
            if child.type == "decorator":
                waiting.append(self.expr(child.named_children[0], scope))
                continue
            if child.type == "method_definition":
                method = self._function(child, scope, name, waiting, depth + 1)
                if text(child.child_by_field_name("name")) == "constructor":
                    self._constructor_fields(child, cls, method)
            elif child.type in ("public_field_definition", "field_definition"):
                field_name = text(child.child_by_field_name("name"))
                cls.types[field_name] = _type_names(child.child_by_field_name("type"))
                value = child.child_by_field_name("value")
                if value is not None:
                    self._name_function(value, f"{name}.{field_name}")
                    if value.type in _FUNCTIONS:
                        self._function(value, scope, name, waiting, depth + 1)
                    else:
                        cls.attributes.setdefault(field_name, []).append(
                            (scope, self.expr(value, scope))
                        )
                        self.visit(value, scope, depth + 1)
            waiting = []
        return name

    def _constructor_fields(self, node: Node, cls: Class, method: str) -> None:
        """`constructor(private readonly http: HttpService)` also declares a field."""
        parameters = node.child_by_field_name("parameters")
        for child in parameters.named_children if parameters else []:
            pattern = child.child_by_field_name("pattern")
            modifiers = {c.type for c in child.children}
            if pattern and modifiers & {"accessibility_modifier", "readonly"}:
                name = text(pattern)
                cls.types[name] = _type_names(child.child_by_field_name("type"))
                cls.attributes.setdefault(name, []).append((method, Name(name)))

    def _import(self, node: Node) -> None:
        source = _string_text(node.child_by_field_name("source"))
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        for child in clause.named_children if clause else []:
            if child.type == "identifier":
                self.module.imports[text(child)] = (source, "default")
            elif child.type == "namespace_import":
                self.module.imports[text(child.named_children[0])] = (source, "*")
            elif child.type == "named_imports":
                for item in child.named_children:
                    name = text(item.child_by_field_name("name"))
                    alias = text(item.child_by_field_name("alias")) or name
                    self.module.imports[alias] = (source, name)

    def _export(self, node: Node, scope: str, depth: int) -> None:
        source = _string_text(node.child_by_field_name("source"))
        is_default = any(c.type == "default" for c in node.children)
        declaration = node.child_by_field_name("declaration")
        value = node.child_by_field_name("value")
        decorators = [
            self.expr(c.named_children[0], scope) for c in node.named_children
            if c.type == "decorator"
        ]  # fmt: skip
        if declaration:
            before = set(self.module.functions) | set(self.module.classes)
            if declaration.type in _CLASSES:
                name = self._class(declaration, scope, decorators, depth)
                self.module.exported.add(name)
            elif declaration.type in _FUNCTIONS:
                name = self._function(declaration, scope, None, [], depth)
                self.module.exported.add(name)
            else:
                self.visit(declaration, scope, depth)
                names = [
                    text(c.child_by_field_name("name"))
                    for c in declaration.named_children
                    if c.type == "variable_declarator"
                ]
                self.module.exported.update(names)
                name = ""
            if is_default:
                new = [n for n in (name, *self.module.functions) if n and n not in before]
                if new:
                    self.module.exports["default"] = Name(new[0])
        elif value:
            self._name_function(value, "default")
            self.module.exports["default"] = self.expr(value, scope)
            self.visit(value, scope, depth + 1)
        elif source:
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            if clause is None:
                self.module.star_imports.append(source)
            for item in clause.named_children if clause else []:
                name = text(item.child_by_field_name("name"))
                alias = text(item.child_by_field_name("alias")) or name
                hidden = f"<from {source}>.{name}"
                self.module.imports[hidden] = (source, name)
                self.module.exports[alias] = Name(hidden)
        else:
            clause = next((c for c in node.named_children if c.type == "export_clause"), None)
            for item in clause.named_children if clause else []:
                name = text(item.child_by_field_name("name"))
                alias = text(item.child_by_field_name("alias")) or name
                self.module.exports[alias] = Name(name)

    def _bind(self, scope: str, name: str, value: Expr | None) -> None:
        self.module.names.setdefault((scope, name), []).append(value)

    def _declare(self, node: Node, scope: str) -> None:
        target, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        if target is None or value is None:
            return
        if target.type == "identifier":
            self._name_function(value, text(target))
            self._bind(scope, text(target), self.expr(value, scope))
        elif target.type == "object_pattern":
            whole = self.expr(value, scope)
            for name, (key, default) in self._taken_apart(target, scope).items():
                part: Expr = Attr(whole, key)
                self._bind(scope, name, Either([part, default]) if default else part)

    def _assign(self, node: Node, scope: str) -> None:
        target, value = node.child_by_field_name("left"), node.child_by_field_name("right")
        if target is None or value is None:
            return
        name = text(target)
        if node.type == "augmented_assignment_expression":
            known = self.module.names.get((scope, name))
            if known and text(node.child_by_field_name("operator")) == "+=":
                known[-1] = Join([known[-1], self.expr(value, scope)])
            return
        if target.type == "identifier":
            self._name_function(value, name)
            self._bind(scope, name, self.expr(value, scope))
        elif name == "module.exports":
            self._name_function(value, "default")
            self.module.exports["default"] = self.expr(value, scope)
        elif name.startswith(("exports.", "module.exports.")):
            self.module.exports[name.rsplit(".", 1)[-1]] = self.expr(value, scope)
        elif name.startswith("this.") and name.count(".") == 1:
            function = self.module.functions.get(scope)
            if function and function.cls:
                field_name = name.removeprefix("this.")
                attributes = self.module.classes[function.cls].attributes
                attributes.setdefault(field_name, []).append((scope, self.expr(value, scope)))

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
        if kind in ("identifier", "shorthand_property_identifier", "undefined"):
            return Name(text(node))
        if kind == "this":
            return Name("this")
        if kind == "string":
            return Lit(_string_text(node))
        if kind == "template_string":
            parts: list[Expr | None] = []
            for child in node.named_children:
                if child.type == "template_substitution":
                    inner = child.named_children
                    parts.append(self.expr(inner[0], scope, depth) if inner else None)
                else:
                    parts.append(Lit(text(child)))
            if all(isinstance(part, Lit) for part in parts):
                return Lit("".join(part.text for part in parts if isinstance(part, Lit)))
            return Join(parts)
        if kind == "regex":
            return Lit(text(node))
        if kind in _THROUGH and node.named_children:
            inside = node.named_children[-1 if kind == "type_assertion" else 0]
            return self.expr(inside, scope, depth)
        if kind == "member_expression":
            of = node.child_by_field_name("object")
            name = text(node.child_by_field_name("property"))
            if text(of) in _ENVIRON:
                return Env(name)
            return Attr(self.expr(of, scope, depth) if of else None, name)
        if kind == "subscript_expression":
            key = self._field(node, "index", scope, depth)
            of = node.child_by_field_name("object")
            if text(of) in _ENVIRON:
                return Env(key.text) if isinstance(key, Lit) else None
            if isinstance(key, Lit):
                return Attr(self.expr(of, scope, depth) if of else None, key.text)
            return Item(self.expr(of, scope, depth) if of else None, key)
        if kind in ("call_expression", "new_expression"):
            return self._call(node, scope, depth)
        if kind == "binary_expression":
            return self._binary(node, scope, depth)
        if kind == "ternary_expression":
            return Either(
                [self._field(node, side, scope, depth) for side in ("consequence", "alternative")]
            )
        if kind == "array":
            return Seq([self.expr(c, scope, depth) for c in node.named_children])
        if kind == "object":
            return self._object(node, scope, depth)
        if kind in _FUNCTIONS:
            return Func(self._function(node, scope, None, [], depth))
        return None

    def _binary(self, node: Node, scope: str, depth: int) -> Expr | None:
        operator = text(node.child_by_field_name("operator"))
        sides = [self._field(node, side, scope, depth) for side in ("left", "right")]
        if operator == "+":
            return Join(sides)
        if operator == "&&":
            return sides[1]
        if operator in ("||", "??"):
            first = sides[0]
            if isinstance(first, Env) and first.default is None:
                return Env(first.name, sides[1])
            return Either(sides)
        return None

    def _object(self, node: Node, scope: str, depth: int) -> Obj:
        fields: list[tuple[str, Expr | None]] = []
        spread = []
        for child in node.named_children:
            if child.type == "pair":
                key = child.child_by_field_name("key")
                value = self._field(child, "value", scope, depth)
                if key is not None and key.type != "computed_property_name":
                    name = _string_text(key) if key.type == "string" else text(key)
                    fields.append((name, value))
            elif child.type == "shorthand_property_identifier":
                fields.append((text(child), Name(text(child))))
            elif child.type == "spread_element" and child.named_children:
                spread.append(self.expr(child.named_children[0], scope, depth))
            elif child.type == "method_definition":
                fields.append(
                    (text(child.child_by_field_name("name")),
                     Func(self._function(child, scope, None, [], depth)))
                )  # fmt: skip
        return Obj(fields, spread, node.start_point[0] + 1)

    def _call(self, node: Node, scope: str, depth: int) -> Call:
        function = node.child_by_field_name("function") or node.child_by_field_name("constructor")
        arguments = node.child_by_field_name("arguments")
        args = []
        if arguments and arguments.type == "arguments":
            args = [
                self.expr(c, scope, depth) for c in arguments.named_children if c.type != "comment"
            ]
        return Call(
            self.expr(function, scope, depth) if function else None,
            args, {}, node.start_point[0] + 1, node.end_point[0] + 1,
            _type_references(node.child_by_field_name("type_arguments")),
        )  # fmt: skip


def _string_text(node: Node | None) -> str:
    return "".join(text(c) for c in node.named_children) if node else ""


def _type_references(annotation: Node | None) -> tuple[str, ...]:
    """Every type named in an annotation. `typeof users` is kept as "typeof users"."""
    found: list[str] = []
    waiting = [annotation] if annotation else []
    while waiting and len(found) < 12:
        current = waiting.pop(0)
        if current.type in ("type_identifier", "type_query"):
            found.append(text(current))
        else:
            waiting.extend(current.named_children)
    return tuple(found)


def _type_names(annotation: Node | None) -> tuple[str, ...]:
    found: list[str] = []
    waiting = [annotation] if annotation else []
    while waiting:
        current = waiting.pop()
        if current.type in ("type_identifier", "nested_type_identifier"):
            found.append(text(current))
        else:
            waiting.extend(current.named_children)
    return tuple(found[:8])
