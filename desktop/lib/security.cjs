'use strict';

const { pathToFileURL } = require('node:url');

function dashboardUrl(candidate, origin) {
  try {
    const parsed = new URL(candidate);
    const trusted = new URL(origin);
    return parsed.protocol === 'http:' && parsed.origin === trusted.origin &&
      parsed.hostname === '127.0.0.1' && !parsed.username && !parsed.password;
  } catch {
    return false;
  }
}

function localAssetUrl(candidate, files) {
  return files.some((file) => candidate === pathToFileURL(file).href);
}

function permittedUrl(candidate, origin, offlineFiles) {
  return dashboardUrl(candidate, origin) || localAssetUrl(candidate, offlineFiles);
}

function permittedRequest(candidate, origin, offlineFiles) {
  if (permittedUrl(candidate, origin, offlineFiles)) return true;
  try {
    const parsed = new URL(candidate);
    return parsed.protocol === 'blob:' && parsed.origin === new URL(origin).origin;
  } catch {
    return false;
  }
}

function configuredOrigin(output) {
  const port = output.trim();
  if (!/^[1-9]\d{0,4}$/.test(port) || Number(port) > 65535) {
    throw new Error('Invalid configured dashboard port');
  }
  return new URL('http://127.0.0.1:' + port).origin;
}

module.exports = { dashboardUrl, localAssetUrl, permittedUrl, permittedRequest, configuredOrigin };
