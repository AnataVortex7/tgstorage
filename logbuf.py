"""
logbuf.py - keeps a rotating copy of everything the server prints and builds the bundle behind the bot's /log command.

  install()            call ONCE, very early (app.py): stdout/stderr are tee'd into DATA_DIR/logs/server.log
                       (every line gets a timestamp; 5 MB x 3 files; the console keeps working as before)
  build_zip(...)       -> path of a .zip: server logs + per-token restore history + system snapshot
  build_txt(...)       -> path of ONE .txt with the same information (tail of the log)

Everything that leaves the server is passed through redact(): env secrets, bot token, backup tokens, Bearer headers,
mongo passwords are replaced by <...> placeholders.
"""
import os, re, sys, io, time, json, shutil, threading, zipfile, platform

import token_manager

LOG_DIR = os.path.join(token_manager.DATA_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "server.log")
MAX_BYTES = int(os.environ.get("LOG_MAX_MB", "5")) << 20
KEEP = 3                                           # server.log, server.log.1, server.log.2
TG_LIMIT = 45 << 20                                # bot upload limit is 50 MB - stay below
_started = time.time()
_installed = False

_SECRET_NAME = re.compile(r"(TOKEN|SECRET|PASS|HASH|KEY|URI|SESSION|COOKIE|AUTH)", re.I)
_BOT_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.I)
_URLCRED_RE = re.compile(r"(://[^/\s:@]+:)[^@\s/]+(@)")


# ───────────────────────────────────────────────────────── file sink
class _Sink:
    def __init__(self, path):
        self.path, self.lock, self.bol = path, threading.Lock(), True
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8", errors="replace", buffering=1)

    def _rotate(self):
        try:
            self.f.close()
            for i in range(KEEP - 1, 0, -1):
                a = self.path if i == 1 else f"{self.path}.{i - 1}"
                if os.path.exists(a):
                    os.replace(a, f"{self.path}.{i}")
            self.f = open(self.path, "a", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            self.f = open(os.devnull, "w")

    def write(self, s):
        if not s:
            return
        with self.lock:
            try:
                out = []
                for part in s.splitlines(True):
                    if self.bol:
                        out.append(time.strftime("%Y-%m-%d %H:%M:%S ") + part)
                    else:
                        out.append(part)
                    self.bol = part.endswith("\n")
                self.f.write("".join(out))
                if self.f.tell() > MAX_BYTES:
                    self._rotate()
            except (OSError, ValueError):
                pass


class _Tee(io.TextIOBase):
    def __init__(self, orig, sink, tag=""):
        self._orig, self._sink, self._tag = orig, sink, tag

    def write(self, s):
        try:
            self._orig.write(s)
        except Exception:
            pass
        try:
            self._sink.write(s if not self._tag else s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        try:
            self._orig.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._orig.isatty()
        except Exception:
            return False

    def fileno(self):
        return self._orig.fileno()

    @property
    def encoding(self):
        return getattr(self._orig, "encoding", "utf-8")

    def __getattr__(self, n):
        return getattr(self._orig, n)


def install():
    global _installed
    if _installed:
        return
    try:
        sink = _Sink(LOG_FILE)
    except OSError:
        return
    sys.stdout = _Tee(sys.stdout, sink)
    sys.stderr = _Tee(sys.stderr, sink)
    _installed = True
    print(f"[log] server log is kept in {LOG_FILE} (bot command: /log)", flush=True)


# ───────────────────────────────────────────────────────── redaction
def _secrets():
    vals = {}
    for k, v in os.environ.items():
        v = (v or "").strip()
        if len(v) >= 6 and _SECRET_NAME.search(k):
            vals[v] = f"<{k}>"
    try:
        with token_manager._lock:
            token_manager._ensure_loaded()
            for t, info in token_manager._tokens.items():
                vals[t] = f"<token:{info.get('name', '?')}>"
    except Exception:
        pass
    return sorted(vals.items(), key=lambda kv: -len(kv[0]))


def redact(text):
    for val, label in _secrets():
        text = text.replace(val, label)
    text = _BOT_RE.sub("<bot-token>", text)
    text = _BEARER_RE.sub(r"\1<hidden>", text)
    text = _URLCRED_RE.sub(r"\1<hidden>\2", text)
    return text


# ───────────────────────────────────────────────────────── content
def _tail(path, limit):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > limit:
                f.seek(size - limit)
                f.readline()                       # drop the cut line
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def log_files():
    paths = [LOG_FILE + f".{i}" for i in range(KEEP - 1, 0, -1)] + [LOG_FILE]     # oldest ... newest
    return [p for p in paths if os.path.exists(p)]


def _ago(t):
    if not t:
        return "-"
    d = int(time.time() - t)
    return f"{d}s ago" if d < 90 else (f"{d // 60}m ago" if d < 5400 else f"{d // 3600}h ago")


def _fmt_ts(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"


def restore_report(only=None):
    """Readable restore history of every token (or the one whose name contains `only`)."""
    lines = []
    for name, r in sorted(token_manager.restore_dump().items(), key=lambda kv: kv[0].lower()):
        if only and only.lower() not in name.lower():
            continue
        lines.append(f"=== token: {name} ===")
        if not r:
            lines.append("  no restore has been requested yet\n")
            continue
        sent, total = r.get("sent", 0), r.get("total", 0)
        lines.append(f"  status : {r.get('status')}   file: {r.get('filename', '-')}")
        lines.append(f"  bytes  : {sent >> 20} / {total >> 20} MB   part {r.get('part', '-')}/{r.get('parts', '-')}   source: {r.get('source') or '-'}")
        lines.append(f"  started: {_fmt_ts(r.get('started'))}   last progress: {_ago(r.get('updated'))}   client retries: {r.get('retries', 0)}")
        if r.get("error"):
            lines.append(f"  ERROR  : {r['error']}")
        lines.append("  history:")
        for h in r.get("history", []):
            lines.append(f"    {_fmt_ts(h['t'])}  [{h['s']}]  {h['m']}")
        lines.append("")
    return "\n".join(lines) or "no tokens\n"


def system_report(snapshot=None):
    lines = [f"time      : {_fmt_ts(time.time())}",
             f"uptime    : {int(time.time() - _started) // 60} min",
             f"python    : {platform.python_version()} on {platform.system()} {platform.release()}"]
    try:
        for l in open("/proc/self/status"):
            if l.startswith(("VmRSS", "VmPeak", "Threads")):
                lines.append(f"{l.split(':')[0].lower():<10}: {l.split(':', 1)[1].strip()}")
    except OSError:
        pass
    for f in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            v = int(open(f).read().strip())
            if 0 < v < 1 << 40:
                lines.append(f"mem limit : {v >> 20} MB")
                break
        except (OSError, ValueError):
            pass
    try:
        du = shutil.disk_usage(token_manager.DATA_DIR)
        lines.append(f"disk      : {du.free / 1e9:.1f} GB free of {du.total / 1e9:.1f} GB  ({token_manager.DATA_DIR})")
    except OSError:
        pass
    try:
        used, n = token_manager.cache_usage()
        lines.append(f"cache     : {used >> 20} MB in {n} files (cap TOKEN_DISK_GB={os.environ.get('TOKEN_DISK_GB', '70% of disk')}, LRU eviction)")
    except OSError:
        pass
    lines.append(f"token db  : {token_manager.storage_mode()}")
    for k in ("TOKEN_DISK_GB", "TOKEN_CACHE_TTL_H", "TOKEN_KEEP", "TOKEN_PART_MB", "TOKEN_SYNC_SEC", "PART_DL_ATTEMPTS"):
        if os.environ.get(k):
            lines.append(f"env {k} = {os.environ[k]}")
    if snapshot:
        lines.append("")
        lines.append(json.dumps(snapshot, indent=1, default=str))
    return "\n".join(lines) + "\n"


def tokens_report():
    out = []
    for t in token_manager.list_tokens():
        out.append(f"{t['name']}: limit {t['limit_mb']} MB, {len(t['backups'])} backup(s)")
        for b in t["backups"][-5:]:
            out.append(f"   - {b.get('orig_name') or b['filename']}  {b['size'] >> 20} MB  parts={len(b['parts'])}  "
                       f"tg_synced={b.get('tg_synced')}  tg_lost={b.get('tg_lost')}  on_disk={b.get('on_disk')}")
    return "\n".join(out) + "\n"


def _stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def build_zip(snapshot=None, only=None):
    """Zip with everything, secrets removed. Logs are trimmed (newest lines kept) so the zip stays below the 50 MB bot limit."""
    path = os.path.join("/tmp", f"tgstorage_logs_{_stamp()}.zip")
    budget = 60 << 20                               # raw text budget (text compresses ~10x)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        z.writestr("1_restore_status.txt", redact(restore_report(only)))
        z.writestr("2_system.txt", redact(system_report(snapshot)))
        z.writestr("3_tokens_backups.txt", redact(tokens_report()))
        for p in reversed(log_files()):             # newest first so a cut loses only the oldest
            txt = redact(_tail(p, min(budget, MAX_BYTES + (1 << 20))))
            budget -= len(txt)
            z.writestr(os.path.basename(p), txt)
            if budget <= 0:
                break
    if os.path.getsize(path) > TG_LIMIT:            # extreme case: keep only the last part of the main log
        os.unlink(path)
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("1_restore_status.txt", redact(restore_report(only)))
            z.writestr("2_system.txt", redact(system_report(snapshot)))
            z.writestr("server.log", redact(_tail(LOG_FILE, 8 << 20)))
    return path


def build_txt(snapshot=None, only=None, tail_kb=900):
    """ONE text file (restore status + system + last lines of the log); small enough to read on a phone."""
    path = os.path.join("/tmp", f"tgstorage_log_{_stamp()}.txt")
    body = ("######## RESTORE STATUS ########\n" + restore_report(only) +
            "\n######## SYSTEM ########\n" + system_report(snapshot) +
            f"\n######## SERVER LOG (last {tail_kb} KB) ########\n" + _tail(LOG_FILE, tail_kb << 10))
    with open(path, "w", encoding="utf-8") as f:
        f.write(redact(body))
    return path
