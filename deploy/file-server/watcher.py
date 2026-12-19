#!/usr/bin/env python3
"""Umucraft file-server — watcher da pasta Samba (fluxo legado, opcional).

O jeito principal de publicar agora é o painel (/admin/): upload do zip pelo
navegador, prévia do que muda, publicar no beta ou no estável, rollback.
Este watcher continua existindo pra quem prefere arrastar o pack na pasta
de rede: a cada mudança em staging/profiles/<Perfil>/ (com debounce), ele
chama publisher.publish_staging(), que cria uma release nova e ativa no
canal UMU_WATCHER_CHANNEL (padrão: stable, igual ao comportamento antigo).
Se o conteúdo não mudou, nada é publicado.

Pode desligar sem medo: `systemctl disable --now umucraft-watcher`.
"""
import logging
import os
import threading
import time
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import publisher

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("umucraft-watcher")

DEBOUNCE_SECONDS = float(os.environ.get("UMU_DEBOUNCE_SECONDS", "20"))
WATCHER_CHANNEL = os.environ.get("UMU_WATCHER_CHANNEL", "stable")


def zip_upload_stable(path: Path, checks: int = 3, interval: float = 2.0) -> bool:
    """True se o tamanho do arquivo não mudou entre checks (upload Samba acabou)."""
    try:
        sizes = []
        for i in range(checks):
            sizes.append(path.stat().st_size)
            if i + 1 < checks:
                time.sleep(interval)
        return len(set(sizes)) == 1 and sizes[0] > 0
    except OSError:
        return False


def rebuild_profile(paths: publisher.Paths, profile_name: str, rebuilder=None) -> None:
    profile_dir = paths.staging / profile_name
    if not profile_dir.is_dir():
        return
    pack_zip = publisher.find_pack_zip(profile_dir)
    if pack_zip is not None and not zip_upload_stable(pack_zip):
        log.info("[%s] %s ainda está sendo copiado, reagendando", profile_name, pack_zip.name)
        if rebuilder is not None:
            rebuilder.schedule(profile_name)
        return
    try:
        meta = publisher.publish_staging(paths, profile_name, channel=WATCHER_CHANNEL)
    except publisher.PublishError as e:
        log.warning("[%s] %s — reagendando", profile_name, e)
        if rebuilder is not None:
            rebuilder.schedule(profile_name)
        return
    if meta:
        log.info("[%s] publicado no canal %s: release %s", profile_name, WATCHER_CHANNEL, meta["id"])


class DebouncedRebuilder:
    """Um poller único olhando "tempo desde o último evento" e "tempo desde o
    primeiro", em vez de um threading.Timer por evento. Com centenas de
    eventos por segundo (cópia grande via Samba, ou o watchdog reemitindo
    tudo após overflow do inotify), cancelar/recriar Timer pode nunca
    convergir — livelock visto em produção."""

    def __init__(self, paths, delay: float, max_delay: float = 90.0, poll_interval: float = 2.0):
        self.paths = paths
        self.delay = delay
        self.max_delay = max_delay
        self.poll_interval = poll_interval
        self._last_event = {}
        self._first_event = {}
        self._event_count = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def schedule(self, profile_name: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._last_event[profile_name] = now
            self._first_event.setdefault(profile_name, now)
            self._event_count[profile_name] = self._event_count.get(profile_name, 0) + 1
        self._wake.set()

    def _loop(self) -> None:
        while True:
            self._wake.wait(self.poll_interval)
            self._wake.clear()
            now = time.monotonic()
            to_fire = []
            with self._lock:
                for name, last in list(self._last_event.items()):
                    first = self._first_event[name]
                    if now - last >= self.delay or now - first >= self.max_delay:
                        to_fire.append((name, self._event_count.pop(name, 0)))
                        self._last_event.pop(name, None)
                        self._first_event.pop(name, None)
            for name, count in to_fire:
                log.info("[%s] %d evento(s) de mudança, verificando...", name, count)
                try:
                    rebuild_profile(self.paths, name, rebuilder=self)
                except Exception:
                    log.exception("[%s] falha ao publicar", name)


class ProfileHandler(FileSystemEventHandler):
    def __init__(self, paths, rebuilder: DebouncedRebuilder):
        self.paths = paths
        self.rebuilder = rebuilder

    def on_any_event(self, event):
        try:
            rel = Path(event.src_path).relative_to(self.paths.staging)
        except ValueError:
            return
        if not rel.parts or not publisher.is_real_profile_name(rel.parts[0]):
            return
        # Os próprios marcadores .pack-zip-*.md5 não devem redisparar.
        if Path(event.src_path).name.startswith(".pack-zip-"):
            return
        if event.is_directory and len(rel.parts) > 2:
            return
        self.rebuilder.schedule(rel.parts[0])


def main():
    paths = publisher.Paths()
    paths.staging.mkdir(parents=True, exist_ok=True)
    publisher.init(paths)

    rebuilder = DebouncedRebuilder(paths, DEBOUNCE_SECONDS)
    observer = Observer()
    observer.schedule(ProfileHandler(paths, rebuilder), str(paths.staging), recursive=True)
    observer.start()
    log.info("Observando %s (debounce %.0fs, canal %s)", paths.staging, DEBOUNCE_SECONDS, WATCHER_CHANNEL)

    for entry in paths.staging.iterdir():
        if entry.is_dir() and publisher.is_real_profile_name(entry.name):
            rebuilder.schedule(entry.name)

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


if __name__ == "__main__":
    main()
