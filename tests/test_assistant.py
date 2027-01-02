import contextlib
import json
import random
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

from intent_runtime.assistant import LIMIT, Assistant
from intent_runtime.effects import Handler, NotDone, Unsettled, real_steps, run_with_handlers
from intent_runtime.language import parse
from intent_runtime.mcp import OLD_VERSIONS, VERSION, Server, ToolError, text
from intent_runtime.runtime import Journal, Outcome, actions
from intent_runtime.serving import Progress, Refused, Request, Serving, Stopped, Tool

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
        self.server, self.options = None, ()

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

    def ask(self, tool, **arguments):
        if self.server is None:
            self.server = self.enterContext(Server(self.arguments("mcp-server", *self.options), ROOT))
        return text(self.server.call(tool, arguments))

    def json(self, tool, **arguments):
        return json.loads(self.ask(tool, **arguments))

    def refused(self, message, tool, **arguments):
        with self.assertRaisesRegex(ToolError, message):
            self.ask(tool, **arguments)


class ToolTests(AssistantCase):
    """What the tools that only look say, through our own client."""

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


class RawCase(AssistantCase):
    """For messages that our own client never sends."""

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


class ProtocolTests(RawCase):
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
        self.call("first", "plan", objective="fulfil_orders")  # this one also waits for the server to start
        self.answer()
        began = time.monotonic()
        for i in range(5):
            self.call(i, "plan", objective="fulfil_orders")
            self.answer()
        usual = (time.monotonic() - began) / 5
        for i in range(150):
            self.call(f"call{i}", "plan", objective="fulfil_orders")
            time.sleep(rng.random() * 2 * usual)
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


WORK = """
import json, os, signal, sys, time
from pathlib import Path

step, ledger = json.load(sys.stdin), Path("ledger")
name = step["capability"] + "(" + ", ".join(f"{k}={v}" for k, v in step["bindings"].items()) + ")"
done = [line.split(" ", 1) for line in ledger.read_text().splitlines()] if ledger.exists() else []
if sys.argv[1:] == ["check"]:
    if step["key"] not in [key for key, _ in done]:
        sys.exit(print("not-done"))
    print("done", end=" ")
else:
    trouble = json.loads(Path("trouble").read_text()).get(name)
    Path("busy").write_text(name)
    if trouble == "refused":
        sys.exit("the door is closed")
    if trouble == "slow":
        time.sleep(2)
    while trouble == "waits" and not Path("go").exists():
        time.sleep(0.01)
    with ledger.open("a") as file:
        file.write(f"{step['key']} {name}\\n")
    if trouble == "lost":
        print("the line went dead", file=sys.stderr, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
if step["returns"]:
    print(json.dumps({"order.tracking": "T-" + step["key"]}))
"""


class RealCase(AssistantCase):
    """With commands that note what they did in a ledger."""

    def setUp(self):
        super().setUp()
        (self.directory / "work.py").write_text(WORK)
        self.trouble()
        self.handlers()

    def handlers(self, check=True, **settings):
        work = [sys.executable, "-S", "work.py"]
        settings = {"command": work, "failure": "not-done"} | ({"check": [*work, "check"]} if check else {}) | settings
        lines = "".join(f"{name} = {json.dumps(value)}\n" for name, value in settings.items())
        file = self.directory / "handlers.toml"
        file.write_text("".join(f"[{name}]\n{lines}" for name in self.domain.capabilities))
        self.options = "--handlers", str(file)

    def trouble(self, **steps):
        """Such as refused="ship(order=D)"."""
        new = self.directory / "trouble.new"
        new.write_text(json.dumps({step: kind for kind, step in steps.items()}))
        new.replace(self.directory / "trouble")

    def ledger(self):
        file = self.directory / "ledger"
        return [line.split(" ", 1)[1] for line in file.read_text().splitlines()] if file.exists() else []

    def go(self):
        """Let a step that waits finish."""
        (self.directory / "go").touch()

    def wait_for(self, step):
        busy, deadline = self.directory / "busy", time.monotonic() + 20
        while not busy.exists() or busy.read_text() != step:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def plan(self, objective="fulfil_orders", **arguments):
        return self.json("plan", objective=objective, **arguments)


NORTH, SOUTH = "reserve(order=A-small, stock=north)", "reserve(order=A-small, stock=south)"
SHIP_A = {"objective": "ship_order", "records": {"order": "A-small"}}


class RunTests(RealCase):
    def test_what_is_offered(self):
        found = {}
        for options in ((), self.options, ("--input", "pay"), (*self.options, "--input", "pay", "--input", "receive")):
            with Server(self.arguments("mcp-server", *options), ROOT) as server:
                found[options] = {tool["name"]: tool for tool in server.tools()}
        names = [list(tools)[4:] for tools in found.values()]
        self.assertEqual(names, [[], ["run"], ["input_pay"], ["run", "input_pay", "input_receive"]])
        tools = list(found.values())[-1]
        hints = {name: tool["annotations"].get("readOnlyHint") for name, tool in tools.items()}
        self.assertEqual([name for name, hint in hints.items() if hint is False], names[-1])
        self.assertTrue(tools["run"]["annotations"]["destructiveHint"])
        self.assertIn("wait for their yes", tools["run"]["description"])  # without this, many don't
        # What a plan says is what a run needs.
        self.json("status")
        proposed = self.plan(**SHIP_A, without=[NORTH])
        self.assertEqual(set(proposed), set(tools["run"]["inputSchema"]["properties"]))

    def test_mistakes_are_reported_at_the_start(self):
        file = self.directory / "wrong.toml"
        for content, options, message in (
            ("", ("--handlers", file), b"Error: No handler for: cancel"),
            ("[", ("--handlers", file), b"wrong.toml: "),
            ("", ("--handlers", self.directory / "none.toml"), b"No such file"),
            ("", ("--input", "recieve"), b"Error: Unknown input: recieve. The spec has: receive, pay, deliver"),
        ):
            with self.subTest(message):
                file.write_text(content)
                done = subprocess.run(
                    self.arguments("mcp-server", *map(str, options)),
                    cwd=ROOT,
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                )
                self.assertEqual((done.returncode, done.stdout), (1, b""))
                self.assertIn(message, done.stderr)

    def test_a_plan_is_carried_out(self):
        proposed = self.plan()
        self.assertEqual(self.ledger(), [])
        found = self.json("run", **proposed)
        self.assertEqual(found, {"done": proposed["steps"], "revision": 6, "achieved": True})
        self.assertEqual(self.ledger(), proposed["steps"])
        order = self.json("status", record="A-small")["state"]["Order"]["A-small"]
        self.assertRegex(order["tracking"], "^T-")
        found = self.json("run", **proposed)  # again
        self.assertEqual(found, {"done": [], "revision": 6, "achieved": True})
        self.assertEqual(len(self.ledger()), 6)

    def test_only_the_plan_as_it_is_now(self):
        proposed = self.plan()
        steps = proposed["steps"]
        for different in (
            {"revision": 1},
            {"steps": steps[:-1]},
            {"steps": [*steps, "cancel(order=A-small)"]},
            {"steps": [steps[1], steps[0], *steps[2:]]},
            {"steps": []},
            {"without": [steps[0]]},
            SHIP_A,
        ):
            with self.subTest(different):
                found = self.json("run", **proposed | different)
                self.assertEqual((found["done"], found["achieved"]), ([], False))
                self.assertIn("Nothing was done", found["why_stopped"])
                arguments = {name: value for name, value in different.items() if name not in ("revision", "steps")}
                self.assertEqual(found["new_plan"], self.plan(**arguments))
        journal = self.journal()
        journal.take_in("deliver", {"delivery": "T", "stock": "south"}, {"delivery.quantity": 3})
        self.assertEqual(self.json("run", **proposed)["new_plan"]["revision"], 1)
        self.assertEqual((self.ledger(), journal.attempts()), ([], []))

    def test_wrong_arguments(self):
        proposed = self.plan()
        for different, message in (
            ({"revision": "0"}, "revision must be of type integer, not"),
            ({"steps": "x"}, "steps must be of type array"),
            ({"steps": ["x", 1]}, "steps.1 must be of type string, not 1"),
            ({"without": ["reserve(order=Z, stock=north)"]}, "There is no step reserve"),
            ({"unsettled": {}}, "Unknown argument: unsettled"),
            ({"records": {"order": "A-small"}}, "fulfil_orders has no parameter order"),
        ):
            with self.subTest(message):
                self.refused(message, "run", **proposed | different)
        del proposed["steps"]
        self.refused("Missing argument: steps", "run", **proposed)
        self.assertEqual(self.ledger(), [])

    def test_a_failed_step_needs_a_new_plan(self):
        self.trouble(refused=NORTH)
        found = self.json("run", **self.plan(**SHIP_A))
        self.assertEqual((found["done"], found["revision"]), ([], 0))
        self.assertEqual(found["why_stopped"], f"{NORTH} was not done: exit code 1: the door is closed")
        proposed = found["new_plan"]
        self.assertIn("wait for a yes", found["what_now"])
        self.assertEqual(proposed["without"], [NORTH])
        self.assertEqual(proposed["steps"][0], SOUTH)
        self.assertEqual(proposed, self.plan(**SHIP_A, without=[NORTH]))
        self.assertEqual(self.ledger(), [])  # it did not go that way by itself

        self.trouble(refused="ship(order=A-small)")
        found = self.json("run", **proposed)
        self.assertEqual(found["done"], [SOUTH, "pack(order=A-small)"])
        self.assertRegex(found["no_new_plan"], "^No legal plan")
        self.trouble()
        proposed = self.plan(**SHIP_A)  # without anything left out, it can be tried again
        self.assertEqual(self.json("run", **proposed)["done"], ["ship(order=A-small)"])
        self.assertEqual(len(self.ledger()), 3)

    def test_retries_are_part_of_a_step(self):
        self.handlers(retries=1)
        self.trouble(refused=NORTH)
        proposed = self.plan(**SHIP_A)
        self.start_call("run", **proposed)
        self.wait_for(NORTH)
        self.trouble()
        self.assertEqual(self.finished()["done"], proposed["steps"])

    def start_call(self, tool, **arguments):
        self.process = subprocess.Popen(
            [sys.executable, "-c", CALL, json.dumps([tool, arguments, self.arguments("mcp-server", *self.options)])],
            cwd=ROOT,
            stdout=subprocess.PIPE,
        )
        self.addCleanup(self.process.stdout.close)
        self.addCleanup(self.process.wait)
        self.addCleanup(self.go)

    def finished(self):
        return json.loads(self.process.communicate(timeout=30)[0])

    def comes_in(self, *args):
        """Report something while a step is going on, and let that finish once the report is waiting for it."""
        command = self.arguments("input", *args)
        with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            self.assertEqual(process.stderr.readline(), b"Waiting for a real step\n")
            self.go()
        self.assertEqual(process.returncode, 0)

    def test_something_comes_in_during_a_run(self):
        pay = "pay", "payment=P", "order=C-unpaid"
        deliver = "deliver", "delivery=T", "stock=south", "delivery.quantity=3"
        first, last = "ship(order=A-small)", "ship(order=B-large)"
        for slow, what, why in (
            (first, deliver, None),  # the remaining steps are still the same
            (first, pay, "Something came in from outside, and the remaining steps are not the same any more"),
            (last, pay, "All steps were done, but something else came in, so there is more to do"),
        ):
            with self.subTest(slow=slow, what=what[0]):
                self.db = self.directory / f"{slow}{what[0]}.db"
                for name in ("ledger", "go"):
                    (self.directory / name).unlink(missing_ok=True)
                self.trouble(waits=slow)
                with Server(self.arguments("mcp-server"), ROOT) as server:
                    proposed = json.loads(text(server.call("plan", {"objective": "fulfil_orders"})))
                self.start_call("run", **proposed)
                self.wait_for(slow)
                self.comes_in(*what)
                found = self.finished()
                self.assertEqual((found["achieved"], found.get("why_stopped")), (why is None, why))
                self.assertEqual(found["done"], self.ledger())
                self.assertEqual(found["done"], proposed["steps"][: len(found["done"])])
                if why:
                    steps = found["new_plan"]["steps"]
                    self.assertEqual(len(found["done"]) + len(steps), 9)
                    self.assertIn("ship(order=C-unpaid)", steps)
                else:
                    self.assertEqual(len(found["done"]), 6)

    def test_what_is_left_out_stays_out_if_something_comes_in(self):
        proposed = self.plan(**SHIP_A, without=[NORTH])
        self.trouble(waits=SOUTH)
        self.start_call("run", **proposed)
        self.wait_for(SOUTH)
        self.comes_in("deliver", "delivery=T", "stock=south", "delivery.quantity=3")
        self.assertEqual(self.finished()["done"], proposed["steps"])

        # Now while a step is tried again, so that it is still to be done.
        (self.directory / "go").unlink()
        self.handlers(retries=1)
        orders = {"objective": "ship_order", "records": {"order": "B-large"}}
        first = "reserve(order=B-large, stock=south)"
        proposed = self.plan(**orders, without=["reserve(order=B-large, stock=north)"])
        self.assertEqual(proposed["steps"][0], first)
        self.trouble(refused=first)
        self.start_call("run", **proposed)
        self.wait_for(first)
        self.trouble()
        subprocess.run(
            self.arguments("input", "deliver", "delivery=U", "stock=north", "delivery.quantity=1"),
            cwd=ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        found = self.finished()
        self.assertEqual((found["done"], found["achieved"]), (proposed["steps"], True))
        self.assertEqual(self.journal().events()[-4]["event"], "GoodsDelivered")

    def test_the_objective_is_met_from_outside(self):
        """Then there is nothing left to do, and that is fine."""
        self.spec = self.directory / "d.intent"
        self.spec.write_text(DONE_OUTSIDE)
        self.seed = self.directory / "seed.json"
        self.seed.write_text('{"Job": {"a": {"done": false}, "b": {"done": false}}, "News": {}}')
        self.domain = parse(DONE_OUTSIDE)
        self.handlers()
        self.trouble(waits="work(job=a)")
        proposed = {"objective": "finish", "revision": 0, "steps": ["work(job=a)", "work(job=b)"]}
        self.start_call("run", **proposed)
        self.wait_for("work(job=a)")
        self.comes_in("tell", "news=n", "job=b")
        self.assertEqual(self.finished(), {"done": ["work(job=a)"], "revision": 2, "achieved": True})

    def test_a_person_is_needed(self):
        self.handlers(check=False)
        self.trouble(lost=NORTH)
        proposed = self.plan(**SHIP_A)
        found = self.json("run", **proposed)
        for again in (False, True):
            with self.subTest(again=again):
                self.assertEqual((found["done"], found["revision"], found["achieved"]), ([], 0, False))
                self.assertIn("only a person can find out", found["why_stopped"])
                about = found["unsettled"]
                self.assertEqual(about["step"], NORTH)
                self.assertEqual(about["known"], "killed by signal 9: the line went dead")
                self.assertIn("A person has to find out", about["what_now"])
                self.assertIn(" resolve 1 done (or not-done)", about["what_now"])
                self.assertNotIn("new_plan", found)
                found = self.json("run", **proposed)
        self.assertIn("`run` with any plan settles it", self.json("status")["unsettled"]["what_now"])
        self.assertEqual(self.ledger(), [NORTH])

    def test_an_earlier_step_is_settled_first(self):
        for happened in (True, False):
            with self.subTest(happened=happened):
                self.db, self.server = self.directory / f"{happened}.db", None
                journal = self.journal()
                journal.allow_real_steps()
                proposed = self.plan(**SHIP_A)
                attempt = journal.start(next(a for a in actions(self.domain, journal.snapshot()[1])), 0)
                (self.directory / "ledger").write_text(f"{attempt.key} {attempt.action}\n" if happened else "")
                found = self.json("run", **proposed)
                self.assertEqual((found["done"], found["revision"]), ([], int(happened)))
                outcome = "done" if happened else "not-done"
                self.assertIn(f"{attempt.action}, was done. It turns out to be {outcome}", found["why_stopped"])
                self.assertEqual(len(found["new_plan"]["steps"]), 2 if happened else 3)
                self.assertEqual(len(self.ledger()), int(happened))
                self.assertTrue(self.json("run", **found["new_plan"])["achieved"])
                self.assertEqual(len(self.ledger()), 3)

    def test_one_run_at_a_time(self):
        self.trouble(waits="pack(order=A-small)")
        proposed = self.plan(**SHIP_A)
        self.start_call("run", **proposed)
        self.wait_for("pack(order=A-small)")
        self.refused("Another run, or a process it started, is still working", "run", **proposed)
        self.go()
        self.assertEqual(self.finished()["done"], proposed["steps"])

    def test_what_was_done_is_said_even_if_the_database_breaks(self):
        proposed = self.plan(**SHIP_A)
        self.trouble(waits="pack(order=A-small)")
        self.start_call("run", **proposed)
        self.wait_for("pack(order=A-small)")
        connection = sqlite3.connect(self.db)
        self.addCleanup(connection.close)
        connection.execute("DROP TABLE events")
        self.go()
        found = self.process.communicate(timeout=30)[0].decode()
        self.assertEqual(found, f"ERROR no such table: events. Done before that: {NORTH}")


CALL = """
import json, sys
from intent_runtime.mcp import Server, ToolError, text
tool, arguments, server = json.loads(sys.argv[1])
with Server(server) as server:
    try:
        print(text(server.call(tool, arguments)), end="")
    except ToolError as exc:
        print("ERROR", exc, end="")
"""
DONE_OUTSIDE = """
domain d
entity Job:
    done: bool
entity News:
    job: ref(Job)
input tell(new news: News, job: Job):
    set news.job = job.id
    set job.done = true
    emits Told
capability work(job: Job):
    requires not job.done
    set job.done = true
    emits Worked
objective finish:
    ensure forall job in Job:
        job.done
"""
KINDS = """
domain d
entity Thing:
    size: int
    good: bool
    color: enum(red, blue)?
    like: ref(Thing)?
    note: str?
input add(new thing: Thing, journal: Thing):
    set thing.note = null
    emits Added
"""


class InputTests(AssistantCase):
    def setUp(self):
        super().setUp()
        self.options = "--input", "receive", "--input", "pay"

    def test_an_order_comes_in(self):
        given = {"order": "D-new", "order.sku": "WIDGET", "order.quantity": 2}
        found = self.json("input_receive", **given)
        self.assertEqual((found["event"], found["revision"]), ("OrderReceived", 1))
        self.assertFalse(found["reported_before"])
        self.assertTrue(self.json("input_receive", **given)["reported_before"])
        self.refused("order.quantity was 2 and is now 3", "input_receive", **given | {"order.quantity": 3})
        self.refused("No legal plan", "plan", objective="ship_order", records={"order": "D-new"})
        self.json("input_pay", payment="P-9", order="D-new")
        steps = self.json("plan", objective="ship_order", records={"order": "D-new"})["steps"]
        self.assertEqual(len(steps), 3)

    def test_what_is_refused(self):
        given = {"order": "D-new", "order.sku": "WIDGET", "order.quantity": 2}
        for different, message in (
            ({"order.quantity": "2"}, 'order.quantity must be of type integer, not "2"'),
            ({"order.quantity": 2.0}, "order.quantity must be of type integer, not 2.0"),
            ({"order.quantity": 0}, "positive_order_quantity"),
            ({"order.paid": True}, "Unknown argument: order.paid"),
            ({"order.sku": "GADGET"}, "precondition 1 failed"),
            ({"order": "A-small"}, "Order A-small already exists"),
            ({"order": ""}, "receive needs: order"),
        ):
            with self.subTest(different):
                self.refused(message, "input_receive", **given | different)
        self.refused("Missing argument: order.quantity", "input_receive", order="D", **{"order.sku": "WIDGET"})
        self.refused("Unknown Order ID: Z", "input_pay", payment="P", order="Z")
        self.refused("Unknown tool: input_deliver", "input_deliver", delivery="T")
        self.assertEqual(self.json("status")["revision"], 0)

    def test_it_does_not_wait_forever(self):
        assistant = Assistant(self.source, self.domain, json.loads(self.seed.read_text()), {"--db": self.db}, 9, {
            name: Handler(lambda step: None) for name in self.domain.capabilities
        }, ["pay"])  # fmt: skip
        pay = assistant.tools()[-1]
        with (
            real_steps(self.journal(), assistant.handlers),
            mock.patch("intent_runtime.assistant.WAIT", 0.1),
            self.assertRaisesRegex(Refused, "still going on. Nothing is recorded; report this again later"),
        ):
            pay.call(payment="P", order="C-unpaid")
        self.assertIn("PaymentReceived", pay.call(payment="P", order="C-unpaid"))

    def test_every_kind_of_field(self):
        self.spec, self.seed = self.directory / "d.intent", self.directory / "seed.json"
        self.spec.write_text(KINDS)
        first = {"size": 1, "good": True, "color": None, "like": None, "note": None}
        self.seed.write_text(json.dumps({"Thing": {"a": first}}))
        self.options = "--input", "add"
        self.ask("rules")
        schema = self.server.tools()[-1]["inputSchema"]
        kinds = {
            name: {k: v for k, v in kind.items() if k != "description"} for name, kind in schema["properties"].items()
        }
        self.assertEqual(
            kinds,
            {
                "thing": {"type": "string"},
                "journal": {"type": "string"},
                "thing.size": {"type": "integer"},
                "thing.good": {"type": "boolean"},
                "thing.color": {"type": ["string", "null"], "enum": ["red", "blue", None]},
                "thing.like": {"type": ["string", "null"]},
            },
        )
        self.assertEqual(schema["required"], ["thing", "journal", "thing.size", "thing.good"])
        given = {"journal": "a", "thing.size": 3, "thing.good": False}
        self.refused("must be one of: red, blue, null", "input_add", thing="b", **given, **{"thing.color": "green"})
        self.refused("must be of type string or null, not 3", "input_add", thing="b", **given, **{"thing.like": 3})
        self.json("input_add", thing="b", **given)
        self.json("input_add", thing="c", **given, **{"thing.color": "blue", "thing.like": "b"})
        things = self.json("status")["state"]["Thing"]
        self.assertEqual(things["b"], first | {"size": 3, "good": False})
        self.assertEqual(things["c"], things["b"] | {"color": "blue", "like": "b"})


class StoppingTests(RealCase, RawCase):
    """The table in section 6 of the design, and worse."""

    def run_plan(self, request_id, **more):
        self.call(0, "plan", objective="fulfil_orders")
        proposed = self.result()
        proposed.pop("unsettled", None)
        self.send("tools/call", request_id, name="run", arguments=proposed, **more)
        return proposed["steps"]

    def result(self):
        result = self.answer()["result"]
        self.assertNotIn("isError", result)
        return json.loads(result["content"][0]["text"])

    def carry_on(self):
        """Run until the objective is met, and count how often we had to wait for what still went on."""
        refused, deadline = 0, time.monotonic() + 30
        while True:
            self.assertLess(time.monotonic(), deadline)
            self.run_plan(1)
            result = self.answer()["result"]
            found = result["content"][0]["text"]
            if "isError" not in result:
                if json.loads(found)["achieved"]:
                    return refused
                continue
            self.assertIn("is still working on this database", found)
            refused += 1
            time.sleep(0.05)

    def test_each_way_of_stopping(self):
        slow = "ship(order=A-small)"
        for way in ("cancelled", "input closed", "as Claude Code does", "killed"):
            with self.subTest(way):
                self.db = self.directory / f"{way}.db"
                for name in ("ledger", "busy"):
                    (self.directory / name).unlink(missing_ok=True)
                self.trouble(slow=slow)
                self.start("mcp-server", *self.options)
                steps = self.run_plan(1)
                self.wait_for(slow)
                time.sleep(0.5)
                if way == "cancelled":
                    self.send("notifications/cancelled", requestId=1)
                elif way == "input closed":
                    self.process.stdin.close()
                    self.assertEqual(self.process.wait(1), 0)
                elif way == "killed":
                    self.process.kill()
                    self.process.wait()
                else:
                    for number, wait in ((signal.SIGINT, 0.1), (signal.SIGTERM, 0.4), (signal.SIGKILL, 10)):
                        self.process.send_signal(number)
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            self.process.wait(wait)
                self.trouble()  # but what still goes on stays slow
                if way != "cancelled":
                    self.start("mcp-server", *self.options)
                refused = self.carry_on()
                self.assertEqual(sorted(self.ledger()), sorted(steps))
                # If there was no time to stop the step, it finishes by itself and we wait for that.
                if way != "as Claude Code does":
                    self.assertEqual(refused > 0, way == "killed")

    def test_stopping_at_any_moment(self):
        """In a real server, at random moments. Each step is done once, whatever happens."""
        rng = random.Random(1)
        for i in range(8):
            self.db = self.directory / f"{i}.db"
            (self.directory / "ledger").unlink(missing_ok=True)
            steps = None
            for how in rng.choices(("cancel", "close", "kill"), k=3):
                self.start("mcp-server", *self.options)
                steps = steps or self.run_plan(1)
                time.sleep(rng.random() * 0.4)
                if how == "cancel":
                    self.send("notifications/cancelled", requestId=1)
                    self.send("tools/list", "end")
                    while self.answer()["id"] != "end":
                        pass
                elif how == "close":
                    self.process.stdin.close()
                else:
                    self.process.kill()
                self.finish(self.process)
            self.start("mcp-server", *self.options)
            self.carry_on()
            self.assertEqual(sorted(self.ledger()), sorted(steps), i)
            self.finish(self.process)

    def test_progress(self):
        self.start("mcp-server", *self.options)
        meta = META | {"progressToken": "abc"}
        steps = self.run_plan(1, meta=meta)
        told = []
        while (message := self.answer()).get("method") == "notifications/progress":
            told.append(message["params"])
            self.assertNotIn("id", message)
        self.assertEqual(message["id"], 1)
        self.assertEqual([one["message"] for one in told], steps)
        self.assertEqual([(one["progress"], one["total"]) for one in told], [(i, 6) for i in range(6)])
        self.assertEqual({one["progressToken"] for one in told}, {"abc"})


class StopAnywhereTests(AssistantCase):
    """Stop a run before every line of our own code that does real steps, in a server that goes on after that."""

    EVERY = 7  # only some of the lines, as all of them take a minute
    HERE = ("effects.py", "serving.py", "assistant.py", "contextlib.py")

    def setUp(self):
        super().setUp()
        self.ledger, self.refused = [], False
        perform, check = self.perform, self.check
        handlers = {name: Handler(perform, check, retries=1) for name in self.domain.capabilities}
        self.enterContext(mock.patch("intent_runtime.effects.RETRY_DELAY", 0))
        options = {"--db": self.db}
        self.assistant = Assistant(
            self.source, self.domain, json.loads(self.seed.read_text()), options, 10000, handlers
        )
        self.serving = self.assistant.server = Serving(self.assistant.tools(), "")

    def perform(self, step):
        """Everything happens: the first try is refused, the first answer is lost, and the last one returns a value."""
        if not self.refused:
            self.refused = True
            raise NotDone("not now")
        self.ledger.append((step.key, step.action))
        if len(self.ledger) == 1:
            raise TimeoutError
        return {"order.tracking": step.key} if step.returns else None

    def check(self, step):
        if step.key not in dict(self.ledger):
            return Outcome.NOT_DONE
        return {"order.tracking": step.key} if step.returns else Outcome.DONE

    def request(self, tool, **arguments):
        request = Request({"id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})
        self.serving.handshake = True
        return request

    def call(self, request):
        answer = self.serving._work(request)
        if answer is None:
            return None
        result = answer["result"]
        self.assertNotIn("isError", result, result)
        return json.loads(result["content"][0]["text"])

    def stop_at(self, number):
        """Run, and stop before the line with this number. False if it got to the end first."""
        request = self.request("run", **self.call(self.request("plan", **SHIP_A)))
        seen = 0

        def trace(frame, event, _):
            nonlocal seen
            if Path(frame.f_code.co_filename).name not in self.HERE:
                return None
            if event == "line" and self.serving.current is request:
                seen += 1
                if seen == number:
                    request.cancelled = True
                    self.serving._signalled()
            return trace

        sys.settrace(trace)
        try:
            self.call(request)
        finally:
            sys.settrace(None)
        return request.cancelled

    def test_a_run_can_be_stopped_before_any_line(self):
        warnings.simplefilter("ignore", ResourceWarning)  # some files are only closed by gc.collect(), and that's fine
        number = 1
        while True:
            self.db.unlink(missing_ok=True)
            self.ledger.clear()
            self.refused = False
            stopped = self.stop_at(number)
            with self.subTest(number=number):
                found = {"new_plan": self.call(self.request("plan", **SHIP_A))}
                while not found.get("achieved"):
                    plan = {name: value for name, value in found["new_plan"].items() if name != "unsettled"}
                    found = self.call(self.request("run", **plan))
                self.assertEqual(len(self.ledger), 3)
            if not stopped:
                break
            number += self.EVERY
        self.assertGreater(number, 400)


class ProgressTests(unittest.TestCase):
    def wait_until(self, condition):
        deadline = time.monotonic() + 20
        while not condition():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_a_long_step_shows_signs_of_life(self):
        sent = []
        with (
            mock.patch("intent_runtime.serving.write", lambda message: sent.append(message["params"])),
            mock.patch("intent_runtime.serving.STILL_BUSY", 0.02),
        ):
            progress = Progress(7)
            self.wait_until(lambda: len(sent) >= 2)
            progress.say(0, 2, "first")
            progress.say(1, 2, "second")
            self.wait_until(lambda: [one["message"] for one in sent].count("second") >= 4)
            progress.stop()
            number = len(sent)
            time.sleep(0.1)
        self.assertEqual(len(sent), number)
        values = [one["progress"] for one in sent]
        self.assertEqual(values, sorted(set(values)))
        self.assertLess(values[-1], 2)
        messages = [one["message"] for one in sent]
        self.assertEqual(list(dict.fromkeys(messages)), ["Working on it", "first", "second"])
        self.assertEqual((sent[0].get("total"), sent[-1]["total"]), (None, 2))

    def test_nobody_asked(self):
        sent = []
        with mock.patch("intent_runtime.serving.write", sent.append):
            for token in (None, True, [1]):
                progress = Progress(token)
                progress.say(0, 1, "x")
                progress.stop()
        self.assertEqual(sent, [])

    def test_nothing_follows_the_answer(self):
        def slowly(message):
            time.sleep(0.05)
            sent.append(message)

        def call():
            serving.progress(0, 2, "first")
            serving.progress(1, 2, "second")
            return "done"

        sent = []
        serving = Serving([Tool("work", "", {}, call)], "")
        serving.handshake = True
        params = {"name": "work", "_meta": {"progressToken": 1}}
        with mock.patch("intent_runtime.serving.write", slowly):
            serving._work(Request({"id": 1, "method": "tools/call", "params": params}))
            self.assertEqual(len(sent), 2)

    def test_a_signal_that_got_lost(self):
        """The next step does not start."""

        def call():
            request.cancelled = True
            serving.progress(0, 1, "first")
            self.fail()

        serving = Serving([Tool("work", "", {}, call)], "")
        serving.handshake = True
        request = Request({"id": 1, "method": "tools/call", "params": {"name": "work"}})
        self.assertIsNone(serving._work(request))


if __name__ == "__main__":
    unittest.main()
