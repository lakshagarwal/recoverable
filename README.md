# recoverable

Undo what your coding agent just wiped.

![An agent runs a script that deletes .env and resets app.py. recoverable says what was lost, and one command brings it back.](assets/demo.gif)

Coding agents run `git reset --hard`, `git clean`, `rm`, and project scripts. Sometimes one deletes uncommitted work that git can't restore.

`recoverable` snapshots your uncommitted work before a shell command runs, then checks afterwards whether anything was lost. Usually nothing is, and it stays silent. Otherwise you and the agent both see:

```
recoverable: that command deleted .env; threw away uncommitted edits to app.py.
To get it back: recoverable undo 3fa9c1
```

Because it diffs file state before and after, it also catches what a script or Makefile deletes.

Works with Claude Code, Codex, and Antigravity on macOS and Linux. Needs only Python 3.9+ and Git 2.31+.

## Install

```bash
git clone https://github.com/lakshagarwal/recoverable.git ~/.recoverable
python3 ~/.recoverable/recoverable.py demo   # optional: test a real loss and undo in a temp folder
python3 ~/.recoverable/install.py
```

If you use Codex, open it, run `/hooks`, and trust both `recoverable` entries. Until you do, Codex ignores both silently.

The installer backs up each agent's settings first, leaves existing hooks alone, and links `recoverable` into `~/.local/bin` (printing the `PATH` line if needed).

- Check: `python3 ~/.recoverable/install.py --check`
- Update: `git -C ~/.recoverable pull && python3 ~/.recoverable/install.py`
- Remove: `python3 ~/.recoverable/install.py --uninstall` (then `recoverable clear` to delete saved copies)

## Getting things back

```bash
recoverable undo              # undo the last loss in this project
recoverable undo notes.txt    # restore one file (run again to step further back)
recoverable undo 3fa9c1       # undo one specific save
recoverable list              # list losses here (--all includes quiet saves)
recoverable stats             # local counts of commands, losses, and undos
```

It restores:

- uncommitted edits, staged or unstaged
- untracked and git-ignored files, including `.env`
- dropped commits and stashes, deleted branches, and removed worktrees
- commits replaced on a remote by a force push (restored to a local branch; never pushes automatically)

Undo skips files you edited after the loss (pass the file path to restore it anyway) and saves whatever it replaces, so you can undo an undo.

## What to expect

Most commands produce no output. Moving, committing, stashing, trashing, or reformatting a file is not a loss, so it discards the snapshot and stays quiet.

It rarely stops a command. I replayed 6,000 shell commands from my own agent sessions, and it would have blocked 2. It only steps in when it cannot save safely first or undo could not fix the damage (such as deleting your home folder or credentials). It never auto-approves commands, so your existing permission rules stay unchanged.

Overhead across both hooks is about 0.25s on commands that can modify files and under 0.1s on commands that skip snapshots. Large repos with many ignored files fall back to a lighter mode automatically if saving takes more than 1.5s.

## What it doesn't do

- It is for accidental mistakes, not an agent trying to bypass it.
- It only covers shell commands, not an agent's built-in edit tool (in Claude Code, `/rewind` undoes edits).
- It cannot undo changes to databases, cloud resources, or containers.
- It skips git-ignored build output like `node_modules` and `dist`.
- Outside a git repository, it only covers files named in the command.

See [DETAILS.md](DETAILS.md) for every command, rule, flag, agent difference, and limit.

## Where your copies are

Everything stays on your machine in `~/.local/state/recoverable` (mode `0700`/`0600`, readable only by your user). Nothing is uploaded, and nothing is written into your repository until you run `undo`.

- Losses expire after 30 days (quiet saves after 7), or sooner past 2 GB.
- Copies are plain text, including files like `.env`. Standalone secret copies are pruned on the next hook run after 24 hours; set `RECOVERABLE_SKIP_SECRETS=1` to skip files matching secret names (see [DETAILS.md](DETAILS.md#secrets)).
- `recoverable clear` deletes all saved copies immediately.

## Found a problem?

If a command loses work and `recoverable` stays silent, open an issue with the reproduction steps. False alarms are worth reporting too.

MIT license.
