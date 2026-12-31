'use strict';
const test = require('node:test');
const assert = require('node:assert');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const HOOK = path.resolve(
  __dirname, '../../home/private_dot_claude/hooks/executable_keep-python-bytecode.sh',
);

test('a command run after the hook does not inherit the app\'s bytecode switch', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'keep-bytecode-'));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const envFile = path.join(dir, 'env.sh');
  const env = { ...process.env, CLAUDE_ENV_FILE: envFile, PYTHONDONTWRITEBYTECODE: '1' };

  execFileSync('bash', [HOOK], { env });

  const seen = execFileSync(
    'bash', ['-c', '. "$CLAUDE_ENV_FILE"; echo "${PYTHONDONTWRITEBYTECODE-unset}"'], { env },
  );
  assert.strictEqual(seen.toString().trim(), 'unset');
});
