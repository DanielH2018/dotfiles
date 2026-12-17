import { readdirSync, readFileSync, existsSync } from 'node:fs';
import { join } from 'node:path';

// Extra case roots, colon-separated, from EVAL_CASE_DIRS. Empty by default so the
// hermetic/CI path is unchanged; set it to grade cases living outside this repo
// (e.g. ~/server/evals/cases). Mirrors envAgentDirs() in load-agent.mjs.
export function envCaseDirs() {
  const raw = process.env.EVAL_CASE_DIRS;
  return raw ? raw.split(':').filter(Boolean) : [];
}

// Parse every case JSON under each <root>/<agent>/*.json, across all roots, with no
// filtering — callers pick what they want (loadCases skips live + applies the CLI
// filters; the live runner keeps only mode:"live"). Missing roots are skipped.
export function readCaseFiles(caseDirs) {
  const cases = [];
  for (const root of caseDirs) {
    if (!existsSync(root)) continue;
    for (const agent of readdirSync(root, { withFileTypes: true }).filter(d => d.isDirectory())) {
      const dir = join(root, agent.name);
      for (const f of readdirSync(dir).filter(f => f.endsWith('.json'))) {
        const p = join(dir, f);
        try { cases.push(JSON.parse(readFileSync(p, 'utf8'))); }
        catch (e) { throw new Error(`invalid case JSON in ${p}: ${e.message}`); }
      }
    }
  }
  return cases;
}

// The ids --skip and --skip-file name. Throws on a name no case file carries, checked against
// every case rather than the --agent/--case selection, since one skip list serves a per-agent
// loop. A skip list naming a renamed case would otherwise skip nothing, forever, silently.
function skipIds(opts, allCases) {
  const ids = [...(opts.skip ?? [])];
  if (opts.skipFile) {
    let text;
    try { text = readFileSync(opts.skipFile, 'utf8'); }
    catch (e) { throw new Error(`cannot read --skip-file ${opts.skipFile}: ${e.message}`); }
    ids.push(...text.split('\n').map(l => l.trim()).filter(l => l && !l.startsWith('#')));
  }
  const known = new Set(allCases.map(c => c.id));
  const unknown = ids.filter(id => !known.has(id));
  if (unknown.length) throw new Error(`skip list names no known case: ${unknown.join(', ')}`);
  return new Set(ids);
}

// Selects the hermetic cases the CLI filters name. A selected case on the skip list stays in
// the result with `skipped: true`, so the runner reports it as SKIPPED instead of dropping it.
export function loadCases(opts, caseDirs) {
  const all = readCaseFiles(caseDirs);
  const skip = skipIds(opts, all);
  const cases = [];
  for (const c of all) {
    if (c.skill && !c.agent) c.agent = `skill-${c.skill}`;   // synthetic agent name; keeps filters/cache/reports uniform
    if (c.rules && !c.agent) c.agent = `rules-${c.rules}`;   // same trick for writing-rules cases
    if (opts.agent && c.agent !== opts.agent) continue;
    if (opts.case && c.id !== opts.case) continue;
    if (c.mode === 'live') continue;   // live cases run via run-live.mjs, not the hermetic runner
    // --control re-runs a rules case against the no-rules arm. Applied AFTER the filters
    // so --agent/--case still name the treatment arm in both directions.
    if (c.rules && opts.control) { c.rules = 'control'; c.agent = 'rules-control'; }
    if (skip.has(c.id)) c.skipped = true;
    cases.push(c);
  }
  return cases;
}
