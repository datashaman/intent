import contextlib
import json
import os
import select
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime import mcp
from intent_runtime.mcp import NoAnswer, NotCalled, Server, ToolError, returned

SERVER = Path(__file__).resolve().parent / "mcp_server.py"


class ClientTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def hurry(self, **seconds):
        """Wait less than usual, where a test has to wait for something that never comes."""
        return mock.patch.multiple(mcp, **seconds)

    def server(self, *quirks, **options):
        return Server([sys.executable, str(SERVER), *quirks], self.directory, **options)

    def received(self):
        """The methods that reached the server since the last time we looked."""
        path = self.directory / "received"
        lines = path.read_text().splitlines() if path.exists() else []
        path.unlink(missing_ok=True)
        return [json.loads(line).get("method", "reply") for line in lines]

    def test_both_kinds_of_server(self):
        handshake = ["initialize", "notifications/initialized"]
        for quirks, before in (
            ((), ["server/discover"]),
            (("old",), ["server/discover", *handshake]),
            (("old", "silent"), ["server/discover", *handshake]),
            (("old", "slow"), ["server/discover", *handshake]),
            (("old", "fragile"), ["server/discover", *handshake]),
        ):
            with self.subTest(quirks):
                probe = 0.3 if {"silent", "slow"} & set(quirks) else 30
                with self.hurry(PROBE=probe), self.server(*quirks) as server:
                    self.assertEqual([tool["name"] for tool in server.tools()], ["ship", "find"])
                    answer = returned(server.call("ship", {"reference": "k"}))
                self.assertEqual(answer, {"tracking": "P-1", "got": {"reference": "k"}})
                self.assertEqual(self.received(), [*before, "tools/list", "tools/call"])
                self.assertEqual(server.modern, "old" not in quirks)

    def test_a_new_server_that_starts_slowly_is_not_taken_for_an_old_one(self):
        with self.hurry(PROBE=0.3), self.server("slow") as server:
            self.assertTrue(server.modern)
            self.assertEqual(returned(server.call("text", {})), {"tracking": "P-2"})
        self.assertEqual(self.received()[:2], ["server/discover", "initialize"])

    def test_servers_we_cannot_use(self):
        for quirks, message in (
            (("broken",), "the server stopped"),
            (("newer",), "only knows other versions of MCP: 2027-12-25"),
            (("newer", "strict"), "only knows other versions of MCP: 2027-12-25"),
            (("newer", "strict", "slow"), "only knows other versions of MCP: 2027-12-25"),
            (("admits",), "did not accept any version of MCP that we know: too late"),
            (("old", "ancient"), "wants version '1999-01-01'"),
        ):
            with (
                self.subTest(quirks),
                self.hurry(PROBE=0.3 if "slow" in quirks else 30),
                self.assertRaisesRegex(NotCalled, message),
                self.server(*quirks),
            ):
                pass
            self.assertNotIn("tools/call", self.received())
        for argv in (["./missing"], [str(self.directory)]):
            with self.subTest(argv), self.assertRaisesRegex(NotCalled, "could not start"), Server(argv, self.directory):
                pass

    def test_lists_of_tools(self):
        with self.server("pages") as server:
            self.assertEqual([tool["name"] for tool in server.tools()], ["ship", "find"])
        for quirk, message in (("endless", "never ends"), ("shapeless", "something else")):
            with self.subTest(quirk), self.server(quirk) as server, self.assertRaisesRegex(NotCalled, message):
                server.tools()

    def test_an_error_and_no_answer_are_different(self):
        for kind in ((), ("old",)):
            for tool, error, message in (
                ("fail", ToolError, "^the depot is closed$"),
                ("error", ToolError, "^out of order$"),
                ("unknown", ToolError, "no reason given"),
                ("stop", NoAnswer, "stopped without answering"),
                ("rubbish", NoAnswer, "without a result"),
                ("empty", NoAnswer, "not the result of a tool"),
                ("odd", NoAnswer, "unknown type: 'task'"),
            ):
                with self.subTest(tool, kind=kind), self.server(*kind) as server:
                    with self.assertRaisesRegex(error, message):
                        server.call(tool, {})
                    self.assertEqual(self.received()[-1], "tools/call")

    def test_a_server_that_was_gone_before_the_call(self):
        with self.server() as server:
            server.process.kill()
            server.process.wait()
            with self.assertRaises(NoAnswer):  # it might have read the call, as far as we can tell
                server.call("ship", {})

    def test_questions_are_declined(self):
        with self.server() as server, self.assertRaisesRegex(NoAnswer, "asked for more input"):
            server.call("ask", {})
        with self.server("old") as server:
            ping, question = returned(server.call("ask", {}))
        self.assertEqual((ping["id"], ping["result"]), ("q1", {}))
        self.assertEqual((question["id"], question["error"]["code"]), ("q2", -32601))

    def test_only_the_reply_to_our_call_counts(self):
        with self.server() as server:
            self.assertIsNone(returned(server.call("noisy", {})))
            self.assertEqual(server.call("batch", {})["content"], [])
            with mock.patch.object(mcp, "MESSAGE_LIMIT", 1000), self.assertRaisesRegex(NoAnswer, "more than 1,000"):
                server.call("huge", {})

    def test_the_time_limit_is_for_everything(self):
        for quirks, error, timeout in (
            (("old", "silent", "mute"), NotCalled, 0.5),
            (("slow",), NotCalled, 0.3),
            ((), NoAnswer, 2),
        ):
            with (
                self.subTest(quirks),
                self.hurry(PROBE=0.1 if quirks else 30, GRACE=0.2),
                self.assertRaisesRegex(error, f"timed out after {timeout} seconds"),
                self.server(*quirks, timeout=timeout) as server,
            ):
                server.call("sleep", {})
        # Also if the server does not even read what we send.
        with (
            self.hurry(GRACE=0.2),
            self.server("deaf", timeout=2) as server,
            self.assertRaisesRegex(NoAnswer, "timed out"),
        ):
            server.call("sleep", {"words": "x" * 1_000_000})

    def test_large_messages_in_both_directions(self):
        words = "é" * 300_000
        with self.server() as server:
            self.assertEqual(returned(server.call("ship", {"words": words}))["got"], {"words": words})

    def test_a_server_is_always_stopped_with_its_children(self):
        reader, writer = os.pipe()
        with (
            contextlib.closing(os.fdopen(reader, "rb")) as end,
            self.hurry(GRACE=0.3),
            self.server("stays", "parent", pass_fds=[writer]) as server,
        ):
            os.close(writer)
            self.assertEqual(select.select([end], [], [], 0.1)[0], [])  # the server has it open too
            process, start = server.process, time.monotonic()
            server.__exit__()
            self.assertEqual(end.read(), b"")  # nobody has the other end any more
            self.assertLess(time.monotonic() - start, 20)
            self.assertLess(process.returncode, 0)
        with self.hurry(GRACE=30), self.server() as server:
            process = server.process
        self.assertEqual(process.returncode, 0)  # a well-behaved one is not killed

    def test_the_example_courier(self):
        """A parcel is found by its own reference only. Otherwise a step could be taken for done by mistake."""
        courier = [sys.executable, str(SERVER.parent.parent / "examples" / "warehouse" / "courier.py")]
        parcel = {"sku": "WIDGET", "quantity": 1}
        with mock.patch.dict(os.environ, WAREHOUSE_WORLD=str(self.directory / "world.json")):
            with Server(courier) as server, self.assertRaises(NoAnswer):
                server.call("book_parcel", {"reference": "first", **parcel})
            with Server(courier) as server:
                self.assertEqual(
                    returned(server.call("book_parcel", {"reference": "second", **parcel})), {"number": "PARCEL-2"}
                )
                for reference, numbers in (("first", ["PARCEL-1"]), ("second", ["PARCEL-2"]), ("third", [])):
                    found = returned(server.call("find_parcels", {"reference": reference}))
                    self.assertEqual([parcel["number"] for parcel in found["parcels"]], numbers)
                for name, arguments in (("cancel_parcel", {"number": "PARCEL-3"}), ("find_parcels", {}), ("lose", {})):
                    with self.subTest(name), self.assertRaises(ToolError):
                        server.call(name, arguments)


if __name__ == "__main__":
    unittest.main()
