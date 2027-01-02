// Drives the real tmux binds in dot_tmux.conf: a real tmux server on a private
// socket, attached by a real client inside the harness pty, driven with real keys.
//
// The harness pty IS the tmux client here, so what tmux paints is what the screen
// model parses -- no capture-pane involved (see tests/lib/pty.js on why capture-pane
// is the wrong tool).
const { test } = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { Term, ptySkip, tierB, sleep } = require('../lib/pty');
const { scratch } = require('../lib/tmp');
const { have } = require('../lib/probe');
const { srcPath } = require('../lib/paths');

const CONF = srcPath('dot_tmux.conf');

const missing = (t) => !have(t);
const skip = tierB()
  || ptySkip()
  || (missing('tmux') ? 'tmux unavailable'
    : missing('zsh') ? 'zsh unavailable' : false);

const socks = [];
process.on('exit', () => {
  for (const s of socks) { try { execFileSync('tmux', ['-S', s, 'kill-server'], { stdio: 'ignore' }); } catch { /* already down */ } }
});

function makeEnv() {
  const dir = scratch(os.tmpdir(), 'tmuxui-');
  // A prompt with no surprises, and the same C-Left binding dot_zshrc.tmpl installs --
  // the passthrough test needs the key to be visibly received, not just not-stolen.
  fs.writeFileSync(path.join(dir, '.zshrc'),
    "PS1='ZPROMPT> '\nbindkey -e\nbindkey -s '^[[1;5D' 'PASSTHRU'\n");

  const sock = path.join(dir, 'tmux.sock');
  socks.push(sock);

  const env = {
    ...process.env,
    ZDOTDIR: dir,
    HOME: dir,
  };
  delete env.TMUX;
  return { sock, env };
}

function attach({ sock, env }) {
  return new Term(
    ['tmux', '-S', sock, '-f', CONF, 'new-session', '-A', '-s', 'ui', 'zsh -i'],
    { cols: 100, rows: 24, env },
  );
}

// Generous: this waits on a tmux server start AND a zsh start, and the suite runs its
// files in parallel. The default 5s was enough solo and intermittently short under load.
const waitPrompt = (term) => term.waitFor('ZPROMPT>', { timeout: 20000 });

test('C-Left passes through to the shell at a prompt', { skip }, async (t) => {
  const cfg = makeEnv();
  const term = attach(cfg);
  t.after(() => term.stop());

  await waitPrompt(term);
  term.send('ctrl-left');

  await term.waitFor('PASSTHRU');
});

test('the status line carries the session name', { skip }, async (t) => {
  const cfg = makeEnv();
  const term = attach(cfg);
  t.after(() => term.stop());

  await waitPrompt(term);
  await sleep(50);
  assert.ok(term.screen.contains('ui'), `status line missing the session:\n${term.text()}`);
});
