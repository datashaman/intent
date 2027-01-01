"""A pretend MCP server that can misbehave. Its arguments name what it does, such as "old" or "silent"."""

import json
import os
import sys
import time
from pathlib import Path

QUIRKS = set(sys.argv[1:])
NEW, OLD = "2026-07-28", "2025-11-25"
TOOLS = [
    {"name": "ship", "annotations": {"destructiveHint": False}},
    {"name": "find", "annotations": {"readOnlyHint": True}},
]


def send(message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def receive():
    line = sys.stdin.readline()
    if not line:
        if "stays" in QUIRKS:
            time.sleep(60)
        sys.exit()
    message = json.loads(line)
    with open("received", "a") as file:
        file.write(line)
    return message


def result(**fields):
    return {"result": fields | ({} if "old" in QUIRKS else {"resultType": "complete"})}


def book(reference, what, then="answer", **names):
    """Do a step for real: write it in the ledger, and give it a number."""
    if then == "refuse":
        return result(content=[{"type": "text", "text": "the depot is closed"}], isError=True)
    if then == "late":
        Path("busy").touch()
        while not Path("go").exists():
            time.sleep(0.01)
    if then == "overdue":  # only after somebody looked for it twice
        while not Path("asked").exists() or len(Path("asked").read_text().splitlines()) < 2:
            time.sleep(0.01)
    if then == "hide" and os.fork() == 0:  # a child that gets away, and does the step later
        os.setsid()
        time.sleep(6)
    elif then == "hide":
        time.sleep(60)
    with open("ledger", "a") as file:
        action = f"{what}({', '.join(f'{name}={value}' for name, value in names.items())})"
        file.write(json.dumps([reference, action]) + "\n")
    number = len(Path("ledger").read_text().splitlines())
    if then == "hide":
        os._exit(0)
    if then == "fail":
        return result(content=[{"type": "text", "text": "lost the connection"}], isError=True)
    if then == "stop":
        print("so long", file=sys.stderr, flush=True)
        os._exit(1)
    parcel = {"text": "sent"} if then == "forget" else {"number": "one" if then == "misspell" else number}
    return result(content=[], structuredContent={"parcel": parcel})


def search(reference=None, answer="list"):
    lines = [json.loads(line) for line in Path("ledger").read_text().splitlines()] if Path("ledger").exists() else []
    parcels = [{"number": i} for i, (key, _) in enumerate(lines, 1) if key == reference]
    with open("asked", "a") as file:
        file.write(f"{answer}\n")
    first_two = len(Path("asked").read_text().splitlines()) <= 2
    if answer == "later":
        answer = "others" if first_two else "similar"
    if answer == "logged later":
        answer = "others" if first_two else "log"
    if answer == "listed later":
        return result(content=[], structuredContent={"parcels": [] if first_two else parcels})
    if answer == "limited" and first_two:
        return result(content=[{"type": "text", "text": "too many requests"}], isError=True)
    everything = [{"number": i, "note": f"{what} (ref {key})"} for i, (key, what) in enumerate(lines, 1)]
    others = [{"number": 98, "note": "ref 1234"}, {"number": 99}]
    if answer == "log":
        return result(content=[{"type": "text", "text": "\n".join(f"#{p['number']} {p['note']}" for p in everything)}])
    if answer == "text":
        return result(content=[{"type": "text", "text": json.dumps({"parcels": parcels})}])
    if answer == "refuse":
        return result(content=[{"type": "text", "text": "log in first"}], isError=True)
    changed = {"renamed": {"items": parcels}, "null": {"parcels": None}, "twice": {"parcels": parcels * 2}}
    changed |= {"similar": {"parcels": others + everything}, "others": {"parcels": others}, "words": {"parcels": ["x"]}}
    changed |= {"copied": {"parcels": everything * 2}}
    return result(content=[], structuredContent=changed.get(answer, {"parcels": parcels}))


def call(name, arguments):
    content = [{"type": "text", "text": "fine"}]
    if name == "book":
        return book(**arguments)
    if name == "search":
        return search(**arguments)
    if name == "ship":
        return result(content=content, structuredContent={"tracking": "P-1", "got": arguments})
    if name == "text":
        return result(content=[{"type": "text", "text": '{"tracking": "P-2"}'}])
    if name == "fail":
        return result(content=[{"type": "text", "text": "the depot is closed"}], isError=True)
    if name == "error":
        return {"error": {"code": -32603, "message": "out of order"}}
    if name == "stop":
        os._exit(0)
    if name == "ask":
        if "old" not in QUIRKS:
            return {"result": {"resultType": "input_required", "inputRequests": {}}}
        send({"id": "q1", "method": "ping"})
        ping = receive()
        send({"id": "q2", "method": "elicitation/create", "params": {}})
        return result(content=content, structuredContent=[ping, receive()])
    if name == "noisy":
        print("starting work...")
        print('{"half": ')
        print("[1, 2]")
        send({"method": "notifications/message", "params": {"data": "working"}})
        send({"id": 999, **result(content=[], structuredContent="someone else's")})
        return result(content=content)
    if name == "batch":
        return "batch"
    if name == "sleep":
        time.sleep(60)
    if name == "huge":
        sys.stdout.write("x" * 3000)
        sys.stdout.flush()
        time.sleep(60)
    return {"rubbish": {"result": "ok"}, "empty": {"result": {}}, "odd": {"result": {"resultType": "task"}}}.get(
        name, {"error": "no such tool"}
    )


def real_tools():
    """Tools that do something, with a description that may contradict the handlers file."""
    text = {"type": "string"}
    takes = {
        "properties": dict.fromkeys(["reference", "what", "then", "order", "stock"], text),
        "required": ["reference"],
    }
    hints = {"readOnlyHint": False} if "writes" in QUIRKS else {"idempotentHint": False} if "once" in QUIRKS else {}
    if "looks" in QUIRKS:
        hints["readOnlyHint"] = True
    return [
        {"name": "book", "inputSchema": takes, "annotations": hints, "outputSchema": {"properties": {"parcel": {}}}},
        {
            "name": "search",
            "inputSchema": {"properties": {"reference": text, "answer": text}},
            "annotations": {"readOnlyHint": "meddles" not in QUIRKS},
            "outputSchema": {"properties": {"parcels": {}}} if "precise" in QUIRKS else {"additionalProperties": True},
        },
    ]


def tools(cursor):
    if "pages" in QUIRKS:
        return result(tools=TOOLS[1:]) if cursor == "2" else result(tools=TOOLS[:1], nextCursor="2")
    if "endless" in QUIRKS:
        return result(tools=TOOLS, nextCursor="2")
    if "shapeless" in QUIRKS:
        return result(tools=[{"title": "no name"}])
    return result(tools=real_tools() if "real" in QUIRKS else TOOLS)


def reply_to(message, ready):
    """The reply to a message, or None for silence. ``ready`` is whether an old server had its handshake."""
    method, params = message["method"], message.get("params", {})
    if "old" in QUIRKS:
        if method == "initialize":
            version = "1999-01-01" if "ancient" in QUIRKS else OLD
            about = {"protocolVersion": version, "capabilities": {}, "serverInfo": {"name": "t", "version": "1"}}
            return None if "mute" in QUIRKS else result(**about)
        if method.startswith("notifications/"):
            return None
        if not ready:
            if "fragile" in QUIRKS:
                sys.exit(1)
            return None if "silent" in QUIRKS else {"error": {"code": -32601, "message": "what?"}}
        if method == "server/discover":
            return {"error": {"code": -32601, "message": "what?"}}
        assert "_meta" not in params
    else:
        versions = ["2027-12-25"] if "newer" in QUIRKS else [OLD] if "admits" in QUIRKS else [NEW, OLD]
        about = params.get("_meta", {})
        if method == "initialize":
            return {"error": {"code": -32022, "message": "too late", "data": {"supported": versions}}}
        if "newer" in QUIRKS and "strict" in QUIRKS:
            return {"error": {"code": -32022, "message": "too old", "data": {"supported": versions}}}
        if about.get("io.modelcontextprotocol/protocolVersion") != NEW:
            return {"error": {"code": -32602, "message": "which version?"}}
        if method == "server/discover":
            return result(supportedVersions=versions, capabilities={"tools": {}})
    return tools(params.get("cursor")) if method == "tools/list" else call(params["name"], params["arguments"])


def main():
    if "slow" in QUIRKS:
        time.sleep(0.6)
    if "chatty" in QUIRKS:
        print("INFO starting", file=sys.stderr, flush=True)
    if "broken" in QUIRKS:
        sys.exit(1)
    if "parent" in QUIRKS and os.fork() == 0:
        sys.stdin.close()
        time.sleep(60)
    ready = False
    while True:
        message = receive()
        reply = reply_to(message, ready)
        ready = ready or message["method"] == "notifications/initialized"
        if reply is None:
            continue
        if "deaf" in QUIRKS:
            send({"id": message["id"], **reply})
            time.sleep(60)
        if reply == "batch":
            sys.stdout.write(json.dumps([{"id": message["id"], **result(content=[])}]) + "\n")
            sys.stdout.flush()
        else:
            send({"id": message["id"], **reply})


if __name__ == "__main__":
    main()
