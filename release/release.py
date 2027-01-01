"""The commands behind release.intent: what each step of a release really does.

`python3 release/release.py new v0.5.0` prepares a release. Intent runs the rest (see handlers.toml).
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FULL, SHORT = r"\d+\.\d+\.\d+", r"\d+\.\d+"
# Every place that names the version: the text before it, the version, and the text after it.
PLACES = {
    "intent_runtime/__init__.py": [(r'^__version__ = "', FULL, r'"$')],
    "README.md": [(r"\A# .*\(v", SHORT, r"\)$")],
    "SPEC.md": [
        (r"\A# .* v", SHORT, r" \(draft\)$"),
        (r"^Deliberate limitations of v", SHORT, r":$"),
        (r"^Out of scope for v", SHORT, r" \("),
    ],
}
PLACEHOLDER = "TODO"
CI_POLL = float(os.environ.get("RELEASE_CI_POLL", 15))  # seconds
CI_LIMIT = float(os.environ.get("RELEASE_CI_LIMIT", 1500))  # less than the timeout in handlers.toml


def call(*command, **options):
    """Run a program in the project, without letting it wait for a password nobody can type."""
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    return subprocess.run(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, text=True, **options)


def read(*command):
    result = call(*command, capture_output=True)
    if result.returncode:
        sys.exit(f"{' '.join(command)}: {result.stderr.strip()}")
    return result.stdout.strip()


def do(*command):
    """Like `read`, but what the program says goes to standard error, since standard output is for Intent."""
    result = call(*command, stdout=sys.stderr)
    if result.returncode:
        sys.exit(f"{' '.join(command)}: exit code {result.returncode}")


def committed(path, commit):
    return call("git", "show", f"{commit}:{path}", capture_output=True, check=True).stdout


def bumped(path, commit, tag):
    """The text `path` should have in the release, starting from how it is in `commit`."""
    text = committed(path, commit)
    for before, version, after in PLACES[path]:
        new = tag[1:] if version == FULL else tag[1:].rpartition(".")[0]
        text, count = re.subn(f"(?m)({before}){version}(?={after})", lambda match, new=new: match[1] + new, text)
        if count != 1:
            sys.exit(f"{path}: expected one version after {before!r}, found {count}")
    return text


def other_changes():
    """Changed or new files, apart from those that get a new version."""
    lines = call("git", "status", "--porcelain", "--untracked-files=all", capture_output=True, check=True).stdout
    return [line for line in lines.splitlines() if line[3:] not in PLACES]


def refuse_other_changes():
    if changes := other_changes():
        sys.exit("commit or remove these first:\n" + "\n".join(changes))


# One function for each capability. `release` is its record, as Intent knows it.


def bump(tag, release, step):
    refuse_other_changes()
    if (branch := read("git", "branch", "--show-current")) != "main":
        sys.exit(f"on branch {branch!r}, not main")
    do("git", "fetch", "--quiet", "origin", "main")
    base = read("git", "rev-parse", "HEAD")
    if base != read("git", "rev-parse", "FETCH_HEAD"):
        sys.exit("main is not the same here and on GitHub: push or pull first")
    refuse_taken_tag(tag, base)  # again in `tag`, but now nothing has been changed yet
    current = re.search(r'(?m)^__version__ = "(.*)"$', committed("intent_runtime/__init__.py", base))[1]
    if numbers(tag[1:]) < numbers(current):
        sys.exit(f"{tag} is older than the current version, {current}")
    texts = {path: bumped(path, base, tag) for path in PLACES}
    for path, text in texts.items():
        if (ROOT / path).read_text() not in (text, committed(path, base)):
            sys.exit(f"{path} has other changes: commit or undo them first")
    for path, text in texts.items():
        (ROOT / path).write_text(text)
    return {"release.base": base}


def numbers(version):
    return [int(part) for part in version.split(".")]


def run_check(tag, release, step):
    CHECKS[step["bindings"]["check"]](tag)


def check_tests(tag):
    do("python3", "-W", "error", "-m", "unittest")


def check_specs(tag):
    specs = sorted(
        str(path.relative_to(ROOT)) for top in ("examples", "release") for path in (ROOT / top).rglob("*.intent")
    )
    do("python3", "-m", "intent_runtime", "check", *specs)


def check_notes(tag):
    notes = HERE / tag / "notes.md"
    text = notes.read_text().strip() if notes.exists() else ""
    if not text or PLACEHOLDER in text:
        sys.exit(f"{notes} is not finished")


CHECKS = {"tests": check_tests, "specs": check_specs, "notes": check_notes}


def find_commit(tag, release):
    wanted = f" {release['base']} Version {tag[1:]}"
    for line in read("git", "log", "--format=%H %P %s", f"{release['base']}..HEAD").splitlines():
        if line.endswith(wanted):
            return {"release.commit": line.split()[0]}
    return None


def commit(tag, release, step):
    """Commit the new version, and only that, on top of what was checked."""
    base = release["base"]
    if read("git", "rev-parse", "HEAD") != base:
        sys.exit("there are new commits since the checks: start the release again")
    refuse_other_changes()
    for path in PLACES:
        if (ROOT / path).read_text() != bumped(path, base, tag):
            sys.exit(f"{path} has changed since the checks: start the release again")
    if not read("git", "status", "--porcelain"):
        return {"release.commit": base}  # an earlier try at this release already committed the version
    do("git", "commit", "--quiet", "-m", f"Version {tag[1:]}", "--", *PLACES)
    return find_commit(tag, release)


def find_push(tag, release):
    do("git", "fetch", "--quiet", "origin", "main")
    result = call("git", "merge-base", "--is-ancestor", release["commit"], "FETCH_HEAD")
    if result.returncode > 1:
        sys.exit("could not compare main with GitHub")
    return {} if result.returncode == 0 else None


def push(tag, release, step):
    do("git", "push", "origin", f"{release['commit']}:refs/heads/main")


def wait_for_ci(tag, release, step):
    fields = "status,conclusion,url"
    query = ["gh", "run", "list", "--workflow", "test.yml", "--event", "push"]
    deadline, problem = time.monotonic() + CI_LIMIT, ""
    while time.monotonic() < deadline:
        result = call(*query, "--commit", release["commit"], "--json", fields, capture_output=True)
        runs = json.loads(result.stdout) if result.returncode == 0 else []
        if runs and runs[0]["status"] == "completed":
            if runs[0]["conclusion"] != "success":
                sys.exit(f"CI: {runs[0]['conclusion']}, see {runs[0]['url']}")
            return {"release.ci": runs[0]["url"]}
        # It can take a moment for a run to appear, and a lost connection may come back.
        problem = runs[0]["url"] if runs else result.stderr.strip() or "no CI run has started"
        time.sleep(CI_POLL)
    sys.exit(f"gave up waiting for CI: {problem}")


def tagged_on_github(tag):
    """The commit that has this tag on GitHub, or None."""
    lines = read("git", "ls-remote", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}").splitlines()
    refs = {name: commit for commit, name in (line.split("\t") for line in lines)}
    return refs.get(f"refs/tags/{tag}^{{}}", refs.get(f"refs/tags/{tag}"))


def refuse_taken_tag(tag, commit):
    if (found := tagged_on_github(tag)) not in (None, commit):
        sys.exit(f"{tag} already exists on GitHub, for another commit: {found}")


def find_tag(tag, release):
    return {} if tagged_on_github(tag) == release["commit"] else None


def tag_commit(tag, release, step):
    if find_tag(tag, release) is not None:
        return
    refuse_taken_tag(tag, release["commit"])
    here = call("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", capture_output=True)
    if here.returncode:
        do("git", "tag", "-a", tag, "-m", f"Intent {tag}", release["commit"])
    elif here.stdout.strip() != release["commit"]:
        sys.exit(f"{tag} already exists here, for another commit: {here.stdout.strip()}")
    do("git", "push", "origin", f"refs/tags/{tag}")


def release_on_github(tag):
    result = call("gh", "release", "view", tag, "--json", "url,isDraft", capture_output=True)
    if result.returncode == 0:
        return json.loads(result.stdout)
    if result.stderr.strip() == "release not found":
        return None
    sys.exit(f"gh release view: {result.stderr.strip()}")


def find_publish(tag, release):
    found = release_on_github(tag)
    return {"release.url": found["url"]} if found and not found["isDraft"] else None


def publish(tag, release, step):
    if found := find_publish(tag, release):
        return found
    if release_on_github(tag):
        sys.exit(f"{tag} already exists as a draft: publish or delete it on GitHub")
    do("gh", "release", "create", tag, "--verify-tag", "--title", tag, "--notes-file", str(HERE / tag / "notes.md"))
    return find_publish(tag, release)


COMMANDS = {
    "bump": bump,
    "run_check": run_check,
    "commit": commit,
    "push": push,
    "wait_for_ci": wait_for_ci,
    "tag": tag_commit,
    "publish": publish,
}
# Putting the same version in the files again is fine, so for bump there is nothing to find out.
FIND = {
    "bump": lambda tag, release: None,
    "commit": find_commit,
    "push": find_push,
    "tag": find_tag,
    "publish": find_publish,
}


def new(tag):
    """Make the directory for a release, and show how to run it."""
    if not re.fullmatch(r"v(0|[1-9]\d*)(\.(0|[1-9]\d*)){2}", tag):
        sys.exit(f"{tag!r} is not a version such as v0.5.0")
    directory = HERE / tag
    directory.mkdir(exist_ok=True)
    release = {"base": None, "commit": None, "pushed": False, "ci": None, "tagged": False, "url": None}
    seed = {"Release": {tag: release}, "Check": {name: {"passed": False} for name in CHECKS}}
    (directory / "seed.json").write_text(json.dumps(seed, indent=2) + "\n")
    notes = directory / "notes.md"
    if not notes.exists():
        notes.write_text(f"{PLACEHOLDER}: what is new in {tag}, for people who use it.\n")
    path = directory.relative_to(ROOT)
    intent = f"intent --spec release/release.intent --seed {path}/seed.json --db {path}/release.db"
    print(f"Write the release notes in {path}/notes.md, then run these from the project root.\n")
    print(f"See what will happen:\n  {intent} plan published\n")
    print(f"Commit the version and wait for CI:\n  {intent} run candidate --handlers release/handlers.toml\n")
    print(f"Tag and publish it:\n  {intent} run published --handlers release/handlers.toml")


def main():
    if sys.argv[1:2] == ["new"] and len(sys.argv) == 3:
        return new(sys.argv[2])
    if len(sys.argv) < 2 or sys.argv[1] not in (*COMMANDS, "find"):
        sys.exit("usage: python3 release/release.py new v0.5.0")
    step = json.load(sys.stdin)
    tag, release = step["bindings"]["release"], step["records"]["release"]
    if sys.argv[1] == "find":
        found = FIND[sys.argv[2]](tag, release)
        print("not-done" if found is None else f"done {json.dumps(found)}" if found else "done")
    elif (returned := COMMANDS[sys.argv[1]](tag, release, step)) is not None:
        print(json.dumps(returned))


if __name__ == "__main__":
    main()
