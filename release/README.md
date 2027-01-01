# Publishing a release

Releases of this project, run by Intent itself. [release.intent](release.intent) says what has to be true, [handlers.toml](handlers.toml) says which command does each step, and [release.py](release.py) has the commands.

You need `git`, and [`gh`](https://cli.github.com/) logged in. Start on `main`, with everything committed and pushed.

```sh
python3 release/release.py new v0.5.0
```

This makes `release/v0.5.0/`, which git ignores. Write the release notes in `notes.md` there. Then use the commands it printed:

1. **`plan published`** shows the steps and does nothing.
2. **`run candidate`** puts the new version in the files, checks everything, commits, pushes to `main` and waits for CI.
3. **`run published`** tags that commit and publishes the release. If you skip step 2, this does all of it.

The stop between 2 and 3 is for you: after it, the release is public.

## If something goes wrong

- **It was interrupted, or the connection dropped:** run the same command again. It finds out what already happened and carries on.
- **The notes were not finished, or CI failed by chance:** finish the notes, or re-run CI on GitHub. Then run the same command again.
- **Something has to be fixed:** commit and push the fix (not the new version numbers, if those are still uncommitted). Then delete `release.db` in the release's directory and run the command again, so that everything is checked again.

## What it does not do

- It changes the version number, but not phrases such as "New since v0.4".
- It does not run Ruff. CI does, before anything is tagged.
