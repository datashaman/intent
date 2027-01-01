# Intent language specification — v0.1 (draft)

This document defines the Intent language and the runtime semantics of the reference interpreter (`intent_runtime`). Where this document and the implementation disagree, that is a bug in one of them; [§10](#10-known-gaps-and-unspecified-behaviour) lists the places where the current behaviour is known to be accidental rather than designed.

The key words **MUST**, **MUST NOT** and **MAY** are used in their RFC 2119 sense.

## Contents

1. [Overview](#1-overview)
2. [Lexical structure](#2-lexical-structure)
3. [Declarations](#3-declarations)
4. [Expressions](#4-expressions)
5. [Static validation](#5-static-validation)
6. [State model](#6-state-model)
7. [Evaluation semantics](#7-evaluation-semantics)
8. [Transitions](#8-transitions)
9. [Planning and execution](#9-planning-and-execution)
10. [Known gaps and unspecified behaviour](#10-known-gaps-and-unspecified-behaviour)
11. [Conformance](#11-conformance)

---

## 1. Overview

An Intent **specification** is a single UTF-8 text file (conventionally `*.intent`) describing one **domain**:

- **entities** — record types with typed fields;
- **capabilities** — parameterised state transitions with preconditions, effects and an event;
- **invariants** — predicates that every reachable state must satisfy;
- **objectives** — predicates describing desired states;
- **evaluations** — predicates reported about a state but never enforced.

A specification is paired with a **seed** (a JSON state, [§6](#6-state-model)). Given an objective, the runtime searches for a sequence of legal transitions from the current state to a state where the objective holds, then commits those transitions durably. There is no workflow in the specification; the order of actions is derived.

## 2. Lexical structure

### 2.1 Lines and indentation

- A specification is processed line by line.
- Lines that are empty, contain only whitespace, or whose first non-whitespace character is `#` are **ignored**. There are no trailing comments: `#` after other content on a line is not a comment.
- Indentation MUST use spaces. A tab anywhere on a significant line is an error.
- Leading and trailing whitespace is stripped from each significant line after its indentation (the count of leading spaces) is recorded.
- A line with indentation `0` starts a **declaration**. All following lines with indentation `> 0` form its **body**, up to the next line with indentation `0`.
- Indentation width is not fixed; only relative depth matters ([§3.6](#36-predicate-blocks)).

### 2.2 Identifiers

```text
NAME := [A-Za-z_] \w*
```

`\w` follows Python's Unicode-aware definition. Identifiers are case-sensitive.

### 2.3 Reserved words

The following have fixed meaning and MUST NOT be used as enum values: `true`, `false`, `null`, `forall`, `exists`, `sum_where`, `implies`.

Declaration keywords (`domain`, `entity`, `capability`, `invariant`, `objective`, `evaluation`) and clause keywords (`requires`, `set`, `emits`, `ensure`) are recognised by position only.

Because expressions use Python's tokenizer, Python keywords (`and`, `or`, `not`, `in`, `if`, `True`, …) are also effectively reserved inside expressions (see [§10](#10-known-gaps-and-unspecified-behaviour)).

## 3. Declarations

### 3.1 Grammar

Whitespace shown as a single space MUST be exactly one space, except inside the expression, type and parameter positions noted below.

```text
specification := domain_decl declaration*
domain_decl   := "domain" " " NAME                       (first significant line, indent 0)
declaration   := entity | capability | invariant | objective | evaluation

entity        := "entity" " " NAME ":" NEWLINE  field+
field         := NAME WS? ":" WS? type                   (one per body line)
type          := base_type ["?"]                          (no whitespace before "?")
base_type     := "int" | "str" | "bool"
               | "enum(" NAME (WS? "," WS? NAME)* ")"
               | "ref(" NAME ")"

capability    := "capability" " " NAME "(" [param ("," param)*] "):" NEWLINE  clause+
param         := WS? NAME ":" WS? NAME WS?
clause        := "requires" " " expression
               | "set" " " NAME "." NAME WS? ("=" | "+=" | "-=") WS? expression
               | "emits" " " NAME

invariant     := "invariant" " " NAME ":" NEWLINE  predicate_block
objective     := "objective" " " NAME ":" NEWLINE  "ensure" " " predicate_block
evaluation    := "evaluation" " " NAME ":" NEWLINE  predicate_block

predicate_block := quantifier_header NEWLINE predicate_block   (body more deeply indented)
                 | expression
quantifier_header := ("forall" | "exists") " " NAME " in " NAME ":"
```

### 3.2 `domain`

Exactly one, on the first significant line, at indent 0. Its name is informational.

### 3.3 `entity`

```text
entity Order:
    quantity: int
    status: enum(pending, shipped)
    stock: ref(Stock)?
```

- Each body line declares one field. At least one field is required.
- Field names MUST be unique within the entity and MUST NOT be `id`.
- Every entity has an implicit, read-only field `id` of type string, whose value is the record's key in the state ([§6](#6-state-model)).
- A trailing `?` makes the field **nullable**. Fields without `?` MUST NOT be `null`.
- Entity names MUST be unique. A domain MUST declare at least one entity.

Field types:

| Type | Values |
|---|---|
| `int` | Integers (arbitrary precision). Booleans are not integers. |
| `str` | Strings. |
| `bool` | `true` / `false`. |
| `enum(a, b, …)` | One of the listed names, represented as a string. Values MUST be identifiers, unique within the enum, and not reserved ([§2.3](#23-reserved-words)). |
| `ref(E)` | The `id` of an existing record of entity `E`. `E` MUST be declared (forward references are allowed). |

### 3.4 `capability`

```text
capability reserve(order: Order, stock: Stock):
    requires order.paid
    requires stock.available >= order.quantity
    set stock.available -= order.quantity
    set order.stock = stock.id
    emits StockReserved
```

- **Parameters** bind an alias to an entity type. Aliases MUST be unique within the capability. The same entity type MAY appear more than once.
- **`requires`** clauses (zero or more) are boolean preconditions over the parameters.
- **`set`** clauses (one or more) are effects. The target MUST be `alias.field` where `alias` is a parameter and `field` is a declared field of its entity; `id` is not assignable. No two effects in one capability MAY name the same `alias.field`.
  - `=` assigns the value of the expression.
  - `+=` / `-=` add to / subtract from the current integer value.
- **`emits`** (exactly one) names the event recorded when the transition is committed.
- Clauses MAY appear in any order; `requires` clauses are evaluated in source order ([§8](#8-transitions)).
- Capability names MUST be unique.

### 3.5 `invariant`, `objective`, `evaluation`

Each declares a named, closed boolean predicate (no free bindings). Names MUST be unique within their kind; an invariant and an objective MAY share a name.

- An **objective** body MUST begin with `ensure `, followed by a predicate block.
- **Invariants** constrain every state ([§6.3](#63-state-validity)).
- **Objectives** are goals for the planner ([§9](#9-planning-and-execution)).
- **Evaluations** are reported alongside a state and never enforced.

### 3.6 Predicate blocks

A predicate block is either a single expression on one line, or a block quantifier followed by a more deeply indented predicate block:

```text
invariant matching_stock:
    forall order in Order:
        order.stock != null implies exists(stock in Stock, stock.id == order.stock)
```

`forall x in E:` followed by body `P` means exactly `forall(x in E, P)`, and likewise for `exists`. Block quantifiers nest; every line after a header MUST be indented more than that header. A block ends in exactly one expression line. An expression cannot span several lines.

## 4. Expressions

Expressions use a restricted subset of Python expression syntax, plus infix `implies`. They are parsed with Python's `ast` module and interpreted directly; they are never compiled or executed as Python.

### 4.1 Syntax

| Form | Syntax |
|---|---|
| Literals | integers (`0`, `42`), string literals (`'x'`, `"x"`), `true`, `false`, `null`. Python's `True`, `False`, `None` are also accepted. |
| Enum constant | a bare enum value name, e.g. `pending` |
| Field reference | `alias.field` or `alias.id` — exactly one level; `alias` MUST be a binding in scope |
| Boolean | `a and b`, `a or b`, `not a` |
| Arithmetic | `a + b`, `a - b`, `a * b`, unary `-a` |
| Comparison | `==`, `!=`, `<`, `<=`, `>`, `>=`; chains such as `0 <= a < b` are allowed |
| Implication | infix `a implies b`, or the call form `implies(a, b)` |
| Quantifiers | `forall(x in E, P)`, `exists(x in E, P)` |
| Aggregate | `sum_where(x in E, value, condition)` |
| Grouping | parentheses |

Everything else is rejected, including: floats, division, `%`, `**`, unary `+`, `is`, `not in`, `in` outside a binder, subscripts, lists/dicts/tuples, lambdas, conditional expressions, keyword arguments, calls to any other name, nested attributes (`a.b.c`), and attributes beginning with `_`.

### 4.2 Precedence

From loosest to tightest:

1. infix `implies` (right-associative; only at the top level of an expression — see below)
2. `or`
3. `and`
4. `not`
5. comparisons
6. `+`, `-`
7. `*`
8. unary `-`

Levels 2–8 are Python's precedence. Infix `implies` is recognised **only at parenthesis depth 0** and only when something precedes it on the line, so:

- `a implies b implies c` means `a implies (b implies c)`;
- `not a implies b` means `(not a) implies b`;
- `a and b implies c` means `(a and b) implies c`;
- infix `implies` inside parentheses or inside a function argument is a syntax error — use the call form there: `forall(o in Order, implies(o.paid, o.stock != null))`.

### 4.3 Binders and scope

The first argument of `forall`, `exists` and `sum_where` MUST be a **binder** `alias in Entity`. The alias is in scope for the remaining arguments only.

- In capability clauses, the initial scope is the capability's parameters.
- In invariants, objectives and evaluations, the initial scope is empty.
- A binder MUST NOT reuse an alias already in scope (no shadowing).

## 5. Static validation

A specification is rejected when it is parsed (`DomainError`) if any of the following fails:

1. Every rule in [§2](#2-lexical-structure)–[§4](#4-expressions).
2. Every `ref(E)` and every capability parameter names a declared entity.
3. Every bare name in an expression is `true`, `false`, `null` or a declared enum value (of any entity).
4. Every `alias.field` refers to a binding in scope, and `field` is `id` or a declared field of that binding's entity.
5. `forall` and `exists` take exactly 2 arguments, `sum_where` exactly 3, `implies` exactly 2.
6. Every binder names a declared entity and does not shadow.
7. Effect targets satisfy [§3.4](#34-capability).

There is **no static type checking** of expressions. For example `requires order.quantity` (an int used as a predicate) passes validation and fails when evaluated ([§7.3](#73-type-errors)).

Parse errors report the line number of the enclosing declaration, not of the offending body line.

## 6. State model

### 6.1 Shape

A state is a JSON object:

```json
{
  "Order": { "A-small": {"quantity": 2, "status": "pending", "stock": null} },
  "Stock": { "north":   {"capacity": 3, "available": 3} }
}
```

- Its keys are **exactly** the declared entity names.
- Each value maps record IDs (non-empty strings) to records.
- Each record has **exactly** the declared fields. `id` is not stored in the record; it is the key.

### 6.2 Field values

| Type | Valid JSON value |
|---|---|
| `int` | a JSON integer (`1.0` and `true` are not integers) |
| `str` | a string |
| `bool` | `true` or `false` |
| `enum(…)` | a string equal to one of the declared values |
| `ref(E)` | a string that is a key of `state[E]` |
| any nullable type | additionally `null` |

### 6.3 State validity

A state is **valid** when it has the shape in [§6.1](#61-shape), every field value satisfies [§6.2](#62-field-values), and every invariant evaluates to `true`. The checks, and what a failure raises:

| Check | On failure |
|---|---|
| Shape and field types | `DomainError` (a malformed state or a spec bug) |
| Reference integrity (`ref` points to an existing record) | `Rejected` |
| Invariants | `Rejected` ("Invariant violated: *name*") |

The seed MUST be valid. Reference integrity and invariants depend on the data, so a transition that breaks them is illegal; a transition that breaks field types indicates a defect in the specification.

## 7. Evaluation semantics

Expressions are evaluated against a state and a scope mapping aliases to `(entity, id)`.

### 7.1 Values

| Expression | Value |
|---|---|
| integer / string literal | itself |
| `true` / `false` / `null` | boolean true / false / null |
| enum constant `v` | the string `"v"` |
| `alias.id` | the record's ID |
| `alias.field` | the record's stored field value |

Enum constants evaluate to plain strings, so `order.status == pending` and `order.status == 'pending'` are equivalent.

### 7.2 Operators

- **`and` / `or`**: each operand evaluated is required to be boolean; evaluation is left to right and short-circuits.
- **`not`**: operand must be boolean.
- **`implies(a, b)`**: `a` must be boolean; if `a` is false the result is `true` and `b` is **not evaluated**; otherwise `b` must be boolean and is the result.
- **`+`, `-`, `*`, unary `-`**: operands must be integers; results are arbitrary-precision integers.
- **`==` / `!=`**: strictly typed. Two values are equal only if they have the same type and the same value. So `1 == true` is `false`, `null == null` is `true`, and `null` is not equal to anything else. Comparing different types is not an error.
- **`<`, `<=`, `>`, `>=`**: operands must be integers.
- **Chained comparisons** `a op1 b op2 c` mean `a op1 b and b op2 c`, evaluating `b` once and short-circuiting.

### 7.3 Type errors

A type mismatch in [§7.2](#72-operators), or a predicate position (`requires`, invariant, objective, evaluation, quantifier body, `sum_where` condition) that yields a non-boolean, raises `DomainError`. This is treated as a defect in the specification, not as a false predicate (see [§9.1](#91-planning)).

### 7.4 Quantifiers and aggregates

Records of the bound entity are visited in ascending lexicographic order of ID (by Unicode code point).

- `forall(x in E, P)`: `true` if `P` is `true` for every record; stops at the first `false`. Over zero records: `true`.
- `exists(x in E, P)`: `true` if `P` is `true` for some record; stops at the first `true`. Over zero records: `false`.
- `sum_where(x in E, v, c)`: the sum of integer `v` over records where boolean `c` holds; `v` is evaluated only for those records. Over zero matching records: `0`.

## 8. Transitions

An **action** is a capability name plus a binding of each of its parameters to a record ID, written `reserve(order=A-small, stock=south)`.

Applying an action to a valid state `S`:

1. The capability MUST exist and the bindings MUST name each parameter exactly once; each bound ID MUST exist in its entity. Otherwise → `DomainError`.
2. Each `requires` clause is evaluated against `S`, in source order. The first `false` → `Rejected` ("precondition *n* failed"); later clauses are not evaluated.
3. Each effect is evaluated against **`S`** (the pre-state), never against partly updated state, in source order:
   - If two effects resolve to the same `(entity, id, field)` — possible when two parameters are bound to the same record — → `Rejected`.
   - `=`: the new value is the value of the expression.
   - `+=` / `-=`: the current value and the expression value MUST both be integers; the new value is their sum / difference.
4. All new values are applied together to a copy of `S`, giving `S'`. `S` itself is never modified.
5. `S'` is validated ([§6.3](#63-state-validity)). Failure raises as described there.
6. The result is `S'` plus a **change list**: one `{entity, id, field, before, after}` entry per effect.

An action is **legal** in `S` if these steps complete without raising.

## 9. Planning and execution

### 9.1 Planning

`plan(S, objective, max_states)` returns the shortest sequence of legal actions from `S` to a state where the objective is `true`.

- `S` is validated first.
- Search is **breadth-first**. States are deduplicated by canonical JSON (sorted keys, no insignificant whitespace).
- From each state, candidate actions are enumerated in capability **declaration order**, then over the Cartesian product of **sorted** record IDs for the parameters in declaration order. Candidates that raise `Rejected` are skipped.
- A `DomainError` that is not a `Rejected` (for example a type error) **aborts** planning.
- The objective is tested when a state is taken off the queue. If `S` already satisfies it, the plan is empty.
- Plans are optimal in **number of actions** only. Among equally short plans, the one found first in enumeration order is returned, so planning is deterministic.
- `max_states` (default 10 000) bounds the number of states taken off the queue. Reaching it raises `SearchLimit`, which does **not** mean no plan exists. Emptying the queue raises `NoPlan`, which means no plan exists.

### 9.2 Journal

Live state is stored in SQLite:

- `runtime_state`: a single row holding the specification hash, an integer **revision**, and the canonical state.
- `events`: one row per committed transition — `revision`, event `name`, `capability`, `bindings` (JSON), `changes` (JSON change list) and `committed_at` (SQLite `CURRENT_TIMESTAMP`, UTC).

Rules:

- The specification hash is SHA-256 of the **exact source text**, so whitespace and comment edits count as a different specification.
- On first open, the seed is validated and stored at revision `0`. On later opens the seed is ignored, and the stored hash MUST match the specification (otherwise `DomainError`).
- `commit(action, expected_revision)` runs in one `BEGIN IMMEDIATE` transaction. It re-reads the state, requires its revision to equal `expected_revision` (otherwise `Conflict`), applies the action ([§8](#8-transitions)), and writes the new state at `revision + 1` together with its event. On any failure nothing is written.

### 9.3 Running an objective

`run(objective)` repeats:

1. Read the current revision and state.
2. Plan. If the plan is empty, stop and return the committed actions.
3. Commit each planned action in turn, with the revision from the previous commit.
4. On `Conflict`, go back to step 1. After more than `max_conflicts` (default 3) conflicts, re-raise it.

Running an objective that already holds commits nothing. A run interrupted part-way can be resumed by running the same objective again.

### 9.4 Error classes

All errors derive from `DomainError` (itself a `ValueError`):

| Class | Meaning |
|---|---|
| `DomainError` | Invalid specification, malformed state, or a type error at evaluation |
| `Rejected` | An illegal transition or state (failed precondition, broken reference, broken invariant, aliased write) |
| `NoPlan` | The reachable state graph was exhausted without meeting the objective |
| `SearchLimit` | The search bound was reached; impossibility is not established |
| `Conflict` | The stored revision changed between planning and commit |

## 10. Known gaps and unspecified behaviour

These follow from the v0.1 implementation and are candidates for tightening:

1. **Global enum namespace.** Enum constants are not scoped to an entity or field. `status == shipped` type-checks against any field, and a `str` field equals an enum constant with the same text.
2. **Python literals and keywords as enum values.** `enum(True, …)` is accepted, but `True` in an expression is Python's boolean literal, so that value can never be referenced. `enum(not, …)` is accepted but cannot appear in an expression at all.
3. **Underscore fields.** Fields whose names start with `_` can be declared but never read, because attributes beginning with `_` are rejected.
4. **Zero-parameter capabilities.** `capability x():` parses, but a capability needs at least one effect and effects can only target parameters, so such a capability can never be valid.
5. **No static typing.** Type errors are found only when an expression is evaluated, and then only on the paths that evaluation actually takes.
6. **Nullable arithmetic.** `+=` on a nullable `int` holding `null`, or ordering comparisons against `null`, raise `DomainError` and abort planning. Guard with `x != null and …`.
7. **Parse error locations** point at the declaration line, not the offending body line.
8. **Whitespace rigidity.** Declaration headers and block-quantifier headers require single spaces exactly as written in [§3.1](#31-grammar).
9. **No entity creation or deletion**, no external effects, no action costs. See the README's "What this does not validate".

## 11. Conformance

`tests/test_runtime.py` is the executable conformance suite for the behaviour above. Notable cases:

| Section | Test |
|---|---|
| §4.1, §5 | `test_parser_resolves_unknown_bindings_and_disallows_code_execution` |
| §4.2 | `test_implies_call_form_matches_infix_form` |
| §6.3 | `test_falsified_seed_rejected`, `test_dangling_reference_is_rejected_not_a_crash` |
| §7.2 | `test_equality_is_strictly_typed_and_comparisons_chain` |
| §7.4 | `test_quantifiers_over_no_records` |
| §8 | `test_illegal_actions_never_mutate_input`, `test_invariant_independently_blocks_bad_capability`, `test_aliased_parameters_cannot_write_same_field` |
| §9.1 | `test_planner_avoids_greedy_dead_end`, `test_legal_but_bad_decision_is_unsatisfiable`, `test_search_limit_is_not_impossibility` |
| §9.2 | `test_stale_revision_and_failed_transition_have_no_events`, `test_changed_spec_cannot_reuse_old_database` |
| §9.3 | `test_journal_restart_resumes_and_idempotent_objective` |
