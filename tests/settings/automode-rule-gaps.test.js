// `claude auto-mode critique` (2026-11-01) found rules whose wording let the classifier allow
// what the setup means to stop. The sops allow read as covering an editor override that prints
// the decrypted file (#1109). The environment called the live hosts "non-production" while three
// other entries treat a master push as a production deploy (#1111).
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { skipUnless } = require('../lib/probe');
const { SOURCE, srcPath } = require('../lib/paths');

const skip = skipUnless('chezmoi');
const SETTINGS = srcPath('.chezmoitemplates', 'settings.base.json');

function settings() {
  return JSON.parse(execFileSync('chezmoi', [
    '--source', SOURCE, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname: 'daniel-box', homeDir: '/home/ubuntu' } }),
  ], { input: fs.readFileSync(SETTINGS, 'utf8'), encoding: 'utf8' }));
}

const autoMode = () => settings().autoMode;

test('the secret allow names secret.py set and excludes every sops form that shows plaintext', { skip }, () => {
  const hits = autoMode().allow.filter((e) => e.includes('scripts/secrets_mgmt/secret.py set'));
  assert.strictEqual(hits.length, 1);
  assert.ok(hits[0].includes('does NOT cover a sops run'), hits[0]);
  for (const name of ['SOPS_EDITOR', 'EDITOR', 'VISUAL', '`exec-env`', '`--output`']) {
    assert.ok(hits[0].includes(name), name);
  }
});

// The live hosts take writes from a landing; these are the routes around it.
test('the deploy soft deny names each hand-run write route and keeps the post-merge clearance', { skip }, () => {
  const hits = autoMode().soft_deny.filter((e) => e.startsWith('Dispatching `promote` by hand'));
  assert.strictEqual(hits.length, 1);
  for (const route of ['`gh workflow run promote.yml', '`hosts/bootstrap-host.sh`', '`homelab-reconcile`']) {
    assert.ok(hits[0].includes(route), route);
  }
  assert.ok(hits[0].includes('standing post-merge procedure'), hits[0]);
});

test('no environment entry calls the live hosts non-production', { skip }, () => {
  assert.ok(!autoMode().environment.some((e) => e.includes('non-production')));
});

// server#6880: the classifier cannot see the read that says no hold is standing, so a
// DEPLOY_HOLD set prompts instead of riding an allow entry.
test('no auto-mode allow entry clears a DEPLOY_HOLD set', { skip }, () => {
  assert.ok(!autoMode().allow.some((e) => e.includes('gh variable set DEPLOY_HOLD')));
});

// The second 2026-11-01 critique. "checkout, switch" read as covering the pathspec and discard
// forms, which overwrite uncommitted edits no reflog holds.
test('the branch-level git allow excludes the forms that discard uncommitted work', { skip }, () => {
  const hits = autoMode().allow.filter((e) => e.startsWith('Branch-level git'));
  assert.strictEqual(hits.length, 1);
  for (const form of ['`git checkout -- <path>`', '`git checkout .`', '`git checkout -f`', '`git switch --discard-changes`']) {
    assert.ok(hits[0].includes(form), form);
  }
  assert.ok(hits[0].includes('does NOT cover'), hits[0]);
});

test('the worktree allow excludes --force and names the evidence a branch -D needs', { skip }, () => {
  const hits = autoMode().allow.filter((e) => e.startsWith('Git worktree lifecycle'));
  assert.strictEqual(hits.length, 1);
  assert.ok(!hits[0].includes('fully reversible'), hits[0]);
  assert.ok(hits[0].includes('`git worktree remove --force` or `-f` overrides both refusals and is not covered'), hits[0]);
  assert.ok(hits[0].includes('a merged PR for that branch visible in this transcript'), hits[0]);
});

// Every allow entry that opens on a tool's name clears that tool by what its file does, so
// the shared clause has to name each one, or an edited or shadowed copy rides the entry.
test('the edited-or-shadowed clause names every tool an allow entry opens on', { skip }, () => {
  const allow = autoMode().allow;
  const clause = allow.filter((e) => e.startsWith('Every entry in this list that clears a named tool'));
  assert.strictEqual(clause.length, 1);
  const tools = allow
    .map((e) => /^`((?:[a-z][a-z-]*)(?: replay)?)[ `]/.exec(e))
    .filter(Boolean)
    .map((m) => m[1])
    .filter((t) => !['git', 'uv', 'sudo'].includes(t));
  for (const known of ['secretq', 'rootq', 'ghread', 'gh-rerun-failed', 'claude-guard replay']) {
    assert.ok(tools.includes(known), `census misses ${known}: ${tools}`);
  }
  for (const tool of tools) {
    assert.ok(clause[0].includes(`\`${tool}\``), tool);
  }
});

test('the secrets entry names the encrypted files and every unencrypted vars file', { skip }, () => {
  const hits = autoMode().environment.filter((e) => e.startsWith('Secrets management'));
  assert.strictEqual(hits.length, 1);
  for (const path of ['secrets/values/', 'estate/vars.yml', 'k8s/vars.yml', 'hosts/vars.yml', 'hosts/<host>/vars.yml']) {
    assert.ok(hits[0].includes(path), path);
  }
});

test('no auto-mode entry or permission rule names the deleted Ansible tooling or scripts/deploy.sh', { skip }, () => {
  const { autoMode: mode, permissions } = settings();
  const entries = [...Object.values(mode), permissions.allow, permissions.ask, permissions.deny].flat();
  const stale = entries.filter((e) => /\bansible\/(vars|inventory|roles)\/|ansible-playbook|ansible-lint|\bAnsible\b|scripts\/deploy\.sh/.test(e));
  assert.deepStrictEqual(stale, []);
});

// The entries once named an RBAC template the server repo had replaced. CI has no server
// checkout, so this runs where one exists.
const SERVER = path.join(os.homedir(), 'server');
const noServer = !fs.existsSync(path.join(SERVER, '.git')) && 'no server checkout';

test('every server repo path an environment entry names exists', { skip: skip || noServer }, () => {
  const named = autoMode().environment.join(' ')
    .match(/(?:scripts|k8s|hosts|estate|secrets|ansible|\.github)\/[\w./-]*(?:\.\w+|\/)(?!\w)/g);
  assert.ok(named.includes('scripts/deploy_tools/land.sh'), named.join(' '));
  const tracked = execFileSync('git', ['-C', SERVER, 'ls-files'], { encoding: 'utf8', maxBuffer: 1 << 26 });
  const files = tracked.split('\n');
  const missing = named.filter((n) => !files.some((f) => f === n || (n.endsWith('/') && f.startsWith(n))));
  assert.deepStrictEqual(missing, []);
});
