import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import mongo_bot
import tgdb

os.environ.setdefault("SESSION_KEY", "test-only-key" * 4)


class Coll:
    def __init__(self, docs): self.docs = docs
    def find(self, f): return SimpleNamespace(batch_size=lambda n: iter(self.docs))
    def index_information(self): return {"_id_": {"key": [("_id", 1)]}, "n_1": {"key": [("n", 1)]}}


class DB(dict):
    def list_collections(self, filter): return [{"name": n} for n in self]


class Client(dict):
    def close(self): pass


class MongoBotTest(unittest.TestCase):
    def test_pick(self):
        self.assertEqual(mongo_bot.parse_pick("1,3,2,4", 4), [0, 2, 1, 3])
        self.assertEqual(mongo_bot.parse_pick("2-3", 4), [1, 2])
        self.assertEqual(mongo_bot.parse_pick("all", 2), [0, 1])
        self.assertIsNone(mongo_bot.parse_pick("5", 4))

    def test_copy_selected_db_into_token(self):
        tokens = SimpleNamespace(DATA_DIR=tempfile.mkdtemp(), db_id=lambda t: "a" * 32,
                                 get_token=lambda t: {"limit_mb": 100}, db_owner=lambda d: "tok")
        engine = tgdb.Engine(tempfile.mkdtemp(), lambda *a: 1, lambda *a: None, lambda *a: None,
                             lambda: True, tokens)
        sent = []
        files = []
        hub = SimpleNamespace(PENDING={}, _send_document=lambda c, path, cap: files.append(path) or True, STORAGE=SimpleNamespace(_db_engine=engine),
                              tg=lambda m, **p: sent.append(p) or {"result": {"message_id": 1}})
        client = Client(shop=DB(users=Coll([{"_id": i, "n": i} for i in range(1200)])),
                        other=DB(x=Coll([{"_id": 1}])))
        s = {"token": "tok", "uri": "mongodb://u:secret@h", "dbs": [("other", 0), ("shop", 0)], "picked": [1]}
        with mock.patch.object(mongo_bot, "_connect", lambda u: client):
            mongo_bot._run(hub, 1, 1, s)
            mongo_bot._run(hub, 1, 1, dict(s, uri="mongodb://u:secret@h"))     # rerun: no duplicates
        count = lambda c: engine.run("tok", "count", {"collection": c}, 1 << 30)["count"]
        self.assertEqual(count("shop.users"), 1200)
        self.assertEqual(count("other.x"), 0)
        report = mongo_bot.db_report(hub, "tok")
        self.assertIn("users — 1200", report)
        self.assertIn("<b>shop</b>", report)
        text = sent[-1]["text"]
        self.assertIn("Documents: 1200", text)
        self.assertIn("Telegram वर save झालं", text, text)
        self.assertNotIn("secret", str(sent))
        self.assertTrue(files[0].endswith("tgmongo.py") and os.path.isfile(files[0]))


if __name__ == "__main__":
    unittest.main()
