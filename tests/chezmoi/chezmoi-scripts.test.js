// Render + behavior coverage for the ~20 bootstrap scripts under home/.chezmoiscripts/.
//
// Part 1 (render sweep): every *.sh.tmpl is discovered dynamically (so a newly added script
// is covered automatically), rendered via `chezmoi execute-template --source <repo>` (the
// --source flag makes `include` directives resolve against this worktree), and the output is
// checked with `bash -n`. Every *.ps1.tmpl is rendered only (no pwsh on this machine).
//
// Part 2 (behavior): the riskiest scripts (chsh, sudo+/etc edits, sudo+systemctl, curl|sh,
// sudo+apt) are driven as RENDERED scripts under a PATH-shim sandbox. PATH is fully REPLACED (not merely
// prepended) with a temp dir of stub executables that log their argv to a file and exit
// 0/controllable -- so no real chsh/sudo/systemctl/getent call ever reaches the real system,
// regardless of which branch a test takes. Every mutating step in all three scripts is
// wrapped in `sudo`, and the sudo stub never execs the wrapped command, which is what makes
// this safe even for branches that would otherwise touch real system files.
//
// Offline. Skips cleanly if chezmoi or bash unavailable.
//
// This file holds Part 1 and the os-unix half of Part 2. The other behavior tests are split by
// the guard their scripts render behind: chezmoi-scripts-wsl.test.js (os-linux/wsl),
// chezmoi-scripts-linux.test.js (os-linux, any profile) and chezmoi-scripts-workstation.test.js
// (os-linux, workstation and desktop only). The sandbox helpers, the skip gates and the shared
// sudo stub are tests/lib/chezmoi-scripts.js.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { renderFile, renderTemplate } = require('../lib/render');
const {
  REPO, SCRIPTS_DIR, skip, skipTty, tmpdir, realBin, readLog, runSh, SUDO_STUB,
} = require('../lib/chezmoi-scripts');

function walk(dir) {
  let out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const p = path.join(dir, entry.name);
    if (entry.isDirectory()) out = out.concat(walk(p));
    else out.push(p);
  }
  return out;
}

const ALL_FILES = walk(SCRIPTS_DIR);
const SH_TMPLS = ALL_FILES.filter((f) => f.endsWith('.sh.tmpl')).sort();
const PS1_TMPLS = ALL_FILES.filter((f) => f.endsWith('.ps1.tmpl')).sort();

// --- Part 1: render-and-parse sweep ---------------------------------------------------------

for (const file of SH_TMPLS) {
  const rel = path.relative(REPO, file);
  test(`renders and bash -n parses: ${rel}`, { skip }, () => {
    const rendered = renderFile(file);
    const dir = tmpdir('chezmoi-sh-');
    const out = path.join(dir, 'rendered.sh');
    fs.writeFileSync(out, rendered);
    execFileSync('bash', ['-n', out], { stdio: ['ignore', 'pipe', 'pipe'] });
  });
}

for (const file of PS1_TMPLS) {
  const rel = path.relative(REPO, file);
  // No pwsh on this machine -- rendering-only coverage, no syntax check.
  test(`renders: ${rel}`, { skip }, () => {
    renderFile(file);
  });
}

// The installer reads settings.json. Asked for a channel that is below minimumVersion, it reports
// success and leaves no launcher.
test('a first Claude Code install asks for the minimum version the settings set', { skip }, () => {
  const script = renderFile(path.join(SCRIPTS_DIR, 'os-unix', 'run_once_after_install-claude.sh.tmpl'), { profile: 'server' });
  const settings = JSON.parse(renderTemplate('{{ includeTemplate "settings.base.json" . }}', { profile: 'server' }));
  assert.ok(settings.minimumVersion, 'the settings set no minimumVersion');
  assert.ok(script.includes(`\nbash "$tmp" ${settings.minimumVersion}\n`), script.slice(-300));
});

// --- Part 1b: WSL scripts, rendered with the is-wsl guard bypassed ---------------------------
//
// Part 1 renders these to an empty string off WSL, so `bash -n` on the result proves nothing and
// a broken WSL script stays green on every non-WSL machine that runs this suite. Strip the two
// leading `{{ if }}` guards and their two trailing `{{ end }}`s and render the body directly, so
// the includeTemplate resolution and the shell syntax are checked everywhere.
//
// Only the guards are removed -- the body is rendered by the real chezmoi, so a template error
// inside it still fails here.
function renderWslBody(file) {
  const lines = fs.readFileSync(file, 'utf8').split('\n');
  assert.match(lines[1], /includeTemplate "is-wsl"/, `${path.basename(file)}: expected an is-wsl guard on line 2`);
  const body = lines.slice(2).filter((l) => l.trim() !== '{{ end -}}').join('\n');
  return execFileSync('chezmoi', ['execute-template', '--source', REPO], { input: body, encoding: 'utf8' });
}

const WSL_TMPLS = SH_TMPLS.filter((f) => f.includes(`${path.sep}wsl${path.sep}`));

test('the WSL script set is non-empty (guards against a silent glob change)', { skip }, () => {
  assert.ok(WSL_TMPLS.length >= 5, `expected >=5 WSL scripts, found ${WSL_TMPLS.length}`);
});

for (const file of WSL_TMPLS) {
  const rel = path.relative(REPO, file);
  test(`renders past the is-wsl guard and bash -n parses: ${rel}`, { skip }, () => {
    const dir = tmpdir('chezmoi-wsl-');
    const out = path.join(dir, 'rendered.sh');
    fs.writeFileSync(out, renderWslBody(file));
    execFileSync('bash', ['-n', out], { stdio: ['ignore', 'pipe', 'pipe'] });
  });
}

// claude-guard is 3.15-only, and a hook that cannot find that interpreter stops judging commands.
test('the Windows CLI installer provisions the pinned Python with the pinned uv', { skip }, () => {
  const src = fs.readFileSync(path.join(SCRIPTS_DIR, 'os-windows', 'run_onchange_install-cli-tools.ps1.tmpl'), 'utf8');
  const out = renderTemplate(`{{ $_ := set .chezmoi "os" "windows" }}${src}`);
  assert.match(out, /tool run --from 'uv==\d+\.\d+\.\d+' uv python install '3\.\d+\.\d+'/);
  assert.match(out, /python install 3\.12 --default/, 'plain python must stay 3.12');
});

// The Docker installer used to hand-roll the keyring/source/apt-get dance that apt_repo_add
// already does for the GitHub CLI and three apps in install-apps. Pin the shared call so it does
// not drift back: the failure it prevents is a second implementation of apt repo setup diverging
// from the one linux-install.sh tests cover.
test('install-docker-engine adds its apt repo via the shared helper', { skip }, () => {
  const src = fs.readFileSync(path.join(SCRIPTS_DIR, 'os-linux', 'wsl', 'run_once_after_install-docker-engine.sh.tmpl'), 'utf8');
  assert.match(src, /apt_repo_add docker https:\/\/download\.docker\.com/);
  assert.match(src, /signed-by=__KEYRING__/, 'the source line must let apt_repo_add fill in the keyring path');
  assert.doesNotMatch(src, /sudo tee "\$DOCKER_LIST"/, 'writing the .list by hand is what apt_repo_add replaced');
  assert.doesNotMatch(src, /gpg --dearmor|install -m 0644 "\$tmpk"/, 'keyring handling belongs to apt_repo_add');

  const rendered = renderWslBody(path.join(SCRIPTS_DIR, 'os-linux', 'wsl', 'run_once_after_install-docker-engine.sh.tmpl'));
  assert.match(rendered, /^apt_repo_add\(\) \{/m, 'linux-install.sh must actually be inlined');
});

// --- Part 2: behavior tests, os-unix scripts -------------------------------------------------

// 2a. os-unix/run_once_after_set-default-shell.sh.tmpl ---------------------------------------
{
  const SDS_SRC = path.join(SCRIPTS_DIR, 'os-unix', 'run_once_after_set-default-shell.sh.tmpl');

  const CHSH_STUB = '#!/bin/sh\necho "chsh $*" >> "$STUB_LOG"\nexit 0\n';
  const ID_STUB = '#!/bin/sh\necho testuser\n';
  const ZSH_STUB = '#!/bin/sh\nexit 0\n';
  const GETENT_STUB = [
    '#!/bin/sh',
    'if [ "$1" = "passwd" ]; then',
    '  echo "testuser:x:1000:1000::/home/testuser:${TEST_CURRENT_SHELL:-/bin/bash}"',
    'fi',
    '',
  ].join('\n');

  // currentShell: '/bin/bash' (not zsh yet) or 'zsh' (converged). zshInstalled:false means no
  // zsh stub is placed on PATH, so `command -v zsh` reports nothing.
  function sdsSandbox({ zshInstalled = true, currentShell = '/bin/bash' } = {}) {
    const dir = tmpdir('sds-');
    const logFile = path.join(dir, 'log.txt');
    fs.writeFileSync(logFile, '');
    fs.writeFileSync(path.join(dir, 'sudo'), SUDO_STUB, { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'chsh'), CHSH_STUB, { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'getent'), GETENT_STUB, { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'id'), ID_STUB, { mode: 0o755 });
    let zshPath = null;
    if (zshInstalled) {
      zshPath = path.join(dir, 'zsh');
      fs.writeFileSync(zshPath, ZSH_STUB, { mode: 0o755 });
    }
    fs.symlinkSync(realBin('cut'), path.join(dir, 'cut'));
    fs.symlinkSync(realBin('awk'), path.join(dir, 'awk'));
    fs.symlinkSync(realBin('grep'), path.join(dir, 'grep'));
    const rendered = renderFile(SDS_SRC);
    const scriptFile = path.join(dir, 'rendered.sh');
    fs.writeFileSync(scriptFile, rendered);
    const env = {
      PATH: dir, HOME: dir, STUB_LOG: logFile,
      TEST_CURRENT_SHELL: currentShell === 'zsh' ? zshPath : currentShell,
    };
    return { scriptFile, env, logFile, zshPath };
  }

  // Deferring rather than skipping is the whole point: run_once records success against the
  // script's contents, so an exit 0 with zsh absent burns the marker and the login shell is
  // never set on that machine. install-cli-tools defers whenever sudo cannot prompt, which puts
  // an ordinary first apply here before zsh exists -- that is how a freshly provisioned Fedora
  // box ended up stuck on bash with no error to show for it.
  test('set-default-shell.sh.tmpl: zsh not installed -> defers with exit 1, no chsh/sudo calls', { skip }, () => {
    const { scriptFile, env, logFile } = sdsSandbox({ zshInstalled: false });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 1, 'must defer; exit 0 would record run_once done forever');
    assert.strictEqual(readLog(logFile), '');
  });

  test('set-default-shell.sh.tmpl: login shell already zsh -> exits 0, no chsh/sudo calls', { skip }, () => {
    const { scriptFile, env, logFile } = sdsSandbox({ currentShell: 'zsh' });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.strictEqual(readLog(logFile), '');
  });

  test('set-default-shell.sh.tmpl: headless (no tty) -> defers with exit 1, no chsh/sudo calls', { skip }, () => {
    const { scriptFile, env, logFile } = sdsSandbox();
    const { status } = runSh(scriptFile, env); // tty:false (default) -> [ -t 0 ] is false
    assert.strictEqual(status, 1);
    assert.strictEqual(readLog(logFile), '');
  });

  test('set-default-shell.sh.tmpl: interactive + sudo available -> sudo chsh invoked with the zsh path', { skip: skipTty }, () => {
    const { scriptFile, env, logFile, zshPath } = sdsSandbox();
    const { status } = runSh(scriptFile, env, { tty: true });
    assert.strictEqual(status, 0);
    const log = readLog(logFile);
    assert.ok(log.includes(`sudo chsh -s ${zshPath} testuser`), `expected sudo chsh call in log:\n${log}`);
  });

  test('set-default-shell.sh.tmpl: interactive + sudo unavailable -> falls back to plain chsh', { skip: skipTty }, () => {
    const { scriptFile, env, logFile, zshPath } = sdsSandbox();
    env.SUDO_PROBE_EXIT = '1';
    const { status } = runSh(scriptFile, env, { tty: true });
    assert.strictEqual(status, 0);
    const log = readLog(logFile);
    assert.ok(log.includes(`\nchsh -s ${zshPath}`), `expected plain chsh fallback in log:\n${log}`);
    assert.ok(!log.includes('sudo chsh'), `sudo chsh should not have been invoked:\n${log}`);
  });
}

// 2d. os-unix/run_onchange_after_install-python-tools.sh.tmpl ------------------------------------
// No sudo here, but it curl|sh's a remote installer, so the sandbox stubs curl (never reaches
// the network) and uv (never installs anything). The fake installer the curl stub writes is
// executed for real by the script's `sh`, which is what proves UV_INSTALL_DIR /
// INSTALLER_NO_MODIFY_PATH are actually handed to it.
{
  const PT_SRC = path.join(SCRIPTS_DIR, 'os-unix', 'run_onchange_after_install-python-tools.sh.tmpl');

  const UNAME_STUB = '#!/bin/sh\necho "${TEST_UNAME_S:-Linux}"\n';

  // Logs its argv, then writes a stand-in for astral's install.sh to the -o path. The stand-in
  // records the env it was invoked with and drops a uv stub in UV_INSTALL_DIR, so the script's
  // post-install `command -v uv` probe resolves exactly as it would after a real install.
  const CURL_STUB = [
    '#!/bin/sh',
    'echo "curl $*" >> "$STUB_LOG"',
    '[ "${CURL_EXIT:-0}" = "0" ] || exit "$CURL_EXIT"',
    'out=""; prev=""',
    'for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done',
    'cat > "$out" <<EOF',
    'echo "uv-installer UV_INSTALL_DIR=\\$UV_INSTALL_DIR INSTALLER_NO_MODIFY_PATH=\\$INSTALLER_NO_MODIFY_PATH" >> "$STUB_LOG"',
    'mkdir -p "\\$UV_INSTALL_DIR"',
    'cp "$STUB_DIR/uv.payload" "\\$UV_INSTALL_DIR/uv"',
    'EOF',
    'exit 0',
  ].join('\n');

  // `uv tool install [--force] <name>==<version>` materializes <name> in the stub dir (always on
  // PATH) so the script's final command -v sweep sees the tools a real install would have
  // produced. The last argument is the package, so a flag before it does not matter. The `==` is stripped here because the script pins every version from tools.toml, and the binary
  // a real `uv tool install ruff==X` leaves behind is still named `ruff`.
  //
  // `--version` answers TEST_UV_VERSION, because the script reinstalls uv when the version on
  // PATH differs from the pin — the half that decides whether an already-provisioned machine
  // ever moves. It is logged like everything else, so a probe is visible in the log.
  // UV_FAIL_CMD fails one subcommand (`python install`) and leaves the rest working.
  const UV_STUB = [
    '#!/bin/sh',
    'echo "uv $*" >> "$STUB_LOG"',
    'if [ "$1" = "--version" ]; then echo "uv ${TEST_UV_VERSION:-0.0.0}"; exit 0; fi',
    '[ "$1 $2" = "${UV_FAIL_CMD:-}" ] && exit 1',
    'if [ "$1" = "tool" ] && [ "$2" = "install" ]; then',
    '  for last; do :; done',
    '  name="${last%%==*}"',
    '  printf "#!/bin/sh\\n" > "$STUB_DIR/$name" && chmod 755 "$STUB_DIR/$name"',
    'fi',
    'exit "${UV_EXIT:-0}"',
  ].join('\n');

  // The pin the script was rendered with, read back out of the render so the test cannot
  // disagree with the script about which version counts as current.
  const pinnedUv = () => /^UV_WANT='([^']+)'$/m.exec(renderFile(PT_SRC))[1];

  function ptSandbox({ uvPresent = false, unameS = 'Linux', uvVersion = null, prekVersion = null } = {}) {
    const dir = tmpdir('python-tools-');
    const logFile = path.join(dir, 'log.txt');
    fs.writeFileSync(logFile, '');
    fs.writeFileSync(path.join(dir, 'uname'), UNAME_STUB, { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'curl'), CURL_STUB, { mode: 0o755 });
    // uv.payload is what the fake installer copies into UV_INSTALL_DIR; it sits off PATH so
    // `command -v uv` misses it until the install "runs". uvPresent also drops it on PATH.
    fs.writeFileSync(path.join(dir, 'uv.payload'), UV_STUB, { mode: 0o755 });
    if (uvPresent) fs.writeFileSync(path.join(dir, 'uv'), UV_STUB, { mode: 0o755 });
    // A prek already on PATH, answering `prek --version` the way the real one does.
    if (prekVersion) fs.writeFileSync(path.join(dir, 'prek'), `#!/bin/sh\necho "prek ${prekVersion} (abc 2026-01-01)"\n`, { mode: 0o755 });
    for (const b of ['cat', 'chmod', 'cp', 'mkdir', 'mktemp', 'rm', 'sh']) {
      fs.symlinkSync(realBin(b), path.join(dir, b));
    }
    const rendered = renderFile(PT_SRC);
    const scriptFile = path.join(dir, 'rendered.sh');
    fs.writeFileSync(scriptFile, rendered);
    const env = {
      PATH: dir,
      HOME: dir,
      STUB_LOG: logFile,
      STUB_DIR: dir,
      TEST_UNAME_S: unameS,
      TEST_UV_VERSION: uvVersion ?? pinnedUv(),
    };
    return { scriptFile, env, logFile, dir };
  }

  test('install-python-tools.sh.tmpl: uv missing on Linux -> fetches the installer with UV_INSTALL_DIR pinned and PATH edits off', { skip }, () => {
    const { scriptFile, env, logFile, dir } = ptSandbox({ uvPresent: false });
    const { status } = runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.strictEqual(status, 0, `expected success, log:\n${log}`);
    // The VERSIONED installer URL. The bare one installs whatever Astral released most
    // recently, so the uv a machine got was decided by the day it was provisioned.
    assert.match(log, /curl -LsSf https:\/\/astral\.sh\/uv\/\d+\.\d+\.\d+\/install\.sh/,
      `the pinned installer should be fetched:\n${log}`);
    assert.ok(
      log.includes(`uv-installer UV_INSTALL_DIR=${path.join(dir, '.local', 'bin')} INSTALLER_NO_MODIFY_PATH=1`),
      `installer should get a pinned dir and no PATH edits:\n${log}`,
    );
  });

  // The reject half of the pair below. An absent-only condition would make the uv pin govern a
  // fresh machine and nothing else: every host that already had uv would keep whatever it
  // installed on the day it was provisioned, which is the state the pin exists to remove.
  test('install-python-tools.sh.tmpl: uv present at the wrong version -> reinstalls it', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true, uvVersion: '0.0.1' });
    runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.match(log, /curl -LsSf https:\/\/astral\.sh\/uv\//,
      `an out-of-date uv must be replaced, not left alone:\n${log}`);
  });

  test('install-python-tools.sh.tmpl: uv already present at the pin -> no download, installs python + ruff + prek', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true });
    const { status } = runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.strictEqual(status, 0, `expected success, log:\n${log}`);
    assert.ok(!log.includes('curl '), `nothing should be downloaded when uv is already at the pin:\n${log}`);
    assert.ok(log.includes('uv python install 3.12'), `managed CPython should be provisioned:\n${log}`);
    // Pinned, not bare: a bare `uv tool install prek` gave CI and a laptop different builds of
    // the hook runner whose verdict decides whether a push is clean.
    assert.match(log, /uv tool install ruff==\d+\.\d+\.\d+/, `ruff should be installed at its pin:\n${log}`);
    assert.match(log, /uv tool install --force prek==\d+\.\d+\.\d+/, `prek should be installed at its pin:\n${log}`);
    // The exact patch version the server repo pins as host_python_version, not `3.15`.
    assert.match(log, /uv python install 3\.\d+\.\d+\n/, `the pinned interpreter should be provisioned:\n${log}`);
  });

  // A host may already hold a plain prek file in ~/.local/bin, which `uv tool install`
  // would refuse to overwrite, so a prek already at the pin must be left alone and one at
  // another version must be replaced with --force.
  test('install-python-tools.sh.tmpl: prek already at the pin -> not reinstalled', { skip }, () => {
    const pin = /^PREK_WANT='([^']+)'$/m.exec(renderFile(PT_SRC))[1];
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true, prekVersion: pin });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.ok(!readLog(logFile).includes('tool install --force prek'), `a current prek was reinstalled:\n${readLog(logFile)}`);
  });

  test('install-python-tools.sh.tmpl: prek at another version -> replaced', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true, prekVersion: '0.0.1' });
    runSh(scriptFile, env);
    assert.match(readLog(logFile), /uv tool install --force prek==/);
  });

  // pytest is intentionally left to each project's own env (`uv run pytest`); a global one
  // could not import the project under test. Asserted so a future edit can't quietly add it.
  test('install-python-tools.sh.tmpl: never installs pytest globally', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true });
    runSh(scriptFile, env);
    assert.ok(!/tool install pytest/.test(readLog(logFile)), 'pytest must not be installed as a global uv tool');
  });

  test('install-python-tools.sh.tmpl: non-Linux without uv -> defers with exit 1, no download, no uv calls', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: false, unameS: 'Darwin' });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 1);
    assert.strictEqual(readLog(logFile), '');
  });

  // chezmoi records a script that exits 0 as done, so a failed step that only printed an error
  // was never retried.
  test('install-python-tools.sh.tmpl: a failed step -> later steps still run, then exit 1', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: true });
    env.UV_FAIL_CMD = 'python install';
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 1);
    assert.match(readLog(logFile), /uv tool install --force prek==/, 'steps after the failure should still run');
    assert.match(stderr, /'uv python install 3\.\d+\.\d+' failed/);
  });

  // A pipx uv left in ~/.local/bin shadowed Homebrew's, and its download list predated the
  // Python pin. The path is what tells that apart from a Homebrew uv that lags the pin.
  test('install-python-tools.sh.tmpl: non-Linux uv off the pin -> warns with its path, installs nothing', { skip }, () => {
    const { scriptFile, env, logFile, dir } = ptSandbox({ uvPresent: true, unameS: 'Darwin', uvVersion: '0.11.7' });
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.ok(stderr.includes(`${path.join(dir, 'uv')} is uv 0.11.7, not the pinned ${pinnedUv()}`), stderr);
    assert.ok(!readLog(logFile).includes('curl '), 'uv on macOS is the Brewfile\'s to install');
  });

  test('install-python-tools.sh.tmpl: non-Linux uv at the pin -> no warning', { skip }, () => {
    const { scriptFile, env } = ptSandbox({ uvPresent: true, unameS: 'Darwin' });
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.doesNotMatch(stderr, /warning/);
  });

  test('install-python-tools.sh.tmpl: installer download fails -> exit 1 without touching uv', { skip }, () => {
    const { scriptFile, env, logFile } = ptSandbox({ uvPresent: false });
    env.CURL_EXIT = '22';
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 1);
    assert.ok(!readLog(logFile).includes('uv tool install'), 'no tool install should be attempted without uv');
  });
}

// 2e. os-unix/run_before_install-fnm.sh.tmpl --------------------------------------------------
// fnm is already on PATH, so the download step is skipped. The fnm stub logs its argv and exits
// FNM_EXIT, and ldconfig's stubbed cache decides whether libatomic.so.1 is installed.
{
  const FNM_SRC = path.join(SCRIPTS_DIR, 'os-unix', 'run_before_install-fnm.sh.tmpl');

  function fnmSandbox({ libatomic = true, defaultNode = true } = {}) {
    const dir = tmpdir('install-fnm-');
    const logFile = path.join(dir, 'log.txt');
    fs.writeFileSync(logFile, '');
    fs.writeFileSync(path.join(dir, 'sudo'), SUDO_STUB, { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'uname'), '#!/bin/sh\necho Linux\n', { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'fnm'), '#!/bin/sh\necho "fnm $*" >> "$STUB_LOG"\nexit "${FNM_EXIT:-0}"\n', { mode: 0o755 });
    fs.writeFileSync(path.join(dir, 'apt-get'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
    const cache = libatomic ? '\tlibatomic.so.1 (libc6,x86-64) => /usr/lib/x86_64-linux-gnu/libatomic.so.1\n' : '';
    fs.writeFileSync(path.join(dir, 'ldconfig'), `#!/bin/sh\nprintf '1 libs found in cache\\n${cache}'\n`, { mode: 0o755 });
    for (const b of ['grep', 'sh']) fs.symlinkSync(realBin(b), path.join(dir, b));
    fs.mkdirSync(path.join(dir, 'fnm-home', 'aliases'), { recursive: true });
    if (defaultNode) fs.mkdirSync(path.join(dir, 'fnm-home', 'aliases', 'default'));
    const scriptFile = path.join(dir, 'rendered.sh');
    fs.writeFileSync(scriptFile, renderFile(FNM_SRC));
    const env = { PATH: dir, HOME: dir, FNM_DIR: path.join(dir, 'fnm-home'), STUB_LOG: logFile };
    return { scriptFile, env, logFile };
  }

  test('install-fnm.sh.tmpl: libatomic.so.1 missing on apt -> installs libatomic1', { skip }, () => {
    const { scriptFile, env, logFile } = fnmSandbox({ libatomic: false });
    const { status } = runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.strictEqual(status, 0, `expected success, log:\n${log}`);
    assert.match(log, /^sudo apt-get install -y libatomic1$/m, `node cannot run without libatomic1:\n${log}`);
  });

  test('install-fnm.sh.tmpl: libatomic.so.1 present -> installs nothing', { skip }, () => {
    const { scriptFile, env, logFile } = fnmSandbox({ libatomic: true });
    const { status } = runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.strictEqual(status, 0, `expected success, log:\n${log}`);
    assert.ok(!log.includes('sudo'), `nothing should be installed when the library is there:\n${log}`);
  });

  // The script runs on every apply, so a host whose default is an older LTS is moved to the newest.
  test('install-fnm.sh.tmpl: a default node already set -> re-points it at the newest LTS', { skip }, () => {
    const { scriptFile, env, logFile } = fnmSandbox();
    const { status } = runSh(scriptFile, env);
    const log = readLog(logFile);
    assert.strictEqual(status, 0, log);
    const install = log.indexOf('fnm install --lts\n');
    assert.ok(install >= 0 && install < log.indexOf('fnm default lts-latest\n'), log);
  });

  test('install-fnm.sh.tmpl: fnm fails with a default set -> keeps it, the apply goes on', { skip }, () => {
    const { scriptFile, env, logFile } = fnmSandbox();
    env.FNM_EXIT = '1';
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 0, stderr);
    assert.match(stderr, /keeping the current default/);
    assert.ok(!readLog(logFile).includes('fnm default'), readLog(logFile));
  });

  test('install-fnm.sh.tmpl: fnm fails with no default node -> exit 1', { skip }, () => {
    const { scriptFile, env } = fnmSandbox({ defaultNode: false });
    env.FNM_EXIT = '1';
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 1);
    assert.match(stderr, /could not install a default node/);
  });
}

// 2e'. post-install/run_after_install-npm-globals.sh.tmpl ---------------------------------------
// npm keeps global packages per Node version, so after install-fnm moves the default node, the
// new default has none of the pinned globals. The npm stub answers `ls` with TEST_NPM_LS and logs
// every other call. Rendered under a named hostname, because [npm_globals] scopes some packages
// to one host and the suite runs on whichever machine pushes.
{
  const NPMG_SRC = path.join(SCRIPTS_DIR, 'post-install', 'run_after_install-npm-globals.sh.tmpl');
  const renderAs = (hostname, os = 'linux', extra = {}) => execFileSync('chezmoi', [
    '--source', REPO, 'execute-template',
    '--override-data', JSON.stringify({ chezmoi: { hostname, os }, ...extra }),
  ], { input: fs.readFileSync(NPMG_SRC, 'utf8'), encoding: 'utf8' });
  const pins = (hostname, os) => [...renderAs(hostname, os).matchAll(/npm install -g '([^']+)'/g)].map((m) => m[1]);
  const name = (pin) => pin.slice(0, pin.lastIndexOf('@'));
  const lsLine = (pin) => `/n/lib/node_modules/${name(pin)}:${pin}`;

  const NPM_STUB = [
    '#!/bin/sh',
    'if [ "$1" = ls ]; then printf "%s" "$TEST_NPM_LS"; exit 0; fi',
    'echo "npm $*" >> "$STUB_LOG"',
  ].join('\n');

  function npmgSandbox(hostname, installed) {
    const dir = tmpdir('install-npm-globals-');
    const bin = path.join(dir, '.local', 'bin');
    fs.mkdirSync(bin, { recursive: true });
    const logFile = path.join(dir, 'log.txt');
    fs.writeFileSync(logFile, '');
    fs.writeFileSync(path.join(bin, 'fnm'), '#!/bin/sh\n', { mode: 0o755 });
    fs.writeFileSync(path.join(bin, 'npm'), NPM_STUB, { mode: 0o755 });
    const scriptFile = path.join(dir, 'rendered.sh');
    fs.writeFileSync(scriptFile, renderAs(hostname));
    const ls = ['/n/lib:lib@', ...installed.map(lsLine)].join('\n') + '\n';
    return { scriptFile, logFile, env: { PATH: '/nonexistent', HOME: dir, STUB_LOG: logFile, TEST_NPM_LS: ls } };
  }
  const installsOf = (log) => readLog(log).split('\n').filter(Boolean);

  test('install-npm-globals.sh.tmpl: the default node has no globals -> installs every pin', { skip }, () => {
    const want = pins('daniel-box');
    const { scriptFile, env, logFile } = npmgSandbox('daniel-box', []);
    assert.strictEqual(runSh(scriptFile, env).status, 0);
    assert.deepStrictEqual(installsOf(logFile), want.map((p) => `npm install -g ${p}`));
    for (const pkg of ['oxlint', '@playwright/mcp']) {
      assert.ok(want.some((p) => name(p) === pkg), `daniel-box no longer installs ${pkg}`);
    }
  });

  test('install-npm-globals.sh.tmpl: every global at its pin -> npm install is not called', { skip }, () => {
    const { scriptFile, env, logFile } = npmgSandbox('daniel-box', pins('daniel-box'));
    assert.strictEqual(runSh(scriptFile, env).status, 0);
    assert.strictEqual(readLog(logFile), '');
  });

  test('install-npm-globals.sh.tmpl: a global at another version -> only that one is reinstalled', { skip }, () => {
    const all = pins('daniel-box');
    const stale = all.find((p) => name(p) === '@playwright/mcp');
    const installed = all.map((p) => (p === stale ? '@playwright/mcp@0.0.1' : p));
    const { scriptFile, env, logFile } = npmgSandbox('daniel-box', installed);
    assert.strictEqual(runSh(scriptFile, env).status, 0);
    assert.deepStrictEqual(installsOf(logFile), [`npm install -g ${stale}`]);
  });

  test('install-npm-globals.sh.tmpl: a host-scoped global renders only on its host', { skip }, () => {
    const names = (h) => pins(h).map(name);
    assert.ok(names('daniel-box').includes('@playwright/mcp'));
    assert.ok(!names('daniel-box').includes('happy'));
    assert.ok(names('daniel-server').includes('happy'));
    assert.ok(!names('daniel-server').includes('@playwright/mcp'));
    const other = names('some-laptop');
    assert.ok(!other.includes('happy') && !other.includes('@playwright/mcp'));
  });

  test('install-npm-globals.sh.tmpl: a global without hosts renders on every host', { skip }, () => {
    const extra = { npm_globals: { everywhere: { package: 'all-host-fixture', version: '1.0.0' } } };
    const rendered = renderAs('some-laptop', 'linux', extra);
    assert.match(rendered, /npm install -g 'all-host-fixture@1\.0\.0'/);
  });

  test('install-npm-globals.sh.tmpl: a Windows host installs only oxlint', { skip }, () => {
    assert.deepStrictEqual(pins('windows-pc', 'windows').map(name), ['oxlint']);
  });
}

// 2f. os-unix/run_onchange_after_install-gh-extensions.sh.tmpl ---------------------------------
// gh is stubbed, so nothing reaches GitHub. `extension list` answers TEST_GH_EXT_LIST, printed
// tab-separated the way gh prints it to a pipe.
{
  const GHX_SRC = path.join(SCRIPTS_DIR, 'os-unix', 'run_onchange_after_install-gh-extensions.sh.tmpl');

  const GH_STUB = [
    '#!/bin/sh',
    'echo "gh $*" >> "$STUB_LOG"',
    'if [ "$1 $2" = "auth token" ]; then exit "${GH_AUTH_EXIT:-0}"; fi',
    'if [ "$1 $2" = "extension list" ]; then printf "%b" "${TEST_GH_EXT_LIST:-}"; exit 0; fi',
    'if [ "$1 $2" = "extension install" ]; then exit "${GH_INSTALL_EXIT:-0}"; fi',
    'exit 0',
  ].join('\n');

  const pinnedTag = () => /^PR_ARTIFACT_WANT='([^']+)'$/m.exec(renderFile(GHX_SRC))[1];
  const listed = (tag) => `gh pr-artifact\\tgithub/gh-pr-artifact\\t${tag}\\n`;

  function ghxSandbox(env = {}) {
    const dir = tmpdir('gh-extensions-');
    const logFile = path.join(dir, 'log.txt');
    fs.writeFileSync(logFile, '');
    fs.writeFileSync(path.join(dir, 'gh'), GH_STUB, { mode: 0o755 });
    for (const b of ['awk', 'sh']) fs.symlinkSync(realBin(b), path.join(dir, b));
    const scriptFile = path.join(dir, 'rendered.sh');
    fs.writeFileSync(scriptFile, renderFile(GHX_SRC));
    return { scriptFile, logFile, env: { PATH: dir, HOME: dir, STUB_LOG: logFile, ...env } };
  }

  // A fresh host has no gh login, and CI's bootstrap jobs apply onto exactly that.
  test('install-gh-extensions.sh.tmpl: gh logged out -> names gh auth login, installs nothing, exit 0', { skip }, () => {
    const { scriptFile, env, logFile } = ghxSandbox({ GH_AUTH_EXIT: '1' });
    const { status, stderr } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.match(stderr, /gh auth login/);
    assert.ok(!readLog(logFile).includes('extension install'));
  });

  test('install-gh-extensions.sh.tmpl: extension absent -> installs it at the pinned tag', { skip }, () => {
    const { scriptFile, env, logFile } = ghxSandbox();
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.ok(readLog(logFile).includes(`gh extension install github/gh-pr-artifact --pin ${pinnedTag()}`), readLog(logFile));
  });

  test('install-gh-extensions.sh.tmpl: extension at the pin -> neither removed nor reinstalled', { skip }, () => {
    const { scriptFile, env, logFile } = ghxSandbox({ TEST_GH_EXT_LIST: listed(pinnedTag()) });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    assert.doesNotMatch(readLog(logFile), /extension (install|remove)/);
  });

  test('install-gh-extensions.sh.tmpl: extension off the pin -> removed, then installed at the pin', { skip }, () => {
    const { scriptFile, env, logFile } = ghxSandbox({ TEST_GH_EXT_LIST: listed('v0.0.1') });
    const { status } = runSh(scriptFile, env);
    assert.strictEqual(status, 0);
    const log = readLog(logFile);
    const removed = log.indexOf('gh extension remove pr-artifact');
    assert.ok(removed >= 0 && removed < log.indexOf(`--pin ${pinnedTag()}`), log);
  });

  test('install-gh-extensions.sh.tmpl: install fails -> exit 1 so the next apply retries', { skip }, () => {
    const { scriptFile, env } = ghxSandbox({ GH_INSTALL_EXIT: '1' });
    assert.strictEqual(runSh(scriptFile, env).status, 1);
  });

  test('install-gh-extensions.sh.tmpl: gh not on PATH -> installs nothing, exit 0', { skip }, () => {
    const { scriptFile, env } = ghxSandbox();
    fs.rmSync(path.join(env.PATH, 'gh'));
    assert.strictEqual(runSh(scriptFile, env).status, 0);
  });

  // The deferrals exit 0, so chezmoi records the script done. Only a change in its rendered
  // text makes run_onchange run it again once gh is installed and logged in.
  test('install-gh-extensions.sh.tmpl: the render differs for absent, logged-out and logged-in gh', { skip }, () => {
    const renderWith = (gh) => {
      const dir = tmpdir('gh-extensions-render-');
      for (const b of ['chezmoi', 'sh']) fs.symlinkSync(realBin(b), path.join(dir, b));
      if (gh) fs.writeFileSync(path.join(dir, 'gh'), GH_STUB, { mode: 0o755 });
      const env = { ...process.env, PATH: dir, STUB_LOG: path.join(dir, 'log.txt'), GH_AUTH_EXIT: gh === 'logged-in' ? '0' : '1' };
      return /^# gh at render: (.*)$/m.exec(renderFile(GHX_SRC, { env }))[1];
    };
    assert.deepStrictEqual([renderWith(null), renderWith('logged-out'), renderWith('logged-in')], ['absent', 'logged-out', 'logged-in']);
  });
}
