# Design: MCP servers over the web

**Status:** accepted, with all recommendations in [§8](#8-decisions). Everything in [§9](#9-building-and-testing-it) is built and tried.

This builds on [MCP tools as handlers](design-mcp-tools.md) and [combining values in MCP arguments](design-combined-arguments.md).

## 1. The problem

Intent can only use MCP servers that it starts itself. Most hosted services offer theirs at a web address instead, such as `https://api.githubcopilot.com/mcp/`. Two things are new there: logging in, and work that Intent can't stop.

**The second one matters most.** When a local server takes too long, Intent stops it and knows that it is no longer running. Over the web, it can only hang up. The [protocol](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) says that hanging up cancels the call, and that the server "SHOULD stop work". I tried it with a tool that ships a parcel after 3 seconds, and hung up after 1:

| Server | The tool | Parcel |
|---|---|---|
| MCP's Python library 2.4.1 (July 2026) | written as an async function | not shipped |
| the same | written as an ordinary function | **shipped anyway** |
| MCP's Python library 1.12.0 (older) | either | **shipped anyway** |

*Found while building the client:* older servers don't take hanging up for cancelling, and expect a message that says so. Intent now sends one when it gives up. That stopped the async function on the older server too, but not the ordinary one.

Intent can't see how a tool is written. So after hanging up, the step may still happen, and nothing tells Intent when that is over. If Intent itself is killed, there is no local process to hold the lock either, so the next run can't see that something is still going on.

## 2. In the handlers file

```toml
[open_issue]
url = "https://api.githubcopilot.com/mcp/"
token = ["gh", "auth", "token"]
tool = "issue_write"
arguments = { title = "ticket.title", body = "{ticket.detail}\n\nRef: {key}" }
constants = { method = "create", owner = "me", repo = "shop" }

[open_issue.check]
tool = "search_issues"
arguments = { query = "key" }
constants = { owner = "me", repo = "shop" }
found = "items"
contains_key = true
keep_looking = 30
```

- **`url`** replaces `server`. Everything else stays the same, including `contains_key` and `keep_looking`.
- **`token`** is a command that prints an access token. It is optional, and explained in §3.
- A `check` uses the step's `url` and `token`, unless it has its own `url` or `server`. Then it also needs its own `token`, because one server's token must not go to another.

## 3. Logging in

**A command prints the token**, and Intent sends it with each request. This covers most ways to keep one:

```toml
token = ["gh", "auth", "token"]                 # a tool that is already logged in
token = ["printenv", "COURIER_TOKEN"]           # an environment variable
token = ["pass", "show", "courier"]             # a password manager
```

The command runs for every step, so tokens that expire after an hour are no problem if the command renews them.

**The token stays secret.** It is never in the handlers file, the database or an error message. Intent refuses to send it without encryption, except to this computer, and does not follow redirects, which could send it to somebody else.

**Logging in with a browser is left out.** That is the way the protocol describes, and some services offer nothing else. It needs a browser, a registered application and a safe place for what comes back, which is more work than the rest of this design together. It could become a separate command later, such as `intent mcp-login`, that `token` can use.

## 4. What an answer means

The rule stays the same: until the call is sent, nothing has happened, and after that only a clear answer counts.

| What happens | Outcome |
|---|---|
| The token command fails, the server can't be reached, or it refuses the token when asked for its tools | not done |
| A result without an error | done |
| An error from the tool | as `failure` says; the default is unknown |
| Any other answer to the call, such as "too many requests" or "service unavailable" | unknown |
| The connection breaks, or it takes too long | unknown |

As before, Intent asks for the list of tools first and compares it with the handlers file. That matters more here: a hosted server can change at any time, and there is no version to fix.

## 5. After a lost answer

`check` works as it does now, with one new rule:

**If the step uses a `url`, `empty = "not-done"` needs `keep_looking` as well.** With it, you say how long the server may still be working. Otherwise an empty list could only mean that Intent looked too early, and it would do the step again. Without `empty`, nothing changes: a `check` that finds nothing stops for a person.

Two things Intent can't verify, so the documentation has to say them:

- **A `check` that is a command** must not answer "not-done" too early either.
- **`idempotent = true`** has to be true even if the first call is still running when the second one arrives.

*Added while building the handlers:* whatever lost the answer, such as a broken connection, often makes the first looks fail too. So with `keep_looking`, a `check` over the web also looks again if it can't reach the server.

## 6. The client

I recommend extending Intent's own client again, with Python's standard library. A trial version that called the server above was about ten lines, without proper error handling. I'd guess 200 lines in the end, but my last guess was 150 and it became almost 300.

- **Versions:** July 2026, and the older ones back to March 2025. Those need a handshake and a session number, which my trial also did. The oldest way, from 2024, is deprecated and left out.
- **Answers:** either a single message or a stream. The protocol requires both.
- **One time limit** for everything, as now. Only looking up the address of a server can take longer, and nothing has been sent by then.
- **Arguments in headers:** a tool can ask for some of its arguments to be sent in a header as well, and the protocol requires clients to do it. A tool that asks for it in a way that isn't allowed is left out of the list.

*Built:* `web.py` has about 400 lines, twice my guess. Most of the difference is in saying exactly what went wrong, and in what older servers need.

`intent mcp-tools` works too. What follows the address is the token command:

```sh
intent mcp-tools https://api.githubcopilot.com/mcp/ gh auth token
```

## 7. What can still go wrong

- **The server does the step long after Intent hung up**, later than `keep_looking`. With `empty = "not-done"`, it is then done twice. Only a service that recognises a repeated reference protects against that completely.
- **The token can often do more than the step needs.** `gh auth token`, for example, can reach all your repositories. A token for one repository is safer.
- **An address can have a secret in it**, and some services work that way. Intent only records which server it was, but the handlers file has the whole address.
- **The service sees what you send it**, including the values of your records and the key.
- **Company networks** that need a proxy are not supported at first.

## 8. Decisions

1. **A command that prints the token, and no browser login for now?** I recommend yes. It keeps secrets out of Intent, and works with what people already use. The cost is that services with only a browser login can't be used yet.
2. **Should `empty = "not-done"` need `keep_looking` for steps over the web?** I recommend yes. My test shows that looking at once is not safe.
3. **Support older servers as well?** I recommend yes, back to March 2025. Many servers have not changed yet.
4. **Encryption only, and no redirects?** I recommend yes, except for this computer, for trying things out. An address that redirects then gives an error that names the new one, so you can correct the file.
5. **Our own client again?** I recommend yes, for the same reasons as before: no extra packages, and exact answers about whether a call was sent.

## 9. Building and testing it

1. **The client** (built), tested against a misbehaving pretend server that hangs up, answers halfway, redirects, and sends streams in pieces.
2. **Handlers** (built): `url`, `token`, and the rule in §5. The test from §1 is now permanent, and shows that one order gets two parcels without the rule.
3. **Help** (built) **and a trial:** `intent mcp-tools` with an address, the documentation, and the lost-answer cases on a real hosted server.

For that trial I'd use GitHub's hosted server and the test repository. It means sending an access token to `api.githubcopilot.com`, so I'll ask first. So far I have only asked that server what it needs, without logging in.

**What the trial showed.** I lost answers on purpose: on the way back, by hanging up after 0.05 to 0.7 seconds, and by killing Intent during the call. No issue was created twice, and the token didn't end up in any file. But the `check` in §2 isn't reliable there: `search_issues` on the hosted server searches by meaning. It found the right issue once, and twice returned only similar ones. Thanks to `contains_key`, Intent then stopped for a person. With `list_issues`, newest first, it found the right issue in seconds, without a person. I also ran into GitHub's limit on searches, which Intent rightly did not take for "not done".

Nothing changes in the language or the database.
