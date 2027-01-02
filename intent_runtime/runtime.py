"""Deterministic transition engine, bounded planner, and SQLite journal."""

from __future__ import annotations

import ast
import copy
import hashlib
import itertools
import json
import math
import sqlite3
import uuid
from collections import deque
from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from .independence import Independence, parts
from .language import (
    Capability,
    Checker,
    Cleanup,
    Domain,
    DomainError,
    Field,
    Input,
    Rejected,
    Scope,
    State,
    boolean,
    describe,
    evaluate,
    facts,
    integer,
    is_null,
    require,
)
from .solver import Unsupported, finished_state

ADOPT = "intent adopt"  # in the history, where a capability has its name; no name in a spec has a space

Values = Mapping[str, Any]  # what a real step returned, such as {"order.tracking": "1Z999"}


@dataclass(frozen=True)
class Action:
    capability: str
    bindings: tuple[tuple[str, str], ...]

    def __str__(self) -> str:
        return self.capability + "(" + ", ".join(f"{k}={v}" for k, v in self.bindings) + ")"


@dataclass(frozen=True)
class Goal:
    """An objective with parameters, such as ship_order, for one choice of records. Objectives without parameters
    are just given by name."""

    name: str
    bindings: tuple[tuple[str, str], ...]

    def __str__(self) -> str:
        return self.name + "(" + ", ".join(f"{k}={v}" for k, v in self.bindings) + ")"


Objective = str | Goal


@dataclass(frozen=True)
class Plan:
    actions: tuple[Action, ...]
    states_examined: int
    method: str = "full"  # how it was found: "full", "independence", "fill-order" or "clingo" (see plan)


class NoPlan(DomainError):
    """No legal plan exists within the explored state graph."""

    states_examined = 0


class SearchLimit(DomainError):
    """The search limit was reached; impossibility is not established."""


class Conflict(DomainError):
    """The state revision changed since planning."""


class StepFailed(DomainError):
    """A real step did not happen. The state is unchanged."""

    def __init__(self, action: Action, reason: str | None):
        super().__init__(f"{action} was not done: {reason or 'no reason given'}")
        self.action = action


class StepOpen(DomainError):
    """Nothing can change now: a real step is in progress, or its outcome is not known yet."""

    def __init__(self, attempt: Attempt):
        super().__init__(
            f"Nothing is recorded, because it is not known yet whether attempt {attempt.id}, {attempt.action}, was "
            "done. Try this again once that is settled"
        )
        self.attempt = attempt


class Blocked(NoPlan):
    """No legal plan exists without the steps that failed in this run."""

    def __init__(self, message: str, failures: Collection[StepFailed]):
        super().__init__(message)
        self.failures = tuple(failures)


def canonical(state: State) -> str:
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


def has_type(spec: Field, value: Any) -> bool:
    return {
        "int": type(value) is int,
        "str": type(value) is str,
        "bool": type(value) is bool,
        "enum": type(value) is str and value in spec.values,
        "ref": type(value) is str,
    }[spec.kind]


def validate_state(domain: Domain, state: State) -> None:
    require(type(state) is dict and set(state) == set(domain.entities), "State entity types do not match domain")
    for entity, fields in domain.entities.items():
        records = state[entity]
        require(type(records) is dict, f"{entity}: expected object keyed by IDs")
        for entity_id, record in records.items():
            require(type(entity_id) is str and bool(entity_id), f"{entity}: invalid ID")
            require(type(record) is dict and set(record) == set(fields), f"{entity}/{entity_id}: field mismatch")
            for name, spec in fields.items():
                value = record[name]
                if value is None:
                    require(spec.nullable, f"{entity}/{entity_id}.{name}: not nullable")
                    continue
                require(has_type(spec, value), f"{entity}/{entity_id}.{name}: invalid {spec.kind}")
                if spec.kind == "ref" and value not in state[spec.values[0]]:
                    # Data-dependent, like an invariant: an illegal state, not a spec error.
                    raise Rejected(f"{entity}/{entity_id}.{name}: missing referenced entity")
    for name, predicate in domain.invariants.items():
        if not boolean(evaluate(predicate, domain, state)):
            raise Rejected(f"Invariant violated: {name}")


def actions(domain: Domain, state: State):
    for cap in domain.capabilities.values():
        aliases = list(cap.parameters)
        choices = [sorted(state[entity]) for entity in cap.parameters.values()]
        for ids in itertools.product(*choices):
            yield Action(cap.name, tuple(zip(aliases, ids, strict=True)))


def transition(
    domain: Domain, state: State, action: Action, returned: Values | None = None
) -> tuple[State, list[dict[str, Any]]]:
    """Simulate an atomic transition. All RHS expressions read pre-state. Without ``returned``, the fields that
    a real step returns get a stand-in."""
    require(action.capability in domain.capabilities, "Unknown capability")
    cap = domain.capabilities[action.capability]
    bindings = dict(action.bindings)
    require(len(bindings) == len(action.bindings) and set(bindings) == set(cap.parameters), "Wrong capability bindings")
    scope = {}
    for alias, entity in cap.parameters.items():
        require(bindings[alias] in state[entity], f"Unknown {entity} ID: {bindings[alias]}")
        scope[alias] = (entity, bindings[alias])
    updates = updates_by(domain, state, cap, scope, str(action), returned)
    return updated(domain, state, updates), updates


def updates_by(
    domain: Domain, state: State, cap: Capability, scope: Scope, label: str, returned: Values | None = None
) -> list[dict[str, Any]]:
    """Check the preconditions, and work out what the effects would change."""
    for i, predicate in enumerate(cap.requires, 1):
        if not boolean(evaluate(predicate, domain, state, scope)):
            raise Rejected(f"{label}: precondition {i} failed")
    updates = []
    targets = set()
    for effect in cap.effects:
        alias, name = effect.target.split(".")
        entity, entity_id = scope[alias]
        target = (entity, entity_id, name)
        if target in targets:
            raise Rejected(f"{label}: aliased effects write the same field")
        targets.add(target)
        before = state[entity][entity_id].get(name)  # None: a new record does not have it yet
        if effect.returned and returned is not None:
            after = returned[effect.target]
        else:
            after = evaluate(effect.expression, domain, state, scope)
        if effect.operator == "+=":
            after = integer(before) + integer(after)
        elif effect.operator == "-=":
            after = integer(before) - integer(after)
        updates.append({"entity": entity, "id": entity_id, "field": name, "before": before, "after": after})
    return updates


def updated(domain: Domain, state: State, updates: list[dict[str, Any]]) -> State:
    """A copy of the state with the updates applied. It must be valid."""
    result = copy.deepcopy(state)
    for update in updates:
        result[update["entity"]].setdefault(update["id"], {})[update["field"]] = update["after"]
    validate_state(domain, result)
    return result


class WithNew(dict):
    """Records, and a new one that can be read but is not among them yet: rules about "every order" or "any
    order" in an input are about the others."""

    def __init__(self, records: Mapping[str, Any], new_id: str, new: dict[str, Any]):
        super().__init__(records)
        self.new_id, self.new = new_id, new

    def __missing__(self, key: str) -> dict[str, Any]:
        if key != self.new_id:
            raise KeyError(key)
        return self.new


def given_fields(domain: Domain, source: Input) -> dict[str, Field]:
    """What whoever reports this input has to give, such as ``order.quantity``, and its type."""
    fields = domain.entities[source.parameters[source.new]]
    return {f"{source.new}.{name}": spec for name, spec in fields.items() if f"{source.new}.{name}" not in source.sets}


def given_values(domain: Domain, source: Input, bindings: Mapping[str, str], given: Values) -> Values:
    """Everything that has to be given, with null for what is left out and may be empty."""
    fields = given_fields(domain, source)
    for name in given:
        require(name not in source.sets, f"{name} cannot be given, because {source.name} itself sets it")
        require(name in fields, f"{source.name} has no value {name}")
    for alias in bindings:
        require(alias in source.parameters, f"{source.name} has no parameter {alias}")
    missing = [
        f"{alias} (the ID of the {entity})" for alias, entity in source.parameters.items() if not bindings.get(alias)
    ]
    missing += [f"{n} ({describe(t)})" for n, t in fields.items() if given.get(n) is None and not t.nullable]
    require(not missing, f"{source.name} needs: {', '.join(missing)}")
    for name, spec in fields.items():
        value = given.get(name)
        require(value is None or has_type(spec, value), f"{name} must be {describe(spec)}, not {value!r}")
    return {name: given.get(name) for name in fields}


def arrival(
    domain: Domain, state: State, source: Input, bindings: Mapping[str, str], values: Values
) -> tuple[State, list[dict[str, Any]]]:
    """Apply an input, like transition does for an action. ``values`` come from given_values."""
    entity, new_id = source.parameters[source.new], bindings[source.new]
    require(new_id not in state[entity], f"{entity} {new_id} already exists")
    for alias, other in source.parameters.items():
        require(alias == source.new or bindings[alias] in state[other], f"Unknown {other} ID: {bindings[alias]}")
    record = {name.split(".")[1]: value for name, value in values.items()}
    view = {**state, entity: WithNew(state[entity], new_id, record)}
    scope = {alias: (other, bindings[alias]) for alias, other in source.parameters.items()}
    label = f"{source.name}({', '.join(f'{alias}={bindings[alias]}' for alias in source.parameters)})"
    updates = [
        {"entity": entity, "id": new_id, "field": name, "before": None, "after": value}
        for name, value in record.items()
    ]
    updates += updates_by(domain, view, source, scope, label)
    return updated(domain, state, updates), updates


def remove_old(
    domain: Domain, state: State, recent: set[tuple[str, str]]
) -> list[tuple[Cleanup, dict[str, str], list[dict[str, Any]]]]:
    """Apply each cleanup to all records it fits, changing ``state`` and giving the bindings and changes of each. It
    leaves alone what other records refer to, and the (entity, ID) pairs in ``recent``. The state must be validated
    afterwards: doing so for each record takes hours."""
    removals = []
    for cap in domain.cleanups.values():
        entity = cap.parameters[cap.old]
        in_use = {
            record[name]
            for other, fields in domain.entities.items()
            for name, spec in fields.items()
            if spec.kind == "ref" and spec.values[0] == entity
            for other_id, record in state[other].items()
            if (other, other_id) != (entity, record[name])
        }
        for old_id in sorted(state[entity]):
            if old_id in in_use or (entity, old_id) in recent:
                continue
            record, ties = state[entity][old_id], cap.ties
            bindings = {alias: old_id if alias == cap.old else record[ties[alias]] for alias in cap.parameters}
            scope = {alias: (other, bindings[alias]) for alias, other in cap.parameters.items()}
            if any(other_id not in state[other] for other, other_id in scope.values()):
                continue  # nothing is filled in, or something that is not an ID
            try:
                changes = updates_by(domain, state, cap, scope, cap.name)
            except Rejected:
                continue
            for change in changes:
                state[change["entity"]][change["id"]][change["field"]] = change["after"]
                recent.add((change["entity"], change["id"]))
            del state[entity][old_id]
            changes += [
                {"entity": entity, "id": old_id, "field": name, "before": value, "after": None}
                for name, value in record.items()
            ]
            removals.append((cap, bindings, changes))
    return removals


def fitted(
    domain: Domain, state: State, give: Values, drop: Collection[str], used: Collection[str]
) -> tuple[State, list[dict[str, Any]]]:
    """The records of a state from another spec, made to fit this one, and what that gives and drops. ``used`` are the
    kinds of records that are gone from the spec, if there ever were any. Anything lost or made up has to be in
    ``drop`` or ``give``."""
    for name, value in give.items():
        entity, _, field = name.partition(".")
        spec = domain.entities.get(entity, {}).get(field)
        require(spec is not None, f"{name} cannot be given, because it is not in the spec")
        require((entity, field) not in Checker(domain).returned, f"{name} cannot be given: only a real step returns it")
        require(
            not any(field in record for record in state.get(entity, {}).values()),
            f"{name} cannot be given, because it is not new",
        )
        require(has_type(spec, value), f"{name} must be {describe(spec)}, not {value!r}")
    for name in drop:
        entity, dot, field = name.partition(".")
        in_spec = entity in domain.entities and (not dot or field in domain.entities[entity])
        require(not in_spec, f"{name} cannot be dropped, because it is still in the spec")

    missing, changes = [], []
    for entity in [entity for entity in state if entity not in domain.entities]:
        if entity in used and entity not in drop:
            missing.append(f"{entity} is gone, with {len(state[entity])} records and all IDs used: --drop {entity}")
        changes += [
            {"entity": entity, "id": record_id, "field": name, "before": value, "after": None}
            for record_id, record in state[entity].items()
            for name, value in record.items()
        ]
    result: State = {entity: {} for entity in domain.entities}
    for entity, fields in domain.entities.items():
        records = state.get(entity, {})
        old = next(iter(records.values()), fields)  # all records of a kind have the same fields
        for name in [name for name in old if name not in fields]:
            lost = [
                {"entity": entity, "id": record_id, "field": name, "before": record[name], "after": None}
                for record_id, record in records.items()
                if record[name] is not None
            ]
            if lost and f"{entity}.{name}" not in drop:
                missing.append(f"{entity}.{name} is gone, and {len(lost)} records have it: --drop {entity}.{name}")
            changes += lost
        new = {name: give.get(f"{entity}.{name}") for name in fields if name not in old}
        for name, value in new.items():
            if value is None and not fields[name].nullable:
                missing.append(f"{entity}.{name} is new and can't be empty: --give {entity}.{name}=...")
        changes += [
            {"entity": entity, "id": record_id, "field": name, "before": None, "after": value}
            for record_id in records
            for name, value in new.items()
            if value is not None
        ]
        for record_id, record in records.items():
            result[entity][record_id] = {name: new[name] if name in new else record[name] for name in fields}
    require(not missing, "The records don't fit this spec yet:" + "".join(f"\n- {line}" for line in missing))
    try:
        validate_state(domain, result)
    except DomainError as exc:
        raise type(exc)(f"The records don't fit this spec. {exc}") from exc
    return result, changes


def unmet(domain: Domain, state: State) -> set[tuple[str, int, tuple]]:
    """The parts that do not hold of the objectives without parameters. Each starts with the name of its objective."""
    return {
        (name, id(node), tuple(scope.items()))
        for name, objective in domain.objectives.items()
        if name not in domain.objective_parameters
        for node, scope in parts(state, objective)
        if not boolean(evaluate(node, domain, state, scope))
    }


def returned_fields(domain: Domain, action: Action) -> dict[str, Field]:
    """What a real step has to return, such as ``order.tracking``, and its type."""
    cap = domain.capabilities[action.capability]
    targets = ((target, *target.split(".")) for target in cap.returns)
    return {target: domain.entities[cap.parameters[alias]][name] for target, alias, name in targets}


def returned_values(domain: Domain, action: Action, given: Any) -> Values:
    """The values that the action has to return, taken from ``given``. Raises DomainError if that is not
    possible. Anything else in ``given`` is ignored: the step has happened, so this is no time to be strict."""
    fields = returned_fields(domain, action)
    if fields:
        require(
            isinstance(given, Mapping),
            f"{', '.join(fields)} is missing: got {repr(given)[:200]} instead of named values",
        )
    for target, spec in fields.items():
        require(given.get(target) is not None, f"{target} is missing")
        wanted = describe(replace(spec, nullable=False))
        require(has_type(spec, given[target]), f"{target} is {repr(given[target])[:200]}, not {wanted}")
    return {target: given[target] for target in fields}


def condition(domain: Domain, state: State, objective: Objective) -> tuple[ast.expr, Scope]:
    """What has to hold, and the records that its parameters stand for."""
    name, bindings = (objective.name, objective.bindings) if isinstance(objective, Goal) else (objective, ())
    require(name in domain.objectives, f"Unknown objective: {name}")
    parameters, given = domain.objective_parameters.get(name, {}), dict(bindings)
    for alias in given:
        require(alias in parameters, f"Objective {name} has no parameter {alias}")
    missing = [f"{alias} (the ID of the {entity})" for alias, entity in parameters.items() if alias not in given]
    require(not missing, f"Objective {name} needs: {', '.join(missing)}")
    for alias, entity in parameters.items():
        require(given[alias] in state[entity], f"Unknown {entity} ID: {given[alias]}")
    return domain.objectives[name], {alias: (entity, given[alias]) for alias, entity in parameters.items()}


def achieved(domain: Domain, state: State, objective: Objective) -> bool:
    node, scope = condition(domain, state, objective)
    return boolean(evaluate(node, domain, state, scope))


def evaluations(domain: Domain, state: State) -> dict[str, bool]:
    return {name: boolean(evaluate(expr, domain, state)) for name, expr in domain.evaluations.items()}


Fill = tuple[str, str]  # (entity, field) that the objective requires to be non-null


def is_null_check(node: ast.expr, negated: bool) -> ast.Attribute | None:
    """The ``alias.field`` in ``alias.field == null`` (or ``!= null`` when negated), else None."""
    wanted = ast.NotEq if negated else ast.Eq
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], wanted)):
        return None
    left, right = node.left, node.comparators[0]
    subject = right if is_null(left) else left if is_null(right) else None
    return subject if isinstance(subject, ast.Attribute) else None


def goal_fills(node: ast.expr) -> set[Fill] | None:
    """Fields required by ``forall x in E: x.f != null`` (possibly several, joined by ``and``)."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
        parts = [goal_fills(value) for value in node.values]
        return None if None in parts else set().union(*parts)
    if isinstance(node, ast.Call) and node.func.id == "forall":
        alias, entity = node.args[0].left.id, node.args[0].comparators[0].id
        subject = is_null_check(node.args[1], negated=True)
        if subject is not None and subject.value.id == alias:
            return {(entity, subject.attr)}
    return None


def fill_order(domain: Domain, objective: Objective) -> dict[Fill, list[tuple[str, str]]] | None:
    """If the objective and every capability form a *fill domain*, return, for each goal field, the
    capabilities that fill it and the parameter they fill it through. Otherwise None.

    A fill domain is one where the objective only asks for fields to be non-null, and every capability
    makes exactly one assignment, ``set p.f = <non-null expression>``, to one of those fields, guarded by
    ``requires p.f == null``. Fields then go from null to a value exactly once, so every plan from a state
    has the same length (the number of goal fields still null), and any plan the planner finds is shortest.
    """
    fills = goal_fills(domain.objectives[objective.name if isinstance(objective, Goal) else objective])
    if not fills:
        return None
    fillers: dict[Fill, list[tuple[str, str]]] = {fill: [] for fill in fills}
    checker = Checker(domain)
    for cap in domain.capabilities.values():
        if len(cap.effects) != 1 or cap.effects[0].operator != "=":
            return None
        effect = cap.effects[0]
        alias, name = effect.target.split(".")
        fill = (cap.parameters[alias], name)
        guarded = any(
            (subject := is_null_check(node, negated=False)) is not None
            and (subject.value.id, subject.attr) == (alias, name)
            for node in cap.requires
        )
        known = frozenset().union(*(facts(node, True) for node in cap.requires))
        value = checker.type(effect.expression, cap.parameters, known)
        if fill not in fills or not guarded or value.nullable or value.kind == "null":
            return None
        fillers[fill].append((cap.name, alias))
    return fillers


def filling_actions(domain: Domain, state: State, fillers: dict[Fill, list[tuple[str, str]]]):
    """Actions that fill the first null goal field, in a fixed order: the reduced successor set."""
    for entity, name in sorted(fillers):
        for entity_id in sorted(state[entity]):
            if state[entity][entity_id][name] is not None:
                continue
            for cap_name, alias in fillers[(entity, name)]:
                cap = domain.capabilities[cap_name]
                choices = [[entity_id] if a == alias else sorted(state[e]) for a, e in cap.parameters.items()]
                for ids in itertools.product(*choices):
                    yield Action(cap_name, tuple(zip(cap.parameters, ids, strict=True)))
            return


SOLVERS = ("builtin", "clingo")


def plan(
    domain: Domain,
    start: State,
    objective: Objective,
    max_states: int = 10000,
    reduce: bool = True,
    solver: str = "builtin",
    time_limit: float = 60,
    exclude: Collection[Action] = (),
) -> Plan:
    """Shortest legal plan. Every step is a checked, legal transition, and none is in ``exclude``.

    The methods, in the order they are tried:

    - ``clingo``, only with ``solver="clingo"`` and nothing to exclude: gives fill domains to that solver
      (see solve_fills).
    - ``fill-order``: in a fill domain (see fill_order), tries goal fields in one fixed order, depth-first.
      Fills can depend on each other, so this may miss plans; if it finds none, the next method decides.
    - ``independence``: breadth-first, skipping redundant orderings of independent actions (see
      Independence). It finds a shortest plan whenever there is one, so its "no plan" is final.
    - ``full``, only with ``reduce=False``: breadth-first over every legal action.
    """
    require(max_states > 0, "Search limit must be positive")
    validate_state(domain, start)
    condition(domain, start, objective)  # reports an unknown objective or record
    require(solver in SOLVERS, f"Unknown solver: {solver}")
    require(time_limit > 0, "Time limit must be positive")
    examined = 0
    fillers = fill_order(domain, objective)
    if solver == "clingo" and fillers is not None and not exclude:
        solved = solve_fills(domain, start, objective, fillers, time_limit)
        if solved is not None:
            return solved

    def attempt(state: State, action: Action) -> State | None:
        try:
            return transition(domain, state, action)[0]
        except Rejected:
            return None

    def allowed(candidates):
        return (action for action in candidates if action not in exclude)

    def legal(state: State, candidates):
        return [(action, after) for action in allowed(candidates) if (after := attempt(state, action)) is not None]

    if not reduce:
        return search(domain, start, objective, max_states, lambda state: legal(state, actions(domain, state)))
    if fillers is not None:

        def fills(state: State):
            return legal(state, filling_actions(domain, state, fillers))

        try:
            found = search(domain, start, objective, max_states, fills, depth_first=True)
            return replace(found, method="fill-order")
        except NoPlan as exc:
            examined = exc.states_examined
    independence = Independence(domain, start, *condition(domain, start, objective), allowed(actions(domain, start)))

    def independent(state: State):
        return independence.successors(state, lambda action: attempt(state, action))

    # Knowing how far it is helps if one thing has to be done. With more of them, it says little and costs time.
    distance = independence.distance if independence.unmet(start) == 1 else None
    found = search(domain, start, objective, max_states, independent, distance=distance)
    return replace(found, states_examined=examined + found.states_examined, method="independence")


def solve_fills(domain: Domain, start: State, objective: Objective, fillers, time_limit: float) -> Plan | None:
    """Plan a fill domain with clingo. None means it could not settle the matter, so search instead.

    The plan is replayed here, so a wrong translation cannot produce an illegal one. NoPlan is different:
    it rests on the solver and the translation, since there is nothing to replay.
    """
    if achieved(domain, start, objective):
        return Plan((), 0, method="clingo")
    try:
        fills = finished_state(domain, start, fillers, time_limit)
    except Unsupported:
        return None
    except TimeoutError:
        raise SearchLimit(f"clingo stopped after {time_limit:g} seconds") from None
    if fills is None:
        raise NoPlan("No legal plan: clingo found no legal state in which the objective holds")

    def position(action: Action) -> tuple[str, str, str]:  # the same fixed order as filling_actions
        target = domain.capabilities[action.capability].effects[0].target
        alias, name = target.split(".")
        return domain.capabilities[action.capability].parameters[alias], name, dict(action.bindings)[alias]

    steps = sorted(
        (Action(cap, tuple(zip(domain.capabilities[cap].parameters, ids, strict=True))) for cap, ids in fills),
        key=position,
    )
    state = start
    try:
        for step in steps:
            state, _ = transition(domain, state, step)
    except Rejected:
        return None  # a legal finished state, but not reachable in this order
    return Plan(tuple(steps), 0, method="clingo") if achieved(domain, state, objective) else None


def search(
    domain: Domain,
    start: State,
    objective: Objective,
    max_states: int,
    successors,
    depth_first: bool = False,
    distance: Callable[[State], int | None] | None = None,
) -> Plan:
    """Graph search from ``start``; ``successors`` gives the legal (action, next state) pairs to try.

    Finds a shortest plan in any domain: states are examined in order of their steps so far plus ``distance``,
    which says how many more are needed at least (None: there is no way). Without it, that is breadth-first.
    Depth-first is used only where every plan has the same length (fill domains), so the first plan it finds is
    also shortest; it explores successors in the given order, so the result is deterministic."""
    key = canonical(start)
    frontiers = {0: deque([(start, key, (), False)])}  # by the least total number of steps known so far
    fewest = {key: 0}  # steps to each state that was seen
    examined = total = 0
    while frontiers:
        if total not in frontiers:
            total = min(frontiers)
        frontier = frontiers[total]
        state, key, path, measured = frontier.pop() if depth_first else frontier.popleft()
        if not frontier:
            del frontiers[total]
        if len(path) > fewest[key]:
            continue  # a shorter way was found since
        if distance and not measured:
            needed = distance(state)
            if needed is None:
                continue
            if len(path) + needed > total:
                frontiers.setdefault(len(path) + needed, deque()).append((state, key, path, True))
                continue
        if examined >= max_states:
            raise SearchLimit(f"Search stopped at {max_states} examined states")
        examined += 1
        if achieved(domain, state, objective):
            return Plan(path, examined)
        children = []
        for action, successor in successors(state):
            key = canonical(successor)
            if len(path) + 1 < fewest.get(key, math.inf):
                fewest[key] = len(path) + 1
                children.append((successor, key, path + (action,), False))
        # A stack pops last-in first, so push in reverse to explore the first successor first.
        if children:
            least = total if depth_first else max(total, len(path) + 1)
            frontiers.setdefault(least, deque()).extend(reversed(children) if depth_first else children)
    error = NoPlan(f"No legal plan after examining {examined} states")
    error.states_examined = examined
    raise error


CLASSIFICATIONS = {
    "achieved": "The objective already holds; nothing to do.",
    "unsatisfiable": "No sequence of legal actions reaches the objective.",
    "forced": "Exactly one legal action at every step: this objective is a script.",
    "free": "Several orders are possible and none of them dead-ends: a dependency graph would do.",
    "constrained": "Some legal actions make the objective unreachable: this needs planning.",
}


@dataclass(frozen=True)
class DeadEnd:
    """A legal action, taken after ``after``, from which the objective can no longer be reached."""

    after: tuple[Action, ...]
    action: Action


@dataclass(frozen=True)
class Analysis:
    objective: Objective
    classification: str
    states: int  # reachable states explored (exploration stops at states that meet the objective)
    live_states: int  # reachable states from which the objective can still be reached
    decision_points: int  # live states, short of the objective, with more than one legal action
    dead_ends: tuple[DeadEnd, ...]  # in breadth-first order of the state they are taken from
    plan: tuple[Action, ...]  # the shortest plan, identical to plan(reduce=False); the script when forced

    @property
    def summary(self) -> str:
        return CLASSIFICATIONS[self.classification]


def analyse(domain: Domain, start: State, objective: Objective, max_states: int = 10000) -> Analysis:
    """Explore the whole reachable state graph and classify how much the objective needs planning."""
    require(max_states > 0, "Search limit must be positive")
    validate_state(domain, start)
    condition(domain, start, objective)  # reports an unknown objective or record
    # Breadth-first, in the same order as plan(), so the first goal found gives the same plan.
    states, goal = [start], []
    parent: list[tuple[int, Action] | None] = [None]
    edges: list[list[tuple[Action, int]]] = []
    index = {canonical(start): 0}
    for current, state in enumerate(states):  # ``states`` grows while we iterate
        goal.append(achieved(domain, state, objective))
        edges.append([])
        if goal[current]:
            continue  # execution stops here, so what lies beyond is irrelevant
        for action in actions(domain, state):
            try:
                successor, _ = transition(domain, state, action)
            except Rejected:
                continue
            key = canonical(successor)
            if key not in index:
                if len(states) >= max_states:
                    raise SearchLimit(f"Analysis needs the whole state graph; stopped at {max_states} states")
                index[key] = len(states)
                states.append(successor)
                parent.append((current, action))
            edges[current].append((action, index[key]))

    # Live states: those with a path to a goal, found by walking edges backwards from the goals.
    incoming: list[list[int]] = [[] for _ in states]
    for source, outgoing in enumerate(edges):
        for _, target in outgoing:
            incoming[target].append(source)
    live = list(goal)
    frontier = deque(i for i, g in enumerate(goal) if g)
    while frontier:
        for source in incoming[frontier.popleft()]:
            if not live[source]:
                live[source] = True
                frontier.append(source)

    def path_to(i: int) -> tuple[Action, ...]:
        steps = []
        while parent[i] is not None:
            i, action = parent[i]
            steps.append(action)
        return tuple(reversed(steps))

    # Only live states matter: an executor that has already dead-ended has no decisions left.
    # Every ancestor of a live state is live, so path_to() of a live state stays in the live region.
    dead_ends, decision_points = [], 0
    for i, outgoing in enumerate(edges):
        if not live[i] or goal[i]:
            continue
        decision_points += len(outgoing) > 1
        dead_ends += [DeadEnd(path_to(i), action) for action, target in outgoing if not live[target]]

    first_goal = next((i for i, g in enumerate(goal) if g), None)
    if goal[0]:
        classification = "achieved"
    elif not live[0]:
        classification = "unsatisfiable"
    elif dead_ends:
        classification = "constrained"
    elif decision_points:
        classification = "free"
    else:
        classification = "forced"
    return Analysis(
        objective=objective,
        classification=classification,
        states=len(states),
        live_states=sum(live),
        decision_points=decision_points,
        dead_ends=tuple(dead_ends),
        plan=path_to(first_goal) if first_goal is not None else (),
    )


class Outcome(StrEnum):
    """What became of a real step. UNKNOWN means it may or may not have happened."""

    DONE = "done"
    NOT_DONE = "not-done"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Attempt:
    """One real step, recorded before it starts. It stays open until it is known to be done or not done."""

    id: int
    key: str  # sent to the handler; the same for every try of this attempt, and unique to it
    revision: int  # the state it starts from, which cannot change while the attempt is open
    action: Action
    outcome: Outcome | None  # None while open
    command: tuple[str, ...] | None  # what was run, if the handler is a command
    tries: int
    started_at: str
    ended_at: str | None  # when the handler last returned; None while it runs, or if the runtime died first
    settled_by: str | None  # "handler", "check", "repeat" or "person"
    error: str | None

    @property
    def lacks_value(self) -> bool:
        """The step is known to have been done, but is open because a value it returned is missing."""
        return self.outcome is None and (self.error or "").startswith(DONE_BUT)


DONE_BUT = "the step was done, but "  # starts the error of an attempt that lacks a value (see lacks_value)
ERROR_LIMIT = 4096  # characters of error output kept per attempt

# The index allows one open attempt at a time. The trigger freezes the state while there is one, so what the
# attempt predicted still holds when it ends; being in the database, it also stops versions of Intent that
# do not know about attempts.
ATTEMPTS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL,
        capability TEXT NOT NULL, bindings TEXT NOT NULL, command TEXT, tries INTEGER NOT NULL DEFAULT 1,
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, ended_at TEXT,
        outcome TEXT CHECK(outcome IN ('done', 'not-done')), settled_by TEXT, error TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_open_attempt ON attempts(outcome IS NULL) WHERE outcome IS NULL",
    """CREATE TRIGGER IF NOT EXISTS open_attempt_freezes_state BEFORE UPDATE ON runtime_state
    WHEN EXISTS (SELECT 1 FROM attempts WHERE outcome IS NULL)
    BEGIN SELECT RAISE(ABORT, 'a real step is in progress, or its outcome is not known yet'); END""",
)


class Journal:
    """Stores a snapshot and an append-only event per committed transition or input."""

    def __init__(
        self, filename: str | Path, specification: str, domain: Domain, seed: State, *, any_spec: bool = False
    ):
        """With ``any_spec``, it opens a database that exists and may belong to another spec. Nothing can then be read
        or changed before ``adopt``."""
        require(not any_spec or Path(filename).exists(), f"There is no database {filename}")
        self.connection = sqlite3.connect(filename, isolation_level=None)
        try:
            self._initialise(specification, domain, seed, any_spec)
        except BaseException:
            self.connection.close()
            raise

    def _initialise(self, specification: str, domain: Domain, seed: State, any_spec: bool) -> None:
        self.domain = domain
        self.digest = digest = hashlib.sha256(specification.encode()).hexdigest()
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS runtime_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                spec_hash TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                revision INTEGER PRIMARY KEY,
                name TEXT NOT NULL, capability TEXT NOT NULL,
                bindings TEXT NOT NULL, changes TEXT NOT NULL,
                committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        with self._transaction():
            row = self.connection.execute("SELECT spec_hash FROM runtime_state WHERE singleton=1").fetchone()
            if row is None:
                validate_state(domain, seed)
                self.connection.execute("INSERT INTO runtime_state VALUES(1, ?, 0, ?)", (digest, canonical(seed)))
            else:
                require(
                    any_spec or row[0] == digest,
                    "Database belongs to a different specification. To let it follow this one, use `intent adopt`",
                )

    @contextmanager
    def _transaction(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.connection.execute("COMMIT")
        except BaseException:
            with suppress(sqlite3.ProgrammingError):  # it may be closed already, if this is cleaned up late
                if self.connection.in_transaction:  # SQLite ends it by itself on some errors, such as a full disk
                    self.connection.execute("ROLLBACK")
            raise

    def snapshot(self) -> tuple[int, State]:
        digest, revision, state = self.connection.execute(
            "SELECT spec_hash, revision, state FROM runtime_state WHERE singleton=1"
        ).fetchone()
        require(
            digest == self.digest, "The database follows another spec since it was opened here; start again with that"
        )
        return revision, json.loads(state)

    def belongs_here(self) -> bool:
        """Whether the database follows the spec that this journal was opened with."""
        return self.connection.execute("SELECT spec_hash FROM runtime_state").fetchone()[0] == self.digest

    def adopt(self, give: Values | None = None, drop: Collection[str] = ()) -> bool:
        """Let the database follow the spec of this journal, which was opened with ``any_spec``. ``give`` has one value
        for all records for a new field, such as ``{"Order.priority": 0}``, and ``drop`` the fields and kinds of
        records that may be lost. Returns whether anything changed: not if it follows this spec already. Use
        effects.adopt instead, which also makes sure that no run is going on."""
        give = give or {}
        with self._transaction():
            if self.belongs_here():
                return False
            attempt = self.open_attempt()
            require(
                attempt is None,
                attempt
                and f"The database keeps its spec, because it is not known yet whether attempt {attempt.id}, "
                f"{attempt.action}, was done. Settle that first, with the old spec",
            )
            old, revision, text = self.connection.execute(
                "SELECT spec_hash, revision, state FROM runtime_state"
            ).fetchone()
            state = json.loads(text)
            # Also if they are all removed by now: a dropped kind of record takes its used IDs with it.
            used = {
                entity
                for entity in state.keys() - self.domain.entities.keys()
                if state[entity] or self._events("instr(changes, ?)", json.dumps({"entity": entity})[1:-1])
            }
            state, changes = fitted(self.domain, state, give, drop, used)
            bindings = {"from": old, "to": self.digest, "give": dict(give), "drop": sorted(drop)}
            self.connection.execute("UPDATE runtime_state SET spec_hash=?", (self.digest,))
            self._write(revision + 1, state, "SpecAdopted", ADOPT, bindings, changes)
        return True

    def _check_revision(self, expected_revision: int) -> State:
        revision, state = self.snapshot()
        if revision != expected_revision:
            raise Conflict(f"Expected revision {expected_revision}, found {revision}")
        return state

    def _apply(self, action: Action, expected_revision: int, returned: Values | None = None) -> int:
        """Write the action's new state and event. Only call this inside a transaction."""
        state = self._check_revision(expected_revision)
        if returned is None:
            transition(self.domain, state, action)  # if it is illegal as well, say that first
            self.require_no_returns([action])
        new_state, changes = transition(self.domain, state, action, returned or {})  # so never with a stand-in
        event = self.domain.capabilities[action.capability].event
        return self._write(expected_revision + 1, new_state, event, action.capability, dict(action.bindings), changes)

    def _write(self, revision: int, state: State, event: str, name: str, bindings: dict, changes: list) -> int:
        self._write_state(revision, state)
        self._write_event(revision, event, name, bindings, changes)
        return revision

    def _write_state(self, revision: int, state: State) -> None:
        self.connection.execute(
            "UPDATE runtime_state SET revision=?, state=? WHERE singleton=1", (revision, canonical(state))
        )

    def _write_event(self, revision: int, event: str, name: str, bindings: dict, changes: list) -> None:
        self.connection.execute(
            "INSERT INTO events(revision,name,capability,bindings,changes) VALUES (?,?,?,?,?)",
            (revision, event, name, json.dumps(bindings), json.dumps(changes)),
        )

    def take_in(self, name: str, bindings: Mapping[str, str], given: Values) -> tuple[dict[str, Any], bool]:
        """Record an input. Returns its event, and whether it is new: if the same thing was reported before,
        nothing changes and the event is the earlier one. Raises StepOpen during a real step; effects.report
        waits for it instead."""
        source = self.domain.inputs.get(name)
        require(source is not None, f"Unknown input: {name}")
        values = given_values(self.domain, source, bindings, given)
        self.keep_through_power_cuts()  # whoever reported it will not do so again
        with self._transaction():
            revision, state = self.snapshot()
            earlier = self._reported(source, bindings, values)
            if earlier is not None:
                return earlier, False
            self.require_not_removed(state, source.parameters, bindings)
            new_state, changes = arrival(self.domain, state, source, bindings, values)
            attempt = self.open_attempt()
            if attempt is not None:
                raise StepOpen(attempt)
            self._write(revision + 1, new_state, source.event, name, dict(bindings), changes)
        return self.events(revision + 1)[0], True

    def _reported(self, source: Input, bindings: Mapping[str, str], values: Values) -> dict[str, Any] | None:
        """The event of this input with the same new record, if there is one. It must have had the same values.
        That is not what the record holds now, which may have changed since."""
        entity, new_id = source.parameters[source.new], bindings[source.new]
        event = next(iter(self._events_about(entity, new_id)), None)
        if event is None or event["capability"] != source.name or event["bindings"].get(source.new) != new_id:
            return None
        before = event["bindings"] | {
            f"{source.new}.{change['field']}": change["after"]
            for change in event["changes"]
            if (change["entity"], change["id"]) == (entity, new_id)
        }
        now = {**bindings, **values}
        # The spec may have got more fields since, so what is not there counts as null.
        different = [f"{k} was {before.get(k)!r} and is now {v!r}" for k, v in now.items() if before.get(k) != v]
        require(not different, f"{entity} {new_id} was reported before, but {', '.join(different)}")
        return event

    def _events_about(self, entity: str, record_id: str) -> list[dict[str, Any]]:
        """The events that changed this record. This doesn't use the names of inputs and cleanups, which may not be
        the same any more in a changed spec."""
        # Changes are stored with these two first, and quotes inside a value are escaped, so this finds nothing else.
        return self._events("instr(changes, ?)", json.dumps({"entity": entity, "id": record_id})[1:-1])

    def require_not_removed(self, state: State, parameters: Mapping[str, str], bindings: Mapping[str, str]) -> None:
        """Say so if a record is not there any more. Its ID can't be used for a new one either, or old work that is
        reported again would be done again."""
        for alias, record_id in bindings.items():
            entity = parameters.get(alias)
            if entity is None or record_id in state[entity]:
                continue
            if events := self._events_about(entity, record_id):
                when = f"{events[-1]['committed_at']} UTC (revision {events[-1]['revision']})"
                raise DomainError(f"{entity} {record_id} was removed at {when}, and its ID can't be used again")

    def clean_up(self, unchanged_for: int, dry_run: bool = False) -> dict[str, list[str]]:
        """Remove what the cleanups of the spec allow, if it has not changed for this many days. Gives the IDs for each
        cleanup. All of it is removed, or nothing. Raises StepOpen during a real step; effects.between_steps waits for
        it instead."""
        require(self.domain.cleanups, "The spec has no cleanup, so nothing may be removed")
        require(unchanged_for >= 0, "The number of days must be 0 or more")
        removed: dict[str, list[str]] = {name: [] for name in self.domain.cleanups}
        before = f"-{unchanged_for} days"
        with self._transaction():
            revision, state = self.snapshot()
            # What never changed comes from the seed, and is at least as old as the first event.
            query = "SELECT 1 FROM events WHERE committed_at <= datetime('now', ?)"
            if self.connection.execute(query, (before,)).fetchone() is None:
                return removed
            # Filling in a new field for all records doesn't make them recent.
            later = self._events("committed_at > datetime('now', ?) AND capability != ?", before, ADOPT)
            recent = {(change["entity"], change["id"]) for event in later for change in event["changes"]}
            to_do = unmet(self.domain, state)
            removals = remove_old(self.domain, state, recent)
            try:
                validate_state(self.domain, state)
            except Rejected as exc:
                raise Rejected(f"Nothing is removed, because the result would be illegal. {exc}") from exc
            again = sorted({name for name, *_ in unmet(self.domain, state) - to_do})
            require(
                not again,
                f"Nothing is removed, because {', '.join(again)} relies on it: the next run would do that work again",
            )
            for cap, bindings, _ in removals:
                removed[cap.name].append(bindings[cap.old])
            if dry_run or not removals:
                return removed
            attempt = self.open_attempt()
            if attempt is not None:
                raise StepOpen(attempt)
            self._write_state(revision + len(removals), state)
            for number, (cap, bindings, changes) in enumerate(removals, revision + 1):
                self._write_event(number, cap.event, cap.name, bindings, changes)
        return removed

    def commit(self, action: Action, expected_revision: int, record_only: bool = False) -> int:
        """Record an action without doing anything real. Once a database has had real steps, that would mark
        work as done that was not, so it then takes ``record_only=True`` to say it is intended."""
        with self._transaction():
            require(
                record_only or not self.has_real_steps(),
                "This database is used for real steps; run it with its handlers, or work would be marked as done "
                "without being done",
            )
            return self._apply(action, expected_revision)

    def require_no_returns(self, actions: Iterable[Action]) -> None:
        """Refuse actions that return a value: recording one without a real step would mean making it up."""
        for action in actions:
            returns = self.domain.capabilities[action.capability].returns
            require(not returns, f"{action} returns {', '.join(returns)}, which only a real step can provide")

    def has_real_steps(self) -> bool:
        """Whether this database has ever been run with handlers."""
        query = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'"
        return self.connection.execute(query).fetchone() is not None

    def keep_through_power_cuts(self) -> None:
        """SQLite's default can lose the last commit."""
        self.connection.execute("PRAGMA synchronous=EXTRA")

    def allow_real_steps(self) -> None:
        """Prepare the database for real steps. This is permanent; see commit."""
        self.keep_through_power_cuts()  # an attempt must survive once its step starts
        with self._transaction():
            for statement in ATTEMPTS_SCHEMA:
                self.connection.execute(statement)

    def start(self, action: Action, expected_revision: int, command: tuple[str, ...] | None = None) -> Attempt:
        """Record that a real step is about to start. The action must be legal."""
        with self._transaction():
            transition(self.domain, self._check_revision(expected_revision), action)
            self.connection.execute(
                "INSERT INTO attempts(key,revision,capability,bindings,command) VALUES (?,?,?,?,?)",
                (
                    str(uuid.uuid4()),
                    expected_revision,
                    action.capability,
                    json.dumps(dict(action.bindings)),
                    json.dumps(command) if command else None,
                ),
            )
        return self.open_attempt()

    def retry(self, attempt: Attempt) -> None:
        """Record that an open attempt is about to be tried again, with the same key."""
        self._update_open(attempt, "tries=tries+1, ended_at=NULL")

    def unclear(self, attempt: Attempt, error: str) -> None:
        """Record why the attempt can't be settled yet. It stays open. Once the step is known to have been done,
        a later failure can't take that back, so the error keeps saying so."""
        known = self.open_attempt()
        if known is not None and known.lacks_value and not error.startswith(DONE_BUT):
            error = known.error
        self._update_open(attempt, "ended_at=CURRENT_TIMESTAMP, error=?", error[-ERROR_LIMIT:])

    def settle(self, attempt: Attempt, outcome: Outcome, settled_by: str, returned: Values | None = None) -> None:
        """Close an attempt. If the step was done, commit its predicted state and event at the same time, with
        the values it ``returned``."""
        if outcome is Outcome.DONE:
            returned = returned_values(self.domain, attempt.action, returned or {})
        require(outcome in (Outcome.DONE, Outcome.NOT_DONE), "An attempt can only be settled as done or not-done")
        with self._transaction():
            self._update_open(
                attempt,
                "outcome=?, settled_by=?, ended_at=COALESCE(ended_at, CURRENT_TIMESTAMP)",
                outcome.value,
                settled_by,
            )
            if outcome is Outcome.DONE:
                self._apply(attempt.action, attempt.revision, returned)

    def _update_open(self, attempt: Attempt, assignments: str, *values: str | None) -> None:
        updated = self.connection.execute(
            f"UPDATE attempts SET {assignments} WHERE id=? AND outcome IS NULL", (*values, attempt.id)
        )
        require(updated.rowcount == 1, f"Attempt {attempt.id} is not open")

    def open_attempt(self) -> Attempt | None:
        return next(iter(self._attempts("outcome IS NULL")), None)

    def attempts(self) -> list[Attempt]:
        return self._attempts("TRUE")

    def _attempts(self, condition: str) -> list[Attempt]:
        if not self.has_real_steps():
            return []
        rows = self.connection.execute(
            "SELECT id,key,revision,capability,bindings,outcome,command,tries,started_at,ended_at,settled_by,error "
            f"FROM attempts WHERE {condition} ORDER BY id"
        )
        return [
            Attempt(
                attempt_id,
                key,
                revision,
                Action(capability, tuple(json.loads(bindings).items())),
                Outcome(outcome) if outcome else None,
                tuple(json.loads(command)) if command else None,
                *rest,
            )
            for attempt_id, key, revision, capability, bindings, outcome, command, *rest in rows
        ]

    def events(self, since: int = 0) -> list[dict[str, Any]]:
        return self._events("revision >= ?", since)

    def _events(self, condition: str, *values: Any) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            f"SELECT revision,name,capability,bindings,changes,committed_at FROM events WHERE {condition} "
            "ORDER BY revision",
            values,
        )
        return [
            {
                "revision": rev,
                "event": name,
                "capability": capability,
                "bindings": json.loads(bindings),
                "changes": json.loads(changes),
                "committed_at": at,
            }
            for rev, name, capability, bindings, changes, at in rows
        ]

    def close(self) -> None:
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def run(
    journal: Journal,
    objective: Objective,
    max_states: int = 10000,
    max_conflicts: float = 3,
    solver: str = "builtin",
    time_limit: float = 60,
    execute: Callable[[Action, int], int] | None = None,
) -> list[Action]:
    """Resume from durable state and replan after concurrent modifications. Gives up after more than
    ``max_conflicts`` of those in a row, without an action in between.

    ``execute`` carries out one action at the given revision and returns the new one. By default actions are
    only recorded; see effects.run_with_handlers for doing real work. If it raises StepFailed, that action is
    ruled out for the rest of this run and the planner looks for another way; if there is none, this raises
    Blocked.
    """
    committed = []
    conflicts = 0
    failures: dict[Action, StepFailed] = {}
    while True:
        revision, state = journal.snapshot()
        try:
            proposed = plan(
                journal.domain, state, objective, max_states, solver=solver, time_limit=time_limit, exclude=failures
            )
        except (NoPlan, SearchLimit) as exc:
            if not failures:
                raise
            reasons = "".join(f"\n- {failure}" for failure in failures.values())
            if isinstance(exc, SearchLimit):
                raise SearchLimit(f"{exc}, looking for a way without the steps that failed:{reasons}") from exc
            raise Blocked(f"No legal plan without the steps that failed:{reasons}", failures.values()) from exc
        if not proposed.actions:
            return committed
        if execute is None:  # before recording anything, not halfway
            journal.require_no_returns(proposed.actions)
        try:
            for action in proposed.actions:
                revision = (execute or journal.commit)(action, revision)
                committed.append(action)
                conflicts = 0
        except StepFailed as failure:
            failures[failure.action] = failure
        except Conflict:
            conflicts += 1
            if conflicts > max_conflicts:
                raise
        # Recheck from the database rather than assuming success.
