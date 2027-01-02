import contextlib
import json
import random
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from intent_runtime.assistant import LIMIT
from intent_runtime.effects import Handler, Unsettled, run_with_handlers
from intent_runtime.language import parse
from intent_runtime.mcp import OLD_VERSIONS, VERSION, Server, ToolError, text
from intent_runtime.runtime import Journal
from intent_runtime.serving import Request, Serving, Stopped

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "examples" / "warehouse" / "warehouse.intent"
ORDER = {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "pending", "stock": None, "tracking": None}
META = {"io.modelcontextprotocol/protocolVersion": VERSION, "io.modelcontextprotocol/clientCapabilities": {}}


class AssistantCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "intent.db"
        self.spec, self.seed = SPEC, SPEC.with_name("warehouse.seed.json")
        self.source = SPEC.read_text()
        self.domain = parse(self.source)

    def orders(self, number):
        """Start with this many new orders, which all fit in both warehouses."""
        stock = {"sku": "WIDGET", "capacity": number, "available": number}
        state = {"Order": {f"o{i:04}": ORDER for i in range(number)}, "Stock": {"north": stock, "south": stock}}
        self.seed = self.directory / "seed.json"
        self.seed.write_text(json.dumps(state | {"Payment": {}, "Delivery": {}}))

    def arguments(self, *args):
        files = "--spec", self.spec, "--seed", self.seed, "--db", self.db
        return [sys.executable, "-m", "intent_runtime", *map(str, files), *args]

    def journal(self):
        journal = Journal(self.db, self.source, self.domain, json.loads((ROOT / self.seed).read_text()))
        self.addCleanup(journal.close)
        return journal


class ToolTests(AssistantCase):
    """What the tools say, through our own client."""

    def setUp(self):
        super().setUp()
        self.server = None

    def ask(self, tool, **arguments):
        if self.server is None:
            self.server = self.enterContext(Server(self.arguments("mcp-server"), ROOT))
        return text(self.server.call(tool, arguments))

    def json(self, tool, **arguments):
        return json.loads(self.ask(tool, **arguments))

    def refused(self, message, tool, **arguments):
        with self.assertRaisesRegex(ToolError, message):
            self.ask(tool, **arguments)

    def test_the_tools(self):
        self.ask("rules")
        tools = {tool["name"]: tool for tool in self.server.tools()}
        self.assertEqual(list(tools), ["status", "rules", "plan", "history"])
        self.assertTrue(all(tool["annotations"]["readOnlyHint"] for tool in tools.values()))
        schema = tools["plan"]["inputSchema"]
        self.assertEqual(schema["properties"]["objective"]["enum"], ["fulfil_orders", "ship_order", "recall_orders"])
        self.assertEqual(schema["required"], ["objective"])
        self.assertIn("ship_order needs records: order (the ID of the Order).", tools["plan"]["description"])

    def test_status_and_rules(self):
        status, seed = self.json("status"), json.loads(self.seed.read_text())
        self.assertEqual((status["revision"], status["state"]), (0, seed))
        self.assertEqual(status["objectives"], {"fulfil_orders": False, "recall_orders": True})
        self.assertEqual(list(status["evaluations"]), ["no_unpaid_shipments", "all_paid_shipped"])
        self.assertFalse({"left_out", "unsettled"} & set(status))
        self.assertEqual(self.json("status", record="north")["state"], {"Stock": {"north": seed["Stock"]["north"]}})
        self.refused("There is no record with the ID nort", "status", record="nort")
        self.assertEqual(self.ask("rules"), self.source)

    def test_a_plan_is_the_same_as_on_the_command_line(self):
        for about in ((), ("order=B-large",)):
            name = "ship_order" if about else "fulfil_orders"
            records = {"records": {"order": "B-large"}} if about else {}
            done = subprocess.run(self.arguments("plan", name, *about), cwd=ROOT, capture_output=True, check=True)
            found = self.json("plan", objective=name, **records)
            steps = json.loads(done.stdout)["plan"]
            self.assertEqual(found, {"objective": name, **records, "revision": 0, "steps": steps})
            self.assertGreaterEqual(len(steps), 3)
        self.assertEqual(self.json("plan", objective="recall_orders")["steps"], [])

    def test_what_is_impossible_or_wrong_is_explained(self):
        self.refused("^No legal plan", "plan", objective="ship_order", records={"order": "C-unpaid"})
        self.refused(r"needs: order \(the ID of the Order\)", "plan", objective="ship_order")
        self.refused("needs: order", "plan", objective="ship_order", records={})
        self.refused("Unknown Order ID: Z", "plan", objective="ship_order", records={"order": "Z"})
        self.refused("fulfil_orders has no parameter order", "plan", objective="fulfil_orders", records={"order": "Z"})
        self.refused("objective must be one of: fulfil_orders, ship_order", "plan", objective="ship")
        self.refused("objective must be of type string, not 3", "plan", objective=3)
        self.refused(
            "records.order must be of type string, not null", "plan", objective="ship_order", records={"order": None}
        )
        self.refused("Missing argument: objective", "plan")
        self.refused("Unknown argument: db, spec. This tool has: none", "rules", spec="x", db="y")
        self.refused("Unknown tool: run", "run", objective="fulfil_orders")

    def test_history(self):
        journal = self.journal()
        journal.take_in("receive", {"order": "D"}, {"order.sku": "WIDGET", "order.quantity": 1})
        journal.take_in("pay", {"payment": "P", "order": "D"}, {})
        journal.take_in("deliver", {"delivery": "T", "stock": "south"}, {"delivery.quantity": 3})
        found = self.json("history")
        self.assertEqual(found, {"attempts": [], "changes": journal.events()[::-1]})
        events = [change["event"] for change in self.json("history", record="D")["changes"]]
        self.assertEqual(events, ["PaymentReceived", "OrderReceived"])
        self.assertEqual(len(self.json("history", record="south")["changes"]), 1)
        self.assertEqual(self.json("history", record="Z"), {"attempts": [], "changes": []})

    def test_a_step_that_is_not_settled(self):
        def perform(step):
            if step.action.capability == "ship":
                raise TimeoutError("the line went dead")
            return None

        self.spec, self.seed = self.spec.relative_to(ROOT), self.seed.relative_to(ROOT)  # where the server starts
        journal = self.journal()
        with self.assertRaises(Unsettled):
            run_with_handlers(journal, "fulfil_orders", {name: Handler(perform) for name in self.domain.capabilities})
        status, proposed = self.json("status"), self.json("plan", objective="fulfil_orders")
        about = status["unsettled"]
        self.assertEqual(proposed["unsettled"], about)
        self.assertEqual((about["attempt"], about["step"]), (3, "ship(order=A-small)"))
        self.assertEqual(about["known"], "TimeoutError: the line went dead")
        latest = self.json("history")["attempts"][0]
        self.assertEqual((latest["step"], latest["outcome"]), ("ship(order=A-small)", "not known yet"))
        self.assertEqual(latest["error"], "TimeoutError: the line went dead")

        # The person can use the command as it is, from any directory.
        command = shlex.split(about["what_now"].split("then runs: ")[1].removesuffix(" (or not-done)"))
        self.assertEqual((command[0], command[-1]), ("intent", "order.tracking=..."))
        command[:1] = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); "]
        command[2] += "from intent_runtime.__main__ import main; sys.exit(main())"
        subprocess.run([*command[:-1], "order.tracking=1Z"], cwd=self.directory, check=True, capture_output=True)
        status = self.json("status", record="A-small")
        self.assertNotIn("unsettled", status)
        self.assertEqual(status["state"]["Order"]["A-small"]["tracking"], "1Z")

    def test_long_answers_are_cut_off(self):
        self.orders(1000)
        status = self.ask("status")
        self.assertLess(len(status), LIMIT * 1.2)
        self.assertGreater(len(status), LIMIT * 0.8)  # what the others don't need is used
        status = json.loads(status)
        self.assertEqual(len(status["state"]["Stock"]), 2)
        self.assertEqual(status["left_out"]["Order"], 1000 - len(status["state"]["Order"]))
        self.assertIn("Use the argument record", status["left_out"]["note"])
        self.assertEqual(self.json("status", record="o0999")["state"], {"Order": {"o0999": ORDER}})
        journal = self.journal()
        for i in range(200):
            journal.take_in("deliver", {"delivery": f"T{i}", "stock": "south"}, {"delivery.quantity": 1})
        history = self.ask("history")
        self.assertLess(len(history), LIMIT * 1.2)
        history = json.loads(history)
        self.assertEqual(history["changes"][0]["revision"], 200)
        self.assertEqual(history["older_ones_left_out"], {"attempts": 0, "changes": 200 - len(history["changes"])})

    def test_the_room_is_divided(self):
        self.orders(600)
        seed = json.loads(self.seed.read_text())
        seed["Payment"] = {f"p{i:04}": {"order": "o0001"} for i in range(1000)}
        self.seed.write_text(json.dumps(seed))
        status = self.json("status")
        sizes = {name: len(json.dumps(records)) for name, records in status["state"].items()}
        self.assertGreater(min(sizes["Order"], sizes["Payment"]), LIMIT * 0.4)
        self.assertEqual(list(status["left_out"]), ["Payment", "Order", "note"])

    def test_one_large_record_is_still_shown(self):
        self.seed = self.directory / "seed.json"
        seed = json.loads(SPEC.with_name("warehouse.seed.json").read_text())
        seed["Order"] = {"big": ORDER | {"sku": "é" * LIMIT}, "small": ORDER}
        self.seed.write_text(json.dumps(seed))
        status = self.json("status")
        self.assertEqual((list(status["state"]["Order"]), status["left_out"]["Order"]), (["big"], 1))
        self.assertEqual(len(status["state"]["Stock"]), 2)

    def test_it_changes_nothing(self):
        before = self.journal().snapshot()
        for tool, arguments in (
            ("status", {}),
            ("rules", {}),
            ("plan", {"objective": "fulfil_orders"}),
            ("history", {}),
        ):
            self.ask(tool, **arguments)
        self.assertEqual(self.journal().snapshot(), before)
        self.assertEqual(self.journal().events(), [])
        self.assertEqual([path.name for path in self.directory.iterdir()], ["intent.db"])

    def test_a_database_that_is_replaced(self):
        self.journal().take_in("deliver", {"delivery": "T", "stock": "south"}, {"delivery.quantity": 3})
        self.assertEqual(self.json("status")["revision"], 1)
        self.db.unlink()
        self.assertEqual(self.json("status")["revision"], 0)
        self.db.unlink()
        Journal(self.db, self.source + "\n", self.domain, json.loads(self.seed.read_text())).close()
        self.refused("Database belongs to a different specification", "status")

    def test_a_domain_without_objectives(self):
        self.spec = self.directory / "d.intent"
        self.spec.write_text("domain d\nentity S:\n    n: int\n")
        self.seed = self.directory / "seed.json"
        self.seed.write_text('{"S": {}}')
        self.ask("rules")
        self.assertEqual([tool["name"] for tool in self.server.tools()], ["status", "rules", "history"])


class ProtocolTests(AssistantCase):
    """Messages that our own client never sends."""

    def start(self, *args, **options):
        process = subprocess.Popen(
            self.arguments(*(args or ("mcp-server",))),
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **options,
        )
        self.addCleanup(self.finish, process)
        self.process = process

    def finish(self, process):
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                pipe.close()

    def raw(self, data):
        self.process.stdin.write(data + b"\n")
        self.process.stdin.flush()

    def send(self, method, request_id=None, meta=META, **params):
        message = {"jsonrpc": "2.0", "method": method, "params": params | ({"_meta": meta} if meta else {})}
        self.raw(json.dumps(message | ({} if request_id is None else {"id": request_id})).encode())

    def call(self, request_id, tool, **arguments):
        self.send("tools/call", request_id, name=tool, arguments=arguments)

    def answer(self):
        answer = json.loads(self.process.stdout.readline())
        self.assertEqual(answer["jsonrpc"], "2.0")
        return answer

    def test_the_current_version(self):
        self.start()
        self.send("server/discover", "a")
        answer = self.answer()
        result = answer["result"]
        self.assertEqual((answer["id"], result["supportedVersions"]), ("a", [VERSION]))
        self.assertEqual((result["resultType"], result["capabilities"]), ("complete", {"tools": {}}))
        self.assertIn('the domain "warehouse"', result["instructions"])
        self.assertEqual(result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "intent")
        self.send("tools/list", 2)
        result = self.answer()["result"]
        self.assertEqual((result["ttlMs"], result["cacheScope"]), (0, "private"))
        self.call(3, "rules")
        self.assertEqual(self.answer()["result"]["resultType"], "complete")

    def test_older_versions(self):
        for wanted, agreed in (*zip(OLD_VERSIONS, OLD_VERSIONS, strict=True), ("1999-01-01", OLD_VERSIONS[0])):
            with self.subTest(wanted):
                self.start()
                self.send("server/discover", 0, meta=None)  # so a client that knows both can tell
                self.assertEqual(self.answer()["error"]["code"], -32602)
                self.send("initialize", 1, meta=None, protocolVersion=wanted, capabilities={}, clientInfo={})
                result = self.answer()["result"]
                self.assertEqual((result["protocolVersion"], result["serverInfo"]["name"]), (agreed, "intent"))
                self.assertIn("warehouse", result["instructions"])
                self.send("notifications/initialized", meta=None)
                self.send("ping", 2, meta=None)
                self.assertEqual(self.answer(), {"jsonrpc": "2.0", "id": 2, "result": {}})
                self.send("tools/list", 3, meta=None)
                self.assertEqual(list(self.answer()["result"]), ["tools"])
                self.send("tools/call", 4, meta={"progressToken": 1}, name="rules")
                result = self.answer()["result"]
                self.assertEqual(result, {"content": [{"type": "text", "text": self.source}]})

    def test_bad_messages(self):
        self.start()
        plain = {"jsonrpc": "2.0", "id": 9}
        for data, code, request_id in (
            (b"{", -32700, None),
            (b"\xff\xfe", -32700, None),
            (b"[" * 100_000, -32700, None),
            (b"3", -32600, None),
            (b'{"id": 1}', -32600, None),
            (b'{"id": null, "method": "ping"}', -32600, None),
            (b'{"id": true, "method": "ping"}', -32600, None),
            (b'{"id": [1], "method": "ping"}', -32600, None),
            (plain | {"method": "tools/list"}, -32602, 9),
            (plain | {"method": "tools/list", "params": [1]}, -32602, 9),
            (plain | {"method": "tools/list", "params": {"_meta": 3}}, -32602, 9),
            (plain | {"method": "tools/list", "params": {"_meta": dict(list(META.items())[:1])}}, -32602, 9),
            (plain | {"method": "prompts/list", "params": {"_meta": META}}, -32601, 9),
            (plain | {"method": "tools/call", "params": {"_meta": META}}, -32602, 9),
            (plain | {"method": "tools/call", "params": {"_meta": META, "name": ["rules"]}}, -32602, 9),
            (plain | {"method": "tools/call", "params": {"_meta": META, "name": "rules", "arguments": 3}}, -32602, 9),
        ):
            with self.subTest(str(data)[:80]):
                self.raw(data if isinstance(data, bytes) else json.dumps(data).encode())
                answer = self.answer()
                self.assertEqual((answer["error"]["code"], answer["id"]), (code, request_id))
        self.send("tools/list", 1, meta=META | {"io.modelcontextprotocol/protocolVersion": "2099-01-01"})
        error = self.answer()["error"]
        self.assertEqual((error["code"], error["data"]), (-32022, {"supported": [VERSION], "requested": "2099-01-01"}))

    def test_what_gets_no_answer(self):
        self.start()
        self.raw(b"")
        self.raw(b'{"id": 1, "result": {}}')  # we asked nothing
        self.raw(b'{"method": "notifications/cancelled"}')
        self.raw(b'{"method": "notifications/cancelled", "params": {"requestId": [1]}}')
        self.raw(b'{"method": "notifications/cancelled", "params": {"requestId": 77}}')
        self.raw(b'[{"id": 5, "method": "ping"}, {"method": "x"}, {"id": 6, "method": "ping"}]')  # several at once
        self.assertEqual([self.answer()["id"], self.answer()["id"]], [5, 6])

    def test_a_message_that_arrives_in_pieces(self):
        self.start()
        for piece in (b'{"id": 1, "me', b'thod": "pi', b'ng"}\n{"id": 2,', b' "method": "ping"}\n'):
            self.process.stdin.write(piece)
            self.process.stdin.flush()
            time.sleep(0.05)
        self.assertEqual([self.answer()["id"], self.answer()["id"]], [1, 2])

    def test_only_what_was_cancelled_is_stopped_and_only_once(self):
        serving = Serving([], "")
        serving._signalled()  # nothing is going on
        serving.current = request = Request({"id": 1, "method": "ping"})
        serving._signalled()  # this was meant for an earlier call
        self.assertIs(serving.current, request)
        request.cancelled = True
        with self.assertRaises(Stopped):
            serving._signalled()
        serving._signalled()  # the client goes away too, while the call is cleaning up

    def test_a_call_that_is_cancelled(self):
        self.orders(9)  # planning these takes much longer than this test
        self.start()
        self.call(1, "plan", objective="fulfil_orders")
        self.call(2, "plan", objective="fulfil_orders")
        self.call("3", "rules")
        time.sleep(1)
        began = time.monotonic()
        for request_id in (2, 1):  # also one that has not started yet
            self.send("notifications/cancelled", requestId=request_id)
        self.assertEqual(self.answer()["id"], "3")
        self.assertLess(time.monotonic() - began, 10)

    def test_cancelling_at_any_moment(self):
        self.start()
        rng = random.Random(0)
        answered = 0
        for i in range(150):
            self.call(f"call{i}", "plan", objective="fulfil_orders")
            time.sleep(rng.random() * 0.02)
            self.send("notifications/cancelled", requestId=f"call{i}")
            self.raw(b'{"id": "ping%d", "method": "ping"}' % i)
            answer = self.answer()
            if answer["id"] == f"call{i}":
                answered += 1
                self.assertEqual(len(json.loads(answer["result"]["content"][0]["text"])["steps"]), 6)
                answer = self.answer()
            self.assertEqual(answer, {"jsonrpc": "2.0", "id": f"ping{i}", "result": {}})
        self.assertTrue(10 < answered < 140, answered)

    def test_when_the_client_goes_away(self):
        for busy in (False, True):
            with self.subTest(busy=busy):
                if busy:
                    self.orders(9)
                    self.db = self.directory / "busy.db"
                self.start()
                self.call(1, "rules")
                self.answer()
                if busy:
                    self.call(2, "plan", objective="fulfil_orders")
                    time.sleep(1)
                self.process.stdin.close()
                self.assertEqual(self.process.wait(10), 0)
                self.assertEqual((self.process.stdout.read(), self.process.stderr.read()), (b"", b""))

    def test_when_nobody_reads_the_answers(self):
        self.start()
        self.call(1, "rules")
        self.answer()
        self.process.stdout.close()
        self.call(2, "rules")
        self.assertEqual((self.process.wait(10), self.process.stderr.read()), (0, b""))

    def test_ctrl_c(self):
        self.orders(9)
        for busy in (False, True):
            with self.subTest(busy=busy):
                self.start()
                self.call(1, "rules")
                self.answer()
                if busy:
                    self.call(2, "plan", objective="fulfil_orders")
                    time.sleep(1)
                self.process.send_signal(signal.SIGINT)
                self.assertEqual((self.process.wait(10), self.process.stderr.read()), (130, b"Interrupted\n"))

    def test_files_with_mistakes(self):
        for file, content, message in (
            ("spec", "domain d\nentity S:\n    n: what\n", b"Error: Line 3: "),
            ("seed", "{}", b"Error: "),
            ("seed", "{", b"Error: "),
        ):
            with self.subTest(content):
                path = self.directory / file
                path.write_text(content)
                before = getattr(self, file)
                setattr(self, file, path)
                self.start()
                self.assertEqual((self.process.wait(10), self.process.stdout.read()), (1, b""))
                self.assertIn(message, self.process.stderr.read())
                setattr(self, file, before)


if __name__ == "__main__":
    unittest.main()
