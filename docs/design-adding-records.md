# Design: adding records to a running database

**Status:** accepted, including the recommendations in [§9](#9-decisions). [§10](#10-building-and-testing-it) lists the stages. All four are built; SPEC [§9.1.3](../SPEC.md#913-independent-actions), [§3.8](../SPEC.md#38-input), [§9.2.1](../SPEC.md#921-inputs) and [§3.5](../SPEC.md#35-invariant-objective-evaluation) describe them exactly. The [warehouse example](../examples/README.md#new-orders-payments-and-deliveries) uses all of it.

This would solve the biggest limit of [Intent as an MCP server](design-intent-as-mcp-server.md): "ship this new order" is impossible, because every order comes from the seed file.

## 1. The problem

The seed is only used to create a database. After that, records can change but never be added. A warehouse gets new orders every day, so today it would need a new database every day. You can take the state from `intent status`, add the order, and use that as a new seed. But the history and the attempts stay behind in the old file.

**Goals**

- Add a record at any time, also while a run is busy.
- Keep every rule: a recorded state is always legal.
- Nobody can add work that was never done, such as an order that is already "shipped".
- Reporting the same thing twice does no harm.

**Not now:** removing records, and changing the spec of an existing database.

## 2. The main idea

**The spec says what can come in from outside.** That is a new kind of declaration, an `input`. It looks like a capability, but the planner never chooses it. Somebody reports that it happened.

```text
input receive(new order: Order):
    requires order.quantity <= 50
    set order.paid = false
    set order.status = pending
    set order.stock = null
    set order.tracking = null
    emits OrderReceived
```

```sh
intent input receive order=D-new order.sku=WIDGET order.quantity=4
```

- **What the input sets, nobody else can give.** So a new order is always pending and unpaid here. The other fields have to be given; if one is left out, it is `null`, or an error if the field can't be empty.
- **A field that a real step returns must be set to `null`.** Otherwise somebody could make up a tracking number. `intent check` reports it if that is missing.
- **All rules are checked**, as after any other step. If one is broken, nothing is recorded.

Why not allow any record that fits the rules? Because the rules were written for the steps, and not for what people may claim. Two examples with the specs we have:

- The warehouse rules accept a new order that says it is shipped, with a made-up tracking number.
- Add v0.10.0 to the finished release database of v0.9.0, and the plan goes straight from the new version number to the commit. It skips the tests, because the checks still say "passed" from last time. No rule is broken.

With `input`, whoever writes the spec decides what can be added, and thinks about such cases.

## 3. Payments and deliveries

New orders are not the only news from outside. Customers pay, and goods arrive. Those change records that already exist. An input can do that too, as long as it also **adds one new record of its own**:

```text
entity Payment:
    amount: int

input pay(new payment: Payment, order: Order):
    requires not order.paid
    set order.paid = true
    emits PaymentReceived

entity Delivery:
    quantity: int

input deliver(new delivery: Delivery, stock: Stock):
    requires delivery.quantity > 0
    set stock.capacity += delivery.quantity
    set stock.available += delivery.quantity
    emits GoodsDelivered
```

The new record holds what was reported, and its ID shows whether we have heard it before. Without that, a delivery that is reported twice would count twice.

## 4. Reporting twice

Whoever reports something may not get the answer, and try again. So the ID has to come from outside, such as an order number or a payment reference.

| The ID | Result |
|---|---|
| is new | recorded |
| was reported before by the same input, with the same values | nothing happens, and the answer is the same as the first time |
| was reported before with other values, or was in the seed | an error |

This compares with what was reported, not with the record as it is now. The order may have been shipped since.

## 5. While a run is busy

While a real step is going on, the state is frozen, so that what the step predicted stays true. An input then has to wait. I tried three things with a trial version:

| Situation | Result |
|---|---|
| The input simply tries again until it gets in; a run with six steps of 1 second | It got in after the **last** step. There is almost no time between two steps |
| The same, but the run lets a waiting input go first | It got in as soon as the current step was done |
| Something comes in after every step | The run gave up after four inputs, because it allows three conflicts in total |

So two things change in `run`:

- **After each step, it lets waiting inputs go first**, but for at most 1 second. Without that limit, a constant stream of inputs kept a test run from starting its second step for the whole 15 seconds I let it try.
- **It only counts conflicts in a row.** As long as it gets steps done, it goes on.

No step was done twice in these trials. An order that comes in during a run is also picked up by that run, if it matters for the objective.

If a step is waiting for a person ([exit code 3](design-real-steps.md)), the input doesn't wait. It is refused, and says why. Reporting it again later is safe.

## 6. One order can block all others

`fulfil_orders` asks for **all** paid orders to be shipped. Add one that needs more stock than there is, and there is no plan at all, also not for the orders that could be shipped. That is already so with a seed, but there you see it right away. With new orders coming in, one customer could stop the whole warehouse.

It is also not what people ask for. "Ship this new order" is about one order. So I'd add objectives with a parameter:

```text
objective ship_order(order: Order):
    ensure order.status == shipped
```

```sh
intent run ship_order order=D-new
```

I tried this by rewriting the objective by hand. The planner needed no changes, and found the plan for one order next to an impossible one. (When building it, it did turn out to need one: with 30 orders waiting, shipping one took over 50 seconds. Now it takes 0.2.)

It has a price. That one order may take the stock that another needs, and Intent doesn't warn about that. The person who asks for it decides who goes first.

## 7. A history that grows

Finished orders stay in the database. The planner turns out to be very bad at that in the warehouse example, which can cancel shipments:

| Shipped orders, next to 2 new ones | Now | With a fix |
|---:|---:|---:|
| 0 | < 0.1 s | < 0.1 s |
| 20 | 12 s | < 0.1 s |
| 40 | over 50 s | < 0.1 s |
| 1,000 | not tried | 0.5 s |

It considers reserving the old orders again, and cancelling them for that. But an order never becomes `pending` again, since no capability sets that. With the fix, the planner leaves out steps that need a value which a field doesn't have and is never given.

I compared it with the full search on about 85,000 small random cases. Each time it agreed on whether there is a plan, and on how long the shortest one is. This is useful without inputs too, so I'd build it first.

Other specs can still get slow as they grow, and `analyse` doesn't use any shortcut. In the end, old records have to be removed, but that needs [its own design](design-removing-records.md): rules such as "capacity = available + ordered" count the old orders too.

## 8. What can still go wrong

- **Somebody can report something that isn't true**, such as a delivery that never came. Intent checks the rules and not the world. An assistant could do so too, so the MCP server should only offer the inputs that are named when it is started.
- **A wrong input can't be taken back.** You can add an input or capability to the spec that corrects it, but only before you start the database.
- **The ID has to be a good one.** If a program makes up a new ID for each try, the same order comes in twice.
- **One input adds one record.** An order together with its lines takes several inputs, and a run could start in between. The spec then needs a field such as `complete`.
- **Existing databases can't use this**, because a database belongs to one exact spec. The way around it from §1 works: I tried it with the fulfilment example.

The layout of the database doesn't change. An input is an event like any other, with its own name. Older versions refuse a spec with an `input`, so they can't mishandle it.

## 9. Decisions

All five recommendations were accepted.

1. **Only records that the spec allows, through an `input`?** I recommend yes, for the reasons in §2. The cost is that existing specs have to be extended, and need a new database.
2. **Must every input add exactly one new record?** I recommend yes. It makes reporting twice safe. The cost is an extra entity for things like payments.
3. **Should reporting the same thing twice succeed?** I recommend yes, if the values are the same. Otherwise every program that reports something has to work out for itself whether an error matters.
4. **Should an input wait for the current step?** I recommend yes. The alternative is to let it in if the step stays legal either way. That is quicker when steps take long, but changes the part that keeps real steps safe.
5. **Also build objectives for one record?** I recommend yes. Without them, a new order can block the others, and an assistant can't be asked to ship just one.

## 10. Building and testing it

1. **The planner fix** of §7. The comparison with the full search becomes a permanent test.
2. **Inputs:** the language, `intent check`, and `intent input` with the rules of §4.
3. **During a run:** waiting inputs go first, and conflicts are counted in a row. The existing tests that kill Intent at many points then also report things in between, and check that everything is recorded once.
4. **Objectives for one record**, for `plan`, `run` and `analyse`.

After that, the warehouse example gets new orders, payments and deliveries (done), and the MCP server can offer them to an assistant.
