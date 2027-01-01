"""Handlers that call a tool of an MCP server. docs/design-mcp-tools.md explains the choices made here."""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .effects import NotDone, Step, Unclear
from .language import Domain, require
from .mcp import NoAnswer, NotCalled, Server, ToolError, returned
from .processes import with_output
from .runtime import Outcome, Values

SAID_LIMIT = 1000  # characters kept of what a tool says about an error
NOTHING = object()


@dataclass(frozen=True)
class Tool:
    """A call to make: which tool, and where its arguments come from and its results go."""

    server: tuple[str, ...]
    name: str
    arguments: dict[str, str]  # argument -> "key", or a field of a record such as "order.sku"
    constants: dict[str, Any]
    returns: dict[str, str]  # returned field -> where it is in the result, such as "shipments.0.number"
    found: str | None = None  # only for a check: where the list of what it found is
    hints: dict[str, str] = field(default_factory=dict)  # hints that must not be false -> what we rely on

    @property
    def sends_key(self) -> bool:
        return "key" in self.arguments.values()

    def problem(self, tools: list[dict[str, Any]]) -> str | None:
        """What is wrong with this call, going by the server's own description of its tools."""
        tool = next((tool for tool in tools if tool["name"] == self.name), None)
        if tool is None:
            return f"the server has no tool {self.name!r}, only: {', '.join(tool['name'] for tool in tools)}"
        hints = as_dict(tool.get("annotations"))
        for hint, relied_on in self.hints.items():
            if hints.get(hint) is False and not (hint == "idempotentHint" and hints.get("readOnlyHint") is True):
                return f"the server says that {self.name!r} is not {relied_on}"
        given = [*self.arguments, *self.constants]
        takes = as_dict(tool.get("inputSchema"))
        required = takes.get("required")
        missing = [name for name in required if name not in given] if type(required) is list else []
        if missing:
            return f"{self.name!r} also needs: {', '.join(map(str, missing))}"
        unknown = undescribed(takes, given)
        if unknown:
            return f"{self.name!r} has no argument {unknown[0]!r}"
        places = [*self.returns.values(), *([self.found] if self.found else [])]
        unknown = undescribed(
            as_dict(tool.get("outputSchema")), [place.split(".")[0] for place in places if place != "."]
        )
        if unknown:
            return f"{self.name!r} does not return {unknown[0]!r}"
        return None

    def values_from(self, answer: Any) -> Values:
        """The returned values that are in the answer. Any that are missing are left out."""
        values = {name: look_up(answer, place) for name, place in self.returns.items()}
        return {name: value for name, value in values.items() if value is not NOTHING}


def as_dict(value: Any) -> dict[str, Any]:
    return value if type(value) is dict else {}


def undescribed(schema: dict[str, Any], names: list[str]) -> list[str]:
    """The names that a schema does not have, if it lists them all. Servers often ignore an argument they don't
    know, and a lookup without its reference could find anything."""
    properties = schema.get("properties")
    if type(properties) is not dict or schema.get("additionalProperties"):
        return []
    return [name for name in names if name not in properties]


def look_up(answer: Any, place: str) -> Any:
    """Follow a path such as "shipments.0.number", or "." for the whole answer. NOTHING if it is not there."""
    for part in [] if place == "." else place.split("."):
        if type(answer) is dict and part in answer:
            answer = answer[part]
        elif type(answer) is list and part.isdecimal() and int(part) < len(answer):
            answer = answer[int(part)]
        else:
            return NOTHING
    return answer


@dataclass(frozen=True)
class CallTool:
    """Does a step, or checks one: starts the server, calls the tool, and says what its answer means."""

    tool: Tool
    directory: Path
    timeout: float
    failure: Outcome = Outcome.UNKNOWN  # what an error from the tool means
    check: Tool | None = None  # a check on the same server, looked over now and not when it is suddenly needed

    def call(self, step: Step) -> Any:
        """The tool's answer. Raises NotDone or Unclear."""
        values = {"key": step.key}
        for alias, record in step.records.items():
            values |= {f"{alias}.{name}": value for name, value in record.items()}
        unknown = [source for source in self.tool.arguments.values() if source not in values]
        if unknown:
            raise NotDone(f"the step has no {', '.join(unknown)}")
        arguments = {name: values[source] for name, source in self.tool.arguments.items()} | self.tool.constants
        with tempfile.TemporaryFile() as output:
            try:
                options = {"timeout": self.timeout, "pass_fds": [step.lock_fd], "stderr": output}
                with Server(self.tool.server, self.directory, **options) as server:
                    tools = server.tools()
                    for tool in (self.tool, self.check):
                        if tool and (problem := tool.problem(tools)):
                            raise NotCalled(problem)
                    return returned(server.call(self.tool.name, arguments))
            except NotCalled as exc:
                raise NotDone(with_output(str(exc), output)) from None
            except ToolError as exc:
                error = NotDone if self.failure is Outcome.NOT_DONE else Unclear
                raise error(f"{self.tool.name} failed: {str(exc)[:SAID_LIMIT]}") from None
            except NoAnswer as exc:
                raise Unclear(with_output(str(exc), output)) from None

    def __call__(self, step: Step) -> Values | None:
        answer = self.call(step)
        return self.tool.values_from(answer) if step.returns else None


@dataclass(frozen=True)
class LookUp:
    """Asks a tool whether a step happened. It did if the tool finds exactly one thing, and it did not if the
    tool finds nothing. Anything else, such as a list that is not where it used to be, does not tell."""

    lookup: CallTool

    def __call__(self, step: Step) -> Outcome | Values:
        tool = self.lookup.tool
        try:
            answer = self.lookup.call(step)
        except NotDone as exc:  # the lookup was not done, which says nothing about the step
            raise Unclear(str(exc)) from None
        found = look_up(answer, tool.found)
        if type(found) is not list:
            raise Unclear(f"{tool.name} did not return a list called {tool.found!r}")
        if len(found) > 1:
            raise Unclear(f"{tool.name} found {len(found)}, so it is not clear which one is from this step")
        if not found:
            return Outcome.NOT_DONE
        return tool.values_from(answer) or Outcome.DONE


def tool_from(settings: dict[str, Any], server: tuple[str, ...], hints: dict[str, str], check: bool = False) -> Tool:
    """Read the settings of a call. Anything not about the call itself was dealt with before."""
    name = settings.get("tool")
    require(type(name) is str and name, "tool must be the name of a tool")
    for setting in ("arguments", "returns"):
        table = settings.get(setting, {})
        valid = type(table) is dict and all(type(value) is str and value for value in table.values())
        example = (
            '{ reference = "key", sku = "order.sku" }' if setting == "arguments" else '{ "order.tracking" = "number" }'
        )
        require(valid, f"{setting} must be a table, such as {example}")
    constants = settings.get("constants", {})
    require(type(constants) is dict, 'constants must be a table, such as { service = "express" }')
    try:
        json.dumps(constants, allow_nan=False)
    except (TypeError, ValueError):
        require(False, "constants can't contain dates, times, inf or nan")
    arguments = settings.get("arguments", {})
    both = sorted(set(arguments) & set(constants))
    require(not both, f"in both arguments and constants: {', '.join(both)}")
    found = settings.get("found")
    if check:
        require(type(found) is str and found, 'a check needs found, such as "shipments": the list of what it finds')
    return Tool(server, name, arguments, constants, settings.get("returns", {}), found, hints)


def check_names(tool: Tool, domain: Domain, capability: str, complete: bool) -> None:
    """Compare a call with the spec. If ``complete``, it has to return everything the capability returns."""
    cap = domain.capabilities[capability]
    known = {f"{alias}.{name}" for alias, entity in cap.parameters.items() for name in ("id", *domain.entities[entity])}
    for argument, source in tool.arguments.items():
        require(
            source in known | {"key"}, f"argument {argument}: {source!r} is not key, or a field such as {min(known)}"
        )
    unknown = sorted(set(tool.returns) - set(cap.returns))
    require(not unknown, f"{capability} does not return {', '.join(unknown)}")
    missing = sorted(set(cap.returns) - set(tool.returns)) if complete else []
    require(not missing, f"returns has to say where to find {', '.join(missing)}")
