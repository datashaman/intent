# Design: capabilities that do real work (v0.3)

**Status:** accepted, including the recommendations in [§9](#9-decisions). [§10](#10-building-and-testing-it) lists the stages. All four are built; [SPEC §9.4](../SPEC.md#94-real-steps) describes the result exactly, and the [warehouse example](../examples/README.md#doing-real-work) shows it working.

## 1. The problem

Today, committing `ship(order=A)` only changes a row in SQLite. We want it to also run something real, such as a command or an API call.

The difficulty is that a database change and a real-world change cannot happen as one atomic step. If the process dies between them, the journal and the world disagree, and nothing in the database says so. Most of this design is about that gap.

**Goals**

- Run a real step for each action, in the order the planner chose.
- Never record something as done without evidence that it was.
- Never silently repeat a step that might already have happened.
- When a step fails, use the planner to look for another way.

**Not in v0.3:** running steps in parallel, scheduling, more than one machine, approval steps, and undoing things automatically.

## 2. Overview

The language does not change. A capability's `set` clauses become a **prediction**: what will be true if the real step succeeds. A **handler**, defined outside the spec, does the work.

For each planned action, the runtime:

1. **Checks** that the action is legal, and that the predicted state breaks no invariant.
2. **Records the attempt** in the journal and commits that, before anything real happens.
3. **Runs the handler**, with no database transaction open.
4. **Records the outcome.** If the step was done, the predicted state and event are committed in the same transaction that closes the attempt.

An action that is illegal never reaches its handler.

## 3. Handlers

Handlers live in their own file, so a spec still says nothing about the machine it runs on:

```toml
# fulfilment.handlers.toml
[reserve]
command = ["./handlers/reserve"]
timeout = 30              # seconds
failure = "not-done"      # what a non-zero exit means; the default is "unknown"
retries = 2               # extra tries after "not-done"

[ship]
command = ["./handlers/ship"]
check = ["./handlers/ship-status"]   # asks the real system whether it happened

[pack]
record_only = true        # nothing to run; just update the state, as today
```

- **Input** is JSON on standard input: the capability, the records it is bound to, the predicted changes, and a `key` that identifies this operation. Commands are lists of arguments and never go through a shell. Values from the state are never placed on the command line.
- **Every capability needs an entry.** A missing one is an error before anything runs, so nothing is skipped by accident.
- **In Python**, a handler can be a function. The command version is a thin layer over that.

### Running them

Real work only happens when asked for: `intent run fulfil_orders --handlers fulfilment.handlers.toml`. The file is never picked up automatically, because it can run any command. Treat it like a Makefile.

Once a database has been used with handlers, `run` without `--handlers` is refused. Otherwise it would mark steps as done without doing them.

## 4. Three outcomes, not two

| Outcome | Meaning | What happens next |
|---|---|---|
| **done** | The step happened | Commit the predicted state and the event |
| **not done** | The step definitely did not happen | State unchanged; retry or replan ([§6](#6-when-a-step-fails)) |
| **unknown** | It may or may not have happened | Stop until it is settled ([§5](#5-settling-an-unknown-outcome)) |

Treating "unknown" as "failed" is the usual mistake: a payment request that timed out may still have gone through.

| What the runtime sees | Outcome |
|---|---|
| Exit code 0 | done |
| Non-zero exit | `failure` setting: `unknown` by default, or `not-done` |
| Could not start the command | not done |
| Timed out, or killed by a signal | unknown |
| The runtime itself died mid-step | unknown |

## 5. Settling an unknown outcome

In this order:

1. **Ask the real system**, if the handler has a `check` command. It prints `done` or `not-done`; anything else means still unknown. (Its exit code is not the answer, because a script that merely breaks also exits with 1.)
2. **Repeat the step**, only if the handler says `idempotent = true`. The same `key` is sent, so the other system can recognise the repeat. If the repeat fails, the outcome is still unknown, even if the repeat itself was "not done": being unable to connect now says nothing about the first try.
3. **Ask a person.** The run stops and names the attempt. Someone finds out what happened and runs `intent resolve 42 done` or `intent resolve 42 not-done`.

The same steps apply at the start of the next run if the last one crashed.

**What this guarantees.** By default, a step is never repeated unless it is known not to have happened. With `idempotent = true` it may be repeated, and it is up to the other system to ignore the repeat. "Exactly once" is not possible without that system's help, and we should not claim it.

The `key` is random and saved with the attempt before the step starts. (An earlier draft built it from the database ID, revision and action. Two copies of a database would then have shared keys, and the other system would have ignored the second copy's steps as repeats.) It stays the same when repeating after "unknown". It changes after "not done", because some APIs replay the earlier failure for a key they have seen.

## 6. When a step fails

A failed step leaves the state unchanged, so replanning as we do today would choose the same action again, forever. Instead, after its retries, the action is **ruled out for the rest of this run**, and the planner looks for a plan without it.

This is where Intent can do better than a script. If the south warehouse refuses a reservation, the planner looks for another legal way to fulfil the order. If there is none, the run stops and reports which failed steps are in the way.

Ruling out actions is safe for the ordering shortcut in v0.2 ([SPEC §9.1.3](../SPEC.md#913-independent-actions)), which works for any fixed set of actions. The clingo translation does not support it, so the built-in planner is used once something is ruled out.

### Undoing things

There is no automatic undo. If a step can be reversed, the spec should say so with an ordinary capability, such as `release(order, stock)`. The planner can then use it when it helps reach the objective.

Stopping halfway is less dangerous than it sounds: every recorded state satisfies every invariant. But it is still halfway. Real reservations stay in place until someone runs an objective that clears them.

## 7. One step at a time, even after a crash

While an attempt is open, nothing else may change the state, or the prediction could be wrong by the time the step finishes.

- **Other writers are blocked by a database trigger** that rejects state changes while an attempt is open. I tried this against the released v0.2.0 code: its commit was rejected and nothing was written. This only protects a step in progress. Between steps, v0.2.0 can still mark work as done without doing it, because it does not know about the `--handlers` rule in [§3](#running-them). Don't use it on a database that has had real runs.
- **A crashed run is told apart from a slow one by a file lock** that the handler's process inherits. I tried this as well: after killing the runner, the lock stayed held until its command finished. So if the lock is free, neither is still running.

The lock has limits. It works on Linux and macOS, not Windows, and only on one machine. It cannot see a handler that detaches into the background, or work that continues in a remote system. `check` exists for those cases.

### What a crash leaves behind

| Crash happens | On the next run |
|---|---|
| Before the attempt is recorded | Nothing happened; plan as normal |
| After recording, before the handler starts | Unknown. We cannot tell this from the next row, so we assume the worse one |
| While the handler runs, or before its outcome is recorded | Unknown |
| After the outcome is recorded | Settled; plan as normal |

### Journal changes

One new table, `attempts`: ID, key, revision, action, command, start and end times, outcome, how it was settled, and the last 4 KB of error output. Existing databases get the table when first used with handlers, and `intent attempts` lists it. Error output can contain secrets, so the documentation should warn about that.

## 8. What this does not solve

- **The journal is not the world.** Preconditions are checked against recorded state. If someone moves stock by hand, Intent does not know.
- **The planner assumes steps succeed.** A failure can leave it somewhere with no way forward. `analyse` could later point out the steps where that would happen.
- **It does not know some steps are permanent.** All orderings of the same length are equal to it, and v0.2 tends to finish one order completely before starting the next. If nothing should ship until everything is packed, the spec has to say so with a precondition.

## 9. Decisions

All three recommendations were accepted.

1. **Should an unclear failure stop the run?** I recommend yes: a non-zero exit means "unknown" unless the handler says otherwise. It is safer, but handlers without a `check` or a `failure` setting will stop and ask a person more often.
2. **Should handlers be able to return values**, such as a tracking number? I recommend leaving this out of v0.3. The returned values could break an invariant *after* the real step has happened, and that needs its own design. The cost is that v0.3 can only record what it could predict.
3. **Should a failed action be ruled out for one run, or for good?** I recommend one run. A warehouse that is down today may be up tomorrow, and nothing needs clearing by hand.

## 10. Building and testing it

1. **Attempts and outcomes**, with Python function handlers, the trigger and the lock.
2. **Commands**: the handlers file, `check`, timeouts, and the `attempts` and `resolve` commands.
3. **Ruling out failed actions** and replanning.
4. **An example** based on fulfilment, where one warehouse refuses and the order is filled from another.

The main test kills the process at every point in the sequence. Its handlers append to a separate log that stands in for the real world. After recovery, the log and the journal must agree, and no step may appear twice unless it was marked `idempotent`. As with the planner, we plant bugs on purpose to confirm the tests notice, for example by running the handler before recording the attempt.

Each stage can be merged on its own. On a database that has never been used with handlers, `run` behaves exactly as it does now.
