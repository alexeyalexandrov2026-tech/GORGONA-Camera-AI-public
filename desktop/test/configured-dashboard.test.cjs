'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { configuredOrigin } = require('../lib/security.cjs');

test('the validated port is the only configurable part of the origin', () => {
  assert.equal(configuredOrigin('18865\r\n'), 'http://127.0.0.1:18865');
  assert.equal(configuredOrigin('80'), 'http://127.0.0.1');
  for (const text of ['example.org', '0', '65536', '8765/path', '1\n2', '-1', '1@host']) {
    assert.throws(() => configuredOrigin(text));
  }
});

test('rejected IPC leaves an accessible error and enables the button', async () => {
  const elements = {};
  for (const name of ['retry', 'start', 'status']) {
    elements[name] = { addEventListener(_type, cb) { this.callback = cb; } };
  }
  const fail = async () => { throw new Error('IPC failed'); };
  vm.runInNewContext(fs.readFileSync(require.resolve('../offline.js'), 'utf8'), {
    document: { getElementById: name => elements[name] },
    window: { gorgonaDesktop: { retry: fail, startService: fail } },
  });
  for (const button of ['retry', 'start']) {
    await elements[button].callback();
    assert.equal(elements[button].disabled, false);
    assert.match(elements.status.textContent, /Ошибка/);
  }
});
