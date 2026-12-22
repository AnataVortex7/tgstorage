"""
Token Backup Manager (rclone-like backup tokens).

State (tokens, limits, backup history, Telegram sync status) is persisted:
  1. MongoDB  (MONGO_URI / MONGODB_URI, db MONGO_DB or "tgbackup", collection "backup_tokens") — survives
     Koyeb/Render restarts and redeploys.
  2. Local JSON mirror in DATA_DIR (fallback when Mongo is not configured / temporarily down).
Reads are served from an in-memory cache; every change is written through to Mongo (+ JSON mirror).
If a Mongo write fails the token is kept in a "dirty" set and retried on the next call.
The backup *files* live on local disk only as a fast cache; the durable copy is the Telegram message
(tg_msg_id), so a restore still works after the disk is wiped.
"""
import os, json, time, secrets, shutil, threading, copy

def _pick_data_dir():
    d = os.environ.get("DATA_DIR", "/data")
    for cand in (d, "/root/backups", "/tmp/backups"):
        try:
            os.makedirs(cand, exist_ok=True)
            if os.access(cand, os.W_OK):
                return cand
        except OSError:
            continue
    return "/tmp"

DATA_DIR = _pick_data_dir()
TOKENS_FILE = os.path.join(DATA_DIR, "tokens_db.json")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default

def _env_float(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default

# Retention: UNLIMITED backups per token, but only the newest KEEP_PER_NAME versions of each *file name* stay in the list
# (a backup with the same name replaces the oldest of its versions). Telegram copies of dropped versions are deleted too.
KEEP_PER_NAME = max(1, _env_int("TOKEN_KEEP", 3))
TG_DELETE_OLD = os.environ.get("TOKEN_TG_DELETE", "1").strip().lower() not in ("0", "false", "no", "off")
COLL_NAME = "backup_tokens"

_lock = threading.RLock()
_tokens = {}                 # token_str -> info (authoritative in-memory copy)
_loaded = False
_dirty = set()               # tokens whose Mongo write failed
_dirty_del = set()           # tokens whose Mongo delete failed
_mongo_client = None
_mongo_retry_at = 0.0
_mongo_synced = False        # True once state has been loaded from / merged with Mongo


def _log(msg):
    print(f"[token_manager] {msg}", flush=True)

# ── Mongo ────────────────────────────────────────────────────────────────
def _uri():
    return os.environ.get("MONGO_URI") or os.environ.get("MONGODB_URI") or ""

def _coll():
    """Collection handle or None (not configured / unreachable; retried every 30 s)."""
    global _mongo_client, _mongo_retry_at
    uri = _uri()
    if not uri or time.time() < _mongo_retry_at:
        return None
    try:
        if _mongo_client is None:
            from pymongo import MongoClient
            _mongo_client = MongoClient(uri, serverSelectionTimeoutMS=6000, socketTimeoutMS=10000, maxPoolSize=4)
        return _mongo_client[os.environ.get("MONGO_DB", "tgbackup")][COLL_NAME]
    except Exception as e:
        _log(f"mongo connect failed: {e}")
        _mongo_retry_at = time.time() + 30
        return None

def _mongo_fail(e):
    global _mongo_retry_at
    _mongo_retry_at = time.time() + 30
    _log(f"mongo error: {e}")

# ── JSON mirror ──────────────────────────────────────────────────────────
def _read_file():
    try:
        with open(TOKENS_FILE, "r") as f:
            d = json.load(f)
        return d.get("tokens", {}) if isinstance(d, dict) else {}
    except Exception:
        return {}

def _write_file():
    try:
        tmp = TOKENS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"tokens": _tokens}, f, indent=1)
        os.replace(tmp, TOKENS_FILE)
    except Exception as e:
        _log(f"json save error: {e}")

# ── normalisation / migration of old records ─────────────────────────────
def _norm_entry(e):
    """Backups are a list of parts (files <= part size are 1 part, uploaded byte-for-byte as they came).
    Old single-file records are converted."""
    e = dict(e)
    if not isinstance(e.get("parts"), list):
        e["parts"] = [{"name": e.get("filename", ""), "size": e.get("size", 0), "path": e.get("disk_path"),
                       "tg_msg_id": e.get("tg_msg_id", 0), "tg_synced": bool(e.get("tg_synced")),
                       **({"tg_lost": True} if e.get("tg_lost") else {})}]
    for k in ("disk_path", "tg_msg_id", "tg_synced", "tg_lost"):
        e.pop(k, None)
    return e

def _norm(info):
    info = dict(info)
    info.pop("_id", None)
    bks = info.get("backups")
    if not isinstance(bks, list):
        bks = []
        lb = info.get("last_backup")
        if lb and lb.get("filename"):
            bks.append(dict(lb))
    info["backups"] = [_norm_entry(b) for b in bks]
    info.pop("last_backup", None)
    return info

def _entry_view(e):
    """Entry copy + derived summary fields (tg_synced = every part on Telegram, ...)."""
    v = copy.deepcopy(e)
    parts = v["parts"]
    v["tg_synced"] = bool(parts) and all(p.get("tg_synced") for p in parts)
    v["tg_lost"] = (not v["tg_synced"]) and any(p.get("tg_lost") for p in parts)
    v["on_disk"] = bool(parts) and all(p.get("path") and os.path.exists(p["path"]) for p in parts)
    v["disk_path"] = parts[0].get("path") if parts else None
    v["tg_msg_id"] = parts[0].get("tg_msg_id", 0) if parts else 0
    return v

def _view(info):
    """Copy handed to callers; adds the legacy 'last_backup' key (newest backup)."""
    v = copy.deepcopy(info)
    v["backups"] = [_entry_view(e) for e in info["backups"]]
    v["last_backup"] = v["backups"][-1] if v["backups"] else None
    return v

# ── load / persist ───────────────────────────────────────────────────────
def _ensure_loaded():
    global _loaded, _mongo_synced
    with _lock:
        if _loaded and (_mongo_synced or not _uri()):
            _flush_dirty()
            return
        coll = _coll()
        if not _loaded:
            for tok, info in _read_file().items():
                _tokens[tok] = _norm(info)
            _loaded = True
        if coll is not None and not _mongo_synced:
            try:
                remote = {d["_id"]: _norm(d) for d in coll.find({})}
                local = dict(_tokens)
                _tokens.clear()
                _tokens.update(remote)
                if not remote:                       # first run with Mongo: migrate the old JSON state
                    for tok, info in local.items():
                        _tokens[tok] = info
                        _dirty.add(tok)
                else:                                # changes made while Mongo was down win; the rest = Mongo
                    for tok in list(_dirty):
                        if tok in local:
                            _tokens[tok] = local[tok]
                for tok in _dirty_del:
                    _tokens.pop(tok, None)
                _mongo_synced = True
                _log(f"loaded {len(_tokens)} token(s) from MongoDB")
                _flush_dirty()
                _write_file()
            except Exception as e:
                _mongo_fail(e)
        elif coll is None and _uri() and not _mongo_synced:
            pass   # keep running on the JSON mirror, retry later

def _flush_dirty():
    if not (_dirty or _dirty_del):
        return
    coll = _coll()
    if coll is None:
        return
    try:
        for tok in list(_dirty):
            if tok in _tokens:
                coll.replace_one({"_id": tok}, dict(_tokens[tok]), upsert=True)
            _dirty.discard(tok)
        for tok in list(_dirty_del):
            coll.delete_one({"_id": tok})
            _dirty_del.discard(tok)
    except Exception as e:
        _mongo_fail(e)

def _persist(tok):
    """Write one token (call with _lock held)."""
    _dirty.add(tok)
    _flush_dirty()
    _write_file()

def _remove(tok):
    _tokens.pop(tok, None)
    _dirty.discard(tok)
    _dirty_del.add(tok)
    _flush_dirty()
    _write_file()

def init():
    """Eager load at startup; returns a short status string."""
    _ensure_loaded()
    with _lock:
        mode = "MongoDB" if _mongo_synced else ("JSON file only (MongoDB unreachable)" if _uri()
                                                else "JSON file only (MONGO_URI not set — state is lost on redeploy!)")
        return f"{len(_tokens)} token(s), storage: {mode}"

def storage_mode():
    return "mongo" if _mongo_synced else "file"

# ── public API ───────────────────────────────────────────────────────────
def _clean_name(name):
    return "".join(c for c in (name or "") if c.isalnum() or c in ("_", "-")).strip() or "user"

def _find(token_or_name):
    """Exact token, else case-insensitive name. ADMIN lookups only — never use for authentication."""
    if token_or_name in _tokens:
        return token_or_name
    low = (token_or_name or "").lower()
    for tok, info in _tokens.items():
        if info["name"].lower() == low:
            return tok
    return None

def create_token(name, limit_mb=10240):
    """New unique backup token. Names are unique (case-insensitive); raises ValueError if taken."""
    with _lock:
        _ensure_loaded()
        name_clean = _clean_name(name)
        if any(i["name"].lower() == name_clean.lower() for i in _tokens.values()):
            raise ValueError(f"name '{name_clean}' already exists")
        token_str = "bk_tok_" + secrets.token_hex(16)
        info = {
            "token": token_str,
            "name": name_clean,
            "limit_mb": max(1, int(limit_mb)),
            "created_at": time.time(),
            "topic_name": f"backup-{name_clean}",
            "topic_id": 0,
            "backups": [],
        }
        _tokens[token_str] = info
        _persist(token_str)
        return _view(info)

def get_token(token_str):
    """Authentication lookup: EXACT token only (a token *name* must never work as a password)."""
    if not token_str:
        return None
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        return _view(info) if info else None

def find_token(token_or_name):
    with _lock:
        _ensure_loaded()
        tok = _find(token_or_name)
        return _view(_tokens[tok]) if tok else None

def set_limit(token_or_name, limit_mb):
    with _lock:
        _ensure_loaded()
        tok = _find(token_or_name)
        if not tok:
            return None
        _tokens[tok]["limit_mb"] = max(1, int(limit_mb))
        _persist(tok)
        return _view(_tokens[tok])

def list_tokens():
    with _lock:
        _ensure_loaded()
        return [_view(i) for i in _tokens.values()]

def revoke_token(token_or_name):
    with _lock:
        _ensure_loaded()
        tok = _find(token_or_name)
        if not tok:
            return False
        _remove(tok)
    shutil.rmtree(os.path.join(CACHE_DIR, tok), ignore_errors=True)   # local cache copies
    return True

def rotate_token(token_or_name):
    """Give a token a NEW secret string. Everything else stays: name, limit, topic, the whole backup history,
    Telegram sync state and the local cache copies. The old string stops working immediately.
    Returns the new token view, or None when the token does not exist. (Unlike revoke_token nothing is deleted.)"""
    with _lock:
        _ensure_loaded()
        old = _find(token_or_name)
        if not old:
            return None
        new = "bk_tok_" + secrets.token_hex(16)
        while new in _tokens:
            new = "bk_tok_" + secrets.token_hex(16)
        info = _tokens.pop(old)
        info["token"] = new
        info["rotated_at"] = time.time()
        # the local cache folder is named after the token: move it and fix the stored part paths
        old_dir, new_dir = os.path.join(CACHE_DIR, old), os.path.join(CACHE_DIR, new)
        if os.path.isdir(old_dir):
            try:
                os.rename(old_dir, new_dir)
                for e in info["backups"]:
                    for p in e["parts"]:
                        path = p.get("path")
                        if path and path.startswith(old_dir + os.sep):
                            p["path"] = new_dir + path[len(old_dir):]
            except OSError as ex:                      # paths are absolute, so they stay valid in the old folder
                _log(f"rotate: could not move cache folder ({ex}) - parts stay in the old folder")
        _tokens[new] = info
        _dirty_del.add(old)
        _dirty.discard(old)
        _persist(new)                                  # Mongo: new record is written first, then the old one is deleted
        return _view(info)

def _safe_unlink(path):
    try:
        if path and os.path.commonpath([os.path.abspath(path), CACHE_DIR]) == CACHE_DIR:
            os.unlink(path)
    except OSError:
        pass

def _entry_synced(e):
    return bool(e["parts"]) and all(p.get("tg_synced") for p in e["parts"])

def _prune_name(info, orig_name):
    """Keep only the newest KEEP_PER_NAME versions of `orig_name` (other names are not touched, the total is unlimited).
    The newest version that is already safe on Telegram is never dropped, even if newer ones are still uploading.
    Dropped versions: local files are removed and their Telegram message ids go to info["tg_trash"] (deleted by the sync
    loop) so the group does not fill up with old copies."""
    same = [e for e in info["backups"] if (e.get("orig_name") or e["filename"]) == orig_name]
    if len(same) <= KEEP_PER_NAME:
        return
    keep = {id(e) for e in same[-KEEP_PER_NAME:]}
    newest_safe = next((e for e in reversed(same) if _entry_synced(e)), None)
    if newest_safe is not None:
        keep.add(id(newest_safe))
    drop = [e for e in same if id(e) not in keep]
    if not drop:
        return
    trash = info.setdefault("tg_trash", [])
    for e in drop:
        for p in e["parts"]:
            _safe_unlink(p.get("path"))
            if TG_DELETE_OLD and p.get("tg_synced") and p.get("tg_msg_id") and p["tg_msg_id"] not in trash:
                trash.append(int(p["tg_msg_id"]))
    info["backups"] = [e for e in info["backups"] if not any(e is d for d in drop)]

def pending_trash():
    """[(token_str, [msg_id, ...])] Telegram messages of replaced backup versions that still have to be deleted."""
    with _lock:
        _ensure_loaded()
        return [(tok, list(info["tg_trash"])) for tok, info in _tokens.items() if info.get("tg_trash")]

def clear_trash(token_str, msg_ids):
    """Forget msg ids that were deleted from Telegram (or no longer exist)."""
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        done = set(msg_ids)
        info["tg_trash"] = [m for m in info.get("tg_trash", []) if m not in done]
        if not info["tg_trash"]:
            info.pop("tg_trash", None)
        _persist(token_str)

def add_trash(token_str, msg_ids):
    """A part was uploaded to Telegram but its backup version had already been replaced meanwhile."""
    if not TG_DELETE_OLD:
        return
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        trash = info.setdefault("tg_trash", [])
        trash.extend(int(m) for m in msg_ids if int(m) not in trash)
        _persist(token_str)

def record_backup(token_str, filename, size, parts, sha256="", md5="", orig_name=None, topic_id=0):
    """Append a finished backup. parts = [{"name","size","path"}, ...] (already on local disk)."""
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return None
        entry = {"filename": filename, "orig_name": orig_name or filename, "size": int(size), "timestamp": time.time(),
                 "sha256": sha256, "md5": md5,
                 "parts": [{"name": p["name"], "size": int(p["size"]), "path": p["path"],
                            "tg_msg_id": 0, "tg_synced": False} for p in parts]}
        info["backups"].append(entry)
        _prune_name(info, entry["orig_name"])
        if topic_id:
            info["topic_id"] = topic_id
        _persist(token_str)
        return _entry_view(entry)

def _entry(info, filename):
    if filename is None:
        return info["backups"][-1] if info["backups"] else None
    for e in info["backups"]:
        if e["filename"] == filename:
            return e
    return None

def _part(e, part_name):
    for p in e["parts"]:
        if p["name"] == part_name:
            return p
    return None

def get_backup(token_str, filename=None):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        e = _entry(info, filename) if info else None
        if e is None and info and filename:               # `tgbak restore hermes-state.tar.gz` -> newest version of that name
            same = [x for x in info["backups"] if (x.get("orig_name") or x["filename"]) == filename]
            e = same[-1] if same else None
        return _entry_view(e) if e else None

def mark_part_synced(token_str, filename, part_name, msg_id, topic_id=0):
    """Mark ONE part of ONE backup (by name) as uploaded — a newer backup that arrived during a long
    upload must not be marked with the older message id."""
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        e = _entry(info, filename) if info else None
        p = _part(e, part_name) if e else None
        if not p:
            return False
        p.update(tg_msg_id=msg_id, tg_synced=True, sync_time=time.time())
        p.pop("tg_lost", None)
        if topic_id:
            info["topic_id"] = topic_id
        _persist(token_str)
        return True

def set_disk_path(token_str, filename, part_name, path):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        e = _entry(info, filename) if info else None
        p = _part(e, part_name) if e else None
        if not p:
            return False
        p["path"] = path
        _persist(token_str)
        return True

def pending_syncs():
    """[(token_info, backup_entry, part)] parts not yet on Telegram whose local file still exists.
    Unsynced parts whose file vanished (disk wiped by a restart before the sync ran) are flagged lost."""
    out, changed = [], set()
    with _lock:
        _ensure_loaded()
        for tok, info in _tokens.items():
            for e in info["backups"]:
                for p in e["parts"]:
                    if p.get("tg_synced") or p.get("tg_lost"):
                        continue
                    if p.get("path") and os.path.exists(p["path"]):
                        out.append((_view(info), _entry_view(e), dict(p)))
                    else:
                        p["tg_lost"] = True
                        p["path"] = None
                        changed.add(tok)
                        _log(f"part '{p['name']}' of '{info['name']}' was never synced and its file is gone")
        for tok in changed:
            _persist(tok)
    return out

# ── local cache = LRU: keep everything until the disk cap is reached, then drop the least recently used ──────────
# A cache file is only a COPY (the durable copy is the Telegram message), so dropping one is always safe once the
# part is synced. A restore that needs a dropped part simply downloads it from Telegram again and streams it.
_pins, _pins_lock = {}, threading.Lock()

def pin(path):
    """A part that is being streamed / downloaded right now must not be evicted."""
    with _pins_lock:
        _pins[path] = _pins.get(path, 0) + 1

def unpin(path):
    with _pins_lock:
        n = _pins.get(path, 0) - 1
        if n > 0:
            _pins[path] = n
        else:
            _pins.pop(path, None)

def _pinned(path):
    with _pins_lock:
        return _pins.get(path, 0) > 0

def touch(path):
    """Mark a cache file as 'used just now' (LRU order = modification time)."""
    try:
        os.utime(path, None)
    except OSError:
        pass

def _owners():
    owner = {}                                       # path -> (token, part)
    for tok, info in _tokens.items():
        for e in info["backups"]:
            for p in e["parts"]:
                if p.get("path"):
                    owner[p["path"]] = (tok, p)
    return owner

def _scan_cache(now):
    files, total = [], 0
    for root, _, names in os.walk(CACHE_DIR):
        for fn in names:
            fp = os.path.join(root, fn)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            total += st.st_size
            if fn.endswith(".part") and now - st.st_mtime < 6 * 3600:
                continue                             # transfer in progress - never touch
            files.append({"path": fp, "mtime": st.st_mtime, "size": st.st_size})
    files.sort(key=lambda x: x["mtime"])             # oldest use first
    return files, total

def cache_usage():
    """(bytes used, number of files) of the local cache."""
    n = used = 0
    for root, _, names in os.walk(CACHE_DIR):
        for fn in names:
            try:
                used += os.path.getsize(os.path.join(root, fn)); n += 1
            except OSError:
                pass
    return used, n

def ensure_room(need, min_free=256 << 20, max_gb=None, evict=True):
    """True if `need` more bytes fit in the cache (cap TOKEN_DISK_GB, default 70 % of the disk) AND the real disk keeps `min_free`
    free. With evict=True the least recently used SYNCED files are deleted until it fits (unsynced files, pinned files
    and transfers in progress are never touched). evict=False only answers the question."""
    max_bytes = cache_cap_bytes() if max_gb is None else int(max_gb * (1 << 30))
    need = int(need)
    if need > max_bytes:
        return False                                 # can never be cached: caller streams it straight from Telegram

    def free():
        try:
            return shutil.disk_usage(CACHE_DIR).free
        except OSError:
            return 1 << 60

    with _lock:
        _ensure_loaded()
        files, total = _scan_cache(time.time())
        # .part files of running transfers count towards `total` (scan) but are not evictable
        def fits():
            return total + need <= max_bytes and free() >= need + min_free
        if fits():
            return True
        if not evict:
            return False
        owner, touched = _owners(), set()
        for item in list(files):
            if fits():
                break
            if _pinned(item["path"]):
                continue
            ref = owner.get(item["path"])
            if ref is not None and not ref[1].get("tg_synced"):
                continue                             # the only copy - keep
            try:
                os.remove(item["path"])
            except OSError:
                continue
            total -= item["size"]
            if ref:
                ref[1]["path"] = None
                touched.add(ref[0])
            print(f"[disk_guard] LRU evicted {item['path']} ({item['size'] >> 20} MB) to make room for {need >> 20} MB", flush=True)
        for tok in touched:
            _persist(tok)
        return fits()

def check_and_clean_disk(max_disk_gb=None, ttl_seconds=None):
    """
    Safety net for the local cache directory (ensure_room() already evicts on demand):
    1. TTL: synced files unused for CACHE_DAYS (default 30; env TOKEN_CACHE_TTL_H overrides, 0 = off).
    2. If the cache is above the cap (TOKEN_DISK_GB, default 70 % of the disk) it is pruned to 90 %:
       synced files first (least recently used first), unsynced ones only as a last resort.
    Telegram references (tg_msg_id) are kept, so a restore can always re-download from Telegram.
    Pinned files and in-progress transfers (*.part, younger than 6 h) are never touched.
    """
    if ttl_seconds is None:
        ttl_seconds = _env_float("TOKEN_CACHE_TTL_H", _env_float("CACHE_DAYS", 30.0) * 24) * 3600
    with _lock:
        _ensure_loaded()
        if not os.path.isdir(CACHE_DIR):
            return
        now = time.time()
        owner = _owners()
        files, total = _scan_cache(now)
        max_bytes = cache_cap_bytes() if max_disk_gb is None else int(max_disk_gb * (1 << 30))
        target = int(max_bytes * 0.9)
        touched = set()

        def drop(item, mark_lost):
            nonlocal total
            if _pinned(item["path"]):
                return False
            try:
                os.remove(item["path"])
            except OSError:
                return False
            total -= item["size"]
            ref = owner.get(item["path"])
            if ref:
                tok, p = ref
                p["path"] = None
                if mark_lost and not p.get("tg_synced"):
                    p["tg_lost"] = True
                touched.add(tok)
            files.remove(item)
            print(f"[disk_guard] removed {item['path']}", flush=True)
            return True

        def synced_or_orphan(item):
            ref = owner.get(item["path"])
            return ref is None or ref[1].get("tg_synced")

        if ttl_seconds and ttl_seconds > 0:          # pass 1 - TTL (off by default)
            for item in list(files):
                if now - item["mtime"] > ttl_seconds and synced_or_orphan(item):
                    drop(item, False)
        if total > max_bytes:                        # pass 2 - size limit, LRU order
            for item in list(files):
                if total <= target:
                    break
                if synced_or_orphan(item):
                    drop(item, False)
            for item in list(files):                 # last resort: unsynced
                if total <= target:
                    break
                drop(item, True)
        for tok in touched:
            _persist(tok)


# ── database (tgdb) id per token: stable across /rotatetoken ────────────────
def db_id(token_str):
    """Database id of this token (created on first use). None if it could not be saved durably."""
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return None
        if not info.get("db_id"):
            info["db_id"] = secrets.token_hex(16)
            _persist(token_str)
        if _uri() and token_str in _dirty:
            return None
        return info["db_id"]

def db_owner(dbid):
    """Current token string that owns this database, or None (revoked)."""
    with _lock:
        _ensure_loaded()
        for tok, info in _tokens.items():
            if info.get("db_id") == dbid:
                return tok
    return None

def cache_cap_bytes():
    """Local file cache limit: TOKEN_DISK_GB if set, else CACHE_PERCENT (default 70) of the disk."""
    gb = _env_float("TOKEN_DISK_GB", 0.0)
    if gb > 0:
        return int(gb * (1 << 30))
    try:
        total = shutil.disk_usage(CACHE_DIR).total
    except OSError:
        return 13 << 30
    if _env_float("DISK_LIMIT_MB", 0.0) > 0:                 # plan limit smaller than the host disk
        total = min(total, int(_env_float("DISK_LIMIT_MB", 0.0)) << 20)
    return int(total * _env_float("CACHE_PERCENT", 70.0) / 100)

# ── restore state per token (shown in the bot: running / ok / failed + why) ──────────────────────────────────────
RESTORE_HIST = 15

def _rs(info):
    r = info.get("restore")
    if not isinstance(r, dict):
        r = info["restore"] = {"status": "idle"}
    if not isinstance(r.get("history"), list):
        r["history"] = []
    return r

def _hist(r, status, msg):
    r["history"].append({"t": time.time(), "s": status, "m": str(msg)[:300]})
    del r["history"][:-RESTORE_HIST]

def restore_begin(token_str, filename, total, start=0, parts=1):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        r, now = _rs(info), time.time()
        resume = (start > 0 and r.get("filename") == filename and now - r.get("updated", 0) < 900
                  and r.get("status") in ("running", "interrupted", "failed"))
        r.update(status="running", filename=filename, total=int(total), parts=int(parts), updated=now, error="", sent=int(start))
        if resume:
            r["retries"] = r.get("retries", 0) + 1
            _hist(r, "running", f"client reconnected - resuming at {start >> 20} MB (retry #{r['retries']})")
        else:
            r.update(started=now, retries=0, part=0, source="")
            _hist(r, "running", f"restore started: {filename} ({int(total) >> 20} MB, {parts} part(s))")
        _persist(token_str)

def restore_progress(token_str, sent, **extra):
    """Cheap in-memory update while bytes flow (persisted with the next state change)."""
    with _lock:
        info = _tokens.get(token_str)
        if not info:
            return
        r = _rs(info)
        r.update(sent=int(sent), updated=time.time(), **extra)

def restore_note(token_str, msg, status=None, persist=True):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        r = _rs(info)
        r["updated"] = time.time()
        if status:
            r["status"] = status
        _hist(r, status or r.get("status", "info"), msg)
        if persist:
            _persist(token_str)

def restore_done(token_str, msg="restore finished OK"):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        r = _rs(info)
        r.update(status="ok", updated=time.time(), finished=time.time(), error="")
        if r.get("total"):
            r["sent"] = r["total"]
        _hist(r, "ok", msg)
        _persist(token_str)

def restore_fail(token_str, err):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        r = _rs(info)
        r.update(status="failed", updated=time.time(), error=str(err)[:400])
        _hist(r, "failed", err)
        _persist(token_str)

def restore_interrupted(token_str, sent):
    with _lock:
        _ensure_loaded()
        info = _tokens.get(token_str)
        if not info:
            return
        r = _rs(info)
        r.update(status="interrupted", updated=time.time(), sent=int(sent))
        _hist(r, "interrupted", f"connection to the client closed at {int(sent) >> 20} MB (client will resume)")
        _persist(token_str)

def restore_dump():
    """{token name: restore dict} for the /log bundle (no token strings)."""
    with _lock:
        _ensure_loaded()
        return {i["name"]: copy.deepcopy(i.get("restore") or {}) for i in _tokens.values()}
