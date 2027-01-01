"""Draft a handlers file from what an MCP server says about its tools, for a person to finish."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from itertools import islice
from typing import Any

from .servers import Address, Program
from .tools import as_dict

TEXT_LIMIT = 200  # characters of a description, or of anything else the server says
DEPTH_LIMIT = 4  # how deep to look for places in an answer
PLACE_LIMIT = 30  # how many of them to list
SEARCH_LIMIT = 1000  # how many to look at, since a schema can refer to itself

INTRODUCTION = """\
# The tools of this MCP server, as a handlers file to finish. Everything is commented out.
# For each tool you need, remove the # in front of its settings. Then:
#
# - Replace CAPABILITY with the name of a capability in your spec.
# - Fill in where each argument comes from: "key", or a field such as "order.sku". If the tool takes a
#   reference number, even an optional one, give it "key", so that a check can find the step again. If not,
#   the key can go in a text, such as "{order.sku} (ref {key})". Lists can have values in them: ["order.sku"].
# - Arguments with a fixed value go in constants instead, such as constants = { service = "express" }.
# - If the capability returns values, say where they are: returns = { "order.tracking" = "number" }.
# - A tool that changes nothing can be the check of another step. Then found is the list of what it finds. If
#   that can have other things in it, such as similar ones, add contains_key = true. A tool that lists the newest
#   things is often better than a search, which may only look for something similar.
# - Or it can be a step of its own, with read_only = true and no found.
"""
STARTED = """\
# - If such a tool always finds new things at once, add empty = "not-done", so that an empty list means that the
#   step was not done. If it takes a while to find them, add keep_looking = 30, which is in seconds.
#
# The server runs in the directory of the handlers file. The descriptions come from the server, and Intent
# does not know whether they are true.
"""
ON_THE_WEB = """\
# - If such a tool takes a while to find new things, add keep_looking = 30, which is in seconds. Intent can't stop
#   this server, which may still do a step after Intent gave up on it. Only if it is always done and found within
#   that time, add empty = "not-done", so that an empty list means that the step was not done.
#
# A token command runs in the directory of the handlers file. The descriptions come from the server, and Intent
# does not know whether they are true.
"""


def draft(server: Program | Address, tools: Sequence[dict[str, Any]]) -> str:
    """A handlers file with every tool in it. All of it is commented out, whatever the server says."""
    introduction = INTRODUCTION + (ON_THE_WEB if isinstance(server, Address) else STARTED)
    return "\n".join([introduction, *("\n".join(table(server.settings, tool)) + "\n" for tool in tools)])


def table(server: Mapping[str, str | Sequence[str]], tool: dict[str, Any]) -> Iterator[str]:
    """The lines for one tool. Settings start with "#", and everything else with "# "."""
    hints, takes = as_dict(tool.get("annotations")), as_dict(tool.get("inputSchema"))
    arguments = {name: simple(about, takes) for name, about in as_dict(takes.get("properties")).items()}
    required = takes.get("required")
    needed = [name for name in arguments if type(required) is list and name in required]
    gives = as_dict(tool.get("outputSchema"))
    answer = list(islice(places(simple(gives, gives), gives), SEARCH_LIMIT))
    # A list inside a list, such as the tags of a parcel, is not the list of what it found.
    lists = [place for place, kind in answer if "array" in kind.split(" or ") and "0" not in place.split(".")]
    read_only = hints.get("readOnlyHint") is True
    check = read_only and (bool(lists) or not answer)  # a check needs a list, or an answer that is not described

    yield f"# {described(tool['name'], tool)}"
    for name, about in arguments.items():
        optional = "" if name in needed else "optional, "
        yield f"#   {described(f'{name} ({optional}{kind_of(about)})', about)}"
    if answer:
        yield "# Places in its answer:"
        yield from (f"#   {plain(place)} ({kind})" for place, kind in answer[:PLACE_LIMIT])
        if len(answer) > PLACE_LIMIT:
            yield "#   and more"
    if read_only:
        yield "# The server says that it changes nothing."
    if check and not answer:
        yield "# It does not describe its answer. If that is only text, replace found with contains_key = true, and do"
        yield "# not give the tool the key."
    yield "#[CAPABILITY.check]" if check else "#[CAPABILITY]"
    for name, value in server.items():
        yield f"#{name} = " + (quoted(value) if type(value) is str else f"[{', '.join(map(quoted, value))}]")
    yield f"#tool = {quoted(tool['name'])}"
    if arguments:  # if none is needed, which ones to give is a choice, so show them all
        empty = {name: '[""]' if arguments[name].get("type") == "array" else '""' for name in needed or arguments}
        yield "#arguments = { " + ", ".join(f"{key(name)} = {value}" for name, value in empty.items()) + " }"
    if check:
        yield f"#found = {quoted(lists[0] if len(lists) == 1 else '')}"
    elif read_only:
        yield "#read_only = true"
    elif hints.get("idempotentHint") is True:
        yield "# The server says that repeating a call does no harm. Only if you agree:"
        yield "#idempotent = true"


def places(schema: dict[str, Any], root: dict[str, Any], place: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    """Each place in an answer and its type: ("parcels", "array"), then ("parcels.0.number", "string")."""
    inside = as_dict(schema.get("properties")) or ({"0": schema["items"]} if "items" in schema else {})
    for name, about in inside.items():
        if "." in name:  # a path can't name it
            continue
        path, about = f"{place}.{name}" if place else name, simple(about, root)
        yield path, kind_of(about)
        if depth < DEPTH_LIMIT:
            yield from places(about, root, path, depth + 1)


def simple(schema: Any, root: dict[str, Any], depth: int = 0) -> dict[str, Any]:
    """A schema without references to other parts of ``root``, and without a choice such as "text or null"."""
    schema = as_dict(schema)
    for _ in range(DEPTH_LIMIT):
        reference = schema.get("$ref")
        if type(reference) is not str:
            break
        target: Any = root
        for part in reference[2:].split("/"):
            target = as_dict(target).get(part)
        schema = as_dict(target) | {name: value for name, value in schema.items() if name != "$ref"}
    choices = schema.get("anyOf", schema.get("oneOf"))
    if type(choices) is not list or depth == 2:
        return schema
    options = [simple(choice, root, depth + 1) for choice in choices]
    useful = [option for option in options if option.get("type") != "null"]
    only = useful[0] if len(useful) == 1 else {}
    kinds = list(dict.fromkeys(map(kind_of, options)))
    return {name: value for name, value in only.items() if name != "enum"} | schema | {"type": kinds}


def kind_of(schema: dict[str, Any]) -> str:
    """The type in a schema, in a few words."""
    if type(schema.get("enum")) is list:
        return plain("one of " + ", ".join(map(str, schema["enum"])))
    kinds = schema.get("type")
    return plain(" or ".join(map(str, kinds)) if type(kinds) is list else str(kinds or "any type"))


def described(name: str, about: dict[str, Any]) -> str:
    description = about.get("description")
    return f"{plain(name)}: {plain(description)}" if type(description) is str and description.strip() else plain(name)


def plain(text: str) -> str:
    """Text from the server on a single line, without anything that could end the comment or move the cursor."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT].rstrip() + "..."


def quoted(text: str) -> str:
    """A TOML string."""
    return '"' + "".join(c if c.isprintable() and c not in '"\\' else escaped(c) for c in text) + '"'


def escaped(character: str) -> str:
    code = ord(character)
    if 0xD800 <= code < 0xE000:  # half a character, which TOML can't have
        code = 0xFFFD
    return f"\\U{code:08x}"


def key(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else quoted(name)
