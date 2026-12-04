#!/usr/bin/env python3
"""Release check for ComfyNuke. Run from the repo root before artists reload.

  python3 tools/check_workflows.py          # files and lists only
  python3 tools/check_workflows.py --live   # also asks each routed ComfyUI
                                            # (through the :8600 proxy) whether
                                            # it has every node the graph uses

Exit 0 means every check passed. Exit 1 prints what to fix.
This script is not in SYNC_FILES, so it does not change the package version.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _tuple(path: str, name: str) -> list:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", "") == name for t in node.targets
        ):
            value = node.value.args[0] if isinstance(node.value, ast.Call) else node.value
            return [e.value for e in value.elts]
    raise SystemExit("cannot find %s in %s" % (name, path))


def _object_info(hub: str, server_id: str):
    url = "%s/comfyui-r/%s/object_info" % (hub.rstrip("/"), server_id)
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # server down or proxy refused
        return e


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="check custom nodes on each routed server")
    ap.add_argument("--hub", default="http://127.0.0.1:8600")
    args = ap.parse_args()

    errors: list = []
    server_sync = _tuple("server/serve_code.py", "SYNC_FILES")
    boot_sync = _tuple("nuke/remote_bootstrap.py", "_SYNC_FILES")
    always = set(_tuple("nuke/remote_bootstrap.py", "_ALWAYS_REFRESH"))
    known = set(_tuple("server/workflow_routes.py", "KNOWN_WORKFLOWS"))
    routes = json.loads((ROOT / "workflow_routes.json").read_text(encoding="utf-8"))
    server_ids = {s["id"] for s in routes.get("servers") or []}
    routed = {w["file"]: w["server_id"] for w in routes.get("workflows") or []}

    drift = sorted(set(server_sync) ^ set(boot_sync))
    if drift:
        errors.append("serve_code.SYNC_FILES and remote_bootstrap._SYNC_FILES differ: %s" % drift)

    graphs = []
    for rel in server_sync:
        if not rel.startswith("Workflows/"):
            continue
        name = rel.rsplit("/", 1)[-1]
        path = ROOT / rel
        if not path.is_file():
            errors.append("missing on disk: %s" % rel)
            continue
        try:
            wf = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            errors.append("bad JSON %s: %s" % (rel, e))
            continue
        if not wf or not all(isinstance(v, dict) and "class_type" in v for v in wf.values()):
            errors.append("not API format (use Export (API) in ComfyUI): %s" % rel)
            continue
        if rel not in always:
            errors.append("not in remote_bootstrap._ALWAYS_REFRESH: %s" % rel)
        if name not in known:
            errors.append("not in workflow_routes.KNOWN_WORKFLOWS: %s" % name)
        sid = routed.get(name)
        if not sid:
            errors.append("no route in workflow_routes.json (would fall to 'main'): %s" % name)
        elif sid not in server_ids:
            errors.append("route points at unknown server id %r: %s" % (sid, name))
        graphs.append((name, wf, sid or "main"))

    if args.live:
        cache: dict = {}
        for name, wf, sid in graphs:
            if sid not in cache:
                cache[sid] = _object_info(args.hub, sid)
            info = cache[sid]
            if isinstance(info, Exception):
                errors.append("%s → %s: server not reachable (%s)" % (name, sid, info))
                continue
            missing = sorted({v["class_type"] for v in wf.values()} - set(info))
            if missing:
                errors.append("%s → %s: missing custom nodes %s" % (name, sid, missing))
            else:
                print("live OK  %-40s %s" % (name, sid))

    if errors:
        print("FAILED")
        for e in errors:
            print("  - " + e)
        return 1
    print("OK: sync lists, routes, and workflow files agree" + (" (live nodes checked)" if args.live else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
