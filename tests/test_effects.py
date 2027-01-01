import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime.effects import (
    RECORD_ONLY,
    Busy,
    Handler,
    NotDone,
    Unsettled,
    resolve,
    run_with_handlers,
)
from intent_runtime.language import DomainError
from intent_runtime.runtime import Action, Blocked, Journal, NoPlan, Outcome, SearchLimit, achieved, plan, run

from .test_runtime import load

DONE, NOT_DONE, UNKNOWN = Outcome.DONE, Outcome.NOT_DONE, Outcome.UNKNOWN


class EffectsTestCase(unittest.TestCase):
    def setUp(self):
        self.source, self.domain, self.seed = load()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "intent.db"
        self.ledger = self.directory / "ledger"  # stands in for the real world

    def open(self):
        journal = Journal(self.db, self.source, self.domain, self.seed)
        self.addCleanup(journal.close)
        return journal

    def write(self, step):
        with self.ledger.open("a") as file:
            file.write(json.dumps([step.key, str(step.action)]) + "\n")

    def world(self):
        """What really happened: (key, action), in order."""
        if not self.ledger.exists():
            return []
        return [tuple(json.loads(line)) for line in self.ledger.read_text().splitlines()]

    def look(self, step):
        return DONE if step.key in dict(self.world()) else NOT_DONE

    def make_room(self):
        """Let either warehouse fill both orders, so there is another way if one refuses."""
        for stock in self.seed["Stock"].values():
            stock.update(capacity=5, available=5)

    def refuse(self, warehouse):
        """A handler for a world where one warehouse accepts nothing."""

        def perform(step):
            if step.records.get("stock", {}).get("id") == warehouse:
                raise NotDone(f"{warehouse} is closed")
            self.write(step)

        return perform

    def handlers(self, perform=None, **options):
        return {name: Handler(perform or self.write, **options) for name in self.domain.capabilities}

    def recorded(self, journal):
        return [str(Action(e["capability"], tuple(e["bindings"].items()))) for e in journal.events()]


class RealStepTests(EffectsTestCase):
    def test_each_step_is_performed_once_and_recorded(self):
        journal = self.open()
        committed = run_with_handlers(journal, "fulfil_orders", self.handlers())
        self.assertEqual(tuple(committed), plan(self.domain, self.seed, "fulfil_orders").actions)
        self.assertEqual([action for _, action in self.world()], self.recorded(journal))
        self.assertEqual(len({key for key, _ in self.world()}), 6)
        self.assertEqual({(a.outcome, a.settled_by, a.tries) for a in journal.attempts()}, {(DONE, "handler", 1)})
        self.assertEqual(run_with_handlers(journal, "fulfil_orders", self.handlers()), [])
        self.assertEqual(len(self.world()), 6)

    def test_handler_sees_the_records_and_the_prediction(self):
        steps = []
        run_with_handlers(self.open(), "reserve_orders", self.handlers(steps.append))
        step = steps[0]
        order, stock = step.records["order"], step.records["stock"]
        self.assertEqual(order["status"], "pending")
        self.assertEqual(dict(step.action.bindings), {"order": order["id"], "stock": stock["id"]})
        self.assertIn(
            {"entity": "Order", "id": order["id"], "field": "status", "before": "pending", "after": "reserved"},
            step.changes,
        )

    def test_handlers_are_checked_before_anything_runs(self):
        journal = self.open()
        handlers = self.handlers()
        del handlers["ship"]
        with self.assertRaisesRegex(DomainError, "No handler for: ship"):
            run_with_handlers(journal, "fulfil_orders", handlers)
        with self.assertRaisesRegex(DomainError, "unknown capabilities: refund"):
            run_with_handlers(journal, "fulfil_orders", self.handlers() | {"refund": RECORD_ONLY})
        self.assertEqual((self.world(), journal.events(), journal.has_real_steps()), ([], [], False))

    def test_record_only_capabilities_have_no_attempt(self):
        journal = self.open()
        run_with_handlers(journal, "fulfil_orders", self.handlers() | {"pack": RECORD_ONLY})
        self.assertEqual(len(journal.events()), 6)
        self.assertEqual({a.action.capability for a in journal.attempts()}, {"reserve", "ship"})
        self.assertEqual(len(self.world()), 4)

    def test_a_used_database_refuses_to_record_without_doing(self):
        journal = self.open()
        run_with_handlers(journal, "reserve_orders", self.handlers())
        with self.assertRaisesRegex(DomainError, "run it with its handlers"):
            run(journal, "fulfil_orders")
        self.assertEqual(len(journal.events()), 2)

    def test_needs_a_database_file(self):
        with (
            Journal(":memory:", self.source, self.domain, self.seed) as journal,
            self.assertRaisesRegex(DomainError, "need a database file"),
        ):
            run_with_handlers(journal, "fulfil_orders", self.handlers())


class OutcomeTests(EffectsTestCase):
    def stops_with(self, error, perform, **options):
        journal = self.open()
        with self.assertRaises(error):
            run_with_handlers(journal, "fulfil_orders", self.handlers(perform, **options))
        self.assertEqual(journal.snapshot(), (0, self.seed))
        self.assertEqual(journal.events(), [])
        return journal, journal.attempts()[-1]

    def test_a_certain_failure_changes_nothing_and_the_next_try_has_a_new_key(self):
        def refuse(step):
            raise NotDone("warehouse closed")

        journal, attempt = self.stops_with(Blocked, refuse)
        self.assertEqual(
            (attempt.outcome, attempt.settled_by, attempt.error), (NOT_DONE, "handler", "warehouse closed")
        )
        run_with_handlers(journal, "fulfil_orders", self.handlers())
        self.assertNotIn(attempt.key, dict(self.world()))

    def test_anything_unclear_stops_and_stays_stopped(self):
        def crash(step):
            self.write(step)
            raise TimeoutError("no reply")

        for name, perform, error in (
            ("exception", crash, "TimeoutError: no reply"),
            ("result", lambda step: False, "the handler returned False instead of None"),
        ):
            with self.subTest(name):
                self.db = self.directory / f"{name}.db"
                journal, attempt = self.stops_with(Unsettled, perform)
                self.assertEqual((attempt.outcome, attempt.error), (None, error))
                before = self.world()
                with self.assertRaises(Unsettled):
                    run_with_handlers(journal, "fulfil_orders", self.handlers())
                self.assertEqual(self.world(), before)

    def test_a_person_can_settle_it_either_way(self):
        def crash(step):
            raise TimeoutError

        for outcome, revision in ((DONE, 1), (NOT_DONE, 0)):
            with self.subTest(outcome):
                self.db = self.directory / f"{outcome}.db"
                journal, attempt = self.stops_with(Unsettled, crash)
                with self.assertRaisesRegex(DomainError, "done or not-done"):
                    resolve(journal, attempt.id, UNKNOWN)
                with self.assertRaisesRegex(DomainError, "is not open"):
                    resolve(journal, attempt.id + 1, outcome)
                resolve(journal, attempt.id, outcome)
                self.assertEqual(journal.snapshot()[0], revision)
                settled = journal.attempts()[-1]
                self.assertEqual((settled.outcome, settled.settled_by), (outcome, "person"))
                with self.assertRaisesRegex(DomainError, "is not open"):
                    resolve(journal, attempt.id, outcome)
                done = len(run_with_handlers(journal, "fulfil_orders", self.handlers()))
                self.assertEqual(done + revision, 6)

    def test_check_settles_an_unclear_step(self):
        def happened(step):
            self.write(step)
            raise TimeoutError

        def did_not(step):
            raise TimeoutError

        journal = self.open()
        run_with_handlers(journal, "fulfil_orders", self.handlers(happened, check=self.look))
        self.assertEqual({(a.outcome, a.settled_by, a.tries) for a in journal.attempts()}, {(DONE, "check", 1)})
        self.assertEqual([action for _, action in self.world()], self.recorded(journal))

        self.db = self.directory / "did-not.db"
        _, attempt = self.stops_with(Blocked, did_not, check=self.look)
        self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "check"))

    def test_a_check_that_cannot_tell_settles_nothing(self):
        def unclear(step):
            raise TimeoutError

        for i, check in enumerate((lambda step: UNKNOWN, lambda step: True, lambda step: 1 / 0)):
            with self.subTest(i):
                self.db = self.directory / f"{i}.db"
                _, attempt = self.stops_with(Unsettled, unclear, check=check)
                self.assertIsNone(attempt.outcome)

    def test_an_idempotent_step_is_repeated_once_with_the_same_key(self):
        def first_reply_is_lost(step):
            self.write(step)
            if len(self.world()) == 1:
                raise TimeoutError

        journal = self.open()
        run_with_handlers(journal, "reserve_orders", self.handlers(first_reply_is_lost, idempotent=True))
        first, again, _ = self.world()
        self.assertEqual(first, again)
        attempt = journal.attempts()[0]
        self.assertEqual((attempt.outcome, attempt.settled_by, attempt.tries), (DONE, "repeat", 2))

    def test_a_failed_repeat_says_nothing_about_the_first_try(self):
        def lost_then_unreachable(step):
            if self.world():
                raise NotDone("could not connect")
            self.write(step)
            raise TimeoutError

        _, attempt = self.stops_with(Unsettled, lost_then_unreachable, idempotent=True)
        self.assertEqual((attempt.outcome, attempt.tries, attempt.error), (None, 2, "could not connect"))


class AnotherWayTests(EffectsTestCase):
    def test_a_failed_step_is_planned_around(self):
        self.make_room()
        self.assertEqual(
            {dict(a.bindings).get("stock") for a in plan(self.domain, self.seed, "reserve_orders").actions}, {"north"}
        )
        journal = self.open()
        committed = run_with_handlers(journal, "fulfil_orders", self.handlers(self.refuse("north")))
        self.assertEqual(len(committed), 6)
        self.assertEqual([action for _, action in self.world()], self.recorded(journal))
        orders = journal.snapshot()[1]["Order"]
        self.assertEqual([orders[o]["stock"] for o in ("A-small", "B-large")], ["south", "south"])
        failed = [str(a.action) for a in journal.attempts() if a.outcome is NOT_DONE]
        self.assertEqual(
            failed, ["reserve(order=A-small, stock=north)", "reserve(order=B-large, stock=north)"]
        )  # each was tried once, then left alone

    def test_a_way_that_leads_nowhere_is_not_started(self):
        # A-small fits in north too, but then B-large fits nowhere. So nothing at all is reserved.
        journal = self.open()
        with self.assertRaises(Blocked) as caught:
            run_with_handlers(journal, "fulfil_orders", self.handlers(self.refuse("south")))
        self.assertIsInstance(caught.exception, NoPlan)
        self.assertIn("\n- reserve(order=A-small, stock=south) was not done: south is closed", str(caught.exception))
        self.assertEqual([str(f.action) for f in caught.exception.failures], ["reserve(order=A-small, stock=south)"])
        self.assertEqual((self.world(), journal.events()), ([], []))
        # Only that run gave up on it.
        self.assertEqual(len(run_with_handlers(journal, "fulfil_orders", self.handlers())), 6)

    def test_every_failure_is_remembered(self):
        def closed(step):
            self.assertLess(len(journal.attempts()), 5)  # or it would try the two in turn forever
            raise NotDone("closed")

        self.make_room()
        journal = self.open()
        with self.assertRaises(Blocked) as caught:
            run_with_handlers(journal, "fulfil_orders", self.handlers(closed))
        self.assertEqual(
            [str(f.action) for f in caught.exception.failures],
            ["reserve(order=A-small, stock=north)", "reserve(order=A-small, stock=south)"],
        )
        self.assertEqual(len(journal.attempts()), 2)

    def test_work_done_before_getting_stuck_is_kept(self):
        def no_shipping(step):
            if step.action.capability == "ship":
                raise NotDone("no courier")
            self.write(step)

        journal = self.open()
        with self.assertRaisesRegex(Blocked, "no courier"):
            run_with_handlers(journal, "fulfil_orders", self.handlers(no_shipping))
        before = len(self.world())
        self.assertGreater(before, 0)
        self.assertEqual([action for _, action in self.world()], self.recorded(journal))
        self.assertEqual(len(run_with_handlers(journal, "fulfil_orders", self.handlers())), 6 - before)

    def test_reaching_the_search_limit_still_names_the_failures(self):
        self.make_room()
        journal = self.open()
        limit = plan(self.domain, self.seed, "fulfil_orders").states_examined
        with (
            mock.patch("intent_runtime.runtime.plan", side_effect=self.limited(limit)),
            self.assertRaisesRegex(SearchLimit, r"examined states, looking for .*(\n.*)*north is closed"),
        ):
            run_with_handlers(journal, "fulfil_orders", self.handlers(self.refuse("north")))

    def limited(self, limit):
        def limited_plan(*args, exclude=(), **options):
            return plan(*args[:3], limit if not exclude else 1, exclude=exclude, **options)

        return limited_plan


class OneAtATimeTests(EffectsTestCase):
    def test_nothing_else_can_change_the_state_during_a_step(self):
        blocked = []

        def perform(step):
            # What a version of Intent that knows nothing about attempts would do.
            other = sqlite3.connect(self.db)
            try:
                other.execute("UPDATE runtime_state SET revision=revision+1")
            except sqlite3.IntegrityError as exc:
                blocked.append(str(exc))
            finally:
                other.close()

        journal = self.open()
        run_with_handlers(journal, "reserve_orders", self.handlers(perform))
        self.assertEqual(blocked, ["a real step is in progress, or its outcome is not known yet"] * 2)
        self.assertEqual(journal.snapshot()[0], 2)

    def test_a_second_run_is_refused(self):
        refused = []

        def perform(step):
            try:
                run_with_handlers(other, "reserve_orders", self.handlers())
            except Busy:
                refused.append(True)

        journal, other = self.open(), self.open()
        run_with_handlers(journal, "reserve_orders", self.handlers(perform))
        self.assertEqual((refused, self.world()), ([True, True], []))

    def test_a_command_that_outlives_its_run_still_counts_as_running(self):
        script = """if True:
            import subprocess, sys
            from intent_runtime.effects import Handler, run_with_handlers
            from intent_runtime.runtime import Journal
            from tests.test_runtime import load

            def perform(step):
                command = [sys.executable, "-c", "import sys; print('up', flush=True); sys.stdin.read()"]
                subprocess.run(command, pass_fds=[step.lock_fd])

            source, domain, seed = load()
            with Journal(sys.argv[1], source, domain, seed) as journal:
                run_with_handlers(journal, "fulfil_orders", {name: Handler(perform) for name in domain.capabilities})
        """
        # The command runs until we close its standard input, which it shares with the runner.
        runner = subprocess.Popen(
            [sys.executable, "-c", script, self.db],
            cwd=Path(__file__).resolve().parent.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        with runner:
            self.assertEqual(runner.stdout.readline(), b"up\n")
            runner.kill()
            runner.wait()
            journal = self.open()
            attempt = journal.open_attempt()
            with self.assertRaises(Busy):
                run_with_handlers(journal, "fulfil_orders", self.handlers())
            with self.assertRaises(Busy):
                resolve(journal, attempt.id, NOT_DONE)
            runner.stdin.close()
            runner.stdout.read()  # ends once the command has exited
        with self.assertRaises(Unsettled):
            run_with_handlers(journal, "fulfil_orders", self.handlers())
        self.assertEqual(self.world(), [])

    def give_up_while_it_runs(self, lose_first_try):
        """A handler whose command does the step only after the handler gave up on it. Returns the command, still
        running, after checking that the run stopped, and how often it asked ``check`` before noticing."""
        commands, checks, tried = [], [], []

        def give_up(step):
            tried.append(step.key)
            if not (lose_first_try and len(tried) == 1):
                script = "import sys; sys.stdin.read(); open(sys.argv[1], 'a').write(sys.argv[2])"
                line = json.dumps([step.key, str(step.action)]) + "\n"
                command = [sys.executable, "-c", script, self.ledger, line]
                commands.append(subprocess.Popen(command, stdin=subprocess.PIPE, pass_fds=[step.lock_fd]))
            raise TimeoutError

        def check(step):
            checks.append(step.key)
            return UNKNOWN if len(checks) == 1 and lose_first_try else self.look(step)

        handlers = self.handlers(give_up, check=check, idempotent=lose_first_try)
        try:
            with self.assertRaises(Busy):
                run_with_handlers(self.open(), "fulfil_orders", handlers)
        except BaseException:
            for command in commands:
                command.communicate()
            raise
        return commands[0], len(checks)

    def test_nothing_is_concluded_while_a_command_is_still_running(self):
        for name, lose_first_try in (("first try", False), ("repeat", True)):
            with self.subTest(name):
                self.db, self.ledger = self.directory / f"{name}.db", self.directory / f"{name}.ledger"
                command, checks = self.give_up_while_it_runs(lose_first_try)
                journal = self.open()
                with command:  # leaving this lets the command finish, so it does the step after all
                    self.assertEqual(checks, int(lose_first_try))
                    with self.assertRaises(Busy):
                        resolve(journal, journal.open_attempt().id, NOT_DONE)
                run_with_handlers(journal, "fulfil_orders", self.handlers(check=self.look))
                self.assertEqual([action for _, action in self.world()], self.recorded(journal))


class CrashTests(EffectsTestCase):
    """Kill the process before every database statement and around every real effect, then recover."""

    def setUp(self):
        super().setUp()
        self.make_room()

    def modes(self):
        return {
            "refused": self.handlers(self.refuse("north"), check=self.look),
            "person": self.handlers(),
            "check": self.handlers(check=self.look),
            "idempotent": self.handlers(idempotent=True),
            "mixed": self.handlers(check=self.look) | {"pack": RECORD_ONLY},
        }

    def run_and_die(self, objective, handlers, step_to_die_at):
        """Run in a child process that kills itself at the given point. True if it got to the end instead."""
        pid = os.fork()
        if pid == 0:
            try:
                points = 0

                def point(_=None):
                    nonlocal points
                    points += 1
                    if points == step_to_die_at:
                        os.kill(os.getpid(), signal.SIGKILL)

                def dying(perform):
                    def wrapped(step):
                        point()
                        perform(step)
                        point()

                    return wrapped

                with Journal(self.db, self.source, self.domain, self.seed) as journal:
                    journal.connection.set_trace_callback(point)
                    run_with_handlers(
                        journal,
                        objective,
                        {
                            name: Handler(handler.perform and dying(handler.perform), handler.check, handler.idempotent)
                            for name, handler in handlers.items()
                        },
                    )
                os._exit(0)
            except Unsettled:
                os._exit(3)
            except BaseException:
                sys.excepthook(*sys.exc_info())
            os._exit(1)
        status = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        self.assertIn(status, (0, 3, -signal.SIGKILL))
        return status

    def settle_by_hand(self, journal):
        attempt = journal.open_attempt()
        happened = attempt.key in dict(self.world())
        resolve(journal, attempt.id, DONE if happened else NOT_DONE)

    def assert_recovers(self, objective, mode, handlers):
        with Journal(self.db, self.source, self.domain, self.seed) as journal:
            for _ in range(2):
                try:
                    run_with_handlers(journal, objective, handlers)
                    break
                except Unsettled:
                    self.assertEqual(mode, "person")  # the others can find out by themselves
                    self.settle_by_hand(journal)
            self.assertTrue(achieved(self.domain, journal.snapshot()[1], objective))
            self.assertIsNone(journal.open_attempt())
            real = [a for a in self.recorded(journal) if handlers[a.split("(")[0]].perform]
            world = self.world()
            if mode == "idempotent":
                world = list(dict.fromkeys(world))  # the other system ignores a key it has seen
            self.assertEqual([action for _, action in world], real)
            self.assertEqual([key for key, _ in world], [a.key for a in journal.attempts() if a.outcome is DONE])

    def fresh_world(self, name):
        self.db, self.ledger = self.directory / f"{name}.db", self.directory / f"{name}.ledger"

    def test_every_single_crash(self):
        for mode in self.modes():
            died = 0
            while True:
                self.fresh_world(f"{mode}-{died}")
                if self.run_and_die("reserve_orders", self.modes()[mode], died + 1) == 0:
                    break
                died += 1
                with self.subTest(mode, point=died):
                    self.assert_recovers("reserve_orders", mode, self.modes()[mode])
            self.assertGreater(died, 30)

    def test_repeated_crashes_including_during_recovery(self):
        rng = random.Random(0)
        for mode in self.modes():
            for trial in range(12):
                self.fresh_world(f"{mode}-{trial}")
                with self.subTest(mode, trial=trial):
                    for _ in range(6):
                        status = self.run_and_die("fulfil_orders", self.modes()[mode], rng.randint(1, 50))
                        if status == 3:
                            with Journal(self.db, self.source, self.domain, self.seed) as journal:
                                self.settle_by_hand(journal)
                    self.assert_recovers("fulfil_orders", mode, self.modes()[mode])


if __name__ == "__main__":
    unittest.main()
