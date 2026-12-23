'use strict';
// mac-only — which of a change's files does only ci.yml's `bootstrap-macos` job exercise?
//
// `macOnly({ base, head, cwd })` returns one reason per such file, and an empty list when the
// Linux and Windows jobs exercise everything the change touches. bin/ci-gate asks it before it
// lets a change through without a Mac.
const { execFileSync } = require('node:child_process');

const CI = '.github/workflows/ci.yml';
const GUARD = 'home/dot_local/share/claude-guard/';

// The job's own bash 3.2 step: the core it compares with bash, and the test's own modules.
const BASH_32 = [`${GUARD}claude_guard/core/`, `${GUARD}tests/core/test_against_bash.py`, `${GUARD}tests/core/shell.py`];

// A chezmoi script outside these two folders runs on a Mac.
const MAC_SCRIPT = /^home\/\.chezmoiscripts\/(?!os-linux\/|os-windows\/)/;
const OTHER_OS_SCRIPT = /^home\/\.chezmoiscripts\/(?:os-linux|os-windows)\//;
const TEMPLATE = /^home\/(?:.*\.tmpl$|\.chezmoitemplates\/|\.chezmoi(?:ignore|remove)$)/;

function macJob(ci) {
  const found = /^ {2}bootstrap-macos:\n([\s\S]*?)(?=^ {2}[a-z][\w-]*:\n|(?![\s\S]))/m.exec(ci);
  return found ? found[1].split('\n').filter((line) => !/^\s*(?:#|$)/.test(line)).join('\n') : '';
}

const names = (test, os, text) => new RegExp(`\\b${test} \\.chezmoi\\.os "${os}"`).test(text);

// Can this branch render on a Mac and not on Linux? `taken` is false for the `else` of `cond`.
function skipsLinux(cond, taken) {
  return taken
    ? names('ne', 'linux', cond) || (names('eq', 'darwin', cond) && !names('eq', 'linux', cond))
    : names('eq', 'linux', cond) || names('ne', 'darwin', cond);
}

// The parts of a template that render on a Mac and not on Linux, plus every action that names
// macOS. Two versions of a file with equal parts differ only in what the Linux jobs render.
function macParts(text) {
  const parts = [];
  const blocks = [];
  const macOnlyHere = () => blocks.some((branches) => branches.some(([cond, taken]) => skipsLinux(cond, taken)));
  for (const piece of text.replace(/\{\{-?\s*\/\*[\s\S]*?\*\/\s*-?\}\}/g, '').split(/(\{\{[\s\S]*?\}\})/)) {
    const action = /^\{\{-?\s*([\s\S]*?)\s*-?\}\}$/.exec(piece)?.[1];
    const word = action && /^\w+/.exec(action)?.[0];
    if (word === 'end') blocks.pop();
    else if (word === 'else' && blocks.length) {
      const branches = blocks[blocks.length - 1];
      branches[branches.length - 1][1] = false;
      branches.push([action, true]);
    } else if (['if', 'with', 'range', 'define', 'block'].includes(word)) blocks.push([[action, true]]);
    if (macOnlyHere() || (action && /darwin/.test(action))) parts.push(piece);
  }
  return parts.join('');
}

function macOnly({ base, head, cwd }) {
  const git = (...args) => execFileSync('git', args, { cwd, encoding: 'utf8', maxBuffer: 1 << 28 });
  // A file absent on one side reads as empty there, so an added or deleted macOS branch counts.
  const present = (rev, file) => git('ls-tree', '--name-only', rev, '--', file) !== '';
  const at = (rev, file) => (present(rev, file) ? git('show', `${rev}:${file}`) : '');
  const differs = (file, part) => part(at(base, file)) !== part(at(head, file));

  const jobScripts = [base, head].flatMap((rev) => macJob(at(rev, CI)).match(/\bbin\/[\w-]+/g) || []);
  const reason = (file) => {
    if (file === CI) return differs(file, macJob) && 'the Mac job itself';
    if (jobScripts.includes(file)) return 'a script the Mac job runs';
    if (file === 'home/Brewfile.tmpl') return 'installed on macOS only';
    if (MAC_SCRIPT.test(file)) return 'a script a Mac runs';
    if (BASH_32.some((prefix) => file.startsWith(prefix))) return "compared with macOS's bash 3.2";
    if (OTHER_OS_SCRIPT.test(file) || !TEMPLATE.test(file)) return false;
    return differs(file, macParts) && 'its macOS branch changed';
  };

  return git('diff', '--name-only', '--no-renames', '-z', base, head).split('\0').filter(Boolean)
    .map((file) => [file, reason(file)])
    .filter(([, why]) => why)
    .map(([file, why]) => `${file}: ${why}`);
}

module.exports = { macOnly, macParts, BASH_32 };
