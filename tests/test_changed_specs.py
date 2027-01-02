"""What protects a database whose spec has changed (docs/design-changing-the-spec.md)."""

import hashlib
import unittest

from intent_runtime.language import DomainError
from intent_runtime.runtime import Goal, run
from tests.test_cleanups import CLEANABLE, CleanUpCase
from tests.test_inputs import PAY, RECEIVE
from tests.test_runtime import action

INPUT_RENAMED = "input receive(", "input order_in("
CLEANUP_RENAMED = "cleanup close(", "cleanup archive("
NO_CLEANUPS = CLEANABLE[CLEANABLE.index("cleanup file_invoice(") :], ""
NEW_FIELD = "    tracking: str?\n", "    tracking: str?\n    note: str?\n"
SOURCE = CLEANABLE[CLEANABLE.index("input receive(") : CLEANABLE.index("input pay(")]
PARAMETER_RENAMED = SOURCE, SOURCE.replace("order: Order", "o: Order").replace("order.", "o.")


class ChangedSpecTests(CleanUpCase):
    def changed(self, journal, name, *replacements):
        """Another journal on the same database, which now belongs to a changed spec."""
        source = CLEANABLE
        for before, after in replacements:
            self.assertEqual(source.count(before), 1, before)
            source = source.replace(before, after)
        digest = hashlib.sha256(source.encode()).hexdigest()
        journal.connection.execute("UPDATE runtime_state SET spec_hash = ?", (digest,))
        return self.open(name, source)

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
                    journal = self.changed(old, db, *changes)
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
        new = self.changed(old, "intent.db", CLEANUP_RENAMED)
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
        self.assertEqual(new.snapshot(), (revision, before))
        self.assertEqual(len(run(new, Goal("ship_order", (("order", "E"),)))), 3)

    def test_a_run_stops_if_the_spec_changes_between_two_steps(self):
        journal = self.finished()
        journal.take_in("pay", {"payment": "Q", "order": "E"}, {"payment.amount": 1})
        done = []

        def execute(step, revision):
            done.append(step.capability)
            revision = journal.commit(step, revision)
            self.changed(journal, "intent.db", CLEANUP_RENAMED)
            return revision

        with self.assertRaisesRegex(DomainError, "follows another spec"):
            run(journal, "fulfil_orders", execute=execute)
        self.assertEqual(done, ["reserve", "pack"])  # the second is tried, but not recorded
        self.assertEqual(journal.events()[-1]["capability"], "reserve")


if __name__ == "__main__":
    unittest.main()
