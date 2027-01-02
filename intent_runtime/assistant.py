"""What an assistant can ask Intent, as tools for the MCP server in serving.py.

The files are chosen when the server starts, and no tool takes a file name. The database is opened anew for each
call, like the command line does, so it may be replaced in the meantime.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .effects import Handler, RealSteps, Unsettled, check_handlers, real_steps, report
from .language import Domain, DomainError, Field, Input, describe, require
from .runtime import (
    ADOPT,
    Action,
    Attempt,
    Conflict,
    Goal,
    Journal,
    Objective,
    State,
    StepFailed,
    achieved,
    actions,
    evaluations,
    given_fields,
    plan,
)
from .serving import Refused, Serving, Tool

LIMIT = 20_000  # characters of records or history in an answer, which is some 7,000 tokens

WAIT = 30.0  # seconds that an input waits for somebody else's real step

ABOUT = """\
Intent keeps track of the domain "{domain}". It knows which steps are possible and which rules always hold, and it \
works out the steps for an objective by itself. Use `rules` to find out why something is not possible, and `plan` \
to see the steps for an objective. A step in a plan has not been done."""
ONLY_LOOKS = "Nothing here changes anything, so nobody should be told that a step was done because it is in a plan."
CAN_RUN = """\
`run` does the steps of a plan for real. Before that, show the steps to the person you work for and wait for their \
yes, unless they said that you don't have to ask. Only what `run` lists \
as done has been done. If it is not known whether a step was done, do not guess, and do not do it in another way: a \
person has to find out."""
CAN_REPORT = """\
The tools that begin with `input_` report what happened outside. Intent can't check whether that is true. So only \
report what you were told or saw yourself, and never something just to make a step possible."""


class Assistant:
    def __init__(
        self,
        source: str,
        domain: Domain,
        seed: State,
        options: dict[str, str | Path],
        max_states: int,
        handlers: Mapping[str, Handler] | None = None,
        inputs: Sequence[str] = (),
    ):
        """``options`` are those of the command line, such as --spec. A person may have to use them. Without
        ``handlers`` it can't do anything for real, and only the ``inputs`` named here can be reported."""
        self.source, self.domain, self.seed, self.max_states = source, domain, seed, max_states
        self.handlers, self.inputs = handlers, tuple(dict.fromkeys(inputs))
        if handlers is not None:
            check_handlers(domain, handlers)
        known = ", ".join(domain.inputs) or "none"
        for name in inputs:
            require(name in domain.inputs, f"Unknown input: {name}. The spec has: {known}")
        self.database = options["--db"]
        # With full paths, because nobody knows which directory the assistant started us in.
        given = (part for name, path in options.items() for part in (name, str(Path(path).absolute())))
        self.command = shlex.join(["intent", *given])
        self.open().close()  # report any mistake in the files now

    def serve(self) -> None:
        about = [ABOUT.format(domain=self.domain.name)]
        about += [CAN_RUN] if self.can_run else []
        about += [CAN_REPORT] if self.inputs else []
        about += [ONLY_LOOKS] if len(about) == 1 else []
        self.server = Serving(self.tools(), " ".join(about))
        self.server.run()

    @property
    def can_run(self) -> bool:
        return self.handlers is not None and bool(self.domain.objectives)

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
        text = {"type": "string"}
        wanted = {
            "objective": {"type": "string", "enum": list(self.domain.objectives)},
            "records": {
                "type": "object",
                "additionalProperties": text,
                "description": "Which records the objective is about, by ID, if it needs any.",
            },
            "without": {
                "type": "array",
                "items": text,
                "description": "Steps to leave out, written as in a plan, such as one that failed. The plan then looks "
                "for another way.",
            },
        }
        if self.domain.objectives:
            tools.append(
                Tool(
                    "plan",
                    "The shortest list of steps that meets an objective, for the state as it is now. It only looks, "
                    "and does none of them. No steps means that the objective is met already." + self.about_records(),
                    wanted,
                    self.answer(self.plan),
                    required=("objective",),
                )
            )
        what = "The latest changes, and the latest steps that were carried out for real, newest first."
        tools.append(Tool("history", what, one, self.answer(self.history)))
        if self.can_run:
            tools.append(
                Tool(
                    "run",
                    "Does the steps of a plan for real, in the outside world. First show the person the steps of this "
                    "plan and wait for their yes, even if they asked for the result already: they have not seen how it "
                    "will be done. Only skip that if they said that you don't have to ask. Give it exactly what `plan` "
                    "answered: objective, records, without, revision and steps. It does these steps and no others. If "
                    "the plan is not up to date, a step fails, or the remaining steps change, it stops, says why, and "
                    "gives a new plan, which needs a new yes.",
                    wanted
                    | {
                        "revision": {"type": "integer", "description": "The revision that the plan is for."},
                        "steps": {"type": "array", "items": text, "description": "All steps of the plan, in order."},
                    },
                    self.answer(self.run),
                    required=("objective", "revision", "steps"),
                    hints={"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
                )
            )
        return tools + [self.input_tool(self.domain.inputs[name]) for name in self.inputs]

    def input_tool(self, source: Input) -> Tool:
        entity = source.parameters[source.new]
        parameters = {
            alias: {"type": "string", "description": f"The ID of the {other} that it is about."}
            for alias, other in source.parameters.items()
        }
        parameters[source.new]["description"] = (
            f"The ID of the new {entity}. Use the one that it has outside, and do not make one up: that is how Intent "
            "can tell if the same thing is reported twice."
        )
        fields = given_fields(self.domain, source)
        parameters |= {name: schema(field) for name, field in fields.items()}

        def take_in(journal: Journal, /, **given: Any) -> dict[str, Any]:
            bindings = {name: value for name, value in given.items() if name in source.parameters}
            values = {name: value for name, value in given.items() if name not in bindings}
            event, is_new = report(journal, source.name, bindings, values, WAIT)
            return event | {"reported_before": not is_new}

        return Tool(
            f"input_{source.name}",
            f"Reports that something happened outside ({source.event}), which adds a new {entity}. `rules` says what "
            f"else it changes, under input {source.name}. Intent can't check whether it is true, and it can't be taken "
            "back. Reporting the same thing again changes nothing.",
            parameters,
            self.answer(take_in),
            required=(*source.parameters, *(name for name, field in fields.items() if not field.nullable)),
            hints={
                "readOnlyHint": False,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        )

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

    def proposed(self, journal: Journal, goal: Objective, without: Sequence[Action]) -> tuple[int, list[Action]]:
        revision, state = journal.snapshot()
        if isinstance(goal, Goal):
            journal.require_not_removed(state, self.domain.objective_parameters.get(goal.name, {}), dict(goal.bindings))
        return revision, list(plan(self.domain, state, goal, self.max_states, exclude=without).actions)

    def actions(self, journal: Journal, steps: Sequence[str]) -> list[Action]:
        """Find the actions that an assistant wants to do without."""
        known = {str(action): action for action in actions(self.domain, journal.snapshot()[1])} if steps else {}
        for step in steps:
            require(step in known, f"There is no step {step}, so it can't be left out")
        return [known[step] for step in steps]

    def plan(
        self, journal: Journal, objective: str, records: dict[str, str] | None = None, without: Sequence[str] = ()
    ) -> dict[str, Any]:
        revision, steps = self.proposed(journal, goal_from(objective, records), self.actions(journal, without))
        return {
            "objective": objective,
            **({"records": records} if records else {}),
            **({"without": list(without)} if without else {}),
            "revision": revision,
            "steps": [str(action) for action in steps],
            **self.unsettled(journal),
        }

    def run(
        self,
        journal: Journal,
        objective: str,
        revision: int,
        steps: list[str],
        records: dict[str, str] | None = None,
        without: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Do an approved plan. Says what was done, and if the objective is not met, why not and what is left."""
        goal, excluded = goal_from(objective, records), self.actions(journal, without)
        done: list[str] = []
        why, unsettled = None, {}
        try:
            with real_steps(journal, self.handlers) as real:
                try:
                    earlier = real.settle_earlier()
                    if earlier is None:
                        why = self.follow(journal, real, goal, excluded, revision, steps, done)
                    else:
                        why = (
                            f"It was not known yet whether an earlier step, {earlier.action}, was done. It turns out "
                            f"to be {earlier.outcome}, and that is recorded now. Nothing else was done"
                        )
                except StepFailed as exc:
                    why = str(exc)
                    without = [*without, str(exc.action)]
                except Unsettled as exc:
                    why = f"It is not known whether {exc.attempt.action} was done, and only a person can find out"
                    unsettled = self.unsettled(journal, exc.reason)
                except DomainError as exc:
                    why = str(exc)
            unsettled = unsettled or self.unsettled(journal)
            now, state = journal.snapshot()
            result = {"done": done, "revision": now, "achieved": achieved(self.domain, state, goal)}
        except (OSError, sqlite3.Error) as exc:
            raise Refused(f"{exc}. Done before that: {', '.join(done) or 'nothing'}") from None
        if result["achieved"] and why is None:
            return result
        result["why_stopped"] = why or "All steps were done, but something else came in, so there is more to do"
        if unsettled:
            return result | unsettled
        try:
            ask = "Nobody has seen this new plan yet. Show its steps and wait for a yes before you run it"
            return result | {"new_plan": self.plan(journal, objective, records, without), "what_now": ask}
        except DomainError as exc:
            return result | {"no_new_plan": str(exc)}

    def follow(
        self,
        journal: Journal,
        real: RealSteps,
        goal: Objective,
        without: Sequence[Action],
        revision: int,
        steps: list[str],
        done: list[str],
    ) -> str | None:
        """Do these steps and no others. Returns why it stopped before the last one, if it did."""
        now, left = self.proposed(journal, goal, without)
        if left and (now, [str(action) for action in left]) != (revision, steps):
            return "This is not the plan for the state as it is now. Nothing was done"
        while left:
            self.server.progress(len(done), len(steps), str(left[0]))
            try:
                now = real.execute(left[0], now)
            except Conflict:
                now, changed = self.proposed(journal, goal, without)
                if changed and changed != left:
                    return "Something came in from outside, and the remaining steps are not the same any more"
                left = changed
            else:
                done.append(str(left.pop(0)))
        return None

    def history(self, journal: Journal, record: str | None = None) -> dict[str, Any]:
        # Moving to another spec can change every record, too much to show. What was given and dropped says it all.
        events = (
            event | {"changes": [c for c in event["changes"] if c["id"] == record]}
            if event["capability"] == ADOPT
            else event
            for event in journal.events()
        )
        changes = [
            event
            for event in events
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

    def unsettled(self, journal: Journal, tried: str | None = None) -> dict[str, Any]:
        """What to know about a step that was started, if nobody has said yet whether it was done. ``tried`` is what we
        know after trying to find out."""
        attempt = journal.open_attempt()
        if attempt is None:
            return {}
        now = "Nothing else can be done until it is clear whether this step was done. "
        if tried is None:
            by_itself = "`run` with any plan" if self.can_run else "running any objective with its handlers"
            now += f"If it is still going on, wait. If not, {by_itself} settles it, if Intent can find out by itself. "
            now += "Otherwise a"
        else:
            now += "A"
        now += " person has to find out what really happened. Never guess: a wrong guess can do the step twice. "
        return {
            "unsettled": {
                "attempt": attempt.id,
                "step": str(attempt.action),
                "known": tried or attempt.error or "It has not finished, or it was interrupted",
                "what_now": f"{now}That person then runs: {self.settling(attempt)}",
            }
        }

    def settling(self, attempt: Attempt) -> str:
        values = "".join(f" --value {n}=..." for n in self.domain.capabilities[attempt.action.capability].returns)
        return f"{self.command} resolve {attempt.id} done{values} (or not-done)"


def goal_from(objective: str, records: dict[str, str] | None) -> Objective:
    return Goal(objective, tuple(records.items())) if records else objective


def schema(field: Field) -> dict[str, Any]:
    """A field that has to be given, as a JSON schema."""
    kind = {"int": "integer", "bool": "boolean"}.get(field.kind, "string")
    found = {"type": [kind, "null"] if field.nullable else kind}
    if field.kind == "enum":
        found["enum"] = [*field.values, *([None] if field.nullable else [])]
    return found | {"description": f"The ID of the {field.values[0]}." if field.kind == "ref" else describe(field)}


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
