---
name: chezmoi-repo-ops
description: "Use in the chezmoi dotfiles repo when a change won't stick (merged but not deployed, a fix came back, `chezmoi diff` clean while the file is wrong), when `bin/gate` or pre-push rejects (node exit 127, shellcheck counts), and after any `bin/land` before `chezmoi apply`."
---

# chezmoi-repo-ops

A change here crosses four hops: source commit → `origin/main` → the primary checkout's
working tree → `$HOME`. `bin/land` moves the second, then runs `bin/land-sync` for the
third. `chezmoi apply` moves the fourth from whatever the third holds. In the two worst
cases `chezmoi diff` reports nothing wrong, so a clean diff is not proof.

Who is allowed to run `land` and `try` — and why you run them rather than print them — is in
the repo's `CLAUDE.md`. This is what to do afterwards.

## After `bin/land`: sync, then deploy

`land` merges by pushing `<branch>:main`, which updates **origin/main only**. The primary
checkout's local `main` stays at the pre-merge commit, and chezmoi reads its source from that
checkout's working tree — so an apply now redeploys pre-merge content and silently reverts what
just landed. `chezmoi diff` is quiet, because deployed and (stale) source genuinely match.

So `land` runs `bin/land-sync` itself once the landing is done and `land.lock` is released.
The sync takes `try.lock`, so a landing waits for an active bench to finish. If `land` exits
3, the branch landed but the sync failed: re-run `bin/land-sync`, not `land`. It runs from
wherever you are, a worktree included:

```sh
bin/land-sync
```

It finds the primary checkout, takes the bench lock, and routes on what that checkout is
actually on, which is what decides the rest. On `main` it fast-forwards that checkout onto
origin/main. Parked on another branch — where `merge --ff-only origin/main` would pull the
landing *into* that in-flight branch — it advances the `main` ref instead, leaves the branch
alone, and prints what a switch back would change under `home/`. A `main` that has diverged
gets a refusal, not a merge commit. `--dry-run` prints the plan.

Syncing the ref still isn't deploying, and `land-sync` deliberately stops short of it. On
`main`, deploy with `chezmoi diff` then `chezmoi apply`, in the same session as the landing. While the checkout sits on a pre-merge
branch, every apply deploys pre-merge content and it looks like the change never landed;
`bin/try --back` (checkout main + apply) is the fix, and it moves `$HOME`, so it is the
operator's to run. `guard-pre-tool-use.sh` denies a plain `chezmoi apply` typed while the
primary checkout is behind the local `origin/main` ref. It does not fetch, so a landing made
from another machine gets past it.

**The tell that the fast-forward didn't happen:** `land` finishes with `worktree still holds
<branch>; from the primary: git worktree remove <path>` and `git worktree list` shows only the
primary. That is a branch created in the primary checkout rather than a worktree — `git
checkout main` there, then `bin/land-sync`.

Done when `bin/deployed <sha> <paths>` reports the commit in HEAD and a clean status on every
host. It reads each host's checkout against origin/main, and runs `chezmoi status` for the
paths, over ssh for the hosts other than the one it runs on. It never fetches or applies.

### Deploying on daniel-server

`land` and `land-sync` move origin/main and daniel-box's checkout only. daniel-server keeps
its own `~/.local/share/chezmoi`, and an apply there without a pull redeploys whatever that
checkout last held and reports success. `homelab-claude-dotfiles-sync` does not cover it: it
runs as the `claude` user and updates only the agent's checkout (re-verified 2026-11-12). To
deploy a landed change on daniel-server, pull first:

```sh
ssh daniel-server 'cd ~/.local/share/chezmoi && git pull --ff-only -q && chezmoi apply <paths>'
```

Confirm the deploy with `bin/deployed <sha> <paths>`, not by the apply's exit status.

### A file deleted from the source stays deployed

`chezmoi apply` writes only what the source declares. A file removed from `home/` becomes
unmanaged and stays where it was deployed, executable if it was before; `chezmoi managed` no
longer lists it. To retire a deployed file, add its `$HOME`-relative path to
`home/.chezmoiremove` in the same PR, under a comment with the date, so the apply deletes it.
Delete in the same PR any block older than 60 days. A path that `.chezmoiignore` matches is a
silent no-op there; the file's header says what to do for those. For a deletion that landed without an entry, run
`chezmoi unmanaged <dir>` on the directory it lived in and `rm` the leftovers. Verify by
listing the target directory, not by the apply's exit code.

A config already read by a running process needs a separate nudge; the deployed file only
reaches *future* shells and servers. For tmux: `tmux -S /tmp/tmux-1000/default set -g <option>`.

## The mirror case: `chezmoi apply --source <worktree>`

Deploying straight from a worktree is the only way to test unlanded config, and it leaves
`$HOME` *ahead* of what the primary checkout can reproduce — so the next plain apply reverts it.
Unlike the stale-source case, `chezmoi diff <path>` against the default source **does** show the
discrepancy, and it is the cheapest proof of what is still unlanded. After an `--source` apply
typed as a Bash command, `bash-write-fanout.sh` runs that diff (encrypted entries and
scripts excluded) and adds it to the context; after one run inside a script, run it yourself.

`~/.claude/settings.json` is generated by a `modify_` script that refuses a dirty tree;
`CLAUDE_SETTINGS_ALLOW_DIRTY=1` renders it for inspection before you commit.

## When the gate fails

`.githooks/pre-push` runs only the signature check and lint. The suite (eval freshness,
instruction quality, the unit tests) is `bin/gate`, which the required CI `gate` job runs; run
it by hand to reproduce a red CI job. Never take the hook's own `git push --no-verify`
suggestion — it bypasses the signing gate too.

- **`FileNotFoundError: [Errno 2] ... 'node'`** under `✗ unit tests (node --test)` is a missing
  interpreter, not a broken suite. Node is installed via **fnm**
  (`~/.local/share/fnm/aliases/default/bin`; there is no `~/.nvm`), and a background job's shell
  starts without it on PATH. Prefix the invocation in the *same* Bash call — an `export` in a
  prior call does not survive, only cwd persists:

  ```sh
  PATH="$HOME/.local/share/fnm/aliases/default/bin:$PATH" ./bin/land
  ```

## Touching an extensionless script

prek types a file as shell by **extension**, or by **shebang — only if the file is executable**.
So an extensionless script needs the `+x` bit *in git* to be linted, and chezmoi's `executable_`
prefix sets the **deployed** mode, not the source mode. A `100644` source deploys as 0755 and
nothing looks broken while it goes unlinted.

Run `shellcheck <file>` directly and **check the exit code**. Do not count findings by grepping
for the `^--^ SC` caret shape — it misses SC1072/SC1073, which emit a single caret, and a pattern
written `-- SC[0-9]+` silently parses as a flag and undercounts. Two related traps: any comment
line starting with the word "shellcheck" parses as a directive, and a `disable=` directive placed
before the first command is file-wide, not scoped.

## Concurrent sessions

Other sessions move this repo constantly, so re-read `git rev-parse HEAD` rather than trusting a
value read a moment earlier. Never `git stash` or reset: the stash stack is shared across
worktrees, so a pop can take another session's changes. The repo's `CLAUDE.md` carries the rest.
