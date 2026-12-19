'use strict';
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');

/**
 * Sincronização por arquivo (manifest com `filesIndexUrl`).
 *
 * O file-server publica cada release como um índice `files.json`
 * (`{path, sha1, size, kind}` de cada arquivo) e guarda cada arquivo uma vez
 * só em `objects/<sha1[:2]>/<sha1>`. Isso troca o modelo antigo — apagar
 * `mods/` e baixar o `mods.zip` inteiro (centenas de MB) a cada mudança —
 * por baixar só o que mudou de fato.
 *
 * Regras, e por quê:
 *
 *  - **mods/ é do servidor.** Todo arquivo em `mods/` que não está no índice
 *    sai (o sync por zip já fazia isso, limpando a pasta inteira). Jar com
 *    tamanho certo e sha1 conhecido do último sync é confiado sem rehash:
 *    hashear 600MB a cada JOGAR seria lento à toa.
 *  - **Extras (config/, options.txt, shaders...) respeitam o jogador.** Um
 *    extra só é sobrescrito quando o *servidor* mudou aquele arquivo desde
 *    o último sync (ou quando ele não existe). Se o player trocou um keybind
 *    no options.txt, isso fica — mesmo comportamento do sync por zip, que só
 *    reaplicava os extras quando `extrasVersion` mudava.
 *  - **Nada toca a instância até tudo estar baixado.** Os objetos vão pra
 *    `.umu-staging/` dentro da instância (mesmo volume → rename atômico) e
 *    só depois são movidos pro lugar. Queda de rede no meio = instância
 *    intacta.
 *  - **Caminho do índice nunca sai da instância.** `..`, absoluto ou drive
 *    do Windows derrubam o sync inteiro: índice assim é bug ou ataque.
 */

const STATE_FILE = '.umu-files.json';
const STAGING_DIR = '.umu-staging';
const SHA1_RE = /^[0-9a-f]{40}$/;
const CONCURRENCY = 8; // ver CLAUDE.md: 8 com keep-alive = mesma vazão de 16 com metade dos sockets

const delay = (ms) => new Promise((r) => setTimeout(r, ms));

function hashFileSha1(filePath) {
  return new Promise((resolve) => {
    const h = crypto.createHash('sha1');
    const s = fs.createReadStream(filePath);
    s.on('error', () => resolve(null));
    s.on('data', (c) => h.update(c));
    s.on('end', () => resolve(h.digest('hex')));
  });
}

// Windows segura arquivo recém-criado por um instante (antivírus, indexador).
async function withRetry(fn, { attempts = 5, delayMs = 250 } = {}) {
  for (let i = 1; ; i++) {
    try {
      return fn();
    } catch (err) {
      const retryable = ['EPERM', 'EBUSY', 'EACCES'].includes(err.code);
      if (!retryable || i >= attempts) throw err;
      await delay(delayMs * i);
    }
  }
}

function statOrNull(p) {
  try {
    const st = fs.statSync(p);
    return st.isFile() ? st : null;
  } catch {
    return null;
  }
}

function readJson(p, fallback) {
  try {
    return JSON.parse(fs.readFileSync(p, 'utf8'));
  } catch {
    return fallback;
  }
}

/** Valida o índice e resolve cada caminho dentro de instanceDir. */
function validateIndex(index, instanceDir) {
  if (!index || !Array.isArray(index.files)) {
    throw new Error('Índice de arquivos inválido (sem "files").');
  }
  const root = path.resolve(instanceDir);
  const seen = new Set();
  return index.files.map((f) => {
    const rel = typeof f.path === 'string' ? f.path : '';
    const parts = rel.split('/');
    if (!rel || rel.startsWith('/') || rel.includes('\\') || parts.some((p) => p === '' || p === '.' || p === '..')
      || /^[a-zA-Z]:/.test(rel) || parts[0] === STAGING_DIR || parts[0].startsWith('.umu-')) {
      throw new Error(`Índice de arquivos com caminho inválido: ${JSON.stringify(rel)}`);
    }
    const abs = path.resolve(root, ...parts);
    if (!abs.startsWith(root + path.sep)) {
      throw new Error(`Índice de arquivos com caminho fora da instância: ${JSON.stringify(rel)}`);
    }
    if (!SHA1_RE.test(f.sha1 || '') || !Number.isInteger(f.size) || f.size < 0) {
      throw new Error(`Índice de arquivos com entrada inválida: ${JSON.stringify(rel)}`);
    }
    // No Windows Config/x e config/x são o mesmo arquivo.
    const key = process.platform === 'win32' ? rel.toLowerCase() : rel;
    if (seen.has(key)) throw new Error(`Índice de arquivos com caminho duplicado: ${rel}`);
    seen.add(key);
    return { path: rel, abs, sha1: f.sha1, size: f.size, kind: f.kind === 'mod' ? 'mod' : 'extra' };
  });
}

/**
 * Decide o que baixar e o que apagar. Puro o bastante pra testar: só lê o
 * disco (stat/hash), não escreve nada.
 */
async function planSync({ files, instanceDir, prevState, legacyExtrasCurrent }) {
  const prev = (prevState && prevState.files) || {};
  const toDownload = [];
  const unchanged = [];

  for (const f of files) {
    const st = statOrNull(f.abs);
    const p = prev[f.path];
    let ok = false;

    if (f.kind === 'mod') {
      if (st && st.size === f.size) {
        if (p && p.sha1 === f.sha1) ok = true;
        // Sem registro (primeiro sync neste formato, vindo do zip): hasheia
        // uma vez só; o registro gravado no fim evita repetir.
        else if (!p) ok = (await hashFileSha1(f.abs)) === f.sha1;
      }
    } else if (st) {
      if (p) {
        // Servidor não mudou esse extra desde o último sync: fica como o
        // jogador deixou, mesmo que ele tenha editado.
        ok = p.sha1 === f.sha1;
      } else if (legacyExtrasCurrent) {
        // Instância veio do sync por zip, já na mesma versão de extras.
        ok = true;
      } else {
        ok = st.size === f.size && (await hashFileSha1(f.abs)) === f.sha1;
      }
    }
    (ok ? unchanged : toDownload).push(f);
  }

  const wanted = new Set(files.map((f) => f.path));
  const toDelete = [];

  // Extras que o servidor parou de mandar: só apaga se o player não mexeu.
  // Mods que saíram do índice: sempre.
  for (const [rel, p] of Object.entries(prev)) {
    if (wanted.has(rel)) continue;
    const parts = rel.split('/');
    if (parts.some((x) => x === '..' || x === '') || rel.startsWith('/')) continue;
    const abs = path.join(instanceDir, ...parts);
    const st = statOrNull(abs);
    if (!st) continue;
    if (p.kind === 'mod' || (st.size === p.size && (await hashFileSha1(abs)) === p.sha1)) {
      toDelete.push(abs);
    }
  }

  // mods/ inteira é do servidor: qualquer coisa fora do índice sai (jar
  // velho, mod que o player soltou à mão, pasta de cache de mod).
  const modsDir = path.join(instanceDir, 'mods');
  const modNames = new Set(files.filter((f) => f.path.startsWith('mods/')).map((f) => f.path.split('/')[1]));
  const caseFold = process.platform === 'win32';
  const modNamesFolded = new Set([...modNames].map((n) => n.toLowerCase()));
  let entries = [];
  try { entries = fs.readdirSync(modsDir); } catch { /* sem pasta */ }
  for (const name of entries) {
    const keep = caseFold ? modNamesFolded.has(name.toLowerCase()) : modNames.has(name);
    const abs = path.join(modsDir, name);
    if (!keep && !toDelete.includes(abs)) toDelete.push(abs);
  }

  return { toDownload, unchanged, toDelete };
}

function objectUrl(base, sha1) {
  return `${base.replace(/\/+$/, '')}/${sha1.slice(0, 2)}/${sha1}`;
}

/**
 * Sincroniza a instância com a release do manifest.
 *
 * `deps` existe pros testes: em produção tudo vem dos módulos reais
 * (netClient via download.js, IPC pro renderer).
 */
async function syncFiles(profileManifest, instanceDir, deps = {}) {
  const {
    downloadFile = require('../utils/download').downloadFile,
    send = require('../utils/ipcSender').send,
    log = require('../utils/ipcSender').log,
    concurrency = CONCURRENCY,
  } = deps;
  const { mapWithConcurrency } = require('../utils/concurrency');

  const { filesIndexUrl, filesIndexSha1, objectsBaseUrl, releaseId } = profileManifest;
  if (!filesIndexUrl || !objectsBaseUrl) throw new Error('Manifest sem filesIndexUrl/objectsBaseUrl.');

  fs.mkdirSync(instanceDir, { recursive: true });
  const statePath = path.join(instanceDir, STATE_FILE);
  const prevState = readJson(statePath, null);

  // Release já aplicada e nada sumiu do disco: sai rápido, sem baixar o índice.
  if (prevState && prevState.releaseId && prevState.releaseId === releaseId
    && prevState.indexSha1 === filesIndexSha1 && quickCheck(prevState, instanceDir)) {
    log(`Arquivos já estão na release ${releaseId}.`);
    send('sync-progress', { current: 1, total: 1, filename: 'Mods atualizados', percent: 100 });
    return { downloaded: 0, deleted: 0, upToDate: true };
  }

  send('sync-progress', { current: 0, total: 1, filename: 'Verificando arquivos...', percent: 0 });
  const stagingDir = path.join(instanceDir, STAGING_DIR);
  fs.rmSync(stagingDir, { recursive: true, force: true });
  fs.mkdirSync(stagingDir, { recursive: true });

  try {
    const indexPath = path.join(stagingDir, 'files.json');
    await downloadFile(filesIndexUrl, indexPath, 'Baixando lista de arquivos', {
      sha1: filesIndexSha1 || null, silent: true,
    });
    const files = validateIndex(readJson(indexPath, null), instanceDir);

    const extrasVersionFile = path.join(instanceDir, '.extras-version');
    const legacyExtrasCurrent = !prevState && !!profileManifest.extrasVersion
      && fs.existsSync(extrasVersionFile)
      && fs.readFileSync(extrasVersionFile, 'utf8').trim() === profileManifest.extrasVersion;

    const plan = await planSync({ files, instanceDir, prevState, legacyExtrasCurrent });

    // Mesmo conteúdo em dois caminhos = um download só.
    const bySha = new Map();
    for (const f of plan.toDownload) if (!bySha.has(f.sha1)) bySha.set(f.sha1, f);
    const unique = [...bySha.values()];
    const totalBytes = unique.reduce((s, f) => s + f.size, 0);
    log(`Release ${releaseId}: ${plan.unchanged.length} arquivo(s) em dia, ${plan.toDownload.length} pra baixar `
      + `(${(totalBytes / 1048576).toFixed(1)} MB), ${plan.toDelete.length} pra remover.`);

    const progress = new Map();
    let done = 0;
    let lastEmit = 0;
    const emit = (label, force) => {
      const now = Date.now();
      if (!force && now - lastEmit < 150) return;
      lastEmit = now;
      const bytes = [...progress.values()].reduce((s, b) => s + b, 0);
      send('sync-progress', {
        current: done,
        total: unique.length,
        filename: label,
        percent: totalBytes > 0 ? Math.min(100, Math.round((bytes / totalBytes) * 100)) : 100,
      });
    };

    await mapWithConcurrency(unique, concurrency, async (f) => {
      await downloadFile(objectUrl(objectsBaseUrl, f.sha1), path.join(stagingDir, f.sha1), f.path, {
        sha1: f.sha1,
        silent: true,
        onProgress: (_pct, downloaded) => { progress.set(f.sha1, downloaded); emit(path.basename(f.path)); },
      });
      progress.set(f.sha1, f.size);
      done++;
      emit(path.basename(f.path), true);
    });

    // A partir daqui é só disco local: aplica tudo.
    send('sync-progress', { current: unique.length, total: unique.length, filename: 'Aplicando arquivos...', percent: 100 });
    for (const target of plan.toDelete) {
      await withRetry(() => fs.rmSync(target, { recursive: true, force: true }));
    }
    const lastUse = new Map();
    plan.toDownload.forEach((f, i) => lastUse.set(f.sha1, i));
    for (const [i, f] of plan.toDownload.entries()) {
      fs.mkdirSync(path.dirname(f.abs), { recursive: true });
      const src = path.join(stagingDir, f.sha1);
      await withRetry(() => {
        // Uma pasta no lugar onde agora vai um arquivo (raro, mas rename falharia).
        if (fs.existsSync(f.abs) && !statOrNull(f.abs)) fs.rmSync(f.abs, { recursive: true, force: true });
        // Se outro caminho ainda precisa desse objeto, copia; o último move.
        if (lastUse.get(f.sha1) === i) fs.renameSync(src, f.abs);
        else fs.copyFileSync(src, f.abs);
      });
    }

    const state = {
      formatVersion: 1,
      releaseId,
      indexSha1: filesIndexSha1 || null,
      appliedAt: new Date().toISOString(),
      files: Object.fromEntries(files.map((f) => [f.path, { sha1: f.sha1, size: f.size, kind: f.kind }])),
    };
    fs.writeFileSync(`${statePath}.tmp`, JSON.stringify(state));
    fs.renameSync(`${statePath}.tmp`, statePath);

    // Mantém os marcadores do sync por zip coerentes: se o launcher for
    // rebaixado (ou a release voltar pro formato antigo), ele não rebaixa tudo.
    if (profileManifest.modsVersion) fs.writeFileSync(path.join(instanceDir, '.mods-version'), profileManifest.modsVersion);
    if (profileManifest.extrasVersion) fs.writeFileSync(extrasVersionFile, profileManifest.extrasVersion);

    const mods = files.filter((f) => f.kind === 'mod').length;
    log(`Sync concluído: ${mods} mod(s), ${files.length - mods} extra(s); ${plan.toDownload.length} baixado(s), `
      + `${plan.toDelete.length} removido(s).`);
    send('sync-progress', { current: 1, total: 1, filename: 'Mods atualizados!', percent: 100 });
    return { downloaded: plan.toDownload.length, deleted: plan.toDelete.length, upToDate: false };
  } finally {
    fs.rmSync(stagingDir, { recursive: true, force: true });
  }
}

/**
 * Atalho do caso comum (nada mudou no servidor): confere só que os mods
 * ainda estão lá com o tamanho certo e que ninguém soltou jar a mais.
 * Qualquer dúvida devolve false e o sync completo decide.
 */
function quickCheck(state, instanceDir) {
  const files = state.files || {};
  const mods = Object.entries(files).filter(([, f]) => f.kind === 'mod');
  for (const [rel, f] of mods) {
    const st = statOrNull(path.join(instanceDir, ...rel.split('/')));
    if (!st || st.size !== f.size) return false;
  }
  let onDisk = [];
  try { onDisk = fs.readdirSync(path.join(instanceDir, 'mods')); } catch { /* vazio */ }
  if (onDisk.length !== mods.length) return false;
  for (const [rel, f] of Object.entries(files)) {
    if (f.kind !== 'mod' && !statOrNull(path.join(instanceDir, ...rel.split('/')))) return false;
  }
  return true;
}

/** O sync por zip chama isto: o registro por arquivo deixa de valer. */
function forgetFileState(instanceDir) {
  try { fs.unlinkSync(path.join(instanceDir, STATE_FILE)); } catch { /* não existia */ }
}

module.exports = { syncFiles, planSync, validateIndex, forgetFileState, objectUrl, STATE_FILE };
