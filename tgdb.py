"""
tgdb - a MongoDB-like document database on top of the backup tokens.

  * One backup token = one database. Same token, Authorization: Bearer <token>.
  * Durable copy  : AES-256-GCM encrypted segments in the Telegram backup group.
  * Working copy  : decrypted SQLite file on the SERVER DISK (never held in RAM). It is rebuilt from Telegram on
                    the first request after a restart, and dropped again when unused for CACHE_DAYS (30) or when the
                    disk is more than CACHE_PERCENT (70) full. Only fully uploaded databases are ever dropped.
  * Writes        : applied to disk at once, uploaded to Telegram in batches a few seconds later
                    (DB_FLUSH_SEC). POST /hapi/db/flush (or "sync": true) waits until they are on Telegram.
  * Manifest      : which Telegram messages make up a database -> MongoDB collection "backup_dbs" (MONGO_URI),
                    otherwise a JSON file next to the data.

Not a MongoDB wire-protocol server: apps talk HTTP (files/tgmongo.py gives a pymongo-like interface).
Indexes (unique / TTL), aggregation (tgagg.py), bulk writes and transactions are handled here.
"""
import base64, collections, datetime, hashlib, heapq, itertools, json, os, re, secrets, shutil, sqlite3, struct, threading, time, zlib

from bson import ObjectId, json_util
from bson.decimal128 import Decimal128
from bson.regex import Regex
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

JOPT = json_util.CANONICAL_JSON_OPTIONS


def dumps(v, **kw):
    return json_util.dumps(v, json_options=JOPT, separators=(",", ":"), ensure_ascii=False, **kw)


def loads(s):
    return json_util.loads(s, json_options=JOPT)


def _env_num(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return float(default)


class DbError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ── query / update engine ────────────────────────────────────────────────
def _type_key(v):
    """(type bracket, comparable value) - like Mongo, only values of the same bracket are compared."""
    if v is None:
        return (1, 0)
    if isinstance(v, bool):
        return (8, int(v))
    if isinstance(v, Decimal128):
        return (2, float(v.to_decimal()))
    if isinstance(v, (int, float)):
        return (2, v)
    if isinstance(v, str):
        return (3, v)
    if isinstance(v, dict):
        return (4, dumps(v))
    if isinstance(v, list):
        return (5, dumps(v))
    if isinstance(v, bytes):
        return (6, v)
    if isinstance(v, ObjectId):
        return (7, v.binary)
    if hasattr(v, "timestamp"):
        return (9, v.timestamp())
    return (10, repr(v))


def _values(doc, path):
    """All values found at a dotted path (arrays are walked through, like Mongo)."""
    cur = [doc]
    for part in path.split("."):
        nxt = []
        for node in cur:
            if isinstance(node, dict):
                if part in node:
                    nxt.append(node[part])
            elif isinstance(node, list):
                if part.isdigit():
                    if int(part) < len(node):
                        nxt.append(node[int(part)])
                else:
                    nxt.extend(x[part] for x in node if isinstance(x, dict) and part in x)
        cur = nxt
    return cur


def _regex(pattern, options=""):
    if isinstance(pattern, Regex):
        return pattern.try_compile()
    if len(str(pattern)) > 500:
        raise DbError("regex too long (max 500 characters)")
    flags = 0
    for ch, f in (("i", re.I), ("m", re.M), ("s", re.S), ("x", re.X)):
        if ch in (options or ""):
            flags |= f
    try:
        return re.compile(pattern, flags)
    except re.error as e:
        raise DbError(f"bad regex: {e}")


def _is_ops(c):
    return isinstance(c, dict) and bool(c) and all(str(k).startswith("$") for k in c)


def _match_cond(vals, cond):
    flat = []
    for v in vals:
        flat.append(v)
        if isinstance(v, list):
            flat.extend(v)

    def eq(x):
        if isinstance(x, (Regex, re.Pattern)):
            rx = _regex(x) if isinstance(x, Regex) else x
            return any(isinstance(v, str) and rx.search(v) for v in flat)
        if x is None and not vals:
            return True
        k = _type_key(x)
        return any(_type_key(v) == k for v in flat)

    if not _is_ops(cond):
        return eq(cond)
    for op, arg in cond.items():
        if op == "$eq":
            ok = eq(arg)
        elif op == "$ne":
            ok = not eq(arg)
        elif op in ("$gt", "$gte", "$lt", "$lte"):
            a = _type_key(arg)
            test = {"$gt": lambda v: v > a[1], "$gte": lambda v: v >= a[1],
                    "$lt": lambda v: v < a[1], "$lte": lambda v: v <= a[1]}[op]
            ok = any(_type_key(v)[0] == a[0] and test(_type_key(v)[1]) for v in flat)
        elif op in ("$in", "$nin"):
            if not isinstance(arg, list):
                raise DbError(f"{op} needs a list")
            ok = any(eq(x) for x in arg) == (op == "$in")
        elif op == "$exists":
            ok = bool(vals) == bool(arg)
        elif op == "$regex":
            rx = _regex(arg, cond.get("$options", ""))
            ok = any(isinstance(v, str) and rx.search(v) for v in flat)
        elif op == "$options":
            ok = True
        elif op == "$type":
            import tgmore
            ok = any(tgmore.has_type(v, arg) for v in (flat if arg not in ("array", 4) else vals))
        elif op == "$mod":
            ok = any(isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) % int(arg[0]) == int(arg[1])
                     for v in flat)
        elif op in ("$near", "$nearSphere", "$geoWithin"):
            import tgmore
            ok = tgmore.geo(vals, cond, op)
        elif op in ("$maxDistance", "$minDistance"):
            ok = True
        elif op == "$not":
            ok = not _match_cond(vals, arg if _is_ops(arg) else {"$eq": arg})
        elif op == "$size":
            ok = any(isinstance(v, list) and len(v) == arg for v in vals)
        elif op == "$all":
            ok = bool(arg) and all(eq(x) for x in arg)
        elif op == "$elemMatch":
            ok = any(isinstance(v, list) and any(
                (_match_cond([x], arg) if _is_ops(arg) else isinstance(x, dict) and match(x, arg)) for x in v)
                for v in vals)
        else:
            raise DbError(f"unsupported query operator {op}")
        if not ok:
            return False
    return True


def match(doc, flt):
    for k, cond in (flt or {}).items():
        if k in ("$and", "$or", "$nor"):
            if not isinstance(cond, list) or not cond:
                raise DbError(f"{k} needs a non-empty list")
            r = (all if k == "$and" else any)(match(doc, f) for f in cond)
            if (not r) if k != "$nor" else r:
                return False
        elif k == "$expr":
            import tgagg
            if not tgagg._truth(tgagg.ev(cond, doc, {})):
                return False
        elif k == "$comment":
            continue
        elif str(k).startswith("$"):
            raise DbError(f"unsupported query operator {k}")
        elif not _match_cond(_values(doc, k), cond):
            return False
    return True


def _parent(doc, path, create):
    parts = path.split(".")
    node = doc
    for p in parts[:-1]:
        if isinstance(node, list):
            if not p.isdigit() or int(p) >= len(node):
                if create:
                    raise DbError(f"cannot create path {path}")
                return None, None
            node = node[int(p)]
        elif isinstance(node, dict):
            if p not in node:
                if not create:
                    return None, None
                node[p] = {}
            node = node[p]
        else:
            if create:
                raise DbError(f"cannot create path {path}")
            return None, None
    last = parts[-1]
    if isinstance(node, list):
        if not last.isdigit() or int(last) >= len(node):
            if create:
                raise DbError(f"array index out of range: {path}")
            return None, None
        return node, int(last)
    if not isinstance(node, dict):
        if create:
            raise DbError(f"cannot create path {path}")
        return None, None
    return node, last


def _get(node, key):
    return node[key] if isinstance(node, list) else node.get(key)


_UPDATE_OPS = ("$set", "$unset", "$inc", "$push", "$pull", "$addToSet", "$setOnInsert", "$rename",
               "$min", "$max", "$mul", "$currentDate", "$pop", "$pullAll", "$bit")


def apply_update(doc, upd, inserting=False, flt=None, array_filters=None):
    """Return the updated copy of doc. upd = operator document ($set ...) or a full replacement."""
    doc = loads(dumps(doc))
    if not _is_ops(upd):
        if any(str(k).startswith("$") for k in upd):
            raise DbError("cannot mix $operators and plain fields in an update")
        new = dict(upd)
        if "_id" in new and "_id" in doc and _type_key(new["_id"]) != _type_key(doc["_id"]):
            raise DbError("_id cannot be changed")
        if "_id" in doc:
            new["_id"] = doc["_id"]
        return new
    for op, fields in upd.items():
        if op not in _UPDATE_OPS:
            raise DbError(f"unsupported update operator {op}")
        if not isinstance(fields, dict):
            raise DbError(f"{op} needs an object")
        if op == "$setOnInsert" and not inserting:
            continue
        todo = list(fields.items())
        if any("$" in p for p, _ in todo):
            import tgmore
            todo = [(q, v) for p, v in todo for q in tgmore.expand(doc, p, flt, array_filters)]
        for path, val in todo:
            if (path == "_id" or path.startswith("_id.")) and "_id" in doc:
                if op == "$set" and path == "_id" and _type_key(val) == _type_key(doc["_id"]):
                    continue
                raise DbError("_id cannot be changed")
            if op in ("$unset", "$pull", "$pop", "$pullAll"):
                node, key = _parent(doc, path, False)
                if node is None:
                    continue
                if op == "$unset":
                    if isinstance(node, dict):
                        node.pop(key, None)
                    else:
                        node[key] = None
                elif op == "$pop":
                    arr = _get(node, key)
                    if isinstance(arr, list) and arr:
                        arr.pop(0 if val == -1 else -1)
                elif op == "$pullAll" and isinstance(_get(node, key), list):
                    gone = [_type_key(v) for v in val]
                    node[key] = [x for x in node[key] if _type_key(x) not in gone]
                elif op == "$pull" and isinstance(_get(node, key), list):
                    def drop(x):
                        if _is_ops(val):
                            return _match_cond([x], val)
                        if isinstance(val, dict) and val and isinstance(x, dict):
                            return match(x, val)
                        return _type_key(x) == _type_key(val)
                    node[key] = [x for x in node[key] if not drop(x)]
                continue
            if op == "$rename":
                node, key = _parent(doc, path, False)
                if isinstance(node, dict) and key in node:
                    moved = node.pop(key)
                    tn, tk = _parent(doc, str(val), True)
                    tn[tk] = moved
                continue
            node, key = _parent(doc, path, True)
            if op in ("$set", "$setOnInsert"):
                node[key] = val
            elif op == "$inc":
                old = _get(node, key)
                old = 0 if old is None else old
                if not isinstance(old, (int, float)) or not isinstance(val, (int, float)):
                    raise DbError(f"$inc needs numbers ({path})")
                node[key] = old + val
            elif op == "$mul":
                node[key] = (_get(node, key) or 0) * val
            elif op in ("$min", "$max"):
                old = _get(node, key)
                missing = key not in node if isinstance(node, dict) else False
                if missing or (_type_key(val) < _type_key(old) if op == "$min" else _type_key(val) > _type_key(old)):
                    node[key] = val
            elif op == "$currentDate":
                node[key] = datetime.datetime.now(datetime.timezone.utc)
            elif op == "$bit":
                n = _get(node, key) or 0
                for kind, v in val.items():
                    n = n & v if kind == "and" else n | v if kind == "or" else n ^ v
                node[key] = n
            else:                                   # $push / $addToSet
                arr = _get(node, key)
                if arr is None:
                    arr = []
                if not isinstance(arr, list):
                    raise DbError(f"{op}: {path} is not an array")
                if isinstance(val, dict) and "$each" in val and len(val) > 1:
                    raise DbError(f"{op}: only $each is supported")
                items = val["$each"] if isinstance(val, dict) and "$each" in val else [val]
                for it in items:
                    if op == "$push" or all(_type_key(x) != _type_key(it) for x in arr):
                        arr.append(it)
                node[key] = arr
    return doc


def project(doc, projection):
    if not projection:
        return doc
    inc = [k for k, v in projection.items() if v and k != "_id"]
    exc = [k for k, v in projection.items() if not v and k != "_id"]
    if inc and exc:
        raise DbError("projection cannot mix include and exclude")
    if inc:
        out = {}
        for path in inc:
            node, key = _parent(doc, path, False)
            if isinstance(node, dict) and key in node:
                tn, tk = _parent(out, path, True)
                tn[tk] = node[key]
        if projection.get("_id", 1) and "_id" in doc:
            out["_id"] = doc["_id"]
        return out
    out = loads(dumps(doc))
    for path in exc + ([] if projection.get("_id", 1) else ["_id"]):
        node, key = _parent(out, path, False)
        if isinstance(node, dict):
            node.pop(key, None)
    return out


# ── encryption: framed AES-256-GCM, constant memory ──────────────────────
MAGIC, FRAME = b"TGDB1", 1 << 20


def encrypt_lines(lines, out_path, key, aad):
    """gzip + encrypt an iterable of text lines into out_path."""
    aes, prefix, n = AESGCM(key), secrets.token_bytes(8), 0
    comp = zlib.compressobj(6, zlib.DEFLATED, 31)
    buf = bytearray()
    with open(out_path, "wb") as f:
        f.write(MAGIC + prefix)

        def frame(data, last):
            nonlocal n
            ct = aes.encrypt(prefix + struct.pack(">I", n), bytes(data), aad + (b"L" if last else b"M"))
            f.write(struct.pack(">I", len(ct) | (0x80000000 if last else 0)) + ct)
            n += 1

        for line in lines:
            buf += comp.compress(line.encode() + b"\n")
            while len(buf) > FRAME:
                frame(buf[:FRAME], False)
                del buf[:FRAME]
        buf += comp.flush()
        while len(buf) > FRAME:
            frame(buf[:FRAME], False)
            del buf[:FRAME]
        frame(buf, True)


def decrypt_lines(path, key, aad):
    aes, decomp, pending, n = AESGCM(key), zlib.decompressobj(31), b"", 0
    with open(path, "rb") as f:
        head = f.read(len(MAGIC) + 8)
        if head[:len(MAGIC)] != MAGIC:
            raise IOError("not a tgdb segment")
        prefix = head[len(MAGIC):]
        while True:
            raw = f.read(4)
            if len(raw) != 4:
                raise IOError("segment is truncated")
            word = struct.unpack(">I", raw)[0]
            last = bool(word & 0x80000000)
            ct = f.read(word & 0x7FFFFFFF)
            data = aes.decrypt(prefix + struct.pack(">I", n), ct, aad + (b"L" if last else b"M"))
            n += 1
            while data:                     # at most FRAME bytes per step: compressible data cannot blow up RAM
                pending += decomp.decompress(data, FRAME)
                data = decomp.unconsumed_tail
                if b"\n" in pending:
                    parts = pending.split(b"\n")
                    pending = parts.pop()
                    for p in parts:
                        yield p.decode()
            if last:
                break
    if pending:
        yield pending.decode()


def _needles(flt):
    """SQL pre-filter for string / ObjectId equality. A matching document MUST contain the encoded value, so
    rows without it are skipped before the (slow) JSON decode. match() still checks every surviving row."""
    out = []
    for k, cond in (flt or {}).items():
        if str(k).startswith("$"):
            continue
        if isinstance(cond, dict) and set(cond) == {"$eq"}:
            cond = cond["$eq"]
        vals = cond["$in"] if isinstance(cond, dict) and set(cond) == {"$in"} else [cond]
        if isinstance(vals, list) and 0 < len(vals) <= 50 and all(type(v) in (str, ObjectId) for v in vals):
            out.append([dumps(v) for v in vals])
    return out[:8]


# ── secondary indexes ──
IDX = "system.idx"                      # index definitions are ordinary documents, so Telegram keeps them too
TXN_IDLE, TXN_MAX = 30, 60              # seconds: an abandoned transaction is rolled back


def _ikey(v):
    if isinstance(v, datetime.datetime) and v.tzinfo is None:
        v = v.replace(tzinfo=datetime.timezone.utc)
    t, x = _type_key(v)
    if t == 2 and isinstance(x, float) and x.is_integer():
        x = int(x)
    return f"{t}:{int(x) if isinstance(x, int) else x!r}"


def _entries(defn, doc):
    """Index keys of one document (arrays give one key per element, like Mongo)."""
    if any(d in ("text", "2d", "2dsphere") for _, d in defn["keys"]):
        return []
    if defn.get("partial") and not match(doc, defn["partial"]):
        return []
    columns, present = [], False
    for field, _ in defn["keys"]:
        vals = _values(doc, field)
        present = present or bool(vals)
        items = [x for v in vals for x in (v if isinstance(v, list) else [v])]
        columns.append(sorted({_ikey(x) for x in items}) or [_ikey(None)])
    if defn.get("sparse") and not present:
        return []
    out = list(itertools.islice(itertools.product(*columns), 5001))
    if len(out) > 5000:
        raise DbError("an array is too large to be indexed", 413)
    return ["\x1f".join(p) for p in out]


def _defs(c, coll=None):
    out = [loads(r[0]) for r in c.execute("SELECT d FROM docs WHERE c=?", (IDX,))]
    return [d for d in out if coll is None or d["coll"] == coll]


def _index_doc(c, defs, coll, k, doc):
    c.execute("DELETE FROM ix WHERE c=? AND k=?", (coll, k))
    if doc is None:
        return
    for d in defs:
        for v in _entries(d, doc):
            if d.get("unique") and c.execute("SELECT 1 FROM ix WHERE c=? AND n=? AND v=? AND k<>?",
                                             (coll, d["name"], v, k)).fetchone():
                raise DbError(f"E11000 duplicate key error: {coll} index: {d['name']}", 409)
            c.execute("INSERT OR IGNORE INTO ix(c,n,v,k) VALUES(?,?,?,?)", (coll, d["name"], v, k))


def _rebuild_indexes(c):
    c.execute("DELETE FROM ix")
    for d in _defs(c):
        for k, raw in c.execute("SELECT k,d FROM docs WHERE c=?", (d["coll"],)).fetchall():
            for v in _entries(d, loads(raw)):
                c.execute("INSERT OR IGNORE INTO ix(c,n,v,k) VALUES(?,?,?,?)", (d["coll"], d["name"], v, k))


def _index_filter(c, coll, flt):
    """(sql, args) narrowing the scan when the filter has an equality on every field of some index."""
    usable = {}
    for k, cond in (flt or {}).items():
        if isinstance(cond, dict) and set(cond) == {"$eq"}:
            cond = cond["$eq"]
        vals = cond["$in"] if isinstance(cond, dict) and set(cond) == {"$in"} else [cond]
        if isinstance(vals, list) and 0 < len(vals) <= 100 and all(
                type(v).__name__ in ("str", "ObjectId", "int", "Int64", "float", "bool", "datetime") for v in vals):
            usable[k] = [_ikey(v) for v in vals]
    if not usable:
        return None
    for d in sorted(_defs(c, coll), key=lambda d: -len(d["keys"])):
        if d.get("sparse") or d.get("partial") or any(x in ("text", "2d", "2dsphere") for _, x in d["keys"]) or not all(f in usable for f, _ in d["keys"]):
            continue
        keys = ["\x1f".join(p) for p in itertools.islice(itertools.product(*[usable[f] for f, _ in d["keys"]]), 501)]
        if len(keys) <= 500:
            marks = ",".join("?" * len(keys))
            return f" AND k IN (SELECT k FROM ix WHERE c=? AND n=? AND v IN ({marks}))", [coll, d["name"], *keys]
    return None


# ── manifest store ───────────────────────────────────────────────────────
class MetaStore:
    """MongoDB when MONGO_URI is set (errors are raised, never silently replaced by an empty database), else JSON."""

    def __init__(self, directory):
        self.dir = directory
        self._client = None

    def _coll(self):
        uri = os.environ.get("MONGO_URI") or os.environ.get("MONGODB_URI")
        if not uri:
            return None
        if self._client is None:
            from pymongo import MongoClient
            self._client = MongoClient(uri, serverSelectionTimeoutMS=6000, socketTimeoutMS=10000, maxPoolSize=4)
        return self._client[os.environ.get("MONGO_DB", "tgbackup")]["backup_dbs"]

    def load(self, dbid):
        coll = self._coll()
        if coll is not None:
            d = coll.find_one({"_id": dbid})
            if d:
                d.pop("_id", None)
            return d
        try:
            with open(os.path.join(self.dir, dbid + ".json")) as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def save(self, dbid, meta):
        coll = self._coll()
        if coll is not None:
            coll.replace_one({"_id": dbid}, dict(meta), upsert=True)
            return
        os.makedirs(self.dir, exist_ok=True)
        tmp = os.path.join(self.dir, dbid + ".json.tmp")
        with open(tmp, "w") as f:
            json.dump(meta, f)
        os.replace(tmp, tmp[:-4])


# ── engine ───────────────────────────────────────────────────────────────
_NAME_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,119}$")
MAX_DOC = 24 << 20                        # Extended JSON is larger than the 16 MB BSON limit
MAX_RESULT = 32 << 20


class Engine:
    """upload(token, path, filename) -> msg_id ; download(msg_id, size, path) ; trash(token, [msg_id])
    ready() -> True when Telegram is connected (and, after a redeploy, the old instance is gone)."""

    def __init__(self, root, upload, download, trash, ready, tokens, part_bytes=1990 << 20):
        self.root = root
        os.makedirs(root, mode=0o700, exist_ok=True)
        self.upload, self.download, self.trash, self.ready = upload, download, trash, ready
        self.tokens = tokens                      # the token_manager module
        self.meta = MetaStore(os.path.join(tokens.DATA_DIR, "tgdb_meta"))
        self.part_bytes = part_bytes
        self._locks, self._guard = {}, threading.Lock()
        self._dirty = {}                          # dbid -> [first_write, last_write]
        self._seen = set()                        # dbids verified against the manifest in this process
        self._retry_at = 0.0
        self._errors = {}                         # dbid -> last upload error
        self._wake = threading.Event()
        self._gates = {}                          # dbid -> one writer at a time (a transaction keeps it)
        self._txns = {}                           # txn id -> session
        self._watching = {}                       # dbid -> record changes until this time
        self._committed = collections.OrderedDict()   # recent commits, so a repeated commit is harmless

    # ── helpers ──
    def _lock(self, dbid, kind="data"):
        with self._guard:
            return self._locks.setdefault((dbid, kind), threading.RLock())

    def _path(self, dbid):
        return os.path.join(self.root, dbid + ".sqlite")

    def _conn(self, path):
        c = sqlite3.connect(path, timeout=30, isolation_level=None)
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def _init_file(self, path):
        c = self._conn(path)
        c.execute("CREATE TABLE IF NOT EXISTS docs(c TEXT, k TEXT, d TEXT, PRIMARY KEY(c,k))")
        c.execute("CREATE TABLE IF NOT EXISTS oplog(seq INTEGER PRIMARY KEY, o TEXT, c TEXT, k TEXT, d TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, v TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS docs_c ON docs(c)")      # (c, rowid): ordered reads without sorting
        c.execute("CREATE TABLE IF NOT EXISTS ix(c TEXT, n TEXT, v TEXT, k TEXT, PRIMARY KEY(c,n,v,k)) WITHOUT ROWID")
        c.execute("CREATE INDEX IF NOT EXISTS ix_doc ON ix(c,k)")
        c.execute("CREATE TABLE IF NOT EXISTS changes(seq INTEGER PRIMARY KEY, o TEXT, c TEXT, k TEXT, d TEXT)")
        os.chmod(path, 0o600)
        return c

    @staticmethod
    def _kv(c, key, default="0"):
        r = c.execute("SELECT v FROM kv WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    @staticmethod
    def _set(c, key, v):
        c.execute("INSERT INTO kv(key,v) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET v=excluded.v", (key, str(v)))

    def _master_keys(self):
        keys = [os.environ.get(n, "").strip() for n in ("DB_MASTER_KEY", "SESSION_KEY")]
        keys = [hashlib.sha256(b"tgdb-wrap|" + k.encode()).digest() for k in keys if k]
        if not keys:
            raise DbError("server has no DB_MASTER_KEY / SESSION_KEY", 503)
        return keys

    def _wrap(self, dek, dbid):
        nonce = secrets.token_bytes(12)
        return base64.b64encode(nonce + AESGCM(self._master_keys()[0]).encrypt(nonce, dek, dbid.encode())).decode()

    def _unwrap(self, meta, dbid):
        raw = base64.b64decode(meta["key"])
        for k in self._master_keys():
            try:
                return AESGCM(k).decrypt(raw[:12], raw[12:], dbid.encode())
            except Exception:
                pass
        raise DbError("cannot decrypt this database: DB_MASTER_KEY / SESSION_KEY was changed", 503)

    def _meta(self, dbid):
        try:
            return self.meta.load(dbid)
        except Exception as e:
            raise DbError(f"manifest store unreachable: {type(e).__name__}", 503)

    # ── open (hydrate from Telegram if needed) ──
    def open(self, token):
        """-> (dbid, path). Call without holding locks."""
        if not self.ready():
            raise DbError("server is starting up, retry in a few seconds", 503)
        dbid = self.tokens.db_id(token)
        if not dbid:
            raise DbError("could not save the database id (MongoDB unreachable?) - retry", 503)
        with self._lock(dbid):
            os.makedirs(self.root, mode=0o700, exist_ok=True)      # a temp-disk cleaner may remove the folder
            path = self._path(dbid)
            if dbid in self._seen and os.path.exists(path):
                os.utime(path, None)
                return dbid, path
            meta = self._meta(dbid)
            if meta is None:
                if not os.path.exists(path):
                    dek = secrets.token_bytes(32)
                    try:
                        self.meta.save(dbid, {"key": self._wrap(dek, dbid), "segments": [], "gen": ""})
                    except DbError:
                        raise
                    except Exception as e:
                        raise DbError(f"manifest store unreachable: {type(e).__name__}", 503)
                    meta = self._meta(dbid)
                else:
                    raise DbError("local data exists but its manifest is missing - not touching it", 503)
            self._unwrap(meta, dbid)              # fail early when the key is wrong
            if not self._local_is_current(path, meta):
                self._hydrate(dbid, path, meta)
            c = self._init_file(path)
            try:
                c.execute("PRAGMA journal_mode=WAL")
                if int(self._kv(c, "seq")) > int(self._kv(c, "synced")):
                    self._mark(dbid)
            finally:
                c.close()
            self._seen.add(dbid)
            os.utime(path, None)
            return dbid, path

    def _local_is_current(self, path, meta):
        if not os.path.exists(path):
            return False
        c = self._init_file(path)
        try:
            gen = self._kv(c, "gen", "")
            last = meta["segments"][-1]["seq_to"] if meta["segments"] else 0
            if gen == meta.get("gen", ""):
                return True
            if gen == meta.get("prev_gen") and int(self._kv(c, "seq")) >= last:   # crashed right after an upload
                c.execute("DELETE FROM oplog WHERE seq<=?", (last,))
                self._set(c, "synced", last)
                self._set(c, "gen", meta["gen"])
                return True
            return False
        finally:
            c.close()

    def _hydrate(self, dbid, path, meta):
        key = self._unwrap(meta, dbid)
        segs = meta["segments"]
        base = max((i for i, s in enumerate(segs) if s["base"]), default=0)
        tmp, enc = path + ".tmp", path + ".enc"
        for p in (tmp, enc, path, path + "-wal", path + "-shm"):
            if os.path.exists(p):
                os.remove(p)
        c = self._init_file(tmp)
        try:
            t0 = time.time()
            for seg in segs[base:]:
                with open(enc, "wb") as out:
                    for i, part in enumerate(seg["parts"]):
                        piece = f"{enc}.{i}"
                        self.download(part["msg_id"], part["size"], piece)
                        with open(piece, "rb") as f:
                            shutil.copyfileobj(f, out, 1 << 20)
                        os.remove(piece)
                if _sha_file(enc) != seg["sha256"]:
                    raise IOError("segment checksum mismatch")
                c.execute("BEGIN")
                for line in decrypt_lines(enc, key, dbid.encode()):
                    op = json.loads(line)
                    self._apply(c, op["o"], op["c"], op.get("k"), op.get("d"))
                c.execute("COMMIT")
            c.execute("BEGIN")
            _rebuild_indexes(c)
            c.execute("COMMIT")
            last = segs[-1]["seq_to"] if segs else 0
            total = c.execute("SELECT COALESCE(SUM(LENGTH(CAST(d AS BLOB))),0) FROM docs").fetchone()[0]
            for k, v in (("seq", last), ("synced", last), ("bytes", total), ("gen", meta.get("gen", ""))):
                self._set(c, k, v)
            c.close()
            os.replace(tmp, path)
            if segs:
                print(f"[tgdb] {dbid} restored from Telegram in {time.time() - t0:.1f}s", flush=True)
        except Exception as e:
            c.close()
            if os.path.exists(tmp):
                os.remove(tmp)
            raise DbError(f"could not restore the database from Telegram: {e}", 503)
        finally:
            for p in [enc] + [f"{enc}.{i}" for i in range(64)]:
                if os.path.exists(p):
                    os.remove(p)

    @staticmethod
    def _apply(c, o, coll, k, d):
        if o == "put":
            c.execute("INSERT INTO docs(c,k,d) VALUES(?,?,?) ON CONFLICT(c,k) DO UPDATE SET d=excluded.d", (coll, k, d))
        elif o == "del":
            c.execute("DELETE FROM docs WHERE c=? AND k=?", (coll, k))
        elif o == "drop":
            c.execute("DELETE FROM docs WHERE c=?", (coll,))

    def _mark(self, dbid):
        now = time.time()
        self._dirty.setdefault(dbid, [now, now])[1] = now
        self._wake.set()

    # ── operations ──
    def _rows(self, c, coll, flt, after=0):
        """Cursor of (rowid, key, json) candidates in insertion order. Uses the primary key for a string /
        ObjectId _id, otherwise the text pre-filter."""
        flt = flt or {}
        sql, args = "SELECT rowid,k,d FROM docs WHERE c=?", [coll]
        if after:
            sql, args = sql + " AND rowid>?", args + [after]
        ident = flt.get("_id")                              # numbers can be int32/int64/double -> no shortcut
        if isinstance(ident, (str, ObjectId)):
            return c.execute(sql + " AND k=?", args + [dumps(ident, sort_keys=True)])
        hit = _index_filter(c, coll, flt)
        if hit:
            return c.execute(sql + hit[0] + " ORDER BY rowid", args + hit[1])
        for alts in _needles(flt):
            sql += " AND (" + " OR ".join(["instr(d,?)>0"] * len(alts)) + ")"
            args += alts
        return c.execute(sql + " ORDER BY rowid", args)

    def _matcher(self, c, coll, flt):
        """-> (filter without $text, matches(doc), score(doc) or None)."""
        flt = dict(flt or {})
        spec = flt.pop("$text", None)
        if spec is None:
            return flt, (lambda doc: match(doc, flt)), None
        import tgmore
        index = next((d for d in _defs(c, coll) if any(t == "text" for _, t in d["keys"])), None)
        if index is None:
            raise DbError("$text needs a text index: create_index([('field', 'text')])")
        score = tgmore.text_search(spec, [f for f, t in index["keys"] if t == "text"], index.get("weights") or {})
        return flt, (lambda doc: score(doc) > 0 and match(doc, flt)), score

    def _scan(self, c, coll, flt):
        """Yield (key, doc) matching flt."""
        rest, ok, _ = self._matcher(c, coll, flt)
        for _, k, d in self._rows(c, coll, rest):
            doc = loads(d)
            if ok(doc):
                yield k, doc

    READS = ("find", "count", "collections", "status", "aggregate", "list_indexes")
    WRITES = ("insert", "import", "update", "delete", "drop", "create_index", "drop_index", "bulk", "rename")

    def changes(self, token, coll, since):
        """Change feed for watch(): recorded only while somebody is watching, newest 1000 kept on disk."""
        dbid, path = self.open(token)
        with self._guard:
            self._watching[dbid] = time.time() + 60
        with self._lock(dbid):
            c = self._open_existing(path)
        try:
            newest = c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]
            if since is None:
                return {"events": [], "next": int(self._kv(c, "seq"))}
            oldest = c.execute("SELECT COALESCE(MIN(seq),0) FROM changes").fetchone()[0]
            if oldest and since + 1 < oldest and c.execute("SELECT COUNT(*) FROM changes").fetchone()[0] >= 1000:
                raise DbError("change stream fell too far behind - open a new one", 410)
            events, last = [], since
            for seq, o, cc, k, d in c.execute("SELECT seq,o,c,k,d FROM changes WHERE seq>? ORDER BY seq LIMIT 200",
                                              (since,)).fetchall():
                last = seq
                if not coll or cc == coll or (coll.endswith(".") and cc.startswith(coll)):
                    events.append({"operationType": o, "ns": cc, "documentKey": {"_id": loads(k)},
                                   **({"fullDocument": loads(d)} if d else {})})
            return {"events": events, "next": max(last, min(since, newest))}
        finally:
            c.close()

    def run(self, token, op, body, limit_bytes):
        if op == "changes":
            return self.changes(token, str(body.get("collection") or ""), body.get("since"))
        dbid, path = self.open(token)
        if op == "txn_begin":
            return self._txn_begin(dbid, path)
        if op in ("txn_commit", "txn_abort"):
            return self._txn_end(dbid, str(body.get("txn")), op == "txn_commit")
        coll = str(body.get("collection") or "")
        if op not in ("collections", "status"):
            if not _NAME_OK.match(coll):
                raise DbError("collection: 1-120 characters A-Z a-z 0-9 _ . -")
            if coll == IDX and op in self.WRITES:
                raise DbError(f"{IDX} is managed by the server")
        flt = body.get("filter") or {}
        if not isinstance(flt, dict):
            raise DbError("filter must be an object")
        if body.get("txn"):
            return self._in_txn(dbid, str(body["txn"]), op, coll, flt, body, limit_bytes)
        if op in self.READS:
            # The lock is held only to take a WAL snapshot; the slow part runs in parallel with writes and reads.
            with self._lock(dbid):
                c = self._open_existing(path)
                try:
                    c.execute("BEGIN")
                    self._kv(c, "seq")
                except BaseException:
                    c.close()
                    raise
            try:
                return self._read(c, dbid, op, coll, flt, body, limit_bytes)
            finally:
                c.close()
        gate = self._acquire_gate(dbid)
        try:
            with self._lock(dbid):
                c = self._open_existing(path)
                try:
                    c.execute("BEGIN IMMEDIATE")
                    try:
                        before = int(self._kv(c, "seq"))
                        res = self._apply_op(c, op, coll, flt, body, limit_bytes)
                        changed = int(self._kv(c, "seq")) != before
                        c.execute("COMMIT")
                    except BaseException:
                        c.execute("ROLLBACK")
                        raise
                    if changed:
                        self._mark(dbid)
                    return res
                finally:
                    c.close()
        finally:
            gate.release()

    def _open_existing(self, path, **kw):
        if not os.path.exists(path):          # evicted between open() and here
            raise DbError("database was just evicted, retry", 503)
        c = sqlite3.connect(path, timeout=30, isolation_level=None, **kw)
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def _apply_op(self, c, op, coll, flt, body, limit_bytes):
        was = int(self._kv(c, "bytes"))
        watched = any(t > time.time() for t in list(self._watching.values()))
        start = int(self._kv(c, "seq"))
        res = self._bulk(c, coll, body) if op == "bulk" else self._write(c, op, coll, flt, body)
        if watched:
            c.execute("INSERT OR REPLACE INTO changes(seq,o,c,k,d) SELECT seq, CASE o WHEN 'put' THEN 'upsert' "
                      "ELSE 'delete' END, c, k, d FROM oplog WHERE seq>? AND k IS NOT NULL AND c<>?", (start, IDX))
            c.execute("DELETE FROM changes WHERE seq <= (SELECT MAX(seq) FROM changes) - 1000")
        res.pop("_was", None)
        now = int(self._kv(c, "bytes"))
        if now > limit_bytes and now > was:
            raise DbError(f"database would exceed the token limit ({limit_bytes >> 20} MB) - raise it with /setlimit",
                          413)
        return res

    def _bulk(self, c, coll, body):
        ops = body.get("ops")
        if not isinstance(ops, list) or not ops:
            raise DbError("ops: non-empty list required")
        out = {"inserted": 0, "matched": 0, "modified": 0, "deleted": 0, "upserted": [], "errors": []}
        for i, o in enumerate(ops):
            c.execute("SAVEPOINT b")
            try:
                if o.get("op") == "insert":
                    out["inserted"] += len(self._write(c, "insert", coll, {}, {"documents": [o["document"]]})
                                           ["inserted_ids"])
                elif o.get("op") == "update":
                    r = self._write(c, "update", coll, o.get("filter") or {}, o)
                    out["matched"] += r["matched"]
                    out["modified"] += r["modified"]
                    if r["upserted_id"] is not None:
                        out["upserted"].append({"index": i, "_id": r["upserted_id"]})
                elif o.get("op") == "delete":
                    out["deleted"] += self._write(c, "delete", coll, o.get("filter") or {}, o)["deleted"]
                else:
                    raise DbError("unknown bulk operation")
                c.execute("RELEASE b")
            except DbError as e:
                c.execute("ROLLBACK TO b")
                c.execute("RELEASE b")
                out["errors"].append({"index": i, "code": 11000 if e.status == 409 else 2, "errmsg": str(e)})
                if body.get("ordered", True):
                    break
        return out

    # ── transactions ──
    def _acquire_gate(self, dbid, wait=15):
        with self._guard:
            gate = self._gates.setdefault(dbid, threading.Lock())
        end = time.time() + wait
        while not gate.acquire(timeout=0.5):
            self._reap()
            if time.time() > end:
                raise DbError("database is busy (another transaction is open), retry", 503)
        return gate

    def _txn_begin(self, dbid, path):
        gate = self._acquire_gate(dbid)
        try:
            with self._lock(dbid):
                c = self._open_existing(path, check_same_thread=False)   # later requests use other threads
                c.execute("BEGIN IMMEDIATE")
        except BaseException:
            gate.release()
            raise
        txid = secrets.token_hex(16)
        self._txns[txid] = {"dbid": dbid, "c": c, "gate": gate, "lock": threading.Lock(),
                            "seq": int(self._kv(c, "seq")), "start": time.time(), "used": time.time()}
        return {"txn": txid}

    def _close_txn(self, txid, s, commit):
        """Caller holds s["lock"]."""
        if self._txns.pop(txid, None) is None:
            return
        try:
            changed = int(self._kv(s["c"], "seq")) != s["seq"]
            s["c"].execute("COMMIT" if commit else "ROLLBACK")
            if commit:
                self._committed[txid] = True
                while len(self._committed) > 1000:
                    self._committed.popitem(last=False)
                if changed:
                    self._mark(s["dbid"])
        finally:
            s["c"].close()
            s["gate"].release()

    def _txn_end(self, dbid, txid, commit):
        s = self._txns.get(txid)
        if s and s["dbid"] == dbid:
            with s["lock"]:
                if txid in self._txns:
                    self._close_txn(txid, s, commit)
                    return {"txn": txid}
        if commit and txid not in self._committed:
            raise DbError("transaction was not found or has expired - nothing was saved", 410)
        return {"txn": txid}

    def _in_txn(self, dbid, txid, op, coll, flt, body, limit_bytes):
        s = self._txns.get(txid)
        if not s or s["dbid"] != dbid:
            raise DbError("transaction was not found or has expired", 410)
        with s["lock"]:
            if txid not in self._txns:
                raise DbError("transaction was not found or has expired", 410)
            s["used"] = time.time()
            try:
                if op in self.READS:
                    return self._read(s["c"], dbid, op, coll, flt, body, limit_bytes)
                if op not in self.WRITES:
                    raise DbError("unknown operation", 404)
                res = self._apply_op(s["c"], op, coll, flt, body, limit_bytes)
                if res.get("errors"):
                    raise DbError(res["errors"][0]["errmsg"], 409)
                return res
            except BaseException:
                self._close_txn(txid, s, False)        # as in Mongo, an error aborts the transaction
                raise
            finally:
                s["used"] = time.time()

    def _reap(self):
        now = time.time()
        for txid, s in list(self._txns.items()):
            if (now - s["used"] > TXN_IDLE or now - s["start"] > TXN_MAX) and s["lock"].acquire(blocking=False):
                try:
                    self._close_txn(txid, s, False)
                finally:
                    s["lock"].release()

    # ── TTL ──
    def expire(self):
        """Delete documents whose TTL index time has passed (databases that are open on this server)."""
        for dbid in list(self._seen):
            path = self._path(dbid)
            with self._guard:
                gate = self._gates.setdefault(dbid, threading.Lock())
            if not os.path.exists(path) or not gate.acquire(blocking=False):
                continue
            try:
                with self._lock(dbid):
                    c = self._conn(path)
                    try:
                        ttl = [d for d in _defs(c) if d.get("ttl") is not None]
                        if not ttl:
                            continue
                        c.execute("BEGIN IMMEDIATE")
                        gone = 0
                        for d in ttl:
                            keys = [r[0] for r in c.execute(
                                "SELECT DISTINCT k FROM ix WHERE c=? AND n=? AND substr(v,1,2)='9:' "
                                "AND CAST(substr(v,3) AS REAL)<=? LIMIT 1000",
                                (d["coll"], d["name"], time.time() - d["ttl"]))]
                            if keys:
                                gone += self._write(c, "expire", d["coll"], {}, {"keys": keys})["deleted"]
                        c.execute("COMMIT")
                        if gone:
                            self._mark(dbid)
                    finally:
                        c.close()                  # closing also rolls back after an error
            finally:
                gate.release()

    def _read(self, c, dbid, op, coll, flt, body, limit_bytes):
        if op == "collections":
            return {"collections": [r[0] for r in c.execute("SELECT DISTINCT c FROM docs WHERE c<>? ORDER BY c",
                                                            (IDX,))]}
        if op == "status":
            meta = self._meta(dbid) or {"segments": []}
            return {"documents": c.execute("SELECT COUNT(*) FROM docs WHERE c<>?", (IDX,)).fetchone()[0],
                    "bytes": int(self._kv(c, "bytes")), "limit_bytes": limit_bytes,
                    "pending_writes": c.execute("SELECT COUNT(*) FROM oplog").fetchone()[0],
                    "on_telegram": int(self._kv(c, "seq")) == int(self._kv(c, "synced")),
                    "segments": len(meta["segments"]), "last_upload_error": self._errors.get(dbid, "")}
        if op == "find":
            return self._find(c, coll, flt, body)
        if op == "list_indexes":
            return {"indexes": _defs(c, coll)}
        if op == "aggregate":
            return self._aggregate(c, coll, body)
        if not flt:
            return {"count": c.execute("SELECT COUNT(*) FROM docs WHERE c=?", (coll,)).fetchone()[0]}
        return {"count": sum(1 for _ in self._scan(c, coll, flt))}

    def _aggregate(self, c, coll, body):
        import tgagg
        pipeline = body.get("pipeline")
        if not isinstance(pipeline, list):
            raise DbError("pipeline must be a list")
        prefix = str(body.get("prefix") or "")
        first = {}
        if pipeline and isinstance(pipeline[0], dict) and set(pipeline[0]) == {"$match"}:
            first, pipeline = pipeline[0]["$match"], pipeline[1:]      # uses _id / indexes / pre-filter
        docs = (d for _, d in self._scan(c, coll, first))
        out, size = [], 0
        for doc in tgagg.run(docs, pipeline, lambda name: (d for _, d in self._scan(c, prefix + name, {}))):
            size += len(dumps(doc))
            if size > MAX_RESULT:
                raise DbError("aggregation result is larger than 32 MB - add $limit / $project", 413)
            out.append(doc)
        return {"documents": out}

    def _find(self, c, coll, flt, body):
        limit = min(max(int(body.get("limit") or 1000), 1), 5000)
        skip = max(int(body.get("skip") or 0), 0)
        after = max(int(body.get("after") or 0), 0)        # keyset paging: much faster than a big skip
        sort = body.get("sort") or []
        if isinstance(sort, dict):
            sort = list(sort.items())
        projection = dict(body.get("projection") or {}) or None
        rest, ok, score = self._matcher(c, coll, flt)
        metas = [k for k, v in (projection or {}).items() if isinstance(v, dict) and "$meta" in v]
        for k in metas:
            del projection[k]
        slices = {k: projection.pop(k) for k, v in list((projection or {}).items())
                  if isinstance(v, dict) and ("$slice" in v or "$elemMatch" in v)}
        near = next(((f, op) for f, cond in rest.items() if isinstance(cond, dict)
                     for op in ("$near", "$nearSphere") if op in cond), None)
        order = None
        if near and not sort:                              # $near returns the closest first
            import tgmore
            centre = tgmore.near_spec(rest[near[0]], near[1])[0]
            sort = [("$near", 1)]
            order = lambda doc: min(tgmore.distance(centre, p) for p in
                                    map(tgmore._point, _values(doc, near[0])) if p)
        sort = [(f, d) for f, d in sort]

        def matching():
            for rowid, k, d in self._rows(c, coll, rest, 0 if sort else after):
                if flt:
                    doc = loads(d)
                    if not ok(doc):
                        continue
                    yield rowid, d, doc
                else:
                    yield rowid, d, None                   # decode only what is returned

        if sort:
            class Key:
                __slots__ = ("v", "rowid")

                def __init__(s, rowid, doc):
                    s.rowid, s.v = rowid, []
                    for f, direction in sort:
                        if isinstance(direction, dict):            # {"$meta": "textScore"}
                            s.v.append(((2, score(doc) if score else 0), -1))
                            continue
                        vals = [order(doc)] if f == "$near" else _values(doc, f)
                        s.v.append((_type_key(vals[0] if vals else None), 1 if int(direction) >= 0 else -1))

                def __lt__(s, o):
                    for (a, direction), (b, _) in zip(s.v, o.v):
                        if a != b:
                            return (a < b) if direction > 0 else (a > b)
                    return s.rowid < o.rowid
            # only the sort values stay in RAM, not the documents
            keys = heapq.nsmallest(skip + limit, (Key(r, doc if doc is not None else loads(d))
                                                  for r, d, doc in matching()))[skip:]
            rows = ((k.rowid, c.execute("SELECT d FROM docs WHERE rowid=?", (k.rowid,)).fetchone()[0], None)
                    for k in keys)
            skip = 0
        else:
            rows = matching()
        out, size, last = [], 0, 0
        for rowid, d, doc in rows:
            if skip:
                skip -= 1
                continue
            full = loads(d) if doc is None else doc
            doc = project(full, projection)
            if slices or metas:
                doc = dict(doc)
                for name, spec in slices.items():
                    arr = full.get(name)
                    if not isinstance(arr, list):
                        continue
                    if "$slice" in spec:
                        cut = spec["$slice"]
                        doc[name] = (arr[cut[0]:][:cut[1]] if isinstance(cut, list)
                                     else arr[:cut] if cut >= 0 else arr[cut:])
                    else:
                        cond = spec["$elemMatch"]
                        doc[name] = [x for x in arr if isinstance(x, dict) and match(x, cond)][:1]
                for name in metas:
                    doc[name] = score(full) if score else 0
            n = len(dumps(doc)) if projection or slices or metas else len(d)
            if out and size + n > MAX_RESULT:
                return {"documents": out, "truncated": True, "next": last}
            size, last = size + n, rowid
            out.append(doc)
            if len(out) >= limit:
                break
        return {"documents": out, "truncated": False, "next": last}

    def _write(self, c, op, coll, flt, body):
        was = int(self._kv(c, "bytes"))
        seq, total = int(self._kv(c, "seq")), was

        def log(o, k=None, d=None):
            nonlocal seq
            seq += 1
            c.execute("INSERT INTO oplog(seq,o,c,k,d) VALUES(?,?,?,?,?)", (seq, o, coll, k, d))

        defs = _defs(c, coll)

        def size_of(k):
            r = c.execute("SELECT LENGTH(CAST(d AS BLOB)) FROM docs WHERE c=? AND k=?", (coll, k)).fetchone()
            return r[0] if r else None

        def put(doc):
            nonlocal total
            k, d = dumps(doc["_id"], sort_keys=True), dumps(doc)
            n = len(d.encode())
            if n > MAX_DOC:
                raise DbError("document larger than 16 MB", 413)
            total += n - (size_of(k) or 0)
            self._apply(c, "put", coll, k, d)
            if defs:
                _index_doc(c, defs, coll, k, doc)
            log("put", k, d)

        def delete(k):
            nonlocal total
            total -= size_of(k) or 0
            self._apply(c, "del", coll, k, None)
            c.execute("DELETE FROM ix WHERE c=? AND k=?", (coll, k))
            log("del", k)

        def new_doc(doc):
            if not isinstance(doc, dict) or any(str(k).startswith("$") for k in doc):
                raise DbError("documents must be objects without $ field names")
            if "_id" not in doc:
                doc = {"_id": ObjectId(), **doc}
            if isinstance(doc["_id"], list):
                raise DbError("_id cannot be an array")
            return doc

        def index_change(o, defn):
            """Create / remove an index definition document (replicated like any other write)."""
            nonlocal total
            k = dumps(f"{coll}|{defn['name']}")
            row = c.execute("SELECT d FROM docs WHERE c=? AND k=?", (IDX, k)).fetchone()
            total -= len(row[0].encode()) if row else 0
            d = dumps(dict(defn, _id=f"{coll}|{defn['name']}", coll=coll)) if o == "put" else None
            total += len(d.encode()) if d else 0
            self._apply(c, o, IDX, k, d)
            seq_log(o, k, d)

        def seq_log(o, k, d):
            nonlocal seq
            seq += 1
            c.execute("INSERT INTO oplog(seq,o,c,k,d) VALUES(?,?,?,?,?)", (seq, o, IDX, k, d))

        if op in ("insert", "import"):
            docs = body.get("documents")
            if not isinstance(docs, list) or not docs:
                raise DbError("documents: non-empty list required")
            ids = []
            for doc in docs:
                doc = new_doc(doc)
                k = dumps(doc["_id"], sort_keys=True)
                row = c.execute("SELECT d FROM docs WHERE c=? AND k=?", (coll, k)).fetchone()
                if row and op == "insert":
                    raise DbError(f"duplicate _id {k}", 409)
                if not row or row[0] != dumps(doc):      # re-running an import uploads nothing new
                    put(doc)
                ids.append(doc["_id"])
            res = {"inserted_ids": ids}
        elif op == "update":
            upd = body.get("update")
            if not isinstance(upd, dict) or not upd:
                raise DbError("update: object required")
            multi = bool(body.get("multi"))
            if multi and not _is_ops(upd):
                raise DbError("multi update needs $operators")
            found = []
            for k, doc in self._scan(c, coll, flt):
                found.append(k)
                if not multi:
                    break
            modified, upserted, before_doc, after_doc = 0, None, None, None
            for k in found:
                old = c.execute("SELECT d FROM docs WHERE c=? AND k=?", (coll, k)).fetchone()[0]
                new = apply_update(loads(old), upd, flt=flt, array_filters=body.get("array_filters"))
                before_doc, after_doc = loads(old), new
                if dumps(new) != old:
                    put(new)
                    modified += 1
            if not found and body.get("upsert"):
                seed = {}
                for f, v in flt.items():
                    if not f.startswith("$") and not _is_ops(v):
                        node, key = _parent(seed, f, True)
                        node[key] = v
                doc = apply_update(seed, upd, inserting=True)
                if not _is_ops(upd) and "_id" in seed:
                    doc["_id"] = seed["_id"]
                doc = new_doc(doc)
                if size_of(dumps(doc["_id"], sort_keys=True)) is not None:
                    raise DbError("E11000 duplicate key error: _id (upsert)", 409)
                put(doc)
                upserted, after_doc = doc["_id"], doc
            res = {"matched": len(found), "modified": modified, "upserted_id": upserted}
            if body.get("return") in ("before", "after") and not multi:
                res["value"] = before_doc if body["return"] == "before" else after_doc
        elif op == "delete":
            keys, value = [], None
            for k, doc in self._scan(c, coll, flt):
                keys.append(k)
                if body.get("return") and not body.get("multi"):
                    value = doc
                if not body.get("multi"):
                    break
            for k in keys:
                delete(k)
            res = {"deleted": len(keys)}
            if body.get("return"):
                res["value"] = value
        elif op == "rename":
            target = str(body.get("to"))
            if not _NAME_OK.match(target) or target in (IDX, coll):
                raise DbError("invalid new name")
            if c.execute("SELECT 1 FROM docs WHERE c=? LIMIT 1", (target,)).fetchone():
                raise DbError("target collection already exists", 409)
            docs_ = [loads(r[0]) for r in c.execute("SELECT d FROM docs WHERE c=? ORDER BY rowid", (coll,))]
            self._set(c, "seq", seq)
            self._set(c, "bytes", total)
            for d in defs:
                self._write(c, "create_index", target, {}, {
                    "name": d["name"], "keys": d["keys"], "unique": d["unique"], "sparse": d["sparse"],
                    "expireAfterSeconds": d["ttl"], "partialFilterExpression": d["partial"],
                    "weights": d.get("weights")})
            if docs_:
                self._write(c, "insert", target, {}, {"documents": docs_})
            self._write(c, "drop", coll, {}, {})
            seq, total = int(self._kv(c, "seq")), int(self._kv(c, "bytes"))
            res = {"renamed": target}
        elif op == "expire":
            for k in body["keys"]:
                delete(k)
            res = {"deleted": len(body["keys"])}
        elif op == "create_index":
            keys = body.get("keys")
            if not keys or any(d not in (1, -1, "hashed", "text", "2d", "2dsphere") for _, d in keys):
                raise DbError("unsupported index type")
            defn = {"name": str(body.get("name") or "_".join(f"{f}_{d}" for f, d in keys)),
                    "keys": [[str(f), d] for f, d in keys], "unique": bool(body.get("unique")),
                    "sparse": bool(body.get("sparse")), "ttl": body.get("expireAfterSeconds"),
                    "partial": body.get("partialFilterExpression"), "weights": body.get("weights")}
            old = next((d for d in defs if d["name"] == defn["name"]), None)
            if old is None:
                index_change("put", defn)
                for k, raw in c.execute("SELECT k,d FROM docs WHERE c=?", (coll,)).fetchall():
                    _index_doc_one = loads(raw)
                    for v in _entries(defn, _index_doc_one):
                        if defn["unique"] and c.execute("SELECT 1 FROM ix WHERE c=? AND n=? AND v=? AND k<>?",
                                                        (coll, defn["name"], v, k)).fetchone():
                            raise DbError(f"E11000 duplicate key error: {coll} index: {defn['name']} "
                                          "(existing data has duplicates)", 409)
                        c.execute("INSERT OR IGNORE INTO ix(c,n,v,k) VALUES(?,?,?,?)", (coll, defn["name"], v, k))
            elif any(old.get(f) != defn[f] for f in ("keys", "unique", "sparse", "ttl", "partial")):
                raise DbError(f"index {defn['name']} already exists with different options", 409)
            res = {"name": defn["name"]}
        elif op == "drop_index":
            name = str(body.get("name"))
            gone = [d for d in defs if name in ("*", d["name"])]
            if not gone and name != "*":
                raise DbError(f"index not found: {name}", 404)
            for d in gone:
                index_change("del", d)
                c.execute("DELETE FROM ix WHERE c=? AND n=?", (coll, d["name"]))
            res = {"dropped": len(gone)}
        elif op == "drop":
            for d in defs:
                index_change("del", d)
            c.execute("DELETE FROM ix WHERE c=?", (coll,))
            total -= c.execute("SELECT COALESCE(SUM(LENGTH(CAST(d AS BLOB))),0) FROM docs WHERE c=?",
                               (coll,)).fetchone()[0]
            if c.execute("SELECT 1 FROM docs WHERE c=? LIMIT 1", (coll,)).fetchone():
                self._apply(c, "drop", coll, None, None)
                log("drop")
            res = {"dropped": coll}
        else:
            raise DbError("unknown operation", 404)
        self._set(c, "seq", seq)
        self._set(c, "bytes", total)
        res["_was"] = was
        return res

    # ── upload to Telegram ──
    def flush(self, dbid):
        """Upload everything not yet on Telegram. True when nothing is left, raises on failure."""
        with self._lock(dbid, "flush"):
            path = self._path(dbid)
            if not os.path.exists(path):
                self._dirty.pop(dbid, None)
                return True
            if not self.ready():
                raise IOError("Telegram is not connected yet")
            owner = self.tokens.db_owner(dbid)
            if not owner:
                self._dirty.pop(dbid, None)
                return True                          # token revoked
            token = owner
            meta = self.meta.load(dbid)
            if meta is None:
                raise IOError("manifest is missing")
            key = self._unwrap(meta, dbid)
            enc = path + ".up"
            rd = self._conn(path)
            try:
                with self._lock(dbid):
                    rd.execute("BEGIN")               # WAL read snapshot: later writes are not seen
                    upto, synced = int(self._kv(rd, "seq")), int(self._kv(rd, "synced"))
                    self._dirty.pop(dbid, None)
                if upto == synced:
                    return True
                segs = meta["segments"]
                deltas = sum(s["size"] for s in segs[1:])
                base = not segs or len(segs) >= 40 or deltas > max(segs[0]["size"], 8 << 20)
                if base:
                    lines = (json.dumps({"o": "put", "c": cc, "k": k, "d": d})
                             for cc, k, d in rd.execute("SELECT c,k,d FROM docs ORDER BY rowid"))
                else:
                    lines = (json.dumps({"o": o, "c": cc, "k": k, "d": d}) for o, cc, k, d in
                             rd.execute("SELECT o,c,k,d FROM oplog WHERE seq>? AND seq<=? ORDER BY seq", (synced, upto)))
                encrypt_lines(lines, enc, key, dbid.encode())
                rd.execute("COMMIT")
                sha, size, parts = _sha_file(enc), os.path.getsize(enc), []
                try:
                    with open(enc, "rb") as f:
                        i = 0
                        while f.tell() < size:
                            i += 1
                            piece, left = f"{enc}.{i}", self.part_bytes
                            with open(piece, "wb") as out:
                                while left:
                                    b = f.read(min(left, 1 << 20))
                                    if not b:
                                        break
                                    out.write(b)
                                    left -= len(b)
                            psize = os.path.getsize(piece)
                            name = f"db_{dbid[:8]}_{upto:010d}_{'base' if base else 'delta'}.p{i:03d}.tgdb"
                            try:
                                parts.append({"msg_id": self.upload(token, piece, name), "size": psize})
                            finally:
                                os.remove(piece)
                    seg = {"seq_to": upto, "base": base, "size": size, "sha256": sha, "parts": parts}
                    new = dict(meta, segments=[seg] if base else segs + [seg],
                               gen=secrets.token_hex(8), prev_gen=meta.get("gen", ""))
                    self.meta.save(dbid, new)
                except BaseException:
                    if parts:
                        self.trash(token, [p["msg_id"] for p in parts])
                    raise
                gate = self._acquire_gate(dbid, TXN_MAX + 30)
                try:
                    with self._lock(dbid):
                        c = self._conn(path)
                        try:
                            c.execute("DELETE FROM oplog WHERE seq<=?", (upto,))
                            self._set(c, "synced", upto)
                            self._set(c, "gen", new["gen"])
                        finally:
                            c.close()
                finally:
                    gate.release()
                if base and segs:                    # old segments are replaced by the new snapshot
                    self.trash(token, [p["msg_id"] for s in segs for p in s["parts"]])
                self._errors.pop(dbid, None)
                return True
            except BaseException as e:
                self._errors[dbid] = f"{type(e).__name__}: {e}"[:200]
                self._mark(dbid)
                raise
            finally:
                rd.close()
                if os.path.exists(enc):
                    os.remove(enc)

    def flush_all(self, budget=15):
        end = time.time() + budget
        for dbid in list(self._dirty):
            if time.time() >= end:
                break
            try:
                self.flush(dbid)
            except Exception as e:
                print(f"[tgdb] flush failed: {e}", flush=True)

    # ── disk cache policy ──
    def evict(self):
        """Drop local copies (never unsynced ones): unused for CACHE_DAYS, or disk above CACHE_PERCENT."""
        days, pct = _env_num("CACHE_DAYS", 30), _env_num("CACHE_PERCENT", 70)
        files = []
        for n in os.listdir(self.root):
            if n.endswith(".sqlite"):
                p = os.path.join(self.root, n)
                files.append((os.path.getmtime(p), n[:-7], p))
        removed = []
        for mtime, dbid, path in sorted(files):
            age = time.time() - mtime
            du = shutil.disk_usage(self.root)
            if not (age > days * 86400 or (du.used * 100 > du.total * pct and age > 600)):
                continue
            if any(s["dbid"] == dbid for s in list(self._txns.values())):
                continue
            with self._lock(dbid, "flush"), self._lock(dbid):
                if time.time() - os.path.getmtime(path) < min(age, 600):
                    continue                          # used meanwhile
                c = self._conn(path)
                try:
                    clean = self._kv(c, "seq") == self._kv(c, "synced")
                finally:
                    c.close()
                if not clean:
                    continue
                for p in (path, path + "-wal", path + "-shm"):
                    if os.path.exists(p):
                        os.remove(p)
                self._seen.discard(dbid)
                removed.append(dbid)
        return removed

    def recover_pending(self):
        """After a restart on a persistent disk: find local databases that still have to be uploaded."""
        for n in os.listdir(self.root):
            if n.endswith(".sqlite"):
                c = self._conn(os.path.join(self.root, n))
                try:
                    if self._kv(c, "seq") != self._kv(c, "synced"):
                        self._mark(n[:-7])
                except sqlite3.Error:
                    pass
                finally:
                    c.close()

    def run_loop(self):
        wait, gap = _env_num("DB_FLUSH_SEC", 5), 3.0      # gap between uploads protects the Telegram account
        next_evict = next_ttl = last_up = 0.0
        self.recover_pending()
        while True:
            self._wake.wait(1.0)
            self._wake.clear()
            try:
                now = time.time()
                self._reap()
                if now >= next_ttl:
                    next_ttl = now + 30
                    self.expire()
                if self.ready() and now >= self._retry_at:
                    for dbid, (first, last) in list(self._dirty.items()):
                        if (now - last >= wait or now - first >= wait * 6) and now - last_up >= gap:
                            try:
                                self.flush(dbid)
                            except Exception as e:
                                pause = getattr(e, "value", None)             # Telegram FloodWait seconds
                                self._retry_at = time.time() + (pause + 2 if isinstance(pause, int) else 30)
                                print(f"[tgdb] upload failed, retrying later: {e}", flush=True)
                            last_up = time.time()
                            break
                if now >= next_evict:
                    next_evict = now + 3600
                    self.evict()
                    self.tokens.check_and_clean_disk()
            except Exception as e:
                print(f"[tgdb] maintenance error: {e}", flush=True)
                time.sleep(10)


def _sha_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# ── HTTP API ─────────────────────────────────────────────────────────────
MAX_REQUEST = 32 << 20


def register(app, engine, bad_token, scripts_dir):
    from flask import Response, jsonify, request

    def reply(obj, status=200):
        relaxed = request.args.get("relaxed") == "1"
        text = json_util.dumps(obj, json_options=json_util.RELAXED_JSON_OPTIONS if relaxed else JOPT)
        return Response(text, status=status, mimetype="application/json")

    @app.route("/hapi/db/<op>", methods=["POST"])
    def hapi_db(op):
        h = request.headers.get("Authorization", "")       # header only: a token in a URL ends up in logs
        token = h[7:].strip() if h.startswith("Bearer ") else ""
        info = engine.tokens.get_token(token)
        if not info:
            return bad_token()
        if (request.content_length or 0) > MAX_REQUEST:
            return jsonify({"ok": False, "msg": "request larger than 32 MB - send smaller batches"}), 413
        try:
            raw = request.get_data()
            body = loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                raise DbError("body must be a JSON object")
            if op == "flush":
                dbid, _ = engine.open(token)
                try:
                    engine.flush(dbid)
                except DbError:
                    raise
                except Exception as e:
                    raise DbError(f"not on Telegram yet: {e}", 503)
                return jsonify({"ok": True, "on_telegram": True})
            if op not in engine.READS + engine.WRITES + ("txn_begin", "txn_commit", "txn_abort", "changes"):
                raise DbError("unknown operation", 404)
            res = engine.run(token, op, body, int(info["limit_mb"]) << 20)
            if body.get("sync") is True and op in engine.WRITES and not body.get("txn"):
                try:
                    engine.flush(engine.tokens.db_id(token))
                    res["on_telegram"] = True
                except Exception:
                    res["on_telegram"] = False        # saved on disk; the background worker keeps trying
            return reply({"ok": True, **res})
        except DbError as e:
            r = jsonify({"ok": False, "msg": str(e)})
            return (r, e.status, {"Retry-After": "5"}) if e.status == 503 else (r, e.status)
        except (ValueError, TypeError, KeyError) as e:
            return jsonify({"ok": False, "msg": f"bad request: {e}"}), 400

    def script(name):
        with open(os.path.join(scripts_dir, name), encoding="utf-8") as f:
            src = f.read()
        base = (os.environ.get("WEB_URL") or request.host_url).rstrip("/")
        return Response(src.replace("__DEFAULT_URL__", base), mimetype="text/x-python")

    @app.route("/hapi/db/script", methods=["GET"])
    def hapi_db_script():
        return script("mongo2tg.py")

    @app.route("/hapi/db/client", methods=["GET"])
    def hapi_db_client():
        return script("tgmongo.py")
