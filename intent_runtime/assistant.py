"""What an assistant can ask Intent, as tools for the MCP server in serving.py.

The files are chosen when the server starts, and no tool takes a file name. The database is opened anew for each
call, like the command line does, so it may be replaced in the meantime.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .language import Domain, DomainError
from .runtime import Attempt, Goal, Journal, Objective, State, achieved, evaluations, plan
from .serving import Refused, Serving, Tool

LIMIT = 20_000  # characters of records or history in an answer, which is some 7,000 tokens

INSTRUCTIONS = """\
Intent keeps track of the domain "{domain}". It knows which steps are possible and which rules always hold, and it \
works out the steps for an objective by itself. Use `rules` to find out why something is not possible, and `plan` \
to see the steps for an objective. Nothing here changes anything, so nobody should be told that a step was done \
because it is in a plan."""


class Assistant:
    def __init__(self, source: str, domain: Domain, seed: State, options: dict[str, str | Path], max_states: int):
        """``options`` are those of the command line, such as --spec. A person may have to use them."""
        self.source, self.domain, self.seed, self.max_states = source, domain, seed, max_states
        self.database = options["--db"]
        # With full paths, because nobody knows which directory the assistant started us in.
        given = (part for name, path in options.items() for part in (name, str(Path(path).absolute())))
        self.command = shlex.join(["intent", *given])
        self.open().close()  # report any mistake in the files now

    def serve(self) -> None:
        Serving(self.tools(), INSTRUCTIONS.format(domain=self.domain.name)).run()

    def open(self) -> Journal:
        return Journal(self.database, self.source, self.domain, self.seed)

    def tools(self) -> list[Tool]:
        one = {"record": {"type": "string", "description": "Only show what is about the record with this ID"}}
        tools = [
            Tool(
                "status",
                "The current state: all records, which objectives are met, and whether there is a step of which it is "
                "not known if it was done.",
                one,
                self.answer(self.status),
            ),
            Tool(
                "rules",
                "The specification: which records there are, what each step requires and changes, what can come in "
                "from outside, which rules always hold, and what each objective means.",
                {},
                lambda: self.source,
            ),
        ]
        if self.domain.objectives:
            tools.append(
                Tool(
                    "plan",
                    "The shortest list of steps that meets an objective, for the state as it is now. It only looks, "
                    "and does none of them. No steps means that the objective is met already." + self.about_records(),
                    {
                        "objective": {"type": "string", "enum": list(self.domain.objectives)},
                        "records": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                            "description": "Which records the objective is about, by ID, if it needs any.",
                        },
                    },
                    self.answer(self.plan),
                    required=("objective",),
                )
            )
        what = "The latest changes, and the latest steps that were carried out for real, newest first."
        return [*tools, Tool("history", what, one, self.answer(self.history))]

    def about_records(self) -> str:
        about = ""
        for name, parameters in self.domain.objective_parameters.items():
            needed = ", ".join(f"{alias} (the ID of the {entity})" for alias, entity in parameters.items())
            about += f" {name} needs records: {needed}."
        return about

    def answer(self, tool: Callable[..., dict[str, Any]]) -> Callable[..., str]:
        """Let a tool use the database, and turn what it finds into text."""

        def call(**arguments: Any) -> str:
            try:
                with self.open() as journal:
                    return json.dumps(tool(journal, **arguments), ensure_ascii=False)
            except (DomainError, OSError, sqlite3.Error) as exc:
                raise Refused(str(exc)) from None

        return call

    def status(self, journal: Journal, record: str | None = None) -> dict[str, Any]:
        revision, state = journal.snapshot()
        shown = state
        if record is not None:
            shown = {entity: {record: records[record]} for entity, records in state.items() if record in records}
            if not shown:
                raise Refused(f"There is no record with the ID {record}")
        shown, left_out = self.some(shown)
        whole = [name for name in self.domain.objectives if name not in self.domain.objective_parameters]
        return {
            "revision": revision,
            "state": shown,
            **left_out,
            "objectives": {name: achieved(self.domain, state, name) for name in whole},
            "evaluations": evaluations(self.domain, state),
            **self.unsettled(journal),
        }

    def some(self, state: State) -> tuple[State, dict[str, Any]]:
        """As many records as fit, divided fairly, and how many are left out."""
        shown, left, room = {}, {}, LIMIT
        # Those with the least to show go first, so the others can use the room that they don't need.
        sizes = {entity: len(json.dumps(records)) for entity, records in state.items()}
        for i, entity in enumerate(sorted(state, key=sizes.__getitem__)):
            records = list(state[entity].items())
            fitting, used = fit(records, room // (len(state) - i))
            shown[entity], room = dict(fitting), room - used
            if len(fitting) < len(records):
                left[entity] = len(records) - len(fitting)
        note = "These are too many to show. Use the argument record to see a certain one"
        return {entity: shown[entity] for entity in state}, {"left_out": left | {"note": note}} if left else {}

    def plan(self, journal: Journal, objective: str, records: dict[str, str] | None = None) -> dict[str, Any]:
        goal: Objective = Goal(objective, tuple(records.items())) if records else objective
        revision, state = journal.snapshot()
        steps = [str(action) for action in plan(self.domain, state, goal, self.max_states).actions]
        about = {"records": records} if records else {}
        return {"objective": objective, **about, "revision": revision, "steps": steps, **self.unsettled(journal)}

    def history(self, journal: Journal, record: str | None = None) -> dict[str, Any]:
        changes = [
            event
            for event in journal.events()
            if record is None or record in event["bindings"].values() or record in (c["id"] for c in event["changes"])
        ]
        attempts = [
            {
                "attempt": attempt.id,
                "step": str(attempt.action),
                "outcome": attempt.outcome or "not known yet",
                "started_at": attempt.started_at,
                "settled_by": attempt.settled_by,
                "error": attempt.error,
            }
            for attempt in journal.attempts()
            if record is None or record in dict(attempt.action.bindings).values()
        ]
        found = {"attempts": attempts[::-1], "changes": changes[::-1]}
        shown, _ = fit(found["attempts"], LIMIT // 2)
        latest = {"attempts": shown, "changes": fit(found["changes"], LIMIT // 2)[0]}
        older = {name: len(found[name]) - len(latest[name]) for name in found}
        return latest | ({"older_ones_left_out": older} if any(older.values()) else {})

    def unsettled(self, journal: Journal) -> dict[str, Any]:
        """What to know about a step that was started, if nobody has said yet whether it was done."""
        attempt = journal.open_attempt()
        if attempt is None:
            return {}
        return {
            "unsettled": {
                "attempt": attempt.id,
                "step": str(attempt.action),
                "known": attempt.error or "It has not finished, or it was interrupted",
                "what_now": "Nothing else can be done until it is clear whether this step was done. If it is still "
                "going on, wait. If not, running any objective with its handlers settles it, if Intent can find out by "
                "itself. Otherwise a person has to find out what really happened. Never guess: a wrong guess can do "
                f"the step twice. That person then runs: {self.settling(attempt)}",
            }
        }

    def settling(self, attempt: Attempt) -> str:
        values = "".join(f" --value {n}=..." for n in self.domain.capabilities[attempt.action.capability].returns)
        return f"{self.command} resolve {attempt.id} done{values} (or not-done)"


def fit(items: Iterable[Any], room: int) -> tuple[list[Any], int]:
    """The first items that fit in this many characters, but at least one. Also returns how many they take."""
    fitting, used = [], 0
    for item in items:
        size = len(json.dumps(item))
        if fitting and used + size > room:
            break
        fitting.append(item)
        used += size
    return fitting, used
