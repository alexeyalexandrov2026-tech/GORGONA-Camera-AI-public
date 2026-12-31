'use strict';

// A write-only clipboard operation accepts an access URL, never arbitrary content.
function validAccessLink(value) {
  if (typeof value !== 'string' || value.length > 2048 || /[\s\\]/.test(value)) return false;
  try {
    const link = new URL(value);
    return ['https:', 'http:'].includes(link.protocol) && Boolean(link.hostname) &&
      !link.username && !link.password && link.pathname === '/' && !link.search &&
      /^#pair=[A-Za-z0-9_-]{43}$/.test(link.hash);
  } catch {
    return false;
  }
}

module.exports = { validAccessLink };
