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

TGDB.find() returns a list (max 5000 per call). Everything below is for the pymongo-style MongoClient.

Also: create_index (unique / TTL), aggregate, bulk_write, transactions, GridFS / GridFSBucket, and async
(AsyncMongoClient / AsyncIOMotorClient). Not there: text / geo search, change streams, $where, $out / $merge.

Drop-in for existing pymongo code (only the import and the URI change):

    from tgmongo import MongoClient                    # was: from pymongo import MongoClient
    client = MongoClient(os.environ["TGDB_URI"])       # tgdb+https://bk_tok_...@your-server
    users = client["shop"]["users"]                    # same code as before
    for u in users.find({"city": "Pune"}).sort("age", -1).limit(20): ...
"""
import asyncio
import contextlib
import datetime
import http.client
import io
import itertools
import os
import threading
import time
import urllib.parse
import warnings

from bson import ObjectId, json_util

try:
    from pymongo.errors import BulkWriteError, DuplicateKeyError
except ImportError:
    class DuplicateKeyError(Exception):
        pass

    class BulkWriteError(Exception):
        def __init__(self, details):
            super().__init__("bulk write failed")
            self.details = details

DEFAULT_URL = "__DEFAULT_URL__"
if DEFAULT_URL.startswith("__"):                         # not downloaded from a server: use the owner's server
    DEFAULT_URL = "https://dangerous-pet-mpsc-7c9b4b98.koyeb.app"
_OPT = json_util.CANONICAL_JSON_OPTIONS


class TGDBError(Exception):
    def __init__(self, msg, status=0):
        super().__init__(msg)
        self.status = status


class TGDBDuplicate(TGDBError, DuplicateKeyError):
    """Existing `except DuplicateKeyError` keeps working."""
    def __init__(self, msg, status=409):
        Exception.__init__(self, msg)
        self.status, self._message, self._OperationFailure__code = status, msg, 11000
        self._OperationFailure__details = None


_READ_OPS = ("find", "count", "collections", "status", "flush", "import", "drop", "aggregate", "list_indexes",
             "txn_commit", "txn_abort", "changes")


class TGDB:
    def __init__(self, url=None, token=None, timeout=300):
        url = url or os.environ.get("TGBAK_URL") or DEFAULT_URL
        token = token or os.environ.get("TGBAK_TOKEN")
        if not url or not token:
            raise TGDBError("url and token are required (or env TGBAK_URL / TGBAK_TOKEN)")
        if not url.startswith("https://") and not url.startswith(("http://127.0.0.1", "http://localhost")):
            raise TGDBError("use an https:// url - the token must not travel unencrypted")
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout
        self._local = threading.local()          # one kept-alive connection per thread

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn:
            conn.close()
            self._local.conn = None

    def _post(self, op, data):
        """-> (status, bytes). Reuses the TLS connection: a new handshake per query is the main latency."""
        u = urllib.parse.urlsplit(self.url)
        if time.monotonic() - getattr(self._local, "used", 0) > 20:
            self.close()                         # an idle connection may be dead: do not risk a write on it
        conn = getattr(self._local, "conn", None)
        if conn is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = self._local.conn = cls(u.netloc, timeout=self.timeout)
        try:
            conn.request("POST", f"{u.path}/hapi/db/{op}", body=data,
                         headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            r = conn.getresponse()
            out = r.status, r.read()
        except (OSError, http.client.HTTPException) as e:
            self.close()
            raise OSError(str(e) or type(e).__name__) from None
        self._local.used = time.monotonic()
        return out

    def call(self, op, **body):
        data = json_util.dumps(body, json_options=_OPT).encode()
        for attempt in range(12):
            try:
                status, raw = self._post(op, data)
            except OSError as e:
                # a lost answer to a write must not be re-sent blindly
                if op not in _READ_OPS or attempt == 11:
                    raise TGDBError(f"connection failed: {e}") from None
            else:
                if status == 200:
                    return json_util.loads(raw, json_options=_OPT)
                try:
                    msg = json_util.loads(raw).get("msg")
                except Exception:
                    msg = f"HTTP {status}"
                if status == 409:
                    raise TGDBDuplicate(msg)
                # 503 = server waking up (nothing was written). After a 502/504 a write may already be applied.
                if status not in (502, 503, 504) or attempt == 11 or (op not in _READ_OPS and status != 503):
                    raise TGDBError(msg, status)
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


# ── pymongo-compatible layer ─────────────────────────────────────────────
# database "shop" + collection "users" is stored as collection "shop.users", so one token holds many databases.
AFTER, BEFORE = True, False                      # same values as pymongo.ReturnDocument


class _Result:
    acknowledged = True

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _flt(f):
    return {} if f is None else f if isinstance(f, dict) else {"_id": f}


def _pairs(key, direction=None):
    if key is None:
        return None
    if isinstance(key, str):
        return [(key, direction or 1)]
    return list(key.items() if isinstance(key, dict) else key)


class Cursor:
    def __init__(self, coll, flt, projection=None, sort=None, skip=0, limit=0, session=None):
        self._session = session
        self._c, self._f, self._p = coll, _flt(flt), projection
        self._sort, self._skip, self._limit, self._batch, self._it = _pairs(sort), skip, limit, 1000, None

    def sort(self, key, direction=None):
        self._sort = _pairs(key, direction)
        return self

    def skip(self, n):
        self._skip = n
        return self

    def limit(self, n):
        self._limit = abs(n)
        return self

    def batch_size(self, n):
        self._batch = n or 1000
        return self

    def hint(self, *_a):                                 # indexes are chosen by the server
        return self

    max_time_ms = comment = hint

    def _pages(self):
        left, skip, after = self._limit, self._skip, 0
        while True:
            size = min(self._batch, 5000, left or 5000)
            r = self._c._call("find", self._session, filter=self._f, projection=self._p, sort=self._sort,
                              skip=skip, limit=size, after=after)
            docs = r["documents"]
            yield from docs
            if left:
                left -= len(docs)
                if left <= 0:
                    return
            if not docs or (len(docs) < size and not r.get("truncated")):
                return
            if self._sort or "next" not in r:
                skip += len(docs)
            else:
                skip, after = 0, r["next"]

    def __iter__(self):
        return self

    def __next__(self):
        if self._it is None:
            self._it = self._pages()
        return next(self._it)

    def to_list(self, length=None):
        return list(self) if length is None else [d for _, d in zip(range(length), self)]


class MongoCollection:
    def __init__(self, database, name):
        self.database, self.name = database, name
        self.full_name = f"{database.name}.{name}"

    def __getattr__(self, sub):
        if sub.startswith("_") or sub in ("map_reduce",):
            raise AttributeError(f"tgmongo does not support '{sub}'")
        return MongoCollection(self.database, f"{self.name}.{sub}")

    def _call(self, op, session=None, **kw):
        if session is not None and session._txn:
            kw["txn"] = session._txn
        return self.database.client._db.call(op, collection=self.full_name, **kw)

    def insert_one(self, document, session=None):
        document.setdefault("_id", ObjectId())
        self._call("insert", session, documents=[document])
        return _Result(inserted_id=document["_id"])

    def _bulk(self, ops, ordered, session):
        """Send operations in batches; -> pymongo-style totals, raises BulkWriteError like pymongo."""
        total = {"nInserted": 0, "nMatched": 0, "nModified": 0, "nRemoved": 0, "nUpserted": 0, "upserted": [],
                 "writeErrors": [], "writeConcernErrors": []}
        start = 0
        while start < len(ops):
            end, size = start, 0
            while end < len(ops) and end - start < 1000:
                size += len(json_util.dumps(ops[end], json_options=_OPT))
                if end > start and size > 4 << 20:
                    break
                end += 1
            r = self._call("bulk", session, ops=ops[start:end], ordered=ordered)
            total["nInserted"] += r["inserted"]
            total["nMatched"] += r["matched"]
            total["nModified"] += r["modified"]
            total["nRemoved"] += r["deleted"]
            total["nUpserted"] += len(r["upserted"])
            total["upserted"] += [dict(u, index=u["index"] + start) for u in r["upserted"]]
            total["writeErrors"] += [dict(e, index=e["index"] + start) for e in r["errors"]]
            if r["errors"] and ordered:
                break
            start = end
        if total["writeErrors"]:
            raise BulkWriteError(total)
        return total

    def insert_many(self, documents, ordered=True, session=None):
        docs = list(documents)
        for d in docs:
            d.setdefault("_id", ObjectId())
        self._bulk([{"op": "insert", "document": d} for d in docs], ordered, session)
        return _Result(inserted_ids=[d["_id"] for d in docs])

    def bulk_write(self, requests, ordered=True, session=None):
        """Accepts pymongo's InsertOne / UpdateOne / UpdateMany / ReplaceOne / DeleteOne / DeleteMany."""
        ops = []
        for r in requests:
            kind = type(r).__name__
            if getattr(r, "_sort", None):
                raise TGDBError("sort is not supported in bulk_write")
            if kind == "InsertOne":
                r._doc.setdefault("_id", ObjectId())
                ops.append({"op": "insert", "document": r._doc})
            elif kind in ("UpdateOne", "UpdateMany", "ReplaceOne"):
                ops.append({"op": "update", "filter": r._filter, "update": r._doc, "upsert": bool(r._upsert),
                            "multi": kind == "UpdateMany", "array_filters": getattr(r, "_array_filters", None)})
            elif kind in ("DeleteOne", "DeleteMany"):
                ops.append({"op": "delete", "filter": r._filter, "multi": kind == "DeleteMany"})
            else:
                raise TGDBError(f"unsupported bulk operation {kind}")
        t = self._bulk(ops, ordered, session)
        return _Result(inserted_count=t["nInserted"], matched_count=t["nMatched"], modified_count=t["nModified"],
                       deleted_count=t["nRemoved"], upserted_count=t["nUpserted"],
                       upserted_ids={u["index"]: u["_id"] for u in t["upserted"]}, bulk_api_result=t)

    def find(self, filter=None, projection=None, skip=0, limit=0, sort=None, session=None):
        return Cursor(self, filter, projection, sort, skip, limit, session)

    def find_one(self, filter=None, projection=None, sort=None, session=None):
        return next(self.find(filter, projection, limit=1, sort=sort, session=session), None)

    def count_documents(self, filter, session=None):
        return self._call("count", session, filter=filter or {})["count"]

    def estimated_document_count(self):
        return self.count_documents({})

    def aggregate(self, pipeline, session=None, **_ignored):      # allowDiskUse etc. are accepted
        pipeline = list(pipeline)
        stage = pipeline[-1] if pipeline and ("$out" in pipeline[-1] or "$merge" in pipeline[-1]) else None
        r = self._call("aggregate", session, pipeline=pipeline[:-1] if stage else pipeline,
                       prefix=self.database.name + ".")
        if not stage:
            return CommandCursor(r["documents"])
        if "$out" in stage:
            own = session is None
            session = session or self.database.client.start_session()
            target = self.database[stage["$out"]]
            with (session.start_transaction() if own else contextlib.nullcontext()):   # replace all or nothing
                target.delete_many({}, session=session)
                if r["documents"]:
                    target.insert_many(r["documents"], session=session)
        else:
            spec = stage["$merge"] if isinstance(stage["$merge"], dict) else {"into": stage["$merge"]}
            on = spec.get("on", "_id")
            matched, missing = spec.get("whenMatched", "merge"), spec.get("whenNotMatched", "insert")
            if matched not in ("merge", "replace", "keepExisting") or missing not in ("insert", "discard"):
                raise TGDBError("unsupported $merge option")
            target = self.database[spec["into"]]
            for d in r["documents"]:
                key = {f: d.get(f) for f in ([on] if isinstance(on, str) else on)}
                body = {k: v for k, v in d.items() if k != "_id"}
                if matched == "keepExisting":
                    if missing == "insert":
                        target.update_one(key, {"$setOnInsert": d}, upsert=True, session=session)
                elif matched == "merge" and body:
                    target.update_one(key, {"$set": body}, upsert=missing == "insert", session=session)
                else:
                    target.replace_one(key, d, upsert=missing == "insert", session=session)
        return CommandCursor([])

    def watch(self, pipeline=None, **_ignored):
        return ChangeStream(self.database.client, self.full_name, pipeline)

    def rename(self, new_name, session=None):
        self._call("rename", session, to=f"{self.database.name}.{new_name}")

    def with_options(self, *_a, **_kw):                  # read/write concerns have no meaning on one server
        return self

    def distinct(self, key, filter=None, session=None):
        out = []
        for d in self.find(filter, {key: 1}, session=session):
            vals = [d]
            for part in key.split("."):
                flat = [x for v in vals for x in (v if isinstance(v, list) else [v])]
                vals = [v[part] for v in flat if isinstance(v, dict) and part in v]
            for v in vals:
                for x in v if isinstance(v, list) else [v]:
                    if x not in out:
                        out.append(x)
        return out

    def _update(self, flt, upd, upsert, multi, session, array_filters=None):
        r = self._call("update", session, filter=_flt(flt), update=upd, upsert=upsert, multi=multi,
                       array_filters=array_filters)
        return _Result(matched_count=r["matched"], modified_count=r["modified"], upserted_id=r["upserted_id"])

    def update_one(self, filter, update, upsert=False, session=None, array_filters=None):
        return self._update(filter, update, upsert, False, session, array_filters)

    def update_many(self, filter, update, upsert=False, session=None, array_filters=None):
        return self._update(filter, update, upsert, True, session, array_filters)

    def replace_one(self, filter, replacement, upsert=False, session=None):
        return self._update(filter, replacement, upsert, False, session)

    def delete_one(self, filter, session=None):
        return _Result(deleted_count=self._call("delete", session, filter=_flt(filter))["deleted"])

    def delete_many(self, filter, session=None):
        return _Result(deleted_count=self._call("delete", session, filter=_flt(filter), multi=True)["deleted"])

    def find_one_and_update(self, filter, update, projection=None, sort=None, upsert=False,
                            return_document=BEFORE, session=None, array_filters=None):
        base, ret = _flt(filter), "after" if return_document else "before"
        while True:
            first = self.find_one(base, {"_id": 1}, sort=sort, session=session) if sort else None
            query = dict(base, _id=first["_id"]) if first else base
            doc = self._call("update", session, filter=query, update=update, upsert=upsert and not first,
                             array_filters=array_filters, **{"return": ret})
            if not (first and doc["matched"] == 0):        # another worker took it first: pick the next one
                break
        doc = doc["value"]
        if doc and projection:
            keep = {k for k, v in projection.items() if v}
            doc = {k: v for k, v in doc.items()
                   if (k in keep or (k == "_id" and projection.get("_id", 1)) if keep else projection.get(k, 1))}
        return doc

    find_one_and_replace = find_one_and_update

    def find_one_and_delete(self, filter, projection=None, sort=None, session=None):
        if sort:
            first = self.find_one(filter, {"_id": 1}, sort=sort, session=session)
            filter = dict(_flt(filter), _id=first["_id"]) if first else filter
        return self._call("delete", session, filter=_flt(filter), **{"return": "before"})["value"]

    def create_index(self, keys, session=None, **kw):
        kw.pop("background", None)
        return self._call("create_index", session, keys=_pairs(keys), **kw)["name"]

    def create_indexes(self, indexes, session=None):
        out = []
        for model in indexes:
            doc = dict(model.document)
            keys = list(doc.pop("key").items())
            out.append(self.create_index(keys, session=session, **doc))
        return out

    def list_indexes(self):
        out = [{"name": "_id_", "key": {"_id": 1}}]
        for d in self._call("list_indexes")["indexes"]:
            item = {"name": d["name"], "key": dict(d["keys"])}
            for name, field in (("unique", "unique"), ("sparse", "sparse"), ("expireAfterSeconds", "ttl"),
                                ("partialFilterExpression", "partial")):
                if d.get(field) not in (None, False):
                    item[name] = d[field]
            out.append(item)
        return CommandCursor(out)

    def index_information(self):
        return {i.pop("name"): dict(i, key=list(i["key"].items())) for i in self.list_indexes()}

    def drop_index(self, name, session=None):
        if not isinstance(name, str):
            name = "_".join(f"{k}_{d}" for k, d in _pairs(name))
        self._call("drop_index", session, name=name)

    def drop_indexes(self, session=None):
        self._call("drop_index", session, name="*")

    def drop(self):
        self._call("drop")


class ChangeStream:
    """Polling change feed. operationType is 'upsert' (insert or update) or 'delete'."""

    def __init__(self, client, name, pipeline=None):
        self._db, self._name, self._pending, self.alive = client._db, name, [], True
        self._match = [s["$match"] for s in pipeline or [] if "$match" in s]
        if len(self._match) != len(pipeline or []):
            raise TGDBError("watch() supports $match stages only")
        self._since = self._db.call("changes", collection=name)["next"]

    def _ok(self, event):
        for m in self._match:
            for k, v in m.items():
                cur = event
                for part in k.split("."):
                    cur = cur.get(part) if isinstance(cur, dict) else None
                if not (cur in v["$in"] if isinstance(v, dict) and "$in" in v else cur == v):
                    return False
        return True

    def try_next(self):
        if not self._pending and self.alive:
            r = self._db.call("changes", collection=self._name, since=self._since)
            self._since = r["next"]
            for e in r["events"]:
                dbname, _, coll = e["ns"].partition(".")
                e["ns"] = {"db": dbname, "coll": coll}
                if self._ok(e):
                    self._pending.append(e)
        return self._pending.pop(0) if self._pending else None

    def __iter__(self):
        return self

    def __next__(self):
        while self.alive:
            event = self.try_next()
            if event:
                return event
            time.sleep(1)
        raise StopIteration

    def close(self):
        self.alive = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class CommandCursor:
    def __init__(self, docs):
        self._it = iter(docs)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._it)

    def to_list(self, length=None):
        return list(self) if length is None else list(itertools.islice(self, length))


class ClientSession:
    """Real transaction: reads inside it see its own writes; other writers wait until it ends (max 60 s)."""

    def __init__(self, client):
        self.client, self._txn = client, None

    @property
    def in_transaction(self):
        return self._txn is not None

    def start_transaction(self, *_a, **_kw):
        if self._txn:
            raise TGDBError("a transaction is already open")
        self._txn = self.client._db.call("txn_begin")["txn"]
        return self._block()

    @contextlib.contextmanager
    def _block(self):
        try:
            yield self
        except BaseException:
            try:
                self.abort_transaction()
            except TGDBError:
                pass
            raise
        if self._txn:
            self.commit_transaction()

    def commit_transaction(self):
        if not self._txn:
            raise TGDBError("no transaction is open")
        try:
            self.client._db.call("txn_commit", txn=self._txn)
        finally:
            self._txn = None

    def abort_transaction(self):
        txn, self._txn = self._txn, None
        if txn:
            self.client._db.call("txn_abort", txn=txn)

    def with_transaction(self, callback, *_a, **_kw):
        with self.start_transaction():
            return callback(self)

    def end_session(self):
        self.abort_transaction()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.end_session()


class MongoDatabase:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def __getitem__(self, name):
        return MongoCollection(self, name)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return MongoCollection(self, name)

    def list_collection_names(self):
        p = self.name + "."
        return [n[len(p):] for n in self.client._db.list_collection_names() if n.startswith(p)]

    def drop_collection(self, name):
        self[name].drop()

    def create_collection(self, name, **options):
        if options.get("validator") or options.get("capped"):
            raise TGDBError("tgmongo does not support validator / capped collections")
        return self[name]                                # collections appear with the first document

    def list_collections(self, *_a, **_kw):
        return CommandCursor({"name": n, "type": "collection"} for n in self.list_collection_names())

    def watch(self, pipeline=None, **_ignored):
        return ChangeStream(self.client, self.name + ".", pipeline)

    def command(self, command, *a, **kw):
        name = str(next(iter(command)) if isinstance(command, dict) else command).lower()
        if name not in ("ping", "dbstats"):
            raise TGDBError(f"tgmongo does not support command {name!r}")
        status = self.client._db.status()
        if name == "ping":
            return {"ok": 1.0}
        return {"ok": 1.0, "db": self.name, "dataSize": status["bytes"], "objects": status["documents"]}


class MongoClient:
    """MongoClient("tgdb+https://TOKEN@host"). Mongo options such as maxPoolSize are accepted and ignored."""

    def __init__(self, uri=None, default_db=None, **_ignored):
        default_db = default_db or os.environ.get("TGDB_DB") or "app"
        uri = uri or next((os.environ[n] for n in _ENV if os.environ.get(n)), "")
        if uri.startswith("bk_tok_"):                    # only the token: use the default server
            scheme, host = (os.environ.get("TGBAK_URL") or DEFAULT_URL).split("://", 1)
            uri = f"{scheme}://{uri}@{host}"
        u = urllib.parse.urlsplit(uri[5:] if uri.startswith("tgdb+") else uri)
        token, host = (u.username, u.netloc.rpartition("@")[2]) if u.netloc else (None, "")
        if not token or not host:
            raise TGDBError("expected tgdb+https://BACKUP_TOKEN@your-server (env TGDB_URI)")
        self._db = TGDB(f"{u.scheme}://{host}{u.path}", urllib.parse.unquote(token))
        self._default = default_db

    def __getitem__(self, name):
        return MongoDatabase(self, name)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return MongoDatabase(self, name)

    def get_database(self, name=None):
        return self[name or self._default]

    get_default_database = get_database

    def list_database_names(self):
        return sorted({n.split(".")[0] for n in self._db.list_collection_names() if "." in n})

    def start_session(self, **_kw):
        return ClientSession(self)

    def drop_database(self, name):
        db = self[name if isinstance(name, str) else name.name]
        for coll in db.list_collection_names():
            db[coll].drop()

    def flush(self):
        return self._db.flush()

    def close(self):
        self._db.close()


# ── GridFS (same fs.files / fs.chunks layout as MongoDB, so migrated files just work) ──
CHUNK = 255 * 1024


class NoFile(Exception):
    pass


try:
    from gridfs.errors import NoFile                      # noqa: F811 - existing except clauses keep working
except ImportError:
    pass


class GridOut:
    def __init__(self, bucket, info):
        self._bucket, self._info = bucket, info
        self._n, self._buf, self._left = 0, b"", info["length"]

    def __getattr__(self, name):
        aliases = {"upload_date": "uploadDate", "chunk_size": "chunkSize", "content_type": "contentType"}
        if name.startswith("__") or name == "_info":
            raise AttributeError(name)
        return self._info.get(aliases.get(name, name))

    @property
    def _id(self):
        return self._info["_id"]

    def readchunk(self):
        if self._buf:
            out, self._buf = self._buf, b""
        elif self._left > 0:
            c = self._bucket.chunks.find_one({"files_id": self._id, "n": self._n})
            if c is None:
                raise TGDBError(f"file {self._id}: chunk {self._n} is missing")
            out, self._n = bytes(c["data"]), self._n + 1
        else:
            return b""
        self._left -= len(out)
        return out

    def read(self, size=-1):
        parts, have = [], 0
        while size < 0 or have < size:
            piece = self.readchunk()
            if not piece:
                break
            parts.append(piece)
            have += len(piece)
        data = b"".join(parts)
        if 0 <= size < len(data):
            data, self._buf = data[:size], data[size:]
            self._left += len(self._buf)
        return data

    def __iter__(self):
        return iter(self.readchunk, b"")

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass


class GridIn:
    """Writes chunk by chunk, so a large file is never held in RAM."""

    def __init__(self, bucket, filename, file_id=None, **extra):
        self._b, self._id = bucket, ObjectId() if file_id is None else file_id
        self._info = dict(extra, _id=self._id, filename=filename, chunkSize=extra.get("chunkSize") or CHUNK)
        self._buf, self._n, self._length, self.closed = bytearray(), 0, 0, False

    def _emit(self, last=False):
        size = self._info["chunkSize"]
        while len(self._buf) >= size or (last and self._buf):
            self._b.chunks.insert_one({"files_id": self._id, "n": self._n, "data": bytes(self._buf[:size])})
            del self._buf[:size]
            self._n += 1

    def write(self, data):
        if isinstance(data, str):
            data = data.encode()
        blocks = iter(lambda: data.read(CHUNK), b"") if hasattr(data, "read") else \
            (data[i:i + CHUNK] for i in range(0, len(data), CHUNK))
        for b in blocks:
            self._buf += b
            self._length += len(b)
            self._emit()

    def close(self):
        if not self.closed:
            self._emit(last=True)
            self._b.files.insert_one(dict(self._info, length=self._length,
                                          uploadDate=datetime.datetime.now(datetime.timezone.utc)))
            self.closed = True

    def abort(self):
        self._b.chunks.delete_many({"files_id": self._id})
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, kind, *exc):
        self.abort() if kind else self.close()


class _Grid:
    def __init__(self, db, name):
        self.files, self.chunks = db[name + ".files"], db[name + ".chunks"]
        self._indexed = False

    def _index(self):
        if not self._indexed:
            self.chunks.create_index([("files_id", 1), ("n", 1)], unique=True)
            self.files.create_index([("filename", 1)])
            self._indexed = True

    def _upload(self, filename, source, file_id=None, **extra):
        self._index()
        with GridIn(self, filename, file_id, **extra) as f:
            f.write(source)
        return f._id

    def _open(self, info, what):
        if info is None:
            raise NoFile(f"no file {what!r}")
        return GridOut(self, info)

    def _named(self, filename, revision=-1):
        order = [("uploadDate", 1 if revision >= 0 else -1)]
        found = list(self.files.find({"filename": filename}, sort=order,
                                     skip=revision if revision >= 0 else -revision - 1, limit=1))
        return self._open(found[0] if found else None, filename)

    def find(self, *args, **kw):
        return CommandCursor(GridOut(self, d) for d in self.files.find(*args, **kw))

    def delete(self, file_id):
        self.files.delete_one({"_id": file_id})
        self.chunks.delete_many({"files_id": file_id})


class GridFS(_Grid):
    def __init__(self, database, collection="fs"):
        super().__init__(database, collection)

    def put(self, data, **kw):
        return self._upload(kw.pop("filename", None), data, kw.pop("_id", None), **kw)

    def get(self, file_id):
        return self._open(self.files.find_one({"_id": file_id}), file_id)

    def get_version(self, filename=None, version=-1):
        return self._named(filename, version)

    def get_last_version(self, filename=None):
        return self._named(filename)

    def find_one(self, filter=None, sort=None):
        info = self.files.find_one(filter, sort=sort)
        return GridOut(self, info) if info else None

    def exists(self, document_or_id=None, **kw):
        return self.files.find_one(kw or document_or_id, {"_id": 1}) is not None

    def list(self):
        return [n for n in self.files.distinct("filename") if n is not None]


class GridFSBucket(_Grid):
    def __init__(self, db, bucket_name="fs", chunk_size_bytes=CHUNK, **_ignored):
        super().__init__(db, bucket_name)
        self._chunk = chunk_size_bytes

    def upload_from_stream(self, filename, source, chunk_size_bytes=None, metadata=None):
        extra = {"metadata": metadata} if metadata is not None else {}
        return self._upload(filename, source, chunkSize=chunk_size_bytes or self._chunk, **extra)

    def upload_from_stream_with_id(self, file_id, filename, source, chunk_size_bytes=None, metadata=None):
        extra = {"metadata": metadata} if metadata is not None else {}
        self._upload(filename, source, file_id, chunkSize=chunk_size_bytes or self._chunk, **extra)

    def open_upload_stream(self, filename, chunk_size_bytes=None, metadata=None):
        self._index()
        extra = {"metadata": metadata} if metadata is not None else {}
        return GridIn(self, filename, chunkSize=chunk_size_bytes or self._chunk, **extra)

    def open_download_stream(self, file_id):
        return self._open(self.files.find_one({"_id": file_id}), file_id)

    def open_download_stream_by_name(self, filename, revision=-1):
        return self._named(filename, revision)

    def download_to_stream(self, file_id, destination):
        for piece in self.open_download_stream(file_id):
            destination.write(piece)

    def download_to_stream_by_name(self, filename, destination, revision=-1):
        for piece in self._named(filename, revision):
            destination.write(piece)

    def rename(self, file_id, new_filename):
        self.files.update_one({"_id": file_id}, {"$set": {"filename": new_filename}})


# ── async (motor / AsyncMongoClient style): the blocking calls run in worker threads ──
def _unwrap(v):
    return v._sync if isinstance(v, _Async) else v


class _Async:
    def __init__(self, sync):
        self._sync = sync


def _wrap_call(name):
    async def method(self, *a, **kw):
        a = [_unwrap(x) for x in a]
        kw = {k: _unwrap(v) for k, v in kw.items()}
        out = await asyncio.to_thread(getattr(self._sync, name), *a, **kw)
        return AsyncGridOut(out) if isinstance(out, GridOut) else AsyncGridIn(out) if isinstance(out, GridIn) else out
    method.__name__ = name
    return method


def _methods(cls, names):
    for n in names.split():
        setattr(cls, n, _wrap_call(n))


class AsyncCursor(_Async):
    def sort(self, *a):
        self._sync.sort(*a)
        return self

    def skip(self, n):
        self._sync.skip(n)
        return self

    def limit(self, n):
        self._sync.limit(n)
        return self

    def batch_size(self, n):
        self._sync.batch_size(n)
        return self

    async def to_list(self, length=None):
        return await asyncio.to_thread(self._sync.to_list, length)

    async def __aiter__(self):
        while True:
            batch = await asyncio.to_thread(lambda: list(itertools.islice(self._sync, 200)))
            if not batch:
                return
            for d in batch:
                yield AsyncGridOut(d) if isinstance(d, GridOut) else d


class _Aggregation(AsyncCursor):
    """Works both ways: `await coll.aggregate(p)` (AsyncMongoClient) and `async for` / to_list (motor)."""

    def __init__(self, run):
        self._run, self._result = run, None

    async def _load(self):
        if self._result is None:
            self._result = await asyncio.to_thread(self._run)
        self._sync = self._result
        return self

    def __await__(self):
        return self._load().__await__()

    async def to_list(self, length=None):
        await self._load()
        return await super().to_list(length)

    async def __aiter__(self):
        await self._load()
        async for d in super().__aiter__():
            yield d


class AsyncCollection(_Async):
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return AsyncCollection(getattr(self._sync, name))

    def find(self, *a, **kw):
        return AsyncCursor(self._sync.find(*a, **{k: _unwrap(v) for k, v in kw.items()}))

    def aggregate(self, pipeline, **kw):
        kw = {k: _unwrap(v) for k, v in kw.items()}
        return _Aggregation(lambda: self._sync.aggregate(pipeline, **kw))

    def list_indexes(self):
        return _Aggregation(self._sync.list_indexes)


_methods(AsyncCollection, "insert_one insert_many bulk_write find_one count_documents estimated_document_count "
         "distinct update_one update_many replace_one delete_one delete_many find_one_and_update "
         "find_one_and_replace find_one_and_delete create_index create_indexes index_information drop_index "
         "drop_indexes drop rename")


class AsyncDatabase(_Async):
    def __getitem__(self, name):
        return AsyncCollection(self._sync[name])

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]


_methods(AsyncDatabase, "list_collection_names drop_collection command")


class AsyncSession(_Async):
    @property
    def in_transaction(self):
        return self._sync.in_transaction

    def start_transaction(self, *_a, **_kw):
        return _AsyncTransaction(self._sync)

    async def with_transaction(self, callback, *_a, **_kw):
        async with self.start_transaction():
            return await callback(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await asyncio.to_thread(self._sync.end_session)


_methods(AsyncSession, "commit_transaction abort_transaction end_session")


class _AsyncTransaction:
    def __init__(self, session):
        self.s = session

    async def __aenter__(self):
        await asyncio.to_thread(self.s.start_transaction)

    async def __aexit__(self, kind, *exc):
        if kind:
            await asyncio.to_thread(self.s.abort_transaction)
        elif self.s.in_transaction:
            await asyncio.to_thread(self.s.commit_transaction)


class AsyncMongoClient(_Async):
    def __init__(self, *a, **kw):
        super().__init__(MongoClient(*a, **kw))

    def __getitem__(self, name):
        return AsyncDatabase(self._sync[name])

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self[name]

    def get_database(self, name=None):
        return AsyncDatabase(self._sync.get_database(name))

    get_default_database = get_database

    async def start_session(self, **_kw):
        return AsyncSession(self._sync.start_session())

    async def close(self):
        self._sync.close()


_methods(AsyncMongoClient, "list_database_names flush")


class AsyncGridOut(_Async):
    def __getattr__(self, name):
        if name == "_sync":
            raise AttributeError(name)
        return getattr(self._sync, name)

    async def __aiter__(self):
        while True:
            piece = await asyncio.to_thread(self._sync.readchunk)
            if not piece:
                return
            yield piece


_methods(AsyncGridOut, "read readchunk")


class AsyncGridIn(_Async):
    pass


_methods(AsyncGridIn, "write close abort")


class AsyncGridFSBucket(_Async):
    def __init__(self, db, *a, **kw):
        super().__init__(GridFSBucket(_unwrap(db), *a, **kw))

    def find(self, *a, **kw):
        return AsyncCursor(self._sync.find(*a, **kw))

    def open_upload_stream(self, *a, **kw):          # not a coroutine in motor either
        return AsyncGridIn(self._sync.open_upload_stream(*a, **kw))

    async def download_to_stream(self, file_id, destination):
        out = await self.open_download_stream(file_id)
        async for piece in out:
            wrote = destination.write(piece)
            if asyncio.iscoroutine(wrote):
                await wrote


_methods(AsyncGridFSBucket, "upload_from_stream upload_from_stream_with_id open_download_stream "
         "open_download_stream_by_name download_to_stream_by_name delete rename")

AsyncIOMotorClient = AsyncMongoClient
AsyncIOMotorGridFSBucket = AsyncGridFSBucket


# ── one-line switch: `import tgmongo; tgmongo.install()` - the value of MONGO_URI then decides ──
_ENV = ("MONGO_URI", "MONGODB_URI", "TGDB_URI", "TGBAK_TOKEN")


def _is_ours(uri):
    return str(uri or "").startswith(("bk_tok_", "tgdb+"))


def _chooser(ours, original):
    """mongodb:// address -> the real library, unchanged. Backup token -> tgmongo."""
    class Chooser:
        def __new__(cls, *a, **kw):
            host = a[0] if a else kw.get("host")
            if isinstance(host, (list, tuple)) and len(host) == 1:
                host = host[0]
            if _is_ours(host):
                kw.pop("host", None)
                return ours(host, **{k: v for k, v in kw.items() if k == "default_db"})
            return original(*a, **kw)

        def __class_getitem__(cls, _):
            return cls
    return Chooser


def _grid(ours, original):
    class Chooser:
        def __new__(cls, database, *a, **kw):
            db = getattr(database, "_sync", database)
            return (ours if isinstance(db, MongoDatabase) else original)(database, *a, **kw)
    return Chooser


_installed = False


def install():
    """Call once, before the project imports MongoClient."""
    global _installed
    if _installed:
        return
    _installed = True
    try:                                   # motor copies the real classes when imported: load it before patching
        import motor.motor_asyncio         # noqa: F401
    except ImportError:
        pass
    for module, name, ours, make in (
            ("pymongo", "MongoClient", MongoClient, _chooser),
            ("pymongo.mongo_client", "MongoClient", MongoClient, _chooser),     # from pymongo.mongo_client import ...
            ("pymongo", "AsyncMongoClient", AsyncMongoClient, _chooser),
            ("motor.motor_asyncio", "AsyncIOMotorClient", AsyncMongoClient, _chooser),
            ("motor.motor_asyncio", "AsyncIOMotorGridFSBucket", AsyncGridFSBucket, _grid),
            ("gridfs", "GridFS", GridFS, _grid),
            ("gridfs", "GridFSBucket", GridFSBucket, _grid)):
        try:
            mod = __import__(module, fromlist=[name])
            setattr(mod, name, make(ours, getattr(mod, name)))
        except (ImportError, AttributeError):
            pass


def check(folder="."):
    """python tgmongo.py [project folder] - list the lines to look at before switching."""
    import re
    rules = [
        (r"mongoengine", "does NOT work with tgmongo: keep real MongoDB for this project"),
        (r"flask_pymongo|beanie|odmantic|umongo", "library on top of MongoDB: not tested with tgmongo"),
        (r"pymongo\.(synchronous|asynchronous)\.mongo_client", "install() does not catch this import: use 'from pymongo import ...'"),
        (r"get_default_database\(|get_database\(\s*\)", "no database name: set env TGDB_DB"),
        (r"\.watch\(|\.map_reduce\(|\$where|\$text|\$geo|\$near|\$graphLookup", "special MongoDB feature: test this"),
    ]
    found = 0
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in (".git", "venv", ".venv", "node_modules", "__pycache__")]
        for fn in files:
            if not fn.endswith(".py") or fn == "tgmongo.py":
                continue
            path = os.path.join(root, fn)
            with open(path, encoding="utf-8", errors="replace") as f:
                for no, line in enumerate(f, 1):
                    for pattern, why in rules:
                        if re.search(pattern, line):
                            found += 1
                            print(f"{path}:{no}: {why}\n    {line.strip()[:120]}")
    print(f"{found} line(s) to check" if found else "no known problem found (still test once)")
    return found


if __name__ == "__main__":
    import sys
    check(sys.argv[1] if len(sys.argv) > 1 else ".")
