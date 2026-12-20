#!/usr/bin/env python3
"""Umucraft file-server — núcleo de publicação.

Tudo que muda o que os players recebem passa por aqui: o painel admin
(upload pelo navegador) só chama as funções deste módulo.

Modelo de dados
---------------

O `manifest.json` nunca é editado à mão: ele é **gerado** a partir de dois
arquivos de estado em `state/`:

- `state/site.json` — o que é editável no painel: serverName, description,
  tags, news e os metadados de cada perfil (host, port, ...).
- `state/channels.json` — qual release cada canal aponta, por perfil:
  `{"stable": {"Perfil": "20261219-153000"}, "beta": {...}}`.

Cada publicação vira uma **release imutável**:

- `www/objects/<sha1[:2]>/<sha1>` — cada arquivo do pack (jar, config,
  shader, ...) guardado uma vez só, pelo hash. Release nova só sobe o que
  mudou; o launcher novo baixa só o que mudou.
- `www/profiles/<Perfil>/releases/<id>/` — `files.json` (índice
  path → sha1/size/kind), `version.json` e `mods-list.json`. Nada nessa
  pasta é reescrito depois de criado, então pode ter cache `immutable` no
  Cloudflare.
- `state/releases/<Perfil>/<id>.json` — metadados da release (notas, data,
  origem, estatísticas, campos que ela coloca no manifest).

Rollback/promoção = trocar um ponteiro em `channels.json` e regerar os
manifests (`manifest.json` = stable, `manifest-beta.json` = beta, com
fallback pro stable em perfis sem release beta própria).

Concorrência: o painel atende requisições em várias threads e o worker de
jobs roda em paralelo. Toda operação que escreve estado pega
`state/publish.lock` (flock) antes.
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
    "filesIndexUrl", "filesIndexSha1", "objectsBaseUrl",
)
LOADER_FIELDS = ("minecraftVersion", "loader", "loaderVersion", "javaMajor",
                 "versionJsonUrl", "versionJsonMd5", "modsListUrl", "modsListMd5")

# O que nunca vai pro player, nem como "extra".
EXTRAS_EXCLUDE_TOP = {"mods", "instance.json", "saves", "logs", "crash-reports", "screenshots"}
EXCLUDE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
PACK_ZIP_SKIP_TOP = {"saves", "logs", "crash-reports", "screenshots"}

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,63}$")
RELEASE_ID_RE = re.compile(r"^\d{8}-\d{6}(-\d+)?$")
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
        self.keep_releases = int(os.environ.get("UMU_KEEP_RELEASES", "10"))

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
        for d in (self.state, self.uploads, self.drafts, self.objects, self.www / "profiles", self.www / "launcher"):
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
    if not PROFILE_NAME_RE.match(name):
        raise PublishError(
            "Nome de perfil inválido: use letras, números, espaço, '_', '-' ou '.' (até 64), sem começar com ponto.")
    return name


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


def new_release_id(paths: Paths, profile: str) -> str:
    base = utc_now().strftime("%Y%m%d-%H%M%S")
    rid, n = base, 1
    while paths.release_meta(profile, rid).exists() or paths.release_dir(profile, rid).exists():
        n += 1
        rid = f"{base}-{n}"
    return rid


# --------------------------------------------------------------------------
# Pack zip (upload único) -> árvore de arquivos
# --------------------------------------------------------------------------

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
    options.txt...) vira 'extra'."""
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
            # Arquivo mudou entre o hash e a cópia (disco com problema ou
            # alguém mexendo no rascunho). Melhor falhar do que publicar lixo.
            raise PublishError(f"{src.name} mudou durante a publicação, tente de novo")
        _publish_tmp(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return True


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
            # da release estável atual.
            base = load_release(paths, profile, inherit_from)
            if base:
                fields.update({k: v for k, v in base.get("fields", {}).items() if k in LOADER_FIELDS})

        n_mods = sum(1 for f in analysis["files"] if f["kind"] == "mod")
        meta = {
            "id": rid, "profile": profile, "createdAt": utc_now().isoformat(),
            "source": source, "notes": notes,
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
        channels[channel][profile] = rid
    site = load_site(paths)
    site["profiles"].setdefault(profile, {})
    save_site(paths, site)
    save_channels(paths, channels)
    render_manifests(paths)
    log.info("[%s] canal %s -> %s", profile, channel, rid or "(segue o estável)")


# --------------------------------------------------------------------------
# Diff (prévia antes de publicar)
# --------------------------------------------------------------------------

def _release_mods_list(paths: Paths, profile: str, meta: Optional[dict]) -> Optional[list]:
    if not meta:
        return None
    return read_json(paths.release_dir(profile, meta["id"]) / "mods-list.json", None)


def diff_against(paths: Paths, profile: str, analysis: dict, base_rid: Optional[str]) -> dict:
    """Resumo pro admin: mods adicionados/removidos/atualizados, extras
    alterados, mudança de MC/loader, bytes que um player vai baixar."""
    base = load_release(paths, profile, base_rid) if base_rid else None
    base_index = load_files_index(paths, profile, base_rid) if base else None
    old_files = {f["path"]: f for f in (base_index or {}).get("files", [])}
    new_files = {f["path"]: f for f in analysis["files"]}
    known = {f["sha1"] for f in old_files.values()}

    result = {"base": base_rid if base else None,
              "added": [], "removed": [], "updated": [],
              "extrasAdded": 0, "extrasRemoved": 0, "extrasChanged": 0,
              "downloadBytes": sum(f["size"] for f in analysis["files"] if f["sha1"] not in known),
              "totalBytes": sum(f["size"] for f in analysis["files"]),
              "loaderChange": None}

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

    # Arquivo de mod costuma ter a versão no nome: "create-0.5.jar" ->
    # "create-0.6.jar" é remoção + adição por path. Com o mods-list do
    # ATLauncher (nome do mod -> arquivo) dá pra mostrar como atualização.
    new_list = (analysis.get("instance") or {}).get("modsList")
    old_list = _release_mods_list(paths, profile, base)
    file_to_name_new = {m["file"]: m for m in new_list or [] if m.get("file")}
    file_to_name_old = {m["file"]: m for m in old_list or [] if m.get("file")}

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
    um canal) e apaga os objects que nenhuma release restante referencia.
    Chamar com o lock."""
    channels = load_channels(paths)
    pinned = {(p, rid) for ch in channels.values() for p, rid in ch.items()}
    removed_releases = removed_objects = 0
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

    if paths.objects.is_dir():
        for obj in paths.objects.glob("*/*"):
            if obj.name.startswith(".umu-"):
                continue  # temporário de um build em andamento
            if SHA1_RE.match(obj.name) and obj.name not in referenced:
                freed += obj.stat().st_size
                obj.unlink()
                removed_objects += 1

    log.info("GC: %d release(s) e %d object(s) removidos (%.1f MB)",
             removed_releases, removed_objects, freed / 1e6)
    return {"releases": removed_releases, "objects": removed_objects, "freedBytes": freed}


# --------------------------------------------------------------------------
# Operações de alto nível
# --------------------------------------------------------------------------

def init(paths: Paths) -> None:
    """Idempotente: cria pastas e regera os manifests. Chamado no start do
    painel."""
    paths.ensure()
    with publish_lock(paths):
        render_manifests(paths)


def publish_tree(paths: Paths, profile: str, tree: Path, *, channel: str, notes: str = "",
                 source: str = "", analysis: Optional[dict] = None) -> dict:
    """Cria uma release a partir de `tree`, ativa em `channel` e roda o GC."""
    profile = validate_profile_name(profile)
    analysis = analysis or analyze_tree(tree)
    with publish_lock(paths):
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
                        source=draft["originalName"], analysis=analysis)
    shutil.rmtree(ddir, ignore_errors=True)
    return meta


def discard_draft(paths: Paths, profile: str, did: str) -> None:
    shutil.rmtree(_draft_dir(paths, profile, did), ignore_errors=True)
