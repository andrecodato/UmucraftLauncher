'use strict';
// node --test test/  (ou: npm test)
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');

const { syncFiles, validateIndex, STATE_FILE } = require('../src/main/services/fileSyncService');

const sha1 = (b) => crypto.createHash('sha1').update(b).digest('hex');

/** Servidor falso: um "objects/" em memória + índice por release. */
function fakeServer() {
  const objects = new Map();
  const indexes = new Map();
  const requests = [];
  const downloadFile = async (url, dest, _label, opts = {}) => {
    requests.push(url);
    let body;
    if (url.startsWith('idx:')) body = indexes.get(url);
    else body = objects.get(url.split('/').pop());
    if (body === undefined) { const e = new Error(`404 ${url}`); e.statusCode = 404; throw e; }
    if (opts.sha1 && sha1(body) !== opts.sha1) throw new Error('hash mismatch');
    fs.mkdirSync(path.dirname(dest), { recursive: true });
    fs.writeFileSync(dest, body);
  };
  let n = 0;
  const release = (files) => {
    const entries = Object.entries(files).map(([p, content]) => {
      const buf = Buffer.from(content);
      objects.set(sha1(buf), buf);
      return { path: p, sha1: sha1(buf), size: buf.length, kind: p.startsWith('mods/') ? 'mod' : 'extra' };
    });
    const idx = Buffer.from(JSON.stringify({ formatVersion: 1, files: entries }));
    const url = `idx:${++n}`;
    indexes.set(url, idx);
    return { releaseId: `r${n}`, filesIndexUrl: url, filesIndexSha1: sha1(idx), objectsBaseUrl: 'https://cdn/objects' };
  };
  return { downloadFile, release, requests, deps: { downloadFile, send() {}, log() {} } };
}

function tmpInstance() {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'umu-sync-'));
}
const read = (dir, rel) => fs.readFileSync(path.join(dir, rel), 'utf8');
const exists = (dir, rel) => fs.existsSync(path.join(dir, rel));
const objectRequests = (srv) => srv.requests.filter((u) => !u.startsWith('idx:')).length;

test('primeira sincronização baixa tudo', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  const r1 = srv.release({ 'mods/a.jar': 'A', 'mods/b.jar': 'B', 'config/x.toml': 'x=1', 'options.txt': 'fov:70' });
  await syncFiles(r1, dir, srv.deps);
  assert.equal(read(dir, 'mods/a.jar'), 'A');
  assert.equal(read(dir, 'config/x.toml'), 'x=1');
  assert.ok(exists(dir, STATE_FILE));
  assert.ok(!exists(dir, '.umu-staging'));
});

test('release nova baixa só o que mudou e remove mods que saíram', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  await syncFiles(srv.release({ 'mods/a.jar': 'A', 'mods/b.jar': 'B', 'config/x.toml': 'x=1' }), dir, srv.deps);
  const before = objectRequests(srv);
  await syncFiles(srv.release({ 'mods/a.jar': 'A', 'mods/c.jar': 'C', 'config/x.toml': 'x=1' }), dir, srv.deps);
  assert.equal(objectRequests(srv) - before, 1, 'só c.jar');
  assert.ok(!exists(dir, 'mods/b.jar'));
  assert.equal(read(dir, 'mods/c.jar'), 'C');
});

test('mesma release não baixa nem o índice', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  const r1 = srv.release({ 'mods/a.jar': 'A', 'options.txt': 'o' });
  await syncFiles(r1, dir, srv.deps);
  const n = srv.requests.length;
  const res = await syncFiles(r1, dir, srv.deps);
  assert.equal(res.upToDate, true);
  assert.equal(srv.requests.length, n);
});

test('jar solto à mão ou corrompido é corrigido', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  const r1 = srv.release({ 'mods/a.jar': 'AAAA' });
  await syncFiles(r1, dir, srv.deps);
  fs.writeFileSync(path.join(dir, 'mods/hack.jar'), 'x');
  fs.writeFileSync(path.join(dir, 'mods/a.jar'), 'AA'); // truncado
  await syncFiles(r1, dir, srv.deps);
  assert.ok(!exists(dir, 'mods/hack.jar'));
  assert.equal(read(dir, 'mods/a.jar'), 'AAAA');
});

test('extra editado pelo player é preservado até o servidor mudar o arquivo', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  await syncFiles(srv.release({ 'options.txt': 'fov:70', 'config/x.toml': 'x=1' }), dir, srv.deps);
  fs.writeFileSync(path.join(dir, 'options.txt'), 'fov:90;key.jump:k');

  // release nova que mexe só no config: options do player fica
  await syncFiles(srv.release({ 'options.txt': 'fov:70', 'config/x.toml': 'x=2' }), dir, srv.deps);
  assert.equal(read(dir, 'options.txt'), 'fov:90;key.jump:k');
  assert.equal(read(dir, 'config/x.toml'), 'x=2');

  // servidor muda o options.txt: aí sobrescreve (mesmo comportamento do zip)
  await syncFiles(srv.release({ 'options.txt': 'fov:80', 'config/x.toml': 'x=2' }), dir, srv.deps);
  assert.equal(read(dir, 'options.txt'), 'fov:80');
});

test('extra removido do pack só é apagado se o player não mexeu', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  await syncFiles(srv.release({ 'config/a.toml': 'a', 'config/b.toml': 'b' }), dir, srv.deps);
  fs.writeFileSync(path.join(dir, 'config/b.toml'), 'mexido');
  await syncFiles(srv.release({}), dir, srv.deps);
  assert.ok(!exists(dir, 'config/a.toml'));
  assert.equal(read(dir, 'config/b.toml'), 'mexido');
});

test('saves e arquivos fora do índice nunca são tocados', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  fs.mkdirSync(path.join(dir, 'saves/mundo'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'saves/mundo/level.dat'), 'precioso');
  fs.writeFileSync(path.join(dir, 'servers.dat'), 'meu');
  await syncFiles(srv.release({ 'mods/a.jar': 'A' }), dir, srv.deps);
  await syncFiles(srv.release({ 'mods/b.jar': 'B' }), dir, srv.deps);
  assert.equal(read(dir, 'saves/mundo/level.dat'), 'precioso');
  assert.equal(read(dir, 'servers.dat'), 'meu');
});

test('migração do sync por zip: mods iguais não são baixados de novo', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  fs.mkdirSync(path.join(dir, 'mods'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'mods/a.jar'), 'A');
  fs.writeFileSync(path.join(dir, 'mods/b.jar'), 'velho');
  fs.writeFileSync(path.join(dir, 'options.txt'), 'do player');
  fs.writeFileSync(path.join(dir, '.extras-version'), 'ev1');
  const r = { ...srv.release({ 'mods/a.jar': 'A', 'mods/b.jar': 'novo', 'options.txt': 'do pack' }), extrasVersion: 'ev1' };
  await syncFiles(r, dir, srv.deps);
  assert.equal(objectRequests(srv), 1, 'só b.jar');
  assert.equal(read(dir, 'mods/b.jar'), 'novo');
  assert.equal(read(dir, 'options.txt'), 'do player', 'extras já estavam na versão: respeita');
});

test('falha de rede no meio não mexe na instância', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  await syncFiles(srv.release({ 'mods/a.jar': 'A', 'mods/b.jar': 'B' }), dir, srv.deps);
  const r2 = srv.release({ 'mods/c.jar': 'C', 'mods/d.jar': 'D' });
  const failing = { ...srv.deps, downloadFile: async (url, ...rest) => {
    if (url.endsWith(sha1('D'))) throw new Error('ECONNRESET');
    return srv.downloadFile(url, ...rest);
  } };
  await assert.rejects(syncFiles(r2, dir, failing), /ECONNRESET/);
  assert.equal(read(dir, 'mods/a.jar'), 'A');
  assert.equal(read(dir, 'mods/b.jar'), 'B');
  assert.ok(!exists(dir, 'mods/c.jar'));
  assert.ok(!exists(dir, '.umu-staging'));
  await syncFiles(r2, dir, srv.deps);
  assert.deepEqual(fs.readdirSync(path.join(dir, 'mods')).sort(), ['c.jar', 'd.jar']);
});

test('mesmo conteúdo em dois caminhos baixa uma vez', async () => {
  const srv = fakeServer();
  const dir = tmpInstance();
  await syncFiles(srv.release({ 'config/a.txt': 'same', 'config/b.txt': 'same' }), dir, srv.deps);
  assert.equal(objectRequests(srv), 1);
  assert.equal(read(dir, 'config/a.txt'), 'same');
  assert.equal(read(dir, 'config/b.txt'), 'same');
});

test('índice com caminho malicioso é recusado', () => {
  const dir = tmpInstance();
  const h = sha1('x');
  for (const bad of ['../evil', '/abs', 'C:/x', 'a/../../b', 'a\\b', '', '.umu-staging/x', 'a//b']) {
    assert.throws(() => validateIndex({ files: [{ path: bad, sha1: h, size: 1 }] }, dir), /caminho/, bad);
  }
  assert.throws(() => validateIndex({ files: [{ path: 'ok', sha1: 'nope', size: 1 }] }, dir), /entrada inválida/);
  assert.throws(() => validateIndex({ files: [{ path: 'a', sha1: h, size: 1 }, { path: 'a', sha1: h, size: 1 }] }, dir), /duplicado/);
});
