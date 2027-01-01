# Design: recording values that real steps return (v0.4)

**Status:** accepted, including the recommendations in [§8](#8-decisions). [§9](#9-building-and-testing-it) lists the stages. All three are built; SPEC [§3.7](../SPEC.md#37-returned-values) and [§9.4](../SPEC.md#94-real-steps) describe the result exactly, and the [warehouse example](../examples/README.md#doing-real-work) shows it working.

This builds on [real steps](design-real-steps.md), which left returned values out.

## 1. The problem

When a courier accepts a parcel, it gives back a tracking number. Today Intent can only record what it predicted before the step, so the number is lost. A later step that needs it, such as cancelling the shipment, can't get it.

Recording the value is easy. The hard part is that it arrives **after** the real step has happened. Suppose a rule says that postage must stay under 50, and the courier returns 80. The parcel is booked and can't be unbooked, but recording the truth would break the rule. Intent would have to either store a state that breaks its own rules, or leave out something that really happened.

**Goals**

- Record values that a real step returns, and pass them to later steps.
- Keep the promise that every recorded state satisfies every rule.
- Never record a value that was made up.

**Not in v0.4:** deciding what to do next based on a returned value. [§7](#7-what-this-does-not-solve) explains why.

## 2. The main idea

**Rules may ask whether a returned value is there, but not what it is.**

The planner knows in advance that shipping will produce *a* tracking number, just not which one. If no rule can tell one number from another, then whatever comes back can't break a rule or spoil the plan. The problem in §1 can't arise.

I tested this with the current planner on about 17,700 random puzzles, swapping in random values after each step. They never broke a rule, and never changed how many steps were left. When rules were allowed to read the values, they broke a rule 29 times in about 2,000 steps.

## 3. In the language

One new clause, `returns`:

```text
entity Order:
    status: enum(pending, reserved, packed, shipped, cancelled)
    tracking: str?

capability ship(order: Order):
    requires order.status == packed
    set order.status = shipped
    returns order.tracking
    emits OrderShipped

invariant shipped_orders_can_be_tracked:
    forall order in Order:
        order.status == shipped implies order.tracking != null
```

- The field must be nullable, since the value isn't known at first. It can be an `int`, `str`, `bool` or `enum`. It can't be a `ref`, because a returned ID might not exist.
- A capability can return several values. It can't both `set` and `return` the same field.
- Once any capability returns a field, the whole spec may only compare that field with `null`, or set it back to `null`. Anything else is an error when the spec is checked, with the line number.

Existing specs are unaffected. Older versions of Intent reject a spec that uses `returns`, so they can't mishandle its database.

## 4. Getting the value from a handler

**Commands** print a JSON object, and exit with code 0 as before. Messages go to standard error:

```json
{"order.tracking": "1Z999"}
```

**`check`** prints the values after the word `done`, on the same line:

```text
done {"order.tracking": "1Z999"}
```

**Python handlers** return the same thing as a dictionary.

Capabilities without `returns` work exactly as they do now. Later steps find the value in the `records` they are given, like any other field. It also appears in `intent status` and `intent events`.

## 5. When the value is missing

A step can succeed without giving a usable value: the output isn't valid JSON, the value is missing, or it has the wrong type. The step was done, so it must not be treated as failed, and it can't be recorded as done without inventing a value.

Intent leaves the attempt open and tries the same things, in the same order, as for an [unclear outcome](design-real-steps.md#5-settling-an-unknown-outcome):

1. **Ask `check`**, which can look the value up in the real system.
2. **Repeat the step**, only if it is `idempotent`. Many systems answer a repeated key with the original reply, value included. This also applies when `check` says `done` but gives no value.
3. **Ask a person.** The run stops with exit code 3, and the message says that the step was done but the value is missing:

   ```sh
   intent resolve 3 done --value order.tracking=1Z999
   ```

### After a crash

If Intent dies after the command has printed its value but before it is recorded, the value is gone. The next run follows the same three steps. So a capability that returns something should have a `check` that can look it up by `key`, or be `idempotent`. Without either, a crash at the wrong moment means a person has to find the value.

## 6. Running without handlers

`plan` and `analyse` work as usual, because they don't need the value. Plain `run` only records steps, so it has no value to record. It refuses to record a capability that returns something, and so does `record_only = true`. A made-up tracking number would look just like a real one.

## 7. What this does not solve

**Rules can't use the value.** "Postage must stay under 50" can't be a rule about a returned price. Two ways to handle that today:

- **Put the limit in the request.** Keep it in a field, which the handler gets with the step, and have the command refuse before doing anything that can't be undone. Intent then sees a step that was not done, and looks for another way.
- **Look first, then start.** Fetch prices before creating the database, and put them in the seed.

A proper solution would be a step that only *looks something up*. If its answer broke a rule, it could be thrown away, because nothing real had happened. But the planner would have to plan around answers it doesn't have yet, which is a much larger change.

**Values aren't checked for meaning.** Intent checks the type, not whether `1Z999` is a real tracking number.

**Values are stored as they are**, in the state and in the events. Handlers shouldn't return secrets.

## 8. Decisions

All three recommendations were accepted.

1. **May rules read a returned value?** I recommend no, only whether it is there. This is what keeps every recorded state legal. The cost is the limit in §7.
2. **What if a step was done but its value is missing?** I recommend stopping until it is found. The alternative is to record the step with an empty value, which is more convenient. But then a rule such as the one in §3 could be broken after all.
3. **Should plain `run` refuse these capabilities?** I recommend yes. The cost is that a spec using `returns` can only be tried out with `plan` and `analyse`, or with a handler that returns test values.

## 9. Building and testing it

1. **The language:** `returns`, the null-only rule, and planning. Inside the planner, a returned field is set to a stand-in value that no rule can read, so the search itself shouldn't need to change.
2. **Handlers:** values from commands, `check`, Python and `resolve`, and what happens when they are missing.
3. **The example:** the warehouse courier returns tracking numbers, and a new step to cancel a shipment uses them.

The crash tests get a stricter check: every value in the journal must be the one the pretend world gave out for that key. The random test from §2 becomes permanent. As before, I'll plant bugs to check that the tests notice, such as recording the stand-in value as if it were real.

The database layout doesn't change, so v0.3 databases keep working.
