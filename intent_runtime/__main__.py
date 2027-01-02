"""CLI for the Intent DSL prototype (Python 3.11+, standard library only)."""

import argparse
import json
import math
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import __version__
from .assistant import Assistant
from .commands import DEFAULT_TIMEOUT, load_handlers
from .drafts import draft
from .effects import Unsettled, adopt, between_steps, report, resolve, run_with_handlers
from .language import DomainError, Field, describe, parse, require
from .mcp import NotCalled
from .runtime import (
    SOLVERS,
    Goal,
    Journal,
    Objective,
    Outcome,
    achieved,
    analyse,
    evaluations,
    given_fields,
    plan,
    returned_fields,
    run,
    validate_state,
)
from .servers import Address, Program

NEEDS_A_PERSON = 3  # exit code when a real step may or may not have happened (1: any other error, 2: usage)


def seed_for(spec: Path) -> Path:
    """The seed that sits next to a spec by convention: ``foo.intent`` -> ``foo.seed.json``."""
    return spec.with_name(spec.name.removesuffix(".intent") + ".seed.json")


def named(arguments: list[str], such_as: str) -> dict[str, str]:
    """Read arguments of the form NAME=TEXT."""
    found: dict[str, str] = {}
    for argument in arguments:
        name, separator, text = argument.partition("=")
        require(bool(separator), f"{such_as}, not {argument}")
        require(name not in found, f"{name} is given twice")
        found[name] = text
    return found


def typed(texts: dict[str, str], fields: dict[str, Field], prefix: str = "") -> dict[str, Any]:
    """Convert texts to the types of their fields. Unknown names are left for the runtime to report."""
    values: dict[str, Any] = {}
    for name, text in texts.items():
        kind = fields[name].kind if name in fields else "str"
        try:
            values[name] = {"int": int, "bool": {"true": True, "false": False}.__getitem__}.get(kind, str)(text)
        except (ValueError, KeyError):
            raise DomainError(f"{prefix}{name} must be {describe(fields[name])}, not {text}") from None
    return values


def values_from(journal: Journal, arguments: list[str]) -> dict[str, Any]:
    """Read --value arguments, using the types of the fields that the open attempt returns."""
    attempt = journal.open_attempt()
    fields = returned_fields(journal.domain, attempt.action) if attempt else {}
    return typed(named(arguments, "--value must look like order.tracking=1Z999"), fields, "--value ")


def say_waiting() -> None:
    print("Waiting for a real step", file=sys.stderr)


def take_in(journal: Journal, name: str, arguments: list[str], wait: float) -> dict[str, Any]:
    """Record an input. ``order=D-new`` says which record, and ``order.quantity=4`` gives a field of the new one."""
    source = journal.domain.inputs.get(name)
    known = ", ".join(journal.domain.inputs) or "none"
    require(source is not None, f"Unknown input: {name}. The spec has: {known}")
    texts = named(arguments, "Expected something like order=D-new or order.quantity=4")
    bindings = {k: text for k, text in texts.items() if "." not in k}
    values = {k: text for k, text in texts.items() if "." in k}
    require(wait >= 0, "--wait must be 0 or more")
    given = typed(values, given_fields(journal.domain, source))
    event, is_new = report(journal, name, bindings, given, wait, say_waiting)
    return event | {"reported_before": not is_new}


def objective_from(name: str, arguments: list[str]) -> Objective:
    """An objective, and the records it is about: ``order=D-new``."""
    given = named(arguments, "Expected something like order=D-new")
    return Goal(name, tuple(given.items())) if given else name


def check(specs: list[Path], seed: Path | None) -> int:
    """Parse and type-check each spec, and validate its seed if there is one. Never opens a database."""
    if seed is not None and len(specs) > 1:
        print("Error: --seed applies to a single spec", file=sys.stderr)
        return 1
    checked, failed = [], []
    for spec in specs:
        try:
            domain = parse(spec.read_text())
            seed_path = seed or seed_for(spec)
            if seed is not None or seed_path.exists():
                validate_state(domain, json.loads(seed_path.read_text()))
            else:
                seed_path = None
            checked.append(
                {
                    "spec": str(spec),
                    "domain": domain.name,
                    "seed": str(seed_path) if seed_path else None,
                    "entities": list(domain.entities),
                    "capabilities": list(domain.capabilities),
                    "inputs": list(domain.inputs),
                    "cleanups": list(domain.cleanups),
                    "invariants": list(domain.invariants),
                    "objectives": list(domain.objectives),
                    "evaluations": list(domain.evaluations),
                }
            )
        except (DomainError, OSError, ValueError) as exc:
            print(f"Error: {spec}: {exc}", file=sys.stderr)
            failed.append({"spec": str(spec), "error": str(exc)})
    print(json.dumps({"ok": not failed, "checked": checked, "failed": failed}, indent=2))
    return 1 if failed else 0


def mcp_tools(first: str, *rest: str) -> int:
    """Print the tools of an MCP server as a handlers file to finish. Calls none of them. What follows an address
    is the command that prints the token."""
    try:
        server = Address(first, rest or None, Path()) if "://" in first else Program((first, *rest), Path())
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    try:
        with server.open(DEFAULT_TIMEOUT) as running:
            print(draft(server, running.tools()), end="")
    except NotCalled as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="intent", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--spec", type=Path, default=Path("examples/fulfilment.intent"))
    parser.add_argument("--seed", type=Path, help="initial state (default: the spec's .seed.json sibling)")
    parser.add_argument("--db", default="intent.db")
    parser.add_argument("--max-states", type=int, default=10000)
    sub = parser.add_subparsers(dest="command", required=True)
    records = {"nargs": "*", "metavar": "NAME=ID", "help": "which record, if the objective is about one: order=D-new"}
    for name in ("plan", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("objective")
        cmd.add_argument("given", **records)
        cmd.add_argument(
            "--solver",
            choices=SOLVERS,
            default="builtin",
            help="clingo: use it where every step fills an empty field, the built-in planner elsewhere",
        )
        cmd.add_argument("--time-limit", type=float, default=60, metavar="S", help="seconds for clingo (default 60)")
        if name == "run":
            cmd.add_argument(
                "--handlers",
                type=Path,
                metavar="FILE",
                help="do each step for real, with the commands in this TOML file",
            )
    analyse_cmd = sub.add_parser(
        "analyse",
        aliases=["analyze"],
        help="classify whether an objective is a script, a free ordering, or needs planning",
    )
    analyse_cmd.add_argument("objective")
    analyse_cmd.add_argument("given", **records)
    analyse_cmd.add_argument("--show", type=int, default=10, metavar="N", help="dead ends to list (default 10)")
    input_cmd = sub.add_parser("input", help="report something from outside, such as a new order")
    input_cmd.add_argument("name", metavar="INPUT", help="an input in the spec")
    input_cmd.add_argument(
        "given", nargs="*", metavar="NAME=VALUE", help="which records, and what the new one holds: order=D order.sku=X"
    )
    input_cmd.add_argument(
        "--wait",
        type=float,
        default=math.inf,
        metavar="S",
        help="seconds to wait for a real step that is going on (default: until it is finished)",
    )
    cleanup_cmd = sub.add_parser("cleanup", help="remove old records, as far as the spec allows it")
    cleanup_cmd.add_argument(
        "--unchanged-for", type=int, required=True, metavar="DAYS", help="only what has not changed for this many days"
    )
    cleanup_cmd.add_argument("--dry-run", action="store_true", help="only say what would be removed")
    adopt_cmd = sub.add_parser("adopt", help="let an existing database follow this spec, which has changed since")
    adopt_cmd.add_argument(
        "--give", action="append", default=[], metavar="FIELD=VALUE", help="a new field, in all records: Order.note=x"
    )
    adopt_cmd.add_argument(
        "--drop", action="append", default=[], metavar="NAME", help="what may be lost: Order.colour, or all of Order"
    )
    sub.add_parser("status")
    sub.add_parser("events")
    sub.add_parser("attempts", help="list real steps, including one whose outcome is not known yet")
    resolve_cmd = sub.add_parser("resolve", help="say what happened to a real step whose outcome is not known")
    resolve_cmd.add_argument("attempt", type=int, metavar="ID", help="its ID in `intent attempts`")
    resolve_cmd.add_argument("outcome", choices=[Outcome.DONE.value, Outcome.NOT_DONE.value])
    resolve_cmd.add_argument(
        "--value", action="append", default=[], metavar="FIELD=VALUE", help="what it returned: order.tracking=1Z999"
    )
    check_cmd = sub.add_parser("check", help="parse and type-check specs (and their seeds) without a database")
    check_cmd.add_argument("specs", nargs="*", type=Path, metavar="SPEC", help="specs to check (default: --spec)")
    tools_cmd = sub.add_parser(
        "mcp-tools", help="print the tools of an MCP server as a handlers file to finish, without calling any"
    )
    about_server = "how to start the server, or its address, followed by a command that prints an access token"
    tools_cmd.add_argument("server", nargs=argparse.REMAINDER, metavar="SERVER ...", help=about_server)
    server_cmd = sub.add_parser("mcp-server", help="let an assistant use all this, over standard input and output")
    server_cmd.add_argument(
        "--handlers", type=Path, metavar="FILE", help="let it carry out plans, with the commands in this TOML file"
    )
    server_cmd.add_argument(
        "--input", action="append", default=[], metavar="INPUT", help="let it report this input. Can be repeated"
    )
    args, more = parser.parse_known_args()
    if more and ("given" not in args or any(text.startswith("-") for text in more)):
        parser.error(f"unrecognized arguments: {' '.join(more)}")
    if more:  # argparse stops looking for these after the first option
        args.given += more
    if args.command == "analyze":
        args.command = "analyse"
    if args.command == "check":
        return check(args.specs or [args.spec], args.seed)
    if args.command == "mcp-tools":
        if not args.server:
            tools_cmd.error("say how to start the server, such as: npx -y courier-mcp@1.4.0, or give its address")
        return mcp_tools(*args.server)
    try:
        source = args.spec.read_text()
        domain = parse(source)
        seed = json.loads((args.seed or seed_for(args.spec)).read_text())
        if args.command == "mcp-server":
            options = {"--spec": args.spec, "--db": args.db} | ({"--seed": args.seed} if args.seed else {})
            handlers = load_handlers(args.handlers, domain) if args.handlers else None
            Assistant(source, domain, seed, options, args.max_states, handlers, args.input).serve()
            return 0
        objective = objective_from(args.objective, args.given) if "objective" in args else ""
        with Journal(args.db, source, domain, seed, any_spec=args.command == "adopt") as journal:
            if args.command == "adopt":
                fields = {f"{entity}.{name}": t for entity, spec in domain.entities.items() for name, t in spec.items()}
                given = typed(named(args.give, "--give must look like Order.priority=0"), fields, "--give ")
                adopted = adopt(journal, given, args.drop)
            revision, state = journal.snapshot()
            if isinstance(objective, Goal):
                parameters = domain.objective_parameters.get(objective.name, {})
                journal.require_not_removed(state, parameters, dict(objective.bindings))
            if args.command == "plan":
                proposed = plan(
                    domain, state, objective, args.max_states, solver=args.solver, time_limit=args.time_limit
                )
                output = {
                    "at_revision": revision,
                    "objective": str(objective),
                    "states_examined": proposed.states_examined,
                    "method": proposed.method,
                    "plan": [str(a) for a in proposed.actions],
                }
            elif args.command == "run":
                options = {"max_states": args.max_states, "solver": args.solver, "time_limit": args.time_limit}
                earlier = len(journal.attempts())
                if args.handlers:
                    committed = run_with_handlers(journal, objective, load_handlers(args.handlers, domain), **options)
                else:
                    committed = run(journal, objective, **options)
                revision, state = journal.snapshot()
                output = {
                    "revision": revision,
                    "objective": str(objective),
                    "achieved": achieved(domain, state, objective),
                    "executed": [str(a) for a in committed],
                    "failed": [
                        {"action": str(a.action), "error": a.error}
                        for a in journal.attempts()[earlier:]
                        if a.outcome is Outcome.NOT_DONE
                    ],
                    "evaluations": evaluations(domain, state),
                }
            elif args.command == "analyse":
                analysis = analyse(domain, state, objective, args.max_states)
                output = {
                    "at_revision": revision,
                    "objective": str(objective),
                    "classification": analysis.classification,
                    "summary": analysis.summary,
                    "states_explored": analysis.states,
                    "live_states": analysis.live_states,
                    "decision_points": analysis.decision_points,
                    "dead_end_actions": len(analysis.dead_ends),
                    "dead_ends": [
                        {"after": [str(a) for a in d.after], "action": str(d.action)}
                        for d in analysis.dead_ends[: max(args.show, 0)]
                    ],
                    "plan": [str(a) for a in analysis.plan],
                }
            elif args.command == "status":
                output = {
                    "revision": revision,
                    "state": state,
                    "objectives": {
                        name: achieved(domain, state, name)
                        for name in domain.objectives
                        if name not in domain.objective_parameters
                    },
                    "evaluations": evaluations(domain, state),
                }
            elif args.command == "input":
                output = take_in(journal, args.name, args.given, args.wait)
            elif args.command == "cleanup":
                if args.dry_run:  # changes nothing, so there is no need to wait
                    removed = journal.clean_up(args.unchanged_for, dry_run=True)
                else:
                    removed = between_steps(journal, lambda: journal.clean_up(args.unchanged_for), waiting=say_waiting)
                output = {"revision": journal.snapshot()[0], "dry_run": args.dry_run, "removed": removed}
            elif args.command == "adopt":
                unmet = [
                    name
                    for name in domain.objectives
                    if name not in domain.objective_parameters and not achieved(domain, state, name)
                ]
                output = {"revision": revision, "adopted": adopted, "objectives_not_met": unmet}
            elif args.command == "attempts":
                output = [asdict(attempt) | {"action": str(attempt.action)} for attempt in journal.attempts()]
            elif args.command == "resolve":
                resolve(journal, args.attempt, Outcome(args.outcome), values_from(journal, args.value))
                output = {"attempt": args.attempt, "outcome": args.outcome, "revision": journal.snapshot()[0]}
            else:
                output = journal.events()
            print(json.dumps(output, indent=2))
    except Unsettled as exc:
        print(f"Error: {exc}", file=sys.stderr)
        values = "".join(f" --value {name}=..." for name in domain.capabilities[exc.attempt.action.capability].returns)
        print(f"To resolve it: intent resolve {exc.attempt.id} done{values} (or not-done)", file=sys.stderr)
        return NEEDS_A_PERSON
    except KeyboardInterrupt:
        print("Interrupted", file=sys.stderr)
        return 130
    except (DomainError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
