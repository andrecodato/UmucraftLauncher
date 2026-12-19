'use strict';
/**
 * Ponta a ponta entre as duas metades do sistema: o publisher Python
 * (deploy/file-server/publisher.py) publica releases de verdade num diretório
 * temporário, um servidor HTTP local serve esse `www/`, e o sync do launcher
 * (com o downloadFile/netClient reais, pela stack HTTP do Node) baixa.
 *
 * É o teste que pega formato divergente entre servidor e cliente. Pula se
 * não houver python3 na máquina.
 */
const test = require('node:test');
const assert = require('node:assert');
const { spawnSync } = require('child_process');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');

const { syncFiles } = require('../src/main/services/fileSyncService');
const { downloadFile } = require('../src/main/utils/download');

const PY = process.platform === 'win32' ? 'python' : 'python3';
const hasPython = spawnSync(PY, ['--version']).status === 0;
const PUBLISHER_DIR = path.join(__dirname, '..', 'deploy', 'file-server');

function serve(root) {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const rel = decodeURIComponent(new URL(req.url, 'http://x').pathname);
      const file = path.join(root, rel);
      if (!file.startsWith(root) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
        res.writeHead(404); return res.end();
      }
      const data = fs.readFileSync(file);
      res.writeHead(200, { 'Content-Length': data.length });
      res.end(data);
    });
    server.listen(0, '127.0.0.1', () => resolve(server));
  });
}

function publish(root, baseUrl, profile, pack) {
  const tree = fs.mkdtempSync(path.join(os.tmpdir(), 'umu-pack-'));
  for (const [rel, content] of Object.entries(pack)) {
    fs.mkdirSync(path.dirname(path.join(tree, rel)), { recursive: true });
    fs.writeFileSync(path.join(tree, rel), content);
  }
  const script = `
import sys; sys.path.insert(0, ${JSON.stringify(PUBLISHER_DIR)})
import publisher as pub
from pathlib import Path
paths = pub.Paths(root=${JSON.stringify(root)}, public_base_url=${JSON.stringify(baseUrl)})
pub.init(paths)
pub.publish_tree(paths, ${JSON.stringify(profile)}, Path(${JSON.stringify(tree)}), channel="stable")
`;
  const r = spawnSync(PY, ['-c', script], { encoding: 'utf8', env: { ...process.env, UMU_STAGING_DIR: path.join(root, 'staging') } });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(fs.readFileSync(path.join(root, 'www', 'manifest.json'), 'utf8'));
}

test('launcher sincroniza o que o publisher publica', { skip: !hasPython && 'python3 ausente' }, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'umu-srv-'));
  const www = path.join(root, 'www');
  fs.mkdirSync(www);
  const server = await serve(www);
  const base = `http://127.0.0.1:${server.address().port}`;
  const deps = { downloadFile, send() {}, log() {} };
  try {
    const instance = JSON.stringify({ id: '1.21.1', launcher: { loaderVersion: { type: 'NeoForge', version: '21.1.1' }, mods: [] } });
    const big = Buffer.alloc(3 * 1024 * 1024, 7); // > 1 chunk, exercita stream + content-length
    let m = publish(root, base, 'Main Pack', {
      'mods/a.jar': 'A', 'mods/big.jar': big, 'config/c.toml': 'c=1', 'instance.json': instance,
    });
    const p1 = m.profiles['Main Pack'];
    assert.ok(p1.filesIndexUrl.includes('Main%20Pack'));

    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'umu-inst-'));
    await syncFiles(p1, dir, deps);
    assert.equal(fs.readFileSync(path.join(dir, 'mods/a.jar'), 'utf8'), 'A');
    assert.ok(fs.readFileSync(path.join(dir, 'mods/big.jar')).equals(big));
    assert.equal(fs.readFileSync(path.join(dir, 'config/c.toml'), 'utf8'), 'c=1');
    assert.ok(!fs.existsSync(path.join(dir, 'instance.json')), 'instance.json não vai pro player');

    // Zip legado da mesma release continua válido pros launchers antigos.
    const zipName = p1.modsZipUrl.split('/').pop();
    assert.ok(fs.existsSync(path.join(www, 'profiles', 'Main Pack', 'releases', p1.releaseId, zipName)));

    m = publish(root, base, 'Main Pack', {
      'mods/a.jar': 'A2', 'mods/big.jar': big, 'config/c.toml': 'c=1', 'instance.json': instance,
    });
    await syncFiles(m.profiles['Main Pack'], dir, deps);
    assert.equal(fs.readFileSync(path.join(dir, 'mods/a.jar'), 'utf8'), 'A2');
    assert.deepEqual(fs.readdirSync(path.join(dir, 'mods')).sort(), ['a.jar', 'big.jar']);
  } finally {
    server.close();
  }
});
