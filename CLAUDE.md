# dotfiles (chezmoi source)

Personal, work-agnostic base config, managed by **chezmoi**. **The repo is public** — never
commit work-specific content, secrets, or `.local` files here (guarded in `.chezmoiignore` +
`.gitignore`, and by the gitleaks hook in `.pre-commit-config.yaml`).

The repo has been **public** on GitHub since 2026-09-23, which also makes Actions minutes free.
Being public makes branch rulesets available, and two mirror the server repo's. `Default`
refuses deletion and non-fast-forward pushes on every branch except `renovate/**`, with a
bypass for repository admins, so `bin/land`'s force-push of a rebased branch still goes
through. `main CI gate` requires signed commits and a passing `gate` check on any commit main
moves onto, with no bypass. That second rule is why `bin/land` waits for `gate` on the
pushed head before it fast-forwards main.

Fuller cross-layer map (base + overlay + sandbox + vault) lives in the personal knowledge
vault, `Work/Claude_Code_Setup.md` — not in this repo.

## Layout

- `home/` is the chezmoi source root (`.chezmoiroot`). Files under it deploy to `$HOME`
  (`dot_` → `.`, `private_` → mode 0700, `*.tmpl` → templated, `modify_`/`run_` → scripts).
- Everything **outside** `home/` (this file, `bin/`, `.githooks/`) is repo tooling and
  is **not** deployed.

## Editing rules

- Edit the **source** under `home/`, never the deployed copy in `$HOME`. `chezmoi apply` is
  the trust boundary — changes don't reach `$HOME` until you apply.
- `~/.claude/settings.json` is **generated — do not hand-edit**. It is
  `merge(home/.chezmoitemplates/settings.base.json, optional machine-local work overlay)`
  via `home/private_dot_claude/modify_settings.json.sh.tmpl` +
  `home/dot_local/bin/executable_claude-settings-merge` (arrays concat+dedupe, scalars
  overlay-wins). Permission rules live in `home/.chezmoitemplates/settings.permissions.json`,
  and every other setting in the base template. Change the one that applies, then
  `chezmoi apply`. The base template's `hooks` block is itself generated: a hook registers
  itself in the `# gen-hooks:` block at the
  top of its file under `home/private_dot_claude/hooks/`, and `bin/gen-hooks` renders the
  block (`--check` fails CI on a hand edit or an undeclared hook).
- Every machine has to be reproducible from this repo, so a setup step goes into it, never
  into a one-off install on one host. A CLI tool goes in `home/.chezmoidata/tools.toml`, an
  application in `home/.chezmoidata/packages.toml`, and any other step in a `run_onchange_`
  script under `home/.chezmoiscripts/<os>/`. When a step cannot be codified, such as one
  that needs an interactive login, say so and leave the exact command for the operator.
- Every launchd template under `scheduled/` is rendered from `scheduled/launchd.json`.
  Edit the manifest and run `bin/gen-launchd`, never the template.

## Several sessions work this repo at once

Assume other Claude sessions are in this repo right now, in worktrees under
`.claude/worktrees/`. Both rules below come from incidents, not caution.

- **The stash stack and `.git/config` are shared. Each worktree has its own index.** Never
  `git stash` (even with a pathspec), reset, or otherwise rewrite the index — you will capture
  or destroy work in flight elsewhere. To compare against HEAD, `git show HEAD:<path>`. An
  unexpected `M ` entry or a `git status` that suddenly fails is someone else's work: report
  it, don't repair it.
- **Deployed usually means *ahead*, not stale.** Worktree jobs deploy a build straight to its
  target path to exercise it, and those bytes are the only copy. Read `chezmoi diff <path>`
  before `chezmoi apply`; if the diff *removes* things the source never had, another job owns
  that file — recover it from `.claude/worktrees/*/home/...` and leave it alone. The
  chezmoi apply guard in `guard-pre-tool-use.sh` denies this case, but it only covers what
  chezmoi manages.

Integrate with `bin/land`, which rebases, pushes, and merges the PR under a repo-wide lock so
two sessions can't land onto a main the other is still moving.

**A session that finishes work lands it and deploys it, without asking.** Background jobs
follow the same default. Asking for the change is asking to land and apply it. The sequence:

1. Open the PR, then run `bin/land` yourself. Never print the command for the operator to
   paste back.
2. `land` runs `bin/land-sync`, which moves the primary checkout's `main` onto the landing.
3. Run `chezmoi diff`, read it, then run `chezmoi apply`. The `chezmoi-repo-ops` skill has the
   done-check.

The general rule you carry ("never push to main, force-push, or merge") is about doing those
by hand. `land` is how this repo does them safely: under the lock, through the PR, behind the
`gate` check. If a permission prompt fires on the invocation, that is the confirmation step.
Let it fire, instead of pre-empting it with a command to paste.

Stop and report instead, naming which of these applies:

- The brief says not to merge or not to apply. The brief wins over this default.
- `bin/gate` fails, or `land` refuses. Fix the cause or report it; never bypass the gate.
- `land` exits 3. The branch has landed, so re-run `bin/land-sync`, never `land`.
- `gate` failed because GitHub had no Mac. Most changes land without the Mac test, with a
  warning, and `mac-retry.yml` runs it on main later. A change only that test exercises
  (`bin/lib/mac-only.js`) waits: run the `gh run rerun` command its error prints, then `land`.
- `chezmoi diff` removes content the source never had. Another job owns that file (see above).
- The primary checkout is parked on a bench branch, so an apply would deploy the bench.
  `bin/try --back` is the operator's to run.

To *test* a branch, don't go to its worktree — bring it to the primary checkout with
`bin/try <branch>`, and `bin/try --back` when you're done. It detaches onto the branch, which
git permits even while a worktree still holds it, or fast-forwards main onto it with
`--merge`; then it deploys. Going to the worktree instead is not just inconvenient, it is
wrong: chezmoi reads its source from `~/.local/share/chezmoi`, so an apply from a worktree
needs `--source`, and a plain apply from the primary checkout deploys main rather than the
branch you meant to test. `try` holds its own lock and makes the same refusal
the chezmoi apply guard in `guard-pre-tool-use.sh` does, since that hook matches the Bash
command string and never sees the apply inside a script.

`try` is not part of the default. It moves the primary checkout's HEAD onto a branch that has
not landed and deploys that branch to `$HOME`, which is the operator's live config, so don't
put a branch on the bench on your own initiative. Asked to, though, you run it — `bin/try --dry-run` and
`bin/try --diff` are there for showing what a bench would do, which is a better answer than
handing over a command to paste.
