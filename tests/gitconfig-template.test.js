// Render checks for home/dot_gitconfig.tmpl.
//
// The bug these pin: every signing directive used to live inside
// `{{ if stat ~/.ssh/id_ed25519 }}`, so a machine whose key is named anything else got a
// gitconfig with no gpg.format, no commit.gpgsign and no signingkey — and committed
// unsigned in silence. Windows is exactly that machine: it signs with ~/.ssh/github-signing.
//
// `chezmoi execute-template` resolves `.chezmoi.homeDir` from $HOME, so pointing HOME at a
// scratch directory renders the template against a synthetic machine and exercises each
// key-detection branch for real rather than by grepping the template text.
const { test } = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { renderFile } = require('./lib/render');
const { scratch } = require('./lib/tmp');
const { have } = require('./lib/probe');
const { srcPath } = require('./lib/paths');

const TMPL = srcPath('dot_gitconfig.tmpl');
const skip = !have('chezmoi') ? 'chezmoi unavailable' : false;

function fakeHome(keys = []) {
  const d = scratch(os.tmpdir(), 'gitcfg-');
  fs.mkdirSync(path.join(d, '.ssh'));
  // stat() only cares that the path exists; contents are irrelevant to the branch.
  for (const k of keys) fs.writeFileSync(path.join(d, '.ssh', k), 'not-a-real-key\n', { mode: 0o600 });
  return d;
}
function render(home) {
  // --source pins the render to THIS checkout's .chezmoitemplates (is-wsl, is-desktop-linux),
  // which the WSL branch now pulls in via includeTemplate; without it chezmoi resolves shared
  // templates from ~/.local/share/chezmoi and a branch would be tested against main's copies.
  return renderFile(TMPL, { source: srcPath(), env: { ...process.env, HOME: home, USERPROFILE: home } });
}

// The key-detection probe and the credential helpers both live inside the template's
// non-darwin branch: macOS short-circuits at the top to a hardcoded block that names the
// 1Password signer and an inline public key, so a render on this OS never reaches them and
// a fake HOME cannot change that (chezmoi resolves .chezmoi.os from the running machine,
// with no override). Skipped off Linux for the same reason: a per-OS template branch can
// only be exercised by rendering on that actual OS, never by faking HOME.
test('signing policy is emitted even when no signing key is present', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const out = render(fakeHome([]));
  assert.match(out, /^\s*format = ssh$/m, 'gpg.format survives a missing key');
  assert.match(out, /^\s*gpgsign = true$/m, 'commit.gpgsign survives a missing key');
  assert.doesNotMatch(out, /signingkey/, 'but no key is claimed');
  // The point of the change: a machine like this now fails the commit instead of
  // quietly producing an unsigned one.
});

test('picks up ~/.ssh/id_ed25519 when it exists', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const out = render(fakeHome(['id_ed25519.pub']));
  assert.match(out, /signingkey = ~\/\.ssh\/id_ed25519\.pub/);
  assert.match(out, /^\s*gpgsign = true$/m);
});

test('falls back to the Windows signing key name', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  // Windows has no id_ed25519 — it signs with github-signing, which the old single
  // probe missed entirely. Only the .pub is on disk: the private key lives in Bitwarden's agent.
  const out = render(fakeHome(['github-signing.pub']));
  assert.match(out, /signingkey = ~\/\.ssh\/github-signing\.pub/);
});

test('prefers id_ed25519 when both keys exist', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const out = render(fakeHome(['id_ed25519.pub', 'github-signing.pub']));
  assert.match(out, /signingkey = ~\/\.ssh\/id_ed25519\.pub/);
  assert.doesNotMatch(out, /signingkey = ~\/\.ssh\/github-signing/, 'only one key is claimed');
});

test('never configures the cleartext credential store', { skip }, () => {
  // `helper = store` writes the token to ~/.git-credentials in plaintext; it used to be
  // the fallback for every non-Windows, non-macOS, non-"microsoft"-kernel host.
  // Anchored to a config line: the surrounding comment names `helper = store` on purpose.
  assert.doesNotMatch(fs.readFileSync(TMPL, 'utf8'), /^\s*helper\s*=\s*store\s*$/m, 'no branch of the template sets it');
  assert.doesNotMatch(render(fakeHome([])), /^\s*helper\s*=\s*store\s*$/m, 'nor does a render');
});

test('no credential helper names a Windows .exe', { skip }, () => {
  // The WSL branch used to point every non-GitHub host at git-credential-manager.exe, and fell
  // back to it for github.com too when gh was missing. Launching a .exe from WSL takes the
  // VM-mode interop path, which leaks a spinning CPU thread per call (microsoft/WSL#41173) —
  // and a credential helper runs on every HTTPS fetch and push. Comments may still name it.
  // `#` lines survive into the rendered gitconfig (they are git comments, not template
  // comments), so both sides are filtered the same way.
  // Scoped to helper lines: the Windows branch names OpenSSH's ssh.exe for transport on purpose.
  const exeHelpers = (text) => text.split('\n')
    .filter((l) => !l.trimStart().startsWith('#') && /^\s*helper\s*=.*\.exe\b/.test(l));
  assert.deepStrictEqual(exeHelpers(fs.readFileSync(TMPL, 'utf8')), [], 'no branch of the template names a .exe helper');
  // A render on this machine covers whichever branch it actually takes.
  assert.deepStrictEqual(exeHelpers(render(fakeHome([]))), [], 'nor does a render');
});

test('non-GitHub hosts still get a credential helper', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  // Dropping the manager without a replacement would leave non-GitHub HTTPS remotes with no
  // helper at all — gh only answers for hosts it is logged in to.
  const out = render(fakeHome([]));
  const generic = out.split('\n').find((l) => /^\s*helper\s*=/.test(l) && !/gh auth/.test(l));
  assert.ok(generic, 'a non-gh helper is configured');
  assert.match(generic, /cache --timeout=/, 'and it is the in-memory cache, not a .exe or the cleartext store');
});

test('always points at an allowed_signers file', { skip }, () => {
  const home = fakeHome([]);
  assert.match(render(home), new RegExp(`allowedSignersFile = ${home}/\\.config/git/allowed_signers`));
});

// allowed_signers has to list the key the gitconfig above signs with, or every local
// `git log --show-signature` reports "No principal matched" -- which is what Windows did:
// this template only ever read id_ed25519.pub, and Windows signs with github-signing.pub.
const SIGNERS = srcPath('dot_config', 'git', 'allowed_signers.tmpl');
function renderSigners(pubs) {
  const home = fakeHome();
  for (const [name, key] of Object.entries(pubs)) {
    fs.writeFileSync(path.join(home, '.ssh', name), `ssh-ed25519 ${key} a comment\n`);
  }
  return renderFile(SIGNERS, { source: srcPath(), env: { ...process.env, HOME: home, USERPROFILE: home } });
}

test('allowed_signers lists the Windows signing key', { skip }, () => {
  const out = renderSigners({ 'github-signing.pub': 'WINDOWSKEY' });
  assert.match(out, /^danielh\.2018@gmail\.com ssh-ed25519 WINDOWSKEY$/m);
});

test('allowed_signers prefers id_ed25519, like the gitconfig', { skip }, () => {
  const out = renderSigners({ 'id_ed25519.pub': 'LINUXKEY', 'github-signing.pub': 'WINDOWSKEY' });
  assert.match(out, /^danielh\.2018@gmail\.com ssh-ed25519 LINUXKEY$/m);
  assert.doesNotMatch(out, /WINDOWSKEY/);
});

// PowerShell has no `cut`, and a template that fails to render leaves the deployed file stale.
test('allowed_signers renders with no external command on PATH', { skip }, () => {
  const home = fakeHome();
  fs.writeFileSync(path.join(home, '.ssh', 'github-signing.pub'), 'ssh-ed25519 AAAAwin some long comment\r\n');
  const chezmoi = process.platform === 'win32' ? 'chezmoi.exe' : 'chezmoi';
  const dir = process.env.PATH.split(path.delimiter).find((d) => fs.existsSync(path.join(d, chezmoi)));
  const r = spawnSync(path.join(dir, chezmoi), ['--source', srcPath(), 'execute-template'], {
    input: fs.readFileSync(SIGNERS, 'utf8'),
    encoding: 'utf8',
    env: { ...process.env, HOME: home, USERPROFILE: home, PATH: home },
  });
  assert.strictEqual(r.status, 0, r.stderr);
  assert.match(r.stdout, /^danielh\.2018@gmail\.com ssh-ed25519 AAAAwin$/m);
});

test('allowed_signers keeps only the 1Password key without a local one', { skip }, () => {
  assert.strictEqual(renderSigners({}).trim().split('\n').length, 1);
});


// rerere's cache lives in the shared .git, so with autoupdate a resolution another session
// recorded for the same conflict text was replayed and staged into this one's merge, dropping
// the PR's own lines behind a "clean" result (#862). Without autoupdate the replayed path stays
// unmerged and `git commit` refuses until it is reviewed and added.
test('rerere never stages a replayed resolution', { skip }, () => {
  const configLines = (text) => text.split('\n').filter((l) => !l.trimStart().startsWith('#'));
  assert.deepStrictEqual(configLines(fs.readFileSync(TMPL, 'utf8')).filter((l) => /^\s*autoupdate\s*=/.test(l)), [],
    'no branch of the template sets rerere.autoupdate');
  const out = render(fakeHome([]));
  assert.doesNotMatch(out, /^\s*autoupdate\s*=/m, 'nor does a render');
  assert.match(out, /^\[rerere\]\n\s*enabled = true$/m, 'rerere itself stays on for stacked rebases');
});

// A rebase or a conflict has to read the same on every machine, so an OS condition may only
// hold what genuinely differs per OS: signing, SSH transport, credential helpers and line
// endings. Only
// Linux renders this template here, so the template text is the one oracle for darwin.
const PER_OS_KEYS = new Set([
  'user.signingkey', 'gpg.format', 'gpg "ssh".program', 'gpg "ssh".allowedSignersFile',
  'commit.gpgsign', 'tag.gpgsign', 'credential.helper', 'credential "https://github.com".helper',
  'core.autocrlf', 'core.sshCommand',
]);
function keysUnderAnOsCondition(text) {
  const isOs = (cond) => /\.chezmoi\.os|is-wsl/.test(cond);
  const stack = [];
  const found = [];
  let section = '';
  for (const line of text.split('\n')) {
    const directive = line.match(/^\{\{-?\s*(if|else if|else|end)\b(.*?)-?\}\}\s*$/);
    if (directive) {
      const [, kind, cond] = directive;
      if (kind === 'if') stack.push(isOs(cond));
      else if (kind === 'else if') stack.push(stack.pop() || isOs(cond));
      else if (kind === 'end') stack.pop();
      continue;
    }
    if (line.trimStart().startsWith('#')) continue;
    const header = line.match(/^\[(.+)\]\s*$/);
    if (header) { section = header[1]; continue; }
    const key = line.match(/^\s+([\w.]+)\s*=/);
    if (key && (stack.includes(true) || line.includes('.chezmoi.os'))) found.push(`${section}.${key[1]}`);
  }
  return found;
}

test('only signing, SSH transport, credential and line-ending settings differ by OS', () => {
  const found = keysUnderAnOsCondition(fs.readFileSync(TMPL, 'utf8'));
  for (const k of ['user.signingkey', 'gpg "ssh".program', 'credential.helper', 'core.autocrlf', 'core.sshCommand']) {
    assert.ok(found.includes(k), `the census still sees ${k}`);
  }
  assert.deepStrictEqual(found.filter((k) => !PER_OS_KEYS.has(k)), []);
});

// A `diff "sops"` textconv made `git diff` and `git log -S` print a secrets file tagged
// `diff=sops` as plaintext (#1263). A secrets diff shows ciphertext; read a change with sops.
test('no diff driver decrypts SOPS files', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const home = fakeHome([]);
  const bin = path.join(home, 'bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'sops'), '#!/bin/sh\n', { mode: 0o755 });
  const out = renderFile(TMPL, {
    source: srcPath(),
    env: { ...process.env, HOME: home, PATH: `${bin}${path.delimiter}${process.env.PATH}` },
  });
  assert.doesNotMatch(out, /^\[diff "sops"\]/m);
  assert.doesNotMatch(out, /textconv/);
});

test('Linux gets the same conflict and moved-line styles as macOS', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const out = render(fakeHome([]));
  assert.match(out, /^\s*conflictstyle = zdiff3$/m);
  assert.match(out, /^\s*colorMoved = zebra$/m);
});

// Bitwarden's agent is reachable only over a Windows named pipe, which Git for Windows' MSYS
// ssh and ssh-keygen cannot open.
test('Windows routes push and signing through Windows OpenSSH', { skip }, (t) => {
  if (process.platform !== 'win32') return t.skip('the Windows branch renders only on Windows');
  const out = render(fakeHome(['github-signing.pub']));
  assert.match(out, /^\s*sshCommand = C:\/Windows\/System32\/OpenSSH\/ssh\.exe$/m);
  assert.match(out, /^\s*program = C:\/Windows\/System32\/OpenSSH\/ssh-keygen\.exe$/m);
});

test('Linux keeps its own ssh for push and signing', { skip }, (t) => {
  if (process.platform !== 'linux') return t.skip('renders the darwin branch off Linux');
  const out = render(fakeHome(['id_ed25519.pub']));
  assert.doesNotMatch(out, /sshCommand/);
  assert.doesNotMatch(out, /OpenSSH/);
});
