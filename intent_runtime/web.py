"""A client for MCP servers that somebody else runs, at an address on the web.

The same is important as in mcp.py: being exact about whether the tool may have run. Every request has its own
connection, because one that is kept open may be gone by the next request, and then we can't tell whether the
server has seen it. Nothing is ever sent twice. docs/design-mcp-web.md explains the choices made here.
"""

from __future__ import annotations

import base64
import contextlib
import io
import ipaddress
import json
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterator
from http.client import HTTPException, HTTPResponse, IncompleteRead, RemoteDisconnected
from typing import Any
from urllib.parse import SplitResult, urlsplit

from . import __version__, mcp
from .mcp import Client, NoAnswer, NotCalled, ToolError

OLD_VERSIONS = mcp.OLD_VERSIONS[:-1]  # the oldest one works in another way on the web
GOODBYE = 2.0  # seconds to tell an older server that we are leaving
SAID_LIMIT = 300  # characters kept of what a server says when it refuses a request
MIRRORED = "x-mcp-header"  # marks an argument that also has to be sent as a header
LARGEST = 2**53 - 1  # the largest number that is allowed in such a header


class Refused(NoAnswer):
    """The server answered with an HTTP status that is not a success."""

    def __init__(self, status: int, message: str, reply: dict[str, Any]):
        super().__init__(message)
        self.status, self.reply = status, reply


class WebServer(Client):
    """An MCP server on the web. Use it in a ``with`` statement, like ``mcp.Server``.

    ``timeout`` is in seconds, for everything from the first connection to the last answer, or from ``since`` (a time
    from ``time.monotonic``) if something else came before it. Raises ValueError if the address or the token can't
    be used.
    """

    def __init__(self, url: str, token: str | None = None, timeout: float | None = None, since: float | None = None):
        self.address, self.token, self.timeout, self.since = address(url), token, timeout, since
        if token is not None and not re.fullmatch(r"[!-~]+", token):
            raise ValueError("the token is empty, or has characters in it that can't be sent")
        self.host = self.address.hostname
        self.secure = ssl.create_default_context() if self.address.scheme == "https" else None
        self.version, self.session = mcp.VERSION, None
        self.unanswered: int | None = None
        self.mirrored: dict[str, dict[str, tuple[str, ...]]] = {}

    def __enter__(self) -> WebServer:
        since = time.monotonic() if self.since is None else self.since
        self.deadline = None if self.timeout is None else since + self.timeout
        with self._without_token():
            try:
                self._connect()
            except NoAnswer as exc:
                self._leave()
                raise NotCalled(f"{self.host}: {exc}") from None
            except BaseException:
                self._leave()
                raise
        return self

    def __exit__(self, *_) -> None:
        self._leave()

    def tools(self) -> list[dict[str, Any]]:
        """Every tool that can be called, as the server describes it. Raises NotCalled if it can't say."""
        with self._without_token():
            tools = super().tools()
        if not self.modern:
            return tools
        usable = []
        for tool in tools:
            with contextlib.suppress(ValueError, RecursionError):  # the protocol says to leave such a tool out
                self.mirrored[tool["name"]] = mirrored(tool.get("inputSchema"))
                usable.append(tool)
        return usable

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call a tool and return its result. Raises NotCalled, ToolError or NoAnswer."""
        with self._without_token():
            return super().call(name, arguments)

    @contextlib.contextmanager
    def _without_token(self) -> Iterator[None]:
        """Keep the token out of our errors, even if the server repeats it."""
        try:
            yield
        except (NotCalled, ToolError, NoAnswer) as exc:
            if self.token and self.token in str(exc):
                kind = NoAnswer if isinstance(exc, Refused) else type(exc)
                raise kind(self._hide(str(exc))) from None
            raise

    def _hide(self, said: str) -> str:
        return said.replace(self.token, "(the token)") if self.token else said

    def _shown(self, said: str) -> str:
        """What a server said, on one line and not too long. The token goes first, or half of it could be left."""
        words = " ".join("".join(c if c.isprintable() else " " for c in self._hide(said)).split())
        return words if len(words) <= SAID_LIMIT else words[:SAID_LIMIT] + "..."

    def _connect(self) -> None:
        """Find out which version the server speaks: ask the new way first, and then the old way."""
        try:
            reply = self._request("server/discover", {})
        except Refused as exc:
            if not 400 <= exc.status < 500 or exc.status in (401, 403, 429):  # not about the version
                raise
            reply = exc.reply
        if self._is_modern(reply):
            return
        self.modern, self.version = False, None
        reply = self._request("initialize", mcp.HANDSHAKE)
        if "error" in reply:
            raise NoAnswer(f"the server did not accept any version of MCP that we know: {mcp.reason(reply)}")
        self.version = mcp.agreed(reply, OLD_VERSIONS)
        self._tell({"method": "notifications/initialized"})

    def _leave(self) -> None:
        """Older servers want to be told that we have given up on a request, and that we are leaving."""
        if self.modern or self.version is None:
            return
        self.deadline = time.monotonic() + GOODBYE
        with contextlib.suppress(NotCalled, NoAnswer):
            if self.unanswered is not None:
                self._tell({"method": "notifications/cancelled", "params": {"requestId": self.unanswered}})
        with contextlib.suppress(NotCalled, NoAnswer):
            if self.session is not None:
                with self._exchange("DELETE", None):
                    self.session = None

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        message = self._message(method, params)
        self.unanswered = message["id"]
        with self._exchange("POST", message) as response:
            if response.status != 200:
                self.unanswered = None
                raise self._refusal(response)
            if method == "initialize":
                self.session = self._session_from(response)
            for found in messages(response):
                if "method" in found:
                    if "id" in found and not self.modern:  # new servers don't ask anything this way
                        # Whatever goes wrong with our answer says nothing about the request itself.
                        with contextlib.suppress(NotCalled, NoAnswer):
                            self._tell(mcp.declined(found))
                elif found.get("id") == message["id"]:
                    self.unanswered = None
                    return found
            raise NoAnswer("the server ended its response without a reply")

    def _session_from(self, response: HTTPResponse) -> str | None:
        session = response.getheader("Mcp-Session-Id")
        if session is not None and not re.fullmatch(r"[!-~]+", session):
            raise NoAnswer("the server sent a session number that can't be used")
        return session

    def _refusal(self, response: HTTPResponse) -> Refused:
        """What an HTTP status other than success means, in words."""
        status = response.status
        if 300 <= status < 400:
            # It could be anywhere, so we don't follow it with a token, or do the step there.
            place = self._shown((response.getheader("Location") or "").partition("?")[0])
            return Refused(status, "the server has moved" + (f" to {place}" if place else ""), {})
        data = response.read(mcp.MESSAGE_LIMIT)
        reply = next((m for m in mcp.messages_in(data) if type(m.get("error")) is dict), {})
        readable = (response.getheader("Content-Type") or "").startswith(("text/plain", "application/json"))
        said = self._shown(mcp.reason(reply) if reply else data.decode(errors="replace") if readable else "")
        if status == 401:
            message = "the server wants a token" if self.token is None else "the server did not accept the token"
        else:
            message = f"the server answered {status} {self._shown(response.reason)}".rstrip()
        return Refused(status, f"{message}: {said}" if said else message, reply)

    def _tell(self, message: dict[str, Any]) -> None:
        """Send something that has no answer."""
        with self._exchange("POST", message) as response:
            if not 200 <= response.status < 300:
                raise self._refusal(response)

    @contextlib.contextmanager
    def _exchange(self, verb: str, message: dict[str, Any] | None) -> Iterator[HTTPResponse]:
        """Send a message, and read the response inside the ``with``. Raises NotCalled if nothing was sent, and
        NoAnswer for anything that goes wrong after that."""
        body = b"" if message is None else json.dumps({"jsonrpc": "2.0", **message}).encode()
        path = (self.address.path or "/") + (f"?{self.address.query}" if self.address.query else "")
        lines = [f"{verb} {path} HTTP/1.1", *(f"{name}: {value}" for name, value in self._headers(message).items())]
        data = "\r\n".join([*lines, f"Content-Length: {len(body)}", "", ""]).encode("ascii") + body
        connection = self._open()
        try:
            wire = Wire(connection, self._remaining)
            wire.send_all(data)
            with contextlib.closing(HTTPResponse(wire, method=verb)) as response:
                response.begin()
                yield response
        except TimeoutError:
            raise NoAnswer(self._too_late()) from None
        except (RemoteDisconnected, IncompleteRead):
            raise NoAnswer("the server hung up before the end of its answer") from None
        except OSError as exc:
            raise NoAnswer(f"the connection broke: {exc.strerror or exc}") from None
        except HTTPException as exc:
            raise NoAnswer(f"the server sent something that we can't read: {type(exc).__name__}") from None
        finally:
            connection.close()

    def _headers(self, message: dict[str, Any] | None) -> dict[str, str]:
        headers = {
            "Host": self.address.netloc,
            "User-Agent": f"intent/{__version__}",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.version is not None:
            headers["MCP-Protocol-Version"] = self.version
        if self.session is not None:
            headers["Mcp-Session-Id"] = self.session
        if message is None:
            return headers
        headers["Content-Type"] = "application/json"
        if self.modern:
            headers["Mcp-Method"] = message["method"]
            if message["method"] == "tools/call":
                name, arguments = message["params"]["name"], message["params"]["arguments"]
                headers["Mcp-Name"] = encoded(name)
                for header, path in self.mirrored.get(name, {}).items():
                    value = value_at(arguments, path)
                    if value is not None:
                        headers[f"Mcp-Param-{header}"] = encoded(as_header(value, ".".join(path)))
        return headers

    def _open(self) -> socket.socket:
        """Connect to the server. Nothing is sent yet, so anything that goes wrong raises NotCalled."""
        default = 443 if self.secure else 80
        try:
            places = socket.getaddrinfo(self.host, self.address.port or default, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise NotCalled(f"could not find {self.host}: {getattr(exc, 'strerror', None) or exc}") from None
        problem = "it has no address"
        for index, (family, kind, protocol, _, place) in enumerate(places):
            connection = socket.socket(family, kind, protocol)
            try:
                remaining = self._remaining()
                # Leave some time for the other addresses, in case this one never answers.
                connection.settimeout(remaining and remaining / (len(places) - index))
                connection.connect(place)
                if self.secure:
                    connection.settimeout(self._remaining())
                    connection = self.secure.wrap_socket(connection, server_hostname=self.host)
                self._remaining()
                return connection
            except OSError as exc:
                connection.close()
                problem = exc.strerror or str(exc) or "it did not answer"
            except BaseException:
                connection.close()
                raise
        if self.deadline is not None and time.monotonic() >= self.deadline:
            problem = self._too_late()
        raise NotCalled(f"could not connect to {self.host}: {problem}")

    def _remaining(self) -> float | None:
        """Seconds until the time limit for everything, or None without one. Raises TimeoutError after it."""
        if self.deadline is None:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _too_late(self) -> str:
        return "timed out" if self.timeout is None else f"timed out after {self.timeout:g} seconds"


class Wire(io.RawIOBase):
    """A connection with one time limit for everything. Python only has one for each read, so a server that sends
    a byte now and then could keep us waiting forever."""

    def __init__(self, connection: socket.socket, remaining: Callable[[], float | None]):
        self.connection, self.remaining = connection, remaining

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        self.connection.settimeout(self.remaining())
        return self.connection.recv_into(buffer)

    def send_all(self, data: bytes) -> None:
        left = memoryview(data)
        while left:
            self.connection.settimeout(self.remaining())
            left = left[self.connection.send(left) :]

    def makefile(self, *_) -> io.BufferedReader:  # how HTTPResponse asks for something to read from
        return io.BufferedReader(self)


def address(url: str) -> SplitResult:
    """Take an address apart. Raises ValueError, without repeating the address, since it may have a secret in it."""
    if not re.fullmatch(r"[!-~]+", url):
        raise ValueError("the address has spaces or other characters in it that can't be sent")
    try:
        parts = urlsplit(url)
        usable = parts.port != 0
    except ValueError:
        usable = False
    if not usable:
        raise ValueError("the address has a computer or a port in it that can't exist")
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError("the address must start with https://")
    if parts.scheme == "http" and not is_this_computer(parts.hostname):
        raise ValueError("the address must start with https://, unless it is on this computer")
    if "@" in parts.netloc:
        raise ValueError("the address can't have a user name or password in it; use a token")
    if parts.fragment:
        raise ValueError("the address can't have a # in it")
    return parts


def is_this_computer(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def messages(response: HTTPResponse) -> Iterator[dict[str, Any]]:
    """The messages in a response, which is either JSON or a stream of events."""
    kind = response.headers.get_content_type()
    if kind == "application/json":
        data = response.read(mcp.MESSAGE_LIMIT + 1)
        if len(data) > mcp.MESSAGE_LIMIT:
            raise mcp.too_large()
        yield from mcp.messages_in(data)
    elif kind == "text/event-stream":
        for data in events(response):
            yield from mcp.messages_in(data)
    else:
        raise NoAnswer(f"the server sent {kind[:50]}, which is not an answer")


def events(response: HTTPResponse) -> Iterator[bytes]:
    """The data of each event. One that is cut off before the empty line at its end does not count."""
    lines: list[bytes] = []
    size = 0
    while line := response.readline(mcp.MESSAGE_LIMIT + 1):
        size += len(line)
        if size > mcp.MESSAGE_LIMIT:
            raise mcp.too_large()
        name, _, value = line.rstrip(b"\r\n").partition(b":")
        if name == b"data":
            lines.append(value.removeprefix(b" "))
        elif line in (b"\n", b"\r\n"):
            yield b"\n".join(lines)
            lines, size = [], 0


def mirrored(schema: Any) -> dict[str, tuple[str, ...]]:
    """The headers that arguments of a tool also have to be sent in, and where to find those arguments. Raises
    ValueError if the tool asks for it in a way that is not allowed."""
    headers: dict[str, tuple[str, ...]] = {}

    def look(part: Any, path: tuple[str, ...] | None) -> None:  # without a path, it can't be marked here
        if type(part) is list:
            for item in part:
                look(item, None)
        if type(part) is not dict:
            return
        if MIRRORED in part:
            name = part[MIRRORED]
            if not path or part.get("type") not in ("string", "integer", "boolean"):
                raise ValueError("an argument of this kind can't be sent in a header")
            if type(name) is not str or not re.fullmatch(r"[\w!#$%&'*+.^`|~-]+", name, re.ASCII):
                raise ValueError("this is not the name of a header")
            if name.lower() in (known.lower() for known in headers):
                raise ValueError("two arguments have the same header")
            headers[name] = path
        for key, value in part.items():
            if key == "properties" and type(value) is dict:
                for name, inner in value.items():
                    look(inner, None if path is None else (*path, name))
            elif key not in (MIRRORED, "default", "const", "enum", "examples"):  # those are values
                look(value, None)

    look(schema, ())
    return headers


def value_at(arguments: Any, path: tuple[str, ...]) -> Any:
    for name in path:
        arguments = arguments.get(name) if type(arguments) is dict else None
    return arguments


def as_header(value: Any, name: str) -> str:
    if type(value) is bool:
        return str(value).lower()
    if type(value) is str or type(value) is int and abs(value) <= LARGEST:
        return str(value)
    raise NotCalled(f"the server wants {name} in a header, and this value can't be sent in one")


def encoded(value: str) -> str:
    """A text in a form that is safe in a header."""
    plain = re.fullmatch(r"([!-~]([\t -~]*[!-~])?)?", value)
    if plain and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return f"=?base64?{base64.b64encode(value.encode(errors='surrogatepass')).decode()}?="
