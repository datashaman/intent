# Intent — executable domain language (v0.13)

[![Test](https://github.com/datashaman/intent/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/datashaman/intent/actions/workflows/test.yml)

**Experiment:** can business declarations determine what an application does, without a predefined workflow?

You describe the things in your domain, what can be done to them, and the rules that must always hold. Then you state an objective. Intent works out which steps to take and in what order, checks every one against the rules, and can run your own commands to carry them out.

It is a small Python interpreter with no dependencies. It contains no AI, and no code for any particular domain.

```text
capability reserve(order: Order, stock: Stock):
    requires order.paid
    requires order.status == pending
    requires stock.available >= order.quantity

    set stock.available -= order.quantity
    set order.status = reserved
    set order.stock = stock.id

    emits StockReserved

invariant nonnegative_stock:
    forall stock in Stock:
        stock.available >= 0

objective fulfil_orders:
    ensure forall order in Order:
        order.paid implies order.status == shipped
```

This is shortened from [examples/fulfilment.intent](examples/fulfilment.intent).

## Quick start

You need Python 3.11 or later. From the project root:

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
intent --db fulfilment.db plan fulfil_orders
intent --db fulfilment.db run fulfil_orders
```

Without installing anything, `python3 -m intent_runtime` does the same as `intent`.

`plan` shows the steps; `run` carries them out and records each one. Running it again does nothing, because the objective already holds. To start over, use a new database file.

**[Walk through the examples](examples/README.md)** to see what it can do, from a stock allocation puzzle to real commands that fail.

## Commands

| Command | What it does |
|---|---|
| `intent plan OBJECTIVE` | Show the steps without doing them |
| `intent run OBJECTIVE` | Record each step as done. With `--handlers FILE`, really do it ([example](examples/README.md#doing-real-work)) |
| `intent run OBJECTIVE order=ID` | The same for one record, if [the objective is about one](SPEC.md#35-invariant-objective-evaluation). Also works for `plan` and `analyse` |
| `intent analyse OBJECTIVE` | Say whether the objective needs planning at all, or is really a script |
| `intent input NAME ...` | Report something from outside, such as a new order, if the spec has an [`input`](SPEC.md#38-input) for it. During a run, it waits for the current step |
| `intent cleanup --unchanged-for DAYS` | Remove old records, if the spec has a [`cleanup`](SPEC.md#39-cleanup) for them. With `--dry-run`, it only says which. During a run, it waits for the current step |
| `intent adopt` | Let an existing database follow its spec again after [a change to the spec](examples/README.md#changing-the-spec). If the records don't fit, nothing changes and it says what is missing |
| `intent status` | Show the current state, and which objectives hold |
| `intent events` | List every recorded change, with values before and after |
| `intent attempts` | List real steps and what became of them |
| `intent resolve ID done` | Say what happened to a real step when Intent can't tell (or `not-done`) |
| `intent check SPEC...` | Check specs and their seeds without a database, for an editor or CI |
| `intent mcp-tools SERVER...` | Print the tools of an MCP server as a handlers file to finish ([example](examples/README.md#using-an-mcp-server)). Give a command that starts it, or [its address](examples/README.md#using-an-mcp-server-on-the-web) |
| `intent mcp-server` | Let an assistant such as Claude look at the state and make plans ([how to set it up](examples/README.md#letting-an-assistant-use-it)). With `--handlers FILE` it can also carry out a plan, and with `--input NAME` report that input. It sees everything in the database, and what failed commands printed |

These options go before the command:

- `--spec FILE`: the domain. The default is `examples/fulfilment.intent`.
- `--seed FILE`: the starting state. The default is the file next to the spec, such as `fulfilment.seed.json`. It is only used to create a new database.
- `--db FILE`: the database, `intent.db` by default. It belongs to one exact spec. After any change to that, even to a comment, move the database with `intent adopt`.

## Documentation

| | |
|---|---|
| [examples/README.md](examples/README.md) | Start here: each example, and what it shows |
| [SPEC.md](SPEC.md) | The exact rules of the language and the runtime |
| [release/README.md](release/README.md) | How this project publishes its own releases with Intent |
| [docs/performance.md](docs/performance.md) | How large a problem it can handle, and using the clingo solver |
| [docs/design-real-steps.md](docs/design-real-steps.md) | Why real steps work the way they do |
| [docs/design-returned-values.md](docs/design-returned-values.md) | Why rules can't read the values that real steps return |
| [docs/design-mcp-tools.md](docs/design-mcp-tools.md) | Why steps that call MCP tools work the way they do |
| [docs/design-combined-arguments.md](docs/design-combined-arguments.md) | Why MCP tools without a reference number can still be checked |
| [docs/design-mcp-web.md](docs/design-mcp-web.md) | Why MCP servers on the web need more care than ones on your computer |
| [docs/design-intent-as-mcp-server.md](docs/design-intent-as-mcp-server.md) | Why an assistant can use Intent the way it does, and how a trial with Claude went |
| [docs/design-adding-records.md](docs/design-adding-records.md) | How new records come in while Intent is in use |
| [docs/design-removing-records.md](docs/design-removing-records.md) | How old records are removed again |
| [docs/design-changing-the-spec.md](docs/design-changing-the-spec.md) | How a database moves to a changed spec |

## Limits

This is a research prototype for small problems, not a production workflow engine.

- **Search is exhaustive.** It doesn't scale to large problems as written.
- **All steps cost the same.** It finds the fewest steps, not the cheapest or fastest.
- **A step can't add or remove records.** New ones are reported from outside, and old ones can be cleaned up.
- **Cleaning up doesn't erase anything.** The values stay in the history.
- **There is no** authorization, scheduling, parallel work or approval by people.
- **Rules can't depend on a value that a real step returns**, such as a price. They can only ask whether it is there.
- **Nothing is undone automatically.**
- **Real steps need Linux or macOS.**

## Development

```sh
python -m unittest -v
pip install ruff==0.17.8
ruff check . && ruff format .
```

CI runs the same checks. The solver tests are skipped unless clingo is installed: `pip install -e '.[solver]'`.

## Licence

[MIT](LICENSE)
