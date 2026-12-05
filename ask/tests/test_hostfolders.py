"""Local folders (app/hostfolders.py): path translation and the folder picker. No Docker needed."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import hostfolders


class HostFolders(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.share = base / "host1"            # stands in for /host/1
        (self.share / "Obsidian" / "Work").mkdir(parents=True)
        (self.share / "Obsidian" / ".obsidian").mkdir()
        (self.share / "Obsidian" / "a.md").write_text("# A")
        (self.share / "Obsidian" / "b.pdf").write_bytes(b"%PDF")
        self.knowledge = base / "knowledge"
        self.knowledge.mkdir()
        host = "/Users/me/Library/Mobile Documents"
        rows = [{"key": "share1", "label": "Mobile Documents", "host": host, "container": str(self.share),
                 "setting": "ASK_SHARE_1"},
                {"key": "knowledge", "label": "ask-knowledge", "host": "", "container": str(self.knowledge),
                 "setting": "./ask-knowledge"}]
        for r in rows:
            r["exists"] = True
            r["path"] = r["host"] or r["container"]
        self.host = host
        self.p1 = mock.patch.object(hostfolders, "roots", lambda: [dict(r) for r in rows])
        self.p2 = mock.patch.dict(os.environ, {"ASK_HOST_HOME": "/Users/me"})
        self.p1.start(); self.p2.start()

    def tearDown(self):
        self.p1.stop(); self.p2.stop(); self.tmp.cleanup()

    def test_to_container(self):
        self.assertEqual(hostfolders.to_container(self.host + "/Obsidian"), str(self.share) + "/Obsidian")
        self.assertEqual(hostfolders.to_container('"' + self.host + '/Obsidian/"'), str(self.share) + "/Obsidian")
        self.assertEqual(hostfolders.to_container("~/Library/Mobile Documents/Obsidian"), str(self.share) + "/Obsidian")
        self.assertEqual(hostfolders.to_container("/knowledge/x"), "/knowledge/x")      # not a host path: unchanged
        self.assertEqual(hostfolders.to_container(self.host + "Extra"), self.host + "Extra")  # prefix but not a folder of it

    def test_to_display(self):
        self.assertEqual(hostfolders.to_display(str(self.share) + "/Obsidian"), self.host + "/Obsidian")
        self.assertEqual(hostfolders.to_display(str(self.knowledge) + "/x"), str(self.knowledge) + "/x")

    def test_browse(self):
        d = hostfolders.browse(self.host + "/Obsidian")
        self.assertEqual(d["path"], self.host + "/Obsidian")
        self.assertEqual([x["name"] for x in d["dirs"]], ["Work"])              # .obsidian hidden
        self.assertEqual(d["dirs"][0]["path"], self.host + "/Obsidian/Work")
        self.assertEqual(d["files"]["md"], 1)
        self.assertEqual(d["files"]["pdf"], 1)
        self.assertEqual(d["parent"], self.host)
        self.assertIsNone(hostfolders.browse(self.host)["parent"])               # top of a root
        self.assertIn(".obsidian", [x["name"] for x in hostfolders.browse(self.host + "/Obsidian", True)["dirs"]])

    def test_browse_roots_and_refusals(self):
        self.assertEqual(len(hostfolders.browse("")["roots"]), 2)
        with self.assertRaises(LookupError):
            hostfolders.browse("/Users/me/Elsewhere")                             # not shared
        with self.assertRaises(LookupError):
            hostfolders.browse(self.tmp.name)                                     # exists, but outside every root
        with self.assertRaises(LookupError):
            hostfolders.browse(self.host + "/Obsidian/../../..")                  # climbs out of the root

    def test_explain_missing(self):
        self.assertIn("ASK_SHARE_1..4", hostfolders.explain_missing("/Users/me/Elsewhere"))
        self.assertIn("does not exist in the container", hostfolders.explain_missing(self.host + "/Nope"))


if __name__ == "__main__":
    unittest.main()
