"""MCP servers at an address on the web, in handlers and in drafts: what is different from a server that we start."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import tomllib
import unittest
from dataclasses import replace
from unittest import mock

from intent_runtime import tools
from intent_runtime.commands import load_handlers
from intent_runtime.effects import Unsettled, run_with_handlers
from intent_runtime.language import DomainError
from intent_runtime.runtime import Blocked, Outcome, achieved

from . import test_tools
from .test_drafts import CommandCase, finished
from .test_tools import AT_ONCE, SERVER, ToolsTestCase
from .test_web import TOKEN, WebServers

DONE, NOT_DONE = Outcome.DONE, Outcome.NOT_DONE
PATIENT = "keep_looking = 60\n"


class OnTheWeb(WebServers, ToolsTestCase):
    """Servers for the handlers file. Each keeps running until the end of the test, as they would on the web."""

    at_once = "keep_looking = 0.01\n" + AT_ONCE
    token = None  # the command

    def setUp(self):
        super().setUp()
        self.urls = {}

    def url(self, *quirks):
        where = (self.directory, *quirks)
        if where not in self.urls:
            running = self.running("real", *quirks)
            self.urls[where] = running.__enter__()
            self.addCleanup(running.__exit__, None, None, None)
        return self.urls[where]

    def server(self, *quirks):
        token = "" if self.token is None else f"\ntoken = {json.dumps(self.token)}"
        return f'url = "{self.url(*quirks)}"{token}'

    def look_often(self):
        patch = mock.patch.object(tools, "FIRST_WAIT", 0.01)
        patch.start()
        self.addCleanup(patch.stop)


class ServerTests(OnTheWeb):
    def test_steps_are_done_with_tools(self):
        self.token = ["cat", "token"]  # in the directory of the handlers file
        (self.directory / "token").write_text(f"{TOKEN}\n")
        for quirks in (("login",), ("login", "old"), ("login", "stream")):
            with self.subTest(quirks):
                self.db = self.directory / f"{quirks[-1]}.db"
                self.ledger.unlink(missing_ok=True)
                journal = self.open()
                run_with_handlers(journal, "fulfil_orders", self.load(*quirks))
                self.assertTrue(achieved(self.domain, journal.snapshot()[1], "fulfil_orders"))
                self.assertEqual([action for _, action in self.world()], self.recorded(journal))
                self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])
                self.assertEqual({r["headers"]["Authorization"] for r in self.received()}, {f"Bearer {TOKEN}"})

    def test_what_is_recorded_has_no_secrets(self):
        self.token = ["echo", TOKEN]
        secret = self.changed('/mcp"', '/mcp/s3cret-path?key=s3cret-key"')
        with mock.patch.object(self, "settings", secret):
            journal, attempt = self.reserve("login")
            self.assertEqual(attempt.command, (self.url("login").removesuffix("/mcp"), "tool=book"))
            with mock.patch.object(self, "settings", self.changed('"book"', '"echo token"', secret)):
                self.reserve("login", error=Blocked)
        for file in self.directory.glob("*.db*"):
            self.assertNotIn(b"s3cret", file.read_bytes())

    def test_without_a_token_nothing_happens(self):
        secret, python = "s3cret-word", sys.executable
        for token, says in (
            ([f"./{secret}"], "could not start the token command: No such file"),
            (["sh", "-c", f"echo {secret}; echo log in first >&2; exit 3"], "failed with exit code 3: log in first$"),
            (["sh", "-c", f"echo {secret}; kill -9 $$"], "the token command was killed by signal 9$"),
            ([python, "-c", f"print('{secret}', flush=True); import time; time.sleep(60)"], "timed out after 0.7 sec"),
            (["true"], "the token is empty"),
            (["echo", f"{secret} {secret}"], "the token is empty, or has characters in it that can't be sent"),
            (["printf", r"\377"], "the token is empty, or has characters"),
            (["echo", secret], "127.0.0.1: the server did not accept the token"),
            (None, "127.0.0.1: the server wants a token"),
        ):
            with self.subTest(token):
                self.token = token
                _, attempt = self.reserve("login", extra="timeout = 0.7", error=Blocked, says=says)
                self.assertEqual((attempt.outcome, attempt.settled_by), (NOT_DONE, "handler"))
                self.assertNotIn(secret, attempt.error)
                self.assertEqual(len(self.received()) > 0, "127.0.0.1" in says)
        self.assertEqual(self.world(), [])

    def test_one_time_limit_for_the_token_and_the_server(self):
        self.token = ["sh", "-c", "sleep 1; echo token"]
        started = time.monotonic()
        self.reserve("deaf", extra="timeout = 2", error=Blocked, says="timed out after 2 seconds")
        self.assertLess(time.monotonic() - started, 2.9)

    def test_what_a_token_command_leaves_running_is_not_the_step(self):
        """Such as the agent of a password manager, which stays for hours."""
        self.token = ["sh", "-c", "sleep 8 & echo token"]
        started = time.monotonic()
        _, attempt = self.reserve(then="hang up", check="")
        self.assertEqual(attempt.settled_by, "check")
        self.assertLess(time.monotonic() - started, 7)

    def test_a_token_only_goes_where_it_was_meant_to(self):
        self.token = ["echo", TOKEN]
        other = self.url("other")
        for own, sent in (
            ("", TOKEN),
            (f'url = "{other}"', None),
            (f'url = "{other}"\ntoken = ["echo", "another"]', "another"),
        ):
            with self.subTest(own):
                self.reserve(then="hang up", check=own)
                tokens = {"book": set(), "search": set()}
                for request in self.received():
                    if request["method"] == "tools/call":
                        name = request["message"]["params"]["name"]
                        tokens[name].add(request["headers"].get("Authorization"))
                self.assertEqual(tokens, {"book": {f"Bearer {TOKEN}"}, "search": {sent and f"Bearer {sent}"}})

    def test_what_each_ending_means(self):
        for then, extra, error, says, outcome, happened in (
            ("hang up", "", Unsettled, "the server hung up before the end of its answer", None, 1),
            ("hang up", 'failure = "not-done"', Unsettled, "the server hung up", None, 1),
            ("late", "timeout = 1", Unsettled, "timed out after 1 seconds", None, 0),
            ("refuse", "", Unsettled, "book failed: the depot is closed", None, 0),
            ("refuse", 'failure = "not-done"', Blocked, "book failed: the depot is closed", NOT_DONE, 0),
        ):
            with self.subTest(then, extra=extra):
                _, attempt = self.reserve(then=then, extra=extra, error=error, says=says)
                self.assertEqual((attempt.outcome, len(self.world())), (outcome, happened))
        with mock.patch.object(self, "settings", self.changed('"book"', '"boook"')):
            self.reserve(error=Blocked, says="the server has no tool 'boook'")

    def test_a_check_looks_again_after_a_broken_connection(self):
        """What lost the answer often makes the first looks fail too. A server that we start has no such excuse."""
        self.look_often()
        says = "could not tell: .*the server answered 503 .*: try later"
        self.reserve(then="trouble", check="", error=Unsettled, says=says)
        for check in (PATIENT, PATIENT + AT_ONCE):
            with self.subTest(check):
                journal, _ = self.reserve("fresh", then="trouble", check=check)
                self.assertEqual({(a.outcome, a.settled_by) for a in journal.attempts()}, {(DONE, "check")})
                self.assertEqual(len(self.world()), 2)
        # At the end of the time, a server that can't be reached is not an empty list.
        gone = 'url = "http://127.0.0.1:1/mcp"\nkeep_looking = 0.1\n'
        says = "could not tell: could not connect to 127.0.0.1: .*Looked .* times in 0.1 seconds"
        self.reserve("fresh", then="hang up", check=gone + AT_ONCE, error=Unsettled, says=says)
        # A mistake in the settings does not pass.
        with mock.patch.object(tools, "FIRST_WAIT", 60):
            wrong = self.changed('tool = "search"', 'tool = "serch"')
            with mock.patch.object(self, "settings", wrong):
                other = f'url = "{self.url("other")}"\n' + PATIENT
                self.reserve("fresh", then="hang up", check=other, error=Unsettled, says="has no tool 'serch'")

    def test_mistakes_in_the_handlers_file(self):
        address = self.url()
        for old, new, says in (
            ("url = ", 'server = ["x"]\nurl = ', "can only have one of these: server, url"),
            ("url = ", 'command = ["x"]\nurl = ', "can only have one of these: command, url"),
            (f'url = "{address}"', "url = 3", "url must be an address, such as"),
            (address, "http://example.com/s3cret", "url: the address must start with https://, unless"),
            (address, "https://me:s3cret@example.com", "url: the address can't have a user name or password"),
            (
                "tool = ",
                'token = "s3cret"\ntool = ',
                r'token must be a list of strings, such as \["gh", "auth", "token"',
            ),
            (f'url = "{address}"', 'server = ["x"]\ntoken = ["x"]', "token needs a url next to it"),
            (f'url = "{address}"', 'token = ["x"]', "needs a command, a server, a url, or"),
            ("[reserve.check]", '[reserve.check]\ntoken = ["x"]', "check: token needs a url next to it"),
            ("[reserve.check]", '[reserve.check]\nurl = "x"', "check: url: the address must start with https://"),
            (
                "[reserve.check]",
                '[reserve.check]\nurl = "https://x.org"\nserver = ["x"]',
                "check: can only have one of these: server, url",
            ),
            ('{ reference = "key", ', '{ reference = "order.id", ', "check looks for the key, but book is not given"),
        ):
            with (
                self.subTest(new),
                mock.patch.object(self, "settings", self.changed(old, new)),
                self.assertRaisesRegex(DomainError, f"handlers.toml: reserve: .*{says}") as caught,
            ):
                self.load(check="")
            self.assertNotIn("s3cret", str(caught.exception))


class StillWorkingTests(OnTheWeb):
    """We can only hang up. Trials with MCP's own library showed that many tools then finish what they are doing."""

    def test_finding_nothing_at_once_is_not_believed(self):
        with self.assertRaisesRegex(DomainError, 'reserve: check: empty = "not-done" needs keep_looking if the step'):
            self.load(check=AT_ONCE)
        self.load(check=AT_ONCE + "\nkeep_looking = 5")
        self.load(check="")
        # Another server for the check makes no difference, and a step that we can stop does.
        other = f"server = {json.dumps([sys.executable, str(SERVER), 'real'])}\n"
        with self.assertRaisesRegex(DomainError, "needs keep_looking"):
            self.load(check=other + AT_ONCE)
        with mock.patch.object(self, "server", lambda *_: other):
            self.load(check=f'url = "{self.url()}"\n{AT_ONCE}')

    def test_a_step_that_happens_after_we_hung_up_is_found(self):
        self.look_often()
        for quirks in ((), ("old",)):
            with self.subTest(quirks):
                (self.directory / "asked").unlink(missing_ok=True)
                check = PATIENT + AT_ONCE
                journal, _ = self.reserve(*quirks, then="overdue", extra="timeout = 1", check=check)
                self.assertEqual((journal.attempts()[0].outcome, journal.attempts()[0].settled_by), (DONE, "check"))
                self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])
                self.assertEqual(len(self.world()), 2)

    def test_why_the_rule_is_there(self):
        """Without it, one order gets two parcels, and Intent records none."""
        handlers = self.load(then="overdue", extra="timeout = 1", check=AT_ONCE + "\nkeep_looking = 5")
        reserve = handlers["reserve"]
        handlers["reserve"] = replace(reserve, check=replace(reserve.check, keep_looking=0), retries=1)
        journal = self.open()
        with self.assertRaises(Blocked):
            run_with_handlers(journal, "reserve_orders", handlers)
        deadline = time.monotonic() + 20
        while len(self.world()) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        self.assertEqual(len({action for _, action in self.world()}), 1)
        self.assertEqual([a.outcome for a in journal.attempts()], [NOT_DONE, NOT_DONE])

    def test_intent_dies_during_a_call(self):
        """There is no lock to show that a server on the web is still busy, so the next run has to look for it."""
        self.look_often()
        self.load(then="late", check=PATIENT + AT_ONCE)
        (self.directory / "spec.intent").write_text(self.source)
        (self.directory / "spec.seed.json").write_text(json.dumps(self.seed))
        options = ["--spec", "spec.intent", "--db", str(self.db), "run", "reserve_orders"]
        process = subprocess.Popen(
            [sys.executable, "-m", "intent_runtime", *options, "--handlers", "handlers.toml"],
            cwd=self.directory,
            env=os.environ | {"PYTHONPATH": str(SERVER.parent.parent)},
        )
        deadline = time.monotonic() + 20
        while not (self.directory / "busy").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        process.send_signal(signal.SIGKILL)
        process.wait()
        self.assertEqual(self.world(), [])
        timer = threading.Timer(0.5, (self.directory / "go").touch)
        timer.start()
        self.addCleanup(timer.join)
        journal = self.open()
        run_with_handlers(journal, "reserve_orders", self.load(check=PATIENT + AT_ONCE))
        self.assertEqual([a.settled_by for a in journal.attempts()], ["check", "handler"])
        self.assertEqual([key for key, _ in self.world()], [a.key for a in journal.attempts()])


class ServerCrashTests(OnTheWeb, test_tools.ToolCrashTests):
    """The same crashes as for a server that we start."""


class DraftTests(WebServers, CommandCase):
    def test_a_draft_from_an_address(self):
        for quirks in (("real", "login"), ("real", "login", "old")):
            with self.subTest(quirks), self.running(*quirks) as url:
                text = self.draft(url, "echo", TOKEN)
                methods = self.methods()
                self.assertIn("tools/list", methods)
                self.assertNotIn("tools/call", methods)
                self.assertEqual(tomllib.loads(text), {})
                self.assertIn("Intent can't stop\n#   this server", text)
                self.assertNotIn("always finds new things at once", text)
                text = finished(text, "ship", "ship")
                about = {"url": url, "token": ["echo", TOKEN]}
                drafted = tomllib.loads(text)["ship"]
                self.assertEqual(drafted, drafted | about | {"tool": "book"})
                self.assertEqual(drafted["check"], drafted["check"] | about | {"tool": "search"})
                file = self.directory / "handlers.toml"
                file.write_text(text.replace('= ""', '= "key"').replace('found = "key"', 'found = "parcels"'))
                self.assertEqual(list(load_handlers(file)), ["ship"])

    def test_without_a_token(self):
        with self.running("real") as url:
            self.assertEqual(finished(self.draft(url)).count(f'url = "{url}"\ntool = '), 2)
        self.assertIn(f'#server = ["{sys.executable}"', self.draft(sys.executable, SERVER))

    def test_errors(self):
        with self.running("login") as url:
            self.assertIn("Error: 127.0.0.1: the server wants a token", self.draft(url, code=1))
            self.assertIn("the server did not accept the token", self.draft(url, "echo", "wrong", code=1))
            self.received()
            says = self.draft(url, "sh", "-c", "echo log in first >&2; exit 1", code=1)
            self.assertEqual(says, "Error: the token command failed with exit code 1: log in first\n")
            self.assertEqual(self.received(), [])
        says = self.draft("http://example.com/s3cret", "touch", "ran", code=1)
        self.assertEqual(says, "Error: the address must start with https://, unless it is on this computer\n")
        self.assertFalse((self.directory / "ran").exists())
        self.assertIn("must start with https://", self.draft("ftp://example.com", code=1))


if __name__ == "__main__":
    unittest.main()
