"""Optional clingo backend for fill domains (SPEC §9.1.2). Requires ``pip install clingo``.

In a fill domain the order of actions rarely matters, so instead of searching for a sequence this asks a
solver whether any legal *finished* state exists. Every invariant must hold there, so if none exists there
is no plan. If one does, the caller still has to order the fills and check each as a real transition.
"""

from __future__ import annotations

import ast
import itertools
from typing import Any

from .language import Domain, DomainError, State, binder

Fillers = dict[tuple[str, str], list[tuple[str, str]]]  # as returned by runtime.fill_order
Names = dict[str, tuple[str, str]]  # alias -> (entity, ASP variable)

COMPARE = {ast.Eq: "=", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
ARITHMETIC = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*"}
MAX_INT = 2**31 - 1  # clingo integers are 32-bit and wrap silently; Intent's are unbounded


class Unsupported(Exception):
    """The problem cannot be translated faithfully; use the built-in planner."""


class Program:
    """Translates a domain, a state and the fields to fill into an answer set program.

    ``f(E,I,F,V)``: field F of record I of entity E has value V in the finished state.
    ``do(C,I1,...)``: capability C is used with these records. Strings are interned as constants, which
    avoids any difference in quoting rules: the language only ever compares them for equality.
    """

    def __init__(self, domain: Domain, state: State, fillers: Fillers):
        self.domain, self.state, self.fillers = domain, state, fillers
        self.codes: dict[str, str] = {}
        self.strings: dict[str, str] = {}
        self.rules = ["#defined id/2.", "#defined f/4."]
        self.counter = itertools.count()
        self.build()

    def build(self) -> None:
        for entity, records in self.state.items():
            for record_id, record in records.items():
                self.rules.append(f"id({self.code(entity)},{self.code(record_id)}).")
                for name, value in record.items():
                    if value is not None or (entity, name) not in self.fillers:
                        self.rules.append(f"{self.field(entity, self.code(record_id), name, self.value(value))}.")
        for (entity, name), capabilities in self.fillers.items():
            for record_id, record in self.state[entity].items():
                if record[name] is None:
                    options = "; ".join(self.option(cap, alias, record_id) for cap, alias in capabilities)
                    self.rules.append(f"1 {{ {options} }} 1." if options else ":- #true.")
            target = self.domain.entities[entity][name]
            if target.kind == "ref":
                value = self.field(entity, "_", name, "V")
                self.rules.append(f":- {value}, not id({self.code(target.values[0])},V).")
        for cap_name in {cap for capabilities in self.fillers.values() for cap, _ in capabilities}:
            self.capability(cap_name)
        for predicate in self.domain.invariants.values():
            self.fits(predicate, {})
            self.rules.append(f":- not {self.boolean(predicate, {})}.")

    def capability(self, cap_name: str) -> None:
        cap, scope, chosen = self.domain.capabilities[cap_name], self.scope(cap_name), self.chosen(cap_name)
        effect = cap.effects[0]
        if self.reads_fills(effect.expression):
            raise Unsupported("the value filled in depends on other fills")
        self.fits(effect.expression, cap.parameters)
        alias, name = effect.target.split(".")
        value, body = self.term(effect.expression, scope)
        entity, variable = scope[alias]
        self.rule(self.field(entity, variable, name, value), [chosen, *body])
        for node in cap.requires:
            # Preconditions on other fills depend on the order, so they are left to the caller's replay.
            # Leaving them out can only make more finished states look possible, never fewer.
            if not self.reads_fills(node):
                self.fits(node, cap.parameters)
                self.rules.append(f":- {chosen}, not {self.boolean(node, scope)}.")

    # Names and values

    def code(self, text: str) -> str:
        if text not in self.codes:
            self.codes[text] = f"k{len(self.codes)}"
            self.strings[self.codes[text]] = text
        return self.codes[text]

    def value(self, value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value) if isinstance(value, int) else self.code(value)

    def fresh(self, prefix: str) -> str:
        return f"{prefix}{next(self.counter)}"

    def field(self, entity: str, variable: str, name: str, value: str) -> str:
        return f"f({self.code(entity)},{variable},{self.code(name)},{value})"

    def scope(self, cap_name: str) -> Names:
        parameters = self.domain.capabilities[cap_name].parameters
        return {alias: (entity, f"P{i}") for i, (alias, entity) in enumerate(parameters.items())}

    def chosen(self, cap_name: str) -> str:
        return f"do({','.join([self.code(cap_name), *(v for _, v in self.scope(cap_name).values())])})"

    def option(self, cap_name: str, alias: str, record_id: str) -> str:
        scope = self.scope(cap_name)
        conditions = [*self.bound(scope), f"{scope[alias][1]} = {self.code(record_id)}"]
        return f"{self.chosen(cap_name)} : {', '.join(conditions)}"

    def bound(self, scope: Names) -> list[str]:
        return [f"id({self.code(entity)},{variable})" for entity, variable in scope.values()]

    def rule(self, head: str, body: list[str]) -> None:
        self.rules.append(f"{head} :- {', '.join(body)}." if body else f"{head}.")

    def head(self, prefix: str, scope: Names) -> str:
        return f"{self.fresh(prefix)}({','.join(['x', *(v for _, v in scope.values())])})"

    # Expressions

    def boolean(self, node: ast.expr, scope: Names) -> str:
        """Define an atom that holds exactly when ``node`` is true."""
        head, bound = self.head("h", scope), self.bound(scope)
        if isinstance(node, ast.BoolOp):
            parts = [self.boolean(value, scope) for value in node.values]
            for body in [parts] if isinstance(node.op, ast.And) else [[part] for part in parts]:
                self.rule(head, [*bound, *body])
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            self.rule(head, [*bound, f"not {self.boolean(node.operand, scope)}"])
        elif isinstance(node, ast.Compare):
            left, body = self.term(node.left, scope)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right, extra = self.term(comparator, scope)
                body = [*body, *extra, f"{left} {COMPARE[type(op)]} {right}"]
                left = right
            self.rule(head, [*bound, *body])
        elif isinstance(node, ast.Call) and node.func.id == "implies":
            premise, conclusion = (self.boolean(arg, scope) for arg in node.args)
            self.rule(head, [*bound, f"not {premise}"])
            self.rule(head, [*bound, conclusion])
        elif isinstance(node, ast.Call) and node.func.id in ("forall", "exists"):
            negate = "not " if node.func.id == "forall" else ""  # forall P == not exists not P
            inner, _ = self.quantified(node, scope)
            witness = self.head("w", scope)
            self.rule(witness, [*self.bound(inner), f"{negate}{self.boolean(node.args[1], inner)}"])
            self.rule(head, [*bound, f"{negate}{witness}"])
        elif isinstance(node, (ast.Constant, ast.Name, ast.Attribute)):
            value, body = self.term(node, scope)
            self.rule(head, [*bound, *body, f"{value} = true"])
        else:
            raise Unsupported(type(node).__name__)
        return head

    def term(self, node: ast.expr, scope: Names) -> tuple[str, list[str]]:
        """An ASP term for the value of ``node``, and the literals that bind it."""
        if isinstance(node, ast.Constant):
            return self.value(node.value), []
        if isinstance(node, ast.Name):
            return (node.id if node.id in ("true", "false", "null") else self.code(node.id)), []
        if isinstance(node, ast.Attribute):
            entity, variable = scope[node.value.id]
            if node.attr == "id":
                return variable, []
            result = self.fresh("V")
            return result, [self.field(entity, variable, node.attr, result)]
        result = self.fresh("V")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            value, body = self.term(node.operand, scope)
            return result, [*body, f"{result} = 0 - ({value})"]
        if isinstance(node, ast.BinOp):
            (left, body), (right, extra) = self.term(node.left, scope), self.term(node.right, scope)
            return result, [*body, *extra, f"{result} = ({left}) {ARITHMETIC[type(node.op)]} ({right})"]
        name, bound = self.fresh("t"), self.bound(scope)
        arguments = ",".join(["x", *(v for _, v in scope.values())])
        if isinstance(node, ast.Call) and node.func.id == "sum_where":
            inner, variable = self.quantified(node, scope)
            value, body = self.term(node.args[1], inner)
            conditions = [self.bound(inner)[-1], self.boolean(node.args[2], inner), *body]
            # Its own rule, because an aggregate cannot appear inside another one's conditions.
            total = f"{name}({arguments},{result})"
            self.rule(total, [*bound, f"{result} = #sum {{ {value},{variable} : {', '.join(conditions)} }}"])
            return result, [total]
        atom = self.boolean(node, scope)  # a boolean expression used as a value, e.g. (a > 1) == b
        self.rule(f"{name}({arguments},true)", [*bound, atom])
        self.rule(f"{name}({arguments},false)", [*bound, f"not {atom}"])
        return result, [f"{name}({arguments},{result})"]

    def quantified(self, node: ast.Call, scope: Names) -> tuple[Names, str]:
        alias, entity = binder(node.args[0])
        variable = self.fresh("Q")
        return {**scope, alias: (entity, variable)}, variable

    # Faithfulness checks

    def reads_fills(self, node: ast.expr) -> bool:
        names = {name for _, name in self.fillers}  # by field name only, which errs on the safe side
        return any(isinstance(n, ast.Attribute) and n.attr in names for n in ast.walk(node))

    def fits(self, node: ast.expr, scope: dict[str, str]) -> None:
        """Raise Unsupported if evaluating ``node`` could exceed clingo's integer range."""
        self.magnitude(node, scope)

    def magnitude(self, node: ast.expr, scope: dict[str, str]) -> int:
        """An upper bound on the absolute value of ``node`` and of everything computed inside it."""
        if isinstance(node, ast.Constant):
            bound = abs(node.value) if type(node.value) is int else 0
        elif isinstance(node, ast.Name):
            bound = 0
        elif isinstance(node, ast.Attribute):
            bound = 0 if node.attr == "id" else self.field_magnitude(scope[node.value.id], node.attr)
        elif isinstance(node, ast.BinOp):
            left, right = self.magnitude(node.left, scope), self.magnitude(node.right, scope)
            bound = left * right if isinstance(node.op, ast.Mult) else left + right
        elif isinstance(node, ast.Call) and node.func.id != "implies":
            alias, entity = binder(node.args[0])
            bound = max(self.magnitude(arg, {**scope, alias: entity}) for arg in node.args[1:])
            bound *= max(1, len(self.state[entity]))
        else:
            children = node.args if isinstance(node, ast.Call) else ast.iter_child_nodes(node)
            bound = max(self.magnitude(n, scope) for n in children if isinstance(n, ast.expr))
        if bound > MAX_INT:
            raise Unsupported("integers may exceed the solver's 32-bit range")
        return bound

    def field_magnitude(self, entity: str, name: str) -> int:
        bound = max((abs(r[name]) for r in self.state[entity].values() if type(r[name]) is int), default=0)
        for cap_name, _ in self.fillers.get((entity, name), []):
            cap = self.domain.capabilities[cap_name]
            if self.reads_fills(cap.effects[0].expression):
                raise Unsupported("the value filled in depends on other fills")
            bound = max(bound, self.magnitude(cap.effects[0].expression, cap.parameters))
        return bound


def finished_state(
    domain: Domain, state: State, fillers: Fillers, time_limit: float
) -> list[tuple[str, tuple[str, ...]]] | None:
    """Fills, as (capability, record IDs), that reach a legal finished state, or None if there is none.

    Raises Unsupported if the problem cannot be translated and TimeoutError after ``time_limit`` seconds
    of solving. The fills are in no particular order and their ordering has not been checked.
    """
    try:
        import clingo
    except ImportError as exc:
        raise DomainError("The clingo solver is not installed; run: pip install clingo") from exc
    program = Program(domain, state, fillers)
    # Collected rather than printed: notes such as arithmetic on null behind a guard are expected.
    messages: list[str] = []
    control = clingo.Control(logger=lambda code, message: messages.append(message))
    try:
        control.add("base", [], "\n".join(program.rules))
        control.ground([("base", [])])
    except RuntimeError as exc:
        raise RuntimeError(f"clingo rejected the translated domain: {' '.join(messages)}") from exc
    models: list[list[Any]] = []
    with control.solve(on_model=lambda model: models.append(model.symbols(atoms=True)), async_=True) as handle:
        if not handle.wait(time_limit):
            handle.cancel()
            raise TimeoutError
        result = handle.get()
    if result.unsatisfiable:
        return None
    if not models:
        raise TimeoutError  # interrupted without an answer
    decode = program.strings
    return [
        (decode[atom.arguments[0].name], tuple(decode[argument.name] for argument in atom.arguments[1:]))
        for atom in models[-1]
        if atom.name == "do"
    ]
