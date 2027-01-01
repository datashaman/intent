"""CLI for the Intent DSL prototype (Python 3.11+, standard library only)."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .language import DomainError, parse
from .runtime import SOLVERS, Journal, achieved, analyse, evaluations, plan, run, validate_state


def seed_for(spec: Path) -> Path:
    """The seed that sits next to a spec by convention: ``foo.intent`` -> ``foo.seed.json``."""
    return spec.with_name(spec.name.removesuffix(".intent") + ".seed.json")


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


def main() -> int:
    parser = argparse.ArgumentParser(prog="intent", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--spec", type=Path, default=Path("examples/fulfilment.intent"))
    parser.add_argument("--seed", type=Path, help="initial state (default: the spec's .seed.json sibling)")
    parser.add_argument("--db", default="intent.db")
    parser.add_argument("--max-states", type=int, default=10000)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("objective")
        cmd.add_argument(
            "--solver",
            choices=SOLVERS,
            default="builtin",
            help="clingo: use it where every step fills an empty field, the built-in planner elsewhere",
        )
        cmd.add_argument("--time-limit", type=float, default=60, metavar="S", help="seconds for clingo (default 60)")
    analyse_cmd = sub.add_parser(
        "analyse",
        aliases=["analyze"],
        help="classify whether an objective is a script, a free ordering, or needs planning",
    )
    analyse_cmd.add_argument("objective")
    analyse_cmd.add_argument("--show", type=int, default=10, metavar="N", help="dead ends to list (default 10)")
    sub.add_parser("status")
    sub.add_parser("events")
    check_cmd = sub.add_parser("check", help="parse and type-check specs (and their seeds) without a database")
    check_cmd.add_argument("specs", nargs="*", type=Path, metavar="SPEC", help="specs to check (default: --spec)")
    args = parser.parse_args()
    if args.command == "analyze":
        args.command = "analyse"
    if args.command == "check":
        return check(args.specs or [args.spec], args.seed)
    try:
        source = args.spec.read_text()
        domain = parse(source)
        seed = json.loads((args.seed or seed_for(args.spec)).read_text())
        with Journal(args.db, source, domain, seed) as journal:
            revision, state = journal.snapshot()
            if args.command == "plan":
                proposed = plan(
                    domain, state, args.objective, args.max_states, solver=args.solver, time_limit=args.time_limit
                )
                output = {
                    "at_revision": revision,
                    "objective": args.objective,
                    "states_examined": proposed.states_examined,
                    "reduced": proposed.reduced,
                    "solver": proposed.solver,
                    "plan": [str(a) for a in proposed.actions],
                }
            elif args.command == "run":
                committed = run(
                    journal, args.objective, args.max_states, solver=args.solver, time_limit=args.time_limit
                )
                revision, state = journal.snapshot()
                output = {
                    "revision": revision,
                    "objective": args.objective,
                    "achieved": achieved(domain, state, args.objective),
                    "executed": [str(a) for a in committed],
                    "evaluations": evaluations(domain, state),
                }
            elif args.command == "analyse":
                analysis = analyse(domain, state, args.objective, args.max_states)
                output = {
                    "at_revision": revision,
                    "objective": args.objective,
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
                    "objectives": {name: achieved(domain, state, name) for name in domain.objectives},
                    "evaluations": evaluations(domain, state),
                }
            else:
                output = journal.events()
            print(json.dumps(output, indent=2))
    except (DomainError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
