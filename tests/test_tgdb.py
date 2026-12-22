"""Database on tokens: CRUD, encrypted Telegram copy, rebuild after a disk wipe, eviction, restore script."""
import datetime
import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import bson
from bson import ObjectId

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "files"))


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.environ.update(DATA_DIR=self.d, SESSION_KEY="k" * 44, CACHE_PERCENT="100", CACHE_DAYS="30")
        for k in ("MONGO_URI", "MONGODB_URI", "DB_MASTER_KEY", "TOKEN_DISK_GB", "TOKEN_CACHE_TTL_H"):
            os.environ.pop(k, None)
        sys.modules.pop("token_manager", None)
        self.tm = importlib.import_module("token_manager")
        import tgdb
        self.tgdb = tgdb
        self.tg, self.next_id, self.trashed, self.fail = {}, 100, [], False
        self.tok = self.tm.create_token("app")["token"]
        self.e = self.engine()

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def engine(self, part_bytes=1 << 30):
        def up(token, path, name):
            if self.fail:
                raise IOError("telegram down")
            self.next_id += 1
            self.tg[self.next_id] = open(path, "rb").read()
            return self.next_id

        def down(mid, size, path):
            open(path, "wb").write(self.tg[mid])

        def trash(token, ids):
            self.trashed += ids
            for i in ids:
                self.tg.pop(i, None)
        return self.tgdb.Engine(os.path.join(self.d, "tgdb"), up, down, trash, lambda: True, self.tm, part_bytes)

    def op(self, op, coll="u", lim=1 << 30, e=None, **kw):
        return (e or self.e).run(self.tok, op, dict(collection=coll, **kw), lim)

    def docs(self, **kw):
        return self.op("find", **kw)["documents"]

    def flush(self):
        self.e.flush(self.tm.db_id(self.tok))

    def wipe(self):
        """Server restart with a lost disk."""
        shutil.rmtree(os.path.join(self.d, "tgdb"))
        self.e = self.engine()


class CrudTests(Base):
    def test_query_update_delete(self):
        self.op("insert", documents=[{"_id": i, "n": i, "tags": ["a"] if i % 2 else ["b"],
                                      "p": {"city": "Pune" if i < 3 else "Nashik"}} for i in range(6)])
        self.assertEqual([d["_id"] for d in self.docs(filter={"n": {"$gte": 4}})], [4, 5])
        self.assertEqual([d["_id"] for d in self.docs(filter={"tags": "a", "p.city": "Pune"})], [1])
        self.assertEqual([d["_id"] for d in self.docs(sort=[["n", -1]], limit=2, skip=1)], [4, 3])
        self.assertEqual(len(self.docs(filter={"$or": [{"n": 0}, {"p.city": {"$regex": "^nas", "$options": "i"}}]})), 4)
        self.assertEqual(self.docs(filter={"_id": 2}, projection={"n": 1, "_id": 0}), [{"n": 2}])
        r = self.op("update", filter={"n": {"$lt": 2}}, update={"$inc": {"n": 10}, "$push": {"tags": "z"}}, multi=True)
        self.assertEqual((r["matched"], r["modified"]), (2, 2))
        self.assertEqual(self.docs(filter={"_id": 0})[0]["tags"], ["b", "z"])
        r = self.op("update", filter={"name": "new"}, update={"$set": {"x": 1}}, upsert=True)
        self.assertIsInstance(r["upserted_id"], ObjectId)
        self.assertEqual(self.op("delete", filter={"tags": "a"}, multi=True)["deleted"], 3)
        self.assertEqual(self.op("count")["count"], 4)

    def test_numeric_id_types(self):
        self.op("insert", documents=[{"_id": bson.Int64(5)}])
        self.assertEqual(len(self.docs(filter={"_id": 5})), 1)

    def test_errors_change_nothing(self):
        self.op("insert", documents=[{"_id": 1}])
        for kw, status in ((dict(documents=[{"_id": 2}, {"_id": 1}]), 409), (dict(documents=[{"$bad": 1}]), 400)):
            with self.assertRaises(self.tgdb.DbError) as c:
                self.op("insert", **kw)
            self.assertEqual(c.exception.status, status)
        with self.assertRaises(self.tgdb.DbError) as c:
            self.op("insert", lim=50, documents=[{"big": "x" * 100}])
        self.assertEqual(c.exception.status, 413)
        with self.assertRaises(self.tgdb.DbError):
            self.docs(filter={"$where": "1"})
        self.assertEqual(self.op("count")["count"], 1)


class DurabilityTests(Base):
    def test_rebuild_from_encrypted_telegram_after_disk_wipe(self):
        when = datetime.datetime(2026, 1, 2, 3, 4, 5)
        oid = ObjectId()
        self.op("insert", documents=[{"_id": oid, "secret": "TOPSECRET-मराठी", "at": when}])
        self.flush()
        self.op("insert", documents=[{"_id": 2}])
        self.op("update", filter={"_id": oid}, update={"$set": {"v": 7}})
        self.flush()
        self.assertEqual(len(self.tg), 2)
        for blob in self.tg.values():
            self.assertNotIn(b"TOPSECRET", blob)
        self.wipe()
        d = self.docs(filter={"_id": oid})[0]
        self.assertEqual((d["secret"], d["at"].replace(tzinfo=None), d["v"]), ("TOPSECRET-मराठी", when, 7))
        self.assertEqual(self.op("count")["count"], 2)
        self.assertTrue(self.op("status")["on_telegram"])

    def test_multi_part_and_compaction(self):
        self.e = self.engine(part_bytes=200)
        for i in range(45):
            self.op("insert", documents=[{"_id": i, "pad": os.urandom(200).hex()}])
            self.flush()
        meta = self.e.meta.load(self.tm.db_id(self.tok))
        self.assertLess(len(meta["segments"]), 40)
        self.assertTrue(self.trashed)
        self.assertGreater(len(meta["segments"][0]["parts"]), 1)
        self.wipe()
        self.assertEqual(self.op("count")["count"], 45)

    def test_failed_upload_keeps_data_and_is_not_evicted(self):
        self.op("insert", documents=[{"_id": 1}])
        self.fail = True
        with self.assertRaises(IOError):
            self.flush()
        path = self.e._path(self.tm.db_id(self.tok))
        os.utime(path, (1, 1))
        self.assertEqual(self.e.evict(), [])
        self.fail = False
        self.e = self.engine()                       # restart, disk kept
        self.e.recover_pending()
        self.e.flush_all()
        self.wipe()
        self.assertEqual(self.op("count")["count"], 1)

    def test_unused_copy_is_dropped_after_30_days_and_comes_back(self):
        self.op("insert", documents=[{"_id": 1}])
        self.flush()
        path = self.e._path(self.tm.db_id(self.tok))
        self.assertEqual(self.e.evict(), [])
        old = time.time() - 31 * 86400
        os.utime(path, (old, old))
        self.assertEqual(len(self.e.evict()), 1)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.op("count")["count"], 1)

    def test_rotate_keeps_data_and_wrong_key_is_refused(self):
        self.op("insert", documents=[{"_id": 1}])
        self.flush()
        self.tok = self.tm.rotate_token(self.tok)["token"]
        self.wipe()
        self.assertEqual(self.op("count")["count"], 1)
        self.wipe()
        os.environ["SESSION_KEY"] = "other"
        with self.assertRaises(self.tgdb.DbError):
            self.op("count")
        os.environ["SESSION_KEY"] = "k" * 44
        self.assertEqual(self.op("count")["count"], 1)


class HttpTests(Base):
    """Real HTTP server + the client + the restore script."""

    def setUp(self):
        super().setUp()
        from flask import Flask, jsonify
        from werkzeug.serving import make_server
        app = Flask("t")
        self.tgdb.register(app, self.e, lambda: (jsonify({"ok": False, "msg": "bad token"}), 401),
                           os.path.join(ROOT, "files"))
        self.srv = make_server("127.0.0.1", 0, app, threaded=True)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        super().tearDown()

    def test_client(self):
        import tgmongo
        db = tgmongo.TGDB(self.url, self.tok)
        db.users.insert_one({"name": "A", "age": 30})
        db.users.update_one({"name": "A"}, {"$inc": {"age": 1}})
        self.assertEqual(db.users.find_one({"name": "A"})["age"], 31)
        self.assertEqual(db.list_collection_names(), ["users"])
        self.assertTrue(db.flush()["on_telegram"])
        with self.assertRaises(tgmongo.TGDBError) as c:
            tgmongo.TGDB(self.url, "bk_tok_wrong").users.find()
        self.assertEqual(c.exception.status, 401)

    def test_restore_script_from_dump_and_rerun(self):
        dump = os.path.join(self.d, "dump")
        os.makedirs(dump)
        with open(os.path.join(dump, "orders.bson"), "wb") as f:
            for i in range(2500):
                f.write(bson.encode({"_id": ObjectId(), "i": i, "big": bson.Int64(2 ** 40)}))
        cmd = [sys.executable, os.path.join(ROOT, "files", "mongo2tg.py"), "--url", self.url, "--dump", dump]
        env = dict(os.environ, TGBAK_TOKEN=self.tok)
        for _ in range(2):
            r = subprocess.run(cmd, capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.wipe()
        self.assertEqual(self.op("count", coll="orders")["count"], 2500)
        self.assertEqual(self.docs(coll="orders", filter={"i": 9})[0]["big"], 2 ** 40)


if __name__ == "__main__":
    unittest.main()
