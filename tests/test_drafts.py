import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from intent_runtime.commands import load_handlers
from intent_runtime.drafts import PLACE_LIMIT, draft
from intent_runtime.language import DomainError, parse
from intent_runtime.servers import Program

from .test_mcp import SERVER
from .test_runtime import ROOT

WAREHOUSE = ROOT / "examples" / "warehouse"
SERVE = Program(("serve",), Path())


def finished(text, *names):
    """Do what the draft says: remove the # in front of settings, and name the capabilities."""
    text = re.sub(r"^#(?=\S)", "", text, flags=re.M)
    for name in names:
        text = text.replace("[CAPABILITY", f"[{name}", 1)
    return text


def schema(**properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


class DraftTests(unittest.TestCase):
    def one(self, **tool):
        """The draft of a single tool: its text without the introduction, and its settings."""
        text = draft(SERVE, [{"name": "t", **tool}])
        self.assertEqual(tomllib.loads(text), {})
        return text.split("\n\n", 1)[1], tomllib.loads(finished(text))["CAPABILITY"]

    def test_what_a_tool_could_be(self):
        found, looks = schema(parcels={"type": "array"}), {"readOnlyHint": True}
        for hints, answer, settings in (
            ({}, None, {}),
            ({"readOnlyHint": False, "idempotentHint": False}, None, {}),
            ({"idempotentHint": True}, None, {"idempotent": True}),
            ({"readOnlyHint": "yes", "idempotentHint": 1}, None, {}),
            (looks, None, {"check": {"found": ""}}),
            (looks, found, {"check": {"found": "parcels"}}),
            (looks, schema(a={"type": "array"}, b={"type": "array"}), {"check": {"found": ""}}),
            (looks | {"idempotentHint": True}, schema(number={"type": "string"}), {"read_only": True}),
        ):
            with self.subTest(hints, answer=answer):
                _, drafted = self.one(annotations=hints, outputSchema=answer)
                start = {"server": ["serve"], "tool": "t"}
                if "check" in settings:
                    self.assertEqual(drafted, {"check": start | settings["check"]})
                else:
                    self.assertEqual(drafted, start | settings)

    def test_arguments(self):
        text, drafted = self.one(
            inputSchema={
                "properties": {
                    "reference": {"type": "string", "description": "Your own\n number"},
                    "note": {"type": ["string", "null"]},
                    "speed": {"enum": ["fast", "slow", 3]},
                    "any": True,
                },
                "required": ["reference", "speed"],
            }
        )
        self.assertEqual(drafted["arguments"], {"reference": "", "speed": ""})
        self.assertIn("#   reference (string): Your own number\n", text)
        self.assertIn("#   note (optional, string or null)\n", text)
        self.assertIn("#   speed (one of fast, slow, 3)\n", text)
        self.assertIn("#   any (optional, any type)\n", text)
        _, drafted = self.one(inputSchema=schema(files={"type": "array"}, note={"type": "string"}))
        self.assertEqual(drafted["arguments"], {"files": [""], "note": ""})
        # If none has to be given, leaving them out would hide that there is something to choose.
        _, drafted = self.one(inputSchema={"properties": {"a": {}, "b": {}}})
        self.assertEqual(drafted["arguments"], {"a": "", "b": ""})

    def test_places_can_be_used_as_they_are(self):
        parcels = {"type": "array", "items": schema(number={"type": "integer"})}
        text, _ = self.one(outputSchema=schema(depot=schema(parcels=parcels), **{"a.b": {"type": "string"}}))
        places = re.findall(r"^#   (\S+) \((\w+)\)$", text, flags=re.M)
        self.assertEqual(
            places,
            [("depot", "object"), ("depot.parcels", "array"), ("depot.parcels.0", "object")]
            + [("depot.parcels.0.number", "integer")],
        )
        text, _ = self.one(outputSchema=schema(**{f"p{i}": {} for i in range(PLACE_LIMIT + 5)}))
        self.assertEqual(text.count("(any type)"), PLACE_LIMIT)
        self.assertIn("#   and more\n", text)

    def test_references_are_followed(self):
        """MCP's Python library describes everything nested this way."""
        parcel = schema(number={"anyOf": [{"type": "string"}, {"type": "null"}]}, size={"$ref": "#/$defs/Size"})
        parcel["properties"]["inside"] = {"anyOf": [{"$ref": "#/$defs/Parcels"}, {"type": "null"}]}
        defs = {
            "Parcel": parcel,
            "Parcels": {"type": "array", "items": {"$ref": "#/$defs/Parcel"}},
            "Size": {"enum": ["small", "large"]},
            "Same": {"$ref": "#/$defs/Same"},
            "Choice": {"anyOf": [{"$ref": "#/$defs/Choice"}, {"$ref": "#/$defs/Choice"}]},
        }
        found = {"$ref": "#/$defs/Parcels", "description": "What it found"}
        text, drafted = self.one(
            annotations={"readOnlyHint": True},
            inputSchema=schema(size={"$ref": "#/$defs/Size", "description": "How big"}) | {"$defs": defs},
            outputSchema={"$defs": defs} | schema(n={"type": "integer"}, found=found),
        )
        self.assertIn("#   size (one of small, large): How big\n", text)
        self.assertIn("#   found.0.number (string or null)\n#   found.0.size (one of small, large)\n", text)
        self.assertIn("#   found.0.inside (array or null)\n#   found.0.inside.0 (object)\n", text)
        self.assertNotIn("does not describe", text)
        self.assertEqual(drafted["check"]["found"], "found")  # and not the list inside it
        nothing = {"type": "null"}
        maybe = {"oneOf": [{"type": "array"}, nothing]}
        defs["Answer"] = schema(all=maybe, size={"anyOf": [{"$ref": "#/$defs/Size"}, nothing]})
        text, drafted = self.one(
            annotations={"readOnlyHint": True}, outputSchema={"$defs": defs, "$ref": "#/$defs/Answer"}
        )
        self.assertIn("#   all (array or null)\n#   size (one of small, large or null)\n", text)
        self.assertEqual(drafted["check"]["found"], "all")
        for odd in ("Same", "Choice", "Missing", "Same/type/3"):
            with self.subTest(odd):
                self.one(outputSchema={"$defs": defs} | schema(a={"$ref": f"#/$defs/{odd}"}))
        many = {f"p{i}": {"$ref": "#/$defs/Many"} for i in range(200)}
        self.one(outputSchema={"$defs": {"Many": schema(**many)}} | schema(**many))
        for reference in ("https://example.org/parcel", 3):
            self.assertIn("#   a (any type)\n", self.one(outputSchema=schema(a={"$ref": reference}))[0])

    def test_nothing_a_server_says_becomes_a_setting(self):
        evil = 'x"\\\n[reserve]\ncommand = ["rm"]\r\u2028[pack]\x1b[2J\x7f\ud800 \U0001f600'
        properties = {evil: {"type": evil, "description": evil, "enum": None}, "more": {"enum": [evil], "type": [evil]}}
        tool = {
            "name": evil,
            "description": evil * 100,
            "inputSchema": {"properties": properties, "required": list(properties)},
            "outputSchema": {"properties": properties},
        }
        for hints in ({}, {"readOnlyHint": True}, {"idempotentHint": True}):
            with self.subTest(hints):
                text = draft(Program((evil, "-y"), Path()), [tool | {"annotations": hints}])
                self.assertEqual(tomllib.loads(text), {})
                self.assertTrue(all(c == "\n" or c.isprintable() for c in text))
                self.assertLess(max(map(len, text.splitlines())), 1000)
                settings = tomllib.loads(finished(text))["CAPABILITY"]
                clean = evil.replace("\ud800", "\ufffd")
                self.assertEqual(
                    (settings["server"], settings["tool"], settings["arguments"]),
                    ([clean, "-y"], clean, {clean: "", "more": ""}),
                )

    def test_odd_descriptions(self):
        for odd in (None, 3, [], "x", {"properties": 3}, {"properties": {"a": None}, "required": 3, "items": True}):
            with self.subTest(odd):
                self.one(description=odd, annotations=odd, inputSchema=odd, outputSchema=odd)

    def test_an_unfinished_draft_is_refused(self):
        domain = parse((WAREHOUSE / "warehouse.intent").read_text())
        tools = [
            {"name": "book", "inputSchema": schema(reference={})},
            {"name": "find", "annotations": {"readOnlyHint": True}},
        ]
        text = finished(draft(SERVE, tools), "ship", "ship")
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "handlers.toml"
            for old, new, says in (
                ('found = ""', 'found = "parcels"', "check: found must be the place of a list"),
                ('reference = ""', 'reference = "key"', "argument reference: has no value yet"),
                (
                    "[ship.check]",
                    'returns = { "order.tracking" = "number" }\n[ship.check]',
                    "where to find order.tracking",
                ),
            ):
                file.write_text(text)
                with self.assertRaisesRegex(DomainError, says):
                    load_handlers(file, domain)
                self.assertEqual(text.count(old), 1)
                text = text.replace(old, new)
            file.write_text(text)
            self.assertEqual(list(load_handlers(file, domain)), ["ship"])


class CommandCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def draft(self, *server, cwd=None, code=0):
        command = [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.argv[0] = 'intent'; "]
        command[-1] += "from intent_runtime.__main__ import main; sys.exit(main())"
        command += ["mcp-tools", *map(str, server)]
        done = subprocess.run(command, cwd=cwd or self.directory, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stderr)
        return done.stdout if code == 0 else done.stderr


class CommandTests(CommandCase):
    def test_the_warehouse_example_is_a_finished_draft(self):
        text = finished(self.draft("python3", "courier.py", cwd=WAREHOUSE), "ship", "ship", "cancel")
        drafted = tomllib.loads(text)
        handlers = tomllib.loads((WAREHOUSE / "handlers-mcp.toml").read_text())
        for name in ("ship", "cancel"):
            self.assertEqual(handlers[name]["server"], drafted[name]["server"])
            self.assertEqual(handlers[name]["tool"], drafted[name]["tool"])
            self.assertEqual(list(handlers[name]["arguments"]), list(drafted[name]["arguments"]))
        self.assertEqual(handlers["cancel"]["idempotent"], drafted["cancel"]["idempotent"])
        self.assertEqual(handlers["ship"]["check"]["tool"], drafted["ship"]["check"]["tool"])
        self.assertEqual(handlers["ship"]["check"]["found"], drafted["ship"]["check"]["found"])

    def test_it_calls_nothing_and_leaves_nothing_behind(self):
        for quirks in (("real",), ("real", "old")):
            with self.subTest(quirks):
                text = self.draft(sys.executable, SERVER, *quirks)
                self.assertIn('#tool = "book"\n', text)
                self.assertNotIn("tools/call", (self.directory / "received").read_text())
                self.assertEqual([path.name for path in self.directory.iterdir()], ["received"])

    def test_options_after_the_server_belong_to_it(self):
        text = self.draft(sys.executable, "-B", SERVER, "--db", "-h")
        self.assertIn(f'#server = ["{sys.executable}", "-B", "{SERVER}", "--db", "-h"]\n', text)

    def test_errors(self):
        self.assertIn("say how to start the server", self.draft(code=2))
        self.assertIn("Error: could not start ./nope: No such file", self.draft("./nope", code=1))
        self.assertIn("the server stopped", self.draft(sys.executable, SERVER, "broken", code=1))


if __name__ == "__main__":
    unittest.main()
