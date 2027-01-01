# Design: combining values in MCP arguments

**Status:** accepted, including the recommendations in [§7](#7-decisions). [§8](#8-building-and-testing-it) lists the stages. All of them are built, and [SPEC §9.4.2](../SPEC.md#942-mcp-tools) describes the result exactly.

This builds on [MCP tools as handlers](design-mcp-tools.md).

## 1. The problem

After a lost answer, `check` has to find out whether the step happened. It can only do that if the step left its `key` somewhere. So far, this needs a tool with an argument for a reference number, and many tools have none. These are from the official Git server, which I tried, and from the documentation of GitHub's server, which I only read:

| Tool | Argument for a reference | Text that could hold one |
|---|---|---|
| Git: `git_commit` | none | `message` |
| GitHub: `issue_write` | none | `title`, `body` |
| GitHub: `create_pull_request` | none | `title`, `body` |
| GitHub: `add_issue_comment` | none | `body` |

An argument in the handlers file can only be one whole value. So a commit message can be the title of a note or the key, but not both. The trial also showed three related problems:

- **`git_add` wants a list of files.** A single file name can't be put in a list, so I had to stage everything.
- **`git_log` answers with plain text.** `check` needs a list, so I had to write a script.
- **A wrong `check` can repeat a step.** If the step doesn't send its key and `check` looks for it, `check` never finds anything, and Intent takes that for "not done". With v0.6.0 and the example courier, this mistake shipped **three parcels for two orders**. Nothing warned about it.

The last one is a mistake in the handlers file, but Intent can see it, and should refuse it.

## 2. Combined text

Text with braces in it is filled in from the step:

```toml
[commit]
server = ["python3", "-m", "mcp_server_git", "--repository", "shop"]
tool = "git_commit"
arguments = { message = "{note.title} (ref {key})" }
constants = { repo_path = "shop" }
```

- **In the braces:** `key`, or a field such as `note.title`. These are the same names as now, and are checked against the spec before anything runs.
- **Without braces, nothing changes.** `"note.title"` is still the value itself, and `"Fixed"` is still an error, so a typing mistake is never sent as text.
- **The result is always text.** `"order.quantity"` sends the number 2, and `"{order.quantity}"` sends the text "2".
- **An empty field is refused.** If `note.title` is null, the step is not done and the tool is not called. Otherwise the text would say "null".
- **`{{` and `}}`** stand for real braces. Braces inside a field's value are left alone.

There are no conditions, loops or functions. Anything that needs those is better off as a command.

## 3. Lists and tables

An argument can also be a list or a table, with the same kinds of values inside:

```toml
arguments = { files = ["note.file"] }
arguments = { files = [{ path = "note.file", content = "{note.title}" }] }
```

Everything in it comes from the step. A fixed text next to it, such as `["note.kind", "bug"]`, is an error for now, because it could just as well be a typing mistake.

## 4. Finding the key again

### The step has to send it

If a `check` tool looks for the key, the step's own tool has to send it, either as `"key"` or inside a text. Otherwise the handlers file is refused before anything runs.

If the step is a command, Intent can't see what it sends. The documentation has to warn about that.

### Looking inside the answer

`contains_key = true` in a `check` makes Intent look for the key itself. It can be used in two ways.

**Without `found`**, for tools that answer with text or list everything:

```toml
[commit.check]
tool = "git_log"
constants = { repo_path = "shop" }
contains_key = true
```

| The answer | Means |
|---|---|
| contains the key | done |
| does not contain it | can't tell |

A missing key proves nothing, since `git_log` only shows the last ten commits unless it is asked for more. So this can confirm a step, and never repeats one.

It is refused if the check also sends the key to the tool. An answer such as "nothing found for 1234" would contain it too.

**With `found`**, for searches that may return things that only look similar:

| The list | Means |
|---|---|
| has one item with the key in it | done |
| is empty | not done (since v0.7.1: what `empty` says, see below) |
| has items, but none with the key, or several | can't tell |

Without this, one similar result counts as done, and the step is skipped. Other items are removed before `returns` is used, so `issues.0.number` is the number of the right one.

### Searches that lag behind

Some search services only find new things after a while. An empty list then doesn't mean "not done", and repeating the step would do it twice. `empty = "unknown"` in a `check` turns that answer into "can't tell".

*Changed in v0.7.1, after trying GitHub's server:* `"unknown"` is now the default, and `empty = "not-done"` has to be asked for. A new issue took 5 to 10 seconds to appear in GitHub's search. With the old default, a lost answer created the same issue twice. That is too easy to get wrong, and a stop for a person does no harm.

*Added later:* `keep_looking = 30` makes `check` ask again for 30 seconds before it gives up. In the trial, all a person had to do was to wait and run Intent again. The pauses get longer each time, because GitHub only allows ten searches a minute. An empty list only means `"not-done"` at the end of that time.

## 5. What can still go wrong

- **The key is visible** to anyone who can read the text. It is a random number and says nothing by itself, but it doesn't look nice in a title. A body or description is a better place.
- **The check compares whole values.** If the step sends `"{note.title} (ref {key})"`, and the check looks for `"key"` with a tool that doesn't search inside texts, it finds nothing. Intent can't see this. Use the same text in both, or `contains_key`.
- **The text can be cut off or changed**, for example if a title has a maximum length. Then the key may not be found. With `found` and `empty = "not-done"`, an empty list would wrongly mean "not done".
- **A value can change the meaning of a search.** In `"{note.title} in:title"`, the title could contain search commands. Searching for the key alone is safe.
- **Someone can copy the key** into another issue or commit. With `found`, there are then two, and Intent can't tell. Without it, Intent still says "done", which is right unless the original is gone.

## 6. What this leaves out

- **Reading returned values from text**, such as the commit number in "Changes committed successfully with hash 811c168". It needs patterns, and those break when a server changes its wording.
- **Lookups with several pages.** Only the first answer is looked at. Use `contains_key` there, so that a missing key never counts as "not done".
- **Combined text for commands.** They already get the whole step and can do this themselves.

## 7. Decisions

All four recommendations were accepted.

1. **Braces inside `arguments`, or a separate `texts` table?** I recommend braces. They are shorter, and text with braces was always an error before, so no existing file changes its meaning. The cost is that `"note.title"` and `"{note.title}"` look alike, which only matters for numbers, true or false, and empty fields.
2. **Refuse a `check` for a key that was never sent?** I recommend yes, and doing it first, as v0.6.1. It can stop a handlers file that runs today, but only one that could repeat a step.
3. **Add `contains_key`?** I recommend yes. Without it, a key inside a text often can't be found again, and combined text would only solve half the problem.
4. **Add `empty = "unknown"`?** I recommend yes. It is small, and there is no other safe way to use a search that lags behind. (It became the default in v0.7.1.)

## 8. Building and testing it

1. **The rule about sending the key** (§4), on its own. Released as v0.6.1.
2. **Combined text, lists and tables** (§2, §3).
3. **`contains_key` and `empty`** (§4), and a note about text fields in `intent mcp-tools`.

The pretend server in the tests gets a tool without a reference, a search with similar results, and one that repeats the question in its answer. As before, I'll plant bugs, such as treating a missing key as "not done". At the end I repeat the Git trial, without a script this time.

Nothing changes in the language or the database.
