import token_manager
import tgdb
"""
Telegram Backup Browser — storage_app.py  (merged build: runs inside the same process/bot as Worker Hub, see app.py)
Browse files backed up to Telegram groups (forum topics = folders) from any browser.

v2: multiple groups (add / switch from the UI), periodic "anything new?" check
    (interval changeable from the browser), and a security hardening pass.
"""

import os, sys, re, signal, sqlite3, hashlib, hmac, secrets, time, threading, asyncio, mimetypes, ipaddress
import pty, fcntl, struct, termios, subprocess, base64 as _b64, shutil, tempfile
from datetime import timedelta
from functools import wraps
from urllib.parse import quote as urlquote

from flask import (Flask, render_template_string, redirect, url_for,
                   session, request, Response, jsonify, stream_with_context)
from pyrogram import Client
from pyrogram import raw as tg_raw
from pyrogram.errors import FloodWait

# ── Config (from env vars) ───────────────────────────────────────────────
def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default

# pyrogram lets only ONE file transfer run per client by default, and a transfer holds that slot for as long as its
# stream is open. One video player (several Range requests) + a background cache fill + a download then block each
# other: playback freezes in the middle and downloads stall. Allow several at once.
TG_TRANSMISSIONS = max(2, min(16, _env_int("TG_MAX_TRANSMISSIONS", 8)))

API_ID          = _env_int("API_ID", 0)
API_HASH        = os.environ.get("API_HASH", "")
BOT_TOKEN       = os.environ.get("BOT_TOKEN", "")
BOT_NAME        = os.environ.get("BOT_NAME", "").lstrip("@")
BACKUP_GROUP_ID = _env_int("BACKUP_GROUP_ID", 0)          # first / legacy group
OWNER_CHAT_ID   = _env_int("OWNER_CHAT_ID", 0)

# Merged build: app.py plugs Worker Hub's login (password + 2FA) in here, so ONE login unlocks the whole bot.
# Standalone (hooks left None): only OWNER_CHAT_ID is trusted, exactly like before.
ADMIN_CHECK = None      # callable(uid) -> bool
ADMIN_IDS   = None      # callable() -> iterable of admin ids

def _is_owner(uid):
    if not uid:
        return False
    if ADMIN_CHECK is not None:
        try:
            return bool(ADMIN_CHECK(uid))
        except Exception:
            return False
    return uid == OWNER_CHAT_ID

def _owner_chat():
    if OWNER_CHAT_ID:
        return OWNER_CHAT_ID
    try:
        ids = sorted(ADMIN_IDS()) if ADMIN_IDS else []
    except Exception:
        ids = []
    return ids[0] if ids else 0
WEB_PASSWORD    = os.environ.get("WEB_PASSWORD", "")
WEB_URL         = os.environ.get("WEB_URL", "http://localhost:8080")
MONGO_URI       = os.environ.get("MONGO_URI", "")      # optional: persists index across restarts
MONGO_DB        = os.environ.get("MONGO_DB", "tgbackup")
# Optional: Pyrogram session string of YOUR user account. A bot can never see files
# uploaded by ANOTHER bot, a user account can. When set, it is used to read the group.
USER_SESSION    = os.environ.get("USER_SESSION", "").strip()

# Extra groups that are always present (comma separated). Groups can also be
# added later from the web UI (they are stored in SQLite / the Mongo snapshot).
ENV_GROUP_IDS = []
for _x in [str(BACKUP_GROUP_ID)] + os.environ.get("BACKUP_GROUP_IDS", "").split(",") + [os.environ.get("BACKUP_GROUP", "")]:   # BACKUP_GROUP is always kept, UI can not remove it
    try:
        _g = int(_x.strip())
    except ValueError:
        continue
    if _g and _g not in ENV_GROUP_IDS:
        ENV_GROUP_IDS.append(_g)
LEGACY_GID = BACKUP_GROUP_ID or (ENV_GROUP_IDS[0] if ENV_GROUP_IDS else 0)

MAX_GROUPS   = 20
MIN_POLL     = 10          # seconds — lowest "check for new files" interval
MAX_POLL     = 3600
POLL_DEFAULT = min(MAX_POLL, max(MIN_POLL, _env_int("POLL_INTERVAL", 60)))
MAX_FAIL     = _env_int("MAX_FAIL", 2)           # wrong password attempts before block
BLOCK_SECS   = _env_int("BLOCK_SECS", 86400)     # 24 hours
# How many reverse proxies sit in front of this app (Koyeb/Render/Cloudflare...).
# The client IP is taken from the RIGHT side of X-Forwarded-For, so a visitor
# can't fake it. 0 = no proxy (use the socket address).
TRUST_PROXY  = _env_int("TRUST_PROXY", 1)

# ── Security: refuse obviously unsafe config ──────────────────────────────
_pw = (WEB_PASSWORD or "").strip().strip('"').strip("'")
if _pw.lower() in ("", "changeme", "yourstrongpassword123!"):
    print("[security] WEB_PASSWORD is empty / default — refusing to start. "
          "Set a strong WEB_PASSWORD env var.", flush=True)
    sys.exit(1)
if len(_pw) < 10:
    print("[security] WARNING: WEB_PASSWORD is shorter than 10 characters.", flush=True)

_sk = os.environ.get("SECRET_KEY", "")
if len(_sk) < 32 or _sk.startswith("CHANGE_THIS"):
    print("[security] WARNING: SECRET_KEY missing/weak — using a random key "
          "(everyone gets logged out on every restart). Set SECRET_KEY to 64 random chars.",
          flush=True)
    _sk = secrets.token_hex(32)
SECRET_KEY = _sk
if "localhost" in WEB_URL or "127.0.0.1" in WEB_URL:
    print("[config] WARNING: WEB_URL is localhost — the login link sent by the bot will not work "
          "from your phone. Set WEB_URL to your public https URL.", flush=True)

DATA_DIR = os.environ.get("DATA_DIR", "/data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    DATA_DIR = os.path.join(tempfile.gettempdir() if "tempfile" in dir() else "/tmp", "tg_data")
    os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH  = os.path.join(DATA_DIR, "browser.db")
TMP_DIR  = os.environ.get("TMP_DL_DIR", "/tmp/tg_dl")
os.makedirs(TMP_DIR,  exist_ok=True)

# ── Flask ────────────────────────────────────────────────────────────────
app = Flask(__name__)

# ── Quiet logs: hide health-check / polling noise (GET /, /login, /healthz, /api/status, favicon) ──
import logging
class _QuietAccess(logging.Filter):
    _NOISE = ('"GET / HTTP', '"GET /login HTTP', '"GET /healthz', '"GET /favicon.ico', '"GET /api/status')
    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(n in msg for n in self._NOISE)
logging.getLogger("werkzeug").addFilter(_QuietAccess())
logging.getLogger("waitress").setLevel(logging.WARNING)
app.secret_key = SECRET_KEY
app.permanent_session_lifetime = timedelta(days=7)
app.config.update(
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=WEB_URL.startswith("https"),
    SESSION_COOKIE_HTTPONLY=True,
    MAX_CONTENT_LENGTH=2048 * 1024 * 1024,  # Allow up to 2 GB file uploads on /hapi/pc_upload
)
print(f"[env] groups={ENV_GROUP_IDS} | TRUST_PROXY={TRUST_PROXY} | "
      f"SECRET_KEY_from_env={'SECRET_KEY' in os.environ} | WEB_URL={WEB_URL}", flush=True)

@app.after_request
def _security_headers(resp):
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("X-Frame-Options", "SAMEORIGIN")        # same-origin: preview iframe still works
    if resp.mimetype == "text/html":
        h.setdefault("Content-Security-Policy",
                     "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                     "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                     "media-src 'self' blob:; frame-src 'self'; object-src 'self'; "
                     "connect-src 'self'; worker-src 'self'; manifest-src 'self'; base-uri 'self'; form-action 'self'; "
                     "frame-ancestors 'self'")
        h.setdefault("Cache-Control", "no-store")
    if request.path.startswith("/api/"):
        h["Cache-Control"] = "no-store"
    if WEB_URL.startswith("https"):
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp

# ── Database ─────────────────────────────────────────────────────────────
_db_lock = threading.Lock()

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

_shared = [None]

def _conn():
    """One long-lived connection for the hot helpers (used only while holding _db_lock).
    Before, every single query opened a new connection + PRAGMAs + closed it — thousands of times during a scan."""
    if _shared[0] is None:
        _shared[0] = get_db()
    return _shared[0]

def db_exec(sql, params=()):
    """Runs a write; returns the number of rows affected."""
    with _db_lock:
        conn = _conn()
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount
        except Exception:
            _shared[0] = None
            try:
                conn.close()
            except Exception:
                pass
            raise

def db_many(sql, params=()):
    with _db_lock:
        conn = _conn()
        try:
            return conn.execute(sql, params).fetchall()
        except Exception:
            _shared[0] = None
            try:
                conn.close()
            except Exception:
                pass
            raise

def db_one(sql, params=()):
    with _db_lock:
        conn = _conn()
        try:
            return conn.execute(sql, params).fetchone()
        except Exception:
            _shared[0] = None
            try:
                conn.close()
            except Exception:
                pass
            raise

def _low_priority():
    """Background threads (indexer, snapshots) get a lower OS priority than the bot / web threads."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
    except Exception:
        pass

def init_db():
    with _db_lock:
        conn = get_db()
        tcols = {r[1] for r in conn.execute("PRAGMA table_info(topics)")}
        legacy = bool(tcols) and "group_id" not in tcols
        if legacy:      # v1 (single group) database -> migrate below
            conn.executescript("""
                DROP INDEX IF EXISTS idx_files_topic;
                DROP INDEX IF EXISTS idx_files_path;
                DROP INDEX IF EXISTS idx_files_name;
                ALTER TABLE topics RENAME TO topics_old;
                ALTER TABLE files  RENAME TO files_old;
            """)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS groups (
                group_id  INTEGER PRIMARY KEY,
                title     TEXT DEFAULT '',
                source    TEXT DEFAULT 'ui',
                added_at  REAL DEFAULT 0,
                is_forum  INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS topics (
                group_id    INTEGER NOT NULL,
                topic_id    INTEGER NOT NULL,
                name        TEXT NOT NULL,
                path        TEXT NOT NULL,
                parent_path TEXT NOT NULL DEFAULT '',
                depth       INTEGER DEFAULT 0,
                msg_count   INTEGER DEFAULT 0,
                files_indexed INTEGER DEFAULT 0,
                updated_at  REAL DEFAULT 0,
                PRIMARY KEY (group_id, topic_id)
            );
            CREATE TABLE IF NOT EXISTS files (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id    INTEGER NOT NULL,
                msg_id      INTEGER NOT NULL,
                topic_id    INTEGER NOT NULL,
                folder_path TEXT NOT NULL,
                filename    TEXT NOT NULL,
                size        INTEGER DEFAULT 0,
                mime_type   TEXT DEFAULT '',
                UNIQUE(group_id, msg_id, topic_id)
            );
            CREATE INDEX IF NOT EXISTS idx_files_gtopic ON files(group_id, topic_id);
            CREATE INDEX IF NOT EXISTS idx_files_gpath  ON files(group_id, folder_path);
            CREATE INDEX IF NOT EXISTS idx_files_gmsg   ON files(group_id, msg_id);
            CREATE INDEX IF NOT EXISTS idx_files_name   ON files(filename COLLATE NOCASE);
            CREATE TABLE IF NOT EXISTS login_tokens (
                token       TEXT PRIMARY KEY,
                created_at  REAL NOT NULL,
                validated   INTEGER DEFAULT 0,
                ip          TEXT DEFAULT '',
                ua          TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS blocked_ips (
                ip            TEXT PRIMARY KEY,
                attempts      INTEGER DEFAULT 0,
                blocked_until REAL DEFAULT 0
            );
        """)
        if legacy:
            conn.execute("""INSERT OR IGNORE INTO topics
                (group_id, topic_id, name, path, parent_path, depth, msg_count, files_indexed, updated_at)
                SELECT ?, topic_id, name, path, parent_path, depth, msg_count, files_indexed, updated_at
                FROM topics_old""", (LEGACY_GID,))
            conn.execute("""INSERT OR IGNORE INTO files
                (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                SELECT ?, msg_id, topic_id, folder_path, filename, size, mime_type
                FROM files_old""", (LEGACY_GID,))
            conn.execute("DROP TABLE topics_old")
            conn.execute("DROP TABLE files_old")
            old = conn.execute("SELECT value FROM meta WHERE key='scan_cursor'").fetchone()
            if old:
                conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
                             (f"cursor_{LEGACY_GID}", old[0]))
            print(f"[db] migrated single-group database -> group {LEGACY_GID}", flush=True)
        gcols = {r[1] for r in conn.execute("PRAGMA table_info(groups)")}
        if "is_forum" not in gcols:
            conn.execute("ALTER TABLE groups ADD COLUMN is_forum INTEGER DEFAULT 1")
        lcols = {r[1] for r in conn.execute("PRAGMA table_info(login_tokens)")}
        for col in ("ip", "ua"):
            if col not in lcols:
                conn.execute(f"ALTER TABLE login_tokens ADD COLUMN {col} TEXT DEFAULT ''")
        for g in ENV_GROUP_IDS:
            conn.execute("INSERT OR IGNORE INTO groups (group_id, title, source, added_at) "
                         "VALUES (?, '', 'env', ?)", (g, time.time()))
            conn.execute("UPDATE groups SET source='env' WHERE group_id=?", (g,))
        conn.commit()
        conn.close()

init_db()

# ── Groups ───────────────────────────────────────────────────────────────
_chan_to_gid = {}       # telegram channel id (positive) -> group id (-100...)
_topics      = {}       # gid -> {topic_id: path}
_group_ver   = {}       # gid -> counter, bumped on every index change (browser polls it)
_last_check  = {}       # gid -> time of last "anything new?" check
_last_new    = {}       # gid -> time the last new item was found

def chan_id(gid):
    return (-1000000000000 - gid) if gid < -1000000000000 else 0

def list_groups():
    return db_many("SELECT group_id, title, source FROM groups ORDER BY added_at, group_id")

_group_err = {}         # gid -> last indexing error text (shown in the browser status bar)
_meta_retry = {}        # gid -> (retry not before, last exception)
_meta_ok = set()        # gids whose title / topics flag was read successfully from Telegram
_forum = {}             # gid -> True if the chat has Topics (folders); False = channel / normal group (ONE folder)

def _is_forum(gid):
    return _forum.get(gid, True)

def _has_topics(gid):
    """True once we have seen a REAL topic (id != 0) of this group: proof that it is a forum,
    even if Telegram's is_forum flag was read wrongly."""
    return any(t for t in _topics.get(gid, {}))

def refresh_chan_map():
    _chan_to_gid.clear()
    for r in db_many("SELECT group_id, is_forum FROM groups"):
        c = chan_id(r["group_id"])
        if c:
            _chan_to_gid[c] = r["group_id"]
        _forum[r["group_id"]] = bool(r["is_forum"] if r["is_forum"] is not None else 1)

refresh_chan_map()

def req_group():
    """Group the request is about: ?g=<id> or {"g": id} in the JSON body.
    Falls back to the first group. Returns None if unknown."""
    raw = request.args.get("g")
    if raw is None:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            raw = body.get("g")
    if raw is not None and str(raw).strip() != "":
        try:
            gid = int(raw)
        except (TypeError, ValueError):
            return None
        return gid if db_one("SELECT 1 FROM groups WHERE group_id=?", (gid,)) else None
    r = db_one("SELECT group_id FROM groups ORDER BY added_at, group_id LIMIT 1")
    return r["group_id"] if r else None

def _no_group():
    return jsonify({"ok": False, "msg": "group not found"}), 404

# ── Auth helpers ─────────────────────────────────────────────────────────
def get_ip():
    remote = request.remote_addr or ""
    ip = remote
    if TRUST_PROXY > 0:
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if len(parts) >= TRUST_PROXY:
            ip = parts[-TRUST_PROXY]          # rightmost = added by OUR proxy, can't be forged
    for cand in (ip, remote):
        try:
            return str(ipaddress.ip_address(cand))
        except ValueError:
            continue
    return "unknown"

def is_blocked(ip):
    row = db_one("SELECT attempts, blocked_until FROM blocked_ips WHERE ip=?", (ip,))
    if not row:
        return False
    if row["blocked_until"] > time.time():
        return True
    if row["attempts"] >= MAX_FAIL:
        db_exec("UPDATE blocked_ips SET attempts=0, blocked_until=0 WHERE ip=?", (ip,))
    return False

def record_fail(ip):
    db_exec("""
        INSERT INTO blocked_ips (ip, attempts, blocked_until)
        VALUES (?, 1, 0)
        ON CONFLICT(ip) DO UPDATE SET
            attempts = attempts + 1,
            blocked_until = CASE
                WHEN attempts + 1 >= ? THEN ? ELSE blocked_until
            END
    """, (ip, MAX_FAIL, time.time() + BLOCK_SECS))

def unblock_ip(ip):
    db_exec("UPDATE blocked_ips SET attempts=0, blocked_until=0 WHERE ip=?", (ip,))

def check_password(pwd):
    a = hashlib.sha256((pwd or "").strip().encode()).digest()
    b = hashlib.sha256((WEB_PASSWORD or "").strip().strip('"').strip("'").encode()).digest()
    return hmac.compare_digest(a, b)

def require_auth(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            # Render LOGIN_HTML with 200 OK on / and /browse/ so Android WebAPK Minting Server validates start_url + manifest without failing on a 302 redirect!
            if request.method in ("GET", "HEAD") and request.path in ("/", "/browse", "/browse/"):
                ip = get_ip()
                return render_template_string(LOGIN_HTML, blocked=is_blocked(ip), error=None, auth_bot_name=BOT_NAME, client_ip=ip)
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)
    return wrapped

def require_api(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            return jsonify({"ok": False, "msg": "login required"}), 401
        if request.method == "POST" and request.headers.get("X-Requested-With") != "fetch":
            return jsonify({"ok": False, "msg": "bad request"}), 400
        return f(*args, **kwargs)
    return wrapped

def _clean(s, n=120):
    """Make untrusted text safe to show inside a Telegram markdown message."""
    return re.sub(r"[`*_\[\]\r\n]", "", str(s or ""))[:n] or "?"

# ── Telegram client ──────────────────────────────────────────────────────
_tg_loop   = None
_tg_client = None
_tg_user   = None      # optional user-account client (reads the group)
_warmed    = False
_tg_ready  = threading.Event()

_MONGO_CLIENT_SINGLETON = None
_MONGO_CLIENT_LOCK = threading.Lock()

def _get_mongo_db():
    global _MONGO_CLIENT_SINGLETON
    if not MONGO_URI:
        return None
    with _MONGO_CLIENT_LOCK:
        if _MONGO_CLIENT_SINGLETON is None:
            from pymongo import MongoClient
            _MONGO_CLIENT_SINGLETON = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000, maxPoolSize=10)
        return _MONGO_CLIENT_SINGLETON[MONGO_DB]

def _load_session():
    """Saved bot session string (Mongo, or SESSION_STRING env). Reusing it
    avoids auth.ImportBotAuthorization on every restart — that call is what
    Telegram flood-limits when you redeploy several times."""
    env = os.environ.get("SESSION_STRING", "").strip()
    if env:
        return env
    if not MONGO_URI:
        return ""
    try:
        db = _get_mongo_db()
        doc = db["session"].find_one({"_id": "bot"})
        return (doc or {}).get("session_string", "")
    except Exception as e:
        print(f"[session] load failed: {e}", flush=True)
        return ""

def _session_user_id(sess):
    """Telegram user/bot id stored inside a Pyrogram session string (None if it can not be read)."""
    import base64, struct
    try:
        raw = base64.urlsafe_b64decode(sess + "=" * (-len(sess) % 4))
        for fmt in (">BI?256sQ?", ">B?256sQ?"):
            if struct.calcsize(fmt) == len(raw):
                return struct.unpack(fmt, raw)[-2]
    except Exception:
        pass
    return None

def _save_session(session_string):
    if not MONGO_URI or not session_string:
        return
    try:
        db = _get_mongo_db()
        db["session"].replace_one({"_id": "bot"},
                                  {"_id": "bot", "session_string": session_string},
                                  upsert=True)
        print("[session] saved", flush=True)
    except Exception as e:
        print(f"[session] save failed: {e}", flush=True)

# ── One Telegram session user at a time (rolling deploys) ────────────────
INSTANCE_ID = secrets.token_hex(6)
LOCK_STALE = 25               # seconds without heartbeat -> old instance is dead
_lock_started = False

def _lock_coll():
    return _get_mongo_db()["lock"]

def _acquire_lock(max_wait=420):
    global _lock_started
    if not MONGO_URI:
        return
    try:
        coll = _lock_coll()
        t0 = time.time()
        from pymongo.errors import DuplicateKeyError
        while True:
            now = time.time()
            try:          # one atomic step: two new instances can never both get it
                coll.update_one({"_id": "tg", "$or": [{"owner": INSTANCE_ID}, {"ts": {"$lt": now - LOCK_STALE}},
                                                      {"ts": {"$exists": False}}]},
                                {"$set": {"owner": INSTANCE_ID, "ts": now}}, upsert=True)
                break
            except DuplicateKeyError:
                pass
            if time.time() - t0 > max_wait:
                print("[lock] old instance still alive after waiting — continuing anyway", flush=True)
                coll.replace_one({"_id": "tg"}, {"_id": "tg", "owner": INSTANCE_ID, "ts": time.time()}, upsert=True)
                break
            _index_status["status"] = f"waiting for old instance to stop ({int(time.time() - t0)}s)"
            time.sleep(3)
        print(f"[lock] acquired by {INSTANCE_ID} after {int(time.time() - t0)}s", flush=True)
    except Exception as e:
        print(f"[lock] unavailable ({e}) — continuing without it", flush=True)
        return
    if not _lock_started:
        _lock_started = True
        threading.Thread(target=_lock_heartbeat, daemon=True, name="lock_hb").start()

def _lock_heartbeat():
    while True:
        time.sleep(10)
        try:
            _lock_coll().update_one({"_id": "tg", "owner": INSTANCE_ID}, {"$set": {"ts": time.time()}})
        except Exception as e:
            print(f"[lock] heartbeat failed: {e}", flush=True)

def _release_lock():
    if not MONGO_URI:
        return
    try:
        _lock_coll().delete_one({"_id": "tg", "owner": INSTANCE_ID})
    except Exception:
        pass

def _on_sigterm(signum, frame):
    """Deploy/stop: log out of Telegram cleanly and free the lease so the NEW instance can start at once.
    Order matters: stop clients -> RELEASE THE LOCK -> only then the slow stuff (snapshot). Before, the snapshot
    ran first, the platform killed us before the lock was freed, and the new instance waited 60-90 s
    (files / commands dead during that time)."""
    print("[shutdown] SIGTERM — stopping Telegram clients, releasing lock", flush=True)
    try:
        engine = globals().get("_db_engine")
        if engine:                       # pending database writes go to Telegram before the client stops
            t = threading.Thread(target=engine.flush_all, args=(15,), daemon=True)
            t.start()
            t.join(16)
    except Exception as e:
        print(f"[shutdown] db flush: {e}", flush=True)
    try:
        if _tg_loop:
            for c in (_tg_user, _tg_client):
                if c is not None:
                    try:
                        asyncio.run_coroutine_threadsafe(c.stop(), _tg_loop).result(timeout=3)
                    except Exception:
                        pass
    except Exception as e:
        print(f"[shutdown] {e}", flush=True)
    _release_lock()
    try:
        if _snapshot_dirty and MONGO_URI:
            t = threading.Thread(target=snapshot_save, daemon=True)
            t.start()
            t.join(5)
    except Exception as e:
        print(f"[shutdown] {e}", flush=True)
    os._exit(0)

def _delete_session():
    """Forget the saved bot session (Mongo) so the next start logs in fresh with BOT_TOKEN."""
    if not MONGO_URI:
        return
    try:
        _get_mongo_db()["session"].delete_one({"_id": "bot"})
        print("[session] bad bot session deleted from MongoDB", flush=True)
    except Exception as e:
        print(f"[session] delete failed: {e}", flush=True)

def magic_login_url():
    """One-time (5 min) website login URL. Used by the bot reply AND by Worker Hub's menu button."""
    db_exec("DELETE FROM login_tokens WHERE created_at < ?", (time.time() - 900,))
    token = secrets.token_urlsafe(32)
    db_exec("INSERT INTO login_tokens (token, created_at, validated, ip, ua) VALUES (?, ?, 2, 'bot', 'bot')",
            (token, time.time()))
    return f"{WEB_URL.rstrip('/')}/magic_login?t={token}"

async def _send_magic_link(msg):
    """Owner sent /start or /login to the bot -> reply with a one-time login button.
    (validated=2 marks a 'magic' token; opening the link logs that browser in.)"""
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    url = magic_login_url()
    # Inline URL button (no link preview, so Telegram's preview fetcher can't burn the token)
    await msg.reply(
        "🔐 **Backup Browser login**\n\n"
        "खालचं बटन दाब — login होऊन site उघडेल.\n"
        "⏰ 5 मिनिटं valid, फक्त **एकदाच** चालतं. तू मागितलं नसेल तर वापरू नकोस.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔓 Open Backup Browser", url=url)],
            [InlineKeyboardButton("👤 Telegram User Login", callback_data="ul:begin")]]),
        disable_web_page_preview=True)

async def _send_keyboard(msg):
    """Persistent button under the chat box, so no command has to be typed."""
    from pyrogram.types import ReplyKeyboardMarkup, KeyboardButton
    try:
        kb = ReplyKeyboardMarkup([[KeyboardButton("🔓 Login"), KeyboardButton("👤 User Login")]], resize_keyboard=True, is_persistent=True)
    except TypeError:
        kb = ReplyKeyboardMarkup([[KeyboardButton("🔓 Login"), KeyboardButton("👤 User Login")]], resize_keyboard=True)
    await msg.reply("👇 **🔓 Login** = website login link, **👤 User Login** = Telegram account login (files दिसण्यासाठी).", reply_markup=kb)

def run_telegram():
    global _tg_loop, _tg_client
    _tg_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_tg_loop)

    async def _start():
        global _tg_client
        from pyrogram import filters
        from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

        _loop = asyncio.get_running_loop()
        await _loop.run_in_executor(None, _acquire_lock)      # wait for the OLD instance to stop
        sess = await _loop.run_in_executor(None, _load_session)
        # A saved session that belongs to ANOTHER bot (BOT_TOKEN was changed) would silently keep running the OLD bot:
        # "Send to Telegram" then arrives from the old bot and the Hub's user-login messages never reach us.
        want = BOT_TOKEN.split(":", 1)[0].strip()
        sid = _session_user_id(sess) if sess else None
        if sess and sid is not None and str(sid) != want:
            print(f"[session] saved session belongs to bot {sid}, but BOT_TOKEN is bot {want} — "
                  f"discarding it and logging in with BOT_TOKEN"
                  + (" (remove the SESSION_STRING env variable!)" if os.environ.get("SESSION_STRING", "").strip() else ""),
                  flush=True)
            await _loop.run_in_executor(None, _delete_session)
            sess = ""
        print(f"[session] using saved session: {bool(sess)}", flush=True)

        _tg_client = Client(
            name="tg_browser",
            api_id=API_ID,
            api_hash=API_HASH,
            bot_token=BOT_TOKEN,
            session_string=sess or None,
            in_memory=True,
            sleep_threshold=12,
            max_concurrent_transmissions=TG_TRANSMISSIONS,
        )

        # ── /start TOKEN — ask the owner to approve a web login ──────────
        @_tg_client.on_message(filters.command("start") & filters.private)
        async def on_start(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                pass                       # stay silent to strangers (hub decides what they see)
                return
            args = msg.text.split(maxsplit=1)
            token = args[1].strip() if len(args) > 1 else ""
            if not token:
                if ADMIN_CHECK is None:             # merged build: Worker Hub shows the main menu instead
                    await _send_magic_link(msg)
                    await _send_keyboard(msg)
                return
            row = db_one("SELECT * FROM login_tokens WHERE token=? AND validated=0", (token,))
            if not row:
                await msg.reply("❌ Invalid or already-used link. Request a new one from the browser.")
                return
            if time.time() - row["created_at"] > 300:
                await msg.reply("⏰ Link expired (5 min). Request a new one.")
                return
            # Anyone can send the owner a link containing THEIR token (phishing),
            # so never approve silently — show who is asking and require a tap.
            await msg.reply(
                "🔐 **Login request**\n\n"
                f"🌐 IP: `{_clean(row['ip'])}`\n"
                f"💻 Browser: `{_clean(row['ua'])}`\n\n"
                "ही request **तूच** केलीस का? नसेल तर ❌ Deny दाब.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Approve", callback_data=f"ok:{token}"),
                    InlineKeyboardButton("❌ Deny",    callback_data=f"no:{token}"),
                ]]))

        @_tg_client.on_message(filters.command("login") & filters.private)
        async def on_login(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                pass                       # stay silent to strangers (hub decides what they see)
                return
            await _send_magic_link(msg)

        @_tg_client.on_message(filters.command("userlogin") & filters.private)
        async def on_userlogin(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                pass                       # stay silent to strangers (hub decides what they see)
                return
            await _login_begin(msg, msg.from_user.id)

        @_tg_client.on_message(filters.command("usercancel") & filters.private)
        async def on_usercancel(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                return
            await _login_cleanup(msg.from_user.id)
            await msg.reply("🚫 User login रद्द केला.")

        @_tg_client.on_message(filters.command("userlogout") & filters.private)
        async def on_userlogout(client, msg):
            global _tg_user
            if not msg.from_user or not _is_owner(msg.from_user.id):
                return
            if _tg_user is not None:
                old, _tg_user = _tg_user, None
                try:
                    await old.stop()
                except Exception:
                    pass
            _user_status.update(ready=False, me="", error="", uid=None)
            await _loop.run_in_executor(None, _delete_user_session)
            extra = "\n(USER_SESSION env variable आहे — तो तिथून काढ.)" if USER_SESSION else ""
            await msg.reply("👋 User session काढला (database मधून delete). "
                            "Telegram app → Settings → Devices मधूनही हा session terminate करू शकतोस." + extra)

        @_tg_client.on_message(filters.private & filters.text, group=1)
        async def on_text(client, msg):
            # group=1 -> runs AFTER the command handlers, so /unblock, /status etc. still work.
            t = msg.text or ""
            if t.startswith("/"):
                return
            if not msg.from_user or not _is_owner(msg.from_user.id):
                return
            if msg.from_user.id in _login_state:        # in the middle of user login
                await _login_step(msg)
                return
            if t.strip() == "👤 User Login":
                await _login_begin(msg, msg.from_user.id)
                return
            if ADMIN_CHECK is None or t.strip() == "🔓 Login":
                await _send_magic_link(msg)             # "🔓 Login" button (standalone: any text)

        async def _storage_cb_f(_, __, q):
            d = q.data.decode(errors="ignore") if isinstance(q.data, bytes) else (q.data or "")
            return d.split(":", 1)[0] in ("ul", "ok", "no")

        @_tg_client.on_callback_query(filters.create(_storage_cb_f))
        async def on_cb(client, cq):
            if not cq.from_user or not _is_owner(cq.from_user.id):
                pass
                return
            data = cq.data.decode() if isinstance(cq.data, bytes) else (cq.data or "")
            action, _, token = data.partition(":")
            if action == "ul":
                await _login_begin(cq.message, cq.from_user.id)
                await cq.answer()
                return
            if action == "ok":
                n = db_exec("UPDATE login_tokens SET validated=1 "
                            "WHERE token=? AND validated=0 AND created_at>?",
                            (token, time.time() - 300))
                text = ("✅ **Login approved!**\n\nआता ज्या browser मध्ये login page उघडलं होतं "
                        "तिथे परत जा, ते आपोआप login होईल.") if n else \
                       "⏰ Link expired / already used. Request a new one."
            elif action == "no":
                db_exec("DELETE FROM login_tokens WHERE token=?", (token,))
                text = "🚫 Login denied."
            else:
                await cq.answer()
                return
            try:
                await cq.message.edit_text(text)
            except Exception:
                pass
            await cq.answer()

        # ── /unblock [IP] ────────────────────────────────────────────────
        @_tg_client.on_message(filters.command("unblock") & filters.private)
        async def on_unblock(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                return
            args = msg.text.split(maxsplit=1)
            if len(args) < 2:
                rows = db_many(
                    "SELECT ip, blocked_until FROM blocked_ips WHERE blocked_until > ?",
                    (time.time(),)
                )
                if not rows:
                    await msg.reply("✅ No IPs are currently blocked.")
                else:
                    from datetime import datetime
                    lines = [
                        f"🚫 `{r['ip']}` — until {datetime.fromtimestamp(r['blocked_until']).strftime('%d/%m %H:%M')}"
                        for r in rows
                    ]
                    await msg.reply(
                        "**Blocked IPs:**\n" + "\n".join(lines) +
                        "\n\nUse `/unblock <IP>` to unblock."
                    )
                return
            ip = args[1].strip()
            unblock_ip(ip)
            await msg.reply(f"✅ `{_clean(ip)}` unblocked.")

        # ── /status ──────────────────────────────────────────────────────
        @_tg_client.on_message(filters.command("status") & filters.private)
        async def on_status(client, msg):
            if not msg.from_user or not _is_owner(msg.from_user.id):
                return
            topics_count = db_one("SELECT COUNT(*) as c FROM topics")["c"]
            files_count  = db_one("SELECT COUNT(*) as c FROM files")["c"]
            groups_count = db_one("SELECT COUNT(*) as c FROM groups")["c"]
            await msg.reply(
                f"📊 **Backup Browser**\n\n"
                f"👥 Groups: `{groups_count}`\n"
                f"🗂 Topics indexed: `{topics_count}`\n"
                f"📄 Files indexed:  `{files_count}`\n"
                f"👤 User session: `{'ON ' + _user_status['me'] if _user_status['ready'] else 'OFF (/userlogin)'}`\n"
                f"🔄 Indexer: `{_index_status['status']}`\n"
                f"⏱ Check every: `{get_poll_interval()}s`\n"
                f"🌐 URL: {WEB_URL}"
            )

        from pyrogram.handlers import RawUpdateHandler
        # group=-1 so it runs alongside (not instead of) the command handlers
        _tg_client.add_handler(RawUpdateHandler(_on_raw_update), group=-1)
        from pyrogram.errors import AuthKeyDuplicated, AuthKeyUnregistered
        resets = 0
        dups = 0
        while True:
            try:
                await _tg_client.start()
                break
            except AuthKeyDuplicated as e:
                # Probably the old instance is still shutting down: just wait and retry
                # (keep the session). Only after ~2 minutes treat it as dead.
                dups += 1
                if dups <= 12:
                    _index_status["status"] = f"telegram: session busy, retry {dups}/12"
                    print(f"[tg] session in use elsewhere (old instance still stopping?) — "
                          f"retry {dups}/12 in 10s", flush=True)
                    try:
                        await _tg_client.disconnect()
                    except Exception:
                        pass
                    await asyncio.sleep(10)
                    continue
                resets += 1
                print("[tg] session still busy after 2 min — discarding it", flush=True)
                try:
                    await _tg_client.disconnect()
                except Exception:
                    pass
                await _loop.run_in_executor(None, _delete_session)
                from pyrogram.storage import MemoryStorage
                _tg_client.storage = MemoryStorage("tg_browser")
                sess = ""
                await asyncio.sleep(3)
            except AuthKeyUnregistered as e:
                # Saved session was revoked: throw it away, log in again with BOT_TOKEN.
                resets += 1
                if resets > 2:
                    raise
                print(f"[tg] saved bot session rejected ({type(e).__name__}) — "
                      f"logging in fresh with BOT_TOKEN. Make sure only ONE instance runs, "
                      f"and that SESSION_STRING env is not set.", flush=True)
                _index_status["status"] = "telegram: re-login with bot token"
                try:
                    await _tg_client.disconnect()
                except Exception:
                    pass
                await _loop.run_in_executor(None, _delete_session)
                from pyrogram.storage import MemoryStorage
                _tg_client.storage = MemoryStorage("tg_browser")
                sess = ""
                await asyncio.sleep(3)
            except FloodWait as e:
                wait = int(getattr(e, "value", 60)) + 5
                _index_status["status"] = f"telegram login flood wait {wait}s"
                print(f"[tg] login FloodWait {wait}s — waiting (don't redeploy)", flush=True)
                try:
                    await _tg_client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(wait)
        if not sess:
            try:
                new_sess = await _tg_client.export_session_string()
                await _loop.run_in_executor(None, _save_session, new_sess)
            except Exception as e:
                print(f"[session] export failed: {e}", flush=True)
        try:
            me_bot = await _tg_client.get_me()
            print(f"[tg] bot client = @{me_bot.username} ({me_bot.id})", flush=True)
            _bot_info.update(id=me_bot.id, username=me_bot.username or "")
            if str(me_bot.id) != want:
                print(f"[tg] WARNING: Pyrogram runs as bot {me_bot.id} but BOT_TOKEN is bot {want}", flush=True)
        except Exception as e:
            print(f"[tg] get_me failed: {e}", flush=True)
        usess = await _loop.run_in_executor(None, _load_user_session)
        if usess:
            for attempt in range(1, 13):
                try:
                    await _start_user(usess)
                    print(f"[tg] user client ready as {_user_status['me']} (reads the group)", flush=True)
                    break
                except AuthKeyDuplicated:
                    print(f"[tg] user session in use elsewhere — retry {attempt}/12 in 10s", flush=True)
                    _user_status.update(ready=False, error="session busy (old instance stopping)")
                    await asyncio.sleep(10)
                except Exception as e:
                    _user_status.update(ready=False, error=f"{type(e).__name__}: {e}")
                    print(f"[tg] user session failed: {e} — send /userlogin to the bot", flush=True)
                    break
        asyncio.create_task(_bridge_sweeper())
        _tg_ready.set()
        print("[tg] Client ready", flush=True)
        await asyncio.Event().wait()

    try:
        _tg_loop.run_until_complete(_start())
    except Exception as e:
        import traceback
        traceback.print_exc()
        _index_status["status"] = f"telegram error: {type(e).__name__}: {e}"
        print(f"[tg] FATAL — Telegram client stopped: {e}", flush=True)

def tg(coro, timeout=120, cancel=False):
    """Run a coroutine on the Telegram event loop from any thread.
    cancel=True: when the wait times out the coroutine is CANCELLED too. Without this a timed-out stream read keeps
    running as a zombie on the Telegram loop and keeps holding pyrogram's file-transfer slot, so every next
    request for a video waits behind it (= video freezes / downloads hang)."""
    if not _tg_ready.is_set():
        coro.close()
        raise RuntimeError("Telegram अजून connect झालं नाही (status bar बघ / logs तपास)")
    fut = asyncio.run_coroutine_threadsafe(coro, _tg_loop)
    try:
        return fut.result(timeout=timeout)
    except BaseException:
        if cancel:
            fut.cancel()
        raise

def tgs(coro, timeout=25):
    """tg() for streaming reads: short stall timeout (proxies cut idle connections after ~60 s) + cancel on timeout."""
    return tg(coro, timeout=timeout, cancel=True)

def _rd():
    """Client used to READ the group: user account if configured, else the bot."""
    return _tg_user or _tg_client

async def _warm():
    """A fresh user session has an empty peer cache; loading dialogs fills it."""
    global _warmed
    if _tg_user and not _warmed:
        async for _ in _tg_user.get_dialogs():
            pass
        _warmed = True

async def _get_chat(gid):
    """Bot first (the bot must be in the group anyway to open files), user account as fallback."""
    try:
        return await _tg_client.get_chat(gid)
    except Exception:
        if not _tg_user:
            raise
        await _warm()
        return await _tg_user.get_chat(gid)

# ── Opening files: BOT does the heavy work, user account only helps briefly ─
# A bot cannot read files uploaded by ANOTHER bot. When that happens the user
# account makes an instant, server-side copy of the message inside the group
# (no data transfer, a fraction of a second); the copy is a normal user message,
# so the bot can read it and does the real download / streaming itself.
# Copies are deleted again after BRIDGE_TTL seconds of inactivity.
# Order: 1) bot reads original  2) bot reads user-made copy  3) user reads directly.
_bridge = {}                 # (gid, msg_id) -> {"id": copy_id, "ts": last use, "hold": busy-until}
_bridge_lock = None
BRIDGE_TTL = 600

def _bridge_touch(gid, msg_id, hold=0):
    b = _bridge.get((gid, msg_id))
    if b:
        b["ts"] = time.time()
        if hold:
            b["hold"] = time.time() + hold

def _bridge_release(gid, msg_id):
    b = _bridge.get((gid, msg_id))
    if b:
        b["hold"] = 0
        b["ts"] = time.time()

def _ok_msg(m):
    return bool(m) and not getattr(m, "empty", False) and getattr(m, "media", None)

async def _resolve_msg(gid, msg_id):
    """-> (client, message) that can be downloaded/streamed, or (None, None)."""
    global _bridge_lock
    key = (gid, msg_id)
    b = _bridge.get(key)
    if b:                                            # already bridged: bot reads the copy
        try:
            m = await _tg_client.get_messages(gid, b["id"])
            if _ok_msg(m):
                b["ts"] = time.time()
                return _tg_client, m
        except Exception:
            pass
        _bridge.pop(key, None)
    try:                                             # 1) bot reads the original
        m = await _tg_client.get_messages(gid, msg_id)
        if _ok_msg(m):
            return _tg_client, m
    except Exception as e:
        print(f"[open] bot read failed: {e}", flush=True)
    if not _tg_user:
        return None, None
    if _bridge_lock is None:
        _bridge_lock = asyncio.Lock()
    async with _bridge_lock:                         # 2) user makes a copy, bot reads it
        b = _bridge.get(key)
        if b:
            return _tg_client, await _tg_client.get_messages(gid, b["id"])
        try:
            await _warm()
            c = await _tg_user.copy_message(chat_id=gid, from_chat_id=gid,
                                            message_id=msg_id, disable_notification=True)
            m2 = await _tg_client.get_messages(gid, c.id)
            if _ok_msg(m2):
                _bridge[key] = {"id": c.id, "ts": time.time(), "hold": 0}
                return _tg_client, m2
            try:
                await _tg_user.delete_messages(gid, c.id)
            except Exception:
                pass
            print("[open] bot cannot read the user-made copy either — using user account", flush=True)
        except Exception as e:
            print(f"[open] bridge copy failed: {e}", flush=True)
    try:                                             # 3) last resort: user account reads directly
        mu = await _tg_user.get_messages(gid, msg_id)
        if _ok_msg(mu):
            return _tg_user, mu
    except Exception as e:
        print(f"[open] user read failed: {e}", flush=True)
    return None, None

async def _bridge_sweeper():
    while True:
        await asyncio.sleep(60)
        now = time.time()
        dead = [(k, v) for k, v in list(_bridge.items())
                if now > max(v["ts"] + BRIDGE_TTL, v.get("hold", 0))]
        by_gid = {}
        for k, v in dead:
            _bridge.pop(k, None)
            by_gid.setdefault(k[0], []).append(v["id"])
        for gid, ids in by_gid.items():
            try:
                await (_tg_user or _tg_client).delete_messages(gid, ids)
            except Exception as e:
                print(f"[open] copy cleanup failed: {e}", flush=True)

# ── User-account login (done inside the bot chat) ────────────────────────
# Owner sends /start -> taps "👤 Telegram User Login" (or /userlogin) -> phone ->
# OTP (any separators ok: 1-3-2-2-2) -> 2FA password if enabled.
# Only the resulting session string is stored (SQLite + MongoDB), never the
# phone number / OTP / password. The user's messages with OTP / password are
# deleted from the chat right after they are read.
_user_status = {"ready": False, "me": "", "error": "", "uid": None}
_bot_info = {"id": 0, "username": ""}
_login_state = {}            # owner id -> {"step", "client", "phone", "hash", "tries", "ts"}
LOGIN_TTL = 600

def _digits(s):
    return re.sub(r"\D", "", s or "")

def _load_user_session():
    if USER_SESSION:
        return USER_SESSION
    if MONGO_URI:
        try:
            db = _get_mongo_db()
            doc = db["session"].find_one({"_id": "user"})
            if doc and doc.get("session_string"):
                return doc["session_string"]
        except Exception as e:
            print(f"[user-session] mongo load failed: {e}", flush=True)
    row = db_one("SELECT value FROM meta WHERE key='user_session_string'")
    return row["value"] if row else ""

def _save_user_session(sess):
    meta_set("user_session_string", sess)
    if MONGO_URI:
        try:
            db = _get_mongo_db()
            db["session"].replace_one({"_id": "user"}, {"_id": "user", "session_string": sess}, upsert=True)
        except Exception as e:
            print(f"[user-session] mongo save failed: {e}", flush=True)
    else:
        print("[user-session] MONGO_URI not set — session is lost on restart, "
              "you will have to /userlogin again", flush=True)

def _delete_user_session():
    db_exec("DELETE FROM meta WHERE key='user_session_string'")
    if MONGO_URI:
        try:
            _get_mongo_db()["session"].delete_one({"_id": "user"})
        except Exception as e:
            print(f"[user-session] mongo delete failed: {e}", flush=True)

async def _start_user(sess):
    """(Re)start the user-account client that reads the group."""
    global _tg_user, _warmed
    from pyrogram.handlers import RawUpdateHandler
    if _tg_user is not None:
        old, _tg_user = _tg_user, None
        try:
            await old.stop()
        except Exception:
            pass
    _warmed = False
    c = Client(name="tg_user", api_id=API_ID, api_hash=API_HASH,
               device_model=os.environ.get("TG_DEVICE_MODEL", "Desktop"), system_version=os.environ.get("TG_SYSTEM_VERSION", "Windows 11 x64"), app_version=os.environ.get("TG_APP_VERSION", "7.3.1 x64"),
               lang_code="en", session_string=sess, in_memory=True, sleep_threshold=120,
               max_concurrent_transmissions=TG_TRANSMISSIONS)
    c.add_handler(RawUpdateHandler(_on_raw_update), group=-1)
    await c.start()
    me = await c.get_me()
    _tg_user = c
    _user_status.update(ready=True, error="", uid=me.id, phone=me.phone_number or "",
                        me=f"{me.first_name or ''} ({me.id})".strip())

# ── One login for BOTH halves (Telegram UI /app  <->  Storage scanning account) ───────────────
# Telegram lets an already logged-in account approve a "QR login token" for a second session.
# So the account is logged in only ONCE (in /app or in Storage) and the other side gets its own
# session by approval — no second OTP / password round trip, and no shared auth key (that would
# give AUTH_KEY_DUPLICATED).
_qr_links = {}               # link id -> {"c": pyrogram Client (connected, not logged in), "ts": time}

def user_info():
    return {"ready": bool(_user_status["ready"]), "me": _user_status.get("me", ""),
            "uid": _user_status.get("uid"), "error": _user_status.get("error", "")}

async def _qr_begin_async():
    for k, v in list(_qr_links.items()):                    # forget abandoned links
        if time.time() - v["ts"] > 600:
            _qr_links.pop(k, None)
            try:
                await v["c"].disconnect()
            except Exception:
                pass
    c = Client(name=f"qr{secrets.token_hex(3)}", api_id=API_ID, api_hash=API_HASH,
               device_model=os.environ.get("TG_DEVICE_MODEL", "Desktop"), system_version=os.environ.get("TG_SYSTEM_VERSION", "Windows 11 x64"), app_version=os.environ.get("TG_APP_VERSION", "7.3.1 x64"), lang_code="en", in_memory=True)
    await c.connect()
    try:
        r = await c.session.invoke(tg_raw.functions.auth.ExportLoginToken(
            api_id=API_ID, api_hash=API_HASH, except_ids=[]))
        if not isinstance(r, tg_raw.types.auth.LoginToken):
            raise RuntimeError("Telegram returned an unexpected login response")
    except Exception:
        await c.disconnect()
        raise
    lid = secrets.token_urlsafe(8)
    _qr_links[lid] = {"c": c, "ts": time.time()}
    return lid, r.token

async def _qr_finish_async(lid, pw):
    from pyrogram.errors import SessionPasswordNeeded
    from pyrogram.session import Session, Auth
    st = _qr_links.get(lid)
    if not st:
        raise RuntimeError("link expired — try again")
    c = st["c"]
    st["ts"] = time.time()
    try:
        if pw:
            await c.check_password(pw)                      # sets the user id on success
        else:
            user = None
            for _ in range(12):                             # the other side approves within a second or two
                try:
                    r = await c.session.invoke(tg_raw.functions.auth.ExportLoginToken(
                        api_id=API_ID, api_hash=API_HASH, except_ids=[]))
                    if isinstance(r, tg_raw.types.auth.LoginTokenMigrateTo):    # account lives on another data centre
                        await c.session.stop()
                        await c.storage.dc_id(r.dc_id)
                        await c.storage.auth_key(await Auth(c, r.dc_id, await c.storage.test_mode()).create())
                        c.session = Session(c, r.dc_id, await c.storage.auth_key(), await c.storage.test_mode())
                        await c.session.start()
                        r = await c.session.invoke(tg_raw.functions.auth.ImportLoginToken(token=r.token))
                except SessionPasswordNeeded:
                    return {"ok": False, "need_password": True, "link_id": lid}
                if isinstance(r, tg_raw.types.auth.LoginTokenSuccess):
                    user = r.authorization.user
                    break
                await asyncio.sleep(1.5)
            if user is None:
                raise TimeoutError("account ने login approve केला नाही")
            await c.storage.user_id(user.id)
            await c.storage.is_bot(False)
    except SessionPasswordNeeded:
        return {"ok": False, "need_password": True, "link_id": lid}
    except Exception:
        _qr_links.pop(lid, None)
        try:
            await c.disconnect()
        except Exception:
            pass
        raise
    sess = await c.export_session_string()
    _qr_links.pop(lid, None)
    try:
        await c.disconnect()
    except Exception:
        pass
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _save_user_session, sess)
    await _start_user(sess)
    asyncio.create_task(_reindex_all())                     # every group is scanned again with the new account
    return {"ok": True, "me": _user_status["me"]}

def qr_begin():
    return tg(_qr_begin_async(), timeout=60)

def qr_finish(lid, pw=None):
    return tg(_qr_finish_async(lid, pw), timeout=90)

def user_accept_token(token):
    """Storage's user account approves a login token requested by the Telegram UI engine."""
    async def _acc():
        if _tg_user is None:
            raise RuntimeError("Storage user account नाही")
        await _tg_user.invoke(tg_raw.functions.auth.AcceptLoginToken(token=bytes(token)))
    tg(_acc(), timeout=30)

async def _reindex_all():
    """After a (new) user login: wipe + rescan every group with the user account."""
    global _scan_epoch
    _scan_epoch += 1                       # tells running (bot) scans to stop
    for _ in range(120):                   # wait (max ~2 min) until they really stopped
        if not _scanning:
            break
        await asyncio.sleep(1)
    for r in list_groups():
        gid = r["group_id"]
        if gid in _scanning:
            continue
        db_exec("DELETE FROM files  WHERE group_id=?", (gid,))
        db_exec("DELETE FROM topics WHERE group_id=?", (gid,))
        meta_set(f"cursor_{gid}", 0)
        _topics[gid] = {}
        _changed(gid)
        await _full_index(gid)

async def _login_cleanup(uid):
    st = _login_state.pop(uid, None)
    if st and st.get("client"):
        try:
            await st["client"].disconnect()
        except Exception:
            pass

async def _login_begin(msg, uid):
    await _login_cleanup(uid)
    _login_state[uid] = {"step": "phone", "ts": time.time()}
    await msg.reply(
        "👤 **Telegram User Login**\n\n"
        "ज्या Telegram account ने group वाचायचा आहे त्याचा **phone number** country code सह पाठव.\n"
        "उदा. `+919876543210`\n\n"
        "रद्द करायचं असेल तर /usercancel")

async def _login_finish(msg, uid):
    st = _login_state.get(uid) or {}
    c = st.get("client")
    sess = await c.export_session_string()
    await _login_cleanup(uid)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, _save_user_session, sess)
    await _start_user(sess)
    await msg.reply(
        f"✅ **User login झाला:** {_clean(_user_status['me'])}\n\n"
        "Session database मध्ये save झाला. आता सगळे groups नव्याने scan होत आहेत — "
        "website च्या खाली status bar मध्ये progress दिसेल.\n\n"
        "⚠ तुझे OTP/password चे messages मी chat मधून delete केले आहेत (नाही झाले असतील तर स्वतः delete कर).")
    asyncio.create_task(_reindex_all())

async def _login_step(msg):
    from pyrogram.errors import (PhoneCodeInvalid, PhoneCodeExpired, SessionPasswordNeeded,
                                 PasswordHashInvalid, PhoneNumberInvalid, FloodWait as _FW)
    uid = msg.from_user.id
    st = _login_state.get(uid)
    if not st:
        return
    if time.time() - st["ts"] > LOGIN_TTL:
        await _login_cleanup(uid)
        await msg.reply("⏰ Login वेळ संपला. परत /userlogin पाठव.")
        return
    st["ts"] = time.time()
    text = (msg.text or "").strip()
    try:
        if st["step"] == "phone":
            raw = re.sub(r"[^\d+]", "", text)
            d = _digits(raw)
            note = ""
            if not raw.startswith("+"):
                if len(d) == 10:
                    raw, note = "+91" + d, " (+91 धरला)"
                else:
                    raw = "+" + d
            if len(_digits(raw)) < 8:
                await msg.reply("❌ Number बरोबर नाही. country code सह पाठव, उदा. `+919876543210`")
                return
            c = Client(name=f"login{uid}", api_id=API_ID, api_hash=API_HASH,
                       device_model=os.environ.get("TG_DEVICE_MODEL", "Desktop"), system_version=os.environ.get("TG_SYSTEM_VERSION", "Windows 11 x64"), app_version=os.environ.get("TG_APP_VERSION", "7.3.1 x64"), lang_code="en", in_memory=True)
            await c.connect()
            try:
                sent = await c.send_code(raw)
            except Exception:
                await c.disconnect()
                raise
            st.update(client=c, phone=raw, hash=sent.phone_code_hash, step="code", tries=0)
            await msg.reply(
                f"📨 Code पाठवला{note}. Telegram app मध्ये **Telegram** नावाच्या chat मध्ये बघ.\n\n"
                "Code असा पाठव **मध्ये dash टाकून**, उदा. `1-3-2-2-2` "
                "(dash/space/dot चालेल — मी फक्त आकडे घेतो).\n"
                "सरळ आकडे पाठवले तर Telegram code रद्द करू शकतो.\n\n/usercancel = रद्द")
            return

        if st["step"] == "code":
            code = _digits(text)
            try:
                await msg.delete()
            except Exception:
                pass
            if not 5 <= len(code) <= 6:
                await msg.reply("❌ Code 5 आकडी हवा (उदा. `1-3-2-2-2`). परत पाठव.")
                return
            try:
                await st["client"].sign_in(st["phone"], st["hash"], code)
            except SessionPasswordNeeded:
                st["step"] = "pwd"
                st["tries"] = 0
                await msg.reply("🔐 या account ला **2-step verification (2FA)** आहे.\n"
                                "तुझा 2FA **password** पाठव (मी तो message लगेच delete करेन).")
                return
            except PhoneCodeInvalid:
                st["tries"] += 1
                if st["tries"] >= 3:
                    await _login_cleanup(uid)
                    await msg.reply("❌ 3 वेळा चुकीचा code. परत /userlogin पाठव.")
                else:
                    await msg.reply(f"❌ चुकीचा code ({st['tries']}/3). परत पाठव, उदा. `1-3-2-2-2`")
                return
            except PhoneCodeExpired:
                await _login_cleanup(uid)
                await msg.reply("⏰ Code expire झाला. परत /userlogin पाठव.")
                return
            await _login_finish(msg, uid)
            return

        if st["step"] == "pwd":
            try:
                await msg.delete()
            except Exception:
                pass
            try:
                await st["client"].check_password(text)
            except PasswordHashInvalid:
                st["tries"] += 1
                if st["tries"] >= 3:
                    await _login_cleanup(uid)
                    await msg.reply("❌ 3 वेळा चुकीचा password. परत /userlogin पाठव.")
                else:
                    await msg.reply(f"❌ चुकीचा password ({st['tries']}/3). परत पाठव.")
                return
            await _login_finish(msg, uid)
            return
    except PhoneNumberInvalid:
        await _login_cleanup(uid)
        await msg.reply("❌ Phone number invalid आहे. परत /userlogin पाठव.")
    except _FW as e:
        await _login_cleanup(uid)
        await msg.reply(f"⏳ Telegram ने थांबवलं: {int(getattr(e, 'value', 60))} सेकंद थांब आणि परत try कर.")
    except Exception as e:
        await _login_cleanup(uid)
        print(f"[login] {type(e).__name__}: {e}", flush=True)
        await msg.reply(f"❌ Login failed: `{_clean(type(e).__name__)}` — {_clean(e, 150)}\nपरत /userlogin पाठव.")

# ── Indexer ──────────────────────────────────────────────────────────────
# Design (bots can't read history or list topics, and Telegram flood-limits
# GetMessages):
#   1. The index (topics + file name/size/msg_id) lives in SQLite and is
#      mirrored to MongoDB (MONGO_URI) so it survives restarts.
#   2. On startup (and when a group is added): restore snapshot -> scan ONLY
#      ids newer than the saved cursor of each group.
#   3. New files/topics are indexed live from incoming group updates
#      (no API calls at all).
#   4. SAFETY NET: every <poll interval> seconds (default 60, editable from the
#      browser) a tiny GetMessages call per group probes the next 100 ids after
#      the cursor — catches anything the live updates missed. No spam messages.
#   5. The browser polls /api/status and reloads the folder when the group's
#      version counter changes.
_index_status = {"status": "idle", "progress": "", "last_run": 0}
_scan_epoch = 0              # bumped when the reading client changes (user login) -> running scans restart
_scanning = set()            # gids currently doing a full catch-up scan
_scan_progress = {}          # gid -> {"done": last scanned msg id, "total": newest msg id}
_scan_lock = None            # asyncio.Lock (created on the TG loop): only ONE group scans at a time
_queued = set()              # gids waiting for their turn
_snapshot_dirty = False
_dbg = {"topic_create": 0, "empty": 0, "other_service": 0, "no_media": 0,
        "media_not_document": 0, "doc_unknown_topic": 0, "doc_indexed": 0, "doc_dup": 0}
_reply_samples = []          # first indexed documents + how their topic was resolved (see /api/diag)
_dbg_samples = []            # a few examples of documents that were skipped

def meta_get(key, default=0):
    row = db_one("SELECT value FROM meta WHERE key=?", (key,))
    try:
        return int(row["value"]) if row else default
    except (TypeError, ValueError):
        return default

def meta_set(key, value):
    db_exec("""
        INSERT INTO meta (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
    """, (key, str(value)))

def get_poll_interval():
    return max(MIN_POLL, min(MAX_POLL, meta_get("poll_interval", POLL_DEFAULT)))

def _changed(gid):
    global _snapshot_dirty
    _snapshot_dirty = True
    _group_ver[gid] = _group_ver.get(gid, 0) + 1
    _last_new[gid] = time.time()

def _norm_path(title):
    return title.replace("\\", "/").replace("//", "/").strip("/")

def _save_topic(gid, tid, title):
    path = _norm_path(title)
    parts = path.rsplit("/", 1)
    parent = parts[0] if len(parts) > 1 else ""
    depth = path.count("/")
    db_exec("""
        INSERT INTO topics (group_id, topic_id, name, path, parent_path, depth, files_indexed, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?)
        ON CONFLICT(group_id, topic_id) DO UPDATE SET
            name=excluded.name, path=excluded.path,
            parent_path=excluded.parent_path, depth=excluded.depth,
            updated_at=excluded.updated_at
    """, (gid, tid, title, path, parent, depth, time.time()))
    db_exec("UPDATE files SET folder_path=? WHERE group_id=? AND topic_id=?", (path, gid, tid))
    _topics.setdefault(gid, {})[tid] = path
    _changed(gid)
    return path

def _topic_id_of(m):
    rt = getattr(m, "reply_to", None)
    if rt is None:
        return None
    return getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)

def _handle_raw_message(gid, m):
    """Index one raw Telegram message (topic service msg or document).
    Returns True when a NEW file was added to the index."""
    if isinstance(m, tg_raw.types.MessageEmpty):
        _dbg["empty"] += 1
        return False
    if isinstance(m, tg_raw.types.MessageService):
        act = m.action
        if isinstance(act, tg_raw.types.MessageActionTopicCreate):
            _dbg["topic_create"] += 1
            _save_topic(gid, m.id, act.title)
            if not _forum.get(gid, True):          # a TopicCreate message exists only in forums
                _forum[gid] = True
                db_exec("UPDATE groups SET is_forum=1 WHERE group_id=?", (gid,))
        elif isinstance(act, tg_raw.types.MessageActionTopicEdit):
            new_title = getattr(act, "title", None)
            tid = _topic_id_of(m)
            if new_title and tid:
                _save_topic(gid, tid, new_title)
        else:
            _dbg["other_service"] += 1
        return False

    media = getattr(m, "media", None)
    if media is None:
        _dbg["no_media"] += 1
        return False
    size, mime, filename = 0, "", f"file_{m.id}"
    if isinstance(media, tg_raw.types.MessageMediaDocument):
        doc = media.document
        if doc is None or not hasattr(doc, "attributes"):
            _dbg["media_not_document"] += 1
            return False
        size = getattr(doc, "size", 0) or 0
        mime = getattr(doc, "mime_type", "") or ""
        filename += (mimetypes.guess_extension(mime) or "")
        for attr in doc.attributes:
            if isinstance(attr, tg_raw.types.DocumentAttributeFilename):
                filename = attr.file_name
                break
    elif isinstance(media, tg_raw.types.MessageMediaPhoto) and getattr(media, "photo", None) is not None \
            and hasattr(media.photo, "sizes"):
        best = 0
        for sz in media.photo.sizes:
            if hasattr(sz, "sizes") and sz.sizes:
                best = max(best, max(sz.sizes))
            elif isinstance(getattr(sz, "size", None), int):
                best = max(best, sz.size)
        size, mime, filename = best, "image/jpeg", f"photo_{m.id}.jpg"
    else:
        _dbg["media_not_document"] += 1
        return False
    topics = _topics.setdefault(gid, {})
    forum = _is_forum(gid) or _has_topics(gid)
    if forum:
        tid = _topic_id_of(m)
        if not tid or tid == 1:                # no reply header / General topic (id 1)
            tid = 0
        elif tid not in topics:
            # Topic-create message was not seen (older than the scan, deleted, ...).
            # Do NOT dump the file into General: keep its REAL topic id with a placeholder
            # name. A later TopicCreate/TopicEdit renames it and _save_topic() re-points
            # every file of that topic_id to the new folder path automatically.
            _dbg["doc_unknown_topic"] += 1
            if len(_dbg_samples) < 5:
                _dbg_samples.append({"msg_id": m.id, "topic": tid, "reply_to": repr(getattr(m, "reply_to", None))[:300]})
            _save_topic(gid, tid, f"Topic {tid}")
    else:
        tid = 0                                # channel / normal group: everything in ONE folder
    if len(_reply_samples) < 8 or (forum and tid == 0 and len(_reply_samples) < 16):
        _reply_samples.append({"msg_id": m.id, "forum": forum, "topic_id": tid,
                               "reply_to": repr(getattr(m, "reply_to", None))[:250]})
    if tid == 0 and 0 not in topics:
        _save_topic(gid, 0, "General" if forum else "All files")
    n = db_exec("""
        INSERT OR IGNORE INTO files
            (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (gid, m.id, tid, topics[tid], filename, size, mime))
    if not n:
        _dbg["doc_dup"] += 1
        return False
    _dbg["doc_indexed"] += 1
    db_exec("UPDATE topics SET msg_count=(SELECT COUNT(*) FROM files WHERE group_id=? AND topic_id=?) "
            "WHERE group_id=? AND topic_id=?", (gid, tid, gid, tid))
    _changed(gid)
    return True

async def _on_raw_update(client, update, users, chats):
    """Live indexing: new group messages arrive as updates — zero API calls."""
    try:
        if isinstance(update, tg_raw.types.UpdateDeleteChannelMessages):
            gid = _chan_to_gid.get(update.channel_id)
            if gid is not None and update.messages:
                tids = set()
                for mid in update.messages:
                    r = db_one("SELECT topic_id FROM files WHERE group_id=? AND msg_id=?", (gid, mid))
                    if r:
                        tids.add(r["topic_id"])
                        db_exec("DELETE FROM files WHERE group_id=? AND msg_id=?", (gid, mid))
                if tids:
                    _recount(gid, tids)
                    _changed(gid)
            return
        if not isinstance(update, tg_raw.types.UpdateNewChannelMessage):
            return
        m = update.message
        peer = getattr(m, "peer_id", None)
        gid = _chan_to_gid.get(getattr(peer, "channel_id", None))
        if gid is None:
            return
        _handle_raw_message(gid, m)
        if gid not in _scanning and m.id == meta_get(f"cursor_{gid}", 0) + 1:
            meta_set(f"cursor_{gid}", m.id)
    except Exception as e:
        print(f"[live] {e}", flush=True)

# ── Persistence (MongoDB snapshot) ───────────────────────────────────────
def _mongo_coll():
    return _get_mongo_db()["index_snapshot"]

CHUNK = 20000

def snapshot_save():
    if not MONGO_URI:
        return
    coll = _mongo_coll()
    topics = [{k: r[k] for k in ("group_id", "topic_id", "name", "path", "parent_path",
                                 "depth", "msg_count", "updated_at")}
              for r in db_many("SELECT * FROM topics")]
    groups = [{"group_id": r["group_id"], "title": r["title"], "source": r["source"]}
              for r in list_groups()]
    for g in groups:
        g["is_forum"] = 1 if _is_forum(g["group_id"]) else 0
    cursors = {str(g["group_id"]): meta_get(f"cursor_{g['group_id']}", 0) for g in groups}
    rows = [[r["group_id"], r["msg_id"], r["topic_id"], r["folder_path"], r["filename"],
             r["size"], r["mime_type"]]
            for r in db_many("SELECT group_id, msg_id, topic_id, folder_path, filename, size, mime_type FROM files")]
    n = 0
    for i in range(0, len(rows), CHUNK):
        coll.replace_one({"_id": f"files_{n}"},
                         {"_id": f"files_{n}", "rows": rows[i:i + CHUNK]}, upsert=True)
        n += 1
        time.sleep(0.5)          # don't hog the CPU / GIL while the bot is answering
    coll.delete_many({"_id": {"$in": [f"files_{k}" for k in range(n, n + 50)]}})
    coll.replace_one({"_id": "meta"},
                     {"_id": "meta", "cursors": cursors, "groups": groups, "topics": topics,
                      "nchunks": n, "saved_at": time.time()},
                     upsert=True)
    print(f"[snapshot] saved {len(groups)} groups, {len(topics)} topics, {len(rows)} files", flush=True)

def snapshot_load():
    """Restore groups + index into an empty SQLite after a restart.
    Also understands the old single-group snapshot format."""
    if not MONGO_URI:
        print("[snapshot] MONGO_URI not set — index/groups will NOT survive restarts", flush=True)
        return
    coll = _mongo_coll()
    meta = coll.find_one({"_id": "meta"})
    if not meta:
        print("[snapshot] no snapshot yet", flush=True)
        return
    for g in meta.get("groups", []):
        db_exec("INSERT OR IGNORE INTO groups (group_id, title, source, added_at, is_forum) VALUES (?, ?, ?, ?, ?)",
                (g["group_id"], g.get("title", ""), g.get("source", "ui"), time.time(), g.get("is_forum", 1)))
    refresh_chan_map()
    if db_one("SELECT COUNT(*) AS c FROM topics")["c"] > 0:
        return
    old = LEGACY_GID            # v1 snapshots have no group ids
    with _db_lock:
        conn = get_db()
        conn.executemany("""
            INSERT OR REPLACE INTO topics
              (group_id, topic_id, name, path, parent_path, depth, msg_count, files_indexed, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
        """, [(t.get("group_id", old), t["topic_id"], t["name"], t["path"], t["parent_path"],
               t["depth"], t["msg_count"], t["updated_at"]) for t in meta["topics"]])
        for i in range(meta.get("nchunks", 0)):
            doc = coll.find_one({"_id": f"files_{i}"})
            if doc:
                rows = [r if len(r) == 7 else [old] + list(r) for r in doc["rows"]]
                conn.executemany("""
                    INSERT OR IGNORE INTO files
                      (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, rows)
        conn.commit()
        conn.close()
    cursors = meta.get("cursors") or {str(old): meta.get("cursor", 0)}
    for g, c in cursors.items():
        meta_set(f"cursor_{g}", c)
    print(f"[snapshot] restored {len(meta['topics'])} topics, cursors={cursors}", flush=True)

def run_snapshotter():
    """Saves the snapshot at most every 2 minutes, only when something changed."""
    global _snapshot_dirty
    _low_priority()
    while True:
        time.sleep(300)
        if _snapshot_dirty and MONGO_URI:
            _snapshot_dirty = False
            try:
                snapshot_save()
            except Exception as e:
                _snapshot_dirty = True
                print(f"[snapshot] save failed: {e}", flush=True)

# ── Catch-up scan + periodic check ───────────────────────────────────────
async def _invoke_safe(req, cl=None):
    """invoke() that waits out FloodWait instead of failing.
    `cl` pins the client: access hashes are PER ACCOUNT, so a scan must use the same
    client for resolving the channel and for every GetMessages call."""
    cl = cl or _rd()
    while True:
        try:
            return await cl.invoke(req)
        except FloodWait as e:
            wait = int(getattr(e, "value", 30)) + 2
            _index_status["status"] = f"scanning (flood wait {wait}s)"
            print(f"[index] FloodWait {wait}s", flush=True)
            await asyncio.sleep(wait)

async def _input_channel(gid, cl=None):
    cl = cl or _rd()
    try:
        peer = await cl.resolve_peer(gid)
    except Exception:
        if cl is not _tg_user:
            raise
        await _warm()
        peer = await cl.resolve_peer(gid)
    return tg_raw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)

async def _latest_msg_id(gid, cl=None):
    """User account: read the newest id from history. Bot: post a temp message to learn it
    (bots can't read history). Only used for the startup / new-group / re-index scan."""
    cl = cl or _rd()
    if cl is _tg_user and _tg_user is not None:
        await _warm()
        async for hm in cl.get_chat_history(gid, limit=1):
            return hm.id
        return 0
    m = await cl.send_message(gid, "⏳ indexing…", disable_notification=True)
    mid = m.id
    try:
        await cl.delete_messages(gid, mid)
    except Exception:
        pass
    return mid

SCAN_PAUSE = float(os.environ.get("SCAN_PAUSE", "1.5"))

def _index_batch(gid, messages, cursor):
    """Runs in a worker thread at low priority: index one GetMessages batch, then move the cursor."""
    _low_priority()
    n = 0
    for m in messages:
        if _handle_raw_message(gid, m):
            n += 1
    meta_set(f"cursor_{gid}", cursor)
    return n

async def _refresh_group_meta(gid):
    """Read title + 'has topics' from Telegram. Retried by the poller until it works
    (e.g. the bot was made admin AFTER the server started)."""
    if gid in _meta_ok:
        return
    nxt = _meta_retry.get(gid)
    if nxt and time.time() < nxt[0]:                       # failed a moment ago: do not ask Telegram again yet
        raise nxt[1]
    try:
        chat = await _get_chat(gid)
    except Exception as e:
        _meta_retry[gid] = (time.time() + 90, e)
        raise
    _meta_retry.pop(gid, None)
    forum = bool(getattr(chat, "is_forum", False)) or _has_topics(gid)
    db_exec("UPDATE groups SET title=?, is_forum=? WHERE group_id=?",
            (getattr(chat, "title", "") or "", 1 if forum else 0, gid))
    _forum[gid] = forum
    _meta_ok.add(gid)

async def _scan_group(gid):
    global _snapshot_dirty
    _scanning.add(gid)
    cl, ep = _rd(), _scan_epoch          # pin client for the whole scan
    try:
        await _refresh_group_meta(gid)
        ch = await _input_channel(gid, cl)
        start = meta_get(f"cursor_{gid}", 0) + 1
        latest = await _latest_msg_id(gid, cl)
        # bot client: `latest` is its own temp "indexing" message (not a real file) -> start == latest means nothing new
        # user client: `latest` is a real message, so start == latest still has ONE unscanned message
        if start > latest or (start == latest and cl is not _tg_user):
            print(f"[index] {gid}: up to date, nothing to scan", flush=True)
            return
        BATCH = 100            # Telegram max ids per GetMessages call
        found = 0
        _scan_progress[gid] = {"done": start - 1, "total": latest}
        for lo in range(start, latest + 1, BATCH):
            if _scan_epoch != ep:        # reading client changed (user login) -> stop, caller restarts
                print(f"[index] {gid}: scan aborted (client changed)", flush=True)
                return
            hi = min(lo + BATCH, latest + 1)
            _index_status["status"] = f"scanning {lo}/{latest}"
            ids = [tg_raw.types.InputMessageID(id=i) for i in range(lo, hi)]
            r = await _invoke_safe(
                tg_raw.functions.channels.GetMessages(channel=ch, id=ids), cl)
            found += await asyncio.get_running_loop().run_in_executor(None, _index_batch, gid, r.messages, hi - 1)
            _scan_progress[gid] = {"done": hi - 1, "total": latest}
            await asyncio.sleep(SCAN_PAUSE)   # leave CPU for the bot / web; FloodWait is handled by _invoke_safe
        _snapshot_dirty = True
        print(f"[index] {gid}: DEBUG counters={_dbg} samples={_dbg_samples}", flush=True)
        print(f"[index] {gid}: scan done up to msg {latest}: +{found} files, "
              f"{len(_topics.get(gid, {}))} topics", flush=True)
    finally:
        _scanning.discard(gid)
        _scan_progress.pop(gid, None)

def _friendly_err(e):
    n = type(e).__name__
    if n in ("ChannelInvalid", "ChannelPrivate", "PeerIdInvalid", "ChatAdminRequired", "ChatForbidden"):
        return "Bot ला हा group/channel दिसत नाही — bot ला तिथे admin कर (नंतर आपोआप सुरू होईल)"
    return f"{n}: {e}"[:160]

async def _full_index(gid):
    """Queue a catch-up scan. Scans of different groups run strictly one after another
    (same Telegram account = shared flood limit), duplicates are ignored."""
    global _scan_lock
    if gid in _scanning or gid in _queued:
        return
    if _scan_lock is None:
        _scan_lock = asyncio.Lock()
    _queued.add(gid)
    try:
        async with _scan_lock:
            _queued.discard(gid)
            if not db_one("SELECT 1 FROM groups WHERE group_id=?", (gid,)):
                return                      # group was removed while waiting
            _index_status["status"] = "scanning..."
            try:
                await _scan_group(gid)
                _index_status["status"] = "done"
                _index_status["last_run"] = time.time()
                _last_check[gid] = time.time()
                _group_err.pop(gid, None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                _index_status["status"] = f"error: {type(e).__name__}: {e}"
                _group_err[gid] = _friendly_err(e)
                print(f"[index] {gid} Error: {type(e).__name__}: {e}", flush=True)
    finally:
        _queued.discard(gid)

async def _poll_group(gid):
    """Cheap 'anything new?' check: ask Telegram for the 100 message ids after
    our cursor. Existing ones are indexed; empty ones mean nothing new yet."""
    if gid in _scanning or gid in _queued or (_scan_lock is not None and _scan_lock.locked()):
        return 0                         # a scan is running -> it will catch up anyway
    cursor = meta_get(f"cursor_{gid}", 0)
    if cursor <= 0:
        # never scanned (first scan failed / group empty) -> retry the full scan
        # instead of silently doing nothing forever
        await _full_index(gid)
        return 0
    cl = _rd()
    await _refresh_group_meta(gid)
    if cl is _tg_user and _tg_user is not None:
        try:
            latest_id = 0
            async for hm in cl.get_chat_history(gid, limit=1):
                latest_id = hm.id
            if latest_id and latest_id <= cursor:
                _last_check[gid] = time.time()
                _group_err.pop(gid, None)
                return 0
        except Exception:
            pass
    ch = await _input_channel(gid, cl)
    found = 0
    for _ in range(10):               # at most 1000 ids per check
        ids = [tg_raw.types.InputMessageID(id=i) for i in range(cursor + 1, cursor + 101)]
        r = await _invoke_safe(tg_raw.functions.channels.GetMessages(channel=ch, id=ids), cl)
        real = [m for m in r.messages if not isinstance(m, tg_raw.types.MessageEmpty)]
        if not real:
            break
        for m in real:
            if _handle_raw_message(gid, m):
                found += 1
        cursor = max(m.id for m in real)
        meta_set(f"cursor_{gid}", cursor)
    _last_check[gid] = time.time()
    _group_err.pop(gid, None)
    return found

_poll_wakeup = threading.Event()

def run_poller():
    """Every <interval> seconds (editable from the browser) check every group."""
    _tg_ready.wait()
    time.sleep(20)                    # let the startup catch-up scan go first
    next_at = 0.0
    while True:
        forced = _poll_wakeup.wait(timeout=3)
        _poll_wakeup.clear()
        if not forced and time.time() < next_at:
            continue
        next_at = time.time() + get_poll_interval()
        for r in list_groups():
            try:
                asyncio.run_coroutine_threadsafe(
                    asyncio.wait_for(_poll_group(r["group_id"]), 150), _tg_loop).result(timeout=160)
            except Exception as e:
                _group_err[r["group_id"]] = _friendly_err(e)
                print(f"[poll] {r['group_id']}: {type(e).__name__} {e}", flush=True)

async def _fill_titles():
    for r in list_groups():
        try:
            chat = await _get_chat(r["group_id"])
            db_exec("UPDATE groups SET title=?, is_forum=? WHERE group_id=?",
                    (chat.title or r["title"] or "", 1 if (getattr(chat, "is_forum", False) or _has_topics(r["group_id"])) else 0, r["group_id"]))
            _forum[r["group_id"]] = bool(getattr(chat, "is_forum", False)) or _has_topics(r["group_id"])
        except Exception as e:
            print(f"[groups] title for {r['group_id']}: {e}", flush=True)

def run_indexer():
    """Startup only: restore snapshot, catch up on new ids, then rely on live updates + poller."""
    try:
        snapshot_load()
    except Exception as e:
        print(f"[snapshot] load failed: {e}", flush=True)
    for r in db_many("SELECT group_id, topic_id, path FROM topics"):
        _topics.setdefault(r["group_id"], {})[r["topic_id"]] = r["path"]
    _tg_ready.wait()
    try:
        asyncio.run_coroutine_threadsafe(_fill_titles(), _tg_loop).result(timeout=120)
    except Exception as e:
        print(f"[groups] {e}", flush=True)
    for g in list_groups():
        try:
            asyncio.run_coroutine_threadsafe(_full_index(g["group_id"]), _tg_loop)   # queued, runs one by one
        except Exception as e:
            _index_status["status"] = f"error: {e}"
            print(f"[index] Error: {e}", flush=True)

def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ── HTML Templates ────────────────────────────────────────────────────────
LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#161b22"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes"><link rel="manifest" href="/manifest.json">
<link rel="icon" href="/icon-192.png" sizes="192x192" type="image/png"><link rel="icon" href="/icon-512.png" sizes="512x512" type="image/png"><link rel="apple-touch-icon" href="/icon-192.png">
<title>Backup Browser — Login</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:radial-gradient(1200px 600px at 50% -10%,#16314f 0,#0d1117 60%);color:#e6edf3;font-family:system-ui,sans-serif;
  min-height:100vh;display:flex;align-items:center;justify-content:center;padding:16px}
.card{background:#161b22;border:1px solid #30363d;border-radius:14px;box-shadow:0 12px 40px rgba(0,0,0,.45);
  padding:2rem 2.5rem;width:100%;max-width:380px}
.logo{text-align:center;font-size:2.5rem;margin-bottom:.5rem}
.pw{position:relative}.pw input{padding-right:2.8rem!important}
.eye{position:absolute;right:.4rem;top:.35rem;background:none;border:0;color:#8b949e;font-size:1.1rem;cursor:pointer;padding:.3rem}
.btn:disabled{opacity:.6;cursor:wait}
h2{text-align:center;font-size:1.3rem;color:#58a6ff;margin-bottom:1.5rem}
label{font-size:.85rem;color:#8b949e;display:block;margin-bottom:.4rem}
input[type=password],input[type=text]{width:100%;padding:.7rem 1rem;background:#0d1117;
  border:1px solid #30363d;border-radius:8px;color:#e6edf3;font-size:1rem;
  outline:none;margin-bottom:1rem}
input:focus{border-color:#58a6ff}
.btn{width:100%;padding:.75rem;border:none;border-radius:8px;font-size:1rem;
  cursor:pointer;font-weight:600;margin-bottom:.6rem;letter-spacing:.02em}
.btn-pw{background:#238636;color:#fff}
.btn-pw:hover{background:#2ea043}
.btn-tg{background:#1a5276;color:#58a6ff;border:1px solid #1e6091}
.btn-tg:hover{background:#1e6091;color:#fff}
.divider{text-align:center;color:#6e7681;font-size:.85rem;margin:.6rem 0}
.err{background:#3d1a1a;border:1px solid #7d2d2d;color:#f87171;
  padding:.7rem 1rem;border-radius:8px;margin-bottom:1rem;font-size:.9rem}
.blocked{background:#2d1f00;border:1px solid #7d5a00;color:#fbbf24;
  padding:.7rem 1rem;border-radius:8px;font-size:.9rem;text-align:center}
</style>
</head>
<body>
<div class="card">
  <div class="logo">📦</div>
  <h2>Backup Browser</h2>
  {% if blocked %}
  <div class="blocked">
    ⛔ Too many wrong attempts. Blocked for 24 hours.<br><br>
    {% if client_ip %}
    <small>Your IP: <code>{{ client_ip }}</code><br>
    Send <code>/unblock {{ client_ip }}</code> to the bot.</small>
    {% endif %}
  </div>
  {% if auth_bot_name %}
  <div style="margin-top:1rem">
    <div class="divider">— or login via Telegram to unblock —</div>
    <a href="/bot_login" style="text-decoration:none">
      <button class="btn btn-tg">🤖 Login via Telegram Bot</button>
    </a>
  </div>
  {% endif %}
  {% else %}
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
    <form method="POST" action="/login" onsubmit="var b=this.querySelector('.btn');b.disabled=true;b.textContent='⏳ Checking…'">
      <label for="pw">Password</label>
      <div class="pw">
        <input id="pw" type="password" name="password" placeholder="Enter password" autocomplete="current-password" autofocus required>
        <button type="button" class="eye" title="Show / hide" onclick="var i=document.getElementById('pw');i.type=i.type==='password'?'text':'password'">👁</button>
      </div>
      <button class="btn btn-pw" type="submit">🔑 Login</button>
    </form>
    {% if auth_bot_name %}
    <div class="divider">— or —</div>
    <a href="/bot_login" style="text-decoration:none">
      <button class="btn btn-tg">🤖 Login via Telegram Bot</button>
    </a>
    {% endif %}
  {% endif %}
</div>
<script>if('serviceWorker' in navigator)navigator.serviceWorker.register('/sw.js',{scope:'/'}).catch(()=>{});</script>
</body>
</html>"""

BOT_LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Telegram Login</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#0d1117;color:#e6edf3;font-family:system-ui,sans-serif;
  min-height:100vh;display:flex;align-items:center;justify-content:center}
.card{background:#161b22;border:1px solid #30363d;border-radius:12px;
  padding:2rem 2.5rem;width:100%;max-width:380px;text-align:center}
h2{color:#58a6ff;margin-bottom:.75rem;font-size:1.2rem}
p{color:#8b949e;font-size:.9rem;line-height:1.6}
.btn{display:inline-block;background:#0088cc;color:#fff;padding:.75rem 1.5rem;
  border-radius:8px;text-decoration:none;font-weight:600;margin:1.2rem 0;font-size:1rem}
.btn:hover{background:#0099dd}
.spin{display:inline-block;animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.status{color:#6e7681;font-size:.85rem;margin-top:.5rem}
.success{color:#3fb950;font-size:1rem;font-weight:600}
</style>
<script>
const TOKEN = "{{ token }}";
let tries = 0;
function poll() {
  fetch('/check_token?t=' + TOKEN, {credentials: 'same-origin'})
    .then(r => r.json())
    .then(d => {
      if (d.ok) {
        document.getElementById('status').innerHTML = '<span class="success">✅ Authenticated! Redirecting...</span>';
        setTimeout(() => window.location.href = '/', 600);
      } else if (tries++ < 100) {
        setTimeout(poll, 3000);
      } else {
        document.getElementById('status').textContent = '⏰ Timed out. Please go back and try again.';
      }
    }).catch(() => { if (tries++ < 100) setTimeout(poll, 5000); });
}
window.onload = () => setTimeout(poll, 2000);
</script>
</head>
<body>
<div class="card">
  <div style="font-size:2.5rem;margin-bottom:.5rem">🤖</div>
  <h2>Login via Telegram</h2>
  <p>Click the button below and press <b>Start</b> in Telegram.<br>
  Then come back to this tab — it logs in automatically.</p>
  <a class="btn" href="{{ bot_url }}" target="_blank">Open @{{ auth_bot_name }}</a>
  <p id="status"><span class="spin">⏳</span> Waiting for Telegram authentication…</p>
  <p style="margin-top:1rem;font-size:.8rem;color:#484f58">
    This page auto-redirects once you confirm in Telegram.
  </p>
</div>
</body>
</html>"""


@app.route("/")
@require_auth
def index():
    return redirect(url_for("browse", path=""))

@app.route("/healthz")
def healthz():
    return Response("ok", mimetype="text/plain")

@app.route("/favicon.ico")
def favicon():
    return Response(status=204)

_ST_ICON_SVG = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="110" fill="#161b22"/>
<path d="M96 156a32 32 0 0 1 32-32h96l40 40h152a32 32 0 0 1 32 32v188a32 32 0 0 1-32 32H128a32 32 0 0 1-32-32z" fill="#f0b93a"/>
<path d="M96 220h320v164a32 32 0 0 1-32 32H128a32 32 0 0 1-32-32z" fill="#fcd462"/>
</svg>'''

@app.route("/icon.svg")
def st_icon():
    return Response(_ST_ICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


def _make_apk_png(size=192, bg=(36, 129, 204), fg=(255, 255, 255)):
    """Ultra-fast (< 5ms) pure-Python RGBA PNG generator for 192x192 & 512x512 WebAPK icons."""
    import zlib, struct
    w = h = int(size)
    bg_px = bytes((bg[0], bg[1], bg[2], 255))
    fg_px = bytes((fg[0], fg[1], fg[2], 255))
    # Build solid background row & center square/diamond emblem using fast byte repetition
    full_bg_row = b"\x00" + bg_px * w
    rows = []
    m0, m1 = int(h * 0.26), int(h * 0.74)
    cx = w // 2
    half_span = int(w * 0.24)
    for y in range(h):
        if m0 <= y < m1:
            # Draw a clean white play/telegram arrow triangle in the center
            rel = abs(y - (h // 2)) / float(max(1, (m1 - m0) // 2))
            x_start = int(w * 0.32)
            x_end = max(x_start + 2, int(w * 0.72 - rel * (w * 0.36)))
            left = x_start
            mid = x_end - x_start
            right = w - x_end
            rows.append(b"\x00" + bg_px * left + fg_px * mid + bg_px * right)
        else:
            rows.append(full_bg_row)
    raw = b"".join(rows)
    def _chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 1)) + _chunk(b"IEND", b"")

_PNG_CACHE = {}
def _get_apk_png(size, bg=(36, 129, 204)):
    k = (size, bg)
    if k not in _PNG_CACHE:
        _PNG_CACHE[k] = _make_apk_png(size, bg=bg)
    return _PNG_CACHE[k]

@app.route("/icon-192.png")
def st_icon_192():
    body = _get_apk_png(192, bg=(22, 27, 34))
    return Response(body, mimetype="image/png", headers={"Content-Length": str(len(body)), "Cache-Control": "public, max-age=86400"})

@app.route("/icon-512.png")
def st_icon_512():
    body = _get_apk_png(512, bg=(22, 27, 34))
    return Response(body, mimetype="image/png", headers={"Content-Length": str(len(body)), "Cache-Control": "public, max-age=86400"})

@app.route("/icon-maskable-192.png")
def st_icon_maskable_192():
    body = _get_apk_png(192, bg=(30, 41, 59))
    return Response(body, mimetype="image/png", headers={"Content-Length": str(len(body)), "Cache-Control": "public, max-age=86400"})

@app.route("/icon-maskable-512.png")
def st_icon_maskable_512():
    body = _get_apk_png(512, bg=(30, 41, 59))
    return Response(body, mimetype="image/png", headers={"Content-Length": str(len(body)), "Cache-Control": "public, max-age=86400"})

@app.route("/manifest.json")
def st_manifest():
    import json as _json
    m = {
        "id": "/browse/",
        "name": "Telegram Backup Explorer",
        "short_name": "TG Storage",
        "description": "Browse & Stream Telegram Backup Groups",
        "lang": "en",
        "dir": "ltr",
        "start_url": "/browse/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "orientation": "portrait",
        "prefer_related_applications": False,
        "background_color": "#191919",
        "theme_color": "#202020",
        "categories": ["utilities", "productivity"],
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}
        ]
    }
    body = _json.dumps(m).encode("utf-8")
    return Response(body, mimetype="application/manifest+json", headers={"Content-Length": str(len(body)), "Cache-Control": "public, max-age=300"})

_ST_SW_JS = """const CACHE_NAME = 'tgstorage-pwa-v6';
const SHELL_ASSETS = ['/manifest.json', '/manifest.json?v=5', '/icon-192.png', '/icon-512.png', '/icon-maskable-192.png', '/icon-maskable-512.png', '/icon.svg'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE_NAME).then(c => c.addAll(SHELL_ASSETS)).catch(() => {}));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil((
    caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))))
  ).then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  if (SHELL_ASSETS.includes(url.pathname) || SHELL_ASSETS.includes(url.pathname + url.search)) {
    e.respondWith(caches.match(e.request).then(r => r || fetch(e.request)));
    return;
  }
  if (url.pathname.startsWith('/api/list') || url.pathname.startsWith('/api/groups') || url.pathname.startsWith('/api/recent')) {
    e.respondWith(caches.open(CACHE_NAME).then(async c => {
      try {
        const res = await fetch(e.request);
        if (res && res.ok) c.put(e.request, res.clone());
        return res;
      } catch (err) {
        const cached = await c.match(e.request);
        if (cached) return cached;
        throw err;
      }
    }));
    return;
  }
  if (e.request.mode === 'navigate') {
    e.respondWith(caches.open(CACHE_NAME).then(async c => {
      try {
        const res = await fetch(e.request);
        if (res && res.ok) c.put('/browse/__shell__', res.clone());
        return res;
      } catch (err) {
        const shell = await c.match('/browse/__shell__');
        if (shell) return shell;
        return new Response('Offline - check connection', {status: 200, headers: {'Content-Type': 'text/plain'}});
      }
    }));
  }
});
"""

@app.route("/sw.js")
def st_sw():
    body = _ST_SW_JS.encode("utf-8")
    return Response(body, mimetype="application/javascript", headers={"Content-Length": str(len(body)), "Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


EXPLORER_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#191919"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes"><link rel="manifest" href="/manifest.json?v=5"><link rel="icon" href="/icon-192.png" sizes="192x192" type="image/png"><link rel="icon" href="/icon-512.png" sizes="512x512" type="image/png"><link rel="apple-touch-icon" href="/icon-192.png">
<title>Backup Explorer</title>
<style>
:root{--bg:#f3f3f3;--content:#fff;--text:#1b1b1b;--muted:#6b6b6b;--line:#e1e1e1;--hover:#eaf3fb;--sel:#cce8ff;--selb:#99d1ff;--menu:#fff;--shadow:0 8px 24px rgba(0,0,0,.18);--acc:#0067c0}
@media(prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#202020;--content:#191919;--text:#f1f1f1;--muted:#a0a0a0;--line:#333;--hover:#2a2d31;--sel:#0b3a5e;--selb:#1a6aa8;--menu:#2b2b2b;--shadow:0 8px 24px rgba(0,0,0,.6)}}
:root[data-theme=dark]{--bg:#202020;--content:#191919;--text:#f1f1f1;--muted:#a0a0a0;--line:#333;--hover:#2a2d31;--sel:#0b3a5e;--selb:#1a6aa8;--menu:#2b2b2b;--shadow:0 8px 24px rgba(0,0,0,.6)}
*{box-sizing:border-box;margin:0}
html,body{height:100%}
:focus-visible{outline:2px solid var(--acc);outline-offset:1px}
.ib,.cb,.it,.tn,.mi,.chip{transition:background .12s,opacity .12s}
body{font:14px/1.35 "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;background:var(--bg);color:var(--text);overflow:hidden}
#app{display:flex;flex-direction:column;height:100vh;height:100dvh}
.bar{display:flex;align-items:center;gap:4px;padding:6px 10px;background:var(--bg)}
.ib,.cb{background:none;border:0;color:inherit;border-radius:6px;cursor:pointer;font:inherit}
.ib{width:32px;height:32px;font-size:16px;flex:none}
.ib:hover,.cb:hover:not(:disabled){background:rgba(127,127,127,.18)}
.ib.on{background:rgba(127,127,127,.28)}
.cb{display:flex;align-items:center;gap:6px;padding:6px 10px;height:34px;white-space:nowrap}
.cb:disabled{opacity:.38;cursor:default}
.addr{flex:1;min-width:0;display:flex;align-items:center;height:34px;padding:0 6px;background:var(--content);border:1px solid var(--line);border-radius:6px;overflow-x:auto;white-space:nowrap;scrollbar-width:none}
.addr a{padding:3px 6px;border-radius:4px;cursor:pointer}
.addr a:hover{background:var(--hover)}
.addr .sep{color:var(--muted)}
#grp{max-width:180px;height:34px;padding:0 6px;border:1px solid var(--line);border-radius:6px;background:var(--content);color:inherit;font:inherit;flex:none}
#q{width:260px;height:34px;padding:0 10px;border:1px solid var(--line);border-radius:6px;background:var(--content);color:inherit;font:inherit}
.cmd{border-bottom:1px solid var(--line);overflow-x:auto;scrollbar-width:none}
.vsep{width:1px;height:20px;background:var(--line);margin:0 4px;flex:none}
.sp{flex:1}
.main{flex:1;display:flex;min-height:0;background:var(--content)}
#nav{width:240px;overflow:auto;padding:6px;border-right:1px solid var(--line);background:var(--content);flex:none}
.tn{display:flex;align-items:center;gap:2px;padding:4px 4px 4px calc(4px + var(--d,0) * 14px);border-radius:6px;cursor:pointer;white-space:nowrap}
.tn:hover{background:var(--hover)}
.tn.cur{background:var(--sel)}
.ar{width:18px;text-align:center;color:var(--muted);font-size:11px;flex:none}
.tl{overflow:hidden;text-overflow:ellipsis}
.tc[hidden]{display:none}
#content{flex:1;overflow:auto;padding:8px;outline:0}
#content.icons{display:flex;flex-wrap:wrap;align-content:flex-start;gap:4px}
.it{user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;border:1px solid transparent;cursor:default}
.it:hover{background:var(--hover)}
.it.sel{background:var(--sel);border-color:var(--selb)}
.it.cut{opacity:.45}
.icons .it{width:112px;padding:8px 4px 6px;text-align:center;border-radius:6px}
.icons .ic{width:64px;height:64px;margin:0 auto 4px}
.icons .nm{display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word;font-size:13px}
.icons .sz,.icons .ty,.icons .hd{display:none}
.nm small{display:block;color:var(--muted);font-size:11px;overflow:hidden;text-overflow:ellipsis}
.ic svg{width:100%;height:100%;display:block}
.details .hd,.details .it{display:grid;grid-template-columns:28px 1fr 110px 120px;align-items:center;gap:8px;padding:4px 8px;border-radius:4px}
.details .hd{position:sticky;top:-8px;background:var(--content);border-bottom:1px solid var(--line);color:var(--muted);z-index:2;margin:-8px -8px 4px;padding:8px 16px;border-radius:0}
.hd div{cursor:pointer}
.details .ic{width:22px;height:22px}
.details .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.details .sz,.details .ty{color:var(--muted);font-size:13px}
.empty{color:var(--muted);padding:48px 30px;text-align:center;width:100%}
.empty b{display:block;font-size:42px;margin-bottom:6px;font-weight:400}
#content.loading{opacity:.55;transition:opacity .15s}
.chips{display:flex;gap:6px;padding:6px 12px;overflow-x:auto;scrollbar-width:none;background:var(--content);border-bottom:1px solid var(--line)}
.chip{flex:none;padding:3px 12px;border-radius:14px;border:1px solid var(--line);background:none;color:inherit;font:inherit;font-size:13px;cursor:pointer}
.chip:hover{background:var(--hover)}
.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
.selmode .it{position:relative}
.selmode .it::after{content:'';position:absolute;top:6px;left:6px;width:18px;height:18px;border-radius:50%;border:2px solid var(--muted);background:var(--content)}
.selmode .it.sel::after{content:'✓';background:var(--acc);border-color:var(--acc);color:#fff;font-size:12px;line-height:14px;text-align:center}
.selmode.details .it::after{top:50%;transform:translateY(-50%);left:auto;right:8px}
#dx{white-space:pre-line}
#viewer .nv{position:absolute;top:50%;transform:translateY(-50%);width:44px;height:64px;font-size:26px;z-index:2;background:rgba(0,0,0,.35);justify-content:center}
#viewer #vp{left:8px}#viewer #vn{right:8px}
#vc{color:#bbb;font-size:12px;margin-left:8px;white-space:nowrap}
#vbody img{cursor:zoom-in;transition:transform .15s}
#vbody img.z{max-width:none;max-height:none;cursor:zoom-out}
#vbody{overflow:auto}
.skel{height:14px;border-radius:4px;background:linear-gradient(90deg,var(--line),var(--hover),var(--line));background-size:200% 100%;animation:sk 1.2s infinite}
@keyframes sk{to{background-position:-200% 0}}
#preview{width:340px;border-left:1px solid var(--line);padding:10px;overflow:auto;flex:none}
#preview[hidden]{display:none}
#preview video,#preview img,#preview iframe,#preview audio{width:100%;border:0;border-radius:6px}
#preview video,#preview iframe{max-height:60vh;background:#000}
#preview iframe{height:60vh;background:#fff}
.pvi{margin-top:10px;font-size:13px;color:var(--muted);word-break:break-word}
.pvi b{color:var(--text);display:block;margin-bottom:2px}
.status{display:flex;align-items:center;gap:14px;padding:3px 12px;background:var(--content);border-top:1px solid var(--line);color:var(--muted);font-size:12px;height:30px;white-space:nowrap}
.status .ib{width:26px;height:24px;font-size:14px}
#menu{position:fixed;z-index:60;min-width:210px;background:var(--menu);border:1px solid var(--line);border-radius:8px;padding:4px;box-shadow:var(--shadow)}
#menu[hidden]{display:none}
.mi{padding:7px 12px;border-radius:5px;cursor:pointer;white-space:nowrap}
.mi:hover{background:var(--hover)}
.mi.dis{opacity:.4;pointer-events:none}
.mi.b{font-weight:600}
.ms{height:1px;background:var(--line);margin:4px 2px}
dialog{margin:auto;border:1px solid var(--line);border-radius:10px;background:var(--menu);color:var(--text);padding:18px;width:min(92vw,420px);box-shadow:var(--shadow)}
dialog::backdrop{background:rgba(0,0,0,.35)}
dialog h3{font-size:16px;margin-bottom:8px}
dialog p{color:var(--muted);margin-bottom:10px;font-size:13px;word-break:break-word}
dialog input{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:6px;background:var(--content);color:inherit;font:inherit;margin-bottom:12px}
.btns{display:flex;flex-direction:row-reverse;gap:8px}
.btns button{padding:7px 16px;border-radius:6px;border:1px solid var(--line);background:var(--content);color:inherit;font:inherit;cursor:pointer}
.btns .primary{background:var(--acc);border-color:var(--acc);color:#fff}
.btns .danger{background:#c42b1c;border-color:#c42b1c;color:#fff}
#toast{position:fixed;left:50%;bottom:44px;transform:translateX(-50%);background:#323232;color:#fff;padding:9px 16px;border-radius:8px;font-size:13px;z-index:80;max-width:90vw;box-shadow:var(--shadow)}
#toast[hidden]{display:none}
#toast.err{background:#b3261e}
#viewer{position:fixed;inset:0;z-index:70;background:rgba(0,0,0,.94);display:flex;flex-direction:column;color:#fff}
#viewer[hidden]{display:none}
#viewer .vh{display:flex;align-items:center;gap:8px;padding:8px 12px;background:rgba(0,0,0,.5)}
#vt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
#viewer .cb:hover:not(:disabled){background:rgba(255,255,255,.18)}
#vbody{flex:1;min-height:0;display:flex;align-items:center;justify-content:center;padding:8px}
#vbody video,#vbody img{max-width:100%;max-height:100%;border-radius:6px}
#vbody audio{width:min(92vw,560px)}
#vbody iframe{width:100%;height:100%;border:0;background:#fff;border-radius:6px}
#st-i{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}
#navbtn{display:none}
.btns .primary,.chip.on{background:var(--acc)}
@media(min-width:761px){.cmd{flex-wrap:wrap}}
@media(max-width:760px){
  .cmd .cb{padding:6px 8px}
  #fw,#gadd{display:none}
  .addr{min-width:70px}
  #viewer .nv{width:36px;height:52px}
  #navbtn{display:inline-block}
  #nav{position:fixed;left:0;top:136px;bottom:30px;z-index:40;display:none;box-shadow:var(--shadow);width:270px}
  #nav.open{display:block}
  #q{width:92px;padding:0 6px}
  #grp{max-width:96px}
  .lbl{display:none}
  .cb{padding:6px 9px}
  #preview{display:none!important}
  .icons .it{width:96px}
  .bar:not(.cmd){flex-wrap:wrap}
  .bar #q{flex:1 0 100%;width:100%}
  .details .hd,.details .it{grid-template-columns:28px 1fr 80px}
  .details .ty,.details .hd div:nth-child(4){display:none}
}
</style>
</head>
<body>
<div id="app">
  <div class="bar">
    <button class="ib" id="navbtn" title="Folders">☰</button>
    <button class="ib" id="bk" title="Back">←</button>
    <button class="ib" id="fw" title="Forward">→</button>
    <button class="ib" id="up" title="Up">↑</button>
    <button class="ib" id="rf" title="Check for new files now">⟳</button>
    <select id="grp" title="Group"></select>
    <button class="ib" id="gadd" title="Add group">＋</button>
    <div class="addr" id="addr"></div>
    <button class="ib" id="pwab" title="Install Backup Explorer App (Mobile / PC)">📲</button>
    <button class="ib" id="th" title="Theme: auto / light / dark">🌓</button>
    <button class="ib" id="lo" title="Logout">⏻</button>
    <input id="q" type="search" placeholder="Search files…" autocomplete="off">
  </div>
  <div class="bar cmd">
    <button class="cb" id="c-pcbk" style="background:rgba(36,129,204,.15);color:var(--acc);font-weight:700" title="Open Latest PC Backups folder (Newest First)"><span>💾</span><span class="lbl">PC Backups</span></button>
    <button class="cb" id="c-rec" style="font-weight:600" title="Show Newest Uploaded Files across all folders"><span>🕘</span><span class="lbl">Recent</span></button>
    <span class="vsep"></span>
    <button class="cb" id="c-cut"><span>✂</span><span class="lbl">Cut</span></button>
    <button class="cb" id="c-copy"><span>⧉</span><span class="lbl">Copy</span></button>
    <button class="cb" id="c-paste"><span>📋</span><span class="lbl">Paste</span></button>
    <button class="cb" id="c-ren"><span>✎</span><span class="lbl">Rename</span></button>
    <button class="cb" id="c-tg"><span>📤</span><span class="lbl">Telegram</span></button>
    <button class="cb" id="c-dl"><span>⬇</span><span class="lbl">Download</span></button>
    <button class="cb" id="c-del"><span>🗑</span><span class="lbl">Delete</span></button>
    <span class="vsep"></span>
    <button class="cb" id="c-mach" title="All SSH terminals (files)"><span>🖥</span><span class="lbl">Machines</span></button>
    <button class="cb" id="c-sel"><span>☑</span><span class="lbl">Select</span></button>
    <button class="cb" id="c-sort"><span>⇅</span><span class="lbl">Sort</span></button>
    <button class="cb" id="c-view"><span>▦</span><span class="lbl">View</span></button>
    <button class="cb" id="c-more"><span>⋯</span></button>
    <span class="sp"></span>
    <button class="cb" id="c-prev"><span>◧</span><span class="lbl">Preview</span></button>
  </div>
  <div class="chips" id="chips"></div>
  <div class="main">
    <aside id="nav"><div id="tree"></div></aside>
    <section id="content" class="icons" tabindex="0"></section>
    <aside id="preview" hidden></aside>
  </div>
  <div class="status">
    <span id="st-n"></span>
    <span id="st-s"></span>
    <span class="sp"></span>
    <span id="st-i"></span>
    <button class="ib" id="v-d" title="Details">☰</button>
    <button class="ib" id="v-i" title="Large icons">▦</button>
  </div>
</div>
<div id="viewer" hidden>
  <div class="vh"><span id="vt"></span><span id="vc"></span><span class="sp"></span>
    <button class="cb" id="vdl">⬇ <span class="lbl">Download</span></button>
    <button class="cb" id="vx">✕ <span class="lbl">Close</span></button></div>
  <button class="cb nv" id="vp" title="Previous (←)">‹</button><button class="cb nv" id="vn" title="Next (→)">›</button>
  <div id="vbody"></div>
</div>
<div id="menu" hidden></div>
<div id="toast" hidden></div>
<dialog id="dlg">
  <form method="dialog">
    <h3 id="dt"></h3>
    <p id="dx"></p>
    <input id="di" autocomplete="off">
    <div class="btns">
      <button id="dok" value="ok" class="primary">OK</button>
      <button value="cancel">Cancel</button>
    </div>
  </form>
</dialog>

<script>
/* never print "null" / "false" from conditional children */
for(const m of ['append','prepend','replaceChildren','before','after']){const f=Element.prototype[m];Element.prototype[m]=function(...a){return f.apply(this,a.filter(v=>v!=null&&v!==false))}}
(() => {
'use strict';
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const enc = p => p.split('/').map(encodeURIComponent).join('/');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const fmt = n => { n = +n || 0; for (const u of ['B','KB','MB','GB']) { if (n < 1024) return (u === 'B' ? n : n.toFixed(1)) + ' ' + u; n /= 1024; } return n.toFixed(1) + ' TB'; };
const COARSE = matchMedia('(pointer: coarse)').matches;
const store = { get(k, d) { try { return localStorage.getItem(k) || d; } catch (e) { return d; } }, set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} } };

const S = { path: '', search: '', folders: [], files: [], items: [], map: new Map(), topicId: null,
  sel: new Set(), anchor: null, filter: 'all', selMode: false, recent: false, pvKey: '', view: store.get('xview', 'icons'), sort: store.get('xsort', 'name'),
  desc: store.get('xdesc', '') === '1', clip: null, preview: false, idx: '',
  group: null, groups: [], ver: null, topics: null, interval: 60, lastCheck: 0, minIv: 10, maxIv: 3600 };
const THEMES = ['auto', 'light', 'dark'];
function applyTheme() { const t = store.get('xtheme', 'auto'); if (t === 'auto') document.documentElement.removeAttribute('data-theme'); else document.documentElement.dataset.theme = t; const b = $('#th'); if (b) b.title = 'Theme: ' + t; }
applyTheme();
const gq = () => '?g=' + encodeURIComponent(S.group);

/* ---------- icons ---------- */
const FOLDER = '<svg viewBox="0 0 64 64"><path d="M4 14a4 4 0 0 1 4-4h14l6 6h28a4 4 0 0 1 4 4v32a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4z" fill="#f0b93a"/><path d="M4 24h56v28a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4z" fill="#fcd462"/></svg>';
const EC = { pdf:'#d93025', py:'#3572a5', js:'#c9a400', ts:'#2b7489', json:'#6d6d6d', html:'#e34c26', css:'#563d7c', md:'#555', txt:'#777',
  csv:'#1d7a45', xlsx:'#1d7a45', xls:'#1d7a45', doc:'#2b579a', docx:'#2b579a', ppt:'#d24726', pptx:'#d24726',
  zip:'#8a6d3b', rar:'#8a6d3b', '7z':'#8a6d3b', apk:'#3ddc84', exe:'#0067c0', sh:'#444', bat:'#444' };
function colorFor(e) {
  if (EC[e]) return EC[e];
  if (/^(mp4|mkv|avi|mov|webm|m4v)$/.test(e)) return '#7b3fe4';
  if (/^(mp3|wav|m4a|ogg|flac|aac)$/.test(e)) return '#e8710a';
  if (/^(png|jpe?g|gif|webp|bmp|svg)$/.test(e)) return '#1a9c5b';
  return '#8a8f98';
}
function fileIcon(e) {
  const t = (e || 'file').toUpperCase().slice(0, 4);
  return '<svg viewBox="0 0 64 64"><path d="M14 4h26l14 14v38a4 4 0 0 1-4 4H14a4 4 0 0 1-4-4V8a4 4 0 0 1 4-4z" fill="#fff" stroke="#c4c4c4" stroke-width="2"/><path d="M40 4v14h14" fill="#e6e6e6" stroke="#c4c4c4" stroke-width="2"/><rect x="5" y="30" width="42" height="18" rx="3" fill="' + colorFor(e) + '"/><text x="26" y="43" font-size="' + (t.length > 3 ? 11 : 13) + '" font-weight="700" fill="#fff" text-anchor="middle" font-family="Arial,sans-serif">' + esc(t) + '</text></svg>';
}
function kind(x) {
  const m = (x.mime || '').toLowerCase(), e = x.ext;
  if (m.startsWith('video/') || /^(mp4|webm|mov|m4v|mkv)$/.test(e)) return 'video';
  if (m.startsWith('audio/') || /^(mp3|m4a|wav|ogg|flac|aac)$/.test(e)) return 'audio';
  if (m.startsWith('image/') || /^(png|jpe?g|gif|webp|bmp)$/.test(e)) return 'image';
  if (m === 'application/pdf' || e === 'pdf') return 'pdf';
  return 'text';
}

/* ---------- api / ui helpers ---------- */
async function api(url, body) {
  const o = { headers: { 'X-Requested-With': 'fetch' } };
  const scoped = S.group != null && !/^\/api\/(groups|settings)/.test(url);
  if (scoped && !body) url += (url.includes('?') ? '&' : '?') + 'g=' + encodeURIComponent(S.group);
  if (body) { if (scoped) body = Object.assign({ g: S.group }, body); o.method = 'POST'; o.headers['Content-Type'] = 'application/json'; o.body = JSON.stringify(body); }
  let r;
  try { r = await fetch(url, o); } catch (e) { return { ok: false, msg: 'network error' }; }
  if (r.status === 401) { location.href = '/login'; return { ok: false, msg: 'login required' }; }
  try { return await r.json(); } catch (e) { return { ok: false, msg: 'bad response (' + r.status + ')' }; }
}
let toastT;
function toast(msg, err) {
  const t = $('#toast'); t.textContent = msg; t.className = err ? 'err' : ''; t.hidden = false;
  clearTimeout(toastT); toastT = setTimeout(() => { t.hidden = true; }, err ? 5000 : 2600);
}
function dialog(o) {
  return new Promise(res => {
    const d = $('#dlg'), inp = $('#di'), ok = $('#dok');
    $('#dt').textContent = o.title; $('#dx').textContent = o.text || '';
    inp.style.display = o.input != null ? '' : 'none'; inp.value = o.input || '';
    ok.textContent = o.ok || 'OK'; ok.className = o.danger ? 'danger' : 'primary';
    d.returnValue = '';
    d.onclose = () => res(d.returnValue === 'ok' ? (o.input != null ? inp.value.trim() : true) : null);
    d.showModal();
    if (o.input != null) { inp.focus(); const dot = o.input.lastIndexOf('.'); inp.setSelectionRange(0, dot > 0 ? dot : o.input.length); }
  });
}

/* ---------- data ---------- */
function tag() {
  S.folders.forEach(f => { f.key = 'd:' + f.path; f.type = 'dir'; });
  S.files.forEach(f => { f.key = 'f:' + f.id; f.type = 'file'; });
}
const cmpName = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
const CATS = [['all', 'All'], ['video', '🎬 Videos'], ['image', '🖼 Images'], ['audio', '🎵 Audio'], ['doc', '📄 Documents'], ['archive', '🗜 Archives']];
function cat(x) {
  const e = x.ext || '', m = (x.mime || '').toLowerCase();
  if (m.startsWith('video/') || /^(mp4|mkv|avi|mov|webm|m4v)$/.test(e)) return 'video';
  if (m.startsWith('image/') || /^(png|jpe?g|gif|webp|bmp|svg)$/.test(e)) return 'image';
  if (m.startsWith('audio/') || /^(mp3|wav|m4a|ogg|flac|aac)$/.test(e)) return 'audio';
  if (/^(zip|rar|7z|tar|gz|tgz|bz2|xz)$/.test(e)) return 'archive';
  if (/^(pdf|docx?|xlsx?|pptx?|txt|md|csv|json|html?|odt|rtf)$/.test(e)) return 'doc';
  return 'other';
}
function drawChips() {
  const n = {}; S.files.forEach(f => { const c = cat(f); n[c] = (n[c] || 0) + 1; });
  const box = $('#chips'); box.hidden = !S.files.length;
  box.innerHTML = CATS.filter(([k]) => k === 'all' || n[k]).map(([k, l]) => '<button class="chip' + (S.filter === k ? ' on' : '') + '" data-f="' + k + '">' + l + (k !== 'all' ? ' ' + n[k] : '') + '</button>').join('');
}
function buildItems() {
  const items = [...S.folders, ...S.files.filter(f => S.filter === 'all' || cat(f) === S.filter)];
  items.sort((a, b) => {
    if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
    let r;
    if (S.sort === 'new') r = ((b.id || 0) - (a.id || 0)) || cmpName(a, b);
    else if (S.sort === 'size') r = (a.size || 0) - (b.size || 0) || cmpName(a, b);
    else if (S.sort === 'type') r = (a.ext || '').localeCompare(b.ext || '') || cmpName(a, b);
    else r = cmpName(a, b);
    return S.desc ? -r : r;
  });
  return items;
}
const selItems = () => [...S.sel].map(k => S.map.get(k)).filter(Boolean);
const selFiles = () => selItems().filter(i => i.type === 'file');

let navSeq = 0;
async function go(path, push = true) {
  const my = ++navSeq; $('#content').classList.add('loading');
  const r = await api('/api/list?path=' + encodeURIComponent(path));
  if (my !== navSeq) return;
  $('#content').classList.remove('loading');
  if (r.ok === false) {
    toast('❌ ' + r.msg, true);
    if (!$('#content').childElementCount) $('#content').innerHTML = '<div class="empty"><b>📂</b>Folder उघडता आला नाही. Group जोडला नसेल तर ⋯ menu → ➕ Add group वापरा.</div>';
    return;
  }
  S.search = ''; S.recent = false; S.filter = 'all'; $('#q').value = '';
  S.path = r.path; S.topicId = r.topic_id; S.folders = r.folders; S.files = r.files; tag();
  S.sel.clear(); S.anchor = null;
  if (push) history.pushState({ p: S.path }, '', '/browse/' + enc(S.path) + gq());
  document.title = (S.path.split('/').pop() || 'Backup') + ' — Backup Explorer';
  render(); drawAddr(); revealTree(S.path); closeNav();
}
async function runSearch(q) {
  const my = ++navSeq;
  const r = await api('/api/search?q=' + encodeURIComponent(q));
  if (my !== navSeq) return;
  if (r.ok === false) { toast('❌ ' + r.msg, true); return; }
  if (r.truncated) toast('⚠ पहिले ' + r.files.length + ' results — search अजून नेमका कर');
  S.search = q; S.recent = false; S.filter = 'all'; S.folders = []; S.files = r.files; S.topicId = null; tag(); S.sel.clear(); S.anchor = null;
  render(); drawAddr();
}
async function showRecent() {
  const my = ++navSeq; const r = await api('/api/recent');
  if (my !== navSeq) return;
  if (r.ok === false) { toast('❌ ' + r.msg, true); return; }
  S.search = ''; S.recent = true; S.filter = 'all'; $('#q').value = ''; S.folders = []; S.files = r.files; S.topicId = null; tag(); S.sel.clear(); S.anchor = null;
  render(); drawAddr();
}
const refresh = () => S.search ? runSearch(S.search) : S.recent ? showRecent() : go(S.path, false);
const parentOf = p => p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '';

/* ---------- render ---------- */
function itemHtml(i) {
  const ic = i.type === 'dir' ? FOLDER : fileIcon(i.ext);
  const cut = S.clip && S.clip.mode === 'cut' && i.type === 'file' && S.clip.set.has(i.id) ? ' cut' : '';
  const sub = i.type === 'file' && (S.search || S.recent) ? '<small>' + esc(i.folder) + '</small>' : '';
  const size = i.type === 'dir' ? '' : fmt(i.size);
  const typ = i.type === 'dir' ? 'File folder' : (i.ext ? i.ext.toUpperCase() + ' file' : 'File');
  return '<div class="it' + (S.sel.has(i.key) ? ' sel' : '') + cut + '" data-key="' + esc(i.key) + '" title="' + esc(i.name) + '">' +
    '<div class="ic">' + ic + '</div><div class="nm">' + esc(i.name) + sub + '</div><div class="sz">' + size + '</div><div class="ty">' + typ + '</div></div>';
}
function render() {
  S.items = buildItems(); S.map = new Map(S.items.map(i => [i.key, i]));
  for (const k of [...S.sel]) if (!S.map.has(k)) S.sel.delete(k);
  drawChips();
  const c = $('#content'); c.className = S.view + (S.selMode ? ' selmode' : '');
  let h = '';
  if (S.view === 'details') {
    const ar = k => S.sort === k ? (S.desc ? ' ▾' : ' ▴') : '';
    h += '<div class="hd"><div></div><div data-sort="name">Name' + ar('name') + '</div><div data-sort="size">Size' + ar('size') + '</div><div data-sort="type">Type' + ar('type') + '</div></div>';
  }
  for (const i of S.items) h += itemHtml(i);
  if (!S.items.length) h += '<div class="empty"><b>' + (S.search ? '🔍' : '📂') + '</b>' + (S.search ? 'No files found.' : S.filter !== 'all' ? 'या प्रकारच्या files नाहीत.' : 'This folder is empty.') + '</div>';
  c.innerHTML = h;
  $('#v-d').classList.toggle('on', S.view === 'details'); $('#v-i').classList.toggle('on', S.view === 'icons');
  $('#c-prev').classList.toggle('on', S.preview);
  $('#c-sel').classList.toggle('on', S.selMode);
  updateBar();
}
function paintSel() { $$('#content .it').forEach(el => el.classList.toggle('sel', S.sel.has(el.dataset.key))); }
function updateBar() {
  const f = selFiles(), n = S.sel.size;
  $('#c-cut').disabled = $('#c-copy').disabled = $('#c-del').disabled = $('#c-tg').disabled = $('#c-dl').disabled = !f.length;
  $('#c-ren').disabled = !(n === 1 && f.length === 1);
  $('#c-paste').disabled = !canPaste();
  $('#st-n').textContent = S.items.length + ' item' + (S.items.length === 1 ? '' : 's');
  $('#st-s').textContent = n ? n + ' selected' + (f.length ? '  ·  ' + fmt(f.reduce((a, x) => a + (x.size || 0), 0)) : '') : '';
  drawPreview();
  drawIdx();
}
function drawAddr() {
  const a = $('#addr'); let h = '<a data-p="">🏠 Backup</a>';
  if (S.recent) h += '<span class="sep">›</span><span style="padding:3px 6px">🕘 Recent files</span>';
  else if (S.search) h += '<span class="sep">›</span><span style="padding:3px 6px">Search: ' + esc(S.search) + '</span>';
  else { let acc = ''; for (const p of (S.path ? S.path.split('/') : [])) { acc = acc ? acc + '/' + p : p; h += '<span class="sep">›</span><a data-p="' + esc(acc) + '">' + esc(p) + '</a>'; } }
  a.innerHTML = h; a.scrollLeft = a.scrollWidth;
}
function drawIdx() {
  const st = S.stats || {}, parts = [], s = S.idx;
  const n = x => (+x || 0).toLocaleString();
  const plural = (k, w) => n(k) + ' ' + w + (k === 1 ? '' : 's');
  if (S.tg === false && !/telegram/.test(s || '')) parts.push('⚠ Telegram connect होत आहे…');
  if (S.gerr) parts.unshift('⚠ ' + S.gerr);
  if (S.user === false) parts.push('⚠ User login नाही — files दिसणार नाहीत; bot ला /userlogin पाठव');
  // this folder
  if (S.search || S.recent) parts.push((S.recent ? '🕘 ' : '🔎 ') + plural(S.files.length, S.recent ? 'file' : 'result'));
  else if (S.path) {
    const sub = S.folders.reduce((a, f) => a + (f.count || 0), 0);
    parts.push('📁 ' + plural(S.files.length, 'file') + (sub ? ' (+' + n(sub) + ' in subfolders)' : ''));
  }
  // whole group (what is in the database)
  if (st.files != null) parts.push('🗄 ' + plural(st.files, 'file') + ' · ' + plural(st.topics, 'folder') + (st.bytes ? ' · ' + fmt(st.bytes) : ''));
  // scan progress / remaining
  const sc = st.scan;
  if (sc && sc.total) {
    const left = Math.max(0, sc.total - sc.done);
    parts.push('⟳ scanning ' + Math.min(100, Math.floor(sc.done * 100 / sc.total)) + '% · ' + n(left) + ' msgs left');
  } else if (s === 'done') parts.push('✓ up to date');
  else if (s && s !== 'idle') parts.push('⟳ ' + s);
  if (S.lastCheck) {
    const a = Math.max(0, Math.round(Date.now() / 1000 + (S.skew || 0) - S.lastCheck));
    parts.push('🔎 ' + (a < 60 ? a + 's' : Math.round(a / 60) + 'm') + ' ago / ' + (S.interval >= 60 && S.interval % 60 === 0 ? S.interval / 60 + 'm' : S.interval + 's'));
  }
  const el = $('#st-i'); el.textContent = parts.join('  ·  ');
  el.title = parts.join('\n') + (st.scan ? '\n(msgs = Telegram messages still to be checked; files among them are counted as they are found)' : '') + (st.allFiles != null ? '\nAll groups: ' + plural(st.allFiles, 'file') : '');
}

/* ---------- selection / open ---------- */
function select(key, e) {
  const keys = S.items.map(i => i.key);
  if (e.shiftKey && S.anchor && S.map.has(S.anchor)) {
    const a = keys.indexOf(S.anchor), b = keys.indexOf(key), lo = Math.min(a, b), hi = Math.max(a, b);
    S.sel = new Set(keys.slice(lo, hi + 1));
  } else if (e.ctrlKey || e.metaKey) { S.sel.has(key) ? S.sel.delete(key) : S.sel.add(key); S.anchor = key; }
  else { S.sel = new Set([key]); S.anchor = key; }
  paintSel(); updateBar();
}
const clearSel = () => { S.sel.clear(); S.anchor = null; paintSel(); updateBar(); };
function openItem(i) {
  if (!i) return;
  if (i.type === 'dir') return go(i.path);
  if (i.view) openViewer(i);
  else downloadFiles([i]);
}

/* ---------- viewer (same tab, Close button, Back/Esc also closes) ---------- */
const viewer = $('#viewer');
function viewList() { return S.items.filter(x => x.type === 'file' && x.view); }
function stopAllViewerMedia() {
  $$('#vbody video, #vbody audio, #preview video, #preview audio').forEach(v => { try { v.pause(); v.removeAttribute('src'); v.load(); } catch (e) {} });
}
function showViewer(i) {
  stopAllViewerMedia();
  const url = '/stream/' + i.id + '/' + encodeURIComponent(i.name) + gq(), k = kind(i);
  const body = k === 'video' ? '<video controls autoplay playsinline style="width:min(92vw,960px);max-height:82vh;background:#000" src="' + url + '"></video>'
    : k === 'audio' ? '<audio controls autoplay src="' + url + '"></audio>'
    : k === 'image' ? '<img alt="" src="' + url + '">'
    : '<iframe src="' + url + '"></iframe>';
  $('#vt').textContent = i.name;
  $('#vdl').onclick = () => downloadFiles([i]);
  $('#vbody').innerHTML = body;
  const L = viewList(), n = L.findIndex(x => x.key === i.key);
  S.vcur = i.key;
  $('#vc').textContent = L.length > 1 && n >= 0 ? (n + 1) + ' / ' + L.length : '';
  $('#vp').hidden = $('#vn').hidden = L.length < 2;
  const img = $('#vbody img'); if (img) img.onclick = () => img.classList.toggle('z');
}
function stepViewer(d) {
  const L = viewList(); if (L.length < 2) return;
  const n = L.findIndex(x => x.key === S.vcur);
  showViewer(L[(n + d + L.length) % L.length]);
}
function openViewer(i) {
  showViewer(i); viewer.hidden = false;
  history.pushState({ p: S.path, viewer: true }, '');
}
function closeViewer(fromPop) {
  if (viewer.hidden) return;
  stopAllViewerMedia();
  viewer.hidden = true;
  $('#vbody').innerHTML = '';                 // stops video/audio
  if (!fromPop && history.state && history.state.viewer) { S.closing = true; history.back(); }
}
$('#vp').onclick = () => stepViewer(-1);
$('#vn').onclick = () => stepViewer(1);
$('#vx').onclick = () => closeViewer(false);

/* ---------- actions ---------- */
function downloadFiles(files) {
  files.forEach((f, n) => setTimeout(() => {
    const a = document.createElement('a');
    a.href = '/download/' + f.id + '/' + encodeURIComponent(f.name) + gq(); a.download = f.name;
    document.body.appendChild(a); a.click(); a.remove();
  }, n * 700));
}
async function sendTG(files) {
  let ok = 0;
  for (const f of files) {
    const r = await api('/sendtobot/' + f.id, {});
    if (r.ok) ok++; else toast('❌ ' + (r.msg || 'failed'), true);
    await sleep(350);
  }
  if (ok) toast('✅ ' + ok + ' file(s) Telegram वर पाठवल्या');
}
async function delFiles(files) {
  if (!files.length) return;
  const yes = await dialog({ title: 'Delete ' + files.length + ' file' + (files.length > 1 ? 's' : '') + '?',
    text: 'Telegram group मधून कायमच्या delete होतील. हे परत करता येणार नाही.', ok: 'Delete', danger: true });
  if (!yes) return;
  const ids = files.map(f => f.id); let gone = 0;
  for (let i = 0; i < ids.length; i += 50) {
    const b = ids.slice(i, i + 50), r = await api('/api/delete', { ids: b });
    if (!r.ok) { toast('❌ ' + r.msg, true); break; }
    const dead = new Set(r.deleted || b); gone += dead.size;
    S.files = S.files.filter(f => !dead.has(f.id));
  }
  S.sel.clear(); render();
  if (gone) toast('🗑 ' + gone + ' deleted');
}
async function renameSel() {
  const f = selFiles(); if (S.sel.size !== 1 || f.length !== 1) return;
  const nm = await dialog({ title: 'Rename', text: 'फक्त या browser मधलं नाव बदलतं. Telegram मधलं मूळ नाव तसंच राहतं.', input: f[0].name, ok: 'Rename' });
  if (!nm || nm === f[0].name) return;
  const r = await api('/api/rename', { id: f[0].id, name: nm });
  if (r.ok) { f[0].name = r.name; f[0].ext = r.ext; render(); toast('✎ Renamed'); } else toast('❌ ' + r.msg, true);
}
function setClip(mode) {
  const f = selFiles(); if (!f.length) return;
  S.clip = { mode, ids: f.map(x => x.id), set: new Set(f.map(x => x.id)) };
  render(); toast((mode === 'cut' ? '✂ Cut: ' : '⧉ Copied: ') + f.length + ' — folder उघडून Paste कर');
}
const canPaste = () => !!(S.clip && S.topicId != null && !S.search && !S.recent);
async function paste() {
  if (!S.clip) return;
  if (!canPaste()) { toast('इथे paste करता येत नाही — हा topic folder नाही', true); return; }
  const { mode, ids } = S.clip; let done = 0;
  toast((mode === 'cut' ? 'Moving ' : 'Copying ') + ids.length + ' file(s)…');
  for (let i = 0; i < ids.length; i += 15) {
    const r = await api('/api/paste', { ids: ids.slice(i, i + 15), topic_id: S.topicId, mode: mode === 'cut' ? 'move' : 'copy' });
    if (!r.results) { toast('❌ ' + r.msg, true); break; }
    r.results.forEach(x => { if (x.ok) done++; else toast('❌ ' + x.msg, true); });
  }
  if (mode === 'cut') S.clip = null;
  await refresh(); toast('✅ ' + done + ' file(s) ' + (mode === 'cut' ? 'moved' : 'copied'));
}
function props() {
  const it = selItems(); if (it.length !== 1) return; const x = it[0];
  const t = x.type === 'dir' ? ['Folder: ' + x.name, 'Path: ' + x.path, 'Files (incl. subfolders): ' + (x.count || 0)]
    : ['Name: ' + x.name, 'Size: ' + fmt(x.size) + ' (' + (x.size || 0).toLocaleString() + ' bytes)', 'Type: ' + (x.mime || x.ext || '—'), 'Folder: ' + (x.folder || '/'), 'Telegram message id: ' + x.id];
  dialog({ title: 'Properties', text: t.join('\n'), ok: 'Close' });
}
function setSelMode(on) { S.selMode = on; if (!on) { S.sel.clear(); S.anchor = null; } render(); }
function setView(v) { S.view = v; store.set('xview', v); render(); }
function sortBy(k) { if (S.sort === k) S.desc = !S.desc; else { S.sort = k; S.desc = false; } store.set('xsort', S.sort); store.set('xdesc', S.desc ? '1' : ''); render(); }
async function reindex() {
  const yes = await dialog({ title: 'Re-index this group?', text: 'या group चा index साफ होऊन Telegram group पुन्हा पूर्ण scan होईल (वेळ लागतो). Rename केलेली नावं जातील.', ok: 'Re-index', danger: true });
  if (!yes) return;
  const r = await api('/api/reindex', {});
  toast(r.ok ? '⟳ Re-index सुरू' : '❌ ' + r.msg, !r.ok); if (r.ok) { S.idx = 'scanning'; drawIdx(); }
}

/* ---------- menus ---------- */
const menu = $('#menu');
function hideMenu() { menu.hidden = true; }
function drawMenu(x, y, items) {
  menu.innerHTML = items.map((m, n) => m === '-' ? '<div class="ms"></div>' : '<div class="mi' + (m[2] ? ' dis' : '') + (m[3] ? ' b' : '') + '" data-n="' + n + '">' + esc(m[0]) + '</div>').join('');
  menu.hidden = false;
  const w = menu.offsetWidth, h = menu.offsetHeight;
  menu.style.left = Math.max(4, Math.min(x, innerWidth - w - 4)) + 'px';
  menu.style.top = Math.max(4, Math.min(y, innerHeight - h - 4)) + 'px';
  menu.onclick = e => { const el = e.target.closest('.mi'); if (!el) return; const it = items[+el.dataset.n]; hideMenu(); it[1](); };
}
function showMenu(x, y, kind) {
  const f = selFiles(), it = selItems()[0], one = S.sel.size === 1; let m = [];
  if (kind === 'item') {
    if (!S.selMode) m.push(['☑ Select', () => setSelMode(true)]);
    if (one && it.type === 'dir') m.push(['Open', () => go(it.path), 0, 1], ['ℹ Properties', props]);
    else if (f.length) {
      if (one) m.push([f[0].view ? 'Open' : 'Download', () => openItem(f[0]), 0, 1]);
      if (one && S.search) m.push(['📂 Open file location', () => go(f[0].folder)]);
      m.push(['⬇ Download', () => downloadFiles(f)], ['📤 Send to Telegram', () => sendTG(f)], ['ℹ Properties', props], '-',
        ['✂ Cut', () => setClip('cut')], ['⧉ Copy', () => setClip('copy')], '-');
      if (one) m.push(['✎ Rename', renameSel]);
      m.push(['🗑 Delete', () => delFiles(f)]);
    }
  } else {
    m = [['📋 Paste', paste, !canPaste()], ['⟳ Refresh', refresh], ['🕘 Recent files', showRecent], '-', ['▦ Large icons', () => setView('icons')], ['☰ Details', () => setView('details')]];
  }
  if (m.length) drawMenu(x, y, m);
}
function btnMenu(btn, items) { const r = btn.getBoundingClientRect(); drawMenu(r.left, r.bottom + 4, items); }

/* ---------- tree ---------- */
const treeCache = new Map();
async function kids(path) {
  if (treeCache.has(path)) return treeCache.get(path);
  const r = await api('/api/list?dirs=1&path=' + encodeURIComponent(path));
  const k = r.folders || []; if (r.ok !== false) treeCache.set(path, k); return k;
}
const nodeHtml = (f, d) => '<div class="tn" data-path="' + esc(f.path) + '" style="--d:' + d + '"><span class="ar" data-ar>▸</span><span class="tl">📁 ' + esc(f.name) + '</span></div><div class="tc" hidden></div>';
async function openNode(tn) {
  const box = tn.nextElementSibling;
  if (!box.dataset.loaded) {
    const k = await kids(tn.dataset.path), d = (+tn.style.getPropertyValue('--d') || 0) + 1;
    box.innerHTML = k.map(x => nodeHtml(x, d)).join(''); box.dataset.loaded = '1';
    if (!k.length) tn.querySelector('.ar').textContent = '';
  }
  if (box.innerHTML) { box.hidden = false; tn.querySelector('.ar').textContent = '▾'; }
}
async function toggleNode(tn) {
  const box = tn.nextElementSibling;
  if (box.dataset.loaded && !box.hidden) { box.hidden = true; tn.querySelector('.ar').textContent = '▸'; } else await openNode(tn);
}
async function revealTree(path) {
  $$('#tree .tn.cur').forEach(n => n.classList.remove('cur'));
  let cur = $('#tree .tn'); let acc = '';
  if (!cur) return;
  for (const p of (path ? path.split('/') : [])) {
    acc = acc ? acc + '/' + p : p;
    await openNode(cur);
    const next = [...cur.nextElementSibling.children].find(n => n.classList.contains('tn') && n.dataset.path === acc);
    if (!next) break; cur = next;
  }
  if (S.path === path) { $$('#tree .tn.cur').forEach(n => n.classList.remove('cur')); cur.classList.add('cur'); cur.scrollIntoView({ block: 'nearest' }); }
}
async function openPcBackups() {
  S.sort = 'new'; S.desc = false; store.set('xsort', 'new'); store.set('xdesc', '');
  await go('');
  toast('💾 सर्व PC फोल्डर्स (Desktop, Documents, Pictures, Downloads) खालील यादीत जसेच्या तसे (As-It-Is) दिसतात!');
}
async function initTree() {
  $('#tree').innerHTML = '<div class="tn" data-special="pcbk" style="--d:0;color:var(--acc);font-weight:700"><span class="ar"></span><span class="tl">💾 PC Backups (Latest)</span></div>' +
    '<div class="tn" data-special="recent" style="--d:0;font-weight:600"><span class="ar"></span><span class="tl">🕘 Recent Uploads</span></div>' +
    '<div class="tn" data-path="" style="--d:0"><span class="ar">▾</span><span class="tl">🏠 All Folders</span></div><div class="tc"></div>';
  const root = $('#tree .tn[data-path=""]'); if (root) await openNode(root);
}
const closeNav = () => $('#nav').classList.remove('open');

/* ---------- preview ---------- */
function drawPreview() {
  const p = $('#preview'); p.hidden = !S.preview;
  const f = selFiles(), key = S.preview && S.sel.size === 1 && f.length === 1 ? f[0].id + '|' + f[0].name : '';
  if (key && key === S.pvKey && p.firstChild) return;      // same file still selected: do not restart the video
  S.pvKey = key;
  p.querySelectorAll('video,audio').forEach(v => { v.pause(); v.removeAttribute('src'); v.load(); });
  if (!S.preview) { p.innerHTML = ''; return; }
  if (!key) { p.innerHTML = '<div class="empty"><b>👆</b>Select a file to preview</div>'; return; }
  const x = f[0], url = '/stream/' + x.id + '/' + encodeURIComponent(x.name) + gq(), k = kind(x);
  let body = '';
  if (!x.view) body = '<div class="empty">Preview उपलब्ध नाही — Download वापर</div>';
  else if (k === 'video') body = '<video controls preload="metadata" src="' + url + '"></video>';
  else if (k === 'audio') body = '<audio controls preload="metadata" src="' + url + '"></audio>';
  else if (k === 'image') body = '<img alt="" src="' + url + '">';
  else body = '<iframe src="' + url + '"></iframe>';
  p.innerHTML = body + '<div class="pvi"><b>' + esc(x.name) + '</b>' + fmt(x.size) + (x.ext ? ' · ' + esc(x.ext.toUpperCase()) : '') + '</div>';
}

/* ---------- events ---------- */
let swallow = false, lp = null;
const content = $('#content');
content.addEventListener('click', e => {
  const sh = e.target.closest('[data-sort]'); if (sh) { sortBy(sh.dataset.sort); return; }
  const el = e.target.closest('.it');
  if (swallow) { swallow = false; return; }
  if (!el) { if (!(e.ctrlKey || e.metaKey)) clearSel(); return; }
  if (S.selMode) { select(el.dataset.key, { ctrlKey: true }); return; }
  if (COARSE && !e.ctrlKey && !e.shiftKey) { openItem(S.map.get(el.dataset.key)); return; }
  select(el.dataset.key, e);
});
content.addEventListener('dblclick', e => { if (S.selMode) return; const el = e.target.closest('.it'); if (el && !COARSE) openItem(S.map.get(el.dataset.key)); });
content.addEventListener('contextmenu', e => {
  e.preventDefault();
  const el = e.target.closest('.it');
  if (el) { const k = el.dataset.key; if (!S.sel.has(k)) { S.sel = new Set([k]); S.anchor = k; paintSel(); updateBar(); } } else clearSel();
  showMenu(e.clientX, e.clientY, el ? 'item' : 'blank');
});
content.addEventListener('touchstart', e => {
  const t = e.touches[0], el = e.target.closest('.it');
  lp = setTimeout(() => {
    lp = null; swallow = true; setTimeout(() => { swallow = false; }, 900);
    if (el) { const k = el.dataset.key; if (!S.sel.has(k)) { S.sel = new Set([k]); S.anchor = k; paintSel(); updateBar(); } }
    showMenu(t.clientX, t.clientY, el ? 'item' : 'blank');
  }, 550);
}, { passive: true });
['touchend', 'touchmove', 'touchcancel'].forEach(ev => content.addEventListener(ev, () => { if (lp) { clearTimeout(lp); lp = null; } }, { passive: true }));

document.addEventListener('click', e => { if (!e.target.closest('#menu')) hideMenu(); });
document.addEventListener('scroll', hideMenu, true);
window.addEventListener('resize', hideMenu);
$('#addr').addEventListener('click', e => { const a = e.target.closest('a[data-p]'); if (a) go(a.dataset.p); });
$('#tree').addEventListener('click', e => {
  const tn = e.target.closest('.tn'); if (!tn) return;
  if (tn.dataset.special === 'pcbk') { openPcBackups(); closeNav(); return; }
  if (tn.dataset.special === 'recent') { showRecent(); closeNav(); return; }
  if (e.target.closest('.ar')) toggleNode(tn); else { go(tn.dataset.path); openNode(tn); }
});
$('#c-pcbk').onclick = openPcBackups;
$('#c-rec').onclick = showRecent;
$('#navbtn').onclick = e => { e.stopPropagation(); $('#nav').classList.toggle('open'); };
$('#bk').onclick = () => history.back();
$('#fw').onclick = () => history.forward();
$('#up').onclick = () => { if (S.search || S.recent) go(S.path, false); else if (S.path) go(parentOf(S.path)); };
$('#rf').onclick = checkNow;
$('#c-cut').onclick = () => setClip('cut');
$('#c-copy').onclick = () => setClip('copy');
$('#c-paste').onclick = paste;
$('#c-ren').onclick = renameSel;
$('#c-tg').onclick = () => sendTG(selFiles());
$('#c-dl').onclick = () => downloadFiles(selFiles());
$('#c-del').onclick = () => delFiles(selFiles());
$('#c-prev').onclick = () => { S.preview = !S.preview; $('#c-prev').classList.toggle('on', S.preview); drawPreview(); };
$('#c-sel').onclick = () => setSelMode(!S.selMode);
function openMachines() {      // Machines file manager opens as an overlay inside this page (same login, no separate page)
  if ($('#mach-ov')) return;
  const ov = document.createElement('div'); ov.id = 'mach-ov';
  ov.style.cssText = 'position:fixed;inset:0;z-index:9000;background:var(--bg)';
  const fr = document.createElement('iframe'); fr.src = '/machines?embed=1'; fr.style.cssText = 'width:100%;height:100%;border:0';
  ov.append(fr); document.body.append(ov);
}
window.closeMachines = () => { const o = $('#mach-ov'); if (o) o.remove(); };
$('#c-mach').onclick = openMachines;
$('#chips').addEventListener('click', e => { const b = e.target.closest('[data-f]'); if (b) { S.filter = b.dataset.f; render(); } });
$('#th').onclick = () => { const t = store.get('xtheme', 'auto'); store.set('xtheme', THEMES[(THEMES.indexOf(t) + 1) % 3]); applyTheme(); toast('◐ Theme: ' + store.get('xtheme', 'auto')); };
$('#v-d').onclick = () => setView('details');
$('#v-i').onclick = () => setView('icons');
$('#c-view').onclick = e => { e.stopPropagation(); btnMenu(e.currentTarget, [[(S.view === 'icons' ? '✓ ' : '') + 'Large icons', () => setView('icons')], [(S.view === 'details' ? '✓ ' : '') + 'Details', () => setView('details')]]); };
$('#c-sort').onclick = e => {
  e.stopPropagation();
  const c = (k, l) => [(S.sort === k ? '✓ ' : '') + l, () => { S.sort = k; store.set('xsort', k); render(); }];
  btnMenu(e.currentTarget, [c('name', 'Name'), c('size', 'Size'), c('type', 'Type'), c('new', 'Newest first'), '-',
    [(!S.desc ? '✓ ' : '') + 'Ascending', () => { S.desc = false; store.set('xdesc', ''); render(); }],
    [(S.desc ? '✓ ' : '') + 'Descending', () => { S.desc = true; store.set('xdesc', '1'); render(); }]]);
};
$('#c-more').onclick = e => {
  e.stopPropagation();
  btnMenu(e.currentTarget, [['🕘 Recent files', showRecent], ['Select all', () => { S.sel = new Set(S.items.map(i => i.key)); paintSel(); updateBar(); }], ['Check for new files now', checkNow], ['⏱ Check interval…', setIntervalDlg], '-', ['➕ Add group…', addGroup], ['➖ Remove this group', removeGroup], '-', ['Re-index this group', reindex], '-', ['🖥 Machines (all SSH terminals)', openMachines], ['💻 Server Terminal (admin)', () => window.open('/term', '_blank')], '-', ['Logout', () => { location.href = '/logout'; }]]);
};
let qT;
$('#q').addEventListener('input', e => {
  clearTimeout(qT); const q = e.target.value.trim();
  qT = setTimeout(() => { if (q.length >= 2) runSearch(q); else if (!q && S.search) go(S.path, false); }, 400);
});
$('#q').addEventListener('keydown', e => {
  if (e.key === 'Enter') { const q = e.target.value.trim(); if (q) runSearch(q); else go(S.path, false); }
  else if (e.key === 'Escape') { e.target.value = ''; if (S.search) go(S.path, false); }
});
window.addEventListener('popstate', e => {
  if (S.closing) { S.closing = false; return; }          // we closed the viewer ourselves
  if (!menu.hidden) { hideMenu(); return; }
  if ($('#nav').classList.contains('open')) { closeNav(); return; }
  if (!viewer.hidden) { closeViewer(true); return; }     // browser Back closes the viewer
  if (S.selMode) { setSelMode(false); return; }
  if (S.search || S.recent) { S.search = ''; S.recent = false; $('#q').value = ''; go(S.path, false); return; }
  go(e.state && e.state.p != null ? e.state.p : pathFromUrl(), false);
});
document.addEventListener('keydown', e => {
  if (!viewer.hidden) {
    if (e.key === 'Escape') closeViewer(false);
    else if (e.key === 'ArrowLeft') stepViewer(-1);
    else if (e.key === 'ArrowRight') stepViewer(1);
    return;
  }
  if (e.target.closest('input,textarea,dialog')) return;
  const mod = e.ctrlKey || e.metaKey, k = e.key.toLowerCase();
  if (/^arrow(left|right|up|down)$/.test(k) && S.items.length) {
    e.preventDefault();
    const els = $$('#content .it'), cols = S.view === 'icons' && els.length ? els.filter(x => x.offsetTop === els[0].offsetTop).length || 1 : 1;
    const keys = S.items.map(i => i.key); let cur = S.anchor && S.map.has(S.anchor) ? keys.indexOf(S.anchor) : -1;
    const step = k === 'arrowright' ? 1 : k === 'arrowleft' ? -1 : k === 'arrowdown' ? cols : -cols;
    const nx = Math.max(0, Math.min(keys.length - 1, cur < 0 ? 0 : cur + step));
    if (e.shiftKey && cur >= 0) { const lo = Math.min(cur, nx), hi = Math.max(cur, nx); S.sel = new Set(keys.slice(lo, hi + 1)); }
    else { S.sel = new Set([keys[nx]]); S.anchor = keys[nx]; }
    paintSel(); updateBar();
    const el = els.find(x => x.dataset.key === keys[nx]); if (el) el.scrollIntoView({ block: 'nearest' });
  }
  else if (k === 'delete') delFiles(selFiles());
  else if (k === 'f2') renameSel();
  else if (k === 'enter') { const i = selItems(); if (i.length === 1) openItem(i[0]); }
  else if (k === 'escape') { hideMenu(); if (S.selMode) setSelMode(false); else clearSel(); }
  else if (k === 'backspace' || (e.altKey && k === 'arrowup')) { e.preventDefault(); if (S.path && !S.search) go(parentOf(S.path)); }
  else if (mod && k === 'a') { e.preventDefault(); S.sel = new Set(S.items.map(i => i.key)); paintSel(); updateBar(); }
  else if (mod && k === 'c') { if (selFiles().length) { e.preventDefault(); setClip('copy'); } }
  else if (mod && k === 'x') { if (selFiles().length) { e.preventDefault(); setClip('cut'); } }
  else if (mod && k === 'v') { e.preventDefault(); paste(); }
});

/* ---------- groups ---------- */
function drawGroups() {
  const sel = $('#grp');
  sel.innerHTML = S.groups.map(g => '<option value="' + esc(g.id) + '"' + (String(g.id) === String(S.group) ? ' selected' : '') + '>' + esc(g.title) + '</option>').join('');
  sel.style.display = S.groups.length > 1 ? '' : 'none';
}
async function loadGroups() {
  const r = await api('/api/groups');
  S.groups = r.groups || [];
  const want = new URLSearchParams(location.search).get('g') || store.get('xgroup', '');
  const hit = S.groups.find(g => String(g.id) === String(want)) || S.groups[0];
  S.group = hit ? hit.id : null;
  if (S.group != null) store.set('xgroup', String(S.group));
  drawGroups();
}
async function switchGroup(id) {
  S.group = id; store.set('xgroup', String(id));
  S.clip = null; S.ver = null; S.topics = null; S.sel.clear(); S.search = ''; $('#q').value = '';
  treeCache.clear(); drawGroups();
  await initTree(); await go('', true);
  pollStatus();
}
async function addGroup() {
  const v = await dialog({ title: 'Add group', text: 'Channel किंवा group चा ID (उदा. -1001234567890). Bot तिथे admin असावा. Topics ON असतील तर folder-wise दिसेल, नसतील तर सगळ्या files एका "All files" folder मध्ये.', input: '', ok: 'Add' });
  if (!v) return;
  const r = await api('/api/groups', { group_id: v });
  if (!r.ok) { toast('❌ ' + r.msg, true); return; }
  toast('✅ ' + r.group.title + ' add झाला (' + (r.group.forum ? 'topics → folders' : 'सगळ्या files एका folder मध्ये') + ') — index होत आहे');
  const l = await api('/api/groups'); S.groups = l.groups || [];
  await switchGroup(r.group.id);
}
async function removeGroup() {
  const g = S.groups.find(x => String(x.id) === String(S.group));
  if (!g) return;
  if (g.source === 'env') { toast('हा group env variable मधून आहे — तिथूनच काढ', true); return; }
  const yes = await dialog({ title: 'Remove group?', text: '"' + g.title + '" इथून काढला जाईल (फक्त index; Telegram वरच्या files delete होत नाहीत).', ok: 'Remove', danger: true });
  if (!yes) return;
  const r = await api('/api/groups/remove', { group_id: g.id });
  if (!r.ok) { toast('❌ ' + r.msg, true); return; }
  const l = await api('/api/groups'); S.groups = l.groups || [];
  await switchGroup(S.groups.length ? S.groups[0].id : null);
}
$('#grp').onchange = e => switchGroup(e.target.value);
$('#gadd').onclick = addGroup;
$('#lo').onclick = () => { location.href = '/logout'; };
let stDeferredPrompt = null;
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
window.addEventListener('beforeinstallprompt', e => { e.preventDefault(); stDeferredPrompt = e; const b = $('#pwab'); if (b) b.style.color = '#10b981'; });
window.addEventListener('online', () => { toast('🟢 Back online — syncing files…'); softRefresh(false); pollStatus(); });
window.addEventListener('offline', () => { toast('📡 Offline Mode — showing cached folders & files', true); });
$('#pwab').onclick = async () => {
  if (stDeferredPrompt) { stDeferredPrompt.prompt(); await stDeferredPrompt.userChoice; stDeferredPrompt = null; return; }
  await dialog({ title: '📲 Install Backup Explorer App (WebAPK)', text: 'Mobile वर: Chrome च्या ⋮ मेन्यूवर टॅप करून "Install app" निवडा ("Create shortcut" निवडू नका!). जर आधी जुना Shortcut बनवला असेल तर तो आधी Home Screen वरून काढून टाका.\nPC वर: Address bar मधल्या 📲 Install बटनावर क्लिक करा.', ok: 'OK' });
};

/* ---------- index status / auto-check ---------- */
async function setIntervalDlg() {
  const v = await dialog({ title: 'Check interval', text: 'नवीन files साठी किती seconds नी check करायचं? (' + S.minIv + ' – ' + S.maxIv + '). Server आणि browser दोन्ही हाच interval वापरतात.', input: String(S.interval), ok: 'Save' });
  if (!v) return;
  const n = parseInt(v, 10);
  if (!(n >= S.minIv && n <= S.maxIv)) { toast('❌ ' + S.minIv + ' ते ' + S.maxIv + ' मधला number दे', true); return; }
  const r = await api('/api/settings', { poll_interval: n });
  if (!r.ok) { toast('❌ ' + r.msg, true); return; }
  S.interval = r.interval; toast('⏱ आता दर ' + r.interval + ' seconds ला check होईल'); drawIdx(); pollStatus();
}
async function softRefresh(announce) {
  const before = new Set(S.files.map(f => f.id));
  const url = S.search ? '/api/search?q=' + encodeURIComponent(S.search) : S.recent ? '/api/recent' : '/api/list?path=' + encodeURIComponent(S.path);
  const r = await api(url);
  if (r.ok === false) return;
  if (S.search || S.recent) { S.folders = []; S.files = r.files; }
  else { S.topicId = r.topic_id; S.folders = r.folders; S.files = r.files; }
  tag(); render();
  if (announce) {
    const added = S.files.filter(f => !before.has(f.id)).length;
    toast(added ? '🆕 ' + added + ' new file' + (added > 1 ? 's' : '') : '🔄 Updated');
  }
}
async function checkNow() {
  const b = $('#rf'); b.disabled = true;
  const r = await api('/api/checknow', {});
  b.disabled = false;
  if (!r.ok) { toast('❌ ' + (r.msg || 'check failed'), true); return; }
  if (!r.found) toast(r.scanning ? '⟳ Scan चालू आहे…' : '✓ नवीन काही नाही');
  await pollStatus();
}
let pollT;
document.addEventListener('visibilitychange', () => { if (!document.hidden) pollStatus(); });
async function pollStatus() {
  clearTimeout(pollT);
  if (document.hidden) { pollT = setTimeout(pollStatus, 20000); return; }
  const r = await api('/api/status');
  let next = 5000;
  if (r && r.index) {
    const was = S.idx; S.idx = r.index.status; S.tg = r.tg_ready; S.user = r.user_ready; S.stats = { files: r.files, topics: r.topics, bytes: r.bytes, scan: r.scan, allFiles: r.all_files };
    S.interval = r.interval || S.interval; S.minIv = r.min_interval || S.minIv; S.maxIv = r.max_interval || S.maxIv;
    S.lastCheck = r.group ? r.group.last_check : 0; S.gerr = r.group ? r.group.error : ''; if (r.now) S.skew = r.now - Date.now() / 1000;
    const ver = r.group ? r.group.ver : null;
    const busy = !!document.querySelector('dialog[open]');
    if (r.topics !== S.topics) {
      const first = S.topics == null; S.topics = r.topics;
      if (!first) { treeCache.clear(); initTree().then(() => revealTree(S.path)); }
    }
    if (ver != null) {
      if (S.ver == null) S.ver = ver;
      else if (ver !== S.ver && !busy) { S.ver = ver; await softRefresh(true); }
    }
    if (was && was !== S.idx && S.idx === 'done' && !S.search) await softRefresh(false);
    drawIdx();
    next = /^(scanning|idle|telegram)/.test(S.idx) ? 4000 : Math.max(S.minIv, S.interval) * 1000;
  }
  pollT = setTimeout(pollStatus, next);
}

/* ---------- init ---------- */
function pathFromUrl() {
  const m = location.pathname.match(/^\/browse\/(.*)$/);
  try { return m ? decodeURIComponent(m[1]).replace(/^\/+|\/+$/g, '') : ''; } catch (e) { return ''; }
}
(async function init() {
  const p = pathFromUrl();
  history.replaceState({ p }, '');
  await loadGroups();
  await initTree();
  await go(p, false);
  pollStatus();
})();
})();
</script>
</body>
</html>
"""

@app.route("/browse/", defaults={"path": ""})
@app.route("/browse/<path:path>")
@require_auth
def browse(path):
    return Response(EXPLORER_HTML, mimetype="text/html")

@app.route("/search")
@require_auth
def search():
    return redirect("/browse/")

def _file_json(r):
    name = r["filename"]
    ext = os.path.splitext(name)[1].lstrip(".").lower()
    return {
        "id": r["msg_id"], "name": name, "ext": ext,
        "size": r["size"] or 0, "mime": r["mime_type"] or "",
        "folder": r["folder_path"],
        "view": _view_mime(name, r["mime_type"] or "") is not None,
    }

# ── Groups ──────────────────────────────────────────────────────────────
@app.route("/api/groups")
@require_api
def api_groups():
    rows = db_many("""
        SELECT g.group_id, g.title, g.source, g.is_forum,
               (SELECT COUNT(*) FROM files f WHERE f.group_id = g.group_id) AS files
        FROM groups g ORDER BY g.added_at, g.group_id""")
    return jsonify({"ok": True, "groups": [
        {"id": r["group_id"], "title": r["title"] or f"Group {r['group_id']}",
         "source": r["source"], "files": r["files"], "forum": bool(r["is_forum"])} for r in rows]})

@app.route("/api/groups", methods=["POST"])
@require_api
def api_group_add():
    d = request.get_json(silent=True) or {}
    try:
        gid = int(str(d.get("group_id", "")).strip())
    except ValueError:
        return jsonify({"ok": False, "msg": "Group ID number हवा (उदा. -1001234567890)"}), 400
    if gid >= -1000000000000:
        return jsonify({"ok": False, "msg": "Channel / supergroup ID -100… ने सुरू होतो (साधा छोटा group चालत नाही)"}), 400
    if db_one("SELECT 1 FROM groups WHERE group_id=?", (gid,)):
        return jsonify({"ok": False, "msg": "हा group आधीच add आहे"}), 409
    if db_one("SELECT COUNT(*) AS c FROM groups")["c"] >= MAX_GROUPS:
        return jsonify({"ok": False, "msg": f"जास्तीत जास्त {MAX_GROUPS} groups"}), 400
    if not _tg_ready.is_set():
        return jsonify({"ok": False, "msg": "Telegram अजून तयार नाही, थोड्या वेळाने try कर"}), 503

    async def _chk():
        return await _get_chat(gid)
    try:
        chat = tg(_chk(), timeout=30)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Bot ला हा group दिसत नाही — bot group मध्ये "
                                            f"admin add केला आहे का? ({type(e).__name__})"}), 400
    title = (getattr(chat, "title", "") or "")[:100]
    forum = 1 if getattr(chat, "is_forum", False) else 0     # Topics ON -> folders; else everything in one folder
    db_exec("INSERT OR IGNORE INTO groups (group_id, title, source, added_at, is_forum) VALUES (?, ?, 'ui', ?, ?)",
            (gid, title, time.time(), forum))
    refresh_chan_map()
    _topics.setdefault(gid, {})
    _changed(gid)
    asyncio.run_coroutine_threadsafe(_full_index(gid), _tg_loop)
    return jsonify({"ok": True, "group": {"id": gid, "title": title or f"Group {gid}", "forum": bool(forum)}})

@app.route("/api/groups/remove", methods=["POST"])
@require_api
def api_group_remove():
    d = request.get_json(silent=True) or {}
    try:
        gid = int(d.get("group_id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "bad group"}), 400
    row = db_one("SELECT source FROM groups WHERE group_id=?", (gid,))
    if not row:
        return _no_group()
    if row["source"] == "env":
        return jsonify({"ok": False, "msg": "हा group env variable (BACKUP_GROUP_ID/S) मधून आहे — "
                                            "तिथूनच काढ"}), 400
    # Only the local index is removed; nothing is deleted from Telegram.
    db_exec("DELETE FROM files  WHERE group_id=?", (gid,))
    db_exec("DELETE FROM topics WHERE group_id=?", (gid,))
    db_exec("DELETE FROM groups WHERE group_id=?", (gid,))
    db_exec("DELETE FROM meta   WHERE key=?", (f"cursor_{gid}",))
    _topics.pop(gid, None)
    refresh_chan_map()
    global _snapshot_dirty
    _snapshot_dirty = True
    return jsonify({"ok": True})

# ── Settings / live check ───────────────────────────────────────────────
@app.route("/api/settings", methods=["POST"])
@require_api
def api_settings():
    d = request.get_json(silent=True) or {}
    try:
        iv = int(d.get("poll_interval"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "number हवा"}), 400
    if not (MIN_POLL <= iv <= MAX_POLL):
        return jsonify({"ok": False, "msg": f"{MIN_POLL} ते {MAX_POLL} seconds"}), 400
    meta_set("poll_interval", iv)
    _poll_wakeup.set()
    return jsonify({"ok": True, "interval": iv})

@app.route("/api/checknow", methods=["POST"])
@require_api
def api_checknow():
    gid = req_group()
    if gid is None:
        return _no_group()
    if gid in _scanning or gid in _queued:
        return jsonify({"ok": True, "found": 0, "scanning": True})
    try:
        found = tg(asyncio.wait_for(_poll_group(gid), 60), timeout=70)
    except (asyncio.TimeoutError, TimeoutError):
        return jsonify({"ok": True, "found": 0, "busy": True,
                        "msg": "Telegram flood-wait चालू आहे, थोड्या वेळाने आपोआप check होईल"})
    except Exception as e:
        return jsonify({"ok": False, "msg": _friendly_err(e)}), 500
    return jsonify({"ok": True, "found": found})

# ── File API ────────────────────────────────────────────────────────────
@app.route("/api/list")
@require_api
def api_list():
    gid = req_group()
    if gid is None:
        return _no_group()
    path = (request.args.get("path", "") or "").strip("/")
    dirs_only = request.args.get("dirs") == "1"
    prefix = f"{path}/" if path else ""
    children = {}
    for t in db_many("SELECT path, msg_count FROM topics WHERE group_id=?", (gid,)):
        p = t["path"]
        if not p.startswith(prefix) or p == path:
            continue
        child = p[len(prefix):].split("/")[0]
        if child:
            children[child] = children.get(child, 0) + (t["msg_count"] or 0)
    folders = [{"name": n, "path": prefix + n, "count": c}
               for n, c in sorted(children.items(), key=lambda x: x[0].lower())]
    if dirs_only:
        return jsonify({"ok": True, "folders": folders})
    topic = db_one("SELECT topic_id FROM topics WHERE group_id=? AND path=?", (gid, path)) if path else None
    files = []
    if path:
        files = [_file_json(r) for r in db_many(
            "SELECT * FROM files WHERE group_id=? AND folder_path=? ORDER BY filename COLLATE NOCASE",
            (gid, path))]
    return jsonify({"ok": True, "path": path,
                    "topic_id": topic["topic_id"] if topic else None,
                    "folders": folders, "files": files})

@app.route("/api/search")
@require_api
def api_search():
    gid = req_group()
    if gid is None:
        return _no_group()
    q = (request.args.get("q", "") or "").strip()
    if not q:
        return jsonify({"ok": True, "files": []})
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = db_many(
        "SELECT * FROM files WHERE group_id=? AND filename LIKE ? ESCAPE '\\' "
        "ORDER BY filename COLLATE NOCASE LIMIT 501", (gid, like))
    return jsonify({"ok": True, "files": [_file_json(r) for r in rows[:500]], "truncated": len(rows) > 500})

@app.route("/api/recent")
@require_api
def api_recent():
    """Newest files of the group (message ids grow with time, so highest id = newest)."""
    gid = req_group()
    if gid is None:
        return _no_group()
    rows = db_many("SELECT * FROM files WHERE group_id=? ORDER BY msg_id DESC LIMIT 200", (gid,))
    return jsonify({"ok": True, "files": [_file_json(r) for r in rows]})

def _ids(data, limit=100):
    ids = data.get("ids") or []
    if not isinstance(ids, list) or not ids or len(ids) > limit:
        return None
    try:
        return [int(i) for i in ids]
    except Exception:
        return None

def _recount(gid, topic_ids):
    for tid in set(topic_ids):
        db_exec("UPDATE topics SET msg_count=(SELECT COUNT(*) FROM files WHERE group_id=? AND topic_id=?) "
                "WHERE group_id=? AND topic_id=?", (gid, tid, gid, tid))

@app.route("/api/delete", methods=["POST"])
@require_api
def api_delete():
    gid = req_group()
    if gid is None:
        return _no_group()
    ids = _ids(request.get_json(silent=True) or {})
    if not ids:
        return jsonify({"ok": False, "msg": "no files selected"}), 400
    rows = [r for r in (db_one("SELECT msg_id, topic_id FROM files WHERE group_id=? AND msg_id=?", (gid, i))
                        for i in ids) if r]
    if not rows:
        return jsonify({"ok": False, "msg": "files not found in index"}), 404

    async def _del():
        ids = [r["msg_id"] for r in rows]
        try:
            return await _tg_client.delete_messages(gid, ids)
        except Exception:
            if not _tg_user:
                raise
            return await _tg_user.delete_messages(gid, ids)
    try:
        tg(_del(), timeout=60)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"Telegram delete failed: {e} "
                        "(bot ला group मध्ये 'Delete messages' admin right हवा)"}), 500
    for r in rows:
        db_exec("DELETE FROM files WHERE group_id=? AND msg_id=?", (gid, r["msg_id"]))
    _recount(gid, [r["topic_id"] for r in rows])
    _changed(gid)
    return jsonify({"ok": True, "deleted": [r["msg_id"] for r in rows]})

@app.route("/api/rename", methods=["POST"])
@require_api
def api_rename():
    gid = req_group()
    if gid is None:
        return _no_group()
    d = request.get_json(silent=True) or {}
    try:
        mid = int(d.get("id"))
    except Exception:
        return jsonify({"ok": False, "msg": "bad id"}), 400
    name = str(d.get("name", "")).strip()
    if not name or len(name) > 255 or any(c in name for c in '/\\\0'):
        return jsonify({"ok": False, "msg": "invalid name"}), 400
    if not db_one("SELECT 1 FROM files WHERE group_id=? AND msg_id=?", (gid, mid)):
        return jsonify({"ok": False, "msg": "file not found"}), 404
    db_exec("UPDATE files SET filename=? WHERE group_id=? AND msg_id=?", (name, gid, mid))
    _changed(gid)
    return jsonify({"ok": True, "name": name,
                    "ext": os.path.splitext(name)[1].lstrip(".").lower()})

@app.route("/api/paste", methods=["POST"])
@require_api
def api_paste():
    """Copy / move files into another topic folder of the SAME group (server-side
    copy on Telegram, no download/upload through this server)."""
    gid = req_group()
    if gid is None:
        return _no_group()
    d = request.get_json(silent=True) or {}
    ids = _ids(d, 20)
    mode = d.get("mode")
    try:
        tid = int(d.get("topic_id"))
    except Exception:
        return jsonify({"ok": False, "msg": "bad target folder"}), 400
    if not ids or mode not in ("copy", "move"):
        return jsonify({"ok": False, "msg": "bad request"}), 400
    target = db_one("SELECT topic_id, path FROM topics WHERE group_id=? AND topic_id=?", (gid, tid))
    if not target:
        return jsonify({"ok": False, "msg": "target folder not found"}), 404

    async def _copy(mid):
        m = await _rd().copy_message(chat_id=gid, from_chat_id=gid, message_id=mid,
                                     message_thread_id=(tid if _is_forum(gid) and tid else None))
        return m.id

    async def _rm(mid):
        await _rd().delete_messages(gid, mid)

    results, touched = [], [tid]
    for mid in ids:
        row = db_one("SELECT * FROM files WHERE group_id=? AND msg_id=?", (gid, mid))
        if not row:
            results.append({"id": mid, "ok": False, "msg": "file not in index"}); continue
        if mode == "move" and row["topic_id"] == tid:
            results.append({"id": mid, "ok": True, "new_id": mid}); continue
        try:
            new_id = tg(_copy(mid), timeout=60)
        except Exception as e:
            results.append({"id": mid, "ok": False, "msg": f"{row['filename']}: {e}"}); continue
        db_exec("""INSERT OR IGNORE INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (gid, new_id, tid, target["path"], row["filename"], row["size"], row["mime_type"]))
        if mode == "move":
            try:
                tg(_rm(mid), timeout=30)
                db_exec("DELETE FROM files WHERE group_id=? AND msg_id=?", (gid, mid))
                touched.append(row["topic_id"])
            except Exception as e:
                results.append({"id": mid, "ok": False,
                                "msg": f"copied, but original not deleted: {e}"}); continue
        results.append({"id": mid, "ok": True, "new_id": new_id})
        time.sleep(0.4)
    _recount(gid, touched)
    _changed(gid)
    return jsonify({"ok": True, "results": results})

@app.route("/api/reindex", methods=["POST"])
@require_api
def api_reindex():
    gid = req_group()
    if gid is None:
        return _no_group()
    if gid in _scanning or gid in _queued:
        return jsonify({"ok": False, "msg": "scan आधीच चालू/queue मध्ये आहे"}), 409
    db_exec("DELETE FROM files  WHERE group_id=?", (gid,))
    db_exec("DELETE FROM topics WHERE group_id=?", (gid,))
    meta_set(f"cursor_{gid}", 0)
    _topics[gid] = {}
    _changed(gid)
    _index_status["status"] = "idle"
    asyncio.run_coroutine_threadsafe(_full_index(gid), _tg_loop)
    return jsonify({"ok": True})

# ── Download / stream ───────────────────────────────────────────────────
def _content_disposition(kind, name):
    """Header-safe Content-Disposition that also works for Marathi/Unicode names."""
    ascii_name = re.sub(r'[^\x20-\x7e]', "_", name).replace('"', "_").replace("\\", "_")
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{urlquote(name, safe='')}"

# ── Disk cache (fast delivery; Telegram stays the permanent store) ──────────
# The cache is DISPOSABLE: if the disk is wiped (Render free restarts/redeploys),
# nothing is lost — a file is simply fetched from Telegram again on next use.
CACHE_DIR       = os.environ.get("CACHE_DIR", "/var/tmp/tg_cache")
CACHE_MAX_BYTES = int(float(os.environ.get("CACHE_MAX_GB", "20")) * 1024 ** 3)
CACHE_MAX_FILE  = int(float(os.environ.get("CACHE_MAX_FILE_MB", "0")) * 1024 ** 2)  # 0 = unlimited file size
CACHE_TTL_SECS  = int(float(os.environ.get("CACHE_TTL_MINUTES", "60")) * 60)        # fixed-time auto-clear on server
CACHE_ENABLED   = os.environ.get("CACHE_ENABLED", "1") != "0"
CACHE_MIN_FREE  = 200 * 1024 ** 2          # always keep this much of the disk free
try:
    os.makedirs(CACHE_DIR, exist_ok=True)
except OSError as _e:
    print(f"[cache] cannot create {CACHE_DIR}: {_e} — cache disabled", flush=True)
    CACHE_ENABLED = False

_cache_mutex = threading.Lock()
_cache_keylocks = {}                        # key -> Lock (one Telegram fetch per file at a time)
_cache_stats = {"hits": 0, "misses": 0}

def _keylock(key):
    """One lock per file; idle locks are dropped once the dict gets big (call with _cache_mutex held)."""
    if len(_cache_keylocks) > 1000:
        for k in [k for k, l in list(_cache_keylocks.items()) if not l.locked()]:
            _cache_keylocks.pop(k, None)
    return _cache_keylocks.setdefault(key, threading.Lock())
# Opening a folder can fire off many /stream requests at once (one per visible file). Each one may also
# kick off a background cache_fill_bg() download. Without a cap, a big folder can start dozens of these
# in parallel, flood-waiting the single Telegram connection and starving waitress's worker threads (which
# then makes totally unrelated requests — status checks, the admin terminal, other users — time out too).
# Background pre-caching is a nice-to-have, so it backs off instead of piling on when already busy.
_BG_FILL_LIMIT = _env_int("BG_CACHE_FILL_LIMIT", 2)
_bg_fill_sem = threading.Semaphore(_BG_FILL_LIMIT)

def _cache_path(gid, msg_id):
    return os.path.join(CACHE_DIR, f"{abs(gid)}_{msg_id}")

def cache_get(gid, msg_id, size):
    """Path of a complete cached copy, or None."""
    if not CACHE_ENABLED:
        return None
    p = _cache_path(gid, msg_id)
    try:
        st = os.stat(p)
    except OSError:
        return None
    if size and st.st_size != size:
        return None
    try:
        os.utime(p, None)                   # mark as recently used (LRU)
    except OSError:
        pass
    return p

def _cache_make_room(need):
    """Delete least-recently-used files until `need` bytes fit. False if impossible."""
    import shutil
    with _cache_mutex:
        files = []
        for n in os.listdir(CACHE_DIR):
            p = os.path.join(CACHE_DIR, n)
            try:
                st = os.stat(p)
                files.append([st.st_mtime, st.st_size, p, n.endswith(".part")])
            except OSError:
                pass
        now = time.time()
        for f in files:                     # stale half-downloads OR fixed-time TTL expired files
            if (f[3] and now - f[0] > 7200) or (not f[3] and CACHE_TTL_SECS > 0 and now - f[0] > CACHE_TTL_SECS):
                try: os.unlink(f[2])
                except OSError: pass
                f[1] = 0
        total = sum(f[1] for f in files)
        files.sort(key=lambda f: f[0])
        def free_ok():
            return shutil.disk_usage(CACHE_DIR).free >= need + CACHE_MIN_FREE
        while files and (total + need > CACHE_MAX_BYTES or not free_ok()):
            f = files.pop(0)
            if f[3] and now - f[0] <= 7200:
                continue                    # a download in progress — do not touch
            try:
                os.unlink(f[2]); total -= f[1]
            except OSError:
                pass
        return total + need <= CACHE_MAX_BYTES and free_ok()

def cache_fill(gid, msg_id, size, timeout=3600):
    """Download the file from Telegram into the cache. -> path or None.
    Only one fetch per file at a time; others wait and then hit the cache."""
    if not CACHE_ENABLED or not size or (CACHE_MAX_FILE > 0 and size > CACHE_MAX_FILE):
        return None
    key = (gid, msg_id)
    with _cache_mutex:
        lk = _keylock(key)
    with lk:
        hit = cache_get(gid, msg_id, size)
        if hit:
            return hit
        if not _cache_make_room(size):
            print(f"[cache] no room for {size} bytes — serving without cache", flush=True)
            return None
        final = _cache_path(gid, msg_id)
        part = final + ".part"
        async def _dl():
            cl, msg = await _resolve_msg(gid, msg_id)
            if not msg:
                return False
            _bridge_touch(gid, msg_id, hold=3600)
            try:
                return bool(await cl.download_media(msg, file_name=part))
            finally:
                _bridge_release(gid, msg_id)
        try:
            ok = tg(_dl(), timeout=timeout)
            if ok and os.path.exists(part) and os.path.getsize(part) == size:
                os.replace(part, final)
                _cache_stats["misses"] += 1
                return final
        except Exception as e:
            print(f"[cache] fill failed for {msg_id}: {e}", flush=True)
        try: os.unlink(part)
        except OSError: pass
        return None
    # (lock dict entries are tiny; they are left in place on purpose)

def cache_fill_bg(gid, msg_id, size):
    """Start a background fill unless already cached / running / too many already in flight."""
    if not CACHE_ENABLED or not size or (CACHE_MAX_FILE > 0 and size > CACHE_MAX_FILE) or cache_get(gid, msg_id, size):
        return
    with _cache_mutex:
        lk = _keylock((gid, msg_id))
    if lk.locked():
        return
    if not _bg_fill_sem.acquire(blocking=False):
        return                                   # busy — this view still streams fine, just won't pre-cache
    def _run():
        try:
            cache_fill(gid, msg_id, size)
        finally:
            _bg_fill_sem.release()
    threading.Thread(target=_run, daemon=True, name="cache_fill").start()

def _cache_ttl_reaper():
    """Automatically clears server-cached files and temp downloads after fixed CACHE_TTL_SECS."""
    while True:
        time.sleep(30)
        if not CACHE_ENABLED or CACHE_TTL_SECS <= 0:
            continue
        now = time.time()
        with _cache_mutex:
            try:
                for n in os.listdir(CACHE_DIR):
                    p = os.path.join(CACHE_DIR, n)
                    try:
                        st = os.stat(p)
                        if not n.endswith(".part") and now - st.st_mtime > CACHE_TTL_SECS:
                            os.unlink(p)
                        elif n.endswith(".part") and now - st.st_mtime > 7200:
                            os.unlink(p)
                    except OSError:
                        pass
            except OSError:
                pass
        try:
            for n in os.listdir(TMP_DIR):
                p = os.path.join(TMP_DIR, n)
                try:
                    if now - os.path.getmtime(p) > max(3600, CACHE_TTL_SECS):
                        os.unlink(p)
                except OSError:
                    pass
        except OSError:
            pass

threading.Thread(target=_cache_ttl_reaper, daemon=True, name="storage_cache_reaper").start()

@app.route("/api/cache")
@require_api
def api_cache():
    used = n = 0
    if CACHE_ENABLED:
        for f in os.listdir(CACHE_DIR):
            try:
                used += os.path.getsize(os.path.join(CACHE_DIR, f)); n += 1
            except OSError:
                pass
    return jsonify({"enabled": CACHE_ENABLED, "files": n, "bytes": used,
                    "max_bytes": CACHE_MAX_BYTES, **_cache_stats})

@app.route("/download/<int:msg_id>/<path:filename>")
@require_auth
def download(msg_id, filename):
    """Download a file. Cached on the server -> send_file (Range/resume). Otherwise it is streamed from Telegram
    RIGHT AWAY with full Range support: the browser gets its first bytes in seconds (no proxy time-out while the
    server pulls the whole file first), and when the browser is closed / the network drops, "Resume" continues
    from the exact byte instead of starting over."""
    gid = req_group()
    row = db_one("SELECT filename, size, mime_type FROM files WHERE group_id=? AND msg_id=?", (gid, msg_id)) if gid else None
    if not row or not row["size"]:
        return jsonify({"error": "file not found in index"}), 404
    from flask import send_file
    hit = cache_get(gid, msg_id, row["size"])
    if hit:
        _cache_stats["hits"] += 1
        return send_file(hit, mimetype="application/octet-stream", as_attachment=True,
                         download_name=row["filename"], conditional=True, max_age=0)
    cache_fill_bg(gid, msg_id, row["size"])  # first downloader streams now; later users / resumes are served from disk
    return _range_response(gid, msg_id, row["size"], "application/octet-stream", row["filename"], "attachment")

# ── Inline viewing (stream from Telegram, no full download) ──────────────
STREAM_CHUNK = 1024 * 1024      # pyrogram stream_media chunk size (1 MiB)

_TEXT_EXT = {".txt", ".md", ".json", ".py", ".js", ".ts", ".jsx", ".tsx", ".css",
             ".csv", ".log", ".yml", ".yaml", ".xml", ".sh", ".conf", ".ini",
             ".toml", ".env", ".go", ".java", ".c", ".cpp", ".h", ".sql",
             ".html", ".htm", ".rs", ".php", ".rb", ".gitignore"}

def _view_mime(filename, mime):
    """Content-Type to serve inline, or None if the file should be download-only."""
    name = (filename or "").lower()
    ext = os.path.splitext(name)[1]
    mime = (mime or "").lower()
    if ext == ".svg" or mime == "image/svg+xml":
        return None                     # SVG can carry scripts
    if ext in _TEXT_EXT or name in ("dockerfile", "makefile") or mime.startswith("text/"):
        return "text/plain; charset=utf-8"   # html etc. shown as plain text, never executed
    if mime.startswith(("video/", "audio/", "image/")) or mime == "application/pdf":
        return mime
    guessed = (mimetypes.guess_type(name)[0] or "").lower()
    if guessed.startswith(("video/", "audio/", "image/")) and guessed != "image/svg+xml":
        return guessed
    if ext == ".pdf":
        return "application/pdf"
    return None

def _parse_range(header, size):
    """Returns (start, end), None (no Range header) or 'bad'."""
    if not header or not header.startswith("bytes="):
        return None
    try:
        a, b = header[6:].split(",")[0].strip().split("-", 1)
        if a == "":
            n = int(b)
            start, end = max(0, size - n), size - 1
        else:
            start = int(a)
            end = int(b) if b else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            return "bad"
        return start, end
    except Exception:
        return "bad"

# NOTE: every pyrogram call must be created INSIDE a coroutine that runs on the
# Telegram loop (tg(...)). Calling _tg_client.xxx() directly from a Flask thread
# makes pyrogram use another loop -> "attached to a different loop".
async def _stream_open(gid, msg_id, first_chunk, nchunks):
    cl, msg = await _resolve_msg(gid, msg_id)
    if not msg:
        raise RuntimeError("file cannot be opened right now")
    return cl.stream_media(msg, limit=nchunks, offset=first_chunk)

async def _stream_next(agen):
    try:
        return await agen.__anext__()
    except StopAsyncIteration:
        return None

async def _stream_close(agen):
    try:
        await agen.aclose()
    except Exception:
        pass

@app.route("/stream/<int:msg_id>/<path:filename>")
@require_auth
def stream(msg_id, filename):
    """Open a file in the browser (video/audio/image/pdf/text) with Range support."""
    gid = req_group()
    row = db_one("SELECT size, mime_type, filename FROM files WHERE group_id=? AND msg_id=?",
                 (gid, msg_id)) if gid else None
    if not row or not row["size"]:
        return jsonify({"error": "file not found in index"}), 404
    ctype = _view_mime(row["filename"], row["mime_type"] or "")
    if not ctype:
        return jsonify({"error": "preview not supported for this file — use Download"}), 415

    size = row["size"]
    hit = cache_get(gid, msg_id, size)
    if hit:                                  # served from disk: fast, no Telegram request
        from flask import send_file
        _cache_stats["hits"] += 1
        return send_file(hit, mimetype=ctype.split(";")[0], conditional=True, max_age=3600,
                         download_name=row["filename"], as_attachment=False)
    cache_fill_bg(gid, msg_id, size)         # first view: stream now, cache in background
    return _range_response(gid, msg_id, size, ctype, row["filename"], "inline")

_LAST_MODIFIED = "Wed, 01 Jan 2025 00:00:00 GMT"
STREAM_STALL_S = max(8, _env_int("STREAM_STALL_SECONDS", 25))   # no data from Telegram this long -> re-open at the same byte

def _expected_chunk_len(idx, size):
    """Exact length Telegram must return for 1 MiB chunk number `idx` of a file of `size` bytes."""
    return max(0, min(STREAM_CHUNK, size - idx * STREAM_CHUNK))

def _range_response(gid, msg_id, size, ctype, filename, disposition):
    """Range-aware response (206/200) streamed straight from Telegram. Used for inline viewing AND downloads.
    * every Telegram block is length-checked: a short block in the middle would shift all following bytes
      (= file that downloads "fully" but is damaged from some point on) -> it is treated as an error and re-fetched
    * a stall / Telegram error re-opens the stream at the exact byte where it stopped (up to 4 times in a row)
    * ETag + Last-Modified + Accept-Ranges so a browser can Resume an interrupted download."""
    etag = f'"{abs(gid)}-{msg_id}-{size}"'
    rng = _parse_range(request.headers.get("Range"), size)
    ifr = (request.headers.get("If-Range") or "").strip()
    if rng not in (None, "bad") and ifr and ifr not in (etag, _LAST_MODIFIED):
        rng = None                           # the browser's copy is of something else -> send the whole file
    if rng == "bad":
        return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    start, end = rng if rng else (0, size - 1)
    length = end - start + 1
    headers = {
        "Content-Type": ctype,
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Last-Modified": _LAST_MODIFIED,
        "Content-Disposition": _content_disposition(disposition, filename),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600" if disposition == "inline" else "private, no-cache",
    }
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    status = 206 if rng else 200
    if request.method == "HEAD":
        return Response(status=status, headers=headers)

    first_chunk = start // STREAM_CHUNK
    nchunks = ((start % STREAM_CHUNK) + length + STREAM_CHUNK - 1) // STREAM_CHUNK
    try:
        agen = tgs(_stream_open(gid, msg_id, first_chunk, nchunks), timeout=30)
    except Exception as e:
        print(f"[stream] cannot open {gid}/{msg_id}: {type(e).__name__}: {e}", flush=True)
        return jsonify({"error": "File bot ला उघडता येत नाही. Bot या group/channel मध्ये admin आहे का ते बघ. "
                                 "दुसऱ्या bot ने टाकलेल्या files साठी bot → 📦 Storage → "
                                 "Telegram user account login कर. (" + type(e).__name__ + ")"}), 502

    def generate():
        nonlocal agen
        pos, remaining, attempts = start, length, 0
        try:
            while remaining > 0:
                try:
                    if agen is None:
                        fc = pos // STREAM_CHUNK
                        nch = ((pos % STREAM_CHUNK) + remaining + STREAM_CHUNK - 1) // STREAM_CHUNK
                        agen = tgs(_stream_open(gid, msg_id, fc, nch), timeout=30)
                    cidx, skip, first = pos // STREAM_CHUNK, pos % STREAM_CHUNK, True
                    while remaining > 0:
                        raw = tgs(_stream_next(agen), timeout=STREAM_STALL_S)
                        _bridge_touch(gid, msg_id)
                        if raw is None:
                            break
                        want = _expected_chunk_len(cidx, size)
                        if len(raw) != want:
                            raise IOError(f"Telegram sent {len(raw)} bytes for chunk {cidx}, expected {want}")
                        cidx += 1
                        chunk = raw
                        if first:
                            chunk, first = chunk[skip:], False
                        chunk = chunk[:remaining]
                        if chunk:
                            pos += len(chunk)
                            remaining -= len(chunk)
                            attempts = 0               # made progress: a later hiccup gets a fresh set of retries
                            yield bytes(chunk)
                    if remaining <= 0:
                        return
                    raise IOError("telegram stream ended early")
                except Exception as e:
                    attempts += 1
                    print(f"[stream] retry {attempts}/4 {gid}/{msg_id} at byte {pos}: {type(e).__name__}: {e}", flush=True)
                    if agen is not None:
                        try:
                            tg(_stream_close(agen), timeout=10, cancel=True)
                        except Exception:
                            pass
                        agen = None
                    if attempts > 4:
                        print(f"[stream] giving up {gid}/{msg_id} at byte {pos}/{start + length}", flush=True)
                        return
                    time.sleep(min(1.5 * attempts, 6))
        finally:
            if agen is not None:
                try:
                    tg(_stream_close(agen), timeout=10, cancel=True)
                except Exception:
                    pass

    return Response(stream_with_context(generate()), status=status, headers=headers)

@app.route("/sendtobot/<int:msg_id>", methods=["POST"])
@require_api
def sendtobot(msg_id):
    """POST (not GET) so a malicious page can't trigger it via a link/img tag."""
    gid = req_group()
    if gid is None or not db_one("SELECT 1 FROM files WHERE group_id=? AND msg_id=?", (gid, msg_id)):
        return jsonify({"ok": False, "msg": "file not found in index"}), 404
    if not _owner_chat():
        return jsonify({"ok": False, "msg": "OWNER_CHAT_ID सेट नाही आणि bot मध्ये अजून कोणी login केलेलं नाही"}), 400

    async def _fwd():
        cl, msg = await _resolve_msg(gid, msg_id)
        if not msg:
            raise RuntimeError("file cannot be read")
        return await cl.forward_messages(
            chat_id=_owner_chat(),
            from_chat_id=gid,
            message_ids=msg.id,
        )
    try:
        tg(_fwd(), timeout=30)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500

# ── Login routes ───────────────────────────────────────────────────────────
@app.route("/login", methods=["GET", "POST"])
def login_page():
    if session.get("authenticated"):
        return redirect("/")
    ip = get_ip()
    if is_blocked(ip):
        return render_template_string(LOGIN_HTML,
            blocked=True, error=None, auth_bot_name=BOT_NAME, client_ip=ip)
    if request.method == "POST":
        pwd = request.form.get("password", "")
        if check_password(pwd):
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            return redirect("/")
        record_fail(ip)
        row = db_one("SELECT attempts FROM blocked_ips WHERE ip=?", (ip,))
        attempts = row["attempts"] if row else 1
        remaining = max(0, MAX_FAIL - attempts)
        if remaining == 0:
            return render_template_string(LOGIN_HTML,
                blocked=True, error=None, auth_bot_name=BOT_NAME, client_ip=ip)
        return render_template_string(LOGIN_HTML, blocked=False,
            error=f"❌ Wrong password. {remaining} attempt{'s' if remaining != 1 else ''} remaining.",
            auth_bot_name=BOT_NAME, client_ip=ip)
    return render_template_string(LOGIN_HTML,
        blocked=False, error=None, auth_bot_name=BOT_NAME, client_ip=ip)

@app.route("/bot_login")
def bot_login():
    if not BOT_NAME:
        return redirect("/login")
    db_exec("DELETE FROM login_tokens WHERE created_at < ?", (time.time() - 900,))
    if db_one("SELECT COUNT(*) AS c FROM login_tokens WHERE validated=0")["c"] >= 50:
        return Response("Too many pending login requests, try again in a few minutes.", status=429)
    token = secrets.token_urlsafe(32)
    db_exec("INSERT INTO login_tokens (token, created_at, ip, ua) VALUES (?, ?, ?, ?)",
            (token, time.time(), get_ip(), (request.headers.get("User-Agent", "") or "")[:200]))
    bot_url = f"https://t.me/{BOT_NAME}?start={token}"
    return render_template_string(BOT_LOGIN_HTML,
        token=token, bot_url=bot_url, auth_bot_name=BOT_NAME)

@app.route("/magic_login")
def magic_login():
    """One-time link sent by the bot to the owner: valid 5 min, works once."""
    token = request.args.get("t", "")
    n = db_exec("DELETE FROM login_tokens WHERE token=? AND validated=2 AND created_at>?",
                (token, time.time() - 300))
    if not n:
        return Response("❌ Link expired or already used. Send /start to the bot again.",
                        status=403, mimetype="text/plain")
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    unblock_ip(get_ip())
    return redirect("/")

@app.route("/check_token")
def check_token():
    """Polled by the browser that opened /bot_login. Once the owner approved
    the token in Telegram, THIS browser gets the session cookie."""
    token = request.args.get("t", "")
    row = db_one("SELECT validated, created_at FROM login_tokens WHERE token=?", (token,))
    if row and row["validated"] == 1 and time.time() - row["created_at"] < 300:
        session.clear()
        session.permanent = True
        session["authenticated"] = True
        unblock_ip(get_ip())
        db_exec("DELETE FROM login_tokens WHERE token=?", (token,))
        return jsonify({"ok": True})
    return jsonify({"ok": False})

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@app.route("/api/status")
@require_api
def api_status():
    gid = req_group()
    g = {"id": gid, "ver": 0, "last_check": 0, "last_new": 0}
    if gid is not None:
        g.update(ver=_group_ver.get(gid, 0), last_check=_last_check.get(gid, 0),
                 last_new=_last_new.get(gid, 0), error=_group_err.get(gid, ""))
        topics = db_one("SELECT COUNT(*) as c FROM topics WHERE group_id=?", (gid,))["c"]
        files = db_one("SELECT COUNT(*) as c FROM files WHERE group_id=?", (gid,))["c"]
        size = db_one("SELECT COALESCE(SUM(size), 0) as s FROM files WHERE group_id=?", (gid,))["s"]
    else:
        topics = files = size = 0
    return jsonify({
        "index": _index_status,
        "topics": topics,
        "files": files,
        "bytes": size,
        "all_files": db_one("SELECT COUNT(*) as c FROM files")["c"],
        "scan": _scan_progress.get(gid),
        "queued": gid in _queued,
        "queue_len": len(_queued),
        "tg_ready": _tg_ready.is_set(),
        "user_ready": _user_status["ready"], "user_error": _user_status["error"],
        "interval": get_poll_interval(),
        "min_interval": MIN_POLL, "max_interval": MAX_POLL,
        "group": g,
        "now": time.time(),
    })

@app.route("/api/debug")
@require_api
def api_debug():
    return jsonify({"counters": _dbg, "samples": _dbg_samples,
                    "known_topics": {str(g): len(t) for g, t in _topics.items()}})

@app.route("/api/diag")
@require_api
def api_diag():
    """One-click diagnosis of 'files show in All but not inside the topic folder'."""
    gid = req_group()
    if gid is None:
        return _no_group()
    g = db_one("SELECT title, is_forum FROM groups WHERE group_id=?", (gid,))
    return jsonify({
        "group": {"id": gid, "title": g["title"], "db_is_forum": g["is_forum"],
                  "effective_forum": _is_forum(gid) or _has_topics(gid)},
        "files_total": db_one("SELECT COUNT(*) AS c FROM files WHERE group_id=?", (gid,))["c"],
        "files_per_folder": [dict(r) for r in db_many(
            "SELECT topic_id, folder_path, COUNT(*) AS n FROM files WHERE group_id=? "
            "GROUP BY topic_id, folder_path ORDER BY n DESC LIMIT 60", (gid,))],
        "topics": [dict(r) for r in db_many(
            "SELECT topic_id, path, msg_count FROM topics WHERE group_id=? ORDER BY topic_id LIMIT 60", (gid,))],
        "counters": _dbg, "reply_samples": _reply_samples, "unknown_samples": _dbg_samples,
    })

# ── Backup API (for Hermes on Render, token auth, NOT the web login) ──────
# POST /hapi/backup/<name>   body = .tar.gz  -> uploaded to Telegram (topic folder BACKUP_TOPIC)
# GET  /hapi/backup/<name>   -> newest backup of <name>  (404 = none yet, 503 = index not ready)
# GET  /hapi/backups         -> JSON list
# Telegram holds the data, so a Koyeb/Render restart can never lose a backup.
BACKUP_TOKEN  = os.environ.get("BACKUP_TOKEN", "").strip()
BACKUP_TOPIC  = os.environ.get("BACKUP_TOPIC", "hermes-backup")
BACKUP_KEEP   = max(1, _env_int("BACKUP_KEEP", 5))
BACKUP_MAX_MB = _env_int("BACKUP_MAX_MB", 200)
BACKUP_GID    = _env_int("BACKUP_GROUP", 0) or LEGACY_GID
_BK_NAME      = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
_backup_lock  = threading.Lock()
_LIVE_BK_STATUS = {"state": "idle", "pc": "", "detail": "", "ts": 0, "last_file": "", "last_msg_id": 0}

def _resolve_backup_gid():
    if BACKUP_GID and db_one("SELECT 1 FROM groups WHERE group_id=?", (BACKUP_GID,)):
        return BACKUP_GID
    r = db_one("SELECT group_id FROM groups ORDER BY added_at LIMIT 1")
    return r["group_id"] if r else BACKUP_GID

def _bk_auth():
    """None if the bearer token is valid, else an error response."""
    h = request.headers.get("Authorization", "")
    tok = h[7:].strip() if h.startswith("Bearer ") else ""
    tok_env = os.environ.get("BACKUP_TOKEN", "").strip() or BACKUP_TOKEN
    if len(tok_env) < 16:
        return jsonify({"ok": False, "msg": "backup API disabled (set BACKUP_TOKEN)"}), 503
    a = hashlib.sha256(tok.encode()).digest()
    b = hashlib.sha256(tok_env.encode()).digest()
    if not hmac.compare_digest(a, b):
        time.sleep(1.5)                       # slow down guessing
        return jsonify({"ok": False, "msg": "unauthorized"}), 401
    return None

def _bk_rows(gid, name):
    """Backups of <name>, newest first."""
    rx = re.compile(rf"^{re.escape(name)}-\d{{8}}-\d{{6}}\.(?:tar\.gz|zip|bin)$")
    rows = db_many("SELECT msg_id, filename, size, topic_id FROM files WHERE group_id=? "
                   "AND topic_id=(SELECT topic_id FROM topics WHERE group_id=? AND name=? LIMIT 1) "
                   "ORDER BY msg_id DESC", (gid, gid, BACKUP_TOPIC))
    return [r for r in rows if rx.match(r["filename"])]

def _bk_topic(gid):
    """topic_id of the backup folder; creates the forum topic if it is missing."""
    r = db_one("SELECT topic_id FROM topics WHERE group_id=? AND name=?", (gid, BACKUP_TOPIC))
    if r:
        return r["topic_id"]
    row_g = db_one("SELECT is_forum FROM groups WHERE group_id=?", (gid,))
    if row_g and not row_g["is_forum"]:
        _save_topic(gid, 1, BACKUP_TOPIC)
        return 1
    async def _mk():
        import inspect                       # the raw field is `channel` in older layers, `peer` in newer ones
        _p = inspect.signature(tg_raw.functions.messages.CreateForumTopic.__init__).parameters
        _kw = {("peer" if "peer" in _p else "channel"): await _tg_client.resolve_peer(gid),
               "title": BACKUP_TOPIC, "random_id": _tg_client.rnd_id()}
        res = await _tg_client.invoke(tg_raw.functions.messages.CreateForumTopic(**_kw))
        for u in res.updates:
            m = getattr(u, "message", None)
            if m is not None and getattr(m, "id", None):
                return m.id
        raise RuntimeError("topic created but its id was not returned")
    try:
        tid = tg(_mk(), timeout=30)
    except Exception:
        tid = 1
    _save_topic(gid, tid, BACKUP_TOPIC)
    return tid

def _bk_ready():
    if not _tg_ready.is_set():
        return jsonify({"ok": False, "msg": "telegram not connected yet"}), 503
    gid = _resolve_backup_gid()
    if not gid or not db_one("SELECT 1 FROM groups WHERE group_id=?", (gid,)):
        return jsonify({"ok": False, "msg": "backup group not configured"}), 503
    return None

def _notify_owner_bk(text):
    chat_id = _owner_chat()
    if not chat_id or not _tg_ready.is_set():
        return
    async def _send():
        try:
            await _tg_client.send_message(chat_id, text)
        except Exception:
            pass
    try:
        asyncio.run_coroutine_threadsafe(_send(), _tg_loop)
    except Exception:
        pass


PC_FILE_MAX_MB = _env_int("PC_FILE_MAX_MB", 2000)
_topic_create_lock = threading.Lock()
_pc_upload_sem = threading.Semaphore(2)
_pc_Clients_warmed = set()
_pc_turn = [0]

async def _ensure_peer_warmed(cl, gid):
    key = (id(cl), gid)
    if key in _pc_Clients_warmed:
        return
    try:
        await cl.resolve_peer(gid)
        _pc_Clients_warmed.add(key)
        return
    except Exception:
        pass
    try:
        if cl is _tg_user:
            await _warm()
        await cl.get_chat(gid)
        _pc_Clients_warmed.add(key)
    except Exception:
        pass

def _get_or_create_folder_topic(gid, folder_path):
    """Finds or creates a Forum Topic matching the exact folder path (e.g. 'Desktop', 'Documents/MPSC/Notes')."""
    norm = _norm_path(folder_path or "PC-Backup")[:120] or "PC-Backup"
    with _topic_create_lock:
        r = db_one("SELECT topic_id FROM topics WHERE group_id=? AND path=? COLLATE NOCASE LIMIT 1", (gid, norm))
        if r and r["topic_id"] is not None:
            return r["topic_id"], norm
        row_g = db_one("SELECT is_forum FROM groups WHERE group_id=?", (gid,))
        if row_g and not row_g["is_forum"]:
            _save_topic(gid, 0, norm)
            return 0, norm
        async def _mk_topic():
            import inspect
            clients = [c for c in (_tg_user, _tg_client) if c is not None]
            for cl in clients:
                await _ensure_peer_warmed(cl, gid)
                for attempt in range(2):
                    try:
                        _p = inspect.signature(tg_raw.functions.messages.CreateForumTopic.__init__).parameters
                        _kw = {("peer" if "peer" in _p else "channel"): await cl.resolve_peer(gid),
                               "title": norm, "random_id": cl.rnd_id()}
                        res = await cl.invoke(tg_raw.functions.messages.CreateForumTopic(**_kw))
                        for u in getattr(res, "updates", []):
                            m = getattr(u, "message", None)
                            if m is not None and getattr(m, "id", None):
                                return m.id
                    except FloodWait as fw:
                        wait_s = int(getattr(fw, "value", getattr(fw, "x", 5)) or 5) + 1
                        if wait_s <= 15:
                            await asyncio.sleep(wait_s)
                            continue
                        break
                    except Exception as ex:
                        print(f"[pc-sync] CreateForumTopic via {type(cl).__name__} failed for {norm}: {ex}", flush=True)
                        break
            # Fallback if Telegram denies topic creation: use General topic (0) in Telegram, but still save folder path in DB
            return 0
        tid = tg(_mk_topic(), timeout=45)
        if tid > 0:
            _save_topic(gid, tid, norm)
        else:
            # Create a virtual topic entry so the folder still shows in Storage Browser even if posted in General
            vtid = -(abs(hash(norm)) % 90000000 + 1000)
            _save_topic(gid, vtid, norm)
            return vtid, norm
        return tid, norm

@app.route("/hapi/pc_check", methods=["POST"])
def hapi_pc_check():
    """Checks which files in a folder already exist in Storage (by folder_path, filename, and size)."""
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    d = request.get_json(silent=True) or {}
    gid = _resolve_backup_gid()
    folder = _norm_path(str(d.get("folder", "") or "PC-Backup"))[:120] or "PC-Backup"
    items = d.get("files") or []
    existing = {}
    for r in db_many("SELECT filename, size, msg_id FROM files WHERE group_id=? AND folder_path=? COLLATE NOCASE", (gid, folder)):
        existing[(r["filename"].lower(), int(r["size"] or 0))] = r["msg_id"]
    skip = []
    for it in items:
        nm = str(it.get("name", "")).strip()
        sz = int(it.get("size", 0) or 0)
        if (nm.lower(), sz) in existing:
            skip.append(nm)
    return jsonify({"ok": True, "folder": folder, "skip": skip})

@app.route("/hapi/pc_upload", methods=["POST", "PUT"])
def hapi_pc_upload():
    """Uploads one file AS-IT-IS into its exact folder Forum Topic so it can be viewed & downloaded directly in Storage."""
    import gzip as _gzip
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    folder_raw = request.args.get("folder") or request.headers.get("X-Folder-Path") or "PC-Backup"
    fname_raw  = request.args.get("name") or request.headers.get("X-File-Name") or "file"
    orig_size  = int(request.args.get("orig_size") or 0)
    is_gz      = request.args.get("gz") == "1" or request.headers.get("X-Backup-Gz") == "1"
    folder = _norm_path(str(folder_raw))[:120] or "PC-Backup"
    fname  = os.path.basename(str(fname_raw).replace("\\", "/")).strip()[:180] or "file"
    try:
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        length = 0
    if length <= 0:
        return jsonify({"ok": False, "msg": "empty file or missing Content-Length"}), 400
    if length > PC_FILE_MAX_MB * 1024 * 1024:
        return jsonify({"ok": False, "msg": f"file exceeds {PC_FILE_MAX_MB} MB limit"}), 413

    gid = _resolve_backup_gid()
    check_size = orig_size if orig_size > 0 else length
    # Check if exact same file (name + size) is already in this folder
    dup = db_one("SELECT msg_id FROM files WHERE group_id=? AND folder_path=? COLLATE NOCASE AND filename=? COLLATE NOCASE AND size=? LIMIT 1",
                 (gid, folder, fname, check_size))
    if dup and request.args.get("force") != "1":
        return jsonify({"ok": True, "skipped": True, "file": fname, "folder": folder, "msg_id": dup["msg_id"]})

    tmp_dir = os.path.join(TMP_DIR, f"pcup_{secrets.token_hex(6)}")
    os.makedirs(tmp_dir, exist_ok=True)
    safe_disk_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", fname) or "file"
    tmp_raw  = tmp_dir + ".gz"             # outside tmp_dir: cannot clash with the file name
    tmp_file = os.path.join(tmp_dir, safe_disk_name)
    inp, left = request.environ["wsgi.input"], length
    try:
        with open(tmp_raw if is_gz else tmp_file, "wb") as f:
            while left > 0:
                chunk = inp.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left > 0:
            return jsonify({"ok": False, "msg": f"upload stream incomplete ({left} bytes missing)"}), 400

        if is_gz:
            with _gzip.open(tmp_raw, "rb") as gzf, open(tmp_file, "wb") as out_f:
                total = 0
                while True:
                    block = gzf.read(1 << 20)
                    if not block:
                        break
                    total += len(block)
                    if total > PC_FILE_MAX_MB << 20:
                        return jsonify({"ok": False, "msg": f"file exceeds {PC_FILE_MAX_MB} MB limit"}), 413
                    out_f.write(block)
            try:
                os.unlink(tmp_raw)
            except OSError:
                pass

        real_size = os.path.getsize(tmp_file)
        if orig_size > 0 and real_size != orig_size:
            real_size = orig_size

        mime = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        tid, norm_folder = _get_or_create_folder_topic(gid, folder)
        _LIVE_BK_STATUS.update(state="uploading", detail=f"Uploading {norm_folder}/{fname} ({fmt_size(real_size)})", ts=time.time())

        async def _send_as_is(cur_tid):
            import inspect
            # Alternate between _tg_user and _tg_client if both exist, or fallback on FloodWait/error
            pool = [c for c in (_tg_user, _tg_client) if c is not None]
            if len(pool) > 1:
                _pc_turn[0] = (_pc_turn[0] + 1) % len(pool)
                if _pc_turn[0] == 1:
                    pool = [pool[1], pool[0]]

            min_flood_wait = 0
            last_ex = None
            for cl in pool:
                await _ensure_peer_warmed(cl, gid)
                sig_params = inspect.signature(cl.send_document).parameters
                for attempt in range(2):
                    try:
                        kw = dict(file_name=fname, caption=f"📁 {norm_folder}/{fname}")
                        if "force_document" in sig_params:
                            kw["force_document"] = True
                        if cur_tid and cur_tid > 1:
                            if "message_thread_id" in sig_params:
                                kw["message_thread_id"] = cur_tid
                            elif "reply_to_message_id" in sig_params:
                                kw["reply_to_message_id"] = cur_tid
                        m = await cl.send_document(gid, tmp_file, **kw)
                        if m is not None and getattr(m, "id", None):
                            return ("ok", m.id, cur_tid)
                    except FloodWait as fw:
                        wait_s = int(getattr(fw, "value", getattr(fw, "x", 15)) or 15) + 2
                        print(f"[pc-sync] FloodWait {wait_s}s on client for {fname}", flush=True)
                        if wait_s <= 12 and attempt == 0:
                            await asyncio.sleep(wait_s)
                            continue
                        if min_flood_wait == 0 or wait_s < min_flood_wait:
                            min_flood_wait = wait_s
                        break
                    except Exception as ex:
                        last_ex = ex
                        err_str = str(ex).upper()
                        if any(k in err_str for k in ("TOPIC_DELETED", "TOPIC_ID_INVALID", "MESSAGE_THREAD_INVALID", "TOPIC_CLOSED")) and cur_tid > 1:
                            db_exec("DELETE FROM topics WHERE group_id=? AND topic_id=?", (gid, cur_tid))
                            _topics.get(gid, {}).pop(cur_tid, None)
                            cur_tid = 0
                            continue
                        break
            if min_flood_wait > 0:
                return ("flood", min_flood_wait, cur_tid)
            raise RuntimeError(f"{type(last_ex).__name__}: {last_ex}" if last_ex else "Upload failed")

        with _pc_upload_sem:
            status_tag, val, final_tid = tg(_send_as_is(tid), timeout=50, cancel=True)

        if status_tag == "flood":
            # Return HTTP 200 with retry_after so backup.ps1 pauses cleanly on the PC without hitting Koyeb's 60s timeout!
            return jsonify({"ok": False, "retry_after": int(val), "msg": f"Telegram FloodWait {val}s"})

        mid = int(val)
        db_exec("""INSERT INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(group_id, msg_id, topic_id) DO UPDATE SET
                       folder_path=excluded.folder_path,
                       filename=excluded.filename,
                       size=excluded.size,
                       mime_type=excluded.mime_type""",
                (gid, mid, final_tid, norm_folder, fname, real_size, mime))
        _recount(gid, [final_tid])
        _changed(gid)
        global _snapshot_dirty
        _snapshot_dirty = True
        _LIVE_BK_STATUS.update(state="stored", detail=f"{norm_folder}/{fname} ({fmt_size(real_size)})", last_file=f"{norm_folder}/{fname}", last_msg_id=mid, ts=time.time())
        print(f"[pc-sync] stored as-is: {norm_folder}/{fname} ({real_size} bytes) topic={final_tid} msg={mid}", flush=True)
        return jsonify({"ok": True, "skipped": False, "file": fname, "folder": norm_folder, "topic_id": final_tid, "size": real_size, "msg_id": mid})
    except Exception as e:
        print(f"[pc-sync] upload failed for {folder}/{fname}: {e}", flush=True)
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {e}"}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            os.unlink(tmp_dir + ".gz")
        except OSError:
            pass


_PC_CHUNK_JOBS = {}
_PC_CHUNK_LOCK = threading.Lock()
PC_CHUNK_SIZE  = 8 * 1024 * 1024   # 8 MB per HTTP chunk (never triggers Koyeb/Cloudflare connection resets)

def _cleanup_stale_pc_jobs():
    now = time.time()
    with _PC_CHUNK_LOCK:
        stale = [k for k, v in _PC_CHUNK_JOBS.items() if now - v.get("ts", 0) > 3600 and v.get("state") != "sending"]
        for k in stale:
            j = _PC_CHUNK_JOBS.pop(k, None)
            if j and j.get("dir"):
                shutil.rmtree(j["dir"], ignore_errors=True)

@app.route("/hapi/pc_up_start", methods=["POST"])
def hapi_pc_up_start():
    """Starts a resumable 8 MB chunked upload for large files (e.g. 50 MB - 2000 MB PDFs/videos)."""
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    _cleanup_stale_pc_jobs()
    d = request.get_json(silent=True) or {}
    folder = _norm_path(str(d.get("folder", "") or "PC-Backup"))[:120] or "PC-Backup"
    fname  = os.path.basename(str(d.get("name", "") or "file").replace("\\", "/")).strip()[:180] or "file"
    size   = int(d.get("size", 0) or 0)
    if size <= 0:
        return jsonify({"ok": False, "msg": "invalid file size"}), 400
    if size > PC_FILE_MAX_MB * 1024 * 1024:
        return jsonify({"ok": False, "msg": f"file exceeds {PC_FILE_MAX_MB} MB limit"}), 413

    gid = _resolve_backup_gid()
    dup = db_one("SELECT msg_id FROM files WHERE group_id=? AND folder_path=? COLLATE NOCASE AND filename=? COLLATE NOCASE AND size=? LIMIT 1",
                 (gid, folder, fname, size))
    if dup and not d.get("force"):
        return jsonify({"ok": True, "skipped": True, "file": fname, "folder": folder, "msg_id": dup["msg_id"]})

    uid = secrets.token_hex(8)
    job_dir = os.path.join(TMP_DIR, f"pcchunk_{uid}")
    os.makedirs(job_dir, exist_ok=True)
    safe_disk_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", fname) or "file"
    file_path = os.path.join(job_dir, safe_disk_name)
    with open(file_path, "wb"):
        pass

    with _PC_CHUNK_LOCK:
        _PC_CHUNK_JOBS[uid] = {
            "id": uid,
            "lock": threading.Lock(),
            "gid": gid,
            "folder": folder,
            "fname": fname,
            "size": size,
            "written": 0,
            "tg_sent": 0,
            "flood_wait": 0,
            "state": "receiving",
            "err": "",
            "msg_id": 0,
            "dir": job_dir,
            "path": file_path,
            "ts": time.time(),
        }
    return jsonify({"ok": True, "skipped": False, "id": uid, "chunk": PC_CHUNK_SIZE})

@app.route("/hapi/pc_up_chunk", methods=["POST", "PUT"])
def hapi_pc_up_chunk():
    """Appends one 8 MB chunk to an active large-file upload job."""
    bad = _bk_auth()
    if bad:
        return bad
    uid = (request.args.get("id") or "").strip()
    try:
        off = int(request.args.get("off", "0"))
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        return jsonify({"ok": False, "msg": "bad offset or Content-Length"}), 400

    with _PC_CHUNK_LOCK:
        job = _PC_CHUNK_JOBS.get(uid)
    if not job:
        return jsonify({"ok": False, "msg": "upload job not found or expired"}), 404
    with job["lock"]:          # two requests with the same offset must not both append
        if job["state"] != "receiving":
            return jsonify({"ok": False, "msg": f"job is in state {job['state']}"}), 409
        if off != job["written"]:
            return jsonify({"ok": False, "written": job["written"], "msg": "offset mismatch"}), 409
        if length <= 0 or job["written"] + length > job["size"]:
            return jsonify({"ok": False, "msg": "invalid chunk size"}), 400

        inp, left = request.environ["wsgi.input"], length
        try:
            with open(job["path"], "ab") as f:
                while left > 0:
                    buf = inp.read(min(1 << 20, left))
                    if not buf:
                        break
                    f.write(buf)
                    left -= len(buf)
            if left > 0:
                # Truncate back to job["written"] so client retry from same offset stays clean
                with open(job["path"], "r+b") as f:
                    f.truncate(job["written"])
                return jsonify({"ok": False, "written": job["written"], "msg": "incomplete chunk stream"}), 400
            job["written"] += length
            job["ts"] = time.time()
            return jsonify({"ok": True, "written": job["written"]})
        except Exception as e:
            return jsonify({"ok": False, "msg": str(e)}), 500

def _start_async_tg_send(job):
    gid = job["gid"]
    folder = job["folder"]
    fname = job["fname"]
    real_size = job["size"]
    tmp_file = job["path"]

    def _worker_thread():
        try:
            mime = mimetypes.guess_type(fname)[0] or "application/octet-stream"
            tid, norm_folder = _get_or_create_folder_topic(gid, folder)
            job["folder"] = norm_folder
            job["ts"] = time.time()

            def _prog(current, total):
                job["tg_sent"] = int(current)
                job["ts"] = time.time()

            async def _send_big(cur_tid):
                import inspect
                pool = [c for c in (_tg_user, _tg_client) if c is not None]
                if len(pool) > 1:
                    _pc_turn[0] = (_pc_turn[0] + 1) % len(pool)
                    if _pc_turn[0] == 1:
                        pool = [pool[1], pool[0]]

                last_ex = None
                for cl in pool:
                    await _ensure_peer_warmed(cl, gid)
                    sig_params = inspect.signature(cl.send_document).parameters
                    for attempt in range(6):
                        try:
                            kw = dict(file_name=fname, caption=f"📁 {norm_folder}/{fname}", progress=_prog)
                            if "force_document" in sig_params:
                                kw["force_document"] = True
                            if cur_tid and cur_tid > 1:
                                if "message_thread_id" in sig_params:
                                    kw["message_thread_id"] = cur_tid
                                elif "reply_to_message_id" in sig_params:
                                    kw["reply_to_message_id"] = cur_tid
                            m = await cl.send_document(gid, tmp_file, **kw)
                            if m is not None and getattr(m, "id", None):
                                return m.id, cur_tid
                        except FloodWait as fw:
                            wait_s = int(getattr(fw, "value", getattr(fw, "x", 20)) or 20) + 2
                            job["flood_wait"] = wait_s
                            job["ts"] = time.time()
                            print(f"[pc-chunk] FloodWait {wait_s}s while sending {fname}", flush=True)
                            await asyncio.sleep(wait_s)
                            job["flood_wait"] = 0
                            continue
                        except Exception as ex:
                            last_ex = ex
                            err_str = str(ex).upper()
                            if any(k in err_str for k in ("TOPIC_DELETED", "TOPIC_ID_INVALID", "MESSAGE_THREAD_INVALID", "TOPIC_CLOSED")) and cur_tid > 1:
                                db_exec("DELETE FROM topics WHERE group_id=? AND topic_id=?", (gid, cur_tid))
                                _topics.get(gid, {}).pop(cur_tid, None)
                                cur_tid = 0
                                continue
                            if attempt < 3:
                                await asyncio.sleep(2 * (attempt + 1))
                                continue
                            break
                raise RuntimeError(f"{type(last_ex).__name__}: {last_ex}" if last_ex else "Telegram send failed")

            with _pc_upload_sem:
                mid, final_tid = tg(_send_big(tid), timeout=3600)

            db_exec("""INSERT INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(group_id, msg_id, topic_id) DO UPDATE SET
                           folder_path=excluded.folder_path,
                           filename=excluded.filename,
                           size=excluded.size,
                           mime_type=excluded.mime_type""",
                    (gid, mid, final_tid, norm_folder, fname, real_size, mime))
            _recount(gid, [final_tid])
            _changed(gid)
            global _snapshot_dirty
            _snapshot_dirty = True
            job["tg_sent"] = real_size
            job["msg_id"] = int(mid)
            job["state"] = "done"
            job["ts"] = time.time()
            _LIVE_BK_STATUS.update(state="stored", detail=f"{norm_folder}/{fname} ({fmt_size(real_size)})", last_file=f"{norm_folder}/{fname}", last_msg_id=mid, ts=time.time())
            print(f"[pc-chunk] stored big file: {norm_folder}/{fname} ({real_size} bytes) msg={mid}", flush=True)
        except Exception as e:
            job["state"] = "error"
            job["err"] = f"{type(e).__name__}: {e}"[:240]
            job["ts"] = time.time()
            print(f"[pc-chunk] failed {folder}/{fname}: {e}", flush=True)
        finally:
            shutil.rmtree(job["dir"], ignore_errors=True)

    threading.Thread(target=_worker_thread, daemon=True).start()

@app.route("/hapi/pc_up_finish", methods=["POST"])
def hapi_pc_up_finish():
    """Marks all chunks received and launches the background Telegram upload."""
    bad = _bk_auth()
    if bad:
        return bad
    d = request.get_json(silent=True) or {}
    uid = str(d.get("id") or request.args.get("id") or "").strip()
    with _PC_CHUNK_LOCK:
        job = _PC_CHUNK_JOBS.get(uid)
    if not job:
        return jsonify({"ok": False, "msg": "upload job not found"}), 404
    if job["written"] != job["size"]:
        return jsonify({"ok": False, "written": job["written"], "size": job["size"], "msg": "not all bytes received yet"}), 409
    with job["lock"]:          # start the Telegram upload exactly once
        if job["state"] == "receiving":
            job["state"] = "sending"
            job["ts"] = time.time()
            _start_async_tg_send(job)
    return jsonify({"ok": True, "state": job["state"]})

@app.route("/hapi/pc_up_status", methods=["GET"])
def hapi_pc_up_status():
    """Polls live Telegram upload progress for a chunked large-file job."""
    bad = _bk_auth()
    if bad:
        return bad
    uid = (request.args.get("id") or "").strip()
    with _PC_CHUNK_LOCK:
        job = _PC_CHUNK_JOBS.get(uid)
    if not job:
        return jsonify({"ok": False, "msg": "job not found"}), 404
    return jsonify({
        "ok": True,
        "state": job["state"],
        "written": job["written"],
        "tg_sent": job["tg_sent"],
        "size": job["size"],
        "flood_wait": job.get("flood_wait", 0),
        "msg_id": job.get("msg_id", 0),
        "err": job.get("err", ""),
    })

@app.route("/hapi/backup_status", methods=["GET", "POST"])
def hapi_backup_status():
    if request.method == "GET":
        return jsonify({"ok": True, "status": _LIVE_BK_STATUS, "topic": BACKUP_TOPIC})
    bad = _bk_auth()
    if bad:
        return bad
    d = request.get_json(silent=True) or {}
    state = str(d.get("state", "running"))[:32]
    pc = str(d.get("pc", "PC"))[:40]
    detail = str(d.get("detail", ""))[:200]
    _LIVE_BK_STATUS.update(state=state, pc=pc, detail=detail, ts=time.time())
    if state in ("started", "done"):
        ic = "🚀" if state == "started" else "✅"
        _notify_owner_bk(f"{ic} [PC Backup - {pc}] {detail}")
    return jsonify({"ok": True})

@app.route("/hapi/backup/<name>", methods=["POST", "PUT"])
def hapi_backup_put(name):
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    if not _BK_NAME.match(name):
        return jsonify({"ok": False, "msg": "bad name (A-Z a-z 0-9 _ . -, max 120)"}), 400
    try:
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        length = 0
    if length <= 0:
        return jsonify({"ok": False, "msg": "Content-Length required"}), 411
    if length > BACKUP_MAX_MB * 1024 * 1024:
        return jsonify({"ok": False, "msg": f"too large (max {BACKUP_MAX_MB} MB)"}), 413
    gid = _resolve_backup_gid()
    tmp = os.path.join(TMP_DIR, f"up_{secrets.token_hex(6)}")
    inp, left = request.environ["wsgi.input"], length     # MAX_CONTENT_LENGTH (1 MB) only guards normal requests
    try:
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = inp.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk); left -= len(chunk)
        if left > 0:
            return jsonify({"ok": False, "msg": "upload incomplete"}), 400
        with open(tmp, "rb") as f:
            magic = f.read(4)
        req_ext = (request.args.get("ext") or request.headers.get("X-Backup-Ext") or "").strip(".").lower()
        if magic[:2] == b"\x1f\x8b":
            ext, mime = "tar.gz", "application/gzip"
        elif magic[:2] == b"PK" or req_ext == "zip":
            ext, mime = "zip", "application/zip"
        else:
            ext, mime = (req_ext if req_ext in ("bin", "zip", "tar.gz", "7z") else "bin"), "application/octet-stream"
        clean_base = re.sub(r"\.(?:zip|tar\.gz|bin)$", "", name, flags=re.I)
        fname = f"{clean_base}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.{ext}"
        _LIVE_BK_STATUS.update(state="uploading", detail=f"Uploading {fname} ({length // 1048576} MB) to Telegram…", ts=time.time())
        with _backup_lock:
            tid = _bk_topic(gid)
            async def _up():
                kw = dict(file_name=fname, force_document=True, caption=f"💾 PC Backup: {fname} ({fmt_size(length)})")
                if tid and tid > 1:
                    kw["message_thread_id"] = tid
                m = await _tg_client.send_document(gid, tmp, **kw)
                return m.id
            mid = tg(_up(), timeout=900, cancel=True)
            trow = db_one("SELECT path FROM topics WHERE group_id=? AND topic_id=?", (gid, tid))
            folder_path = trow["path"] if trow else BACKUP_TOPIC
            db_exec("""INSERT OR IGNORE INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (gid, mid, tid, folder_path, fname, length, mime))
            old = [r["msg_id"] for r in _bk_rows(gid, clean_base)[BACKUP_KEEP:]]
            if old:                                           # keep only the newest BACKUP_KEEP
                try:
                    tg(_tg_client.delete_messages(gid, old), timeout=60)
                    for i in old:
                        db_exec("DELETE FROM files WHERE group_id=? AND msg_id=?", (gid, i))
                except Exception as e:
                    print(f"[backup] prune failed: {e}", flush=True)
            _recount(gid, [tid]); _changed(gid)
            global _snapshot_dirty
            _snapshot_dirty = True
        _LIVE_BK_STATUS.update(state="stored", detail=f"Latest backup saved: {fname} ({fmt_size(length)})", last_file=fname, last_msg_id=mid, ts=time.time())
        _notify_owner_bk(f"💾 PC Backup सेव्ह झाला!\n📄 {fname} ({fmt_size(length)})\n📁 Folder: {folder_path}")
        print(f"[backup] stored {fname} ({length} bytes) msg={mid}", flush=True)
        return jsonify({"ok": True, "file": fname, "folder": folder_path, "size": length, "msg_id": mid})
    except Exception as e:
        print(f"[backup] upload failed: {e}", flush=True)
        return jsonify({"ok": False, "msg": f"{type(e).__name__}: {e}"}), 500
    finally:
        try: os.unlink(tmp)
        except OSError: pass

@app.route("/hapi/backup/<name>", methods=["GET"])
def hapi_backup_get(name):
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    if not _BK_NAME.match(name):
        return jsonify({"ok": False, "msg": "bad name"}), 400
    if not _index_status.get("last_run"):          # never answer "none" while the index is still loading
        return jsonify({"ok": False, "msg": "index not ready yet — retry later"}), 503
    rows = _bk_rows(BACKUP_GID, name)
    if not rows:
        return jsonify({"ok": False, "msg": "no backup yet"}), 404
    r = rows[0]
    from flask import send_file
    path = cache_fill(BACKUP_GID, r["msg_id"], r["size"])
    if path:
        return send_file(path, mimetype="application/gzip", as_attachment=True,
                         download_name=r["filename"], max_age=0)
    tmp = os.path.join(TMP_DIR, f"bk_{secrets.token_hex(6)}")
    async def _dl():
        cl, msg = await _resolve_msg(BACKUP_GID, r["msg_id"])
        return bool(msg) and bool(await cl.download_media(msg, file_name=tmp))
    try:
        ok = tg(_dl(), timeout=600)
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)}), 500
    if not ok or not os.path.exists(tmp):
        return jsonify({"ok": False, "msg": "backup message not readable"}), 502
    def _gen():
        try:
            with open(tmp, "rb") as f:
                while True:
                    c = f.read(65536)
                    if not c:
                        break
                    yield c
        finally:
            try: os.unlink(tmp)
            except OSError: pass
    return Response(stream_with_context(_gen()), headers={
        "Content-Type": "application/gzip", "Content-Length": str(os.path.getsize(tmp)),
        "Content-Disposition": _content_disposition("attachment", r["filename"])})

@app.route("/hapi/backups")
def hapi_backups():
    bad = _bk_auth() or _bk_ready()
    if bad:
        return bad
    rows = db_many("SELECT msg_id, filename, size FROM files WHERE group_id=? AND topic_id="
                   "(SELECT topic_id FROM topics WHERE group_id=? AND name=? LIMIT 1) ORDER BY msg_id DESC",
                   (BACKUP_GID, BACKUP_GID, BACKUP_TOPIC))
    return jsonify({"ok": True, "index_ready": bool(_index_status.get("last_run")),
                    "backups": [dict(r) for r in rows]})

# ── Hooks used by Worker Hub (same bot, two update consumers) ─────────────
_STORAGE_CMDS = {"/login", "/userlogin", "/usercancel", "/userlogout", "/unblock", "/status"}

def bot_api_claims(u):
    """True if this raw Bot-API update (dict from getUpdates) is handled by the Pyrogram side of the bot.
    Worker Hub must ignore those, otherwise both would answer. Only called for logged-in admins."""
    try:
        cb = u.get("callback_query")
        if cb:
            return (cb.get("data") or "").split(":", 1)[0] in ("ul", "ok", "no")
        m = u.get("message")
        if not m:
            return False
        text = (m.get("text") or "").strip()
        uid = (m.get("from") or {}).get("id")
        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            cmd = cmd.split("@")[0].lower()
            if cmd == "/start":
                return bool(arg.strip())            # /start <token> = website login approval
            return cmd in _STORAGE_CMDS
        if uid in _login_state:                     # phone / OTP / 2FA password of the user-login conversation
            return True
        return text in ("🔓 Login", "👤 User Login")
    except Exception:
        return False

def _ram_text():
    try:
        rss = int([l for l in open("/proc/self/status") if l.startswith("VmRSS")][0].split()[1]) // 1024
    except Exception:
        return "?"
    lim = ""
    for f in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = int(open(f).read().strip())
            if 0 < v < 1 << 40:
                lim = f" / {v // 1048576} MB"
                break
        except Exception:
            pass
    return f"{rss} MB{lim}"

def status_text():
    topics_count = db_one("SELECT COUNT(*) as c FROM topics")["c"]
    files_count  = db_one("SELECT COUNT(*) as c FROM files")["c"]
    groups_count = db_one("SELECT COUNT(*) as c FROM groups")["c"]
    bot = f"@{_bot_info['username']} ({_bot_info['id']})" if _bot_info["id"] else "connecting…"
    return (f"🤖 Storage bot: {bot}\n👥 Groups: {groups_count}\n🗂 Topics indexed: {topics_count}\n📄 Files indexed: {files_count}\n"
            f"👤 User session: {'ON ' + _user_status['me'] if _user_status['ready'] else 'OFF'}\n"
            f"🧠 RAM: {_ram_text()}\n"
            f"🔄 Indexer: {_index_status['status']}\n⏱ Check every: {get_poll_interval()}s\n🌐 {WEB_URL}")

# ── Jinja filter ─────────────────────────────────────────────────────────
app.jinja_env.filters["urlencode"] = lambda s: urlquote(str(s), safe="")

# ── Admin Terminal (optional, OFF by default) ──────────────────────────────
# A real shell on this server, reachable from the browser. Anyone who learns TERMINAL_PASSWORD
# can run anything this process can — install software, read/change/delete any file, read every
# env var (so every secret in this app), reach the network this container can reach. This is the
# same power as SSH into the box, just reached through the website instead of a terminal app.
# It exists so you can fix things without a redeploy; it is not a general-purpose feature to leave
# open. Use a password you use nowhere else, and turn it off (unset the env var) when not needed.
TERMINAL_PASSWORD = os.environ.get("TERMINAL_PASSWORD", "").strip()
TERMINAL_ENABLED = bool(TERMINAL_PASSWORD)
if TERMINAL_PASSWORD and len(TERMINAL_PASSWORD) < 12:
    print("[security] TERMINAL_PASSWORD is shorter than 12 characters — terminal disabled", flush=True)
    TERMINAL_PASSWORD, TERMINAL_ENABLED = "", False
print(f"[term] admin terminal: {'ENABLED (/term) — protect TERMINAL_PASSWORD like root' if TERMINAL_ENABLED else 'disabled (set TERMINAL_PASSWORD to turn on)'}", flush=True)

TERM_IDLE = 1800          # auto-close the shell after this many seconds with no activity
TERM_BUF_MAX = 2_000_000  # keep at most this much unread output in memory
# A wrong TERMINAL_PASSWORD must NEVER lock the website login (is_blocked/record_fail is shared with
# /login and trips after MAX_FAIL=2) — so terminal attempts get their own, separate, in-memory limiter.
_term_fails = {}          # ip -> [timestamps of recent wrong attempts]
TERM_MAX_FAIL, TERM_FAIL_WINDOW, TERM_LOCK_SECS = 5, 600, 600

def _term_blocked(ip):
    hits = [t for t in _term_fails.get(ip, []) if time.time() - t < TERM_FAIL_WINDOW]
    if hits:
        _term_fails[ip] = hits
    else:
        _term_fails.pop(ip, None)            # no empty records left behind (RAM)
    return len(hits) >= TERM_MAX_FAIL and time.time() - hits[-TERM_MAX_FAIL] < TERM_LOCK_SECS

def _term_record_fail(ip):
    if len(_term_fails) > 2000:              # hard cap: forget expired records
        for k in [k for k, v in list(_term_fails.items()) if not v or time.time() - v[-1] > TERM_FAIL_WINDOW]:
            _term_fails.pop(k, None)
    _term_fails.setdefault(ip, []).append(time.time())
_term = {"proc": None, "fd": None, "pid": 0, "buf": bytearray(), "off": 0, "last": 0, "opened_by": ""}
_term_lock = threading.Lock()
_term_cond = threading.Condition(_term_lock)

def _term_unlocked():
    """The shell is only usable by a browser session that entered TERMINAL_PASSWORD (not just the website
    password), and only for TERM_IDLE seconds after that."""
    t = session.get("term_ok") or 0
    return bool(TERMINAL_ENABLED and t and time.time() - t < 12 * 3600)

def _term_alive():
    return _term["proc"] is not None and _term["proc"].poll() is None

def _term_reader(fd, proc):
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        with _term_cond:
            if _term["fd"] != fd:          # a newer session replaced this one
                break
            _term["buf"].extend(chunk)
            _term["last"] = time.time()
            if len(_term["buf"]) > TERM_BUF_MAX:
                drop = len(_term["buf"]) - TERM_BUF_MAX // 2
                del _term["buf"][:drop]
                _term["off"] += drop
            _term_cond.notify_all()
    _term_close(expect_fd=fd)

def _term_close(expect_fd=None):
    with _term_cond:
        if expect_fd is not None and _term["fd"] != expect_fd:
            return
        proc, fd = _term["proc"], _term["fd"]
        _term["proc"] = _term["fd"] = None
        _term_cond.notify_all()
    if proc is not None:
        try:
            os.killpg(_term_pid_of(proc), signal.SIGKILL)
        except Exception:
            pass
    if fd is not None:
        try:
            os.close(fd)
        except Exception:
            pass

def _term_pid_of(proc):
    return proc.pid

def _term_start(who):
    with _term_cond:
        if _term_alive():
            return
        master, slave = pty.openpty()
        env = dict(os.environ, TERM="xterm-256color")
        cwd = "/app" if os.path.isdir("/app") else os.getcwd()
        proc = subprocess.Popen(["/bin/bash", "-l"], stdin=slave, stdout=slave, stderr=slave,
                                env=env, cwd=cwd, preexec_fn=os.setsid, close_fds=True)
        os.close(slave)
        _term["proc"], _term["fd"], _term["pid"] = proc, master, proc.pid
        _term["buf"], _term["off"], _term["opened_by"], _term["last"] = bytearray(), 0, who, time.time()
    threading.Thread(target=_term_reader, args=(master, proc), daemon=True, name="term_reader").start()
    print(f"[term] ⚠ shell opened by {who}", flush=True)
    try:
        if _tg_ready.is_set() and _tg_client is not None and _owner_chat():
            tg(_tg_client.send_message(_owner_chat(),
               f"⚠️ **Server terminal उघडलं**\n👤 {_clean(who)}\n\n"
               "तू हे केलं नसेल, तर लगेच website आणि TERMINAL_PASSWORD दोन्ही बदल."), timeout=10)
    except Exception as e:
        print(f"[term] notify failed: {e}", flush=True)

def run_term_reaper():
    _low_priority()
    while True:
        time.sleep(30)
        if _term_alive() and time.time() - _term["last"] > TERM_IDLE:
            print("[term] idle timeout — closing shell", flush=True)
            _term_close()
        for _uid in [u for u, s in list(_login_state.items()) if time.time() - s.get("ts", 0) > LOGIN_TTL]:
            try:
                tg(_login_cleanup(_uid), timeout=15)      # disconnect the abandoned client, free its RAM
            except Exception:
                _login_state.pop(_uid, None)

TERM_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Server Terminal</title>
<link rel="stylesheet" href="/term/assets/xterm.css">
<style>
*{box-sizing:border-box;margin:0}html,body{height:100%;background:#0d1117}
body{display:flex;flex-direction:column;font:14px system-ui,sans-serif;color:#e6edf3;overflow:hidden}
#bar{display:flex;align-items:center;gap:10px;padding:8px 14px;background:#161b22;border-bottom:1px solid #30363d;flex:none}
#bar b{flex:1}
#bar button{background:#21262d;color:#e6edf3;border:1px solid #30363d;border-radius:6px;padding:6px 12px;cursor:pointer;font:inherit}
#bar button:hover{background:#30363d}
#warn{background:#3d1a1a;border-bottom:1px solid #7d2d2d;color:#f87171;padding:6px 14px;font-size:12.5px;flex:none}
#gate{position:fixed;inset:0;background:#0d1117ee;display:flex;align-items:center;justify-content:center;z-index:5}
#gate[hidden]{display:none}
#gate .card{background:#161b22;border:1px solid #30363d;border-radius:12px;padding:2rem 2.5rem;width:100%;max-width:380px}
#gate input{width:100%;padding:.7rem 1rem;background:#0d1117;border:1px solid #30363d;border-radius:8px;color:#e6edf3;margin:.6rem 0;font-size:1rem}
#gate button{width:100%;padding:.75rem;border:none;border-radius:8px;background:#238636;color:#fff;font-weight:600;cursor:pointer}
#gate .err{color:#f87171;font-size:.85rem;min-height:1.2em;margin-top:.3rem}
#term{flex:1;min-height:0;padding:6px}
</style></head><body>
<div id="warn">⚠️ हा server वरचा खरा shell आहे — इथे चालवलेला प्रत्येक command थेट server वर चालतो. विश्वास नसलेलं काही चालवू नकोस.</div>
<div id="bar"><b>💻 Server Terminal</b><button id="stop">⏻ Stop shell</button></div>
<div id="term"></div>
<div id="gate"><div class="card"><div style="text-align:center;font-size:2rem">🔒</div>
<h2 style="text-align:center;color:#58a6ff;margin:.4rem 0 1rem">Terminal password</h2>
<input id="pw" type="password" placeholder="TERMINAL_PASSWORD" autocomplete="off" autofocus>
<button id="go">Open shell</button><div class="err" id="err"></div></div></div>
<script src="/term/assets/xterm.js"></script>
<script src="/term/assets/addon-fit.js"></script>
<script>
(() => {
'use strict';
const term = new Terminal({cursorBlink: true, fontSize: 14, fontFamily: 'ui-monospace,Consolas,monospace',
  theme: {background: '#0d1117', foreground: '#e6edf3'}});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('term'));
let since = 0, alive = false, polling = false;
const b64e = s => btoa(String.fromCharCode(...new TextEncoder().encode(s)));
const b64d = s => new TextDecoder().decode(Uint8Array.from(atob(s), c => c.charCodeAt(0)));
async function api(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Requested-With': 'fetch'}, body: JSON.stringify(body || {})});
  let d = {}; try { d = await r.json(); } catch (e) {}
  return r.status === 401 ? (location.href = '/login', d) : d;
}
async function poll() {
  if (polling) return; polling = true;
  while (alive) {
    try {
      const r = await fetch('/api/term/poll?since=' + since, {headers: {'X-Requested-With': 'fetch'}});
      if (r.status === 401) { location.href = '/login'; return; }
      const d = await r.json();
      if (d.data) { term.write(b64d(d.data)); since = d.next; }
      if (!d.alive) { alive = false; term.write('\r\n\x1b[31m[session closed]\x1b[0m\r\n'); setTimeout(showGate, 1200); }
    } catch (e) { await new Promise(res => setTimeout(res, 2000)); }
  }
  polling = false;
}
term.onData(data => { if (alive) api('/api/term/write', {data: b64e(data)}); });
function sendResize() { try { fit.fit(); } catch (e) {} if (alive) api('/api/term/resize', {rows: term.rows, cols: term.cols}); }
window.addEventListener('resize', sendResize);
document.getElementById('stop').onclick = () => { api('/api/term/stop'); alive = false; location.reload(); };
function showGate() { document.getElementById('gate').hidden = false; document.getElementById('pw').focus(); }
function hideGate() { document.getElementById('gate').hidden = true; }
document.getElementById('go').onclick = async () => {
  const pw = document.getElementById('pw').value, err = document.getElementById('err'), go = document.getElementById('go');
  err.textContent = ''; go.disabled = true; go.textContent = 'Opening…';
  const r = await api('/api/term/start', {password: pw});
  go.disabled = false; go.textContent = 'Open shell';
  if (!r.ok) { err.textContent = '❌ ' + (r.msg || 'failed'); return; }
  document.getElementById('pw').value = '';
  hideGate(); since = 0; alive = true; term.clear(); sendResize(); poll();
};
document.getElementById('pw').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('go').click(); });
showGate();
})();
</script>
</body></html>"""

@app.route("/term")
@require_auth
def term_page():
    if not TERMINAL_ENABLED:
        return Response("Terminal disabled — set TERMINAL_PASSWORD (12+ chars) to turn it on.",
                        status=404, mimetype="text/plain")
    resp = Response(TERM_HTML, mimetype="text/html")
    # xterm.js is bundled in term_assets/ and served below — no CDN, so this stays same-origin only.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'self'")
    return resp

_TERM_ASSETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "term_assets")
_TERM_ASSETS = {"xterm.js": "application/javascript", "xterm.css": "text/css",
                "addon-fit.js": "application/javascript"}

@app.route("/term/assets/<name>")
def term_assets(name):
    if name not in _TERM_ASSETS:
        return Response(status=404)
    from flask import send_from_directory
    return send_from_directory(_TERM_ASSETS_DIR, name, mimetype=_TERM_ASSETS[name], max_age=86400)

@app.route("/api/term/start", methods=["POST"])
@require_api
def api_term_start():
    if not TERMINAL_ENABLED:
        return jsonify({"ok": False, "msg": "Terminal बंद आहे (TERMINAL_PASSWORD सेट नाही)"}), 404
    d = request.get_json(silent=True) or {}
    pw = str(d.get("password") or "")
    ip = get_ip()
    if _term_blocked(ip):
        return jsonify({"ok": False, "msg": "या IP वरून खूप चुकीचे terminal password प्रयत्न झाले — "
                                            "10 मिनिटं थांब (हे website login ला अडवत नाही)"}), 429
    if not hmac.compare_digest(pw.encode(), TERMINAL_PASSWORD.encode()):
        _term_record_fail(ip)
        time.sleep(1)
        return jsonify({"ok": False, "msg": "चुकीचा terminal password"}), 403
    _term_start(f"{ip} (web session)")
    session["term_ok"] = time.time()          # THIS browser session proved it knows TERMINAL_PASSWORD
    return jsonify({"ok": True, "alive": _term_alive()})

@app.route("/api/term/poll")
@require_api
def api_term_poll():
    if not TERMINAL_ENABLED:
        return jsonify({"ok": False}), 404
    if not _term_unlocked():
        return jsonify({"ok": False, "msg": "terminal locked"}), 403
    try:
        since = int(request.args.get("since", 0))
    except ValueError:
        since = 0
    deadline = time.time() + 25
    with _term_cond:
        while time.time() < deadline:
            total = _term["off"] + len(_term["buf"])
            if total > since or not _term_alive():
                break
            _term_cond.wait(timeout=1)
        start = max(0, since - _term["off"])
        data = bytes(_term["buf"][start:])
        newoff = _term["off"] + len(_term["buf"])
        alive = _term_alive()
    return jsonify({"ok": True, "data": _b64.b64encode(data).decode(), "next": newoff, "alive": alive})

@app.route("/api/term/write", methods=["POST"])
@require_api
def api_term_write():
    if not TERMINAL_ENABLED or not _term_alive():
        return jsonify({"ok": False}), 409
    if not _term_unlocked():
        return jsonify({"ok": False, "msg": "terminal locked"}), 403
    d = request.get_json(silent=True) or {}
    try:
        data = _b64.b64decode(d.get("data") or "")
    except Exception:
        return jsonify({"ok": False}), 400
    try:
        os.write(_term["fd"], data)
    except OSError:
        return jsonify({"ok": False}), 409
    _term["last"] = time.time()
    return jsonify({"ok": True})

@app.route("/api/term/resize", methods=["POST"])
@require_api
def api_term_resize():
    if not TERMINAL_ENABLED or not _term_alive():
        return jsonify({"ok": False}), 409
    if not _term_unlocked():
        return jsonify({"ok": False, "msg": "terminal locked"}), 403
    d = request.get_json(silent=True) or {}
    try:
        rows, cols = max(1, int(d.get("rows", 24))), max(1, int(d.get("cols", 80)))
        fcntl.ioctl(_term["fd"], termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        return jsonify({"ok": False}), 400
    return jsonify({"ok": True})

@app.route("/api/term/stop", methods=["POST"])
@require_api
def api_term_stop():
    if not _term_unlocked():
        return jsonify({"ok": False, "msg": "terminal locked"}), 403
    _term_close()
    return jsonify({"ok": True})

# ── Main ──────────────────────────────────────────────────────────────────
_bg_started = False
try:                                  # "Machines": PC-style file manager for every SSH terminal on the tailnet (see machines.py)
    import machines
    machines.register(app, require_auth, require_api)
except Exception as _e:
    print(f"[machines] disabled: {_e}", flush=True)


# ── Rclone-like Token Backup & Restore Routes ────────────────────────────────
def _extract_request_token(token_str=None):
    if token_str:
        return token_str.strip()
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        return h[7:].strip()
    return (request.args.get("token") or request.form.get("token") or "").strip()

_SYNC_WAKE = threading.Event()
_EXT_OK = re.compile(r"^[A-Za-z0-9]{1,8}(\.[A-Za-z0-9]{1,8}){0,2}$")
# One Telegram document may be ~2000 MiB; stay a bit below. Files <= this go up byte-for-byte as ONE document;
# bigger ones are cut into fixed-size parts (….p001, .p002) that restore stitches back together exactly.
PART_BYTES = max(64, _env_int("TOKEN_PART_MB", 1990)) << 20

def _bad_token():
    time.sleep(1.0)                                   # slow down token guessing
    return jsonify({"ok": False, "msg": "invalid or missing token"}), 401

def _safe_name(name, default="backup.bin"):
    n = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename((name or "").replace("\\", "/")))[:100].lstrip(".")
    return n or default

class _BkUpload:
    """Receives one backup (any number of chunks), cutting it into <= PART_BYTES part files on the fly
    (no second copy on disk) while computing SHA-256 / MD5 of the WHOLE stream."""
    def __init__(self, tok_info, orig):
        self.id = secrets.token_urlsafe(12)
        self.token, self.tname = tok_info["token"], tok_info["name"]
        self.limit = int(tok_info["limit_mb"]) << 20
        self.orig = orig
        self.dir = os.path.join(token_manager.CACHE_DIR, self.token)
        os.makedirs(self.dir, exist_ok=True)
        stamp = time.strftime('%Y%m%d_%H%M%S', time.gmtime())
        fname, n = f"{stamp}_{orig}", 1
        while (os.path.exists(os.path.join(self.dir, fname)) or os.path.exists(os.path.join(self.dir, fname + ".p001"))
               or any(u.fname == fname for u in _UPLOADS.values())):
            fname, n = f"{stamp}_{n}_{orig}", n + 1
        self.fname = fname
        self.parts, self.size, self.fh = [], 0, None
        self.sha, self.md5 = hashlib.sha256(), hashlib.md5()
        self.lock, self.ts = threading.Lock(), time.time()

    def _open_next(self):
        if self.fh:
            self.fh.close()
        path = os.path.join(self.dir, f"{self.fname}.p{len(self.parts) + 1:03d}.part")
        self.fh = open(path, "wb")
        self.parts.append({"path": path, "size": 0})

    def write(self, data):
        mv = memoryview(data)
        while len(mv):
            if not self.parts or self.parts[-1]["size"] >= PART_BYTES:
                self._open_next()
            piece = mv[:PART_BYTES - self.parts[-1]["size"]]
            self.fh.write(piece)
            self.parts[-1]["size"] += len(piece)
            mv = mv[len(piece):]
        self.size += len(data)
        self.sha.update(data); self.md5.update(data)
        self.ts = time.time()

    def discard(self):
        try:
            if self.fh: self.fh.close()
        except OSError:
            pass
        for p in self.parts:
            try: os.unlink(p["path"])
            except OSError: pass
        self.parts = []

    def finalize(self):
        if self.fh:
            self.fh.close(); self.fh = None
        n, out = len(self.parts), []
        for i, p in enumerate(self.parts, 1):
            name = self.fname if n == 1 else f"{self.fname}.p{i:03d}"
            final = os.path.join(self.dir, name)
            os.replace(p["path"], final)
            out.append({"name": name, "size": p["size"], "path": final})
        return out

_UPLOADS = {}
_UPLOADS_LOCK = threading.Lock()

def _reap_uploads(max_age=6 * 3600):
    now = time.time()
    with _UPLOADS_LOCK:
        for uid in [k for k, u in _UPLOADS.items() if now - u.ts > max_age]:
            _UPLOADS.pop(uid).discard()
            print(f"[rclone] stale upload {uid} removed", flush=True)

def _disk_free():
    try:
        return shutil.disk_usage(token_manager.CACHE_DIR).free
    except OSError:
        return 1 << 60

def _finish_upload(up, want_sha=None, want_md5=None):
    """Validate + store; returns (json, status)."""
    if up.size <= 0:
        up.discard()
        return jsonify({"ok": False, "msg": "empty upload"}), 400
    sha, md5 = up.sha.hexdigest(), up.md5.hexdigest()
    if (want_sha and want_sha.lower() != sha) or (want_md5 and want_md5.lower() != md5):
        up.discard()
        return jsonify({"ok": False, "msg": "hash mismatch — data corrupted in transit, upload again",
                        "server_sha256": sha, "server_md5": md5}), 422
    parts = up.finalize()
    entry = token_manager.record_backup(up.token, up.fname, up.size, parts, sha256=sha, md5=md5, orig_name=up.orig)
    token_manager.check_and_clean_disk()
    _SYNC_WAKE.set()                                   # upload to Telegram soon (not only every 10 min)
    return jsonify({"ok": True, "token_name": up.tname, "filename": up.fname, "orig_name": up.orig, "size": up.size,
                    "parts": len(parts), "sha256": sha, "md5": md5,
                    "msg": f"Backup received ({up.size // 1048576} MB, {len(parts)} part(s)); queued for Telegram sync."}), 200

# ── one-shot upload (curl -T file …) ────────────────────────────────────
@app.route("/hapi/rclone/backup/<token_str>", methods=["POST", "PUT"])
@app.route("/hapi/rclone/backup", methods=["POST", "PUT"])
def hapi_rclone_backup(token_str=None):
    tok_info = token_manager.get_token(_extract_request_token(token_str))
    if not tok_info:
        return _bad_token()
    try:
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        length = 0
    if length <= 0:
        return jsonify({"ok": False, "msg": "Content-Length required (for streams / very big files use the tgbak client)"}), 411
    if length > (int(tok_info["limit_mb"]) << 20):
        return jsonify({"ok": False, "msg": f"backup size ({length // 1048576} MB) exceeds token limit of {tok_info['limit_mb']} MB"}), 413
    if not token_manager.ensure_room(length):
        return jsonify({"ok": False, "msg": "not enough free disk space on the server (old cache could not be cleared)"}), 507

    ext = (request.args.get("ext") or request.headers.get("X-Backup-Ext") or "tar.gz").strip(".")
    if not _EXT_OK.match(ext):                         # ext comes from the client → whitelist (path traversal)
        ext = "tar.gz"
    orig = _safe_name(request.args.get("name") or request.headers.get("X-Backup-Name") or f"backup_{tok_info['name']}.{ext}")
    up = _BkUpload(tok_info, orig)
    inp, left = request.environ["wsgi.input"], length
    try:
        while left > 0:
            chunk = inp.read(min(1 << 20, left))
            if not chunk:
                break
            up.write(chunk)
            left -= len(chunk)
        if left > 0:
            up.discard()
            return jsonify({"ok": False, "msg": "upload incomplete"}), 400
        return _finish_upload(up, request.headers.get("X-Backup-SHA256"), request.headers.get("X-Backup-MD5"))
    except Exception as e:
        up.discard()
        print(f"[rclone_backup] upload error for {tok_info['name']}: {e}", flush=True)
        return jsonify({"ok": False, "msg": str(e)}), 500

# ── resumable chunked upload (used by the tgbak client: any size, streams, survives proxy limits) ──
def _get_upload(uid, tok_info):
    with _UPLOADS_LOCK:
        up = _UPLOADS.get(uid)
    return up if up and up.token == tok_info["token"] else None

@app.route("/hapi/rclone/upload/start", methods=["POST"])
def hapi_rclone_upload_start():
    tok_info = token_manager.get_token(_extract_request_token())
    if not tok_info:
        return _bad_token()
    d = request.get_json(silent=True) or {}
    try:
        declared = int(d.get("size") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared and declared > (int(tok_info["limit_mb"]) << 20):
        return jsonify({"ok": False, "msg": f"size {declared // 1048576} MB exceeds token limit of {tok_info['limit_mb']} MB "
                                            f"(admin can raise it: /setlimit {tok_info['name']} <MB>)"}), 413
    if declared and not token_manager.ensure_room(declared):
        return jsonify({"ok": False, "msg": "not enough free disk space on the server (old cache could not be cleared)"}), 507
    _reap_uploads()
    up = _BkUpload(tok_info, _safe_name(d.get("name")))
    with _UPLOADS_LOCK:
        _UPLOADS[up.id] = up
    return jsonify({"ok": True, "id": up.id, "offset": 0, "filename": up.fname, "part_mb": PART_BYTES >> 20})

@app.route("/hapi/rclone/upload/<uid>", methods=["PUT", "GET"])
def hapi_rclone_upload_chunk(uid):
    tok_info = token_manager.get_token(_extract_request_token())
    if not tok_info:
        return _bad_token()
    up = _get_upload(uid, tok_info)
    if not up:
        return jsonify({"ok": False, "msg": "unknown or expired upload id — start again"}), 404
    if request.method == "GET":
        return jsonify({"ok": True, "offset": up.size})
    try:
        offset = int(request.args.get("offset", "-1"))
        length = int(request.headers.get("Content-Length", "0"))
    except ValueError:
        return jsonify({"ok": False, "msg": "bad offset/length"}), 400
    if length <= 0:
        return jsonify({"ok": False, "msg": "Content-Length required"}), 411
    with up.lock:
        if offset != up.size:                           # client resyncs from the returned offset
            return jsonify({"ok": False, "msg": "offset mismatch", "offset": up.size}), 409
        if up.size + length > up.limit:
            up.discard()
            with _UPLOADS_LOCK: _UPLOADS.pop(uid, None)
            return jsonify({"ok": False, "msg": f"exceeds token limit of {tok_info['limit_mb']} MB"}), 413
        if not token_manager.ensure_room(length, min_free=64 << 20):
            return jsonify({"ok": False, "msg": "not enough free disk space on the server (old cache could not be cleared)"}), 507
        inp, left, start_size = request.environ["wsgi.input"], length, up.size
        try:
            while left > 0:
                chunk = inp.read(min(1 << 20, left))
                if not chunk:
                    break
                up.write(chunk)
                left -= len(chunk)
        except Exception as e:
            print(f"[rclone_chunk] {e}", flush=True)
        if left > 0:                                    # short body: tell the client where we really are
            return jsonify({"ok": False, "msg": "short chunk", "offset": up.size}), 409
        return jsonify({"ok": True, "offset": up.size})

@app.route("/hapi/rclone/upload/<uid>/finish", methods=["POST"])
def hapi_rclone_upload_finish(uid):
    tok_info = token_manager.get_token(_extract_request_token())
    if not tok_info:
        return _bad_token()
    up = _get_upload(uid, tok_info)
    if not up:
        return jsonify({"ok": False, "msg": "unknown or expired upload id — start again"}), 404
    d = request.get_json(silent=True) or {}
    with up.lock:
        if d.get("size") and int(d["size"]) != up.size:
            return jsonify({"ok": False, "msg": "size mismatch", "offset": up.size}), 409
        if _UPLOADS.get(uid) is not up:          # a parallel finish / abort already took it
            return jsonify({"ok": False, "msg": "unknown or expired upload id — start again"}), 404
        with _UPLOADS_LOCK: _UPLOADS.pop(uid, None)
        return _finish_upload(up, d.get("sha256"), d.get("md5"))

@app.route("/hapi/rclone/upload/<uid>/abort", methods=["POST"])
def hapi_rclone_upload_abort(uid):
    tok_info = token_manager.get_token(_extract_request_token())
    if not tok_info:
        return _bad_token()
    up = _get_upload(uid, tok_info)
    if up:
        with _UPLOADS_LOCK: _UPLOADS.pop(uid, None)
        up.discard()
    return jsonify({"ok": True})

# ── list / restore ──────────────────────────────────────────────────────
@app.route("/hapi/rclone/list/<token_str>", methods=["GET"])
@app.route("/hapi/rclone/list", methods=["GET"])
def hapi_rclone_list(token_str=None):
    tok_info = token_manager.get_token(_extract_request_token(token_str))
    if not tok_info:
        return _bad_token()
    return jsonify({"ok": True, "name": tok_info["name"], "limit_mb": tok_info["limit_mb"],
                    "backups": [{"filename": b["filename"], "orig_name": b.get("orig_name") or b["filename"],
                                 "size": b["size"], "time": b["timestamp"], "parts": len(b["parts"]),
                                 "sha256": b.get("sha256", ""), "md5": b.get("md5", ""),
                                 "on_telegram": b["tg_synced"], "on_disk": b["on_disk"], "lost": b["tg_lost"]}
                                for b in reversed(tok_info["backups"])]})

# ── Restore engine: serve from disk if the part is there, otherwise start pulling it from Telegram onto the
#    server disk RIGHT NOW and stream the growing file to the user (first bytes arrive in seconds; the download
#    keeps going even if the user's connection drops, so a resume continues from disk). Nothing is lost by a
#    server restart: every synced part is still in Telegram.
_DLS, _DLS_LOCK = {}, threading.Lock()

def _local_part(p):
    path = p.get("path")
    return path if path and os.path.exists(path) else None

def _exs(ex):
    return f"{type(ex).__name__}: {ex}" if str(ex) else f"{type(ex).__name__} (timeout / no answer from Telegram)"

DL_ATTEMPTS = max(1, _env_int("PART_DL_ATTEMPTS", 4))

def _part_dl_worker(tok, fname, p, st):
    """Telegram -> server disk. Up to DL_ATTEMPTS tries; a retry RESUMES at the last whole 1 MiB chunk. Every problem is
    written to the server log AND to the token's restore history (visible in the bot)."""
    t0 = time.time()
    try:
        n_chunks = (p["size"] + STREAM_CHUNK - 1) // STREAM_CHUNK
        for attempt in range(1, DL_ATTEMPTS + 1):
            agen = None
            try:
                if not _tg_ready.wait(60):
                    raise IOError("Telegram client is not connected yet (server just started?)")
                gid = _resolve_backup_gid()
                first = st["written"] // STREAM_CHUNK
                if first and not os.path.exists(st["tmp"]):
                    first = 0
                st["written"] = first * STREAM_CHUNK
                agen = tg(_stream_open(gid, p["tg_msg_id"], first, n_chunks - first), timeout=60)
                got_first = False
                with open(st["tmp"], "r+b" if first else "wb") as f:
                    f.seek(st["written"]); f.truncate()
                    while st["written"] < p["size"]:
                        chunk = tg(_stream_next(agen), timeout=90)
                        if chunk is None:
                            break
                        chunk = chunk[:p["size"] - st["written"]]
                        f.write(chunk); f.flush()
                        st["written"] += len(chunk)
                        st["ts"] = time.time()
                        if not got_first:
                            got_first = True
                            if attempt > 1 or time.time() - t0 > 20:
                                token_manager.restore_note(tok, f"Telegram answered after {time.time() - t0:.0f}s "
                                                                f"(part {p['name']}, attempt {attempt})", persist=False)
                if st["written"] != p["size"]:
                    raise IOError(f"short download ({st['written']} of {p['size']} bytes)")
                break
            except Exception as ex:
                msg = (f"Telegram->server download of {p['name']} failed at {st['written'] >> 20}/{p['size'] >> 20} MB "
                       f"(attempt {attempt}/{DL_ATTEMPTS}): {_exs(ex)}")
                print(f"[rclone_restore] {msg}", flush=True)
                token_manager.restore_note(tok, msg)
                if attempt >= DL_ATTEMPTS:
                    raise IOError(msg)
                time.sleep(min(20, 3 * attempt))
            finally:
                if agen is not None:
                    try: tg(_stream_close(agen), timeout=10)
                    except Exception: pass
        os.replace(st["tmp"], st["final"])
        st["ok"] = True
        token_manager.set_disk_path(tok, fname, p["name"], st["final"])
        print(f"[rclone_restore] part '{p['name']}' pulled from Telegram to disk ({time.time() - t0:.0f}s)", flush=True)
    except Exception as ex:
        st["err"] = str(ex) if isinstance(ex, IOError) and str(ex) else _exs(ex)
        print(f"[rclone_restore] part '{p['name']}' download failed: {st['err']}", flush=True)
        try: os.unlink(st["tmp"])
        except OSError: pass
    finally:
        st["done"].set()

def _start_part_download(tok, fname, p):
    key = (tok, p["name"])
    with _DLS_LOCK:
        st = _DLS.get(key)
        if st and (not st["done"].is_set() or (st["ok"] and os.path.exists(st["final"]))):   # running, or finished OK and still on disk
            return st
        d = os.path.join(token_manager.CACHE_DIR, tok)
        os.makedirs(d, exist_ok=True)
        final = os.path.join(d, os.path.basename(p["name"]))
        st = {"done": threading.Event(), "ok": False, "err": None, "written": 0, "size": p["size"],
              "final": final, "tmp": final + ".part", "ts": time.time()}
        _DLS[key] = st
    threading.Thread(target=_part_dl_worker, args=(tok, fname, dict(p), st), daemon=True, name="part_dl").start()
    return st

def _read_file_range(path, lo, hi):
    remaining = hi - lo + 1
    with open(path, "rb") as f:
        f.seek(lo)
        while remaining > 0:
            chunk = f.read(min(1 << 20, remaining))
            if not chunk:
                raise IOError("local part is shorter than expected")
            remaining -= len(chunk)
            yield chunk

def _follow_part(st, lo, hi, on_done=None):
    """Yield bytes [lo, hi] of a part that is still being downloaded to disk."""
    fh, pos, fired = None, lo, False
    try:
        while pos <= hi:
            if on_done and not fired and st["done"].is_set():
                fired = True
                on_done()
            avail = st["size"] if st["ok"] else st["written"]
            if pos >= avail:
                if st["done"].is_set():
                    if not st["ok"]:
                        raise IOError(st["err"] or "download from Telegram failed")
                    break
                if time.time() - st["ts"] > 300:
                    raise IOError("Telegram download stalled (no data from Telegram for 300 s)")
                time.sleep(0.15)
                continue
            if fh is None:
                for cand in (st["tmp"], st["final"]):
                    try:
                        fh = open(cand, "rb")
                        break
                    except FileNotFoundError:
                        continue
                if fh is None:                                # failed + cleaned up, or just renamed: re-evaluate
                    if st["done"].is_set() and not st["ok"]:
                        raise IOError(st["err"] or "download from Telegram failed")
                    if st["done"].is_set() and not os.path.exists(st["final"]):
                        raise IOError("cached part was removed from the server disk while streaming")
                    time.sleep(0.1)
                    continue
            fh.seek(pos)
            chunk = fh.read(min(1 << 20, avail - pos, hi - pos + 1))
            if not chunk:
                time.sleep(0.1)
                continue
            pos += len(chunk)
            yield chunk
    finally:
        if fh:
            fh.close()

def _direct_part_stream(p, lo, hi):
    """Disk too full to cache the part: pass Telegram's bytes straight through."""
    gid = _resolve_backup_gid()
    first, skip = lo // STREAM_CHUNK, lo % STREAM_CHUNK
    length = hi - lo + 1
    nchunks = (skip + length + STREAM_CHUNK - 1) // STREAM_CHUNK
    agen = tg(_stream_open(gid, p["tg_msg_id"], first, nchunks), timeout=90)
    try:
        sent, firstc = 0, True
        while sent < length:
            chunk = tg(_stream_next(agen), timeout=180)
            if chunk is None:
                raise IOError("Telegram stream ended early")
            if firstc:
                chunk, firstc = chunk[skip:], False
            chunk = chunk[:length - sent]
            sent += len(chunk)
            yield chunk
    finally:
        try: tg(_stream_close(agen), timeout=10)
        except Exception: pass

def _stream_parts(tok, e, start, end):
    """Yield bytes [start, end] of the backup = parts glued together in order (exact original bytes).
    Part on server disk -> read it. Not on disk -> make room (LRU: oldest synced cache files are deleted once the
    13 GB cap / real disk is full), pull it from Telegram to disk and stream while it downloads. No room at all ->
    pass Telegram's bytes straight through."""
    pos, parts = 0, e["parts"]
    for i, p in enumerate(parts):
        psz = p["size"]
        if pos + psz <= start:
            pos += psz
            continue
        if pos > end:
            break
        lo, hi = max(0, start - pos), min(psz - 1, end - pos)
        path = _local_part(p)
        if path:
            token_manager.restore_progress(tok, pos + lo, part=i + 1, source="server disk")
            token_manager.pin(path); token_manager.touch(path)
            try:
                yield from _read_file_range(path, lo, hi)
            finally:
                token_manager.unpin(path)
        else:
            if not p.get("tg_msg_id"):
                raise FileNotFoundError("part not on disk and not on Telegram")
            nxt = parts[i + 1] if i + 1 < len(parts) and pos + psz <= end else None
            if token_manager.ensure_room(psz):
                token_manager.restore_progress(tok, pos + lo, part=i + 1, source="Telegram -> server disk")
                st = _start_part_download(tok, e["filename"], p)
                token_manager.pin(st["final"]); token_manager.pin(st["tmp"])
                def _prefetch(nxt=nxt, psz=psz):          # while this part is being sent, fetch the next one (only if it fits WITHOUT evicting)
                    if nxt and not _local_part(nxt) and nxt.get("tg_msg_id") and token_manager.ensure_room(nxt["size"], min_free=512 << 20, evict=False):
                        _start_part_download(tok, e["filename"], nxt)
                try:
                    yield from _follow_part(st, lo, hi, on_done=_prefetch)
                finally:
                    token_manager.unpin(st["final"]); token_manager.unpin(st["tmp"])
                    token_manager.touch(st["final"])
            else:
                token_manager.restore_note(tok, f"part {i + 1}/{len(parts)} ({psz >> 20} MB) does not fit on the server disk even after "
                                                f"deleting old cache - streaming it directly from Telegram", persist=False)
                token_manager.restore_progress(tok, pos + lo, part=i + 1, source="Telegram direct (no disk room)")
                yield from _direct_part_stream(p, lo, hi)
        pos += psz

def _tracked_restore(tok, e, start, end, total):
    """_stream_parts + live status for the token (running / ok / failed / interrupted)."""
    sent = start
    try:
        for chunk in _stream_parts(tok, e, start, end):
            sent += len(chunk)
            token_manager.restore_progress(tok, sent)
            yield chunk
        if end >= total - 1:
            token_manager.restore_done(tok, f"restore finished OK: {e['filename']} ({total >> 20} MB)")
        else:
            token_manager.restore_note(tok, f"range {start >> 20}-{end >> 20} MB sent", persist=False)
    except GeneratorExit:
        token_manager.restore_interrupted(tok, sent)
        raise
    except Exception as ex:
        msg = f"restore FAILED at {sent >> 20}/{total >> 20} MB: {str(ex) if isinstance(ex, IOError) and str(ex) else _exs(ex)}"
        print(f"[rclone_restore] '{e['filename']}' {msg}", flush=True)
        token_manager.restore_fail(tok, msg)
        raise

@app.route("/hapi/rclone/restore/<token_str>", methods=["GET"])
@app.route("/hapi/rclone/restore", methods=["GET"])
def hapi_rclone_restore(token_str=None):
    tok_info = token_manager.get_token(_extract_request_token(token_str))
    if not tok_info:
        return _bad_token()
    want = (request.args.get("file") or "").strip() or None      # optional: an older backup by filename
    if want in ("latest", "last"):
        want = None
    e = token_manager.get_backup(tok_info["token"], want)
    if not e:
        msg = "backup not found" if want else "no backup found for this token"
        token_manager.restore_note(tok_info["token"], f"restore request rejected: {msg}", status="failed")
        return jsonify({"ok": False, "msg": msg}), 404
    need_tg = False
    for p in e["parts"]:                                  # fail early (before any bytes are sent)
        if not _local_part(p):
            if not p.get("tg_msg_id"):
                msg = ("this backup was never synced to Telegram and its disk copy is gone "
                       "(server restarted before the sync finished)")
                token_manager.restore_fail(tok_info["token"], f"{e['filename']}: {msg}")
                return jsonify({"ok": False, "msg": msg}), 404
            need_tg = True
    if need_tg and not _tg_ready.is_set():                # right after a restart: Telegram client still connecting
        token_manager.restore_note(tok_info["token"], "restore waiting: server is starting up, Telegram client not connected yet (client retries)", persist=False)
        return jsonify({"ok": False, "msg": "server is starting up, retry in a few seconds"}), 503, {"Retry-After": "10"}

    total = int(e["size"])
    start, end, status = 0, total - 1, 200
    rng = request.headers.get("Range", "")
    m = re.match(r"^bytes=(\d*)-(\d*)$", rng)
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
        else:
            start = max(0, total - int(m.group(2)))
        if start >= total or start > end:
            return Response(status=416, headers={"Content-Range": f"bytes */{total}"})
        status = 206
    hdr = {"Content-Length": str(end - start + 1), "Accept-Ranges": "bytes",
           "Content-Disposition": f'attachment; filename="{e.get("orig_name") or e["filename"]}"',
           "X-Backup-SHA256": e.get("sha256", ""), "X-Backup-MD5": e.get("md5", ""),
           "X-Backup-Name": e.get("orig_name") or e["filename"], "X-Backup-Parts": str(len(e["parts"]))}
    if status == 206:
        hdr["Content-Range"] = f"bytes {start}-{end}/{total}"
    print(f"[rclone_restore] '{tok_info['name']}' {e['filename']} bytes {start}-{end} ({len(e['parts'])} part(s))", flush=True)
    token_manager.restore_begin(tok_info["token"], e["filename"], total, start=start, parts=len(e["parts"]))
    return Response(stream_with_context(_tracked_restore(tok_info["token"], e, start, end, total)), status=status,
                    mimetype="application/octet-stream", headers=hdr)

@app.route("/hapi/rclone/report", methods=["POST"])
def hapi_rclone_report():
    """The tgbak client / hermes report what happened on THEIR side (unpack failed, no space, ...). Shown in the bot."""
    tok_info = token_manager.get_token(_extract_request_token())
    if not tok_info:
        return _bad_token()
    d = request.get_json(silent=True) or {}
    status = {"failed": "failed", "ok": "ok", "info": None}.get(str(d.get("status", "info")).lower())
    msg = str(d.get("msg") or "")[:400]
    who = str(d.get("who") or "client")[:30]
    if status == "failed":
        token_manager.restore_fail(tok_info["token"], f"[{who}] {msg}")
    elif status == "ok":
        token_manager.restore_done(tok_info["token"], f"[{who}] {msg or 'restore finished OK'}")
    else:
        token_manager.restore_note(tok_info["token"], f"[{who}] {msg}")
    return jsonify({"ok": True})

def debug_snapshot():
    """Plain dict for the /log bundle (no secrets)."""
    used, nfiles = token_manager.cache_usage()
    try:
        du = shutil.disk_usage(token_manager.CACHE_DIR)
        disk = {"total_gb": round(du.total / 1e9, 2), "free_gb": round(du.free / 1e9, 2)}
    except OSError:
        disk = {}
    dls = []
    with _DLS_LOCK:
        for (tk, name), st in _DLS.items():
            dls.append({"part": name, "written_mb": st["written"] >> 20, "size_mb": st["size"] >> 20,
                        "done": st["done"].is_set(), "ok": st["ok"], "err": st["err"],
                        "idle_s": int(time.time() - st["ts"])})
    return {"telegram_ready": _tg_ready.is_set(), "indexer": dict(_index_status), "disk": disk,
            "cache_mb": used >> 20, "cache_files": nfiles,
            "cache_cap_gb": round(token_manager.cache_cap_bytes() / (1 << 30), 1),
            "downloads": dls, "uploads_in_progress": len(_UPLOADS)}

@app.route("/hapi/rclone/client", methods=["GET"])
def hapi_rclone_client():
    """The tgbak command-line client (no secrets inside; the server URL is pre-filled)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "files", "tgbak.py"), "r", encoding="utf-8") as f:
            src = f.read()
    except OSError:
        return jsonify({"ok": False, "msg": "client script missing on server"}), 404
    base = (os.environ.get("WEB_URL") or request.host_url).rstrip("/")
    return Response(src.replace("__DEFAULT_URL__", base), mimetype="text/x-python")

# ── MongoDB-like database on the same tokens (see tgdb.py / DATABASE.md) ──
def _db_upload(token, path, name):
    gid = _resolve_backup_gid()
    info = token_manager.get_token(token)
    if not gid or not info:
        raise IOError("backup group not configured")
    t_name = info.get("topic_name") or f"backup-{info['name']}"
    tid, _ = _get_or_create_folder_topic(gid, t_name)

    async def _up():
        kw = dict(file_name=name, force_document=True, caption=f"🗄 DB [{info['name']}] (encrypted)")
        if tid and tid > 1:
            kw["message_thread_id"] = tid
        return (await _tg_client.send_document(gid, path, **kw)).id

    mid = tg(_up(), timeout=3600)
    db_exec("""INSERT OR IGNORE INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (gid, mid, tid, t_name, name, os.path.getsize(path), "application/octet-stream"))
    _recount(gid, [tid])
    _changed(gid)
    return mid

def _db_download(msg_id, size, path):
    gid = _resolve_backup_gid()
    last = None
    for attempt in range(DL_ATTEMPTS):
        agen = None
        try:
            agen = tg(_stream_open(gid, msg_id, 0, (size + STREAM_CHUNK - 1) // STREAM_CHUNK), timeout=60)
            got = 0
            with open(path, "wb") as f:
                while got < size:
                    chunk = tg(_stream_next(agen), timeout=90)
                    if chunk is None:
                        break
                    chunk = chunk[:size - got]
                    f.write(chunk)
                    got += len(chunk)
            if got != size:
                raise IOError(f"short download ({got} of {size} bytes)")
            return
        except Exception as ex:
            last = ex
            time.sleep(min(10, 2 * (attempt + 1)))
        finally:
            if agen is not None:
                try: tg(_stream_close(agen), timeout=10)
                except Exception: pass
    raise IOError(f"Telegram download failed: {_exs(last)}")

def _db_trash(token, ids):
    token_manager.add_trash(token, ids)

_db_engine = tgdb.Engine(os.environ.get("DB_DIR") or os.path.join(token_manager.DATA_DIR, "tgdb"),
                         _db_upload, _db_download, _db_trash, lambda: _tg_ready.is_set(), token_manager,
                         part_bytes=PART_BYTES)
tgdb.register(app, _db_engine, _bad_token, os.path.join(os.path.dirname(os.path.abspath(__file__)), "files"))

def run_token_sync_loop():
    """Uploads pending token-backup parts to Telegram: shortly after each upload (debounced) and at least
    every TOKEN_SYNC_SEC (default 600). One part at a time, 5 s apart (FloodWait safety)."""
    interval = max(60, _env_int("TOKEN_SYNC_SEC", 600))
    print(f"[token_sync] worker started (every {interval}s, plus after each upload)", flush=True)
    while True:
        try:
            woken = _SYNC_WAKE.wait(interval)
            if woken:
                time.sleep(3)                         # tiny debounce, then upload right away
                _SYNC_WAKE.clear()
            _reap_uploads()
            if not _tg_ready.is_set():
                if woken:
                    _SYNC_WAKE.set(); time.sleep(30)  # try again once Telegram is up
                continue

            for tok_info, e, part in token_manager.pending_syncs():
                gid = _resolve_backup_gid()
                if not gid:
                    continue
                t_name = tok_info.get("topic_name") or f"backup-{tok_info['name']}"
                tid, _ = _get_or_create_folder_topic(gid, t_name)
                fpath, pname, psize = part["path"], part["name"], part["size"]
                n_parts = len(e["parts"])
                idx = [p["name"] for p in e["parts"]].index(pname) + 1
                cap = (f"💾 Token Backup [{tok_info['name']}]: {e.get('orig_name') or e['filename']} "
                       f"({fmt_size(e['size'])})" + (f"\npart {idx}/{n_parts} · join: cat {e['filename']}.p* > {e.get('orig_name') or 'file'}" if n_parts > 1 else "")
                       + (f"\nsha256: {e['sha256']}" if e.get("sha256") else ""))

                async def _up(fpath=fpath, pname=pname, tid=tid, cap=cap):
                    kw = dict(file_name=pname, force_document=True, caption=cap)
                    if tid and tid > 1:
                        kw["message_thread_id"] = tid
                    m = await _tg_client.send_document(gid, fpath, **kw)
                    return m.id

                try:
                    mid = tg(_up(), timeout=3600)
                    if not token_manager.mark_part_synced(tok_info["token"], e["filename"], pname, mid, topic_id=tid):
                        token_manager.add_trash(tok_info["token"], [mid])      # version was replaced while uploading
                    db_exec("""INSERT OR IGNORE INTO files (group_id, msg_id, topic_id, folder_path, filename, size, mime_type)
                               VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            (gid, mid, tid, t_name, pname, psize, "application/octet-stream"))
                    _recount(gid, [tid])
                    _changed(gid)
                    print(f"[token_sync] synced '{pname}' of '{tok_info['name']}' -> msg_id={mid}", flush=True)
                except Exception as ex:
                    print(f"[token_sync] sync failed for '{pname}': {ex}", flush=True)
                time.sleep(5)

            # delete the Telegram copies of backup versions that were replaced (only the newest TOKEN_KEEP per name stay)
            for tok, ids in token_manager.pending_trash():
                gid = _resolve_backup_gid()
                if not gid:
                    break
                for i in range(0, len(ids), 100):
                    chunk = ids[i:i + 100]

                    async def _del(chunk=chunk):
                        try:
                            return await _tg_client.delete_messages(gid, chunk)
                        except Exception:
                            if not _tg_user:
                                raise
                            return await _tg_user.delete_messages(gid, chunk)
                    try:
                        tg(_del(), timeout=90)
                        for mid_ in chunk:
                            db_exec("DELETE FROM files WHERE group_id=? AND msg_id=?", (gid, mid_))
                        token_manager.clear_trash(tok, chunk)
                        _changed(gid)
                        print(f"[token_sync] deleted {len(chunk)} old backup message(s) from Telegram", flush=True)
                    except Exception as ex:      # e.g. bot has no 'Delete messages' right: ids stay queued, retried next round
                        print(f"[token_sync] could not delete old backup messages ({ex}) - will retry", flush=True)
                        break
        except Exception as ex:
            print(f"[token_sync] worker error: {ex}", flush=True)
            time.sleep(30)

def start_background():

    """Telegram client + indexer + poller + snapshotter. Idempotent (merged app.py calls it)."""
    global _bg_started
    if _bg_started:
        return
    _bg_started = True
    try:
        print(f"[token_manager] {token_manager.init()}", flush=True)
        _SYNC_WAKE.set()                              # sync anything left pending from before a restart
    except Exception as e:
        print(f"[token_manager] init failed: {e}", flush=True)
    threads = [(run_telegram, "tg_client"), (run_indexer, "indexer"),
               (run_poller, "poller"), (run_snapshotter, "snapshotter"), (run_token_sync_loop, "token_sync"),
               (_db_engine.run_loop, "tgdb")]
    if TERMINAL_ENABLED:
        threads.append((run_term_reaper, "term_reaper"))
    for fn, name in threads:
        threading.Thread(target=fn, daemon=True, name=name).start()

if __name__ == "__main__":          # standalone mode (without Worker Hub)
    signal.signal(signal.SIGTERM, _on_sigterm)
    start_background()
    from waitress import serve          # production WSGI server (no dev-server warning, no per-request log spam)
    serve(app, host="0.0.0.0", port=_env_int("PORT", 8080), threads=24, connection_limit=200, max_request_body_size=4 << 30,
          channel_timeout=300, cleanup_interval=30, ident="tgstorage")
