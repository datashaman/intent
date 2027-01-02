"""Cleanups: what may be removed once it is finished (SPEC 3.9 and 9.2.2)."""

import json
import os
import signal
import subprocess
import sys
import unittest
from unittest import mock

from intent_runtime.assistant import Assistant
from intent_runtime.effects import Handler, between_steps, resolve, run_with_handlers
from intent_runtime.language import DomainError, Rejected, parse
from intent_runtime.runtime import Journal, Outcome, StepOpen, plan
from tests.test_inputs import PAY, RECEIVE, ROOT, SPEC, InputCase
from tests.test_runtime import action

CLEANUPS = """
entity Invoice:
    order: ref(Order)
    settled: bool

input bill(new invoice: Invoice, order: Order):
    requires invoice.order == order.id
    emits Billed

cleanup file_invoice(old invoice: Invoice, order: Order):
    requires invoice.order == order.id
    requires invoice.settled
    emits InvoiceFiled

cleanup close(old order: Order, stock: Stock):
    requires order.status == shipped
    requires order.stock == stock.id
    set stock.capacity -= order.quantity
    emits OrderClosed
"""
# Shipping has no tracking number here, so that it can be recorded without handlers.
CLEANABLE = (
    SPEC.replace("    returns order.tracking\n", "    set order.tracking = null\n").replace(
        "invariant shipped_orders_can_be_tracked:\n    forall order in Order:\n"
        "        order.status == shipped implies order.tracking != null\n",
        "",
    )
    + CLEANUPS
)


class LanguageTests(unittest.TestCase):
    def test_a_cleanup_is_neither_a_capability_nor_an_input(self):
        domain = parse(CLEANABLE)
        self.assertEqual(list(domain.cleanups), ["file_invoice", "close"])
        self.assertEqual(domain.cleanups["close"].ties, {"stock": "stock"})
        turned = parse(CLEANABLE.replace("order.stock == stock.id\n    set", "stock.id == order.stock\n    set"))
        self.assertEqual(turned.cleanups["close"].ties, {"stock": "stock"})
        self.assertFalse({"file_invoice", "close"} & {*domain.capabilities, *domain.inputs})

    def test_mistakes_are_reported(self):
        for before, after, message in (
            ("close(old order: Order", "close(order: Order", "Cleanup close must remove exactly one old record"),
            ("close(old order: Order, stock", "close(old order: Order, old stock", "must remove exactly one old"),
            ("close(old order: Order", "close(new order: Order", "Cleanup close cannot add a record; only an input"),
            ("pack(order: Order)", "pack(old order: Order)", "Capability pack cannot remove a record; only a cleanup"),
            ("new invoice: Invoice, order", "new invoice: Invoice, old order", "Input bill cannot remove a record"),
            ("cleanup close", "cleanup pack", "Duplicate cleanup pack"),
            ("cleanup close", "cleanup bill", "Duplicate cleanup bill"),
            ("cleanup close", "cleanup file_invoice", "Duplicate cleanup file_invoice"),
            ("    requires order.stock == stock.id\n", "", "close must say which stock belongs to the old order"),
            ("order.stock == stock.id\n    set", "order.stock != stock.id\n    set", "must say which stock"),
            (
                "stock: Stock):\n    requires order.status == shipped",
                "stock: Stock, other: Order):\n    requires order.id == other.id",
                "must say which other belongs to the old order",
            ),
            (
                "set stock.capacity -= order.quantity\n    emits OrderC",
                "set order.paid = false\n    emits OrderC",
                "rem",
            ),
            ("    emits OrderClosed\n", "", "Cleanup close needs an emits clause"),
            ("emits OrderClosed", "returns order.tracking\n    emits OrderClosed", "Invalid cleanup clause"),
        ):
            with self.subTest(after):
                self.assertEqual(CLEANABLE.count(before), 1)
                with self.assertRaisesRegex(DomainError, message):
                    parse(CLEANABLE.replace(before, after))

    def test_old_is_not_a_reserved_word(self):
        source = "domain d\nentity S:\n    done: bool\ncleanup drop(old old: S):\n    requires old.done\n    emits E\n"
        self.assertEqual(parse(source).cleanups["drop"].old, "old")


class CleanUpCase(InputCase):
    """Order D is shipped from north, E is new, and invoice I is about D."""

    def setUp(self):
        super().setUp()
        self.domain = parse(CLEANABLE)
        self.seed = {
            "Order": {},
            "Stock": {"north": {"sku": "WIDGET", "capacity": 9, "available": 9}},
            "Payment": {},
            "Delivery": {},
            "Invoice": {},
        }

    def open(self, name="intent.db", source=CLEANABLE):
        journal = Journal(self.directory / name, source, parse(source), self.seed)
        self.addCleanup(journal.close)
        return journal

    def finished(self, *name, settled=True, **options):
        journal = self.open(*name, **options)
        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        for step in (action("reserve", order="D", stock="north"), action("pack", order="D"), action("ship", order="D")):
            journal.commit(step, journal.snapshot()[0])
        journal.take_in("bill", {"invoice": "I", "order": "D"}, {"invoice.order": "D", "invoice.settled": settled})
        journal.take_in("receive", {"order": "E"}, {"order.sku": "WIDGET", "order.quantity": 1})
        return journal

    def command(self, *arguments):
        spec = self.directory / "d.intent"
        spec.write_text(CLEANABLE)
        spec.with_name("d.seed.json").write_text(json.dumps(self.seed))
        database = self.directory / "intent.db"
        return [sys.executable, "-m", "intent_runtime", "--spec", spec, "--db", database, *arguments]

    def age(self, journal, days, condition="TRUE"):
        """Let events have happened this many days ago."""
        journal.connection.execute(
            f"UPDATE events SET committed_at = datetime('now', ?) WHERE {condition}", (f"-{days} days",)
        )


class CleanUpTests(CleanUpCase):
    def test_what_is_finished_goes_and_the_rest_stays(self):
        journal = self.finished()
        before = journal.snapshot()
        expected = {"file_invoice": ["I"], "close": ["D"]}
        self.assertEqual(journal.clean_up(0, dry_run=True), expected)
        self.assertEqual(journal.snapshot(), before)
        self.assertEqual(journal.clean_up(0), expected)
        revision, state = journal.snapshot()
        self.assertEqual((revision, list(state["Order"]), state["Invoice"]), (before[0] + 2, ["E"], {}))
        self.assertEqual(state["Stock"]["north"], {"sku": "WIDGET", "capacity": 5, "available": 5})
        # The history still has everything about the order.
        *_, filed, closed = journal.events()
        self.assertEqual((filed["event"], closed["event"]), ("InvoiceFiled", "OrderClosed"))
        self.assertEqual(closed["bindings"], {"order": "D", "stock": "north"})
        kept = {c["field"]: c["before"] for c in closed["changes"] if c["entity"] == "Order"}
        self.assertEqual(kept, before[1]["Order"]["D"])
        self.assertEqual(journal.clean_up(0), {"file_invoice": [], "close": []})
        self.assertEqual(journal.snapshot(), (revision, state))
        self.assert_history_explains_state(journal)

    def test_only_what_has_not_changed_for_so_long(self):
        journal = self.finished()
        nothing = {"file_invoice": [], "close": []}
        self.assertEqual(journal.clean_up(1), nothing)
        self.age(journal, 100)
        self.age(journal, 50, "capability = 'ship'")
        self.assertEqual(journal.clean_up(90, dry_run=True), {"file_invoice": ["I"], "close": []})
        self.assertEqual(journal.clean_up(49, dry_run=True), {"file_invoice": ["I"], "close": ["D"]})
        self.assertEqual(journal.clean_up(101, dry_run=True), nothing)
        self.assertEqual(journal.clean_up(10**12, dry_run=True), nothing)  # before the first date SQLite knows
        with self.assertRaisesRegex(DomainError, "0 or more"):
            journal.clean_up(-1)

    def test_a_record_from_the_seed_is_as_old_as_the_first_event(self):
        self.seed["Order"]["old"] = {
            "sku": "WIDGET", "quantity": 2, "paid": True, "status": "shipped", "stock": "north", "tracking": None
        }  # fmt: skip
        self.seed["Stock"]["north"]["capacity"] = 11
        journal = self.open()
        self.assertEqual(journal.clean_up(0)["close"], [])  # nobody knows how old it is
        journal.take_in(*RECEIVE)
        self.assertEqual(journal.clean_up(30)["close"], [])
        self.age(journal, 30)
        self.assertEqual(journal.clean_up(30)["close"], ["old"])
        # Reporting it now would ship it again.
        before = journal.snapshot()
        with self.assertRaisesRegex(DomainError, r"Order old was removed at .* UTC \(revision 2\), and its ID can't"):
            journal.take_in("receive", {"order": "old"}, {"order.sku": "WIDGET", "order.quantity": 3})
        self.assertEqual(journal.snapshot(), before)

    def test_what_others_refer_to_stays(self):
        journal = self.finished(settled=False)
        self.assertEqual(journal.clean_up(0), {"file_invoice": [], "close": []})

    def test_a_record_that_refers_to_itself_can_go(self):
        source = """domain d
entity S:
    next: ref(S)?
input add(new s: S):
    emits Added
cleanup drop(old s: S):
    emits Dropped
"""
        with Journal(":memory:", source, parse(source), {"S": {"a": {"next": "a"}, "b": {"next": "a"}}}) as journal:
            journal.take_in("add", {"s": "c"}, {})
            self.assertEqual(journal.clean_up(0), {"drop": ["b", "c"]})  # b still refers to a until it has gone
            self.assertEqual(journal.clean_up(0), {"drop": ["a"]})

    def test_what_a_cleanup_changes_counts_as_changed(self):
        source = CLEANABLE.replace(
            "requires invoice.settled\n", "requires invoice.settled\n    set order.paid = true\n"
        )
        journal = self.finished(source=source)
        self.assertEqual(journal.clean_up(0), {"file_invoice": ["I"], "close": []})
        self.assertEqual(journal.clean_up(1), {"file_invoice": [], "close": []})

    def test_a_record_without_what_it_is_tied_to_stays(self):
        source = CLEANABLE.replace(
            "    requires order.status == shipped\n    requires order.stock", "    requires order.stock"
        )
        journal = self.finished(source=source)
        self.assertEqual(journal.clean_up(0)["close"], ["D"])  # E has no stock yet

    def test_all_or_nothing_if_a_rule_would_be_broken(self):
        source = CLEANABLE.replace("    set stock.capacity -= order.quantity\n    emits OrderC", "    emits OrderC")
        journal = self.finished(source=source)
        before = journal.snapshot(), journal.events()
        for dry_run in (True, False):
            with self.assertRaisesRegex(Rejected, "Nothing is removed, .* Invariant violated: inventory_conservation"):
                journal.clean_up(0, dry_run)
        self.assertEqual((journal.snapshot(), journal.events()), before)

    def test_work_is_not_done_again_because_its_result_was_removed(self):
        source = """domain d
entity Region:
    open: bool
entity Report:
    region: ref(Region)
    sent: bool
input write(new report: Report):
    set report.sent = false
    emits Written
capability send(report: Report):
    requires not report.sent
    set report.sent = true
    emits Sent
cleanup drop(old report: Report):
    requires report.sent
    emits Dropped
objective informed:
    ensure forall region in Region:
        exists(report in Report, report.region == region.id and report.sent)
objective all_sent:
    ensure forall report in Report:
        report.sent
"""
        # Also if the objective was not met yet, because of another region.
        for regions in ("a", "ab"):
            seed = {"Region": {region: {"open": True} for region in regions}, "Report": {}}
            with self.subTest(regions), Journal(":memory:", source, parse(source), seed) as journal:
                for new_id in ("r1", "r2"):
                    journal.take_in("write", {"report": new_id}, {"report.region": "a"})
                journal.commit(action("send", report="r1"), 2)
                before = journal.snapshot()
                for dry_run in (True, False):
                    with self.assertRaisesRegex(DomainError, "Nothing is removed, because informed relies on it"):
                        journal.clean_up(0, dry_run)
                self.assertEqual(journal.snapshot(), before)

    def test_an_id_is_not_used_again(self):
        journal = self.finished()
        self.age(journal, 5)
        journal.clean_up(0)
        when = journal.events()[-1]["committed_at"]
        before = journal.snapshot()
        self.assertFalse(journal.take_in(*RECEIVE)[1])  # the same report is still the same
        self.assertFalse(journal.take_in(*PAY)[1])
        gift = {"payment": "Q", "order": "D"}
        for message, again in (
            ("Order D was reported before, but", ("receive", {"order": "D"}, {**RECEIVE[2], "order.quantity": 5})),
            (f"Order D was removed at {when} UTC", ("pay", gift, {"payment.amount": 1})),
        ):
            with self.subTest(message), self.assertRaisesRegex(DomainError, message):
                journal.take_in(*again)
        self.assertEqual(journal.snapshot(), before)
        # Another kind of record may have the same ID.
        self.assertTrue(journal.take_in("pay", {"payment": "D", "order": "E"}, {"payment.amount": 1})[1])

    def test_nothing_goes_while_a_step_is_open(self):
        journal = self.finished()
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        journal.allow_real_steps()
        journal.start(action("reserve", order="E", stock="north"), journal.snapshot()[0])
        before = journal.snapshot(), journal.events()
        with self.assertRaises(StepOpen):
            journal.clean_up(0)
        self.assertEqual((journal.snapshot(), journal.events()), before)

    def test_the_planner_never_cleans_up(self):
        journal = self.finished()
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        steps = [step.capability for step in plan(self.domain, journal.snapshot()[1], "fulfil_orders").actions]
        self.assertEqual(steps, ["reserve", "pack", "ship"])

    def test_many_at_once(self):
        # Checking the rules after each one took hours for what is done here in a second.
        count = 3000
        order = {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "shipped", "stock": "north", "tracking": None}
        self.seed["Order"] = {f"o{i}": dict(order) for i in range(count)}
        self.seed["Invoice"] = {f"i{i}": {"order": f"o{i}", "settled": True} for i in range(count)}
        self.seed["Stock"]["north"]["capacity"] += count
        journal = self.open()
        journal.take_in(*RECEIVE)
        removed = journal.clean_up(0)
        self.assertEqual([len(ids) for ids in removed.values()], [count, count])
        self.assertEqual(journal.snapshot()[1]["Stock"]["north"]["capacity"], 9)

    def test_an_assistant_hears_that_it_was_removed(self):
        journal = self.finished()
        journal.clean_up(0)
        assistant = Assistant(CLEANABLE, self.domain, self.seed, {"--db": self.directory / "intent.db"}, 100)
        with self.assertRaisesRegex(DomainError, "Order D was removed at"):
            assistant.plan(journal, "ship_order", {"order": "D"})
        self.assertIn("OrderClosed", [change["event"] for change in assistant.history(journal, "D")["changes"]])

    def test_from_the_command_line(self):
        self.finished().close()

        def intent(*arguments):
            return subprocess.run(self.command(*arguments), cwd=ROOT, capture_output=True, text=True)

        self.assertEqual(json.loads(intent("check").stdout)["checked"][0]["cleanups"], ["file_invoice", "close"])
        self.assertIn("--unchanged-for", intent("cleanup").stderr)
        removed = {"file_invoice": ["I"], "close": ["D"]}
        found = json.loads(intent("cleanup", "--unchanged-for", "0", "--dry-run").stdout)
        self.assertEqual(found, {"revision": 7, "dry_run": True, "removed": removed})
        found = json.loads(intent("cleanup", "--unchanged-for", "0").stdout)
        self.assertEqual(found, {"revision": 9, "dry_run": False, "removed": removed})
        for command in ("plan", "run", "analyse"):
            self.assertIn("Order D was removed at", intent(command, "ship_order", "order=D").stderr)
        self.assertIn("Unknown Order ID: X", intent("plan", "ship_order", "order=X").stderr)
        other = ("--spec", str(ROOT / "examples" / "fulfilment.intent"), "--db", str(self.directory / "other.db"))
        self.assertIn("The spec has no cleanup", intent(*other, "cleanup", "--unchanged-for", "0").stderr)


class RealStepsTests(CleanUpCase):
    """Cleaning up while a run is busy. Order D is finished, and E is still to be shipped."""

    def handlers(self, perform):
        return {name: Handler(perform) for name in self.domain.capabilities}

    def ready(self, name="intent.db"):
        journal = self.finished(name)
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        journal.allow_real_steps()
        return journal

    def test_it_goes_before_the_next_step(self):
        cleaners = []

        def perform(step):
            if not cleaners:
                cleaners.append(
                    subprocess.Popen(
                        self.command("cleanup", "--unchanged-for", "0"),
                        cwd=ROOT,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                )
                self.assertEqual(cleaners[0].stderr.readline(), "Waiting for a real step\n")

        journal = self.ready()
        earlier = len(journal.events())
        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        self.assertEqual(cleaners[0].communicate(timeout=30), (None, ""))
        self.assertEqual(cleaners[0].returncode, 0)
        names = [event["capability"] for event in journal.events()[earlier:]]
        self.assertEqual(names, ["reserve", "file_invoice", "close", "pack", "ship"])
        self.assert_history_explains_state(journal)

    def test_a_command_of_a_step_does_not_wait_for_itself(self):
        journal = self.ready()
        other = self.open()

        def perform(step):
            with mock.patch.dict(os.environ, {"INTENT_KEY": step.key}), self.assertRaises(StepOpen):
                between_steps(other, lambda: other.clean_up(0))

        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        self.assertEqual(between_steps(other, lambda: other.clean_up(0))["close"], ["D", "E"])

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_nothing_is_lost_or_doubled_if_a_run_or_a_cleanup_dies(self):
        """Kill one of them before every database statement and around every step, while the other goes on."""
        world = self.directory / "world"
        for victim in ("run", "cleanup"):
            for when in range(1, 200):
                name = f"{victim}{when}.db"
                self.ready(name).close()
                world.write_text("")
                points = 0

                def point(_=None, when=when):
                    nonlocal points
                    points += 1
                    if points == when:
                        os.kill(os.getpid(), signal.SIGKILL)

                def perform(step):
                    with world.open("a") as file:
                        file.write(step.key + "\n")

                def fragile(step, point=point, perform=perform):
                    point()
                    perform(step)
                    point()

                def work(what, name=name, victim=victim, point=point, perform=perform, fragile=fragile):
                    with Journal(self.directory / name, CLEANABLE, self.domain, self.seed) as journal:
                        if what == victim:
                            journal.connection.set_trace_callback(point)
                        if what == "run":
                            handlers = self.handlers(fragile if victim == "run" else perform)
                            run_with_handlers(journal, "fulfil_orders", handlers)
                        else:
                            between_steps(journal, lambda: journal.clean_up(0))

                children = {}
                for what in ("run", "cleanup"):
                    children[what] = os.fork()
                    if children[what] == 0:
                        code = 1
                        try:
                            work(what)
                            code = 0
                        except StepOpen:
                            code = 3
                        finally:
                            os._exit(code)
                ended = {what: os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for what, pid in children.items()}
                self.assertIn(ended[victim], (0, -signal.SIGKILL))
                self.assertIn(ended["cleanup" if victim == "run" else "run"], (0, 3) if victim == "run" else (0,))
                with Journal(self.directory / name, CLEANABLE, self.domain, self.seed) as journal:
                    attempt = journal.open_attempt()
                    if attempt:
                        done = attempt.key in world.read_text().split()
                        resolve(journal, attempt.id, Outcome.DONE if done else Outcome.NOT_DONE)
                    run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
                    between_steps(journal, lambda journal=journal: journal.clean_up(0))
                    names = sorted(event["capability"] for event in journal.events()[8:])
                    self.assertEqual(names, ["close", "close", "file_invoice", "pack", "reserve", "ship"])
                    self.assertEqual(len(world.read_text().split()), 3)
                    self.assert_history_explains_state(journal)
                if ended[victim] == 0:
                    break
            self.assertEqual(ended[victim], 0)
            self.assertGreater(when, 5)


if __name__ == "__main__":
    unittest.main()
