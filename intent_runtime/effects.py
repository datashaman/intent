"""Real steps: run a handler for each action, and never lose track of whether it happened.

The journal and the outside world cannot change in one atomic step. So each attempt is recorded before its
handler runs and closed afterwards. If the process dies in between, the open attempt shows that the step may
or may not have happened, and nothing else runs until that is settled. docs/design-real-steps.md explains why.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .language import DomainError, Field, require
from .runtime import (
    DONE_BUT,
    Action,
    Attempt,
    Journal,
    Outcome,
    StepFailed,
    Values,
    returned_fields,
    returned_values,
    run,
    transition,
)


class NotDone(Exception):
    """Raise this from a handler when the step definitely did not happen."""


class Unclear(Exception):
    """Raise this from a handler when the step may or may not have happened. Any other exception means the same."""


class Unsettled(DomainError):
    """Only a person can find out whether a real step happened, or what it returned."""

    def __init__(self, attempt: Attempt, check_failed: str | None = None):
        reason = attempt.error or "the run stopped before its outcome was recorded"
        if attempt.lacks_value:
            message = "was done, but a value it returned is missing. Find it, then resolve it as done with that value."
        else:
            message = "may or may not have happened. Find out which, then resolve it as done or not-done."
        if check_failed:
            reason += f". The check could not tell: {check_failed}"
        super().__init__(f"Attempt {attempt.id}, {attempt.action}, {message} What is known: {reason}")
        self.attempt = attempt


class Busy(DomainError):
    """Another run, or a process it started, is still working on this database."""


@dataclass(frozen=True)
class Step:
    """What a handler is given. The records and changes are copies, so changing them has no effect."""

    key: str  # identifies this operation: send it along, so the other system can recognise a repeat
    action: Action
    records: dict[str, dict[str, Any]]  # parameter name -> the record it is bound to, including its "id"
    changes: list[dict[str, Any]]  # what will be recorded if the step is done, apart from what it returns
    returns: dict[str, Field]  # what the handler has to return, such as "order.tracking", and its type
    lock_fd: int  # pass to child processes (``pass_fds``) so the next run can tell if they are still working


@dataclass(frozen=True)
class Handler:
    """How to do one capability for real.

    ``perform`` returns None when the step is done and raises NotDone when it certainly did not happen. Any
    other exception or result leaves the outcome unknown. If the capability returns values, ``perform`` returns
    them instead of None, such as {"order.tracking": "1Z999"}.

    ``check``, if given, asks the real system whether the step happened. If it did and the capability returns
    values, ``check`` returns them instead of Outcome.DONE.

    ``idempotent`` allows an unknown step to be performed again with the same key. Only set it if the other
    system ignores a repeated key.

    ``read_only`` says the step only looks at something, such as running tests or waiting for a build. Then it
    does not matter whether an unknown step happened: it counts as not done, and may simply be done again.

    ``retries`` is how many more times to try a step that was certainly not done, waiting a little longer each
    time. Each of those is a new attempt with a new key.

    ``command`` is only recorded with each attempt, to show later what was run.
    """

    perform: Callable[[Step], Values | None] | None
    check: Callable[[Step], Outcome | Values] | None = None
    idempotent: bool = False
    retries: int = 0
    command: tuple[str, ...] | None = None
    read_only: bool = False

    def __post_init__(self):
        needless = self.perform is None or self.check is not None or self.idempotent
        require(not (self.read_only and needless), "A read-only step needs no check or idempotent")


RECORD_ONLY = Handler(None)  # for capabilities with nothing real to do
RETRY_DELAY = 1.0  # seconds before the first retry; doubled for each one after it
LET_GO = 1.0  # seconds to wait for processes that were just killed to disappear


def run_with_handlers(journal: Journal, objective: str, handlers: Mapping[str, Handler], **options) -> list[Action]:
    """Like run, but does each action for real. Returns the actions committed, including one left open by an
    earlier run that turned out to be done. Raises Blocked or Unsettled if it cannot go on."""
    capabilities = set(journal.domain.capabilities)
    missing, unknown = sorted(capabilities - set(handlers)), sorted(set(handlers) - capabilities)
    require(not missing, f"No handler for: {', '.join(missing)}")
    require(not unknown, f"Handlers for unknown capabilities: {', '.join(unknown)}")
    made_up = sorted(n for n in capabilities if journal.domain.capabilities[n].returns and not handlers[n].perform)
    require(not made_up, f"Needs a real step, because it returns a value: {', '.join(made_up)}")
    with Lock(journal) as lock:
        journal.allow_real_steps()

        def execute(action: Action, revision: int) -> int:
            handler = handlers[action.capability]
            if handler.perform is None:
                return journal.commit(action, revision, record_only=True)
            retries = 0
            while True:
                attempt = journal.start(action, revision, handler.command)
                report = perform(journal, handler, describe(journal, attempt, lock))
                outcome = report.outcome
                if outcome is not Outcome.DONE:
                    journal.unclear(attempt, report.error)
                    lock.renew()  # whatever the handler says, a process it left behind could still do the step
                if outcome is Outcome.UNKNOWN:  # only now, because find_out needs to know that nothing is running
                    outcome = find_out(journal, attempt, handler, lock)
                else:
                    journal.settle(attempt, outcome, "handler", report.returned)
                if outcome is Outcome.DONE:
                    return revision + 1
                if retries >= handler.retries:
                    raise StepFailed(action, report.error and report.error.removeprefix(DONE_BUT))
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


def resolve(journal: Journal, attempt_id: int, outcome: Outcome, returned: Values | None = None) -> None:
    """Settle an open attempt by hand, once a person has found out what happened and what it ``returned``."""
    with Lock(journal):  # not while the step could still be running
        attempt = journal.open_attempt()
        require(attempt is not None and attempt.id == attempt_id, f"Attempt {attempt_id} is not open")
        known = returned_fields(journal.domain, attempt.action) if outcome is Outcome.DONE else {}
        unknown = sorted(set(returned or {}) - set(known))
        require(not unknown, f"Attempt {attempt_id} does not return {', '.join(unknown)} when it is {outcome}")
        journal.settle(attempt, outcome, "person", returned)


def describe(journal: Journal, attempt: Attempt, lock: Lock) -> Step:
    _, state = journal.snapshot()  # still what the attempt started from: an open attempt freezes the state
    _, changes = transition(journal.domain, state, attempt.action)
    parameters = journal.domain.capabilities[attempt.action.capability].parameters
    bindings = dict(attempt.action.bindings)
    records = {alias: {"id": bindings[alias], **state[entity][bindings[alias]]} for alias, entity in parameters.items()}
    returns = returned_fields(journal.domain, attempt.action)
    unknown = [(parameters[alias], bindings[alias], name) for alias, name in (r.split(".") for r in returns)]
    return Step(
        key=attempt.key,
        action=attempt.action,
        records=records,
        changes=[c for c in changes if (c["entity"], c["id"], c["field"]) not in unknown],  # these hold stand-ins
        returns=returns,
        lock_fd=lock.fd,
    )


@dataclass(frozen=True)
class Report:
    """What a handler or a check said about a step."""

    outcome: Outcome
    error: str | None = None
    returned: Values | None = None
    check_failed: str | None = None


def done(journal: Journal, step: Step, given: Any) -> Report:
    """The step was done. If a value is missing it can't be recorded, so that counts as unknown."""
    try:
        return Report(Outcome.DONE, returned=returned_values(journal.domain, step.action, given))
    except DomainError as exc:
        return Report(Outcome.UNKNOWN, DONE_BUT + str(exc))


def perform(journal: Journal, handler: Handler, step: Step) -> Report:
    # KeyboardInterrupt and the like pass through: the attempt stays open, as it does after a crash.
    try:
        result = handler.perform(step)
    except NotDone as exc:
        return Report(Outcome.NOT_DONE, str(exc))
    except Unclear as exc:
        return Report(Outcome.UNKNOWN, str(exc))
    except Exception as exc:
        return Report(Outcome.UNKNOWN, f"{type(exc).__name__}: {exc}")
    if result is not None and not step.returns:  # perhaps a False that was meant as a failure
        return Report(Outcome.UNKNOWN, f"the handler returned {result!r} instead of None")
    if result is False:
        return Report(Outcome.UNKNOWN, "the handler returned False instead of its values")
    return done(journal, step, result)


def check(journal: Journal, attempt: Attempt, handler: Handler, step: Step) -> Report:
    if handler.check is None:
        return Report(Outcome.UNKNOWN)
    try:
        answer = handler.check(step)
    except Unclear as exc:
        return Report(Outcome.UNKNOWN, check_failed=str(exc))
    except Exception as exc:
        return Report(Outcome.UNKNOWN, check_failed=f"{type(exc).__name__}: {exc}")
    if answer is Outcome.DONE or step.returns and isinstance(answer, Mapping):
        report = done(journal, step, {} if answer is Outcome.DONE else answer)
        # If it only says "done" again, what we know about the missing value already is more precise.
        if report.error and not (answer is Outcome.DONE and journal.open_attempt().lacks_value):
            journal.unclear(attempt, report.error)
        return report
    if answer is Outcome.NOT_DONE and not journal.open_attempt().lacks_value:
        return Report(Outcome.NOT_DONE)
    return Report(Outcome.UNKNOWN)  # including "not done" about a step that is known to have been done


def find_out(journal: Journal, attempt: Attempt, handler: Handler, lock: Lock) -> Outcome:
    """Settle an attempt whose outcome is unknown, or raise Unsettled (or Busy) and leave it open. Only call
    this with a newly taken lock: a process still running could do the step after a check says "not done"."""
    if handler.read_only:
        journal.settle(attempt, Outcome.NOT_DONE, "handler")
        return Outcome.NOT_DONE
    report, settled_by = check(journal, attempt, handler, describe(journal, attempt, lock)), "check"
    if report.outcome is Outcome.UNKNOWN and handler.idempotent and handler.perform is not None:
        journal.retry(attempt)
        report, settled_by = perform(journal, handler, describe(journal, attempt, lock)), "repeat"
        if report.outcome is not Outcome.DONE:
            # Even "not done" only speaks for this try. An earlier one may still have gone through.
            journal.unclear(attempt, report.error or "the repeat was not done")
            lock.renew()
            report, settled_by = check(journal, attempt, handler, describe(journal, attempt, lock)), "check"
    if report.outcome is Outcome.UNKNOWN:
        raise Unsettled(journal.open_attempt(), report.check_failed)
    journal.settle(attempt, report.outcome, settled_by, report.returned)
    return report.outcome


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
