"""Handlers that run commands, and the TOML file that lists them."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .effects import RECORD_ONLY, Handler, NotDone, Step, Unclear
from .language import DomainError, require
from .runtime import ERROR_LIMIT, Outcome, Values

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
            stop(process)
            raise


def stop(process: subprocess.Popen) -> None:
    """Stop a command and its children: ask first, then kill whatever is left."""
    signal_group(process, signal.SIGTERM)
    try:
        process.wait(GRACE)
    except subprocess.TimeoutExpired:
        pass
    finally:
        signal_group(process, signal.SIGKILL)
        process.wait()


def signal_group(process: subprocess.Popen, number: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):  # they have all gone already
        os.killpg(process.pid, number)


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


def with_output(reason: str, *files) -> str:
    """Add the end of what the command printed, leaving room for the reason. Uses the first file with anything
    in it."""
    for file in files:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - (ERROR_LIMIT - 200)))
        if text := file.read().decode(errors="replace").strip():
            return f"{reason}: {text}"
    return reason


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


def load_handlers(path: str | Path) -> dict[str, Handler]:
    """Read a handlers file. Commands run in the directory that the file is in."""
    path = Path(path)
    try:
        tables = tomllib.loads(path.read_text())
    except ValueError as exc:  # not TOML, or not UTF-8
        raise DomainError(f"{path}: {exc}") from None
    handlers = {}
    for name, settings in tables.items():
        try:
            handlers[name] = handler_from(settings, path.resolve().parent)
        except DomainError as exc:
            raise DomainError(f"{path}: {name}: {exc}") from None
    return handlers


def handler_from(settings: Any, directory: Path) -> Handler:
    require(type(settings) is dict, "expected a table, such as [name]")
    if "record_only" in settings:
        require(settings == {"record_only": True}, "record_only must be true, with no other settings")
        return RECORD_ONLY
    known = {"command", "check", "timeout", "failure", "retries", "idempotent", "read_only"}
    unknown = sorted(set(settings) - known)
    require(not unknown, f"unknown settings: {', '.join(unknown)}")
    require("command" in settings, "needs a command, or record_only = true")
    timeout = settings.get("timeout", DEFAULT_TIMEOUT)
    require(type(timeout) in (int, float) and 0 < timeout < float("inf"), "timeout must be a number of seconds above 0")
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

    def command(name: str) -> Command:
        argv = settings[name]
        valid = type(argv) is list and argv and all(type(part) is str and "\0" not in part for part in argv) and argv[0]
        require(bool(valid), f'{name} must be a list of strings, such as ["./ship", "--fast"]')
        return Command(tuple(argv), directory, timeout)

    return Handler(
        Perform(command("command"), Outcome(failure)),
        check=Check(command("check")) if "check" in settings else None,
        idempotent=idempotent,
        retries=retries,
        command=tuple(settings["command"]),
        read_only=read_only,
    )
