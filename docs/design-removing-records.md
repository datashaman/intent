# Design: removing old records

**Status:** accepted, including the recommendations in [§8](#8-decisions). [§9](#9-building-and-testing-it) lists the stages. All three are built; SPEC [§3.9](../SPEC.md#39-cleanup) and [§9.2.2](../SPEC.md#922-cleanups) describe the cleanup exactly.

Since v0.10, [new records can come in](design-adding-records.md) while Intent is in use. Nothing ever goes out, so a database only grows. I measured what that costs with the warehouse example, and tried out the ideas below in a copy of the code.

## 1. What goes wrong as a database grows

| Finished orders | What happens |
|---:|---|
| 8 | `analyse ship_order` gives up at 10,000 states. It takes three times as many states for each finished order, because each one could still be cancelled |
| 200 | `status` no longer shows an assistant everything. With a payment for each order, it leaves out 81 of the orders |
| 10,000 | Planning to ship one order takes 6 seconds and 5.4 GB of memory |
| 20,000 | Planning ran out of memory: it was stopped at 6 GB |

At 50 orders a day, 10,000 is about seven months.

**Goals**

- Finished work can be removed, and the rest keeps working as before.
- Nothing that still matters can disappear by accident.
- You can still look up what happened.

**Not now:** removing records as a step of a plan, erasing personal data ([§7](#7-what-can-still-go-wrong)), and changing the spec of an existing database.

## 2. First: two fixes that remove nothing

Part of this has nothing to do with old records being there, but with how Intent handles them.

- **The planner keeps the same list once for each order.** The rule "capacity = available + ordered" reads all orders, and the planner stores that whole list again for each of them. Keeping it once is enough.
- **Each input reads the whole history**, to see whether it was reported before, and each step reads all earlier attempts. The database can look up the one that matters.

| | v0.11.0 | With the fix |
|---|---:|---:|
| Planning with 10,000 finished orders | 6 s, 5.4 GB | 2 s, 0.2 GB |
| Planning with 20,000 | out of memory | 5 s, 0.3 GB |
| Looking for one input in 100,000 events | 0.5 s | < 0.01 s |

I compared the old and the new planner on all examples, 300 random warehouses and 750 random puzzles. Each time they agreed on which steps affect each other, and found the same plan.

**This also helps databases that exist already**, which the rest of this design can't. But it doesn't help `analyse` or `status`, and every step still has to go through all records.

## 3. Why not remove whatever the rules allow?

That would be simple: remove a record if the state is still legal without it. I tried it on each record of a small warehouse:

| Record | Result | |
|---|---|---|
| A paid order that still has to be shipped | **removed** | The customer never gets it |
| A new order that is not paid yet | **removed** | The payment can no longer be reported |
| A shipped order | refused | "capacity = available + ordered" no longer adds up |

That is the wrong way round. In the [release spec](../release/release.intent) it is worse: remove the tests that have not passed, and the plan goes straight to the commit. No rule is broken, because the rule says that no check *exists* that has not passed.

So, as with inputs, the spec has to say it.

## 4. The main idea

**The spec says what may be cleaned up, and when.** That is a new kind of declaration, a `cleanup`. It is an `input` the other way round: one record goes, and others may change.

```text
cleanup file_payment(old payment: Payment, order: Order):
    requires payment.order == order.id
    requires order.status == shipped
    emits PaymentFiled

cleanup close(old order: Order, stock: Stock):
    requires order.status == shipped
    requires order.stock == stock.id
    set stock.capacity -= order.quantity
    emits OrderClosed
```

`close` lowers the capacity, because the goods have left. Then the sum is right again.

```sh
intent cleanup --unchanged-for 90 --dry-run    # only says what would go
intent cleanup --unchanged-for 90
```

- **You always give a number of days.** A record only goes if nothing about it has changed for that long. The language has no dates, but the history knows when each record last changed. A record from the seed that never changed counts from the first event.
- **The planner never does this**, just as it never makes up an input. Run it by hand, or every night.
- **Each other record must be tied to the old one** by a rule such as `order.stock == stock.id`. Then there is never a choice between several, and it stays fast. Trying every combination was far too slow in the trial: 1,000 payments and 1,000 orders already make a million.
- **A record that others still refer to is left alone.** So an order stays until its payment is gone. Cleanups run in the order of the spec, so here one command does both.

**All rules are checked once, at the end.** Either everything is removed, or nothing. In the trial, 20,000 orders with their payments took 0.6 seconds that way. Checking after each record would take about two hours.

## 5. What stays behind

Each removal is an event like any other, with the last value of every field. So `intent events`, and `history` for an assistant, still show the whole story of a removed order.

**An ID is never used again:**

| Reported after the order was removed | Result |
|---|---|
| The same order, with the same values | Nothing happens, and the answer is the same as the first time |
| The same ID with other values, or one that was in the seed | An error |

The first already works, as it looks at the history and not at the records. The second needs a new check: in the trial, a removed order from the seed was accepted again as a new one. Once its payment is reported again too, the plan ships it a second time.

Asking for a plan for a removed order says that it was removed and when, instead of "unknown".

## 6. Real steps

- **A cleanup waits for the current step**, like an input, and the run plans again afterwards.
- **If the outcome of a step is unknown, it is refused.** That step has to be settled first.
- **A cleanup must not create work.** If an objective asks that *some* report has been sent, and that report is removed, the next run would send another one. So a cleanup is refused if a part of an objective that was met would no longer be met. (A part, because otherwise one region without a report would allow removing those of all other regions.) This covers objectives without parameters; for the others, there is no telling which records somebody will ask about.

## 7. What can still go wrong

- **A spec can allow too much.** Intent can't know that an order may still be returned. After a cleanup, `recall_orders` no longer recalls the orders that are gone. So choose the number of days with that in mind.
- **A removal can't be taken back.** The values are in the history, but there is no command to restore them.
- **One odd record can hold up everything**, if a rule is broken at the end. The error names the rule, but not the record.
- **This does not erase personal data.** The values stay in the history.
- **The file doesn't get smaller.** 20,000 orders with their history are 45 MB, and removing them adds to that.
- **Existing databases can't use it**, because a database belongs to one exact spec. They do get the fixes of §2.

With the fixes and the cleanup, a new order next to a history of 20,000 took 1.6 seconds in total, from the report to the last step. Nearly all of that was reading the history, which the second fix avoids. Without cleanup it is about 9, with both fixes.

The layout of the database doesn't change. Older versions refuse a spec with a `cleanup`, so they can't mishandle it.

## 8. Decisions

All six recommendations were accepted.

1. **Build the two fixes first?** I recommend yes. They help everyone, also with an existing database, and change nothing else.
2. **Remove only what the spec allows, through a `cleanup`?** I recommend yes, for the reasons in §3. The cost is that existing specs have to be extended, and need a new database.
3. **Keep the history of removed records?** I recommend yes. It is what makes reporting twice safe, and it costs little. Whoever has to erase data needs something else.
4. **Refuse an ID that was used before?** I recommend yes. Otherwise an old order can be shipped again.
5. **Refuse a cleanup that undoes an objective?** I recommend yes. The cost is that some cleanups are refused that would have been fine.
6. **Leave it out of the MCP server?** I recommend yes, for now. It is rare, can't be taken back, and is easy to run every night without an assistant.

## 9. Building and testing it

1. **The two fixes** of §2. The comparison of the old and the new planner can't stay, as the old one goes, but the one with the full search already is a permanent test. A new test limits the memory.
2. **The cleanup:** the language, `intent check`, `intent cleanup` with `--dry-run`, and the rules of §4 and §5.
3. **With real steps:** the rules of §6. The tests that kill Intent at many points then also clean up in between, and check that no step is done twice and no open order disappears.

After that, the warehouse example gets the two cleanups from §4 (done; see [the guide](../examples/README.md#cleaning-up-old-orders)).
