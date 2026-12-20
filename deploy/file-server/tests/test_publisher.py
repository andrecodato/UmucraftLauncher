"""Testes do publisher. Rodar da raiz do repo:

    python3 -m unittest discover -s deploy/file-server/tests -v

Só stdlib — não precisa de venv nem do servidor.
"""
import hashlib
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import publisher as pub  # noqa: E402

INSTANCE = {
    "id": "1.21.1", "type": "release", "mainClass": "net.neoforged.Main", "libraries": [],
    "javaVersion": {"majorVersion": 21},
    "launcher": {
        "loaderVersion": {"type": "NeoForge", "version": "21.1.200"},
        "mods": [
            {"name": "Create", "version": "0.5", "file": "create-0.5.jar"},
            {"name": "JEI", "version": "19.0", "file": "jei-19.0.jar"},
        ],
    },
}


def make_pack(root: Path, mods: dict, extras: dict | None = None, instance: dict | None = INSTANCE) -> Path:
    (root / "mods").mkdir(parents=True, exist_ok=True)
    for name, content in mods.items():
        (root / "mods" / name).write_bytes(content)
    for rel, content in (extras or {}).items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    if instance is not None:
        (root / "instance.json").write_text(json.dumps(instance))
    return root


def zip_dir(src: Path, dest: Path, wrapper: str = "") -> Path:
    with zipfile.ZipFile(dest, "w") as zf:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                zf.write(p, arcname=wrapper + p.relative_to(src).as_posix())
    return dest


class PublisherTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        os.environ.pop("UMU_KEEP_RELEASES", None)
        self.paths = pub.Paths(root=self.tmp / "root", public_base_url="https://cdn.test")
        pub.init(self.paths)

    def tearDown(self):
        self._tmp.cleanup()

    def manifest(self, channel="stable"):
        return json.loads(self.paths.manifest(channel).read_text())

    def pack(self, name, mods, extras=None, instance=INSTANCE):
        return make_pack(self.tmp / name, mods, extras, instance)


class TestReleases(PublisherTestCase):
    def test_publish_creates_objects_index_and_manifest(self):
        tree = self.pack("p1", {"create-0.5.jar": b"create", "jei-19.0.jar": b"jei"},
                         {"config/a.toml": b"a=1", "options.txt": b"fov:70"})
        meta = pub.publish_tree(self.paths, "Main", tree, channel="stable")
        m = self.manifest()["profiles"]["Main"]

        self.assertEqual(m["releaseId"], meta["id"])
        self.assertEqual(m["loader"], "neoforge")
        self.assertEqual(m["loaderVersion"], "21.1.200")
        self.assertEqual(m["javaMajor"], 21)
        self.assertTrue(m["filesIndexUrl"].startswith("https://cdn.test/profiles/Main/releases/"))
        self.assertEqual(m["objectsBaseUrl"], "https://cdn.test/objects")

        index_path = self.paths.release_dir("Main", meta["id"]) / "files.json"
        self.assertEqual(hashlib.sha1(index_path.read_bytes()).hexdigest(), m["filesIndexSha1"])
        index = json.loads(index_path.read_text())
        by_path = {f["path"]: f for f in index["files"]}
        self.assertEqual(set(by_path), {"mods/create-0.5.jar", "mods/jei-19.0.jar", "config/a.toml", "options.txt"})
        self.assertEqual(by_path["mods/jei-19.0.jar"]["kind"], "mod")
        self.assertEqual(by_path["options.txt"]["kind"], "extra")
        for f in index["files"]:
            obj = self.paths.object_path(f["sha1"])
            self.assertTrue(obj.exists())
            self.assertEqual(oct(obj.stat().st_mode & 0o777), "0o644")  # nginx precisa ler
        self.assertEqual(list(self.paths.release_dir("Main", meta["id"]).glob("*.zip")), [])

    def test_only_new_files_become_new_objects(self):
        pub.publish_tree(self.paths, "Main", self.pack("p1", {"a.jar": b"a", "b.jar": b"b"}), channel="stable")
        meta = pub.publish_tree(self.paths, "Main", self.pack("p2", {"a.jar": b"a", "c.jar": b"c"}), channel="stable")
        self.assertEqual(meta["stats"]["newObjects"], 1)

    def test_beta_falls_back_to_stable_and_rollback(self):
        r1 = pub.publish_tree(self.paths, "Main", self.pack("p1", {"a.jar": b"a"}), channel="stable")
        self.assertEqual(self.manifest("beta")["profiles"]["Main"]["releaseId"], r1["id"])

        r2 = pub.publish_tree(self.paths, "Main", self.pack("p2", {"a.jar": b"a2"}), channel="beta")
        self.assertEqual(self.manifest("stable")["profiles"]["Main"]["releaseId"], r1["id"])
        self.assertEqual(self.manifest("beta")["profiles"]["Main"]["releaseId"], r2["id"])

        with pub.publish_lock(self.paths):
            pub.activate(self.paths, "Main", r2["id"], "stable")   # promover
            pub.activate(self.paths, "Main", None, "beta")
        self.assertEqual(self.manifest()["profiles"]["Main"]["releaseId"], r2["id"])

        with pub.publish_lock(self.paths):
            pub.activate(self.paths, "Main", r1["id"], "stable")   # rollback
        self.assertEqual(self.manifest()["profiles"]["Main"]["releaseId"], r1["id"])

    def test_site_metadata_survives_publish(self):
        site = pub.load_site(self.paths)
        site["news"] = [{"title": "Oi", "body": "x"}]
        site["profiles"]["Main"] = {"host": "mc.test", "port": 25570}
        pub.save_site(self.paths, site)
        pub.publish_tree(self.paths, "Main", self.pack("p1", {"a.jar": b"a"}), channel="stable")
        m = self.manifest()
        self.assertEqual(m["news"][0]["title"], "Oi")
        self.assertEqual(m["profiles"]["Main"]["host"], "mc.test")
        self.assertEqual(m["profiles"]["Main"]["port"], 25570)

    def test_pack_without_instance_inherits_loader(self):
        pub.publish_tree(self.paths, "Main", self.pack("p1", {"a.jar": b"a"}), channel="stable")
        pub.publish_tree(self.paths, "Main", self.pack("p2", {"a.jar": b"b"}, instance=None), channel="stable")
        m = self.manifest()["profiles"]["Main"]
        self.assertEqual(m["loader"], "neoforge")
        self.assertEqual(m["minecraftVersion"], "1.21.1")

    def test_invalid_instance_json_is_an_error(self):
        tree = self.pack("p1", {"a.jar": b"a"}, instance={"foo": 1})
        with self.assertRaises(pub.PublishError):
            pub.publish_tree(self.paths, "Main", tree, channel="stable")

    def test_rejects_bad_profile_names(self):
        for bad in ("../x", ".hidden", "a/b", "", "x" * 80, ".::TMPNAME:1"):
            with self.assertRaises(pub.PublishError, msg=bad):
                pub.validate_profile_name(bad)


class TestGC(PublisherTestCase):
    def test_gc_keeps_pinned_and_recent_and_drops_orphan_objects(self):
        os.environ["UMU_KEEP_RELEASES"] = "2"
        self.paths = pub.Paths(root=self.tmp / "root", public_base_url="https://cdn.test")
        r1 = pub.publish_tree(self.paths, "Main", self.pack("p1", {"a.jar": b"only-in-r1"}), channel="stable")
        r2 = pub.publish_tree(self.paths, "Main", self.pack("p2", {"a.jar": b"r2"}), channel="beta")
        r3 = pub.publish_tree(self.paths, "Main", self.pack("p3", {"a.jar": b"r3"}), channel="beta")
        r4 = pub.publish_tree(self.paths, "Main", self.pack("p4", {"a.jar": b"r4"}), channel="beta")
        ids = {r["id"] for r in pub.list_releases(self.paths, "Main")}
        # r1 é o estável (fixado), r3/r4 são as 2 mais recentes; r2 sai.
        self.assertEqual(ids, {r1["id"], r3["id"], r4["id"]})
        self.assertFalse(self.paths.release_dir("Main", r2["id"]).exists())
        self.assertFalse(self.paths.object_path(hashlib.sha1(b"r2").hexdigest()).exists())
        self.assertTrue(self.paths.object_path(hashlib.sha1(b"only-in-r1").hexdigest()).exists())
        self.assertTrue((self.paths.release_dir("Main", r3["id"]) / "files.json").exists())

class TestDrafts(PublisherTestCase):
    def test_upload_zip_with_wrapper_preview_and_publish(self):
        pub.publish_tree(self.paths, "Main", self.pack("p1", {"create-0.5.jar": b"c5", "jei-19.0.jar": b"j"}),
                         channel="stable")
        inst = json.loads(json.dumps(INSTANCE))
        inst["launcher"]["mods"] = [
            {"name": "Create", "version": "0.6", "file": "create-0.6.jar"},
            {"name": "Sodium", "version": "1", "file": "sodium.jar"},
        ]
        src = self.pack("p2", {"create-0.6.jar": b"c6", "sodium.jar": b"s"}, {"config/x.toml": b"x"}, inst)
        (src / "saves" / "w").mkdir(parents=True)
        (src / "saves" / "w" / "level.dat").write_bytes(b"nope")
        z = zip_dir(src, self.tmp / "upload.zip", wrapper="My Pack/")

        draft = pub.create_draft(self.paths, "Main", z, original_name="modpack.zip")
        diff = draft["diff"]["stable"]
        self.assertEqual(diff["added"], ["Sodium"])
        self.assertEqual(diff["removed"], ["JEI"])
        self.assertEqual([u["name"] for u in diff["updated"]], ["Create"])
        self.assertEqual(diff["updated"][0]["to"], "0.6")
        self.assertEqual(diff["extrasAdded"], 1)
        self.assertFalse(draft["sameAs"]["stable"])

        meta = pub.publish_draft(self.paths, "Main", draft["id"], channel="stable", notes="Create 0.6")
        index = pub.load_files_index(self.paths, "Main", meta["id"])
        paths_in_index = {f["path"] for f in index["files"]}
        self.assertNotIn("saves/w/level.dat", paths_in_index)
        self.assertIn("mods/sodium.jar", paths_in_index)
        self.assertIsNone(pub.load_draft(self.paths, "Main", draft["id"]))
        self.assertEqual(pub.load_release(self.paths, "Main", meta["id"])["notes"], "Create 0.6")

    def test_identical_pack_is_flagged_in_preview(self):
        src = self.pack("p1", {"a.jar": b"a"}, {"config/x.toml": b"x"})
        pub.publish_tree(self.paths, "Main", src, channel="stable")
        draft = pub.create_draft(self.paths, "Main", zip_dir(src, self.tmp / "same.zip", wrapper="W/"))
        self.assertTrue(draft["sameAs"]["stable"])
        self.assertEqual(draft["diff"]["stable"]["downloadBytes"], 0)

    def test_zip_slip_is_ignored(self):
        z = self.tmp / "evil.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("mods/ok.jar", b"ok")
            zf.writestr("../../etc/evil", b"x")
            zf.writestr("/abs/evil", b"x")
            zf.writestr("C:/win/evil", b"x")
        out = self.tmp / "out"
        out.mkdir()
        self.assertEqual(pub.extract_pack_zip(z, out), 1)
        self.assertEqual([p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()], ["mods/ok.jar"])

    def test_not_a_zip(self):
        bad = self.tmp / "bad.zip"
        bad.write_bytes(b"not a zip")
        with self.assertRaises(pub.PublishError):
            pub.create_draft(self.paths, "Main", bad)


if __name__ == "__main__":
    unittest.main()
