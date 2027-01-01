"""The pretend courier from warehouse.py, this time as an MCP server with three tools.

It goes wrong in the same way: it books the first parcel, and then stops before it can give the tracking number.

A real server would use a library. This one is written out so that the example needs no packages. It only speaks
version 2026-07-28 of MCP: a message on each line of standard input, and an answer to each on standard output.
"""

import json
import sys

from warehouse import load, save

VERSION = "2026-07-28"
TEXT, NUMBER = {"type": "string"}, {"type": "integer"}


def book_parcel(reference, sku, quantity):
    world = load()
    first = not world["parcels"]
    number = f"PARCEL-{len(world['parcels']) + 1}"
    world["parcels"][number] = {"key": reference, "contents": f"{quantity} x {sku}", "cancelled": False}
    save(world)
    if first:
        sys.exit("lost the connection to the courier")
    return {"number": number}


def find_parcels(reference):
    parcels = load()["parcels"].items()
    return {"parcels": [{"number": number} for number, parcel in parcels if parcel["key"] == reference]}


def cancel_parcel(number):
    world = load()
    world["parcels"][number]["cancelled"] = True
    save(world)
    return {}


def schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


TOOLS = {
    book_parcel: {
        "description": "Book a parcel, and get its tracking number.",
        "inputSchema": schema(reference=TEXT | {"description": "Your own reference"}, sku=TEXT, quantity=NUMBER),
        "outputSchema": schema(number=TEXT),
        "annotations": {"readOnlyHint": False, "idempotentHint": False},
    },
    find_parcels: {
        "description": "Find the parcels with your reference.",
        "inputSchema": schema(reference=TEXT),
        "outputSchema": schema(parcels={"type": "array", "items": schema(number=TEXT)}),
        "annotations": {"readOnlyHint": True},
    },
    cancel_parcel: {
        "description": "Cancel a parcel. The courier brings it back.",
        "inputSchema": schema(number=TEXT | {"description": "Its tracking number"}),
        "annotations": {"readOnlyHint": False, "idempotentHint": True},
    },
}


def answer(method, params):
    """The result of a request, or an error."""
    version = params.get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")
    if version != VERSION:
        data = {"supported": [VERSION], "requested": version}
        return {"error": {"code": -32022, "message": "unsupported version of MCP", "data": data}}
    if method == "server/discover":
        result = {"supportedVersions": [VERSION], "capabilities": {"tools": {}}, "ttlMs": 0, "cacheScope": "private"}
    elif method == "tools/list":
        tools = [{"name": tool.__name__, **about} for tool, about in TOOLS.items()]
        result = {"tools": tools, "ttlMs": 0, "cacheScope": "private"}
    elif method == "tools/call":
        tool = next((tool for tool in TOOLS if tool.__name__ == params["name"]), None)
        if tool is None:
            return {"error": {"code": -32602, "message": f"unknown tool: {params['name']}"}}
        try:
            found = tool(**params["arguments"])
            result = {"content": [{"type": "text", "text": json.dumps(found)}], "structuredContent": found}
        except (KeyError, TypeError) as exc:
            result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
    else:
        return {"error": {"code": -32601, "message": f"unknown method: {method}"}}
    return {"result": {"resultType": "complete", **result}}


if __name__ == "__main__":
    for line in sys.stdin:
        message = json.loads(line)
        if "id" in message:  # the others are notifications, which get no answer
            reply = {"jsonrpc": "2.0", "id": message["id"], **answer(message["method"], message.get("params", {}))}
            print(json.dumps(reply), flush=True)
