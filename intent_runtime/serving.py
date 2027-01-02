"""A small MCP server over standard input and output. It knows nothing about Intent; assistant.py has the tools.

One thread reads, so that the client can cancel a call or go away while we work on it. The main thread does the
work and writes the answers, one call at a time. During a call, a third one tells the client how far it is. Stopping
a call is done the same way as Ctrl-C does it, which the rest of Intent is built to survive.
docs/design-intent-as-mcp-server.md explains the choices.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from .mcp import OLD_VERSIONS, VERSION

PREFIX = "io.modelcontextprotocol/"
ABOUT_US = {"name": "intent", "version": __version__}
PARSE_ERROR, INVALID_REQUEST, UNKNOWN_METHOD, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603
UNSUPPORTED_VERSION = -32022
TYPES = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list, "null": type(None)}
STILL_BUSY = 10.0  # seconds between two signs of life during a long call, as some clients give up after a minute

Message = dict[str, Any]


class Refused(Exception):
    """A tool can't do what was asked. The assistant gets to see why."""


class BadRequest(Exception):
    """The request itself is wrong, whatever the tool."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.error = {"code": code, "message": message} | ({} if data is None else {"data": data})


class Stopped(KeyboardInterrupt):
    """The client cancelled this call, or went away."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # a JSON schema for each
    call: Callable[..., str]  # raises Refused
    required: tuple[str, ...] = ()
    hints: dict[str, bool] = field(default_factory=lambda: {"readOnlyHint": True, "openWorldHint": False})

    def described(self) -> Message:
        schema = {"type": "object", "properties": self.parameters, "additionalProperties": False}
        if self.required:
            schema["required"] = list(self.required)
        return {"name": self.name, "description": self.description, "inputSchema": schema, "annotations": self.hints}

    def check(self, arguments: Message) -> None:
        """Assistants make mistakes, and not every client checks the arguments."""
        unknown, missing = sorted(set(arguments) - set(self.parameters)), sorted(set(self.required) - set(arguments))
        if unknown:
            known = ", ".join(self.parameters) or "none"
            raise Refused(f"Unknown argument: {', '.join(unknown)}. This tool has: {known}")
        if missing:
            raise Refused(f"Missing argument: {', '.join(missing)}")
        for name, value in arguments.items():
            check(name, value, self.parameters[name])


def check(name: str, value: Any, schema: Message) -> None:
    """Check a value against the few parts of JSON Schema that our tools use."""
    types = schema["type"] if type(schema["type"]) is list else [schema["type"]]
    if type(value) not in [TYPES[one] for one in types]:
        raise Refused(f"{name} must be of type {' or '.join(types)}, not {json.dumps(value)}")
    if "enum" in schema and value not in schema["enum"]:
        raise Refused(f"{name} must be one of: {', '.join(one or 'null' for one in schema['enum'])}")
    if type(value) is list:
        for i, part in enumerate(value):
            check(f"{name}.{i}", part, schema["items"])
    if type(value) is dict and "additionalProperties" in schema:
        for key, part in value.items():
            check(f"{name}.{key}", part, schema["additionalProperties"])


class Request:
    def __init__(self, message: Message):
        self.id, self.method, self.params = message["id"], message["method"], message.get("params", {})
        self.cancelled = False

    @property
    def meta(self) -> Message:
        meta = self.params.get("_meta") if type(self.params) is dict else None
        return meta if type(meta) is dict else {}


class Progress:
    """Tells the client how far a call is, if it gave a token for that. Another thread repeats the last thing that was
    said, so that the client can tell a long step from a server that hangs."""

    def __init__(self, token: Any):
        self.token = token
        self.said: queue.SimpleQueue[tuple[int, int | None, str] | None] = queue.SimpleQueue()
        self.thread = threading.Thread(target=self._tell, daemon=True) if type(token) in (str, int) else None
        if self.thread:
            self.thread.start()

    def say(self, done: int, total: int | None, message: str) -> None:
        self.said.put((done, total, message))

    def stop(self) -> None:
        """Wait until all of it is sent. Nothing may follow the answer."""
        if self.thread:
            self.said.put(None)
            self.thread.join()

    def _tell(self) -> None:
        latest, repeats, last = (0, None, "Working on it"), 0, -1.0
        while True:
            try:
                latest, repeats = self.said.get(timeout=STILL_BUSY), 0
            except queue.Empty:
                repeats += 1
            if latest is None:
                return
            done, total, message = latest
            # It has to increase each time, but only a step that is done counts as 1.
            last = max(done + repeats / (repeats + 50), last + 0.0001)
            about = {"progressToken": self.token, "progress": last, "message": message}
            write(notification("notifications/progress", about | ({} if total is None else {"total": total})))


class Serving:
    """Answers the client until it goes away."""

    def __init__(self, tools: list[Tool], instructions: str):
        self.tools = {tool.name: tool for tool in tools}
        self.instructions = instructions
        self.requests: queue.Queue[Request | Message | None] = queue.Queue()  # a Message is an answer already
        self.waiting: dict[str | int, Request] = {}  # those without an answer yet
        self.current: Request | None = None  # the one that may be stopped
        self.told = Progress(None)  # about that one
        self.gone = False  # the client is
        self.handshake = False  # the client speaks an old version

    def run(self) -> None:
        """Only call this in the main thread, as that is the one that signals interrupt."""
        signal.signal(signal.SIGUSR1, self._signalled)
        threading.Thread(target=self._read, daemon=True).start()
        while (item := self.requests.get()) is not None and not self.gone:
            answer = self._work(item) if isinstance(item, Request) else item
            if answer is not None and not write(answer):
                return

    def progress(self, done: int, total: int | None, message: str) -> None:
        """A tool calls this between the parts of its work. Raises Stopped if it should not go on, because Python drops
        what a signal raises if it happens to be freeing something."""
        request = self.current
        if request is None or request.cancelled or self.gone:
            self.current = None
            raise Stopped
        self.told.say(done, total, message)

    def _signalled(self, *_) -> None:
        """Runs in the main thread, in between whatever it is doing. So while ``current`` is set, and only then, it
        can be stopped. Once is enough: after that, it is cleaning up."""
        request = self.current
        if request is not None and (request.cancelled or self.gone):
            self.current = None
            raise Stopped

    def _work(self, request: Request) -> Message | None:
        answer = None
        self.told = Progress(request.meta.get("progressToken"))
        try:
            self.current = request
            if not (request.cancelled or self.gone):
                answer = self._answer(request)
            self.current = None
        except Stopped:
            answer = None  # a cancelled call gets none
        if not self.gone:
            self.told.stop()
        self.waiting.pop(request.id, None)
        return answer

    def _answer(self, request: Request) -> Message:
        try:
            return reply(request.id, result=self._result(request))
        except BadRequest as exc:
            return reply(request.id, error=exc.error)
        except Exception:
            traceback.print_exc()  # goes to the client's log
            return reply(request.id, error={"code": INTERNAL_ERROR, "message": "Intent has a bug. Its log says more"})

    def _result(self, request: Request) -> Message:
        params = request.params
        if type(params) is not dict:
            raise BadRequest(INVALID_PARAMS, "params must be an object")
        if request.method == "initialize":
            self.handshake, wanted = True, params.get("protocolVersion")
            version = wanted if wanted in OLD_VERSIONS else OLD_VERSIONS[0]
            about = {"capabilities": {"tools": {}}, "serverInfo": ABOUT_US, "instructions": self.instructions}
            return {"protocolVersion": version, **about}
        meta = request.meta
        if PREFIX + "protocolVersion" not in meta and (self.handshake or request.method == "ping"):
            return self._old(request.method, params)
        version = meta.get(PREFIX + "protocolVersion")
        if type(version) is not str or type(meta.get(PREFIX + "clientCapabilities")) is not dict:
            raise BadRequest(
                INVALID_PARAMS,
                f"Each request needs protocolVersion and clientCapabilities in _meta, for version {VERSION} of MCP. "
                f"Older versions ({', '.join(OLD_VERSIONS)}) begin with initialize",
            )
        if version != VERSION:
            data = {"supported": [VERSION], "requested": version}
            raise BadRequest(UNSUPPORTED_VERSION, "Unsupported protocol version", data)
        # Another run of this server may have other tools, so nobody should keep the list.
        fresh = {"ttlMs": 0, "cacheScope": "private"}
        if request.method == "server/discover":
            about = {"capabilities": {"tools": {}}, "instructions": self.instructions}
            result = {"supportedVersions": [VERSION], **about, **fresh}
        elif request.method == "tools/list":
            result = self._list() | fresh
        else:
            result = self._call(request.method, params)
        return {"resultType": "complete", **result, "_meta": {PREFIX + "serverInfo": ABOUT_US}}

    def _old(self, method: str, params: Message) -> Message:
        if method == "ping":
            return {}
        return self._list() if method == "tools/list" else self._call(method, params)

    def _list(self) -> Message:
        return {"tools": [tool.described() for tool in self.tools.values()]}

    def _call(self, method: str, params: Message) -> Message:
        if method != "tools/call":
            raise BadRequest(UNKNOWN_METHOD, f"Unknown method: {method}")
        name, arguments = params.get("name"), params.get("arguments", {})
        tool = self.tools.get(name) if type(name) is str else None
        if tool is None:
            raise BadRequest(INVALID_PARAMS, f"Unknown tool: {name}")
        if type(arguments) is not dict:
            raise BadRequest(INVALID_PARAMS, "arguments must be an object")
        try:
            tool.check(arguments)
            return {"content": [{"type": "text", "text": tool.call(**arguments)}]}
        except Refused as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}

    def _read(self) -> None:
        """The other thread: queue the requests, and see to it that nothing goes on without a client."""
        try:
            rest = b""
            while data := os.read(0, 65536):  # not through sys.stdin, whose lock can crash Python when it exits
                *lines, rest = (rest + data).split(b"\n")
                for line in filter(bytes.strip, lines):
                    self._received(line)
        finally:
            self.gone = True
            self._interrupt()
            self.requests.put(None)

    def _received(self, line: bytes) -> None:
        try:
            found = json.loads(line)
        except (ValueError, RecursionError):
            self.requests.put(reply(None, error={"code": PARSE_ERROR, "message": "That is not JSON"}))
            return
        for message in found if type(found) is list else [found]:  # one older version can send several at once
            if type(message) is not dict or type(message.get("method")) is not str:
                if type(message) is not dict or not {"result", "error"} & set(message):  # we never ask anything
                    self.requests.put(reply(None, error={"code": INVALID_REQUEST, "message": "That is not a request"}))
            elif "id" not in message:
                self._notified(message)
            elif type(message["id"]) not in (str, int):
                self.requests.put(
                    reply(None, error={"code": INVALID_REQUEST, "message": "id must be text or an integer"})
                )
            else:
                request = Request(message)
                self.waiting[request.id] = request
                self.requests.put(request)

    def _notified(self, message: Message) -> None:
        params = message.get("params")
        about = params.get("requestId") if type(params) is dict else None
        if message["method"] == "notifications/cancelled" and type(about) in (str, int):
            request = self.waiting.get(about)
            if request is not None:
                request.cancelled = True
                self._interrupt()

    def _interrupt(self) -> None:
        signal.pthread_kill(threading.main_thread().ident, signal.SIGUSR1)


def reply(request_id: str | int | None, **outcome: Message) -> Message:
    return {"jsonrpc": "2.0", "id": request_id, **outcome}


def notification(method: str, params: Message) -> Message:
    return {"jsonrpc": "2.0", "method": method, "params": params}


def write(message: Message) -> bool:
    """Send one message. False if nobody reads any more."""
    data = memoryview(json.dumps(message).encode() + b"\n")
    try:
        while data:  # not through sys.stdout, which would try again to send what is left when Python exits
            data = data[os.write(1, data) :]
    except BrokenPipeError:
        return False
    return True
