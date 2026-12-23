// Regression guard for home/dot_local/bin/executable_unitq.
// unitq carries a blanket `Bash(unitq:*)` allow rule while it prints what systemctl cat and
// show return, so the rule is defensible only while every value that can hold a secret is
// removed by structure. The tests load it as a module, point SYSTEMCTL at a fake that prints
// a fixture unit holding one canary in every secret-bearing position, and record the argv the
// fake was given.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('./lib/tmp');
const { srcPath } = require('./lib/paths');
const { run } = require('./lib/run');

const TOOL = process.env.UNITQ_UNDER_TEST || srcPath('dot_local', 'bin', 'executable_unitq');

let skip = false;
try {
  execFileSync('python3', ['--version'], { stdio: 'ignore' });
} catch {
  skip = 'python3 unavailable';
}

// The names and values envq and unitq must judge by the same rule.
const CASES = require('./fixtures/credential-cases.json');
const CANARY = 'c4n4ry-s3cr3t-9f8e7d';
const DIR = scratch(os.tmpdir(), 'unitq-');
const CAT = [
  '# /etc/systemd/system/claude-land@.service',
  `# a comment that mentions ${CANARY}`,
  '[Unit]',
  'Description=Land a PR',
  '',
  '[Service]',
  'User=ubuntu',
  'WorkingDirectory=/home/ubuntu/server',
  `Environment=LAND_DEADLINE=28800 DEBUG=yes CACHE=/var/cache/land TOKEN=${CANARY}`,
  `Environment="QUOTED=${CANARY} x" TIMEOUT=30s`,
  'EnvironmentFile=/etc/homelab/land.env',
  `ExecStart=/usr/bin/curl -H "Authorization: Bearer ${CANARY}" --token=${CANARY} -p${CANARY} -v https://x/${CANARY}`,
  `ExecStartPre=-/bin/sh -c 'echo ${CANARY}'`,
  `SetCredential=api-key:${CANARY}`,
  `ExecStop=/bin/kill \\`,
  `    ${CANARY}`,
  'Environment=MODE=on \\',
  '  # a comment does not end the continuation',
  `  PASSWORD=${CANARY} \\`,
  `  token=${CANARY}`,
  'TimeoutStartSec=300',
  '',
].join('\n');
const SHOW = [
  `ExecStart={ path=/usr/bin/claude-transcript-scan ; argv[]=/usr/bin/claude-transcript-scan --key ${CANARY} ; ignore_errors=no }`,
  `Environment=LAND_DEADLINE=28800 TOKEN=${CANARY}`,
  `SetCredential=api-key:${CANARY}`,
  'User=ubuntu',
  'ActiveState=active',
  'ExecMainPID=4242',
  '',
].join('\n');
fs.writeFileSync(path.join(DIR, 'cat.txt'), CAT);
fs.writeFileSync(path.join(DIR, 'show.txt'), SHOW);
const FAKE = path.join(DIR, 'systemctl');
fs.writeFileSync(FAKE, `#!${process.execPath}
const fs = require('node:fs');
const args = process.argv.slice(2);
fs.writeFileSync(${JSON.stringify(path.join(DIR, 'argv.json'))}, JSON.stringify(args));
const sub = args.find((a) => a === 'cat' || a === 'show');
process.stdout.write(fs.readFileSync(${JSON.stringify(DIR)} + '/' + sub + '.txt', 'utf8'));
`);
fs.chmodSync(FAKE, 0o755);

const SEAM = `
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader('unitq', sys.argv[1])
mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('unitq', loader))
loader.exec_module(mod)
mod.SYSTEMCTL = sys.argv[2]
sys.exit(mod.main(sys.argv[3:]))
`;

function unitq(args) {
  return run('python3', ['-c', SEAM, TOOL, FAKE, ...args]);
}

// unitq's stdout lines for `args`, when systemctl prints `lines`.
function reading(sub, lines, args, t) {
  const file = path.join(DIR, `${sub}.txt`);
  const kept = fs.readFileSync(file, 'utf8');
  t.after(() => fs.writeFileSync(file, kept));
  fs.writeFileSync(file, `${lines.join('\n')}\n`);
  return unitq([sub, ...args]).stdout.trimEnd().split('\n');
}
const argv = () => JSON.parse(fs.readFileSync(path.join(DIR, 'argv.json'), 'utf8'));

test('no canary survives cat or show', { skip }, () => {
  for (const args of [['cat', 'claude-land@.service'], ['show', 'x.service', 'ExecStart',
    'Environment', 'SetCredential', 'User']]) {
    const r = unitq(args);
    assert.ok(!(r.stdout + r.stderr).includes(CANARY), args.join(' '));
  }
});

test('cat keeps plain values, names, the binary and flag names', { skip }, () => {
  assert.deepStrictEqual(unitq(['cat', 'claude-land@.service']).stdout.split('\n'), [
    '# /etc/systemd/system/claude-land@.service',
    '[Unit]',
    'Description=Land a PR',
    '',
    '[Service]',
    'User=ubuntu',
    'WorkingDirectory=/home/ubuntu/server',
    'Environment=LAND_DEADLINE=28800 DEBUG=yes CACHE=/var/cache/land TOKEN=<value>',
    'Environment=QUOTED=<value> TIMEOUT=30s',
    'EnvironmentFile=/etc/homelab/land.env',
    'ExecStart=/usr/bin/curl -H <arg> --token=<v> <arg> -v <arg>',
    'ExecStartPre=-/bin/sh -c <arg>',
    'SetCredential=api-key:<value>',
    'ExecStop=<command>',
    '<line>',
    'Environment=<value>',
    '<line>',
    '<line>',
    'TimeoutStartSec=300',
    '',
  ]);
});

test('show gives an Exec property as its path and Environment as names', { skip }, () => {
  assert.deepStrictEqual(unitq(['show', 'x.service', 'ExecStart', 'Environment']).stdout
    .split('\n').slice(0, 6), [
    'ExecStart=/usr/bin/claude-transcript-scan',
    'Environment=LAND_DEADLINE=28800 TOKEN=<value>',
    'SetCredential=<value>',
    'User=ubuntu',
    'ActiveState=active',
    'ExecMainPID=4242',
  ]);
});

test('every shared credential case is hidden or printed as the table says', { skip }, (t) => {
  const want = CASES.map(({ name, value, unitq: w }) => `${name}=${w === 'print' ? value : '<value>'}`);
  const pairs = CASES.map(({ name, value }) => `${name}=${value}`);
  assert.deepStrictEqual(reading('cat', pairs.map((p) => `Environment=${p}`), ['a.service'], t),
    want.map((w) => `Environment=${w}`));
  // The same pair inside a directive unitq has no rule for.
  assert.deepStrictEqual(reading('cat', pairs.map((p) => `X=a ${p} b`), ['a.service'], t),
    want.map((w) => `X=a ${w} b`));
});

test('directives that can carry a secret keep only their harmless part', { skip }, (t) => {
  const lines = {
    [`StandardInputText=${CANARY}`]: 'StandardInputText=<value>',
    [`StandardInputData=${CANARY}`]: 'StandardInputData=<value>',
    [`LogExtraFields=SITE=${CANARY} LEVEL=3`]: 'LogExtraFields=SITE=<value> LEVEL=3',
    [`What=//user:${CANARY}@nas/share`]: 'What=//<login>@nas/share',
    [`Options=rw,uid=1000,password=${CANARY}\\,x,_netdev`]: 'Options=rw,uid=1000,password=<value>,_netdev',
    'StandardInputData=': 'StandardInputData=',
    'TemporaryFileSystem=/tmp:mode=1777,size=65536k': 'TemporaryFileSystem=/tmp:mode=1777,size=65536k',
    [`X="note=a ${CANARY}" y`]: 'X=note=<value> y',
    [`X="note=${CANARY}`]: 'X="note=<value>',
  };
  for (const sub of ['cat', 'show']) {
    const args = sub === 'cat' ? ['a.mount'] : ['a.mount', 'What'];
    assert.deepStrictEqual(reading(sub, Object.keys(lines), args, t), Object.values(lines), sub);
  }
});

test('a description that is a command line loses its arguments, and another keeps its words', { skip }, (t) => {
  const lines = {
    [`Description=[systemd-run] /usr/bin/curl --token ${CANARY}`]: 'Description=[systemd-run] /usr/bin/curl --token <arg>',
    [`Description=/usr/bin/curl ${CANARY}`]: 'Description=/usr/bin/curl <arg>',
    'Description=Land a PR': 'Description=Land a PR',
  };
  for (const [sub, args] of [['cat', ['a.service']], ['show', ['a.service', 'Description']]]) {
    assert.deepStrictEqual(reading(sub, Object.keys(lines), args, t), Object.values(lines), sub);
  }
});

test('runs a fixed systemctl invocation, --user included', { skip }, () => {
  unitq(['cat', '--user', 'a.service', 'b.timer']);
  assert.deepStrictEqual(argv(), ['--user', 'cat', '--no-pager', '--', 'a.service', 'b.timer']);
  unitq(['show', 'a.service', 'ExecStart', 'User']);
  assert.deepStrictEqual(argv(), ['show', '--no-pager', '-p', 'ExecStart,User', '--', 'a.service']);
});

test('refuses a unit or property that could become a flag or a shell word', { skip }, () => {
  fs.rmSync(path.join(DIR, 'argv.json'), { force: true });
  for (const args of [['cat'], ['cat', '--root=/x'], ['cat', 'a;id'], ['show', 'a.service'],
    ['show', 'a.service', '-p'], ['show', 'a.service', 'Exec,Start'], ['edit', 'a.service']]) {
    const r = unitq(args);
    assert.strictEqual(r.code, 2, args.join(' '));
    assert.strictEqual(r.stdout, '', args.join(' '));
  }
  assert.ok(!fs.existsSync(path.join(DIR, 'argv.json')), 'systemctl was started');
});
