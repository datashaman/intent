"""Where an MCP server is: a program that we start, or an address on the web with a command that prints its token."""

from __future__ import annotations

import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .mcp import Client, NotCalled, Server
from .processes import stop, with_output
from .web import WebServer, address

GRACE = 2.0  # seconds between asking a token command to stop and killing it


@dataclass(frozen=True)
class Program:
    """A server that we start ourselves, in ``directory``."""

    argv: tuple[str, ...]
    directory: Path
    passes = False  # whether trouble in reaching it may pass by itself

    @property
    def label(self) -> tuple[str, ...]:
        """What to record about it."""
        return self.argv

    @property
    def settings(self) -> dict[str, str | tuple[str, ...]]:
        """How a handlers file says it."""
        return {"server": self.argv}

    def open(self, timeout: float, pass_fds: Sequence[int] = (), stderr: Any = None) -> Client:
        """The server, to use in a ``with`` statement. Raises NotCalled, also when it is used."""
        return Server(self.argv, self.directory, timeout=timeout, pass_fds=pass_fds, stderr=stderr)


@dataclass(frozen=True)
class Address:
    """A server that somebody else runs. ``token`` is a command, which runs in ``directory`` each time.
    Raises ValueError if the address can't be used."""

    url: str
    token: tuple[str, ...] | None
    directory: Path
    passes = True

    def __post_init__(self):
        address(self.url)

    @property
    def label(self) -> tuple[str, ...]:
        """Only which server it is, because the rest of an address can have a secret in it."""
        parts = address(self.url)
        return (f"{parts.scheme}://{parts.netloc}",)

    @property
    def settings(self) -> dict[str, str | tuple[str, ...]]:
        return {"url": self.url} | ({} if self.token is None else {"token": self.token})

    def open(self, timeout: float, pass_fds: Sequence[int] = (), stderr: Any = None) -> Client:
        started = time.monotonic()
        token = None if self.token is None else printed_token(self.token, self.directory, timeout)
        try:
            return WebServer(self.url, token, timeout, started)
        except ValueError as exc:
            raise NotCalled(str(exc)) from None


def printed_token(argv: tuple[str, ...], directory: Path, timeout: float) -> str:
    """Run a command that prints a token. It does not get the lock on the database, because a program it leaves
    running, such as the agent of a password manager, can't do the step. Errors never show what it printed, nor the
    command itself: somebody may have put the token there."""
    with tempfile.TemporaryFile() as printed, tempfile.TemporaryFile() as errors:
        files = {"stdin": subprocess.DEVNULL, "stdout": printed, "stderr": errors}
        try:
            process = subprocess.Popen(argv, cwd=directory, start_new_session=True, **files)
        except OSError as exc:
            raise NotCalled(f"could not start the token command: {exc.strerror or exc}") from None
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            stop(process, GRACE)
            raise NotCalled(with_output(f"the token command timed out after {timeout:g} seconds", errors)) from None
        except BaseException:  # Ctrl-C
            stop(process, GRACE)
            raise
        if code != 0:
            ending = f"was killed by signal {-code}" if code < 0 else f"failed with exit code {code}"
            raise NotCalled(with_output(f"the token command {ending}", errors))
        printed.seek(0)
        return printed.read().decode(errors="replace").strip()
