"""
Worker Hub + Backup Browser — ONE server, ONE bot.

  hub_app.py      Worker Hub: control bot (password + 2FA), PC worker manager, Telegram accounts UI (/app)
  tgweb.py/tgui.py  Telegram accounts engine + web UI (part of Worker Hub)
  storage_app.py  Backup Browser (tgstorage): browse / stream the backup groups, backup API (/hapi)

Both halves run in this one process. The same bot token is used by both:
  • Worker Hub talks to the Bot API (getUpdates) and owns the main menu / login.
  • Backup Browser keeps its Pyrogram (MTProto) bot client for reading/streaming group files.
  • Whoever is logged in to the Hub bot (password + 2FA) is automatically trusted by Backup Browser's bot commands.
A tiny path router sends each web request to the right half (no URL clashes, separate cookies).
"""
import os, sys, signal

# 512 MB RAM: glibc gives every busy thread its own memory arena and keeps freed buffers. Limit that
# BEFORE any thread starts (2 arenas, buffers >= 128 KB go straight back to the OS).
try:
    import ctypes
    _libc = ctypes.CDLL("libc.so.6")
    _libc.mallopt(-8, 2)                 # M_ARENA_MAX
    _libc.mallopt(-3, 128 * 1024)        # M_MMAP_THRESHOLD
    _libc.mallopt(-1, 128 * 1024)        # M_TRIM_THRESHOLD
except Exception:                        # not glibc: run without it
    _libc = None

try:                                   # keep a rotating, secret-free copy of the log for the bot's /log command
    import logbuf
    logbuf.install()
except Exception as _e:                # logging must never stop the server
    print(f"[log] logbuf not active: {_e}", flush=True)


def _alias(a, b):
    va, vb = os.environ.get(a, "").strip(), os.environ.get(b, "").strip()
    if va and not vb:
        os.environ[b] = va
    elif vb and not va:
        os.environ[a] = vb


# One set of credentials is enough — either spelling works.
for _a, _b in (("BOT_TOKEN", "TELEGRAM_BOT_TOKEN"), ("MONGO_URI", "MONGODB_URI"),
               ("API_ID", "TG_API_ID"), ("API_HASH", "TG_API_HASH")):
    _alias(_a, _b)

# This server's public URL. Every link the bot sends (Telegram UI, PC installer, website login) uses it.
# WEB_URL wins over a stale PUBLIC_URL / RENDER_EXTERNAL_URL left over from the old Render deployment;
# on Koyeb the platform's own KOYEB_PUBLIC_DOMAIN is used if WEB_URL is empty.
_url = os.environ.get("WEB_URL", "").strip().rstrip("/")
if not _url and os.environ.get("KOYEB_PUBLIC_DOMAIN", "").strip():
    _url = "https://" + os.environ["KOYEB_PUBLIC_DOMAIN"].strip()
_old = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")
if _url:
    if _old and _old != _url:
        print(f"[url] ignoring old PUBLIC_URL={_old}; using {_url}", flush=True)
    os.environ["WEB_URL"] = os.environ["PUBLIC_URL"] = _url
    os.environ.pop("RENDER_EXTERNAL_URL", None)
print(f"[url] public URL = {_url or '(not set — taken from the request)'}", flush=True)

def _mem_limit_mb():
    for f in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = int(open(f).read().strip())
            if 0 < v < 1 << 40:
                return v // 1048576
        except Exception:
            pass
    return 0

# Small server (<= 768 MB, e.g. Koyeb free 512 MB): safer defaults — everything stays overridable by env.
_mem = _mem_limit_mb()
if 0 < _mem <= 768:
    os.environ.setdefault("MAX_ACCOUNTS", "3")        # each Telegram account ~30-50 MB
os.environ.setdefault("DISK_CACHE_GB", "20")          # allow large multi-GB files; actual free disk check protects disk
os.environ.setdefault("CACHE_TTL_MINUTES", "60")      # auto-clear cached server files after fixed time (default 60 min)
os.environ.setdefault("DL_THREADS", "4")              # safe default multi-threaded workers per file (account ban protection)
os.environ.setdefault("BW_LIMIT_GB", "100000")        # this server has no outbound limit
if len(os.environ.get("BACKUP_TOKEN", "").strip()) < 24:
    import hashlib as _hb
    _seed = "|".join(os.environ.get(k, "") for k in ("SECRET_KEY", "COLAB_SECRET", "ADMIN_PASSWORD", "BOT_TOKEN"))
    os.environ["BACKUP_TOKEN"] = _hb.sha256(("tgstorage-bk-" + _seed).encode()).hexdigest()[:48]

_missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH", "WEB_PASSWORD", "ADMIN_PASSWORD",
                        "COLAB_SECRET", "PANEL_PASSWORD") if not os.environ.get(k, "").strip()]
if _missing:
    print("[config] Missing required environment variables: " + ", ".join(_missing), flush=True)
    sys.exit(1)

# ── Security: SESSION_KEY must be a real Fernet key (also protects the Hub cookie + download tokens) ──
def _fernet_ok(k):
    try:
        from cryptography.fernet import Fernet
        Fernet(k.encode())
        return True
    except Exception:
        return False


if not _fernet_ok(os.environ.get("SESSION_KEY", "").strip()):
    print("[security] SESSION_KEY missing / invalid — refusing to start. Generate one with: "
          "python -c \"from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())\"", flush=True)
    sys.exit(1)
for _k in ("COLAB_SECRET", "PANEL_PASSWORD"):
    if os.environ.get(_k, "").strip().lower() in ("change-me", "changeme", "password", "secret"):
        print(f"[security] {_k} is still the example value — refusing to start. Set a long random value.", flush=True)
        sys.exit(1)

import monitor                         # /memory: live stats of this + all other servers (stdlib only, works while booting)

storage_app = hub_app = None
_loaded = False


def _gzip(r):
    """Compress pages / JSON (the /app page is ~340 KB raw). Files and streams are left untouched."""
    from flask import request
    import gzip
    if (r.status_code != 200 or r.is_streamed or r.direct_passthrough or "Content-Encoding" in r.headers
            or r.mimetype not in ("text/html", "application/json", "application/javascript")
            or "gzip" not in request.headers.get("Accept-Encoding", "") or (r.content_length or 0) < 2048):
        return r
    r.set_data(gzip.compress(r.get_data(), 5))
    r.headers["Content-Encoding"] = "gzip"
    r.vary.add("Accept-Encoding")
    return r


def load():
    """Import both halves and wire them together. Slow on a small server (Mongo connect etc.),
    so the web server is already listening before this runs (see __main__)."""
    global storage_app, hub_app, _loaded
    import storage_app as _s          # noqa: E402  (Backup Browser)
    import hub_app as _h              # noqa: E402  (Worker Hub)
    # One login for the whole bot: Hub's admin list decides who may use Backup Browser's bot commands.
    _s.ADMIN_CHECK = _h.AUTH.is_admin
    _s.ADMIN_IDS = _h.AUTH.admin_ids
    _h.STORAGE = _s
    try:
        import tgweb as _t
        _t.STORAGE = _s            # Telegram UI can show / share the Storage scanning account
    except Exception as _e:
        print(f"[boot] tgweb link: {_e}", flush=True)
    _h.MONITOR = monitor           # /servers /addserver /delserver bot commands
    try:
        monitor.set_db(_h.MONGO_DB[0])     # bot-added servers survive restarts when MongoDB is configured
    except Exception as _e:
        print(f"[boot] monitor db: {_e}", flush=True)
    for _a in (_s.app, _h.app):
        _a.after_request(_gzip)
    storage_app, hub_app = _s, _h
    _loaded = True


# ── path router ──────────────────────────────────────────────────────────
_HUB_EXACT = {"/health", "/api/sync", "/app", "/backup.ps1"}
_HUB_PREFIX = ("/app/", "/i/", "/f/", "/b/", "/api/reelguard/")


def _is_hub(path):
    return path in _HUB_EXACT or path.startswith(_HUB_PREFIX)


def application(environ, start_response):
    path = environ.get("PATH_INFO", "")
    if monitor.handles(path):            # public read-only monitor page: answers even while the app is still booting
        return monitor.application(environ, start_response)
    if not _loaded:                      # still booting: health checks on /, /health, /healthz pass with 200 OK
        if path in ("/", "/healthz", "/health"):
            accept = environ.get("HTTP_ACCEPT", "")
            if path == "/" and "text/html" in accept:
                body = b"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=2><title>Starting...</title><body style=\"background:#0d1117;color:#e6edf3;font:15px system-ui;display:flex;align-items:center;justify-content:center;height:100vh;margin:0\">Starting server...</body>"
                start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store")])
                return [body]
            start_response("200 OK", [("Content-Type", "text/plain"), ("Cache-Control", "no-store")])
            return [b"ok"]
        start_response("503 Service Unavailable",
                       [("Content-Type", "text/plain"), ("Retry-After", "3"), ("Cache-Control", "no-store")])
        return [b"starting"]
    target = hub_app.app if _is_hub(path) else storage_app.app
    return target(environ, start_response)


def _on_sigterm(signum, frame):
    if not _loaded:
        os._exit(0)
    import threading

    def _hub_side():                       # runs in parallel with the Telegram shutdown, never blocks it
        try:
            hub_app.shutdown_notice()
        except Exception as e:
            print(f"[shutdown] notice: {e}", flush=True)
        try:
            import tgweb
            if tgweb.M:
                try:
                    tgweb.M.call(tgweb.M.stop_all(), timeout=5)
                except Exception:
                    pass
                tgweb.M._release()
        except Exception as e:
            print(f"[shutdown] hub: {e}", flush=True)
    threading.Thread(target=_hub_side, daemon=True).start()
    storage_app._on_sigterm(signum, frame)      # stops Pyrogram, FREES THE LOCK, saves snapshot, exits


def _keepalive_loop():
    """Self-pings public WEB_URL/healthz every 3 minutes to prevent Koyeb Eco scale-to-zero sleep
    and runs periodic garbage collection to prevent 512 MB RAM OOM restarts."""
    import gc, time, urllib.request
    while True:
        time.sleep(180)
        try:
            gc.collect()
            if _libc:
                _libc.malloc_trim(0)          # hand freed memory back to the OS
        except Exception:
            pass
        u = os.environ.get("WEB_URL", "").strip().rstrip("/")
        if u and u.startswith("http") and "localhost" not in u and "127.0.0.1" not in u:
            try:
                req = urllib.request.Request(f"{u}/healthz", headers={"User-Agent": "Koyeb-KeepAlive/1.0"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
            except Exception:
                pass


if __name__ == "__main__":
    import threading, time, traceback
    signal.signal(signal.SIGTERM, _on_sigterm)
    sys.setswitchinterval(0.002)          # switch threads more often -> bot / web replies never wait behind a busy thread
    from waitress import create_server
    # Koyeb/Render may inject PORT=8000 while the service's health check is set to 8080 (or the other way round).
    # So listen on PORT *and* the usual 8080 / 8000 — whichever the platform checks, it gets an answer.
    ports = []
    for _p in (os.environ.get("PORT", "").strip(), "8080", "8000"):
        if _p.isdigit() and _p not in ports:
            ports.append(_p)
    import gc
    gc.set_threshold(400, 5, 5)           # aggressive garbage collection to keep RAM usage low on 512 MB instances
    def_threads = "24" if (0 < _mem <= 768) else "40"
    # High-throughput socket buffer (256 KB send_bytes) with 4 MB overflow (spills to disk above 4 MB to save RAM)
    opts = dict(threads=int(os.environ.get("WEB_THREADS", def_threads)),
                connection_limit=300, channel_timeout=600, max_request_body_size=int(os.environ.get("MAX_BODY_GB", "4")) << 30, cleanup_interval=30,
                send_bytes=262144, outbuf_overflow=4194304, ident="web")
    # 1) open the port FIRST — the platform's TCP health check passes immediately,
    #    even if Mongo / Telegram are slow on a small 512 MB instance.
    try:
        server = create_server(application, listen=" ".join(f"0.0.0.0:{p}" for p in ports), **opts)
    except OSError as e:                              # an extra port is taken -> main PORT only
        print(f"[web] extra ports failed ({e}); using {ports[0]} only", flush=True)
        ports = ports[:1]
        server = create_server(application, listen=f"0.0.0.0:{ports[0]}", **opts)
    print(f"[web] listening on ports {', '.join(ports)} | RAM limit: {_mem or '?'} MB", flush=True)

    monitor.start()                       # cheap: idle until somebody opens /memory

    # 2) then load the app and start the heavy parts one by one
    def _boot():
        try:
            load()
            time.sleep(1)
            storage_app.start_background()
            time.sleep(3)
            hub_app.start_background()
            print("[boot] ready — background services started", flush=True)
            threading.Thread(target=_keepalive_loop, daemon=True, name="keepalive").start()
        except BaseException:
            traceback.print_exc()
            print("[boot] FAILED — exiting so the platform restarts / shows the error", flush=True)
            os._exit(1)
    threading.Thread(target=_boot, daemon=True, name="boot").start()
    server.run()
