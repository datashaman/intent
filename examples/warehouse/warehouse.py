"""A pretend warehouse and courier, standing in for real systems that Intent knows nothing about.

It goes wrong in two ways on purpose:

- The north warehouse is closed, although Intent's records say it has stock.
- The courier books the first parcel, but the connection drops before it can give the tracking number.

What "really" happened is kept in world.json, or in the file named by WAREHOUSE_WORLD.
"""

import json
import os
import sys
from pathlib import Path

WORLD = Path(os.environ.get("WAREHOUSE_WORLD", "world.json"))


def load():
    return json.loads(WORLD.read_text()) if WORLD.exists() else {"reserved": {}, "parcels": {}}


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
    first = not world["parcels"]
    tracking = f"PARCEL-{len(world['parcels']) + 1}"
    world["parcels"][tracking] = {"key": step["key"], "order": step["bindings"]["order"], "cancelled": False}
    save(world)
    if first:
        sys.exit("lost the connection to the courier")
    print(json.dumps({"order.tracking": tracking}))


def was_shipped(step, world):
    for tracking, parcel in world["parcels"].items():
        if parcel["key"] == step["key"]:
            print("done", json.dumps({"order.tracking": tracking}))
            return
    print("not-done")


def cancel(step, world):
    # The courier knows nothing about orders, only about tracking numbers.
    world["parcels"][step["records"]["order"]["tracking"]]["cancelled"] = True
    save(world)


if __name__ == "__main__":
    commands = {"reserve": reserve, "ship": ship, "was-shipped": was_shipped, "cancel": cancel}
    commands[sys.argv[1]](json.load(sys.stdin), load())
