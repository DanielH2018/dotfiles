// Gate checks for the `agent` data key (home/.chezmoitemplates/is-agent).
//
// The server repo's claude-code host package applies these dotfiles to a locked-down Claude
// agent user as well as to the operator, and seeds `agent = true` for it. That package owns the
// user's login profile, git identity, signers and ssh, and its own ~/.claude/CLAUDE.md; a
// chezmoi apply that wrote any of them would replace the agent's GitHub identity with the operator's. The gate fails
// silently in both directions -- an ignore rule that matches nothing reports no error, and an
// inverted one strips the operator's own files -- so each half is asserted by name.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { renderFile, renderTemplate, chezmoiAvailable, SOURCE, dataConfig } = require('../lib/render');
const { srcPath } = require('../lib/paths');
const { scratch } = require('../lib/tmp');
const { HOMELAB_CANDIDATES, homelabFile } = require('../lib/homelab');

const skip = chezmoiAvailable ? false : 'chezmoi unavailable';
const IGNORE = srcPath('.chezmoiignore');

// What the agent must never receive from this repo.
const AGENT_IGNORED = [
  '.profile',
  '.bash_profile',
  '.gitconfig',
  '.config/git/allowed_signers',
  '.ssh',
  '.claude/CLAUDE.md',
  '.local/bin/sudo',
  '.local/bin/tmux-askpass',
  '.local/bin/claude-changelog-watch',
  '.local/bin/otel-sweep',
  '.local/bin/otel-sweep-watch',
  '.local/bin/otel-savings-rollup',
  '.local/bin/claude-rc-resume',
  '.local/bin/pr-dash',
  '.local/share/pr-dash',
  '.config/systemd/user/claude-changelog-watch.*',
  '.config/systemd/user/otel-sweep-watch.*',
  '.config/systemd/user/otel-savings-rollup.*',
];

// The hostname is not data, so a render that needs daniel-box sets it the way
// cleanup-host-gated-files.test.js does. The agent exists only there, and several rules in
// the file gate on the hostname, so an unpinned render answers for whatever host runs the test.
const BOX = '{{ $_ := set .chezmoi "hostname" "daniel-box" }}{{ $_ := set .chezmoi "os" "linux" }}';

const parse = (text) =>
  new Set(text.split('\n').map((l) => l.trim()).filter((l) => l && !l.startsWith('#')));
const ignored = (agent) => parse(renderTemplate(BOX + fs.readFileSync(IGNORE, 'utf8'),
  { data: { agent, profile: 'server', work: false, in_toolbox: false } }));

// Pinned to daniel-box like the renders above: the telemetry env the owner check reads is off
// on darwin, so an unpinned render on the work Mac has no OTEL_RESOURCE_ATTRIBUTES to find.
const settings = (agent) => JSON.parse(renderTemplate(`${BOX}{{ includeTemplate "settings.base.json" . }}`,
  { data: { agent, profile: 'server', work: false, in_toolbox: false } }));

const onBox = (file, agent) => renderTemplate(
  `${BOX}${fs.readFileSync(file, 'utf8')}`,
  { data: { agent, profile: 'server', work: false, in_toolbox: false } },
);

test('an agent ignores every path its host package owns and every operator-only tool', { skip }, () => {
  const got = ignored(true);
  for (const p of AGENT_IGNORED) assert.ok(got.has(p), `${p} reaches the agent`);
  assert.ok(!got.has('.claude/operator'), 'the agent loses the operator CLAUDE.md it imports');
});

// The sweep prunes only its runner's home, so the agent needs its own copy and units.
test('the agent receives the retention sweep and its units', { skip }, () => {
  const got = ignored(true);
  for (const p of ['.local/bin/retention-sweep', '.config/systemd/user/retention-sweep*']) {
    assert.ok(!got.has(p), `${p} is withheld from the agent`);
  }
});

test('the operator keeps all of them and gets no operator/ copy', { skip }, () => {
  const got = ignored(false);
  for (const p of AGENT_IGNORED) {
    if (p === '.ssh') continue; // daniel-box ignores .ssh/config for its own reason.
    assert.ok(!got.has(p), `${p} is stripped from the operator`);
  }
  assert.ok(got.has('.claude/operator'));
});

test('a host whose chezmoi.toml predates the key renders as the operator', { skip }, () => {
  assert.strictEqual(renderTemplate('{{ includeTemplate "is-agent" . }}', { data: { work: false } }), '');
  assert.strictEqual(renderTemplate('{{ includeTemplate "is-agent" . }}', { data: { agent: true, work: false, profile: 'server' } }), 'true');
});

test('every agent-ignored path names a target the operator deploys', { skip }, (t) => {
  // An ignore rule with no target is silent, so a renamed tool would quietly reach the agent.
  // `managed` cannot pin the hostname or the OS, and on macOS it ignores all of .config/systemd,
  // so it is run against a copy of the source whose .chezmoiignore holds the patterns the
  // daniel-box operator renders. Every host then gets the same target list, and chezmoi still
  // does the glob and ancestor matching. Patterns only: a rendered comment can carry a literal
  // `{{`, which chezmoi would parse as a template.
  const sourceCopy = scratch(os.tmpdir(), 'agent-gate-src-', t);
  fs.cpSync(srcPath(), sourceCopy, { recursive: true });
  fs.writeFileSync(path.join(sourceCopy, '.chezmoiignore'), [...ignored(false)].join('\n'));
  const config = dataConfig({ agent: false, profile: 'server', work: false });
  const managed = execFileSync('chezmoi', ['--config', config, '--source', sourceCopy, '--destination', '/nonexistent-home',
    'managed', '--include', 'files,dirs'], { encoding: 'utf8' }).split('\n');
  for (const p of AGENT_IGNORED) {
    if (p === '.ssh') continue;
    const prefix = p.replace(/\*$/, '');
    assert.ok(managed.some((m) => m.startsWith(prefix)), `${p} matches no managed target`);
  }
});

test("the agent's settings drop the askpass helper and name its own artifacts path and owner", { skip }, () => {
  const agent = settings(true).env;
  const operator = settings(false).env;
  assert.strictEqual(agent.SUDO_ASKPASS, undefined);
  assert.strictEqual(agent.OTEL_RESOURCE_ATTRIBUTES, `process.owner=${require('node:os').userInfo().username}`);
  assert.strictEqual(operator.OTEL_RESOURCE_ATTRIBUTES, undefined);
  if (operator.CLAUDE_ARTIFACTS_HOST) {
    assert.strictEqual(agent.CLAUDE_ARTIFACTS_HOST,
      `${operator.CLAUDE_ARTIFACTS_HOST}-${require('node:os').userInfo().username}`);
  }
});

test("the agent runs neither the source re-add hook nor the operator's artifact server", { skip }, () => {
  const commands = (s) => Object.values(s.hooks).flat().flatMap((g) => g.hooks).map((h) => h.command);
  const agent = commands(settings(true));
  const operator = commands(settings(false));
  for (const hook of ['serve-artifacts.sh']) {
    assert.ok(!agent.some((c) => c.includes(hook)), `${hook} runs for the agent`);
  }
  // chezmoi-guard.sh registers twice. The re-add is its PostToolUse side; the `pre` side only
  // refuses an edit to a template's output, which the agent needs as much as the operator.
  const postCommands = (s) => s.hooks.PostToolUse.flatMap((g) => g.hooks).map((h) => h.command);
  assert.ok(!postCommands(settings(true)).some((c) => c.includes('chezmoi-guard.sh')),
    'the source re-add runs for the agent');
  assert.ok(postCommands(settings(false)).some((c) => c.includes('chezmoi-guard.sh')));
  assert.ok(agent.includes('~/.claude/hooks/chezmoi-guard.sh pre'), 'the agent lost the edit guard');
  assert.ok(operator.includes('~/.claude/hooks/chezmoi-guard.sh pre'));
  assert.ok(agent.some((c) => c.includes('guard-pre-tool-use.sh')), 'the agent lost its guard hooks');
});

test('the agent skips the scripts that need sudo, a tty or a toolchain its host package supplies', { skip }, () => {
  for (const rel of [
    ['.chezmoiscripts', 'os-unix', 'run_once_after_set-default-shell.sh.tmpl'],
    ['.chezmoiscripts', 'os-linux', 'run_onchange_after_install-cli-tools.sh.tmpl'],
    ['.chezmoiscripts', 'os-linux', 'run_onchange_after_install-tmux.sh.tmpl'],
    ['.chezmoiscripts', 'post-install', 'run_after_install-npm-globals.sh.tmpl'],
  ]) {
    const file = srcPath(...rel);
    assert.strictEqual(onBox(file, true).trim(), '', `${rel.at(-1)} runs for the agent`);
    assert.notStrictEqual(onBox(file, false).trim(), '', `${rel.at(-1)} no longer runs for the operator`);
  }
});

test("daniel-box's once-per-host timers stay off under the agent", { skip }, () => {
  for (const name of ['changelog-watch', 'otel-sweep', 'otel-savings-rollup']) {
    const file = srcPath('.chezmoiscripts', 'os-linux', `run_onchange_after_enable-${name}-timer.sh.tmpl`);
    assert.match(onBox(file, true), /disable --now/, `${name} enables under the agent`);
    assert.match(onBox(file, false), /enable --now/, `${name} no longer enables for the operator`);
  }
});

test("the agent's operator/CLAUDE.md is the user CLAUDE.md, rendered", { skip }, () => {
  const copy = renderFile(srcPath('private_dot_claude', 'operator', 'CLAUDE.md.tmpl'), { data: { agent: true, work: false, profile: 'server' } });
  const body = renderFile(srcPath('private_dot_claude', 'CLAUDE.md.tmpl'), { data: { agent: true, work: false, profile: 'server' } });
  assert.ok(body.length > 1000);
  assert.strictEqual(copy, body);
});

// The agent installs uv, the pinned Python and prek itself. The pins are the server's, and the
// tools.toml header says so.
const onHost = (file, agent, hostname, profile = 'server') => renderTemplate(
  `{{ $_ := set .chezmoi "hostname" "${hostname}" }}{{ $_ := set .chezmoi "os" "linux" }}${fs.readFileSync(file, 'utf8')}`,
  { data: { agent, profile, work: false } },
);
test("the retention-sweep timer enables on daniel-box and daniel-server, and nowhere else", { skip }, () => {
  const file = srcPath('.chezmoiscripts', 'os-linux', 'run_onchange_after_enable-retention-sweep-timer.sh.tmpl');
  for (const host of ['daniel-box', 'daniel-server']) {
    assert.match(onHost(file, false, host), /enable --now retention-sweep\.timer/, `${host} leaves the timer disabled`);
  }
  assert.match(onHost(file, true, 'daniel-box'), /enable --now retention-sweep\.timer/,
    "the agent's artifacts on daniel-box are never pruned");
  for (const [host, profile] of [['daniel-pi', 'server'], ['daniel-desktop', 'workstation']]) {
    assert.match(onHost(file, false, host, profile), /disable --now retention-sweep\.timer/, `${host} enables the timer`);
  }
});

test("disabling a timer clears its verdict, and the host that runs it keeps it", { skip }, () => {
  for (const [name, unit] of [
    ['changelog-watch', 'claude-changelog-watch'],
    ['otel-sweep', 'otel-sweep-watch'],
    ['otel-savings-rollup', 'otel-savings-rollup'],
    ['retention-sweep', 'retention-sweep'],
  ]) {
    const file = srcPath('.chezmoiscripts', 'os-linux', `run_onchange_after_enable-${name}-timer.sh.tmpl`);
    const clear = `unit-verdict" --clear ${unit} `;
    assert.ok(onHost(file, false, 'daniel-pi').includes(clear), `${name} leaves a stale verdict when it disables`);
    assert.ok(!onHost(file, false, 'daniel-box').includes(clear), `${name} clears the verdict it is about to write`);
  }
});

const PYTHON_TOOLS = srcPath('.chezmoiscripts', 'os-unix', 'run_onchange_after_install-python-tools.sh.tmpl');
const pins = () => {
  const table = fs.readFileSync(srcPath('.chezmoidata', 'tools.toml'), 'utf8')
    .split(/^\[toolchain\]$/m)[1].split(/^\[/m)[0];
  return Object.fromEntries([...table.matchAll(/^(\w+) = "([^"]+)"$/gm)].map((m) => [m[1], m[2]]));
};

test("the agent on a dev tooling host gets uv, the pinned Python and prek, and not the operator's extras", { skip }, () => {
  const { uv, prek, python } = pins();
  const agent = onHost(PYTHON_TOOLS, true, 'daniel-box');
  assert.match(agent, new RegExp(`UV_WANT='${uv}'`));
  assert.match(agent, new RegExp(`uv python install '${python}'`));
  assert.match(agent, new RegExp(`uv tool install --force 'prek==${prek}'`));
  assert.ok(!/uv python install 3\.12/.test(agent), 'the agent gets the vault-tooling interpreter');
  assert.ok(!/uv tool install 'ruff/.test(agent), 'the agent gets ruff');
  const operator = onHost(PYTHON_TOOLS, false, 'daniel-box');
  assert.match(operator, /uv python install 3\.12/);
  assert.match(operator, /uv tool install 'ruff==/);
});

test("the agent on a host outside the server's dev_tooling_hosts gets nothing from it", { skip }, () => {
  assert.strictEqual(onHost(PYTHON_TOOLS, true, 'daniel-desktop', 'workstation').trim(), '');
  assert.notStrictEqual(onHost(PYTHON_TOOLS, false, 'daniel-desktop', 'workstation').trim(), '');
});

// claude-transcript-scan runs as each of these users, and exits 3 without a gitleaks binary.
const GITLEAKS = srcPath('.chezmoiscripts', 'os-linux', 'run_onchange_after_install-gitleaks.sh.tmpl');
const gitleaksTag = () => /^gitleaks = \{ repo = "gitleaks\/gitleaks", tag = "([^"]+)" \}$/m
  .exec(fs.readFileSync(srcPath('.chezmoidata', 'tools.toml'), 'utf8'))[1];

test('the agent on daniel-server installs the pinned gitleaks into its own ~/.local/bin', { skip: skip || (process.platform !== 'linux' && 'linux only') }, (t) => {
  const tag = gitleaksTag();
  const home = scratch(os.tmpdir(), 'gitleaks-install-', t);
  const stubs = path.join(home, 'stubs');
  fs.mkdirSync(path.join(home, 'asset'), { recursive: true });
  fs.mkdirSync(stubs);
  fs.writeFileSync(path.join(home, 'asset', 'gitleaks'), '#!/bin/sh\n', { mode: 0o755 });
  execFileSync('tar', ['czf', path.join(home, 'asset.tgz'), '-C', path.join(home, 'asset'), 'gitleaks']);
  fs.writeFileSync(path.join(stubs, 'uname'), '#!/bin/sh\n[ "$1" = -m ] && echo x86_64 || echo Linux\n', { mode: 0o755 });
  // Serves the fixture archive for whatever URL it is asked for, and logs the URL.
  fs.writeFileSync(path.join(stubs, 'curl'),
    `#!/bin/sh\necho "$*" >> "$HOME/curl.log"\nwhile [ "$1" != -o ]; do shift; done\ncp ${JSON.stringify(path.join(home, 'asset.tgz'))} "$2"\n`,
    { mode: 0o755 });
  const script = path.join(home, 'install.sh');
  fs.writeFileSync(script, onHost(GITLEAKS, true, 'daniel-server'));
  execFileSync('sh', [script], { env: { HOME: home, PATH: `${stubs}:/usr/bin:/bin` } });

  assert.ok(fs.statSync(path.join(home, '.local', 'bin', 'gitleaks')).mode & 0o111, 'gitleaks is not executable');
  assert.strictEqual(fs.readFileSync(path.join(home, '.local', 'bin', '.versions', 'gitleaks'), 'utf8'), tag);
  assert.match(fs.readFileSync(path.join(home, 'curl.log'), 'utf8'),
    new RegExp(`/download/${tag}/gitleaks_${tag.slice(1)}_linux_x64\\.tar\\.gz`));
});

test("only the operator's daily transcript scan reads Loki", { skip }, () => {
  const unit = srcPath('dot_config', 'systemd', 'user', 'claude-transcript-scan.service.tmpl');
  for (const host of ['daniel-box', 'daniel-server']) {
    assert.match(onHost(unit, true, host), /^ExecStart=\S+ --since 25 --no-loki$/m, `the agent on ${host}`);
    assert.match(onHost(unit, false, host), /^ExecStart=\S+ --since 25$/m, `the operator on ${host}`);
  }
});

test('gitleaks installs for the operator everywhere, and for the agent only on agent tooling hosts', { skip }, () => {
  assert.match(onHost(GITLEAKS, true, 'daniel-box'), /install_release gitleaks /);
  assert.strictEqual(onHost(GITLEAKS, true, 'daniel-desktop', 'workstation').trim(), '');
  assert.match(onHost(GITLEAKS, false, 'daniel-desktop', 'workstation'), /install_release gitleaks /);
});

// The server's units run uv with --no-python-downloads against the Python this repo installs, so
// the two must name the same version. Since the server's H7.62 this repo is the only installer of
// the per-user uv and prek, and only Python is still shared. The oracle is the server repo's own
// file, read through tests/lib/homelab.js, never a literal copied here: a dated literal kept
// passing while the server moved (#1129). A pattern that finds nothing reads as a disagreement,
// so the server moving the pin fails here rather than passing on nothing.
const SERVER_PINS = {
  python: ['estate/vars.yml', /^host_python_version: "([^"]+)"$/m],
};

// Why our pins and the server's files disagree, one line per tool, or [] when they agree.
function serverPinProblems(ours, serverText) {
  return Object.entries(SERVER_PINS).flatMap(([tool, [file, re]]) => {
    const theirs = re.exec(serverText[file])?.[1];
    if (!theirs) return [`the server's ${file} no longer pins ${tool} in the shape this test reads`];
    return ours[tool] === theirs ? [] : [`${tool} is ${ours[tool]} here and ${theirs} in the server's ${file}`];
  });
}

test('the server-pin check accepts equal pins and reports a different or missing one', () => {
  const text = (python) => ({ [SERVER_PINS.python[0]]: `host_python_version: "${python}"\n` });
  const ours = { python: '3.14.6' };
  assert.deepStrictEqual(serverPinProblems(ours, text('3.14.6')), []);
  assert.deepStrictEqual(serverPinProblems(ours, text('3.14.7')),
    [`python is 3.14.6 here and 3.14.7 in the server's ${SERVER_PINS.python[0]}`]);
  assert.match(serverPinProblems(ours, { [SERVER_PINS.python[0]]: '' })[0], /no longer pins python/);
});

test('the tools.toml pins are the values the server repo installs', { skip }, async (t) => {
  const serverText = {};
  for (const [file] of Object.values(SERVER_PINS)) {
    const src = await homelabFile(file, HOMELAB_CANDIDATES, fetch);
    if (src.skip) return t.skip(src.skip);
    serverText[file] = src.text;
  }
  assert.deepStrictEqual(serverPinProblems(pins(), serverText), [], 'move the one that is behind');
});

test('claude_guard and claude_worktree deploy to the agent from this repo, with Claude Code', { skip }, () => {
  const config = dataConfig({ agent: true, profile: 'server', work: false });
  const managed = execFileSync('chezmoi', ['--config', config, '--source', SOURCE, '--destination', '/nonexistent-home',
    'managed', '--include', 'files'], { encoding: 'utf8' }).split('\n');
  for (const p of ['.local/bin/claude-guard', '.local/share/claude-guard/claude_guard/__init__.py',
    '.local/share/claude-worktree/claude_worktree.py',
    '.local/share/claude-worktree/claude_worktree_sweep.py', '.claude/hooks/prune-worktrees.py']) {
    assert.ok(managed.includes(p), `${p} is not deployed to the agent`);
  }
  const claude = srcPath('.chezmoiscripts', 'os-unix', 'run_once_after_install-claude.sh.tmpl');
  assert.notStrictEqual(onBox(claude, true).trim(), '', 'Claude Code is not installed for the agent');
});
