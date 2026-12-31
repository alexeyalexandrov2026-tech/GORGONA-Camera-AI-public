'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { test } = require('node:test');
const { probeSession } = require('../lib/session.cjs');
const origin = 'http://127.0.0.1:8765';

function fixture(action, timeoutMs = 100) {
  const request = new EventEmitter();
  request.aborts = 0;
  request.abort = () => { request.aborts++; request.emit('abort'); };
  request.end = () => queueMicrotask(() => action(request));
  const partition = {};
  let options;
  const result = probeSession((value) => { options = value; return request; },
    origin, partition, timeoutMs);
  return { request, partition, options, result };
}

function respond(request, body, code = 200) {
  const response = new EventEmitter();
  response.statusCode = code;
  request.emit('response', response);
  response.emit('data', Buffer.from(body));
  response.emit('end');
}

test('bootstraps the renderer partition without sending a bearer credential', async () => {
  const f = fixture((r) => respond(r, JSON.stringify({ owner: true, csrf: 'test-csrf' })));
  assert.equal(await f.result, true);
  assert.deepEqual(f.options, { method: 'GET', url: `${origin}/api/session`,
    session: f.partition, useSessionCookies: true, redirect: 'error', cache: 'no-store' });
});

test('rejects invalid, guest, and failed session responses', async (t) => {
  for (const [body, code] of [['not json', 200], ['null', 200],
    ['{"owner":false,"csrf":"x"}', 200], ['{"owner":true,"csrf":""}', 200],
    ['{"owner":true,"csrf":"x"}', 401]]) {
    await t.test(`${code}: ${body}`, async () => {
      const f = fixture((r) => respond(r, body, code));
      assert.equal(await f.result, false);
    });
  }
});

test('timeout settles the probe and aborts the request', async () => {
  const f = fixture(() => {}, 15);
  assert.equal(await f.result, false);
  assert.equal(f.request.aborts, 1);
});

test('oversized responses are cancelled', async () => {
  const f = fixture((r) => respond(r, 'x'.repeat(4097)));
  assert.equal(await f.result, false);
  assert.equal(f.request.aborts, 1);
});

test('redirect, abort, and response errors settle rather than hang', async (t) => {
  for (const event of ['redirect', 'abort', 'error', 'response-error', 'aborted']) {
    await t.test(event, async () => {
      const f = fixture((r) => {
        if (event === 'response-error' || event === 'aborted') {
          const response = new EventEmitter();
          response.statusCode = 200;
          r.emit('response', response);
          response.emit(event === 'response-error' ? 'error' : 'aborted');
        } else r.emit(event);
      });
      assert.equal(await f.result, false);
    });
  }
});

test('early stream close does not reject a subsequent valid response', async () => {
  const f = fixture((r) => {
    r.emit('close');
    respond(r, JSON.stringify({ owner: true, csrf: 'test-csrf' }));
  });
  assert.equal(await f.result, true);
});

test('close without a response is bounded by the timeout', async () => {
  const f = fixture((r) => r.emit('close'), 15);
  assert.equal(await f.result, false);
});

test('non-loopback origins and request-construction failures fail closed', async () => {
  for (const url of ['https://example.com', 'http://localhost:8765',
    'http://user@127.0.0.1:8765', 'http://127.0.0.1:8765/path']) {
    assert.equal(await probeSession(() => { throw new Error('must not issue request'); },
      url, {}), false);
  }
  assert.equal(await probeSession(() => { throw new Error('network unavailable'); },
    origin, {}), false);
});
