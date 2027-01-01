"""A small client for MCP servers. The ones here we start ourselves, and talk to over standard input and output.
web.py has the ones that somebody else runs.

All it does is list tools and call one. What matters is being exact about whether the tool may have run: until
the call is sent it certainly has not, and after that only a clear answer tells. docs/design-mcp-tools.md
explains why this is not MCP's own library.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import subprocess
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .processes import stop

VERSION = "2026-07-28"  # every request says which version it uses
OLD_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # these begin with a handshake
PROBE = 5.0  # seconds before we also try the handshake. Old servers may ignore a question they don't know
GRACE = 2.0  # seconds for a server to stop by itself, and then again after asking it to
MESSAGE_LIMIT = 10_000_000  # bytes
CLIENT = {"name": "intent", "version": __version__}
HANDSHAKE = {"protocolVersion": OLD_VERSIONS[0], "capabilities": {}, "clientInfo": CLIENT}


class NotCalled(Exception):
    """The tool was certainly not called: the server could not be started or used."""


class ToolError(Exception):
    """The server answered a call with an error. That does not tell whether the tool did anything."""


class NoAnswer(Exception):
    """The server gave no clear answer, so a tool that was called may or may not have run."""


class Client:
    """What we ask any MCP server, whichever way the messages travel."""

    modern = True  # whether it speaks VERSION, and not one of OLD_VERSIONS
    last_id = 0

    def tools(self) -> list[dict[str, Any]]:
        """Every tool, as the server describes it. Raises NotCalled if it can't say."""
        tools: list[dict[str, Any]] = []
        cursors: list[str] = []
        while True:
            try:
                result = self._ask("tools/list", {"cursor": cursors[-1]} if cursors else {})
            except (NoAnswer, ToolError) as exc:
                raise NotCalled(f"could not list the tools: {exc}") from None
            page = result.get("tools")
            if type(page) is not list or not all(type(t) is dict and type(t.get("name")) is str for t in page):
                raise NotCalled("could not list the tools: the server sent something else")
            tools += page
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if type(cursor) is not str or cursor in cursors:
                raise NotCalled("could not list the tools: the list never ends")
            cursors.append(cursor)

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a tool and return its result. Raises ToolError or NoAnswer."""
        result = self._ask("tools/call", {"name": name, "arguments": arguments})
        if type(result.get("content")) is not list and "structuredContent" not in result:
            raise NoAnswer("the server sent something that is not the result of a tool")
        if result.get("isError"):
            raise ToolError(text(result) or "the tool failed without saying why")
        return result

    def _is_modern(self, reply: dict[str, Any]) -> bool:
        """What a reply to "server/discover" says. Raises NoAnswer for a new server without our version."""
        error, result = reply.get("error"), reply.get("result")
        if type(error) is dict:
            data = error.get("data")
            versions = data.get("supported") if error.get("code") == -32022 and type(data) is dict else None
        else:
            versions = result.get("supportedVersions") if type(result) is dict else None
        if (
            type(versions) is not list
            or any(version in OLD_VERSIONS for version in versions)
            and VERSION not in versions
        ):
            return False
        if VERSION not in versions or error is not None:
            raise NoAnswer(f"the server only knows other versions of MCP: {', '.join(map(str, versions))}")
        return True

    def _ask(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        reply = self._request(method, params)
        if "error" in reply:
            raise ToolError(reason(reply))
        result = reply.get("result")
        if type(result) is not dict:
            raise NoAnswer("the server sent a reply without a result")
        kind = result.get("resultType", "complete")
        if kind == "input_required":
            raise NoAnswer("the server asked for more input, which we can't give")
        if kind != "complete":
            raise NoAnswer(f"the server sent a result of an unknown type: {kind!r}")
        return result

    def _message(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.modern:
            about = {"protocolVersion": VERSION, "clientCapabilities": {}, "clientInfo": CLIENT}
            params = {**params, "_meta": {f"io.modelcontextprotocol/{name}": value for name, value in about.items()}}
        self.last_id += 1
        return {"id": self.last_id, "method": method, "params": params}

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send a request and return the reply to it. Raises NoAnswer."""
        raise NotImplementedError


class Server(Client):
    """A running MCP server. Use it in a ``with`` statement, which starts and stops it.

    It gets its own session, so that stopping it also stops its children. ``timeout`` is in seconds, from starting
    the server to the last answer. ``pass_fds`` are files to keep open in it, such as the lock on a database.
    ``stderr`` is where its messages go.
    """

    def __init__(
        self,
        argv: Sequence[str],
        directory: str | Path | None = None,
        timeout: float | None = None,
        pass_fds: Sequence[int] = (),
        stderr: Any = None,
    ):
        self.argv, self.directory, self.timeout = list(argv), directory, timeout
        self.pass_fds, self.stderr = tuple(pass_fds), stderr
        self.process: subprocess.Popen | None = None

    def __enter__(self) -> Server:
        self.deadline = None if self.timeout is None else time.monotonic() + self.timeout
        try:
            self._start()
            self._connect()
        except NoAnswer as exc:
            self._stop()
            raise NotCalled(f"{self.argv[0]}: {exc}") from None
        except OSError as exc:
            raise NotCalled(f"could not start {self.argv[0]}: {exc.strerror or exc}") from None
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, *_) -> None:
        self._stop()

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._reply(self._send(method, params))[1]

    def _start(self) -> None:
        self.buffer, self.messages, self.last_id = bytearray(), deque(), 0
        self.process = subprocess.Popen(
            self.argv,
            cwd=self.directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            bufsize=0,
            stderr=self.stderr,
            pass_fds=self.pass_fds,
            start_new_session=True,
        )
        os.set_blocking(self.process.stdin.fileno(), False)

    def _connect(self) -> None:
        """Find out which version the server speaks: ask the new way first, and then the old way."""
        probe = self._send("server/discover", {})
        try:
            _, reply = self._reply(probe, timeout=PROBE)
        except TimeoutError:
            reply = None
        except NoAnswer:  # perhaps an old server that stops at anything it does not expect
            self._stop()
            self._start()
            probe, reply = None, {"error": {}}
        if reply is not None and self._is_modern(reply):
            return
        self.modern = False
        handshake = self._send("initialize", HANDSHAKE)
        # Without a reply yet, it may only have been slow to start. Then an answer to either one will do.
        waiting = {handshake} if reply is not None else {handshake, probe}
        while True:
            try:
                answered, reply = self._reply(*waiting, timeout=None if handshake in waiting else PROBE)
            except TimeoutError:
                raise NoAnswer("the server did not answer") from None
            waiting.remove(answered)
            if answered == probe:
                self.modern = self._is_modern(reply)
                if self.modern:
                    return
            elif "error" not in reply:
                break
            if not waiting:
                raise NoAnswer(f"the server did not accept any version of MCP that we know: {reason(reply)}")
        agreed(reply, OLD_VERSIONS)
        self._write({"method": "notifications/initialized"})

    def _send(self, method: str, params: dict[str, Any]) -> int:
        self._write(self._message(method, params))
        return self.last_id

    def _write(self, message: dict[str, Any]) -> None:
        data = memoryview(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        while data:
            # Keep reading too, or we could both be waiting for the other to read.
            if self._wait(writing=True):
                try:
                    data = data[self.process.stdin.write(data) or 0 :]
                except OSError:
                    raise NoAnswer("the server stopped") from None

    def _reply(self, *ids: int, timeout: float | None = None) -> tuple[int, dict[str, Any]]:
        """Wait for a reply to any of these requests. Raises TimeoutError after ``timeout``, if that comes before
        the time limit for everything."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            while not self.messages:
                self._wait(deadline)
            message = self.messages.popleft()
            if "method" in message:
                if "id" in message and not self.modern:  # new servers don't ask anything this way
                    self._write(declined(message))
            elif message.get("id") in ids:
                return message["id"], message

    def _wait(self, deadline: float | None = None, writing: bool = False) -> bool:
        """Wait until there is something to read, and read it, or until we can write. True if we can write."""
        limits = [limit for limit in (deadline, self.deadline) if limit is not None]
        remaining = max(0.0, min(limits) - time.monotonic()) if limits else None
        stdin = [self.process.stdin] if writing else []
        readable, writable, _ = select.select([self.process.stdout], stdin, [], remaining)
        if readable:
            self._read()
        elif not writable:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise NoAnswer(f"timed out after {self.timeout:g} seconds")
            raise TimeoutError
        return bool(writable)

    def _read(self) -> None:
        """Keep the messages in what the server sent. Anything else, such as logging, is ignored."""
        data = self.process.stdout.read(65536)
        if not data:
            raise NoAnswer("the server stopped without answering")
        self.buffer += data
        *lines, rest = self.buffer.split(b"\n")
        self.buffer = bytearray(rest)
        if len(rest) > MESSAGE_LIMIT:
            raise too_large()
        for line in lines:
            self.messages.extend(messages_in(line))

    def _stop(self) -> None:
        """Let the server finish by itself, then stop it and whatever it started."""
        process, self.process = self.process, None
        if process is None:
            return
        with contextlib.suppress(OSError):
            process.stdin.close()
        try:
            process.wait(GRACE)
        except subprocess.TimeoutExpired:
            pass
        finally:
            stop(process, GRACE)
            process.stdout.close()


def messages_in(data: bytes) -> list[dict[str, Any]]:
    """The messages in some JSON, or none if it is something else. Older servers can send several at once."""
    try:
        found = json.loads(data)
    except (ValueError, RecursionError):
        return []
    return [message for message in (found if type(found) is list else [found]) if type(message) is dict]


def too_large() -> NoAnswer:
    return NoAnswer(f"the server sent a message of more than {MESSAGE_LIMIT:,} bytes")


def agreed(reply: dict[str, Any], known: Sequence[str]) -> str:
    """The version that an older server chose in the handshake. Raises NoAnswer if we don't know it."""
    result = reply.get("result")
    version = result.get("protocolVersion") if type(result) is dict else None
    if version not in known:
        raise NoAnswer(f"the server wants version {version!r} of MCP, which we do not know")
    return version


def declined(question: dict[str, Any]) -> dict[str, Any]:
    """Our answer to something that an older server asks us."""
    known = question["method"] == "ping"
    answer = {"result": {}} if known else {"error": {"code": -32601, "message": "not supported"}}
    return {"id": question["id"], **answer}


def reason(reply: dict[str, Any]) -> str:
    error = reply.get("error")
    message = error.get("message") if type(error) is dict else None
    return message if type(message) is str and message else "no reason given"


def text(result: dict[str, Any]) -> str:
    """The text in a result, which is how a tool explains an error."""
    content = result.get("content")
    parts = [part for part in content if type(part) is dict] if type(content) is list else []
    return "\n".join(part["text"] for part in parts if part.get("type") == "text" and type(part.get("text")) is str)


def returned(result: dict[str, Any]) -> Any:
    """What a tool returned for programs to read. Older servers send it as text. None if there is nothing."""
    if "structuredContent" in result:
        return result["structuredContent"]
    try:
        return json.loads(text(result))
    except (ValueError, RecursionError):
        return None
