import os, sys, json, time, secrets, shutil, threading

DATA_DIR = os.environ.get("DATA_DIR", "/root/backups")
os.makedirs(DATA_DIR, exist_ok=True)

TOKENS_FILE = os.path.join(DATA_DIR, "tokens_db.json")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

_lock = threading.Lock()

def _load_data():
    if os.path.exists(TOKENS_FILE):
        try:
            with open(TOKENS_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"tokens": {}}

def _save_data(data):
    try:
        tmp_file = TOKENS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_file, TOKENS_FILE)
    except Exception as e:
        print(f"[token_manager] Save error: {e}", flush=True)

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
        for tok in to_del:
            del data["tokens"][tok]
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
    """
    Guards local server disk:
    1. Removes local disk cache files older than ttl_seconds (default 1 day) IF synced to Telegram.
    2. If total size of local cache exceeds max_disk_gb (13 GB), prunes oldest cached files until usage <= 10 GB.
    Preserves Telegram reference (tg_msg_id) so restore can always fetch from Telegram if needed.
    """
    with _lock:
        if not os.path.exists(CACHE_DIR):
            return
        
        now = time.time()
        data = _load_data()
        
        # Collect all cached files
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
        
        # Sort oldest first
        cached_files.sort(key=lambda x: x["mtime"])
        
        max_bytes = int(max_disk_gb * 1024 * 1024 * 1024)
        target_bytes = int(10.0 * 1024 * 1024 * 1024) # target down to 10 GB when cleaning
        
        # 1. Clear files older than TTL if total disk is high or TTL expired
        for item in list(cached_files):
            fpath = item["path"]
            age = now - item["mtime"]
            
            # If older than 1 day (86400s) AND total disk > 8 GB or age > 24h
            if age > ttl_seconds or total_bytes > max_bytes:
                try:
                    # Check if synced to Telegram before deleting
                    # Find which token owns this file
                    is_synced = False
                    for tok, info in data["tokens"].items():
                        lb = info.get("last_backup")
                        if lb and lb.get("disk_path") == fpath:
                            if lb.get("tg_synced"):
                                is_synced = True
                                lb["disk_path"] = None # mark disk cached copy as purged
                            break
                    
                    # Delete file if synced to Telegram or disk is full
                    if is_synced or total_bytes > max_bytes:
                        os.remove(fpath)
                        total_bytes -= item["size"]
                        cached_files.remove(item)
                        print(f"[disk_guard] Cleaned cached file: {fpath} (age: {int(age)}s)", flush=True)
                except OSError:
                    pass
            
            if total_bytes <= target_bytes:
                break
                
        _save_data(data)
