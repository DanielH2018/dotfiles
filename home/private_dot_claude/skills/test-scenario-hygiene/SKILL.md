---
name: test-scenario-hygiene
description: "Use before stopping on a change that adds tests, or on \"clean up / trim the tests\": removes leftover scaffolding, assertions that only check a stub ran, temp/wip names, unexplained skips, and test volume beyond the behaviour. Covers test content; pr-authoring covers diff shape."
---

# test-scenario-hygiene

TDD leaves scaffolding behind. Tests written to drive out one line of implementation are
useful for an hour and then cost a reader's attention forever. This is the pass that removes
them, once, at the end — not a verification step bolted onto routine work.

Run it when a feature or bugfix is finished and before review. Skip it when the session added
no tests, or when the user has already reviewed the additions.

Scope is **the tests this session added or changed**, nothing else. A test that was already in
the repo is out of scope however scaffold-shaped it looks. The one exception is an older check
that this session's change obsoleted; *Retire the checks this change obsoleted* below covers it.

## Step 1 — Find what this session added

```sh
git diff --name-only && git diff --cached --name-only
git diff --stat origin/HEAD...HEAD
```

Take whichever range covers this session's work. List every test function added or modified in
those files — the functions, not just the files, since a mostly-durable file can carry two
scaffold tests.

If there are no test changes, say so and stop. Don't go looking for older ones to justify a run.

## Step 2 — Categorize

Delegate to one subagent so the categorization is made by something that did not write the
tests and has no stake in keeping them. Give it the test names and this rubric.

**Keep** — durable coverage:

- Tests that hit a real boundary (the filesystem, a rendered template, a parser, a real HTTP
  or CLI surface).
- Unit tests for pure functions with real branching.
- End-to-end tests for a workflow the user actually performs.
- Edge cases whose failure would break something.

**Discard** — little durable value:

- Tests that exercise only a stub, a language built-in, or a library's own behaviour.
- Assertions on private state, or on how often a stubbed callable ran, rather than on the
  effect. (See *Anti-patterns* below.)
- Coverage that an existing test, or a stronger integration test in the same change, already
  provides. Search the suite for the behaviour, not only the diff.
- A variant per flag alias, boolean spelling or unrelated option combination, unless the change
  is specific to that variant.
- Scaffolding added to drive out one line of implementation.
- `skip` or `xfail` markers with no explanation.

A name containing `temp`, `scaffold`, `wip` or `todo` is a reason to look, never an automatic
discard.

Tell the subagent to mark every test that meets a discard criterion, and that an empty discard
list is a valid result.

Ask it to return one line per test: `path::test_name — keep|discard — reason`.

## Step 3 — Apply the two carve-outs before removing anything

The rubric is generic and this repo's testing doctrine overrides it in two places. Move any
test the subagent marked `discard` back to `keep` when either applies, and say you did:

- **Never break a red-proof pair.** A check ships with one input it must accept and one it
  must reject. The rejecting half (`..._is_flagged`, `..._is_rejected`) looks like scaffolding
  in isolation and is the only evidence the check can go red at all. Both halves stay.
- **Never remove a non-vacuity assertion.** A guard that finds its subject by glob passes
  vacuously once the glob matches nothing, so an assertion that the census contains named
  members (`KNOWN_CONSUMERS`, `assert len(found) >= n`) is load-bearing however trivial it reads.

Both carve-outs stand on their own reasoning above. Where a repo states them itself, defer to
its wording. The server repo states both in `.claude/rules/python-layout.md`, under *A new
check ships with a proof it can go red* and *A check that finds its subject by pattern names a
member it must find*.

## Step 4 — Apply and report

What happens to a test on the discard list depends on who wrote it and how sure you are:

- **Added in this session, and neither the subagent nor you doubt the discard:** remove it
  without asking. Remove any fixture or helper that nothing else uses afterwards.
- **Added in this session, but the subagent or you are unsure:** ask before removing it.
- **In the repo before this session:** always ask before removing it, even when this session
  changed it. That includes every check from *Retire the checks this change obsoleted* below.

When you ask, give the path, the test name and the reason, and remove only what the user agrees
to.

## Step 5 — Verify, then list the removals

Run the suite covering what you touched, and the repo's linter. A hygiene pass that leaves a red
suite or an unused import has cost more than it saved.

Report each removed test with its reason, what was kept against the subagent's recommendation
and why, and the suite result. List each removed test in the pull request.

## Retire the checks this change obsoleted

Checks accumulate unless something retires them. A change that removes a code path or adds a
broader check can leave an older test watching nothing, and the end of that change is when the
link is easiest to see. Propose deleting an existing check in the same PR when either of two
conditions holds:

- **Its subject is gone.** The code path, rule or failure shape the check watches no longer
  exists. A check over a missing subject still passes: its census comes back empty, and an
  `all(...)` over nothing is true. A green run is therefore no reason to keep it.
- **A census or schema check already covers it.** A test that enumerates every member of a
  class, or a strict schema validation, often subsumes a guard written for a single shape. Name
  the covering check in the PR body, and name any input the deleted check rejected that the
  covering check accepts.

Remove the check's `ENFORCED` citation, or any other prose that names its node id, in the same
PR. A citation left behind points at a test that no longer exists, so the retirement surfaces
later as a docs failure instead of as the deliberate deletion it was. State in the PR body which
of the two conditions applied.

These checks existed before the session, so Step 4 asks before removing one. Retiring a check is
always the user's call.

## Anti-patterns

Five ways a test stays green while checking nothing. They apply when writing a test as much as
when sweeping one. Adapted from `testing-anti-patterns` on noriskillsets.dev, rewritten in
pytest idiom.

- **Assert the effect, not the stub.** A test that asserts a `monkeypatch`ed callable ran, or
  counts how often it ran, passes for a correct and an incorrect implementation alike. Assert
  the state the call was supposed to produce.
- **Stub the slow or external call, never the behaviour under test.** Over-stubbing "to be
  safe" strips the side effect the assertion depends on, so the test passes for the wrong
  reason. Write the test first and watch it fail against the real implementation — that
  failure names the seam to stub.
- **A stub returns the whole shape its caller reads**, including fields this test never
  touches. A partial return passes here and breaks in the real path, where something
  downstream reads the missing key.
- **A method only tests call belongs in a test helper**, not on the production class. A
  test-only `reset()` can fire in production.
- **A textual assertion needs an oracle the file under test doesn't supply.** Asserting that a
  doc contains a sentence copied out of that same doc proves only that the file equals itself:
  it breaks on any reword and passes while everything around it is wrong. Assert an
  identifier, a schema or an invariant instead. The server repo's
  `tests/deploy/test_ci_cancelled_is_not_a_verdict.py` is the pattern — it asserts that
  `_CI_NO_VERDICT_CONCLUSIONS` and `cancelled` appear in that repo's CLAUDE.md, not the
  paragraph around them, so a rename breaks the test and a reword doesn't. A generated file is
  the other sound case: its generator re-derives the content, which is a real oracle.
