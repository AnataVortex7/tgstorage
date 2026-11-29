import os, sys, json, time, secrets, shutil, threading, sqlite3

DATA_DIR = os.environ.get("DATA_DIR", "/root/backups")
os.makedirs(DATA_DIR, exist_ok=True)

TOKENS_FILE = os.path.join(DATA_DIR, "tokens_db.json")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

_lock = threading.Lock()
_mongo_client = None

def _get_mongo_coll():
    global _mongo_client
    mongo_uri = os.environ.get("MONGO_URI") or os.environ.get("MONGODB_URI")
    if not mongo_uri:
        return None
    try:
        if _mongo_client is None:
            from pymongo import MongoClient
            _mongo_client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000, socketTimeoutMS=8000, maxPoolSize=5)
        db_name = os.environ.get("MONGO_DB", "tgbackup")
        return _mongo_client[db_name]["user_tokens"]
    except Exception as e:
        print(f"[token_manager] MongoDB connection error: {e}", flush=True)
        return None

def _load_data():
    data = {"tokens": {}}

    # 1. Primary Cloud Persistence: Load from MongoDB if MONGO_URI is set
    coll = _get_mongo_coll()
    if coll is not None:
        try:
            mongo_docs = list(coll.find({}))
            if mongo_docs:
                for doc in mongo_docs:
                    tok = doc.get("token")
                    if tok:
                        # Convert ObjectId or non-json fields if any
                        doc.pop("_id", None)
                        data["tokens"][tok] = doc
                print(f"[token_manager] Loaded {len(data['tokens'])} tokens from MongoDB Atlas", flush=True)
                return data
        except Exception as e:
            print(f"[token_manager] MongoDB read error: {e}", flush=True)

    # 2. Fallback / Local: Load from JSON file
    if os.path.exists(TOKENS_FILE):
        try:
            with open(TOKENS_FILE, "r") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[token_manager] Load JSON error: {e}", flush=True)
            data = {"tokens": {}}

    # 3. Fallback / Local SQLite browser.db
    try:
        db_path = os.path.join(DATA_DIR, "browser.db")
        if os.path.exists(db_path):
            conn = sqlite3.connect(db_path, timeout=10)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_tokens (
                    token       TEXT PRIMARY KEY,
                    name        TEXT NOT NULL,
                    limit_mb    INTEGER DEFAULT 2048,
                    created_at  REAL NOT NULL,
                    topic_name  TEXT,
                    topic_id    INTEGER DEFAULT 0,
                    last_backup TEXT
                )
            """)
            conn.commit()
            rows = conn.execute("SELECT token, name, limit_mb, created_at, topic_name, topic_id, last_backup FROM user_tokens").fetchall()
            for r in rows:
                tok, name, limit_mb, created_at, topic_name, topic_id, lb_json = r
                if "tokens" not in data:
                    data["tokens"] = {}
                if tok not in data["tokens"]:
                    lb = json.loads(lb_json) if lb_json else None
                    data["tokens"][tok] = {
                        "token": tok,
                        "name": name,
                        "limit_mb": limit_mb,
                        "created_at": created_at,
                        "topic_name": topic_name,
                        "topic_id": topic_id,
                        "last_backup": lb
                    }
            conn.close()
    except Exception as e:
        print(f"[token_manager] SQLite load error: {e}", flush=True)

    return data

def _save_data(data):
    # 1. Save to MongoDB Atlas (Persists across Koyeb / Render ephemeral disk restarts)
    coll = _get_mongo_coll()
    if coll is not None:
        try:
            for tok, info in data.get("tokens", {}).items():
                doc = dict(info)
                coll.update_one({"token": tok}, {"$set": doc}, upsert=True)
        except Exception as e:
            print(f"[token_manager] MongoDB save error: {e}", flush=True)

    # 2. Save to JSON file
    try:
        tmp_file = TOKENS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_file, TOKENS_FILE)
    except Exception as e:
        print(f"[token_manager] Save JSON error: {e}", flush=True)

    # 3. Save to SQLite browser.db
    try:
        db_path = os.path.join(DATA_DIR, "browser.db")
        conn = sqlite3.connect(db_path, timeout=10)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_tokens (
                token       TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                limit_mb    INTEGER DEFAULT 2048,
                created_at  REAL NOT NULL,
                topic_name  TEXT,
                topic_id    INTEGER DEFAULT 0,
                last_backup TEXT
            )
        """)
        for tok, info in data.get("tokens", {}).items():
            lb_json = json.dumps(info.get("last_backup")) if info.get("last_backup") else ""
            conn.execute("""
                INSERT INTO user_tokens (token, name, limit_mb, created_at, topic_name, topic_id, last_backup)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    name=excluded.name,
                    limit_mb=excluded.limit_mb,
                    created_at=excluded.created_at,
                    topic_name=excluded.topic_name,
                    topic_id=excluded.topic_id,
                    last_backup=excluded.last_backup
            """, (tok, info.get("name", ""), info.get("limit_mb", 2048), info.get("created_at", 0),
                  info.get("topic_name", ""), info.get("topic_id", 0), lb_json))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[token_manager] Save SQLite error: {e}", flush=True)

def create_token(name, limit_mb=2048):
    """Creates a new unique backup token with given size limit in MB (default 2 GB)."""
    with _lock:
        data = _load_data()
        token_str = "bk_tok_" + secrets.token_hex(16)
        name_clean = "".join(c for c in name if c.isalnum() or c in ("_", "-")).strip() or "user"
        
        token_info = {
            "token": token_str,
            "name": name_clean,
            "limit_mb": int(limit_mb),
            "created_at": time.time(),
            "topic_name": f"backup-{name_clean}",
            "topic_id": 0,
            "last_backup": None
        }
        data["tokens"][token_str] = token_info
        _save_data(data)
        return token_info

def get_token(token_str):
    with _lock:
        data = _load_data()
        if token_str in data["tokens"]:
            return data["tokens"][token_str]
        # Also allow finding by name
        for tok, info in data["tokens"].items():
            if info["name"].lower() == token_str.lower():
                return info
        return None

def set_limit(token_or_name, limit_mb):
    with _lock:
        data = _load_data()
        tok_info = None
        for tok, info in data["tokens"].items():
            if tok == token_or_name or info["name"].lower() == token_or_name.lower():
                info["limit_mb"] = int(limit_mb)
                tok_info = info
                break
        if tok_info:
            _save_data(data)
        return tok_info

def list_tokens():
    with _lock:
        data = _load_data()
        return list(data["tokens"].values())

def revoke_token(token_or_name):
    with _lock:
        data = _load_data()
        to_del = []
        for tok, info in data["tokens"].items():
            if tok == token_or_name or info["name"].lower() == token_or_name.lower():
                to_del.append(tok)
        
        coll = _get_mongo_coll()
        for tok in to_del:
            del data["tokens"][tok]
            if coll is not None:
                try:
                    coll.delete_one({"token": tok})
                except Exception as e:
                    print(f"[token_manager] Mongo revoke error: {e}", flush=True)
            try:
                db_path = os.path.join(DATA_DIR, "browser.db")
                if os.path.exists(db_path):
                    conn = sqlite3.connect(db_path, timeout=10)
                    conn.execute("DELETE FROM user_tokens WHERE token=?", (tok,))
                    conn.commit()
                    conn.close()
            except Exception as e:
                print(f"[token_manager] SQLite revoke error: {e}", flush=True)
        if to_del:
            _save_data(data)
            return True
        return False

def record_backup(token_str, filename, size, disk_path, topic_id=0):
    with _lock:
        data = _load_data()
        if token_str in data["tokens"]:
            info = data["tokens"][token_str]
            info["last_backup"] = {
                "filename": filename,
                "size": size,
                "disk_path": disk_path,
                "timestamp": time.time(),
                "tg_msg_id": 0,
                "tg_synced": False
            }
            if topic_id:
                info["topic_id"] = topic_id
            _save_data(data)
            return info["last_backup"]
        return None

def mark_tg_synced(token_str, msg_id, topic_id=0):
    with _lock:
        data = _load_data()
        if token_str in data["tokens"]:
            info = data["tokens"][token_str]
            if info.get("last_backup"):
                info["last_backup"]["tg_msg_id"] = msg_id
                info["last_backup"]["tg_synced"] = True
                info["last_backup"]["sync_time"] = time.time()
            if topic_id:
                info["topic_id"] = topic_id
            _save_data(data)
            return True
        return False

def check_and_clean_disk(max_disk_gb=13.0, ttl_seconds=86400):
    with _lock:
        if not os.path.exists(CACHE_DIR):
            return
        
        now = time.time()
        data = _load_data()
        
        cached_files = []
        total_bytes = 0
        
        for root, _, files in os.walk(CACHE_DIR):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    st = os.stat(fpath)
                    mtime = st.st_mtime
                    size = st.st_size
                    total_bytes += size
                    cached_files.append({"path": fpath, "mtime": mtime, "size": size})
                except OSError:
                    pass
        
        cached_files.sort(key=lambda x: x["mtime"])
        max_bytes = int(max_disk_gb * 1024 * 1024 * 1024)
        target_bytes = int(10.0 * 1024 * 1024 * 1024)
        
        for item in list(cached_files):
            fpath = item["path"]
            age = now - item["mtime"]
            if age > ttl_seconds or total_bytes > max_bytes:
                try:
                    is_synced = False
                    for tok, info in data["tokens"].items():
                        lb = info.get("last_backup")
                        if lb and lb.get("disk_path") == fpath:
                            if lb.get("tg_synced"):
                                is_synced = True
                                lb["disk_path"] = None
                            break
                    if is_synced or total_bytes > max_bytes:
                        os.remove(fpath)
                        total_bytes -= item["size"]
                        cached_files.remove(item)
                except OSError:
                    pass
            if total_bytes <= target_bytes:
                break
                
        _save_data(data)
