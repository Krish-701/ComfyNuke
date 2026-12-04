#!/usr/bin/env python3
"""
ComfyNuke code distribution server (HTTP :8600).

- Serves scripts + workflows for Nuke artists
- /admin  — browser UI (login) to enable/disable LAN IPs
- /comfyui/* — optional reverse proxy to ComfyUI :8188 with same IP gate

Usage on Ubuntu (repo root):
  cd /home/radhakrishnan/Comfyui-Setup/ComfyNuke
  python3 server/serve_code.py --host 0.0.0.0 --port 8600

Artist Nuke:
  exec(__import__('urllib.request').request.urlopen(
    'http://192.168.91.13:8600/nuke/remote_bootstrap.py', timeout=60
  ).read().decode('utf-8'))

Admin:
  http://192.168.91.13:8600/admin
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from functools import partial
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

# Allow `python3 server/serve_code.py` from repo root
_SERVER_DIR = Path(__file__).resolve().parent
if str(_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_SERVER_DIR))

from access_control import AccessControl  # noqa: E402
from comfy_lane import ComfyLane  # noqa: E402
from project_codes import ProjectCodes, workflow_name  # noqa: E402
from workflow_routes import (  # noqa: E402
    default_upstream,
    discover_workflow_files,
    load_routes,
    ping_upstream,
    save_routes,
    server_by_id,
    snapshot as routes_snapshot,
)
from usage_log import (  # noqa: E402
    UsageLog,
    classify_comfy_path,
    infer_workflow,
    infer_nuke_tool,
    parse_history_completion,
    parse_prompt_id_from_queue_response,
    EVENT_ACCESS_DENIED,
    EVENT_API,
    EVENT_BOOTSTRAP,
    EVENT_DOWNLOAD,
    EVENT_UPLOAD,
)


# Only serve these path prefixes (relative to repo root). Blocks random FS access.
ALLOWED_PREFIXES = (
    "nuke/",
    "client/",
    "docs/",
    "Workflows/",
    "Edit_Image_v08.json",
    "Edit_Image_Hi_res.json",
    "Edit_Image_Hi_res_v04.json",
    "Edit_Image_Hi_res_v03.json",
    "Edit_Image_Hi_res_v02.json",
    "Edit_Image_Hi_res_v01.json",
    "Edit_Image_Ref_Hi_res_v02.json",
    "Edit_Image_Ref_Hi_res_v01.json",
    "Edit Image Hi_res.json",
    "Edit_Image_v07.json",
    "Edit_Image_v06.json",
    "Edit_Image_v05.json",
    "Image_generation_v01.json",
    "Image_Description_v01.json",
    "video_minimax_h3_i2v.json",
    "studio_config.json",
    "studio_config.example.json",
    "workflow_routes.json",
    "VERSION",
    "README.md",
    "PLAYBOOK.md",
    ".gitignore",
)

# Root-level workflow JSON names that may be added without editing this tuple.
_WORKFLOW_NAME_PREFIXES = (
    "Edit_Image",
    "Image_generation",
    "Image_outpaint",
    "Image_Description",
    "video_",
)


# A graph may move between these folders. Sync and GET follow the file name.
_WORKFLOW_FOLDERS = (
    "Workflows/Video",
    "Workflows/Comp",
    "Workflows/Images",
    "Workflows",
)


def resolve_workflow_file(root: Path, rel: str) -> Optional[Path]:
    """Return the workflow file, including after it moves to another Workflows folder."""
    rel = (rel or "").replace("\\", "/").lstrip("/")
    if not rel:
        return None
    root_r = root.resolve()
    direct = (root_r / rel).resolve()
    try:
        direct.relative_to(root_r)
    except ValueError:
        return None
    if direct.is_file():
        return direct
    name = Path(rel).name
    if not name.lower().endswith(".json"):
        return None
    for folder in _WORKFLOW_FOLDERS:
        alt = (root_r / folder / name).resolve()
        try:
            alt.relative_to(root_r)
        except ValueError:
            continue
        if alt.is_file():
            return alt
    return None


def _rel_is_allowed(rel_posix: str) -> bool:
    if rel_posix in SYNC_FILES or rel_posix in ALLOWED_PREFIXES:
        return True
    for pref in ALLOWED_PREFIXES:
        if pref.endswith("/") and (rel_posix.startswith(pref) or rel_posix + "/" == pref):
            return True
        if rel_posix == pref:
            return True
    if "/" in rel_posix or not rel_posix.endswith(".json"):
        return False
    name = rel_posix
    for pfx in _WORKFLOW_NAME_PREFIXES:
        if name.startswith(pfx) or name.startswith(pfx.replace("_", " ")):
            return True
    return False

# Files artists must stay in sync with (workflows + Nuke client code).
# Keep in lockstep with nuke/remote_bootstrap.py _SYNC_FILES.
SYNC_FILES = (
    "nuke/ComfyEdit.py",
    "nuke/launch.py",
    "client/comfy_client.py",
    "Workflows/Edit_Image_v08.json",
    "Workflows/Edit_Image_Hi_res.json",
    "Workflows/Edit_Image_Hi_res_v04.json",
    "Workflows/Edit_Image_Ref_Hi_res_v02.json",
    "Workflows/Image_generation_v01.json",
    "Workflows/Image_outpaint_v01.json",
    "Workflows/Image_Description_v01.json",
    "Workflows/video_minimax_h3_i2v.json",
    "Workflows/Video/DepthCrafter_Depth_V02.json",
    "Workflows/Video/LTX_2.5_Alpha_Mate_V02.json",
    "Workflows/Video/INI-Character-Remove_v01.json",
    "Workflows/Images/Image_upscale_Creative_V01.json",
    "Workflows/Images/Image_IMI_Upscale_V01.json",
    "studio_config.json",
    "studio_config.example.json",
    "workflow_routes.json",
)

# Never serve
BLOCKED_PARTS = (
    ".git",
    "__pycache__",
    ".env",
    "client/out",
    ".ssh",
    "server/access_control.json",
    "access_control.json",
)

SESSION_COOKIE = "comfynuke_admin"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root: Path) -> Dict[str, Any]:
    files: List[Dict[str, Any]] = []
    fingerprint_parts: List[str] = []
    for rel in SYNC_FILES:
        p = resolve_workflow_file(root, rel) or (root / rel)
        entry: Dict[str, Any] = {"path": rel, "optional": rel == "studio_config.json"}
        if p.is_file():
            digest = _sha256_file(p)
            st = p.stat()
            entry.update(
                {
                    "sha256": digest,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                    "present": True,
                }
            )
            fingerprint_parts.append("%s:%s" % (rel, digest))
        else:
            entry.update(
                {
                    "sha256": None,
                    "size": 0,
                    "mtime": 0,
                    "present": False,
                }
            )
            fingerprint_parts.append("%s:missing" % rel)
        files.append(entry)

    raw = "\n".join(fingerprint_parts).encode("utf-8")
    full = hashlib.sha256(raw).hexdigest()
    version = full[:12]
    label = ""
    ver_file = root / "VERSION"
    if ver_file.is_file():
        try:
            for line in ver_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    label = line
                    break
        except Exception:
            label = ""

    return {
        "name": "ComfyNuke",
        "version": version,
        "label": label or version,
        "generated_at": int(time.time()),
        "files": files,
    }


_PKG_VERSION_CACHE: Dict[str, Any] = {"at": 0.0, "version": ""}


def package_version(root: Path) -> str:
    """Short hash of the artist sync set. Cached a few seconds."""
    now = time.time()
    cached = str(_PKG_VERSION_CACHE.get("version") or "")
    if cached and now - float(_PKG_VERSION_CACHE.get("at") or 0) < 5:
        return cached
    try:
        ver = str(build_manifest(root).get("version") or "")
    except Exception:
        ver = cached
    if ver:
        _PKG_VERSION_CACHE["at"] = now
        _PKG_VERSION_CACHE["version"] = ver
    return ver


# prompt_id -> package hash accepted on POST /prompt.
# Cleared when this process restarts. An old Nuke poll is not in here, or
# its hash no longer matches, so history tells that session the job stopped.
_PROMPT_BUILDS: Dict[str, str] = {}
_PROMPT_BUILD_LOCK = threading.Lock()
_PROMPT_BUILD_MAX = 4000
_RELOAD_SCRIPT_BODY = "Reload the script.\nPix-Edit was updated.\n"


def remember_accepted_prompt(prompt_id: str, build: str) -> None:
    pid = (prompt_id or "").strip()
    got = (build or "").strip()
    if not pid or not got:
        return
    with _PROMPT_BUILD_LOCK:
        _PROMPT_BUILDS.pop(pid, None)
        _PROMPT_BUILDS[pid] = got
        while len(_PROMPT_BUILDS) > _PROMPT_BUILD_MAX:
            _PROMPT_BUILDS.pop(next(iter(_PROMPT_BUILDS)))


def history_is_current(prompt_id: str, request_build: str, package: str) -> bool:
    """True when a Nuke history poll may still follow the real ComfyUI job."""
    if not package:
        return True
    pid = (prompt_id or "").strip()
    req = (request_build or "").strip()
    with _PROMPT_BUILD_LOCK:
        stored = _PROMPT_BUILDS.get(pid, "")
    if stored:
        return stored == package
    # This process did not accept the job (hub was restarted, or the script
    # changed before the id was stored). Only the package loaded right now
    # may keep watching it.
    return bool(req) and req == package


def history_prompt_id(path: str) -> str:
    parts = (path or "").strip("/").split("/")
    if len(parts) == 2 and parts[0] == "history" and parts[1]:
        return parts[1]
    return ""


def stale_job_history(prompt_id: str) -> bytes:
    """Body an already-open Nuke understands as a finished, failed job."""
    payload = {
        prompt_id: {
            "outputs": {},
            "status": {
                "status_str": "error",
                "completed": False,
                "messages": [
                    "Reload the script.",
                    "Pix-Edit was updated.",
                ],
            },
        }
    }
    return json.dumps(payload).encode("utf-8")


class ComfyNukeHandler(SimpleHTTPRequestHandler):
    server_version = "ComfyNukeCode/1.4"
    # Injected in main()
    access: AccessControl
    usage: UsageLog
    comfy_upstream: str = "http://127.0.0.1:8188"
    admin_html_path: Path = Path("server/admin_ui.html")

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[code-server] %s - %s\n" % (self.address_string(), fmt % args))

    def end_headers(self) -> None:
        self.send_header(
            "Cache-Control", "no-store, no-cache, must-revalidate, max-age=0"
        )
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        SimpleHTTPRequestHandler.end_headers(self)

    def _repo_root(self) -> Path:
        try:
            return Path(self.directory).resolve()
        except Exception:
            return Path(".").resolve()

    def _client_ip(self) -> str:
        # Always use TCP peer address. Do NOT trust X-Forwarded-For (artists
        # could spoof it and bypass the allowlist).
        return (self.client_address[0] if self.client_address else "") or ""

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: Any, status: int = 200, extra_headers=None) -> None:
        body = json.dumps(obj).encode("utf-8")
        self._send_bytes(
            body, "application/json; charset=utf-8", status=status, extra_headers=extra_headers
        )

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _session_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie") or ""
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except Exception:
            return None
        morsel = cookie.get(SESSION_COOKIE)
        if not morsel:
            return None
        return morsel.value

    def _is_admin(self) -> bool:
        """Authenticated session (any role)."""
        return self.access.session_ok(self._session_token())

    def _session_user(self) -> Optional[Dict[str, Any]]:
        return self.access.session_info(self._session_token())

    def _require_perm(self, perm: str) -> bool:
        """True if session has permission; else sends 401/403 JSON and returns False."""
        info = self._session_user()
        if not info:
            self._send_json({"error": "Not authenticated"}, status=401)
            return False
        if not self.access.session_has(self._session_token(), perm):
            self._send_json(
                {
                    "error": "Permission denied (role=%s needs %s)"
                    % (info.get("role"), perm),
                    "role": info.get("role"),
                    "permission": perm,
                },
                status=403,
            )
            return False
        return True

    def _identity(self) -> Dict[str, str]:
        ip = self._client_ip()
        try:
            self.access.reload()
        except Exception:
            pass
        m = self.access.lookup_machine(ip)
        m["ip"] = m.get("ip") or ip
        return m

    def _require_artist_ip(self) -> bool:
        """Return True if request may continue; else already sent 403.

        Reloads ACL from disk each check so enable/disable in the admin UI
        applies immediately to the next upload/queue (no service restart).
        """
        try:
            self.access.reload()
        except Exception:
            pass
        ip = self._client_ip()
        ok, reason = self.access.client_allowed(ip)
        if ok:
            return True
        ident = self.access.lookup_machine(ip)
        try:
            self.usage.log(
                event=EVENT_ACCESS_DENIED,
                ip=ip,
                machine_id=ident.get("id") or "",
                label=ident.get("label") or "",
                group=ident.get("group") or "",
                method=self.command,
                path=urlparse(self.path).path,
                status=403,
                detail=reason,
            )
        except Exception:
            pass
        body = (
            "ACCESS DENIED for IP %s (%s).\n"
            "Your machine is disabled or not on the allowlist.\n"
            "Admin: http://SERVER:8600/admin → enable this IP "
            "(Access Control master switch must be ON).\n"
            "ComfyUI jobs must use http://SERVER:8600/comfyui (not :8188).\n"
        ) % (ip, reason)
        self._send_bytes(body.encode("utf-8"), "text/plain; charset=utf-8", status=403)
        return False

    def translate_path(self, path: str) -> str:
        root = Path(self.directory).resolve()  # type: ignore[attr-defined]
        path = path.split("?", 1)[0].split("#", 1)[0]
        rel = path.lstrip("/")
        if rel == "":
            return str(root / ".code_server_index.html")

        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return str(root / ".forbidden")

        rel_posix = candidate.relative_to(root).as_posix()
        for bad in BLOCKED_PARTS:
            if bad in rel_posix.split("/") or rel_posix.startswith(bad):
                return str(root / ".forbidden")

        if not _rel_is_allowed(rel_posix):
            return str(root / ".forbidden")

        # Older menus still request a root JSON or Workflows/Comp/<name>.json
        # after the graph has moved. Serve the file from whichever folder has it.
        if not candidate.is_file() and rel.lower().endswith(".json"):
            alt = resolve_workflow_file(root, rel_posix)
            if alt is not None and alt.is_file():
                return str(alt)

        return str(candidate)

    # ------------------------------------------------------------------ admin / operator portal
    def _handle_admin_get(self, path_only: str) -> bool:
        # Same login UI for /admin, /operator, /login (role decides features after sign-in)
        if path_only in (
            "/admin",
            "/admin/",
            "/operator",
            "/operator/",
            "/login",
            "/login/",
        ):
            html_path = self.admin_html_path
            if not html_path.is_file():
                self._send_bytes(b"admin UI missing\n", "text/plain", status=500)
                return True
            body = html_path.read_bytes()
            self._send_bytes(
                body,
                "text/html; charset=utf-8",
                extra_headers=[
                    ("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0"),
                    ("Pragma", "no-cache"),
                    ("Expires", "0"),
                ],
            )
            return True

        if path_only == "/admin/api/machines/export.csv":
            if not self._require_perm("machines.view"):
                return True
            try:
                self.access.reload()
            except Exception:
                pass
            csv_text = self.access.export_machines_csv()
            body = csv_text.encode("utf-8")
            self._send_bytes(
                body,
                "text/csv; charset=utf-8",
                extra_headers=[
                    (
                        "Content-Disposition",
                        'attachment; filename="pixedit_machines.csv"',
                    )
                ],
            )
            return True

        if path_only == "/admin/api/state":
            try:
                self.access.reload()
            except Exception:
                pass
            st = self.access.snapshot()
            sess = self._session_user()
            st["authenticated"] = bool(sess)
            st["client_ip"] = self._client_ip()
            st["comfy_proxy"] = "http://%s/comfyui" % (
                self.headers.get("Host") or "SERVER:8600"
            )
            st["acl_enabled"] = st.get("enabled")
            if sess:
                st["user"] = {
                    "username": sess.get("username"),
                    "display_name": sess.get("display_name"),
                    "role": sess.get("role"),
                    "permissions": sess.get("permissions") or [],
                    "user_id": sess.get("user_id"),
                    "can_assign_project_code": bool(sess.get("can_assign_project_code")),
                }
            else:
                st["user"] = None
            # hide list details if not logged in
            if not st["authenticated"]:
                st["ips"] = []
                st["groups"] = []
            elif not self.access.session_has(self._session_token(), "machines.view"):
                st["ips"] = []
            self._send_json(st)
            return True

        if path_only == "/admin/api/users":
            if not self._require_perm("users.manage"):
                return True
            self._send_json({"ok": True, "users": self.access.list_users()})
            return True

        if path_only == "/admin/api/comfy-routes":
            if not self._require_perm("machines.view"):
                return True
            self._send_json(routes_snapshot(self._repo_root()))
            return True

        if path_only == "/admin/api/projects":
            if not self._require_perm("machines.view"):
                return True
            try:
                self.projects.reload()
            except Exception:
                pass
            discovered = discover_workflow_files(self._repo_root())
            self._send_json(self.projects.snapshot(discovered))
            return True

        if path_only == "/admin/api/comfy-routes/ping":
            if not self._require_perm("machines.view"):
                return True
            qs = parse_qs(urlparse(self.path).query)
            sid = str((qs.get("id") or [""])[0] or "").strip()
            cfg = load_routes(self._repo_root())
            srv = server_by_id(cfg, sid) if sid else None
            if not srv:
                self._send_json({"ok": False, "error": "unknown server id"}, status=404)
                return True
            info = ping_upstream(str(srv.get("url") or ""))
            info["id"] = sid
            info["url"] = srv.get("url")
            info["name"] = srv.get("name")
            self._send_json(info)
            return True

        # ---- usage logs (auth required) ----
        if path_only in (
            "/admin/api/logs",
            "/admin/api/logs/summary",
            "/admin/api/logs/job",
            "/admin/api/logs/export.csv",
            "/admin/api/logs/export_summary.csv",
            "/admin/api/logs/export_workflows.csv",
            "/admin/api/logs/export_projects.csv",
        ):
            need = "logs.export" if "export" in path_only else "logs.view"
            if not self._require_perm(need):
                return True
            qs = parse_qs(urlparse(self.path).query)
            def _one(key: str, default: str = "") -> str:
                v = qs.get(key) or [default]
                return str(v[0] if v else default)

            def _ts(key: str) -> Optional[float]:
                raw = _one(key, "")
                if not raw:
                    return None
                try:
                    return float(raw)
                except Exception:
                    # ISO date YYYY-MM-DD
                    try:
                        return time.mktime(time.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S"))
                    except Exception:
                        try:
                            return time.mktime(time.strptime(raw[:10], "%Y-%m-%d"))
                        except Exception:
                            return None

            since = _ts("since") or _ts("from")
            until = _ts("until") or _ts("to")
            rng = (_one("range") or "").strip().lower()
            now = time.time()
            if rng in ("today", "daily"):
                loc = time.localtime(now)
                since = time.mktime(
                    (loc.tm_year, loc.tm_mon, loc.tm_mday, 0, 0, 0, 0, 0, -1)
                )
                until = now
            elif rng in ("yesterday", "yday"):
                loc = time.localtime(now - 24 * 3600)
                since = time.mktime(
                    (loc.tm_year, loc.tm_mon, loc.tm_mday, 0, 0, 0, 0, 0, -1)
                )
                until = time.mktime(
                    (loc.tm_year, loc.tm_mon, loc.tm_mday, 23, 59, 59, 0, 0, -1)
                )
            elif rng in ("24h", "last24", "last_24_hour", "last_24_hours"):
                since = now - 24 * 3600
                until = now
            elif rng in ("7d", "7days", "last7", "last_7_days"):
                since = now - 7 * 24 * 3600
                until = now
            elif rng in ("30d", "30days", "last30", "last_30_days"):
                since = now - 30 * 24 * 3600
                until = now
            elif rng in ("month", "this_month"):
                loc = time.localtime(now)
                since = time.mktime(
                    (loc.tm_year, loc.tm_mon, 1, 0, 0, 0, 0, 0, -1)
                )
                until = now
            # date-only `to` → end of that day
            to_raw = _one("to") or _one("until")
            if to_raw and len(to_raw.strip()) == 10 and until is not None:
                try:
                    until = time.mktime(time.strptime(to_raw.strip() + " 23:59:59", "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    pass
            ip = _one("ip")
            label = _one("label")
            group = _one("group")
            event = _one("event")
            workflow = _one("workflow")
            project = _one("project")
            q = _one("q")
            try:
                limit = int(_one("limit", "500"))
            except Exception:
                limit = 500

            if path_only == "/admin/api/logs/job":
                pid = _one("id") or _one("prompt_id") or _one("q")
                hits = self.usage.find_by_prompt_id(pid, limit=80)
                who = None
                for r in hits:
                    if r.get("label") or r.get("ip"):
                        who = {
                            "label": r.get("label") or "",
                            "group": r.get("group") or "",
                            "ip": r.get("ip") or "",
                            "machine_id": r.get("machine_id") or "",
                            "workflow": r.get("workflow") or "",
                            "event": r.get("event") or "",
                            "ts_iso": r.get("ts_iso") or "",
                            "runtime_sec": r.get("runtime_sec"),
                            "prompt_id": r.get("prompt_id") or "",
                            "project_code": "",
                        }
                        break
                if who:
                    for r in hits:
                        code = str(r.get("project_code") or "").strip()
                        if code:
                            who["project_code"] = code
                            break
                self._send_json(
                    {
                        "ok": True,
                        "prompt_id": pid,
                        "found": bool(hits),
                        "who": who,
                        "count": len(hits),
                        "events": hits,
                    }
                )
                return True

            if path_only == "/admin/api/logs/summary":
                payload = self.usage.summary(since=since, until=until)
                payload["range"] = rng or "custom"
                payload["since"] = since
                payload["until"] = until
                payload["since_iso"] = (
                    time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(since))
                    if since
                    else ""
                )
                payload["until_iso"] = (
                    time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(until))
                    if until
                    else ""
                )
                payload["from_date"] = payload["since_iso"][:10] if since else ""
                payload["to_date"] = payload["until_iso"][:10] if until else ""
                self._send_json(payload)
                return True

            if path_only == "/admin/api/logs":
                rows = self.usage.iter_records(
                    since=since,
                    until=until,
                    ip=ip,
                    label=label,
                    group=group,
                    event=event,
                    workflow=workflow,
                    project=project,
                    q=q,
                    limit=limit,
                )
                self._send_json({"ok": True, "count": len(rows), "logs": rows})
                return True

            if path_only == "/admin/api/logs/export.csv":
                rows = self.usage.iter_records(
                    since=since,
                    until=until,
                    ip=ip,
                    label=label,
                    group=group,
                    event=event,
                    workflow=workflow,
                    project=project,
                    q=q,
                    limit=min(limit, 50_000),
                    reverse=False,
                )
                csv_text = self.usage.to_csv(rows, kind="events")
                body = csv_text.encode("utf-8")
                self._send_bytes(
                    body,
                    "text/csv; charset=utf-8",
                    extra_headers=[
                        (
                            "Content-Disposition",
                            'attachment; filename="pixedit_usage_events.csv"',
                        )
                    ],
                )
                return True

            if path_only == "/admin/api/logs/export_summary.csv":
                summ = self.usage.summary(since=since, until=until)
                csv_text = self.usage.to_csv(summ.get("users") or [], kind="summary")
                body = csv_text.encode("utf-8")
                self._send_bytes(
                    body,
                    "text/csv; charset=utf-8",
                    extra_headers=[
                        (
                            "Content-Disposition",
                            'attachment; filename="pixedit_usage_summary.csv"',
                        )
                    ],
                )
                return True

            if path_only == "/admin/api/logs/export_projects.csv":
                payload = self.usage.summary(since=since, until=until)
                csv_text = self.usage.to_csv(payload.get("projects") or [], kind="projects")
                body = csv_text.encode("utf-8")
                self._send_bytes(
                    body,
                    "text/csv; charset=utf-8",
                    extra_headers=[
                        (
                            "Content-Disposition",
                            'attachment; filename="pixedit_usage_projects.csv"',
                        )
                    ],
                )
                return True

            if path_only == "/admin/api/logs/export_workflows.csv":
                summ = self.usage.summary(since=since, until=until)
                csv_text = self.usage.to_csv(summ.get("workflows") or [], kind="workflows")
                body = csv_text.encode("utf-8")
                self._send_bytes(
                    body,
                    "text/csv; charset=utf-8",
                    extra_headers=[
                        (
                            "Content-Disposition",
                            'attachment; filename="pixedit_usage_workflows.csv"',
                        )
                    ],
                )
                return True

        return False

    def _handle_admin_post(self, path_only: str) -> bool:
        if not path_only.startswith("/admin/api/"):
            return False

        data = self._read_json_body()

        if path_only == "/admin/api/login":
            user = str(data.get("username") or "")
            pw = str(data.get("password") or "")
            pub = self.access.authenticate(user, pw)
            if not pub:
                try:
                    self.usage.log(
                        event="admin_login_fail",
                        ip=self._client_ip(),
                        detail="bad_credentials",
                        status=401,
                    )
                except Exception:
                    pass
                self._send_json({"error": "Invalid username or password"}, status=401)
                return True
            token = self.access.create_session(
                username=str(pub.get("username") or user),
                role=str(pub.get("role") or "viewer"),
            )
            cookie = "%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d" % (
                SESSION_COOKIE,
                token,
                12 * 3600,
            )
            try:
                self.usage.log(
                    event="admin_login",
                    ip=self._client_ip(),
                    label=str(pub.get("username") or user),
                    detail="role=%s" % pub.get("role"),
                    status=200,
                )
            except Exception:
                pass
            self._send_json(
                {"ok": True, "user": pub},
                extra_headers=[("Set-Cookie", cookie)],
            )
            return True

        if path_only == "/admin/api/logout":
            self.access.destroy_session(self._session_token())
            cookie = "%s=; Path=/; HttpOnly; Max-Age=0" % SESSION_COOKIE
            self._send_json({"ok": True}, extra_headers=[("Set-Cookie", cookie)])
            return True

        # All other admin APIs need session + role permission
        if not self._is_admin():
            self._send_json({"error": "Not authenticated"}, status=401)
            return True

        # map path -> required permission
        perm_map = {
            "/admin/api/set_enabled": "acl.toggle",
            "/admin/api/upsert_ip": "machines.edit",
            "/admin/api/update_entry": "machines.edit",
            "/admin/api/set_ip_enabled": "machines.edit",
            "/admin/api/set_group_enabled": "machines.edit",
            "/admin/api/rename_group": "machines.edit",
            "/admin/api/add_group": "machines.edit",
            "/admin/api/remove_group": "machines.edit",
            "/admin/api/remove_ip": "machines.edit",
            "/admin/api/change_password": "dashboard.view",  # self password
            "/admin/api/users/create": "users.manage",
            "/admin/api/users/update": "users.manage",
            "/admin/api/users/delete": "users.manage",
            "/admin/api/comfy-routes/save": "machines.edit",
            "/admin/api/set_ip_workflows": "machines.edit",
            "/admin/api/ip_workflow_add": "machines.edit",
            "/admin/api/ip_workflow_remove": "machines.edit",
            "/admin/api/set_group_workflow": "machines.edit",
            "/admin/api/machines/import": "machines.edit",
            "/admin/api/projects/save": "machines.edit",
            "/admin/api/projects/import": "machines.edit",
            "/admin/api/projects/archive": "machines.edit",
            "/admin/api/projects/archive-many": "machines.edit",
            "/admin/api/projects/restore": "machines.edit",
            "/admin/api/projects/workflows": "machines.edit",
        }

        try:
            need = perm_map.get(path_only)
            if need and not self._require_perm(need):
                return True

            if path_only == "/admin/api/set_enabled":
                self.access.set_enabled(bool(data.get("enabled")))
                self._send_json({"ok": True, "enabled": bool(data.get("enabled"))})
                return True
            if path_only == "/admin/api/upsert_ip":
                entry = self.access.upsert_ip(
                    str(data.get("ip") or ""),
                    label=str(data.get("label") or ""),
                    enabled=bool(data.get("enabled", True)),
                    group=str(data.get("group") or ""),
                    entry_id=str(data.get("id") or "") or None,
                )
                self._send_json({"ok": True, "entry": entry})
                return True
            if path_only == "/admin/api/update_entry":
                entry = self.access.update_entry(
                    ip=str(data.get("ip") or "") or None,
                    entry_id=str(data.get("id") or "") or None,
                    new_ip=data.get("new_ip"),
                    label=data.get("label"),
                    group=data.get("group"),
                    enabled=data.get("enabled") if "enabled" in data else None,
                    skip_project_code=(
                        data.get("skip_project_code")
                        if "skip_project_code" in data
                        else None
                    ),
                )
                self._send_json({"ok": True, "entry": entry})
                return True
            if path_only == "/admin/api/set_ip_enabled":
                ok = self.access.set_ip_enabled(
                    str(data.get("ip") or ""), bool(data.get("enabled"))
                )
                if not ok:
                    self._send_json({"error": "IP not found"}, status=404)
                    return True
                self._send_json({"ok": True})
                return True
            if path_only == "/admin/api/set_group_enabled":
                n = self.access.set_group_enabled(
                    str(data.get("group") or ""), bool(data.get("enabled"))
                )
                self._send_json({"ok": True, "updated": n})
                return True
            if path_only == "/admin/api/rename_group":
                n = self.access.rename_group(
                    str(data.get("old_name") or data.get("old") or ""),
                    str(data.get("new_name") or data.get("new") or ""),
                )
                self._send_json({"ok": True, "updated": n})
                return True
            if path_only == "/admin/api/add_group":
                g = self.access.add_group(str(data.get("name") or data.get("group") or ""))
                self._send_json({"ok": True, "group": g})
                return True
            if path_only == "/admin/api/remove_group":
                n = self.access.remove_group(
                    str(data.get("name") or data.get("group") or ""),
                    reassign_to=str(data.get("reassign_to") or "Ungrouped"),
                )
                self._send_json({"ok": True, "moved": n})
                return True
            if path_only == "/admin/api/remove_ip":
                ok = self.access.remove_ip(
                    ip=str(data.get("ip") or ""),
                    entry_id=str(data.get("id") or ""),
                )
                if not ok:
                    self._send_json({"error": "IP not found"}, status=404)
                    return True
                self._send_json({"ok": True})
                return True
            if path_only == "/admin/api/change_password":
                # users may only change their own password unless admin
                sess = self._session_user() or {}
                target = str(data.get("username") or sess.get("username") or "")
                if (
                    target != sess.get("username")
                    and not self.access.session_has(self._session_token(), "users.manage")
                ):
                    self._send_json({"error": "can only change your own password"}, status=403)
                    return True
                ok = self.access.change_password(
                    target,
                    str(data.get("old_password") or ""),
                    str(data.get("new_password") or ""),
                )
                if not ok:
                    self._send_json({"error": "current password wrong"}, status=400)
                    return True
                self._send_json({"ok": True})
                return True
            if path_only == "/admin/api/users/create":
                u = self.access.create_user(
                    username=str(data.get("username") or ""),
                    password=str(data.get("password") or ""),
                    role=str(data.get("role") or "viewer"),
                    display_name=str(data.get("display_name") or ""),
                    enabled=bool(data.get("enabled", True)),
                )
                self._send_json({"ok": True, "user": u})
                return True
            if path_only == "/admin/api/users/update":
                u = self.access.update_user(
                    username=str(data.get("username") or ""),
                    user_id=str(data.get("id") or ""),
                    display_name=data.get("display_name"),
                    role=data.get("role"),
                    enabled=data.get("enabled") if "enabled" in data else None,
                    new_password=data.get("new_password") or data.get("password"),
                    can_assign_project_code=(
                        data.get("can_assign_project_code")
                        if "can_assign_project_code" in data
                        else None
                    ),
                )
                self._send_json({"ok": True, "user": u})
                return True
            if path_only == "/admin/api/logs/assign_project":
                sess = self._session_user() or {}
                if not sess.get("can_assign_project_code"):
                    self._send_json(
                        {"error": "This user is not allowed to add a project code"},
                        status=403,
                    )
                    return True
                raw_code = str(data.get("project_code") or data.get("code") or "")
                canonical = ""
                if self.projects is not None:
                    canonical = self.projects.match(raw_code) or ""
                if not canonical:
                    self._send_json(
                        {"error": "Project code not recognized"},
                        status=400,
                    )
                    return True
                try:
                    result = self.usage.set_project_on_prompt(
                        str(data.get("prompt_id") or data.get("id") or ""),
                        canonical,
                        by_user=str(sess.get("username") or ""),
                    )
                except ValueError as e:
                    self._send_json({"error": str(e)}, status=400)
                    return True
                self._send_json({"ok": True, **result})
                return True
            if path_only == "/admin/api/users/delete":
                ok = self.access.delete_user(
                    username=str(data.get("username") or ""),
                    user_id=str(data.get("id") or ""),
                )
                if not ok:
                    self._send_json({"error": "user not found"}, status=404)
                    return True
                self._send_json({"ok": True})
                return True
            if path_only == "/admin/api/comfy-routes/save":
                saved = save_routes(self._repo_root(), data)
                self._send_json({"ok": True, "config": saved})
                return True
            if path_only == "/admin/api/set_ip_workflows":
                e = self.access.set_ip_workflows(
                    ip=str(data.get("ip") or ""),
                    entry_id=str(data.get("id") or ""),
                    mode=str(data.get("mode") or "all"),
                    workflows=data.get("workflows") or data.get("allowed_workflows"),
                )
                self._send_json({"ok": True, "entry": e})
                return True
            if path_only == "/admin/api/ip_workflow_add":
                e = self.access.add_ip_workflow(
                    ip=str(data.get("ip") or ""),
                    entry_id=str(data.get("id") or ""),
                    filename=str(data.get("file") or data.get("workflow") or ""),
                )
                self._send_json({"ok": True, "entry": e})
                return True
            if path_only == "/admin/api/ip_workflow_remove":
                e = self.access.remove_ip_workflow(
                    ip=str(data.get("ip") or ""),
                    entry_id=str(data.get("id") or ""),
                    filename=str(data.get("file") or data.get("workflow") or ""),
                )
                self._send_json({"ok": True, "entry": e})
                return True
            if path_only == "/admin/api/machines/import":
                csv_text = str(data.get("csv") or data.get("text") or "")
                out = self.access.import_machines_csv(csv_text)
                self._send_json({"ok": True, **out})
                return True
            if path_only == "/admin/api/projects/save":
                try:
                    row = self.projects.save_code(
                        str(data.get("code") or ""),
                        note=str(data.get("note") or ""),
                        entry_id=str(data.get("id") or ""),
                        group=str(data.get("group") or ""),
                    )
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, status=400)
                    return True
                self._send_json({"ok": True, "code": row})
                return True
            if path_only == "/admin/api/projects/import":
                try:
                    out = self.projects.import_codes(
                        str(data.get("text") or data.get("codes") or ""),
                        str(data.get("group") or ""),
                    )
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, status=400)
                    return True
                self._send_json({"ok": True, **out})
                return True
            if path_only == "/admin/api/projects/archive-many":
                ids = data.get("ids") or []
                if not isinstance(ids, list):
                    ids = []
                out = self.projects.set_archived_many([str(i) for i in ids], True)
                self._send_json({"ok": True, **out})
                return True
            if path_only == "/admin/api/projects/archive":
                try:
                    row = self.projects.set_archived(str(data.get("id") or ""), True)
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, status=400)
                    return True
                self._send_json({"ok": True, "code": row})
                return True
            if path_only == "/admin/api/projects/restore":
                try:
                    row = self.projects.set_archived(str(data.get("id") or ""), False)
                except ValueError as e:
                    self._send_json({"ok": False, "error": str(e)}, status=400)
                    return True
                self._send_json({"ok": True, "code": row})
                return True
            if path_only == "/admin/api/projects/workflows":
                names = data.get("workflows") or data.get("files") or []
                if not isinstance(names, list):
                    names = []
                saved = self.projects.set_required([str(n) for n in names])
                self._send_json({"ok": True, "require_workflows": saved})
                return True
            if path_only == "/admin/api/set_group_workflow":
                out = self.access.set_group_workflow(
                    group=str(data.get("group") or ""),
                    filename=str(data.get("file") or data.get("workflow") or ""),
                    action=str(data.get("action") or ""),
                )
                self._send_json({"ok": True, **out})
                return True
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return True
        except Exception as e:
            self._send_json({"error": str(e)}, status=500)
            return True

        self._send_json({"error": "unknown admin API"}, status=404)
        return True

    def _workflow_from_prompt_body(self, body: Optional[bytes]) -> Tuple[str, Dict[str, Any], str]:
        payload: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}
        client_id = ""
        if body:
            try:
                parsed = json.loads(body.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception:
                payload = {}
        prompt = payload.get("prompt") if isinstance(payload.get("prompt"), dict) else {}
        raw_extra = payload.get("extra_data")
        if isinstance(raw_extra, dict):
            extra = raw_extra
        client_id = str(payload.get("client_id") or "")
        hint = workflow_name(
            str(extra.get("workflow_file") or extra.get("workflow") or "")
        )
        wf_name = infer_workflow(
            prompt,
            client_id=client_id,
            extra=extra,
            repo_root=self._repo_root(),
        )
        if not wf_name and hint:
            wf_name = hint
        return wf_name, payload, client_id

    def _enforce_project_code(self, body: Optional[bytes], ident: Dict[str, str]) -> Optional[bytes]:
        """Return stamped body, or None after sending a 403."""
        try:
            self.projects.reload()
        except Exception:
            pass
        wf_name, payload, client_id = self._workflow_from_prompt_body(body)
        extra = payload.get("extra_data") if isinstance(payload.get("extra_data"), dict) else {}
        raw_code = str(extra.get("project_code") or "")
        skip = str(ident.get("skip_project_code") or "") in ("1", "true", "True")
        ok, canonical, err = self.projects.check(wf_name, raw_code, skip)
        if not ok:
            msg = err or "Project code not recognized"
            try:
                self.usage.log(
                    event=EVENT_ACCESS_DENIED,
                    ip=ident.get("ip") or self._client_ip(),
                    machine_id=ident.get("id") or "",
                    label=ident.get("label") or "",
                    group=ident.get("group") or "",
                    method="POST",
                    path="/prompt",
                    status=403,
                    client_id=client_id,
                    workflow=wf_name,
                    detail="project_code: " + msg,
                    project_code=raw_code.strip(),
                )
            except Exception:
                pass
            self._send_json(
                {"error": msg, "workflow": wf_name, "project_code": raw_code.strip()},
                status=403,
            )
            return None
        extra = dict(extra)
        extra["workflow_file"] = extra.get("workflow_file") or wf_name
        extra["project_code"] = canonical
        extra["project_bypass"] = bool(skip and self.projects.requires(wf_name))
        payload = dict(payload)
        payload["extra_data"] = extra
        return json.dumps(payload).encode("utf-8")

    # ------------------------------------------------------------------ comfy proxy
    def _log_comfy_traffic(
        self,
        *,
        method: str,
        path: str,
        status: int,
        t0: float,
        body_in: Optional[bytes],
        body_out: Optional[bytes],
        ident: Dict[str, str],
    ) -> None:
        try:
            kind = classify_comfy_path(method, path)
            duration_ms = int(max(0.0, (time.time() - t0) * 1000))
            bytes_in = len(body_in) if body_in else 0
            bytes_out = len(body_out) if body_out else 0
            base = {
                "ip": ident.get("ip") or self._client_ip(),
                "machine_id": ident.get("id") or "",
                "label": ident.get("label") or "",
                "group": ident.get("group") or "",
                "method": method,
                "path": path,
                "status": status,
                "duration_ms": duration_ms,
                "bytes_in": bytes_in,
                "bytes_out": bytes_out,
            }
            if kind == "job_queue" and body_out:
                pid = parse_prompt_id_from_queue_response(body_out)
                client_id = ""
                detail = "queued"
                prompt = {}
                extra = {}
                wf_hint = ""
                if body_in:
                    try:
                        payload = json.loads(body_in.decode("utf-8"))
                        client_id = str(payload.get("client_id") or "")
                        # light hint from filename_prefix if present in prompt graph
                        prompt = payload.get("prompt") or {}
                        extra = payload.get("extra_data") or {}
                        wf_hint = ""
                        if isinstance(extra, dict):
                            wf_hint = str(
                                extra.get("workflow_file")
                                or extra.get("workflow")
                                or ""
                            )
                        for node in prompt.values() if isinstance(prompt, dict) else []:
                            if not isinstance(node, dict):
                                continue
                            pref = (node.get("inputs") or {}).get("filename_prefix")
                            if isinstance(pref, str) and pref:
                                detail = "prefix=" + pref[:80]
                                break
                    except Exception:
                        extra = {}
                        wf_hint = ""
                if pid:
                    wf_name = infer_workflow(
                        prompt if isinstance(prompt, dict) else None,
                        client_id=client_id,
                        detail=detail,
                        extra=extra if isinstance(extra, dict) else None,
                        repo_root=self._repo_root(),
                    )
                    if not wf_name and wf_hint:
                        wf_name = str(wf_hint).replace("\\", "/").split("/")[-1]
                    tool = infer_nuke_tool(
                        workflow=wf_name,
                        extra=extra if isinstance(extra, dict) else None,
                        client_id=client_id,
                        detail=detail,
                    )
                    project_code = ""
                    project_bypass = False
                    if isinstance(extra, dict):
                        project_code = str(extra.get("project_code") or "").strip()
                        project_bypass = bool(extra.get("project_bypass"))
                    self.usage.track_job_start(
                        pid,
                        ip=base["ip"],
                        machine_id=base["machine_id"],
                        label=base["label"],
                        group=base["group"],
                        client_id=client_id,
                        detail=detail,
                        workflow=wf_name,
                        tool=tool,
                        project_code=project_code,
                        project_bypass=project_bypass,
                    )
                else:
                    self.usage.log(event=EVENT_API, detail="prompt_no_id", **base)
                return

            if kind == "history" and body_out and status == 200:
                done = parse_history_completion(path, body_out)
                if done:
                    for pid, st in done:
                        self.usage.track_job_done(
                            pid,
                            status=st,
                            ip=base["ip"],
                            detail="history_" + st,
                        )
                    return
                # no completion yet — skip noisy history polls
                return

            if kind == EVENT_UPLOAD:
                self.usage.log(event=EVENT_UPLOAD, detail="image_upload", **base)
                return
            if kind == EVENT_DOWNLOAD:
                self.usage.log(event=EVENT_DOWNLOAD, detail="view_download", **base)
                return
            # skip high-frequency noise: /queue, /system_stats, /object_info
            noisy = (
                path.startswith("/queue")
                or path.startswith("/system_stats")
                or path.startswith("/object_info")
                or path.startswith("/prompt")  # GET prompt
                or path == "/"
            )
            if noisy and method == "GET":
                return
            self.usage.log(event=EVENT_API, detail=kind, **base)
        except Exception:
            pass

    def _script_build_ok(self) -> bool:
        """True only when Nuke loaded the package that is on the hub right now."""
        got = (self.headers.get("X-ComfyNuke-Build") or "").strip()
        root = self._repo_root()
        want = package_version(root)
        if not want:
            return True
        return bool(got) and got == want

    def _nuke_history_poll(self) -> bool:
        """History reads from Pix-Edit. The ComfyUI page uses a browser."""
        ua = self.headers.get("User-Agent") or ""
        if "Python-urllib" in ua or "ComfyNuke" in ua:
            return True
        return bool((self.headers.get("X-ComfyNuke-Build") or "").strip())

    def _queue_server_known(self, server_id: str) -> bool:
        sid = (server_id or "main").strip() or "main"
        if sid == "main":
            return True
        try:
            cfg = load_routes(self._repo_root())
        except Exception:
            return False
        return bool(server_by_id(cfg, sid))

    def _handle_comfy_queue_status(self) -> None:
        if not self._require_artist_ip():
            return
        lane = getattr(self, "lane", None)
        if lane is None:
            self._send_json({"ok": False, "error": "queue unavailable"}, status=404)
            return
        qs = parse_qs(urlparse(self.path).query)
        ticket = str((qs.get("ticket") or [""])[0] or "")
        self._send_json(lane.status(ticket))

    def _handle_comfy_queue_post(self, path_only: str) -> None:
        if not self._require_artist_ip():
            return
        lane = getattr(self, "lane", None)
        if lane is None:
            self._send_json({"ok": False, "error": "queue unavailable"}, status=404)
            return
        data = self._read_json_body()
        if path_only.endswith("/leave"):
            self._send_json(lane.leave(str(data.get("ticket") or "")))
            return
        sid = str(data.get("server_id") or "main").strip() or "main"
        if not self._queue_server_known(sid):
            self._send_json(
                {"ok": False, "error": "unknown ComfyUI server id: %s" % sid},
                status=404,
            )
            return
        self._send_json(
            lane.join(
                sid,
                artist=str(data.get("artist") or ""),
                workflow=str(data.get("workflow") or ""),
            )
        )

    def _proxy_comfy(self, method: str) -> None:
        if not self._require_artist_ip():
            return
        ident = self._identity()
        # /comfyui/foo            -> default upstream
        # /comfyui-r/<server_id>/foo -> named backend
        parsed = urlparse(self.path)
        raw_path = parsed.path
        cfg = load_routes(self._repo_root())
        upstream = default_upstream(cfg, self.comfy_upstream)
        api_key = ""
        path = raw_path
        sid = "main"
        if path == "/comfyui-r" or path.startswith("/comfyui-r/"):
            rest = path[len("/comfyui-r") :].lstrip("/")
            parts = rest.split("/", 1)
            sid = parts[0] if parts and parts[0] else ""
            path = "/" + (parts[1] if len(parts) > 1 else "")
            srv = server_by_id(cfg, sid)
            if not srv:
                self._send_bytes(
                    ("unknown ComfyUI server id: %s\n" % sid).encode("utf-8"),
                    "text/plain; charset=utf-8",
                    status=404,
                )
                return
            upstream = str(srv.get("url") or "").rstrip("/")
            api_key = str(srv.get("api_key") or srv.get("token") or "").strip()
        elif path == "/comfyui":
            path = "/"
        elif path.startswith("/comfyui/"):
            path = path[len("/comfyui") :]
        else:
            self.send_error(404)
            return
        if not path.startswith("/"):
            path = "/" + path
        qs = ("?" + parsed.query) if parsed.query else ""
        target = upstream.rstrip("/") + path + qs

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else None

        if method == "POST" and path.rstrip("/") == "/prompt":
            if not self._script_build_ok():
                # 400, not 409. A loaded Pix-Edit treats 409 as "still waiting
                # on the line" and keeps the old job on screen.
                self._send_bytes(
                    _RELOAD_SCRIPT_BODY.encode("utf-8"),
                    "text/plain; charset=utf-8",
                    status=400,
                )
                return
            stamped = self._enforce_project_code(body, ident)
            if stamped is None:
                return
            body = stamped
            lane = getattr(self, "lane", None)
            if lane is not None:
                ticket = (self.headers.get("X-ComfyNuke-Ticket") or "").strip()
                allowed, why = lane.claim(sid, ticket)
                if not allowed:
                    self._send_json(
                        {
                            "error": why,
                            "queue": "busy",
                            "server_id": sid,
                        },
                        status=409,
                    )
                    return

        if method == "GET":
            hist_id = history_prompt_id(path)
            if hist_id and self._nuke_history_poll():
                package = package_version(self._repo_root())
                req_build = (self.headers.get("X-ComfyNuke-Build") or "").strip()
                if package and not history_is_current(hist_id, req_build, package):
                    body = stale_job_history(hist_id)
                    sys.stderr.write(
                        "[code-server] stopped stale Pix-Edit poll %s\n" % hist_id
                    )
                    self._send_bytes(
                        body, "application/json; charset=utf-8", status=200
                    )
                    return

        headers = {}
        for k in ("Content-Type", "Accept", "User-Agent", "Authorization"):
            if self.headers.get(k):
                headers[k] = self.headers.get(k)
        if api_key and "Authorization" not in headers:
            headers["Authorization"] = "Bearer " + api_key
        t0 = time.time()
        req = urllib.request.Request(target, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                data = resp.read()
                status = getattr(resp, "status", 200) or 200
                ctype = resp.headers.get("Content-Type") or "application/octet-stream"
                self._log_comfy_traffic(
                    method=method,
                    path=path,
                    status=status,
                    t0=t0,
                    body_in=body,
                    body_out=data,
                    ident=ident,
                )
                if (
                    method == "POST"
                    and path.rstrip("/") == "/prompt"
                    and int(status or 0) == 200
                ):
                    try:
                        meta = json.loads(data.decode("utf-8"))
                        remember_accepted_prompt(
                            str(meta.get("prompt_id") or ""),
                            (self.headers.get("X-ComfyNuke-Build") or "").strip(),
                        )
                    except Exception:
                        pass
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as e:
            data = e.read()
            self._log_comfy_traffic(
                method=method,
                path=path,
                status=e.code,
                t0=t0,
                body_in=body,
                body_out=data,
                ident=ident,
            )
            self.send_response(e.code)
            self.send_header(
                "Content-Type", e.headers.get("Content-Type") or "text/plain"
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            hint = ""
            err_s = str(e)
            if "111" in err_s or "Connection refused" in err_s:
                hint = (
                    "\nHi-res/upstream ComfyUI is not listening on that host:port.\n"
                    "On 192.168.91.12 the live API is :8188 (not :8166).\n"
                    "Start ComfyUI there, or change Workflow servers in /admin.\n"
                )
            msg = (
                "ComfyUI proxy error: %s\nupstream=%s\n%s" % (e, target, hint)
            ).encode("utf-8")
            self._log_comfy_traffic(
                method=method,
                path=path,
                status=502,
                t0=t0,
                body_in=body,
                body_out=msg,
                ident=ident,
            )
            self._send_bytes(msg, "text/plain; charset=utf-8", status=502)

    def do_GET(self) -> None:
        path_only = urlparse(self.path).path

        # Admin / operator portal + APIs (no IP gate — login + role protect)
        if (
            path_only.startswith("/admin")
            or path_only.startswith("/operator")
            or path_only in ("/login", "/login/")
        ):
            if self._handle_admin_get(path_only):
                return
            self.send_error(404)
            return

        if path_only == "/comfy-queue/status":
            self._handle_comfy_queue_status()
            return

        if path_only == "/projects/policy":
            if not self._require_artist_ip():
                return
            try:
                self.projects.reload()
                self.access.reload()
            except Exception:
                pass
            qs = parse_qs(urlparse(self.path).query)
            wf = workflow_name(str((qs.get("workflow") or [""])[0] or ""))
            ident = self._identity()
            skip = str(ident.get("skip_project_code") or "") in ("1", "true", "True")
            self._send_json(
                {
                    "ok": True,
                    "workflow": wf,
                    "required": bool(wf) and self.projects.requires(wf) and not skip,
                    "exempt": skip,
                }
            )
            return

        # Live route table for Nuke (IP gated + per-IP workflow filter)
        if path_only in ("/api/comfy-routes", "/comfy-routes.json"):
            if not self._require_artist_ip():
                return
            snap = routes_snapshot(self._repo_root())
            cfg = snap.get("config") or {}
            ip = self._client_ip()
            wfs = []
            for w in cfg.get("workflows") or []:
                fname = str(w.get("file") or "")
                ok, _reason = self.access.workflow_allowed(ip, fname)
                if ok:
                    wfs.append(w)
            cfg = dict(cfg)
            cfg["workflows"] = wfs
            snap["config"] = cfg
            discovered = []
            for name in snap.get("discovered_workflows") or []:
                ok, _ = self.access.workflow_allowed(ip, name)
                if ok:
                    discovered.append(name)
            snap["discovered_workflows"] = discovered
            ident = self._identity()
            snap["workflow_mode"] = ident.get("workflow_mode") or "all"
            snap["allowed_workflows"] = ident.get("allowed_workflows") or []
            host = self.headers.get("Host") or "192.168.91.13:8600"
            scheme = "http"
            base = "%s://%s" % (scheme, host)
            clients = []
            for s in cfg.get("servers") or []:
                sid = str(s.get("id") or "")
                clients.append(
                    {
                        "id": sid,
                        "name": s.get("name") or sid,
                        "upstream": s.get("url"),
                        "proxy": "%s/comfyui-r/%s" % (base, sid)
                        if sid
                        else "%s/comfyui" % base,
                    }
                )
            snap["client_servers"] = clients
            snap["default_proxy"] = "%s/comfyui" % base
            self._send_json(snap)
            return

        # ComfyUI reverse proxy (IP gated) — /comfyui and /comfyui-r/<id>
        if (
            path_only == "/comfyui"
            or path_only.startswith("/comfyui/")
            or path_only == "/comfyui-r"
            or path_only.startswith("/comfyui-r/")
        ):
            self._proxy_comfy("GET")
            return

        # Public health always allowed (no secrets)
        if path_only in ("/", "/index.html", "/health"):
            try:
                self.access.reload()
            except Exception:
                pass
            try:
                manifest = build_manifest(Path(self.directory).resolve())  # type: ignore[attr-defined]
                ver = manifest.get("version", "?")
                label = manifest.get("label", ver)
            except Exception:
                ver, label = "?", "?"
            acl_on = self.access.is_acl_enabled()
            body = (
                "ComfyNuke code server OK\n"
                "version: %s\n"
                "label: %s\n"
                "access_control: %s\n"
                "admin: GET /admin  |  operator: GET /operator\n"
                "ComfyUI (gated): /comfyui  → 127.0.0.1:8188\n"
                "Bootstrap: GET /nuke/remote_bootstrap.py\n"
                "Access check: GET /access/check\n"
                "Manifest: GET /manifest.json\n"
                "Version:  GET /version\n"
            ) % (ver, label, "ON" if acl_on else "OFF")
            self._send_bytes(body.encode("utf-8"), "text/plain; charset=utf-8")
            return

        # Live ACL probe (always answers — used by Nuke / diagnostics)
        if path_only in ("/access/check", "/access/status"):
            try:
                self.access.reload()
            except Exception:
                pass
            ip = self._client_ip()
            ok, reason = self.access.client_allowed(ip)
            ident = self.access.lookup_machine(ip)
            self._send_json(
                {
                    "allowed": ok,
                    "ip": ip,
                    "reason": reason,
                    "acl_enabled": self.access.is_acl_enabled(),
                    "comfy_proxy": "/comfyui",
                    "workflow_mode": ident.get("workflow_mode") or "all",
                    "allowed_workflows": ident.get("allowed_workflows") or [],
                },
                status=200 if ok else 403,
            )
            return

        # Artist code/workflow endpoints — IP gate when ACL enabled
        if not self._require_artist_ip():
            return

        if path_only in ("/version", "/version.txt"):
            try:
                manifest = build_manifest(Path(self.directory).resolve())  # type: ignore[attr-defined]
                body = ("%s\n" % manifest["version"]).encode("utf-8")
            except Exception as e:
                body = ("error: %s\n" % e).encode("utf-8")
                self._send_bytes(body, "text/plain; charset=utf-8", status=500)
                return
            self._send_bytes(body, "text/plain; charset=utf-8")
            return

        if path_only in ("/manifest.json", "/manifest"):
            try:
                manifest = build_manifest(Path(self.directory).resolve())  # type: ignore[attr-defined]
                ip = self._client_ip()
                files = []
                for f in manifest.get("files") or []:
                    rel = str(f.get("path") or "")
                    if rel.endswith(".json") and "/" not in rel and rel not in (
                        "studio_config.json",
                        "studio_config.example.json",
                        "workflow_routes.json",
                    ):
                        ok, _ = self.access.workflow_allowed(ip, rel)
                        if not ok:
                            continue
                    files.append(f)
                manifest["files"] = files
                body = json.dumps(manifest, indent=2).encode("utf-8")
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode("utf-8")
                self._send_bytes(body, "application/json; charset=utf-8", status=500)
                return
            self._send_bytes(body, "application/json; charset=utf-8")
            return

        # Block workflow JSON this IP is not allowed to use
        rel_req = path_only.lstrip("/")
        if rel_req.endswith(".json") and "/" not in rel_req and rel_req not in (
            "studio_config.json",
            "studio_config.example.json",
            "workflow_routes.json",
        ):
            ok_wf, why = self.access.workflow_allowed(self._client_ip(), rel_req)
            if not ok_wf:
                self._send_bytes(
                    ("workflow not allowed for this IP: %s (%s)\n" % (rel_req, why)).encode(
                        "utf-8"
                    ),
                    "text/plain; charset=utf-8",
                    status=403,
                )
                return

        translated = self.translate_path(self.path)
        if translated.endswith(".forbidden") or not os.path.isfile(translated):
            self.send_error(403 if translated.endswith(".forbidden") else 404)
            return
        # Usage: bootstrap / script pulls
        try:
            rel = path_only.lstrip("/")
            if rel.endswith("remote_bootstrap.py") or rel in (
                "nuke/ComfyEdit.py",
                "client/comfy_client.py",
            ) or rel.endswith(".json") and "Edit_Image" in rel:
                ident = self._identity()
                self.usage.log(
                    event=EVENT_BOOTSTRAP if rel.endswith("remote_bootstrap.py") else EVENT_API,
                    ip=ident.get("ip") or self._client_ip(),
                    machine_id=ident.get("id") or "",
                    label=ident.get("label") or "",
                    group=ident.get("group") or "",
                    method="GET",
                    path=path_only,
                    status=200,
                    detail=rel,
                )
        except Exception:
            pass
        return SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self) -> None:
        path_only = urlparse(self.path).path
        if path_only.startswith("/admin/api/"):
            if self._handle_admin_post(path_only):
                return
            self.send_error(404)
            return
        if path_only in ("/comfy-queue/join", "/comfy-queue/leave"):
            self._handle_comfy_queue_post(path_only)
            return
        if path_only == "/projects/validate":
            if not self._require_artist_ip():
                return
            try:
                self.projects.reload()
                self.access.reload()
            except Exception:
                pass
            data = self._read_json_body()
            wf = workflow_name(str(data.get("workflow") or ""))
            ident = self._identity()
            skip = str(ident.get("skip_project_code") or "") in ("1", "true", "True")
            ok, canonical, err = self.projects.check(
                wf, str(data.get("code") or ""), skip
            )
            if not ok:
                self._send_json(
                    {"ok": False, "error": err, "workflow": wf},
                    status=403,
                )
                return
            self._send_json(
                {
                    "ok": True,
                    "workflow": wf,
                    "code": canonical,
                    "required": self.projects.requires(wf) and not skip,
                    "exempt": skip,
                }
            )
            return
        if (
            path_only == "/comfyui"
            or path_only.startswith("/comfyui/")
            or path_only == "/comfyui-r"
            or path_only.startswith("/comfyui-r/")
        ):
            self._proxy_comfy("POST")
            return
        self.send_error(405, "POST not allowed on code paths")

    def do_PUT(self) -> None:
        path_only = urlparse(self.path).path
        if (
            path_only == "/comfyui"
            or path_only.startswith("/comfyui/")
            or path_only == "/comfyui-r"
            or path_only.startswith("/comfyui-r/")
        ):
            self._proxy_comfy("PUT")
            return
        self.send_error(405, "PUT not allowed")

    def do_DELETE(self) -> None:
        path_only = urlparse(self.path).path
        if (
            path_only == "/comfyui"
            or path_only.startswith("/comfyui/")
            or path_only == "/comfyui-r"
            or path_only.startswith("/comfyui-r/")
        ):
            self._proxy_comfy("DELETE")
            return
        self.send_error(405, "DELETE not allowed")


def _parse_ports(primary: int, extra: str) -> List[int]:
    """Primary port + optional comma list from --extra-ports or env (empty = primary only)."""
    ports: List[int] = [int(primary)]
    raw = (extra or "").strip()
    if not raw:
        raw = (os.environ.get("COMFYNUKE_CODE_EXTRA_PORTS") or "").strip()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            p = int(part)
        except ValueError:
            continue
        if p not in ports and 1 <= p <= 65535:
            ports.append(p)
    return ports


def _make_busy_probe(root: Path, default_upstream: str):
    """True when that ComfyUI already has a running or pending job."""

    def probe(server_id: str) -> bool:
        sid = (server_id or "main").strip() or "main"
        if sid == "main":
            base = (default_upstream or "").rstrip("/")
        else:
            cfg = load_routes(root)
            srv = server_by_id(cfg, sid)
            if not srv:
                return True
            base = str(srv.get("url") or "").rstrip("/")
        if not base:
            return True
        try:
            req = urllib.request.Request(base + "/queue", method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
        except Exception:
            return True
        if not isinstance(data, dict):
            return True
        running = data.get("queue_running") or []
        pending = data.get("queue_pending") or []
        return bool(running or pending)

    return probe


def main() -> int:
    parser = argparse.ArgumentParser(description="ComfyNuke code HTTP server + access control")
    parser.add_argument("--root", default="", help="ComfyNuke repo root")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address")
    parser.add_argument(
        "--port",
        type=int,
        default=8600,
        help="Listen port (default 8600 only)",
    )
    parser.add_argument(
        "--extra-ports",
        default="",
        help="Optional extra ports (comma-separated). Default: none — only --port.",
    )
    parser.add_argument(
        "--comfy-upstream",
        default=os.environ.get("COMFYNUKE_COMFY_UPSTREAM") or "http://127.0.0.1:8188",
        help="ComfyUI base URL for /comfyui proxy (default http://127.0.0.1:8188)",
    )
    args = parser.parse_args()

    if args.root:
        root = Path(args.root).resolve()
    else:
        root = Path(__file__).resolve().parent.parent

    if not (root / "nuke" / "ComfyEdit.py").is_file():
        print(
            "ERROR: not a ComfyNuke root (missing nuke/ComfyEdit.py): %s" % root,
            file=sys.stderr,
        )
        return 1

    (root / ".forbidden").write_text("forbidden\n", encoding="utf-8")

    acl_path = root / "server" / "access_control.json"
    # First-run only: set COMFYNUKE_ADMIN_PASSWORD before first start (hashed on disk).
    # Live secrets live in access_control.json (gitignored).
    bootstrap_pw = os.environ.get("COMFYNUKE_ADMIN_PASSWORD")
    access = AccessControl(
        acl_path,
        bootstrap_user=os.environ.get("COMFYNUKE_ADMIN_USER") or "Krish",
        bootstrap_password=bootstrap_pw,  # None → keep existing file / generate random once
    )
    admin_html = root / "server" / "admin_ui.html"

    try:
        manifest = build_manifest(root)
        pkg_ver = "%s (%s)" % (manifest["version"], manifest.get("label"))
    except Exception as e:
        pkg_ver = "(could not build: %s)" % e

    usage_path = root / "server" / "usage_logs.jsonl"
    usage = UsageLog(usage_path, repo_root=root)

    # Bind access + comfy onto handler class (shared by threads)
    ComfyNukeHandler.access = access
    ComfyNukeHandler.usage = usage
    ComfyNukeHandler.projects = ProjectCodes(root / "server" / "project_codes.json")
    ComfyNukeHandler.comfy_upstream = args.comfy_upstream.rstrip("/")
    ComfyNukeHandler.admin_html_path = admin_html
    ComfyNukeHandler.lane = ComfyLane(
        _make_busy_probe(root, ComfyNukeHandler.comfy_upstream)
    )

    handler = partial(ComfyNukeHandler, directory=str(root))
    ports = _parse_ports(args.port, args.extra_ports)
    servers: List[ThreadingHTTPServer] = []
    threads: List[threading.Thread] = []

    for port in ports:
        try:
            httpd = ThreadingHTTPServer((args.host, port), handler)
        except OSError as e:
            print(
                "ERROR: cannot bind %s:%s — %s" % (args.host, port, e),
                file=sys.stderr,
            )
            if port == args.port:
                return 1
            print("  (skipping extra port %s)" % port, file=sys.stderr)
            continue
        servers.append(httpd)
        t = threading.Thread(
            target=httpd.serve_forever,
            name="code-http-%s" % port,
            daemon=True,
        )
        t.start()
        threads.append(t)

    if not servers:
        print("ERROR: no ports bound", file=sys.stderr)
        return 1

    host_show = args.host if args.host != "0.0.0.0" else "127.0.0.1"
    primary = ports[0]
    print("=" * 60)
    print("ComfyNuke code server")
    print("  root:     %s" % root)
    print("  package:  %s" % pkg_ver)
    print("  bind:     %s" % ", ".join("http://%s:%s/" % (args.host, p) for p in ports))
    print("  health:   http://%s:%s/health" % (host_show, primary))
    print("  admin UI:    http://%s:%s/admin" % (host_show, primary))
    print("  operator UI: http://%s:%s/operator" % (host_show, primary))
    print("  ACL file: %s" % acl_path)
    print("  usage log:%s" % usage_path)
    print("  ACL on:   %s" % access.is_acl_enabled())
    print("  comfy proxy → %s  (path /comfyui/...)" % args.comfy_upstream)
    print("  artist bootstrap (port %s only):" % primary)
    print(
        "    exec(__import__('urllib.request').request.urlopen("
        "'http://<SERVER_IP>:%s/nuke/remote_bootstrap.py', timeout=60)"
        ".read().decode('utf-8'))" % primary
    )
    print("=" * 60)
    try:
        # Keep main thread alive; workers run serve_forever
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nstopped")
        for s in servers:
            try:
                s.shutdown()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
