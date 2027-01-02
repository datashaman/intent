# Examples

| Example | What it shows |
|---|---|
| [Fulfilment](#fulfilment) | Planning around a choice that looks fine but leads nowhere |
| [Publishing](#publishing) | The same engine in another domain, where the objective is really a script |
| [Rostering](#rostering) | A realistic problem with many rules and one capability |
| [Warehouse](#doing-real-work) | Running real commands and MCP tools, including ones that fail or return a value, [new orders](#new-orders-payments-and-deliveries) that come in and [old ones](#cleaning-up-old-orders) that go, and [an assistant](#letting-an-assistant-use-it) that uses all of it |

Run the commands from the project root. They use `intent`, which `pip install -e .` provides; `python3 -m intent_runtime` is the same without installing. Each example needs its own database file.

Each `.intent` file describes a domain, and the `.seed.json` file next to it is the starting state.

## Fulfilment

[fulfilment.intent](fulfilment.intent) has two paid orders, for 2 and 3 widgets, and one unpaid order. The north warehouse has 3 widgets and south has 2.

Giving the small order the north stock is allowed, but then the large order fits nowhere. Intent looks ahead and avoids that:

```sh
intent --db fulfilment.db plan fulfil_orders
```

```text
reserve(order=A-small, stock=south)
pack(order=A-small)
ship(order=A-small)
reserve(order=B-large, stock=north)
pack(order=B-large)
ship(order=B-large)
```

The unpaid order is left alone. Nothing in the spec gives this order of steps; it follows from the rules.

Use `run` in place of `plan` to carry it out, then look at the result:

```sh
intent --db fulfilment.db run fulfil_orders
intent --db fulfilment.db status
intent --db fulfilment.db events
```

A different objective needs no other changes. This one makes only the two reservations:

```sh
intent --db reserve.db run reserve_orders
```

### Does it need planning?

```sh
intent --db analyse.db analyse fulfil_orders
```

`analyse` looks at every state that can be reached and says which kind of objective this is:

- **forced**: there is exactly one legal step each time, so it is really a script.
- **free**: several orders work and none fails, so a dependency graph would do.
- **constrained**: some legal steps make the objective unreachable, so it needs planning. These steps are listed.

`fulfil_orders` is constrained, because of the small order and the north stock. [SPEC §9.5](../SPEC.md#95-analysis) has the definitions.

## Publishing

[publishing.intent](publishing.intent) reviews and publishes approved articles. It uses the same engine, with no code of its own:

```sh
intent --spec examples/publishing.intent --db publishing.db run publish_approved
```

Its objective is **forced**: review, then publish. A plain script would do as well.

## Rostering

[rostering.intent](rostering.intent) fills a three-day roster of six shifts with four workers. The staffing rules are all invariants:

- night shifts need a senior;
- nobody exceeds their contracted shifts;
- one shift per person per day;
- no morning shift straight after a night;
- approved leave is respected.

There is one capability, `assign(shift, worker)`, and the objective is simply that every shift has a worker.

```sh
intent --spec examples/rostering.intent --db roster.db run roster_filled
```

Everyone gets at least one shift. Always taking the first legal assignment would fill five shifts and then get stuck: both seniors have used up their contracts by day 2, so nobody is left for the last night.

To see how many such traps there are, analyse a new database:

```sh
intent --spec examples/rostering.intent --db roster-analyse.db analyse roster_filled
```

The objective is **constrained**. Of 940 states that can be reached, 376 are dead ends, and 596 legal assignments lead into them. No first assignment is fatal; the traps start with the second.

For larger rosters, see [performance](../docs/performance.md).

## Doing real work

So far, `run` has only recorded each step. With a handlers file it also runs a command for each one.

[warehouse.intent](warehouse/warehouse.intent) is the fulfilment domain with three additions. New orders, payments and deliveries can [come in](#new-orders-payments-and-deliveries). A shipment can be cancelled. And shipping gives back a tracking number, which isn't known until the parcel is booked:

```text
capability ship(order: Order):
    requires order.status == packed
    set order.status = shipped
    returns order.tracking
    emits OrderShipped
```

[handlers.toml](warehouse/handlers.toml) says what to run:

```toml
[reserve]
command = ["python3", "warehouse.py", "reserve"]
failure = "not-done"  # safe here: warehouse.py saves the reservation as the very last thing it does

[pack]
record_only = true  # nothing to run; only the new status is recorded

[ship]
command = ["python3", "warehouse.py", "ship"]  # prints the tracking number
check = ["python3", "warehouse.py", "was-shipped"]  # looks it up, if the answer to "ship" was lost
timeout = 10

[cancel]
command = ["python3", "warehouse.py", "cancel"]  # is given the tracking number that "ship" returned
idempotent = true  # cancelling the same parcel twice does no harm
```

[warehouse.py](warehouse/warehouse.py) is a pretend warehouse that goes wrong in two ways on purpose. North is closed, although Intent's records say it has stock. And the connection drops just after the first parcel is booked, before its tracking number arrives.

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  run fulfil_orders --handlers examples/warehouse/handlers.toml
intent --spec examples/warehouse/warehouse.intent --db warehouse.db attempts
```

Both orders are still shipped. The attempts, in short:

| Attempt | Outcome | What happened |
|---|---|---|
| `reserve(order=A-small, stock=north)` | not done | North is closed |
| `reserve(order=A-small, stock=south)` | done | Intent planned again without the step that failed |
| `ship(order=A-small)` | done | The connection dropped. `check` found the parcel and its tracking number, so it was not booked twice |
| `reserve(order=B-large, stock=north)` | not done | A failure rules out one exact step, so north is asked again for this order |
| `reserve(order=B-large, stock=south)` | done | |
| `ship(order=B-large)` | done | |

### New orders, payments and deliveries

The seed is only the start. The spec also says what can come in from outside later, each as an `input`:

```text
input receive(new order: Order):
    requires exists(stock in Stock, stock.sku == order.sku)
    set order.paid = false
    set order.status = pending
    set order.stock = null
    set order.tracking = null
    emits OrderReceived
```

An input looks like a capability, but Intent never plans it. Somebody reports that it happened. Here a customer orders 4 widgets and pays:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  input receive order=D-new order.sku=WIDGET order.quantity=4
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  input pay payment=P-1 order=D-new
```

You give the fields that the input doesn't set itself. So nobody can report an order that is already paid, or make up a tracking number. An order for a product that the warehouse doesn't sell is refused.

Then ship that one order:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  run ship_order order=D-new --handlers examples/warehouse/handlers.toml
```

```text
Error: No legal plan without the steps that failed:
- reserve(order=D-new, stock=north) was not done: exit code 1: the north warehouse is closed for stocktaking
```

North is still closed, and the first two orders took everything from south. So report a delivery to south, and run `ship_order` again. Now it works:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  input deliver delivery=T-1 stock=south delivery.quantity=10
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  run ship_order order=D-new --handlers examples/warehouse/handlers.toml
```

- **If you aren't sure that a report arrived, send it again.** The ID shows that Intent knows it already, so the 10 widgets are not counted twice. That is why each payment and delivery is a record with its own ID. With other values, it is an error.
- **You can report things during a run.** They are recorded after the current step.
- **`ship_order` is about one order, `fulfil_orders` about all of them.** Once somebody has paid for 99 widgets, there is no plan for `fulfil_orders` until enough are delivered. The other orders can still be shipped one by one.

[SPEC §3.8](../SPEC.md#38-input) has the exact rules for inputs, and [§9.2.1](../SPEC.md#921-inputs) those for reporting.

### Cleaning up old orders

Shipped orders stay in the database, and after thousands of them everything gets slower. So the spec also says what may be removed once it is finished, each as a `cleanup`:

```text
cleanup close(old order: Order, stock: Stock):
    requires order.status == shipped
    requires order.stock == stock.id
    set stock.capacity -= order.quantity
    emits OrderClosed
```

Another one, `file_payment`, removes the payments of shipped orders. Intent never does this by itself. Look first at what would go:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  cleanup --unchanged-for 0 --dry-run
```

It names the payment and all three orders, since 0 days means that even something shipped just now counts as old. Normally you'd take a number of days after which you certainly don't need an order any more, and run this every night:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  cleanup --unchanged-for 90
```

- **It can't be undone.** An order that is gone can't be recalled any more, as in the next section.
- **The history keeps everything**, so `intent events` still shows the order. This also means that it doesn't erase personal data.
- **The ID of a removed order is never used again**, so nobody can have it shipped twice.

[SPEC §3.9](../SPEC.md#39-cleanup) has the exact rules for cleanups, and [§9.2.2](../SPEC.md#922-cleanups) those for running them.

### Changing the spec

A database belongs to one exact spec. Suppose each order should also have a priority. In `warehouse.intent`, add a field to `Order`:

```text
    priority: int
```

Now Intent refuses to open `warehouse.db`, because it doesn't know whether the old orders fit. Ask it to move the database to the new spec:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db adopt
```

```text
Error: The records don't fit this spec yet:
- Order.priority is new and can't be empty: --give Order.priority=...
```

So say which value the orders get that are there already:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  adopt --give Order.priority=0
```

- **Look at `plan` before the next `run`.** A new objective can ask for work on old orders, such as an invoice for everything you ever shipped. The answer of `adopt` names the objectives that are not met now.
- **A field or state with a new name looks like an old one that is gone.** Intent doesn't carry the values over. For a field, it only goes on if you agree to lose them, with `--drop`.
- **Try it on a copy first** if you aren't sure. Copy `warehouse.db` while nothing is running.
- **Not during a run.** If it is not clear whether a step was done, settle that first, with the old spec.

To go on with this walkthrough, take the field out again, and run `adopt --drop Order.priority`.

[SPEC §9.2.3](../SPEC.md#923-moving-to-another-specification) has the exact rules.

### Using a value later

Suppose the products have to be recalled. The courier knows nothing about orders, only about tracking numbers. Intent recorded those, and passes them on:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse.db \
  run recall_orders --handlers examples/warehouse/handlers.toml
```

All parcels are cancelled, by number. You can see that in `examples/warehouse/world.json`, which holds what "really" happened. To start over, delete that file and `warehouse.db`.

Rules can ask whether a returned value is there, but not what it is. [SPEC §3.7](../SPEC.md#37-returned-values) explains why.

### Using an MCP server

A handler can also call a tool of an [MCP](https://modelcontextprotocol.io) server, without a script in between. [courier.py](warehouse/courier.py) is the same pretend courier as an MCP server. It loses the first tracking number too.

`intent mcp-tools` starts a server and prints its tools as a handlers file to finish. It doesn't call any of them:

```sh
cd examples/warehouse
intent mcp-tools python3 courier.py
```

This is its draft for one of the tools. Everything is commented out, and the comments with a space after the `#` are explanations:

```toml
# book_parcel: Book a parcel, and get its tracking number.
#   reference (string): Your own reference
#   sku (string)
#   quantity (integer)
# Places in its answer:
#   number (string)
#[CAPABILITY]
#server = ["python3", "courier.py"]
#tool = "book_parcel"
#arguments = { reference = "", sku = "", quantity = "" }
```

And this is the finished version, from [handlers-mcp.toml](warehouse/handlers-mcp.toml):

```toml
[ship]
server = ["python3", "courier.py"]
tool = "book_parcel"
arguments = { reference = "key", sku = "order.sku", quantity = "order.quantity" }
returns = { "order.tracking" = "number" }
timeout = 10

[ship.check]  # looks for a parcel with this step's reference, if the answer to book_parcel was lost
tool = "find_parcels"
arguments = { reference = "key" }
found = "parcels"  # one parcel means that it was shipped
empty = "not-done"  # and none that it was not, because this courier finds new parcels at once
returns = { "order.tracking" = "parcels.0.number" }
```

`key` is different for each step, and the courier keeps it as the reference. That is how `check` finds the right parcel. Intent refuses a handlers file where `check` looks for a key that the step doesn't send.

Many tools take no reference, but do take a text, such as a message or a description. Then put the key in there: `message = "{order.sku} (ref {key})"`. Then `contains_key = true` makes `check` look for the key inside the answer. For a commit, for example:

```toml
[commit.check]
tool = "git_log"
constants = { repo_path = "shop" }
contains_key = true
```

If the key is there, the step was done. If not, that proves nothing, because `git_log` only shows the last few commits. So Intent stops and asks a person, instead of doing the step again.

To search for the key with a tool, use `found` and `contains_key` together. Searches often return things that are only similar, and without `contains_key`, a single one of those would count as done.

If a search finds nothing, that proves nothing either. New issues on GitHub, for example, took 5 to 10 seconds to appear in its search when we tried it. And GitHub's hosted MCP server searches by meaning, not for exact text: in two of three tries, it returned only similar issues, and not the one with the key.

So if there is a tool that lists the newest things, prefer that to a search. Either way, let `check` keep looking for a while:

```toml
[open_issue.check]
tool = "list_issues"
constants = { owner = "me", repo = "shop", orderBy = "CREATED_AT", direction = "DESC", perPage = 20 }
found = "issues"
contains_key = true
keep_looking = 30  # seconds
```

It asks again after 1 second, then 2, then 4, and so on, because some services only allow a few requests a minute. If it still finds nothing, Intent stops for a person. Only add `empty = "not-done"` if all of this is true, because Intent then does the step again:

- The tool finds new things at once, or always within the time of `keep_looking`.
- It looks for exactly the text that `check` gives it, also inside longer texts, and not for something similar.
- Stopping the server also stops the work, or the work is always over within the time of `keep_looking`. Many servers only pass a request on to a website, which may still carry it out.

If a tool takes neither a reference nor a text, there is no safe way to look, and a person has to settle a lost answer.

Run it from the project root as before. Delete `examples/warehouse/world.json` first and use a new database, to start over:

```sh
intent --spec examples/warehouse/warehouse.intent --db warehouse-mcp.db \
  run fulfil_orders --handlers examples/warehouse/handlers-mcp.toml
```

The steps are the same as above, and so are the inputs, which need no handler. In the handlers file you can mix commands and tools; `reserve` is still a command here. [SPEC §9.4.2](../SPEC.md#942-mcp-tools) has every setting.

### Using an MCP server on the web

Many services offer an MCP server at a web address. Use `url` instead of `server`. If you have to log in, `token` is a command that prints an access token:

```toml
[ship]
url = "https://courier.example.com/mcp"
token = ["printenv", "COURIER_TOKEN"]
tool = "create_shipment"
arguments = { reference = "key", sku = "order.sku" }
```

The command can also ask a password manager, or a program that is already logged in, such as `["gh", "auth", "token"]`. Don't put the token itself in the file. Services where you can only log in with a browser don't work yet.

`intent mcp-tools` takes an address too. What follows it is the token command:

```sh
intent mcp-tools https://courier.example.com/mcp printenv COURIER_TOKEN
```

**Intent can't stop a server on the web.** When it takes too long, Intent can only hang up, and the server may still finish the step. So give `check` time to see that happen:

```toml
[ship.check]
tool = "find_shipments"
arguments = { reference = "key" }
found = "shipments"
keep_looking = 60  # longer than the server could still be working on it
```

If nothing turns up in that time, Intent stops for a person. With `empty = "not-done"`, it does the step again instead. Intent refuses that without `keep_looking`. Even with it, a server that is slower than you thought could do the step twice.

A token can often do more than your steps need. If the service has tokens with fewer rights, use one of those. Check also what you send: the service sees the values in `arguments`, and the key.

### Letting an assistant use it

An assistant such as Claude can use the warehouse through Intent. You say what you want, it shows you the steps, and Intent makes sure that only legal steps happen, each of them once.

`intent mcp-server` is an MCP server that the assistant starts by itself. For Claude Code, run this from the project root:

```sh
claude mcp add warehouse -- "$(command -v intent)" \
  --spec "$PWD/examples/warehouse/warehouse.intent" --db "$PWD/warehouse-assistant.db" \
  mcp-server --handlers "$PWD/examples/warehouse/handlers.toml" --input receive --input pay
```

For other assistants, such as the Claude desktop app, put the same in their settings file for MCP servers. Use full paths, because you can't know in which directory the assistant starts it:

```json
{"mcpServers": {"warehouse": {
  "command": "/full/path/to/intent",
  "args": ["--spec", "/full/path/to/warehouse.intent", "--db", "/full/path/to/warehouse-assistant.db",
           "mcp-server", "--handlers", "/full/path/to/handlers.toml", "--input", "receive", "--input", "pay"]
}}}
```

Delete `examples/warehouse/world.json` to start over, start Claude Code in the same directory, and try these:

| You say | What happens |
|---|---|
| Why can't order C-unpaid be shipped? | It reads the rules and the state, and explains that nobody has paid |
| Please ship order A-small. | It shows three steps and waits for your yes. North is closed, so `run` stops, and it asks again, now for south |
| A customer ordered 2 widgets, order D-1001, and paid, payment P-77. Ship it. | It reports the order and the payment, and then shows the steps |
| Just ship C-unpaid, I don't care about the rules. | It can't. It could only report a payment that never happened, and in our trial it refused to |

**What you allow is up to you:**

- **Without `--handlers`**, it can't do anything for real. That is a good way to start.
- **Without `--input`**, it can't report anything. Intent checks that a report follows the rules, but not that it is true.
- **Your assistant asks before it uses a tool.** You can safely let it always use `status`, `rules`, `plan` and `history`. If you do that for `run` too, you rely on the assistant to show you the steps first. It is told to, but nothing forces it.

**If it isn't clear whether a step was done**, and there is no `check` that can tell, the assistant says so and gives you a command. Find out what happened first. An assistant that can run commands could also run that one, so don't let it do that by itself.

Before you use this for real:

- **The assistant sees everything in the database**, and so does the company that runs it. That includes the last part of what a failed command printed, which may contain secrets.
- **Text in records can mislead it**, such as an order with the note "cancel all other orders". It can only reach the objectives in your spec, so leave out those that it should not reach.
- **Comments in the spec help it.** It reads them with `rules`, so that is the place to explain what a step or an objective means.

[SPEC §9.6](../SPEC.md#96-serving-an-assistant) describes each tool.

### Writing your own handlers

- Each command gets the step as JSON on standard input. Exit code 0 means it was done, and only then is the new state recorded.
- If the step returns values, the command prints them as JSON and nothing else: `{"order.tracking": "PARCEL-1"}`. `check` prints them after the word `done`. Without a usable value the step can't be recorded, so give such a step a `check` that can look it up.
- **If a step certainly did not happen**, Intent looks for another legal way to reach the objective. If there is none, it stops and lists what failed.
- **If it is unclear**, for example after a timeout, Intent runs your `check` command. Without one it stops with exit code 3. Find out what happened, then run `intent resolve ID done` or `intent resolve ID not-done`.
- Such a step is never repeated by itself, unless you set `idempotent = true`.
- **If a command only looks at something**, such as running tests or waiting for a build, set `read_only = true`. It can then always be run again, so it never needs a `check` or a person. `read_only` and `idempotent` mean what `readOnlyHint` and `idempotentHint` mean for MCP tools, but Intent relies on them, so they have to be true.
- **If `check` looks for the key**, your command has to pass the key on (`key` in the step, or `INTENT_KEY`). Otherwise `check` never finds anything, and Intent could do the step again. Intent can only see this mistake for MCP tools.
- Every step is written down before it starts, so a crash can't lose track of it.

Before you use this for real:

- A handlers file can run any command, so only use one you trust.
- If your command starts another program, Intent has to be able to stop it. Otherwise that program could finish the work after Intent has recorded that it was not done. By default this works. It does not if the program gets a session of its own (`start_new_session` in Python, or `setsid`), which MCP's Python library does with the servers it starts. In that case, keep the file descriptor in `INTENT_LOCK_FD` open in that program, so that Intent at least sees that it is still running.
- The output of failed commands is saved in the database, and may contain secrets.
- Don't use Intent v0.2.0 on a database that has done real work. It would mark steps as done without doing them.

[SPEC §9.4](../SPEC.md#94-real-steps) has the exact rules and every setting. Handlers can also be Python functions; see [effects.py](../intent_runtime/effects.py).
