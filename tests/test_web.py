import contextlib
import gc
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime import mcp, web
from intent_runtime.mcp import NoAnswer, NotCalled, ToolError, returned
from intent_runtime.web import WebServer, address, encoded, mirrored

SERVER = Path(__file__).resolve().parent / "web_server.py"
TOKEN = "s3cret-token"


class WebServers(unittest.TestCase):
    """Starts pretend servers, which work in ``self.directory``."""

    def setUp(self):
        super().setUp()
        # Python only prints what goes wrong while it cleans up something that we did not close.
        left_open = []
        hook = mock.patch.object(sys, "unraisablehook", lambda problem: left_open.append(problem.exc_value))
        hook.start()
        self.addCleanup(hook.stop)
        self.addCleanup(lambda: (gc.collect(), self.assertEqual(left_open, [])))

    @contextlib.contextmanager
    def running(self, *quirks):
        """A pretend server, as its address."""
        command = [sys.executable, str(SERVER), *quirks]
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}
        with subprocess.Popen(command, cwd=self.directory, **pipes) as process:
            try:
                scheme = "https" if "tls" in quirks else "http"
                yield f"{scheme}://127.0.0.1:{process.stdout.readline().strip()}/mcp"
            finally:
                process.kill()

    def received(self):
        """What reached the server since the last time we looked."""
        path = self.directory / "received"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return [json.loads(line) for line in lines]


class WebCase(WebServers):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def hurry(self, server):
        """Let the time limit of a server come soon, now that we are connected."""
        server.deadline = time.monotonic() + 0.5

    def methods(self):
        return [request["method"] for request in self.received()]


class WebTests(WebCase):
    def test_every_kind_of_server(self):
        handshake = ["initialize", "notifications/initialized"]
        for quirks, before, after in (
            ((), ["server/discover"], []),
            (("stream",), ["server/discover"], []),
            (("old",), ["server/discover", *handshake], ["DELETE"]),
            (("old", "stream"), ["server/discover", *handshake], ["DELETE"]),
            (("old", "sessionless"), ["server/discover", *handshake], []),
        ):
            with self.subTest(quirks), self.running(*quirks) as url:
                with WebServer(url, timeout=30) as server:
                    names = [tool["name"] for tool in server.tools()]
                    self.assertEqual(names, ["ship", "find"] + (["route"] if "old" not in quirks else []))
                    answer = returned(server.call("ship", {"reference": "k"}))
                self.assertEqual(answer, {"tracking": "P-1", "got": {"reference": "k"}})
                requests = self.received()
                methods = [request["method"] for request in requests]
                self.assertEqual(methods, [*before, "tools/list", "tools/call", *after])
                self.assertEqual(server.modern, "old" not in quirks)
                for request in requests:
                    self.assertEqual("Authorization" in request["headers"], False)
                    if request["method"] != "initialize":
                        versions = {mcp.VERSION} if server.modern else {mcp.VERSION, "2025-11-25"}
                        self.assertIn(request["headers"]["MCP-Protocol-Version"], versions)

    def test_the_token(self):
        with self.running("login") as url:
            with WebServer(url, TOKEN, 30) as server:
                server.tools()
                server.call("ship", {})
                with self.assertRaisesRegex(ToolError, r"^bad token Bearer \(the token\)$"):
                    server.call("echo token", {})
            requests = self.received()
            self.assertEqual(len(requests), 4)
            self.assertEqual({r["headers"]["Authorization"] for r in requests}, {f"Bearer {TOKEN}"})
            for token, says in ((None, "127.0.0.1: the server wants a token: x"), ("wrong-t0ken", "did not accept")):
                with self.subTest(token), self.assertRaisesRegex(NotCalled, says) as caught, WebServer(url, token, 30):
                    pass
                self.assertNotIn("wrong", str(caught.exception))  # not even where the message was cut off
                self.assertEqual(self.methods(), ["server/discover"])  # no use in trying the old way
        for token in ("", "two words", "new\nline", "é"):
            with self.subTest(token), self.assertRaisesRegex(ValueError, "the token is empty, or has") as caught:
                WebServer("https://example.com", token)
            self.assertNotIn(token or "two", str(caught.exception))

    def test_servers_we_cannot_use(self):
        for quirks, says, received in (
            (("moved",), "has moved to http://127.0.0.1:1/elsewhere$", 1),
            (("busy",), "answered 503 Service Unavailable: try later$", 1),
            (("webpage",), "sent text/html, which is not an answer", 1),
            (("newer",), "only knows other versions of MCP: 2027-12-25", 1),
            (("newer", "strict"), "only knows other versions of MCP: 2027-12-25", 1),
            (("admits",), "answered 400 Bad Request: too late", 2),
            (("old", "ancient"), "wants version '1999-01-01'", 2),
            (("old", "spoilt"), "a session number that can't be used", 2),
        ):
            with (
                self.subTest(quirks),
                self.running(*quirks) as url,
                self.assertRaisesRegex(NotCalled, f"^127.0.0.1: .*{says}"),
                WebServer(url, timeout=30),
            ):
                pass
            self.assertEqual(len(self.received()), received)
        for url, says in (
            ("http://127.0.0.1:1/?key=secret", "could not connect to 127.0.0.1: Connection refused$"),
            ("https://nowhere.invalid/?key=secret", "could not find nowhere.invalid: "),
            (f"https://{'a' * 70}.invalid", "could not find a*.invalid: "),
        ):
            with self.subTest(url), self.assertRaisesRegex(NotCalled, says) as caught, WebServer(url, timeout=30):
                pass
            self.assertNotIn("secret", str(caught.exception))

    def test_lists_of_tools(self):
        for quirk, says in (("endless", "never ends"), ("shapeless", "something else")):
            with (
                self.subTest(quirk),
                self.running(quirk, "old") as url,
                WebServer(url, timeout=30) as server,
                self.assertRaisesRegex(NotCalled, says),
            ):
                server.tools()
        with self.running("pages") as url, WebServer(url, timeout=30) as server:
            self.assertEqual([tool["name"] for tool in server.tools()], ["ship", "find"])

    def test_only_a_clear_answer_counts(self):
        for quirks in ((), ("stream",), ("old", "stream")):
            with self.running(*quirks) as url, WebServer(url, timeout=30) as server:
                self.received()
                for tool, error, says in (
                    ("fail", ToolError, "^the depot is closed$"),
                    ("error", ToolError, "^out of order$"),
                    ("rubbish", NoAnswer, "without a result"),
                    ("empty", NoAnswer, "not the result of a tool"),
                    ("odd", NoAnswer, "unknown type: 'task'"),
                    ("status-204", NoAnswer, "answered 204 No Content$"),
                    ("status-400", NoAnswer, "answered 400 Bad Request: {"),
                    ("status-401", NoAnswer, "wants a token"),
                    ("status-429", NoAnswer, "answered 429 Too Many Requests: {"),
                    ("status-503", NoAnswer, "answered 503 Service Unavailable: {"),
                    ("moved", NoAnswer, "has moved to http://127.0.0.1:1/elsewhere$"),
                    ("hang up", NoAnswer, "hung up before the end of its answer"),
                    ("reset", NoAnswer, "the connection broke: Connection reset by peer"),
                    ("half", NoAnswer, "ended its response without a reply"),
                    ("half stream", NoAnswer, "ended its response without a reply"),
                    ("cut stream", NoAnswer, "ended its response without a reply"),
                    ("webpage", NoAnswer, "sent text/html"),
                    ("not http", NoAnswer, "something that we can't read: BadStatusLine"),
                    ("other id", NoAnswer, "ended its response without a reply"),
                ):
                    with self.subTest(tool, quirks=quirks):
                        with self.assertRaisesRegex(error, says) as caught:
                            server.call(tool, {})
                        self.assertNotIsInstance(caught.exception, NotCalled)
                        self.assertEqual(self.methods(), ["tools/call"])  # never twice
                self.assertEqual(server.call("batch", {})["content"], [])
                with self.assertRaisesRegex(NoAnswer, "hung up before the end"):
                    server.call("stop", {})
                # Now it is gone, and the next call certainly does not reach it.
                with self.assertRaisesRegex(NotCalled, "could not connect to 127.0.0.1"):
                    server.call("ship", {})

    def test_the_time_limit_is_for_everything(self):
        start = time.monotonic()
        with (
            self.running("deaf") as url,
            self.assertRaisesRegex(NotCalled, "timed out after 0.5 seconds"),
            WebServer(url, timeout=0.5),
        ):
            pass
        with self.running() as url, WebServer(url, timeout=30) as server:
            for tool in ("sleep", "drip", "drip stream", "drip headers"):
                with self.subTest(tool), self.assertRaisesRegex(NoAnswer, "timed out after 30 seconds"):
                    self.hurry(server)
                    server.call(tool, {"words": "x" * 1_000_000})
        self.assertLess(time.monotonic() - start, 20)
        # Nobody accepts the connection, or nobody encrypts it. Nothing was sent, so nothing was called.
        with socket.create_server(("127.0.0.1", 0)) as listening:
            url = f"https://127.0.0.1:{listening.getsockname()[1]}"
            with self.assertRaisesRegex(NotCalled, "timed out after 0.3 seconds"), WebServer(url, timeout=0.3):
                pass

    def test_it_tries_every_address(self):
        """A name can have several, and "localhost" often has one where nobody listens."""
        with self.running() as url:
            port = address(url).port
            real = socket.getaddrinfo("127.0.0.1", port, type=socket.SOCK_STREAM)
            dead = socket.getaddrinfo("127.0.0.1", 1, type=socket.SOCK_STREAM)
            with (
                mock.patch.object(web.socket, "getaddrinfo", return_value=dead + real),
                WebServer(f"http://localhost:{port}/mcp", timeout=30) as server,
            ):
                server.call("ship", {})
            self.assertEqual(self.methods(), ["server/discover", "tools/call"])

    def test_questions_are_declined(self):
        with self.running() as url, WebServer(url, timeout=30) as server:
            with self.assertRaisesRegex(NoAnswer, "asked for more input"):
                server.call("ask", {})
            self.received()
            server.call("ask twice", {})  # new servers must not ask this way, so they get no answer
            self.assertEqual(self.methods(), ["tools/call"])
        with self.running("old") as url, WebServer(url, timeout=30) as server:
            ping, question = returned(server.call("ask", {}))
            self.assertEqual((ping["id"], ping["result"]), ("q1", {}))
            self.assertEqual((question["id"], question["error"]["code"]), ("q2", -32601))
            # If our answer does not arrive, the call itself may still have worked. It was certainly made.
            for error in (NotCalled, NoAnswer):
                with mock.patch.object(server, "_tell", side_effect=error("gone")) as tell:
                    self.assertEqual(server.call("ask twice", {})["content"], [])
                    tell.assert_called_once()

    def test_giving_up_is_said_to_older_servers(self):
        """They go on after we hang up, unless we say that we don't want the answer any more."""
        for quirks, tool, expected in (
            (("old",), "sleep", ["notifications/cancelled", "DELETE"]),
            (("old", "sessionless"), "sleep", ["notifications/cancelled"]),
            (("old",), "drip stream", ["notifications/cancelled", "DELETE"]),
            (("old",), "status-503", ["DELETE"]),
            ((), "sleep", []),  # hanging up is enough
        ):
            with self.subTest(tool, quirks=quirks), self.running(*quirks) as url:
                with self.assertRaises(NoAnswer), WebServer(url, timeout=30) as server:
                    self.hurry(server)
                    server.call(tool, {})
                requests = self.received()
                call = next(i for i, request in enumerate(requests) if request["method"] == "tools/call")
                self.assertEqual([request["method"] for request in requests[call + 1 :]], expected)
                if "notifications/cancelled" in expected:
                    cancelled = requests[call + 1]["message"]["params"]
                    self.assertEqual(cancelled, {"requestId": requests[call]["message"]["id"]})

    def test_saying_goodbye_never_hides_what_happened(self):
        with self.running("old") as url, mock.patch.object(web, "GOODBYE", 0.3):
            with WebServer(url, timeout=30) as server:
                answer = server.call("ship", {})
                with self.assertRaises(NoAnswer):
                    server.call("stop", {})
            self.assertEqual(returned(answer)["tracking"], "P-1")

    def test_large_messages(self):
        words = "é" * 300_000
        for quirks in ((), ("stream",)):
            with self.subTest(quirks), self.running(*quirks) as url, WebServer(url, timeout=30) as server:
                self.assertEqual(returned(server.call("ship", {"words": words}))["got"], {"words": words})
                for tool in ("huge", "huge stream"):
                    with mock.patch.object(mcp, "MESSAGE_LIMIT", 1000), self.assertRaisesRegex(NoAnswer, "than 1,000"):
                        server.call(tool, {})

    def test_arguments_in_headers(self):
        """The pretend server compares them with the message, as the protocol says."""
        with self.running() as url, WebServer(url, timeout=30) as server:
            self.assertNotIn("confused", [tool["name"] for tool in server.tools()])
            for arguments, sent in (
                ({}, {}),
                ({"region": None, "parcel": {}}, {}),
                ({"region": "us-west1", "note": "x"}, {"Mcp-Param-Region": "us-west1"}),
                (
                    {"region": "Kaapstad é\r\nX: y", "parcel": {"weight": -7}},
                    {"Mcp-Param-Region": "=?base64?S2FhcHN0YWQgw6kNClg6IHk=?=", "Mcp-Param-Weight": "-7"},
                ),
            ):
                with self.subTest(arguments):
                    self.received()
                    with self.assertRaisesRegex(ToolError, "no reason given"):  # from the tool, not the headers
                        server.call("route", arguments)
                    headers = self.received()[0]["headers"]
                    self.assertEqual({k: v for k, v in headers.items() if k.startswith("Mcp-Param")}, sent)
            for value in (2**53, 1.5, ["x"], {}):
                with self.subTest(value), self.assertRaisesRegex(NotCalled, "wants parcel.weight in a header"):
                    server.call("route", {"parcel": {"weight": value}})
            self.assertEqual(self.methods(), [])
            with self.assertRaises(ToolError):
                server.call("naïve tool", {})
            self.assertEqual(self.received()[0]["headers"]["Mcp-Name"], "=?base64?bmHDr3ZlIHRvb2w=?=")


class RuleTests(unittest.TestCase):
    def test_addresses(self):
        for url in (
            "https://example.com",
            "https://example.com:8443/mcp/?a=b",
            "HTTPS://Example.com/mcp",
            "http://localhost:8000/mcp",
            "http://127.0.0.1/mcp",
            "http://[::1]:8000/",
        ):
            with self.subTest(url):
                self.assertTrue(address(url).hostname)
        for url, says in (
            ("http://example.com/mcp", "unless it is on this computer"),
            ("http://localhost.example.com", "unless it is on this computer"),
            ("http://127.0.0.1.example.com", "unless it is on this computer"),
            ("http://0.0.0.0", "unless it is on this computer"),
            ("example.com", "must start with https"),
            ("ftp://example.com", "must start with https"),
            ("https:///mcp", "must start with https"),
            ("https://me:secret@example.com", "use a token"),
            ("http://localhost@example.com", "unless it is on this computer"),
            ("https://example.com/#secret", "can't have a #"),
            ("https://example.com:0", "can't exist"),
            ("https://example.com:99999", "can't exist"),
            ("https://[secret", "can't exist"),
            ("https://example.com/a b", "can't be sent"),
            ("https://example.com/\r\nX: y", "can't be sent"),
            ("https://exämple.com", "can't be sent"),
            ("", "can't be sent"),
        ):
            with self.subTest(url), self.assertRaisesRegex(ValueError, says) as caught:
                address(url)
            self.assertNotIn("secret", str(caught.exception))

    def test_texts_in_headers(self):
        """The examples from the protocol, and some edges."""
        for value, expected in (
            ("us-west1", "us-west1"),
            ("Hello, 世界", "=?base64?SGVsbG8sIOS4lueVjA==?="),
            (" padded ", "=?base64?IHBhZGRlZCA=?="),
            ("line1\nline2", "=?base64?bGluZTEKbGluZTI=?="),
            ("=?base64?literal?=", "=?base64?PT9iYXNlNjQ/bGl0ZXJhbD89?="),
            ("two words", "two words"),
            ("x", "x"),
            ("", ""),
            ("end\n", "=?base64?ZW5kCg==?="),
        ):
            with self.subTest(value):
                self.assertEqual(encoded(value), expected)

    def test_which_arguments_go_in_headers(self):
        marked = {"type": "string", "x-mcp-header": "Region"}
        for schema, expected in (
            (None, {}),
            ({"properties": {"a": {"type": "string"}}}, {}),
            ({"properties": {"a": marked}}, {"Region": ("a",)}),
            ({"properties": {"a": {"properties": {"b": marked}}}}, {"Region": ("a", "b")}),
            ({"properties": {"properties": marked}}, {"Region": ("properties",)}),
            ({"properties": {"a": {"type": "string", "default": {"x-mcp-header": 1}}}}, {}),
        ):
            with self.subTest(schema):
                self.assertEqual(mirrored(schema), expected)
        for schema in (
            marked,
            {"properties": {"a": {"items": marked}}},
            {"properties": {"a": {"anyOf": [marked, {"type": "null"}]}}},
            {"properties": {"a": {"anyOf": [{"properties": {"b": marked}}]}}},
            {"$defs": {"A": marked}},
            {"properties": {"a": marked, "b": {**marked, "x-mcp-header": "REGION"}}},
            *({"properties": {"a": {**marked, "type": kind}}} for kind in ("number", "object", None, ["string"])),
            *({"properties": {"a": {**marked, "x-mcp-header": name}}} for name in ("", "a b", "a\r\nb", "é", 1, None)),
        ):
            with self.subTest(schema), self.assertRaises(ValueError):
                mirrored(schema)


@unittest.skipUnless(shutil.which("openssl"), "needs openssl to make a certificate")
class EncryptionTests(WebCase):
    def setUp(self):
        super().setUp()
        self.certificate("127.0.0.1")

    def certificate(self, host):
        config = self.directory / "openssl.cnf"
        config.write_text(
            "[req]\ndistinguished_name = name\nx509_extensions = more\nprompt = no\n[name]\nCN = test\n"
            f"[more]\nsubjectAltName = IP:{host}\nbasicConstraints = critical,CA:TRUE\n"
        )
        command = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-config", str(config)]
        files = ["-keyout", str(self.directory / "key.pem"), "-out", str(self.directory / "cert.pem")]
        subprocess.run(command + files, check=True, capture_output=True)

    def trusted(self):
        return mock.patch.dict(os.environ, SSL_CERT_FILE=str(self.directory / "cert.pem"))

    def test_an_encrypted_connection(self):
        for quirks in ((), ("stream",), ("old",)):
            with (
                self.subTest(quirks),
                self.running("tls", *quirks) as url,
                self.trusted(),
                WebServer(url, TOKEN, timeout=30) as server,
            ):
                self.assertEqual(returned(server.call("ship", {"a": "b"}))["got"], {"a": "b"})
                for tool in ("hang up", "half", "drip"):
                    self.hurry(server)
                    with self.assertRaises(NoAnswer):
                        server.call(tool, {})

    def test_only_a_server_that_proves_who_it_is_gets_the_token(self):
        with self.running("tls") as url:
            with self.assertRaisesRegex(NotCalled, "certificate verify failed"), WebServer(url, TOKEN, timeout=30):
                pass
            self.assertEqual(self.received(), [])
        self.certificate("127.0.0.2")
        with self.running("tls") as url, self.trusted():
            with self.assertRaisesRegex(NotCalled, "certificate verify failed"), WebServer(url, TOKEN, timeout=30):
                pass
            self.assertEqual(self.received(), [])
        with self.running() as url:
            url = url.replace("http://", "https://")
            with self.assertRaisesRegex(NotCalled, "could not connect to 127.0.0.1"), WebServer(url, TOKEN, timeout=30):
                pass
            self.assertEqual(self.received(), [])


if __name__ == "__main__":
    unittest.main()
