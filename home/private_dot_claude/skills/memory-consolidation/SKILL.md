---
name: memory-consolidation
description: Consolidate a project's Claude memory store — merge duplicates, retire stale entries, re-verify what survives, and propose a diff for review. Use when MEMORY.md is over its line cap, when the index has drifted from what sessions actually cite, or on a schedule. Proposes changes; never writes to the store itself.
argument-hint: "[--memory-dir <dir> --transcript-dir <dir>]"
context: fork
agent: general-purpose
background: false
---

# Memory consolidation

Read the memory store as a whole, from outside any one session's task, and propose what should
**leave** it. The store grows on its own — every session can append, nothing demotes — so a pass
whose output is only additions has failed.

## Why this is a separate pass, and not something a session does at the end

The session that did the work is the worst-placed writer of the memory about it. It is optimising
for finishing the task, and it writes the memory as an afterthought from inside one run's view.
That view cannot see that four other entries already say the same thing. Separating the
memory-quality objective from the task-completion objective is the whole point. So the skill runs
as a forked subagent: it sees no conversation, and the store it reads stays out of the invoking
session. Its only input is `$ARGUMENTS`, which step 1 passes to the survey. Its final message is
all the invoking session receives, so that message is the whole proposal, all four headings and
the arithmetic, never a summary.

## Hard rules

- **Propose a diff. Do not write to the store.** Several worktree sessions append to `MEMORY.md`
  concurrently, so a pass that edits it directly races them and can silently drop an entry. The
  homelab repo lost one that way on 2026-08-28. Emit the proposed changes for the operator to
  apply.
- **A run that only appends is a failed run.** Every run reports under all four headings below,
  and `Retire` and `Merge` may not both be empty without an explicit statement of why.
- **Retiring is not deleting.** Move the file to `memory/archive/`. A retired memory that turns
  out to still be true is then one `git mv` back. When a doc or a check owns the claim, name the
  owner in the archived file's frontmatter: `promoted_to: <repo path>[#<heading>]` for a doc
  (`~/…` for a file outside the repo), or `enforced_by: <test node id>` for a check. The owner
  table in `archive/README.md` is built from those keys, so never edit it by hand. The proposal
  ends with the command that rebuilds it:
  `python3 ~/.claude/skills/memory-consolidation/memory_survey.py --write-archive-table`.
- **Never retire on the survey alone.** `unreferenced` means no session cited it in the window,
  not that it is wrong. A fact about a rarely touched system goes unmentioned for a month and is
  still true the moment someone touches that system. Age is a reason to *read* an entry, never a
  reason to drop it.
- **Corroborate before you promote.** One run's learning is a candidate, not a fact. An
  uncorroborated entry is injected into every session and reinforces itself as an instruction
  even when it is wrong. Promote a candidate only on a **second independent occurrence**, or
  after checking it against real evidence: a diff, a log, a passing test, or live system state
  (in the homelab repo, `probe.py`).
- **Escalate a recurring correction down the ladder, not into a longer ledger.** When the same
  correction lands two or three times, move it one rung down: run-local note, memory fact, a
  `CLAUDE.md` rule, an executable check (a test, a pre-commit hook, a Claude Code hook rule). A
  rule a machine enforces beats a paragraph an agent has to remember. Ask whether the entry is a
  class with sibling instances, and whether it should be a lint instead.

## Procedure

### 1. Get the evidence

Run the survey from inside the project whose store you are consolidating. A linked worktree
works: the survey maps it to the primary checkout's memory directory, the same way Claude Code
names it.

```bash
python3 ~/.claude/skills/memory-consolidation/memory_survey.py --transcript-days 30 $ARGUMENTS
python3 ~/.claude/skills/memory-consolidation/memory_survey.py --duplicate-threshold 0.05   # if the default reports none
```

The survey reports the injected cost of the index, dead index links, duplicate index links,
orphans, per-entry last-reference dates, near-duplicate candidates, and archived memories
whose owner no longer resolves. It makes no judgement;
that is this pass. To survey another project's store, pass `--memory-dir` and
`--transcript-dir`. To resolve cited checks against a different checkout, pass `--repo-root`.

The survey judges a cited check or a repo link by the repo's default branch. A path the
default branch deleted reads as dangling or dead although a checkout that lags still holds the
file. The SessionStart hook `memory-upkeep.py` uses the same resolver, so both name the same
paths.

Read its own docstring on what each number is worth. Every one is a proxy: `/context` reports the
real token share and the survey does not, and a transcript scan finds a slug that was *mentioned*,
which is weaker than one that was *acted on*.

The enforcement count recognises the homelab repo's test and validator paths and any
`.claude/hooks/` path. In another project most entries read as `unenforced` unless they cite a
hook, so treat that bucket as unmeasured there rather than as a backlog.

### 2. Read the candidates, not just the survey

For every entry the survey flags, open it. The survey ranks; you decide. Specifically:

- **Dead links**: the index promises a file that is not there. Either restore the file from
  `archive/` or git history, or drop the pointer. This is the one condition that fails the survey.
- **Duplicate links**: the index links one memory file more than once. Keep the better-written
  line and drop the other. A repo doc linked from several lines is not listed: one doc can own
  the claims of several retired memories.
- **Orphans**: a file nothing links to. It is invisible to every session, so it is either worth
  an index line or worth archiving. Leaving it is the one option that is always wrong.
- **Owner gone**: an archived memory's `promoted_to:` or `enforced_by:` key names a path, a
  heading or a test that the default branch no longer has. Find where the claim went and
  re-point the key. When the subject itself was retired, drop the key: the file is history
  with no live owner. A path under `docs/archive/` never counts as an owner.
- **Near-duplicates**: read both bodies. Merge into whichever is better written, keep the
  surviving name, and make the other's `[[links]]` point at it.
- **Unreferenced**: read it and ask whether it is still true. Then treat age as evidence about
  the *index line*, not the entry. A fact worth keeping whose pointer nothing follows may belong
  in an agent's own memory directory instead (see step 4).

### 3. Check what a durable owner should have taken

The escalation ladder is run-local note → memory fact → CLAUDE.md rule → executable check. An
entry that has been cited repeatedly and describes something a machine could enforce is a
candidate for promotion *out* of memory. A test, a pre-commit hook, or a validator rule ends the
entry rather than restating it. Promoting an entry removes its line from the index. That is the
point, and it is the cheapest kind of shrink because nothing is lost.

Lines already marked ENFORCED in `MEMORY.md` are the worked examples: they exist to name the check,
not to carry the fact.

### 4. Check whether an entry has a narrower consumer

An entry read by exactly one agent belongs in that agent's memory directory, not in the index every
session pays for. In the homelab repo, `home-assistant-engineer` is the working example. It sets
`memory: project` in its frontmatter and keeps its own `MEMORY.md` under
`.claude/agent-memory/<agent>/`, which it reads at the start of every run.

Two traps before moving anything:

- **Name the consumer from the skill, not from the topic.** The homelab `homelab-review` skill's
  dated ledgers are read by the *dispatching* session at its priming step, not by the reviewer
  subagents. Moving them into reviewer memory would break priming. Read the skill and find where
  the file is read.
- **A cross-domain file stays put.** Duplicating one into several agent directories reinvents the
  consistency problem this pass exists to fix.

### 5. Emit the proposal

Four headings, always all four, each entry naming the file and the evidence:

```
## Merge
- `a.md` + `b.md` → `a.md` (overlap 0.34; b's second paragraph is the only unique content)

## Retire
- `c.md` → archive/ (superseded by the check in scripts/validate/foo.py, added PR #123)

## Re-verify
- `d.md` — re-read 2026-08-29 against k8s/roles/bar/tasks/main.yml:41; still accurate.

## Promote
- `e.md` → a pytest guard in tests/, cited 6 times in 30d and mechanically checkable
```

`Re-verify` is not filler. An entry nobody has contradicted is not thereby confirmed, and a dated
line saying someone checked it against real evidence is what stops the next pass re-litigating it.
Add the date and the `file:line` you checked against, or leave the entry out of the heading.

Close with the arithmetic: pointer lines before and after, and injected bytes before and after.
A pass that cannot state how much smaller the index got has not finished.

## Cadence

Run it when the SessionStart hook reports the index over its cap, and at each model upgrade
alongside the `scaffolding-delete-pass` skill. A newer model needs fewer of the entries that
exist to compensate for an older one.
