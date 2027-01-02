# Design: changing the spec of an existing database

**Status:** accepted, including the recommendations in [§7](#7-decisions). [§8](#8-building-and-testing-it) lists the stages. Both are built.

A database belongs to one exact spec. Change anything, even a comment, and Intent refuses to open it. You then have to start a new database, and the history stays behind. I tried out what would happen without that check, with the real versions of this project's own specs and with changes made up for it.

## 1. The problem

| Change to a finished warehouse | Do the records still fit? |
|---|---|
| The real changes to the example since v0.4: inputs, payments, deliveries, cleanups | Yes, each time |
| The real change to the release spec | Yes |
| A comment, a new state such as `returned`, or a new field that may be empty | Yes |
| A new field that may not be empty | Once it has a value |
| A new rule that an old record breaks | No |
| A field or a state with another name, or a field of another type | No |

So most changes would do no harm, and all real ones so far are among those.

You can already take the state from `intent status` and use it as the seed of a new database. But then Intent no longer knows what was reported before. An order that was removed can come in again, and would be shipped twice.

**Goals**

- A database can move to a changed spec, with its history.
- The state is still always legal, now under the new rules.
- Nothing is lost or made up without somebody saying so.

**Not now:** changing names while keeping the values, and values that differ for each record ([§6](#6-what-can-still-go-wrong)).

## 2. The main idea

**You say that the database should follow the new spec.** Intent never does that by itself.

```sh
intent --spec warehouse.intent --db warehouse.db adopt
```

It looks at the records, and not at what changed in the text. If they fit the new spec, the database moves. If not, nothing happens, and it says what is missing:

```text
Error: The records don't fit this spec yet:
- Order.priority is new and can't be empty: add --give Order.priority=...
- Order.colour is gone, and 3 records have a value for it: add --drop Order.colour
```

| The new spec | What happens |
|---|---|
| has a new kind of record | It starts without any |
| has a new field that may be empty | It is `null` everywhere |
| has a new field that may not be empty | You give one value for all records, with `--give` |
| no longer has a field | You agree to lose the values, with `--drop`, unless there are none |
| no longer has a kind of record | The same. Also if all of them were removed, because their used IDs (§3) go too |
| has a rule that is broken, or a value that doesn't fit | It is refused. Change the spec, or put things right under the old one first |

- **A value that a real step returns can't be given.** As with inputs, a new field of that kind can only start as `null`, so nobody makes up a tracking number.
- **The move is an event in the history**, with everything that was given and dropped. So you can still follow each record from the start.
- **There is no `--dry-run`.** Copy the database file while nothing is running, and try it on the copy. There you can also look at what `plan` would do next, which is what matters most ([§6](#6-what-can-still-go-wrong)).
- **Going back** is the same command with the old spec.

Moving 20,000 orders with their payments takes less than a second.

## 3. What was reported before

Intent recognises a repeated report by the name of the input, and a removed record by the name of the cleanup. If those names change, that goes wrong. I shipped an order, removed it, changed the spec, and reported the order again:

| Change | Result |
|---|---|
| The input or the cleanup has another name | Refused, as it should be |
| **Both have another name** | **Accepted as a new order** |
| A parameter of the input has another name | Intent crashes |
| The record has a new field | Intent crashes, also if the order was never removed |

So this has to work without names. **An ID counts as used if any event ever changed a record of that kind with that ID.** The history has that for every record that came in or was removed.

- If the input still has the same name, and the values are the same, it is a repeat and nothing happens. A value that the earlier report didn't have counts as `null`.
- Otherwise it is an error.

So after a change, a harmless repeat may be refused, but nothing comes in twice. Finding an ID this way in 100,000 events takes about 0.05 seconds.

## 4. Programs that are still running

Intent only compares the spec when it opens the database. In the trial, a program that had it open during the move just went on with the old rules. It recorded an order that the new rules forbid, and after that the database couldn't be used any more.

- **Every time it reads the state, Intent checks that the spec is still the same.** If not, it stops and says so.
- **During a run with real steps, the move is refused.** The same goes for a step of which the outcome is unknown, because settling it needs the old spec.
- **An MCP server has to be started again**, as it has the old spec. Until then it only gives errors, as it opens the database for each call.

## 5. Cleaning up afterwards

`intent cleanup --unchanged-for 90` looks at when a record last changed. In the trial, filling in a new field counted as a change, so nothing could be cleaned up for the next 90 days. The move must not count.

## 6. What can still go wrong

- **A new spec can ask for old work.** Add a field `invoiced`, give it `false` for all orders, and add an objective that every shipped order is invoiced. Then the next run sends an invoice for every order you ever shipped. That may be just what you want, or not at all. Intent can't tell, so the answer of `adopt` lists which objectives are not met under the new spec. (Not those about one record, such as `ship_order`.) Look at `plan` before you `run`.
- **The same word can mean something else.** If `packed` now also means "checked by a second person", the old orders count as checked. No program can see that.
- **Another name looks like something new.** Rename `tracking` to `number`, and Intent asks for `--drop Order.tracking`. Don't do it, or the numbers are gone from the state. They are still in the history.
- **The handlers have to fit too.** They are checked when you run, as always.
- **The wrong spec by mistake** is refused, since all records would have to be dropped first.

The layout of the database doesn't change. Version 0.12 can also open a database after the move, but doesn't have the protection of §3 and §4.

## 7. Decisions

All six recommendations were accepted.

1. **Move only when somebody asks for it?** I recommend yes, even for a comment. Intent only stored a fingerprint of the old text, so it can't see that only a comment changed. The cost is one extra command after each edit.
2. **Look at the records, and not at what changed in the spec?** I recommend yes. It needs no old spec, and no list of steps to write for each change.
3. **Refuse a change of names for now?** I recommend yes. It can be added later, as `--rename`, if somebody needs it.
4. **One value for all records with `--give`?** I recommend yes. A different value for each record means a file with changes, and then it is easy to say that an order was shipped when it wasn't.
5. **Recognise used IDs without names?** I recommend yes. Otherwise a change of names can have an order shipped twice.
6. **Leave it out of the MCP server?** I recommend yes. An assistant must not be able to change its own rules.

## 8. Building and testing it

1. **The protection** of §3 and §4: used IDs, and the check at each read. The cases in those tables become permanent tests.
2. **`intent adopt`** with `--give` and `--drop`, and the rules of §2 and §5. The real old versions of the warehouse spec are among the tests, and one kills it at every point, to check that a database is always entirely old or entirely new.

After that, the documentation no longer has to say that every change needs a new database.
