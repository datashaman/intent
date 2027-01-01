# Design: MCP tools as handlers (v0.6)

**Status:** accepted, including the recommendations in [§9](#9-decisions). [§10](#10-building-and-testing-it) lists the stages. All of them are built, and [SPEC §9.4.2](../SPEC.md#942-mcp-tools) describes the result exactly.

This builds on [real steps](design-real-steps.md) and [returned values](design-returned-values.md).

## 1. The problem

Many systems already offer an [MCP](https://modelcontextprotocol.io) server: a program that lists its tools, with their arguments and results, and runs them on request. To use one from Intent today, you write a script that starts the server, calls the tool, and turns the answer into what Intent expects.

That script is easy to get wrong in a way that matters. I wrote the obvious one with MCP's official Python library, for a tool that takes 4 seconds and a handler that allows 3:

| | Intent recorded | Parcels really shipped |
|---|---|---|
| Two runs | "not done", twice | **2** |

When time was up, Intent stopped the script. But the library starts the server in a session of its own, so the server was not stopped, and Intent could not tell that it was still working. `check` looked too early, and truthfully found no parcel.

**Goals**

- Use an MCP tool as a handler without writing a script.
- Keep every promise that command handlers make, including the one broken above.
- Keep the core free of dependencies.

**Not in v0.6:** servers reached over HTTP, and the MCP features listed in [§8](#8-what-this-leaves-out).

## 2. What MCP does and does not promise

From the [current version](https://modelcontextprotocol.io/specification/2026-07-28/server/tools), 2026-07-28:

- **A lost reply may mean the tool ran.** The specification says so, and that calling again can repeat its effects.
- **There is no operation key.** A server can only recognise a repeat if the tool has an argument for that, such as a reference number.
- **An error does not say whether anything happened.** In my test, an unknown tool, a wrong argument and a tool that failed all came back as the same kind of error.
- **Annotations such as `readOnlyHint` are hints**, and must not be trusted unless the server is.

So MCP solves how to call a tool, and leaves open what Intent is careful about: whether it happened. Every rule below follows from that.

## 3. In the handlers file

```toml
[ship]
server = ["npx", "-y", "courier-mcp"]     # how to start it
tool = "create_shipment"
arguments = { reference = "key", sku = "order.sku", quantity = "order.quantity" }
constants = { service = "express" }
returns = { "order.tracking" = "shipment.number" }

[ship.check]
tool = "find_shipments"
arguments = { reference = "key" }
found = "shipments"
returns = { "order.tracking" = "shipments.0.number" }

[run_check]
server = ["npx", "-y", "ci-mcp"]
tool = "run_tests"
read_only = true
timeout = 600
```

- **`server`** replaces `command`. It is started for each step and stopped after it, in the directory of the handlers file.
- **`arguments`** gives each argument of the tool a value from the step: `key`, or a field of a record it is bound to. Fixed values go in `constants`, so a typing mistake in a field name is an error and never sent as text.
- **`returns`** says where in the tool's result each returned value is.
- `timeout`, `retries`, `failure`, `idempotent` and `read_only` mean what they mean now. `check` can also be a command.

Names are checked against the spec before anything runs. Just before a call, the handler is also compared with the server's own description of its tools, including the tool for `check`. So a typing mistake shows up at once, and not when a check is suddenly needed.

## 4. What an answer means

**Until the call is sent, nothing has happened. After that, only a clear answer counts.**

| What happens | Outcome |
|---|---|
| The server can't be started, or doesn't have the tool | not done |
| A result without an error | done |
| An error of any kind | as `failure` says; the default is unknown |
| The tool asks for more input, such as a question for the user | unknown |
| No answer: it took too long, or the server stopped | unknown |

Returned values come from the structured part of the result, or from its text if that is JSON, as older servers do. A missing value is treated as it is now: the step was done, and stays open until the value is found.

### Checking

A lookup tool answers with data, not with "done" or "not done". `found` names the list to look at:

| The list | Answer |
|---|---|
| has one item | done |
| is empty | not done (since v0.7.1, only with `empty = "not-done"`) |
| has several items, is missing, or the tool gives an error | can't tell |

The last row matters. If a server renames a field, a careless rule would read that as "no shipment", and ship again.

Look things up by `key`, so that there can only be one. If the tool has no argument that takes a reference, there is no safe way to look, and a person has to settle a lost reply.

## 5. What hints are for

**A hint can make Intent more careful, never less.**

- If a server says that a tool is *not* read-only, and the handlers file says `read_only = true`, Intent refuses to call it. The same goes for `idempotent`.
- If a server says that a tool *is* read-only, nothing changes by itself. You have to put it in the handlers file, because Intent acts on it, and a wrong one could ship twice.

A new command helps with that. It starts a server and prints its tools as a handlers file to finish:

```sh
intent mcp-tools npx -y courier-mcp
```

```toml
# create_shipment: Book a parcel with the courier.
#   reference (string): Your own reference
#   sku (string)
#   service (optional, one of normal, express)
#[CAPABILITY]
#server = ["npx", "-y", "courier-mcp"]
#tool = "create_shipment"
#arguments = { reference = "", sku = "" }
```

A tool that is said to be read-only is drafted as the `check` of another step, if its answer can have a list.

## 6. A small client, not the library

Intent would have its own client, using only the standard library, for servers it starts itself.

| | Own client | Official library |
|---|---|---|
| The server stops when Intent says so, and holds the lock | yes | only by replacing a private part of it |
| Extra packages | none | 28 |
| Servers over HTTP, and logging in to them | no | yes |
| Who keeps up with new versions of MCP | we do | they do |

With a client of our own, or with that part of the library replaced, the test in §1 shipped nothing and recorded "not done" twice.

The last row is a real cost. The July 2026 version removed the opening handshake, for example, and there will be servers that have not changed yet. The client has to try the new way first and then the old one. My trial version did both in 36 lines, without proper error handling. I expect about 150.

*Changed while building it:* the client runs inside Intent, and not as a command of its own. Intent starts the server in a session that it can stop as a whole, and gives it the lock. This is simpler, and a time limit that passes before the tool is called then certainly means "not done". With everything above, the client is about 300 lines.

## 7. What can still go wrong

- **The server passes the work on.** Many servers only forward a request to a website. Stopping the server doesn't stop a request that has already left, so `check` can still look too early. This is true of commands too. A tool that refuses a second request with the same reference is the only complete protection.
- **A server starts something in a session of its own**, as the library does. Then Intent can't see it. This is already possible today, and the documentation should warn about it now, whatever is decided here.
- **A server is a program you run.** A handlers file already needs as much trust as a program. Starting a server with `npx -y` also runs whatever version is newest, so name a fixed version.

## 8. What this leaves out

- **Servers over HTTP.** Hosted services are usually reached this way, so this is the biggest gap. It needs logging in and the library, which could be an optional extra like `solver`.
- **Tasks**, an MCP extension for slow work. The server makes up the task's number, so it can be lost with the reply, just like a tracking number.
- **Tools that ask questions.** Intent says that it can't answer any.
- **Intent as an MCP server**, so that an assistant could ask it to plan or run something. That is useful, but a separate design.

## 9. Decisions

All four recommendations were accepted.

1. **Own client or the library?** I recommend our own, for the reasons in §6. The cost is keeping up with MCP.
2. **Only servers that Intent starts, for now?** I recommend yes. They cover the hard part, and HTTP can be added without changing the handlers file much.
3. **What does an error mean by default?** I recommend unknown, as for commands. It means more stops for a person, unless you give a `check` or know that the tool fails cleanly and set `failure = "not-done"`.
4. **Should a contradicting hint stop a run?** I recommend yes. The cost is that a server with a wrong hint can't be used as `read_only` or `idempotent` until it is corrected.

## 10. Building and testing it

1. **The warning and the client:** document the danger from §7, and call tools on servers of both the old and the new version.
2. **Handlers:** the settings in §3, what answers mean, and `check`.
3. **Help and an example:** `intent mcp-tools`, and the warehouse courier as an MCP server.

The tests need no real server: a small one in the test directory can be slow, stop halfway, rename fields and send rubbish. The crash tests get a mode that uses it, and the test from §1 becomes permanent. As before, I'll plant bugs to check that the tests notice, such as reading a missing list as "not done".

Nothing changes in the language or the database.
