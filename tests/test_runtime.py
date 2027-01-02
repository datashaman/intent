import ast
import copy
import importlib.util
import io
import itertools
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import tokenize
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime.effects import RECORD_ONLY, run_with_handlers
from intent_runtime.independence import Independence
from intent_runtime.language import DomainError, Rejected, evaluate, expression, parse, without_comment
from intent_runtime.runtime import (
    SOLVERS,
    Action,
    Conflict,
    DeadEnd,
    Goal,
    Journal,
    NoPlan,
    SearchLimit,
    achieved,
    actions,
    analyse,
    condition,
    evaluations,
    fill_order,
    plan,
    run,
    transition,
    validate_state,
)
from intent_runtime.solver import finished_state

ROOT = Path(__file__).resolve().parent.parent


def load(name="fulfilment"):
    source = (ROOT / "examples" / f"{name}.intent").read_text()
    seed = json.loads((ROOT / "examples" / f"{name}.seed.json").read_text())
    return source, parse(source), seed


SHIP_ORDER = """
objective ship_order(order: Order):
    ensure order.status == shipped
"""


def action(cap, **bindings):
    return Action(cap, tuple(bindings.items()))


def random_roster(rng):
    """Four shifts over two days for three workers; about half of these are impossible."""
    workers = {f"w{i}": {"senior": rng.random() < 0.5, "max_shifts": rng.randint(1, 2)} for i in range(3)}
    shifts = {
        f"d{day}-{period}": {"day": day, "period": period, "needs_senior": rng.random() < 0.5, "worker": None}
        for day in (1, 2)
        for period in ("morning", "night")
    }
    leave = {"l": {"worker": rng.choice(list(workers)), "day": rng.randint(1, 2)}}
    return {"Worker": workers, "Shift": shifts, "Leave": leave}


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

    def test_any_line_can_end_with_a_comment(self):
        def contents(source):
            return json.dumps(vars(parse(source)), default=lambda x: ast.dump(x) if isinstance(x, ast.AST) else vars(x))

        for path in [*ROOT.glob("examples/**/*.intent"), *ROOT.glob("release/*.intent")]:
            lines = path.read_text().splitlines()
            for comment in ('  # isn\'t "this" ( implies nice?:', "#", " #\ttab"):
                with self.subTest(path=path.name, comment=comment):
                    # Lines that are blank or only a comment stay as they are.
                    noted = [f"{line}{comment}" if line.split("#")[0].strip() else line for line in lines]
                    self.assertEqual(contents("\n".join(noted)), contents("\n".join(lines)))

    def test_a_hash_in_a_string_is_not_a_comment(self):
        for literal, value in [("'#1'", "#1"), ('"it\'s #1"', "it's #1"), (r"'\'#1'", "'#1"), ('"""a"#1"""', 'a"#1')]:
            source = (
                self.source + f"\nevaluation hash:\n    exists order in Order:\n        order.sku == {literal} # '\n"
            )
            with self.subTest(literal=literal):
                domain, state = parse(source), copy.deepcopy(self.seed)
                self.assertFalse(evaluate(domain.evaluations["hash"], domain, state))
                next(iter(state["Order"].values()))["sku"] = value
                self.assertTrue(evaluate(domain.evaluations["hash"], domain, state))

        # Strings have to end where Python says they do, since expressions are read by Python's own parser.
        rng, compared = random.Random(0), 0
        for _ in range(5000):
            line = "x" + "".join(rng.choices(["'", '"', "#", "\\", " ", "y", "'''", '"""'], k=rng.randrange(12)))
            try:
                tokens = list(tokenize.generate_tokens(io.StringIO(line).readline))
            except (tokenize.TokenError, SyntaxError):
                continue
            if any(token.type == tokenize.ERRORTOKEN and token.string in "'\"" for token in tokens):
                continue  # before Python 3.12, a string that never ends is not an exception
            start = next((token.start[1] for token in tokens if token.type == tokenize.COMMENT), None)
            self.assertEqual(without_comment(line), line[:start])
            compared += 1
        self.assertGreater(compared, 1000)

    def test_mistakes_next_to_comments_are_reported(self):
        for old, new, message in [
            ("    paid: bool", "    paid: # bool", "Unknown field type"),
            ("    paid: bool", "    paid: bool 'x # y", "Unknown field type"),
            ("    paid: bool", "    paid: bool\t# tab", "use spaces, not tabs"),
            ("    requires order.paid", "    requires # order.paid", "Invalid capability clause: requires$"),
            ("    requires order.paid", "    requires order.sku == 'x # y", "Invalid expression"),
        ]:
            source = self.source.replace(old, new, 1)
            self.assertNotEqual(source, self.source)
            line = source.splitlines().index(new) + 1
            with self.subTest(new=new), self.assertRaisesRegex(DomainError, f"^Line {line}: .*{message}"):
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


class AnalysisTests(unittest.TestCase):
    def test_greedy_trap_is_constrained(self):
        _, domain, seed = load()
        original = copy.deepcopy(seed)
        analysis = analyse(domain, seed, "fulfil_orders")
        self.assertEqual(analysis.classification, "constrained")
        self.assertEqual(analysis.dead_ends, (DeadEnd((), action("reserve", order="A-small", stock="north")),))
        self.assertEqual(analysis.plan, plan(domain, seed, "fulfil_orders", reduce=False).actions)
        self.assertGreater(analysis.decision_points, 0)
        self.assertEqual(original, seed)

    def test_every_reported_dead_end_is_real(self):
        # An unrelated order that can be reserved first puts the trap behind a non-empty prefix too.
        _, domain, seed = load()
        seed["Stock"]["east"] = {"sku": "GADGET", "capacity": 1, "available": 1}
        seed["Order"]["A0-gadget"] = {"sku": "GADGET", "quantity": 1, "paid": True, "status": "pending", "stock": None}
        analysis = analyse(domain, seed, "fulfil_orders")
        self.assertEqual(analysis.classification, "constrained")
        self.assertTrue(any(dead.after for dead in analysis.dead_ends))
        for dead in analysis.dead_ends:
            with self.subTest(dead=dead):
                state = seed
                for step in dead.after:
                    state, _ = transition(domain, state, step)
                plan(domain, state, "fulfil_orders")  # still reachable before the dead-end action
                state, _ = transition(domain, state, dead.action)
                with self.assertRaises(NoPlan):
                    plan(domain, state, "fulfil_orders")

    def test_linear_workflow_is_forced(self):
        _, domain, seed = load("publishing")
        analysis = analyse(domain, seed, "publish_approved")
        self.assertEqual(analysis.classification, "forced")
        self.assertEqual([str(a) for a in analysis.plan], ["review(article=a1)", "publish(article=a1)"])
        self.assertEqual((analysis.decision_points, analysis.dead_ends), (0, ()))
        self.assertIn("script", analysis.summary)

    def test_independent_work_is_free(self):
        _, domain, seed = load("publishing")
        seed["Article"]["a2"]["approved"] = True
        analysis = analyse(domain, seed, "publish_approved")
        self.assertEqual(analysis.classification, "free")
        self.assertEqual(analysis.dead_ends, ())
        self.assertGreater(analysis.decision_points, 0)
        self.assertEqual(len(analysis.plan), 4)

    def test_achieved_and_unsatisfiable(self):
        _, domain, seed = load()
        done = seed
        for step in plan(domain, seed, "fulfil_orders").actions:
            done, _ = transition(domain, done, step)
        achieved_analysis = analyse(domain, done, "fulfil_orders")
        self.assertEqual((achieved_analysis.classification, achieved_analysis.plan), ("achieved", ()))
        trapped, _ = transition(domain, seed, action("reserve", order="A-small", stock="north"))
        stuck = analyse(domain, trapped, "fulfil_orders")
        self.assertEqual((stuck.classification, stuck.live_states, stuck.plan), ("unsatisfiable", 0, ()))

    def test_incomplete_exploration_is_an_error_not_a_verdict(self):
        _, domain, seed = load()
        with self.assertRaises(SearchLimit):
            analyse(domain, seed, "fulfil_orders", max_states=5)
        with self.assertRaisesRegex(DomainError, "Unknown objective"):
            analyse(domain, seed, "nope")


class CommandLineTests(unittest.TestCase):
    def intent(self, *args, cwd):
        return subprocess.run(
            [sys.executable, "-m", "intent_runtime", *map(str, args)],
            cwd=cwd,
            env={"PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
        )

    def test_check_validates_specs_and_sibling_seeds_without_a_database(self):
        with tempfile.TemporaryDirectory() as directory:
            result = self.intent("check", *sorted((ROOT / "examples").glob("*.intent")), cwd=directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual([c["domain"] for c in report["checked"]], ["fulfilment", "publishing", "rostering"])
            self.assertTrue(all(c["seed"].endswith(".seed.json") for c in report["checked"]))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_check_reports_each_failure_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "broken.intent"
            broken.write_text(load()[0].replace("requires order.paid", "requires order.quantity"))
            lone = Path(directory) / "lone.intent"
            lone.write_text((ROOT / "examples" / "publishing.intent").read_text())
            result = self.intent("check", broken, lone, cwd=directory)
            self.assertEqual(result.returncode, 1)
            report = json.loads(result.stdout)
            self.assertEqual([c["spec"] for c in report["checked"]], [str(lone)])
            self.assertIsNone(report["checked"][0]["seed"])
            self.assertIn("Line 15: Expected bool, got int", report["failed"][0]["error"])
            self.assertIn("broken.intent", result.stderr)

    def test_check_validates_an_explicit_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            seed = load()[2]
            seed["Stock"]["north"]["available"] = -1
            bad_seed = Path(directory) / "bad.json"
            bad_seed.write_text(json.dumps(seed))
            result = self.intent("--seed", bad_seed, "check", ROOT / "examples" / "fulfilment.intent", cwd=directory)
            self.assertEqual(result.returncode, 1)
            self.assertIn("nonnegative_stock", result.stderr)

    def test_seed_defaults_to_the_spec_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = ROOT / "examples" / "publishing.intent"
            result = self.intent("--spec", spec, "--db", Path(directory) / "p.db", "run", "publish_approved", cwd=ROOT)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["achieved"])

    def test_version(self):
        from intent_runtime import __version__

        result = self.intent("--version", cwd=ROOT)
        self.assertEqual(result.stdout.strip(), f"intent {__version__}")


class RosteringTests(unittest.TestCase):
    def setUp(self):
        _, self.domain, self.seed = load("rostering")

    def test_planner_fills_the_roster_within_every_rule(self):
        state = self.seed
        for step in plan(self.domain, self.seed, "roster_filled").actions:
            state, _ = transition(self.domain, state, step)  # invariants are checked on every step
        self.assertTrue(achieved(self.domain, state, "roster_filled"))
        self.assertEqual(evaluations(self.domain, state), {"everyone_works": True})
        workers = state["Worker"]
        for shift in state["Shift"].values():
            if shift["needs_senior"]:
                self.assertTrue(workers[shift["worker"]]["senior"])
        self.assertNotEqual(state["Shift"]["d2-morning"]["worker"], "cy")  # on leave

    def test_first_legal_action_executor_gets_stuck(self):
        state, taken = self.seed, 0
        while not achieved(self.domain, state, "roster_filled"):
            for candidate in actions(self.domain, state):
                try:
                    state, _ = transition(self.domain, state, candidate)
                except Rejected:
                    continue
                taken += 1
                break
            else:
                break
        self.assertEqual(taken, 5)
        self.assertIsNone(state["Shift"]["d3-night"]["worker"])  # both seniors are at their contract limit

    def test_rostering_is_constrained_but_no_first_move_is_fatal(self):
        analysis = analyse(self.domain, self.seed, "roster_filled")
        self.assertEqual(analysis.classification, "constrained")
        self.assertTrue(analysis.dead_ends)
        self.assertTrue(all(dead.after for dead in analysis.dead_ends))


class ReducedSearchTests(unittest.TestCase):
    """SPEC 9.1.1: the fill-domain shortcut may change speed, never answers."""

    SLOTS = """domain slots
entity Slot:
    value: int?
entity Filler:
    size: int
capability fill(slot: Slot, filler: Filler):
    requires slot.value == null
    set slot.value = filler.size
    emits Filled
objective filled:
    ensure forall slot in Slot:
        slot.value != null
"""

    def test_only_fill_domains_are_reduced(self):
        self.assertEqual(
            fill_order(load("rostering")[1], "roster_filled"), {("Shift", "worker"): [("assign", "shift")]}
        )
        self.assertIsNone(fill_order(load()[1], "fulfil_orders"))
        self.assertIsNone(fill_order(load("publishing")[1], "publish_approved"))
        self.assertIsNotNone(fill_order(parse(self.SLOTS), "filled"))
        unfill = "capability clear(slot: Slot):\n    set slot.value = null\n    emits Cleared\n"
        for source in [
            self.SLOTS.replace("    requires slot.value == null\n", ""),  # may overwrite
            self.SLOTS.replace("size: int", "size: int?"),  # may write null
            self.SLOTS.replace("slot.value != null", "slot.value != null and slot.value > 1"),  # asks for more
            self.SLOTS + unfill,
        ]:
            with self.subTest(source=source):
                self.assertIsNone(fill_order(parse(source), "filled"))

    def test_shifts_are_filled_in_order(self):
        _, domain, seed = load("rostering")
        found = plan(domain, seed, "roster_filled")
        self.assertEqual((found.method, found.states_examined), ("fill-order", 12))
        filled = [dict(a.bindings) for a in found.actions]
        self.assertEqual([f["shift"] for f in filled], sorted(seed["Shift"]))
        self.assertEqual([f["worker"] for f in filled[:3]], ["ana", "ben", "dee"])

    def test_reduction_examines_far_fewer_states(self):
        _, domain, seed = load("rostering")
        reduced = plan(domain, seed, "roster_filled")
        full = plan(domain, seed, "roster_filled", reduce=False)
        self.assertEqual((reduced.method, full.method), ("fill-order", "full"))
        self.assertEqual(len(reduced.actions), len(full.actions))
        self.assertLess(reduced.states_examined * 10, full.states_examined)

    def test_falls_back_when_the_fixed_order_misses_a_plan(self):
        # Slot "a" sorts first but may only be filled last, so the fixed order cannot find a plan.
        domain = parse(
            self.SLOTS
            + "invariant a_goes_last:\n    forall slot in Slot:\n"
            + "        slot.id == 'a' and slot.value != null implies forall(o in Slot, o.value != null)\n"
        )
        seed = {"Slot": {name: {"value": None} for name in "abc"}, "Filler": {"x": {"size": 1}}}
        found = plan(domain, seed, "filled")
        self.assertEqual(found.method, "independence")
        self.assertEqual([dict(a.bindings)["slot"] for a in found.actions], ["b", "c", "a"])

    def test_agrees_with_full_search_on_random_rosters(self):
        _, domain, _ = load("rostering")
        rng, outcomes = random.Random(0), set()
        for case in range(25):
            state = random_roster(rng)
            with self.subTest(case=case):
                lengths, examined = [], []
                for reduce in (True, False):
                    try:
                        found = plan(domain, state, "roster_filled", reduce=reduce)
                    except NoPlan:
                        lengths.append(None)
                        continue
                    steps = found.actions
                    examined.append(found.states_examined)
                    result = state
                    for step in steps:
                        result, _ = transition(domain, result, step)
                    self.assertTrue(achieved(domain, result, "roster_filled"))
                    lengths.append(len(steps))
                self.assertEqual(*lengths)
                if examined:
                    self.assertLessEqual(*examined)
                outcomes.add(lengths[0])
        self.assertEqual(outcomes, {None, 4})  # the sample covers both possible and impossible rosters

    def test_excluded_actions_are_planned_around(self):
        _, domain, _ = load("rostering")
        rng, outcomes, methods = random.Random(1), set(), set()
        for case in range(25):
            state = random_roster(rng)
            exclude = {a for a in actions(domain, state) if rng.random() < 0.3}
            with self.subTest(case=case):
                lengths = []
                for reduce in (True, False):
                    try:
                        found = plan(domain, state, "roster_filled", reduce=reduce, exclude=exclude)
                    except NoPlan:
                        lengths.append(None)
                        continue
                    self.assertFalse(exclude & set(found.actions))
                    lengths.append(len(found.actions))
                    methods.add(found.method)
                self.assertEqual(*lengths)
                outcomes.add(lengths[0])
        self.assertEqual((outcomes, methods), ({None, 4}, {"fill-order", "full"}))


@unittest.skipUnless(importlib.util.find_spec("clingo"), "clingo is not installed")
class SolverTests(unittest.TestCase):
    """SPEC 9.1.2. "No plan" from clingo cannot be replayed, so its translation is tested against evaluate()."""

    MIXED = """domain mixed
entity Item:
    n: int
    m: int?
    b: bool
    e: enum(red, blue)
    t: str
    r: ref(Item)?
entity Slot:
    value: int?
    who: ref(Item)?
capability size(s: Slot, i: Item):
    requires s.value == null
    set s.value = i.n * 2 - 3
    emits Sized
capability assign(s: Slot, i: Item):
    requires s.who == null
    requires i.b or s.id == 'a'
    set s.who = i.id
    emits Assigned
objective done:
    ensure forall(s in Slot, s.value != null) and forall(s in Slot, s.who != null)
"""
    INVARIANTS = [
        "forall(s in Slot, implies(s.value != null, s.value > 0))",
        "sum_where(s in Slot, s.value, s.value != null) == 2",
        "sum_where(s in Slot, s.value, s.value != null and s.value < 0) < -1",
        "sum_where(i in Item, i.n, sum_where(s in Slot, 1, s.who == i.id) == 1) >= 2",
        "sum_where(s in Slot, sum_where(i in Item, i.n * i.n, i.id == s.who), true) <= 4",
        "0 <= sum_where(s in Slot, 1, s.who == 'i') < 2",
        "exists(s in Slot, exists(i in Item, s.who == i.id and i.e == blue))",
        "forall(s in Slot, exists(i in Item, s.who == i.id and (i.t == 'q\"\u00e9' or not i.b)))",
        "forall(s in Slot, forall(o in Slot, s.id == o.id or s.who != o.who))",
        "forall(i in Item, (i.n > 0) == exists(s in Slot, s.who == i.id))",
        "forall(i in Item, i.r == null or exists(s in Slot, s.who == i.r))",
        "forall(i in Item, implies(i.m != null and i.m > 0, not exists(s in Slot, s.who == i.id)))",
        "exists(i in Item, i.m == null) or sum_where(i in Item, -i.m, i.m != null) > 0",
        "exists(s in Slot, s.id == 'a' and s.who == 'j') != true",
    ]

    def test_translation_agrees_with_evaluate(self):
        rng, seen = random.Random(0), set()
        for invariant in self.INVARIANTS:
            domain = parse(self.MIXED + f"invariant i:\n    {invariant}\n")
            fillers = fill_order(domain, "done")
            for case in range(12):
                items = {
                    key: {
                        "n": rng.randint(-1, 3),
                        "m": rng.choice([None, -2, 2]),
                        "b": rng.random() < 0.7,
                        "e": rng.choice(["red", "blue"]),
                        "t": rng.choice(["i", 'q"\u00e9']),
                        "r": rng.choice([None, "i"]),
                    }
                    for key in ("i", "j")
                }
                slots = {key: {"value": None, "who": rng.choice([None, "i"])} for key in "ab"[: rng.randint(0, 2)]}
                state = {"Item": items, "Slot": slots}
                # Brute force: every way of filling the slots that the preconditions allow.
                choices = [
                    itertools.product(
                        {item["n"] * 2 - 3 for item in items.values()},
                        [slot["who"]] if slot["who"] else [i for i in items if items[i]["b"] or name == "a"],
                    )
                    for name, slot in slots.items()
                ]
                finished = (
                    {"Item": items, "Slot": {s: {"value": v, "who": w} for s, (v, w) in zip(slots, c, strict=True)}}
                    for c in itertools.product(*choices)
                )
                expected = any(evaluate(domain.invariants["i"], domain, f) for f in finished)
                with self.subTest(invariant=invariant, case=case):
                    self.assertEqual(finished_state(domain, state, fillers, 10) is not None, expected)
                seen.add((invariant, expected))
        self.assertGreater(len(seen), 1.5 * len(self.INVARIANTS))  # most invariants saw both answers

    def test_agrees_with_builtin_planner_on_random_rosters(self):
        _, domain, _ = load("rostering")
        rng, outcomes = random.Random(1), set()
        for case in range(40):
            state = random_roster(rng)
            lengths = []
            for solver in SOLVERS:
                try:
                    lengths.append(len(plan(domain, state, "roster_filled", solver=solver).actions))
                except NoPlan:
                    lengths.append(None)
            with self.subTest(case=case):
                self.assertEqual(*lengths)
            outcomes.add(lengths[0])
        self.assertEqual(outcomes, {None, 4})

    def test_exclusions_use_the_builtin_planner(self):
        _, domain, seed = load("rostering")
        first = plan(domain, seed, "roster_filled", solver="clingo").actions[0]
        found = plan(domain, seed, "roster_filled", solver="clingo", exclude={first})
        self.assertEqual(found.method, "fill-order")
        self.assertNotIn(first, found.actions)

    def test_settles_an_impossible_roster_the_builtin_planner_cannot(self):
        _, domain, seed = load("rostering")
        found = plan(domain, seed, "roster_filled", solver="clingo")
        self.assertEqual((found.method, len(found.actions)), ("clingo", 6))
        workers = {f"w{i}": {"senior": i < 4, "max_shifts": 1 if i < 4 else 3} for i in range(10)}
        shifts = {
            f"d{day}-{period}": {"day": day, "period": period, "needs_senior": period == "night", "worker": None}
            for day in range(1, 8)
            for period in ("morning", "night")
        }
        state = {"Worker": workers, "Shift": shifts, "Leave": {}}
        with self.assertRaises(SearchLimit):
            plan(domain, state, "roster_filled", max_states=200)
        with self.assertRaisesRegex(NoPlan, "clingo"):
            plan(domain, state, "roster_filled", solver="clingo")

    def test_uses_the_builtin_planner_when_clingo_cannot_settle_it(self):
        ordered = (
            "invariant a_goes_last:\n    forall slot in Slot:\n"
            "        slot.id == 'a' and slot.value != null implies forall(o in Slot, o.value != null)\n"
        )
        slots = {name: {"value": None} for name in "abc"}
        for label, source, size in [
            ("order matters", ReducedSearchTests.SLOTS + ordered, 1),
            ("integers too large", ReducedSearchTests.SLOTS, 2**31),
        ]:
            with self.subTest(label):
                found = plan(parse(source), {"Slot": slots, "Filler": {"x": {"size": size}}}, "filled", solver="clingo")
                self.assertEqual((found.method == "clingo", len(found.actions)), (False, 3))

    def test_run_from_the_command_line(self):
        with tempfile.TemporaryDirectory() as directory:
            arguments = ["--spec", ROOT / "examples" / "rostering.intent", "--db", Path(directory) / "r.db"]
            for command, key in (("plan", "method"), ("run", "achieved")):
                result = CommandLineTests.intent(
                    self, *arguments, command, "roster_filled", "--solver", "clingo", cwd=ROOT
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)[key], {"method": "clingo", "achieved": True}[key])


class SolverFallbackTests(unittest.TestCase):
    """Behaviour that must hold whether or not clingo is installed."""

    def test_other_domains_never_need_clingo(self):
        _, domain, seed = load()
        with mock.patch.dict(sys.modules, {"clingo": None}):
            found = plan(domain, seed, "fulfil_orders", solver="clingo")
        self.assertEqual((found.method, found.actions), ("independence", plan(domain, seed, "fulfil_orders").actions))

    def test_missing_clingo_timeouts_and_bad_options_are_clear_errors(self):
        _, domain, seed = load("rostering")
        with mock.patch.dict(sys.modules, {"clingo": None}), self.assertRaisesRegex(DomainError, "pip install"):
            plan(domain, seed, "roster_filled", solver="clingo")
        with (
            mock.patch("intent_runtime.runtime.finished_state", side_effect=TimeoutError),
            self.assertRaisesRegex(SearchLimit, "60 seconds"),
        ):
            plan(domain, seed, "roster_filled", solver="clingo")
        with self.assertRaisesRegex(DomainError, "Unknown solver"):
            plan(domain, seed, "roster_filled", solver="magic")
        with self.assertRaisesRegex(DomainError, "Time limit"):
            plan(domain, seed, "roster_filled", solver="clingo", time_limit=0)


class ReturnedValueTests(unittest.TestCase):
    """SPEC 3.7: rules can tell whether a returned value is there, but not what it is."""

    SPEC = """domain parcels
entity Order:
    status: enum(packed, shipped)
    tracking: str?
    weight: int?
    note: str?
    previous: ref(Order)?
capability ship(order: Order):
    requires order.status == packed
    set order.status = shipped
    returns order.tracking
    emits Shipped
invariant shipped_orders_can_be_tracked:
    forall order in Order:
        order.status == shipped implies order.tracking != null
objective all_shipped:
    ensure forall order in Order:
        order.status == shipped
"""

    def state(self, **orders):
        empty = {"status": "packed", "tracking": None, "weight": None, "note": None, "previous": None}
        return {"Order": {name: {**empty, **order} for name, order in orders.items()}}

    def test_planning_works_without_knowing_the_value(self):
        domain = parse(self.SPEC)
        self.assertEqual(domain.capabilities["ship"].returns, ["order.tracking"])
        found = plan(domain, self.state(a={}, b={}), "all_shipped")
        self.assertEqual([str(a) for a in found.actions], ["ship(order=a)", "ship(order=b)"])
        self.assertEqual(analyse(domain, self.state(a={}), "all_shipped").classification, "forced")

    def test_every_allowed_type_has_a_stand_in(self):
        for kind in ("int", "str", "bool", "enum(x, y)"):
            with self.subTest(kind):
                domain = parse(self.SPEC.replace("tracking: str?", f"tracking: {kind}?"))
                self.assertEqual(len(plan(domain, self.state(a={}), "all_shipped").actions), 1)

    def test_what_can_be_returned(self):
        clause = "    returns order.tracking\n"
        for change, message in (
            (("    tracking: str?", "    tracking: str"), r"Line 11: .*must be nullable \(str\?\)"),
            ((clause, clause + "    returns order.previous\n"), "Line 12: .*a returned reference might not exist"),
            ((clause, clause + "    returns order.id\n"), "Line 12: Unknown or immutable effect target: order.id"),
            ((clause, clause + "    returns parcel.note\n"), "Line 12: Unknown binding: parcel"),
            ((clause, clause + clause), "Line 12: Duplicate effect target order.tracking"),
            ((clause, clause + "    set order.tracking = null\n"), "Line 12: Duplicate effect target"),
            ((clause, "    returns tracking\n"), "Line 11: Invalid capability clause"),
        ):
            with self.subTest(change), self.assertRaisesRegex(DomainError, message):
                parse(self.SPEC.replace(*change))
        only = self.SPEC.replace("    set order.status = shipped\n", "")
        self.assertEqual(len(parse(only).capabilities["ship"].effects), 1)

    def test_rules_cannot_read_the_value(self):
        for read in (
            "o.tracking == 'x'",
            "o.tracking != o.note",
            "o.note == o.tracking",
            "o.tracking == o.tracking",
            "o.tracking == null == o.note",
            "o.weight > 3",
            "o.weight + 1 == 2",
            "o.tracking == null or o.tracking == 'x'",
            "o.tracking != null and o.weight != null and o.weight > 3",
            "exists(p in Order, p.tracking == o.tracking)",
            "sum_where(p in Order, p.weight, p.weight != null) > 1",
            "sum_where(p in Order, 1, p.tracking == 'x') > 1",
        ):
            returns = self.SPEC.replace("returns order.tracking", "returns order.tracking\n    returns order.weight")
            with self.subTest(read):
                for kind, start in (("invariant", ""), ("evaluation", ""), ("objective", "ensure ")):
                    with self.assertRaisesRegex(DomainError, "can only be compared with null"):
                        parse(returns + f"{kind} reads:\n    {start}forall o in Order:\n        {read}\n")
                with self.assertRaisesRegex(DomainError, "can only be compared with null"):
                    parse(
                        returns + f"capability c(o: Order):\n    requires {read}\n    set o.note = 'x'\n    emits E\n"
                    )
        # It does not matter that the capability that returns it is declared later, or where the value would go.
        early = self.SPEC.replace(
            "capability ship", "capability copy(a: Order):\n    set a.note = {}\n    emits C\n{}", 1
        )
        with self.assertRaisesRegex(DomainError, "Line 9: a.tracking .* can only be compared with null"):
            parse(early.format("a.tracking", "capability ship"))
        for clause in ("a.tracking = 'made up'", "a.tracking = a.note", "a.weight += 1"):
            source = self.SPEC.replace("returns order.tracking", "returns order.tracking\n    returns order.weight")
            source += f"capability c(a: Order):\n    requires a.weight != null\n    set {clause}\n    emits E\n"
            with self.subTest(clause), self.assertRaisesRegex(DomainError, "can only be set to null"):
                parse(source)

    def test_rules_can_ask_whether_the_value_is_there(self):
        source = (
            self.SPEC
            + """capability cancel(order: Order):
    requires null != order.tracking
    set order.tracking = null
    set order.status = packed
    emits Cancelled
evaluation some_tracked:
    exists(o in Order, not (o.tracking == null) and o.status == shipped)
objective none_tracked:
    ensure sum_where(o in Order, 1, o.tracking != null) == 0
"""
        )
        domain = parse(source)
        found = plan(domain, self.state(a={"status": "shipped", "tracking": "1Z999"}), "none_tracked")
        self.assertEqual([str(a) for a in found.actions], ["cancel(order=a)"])

    def test_a_stand_in_is_never_recorded(self):
        source = (
            self.SPEC
            + """capability weigh(order: Order):
    requires order.note == null
    set order.note = 'weighed'
    emits Weighed
objective weighed_and_shipped:
    ensure forall order in Order:
        order.status == shipped and order.note != null
"""
        )
        source = source.replace(
            "    set order.status = shipped\n", "    requires order.note != null\n    set order.status = shipped\n"
        )
        domain, seed = parse(source), self.state(a={})
        ship, weigh = action("ship", order="a"), action("weigh", order="a")
        with (
            tempfile.TemporaryDirectory() as directory,
            Journal(Path(directory) / "db", source, domain, seed) as journal,
        ):
            # Weighing comes first and could be recorded, but the run is refused before that.
            with self.assertRaisesRegex(DomainError, r"ship\(order=a\) returns order.tracking, which only a real"):
                run(journal, "weighed_and_shipped")
            self.assertEqual(journal.snapshot(), (0, seed))
            self.assertEqual(journal.commit(weigh, 0), 1)  # actions that return nothing still work
            for record_only in (False, True):
                with self.assertRaisesRegex(DomainError, "only a real step can provide"):
                    journal.commit(ship, 1, record_only=record_only)
            handlers = {"ship": RECORD_ONLY, "weigh": RECORD_ONLY}
            with self.assertRaisesRegex(DomainError, "Needs a real step, because it returns a value: ship"):
                run_with_handlers(journal, "weighed_and_shipped", handlers)
            self.assertEqual((journal.snapshot()[0], journal.attempts()), (1, []))

    def test_fields_that_only_get_returned_values_are_a_fill_domain(self):
        source = self.SPEC.replace("    requires order.status == packed\n    set order.status = shipped\n", "")
        source = source.replace("    returns", "    requires order.tracking == null\n    returns")
        source = source.replace("        order.status == shipped\n", "        order.tracking != null\n")
        domain, state = parse(source), self.state(a={}, b={"tracking": "1Z999"}, c={})
        for solver in SOLVERS if importlib.util.find_spec("clingo") else SOLVERS[:1]:
            with self.subTest(solver):
                found = plan(domain, state, "all_shipped", solver=solver)
                self.assertEqual([str(a) for a in found.actions], ["ship(order=a)", "ship(order=c)"])
                self.assertEqual(found.method, "clingo" if solver == "clingo" else "fill-order")

    def puzzle(self, rng):
        """Like IndependenceTests.switches, with two switches (a, b) and two returned values (r, q)."""

        def literal(alias, but=""):
            name = rng.choice([f for f in "abrq" if f != but])
            if name in "ab":
                return f"{rng.choice(['', 'not '])}{alias}.{name}"
            return f"{alias}.{name} {rng.choice(['==', '!='])} null"

        lines = ["domain d", "entity S:", "    a: bool", "    b: bool", "    r: int?", "    q: str?"]
        effects = [f"set s.{f} = {v}" for f in "ab" for v in ("true", "false")]
        effects += [f"{clause} s.{f}{end}" for f in "rq" for clause, end in (("returns", ""), ("set", " = null"))]
        for i, effect in enumerate(effects):
            if i % 2 and rng.random() < 0.5 or effect in ("returns s.r", "returns s.q") and rng.random() < 0.1:
                continue
            lines.append(f"capability c{i}(s: S, o: S):")
            but = effect.split("s.")[1][0]
            lines += [f"    requires {literal(rng.choice('so'), but)}" for _ in range(rng.choice([0, 1, 1, 2]))]
            lines += [f"    {effect}", "    emits E"]
        for i in range(rng.randint(0, 3)):
            lines += [f"invariant i{i}:", "    forall s in S:", f"        {literal('s')} implies {literal('s')}"]
        goal = " and ".join(literal("s") for _ in range(rng.randint(2, 3)))
        return "\n".join([*lines, "objective o:", "    ensure forall s in S:", f"        {goal}"])

    def test_no_returned_value_can_break_a_rule_or_change_a_plan(self):
        rng, returned = random.Random(0), 0
        while returned < 150:
            source = self.puzzle(rng)
            try:
                domain = parse(source)
                empty = {"a": False, "b": False, "r": None, "q": None}
                state = {"S": {name: {**empty} for name in "xy"[: rng.choice([1, 2])]}}
                steps = plan(domain, state, "o").actions
            except DomainError:  # a rule checks the same field twice, the start is illegal, or there is no plan
                continue
            for left in range(len(steps), 0, -1):
                step = steps[len(steps) - left]
                state, changes = transition(domain, state, step)
                for target in domain.capabilities[step.capability].returns:
                    name = target.split(".")[1]
                    self.assertIsNotNone(next(c["after"] for c in changes if c["field"] == name))
                    real = rng.randint(-9, 9) if name == "r" else rng.choice(["", "1Z999", "(not returned yet)"])
                    state["S"][dict(step.bindings)["s"]][name] = real
                    returned += 1
                validate_state(domain, state)
                self.assertEqual(len(plan(domain, state, "o").actions), left - 1, source)


class IndependenceTests(unittest.TestCase):
    """SPEC 9.1.3: skipping redundant orderings must not change whether a plan exists, or its length."""

    def switches(self, rng, fields):
        """A random puzzle: switches coupled through preconditions and invariants."""

        def literal(alias, but=""):
            return f"{rng.choice(['', 'not '])}{alias}.{rng.choice([f for f in fields if f != but])}"

        lines = ["domain switches", "entity S:", *(f"    {f}: bool" for f in fields)]
        for name in fields:
            for value in ("true", "false"):
                if value == "false" and rng.random() < 0.4:
                    continue
                lines.append(f"capability {name}_{value}(s: S, o: S):")
                lines += [f"    requires {literal(rng.choice('so'), name)}" for _ in range(rng.choice([0, 0, 1, 2]))]
                lines += [f"    set s.{name} = {value}", "    emits Switched"]
        for i in range(rng.randint(0, 3)):
            lines += [f"invariant i{i}:", "    forall s in S:", f"        {literal('s')} implies {literal('s')}"]
        if rng.random() < 0.3:
            lines += ["invariant few:", f"    sum_where(s in S, 1, {literal('s')}) <= 1"]
        goal = [f"s.{f}" for f in rng.sample(fields, rng.randint(1, 3))]
        if rng.random() < 0.4:
            goal.append(f"({literal('s')} or {literal('s')})")
        lines += ["objective o:", "    ensure forall s in S:", f"        {' and '.join(goal)}"]
        return "\n".join(lines)

    def test_agrees_with_full_search_on_random_puzzles(self):
        rng, excluding, lengths = random.Random(0), random.Random(1), []
        while len(lengths) < 500:
            fields = "abcd"[: rng.choice([3, 4])]
            source = self.switches(rng, fields)
            domain = parse(source)
            records = "xy"[: rng.choice([1, 1, 1, 2])] if len(fields) == 3 else "x"
            state = {"S": {r: {f: rng.random() < 0.15 for f in fields} for r in records}}
            try:
                validate_state(domain, state)
            except Rejected:
                continue
            # Each puzzle is also solved with some actions ruled out, as happens when a real step fails.
            some = {a for a in actions(domain, state) if excluding.random() < 0.2}
            for exclude in (some, set()):
                found = []
                for reduce in (False, True):
                    try:
                        steps = plan(domain, state, "o", reduce=reduce, exclude=exclude).actions
                        self.assertFalse(exclude & set(steps))
                        found.append(len(steps))
                    except NoPlan:
                        found.append(None)
                self.assertEqual(*found, f"{source}\n{state}\n{exclude}")
            lengths.append(found[0])
        self.assertGreater(lengths.count(None), 50)
        self.assertGreater(sum(1 for n in lengths if n and n >= 4), 20)  # long enough for order to matter

    def test_interference_through_an_invariant_is_respected(self):
        # Switching x on is legal at once, but the invariant then rules out z, which y needs first.
        domain = parse("""domain d
entity S:
    x: bool
    y: bool
    z: bool
capability x_on(s: S):
    set s.x = true
    emits X
capability z_on(s: S):
    set s.z = true
    emits Z
capability z_off(s: S):
    set s.z = false
    emits Z
capability y_on(s: S):
    requires s.z
    set s.y = true
    emits Y
invariant x_blocks_z:
    forall s in S:
        s.x implies not s.z
objective both:
    ensure forall s in S:
        s.x and s.y
""")
        found = plan(domain, {"S": {"one": {"x": False, "y": False, "z": False}}}, "both")
        self.assertEqual(found.method, "independence")
        self.assertEqual([a.capability for a in found.actions], ["z_on", "y_on", "z_off", "x_on"])

    def test_which_steps_interfere(self):
        # One writes what the other reads or writes, also if it is only read to work out a value or check a rule.
        steps = {
            "needs_a": "requires not s.a\n    set s.b = true",
            "sets_a": "set s.a = true",
            "sets_b": "set s.b = true",
            "copies_d": "set s.c = s.d",
            "sets_d": "set s.d = true",
            "adds": "set s.n += 1",
            "sets_n": "set s.n = 5",
            "sets_e": "set s.e = true",
            "sets_f": "set s.f = true",
            "sets_g": "set s.g = true",
        }
        source = "domain d\nentity S:\n    n: int\n" + "".join(f"    {name}: bool\n" for name in "abcdefg")
        source += "".join(f"capability {name}(s: S):\n    {body}\n    emits E\n" for name, body in steps.items())
        source += "invariant rule:\n    forall s in S:\n        s.e implies s.f\n"
        source += "objective o:\n    ensure forall s in S:\n        s.g\n"
        domain, state = parse(source), {"S": {"x": {"n": 0, **dict.fromkeys("abcdeg", False), "f": True}}}
        found = Independence(domain, state, domain.objectives["o"], {}, actions(domain, state))
        names = [action.capability for action in found.actions]
        pairs = {(a, b) for i, a in enumerate(names) for j, b in enumerate(names) if found.interferes(i) >> j & 1}
        expected = {
            ("needs_a", "sets_a"),
            ("needs_a", "sets_b"),
            ("copies_d", "sets_d"),
            ("adds", "sets_n"),
            ("sets_e", "sets_f"),
        }
        self.assertEqual({(a, b) for a, b in pairs if names.index(a) < names.index(b)}, expected)
        self.assertEqual(pairs, {(b, a) for a, b in pairs})

    def test_what_makes_a_value_legal_is_found(self):
        # Finishing breaks the rule at first. What helps is not in a precondition, but in the value that is set.
        for effect in ("set s.n += 1", "set s.n = s.n + 1", "set s.n = s.m"):
            with self.subTest(effect):
                domain = parse(f"""domain d
entity S:
    n: int
    m: int
    done: bool
capability finish(s: S):
    {effect}
    set s.done = true
    emits E
capability lower(s: S):
    requires s.n > 0
    set s.n -= 1
    set s.m = 0
    emits E
invariant few:
    forall s in S:
        s.n <= 1
objective o:
    ensure forall s in S:
        s.done
""")
                state = {"S": {"x": {"n": 1, "m": 2, "done": False}}}
                self.assertEqual(
                    [action.capability for action in plan(domain, state, "o").actions], ["lower", "finish"]
                )

    def test_independent_orders_are_not_interleaved(self):
        _, domain, seed = load()
        seed["Order"] = {
            f"o{i}": {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "pending", "stock": None}
            for i in range(4)
        }
        found, full = (plan(domain, seed, "fulfil_orders", reduce=reduce) for reduce in (True, False))
        self.assertEqual(len(found.actions), len(full.actions))
        self.assertLess(found.states_examined * 4, full.states_examined)
        # Nothing links reserved orders any more, so they are finished one at a time.
        state = seed
        for i in range(4):
            stock = "north" if i < 2 else "south"
            state, _ = transition(domain, state, action("reserve", order=f"o{i}", stock=stock))
        self.assertEqual(plan(domain, state, "fulfil_orders").states_examined, 9)

    def found_by_both(self, domain, state, objective, message):
        """The length of the plan that both searches find, or None."""
        lengths = []
        for reduce in (False, True):
            try:
                lengths.append(len(plan(domain, state, objective, reduce=reduce).actions))
            except NoPlan:
                lengths.append(None)
        self.assertEqual(*lengths, message)
        # What the search is told about the distance must never be too much, or it could miss the shortest plan.
        known = Independence(domain, state, *condition(domain, state, objective), actions(domain, state))
        if lengths[0] is not None:
            least = known.distance(state)
            self.assertIsNotNone(least, message)
            self.assertLessEqual(least, lengths[0], message)
        return lengths[0]

    def test_agrees_with_full_search_on_warehouses_with_a_history(self):
        rng, lengths = random.Random(0), []
        domain = parse((ROOT / "examples" / "warehouse" / "warehouse.intent").read_text())
        for _ in range(300):
            stocks = {name: {"sku": rng.choice("WG"), "available": rng.randint(0, 3)} for name in ("north", "south")}
            orders = {}
            for i in range(rng.randint(1, 3)):
                status, stock = (
                    rng.choice(["pending", "pending", "reserved", "packed", "shipped"]),
                    rng.choice([*stocks]),
                )
                new = status == "pending"
                orders[f"o{i}"] = {
                    "sku": rng.choice("WG") if new else stocks[stock]["sku"],
                    "quantity": rng.randint(1, 3),
                    "paid": not new or rng.random() < 0.8,
                    "status": status,
                    "stock": None if new else stock,
                    "tracking": "1Z999" if status == "shipped" else None,
                }
            for name, stock in stocks.items():
                stock["capacity"] = stock["available"] + sum(
                    o["quantity"] for o in orders.values() if o["stock"] == name
                )
            state = {"Order": orders, "Stock": stocks, "Payment": {}, "Delivery": {}}
            one = [Goal("ship_order", (("order", order),)) for order in orders]
            for objective in ("fulfil_orders", "recall_orders", *one):
                lengths.append(self.found_by_both(domain, state, objective, state))
        self.assertGreater(lengths.count(None), 50)
        self.assertGreater(sum(1 for n in lengths if n and n >= 4), 40)

    def values(self, rng):
        """A random puzzle with fields that are set to a constant, copied, counted or emptied."""

        def condition():
            x, y = rng.sample("so", 2)
            return rng.choice(
                [f"{x}.e == {v}" for v in "abc"]
                + [f"{x}.e != {rng.choice('abc')}", f"{x}.e == {y}.f", f"{x}.f {rng.choice(['==', '!='])} null"]
                + [f"{x}.f == {rng.choice('abc')}", f"{x}.n == {rng.randint(1, 2)}", f"{x}.n > {y}.n"]
                + [f"{x}.fixed != null and {x}.fixed > 0"]
            )

        effects = [*(f"s.e = {v}" for v in "abc"), "s.e = o.e", "s.f = o.e", "s.f = o.f", "s.f = null", "s.f = b"]
        effects += ["s.n += 1", "s.n = 0", "s.n = 2", "s.n = o.n"]
        lines = ["domain values", "entity S:", "    e: enum(a, b, c)", "    f: enum(a, b, c)?", "    n: int"]
        lines += ["    fixed: int?"]
        for i in range(rng.randint(5, 8)):
            lines.append(f"capability c{i}(s: S, o: S):")
            lines += [f"    requires {condition()}" for _ in range(rng.choice([0, 1, 1, 1]))]
            chosen = {effect.split()[0]: effect for effect in rng.sample(effects, rng.choice([1, 1, 2]))}
            lines += [*(f"    set {effect}" for effect in chosen.values()), "    emits E"]
        lines += ["invariant small:", "    forall s in S:", "        s.n <= 2"]
        lines += ["objective o:", "    ensure forall s in S:"]
        goal = rng.sample([f"s.e == {rng.choice('bc')}", "s.f != null", "s.n == 2"], rng.choice([1, 2]))
        lines += [f"        {' and '.join(goal)}", "objective one(s: S, o: S):"]
        # One condition as far as the planner can see, so it uses what it knows about the distance.
        lines.append(f"    ensure not (not ({condition()}) or not ({condition()}))")
        return "\n".join(lines)

    def test_agrees_with_full_search_on_random_values(self):
        rng, lengths, for_one = random.Random(0), [], []
        while len(lengths) < 150:
            source = self.values(rng)
            try:
                domain = parse(source)
            except DomainError:  # two preconditions check the same field for null
                continue
            start = {"e": "abc", "f": [None, *"abc"], "n": [0, 0, 1], "fixed": [None, 0, 1, 1]}
            state = {"S": {record: {name: rng.choice(some) for name, some in start.items()} for record in "xy"}}
            lengths.append(self.found_by_both(domain, state, "o", source))
            for_one.append(self.found_by_both(domain, state, Goal("one", (("s", "x"), ("o", "y"))), source))
        self.assertGreater(lengths.count(None), 40)
        self.assertGreater(sum(1 for n in for_one if n and n >= 2), 10)
        self.assertGreater(sum(1 for n in lengths if n and n >= 3), 15)

    def test_finished_work_does_not_slow_the_search(self):
        # Shipped orders can be cancelled here, but never reserved again, so there is no reason to cancel them.
        domain = parse((ROOT / "examples" / "warehouse" / "warehouse.intent").read_text())
        new = {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "pending", "stock": None, "tracking": None}
        old = {**new, "status": "shipped", "stock": "north", "tracking": "1Z999"}
        examined = []
        for history in (0, 30):
            state = {
                "Order": {"y": {**new}, "z": {**new}, **{f"old{i}": {**old} for i in range(history)}},
                "Stock": {"north": {"sku": "WIDGET", "capacity": history + 2, "available": 2}},
                "Payment": {},
                "Delivery": {},
            }
            found = plan(domain, state, "fulfil_orders", max_states=100)
            self.assertEqual(len(found.actions), 6)
            examined.append(found.states_examined)
        self.assertEqual(examined[0], examined[1])

    def test_finished_work_takes_little_memory(self):
        # The rule about the capacity reads all orders. Keeping that for each of them took gigabytes.
        domain = parse((ROOT / "examples" / "warehouse" / "warehouse.intent").read_text())
        new = {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "pending", "stock": None, "tracking": None}
        old = {**new, "status": "shipped", "stock": "north", "tracking": "1Z999"}
        used = []
        for history in (400, 1600):
            state = {
                "Order": {"new": {**new}, **{f"old{i}": {**old} for i in range(history)}},
                "Stock": {"north": {"sku": "WIDGET", "capacity": history + 1, "available": 1}},
                "Payment": {},
                "Delivery": {},
            }
            tracemalloc.start()
            try:
                self.assertEqual(len(plan(domain, state, "fulfil_orders").actions), 3)
                used.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
        self.assertLess(used[1], 6 * used[0])  # four times the orders; it was 11 times the memory

    def test_steps_that_become_possible_later_are_kept(self):
        # These need a number that only adding up reaches, one that is null at first, and a copy of that one.
        domain = parse("""domain d
entity S:
    n: int
    m: int?
    k: int
    ready: bool
capability add(s: S):
    set s.n += 1
    emits E
capability fill(s: S):
    requires s.n == 2
    set s.m = 3
    emits E
capability copy(s: S):
    requires s.m != null
    requires s.m > 0
    set s.k = s.m
    emits E
capability finish(s: S):
    requires s.k == 3
    set s.ready = true
    emits E
objective all_ready:
    ensure forall s in S:
        s.ready
""")
        found = plan(domain, {"S": {"one": {"n": 0, "m": None, "k": 0, "ready": False}}}, "all_ready")
        self.assertEqual([a.capability for a in found.actions], ["add", "add", "fill", "copy", "finish"])

    def test_a_guard_with_too_many_combinations_still_guards(self):
        # Whether anything is on could go many ways, so the planner doesn't work it out. It must not then
        # calculate with the null that the same precondition guards against.
        domain = parse("""domain d
entity S:
    on: bool
    limit: int?
    n: int
capability switch(s: S):
    set s.on = true
    emits E
capability lift(s: S):
    requires s.limit != null and exists(o in S, o.on)
    set s.n = s.limit + 1
    emits E
objective some:
    ensure exists s in S:
        s.n == 4
""")
        records = {f"s{i}": {"on": False, "limit": 3 if i == 5 else None, "n": 0} for i in range(8)}
        found = plan(domain, {"S": records}, "some")
        self.assertEqual([str(a) for a in found.actions], ["switch(s=s0)", "lift(s=s5)"])


class OneRecordTests(unittest.TestCase):
    """Objectives with parameters: SPEC 3.5."""

    def setUp(self):
        self.source, _, self.seed = load()
        self.source += SHIP_ORDER
        self.domain = parse(self.source)

    def goal(self, **bindings):
        return Goal("ship_order", tuple(bindings.items()))

    def test_one_order_is_shipped_whatever_the_others_need(self):
        self.seed["Order"]["D-huge"] = {**self.seed["Order"]["A-small"], "quantity": 99}
        with self.assertRaises(NoPlan):
            plan(self.domain, self.seed, "fulfil_orders")
        with self.assertRaises(NoPlan):
            plan(self.domain, self.seed, self.goal(order="D-huge"))
        found = plan(self.domain, self.seed, self.goal(order="B-large"))
        self.assertEqual([str(a).split("(")[0] for a in found.actions], ["reserve", "pack", "ship"])
        self.assertTrue(all(dict(a.bindings)["order"] == "B-large" for a in found.actions))

    def test_running_it_touches_nothing_else(self):
        goal = self.goal(order="B-large")
        with Journal(":memory:", self.source, self.domain, self.seed) as journal:
            self.assertEqual(len(run(journal, goal)), 3)
            self.assertEqual(run(journal, goal), [])
            state = journal.snapshot()[1]
        self.assertTrue(achieved(self.domain, state, goal))
        self.assertFalse(achieved(self.domain, state, self.goal(order="A-small")))
        self.assertEqual(state["Order"]["A-small"], self.seed["Order"]["A-small"])

    def test_many_waiting_orders_do_not_slow_it_down(self):
        new = {"sku": "WIDGET", "quantity": 1, "paid": True, "status": "pending", "stock": None}
        self.seed["Order"] = {f"o{i}": {**new} for i in range(25)}
        for stock in self.seed["Stock"].values():
            stock.update(capacity=25, available=25)
        self.assertEqual(len(plan(self.domain, self.seed, self.goal(order="o7"), max_states=10).actions), 3)

    def test_what_can_never_happen_is_seen_at_once(self):
        with self.assertRaises(NoPlan) as stopped:  # nothing makes an order paid
            plan(self.domain, self.seed, self.goal(order="C-unpaid"))
        self.assertEqual(stopped.exception.states_examined, 0)

    def test_which_records_must_be_clear(self):
        for message, objective in (
            (r"Objective ship_order needs: order \(the ID of the Order\)", "ship_order"),
            ("Objective ship_order has no parameter stock", self.goal(order="A-small", stock="north")),
            ("Unknown Order ID: north", self.goal(order="north")),
            ("Objective fulfil_orders has no parameter order", Goal("fulfil_orders", (("order", "A-small"),))),
            ("Unknown objective: ship", Goal("ship", (("order", "A-small"),))),
        ):
            for use in (plan, analyse, lambda domain, state, objective: achieved(domain, state, objective)):
                with self.subTest(message), self.assertRaisesRegex(DomainError, message):
                    use(self.domain, self.seed, objective)

    def test_mistakes_are_reported(self):
        line = self.source.splitlines().index("objective ship_order(order: Order):") + 1
        for before, after, message in (
            ("order: Order", "", "Objective ship_order needs at least one parameter"),
            ("order: Order", "new order: Order", "Objective ship_order cannot add a record"),
            ("order: Order", "order: Order, order: Order", "Duplicate parameter order"),
            ("order: Order", "order: Parcel", f"Line {line}: Unknown entity Parcel in ship_order"),
            ("order: Order", "o: Order", "Unknown binding: order"),
            ("ship_order", "fulfil_orders", "Duplicate objective fulfil_orders"),
            ("objective ship_order", "invariant ship_order", "Unknown declaration: invariant"),
            ("ensure order.status == shipped", "ensure order.quantity", "Expected bool"),
            ("ensure order.status == shipped", "ensure forall order in Order:\n        order.paid", "Shadowed binding"),
            ("ensure order.status == shipped", "order.status == shipped", "Objective requires ensure"),
        ):
            head, tail = self.source[: -len(SHIP_ORDER)], SHIP_ORDER
            with self.subTest(after), self.assertRaisesRegex(DomainError, message):
                parse(head + tail.replace(before, after, 1))

    def test_analysis_of_one_record(self):
        source = (ROOT / "examples" / "publishing.intent").read_text()
        domain = parse(source + "\nobjective publish_one(article: Article):\n    ensure article.status == published\n")
        article = {"title": "T", "approved": True, "status": "draft"}
        state = {"Article": {"a": {**article}, "b": {**article, "approved": False}}}
        result = analyse(domain, state, Goal("publish_one", (("article", "a"),)))
        self.assertEqual((result.classification, len(result.plan)), ("forced", 2))
        result = analyse(domain, state, Goal("publish_one", (("article", "b"),)))
        self.assertEqual(result.classification, "unsatisfiable")

    def test_filling_one_shift_agrees_with_full_search(self):
        source = load("rostering")[0] + "\nobjective fill(shift: Shift):\n    ensure shift.worker != null\n"
        domain, rng, lengths = parse(source), random.Random(0), []
        for _ in range(40):
            state = random_roster(rng)
            goal = Goal("fill", (("shift", rng.choice(list(state["Shift"]))),))
            lengths.append(IndependenceTests.found_by_both(self, domain, state, goal, state))
        self.assertEqual(set(lengths), {1, None})

    def test_from_the_command_line(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "w.intent").write_text(self.source)
            (Path(directory) / "w.seed.json").write_text(json.dumps(self.seed))

            def intent(*args):
                return CommandLineTests.intent(self, "--spec", "w.intent", "--db", "w.db", *args, cwd=directory)

            for args in (("order=B-large", "--time-limit", "9"), ("--time-limit", "9", "order=B-large")):
                result = json.loads(intent("plan", "ship_order", *args).stdout)
                self.assertEqual((result["objective"], len(result["plan"])), ("ship_order(order=B-large)", 3))
            result = json.loads(intent("run", "ship_order", "order=B-large").stdout)
            self.assertEqual((result["achieved"], len(result["executed"])), (True, 3))
            analysis = json.loads(intent("analyse", "ship_order", "order=B-large").stdout)
            self.assertEqual(analysis["classification"], "achieved")
            # There is no answer for an objective without saying which record.
            self.assertEqual(
                list(json.loads(intent("status").stdout)["objectives"]), ["fulfil_orders", "reserve_orders"]
            )
            self.assertIn("ship_order", json.loads(intent("check", "w.intent").stdout)["checked"][0]["objectives"])
            for code, message, *args in (
                (1, "Objective ship_order needs: order", "plan", "ship_order"),
                (1, "Expected something like order=D-new, not B-large", "plan", "ship_order", "B-large"),
                (2, "unrecognized arguments: --frob", "plan", "ship_order", "--frob", "order=B-large"),
                (2, "unrecognized arguments: order=B-large", "status", "order=B-large"),
            ):
                result = intent(*args)
                self.assertEqual(result.returncode, code)
                self.assertIn(message, result.stderr)


if __name__ == "__main__":
    unittest.main()
