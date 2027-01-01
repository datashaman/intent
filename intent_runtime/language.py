"""Parser and safe expression evaluator for Intent v0.1.

No source expression is evaluated as Python code.
"""
from __future__ import annotations

import ast
import io
import re
import tokenize
from dataclasses import dataclass, field
from typing import Any

State = dict[str, dict[str, dict[str, Any]]]
Scope = dict[str, tuple[str, str]]
NAME = r"[A-Za-z_]\w*"


class DomainError(ValueError):
    """Invalid specification, expression or state."""


class Rejected(DomainError):
    """A proposed state transition is illegal."""


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise DomainError(reason)


@dataclass(frozen=True)
class Field:
    kind: str
    nullable: bool = False
    values: tuple[str, ...] = ()


@dataclass(frozen=True)
class Effect:
    target: str
    operator: str
    expression: ast.expr


@dataclass
class Capability:
    name: str
    parameters: dict[str, str]
    requires: list[ast.expr] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    event: str = ""


@dataclass
class Domain:
    name: str
    entities: dict[str, dict[str, Field]] = field(default_factory=dict)
    capabilities: dict[str, Capability] = field(default_factory=dict)
    invariants: dict[str, ast.expr] = field(default_factory=dict)
    objectives: dict[str, ast.expr] = field(default_factory=dict)
    evaluations: dict[str, ast.expr] = field(default_factory=dict)

    @property
    def constants(self) -> set[str]:
        return {v for fields in self.entities.values() for f in fields.values()
                if f.kind == "enum" for v in f.values}


# Only these syntax nodes are accepted; the evaluator below handles each.
ALLOWED = (ast.Expression, ast.Constant, ast.Name, ast.Attribute, ast.Load,
           ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub,
           ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Compare, ast.Eq,
           ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.Call)


def expression(source: str) -> ast.expr:
    """Handle top-level infix implication, then parse a restricted grammar."""
    try:
        depth = 0
        seen_operand = False
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.string in ("(", "[", "{"):
                depth += 1
            elif token.string in (")", "]", "}"):
                depth -= 1
            elif (depth == 0 and seen_operand and token.type == tokenize.NAME
                  and token.string == "implies"):
                # Infix form only; a leading ``implies(a, b)`` is the call form.
                left = expression(source[:token.start[1]].strip())
                right = expression(source[token.end[1]:].strip())
                return ast.Call(func=ast.Name(id="implies", ctx=ast.Load()),
                                args=[left, right], keywords=[])
            seen_operand = True
        node = ast.parse(source, mode="eval")
    except (SyntaxError, tokenize.TokenError) as exc:
        raise DomainError(f"Invalid expression: {source}") from exc
    for item in ast.walk(node):
        require(isinstance(item, ALLOWED), f"Unsupported expression: {type(item).__name__}")
        if isinstance(item, ast.Call):
            require(isinstance(item.func, ast.Name) and not item.keywords and
                    item.func.id in {"forall", "exists", "sum_where", "implies"},
                    "Only DSL functions may be called")
        if isinstance(item, ast.Attribute):
            require(isinstance(item.value, ast.Name) and not item.attr.startswith("_"),
                    "Only entity fields may be accessed")
        if isinstance(item, ast.Constant):
            require(type(item.value) in (int, str, bool, type(None)), "Unsupported literal")
    return node.body


def parse_field(raw: str) -> Field:
    nullable = raw.endswith("?")
    base = raw[:-1] if nullable else raw
    if base in ("int", "str", "bool"):
        return Field(base, nullable)
    match = re.fullmatch(r"enum\((.+)\)", base)
    if match:
        values = tuple(v.strip() for v in match.group(1).split(","))
        require(all(re.fullmatch(NAME, v) for v in values) and len(set(values)) == len(values),
                f"Invalid enum: {raw}")
        require(not set(values) & {"true", "false", "null", "forall", "exists", "sum_where", "implies"},
                "Enum uses reserved constant")
        return Field("enum", nullable, values)
    match = re.fullmatch(rf"ref\(({NAME})\)", base)
    if match:
        return Field("ref", nullable, (match.group(1),))
    raise DomainError(f"Unknown field type: {raw}")


def parse_predicate(lines: list[tuple[int, str]], objective: bool = False) -> ast.expr:
    require(bool(lines), "Missing predicate")
    indent, head = lines[0]
    if objective:
        require(head.startswith("ensure "), "Objective requires ensure")
        head = head[7:].strip()
    match = re.fullmatch(rf"(forall|exists) ({NAME}) in ({NAME}):", head)
    if match:
        kind, alias, entity = match.groups()
        require(len(lines) > 1 and all(i > indent for i, _ in lines[1:]), "Missing quantifier body")
        inner = parse_predicate(lines[1:])
        binder = ast.Compare(left=ast.Name(id=alias, ctx=ast.Load()),
                             ops=[ast.In()], comparators=[ast.Name(id=entity, ctx=ast.Load())])
        return ast.Call(func=ast.Name(id=kind, ctx=ast.Load()),
                        args=[binder, inner], keywords=[])
    require(len(lines) == 1, "Unexpected predicate lines")
    return expression(head)


def parse(source: str) -> Domain:
    rows = []
    for number, raw in enumerate(source.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        require("\t" not in raw, f"Line {number}: use spaces, not tabs")
        rows.append((len(raw) - len(raw.lstrip()), raw.strip(), number))
    require(bool(rows), "Empty domain")
    match = re.fullmatch(rf"domain ({NAME})", rows[0][1])
    require(rows[0][0] == 0 and match is not None, "Expected domain declaration")
    domain = Domain(match.group(1))
    index = 1
    while index < len(rows):
        indent, head, number = rows[index]
        require(indent == 0, f"Line {number}: expected declaration")
        index += 1
        body = []
        while index < len(rows) and rows[index][0] > 0:
            body.append((rows[index][0], rows[index][1]))
            index += 1
        try:
            match = re.fullmatch(rf"(entity|invariant|objective|evaluation) ({NAME}):", head)
            if match:
                kind, name = match.groups()
                if kind == "entity":
                    require(name not in domain.entities and bool(body), f"Invalid or duplicate entity {name}")
                    fields = {}
                    for _, line in body:
                        parts = line.split(":", 1)
                        require(len(parts) == 2, f"Invalid field: {line}")
                        key, raw_type = map(str.strip, parts)
                        require(re.fullmatch(NAME, key) is not None and key not in fields and key != "id",
                                f"Invalid or duplicate field {key}")
                        fields[key] = parse_field(raw_type)
                    domain.entities[name] = fields
                else:
                    table = {"invariant": domain.invariants, "objective": domain.objectives,
                             "evaluation": domain.evaluations}[kind]
                    require(name not in table, f"Duplicate {kind} {name}")
                    table[name] = parse_predicate(body, kind == "objective")
                continue
            match = re.fullmatch(rf"capability ({NAME})\((.*?)\):", head)
            require(match is not None, f"Unknown declaration: {head}")
            name, params = match.groups()
            require(name not in domain.capabilities, f"Duplicate capability {name}")
            bindings = {}
            if params.strip():
                for param in params.split(","):
                    match = re.fullmatch(rf"\s*({NAME}):\s*({NAME})\s*", param)
                    require(match is not None, f"Invalid parameter: {param}")
                    alias, entity = match.groups()
                    require(alias not in bindings, f"Duplicate parameter {alias}")
                    bindings[alias] = entity
            cap = Capability(name, bindings)
            for _, line in body:
                if line.startswith("requires "):
                    cap.requires.append(expression(line[9:]))
                elif line.startswith("emits "):
                    event = line[6:]
                    require(not cap.event and re.fullmatch(NAME, event) is not None, "Invalid or repeated event")
                    cap.event = event
                else:
                    match = re.fullmatch(rf"set ({NAME}\.{NAME})\s*(\+=|-=|=)\s*(.+)", line)
                    require(match is not None, f"Invalid capability clause: {line}")
                    target, operator, rhs = match.groups()
                    cap.effects.append(Effect(target, operator, expression(rhs)))
            require(bool(cap.effects) and bool(cap.event), f"Capability {name} needs effects and an event")
            require(len({e.target for e in cap.effects}) == len(cap.effects), "Duplicate effect targets")
            domain.capabilities[name] = cap
        except DomainError as exc:
            raise DomainError(f"Line {number}: {exc}") from exc
    validate_domain(domain)
    return domain


def binder(node: ast.expr) -> tuple[str, str]:
    require(isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In)
            and isinstance(node.left, ast.Name) and isinstance(node.comparators[0], ast.Name),
            "Expected binding of form alias in Entity")
    return node.left.id, node.comparators[0].id


def validate_domain(domain: Domain) -> None:
    """Resolve field references, variables and entity types before execution."""
    def check_expr(node: ast.expr, scope: dict[str, str]) -> None:
        if isinstance(node, ast.Name):
            require(node.id in domain.constants | {"true", "false", "null"},
                    f"Unknown constant: {node.id}")
        elif isinstance(node, ast.Attribute):
            require(node.value.id in scope, f"Unknown binding: {node.value.id}")
            require(node.attr in domain.entities[scope[node.value.id]] or node.attr == "id",
                    f"Unknown field: {node.value.id}.{node.attr}")
        elif isinstance(node, ast.Call):
            name = node.func.id
            if name == "implies":
                require(len(node.args) == 2, "implies requires two arguments")
                for arg in node.args:
                    check_expr(arg, scope)
            else:
                require(len(node.args) == (3 if name == "sum_where" else 2),
                        f"Wrong argument count for {name}")
                alias, entity = binder(node.args[0])
                require(entity in domain.entities, f"Unknown entity {entity}")
                require(alias not in scope, f"Shadowed binding {alias}")
                for arg in node.args[1:]:
                    check_expr(arg, {**scope, alias: entity})
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.expr):
                    check_expr(child, scope)
    require(bool(domain.entities), "Domain needs entities")
    for fields in domain.entities.values():
        for f in fields.values():
            if f.kind == "ref":
                require(f.values[0] in domain.entities, f"Unknown reference entity {f.values[0]}")
    for cap in domain.capabilities.values():
        for alias, entity in cap.parameters.items():
            require(entity in domain.entities, f"Unknown entity {entity} in {cap.name}")
        for expr in cap.requires:
            check_expr(expr, cap.parameters)
        for effect in cap.effects:
            alias, name = effect.target.split(".")
            require(alias in cap.parameters and name in domain.entities[cap.parameters[alias]],
                    f"Unknown or immutable effect target: {effect.target}")
            check_expr(effect.expression, cap.parameters)
    for table in (domain.invariants, domain.objectives, domain.evaluations):
        for pred in table.values():
            check_expr(pred, {})


def boolean(value: Any) -> bool:
    require(type(value) is bool, "Predicate must be boolean")
    return value


def integer(value: Any) -> int:
    require(type(value) is int, "Arithmetic requires integers")
    return value


def evaluate(node: ast.expr, domain: Domain, state: State, scope: Scope | None = None) -> Any:
    scope = {} if scope is None else scope
    def visit(child: ast.expr) -> Any:
        return evaluate(child, domain, state, scope)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in {"true", "false", "null"}:
            return {"true": True, "false": False, "null": None}[node.id]
        if node.id in domain.constants:
            return node.id
        raise DomainError(f"Unknown constant {node.id}")
    if isinstance(node, ast.Attribute):
        entity, entity_id = scope[node.value.id]
        return entity_id if node.attr == "id" else state[entity][entity_id][node.attr]
    if isinstance(node, ast.BoolOp):
        values = (boolean(visit(v)) for v in node.values)
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp):
        return not boolean(visit(node.operand)) if isinstance(node.op, ast.Not) else -integer(visit(node.operand))
    if isinstance(node, ast.BinOp):
        left, right = integer(visit(node.left)), integer(visit(node.right))
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        return left * right
    if isinstance(node, ast.Compare):
        lhs = visit(node.left)
        for op, rhs_node in zip(node.ops, node.comparators):
            rhs = visit(rhs_node)
            if isinstance(op, (ast.Eq, ast.NotEq)):
                eq = type(lhs) is type(rhs) and lhs == rhs
                ok = eq if isinstance(op, ast.Eq) else not eq
            else:
                left, right = integer(lhs), integer(rhs)
                if isinstance(op, ast.Lt):
                    ok = left < right
                elif isinstance(op, ast.LtE):
                    ok = left <= right
                elif isinstance(op, ast.Gt):
                    ok = left > right
                elif isinstance(op, ast.GtE):
                    ok = left >= right
                else:
                    raise DomainError("Membership is only valid inside a quantifier")
            if not ok:
                return False
            lhs = rhs
        return True
    if isinstance(node, ast.Call):
        name = node.func.id
        if name == "implies":
            return not boolean(visit(node.args[0])) or boolean(visit(node.args[1]))
        alias, entity = binder(node.args[0])
        def values():
            for entity_id in sorted(state[entity]):
                nested = {**scope, alias: (entity, entity_id)}
                if name == "sum_where":
                    if boolean(evaluate(node.args[2], domain, state, nested)):
                        yield integer(evaluate(node.args[1], domain, state, nested))
                else:
                    yield boolean(evaluate(node.args[1], domain, state, nested))
        if name == "forall":
            return all(values())
        if name == "exists":
            return any(values())
        return sum(values())
    raise DomainError(f"Unsupported expression: {type(node).__name__}")
