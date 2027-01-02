// Shared machinery for the chezmoi-scripts*.test.js suites: the skip gates (with the reasoning
// each one carries), the PATH-shim sandbox helpers, and the sudo stub every behavior test builds
// on. The behavior tests drive RENDERED scripts with PATH fully REPLACED by a temp dir of stub
// executables that log their argv and exit 0/controllable, so no real chsh/sudo/systemctl call
// reaches the system whatever branch a test takes.
const { execFileSync, spawnSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { ptySkip } = require('./pty');
const { skipUnless } = require('./probe');
const { REPO, srcPath } = require('./paths');
const { scratch } = require('./tmp');

const SCRIPTS_DIR = srcPath('.chezmoiscripts');

const skip = skipUnless('chezmoi', 'bash');

// For the os-linux/ scripts driven in parts 2f-2h. dnf-speedups and
// setup-btrfs-snapshots open with `{{ if eq .chezmoi.os "linux" }}` and setup-bt-hid-recovery with
// `{{ if includeTemplate "is-desktop-linux" . }}`, so all three render to an EMPTY string on a Mac
// -- verified by rendering them: 0 bytes each. Their behavior tests then drove an empty script and
// read exit 0 with an empty stub log, which failed the ones asserting a write or a deferral and,
// worse, PASSED the ones asserting that nothing was written or that sudo was never probed. A
// vacuous pass is the failure mode this skip exists to remove, so the whole group is gated, not
// just the red half.
const skipLinux = skip || (process.platform === 'linux' ? false : 'Linux-only script (renders empty off Linux)');

// The same argument one guard narrower, for the 2i script. setup-inotify-limits opens with
// `{{ if and (eq .chezmoi.os "linux") (eq .profile "workstation") }}`, so skipLinux is not enough:
// on daniel-server (Linux, profile=server) it renders EMPTY while skipLinux stays false, and the
// group lands in exactly the vacuous-pass state the note above exists to prevent -- the write test
// fails while "converged run never probes sudo" and "sudo unavailable writes nothing" pass against
// a script that does not exist there.
//
// Reads the profile chezmoi itself resolves rather than testing whether the render came out empty.
// An empty-render probe would also skip silently if the guard itself broke, turning a
// real regression into a green run -- this asks the question the guard asks, so a broken guard still fails.
let profile = null;
try {
  profile = JSON.parse(execFileSync('chezmoi', ['data', '--source', path.join(REPO, 'home')], { encoding: 'utf8' })).profile;
} catch { /* leave null; handled below */ }
const skipWorkstation = skipLinux
  || (profile === 'workstation' ? false : `workstation-only script (profile=${profile ?? 'unreadable'})`);

// The two interactive-chsh tests route the rendered script through `script(1)` to hand it a pty.
// Debian ships that in essential util-linux; Fedora splits it into a separate util-linux-script
// package, so a stock Fedora box has none and both tests failed with a bare `1 !== 0` -- that was
// realBin() throwing inside runSh's try, not the script under test misbehaving. tools.toml now
// installs it on Fedora; skip cleanly where it is still absent rather than reporting a phantom
// regression, the same way this suite already skips on a missing chezmoi.
//
// ptySkip(), not `command -v script`: macOS HAS a script(1), but it is the BSD one, which
// takes a different command form AND tcgetattr's its own stdin -- from a node child with piped
// stdio it cannot allocate a pty at all and exits 1 before the rendered script runs. Presence
// was the wrong question; the flavour is the one that decides. Same probe the TUI suites use,
// and the same bare `1 !== 0` symptom the Fedora note above describes.
const skipTty = skip || ptySkip();

// Every sandbox is a scratch dir under os.tmpdir(), removed when the process exits.
function tmpdir(prefix) { return scratch(os.tmpdir(), prefix); }

function realBin(name) {
  return execFileSync('sh', ['-c', `command -v ${name}`], { encoding: 'utf8' }).trim();
}

function readLog(logFile) {
  return fs.existsSync(logFile) ? fs.readFileSync(logFile, 'utf8') : '';
}

// Runs an already-rendered script file under `env` (which fully replaces process.env).
// tty:true routes it through `script` so `[ -t 0 ]` reads true (the interactive chsh path);
// tty:false leaves stdin a plain pipe so `[ -t 0 ]` reads false (the headless defer path).
// `stderr` is captured only without a tty; under `script` it is merged into `stdout`.
function runSh(scriptFile, env, { tty = false } = {}) {
  if (!tty) {
    const r = spawnSync(realBin('sh'), [scriptFile], { env, encoding: 'utf8', input: '' });
    return { status: r.status, stdout: r.stdout || '', stderr: r.stderr || '' };
  }
  try {
    const stdout = execFileSync(realBin('script'), ['-qec', `${realBin('sh')} ${scriptFile}`, '/dev/null'], { env, encoding: 'utf8' });
    return { status: 0, stdout };
  } catch (e) {
    return { status: e.status, stdout: e.stdout || '' };
  }
}

const SUDO_STUB = [
  '#!/bin/sh',
  'echo "sudo $*" >> "$STUB_LOG"',
  'if [ "$1" = "-v" ] || [ "$1" = "-n" ]; then',
  '  exit "${SUDO_PROBE_EXIT:-0}"',
  'fi',
  'exit "${SUDO_EXIT:-0}"',
  '',
].join('\n');

module.exports = {
  REPO, SCRIPTS_DIR,
  skip, skipLinux, skipWorkstation, skipTty,
  tmpdir, realBin, readLog, runSh, SUDO_STUB,
};
