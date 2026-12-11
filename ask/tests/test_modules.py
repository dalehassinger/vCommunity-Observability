"""Ask modules (ask/app/modules.py): the built-in modules load, Mac-only modules are hidden
elsewhere, on/off is kept, installed zips load with their trust status, prompt packs seed
Saved prompts once, HTTP tools expand ${ENV:-default}, script delivery channels run, and
report-template modules are found.

Run from the ask/ folder:      python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.append(str(HERE.parent / "core"))      # modkit when run from the repository

from app import modules as am   # noqa: E402
from modkit import install      # noqa: E402

BUILTIN = HERE / "modules"


def registry(tmp: Path, host: str = "linux", **kw) -> am.Registry:
    with mock.patch.dict(os.environ, {"VCO_HOST_OS": host}):
        r = am.Registry([BUILTIN], [], tmp / "installed", inbox=tmp / "inbox", keys_dir=tmp / "keys", **kw)
        r.process_inbox()
        r.load()
    return r


class Loading(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_builtins_on_linux(self):
        r = registry(self.tmp)
        ids = set(r.mods)
        for want in ("source-web-site", "source-pdf", "source-openapi", "source-spreadsheet", "source-markdown-repo",
                     "source-x-posts", "tools-drawio", "delivery-email", "delivery-webhook", "reports-print-light",
                     "prompts-vcf-diagrams", "mac-host-agent", "tools-apple-reminders", "delivery-apple-notes"):
            self.assertIn(want, ids)
        self.assertTrue(all(m.trust.status == "built-in" for m in r.mods.values()))
        # Mac-only modules stay listed but are not available on Linux.
        for mac in ("mac-host-agent", "tools-apple-reminders", "delivery-apple-notes", "tools-vcommunity-powershell"):
            self.assertFalse(r.mods[mac].available, mac)
        self.assertIn("web-site", r.sources())
        self.assertNotIn("notes", r.delivery_names())
        self.assertIn("email", r.delivery_names())

    def test_builtins_on_macos(self):
        r = registry(self.tmp, host="macos")
        self.assertTrue(r.mods["tools-apple-reminders"].available)
        self.assertIn("notes", r.delivery_names())
        self.assertFalse(r.mods["delivery-markdown-file"].available)      # off by default

    def test_on_off_is_kept(self):
        r = registry(self.tmp)
        r.set_enabled("source-pdf", False)
        r.set_enabled("delivery-markdown-file", True)
        r2 = registry(self.tmp)
        self.assertFalse(r2.mods["source-pdf"].available)
        self.assertNotIn("pdf", r2.sources())
        self.assertTrue(r2.mods["delivery-markdown-file"].available)

    def test_http_tools_expand_env(self):
        r = registry(self.tmp)
        self.assertIn("drawio=http://drawio-mcp:3001/mcp", r.http_tools().splitlines())
        with mock.patch.dict(os.environ, {"ASK_DRAWIO_MCP_URL": "http://other:9/mcp"}):
            self.assertIn("drawio=http://other:9/mcp", r.http_tools().splitlines())
        self.assertEqual(r.tool_modules().get("drawio"), "tools-drawio")

    def test_prompt_pack_items(self):
        r = registry(self.tmp)
        names = [it["name"] for m, it in r.prompt_items()]
        self.assertIn("VCF two-site diagram", names)
        r.set_enabled("tools-drawio", False)
        r = registry(self.tmp)
        # the prompt pack requires tools-drawio: off module => pack unavailable
        self.assertEqual([it for m, it in r.prompt_items() if m.id == "prompts-vcf-diagrams"], [])

    def test_report_templates(self):
        r = registry(self.tmp)
        keys = [t["key"] for t in r.report_templates()]
        self.assertTrue(any(k.startswith("reports-print-light:") for k in keys), keys)

    def test_installed_zip_and_policy(self):
        src = self.tmp / "src" / "my-prompts"
        src.mkdir(parents=True)
        (src / "module.json").write_text(json.dumps({
            "id": "my-prompts", "name": "My prompts", "version": "1.0.0", "platform": ">=2.0 <3", "app": "ask",
            "provides": {"prompts": [{"name": "Hello", "prompt": "Say hello"}]}}))
        (self.tmp / "inbox").mkdir()
        shutil.copy(install.pack(src, self.tmp / "zips"), self.tmp / "inbox")
        r = registry(self.tmp, policy="data-only")       # data-only allows unsigned modules with no code
        self.assertTrue(r.inbox_results and r.inbox_results[0]["ok"], r.inbox_results)
        m = r.mods["my-prompts"]
        self.assertEqual((m.origin, m.trust.status, m.available), ("installed", "unsigned", True))
        self.assertIn("Hello", [it["name"] for _, it in r.prompt_items()])
        r = registry(self.tmp, policy="deny")
        self.assertFalse(r.mods["my-prompts"].available)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_script_channel(self):
        r = registry(self.tmp)
        r.set_enabled("delivery-markdown-file", True)
        ch = next(d for d in r.delivery() if d["name"] == "markdown-file")
        self.assertFalse(ch["builtin"])
        with mock.patch.dict(os.environ, {"ASK_DATA_DIR": str(self.tmp / "data")}):
            out = am.run_delivery(ch, {"title": "Daily", "markdown": "**hi**", "schedule": "Daily quote"})
        self.assertIn("saved to", out)
        files = list((self.tmp / "data" / "delivered").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn("**hi**", files[0].read_text())

    def test_installed_channel_gets_no_app_secrets(self):
        src = self.tmp / "src" / "deliver-env"
        src.mkdir(parents=True)
        (src / "module.json").write_text(json.dumps({
            "id": "deliver-env", "name": "Env check", "version": "1.0.0", "platform": ">=2.0", "app": "ask",
            "provides": {"delivery": [{"name": "envcheck", "entry": "d.py"}]}}))
        (src / "d.py").write_text("import json, os\nprint(json.dumps({'result': os.environ.get('BRAVE_API_KEY', 'none')}))\n")
        install.install_zip(install.pack(src, self.tmp / "zips"), self.tmp / "installed", app="ask")
        r = registry(self.tmp)
        ch = next(d for d in r.delivery() if d["name"] == "envcheck")
        self.assertEqual(ch["origin"], "installed")
        with mock.patch.dict(os.environ, {"BRAVE_API_KEY": "secret"}):
            self.assertEqual(am.run_delivery(ch, {"title": "x"}), "none")

    def test_failing_channel(self):
        src = self.tmp / "src" / "deliver-bad"
        src.mkdir(parents=True)
        (src / "module.json").write_text(json.dumps({
            "id": "deliver-bad", "name": "Bad", "version": "1.0.0", "platform": ">=2.0", "app": "ask",
            "provides": {"delivery": [{"name": "bad", "title": "Bad", "entry": "d.py"}]}}))
        (src / "d.py").write_text("import sys\nprint('mailbox full', file=sys.stderr)\nsys.exit(3)\n")
        install.install_zip(install.pack(src, self.tmp / "zips"), self.tmp / "installed", app="ask")
        ch = next(d for d in registry(self.tmp).delivery() if d["name"] == "bad")
        with self.assertRaises(RuntimeError) as e:
            am.run_delivery(ch, {})
        self.assertIn("mailbox full", str(e.exception))


if __name__ == "__main__":
    unittest.main()
