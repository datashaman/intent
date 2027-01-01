"""Publishes pretend releases with release/release.intent and its commands.

Each scenario has its own small repository with a local `origin`, and a `gh` that only writes files, so nothing
here can reach GitHub. Scenarios spend their time waiting for other programs, so they run side by side.
"""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import intent_runtime

ROOT = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")
MAJOR, MINOR, PATCH = (int(part) for part in intent_runtime.__version__.split("."))
SHORT = f"{MAJOR}.{MINOR + 1}"
NEXT = f"v{SHORT}.0"
BUMPED = ["README.md", "SPEC.md", "intent_runtime/__init__.py"]
RUN_URL = "https://ci.example/1"

# The run that `gh run list` shows is missing at first, then busy, then there is a network error, then it is over.
FAKE_GH = f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

world, args = Path(os.environ["WORLD"]), sys.argv[1:]

def option(name):
    return args[args.index(name) + 1]

def missing(*command):
    return subprocess.run([{GIT!r}, "-C", str(world / "origin.git"), *command], capture_output=True).returncode

if (world / "offline").exists():
    sys.exit("error connecting to api.github.com")
if args[:2] == ["run", "list"]:
    assert option("--workflow") == "test.yml" and option("--event") == "push"
    if missing("merge-base", "--is-ancestor", option("--commit"), "main"):
        print("[]")
        sys.exit()
    counter = world / "polls"
    polls = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(polls + 1))
    if polls == 0:
        print("[]")
    elif polls == 1:
        print(json.dumps([dict(status="in_progress", conclusion="", url={RUN_URL!r})]))
    elif polls == 2:
        sys.exit("connection reset")
    else:
        print(json.dumps([dict(status="completed", conclusion=(world / "ci").read_text(), url={RUN_URL!r})]))
elif args[:2] == ["release", "view"]:
    release = world / f"release-{{args[2]}}"
    if not release.exists():
        sys.exit("release not found")
    print(release.read_text())
elif args[:2] == ["release", "create"]:
    release = world / f"release-{{args[2]}}"
    assert "--verify-tag" in args
    if missing("rev-parse", "--verify", f"refs/tags/{{args[2]}}"):
        sys.exit("tag does not exist")
    if release.exists():
        sys.exit("already exists")
    notes = Path(option("--notes-file")).read_text()
    release.write_text(json.dumps(dict(url=f"https://release.example/{{args[2]}}", isDraft=False, notes=notes)))
    if (world / "offline-after-create").exists():
        (world / "offline").touch()
        sys.exit("connection reset")
else:
    sys.exit(f"unexpected: gh {{args}}")
"""

# Stands in for `python3`, so that one step can go wrong: a file such as trap-crash-after-push, holding a number,
# strikes the nth time that step runs. $PPID is Intent.
FAKE_PYTHON = f"""#!/bin/bash
if [ "$1" = release.py ]; then
  for trap in "$WORLD"/trap-*-"$2"; do
    [ -e "$trap" ] || continue
    left=$(cat "$trap")
    if [ "$left" -gt 1 ]; then echo $((left - 1)) > "$trap"; continue; fi
    rm "$trap"
    case "$trap" in
      */trap-crash-before-*) kill -9 $PPID; exit 1 ;;
      */trap-crash-after-*) "{sys.executable}" "$@"; kill -9 $PPID; exit 1 ;;
      */trap-lost-*) "{sys.executable}" "$@" > /dev/null; kill -9 $$ ;;
    esac
  done
fi
exec "{sys.executable}" "$@"
"""


class World:
    def __init__(self, directory, tag=NEXT):
        self.path, self.work, self.tag = Path(directory), Path(directory) / "work", tag
        programs = self.path / "bin"
        programs.mkdir()
        for name, text in {"gh": FAKE_GH, "python3": FAKE_PYTHON}.items():
            (programs / name).write_text(text)
            (programs / name).chmod(0o755)
        config = "[user]\nname = Test\nemail = test@example.com\n[gc]\nauto = 0\n[maintenance]\nauto = false\n"
        (self.path / "gitconfig").write_text(config)
        (self.path / "ci").write_text("success")
        self.env = os.environ | {
            "WORLD": str(self.path),
            "PATH": f"{programs}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(self.path / "gitconfig"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "RELEASE_CI_POLL": "0.02",
            "RELEASE_CI_LIMIT": "60",
        }

        ignored = shutil.ignore_patterns("__pycache__", "v*", "*.db*", "world.json")
        for name in ("intent_runtime", "examples", "release"):
            shutil.copytree(ROOT / name, self.work / name, ignore=ignored)
        for name in ("README.md", "SPEC.md", ".gitignore"):
            shutil.copy(ROOT / name, self.work / name)
        (self.work / "tests").mkdir()
        (self.work / "tests/__init__.py").touch()
        (self.work / "tests/test_small.py").write_text(
            "import pathlib, unittest\n\n\nclass Small(unittest.TestCase):\n"
            "    def test_it(self):\n        self.assertFalse(pathlib.Path('broken').exists())\n"
        )
        self.git("init", "-q", "--bare", "-b", "main", str(self.path / "origin.git"), cwd=self.path)
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.path / "origin.git"))
        self.save("Start")
        self.start = self.head()
        self.new()

    def git(self, *command, cwd=None):
        result = subprocess.run([GIT, *command], cwd=cwd or self.work, env=self.env, capture_output=True, text=True)
        assert result.returncode == 0, (command, result.stderr)
        return result.stdout.strip()

    def commit(self, message, *paths, cwd=None):
        self.git("add", *(paths or ["-A"]), cwd=cwd)
        self.git("commit", "-q", "-m", message, cwd=cwd)

    def save(self, message, *paths, cwd=None):
        self.commit(message, *paths, cwd=cwd)
        self.git("push", "-q", "origin", "main", cwd=cwd)

    def head(self):
        return self.git("rev-parse", "HEAD")

    def origin(self, ref="main"):
        """What `ref` is on the pretend GitHub, or an empty string."""
        return self.git("for-each-ref", "--format=%(objectname)", f"refs/heads/{ref}", f"refs/tags/{ref}", cwd=self.hub)

    @property
    def hub(self):
        return self.path / "origin.git"

    def elsewhere(self):
        """Another clone with a commit that is not pushed yet."""
        clone = self.path / "elsewhere"
        self.git("clone", "-q", str(self.hub), str(clone), cwd=self.path)
        (clone / "elsewhere").touch()
        self.commit("Elsewhere", cwd=clone)
        return clone

    def script(self, *args):
        command = [sys.executable, "release/release.py", *args]
        return subprocess.run(command, cwd=self.work, env=self.env, capture_output=True, text=True)

    def new(self):
        """Prepare the release, or prepare it again from the beginning."""
        self.directory.mkdir(exist_ok=True)
        (self.directory / "release.db").unlink(missing_ok=True)
        result = self.script("new", self.tag)
        assert result.returncode == 0, result.stderr
        self.notes("Good things.\n")

    @property
    def directory(self):
        return self.work / "release" / self.tag

    def notes(self, text):
        (self.directory / "notes.md").write_text(text)

    def intent(self, *args):
        place = f"release/{self.tag}"
        options = ["--spec", "release/release.intent", "--seed", f"{place}/seed.json", "--db", f"{place}/release.db"]
        command = [sys.executable, "-m", "intent_runtime", *options, *args]
        return subprocess.run(command, cwd=self.work, env=self.env, capture_output=True, text=True)

    def run(self, expected=0, says="", objective="published"):
        # A step that outlives a killed run holds the lock for a moment.
        with open(self.directory / "release.db.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
        result = self.intent("run", objective, "--handlers", "release/handlers.toml")
        assert result.returncode == expected, (result.returncode, result.stdout, result.stderr)
        assert says in result.stderr, (says, result.stderr)

    def trap(self, kind, step, turn=1):
        (self.path / f"trap-{kind}-{step}").write_text(str(turn))

    def sprung(self):
        return not list(self.path.glob("trap-*"))

    def nothing_public(self):
        assert self.origin(self.tag) == "" and not (self.path / f"release-{self.tag}").exists()

    def published(self, commits=1):
        """Check the finished release, and return its commit."""
        assert self.git("cat-file", "-t", self.origin(self.tag), cwd=self.hub) == "tag"
        commit = self.git("rev-parse", f"{self.tag}^{{commit}}", cwd=self.hub)
        subjects = self.git("log", "--format=%s", f"{self.start}..{commit}").splitlines()
        assert subjects.count(f"Version {self.tag[1:]}") == commits, subjects
        assert f'__version__ = "{self.tag[1:]}"' in self.git("show", f"{commit}:intent_runtime/__init__.py")
        page = json.loads((self.path / f"release-{self.tag}").read_text())
        assert page["notes"] == "Good things.\n"
        assert self.git("status", "--porcelain") == ""
        state = json.loads(self.intent("status").stdout)["state"]["Release"][self.tag]
        assert (state["commit"], state["ci"], state["url"]) == (commit, RUN_URL, page["url"]), state
        return commit


SCENARIOS = {}


def scenario(*cases):
    """Register a function that gets a directory, once for each case, as a test."""

    def register(function):
        for case in cases or [()]:
            words = [function.__name__, *(str(getattr(part, "__name__", part)) for part in case)]
            name = re.sub(r"\W+", "_", "_".join(words)).strip("_")
            assert name not in SCENARIOS, name
            SCENARIOS[name] = (function, case)
        return function

    return register


@scenario()
def release_in_two_stages(directory):
    world = World(directory)
    world.run(objective="candidate")
    world.nothing_public()
    assert world.origin() == world.head() != world.start
    assert world.git("show", "--name-only", "--format=").splitlines() == BUMPED
    assert f"(v{SHORT})" in (world.work / "README.md").read_text().splitlines()[0]
    spec = (world.work / "SPEC.md").read_text()
    for text in (f"v{SHORT} (draft)\n", f"limitations of v{SHORT}:\n", f"Out of scope for v{SHORT} ("):
        assert text in spec, text
    world.run()
    assert world.published() == world.head()
    world.run()  # nothing left to do
    world.published()


@scenario((f"v{MAJOR}.{MINOR}.{PATCH + 1}", BUMPED[2:]), (f"v{MAJOR}.{MINOR + 10}.0", BUMPED))
def other_versions(directory, tag, files):
    world = World(directory, tag)
    world.run()
    world.published()
    assert world.git("show", "--name-only", "--format=").splitlines() == files


@scenario()
def not_a_version(directory):
    world = World(directory)
    for tag in ("1.2.3", "v1.2", "v1.2.3-rc1", "v1.2.3\n", "v01.2.3", "../v1.2.3"):
        assert world.script("new", tag).returncode == 1, tag


STEPS = [("bump",), ("run_check",), ("run_check", 3), ("commit",), ("push",), ("wait_for_ci",), ("tag",), ("publish",)]


@scenario(*((kind, *step) for kind in ("crash-before", "crash-after") for step in STEPS))
def interrupted(directory, kind, *step):
    world = World(directory)
    world.trap(kind, *step)
    world.run(-9)
    assert world.sprung()
    world.run()
    world.published()


@scenario(*STEPS)
def lost_answer(directory, *step):
    world = World(directory)
    world.trap("lost", *step)
    if step[0] in ("commit", "push", "tag", "publish"):
        world.run()  # found out what happened
    else:
        world.run(1)
        world.run()  # did it again
    assert world.sprung()
    world.published()


@scenario()
def github_is_unreachable_after_publishing(directory):
    world = World(directory)
    (world.path / "offline-after-create").touch()
    world.run(3)
    world.run(3)
    (world.path / "offline").unlink()
    world.run()
    world.published()


@scenario()
def ci_fails_by_chance(directory):
    world = World(directory)
    (world.path / "ci").write_text("failure")
    world.run(1, f"CI: failure, see {RUN_URL}")
    world.nothing_public()
    (world.path / "ci").write_text("success")
    world.run()
    world.published()


@scenario()
def ci_finds_a_mistake(directory):
    world = World(directory)
    (world.path / "ci").write_text("failure")
    world.run(1)
    (world.work / "fix").touch()
    world.save("Fix")
    (world.path / "ci").write_text("success")
    world.new()
    world.run()
    assert world.published() == world.head()  # the fix, without a second version commit
    assert world.git("log", "-1", "--format=%s") == "Fix"


@scenario()
def tests_find_a_mistake(directory):
    world = World(directory)
    (world.work / "broken").touch()
    world.save("Break")
    before = world.head()
    world.run(1, "AssertionError")
    assert world.head() == world.origin() == before
    (world.work / "broken").unlink()
    world.save("Fix", "broken")
    world.new()
    world.run()
    world.published()


@scenario()
def started_again_after_publishing(directory):
    world = World(directory)
    world.run()
    before = world.published(), world.origin(NEXT)
    world.git("tag", "--delete", NEXT)  # as on another computer
    world.new()
    world.run()
    assert (world.published(), world.origin(NEXT)) == before


@scenario()
def unfinished_notes(directory):
    world = World(directory)
    world.notes("TODO: write this\n")
    world.run(1, "is not finished")
    assert world.head() == world.start
    world.notes("Good things.\n")
    world.run()
    world.published()


def new_file(world):
    (world.work / "new.py").touch()


def edited_file(world):
    with open(world.work / "README.md", "a") as file:
        file.write("More.\n")


def other_branch(world):
    world.git("checkout", "-q", "-b", "topic")


def unpushed_commit(world):
    new_file(world)
    world.commit("New")


def unpulled_commit(world):
    world.git("push", "-q", "origin", "main", cwd=world.elsewhere())


def taken_tag(world):
    clone = world.elsewhere()
    world.git("tag", NEXT, cwd=clone)
    world.git("push", "-q", "origin", NEXT, cwd=clone)


@scenario(
    (new_file, "new.py"),
    (edited_file, "README.md has other changes"),
    (other_branch, "not main"),
    (unpushed_commit, "push or pull"),
    (unpulled_commit, "push or pull"),
    (taken_tag, "already exists on GitHub"),
)
def refuses_to_start(directory, change, reason):
    world = World(directory)
    change(world)

    def look():
        texts = [(world.work / name).read_text() for name in BUMPED]
        return texts, world.git("status", "--porcelain"), world.head(), world.origin()

    before = look()
    world.run(1, reason)
    assert look() == before


@scenario()
def refuses_an_older_version(directory):
    world = World(directory, "v0.0.1")
    world.run(1, "older than the current version")
    assert world.git("status", "--porcelain") == ""


@scenario((new_file, "new.py"), (edited_file, "since the checks"), (unpushed_commit, "since the checks"))
def refuses_to_commit_what_was_not_checked(directory, change, reason):
    world = World(directory)
    world.trap("crash-before", "commit")
    world.run(-9)
    change(world)
    head = world.head()
    world.run(1, reason)
    assert world.head() == head and world.origin() == world.start


@scenario()
def someone_pushes_first(directory):
    world = World(directory)
    world.trap("crash-before", "push")
    world.run(-9)
    unpulled_commit(world)
    theirs = world.origin()
    world.run(1)
    assert world.origin() == theirs
    world.nothing_public()


@scenario()
def someone_pushes_afterwards(directory):
    world = World(directory)
    world.trap("crash-after", "push")
    world.run(-9)
    unpulled_commit(world)
    world.run()
    assert world.published() == world.head() != world.origin()


@scenario()
def someone_takes_the_tag(directory):
    world = World(directory)
    world.run(objective="candidate")
    taken_tag(world)
    theirs = world.origin(NEXT)
    world.run(1, "already exists on GitHub")
    assert world.origin(NEXT) == theirs


@scenario()
def someone_makes_a_draft(directory):
    world = World(directory)
    draft = json.dumps({"url": "https://release.example/draft", "isDraft": True})
    page = world.path / f"release-{NEXT}"
    page.write_text(draft)
    world.run(1, "already exists as a draft")
    assert page.read_text() == draft


@unittest.skipUnless(GIT, "needs git")
class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pool = ThreadPoolExecutor(min(6, os.cpu_count() or 1))
        cls.addClassCleanup(cls.pool.shutdown, cancel_futures=True)
        cls.results = {name: cls.pool.submit(cls.play, *SCENARIOS[name]) for name in SCENARIOS}

    @staticmethod
    def play(function, case):
        with tempfile.TemporaryDirectory() as directory:
            function(directory, *case)


for _name in SCENARIOS:
    setattr(ReleaseTests, f"test_{_name}", lambda self, name=_name: self.results[name].result())


if __name__ == "__main__":
    unittest.main()
