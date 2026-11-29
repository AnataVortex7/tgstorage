"""
Token-wise Telegram Backup Manager, 24-hour Disk Caching, and 13GB Disk Auto-Cleaner.
Integrated with tgstorage for rclone-like automated periodic Telegram group backups.
"""

import os
import sys
import time
import sqlite3
import secrets
import shutil
import logging
import threading
from pathlib import Path

# Setup logging
logger = logging.getLogger("token_backup")
logger.setLevel(logging.INFO)
if not logger.handlers:
    ch = logging.StreamHandler()
    ch.setFormatter(logging.Formatter("[token_backup] %(asctime)s %(levelname)s: %(message)s"))
    logger.addHandler(ch)

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = BASE_DIR / "cache"
DB_PATH = DATA_DIR / "backup_tokens.db"

DATA_DIR.mkdir(parents=True, exist_ok=True)
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_db_lock = threading.Lock()

def get_db_connection():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    with _db_lock:
        conn = get_db_connection()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_tokens (
                    token_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT UNIQUE NOT NULL,
                    name TEXT UNIQUE NOT NULL,
                    max_limit_bytes INTEGER NOT NULL DEFAULT 2147483648,
                    created_at REAL NOT NULL,
                    last_backup_at REAL DEFAULT 0,
                    interval_sec INTEGER NOT NULL DEFAULT 600,
                    auto_backup INTEGER NOT NULL DEFAULT 1
                );
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS cache_files (
                    cache_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL,
                    name TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_accessed REAL NOT NULL,
                    tg_msg_id INTEGER DEFAULT 0
                );
            """)
            conn.commit()
        finally:
            conn.close()

init_db()

# ── Token Database CRUD Helpers ─────────────────────────────────────────────

def create_token(name: str, max_limit_gb: float = 2.0, interval_sec: int = 600) -> dict:
    name = name.strip().lower()
    name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in name)
    if not name:
        raise ValueError("Invalid name")
    
    token = f"bk_tok_{secrets.token_hex(16)}"
    max_limit_bytes = int(max_limit_gb * 1073741824)
    now = time.time()
    
    with _db_lock:
        conn = get_db_connection()
        try:
            existing = conn.execute("SELECT * FROM user_tokens WHERE name=?", (name,)).fetchone()
            if existing:
                return dict(existing)
            
            conn.execute(
                "INSERT INTO user_tokens (token, name, max_limit_bytes, created_at, interval_sec, auto_backup) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (token, name, max_limit_bytes, now, interval_sec)
            )
            conn.commit()
            row = conn.execute("SELECT * FROM user_tokens WHERE name=?", (name,)).fetchone()
            return dict(row)
        finally:
            conn.close()

def get_token_by_str(token: str) -> dict | None:
    token = token.strip()
    if not token:
        return None
    with _db_lock:
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT * FROM user_tokens WHERE token=?", (token,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def get_token_by_name(name: str) -> dict | None:
    name = name.strip().lower()
    if not name:
        return None
    with _db_lock:
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT * FROM user_tokens WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def list_all_tokens() -> list[dict]:
    with _db_lock:
        conn = get_db_connection()
        try:
            rows = conn.execute("SELECT * FROM user_tokens ORDER BY created_at DESC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

def set_token_limit(token_or_name: str, max_limit_gb: float) -> dict | None:
    target = token_or_name.strip()
    max_limit_bytes = int(max_limit_gb * 1073741824)
    with _db_lock:
        conn = get_db_connection()
        try:
            conn.execute(
                "UPDATE user_tokens SET max_limit_bytes=? WHERE token=? OR name=?",
                (max_limit_bytes, target, target)
            )
            conn.commit()
            row = conn.execute("SELECT * FROM user_tokens WHERE token=? OR name=?", (target, target)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

def update_last_backup(token_or_name: str) -> bool:
    target = token_or_name.strip()
    now = time.time()
    with _db_lock:
        conn = get_db_connection()
        try:
            res = conn.execute(
                "UPDATE user_tokens SET last_backup_at=? WHERE token=? OR name=?",
                (now, target, target)
            )
            conn.commit()
            return res.rowcount > 0
        finally:
            conn.close()

def delete_token(token_or_name: str) -> bool:
    target = token_or_name.strip()
    with _db_lock:
        conn = get_db_connection()
        try:
            res = conn.execute("DELETE FROM user_tokens WHERE token=? OR name=?", (target, target))
            conn.commit()
            return res.rowcount > 0
        finally:
            conn.close()

# ── 24-Hour Server Disk Cache Management ────────────────────────────────────

CACHE_TTL_SECONDS = 86400  # 1 day / 24 hours
MAX_DISK_USAGE_GB = 13.0   # Trigger auto cleanup when disk cache exceeds 13GB

def get_cache_user_dir(name: str) -> Path:
    user_dir = CACHE_DIR / name
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir

def store_in_cache(name: str, filename: str, src_file_path: str, tg_msg_id: int = 0) -> str:
    user_dir = get_cache_user_dir(name)
    target_path = user_dir / filename
    
    if os.path.abspath(src_file_path) != os.path.abspath(target_path):
        shutil.copy2(src_file_path, target_path)
    
    size_bytes = os.path.getsize(target_path)
    now = time.time()
    
    with _db_lock:
        conn = get_db_connection()
        try:
            conn.execute(
                "INSERT INTO cache_files (token, name, filename, file_path, size_bytes, created_at, last_accessed, tg_msg_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("", name, filename, str(target_path), size_bytes, now, now, tg_msg_id)
            )
            conn.commit()
        finally:
            conn.close()
            
    # Trigger auto disk check after adding new cache file
    clean_disk_cache_if_needed()
    return str(target_path)

def get_cached_file(name: str, filename: str = None) -> tuple[str | None, bool]:
    """
    Returns (file_path, is_valid_cache).
    If file exists locally and age < 24 hours, returns (path, True).
    """
    user_dir = CACHE_DIR / name
    if not user_dir.exists():
        return None, False
    
    if filename:
        target = user_dir / filename
        if target.exists():
            age = time.time() - target.stat().st_mtime
            if age <= CACHE_TTL_SECONDS:
                target.touch()
                return str(target), True
    else:
        files = [f for f in user_dir.glob("*") if f.is_file()]
        if files:
            newest = max(files, key=lambda f: f.stat().st_mtime)
            age = time.time() - newest.stat().st_mtime
            if age <= CACHE_TTL_SECONDS:
                newest.touch()
                return str(newest), True
                
    return None, False

def get_cache_stats() -> dict:
    total_size = 0
    file_count = 0
    for p in CACHE_DIR.rglob("*"):
        if p.is_file():
            total_size += p.stat().st_size
            file_count += 1
            
    disk = shutil.disk_usage("/")
    used_gb = disk.used / 1073741824
    total_gb = disk.total / 1073741824
    free_gb = disk.free / 1073741824
    cache_gb = total_size / 1073741824
    
    return {
        "cache_files": file_count,
        "cache_bytes": total_size,
        "cache_gb": cache_gb,
        "disk_used_gb": used_gb,
        "disk_total_gb": total_gb,
        "disk_free_gb": free_gb
    }

def clean_disk_cache_if_needed(threshold_gb: float = MAX_DISK_USAGE_GB) -> dict:
    """
    Checks cache folder size and server free disk space.
    If cache folder total size > threshold_gb (13.0 GB) OR free disk space < 2.0 GB,
    removes oldest cached files from local disk until usage is safe.
    """
    stats = get_cache_stats()
    cache_gb = stats["cache_gb"]
    free_gb = stats["disk_free_gb"]
    
    cleaned_bytes = 0
    deleted_count = 0
    
    if cache_gb > threshold_gb or free_gb < 2.0:
        logger.warning(f"Disk threshold check triggered! Cache size: {cache_gb:.2f}GB (max {threshold_gb}GB), Free disk: {free_gb:.2f}GB. Starting cache cleanup...")
        
        all_cache_files = []
        for p in CACHE_DIR.rglob("*"):
            if p.is_file():
                all_cache_files.append((p.stat().st_mtime, p.stat().st_size, p))
                
        all_cache_files.sort(key=lambda x: x[0])
        
        for mtime, size, fpath in all_cache_files:
            try:
                os.remove(fpath)
                cleaned_bytes += size
                deleted_count += 1
                logger.info(f"Cleaned cached file: {fpath.name} ({size / 1048576:.1f} MB)")
            except Exception as e:
                logger.error(f"Error deleting cached file {fpath}: {e}")
                
            curr_cache = sum(p.stat().st_size for p in CACHE_DIR.rglob("*") if p.is_file()) / 1073741824
            curr_free = shutil.disk_usage("/").free / 1073741824
            
            if curr_cache <= (threshold_gb - 1.0) and curr_free >= 3.0:
                break
                
        logger.info(f"Disk cleanup completed: Deleted {deleted_count} cached files, freed {cleaned_bytes / 1073741824:.2f} GB.")

    return {
        "deleted_count": deleted_count,
        "cleaned_bytes": cleaned_bytes,
        "cleaned_gb": cleaned_bytes / 1073741824
    }

# ── 10-Minute Periodic Backup Background Monitoring Task ────────────────────

_periodic_running = False

def start_periodic_background_monitor():
    global _periodic_running
    if _periodic_running:
        return
    _periodic_running = True
    
    def _loop():
        logger.info("Periodic backup & disk cleaner thread started.")
        while True:
            try:
                clean_disk_cache_if_needed(threshold_gb=MAX_DISK_USAGE_GB)
            except Exception as e:
                logger.error(f"Error in periodic background loop: {e}")
            time.sleep(600)
            
    t = threading.Thread(target=_loop, daemon=True, name="periodic_backup_monitor")
    t.start()

start_periodic_background_monitor()
