import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from intent_runtime.language import DomainError, Rejected, evaluate, expression, parse
from intent_runtime.runtime import (
    Action,
    Conflict,
    Journal,
    NoPlan,
    SearchLimit,
    achieved,
    evaluations,
    plan,
    run,
    transition,
    validate_state,
)

ROOT = Path(__file__).resolve().parent.parent


def load(name="fulfilment"):
    source = (ROOT / "examples" / f"{name}.intent").read_text()
    seed = json.loads((ROOT / "examples" / f"{name}.seed.json").read_text())
    return source, parse(source), seed


def action(cap, **bindings):
    return Action(cap, tuple(bindings.items()))


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.source, self.domain, self.seed = load()

    def test_planner_avoids_greedy_dead_end(self):
        original = copy.deepcopy(self.seed)
        proposed = plan(self.domain, self.seed, "fulfil_orders")
        self.assertEqual(len(proposed.actions), 6)
        self.assertIn(action("reserve", order="A-small", stock="south"), proposed.actions)
        self.assertIn(action("reserve", order="B-large", stock="north"), proposed.actions)
        self.assertEqual(original, self.seed)
        state = self.seed
        for step in proposed.actions:
            state, _ = transition(self.domain, state, step)
            validate_state(self.domain, state)
        self.assertTrue(achieved(self.domain, state, "fulfil_orders"))
        self.assertEqual(state["Order"]["C-unpaid"]["status"], "pending")
        self.assertTrue(all(evaluations(self.domain, state).values()))
        self.assertEqual(plan(self.domain, state, "fulfil_orders").actions, ())

    def test_legal_but_bad_decision_is_unsatisfiable(self):
        bad_state, _ = transition(self.domain, self.seed, action("reserve", order="A-small", stock="north"))
        with self.assertRaises(NoPlan):
            plan(self.domain, bad_state, "fulfil_orders")

    def test_alternative_objective_requires_no_runtime_changes(self):
        proposed = plan(self.domain, self.seed, "reserve_orders")
        self.assertEqual(len(proposed.actions), 2)
        self.assertTrue(all(a.capability == "reserve" for a in proposed.actions))

    def test_illegal_actions_never_mutate_input(self):
        original = copy.deepcopy(self.seed)
        for invalid in [
            action("ship", order="A-small"),
            action("reserve", order="C-unpaid", stock="south"),
            action("reserve", order="B-large", stock="south"),
        ]:
            with self.assertRaises(Rejected):
                transition(self.domain, self.seed, invalid)
            self.assertEqual(original, self.seed)

    def test_invariant_independently_blocks_bad_capability(self):
        # The capability no longer decrements stock; invariant rejects it.
        source = self.source.replace("    set stock.available -= order.quantity\n", "")
        domain = parse(source)
        with self.assertRaisesRegex(Rejected, "inventory_conservation"):
            transition(domain, self.seed, action("reserve", order="A-small", stock="south"))
        with self.assertRaises(NoPlan):
            plan(domain, self.seed, "fulfil_orders")

    def test_falsified_seed_rejected(self):
        self.seed["Stock"]["north"]["available"] = -1
        with self.assertRaisesRegex(Rejected, "nonnegative_stock"):
            validate_state(self.domain, self.seed)

    def test_search_limit_is_not_impossibility(self):
        with self.assertRaises(SearchLimit):
            plan(self.domain, self.seed, "fulfil_orders", max_states=1)

    def test_parser_resolves_unknown_bindings_and_disallows_code_execution(self):
        for replaced in ["other.paid", "__import__('os').system('echo no')", "order.missing"]:
            with self.assertRaises(DomainError):
                parse(self.source.replace("requires order.paid", "requires " + replaced))

    def test_journal_restart_resumes_and_idempotent_objective(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "app.db"
            with Journal(db, self.source, self.domain, self.seed) as journal:
                first = plan(self.domain, self.seed, "fulfil_orders").actions[0]
                journal.commit(first, 0)
            with Journal(db, self.source, self.domain, self.seed) as journal:
                self.assertEqual(len(run(journal, "fulfil_orders")), 5)
                self.assertEqual(run(journal, "fulfil_orders"), [])
                self.assertEqual(journal.snapshot()[0], 6)
                self.assertEqual(len(journal.events()), 6)

    def test_stale_revision_and_failed_transition_have_no_events(self):
        with Journal(":memory:", self.source, self.domain, self.seed) as journal:
            journal.commit(action("reserve", order="A-small", stock="south"), 0)
            with self.assertRaises(Conflict):
                journal.commit(action("reserve", order="B-large", stock="north"), 0)
            with self.assertRaises(Rejected):
                journal.commit(action("ship", order="A-small"), 1)
            self.assertEqual(journal.snapshot()[0], 1)
            self.assertEqual(len(journal.events()), 1)

    def test_changed_spec_cannot_reuse_old_database(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "app.db"
            with Journal(db, self.source, self.domain, self.seed):
                pass
            with self.assertRaisesRegex(DomainError, "different specification"):
                Journal(db, self.source + "\n# different", self.domain, self.seed)

    def test_implies_call_form_matches_infix_form(self):
        call = self.source.replace(
            "order.paid implies order.status == shipped", "implies(order.paid, order.status == shipped)"
        )
        self.assertNotEqual(call, self.source)
        domain = parse(call)
        self.assertEqual(len(plan(domain, self.seed, "fulfil_orders").actions), 6)

    def test_dangling_reference_is_rejected_not_a_crash(self):
        domain = parse(self.source.replace("set order.stock = stock.id", "set order.stock = order.sku"))
        with self.assertRaisesRegex(Rejected, "missing referenced entity"):
            transition(domain, self.seed, action("reserve", order="A-small", stock="south"))
        with self.assertRaises(NoPlan):
            plan(domain, self.seed, "fulfil_orders")

    def test_journal_closes_connection_when_setup_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "bad.db"
            db.write_text("not a database")
            with self.assertRaises(sqlite3.DatabaseError):
                Journal(db, self.source, self.domain, self.seed)

    def test_equality_is_strictly_typed_and_comparisons_chain(self):
        state = self.seed
        order = {"order": ("Order", "A-small")}  # quantity 2, status pending, stock null

        def value(source, scope=order):
            return evaluate(expression(source), self.domain, state, scope)

        self.assertFalse(value("1 == true"))
        self.assertTrue(value("1 != true"))
        self.assertTrue(value("null == null"))
        self.assertFalse(value("order.stock == 0"))
        self.assertTrue(value("order.status == pending"))
        self.assertTrue(value("order.status == 'pending'"))
        self.assertTrue(value("0 < order.quantity <= 2"))
        self.assertFalse(value("0 < order.quantity < 2"))
        # Chains short-circuit: the type error on the right is never reached.
        self.assertFalse(value("order.quantity > 5 > order.stock"))
        with self.assertRaises(DomainError):
            value("order.quantity > order.stock")

    def test_quantifiers_over_no_records(self):
        empty = {**self.seed, "Order": {}}
        results = [
            evaluate(expression(source), self.domain, empty)
            for source in (
                "forall(o in Order, false)",
                "exists(o in Order, true)",
                "sum_where(o in Order, o.quantity, true)",
            )
        ]
        self.assertEqual(results, [True, False, 0])

    def test_aliased_parameters_cannot_write_same_field(self):
        source = "\n".join(
            [
                "domain transfers",
                "entity Account:",
                "    balance: int",
                "capability transfer(source: Account, target: Account):",
                "    requires source.balance > 0",
                "    set source.balance -= 1",
                "    set target.balance += 1",
                "    emits Transferred",
            ]
        )
        domain = parse(source)
        seed = {"Account": {"a": {"balance": 1}, "b": {"balance": 0}}}
        with self.assertRaisesRegex(Rejected, "aliased effects"):
            transition(domain, seed, action("transfer", source="a", target="a"))
        moved, _ = transition(domain, seed, action("transfer", source="a", target="b"))
        self.assertEqual(moved["Account"], {"a": {"balance": 0}, "b": {"balance": 1}})

    # Static checking (SPEC §5). TYPED is a small domain with nullable fields and two enums.
    TYPED = "\n".join(
        [
            "domain typed",
            "entity Task:",
            "    state: enum(open, done)",
            "    priority: int?",
            "    owner: ref(Person)?",
            "entity Person:",
            "    mood: enum(happy, sad)",
            "    handle: str",
            "",
        ]
    )

    def assertRejectsSpec(self, body, message):
        with self.assertRaisesRegex(DomainError, message):
            parse(self.TYPED + body)

    def test_enum_constants_are_scoped_to_their_enum(self):
        parse(self.TYPED + "invariant ok:\n    forall t in Task:\n        t.state != done or true\n")
        self.assertRejectsSpec(
            "invariant x:\n    forall t in Task:\n        t.state != happy\n",
            "Cannot compare enum\\(open, done\\) with constant happy",
        )
        self.assertRejectsSpec(
            "invariant x:\n    forall t in Task:\n        t.state != 'open'\n",
            "Cannot compare enum\\(open, done\\) with str",
        )
        self.assertRejectsSpec(
            "capability c(t: Task):\n    set t.state = happy\n    emits E\n", "Cannot assign constant happy to t.state"
        )

    def test_expressions_are_statically_typed(self):
        for body, message in [
            ("invariant x:\n    forall t in Task:\n        t.priority\n", "Expected bool, got int\\?"),
            ("invariant x:\n    forall t in Task:\n        t.priority == true\n", "Cannot compare int\\? with bool"),
            ("invariant x:\n    forall p in Person:\n        p.handle != null\n", "Cannot compare str with null"),
            ("invariant x:\n    forall p in Person:\n        p.handle + 1 > 0\n", "Expected int, got str"),
            (
                "capability c(t: Task, u: Task):\n    set t.owner = u.id\n    emits E\n",
                "Cannot assign ref\\(Task\\) to t.owner",
            ),
        ]:
            with self.subTest(body=body):
                self.assertRejectsSpec(body, message)

    def test_nullable_fields_require_a_guard(self):
        self.assertRejectsSpec(
            "invariant x:\n    forall t in Task:\n        t.priority > 0\n", "t.priority may be null; guard it"
        )
        self.assertRejectsSpec(
            "capability bump(t: Task):\n    set t.priority += 1\n    emits E\n",
            "guard it with requires t.priority != null",
        )
        for guarded in [
            "t.priority != null and t.priority > 0",
            "t.priority == null or t.priority > 0",
            "t.priority != null implies t.priority > 0",
            "not (t.priority == null) and t.priority > 0",
        ]:
            with self.subTest(guarded=guarded):
                parse(self.TYPED + f"invariant x:\n    forall t in Task:\n        {guarded}\n")
        parse(self.TYPED + "invariant x:\n    sum_where(t in Task, t.priority, t.priority != null) >= 0\n")
        domain = parse(
            self.TYPED + "capability bump(t: Task):\n    requires t.priority != null\n"
            "    set t.priority += 1\n    emits Bumped\n"
        )
        seed = {
            "Task": {
                "t1": {"state": "open", "priority": None, "owner": None},
                "t2": {"state": "open", "priority": 1, "owner": None},
            },
            "Person": {},
        }
        with self.assertRaises(Rejected):
            transition(domain, seed, action("bump", t="t1"))
        bumped, _ = transition(domain, seed, action("bump", t="t2"))
        self.assertEqual(bumped["Task"]["t2"]["priority"], 2)

    def test_unreferenceable_names_are_rejected(self):
        for body, message in [
            ("entity X:\n    s: enum(True, a)\n", "Enum value True is a Python keyword"),
            ("entity X:\n    s: enum(not, a)\n", "Enum value not is a Python keyword"),
            ("entity X:\n    s: enum(null, a)\n", "Enum value null is reserved"),
            ("entity X:\n    _s: int\n", "Field _s cannot start with an underscore"),
            ("entity X:\n    class: int\n", "Field class is a Python keyword"),
            ("entity X:\n    id: str\n", "Field id is implicit"),
            ("capability c(if: Task):\n    set if.priority = 1\n    emits E\n", "Parameter if is a Python keyword"),
            ("capability c():\n    set t.priority = 1\n    emits E\n", "needs at least one parameter"),
        ]:
            with self.subTest(body=body):
                self.assertRejectsSpec(body, message)

    def test_errors_report_the_offending_line(self):
        for old, new in [
            (
                "        stock.capacity >= 0 and stock.available >= 0",
                "        stock.capacity >= 0 and stock.available >= nope",
            ),
            ("    set order.stock = stock.id", "    set order.stock = order.quantity"),
            ("    stock: ref(Stock)?", "    stock: ref(Stok)?"),
            ("    requires stock.sku == order.sku", "    requires stock.sku == order.paid"),
        ]:
            source = self.source.replace(old, new)
            self.assertNotEqual(source, self.source)
            line = source.splitlines().index(new) + 1
            with self.subTest(new=new), self.assertRaisesRegex(DomainError, f"^Line {line}: "):
                parse(source)

    def test_whitespace_in_headers_is_flexible(self):
        domain = parse(
            self.TYPED
            + "\n".join(
                [
                    "capability  assign ( t :Task ,p: Person ) :",
                    "    requires   t.state == open",
                    "    set t . owner  =  p.id",
                    "    emits   Assigned",
                    "invariant   owned :",
                    "    forall  t  in  Task :",
                    "        t.state == done implies t.owner != null",
                    "entity  Note :",
                    "    about :  ref( Task ) ?",
                    "    kind: enum( memo , todo )",
                    "",
                ]
            )
        )
        self.assertEqual(domain.capabilities["assign"].parameters, {"t": "Task", "p": "Person"})
        self.assertEqual(domain.entities["Note"]["about"].nullable, True)
        self.assertEqual(domain.entities["Note"]["kind"].values, ("memo", "todo"))

    def test_unrelated_domain_uses_same_runtime(self):
        source, domain, seed = load("publishing")
        with Journal(":memory:", source, domain, seed) as journal:
            self.assertEqual([a.capability for a in run(journal, "publish_approved")], ["review", "publish"])
            _, state = journal.snapshot()
            self.assertEqual(state["Article"]["a1"]["status"], "published")
            self.assertEqual(state["Article"]["a2"]["status"], "draft")
            self.assertEqual(evaluations(domain, state), {"no_unapproved_publications": True})


if __name__ == "__main__":
    unittest.main()
