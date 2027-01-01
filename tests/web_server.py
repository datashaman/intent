"""The pretend MCP server of mcp_server.py, but at an address on the web. It prints its port, and has some more ways
to misbehave: some for everything, as arguments, and some for one call, as the name of the tool."""

import base64
import json
import os
import socket
import ssl
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from socketserver import TCPServer

from mcp_server import QUIRKS, reply_to, result

TOKEN = "s3cret-token"
ROUTE = {
    "name": "route",
    "inputSchema": {
        "properties": {
            "region": {"type": "string", "x-mcp-header": "Region"},
            "parcel": {"properties": {"weight": {"type": "integer", "x-mcp-header": "Weight"}}},
            "note": {"type": "string"},
        }
    },
}
CONFUSED = {"name": "confused", "inputSchema": {"properties": {"x": {"type": "number", "x-mcp-header": "X"}}}}
STATUSES = {"status-204": 204, "status-400": 400, "status-401": 401, "status-429": 429, "status-503": 503}
answers = Queue()  # to what an old server asks
trouble = []  # what to answer to the next requests instead
log = threading.Lock()


def decoded(value):
    if value and value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[9:-2]).decode()
    return value


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_DELETE(self):
        self.note("DELETE")
        self.answer(200)

    def do_POST(self):
        if "deaf" in QUIRKS:
            time.sleep(60)
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method, params = message.get("method", "reply"), message.get("params", {})
        self.note(method, message)
        if "moved" in QUIRKS or params.get("name") == "moved":
            return self.answer(307, location="http://127.0.0.1:1/elsewhere?secret=1")
        if trouble and (status := trouble.pop()):
            return self.answer(status, b"try later", "text/plain")
        if "busy" in QUIRKS:
            return self.answer(503, b"try later", "text/plain")
        if "login" in QUIRKS and self.headers["Authorization"] != f"Bearer {TOKEN}":
            given = (self.headers["Authorization"] or "nothing").removeprefix("Bearer ")
            return self.answer(401, b"x" * 285 + f" you sent {given}\n{given}".encode(), "text/plain")
        if "webpage" in QUIRKS:
            return self.answer(200, b"<h1>Welcome</h1>", "text/html")
        ready = self.headers["Mcp-Session-Id"] == "session-1" or "sessionless" in QUIRKS
        if method == "reply":
            answers.put(message)
            return self.answer(202)
        if method.startswith("notifications/"):
            return self.answer(202 if ready else 400)
        if "old" in QUIRKS and method != "initialize" and not ready:
            error = {"jsonrpc": "2.0", "id": "server-error", "error": {"code": -32600, "message": "Missing session ID"}}
            return self.answer(400, json.dumps(error).encode(), "application/json")
        if "old" not in QUIRKS and method != "initialize" and (wrong := self.wrong_headers(method, params)):
            reply = {"error": {"code": -32020, "message": f"{wrong} does not match"}}
            return self.reply(message, reply, 400)
        name = params.get("name")
        if method == "tools/call" and self.misbehave(name, message):
            return None
        reply = reply_to(message, ready)
        if method == "tools/call" and params["arguments"].get("then") in ("hang up", "trouble"):
            if params["arguments"]["then"] == "trouble":
                trouble.extend([429, None, 503])  # from the last to the first
            self.close_connection = True
            return None
        if method == "tools/list" and "real" not in QUIRKS and "old" not in QUIRKS and "pages" not in QUIRKS:
            reply["result"]["tools"] = [*reply["result"]["tools"], ROUTE, CONFUSED]
        status = 400 if method != "tools/call" and "error" in reply else 200
        session = {"mcp-session-id": "session-1"} if method == "initialize" and "sessionless" not in QUIRKS else {}
        if "spoilt" in QUIRKS:
            session = {"mcp-session-id": "session 1"}
        return self.reply(message, reply, status, **session)

    def note(self, method, message=None):
        names = ("Authorization", "MCP-Protocol-Version", "Mcp-Method", "Mcp-Name", "Mcp-Session-Id", "Accept")
        headers = {name: self.headers[name] for name in names if name in self.headers}
        headers |= {name: value for name, value in self.headers.items() if name.startswith("Mcp-Param-")}
        with log, open("received", "a") as file:
            file.write(json.dumps({"method": method, "headers": headers, "message": message}) + "\n")

    def wrong_headers(self, method, params):
        """The checks that the protocol asks for."""
        expected = {"MCP-Protocol-Version": params.get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")}
        expected["Mcp-Method"] = method
        if method == "tools/call":
            arguments = params["arguments"]
            expected["Mcp-Name"] = params["name"]
            if params["name"] == "route":
                expected["Mcp-Param-Region"] = arguments.get("region")
                weight = arguments.get("parcel", {}).get("weight")
                expected["Mcp-Param-Weight"] = None if weight is None else str(weight)
        return next((name for name, value in expected.items() if decoded(self.headers[name]) != value), None)

    def answer(self, status, body=b"", kind=None, **headers):
        self.send_response(status)
        if kind:
            self.send_header("Content-Type", kind)
        for name, value in headers.items():
            self.send_header(name, value)
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply(self, message, reply, status=200, **headers):
        about = {"jsonrpc": "2.0", "id": message["id"]}
        whole = [about | result(content=[])] if reply == "batch" else about | reply
        if "stream" not in QUIRKS or status != 200:
            return self.answer(status, json.dumps(whole).encode(), "application/json; charset=utf-8", **headers)
        self.start_stream(**headers)
        self.event({"method": "notifications/message", "params": {"data": "working"}})
        self.event({"id": 999, **result(content=[], structuredContent="someone else's")})
        self.event(whole)
        return self.chunk(b"")

    def start_stream(self, **headers):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.chunk(b": hello\r\n\r\nretry: 10\nid: 1\ndata: \n\n")

    def chunk(self, data):
        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def event(self, message, end=b"\r\n\r\n"):
        """Send an event with its data on several lines, and the whole in pieces that fit nothing."""
        lines = json.dumps(message, indent=None if len(str(message)) > 10_000 else 1).split("\n")
        data = b"event: message\r\n" + b"\r\n".join(b"data: " + line.encode() for line in lines) + end
        size = max(7, len(data) // 50)
        for start in range(0, len(data), size):
            self.chunk(data[start : start + size])

    def misbehave(self, name, message):
        """Do something else than answer a call. False if this tool behaves."""
        fine = {"jsonrpc": "2.0", "id": message["id"], **result(content=[])}
        body = json.dumps(fine).encode()
        if name in STATUSES:
            # With a body that looks like a good answer, which it is not.
            self.answer(STATUSES[name], b"" if name == "status-204" else body, "application/json")
        elif name == "hang up":
            self.close_connection = True
        elif name == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            os.close(self.connection.detach())
            self.close_connection = True
        elif name == "half":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:-5])
            self.close_connection = True
        elif name in ("half stream", "cut stream"):
            self.start_stream()
            self.event(fine, end=b"\r\n")  # without the empty line that ends an event
            if name == "half stream":
                self.chunk(b"")
            self.close_connection = True
        elif name == "webpage":
            self.answer(200, body, "text/html")
        elif name == "not http":
            self.wfile.write(b"hello\r\n\r\n")
            self.close_connection = True
        elif name == "other id":
            self.answer(200, body.replace(b'"id": ', b'"id": 1'), "application/json")
        elif name == "ask" and "old" in QUIRKS:
            self.start_stream()
            self.event({"id": "q1", "method": "ping"})
            self.event({"id": "q2", "method": "elicitation/create", "params": {}})
            replies = sorted((answers.get(timeout=20) for _ in range(2)), key=lambda reply: reply["id"])
            self.event({"id": message["id"], **result(content=[], structuredContent=replies)})
            self.chunk(b"")
        elif name == "ask twice":
            self.start_stream()
            self.event({"id": "q1", "method": "ping"})
            self.event(fine)
            self.chunk(b"")
        elif name in ("drip", "drip stream"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if name == "drip" else "text/event-stream")
            self.end_headers()
            while True:
                self.wfile.write(b" " if name == "drip" else b":\n")
                time.sleep(0.05)
        elif name == "drip headers":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            while True:
                self.wfile.write(b"x")
                time.sleep(0.05)
        elif name == "huge":
            self.answer(200, b" " * 3000 + body, "application/json")
        elif name == "huge stream":
            self.start_stream()
            self.chunk(b"data: " + b" " * 3000)
        elif name == "echo token":
            text = {"type": "text", "text": f"bad token {self.headers['Authorization']}"}
            self.reply(message, result(content=[text], isError=True))
        else:
            return False
        return True


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        TCPServer.server_bind(self)  # HTTPServer also looks up its own name, which takes 35 seconds on some Macs
        self.server_port = self.server_address[1]

    def handle_error(self, *_):
        pass  # clients that hang up are what this is for


def main():
    server = Server(("127.0.0.1", 0), Handler)
    if "tls" in QUIRKS:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain("cert.pem", "key.pem")
        # The handshake happens in the thread of each connection, and not while accepting it.
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    print(server.server_port, flush=True)
    threading.Thread(target=lambda: (sys.stdin.read(), Path("stopped").touch(), server.shutdown()), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
