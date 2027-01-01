"""Real steps: run a handler for each action, and never lose track of whether it happened.

The journal and the outside world cannot change in one atomic step. So each attempt is recorded before its
handler runs and closed afterwards. If the process dies in between, the open attempt shows that the step may
or may not have happened, and nothing else runs until that is settled. DESIGN-v0.3.md explains why.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .language import DomainError, require
from .runtime import Action, Attempt, Journal, Outcome, run, transition


class NotDone(Exception):
    """Raise this from a handler when the step definitely did not happen."""


class Unclear(Exception):
    """Raise this from a handler when the step may or may not have happened. Any other exception means the same."""


class StepFailed(DomainError):
    """A real step did not happen. The state is unchanged."""

    def __init__(self, attempt: Attempt, reason: str | None):
        super().__init__(f"{attempt.action} was not done: {reason or 'no reason given'}")
        self.attempt = attempt


class Unsettled(DomainError):
    """A real step may or may not have happened, and only a person can find out."""

    def __init__(self, attempt: Attempt):
        reason = attempt.error or "the run stopped before its outcome was recorded"
        super().__init__(
            f"Attempt {attempt.id}, {attempt.action}, may or may not have happened. "
            f"Find out which, then resolve it as done or not-done. What is known: {reason}"
        )
        self.attempt = attempt


class Busy(DomainError):
    """Another run, or a process it started, is still working on this database."""


@dataclass(frozen=True)
class Step:
    """What a handler is given. The records and changes are copies, so changing them has no effect."""

    key: str  # identifies this operation: send it along, so the other system can recognise a repeat
    action: Action
    records: dict[str, dict[str, Any]]  # parameter name -> the record it is bound to, including its "id"
    changes: list[dict[str, Any]]  # what will be recorded if the step is done
    lock_fd: int  # pass to child processes (``pass_fds``) so the next run can tell if they are still working


@dataclass(frozen=True)
class Handler:
    """How to do one capability for real.

    ``perform`` returns None when the step is done and raises NotDone when it certainly did not happen. Any
    other exception or result leaves the outcome unknown.

    ``check``, if given, asks the real system whether the step happened.

    ``idempotent`` allows an unknown step to be performed again with the same key. Only set it if the other
    system ignores a repeated key.

    ``retries`` is how many more times to try a step that was certainly not done, waiting a little longer each
    time. Each of those is a new attempt with a new key.

    ``command`` is only recorded with each attempt, to show later what was run.
    """

    perform: Callable[[Step], None] | None
    check: Callable[[Step], Outcome] | None = None
    idempotent: bool = False
    retries: int = 0
    command: tuple[str, ...] | None = None


RECORD_ONLY = Handler(None)  # for capabilities with nothing real to do
RETRY_DELAY = 1.0  # seconds before the first retry; doubled for each one after it
LET_GO = 1.0  # seconds to wait for processes that were just killed to disappear


def run_with_handlers(journal: Journal, objective: str, handlers: Mapping[str, Handler], **options) -> list[Action]:
    """Like run, but does each action for real. Returns the actions committed, including one left open by an
    earlier run that turned out to be done. Raises StepFailed or Unsettled if it cannot go on."""
    capabilities = set(journal.domain.capabilities)
    missing, unknown = sorted(capabilities - set(handlers)), sorted(set(handlers) - capabilities)
    require(not missing, f"No handler for: {', '.join(missing)}")
    require(not unknown, f"Handlers for unknown capabilities: {', '.join(unknown)}")
    with Lock(journal) as lock:
        journal.allow_real_steps()

        def execute(action: Action, revision: int) -> int:
            handler = handlers[action.capability]
            if handler.perform is None:
                return journal.commit(action, revision, record_only=True)
            retries = 0
            while True:
                attempt = journal.start(action, revision, handler.command)
                outcome, error = perform(handler, describe(journal, attempt, lock))
                if outcome is not Outcome.DONE:
                    journal.unclear(attempt, error)
                    lock.renew()  # whatever the handler says, a process it left behind could still do the step
                if outcome is Outcome.UNKNOWN:
                    outcome = find_out(journal, attempt, handler, lock)
                else:
                    journal.settle(attempt, outcome, "handler")
                if outcome is Outcome.DONE:
                    return revision + 1
                if retries >= handler.retries:
                    raise StepFailed(attempt, error)
                time.sleep(RETRY_DELAY * 2**retries)
                retries += 1

        committed = []
        # We hold the lock, so whatever started this attempt is no longer running.
        attempt = journal.open_attempt()
        if attempt is not None:
            handler = handlers[attempt.action.capability]
            if find_out(journal, attempt, handler, lock) is Outcome.DONE:
                committed.append(attempt.action)
        return committed + run(journal, objective, execute=execute, **options)


def resolve(journal: Journal, attempt_id: int, outcome: Outcome) -> None:
    """Settle an open attempt by hand, once a person has found out what happened."""
    with Lock(journal):  # not while the step could still be running
        attempt = journal.open_attempt()
        require(attempt is not None and attempt.id == attempt_id, f"Attempt {attempt_id} is not open")
        journal.settle(attempt, outcome, "person")


def describe(journal: Journal, attempt: Attempt, lock: Lock) -> Step:
    _, state = journal.snapshot()  # still what the attempt started from: an open attempt freezes the state
    _, changes = transition(journal.domain, state, attempt.action)
    parameters = journal.domain.capabilities[attempt.action.capability].parameters
    records = {
        alias: {"id": entity_id, **state[parameters[alias]][entity_id]} for alias, entity_id in attempt.action.bindings
    }
    return Step(attempt.key, attempt.action, records, changes, lock.fd)


def perform(handler: Handler, step: Step) -> tuple[Outcome, str | None]:
    # KeyboardInterrupt and the like pass through: the attempt stays open, as it does after a crash.
    try:
        result = handler.perform(step)
    except NotDone as exc:
        return Outcome.NOT_DONE, str(exc)
    except Unclear as exc:
        return Outcome.UNKNOWN, str(exc)
    except Exception as exc:
        return Outcome.UNKNOWN, f"{type(exc).__name__}: {exc}"
    if result is not None:  # perhaps a False that was meant as a failure
        return Outcome.UNKNOWN, f"the handler returned {result!r} instead of None"
    return Outcome.DONE, None


def check(handler: Handler, step: Step) -> Outcome:
    if handler.check is None:
        return Outcome.UNKNOWN
    try:
        outcome = handler.check(step)
    except Exception:
        return Outcome.UNKNOWN
    return outcome if isinstance(outcome, Outcome) else Outcome.UNKNOWN


def find_out(journal: Journal, attempt: Attempt, handler: Handler, lock: Lock) -> Outcome:
    """Settle an attempt whose outcome is unknown, or raise Unsettled (or Busy) and leave it open. Only call
    this with a newly taken lock: a process still running could do the step after a check says "not done"."""
    outcome, settled_by = check(handler, describe(journal, attempt, lock)), "check"
    if outcome is Outcome.UNKNOWN and handler.idempotent and handler.perform is not None:
        journal.retry(attempt)
        outcome, error = perform(handler, describe(journal, attempt, lock))
        settled_by = "repeat"
        if outcome is not Outcome.DONE:
            # Even "not done" only speaks for this try. An earlier one may still have gone through.
            journal.unclear(attempt, error or "the repeat was not done")
            lock.renew()
            outcome, settled_by = check(handler, describe(journal, attempt, lock)), "check"
    if outcome is Outcome.UNKNOWN:
        raise Unsettled(journal.open_attempt())
    journal.settle(attempt, outcome, settled_by)
    return outcome


class Lock:
    """An exclusive lock on a file next to the database. Child processes given the descriptor keep it locked,
    so it is only free once neither a run nor the processes it started are alive."""

    def __init__(self, journal: Journal):
        filename = next(row[2] for row in journal.connection.execute("PRAGMA database_list") if row[1] == "main")
        require(bool(filename), "Real steps need a database file, so that a crash cannot lose track of them")
        self.filename = os.path.realpath(filename) + ".lock"
        self.fd: int | None = None

    def renew(self) -> None:
        """Let go and lock again, which fails if a child process still holds on to it."""
        self.__exit__()
        deadline = time.monotonic() + LET_GO
        while True:
            try:
                self.__enter__()
                return
            except Busy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)

    def __enter__(self) -> Lock:
        try:
            import fcntl
        except ImportError:
            raise DomainError("Real steps need Linux or macOS") from None
        self.fd = os.open(self.filename, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.__exit__()
            raise Busy("Another run, or a process it started, is still working on this database") from None
        return self

    def __exit__(self, *_) -> None:
        if self.fd is not None:
            os.close(self.fd)  # never LOCK_UN: that would also unlock it for a child that is still running
            self.fd = None
