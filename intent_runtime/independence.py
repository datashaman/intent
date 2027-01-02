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

Actions that can never happen are left out from the start (see ``possible``). Otherwise every finished record
slows the search down: to rule 3, undoing old work would look like a way to make such an action legal.
"""

from __future__ import annotations

import ast
import copy
import itertools
import math
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from .language import Domain, DomainError, Scope, State, binder, boolean, evaluate, facts

Variable = tuple[str, str, str]  # (entity, record ID, field)
COMBINATIONS = 64  # of field values to try, before assuming that a precondition can hold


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

    def __init__(self, domain: Domain, state: State, objective: str, actions: Iterable[Any]):
        self.domain, self.state = domain, state
        self.changeable = {
            (cap.parameters[alias], name)
            for cap in domain.capabilities.values()
            for alias, name in (effect.target.split(".") for effect in cap.effects)
        }
        self.actions: list[Any] = []
        self.scopes: list[Scope] = []
        self.writes: list[set[Variable]] = []
        for action, scope, targets in self.possible(actions):
            self.actions.append(action)
            self.scopes.append(scope)
            self.writes.append(set(targets))
        self.goals = [
            (node, scope, self.reads(node, scope)) for node, scope in self.parts(domain.objectives[objective])
        ]
        self.index()

    def index(self) -> None:
        rules: dict[Variable, set[Variable]] = {}  # variable -> everything read by the invariants that read it
        for invariant in self.domain.invariants.values():
            for node, scope in self.parts(invariant):
                used = self.reads(node, scope)
                for variable in used:
                    rules.setdefault(variable, set()).update(used)
        self.writers: dict[Variable, int] = {}
        readers: dict[Variable, int] = {}
        self.outcome_reads: list[set[Variable]] = []  # what decides whether the resulting state is legal
        all_reads: list[set[Variable]] = []
        for i, action in enumerate(self.actions):
            cap, scope, written = self.domain.capabilities[action.capability], self.scopes[i], self.writes[i]
            values: set[Variable] = set()
            for effect in cap.effects:
                values |= self.reads(effect.expression, scope)
                if effect.operator != "=":
                    alias, name = effect.target.split(".")
                    values.add((*scope[alias], name))
            checked = set().union(*(rules.get(variable, set()) for variable in written))
            self.outcome_reads.append(values | (checked - written))
            all_reads.append(values.union(checked, *(self.reads(node, scope) for node in cap.requires)))
            for variable in written:
                self.writers[variable] = self.writers.get(variable, 0) | 1 << i
            for variable in all_reads[i]:
                readers[variable] = readers.get(variable, 0) | 1 << i
        self.interferes = [
            self.changing(all_reads[i] | self.writes[i]) | self.union(readers, self.writes[i])
            for i in range(len(self.actions))
        ]

    def possible(self, actions: Iterable[Any]) -> list[tuple[Any, Scope, list[Variable]]]:
        """The actions that might happen, with their scopes and the variables they write.

        Starts with the values that fields have now, and adds what the possible actions set, until nothing
        changes. Each field is looked at by itself, so this can keep an action that never happens, but never
        drops one that could."""
        found, waiting = {}, []
        for i, action in enumerate(actions):
            cap = self.domain.capabilities[action.capability]
            scope = {alias: (cap.parameters[alias], record) for alias, record in action.bindings}
            targets = [(*scope[alias], name) for alias, name in (e.target.split(".") for e in cap.effects)]
            if len(set(targets)) == len(targets):
                waiting.append((i, action, scope, targets, [(node, self.reads(node, scope)) for node in cap.requires]))
        values: dict[Variable, list[Any] | None] = {}  # only what differs from now; None: it could be anything
        trial = copy.deepcopy(self.state)
        growing = True
        while growing:
            growing, still_waiting = False, []
            for candidate in waiting:
                i, action, scope, targets, requires = candidate
                # In source order, because a precondition may rely on a null guard in an earlier one.
                if not all(self.can_hold(node, scope, used, values, trial) for node, used in requires):
                    still_waiting.append(candidate)
                    continue
                found[i] = (action, scope, targets)
                growing = True
                for target, effect in zip(targets, self.domain.capabilities[action.capability].effects, strict=True):
                    known = values.setdefault(target, [self.value(target)])
                    if effect.operator != "=" or self.reads(effect.expression, scope):
                        values[target] = None
                    elif known is not None:
                        try:
                            value = evaluate(effect.expression, self.domain, self.state, scope)
                        except DomainError:  # a null: can_hold only assumed that the guard against it holds
                            continue
                        if value not in known:
                            known.append(value)
            waiting = still_waiting
        return [found[i] for i in sorted(found)]

    def value(self, variable: Variable) -> Any:
        entity, record, name = variable
        return self.state[entity][record][name]

    def can_hold(self, node: ast.expr, scope: Scope, used: set[Variable], values, trial: State) -> bool:
        """False if ``node`` is false for every combination of the values its fields can have. ``trial`` is a
        copy of the state to try them in. What earlier calls left there doesn't matter: this sets every field
        that ``node`` reads and that can change."""
        variables = sorted(used)
        choices = [values.get(variable, [self.value(variable)]) for variable in variables]
        if None in choices or math.prod(map(len, choices)) > COMBINATIONS:
            return True
        try:
            for combination in itertools.product(*choices):
                for (entity, record, name), value in zip(variables, combination, strict=True):
                    trial[entity][record][name] = value
                if boolean(evaluate(node, self.domain, trial, scope)):
                    return True
            return False
        except DomainError:  # a null that an earlier precondition guards against, in some other combination
            return True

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

    @staticmethod
    def union(table: dict[Variable, int], variables: Iterable[Variable]) -> int:
        mask = 0
        for variable in variables:
            mask |= table.get(variable, 0)
        return mask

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
                needed[i] = self.interferes[i] if results[i] is not None else self.enabling(i, state)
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
        return self.changing(self.outcome_reads[i])  # a broken invariant or reference in the resulting state
