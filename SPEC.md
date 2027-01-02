# Intent language specification — v0.12 (draft)

This document defines the Intent language and the runtime semantics of the reference interpreter (`intent_runtime`). Where this document and the implementation disagree, that is a bug in one of them. [§10](#10-limitations-and-out-of-scope) lists deliberate limitations.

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
10. [Limitations and out of scope](#10-limitations-and-out-of-scope)
11. [Conformance](#11-conformance)

---

## 1. Overview

An Intent **specification** is a single UTF-8 text file (conventionally `*.intent`) describing one **domain**:

- **entities** — record types with typed fields;
- **capabilities** — parameterised state transitions with preconditions, effects and an event;
- **inputs** — things that happen outside and are reported, such as a new order;
- **cleanups** — which old records may be removed, and when;
- **invariants** — predicates that every reachable state must satisfy;
- **objectives** — predicates describing desired states;
- **evaluations** — predicates reported about a state but never enforced.

A specification is paired with a **seed** (a JSON state, [§6](#6-state-model)). Given an objective, the runtime searches for a sequence of legal transitions from the current state to a state where the objective holds, then commits those transitions durably. There is no workflow in the specification; the order of actions is derived.

## 2. Lexical structure

### 2.1 Lines and indentation

- A specification is processed line by line.
- `#` starts a **comment**, which runs to the end of the line, unless it is inside a string literal ([§4.1](#41-syntax)). Comments are removed first and may contain anything. *New in v0.5:* before, a comment could only follow an expression or have a line to itself.
- Lines that are then empty or contain only whitespace are **ignored**.
- Indentation MUST use spaces. A tab anywhere on a significant line, except in a comment, is an error.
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

Expressions are tokenized as Python, so a Python keyword (`and`, `not`, `in`, `if`, `class`, `True`, `None`, …) could never be referenced in one. Python keywords therefore MUST NOT be used as entity names, field names, parameter names or enum values.

Declaration keywords (`domain`, `entity`, `capability`, `input`, `cleanup`, `invariant`, `objective`, `evaluation`) and clause keywords (`requires`, `set`, `returns`, `emits`, `ensure`) are recognised by position only.

## 3. Declarations

### 3.1 Grammar

`WS` is one or more spaces and `WS?` is optional spaces. Within a line, whitespace is otherwise free only inside expressions.

```text
specification := domain_decl declaration*
domain_decl   := "domain" WS NAME                        (first significant line, indent 0)
declaration   := entity | capability | input | cleanup | invariant | objective | evaluation

entity        := "entity" WS NAME WS? ":" NEWLINE  field+
field         := NAME WS? ":" WS? type                   (one per body line)
type          := base_type WS? ["?"]
base_type     := "int" | "str" | "bool"
               | "enum" WS? "(" WS? NAME (WS? "," WS? NAME)* WS? ")"
               | "ref" WS? "(" WS? NAME WS? ")"

capability    := "capability" WS NAME WS? "(" param (WS? "," param)* ")" WS? ":" NEWLINE  clause+
param         := WS? NAME WS? ":" WS? NAME WS?
clause        := "requires" WS expression
               | "set" WS NAME WS? "." WS? NAME WS? ("=" | "+=" | "-=") WS? expression
               | "returns" WS NAME WS? "." WS? NAME
               | "emits" WS NAME

input         := "input" WS NAME WS? "(" input_param (WS? "," input_param)* ")" WS? ":" NEWLINE  clause+
input_param   := WS? ["new" WS] NAME WS? ":" WS? NAME WS?   (exactly one with "new")
cleanup       := "cleanup" WS NAME WS? "(" cleanup_param (WS? "," cleanup_param)* ")" WS? ":" NEWLINE  clause+
cleanup_param := WS? ["old" WS] NAME WS? ":" WS? NAME WS?   (exactly one with "old")

invariant     := "invariant" WS NAME WS? ":" NEWLINE  predicate_block
objective     := "objective" WS NAME WS? ["(" param (WS? "," param)* ")" WS?] ":" NEWLINE  "ensure" WS predicate_block
evaluation    := "evaluation" WS NAME WS? ":" NEWLINE  predicate_block

predicate_block := quantifier_header NEWLINE predicate_block   (body more deeply indented)
                 | expression
quantifier_header := ("forall" | "exists") WS NAME WS "in" WS NAME WS? ":"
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
- Field names MUST be unique within the entity, MUST NOT be `id`, MUST NOT start with `_` (attributes beginning with `_` are not readable in expressions), and MUST NOT be Python keywords ([§2.3](#23-reserved-words)).
- Every entity has an implicit, read-only field `id` of type string, whose value is the record's key in the state ([§6](#6-state-model)).
- A trailing `?` makes the field **nullable**. Fields without `?` MUST NOT be `null`.
- Entity names MUST be unique and MUST NOT be Python keywords. A domain MUST declare at least one entity.

Field types:

| Type | Values |
|---|---|
| `int` | Integers (arbitrary precision). Booleans are not integers. |
| `str` | Strings. |
| `bool` | `true` / `false`. |
| `enum(a, b, …)` | One of the listed names, represented as a string. Values MUST be identifiers, unique within the enum, and not reserved ([§2.3](#23-reserved-words)). The same value MAY appear in several enums. |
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

- **Parameters** bind an alias to an entity type. There MUST be at least one, since effects can only write to parameters. Aliases MUST be unique within the capability and MUST NOT be Python keywords. The same entity type MAY appear more than once.
- **`requires`** clauses (zero or more) are boolean preconditions over the parameters.
- **`set`** clauses are effects. A capability MUST have at least one `set` or `returns` clause. The target MUST be `alias.field` where `alias` is a parameter and `field` is a declared field of its entity; `id` is not assignable. No two effects in one capability MAY name the same `alias.field`.
  - `=` assigns the value of the expression, which MUST be assignable to the field ([§5.3](#53-assignability)).
  - `+=` / `-=` add to / subtract from the current integer value. The target MUST be an `int` field that is non-null, either because it is not nullable or because an earlier `requires` clause guards it ([§5.4](#54-null-guards)).
- **`returns alias.field`** is an effect whose value comes from a real step ([§3.7](#37-returned-values)).
- **`emits`** (exactly one) names the event recorded when the transition is committed.
- Clauses MAY appear in any order; `requires` clauses are evaluated in source order ([§8](#8-transitions)).
- Capability names MUST be unique, also among the names of inputs and cleanups.

### 3.5 `invariant`, `objective`, `evaluation`

Each declares a named boolean predicate without free bindings, except for the parameters of an objective. Names MUST be unique within their kind; an invariant and an objective MAY share a name.

- An **objective** body MUST begin with `ensure `, followed by a predicate block.
- **Invariants** constrain every state ([§6.3](#63-state-validity)).
- **Objectives** are goals for the planner ([§9](#9-planning-and-execution)).
- An objective MAY have **parameters**, written as in a capability, to be about some records instead of all. *New in v0.10.*

  ```text
  objective ship_order(order: Order):
      ensure order.status == shipped
  ```

  It is then used with the ID of an existing record for each parameter, written `ship_order(order=D-new)`. On the command line that is `intent run ship_order order=D-new`, and likewise for `plan` and `analyse`. In Python it is `Goal("ship_order", (("order", "D-new"),))`. A missing, unknown or superfluous ID is a `DomainError`. `intent status` leaves these objectives out. Steps of the plan can still change other records, if the shortest way needs that.
- **Evaluations** are reported alongside a state and never enforced.

### 3.6 Predicate blocks

A predicate block is either a single expression on one line, or a block quantifier followed by a more deeply indented predicate block:

```text
invariant matching_stock:
    forall order in Order:
        order.stock != null implies exists(stock in Stock, stock.id == order.stock)
```

`forall x in E:` followed by body `P` means exactly `forall(x in E, P)`, and likewise for `exists`. Block quantifiers nest; every line after a header MUST be indented more than that header. A block ends in exactly one expression line. An expression cannot span several lines.

### 3.7 Returned values

*New in v0.4.* A capability with `returns` can be planned and analysed like any other, but needs a handler to run ([§9.4](#94-real-steps)).

```text
capability ship(order: Order):
    requires order.status == packed
    set order.status = shipped
    returns order.tracking
    emits OrderShipped
```

`returns` says that a real step produces the value of a field. It is not known until the step has happened, and by then it is too late to reject it. So rules can tell whether the value is there, but not what it is:

- The target MUST be a nullable field of a parameter, of type `int`, `str`, `bool` or `enum`. It MUST NOT be a `ref`, because a returned reference might not exist. The same field MUST NOT also be the target of another effect of the capability.
- A field that any capability returns is a **returned field** everywhere in the specification. Expressions MUST NOT use it except directly in `alias.field == null` or `alias.field != null` (or with `null` first). Other capabilities MUST NOT assign it anything but `null`.

For planning and analysis, a returned field is set to an arbitrary non-null **stand-in** of the right type. No expression can tell the stand-in from the real value, so the real value cannot break an invariant, make a precondition false, or change whether a plan exists or how long it is.

A stand-in is never recorded. An action that returns a value cannot be committed without a real step; `run` checks this before it commits anything from a plan.

### 3.8 `input`

*New in v0.10.* An input is something that happens outside and is reported ([§9.2.1](#921-inputs)). The planner and the analysis never use it.

```text
input receive(new order: Order):
    requires order.quantity <= 50
    set order.paid = false
    set order.status = pending
    emits OrderReceived
```

It is written like a capability ([§3.4](#34-capability)), with these differences:

- Exactly one parameter MUST be marked `new`. It is a record that the input adds. The others are existing records.
- The input MAY set fields of the new record, only with `=`. Every other field of it is a **given field**: whoever reports the input gives its value. All `set` clauses are optional.
- Expressions in the input can read `id` and the given fields of the new record. They MUST NOT read the fields that the input itself sets.
- Quantifiers and `sum_where` in the input do not visit the new record. Invariants do, as they are checked afterwards.
- `returns` is not allowed. A returned field ([§3.7](#37-returned-values)) of the new record MUST be set to `null`, so that nobody can give it.

`input` and `new` are not reserved; a parameter can still be called `new`.

### 3.9 `cleanup`

*New in v0.12.* A cleanup says that an old record may be removed ([§9.2.2](#922-cleanups)). The planner and the analysis never use it.

```text
cleanup close(old order: Order, stock: Stock):
    requires order.status == shipped
    requires order.stock == stock.id
    set stock.capacity -= order.quantity
    emits OrderClosed
```

It is written like a capability ([§3.4](#34-capability)), with these differences:

- Exactly one parameter MUST be marked `old`. It is the record that is removed.
- Every other parameter MUST be tied to the old record by a `requires` clause that is exactly `old.field == other.id`, or the other way round. So there is only one record that it can be.
- It MAY set fields of the other records, but not of the old one. All `set` clauses are optional.
- `returns` is not allowed.

The old record still exists for the expressions, so a quantifier or `sum_where` in the cleanup visits it too. Each such expression goes through all records again for every record that might be removed, which is slow if there are many.

`cleanup` and `old` are not reserved.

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
- In invariants, objectives and evaluations, the initial scope is empty, except for the parameters of an objective.
- A binder MUST NOT reuse an alias already in scope (no shadowing).

## 5. Static validation

A specification is rejected when it is parsed (`DomainError`) unless all of the following hold. Declarations MAY refer to entities declared later in the file.

1. Every rule in [§2](#2-lexical-structure)–[§4](#4-expressions).
2. Every `ref(E)` and every capability parameter names a declared entity.
3. Every bare name in an expression is `true`, `false`, `null` or a declared enum value.
4. Every `alias.field` refers to a binding in scope, and `field` is `id` or a declared field of that binding's entity.
5. `forall` and `exists` take exactly 2 arguments, `sum_where` exactly 3, `implies` exactly 2.
6. Every binder names a declared entity and does not shadow.
7. Effect targets satisfy [§3.4](#34-capability), and returned fields are used only as [§3.7](#37-returned-values) allows.
8. Every expression is well typed ([§5.1](#51-types)–[§5.4](#54-null-guards)).

Errors are reported as `Line N: message`, where `N` is the line holding the offending field, clause or expression.

### 5.1 Types

Every expression has a static type:

| Expression | Type |
|---|---|
| integer literal | `int` |
| string literal | `str` |
| `true`, `false` | `bool` |
| `null` | `null` |
| enum constant `v` | *constant* `v` |
| `alias.id` | `ref(E)`, where `E` is the alias's entity |
| `alias.field` | the field's declared type, nullable if declared with `?` unless guarded ([§5.4](#54-null-guards)) |
| `and`, `or`, `not`, comparisons, `implies`, `forall`, `exists` | `bool` |
| `+`, `-`, `*`, unary `-`, `sum_where` | `int` |

Typing rules:

- Operands of `and`, `or`, `not` and `implies`, quantifier bodies, the `sum_where` condition, `requires` clauses, and invariant, objective and evaluation predicates MUST be non-nullable `bool`.
- Operands of arithmetic and of `<`, `<=`, `>`, `>=`, and the `sum_where` value, MUST be non-nullable `int`.
- Operands of `==` and `!=` MUST be **comparable** ([§5.2](#52-comparability)).

### 5.2 Comparability

Two types are comparable when an equality between them could ever be true:

| Left | Right | Comparable when |
|---|---|---|
| `int`, `str` or `bool` | the same type | always |
| `enum(…)` | `enum(…)` | their value sets overlap |
| `enum(…)` | constant `v` | `v` is one of the enum's values |
| constant | constant | always |
| `ref(E)` | `ref(E)` | same entity `E` |
| `ref(E)` | `str` | always (IDs are strings) |
| `null` | any type | the other side is `null` or nullable |

Everything else is rejected, so an enum field can only be compared with its own values (`status == shipped`), never with a string literal (`status == 'shipped'`) or another enum's value. Nullability does not affect comparability otherwise: `int?` is comparable with `int`.

### 5.3 Assignability

`set alias.field = expr` requires the type of `expr` to be assignable to the field:

- `null` is assignable only to a nullable field; a nullable value is assignable only to a nullable field (or once guarded).
- `int`, `str`, `bool` fields accept only the same type.
- An `enum(…)` field accepts one of its own constants, or an enum whose values are a subset of its own.
- A `ref(E)` field accepts a `ref(E)` value (such as `other.id`, or another `ref(E)` field), or a `str`. A `str` is accepted because IDs are strings; whether the record exists depends on the data, so it is checked when the transition runs ([§6.3](#63-state-validity)).

### 5.4 Null guards

A nullable field is treated as non-null wherever a guard proves it. A guard is a comparison `alias.field != null` (or `null != alias.field`) that is known to be true, or `alias.field == null` known to be false. Guard knowledge flows:

| Form | Known in |
|---|---|
| `a and b` | `b` knows the guards that make `a` true |
| `a or b` | `b` knows the guards that make `a` false |
| `implies(a, b)` / `a implies b` | `b` knows the guards that make `a` true |
| `not a` | swaps which guards are true and false |
| `sum_where(x in E, v, c)` | `v` knows the guards that make `c` true |
| capability `requires` | each later `requires` clause, and every `set` effect, knows the guards of earlier `requires` clauses |

For example `t.priority != null and t.priority > 0`, `t.priority == null or t.priority > 0`, and `requires t.priority != null` followed by `set t.priority += 1` are all well typed; `t.priority > 0` alone is not. This is sound because evaluation short-circuits ([§7.2](#72-operators)) and all preconditions hold before any effect runs ([§8](#8-transitions)).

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
| Shape and field types | `DomainError` (a malformed seed; static typing prevents transitions from causing it) |
| Reference integrity (`ref` points to an existing record) | `Rejected` |
| Invariants | `Rejected` ("Invariant violated: *name*") |

The seed MUST be valid. Records are only added by inputs ([§3.8](#38-input)), and only removed by cleanups ([§3.9](#39-cleanup)). Reference integrity and invariants depend on the data, so a transition that breaks them is illegal.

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

Enum constants evaluate to plain strings. The evaluator would therefore treat `order.status == 'pending'` like `order.status == pending`, but static typing rejects the former ([§5.2](#52-comparability)).

### 7.2 Operators

- **`and` / `or`**: each operand evaluated is required to be boolean; evaluation is left to right and short-circuits.
- **`not`**: operand must be boolean.
- **`implies(a, b)`**: `a` must be boolean; if `a` is false the result is `true` and `b` is **not evaluated**; otherwise `b` must be boolean and is the result.
- **`+`, `-`, `*`, unary `-`**: operands must be integers; results are arbitrary-precision integers.
- **`==` / `!=`**: strictly typed. Two values are equal only if they have the same type and the same value. So `1 == true` is `false`, `null == null` is `true`, and `null` is not equal to anything else. Comparing different types is not an error.
- **`<`, `<=`, `>`, `>=`**: operands must be integers.
- **Chained comparisons** `a op1 b op2 c` mean `a op1 b and b op2 c`, evaluating `b` once and short-circuiting.

### 7.3 Type errors

Static typing ([§5](#5-static-validation)) guarantees that a parsed specification evaluated against a valid state cannot hit a type error. The evaluator still checks types defensively, for expressions built without the parser: a type mismatch in [§7.2](#72-operators), or a predicate position that yields a non-boolean, raises `DomainError` rather than being treated as false.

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
   - `returns`: the new value is a stand-in ([§3.7](#37-returned-values)).
   - `+=` / `-=`: the current value and the expression value MUST both be integers; the new value is their sum / difference.
4. All new values are applied together to a copy of `S`, giving `S'`. `S` itself is never modified.
5. `S'` is validated ([§6.3](#63-state-validity)). Failure raises as described there.
6. The result is `S'` plus a **change list**: one `{entity, id, field, before, after}` entry per effect.

An action is **legal** in `S` if these steps complete without raising.

## 9. Planning and execution

### 9.1 Planning

`plan(S, objective, max_states)` returns the shortest sequence of legal actions from `S` to a state where the objective is `true`.

- `S` is validated first.
- Search is **breadth-first**, except in fill domains ([§9.1.1](#911-fill-domains)), and skips redundant orderings of independent actions ([§9.1.3](#913-independent-actions)). With `reduce=False` it is always breadth-first over every legal action: the **full search**. States are deduplicated by canonical JSON (sorted keys, no insignificant whitespace).
- From each state, candidate actions are enumerated in capability **declaration order**, then over the Cartesian product of **sorted** record IDs for the parameters in declaration order. Candidates that raise `Rejected` are skipped.
- A `DomainError` that is not a `Rejected` **aborts** planning. For a parsed specification and a valid start state this cannot happen ([§7.3](#73-type-errors)).
- The objective is tested when a state is taken off the queue (or stack). If `S` already satisfies it, the plan is empty.
- Plans are optimal in **number of actions** only. Among equally short plans, the one found first is returned. Enumeration order is fixed, so planning is deterministic.
- `max_states` (default 10 000) bounds the number of states examined by each search. Reaching it raises `SearchLimit`, which does **not** mean no plan exists. Exhausting the breadth-first search raises `NoPlan`, which means no plan exists.
- `exclude` is a set of actions that the plan must not use; `NoPlan` then only means that there is no plan without them.
- The result's `method` says how the plan was found: `fill-order`, `clingo`, `independence` or `full`.
- The shortcuts below never change whether a plan exists or how long it is. They can change which of several equally short plans is returned, and how many states are examined before `max_states` applies.

#### 9.1.1 Fill domains

Some objectives only ask for empty fields to be filled. For these the planner uses a much smaller search. It applies when **all** of the following hold:

- the objective is `forall x in E: x.f != null`, or several of these joined by `and`;
- every capability in the domain has exactly one effect, `set p.f = expr`, whose target is one of those fields and whose expression is statically non-null;
- each of those capabilities has the clause `requires p.f == null` for its own target.

Each goal field then goes from null to a value exactly once, so every plan from a given state has the same length: the number of goal fields still null. Any plan is therefore a shortest plan.

This search is **depth-first**. At each state it considers only the actions that fill the first null goal field, ordered by entity, field and record ID. Every step is still a full transition check ([§8](#8-transitions)).

Preconditions and invariants can make fills depend on each other, so the fixed order may miss a plan. If this search finds none, the breadth-first search of [§9.1.3](#913-independent-actions) runs, and only that search can raise `NoPlan`. Reaching `max_states` raises `SearchLimit` directly: this search never examines more states than the full search would.

#### 9.1.2 Optional solver

With `solver="clingo"` (`--solver clingo` on the command line), a fill domain is first given to the [clingo](https://potassco.org/clingo/) answer set solver. This needs the optional `clingo` package (the `solver` extra); without it, using the solver on a fill domain raises `DomainError`. Domains that are not fill domains, and searches that exclude actions, always use the built-in planner.

clingo is asked for any **finished state**: one where every goal field is filled by an action and every invariant holds. Preconditions that read goal fields depend on the order of actions, so they are left out at this stage, which can only make more states look possible.

- If there is **no** finished state, there is no plan, and `NoPlan` is raised.
- If there is one, its fills are put in the fixed order of §9.1.1 and replayed through full transition checks ([§8](#8-transitions)). If every step is legal, that is the plan. Otherwise the built-in planner runs.
- After `time_limit` seconds of solving (default 60), `SearchLimit` is raised.
- clingo's integers are 32-bit. If a value computed by an invariant, precondition or effect might not fit, or if the value of a fill depends on another fill, the built-in planner runs instead.

A plan is therefore always checked by this runtime. `NoPlan` is not: it relies on clingo and on the translation being correct. The plan returned can differ from the built-in planner's, but has the same length.

#### 9.1.3 Independent actions

Two actions **interfere** if one writes a field the other reads or writes. What an action reads includes its preconditions, its effect expressions, and everything read by each invariant that its writes could break. Invariants are split into parts, one per record for an outer `forall` and one per operand for `and`, so a rule about one order does not tie it to other orders. Actions that do not interfere can be swapped without changing whether either is legal, or the result.

Actions that can never happen are left out before the search starts. *New in v0.10.* The values each field could get are collected as follows: start with its current value, and add what an action sets, if its preconditions can hold with the values collected so far. This is repeated until nothing is added. Each field is looked at by itself, so an action that never happens may be kept, but one that could happen is never left out. In particular:

- A value that depends on a field that can change, or is set with `+=` or `-=`, means that the field could get any value.
- A precondition is assumed to be able to hold if it reads such a field, or if its fields have more than 64 combinations of values.

This keeps finished records from slowing down the search, such as an order that is shipped and can never be `pending` again.

In each state, the breadth-first search tries only the legal actions in a **strong stubborn set** `T`, which is closed under these rules:

1. `T` contains every action that writes a field read by some part of the objective that is currently false.
2. For each action in `T` that is legal, `T` contains every action that interferes with it.
3. For each action in `T` that is not legal, `T` contains every action that writes a field read by the reason: the first precondition that fails or, if none does, whatever determines whether the resulting state is legal.

If a plan exists from a state, some shortest plan starts with an action in `T`. Take a shortest plan, and the first action in it that belongs to `T`; rule 1 guarantees there is one. Rule 3 means it is already legal, since otherwise an earlier action would be in `T`. Rule 2 means it does not interfere with the actions before it, so it can be moved to the front. The search therefore still finds a shortest plan, and still exhausts the graph only if there is none.

If only one part of the objective is false at the start, the search also uses a lower bound on the steps that are still needed. *New in v0.10.* It is the number of rounds after which that part could hold if, in each round, every action that could happen were done at once, with the collected values as above. States are then examined in order of the steps so far plus this bound, instead of only the steps so far. States from which the objective is never reached are not examined. This never misses a shortest plan, because one step can lower the bound by at most one. With it, an objective about one record does not get much slower when many others are waiting. It is not used for more parts, because it says little there.

One such set is computed for each false part of the objective, in order, and the first with the fewest legal actions is used. The search stops looking once a set has at most one.

### 9.2 Journal

Live state is stored in SQLite:

- `runtime_state`: a single row holding the specification hash, an integer **revision**, and the canonical state.
- `events`: one row per committed transition, input, removed record or move to another specification — `revision`, event `name`, `capability`, `bindings` (JSON), `changes` (JSON change list) and `committed_at` (SQLite `CURRENT_TIMESTAMP`, UTC).

Rules:

- The specification hash is SHA-256 of the **exact source text**, so whitespace and comment edits count as a different specification. A database can be moved to one ([§9.2.3](#923-moving-to-another-specification)).
- On first open, the seed is validated and stored at revision `0`. On later opens the seed is ignored, and the stored hash MUST match the specification (otherwise `DomainError`). *New in v0.13.* it is compared again each time the state is read, so a program never goes on with the old specification if the database has got another one.
- `commit(action, expected_revision)` runs in one `BEGIN IMMEDIATE` transaction. It re-reads the state, requires its revision to equal `expected_revision` (otherwise `Conflict`), applies the action ([§8](#8-transitions)), and writes the new state at `revision + 1` together with its event. On any failure nothing is written. An action that returns a value is refused ([§3.7](#37-returned-values)).

#### 9.2.1 Inputs

*New in v0.10.* `take_in(name, bindings, given)` records an input ([§3.8](#38-input)): the ID of the new record and of each existing one, and a value for each given field. On the command line this is `intent input NAME`, with `alias=ID` for each parameter and `alias.field=VALUE` for each given field. A given field that is left out is `null`, which MUST be allowed by its type.

It runs in one `BEGIN IMMEDIATE` transaction:

1. If the first event that changed a record of this entity with the ID of the new record is of the same input, and added it, the input was **reported before**. If all IDs and given values are the same as in that event, nothing changes and the result is that event. Otherwise → `DomainError`. The values the record has now don't matter.
2. The ID of the new record MUST NOT exist in its entity, and the other IDs MUST exist. Otherwise → `DomainError`.
3. The `requires` and `set` clauses are evaluated as in [§8](#8-transitions), and the resulting state is validated.
4. While an attempt is open ([§9.4](#94-real-steps)), the input is refused with `StepOpen`.
5. The state is written at the next revision, together with an event. Its `capability` is the name of the input, and its change list has every field of the new record, with `null` as the value before.

On any failure nothing is written. Unlike a commit, an input is also accepted without handlers in a database that is used for real steps, since it does not claim that a step was done.

**During a run with handlers**, `take_in` would be refused most of the time. `report(journal, name, bindings, given, wait)` from `intent_runtime.effects` waits for its turn instead, and `intent input` uses it:

- After every step, done or not, the run lets all waiting inputs go first, and then plans again if anything came in. It also lets them in while it waits before a retry. An input is therefore recorded as soon as the current step is finished, and not only at the end of the run.
- The run waits at most 1 second for them each time, so that a constant stream of inputs can't stop it.
- After `wait` seconds (`--wait`, by default no limit), the input is refused with `Busy` and nothing is recorded.
- If the outcome of a step is unknown and no run is working on it, the input is refused at once with `StepOpen`. It can be reported again once the step is settled.
- A handler MUST NOT report an input to its own database, since each would wait for the other. If a command of the step does so, this is noticed and refused.

This uses locks on `<database>.door` and `<database>.queue`, which the system frees if a process dies. They only exist once the database has been run with handlers.

#### 9.2.2 Cleanups

*New in v0.12.* `clean_up(unchanged_for, dry_run)` removes old records ([§3.9](#39-cleanup)). On the command line this is `intent cleanup --unchanged-for DAYS`, with `--dry-run` to only say what would be removed. Both give the IDs for each cleanup.

It runs in one `BEGIN IMMEDIATE` transaction:

1. A record is **recent** if an event of the last `unchanged_for` days changed one of its fields. A record that no event has changed comes from the seed. It counts as old as the first event, so if that is recent or there is none, nothing is removed.
2. The cleanups are applied in the order of the spec, each to every record of its `old` entity, by ID. A record stays if it is recent, if another record referred to it when this cleanup began, if it is tied to a record that doesn't exist, or if a precondition is false. Otherwise the effects are applied and the record is removed. A record that the effects change is recent from then on.
3. The resulting state is validated, once. If it is not valid → `Rejected`.
4. Objectives without parameters are split into parts, as invariants are in [§9.1.3](#913-independent-actions). If a part held before and no longer does → `DomainError`. Otherwise the next run would do work again because its result was removed.
5. While an attempt is open ([§9.4](#94-real-steps)), the cleanup is refused with `StepOpen`, unless it is a dry run.
6. The state is written, together with one event and one revision for each removed record. Its `capability` is the name of the cleanup, and its change list also has every field of the removed record, with `null` as the value after.

On any failure nothing is written. Like an input, a cleanup is accepted without handlers in a database that is used for real steps.

**During a run with handlers**, `intent cleanup` waits for its turn like an input ([§9.2.1](#921-inputs)), without a limit. In Python, `between_steps(journal, change)` from `intent_runtime.effects` does this for any `change`, such as `lambda: journal.clean_up(90)`. A handler MUST NOT clean up its own database. A dry run doesn't wait.

**The ID of a removed record is never used again.** An input that needs the record, or would add a new one with that ID, is refused with `DomainError`, and so is `plan`, `run` or `analyse` on the command line for an objective about it. The message says when it was removed. An ID counts as used if an event ever changed a record of that entity with that ID, whatever the input or cleanup was called. Reporting an input again still works as in [§9.2.1](#921-inputs), because that only looks at the events.

#### 9.2.3 Moving to another specification

*New in v0.13.* `adopt(journal, give, drop)` from `intent_runtime.effects` lets an existing database follow another specification, with its history. The journal must be opened with `any_spec=True`, and can't be used before that. On the command line this is `intent adopt`, with the new file as `--spec`, and `--give FIELD=VALUE` and `--drop NAME` as often as needed. It looks at the records, and not at what changed in the text.

It runs in one `BEGIN IMMEDIATE` transaction:

1. If the database already follows this specification, nothing changes, whatever was given or dropped.
2. While an attempt is open ([§9.4](#94-real-steps)) → `DomainError`, because settling it needs the old specification.
3. The records are made to fit:

| In the new specification | What happens |
|---|---|
| a new entity | It has no records |
| a new field, in an entity that has records | It gets the value in `give`, or else `null`. If it is not nullable, a value MUST be given |
| a field is gone | It MUST be in `drop`, as `Entity.field`, if any record has a value for it other than `null` |
| an entity is gone | It MUST be in `drop`, by its name, if it has records, or if an event ever changed one |

4. Everything that is missing is reported at once, as one `DomainError`. So is a `give` for a field that is not new, doesn't exist, has another type, or is returned by a capability ([§3.7](#37-returned-values)), and a `drop` of something that is still in the specification.
5. The resulting state is validated ([§6.3](#63-state-validity)). Nothing is converted, so a changed type, or an enum constant that is gone, is an error if a record has such a value.
6. The state and the new hash are written, together with one revision and one event. Its name is `SpecAdopted` and its `capability` is `intent adopt`, which no specification can have as a name. Its `bindings` hold both hashes (`from` and `to`), `give` and `drop`. Its change list has every value given or dropped. A new field that is `null` is not in it.

On any failure nothing is written. **During a run with handlers** it is refused with `Busy`, and doesn't wait. A program that had the database open with the old specification gets an error the next time it reads the state. For a cleanup ([§9.2.2](#922-cleanups)), this event doesn't make a record recent.

`intent adopt` prints the `revision`, whether the database was `adopted` just now, and `objectives_not_met`: the objectives without parameters that don't hold. The next run of one of those does real work for it, also for old records.

### 9.3 Running an objective

`run(objective)` repeats:

1. Read the current revision and state.
2. Plan. If the plan is empty, stop and return the committed actions.
3. Commit each planned action in turn, with the revision from the previous commit.
4. If an action fails ([§9.4](#94-real-steps)), rule it out for the rest of the run and go back to step 1.
5. On `Conflict`, go back to step 1. After more than `max_conflicts` (default 3) conflicts in a row, without committing anything in between, re-raise it. *New in v0.10:* before, all conflicts of a run counted. A run with handlers has no limit, since only an input can cause one there, and it takes at least one step between them.

Running an objective that already holds commits nothing. A run interrupted part-way can be resumed by running the same objective again.

### 9.4 Real steps

*New in v0.3.* From Python (`intent_runtime.effects`), `run_with_handlers(journal, objective, handlers)` runs an objective as in [§9.3](#93-running-an-objective), but performs each action for real. The action's effects ([§8](#8-transitions)) are then a prediction, recorded once the step is done. On the command line, `intent run OBJECTIVE --handlers FILE` does the same with commands ([§9.4.1](#941-handlers-file)) or MCP tools ([§9.4.2](#942-mcp-tools)).

Every capability MUST have a `Handler` or be marked `RECORD_ONLY`, which commits the action as in §9.2 and does nothing else. A capability that returns values MUST have a `Handler`. This is checked before anything runs.

**Attempts.** For each action with a handler:

1. In one transaction, check the revision and that the action is legal, and insert a row in the `attempts` table. This is durable before the handler starts.
2. Call the handler, outside any transaction, with a `Step`: the attempt's `key`, the action, the records it is bound to, the predicted changes, and what it has to return. Changes to returned fields are left out, since they are not known yet.
3. In one transaction, close the attempt and, if the step was **done**, write the predicted state and its event, with the values that were returned.

| The handler | Outcome |
|---|---|
| returns `None` | done, if the capability returns no values |
| returns a mapping with a value for every returned field, such as `{"order.tracking": "1Z999"}` | done, if the capability returns values |
| raises `NotDone` | not done: the state is unchanged |
| raises `Unclear` or anything else, returns `False`, or never returns because the runtime died | unknown: the attempt stays open |
| returns anything else | unknown, or done without its value if the capability returns values (see below) |

**Returned values** ([§3.7](#37-returned-values)). Each value MUST have the type of its field and MUST NOT be null. Other names in the mapping are ignored. If a value is missing or has the wrong type, or the handler returns anything that is not a mapping (other than `False`), the step is **done without its value**. It cannot be recorded, so the attempt stays open and is settled like an unknown outcome, with one difference: from then on, in this run and later ones, "not done" from `check` or from a repeat is not believed. Only a person can still settle it as not done.

If a process started by the handler is still running after anything but done, nothing can be concluded yet, not even from `NotDone`: the run raises `Busy` and the attempt stays open.

**Settling an unknown outcome.** This happens as soon as the outcome is unknown, or at the start of the next `run_with_handlers` if the last one died. If the handler is `read_only`, the attempt is settled as not done, even if the step was done without its value. Otherwise:

1. If the handler has a `check`, call it. Only the answers done and not done settle the attempt. If the capability returns values, `check` answers done by returning them; a plain done shows that the step happened, but not its value.
2. Otherwise, if the handler is `idempotent`, perform it once more with the same key. Done settles the attempt. Any other result, **including `NotDone`**, does not, because it says nothing about the earlier try; `check` is then asked once more.
3. Otherwise raise `Unsettled`. The attempt stays open until `resolve(journal, attempt_id, outcome, returned)` closes it, once a person has found out what happened and what was returned.

A step that is neither `read_only` nor `idempotent` is therefore never performed again unless it is known not to have happened. An attempt that was not done is never reopened; trying the action again is a new attempt with a new key.

**After a step that was not done**, it is tried again up to `retries` times (default 0), after 1 second, then 2, then 4, and so on. An unknown step is never retried this way, unless it was settled as not done.

After the last try, that action (the capability with those exact records) is **ruled out for the rest of the run**, and the run plans again from the current state without it. If it finds no plan, it raises `Blocked`, which lists every step that failed. Work done before that stays done. Nothing is ruled out in the next run.

**One step at a time.**

- There is at most one open attempt, and while there is one a trigger rejects every update of `runtime_state`, including by versions that do not know about attempts.
- A run holds an exclusive lock (`flock`) on `<database>.lock`; `Busy` is raised if it is taken. A handler that starts a process SHOULD pass it `step.lock_fd`, so that the lock stays taken until that process has ended too. `resolve` takes the same lock.
- Once a database has been run with handlers, `commit` and `run` without them refuse to record actions, since that would mark work as done that was not. Version 0.2.0 does not know this rule.

Real steps need a database file, and Linux or macOS. The lock only works on one machine, and cannot see work that continues in a remote system or in a process that was not given the lock.

#### 9.4.1 Handlers file

A TOML file with one table per capability: `record_only = true`, an MCP tool ([§9.4.2](#942-mcp-tools)), or:

| Setting | Meaning |
|---|---|
| `command` | Required. The program and its arguments, as a list of strings. No shell is involved |
| `timeout` | Seconds before the command is stopped; default 60. Also applies to `check` |
| `failure` | What a non-zero exit code means: `"unknown"` (default) or `"not-done"` |
| `check` | A command that finds out whether the step happened |
| `idempotent` | `true` if the command may be repeated with the same key; default `false` |
| `read_only` | `true` if the command only looks at something, such as running tests or waiting for a build, so that an unknown outcome can count as not done; default `false`. Cannot be combined with `check`, `failure` or `idempotent`. *New in v0.6* |
| `retries` | Extra tries after a step that was not done; default 0 |

Anything else in the file is an error. It is only used when named with `--handlers`, and can run any command, so it needs the same trust as a program.

Commands run in the directory of the handlers file. They get a JSON object on standard input with `key`, `capability`, `bindings`, `records`, `changes` and `returns` (a list such as `["order.tracking"]`), and the key again in the environment variable `INTENT_KEY`.

| The command | Outcome |
|---|---|
| exits with code 0 | done |
| exits with another code | as `failure` says |
| could not be started | not done |
| is ended by a signal, or stopped because it took too long | unknown |

- A command that takes too long is asked to stop (`SIGTERM`), then killed 5 seconds later, together with the processes it started, except those that moved to another session or process group. Such a process can still do the step after it was found not to have happened, unless it keeps the lock. Interrupting Intent with Ctrl-C does the same, and leaves the attempt open.
- If the capability returns values, the command MUST print them on standard output as one JSON object, such as `{"order.tracking": "1Z999"}`, and nothing else. Messages go to standard error.
- `check` MUST print `done` or `not-done` and exit with code 0. If the capability returns values, they follow on the same line: `done {"order.tracking": "1Z999"}`. Anything else settles nothing. An exit code alone is not enough, because a script that merely breaks also exits with a code such as 1.
- What the command prints is not shown. After anything but done, the last part of it (up to 4,096 characters, with the reason) is kept in the attempt. It can contain secrets.
- The command inherits the lock, so a program it leaves running keeps the database `Busy`. To leave one running on purpose, close the file descriptor in `INTENT_LOCK_FD` for it.

#### 9.4.2 MCP tools

*New in v0.6.* Instead of `command`, a table can have `server` or `url`: a handler that calls a tool of an [MCP](https://modelcontextprotocol.io) server. Intent starts the server itself, or connects to one [on the web](#servers-on-the-web). It supports protocol version 2026-07-28, and the older ones from 2024-11-05 (on the web, from 2025-03-26) up to 2025-11-25.

```toml
[ship]
server = ["npx", "-y", "courier-mcp@1.4.0"]
tool = "create_shipment"
arguments = { reference = "key", sku = "order.sku" }
constants = { service = "express" }
returns = { "order.tracking" = "shipment.number" }

[ship.check]
tool = "find_shipments"
arguments = { reference = "key" }
found = "shipments"
returns = { "order.tracking" = "shipments.0.number" }
```

| Setting | Meaning |
|---|---|
| `server` | Required, unless there is a `url`. The program and its arguments, as for `command`. It is started for each call, and stopped after it |
| `url` | The address of a server on the web, instead of `server`. *New in v0.9* |
| `token` | Only with `url`. A command that prints an access token for that server. *New in v0.9* |
| `tool` | Required. The name of the tool |
| `arguments` | For each argument, where its value comes from: `key`, or `alias.field` for a record the action is bound to, including `alias.id`. A null is sent as null. Values can also be combined, see below |
| `constants` | Arguments with a fixed value |
| `returns` | For each value the capability returns, where it is in the answer. All of them are required, except in a `check` |
| `found` | Only in a `check`, and required there unless it has `contains_key`. Where in the answer the list of what it found is |
| `contains_key` | Only in a `check`. `true` if only what contains the step's key counts; default `false`. *New in v0.7* |
| `empty` | Only in a `check` with `found`. What an empty list means: `"unknown"` (default), or `"not-done"` if the tool always finds new things at once. *New in v0.7; until v0.7.1, the default was `"not-done"`* |
| `keep_looking` | Only in a `check`. For how many seconds to ask again while the step can't be found; by default, it asks once. *New in v0.8* |

`timeout`, `failure`, `check`, `idempotent`, `read_only` and `retries` are as in §9.4.1. The timeout covers everything from starting the server, or its token command. `check` is a command, or a table with the settings above. If it has no `server`, `url` or `token` of its own, it uses those of the step. A command can also have such a table as its `check`.

**Combined values** (*new in v0.7*). An argument can also be:

- a **text** with names in braces, such as `"{note.title} (ref {key})"`. Each is replaced with its value: integers in decimal, and booleans as `true` or `false`. `{{` and `}}` stand for `{` and `}`. The result is always text, so `"order.quantity"` may send `2` while `"{order.quantity}"` sends `"2"`. If one of the values is null, the step is not done, and the tool is not called.
- a **list or table**, such as `["note.file"]` or `[{ path = "note.file", content = "{note.title}" }]`. The values in it follow the same rules. It can't be empty.

Everything has to come from the step. A text without names, a number or a boolean is an error, also inside a list or table. Fixed values go in `constants`.

If a `check` sends `key` to a tool, by itself or in a combined value, or has `contains_key`, the step's own `arguments` MUST use `key` too (*new in v0.6.1*). Otherwise the check could never find the step, and with `empty = "not-done"`, it could be done twice. For a step that is a command, this can't be verified, so make sure that it passes on the key.

The **answer** is the structured content of the result, or else its text if that is JSON. A place in it is a path such as `shipments.0.number`, or `.` for the whole answer.

**Before the call**, the server is asked to describe its tools. The step is not done, and the tool not called, if the server:

- can't be started, can't be used, or takes too long;
- does not have the tool, or describes it in a way that does not fit `arguments`, `constants`, `returns` or `found`;
- says that the tool is not read-only (`readOnlyHint` is false) although `read_only` is true, or not idempotent (`idempotentHint` is false) although `idempotent` is true.

A `check` on the same server is examined at the same time, and MUST NOT be described as not read-only. Hints have no other effect. In particular, a `readOnlyHint` that is true does not make a step `read_only`.

**After the call:**

| The server | Outcome |
|---|---|
| sends a result | done |
| sends an error, or a result with `isError` | as `failure` says |
| asks for more input, sends something else, stops, breaks the connection, or takes too long | unknown |

If the server stops or takes too long, the recorded error ends with what it printed on standard error: all of it if the tool was not called, and otherwise only what it printed since the call.

A **`check`** with `found` first looks at that list. If it is empty, the answer is what `empty` says. With `contains_key`, items that don't have the key anywhere in them are then removed, and a place such as `shipments.0.number` counts only the items that are left. If there is exactly one item now, the answer is done. Anything else settles nothing.

A `check` with `contains_key` and without `found` answers done if the key is anywhere in the structured content or the text of the answer. Otherwise it settles nothing, since the answer may not show everything. It can't have `empty` or `returns`, and MUST NOT send the key to the tool, which might only repeat it.

With `keep_looking`, the tool is called again if `found` is an empty list, if the key is not in the answer or in any item, or if the tool gave an error or no clear answer. There is a pause of 1 second before the second call, and each pause is twice as long as the one before, up to 15 seconds. The last call is at the end of the given time. Only then does an empty list mean what `empty` says. Anything else ends the search at once: a step that was found, and answers that asking again can't change, such as several items or a mistake in the settings.

After the call, the input of a server that Intent started is closed. If it does not stop within 2 seconds, it is stopped like a command, with its children.

##### Servers on the web

*New in v0.9.* With `url`, Intent connects to a server that is already running, over MCP's Streamable HTTP:

```toml
[ship]
url = "https://courier.example.com/mcp"
token = ["printenv", "COURIER_TOKEN"]
tool = "create_shipment"
arguments = { reference = "key", sku = "order.sku" }

[ship.check]
tool = "find_shipments"
arguments = { reference = "key" }
found = "shipments"
empty = "not-done"
keep_looking = 30
```

**Intent can't stop such a server.** After it hangs up, or is interrupted or killed itself, the server may still do the step, and the lock on the database does not show that. So:

- `empty = "not-done"` in the `check` of a step with a `url` MUST have `keep_looking` as well, wherever the check looks. It has to be longer than the server may still be working on the step.
- A `check` that is a command MUST NOT answer `not-done` while the server may still be working. Intent can't verify this.
- `idempotent = true` has to hold even if the first call is still running when the second one arrives.

**The address** MUST start with `https://`, unless it is on this computer (`localhost` or a loopback address), and can't contain a user name or password. The server needs a certificate that Python trusts. Redirects are not followed, and proxies are not supported. Only the scheme, host and port are recorded with an attempt, not the rest of the address.

**The token** is what `token` prints on standard output, without the space around it. The command runs before each call, in the directory of the handlers file, and without input or the lock. If it fails or takes too long, or the server does not accept the token, the step is not done. A token is only sent to the address in the same table, and a `check` with a `url` of its own needs its own `token`. Intent does not record or show the token, and replaces it if the server repeats it in an error. What a failing command prints on standard error is recorded.

**Until the call is sent**, anything that goes wrong means that the step is not done. **After that**, only a result or an error from the server tells. Any HTTP status other than 200 in answer to the call leaves the outcome unknown, including 401 and 429. Nothing is sent twice.

With `keep_looking`, a `check` with a `url` also looks again if its server can't be reached or used, because what lost the answer to the step may do the same to the first looks. At the end of the time, that settles nothing.

##### Drafts

`intent mcp-tools SERVER...` starts a server in the current directory and prints a draft of a handlers file with all its tools. `intent mcp-tools ADDRESS [TOKEN-COMMAND...]` does the same for a server on the web (*new in v0.9*): anything with `://` in it is an address, and what follows it is the command that prints the token, which the draft has as `token`. It calls none of them and opens no database. The draft is entirely commented out, whatever the server says. Arguments in it have an empty source, which is not valid until it is filled in.

#### 9.4.3 After a run

`intent attempts` lists all attempts; the `outcome` of an open one is `null`. `intent resolve ID done` or `intent resolve ID not-done` settles an open one. Values are given as `--value order.tracking=1Z999`, once for each. A run that stops with `Unsettled` exits with code 3, and with 1 for any other error. The result of `intent run` lists steps that were not done under `failed`, even if it found another way.

### 9.5 Analysis

`analyse(S, objective, max_states)` reports how much an objective actually needs planning. It answers the question: could the right order have been written down in advance?

It explores the **whole** graph of states reachable from `S` by legal actions, in the same breadth-first order as [§9.1](#91-planning). It does not expand states where the objective holds, because execution stops there. If the graph has more than `max_states` states, it raises `SearchLimit`. It never classifies from a partial graph.

Definitions:

- A state is **live** if some sequence of legal actions leads from it to a state where the objective holds. Every state where the objective holds is live.
- A **decision point** is a live state, where the objective does not yet hold, with more than one legal action.
- A **dead-end action** is a legal action from a live state to a state that is not live. It is reported with the shortest action sequence from `S` to the state it is taken from. Actions taken from states that are already dead are not reported.

Classification, checked in this order:

| Classification | Condition | Meaning |
|---|---|---|
| `achieved` | the objective holds in `S` | nothing to do |
| `unsatisfiable` | `S` is not live | no plan exists (what `plan` reports as `NoPlan`) |
| `constrained` | at least one dead-end action | a legal choice can make the objective unreachable: planning is needed |
| `free` | no dead ends, at least one decision point | several orders work and none fails: a dependency graph would do |
| `forced` | no dead ends, no decision points | exactly one legal action at each step: the objective is a script |

The result also contains the number of explored and live states, the number of decision points, every dead-end action, and the shortest plan, which is identical to `plan(S, objective, reduce=False)`. Analysis always uses the full graph, never the shortcuts of §9.1.1–§9.1.3. For a `forced` objective, that plan is the script.

Classification depends on the start state as well as the specification. The same domain can be `forced` from one state and `free` from another, for example when a second article is approved.

### 9.6 Serving an assistant

*New in v0.11.* `intent mcp-server` is an MCP server over standard input and output, for an assistant to use. It speaks version 2026-07-28 of MCP, and the older versions that begin with a handshake. The spec, the seed, the handlers file and the name of the database are fixed when it starts, and it stops at once if there is a mistake in them.

| Tool | Arguments | Answer |
|---|---|---|
| `status` | `record`: only the record with this ID | The same as `intent status`, as JSON |
| `rules` | | The text of the spec |
| `plan` | `objective`; `records` if it has parameters: `{"order": "D-new"}`; `without`: a list of steps to leave out | `objective`, `records`, `without`, `revision` and `steps`, as JSON |
| `history` | `record`: only what involves the record with this ID | The latest `attempts` and `changes`, newest first, as JSON |
| `run`, only with `--handlers FILE` | The answer of `plan`: `objective`, `records`, `without`, `revision` and `steps` | What was done, as JSON ([§9.6.1](#961-carrying-out-a-plan)) |
| `input_NAME`, for each `--input NAME` | An ID for each parameter, such as `order`, and a value for each given field, such as `order.quantity` | The event, and `reported_before`, as JSON |

- If there is an open attempt ([§9.4](#94-real-steps)), `status` and `plan` also say so, under `unsettled`, with the command for a person to settle it. There is no tool for that.
- `status` and `history` show at most about 20,000 characters of records or changes, and say how many they left out.
- An input waits at most 30 seconds for a real step that is going on, and is then refused with `Busy`.
- What goes wrong in a tool, such as `NoPlan`, is an answer with `isError`, so that the assistant sees it.
- It answers one call at a time. If a call has a `progressToken`, the client is told which step is going on, and again every 10 seconds.
- A call that is cancelled is stopped like a command with Ctrl-C, and gets no answer. The server stops when its input is closed, or with Ctrl-C.

The descriptions of the tools ask the assistant to show the steps and wait for a yes before `run`. Intent can't enforce that; only the question that the assistant's own program asks before a call can.

[The design](docs/design-intent-as-mcp-server.md) explains the choices, and [the examples](examples/README.md#letting-an-assistant-use-it) show how to set it up.

#### 9.6.1 Carrying out a plan

`run` does the given steps and no others:

1. If there is an open attempt, settle it as in [§9.4](#94-real-steps), and stop.
2. Plan again, without the steps in `without`. Unless the revision and the steps are the same as the given ones, stop. If the plan is empty, the objective is met.
3. Do each step as in §9.4, including the handler's `retries`. Stop if it was not done.
4. If something came in since the previous step ([§9.2.1](#921-inputs)), plan again. Unless the steps are the same as the remaining ones, stop.

The answer has `done` (the steps done by this call), `revision` and `achieved`. If it stopped early, or the objective is not met at the end, it also has `why_stopped` and one of these:

| | |
|---|---|
| `new_plan` | A plan from here, which can be given to `run`. If a step was not done, it is now in `without`. `what_now` asks the assistant to show it to a person first |
| `no_new_plan` | Why there is none |
| `unsettled` | The open attempt, if it is not known whether its step was done |

Nothing stays ruled out: a plan without `without` can use a failed step again. The database counts as used for real steps (§9.4) from the first `run`.

### 9.7 Error classes

All errors derive from `DomainError` (itself a `ValueError`):

| Class | Meaning |
|---|---|
| `DomainError` | Invalid specification, or malformed state |
| `Rejected` | An illegal transition or state (failed precondition, broken reference, broken invariant, aliased write) |
| `NoPlan` | The reachable state graph was exhausted without meeting the objective |
| `SearchLimit` | The search bound was reached; impossibility is not established |
| `Conflict` | The stored revision changed between planning and commit |
| `StepFailed` | A real step was not done ([§9.4](#94-real-steps)). `run` handles this itself by planning around it |
| `Blocked` | A kind of `NoPlan`: there is no plan without the steps that failed in this run |
| `Unsettled` | A real step may or may not have happened, and a person has to find out |
| `StepOpen` | An input or a cleanup was refused, because the outcome of a real step is not known |
| `Busy` | Another run with handlers, or a process it started, is still working on the database |

## 10. Limitations and out of scope

Deliberate limitations of v0.12:

1. **Null guards are syntactic.** Only direct `alias.field == null` / `!= null` comparisons count as guards ([§5.4](#54-null-guards)). A guard expressed any other way, such as `t.priority >= 0` or an `exists(…)`, does not make a field non-null, and guard knowledge does not flow out of a quantifier into the expression around it.
2. **Enum constants share one namespace for lookup.** A bare name resolves to a constant if *any* enum declares it; static typing then checks it against the field it is compared with or assigned to.
3. **`str` to `ref` is checked at runtime.** Assigning or comparing a `str` with a `ref(E)` is allowed statically; a dangling reference is rejected when the transition runs.
4. **Expressions fit on one line.** Only block quantifiers ([§3.6](#36-predicate-blocks)) span lines.

Out of scope for v0.12 (see also the [README](README.md#limits)): adding or removing records as a step of a plan, authorization, timers, human tasks, and action costs or priorities.

## 11. Conformance

`tests/test_runtime.py`, `tests/test_inputs.py`, `tests/test_cleanups.py`, `tests/test_changed_specs.py`, `tests/test_effects.py`, `tests/test_commands.py` and `tests/test_assistant.py` are the executable conformance suite for the behaviour above. Notable cases:

| Section | Test |
|---|---|
| §2.1 | `test_any_line_can_end_with_a_comment`, `test_a_hash_in_a_string_is_not_a_comment`, `test_mistakes_next_to_comments_are_reported` |
| §2.3, §3.3, §3.4 | `test_unreferenceable_names_are_rejected` |
| §3.1 | `test_whitespace_in_headers_is_flexible` |
| §3.7 | `ReturnedValueTests` in `tests/test_runtime.py` and `tests/test_effects.py`, `ReturnedValueCrashTests` |
| §4.1, §5 | `test_parser_resolves_unknown_bindings_and_disallows_code_execution`, `test_errors_report_the_offending_line` |
| §4.2 | `test_implies_call_form_matches_infix_form` |
| §3.8, §9.2.1 | `tests/test_inputs.py` |
| §3.9, §9.2.2 | `tests/test_cleanups.py`, `tests/test_changed_specs.py` |
| §9.2.3 | `tests/test_changed_specs.py` |
| §3.5 | `OneRecordTests` in `tests/test_runtime.py` |
| §5.1–§5.3 | `test_expressions_are_statically_typed`, `test_enum_constants_are_scoped_to_their_enum` |
| §5.4 | `test_nullable_fields_require_a_guard` |
| §6.3 | `test_falsified_seed_rejected`, `test_dangling_reference_is_rejected_not_a_crash` |
| §7.2 | `test_equality_is_strictly_typed_and_comparisons_chain` |
| §7.4 | `test_quantifiers_over_no_records` |
| §8 | `test_illegal_actions_never_mutate_input`, `test_invariant_independently_blocks_bad_capability`, `test_aliased_parameters_cannot_write_same_field` |
| §9.1 | `test_planner_avoids_greedy_dead_end`, `test_legal_but_bad_decision_is_unsatisfiable`, `test_search_limit_is_not_impossibility` |
| §9.1.1 | `ReducedSearchTests` |
| §9.1.2 | `SolverTests`, `SolverFallbackTests` |
| §9.1.3 | `IndependenceTests` |
| §9.2 | `test_stale_revision_and_failed_transition_have_no_events`, `test_changed_spec_cannot_reuse_old_database` |
| §9.3 | `test_journal_restart_resumes_and_idempotent_objective` |
| §9.4 | `tests/test_effects.py`; `CrashTests` kills the process before every database statement and around every real step |
| §9.4.1 | `tests/test_commands.py` |
| §9.4.2 | `tests/test_tools.py` and `tests/test_servers.py`, `tests/test_mcp.py` and `tests/test_web.py` for the protocol, and `tests/test_drafts.py` and `tests/test_servers.py` for `intent mcp-tools` |
| §9.5 | `AnalysisTests` (one test per classification, plus `test_every_reported_dead_end_is_real`) |
| §9.6 | `tests/test_assistant.py`; `StopAnywhereTests` stops a run before many lines of the code that does it |
