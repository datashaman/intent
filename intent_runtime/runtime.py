"""Deterministic transition engine, bounded planner, and SQLite journal."""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import sqlite3
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .language import Domain, DomainError, Rejected, State, boolean, evaluate, integer, require


@dataclass(frozen=True)
class Action:
    capability: str
    bindings: tuple[tuple[str, str], ...]

    def __str__(self) -> str:
        return self.capability + "(" + ", ".join(f"{k}={v}" for k, v in self.bindings) + ")"


@dataclass(frozen=True)
class Plan:
    actions: tuple[Action, ...]
    states_examined: int


class NoPlan(DomainError):
    """No legal plan exists within the explored state graph."""


class SearchLimit(DomainError):
    """The search limit was reached; impossibility is not established."""


class Conflict(DomainError):
    """The state revision changed since planning."""


def canonical(state: State) -> str:
    return json.dumps(state, sort_keys=True, separators=(",", ":"))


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
                valid = {
                    "int": type(value) is int,
                    "str": type(value) is str,
                    "bool": type(value) is bool,
                    "enum": type(value) is str and value in spec.values,
                    "ref": type(value) is str,
                }[spec.kind]
                require(valid, f"{entity}/{entity_id}.{name}: invalid {spec.kind}")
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


def transition(domain: Domain, state: State, action: Action) -> tuple[State, list[dict[str, Any]]]:
    """Simulate an atomic transition. All RHS expressions read pre-state."""
    require(action.capability in domain.capabilities, "Unknown capability")
    cap = domain.capabilities[action.capability]
    bindings = dict(action.bindings)
    require(len(bindings) == len(action.bindings) and set(bindings) == set(cap.parameters), "Wrong capability bindings")
    scope = {}
    for alias, entity in cap.parameters.items():
        require(bindings[alias] in state[entity], f"Unknown {entity} ID: {bindings[alias]}")
        scope[alias] = (entity, bindings[alias])
    for i, predicate in enumerate(cap.requires, 1):
        if not boolean(evaluate(predicate, domain, state, scope)):
            raise Rejected(f"{action}: precondition {i} failed")
    updates = []
    targets = set()
    for effect in cap.effects:
        alias, name = effect.target.split(".")
        entity, entity_id = scope[alias]
        target = (entity, entity_id, name)
        if target in targets:
            raise Rejected(f"{action}: aliased effects write the same field")
        targets.add(target)
        before = state[entity][entity_id][name]
        after = evaluate(effect.expression, domain, state, scope)
        if effect.operator == "+=":
            after = integer(before) + integer(after)
        elif effect.operator == "-=":
            after = integer(before) - integer(after)
        updates.append({"entity": entity, "id": entity_id, "field": name, "before": before, "after": after})
    result = copy.deepcopy(state)
    for update in updates:
        result[update["entity"]][update["id"]][update["field"]] = update["after"]
    validate_state(domain, result)
    return result, updates


def achieved(domain: Domain, state: State, objective: str) -> bool:
    require(objective in domain.objectives, f"Unknown objective: {objective}")
    return boolean(evaluate(domain.objectives[objective], domain, state))


def evaluations(domain: Domain, state: State) -> dict[str, bool]:
    return {name: boolean(evaluate(expr, domain, state)) for name, expr in domain.evaluations.items()}


def plan(domain: Domain, start: State, objective: str, max_states: int = 10000) -> Plan:
    """Breadth-first search: shortest action count; each edge is a legal transition."""
    require(max_states > 0, "Search limit must be positive")
    validate_state(domain, start)
    queue = deque([(start, ())])
    visited = {canonical(start)}
    examined = 0
    while queue:
        if examined >= max_states:
            raise SearchLimit(f"Search stopped at {max_states} examined states")
        state, path = queue.popleft()
        examined += 1
        if achieved(domain, state, objective):
            return Plan(path, examined)
        for action in actions(domain, state):
            try:
                successor, _ = transition(domain, state, action)
            except Rejected:
                continue
            key = canonical(successor)
            if key not in visited:
                visited.add(key)
                queue.append((successor, path + (action,)))
    raise NoPlan(f"No legal plan after examining {examined} states")


class Journal:
    """Stores a snapshot and an append-only event per committed transition."""

    def __init__(self, filename: str | Path, specification: str, domain: Domain, seed: State):
        self.connection = sqlite3.connect(filename, isolation_level=None)
        try:
            self._initialise(specification, domain, seed)
        except BaseException:
            self.connection.close()
            raise

    def _initialise(self, specification: str, domain: Domain, seed: State) -> None:
        self.domain = domain
        digest = hashlib.sha256(specification.encode()).hexdigest()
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
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            row = self.connection.execute("SELECT spec_hash FROM runtime_state WHERE singleton=1").fetchone()
            if row is None:
                validate_state(domain, seed)
                self.connection.execute("INSERT INTO runtime_state VALUES(1, ?, 0, ?)", (digest, canonical(seed)))
            else:
                require(row[0] == digest, "Database belongs to a different specification; use a new database")
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def snapshot(self) -> tuple[int, State]:
        revision, state = self.connection.execute(
            "SELECT revision, state FROM runtime_state WHERE singleton=1"
        ).fetchone()
        return revision, json.loads(state)

    def commit(self, action: Action, expected_revision: int) -> int:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            revision, state = self.snapshot()
            if revision != expected_revision:
                raise Conflict(f"Expected revision {expected_revision}, found {revision}")
            new_state, changes = transition(self.domain, state, action)
            cap = self.domain.capabilities[action.capability]
            revision += 1
            self.connection.execute(
                "UPDATE runtime_state SET revision=?, state=? WHERE singleton=1", (revision, canonical(new_state))
            )
            self.connection.execute(
                "INSERT INTO events(revision,name,capability,bindings,changes) VALUES (?,?,?,?,?)",
                (revision, cap.event, action.capability, json.dumps(dict(action.bindings)), json.dumps(changes)),
            )
            self.connection.execute("COMMIT")
            return revision
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def events(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT revision,name,capability,bindings,changes,committed_at FROM events ORDER BY revision"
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


def run(journal: Journal, objective: str, max_states: int = 10000, max_conflicts: int = 3) -> list[Action]:
    """Resume from durable state and replan after concurrent modifications."""
    committed = []
    conflicts = 0
    while True:
        revision, state = journal.snapshot()
        proposed = plan(journal.domain, state, objective, max_states)
        if not proposed.actions:
            return committed
        try:
            for action in proposed.actions:
                revision = journal.commit(action, revision)
                committed.append(action)
        except Conflict:
            conflicts += 1
            if conflicts > max_conflicts:
                raise
            continue
        # Recheck from the database rather than assuming success.
