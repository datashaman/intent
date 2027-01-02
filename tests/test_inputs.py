"""Inputs: what is reported from outside, such as a new order (SPEC 3.8 and 9.2.1)."""

import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from intent_runtime.effects import Handler, Unsettled, resolve, run_with_handlers
from intent_runtime.language import DomainError, Rejected, parse
from intent_runtime.runtime import Journal, NoPlan, Outcome, achieved, plan, validate_state

ROOT = Path(__file__).resolve().parent.parent
WAREHOUSE = (ROOT / "examples" / "warehouse" / "warehouse.intent").read_text()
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
        self.seed |= {"Payment": {}, "Delivery": {}}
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
            with self.assertRaisesRegex(DomainError, r"ship\(order=A-small\), is in progress.*report pay again"):
                other.take_in(*PAY)
            raise RuntimeError("lost the connection")

        with self.assertRaises(Unsettled) as stopped:
            run_with_handlers(journal, "fulfil_orders", self.handlers(ship))
        with self.assertRaisesRegex(DomainError, "its outcome is not known yet"):
            other.take_in(*PAY)
        resolve(journal, stopped.exception.attempt.id, Outcome.NOT_DONE)
        self.assertTrue(other.take_in(*PAY)[1])
        self.assert_history_explains_state(journal)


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
            ("receive also needs: order (the ID of the Order), order.sku (str)", "receive"),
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


if __name__ == "__main__":
    unittest.main()
