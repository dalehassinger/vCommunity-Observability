"""Obsidian: ask/app/obsidian.py (path rules, note text, never overwrite, obsidian:// link).
Run from the ask/ folder:  python -m unittest tests.test_obsidian -v
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]


def load(root: str, host_root: str, host_vault: str):
    os.environ["ASK_OBSIDIAN_DIR"] = root
    os.environ["ASK_OBSIDIAN_WRITE_HOST"] = host_root
    os.environ["ASK_OBSIDIAN_VAULT_HOST"] = host_vault
    os.environ["ASK_HOST_HOME"] = "/Users/dale"
    spec = importlib.util.spec_from_file_location("obsidian_t", HERE / "app" / "obsidian.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


VAULT = "/Users/dale/Library/Mobile Documents/iCloud~md~obsidian/Documents"


class Obsidian(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.m = load(self.root, VAULT, VAULT)

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_folder_is_vault_notes_and_link(self):
        d = self.m.save({}, "How many VMs? / today", "**Answer** 12", "http://mac:8081/chat/abc", "Saved")
        f = Path(self.root, "Notes", "How many VMs today.md")
        self.assertTrue(f.is_file())
        text = f.read_text()
        self.assertTrue(text.startswith("---\ncreated: "))
        self.assertIn("**Answer** 12", text)
        self.assertIn("[Open in vCommunity Ask](http://mac:8081/chat/abc)", text)
        self.assertEqual(d["path"], VAULT + "/Notes/How many VMs today.md")
        self.assertEqual(d["open"], "obsidian://open?vault=Documents&file=Notes%2FHow%20many%20VMs%20today")

    def test_never_overwrites(self):
        self.m.save({}, "Same", "one")
        self.m.save({}, "Same", "two")
        self.assertIn("one", Path(self.root, "Notes", "Same.md").read_text())
        self.assertIn("two", Path(self.root, "Notes", "Same 2.md").read_text())

    def test_setting_path_changes_folder(self):
        self.m.save({"obsidian_path": VAULT + "/Work/Ask answers"}, "T", "x")
        self.assertTrue(Path(self.root, "Work", "Ask answers", "T.md").is_file())
        self.m.save({"obsidian_path": "Clippings"}, "T", "x")          # relative = inside the vault
        self.assertTrue(Path(self.root, "Clippings", "T.md").is_file())
        self.m.save({"obsidian_path": "~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Tilde"}, "T", "x")
        self.assertTrue(Path(self.root, "Tilde", "T.md").is_file())

    def test_outside_and_dotdot_refused(self):
        for bad in ("/Users/dale/Documents", VAULT + "/../x", "../x", VAULT + "x"):
            with self.assertRaises(RuntimeError, msg=bad):
                self.m.save({"obsidian_path": bad}, "T", "x")

    def test_symlink_out_refused(self):
        out = tempfile.TemporaryDirectory()
        os.symlink(out.name, os.path.join(self.root, "Escape"))
        with self.assertRaises(RuntimeError):
            self.m.save({"obsidian_path": VAULT + "/Escape"}, "T", "x")
        self.assertEqual(os.listdir(out.name), [])
        out.cleanup()

    def test_not_set_up(self):
        m = load(self.root, "", "")
        self.assertFalse(m.configured())
        with self.assertRaises(RuntimeError):
            m.save({}, "T", "x")

    def test_safe_name(self):
        self.assertEqual(self.m.safe_name('a/b:c*?"<>|#^[x]'), "a b c x")
        self.assertEqual(self.m.safe_name("  ...  "), "vCommunity Ask answer")


if __name__ == "__main__":
    unittest.main()
