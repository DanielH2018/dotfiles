# dotfiles (chezmoi)

The config, tools and setup scripts of every machine I use, managed with
[chezmoi](https://chezmoi.io). Files under `home/` deploy to `$HOME`. Everything else is repo
tooling and deploys nowhere. The repo is public, so it holds no secret and no work content.

| I want to | Go to |
|---|---|
| set up a new machine | [Set up a machine](#set-up-a-machine) |
| restore a machine from nothing | [docs/RESTORE.md](docs/RESTORE.md) |
| change a file in `$HOME` | [Change something](#change-something) |
| add a CLI tool | `home/.chezmoidata/tools.toml` |
| add an application | `home/.chezmoidata/packages.toml` |
| run a systemd user unit | the unit in `home/dot_config/systemd/user/`, and a row in `home/.chezmoidata/units.toml` |
| run any other setup step | a `run_onchange_` script in `home/.chezmoiscripts/<os>/` |
| change a Claude Code setting | `home/.chezmoitemplates/settings.base.json` |
| change a Claude Code permission | `home/.chezmoitemplates/settings.permissions.json` |
| remove a deployed file | delete it from `home/`, and list its path in `home/.chezmoiremove` |
| keep a file off some machines | `home/.chezmoiignore` |
| know why something is the way it is | [docs/](docs/README.md) |

## Set up a machine

On Linux and macOS:

    sh -c "$(curl -fsLS get.chezmoi.io)" -- init --apply --keep-going DanielH2018/dotfiles

The command installs chezmoi if the machine has none. On Windows, start with
[WINDOWS-SETUP.md](home/dot_config/windows-provisioning/WINDOWS-SETUP.md).

It asks three questions:

- **work machine**: adds the work-only config, such as AWS SSO and the 1Password keys. The work
  files themselves are in a second, private repo.
- **profile**: `workstation`, `server` or `minimal`. `minimal` skips the CLI tools.
- **agent user**: yes only for the locked-down Claude user that the homelab repo creates.

With `--keep-going`, one failing setup script does not stop the ones after it. The command still
exits 1, and the next `chezmoi apply` runs the failed script again. The shell config adds the
flag to every later `chezmoi` command.

What the scripts do, by system:

- **Debian, Ubuntu and Fedora**: the CLI tools come from `apt` or `dnf`, and from pinned GitHub
  releases for the tools those do not carry. On a Fedora desktop, scripts also install the
  applications and set up drivers, codecs, snapshots, the firewall and DNS.
- **Another Linux distribution**: only the pinned release binaries are installed. Install the
  packages in `tools.toml` by hand.
- **macOS**: everything comes from `~/Brewfile`. Install [Homebrew](https://brew.sh) first.
- **Windows**: `winget` installs the tools and applications. The Nerd Font goes in for all users,
  which shows one administrator prompt. Restart VS Code afterwards, because its terminal draws
  the font on the client, also over Remote-SSH.

What is left to do by hand is in `~/.config/linux-provisioning/LINUX-SETUP.md` on a Linux desktop,
and in WINDOWS-SETUP.md.

In a clone you push from, run this once:

    bin/install-hook-shim

It installs the pre-push hook, which checks commit signatures and runs the lint hooks. A Claude
Code session in the repo repairs the hook when it starts.

## Machines

| Machine | Profile | What is particular to it |
|---|---|---|
| Fedora desktop | workstation | desktop helpers, wallpaper, trackball and Stream Deck units |
| Windows PC | workstation | Warp, `winget` applications, Windows provisioning |
| work Mac | workstation, work | Brewfile, 1Password commit signing, the work repo on top |
| `daniel-box` | server | most Claude sessions, and the telemetry checks for both servers |
| `daniel-server` | server | needs its own `git pull` before an apply |
| `daniel-pi0` | minimal | the config files, without the tools |

Three things decide what a machine gets: the operating system, the answers above, and for a few
files the hostname. `home/.chezmoiignore` holds the rules for files, and the templates in
`home/.chezmoitemplates/is-*` name the recurring conditions.

## Change something

1. Edit the source under `home/`, never the copy in `$HOME`. `chezmoi source-path <file>` names
   the source, and `chezmoi` without arguments goes to the repo.
2. Read `chezmoi diff`, then run `chezmoi apply`.
3. Commit on a branch, open a pull request, and run `bin/land`. It rebases the branch, waits for
   CI, and moves `main`.
4. On every other machine, run `chezmoi update`, which pulls and applies.

| Command | What it does |
|---|---|
| `bin/gate` | runs the offline checks, which CI runs too, in about two minutes |
| `bin/land` | lands the branch of this worktree through its pull request |
| `bin/land-sync` | moves the primary checkout's `main` onto the landed commit |
| `bin/deployed` | says on which server the landed commit is deployed |
| `bin/try <branch>` | deploys an unlanded branch to test it, and `--back` undoes that |
| `bin/gen-hooks`, `bin/gen-launchd` | write the generated files, and `--check` finds a stale one |
| `bin/skill-usage`, `bin/config-lint` | report unused Claude skills and agents, and drift in `~/.claude` |

Claude sessions follow [CLAUDE.md](CLAUDE.md), which has the rules for several sessions in the
repo at once.

## Map

| Path | What is in it |
|---|---|
| `home/dot_config/shell/` | the shell config bash and zsh share: `env.sh` for every shell, `common.sh` for interactive ones |
| `home/dot_local/bin/` | the commands, each with a description at the top of its file |
| `home/dot_local/share/` | the packages behind the larger commands |
| `home/private_dot_claude/` | Claude Code: instructions, hooks, skills, agents, rules |
| `home/claude-otel/` | the local telemetry stack for a workstation |
| `home/.chezmoiscripts/` | setup scripts, by operating system |
| `home/.chezmoidata/` | the tables those scripts read |
| `home/.chezmoitemplates/` | shared template parts, and the two Claude settings files |
| `scheduled/` | launchd jobs for the Mac, generated from `launchd.json`. Nothing installs them |
| `tests/` | the test suite, in folders by subject. The tests of a single command are at its root |
| `evals/` | tests of the Claude agents, skills and rules with a real model, run by hand |
| `quality/` | the check on the wording of Claude instructions, run by `bin/gate` |
| `docs/` | specs, decisions and the restore steps |

## Commands for Claude sessions

`claude-guard` decides which shell commands a Claude session may run without a question. These
commands give a session a narrow, safe form of something broader:

| Command | What it does |
|---|---|
| `ghread`, `dockq`, `unitq`, `otelq`, `jsonq` | read GitHub, Docker, systemd units, telemetry and JSON, and change nothing |
| `secretq`, `envq` | answer a question about a secret file or the environment without showing a value |
| `dockrun`, `killown`, `gh-rerun-failed` | do Docker work, stop a process or rerun CI within fixed limits |
| `tq` | runs the tests and prints a short result |
| `redproof` | shows that a test fails without the change it covers |
| `cc-wait`, `runlog` | wait for something, and run a command with its output in a log |

## Scheduled on Linux

`home/.chezmoidata/units.toml` names each systemd user unit and the hosts that run it. On the
servers these are `retention-sweep`, which deletes old session files and trims logs,
`claude-transcript-scan`, which looks for credentials in session transcripts, and on `daniel-box`
two telemetry jobs.
