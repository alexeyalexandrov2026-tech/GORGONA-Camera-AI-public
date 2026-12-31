'use strict';

const assert = require('node:assert/strict');
const path = require('node:path');
const test = require('node:test');
const { pathToFileURL } = require('node:url');
const { dashboardUrl, permittedUrl, permittedRequest } = require('../lib/security.cjs');

const origin = 'http://127.0.0.1:8765';
const offline = path.resolve(__dirname, '..', 'offline.html');

test('only the exact dashboard origin is trusted', () => {
  assert.equal(dashboardUrl(`${origin}/api/events?x=1`, origin), true);
  for (const url of ['http://localhost:8765/', 'http://127.0.0.1:8766/',
    'http://127.0.0.1.evil.example:8765/', 'https://127.0.0.1:8765/',
    'http://user@127.0.0.1:8765/', 'file:///C:/Windows/win.ini',
    'javascript:alert(1)']) {
    assert.equal(dashboardUrl(url, origin), false, url);
  }
});

test('offline screen is the only file navigation allowed', () => {
  assert.equal(permittedUrl(pathToFileURL(offline).href, origin, [offline]), true);
  assert.equal(permittedUrl(pathToFileURL(path.resolve(__dirname, '..', 'preload.cjs')).href,
    origin, [offline]), false);
});

test('media blobs are allowed as requests but never as window navigation', () => {
  const media = `blob:${origin}/camera-frame`;
  assert.equal(permittedRequest(media, origin, [offline]), true);
  assert.equal(permittedUrl(media, origin, [offline]), false);
  assert.equal(permittedRequest('blob:http://evil.example/frame', origin, [offline]), false);
});
