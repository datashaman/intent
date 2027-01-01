"""A pretend MCP server that can misbehave. Its arguments name what it does, such as "old" or "silent"."""

import json
import os
import sys
import time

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


def call(name, arguments):
    content = [{"type": "text", "text": "fine"}]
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
    if name == "huge":
        sys.stdout.write("x" * 3000)
        sys.stdout.flush()
        time.sleep(60)
    return {"rubbish": {"result": "ok"}, "empty": {"result": {}}, "odd": {"result": {"resultType": "task"}}}.get(
        name, {"error": "no such tool"}
    )


def tools(cursor):
    if "pages" in QUIRKS:
        return result(tools=TOOLS[1:]) if cursor == "2" else result(tools=TOOLS[:1], nextCursor="2")
    if "endless" in QUIRKS:
        return result(tools=TOOLS, nextCursor="2")
    if "shapeless" in QUIRKS:
        return result(tools=[{"title": "no name"}])
    return result(tools=TOOLS)


def main():
    if "slow" in QUIRKS:
        time.sleep(0.6)
    if "broken" in QUIRKS:
        sys.exit(1)
    ready = False
    while True:
        message = receive()
        method, params = message["method"], message.get("params", {})
        if "old" in QUIRKS:
            if method == "initialize":
                version = "1999-01-01" if "ancient" in QUIRKS else OLD
                reply = result(protocolVersion=version, capabilities={}, serverInfo={"name": "t", "version": "1"})
            elif method == "notifications/initialized":
                ready = True
                continue
            elif not ready:
                if "fragile" in QUIRKS:
                    sys.exit(1)
                if "silent" in QUIRKS:
                    continue
                reply = {"error": {"code": -32601, "message": "what?"}}
            else:
                assert "_meta" not in params
                reply = None
        else:
            versions = ["2027-12-25"] if "newer" in QUIRKS else [OLD] if "admits" in QUIRKS else [NEW, OLD]
            about = params.get("_meta", {})
            if method == "initialize":
                reply = {"error": {"code": -32022, "message": "too late", "data": {"supported": versions}}}
            elif "newer" in QUIRKS and "strict" in QUIRKS:
                reply = {"error": {"code": -32022, "message": "too old", "data": {"supported": versions}}}
            elif about.get("io.modelcontextprotocol/protocolVersion") != NEW:
                reply = {"error": {"code": -32602, "message": "which version?"}}
            elif method == "server/discover":
                reply = result(supportedVersions=versions, capabilities={"tools": {}})
            else:
                reply = None
        if reply is None:
            reply = tools(params.get("cursor")) if method == "tools/list" else call(params["name"], params["arguments"])
        if reply == "batch":
            sys.stdout.write(json.dumps([{"id": message["id"], **result(content=[])}]) + "\n")
            sys.stdout.flush()
        else:
            send({"id": message["id"], **reply})


if __name__ == "__main__":
    main()
