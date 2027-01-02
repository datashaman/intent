"""Real steps: run a handler for each action, and never lose track of whether it happened.

The journal and the outside world cannot change in one atomic step. So each attempt is recorded before its
handler runs and closed afterwards. If the process dies in between, the open attempt shows that the step may
or may not have happened, and nothing else runs until that is settled. docs/design-real-steps.md explains why.
"""

from __future__ import annotations

import math
import os
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from io import FileIO
from typing import Any

from .language import Domain, DomainError, Field, require
from .runtime import (
    DONE_BUT,
    Action,
    Attempt,
    Journal,
    Objective,
    Outcome,
    StepFailed,
    StepOpen,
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
        self.attempt, self.reason = attempt, reason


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
AFTER_YOU = 1.0  # seconds that a run lets inputs go first, after each step
LOOK_AGAIN = 0.02  # seconds between tries to get a lock


def run_with_handlers(
    journal: Journal, objective: Objective, handlers: Mapping[str, Handler], **options
) -> list[Action]:
    """Like run, but does each action for real. Returns the actions committed, including one left open by an
    earlier run that turned out to be done. Raises Blocked or Unsettled if it cannot go on."""
    # Each change from outside is followed by a step, or by the end of the run (see RealSteps). There is no need to
    # give up after a number of them.
    options.setdefault("max_conflicts", math.inf)
    with real_steps(journal, handlers) as steps:
        earlier = steps.settle_earlier()
        committed = [earlier.action] if earlier and earlier.outcome is Outcome.DONE else []
        return committed + run(journal, objective, execute=steps.execute, **options)


def check_handlers(domain: Domain, handlers: Mapping[str, Handler]) -> None:
    """Raise DomainError unless each capability has a handler, and one that can do what it needs."""
    capabilities = set(domain.capabilities)
    missing, unknown = sorted(capabilities - set(handlers)), sorted(set(handlers) - capabilities)
    require(not missing, f"No handler for: {', '.join(missing)}")
    require(not unknown, f"Handlers for unknown capabilities: {', '.join(unknown)}")
    made_up = sorted(n for n in capabilities if domain.capabilities[n].returns and not handlers[n].perform)
    require(not made_up, f"Needs a real step, because it returns a value: {', '.join(made_up)}")


@contextmanager
def real_steps(journal: Journal, handlers: Mapping[str, Handler]) -> Iterator[RealSteps]:
    """Until the end of the ``with`` statement, nobody else can do real steps. The state only changes during
    ``execute``: by the action itself, and by inputs, which are let in after it."""
    check_handlers(journal.domain, handlers)
    with Lock(journal) as lock, Door(journal) as door:
        journal.allow_real_steps()
        yield RealSteps(journal, handlers, lock, door)


class RealSteps:
    def __init__(self, journal: Journal, handlers: Mapping[str, Handler], lock: Lock, door: Door):
        self.journal, self.handlers, self.lock, self.door = journal, handlers, lock, door
        self.failed: Counter[Action] = Counter()  # also counts when something comes in before the next try

    def settle_earlier(self) -> Attempt | None:
        """Settle the attempt that an earlier run left open, if there is one, and return it with its outcome.
        Nothing else can be done before that. Raises Unsettled if only a person can find out."""
        # We hold the lock, so whatever started this attempt is no longer running.
        attempt = self.journal.open_attempt()
        if attempt is None:
            return None
        handler = self.handlers[attempt.action.capability]
        return replace(attempt, outcome=find_out(self.journal, attempt, handler, self.lock))

    def execute(self, action: Action, revision: int) -> int:
        """Do one action, and return the new revision. Raises StepFailed if it was not done, also after the
        handler's ``retries``, and Conflict if something came in since ``revision``."""
        journal, handler = self.journal, self.handlers[action.capability]
        if handler.perform is None:
            revision = journal.commit(action, revision, record_only=True)
            self.door.let_others_in()
            return revision
        while True:
            attempt = journal.start(action, revision, handler.command)
            report = perform(journal, handler, describe(journal, attempt, self.lock))
            outcome = report.outcome
            if outcome is not Outcome.DONE:
                journal.unclear(attempt, report.error)
                self.lock.renew()  # whatever the handler says, a process it left behind could still do the step
            if outcome is Outcome.UNKNOWN:  # only now, because find_out needs to know that nothing is running
                outcome = find_out(journal, attempt, handler, self.lock)
            else:
                journal.settle(attempt, outcome, "handler", report.returned)
            if outcome is Outcome.DONE:
                del self.failed[action]
                self.door.let_others_in()
                return revision + 1
            self.failed[action] += 1
            if self.failed[action] > handler.retries:
                self.door.let_others_in()
                raise StepFailed(action, report.error and report.error.removeprefix(DONE_BUT))
            self.door.let_others_in(RETRY_DELAY * 2 ** (self.failed[action] - 1))


def report(
    journal: Journal,
    name: str,
    bindings: Mapping[str, str],
    given: Values,
    wait: float = math.inf,
    waiting: Callable[[], None] = lambda: None,
) -> tuple[dict[str, Any], bool]:
    """Record an input, like ``Journal.take_in``, but wait for a real step that is going on (see between_steps)."""
    return between_steps(journal, lambda: journal.take_in(name, bindings, given), wait, waiting)


def between_steps(
    journal: Journal,
    change: Callable[[], Any],
    wait: float = math.inf,
    waiting: Callable[[], None] = lambda: None,
) -> Any:
    """Call ``change``, which changes the state from outside, once a real step that is going on is finished. Calls
    ``waiting`` once if it has to wait, and raises Busy after ``wait`` seconds.

    Don't call this from a handler for the same database: it would wait for the step that is waiting for it."""
    attempt = journal.open_attempt()
    if attempt is not None and attempt.key == os.environ.get("INTENT_KEY"):  # set for the commands of a step
        raise StepOpen(attempt)
    while True:
        real = journal.has_real_steps()
        with Visit(journal, wait, waiting) if real else nullcontext():
            try:
                return change()
            except StepOpen:
                if real:  # nobody is working on that step any more, or we would still be waiting
                    raise


def adopt(journal: Journal, give: Values | None = None, drop: Collection[str] = ()) -> bool:
    """Let the database follow another spec (see ``Journal.adopt``), but not while a run with handlers is going on."""
    with Lock(journal) if journal.has_real_steps() and not journal.belongs_here() else nullcontext():
        return journal.adopt(give, drop)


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


def beside(journal: Journal, suffix: str) -> str:
    """The name of a file next to the database."""
    filename = next(row[2] for row in journal.connection.execute("PRAGMA database_list") if row[1] == "main")
    require(bool(filename), "Real steps need a database file, so that a crash cannot lose track of them")
    return os.path.realpath(filename) + suffix


def open_lock(name: str) -> FileIO:
    """Open a file to lock. Python also closes it if nobody uses it any more. Otherwise, a program that goes on after
    Ctrl-C at the wrong moment, as the MCP server does when a call is cancelled, would keep the lock forever."""
    return FileIO(os.open(name, os.O_RDWR | os.O_CREAT, 0o644), "r+")


class Lock:
    """An exclusive lock on a file next to the database. Child processes given the descriptor keep it locked,
    so it is only free once neither a run nor the processes it started are alive."""

    def __init__(self, journal: Journal):
        self.filename = beside(journal, ".lock")
        self.file: FileIO | None = None

    @property
    def fd(self) -> int:
        return self.file.fileno()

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
        self.file = open_lock(self.filename)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.__exit__()
            raise Busy("Another run, or a process it started, is still working on this database") from None
        return self

    def __exit__(self, *_) -> None:
        if self.file is not None:
            self.file.close()  # never LOCK_UN: that would also unlock it for a child that is still running


def locked(file: FileIO, how: int, wait: float) -> bool:
    """Lock the file, trying for at most ``wait`` seconds."""
    import fcntl

    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(file, how | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOOK_AGAIN)


class Door:
    """Lets inputs in between the steps of a run.

    Whoever holds the lock on the ``.door`` file may change the state. A run holds it all the time, except for a
    moment after each step. That moment is too short for others to notice by themselves, so an input also holds
    the ``.queue`` file while it waits, together with any others, and the run only goes on once nobody does.

    The system frees these locks if a process dies. They don't say whether a step is still going on, because
    commands that outlive their run don't hold them: that is what Lock is for."""

    def __init__(self, journal: Journal):
        self.names = beside(journal, ".queue"), beside(journal, ".door")

    def __enter__(self) -> Door:
        self.queue, self.door = map(open_lock, self.names)
        try:
            self.take()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_) -> None:
        self.door.close()
        self.queue.close()

    def take(self) -> None:
        """Take the door after everybody who is waiting for it now."""
        import fcntl

        # If they keep coming, or one of them hangs, don't wait for them any longer.
        locked(self.queue, fcntl.LOCK_EX, AFTER_YOU)
        fcntl.flock(self.door, fcntl.LOCK_EX)  # goes before those who are still waiting, as they only try now and then
        fcntl.flock(self.queue, fcntl.LOCK_UN)

    def let_others_in(self, seconds: float = 0) -> None:
        """Let all waiting inputs go first, and any that come in the next ``seconds``."""
        import fcntl

        fcntl.flock(self.door, fcntl.LOCK_UN)
        if seconds:
            time.sleep(seconds)
        self.take()


class Visit(Door):
    """How an input goes through the door, waiting at most ``wait`` seconds."""

    def __init__(self, journal: Journal, wait: float, waiting: Callable[[], None]):
        super().__init__(journal)
        self.wait, self.waiting = wait, waiting

    def take(self) -> None:
        import fcntl

        deadline = time.monotonic() + self.wait
        for file, how in ((self.queue, fcntl.LOCK_SH), (self.door, fcntl.LOCK_EX)):
            if locked(file, how, 0):
                continue
            if file is self.door:
                self.waiting()
            if not locked(file, how, deadline - time.monotonic()):
                raise Busy("A real step is still going on. Nothing is recorded; report this again later")
