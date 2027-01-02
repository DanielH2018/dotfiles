// Behavior check for the clipimg() clipboard-image helper in shell/common.sh.
//
// Drives the REAL function by sourcing common.sh against stub wl-paste/wl-copy on a stripped
// PATH, in both shells that source it. No real clipboard is touched. Offline.
const { test } = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { scratch } = require('../lib/tmp');
const { have } = require('../lib/probe');
const { srcPath } = require('../lib/paths');

const COMMON = srcPath('dot_config', 'shell', 'common.sh');

// common.sh is sourced by both .bashrc and .zshrc and its header requires it to parse in
// both, so run every case under each shell that is present.
const SHELLS = ['bash', 'zsh'].filter(have);
const skip = SHELLS.length ? false : 'no bash or zsh available';

// A hermetic sandbox: stub bin first on PATH, a scratch HOME so the PNG lands somewhere
// disposable. `types` is what the clipboard offers.
function sandbox({ types }) {
  const dir = scratch(os.tmpdir(), 'clipimg-');
  const bin = path.join(dir, 'bin');
  fs.mkdirSync(bin);
  fs.mkdirSync(path.join(dir, 'home'));

  const write = (name, body) => {
    const p = path.join(bin, name);
    fs.writeFileSync(p, body, { mode: 0o755 });
  };

  // Fails for a type the clipboard does not hold, the way wl-paste does.
  write('wl-paste', [
    '#!/bin/sh',
    ...(types.includes('image/png')
      ? ['case " $* " in *" image/png "*) printf REALPNG; exit 0 ;; esac'] : []),
    'exit 1',
  ].join('\n') + '\n');

  write('wl-copy', '#!/bin/sh\ncat > "$CLIP_LOG"\n');

  return { dir, bin, home: path.join(dir, 'home'), clipLog: path.join(dir, 'clip.log') };
}

function runClipimg(shell, sb) {
  const res = execFileSync(shell, ['-c', `. "${COMMON}" 2>/dev/null; clipimg; echo "rc=$?"`], {
    encoding: 'utf8',
    env: {
      // env -i equivalent: common.sh guards every integration on `command -v`, so a stripped
      // PATH leaves the stubs as the only reachable version of the tools clipimg calls.
      // It does NOT make the rest of the file inert — /usr/bin stays on PATH, so anything
      // shipped by the OS still resolves. The ssh-agent block used to spawn a detached agent
      // here on every case (no SSH_AUTH_SOCK inherited, throwaway HOME) and leak it; that is
      // now gated on an interactive shell, and pinned by shell-ssh-agent-guard.test.js.
      HOME: sb.home, PATH: `${sb.bin}:/usr/bin:/bin`, CLIP_LOG: sb.clipLog, SHELL: shell,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  const rc = Number((res.match(/rc=(\d+)\s*$/) || [])[1]);
  const pngs = [];
  const cache = path.join(sb.home, '.cache', 'clipimg');
  if (fs.existsSync(cache)) {
    for (const f of fs.readdirSync(cache)) pngs.push({ name: f, body: fs.readFileSync(path.join(cache, f), 'utf8') });
  }
  const clip = fs.existsSync(sb.clipLog) ? fs.readFileSync(sb.clipLog, 'utf8') : null;
  return { stdout: res, rc, pngs, clip };
}

for (const shell of SHELLS) {
  test(`[${shell}] a clipboard image is saved as a PNG and its @path goes on the clipboard`, { skip }, () => {
    const sb = sandbox({ types: ['text/plain', 'image/png'] });
    const { rc, pngs, clip, stdout } = runClipimg(shell, sb);
    assert.strictEqual(rc, 0);
    assert.strictEqual(pngs.length, 1, 'exactly one PNG written');
    assert.strictEqual(pngs[0].body, 'REALPNG');
    assert.match(pngs[0].name, /^clip-\d{8}-\d{6}\.png$/);
    // The whole point of the helper: a path Claude can be handed with @.
    assert.strictEqual(clip, `@${path.join(sb.home, '.cache', 'clipimg', pngs[0].name)}`);
    assert.match(stdout, /Ctrl\+Shift\+V/, 'tells you how to paste it');
  });

  test(`[${shell}] a text-only clipboard fails cleanly and leaves no file behind`, { skip }, () => {
    const sb = sandbox({ types: ['text/plain', 'STRING'] });
    const { rc, pngs, clip } = runClipimg(shell, sb);
    assert.strictEqual(rc, 1);
    assert.deepStrictEqual(pngs, [], 'no stub file left for Claude to choke on');
    assert.strictEqual(clip, null, 'clipboard untouched');
  });
}
