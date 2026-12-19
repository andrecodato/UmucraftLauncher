'use strict';
const { ipcMain } = require('electron');
const path = require('path');
const fs = require('fs');
const { BASE_DIR, CONFIG, LATEST_MC_VERSION } = require('../utils/paths');
const { send, log } = require('../utils/ipcSender');
const { httpGetJson } = require('../utils/http');
const { describeNetworkError } = require('../utils/netErrors');
const { fetchManifest } = require('../services/manifestService');
const { syncMods, syncExtras } = require('../services/modSyncService');
const { syncFiles, forgetFileState } = require('../services/fileSyncService');
const { getRequiredJavaVersion, launchMinecraft } = require('../services/minecraftLauncher');
const { ensureVersionJson, slugify } = require('../services/versionInstaller');
const state = require('../state');

function registerLauncherIpc() {
  ipcMain.handle('startup-check', async () => {
    return {
      javaPath: state.resolvedJavaPath,
      ok: !!state.resolvedJavaPath,
    };
  });

  ipcMain.handle('fetch-manifest', async (_, opts = {}) => {
    try {
      const manifest = await fetchManifest(opts.channel);
      fs.writeFileSync(
        path.join(BASE_DIR, 'cache', 'manifest.json'),
        JSON.stringify(manifest, null, 2)
      );
      return { ok: true, manifest };
    } catch (err) {
      const cachePath = path.join(BASE_DIR, 'cache', 'manifest.json');
      if (fs.existsSync(cachePath)) {
        log(`Could not reach server, using cached manifest: ${err.message}`);
        return { ok: true, manifest: JSON.parse(fs.readFileSync(cachePath, 'utf8')), cached: true };
      }
      return { ok: false, error: describeNetworkError(err) };
    }
  });

  ipcMain.handle('fetch-mods-list', async (_, { url, profileName }) => {
    const cachePath = path.join(BASE_DIR, 'cache', `mods-list-${slugify(profileName)}.json`);
    try {
      const modsList = await httpGetJson(url);
      fs.mkdirSync(path.dirname(cachePath), { recursive: true });
      fs.writeFileSync(cachePath, JSON.stringify(modsList));
      return { ok: true, modsList };
    } catch (err) {
      if (fs.existsSync(cachePath)) {
        return { ok: true, modsList: JSON.parse(fs.readFileSync(cachePath, 'utf8')), cached: true };
      }
      return { ok: false, error: describeNetworkError(err) };
    }
  });

  // Split from a single "sync-and-launch" call so the renderer can insert
  // the first-launch RAM setup modal between "sync finished" and "java
  // spawned" — sync-profile does everything up through mods/extras, hands
  // back what launch-profile needs, and the renderer decides what RAM value
  // to pass to launch-profile (either the saved config, or whatever the
  // user just picked in the modal).
  ipcMain.handle('sync-profile', async (_, { config, manifest }) => {
    try {
      const profileName = config.selectedProfile || CONFIG.DEFAULT_PROFILE;
      const profileManifest = manifest.profiles?.[profileName];
      if (!profileManifest) {
        throw new Error(`Perfil "${profileName}" não encontrado no manifesto.`);
      }

      const mcVersion = profileManifest.minecraftVersion || LATEST_MC_VERSION;
      const loader = profileManifest.loader || 'vanilla';
      const javaInfo = getRequiredJavaVersion(mcVersion, profileManifest.javaMajor);

      const gameRoot = config.minecraftDir || BASE_DIR;
      const instanceDir = path.join(gameRoot, 'instances', slugify(profileName));
      fs.mkdirSync(instanceDir, { recursive: true });

      send('phase', 'java');

      send('status', loader !== 'vanilla' ? `Verificando ${loader}...` : 'Verificando Minecraft...');
      send('phase', 'loader');
      const versionId = await ensureVersionJson({
        gameRoot,
        mcVersion,
        loader,
        loaderVersion: profileManifest.loaderVersion,
        versionJsonUrl: profileManifest.versionJsonUrl,
        versionJsonMd5: profileManifest.versionJsonMd5,
      });

      send('status', 'Sincronizando mods...');
      send('phase', 'mods');
      if (profileManifest.filesIndexUrl && profileManifest.objectsBaseUrl) {
        // Release no formato novo: baixa só os arquivos que mudaram.
        await syncFiles(profileManifest, instanceDir);
      } else {
        // Release antiga (ou servidor ainda não atualizado): zip inteiro.
        forgetFileState(instanceDir);
        const updatedCount = await syncMods(profileManifest, instanceDir);
        if (updatedCount > 0) {
          log(`${updatedCount} mod(s) atualizado(s).`);
        } else {
          log('Todos os mods estão atualizados!');
        }

        send('status', 'Sincronizando config/shaders...');
        const updatedExtras = await syncExtras(profileManifest, instanceDir);
        if (updatedExtras > 0) {
          log('Config/shaders/extras atualizados.');
        }
      }

      return {
        ok: true,
        profileName,
        gameRoot,
        instanceDir,
        mcVersion,
        versionId,
        loader,
        loaderVersion: profileManifest.loaderVersion,
        javaMajor: javaInfo.major,
      };
    } catch (err) {
      // O log guarda o erro técnico cru (é ele que serve para depurar);
      // a UI recebe a versão que diz ao jogador o que de fato fazer.
      log(`ERRO: ${err.message}`);
      return { ok: false, error: describeNetworkError(err) };
    }
  });

  ipcMain.handle('launch-profile', async (_, opts) => {
    const { gameRoot, instanceDir, mcVersion, versionId, loader, loaderVersion, javaMajor, ram, username } = opts;
    try {
      send('status', 'Iniciando Minecraft...');
      send('phase', 'launch');

      const pid = await launchMinecraft({
        javaMajorHint: javaMajor,
        gameRoot,
        instanceDir,
        ram: ram || 4096,
        username: username || 'Player',
        mcVersion,
        versionId,
        loader,
        loaderVersion,
      });

      send('launched', { pid });
      return { ok: true, pid };
    } catch (err) {
      // O log guarda o erro técnico cru (é ele que serve para depurar);
      // a UI recebe a versão que diz ao jogador o que de fato fazer.
      log(`ERRO: ${err.message}`);
      return { ok: false, error: describeNetworkError(err) };
    }
  });
}

module.exports = { registerLauncherIpc };
