"""Inputs: what is reported from outside, such as a new order (SPEC 3.8 and 9.2.1)."""

import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime.effects import RECORD_ONLY, Busy, Handler, NotDone, Unsettled, report, resolve, run_with_handlers
from intent_runtime.language import DomainError, Rejected, parse
from intent_runtime.runtime import Conflict, Journal, NoPlan, Outcome, StepOpen, achieved, plan, run, validate_state

ROOT = Path(__file__).resolve().parent.parent
WAREHOUSE = (ROOT / "examples" / "warehouse" / "warehouse.intent").read_text()
# These tests need stranger inputs than those of the example, so they replace them.
BEFORE, REST = WAREHOUSE.split("# What comes in from outside.")
WAREHOUSE = BEFORE + REST.partition("# What Intent can do.")[2]
INPUTS = """
entity Payment:
    amount: int
    note: str?

entity Delivery:
    quantity: int
    stock: ref(Stock)

input receive(new order: Order):
    requires order.quantity <= 50
    requires not exists(other in Order, other.sku == order.sku and other.quantity == order.quantity)
    set order.paid = false
    set order.status = pending
    set order.stock = null
    set order.tracking = null
    emits OrderReceived

input pay(new payment: Payment, order: Order):
    requires not order.paid
    set order.paid = true
    emits PaymentReceived

input deliver(new delivery: Delivery, stock: Stock):
    requires delivery.stock == stock.id
    set stock.capacity += delivery.quantity
    set stock.available = stock.available + delivery.quantity
    emits GoodsDelivered

objective reserve_all:
    ensure forall order in Order:
        order.paid implies order.status != pending

objective a_payment:
    ensure exists p in Payment:
        p.amount > 0
"""
SPEC = WAREHOUSE + INPUTS
RECEIVE = "receive", {"order": "D"}, {"order.sku": "WIDGET", "order.quantity": 4}
PAY = "pay", {"payment": "P", "order": "D"}, {"payment.amount": 20}


class LanguageTests(unittest.TestCase):
    def test_an_input_is_not_a_capability(self):
        domain = parse(SPEC)
        self.assertEqual(list(domain.inputs), ["receive", "pay", "deliver"])
        self.assertEqual(list(domain.capabilities), ["reserve", "pack", "ship", "cancel"])

    def test_mistakes_are_reported(self):
        line = SPEC.splitlines().index("input receive(new order: Order):") + 1
        for before, after, message in (
            ("receive(new order: Order)", "receive(order: Order)", f"Line {line}: Input receive must add exactly one"),
            ("new payment: Payment, order", "new payment: Payment, new order", "pay must add exactly one new record"),
            ("pack(order: Order)", "pack(new order: Order)", "Capability pack cannot add a record; only an input can"),
            ("input pay", "input receive", "Duplicate input receive"),
            ("input pay", "input pack", "Duplicate input pack"),
            ("new payment: Payment", "new payment: Cheque", "Unknown entity Cheque in pay"),
            ("    emits OrderReceived\n", "", "Input receive needs an emits clause"),
            ("    emits OrderReceived\n", "    emits A\n    emits B\n", "Input already emits an event"),
            (
                "set order.tracking = null\n    emits OrderR",
                "emits OrderR",
                r"nobody may give it. Add: set order.tracking",
            ),
            (
                "set order.tracking = null\n    emits OrderR",
                "returns order.tracking\n    emits OrderR",
                "Invalid input clause",
            ),
            (
                "set order.tracking = null\n    emits OrderR",
                'set order.tracking = "1Z"\n    emits OrderR',
                "only be set to null",
            ),
            (
                "order.quantity <= 50",
                "order.paid",
                f"Line {line + 1}: order.paid has no value yet, because receive itself",
            ),
            ("set order.paid = false", "set order.paid = order.status == pending", "order.status has no value yet"),
            ("set order.paid = false", "set order.quantity += 1", "order.quantity has no value yet, so it can only be"),
            ("set order.paid = false", "set order.colour = 1", "Unknown or immutable effect target: order.colour"),
            ("set order.paid = false", "set order.paid = null", "Cannot assign null to order.paid"),
            ("delivery.stock == stock.id", "delivery.stock > 1", "Expected int"),
        ):
            with self.subTest(after):
                self.assertEqual(SPEC.count(before), 1)
                with self.assertRaisesRegex(DomainError, message):
                    parse(SPEC.replace(before, after))

    def test_a_field_that_may_be_empty_needs_a_guard_when_given(self):
        source = SPEC.replace("requires not order.paid", 'requires payment.note == "x"')
        parse(source)  # comparing is fine
        with self.assertRaisesRegex(DomainError, "payment.change may be null"):
            parse(
                source.replace("    note: str?", "    note: str?\n    change: int?").replace(
                    'requires payment.note == "x"', "requires payment.change > 0"
                )
            )

    def test_other_names_still_work(self):
        # Neither word is reserved.
        domain = parse("""domain d
entity S:
    input: bool
capability input(new: S):
    set new.input = true
    emits E
""")
        self.assertEqual(domain.capabilities["input"].parameters, {"new": "S"})


class InputCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.domain = parse(SPEC)
        self.seed = json.loads((ROOT / "examples" / "warehouse" / "warehouse.seed.json").read_text())
        self.db = self.directory / "intent.db"

    def open(self):
        journal = Journal(self.db, SPEC, self.domain, self.seed)
        self.addCleanup(journal.close)
        return journal

    def assert_history_explains_state(self, journal):
        """Applying the changes of every event to the seed gives the state, and nothing else was recorded."""
        state = copy.deepcopy(self.seed)
        events = journal.events()
        for event in events:
            for change in event["changes"]:
                record = state[change["entity"]].setdefault(change["id"], {})
                self.assertEqual(record.get(change["field"]), change["before"])
                record[change["field"]] = change["after"]
            if cleanup := self.domain.cleanups.get(event["capability"]):
                del state[cleanup.parameters[cleanup.old]][event["bindings"][cleanup.old]]
        self.assertEqual(journal.snapshot(), (len(events), state))
        self.assertEqual([e["revision"] for e in events], list(range(1, len(events) + 1)))
        validate_state(self.domain, state)


class TakeInTests(InputCase):
    def refused(self, journal, error, message, name, bindings, given):
        before = journal.snapshot(), journal.events()
        with self.assertRaisesRegex(error, message):
            journal.take_in(name, bindings, given)
        self.assertEqual((journal.snapshot(), journal.events()), before)

    def test_a_new_record_is_recorded_with_its_event(self):
        journal = self.open()
        event, is_new = journal.take_in(*RECEIVE)
        self.assertTrue(is_new)
        self.assertEqual(journal.events(), [event])
        self.assertEqual((event["event"], event["capability"]), ("OrderReceived", "receive"))
        self.assertEqual(event["bindings"], {"order": "D"})
        expected = {"sku": "WIDGET", "quantity": 4, "paid": False, "status": "pending", "stock": None, "tracking": None}
        self.assertEqual(journal.snapshot()[1]["Order"]["D"], expected)
        self.assertEqual({c["field"]: c["after"] for c in event["changes"]}, expected)
        self.assert_history_explains_state(journal)

    def test_an_input_can_change_other_records(self):
        journal = self.open()
        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        journal.take_in(
            "deliver", {"delivery": "L", "stock": "south"}, {"delivery.quantity": 7, "delivery.stock": "south"}
        )
        state = journal.snapshot()[1]
        self.assertTrue(state["Order"]["D"]["paid"])
        self.assertEqual(state["Payment"]["P"], {"amount": 20, "note": None})  # left out, and may be empty
        self.assertEqual(state["Stock"]["south"], {"sku": "WIDGET", "capacity": 12, "available": 12})
        self.assert_history_explains_state(journal)

    def test_any_id_is_found_again(self):
        # Quotes, other alphabets, and even what is not valid text: a command line can contain all of these.
        for i, new_id in enumerate(
            ('a"b', "a\\b", "it's", "%", "_", "\u00e9", "\U0001f4e6", "a\x00b", "\udc80", " ", "D", "d")
        ):
            with self.subTest(new_id), Journal(self.directory / f"{i}.db", SPEC, self.domain, self.seed) as journal:
                given = RECEIVE[2]
                event, is_new = journal.take_in("receive", {"order": new_id}, given)
                self.assertTrue(is_new)
                self.assertEqual(journal.take_in("receive", {"order": new_id}, given), (event, False))
                self.refused(
                    journal,
                    DomainError,
                    "reported before",
                    "receive",
                    {"order": new_id},
                    {**given, "order.quantity": 5},
                )

    def test_another_record_with_the_same_id_is_not_a_report(self):
        journal = self.open()
        journal.take_in(*RECEIVE)
        journal.take_in("receive", {"order": "P"}, {"order.sku": "WIDGET", "order.quantity": 5})
        journal.take_in("pay", {"payment": "D", "order": "P"}, {"payment.amount": 20})  # payment D, for order P
        self.assertTrue(journal.take_in(*PAY)[1])  # payment P, for order D
        self.assertFalse(journal.take_in(*PAY)[1])

    def test_only_the_same_report_is_read_from_the_history(self):
        # Reading all of it takes longer every day. What can't be read shows that it isn't.
        journal = self.open()
        journal.allow_real_steps()
        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        journal.connection.execute("UPDATE events SET changes='unreadable' WHERE capability='receive'")
        journal.connection.execute(
            "INSERT INTO attempts(key,revision,capability,bindings,outcome) VALUES('k',0,'pack','unreadable','done')"
        )
        self.assertFalse(journal.take_in(*PAY)[1])
        self.assertTrue(journal.take_in("pay", {"payment": "Q", "order": "C-unpaid"}, {"payment.amount": 1})[1])
        self.assertIsNone(journal.open_attempt())

    def test_what_must_be_given(self):
        journal = self.open()
        name, bindings, given = RECEIVE
        for error, message, b, g in (
            (DomainError, r"needs: order \(the ID of the Order\), order.sku \(str\), order.quantity \(int\)", {}, {}),
            (DomainError, r"needs: order \(the ID of the Order\)$", {"order": ""}, given),
            (DomainError, r"needs: order.quantity \(int\)$", bindings, {"order.sku": "WIDGET"}),
            (DomainError, r"needs: order.quantity \(int\)$", bindings, {**given, "order.quantity": None}),
            (DomainError, "order.quantity must be int, not True", bindings, {**given, "order.quantity": True}),
            (
                DomainError,
                "order.status cannot be given, because receive",
                bindings,
                {**given, "order.status": "shipped"},
            ),
            (DomainError, "order.tracking cannot be given", bindings, {**given, "order.tracking": "1Z999"}),
            (DomainError, "receive has no value order.colour", bindings, {**given, "order.colour": "red"}),
            (DomainError, "receive has no value quantity", bindings, {**given, "quantity": 4}),
            (DomainError, "receive has no parameter stock", {**bindings, "stock": "north"}, given),
            (Rejected, r"receive\(order=D\): precondition 1 failed", bindings, {**given, "order.quantity": 51}),
            (Rejected, "Invariant violated: positive_order_quantity", bindings, {**given, "order.quantity": 0}),
        ):
            with self.subTest(message):
                self.refused(journal, error, message, name, b, g)
        self.refused(journal, DomainError, "Unknown input: ship", "ship", {"order": "A-small"}, {})
        self.refused(journal, DomainError, "Unknown Order ID: D", *PAY)
        # A new record does not count as an existing one, not even for the input that adds it.
        bindings = {"delivery": "L", "stock": "L"}
        self.refused(
            journal,
            DomainError,
            "Unknown Stock ID: L",
            "deliver",
            bindings,
            {"delivery.quantity": 1, "delivery.stock": "L"},
        )

    def test_a_reference_must_exist(self):
        source = SPEC.replace("    requires delivery.stock == stock.id\n", "")
        with Journal(":memory:", source, parse(source), self.seed) as journal:
            given = {"delivery.quantity": 1, "delivery.stock": "west"}
            self.refused(journal, Rejected, "missing ref", "deliver", {"delivery": "L", "stock": "north"}, given)

    def test_preconditions_about_others_leave_out_the_new_record(self):
        journal = self.open()
        journal.take_in(*RECEIVE)  # no other order is the same, although it is the same as itself
        again = "receive", {"order": "E"}, RECEIVE[2]
        self.refused(journal, Rejected, r"receive\(order=E\): precondition 2 failed", *again)

    def test_two_parameters_cannot_write_the_same_field(self):
        source = SPEC.replace(
            "pay(new payment: Payment, order: Order)", "pay(new payment: Payment, order: Order, o: Order)"
        )
        source = source.replace(
            "    set order.paid = true\n    emits Pay",
            "    set order.paid = true\n    set o.paid = true\n    emits Pay",
        )
        with Journal(":memory:", source, parse(source), self.seed) as journal:
            bindings = {"payment": "P", "order": "C-unpaid", "o": "C-unpaid"}
            self.refused(journal, Rejected, "aliased effects", "pay", bindings, {"payment.amount": 1})

    def test_the_planner_sees_what_came_in_but_never_makes_it_up(self):
        journal = self.open()
        with self.assertRaises(NoPlan):  # only an input can do this
            plan(self.domain, journal.snapshot()[1], "a_payment")
        journal.take_in(*RECEIVE)
        self.assertNotIn("order=D", str(plan(self.domain, journal.snapshot()[1], "fulfil_orders").actions))
        journal.take_in(*PAY)
        state = journal.snapshot()[1]
        self.assertIn("ship(order=D)", map(str, plan(self.domain, state, "fulfil_orders").actions))
        self.assertTrue(achieved(self.domain, state, "a_payment"))


class RepeatTests(InputCase):
    def test_reporting_the_same_again_changes_nothing(self):
        first, _ = self.open().take_in(*RECEIVE)
        journal = self.open()  # also from another process, and after the record has changed
        journal.take_in(*PAY)
        before = journal.snapshot()
        self.assertEqual(journal.take_in(*RECEIVE), (first, False))
        name, bindings, given = PAY
        # Paying again is not allowed any more, but this is the same payment. Leaving the note out means null.
        self.assertFalse(journal.take_in(name, bindings, {**given, "payment.note": None})[1])
        self.assertEqual(journal.snapshot(), before)

    def test_the_same_id_with_something_else_is_an_error(self):
        journal = self.open()
        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        before = journal.snapshot()
        name, bindings, given = PAY
        for message, again in (
            (
                "Order D was reported before, but order.quantity was 4 and is now 5",
                ("receive", {"order": "D"}, {**RECEIVE[2], "order.quantity": 5}),
            ),
            (
                "Payment P was reported before, but order was 'D' and is now 'C-unpaid'",
                (name, {**bindings, "order": "C-unpaid"}, given),
            ),
            ("payment.note was None and is now 'x'", (name, bindings, {**given, "payment.note": "x"})),
            ("Order A-small already exists", ("receive", {"order": "A-small"}, RECEIVE[2])),  # from the seed
        ):
            with self.subTest(message), self.assertRaisesRegex(DomainError, message):
                journal.take_in(*again)
        self.assertEqual(journal.snapshot(), before)

    def test_a_repeat_is_compared_with_what_was_reported(self):
        # Here, paying also changes a field that was given with the order.
        source = SPEC.replace("    set order.paid = true\n", "    set order.paid = true\n    set order.quantity += 1\n")
        with Journal(":memory:", source, parse(source), self.seed) as journal:
            journal.take_in(*RECEIVE)
            journal.take_in(*PAY)
            self.assertEqual(journal.snapshot()[1]["Order"]["D"]["quantity"], 5)
            self.assertFalse(journal.take_in(*RECEIVE)[1])
            with self.assertRaisesRegex(DomainError, "order.quantity was 4 and is now 5"):
                journal.take_in("receive", {"order": "D"}, {**RECEIVE[2], "order.quantity": 5})

    def test_what_is_reported_survives_a_power_cut(self):
        journal = self.open()
        journal.take_in(*RECEIVE)
        self.assertEqual(journal.connection.execute("PRAGMA synchronous").fetchone(), (3,))  # EXTRA

    def test_the_same_id_from_another_input_is_not_a_repeat(self):
        source = SPEC + "\ninput gift(new payment: Payment):\n    emits GiftReceived\n"
        with Journal(":memory:", source, parse(source), self.seed) as journal:
            self.assertTrue(journal.take_in("gift", {"payment": "P"}, {"payment.amount": 20})[1])
            with self.assertRaisesRegex(DomainError, "Payment P already exists"):
                journal.take_in("pay", {"payment": "P", "order": "C-unpaid"}, {"payment.amount": 20})

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_after_a_crash_it_can_be_reported_again(self):
        """Kill the process before every database statement."""
        for when in range(1, 100):
            self.db = self.directory / f"{when}.db"
            self.open()
            pid = os.fork()
            if pid == 0:
                try:
                    statements = 0

                    def point(_, when=when):
                        nonlocal statements
                        statements += 1
                        if statements == when:
                            os.kill(os.getpid(), signal.SIGKILL)

                    journal = Journal(self.db, SPEC, self.domain, self.seed)
                    journal.connection.set_trace_callback(point)
                    journal.take_in(*RECEIVE)
                    os._exit(0)
                finally:
                    os._exit(1)
            status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            self.assertIn(status, (0, -signal.SIGKILL))
            with Journal(self.db, SPEC, self.domain, self.seed) as journal:
                journal.take_in(*RECEIVE)
                self.assertEqual(len(journal.events()), 1)
                self.assert_history_explains_state(journal)
            if status == 0:
                break
        self.assertGreater(when, 5)


class RealStepsTests(InputCase):
    def handlers(self, ship):
        def perform(step):
            return None

        return {name: Handler(perform) for name in self.domain.capabilities} | {"ship": Handler(ship)}

    def test_inputs_and_real_steps_share_a_database(self):
        journal = self.open()
        handlers = self.handlers(lambda step: {"order.tracking": step.key})
        run_with_handlers(journal, "fulfil_orders", handlers)
        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        self.assertEqual(len(run_with_handlers(journal, "fulfil_orders", handlers)), 3)
        self.assert_history_explains_state(journal)

    def test_nothing_comes_in_during_a_step(self):
        journal, other = self.open(), self.open()
        other.take_in(*RECEIVE)

        def ship(step):
            self.assertFalse(other.take_in(*RECEIVE)[1])  # a repeat needs no change, so it is no problem
            with self.assertRaisesRegex(StepOpen, r"not known yet whether attempt 3, ship\(order=A-small\), was done"):
                other.take_in(*PAY)
            raise RuntimeError("lost the connection")

        with self.assertRaises(Unsettled) as stopped:
            run_with_handlers(journal, "fulfil_orders", self.handlers(ship))
        with self.assertRaises(StepOpen):  # waiting would not help, so this doesn't
            report(other, *PAY, waiting=self.fail)
        resolve(journal, stopped.exception.attempt.id, Outcome.NOT_DONE)
        self.assertTrue(other.take_in(*PAY)[1])
        self.assert_history_explains_state(journal)


class TurnTests(InputCase):
    """Inputs that are reported while a run is busy."""

    def setUp(self):
        super().setUp()
        self.reporters, self.errors = [], []
        self.addCleanup(lambda: [reporter.join() for reporter in self.reporters])

    def handlers(self, perform=lambda step: None, **options):
        def wrapped(step):
            perform(step)
            return {name: step.key for name in step.returns} or None

        return {name: Handler(wrapped, **options) for name in self.domain.capabilities}

    def report_soon(self, *what):
        """Report something from another thread. Returns once that is waiting for its turn."""
        waiting = threading.Event()

        def reporter():
            with Journal(self.db, SPEC, self.domain, self.seed) as journal:
                try:
                    report(journal, *what, waiting=waiting.set)
                except BaseException as exc:
                    self.errors.append(exc)
                    waiting.set()

        self.reporters.append(threading.Thread(target=reporter))
        self.reporters[-1].start()
        self.assertTrue(waiting.wait(10))

    def finish(self, journal):
        for reporter in self.reporters:
            reporter.join()
        self.assertEqual(self.errors, [])
        self.assert_history_explains_state(journal)
        return [event["capability"] for event in journal.events()]

    def delivery(self, number):
        given = {"delivery.quantity": 1, "delivery.stock": "south"}
        return "deliver", {"delivery": f"L{number}", "stock": "south"}, given

    def test_all_waiting_inputs_go_before_the_next_step(self):
        def perform(step):
            if step.action.capability == "pack" and not self.reporters:
                for number in range(3):
                    self.report_soon(*self.delivery(number))

        journal = self.open()
        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        steps = ["reserve", "pack", *["deliver"] * 3, "ship", "reserve", "pack", "ship"]
        self.assertEqual(self.finish(journal), steps)

    def test_steps_that_are_only_recorded_also_let_inputs_in(self):
        def perform(step):
            if not self.reporters:
                self.report_soon(*self.delivery(1))
                self.report_soon(*self.delivery(2))

        journal = self.open()
        handlers = {name: RECORD_ONLY for name in self.domain.capabilities} | {"ship": self.handlers(perform)["ship"]}
        run_with_handlers(journal, "fulfil_orders", handlers)
        self.assertEqual(self.finish(journal)[:5], ["reserve", "pack", "ship", "deliver", "deliver"])

        real = Journal.commit

        def commit(journal, action, *args, **options):  # something comes in just before a step is recorded
            if len(self.reporters) < 4:
                self.report_soon(*self.delivery(len(self.reporters) + 1))
            return real(journal, action, *args, **options)

        journal.take_in(*RECEIVE)
        journal.take_in(*PAY)
        with mock.patch.object(Journal, "commit", commit):
            run_with_handlers(journal, "fulfil_orders", handlers)
        self.assertEqual(self.finish(journal)[10:], ["reserve", "deliver", "pack", "deliver", "ship"])

    def test_a_run_does_not_give_up_when_something_comes_in_after_every_step(self):
        new = [("receive", {"order": "D"}, RECEIVE[2]), PAY, *map(self.delivery, range(20))]

        def perform(step):
            if len(self.reporters) < 8:
                self.report_soon(*new[len(self.reporters)])

        journal = self.open()
        done = run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        steps = self.finish(journal)
        self.assertEqual(steps[1:16:2], ["receive", "pay", *["deliver"] * 6])
        self.assertEqual(len(done), 9)  # so the run also shipped the order that came in
        self.assertEqual(journal.snapshot()[1]["Order"]["D"]["status"], "shipped")

    def test_a_run_without_handlers_gives_up_only_after_conflicts_in_a_row(self):
        new = self.seed["Order"]["A-small"] | {"quantity": 1}
        self.seed["Order"] = {f"o{i}": {**new} for i in range(4)}
        del self.seed["Stock"]["north"]
        for every in (2, 1):  # something comes in before every second try to record a step, or before every one
            self.db = self.directory / f"{every}.db"
            journal, other, tries = self.open(), self.open(), []

            def execute(action, revision, journal=journal, other=other, tries=tries, every=every):
                if len(tries) % every == 0:
                    other.take_in(*self.delivery(len(tries)))
                tries.append(action)
                return journal.commit(action, revision)

            if every == 2:
                self.assertEqual(len(run(journal, "reserve_all", execute=execute)), 4)
                self.assertEqual(len(tries), 8)
            else:
                with self.assertRaises(Conflict):
                    run(journal, "reserve_all", execute=execute)
                self.assertEqual(len(tries), 4)

    def test_something_that_comes_in_during_a_retry_does_not_add_tries(self):
        def perform(step):
            if step.action.capability == "ship":
                if len(self.reporters) < 5:  # more often than a run without handlers would put up with
                    self.report_soon(*self.delivery(len(self.reporters)))
                raise NotDone("closed")

        journal = self.open()
        with mock.patch("intent_runtime.effects.RETRY_DELAY", 0.01), self.assertRaises(NoPlan):
            run_with_handlers(journal, "fulfil_orders", self.handlers(perform, retries=5))
        self.finish(journal)
        tries = [str(a.action) for a in journal.attempts() if a.outcome is Outcome.NOT_DONE]
        self.assertEqual(tries.count("ship(order=A-small)"), 6)

    def test_an_input_also_comes_in_after_a_step_that_failed(self):
        def perform(step):
            if not self.reporters:
                self.report_soon(*self.delivery(1))
                raise NotDone("closed")

        journal = self.open()
        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        self.assertEqual(self.finish(journal)[:2], ["deliver", "reserve"])

    def test_each_time_an_action_is_done_it_gets_all_its_tries(self):
        source = """domain d
entity S:
    n: int
capability add(s: S):
    set s.n += 1
    emits Added
objective two:
    ensure forall s in S:
        s.n == 2
"""
        tries = []

        def perform(step):
            tries.append(step.key)
            if len(tries) % 2:
                raise NotDone("try again")

        with (
            Journal(self.db, source, parse(source), {"S": {"one": {"n": 0}}}) as journal,
            mock.patch("intent_runtime.effects.RETRY_DELAY", 0.01),
        ):
            done = run_with_handlers(journal, "two", {"add": Handler(perform, retries=1)})
        self.assertEqual((len(done), len(tries)), (2, 4))

    def test_an_input_can_stop_waiting(self):
        other = self.open()

        def perform(step):
            with self.assertRaisesRegex(Busy, "Nothing is recorded"):
                report(other, *PAY, wait=0.05)
            with mock.patch.dict(os.environ, {"INTENT_KEY": step.key}), self.assertRaises(StepOpen):
                report(other, *PAY)  # from a command of this very step, which would wait for itself

        journal = self.open()
        other.take_in(*RECEIVE)
        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
        self.assertNotIn("pay", self.finish(journal))
        report(other, *PAY, wait=0)

    def test_an_input_that_hangs_does_not_stop_a_run(self):
        import fcntl

        journal = self.open()
        with (
            open(f"{os.path.realpath(self.db)}.queue", "w") as queue,
            mock.patch("intent_runtime.effects.AFTER_YOU", 0.05),
        ):
            fcntl.flock(queue, fcntl.LOCK_SH)
            run_with_handlers(journal, "fulfil_orders", self.handlers())
        self.assertEqual(len(journal.events()), 6)

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_nothing_is_lost_or_doubled_if_a_run_dies(self):
        """Kill a run before every database statement and around every step, while something is being reported."""
        self.seed["Order"] = {"A": self.seed["Order"]["A-small"]}
        world = self.directory / "world"
        for when in range(1, 200):
            self.db = self.directory / f"{when}.db"
            self.open()
            world.write_text("")
            ready, tell = os.pipe()
            reporter = os.fork()
            if reporter == 0:
                try:
                    os.close(tell)
                    os.read(ready, 1)  # the first step has started, or the run is dead already
                    with Journal(self.db, SPEC, self.domain, self.seed) as journal:
                        report(journal, *RECEIVE)
                    os._exit(0)
                except StepOpen:
                    os._exit(3)
                finally:
                    os._exit(1)
            runner = os.fork()
            if runner == 0:
                try:
                    points = 0

                    def point(_=None, when=when):
                        nonlocal points
                        points += 1
                        if points == when:
                            os.kill(os.getpid(), signal.SIGKILL)

                    def perform(step, tell=tell):
                        point()
                        os.write(tell, b"!")
                        with world.open("a") as file:
                            file.write(step.key + "\n")
                        point()

                    with Journal(self.db, SPEC, self.domain, self.seed) as journal:
                        journal.connection.set_trace_callback(point)
                        run_with_handlers(journal, "fulfil_orders", self.handlers(perform))
                    os._exit(0)
                finally:
                    os._exit(1)
            os.close(tell)
            os.close(ready)
            ran, reported = (os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in (runner, reporter))
            self.assertIn(ran, (0, -signal.SIGKILL))
            self.assertIn(reported, (0, 3) if ran else (0,))
            with Journal(self.db, SPEC, self.domain, self.seed) as journal:
                done = world.read_text().split()
                attempt = journal.open_attempt()
                if attempt:
                    self.assertFalse(journal.take_in(*RECEIVE)[1]) if reported == 0 else None
                    outcome = Outcome.DONE if attempt.key in done else Outcome.NOT_DONE
                    values = {"order.tracking": attempt.key} if attempt.action.capability == "ship" else None
                    resolve(journal, attempt.id, outcome, values if attempt.key in done else None)
                self.assertEqual(report(journal, *RECEIVE)[1], reported != 0)
                run_with_handlers(journal, "fulfil_orders", self.handlers())
                names = [event["capability"] for event in journal.events()]
                self.assertEqual(sorted(names), ["pack", "receive", "reserve", "ship"])
                self.assert_history_explains_state(journal)
            if ran == 0:
                break
        self.assertEqual(ran, 0)
        self.assertGreater(when, 20)

    def test_an_input_does_not_need_a_run(self):
        # Nor the files that go with it, if the database is not used for real steps.
        report(self.open(), *RECEIVE, waiting=self.fail)
        self.assertEqual([path.name for path in self.directory.iterdir()], ["intent.db"])
        journal = self.open()
        journal.allow_real_steps()
        report(journal, *PAY, waiting=self.fail)
        self.finish(journal)


class CommandLineTests(InputCase):
    def intent(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "intent_runtime", "--spec", "w.intent", *args],
            cwd=self.directory,
            env={"PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
        )
        return result.returncode, json.loads(result.stdout) if result.stdout else result.stderr

    def test_reporting_from_the_command_line(self):
        source = SPEC.replace("    note: str?", "    note: str?\n    gift: bool")
        (self.directory / "w.intent").write_text(source)
        (self.directory / "w.seed.json").write_text(json.dumps(self.seed))
        code, report = self.intent("check")
        self.assertEqual((code, report["checked"][0]["inputs"]), (0, ["receive", "pay", "deliver"]))
        receive = "input", "receive", "order=D", "order.sku=A = B", "order.quantity=4"
        for before in (False, True):
            code, event = self.intent(*receive)
            self.assertEqual((code, event["revision"], event["reported_before"]), (0, 1, before))
        pay = "input", "pay", "payment=P", "order=D", "payment.amount=20", "payment.gift=false"
        self.assertEqual(self.intent(*pay)[0], 0)
        state = self.intent("status")[1]["state"]
        self.assertEqual(state["Order"]["D"]["sku"], "A = B")
        self.assertEqual(state["Payment"]["P"], {"amount": 20, "note": None, "gift": False})
        for message, *args in (
            ("Unknown input: ship. The spec has: receive, pay, deliver", "ship"),
            ("receive needs: order (the ID of the Order), order.sku (str)", "receive"),
            ("order.quantity must be int, not four", "receive", "order=E", "order.sku=X", "order.quantity=four"),
            (
                "payment.gift must be bool, not yes",
                "pay",
                "payment=Q",
                "order=D",
                "payment.amount=1",
                "payment.gift=yes",
            ),
            ("Expected something like order=D-new or order.quantity=4, not E", "receive", "E"),
            ("order is given twice", "receive", "order=E", "order=F"),
            ("precondition 1 failed", "pay", "payment=Q", "order=D", "payment.amount=1", "payment.gift=true"),
        ):
            with self.subTest(message):
                code, error = self.intent("input", *args)
                self.assertEqual(code, 1)
                self.assertIn(message, error)
        self.assertEqual(self.intent("status")[1]["revision"], 2)

    def test_waiting_for_a_command(self):
        (self.directory / "w.intent").write_text(SPEC)
        (self.directory / "w.seed.json").write_text(json.dumps(self.seed))
        # The first step reports that it has started, and then runs until it is told to stop. The others do nothing.
        script = "import os, sys, time\nif not os.path.exists('up'):\n    open('up', 'w').close()\n"
        script += "    while not os.path.exists('stop'): time.sleep(0.01)\n"
        script += 'print(\'{"order.tracking": "1Z999"}\')'
        (self.directory / "step.py").write_text(script)
        command = f"command = [{json.dumps(sys.executable)}, 'step.py']\n"
        handlers = "".join(f"[{name}]\n{command}" for name in self.domain.capabilities)
        (self.directory / "handlers.toml").write_text(handlers)
        environment = {"cwd": self.directory, "env": {"PYTHONPATH": str(ROOT)}, "text": True}
        start = [sys.executable, "-m", "intent_runtime", "--spec", "w.intent"]
        receive = "input", "receive", "order=D", "order.sku=WIDGET", "order.quantity=4"
        pipes = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        with subprocess.Popen(
            [*start, "run", "fulfil_orders", "--handlers", "handlers.toml"], **environment, **pipes
        ) as run:
            try:
                while not (self.directory / "up").exists() and run.poll() is None:
                    time.sleep(0.01)
                code, error = self.intent(*receive, "--wait", "0")
                self.assertEqual((code, error.count("Nothing is recorded")), (1, 1))
                self.assertIn("--wait must be 0 or more", self.intent(*receive, "--wait", "-1")[1])
                with subprocess.Popen([*start, *receive], **environment, **pipes) as reporter:
                    self.assertEqual(reporter.stderr.readline(), "Waiting for a real step\n")
                    (self.directory / "stop").touch()
                    event = json.loads(reporter.communicate(timeout=20)[0])
                self.assertEqual((event["revision"], event["reported_before"]), (2, False))
            finally:
                (self.directory / "stop").touch()
            self.assertEqual(json.loads(run.communicate(timeout=20)[0])["revision"], 7)


if __name__ == "__main__":
    unittest.main()
