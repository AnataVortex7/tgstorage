#!/usr/bin/env python3
"""
Universal Zero-Dependency Remote Hub Agent (Public-Repo Safe, Unrestricted Access)
==================================================================================
Drop this single file into ANY project (Docker, Koyeb, HF Spaces, Render,
Codespaces, VPS, or local PC). Uses ONLY Python 3 standard library (0 pip installs).

Security (Public-Repo Safe):
- Zero secrets are stored in this file.
- Connects over HTTPS to your Main Hub and stays in "pending" state until you
  approve it from your Hub dashboard (or pass HUB_TOKEN via platform ENV).
- Once approved, full unrestricted filesystem & command access is enabled
  (relative, absolute, parent, and home paths are all allowed).
- Never crashes your main app: auto-retries with backoff if Hub is offline.

Usage:
  1) Background alongside any app (Docker / Procfile / Shell):
       python3 hub_agent.py &
  2) Supervisor mode (enables 1-second soft-restart of main app without redeploy):
       python3 hub_agent.py --exec "node index.js"
  3) Inside an existing Python app (1-line import):
       import hub_agent; hub_agent.start_in_background()

Main Hub Routes to add on https://dangerous-pet-mpsc-7c9b4b98.koyeb.app :
  1) POST /api/agent/register
       Req JSON : {agent_id, project_name, hostname, cwd, os, python, pid, token?}
       Res JSON : {"status": "approved"|"pending", "session_token": "...", "sync_files": [{"path": "...", "content": "..."}]}
  2) GET  /api/agent/poll?agent_id=<id>   (Header: Authorization: Bearer <session_token>)
       Res JSON : {"tasks": [{"id": "t1", "action": "...", ...}]}  (or 204 / {"tasks": []})
  3) POST /api/agent/result               (Header: Authorization: Bearer <session_token>)
       Req JSON : {agent_id, task_id, ok, stdout, stderr, returncode, data, elapsed_ms}
"""

from __future__ import annotations

import re
import argparse
import hashlib
import hmac
import json
import os
import platform
import shlex
import shutil
import signal
import socket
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
from pathlib import Path
from typing import Any, Dict, List, Optional

# ==============================================================================
# DEFAULT CONFIGURATION (Safe to commit in public repos — no secrets here)
# ==============================================================================
DEFAULT_HUB_URL = "https://dangerous-pet-mpsc-7c9b4b98.koyeb.app"

HUB_URL = os.environ.get("HUB_URL", DEFAULT_HUB_URL).rstrip("/")
HUB_TOKEN = os.environ.get("HUB_TOKEN", "").strip()  # Optional: set in platform ENV for auto-approve
PROJECT_NAME = os.environ.get("PROJECT_NAME", "").strip() or Path.cwd().name
POLL_INTERVAL = float(os.environ.get("HUB_POLL_INTERVAL", "5"))
POLL_TIMEOUT = float(os.environ.get("HUB_POLL_TIMEOUT", "30"))
CMD_TIMEOUT = int(os.environ.get("HUB_CMD_TIMEOUT", "60"))
MAX_OUTPUT_CHARS = int(os.environ.get("HUB_MAX_OUTPUT", "64000"))
ALLOW_HTTP = os.environ.get("HUB_ALLOW_HTTP", "0") == "1"
SILENT = os.environ.get("HUB_AGENT_SILENT", "0") == "1"

PROJECT_ROOT = Path(os.environ.get("HUB_PROJECT_ROOT", os.getcwd())).resolve()
START_TIME = time.time()


def _log(msg: str) -> None:
    if not SILENT:
        ts = time.strftime("%H:%M:%S")
        sys.stderr.write(f"[hub_agent {ts}] {msg}\n")
        sys.stderr.flush()


def _id_proof(agent_id: str) -> str:
    """Proof that this is the same server, made from a secret it already has.

    The secret itself is never sent. "manual" means there is no secret, so the
    Hub asks for approval again after a restart.
    """
    for key in ("HUB_TOKEN", "BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "SESSION_KEY",
                "SECRET_KEY", "API_HASH", "TG_API_HASH", "MONGO_URI", "MONGODB_URI"):
        secret = os.environ.get(key, "").strip()
        if secret:
            return hmac.new(secret.encode("utf-8"), f"hub-agent-proof:{agent_id}".encode("utf-8"),
                            hashlib.sha256).hexdigest()
    return "manual"


def _get_or_create_agent_id() -> str:
    """Returns an agent_id that stays the same across restarts, redeploys and IP changes.

    Order: HUB_AGENT_ID env > hash of the deploy URL > random id saved on disk (no URL).
    """
    env_id = os.environ.get("HUB_AGENT_ID", "").strip()
    if env_id:
        return env_id

    # Platform URLs first. RENDER is last because an old RENDER_EXTERNAL_URL can be
    # left over after moving a service to another platform.
    for key in (
        "KOYEB_PUBLIC_DOMAIN",
        "SPACE_HOST",
        "RAILWAY_PUBLIC_DOMAIN",
        "RENDER_EXTERNAL_URL",
        "HUB_PUBLIC_URL",
        "WEB_URL",
        "PUBLIC_URL",
    ):
        url = os.environ.get(key, "").strip().lower()
        url = url.split("://", 1)[-1].rstrip("/")
        if url:
            # HUB_TOKEN (if set) keys the hash, so the id cannot be guessed from the URL.
            secret = os.environ.get("HUB_TOKEN", "").strip()
            digest = hashlib.sha256(f"{secret}\n{url}".encode("utf-8")).hexdigest()[:16]
            label = re.sub(r"[^a-z0-9-]+", "-", url.split(".", 1)[0])[:40]
            return f"{label}-{digest}"

    # No URL (PC / VPS): keep a random id in a place that survives a reboot (not /tmp).
    root_hash = hashlib.sha256(str(PROJECT_ROOT).encode("utf-8")).hexdigest()[:10]
    name = f".hub_agent_id_{root_hash}"
    old_file = Path(tempfile.gettempdir()) / name
    places = [Path("/data") / name, Path.home() / name, PROJECT_ROOT / name]
    saved = ""
    for f in places + [old_file]:
        try:
            saved = f.read_text(encoding="utf-8").strip()
        except Exception:
            continue
        if saved:
            break
    new_id = saved or f"{PROJECT_NAME}-{uuid.uuid4().hex[:12]}"
    for f in places:
        try:
            f.write_text(new_id, encoding="utf-8")
            break
        except Exception:
            continue
    return new_id


def resolve_path(path_str: str) -> Path:
    """Resolves any relative, absolute, parent, or ~ path without restrictions."""
    if not path_str or "\x00" in path_str:
        raise ValueError("Invalid file path")
    p = Path(os.path.expanduser(path_str))
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    return p.resolve()


def _display_path(p: Path) -> str:
    try:
        return str(p.relative_to(PROJECT_ROOT))
    except ValueError:
        return str(p)


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... [truncated {len(text) - limit} chars] ...\n" + text[-half:]


class ManagedAppSupervisor:
    """Optional supervisor for --exec mode so main app can soft-restart in 1-2s."""

    def __init__(self, exec_cmd: Optional[str]) -> None:
        self.exec_cmd = exec_cmd
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._stop = False

    def start(self) -> None:
        if not self.exec_cmd:
            return
        self._spawn()

    def _spawn(self) -> None:
        with self._lock:
            if self._stop or not self.exec_cmd:
                return
            _log(f"Starting main app: {self.exec_cmd}")
            self.proc = subprocess.Popen(self.exec_cmd, shell=True, cwd=str(PROJECT_ROOT))

    def restart(self) -> Dict[str, Any]:
        if not self.exec_cmd:
            return {"ok": False, "error": "Agent not started in --exec supervisor mode."}
        with self._lock:
            old_pid = self.proc.pid if self.proc else None
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=3)
            self.proc = subprocess.Popen(self.exec_cmd, shell=True, cwd=str(PROJECT_ROOT))
            return {"ok": True, "old_pid": old_pid, "new_pid": self.proc.pid}

    def stop(self) -> None:
        self._stop = True
        with self._lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass

    def wait_forever(self) -> int:
        if not self.exec_cmd:
            while not self._stop:
                time.sleep(1)
            return 0
        while not self._stop:
            proc = self.proc
            if proc is None:
                time.sleep(0.5)
                continue
            code = proc.poll()
            if code is not None:
                time.sleep(0.5)
                if self.proc is proc and not self._stop:
                    return code
            time.sleep(0.5)
        return 0


class HubAgent:
    def __init__(
        self,
        hub_url: str = HUB_URL,
        supervisor: Optional[ManagedAppSupervisor] = None,
    ) -> None:
        if not ALLOW_HTTP and not hub_url.startswith("https://"):
            raise ValueError("HUB_URL must use https:// (set HUB_ALLOW_HTTP=1 only for local dev).")
        self.hub_url = hub_url.rstrip("/")
        self.agent_id = _get_or_create_agent_id()
        self.session_token: Optional[str] = None
        self.supervisor = supervisor
        self.stop_event = threading.Event()
        self.bg_procs: Dict[str, subprocess.Popen] = {}
        self._bg_lock = threading.Lock()
        self._ssl_ctx = ssl.create_default_context()

    # ------------------------------------------------------------------
    # HTTP Helper (Zero-Dependency stdlib)
    # ------------------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        url = f"{self.hub_url}{path}"
        headers = {
            "User-Agent": "UniversalHubAgent/1.0",
            "Accept": "application/json",
            "X-Agent-ID": self.agent_id,
        }
        if self.session_token:
            headers["Authorization"] = f"Bearer {self.session_token}"

        data_bytes = None
        if payload is not None:
            data_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        ctx = self._ssl_ctx if url.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            return json.loads(raw)

    # ------------------------------------------------------------------
    # Registration & Startup Auto-Sync
    # ------------------------------------------------------------------
    def register(self) -> bool:
        payload: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "project_name": PROJECT_NAME,
            "hostname": socket.gethostname(),
            "cwd": str(PROJECT_ROOT),
            "os": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "pid": os.getpid(),
            "supervisor_mode": bool(self.supervisor and self.supervisor.exec_cmd),
        }
        if HUB_TOKEN:
            payload["token"] = HUB_TOKEN
        payload["id_proof"] = _id_proof(self.agent_id)

        res = self._request("POST", "/api/agent/register", payload=payload, timeout=15.0)
        status = res.get("status", "")
        if status == "approved" and res.get("session_token"):
            self.session_token = str(res["session_token"])
            _log(f"Connected & approved on Hub as '{self.agent_id}'")
            sync_files = res.get("sync_files") or []
            if sync_files:
                self._apply_sync_files(sync_files)
            return True

        _log(f"Waiting for Hub approval (status={status or 'pending'}, agent_id={self.agent_id})")
        return False

    def _apply_sync_files(self, files: List[Dict[str, Any]]) -> None:
        applied = 0
        for item in files:
            try:
                p = resolve_path(str(item["path"]))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(item.get("content", "")), encoding="utf-8")
                applied += 1
            except Exception as exc:
                _log(f"Sync skip {item.get('path')}: {exc}")
        if applied:
            _log(f"Auto-synced {applied} file(s) from Hub.")

    # ------------------------------------------------------------------
    # Task Dispatcher (Full Unrestricted Access)
    # ------------------------------------------------------------------
    def execute_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        task_id = str(task.get("id", uuid.uuid4().hex[:8]))
        action = str(task.get("action", "")).strip().lower()
        result: Dict[str, Any] = {
            "agent_id": self.agent_id,
            "task_id": task_id,
            "ok": False,
            "stdout": "",
            "stderr": "",
            "returncode": 0,
            "data": None,
        }

        try:
            work_dir = str(resolve_path(str(task["cwd"]))) if task.get("cwd") else str(PROJECT_ROOT)

            if action == "ping":
                result["ok"] = True
                result["data"] = {
                    "agent_id": self.agent_id,
                    "project_name": PROJECT_NAME,
                    "uptime_sec": round(time.time() - START_TIME, 1),
                    "cwd": str(PROJECT_ROOT),
                    "bg_running": self._list_bg(),
                }

            elif action == "list_files":
                sub = str(task.get("path", ".")).strip() or "."
                base = resolve_path(sub)
                entries: List[Dict[str, Any]] = []
                for entry in sorted(base.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    try:
                        size = entry.stat().st_size if entry.is_file() else 0
                    except OSError:
                        size = 0
                    entries.append({
                        "name": entry.name,
                        "path": _display_path(entry),
                        "is_dir": entry.is_dir(),
                        "size": size,
                    })
                result["ok"] = True
                result["data"] = entries

            elif action == "read_file":
                p = resolve_path(str(task["path"]))
                content = p.read_text(encoding="utf-8", errors="replace")
                result["ok"] = True
                result["data"] = {"path": _display_path(p), "content": _truncate(content, 256000)}

            elif action == "write_file":
                p = resolve_path(str(task["path"]))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(task.get("content", "")), encoding="utf-8")
                result["ok"] = True
                result["data"] = {"path": _display_path(p), "bytes": p.stat().st_size}

            elif action == "delete_file":
                p = resolve_path(str(task["path"]))
                if p.is_dir():
                    shutil.rmtree(p)
                elif p.exists() or p.is_symlink():
                    p.unlink()
                result["ok"] = True
                result["data"] = {"deleted": _display_path(p)}

            elif action == "run_cmd":
                cmd = str(task["cmd"])
                timeout = int(task.get("timeout", CMD_TIMEOUT))
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=work_dir,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
                result["ok"] = proc.returncode == 0
                result["stdout"] = _truncate(proc.stdout)
                result["stderr"] = _truncate(proc.stderr)
                result["returncode"] = proc.returncode

            elif action == "run_script":
                timeout = int(task.get("timeout", CMD_TIMEOUT))
                runtime = str(task.get("runtime", "python")).lower()
                if task.get("path"):
                    script_path = resolve_path(str(task["path"]))
                    cmd_list = self._runtime_cmd(runtime, str(script_path))
                    proc = subprocess.run(
                        cmd_list,
                        cwd=work_dir,
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                    )
                else:
                    code = str(task.get("code", ""))
                    ext = {"python": ".py", "node": ".js", "bash": ".sh", "sh": ".sh"}.get(runtime, ".py")
                    with tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8") as tmp:
                        tmp.write(code)
                        tmp_path = tmp.name
                    try:
                        cmd_list = self._runtime_cmd(runtime, tmp_path)
                        proc = subprocess.run(
                            cmd_list,
                            cwd=work_dir,
                            capture_output=True,
                            text=True,
                            timeout=timeout,
                        )
                    finally:
                        try:
                            os.unlink(tmp_path)
                        except OSError:
                            pass
                result["ok"] = proc.returncode == 0
                result["stdout"] = _truncate(proc.stdout)
                result["stderr"] = _truncate(proc.stderr)
                result["returncode"] = proc.returncode

            elif action == "exec_bg":
                name = str(task.get("name", f"bg_{uuid.uuid4().hex[:6]}"))
                cmd = str(task["cmd"])
                with self._bg_lock:
                    old = self.bg_procs.get(name)
                    if old and old.poll() is None:
                        old.terminate()
                    log_path = os.path.join(tempfile.gettempdir(), f"hub_bg_{name}.log")
                    log_fh = open(log_path, "ab")
                    proc = subprocess.Popen(cmd, shell=True, cwd=work_dir, stdout=log_fh, stderr=subprocess.STDOUT)
                    log_fh.close()
                    self.bg_procs[name] = proc
                result["ok"] = True
                result["data"] = {"name": name, "pid": proc.pid, "log_file": log_path}

            elif action == "stop_bg":
                name = str(task["name"])
                with self._bg_lock:
                    proc = self.bg_procs.pop(name, None)
                if proc and proc.poll() is None:
                    proc.terminate()
                    result["ok"] = True
                    result["data"] = {"stopped": name, "pid": proc.pid}
                else:
                    result["ok"] = False
                    result["stderr"] = f"Background task '{name}' not running."

            elif action == "list_bg":
                result["ok"] = True
                result["data"] = self._list_bg()

            elif action == "restart_main":
                if self.supervisor:
                    info = self.supervisor.restart()
                    result["ok"] = bool(info.get("ok"))
                    result["data"] = info
                    if not result["ok"]:
                        result["stderr"] = str(info.get("error", ""))
                else:
                    result["stderr"] = "Supervisor mode (--exec) not enabled."

            else:
                result["stderr"] = f"Unknown action: {action}"

        except subprocess.TimeoutExpired as exc:
            result["stderr"] = f"Timed out after {exc.timeout}s"
            result["returncode"] = -1
        except Exception as exc:
            result["stderr"] = f"{type(exc).__name__}: {exc}"
            result["returncode"] = 1

        result["elapsed_ms"] = int((time.time() - t0) * 1000)
        return result

    def _runtime_cmd(self, runtime: str, script_path: str) -> List[str]:
        if runtime in ("python", "python3", "py"):
            return [sys.executable, script_path]
        if runtime in ("node", "js", "javascript"):
            return ["node", script_path]
        if runtime in ("bash", "sh"):
            return ["sh", script_path]
        return shlex.split(runtime) + [script_path]

    def _list_bg(self) -> List[Dict[str, Any]]:
        out = []
        with self._bg_lock:
            for name, proc in list(self.bg_procs.items()):
                code = proc.poll()
                out.append({"name": name, "pid": proc.pid, "running": code is None, "exit_code": code})
        return out

    def _run_and_report(self, task: Dict[str, Any]) -> None:
        res = self.execute_task(task)
        try:
            self._request("POST", "/api/agent/result", payload=res, timeout=15.0)
        except Exception as exc:
            _log(f"Failed to send result for task {res.get('task_id')}: {exc}")

    # ------------------------------------------------------------------
    # Main Resilient Loop
    # ------------------------------------------------------------------
    def run_forever(self) -> None:
        backoff = 3.0
        while not self.stop_event.is_set():
            try:
                if not self.session_token:
                    approved = self.register()
                    if not approved:
                        self.stop_event.wait(min(backoff, 15.0))
                        backoff = min(backoff * 1.5, 15.0)
                        continue
                    backoff = 3.0

                q = urllib.parse.urlencode({"agent_id": self.agent_id})
                data = self._request("GET", f"/api/agent/poll?{q}", timeout=POLL_TIMEOUT)
                tasks = data.get("tasks") or []
                for task in tasks:
                    t = threading.Thread(target=self._run_and_report, args=(task,), daemon=True)
                    t.start()

                backoff = 3.0
                if not tasks:
                    self.stop_event.wait(POLL_INTERVAL)

            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    _log(f"Session rejected ({exc.code}); re-registering...")
                    self.session_token = None
                elif exc.code == 404:
                    _log("Hub route not ready yet (404); retrying silently...")
                else:
                    _log(f"Hub HTTP {exc.code}; retrying in {int(backoff)}s")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 1.8, 30.0)

            except Exception as exc:
                _log(f"Hub unreachable ({type(exc).__name__}); retrying in {int(backoff)}s")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 1.8, 30.0)

    def stop(self) -> None:
        self.stop_event.set()
        with self._bg_lock:
            for proc in self.bg_procs.values():
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass


def start_in_background(hub_url: str = HUB_URL) -> HubAgent:
    """Import-and-run helper for existing Python projects."""
    agent = HubAgent(hub_url=hub_url)
    t = threading.Thread(target=agent.run_forever, name="hub-agent", daemon=True)
    t.start()
    return agent


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal Zero-Dependency Hub Agent")
    parser.add_argument("--hub", default=HUB_URL, help="Main Hub HTTPS URL")
    parser.add_argument("--exec", dest="exec_cmd", default=None, help="Optional main app command to supervise")
    args = parser.parse_args()

    supervisor = ManagedAppSupervisor(args.exec_cmd)
    agent = HubAgent(hub_url=args.hub, supervisor=supervisor)

    def _handle_sig(signum: int, _frame: Any) -> None:
        agent.stop()
        supervisor.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    if args.exec_cmd:
        t = threading.Thread(target=agent.run_forever, name="hub-agent", daemon=True)
        t.start()
        supervisor.start()
        sys.exit(supervisor.wait_forever())
    else:
        agent.run_forever()


if __name__ == "__main__":
    main()