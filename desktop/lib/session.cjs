'use strict';

const { URL } = require('node:url');

// Bootstrap the backend's existing loopback session into the renderer's
// Chromium partition. No production bearer token is read or forwarded.
function probeSession(createRequest, origin, session, timeoutMs = 2500) {
  return new Promise((resolve) => {
    let request;
    let timer;
    let settled = false;
    const finish = (ready) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(ready);
    };
    const cancel = () => {
      finish(false);
      request?.abort();
    };
    try {
      const url = new URL(origin);
      if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' ||
          url.username || url.password || url.pathname !== '/' ||
          url.search || url.hash) {
        finish(false);
        return;
      }
      request = createRequest({ method: 'GET', url: `${url.origin}/api/session`,
        session, useSessionCookies: true, redirect: 'error', cache: 'no-store' });
      request.once('response', (response) => {
        if (response.statusCode !== 200) {
          cancel();
          return;
        }
        const chunks = [];
        let bytes = 0;
        response.once('end', () => {
          try {
            const body = JSON.parse(Buffer.concat(chunks).toString('utf8'));
            finish(body?.owner === true && typeof body.csrf === 'string' &&
              body.csrf.length > 0 && body.csrf.length <= 1024);
          } catch {
            finish(false);
          }
        });
        response.once('error', cancel);
        response.once('aborted', cancel);
        response.on('data', (chunk) => {
          if (settled) return;
          const part = Buffer.from(chunk);
          bytes += part.length;
          if (bytes > 4096) cancel();
          else chunks.push(part);
        });
      });
      request.once('error', cancel);
      request.once('abort', () => finish(false));
      // Electron 44 can emit the writable stream's close before response.
      // Completion is determined by response/end, errors, or the bounded timer.
      request.once('redirect', cancel);
      timer = setTimeout(cancel, timeoutMs);
      request.end();
    } catch {
      cancel();
    }
  });
}

module.exports = { probeSession };
