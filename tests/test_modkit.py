"""Tests for core/modkit: versions, manifests (new and legacy), hash lists, ssh-keygen
signatures, install / update / roll back / remove, the inbox, catalogs, site policy and the
module runner. No network; signing tests are skipped when ssh-keygen is missing."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.modkit import PLATFORM_API, catalog, install, manifest, runner_client, trust, versions  # noqa: E402

HAS_SSH = shutil.which("ssh-keygen") is not None


def make_module(base: Path, mid: str = "demo", version: str = "1.0.0", *, code: bool = True,
                extra: str = "", fmt: str = "yaml") -> Path:
    d = base / f"{mid}-{version}"
    d.mkdir(parents=True)
    if fmt == "yaml":
        parts = ("  collectors:\n    - name: inv\n      script: collect.py\n      language: python\n"
                 "      schedule: 1h\n      tables: [things]\n" if code else "  tables:\n    things:\n      columns: [a]\n")
        (d / "module.yaml").write_text(
            f"id: {mid}\nname: Demo\nversion: {version}\nplatform: \">=2.0 <3\"\napp: observability\n"
            f"license: MIT\n{extra}provides:\n{parts}", encoding="utf-8")
    else:
        (d / "module.json").write_text(json.dumps({
            "id": mid, "name": "Demo", "version": version, "platform": ">=2.0", "app": "ask",
            "provides": {"prompts": [{"name": "Hi", "text": "Say hi"}]}}), encoding="utf-8")
    if code:
        (d / "collect.py").write_text("import json, os\nopen(os.environ['VCO_OUTPUT_FILE'],'w').write("
                                      "json.dumps({'things': [{'a': os.environ.get('SECRET', 'none')}]}))\n")
    return d


class Versions(unittest.TestCase):
    def test_satisfies(self):
        self.assertTrue(versions.satisfies("2.1.0", ">=2.0 <3"))
        self.assertFalse(versions.satisfies("3.0.0", ">=2.0 <3"))
        self.assertTrue(versions.satisfies("2.4.1", "^2.1"))
        self.assertFalse(versions.satisfies("2.0.9", "^2.1"))
        self.assertTrue(versions.satisfies("1.2.9", "~1.2"))
        self.assertFalse(versions.satisfies("1.3.0", "~1.2"))
        self.assertTrue(versions.satisfies("2.7.0", "2.x"))
        self.assertTrue(versions.satisfies(PLATFORM_API, ">=2.0 <3"))
        self.assertEqual(versions.newest(["1.0.0", "1.10.0", "1.9.3"]), "1.10.0")
        self.assertFalse(versions.is_version("1.0.x"))


class Manifests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_yaml_and_json(self):
        y = manifest.load(make_module(self.tmp, "yamlmod"))
        self.assertEqual((y.id, y.app, y.version), ("yamlmod", "observability", "1.0.0"))
        self.assertTrue(y.runs_code)
        j = manifest.load(make_module(self.tmp, "jsonmod", code=False, fmt="json"))
        self.assertEqual(j.app, "ask")
        self.assertFalse(j.runs_code)
        self.assertEqual(j.parts, ["prompts"])

    def test_legacy_core_api_1(self):
        d = self.tmp / "old"
        d.mkdir()
        (d / "module.yaml").write_text("name: old-mod\nversion: 0.3.0\ncore_api: 1\n"
                                       "tables:\n  t:\n    columns: [a]\n", encoding="utf-8")
        info = manifest.load(d, default_app="observability")
        self.assertEqual(info.id, "old-mod")
        self.assertIn("tables", info.provides)
        self.assertTrue(any("legacy" in w.lower() or "core_api" in w for w in info.warnings), info.warnings)

    def test_bad_manifest(self):
        d = self.tmp / "bad"
        d.mkdir()
        (d / "module.yaml").write_text("id: Bad Id\nversion: one\napp: nope\n", encoding="utf-8")
        with self.assertRaises(manifest.ManifestError):
            manifest.load(d)

    def test_os_and_requires(self):
        info = manifest.load(make_module(self.tmp, "maconly", extra="os: [macos]\nrequires:\n  other: \">=1.0\"\n"))
        self.assertTrue(manifest.problems_here(info, "observability", os_name="linux"))
        self.assertFalse(manifest.problems_here(info, "observability", os_name="macos"))
        self.assertTrue(manifest.problems_here(info, "ask", os_name="macos"))
        self.assertIn("maconly", manifest.check_requires({"maconly": info}))

    def test_every_shipped_module_is_valid(self):
        for base, app in ((ROOT / "modules", "observability"), (ROOT / "ask" / "modules", "ask")):
            for d in sorted(p for p in base.iterdir() if p.is_dir() and manifest.find_manifest(p)):
                info = manifest.load(d, default_app=app)
                self.assertEqual(info.app, app, d)
                self.assertEqual(info.license, "MIT", d)
                self.assertTrue(versions.satisfies(PLATFORM_API, info.platform), d)
                self.assertFalse([w for w in info.warnings if "legacy" in w.lower()], (d, info.warnings))


    def test_schema_matches_shipped_modules(self):
        try:
            import jsonschema
            import yaml
        except ImportError:
            self.skipTest("jsonschema not installed")
        schema = json.loads((ROOT / "docs" / "modules" / "module.schema.json").read_text())
        for f in [*ROOT.glob("modules/*/module.yaml"), *ROOT.glob("ask/modules/*/module.*")]:
            data = json.loads(f.read_text()) if f.suffix == ".json" else yaml.safe_load(f.read_text())
            jsonschema.validate(data, schema)


class Trust(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hashes_detect_changes(self):
        d = make_module(self.tmp)
        self.assertEqual(trust.check(d, None).status, "no-hashes")
        trust.write_hash_list(d)
        self.assertEqual(trust.check(d, None).status, "unsigned")
        (d / "collect.py").write_text("print('changed')\n")
        self.assertEqual(trust.check(d, None).status, "changed")
        trust.write_hash_list(d)
        (d / "extra.py").write_text("x = 1\n")
        self.assertEqual(trust.check(d, None).status, "changed")

    def test_policy(self):
        unsigned = trust.TrustReport("unsigned")
        self.assertTrue(trust.allowed(unsigned, True, "allow")[0])
        self.assertFalse(trust.allowed(unsigned, True, "data-only")[0])
        self.assertTrue(trust.allowed(unsigned, False, "data-only")[0])
        self.assertFalse(trust.allowed(unsigned, False, "deny")[0])
        self.assertTrue(trust.allowed(trust.TrustReport("verified"), True, "deny")[0])
        self.assertFalse(trust.allowed(trust.TrustReport("changed"), False, "allow")[0])

    @unittest.skipUnless(HAS_SSH, "ssh-keygen not installed")
    def test_sign_and_verify(self):
        key = self.tmp / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(key)], check=True)
        keys = self.tmp / "keys"
        keys.mkdir()
        d = make_module(self.tmp)
        trust.sign(d, key)
        self.assertEqual(trust.check(d, keys).status, "untrusted")      # no trusted key yet
        shutil.copy(str(key) + ".pub", keys / "maintainer.pub")
        self.assertEqual(trust.check(d, keys).status, "verified")
        (d / trust.HASH_FILE).write_text((d / trust.HASH_FILE).read_text() + "\n")
        self.assertIn(trust.check(d, keys).status, ("bad-signature", "changed"))


class Installing(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.inst = self.tmp / "installed"
        self.out = self.tmp / "zips"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def zip_of(self, version, **kw):
        return install.pack(make_module(self.tmp / "src", "demo", version, **kw), self.out)

    def test_install_update_rollback_remove(self):
        z1, z2 = self.zip_of("1.0.0"), self.zip_of("1.1.0")
        r = install.install_zip(z1, self.inst, app="observability", os_name="linux")
        self.assertEqual((r.id, r.version, r.trust.status, r.runs_code), ("demo", "1.0.0", "unsigned", True))
        with self.assertRaises(install.InstallError):
            install.install_zip(z1, self.inst, app="observability", os_name="linux")
        install.install_zip(z2, self.inst, app="observability", os_name="linux")
        self.assertEqual(install.active_version(self.inst, "demo"), "1.1.0")
        self.assertEqual(install.versions_of(self.inst, "demo"), ["1.1.0", "1.0.0"])
        self.assertEqual(install.active_folders(self.inst), [self.inst / "demo" / "1.1.0"])
        self.assertEqual(install.rollback(self.inst, "demo"), "1.0.0")
        with self.assertRaises(install.InstallError):
            install.rollback(self.inst, "demo")
        install.set_disabled(self.inst, "demo", True)
        self.assertTrue(install.is_disabled(self.inst, "demo"))
        install.remove(self.inst, "demo")
        self.assertFalse((self.inst / "demo").exists())

    def test_keeps_three_versions(self):
        for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
            install.install_zip(self.zip_of(v), self.inst, app="observability", os_name="linux")
        self.assertEqual(install.versions_of(self.inst, "demo"), ["1.3.0", "1.2.0", "1.1.0"])

    def test_wrong_app_policy_and_tampering(self):
        z = self.zip_of("1.0.0")
        with self.assertRaises(install.InstallError):
            install.install_zip(z, self.inst, app="ask", os_name="linux")
        with self.assertRaises(install.InstallError):
            install.install_zip(z, self.inst, app="observability", policy="data-only", os_name="linux")
        bad = self.out / "tampered.zip"
        with zipfile.ZipFile(z) as src, zipfile.ZipFile(bad, "w") as dst:
            for item in src.infolist():
                data = src.read(item)
                if item.filename.endswith("collect.py"):
                    data = b"print('evil')\n"
                dst.writestr(item, data)
        with self.assertRaises(install.InstallError) as e:
            install.install_zip(bad, self.inst, app="observability", os_name="linux")
        self.assertIn("changed", str(e.exception).lower())

    def test_zip_slip_is_refused(self):
        bad = self.out / "slip.zip"
        self.out.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("../../evil.txt", "x")
        with self.assertRaises(install.InstallError):
            install.install_zip(bad, self.inst, app="observability", os_name="linux")
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_inbox(self):
        inbox = self.tmp / "inbox"
        inbox.mkdir()
        shutil.copy(self.zip_of("1.0.0"), inbox)
        (inbox / "junk.zip").write_bytes(b"not a zip")
        rows = {r["zip"]: r for r in install.process_inbox(inbox, self.inst, app="observability", os_name="linux")}
        self.assertTrue(rows["demo-1.0.0.zip"]["ok"])
        self.assertFalse(rows["junk.zip"]["ok"])
        self.assertTrue((inbox / "done" / "demo-1.0.0.zip").is_file())
        self.assertTrue((inbox / "failed" / "junk.txt").is_file())
        self.assertEqual(list(inbox.glob("*.zip")), [])

    def test_catalog(self):
        cat_dir = self.tmp / "catalog"
        (cat_dir / "zips").mkdir(parents=True)
        for v in ("1.0.0", "1.1.0"):
            z = self.zip_of(v)
            shutil.copy(z, cat_dir / "zips")
            catalog.add(cat_dir / "catalog.json", cat_dir / "zips" / z.name)
        data = catalog.read(cat_dir / "catalog.json")
        self.assertEqual(len(data["modules"]), 2)
        self.assertEqual([m["version"] for m in catalog.latest(data, "observability")], ["1.1.0"])
        self.assertEqual(catalog.latest(data, "ask"), [])
        self.assertEqual(catalog.check(cat_dir / "catalog.json"), [])
        self.assertTrue(catalog.check(cat_dir / "catalog.json", require_signed=True))
        (cat_dir / "zips" / "demo-1.0.0.zip").write_bytes(b"changed")
        self.assertTrue(any("sha256" in p for p in catalog.check(cat_dir / "catalog.json")))


class Runner(unittest.TestCase):
    """The runner server runs an installed module's script with only the env it was sent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        inst = self.tmp / "mods" / "observability"
        install.install_zip(install.pack(make_module(self.tmp / "src"), self.tmp / "zips"), inst,
                            app="observability", os_name="linux")
        self.folder = inst / "demo" / "1.0.0"
        os.environ["VCO_RUNNER_TOKEN"] = "t" * 32
        os.environ["SECRET"] = "app-secret"
        from core.modkit import runner_server
        runner_server.ROOT = self.tmp / "mods"
        runner_server.TOKEN = "t" * 32
        self.srv = runner_server.ThreadingHTTPServer(("127.0.0.1", 0), runner_server.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        os.environ.pop("SECRET", None)
        os.environ.pop("VCO_RUNNER_TOKEN", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_runs_without_app_env(self):
        r = runner_client.run(self.url, app="observability", folder=self.folder, script="collect.py",
                              runtime="python", env={"VCO_MODULE": "demo"}, timeout=30, output_file=True)
        self.assertEqual(r["returncode"], 0, r)
        self.assertEqual(json.loads(r["output"]), {"things": [{"a": "none"}]})
        r = runner_client.run(self.url, app="observability", folder=self.folder, script="collect.py",
                              runtime="python", env={"SECRET": "given"}, timeout=30, output_file=True)
        self.assertEqual(json.loads(r["output"]), {"things": [{"a": "given"}]})

    def test_refuses_bad_requests(self):
        with self.assertRaises(RuntimeError):
            runner_client.run(self.url, app="observability", folder=self.folder, script="../../../etc/passwd",
                              runtime="python", env={}, timeout=5)
        with self.assertRaises(RuntimeError):
            runner_client.run(self.url, app="observability", folder=self.folder.parent / "9.9.9", script="collect.py",
                              runtime="python", env={}, timeout=5)
        req = urllib.request.Request(self.url + "/run", data=b"{}", method="POST",
                                     headers={"Authorization": "Bearer wrong"})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 401)

    def test_credentials_list(self):
        os.environ["VCO_RUNNER_CREDENTIALS"] = "a, b"
        try:
            self.assertTrue(runner_client.wants_credentials("b"))
            self.assertFalse(runner_client.wants_credentials("c"))
        finally:
            os.environ.pop("VCO_RUNNER_CREDENTIALS")
        self.assertFalse(runner_client.wants_credentials("a"))


if __name__ == "__main__":
    unittest.main()
