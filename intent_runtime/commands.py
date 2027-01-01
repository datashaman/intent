"""Handlers that run commands, and the TOML file that lists all handlers."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .effects import RECORD_ONLY, Handler, NotDone, Step, Unclear
from .language import Domain, DomainError, require
from .processes import stop, with_output
from .runtime import Outcome, Values
from .servers import Address, Program
from .tools import CallTool, LookUp, check_names, tool_from
from .web import address

DEFAULT_TIMEOUT = 60.0  # seconds
OUTPUT_LIMIT = 1_000_000  # bytes read of what a command prints as an answer
GRACE = 5.0  # seconds between asking a command to stop and killing it


@dataclass(frozen=True)
class Command:
    """Runs a program, directly and never through a shell, with the step as JSON on its standard input."""

    argv: tuple[str, ...]
    directory: Path  # where to run it
    timeout: float = DEFAULT_TIMEOUT

    def run(self, step: Step, stdout, stderr, pass_fds: tuple[int, ...] = ()) -> int:
        """Returns the exit code, which is negative if a signal ended it. Raises OSError if it could not start
        and subprocess.TimeoutExpired if it had to be stopped."""
        # A file and not a pipe, so a command that ignores its input cannot block or break us.
        with tempfile.TemporaryFile() as stdin:
            stdin.write(json.dumps(payload(step)).encode())
            stdin.seek(0)
            process = subprocess.Popen(
                self.argv,
                cwd=self.directory,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                env={**os.environ, "INTENT_KEY": step.key, "INTENT_LOCK_FD": str(step.lock_fd)},
                pass_fds=pass_fds,
                start_new_session=True,  # its own process group, so that stopping it stops its children too
            )
        try:
            return process.wait(self.timeout)
        except BaseException:  # a timeout, or Ctrl-C
            stop(process, GRACE)
            raise


def payload(step: Step) -> dict[str, Any]:
    return {
        "key": step.key,
        "capability": step.action.capability,
        "bindings": dict(step.action.bindings),
        "records": step.records,
        "changes": step.changes,
        "returns": list(step.returns),
    }


@dataclass(frozen=True)
class Perform:
    """Does a step: exit code 0 means done. If the step returns values, the command prints them as JSON."""

    command: Command
    failure: Outcome = Outcome.UNKNOWN  # what any other exit code means

    def __call__(self, step: Step) -> Any:
        # Files and not pipes, so that we don't wait for background processes which keep them open.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as values:
            stdout = values if step.returns else output
            try:
                code = self.command.run(step, stdout, output, pass_fds=(step.lock_fd,))
            except subprocess.TimeoutExpired:
                raise Unclear(
                    with_output(f"timed out after {self.command.timeout:g} seconds", output, values)
                ) from None
            except OSError as exc:
                raise NotDone(f"could not start {self.command.argv[0]}: {exc.strerror or exc}") from None
            if code < 0:
                raise Unclear(with_output(f"killed by signal {-code}", output, values))
            if code > 0:
                error = NotDone if self.failure is Outcome.NOT_DONE else Unclear
                raise error(with_output(f"exit code {code}", output, values))
            return json_from(values) if step.returns else None


def json_from(file) -> Any:
    """What a command printed, as JSON. If it isn't JSON, the text itself, to show what was wrong with it."""
    file.seek(0)
    text = file.read(OUTPUT_LIMIT).decode(errors="replace").strip()
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


@dataclass(frozen=True)
class Check:
    """Asks whether a step happened. The command must say so in words, because scripts that merely break also
    exit with a code such as 1. If the step returns values, they follow as JSON: done {"order.tracking": "1Z"}."""

    command: Command

    def __call__(self, step: Step) -> Outcome | Values:
        with tempfile.TemporaryFile() as output:
            code = self.command.run(step, output, None)
            output.seek(0)
            answer = output.read(OUTPUT_LIMIT).decode(errors="replace").strip()
        if code != 0:
            return Outcome.UNKNOWN
        word, _, rest = answer.partition(" ")
        if step.returns and word == Outcome.DONE and rest:
            try:
                values = json.loads(rest)
            except (ValueError, RecursionError):
                values = None
            return values if isinstance(values, dict) else Outcome.DONE  # done, but the values are missing
        return Outcome(answer)


def load_handlers(path: str | Path, domain: Domain | None = None) -> dict[str, Handler]:
    """Read a handlers file. Commands and servers run in the directory that the file is in. With the domain,
    the names it uses are checked too, and not only when a step needs them."""
    path = Path(path)
    try:
        tables = tomllib.loads(path.read_text())
    except ValueError as exc:  # not TOML, or not UTF-8
        raise DomainError(f"{path}: {exc}") from None
    handlers = {}
    for name, settings in tables.items():
        try:
            handlers[name] = handler = handler_from(settings, path.resolve().parent)
            if domain and name in domain.capabilities:
                if isinstance(handler.perform, CallTool):
                    check_names(handler.perform.tool, domain, name, complete=True)
                if isinstance(handler.check, LookUp):
                    check_names(handler.check.lookup.tool, domain, name, complete=False)
        except DomainError as exc:
            raise DomainError(f"{path}: {name}: {exc}") from None
    return handlers


SHARED = {"check", "timeout", "failure", "retries", "idempotent", "read_only"}
SERVER = {"server", "url", "token"}
CALL = SERVER | {"tool", "arguments", "constants", "returns"}


def handler_from(settings: Any, directory: Path) -> Handler:
    require(type(settings) is dict, "expected a table, such as [name]")
    if "record_only" in settings:
        require(settings == {"record_only": True}, "record_only must be true, with no other settings")
        return RECORD_ONLY
    kinds = [kind for kind in ("command", "server", "url") if kind in settings]
    require(kinds, "needs a command, a server, a url, or record_only = true")
    require(len(kinds) == 1, f"can only have one of these: {', '.join(kinds)}")
    only_known(settings, SHARED | ({"command"} if "command" in settings else CALL))
    timeout = seconds_from(settings, "timeout", DEFAULT_TIMEOUT)
    failure = settings.get("failure", "unknown")
    require(failure in ("unknown", "not-done"), 'failure must be "unknown" or "not-done"')
    retries = settings.get("retries", 0)
    require(type(retries) is int and retries >= 0, "retries must be 0 or more")
    idempotent = settings.get("idempotent", False)
    require(type(idempotent) is bool, "idempotent must be true or false")
    read_only = settings.get("read_only", False)
    require(type(read_only) is bool, "read_only must be true or false")
    needless = sorted({"check", "failure", "idempotent"} & set(settings)) if read_only else []
    require(not needless, f"a read-only step needs no {' or '.join(needless)}")

    check = None
    if type(settings.get("check")) is dict:
        try:
            check = lookup_from(settings["check"], settings, directory, timeout)
        except DomainError as exc:
            raise DomainError(f"check: {exc}") from None
    elif "check" in settings:
        check = Check(Command(arguments_from(settings, "check"), directory, timeout))

    if "command" not in settings:
        server = server_from(settings, directory)
        hints = {"readOnlyHint": "read-only"} if read_only else {"idempotentHint": "idempotent"} if idempotent else {}
        tool = tool_from(settings, server, hints)
        # Such a check would never find anything. If that means "not done", the step could be done twice.
        blind = isinstance(check, LookUp) and check.needs_key and not tool.sends_key
        require(
            not blind,
            f'check looks for the key, but {tool.name} is not given it: add an argument with the value "key", '
            'put it in a text such as "{order.sku} ({key})", or remove the check',
        )
        # We can only hang up on such a server. It may still do the step, and then it is too early to say "not done".
        hasty = isinstance(check, LookUp) and check.empty is Outcome.NOT_DONE and not check.keep_looking
        require(
            not (hasty and "url" in settings),
            'check: empty = "not-done" needs keep_looking if the step has a url, because the server may still be '
            "working on it. Set it to the number of seconds that could take",
        )
        beside = check.lookup.tool if isinstance(check, LookUp) and check.lookup.tool.server == server else None
        perform, command = CallTool(tool, timeout, Outcome(failure), beside), (*server.label, f"tool={tool.name}")
    else:
        command = arguments_from(settings, "command")
        perform = Perform(Command(command, directory, timeout), Outcome(failure))
    return Handler(perform, check, idempotent, retries, command, read_only)


def lookup_from(check: dict[str, Any], settings: dict[str, Any], directory: Path, timeout: float) -> LookUp:
    only_known(check, CALL | {"found", "contains_key", "empty", "keep_looking"})
    # All of it or nothing: a token must not go to another server than the one it was meant for.
    own = SERVER & set(check)
    require(own or "command" not in settings, "needs a server or a url")
    server = server_from(check if own else settings, directory)
    tool = tool_from(check, server, {"readOnlyHint": "read-only"})
    contains_key, empty = check.get("contains_key", False), check.get("empty", "unknown")
    require(type(contains_key) is bool, "contains_key must be true or false")
    require(empty in ("unknown", "not-done"), 'empty must be "unknown" or "not-done"')
    keep_looking = seconds_from(check, "keep_looking", 0)
    if tool.found is None:
        require(contains_key, 'needs found, such as "shipments": the list of what it finds. Or contains_key = true')
        needless = sorted({"empty", "returns"} & set(check))
        require(not needless, f"{' and '.join(needless)} can only be used with found")
        # Otherwise an answer such as "nothing found for 1234" would count as having found it.
        require(not tool.sends_key, "contains_key needs found if the tool is given the key, which it may just repeat")
    return LookUp(CallTool(tool, timeout), contains_key, Outcome(empty), keep_looking)


def server_from(settings: dict[str, Any], directory: Path) -> Program | Address:
    """Where the server is that a table names."""
    require(not {"server", "url"} <= set(settings), "can only have one of these: server, url")
    require("url" in settings or "token" not in settings, "token needs a url next to it")
    if "url" not in settings:
        return Program(arguments_from(settings, "server"), directory)
    url = settings["url"]
    require(type(url) is str, 'url must be an address, such as "https://example.com/mcp"')
    try:
        address(url)
    except ValueError as exc:
        raise DomainError(f"url: {exc}") from None
    example = '["gh", "auth", "token"]'
    return Address(url, arguments_from(settings, "token", example) if "token" in settings else None, directory)


def only_known(settings: dict[str, Any], known: set[str]) -> None:
    unknown = sorted(set(settings) - known)
    require(not unknown, f"unknown settings: {', '.join(unknown)}")


def seconds_from(settings: dict[str, Any], name: str, default: float) -> float:
    seconds = settings.get(name, default)
    valid = type(seconds) in (int, float) and (0 < seconds < float("inf") or name not in settings)
    require(valid, f"{name} must be a number of seconds above 0")
    return seconds


def arguments_from(settings: dict[str, Any], name: str, example: str = '["./ship", "--fast"]') -> tuple[str, ...]:
    """A program and its arguments."""
    argv = settings[name]
    valid = type(argv) is list and argv and all(type(part) is str and "\0" not in part for part in argv) and argv[0]
    require(bool(valid), f"{name} must be a list of strings, such as {example}")
    return tuple(argv)
