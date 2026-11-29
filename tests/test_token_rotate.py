"""rotate_token: new secret, old one dead, nothing else lost (history, limit, files on disk, persisted state)."""
import importlib
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def fresh_module(data_dir):
    os.environ["DATA_DIR"] = data_dir
    os.environ.pop("MONGO_URI", None)
    os.environ.pop("MONGODB_URI", None)
    sys.modules.pop("token_manager", None)
    return importlib.import_module("token_manager")


class RotateTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tm = fresh_module(self.d)

    def make_backup(self, tok, name, data=b"hello"):
        d = os.path.join(self.tm.CACHE_DIR, tok)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name + ".p001.part")
        with open(path, "wb") as fh:
            fh.write(data)
        self.tm.record_backup(tok, name, len(data), [{"name": name + ".p001", "size": len(data), "path": path}], sha256="abc")
        self.tm.mark_part_synced(tok, name, name + ".p001", 777)
        return path

    def test_rotate_keeps_everything(self):
        t = self.tm.create_token("pico", 10240)
        old = t["token"]
        p1 = self.make_backup(old, "20260101_a.tar.gz", b"AAAA")
        self.make_backup(old, "20260102_a.tar.gz", b"BBBBBB")

        n = self.tm.rotate_token("pico")                      # by name
        new = n["token"]
        self.assertNotEqual(old, new)
        self.assertTrue(new.startswith("bk_tok_"))
        self.assertIsNone(self.tm.get_token(old))             # old secret is dead
        g = self.tm.get_token(new)
        self.assertEqual((g["name"], g["limit_mb"]), ("pico", 10240))
        self.assertEqual([b["filename"] for b in g["backups"]], ["20260101_a.tar.gz", "20260102_a.tar.gz"])
        self.assertTrue(all(b["tg_synced"] and b["on_disk"] for b in g["backups"]))   # Telegram state + files kept
        self.assertEqual(g["backups"][0]["parts"][0]["tg_msg_id"], 777)
        newp = g["backups"][0]["parts"][0]["path"]
        self.assertTrue(os.path.exists(newp))
        self.assertIn(new, newp)
        self.assertFalse(os.path.exists(p1))                  # the folder moved, it was not copied
        self.assertFalse(os.path.isdir(os.path.join(self.tm.CACHE_DIR, old)))
        self.assertEqual(len(self.tm.list_tokens()), 1)       # no duplicate record

    def test_rotate_by_token_string_and_unknown(self):
        t = self.tm.create_token("x")
        self.assertIsNotNone(self.tm.rotate_token(t["token"]))
        self.assertIsNone(self.tm.rotate_token("nope"))

    def test_survives_reload(self):
        t = self.tm.create_token("pico")
        self.make_backup(t["token"], "f.tar.gz")
        new = self.tm.rotate_token("pico")["token"]
        tm2 = fresh_module(self.d)                            # "restart": state comes from the JSON mirror
        self.assertIsNone(tm2.get_token(t["token"]))
        g = tm2.get_token(new)
        self.assertEqual(len(g["backups"]), 1)
        self.assertTrue(os.path.exists(g["backups"][0]["parts"][0]["path"]))

    def test_new_backup_after_rotate_uses_new_token(self):
        t = self.tm.create_token("pico")
        new = self.tm.rotate_token("pico")["token"]
        self.make_backup(new, "g.tar.gz")
        self.assertEqual(len(self.tm.get_token(new)["backups"]), 1)


if __name__ == "__main__":
    unittest.main()
