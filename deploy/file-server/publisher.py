#!/usr/bin/env python3
"""Umucraft file-server — núcleo de publicação.

Tudo que muda o que os players recebem passa por aqui: o painel admin
(upload pelo navegador) e o watcher (pasta Samba, legado) só chamam as
funções deste módulo.

Modelo de dados
---------------

O `manifest.json` deixou de ser um arquivo editado à mão: ele é **gerado**
a partir de dois arquivos de estado em `state/`:

- `state/site.json` — o que é editável no painel: serverName, description,
  tags, news e os metadados de cada perfil (host, port, ...).
- `state/channels.json` — qual release cada canal aponta, por perfil:
  `{"stable": {"Perfil": "20261219-153000"}, "beta": {...}}`.

Cada publicação vira uma **release imutável**:

- `www/objects/<sha1[:2]>/<sha1>` — cada arquivo do pack (jar, config,
  shader, ...) guardado uma vez só, pelo hash. Release nova só sobe o que
  mudou; o launcher novo baixa só o que mudou.
- `www/profiles/<Perfil>/releases/<id>/` — `files.json` (índice
  path → sha1/size), `version.json`, `mods-list.json` e os zips legados
  (`mods-<md5>.zip`, `extras-<md5>.zip`) para launchers antigos. Nada
  nessa pasta é reescrito depois de criado, então pode ter cache
  `immutable` no Cloudflare sem `?v=`.
- `state/releases/<Perfil>/<id>.json` — metadados da release (notas, data,
  origem, estatísticas, campos que ela coloca no manifest).

Rollback/promoção = trocar um ponteiro em `channels.json` e regerar os
manifests (`manifest.json` = stable, `manifest-beta.json` = beta, com
fallback pro stable em perfis sem release beta própria).

Concorrência: watcher e painel são processos separados. Toda operação que
escreve estado pega `state/publish.lock` (flock) antes.
"""
from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from typing import Iterable, Optional

log = logging.getLogger("umucraft-publisher")

FORMAT_VERSION = 1

# Campos do version-json (formato Mojang) que o ATLauncher embute no topo do
# instance.json, já mesclados com libraries/mainClass/arguments do loader.
ATLAUNCHER_VERSION_FIELDS = (
    "id", "type", "time", "releaseTime", "minimumLauncherVersion",
    "assetIndex", "assets", "downloads", "logging", "libraries",
    "mainClass", "arguments", "complianceLevel", "javaVersion",
)

# Campos do perfil no manifest que pertencem à release ativa. Todo o resto
# (host, port, ...) é metadado do perfil e vem de site.json.
RELEASE_FIELDS = (
    "releaseId",
    "minecraftVersion", "loader", "loaderVersion", "javaMajor",
    "versionJsonUrl", "versionJsonMd5",
    "modsListUrl", "modsListMd5",
    "modsVersion", "modsZipUrl", "modsZipMd5",
    "extrasVersion", "extrasZipUrl", "extrasZipMd5",
    "filesIndexUrl", "filesIndexSha1", "objectsBaseUrl",
)
LOADER_FIELDS = ("minecraftVersion", "loader", "loaderVersion", "javaMajor",
                 "versionJsonUrl", "versionJsonMd5", "modsListUrl", "modsListMd5")

# O que nunca vai pro player, nem como "extra".
EXTRAS_EXCLUDE_TOP = {"mods", "instance.json", "saves", "logs", "crash-reports", "screenshots"}
EXCLUDE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
PACK_ZIP_SKIP_TOP = {"saves", "logs", "crash-reports", "screenshots"}
PREFERRED_PACK_ZIP_NAMES = ("modpack.zip", "pack.zip", "instance.zip")

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
RELEASE_ID_RE = re.compile(r"^(legacy-)?\d{8}-\d{6}(-\d+)?$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
CHANNELS = ("stable", "beta")

CHUNK = 1024 * 1024


class PublishError(Exception):
    """Erro esperado (entrada inválida, perfil inexistente...) — a mensagem
    vai direto pra UI do painel."""


# --------------------------------------------------------------------------
# Configuração / caminhos
# --------------------------------------------------------------------------

class Paths:
    """Todos os caminhos derivados de UMU_ROOT. Uma instância por chamada
    em vez de globais de módulo, pra os testes poderem apontar pra um
    diretório temporário sem monkeypatch."""

    def __init__(self, root: Path | str | None = None, www: Path | str | None = None,
                 public_base_url: str | None = None):
        self.root = Path(root or os.environ.get("UMU_ROOT", "/srv/umucraft"))
        self.www = Path(www or os.environ.get("UMU_WWW_DIR", self.root / "www"))
        self.public_base_url = (public_base_url
                                or os.environ.get("UMU_PUBLIC_BASE_URL", "http://localhost")).rstrip("/")
        self.state = self.root / "state"
        self.uploads = self.root / "uploads"
        self.drafts = self.root / "drafts"
        self.staging = Path(os.environ.get("UMU_STAGING_DIR", self.root / "staging" / "profiles"))
        self.keep_releases = int(os.environ.get("UMU_KEEP_RELEASES", "10"))
        self.legacy_zips = os.environ.get("UMU_LEGACY_ZIPS", "1") != "0"

    # estado
    @property
    def site_json(self) -> Path: return self.state / "site.json"
    @property
    def channels_json(self) -> Path: return self.state / "channels.json"
    @property
    def lock_file(self) -> Path: return self.state / "publish.lock"
    def release_meta_dir(self, profile: str) -> Path: return self.state / "releases" / profile
    def release_meta(self, profile: str, rid: str) -> Path: return self.release_meta_dir(profile) / f"{rid}.json"

    # público
    @property
    def objects(self) -> Path: return self.www / "objects"
    def object_path(self, sha1: str) -> Path: return self.objects / sha1[:2] / sha1
    def manifest(self, channel: str) -> Path:
        return self.www / ("manifest.json" if channel == "stable" else f"manifest-{channel}.json")
    def release_dir(self, profile: str, rid: str) -> Path: return self.www / "profiles" / profile / "releases" / rid

    def url(self, *parts: str) -> str:
        return self.public_base_url + "/" + "/".join(urllib.parse.quote(p) for p in parts)

    def ensure(self) -> None:
        for d in (self.state, self.uploads, self.drafts, self.objects, self.www / "profiles", self.www / "maps"):
            d.mkdir(parents=True, exist_ok=True)


@contextlib.contextmanager
def publish_lock(paths: Paths):
    paths.state.mkdir(parents=True, exist_ok=True)
    with open(paths.lock_file, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# --------------------------------------------------------------------------
# Utilitários de arquivo
# --------------------------------------------------------------------------

def validate_profile_name(name: str) -> str:
    name = (name or "").strip()
    if not PROFILE_NAME_RE.match(name) or "TMPNAME" in name:
        raise PublishError(
            "Nome de perfil inválido: use letras, números, espaço, '_', '-' ou '.' (até 64), sem começar com ponto.")
    return name


def is_real_profile_name(name: str) -> bool:
    """Ignora lixo do SMB/Windows (ex: .::TMPNAME:...) e arquivos ocultos."""
    try:
        validate_profile_name(name)
        return True
    except PublishError:
        return False


def validate_release_id(rid: str) -> str:
    if not RELEASE_ID_RE.match(rid or ""):
        raise PublishError(f"Release inválida: {rid!r}")
    return rid


def hash_file(path: Path, algo: str = "sha1") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _tmp_beside(dest: Path, suffix: str = ".tmp") -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".umu-", suffix=suffix, dir=str(dest.parent))
    os.close(fd)
    return Path(name)


def _publish_tmp(tmp: Path, dest: Path) -> None:
    # mkstemp cria 0600 — o nginx (www-data) devolveria 403. Ver CLAUDE.md.
    os.chmod(tmp, 0o644)
    tmp.replace(dest)


def write_bytes_atomic(dest: Path, data: bytes) -> None:
    tmp = _tmp_beside(dest)
    try:
        tmp.write_bytes(data)
        _publish_tmp(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_json_atomic(dest: Path, obj) -> bytes:
    data = json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8")
    write_bytes_atomic(dest, data)
    return data


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return copy.deepcopy(default)


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def new_release_id(paths: Paths, profile: str, prefix: str = "") -> str:
    base = prefix + utc_now().strftime("%Y%m%d-%H%M%S")
    rid, n = base, 1
    while paths.release_meta(profile, rid).exists() or paths.release_dir(profile, rid).exists():
        n += 1
        rid = f"{base}-{n}"
    return rid


# --------------------------------------------------------------------------
# Pack zip (upload único) -> árvore de arquivos
# --------------------------------------------------------------------------

def find_pack_zip(profile_dir: Path) -> Optional[Path]:
    """Maior prioridade pros nomes típicos; senão o *.zip mais recente."""
    zips = [p for p in profile_dir.glob("*.zip") if p.is_file() and p.stat().st_size > 0]
    if not zips:
        return None
    preferred = [p for p in zips if p.name.lower() in PREFERRED_PACK_ZIP_NAMES]
    return max(preferred or zips, key=lambda p: p.stat().st_mtime)


def detect_zip_root_prefix(names: list[str]) -> str:
    """Se o zip tem uma pasta wrapper única (export do ATLauncher), devolve
    'Pasta/' pra remover; senão string vazia (membros já na raiz)."""
    tops = set()
    has_interesting_under = False
    for raw in names:
        name = raw.replace("\\", "/")
        if not name or name.endswith("/"):
            continue
        parts = name.split("/")
        if len(parts) == 1 and parts[0] == "instance.json":
            return ""
        if len(parts) == 2 and parts[0] == "mods":
            return ""
        if len(parts) >= 2 and parts[1] in ("mods", "instance.json", "config", "shaderpacks", "resourcepacks"):
            has_interesting_under = True
        tops.add(parts[0])
    if len(tops) == 1 and has_interesting_under:
        return next(iter(tops)) + "/"
    return ""


def safe_relpath(raw: str) -> Optional[str]:
    """Normaliza um caminho vindo de zip/índice. None se for absoluto, tiver
    '..', drive do Windows, ou for vazio — nunca extrair isso."""
    norm = raw.replace("\\", "/")
    if norm.startswith("/"):
        return None
    rel = norm.rstrip("/")
    if not rel:
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts) or ":" in parts[0]:
        return None
    return "/".join(parts)


def extract_pack_zip(zip_path: Path, dest_dir: Path) -> int:
    """Extrai o zip do pack em dest_dir, tirando a pasta wrapper e pulando
    saves/logs/screenshots. Devolve quantos arquivos foram extraídos.
    Lança PublishError se o zip for inválido."""
    if not zipfile.is_zipfile(zip_path):
        raise PublishError(f"{zip_path.name} não é um zip válido (upload incompleto?)")
    extracted = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            prefix = detect_zip_root_prefix(zf.namelist())
            for info in zf.infolist():
                if info.is_dir():
                    continue
                raw = info.filename.replace("\\", "/")
                if prefix and raw.startswith(prefix):
                    raw = raw[len(prefix):]
                rel = safe_relpath(raw)
                if rel is None:
                    continue
                parts = rel.split("/")
                if parts[0] in PACK_ZIP_SKIP_TOP or parts[-1] in EXCLUDE_NAMES:
                    continue
                dest = dest_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out, CHUNK)
                extracted += 1
    except zipfile.BadZipFile as e:
        raise PublishError(f"{zip_path.name} corrompido: {e}") from e
    if extracted == 0:
        raise PublishError(f"{zip_path.name} não tem nenhum arquivo aproveitável")
    return extracted


# --------------------------------------------------------------------------
# Análise de uma árvore (pasta do pack) -> índice + info do loader
# --------------------------------------------------------------------------

def iter_pack_files(tree: Path) -> Iterable[tuple[Path, str, str]]:
    """(caminho absoluto, caminho relativo posix, kind) de tudo que vai pro
    player. mods/*.jar viram 'mod'; o resto (config/, shaderpacks/,
    options.txt...) vira 'extra'. *.zip na raiz (o pack fonte) e
    marcadores internos ficam de fora."""
    mods_dir = tree / "mods"
    if mods_dir.is_dir():
        for jar in sorted(mods_dir.glob("*.jar")):
            if jar.is_file():
                yield jar, f"mods/{jar.name}", "mod"
    for path in sorted(tree.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(tree)
        parts = rel.parts
        if parts[0] in EXTRAS_EXCLUDE_TOP or path.name in EXCLUDE_NAMES:
            continue
        if len(parts) == 1 and (path.suffix.lower() == ".zip" or path.name.startswith(".pack-zip-")):
            continue
        if any(p.startswith(".umu-") for p in parts):
            continue
        yield path, rel.as_posix(), "extra"


def build_mods_list(mods: list) -> list:
    """Lista enxuta, pronta pra UI, a partir de launcher.mods do ATLauncher."""
    result = []
    for mod in mods:
        if mod.get("disabled"):
            continue
        cf = mod.get("curseForgeProject") or {}
        modrinth = mod.get("modrinthProject") or {}
        icon_url = (cf.get("logo") or {}).get("thumbnailUrl") or modrinth.get("icon_url") or ""
        authors = [a.get("name") for a in cf.get("authors", []) if a.get("name")]
        result.append({
            "name": mod.get("name") or mod.get("file") or "?",
            "version": mod.get("version") or "",
            "file": mod.get("file") or "",
            "description": mod.get("description") or cf.get("summary") or "",
            "iconUrl": icon_url,
            "authors": authors,
        })
    result.sort(key=lambda m: m["name"].lower())
    return result


def parse_instance_json(path: Path) -> dict:
    """Lê o instance.json do ATLauncher. Devolve {} se não existir; lança
    PublishError se existir mas não for um export válido."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise PublishError(f"instance.json inválido: {e}") from e
    launcher = data.get("launcher")
    mc_version = data.get("id")
    if not launcher or not mc_version:
        raise PublishError("instance.json não parece ser um export do ATLauncher (sem 'launcher'/'id')")

    # vanillaInstance do ATLauncher não é confiável; loaderVersion.type é.
    loader_info = launcher.get("loaderVersion") or {}
    loader_type = loader_info.get("type")
    loader = loader_type.lower() if loader_type else "vanilla"
    return {
        "minecraftVersion": mc_version,
        "loader": loader,
        "loaderVersion": loader_info.get("version") if loader != "vanilla" else None,
        "javaMajor": (data.get("javaVersion") or {}).get("majorVersion"),
        "versionJson": {k: data[k] for k in ATLAUNCHER_VERSION_FIELDS if k in data},
        "modsList": build_mods_list(launcher.get("mods") or []),
    }


def analyze_tree(tree: Path) -> dict:
    """Hash de tudo + parse do instance.json. É a parte cara (lê o pack
    inteiro uma vez); o resultado alimenta o diff da prévia e o build."""
    files = []
    for path, rel, kind in iter_pack_files(tree):
        files.append({"path": rel, "sha1": hash_file(path), "size": path.stat().st_size, "kind": kind})
    instance = parse_instance_json(tree / "instance.json")
    return {"files": files, "instance": instance}


def fingerprint(analysis: dict) -> str:
    """Identidade do conteúdo: mesmo pack => mesmo fingerprint, mesmo que
    o zip tenha sido recompactado. Usado pra não criar release duplicada."""
    h = hashlib.sha1()
    for f in sorted(analysis["files"], key=lambda f: f["path"]):
        h.update(f"{f['path']}\0{f['sha1']}\n".encode())
    inst = analysis.get("instance") or {}
    if inst:
        h.update(json.dumps(inst.get("versionJson"), sort_keys=True).encode())
        h.update(json.dumps(inst.get("modsList"), sort_keys=True).encode())
    return h.hexdigest()


# --------------------------------------------------------------------------
# Estado: site.json / channels.json / releases
# --------------------------------------------------------------------------

def load_site(paths: Paths) -> dict:
    site = read_json(paths.site_json, None)
    if site is None:
        site = {"serverName": "UmuCraft", "description": "", "tags": [], "news": [], "profiles": {}}
    site.setdefault("profiles", {})
    site.setdefault("news", [])
    site.setdefault("tags", [])
    return site


def save_site(paths: Paths, site: dict) -> None:
    write_json_atomic(paths.site_json, site)


def load_channels(paths: Paths) -> dict:
    ch = read_json(paths.channels_json, {}) or {}
    for c in CHANNELS:
        ch.setdefault(c, {})
    return ch


def save_channels(paths: Paths, channels: dict) -> None:
    write_json_atomic(paths.channels_json, channels)


def load_release(paths: Paths, profile: str, rid: str) -> Optional[dict]:
    return read_json(paths.release_meta(profile, validate_release_id(rid)), None)


def list_releases(paths: Paths, profile: str) -> list[dict]:
    d = paths.release_meta_dir(profile)
    if not d.is_dir():
        return []
    out = []
    for p in d.glob("*.json"):
        meta = read_json(p, None)
        if meta:
            out.append(meta)
    out.sort(key=lambda r: r.get("createdAt", ""), reverse=True)
    return out


def load_files_index(paths: Paths, profile: str, rid: str) -> Optional[dict]:
    return read_json(paths.release_dir(profile, rid) / "files.json", None)


def active_release_id(paths: Paths, profile: str, channel: str = "stable") -> Optional[str]:
    ch = load_channels(paths)
    return ch.get(channel, {}).get(profile) or (ch["stable"].get(profile) if channel != "stable" else None)


# --------------------------------------------------------------------------
# Migração: manifest.json antigo (editado à mão + watcher legado) -> estado
# --------------------------------------------------------------------------

def migrate_legacy_manifest(paths: Paths) -> bool:
    """Primeira execução com o publisher: importa o manifest.json existente.

    Metadados (news, serverName, host/port...) vão pra site.json; o que a
    release legada publicava (mods.zip em profiles/<P>/mods.zip, etc) vira
    uma release `legacy-...` só com metadados, sem files.json — o launcher
    novo cai no sync por zip nesse caso. Assim nada muda pro player até a
    primeira publicação nova, e dá pra voltar pra ela num rollback."""
    if paths.site_json.exists():
        return False
    manifest = read_json(paths.manifest("stable"), None) or {"profiles": {}}
    site = {k: v for k, v in manifest.items() if k != "profiles"}
    site.setdefault("serverName", "UmuCraft")
    site.setdefault("news", [])
    site.setdefault("tags", [])
    site["profiles"] = {}
    channels = {c: {} for c in CHANNELS}
    for name, prof in (manifest.get("profiles") or {}).items():
        if not is_real_profile_name(name):
            continue
        site["profiles"][name] = {k: v for k, v in prof.items() if k not in RELEASE_FIELDS}
        fields = {k: prof[k] for k in RELEASE_FIELDS if k in prof}
        if fields.get("modsZipUrl") or fields.get("versionJsonUrl") or fields.get("extrasZipUrl"):
            rid = new_release_id(paths, name, prefix="legacy-")
            fields["releaseId"] = rid
            meta = {
                "id": rid, "profile": name, "createdAt": utc_now().isoformat(),
                "source": "migração do manifest.json antigo", "notes": "Estado publicado antes do painel de releases.",
                "legacy": True, "fingerprint": None,
                "stats": {"mods": None, "extras": None, "bytes": None},
                "fields": fields,
            }
            paths.release_meta_dir(name).mkdir(parents=True, exist_ok=True)
            write_json_atomic(paths.release_meta(name, rid), meta)
            channels["stable"][name] = rid
    save_site(paths, site)
    save_channels(paths, channels)
    log.info("Estado inicial importado do manifest.json existente (%d perfil(is)).", len(site["profiles"]))
    return True


# --------------------------------------------------------------------------
# Render dos manifests
# --------------------------------------------------------------------------

def build_manifest(paths: Paths, channel: str, site: dict, channels: dict) -> dict:
    manifest = {k: copy.deepcopy(v) for k, v in site.items() if k != "profiles"}
    manifest["channel"] = channel
    manifest["generatedAt"] = utc_now().isoformat()
    profiles = {}
    for name, meta in site.get("profiles", {}).items():
        entry = {k: v for k, v in meta.items() if k not in RELEASE_FIELDS}
        rid = channels.get(channel, {}).get(name) or channels["stable"].get(name)
        if rid:
            rel = load_release(paths, name, rid)
            if rel:
                entry.update(rel.get("fields", {}))
                if channel != "stable" and rid != channels["stable"].get(name):
                    entry["channel"] = channel
        profiles[name] = entry
    manifest["profiles"] = profiles
    return manifest


def render_manifests(paths: Paths) -> None:
    """Regera manifest.json (stable) e manifest-beta.json. Chamar com o lock."""
    site = load_site(paths)
    channels = load_channels(paths)
    for channel in CHANNELS:
        write_json_atomic(paths.manifest(channel), build_manifest(paths, channel, site, channels))


# --------------------------------------------------------------------------
# Build de release
# --------------------------------------------------------------------------

def store_object(paths: Paths, src: Path, sha1: str) -> bool:
    """Copia src pra objects/ se ainda não existir. True se gravou."""
    dest = paths.object_path(sha1)
    if dest.exists():
        return False
    tmp = _tmp_beside(dest)
    try:
        shutil.copyfile(src, tmp)
        if hash_file(tmp) != sha1:
            # Arquivo mudou entre o hash e a cópia (alguém mexendo na pasta
            # Samba no meio do build). Melhor falhar do que publicar lixo.
            raise PublishError(f"{src.name} mudou durante a publicação, tente de novo")
        _publish_tmp(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return True


def _write_zip(dest_dir: Path, stem: str, members: list[tuple[str, Path]]) -> tuple[str, str]:
    """Zip determinístico o bastante (ordem fixa). Devolve (nome final, md5)."""
    tmp = _tmp_beside(dest_dir / f"{stem}.zip", ".zip")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for arcname, path in sorted(members):
                zf.write(path, arcname=arcname)
        md5 = hash_file(tmp, "md5")
        final = dest_dir / f"{stem}-{md5}.zip"
        _publish_tmp(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return final.name, md5


def build_legacy_zips(paths: Paths, profile: str, rid: str, files: list[dict]) -> dict:
    """mods.zip/extras.zip pros launchers que ainda não entendem files.json.
    Montados a partir de objects/, então dá pra regerar de qualquer release."""
    rdir = paths.release_dir(profile, rid)
    fields = {}
    mods = [(f["path"].split("/", 1)[1], paths.object_path(f["sha1"])) for f in files if f["kind"] == "mod"]
    extras = [(f["path"], paths.object_path(f["sha1"])) for f in files if f["kind"] == "extra"]
    if mods:
        name, md5 = _write_zip(rdir, "mods", mods)
        fields.update(modsVersion=md5, modsZipMd5=md5, modsZipUrl=paths.url("profiles", profile, "releases", rid, name))
    if extras:
        name, md5 = _write_zip(rdir, "extras", extras)
        fields.update(extrasVersion=md5, extrasZipMd5=md5,
                      extrasZipUrl=paths.url("profiles", profile, "releases", rid, name))
    return fields


def create_release(paths: Paths, profile: str, tree: Path, *, notes: str = "", source: str = "",
                   analysis: Optional[dict] = None, inherit_from: Optional[str] = None) -> dict:
    """Publica a árvore `tree` como release nova de `profile` (sem ativar em
    canal nenhum). Chamar com o lock. Devolve o metadado da release."""
    profile = validate_profile_name(profile)
    analysis = analysis or analyze_tree(tree)
    if not analysis["files"] and not analysis["instance"]:
        raise PublishError("O pack está vazio: nenhum mod, extra ou instance.json encontrado")

    rid = new_release_id(paths, profile)
    rdir = paths.release_dir(profile, rid)
    rdir.mkdir(parents=True, exist_ok=True)
    try:
        new_objects = 0
        for f in analysis["files"]:
            new_objects += store_object(paths, tree / f["path"], f["sha1"])

        fields: dict = {"releaseId": rid}
        index = {"formatVersion": FORMAT_VERSION, "profile": profile, "releaseId": rid,
                 "files": sorted(analysis["files"], key=lambda f: f["path"])}
        index_bytes = write_json_atomic(rdir / "files.json", index)
        fields.update(
            filesIndexUrl=paths.url("profiles", profile, "releases", rid, "files.json"),
            filesIndexSha1=hashlib.sha1(index_bytes).hexdigest(),
            objectsBaseUrl=paths.public_base_url + "/objects",
        )

        inst = analysis["instance"]
        if inst:
            vj = write_json_atomic(rdir / "version.json", inst["versionJson"])
            ml = write_json_atomic(rdir / "mods-list.json", inst["modsList"])
            fields.update(
                minecraftVersion=inst["minecraftVersion"], loader=inst["loader"],
                loaderVersion=inst["loaderVersion"],
                versionJsonUrl=paths.url("profiles", profile, "releases", rid, "version.json"),
                versionJsonMd5=hashlib.md5(vj).hexdigest(),
                modsListUrl=paths.url("profiles", profile, "releases", rid, "mods-list.json"),
                modsListMd5=hashlib.md5(ml).hexdigest(),
            )
            if inst.get("javaMajor"):
                fields["javaMajor"] = inst["javaMajor"]
        elif inherit_from:
            # Pack sem instance.json (ex: só trocou mods): mantém MC/loader
            # da release de referência, igual o watcher antigo fazia.
            base = load_release(paths, profile, inherit_from)
            if base:
                fields.update({k: v for k, v in base.get("fields", {}).items() if k in LOADER_FIELDS})

        if paths.legacy_zips:
            fields.update(build_legacy_zips(paths, profile, rid, analysis["files"]))

        n_mods = sum(1 for f in analysis["files"] if f["kind"] == "mod")
        meta = {
            "id": rid, "profile": profile, "createdAt": utc_now().isoformat(),
            "source": source, "notes": notes, "legacy": False,
            "fingerprint": fingerprint(analysis),
            "stats": {"mods": n_mods, "extras": len(analysis["files"]) - n_mods,
                      "bytes": sum(f["size"] for f in analysis["files"]), "newObjects": new_objects},
            "fields": fields,
        }
        paths.release_meta_dir(profile).mkdir(parents=True, exist_ok=True)
        write_json_atomic(paths.release_meta(profile, rid), meta)
    except BaseException:
        shutil.rmtree(rdir, ignore_errors=True)
        raise
    log.info("[%s] release %s criada (%d mods, %d extras, %d objeto(s) novo(s))",
             profile, rid, meta["stats"]["mods"], meta["stats"]["extras"], new_objects)
    return meta


def activate(paths: Paths, profile: str, rid: Optional[str], channel: str) -> None:
    """Aponta `channel` de `profile` pra release `rid` (None limpa o beta,
    que volta a seguir o stable) e regera os manifests. Chamar com o lock."""
    if channel not in CHANNELS:
        raise PublishError(f"Canal inválido: {channel}")
    channels = load_channels(paths)
    if rid is None:
        if channel == "stable":
            raise PublishError("O canal estável sempre precisa de uma release")
        channels[channel].pop(profile, None)
    else:
        meta = load_release(paths, profile, rid)
        if not meta:
            raise PublishError(f"Release {rid} não existe pro perfil {profile}")
        ensure_legacy_zips(paths, profile, meta)
        channels[channel][profile] = rid
    site = load_site(paths)
    site["profiles"].setdefault(profile, {})
    save_site(paths, site)
    save_channels(paths, channels)
    render_manifests(paths)
    log.info("[%s] canal %s -> %s", profile, channel, rid or "(segue o estável)")


def ensure_legacy_zips(paths: Paths, profile: str, meta: dict) -> None:
    """O GC apaga os zips legados de release que não está em canal nenhum
    (são a maior parte do disco e dá pra remontar dos objects). Ao reativar
    uma release antiga, remonta aqui."""
    if meta.get("legacy") or not paths.legacy_zips:
        return
    index = load_files_index(paths, profile, meta["id"])
    if not index or not index.get("files"):
        return
    fields = meta.get("fields", {})
    rdir = paths.release_dir(profile, meta["id"])
    kinds = {f["kind"] for f in index["files"]}
    complete = True
    for key, kind in (("modsZipUrl", "mod"), ("extrasZipUrl", "extra")):
        if kind not in kinds:
            continue
        url = fields.get(key)
        if not url or not (rdir / urllib.parse.unquote(url.rsplit("/", 1)[-1])).exists():
            complete = False
    if complete:
        return
    for key in ("modsVersion", "modsZipMd5", "modsZipUrl", "extrasVersion", "extrasZipMd5", "extrasZipUrl"):
        fields.pop(key, None)
    fields.update(build_legacy_zips(paths, profile, meta["id"], index["files"]))
    meta["fields"] = fields
    write_json_atomic(paths.release_meta(profile, meta["id"]), meta)
    log.info("[%s] zips legados da release %s remontados", profile, meta["id"])


# --------------------------------------------------------------------------
# Diff (prévia antes de publicar)
# --------------------------------------------------------------------------

def _release_mods_list(paths: Paths, profile: str, meta: Optional[dict]) -> Optional[list]:
    if not meta:
        return None
    if meta.get("legacy"):
        # Release legada: mods-list.json ficava em profiles/<P>/mods-list.json.
        url = meta.get("fields", {}).get("modsListUrl")
        if not url:
            return None
        local = paths.www / urllib.parse.unquote(urllib.parse.urlparse(url).path.lstrip("/"))
        return read_json(local, None)
    return read_json(paths.release_dir(profile, meta["id"]) / "mods-list.json", None)


def diff_against(paths: Paths, profile: str, analysis: dict, base_rid: Optional[str]) -> dict:
    """Resumo pro admin: mods adicionados/removidos/atualizados, extras
    alterados, mudança de MC/loader, bytes que um player vai baixar."""
    base = load_release(paths, profile, base_rid) if base_rid else None
    base_index = load_files_index(paths, profile, base_rid) if base and not base.get("legacy") else None
    new_files = {f["path"]: f for f in analysis["files"]}

    result = {"base": base_rid, "baseComparable": base_index is not None,
              "added": [], "removed": [], "updated": [],
              "extrasAdded": 0, "extrasRemoved": 0, "extrasChanged": 0,
              "downloadBytes": 0, "totalBytes": sum(f["size"] for f in analysis["files"]),
              "loaderChange": None}

    if base_index is not None:
        old_files = {f["path"]: f for f in base_index["files"]}
        known = {f["sha1"] for f in base_index["files"]}
        result["downloadBytes"] = sum(f["size"] for f in analysis["files"] if f["sha1"] not in known)
        for path, f in new_files.items():
            o = old_files.get(path)
            if f["kind"] == "extra":
                if not o:
                    result["extrasAdded"] += 1
                elif o["sha1"] != f["sha1"]:
                    result["extrasChanged"] += 1
        result["extrasRemoved"] = sum(1 for p, o in old_files.items() if o["kind"] == "extra" and p not in new_files)
        old_mods = {p for p, o in old_files.items() if o["kind"] == "mod"}
        cur_mods = {p for p, f in new_files.items() if f["kind"] == "mod"}
        changed_same_name = {p for p in old_mods & cur_mods if old_files[p]["sha1"] != new_files[p]["sha1"]}
        added, removed = cur_mods - old_mods, old_mods - cur_mods
    else:
        result["downloadBytes"] = result["totalBytes"]
        changed_same_name, added, removed = set(), {p for p, f in new_files.items() if f["kind"] == "mod"}, set()

    # Arquivo de mod costuma ter a versão no nome: "create-0.5.jar" ->
    # "create-0.6.jar" é remoção + adição por path. Com o mods-list do
    # ATLauncher (nome do mod -> arquivo) dá pra mostrar como atualização.
    new_list = (analysis.get("instance") or {}).get("modsList")
    old_list = _release_mods_list(paths, profile, base)
    file_to_name_new = {m["file"]: m for m in new_list or [] if m.get("file")}
    file_to_name_old = {m["file"]: m for m in old_list or [] if m.get("file")}

    if base_index is None and old_list is not None:
        # Base legada: sem índice, mas com lista de mods — diff por nome.
        old_files_by_name = {m["name"]: m for m in old_list}
        new_by_name = {m["name"]: m for m in new_list or []}
        added = {f"mods/{m['file']}" for n, m in new_by_name.items() if n not in old_files_by_name}
        removed = {f"mods/{m['file']}" for n, m in old_files_by_name.items() if n not in new_by_name}
        for n in set(new_by_name) & set(old_files_by_name):
            if new_by_name[n]["file"] != old_files_by_name[n]["file"]:
                result["updated"].append({"name": n, "from": old_files_by_name[n].get("version") or old_files_by_name[n]["file"],
                                          "to": new_by_name[n].get("version") or new_by_name[n]["file"]})
        result["baseComparable"] = True

    def label(path, mapping):
        fname = path.split("/", 1)[-1]
        m = mapping.get(fname)
        return m["name"] if m else fname

    added_by_name = {label(p, file_to_name_new): p for p in added}
    removed_by_name = {label(p, file_to_name_old): p for p in removed}
    for name in sorted(set(added_by_name) & set(removed_by_name)):
        if not new_list or not old_list:
            break
        a, r = added_by_name.pop(name), removed_by_name.pop(name)
        result["updated"].append({"name": name,
                                  "from": (file_to_name_old.get(r.split('/', 1)[1]) or {}).get("version") or r.split("/", 1)[1],
                                  "to": (file_to_name_new.get(a.split('/', 1)[1]) or {}).get("version") or a.split("/", 1)[1]})
    for p in sorted(changed_same_name):
        result["updated"].append({"name": label(p, file_to_name_new), "from": "(mesmo arquivo)", "to": "(conteúdo novo)"})
    result["added"] = sorted(added_by_name)
    result["removed"] = sorted(removed_by_name)
    result["updated"].sort(key=lambda u: u["name"].lower())

    inst = analysis.get("instance") or {}
    if inst and base:
        bf = base.get("fields", {})
        old = (bf.get("minecraftVersion"), bf.get("loader"), bf.get("loaderVersion"))
        new = (inst["minecraftVersion"], inst["loader"], inst["loaderVersion"])
        if old != new:
            result["loaderChange"] = {"from": " ".join(str(x) for x in old if x), "to": " ".join(str(x) for x in new if x)}
    return result


# --------------------------------------------------------------------------
# GC
# --------------------------------------------------------------------------

def gc(paths: Paths) -> dict:
    """Mantém as últimas N releases por perfil (+ qualquer uma apontada por
    um canal), apaga os zips legados de quem não está em canal nenhum e os
    objects que nenhuma release restante referencia. Chamar com o lock."""
    channels = load_channels(paths)
    pinned = {(p, rid) for ch in channels.values() for p, rid in ch.items()}
    removed_releases = removed_objects = removed_zips = 0
    freed = 0
    referenced: set[str] = set()

    meta_root = paths.state / "releases"
    profiles = [d.name for d in meta_root.iterdir() if d.is_dir()] if meta_root.is_dir() else []
    for profile in profiles:
        releases = list_releases(paths, profile)
        keep = set(r["id"] for r in releases[: paths.keep_releases]) | {rid for p, rid in pinned if p == profile}
        for r in releases:
            rdir = paths.release_dir(profile, r["id"])
            if r["id"] not in keep:
                if rdir.exists():
                    freed += sum(f.stat().st_size for f in rdir.rglob("*") if f.is_file())
                    shutil.rmtree(rdir, ignore_errors=True)
                paths.release_meta(profile, r["id"]).unlink(missing_ok=True)
                removed_releases += 1
                continue
            index = load_files_index(paths, profile, r["id"])
            if index:
                referenced.update(f["sha1"] for f in index["files"])
            if (profile, r["id"]) not in pinned and not r.get("legacy") and rdir.is_dir():
                for z in rdir.glob("*.zip"):
                    freed += z.stat().st_size
                    z.unlink()
                    removed_zips += 1

    if paths.objects.is_dir():
        for obj in paths.objects.glob("*/*"):
            if obj.name.startswith(".umu-"):
                continue  # temporário de um build em andamento
            if SHA1_RE.match(obj.name) and obj.name not in referenced:
                freed += obj.stat().st_size
                obj.unlink()
                removed_objects += 1

    log.info("GC: %d release(s), %d zip(s) legado(s), %d object(s) removidos (%.1f MB)",
             removed_releases, removed_zips, removed_objects, freed / 1e6)
    return {"releases": removed_releases, "zips": removed_zips, "objects": removed_objects, "freedBytes": freed}


# --------------------------------------------------------------------------
# Operações de alto nível
# --------------------------------------------------------------------------

def init(paths: Paths) -> None:
    """Idempotente: cria pastas, migra o manifest antigo e regera os
    manifests. Chamado no start do watcher e do painel."""
    paths.ensure()
    with publish_lock(paths):
        migrate_legacy_manifest(paths)
        render_manifests(paths)


def publish_tree(paths: Paths, profile: str, tree: Path, *, channel: str, notes: str = "",
                 source: str = "", analysis: Optional[dict] = None, skip_if_unchanged: bool = True) -> Optional[dict]:
    """Cria uma release a partir de `tree` e ativa em `channel`.

    Se o conteúdo for idêntico ao que o canal já serve, não cria nada e
    devolve None (o watcher depende disso: ele dispara a cada evento de
    arquivo e a esmagadora maioria não muda nada)."""
    profile = validate_profile_name(profile)
    analysis = analysis or analyze_tree(tree)
    with publish_lock(paths):
        current = active_release_id(paths, profile, channel)
        if skip_if_unchanged and current:
            cur_meta = load_release(paths, profile, current)
            if cur_meta and cur_meta.get("fingerprint") == fingerprint(analysis):
                log.info("[%s] conteúdo idêntico à release %s do canal %s, nada a publicar", profile, current, channel)
                return None
        meta = create_release(paths, profile, tree, notes=notes, source=source,
                              analysis=analysis, inherit_from=active_release_id(paths, profile, "stable"))
        activate(paths, profile, meta["id"], channel)
        gc(paths)
    return meta


# --------------------------------------------------------------------------
# Rascunhos (upload pelo painel -> prévia -> publicar)
# --------------------------------------------------------------------------

DRAFT_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{6}$")


def _draft_dir(paths: Paths, profile: str, did: str) -> Path:
    if not DRAFT_ID_RE.match(did or ""):
        raise PublishError(f"Rascunho inválido: {did!r}")
    return paths.drafts / validate_profile_name(profile) / did


def create_draft(paths: Paths, profile: str, zip_path: Path, *, original_name: str = "") -> dict:
    """Extrai o zip enviado, analisa e calcula o diff contra o que cada
    canal serve hoje. Não publica nada: só deixa pronto pra prévia."""
    profile = validate_profile_name(profile)
    did = utc_now().strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
    ddir = _draft_dir(paths, profile, did)
    tree = ddir / "tree"
    tree.mkdir(parents=True)
    try:
        n = extract_pack_zip(zip_path, tree)
        analysis = analyze_tree(tree)
        if not analysis["files"] and not analysis["instance"]:
            raise PublishError("O zip não tem mods/, instance.json nem extras reconhecíveis")
        draft = {
            "id": did, "profile": profile, "createdAt": utc_now().isoformat(),
            "originalName": original_name or zip_path.name, "extracted": n,
            "fingerprint": fingerprint(analysis),
            "instance": {k: v for k, v in (analysis["instance"] or {}).items() if k not in ("versionJson", "modsList")},
            "diff": {c: diff_against(paths, profile, analysis, active_release_id(paths, profile, c)) for c in CHANNELS},
            "sameAs": {c: _same_as_active(paths, profile, c, analysis) for c in CHANNELS},
        }
        (ddir / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
        write_json_atomic(ddir / "draft.json", draft)
    except BaseException:
        shutil.rmtree(ddir, ignore_errors=True)
        raise
    return draft


def _same_as_active(paths: Paths, profile: str, channel: str, analysis: dict) -> bool:
    rid = active_release_id(paths, profile, channel)
    meta = load_release(paths, profile, rid) if rid else None
    return bool(meta and meta.get("fingerprint") == fingerprint(analysis))


def load_draft(paths: Paths, profile: str, did: str) -> Optional[dict]:
    return read_json(_draft_dir(paths, profile, did) / "draft.json", None)


def list_drafts(paths: Paths, profile: Optional[str] = None) -> list[dict]:
    out = []
    if not paths.drafts.is_dir():
        return out
    for pdir in paths.drafts.iterdir():
        if not pdir.is_dir() or (profile and pdir.name != profile):
            continue
        for ddir in pdir.iterdir():
            d = read_json(ddir / "draft.json", None)
            if d:
                out.append(d)
    out.sort(key=lambda d: d["createdAt"], reverse=True)
    return out


def publish_draft(paths: Paths, profile: str, did: str, *, channel: str, notes: str = "") -> dict:
    ddir = _draft_dir(paths, profile, did)
    draft = read_json(ddir / "draft.json", None)
    if not draft:
        raise PublishError("Rascunho não encontrado (já publicado ou descartado?)")
    analysis = read_json(ddir / "analysis.json", None)
    meta = publish_tree(paths, profile, ddir / "tree", channel=channel, notes=notes,
                        source=f"painel: {draft['originalName']}", analysis=analysis, skip_if_unchanged=False)
    shutil.rmtree(ddir, ignore_errors=True)
    return meta


def discard_draft(paths: Paths, profile: str, did: str) -> None:
    shutil.rmtree(_draft_dir(paths, profile, did), ignore_errors=True)


# --------------------------------------------------------------------------
# Pasta Samba (watcher, fluxo legado)
# --------------------------------------------------------------------------

def unpack_staging_zip(paths: Paths, profile: str) -> bool:
    """Se houver um *.zip na raiz da pasta do perfil, extrai por cima dela
    (uma vez por conteúdo: marcador com o md5 do zip)."""
    profile_dir = paths.staging / profile
    pack_zip = find_pack_zip(profile_dir)
    if pack_zip is None:
        return False
    marker = profile_dir / f".pack-zip-{pack_zip.name}.md5"
    md5 = hash_file(pack_zip, "md5")
    if marker.is_file() and marker.read_text(encoding="utf-8").strip() == md5:
        return False
    n = extract_pack_zip(pack_zip, profile_dir)
    marker.write_text(md5 + "\n", encoding="utf-8")
    log.info("[%s] %s extraído (%d arquivo(s))", profile, pack_zip.name, n)
    return True


def publish_staging(paths: Paths, profile: str, *, channel: str = "stable", force: bool = False) -> Optional[dict]:
    """Publica a pasta Samba do perfil, mas só se ela mudou desde a última
    vez que o watcher a viu (state/watcher.json guarda o fingerprint).

    Sem essa memória, reiniciar o watcher republicaria a pasta Samba — que
    pode estar velha — por cima de uma release feita pelo painel. Na
    primeira vez que vê um perfil que já tem release, só registra a linha
    de base (perfil novo, sem release nenhuma, publica direto). O painel
    tem um botão que chama com force=True."""
    profile = validate_profile_name(profile)
    unpack_staging_zip(paths, profile)
    tree = paths.staging / profile
    analysis = analyze_tree(tree)
    if not analysis["files"] and not analysis["instance"]:
        log.info("[%s] pasta vazia, nada a publicar", profile)
        return None
    fp = fingerprint(analysis)
    seen_path = paths.state / "watcher.json"
    with publish_lock(paths):
        seen = read_json(seen_path, {}) or {}
        previous = seen.get(profile)
        if previous != fp:
            seen[profile] = fp
            write_json_atomic(seen_path, seen)
    if not force:
        if previous is None and active_release_id(paths, profile, "stable"):
            log.info("[%s] pasta Samba registrada como linha de base (nada publicado)", profile)
            return None
        if previous == fp:
            return None
    return publish_tree(paths, profile, tree, channel=channel, source="pasta Samba",
                        analysis=analysis, skip_if_unchanged=True)
