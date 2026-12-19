#!/usr/bin/env python3
"""Umucraft file-server — painel admin.

É o jeito principal de publicar:

- upload do pack (.zip) pelo navegador, em pedaços (o Cloudflare corta
  requisição acima de 100MB no plano free) e retomável;
- prévia do que muda (mods adicionados/removidos/atualizados, extras,
  MC/loader, quanto cada player vai baixar) antes de publicar;
- publicar no beta ou no estável, promover, rollback pra qualquer release;
- notícias, nome/descrição/tags e host/porta dos servidores, sem editar JSON;
- estado dos serviços, logs, limpeza de releases antigas.

Escuta só em 127.0.0.1; o nginx põe na frente em /admin/ (basic auth e/ou
Cloudflare Access — veja deploy/file-server/README.md).

Proteção de CSRF: toda rota que muda algo exige o header X-Umu-Admin, que
um formulário de outro site não consegue mandar sem preflight de CORS.
Por isso todas as ações aqui são `fetch()`, nunca <form method=post>.
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request
from jinja2 import DictLoader
from werkzeug.middleware.proxy_fix import ProxyFix

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import publisher as pub  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("umucraft-admin")

PATHS = pub.Paths()
app = Flask(__name__)
# O nginx serve o painel em /admin/ e repassa o prefixo em X-Forwarded-Prefix:
# com o ProxyFix, url_for() já gera /admin/... e os links funcionam.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024  # um pedaço de upload, com folga

MONITORED_SERVICES = ["umucraft-admin", "umucraft-watcher", "umucraft-launcher-pull.timer",
                      "nginx", "cloudflared", "smbd"]
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
UPLOAD_MAX_AGE_S = 2 * 24 * 3600
NEWS_TAGS = ["", "update", "maintenance", "event", "info"]


# --------------------------------------------------------------------------
# Jobs em segundo plano (extrair+hashear um pack de 600MB leva um tempo)
# --------------------------------------------------------------------------

class Jobs:
    """Fila única: um job por vez. Publicações são serializadas de qualquer
    jeito pelo lock do publisher, e um worker só evita dois uploads de
    600MB extraindo ao mesmo tempo num LXC de 2GB."""

    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, kind: str, label: str, fn) -> dict:
        job = {"id": secrets.token_hex(8), "kind": kind, "label": label, "status": "queued",
               "error": None, "result": None, "createdAt": time.time()}
        with self._lock:
            self._jobs[job["id"]] = job
            # mantém só os últimos 50 na memória
            for old in sorted(self._jobs.values(), key=lambda j: j["createdAt"])[:-50]:
                self._jobs.pop(old["id"], None)
        self._q.put((job["id"], fn))
        return job

    def get(self, jid: str):
        with self._lock:
            j = self._jobs.get(jid)
            return dict(j) if j else None

    def active(self) -> list[dict]:
        with self._lock:
            return [dict(j) for j in self._jobs.values() if j["status"] in ("queued", "running")]

    def _loop(self):
        while True:
            jid, fn = self._q.get()
            with self._lock:
                self._jobs[jid]["status"] = "running"
            try:
                result = fn()
                status, error = "done", None
            except pub.PublishError as e:
                result, status, error = None, "error", str(e)
            except Exception as e:  # noqa: BLE001
                log.error("job %s falhou:\n%s", jid, traceback.format_exc())
                result, status, error = None, "error", f"Erro inesperado: {e}"
            with self._lock:
                self._jobs[jid].update(status=status, result=result, error=error)


JOBS = Jobs()


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def service_status(name):
    try:
        out = subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def tail_journal(unit, n=40):
    try:
        out = subprocess.run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "short-iso", "-r"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout or "(sem entradas)"
    except Exception as e:
        return f"(erro lendo log: {e})"


def human_size(n):
    if n is None:
        return "-"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def human_dt(iso):
    if not iso:
        return "-"
    try:
        dt = datetime.datetime.fromisoformat(iso)
        return dt.astimezone().strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return iso


def dir_size(path: Path) -> int:
    total = 0
    if path.exists():
        for p in path.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
    return total


app.jinja_env.filters["size"] = human_size
app.jinja_env.filters["dt"] = human_dt


def profile_or_404(name: str) -> str:
    try:
        name = pub.validate_profile_name(name)
    except pub.PublishError:
        abort(404)
    if name not in pub.load_site(PATHS)["profiles"]:
        abort(404)
    return name


def err(msg, code=400):
    return jsonify({"ok": False, "error": msg}), code


@app.before_request
def csrf_guard():
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("X-Umu-Admin") != "1":
        return err("Requisição sem o header do painel (CSRF).", 403)


@app.errorhandler(pub.PublishError)
def publish_error(e):
    return err(str(e))


def build_tree(files):
    tree = {}
    for f in files:
        node = tree
        parts = f["path"].split("/")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = f["size"]
    return tree


def profile_summary(name: str, channels: dict) -> dict:
    out = {"name": name, "meta": pub.load_site(PATHS)["profiles"].get(name, {})}
    for c in pub.CHANNELS:
        rid = channels.get(c, {}).get(name)
        out[c] = pub.load_release(PATHS, name, rid) if rid else None
    out["betaFollowsStable"] = out["beta"] is None or (out["stable"] and out["beta"]["id"] == out["stable"]["id"])
    return out


def cleanup_stale_uploads():
    if not PATHS.uploads.is_dir():
        return
    now = time.time()
    for p in PATHS.uploads.iterdir():
        try:
            if now - p.stat().st_mtime > UPLOAD_MAX_AGE_S:
                p.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Páginas
# --------------------------------------------------------------------------

@app.route("/")
def dashboard():
    site = pub.load_site(PATHS)
    channels = pub.load_channels(PATHS)
    return render_template(
        "dashboard.html",
        site=site,
        profiles=[profile_summary(n, channels) for n in site["profiles"]],
        drafts=pub.list_drafts(PATHS),
        jobs=JOBS.active(),
        services=[{"name": s, "status": service_status(s)} for s in MONITORED_SERVICES],
        commit=(PATHS.root / ".deployed-commit").read_text().strip() if (PATHS.root / ".deployed-commit").exists() else None,
        disk={"objects": dir_size(PATHS.objects), "profiles": dir_size(PATHS.www / "profiles"),
              "free": shutil.disk_usage(PATHS.www).free if PATHS.www.exists() else None},
    )


@app.route("/p/<name>")
def profile_page(name):
    name = profile_or_404(name)
    channels = pub.load_channels(PATHS)
    summary = profile_summary(name, channels)
    releases = pub.list_releases(PATHS, name)
    tree_files = []
    if summary["stable"] and not summary["stable"].get("legacy"):
        idx = pub.load_files_index(PATHS, name, summary["stable"]["id"])
        tree_files = idx["files"] if idx else []
    return render_template(
        "profile.html", p=summary, releases=releases,
        drafts=pub.list_drafts(PATHS, name),
        tree=build_tree(tree_files), has_staging=(PATHS.staging / name).is_dir(),
    )


@app.route("/p/<name>/draft/<did>")
def draft_page(name, did):
    name = profile_or_404(name)
    try:
        draft = pub.load_draft(PATHS, name, did)
    except pub.PublishError:
        abort(404)
    if not draft:
        abort(404)
    return render_template("draft.html", d=draft, p=profile_summary(name, pub.load_channels(PATHS)))


@app.route("/site")
def site_page():
    return render_template("site.html", site=pub.load_site(PATHS), news_tags=NEWS_TAGS)


# --------------------------------------------------------------------------
# API: upload em pedaços
# --------------------------------------------------------------------------

@app.post("/api/uploads")
def upload_create():
    body = request.get_json(force=True, silent=True) or {}
    profile = profile_or_404(body.get("profile", ""))
    size = int(body.get("size") or 0)
    filename = os.path.basename(str(body.get("filename") or "pack.zip"))[:200]
    if size <= 0:
        return err("Arquivo vazio.")
    if not filename.lower().endswith(".zip"):
        return err("Mande o pack como .zip.")
    free = shutil.disk_usage(PATHS.uploads).free
    # zip + extração + objects + zips legados: ~4x o tamanho no pior caso.
    if free < size * 4:
        return err(f"Pouco espaço em disco ({human_size(free)} livres para um pack de {human_size(size)}). "
                   "Rode a limpeza ou aumente o disco do container.")
    cleanup_stale_uploads()
    uid = secrets.token_hex(16)
    meta = {"id": uid, "profile": profile, "filename": filename, "size": size, "createdAt": time.time()}
    (PATHS.uploads / f"{uid}.json").write_text(json.dumps(meta))
    (PATHS.uploads / f"{uid}.part").touch()
    return jsonify({"ok": True, "id": uid, "offset": 0})


def _upload_meta(uid):
    if not UPLOAD_ID_RE.match(uid):
        abort(404)
    meta_path = PATHS.uploads / f"{uid}.json"
    if not meta_path.exists():
        abort(404)
    return json.loads(meta_path.read_text()), PATHS.uploads / f"{uid}.part"


@app.get("/api/uploads/<uid>")
def upload_status(uid):
    meta, part = _upload_meta(uid)
    return jsonify({"ok": True, "offset": part.stat().st_size if part.exists() else 0, "size": meta["size"]})


@app.put("/api/uploads/<uid>")
def upload_chunk(uid):
    meta, part = _upload_meta(uid)
    offset = int(request.args.get("offset", "-1"))
    current = part.stat().st_size
    if offset != current:
        # O cliente perdeu a resposta de um pedaço anterior: diz onde estamos.
        return jsonify({"ok": False, "error": "offset fora de ordem", "offset": current}), 409
    written = 0
    with open(part, "ab") as f:
        while True:
            chunk = request.stream.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if current + written > meta["size"]:
                f.truncate(current)
                return err("Mais bytes do que o tamanho declarado.")
            f.write(chunk)
    return jsonify({"ok": True, "offset": current + written})


@app.post("/api/uploads/<uid>/finish")
def upload_finish(uid):
    meta, part = _upload_meta(uid)
    if part.stat().st_size != meta["size"]:
        return err(f"Upload incompleto: {part.stat().st_size}/{meta['size']} bytes.")
    zip_path = PATHS.uploads / f"{uid}.zip"
    part.replace(zip_path)
    (PATHS.uploads / f"{uid}.json").unlink(missing_ok=True)
    profile = meta["profile"]

    def run():
        try:
            draft = pub.create_draft(PATHS, profile, zip_path, original_name=meta["filename"])
            return {"redirect": f"p/{profile}/draft/{draft['id']}"}
        finally:
            zip_path.unlink(missing_ok=True)

    job = JOBS.submit("draft", f"Analisando {meta['filename']} ({profile})", run)
    return jsonify({"ok": True, "job": job["id"]})


@app.delete("/api/uploads/<uid>")
def upload_cancel(uid):
    _upload_meta(uid)
    for ext in ("part", "json", "zip"):
        (PATHS.uploads / f"{uid}.{ext}").unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.get("/api/jobs/<jid>")
def job_status(jid):
    job = JOBS.get(jid)
    if not job:
        return err("Job não encontrado (o painel reiniciou?)", 404)
    return jsonify({"ok": True, "job": job})


# --------------------------------------------------------------------------
# API: rascunhos / releases / canais
# --------------------------------------------------------------------------

def _channel(body):
    c = body.get("channel")
    if c not in pub.CHANNELS:
        raise pub.PublishError("Canal inválido.")
    return c


@app.post("/api/p/<name>/draft/<did>/publish")
def draft_publish(name, did):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    channel = _channel(body)
    notes = str(body.get("notes") or "")[:2000]

    def run():
        meta = pub.publish_draft(PATHS, name, did, channel=channel, notes=notes)
        return {"redirect": f"p/{name}", "release": meta["id"]}

    job = JOBS.submit("publish", f"Publicando {name} no canal {channel}", run)
    return jsonify({"ok": True, "job": job["id"]})


@app.post("/api/p/<name>/draft/<did>/discard")
def draft_discard(name, did):
    name = profile_or_404(name)
    pub.discard_draft(PATHS, name, did)
    return jsonify({"ok": True})


@app.post("/api/p/<name>/activate")
def release_activate(name):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    channel = _channel(body)
    rid = body.get("release")
    if rid is not None:
        pub.validate_release_id(rid)
    with pub.publish_lock(PATHS):
        pub.activate(PATHS, name, rid, channel)
    return jsonify({"ok": True})


@app.post("/api/p/<name>/release/<rid>/notes")
def release_notes(name, rid):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    with pub.publish_lock(PATHS):
        meta = pub.load_release(PATHS, name, rid)
        if not meta:
            abort(404)
        meta["notes"] = str(body.get("notes") or "")[:2000]
        pub.write_json_atomic(PATHS.release_meta(name, rid), meta)
    return jsonify({"ok": True})


@app.post("/api/p/<name>/publish-staging")
def publish_staging(name):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    channel = _channel(body)

    def run():
        meta = pub.publish_staging(PATHS, name, channel=channel, force=True)
        return {"redirect": f"p/{name}", "release": meta["id"] if meta else None,
                "message": None if meta else "A pasta Samba é idêntica ao que já está publicado."}

    job = JOBS.submit("publish", f"Publicando pasta Samba de {name}", run)
    return jsonify({"ok": True, "job": job["id"]})


@app.post("/api/gc")
def run_gc():
    with pub.publish_lock(PATHS):
        result = pub.gc(PATHS)
    return jsonify({"ok": True, "result": result, "freed": human_size(result["freedBytes"])})


# --------------------------------------------------------------------------
# API: perfis e site
# --------------------------------------------------------------------------

def _clean_port(v):
    if v in (None, ""):
        return None
    try:
        port = int(v)
    except (TypeError, ValueError):
        raise pub.PublishError("Porta inválida.")
    if not 1 <= port <= 65535:
        raise pub.PublishError("Porta inválida.")
    return port


def _apply_profile_meta(meta: dict, body: dict) -> dict:
    host = str(body.get("host") or "").strip()
    if host and not re.match(r"^[A-Za-z0-9.\-]{1,253}$", host):
        raise pub.PublishError("Host inválido.")
    port = _clean_port(body.get("port"))
    for key, val in (("host", host or None), ("port", port)):
        if val is None:
            meta.pop(key, None)
        else:
            meta[key] = val
    return meta


@app.post("/api/profiles")
def profile_create():
    body = request.get_json(force=True, silent=True) or {}
    name = pub.validate_profile_name(body.get("name", ""))
    with pub.publish_lock(PATHS):
        site = pub.load_site(PATHS)
        if name in site["profiles"]:
            raise pub.PublishError("Já existe um perfil com esse nome.")
        site["profiles"][name] = _apply_profile_meta({}, body)
        pub.save_site(PATHS, site)
        pub.render_manifests(PATHS)
    return jsonify({"ok": True, "redirect": f"p/{name}"})


@app.post("/api/p/<name>/meta")
def profile_meta(name):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    with pub.publish_lock(PATHS):
        site = pub.load_site(PATHS)
        _apply_profile_meta(site["profiles"].setdefault(name, {}), body)
        pub.save_site(PATHS, site)
        pub.render_manifests(PATHS)
    return jsonify({"ok": True})


@app.post("/api/p/<name>/delete")
def profile_delete(name):
    name = profile_or_404(name)
    body = request.get_json(force=True, silent=True) or {}
    if body.get("confirm") != name:
        raise pub.PublishError("Digite o nome do perfil exatamente para confirmar.")
    with pub.publish_lock(PATHS):
        site = pub.load_site(PATHS)
        site["profiles"].pop(name, None)
        channels = pub.load_channels(PATHS)
        for c in pub.CHANNELS:
            channels[c].pop(name, None)
        pub.save_site(PATHS, site)
        pub.save_channels(PATHS, channels)
        pub.render_manifests(PATHS)
    # As releases ficam no disco até o GC (mantém as últimas N) — dá pra
    # recriar o perfil com o mesmo nome e reativar uma delas.
    return jsonify({"ok": True, "redirect": ""})


@app.post("/api/site")
def site_save():
    body = request.get_json(force=True, silent=True) or {}
    news = []
    for item in body.get("news") or []:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        tag = item.get("tag") or ""
        if tag not in NEWS_TAGS:
            raise pub.PublishError(f"Tag de notícia inválida: {tag}")
        date = str(item.get("date") or "").strip()
        if date and not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise pub.PublishError(f"Data inválida em '{title}' (use AAAA-MM-DD).")
        entry = {"title": title[:200], "date": date, "body": str(item.get("body") or "")[:5000]}
        if tag:
            entry["tag"] = tag
        if item.get("pinned"):
            entry["pinned"] = True
        news.append(entry)
    tags = [str(t).strip()[:40] for t in (body.get("tags") or []) if str(t).strip()][:12]
    with pub.publish_lock(PATHS):
        site = pub.load_site(PATHS)
        site["serverName"] = str(body.get("serverName") or "UmuCraft").strip()[:80]
        site["description"] = str(body.get("description") or "").strip()[:500]
        site["tags"] = tags
        site["news"] = news
        pub.save_site(PATHS, site)
        pub.render_manifests(PATHS)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Logs
# --------------------------------------------------------------------------

@app.get("/logs/<unit>")
def logs(unit):
    units = {"watcher": "umucraft-watcher", "pull": "umucraft-launcher-pull", "admin": "umucraft-admin"}
    if unit not in units:
        abort(404)
    return jsonify({"log": tail_journal(units[unit], 60)})


# --------------------------------------------------------------------------
# Templates
# --------------------------------------------------------------------------

BASE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}UmuCraft Admin{% endblock %}</title>
<style>
  :root {
    --bg-deep:#080c10; --bg-dark:#0d1117; --bg-card:#161b22; --border:#30363d;
    --accent:#4ade80; --accent-dim:#4ade8033; --text:#e6edf3; --text-dim:#8b949e;
    --text-muted:#484f58; --danger:#f85149; --warn:#e3b341; --beta:#a78bfa;
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg-deep); color:var(--text); font:14px/1.5 'Segoe UI','Helvetica Neue',Arial,sans-serif; }
  a { color:var(--accent); text-decoration:none; } a:hover { text-decoration:underline; }
  header.top { display:flex; align-items:center; gap:20px; padding:14px 24px; border-bottom:1px solid var(--border); background:var(--bg-dark); }
  header.top .brand { font-weight:700; letter-spacing:.04em; color:var(--text); }
  header.top nav a { color:var(--text-dim); margin-right:14px; }
  header.top nav a.on { color:var(--text); }
  main { max-width:1100px; margin:0 auto; padding:24px; }
  h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:13px; text-transform:uppercase; letter-spacing:.08em; color:var(--text-dim); margin:28px 0 10px; }
  .sub { color:var(--text-dim); font-size:13px; }
  .card { background:var(--bg-card); border:1px solid var(--border); border-radius:10px; padding:16px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(320px,1fr)); gap:14px; }
  table { width:100%; border-collapse:collapse; background:var(--bg-card); border:1px solid var(--border); border-radius:10px; overflow:hidden; }
  th, td { text-align:left; padding:8px 12px; font-size:13px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { color:var(--text-dim); font-size:11px; text-transform:uppercase; letter-spacing:.05em; }
  tr:last-child td { border-bottom:none; }
  .badge { display:inline-block; padding:1px 8px; border-radius:20px; font-size:11px; font-weight:600; background:#30363d; color:var(--text-dim); }
  .badge.active, .badge.stable { background:var(--accent-dim); color:var(--accent); }
  .badge.beta { background:#a78bfa33; color:var(--beta); }
  .badge.inactive, .badge.failed, .badge.err { background:#f8514922; color:var(--danger); }
  .badge.warn { background:#e3b34122; color:var(--warn); }
  button, .btn { background:var(--accent); color:#000; border:none; border-radius:6px; padding:6px 14px; font-size:13px; font-weight:600; cursor:pointer; }
  button:hover { filter:brightness(1.1); }
  button:disabled { background:var(--text-muted); cursor:not-allowed; }
  button.secondary { background:transparent; color:var(--text); border:1px solid var(--border); }
  button.beta { background:var(--beta); }
  button.danger { background:transparent; color:var(--danger); border:1px solid #f8514966; }
  button.small { padding:3px 10px; font-size:12px; }
  input, textarea, select { background:var(--bg-dark); color:var(--text); border:1px solid var(--border); border-radius:6px; padding:7px 10px; font:inherit; }
  input:focus, textarea:focus, select:focus { outline:none; border-color:var(--accent); }
  label { display:block; font-size:12px; color:var(--text-dim); margin:10px 0 4px; }
  .row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .muted { color:var(--text-dim); } .mono { font-family:Consolas,'Courier New',monospace; font-size:12px; }
  pre { background:var(--bg-dark); border:1px solid var(--border); border-radius:8px; padding:12px; font-size:11px; color:var(--text-dim); max-height:360px; overflow:auto; white-space:pre-wrap; word-break:break-all; }
  .drop { border:2px dashed var(--border); border-radius:10px; padding:28px; text-align:center; color:var(--text-dim); transition:.15s; }
  .drop.over { border-color:var(--accent); background:var(--accent-dim); color:var(--text); }
  .bar { height:8px; background:var(--bg-dark); border-radius:4px; overflow:hidden; margin-top:10px; }
  .bar > div { height:100%; width:0; background:var(--accent); transition:width .2s; }
  .toast { position:fixed; bottom:20px; right:20px; background:var(--bg-card); border:1px solid var(--border); border-radius:8px; padding:10px 16px; display:none; max-width:420px; }
  .toast.err { border-color:var(--danger); color:var(--danger); }
  ul.tree { list-style:none; margin:4px 0 0; padding-left:18px; font-family:Consolas,monospace; font-size:12px; }
  ul.tree summary { cursor:pointer; } .fsize { color:var(--text-dim); font-size:11px; margin-left:4px; }
  .kv { display:grid; grid-template-columns:auto 1fr; gap:2px 14px; font-size:13px; } .kv div:nth-child(odd) { color:var(--text-dim); }
</style>
</head>
<body>
<header class="top">
  <a class="brand" href="{{ url_for('dashboard') }}">UMUCRAFT · ADMIN</a>
  <nav>
    <a href="{{ url_for('dashboard') }}" class="{{ 'on' if request.endpoint == 'dashboard' }}">Visão geral</a>
    <a href="{{ url_for('site_page') }}" class="{{ 'on' if request.endpoint == 'site_page' }}">Notícias e site</a>
  </nav>
</header>
<main>{% block body %}{% endblock %}</main>
<div class="toast" id="toast"></div>
<script>
// Todas as URLs são relativas: o painel vive em /admin/ atrás do nginx.
const BASE = {{ url_for('dashboard')|tojson }};
function toast(msg, isErr) {
  const t = document.getElementById('toast');
  t.textContent = msg; t.className = 'toast' + (isErr ? ' err' : ''); t.style.display = 'block';
  clearTimeout(t._h); t._h = setTimeout(() => t.style.display = 'none', isErr ? 8000 : 3500);
}
async function api(path, body, method) {
  const res = await fetch(BASE + path, {
    method: method || 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Umu-Admin': '1' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = {};
  try { data = await res.json(); } catch (e) { data = { ok: false, error: 'HTTP ' + res.status }; }
  if (!res.ok || data.ok === false) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}
async function waitJob(id, onStatus) {
  for (;;) {
    const { job } = await api('api/jobs/' + id, undefined, 'GET');
    if (onStatus) onStatus(job);
    if (job.status === 'done') return job.result || {};
    if (job.status === 'error') throw new Error(job.error);
    await new Promise(r => setTimeout(r, 1500));
  }
}
async function act(btn, fn, confirmMsg) {
  if (confirmMsg && !confirm(confirmMsg)) return;
  const old = btn && btn.textContent;
  if (btn) { btn.disabled = true; btn.textContent = '...'; }
  try { await fn(); }
  catch (e) { toast(e.message, true); }
  finally { if (btn) { btn.disabled = false; btn.textContent = old; } }
}
</script>
{% block scripts %}{% endblock %}
</body>
</html>
"""

TREE_MACRO = r"""
{% macro render_tree(node) -%}
<ul class="tree">
{%- for k, v in node|dictsort if v is mapping %}
  <li><details><summary>📁 {{ k }} <span class="fsize">({{ v|length }})</span></summary>{{ render_tree(v) }}</details></li>
{%- endfor %}
{%- for k, v in node|dictsort if v is not mapping %}
  <li>📄 {{ k }} <span class="fsize">{{ v|size }}</span></li>
{%- endfor %}
</ul>
{%- endmacro %}
"""

DASHBOARD = r"""{% extends "base.html" %}
{% block body %}
<h1>{{ site.serverName or 'UmuCraft' }}</h1>
<div class="sub">Publicação de modpacks, releases e notícias do launcher.</div>

{% if jobs %}
<h2>Em andamento</h2>
<div class="card">{% for j in jobs %}<div>⏳ {{ j.label }} <span class="badge">{{ j.status }}</span></div>{% endfor %}</div>
{% endif %}

{% if drafts %}
<h2>Rascunhos esperando publicação</h2>
<table>
  <tr><th>Perfil</th><th>Arquivo</th><th>Enviado</th><th></th></tr>
  {% for d in drafts %}
  <tr><td>{{ d.profile }}</td><td>{{ d.originalName }}</td><td>{{ d.createdAt|dt }}</td>
      <td><a href="{{ url_for('draft_page', name=d.profile, did=d.id) }}">Ver prévia →</a></td></tr>
  {% endfor %}
</table>
{% endif %}

<h2>Servidores / perfis</h2>
<div class="grid">
  {% for p in profiles %}
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <a href="{{ url_for('profile_page', name=p.name) }}" style="font-size:16px;font-weight:600">{{ p.name }}</a>
      {% if p.meta.host %}<span class="mono muted">{{ p.meta.host }}:{{ p.meta.port or 25565 }}</span>{% endif %}
    </div>
    {% if p.stable %}
      <div style="margin-top:8px">
        <span class="badge stable">estável</span> <span class="mono">{{ p.stable.id }}</span>
        <div class="muted" style="font-size:12px">
          {{ p.stable.fields.minecraftVersion or '?' }} · {{ p.stable.fields.loader or '?' }} {{ p.stable.fields.loaderVersion or '' }}
          {% if p.stable.stats.mods is not none %} · {{ p.stable.stats.mods }} mods · {{ p.stable.stats.bytes|size }}{% endif %}
          {% if p.stable.legacy %} · <span class="badge warn">formato antigo</span>{% endif %}
        </div>
        {% if p.stable.notes %}<div style="font-size:12px;margin-top:4px">{{ p.stable.notes }}</div>{% endif %}
      </div>
    {% else %}
      <div class="muted" style="margin-top:8px">Nada publicado ainda.</div>
    {% endif %}
    {% if not p.betaFollowsStable %}
      <div style="margin-top:8px"><span class="badge beta">beta</span> <span class="mono">{{ p.beta.id }}</span>
      {% if p.beta.notes %}<span class="muted" style="font-size:12px"> — {{ p.beta.notes }}</span>{% endif %}</div>
    {% endif %}
    <div style="margin-top:12px"><a class="btn" href="{{ url_for('profile_page', name=p.name) }}">Gerenciar / enviar pack</a></div>
  </div>
  {% endfor %}
  <div class="card">
    <div style="font-weight:600">Novo servidor</div>
    <label>Nome do perfil</label><input id="np-name" placeholder="Ex: UmucraftModdedReborn" style="width:100%">
    <div class="row"><div style="flex:1"><label>Host</label><input id="np-host" placeholder="mc.exemplo.com" style="width:100%"></div>
    <div style="width:110px"><label>Porta</label><input id="np-port" placeholder="25565" style="width:100%"></div></div>
    <div style="margin-top:12px"><button onclick="act(this, async () => {
      const r = await api('api/profiles', { name: v('np-name'), host: v('np-host'), port: v('np-port') });
      location.href = BASE + r.redirect;
    })">Criar</button></div>
  </div>
</div>

<h2>Serviços</h2>
<div class="row">
  {% for s in services %}<span class="badge {{ s.status }}">{{ s.name }}: {{ s.status }}</span>{% endfor %}
  {% if commit %}<span class="muted mono" style="margin-left:auto">código: {{ commit }} (sudo umucraft-update pra atualizar)</span>{% endif %}
</div>

<h2>Disco</h2>
<div class="card row" style="justify-content:space-between">
  <div class="kv">
    <div>Objetos (arquivos dos packs)</div><div>{{ disk.objects|size }}</div>
    <div>Releases (índices + zips legados)</div><div>{{ disk.profiles|size }}</div>
    <div>Livre</div><div>{{ disk.free|size }}</div>
  </div>
  <button class="secondary" onclick="act(this, async () => { const r = await api('api/gc', {}); toast('Limpeza feita: ' + r.freed + ' liberados.'); setTimeout(() => location.reload(), 1200); })">Limpar releases antigas</button>
</div>

<h2>Logs</h2>
<div class="row" style="margin-bottom:8px">
  <select id="log-unit" onchange="refreshLog()"><option value="watcher">watcher (Samba)</option><option value="admin">painel</option><option value="pull">release do launcher</option></select>
  <span class="muted" style="font-size:12px">atualiza a cada 5s, mais recente em cima</span>
</div>
<pre id="log">carregando...</pre>
{% endblock %}
{% block scripts %}
<script>
function v(id) { return document.getElementById(id).value.trim(); }
async function refreshLog() {
  try {
    const r = await fetch(BASE + 'logs/' + document.getElementById('log-unit').value).then(r => r.json());
    document.getElementById('log').textContent = r.log;
  } catch (e) {}
}
refreshLog(); setInterval(refreshLog, 5000);
</script>
{% endblock %}
"""

PROFILE = r"""{% extends "base.html" %}
{% from "tree.html" import render_tree %}
{% block body %}
<div class="sub"><a href="{{ url_for('dashboard') }}">← Visão geral</a></div>
<h1>{{ p.name }}</h1>

<h2>Enviar pack novo</h2>
<div class="card">
  <div class="drop" id="drop">
    Arraste o <b>.zip</b> do pack aqui (export do ATLauncher, com <span class="mono">mods/</span>, <span class="mono">instance.json</span>, <span class="mono">config/</span>...)<br>
    <span style="font-size:12px">ou</span> <input type="file" id="file" accept=".zip">
  </div>
  <div id="up" style="display:none">
    <div class="row" style="justify-content:space-between;margin-top:12px"><span id="up-label"></span><button class="secondary small" id="up-cancel">Cancelar</button></div>
    <div class="bar"><div id="up-bar"></div></div>
  </div>
  <div class="muted" style="font-size:12px;margin-top:10px">Nada vai pro ar no upload: depois de analisar o pack você vê exatamente o que muda e escolhe publicar no beta ou no estável.</div>
</div>

{% if drafts %}
<h2>Rascunhos</h2>
<table>{% for d in drafts %}<tr><td>{{ d.originalName }}</td><td>{{ d.createdAt|dt }}</td><td><a href="{{ url_for('draft_page', name=p.name, did=d.id) }}">Ver prévia →</a></td></tr>{% endfor %}</table>
{% endif %}

<h2>Releases</h2>
{% if not p.betaFollowsStable %}
<div class="card row" style="margin-bottom:10px;justify-content:space-between">
  <div><span class="badge beta">beta</span> testers estão na release <span class="mono">{{ p.beta.id }}</span>.</div>
  <div class="row">
    <button onclick="act(this, () => activate('{{ p.beta.id }}', 'stable', () => activate(null, 'beta')), 'Promover a release beta {{ p.beta.id }} para TODOS os players?')">Promover pro estável</button>
    <button class="secondary" onclick="act(this, () => activate(null, 'beta'), 'Beta volta a seguir o estável?')">Encerrar beta</button>
  </div>
</div>
{% endif %}
<table>
  <tr><th>Release</th><th>Conteúdo</th><th>Notas</th><th>Canal</th><th></th></tr>
  {% for r in releases %}
  <tr>
    <td><span class="mono">{{ r.id }}</span><div class="muted" style="font-size:11px">{{ r.createdAt|dt }} · {{ r.source }}</div></td>
    <td style="font-size:12px">
      {{ r.fields.minecraftVersion or '?' }} · {{ r.fields.loader or '?' }} {{ r.fields.loaderVersion or '' }}<br>
      {% if r.legacy %}<span class="badge warn">formato antigo (zip)</span>
      {% else %}{{ r.stats.mods }} mods · {{ r.stats.extras }} extras · {{ r.stats.bytes|size }}{% endif %}
    </td>
    <td style="font-size:12px;max-width:280px">{{ r.notes }}
      <div><a href="#" onclick="editNotes('{{ r.id }}', {{ r.notes|tojson|forceescape }}); return false" style="font-size:11px">editar</a></div></td>
    <td>
      {% if p.stable and r.id == p.stable.id %}<span class="badge stable">estável</span>{% endif %}
      {% if p.beta and r.id == p.beta.id and not p.betaFollowsStable %}<span class="badge beta">beta</span>{% endif %}
    </td>
    <td style="white-space:nowrap">
      {% if not (p.stable and r.id == p.stable.id) %}
        <button class="small" onclick="act(this, () => activate('{{ r.id }}', 'stable'), 'Colocar a release {{ r.id }} no ESTÁVEL? Todos os players recebem no próximo JOGAR.')">{{ 'Rollback pra cá' if p.stable and r.createdAt < p.stable.createdAt else 'Tornar estável' }}</button>
      {% endif %}
      {% if not (p.beta and r.id == p.beta.id) %}
        <button class="small beta" onclick="act(this, () => activate('{{ r.id }}', 'beta'))">Beta</button>
      {% endif %}
    </td>
  </tr>
  {% endfor %}
  {% if not releases %}<tr><td colspan="5" class="muted">Nenhuma release ainda. Envie um pack acima.</td></tr>{% endif %}
</table>

<h2>Servidor</h2>
<div class="card">
  <div class="row">
    <div style="flex:1"><label>Host (aparece no card e no ping do launcher)</label><input id="host" value="{{ p.meta.host or '' }}" style="width:100%"></div>
    <div style="width:120px"><label>Porta</label><input id="port" value="{{ p.meta.port or '' }}" placeholder="25565" style="width:100%"></div>
  </div>
  <div style="margin-top:12px"><button onclick="act(this, async () => { await api('api/p/{{ p.name|urlencode }}/meta', { host: v('host'), port: v('port') }); toast('Salvo.'); })">Salvar</button></div>
</div>

{% if tree %}
<h2>Arquivos da release estável</h2>
<div class="card">{{ render_tree(tree) }}</div>
{% endif %}

<h2>Outros</h2>
<div class="card">
  {% if has_staging %}
  <div class="row" style="justify-content:space-between">
    <div>Publicar o conteúdo atual da pasta Samba (<span class="mono">modpacks\{{ p.name }}</span>).</div>
    <div class="row">
      <button class="small beta" onclick="act(this, () => publishStaging('beta'))">No beta</button>
      <button class="small secondary" onclick="act(this, () => publishStaging('stable'), 'Publicar a pasta Samba no ESTÁVEL?')">No estável</button>
    </div>
  </div>
  <hr style="border-color:var(--border);border-style:solid none none;margin:14px 0">
  {% endif %}
  <div class="row" style="justify-content:space-between">
    <div>Remover o perfil do launcher (as releases ficam no disco até a limpeza).</div>
    <button class="small danger" onclick="act(this, async () => {
      const c = prompt('Digite o nome do perfil para confirmar a remoção:'); if (c === null) return;
      await api('api/p/{{ p.name|urlencode }}/delete', { confirm: c }); location.href = BASE;
    })">Remover perfil</button>
  </div>
</div>
{% endblock %}
{% block scripts %}
<script>
const PROFILE = {{ p.name|tojson }};
const P = 'api/p/' + encodeURIComponent(PROFILE);
const CHUNK = 32 * 1024 * 1024;  // abaixo do limite de 100MB/requisição do Cloudflare
function v(id) { return document.getElementById(id).value.trim(); }
async function activate(release, channel, then) {
  await api(P + '/activate', { release, channel });
  if (then) await then(); else location.reload();
}
async function editNotes(id, current) {
  const n = prompt('Notas da release ' + id + ':', current || '');
  if (n === null) return;
  await api(P + '/release/' + id + '/notes', { notes: n }).catch(e => toast(e.message, true));
  location.reload();
}
async function publishStaging(channel) {
  const { job } = await api(P + '/publish-staging', { channel });
  toast('Publicando a pasta Samba...');
  const r = await waitJob(job);
  if (r.message) toast(r.message); else location.reload();
}

let currentUpload = null;
async function upload(file) {
  if (!file.name.toLowerCase().endsWith('.zip')) return toast('Mande um arquivo .zip.', true);
  const label = document.getElementById('up-label'), bar = document.getElementById('up-bar');
  document.getElementById('up').style.display = 'block';
  document.getElementById('drop').style.display = 'none';
  const state = currentUpload = { cancelled: false };
  try {
    const { id } = await api('api/uploads', { profile: PROFILE, size: file.size, filename: file.name });
    state.id = id;
    let offset = 0, failures = 0;
    const t0 = Date.now();
    while (offset < file.size) {
      if (state.cancelled) throw new Error('cancelado');
      const end = Math.min(offset + CHUNK, file.size);
      try {
        const res = await fetch(BASE + 'api/uploads/' + id + '?offset=' + offset, {
          method: 'PUT', headers: { 'X-Umu-Admin': '1', 'Content-Type': 'application/octet-stream' },
          body: file.slice(offset, end),
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 409 && typeof data.offset === 'number') { offset = data.offset; continue; }
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        offset = data.offset; failures = 0;
      } catch (e) {
        // Queda de rede no meio: pergunta ao servidor onde parou e continua.
        if (++failures > 8) throw e;
        label.textContent = 'Falha de rede, tentando de novo (' + failures + '/8)...';
        await new Promise(r => setTimeout(r, Math.min(30000, 1000 * 2 ** failures)));
        try { offset = (await api('api/uploads/' + id, undefined, 'GET')).offset; } catch (_) {}
        continue;
      }
      const pct = offset / file.size * 100, secs = (Date.now() - t0) / 1000;
      const speed = offset / Math.max(secs, 0.1) / 1048576;
      bar.style.width = pct.toFixed(1) + '%';
      label.textContent = 'Enviando ' + file.name + ': ' + pct.toFixed(0) + '% (' + speed.toFixed(1) + ' MB/s)';
    }
    label.textContent = 'Upload concluído. Analisando o pack (extrai e confere cada arquivo)...';
    const { job } = await api('api/uploads/' + id + '/finish', {});
    const r = await waitJob(job, j => { if (j.status === 'queued') label.textContent = 'Na fila: outro pack está sendo processado...'; });
    location.href = BASE + r.redirect;
  } catch (e) {
    if (state.id && !state.cancelled) toast('Upload falhou: ' + e.message, true);
    document.getElementById('up').style.display = 'none';
    document.getElementById('drop').style.display = 'block';
  }
}
document.getElementById('up-cancel').onclick = async () => {
  if (!currentUpload) return;
  currentUpload.cancelled = true;
  if (currentUpload.id) await api('api/uploads/' + currentUpload.id, undefined, 'DELETE').catch(() => {});
  location.reload();
};
const drop = document.getElementById('drop');
document.getElementById('file').onchange = e => e.target.files[0] && upload(e.target.files[0]);
['dragenter', 'dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', e => e.dataTransfer.files[0] && upload(e.dataTransfer.files[0]));
</script>
{% endblock %}
"""

DRAFT = r"""{% extends "base.html" %}
{% block body %}
{% set ds = d.diff.stable %}
<div class="sub"><a href="{{ url_for('profile_page', name=p.name) }}">← {{ p.name }}</a></div>
<h1>Prévia: {{ d.originalName }}</h1>
<div class="sub">Enviado {{ d.createdAt|dt }} · {{ d.extracted }} arquivos no zip</div>

{% if d.sameAs.stable %}
<div class="card" style="margin-top:16px;border-color:var(--warn)">⚠️ Este pack é <b>idêntico</b> ao que já está no estável. Publicar não muda nada pros players.</div>
{% endif %}
{% if ds.loaderChange %}
<div class="card" style="margin-top:16px;border-color:var(--warn)">⚠️ <b>Muda a versão do jogo/loader:</b> {{ ds.loaderChange.from }} → <b>{{ ds.loaderChange.to }}</b>. Quem jogar vai baixar o loader novo; mundos e servidor precisam ser compatíveis.</div>
{% endif %}

<h2>Comparado com o estável {% if ds.base %}(<span class="mono">{{ ds.base }}</span>){% endif %}</h2>
<div class="grid">
  <div class="card">
    <div class="kv">
      <div>Minecraft / loader</div><div>{{ d.instance.minecraftVersion or '(mantém o atual)' }} {{ d.instance.loader or '' }} {{ d.instance.loaderVersion or '' }}</div>
      <div>Tamanho do pack</div><div>{{ ds.totalBytes|size }}</div>
      <div>Download por player</div><div><b>{{ ds.downloadBytes|size }}</b>{% if not ds.base %} (primeira release){% endif %}</div>
      <div>Extras (config, shaders...)</div><div>+{{ ds.extrasAdded }} · ~{{ ds.extrasChanged }} · −{{ ds.extrasRemoved }}</div>
    </div>
    {% if ds.base and not ds.baseComparable %}<div class="muted" style="font-size:12px;margin-top:8px">A release atual é do formato antigo e não tem lista de arquivos; o diff de mods pode estar incompleto.</div>{% endif %}
  </div>
  <div class="card">
    <div style="font-weight:600;color:var(--accent)">+ {{ ds.added|length }} adicionados</div>
    {% for m in ds.added %}<div style="font-size:12px">{{ m }}</div>{% endfor %}
    <div style="font-weight:600;color:var(--warn);margin-top:10px">↑ {{ ds.updated|length }} atualizados</div>
    {% for u in ds.updated %}<div style="font-size:12px">{{ u.name }} <span class="muted">{{ u.from }} → {{ u.to }}</span></div>{% endfor %}
    <div style="font-weight:600;color:var(--danger);margin-top:10px">− {{ ds.removed|length }} removidos</div>
    {% for m in ds.removed %}<div style="font-size:12px">{{ m }}</div>{% endfor %}
  </div>
</div>

<h2>Publicar</h2>
<div class="card">
  <label>Notas da release (só pra você; aparecem no histórico)</label>
  <textarea id="notes" rows="2" style="width:100%" placeholder="Ex: Create 0.6, remove JEI"></textarea>
  <div class="row" style="margin-top:12px">
    <button class="beta" onclick="act(this, () => publish('beta'))">Publicar no beta</button>
    <button onclick="act(this, () => publish('stable'), 'Publicar para TODOS os players agora?')">Publicar no estável</button>
    <button class="danger" onclick="act(this, async () => { await api(D + '/discard', {}); location.href = BASE + 'p/' + encodeURIComponent({{ p.name|tojson }}); }, 'Descartar este rascunho?')">Descartar</button>
    <span id="pub-status" class="muted"></span>
  </div>
  <div class="muted" style="font-size:12px;margin-top:8px">Beta: só quem marcou "canal beta" nas configurações do launcher recebe. Depois dá pra promover pro estável sem reenviar nada.</div>
</div>
{% endblock %}
{% block scripts %}
<script>
const D = 'api/p/' + encodeURIComponent({{ p.name|tojson }}) + '/draft/' + {{ d.id|tojson }};
async function publish(channel) {
  const { job } = await api(D + '/publish', { channel, notes: document.getElementById('notes').value });
  document.getElementById('pub-status').textContent = 'Publicando (copiando arquivos e montando os zips)...';
  const r = await waitJob(job);
  location.href = BASE + r.redirect;
}
</script>
{% endblock %}
"""

SITE = r"""{% extends "base.html" %}
{% block body %}
<h1>Notícias e site</h1>
<div class="sub">O que aparece no topo e na aba Notícias do launcher. Salvar publica na hora (os dois canais).</div>

<h2>Cabeçalho</h2>
<div class="card">
  <label>Nome do servidor</label><input id="serverName" value="{{ site.serverName or '' }}" style="width:100%">
  <label>Descrição</label><input id="description" value="{{ site.description or '' }}" style="width:100%">
  <label>Tags (separadas por vírgula)</label><input id="tags" value="{{ (site.tags or [])|join(', ') }}" style="width:100%">
</div>

<h2>Notícias</h2>
<div id="news"></div>
<div class="row" style="margin-top:10px">
  <button class="secondary" onclick="addNews()">+ Notícia</button>
  <button onclick="act(this, save)">Salvar e publicar</button>
</div>
{% endblock %}
{% block scripts %}
<script>
const TAGS = {{ news_tags|tojson }};
const TAG_LABEL = { '': '(sem tag)', update: 'Atualização', maintenance: 'Manutenção', event: 'Evento', info: 'Info' };
let news = {{ (site.news or [])|tojson }};
function esc(s) { const d = document.createElement('div'); d.textContent = s == null ? '' : s; return d.innerHTML; }
function render() {
  const el = document.getElementById('news');
  el.innerHTML = news.map((n, i) => `
    <div class="card" style="margin-bottom:10px">
      <div class="row">
        <input style="flex:1" placeholder="Título" value="${esc(n.title)}" oninput="news[${i}].title=this.value">
        <input type="date" value="${esc(n.date)}" oninput="news[${i}].date=this.value">
        <select onchange="news[${i}].tag=this.value">${TAGS.map(t => `<option value="${t}" ${t === (n.tag || '') ? 'selected' : ''}>${TAG_LABEL[t]}</option>`).join('')}</select>
        <label style="margin:0"><input type="checkbox" ${n.pinned ? 'checked' : ''} onchange="news[${i}].pinned=this.checked"> fixada</label>
        <button class="secondary small" onclick="move(${i},-1)" title="Subir">↑</button>
        <button class="secondary small" onclick="move(${i},1)" title="Descer">↓</button>
        <button class="danger small" onclick="news.splice(${i},1);render()">Remover</button>
      </div>
      <textarea rows="3" style="width:100%;margin-top:8px" placeholder="Texto" oninput="news[${i}].body=this.value">${esc(n.body)}</textarea>
    </div>`).join('') || '<div class="muted">Nenhuma notícia.</div>';
}
function move(i, d) { const j = i + d; if (j < 0 || j >= news.length) return; [news[i], news[j]] = [news[j], news[i]]; render(); }
function addNews() { news.unshift({ title: '', date: new Date().toISOString().slice(0, 10), tag: 'update', body: '' }); render(); }
async function save() {
  await api('api/site', {
    serverName: document.getElementById('serverName').value,
    description: document.getElementById('description').value,
    tags: document.getElementById('tags').value.split(','),
    news,
  });
  toast('Publicado.');
}
render();
</script>
{% endblock %}
"""

app.jinja_loader = DictLoader({
    "base.html": BASE, "tree.html": TREE_MACRO, "dashboard.html": DASHBOARD,
    "profile.html": PROFILE, "draft.html": DRAFT, "site.html": SITE,
})


def main():
    pub.init(PATHS)
    cleanup_stale_uploads()
    from waitress import serve
    # Uploads chegam em pedaços de 32MB; o padrão do waitress (1GB) basta,
    # mas o buffer em disco dele precisa caber no /tmp do container.
    serve(app, host="127.0.0.1", port=int(os.environ.get("UMU_ADMIN_PORT", "8787")),
          threads=8, max_request_body_size=MAX_BODY)


MAX_BODY = 128 * 1024 * 1024

if __name__ == "__main__":
    main()
