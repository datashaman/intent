"""Skips redundant orderings of independent actions, using strong stubborn sets (SPEC §9.1.3).

In each state only a subset of the actions is tried, chosen so that whenever a plan exists, some shortest
plan starts with an action in the subset. The subset T is closed under three rules:

1. T contains every action that could change some part of the objective that is currently false.
   Every plan therefore uses at least one action from T.
2. If an action in T is legal now, T contains every action that interferes with it.
3. If an action in T is not legal now, T contains every action that could change the reason.

Take a shortest plan and the first of its actions, x, that is in T. By rule 3 x is already legal, or an
earlier action would be in T. By rule 2 x does not interfere with the actions before it, so it can be moved
to the front without changing the legality of any step, or the result. So trying only T loses nothing.

Actions that can never happen are left out from the start (see Reach). Otherwise every finished record
slows the search down: to rule 3, undoing old work would look like a way to make such an action legal.
"""

from __future__ import annotations

import ast
import copy
import itertools
import math
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from .language import Domain, DomainError, Scope, State, binder, boolean, evaluate, facts

Variable = tuple[str, str, str]  # (entity, record ID, field)
COMBINATIONS = 64  # of field values to try, before assuming that a precondition can hold


ANYTHING = object()  # instead of a value: the field could get any value


@dataclass(frozen=True, eq=False)
class Step:
    """An action, with what never changes about it during a search."""

    action: Any
    scope: Scope
    requires: list[tuple[ast.expr, set[Variable]]]  # each precondition, and the changeable fields it reads
    sets: dict[Variable, Any]  # the value it gives each field, or ANYTHING if that depends on the state


class Reach:
    """Which values each field could get from a state, if every possible action were done at once, again and
    again. Each field is looked at by itself and the invariants are ignored, so this may include values that a
    field never gets, but never misses one that it could."""

    def __init__(self, domain: Domain, state: State):
        self.domain, self.state = domain, state
        self.values: dict[Variable, list[Any] | None] = {}  # only what may have changed; None: ANYTHING
        self.trial = copy.deepcopy(state)  # to try combinations of values in

    def now(self, variable: Variable) -> Any:
        entity, record, name = variable
        return self.state[entity][record][name]

    def can_hold(self, node: ast.expr, scope: Scope, used: set[Variable]) -> bool:
        """False if ``node`` is false for every combination of the values that its fields can have."""
        variables = sorted(used)
        choices = [self.values.get(variable, [self.now(variable)]) for variable in variables]
        if None in choices or math.prod(map(len, choices)) > COMBINATIONS:
            return True
        try:
            for combination in itertools.product(*choices):
                # What earlier calls left in trial does not matter: this sets every field that is read.
                for (entity, record, name), value in zip(variables, combination, strict=True):
                    self.trial[entity][record][name] = value
                if boolean(evaluate(node, self.domain, self.trial, scope)):
                    return True
            return False
        except DomainError:  # a null that an earlier precondition guards against, in some other combination
            return True

    def rounds(self, steps: Iterable[Step]) -> Iterator[list[Step]]:
        """Do all possible steps at once, and yield them, until there are no more. The first round is empty."""
        found: list[Step] = []
        waiting = list(steps)
        while True:
            yield found
            # In source order, because a precondition may rely on a null guard in an earlier one.
            found = [step for step in waiting if all(self.can_hold(n, step.scope, used) for n, used in step.requires)]
            if not found:
                return
            done = set(map(id, found))
            waiting = [step for step in waiting if id(step) not in done]
            for step in found:
                for variable, value in step.sets.items():
                    known = self.values.setdefault(variable, [self.now(variable)])
                    if value is ANYTHING:
                        self.values[variable] = None
                    elif known is not None and value not in known:
                        known.append(value)


def members(mask: int) -> Iterator[int]:
    """Positions of the bits set in ``mask``, lowest first."""
    while mask:
        low = mask & -mask
        yield low.bit_length() - 1
        mask ^= low


class Independence:
    """What each ground action reads and writes. Sets of actions are bit masks over ``self.actions``.

    The planner never adds or removes records, and only fields some capability sets can change, so all of this
    is computed once per search. ``actions`` are (capability, bindings) pairs for every possible binding.
    """

    def __init__(self, domain: Domain, state: State, objective: ast.expr, scope: Scope, actions: Iterable[Any]):
        self.domain, self.state = domain, state
        self.changeable = {
            (cap.parameters[alias], name)
            for cap in domain.capabilities.values()
            for alias, name in (effect.target.split(".") for effect in cap.effects)
        }
        steps = [step for action in actions if (step := self.step(action)) is not None]
        possible = {id(step) for found in Reach(domain, state).rounds(steps) for step in found}
        self.steps = [step for step in steps if id(step) in possible]
        self.actions = [step.action for step in self.steps]
        self.scopes = [step.scope for step in self.steps]
        self.goals = [(node, inner, self.reads(node, inner)) for node, inner in self.parts(objective, scope)]
        self.index()

    def index(self) -> None:
        """Look up everything by field. A rule about all records reads thousands of fields, and as many actions can
        break it, so each rule is kept once, and what follows from it is only worked out for actions that are tried."""
        self.rules = [self.reads(*part) for rule in self.domain.invariants.values() for part in self.parts(rule)]
        self.rules_on: dict[Variable, list[int]] = {}  # the rules that read a field
        for k, used in enumerate(self.rules):
            for variable in used:
                self.rules_on.setdefault(variable, []).append(k)
        self.writers: dict[Variable, list[int]] = {}
        self.readers: dict[Variable, list[int]] = {}  # apart from what is read to check the rules
        self.reading: list[set[Variable]] = []
        for i, step in enumerate(self.steps):
            self.reading.append(self.values(i).union(*(used for _, used in step.requires)))
            for variable in step.sets:
                self.writers.setdefault(variable, []).append(i)
            for variable in self.reading[i]:
                self.readers.setdefault(variable, []).append(i)
        # Worked out when they are first needed.
        self.rule_writers: dict[int, int] = {}
        self.interfering: dict[int, int] = {}
        self.deciding: dict[int, int] = {}

    def values(self, i: int) -> set[Variable]:
        """What the values that action ``i`` writes depend on."""
        scope, found = self.steps[i].scope, set()
        for effect in self.domain.capabilities[self.actions[i].capability].effects:
            found |= self.reads(effect.expression, scope)
            if effect.operator != "=":
                alias, name = effect.target.split(".")
                found.add((*scope[alias], name))
        return found

    def rules_for(self, i: int) -> set[int]:
        """The rules that action ``i`` could break."""
        return {k for variable in self.steps[i].sets for k in self.rules_on.get(variable, ())}

    def interferes(self, i: int) -> int:
        """Actions that write what ``i`` reads or writes, or read what it writes. To check a rule is to read all of
        it, so any two actions that could break the same rule interfere."""
        if i not in self.interfering:
            written = self.steps[i].sets
            mask = self.changing(self.reading[i].union(written)) | self.union(self.readers, written)
            for k in self.rules_for(i):
                if k not in self.rule_writers:
                    self.rule_writers[k] = self.changing(self.rules[k])
                mask |= self.rule_writers[k]
            self.interfering[i] = mask
        return self.interfering[i]

    def decides(self, i: int) -> int:
        """Actions that could change whether the state after ``i`` is legal."""
        if i not in self.deciding:
            checked = set().union(*(self.rules[k] for k in self.rules_for(i)))
            self.deciding[i] = self.changing(self.values(i) | (checked - self.steps[i].sets.keys()))
        return self.deciding[i]

    def step(self, action: Any) -> Step | None:
        """None if the action can never happen, because it would write a field twice."""
        cap = self.domain.capabilities[action.capability]
        scope = {alias: (cap.parameters[alias], record) for alias, record in action.bindings}
        sets: dict[Variable, Any] = {}
        for effect in cap.effects:
            alias, name = effect.target.split(".")
            variable = (*scope[alias], name)
            if variable in sets:
                return None
            sets[variable] = ANYTHING
            if effect.operator == "=" and not self.reads(effect.expression, scope):
                # An error means a null, so the precondition that guards against it never holds.
                with suppress(DomainError):
                    sets[variable] = evaluate(effect.expression, self.domain, self.state, scope)
        return Step(action, scope, [(node, self.reads(node, scope)) for node in cap.requires], sets)

    def unmet(self, state: State) -> int:
        """How many parts of the objective do not hold."""
        return sum(not boolean(evaluate(node, self.domain, state, scope)) for node, scope, _ in self.goals)

    def distance(self, state: State) -> int | None:
        """At least this many steps are needed from ``state`` to the objective. None: it can't be reached."""
        reach = Reach(self.domain, state)
        for rounds, _ in enumerate(reach.rounds(self.steps)):
            if all(reach.can_hold(*goal) for goal in self.goals):
                return rounds
        return None

    def parts(self, node: ast.expr, scope: Scope | None = None) -> Iterator[tuple[ast.expr, Scope]]:
        """Split a predicate into parts that must all hold: one per record for ``forall``, one per operand
        for ``and`` (unless an operand is a null guard, which others may rely on)."""
        scope = scope or {}
        if isinstance(node, ast.Call) and node.func.id == "forall":
            alias, entity = binder(node.args[0])
            for record in sorted(self.state[entity]):
                yield from self.parts(node.args[1], {**scope, alias: (entity, record)})
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And) and not facts(node, True):
            for value in node.values:
                yield from self.parts(value, scope)
        else:
            yield node, scope

    def reads(self, node: ast.expr, scope: Scope) -> set[Variable]:
        """Every changeable field the value of ``node`` could depend on."""
        if isinstance(node, ast.Attribute):
            entity, record = scope[node.value.id]
            return {(entity, record, node.attr)} if (entity, node.attr) in self.changeable else set()
        if isinstance(node, ast.Call) and node.func.id != "implies":
            alias, entity = binder(node.args[0])
            inner = ({**scope, alias: (entity, record)} for record in self.state[entity])
            return set().union(*(self.reads(arg, s) for s in inner for arg in node.args[1:]))
        children = node.args if isinstance(node, ast.Call) else ast.iter_child_nodes(node)
        return set().union(*(self.reads(child, scope) for child in children if isinstance(child, ast.expr)))

    def union(self, table: dict[Variable, list[int]], variables: Iterable[Variable]) -> int:
        mask = bytearray(len(self.actions) // 8 + 1)
        for variable in variables:
            for i in table.get(variable, ()):
                mask[i >> 3] |= 1 << (i & 7)
        return int.from_bytes(mask, "little")

    def changing(self, variables: Iterable[Variable]) -> int:
        return self.union(self.writers, variables)

    def successors(self, state: State, attempt: Callable[[Any], State | None]) -> list[tuple[Any, State]]:
        """Legal (action, next state) pairs for the smallest subset found. ``attempt`` applies an action,
        returning None if it is illegal. ``state`` must be legal and must not meet the objective."""
        results: dict[int, State | None] = {}
        needed: dict[int, int] = {}  # action -> the actions rules 2 and 3 bring in with it

        def expand(i: int) -> int:
            if i not in needed:
                results[i] = attempt(self.actions[i])
                needed[i] = self.interferes(i) if results[i] is not None else self.enabling(i, state)
            return needed[i]

        best: list[int] | None = None
        for node, scope, used in self.goals:
            if boolean(evaluate(node, self.domain, state, scope)):
                continue
            chosen = pending = self.changing(used)
            while pending:
                added = 0
                for i in members(pending):
                    added |= expand(i)
                pending = added & ~chosen
                chosen |= added
            legal = [i for i in members(chosen) if results[i] is not None]
            if best is None or len(legal) < len(best):
                best = legal
            if len(best) <= 1:
                break
        return [(self.actions[i], results[i]) for i in best or []]

    def enabling(self, i: int, state: State) -> int:
        """Actions of which at least one must happen before illegal action ``i`` can become legal."""
        for node in self.domain.capabilities[self.actions[i].capability].requires:
            if not boolean(evaluate(node, self.domain, state, self.scopes[i])):
                return self.changing(self.reads(node, self.scopes[i]))
        return self.decides(i)  # a broken invariant or reference in the resulting state
