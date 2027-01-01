"""CLI for the Intent DSL prototype (Python 3.11+, standard library only)."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .language import DomainError, parse
from .runtime import Journal, achieved, evaluations, plan, run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, default=Path("examples/fulfilment.intent"))
    parser.add_argument("--seed", type=Path, default=Path("examples/fulfilment.seed.json"))
    parser.add_argument("--db", default="intent.db")
    parser.add_argument("--max-states", type=int, default=10000)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("objective")
    sub.add_parser("status")
    sub.add_parser("events")
    args = parser.parse_args()
    try:
        source = args.spec.read_text()
        domain = parse(source)
        seed = json.loads(args.seed.read_text())
        with Journal(args.db, source, domain, seed) as journal:
            revision, state = journal.snapshot()
            if args.command == "plan":
                proposed = plan(domain, state, args.objective, args.max_states)
                output = {
                    "at_revision": revision,
                    "objective": args.objective,
                    "states_examined": proposed.states_examined,
                    "plan": [str(a) for a in proposed.actions],
                }
            elif args.command == "run":
                committed = run(journal, args.objective, args.max_states)
                revision, state = journal.snapshot()
                output = {
                    "revision": revision,
                    "objective": args.objective,
                    "achieved": achieved(domain, state, args.objective),
                    "executed": [str(a) for a in committed],
                    "evaluations": evaluations(domain, state),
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
