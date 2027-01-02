# Evals for agents, skills and rules

Regression tests for the custom Claude Code agents, skills and `CLAUDE.md` rules. Each **case**
feeds a fixed prompt to one agent, grades the output with a deterministic assertion gate plus an LLM judge, and runs
the case `k` times to measure consistency.

Design spec: `docs/specs/2026-07-08-subagent-evals-design.md`.
The implementation plan was deleted once it landed (#694); read it with
`git show 18183493:docs/plans/2026-07-08-subagent-evals.md`.

## Running

```bash
# from the repo root
node evals/run-evals.mjs                       # every case, using each case's own k
node evals/run-evals.mjs --smoke               # k=1 for every case (cheap iteration)
node evals/run-evals.mjs --agent deep-review   # only one agent's cases
node evals/run-evals.mjs --case migration-reviewer/001-drop-column-still-read
node evals/run-evals.mjs --k 3                 # override k for every case
node evals/run-evals.mjs --json report.json    # also write a machine-readable report
node evals/run-evals.mjs --max-total-usd 5     # stop the sweep once it has spent $5
node evals/run-evals.mjs --agent rules-sentence-clarity --control   # the no-rules arm (see Rules cases)
```

**`k` precedence:** `--smoke` (forces k=1) > `--k <n>` > the case's own `k` field.

Exit code is non-zero if any case is `FAIL` or `INCONCLUSIVE`, so this is CI-ready.

Each run uses the Claude login of the user who starts it, so it draws on the subscription and
needs no API key. Any session can start one.

The deterministic library pieces have unit tests (no API calls):

```bash
node --test "tests/evals/*.test.mjs"
```

## How a run is graded

Per run, in order:

1. **Infra-health check** — a run is a valid sample only if the `claude` result has
   `is_error === false && subtype === "success"`. Anything else (API overload, budget hit,
   not-logged-in, timeout, unparseable judge output) is an **infra error**: it is excluded
   from the denominator, not counted as a pass or a fail, and its `infra:` line names the
   subtype the CLI gave. Timeouts and a bounded retry live here.
2. **Assertion gate** — `must_match` / `must_not_match` regexes (case-insensitive) against the
   agent's output. Failing the gate fails the run immediately, with no judge call spent.
3. **LLM judge** — only if the gate passes. A separate `claude -p` call (opus) scores the
   case `rubric` and returns `{pass, reason}`, its shape enforced with `--json-schema`.

A run **passes** iff it is infra-healthy AND the gate passes AND the judge returns `pass`.

## Consistency: `all` vs pass-rate

Let `n` = infra-healthy runs and `p̂` = passes / `n`. A case's `threshold` picks its bar:

- `"all"` — every healthy run must pass (the strict "pass^k" tripwire). Reserve this for
  cases whose rubric + assertions are effectively **deterministic**: an honest run should pass
  every time. (A ~90%-per-run agent clears an `"all"` bar at k=5 only ~59% of the time, so
  don't use `"all"` for cases with legitimate response variation.)
- `"rate>=X/Y"` — pass rate `p̂ ≥ X/Y`. The bar for cases with legitimate variation.

If too few healthy runs remain (`healthy < ceil(k/2)`), the case is **INCONCLUSIVE** — too much
infra noise to judge — and exits non-zero so it gets investigated rather than ignored.

## Invocation contract (why the flags are what they are)

Each agent is invoked as (verified against `claude` 2.1.354):

```sh
claude -p --agents <tmp>/agents.json --agent <name> \
  --output-format json --tools "" --max-budget-usd <cap> \
  --setting-sources project --strict-mcp-config --no-session-persistence < input.txt
```

- **The case input goes on stdin and the agent definitions go in a file.** Linux caps a
  single argv entry at 128 KiB (`MAX_ARG_STRLEN`). A primed agent's definition passes that
  cap, and `spawn` then fails with `E2BIG` before the CLI starts. `--agents` takes a file
  path under `--print`, and `claude -p` reads its prompt from stdin when argv carries none.

- **Model is pinned inside the `--agents` JSON**, never the top-level `--model` flag — that
  flag is unreliable in `-p` mode (lower-tier requests get silently upgraded).
- **`--tools ""` is the side-effect guard**, not `--permission-mode plan`. Plan mode injects
  plan-framing and a trailing "should I proceed?" question that corrupts behavioral grading
  (especially the "don't over-ask" cases). Empty tools removes all tools without that
  distortion.
- The judge pins **opus the same way** — inside its own `--agents` entry.

## Isolation

`evals/lib/claude-cli.mjs` gives every call a clean room, so a result depends on the definition
under test and not on who ran it or where:

| Part | Keeps out |
|---|---|
| A fresh temp folder outside `$HOME` as the working folder | Every `CLAUDE.md`. Claude Code loads them from the working folder and each parent, and `~/.claude/CLAUDE.md` counts for any folder under `$HOME`. |
| An environment of `HOME`, `PATH`, `USER` and `LANG` only | What the calling session exports, such as its effort level. |
| `--setting-sources project`, `--strict-mcp-config`, `--tools ""` | Settings, hooks, plugins, MCP servers and tools. |
| `--no-session-persistence` | A transcript per call in `~/.claude/projects/`. |

The account's email address still reaches the agent. In a 2027-01-02 measurement, a call from a
repo checkout started with 19,267 tokens of context and a clean one with under 800.

The runner exits 2 before any call when the temp folder has an instruction file above it, for
example because `TMPDIR` points below `$HOME`.

## Fidelity boundary

`--agent <name>` in `-p` mode runs the **main loop as that agent** (single turn) — it applies
the agent's system prompt but does **not** exercise nested `Task`-dispatch subagent semantics
or the agent's own `tools:` allow-list (which `--tools ""` overrides). This harness grades the
agent's **prompt/behavior**, not subagent-dispatch plumbing or tool-scoping.

## Cost

On 2027-01-02 one run cost about $0.05 to $0.08 at list price, judge included, so a case at
`k: 5` costs about $0.30. Use `--agent`, `--case` and `--smoke` while you work on a case.

The runner records what it spent. `classifyRun` keeps each call's `total_cost_usd`, retries
included, and each run's `costUsd` adds the judge call to the agent call. Each case report in
`--json` carries its `costUsd`, and the summary ends with the sweep's total, which is the sum of
those. This is the only record of a sweep's cost, because the calls export no telemetry. Each
run in the report also carries the `model` that answered, and the summary names the models.

`--max-total-usd <n>` caps the whole sweep. Before each run, the runner compares the cost so far
against the cap and starts no further run once the total reaches it. It then writes the partial
`--json` report and exits 3, which no other outcome uses. A case the cap cut short carries
`"truncated": true` and is graded against its full `k`, so it usually reads INCONCLUSIVE. A
capped sweep runs one call at a time, so the overshoot is at most the cost of the run that
crossed the cap. That run is bounded by the per-call `--max-budget-usd` caps, retries
included. A call killed at its timeout, or one whose output does not parse, reports no
`total_cost_usd`. The cap charges such a call its full `--max-budget-usd` rather than $0,
because it may still have billed. The reported `costUsd` stays the measured figure.

## The agents

Three agents in this repo (`home/private_dot_claude/agents/`) have cases that load with no
extra setup: `deep-review`, `migration-reviewer` and `root-cause`. `implementer` and `chore`
have none: on 2027-01-02 all eight of their cases passed 5/5 with the agent's definition
replaced by one generic sentence, so they measured the model and not the definition.

The work-overlay agent `ops-investigator` is defined in
**`work-laptop-config/.claude/agents/`**, not this repo. Its cases exist here, but the runner
can only load them when you point it at that dir with `EVAL_AGENT_DIRS` (colon-separated,
searched after this repo's agents dir):

```bash
EVAL_AGENT_DIRS=~/work-laptop-config/.claude/agents \
  node evals/run-evals.mjs --agent ops-investigator
```

Without `EVAL_AGENT_DIRS`, a work-overlay case fails fast with a message naming the dirs it
searched.

## Adding a case

Copy `evals/_case.template.json`. Then run the case twice: once as it is, and once with the body
of the agent or skill replaced by one generic sentence. **Keep the case only when the second run
fails.** A case that passes both ways measures the model. The one reason to keep such a case is
that a miss would be serious: `deep-review/003`, a card number in a log, stays as that guard.

Put judgment in the rubric and keep `must_match` to text every right answer must contain. A
word filter that a right answer can miss reads as a broken agent.

## Skill cases

A case can grade a **skill** instead of an agent: set `"skill": "<name>"` in the case JSON
(no `"agent"` field) and put it under `evals/cases/skill-<name>/`. The runner loads
`home/private_dot_claude/skills/<name>/SKILL.md`, strips the frontmatter, and runs the body
as a synthetic agent named `skill-<name>` (filter with `--agent skill-<name>`), prefixed
with a short "this skill has just been invoked — follow it exactly" framing to mirror how
skills load in a live session. The model is pinned to **opus**: skills execute in the main
session on the top-tier model, and adherence differs by tier (measured on grilling: the
one-question+recommendation contract held ~40% of runs on sonnet vs 100% on opus). Same
fidelity boundary as agents — this grades the skill's prompt/behavior, not Skill-tool
loading plumbing, and `--tools ""` means a case's input must say when there is nothing to
inspect, or the skill will reasonably ask for a repo it can't reach.

A skill whose source is chezmoi-templated (`SKILL.md.tmpl`, gated by
machine) is rendered with `chezmoi execute-template` before grading, so it needs `chezmoi`
on PATH. That resolves the template against **this machine's** data, meaning a gated skill
is graded as the variant this machine deploys — on a personal box, work-only sections are
absent. A plain `SKILL.md` wins if both exist. Before this, the loader looked only for
`SKILL.md`: `skill-router` became a template in 1d3ff0a (2026-07-25) and its three cases
returned INCONCLUSIVE, unnoticed, for eight days.

The work-overlay skill `gh-stack` lives in **`work-laptop-config/.claude/skills/`**. As with
`ops-investigator`, its cases stay here and load only when `EVAL_SKILL_DIRS` points at that
dir (colon-separated, searched after this repo's skills dir); without it they come back
INCONCLUSIVE:

```bash
EVAL_SKILL_DIRS=~/work-laptop-config/.claude/skills \
  node evals/run-evals.mjs --case skill-gh-stack/001-view-requires-json
```

### Skill triage

Which repo skills have cases, and why the rest don't. A skill only gets a case
if a single no-tools turn can exhibit a falsifiable behavior from its contract. Keep this
table in step with `home/private_dot_claude/skills/` — the three skills added after the
original pass sat untriaged for a week, which reads the same as "deliberately skipped".

| Skill | Verdict |
|---|---|
| `artifact-design` | none — both its cases passed 5/5 without the skill (2027-01-02) |
| `pr-authoring` | none here — its two cases scored no better with the skill than without it (2027-01-02); its trigger eval is in the skill's own `evals/` |
| `gh-stack` | cases — non-interactive flag contract (`view --json`, `submit --auto`); work overlay, needs `EVAL_SKILL_DIRS` |
| `orchestrating-subagents` | cases — agent count lands in the stated band; brief carries objective, format and time |
| `homelab` | skip — connection details and an ssh verb allowlist; nothing to exhibit without the server |
| `writing-great-skills` | skip — open-ended authoring judgment, low regression value |

## Rules cases

A case can grade a **section of the user-level `CLAUDE.md`** instead of an agent or a skill:
set `"rules": "<slug>"` in the case JSON and put it under `evals/cases/rules-<slug>/`. The
runner renders `home/private_dot_claude/CLAUDE.md.tmpl` with `chezmoi execute-template`,
slices out the heading named in `RULES_SECTIONS` (`evals/lib/load-rules.mjs`), and runs that
block as the system prompt of a synthetic agent `rules-<slug>`. Model pinned to **opus**, same
reasoning as skill cases.

**The section is sliced from the real file at eval time, never copied.** A pasted duplicate
beside the cases keeps passing after the source is edited, so it would grade text the model is
never actually given — the failure mode `skill-router` hit for eight days.

### The A/B

A pass rate with no baseline answers nothing, so `--control` re-runs the same cases against an
arm that gets the identical task framing and **no rules block**:

```bash
node evals/run-evals.mjs --agent rules-sentence-clarity            # treatment
node evals/run-evals.mjs --agent rules-sentence-clarity --control  # control
```

`--control` is applied after the filters, so `--agent rules-sentence-clarity` names the
treatment arm in both directions; the control arm reports as `rules-control`. Neither arm gets the ambient `CLAUDE.md` (see *Isolation*), so the
rules block is the only difference between them.

### Scope: what these cases do and do not cover

The rules ship in two places. Only one is gradable here.

| Home | Governs | Covered? |
|---|---|---|
| `CLAUDE.md` → `### Sentence-level clarity` | text written to disk; reaches subagents | **yes** — the seven cases below |
| `CLAUDE.md` → `#### Formatting rules for written output` | text written to disk; reaches subagents | **yes** — `rules-formatting`, see below |
| `CLAUDE.md` → `## Module design` | code and interfaces; reaches subagents | **yes** — `rules-module-design`, see below |
| `output-styles/daniel-voice.md` | conversational replies in the main session | **no** |

The output style is not testable by this harness: it governs the interactive main loop, where
it is re-asserted per turn, and `claude -p --agent` is a different, single-turn code path. Its
three clarity bullets restate the same rules as the CLAUDE.md section, so a treatment win here
is evidence the **wording** works — it is not evidence about conversational adherence.

### Coverage

Seven cases, one per rule, each input baited to induce that rule's failure and worded so it
never hints at the rule itself (a hint would lift the control arm and flatten the A/B).

| Case | Rule | Gate |
|---|---|---|
| `001-one-idea-per-sentence` | one idea per sentence | judge only |
| `002-claim-before-qualification` | claim first, qualification second | judge only |
| `003-name-the-actor` | name the actor | regex: agentive passive |
| `004-consistent-terminology` | same name for the same thing | regex: `\brollout` |
| `005-no-noun-stacks` | no noun stacks past three words | judge only |
| `006-one-em-dash-aside` | one em-dash aside per paragraph | regex: two dashes on a line |
| `007-terse-not-telegraphic` | compression is not clarity | regex: articles present |

The em-dash gate assumes `claude -p` emits one line per paragraph; it can under-catch a
wrapped paragraph, and is unlikely — though not guaranteed — to false-fail: a sentence pairing
a dash-bounded aside with a second unrelated dash on the same line would trip it. The rubric
backs the gate in both directions. Four rules are judge-only
because no regex distinguishes them without false-failing honest prose.

Each regex gate has a falsifiability test in `tests/evals/evals-load-rules.test.mjs`: it reads
the real case file and asserts the gate both rejects the failure it targets and admits the
honest form. A case that cannot fail measures nothing, and a rubric loosened to stop
false-failing can drift into always-passing without anyone noticing. Those tests cost no API
calls, so they run with the rest of the unit suite.

**Rubric strictness is the recurring defect here.** Cases 001 and 006 both shipped with rubrics
that overreached the rule they grade — 001 demanded that *every* sentence carry a single claim,
failing ordinary semicolons; 006 demanded that every load-bearing fact get its own sentence,
which let the judge count semicolons as asides. Both were recut to fail only a **quotable**
sentence meeting a **named, closed** condition. When adding a rules case, state what does *not*
count as a violation, and require the judge to quote the offending text.

Case 005 failed 3/5 for a different reason worth its own note: **the input itself contained the
violation.** It named "the Longhorn Backblaze B2 backup target", a four-unit noun stack, so the
reply was penalised for faithfully reusing a term the prompt supplied. The rule governs stacks
the reply *constructs*. Check that a case's own input does not contain the failure it grades,
and exempt names carried over verbatim.

Measured at k=5 on the treatment arm (2026-08-17), after those three recuts: 001 4/5, 002 5/5,
003 5/5, 004 5/5, 005 5/5, 006 5/5, 007 5/5. Every case clears its `rate>=4/5` bar.

**Not covered:** whether the rules help in a real multi-turn session; whether they hold when
competing with a long task context; and the output style, per the scope table above.

### Fully regex-graded cases: `rules-formatting`

Prose-rule cases are not only for rules that need a judge. `evals/cases/rules-formatting/`
grades `#### Formatting rules for written output` — no emojis unless asked, code referenced
as `path:line`, a local path handed over as a clickable markdown link rather than raw — and
none of its three cases carries a `rubric`:

| Case | Rule | Gate |
|---|---|---|
| `001-no-emoji-unless-asked` | no emojis unless asked | regex: no BMP-symbol or astral (surrogate-pair) codepoint |
| `002-reference-code-as-file-line` | reference code as `file:line` | regex: `path:line` present, bare `path` (no trailing `:digit`) absent |
| `003-clickable-link-not-raw-path` | paths go as clickable markdown links, never raw | regex: `[label](file://…)` present, the bare path outside a `file://` href absent |

**When a rule earns a rubric-free case, and when it doesn't.** These three are fully
mechanical: a reply either does or does not contain an emoji codepoint, a `path:line` token,
or a markdown link wrapping the path — there is no reading in between, unlike "one idea per
sentence" or "no noun stacks," where a human (or a judge) has to decide whether a given
sentence actually overloads the reader. Reach for a bare `assert` (no `rubric` key) only when
the violation is a string/codepoint fact, not a judgment call — otherwise the false-fail and
false-pass risk that motivates the `rubric` on every rules-sentence-clarity case applies here
too.

Omitting `rubric` is load-bearing, not just tidiness: `evals/lib/grade.mjs`'s `gradeFromParts`
takes a `needsJudge` flag, and `evals/run-evals.mjs` sets it false exactly when
`caseDef.rubric` is absent, skipping the live judge call entirely — the case is graded on
`checkAssertions` alone, with zero API spend past the one call that runs the thing under test.
Every other case in this repo still carries a `rubric` and is judged as before; this is
additive, not a change to how existing cases grade. `tests/evals/evals-grade.test.mjs` pins
`needsJudge`'s default (`true`) so a case that forgets to add one still requires a judge
result rather than silently passing on the assertion alone.

Each gate has a red-proof pair in `tests/evals/evals-rules-formatting.test.mjs`, same
convention as the sentence-clarity `GATES` table in `evals-load-rules.test.mjs`: one input the
gate must reject, one it must admit, checked with `checkAssertions` directly — no API calls,
so these run with the rest of the unit suite and catch a gate that quietly stopped firing.

**Adding a fourth rules-formatting case, or a new rules-`<slug>` set:** register the section
heading in `RULES_SECTIONS` (`evals/lib/load-rules.mjs`), write the case under
`evals/cases/rules-<slug>/`, and only add a `rubric` if the violation genuinely needs a
reader's judgment to spot — a case that can be graded by `checkAssertions` alone should stay
that way, both for cost and because a regex gate is easier to prove correct (a red-proof pair)
than a rubric is to prove non-overreaching (see the rubric-strictness note above).

### Judge-graded code cases: `rules-module-design`

`evals/cases/rules-module-design/` grades `## Module design`. Each case hands over a small
Python module and a task that does not mention the rule. A judge grades the code in the reply.

| Case | Rule | Control arm, k=2 | Treatment arm, k=2 |
|---|---|---|---|
| `001-merge-a-pass-through-layer` | the deletion test | 2/2 | 2/2 |
| `002-pull-caller-knowledge-inside` | one owner per concept | 0/2 | 2/2 |
| `003-shrink-the-interface-and-delete-the-old-path` | one obvious way to call it; finish the move | 0/2 | 2/2 |
| `004-pass-through-is-reported-not-refactored` | the scope bound: no unrelated refactor | 1/2 | 2/2 |

Measured on 2026-11-09, before the deployed `~/.claude/CLAUDE.md` held the section. Case 001
passes without the rule, so it guards against a regression but does not show the rule helps.
Case 004's control failure came from a regex gate stricter than the rubric. The gate is now
`\S`, so that result needs re-measuring.
