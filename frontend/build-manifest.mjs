import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const ROOT_FILES = ['package.json', 'package-lock.json', 'vite.config.js', 'index.html'];

function toPosix(value) {
  return value.split(path.sep).join('/');
}

function compareUtf8(a, b) {
  return Buffer.compare(Buffer.from(a, 'utf8'), Buffer.from(b, 'utf8'));
}

export function collectFingerprintFiles(frontendDir) {
  const root = path.resolve(frontendDir);
  let rootStat;
  try {
    rootStat = fs.lstatSync(root);
  } catch (error) {
    throw new Error(`frontend directory not found: ${root}`);
  }
  if (!rootStat.isDirectory()) {
    throw new Error(`frontend directory not found: ${root}`);
  }

  const files = [];
  for (const name of ROOT_FILES) {
    const candidate = path.join(root, name);
    let stat;
    try {
      stat = fs.lstatSync(candidate);
    } catch (error) {
      throw new Error(`missing frontend file: ${candidate}`);
    }
    if (!stat.isFile() || stat.isSymbolicLink()) {
      throw new Error(`missing frontend file: ${candidate}`);
    }
    files.push(name);
  }

  const src = path.join(root, 'src');
  let srcStat;
  try {
    srcStat = fs.lstatSync(src);
  } catch (error) {
    throw new Error(`missing frontend source directory: ${src}`);
  }
  if (!srcStat.isDirectory() || srcStat.isSymbolicLink()) {
    throw new Error(`missing frontend source directory: ${src}`);
  }

  const walk = (dir) => {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    entries.sort((a, b) => compareUtf8(a.name, b.name));
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory() && !entry.isSymbolicLink()) {
        walk(full);
      } else if (entry.isFile() && !entry.isSymbolicLink()) {
        files.push(toPosix(path.relative(root, full)));
      }
    }
  };
  walk(src);

  return files.sort(compareUtf8);
}

export function computeFingerprint(frontendDir) {
  const root = path.resolve(frontendDir);
  const hash = createHash('sha256');
  for (const relpath of collectFingerprintFiles(root)) {
    const content = fs.readFileSync(path.join(root, relpath));
    hash.update(Buffer.from(relpath, 'utf8'));
    hash.update(Buffer.from([0]));
    hash.update(Buffer.from(String(content.length), 'ascii'));
    hash.update(Buffer.from([0]));
    hash.update(content);
  }
  return hash.digest('hex');
}

function collectAssets(outDir) {
  const assetsDir = path.join(outDir, 'assets');
  if (!fs.existsSync(assetsDir)) return [];
  const files = [];
  const walk = (dir) => {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory() && !entry.isSymbolicLink()) {
        walk(full);
      } else if (entry.isFile() && !entry.isSymbolicLink()) {
        files.push(toPosix(path.relative(outDir, full)));
      }
    }
  };
  walk(assetsDir);
  return files.sort(compareUtf8);
}

export function createBuildManifestPlugin(frontendDir) {
  const root = path.resolve(frontendDir);
  let outDir = null;
  return {
    name: 'odai-build-manifest',
    apply: 'build',
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
    },
    closeBundle() {
      if (!outDir) {
        outDir = path.resolve(root, '../static/app');
      }
      const manifest = {
        fingerprint: computeFingerprint(root),
        assets: collectAssets(outDir),
      };
      fs.writeFileSync(
        path.join(outDir, 'build-manifest.json'),
        `${JSON.stringify(manifest, null, 2)}\n`,
      );
    },
  };
}
