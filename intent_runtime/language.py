"""Parser, static type checker and safe expression evaluator for Intent.

No source expression is evaluated as Python code.
"""

from __future__ import annotations

import ast
import io
import keyword
import re
import tokenize
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cached_property
from typing import Any

State = dict[str, dict[str, dict[str, Any]]]
Scope = dict[str, tuple[str, str]]
NAME = r"[A-Za-z_]\w*"
RESERVED = frozenset({"true", "false", "null", "forall", "exists", "sum_where", "implies"})
FUNCTIONS = frozenset({"forall", "exists", "sum_where", "implies"})


class DomainError(ValueError):
    """Invalid specification, expression or state."""


class Rejected(DomainError):
    """A proposed state transition is illegal."""


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise DomainError(reason)


@contextmanager
def at_line(number: int) -> Iterator[None]:
    """Prefix errors raised inside with a source line; the innermost line wins."""
    try:
        yield
    except DomainError as exc:
        if getattr(exc, "line", None) is not None:
            raise
        located = type(exc)(f"Line {number}: {exc}")
        located.line = number
        raise located from exc


@dataclass(frozen=True)
class Field:
    """A field type; also used for expression types ("null" and "const" kinds)."""

    kind: str
    nullable: bool = False
    values: tuple[str, ...] = ()


BOOL, INT, STR, NULL = Field("bool"), Field("int"), Field("str"), Field("null")


@dataclass(frozen=True)
class Effect:
    target: str
    operator: str
    expression: ast.expr
    line: int = 0
    # The real value comes from a handler. ``expression`` is then a stand-in for the planner, which no rule can
    # tell from the real value (see Checker.returned). It must never be recorded.
    returned: bool = False


@dataclass
class Capability:
    name: str
    parameters: dict[str, str]
    requires: list[ast.expr] = field(default_factory=list)
    effects: list[Effect] = field(default_factory=list)
    event: str = ""

    @property
    def returns(self) -> list[str]:
        return [effect.target for effect in self.effects if effect.returned]


@dataclass
class Input(Capability):
    """Something that happens outside and is reported, so the planner never chooses it. It adds one record, and
    may change others. Whoever reports it gives the fields of the new record that the input does not set."""

    new: str = ""  # the parameter that is the new record

    @property
    def sets(self) -> set[str]:
        """Fields of the new record that are not given, such as ``order.status``."""
        return {effect.target for effect in self.effects if effect.target.startswith(f"{self.new}.")}


@dataclass
class Cleanup(Capability):
    """Removes one old record, and may change others. Neither the planner nor a real step ever does this."""

    old: str = ""  # the parameter that is the old record

    @property
    def ties(self) -> dict[str, str]:
        """Which field of the old record says what another parameter is: ``requires order.stock == stock.id``."""
        found = {}
        for node in self.requires:
            if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq)):
                continue
            left, right = node.left, node.comparators[0]
            if not (isinstance(left, ast.Attribute) and isinstance(right, ast.Attribute)):
                continue
            for its, other in ((left, right), (right, left)):
                if its.value.id == self.old and its.attr != "id" and other.attr == "id":
                    found[other.value.id] = its.attr
        return found


@dataclass
class Domain:
    name: str
    entities: dict[str, dict[str, Field]] = field(default_factory=dict)
    capabilities: dict[str, Capability] = field(default_factory=dict)
    invariants: dict[str, ast.expr] = field(default_factory=dict)
    objectives: dict[str, ast.expr] = field(default_factory=dict)
    evaluations: dict[str, ast.expr] = field(default_factory=dict)
    inputs: dict[str, Input] = field(default_factory=dict)
    cleanups: dict[str, Cleanup] = field(default_factory=dict)
    objective_parameters: dict[str, dict[str, str]] = field(default_factory=dict)  # for those that have any

    @property
    def constants(self) -> set[str]:
        return {v for fields in self.entities.values() for f in fields.values() if f.kind == "enum" for v in f.values}


# ---------------------------------------------------------------- expressions

# Only these syntax nodes are accepted; the checker and evaluator handle each.
ALLOWED = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Attribute,
    ast.Load,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.USub,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.Call,
)


def expression(source: str, line: int | None = None) -> ast.expr:
    """Handle top-level infix implication, then parse a restricted grammar."""
    try:
        depth = 0
        seen_operand = False
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.string in ("(", "[", "{"):
                depth += 1
            elif token.string in (")", "]", "}"):
                depth -= 1
            elif depth == 0 and seen_operand and token.type == tokenize.NAME and token.string == "implies":
                # Infix form only; a leading ``implies(a, b)`` is the call form.
                left = expression(source[: token.start[1]].strip(), line)
                right = expression(source[token.end[1] :].strip(), line)
                return tag(ast.Call(func=ast.Name(id="implies", ctx=ast.Load()), args=[left, right], keywords=[]), line)
            seen_operand = True
        node = ast.parse(source, mode="eval")
    except (SyntaxError, tokenize.TokenError) as exc:
        raise DomainError(f"Invalid expression: {source}") from exc
    for item in ast.walk(node):
        require(isinstance(item, ALLOWED), f"Unsupported expression: {type(item).__name__}")
        if isinstance(item, ast.Call):
            require(
                isinstance(item.func, ast.Name) and not item.keywords and item.func.id in FUNCTIONS,
                "Only DSL functions may be called",
            )
        if isinstance(item, ast.Attribute):
            require(
                isinstance(item.value, ast.Name) and not item.attr.startswith("_"), "Only entity fields may be accessed"
            )
        if isinstance(item, ast.Constant):
            require(type(item.value) in (int, str, bool, type(None)), "Unsupported literal")
    return tag(node.body, line)


def tag(node: ast.expr, line: int | None) -> ast.expr:
    if line is not None:
        node.intent_line = line
    return node


def binder(node: ast.expr) -> tuple[str, str]:
    require(
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.In)
        and isinstance(node.left, ast.Name)
        and isinstance(node.comparators[0], ast.Name),
        "Expected binding of form alias in Entity",
    )
    return node.left.id, node.comparators[0].id


# ---------------------------------------------------------------- declarations


def check_name(name: str, what: str) -> None:
    require(not keyword.iskeyword(name), f"{what} {name} is a Python keyword and cannot be referenced")


def parse_field(raw: str) -> Field:
    raw = raw.strip()
    nullable = raw.endswith("?")
    base = raw[:-1].strip() if nullable else raw
    if base in ("int", "str", "bool"):
        return Field(base, nullable)
    match = re.fullmatch(r"enum\s*\((.+)\)", base)
    if match:
        values = tuple(v.strip() for v in match.group(1).split(","))
        require(all(re.fullmatch(NAME, v) for v in values) and len(set(values)) == len(values), f"Invalid enum: {raw}")
        for value in values:
            require(value not in RESERVED, f"Enum value {value} is reserved")
            check_name(value, "Enum value")
        return Field("enum", nullable, values)
    match = re.fullmatch(rf"ref\s*\(\s*({NAME})\s*\)", base)
    if match:
        return Field("ref", nullable, (match.group(1),))
    raise DomainError(f"Unknown field type: {raw}")


Row = tuple[int, str, int]  # indentation, stripped text, line number
# Everything before a comment: a # inside a string does not start one. Strings end where Python says they do.
CODE = re.compile(
    r"""(?: [^"'#]
        | \"{3} (?: \\. | (?!\"{3}) [^\\] )* \"{3} | '{3} (?: \\. | (?!'{3}) [^\\] )* '{3}
        | "  (?: \\. | [^"\\] )* "  | '  (?: \\. | [^'\\] )* '
    )*""",
    re.VERBOSE,
)
QUANTIFIER = rf"(forall|exists)\s+({NAME})\s+in\s+({NAME})\s*:"


def parse_predicate(lines: list[Row], objective: bool = False) -> ast.expr:
    require(bool(lines), "Missing predicate")
    indent, head, number = lines[0]
    with at_line(number):
        if objective:
            match = re.fullmatch(r"ensure\s+(.+)", head)
            require(match is not None, "Objective requires ensure")
            head = match.group(1)
        match = re.fullmatch(QUANTIFIER, head)
        if match is None:
            if len(lines) > 1:
                with at_line(lines[1][2]):
                    raise DomainError("Unexpected line after predicate")
            return expression(head, number)
        kind, alias, entity = match.groups()
        require(len(lines) > 1, "Missing quantifier body")
    for inner_indent, _, inner_number in lines[1:]:
        with at_line(inner_number):
            require(inner_indent > indent, "Quantifier body must be indented more than its header")
    inner = parse_predicate(lines[1:])
    bound = ast.Compare(
        left=ast.Name(id=alias, ctx=ast.Load()), ops=[ast.In()], comparators=[ast.Name(id=entity, ctx=ast.Load())]
    )
    return tag(ast.Call(func=ast.Name(id=kind, ctx=ast.Load()), args=[bound, inner], keywords=[]), number)


def without_comment(line: str) -> str:
    end = CODE.match(line).end()
    return line[:end] if line[end:].startswith("#") else line  # or a string that never ends, reported later


def parse(source: str) -> Domain:
    rows: list[Row] = []
    for number, line in enumerate(source.splitlines(), 1):
        raw = without_comment(line)
        if not raw.strip():
            continue
        with at_line(number):
            require("\t" not in raw, "use spaces, not tabs")
        rows.append((len(raw) - len(raw.lstrip()), raw.strip(), number))
    require(bool(rows), "Empty domain")
    indent, head, number = rows[0]
    with at_line(number):
        match = re.fullmatch(rf"domain\s+({NAME})", head)
        require(indent == 0 and match is not None, "Expected domain declaration")
    domain = Domain(match.group(1))
    checker = Checker(domain)
    checks: list[tuple[int, Callable[[], None]]] = []
    index = 1
    while index < len(rows):
        indent, head, number = rows[index]
        index += 1
        body = []
        while index < len(rows) and rows[index][0] > 0:
            body.append(rows[index])
            index += 1
        with at_line(number):
            require(indent == 0, "Expected declaration")
            declare(domain, checker, checks, head, number, body)
    require(bool(domain.entities), "Domain needs entities")
    # Checks run after every declaration is known, so references may point forwards.
    for number, check in checks:
        with at_line(number):
            check()
    return domain


def parse_parameters(kind: str, name: str, params: str) -> tuple[dict[str, str], str]:
    """The entity of each parameter, and the one that is marked as new or old, which only these kinds have."""
    what = f"{kind.capitalize()} {name}"
    require(params.strip(), f"{what} needs at least one parameter")
    bindings: dict[str, str] = {}
    marked: dict[str, list[str]] = {"new": [], "old": []}
    for param in params.split(","):
        found = re.fullmatch(rf"\s*(?:(new|old)\s+)?({NAME})\s*:\s*({NAME})\s*", param)
        require(found is not None, f"Invalid parameter: {param.strip()}")
        mark, alias, entity = found.groups()
        check_name(alias, "Parameter")
        require(alias not in bindings, f"Duplicate parameter {alias}")
        bindings[alias] = entity
        if mark:
            marked[mark].append(alias)
    for mark, verb, only in (("new", "add", "input"), ("old", "remove", "cleanup")):
        if kind == only:
            such_as = f"such as: {mark} order: Order"
            require(len(marked[mark]) == 1, f"{what} must {verb} exactly one {mark} record, {such_as}")
        else:
            article = "an" if only == "input" else "a"
            require(not marked[mark], f"{what} cannot {verb} a record; only {article} {only} can")
    return bindings, "".join(marked["new"] + marked["old"])


def declare(domain: Domain, checker: Checker, checks: list, head: str, number: int, body: list[Row]) -> None:
    match = re.fullmatch(rf"(entity|invariant|objective|evaluation)\s+({NAME})\s*:", head)
    if match:
        kind, name = match.groups()
        if kind == "entity":
            declare_entity(domain, checks, name, body)
            return
        table = {"invariant": domain.invariants, "objective": domain.objectives, "evaluation": domain.evaluations}[kind]
        require(name not in table, f"Duplicate {kind} {name}")
        predicate = parse_predicate(body, kind == "objective")
        table[name] = predicate
        checks.append((number, lambda: checker.predicate(predicate)))
        return
    match = re.fullmatch(rf"objective\s+({NAME})\s*\((.*)\)\s*:", head)
    if match:
        name, params = match.groups()
        require(name not in domain.objectives, f"Duplicate objective {name}")
        parameters, _ = parse_parameters("objective", name, params)
        domain.objectives[name] = predicate = parse_predicate(body, objective=True)
        domain.objective_parameters[name] = parameters
        checks.append((number, lambda: checker.objective(name, parameters, predicate)))
        return
    match = re.fullmatch(rf"(capability|input|cleanup)\s+({NAME})\s*\((.*)\)\s*:", head)
    require(match is not None, f"Unknown declaration: {head}")
    kind, name, params = match.groups()
    # They share their names, because the journal records both the same way.
    known = {**domain.capabilities, **domain.inputs, **domain.cleanups}
    require(name not in known, f"Duplicate {kind} {name}")
    bindings, marked = parse_parameters(kind, name, params)
    if kind == "input":
        cap = Input(name, bindings, new=marked)
    elif kind == "cleanup":
        cap = Cleanup(name, bindings, old=marked)
    else:
        cap = Capability(name, bindings)
    for _, line, line_number in body:
        with at_line(line_number):
            if found := re.fullmatch(r"requires\s+(.+)", line):
                cap.requires.append(expression(found.group(1), line_number))
            elif found := re.fullmatch(rf"emits\s+({NAME})", line):
                require(not cap.event, f"{kind.capitalize()} already emits an event")
                cap.event = found.group(1)
            elif found := re.fullmatch(rf"set\s+({NAME})\s*\.\s*({NAME})\s*(\+=|-=|=)\s*(.+)", line):
                alias, target, operator, rhs = found.groups()
                effect = Effect(f"{alias}.{target}", operator, expression(rhs, line_number), line_number)
                require(all(e.target != effect.target for e in cap.effects), f"Duplicate effect target {effect.target}")
                cap.effects.append(effect)
            elif kind == "capability" and (found := re.fullmatch(rf"returns\s+({NAME})\s*\.\s*({NAME})", line)):
                target = ".".join(found.groups())
                require(all(e.target != target for e in cap.effects), f"Duplicate effect target {target}")
                # The field's type may not be declared yet, so the stand-in is filled in by resolve_returns.
                cap.effects.append(Effect(target, "=", ast.Constant(None), line_number, returned=True))
            else:
                raise DomainError(f"Invalid {kind} clause: {line}")
    require(cap.event, f"{kind.capitalize()} {name} needs an emits clause")
    if kind == "input":
        domain.inputs[name] = cap
        checks.append((number, lambda: checker.input(cap)))
        return
    if kind == "cleanup":
        domain.cleanups[name] = cap
        checks.append((number, lambda: checker.cleanup(cap)))
        return
    require(cap.effects, f"Capability {name} needs at least one set or returns clause")
    domain.capabilities[name] = cap
    checks.append((number, lambda: resolve_returns(domain, cap)))
    checks.append((number, lambda: checker.capability(cap)))


def resolve_returns(domain: Domain, cap: Capability) -> None:
    """Check what a capability returns, and give the planner a stand-in of the right type for it."""
    for i, effect in enumerate(cap.effects):
        alias, name = effect.target.split(".")
        t = domain.entities.get(cap.parameters.get(alias, ""), {}).get(name)
        if not effect.returned or t is None:  # an unknown target is reported by the checker
            continue
        with at_line(effect.line):
            require(t.kind != "ref", f"Cannot return {effect.target}: a returned reference might not exist")
            require(t.nullable, f"Cannot return {effect.target}: it must be nullable ({describe(t)}?)")
        stand_in = (
            ast.Name(t.values[0], ast.Load())
            if t.kind == "enum"
            else ast.Constant({"int": 0, "str": "(not returned yet)", "bool": False}[t.kind])
        )
        cap.effects[i] = replace(effect, expression=stand_in)


def declare_entity(domain: Domain, checks: list, name: str, body: list[Row]) -> None:
    require(name not in domain.entities, f"Duplicate entity {name}")
    check_name(name, "Entity")
    require(bool(body), f"Entity {name} needs fields")
    fields: dict[str, Field] = {}
    for _, line, number in body:
        with at_line(number):
            key, separator, raw_type = line.partition(":")
            key = key.strip()
            require(separator and re.fullmatch(NAME, key), f"Invalid field: {line}")
            require(key != "id", "Field id is implicit and cannot be declared")
            require(not key.startswith("_"), f"Field {key} cannot start with an underscore")
            check_name(key, "Field")
            require(key not in fields, f"Duplicate field {key}")
            spec = parse_field(raw_type)
            fields[key] = spec
            if spec.kind == "ref":
                checks.append(
                    (
                        number,
                        lambda target=spec.values[0]: require(
                            target in domain.entities, f"Unknown reference entity {target}"
                        ),
                    )
                )
    domain.entities[name] = fields


# ---------------------------------------------------------------- static types

Known = frozenset[tuple[str, str]]  # (alias, field) pairs proven non-null


def describe(t: Field) -> str:
    if t.kind == "const":
        return f"constant {t.values[0]}"
    base = {"enum": lambda: f"enum({', '.join(t.values)})", "ref": lambda: f"ref({t.values[0]})"}.get(
        t.kind, lambda: t.kind
    )()
    return base + ("?" if t.nullable else "")


def comparable(a: Field, b: Field) -> bool:
    """Could ``a == b`` ever be true?"""
    if a.kind == "null" or b.kind == "null":
        return a.nullable or b.nullable or a.kind == b.kind
    kinds = {a.kind, b.kind}
    if len(kinds) == 1 and a.kind in ("int", "str", "bool", "const"):
        return True
    if kinds == {"enum"}:
        return bool(set(a.values) & set(b.values))
    if kinds == {"enum", "const"}:
        enum, const = (a, b) if a.kind == "enum" else (b, a)
        return const.values[0] in enum.values
    if kinds == {"ref"}:
        return a.values == b.values
    return kinds == {"ref", "str"}  # IDs are strings


def assignable(target: Field, value: Field) -> bool:
    if value.kind == "null":
        return target.nullable
    if value.nullable and not target.nullable:
        return False
    if target.kind in ("int", "str", "bool"):
        return value.kind == target.kind
    if target.kind == "enum":
        return (
            value.kind == "const"
            and value.values[0] in target.values
            or value.kind == "enum"
            and set(value.values) <= set(target.values)
        )
    # ref: a reference to the same entity, or a string whose existence is checked at runtime.
    return value.kind == "ref" and value.values == target.values or value.kind == "str"


def is_null(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "null" or isinstance(node, ast.Constant) and node.value is None


def facts(node: ast.expr, truth: bool) -> Known:
    """Fields proven non-null whenever ``node`` evaluates to ``truth``."""
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
        left, right = node.left, node.comparators[0]
        subject = right if is_null(left) else left if is_null(right) else None
        if isinstance(subject, ast.Attribute) and truth == isinstance(node.ops[0], ast.NotEq):
            return frozenset({(subject.value.id, subject.attr)})
    elif isinstance(node, ast.BoolOp) and truth == isinstance(node.op, ast.And):
        return frozenset().union(*(facts(v, truth) for v in node.values))
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return facts(node.operand, not truth)
    elif isinstance(node, ast.Call) and node.func.id == "implies" and not truth and len(node.args) == 2:
        return facts(node.args[0], True) | facts(node.args[1], False)
    return frozenset()


class Checker:
    """Resolves names and statically types every expression before execution."""

    def __init__(self, domain: Domain):
        self.domain = domain

    @cached_property  # first used once every declaration is known
    def returned(self) -> set[tuple[str, str]]:
        """Fields (entity, name) that some capability returns. Their real value only arrives after a real step,
        too late to reject it. So rules may ask whether it is there, but not what it is: then no value can
        break a rule or change a plan."""
        return {
            (cap.parameters[alias], name)
            for cap in self.domain.capabilities.values()
            for alias, name in (target.split(".") for target in cap.returns)
            if alias in cap.parameters
        }

    def predicate(self, node: ast.expr) -> None:
        self.boolean(node, {}, frozenset())

    def objective(self, name: str, parameters: dict[str, str], node: ast.expr) -> None:
        self.entities(name, parameters)
        self.boolean(node, parameters, frozenset())

    def entities(self, name: str, parameters: dict[str, str]) -> None:
        for entity in parameters.values():
            require(entity in self.domain.entities, f"Unknown entity {entity} in {name}")

    def capability(self, cap: Capability) -> None:
        self.entities(cap.name, cap.parameters)
        known: Known = frozenset()
        for node in cap.requires:
            # Preconditions are checked in order, so each may rely on earlier guards.
            self.boolean(node, cap.parameters, known)
            known |= facts(node, True)
        for effect in cap.effects:
            with at_line(effect.line):
                alias, name = effect.target.split(".")
                require(alias in cap.parameters, f"Unknown binding: {alias}")
                fields = self.domain.entities[cap.parameters[alias]]
                require(name in fields, f"Unknown or immutable effect target: {effect.target}")
                target = fields[name]
                if (cap.parameters[alias], name) in self.returned and not effect.returned:
                    require(
                        effect.operator == "=" and is_null(effect.expression),
                        f"{effect.target} is returned by a real step; it can only be set to null",
                    )
                value = self.type(effect.expression, cap.parameters, known)
                if effect.operator == "=":
                    require(
                        assignable(target, value),
                        f"Cannot assign {describe(value)} to {effect.target} ({describe(target)})",
                    )
                else:
                    require(
                        target.kind == "int" and (not target.nullable or (alias, name) in known),
                        f"{effect.operator} needs an int target; {effect.target} is {describe(target)}"
                        + (f" (guard it with requires {effect.target} != null)" if target.kind == "int" else ""),
                    )
                    self.integer(effect.expression, value)

    def input(self, cap: Input) -> None:
        self.capability(cap)
        for effect in cap.effects:
            with at_line(effect.line):
                require(
                    effect.operator == "=" or effect.target not in cap.sets,
                    f"{effect.target} has no value yet, so it can only be set with =",
                )
        for node in [*cap.requires, *(effect.expression for effect in cap.effects)]:
            for item in ast.walk(node):
                if isinstance(item, ast.Attribute) and ast.unparse(item) in cap.sets:
                    with at_line(node.intent_line):
                        raise DomainError(f"{ast.unparse(item)} has no value yet, because {cap.name} itself sets it")
        entity = cap.parameters[cap.new]
        for name in self.domain.entities[entity]:
            target = f"{cap.new}.{name}"
            require(
                (entity, name) not in self.returned or target in cap.sets,
                f"{target} is returned by a real step, so nobody may give it. Add: set {target} = null",
            )

    def cleanup(self, cap: Cleanup) -> None:
        self.capability(cap)
        for effect in cap.effects:
            with at_line(effect.line):
                require(not effect.target.startswith(f"{cap.old}."), f"{effect.target} is removed by {cap.name}")
        for alias in cap.parameters:
            require(
                alias in (cap.old, *cap.ties),
                f"{cap.name} must say which {alias} belongs to the old {cap.old}, such as: "
                f"requires {cap.old}.{alias} == {alias}.id",
            )

    def boolean(self, node: ast.expr, scope: dict[str, str], known: Known) -> None:
        t = self.type(node, scope, known)
        text = ast.unparse(node)
        require(not (t.kind == "bool" and t.nullable), f"{text} may be null; guard it with != null")
        require(t.kind == "bool", f"Expected bool, got {describe(t)}: {text}")

    def integer(self, node: ast.expr, t: Field) -> None:
        text = ast.unparse(node)
        require(not (t.kind == "int" and t.nullable), f"{text} may be null; guard it with != null")
        require(t.kind == "int", f"Expected int, got {describe(t)}: {text}")

    def type(self, node: ast.expr, scope: dict[str, str], known: Known) -> Field:
        line = getattr(node, "intent_line", None)
        if line is None:
            return self._type(node, scope, known)
        with at_line(line):
            return self._type(node, scope, known)

    def _type(self, node: ast.expr, scope: dict[str, str], known: Known) -> Field:
        if isinstance(node, ast.Constant):
            return {bool: BOOL, int: INT, str: STR, type(None): NULL}[type(node.value)]
        if isinstance(node, ast.Name):
            if node.id in ("true", "false"):
                return BOOL
            if node.id == "null":
                return NULL
            require(node.id in self.domain.constants, f"Unknown constant: {node.id}")
            return Field("const", values=(node.id,))
        if isinstance(node, ast.Attribute):
            t = self.field(node, scope, known)
            require(
                (scope[node.value.id], node.attr) not in self.returned,
                f"{ast.unparse(node)} is returned by a real step; it can only be compared with null",
            )
            return t
        if isinstance(node, ast.BoolOp):
            proven: Known = frozenset()
            for value in node.values:
                # Short-circuiting: later operands run only when earlier ones were true (and) / false (or).
                self.boolean(value, scope, known | proven)
                proven |= facts(value, isinstance(node.op, ast.And))
            return BOOL
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                self.boolean(node.operand, scope, known)
                return BOOL
            self.integer(node.operand, self.type(node.operand, scope, known))
            return INT
        if isinstance(node, ast.BinOp):
            for side in (node.left, node.right):
                self.integer(side, self.type(side, scope, known))
            return INT
        if isinstance(node, ast.Compare):
            if len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                sides = (node.left, node.comparators[0])
                for side, other in (sides, sides[::-1]):
                    if isinstance(side, ast.Attribute) and is_null(other):
                        t = self.field(side, scope, known)  # allowed even for returned fields
                        require(comparable(t, NULL), f"Cannot compare {describe(t)} with null: {ast.unparse(node)}")
                        return BOOL
            left, left_type = node.left, self.type(node.left, scope, known)
            for op, right in zip(node.ops, node.comparators, strict=True):
                require(not isinstance(op, ast.In), "Membership is only valid in a quantifier binder")
                right_type = self.type(right, scope, known)
                if isinstance(op, (ast.Eq, ast.NotEq)):
                    require(
                        comparable(left_type, right_type),
                        f"Cannot compare {describe(left_type)} with {describe(right_type)}: "
                        f"{ast.unparse(left)} vs {ast.unparse(right)}",
                    )
                else:
                    self.integer(left, left_type)
                    self.integer(right, right_type)
                left, left_type = right, right_type
            return BOOL
        if isinstance(node, ast.Call):
            name = node.func.id
            if name == "implies":
                require(len(node.args) == 2, "implies requires two arguments")
                self.boolean(node.args[0], scope, known)
                self.boolean(node.args[1], scope, known | facts(node.args[0], True))
                return BOOL
            require(len(node.args) == (3 if name == "sum_where" else 2), f"Wrong argument count for {name}")
            alias, entity = binder(node.args[0])
            require(entity in self.domain.entities, f"Unknown entity {entity}")
            require(alias not in scope, f"Shadowed binding {alias}")
            inner = {**scope, alias: entity}
            if name == "sum_where":
                condition, value = node.args[2], node.args[1]
                self.boolean(condition, inner, known)
                # The value is only evaluated for records where the condition holds.
                self.integer(value, self.type(value, inner, known | facts(condition, True)))
                return INT
            self.boolean(node.args[1], inner, known)
            return BOOL
        raise DomainError(f"Unsupported expression: {type(node).__name__}")

    def field(self, node: ast.Attribute, scope: dict[str, str], known: Known) -> Field:
        alias = node.value.id
        require(alias in scope, f"Unknown binding: {alias}")
        if node.attr == "id":
            return Field("ref", values=(scope[alias],))
        fields = self.domain.entities[scope[alias]]
        require(node.attr in fields, f"Unknown field: {alias}.{node.attr}")
        t = fields[node.attr]
        return replace(t, nullable=False) if (alias, node.attr) in known else t


# ---------------------------------------------------------------- evaluation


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
        for op, rhs_node in zip(node.ops, node.comparators, strict=True):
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
