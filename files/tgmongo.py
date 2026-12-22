"""
tgmongo - use your Telegram backup token like a MongoDB database (pymongo-style). Needs: pip install pymongo

    from tgmongo import TGDB
    db = TGDB(token="bk_tok_...")                 # url is pre-filled; or TGDB(url, token) / env TGBAK_URL, TGBAK_TOKEN
    db.users.insert_one({"name": "Asha", "age": 30})
    db.users.find_one({"name": "Asha"})
    db.users.find({"age": {"$gte": 18}}, sort=[("age", -1)], limit=10)
    db.users.update_one({"name": "Asha"}, {"$inc": {"age": 1}}, upsert=True)
    db.users.delete_many({"age": {"$lt": 18}})
    db.flush()                                    # wait until everything is safely on Telegram

find() returns a list (max 5000 per call; page with skip/limit). No aggregate, indexes or transactions.
"""
import os
import time
import urllib.error
import urllib.request

from bson import ObjectId, json_util

DEFAULT_URL = "__DEFAULT_URL__"
_OPT = json_util.CANONICAL_JSON_OPTIONS


class TGDBError(Exception):
    def __init__(self, msg, status=0):
        super().__init__(msg)
        self.status = status


class TGDB:
    def __init__(self, url=None, token=None, timeout=300):
        url = url or os.environ.get("TGBAK_URL") or ("" if DEFAULT_URL.startswith("__") else DEFAULT_URL)
        token = token or os.environ.get("TGBAK_TOKEN")
        if not url or not token:
            raise TGDBError("url and token are required (or env TGBAK_URL / TGBAK_TOKEN)")
        if not url.startswith("https://") and not url.startswith(("http://127.0.0.1", "http://localhost")):
            raise TGDBError("use an https:// url - the token must not travel unencrypted")
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout

    def call(self, op, **body):
        data = json_util.dumps(body, json_options=_OPT).encode()
        for attempt in range(12):
            req = urllib.request.Request(f"{self.url}/hapi/db/{op}", data=data, method="POST",
                                         headers={"Authorization": "Bearer " + self.token,
                                                  "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json_util.loads(r.read(), json_options=_OPT)
            except urllib.error.HTTPError as e:
                try:
                    msg = json_util.loads(e.read()).get("msg")
                except Exception:
                    msg = f"HTTP {e.code}"
                # 503 = server waking up (nothing was written). After a 502/504 an update may already be applied.
                if e.code not in (502, 503, 504) or attempt == 11 or (op == "update" and e.code != 503):
                    raise TGDBError(msg, e.code) from None
            except OSError as e:
                # a lost answer to insert_one must not be re-sent blindly
                if op in ("insert", "update") or attempt == 11:
                    raise TGDBError(f"connection failed: {e}") from None
            time.sleep(min(30, 2 * (attempt + 1)))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return Collection(self, name)

    def __getitem__(self, name):
        return Collection(self, name)

    def list_collection_names(self):
        return self.call("collections")["collections"]

    def status(self):
        return self.call("status")

    def flush(self):
        return self.call("flush")


class Collection:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def _call(self, op, **kw):
        return self.db.call(op, collection=self.name, **kw)

    def insert_one(self, doc):
        return self.insert_many([doc])[0]

    def insert_many(self, docs):
        docs = list(docs)
        for d in docs:
            d.setdefault("_id", ObjectId())        # like pymongo: a repeated request can never duplicate
        return self._call("insert", documents=docs)["inserted_ids"]

    def find(self, filter=None, projection=None, sort=None, skip=0, limit=1000):
        return self._call("find", filter=filter or {}, projection=projection, sort=sort, skip=skip,
                          limit=limit)["documents"]

    def find_one(self, filter=None, projection=None, sort=None):
        docs = self.find(filter, projection, sort, limit=1)
        return docs[0] if docs else None

    def count_documents(self, filter=None):
        return self._call("count", filter=filter or {})["count"]

    def update_one(self, filter, update, upsert=False):
        return self._call("update", filter=filter, update=update, upsert=upsert)

    def update_many(self, filter, update, upsert=False):
        return self._call("update", filter=filter, update=update, upsert=upsert, multi=True)

    replace_one = update_one

    def delete_one(self, filter):
        return self._call("delete", filter=filter)["deleted"]

    def delete_many(self, filter):
        return self._call("delete", filter=filter, multi=True)["deleted"]

    def drop(self):
        return self._call("drop")
