# Details

Behavior reference for [README.md](README.md).

## Commands

- `recoverable undo [id-or-path ...]`:
  - With no arguments, settles any stale saves for the current repository or folder, then undoes the newest reported save that has not been undone yet.
  - Accepts multiple arguments, mixing save IDs (full `YYYYMMDD-HHMMSS-xxxxxx` or the 6-character suffix) and file or directory paths. Save IDs take precedence over paths.
  - Passing a file path searches all saves (including quiet saves), newest first. Running it again steps further back instead of bouncing between two versions, unless you edited the file since the last undo. If no differing copy exists for a missing tracked file, it suggests `git restore <path>`.
  - Undo runs steps in order: `HEAD`, branches, worktrees, stashes (oldest-first to keep stack order), force-push branches, repo tree, then standalone files.
  - Every undo saves whatever it is about to overwrite and prints a second `recoverable undo <id>` command so you can undo the undo.
  - Full undo will not overwrite work done after the loss: files edited or re-staged since the command are skipped (pass the file path directly to restore one; there is no `--force` flag). If `HEAD` moved since, it leaves `HEAD` alone and prints a `git branch recovered-<short> <short>` command. If a branch moved on, it creates `<name>-recovered-<short>`. If a worktree path is now non-empty, it refuses to overwrite it.
  - Symlink safety: undo never writes or deletes through a symlink that replaced a folder inside a repo (it saves and unlinks the symlink instead). If a repo root, worktree path, or ancestor directory is now a symlink pointing somewhere else, undo refuses to touch it.
  - If one step fails during a full undo, the remaining steps still run and the save is still marked undone; the output prints `recoverable undo <id>` so you can retry.
  - If your current directory was deleted, `recoverable` falls back to `$PWD` or tells you to `cd` elsewhere and pass a save ID or absolute path.
- `recoverable list [--all]`: lists reported saves (and running saves that have already reported a loss) for the current repo or folder, plus a count of hidden saves. `--all` shows saves across all folders, including quiet saves, and works even if the current directory was deleted. Marks saves that `(may still be running)` or were `(undone)`.
- `recoverable show <id>`: shows the save's age, triggering command label, git ref/stash/push steps, up to 200 paths, and on-disk location.
- `recoverable clear [id] [--days N]`:
  - `recoverable clear` wipes all saves, shared git object stores, origin ledgers, and repo timing notes immediately. It leaves `stats.log` and in-flight `pending/` files intact.
  - `recoverable clear <id>` deletes that save directory right away. Today's shared git object store stays until the next day (or until you run `recoverable clear` with no ID).
  - `recoverable clear --days N` deletes saves older than `N` days.
- `recoverable stats`: prints local totals from `~/.local/state/recoverable/stats.log` (shell commands per agent, commands saved, losses reported, undos, commands stopped, and hook failures). `stats.log` stores only dates, agent names, actions, and counts, never commands or paths, and auto-compacts past 1 MiB.
- `recoverable check "<command>"`: previews what the pre-command hook would do without saving or running anything. Exits `0` to allow, `2` to ask or block, `1` if the current directory is missing.
- `recoverable demo`: runs a real loss (`git checkout . && rm notes.txt`) and real undo in a throwaway temporary repository, then removes it.

## Installer and agents

`python3 ~/.recoverable/install.py` auto-detects installed agents and accepts:

- `--harnesses claude,codex,antigravity`: configure only the listed agents (required if none of `~/.claude`, `~/.codex`, `~/.gemini`, or T3 Code's Antigravity config directories exist yet).
- `--dry-run`: print planned JSON and symlink changes without writing anything.
- `--check`: verify Python 3.9+, Git 2.31+, each config file, stale or missing hooks, a live `trash-empty` smoke test, and whether each agent has sent commands. Exits `1` if Codex is configured but has never sent a command (untrusted hooks).
- `--uninstall`: remove `recoverable` hooks and the `~/.local/bin/recoverable` symlink (only if it points at this checkout or a broken `recoverable.py` link). Saved copies in `~/.local/state/recoverable` are kept until you run `recoverable clear`.
- `--python <path>`: set the Python 3.9+ executable explicitly. By default, the installer avoids active virtualenvs, version-pinned paths, and pyenv/asdf shims, preferring a steady system `python3`, and rejects wrapper scripts.

Config files and safety:

- Hooks are written to `~/.claude/settings.json` (Claude Code), `~/.codex/hooks.json` (Codex), `~/.gemini/config/hooks.json` (Antigravity), and any `~/.t3/userdata/providers/antigravity/*/config/hooks.json` (Antigravity inside T3 Code).
- Before editing a config file, the installer resolves symlinks (so dotfile symlinks stay intact), writes a mode-`0600` timestamped backup (`*.recoverable-backup-*`), runs a preflight smoke test, and replaces the file atomically while preserving its permissions. It refuses to edit malformed JSON or an Antigravity `recoverable` entry owned by another program, and repairs stale hook paths if you moved the checkout.
- The installer links `~/.local/bin/recoverable` to `recoverable.py` (without overwriting an unrelated file) and prints the `export PATH` line if `~/.local/bin` is not on your `PATH`.

Differences across agents:

| Behavior | Claude Code | Codex | Antigravity |
| --- | --- | --- | --- |
| Hook events | `PreToolUse`, `PostToolUse`, `PostToolUseFailure` | `PreToolUse`, `PostToolUse` | `PreToolUse`, `PostToolUse` |
| Tool matcher | `Bash` | `Bash` (also accepts `shell`, `exec_command`) | `run_command` |
| Ask prompts | Asks user | Blocks and tells agent to let you run it (Codex hooks cannot prompt) | Asks user (`force_ask`) |
| Pre-command warnings | Shown before command | Shown before command | Buffered until after command |
| Agent-only notes | Hidden from user (`additionalContext` only) | Hidden from user (`additionalContext` only) | Appended to command output |
| Edit-tool origin tracking | `Write` tool in session log | `apply_patch` (`*** Add File:`) in session log | Shell `>` redirections only |
| Extra setup | None | Run `/hooks` in Codex and trust both entries | None |

## When it speaks up and when it stays quiet

Content counts as lost when it is no longer in your working tree (including moved or renamed files), index, `HEAD`, any commit reachable from local branches, remotes, or tags, the top 30 stashes, or git's `autostash` files (`rebase-merge/autostash`, `rebase-apply/autostash`, `MERGE_AUTOSTASH`).

Silent (snapshot discarded, nothing kept):

- Moving, renaming, committing, stashing, or moving files to Trash (`trash`, `trash-put`, `gio trash`, including via `find`/`fd`/`xargs`/`parallel`). If a trash-only command fails or is unconfirmed, `recoverable` verifies the file actually landed in `~/.Trash` or `~/.local/share/Trash/files` and reports a loss if it cannot confirm.
- Overwriting a file while keeping all previous text in order (ignoring whitespace, quotes, commas, semicolons, and brackets up to 2 MiB; line order above 2 MiB), or moving a text file to a named destination while keeping at least 50% of its words.
- Overwriting binary files (NUL byte in the first 8,000 bytes) or log/test-runner files (listed below).
- Discarding an untouched git merge-conflict file whose contents still match raw `git merge-file` output.
- Branch or `HEAD` updates where every reflog move since the command started is a normal rewrite (`commit`, `rebase`, `pull`, `merge`, `cherry-pick`, `revert`, or `am`).

Quiet saves (nothing reported, old version kept for 7 days via `recoverable list --all` and `recoverable undo <id>`):

- In-place shell edits that keep at least 50% of the text, or rewrites of a file modified within the last 30 minutes, or rewrites of any git-ignored non-secret file, or overwrites of files larger than 64 MiB. Secret files are exempt: losing any distinct line is always reported.
- Formatting-only reverts to a committed version and permissions-only changes.
- Deleted log, temporary, PID, test-runner, and coverage files: `*.log`, `*.log.*`, `*.tmp`, `nohup.out`, `*.pid`, `pid`, `error-context.md`, `.last-run.json`, `test-failed-*.png`, `test-finished-*.png`, `trace.zip`, `junit.xml`, `lcov.info`, `coverage.xml`, `.coverage`, `.coverage.*`.
- Earlier drafts whose changes survive in a newer version: branches deleted after a squash merge (up to 200 changed files checked), popped stashes whose edits remain on disk or in a newer commit, commits soft-reset to disk, or staged versions replaced by newer edits.
- Clean 2-parent automatic merges with no conflicts (fewer than 500 unique commits; octopus merges are reported), pull-request refs (`refs/pull`, `refs/pulls`, `refs/pr`, `refs/prs`, `refs/review`, `refs/reviews`, `refs/merge-requests`, `refs/changes`), and detached `HEAD` commits that were only checked out (`checkout:`, `reset:`, `clone:` in the reflog).

Agent's own scratch files:

- When an agent deletes, by name, a file that it provably created in the same session and nobody edited afterwards, only the agent gets the undo note (unless the same command also caused a real loss).
- Proof is strict: either a truncating shell redirect (`>`, `>|`, `&>`, not `>>`) whose nanosecond mtime still matches verbatim, or a new-file entry in the Claude Code (`Write`) or Codex (`apply_patch` `*** Add File:`) session log within 1 second of the file's mtime (log scan capped at 1.5s). Deleting via an indirect script, editing afterwards, or overwriting never qualifies.
- Agent-only notes are dropped if a command only settles later as a stale background job.

Multiple agents in one project:

- A loss is reported once, by the agent whose command most likely caused it (checking up to 40 recent saves across sessions within a 10-minute pending window and recording safe moves/trashes in a 1-day `put-away` ledger).

## When it steps in before a command

Recognized delete and bulk tools: `rm`, `unlink`, `rimraf`, `del`, `del-cli`, `gio remove`, `trash`, `trash-put`, `gio trash`, `trash-empty`, `trash-rm`, `shred`, `srm`, `rsync --delete`/`--del`, `find`, `gfind`, `fd`, `fdfind`, `xargs`, and `parallel`.

Asks first (blocked with a message on Codex, which cannot prompt):

- Deleting your home folder or any ancestor (`/`), `recoverable` itself (`~/.recoverable`), or its saved copies (`saves/` and `git/` inside the store).
- Deleting any of 16 top-level folders in `$HOME` directly (`Desktop`, `Documents`, `Downloads`, `Library`, `Pictures`, `Movies`, `Music`, `Public`, `Applications`, `.config`, `.local`, `.claude`, `.agents`, `.codex`, `.gemini`, `.recoverable`). Files inside them do not trigger this check.
- Deleting anything inside credential folders (`.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.password-store`, `.config/gcloud`, `Library/Keychains`) or agent config/skill/memory paths under `.claude`, `.agents`, `.codex`, and `.gemini`.
- Deleting `.git` internal data (except stale `.lock` files older than 10 seconds) or deleting a whole main git repository (`.git` directory, not in a temp folder and not nested inside another repo; linked worktrees and submodules are saved without asking).
- Explicit deletes (`rm`, etc.) outside `$HOME` unless the targets are inside a git repository (not the repo root) or a temporary folder.
- Moving sensitive paths to Trash (`/`, `$HOME`, top-level system dirs like `/etc`, the 16 top-level `$HOME` dirs, credentials, `.git`, `recoverable`'s own files, or a whole main repo), emptying Trash (`trash -e`/`--empty`, `trash-empty`, `trash-rm`), or running `shred`/`srm` outside temporary folders.
- Bulk deletes under protected paths, `rsync --delete` targeting a remote/unresolvable destination or a git repo root without excluding `.git`, and any delete or destructive git command where saving the target failed.

Blocks (with instructions on how to rewrite the command):

- Unparseable commands or shell pipes (`| sh`, `| bash`, `eval`, `source`) containing `rm`/`unlink`/`shred`/`srm` when not inside a saved git repository.
- Delete commands whose target cannot be resolved (unknown variables, command substitutions, `>200` expansions, unknown cwd), except when the literal prefix stays inside a saved git repo or temp folder. Recursive deletes like `rm -rf ~/repo/$DIR` still block if an empty variable would target the repo root.
- Bulk deletes (`find -delete`, `xargs rm`, etc.) outside a git repository and outside temporary folders, or with an unresolvable starting path or cwd.
- Destructive git commands (`reset --hard`/`--merge`, `clean` without `-n`, `checkout` without `-b`/`--orphan`, `restore` on the worktree, `switch -f`/`--discard-changes`/`-C`, `branch -D`/`-M`/`-C`/`-f`, `stash drop`/`clear`, `worktree remove`) when `--git-dir`, `--work-tree`, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, or `GIT_COMMON_DIR` is used, or when the working directory is unknown.

Timeout and error fallback:

- Each hook has an 8s save budget and a 9s internal limit. The agent's hook runner times out at 15s.
- If the pre-command hook errors or times out, ordinary commands still run with a warning, while commands matching `rm`, `unlink`, `rimraf`, `rsync`, `shred`, `-delete`, or `git` with `reset|clean|checkout|restore|switch|stash|branch|worktree` ask first (or block on Codex).
- If the post-command comparison errors or times out, `recoverable` keeps the entire pre-command snapshot as a loud save and prints the undo command.

## Force pushes

- Checked only when the agent runs `git push` directly (not inside a script) with `--force`, `--force-with-lease`, `--force-if-includes`, `+refspec`, `:branch`, `--delete`, `--mirror`, `--prune`, or `-f`/`-d` (ignored with `-n`/`--dry-run`).
- Resolves remote (`pushRemote`, `pushDefault`, branch remote, or `origin`) across up to 2 push URLs and 50 branches, using non-interactive timeouts (`BatchMode=yes`, 3s `ls-remote`, 4s `fetch`; respects `GIT_SSH_COMMAND` if set) and falling back to local `refs/remotes/` if offline.
- Fetches unfetched remote commits directly into the private store without touching `origin/*`, so `--force-with-lease` keeps working accurately.
- Stays silent if someone else pushed, if the change is cherry-pick equivalent, or if you only amended or rebased your own local commits. Otherwise reports dropped commits (naming up to 3 other authors) and deleted remote branches.
- `recoverable undo` puts the replaced commits on a local branch (`<branch>-before-push-<short>`) and prints the exact `git push` command (with `--force-with-lease` when the branch still exists). It never pushes anything itself.

## Limits, fast paths, and exceptions

- Fast path (commands that skip snapshots): before loading full snapshot logic, commands in the skip list return in ~30ms. This includes standard inspection tools, `mkdir`, `touch`, `chmod`, `kill`, `pkill`, `ssh`, `open`, `launchctl`, non-destructive `git` subcommands (`add`, `init`, `clone`, `remote`, `tag`, `config`, `archive` without `-o`, plain `fetch`, non-force `push`, `branch`/`stash`/`worktree` list/show), read-only `docker`/`npm`/`kubectl`/`gh`/`aws` queries, and strictly read-only inline `python -c` / `node -e` snippets. Because `git add` and `git tag` are not watched, staging over a previous staged draft or moving/deleting a tag is not saved.
- Temporary folders and one-shot secrets: `/tmp`, `$TMPDIR`, and macOS `/private/tmp`, `/var/folders`, and `/private/var/folders` are excluded outside git repos (and throwaway git repos inside temp folders with no remote are skipped). One-time secret files under `~/.t3/userdata/secrets` are never copied.
- Outside a git repository: saves only files and directories named in the command, skips symlinks deleted on their own, and can miss files deleted inside a script. Skips `__pycache__`, `node_modules` (beside `package.json` or inside copied directories), and standard cache directories (`~/Library/Caches`, Xcode `DerivedData`, `~/.cache`, `~/.npm/_cacache`, `~/.gradle/caches`).
- Inside a git repository:
  - Skips git-ignored build and cache directories (`node_modules`, `.next`, `dist`, `build`, `target`, `.venv`, `__pycache__`, `vendor`, `coverage`, `.cache`, `Pods`, and similar) and generated files (`.DS_Store`, `*.pyc`, `*.tsbuildinfo`, `*.o`, `*.class`), except secret filenames.
  - Inside untracked directories, skips 24 tool/cache directories (`node_modules`, `.venv`, `__pycache__`, `.cache`, `.next`, `.terraform`, etc.), while still saving `vendor`, `coverage`, `dist`, and `build` unless git ignores them.
  - Saves tracked `assume-unchanged`/`skip-worktree` files and non-LFS clean-filtered files; pins branches and up to 200 stashes before `git gc`, `git prune`, or `git reflog expire`.
  - Folder permissions (such as `0700`) inside a repo are not saved.
- Nested repositories and submodules: covered when named or entered, up to 6 repositories saved per command (walk capped at 4,000 directories or 0.75s; plain clones with remotes, clean trees, and no unpushed work are skipped; if plain-clone checks exceed 1.5s or there are >4 linked worktrees / >20 non-plain nested repos, it falls back to copying the parent directory).
- Size and count caps:
  - Repo files up to 10 MiB go into the private git object store (capped at 60 MiB / 10,000 small files, prioritizing tracked and untracked files before ignored files; ignored directories with >500 files are copied whole).
  - Larger files and named copies use instant copy-on-write clones on macOS, Btrfs, and XFS, or hard links elsewhere (up to 64 GiB and 100,000 files; real byte-for-byte copies cap at 200 MiB; unpushed local commit history packs cap at 16 MiB).
  - Untracked files that exceed the 60 MiB / 10,000-file tree cap cannot be compared against a stash and are reported as deleted if stashed.
  - If a kept save uses more than 1 GiB, the post-command note reminds you of its size and prints `recoverable clear <id>`.
- Hard links and binary files:
  - Databases and other binary files are protected from deletion, not from in-place edits.
  - On filesystems without copy-on-write clones, hard links survive deletion or atomic replacement, but not a program writing into the file in place. If a hard-linked copy is modified in place, undo refuses to restore it (and reports a loss if a non-log text file older than 30 minutes shrank by more than half). On `ENOSPC` during restore, undo falls back to hard-linking from the saved copy.
- Large-project light mode: if saving a repo takes more than 1.5 seconds and it had >500 ignored files or a whole-copied ignored directory, non-secret ignored files are skipped for the next hour (except before deletes or destructive git commands). Light-mode secret scanning inside ignored directories skips build caches and stops after 0.7s, so secrets deep inside a huge ignored tree can be missed.
- Parser limits: shell parsing caps nested subshells/`eval`/`sh -c` at depth 5, tracked working directories (`cd` / dynamic path matching) at 6, brace/`for`/`seq` expansions at 200, and saved path lists at 500. In `xargs -I{} sh -c 'cd {} && git reset --hard'`, inner `cd` targets are not statically known, so other repositories are not saved first.
- Background and long-running commands: commands using `&`, background flags, or running past an agent's async wait window are watched for up to 1 hour. After the first minute, `recoverable` re-checks pending commands (at most once per minute per command, 3s scan budget) whenever the agent runs another non-read-only command, or immediately when you run `recoverable list` / `recoverable undo` (2s threshold for non-running stale saves). Running `recoverable undo` on a still-running save stops watching it.

## Copies, secrets, and settings

Storage and retention:

- Stored in `~/.local/state/recoverable` (mode `0700` dirs, `0600` files).
- Pruning runs at most once per hour when a save commits (or immediately if a single save exceeds 100 MiB, or on `recoverable clear`).
- Losses are kept for `RECOVERABLE_KEEP_DAYS` (default 30 days) and quiet saves for up to 7 days. After 24 hours, saves beyond the newest 300 losses or 500 quiet saves are dropped.
- Past `RECOVERABLE_MAX_MB` (default 2048 MiB): pass 1 drops individual saves over 1 MiB, largest first, protecting saves under 24 hours old unless free disk space is below `min(5 GiB, 10% of disk)`; pass 2 drops oldest daily git object stores (never dropping today or yesterday).

### Secrets

- Recognized by filename: `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `*.keystore`, `*.jks`, `credentials*.json`, `service-account*.json`, `*.kdbx`, `.npmrc`, `.pypirc`, `.netrc`.
- Exempt template and CA bundle names: `.env.example`, `.env.sample`, `.env.template`, `.env.dist`, `.env.defaults`, `cacert.pem`, `ca-certificates.pem`, `ca-bundle.pem`, `roots.pem`, `cert.pem`.
- Standalone and uncommitted secret files are stored as plain file copies (never hard-linked and never placed in the shared git object store) and are deleted on the next hourly prune after 24 hours.
- Unless `RECOVERABLE_SKIP_SECRETS` is enabled, dropped commits, branches, stashes, and force-pushed commits are kept whole in the daily git object store, so any secret committed inside them stays until that save and object store expire (up to 30 days).
- Setting `RECOVERABLE_SKIP_SECRETS` to `1`, `true`, or `yes` stops copying secrets everywhere, with three side effects: (1) secret blobs are stripped from saved commits/stashes, so restoring a dropped commit fails if git has already garbage-collected it; (2) unfetched force-pushed commits containing secrets are not saved (a warning is shown); (3) undo refuses to overwrite an existing secret file in the way because it cannot back it up first.

Environment variables (set where your agents start, such as `~/.zshrc`):

| Variable | Effect | Default |
| --- | --- | --- |
| `RECOVERABLE_SKIP_SECRETS` | Set to `1`, `true`, or `yes` to never copy secret files | off |
| `RECOVERABLE_KEEP_DAYS` | Retention days for reported losses | `30` |
| `RECOVERABLE_MAX_MB` | Space cap in MiB for saved copies and object stores | `2048` |
| `RECOVERABLE_HOME` | Directory where copies and `stats.log` are stored | `~/.local/state/recoverable` |
| `GIT_SSH_COMMAND` | Respected for force-push remote checks (defaults to `ssh -oBatchMode=yes -oConnectTimeout=3` when unset) | unset |

## Other agents

Adapters are small Python modules ([adapters/claude.py](adapters/claude.py), [adapters/codex.py](adapters/codex.py), [adapters/antigravity.py](adapters/antigravity.py)). Any coding agent with pre- and post-shell hooks can be added. Pull requests are welcome.

## Tests

```bash
python3 -B -W error -m unittest discover -s tests -v
```

The test suite runs 287 tests, including [tests/test_undo.py](tests/test_undo.py), which runs 122 destructive commands in throwaway repositories, undoes each one, and checks files, permissions, staged changes, branches, stashes, and undo-of-undo (listing 4 partial-restore cases such as an in-progress merge). [tests/test_random.py](tests/test_random.py) runs randomized single- and multi-agent command sequences to check for silent losses and false alarms; `python3 -m tests.test_random 60` runs fresh random seeds for 60 seconds.
