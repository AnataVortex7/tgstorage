#!/usr/bin/env python3
"""
Central Remote Hub Server (Universal Master Control — Single-File, Zero-Dependency, Proxy Mode)
===============================================================================================
Drop this single file into your PRIVATE repo (standalone OR inside an existing
project with ZERO changes to existing code). Uses ONLY Python 3 stdlib (~20MB RAM).

Features:
- Master Overview Grid ("All Projects" Home Tab) showing live status, hosting platform
  badge, account note, container RAM progress bar, HTTP health status, quick-links
  dropdown, GitHub repo link, Live Logs, Safe ENV, Soft Restart, and Control Panel.
- Full support for Static / URL-only projects (no hub_agent.py required) with
  background 5-minute HTTP health monitoring.
- 100% backward compatible with older hub_agent.py versions and all existing routes.
- Serves /api/agent/latest-script for 1-Click Self-Update across connected agents.

Usage:
  1) Inside an EXISTING repo (Zero code changes, Zero port conflict!):
       python3 central_hub.py --exec "node index.js"
  2) Standalone private repo (no existing app):
       python3 central_hub.py

All settings have defaults below and are automatically overridden by ENV vars:
  PASSWORD              - Admin dashboard login password (CHANGE VIA ENV!)
  PORT                  - Public HTTP listen port (default: 8080; Koyeb injects PORT)
  HOST                  - Bind address (default: 0.0.0.0)
  HUB_PATH              - Dashboard path in proxy mode (default: /hub)
  UPSTREAM_URL          - Optional manual upstream URL (e.g. http://127.0.0.1:9000)
  UPSTREAM_PORT         - Internal port passed to --exec app (default: 0 = auto free port)
  HUB_SECRET_KEY        - Optional HMAC signing secret (auto-generated & persisted in DB)
  HUB_TOKEN             - Optional pre-shared auto-approve token for private agents
  HUB_DB_PATH           - SQLite database file path (auto /data/hub_state.db if /data writable)
  HUB_HEALTH_INTERVAL   - Background URL health check interval in seconds (default: 300)
  SESSION_TTL_SECONDS   - Admin session lifetime in seconds (default: 43200 = 12h)
  MAX_LOGIN_ATTEMPTS    - Failed logins before IP lockout (default: 5)
  LOCKOUT_SECONDS       - Lockout duration in seconds (default: 900 = 15m)
  FORCE_SECURE_COOKIE   - "1" to always set Secure cookie flag (auto on HTTPS)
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
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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
HUB_AUTO_TOKEN = os.environ.get("HUB_TOKEN", "").strip()
HUB_HEALTH_INTERVAL = int(os.environ.get("HUB_HEALTH_INTERVAL", "300") or "300")


def _default_db_path() -> str:
    env_p = os.environ.get("HUB_DB_PATH", "").strip()
    if env_p:
        return env_p
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/hub_state.db"
    return "hub_state.db"


HUB_DB_PATH = _default_db_path()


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


def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _normalize_quick_links(raw: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if isinstance(raw, str):
        for item in raw.split(","):
            item = item.strip()
            if ":" in item:
                lbl, p = item.split(":", 1)
                lbl, p = lbl.strip(), p.strip()
                if lbl and p:
                    out.append({"label": lbl[:40], "path": p[:200]})
        return out
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("label") and item.get("path"):
                out.append({
                    "label": str(item["label"]).strip()[:40],
                    "path": str(item["path"]).strip()[:200],
                })
    return out


# ==============================================================================
# PERSISTENT SQLITE STORE (Thread-Safe + Idempotent Schema Migrations)
# ==============================================================================
_AGENT_EXTRA_COLUMNS: List[Tuple[str, str]] = [
    ("id_proof", "TEXT DEFAULT ''"),
    ("hosting_platform", "TEXT DEFAULT ''"),
    ("public_url", "TEXT DEFAULT ''"),
    ("deploy_url", "TEXT DEFAULT ''"),
    ("git_repo", "TEXT DEFAULT ''"),
    ("git_branch", "TEXT DEFAULT ''"),
    ("port", "INTEGER DEFAULT 0"),
    ("project_type", "TEXT DEFAULT ''"),
    ("detected_services_json", "TEXT DEFAULT '[]'"),
    ("quick_links_json", "TEXT DEFAULT '[]'"),
    ("capabilities_json", "TEXT DEFAULT '[]'"),
    ("agent_version", "TEXT DEFAULT ''"),
    ("last_ram_used_mb", "REAL DEFAULT 0"),
    ("last_ram_limit_mb", "REAL DEFAULT 0"),
    ("last_ram_pct", "REAL DEFAULT 0"),
    ("last_health_ok", "INTEGER DEFAULT -1"),
    ("last_health_status", "INTEGER DEFAULT 0"),
    ("last_health_latency_ms", "INTEGER DEFAULT 0"),
    ("last_health_checked", "REAL DEFAULT 0"),
    # User-editable manual metadata (never overwritten by agent re-register)
    ("display_name", "TEXT DEFAULT ''"),
    ("account_email_note", "TEXT DEFAULT ''"),
    ("custom_url_override", "TEXT DEFAULT ''"),
    ("custom_quick_links_json", "TEXT DEFAULT ''"),
    ("notes", "TEXT DEFAULT ''"),
    ("is_static", "INTEGER DEFAULT 0"),
]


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
                CREATE TABLE IF NOT EXISTS meta (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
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
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(agents)").fetchall()
            }
            for col_name, col_def in _AGENT_EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE agents ADD COLUMN {col_name} {col_def}")

    # ---- Key/Value Meta (e.g. Latest Agent Script) ----
    def set_meta(self, k: str, v: str) -> None:
        with self._lock, self._conn() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, v))

    def get_meta(self, k: str) -> Optional[str]:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
            return str(row["v"]) if row else None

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

    # ---- Agents & Projects ----
    def register_agent(self, info: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = str(info.get("agent_id", "")).strip()[:120]
        if not agent_id:
            raise ValueError("Missing agent_id")
        now = time.time()
        supplied_token = str(info.get("token", "")).strip()
        auto_ok = bool(HUB_AUTO_TOKEN) and bool(supplied_token) and hmac.compare_digest(supplied_token, HUB_AUTO_TOKEN)

        hosting_platform = str(info.get("hosting_platform", "")).strip()[:40]
        public_url = str(info.get("public_url", "")).strip()[:300]
        deploy_url = str(info.get("deploy_url", "")).strip()[:300]
        git_repo = str(info.get("git_repo", "")).strip()[:300]
        git_branch = str(info.get("git_branch", "")).strip()[:80]
        port = int(info.get("port", 0) or 0)
        project_type = str(info.get("project_type", "")).strip()[:60]
        detected_services = info.get("detected_services")
        quick_links = info.get("quick_links")
        capabilities = info.get("capabilities")
        agent_version = str(info.get("agent_version", "")).strip()[:30]
        ram_used = float(info.get("ram_used_mb", 0) or 0)
        ram_limit = float(info.get("ram_limit_mb", 0) or 0)
        ram_pct = float(info.get("ram_pct", 0) or 0)

        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            proof = str(info.get("id_proof", "")).strip()[:128]
            if proof and proof != "manual":
                proof = _hash_token(proof)
            saved_proof = (row["id_proof"] if row is not None else "") or ""
            if saved_proof and not auto_ok:
                if saved_proof != "manual":
                    # Same ID but no matching proof: give nothing and change nothing.
                    if not hmac.compare_digest(saved_proof, proof):
                        return {"status": "pending"}
                elif row["status"] == "approved" and not row["pending_token"]:
                    # No secret to check, so the admin has to approve again.
                    conn.execute("UPDATE agents SET status='pending', token_hash=NULL, last_seen=? WHERE agent_id=?", (now, agent_id))
                    return {"status": "pending"}

            if row is None:
                status = "approved" if auto_ok else "pending"
                raw_sess = secrets.token_urlsafe(36) if status == "approved" else None
                conn.execute(
                    """
                    INSERT INTO agents (
                        agent_id, project_name, hostname, cwd, os, python, pid,
                        supervisor_mode, status, token_hash, pending_token, first_seen, last_seen,
                        hosting_platform, public_url, deploy_url, git_repo, git_branch, port, project_type,
                        detected_services_json, quick_links_json, capabilities_json, agent_version,
                        last_ram_used_mb, last_ram_limit_mb, last_ram_pct, is_static
                    )
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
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
                        hosting_platform,
                        public_url,
                        deploy_url,
                        git_repo,
                        git_branch,
                        port,
                        project_type,
                        json.dumps(detected_services if isinstance(detected_services, list) else []),
                        json.dumps(_normalize_quick_links(quick_links)),
                        json.dumps(capabilities if isinstance(capabilities, list) else []),
                        agent_version,
                        ram_used,
                        ram_limit,
                        ram_pct,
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

                # Preserve existing discovered fields if an older agent doesn't send them
                conn.execute(
                    """
                    UPDATE agents SET
                        project_name=?, hostname=?, cwd=?, os=?, python=?,
                        pid=?, supervisor_mode=?, last_seen=?,
                        hosting_platform=?, public_url=?, deploy_url=?, git_repo=?, git_branch=?,
                        port=?, project_type=?, detected_services_json=?,
                        quick_links_json=?, capabilities_json=?, agent_version=?,
                        last_ram_used_mb=?, last_ram_limit_mb=?, last_ram_pct=?,
                        is_static=0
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
                        hosting_platform or row["hosting_platform"] or "",
                        public_url or row["public_url"] or "",
                        deploy_url or row["deploy_url"] or "",
                        git_repo or row["git_repo"] or "",
                        git_branch or row["git_branch"] or "",
                        port or int(row["port"] or 0),
                        project_type or row["project_type"] or "",
                        json.dumps(detected_services) if isinstance(detected_services, list) else (row["detected_services_json"] or "[]"),
                        json.dumps(_normalize_quick_links(quick_links)) if quick_links is not None else (row["quick_links_json"] or "[]"),
                        json.dumps(capabilities) if isinstance(capabilities, list) else (row["capabilities_json"] or "[]"),
                        agent_version or row["agent_version"] or "",
                        ram_used if ram_limit > 0 else float(row["last_ram_used_mb"] or 0),
                        ram_limit if ram_limit > 0 else float(row["last_ram_limit_mb"] or 0),
                        ram_pct if ram_limit > 0 else float(row["last_ram_pct"] or 0),
                        agent_id,
                    ),
                )

            if proof and (row is None or auto_ok):
                conn.execute("UPDATE agents SET id_proof=? WHERE agent_id=?", (proof, agent_id))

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

    def verify_agent_token(
        self,
        agent_id: str,
        bearer_token: str,
        ram_used_mb: Optional[float] = None,
        ram_limit_mb: Optional[float] = None,
        ram_pct: Optional[float] = None,
    ) -> bool:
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
                now = time.time()
                if ram_limit_mb and ram_limit_mb > 0 and ram_pct is not None:
                    conn.execute(
                        "UPDATE agents SET last_seen=?, last_ram_used_mb=?, last_ram_limit_mb=?, last_ram_pct=? WHERE agent_id=?",
                        (now, float(ram_used_mb or 0), float(ram_limit_mb), float(ram_pct), agent_id),
                    )
                else:
                    conn.execute("UPDATE agents SET last_seen = ? WHERE agent_id = ?", (now, agent_id))
            return ok

    def create_static_project(self, data: Dict[str, Any]) -> str:
        name = str(data.get("display_name") or data.get("project_name") or "").strip()[:120]
        url = str(data.get("public_url") or data.get("custom_url_override") or "").strip()[:300]
        if not name:
            raise ValueError("Project name is required")
        if url and not url.startswith(("http://", "https://")):
            url = "https://" + url
        agent_id = f"static-{uuid.uuid4().hex[:8]}"
        now = time.time()
        qlinks = _normalize_quick_links(data.get("quick_links"))
        if not qlinks and url:
            qlinks = [{"label": "Open App", "path": "/"}]
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, project_name, display_name, hostname, cwd, os, python, pid,
                    supervisor_mode, status, first_seen, last_seen,
                    hosting_platform, public_url, git_repo, project_type,
                    quick_links_json, account_email_note, notes, is_static
                )
                VALUES (?,?,?,?,?,?,?,?,0,'approved',?,?,?,?,?,?,?,?,?,1)
                """,
                (
                    agent_id,
                    name,
                    name,
                    "url-only",
                    "",
                    "URL Monitor",
                    "",
                    0,
                    now,
                    now,
                    str(data.get("hosting_platform", "local/vps")).strip()[:40] or "local/vps",
                    url,
                    str(data.get("git_repo", "")).strip()[:300],
                    str(data.get("project_type", "url-only")).strip()[:60] or "url-only",
                    json.dumps(qlinks),
                    str(data.get("account_email_note", "")).strip()[:160],
                    str(data.get("notes", "")).strip()[:1000],
                ),
            )
        return agent_id

    def update_project_meta(self, agent_id: str, data: Dict[str, Any]) -> bool:
        if not agent_id:
            return False
        display_name = str(data.get("display_name", "")).strip()[:120]
        account_note = str(data.get("account_email_note", "")).strip()[:160]
        custom_url = str(data.get("custom_url_override", "")).strip()[:300]
        if custom_url and not custom_url.startswith(("http://", "https://")):
            custom_url = "https://" + custom_url
        notes = str(data.get("notes", "")).strip()[:2000]
        raw_qlinks = data.get("custom_quick_links")
        custom_qlinks_json = ""
        if raw_qlinks is not None:
            norm = _normalize_quick_links(raw_qlinks)
            custom_qlinks_json = json.dumps(norm) if norm else ""

        git_repo = data.get("git_repo")
        hosting_platform = data.get("hosting_platform")

        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT agent_id, git_repo, hosting_platform FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if not row:
                return False
            new_git = str(git_repo).strip()[:300] if git_repo is not None else (row["git_repo"] or "")
            new_plat = str(hosting_platform).strip()[:40] if hosting_platform is not None else (row["hosting_platform"] or "")
            conn.execute(
                """
                UPDATE agents SET
                    display_name=?, account_email_note=?, custom_url_override=?,
                    custom_quick_links_json=?, notes=?, git_repo=?, hosting_platform=?
                WHERE agent_id=?
                """,
                (display_name, account_note, custom_url, custom_qlinks_json, notes, new_git, new_plat, agent_id),
            )
            return True

    def update_health_status(self, agent_id: str, ok: bool, status_code: int, latency_ms: int) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                UPDATE agents
                SET last_health_ok=?, last_health_status=?, last_health_latency_ms=?, last_health_checked=?
                WHERE agent_id=?
                """,
                (1 if ok else 0, int(status_code or 0), int(latency_ms or 0), time.time(), agent_id),
            )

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
                "SELECT * FROM agents ORDER BY is_static ASC, last_seen DESC"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d.pop("token_hash", None)
                d.pop("pending_token", None)
                d.pop("id_proof", None)
                is_static = bool(d.get("is_static"))
                d["is_static"] = is_static
                d["detected_services"] = _safe_json_loads(d.pop("detected_services_json", "[]"), [])
                auto_ql = _safe_json_loads(d.pop("quick_links_json", "[]"), [])
                custom_ql = _safe_json_loads(d.pop("custom_quick_links_json", ""), [])
                d["quick_links"] = auto_ql
                d["custom_quick_links"] = custom_ql
                d["effective_quick_links"] = custom_ql if custom_ql else auto_ql
                d["capabilities"] = _safe_json_loads(d.pop("capabilities_json", "[]"), [])
                d["effective_name"] = d.get("display_name") or d.get("project_name") or d["agent_id"]
                d["effective_url"] = (d.get("custom_url_override") or d.get("public_url") or "").rstrip("/")
                if is_static:
                    d["online"] = d.get("last_health_ok") == 1
                else:
                    d["online"] = (now - (d.get("last_seen") or 0)) < 45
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
        data = res.get("data")
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT agent_id, action FROM tasks WHERE id = ?", (task_id,)).fetchone()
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
                    json.dumps(data) if data is not None else None,
                    int(res.get("elapsed_ms", 0) or 0),
                    task_id,
                ),
            )
            # Sync telemetry/health/meta back to agents table automatically
            if row and isinstance(data, dict):
                aid = row["agent_id"]
                act = row["action"]
                if act == "sys_stats":
                    conn.execute(
                        "UPDATE agents SET last_ram_used_mb=?, last_ram_limit_mb=?, last_ram_pct=? WHERE agent_id=?",
                        (
                            float(data.get("ram_used_mb", 0) or 0),
                            float(data.get("ram_limit_mb", 0) or 0),
                            float(data.get("ram_pct", 0) or 0),
                            aid,
                        ),
                    )
                elif act == "check_local_health":
                    conn.execute(
                        "UPDATE agents SET last_health_ok=?, last_health_status=?, last_health_latency_ms=?, last_health_checked=? WHERE agent_id=?",
                        (
                            1 if data.get("ok") else 0,
                            int(data.get("status_code", 0) or 0),
                            int(data.get("latency_ms", 0) or 0),
                            time.time(),
                            aid,
                        ),
                    )
                elif act == "ping":
                    sys_d = data.get("sys")
                    if isinstance(sys_d, dict) and float(sys_d.get("ram_limit_mb", 0) or 0) > 0:
                        conn.execute(
                            "UPDATE agents SET last_ram_used_mb=?, last_ram_limit_mb=?, last_ram_pct=? WHERE agent_id=?",
                            (
                                float(sys_d.get("ram_used_mb", 0) or 0),
                                float(sys_d.get("ram_limit_mb", 0) or 0),
                                float(sys_d.get("ram_pct", 0) or 0),
                                aid,
                            ),
                        )
                    meta_d = data.get("meta")
                    if isinstance(meta_d, dict):
                        conn.execute(
                            """
                            UPDATE agents SET
                                hosting_platform=CASE WHEN ?!='' THEN ? ELSE hosting_platform END,
                                public_url=CASE WHEN ?!='' THEN ? ELSE public_url END,
                                deploy_url=CASE WHEN ?!='' THEN ? ELSE deploy_url END,
                                git_repo=CASE WHEN ?!='' THEN ? ELSE git_repo END,
                                project_type=CASE WHEN ?!='' THEN ? ELSE project_type END,
                                detected_services_json=?,
                                quick_links_json=?,
                                capabilities_json=?
                            WHERE agent_id=?
                            """,
                            (
                                str(meta_d.get("hosting_platform", "")), str(meta_d.get("hosting_platform", "")),
                                str(meta_d.get("public_url", "")), str(meta_d.get("public_url", "")),
                                str(meta_d.get("deploy_url", "")), str(meta_d.get("deploy_url", "")),
                                str(meta_d.get("git_repo", "")), str(meta_d.get("git_repo", "")),
                                str(meta_d.get("project_type", "")), str(meta_d.get("project_type", "")),
                                json.dumps(meta_d.get("detected_services") or []),
                                json.dumps(_normalize_quick_links(meta_d.get("quick_links"))),
                                json.dumps(meta_d.get("capabilities") or []),
                                aid,
                            ),
                        )

    def list_tasks(self, agent_id: Optional[str] = None, limit: int = 60) -> List[Dict[str, Any]]:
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
# LIGHTWEIGHT BACKGROUND PUBLIC-URL HEALTH MONITOR (5-Min Interval, 5s Timeout)
# ==============================================================================
_HEALTH_SSL_CTX = ssl.create_default_context()


def ping_public_url(url: str, timeout: float = 5.0) -> Tuple[bool, int, int]:
    """Probes a public HTTP/HTTPS URL accurately using GET (avoids false HEAD 400/405 errors),
    falling back to /healthz and /health if root returns 400/404/405. Treats 401/403 as alive."""
    target = url.strip()
    if not target:
        return False, 0, 0
    if not target.startswith(("http://", "https://")):
        target = "https://" + target

    parsed = urllib.parse.urlsplit(target)
    base = f"{parsed.scheme}://{parsed.netloc}"
    candidates = [target]
    if parsed.path in ("", "/"):
        for hp in ("/healthz", "/health"):
            u = base + hp
            if u not in candidates:
                candidates.append(u)

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; CentralHubHealthMonitor/2.1)",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "identity",
    }
    ctx = _HEALTH_SSL_CTX if target.startswith("https://") else None
    last_code = 0
    last_ms = 0

    for cand in candidates:
        t0 = time.time()
        try:
            req = urllib.request.Request(cand, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                resp.read(512)
                code = int(getattr(resp, "status", 200) or 200)
                ms = int((time.time() - t0) * 1000)
                if 200 <= code < 400:
                    return True, code, ms
                last_code, last_ms = code, ms
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            ms = int((time.time() - t0) * 1000)
            last_code, last_ms = code, ms
            # Password-protected / auth-gated site is UP and serving HTTP normally
            if code in (401, 403):
                return True, code, ms
            # Server explicitly returned 5xx -> DOWN
            if code >= 500:
                return False, code, ms
            # For 400/404/405 on root, try /healthz and /health next
            continue
        except Exception:
            last_code, last_ms = 0, int((time.time() - t0) * 1000)
            return False, 0, last_ms

    return False, last_code, last_ms


class HealthMonitor:
    def __init__(self, store: HubStore, interval_sec: int = 300) -> None:
        self.store = store
        self.interval_sec = max(30, interval_sec)
        self._stop = threading.Event()

    def run_once(self) -> None:
        try:
            items = self.store.list_agents()
        except Exception:
            return
        for item in items:
            if self._stop.is_set():
                return
            if item.get("status") != "approved":
                continue
            url = item.get("effective_url") or ""
            if not url:
                continue
            ok, code, ms = ping_public_url(url, timeout=5.0)
            try:
                self.store.update_health_status(item["agent_id"], ok, code, ms)
            except Exception:
                pass

    def _loop(self) -> None:
        # Initial gentle delay so server boots cleanly before first sweep
        if self._stop.wait(10.0):
            return
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.interval_sec)

    def start(self) -> None:
        t = threading.Thread(target=self._loop, name="hub-health-monitor", daemon=True)
        t.start()

    def stop(self) -> None:
        self._stop.set()


def _get_latest_agent_script() -> Optional[str]:
    saved = STORE.get_meta("latest_agent_script")
    if saved and len(saved) > 200:
        return saved
    local_candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub_agent.py")
    if os.path.isfile(local_candidate):
        try:
            with open(local_candidate, "r", encoding="utf-8") as fh:
                return fh.read()
        except Exception:
            pass
    return None


# ==============================================================================
# EMBEDDED UI (Lock Screen + Universal Master Control Dashboard)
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
<title>Universal Master Control Hub</title>
<style>
  *{box-sizing:border-box;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
  body{margin:0;background:#0b0f17;color:#e5e7eb;font-size:14px}
  header{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;padding:12px 20px;background:#111827;border-bottom:1px solid #1f2937;position:sticky;top:0;z-index:20}
  header h1{margin:0;font-size:16px;font-weight:700;color:#60a5fa;display:flex;align-items:center;gap:8px}
  .nav-pills{display:flex;gap:6px;align-items:center}
  .wrap{display:grid;grid-template-columns:280px 1fr;min-height:calc(100vh - 53px)}
  .wrap.full{grid-template-columns:1fr}
  @media(max-width:880px){.wrap{grid-template-columns:1fr}}
  .side{background:#0f1623;border-right:1px solid #1f2937;padding:14px;overflow-y:auto}
  .main{padding:18px;overflow-y:auto}
  .sec-title{font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#9ca3af;margin:12px 0 8px;font-weight:700}
  .row{display:flex;justify-content:space-between;align-items:center;gap:8px}
  .row-l{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .badge{font-size:11px;padding:2px 8px;border-radius:99px;font-weight:600;display:inline-flex;align-items:center;gap:4px}
  .on{background:#064e3b;color:#34d399}.off{background:#374151;color:#9ca3af}.pend{background:#78350f;color:#fbbf24}.rev{background:#7f1d1d;color:#fca5a5}
  .plat-koyeb{background:#1e3a5f;color:#60a5fa}.plat-huggingface{background:#422006;color:#facc15}.plat-render{background:#1e1b4b;color:#a5b4fc}
  .plat-railway{background:#3b0764;color:#d8b4fe}.plat-codespaces{background:#1f2937;color:#e5e7eb}.plat-local{background:#1f2937;color:#9ca3af}
  .svc-tag{font-size:10px;padding:2px 6px;border-radius:6px;background:#1f2937;color:#cbd5e1;border:1px solid #374151}
  .dot{width:9px;height:9px;border-radius:50%;display:inline-block;flex-shrink:0}
  .dot.green{background:#22c55e;box-shadow:0 0 8px rgba(34,197,94,.6)}
  .dot.red{background:#ef4444;box-shadow:0 0 8px rgba(239,68,68,.5)}
  .dot.amber{background:#f59e0b}
  .muted{color:#9ca3af;font-size:12px;word-break:break-word}
  button,a.btn{padding:6px 11px;border-radius:8px;border:1px solid #374151;background:#1f2937;color:#f3f4f6;cursor:pointer;font-size:12px;font-weight:600;text-decoration:none;display:inline-flex;align-items:center;gap:5px}
  button:hover,a.btn:hover{background:#374151}
  button.pri,a.btn.pri{background:#2563eb;border-color:#2563eb;color:#fff}button.pri:hover,a.btn.pri:hover{background:#1d4ed8}
  button.ok{background:#059669;border-color:#059669;color:#fff}button.ok:hover{background:#047857}
  button.dan{background:#b91c1c;border-color:#b91c1c;color:#fff}button.dan:hover{background:#991b1b}
  button.warn{background:#b45309;border-color:#b45309;color:#fff}
  .tabs{display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap}
  .tab.active{background:#2563eb;border-color:#2563eb;color:#fff}
  .panel{background:#111827;border:1px solid #1f2937;border-radius:12px;padding:14px;margin-bottom:14px}
  input,textarea,select{width:100%;padding:9px 11px;border-radius:8px;border:1px solid #374151;background:#0b0f17;color:#f9fafb;font-size:13px;margin-bottom:8px}
  textarea{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;min-height:130px;resize:vertical}
  pre{background:#090d14;border:1px solid #1f2937;border-radius:8px;padding:10px;overflow-x:auto;font-size:12px;white-space:pre-wrap;word-break:break-word;margin:6px 0}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  @media(max-width:640px){.grid2{grid-template-columns:1fr}}
  .agent{padding:10px;border:1px solid #1f2937;border-radius:10px;background:#111827;margin-bottom:8px;cursor:pointer}
  .agent.active{border-color:#3b82f6;background:#172033}
  .file-item{display:flex;justify-content:space-between;padding:6px 8px;border-bottom:1px solid #1f2937;cursor:pointer;font-family:monospace;font-size:12px}
  .file-item:hover{background:#1f2937}

  /* Master Overview Grid */
  .toolbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;margin-bottom:16px}
  .toolbar input{max-width:300px;margin:0}
  .cards-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(350px,1fr));gap:14px}
  .pcard{background:#111827;border:1px solid #1f2937;border-radius:14px;padding:16px;display:flex;flex-direction:column;gap:10px;transition:border-color .15s}
  .pcard:hover{border-color:#374151}
  .pcard-head{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
  .pcard-title{font-size:15px;font-weight:700;color:#f9fafb;display:flex;align-items:center;gap:8px}
  .ram-wrap{background:#0b0f17;border:1px solid #1f2937;border-radius:8px;padding:8px 10px}
  .ram-bar-bg{height:7px;background:#1f2937;border-radius:99px;overflow:hidden;margin-top:5px}
  .ram-bar-fill{height:100%;border-radius:99px;transition:width .3s}
  .ram-ok{background:#10b981}.ram-warn{background:#f59e0b}.ram-crit{background:#ef4444}
  .actions-bar{display:flex;flex-wrap:wrap;gap:6px;margin-top:auto;padding-top:4px}
  .ql-drop{position:relative;display:inline-block}
  .ql-menu{display:none;position:absolute;left:0;top:100%;margin-top:4px;min-width:170px;background:#1f2937;border:1px solid #374151;border-radius:8px;box-shadow:0 12px 30px rgba(0,0,0,.5);z-index:30;padding:4px}
  .ql-drop.open .ql-menu{display:block}
  .ql-menu a{display:block;padding:6px 10px;color:#f3f4f6;text-decoration:none;font-size:12px;border-radius:6px}
  .ql-menu a:hover{background:#374151}

  /* Modal */
  .modal-bg{display:none;position:fixed;inset:0;background:rgba(0,0,0,.72);z-index:50;place-items:center;padding:16px}
  .modal-bg.open{display:grid}
  .modal{width:100%;max-width:480px;background:#111827;border:1px solid #374151;border-radius:14px;padding:20px;max-height:90vh;overflow-y:auto}
  .modal h2{margin:0 0 12px;font-size:16px;color:#f9fafb}
  .env-table{width:100%;border-collapse:collapse;font-family:ui-monospace,monospace;font-size:12px}
  .env-table th,.env-table td{text-align:left;padding:6px 8px;border-bottom:1px solid #1f2937;word-break:break-all}
  .env-masked{color:#fbbf24}
</style>
</head>
<body>
<header>
  <div class="row-l">
    <h1>Universal Master Control</h1>
    <div class="nav-pills">
      <button id="navHome" class="pri" onclick="switchView('home')">All Projects</button>
      <button id="navCtrl" onclick="switchView('control')">Agent Control</button>
      <button class="ok" onclick="openStaticModal()">+ Add URL Project</button>
    </div>
  </div>
  <div class="row-l">
    <button onclick="refreshAll()">Refresh</button>
    <button class="dan" onclick="logoutAll()">Revoke Sessions</button>
    <button onclick="logout()">Logout</button>
  </div>
</header>

<!-- VIEW 1: ALL PROJECTS MASTER OVERVIEW GRID -->
<div id="viewHome" class="main">
  <div id="homePendingBanner"></div>
  <div class="toolbar">
    <div class="row-l" style="flex:1">
      <input id="searchProjects" placeholder="Filter by project, platform, account, notes..." oninput="renderHomeGrid()">
      <select id="filterStatus" style="width:auto;margin:0" onchange="renderHomeGrid()">
        <option value="all">All Status</option>
        <option value="online">Online / UP</option>
        <option value="offline">Offline / DOWN</option>
        <option value="static">URL-Only</option>
      </select>
    </div>
    <div class="muted" id="homeSummary"></div>
  </div>
  <div id="projectsGrid" class="cards-grid"></div>
</div>

<!-- VIEW 2: AGENT CONTROL PANEL -->
<div id="viewControl" class="wrap" style="display:none">
  <aside class="side">
    <div class="sec-title">Pending Approval</div>
    <div id="pendingList"></div>
    <div class="sec-title">Connected Agents</div>
    <div id="agentList"></div>
  </aside>
  <main class="main">
    <div id="noSel" class="panel muted">Select an approved agent on the left (or click "Control Panel" from All Projects) to control it live.</div>
    <div id="ctrl" style="display:none">
      <div class="panel">
        <div class="row" style="flex-wrap:wrap">
          <div>
            <strong id="selTitle"></strong>
            <span id="selMeta" class="muted"></span>
          </div>
          <div class="row-l">
            <button onclick="sendTask({action:'ping'})">Ping</button>
            <button onclick="sendTask({action:'sys_stats'})">Sys Stats</button>
            <button onclick="sendTask({action:'check_local_health'})">Health Probe</button>
            <button class="pri" onclick="if(confirm('Soft restart main app?')) sendTask({action:'restart_main'})">Soft Restart App</button>
            <button onclick="openEditMeta(selectedId)">Edit Meta</button>
            <button class="dan" onclick="revokeSelected()">Revoke</button>
          </div>
        </div>
      </div>

      <div class="tabs">
        <button class="tab active" data-tab="cmd" onclick="showTab('cmd',this)">Run Script / Cmd</button>
        <button class="tab" data-tab="logs" onclick="showTab('logs',this)">Live Logs</button>
        <button class="tab" data-tab="env" onclick="showTab('env',this)">Safe ENV</button>
        <button class="tab" data-tab="upload" onclick="showTab('upload',this)">Upload File</button>
        <button class="tab" data-tab="files" onclick="showTab('files',this)">Live File Editor</button>
        <button class="tab" data-tab="bg" onclick="showTab('bg',this)">Background Workers</button>
        <button class="tab" data-tab="update" onclick="showTab('update',this)">Self-Update</button>
      </div>

      <!-- TAB: CMD -->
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
          <div class="row-l">
            <button type="button" onclick="boxSelect('codeInput')">Select All</button>
            <button type="button" onclick="boxCopy('codeInput',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('codeInput')">Clear</button>
          </div>
        </div>
        <textarea id="codeInput" placeholder="print('Hello from live agent!')"></textarea>
        <button class="pri" onclick="runCmdOrScript()">Execute Now</button>
      </div>

      <!-- TAB: LIVE LOGS -->
      <div id="tab-logs" class="panel" style="display:none">
        <div class="row" style="flex-wrap:wrap;margin-bottom:8px">
          <div class="row-l" style="flex:1">
            <select id="logSource" style="width:auto;min-width:200px;margin:0">
              <option value="managed">Managed App (stdout/stderr)</option>
            </select>
            <input id="logCustomPath" placeholder="Or custom log file path..." style="max-width:240px;margin:0">
            <select id="logLines" style="width:auto;margin:0">
              <option value="50">Last 50 lines</option>
              <option value="100" selected>Last 100 lines</option>
              <option value="200">Last 200 lines</option>
              <option value="300">Last 300 lines</option>
            </select>
          </div>
          <button class="pri" onclick="fetchLogs()">Fetch Logs</button>
        </div>
        <pre id="logsOutput" style="min-height:240px;max-height:480px;overflow-y:auto">Click "Fetch Logs" to tail live output...</pre>
      </div>

      <!-- TAB: SAFE ENV -->
      <div id="tab-env" class="panel" style="display:none">
        <div class="row" style="margin-bottom:10px">
          <input id="envSearch" placeholder="Filter ENV keys..." style="max-width:280px;margin:0" oninput="renderEnvTable()">
          <button class="pri" onclick="sendTask({action:'list_env'})">Refresh Masked ENV</button>
        </div>
        <div class="muted" style="margin-bottom:8px">Sensitive keys (TOKEN, KEY, SECRET, PASS, URI, MONGO, etc.) are strictly masked on the agent side before leaving the container.</div>
        <div style="max-height:420px;overflow-y:auto;border:1px solid #1f2937;border-radius:8px">
          <table class="env-table">
            <thead><tr><th style="width:35%">Key</th><th>Value</th></tr></thead>
            <tbody id="envTbody"><tr><td colspan="2" class="muted">Click "Refresh Masked ENV" to inspect variables.</td></tr></tbody>
          </table>
        </div>
      </div>

      <!-- TAB: UPLOAD -->
      <div id="tab-upload" class="panel" style="display:none">
        <div class="muted" style="margin-bottom:8px">Select any file (.py, .js, .sh, .json, etc.) — its code loads below so you can review/edit the filename or code, then push or run directly.</div>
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
          <div class="row-l">
            <button type="button" onclick="boxSelect('upCode')">Select All</button>
            <button type="button" onclick="boxCopy('upCode',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('upCode')">Clear</button>
          </div>
        </div>
        <textarea id="upCode" style="min-height:180px" placeholder="Select a file above to load its code here, or write directly..."></textarea>
        <input id="upCustomCmd" placeholder="Optional custom run command (leave blank to auto-run saved file)">
        <div class="row" style="flex-wrap:wrap;margin-top:6px">
          <label class="muted"><input type="checkbox" id="upSync" style="width:auto;margin:0 6px 0 0">Save to Auto-Sync (persist across cloud restarts)</label>
          <div class="row-l">
            <button class="ok" onclick="uploadAction('save')">Save / Replace File</button>
            <button class="pri" onclick="uploadAction('run')">Save & Run Now</button>
            <button onclick="uploadAction('bg')">Save & Run Background</button>
          </div>
        </div>
      </div>

      <!-- TAB: FILES -->
      <div id="tab-files" class="panel" style="display:none">
        <div class="row-l" style="margin-bottom:8px;flex-wrap:wrap">
          <span class="muted" style="font-size:11px">Quick Jump:</span>
          <button type="button" onclick="jumpDir('.')">Project</button>
          <button type="button" onclick="jumpDir('/')">/</button>
          <button type="button" onclick="jumpDir('/app')">/app</button>
          <button type="button" onclick="jumpDir('/root')">/root</button>
          <button type="button" onclick="jumpDir('/tmp')">/tmp</button>
          <button type="button" onclick="jumpDir('/etc')">/etc</button>
          <button type="button" onclick="jumpDir('/data')">/data</button>
          <button type="button" onclick="jumpDir('/home')">/home</button>
        </div>
        <div class="row" style="margin-bottom:8px;flex-wrap:wrap">
          <div class="row-l">
            <button type="button" onclick="goBackDir()" title="Go back">← Back</button>
            <button type="button" onclick="goUpDir()" title="Parent folder">⬆ Up (..)</button>
          </div>
          <input id="dirPath" value="." style="flex:1;min-width:160px;margin:0" placeholder="Directory path (e.g. . or /root/.picoclaw)" onkeydown="if(event.key==='Enter')browseDir()">
          <div class="row-l">
            <button type="button" class="pri" onclick="browseDir()">Refresh</button>
            <button type="button" onclick="browseDirRecursive()" title="Find all files recursively (including configs)">All Files</button>
          </div>
        </div>
        <div class="row" style="margin-bottom:6px;flex-wrap:wrap">
          <input id="fileFilter" style="max-width:260px;margin:0" placeholder="Filter files (e.g. config, .env, .json)..." oninput="renderFileList()">
          <span id="fileListMeta" class="muted" style="font-size:11px">All hidden dotfiles included</span>
        </div>
        <div id="fileList" style="max-height:280px;overflow-y:auto;border:1px solid #1f2937;border-radius:8px;margin-bottom:10px;background:#0b0f17"></div>
        <div class="row" style="margin-bottom:8px;flex-wrap:wrap">
          <input id="filePath" style="flex:1;min-width:180px;margin:0" placeholder="File path to read / edit / create" onkeydown="if(event.key==='Enter')readFile()">
          <div class="row-l">
            <button type="button" onclick="readFile()">Read</button>
            <button type="button" class="dan" onclick="deleteFile()">Delete</button>
          </div>
        </div>
        <div class="row" style="margin-bottom:6px">
          <span class="muted" id="fileEditMeta">File Content</span>
          <div class="row-l">
            <button type="button" onclick="boxSelect('fileContent')">Select All</button>
            <button type="button" onclick="boxCopy('fileContent',this)">Copy</button>
            <button type="button" class="dan" onclick="boxClear('fileContent')">Clear</button>
          </div>
        </div>
        <textarea id="fileContent" style="min-height:220px" placeholder="Select a file above or enter a path to read / create / edit live..."></textarea>
        <div class="row" style="flex-wrap:wrap">
          <label class="muted"><input type="checkbox" id="saveSync" style="width:auto;margin:0 6px 0 0">Save to Auto-Sync (auto-restore on cloud restart)</label>
          <button class="ok" onclick="writeFile()">Save File Live</button>
        </div>
      </div>

      <!-- TAB: BG WORKERS -->
      <div id="tab-bg" class="panel" style="display:none">
        <div class="grid2">
          <input id="bgName" placeholder="Worker name (e.g. worker1)">
          <input id="bgCmd" placeholder="Command (e.g. python3 worker.py)">
        </div>
        <div class="row-l">
          <button class="ok" onclick="startBg()">Start Background Script</button>
          <button class="dan" onclick="stopBg()">Stop By Name</button>
          <button onclick="sendTask({action:'list_bg'})">Refresh BG List</button>
        </div>
      </div>

      <!-- TAB: SELF-UPDATE -->
      <div id="tab-update" class="panel" style="display:none">
        <div class="muted" style="margin-bottom:10px">Push a new <code>hub_agent.py</code> to this agent. Syntax & SHA-256 are verified before atomic replacement and clean re-exec.</div>
        <div class="row-l" style="margin-bottom:10px">
          <button class="pri" onclick="if(confirm('Update this agent from Hub latest script?')) sendTask({action:'self_update'})">1-Click Update from Hub</button>
          <input type="file" id="updAgentFile" accept=".py" style="width:auto;margin:0" onchange="onAgentScriptPick()">
          <button class="ok" onclick="uploadHubMasterScript()">Save Picked File as Hub Master Script</button>
        </div>
        <textarea id="updAgentCode" style="min-height:140px" placeholder="Or paste new hub_agent.py source here to push directly to this agent..."></textarea>
        <button class="warn" onclick="pushInlineSelfUpdate()">Push Pasted Script to This Agent</button>
      </div>

      <div class="sec-title">Live Task Results & Audit Log</div>
      <div id="taskLog"></div>
    </div>
  </main>
</div>

<!-- MODAL: EDIT PROJECT METADATA -->
<div id="metaModal" class="modal-bg" onclick="if(event.target===this)closeModals()">
  <div class="modal">
    <h2>Edit Project Metadata</h2>
    <input type="hidden" id="mAgentId">
    <label class="muted">Display Name</label>
    <input id="mDisplayName" placeholder="e.g. Hermes Terminal">
    <label class="muted">Account / Owner Note (Koyeb / HF / GitHub account)</label>
    <input id="mAccountNote" placeholder="e.g. Koyeb acct1@gmail.com">
    <label class="muted">Hosting Platform</label>
    <select id="mPlatform">
      <option value="koyeb">Koyeb</option>
      <option value="huggingface">HF Spaces</option>
      <option value="render">Render</option>
      <option value="railway">Railway</option>
      <option value="codespaces">Codespaces</option>
      <option value="local/vps">Local / VPS</option>
    </select>
    <label class="muted">Custom Public URL Override (optional)</label>
    <input id="mUrlOverride" placeholder="https://my-app.koyeb.app">
    <label class="muted">GitHub Repo URL (optional)</label>
    <input id="mGitRepo" placeholder="https://github.com/user/repo">
    <label class="muted">Custom Quick Links (comma-separated Label:Path)</label>
    <input id="mQuickLinks" placeholder="Home:/,WAPI:/wapi/,Logs:/logs">
    <label class="muted">Notes</label>
    <textarea id="mNotes" style="min-height:70px" placeholder="Ports, backup notes, bot username..."></textarea>
    <div class="row">
      <button class="dan" onclick="deleteFromModal()">Delete Project</button>
      <div class="row-l">
        <button onclick="closeModals()">Cancel</button>
        <button class="pri" onclick="saveMetaModal()">Save</button>
      </div>
    </div>
  </div>
</div>

<!-- MODAL: ADD STATIC / URL-ONLY PROJECT -->
<div id="staticModal" class="modal-bg" onclick="if(event.target===this)closeModals()">
  <div class="modal">
    <h2>Add URL-Only / Static Project</h2>
    <div class="muted" style="margin-bottom:10px">Track websites or Go/Alpine bots without installing hub_agent.py. The Hub pings them automatically every 5 minutes.</div>
    <label class="muted">Project Name *</label>
    <input id="sName" placeholder="e.g. TG-coursestreamBot">
    <label class="muted">Public URL *</label>
    <input id="sUrl" placeholder="https://user-space.hf.space">
    <label class="muted">Hosting Platform</label>
    <select id="sPlatform">
      <option value="huggingface">HF Spaces</option>
      <option value="koyeb">Koyeb</option>
      <option value="render">Render</option>
      <option value="railway">Railway</option>
      <option value="local/vps">Local / VPS</option>
    </select>
    <label class="muted">Account Note</label>
    <input id="sAccount" placeholder="e.g. HF acct2@gmail.com">
    <label class="muted">GitHub Repo URL</label>
    <input id="sGit" placeholder="https://github.com/user/TG-coursestreamBot">
    <label class="muted">Quick Links (Label:Path)</label>
    <input id="sLinks" placeholder="Home:/,Health:/healthz">
    <label class="muted">Notes</label>
    <textarea id="sNotes" style="min-height:60px" placeholder="Optional notes..."></textarea>
    <div class="row" style="justify-content:flex-end">
      <button onclick="closeModals()">Cancel</button>
      <button class="ok" onclick="saveStaticProject()">Add Project</button>
    </div>
  </div>
</div>

<script>
const CSRF = __CSRF_JSON__;
let agents = [], selectedId = null, currentView = 'home';
let _lastEnvData = null, _lastLogsTaskId = null, _lastEnvTaskId = null, lastReadTaskId = null;
let _lastFiles = [], _upBinaryB64 = null, _lastListTaskId = null, _dirHistory = [], _currentAbsDir = '';

async function api(url, opts={}) {
  opts.headers = Object.assign({'Content-Type':'application/json','X-CSRF-Token':CSRF}, opts.headers||{});
  const r = await fetch(url, opts);
  if (r.status === 401) { location.reload(); return null; }
  return r.json();
}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

function relTime(ts) {
  if (!ts) return 'never';
  const diff = Math.max(0, Math.floor(Date.now()/1000 - ts));
  if (diff < 60) return diff + 's ago';
  if (diff < 3600) return Math.floor(diff/60) + 'm ago';
  if (diff < 86400) return Math.floor(diff/3600) + 'h ago';
  return Math.floor(diff/86400) + 'd ago';
}

function platInfo(p) {
  const k = (p || '').toLowerCase();
  if (k === 'koyeb') return {label:'Koyeb', cls:'plat-koyeb'};
  if (k === 'huggingface') return {label:'HF Spaces', cls:'plat-huggingface'};
  if (k === 'render') return {label:'Render', cls:'plat-render'};
  if (k === 'railway') return {label:'Railway', cls:'plat-railway'};
  if (k === 'codespaces') return {label:'Codespaces', cls:'plat-codespaces'};
  return {label:'Local / VPS', cls:'plat-local'};
}

function joinUrl(base, path) {
  if (!path) return base;
  if (/^https?:\/\//i.test(path)) return path;
  return base.replace(/\/+$/, '') + (path.startsWith('/') ? path : '/' + path);
}

function switchView(v) {
  currentView = v;
  document.getElementById('viewHome').style.display = v === 'home' ? 'block' : 'none';
  document.getElementById('viewControl').style.display = v === 'control' ? 'grid' : 'none';
  document.getElementById('navHome').classList.toggle('pri', v === 'home');
  document.getElementById('navCtrl').classList.toggle('pri', v === 'control');
}

async function refreshAll() {
  const data = await api('/api/admin/agents');
  if (!data) return;
  agents = data.agents || [];
  renderHomeGrid();
  renderAgentsSidebar();
  if (selectedId) refreshTasks();
}

function renderHomeGrid() {
  const pend = agents.filter(a => a.status === 'pending');
  document.getElementById('homePendingBanner').innerHTML = pend.length ? `
    <div class="panel" style="border-color:#b45309;background:#1c1917">
      <div class="row" style="margin-bottom:8px"><strong style="color:#fbbf24">Pending Agent Approvals (${pend.length})</strong></div>
      ${pend.map(a => `
        <div class="row" style="padding:6px 0;border-top:1px solid #292524;flex-wrap:wrap">
          <div><strong>${esc(a.effective_name)}</strong> <span class="muted">(${esc(a.agent_id)} • ${esc(a.hosting_platform || 'local/vps')})</span></div>
          <div class="row-l">
            <button class="ok" onclick="approve('${esc(a.agent_id)}')">Approve</button>
            <button class="dan" onclick="delAgent('${esc(a.agent_id)}')">Reject</button>
          </div>
        </div>`).join('')}
    </div>` : '';

  const q = (document.getElementById('searchProjects').value || '').trim().toLowerCase();
  const fs = document.getElementById('filterStatus').value;
  let items = agents.filter(a => a.status !== 'pending');
  if (fs === 'online') items = items.filter(a => a.online);
  else if (fs === 'offline') items = items.filter(a => !a.online);
  else if (fs === 'static') items = items.filter(a => a.is_static);

  if (q) {
    items = items.filter(a => {
      const hay = [a.effective_name, a.project_name, a.agent_id, a.hosting_platform, a.account_email_note, a.effective_url, a.notes, (a.detected_services||[]).join(' ')].join(' ').toLowerCase();
      return hay.includes(q);
    });
  }

  const onlineCnt = agents.filter(a => a.status === 'approved' && a.online).length;
  const totalCnt = agents.filter(a => a.status !== 'pending').length;
  document.getElementById('homeSummary').textContent = `${onlineCnt} / ${totalCnt} online`;

  document.getElementById('projectsGrid').innerHTML = items.length ? items.map(a => {
    const pi = platInfo(a.hosting_platform);
    const dotCls = a.status === 'revoked' ? 'amber' : (a.online ? 'green' : 'red');
    const url = a.effective_url || '';
    const deployUrl = (a.deploy_url || '').replace(/\/+$/, '');
    const showBothUrls = deployUrl && url && deployUrl.toLowerCase() !== url.toLowerCase();
    const qlinks = a.effective_quick_links || [];
    const ramPct = Number(a.last_ram_pct || 0);
    const ramLim = Number(a.last_ram_limit_mb || 0);
    const ramUsed = Number(a.last_ram_used_mb || 0);
    const ramCls = ramPct > 88 ? 'ram-crit' : (ramPct > 75 ? 'ram-warn' : 'ram-ok');
    const hc = Number(a.last_health_status || 0);
    const healthTxt = a.last_health_ok === 1
      ? `<span class="badge on">HTTP ${hc || 200}${(hc===401||hc===403)?' Auth':''}${a.last_health_latency_ms ? ' • ' + a.last_health_latency_ms + 'ms' : ''}</span>`
      : (a.last_health_ok === 0 ? `<span class="badge rev">${hc ? 'HTTP ' + hc : 'OFFLINE / DOWN'}</span>` : '');

    const svcs = (a.detected_services || []).map(s => `<span class="svc-tag">${esc(s)}</span>`).join('');

    let siteBtn = '';
    if (url) {
      if (qlinks.length > 1) {
        siteBtn = `
          <div class="ql-drop" onclick="event.stopPropagation()">
            <a class="btn pri" href="${esc(url)}" target="_blank" rel="noopener">Open Site</a>
            <button class="pri" style="padding:6px 7px" onclick="toggleDrop(this)">▾</button>
            <div class="ql-menu">
              ${qlinks.map(l => `<a href="${esc(joinUrl(url, l.path))}" target="_blank" rel="noopener">${esc(l.label)} <span class="muted">${esc(l.path)}</span></a>`).join('')}
            </div>
          </div>`;
      } else {
        const href = qlinks.length === 1 ? joinUrl(url, qlinks[0].path) : url;
        siteBtn = `<a class="btn pri" href="${esc(href)}" target="_blank" rel="noopener">Open Site</a>`;
      }
    }

    const deployBtn = showBothUrls ? `<a class="btn" href="${esc(deployUrl)}" target="_blank" rel="noopener">Deploy URL</a>` : '';
    const repoBtn = a.git_repo ? `<a class="btn" href="${esc(a.git_repo)}" target="_blank" rel="noopener">GitHub Repo</a>` : '';
    const pingUrlBtn = url ? `<button onclick="pingProjectUrl('${esc(a.agent_id)}',this)">Ping URL</button>` : '';

    return `
      <div class="pcard">
        <div class="pcard-head">
          <div>
            <div class="pcard-title">
              <span class="dot ${dotCls}"></span>
              <span>${esc(a.effective_name)}</span>
            </div>
            <div class="muted" style="margin-top:3px">
              ${a.is_static ? 'URL-Only Monitor' : 'Last seen ' + relTime(a.last_seen)}
              ${a.port ? ' • Port ' + a.port : ''}
              ${a.project_type ? ' • ' + esc(a.project_type) : ''}
            </div>
          </div>
          <div class="row-l" style="justify-content:flex-end">
            <span class="badge ${pi.cls}">${esc(pi.label)}</span>
            ${healthTxt}
          </div>
        </div>

        <div class="row-l">
          ${a.account_email_note ? `<span class="badge" style="background:#1e293b;color:#93c5fd">Acct: ${esc(a.account_email_note)}</span>` : ''}
          ${svcs}
        </div>

        ${(url || deployUrl) ? `
          <div class="muted" style="font-size:11px;display:flex;flex-direction:column;gap:2px;background:#0b0f17;padding:6px 8px;border-radius:8px;border:1px solid #1f2937">
            ${url ? `<div><strong style="color:#93c5fd">${showBothUrls ? 'Public/Worker:' : 'URL:'}</strong> <a href="${esc(url)}" target="_blank" rel="noopener" style="color:#cbd5e1;text-decoration:none">${esc(url)}</a></div>` : ''}
            ${showBothUrls ? `<div><strong style="color:#34d399">Deploy URL:</strong> <a href="${esc(deployUrl)}" target="_blank" rel="noopener" style="color:#cbd5e1;text-decoration:none">${esc(deployUrl)}</a></div>` : ''}
          </div>` : ''}

        ${!a.is_static ? `
          <div class="ram-wrap">
            <div class="row">
              <span class="muted">Container RAM</span>
              <span class="muted">${ramLim > 0 ? `${ramUsed.toFixed(0)} / ${ramLim.toFixed(0)} MB (${ramPct.toFixed(0)}%)` : 'Waiting telemetry...'}</span>
            </div>
            <div class="ram-bar-bg"><div class="ram-bar-fill ${ramCls}" style="width:${Math.min(100, ramPct)}%"></div></div>
          </div>` : ''}

        ${a.notes ? `<div class="muted" style="background:#0b0f17;padding:7px 9px;border-radius:8px;border:1px solid #1f2937">${esc(a.notes)}</div>` : ''}

        <div class="actions-bar">
          ${siteBtn}
          ${deployBtn}
          ${repoBtn}
          ${!a.is_static ? `<button onclick="openAgentTab('${esc(a.agent_id)}','logs')">Live Logs</button>` : ''}
          ${!a.is_static ? `<button onclick="openAgentTab('${esc(a.agent_id)}','cmd')">Control Panel</button>` : ''}
          ${!a.is_static ? `<button onclick="openAgentTab('${esc(a.agent_id)}','env')">Safe ENV</button>` : ''}
          ${!a.is_static && a.supervisor_mode ? `<button class="warn" onclick="quickRestart('${esc(a.agent_id)}')">Soft Restart</button>` : ''}
          ${pingUrlBtn}
          <button onclick="openEditMeta('${esc(a.agent_id)}')">Edit Meta</button>
        </div>
      </div>`;
  }).join('') : '<div class="panel muted">No projects match your filter. Connect an agent or click "+ Add URL Project".</div>';
}

function toggleDrop(btn) {
  const drop = btn.closest('.ql-drop');
  document.querySelectorAll('.ql-drop.open').forEach(d => { if (d !== drop) d.classList.remove('open'); });
  drop.classList.toggle('open');
}
document.addEventListener('click', () => document.querySelectorAll('.ql-drop.open').forEach(d => d.classList.remove('open')));

function openAgentTab(id, tabName) {
  switchView('control');
  selectAgent(id);
  const btn = document.querySelector(`.tab[data-tab="${tabName}"]`);
  if (btn) showTab(tabName, btn);
  if (tabName === 'logs') fetchLogs();
  if (tabName === 'env') sendTask({action: 'list_env'});
}

async function quickRestart(id) {
  if (!confirm('Soft-restart the main app on this project?')) return;
  await api('/api/admin/task', {method:'POST', body:JSON.stringify({agent_id:id, payload:{action:'restart_main'}})});
  alert('Soft restart task queued!');
}

async function pingProjectUrl(id, btn) {
  const old = btn.textContent;
  btn.textContent = 'Pinging...';
  btn.disabled = true;
  await api('/api/admin/ping_url', {method:'POST', body:JSON.stringify({agent_id:id})});
  btn.textContent = old;
  btn.disabled = false;
  refreshAll();
}

function renderAgentsSidebar() {
  const pend = agents.filter(a=>a.status==='pending');
  const appr = agents.filter(a=>a.status!=='pending' && !a.is_static);
  document.getElementById('pendingList').innerHTML = pend.length ? pend.map(a=>`
    <div class="agent">
      <div class="row"><strong>${esc(a.effective_name)}</strong><span class="badge pend">pending</span></div>
      <div class="muted">${esc(a.agent_id)}<br>${esc(a.hostname)} • ${esc(a.cwd)}</div>
      <div class="row" style="margin-top:8px">
        <button class="ok" onclick="approve('${esc(a.agent_id)}')">Approve</button>
        <button class="dan" onclick="delAgent('${esc(a.agent_id)}')">Reject</button>
      </div>
    </div>`).join('') : '<div class="muted">None</div>';

  document.getElementById('agentList').innerHTML = appr.length ? appr.map(a=>`
    <div class="agent ${a.agent_id===selectedId?'active':''}" onclick="selectAgent('${esc(a.agent_id)}')">
      <div class="row"><strong>${esc(a.effective_name)}</strong>
        <span class="badge ${a.status==='revoked'?'rev':(a.online?'on':'off')}">${a.status==='revoked'?'revoked':(a.online?'online':'offline')}</span>
      </div>
      <div class="muted">${esc(a.hosting_platform || 'local/vps')} • ${a.last_ram_limit_mb ? a.last_ram_pct.toFixed(0)+'% RAM' : esc(a.os)}</div>
    </div>`).join('') : '<div class="muted">No agents yet</div>';
}

function selectAgent(id) {
  selectedId = id;
  _lastLogsTaskId = null; _lastEnvTaskId = null; _lastEnvData = null; _lastListTaskId = null; lastReadTaskId = null; _dirHistory = []; _currentAbsDir = ''; _lastFiles = [];
  const a = agents.find(x=>x.agent_id===id);
  document.getElementById('noSel').style.display = 'none';
  document.getElementById('ctrl').style.display = 'block';
  document.getElementById('selTitle').textContent = a ? `${a.effective_name} (${a.agent_id})` : id;
  document.getElementById('selMeta').textContent = a ? `• ${a.hosting_platform || 'local/vps'} • ${a.cwd}` : '';
  renderAgentsSidebar();
  refreshTasks();
}

async function approve(id){ await api('/api/admin/approve',{method:'POST',body:JSON.stringify({agent_id:id})}); refreshAll(); }
async function delAgent(id){ await api('/api/admin/delete',{method:'POST',body:JSON.stringify({agent_id:id})}); if(selectedId===id){selectedId=null;document.getElementById('ctrl').style.display='none';document.getElementById('noSel').style.display='block';} refreshAll(); }
async function revokeSelected(){ if(!selectedId) return; await api('/api/admin/revoke',{method:'POST',body:JSON.stringify({agent_id:selectedId})}); refreshAll(); }

async function sendTask(payload, saveSync=false) {
  if (!selectedId) return;
  await api('/api/admin/task', {method:'POST', body:JSON.stringify({agent_id:selectedId, payload, save_sync:saveSync})});
  setTimeout(refreshTasks, 700);
}

function fetchLogs() {
  const custom = document.getElementById('logCustomPath').value.trim();
  const source = custom || document.getElementById('logSource').value || 'managed';
  const lines = parseInt(document.getElementById('logLines').value || '100', 10);
  sendTask({action:'tail_logs', source, lines});
}

function renderEnvTable() {
  const tbody = document.getElementById('envTbody');
  if (!_lastEnvData || !_lastEnvData.env) return;
  const q = (document.getElementById('envSearch').value || '').trim().toLowerCase();
  const entries = Object.entries(_lastEnvData.env).filter(([k]) => !q || k.toLowerCase().includes(q));
  tbody.innerHTML = entries.length ? entries.map(([k, v]) => {
    const isMasked = String(v).startsWith('***');
    return `<tr><td><strong>${esc(k)}</strong></td><td class="${isMasked?'env-masked':''}">${esc(v)}</td></tr>`;
  }).join('') : '<tr><td colspan="2" class="muted">No matching keys</td></tr>';
}

function runCmdOrScript() {
  const type = document.getElementById('cmdType').value;
  const code = document.getElementById('codeInput').value;
  const cwd = document.getElementById('cwd').value.trim();
  const payload = type==='run_cmd' ? {action:'run_cmd', cmd:code} : {action:'run_script', runtime:document.getElementById('runtime').value, code};
  if (cwd) payload.cwd = cwd;
  sendTask(payload);
}

function _parentDir(p) {
  let clean = (p || '').trim();
  if (!clean || clean === '.') {
    const a = agents.find(x => x.agent_id === selectedId);
    clean = _currentAbsDir || (a && a.cwd) || '/';
  }
  clean = clean.replace(/\/+$/, '');
  if (!clean || clean === '') return '/';
  if (clean.startsWith('/')) {
    const idx = clean.lastIndexOf('/');
    return idx <= 0 ? '/' : clean.slice(0, idx);
  }
  const idx = clean.lastIndexOf('/');
  return idx < 0 ? '.' : clean.slice(0, idx) || '.';
}
function _fmtBytes(b) {
  if (!b) return '0 B';
  if (b < 1024) return b + ' B';
  if (b < 1048576) return (b / 1024).toFixed(1) + ' KB';
  return (b / 1048576).toFixed(1) + ' MB';
}
function renderFileList() {
  const box = document.getElementById('fileList');
  const q = (document.getElementById('fileFilter').value || '').trim().toLowerCase();
  const cur = _currentAbsDir || document.getElementById('dirPath').value.trim() || '.';
  const showUp = cur !== '/';
  const upHtml = showUp
    ? `<div class="file-item" style="background:#0f1623;font-weight:700;color:#60a5fa" onclick="goUpDir()"><span>⬆ [DIR] .. (Parent Folder)</span><span class="muted">${esc(_parentDir(cur))}</span></div>`
    : '';
  const filtered = _lastFiles
    .map((f, i) => ({f, i}))
    .filter(({f}) => !q || String(f.name || f.path || '').toLowerCase().includes(q));
  const metaEl = document.getElementById('fileListMeta');
  if (metaEl) metaEl.textContent = `${filtered.length} / ${_lastFiles.length} items${_currentAbsDir ? ' • ' + _currentAbsDir : ''}`;
  const rowsHtml = filtered.map(({f, i}) => {
    const icon = f.is_dir ? '📁 ' : (f.is_symlink ? '🔗 ' : (f.is_hidden ? '🔒 ' : '📄 '));
    const displayName = f.is_dir ? f.name + '/' : f.name;
    const right = f.is_dir ? 'DIR' : `${_fmtBytes(f.size)}${f.mtime ? ' • ' + relTime(f.mtime) : ''}`;
    return `<div class="file-item" onclick="openFileIdx(${i})"><span>${icon}${esc(displayName)}</span><span class="muted">${esc(right)}</span></div>`;
  }).join('');
  box.innerHTML = upHtml + (rowsHtml || '<div class="muted" style="padding:10px">Empty folder (or no matching filter)</div>');
}
function openFileIdx(i) {
  const f = _lastFiles[i];
  if (!f) return;
  const target = f.full_path || f.path;
  if (f.is_dir) {
    jumpDir(target);
  } else {
    document.getElementById('filePath').value = f.path || target;
    readFile();
  }
}
function jumpDir(path) {
  const cur = _currentAbsDir || document.getElementById('dirPath').value.trim() || '.';
  if (cur && cur !== path) _dirHistory.push(cur);
  if (_dirHistory.length > 30) _dirHistory.shift();
  document.getElementById('dirPath').value = path;
  browseDir(path);
}
function goBackDir() {
  if (_dirHistory.length) {
    const prev = _dirHistory.pop();
    document.getElementById('dirPath').value = prev;
    browseDir(prev);
  } else {
    goUpDir();
  }
}
function goUpDir() {
  const cur = _currentAbsDir || document.getElementById('dirPath').value.trim() || '.';
  const parent = _parentDir(cur);
  jumpDir(parent);
}
function browseDir(overridePath) {
  const p = (overridePath !== undefined ? overridePath : document.getElementById('dirPath').value.trim()) || '.';
  document.getElementById('dirPath').value = p;
  document.getElementById('fileListMeta').textContent = 'Loading ' + p + '...';
  sendTask({action:'list_files', path:p});
}
function browseDirRecursive() {
  const p = document.getElementById('dirPath').value.trim() || '.';
  document.getElementById('fileListMeta').textContent = 'Scanning all files under ' + p + '...';
  sendTask({action:'list_files', path:p, recursive:true, depth:4, limit:500});
}
function readFile() {
  const p = document.getElementById('filePath').value.trim();
  if (!p) return;
  document.getElementById('fileEditMeta').textContent = 'Reading ' + p + '...';
  sendTask({action:'read_file', path:p});
}
async function writeFile() {
  const p = document.getElementById('filePath').value.trim();
  if (!p) return;
  await sendTask({action:'write_file', path:p, content:document.getElementById('fileContent').value}, document.getElementById('saveSync').checked);
  setTimeout(() => browseDir(), 900);
}
async function deleteFile() {
  const p = document.getElementById('filePath').value.trim();
  if (!p || !confirm('Delete ' + p + '?')) return;
  await sendTask({action:'delete_file', path:p});
  setTimeout(() => browseDir(), 900);
}
function startBg(){ sendTask({action:'exec_bg', name:document.getElementById('bgName').value.trim()||'worker', cmd:document.getElementById('bgCmd').value.trim()}); }
function stopBg(){ sendTask({action:'stop_bg', name:document.getElementById('bgName').value.trim()}); }

function boxSelect(id) { const el = document.getElementById(id); if (!el) return; el.disabled = false; el.focus(); el.select(); }
async function boxCopy(id, btn) {
  const el = document.getElementById(id); if (!el) return;
  try { await navigator.clipboard.writeText(el.value); const old = btn.textContent; btn.textContent = 'Copied!'; setTimeout(() => { btn.textContent = old; }, 1200); }
  catch { el.focus(); el.select(); document.execCommand('copy'); }
}
function boxClear(id) {
  const el = document.getElementById(id); if (!el) return;
  if (id === 'upCode') { _upBinaryB64 = null; const f = document.getElementById('upFile'); if (f) f.value = ''; }
  el.disabled = false; el.value = ''; el.focus();
}

function showTab(name, btn) {
  ['cmd','logs','env','upload','files','bg','update'].forEach(t => {
    const el = document.getElementById('tab-'+t);
    if (el) el.style.display = (t===name ? 'block' : 'none');
  });
  document.querySelectorAll('.tab').forEach(b=>b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  if (name === 'files' && selectedId) browseDir();
}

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
  if (!pathEl.value.trim() || pathEl.dataset.auto === '1') { pathEl.value = f.name; pathEl.dataset.auto = '1'; }
  const codeEl = document.getElementById('upCode');
  const reader = new FileReader();
  if (_isTextFile(f.name) || f.type.startsWith('text/')) {
    _upBinaryB64 = null; codeEl.disabled = false;
    reader.onload = () => { codeEl.value = String(reader.result || ''); document.getElementById('upInfo').textContent = `Loaded: ${f.name} (${(f.size/1024).toFixed(1)} KB)`; };
    reader.readAsText(f);
  } else {
    reader.onload = () => { _upBinaryB64 = String(reader.result || '').split(',')[1] || ''; codeEl.value = `[Binary file ready: ${f.name}]`; codeEl.disabled = true; document.getElementById('upInfo').textContent = `Binary: ${f.name} (${(f.size/1024).toFixed(1)} KB)`; };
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

  if (_upBinaryB64) {
    const pyWrite = `import base64, pathlib\np = pathlib.Path(${JSON.stringify(targetPath)})\np.parent.mkdir(parents=True, exist_ok=True)\np.write_bytes(base64.b64decode(${JSON.stringify(_upBinaryB64)}))\nprint(f'Saved binary {p} ({p.stat().st_size} bytes)')`;
    const p1 = {action: 'run_script', runtime: 'python', code: pyWrite};
    if (cwd) p1.cwd = cwd;
    await sendTask(p1, false);
  } else {
    await sendTask({action: 'write_file', path: targetPath, content: codeVal}, saveSync);
  }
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

function onAgentScriptPick() {
  const f = document.getElementById('updAgentFile').files[0];
  if (!f) return;
  const reader = new FileReader();
  reader.onload = () => { document.getElementById('updAgentCode').value = String(reader.result || ''); };
  reader.readAsText(f);
}
async function uploadHubMasterScript() {
  const src = document.getElementById('updAgentCode').value;
  if (!src || src.length < 200) { alert('Pick or paste hub_agent.py source first.'); return; }
  const r = await api('/api/admin/upload_agent_script', {method:'POST', body:JSON.stringify({content: src})});
  if (r && r.ok) alert('Saved as Hub master hub_agent.py (sha256: ' + r.sha256.slice(0, 12) + ')');
  else alert((r && r.error) || 'Failed to save script');
}
function pushInlineSelfUpdate() {
  const src = document.getElementById('updAgentCode').value;
  if (!src || src.length < 200) { alert('Paste hub_agent.py source first.'); return; }
  if (!confirm('Push this script and self-update the selected agent?')) return;
  sendTask({action:'self_update', content: src});
}

// Modals
function closeModals() {
  document.getElementById('metaModal').classList.remove('open');
  document.getElementById('staticModal').classList.remove('open');
}
function openStaticModal() {
  ['sName','sUrl','sAccount','sGit','sLinks','sNotes'].forEach(id => document.getElementById(id).value = '');
  document.getElementById('staticModal').classList.add('open');
}
async function saveStaticProject() {
  const name = document.getElementById('sName').value.trim();
  const url = document.getElementById('sUrl').value.trim();
  if (!name || !url) { alert('Project Name and Public URL are required.'); return; }
  const r = await api('/api/admin/static_project', {
    method: 'POST',
    body: JSON.stringify({
      display_name: name,
      public_url: url,
      hosting_platform: document.getElementById('sPlatform').value,
      account_email_note: document.getElementById('sAccount').value.trim(),
      git_repo: document.getElementById('sGit').value.trim(),
      quick_links: document.getElementById('sLinks').value.trim(),
      notes: document.getElementById('sNotes').value.trim(),
    }),
  });
  if (r && r.ok) { closeModals(); refreshAll(); }
  else alert((r && r.error) || 'Failed to add project');
}

function openEditMeta(id) {
  const a = agents.find(x => x.agent_id === id);
  if (!a) return;
  document.getElementById('mAgentId').value = id;
  document.getElementById('mDisplayName').value = a.display_name || a.project_name || '';
  document.getElementById('mAccountNote').value = a.account_email_note || '';
  document.getElementById('mPlatform').value = a.hosting_platform || 'local/vps';
  document.getElementById('mUrlOverride').value = a.custom_url_override || '';
  document.getElementById('mGitRepo').value = a.git_repo || '';
  const ql = (a.custom_quick_links && a.custom_quick_links.length ? a.custom_quick_links : a.quick_links) || [];
  document.getElementById('mQuickLinks').value = ql.map(x => `${x.label}:${x.path}`).join(',');
  document.getElementById('mNotes').value = a.notes || '';
  document.getElementById('metaModal').classList.add('open');
}
async function saveMetaModal() {
  const id = document.getElementById('mAgentId').value;
  await api('/api/admin/project_meta', {
    method: 'POST',
    body: JSON.stringify({
      agent_id: id,
      display_name: document.getElementById('mDisplayName').value.trim(),
      account_email_note: document.getElementById('mAccountNote').value.trim(),
      hosting_platform: document.getElementById('mPlatform').value,
      custom_url_override: document.getElementById('mUrlOverride').value.trim(),
      git_repo: document.getElementById('mGitRepo').value.trim(),
      custom_quick_links: document.getElementById('mQuickLinks').value.trim(),
      notes: document.getElementById('mNotes').value.trim(),
    }),
  });
  closeModals();
  refreshAll();
}
async function deleteFromModal() {
  const id = document.getElementById('mAgentId').value;
  if (!id || !confirm('Permanently remove this project from the Hub?')) return;
  closeModals();
  await delAgent(id);
}

async function refreshTasks() {
  if (!selectedId) return;
  const res = await api('/api/admin/tasks?agent_id=' + encodeURIComponent(selectedId));
  if (!res) return;
  const tasks = res.tasks || [];

  const latestList = tasks.find(t=>t.action==='list_files' && t.status==='done' && t.ok && Array.isArray(t.data));
  if (latestList && latestList.id !== _lastListTaskId) {
    _lastListTaskId = latestList.id;
    _lastFiles = latestList.data;
    if (latestList.stdout && latestList.stdout.startsWith('DIR:')) {
      _currentAbsDir = latestList.stdout.slice(4).trim();
      document.getElementById('dirPath').value = _currentAbsDir;
    } else if (latestList.payload && latestList.payload.path) {
      document.getElementById('dirPath').value = latestList.payload.path;
    }
    renderFileList();
  }
  const latestRead = tasks.find(t=>t.action==='read_file' && t.status==='done' && t.ok && t.data && t.data.content!==undefined);
  if (latestRead && latestRead.id !== lastReadTaskId) {
    lastReadTaskId = latestRead.id;
    document.getElementById('filePath').value = latestRead.data.path || latestRead.data.full_path || '';
    document.getElementById('fileContent').value = latestRead.data.content || '';
    const sz = latestRead.data.size !== undefined ? _fmtBytes(latestRead.data.size) : '';
    const trunc = latestRead.data.truncated ? ' • TRUNCATED (512 KB cap)' : '';
    document.getElementById('fileEditMeta').textContent = `File Content${sz ? ' (' + sz + ')' : ''}${trunc}`;
  }
  const latestLogs = tasks.find(t=>t.action==='tail_logs' && t.status==='done' && t.data);
  if (latestLogs && latestLogs.id !== _lastLogsTaskId) {
    _lastLogsTaskId = latestLogs.id;
    document.getElementById('logsOutput').textContent = latestLogs.data.content || '(empty log output)';
    const sel = document.getElementById('logSource');
    const curVal = sel.value;
    const avail = latestLogs.data.available_logs || [];
    sel.innerHTML = '<option value="managed">Managed App (stdout/stderr)</option>' +
      avail.map(x => `<option value="${esc(x.path)}">${esc(x.path)} (${(x.size/1024).toFixed(1)} KB)</option>`).join('');
    if ([...sel.options].some(o => o.value === curVal)) sel.value = curVal;
  }
  const latestEnv = tasks.find(t=>t.action==='list_env' && t.status==='done' && t.data);
  if (latestEnv && latestEnv.id !== _lastEnvTaskId) {
    _lastEnvTaskId = latestEnv.id;
    _lastEnvData = latestEnv.data;
    renderEnvTable();
  }

  document.getElementById('taskLog').innerHTML = tasks.map(t=>`
    <div class="panel">
      <div class="row">
        <strong>${esc(t.action)}</strong>
        <span class="badge ${t.status==='done'?(t.ok?'on':'rev'):'pend'}">${esc(t.status)}${t.elapsed_ms?' • '+t.elapsed_ms+'ms':''}</span>
      </div>
      ${t.stdout?`<pre>${esc(t.stdout)}</pre>`:''}
      ${t.stderr?`<pre style="color:#fca5a5">${esc(t.stderr)}</pre>`:''}
      ${t.data && !['list_files','read_file','tail_logs','list_env'].includes(t.action)?`<pre>${esc(JSON.stringify(t.data,null,2))}</pre>`:''}
    </div>`).join('') || '<div class="muted">No tasks yet</div>';
}

async function logout(){ await api('/api/auth/logout',{method:'POST'}); location.reload(); }
async function logoutAll(){ if(confirm('Log out all devices?')){ await api('/api/auth/logout_all',{method:'POST'}); location.reload(); } }

refreshAll();
setInterval(refreshAll, 5000);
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

    def _send_text(self, code: int, text: str, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self._send_security_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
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

        # Agent Poll Endpoint (100% backward-compatible + optional RAM telemetry params)
        if path == "/api/agent/poll":
            agent_id = (qs.get("agent_id", [""])[0] or self.headers.get("X-Agent-ID", "")).strip()
            def _opt_f(k: str) -> Optional[float]:
                v = qs.get(k, [""])[0]
                try:
                    return float(v) if v != "" else None
                except ValueError:
                    return None
            if not STORE.verify_agent_token(
                agent_id,
                self._bearer_token(),
                ram_used_mb=_opt_f("ram_used_mb"),
                ram_limit_mb=_opt_f("ram_limit_mb"),
                ram_pct=_opt_f("ram_pct"),
            ):
                return self._send_json(401, {"error": "Unauthorized agent"})
            tasks = STORE.pop_queued_tasks(agent_id)
            return self._send_json(200, {"tasks": tasks})

        # Latest hub_agent.py endpoint for 1-click self-update
        if path == "/api/agent/latest-script":
            agent_id = (qs.get("agent_id", [""])[0] or self.headers.get("X-Agent-ID", "")).strip()
            authed = STORE.verify_agent_token(agent_id, self._bearer_token())
            if not authed:
                sid = self._get_cookie("hub_sid")
                authed = bool(STORE.get_session(sid, self._ua_hash()))
            if not authed:
                return self._send_json(401, {"error": "Unauthorized"})
            src = _get_latest_agent_script()
            if not src:
                return self._send_json(404, {"error": "No master hub_agent.py uploaded yet"})
            sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
            return self._send_text(200, src, extra_headers={"X-Script-SHA256": sha})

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

        if path == "/api/admin/project_meta":
            if not self._require_admin(check_csrf=True):
                return
            ok = STORE.update_project_meta(str(body.get("agent_id", "")).strip(), body)
            return self._send_json(200 if ok else 404, {"ok": ok})

        if path == "/api/admin/static_project":
            if not self._require_admin(check_csrf=True):
                return
            try:
                aid = STORE.create_static_project(body)
                # Run an immediate quick health check in background
                url = str(body.get("public_url") or body.get("custom_url_override") or "").strip()
                if url:
                    def _bg_ping() -> None:
                        ok, code, ms = ping_public_url(url, timeout=5.0)
                        STORE.update_health_status(aid, ok, code, ms)
                    threading.Thread(target=_bg_ping, daemon=True).start()
                return self._send_json(200, {"ok": True, "agent_id": aid})
            except Exception as exc:
                return self._send_json(400, {"error": str(exc)})

        if path == "/api/admin/ping_url":
            if not self._require_admin(check_csrf=True):
                return
            aid = str(body.get("agent_id", "")).strip()
            target = next((a for a in STORE.list_agents() if a["agent_id"] == aid), None)
            if not target or not target.get("effective_url"):
                return self._send_json(404, {"error": "No public URL configured for this project"})
            ok, code, ms = ping_public_url(target["effective_url"], timeout=5.0)
            STORE.update_health_status(aid, ok, code, ms)
            return self._send_json(200, {"ok": ok, "status_code": code, "latency_ms": ms})

        if path == "/api/admin/upload_agent_script":
            if not self._require_admin(check_csrf=True):
                return
            src = str(body.get("content", ""))
            if len(src) < 200:
                return self._send_json(400, {"error": "Script content too short"})
            try:
                compile(src, "hub_agent.py", "exec")
            except SyntaxError as exc:
                return self._send_json(400, {"error": f"Python syntax error: {exc}"})
            STORE.set_meta("latest_agent_script", src)
            sha = hashlib.sha256(src.encode("utf-8")).hexdigest()
            return self._send_json(200, {"ok": True, "sha256": sha})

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
        """Prevents waitress multi-port apps from leaking sockets on public_port."""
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

    health_monitor = HealthMonitor(STORE, interval_sec=HUB_HEALTH_INTERVAL)
    health_monitor.start()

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
        health_monitor.stop()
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
    sys.stderr.write(f"[central_hub] DB={HUB_DB_PATH} | Listening on ports {bound_ports} ({mode_info})\n")
    for extra_srv in servers[1:]:
        threading.Thread(target=extra_srv.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        health_monitor.stop()
        if child_proc and child_proc.poll() is None:
            child_proc.terminate()
        for s in servers:
            s.server_close()


if __name__ == "__main__":
    main()
