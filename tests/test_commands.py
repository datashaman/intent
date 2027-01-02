import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from intent_runtime import commands, effects
from intent_runtime.commands import load_handlers
from intent_runtime.effects import Busy, Unsettled, run_with_handlers
from intent_runtime.language import DomainError
from intent_runtime.runtime import Blocked, Outcome

from .test_effects import EffectsTestCase, ReturnsTestCase
from .test_runtime import ROOT


class CommandsTestCase(EffectsTestCase):
    """Each test writes small handler scripts next to a handlers file, as a user would."""

    def setUp(self):
        super().setUp()
        self.file = self.directory / "handlers.toml"
        self.script("work", "record()")

    def script(self, name, body):
        """A Python script that gets ``step`` from standard input and can ``record()`` it in the ledger."""
        path = self.directory / name
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, signal, subprocess, sys, time\n"
            "step = json.load(sys.stdin)\n"
            "action = f\"{step['capability']}({', '.join(f'{k}={v}' for k, v in step['bindings'].items())})\"\n"
            "def record():\n"
            "    with open('ledger', 'a') as file:\n"
            "        file.write(json.dumps([os.environ['INTENT_KEY'], action]) + '\\n')\n"
            "def recorded():\n"
            "    return os.path.exists('ledger') and step['key'] in open('ledger').read()\n" + textwrap.dedent(body)
        )
        path.chmod(0o755)

    def load(self, reserve, others='command = ["./work"]'):
        self.file.write_text(f"[reserve]\n{reserve}\n[pack]\n{others}\n[ship]\n{others}\n")
        return load_handlers(self.file)

    def run_reserve(self, settings, error=None):
        """Run the reserve step alone on a new database; returns the journal and its last attempt."""
        self.db = self.directory / f"{time.monotonic_ns()}.db"
        self.ledger.unlink(missing_ok=True)
        journal, handlers = self.open(), self.load(settings)
        if error is None:
            run_with_handlers(journal, "reserve_orders", handlers)
        else:
            with self.assertRaises(error):
                run_with_handlers(journal, "reserve_orders", handlers)
        return journal, journal.attempts()[-1]


class CommandTests(CommandsTestCase):
    def test_commands_get_the_step_and_run_next_to_their_file(self):
        self.script(
            "save", "json.dump(step | {'env': os.environ['INTENT_KEY'], 'args': sys.argv[1:]}, open('seen', 'w'))"
        )
        journal, attempt = self.run_reserve('command = ["./save", "$HOME; exit 1"]')
        seen = json.loads((self.directory / "seen").read_text())
        self.assertEqual((seen["key"], seen["env"], seen["capability"]), (attempt.key, attempt.key, "reserve"))
        self.assertEqual(seen["args"], ["$HOME; exit 1"])  # no shell
        self.assertEqual(seen["bindings"], dict(attempt.action.bindings))
        self.assertEqual(seen["records"]["order"]["id"], seen["bindings"]["order"])
        self.assertEqual(seen["changes"], journal.events()[-1]["changes"])
        self.assertEqual(attempt.command, ("./save", "$HOME; exit 1"))

    def test_what_each_ending_means(self):
        self.script("fail", "print('out of stock'); sys.exit(4)")
        self.script("die", "os.kill(os.getpid(), signal.SIGKILL)")
        self.script("sleep", "print('waiting', flush=True); time.sleep(60)")
        not_done, unknown = (Blocked, Outcome.NOT_DONE), (Unsettled, None)
        for settings, (error, outcome), reason in (
            ('command = ["./fail"]', unknown, "exit code 4: out of stock"),
            ('command = ["./fail"]\nfailure = "not-done"', not_done, "exit code 4: out of stock"),
            ('command = ["./die"]\nfailure = "not-done"', unknown, "killed by signal 9"),
            (
                'command = ["./sleep"]\nfailure = "not-done"\ntimeout = 1',
                unknown,
                "timed out after 1 seconds: waiting",
            ),
            ('command = ["./missing"]', not_done, "could not start ./missing: No such file or directory"),
        ):
            with self.subTest(settings):
                journal, attempt = self.run_reserve(settings, error)
                self.assertEqual((attempt.outcome, attempt.error), (outcome, reason))
                self.assertEqual(journal.events(), [])

    def test_a_timeout_also_stops_the_children(self):
        # Both ignore the polite request. If either survived, it would hold the lock and the run would be Busy.
        self.script(
            "stubborn",
            """
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            lock = int(os.environ["INTENT_LOCK_FD"])
            subprocess.Popen(["sleep", "5"], pass_fds=[lock])
            time.sleep(5)
            open("survived", "w").close()
            """,
        )
        with mock.patch.object(commands, "GRACE", 0.2):
            _, attempt = self.run_reserve('command = ["./stubborn"]\ntimeout = 1', Unsettled)
        self.assertIn("timed out", attempt.error)
        self.assertFalse((self.directory / "survived").exists())

    def test_a_failure_is_not_believed_while_a_child_is_still_running(self):
        self.script(
            "background",
            """
            lock = int(os.environ["INTENT_LOCK_FD"])
            child = subprocess.Popen(["sleep", "60"], pass_fds=[lock])
            open("child", "w").write(str(child.pid))
            sys.exit(1)
            """,
        )
        try:
            with mock.patch.object(effects, "LET_GO", 0.1):
                journal, attempt = self.run_reserve('command = ["./background"]\nfailure = "not-done"', Busy)
            self.assertEqual((attempt.outcome, attempt.error), (None, "exit code 1"))
        finally:
            os.kill(int((self.directory / "child").read_text()), signal.SIGKILL)

    def test_commands_that_ignore_input_or_print_a_lot(self):
        (self.directory / "quiet").write_text("#!/bin/sh\nexec <&-\nexit 0\n")
        (self.directory / "quiet").chmod(0o755)
        self.run_reserve('command = ["./quiet"]')
        self.script("loud", "print('x' * 1_000_000); print('the reason'); sys.exit(1)")
        _, attempt = self.run_reserve('command = ["./loud"]', Unsettled)
        self.assertLessEqual(len(attempt.error), 4096)
        self.assertTrue(attempt.error.startswith("exit code 1: x") and attempt.error.endswith("the reason"))

    def test_check_has_to_say_so_in_words(self):
        self.script("lost", "record(); sys.exit(1)")
        self.script("never", "sys.exit(1)")
        self.script("look", "print('done' if recorded() else 'not-done')")
        journal, attempt = self.run_reserve('command = ["./lost"]\ncheck = ["./look"]')
        self.assertEqual((attempt.outcome, attempt.settled_by), (Outcome.DONE, "check"))
        self.assertEqual([action for _, action in self.world()], self.recorded(journal))
        _, attempt = self.run_reserve('command = ["./never"]\ncheck = ["./look"]', Blocked)
        self.assertEqual((attempt.outcome, attempt.settled_by), (Outcome.NOT_DONE, "check"))
        for body in (
            "",
            "print('unknown')",
            "print('not done, I think')",
            "print('not-done'); sys.exit(1)",
            "sys.exit(1)",
        ):
            with self.subTest(body):
                self.script("look", body)
                self.run_reserve('command = ["./lost"]\ncheck = ["./look"]', Unsettled)

    def test_retries_wait_and_use_a_new_key_each_time(self):
        self.script("third", "record(); sys.exit(0 if open('ledger').read().count('\\n') >= 3 else 1)")
        settings = 'command = ["./third"]\nfailure = "not-done"\nretries = '
        clock = mock.Mock(monotonic=time.monotonic)  # only replaces the clock that effects.py uses
        with mock.patch.object(effects, "time", clock):
            journal, _ = self.run_reserve(settings + "2")
        self.assertEqual([call.args for call in clock.sleep.call_args_list], [(1,), (2,)])
        outcomes = [a.outcome for a in journal.attempts()]
        self.assertEqual(outcomes, [Outcome.NOT_DONE, Outcome.NOT_DONE, Outcome.DONE, Outcome.DONE])
        self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])
        self.assertEqual(len(dict(self.world())), 4)
        with mock.patch.object(effects, "time", clock):
            journal, _ = self.run_reserve(settings + "1", Blocked)
        self.assertEqual(len(journal.attempts()), 2)

    def test_an_unclear_step_is_never_retried(self):
        self.script("lost", "record(); sys.exit(1)")
        self.run_reserve('command = ["./lost"]\nretries = 5', Unsettled)
        self.assertEqual(len(self.world()), 1)

    def test_a_read_only_command_can_always_be_run_again(self):
        for body, reason in (
            ("sys.exit(1)", "exit code 1"),
            ("os.kill(os.getpid(), signal.SIGTERM)", "killed by signal 15"),
            ("time.sleep(30)", "timed out after 0.5 seconds"),
        ):
            with self.subTest(body):
                self.script("look", body)
                settings = 'command = ["./look"]\nread_only = true\ntimeout = 0.5'
                _, attempt = self.run_reserve(settings, Blocked)
                self.assertEqual(attempt.outcome, Outcome.NOT_DONE)
                self.assertIn(reason, attempt.error)

        # Unlike other steps, it can be retried even if its outcome was unclear.
        self.script(
            "second", "record(); open('ledger').read().count('\\n') > 1 or os.kill(os.getpid(), signal.SIGKILL)"
        )
        with mock.patch.object(effects, "RETRY_DELAY", 0):
            journal, _ = self.run_reserve('command = ["./second"]\nread_only = true\nretries = 1')
        self.assertEqual([a.outcome for a in journal.attempts()], [Outcome.NOT_DONE, Outcome.DONE, Outcome.DONE])


class ReturnedValueCommandTests(ReturnsTestCase, CommandsTestCase):
    """Reservations return order.confirmation, an int."""

    def test_values_are_printed_as_json(self):
        self.script("work", "print('working', file=sys.stderr); print(json.dumps({r: 7 for r in step['returns']}))")
        journal, attempt = self.run_reserve('command = ["./work"]')
        self.assertEqual(journal.snapshot()[1]["Order"]["A-small"]["confirmation"], 7)
        self.assertEqual(attempt.settled_by, "handler")

    def test_unusable_output_leaves_the_step_open(self):
        for body, reason in (
            ("", "is missing: got '' instead of named values"),
            ("print('booking...'); print(json.dumps({'order.confirmation': 7}))", "is missing: got 'booking..."),
            ("print('[7]')", "is missing: got [7] instead of named values"),
            ("print('[' * 100_000)", "is missing: got '[[["),
            ("print(json.dumps({'order.confirmation': 7.5}))", "is 7.5, not int"),
        ):
            with self.subTest(body):
                self.script("work", body)
                _, attempt = self.run_reserve('command = ["./work"]', Unsettled)
                self.assertIn(f"the step was done, but order.confirmation {reason}", attempt.error)
                self.assertLess(len(attempt.error), 500)

    def test_a_failure_shows_either_kind_of_output(self):
        for body in ("print('sold out')", "print('{}'); print('sold out', file=sys.stderr)"):
            with self.subTest(body):
                self.script("work", body + "; sys.exit(4)")
                _, attempt = self.run_reserve('command = ["./work"]\nfailure = "not-done"', Blocked)
                self.assertEqual(attempt.error, "exit code 4: sold out")

    def test_check_prints_values_after_done(self):
        self.script("work", "sys.exit(1)")
        for answer, lacks_value in (
            ('done {"order.confirmation": 7}', None),
            ("done", True),
            ("done 7", True),
            ("done {oops", True),
            ('done {"order.confirmation": "7"}', True),
            ('{"order.confirmation": 7}', False),
            ('not-done {"order.confirmation": 7}', False),
        ):
            with self.subTest(answer):
                self.script("look", f"print({answer!r})")
                error = None if lacks_value is None else Unsettled
                journal, attempt = self.run_reserve('command = ["./work"]\ncheck = ["./look"]', error)
                if error:
                    self.assertEqual(attempt.lacks_value, lacks_value)
                else:
                    self.assertEqual(journal.snapshot()[1]["Order"]["A-small"]["confirmation"], 7)

    def test_resolving_with_a_value_from_the_command_line(self):
        spec, seed = self.directory / "returns.intent", self.directory / "returns.seed.json"
        spec.write_text(self.source)
        seed.write_text(json.dumps(self.seed))
        self.load('command = ["./work"]')
        self.script("work", "")

        def intent(*args, code=0):
            command = [sys.executable, "-m", "intent_runtime", "--spec", str(spec), "--db", str(self.db), *args]
            done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=30)
            self.assertEqual(done.returncode, code, done.stderr)
            return json.loads(done.stdout) if code == 0 else done.stderr

        stopped = intent("run", "reserve_orders", "--handlers", str(self.file), code=3)
        self.assertIn("intent resolve 1 done --value order.confirmation=... (or not-done)", stopped)
        for value, message in (
            ("order.confirmation", "must look like order.tracking=1Z999"),
            ("order.confirmation=seven", "--value order.confirmation must be int?, not seven"),
            ("order.tracking=x", "does not return order.tracking"),
        ):
            self.assertIn(message, intent("resolve", "1", "done", "--value", value, code=1))
        self.assertIn("order.confirmation is missing", intent("resolve", "1", "done", code=1))
        intent("resolve", "1", "done", "--value", "order.confirmation=42")
        self.assertIn(42, [order["confirmation"] for order in intent("status")["state"]["Order"].values()])


class HandlersFileTests(CommandsTestCase):
    def test_mistakes_are_reported(self):
        command = 'command = ["./work"]\n'
        for settings, message in (
            ("", "needs a command"),
            ("command = './work --fast'", "command must be a list of strings"),
            ("command = []", "command must be a list of strings"),
            ("command = ['']", "command must be a list of strings"),
            ("command = ['./work', 3]", "command must be a list of strings"),
            (command + "check = 'x'", "check must be a list of strings"),
            (command + "idempotnt = true", "unknown settings: idempotnt"),
            (command + "idempotent = 'yes'", "idempotent must be true or false"),
            (command + "read_only = 1", "read_only must be true or false"),
            (command + "read_only = true\ncheck = ['x']\nfailure = 'unknown'", "needs no check or failure"),
            (command + "read_only = true\nidempotent = false", "needs no idempotent"),
            (command + "failure = 'done'", "failure must be"),
            (command + "failure = []", "failure must be"),
            (command + "timeout = 0", "timeout must be"),
            (command + "timeout = inf", "timeout must be"),
            (command + "timeout = nan", "timeout must be"),
            (command + "timeout = true", "timeout must be"),
            (command + "retries = -1", "retries must be"),
            (command + "retries = true", "retries must be"),
            (command + "record_only = true", "record_only must be true, with no other settings"),
            ("record_only = false", "record_only must be true"),
            ("command = ", "handlers.toml: "),
        ):
            with self.subTest(settings), self.assertRaisesRegex(DomainError, message):
                self.load(settings)
        self.file.write_text("reserve = 3")
        with self.assertRaisesRegex(DomainError, "reserve: expected a table"):
            load_handlers(self.file)


class CommandLineTests(CommandsTestCase):
    def arguments(self, *args):
        return [sys.executable, "-m", "intent_runtime", "--db", str(self.db), *args]

    def intent(self, *args, code=0):
        done = subprocess.run(self.arguments(*args), cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, code, done.stderr)
        return json.loads(done.stdout) if code == 0 else done.stderr

    def test_run_stop_resolve_and_carry_on(self):
        self.script("lost", "record(); print('no reply'); sys.exit(1)")
        self.load('command = ["./work"]', others='command = ["./lost"]')
        handlers = ("--handlers", str(self.file))
        self.assertEqual(self.intent("attempts"), [])
        self.assertEqual(len(self.intent("run", "reserve_orders", *handlers)["executed"]), 2)
        self.assertIn("run it with its handlers", self.intent("run", "fulfil_orders", code=1))

        stopped = self.intent("run", "fulfil_orders", *handlers, code=3)
        self.assertIn("no reply", stopped)
        self.assertIn("intent resolve 3 done (or not-done)", stopped)
        attempt = self.intent("attempts")[-1]
        self.assertEqual((attempt["id"], attempt["outcome"], attempt["command"]), (3, None, ["./lost"]))
        self.assertEqual(attempt["action"], self.world()[-1][1])

        self.assertIn("is not open", self.intent("resolve", "2", "done", code=1))
        self.assertEqual(self.intent("resolve", "3", "done")["revision"], 3)
        self.load('command = ["./work"]')
        result = self.intent("run", "fulfil_orders", *handlers)
        self.assertEqual((result["achieved"], result["revision"], len(result["executed"])), (True, 6, 3))
        self.assertEqual([action for _, action in self.world()], [a["action"] for a in self.intent("attempts")])

    def test_failures_are_reported_whether_or_not_there_is_another_way(self):
        self.script("no", "print('closed', file=sys.stderr); sys.exit(1)")
        self.load('command = ["./no"]\nfailure = "not-done"')
        stopped = self.intent("run", "fulfil_orders", "--handlers", str(self.file), code=1)
        self.assertIn("\n- reserve(order=A-small, stock=south) was not done: exit code 1: closed", stopped)

        self.make_room()
        seed = self.directory / "seed.json"
        seed.write_text(json.dumps(self.seed))
        self.db = self.directory / "room.db"
        self.script("south", "sys.exit(1) if step['bindings']['stock'] == 'north' else record()")
        self.load('command = ["./south"]\nfailure = "not-done"')
        result = self.intent("--seed", str(seed), "run", "fulfil_orders", "--handlers", str(self.file))
        self.assertEqual((result["achieved"], len(result["executed"])), (True, 6))
        self.assertEqual(result["failed"][0], {"action": "reserve(order=A-small, stock=north)", "error": "exit code 1"})

    def test_warehouse_example(self):
        for name in ("handlers.toml", "handlers-mcp.toml"):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                self.directory = Path(directory)
                self.db = self.directory / "intent.db"
                self.warehouse_example(name)

    def warehouse_example(self, handlers_file):
        example = ROOT / "examples" / "warehouse"
        world_file = self.directory / "world.json"
        spec, handlers = ("--spec", str(example / "warehouse.intent")), ("--handlers", str(example / handlers_file))

        def tracking():
            orders = self.intent(*spec, "status")["state"]["Order"]
            return {name: order["tracking"] for name, order in orders.items()}

        with mock.patch.dict(os.environ, WAREHOUSE_WORLD=str(world_file)):
            result = self.intent(*spec, "run", "fulfil_orders", *handlers)
            self.assertTrue(result["achieved"])
            self.assertEqual(
                [failure["action"] for failure in result["failed"]],
                ["reserve(order=A-small, stock=north)", "reserve(order=B-large, stock=north)"],
            )
            # The first number was lost with the connection, and found again by the check.
            self.assertEqual(tracking(), {"A-small": "PARCEL-1", "B-large": "PARCEL-2", "C-unpaid": None})
            attempts = self.intent(*spec, "attempts")
            shipped = [a for a in attempts if a["action"].startswith("ship")]
            self.assertEqual(
                [(a["outcome"], a["settled_by"]) for a in shipped], [("done", "check"), ("done", "handler")]
            )

            # The pretend world agrees with the journal: the same operations, each exactly once.
            world = json.loads(world_file.read_text())
            done = {
                kind: [a["key"] for a in attempts if a["action"].startswith(kind) and a["outcome"] == "done"]
                for kind in ("reserve", "ship")
            }
            self.assertEqual(list(world["reserved"]), done["reserve"])
            self.assertEqual([parcel["key"] for parcel in world["parcels"].values()], done["ship"])

            # New orders come in, as in the walkthrough in examples/README.md.
            ship = *spec, "run", "ship_order", "order=D-new", *handlers
            receive = *spec, "input", "receive", "order=D-new", "order.quantity=4"
            self.assertIn("precondition 1 failed", self.intent(*receive, "order.sku=GADGET", code=1))  # not sold here
            self.assertIn("order.paid cannot be given", self.intent(*receive, "order.paid=true", code=1))
            self.intent(*receive, "order.sku=WIDGET")
            self.assertIn("No legal plan", self.intent(*ship, code=1))  # not paid yet
            self.intent(*spec, "input", "pay", "payment=P-1", "order=D-new")
            stopped = self.intent(*ship, code=1)  # north is closed, and south is empty
            self.assertIn("\n- reserve(order=D-new, stock=north) was not done: exit code 1: the north", stopped)
            for repeated in (False, True):
                deliver = "input", "deliver", "delivery=T-1", "stock=south", "delivery.quantity=10"
                self.assertEqual(self.intent(*spec, *deliver)["reported_before"], repeated)
            self.assertEqual(self.intent(*spec, "status")["state"]["Stock"]["south"]["available"], 10)
            # An order that is too big stops the objective for all orders, but not the one for a single order.
            self.intent(*spec, "input", "receive", "order=E-huge", "order.sku=WIDGET", "order.quantity=99")
            self.intent(*spec, "input", "pay", "payment=P-2", "order=E-huge")
            self.assertIn("No legal plan", self.intent(*spec, "run", "fulfil_orders", *handlers, code=1))
            result = self.intent(*ship)
            self.assertEqual(
                result["executed"], ["reserve(order=D-new, stock=south)", "pack(order=D-new)", "ship(order=D-new)"]
            )
            self.assertEqual(tracking()["D-new"], "PARCEL-3")

            # What is shipped may be cleaned up, but not so soon.
            look = self.intent(*spec, "cleanup", "--unchanged-for", "0", "--dry-run")
            self.assertEqual(look["removed"], {"file_payment": ["P-1"], "close": ["A-small", "B-large", "D-new"]})
            self.assertEqual(
                self.intent(*spec, "cleanup", "--unchanged-for", "90")["removed"], {"file_payment": [], "close": []}
            )

            # A later run cancels the parcels, which the courier only knows by the recorded numbers.
            result = self.intent(*spec, "run", "recall_orders", *handlers)
            self.assertEqual(
                result["executed"], [f"cancel(order={order})" for order in ("A-small", "B-large", "D-new")]
            )
            world = json.loads(world_file.read_text())
            self.assertEqual([parcel["cancelled"] for parcel in world["parcels"].values()], [True, True, True])
            self.assertEqual(set(tracking().values()), {None})

    def test_ctrl_c_stops_the_command_and_leaves_the_step_open(self):
        self.script("slow", "open('started', 'w').close(); time.sleep(60); record()")
        self.load('command = ["./slow"]')
        with subprocess.Popen(
            self.arguments("run", "reserve_orders", "--handlers", str(self.file)), cwd=ROOT, stderr=subprocess.PIPE
        ) as process:
            deadline = time.monotonic() + 20
            while not (self.directory / "started").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            process.send_signal(signal.SIGINT)
            self.assertEqual((process.wait(20), process.stderr.read()), (130, b"Interrupted\n"))
        self.intent("resolve", "1", "not-done")  # would be refused if the command were still running
        self.assertEqual(self.world(), [])


if __name__ == "__main__":
    unittest.main()
