"""Handlers that call a tool of an MCP server. docs/design-mcp-tools.md and docs/design-mcp-web.md explain the choices
made here."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

from .effects import NotDone, Step, Unclear
from .language import Domain, DomainError, require
from .mcp import NoAnswer, NotCalled, ToolError, returned, text
from .processes import with_output
from .runtime import Outcome, Values
from .servers import Address, Program

SAID_LIMIT = 1000  # characters kept of what a tool says about an error
FIRST_WAIT, LONGEST_WAIT = 1.0, 15.0  # seconds between two looks. Some services only allow a few a minute
NOTHING = object()


class NotYet(Unclear):
    """A lookup could not tell, but a later one may."""


class NotReached(NotDone):
    """The tool was not called, because of something that may pass, such as a broken connection."""


@dataclass(frozen=True)
class Tool:
    """A call to make: which tool, and where its arguments come from and its results go."""

    server: Program | Address
    name: str
    arguments: dict[str, Any]  # argument -> where its value comes from, see `fill`
    constants: dict[str, Any]
    returns: dict[str, str]  # returned field -> where it is in the result, such as "shipments.0.number"
    found: str | None = None  # only for a check: where the list of what it found is
    hints: dict[str, str] = field(default_factory=dict)  # hints that must not be false -> what we rely on

    @property
    def sends_key(self) -> bool:
        return "key" in self.names

    @property
    def names(self) -> list[str]:
        """Everything from the step that the arguments use."""
        return [name for wanted in self.arguments.values() for name in sources(wanted)]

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


def sources(wanted: Any) -> Iterator[str]:
    """The names of everything that an argument is made of. Raises DomainError if it is not made properly."""
    require(wanted != "", 'has no value yet: fill in "key", or a field such as "order.sku"')
    if type(wanted) in (list, dict) and wanted:
        for part in wanted.values() if type(wanted) is dict else wanted:
            yield from sources(part)
    elif type(wanted) is str:
        yield from (part for part, is_name in pieces(wanted) if is_name)
    else:
        raise DomainError(f"{wanted!r} does not come from the step. A fixed value goes in constants")


def fill(wanted: Any, values: Mapping[str, Any]) -> Any:
    """The value of an argument: "order.sku" is that value itself, "{order.sku} ({key})" is text with the values in
    it, and lists and tables can have both inside. Raises NotDone for an empty value in a text."""
    if type(wanted) is dict:
        return {name: fill(part, values) for name, part in wanted.items()}
    if type(wanted) is list:
        return [fill(part, values) for part in wanted]
    if wanted in values:
        return values[wanted]
    return "".join(as_text(part, values[part]) if is_name else part for part, is_name in pieces(wanted))


def pieces(text: str) -> list[tuple[str, bool]]:
    """Split a text into fixed parts and names, which are marked True. Without braces, all of it is a name."""
    if "{" not in text and "}" not in text:
        return [(text, True)]
    found = []
    for part in re.split(r"(\{\{|\}\}|\{[^{}]*\})", text):
        if part in ("{{", "}}"):
            found.append((part[0], False))
        elif part.startswith("{") and part.endswith("}"):
            found.append((part[1:-1], True))
        else:
            require("{" not in part and "}" not in part, f"{text!r} has a brace without a partner: use {{{{ or }}}}")
            found.append((part, False))
    require(any(is_name for _, is_name in found), f"{text!r} is a fixed value, which goes in constants")
    return found


def as_text(name: str, value: Any) -> str:
    if value is None:
        raise NotDone(f"{name} is empty, so it can't be part of a text")
    return json.dumps(value) if type(value) is bool else str(value)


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
    """Does a step, or checks one: gets to the server, calls the tool, and says what its answer means."""

    tool: Tool
    timeout: float
    failure: Outcome = Outcome.UNKNOWN  # what an error from the tool means
    check: Tool | None = None  # a check on the same server, looked over now and not when it is suddenly needed

    def call(self, step: Step) -> dict[str, Any]:
        """The tool's result. Raises NotDone or Unclear."""
        values = {"key": step.key}
        for alias, record in step.records.items():
            values |= {f"{alias}.{name}": value for name, value in record.items()}
        unknown = [source for source in self.tool.names if source not in values]
        if unknown:
            raise NotDone(f"the step has no {', '.join(unknown)}")
        arguments = fill(self.tool.arguments, values) | self.tool.constants
        with tempfile.TemporaryFile() as output:
            called_at = 0
            try:
                with self.tool.server.open(self.timeout, [step.lock_fd], output) as server:
                    tools = server.tools()
                    for tool in (self.tool, self.check):
                        if tool and (problem := tool.problem(tools)):
                            raise NotDone(problem)
                    # Not `tell`, because the server writes at the same position in the file.
                    called_at = os.fstat(output.fileno()).st_size
                    return server.call(self.tool.name, arguments)
            except NotCalled as exc:
                error = NotReached if self.tool.server.passes else NotDone
                raise error(with_output(str(exc), output)) from None
            except ToolError as exc:
                error = NotDone if self.failure is Outcome.NOT_DONE else Unclear
                raise error(f"{self.tool.name} failed: {str(exc)[:SAID_LIMIT]}") from None
            except NoAnswer as exc:
                # What it printed while starting says nothing about the call.
                raise Unclear(with_output(str(exc), output, start=called_at)) from None

    def __call__(self, step: Step) -> Values | None:
        result = self.call(step)
        return self.tool.values_from(returned(result)) if step.returns else None


@dataclass(frozen=True)
class LookUp:
    """Asks a tool whether a step happened. It did if the tool finds exactly one thing. Finding nothing only means
    that it did not if the handlers file says so, because many searches take a while to find new things. Anything
    else, such as a list that is not where it used to be, does not tell."""

    lookup: CallTool
    contains_key: bool = False  # only count what has the step's key in it
    empty: Outcome = Outcome.UNKNOWN  # what finding nothing means
    keep_looking: float = 0.0  # seconds to look again, if a later look may find it

    @property
    def needs_key(self) -> bool:
        return self.contains_key or self.lookup.tool.sends_key

    def __call__(self, step: Step) -> Outcome | Values:
        deadline, wait, looks = time.monotonic() + self.keep_looking, FIRST_WAIT, 0
        while True:
            last, looks = deadline - time.monotonic() < 0.001, looks + 1
            try:
                outcome = self.look(step)
                if outcome is not Outcome.NOT_DONE or last:
                    return outcome
            except NotYet as exc:
                if last:
                    tried = f". Looked {looks} times in {self.keep_looking:g} seconds" if looks > 1 else ""
                    raise Unclear(f"{exc}{tried}") from None
            time.sleep(max(0.0, min(wait, deadline - time.monotonic())))
            wait = min(2 * wait, LONGEST_WAIT)

    def look(self, step: Step) -> Outcome | Values:
        tool = self.lookup.tool
        try:
            result = self.lookup.call(step)
        except NotReached as exc:
            raise NotYet(str(exc)) from None
        except NotDone as exc:  # the lookup was not done, which says nothing about the step
            raise Unclear(str(exc)) from None
        except Unclear as exc:  # the tool failed, perhaps because it was asked too often
            raise NotYet(str(exc)) from None
        if tool.found is None:
            # The answer may be incomplete, so a key that is not in it proves nothing.
            if step.key in text(result) or step.key in json.dumps(result.get("structuredContent")):
                return Outcome.DONE
            raise NotYet(f"the key is not in the answer of {tool.name}, which may not show everything")
        answer = returned(result)
        found = look_up(answer, tool.found)
        if type(found) is not list:
            raise Unclear(f"{tool.name} did not return a list called {tool.found!r}")
        if not found:
            if self.empty is Outcome.UNKNOWN:
                raise NotYet(f"{tool.name} found nothing, which may only mean that it is too early")
            return self.empty
        if self.contains_key:
            found[:] = [item for item in found if step.key in json.dumps(item)]  # the values come from what is left
            if not found:
                raise NotYet(f"{tool.name} only found things without the key")
        if len(found) > 1:
            raise Unclear(f"{tool.name} found {len(found)}, so it is not clear which one is from this step")
        return tool.values_from(answer) or Outcome.DONE


def tool_from(settings: dict[str, Any], server: Program | Address, hints: dict[str, str]) -> Tool:
    """Read the settings of a call. Anything not about the call itself was dealt with before."""
    name = settings.get("tool")
    require(type(name) is str and name, "tool must be the name of a tool")
    arguments, returns = settings.get("arguments", {}), settings.get("returns", {})
    require(type(arguments) is dict, 'arguments must be a table, such as { reference = "key", sku = "order.sku" }')
    for argument, wanted in arguments.items():
        try:
            list(sources(wanted))
        except DomainError as exc:
            raise DomainError(f"argument {argument}: {exc}") from None
    valid = type(returns) is dict and all(type(place) is str and place for place in returns.values())
    require(valid, 'returns must be a table, such as { "order.tracking" = "number" }')
    constants = settings.get("constants", {})
    require(type(constants) is dict, 'constants must be a table, such as { service = "express" }')
    try:
        json.dumps(constants, allow_nan=False)
    except (TypeError, ValueError):
        require(False, "constants can't contain dates, times, inf or nan")
    both = sorted(set(arguments) & set(constants))
    require(not both, f"in both arguments and constants: {', '.join(both)}")
    found = settings.get("found")
    require(found is None or type(found) is str and found, 'found must be the place of a list, such as "shipments"')
    return Tool(server, name, arguments, constants, returns, found, hints)


def check_names(tool: Tool, domain: Domain, capability: str, complete: bool) -> None:
    """Compare a call with the spec. If ``complete``, it has to return everything the capability returns."""
    cap = domain.capabilities[capability]
    known = {f"{alias}.{name}" for alias, entity in cap.parameters.items() for name in ("id", *domain.entities[entity])}
    for argument, wanted in tool.arguments.items():
        for source in sources(wanted):
            require(
                source in known | {"key"},
                f"argument {argument}: {source!r} is not key, or a field such as {min(known)}. "
                "A fixed value goes in constants",
            )
    unknown = sorted(set(tool.returns) - set(cap.returns))
    require(not unknown, f"{capability} does not return {', '.join(unknown)}")
    missing = sorted(set(cap.returns) - set(tool.returns)) if complete else []
    require(not missing, f"returns has to say where to find {', '.join(missing)}")
