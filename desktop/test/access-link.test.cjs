'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { validAccessLink } = require('../lib/access-link.cjs');
const secret = 'a'.repeat(43);

test('clipboard accepts only a bounded personal access URL', () => {
  for (const origin of ['https://camera.example', 'http://192.0.2.11:8765']) {
    assert.equal(validAccessLink(`${origin}/#pair=${secret}`), true);
  }
  for (const value of [null, {}, 'hello', `javascript:alert(1)#pair=${secret}`,
    `https://user:password@camera.example/#pair=${secret}`,
    `https://camera.example/path#pair=${secret}`, `https://camera.example/?token=${secret}`,
    `https://camera.example/#pair=short`, `https://camera.example/\\#pair=${secret}`,
    `https://camera.example/#pair=${secret}\n`, 'https://'+'a'.repeat(2048)]) {
    assert.equal(validAccessLink(value), false);
  }
});
