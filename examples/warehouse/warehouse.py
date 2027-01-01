"""A pretend warehouse and courier, standing in for real systems that Intent knows nothing about.

It goes wrong in two ways on purpose:

- The north warehouse is closed, although Intent's records say it has stock.
- The courier books the first parcel, but the connection drops before it can say so.

What "really" happened is kept in world.json, or in the file named by WAREHOUSE_WORLD.
"""

import json
import os
import sys
from pathlib import Path

WORLD = Path(os.environ.get("WAREHOUSE_WORLD", "world.json"))


def load():
    return json.loads(WORLD.read_text()) if WORLD.exists() else {"reserved": {}, "shipped": {}}


def save(world):
    # Replacing the file in one go means an interruption leaves either the old world or the new one.
    new = WORLD.with_suffix(".new")
    new.write_text(json.dumps(world, indent=2) + "\n")
    new.replace(WORLD)


def reserve(step, world):
    if step["bindings"]["stock"] == "north":
        sys.exit("the north warehouse is closed for stocktaking")
    world["reserved"][step["key"]] = step["bindings"]
    save(world)


def ship(step, world):
    first = not world["shipped"]
    world["shipped"][step["key"]] = step["bindings"]
    save(world)
    if first:
        sys.exit("lost the connection to the courier")


def was_shipped(step, world):
    print("done" if step["key"] in world["shipped"] else "not-done")


if __name__ == "__main__":
    commands = {"reserve": reserve, "ship": ship, "was-shipped": was_shipped}
    commands[sys.argv[1]](json.load(sys.stdin), load())
