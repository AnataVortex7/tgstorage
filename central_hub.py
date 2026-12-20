#!/usr/bin/env python3
"""
Central Remote Hub Server (Single-File, Zero-Dependency, Hardened + Proxy Mode)
===============================================================================
Drop this single file into your PRIVATE repo (standalone OR inside an existing
project with ZERO changes to existing code). Uses ONLY Python 3 stdlib (~20MB RAM).

Usage:
  1) Inside an EXISTING repo (Zero code changes, Zero port conflict!):
       python3 central_hub.py --exec "node index.js"
     -> Automatically starts your existing app on internal PORT=9000, listens on
        public $PORT, forwards all normal traffic (/) to your existing app, and
        serves your PASSWORD-protected Hub Dashboard at /hub !
  2) Standalone private repo (no existing app):
       python3 central_hub.py
     -> Serves your PASSWORD-protected Hub Dashboard at / and /hub.

All settings have defaults below and are automatically overridden by ENV vars:
  PASSWORD              - Admin dashboard login password (CHANGE VIA ENV!)
  PORT                  - Public HTTP listen port (default: 8000; Koyeb injects PORT)
  HOST                  - Bind address (default: 0.0.0.0)
  HUB_PATH              - Dashboard path in proxy mode (default: /hub)
  UPSTREAM_URL          - Optional manual upstream URL (e.g. http://127.0.0.1:9000)
  UPSTREAM_PORT         - Internal port passed to --exec app (default: 9000)
  HUB_SECRET_KEY        - Optional HMAC signing secret (auto-generated if empty)
  HUB_TOKEN             - Optional pre-shared auto-approve token for private agents
  HUB_DB_PATH           - SQLite database file path (default: hub_state.db)
  SESSION_TTL_SECONDS   - Admin session lifetime in seconds (default: 43200 = 12h)
  MAX_LOGIN_ATTEMPTS    - Failed logins before IP lockout (default: 5)
  LOCKOUT_SECONDS       - Lockout duration in seconds (default: 900 = 15m)
  FORCE_SECURE_COOKIE   - "1" to always set Secure cookie flag (auto on HTTPS)

Compatible directly with hub_agent.py:
  POST /api/agent/register
  GET  /api/agent/poll?agent_id=<id>
  POST /api/agent/result
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import http.cookies
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

# ==============================================================================
# DEFAULT CONFIGURATION (Override any of these via Environment Variables)
# ==============================================================================
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT") or os.environ.get("APP_PORT") or "8080")
HUB_PATH = "/" + os.environ.get("HUB_PATH", "/hub").strip("/")
UPSTREAM_URL = os.environ.get("UPSTREAM_URL", "").strip().rstrip("/")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "0") or "0")  # 0 = auto free port
ADMIN_PASSWORD = (os.environ.get("PASSWORD") or "ChangeMe_StrongHubPass!2026").strip()
HUB_DB_PATH = os.environ.get("HUB_DB_PATH", "hub_state.db")
HUB_AUTO_TOKEN = os.environ.get("HUB_TOKEN", "").strip()


def _load_or_create_secret(db_path: str) -> str:
    env_sec = os.environ.get("HUB_SECRET_KEY", "").strip()
    if env_sec:
        return env_sec
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with sqlite3.connect(db_path, timeout=15) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        row = conn.execute("SELECT v FROM meta WHERE k = 'secret_key'").fetchone()
        if row and row[0]:
            return str(row[0])
        gen = secrets.token_hex(32)
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('secret_key', ?)", (gen,))
        return gen


HUB_SECRET_KEY = _load_or_create_secret(HUB_DB_PATH)
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "43200"))
MAX_LOGIN_ATTEMPTS = int(os.environ.get("MAX_LOGIN_ATTEMPTS", "5"))
LOCKOUT_SECONDS = int(os.environ.get("LOCKOUT_SECONDS", "900"))
FORCE_SECURE_COOKIE = os.environ.get("FORCE_SECURE_COOKIE", "0") == "1"
MAX_BODY_BYTES = int(os.environ.get("HUB_MAX_BODY_BYTES", str(25 * 1024 * 1024)))
PROXY_TIMEOUT = float(os.environ.get("HUB_PROXY_TIMEOUT", "600"))

_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
}

# Pre-hash admin password with PBKDF2-HMAC-SHA256 for constant-time verification
_PW_SALT = hashlib.sha256(f"hub-pw-salt:{HUB_SECRET_KEY}".encode("utf-8")).digest()
_ADMIN_PW_HASH = hashlib.pbkdf2_hmac("sha256", ADMIN_PASSWORD.encode("utf-8"), _PW_SALT, 120_000)


def _hash_token(raw_token: str) -> str:
    return hmac.new(HUB_SECRET_KEY.encode("utf-8"), raw_token.encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_password(candidate: str) -> bool:
    cand_hash = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), _PW_SALT, 120_000)
    return hmac.compare_digest(cand_hash, _ADMIN_PW_HASH)


# ==============================================================================
# PERSISTENT SQLITE STORE (Thread-Safe)
# ==============================================================================
class HubStore:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    project_name TEXT,
                    hostname TEXT,
                    cwd TEXT,
                    os TEXT,
                    python TEXT,
                    pid INTEGER,
                    supervisor_mode INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    token_hash TEXT,
                    pending_token TEXT,
                    first_seen REAL,
                    last_seen REAL
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT DEFAULT 'queued',
                    created_at REAL,
                    dispatched_at REAL,
                    completed_at REAL,
                    ok INTEGER,
                    stdout TEXT,
                    stderr TEXT,
                    returncode INTEGER,
                    data_json TEXT,
                    elapsed_ms INTEGER
                );
                CREATE TABLE IF NOT EXISTS sync_files (
                    agent_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at REAL,
                    PRIMARY KEY (agent_id, path)
                );
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    session_hash TEXT PRIMARY KEY,
                    csrf_token TEXT NOT NULL,
                    ua_hash TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                """
            )

    # ---- Admin Sessions ----
    def create_session(self, ua_hash: str, ip: str) -> Tuple[str, str]:
        raw_sid = secrets.token_urlsafe(36)
        csrf = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO admin_sessions (session_hash, csrf_token, ua_hash, ip, created_at, expires_at) VALUES (?,?,?,?,?,?)",
                (_hash_token(raw_sid), csrf, ua_hash, ip, now, now + SESSION_TTL_SECONDS),
            )
        return raw_sid, csrf

    def get_session(self, raw_sid: str, ua_hash: str) -> Optional[Dict[str, Any]]:
        if not raw_sid:
            return None
        now = time.time()
        shash = _hash_token(raw_sid)
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM admin_sessions WHERE session_hash = ? AND expires_at > ?",
                (shash, now),
            ).fetchone()
            if not row:
                return None
            if not hmac.compare_digest(row["ua_hash"], ua_hash):
                return None
            return dict(row)

    def delete_session(self, raw_sid: str) -> None:
        if not raw_sid:
            return
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM admin_sessions WHERE session_hash = ?", (_hash_token(raw_sid),))

    def delete_all_sessions(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM admin_sessions")

    # ---- Agents ----
    def register_agent(self, info: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = str(info.get("agent_id", "")).strip()[:120]
        if not agent_id:
            raise ValueError("Missing agent_id")
        now = time.time()
        supplied_token = str(info.get("token", "")).strip()
        auto_ok = bool(HUB_AUTO_TOKEN) and bool(supplied_token) and hmac.compare_digest(supplied_token, HUB_AUTO_TOKEN)

        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if row is None:
                status = "approved" if auto_ok else "pending"
                raw_sess = secrets.token_urlsafe(36) if status == "approved" else None
                conn.execute(
                    """
                    INSERT INTO agents (agent_id, project_name, hostname, cwd, os, python, pid,
                                        supervisor_mode, status, token_hash, pending_token, first_seen, last_seen)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        agent_id,
                        str(info.get("project_name", "unknown"))[:120],
                        str(info.get("hostname", ""))[:120],
                        str(info.get("cwd", ""))[:300],
                        str(info.get("os", ""))[:120],
                        str(info.get("python", ""))[:40],
                        int(info.get("pid", 0) or 0),
                        1 if info.get("supervisor_mode") else 0,
                        status,
                        _hash_token(raw_sess) if raw_sess else None,
                        None,
                        now,
                        now,
                    ),
                )
            else:
                status = row["status"]
                raw_sess = None
                if status == "pending" and auto_ok:
                    status = "approved"
                    raw_sess = secrets.token_urlsafe(36)
                    conn.execute(
                        "UPDATE agents SET status='approved', token_hash=?, pending_token=NULL WHERE agent_id=?",
                        (_hash_token(raw_sess), agent_id),
                    )
                elif status == "approved":
                    if row["pending_token"]:
                        raw_sess = row["pending_token"]
                        conn.execute("UPDATE agents SET pending_token=NULL WHERE agent_id=?", (agent_id,))
                    else:
                        raw_sess = secrets.token_urlsafe(36)
                        conn.execute(
                            "UPDATE agents SET token_hash=? WHERE agent_id=?",
                            (_hash_token(raw_sess), agent_id),
                        )

                conn.execute(
                    """
                    UPDATE agents SET project_name=?, hostname=?, cwd=?, os=?, python=?,
                                      pid=?, supervisor_mode=?, last_seen=?
                    WHERE agent_id=?
                    """,
                    (
                        str(info.get("project_name", row["project_name"]))[:120],
                        str(info.get("hostname", row["hostname"]))[:120],
                        str(info.get("cwd", row["cwd"]))[:300],
                        str(info.get("os", row["os"]))[:120],
                        str(info.get("python", row["python"]))[:40],
                        int(info.get("pid", row["pid"]) or 0),
                        1 if info.get("supervisor_mode") else 0,
                        now,
                        agent_id,
                    ),
                )

            if status == "approved" and raw_sess:
                sync_rows = conn.execute(
                    "SELECT path, content FROM sync_files WHERE agent_id = ?", (agent_id,)
                ).fetchall()
                return {
                    "status": "approved",
                    "session_token": raw_sess,
                    "sync_files": [{"path": r["path"], "content": r["content"]} for r in sync_rows],
                }
            return {"status": status}

    def verify_agent_token(self, agent_id: str, bearer_token: str) -> bool:
        if not agent_id or not bearer_token:
            return False
        thash = _hash_token(bearer_token)
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT status, token_hash FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if not row or row["status"] != "approved" or not row["token_hash"]:
                return False
            ok = hmac.compare_digest(row["token_hash"], thash)
            if ok:
                conn.execute("UPDATE agents SET last_seen = ? WHERE agent_id = ?", (time.time(), agent_id))
            return ok

    def approve_agent(self, agent_id: str) -> bool:
        raw_sess = secrets.token_urlsafe(36)
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE agents SET status='approved', token_hash=?, pending_token=? WHERE agent_id=?",
                (_hash_token(raw_sess), raw_sess, agent_id),
            )
            return cur.rowcount > 0

    def revoke_agent(self, agent_id: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "UPDATE agents SET status='revoked', token_hash=NULL, pending_token=NULL WHERE agent_id=?",
                (agent_id,),
            )
            return cur.rowcount > 0

    def delete_agent(self, agent_id: str) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM sync_files WHERE agent_id = ?", (agent_id,))
            conn.execute("DELETE FROM tasks WHERE agent_id = ?", (agent_id,))
            conn.execute("DELETE FROM agents WHERE agent_id = ?", (agent_id,))

    def list_agents(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """
                SELECT agent_id, project_name, hostname, cwd, os, python, pid,
                       supervisor_mode, status, first_seen, last_seen
                FROM agents ORDER BY last_seen DESC
                """
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["online"] = (now - (d["last_seen"] or 0)) < 45
                out.append(d)
            return out

    # ---- Tasks & Auto-Sync ----
    def enqueue_task(self, agent_id: str, payload: Dict[str, Any], save_sync: bool = False) -> str:
        task_id = uuid.uuid4().hex[:12]
        action = str(payload.get("action", "")).strip().lower()
        task_obj = dict(payload)
        task_obj["id"] = task_id
        now = time.time()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, agent_id, action, payload_json, status, created_at)
                VALUES (?,?,?,?, 'queued', ?)
                """,
                (task_id, agent_id, action, json.dumps(task_obj), now),
            )
            if save_sync and action in ("write_file", "upload_and_run") and payload.get("path"):
                cval = str(payload.get("content", ""))
                if payload.get("encoding") == "base64" and not cval.startswith("__B64__:"):
                    cval = "__B64__:" + cval
                conn.execute(
                    """
                    INSERT INTO sync_files (agent_id, path, content, updated_at)
                    VALUES (?,?,?,?)
                    ON CONFLICT(agent_id, path) DO UPDATE SET content=excluded.content, updated_at=excluded.updated_at
                    """,
                    (agent_id, str(payload["path"]), cval, now),
                )
        return task_id

    def pop_queued_tasks(self, agent_id: str) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT id, payload_json FROM tasks WHERE agent_id = ? AND status = 'queued' ORDER BY created_at ASC LIMIT 10",
                (agent_id,),
            ).fetchall()
            tasks = []
            for r in rows:
                conn.execute(
                    "UPDATE tasks SET status = 'dispatched', dispatched_at = ? WHERE id = ?",
                    (now, r["id"]),
                )
                tasks.append(json.loads(r["payload_json"]))
            return tasks

    def save_task_result(self, res: Dict[str, Any]) -> None:
        task_id = str(res.get("task_id", ""))
        if not task_id:
            return
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'done', completed_at = ?, ok = ?, stdout = ?, stderr = ?,
                    returncode = ?, data_json = ?, elapsed_ms = ?
                WHERE id = ?
                """,
                (
                    time.time(),
                    1 if res.get("ok") else 0,
                    str(res.get("stdout", "")),
                    str(res.get("stderr", "")),
                    int(res.get("returncode", 0) or 0),
                    json.dumps(res.get("data")) if res.get("data") is not None else None,
                    int(res.get("elapsed_ms", 0) or 0),
                    task_id,
                ),
            )

    def list_tasks(self, agent_id: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            if agent_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
                    (agent_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json"))
                dj = d.pop("data_json")
                d["data"] = json.loads(dj) if dj else None
                out.append(d)
            return out

    def list_sync_files(self, agent_id: str) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT path, length(content) AS bytes, updated_at FROM sync_files WHERE agent_id = ? ORDER BY updated_at DESC",
                (agent_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_sync_file(self, agent_id: str, path: str) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM sync_files WHERE agent_id = ? AND path = ?", (agent_id, path))


# ==============================================================================
# BRUTE-FORCE RATE LIMITER
# ==============================================================================
class LoginRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}

    def check_locked(self, ip: str) -> int:
        now = time.time()
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > now:
                return int(until - now)
            return 0

    def record_failure(self, ip: str) -> int:
        now = time.time()
        with self._lock:
            hist = [t for t in self._attempts.get(ip, []) if now - t < LOCKOUT_SECONDS]
            hist.append(now)
            self._attempts[ip] = hist
            if len(hist) >= MAX_LOGIN_ATTEMPTS:
                self._locked_until[ip] = now + LOCKOUT_SECONDS
                self._attempts[ip] = []
                return LOCKOUT_SECONDS
            return 0

    def clear(self, ip: str) -> None:
        with self._lock:
            self._attempts.pop(ip, None)
            self._locked_until.pop(ip, None)


STORE = HubStore(HUB_DB_PATH)
RATE_LIMITER = LoginRateLimiter()


# ==============================================================================
# EMBEDDED UI (Lock Screen + Authenticated Control Panel)
# ==============================================================================
LOGIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Restricted Access</title>
<style>
  *{box-sizing:border-box;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f17;color:#e5e7eb}
  .card{width:100%;max-width:360px;background:#111827;border:1px solid #1f2937;border-radius:14px;padding:28px;box-shadow:0 20px 50px rgba(0,0,0,.5)}
  h1{margin:0 0 6px;font-size:20px;font-weight:700;color:#f9fafb}
  p{margin:0 0 20px;font-size:13px;color:#9ca3af}
  input{width:100%;padding:12px 14px;border-radius:10px;border:1px solid #374151;background:#0b0f17;color:#f9fafb;font-size:15px;outline:none}
  input:focus{border-color:#3b82f6}
  button{width:100%;margin-top:14px;padding:12px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:15px;font-weight:600;cursor:pointer}
  button:hover{background:#1d4ed8}
  button:disabled{opacity:.6;cursor:not-allowed}
  .err{margin-top:12px;font-size:13px;color:#f87171;min-height:18px}
</style>
</head>
<body>
  <form class="card" id="f">
    <h1>Central Hub Lock</h1>
    <p>Authorized access only.</p>
    <input id="pw" type="password" placeholder="Enter Hub Password" autocomplete="current-password" required autofocus>
    <button id="btn" type="submit">Unlock Hub</button>
    <div class="err" id="err"></div>
  </form>
<script>
document.getElementById('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = document.getElementById('btn'), err = document.getElementById('err'), pw = document.getElementById('pw');
  btn.disabled = true; err.textContent = '';
  try {
    const r = await fetch('/api/auth/login', {
      method: 'POST', headers: {'Content-Type':'application/json'},
      body: JSON.stringify({password: pw.value})
    });
    const d = await r.json().catch(()=>({}));
    if (r.ok) { location.reload(); }
    else { err.textContent = d.error || 'Access denied'; pw.value = ''; pw.focus(); }
  } catch { err.textContent = 'Connection error'; }
  btn.disabled = false;
});
</script>
</body>
</html>"""


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Central Hub Control</title>
<style>
  *{box-sizing:border-box;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;background:#0b0f17;color:#e5e7eb;font-size:14px}
  header{display:flex;justify-content:space-between;align-items:center;padding:12px 20px;background:#111827;border-bottom:1px solid #1f2937}
  header h1{margin:0;font-size:16px;font-weight:700;color:#60a5fa}
  .wrap{display:grid;grid-template-columns:300px 1fr;min-height:calc(100vh - 51px)}
  @media(max-width:860px){.wrap{grid-template-columns:1fr}}
  .side{background:#0f1623;border-right:1px solid #1f2937;padding:14px;overflow-y:auto}
  .main{padding:16px;overflow-y:auto}
  .sec-title{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#9ca3af;margin:12px 0 8px;font-weight:700}
  .agent{padding:10px;border:1px solid #1f2937;border-radius:10px;background:#111827;margin-bottom:8px;cursor:pointer}
  .agent.active{border-color:#3b82f6;background:#172033}
  .row{display:flex;justify-content:space-between;align-items:center;gap:6px}
  .badge{font-size:11px;padding:2px 7px;border-radius:99px;font-weight:600}
  .on{background:#064e3b;color:#34d399}.off{background:#374151;color:#9ca3af}.pend{background:#78350f;color:#fbbf24}.rev{background:#7f1d1d;color:#fca5a5}
  .muted{color:#9ca3af;font-size:12px;word-break:break-all}
  button{padding:7px 11px;border-radius:8px;border:1px solid #374151;background:#1f2937;color:#f3f4f6;cursor:pointer;font-size:12px;font-weight:600}
  button:hover{background:#374151}
  button.pri{background:#2563eb;border-color:#2563eb;color:#fff}button.pri:hover{background:#1d4ed8}
  button.ok{background:#059669;border-color:#059669;color:#fff}
  button.dan{background:#b91c1c;border-color:#b91c1c;color:#fff}
  .tabs{display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap}
  .tab.active{background:#2563eb;border-color:#2563eb;color:#fff}
  .panel{background:#111827;border:1px solid #1f2937;border-radius:12px;padding:14px;margin-bottom:14px}
  input,textarea,select{width:100%;padding:9px 11px;border-radius:8px;border:1px solid #374151;background:#0b0f17;color:#f9fafb;font-size:13px;margin-bottom:8px}
  textarea{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;min-height:130px;resize:vertical}
  pre{background:#090d14;border:1px solid #1f2937;border-radius:8px;padding:10px;overflow-x:auto;font-size:12px;white-space:pre-wrap;word-break:break-word;margin:6px 0}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  .file-item{display:flex;justify-content:space-between;padding:6px 8px;border-bottom:1px solid #1f2937;cursor:pointer;font-family:monospace;font-size:12px}
  .file-item:hover{background:#1f2937}
</style>
</head>
<body>
<header>
  <h1>Central Hub Control</h1>
  <div class="row">
    <button onclick="refreshAll()">Refresh</button>
    <button class="dan" onclick="logoutAll()">Revoke All Sessions</button>
    <button onclick="logout()">Logout</button>
  </div>
</header>
<div class="wrap">
  <aside class="side">
    <div class="sec-title">Pending Approval</div>
    <div id="pendingList"></div>
    <div class="sec-title">Approved Agents</div>
    <div id="agentList"></div>
  </aside>
  <main class="main">
    <div id="noSel" class="panel muted">Select an approved agent on the left to control it live.</div>
    <div id="ctrl" style="display:none">
      <div class="panel">
        <div class="row">
          <div><strong id="selTitle"></strong> <span id="selMeta" class="muted"></span></div>
          <div class="row">
            <button onclick="sendTask({action:'ping'})">Ping</button>
            <button onclick="sendTask({action:'list_bg'})">BG List</button>
            <button class="pri" onclick="sendTask({action:'restart_main'})">Soft Restart App</button>
            <button class="dan" onclick="revokeSelected()">Revoke</button>
          </div>
        </div>
      </div>

      <div class="tabs">
        <button class="tab active" onclick="showTab('cmd',this)">Run Script / Cmd</button>
        <button class="tab" onclick="showTab('upload',this)">Upload File (Run / Replace)</button>
        <button class="tab" onclick="showTab('files',this)">Live File Editor</button>
        <button class="tab" onclick="showTab('bg',this)">Background Workers</button>
      </div>

      <div id="tab-cmd" class="panel">
        <div class="grid2">
          <div>
            <label class="muted">Action</label>
            <select id="cmdType">
              <option value="run_script">Run Inline Script (Zero Restart)</option>
              <option value="run_cmd">Run Shell Command</option>
            </select>
          </div>
          <div>
            <label class="muted">Runtime / Optional CWD</label>
            <div class="grid2">
              <select id="runtime"><option value="python">Python</option><option value="node">Node.js</option><option value="bash">Bash</option></select>
              <input id="cwd" placeholder="cwd (optional)">
            </div>
          </div>
        </div>
        <div class="row" style="margin-bottom:6px">
          <span class="muted">Script / Command</span>
          <div class="row">
            <button type="button" onclick="boxSelect('codeInput')">Select All</button>
            <button type="button" onclick="boxCopy('codeInput',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('codeInput')">Clear</button>
          </div>
        </div>
        <textarea id="codeInput" placeholder="print('Hello from live agent!')"></textarea>
        <button class="pri" onclick="runCmdOrScript()">Execute Now</button>
      </div>

      <div id="tab-upload" class="panel" style="display:none">
        <div class="muted" style="margin-bottom:8px">Select any file (.py, .js, .sh, .json, etc.) — its code loads below so you can review/edit the filename or code, then push or run directly (no agent update needed).</div>
        <input type="file" id="upFile" onchange="onUploadPick()">
        <div id="upInfo" class="muted" style="margin-bottom:8px"></div>
        <div class="grid2">
          <div>
            <label class="muted">Save / Replace Path on Server</label>
            <input id="upPath" placeholder="e.g. script.py or subfolder/app.py" oninput="this.dataset.auto='0'">
          </div>
          <div>
            <label class="muted">Runtime (for Run) & Optional CWD</label>
            <div class="grid2">
              <select id="upRuntime">
                <option value="auto">Auto-detect</option>
                <option value="python">Python</option>
                <option value="node">Node.js</option>
                <option value="bash">Bash / sh</option>
              </select>
              <input id="upCwd" placeholder="cwd (optional)">
            </div>
          </div>
        </div>
        <div class="row" style="margin-bottom:6px">
          <span class="muted">Uploaded File Code (Editable before Push / Run)</span>
          <div class="row">
            <button type="button" onclick="boxSelect('upCode')">Select All</button>
            <button type="button" onclick="boxCopy('upCode',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('upCode')">Clear</button>
          </div>
        </div>
        <textarea id="upCode" style="min-height:180px" placeholder="Select a file above to load its code here, or write directly..."></textarea>
        <input id="upCustomCmd" placeholder="Optional custom run command (leave blank to auto-run saved file)">
        <div class="row" style="flex-wrap:wrap;margin-top:6px">
          <label class="muted"><input type="checkbox" id="upSync" style="width:auto;margin:0 6px 0 0">Save to Auto-Sync (persist across cloud restarts)</label>
          <div class="row">
            <button class="ok" onclick="uploadAction('save')">Save / Replace File</button>
            <button class="pri" onclick="uploadAction('run')">Save & Run Now</button>
            <button onclick="uploadAction('bg')">Save & Run Background</button>
          </div>
        </div>
      </div>

      <div id="tab-files" class="panel" style="display:none">
        <div class="row" style="margin-bottom:8px">
          <input id="dirPath" value="." style="margin:0" placeholder="Directory path (e.g. . or /tmp)">
          <button onclick="browseDir()">List</button>
        </div>
        <div id="fileList" style="max-height:170px;overflow-y:auto;border:1px solid #1f2937;border-radius:8px;margin-bottom:10px"></div>
        <div class="row" style="margin-bottom:8px">
          <input id="filePath" style="margin:0" placeholder="File path to read / edit / create">
          <button onclick="readFile()">Read</button>
          <button class="dan" onclick="deleteFile()">Delete</button>
        </div>
        <div class="row" style="margin-bottom:6px">
          <span class="muted">File Content</span>
          <div class="row">
            <button type="button" onclick="boxSelect('fileContent')">Select All</button>
            <button type="button" onclick="boxCopy('fileContent',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('fileContent')">Clear</button>
          </div>
        </div>
        <textarea id="fileContent" placeholder="File content..."></textarea>
        <div class="row">
          <label class="muted"><input type="checkbox" id="saveSync" style="width:auto;margin:0 6px 0 0">Save to Auto-Sync (auto-restore on cloud restart)</label>
          <button class="ok" onclick="writeFile()">Save File Live</button>
        </div>
      </div>

      <div id="tab-bg" class="panel" style="display:none">
        <div class="grid2">
          <input id="bgName" placeholder="Worker name (e.g. worker1)">
          <input id="bgCmd" placeholder="Command (e.g. python3 worker.py)">
        </div>
        <div class="row">
          <button class="ok" onclick="startBg()">Start Background Script</button>
          <button class="dan" onclick="stopBg()">Stop By Name</button>
        </div>
      </div>

      <div class="sec-title">Live Task Results & Audit Log</div>
      <div id="taskLog"></div>
    </div>
  </main>
</div>
<script>
const CSRF = __CSRF_JSON__;
let agents = [], selectedId = null;

async function api(url, opts={}) {
  opts.headers = Object.assign({'Content-Type':'application/json','X-CSRF-Token':CSRF}, opts.headers||{});
  const r = await fetch(url, opts);
  if (r.status === 401) { location.reload(); return null; }
  return r.json();
}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
let _lastFiles = [];
function openFileIdx(i){const f=_lastFiles[i];if(!f)return;if(f.is_dir){document.getElementById('dirPath').value=f.path;browseDir();}else{document.getElementById('filePath').value=f.path;readFile();}}

async function refreshAll() {
  const data = await api('/api/admin/agents');
  if (!data) return;
  agents = data.agents || [];
  renderAgents();
  if (selectedId) refreshTasks();
}

function renderAgents() {
  const pend = agents.filter(a=>a.status==='pending');
  const appr = agents.filter(a=>a.status!=='pending');
  document.getElementById('pendingList').innerHTML = pend.length ? pend.map(a=>`
    <div class="agent">
      <div class="row"><strong>${esc(a.project_name)}</strong><span class="badge pend">pending</span></div>
      <div class="muted">${esc(a.agent_id)}<br>${esc(a.hostname)} • ${esc(a.cwd)}</div>
      <div class="row" style="margin-top:8px">
        <button class="ok" onclick="approve('${esc(a.agent_id)}')">Approve</button>
        <button class="dan" onclick="delAgent('${esc(a.agent_id)}')">Reject</button>
      </div>
    </div>`).join('') : '<div class="muted">None</div>';

  document.getElementById('agentList').innerHTML = appr.length ? appr.map(a=>`
    <div class="agent ${a.agent_id===selectedId?'active':''}" onclick="selectAgent('${esc(a.agent_id)}')">
      <div class="row"><strong>${esc(a.project_name)}</strong>
        <span class="badge ${a.status==='revoked'?'rev':(a.online?'on':'off')}">${a.status==='revoked'?'revoked':(a.online?'online':'offline')}</span>
      </div>
      <div class="muted">${esc(a.agent_id)}<br>${esc(a.os)}</div>
    </div>`).join('') : '<div class="muted">No agents yet</div>';
}

function selectAgent(id) {
  selectedId = id;
  const a = agents.find(x=>x.agent_id===id);
  document.getElementById('noSel').style.display = 'none';
  document.getElementById('ctrl').style.display = 'block';
  document.getElementById('selTitle').textContent = a ? `${a.project_name} (${a.agent_id})` : id;
  document.getElementById('selMeta').textContent = a ? `• ${a.cwd}` : '';
  renderAgents();
  refreshTasks();
}

async function approve(id){ await api('/api/admin/approve',{method:'POST',body:JSON.stringify({agent_id:id})}); refreshAll(); }
async function delAgent(id){ await api('/api/admin/delete',{method:'POST',body:JSON.stringify({agent_id:id})}); if(selectedId===id){selectedId=null;document.getElementById('ctrl').style.display='none';document.getElementById('noSel').style.display='block';} refreshAll(); }
async function revokeSelected(){ if(!selectedId) return; await api('/api/admin/revoke',{method:'POST',body:JSON.stringify({agent_id:selectedId})}); refreshAll(); }

async function sendTask(payload, saveSync=false) {
  if (!selectedId) return;
  await api('/api/admin/task', {method:'POST', body:JSON.stringify({agent_id:selectedId, payload, save_sync:saveSync})});
  setTimeout(refreshTasks, 600);
}

function runCmdOrScript() {
  const type = document.getElementById('cmdType').value;
  const code = document.getElementById('codeInput').value;
  const cwd = document.getElementById('cwd').value.trim();
  const payload = type==='run_cmd' ? {action:'run_cmd', cmd:code} : {action:'run_script', runtime:document.getElementById('runtime').value, code};
  if (cwd) payload.cwd = cwd;
  sendTask(payload);
}

function browseDir(){ sendTask({action:'list_files', path:document.getElementById('dirPath').value.trim()||'.'}); }
function readFile(){ const p=document.getElementById('filePath').value.trim(); if(p) sendTask({action:'read_file', path:p}); }
function writeFile(){ const p=document.getElementById('filePath').value.trim(); if(p) sendTask({action:'write_file', path:p, content:document.getElementById('fileContent').value}, document.getElementById('saveSync').checked); }
function deleteFile(){ const p=document.getElementById('filePath').value.trim(); if(p && confirm('Delete '+p+'?')) sendTask({action:'delete_file', path:p}); }
function startBg(){ sendTask({action:'exec_bg', name:document.getElementById('bgName').value.trim()||'worker', cmd:document.getElementById('bgCmd').value.trim()}); }
function stopBg(){ sendTask({action:'stop_bg', name:document.getElementById('bgName').value.trim()}); }

function boxSelect(id) {
  const el = document.getElementById(id);
  if (!el) return;
  el.disabled = false;
  el.focus();
  el.select();
}
async function boxCopy(id, btn) {
  const el = document.getElementById(id);
  if (!el) return;
  try {
    await navigator.clipboard.writeText(el.value);
    const old = btn.textContent;
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = old; }, 1200);
  } catch {
    el.focus(); el.select(); document.execCommand('copy');
  }
}
function boxClear(id) {
  const el = document.getElementById(id);
  if (!el) return;
  if (id === 'upCode') { _upBinaryB64 = null; const f = document.getElementById('upFile'); if (f) f.value = ''; }
  el.disabled = false;
  el.value = '';
  el.focus();
}

function showTab(name, btn) {
  ['cmd','upload','files','bg'].forEach(t=>document.getElementById('tab-'+t).style.display=(t===name?'block':'none'));
  document.querySelectorAll('.tab').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');
}

let _upBinaryB64 = null;

function _detectRuntime(path) {
  const lower = (path || '').toLowerCase();
  if (lower.endsWith('.js') || lower.endsWith('.mjs')) return 'node';
  if (lower.endsWith('.sh') || lower.endsWith('.bash')) return 'bash';
  return 'python';
}

function _isTextFile(name) {
  return /\.(py|js|mjs|ts|sh|bash|json|txt|md|html|css|yml|yaml|toml|ini|cfg|env|xml|csv|sql|dockerfile)$/i.test(name);
}

function onUploadPick() {
  const f = document.getElementById('upFile').files[0];
  if (!f) return;
  const pathEl = document.getElementById('upPath');
  if (!pathEl.value.trim() || pathEl.dataset.auto === '1') {
    pathEl.value = f.name;
    pathEl.dataset.auto = '1';
  }
  const codeEl = document.getElementById('upCode');
  const reader = new FileReader();
  if (_isTextFile(f.name) || f.type.startsWith('text/')) {
    _upBinaryB64 = null;
    codeEl.disabled = false;
    reader.onload = () => {
      codeEl.value = String(reader.result || '');
      document.getElementById('upInfo').textContent = `Loaded into editor: ${f.name} (${(f.size/1024).toFixed(1)} KB) — edit if needed, then Save or Run.`;
    };
    reader.readAsText(f);
  } else {
    reader.onload = () => {
      _upBinaryB64 = String(reader.result || '').split(',')[1] || '';
      codeEl.value = `[Binary file ready: ${f.name}, ${(f.size/1024).toFixed(1)} KB]`;
      codeEl.disabled = true;
      document.getElementById('upInfo').textContent = `Binary file loaded: ${f.name} (${(f.size/1024).toFixed(1)} KB)`;
    };
    reader.readAsDataURL(f);
  }
}

async function uploadAction(mode) {
  const targetPath = document.getElementById('upPath').value.trim();
  const codeVal = document.getElementById('upCode').value;
  if (!targetPath) { alert('Please enter a Save / Replace Path.'); return; }
  if (!_upBinaryB64 && !codeVal && !confirm('File content is empty. Continue?')) return;

  const saveSync = document.getElementById('upSync').checked;
  const cwd = document.getElementById('upCwd').value.trim();
  let runtime = document.getElementById('upRuntime').value;
  if (runtime === 'auto') runtime = _detectRuntime(targetPath);
  const customCmd = document.getElementById('upCustomCmd').value.trim();

  // Step 1: Push file using ONLY existing hub_agent.py actions (zero agent changes needed!)
  if (_upBinaryB64) {
    const pyWrite = `import base64, pathlib\np = pathlib.Path(${JSON.stringify(targetPath)})\np.parent.mkdir(parents=True, exist_ok=True)\np.write_bytes(base64.b64decode(${JSON.stringify(_upBinaryB64)}))\nprint(f'Saved binary {p} ({p.stat().st_size} bytes)')`;
    const p1 = {action: 'run_script', runtime: 'python', code: pyWrite};
    if (cwd) p1.cwd = cwd;
    await sendTask(p1, false);
  } else {
    await sendTask({action: 'write_file', path: targetPath, content: codeVal}, saveSync);
  }

  // Step 2: Run immediately (foreground or background) if requested
  if (mode === 'run') {
    const p2 = customCmd ? {action: 'run_cmd', cmd: customCmd} : {action: 'run_script', runtime, path: targetPath};
    if (cwd) p2.cwd = cwd;
    await sendTask(p2, false);
  } else if (mode === 'bg') {
    const bin = runtime === 'node' ? 'node' : (runtime === 'bash' ? 'sh' : 'python3');
    const cmd = customCmd || `${bin} ${JSON.stringify(targetPath)}`;
    const bgName = targetPath.split('/').pop().replace(/\.[^.]+$/, '') || 'worker';
    const p2 = {action: 'exec_bg', name: bgName, cmd};
    if (cwd) p2.cwd = cwd;
    await sendTask(p2, false);
  }
}

let lastReadTaskId = null;
async function refreshTasks() {
  if (!selectedId) return;
  const res = await api('/api/admin/tasks?agent_id=' + encodeURIComponent(selectedId));
  if (!res) return;
  const tasks = res.tasks || [];
  const latestList = tasks.find(t=>t.action==='list_files' && t.status==='done' && Array.isArray(t.data));
  if (latestList) {
    _lastFiles = latestList.data;
    document.getElementById('fileList').innerHTML = _lastFiles.map((f,i)=>`
      <div class="file-item" onclick="openFileIdx(${i})">
        <span>${f.is_dir?'[DIR] ':'      '}${esc(f.name)}</span><span class="muted">${f.is_dir?'':f.size+' B'}</span>
      </div>`).join('');
  }
  const latestRead = tasks.find(t=>t.action==='read_file' && t.status==='done' && t.data && t.data.content!==undefined);
  if (latestRead && latestRead.id !== lastReadTaskId) {
    lastReadTaskId = latestRead.id;
    document.getElementById('filePath').value = latestRead.data.path || '';
    document.getElementById('fileContent').value = latestRead.data.content || '';
  }

  document.getElementById('taskLog').innerHTML = tasks.map(t=>`
    <div class="panel">
      <div class="row">
        <strong>${esc(t.action)}</strong>
        <span class="badge ${t.status==='done'?(t.ok?'on':'rev'):'pend'}">${esc(t.status)}${t.elapsed_ms?' • '+t.elapsed_ms+'ms':''}</span>
      </div>
      ${t.stdout?`<pre>${esc(t.stdout)}</pre>`:''}
      ${t.stderr?`<pre style="color:#fca5a5">${esc(t.stderr)}</pre>`:''}
      ${t.data && t.action!=='list_files' && t.action!=='read_file'?`<pre>${esc(JSON.stringify(t.data,null,2))}</pre>`:''}
    </div>`).join('') || '<div class="muted">No tasks yet</div>';
}

async function logout(){ await api('/api/auth/logout',{method:'POST'}); location.reload(); }
async function logoutAll(){ if(confirm('Log out all devices?')){ await api('/api/auth/logout_all',{method:'POST'}); location.reload(); } }

refreshAll();
setInterval(refreshAll, 3000);
</script>
</body>
</html>"""


class HubHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ==============================================================================
# HTTP REQUEST HANDLER (Hub + Streaming Zero-Overhead Reverse Proxy)
# ==============================================================================
class HubHandler(BaseHTTPRequestHandler):
    server_version = "Hub"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[central_hub {ts}] {self._client_ip()} - {fmt % args}\n")

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return xff or (self.client_address[0] if self.client_address else "unknown")

    def _ua_hash(self) -> str:
        ua = self.headers.get("User-Agent", "")
        return hashlib.sha256(ua.encode("utf-8")).hexdigest()[:32]

    def _is_https(self) -> bool:
        return FORCE_SECURE_COOKIE or self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _is_hub_route(self, path: str) -> bool:
        if path == HUB_PATH or path == HUB_PATH + "/":
            return True
        if path.startswith(("/api/agent/", "/api/auth/", "/api/admin/")):
            return True
        if not UPSTREAM_URL and path in ("/", "/health"):
            return True
        return False

    def _proxy_upstream(self, method: str) -> None:
        if not UPSTREAM_URL:
            return self._send_json(404, {"error": "Not found"})

        u = urllib.parse.urlparse(UPSTREAM_URL)
        conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        port = u.port or (443 if u.scheme == "https" else 80)

        length = int(self.headers.get("Content-Length", "0") or 0)
        is_chunked_req = "chunked" in (self.headers.get("Transfer-Encoding", "").lower())

        fwd_headers: Dict[str, str] = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl not in _HOP_BY_HOP and kl != "host":
                fwd_headers[k] = v
        if self.headers.get("Host"):
            fwd_headers["Host"] = self.headers["Host"]
        fwd_headers["X-Forwarded-For"] = self._client_ip()
        fwd_headers["X-Forwarded-Proto"] = "https" if self._is_https() else "http"
        if is_chunked_req:
            fwd_headers["Transfer-Encoding"] = "chunked"

        conn = conn_cls(u.hostname or "127.0.0.1", port, timeout=PROXY_TIMEOUT)
        headers_sent = False
        try:
            conn.putrequest(method, self.path, skip_host=("Host" in fwd_headers), skip_accept_encoding=True)
            for k, v in fwd_headers.items():
                conn.putheader(k, v)
            conn.endheaders()

            # Stream request body in 64KB chunks (supports multi-GB uploads with ~64KB RAM)
            if is_chunked_req:
                while True:
                    size_line = self.rfile.readline()
                    if not size_line:
                        break
                    chunk_size = int(size_line.strip().split(b";")[0], 16)
                    if chunk_size == 0:
                        self.rfile.readline()
                        conn.send(b"0\r\n\r\n")
                        break
                    data = self.rfile.read(chunk_size)
                    self.rfile.readline()
                    conn.send(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
            elif length > 0:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    conn.send(chunk)
                    remaining -= len(chunk)

            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in _HOP_BY_HOP:
                    self.send_header(k, v)
            self.end_headers()
            headers_sent = True

            if method != "HEAD" and resp.status not in (204, 304):
                reader = getattr(resp, "read1", resp.read)
                while True:
                    chunk = reader(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            if headers_sent:
                return
            req_path = urllib.parse.urlparse(self.path).path
            if method in ("GET", "HEAD") and req_path in ("/healthz", "/health"):
                if method == "HEAD":
                    self.send_response(200)
                    self.end_headers()
                    return
                return self._send_json(200, {"ok": True, "hub": "ready", "upstream": "starting"})
            self._send_json(502, {"error": f"Upstream app starting or unavailable: {type(exc).__name__}"})
        finally:
            conn.close()

    def _send_security_headers(self) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'",
        )

    def _send_json(self, code: int, obj: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(code)
        self._send_security_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("Payload too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _get_cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        try:
            c = http.cookies.SimpleCookie()
            c.load(raw)
            if name in c:
                return c[name].value
        except Exception:
            pass
        for part in raw.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k == name:
                return v.strip().strip('"')
        return ""

    def _require_admin(self, check_csrf: bool = False) -> Optional[Dict[str, Any]]:
        sid = self._get_cookie("hub_sid")
        sess = STORE.get_session(sid, self._ua_hash())
        if not sess:
            self._send_json(401, {"error": "Unauthorized"})
            return None
        if check_csrf:
            tok = self.headers.get("X-CSRF-Token", "")
            if not tok or not hmac.compare_digest(tok, sess["csrf_token"]):
                self._send_json(403, {"error": "Invalid CSRF token"})
                return None
        return sess

    def _bearer_token(self) -> str:
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    # ------------------------------------------------------------------
    # PROXY PASS-THROUGH FOR OTHER HTTP METHODS
    # ------------------------------------------------------------------
    def do_PUT(self) -> None:
        self._proxy_upstream("PUT")

    def do_PATCH(self) -> None:
        self._proxy_upstream("PATCH")

    def do_DELETE(self) -> None:
        self._proxy_upstream("DELETE")

    def do_OPTIONS(self) -> None:
        self._proxy_upstream("OPTIONS")

    def do_HEAD(self) -> None:
        self._proxy_upstream("HEAD")

    # ------------------------------------------------------------------
    # GET ROUTES
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not self._is_hub_route(path):
            return self._proxy_upstream("GET")

        if path == "/health" and not UPSTREAM_URL:
            return self._send_json(200, {"ok": True})

        # Main Dashboard Page (Password-protected)
        if path in (HUB_PATH, HUB_PATH + "/") or (not UPSTREAM_URL and path == "/"):
            sid = self._get_cookie("hub_sid")
            sess = STORE.get_session(sid, self._ua_hash())
            if not sess:
                return self._send_html(200, LOGIN_HTML)
            html = DASHBOARD_HTML.replace("__CSRF_JSON__", json.dumps(sess["csrf_token"]))
            return self._send_html(200, html)

        # Agent Poll Endpoint (Compatible with hub_agent.py)
        if path == "/api/agent/poll":
            agent_id = (qs.get("agent_id", [""])[0] or self.headers.get("X-Agent-ID", "")).strip()
            if not STORE.verify_agent_token(agent_id, self._bearer_token()):
                return self._send_json(401, {"error": "Unauthorized agent"})
            tasks = STORE.pop_queued_tasks(agent_id)
            return self._send_json(200, {"tasks": tasks})

        # Admin Read Endpoints
        if path == "/api/admin/agents":
            if not self._require_admin():
                return
            return self._send_json(200, {"agents": STORE.list_agents()})

        if path == "/api/admin/tasks":
            if not self._require_admin():
                return
            agent_id = qs.get("agent_id", [None])[0]
            return self._send_json(200, {"tasks": STORE.list_tasks(agent_id=agent_id)})

        if path == "/api/admin/sync_files":
            if not self._require_admin():
                return
            agent_id = qs.get("agent_id", [""])[0]
            return self._send_json(200, {"files": STORE.list_sync_files(agent_id)})

        return self._send_json(404, {"error": "Not found"})

    # ------------------------------------------------------------------
    # POST ROUTES
    # ------------------------------------------------------------------
    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if not self._is_hub_route(path):
            return self._proxy_upstream("POST")

        try:
            body = self._read_json()
        except Exception as exc:
            return self._send_json(400, {"error": str(exc)})

        # ---- Auth Login (Rate-Limited + Constant-Time) ----
        if path == "/api/auth/login":
            ip = self._client_ip()
            locked = RATE_LIMITER.check_locked(ip)
            if locked > 0:
                return self._send_json(429, {"error": f"Too many attempts. Locked for {locked}s."})

            pw = str(body.get("password", "")).strip()
            if not _verify_password(pw):
                time.sleep(1.2)
                lock_sec = RATE_LIMITER.record_failure(ip)
                msg = f"Too many attempts. Locked for {lock_sec}s." if lock_sec else "Invalid password"
                return self._send_json(429 if lock_sec else 401, {"error": msg})

            RATE_LIMITER.clear(ip)
            raw_sid, _csrf = STORE.create_session(self._ua_hash(), ip)
            cookie = f"hub_sid={raw_sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SECONDS}"
            if self._is_https():
                cookie += "; Secure"
            return self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": cookie})

        if path == "/api/auth/logout":
            sid = self._get_cookie("hub_sid")
            STORE.delete_session(sid)
            return self._send_json(
                200, {"ok": True}, extra_headers={"Set-Cookie": "hub_sid=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"}
            )

        if path == "/api/auth/logout_all":
            if not self._require_admin(check_csrf=True):
                return
            STORE.delete_all_sessions()
            return self._send_json(
                200, {"ok": True}, extra_headers={"Set-Cookie": "hub_sid=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"}
            )

        # ---- Agent Endpoints (Compatible with hub_agent.py) ----
        if path == "/api/agent/register":
            try:
                res = STORE.register_agent(body)
                return self._send_json(200, res)
            except Exception as exc:
                return self._send_json(400, {"error": str(exc)})

        if path == "/api/agent/result":
            agent_id = str(body.get("agent_id", "") or self.headers.get("X-Agent-ID", "")).strip()
            if not STORE.verify_agent_token(agent_id, self._bearer_token()):
                return self._send_json(401, {"error": "Unauthorized agent"})
            STORE.save_task_result(body)
            return self._send_json(200, {"ok": True})

        # ---- Admin Control Endpoints (Session + CSRF Required) ----
        if path == "/api/admin/approve":
            if not self._require_admin(check_csrf=True):
                return
            ok = STORE.approve_agent(str(body.get("agent_id", "")))
            return self._send_json(200 if ok else 404, {"ok": ok})

        if path == "/api/admin/revoke":
            if not self._require_admin(check_csrf=True):
                return
            ok = STORE.revoke_agent(str(body.get("agent_id", "")))
            return self._send_json(200 if ok else 404, {"ok": ok})

        if path == "/api/admin/delete":
            if not self._require_admin(check_csrf=True):
                return
            STORE.delete_agent(str(body.get("agent_id", "")))
            return self._send_json(200, {"ok": True})

        if path == "/api/admin/task":
            if not self._require_admin(check_csrf=True):
                return
            agent_id = str(body.get("agent_id", "")).strip()
            payload = body.get("payload") or {}
            save_sync = bool(body.get("save_sync", False))
            if not agent_id or not isinstance(payload, dict) or not payload.get("action"):
                return self._send_json(400, {"error": "Missing agent_id or payload.action"})
            tid = STORE.enqueue_task(agent_id, payload, save_sync=save_sync)
            return self._send_json(200, {"ok": True, "task_id": tid})

        if path == "/api/admin/delete_sync_file":
            if not self._require_admin(check_csrf=True):
                return
            STORE.delete_sync_file(str(body.get("agent_id", "")), str(body.get("path", "")))
            return self._send_json(200, {"ok": True})

        return self._send_json(404, {"error": "Not found"})


def main() -> None:
    global UPSTREAM_URL

    parser = argparse.ArgumentParser(description="Central Remote Hub Server")
    parser.add_argument("--exec", dest="exec_cmd", default=None, help="Existing app command to launch on internal UPSTREAM_PORT")
    parser.add_argument("--upstream", default=UPSTREAM_URL, help="Existing app URL to reverse-proxy")
    args = parser.parse_args()

    def _pick_free_port(exclude: int) -> int:
        for _ in range(10):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                cand = s.getsockname()[1]
                if cand != exclude:
                    return cand
        return 19000 if exclude != 19000 else 19001

    def _port_open(port_num: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port_num), timeout=0.25):
                return True
        except OSError:
            return False

    def _auto_detect_upstream(expected_port: int, public_port: int) -> None:
        global UPSTREAM_URL
        common = [expected_port, 8080, 8000, 5000, 3000, 7860, 8081, 9000, 4000]
        candidates = [c for i, c in enumerate(common) if c != public_port and c not in common[:i]]
        for _ in range(30):
            if _port_open(expected_port):
                return
            for cand in candidates:
                if cand != expected_port and _port_open(cand):
                    UPSTREAM_URL = f"http://127.0.0.1:{cand}"
                    sys.stderr.write(f"[central_hub] Auto-detected existing app on port {cand} -> {UPSTREAM_URL}\n")
                    return
            time.sleep(1.0)

    def _prepare_waitress_guard(public_port: int, internal_port: int, env: Dict[str, str]) -> None:
        """Prevents waitress multi-port apps (e.g. listen='...:PORT ...:8080 ...:8000') from leaking sockets on public_port."""
        try:
            guard_dir = os.path.join(tempfile.gettempdir(), ".hub_pyguard")
            os.makedirs(guard_dir, exist_ok=True)
            guard_code = (
                "import os\n"
                "try:\n"
                "    import waitress, waitress.server\n"
                "    _orig = waitress.create_server\n"
                "    _int = os.environ.get('_HUB_INTERNAL_PORT', '')\n"
                "    def _patched(app, **kw):\n"
                "        if _int:\n"
                "            kw['listen'] = f'0.0.0.0:{_int}'\n"
                "        return _orig(app, **kw)\n"
                "    waitress.create_server = _patched\n"
                "    waitress.server.create_server = _patched\n"
                "except Exception:\n"
                "    pass\n"
            )
            with open(os.path.join(guard_dir, "sitecustomize.py"), "w", encoding="utf-8") as f:
                f.write(guard_code)
            env["_HUB_PUBLIC_PORT"] = str(public_port)
            env["_HUB_INTERNAL_PORT"] = str(internal_port)
            prev_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{guard_dir}:{prev_pp}" if prev_pp else guard_dir
        except Exception:
            pass

    child_proc: Optional[subprocess.Popen] = None
    if args.exec_cmd:
        target_port = UPSTREAM_PORT if (UPSTREAM_PORT > 0 and UPSTREAM_PORT != PORT) else _pick_free_port(PORT)
        child_env = dict(os.environ)
        for k in ("PORT", "APP_PORT", "SERVER_PORT", "FLASK_RUN_PORT"):
            child_env[k] = str(target_port)
        _prepare_waitress_guard(PORT, target_port, child_env)
        if not UPSTREAM_URL:
            UPSTREAM_URL = f"http://127.0.0.1:{target_port}"
        sys.stderr.write(f"[central_hub] Starting existing app on auto internal PORT={target_port}: {args.exec_cmd}\n")
        child_proc = subprocess.Popen(args.exec_cmd, shell=True, env=child_env)
        threading.Thread(target=_auto_detect_upstream, args=(target_port, PORT), daemon=True).start()
    elif args.upstream:
        UPSTREAM_URL = args.upstream.rstrip("/")

    if os.environ.get("PASSWORD", "").strip():
        sys.stderr.write(f"[central_hub] Auth: PASSWORD loaded from ENV (length={len(ADMIN_PASSWORD)})\n")
    else:
        sys.stderr.write("[central_hub WARNING] PASSWORD env not set — using default PASSWORD!\n")

    servers: List[ThreadingHTTPServer] = []
    bound_ports: List[int] = []
    listen_ports = [PORT]
    if args.exec_cmd:
        for extra_p in (8080, 8000):
            if extra_p not in listen_ports:
                listen_ports.append(extra_p)

    for lp in listen_ports:
        try:
            srv = HubHTTPServer((HOST, lp), HubHandler)
            servers.append(srv)
            bound_ports.append(lp)
        except OSError as exc:
            if lp == PORT:
                raise
            sys.stderr.write(f"[central_hub] Extra port {lp} skipped ({exc})\n")

    def _shutdown(signum: int, _frame: Any) -> None:
        if child_proc and child_proc.poll() is None:
            try:
                child_proc.terminate()
            except Exception:
                pass
        for s in servers:
            threading.Thread(target=s.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    mode_info = f"Proxy -> {UPSTREAM_URL} | Hub UI at {HUB_PATH}" if UPSTREAM_URL else f"Standalone | Hub UI at / and {HUB_PATH}"
    sys.stderr.write(f"[central_hub] Listening on ports {bound_ports} ({mode_info})\n")
    for extra_srv in servers[1:]:
        threading.Thread(target=extra_srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if child_proc and child_proc.poll() is None:
            child_proc.terminate()
        for s in servers:
            s.server_close()


if __name__ == "__main__":
    main()