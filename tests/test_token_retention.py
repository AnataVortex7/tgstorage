"""Retention: unlimited backups, only the newest 3 versions per file name, old Telegram copies queued for deletion."""
import importlib
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def fresh_module(data_dir, keep="3", tg_delete="1"):
    os.environ.update(DATA_DIR=data_dir, TOKEN_KEEP=keep, TOKEN_TG_DELETE=tg_delete)
    os.environ.pop("MONGO_URI", None)
    os.environ.pop("MONGODB_URI", None)
    sys.modules.pop("token_manager", None)
    return importlib.import_module("token_manager")


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tm = fresh_module(self.d)
        self.tok = self.tm.create_token("pico")["token"]
        self.n = 0

    def add(self, orig, synced=True, tok=None):
        tok = tok or self.tok
        self.n += 1
        fname = "2026%04d_%s" % (self.n, orig)
        d = os.path.join(self.tm.CACHE_DIR, tok)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, fname + ".p001.part")
        open(path, "wb").write(b"x" * 10)
        self.tm.record_backup(tok, fname, 10, [{"name": fname + ".p001", "size": 10, "path": path}], orig_name=orig)
        if synced:
            self.tm.mark_part_synced(tok, fname, fname + ".p001", 1000 + self.n)
        return fname, path

    def names(self, tok=None):
        return [b["filename"] for b in self.tm.get_token(tok or self.tok)["backups"]]

    def test_same_name_keeps_only_last_three(self):
        made = [self.add("hermes-state.tar.gz") for _ in range(6)]
        self.assertEqual(self.names(), [m[0] for m in made[-3:]])
        for _f, path in made[:3]:
            self.assertFalse(os.path.exists(path))              # local copy of dropped versions is removed
        for _f, path in made[3:]:
            self.assertTrue(os.path.exists(path))
        # Telegram messages of the 3 dropped (synced) versions are queued for deletion: ids 1001..1003
        self.assertEqual(self.tm.pending_trash(), [(self.tok, [1001, 1002, 1003])])

    def test_different_names_are_unlimited(self):
        for i in range(12):
            self.add("photo_%d.jpg" % i)
        self.assertEqual(len(self.names()), 12)
        self.assertEqual(self.tm.pending_trash(), [])

    def test_names_do_not_evict_each_other(self):
        for _ in range(5):
            self.add("hermes-state.tar.gz")
        for _ in range(2):
            self.add("notes.txt")
        by = {}
        for b in self.tm.get_token(self.tok)["backups"]:
            by.setdefault(b["orig_name"], []).append(b)
        self.assertEqual((len(by["hermes-state.tar.gz"]), len(by["notes.txt"])), (3, 2))

    def test_newest_safe_version_is_never_dropped(self):
        os.environ["TOKEN_KEEP"] = "1"
        tm = fresh_module(self.d, keep="1")
        tok = tm.create_token("p2")["token"]
        self.tm = tm
        a, _ = self.add("f.bin", synced=True, tok=tok)
        b, _ = self.add("f.bin", synced=False, tok=tok)         # newest is still uploading to Telegram
        names = [x["filename"] for x in tm.get_token(tok)["backups"]]
        self.assertEqual(names, [a, b])                         # the synced one stays until the new one is safe
        c, _ = self.add("f.bin", synced=False, tok=tok)
        self.assertIn(a, [x["filename"] for x in tm.get_token(tok)["backups"]])

    def test_restore_by_original_name_gives_latest(self):
        first, _ = self.add("hermes-state.tar.gz")
        last, _ = self.add("hermes-state.tar.gz")
        self.assertEqual(self.tm.get_backup(self.tok, "hermes-state.tar.gz")["filename"], last)
        self.assertEqual(self.tm.get_backup(self.tok, first)["filename"], first)       # exact name still works
        self.assertEqual(self.tm.get_backup(self.tok, None)["filename"], last)
        self.assertIsNone(self.tm.get_backup(self.tok, "nope.bin"))

    def test_clear_trash_and_persistence(self):
        for _ in range(4):
            self.add("a.bin")
        self.assertEqual(self.tm.pending_trash(), [(self.tok, [1001])])
        tm2 = fresh_module(self.d)                               # restart: the queue survives
        self.assertEqual(tm2.pending_trash(), [(self.tok, [1001])])
        tm2.clear_trash(self.tok, [1001])
        self.assertEqual(tm2.pending_trash(), [])

    def test_trash_survives_rotation(self):
        for _ in range(4):
            self.add("a.bin")
        new = self.tm.rotate_token("pico")["token"]
        self.assertEqual(self.tm.pending_trash(), [(new, [1001])])

    def test_late_upload_of_replaced_version_is_trashed(self):
        self.tm.add_trash(self.tok, [555])
        self.assertEqual(self.tm.pending_trash(), [(self.tok, [555])])

    def test_telegram_delete_can_be_switched_off(self):
        tm = fresh_module(self.d, tg_delete="0")
        tok = tm.create_token("q")["token"]
        self.tm = tm
        for _ in range(5):
            self.add("a.bin", tok=tok)
        self.assertEqual(tm.pending_trash(), [])                 # list is still pruned, Telegram copies stay
        self.assertEqual(len(tm.get_token(tok)["backups"]), 3)


if __name__ == "__main__":
    unittest.main()
