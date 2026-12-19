"""Teste ponta a ponta do painel (Flask test client). Precisa de flask:
pula sozinho se não estiver instalado. No servidor:

    /srv/umucraft/venv/bin/python3 -m unittest discover -s deploy/file-server/tests
"""
import importlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

try:
    import flask  # noqa: F401
except ImportError:  # pragma: no cover
    flask = None

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent / "admin"))

H = {"X-Umu-Admin": "1"}
PREFIX = {"X-Forwarded-Prefix": "/admin"}


def pack_zip(mods: dict, extras: dict | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in mods.items():
            zf.writestr(f"Pack/mods/{name}", data)
        for name, data in (extras or {}).items():
            zf.writestr(f"Pack/{name}", data)
        zf.writestr("Pack/instance.json", json.dumps({
            "id": "1.21.1", "launcher": {"loaderVersion": {"type": "NeoForge", "version": "21.1.1"},
                                         "mods": [{"name": n, "file": n, "version": "1"} for n in mods]}}))
    return buf.getvalue()


@unittest.skipIf(flask is None, "flask não instalado")
class TestAdmin(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        os.environ["UMU_ROOT"] = self._tmp.name
        os.environ["UMU_STAGING_DIR"] = str(Path(self._tmp.name) / "staging" / "profiles")
        os.environ["UMU_PUBLIC_BASE_URL"] = "https://cdn.test"
        import publisher
        importlib.reload(publisher)
        import app as admin_app
        self.mod = importlib.reload(admin_app)
        self.pub = self.mod.pub
        self.pub.init(self.mod.PATHS)
        self.c = self.mod.app.test_client()

    def tearDown(self):
        self._tmp.cleanup()

    def post(self, url, body=None, headers=H):
        return self.c.post(url, json=body or {}, headers=headers)

    def wait(self, job_id):
        for _ in range(200):
            j = self.c.get(f"/api/jobs/{job_id}").get_json()["job"]
            if j["status"] in ("done", "error"):
                return j
            time.sleep(0.05)
        self.fail("job não terminou")

    def upload(self, profile, data: bytes, chunk=7):
        r = self.post("/api/uploads", {"profile": profile, "size": len(data), "filename": "modpack.zip"})
        self.assertEqual(r.status_code, 200, r.get_json())
        uid = r.get_json()["id"]
        # pedaço fora de ordem é recusado com o offset certo
        r = self.c.put(f"/api/uploads/{uid}?offset=5", data=b"x", headers=H)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["offset"], 0)
        off = 0
        while off < len(data):
            r = self.c.put(f"/api/uploads/{uid}?offset={off}", data=data[off:off + chunk], headers=H)
            self.assertEqual(r.status_code, 200, r.get_json())
            off = r.get_json()["offset"]
        r = self.post(f"/api/uploads/{uid}/finish")
        job = self.wait(r.get_json()["job"])
        self.assertEqual(job["status"], "done", job)
        return job["result"]["redirect"]

    def test_full_flow(self):
        # CSRF: sem o header, nada muda
        self.assertEqual(self.post("/api/profiles", {"name": "Main"}, headers={}).status_code, 403)

        r = self.post("/api/profiles", {"name": "Main", "host": "mc.test", "port": "25570"})
        self.assertEqual(r.get_json()["redirect"], "p/Main")

        redirect = self.upload("Main", pack_zip({"a.jar": b"a", "b.jar": b"b"}, {"config/x.toml": b"x"}))
        self.assertTrue(redirect.startswith("p/Main/draft/"))
        page = self.c.get("/" + redirect, headers=PREFIX)
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("2 adicionados", html)
        self.assertIn('"/admin/"', html)  # BASE do JS respeita o prefixo do nginx

        did = redirect.rsplit("/", 1)[1]
        r = self.post(f"/api/p/Main/draft/{did}/publish", {"channel": "beta", "notes": "teste"})
        self.assertEqual(self.wait(r.get_json()["job"])["status"], "done")

        paths = self.mod.PATHS
        stable = json.loads(paths.manifest("stable").read_text())
        beta = json.loads(paths.manifest("beta").read_text())
        self.assertNotIn("releaseId", stable["profiles"]["Main"])  # nada no estável ainda
        rid = beta["profiles"]["Main"]["releaseId"]
        self.assertEqual(stable["profiles"]["Main"]["host"], "mc.test")
        self.assertEqual(stable["profiles"]["Main"]["port"], 25570)

        # promover
        self.assertTrue(self.post("/api/p/Main/activate", {"release": rid, "channel": "stable"}).get_json()["ok"])
        self.assertTrue(self.post("/api/p/Main/activate", {"release": None, "channel": "beta"}).get_json()["ok"])
        stable = json.loads(paths.manifest("stable").read_text())
        self.assertEqual(stable["profiles"]["Main"]["releaseId"], rid)

        # segundo upload: diff mostra só a mudança
        redirect = self.upload("Main", pack_zip({"a.jar": b"a", "c.jar": b"c"}, {"config/x.toml": b"x"}))
        draft = self.pub.load_draft(paths, "Main", redirect.rsplit("/", 1)[1])
        self.assertEqual(draft["diff"]["stable"]["added"], ["c.jar"])
        self.assertEqual(draft["diff"]["stable"]["removed"], ["b.jar"])
        self.assertEqual(draft["diff"]["stable"]["downloadBytes"], 1)

        for url in ("/", "/p/Main", "/site"):
            self.assertEqual(self.c.get(url, headers=PREFIX).status_code, 200, url)

        # notícias
        r = self.post("/api/site", {"serverName": "Umu", "description": "d", "tags": ["a", " ", "b"],
                                    "news": [{"title": "Oi", "date": "2026-12-19", "tag": "event", "body": "x", "pinned": True},
                                             {"title": "", "body": "ignorada"}]})
        self.assertTrue(r.get_json()["ok"])
        stable = json.loads(paths.manifest("stable").read_text())
        self.assertEqual(stable["tags"], ["a", "b"])
        self.assertEqual(stable["news"], [{"title": "Oi", "date": "2026-12-19", "body": "x", "tag": "event", "pinned": True}])
        self.assertFalse(self.post("/api/site", {"news": [{"title": "x", "date": "19/12"}]}).get_json()["ok"])

        # gc e remoção de perfil
        self.assertTrue(self.post("/api/gc").get_json()["ok"])
        self.assertFalse(self.post("/api/p/Main/delete", {"confirm": "errado"}).get_json()["ok"])
        self.assertTrue(self.post("/api/p/Main/delete", {"confirm": "Main"}).get_json()["ok"])
        self.assertNotIn("Main", json.loads(paths.manifest("stable").read_text())["profiles"])

    def test_bad_inputs(self):
        self.post("/api/profiles", {"name": "Main"})
        self.assertEqual(self.post("/api/profiles", {"name": "../x"}).status_code, 400)
        self.assertEqual(self.post("/api/uploads", {"profile": "Nope", "size": 10, "filename": "a.zip"}).status_code, 404)
        self.assertEqual(self.post("/api/uploads", {"profile": "Main", "size": 10, "filename": "a.rar"}).status_code, 400)
        self.assertEqual(self.post("/api/p/Main/activate", {"release": "../../etc", "channel": "stable"}).status_code, 400)
        self.assertEqual(self.post("/api/p/Main/activate", {"release": None, "channel": "stable"}).status_code, 400)
        self.assertEqual(self.c.get("/p/Main/draft/../../x").status_code, 404)

        # zip inválido vira erro legível no job, não exceção
        r = self.post("/api/uploads", {"profile": "Main", "size": 4, "filename": "a.zip"})
        uid = r.get_json()["id"]
        self.c.put(f"/api/uploads/{uid}?offset=0", data=b"nope", headers=H)
        job = self.wait(self.post(f"/api/uploads/{uid}/finish").get_json()["job"])
        self.assertEqual(job["status"], "error")
        self.assertIn("não é um zip válido", job["error"])


if __name__ == "__main__":
    unittest.main()
