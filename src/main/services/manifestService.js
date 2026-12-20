'use strict';
const { httpGetJson } = require('../utils/http');
const { log } = require('../utils/ipcSender');
const { CONFIG } = require('../utils/paths');

/**
 * Busca o manifest publicado pelo file-server.
 *
 * Sai pela camada compartilhada (`netClient`): checa status, segue redirect,
 * tenta de novo em falha transitória e usa a stack de rede do Electron
 * (certificados e proxy do sistema).
 *
 * Canal `beta` lê `manifest-beta.json`, que o servidor gera com as releases
 * em teste e cai no estável pra perfis sem beta. Se o servidor ainda não
 * publica o beta (versão antiga do file-server), volta pro estável em vez
 * de deixar o player sem jogar.
 */
async function fetchManifest(channel = 'stable') {
  if (channel !== 'beta') return httpGetJson(CONFIG.MANIFEST_URL);
  try {
    return await httpGetJson(CONFIG.MANIFEST_URL.replace(/manifest\.json$/, 'manifest-beta.json'), { attempts: 2 });
  } catch (err) {
    if (err.statusCode !== 404) throw err;
    log('Servidor sem canal beta, usando o estável.');
    return httpGetJson(CONFIG.MANIFEST_URL);
  }
}

module.exports = { fetchManifest };
