import json
import os
import random
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from intent_runtime import mcp, tools
from intent_runtime.commands import load_handlers
from intent_runtime.effects import Busy, Unclear, Unsettled, run_with_handlers
from intent_runtime.language import DomainError
from intent_runtime.runtime import Blocked, Outcome, achieved

from . import test_effects
from .test_effects import EffectsTestCase, ReturnsTestCase
from .test_mcp import SERVER

DONE, NOT_DONE = Outcome.DONE, Outcome.NOT_DONE
AT_ONCE = 'empty = "not-done"'  # the pretend server finds new things at once


class ToolsTestCase(EffectsTestCase):
    """Runs steps with tools of the pretend server, which writes what it really did in the ledger."""

    RETURNS = {}
    at_once = AT_ONCE  # for a check

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(mcp, "GRACE", 0.2)
        patch.start()
        self.addCleanup(patch.stop)

    def server(self, *quirks):
        return f"server = {json.dumps([sys.executable, str(SERVER), 'real', *quirks])}"

    def settings(self, name, *quirks, then="answer", extra="", check=None, returns=None):
        stock = ', stock = "stock.id"' if name == "reserve" else ""
        lines = [
            f"[{name}]",
            self.server(*quirks),
            'tool = "book"',
            f'arguments = {{ reference = "key", order = "order.id"{stock} }}',
            f'constants = {{ what = "{name}", then = "{then}" }}',
            self.RETURNS.get(name, "") if returns is None else returns,
            extra,
        ]
        if check is not None:
            lines += [
                f"[{name}.check]",
                'tool = "search"',
                'arguments = { reference = "key" }',
                'found = "parcels"',
                check,
            ]
        return "\n".join(lines) + "\n"

    def load(self, *args, check=None, **options):
        """Handlers that misbehave as asked when reserving, and not after that."""
        file = self.directory / "handlers.toml"
        tables = [self.settings("reserve", *args, check=check, **options)]
        tables += [self.settings(name, check=None if check is None else self.at_once) for name in ("pack", "ship")]
        file.write_text("".join(tables))
        return load_handlers(file, self.domain)

    def reserve(self, *args, error=None, says="", **options):
        """Reserve on a new database; returns the journal and the last attempt."""
        self.db = self.directory / f"{time.monotonic_ns()}.db"
        self.ledger.unlink(missing_ok=True)
        journal, handlers = self.open(), self.load(*args, **options)
        if error is None:
            run_with_handlers(journal, "reserve_orders", handlers)
        else:
            with self.assertRaisesRegex(error, says):
                run_with_handlers(journal, "reserve_orders", handlers)
        return journal, journal.attempts()[-1]

    def changed(self, old, new, settings=None):
        settings = settings or self.settings

        def changed(name, *args, **options):
            text = settings(name, *args, **options)
            if name == "reserve":
                self.assertIn(old, text)
                text = text.replace(old, new, 1)
            return text

        return changed


class ToolTests(ToolsTestCase):
    def test_steps_are_done_with_tools(self):
        for quirks in ((), ("old",)):
            with self.subTest(quirks):
                self.db, self.ledger = self.directory / f"{len(quirks)}.db", self.directory / "ledger"
                self.ledger.unlink(missing_ok=True)
                journal = self.open()
                run_with_handlers(journal, "fulfil_orders", self.load(*quirks))
                self.assertTrue(achieved(self.domain, journal.snapshot()[1], "fulfil_orders"))
                self.assertEqual([action for _, action in self.world()], self.recorded(journal))
                self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])
                self.assertEqual(journal.attempts()[0].command[-1], "tool=book")

    def test_what_each_ending_means(self):
        for then, error, says, happened in (
            ("refuse", Unsettled, "book failed: the depot is closed", 0),
            ("fail", Unsettled, "book failed: lost the connection", 1),
            ("stop", Unsettled, "stopped without answering: so long", 1),
        ):
            with self.subTest(then):
                self.reserve(then=then, error=error, says=says)
                self.assertEqual(len(self.world()), happened)
        _, attempt = self.reserve(
            then="refuse", extra='failure = "not-done"', error=Blocked, says="the depot is closed"
        )
        self.assertEqual(attempt.outcome, NOT_DONE)
        self.reserve(then="stop", extra='failure = "not-done"', error=Unsettled)  # not an error, but no answer

    def test_nothing_happened_before_the_call(self):
        for quirks, extra, says in (
            (("broken",), "", "the server stopped"),
            (("slow",), "timeout = 0.3", "timed out after 0.3 seconds"),
            (("endless",), "", "the list never ends"),
        ):
            with self.subTest(quirks):
                _, attempt = self.reserve(*quirks, extra=extra, error=Blocked, says=says)
                self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "handler"))
        self.assertEqual(self.world(), [])

    def test_a_check_has_to_find_exactly_one(self):
        for then, constants, outcome in (
            ("stop", "", DONE),
            ("stop", 'constants = { answer = "text" }', DONE),
            ("refuse", AT_ONCE, NOT_DONE),
            ("stop", AT_ONCE, DONE),
        ):
            with self.subTest(then, constants=constants):
                error = None if outcome is DONE else Blocked
                journal, _ = self.reserve(then=then, check=constants, error=error)
                self.assertEqual({(a.outcome, a.settled_by) for a in journal.attempts()}, {(outcome, "check")})
        for then, answer, says in (
            ("stop", "renamed", "could not tell: search did not return a list called 'parcels'"),
            ("refuse", "renamed", "could not tell: search did not return a list called 'parcels'"),
            ("refuse", "null", "could not tell: search did not return a list called 'parcels'"),
            ("stop", "twice", "could not tell: search found 2"),
            ("refuse", "refuse", "could not tell: search failed: log in first"),
        ):
            with self.subTest(then, answer=answer):
                constants = f'constants = {{ answer = "{answer}" }}'
                _, attempt = self.reserve(then=then, check=constants, error=Unsettled, says=says)
                self.assertIsNone(attempt.outcome)

    def test_a_check_that_cannot_be_done_says_nothing_about_the_step(self):
        says = "The check could not tell: could not start ./missing"
        self.reserve(then="refuse", check='server = ["./missing"]', error=Unsettled, says=says)

    def test_a_check_can_look_for_the_key_in_any_answer(self):
        key, listed = 'arguments = { reference = "key" }\nfound = "parcels"\n', 'found = "parcels"\n'
        for lookup, then, answer, says in (
            # In the whole answer: the key proves that it happened, and nothing proves that it didn't.
            ("", "stop", "log", None),
            ("", "stop", "similar", None),
            ("", "refuse", "log", "the key is not in the answer of search, which may not show everything"),
            ("", "refuse", "similar", "the key is not in the answer of search"),
            ("", "stop", "others", "the key is not in the answer of search"),
            # In a list: only what has the key in it counts.
            (key, "stop", "similar", None),
            (listed, "stop", "similar", None),
            (key, "stop", "others", "search only found things without the key"),
            (key, "refuse", "others", "search only found things without the key"),
            (key, "stop", "words", "search only found things without the key"),
            (key, "stop", "copied", "search found 2"),
            (key, "stop", "renamed", "did not return a list called 'parcels'"),
            (key, "refuse", "list", "could not tell: search found nothing, which may only mean that it is too early"),
            (key + 'empty = "not-done"\n', "refuse", "list", NOT_DONE),
            (key + 'empty = "unknown"\n', "refuse", "list", "could not tell: search found nothing"),
            (key + 'empty = "unknown"\n', "stop", "similar", None),
        ):
            settings = self.changed('arguments = { reference = "key" }\nfound = "parcels"', lookup)
            check = f'contains_key = true\nconstants = {{ answer = "{answer}" }}'
            with self.subTest(lookup, then=then, answer=answer), mock.patch.object(self, "settings", settings):
                if says is None:
                    journal, _ = self.reserve(then=then, check=check)
                    self.assertEqual({(a.outcome, a.settled_by) for a in journal.attempts()}, {(DONE, "check")})
                    self.assertEqual(len(self.world()), 2)
                elif says is NOT_DONE:
                    _, attempt = self.reserve(then=then, check=check, error=Blocked)
                    self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "check"))
                else:
                    _, attempt = self.reserve(then=then, check=check, error=Unsettled, says=says)
                    self.assertIsNone(attempt.outcome)

    def test_finding_nothing_proves_nothing_by_default(self):
        """With GitHub's search, which takes seconds to find a new issue, the other default made a second one."""
        for check in ("", 'empty = "unknown"'):
            with self.subTest(check):
                _, attempt = self.reserve(then="refuse", check=check, error=Unsettled, says="search found nothing")
                self.assertIsNone(attempt.outcome)
                self.reserve(then="stop", check=check)

    def asked(self):
        """How often the search was asked since the last time we looked."""
        file = self.directory / "asked"
        count = len(file.read_text().splitlines()) if file.exists() else 0
        file.unlink(missing_ok=True)
        return count

    def test_a_check_can_keep_looking(self):
        key, patient = "contains_key = true\n", "keep_looking = 60\n"
        with mock.patch.object(tools, "FIRST_WAIT", 0.01):
            for check, answer in (
                (key, "later"),  # first only similar things
                ("", "listed later"),  # first an empty list
                (AT_ONCE + "\n", "listed later"),  # which only counts at the end
                ("", "limited"),  # first an error, because it was asked too often
            ):
                with self.subTest(check, answer=answer):
                    check += patient + f'constants = {{ answer = "{answer}" }}'
                    journal, attempt = self.reserve(then="stop", check=check)
                    self.assertEqual({(a.outcome, a.settled_by) for a in journal.attempts()}, {(DONE, "check")})
                    self.assertEqual(self.asked(), 4)  # three times for the first step
                    self.assertEqual(len(self.world()), 2)

    def test_a_check_can_keep_looking_in_a_text(self):
        settings = self.changed('arguments = { reference = "key" }\nfound = "parcels"', "contains_key = true")
        check = 'keep_looking = 60\nconstants = { answer = "logged later" }'
        with mock.patch.object(tools, "FIRST_WAIT", 0.01), mock.patch.object(self, "settings", settings):
            self.reserve(then="stop", check=check)
        self.assertEqual(self.asked(), 4)

    def test_a_check_does_not_look_forever(self):
        patient = "keep_looking = 0.5\n"
        with mock.patch.object(tools, "FIRST_WAIT", 0.1):
            for check, answer in (("", "list"), ("", "refuse"), ("contains_key = true\n", "others")):
                with self.subTest(answer):
                    says = r"could not tell: search .*\. Looked \d times in 0.5 seconds"
                    check += patient + f'constants = {{ answer = "{answer}" }}'
                    self.reserve(then="refuse", check=check, error=Unsettled, says=says)
                    self.assertGreater(self.asked(), 1)
            _, attempt = self.reserve(then="refuse", check=patient + AT_ONCE, error=Blocked)
            self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "check"))
            self.assertGreater(self.asked(), 1)

    def test_a_check_does_not_wait_for_nothing(self):
        patient = "keep_looking = 60\n"
        clock = mock.Mock(monotonic=time.monotonic, sleep=mock.Mock(side_effect=AssertionError("it waited")))
        with mock.patch.object(tools, "time", clock):
            self.reserve(then="stop", check=patient)  # found at once
            for answer, says in (("renamed", "did not return a list"), ("twice", "search found 2")):
                check = patient + f'constants = {{ answer = "{answer}" }}'
                self.reserve(then="stop", check=check, error=Unsettled, says=f"{says}((?!Looked).)*$")
            check = patient + 'server = ["./missing"]'
            self.reserve(then="stop", check=check, error=Unsettled, says="could not start ./missing")

    def test_it_looks_less_and_less_often(self):
        """Some services allow very few searches: GitHub, ten a minute."""
        for seconds, expected in ((0, []), (0.5, [0.5]), (30, [1, 2, 4, 8, 15]), (60, [1, 2, 4, 8, 15, 15, 15])):
            clock, waits = [1000.0], []

            def sleep(seconds, clock=clock, waits=waits):
                waits.append(seconds)
                clock[0] += seconds

            lookup = mock.Mock(side_effect=Unclear("busy"))
            lookup.call = lookup
            look_up = tools.LookUp(lookup, keep_looking=seconds)
            with (
                self.subTest(seconds),
                mock.patch.object(tools, "time", mock.Mock(monotonic=lambda clock=clock: clock[0], sleep=sleep)),
                self.assertRaisesRegex(Unclear, "^busy" + (f". Looked {len(expected) + 1} times" if expected else "$")),
            ):
                look_up(None)
            self.assertEqual(waits, expected)

    def test_errors_leave_out_what_the_server_said_before_the_call(self):
        log = "INFO starting"
        for quirks, options, error, says in (
            (("chatty",), {"then": "stop"}, Unsettled, "stopped without answering: so long$"),
            (("chatty",), {"then": "late", "extra": "timeout = 2"}, Unsettled, "timed out after 2 seconds$"),
        ):
            with self.subTest(quirks, **options):
                _, attempt = self.reserve(*quirks, **options, error=error)
                self.assertRegex(attempt.error, says)
                self.assertNotIn(log, attempt.error)
        # If it never got to the call, that is all there is to go by.
        _, attempt = self.reserve("chatty", "broken", error=Blocked)
        self.assertRegex(attempt.error, f"the server stopped.*: {log}\n")
        # A mistake in the handlers file is not the fault of the server.
        with mock.patch.object(self, "settings", self.changed('"book"', '"boook"')):
            _, attempt = self.reserve("chatty", error=Blocked)
        self.assertRegex(attempt.error, "has no tool 'boook', only: book, search$")

    def test_a_check_can_be_a_command_and_the_other_way_around(self):
        answer = f"check = [{json.dumps(sys.executable)}, '-c', 'print(\"done\")']"
        _, attempt = self.reserve(then="stop", extra=answer)
        self.assertEqual(attempt.settled_by, "check")
        file = self.directory / "handlers.toml"
        server = json.dumps([sys.executable, str(SERVER), "real"])
        script = (
            "import json, sys; step = json.load(sys.stdin); "
            "print(json.dumps([step['key'], '']), file=open('ledger', 'a')); sys.exit(1)"
        )
        file.write_text(
            f"[reserve]\ncommand = [{json.dumps(sys.executable)}, '-c', {json.dumps(script)}]\n"
            f'[reserve.check]\nserver = {server}\ntool = "search"\n'
            'arguments = { reference = "key" }\nfound = "parcels"\n'
            "[pack]\nrecord_only = true\n[ship]\nrecord_only = true\n"
        )
        self.db = self.directory / "other.db"
        journal = self.open()
        run_with_handlers(journal, "reserve_orders", load_handlers(file, self.domain))
        self.assertEqual({a.settled_by for a in journal.attempts()}, {"check"})

    def test_arguments_can_be_combined(self):
        for wanted, expected in (
            ('"order.quantity"', 2),
            ('"{order.quantity}"', "2"),
            ('"{order.paid}, {stock.available}"', "true, 2"),
            ('"{{{key}}} {{}} {order.sku}{order.sku}"', "{KEY} {} WIDGETWIDGET"),
            ('["order.id", "order.stock", "no. {order.id}"]', ["A-small", None, "no. A-small"]),
            ('{ "a b" = [["order.paid"]], "{key}" = "key" }', {"a b": [[True]], "{key}": "KEY"}),
        ):
            with self.subTest(wanted), mock.patch.object(self, "settings", self.changed('"order.id"', wanted)):
                self.reserve()
                key, action = self.world()[0]
                self.assertEqual(action, f"reserve(order={expected}, stock=south)".replace("KEY", key))

    def test_values_are_not_filled_in_again(self):
        self.seed["Order"]["A-small"]["sku"] = "{key} }{"
        for stock in self.seed["Stock"].values():
            stock["sku"] = "{key} }{"
        self.seed["Order"]["B-large"]["paid"] = False
        with mock.patch.object(self, "settings", self.changed('"order.id"', '"<{order.sku}>"')):
            self.reserve()
        self.assertIn("order=<{key} }{>", self.world()[0][1])

    def test_an_empty_field_is_never_part_of_a_text(self):
        for wanted in ('"at {order.stock}"', '["at {order.stock}"]'):
            with self.subTest(wanted), mock.patch.object(self, "settings", self.changed('"order.id"', wanted)):
                _, attempt = self.reserve(error=Blocked, says="order.stock is empty, so it can't be part of a text")
                self.assertEqual((attempt.outcome, self.world()), (NOT_DONE, []))

    def test_a_check_finds_a_key_inside_a_text(self):
        text = '{ reference = "{order.sku} ({key})" }'
        settings = self.changed('reference = "key"', 'reference = "{order.sku} ({key})"')
        with mock.patch.object(self, "settings", settings):
            # It looks for the key alone, and this search only compares whole values.
            self.reserve(then="stop", check="", error=Unsettled, says="search found nothing")
        both = self.changed('{ reference = "key" }', text, settings)
        with mock.patch.object(self, "settings", both):
            journal, attempt = self.reserve(then="stop", check="")
        self.assertEqual({a.settled_by for a in journal.attempts()}, {"check"})
        self.assertEqual([key for key, _ in self.world()], [f"WIDGET ({a.key})" for a in journal.attempts()])

    def test_a_hint_can_only_make_intent_more_careful(self):
        for quirk, extra, says in (
            ("writes", "read_only = true", "says that 'book' is not read-only"),
            ("once", "idempotent = true", "says that 'book' is not idempotent"),
        ):
            with self.subTest(quirk):
                self.reserve(quirk, extra=extra, error=Blocked, says=says)
                self.assertEqual(self.world(), [])
                self.reserve(extra=extra)  # no hint is no contradiction
                self.reserve(quirk)
        self.reserve("once", "looks", extra="idempotent = true")  # reading twice is fine
        self.reserve("meddles", check="", error=Blocked, says="says that 'search' is not read-only")
        # "Read-only" from the server alone does not make an unclear step safe to repeat.
        self.reserve("looks", then="stop", error=Unsettled)

    def test_mistakes_are_found_before_the_tool_is_called(self):
        for old, new, says in (
            ('"book"', '"boook"', "has no tool 'boook', only: book, search"),
            ('reference = "key"', 'order_id = "key"', "'book' also needs: reference"),
            ("then =", "thne =", "'book' has no argument 'thne'"),
            ('tool = "search"', 'tool = "find"', "has no tool 'find'"),
            ('{ reference = "key" }', '{ refrence = "key" }', "'search' has no argument 'refrence'"),
            ('found = "parcels"', 'found = "parcel"', "'search' does not return 'parcel'"),
        ):
            with self.subTest(new), mock.patch.object(self, "settings", self.changed(old, new)):
                self.reserve("precise", check="", error=Blocked, says=says)
                self.assertEqual(self.world(), [])

    def test_a_check_cannot_look_for_a_key_that_was_not_sent(self):
        """It would never find anything, and a step that was done would count as not done."""
        file = self.directory / "handlers.toml"
        server = json.dumps([sys.executable, str(SERVER), "real"])
        key, order = '{ reference = "key" }', '{ reference = "order.id" }'

        def load(step, check, kind=f"server = {server}\ntool = 'book'", other=""):
            arguments = f"arguments = {step}" if step else ""
            file.write_text(
                f"[reserve]\n{kind}\n{arguments}\nidempotent = true\n"
                f"[reserve.check]\n{other}\ntool = 'search'\narguments = {check}\nfound = 'parcels'\n"
            )
            return load_handlers(file, self.domain)

        for step in (order, "", '{ reference = "order.id", note = "order.sku" }'):
            for other in ("", 'server = ["elsewhere"]'):
                with (
                    self.subTest(step, other=other),
                    self.assertRaisesRegex(DomainError, "reserve: check looks for the key, but book is not given it"),
                ):
                    load(step, key, other=other)
            with self.subTest(step), self.assertRaisesRegex(DomainError, "check looks for the key, but book"):
                load(step, order, other="contains_key = true")  # which looks for the key as well
        load(key, key)
        load(key, order, other="contains_key = true")
        load('{ reference = "order.id", note = "key" }', key)  # under any name
        for sent in ('"{order.id} ({key})"', '["order.id", "key"]', '[{ note = "{key}" }]'):
            load(f"{{ reference = {sent} }}", key)
            with self.assertRaisesRegex(DomainError, "check looks for the key"):
                load(order, f"{{ reference = {sent} }}")
        load(key, order)
        load(order, order)  # something else may be just as good, such as one parcel per order
        load("", key, kind='command = ["./ship"]', other=f"server = {server}")  # we can't see what a command sends

    def test_mistakes_in_the_handlers_file(self):
        for old, new, says in (
            ("[reserve]", '[reserve]\ncommand = ["x"]', "can only have one of these: command, server"),
            ("server = ", "servr = ", "needs a command, a server"),
            ("server = [", "server = [3, ", "server must be a list of strings"),
            ("tool = ", "tol = ", "unknown settings: tol"),
            ('tool = "book"', "", "tool must be the name of a tool"),
            ("arguments = {", "arguments = 3 # {", "arguments must be a table"),
            ('"order.id"', "3", "argument order: 3 does not come from the step"),
            ('"order.id"', "[]", r"argument order: \[\] does not come from the step"),
            ('"order.id"', '["order.id", true]', "argument order: True does not come from the step"),
            ('"order.id"', '[{ a = "" }]', "argument order: has no value yet"),
            ('"order.id"', '["order.id", "bug"]', "argument order: 'bug' is not key, or a field"),
            ('"order.id"', '{ a = "order.ID" }', "argument order: 'order.ID' is not key, or a field"),
            ('"order.id"', '"no. {order.ID}"', "argument order: 'order.ID' is not key, or a field"),
            ('"order.id"', '"no. { order.id }"', "argument order: ' order.id ' is not key, or a field"),
            ('"order.id"', '"no. {}"', "argument order: '' is not key, or a field"),
            ('"order.id"', '"no. {order.id"', "argument order: .* has a brace without a partner"),
            ('"order.id"', '"order.id}"', "argument order: .* has a brace without a partner"),
            ('"order.id"', '"no. {key} order.id}"', "argument order: .* has a brace without a partner"),
            ('"order.id"', '"{{order.id}}"', "argument order: .* is a fixed value, which goes in constants"),
            ('"order.id"', '"order.ID"', "argument order: 'order.ID' is not key, or a field such as order.id"),
            ('"order.id"', '"pending"', "argument order: 'pending' is not key"),
            ("what = ", "order = ", "in both arguments and constants: order"),
            ("what = ", "when = 2027-01-01, what = ", "constants can't contain dates"),
            ("what = ", "much = inf, what = ", "constants can't contain dates"),
            ("constants = {", "constants = 3 # {", "constants must be a table"),
            ("constants", 'returns = { "order.sku" = "sku" }\nconstants', "reserve does not return order.sku"),
            ("constants", 'found = "x"\nconstants', "unknown settings: found"),
            ('found = "parcels"', "", "check: needs found"),
            ('found = "parcels"', "contains_key = false", "check: needs found"),
            ('found = "parcels"', "found = 3", "check: found must be the place of a list"),
            (
                'found = "parcels"',
                'found = "parcels"\ncontains_key = "yes"',
                "check: contains_key must be true or false",
            ),
            ('found = "parcels"', 'found = "parcels"\nempty = "done"', "check: empty must be"),
            ('found = "parcels"', 'found = "parcels"\nkeep_looking = 0', "check: keep_looking must be a number of sec"),
            (
                'found = "parcels"',
                'found = "parcels"\nkeep_looking = "5"',
                "check: keep_looking must be a number of sec",
            ),
            ("[reserve.check]", "keep_looking = 5\n[reserve.check]", "unknown settings: keep_looking"),
            (
                'found = "parcels"',
                "contains_key = true",
                "check: contains_key needs found if the tool is given the key",
            ),
            ('found = "parcels"', 'contains_key = true\nempty = "unknown"', "check: empty can only be used with found"),
            ('found = "parcels"', "contains_key = true\nreturns = {}", "check: returns can only be used with found"),
            ('found = "parcels"', 'found = "parcels"\ntimeout = 3', "check: unknown settings: timeout"),
            ('{ reference = "key" }', '{ reference = "ky" }', "argument reference: 'ky' is not key"),
            ("[reserve.check]", "read_only = true\n[reserve.check]", "a read-only step needs no check"),
        ):
            with (
                self.subTest(new),
                mock.patch.object(self, "settings", self.changed(old, new)),
                self.assertRaisesRegex(DomainError, f"handlers.toml: reserve: .*{says}"),
            ):
                self.load(check="")
        file = self.directory / "handlers.toml"
        file.write_text('[reserve]\ncommand = ["x"]\ncheck = { tool = "search", found = "." }')
        with self.assertRaisesRegex(DomainError, "check: needs a server or a url"):
            load_handlers(file)


class StillRunningTests(ToolsTestCase):
    def test_a_tool_that_takes_too_long_does_not_finish_unseen(self):
        """What went wrong with a script around MCP's own library: two parcels shipped, and none recorded."""
        journal, attempt = self.reserve(
            then="late", extra="timeout = 2", check=AT_ONCE, error=Blocked, says="timed out after 2"
        )
        self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "check"))
        (self.directory / "go").touch()
        time.sleep(0.3)
        self.assertEqual(self.world(), [])
        run_with_handlers(journal, "reserve_orders", self.load(check=""))
        self.assertEqual(len(self.world()), 2)

    def test_a_child_that_gets_away_still_counts_as_running(self):
        journal, attempt = self.reserve(then="hide", extra="timeout = 2", check="", error=Busy)
        self.assertIsNone(attempt.outcome)
        deadline = time.monotonic() + 20
        while True:
            try:
                run_with_handlers(journal, "reserve_orders", self.load(check=""))
                break
            except Busy:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.1)
        self.assertEqual([(a.outcome, a.settled_by) for a in journal.attempts()][0], (DONE, "check"))
        self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])

    def test_intent_dies_during_a_call(self):
        self.load(then="late", check="")
        (self.directory / "spec.intent").write_text(self.source)
        (self.directory / "spec.seed.json").write_text(json.dumps(self.seed))
        options = [
            "--spec",
            "spec.intent",
            "--db",
            str(self.db),
            "run",
            "reserve_orders",
            "--handlers",
            "handlers.toml",
        ]
        process = subprocess.Popen(
            [sys.executable, "-m", "intent_runtime", *options],
            cwd=self.directory,
            env=os.environ | {"PYTHONPATH": str(SERVER.parent.parent)},
        )
        deadline = time.monotonic() + 20
        while not (self.directory / "busy").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        process.send_signal(signal.SIGKILL)
        process.wait()
        journal = self.open()
        with self.assertRaises(Busy):
            run_with_handlers(journal, "reserve_orders", self.load(check=""))
        (self.directory / "go").touch()
        while True:
            try:
                run_with_handlers(journal, "reserve_orders", self.load(check=""))
                break
            except Busy:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
        self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts() if a.outcome is DONE])
        self.assertEqual(len(self.world()), 2)


class ToolCrashTests(ToolsTestCase, test_effects.CrashTests):
    """Kill Intent before database statements and around calls, as for other handlers, but not at every point."""

    def modes(self):
        return {"check": self.load(check=self.at_once)}

    def fresh_world(self, name):
        self.directory = self.directory / name
        self.directory.mkdir()
        self.db, self.ledger = self.directory / "intent.db", self.directory / "ledger"

    def test_every_single_crash(self):
        top = self.directory
        for point in range(1, 200, 3):
            self.directory = top
            self.fresh_world(str(point))
            if self.run_and_die("reserve_orders", self.modes()["check"], point) == 0:
                break
            with self.subTest(point=point):
                self.assert_recovers("reserve_orders", "check", self.modes()["check"])
        self.assertGreater(point, 30)

    def test_repeated_crashes_including_during_recovery(self):
        rng = random.Random(0)
        for _ in range(8):
            self.run_and_die("fulfil_orders", self.modes()["check"], rng.randint(1, 50))
        self.assert_recovers("fulfil_orders", "check", self.modes()["check"])


class ReturnedValueToolTests(ReturnsTestCase, ToolsTestCase):
    """Reservations return order.confirmation, an int."""

    RETURNS = {
        "reserve": 'returns = { "order.confirmation" = "parcel.number" }',
        "ship": 'returns = { "order.tracking" = "parcel.text" }',
    }

    def confirmations(self, journal):
        return [order["confirmation"] for order in journal.snapshot()[1]["Order"].values() if order["confirmation"]]

    def test_values_come_from_the_place_that_was_named(self):
        journal, _ = self.reserve()
        self.assertEqual(sorted(self.confirmations(journal)), [1, 2])

    def test_a_missing_value_leaves_the_step_open(self):
        for then, says in (("forget", "order.confirmation is missing"), ("misspell", "is 'one', not int")):
            with self.subTest(then):
                _, attempt = self.reserve(then=then, error=Unsettled, says=says)
                self.assertTrue(attempt.lacks_value)
                # A check that only finds the step does not help, and one that also finds the number does.
                self.reserve(then=then, check="", error=Unsettled, says=says)
                check = 'returns = { "order.confirmation" = "parcels.0.number" }'
                journal, attempt = self.reserve(then=then, check=check)
                self.assertEqual(attempt.settled_by, "check")
                self.assertEqual(sorted(self.confirmations(journal)), [1, 2])

    def test_values_come_from_the_item_with_the_key(self):
        """And not from the first one in the list, which is the parcel of somebody else."""
        check = (
            'contains_key = true\nconstants = { answer = "similar" }\n'
            'returns = { "order.confirmation" = "parcels.0.number" }'
        )
        journal, _ = self.reserve(then="stop", check=check)
        self.assertEqual(sorted(self.confirmations(journal)), [1, 2])

    def test_a_text_proves_the_step_but_has_no_value(self):
        settings = self.changed('arguments = { reference = "key" }\nfound = "parcels"', "contains_key = true")
        with mock.patch.object(self, "settings", settings):
            check = 'constants = { answer = "log" }'
            _, attempt = self.reserve(then="stop", check=check, error=Unsettled, says="was done, but a value")
        self.assertTrue(attempt.lacks_value)

    def test_every_value_needs_a_place(self):
        with self.assertRaisesRegex(DomainError, "returns has to say where to find order.confirmation"):
            self.load(returns="")
        with self.assertRaisesRegex(DomainError, "reserve does not return order.sku"):
            self.load(check='returns = { "order.sku" = "sku" }')


if __name__ == "__main__":
    unittest.main()
