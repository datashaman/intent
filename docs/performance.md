# Performance

Intent searches through possible states, so large problems can take exponentially longer. It has two shortcuts, and both still find a shortest plan whenever there is one. Times here are from one machine and only indicative.

## Filling empty fields

In some domains every step fills one empty field, as in [rostering](../examples/README.md#rostering). Every complete roster then takes the same number of steps, so Intent fills the shifts in one fixed order instead of trying every order ([SPEC §9.1.1](../SPEC.md#911-fill-domains)).

| Roster | Every order | Fixed order |
|---|---:|---:|
| 3 days, 6 shifts, 4 workers | 1,648 states, 2.5 s | 7 states, < 0.1 s |
| 4 days, 8 shifts, 4 workers | 19,506 states, 53 s | 9 states, < 0.1 s |
| 7 days, 14 shifts, 10 workers | not attempted | 15 states, 0.1 s |
| 14 days, 28 shifts, 12 workers | not attempted | 29 states, 0.4 s |

These rosters needed no backtracking. Harder ones can take far longer.

## Steps that don't affect each other

In other domains, Intent works out which steps can't affect each other and doesn't try them in every order ([SPEC §9.1.3](../SPEC.md#913-independent-actions)). In [fulfilment](../examples/README.md#fulfilment), packing one order never affects another:

| Fulfilment | Every order | With the shortcut |
|---|---:|---:|
| 5 orders | 6,309 states, 5 s | 1,041 states, 0.8 s |
| 6 orders | 47,494 states, 41 s | 4,046 states, 4 s |
| 7 orders | over 60 s | 14,220 states, 18 s |
| 5 orders, impossible | 3,865 states, 3 s | 809 states, 0.6 s |

The default limit is 10,000 states, so 7 orders need `--max-states 20000`. This option goes before the command. Reaching the limit does not mean that there is no plan.

Finished records hardly matter, because Intent leaves out steps that can never happen again. This is the [warehouse](../examples/README.md#doing-real-work) with 2 new orders and a history of shipped ones:

| Shipped orders | v0.9.0 | v0.10.0 |
|---|---:|---:|
| 20 | 4,582 states, 12 s | 12 states, < 0.1 s |
| 40 | over 50 s | 12 states, < 0.1 s |
| 1,000 | not attempted | 12 states, 0.6 s |

They do still take some time and memory. This is planning to ship one new order:

| Shipped orders | v0.11.0 | v0.12.0 |
|---|---:|---:|
| 10,000 | 6 s, 5.4 GB | 2 s, 0.2 GB |
| 20,000 | out of memory | 5 s, 0.3 GB |
| 40,000 | not attempted | 10 s, 0.5 GB |

## One record out of many

An objective about one record, such as `ship_order(order=o1)`, hardly depends on how many others are waiting. These all want the same product, which is in two warehouses:

| Waiting orders | Ship one | Ship all |
|---:|---:|---:|
| 4 | 6 states, < 0.1 s | 498 states, 0.4 s |
| 5 | 6 states, < 0.1 s | 1,832 states, 2 s |
| 30 | 6 states, 0.2 s | not attempted |
| 100 | 6 states, 2 s | not attempted |

Each order that is shipped this way is decided by itself, so it may take what another one needs.

## What is still slow

- **Impossible rosters**, unless you use clingo. The staffing rules link the shifts, so few orders can be skipped. With too few senior shifts available, 4 days and 4 workers took 2,847 states and 6 s, and 5 workers reached the limit.
- **Steps that compete for the same thing**, such as reservations from the same stock. Every combination has to be considered.
- **`analyse`**, which always looks at every state. In the warehouse, 8 shipped orders are already too many, because each could still be cancelled. [Cleaning up old orders](../examples/README.md#cleaning-up-old-orders) helps.

## Using clingo

For domains that only fill empty fields, you can hand the search to [clingo](https://potassco.org/clingo/), an established solver. It is optional:

```sh
pip install -e '.[solver]'
intent --spec examples/rostering.intent --db roster-clingo.db run roster_filled --solver clingo
```

It is quick to show that a roster is impossible, where the built-in planner is weakest. Other domains ignore the option. So does planning around a real step that failed.

Intent still checks every step of clingo's plan. An answer of "impossible" can't be checked that way, so it relies on clingo. See [SPEC §9.1.2](../SPEC.md#912-optional-solver).
