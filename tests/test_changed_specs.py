"""Letting a database follow a changed spec (docs/design-changing-the-spec.md)."""

import json
import os
import signal
import subprocess
import unittest

from intent_runtime.assistant import Assistant
from intent_runtime.effects import Busy, Handler, Unsettled, adopt, resolve, run_with_handlers
from intent_runtime.language import DomainError, Rejected, parse
from intent_runtime.runtime import Goal, Journal, Outcome, run
from tests.test_cleanups import CLEANABLE, CleanUpCase
from tests.test_inputs import PAY, RECEIVE, ROOT, WAREHOUSE
from tests.test_runtime import action

INPUT_RENAMED = "input receive(", "input order_in("
CLEANUP_RENAMED = "cleanup close(", "cleanup archive("
NO_CLEANUPS = CLEANABLE[CLEANABLE.index("cleanup file_invoice(") :], ""
NEW_FIELD = "    tracking: str?\n", "    tracking: str?\n    note: str?\n"
SOURCE = CLEANABLE[CLEANABLE.index("input receive(") : CLEANABLE.index("input pay(")]
PARAMETER_RENAMED = SOURCE, SOURCE.replace("order: Order", "o: Order").replace("order.", "o.")


def edited(*replacements):
    source = CLEANABLE
    for before, after in replacements:
        assert source.count(before) == 1, before
        source = source.replace(before, after)
    return source


class ChangedSpecCase(CleanUpCase):
    def another(self, name, source):
        journal = Journal(self.directory / name, source, parse(source), self.seed, any_spec=True)
        self.addCleanup(journal.close)
        return journal

    def changed(self, name, *replacements, **options):
        """A journal on an existing database, which now follows a changed spec."""
        journal = self.another(name, edited(*replacements))
        adopt(journal, **options)
        return journal


class ProtectionTests(ChangedSpecCase):
    def test_an_order_never_comes_in_again(self):
        name, bindings, given = RECEIVE
        as_order_in = "order_in", bindings, given
        as_o = name, {"o": "D"}, {"o.sku": "WIDGET", "o.quantity": 4}
        with_note = name, bindings, {**given, "order.note": "x"}
        gone, there = "Order D was removed at .* its ID can't be used again", "Order D already exists"
        for i, (changes, again, if_removed, if_there) in enumerate(
            (
                # None: it is a repeat, and nothing happens
                ([], RECEIVE, None, None),
                ([CLEANUP_RENAMED], RECEIVE, None, None),
                ([NO_CLEANUPS], RECEIVE, None, None),
                ([INPUT_RENAMED], as_order_in, gone, there),
                ([INPUT_RENAMED, CLEANUP_RENAMED], as_order_in, gone, there),
                ([INPUT_RENAMED, NO_CLEANUPS], as_order_in, gone, there),
                ([PARAMETER_RENAMED], as_o, gone, there),
                ([NEW_FIELD], RECEIVE, None, None),
                ([NEW_FIELD], with_note, *["order.note was None and is now 'x'"] * 2),
            )
        ):
            for removed, message in ((True, if_removed), (False, if_there)):
                with self.subTest(i, removed=removed):
                    db = f"{i}{removed}.db"
                    old = self.finished(db)
                    if removed:
                        old.clean_up(0)
                    journal = self.changed(db, *changes)
                    before = journal.snapshot()
                    if message is None:
                        self.assertFalse(journal.take_in(*again)[1])
                    else:
                        with self.assertRaisesRegex(DomainError, message):
                            journal.take_in(*again)
                    self.assertEqual(journal.snapshot(), before)

    def test_an_input_that_changed_a_record_did_not_add_it(self):
        self.seed["Order"]["S"] = {
            "sku": "WIDGET", "quantity": 5, "paid": False, "status": "pending", "stock": None, "tracking": None
        }  # fmt: skip
        journal = self.open(
            source=CLEANABLE
            + """
input split(new part: Order, order: Order):
    requires part.quantity < order.quantity
    set order.quantity -= part.quantity
    set part.paid = false
    set part.status = pending
    set part.stock = null
    set part.tracking = null
    emits OrderSplit
"""
        )
        given = {"part.sku": "WIDGET", "part.quantity": 1}
        self.assertTrue(journal.take_in("split", {"part": "T", "order": "S"}, given)[1])
        self.assertFalse(journal.take_in("split", {"part": "T", "order": "S"}, given)[1])
        with self.assertRaisesRegex(DomainError, "Order S already exists"):
            journal.take_in("split", {"part": "S", "order": "T"}, given)

    def test_a_program_with_the_old_spec_stops(self):
        old = self.finished()
        old.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        revision, before = old.snapshot()
        new = self.changed("intent.db", CLEANUP_RENAMED)
        reserve = action("reserve", order="E", stock="north")
        for attempt in (
            old.snapshot,
            lambda: old.take_in("receive", {"order": "F"}, RECEIVE[2]),
            lambda: old.take_in(*PAY),
            lambda: old.commit(reserve, revision),
            lambda: old.start(reserve, revision),
            lambda: old.clean_up(0),
            lambda: run(old, Goal("ship_order", (("order", "E"),))),
        ):
            with self.assertRaisesRegex(DomainError, "follows another spec since it was opened here"):
                attempt()
        self.assertEqual(new.snapshot(), (revision + 1, before))
        self.assertEqual(len(run(new, Goal("ship_order", (("order", "E"),)))), 3)

    def test_a_run_stops_if_the_spec_changes_between_two_steps(self):
        journal = self.finished()
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        done = []

        def execute(step, revision):
            done.append(step.capability)
            revision = journal.commit(step, revision)
            self.changed("intent.db", CLEANUP_RENAMED)
            return revision

        with self.assertRaisesRegex(DomainError, "follows another spec"):
            run(journal, "fulfil_orders", execute=execute)
        self.assertEqual(done, ["reserve", "pack"])  # the second is tried, but not recorded
        self.assertEqual([event["capability"] for event in journal.events()[-2:]], ["reserve", "intent adopt"])


class AdoptTests(ChangedSpecCase):
    def content(self, name="intent.db"):
        """Everything in the database, whatever its spec is."""
        with self.another(name, CLEANABLE) as journal:
            return list(journal.connection.iterdump())

    def test_what_fits_moves_with_its_history(self):
        new_kind = "entity Invoice:", "entity Carrier:\n    name: str\n\nentity Invoice:"
        new_state = "packed, shipped)", "packed, shipped, returned)"
        for i, change in enumerate(((CLEANABLE, CLEANABLE + "\n# hi\n"), new_kind, new_state, NEW_FIELD)):
            with self.subTest(i):
                old = self.finished(f"{i}.db")
                (revision, state), events = old.snapshot(), old.events()
                digest = old.digest
                new = self.changed(f"{i}.db", change)
                if change is new_kind:
                    state["Carrier"] = {}
                if change is NEW_FIELD:
                    state["Order"] = {name: {**order, "note": None} for name, order in state["Order"].items()}
                self.assertEqual(new.snapshot(), (revision + 1, state))
                self.assertEqual(new.events()[:-1], events)
                move = new.events()[-1]
                self.assertEqual(
                    (move["event"], move["capability"], move["changes"]), ("SpecAdopted", "intent adopt", [])
                )
                self.assertEqual(move["bindings"], {"from": digest, "to": new.digest, "give": {}, "drop": []})
                # It can be opened as usual now, and doing it again changes nothing.
                with Journal(self.directory / f"{i}.db", edited(change), new.domain, self.seed) as again:
                    self.assertFalse(adopt(again))
                    self.assertEqual(again.snapshot()[0], revision + 1)

    def test_what_is_missing_has_to_be_said(self):
        changes = (
            ("    tracking: str?\n", "    priority: int\n"),
            ("    set order.tracking = null\n    emits OrderReceived", "    emits OrderReceived"),
            ("    set order.tracking = null\n    emits OrderShipped", "    emits OrderShipped"),
            ("    settled: bool\n", "    settled: bool\n    reason: str\n"),
        )
        source = CLEANABLE
        self.seed["Order"]["S"] = {
            "sku": "WIDGET", "quantity": 2, "paid": False, "status": "pending", "stock": None, "tracking": "T"
        }  # fmt: skip
        old = self.finished()
        revision, state = old.snapshot()
        for before, after in changes:
            self.assertIn(before, source)
            source = source.replace(before, after)
        # The example also cancels parcels, which needs the field that is gone.
        new = self.another("intent.db", self.without_tracking(source))
        before = self.content()
        with self.assertRaises(DomainError) as refused:
            adopt(new)
        self.assertEqual(
            str(refused.exception),
            """The records don't fit this spec yet:
- Order.tracking is gone, and 1 records have it: --drop Order.tracking
- Order.priority is new and can't be empty: --give Order.priority=...
- Invoice.reason is new and can't be empty: --give Invoice.reason=...""",
        )
        give, drop = {"Order.priority": 0, "Invoice.reason": "-"}, ["Order.tracking"]
        for given, dropped, message in (
            ({}, drop, "yet:\n- Order.priority is new"),
            (give, [], "yet:\n- Order.tracking is gone"),
            ({**give, "Order.priority": "high"}, drop, "Order.priority must be int, not 'high'"),
            ({**give, "Order.priority": None}, drop, "Order.priority must be int, not None"),
            ({**give, "Order.colour": 1}, drop, "Order.colour cannot be given, because it is not in the spec"),
            ({**give, "Colour": 1}, drop, "Colour cannot be given, because it is not in the spec"),
            ({**give, "Order.quantity": 1}, drop, "Order.quantity cannot be given, because it is not new"),
            (give, [*drop, "Order.quantity"], "Order.quantity cannot be dropped, because it is still in the spec"),
            (give, [*drop, "Order"], "Order cannot be dropped, because it is still in the spec"),
        ):
            with self.subTest(message), self.assertRaisesRegex(DomainError, message):
                adopt(new, given, dropped)
        self.assertEqual(self.content(), before)

        self.assertTrue(adopt(new, give, drop))
        for order in state["Order"].values():
            del order["tracking"]
            order["priority"] = 0
        state["Invoice"]["I"]["reason"] = "-"
        self.assertEqual(new.snapshot(), (revision + 1, state))
        move = new.events()[-1]
        self.assertEqual((move["bindings"]["give"], move["bindings"]["drop"]), (give, drop))
        self.assertEqual(
            [tuple(change.values()) for change in move["changes"]],
            [
                ("Order", "S", "tracking", "T", None),
                *[("Order", order, "priority", None, 0) for order in ("D", "E", "S")],
                ("Invoice", "I", "reason", None, "-"),
            ],
        )
        # And back again, where the value that was dropped is not made up.
        back = self.another("intent.db", CLEANABLE)
        adopt(back, drop=["Order.priority", "Invoice.reason"])
        self.assertIsNone(back.snapshot()[1]["Order"]["S"]["tracking"])

    def without_tracking(self, source):
        """Leave out every declaration that still needs Order.tracking."""
        blocks = source.split("\n\n")
        return "\n\n".join(block for block in blocks if "order.tracking" not in block)

    def test_what_breaks_a_rule_or_does_not_fit_is_refused(self):
        self.finished()
        before = self.content()
        small = CLEANABLE, CLEANABLE + "\ninvariant small:\n    forall order in Order:\n        order.quantity < 4\n"
        for changes, error, message in (
            ([small], Rejected, "The records don't fit this spec. Invariant violated: small"),
            (
                [("    settled: bool\n", "    settled: int\n"), ("requires invoice.settled\n", "")],
                DomainError,
                "settled: invalid int",
            ),
        ):
            with self.subTest(message), self.assertRaisesRegex(error, message):
                self.changed("intent.db", *changes)
        self.assertEqual(self.content(), before)

    def test_a_value_that_a_real_step_returns_is_never_made_up(self):
        self.finished()
        source = edited(
            ("    tracking: str?\n", "    tracking: str?\n    label: str?\n"),
            ("    emits OrderPacked", "    returns order.label\n    emits OrderPacked"),
            ("    set order.paid = false\n", "    set order.paid = false\n    set order.label = null\n"),
        )
        new = self.another("intent.db", source)
        with self.assertRaisesRegex(DomainError, "Order.label cannot be given: only a real step returns it"):
            adopt(new, {"Order.label": "x"})
        self.assertTrue(adopt(new))
        self.assertIsNone(new.snapshot()[1]["Order"]["D"]["label"])

    def test_a_kind_of_record_that_goes_takes_its_ids_along(self):
        gone = edited(
            ("entity Invoice:\n    order: ref(Order)\n    settled: bool\n", ""),
            (CLEANABLE[CLEANABLE.index("input bill(") : CLEANABLE.index("cleanup close(")], ""),
        )
        for removed in (False, True):
            with self.subTest(removed=removed):
                db = f"{removed}.db"
                old = self.finished(db)
                if removed:
                    old.clean_up(0)
                new = self.another(db, gone)
                records = "0 records" if removed else "1 records"
                with self.assertRaisesRegex(DomainError, f"Invoice is gone, with {records} .* --drop Invoice$"):
                    adopt(new)
                adopt(new, drop=["Invoice"])
                self.assertNotIn("Invoice", new.snapshot()[1])
                # If it ever comes back, its IDs are still known.
                back = self.changed(db)
                self.assertEqual(back.snapshot()[1]["Invoice"], {})
                with self.assertRaisesRegex(DomainError, "Invoice I was reported before|Invoice I was removed"):
                    back.take_in(
                        "bill", {"invoice": "I", "order": "E"}, {"invoice.order": "E", "invoice.settled": True}
                    )
        self.open("none.db").close()
        self.assertTrue(adopt(self.another("none.db", gone)))  # there never was one

    def test_a_database_that_is_not_there_is_not_made(self):
        with self.assertRaisesRegex(DomainError, "There is no database"):
            self.changed("typo.db")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_cleaning_up_does_not_wait_for_the_move(self):
        self.age(self.finished(), 100)
        field = "    tracking: str?\n", "    tracking: str?\n    priority: int\n"
        new = self.changed("intent.db", field, give={"Order.priority": 1})
        self.assertEqual(new.clean_up(90), {"file_invoice": ["I"], "close": ["D"]})

    def test_an_order_that_came_in_before_ships_after(self):
        self.finished()
        new = self.changed("intent.db", NEW_FIELD)
        new.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        new.take_in("receive", {"order": "F"}, {**RECEIVE[2], "order.quantity": 2, "order.note": "new"})
        self.assertEqual(len(run(new, Goal("ship_order", (("order", "E"),)))), 3)
        self.assertEqual(new.snapshot()[1]["Order"]["F"]["note"], "new")

    def test_the_real_example_from_before_it_had_inputs(self):
        example = ROOT / "examples" / "warehouse"
        self.seed = json.loads((example / "warehouse.seed.json").read_text())
        before = {entity: self.seed[entity] for entity in ("Order", "Stock")}
        with Journal(self.directory / "intent.db", WAREHOUSE, parse(WAREHOUSE), before) as old:
            handlers = {
                name: Handler(lambda step: {n: step.key for n in step.returns} or None)
                for name in old.domain.capabilities
            }
            self.assertEqual(len(run_with_handlers(old, "fulfil_orders", handlers)), 6)
        new = self.another("intent.db", (example / "warehouse.intent").read_text())
        adopt(new)
        new.take_in("receive", {"order": "D"}, {"order.sku": "WIDGET", "order.quantity": 1})
        self.assertEqual(new.clean_up(0), {"file_payment": [], "close": ["A-small", "B-large"]})
        with self.assertRaisesRegex(DomainError, "Order A-small was removed"):
            new.take_in("receive", {"order": "A-small"}, {"order.sku": "WIDGET", "order.quantity": 1})

    def test_not_during_a_run_with_handlers(self):
        journal = self.finished()
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        source, seen = edited(CLEANUP_RENAMED), []

        def perform(step):
            with self.assertRaises(Busy):
                adopt(self.another("intent.db", source))
            self.assertFalse(adopt(self.another("intent.db", CLEANABLE)))  # nothing to do, so nothing to wait for
            seen.append(step.action.capability)
            if step.action.capability == "pack":
                raise OSError("who knows")

        with self.assertRaises(Unsettled) as stopped:
            run_with_handlers(journal, "fulfil_orders", {name: Handler(perform) for name in self.domain.capabilities})
        self.assertEqual(seen, ["reserve", "pack"])
        before, new = self.content(), self.another("intent.db", source)
        with self.assertRaisesRegex(DomainError, r"whether attempt 2, pack\(order=E\), was done.*the old spec"):
            adopt(new)
        self.assertEqual(self.content(), before)
        resolve(journal, stopped.exception.attempt.id, Outcome.DONE)
        self.assertTrue(adopt(new))

    @unittest.skipUnless(hasattr(os, "fork"), "needs fork")
    def test_it_is_all_or_nothing_if_it_dies(self):
        field = "    tracking: str?\n", "    tracking: str?\n    priority: int\n"
        source, give = edited(field), {"Order.priority": 1}
        for when in range(1, 100):
            name = f"{when}.db"
            self.finished(name).close()
            before = self.content(name)
            child = os.fork()
            if child == 0:
                points = 0

                def point(_, when=when):
                    nonlocal points
                    points += 1
                    if points == when:
                        os.kill(os.getpid(), signal.SIGKILL)

                try:
                    journal = Journal(self.directory / name, source, parse(source), self.seed, any_spec=True)
                    journal.connection.set_trace_callback(point)
                    adopt(journal, give)
                    os._exit(0)
                finally:
                    os._exit(1)
            code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
            self.assertIn(code, (0, -signal.SIGKILL))
            if code:
                self.assertEqual(self.content(name), before)
            journal = self.another(name, source)
            self.assertEqual(adopt(journal, give), bool(code))
            self.assertEqual([e["capability"] for e in journal.events()].count("intent adopt"), 1)
            if code == 0:
                break
        self.assertEqual(code, 0)
        self.assertGreater(when, 6)

    def test_from_the_command_line(self):
        self.finished().close()
        command = self.command()

        def intent(*arguments):
            result = subprocess.run([*command, *arguments], cwd=ROOT, capture_output=True, text=True)
            return result.returncode, json.loads(result.stdout) if result.stdout else result.stderr

        field = "    tracking: str?\n", "    tracking: str?\n    priority: int\n    gift: bool\n"
        invoiced = CLEANUP_RENAMED[0], "objective all_gifts:\n    ensure forall order in Order:\n        order.gift\n\n"
        (self.directory / "d.intent").write_text(edited(field, (invoiced[0], invoiced[1] + invoiced[0])))
        code, error = intent("status")
        self.assertEqual(code, 1)
        self.assertIn("belongs to a different specification. To let it follow this one, use `intent adopt`", error)
        code, error = intent("adopt", "--give", "Order.priority=0", "--give", "Order.gift=maybe")
        self.assertEqual((code, error), (1, "Error: --give Order.gift must be bool, not maybe\n"))
        code, error = intent("adopt", "--give", "Order.priority=0")
        self.assertEqual(code, 1)
        self.assertIn("\n- Order.gift is new and can't be empty: --give Order.gift=...\n", error)
        give = "adopt", "--give", "Order.priority=0", "--give", "Order.gift=false"
        found = {"revision": 8, "objectives_not_met": ["recall_orders", "all_gifts"]}
        self.assertEqual(intent(*give), (0, {"adopted": True, **found}))
        self.assertEqual(intent(*give), (0, {"adopted": False, **found}))
        self.assertEqual(intent("status")[1]["state"]["Order"]["E"]["gift"], False)

    def test_an_assistant_still_sees_the_history_of_a_record(self):
        self.finished()
        field = "    tracking: str?\n", "    tracking: str?\n    priority: int\n"
        new = self.changed("intent.db", field, give={"Order.priority": 1})
        database = str(self.directory / "intent.db")
        assistant = Assistant(edited(field), new.domain, self.seed, {"--db": database}, 1000)
        latest = assistant.history(new)["changes"][0]
        self.assertEqual((latest["changes"], latest["bindings"]["give"]), ([], {"Order.priority": 1}))
        about = assistant.history(new, "E")["changes"]
        self.assertEqual([event["capability"] for event in about], ["intent adopt", "receive"])
        self.assertEqual([change["id"] for change in about[0]["changes"]], ["E"])
        self.assertEqual([e["capability"] for e in assistant.history(new, "north")["changes"]], ["reserve"])


if __name__ == "__main__":
    unittest.main()
