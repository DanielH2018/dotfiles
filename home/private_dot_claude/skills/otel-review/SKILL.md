---
name: otel-review
description: "Use when reviewing or debugging Claude Code OTEL telemetry on this PC, daniel-box or daniel-server: pipeline health and sessions exporting nowhere, then spend, cache, error, hook and MCP analysis. Triggers on \"check telemetry\", \"is anything not exporting\", \"why is Loki empty\"."
context: fork
agent: general-purpose
background: false
---

# otel-review

A run has two phases, and the second follows the first without asking:

```
1. Health   — otel-sweep --deep --rows; is every machine exporting?
     │
     ├─ any fault ──► report the faults (## Report). Offer the analysis in one line.
     │
     └─ all healthy ─► 2. Analyse — run every step in ## Analyse the data, then report both.
```

The user asking for a review is the ask for the analysis. Do not stop after a clean health
check to ask whether to look at the data. A health report that says "all three healthy" and
nothing else is an unfinished run.

The skill runs as a forked subagent, so the sweep and query output stay out of the invoking
session. The fork sees no conversation, only `$ARGUMENTS`, and cannot ask anything. Its final
message is all the invoking session receives, so that message is the whole report, and the
one-line offer of the analysis after a fault is its last line, for the invoking session to put
to the operator.

## Gather

```bash
otel-sweep --rows          # fast: health, volume, errors, per machine
otel-sweep --deep --rows   # adds sessions that are exporting nowhere
otel-sweep --deep          # same, as JSON, when you need a field the table drops
```

One command reaches all three machines and needs no prompt.

For a follow-up query on **this** PC, `otelq` is the way in. It is allowlisted, so none of
these prompt:

```bash
otelq ready                                            # readiness of both backends
otelq logs '<LogQL>' --rows                            # instant query against Loki
otelq logs '<LogQL>' --stream --since 24h --limit 5    # range query; also --direction
otelq metric '<PromQL>' --stream --since 30m --step 60 # PromQL against Prometheus
otelq labels                                           # label names, or values for one
```

Never `curl` the Loki or Prometheus HTTP API. `otelq` covers every query shape those
endpoints take, and `curl` stays ask-listed on purpose — a prefix rule cannot constrain what
follows a URL, so each call costs a prompt. A real run of this skill spent six prompts, all
of them curl, every one expressible as `otelq`.

Summarize sweep JSON with `jsonq`, or `jq` for a plain path extraction. Both are allowlisted.
Reach for `jsonq` rather than a `python3 -` heredoc: it is a closed subset of Python syntax,
so it runs no code beyond the expression you give it. Its one surprise
is that there is no attribute access: `items(d)` not `d.items()`, `get(d, k, default)` not
`d.get(...)`, `values(d)` not `d.values()`. `jsonq --functions` prints everything callable.

There is no unprompted ad-hoc query path to the other two machines, and that is deliberate —
see the grant comment in `settings.permissions.json`.

Run `--deep` for the health phase. Silent sessions are invisible to the fast pass by
construction, so a clean `--rows` pass cannot clear the gate into the analysis. Use the fast
pass alone only when the question is narrower than a review, such as "is daniel-box
exporting".

## The three machines are not alike

| | backends | reached by |
|---|---|---|
| this PC | docker compose | 127.0.0.1 |
| daniel-box | k3s, `observability` ns | 127.0.0.1 hostPort, else the ClusterIP |
| daniel-server | the same cluster, same namespace | 127.0.0.1 hostPort, else the ClusterIP |

"This PC" means a Linux workstation. **The work Mac (`MacBook-Pro-2`) has no Loki,
Prometheus or Tempo.** Its claude-otel stack was removed on 2026-10-20, because the org's
managed settings send every session's telemetry to Lithic's collector and the local
collector received nothing. There `otelq` reports every backend unreachable, and that is the
expected state rather than a fault. To review that machine's sessions, read the session
transcripts under `~/.claude/projects` instead.

**Which cluster node holds the query backends is not fixed.** Loki, Prometheus and Tempo are
single-replica Deployments with no `nodeSelector`. They publish their query ports on a
`hostPort` bound to `127.0.0.1`, so whichever node they land on is the only node whose
loopback answers — and a reboot moves that. On 2026-08-23 all three moved from daniel-box to
daniel-server, and every loopback probe from daniel-box read `unreachable` while the
telemetry itself was completely healthy. `otelq` and `otel-sweep` fall back to the
ClusterIP, which is routed on every node, so both work from either machine.

Do not carry a belief about where they run. Ask:

```bash
kubectl get pods -n observability -o wide
```

Both nodes run the `otel-collector` DaemonSet pod, binding `hostPort 4317` on `127.0.0.1`,
and both forward into the same Loki — so a node's events are in the totals whether or not
that node holds a query backend. History survives the move too: the collectors reach Loki by
ClusterIP rather than a host port, and the PVCs are Longhorn RWO, so a reschedule costs the
query path and nothing else. Each node's collector stamps its node name on every log event
as `node`, so split them by that:

```
sum by (node) (count_over_time({service_name=~"claude-code.*"}[24h]))
```

Never split the nodes by `os_version`: both can run the same kernel, and then two machines
read as one. To prove a node still exports, check its share is non-zero, or test its
collector directly with `/dev/tcp/127.0.0.1/4317`. Two places have no such label. Metrics
do not carry the collector's `node`, and this PC's own stack does not set it.

Running the sweep **on** one of these machines is normal: `otel-sweep` skips the ssh hop to
itself and reports it as `local`, so there is no row for the machine you are sitting on.
The sweep's targets are fixed as this PC (`local`), `box` and `server`, so a sweep from this
PC reaches all three machines, while a sweep from daniel-box or daniel-server reaches only the
two cluster nodes and prints no line for the workstation; report any machine the sweep did not
reach as unknown, never as healthy.

For anything deeper on daniel-box, the authority is
`~/server/k8s/roles/observability/CLAUDE.md` **on that host** — read it rather than
restating it here, so the two cannot drift.

## Writing the query

Four shapes return a well-formed result that is wrong rather than an error, so they read as
"nothing to report" and end the investigation. All four did exactly that on 2026-08-23; the
first two hid 116 real hook failures, and the last two inverted a headline finding.

**Bound what a query loads into Loki.** On 2026-12-16 the raw pulls of one review filled
Loki's memory limit, and Loki stalled for minutes.

- To count or group, aggregate with a LogQL metric query, as an instant query without
  `--stream`: `sum by (<field>) (count_over_time({...} | ... [7d]))`.
- Pull raw events only to read examples. On a window longer than a day, keep `--limit` at
  200 or less. A larger `--limit` needs `--since 24h` or less.
- Run one query per Bash call, and wait for its result before the next. Do not chain, background
  or issue queries in parallel.
- When `otelq` warns that it returned the whole `--limit`, aggregate or narrow the query.

**`event_name` and `session_id` are structured metadata, not stream labels.** They select
nothing inside `{...}` and must be filtered after a pipe:

```
{service_name=~"claude-code.*"} | event_name="compaction"          # correct
{service_name=~"claude-code.*", event_name="compaction"}        # matches no stream, returns []
```

**Match `service_name=~"claude-code.*"`, never `="claude-code"`.** Since Claude Code 2.1.332
a desktop Code-tab session exports as `claude-code-desktop`, and the exact match drops about
half the events. `app_entrypoint` tells the two apart after the pipe.

The stream selector holds `service_name` and little else. When unsure which a field is, name
it in a `sum by (...)` over the bare selector — a field that aggregates is present, whatever
side of the pipe it belongs on.

**Check an event name exists before filtering on one.** The names are not the ones you would
guess, and a wrong one is indistinguishable from a real zero. Enumerate first:

```
sum by (event_name) (count_over_time({service_name=~"claude-code.*"}[24h]))
```

The hook completion event is `hook_execution_complete`, not `hook_execution_end`.

**`savings reduction` and `savings trend` read local files**, not Loki — they parse
`~/.local/share/claude-metrics/` on whichever machine runs them. Run over ssh against the
node holding Loki, they report zero for the machine that did the work. Run those two on the
machine being measured; every other `savings` subcommand goes where Loki is.

**`savings prompts`, `failures` and `bytes` read every matching event,** in requests of
at most 500. A wider window means more requests, so run them at `--since 24h`. `savings all`
returns the headline counts without reading events, so its `prompts_fired`, and the one in
`savings trend`, counts every `user_*` decision and runs far above the `savings prompts` figure.

**`savings prompts` counts a dialog that a person answered.** In an SDK session (the desktop app,
Remote Control, headless) a `user_*` source can also be a settings rule. The `other_decisions` rows
hold those decisions: `machine` (an automated approver answered), `remembered` (a grant from
earlier in the session) and `unresolved` (no dialog on record, so a rule and an unrecorded dialog
read the same). Only Bash dialogs are recorded, so another tool's prompt in an SDK session is
`unresolved`.

**In auto mode, `source=config` merges two outcomes.** It covers both a matched allow rule and
a classifier allow, and only `classifier_verdict` separates them. Group by all three fields:

```
sum by (permission_mode, source, classifier_verdict) (count_over_time({service_name=~"claude-code.*"} | event_name="tool_decision" [24h]))
```

A `config` row with `classifier_verdict=allow` is a call that no allow rule matched. On
2026-11-07 they were 5688 of the 7124 auto-mode `config` rows. A `classifier_verdict=block` event usually carries
`classifier_category`, because `OTEL_LOG_TOOL_DETAILS` is `1`. On 2026-11-07, 4 of 5 blocks
named one (`production_deploy`, `modify_shared_resources`).

**A `savings prompts` row counts a program, not a command.** In `29  git  1x, 1 of 29
commands  git checkout …`, the 29 covers every git command that prompted. The checkout is
the program's most frequent command and prompted once. The `command` rows after
`by command:` give every command its own count, as does the JSON's `by_command`. It groups a command run bare with the same command behind `cd X &&`.

## Reading the result

Judge each machine against what it should look like, then report only what departs.

- **Zero events is not automatically a fault.** A machine with no sessions since the window
  opened is idle, not broken. Confirm before calling it: compare against the transcripts
  under `~/.claude/projects`. `--deep` does this for you.
- **Transcript mtime is not session activity.** Things that are not the session re-stamp
  those files — a retention sweep touched four transcripts from 2026-08-18/19 on 2026-08-23,
  and each then looked like a live session holding zero events, which is the exact shape of a
  silent session. Read the last `"timestamp"` in the file's own content instead. `--deep`
  does this; do it by hand too if you are checking a candidate yourself.
- **A silent session is the finding that matters.** A transcript being written while Loki
  holds none of its events means that session exports nowhere. The cause is almost always
  that it started before the telemetry config or the collector existed — the exporter binds
  at process start and never retries. The fix is to restart it; nothing recovers the gap.
- **Rising counters prove transport, not usefulness.** An idle session re-sends
  `claude_code_session_count_total` forever, so the pipeline looks busy while carrying
  nothing. Never conclude "healthy" from volume alone.
- **Compaction.** `trigger=manual` with a `precompute_reuse` miss is money left on the table;
  the reason string names the mechanism and changes between releases, so quote it rather than
  paraphrasing.
- **Hook failures** are `num_non_blocking_error != 0`. A non-zero `num_blocking` is a deny
  rule doing its job — not an error.
- **MCP `disconnected`** on an `sdk-cli` entrypoint is subagent teardown. Only treat it as a
  fault when the entrypoint is `cli` or an error field is present.

## Traps that have burned this before

- A `hostPort` never appears in `ss -ltn` — it is an iptables DNAT. Test with
  `/dev/tcp/127.0.0.1/<port>`, not a listener list.
- `otelq ready` failing on a machine does **not** mean telemetry is down. Ingest and query
  fail independently; the collector can be accepting on 4317 while every query port is shut.
- **A pod-readiness check cannot see a broken query path.** `telemetry-health.sh` reads
  Deployment readiness through kubectl and a ClusterIP, so it is node-agnostic by
  construction and stayed green through the whole 2026-08-23 outage. Green there is not
  evidence that `otelq` works; run `otelq ready` yourself.
- **A command whose whole output is one JSON line defeats a line filter.** `probe.py targets`
  is one such line, so `| grep -vi up` dropped the entire payload and the empty output read
  as "every target is up" while a target was down. Filter with `jq`, not `grep`.
- An idle `--bg` job holds no resident process. `ps` shows only `bg-spare` workers. Liveness
  lives in `~/.claude/jobs/<short>/state.json` and a live `rv/<short>.sock`.
- A restarted session reports under a **new** `session_id`. A query pinned to the old id
  reads as dead while the session exports normally.
- k3s embeds containerd. `command -v docker podman` finding nothing does not mean a machine
  runs no containers.

## Analyse the data

The health gate is clear when every machine is reachable, `otelq ready` succeeds, `--deep`
lists no silent session, and every cluster node holds a non-zero share of the events. Then run every
step below. The window is `7d`. Re-run a step at `24h` only when its 7d figure looks off, to
tell a standing pattern from a recent change.

Every query here was checked against live data on 2026-10-09. The event and field names still
change between releases, so a step that returns nothing gets the enumerate query from
*Writing the query* before it is reported as zero.

1. **Savings headlines.** The tooling rules have their own analyser; start there. Run each
   line as its own Bash call. `failures`, `bytes` and `prompts` read every matching event, so
   they take `--since 24h` in place of the 7d window.

   ```bash
   otelq savings reduction --rows       # bytes the filter tools removed
   otelq savings failures --since 24h --rows   # the retry tax
   otelq savings bytes --since 24h --rows      # where context goes
   otelq savings subst --rows           # is the substitution rule holding
   otelq savings prompts --since 24h --rows
   otelq savings subagents --rows
   ```

   `reduction` and `trend` read local files, so run them on each machine being measured
   rather than over ssh (see *Writing the query*).

   `agent_summary` in the `subagents` rows is fixed overhead, so don't re-investigate it.
   Claude Code sends these requests to write the progress line that a running background
   subagent shows in the subagent panel. Each request re-reads the subagent's cached context
   to write a few dozen tokens, so the cost grows with subagent count, running time and
   context size. No setting or environment variable turns the summaries off or lengthens
   their interval. The changelog and the env-vars and settings references were checked for
   one on 2026-10-31 ([#1075](https://github.com/DanielH2018/dotfiles/issues/1075)). The
   changelog entries in 2.1.128 bound the cost from inside Claude Code: "Fixed sub-agent
   summaries firing repeatedly while a sub-agent's transcript is static". The only switch
   that removes the line is `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, which also removes
   background subagents and background commands. That trade is not worth $100 a week. The
   lever that does work is the one in `orchestrating-subagents`: fewer and shorter-lived
   background subagents with smaller contexts. Report the figure, and flag it only when its
   share of total spend moves well past the 5% measured in that week.

2. **Spend and cache efficiency.** For dollars, run
   `uv run python scripts/diagnostics/probe.py claude-spend --since 7d` in
   `/home/ubuntu/server`. It sums the `api_request` events. `increase()` over the cost
   counter misses each session's first value, so it reads about a tenth low. The token
   counter carries `type` = `input`, `output`, `cacheRead`, `cacheCreation`, and it is good
   enough for a share:

   ```
   sum by (type)  (increase(claude_code_token_usage_tokens_total[7d]))
   ```

   Report the cache-read share, `cacheRead / (cacheRead + cacheCreation + input)`. A falling
   share means sessions are re-paying for their prefix. Name the model that dominates spend.

   The counter does not split `cacheCreation` by lifetime, and a 1h write costs more than a
   5m write. The `api_request` event does split it. Run the query twice, once per field:

   ```
   sum (sum_over_time({service_name=~"claude-code.*"} | event_name="api_request" | unwrap cache_creation_1h_tokens [7d]))
   sum (sum_over_time({service_name=~"claude-code.*"} | event_name="api_request" | unwrap cache_creation_5m_tokens [7d]))
   ```

   Report the 1h share of cache writes. On 2026-11-07 it was 77% (124M of 160M tokens). A
   rising share means more context pays the 1h price, which is the cost idle compaction trades
   against.

3. **API errors.** Count `api_error`, `api_retries_exhausted` and `internal_error` against
   `api_request` in the event enumeration. Report the rate, not the count. For a non-zero
   count, pull the events with `--stream --limit 5` and quote the error field.

4. **Tool failures.** `tool_result` carries `success` and `tool_name`:

   ```
   sum by (tool_name) (count_over_time({service_name=~"claude-code.*"} | event_name="tool_result" | success="false" [7d]))
   ```

   Compare each tool's failures against its total. A tool failing at several times the
   overall rate is the finding. A raw count only says which tool is used most.

5. **Hook failures.** Group by `hook_event`, then pull an example of the worst one:

   ```
   sum by (hook_event) (count_over_time({service_name=~"claude-code.*"} | event_name="hook_execution_complete" | num_non_blocking_error!="0" [7d]))
   ```

   The event says how many hooks failed, never which. Name the hook event, and then read the
   hooks registered for it to find the candidate.

6. **MCP churn.** Group `mcp_server_connection` by `status` and `app_entrypoint`. Apply the
   `sdk-cli` rule from *Reading the result* before reporting. A `failed` status is always
   worth a line.

7. **Compaction.** Group `compaction` by `trigger`, and apply the `precompute_reuse` rule
   from *Reading the result*.

Rank the analysis findings by what they cost: dollars first, then interruptions, then context
bytes. A step with nothing unusual gets one line saying so, with its number. It does not get
its own section.

## Report

Lead with the machine that has a problem, or say plainly that all three are healthy. For each
finding give the evidence field it came from and the exact command that fixes it — this skill
does not mutate anything, so the user runs the fix.

When the gate cleared, the analysis follows the health line in the same report. Each
analysis finding carries its number, what it is compared against, and the change that would
move it, such as a hook to fix or a rule to tighten.

Done when every machine is either accounted for as healthy or carries a named finding with a
command attached, and any machine the sweep could not reach is called out as unknown rather
than silently dropped. When the gate cleared, every step in *Analyse the data* also has
either a finding or a one-line all-clear. The final message holds the report in full, not a
summary of it.
