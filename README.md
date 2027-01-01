# Intent — executable domain language (v0.2)

[![Test](https://github.com/datashaman/intent/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/datashaman/intent/actions/workflows/test.yml)

**Experiment:** can business declaratives determine executable application behaviour without a predefined workflow?

Intent is a small, dependency-free Python interpreter for a readable domain-specific language. It deliberately contains no AI, user interface, HTTP API, or domain-specific Python application code.

## Run

From the project root, using Python 3.11+ (no third-party dependencies):

```sh
python -m unittest -v
python -m intent_runtime --db fulfilment.db plan fulfil_orders
python -m intent_runtime --db fulfilment.db run fulfil_orders
python -m intent_runtime --db fulfilment.db status
python -m intent_runtime --db fulfilment.db events
python -m intent_runtime --db fulfilment.db analyse fulfil_orders
```

`check` parses and type-checks specs without touching a database, and validates each spec's seed if one sits next to it. Use it in an editor or CI:

```sh
python -m intent_runtime check examples/*.intent
```

`analyse` (or `analyze`) tells you whether an objective needs a planner at all. It explores every reachable state and classifies the objective:
- **forced**: exactly one legal action at each step, so it's really a script;
- **free**: several orders work and none fails, so a dependency graph would do;
- **constrained**: some legal actions make the objective unreachable, so it needs planning. The dead ends are listed.

`fulfil_orders` is constrained: reserving the small order from north first is legal but fatal. `publish_approved` is forced (review, then publish). See [SPEC.md §9.5](SPEC.md#95-analysis).

Optionally, `pip install -e .` (in a virtualenv) also installs an `intent` command that is the same as `python -m intent_runtime`. `--spec` defaults to `examples/fulfilment.intent`, and `--seed` defaults to the file next to the spec with `.intent` replaced by `.seed.json`, so `--spec examples/publishing.intent` is enough to run the publishing example. `intent --version` prints the version. Generated `*.db` files are git-ignored.

CI also lints and checks formatting with [Ruff](https://docs.astral.sh/ruff/) (configured in `pyproject.toml`). To match it locally: `pip install ruff==0.17.8`, then `ruff check .` and `ruff format .`.

A second run of an achieved objective performs no additional transitions. Use a new database filename to start from the seed again. Existing databases are pinned to the specification hash; changing the DSL requires a new database in this version.

## The first experiment

Two paid orders require 2 and 3 widgets respectively. The north warehouse has 3 widgets and the south warehouse has 2. There is also one unpaid order.

A greedy allocation of the small order to north prevents the large order from progressing. The interpreter explores legal paths and finds:

```
reserve(order=A-small, stock=south)
pack(order=A-small)
ship(order=A-small)
reserve(order=B-large, stock=north)
pack(order=B-large)
ship(order=B-large)
```

The unpaid order remains pending. The runtime checks inventory conservation, stock availability, payment and reference integrity on every state transition. Every committed action emits a journal event with before/after values.

Try another objective in the same domain with an empty database:

```sh
python -m intent_runtime --db reserve.db run reserve_orders
```

This derives only the two reservations, not packing or shipping. No runtime code changes are required.

The interpreter is domain-independent. A second example proves that the same engine can plan document publishing:

```sh
python -m intent_runtime --spec examples/publishing.intent --db publishing.db run publish_approved
```

## A realistic domain: shift rostering

`examples/rostering.intent` fills a three-day roster (six shifts, four workers) under real staffing rules, all written as invariants:

- night shifts need a senior;
- nobody exceeds their contracted shifts;
- one shift per person per day;
- no morning shift straight after a night;
- approved leave is respected.

There is a single capability, `assign(shift, worker)`, and the objective is simply "every shift has a worker".

```sh
python -m intent_runtime --spec examples/rostering.intent --db roster.db run roster_filled
python -m intent_runtime --spec examples/rostering.intent --db roster.db analyse roster_filled
```

The planner produces a valid roster in which everyone gets at least one shift. `analyse` classifies the objective as **constrained**: of 940 reachable states, 376 are dead, and 596 legal assignments lead into them. No first move is fatal; the traps appear from the second assignment on. A naive executor that always takes the first legal assignment fills five shifts and then gets stuck: it put both seniors on days 1 and 2, which uses up their contracts, so nobody is left for the night of day 3.

### Scaling

Rostering only ever fills empty fields, so every complete roster takes the same number of steps. The planner detects such domains ([SPEC.md §9.1.1](SPEC.md#911-fill-domains)) and fills shifts in one fixed order, depth-first, instead of trying every order. Times are from one machine and indicative only:

| Roster | Every order | Fixed order |
|---|---:|---:|
| 3 days, 6 shifts, 4 workers | 1,648 states, 2.5 s | 7 states, < 0.1 s |
| 4 days, 8 shifts, 4 workers | 19,506 states, 53 s | 9 states, < 0.1 s |
| 7 days, 14 shifts, 10 workers | not attempted | 15 states, 0.1 s |
| 14 days, 28 shifts, 12 workers | not attempted | 29 states, 0.4 s |

These rosters needed no backtracking; harder ones can take exponentially longer.

In other domains, the planner works out which actions cannot affect each other, including through invariants, and skips orderings that only differ in those ([SPEC.md §9.1.3](SPEC.md#913-independent-actions)). In fulfilment, packing one order never affects another:

| Fulfilment | Every order | Independent orderings skipped |
|---|---:|---:|
| 5 orders | 6,309 states, 5 s | 1,041 states, 0.8 s |
| 6 orders | 47,494 states, 41 s | 4,046 states, 4 s |
| 7 orders | over 60 s | 14,220 states, 18 s |
| 5 orders, impossible | 3,865 states, 3 s | 809 states, 0.6 s |

Both shortcuts still find a shortest plan whenever there is one. The default limit is 10,000 states, so 7 orders need `--max-states 20000`. These things still scale badly:

- **Impossible rosters**, unless you use clingo (below). Shifts depend on each other through the staffing rules, so few orderings can be skipped. With too few senior shifts available, 4 days and 4 workers took 2,847 states and 6 s, and 5 workers hit the 10,000-state limit.
- **Actions that compete for the same thing**, such as reservations from the same stock. Every combination still has to be considered.
- **`analyse`**, which always explores the whole state graph.

### Using clingo

For domains that only fill empty fields, you can hand the search to [clingo](https://potassco.org/clingo/), an established solver. It is an optional extra; the core still has no dependencies.

```sh
pip install -e '.[solver]'
intent --spec examples/rostering.intent --db roster.db run roster_filled --solver clingo
```

It is quick to show that a roster is impossible, which is the built-in planner's weak spot. Other domains, such as fulfilment, ignore the option and use the built-in planner. Every step of a plan is still checked here before it is committed; an "impossible" answer relies on clingo. See [SPEC.md §9.1.2](SPEC.md#912-optional-solver).

## Language

```text
domain fulfilment

entity Order:
    sku: str
    quantity: int
    paid: bool
    status: enum(pending, reserved, packed, shipped)
    stock: ref(Stock)?

capability reserve(order: Order, stock: Stock):
    requires order.paid
    requires order.status == pending
    requires stock.sku == order.sku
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

See `examples/fulfilment.intent` for the complete domain and [SPEC.md](SPEC.md) for the full language and runtime specification. State lives in a separate JSON seed; after initialization SQLite owns the live state.

| Declaration | Meaning |
|---|---|
| `entity` | Named entity type with typed, required fields and implicit immutable string `id` |
| `capability` | Parameterized state transition with preconditions, atomic field effects and event |
| `invariant` | Predicate that must hold initially and after every simulated or committed transition |
| `objective` | Desired state, expressed as a boolean predicate |
| `evaluation` | A named boolean assessment reported separately from constraints |

### Compact grammar

```text
domain       := "domain" NAME declarations
declaration  := entity | capability | invariant | objective | evaluation
entity       := "entity" NAME ":" NEWLINE INDENT field+ DEDENT
field        := NAME ":" type ["?"]
type         := "int" | "str" | "bool" | "enum(" NAME ("," NAME)* ")"
                | "ref(" NAME ")"
capability   := "capability" NAME "(" [binding ("," binding)*] ")" ":"
                NEWLINE INDENT clause+ DEDENT
binding      := NAME ":" NAME
clause       := "requires" expression
                | "set" NAME "." NAME ("=" | "+=" | "-=") expression
                | "emits" NAME
invariant    := "invariant" NAME ":" NEWLINE INDENT predicate DEDENT
objective    := "objective" NAME ":" NEWLINE INDENT "ensure" predicate DEDENT
evaluation   := "evaluation" NAME ":" NEWLINE INDENT predicate DEDENT
predicate    := expression | ("forall" | "exists") NAME "in" NAME ":"
                NEWLINE INDENT predicate DEDENT
```

Expressions support integer/string/boolean/null values, bare enum constants, entity field references, integer arithmetic, comparison, boolean operators, top-level infix `implies`, and quantified/aggregate forms:

- `forall(order in Order, order.paid)`
- `exists(stock in Stock, stock.available > 0)`
- `sum_where(order in Order, order.quantity, order.stock == stock.id)`

The expression interpreter uses a restricted Python AST for parsing and manually evaluates only supported nodes; it never calls Python `eval()` or `exec()`. Field and entity references resolve, and every expression is statically type-checked (including null guards), when the specification is parsed. All effect RHS expressions read the pre-transition snapshot. Duplicate writes, including aliased parameter targets, are prohibited. Invariants are checked on the resulting snapshot.

## Runtime

1. Parse the language into a domain model.
2. Validate entity schemas, references and invariants.
3. Bind capabilities to existing entity instances.
4. Simulate their preconditions and effects; reject illegal successors.
5. Search the legal state graph until the objective holds: breadth-first, skipping redundant orderings, or depth-first where every plan has the same length.
6. Revalidate and commit each selected transition using a revision check.
7. Atomically persist state and the corresponding event in SQLite.
8. Evaluate the persisted state. On restart or revision conflict, plan again from current state.

The planner is deterministic and minimises the **number of actions**, not financial cost or elapsed time. It distinguishes an exhausted state graph from reaching the configured search limit. Its total search memory can grow with the size of reachable state.

## Doing real work

By default, committing an action only records it. A handlers file says what to run for each step. This one is [examples/warehouse/handlers.toml](examples/warehouse/handlers.toml), for the same unchanged `fulfilment.intent`:

```toml
[reserve]
command = ["python3", "warehouse.py", "reserve"]
failure = "not-done"  # safe here: warehouse.py saves the reservation as the very last thing it does

[pack]
record_only = true  # nothing to run; only the new status is recorded

[ship]
command = ["python3", "warehouse.py", "ship"]
check = ["python3", "warehouse.py", "was-shipped"]  # a failure may have come after the parcel was booked
timeout = 10
```

`warehouse.py` is a pretend warehouse that goes wrong in two ways on purpose: north is closed although Intent's records say it has stock, and the connection drops just after the first parcel is booked.

```bash
python -m intent_runtime --seed examples/warehouse/seed.json --db warehouse.db \
  run fulfil_orders --handlers examples/warehouse/handlers.toml
python -m intent_runtime --db warehouse.db attempts
```

Both orders are still shipped. The attempts, in short:

| Attempt | Outcome | |
|---|---|---|
| `reserve(order=A-small, stock=north)` | not done | the north warehouse is closed for stocktaking |
| `reserve(order=A-small, stock=south)` | done | planned again, without the step that failed |
| `ship(order=A-small)` | done | lost the connection; `check` found that it was booked, so it was not booked twice |
| `reserve(order=B-large, stock=north)` | not done | each failure rules out one exact step, so north is asked again |
| `reserve(order=B-large, stock=south)` | done | |
| `ship(order=B-large)` | done | |

What "really" happened is in `examples/warehouse/world.json`. To start over, delete that file and `warehouse.db`.

Each command gets the step as JSON on standard input. Exit code 0 means done, and only then is the new state recorded. Every step is written down before it starts, so a crash cannot lose track of it.

If a step certainly did not happen, Intent looks for another legal way to reach the objective without it, such as filling the order from the other warehouse. If there is none, it stops and lists what failed.

If it is unclear whether a step happened, for example because it timed out, Intent uses `check` to find out. Without one it stops with exit code 3, until you look and run `intent resolve ID done` or `intent resolve ID not-done`. It never repeats such a step by itself unless you set `idempotent = true`.

This needs Linux or macOS. Don't use v0.2.0 on a database that has done real work: it would mark steps as done without doing them. [SPEC §9.4](SPEC.md#94-real-steps) has the details.

## What this validates

- Behaviour can be selected by an objective rather than an explicit workflow.
- Legal actions can be composed from contracts.
- Invariants independently constrain both planning and execution.
- A runtime can interpret different domains without domain-specific Python.
- A previously started objective can be resumed from persisted state, by requesting it again.

## What this does not validate

This is a small-state research prototype, not a production workflow engine.

- No authorization, timers, durable objective scheduling, human tasks, entity creation/deletion, or distributed transactions.
- Search is exhaustive within its stated bound and will not scale to large real-world domains as written.
- No optimizer for cost, risk, priority or time; all actions have equal cost.
- No LLM integration; the eventual role of an LLM would be proposing objectives/plans or translating user intent, not executing unchecked transitions.
- No general simulation of concurrent, irreversible or nondeterministic effects. Effects are predictions; values observed from a real step cannot be recorded yet.

[DESIGN-v0.3.md](DESIGN-v0.3.md) explains how real steps were designed, and what they leave out.
