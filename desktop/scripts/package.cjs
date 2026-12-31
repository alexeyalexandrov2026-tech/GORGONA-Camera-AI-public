'use strict';

const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const source = path.resolve(__dirname, '..');
const pkg = require(path.join(source, 'package.json'));
const electronVersion = pkg.devDependencies.electron;
const output = path.join(source, 'dist');
const destination = path.join(output, 'GORGONA Desktop-win32-x64');
const included = new Set([
  'package.json', 'main.cjs', 'preload.cjs', 'offline.html',
  'offline.css', 'offline.js', 'build-info.json', 'lib', 'lib/security.cjs',
  'lib/session.cjs', 'lib/access-link.cjs',
]);

function inside(parent, child) {
  const relative = path.relative(parent, child);
  return relative && relative !== '..' && !relative.startsWith(`..${path.sep}`) &&
    !path.isAbsolute(relative);
}

function ignore(candidate) {
  // Packager currently passes a root-relative name such as `/main.cjs` to an
  // ignore function; accept an absolute path too for future versions.
  const name = /^[A-Za-z]:[\\/]/.test(candidate)
    ? path.relative(source, candidate) : candidate.replace(/^[\\/]+/, '');
  const relative = name.split(path.sep).join('/');
  if (!relative || relative === '.') return false;
  return !included.has(relative) && !Array.from(included).some((name) =>
    name.startsWith(`${relative}/`));
}

async function digest(file) {
  const hash = crypto.createHash('sha256');
  for await (const chunk of fs.createReadStream(file)) hash.update(chunk);
  return hash.digest('hex');
}

async function main() {
  if (!inside(source, output) || !inside(output, destination)) {
    throw new Error('unsafe package destination');
  }
  if (!/^\d+\.\d+\.\d+$/.test(electronVersion)) {
    throw new Error('Electron must be pinned to an exact version');
  }
  if (!/^\d+\.\d+\.\d+$/.test(pkg.version)) {
    throw new Error('Application must have a numeric release version');
  }
  const repo = path.resolve(source, '..');
  const dirty = execFileSync('git', ['status', '--porcelain', '--', 'desktop'],
    { cwd: repo, encoding: 'utf8' }).trim();
  if (dirty) throw new Error('Desktop source has uncommitted changes');
  const commit = execFileSync('git', ['rev-parse', 'HEAD'],
    { cwd: repo, encoding: 'utf8' }).trim();
  const buildInfo = {
    product: 'GORGONA Camera Monitor', version: pkg.version, commit,
    built_at: new Date().toISOString(), electron: electronVersion,
    node: process.version, platform: 'win32', arch: 'x64',
  };
  fs.writeFileSync(path.join(source, 'build-info.json'),
    `${JSON.stringify(buildInfo, null, 2)}\n`);
  const { packager } = await import('@electron/packager');
  const bundles = await packager({
    dir: source, name: 'GORGONA Desktop', platform: 'win32', arch: 'x64',
    electronVersion, appVersion: pkg.version, buildVersion: pkg.version,
    win32metadata: { ProductName: 'GORGONA Camera Monitor',
      FileDescription: 'GORGONA Camera Monitor Desktop',
      CompanyName: 'Gorgona One Cherubim' },
    out: output, asar: true, prune: true,
    overwrite: true, ignore,
  });
  if (bundles.length !== 1 || path.resolve(bundles[0]) !== destination) {
    throw new Error('unexpected package result');
  }
  const executable = path.join(destination, 'GORGONA Desktop.exe');
  const archive = path.join(destination, 'resources', 'app.asar');
  for (const file of [executable, archive]) {
    if (!fs.statSync(file).isFile()) throw new Error(`missing package file: ${file}`);
  }
  // Sign before recording the hash. A package without a signature is for testing only.
  if (process.env.GORGONA_SELF_SIGNED_SHA256) {
    const pin = process.env.GORGONA_SELF_SIGNED_SHA256;
    const thumb = process.env.GORGONA_SIGNER_SHA1 || '';
    if (!/^[a-f0-9]{64}$/i.test(pin) || !/^[a-f0-9]{40}$/i.test(thumb) ||
        process.env.GORGONA_TIMESTAMP_URL) throw new Error('Invalid direct signing profile');
    execFileSync('pwsh.exe', ['-NoProfile', '-NonInteractive', '-File',
      path.join(repo, 'scripts', 'pinned_authenticode.ps1'), '-Sign', '-File', executable,
      '-Thumbprint', thumb, '-CertificateSha256', pin], { stdio: 'inherit' });
  } else if (process.env.GORGONA_SIGNER_SHA1) {
    const signer = process.env.GORGONA_SIGNER_SHA1;
    const timestamp = new URL(process.env.GORGONA_TIMESTAMP_URL);
    if (!/^[a-f0-9]{40}$/i.test(signer) || timestamp.protocol !== 'https:' ||
        timestamp.username || timestamp.password) throw new Error('Invalid signing settings');
    execFileSync('signtool.exe', ['sign', '/sha1', signer, '/fd', 'SHA256',
      '/tr', timestamp.href, '/td', 'SHA256', executable], { stdio: 'inherit' });
    execFileSync('signtool.exe', ['verify', '/pa', executable], { stdio: 'inherit' });
  }
  const manifest = {
    ...buildInfo,
    executable_sha256: await digest(executable), archive_sha256: await digest(archive),
  };
  fs.writeFileSync(path.join(output, 'package-manifest.json'),
    `${JSON.stringify(manifest, null, 2)}\n`);
  console.log(JSON.stringify({ destination, ...manifest }));
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
