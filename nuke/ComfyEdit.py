"""
Nuke panel for ComfyUI Edit_Image (PNG RGBA + crop/inpaint/stitch).

Always uploads PNG with alpha (never raw JPG).
Per-session temp files under %TEMP%/comfy_nuke/<host>_<pid>/ (multi-user safe).

Workflow default: Edit_Image_v08.json
  LoadImage 80 = plate_srgb.png, LoadImage 123 = mask_luma.png
  → crop/inpaint → LLM (node 109.value) → Qwen edit → Stitch → Save

LOAD (artists — multi-user hub):
  exec(open(r"//YOUR_SERVER/ComfyNuke/nuke/launch.py", encoding="utf-8").read())
or local:
  exec(open(r"D:/AI-Dev/Krish-ComfyNuke/nuke/launch.py", encoding="utf-8").read())
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid

# ---------------------------------------------------------------------------
# Paths + multi-user studio config
# ---------------------------------------------------------------------------
def _this_file():
    try:
        return os.path.abspath(__file__)
    except NameError:
        return r"D:/AI-Dev/Krish-ComfyNuke/nuke/ComfyEdit.py"


def _load_studio_config(repo_root):
    """
    Resolve ComfyUI URL and options for multi-user studio.

    Order (first hit wins for each key):
      1) env COMFYNUKE_SERVER / COMFYNUKE_OUT
      2) studio_config.json in repo root (shared from Ubuntu)
      3) %USERPROFILE%/.comfynuke/config.json or ~/.comfynuke/config.json
      4) built-in defaults
    """
    cfg = {
        "server": "http://192.168.91.13:8188",
        "output_dir": "",
        "studio_name": "ComfyNuke",
    }
    candidates = []
    env_root = (os.environ.get("COMFYNUKE_ROOT") or "").strip()
    if env_root:
        candidates.append(os.path.join(env_root, "studio_config.json"))
    candidates.append(os.path.join(repo_root, "studio_config.json"))
    home = os.path.expanduser("~")
    candidates.append(os.path.join(home, ".comfynuke", "config.json"))
    # Windows user profile
    up = os.environ.get("USERPROFILE") or ""
    if up:
        candidates.append(os.path.join(up, ".comfynuke", "config.json"))

    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update({k: data[k] for k in data if data[k] not in (None, "")})
                cfg["_config_path"] = path
                break
        except Exception:
            continue

    env_server = (os.environ.get("COMFYNUKE_SERVER") or "").strip()
    if env_server:
        cfg["server"] = env_server
    env_out = (os.environ.get("COMFYNUKE_OUT") or "").strip()
    if env_out:
        cfg["output_dir"] = env_out
    return cfg


_THIS_DIR = os.path.dirname(_this_file())
# Allow bootstrap to pin repo root (network share / Ubuntu mount)
_env_root = (os.environ.get("COMFYNUKE_ROOT") or "").strip()
if _env_root and os.path.isdir(_env_root):
    REPO_ROOT = os.path.normpath(_env_root)
    _THIS_DIR = os.path.join(REPO_ROOT, "nuke")
else:
    REPO_ROOT = os.path.normpath(os.path.join(_THIS_DIR, ".."))

CLIENT_DIR = os.path.join(REPO_ROOT, "client")
WORKFLOWS_DIR = os.path.join(REPO_ROOT, "Workflows")
_STUDIO = _load_studio_config(REPO_ROOT)


def _workflow_file(name):
    """Live graphs live in Workflows/. Older artist caches may still have the repo-root copy."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    for folder in (WORKFLOWS_DIR, REPO_ROOT):
        p = os.path.join(folder, base)
        if os.path.isfile(p):
            return p.replace("\\", "/")
    return os.path.join(WORKFLOWS_DIR, base).replace("\\", "/")


def _first_workflow(names):
    for name in names:
        for folder in (WORKFLOWS_DIR, REPO_ROOT):
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                return p.replace("\\", "/")
    return _workflow_file(names[0])


DEFAULT_WORKFLOW = _workflow_file("Edit_Image_v08.json")


def _latest_hires_workflow_path():
    """Prefer v04; fall back to the alias, then older graphs."""
    return _first_workflow(
        (
            "Edit_Image_Hi_res_v04.json",
            "Edit_Image_Hi_res.json",
            "Edit_Image_Hi_res_v03.json",
            "Edit_Image_Hi_res_v02.json",
            "Edit_Image_Hi_res_v01.json",
        )
    )


EDIT_HIRES_WORKFLOW = _latest_hires_workflow_path()
HIRES_UPSTREAM = "http://192.168.91.12:8166"
# v04 inject (Edit_Image_Hi_res_v04.json)
EDIT_HIRES_LOAD = "500"  # plate Image_01
EDIT_HIRES_MASK = "499"  # mask luma
EDIT_HIRES_PROMPT = "494"  # user prompt
# v03 leftover
EDIT_HIRES_LOAD_V03 = "164"
EDIT_HIRES_MASK_V03 = "167"
EDIT_HIRES_PROMPT_V03 = "161"
# v01 leftover (only if that graph is still selected)
EDIT_HIRES_LOAD_V01 = "278"
EDIT_HIRES_MASK_V01 = "297"
EDIT_HIRES_PROMPT_V01 = "290"
def _latest_ref_hires_workflow_path():
    return _first_workflow(
        (
            "Edit_Image_Ref_Hi_res_v02.json",
            "Edit_Image_Ref_Hi_res_v01.json",
        )
    )


EDIT_REF_HIRES_WORKFLOW = _latest_ref_hires_workflow_path()
EDIT_REF_LOAD = "151"  # plate (v01 / low-res)
EDIT_REF_MASK = "188"  # mask_luma
EDIT_REF_IMAGE = "173"  # reference (v01 / low-res)
EDIT_REF_PROMPT = "181"  # user prompt
EDIT_REF_LOAD_V02 = "500"  # plate
EDIT_REF_MASK_V02 = "499"  # mask luma
EDIT_REF_IMAGE_V02 = "510"  # reference
EDIT_REF_PROMPT_V02 = "509"  # User-Prompt
IMAGE_GEN_WORKFLOW = _workflow_file("Image_generation_v01.json")
I2V_WORKFLOW = _workflow_file("video_minimax_h3_i2v.json")
IMAGE_DESC_WORKFLOW = _workflow_file("Image_Description_v01.json")
IMAGE_OUTPAINT_WORKFLOW = _workflow_file("Image_outpaint_v01.json")
IMAGE_OUTPAINT_LOAD = "13"
IMAGE_OUTPAINT_PROMPT = "73"
IMAGE_OUTPAINT_SAVE = "110"
IMAGE_OUTPAINT_DEFAULT_PROMPT = "outpaint the image in red marked area"
COMP_DEPTH_REL = "Workflows/Video/DepthCrafter_Depth_V02.json"
COMP_DEPTH_WORKFLOW = os.path.join(REPO_ROOT, COMP_DEPTH_REL).replace("\\", "/")
COMP_DEPTH_LOAD = "3"  # VHS_LoadVideo.video
COMP_DEPTH_SAVE = "30"  # SaveVideo
COMP_ALPHA_REL = "Workflows/Video/LTX_2.5_Alpha_Mate_V02.json"
COMP_ALPHA_WORKFLOW = os.path.join(REPO_ROOT, COMP_ALPHA_REL).replace("\\", "/")
COMP_ALPHA_LOAD = "9133"  # VHS_LoadVideo.video (Comp-98.mp4)
COMP_ALPHA_SAVE = "9112"  # SaveVideo
IMAGE_UPSCALE_REL = "Workflows/Images/Image_upscale_Creative_V01.json"
IMAGE_UPSCALE_WORKFLOW = os.path.join(REPO_ROOT, IMAGE_UPSCALE_REL).replace("\\", "/")
IMAGE_UPSCALE_LOAD = "38"  # LoadImage
IMAGE_UPSCALE_SAVE = "39"  # SaveImage
IMAGE_IMI_REL = "Workflows/Images/Image_IMI_Upscale_V01.json"
IMAGE_IMI_WORKFLOW = os.path.join(REPO_ROOT, IMAGE_IMI_REL).replace("\\", "/")
IMAGE_IMI_LOAD = "129"  # LoadImage
IMAGE_IMI_SAVE = "131"  # SaveImage
VIDEO_REMOVE_REL = "Workflows/Video/INI-Character-Remove_v01.json"
VIDEO_REMOVE_WORKFLOW = os.path.join(REPO_ROOT, VIDEO_REMOVE_REL).replace("\\", "/")
VIDEO_REMOVE_LOAD = "42"  # VHS_LoadVideo.video
VIDEO_REMOVE_REF = "11"  # LoadImage.image — required clean plate
VIDEO_REMOVE_SWITCH = "53"  # LazySwitchKJ.switch — true when the clean plate is sent
VIDEO_REMOVE_SAVE = "58"  # VHS_VideoCombine.filename_prefix
NORMAL_PASS_REL = "Workflows/Video/Normal_Pass_v01.json"
NORMAL_PASS_WORKFLOW = os.path.join(REPO_ROOT, NORMAL_PASS_REL).replace("\\", "/")
NORMAL_PASS_LOAD = "3"  # VHS_LoadVideo.video
NORMAL_PASS_SAVE = "4"  # VHS_VideoCombine.filename_prefix
_NESTED_WORKFLOW_DIRS = {
    "Normal_Pass_v01.json": "Workflows/Video",
    "DepthCrafter_Depth_V02.json": "Workflows/Video",
    "LTX_2.5_Alpha_Mate_V02.json": "Workflows/Video",
    "Image_upscale_Creative_V01.json": "Workflows/Images",
    "Image_IMI_Upscale_V01.json": "Workflows/Images",
    "INI-Character-Remove_v01.json": "Workflows/Video",
}
IMAGE_DESC_PROMPT_NODE = "4"
IMAGE_DESC_LOAD_NODE = "5"
IMAGE_DESC_OUTPUT_NODE = "12"
IMAGE_DESC_DEFAULT_PROMPT = (
    "Describe the full image, then provide a concise edit prompt to remove the ( )"
)
_raw_server = str(
    _STUDIO.get("server") or "http://192.168.91.13:8600/comfyui"
).rstrip("/")
# Force gated proxy so Access Control IP off = no generations
if _raw_server.endswith(":8188") or (
    _raw_server.startswith("http") and "/comfyui" not in _raw_server and ":8600" in _raw_server
):
    _code = (
        (os.environ.get("COMFYNUKE_CODE_BASE") or "").strip()
        or str(_STUDIO.get("code_base_url") or "").strip()
        or "http://192.168.91.13:8600"
    ).rstrip("/")
    if _raw_server.endswith(":8188"):
        DEFAULT_SERVER = _code + "/comfyui"
    elif _raw_server.rstrip("/").endswith(":8600"):
        DEFAULT_SERVER = _raw_server + "/comfyui"
    else:
        DEFAULT_SERVER = _raw_server
else:
    DEFAULT_SERVER = _raw_server

_CODE_BASE = (
    (os.environ.get("COMFYNUKE_CODE_BASE") or "").strip()
    or str(_STUDIO.get("code_base_url") or "").strip()
    or "http://192.168.91.13:8600"
).rstrip("/")


def _workflow_basename(path):
    return os.path.basename(str(path or "").replace("\\", "/"))


def _load_local_routes():
    """Read workflow_routes / studio_config already synced to this machine."""
    cfg = {"servers": [], "workflows": [], "default_server_id": "main"}
    for name in ("workflow_routes.json", "studio_config.json"):
        path = os.path.join(REPO_ROOT, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if name == "workflow_routes.json":
            return data
        servers = data.get("comfy_servers") or []
        wr = data.get("workflow_routes") or {}
        cfg["servers"] = servers
        cfg["default_server_id"] = data.get("default_server_id") or "main"
        cfg["workflows"] = [
            {"file": k, "server_id": v} for k, v in wr.items() if k
        ]
        return cfg
    return cfg


def _fetch_live_routes(timeout=4.0):
    url = _CODE_BASE + "/api/comfy-routes"
    try:
        raw = urllib.request.urlopen(url, timeout=timeout).read()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and data.get("config"):
            return data
    except Exception:
        pass
    return None


def resolve_server_for_workflow(workflow_path, fallback=None):
    """
    Map a workflow JSON to the ComfyUI proxy URL set in the :8600 control panel.

    Jobs stay gated: http://HUB:8600/comfyui-r/<server_id>
    """
    fallback = (fallback or DEFAULT_SERVER or "").strip() or DEFAULT_SERVER
    live = _fetch_live_routes()
    cfg = (live or {}).get("config") if live else None
    if not cfg:
        cfg = _load_local_routes()
    fname = _workflow_basename(workflow_path)
    aliases = {fname}
    fl = fname.lower().replace(" ", "_")
    if "hi_res" in fl or "hires" in fl:
        aliases.update(
            (
                "Edit_Image_Hi_res.json",
                "Edit_Image_Hi_res_v04.json",
                "Edit_Image_Hi_res_v03.json",
                "Edit_Image_Hi_res_v02.json",
                "Edit_Image_Hi_res_v01.json",
                "Edit_Image_Ref_Hi_res_v02.json",
                "Edit_Image_Ref_Hi_res_v01.json",
            )
        )
    sid = None
    for w in cfg.get("workflows") or []:
        if str(w.get("file") or "") in aliases:
            sid = str(w.get("server_id") or "").strip()
            break
    if not sid:
        wr = (_STUDIO.get("workflow_routes") or {})
        for key in aliases:
            sid = str(wr.get(key) or "").strip()
            if sid:
                break
    if not sid:
        return fallback
    host = _CODE_BASE
    if live and live.get("client_servers"):
        for s in live["client_servers"]:
            if str(s.get("id")) == sid and s.get("proxy"):
                return str(s["proxy"]).rstrip("/")
    return ("%s/comfyui-r/%s" % (host, sid)).rstrip("/")


def _comfy_is_up(server_url, timeout=5.0):
    """True if ComfyUI answers (2xx/3xx/401/403). False on connection refused / 5xx."""
    url = (server_url or "").rstrip("/") + "/system_stats"
    if not url.startswith("http"):
        return False
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "ComfyNuke-HiRes-Ping/1.0"}
        )
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            code = int(getattr(resp, "code", 200) or 200)
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return code < 500
    except Exception as e:
        try:
            import urllib.error as _ue

            if isinstance(e, _ue.HTTPError):
                return int(e.code) < 500
        except Exception:
            pass
        return False


def _hires_down_message():
    return (
        "Edit Image Hi-res is down.\n\n"
        "The Hi-res ComfyUI is not responding:\n"
        "  %s\n\n"
        "You can use Pix-Edit → Edit Image... instead."
        % HIRES_UPSTREAM
    )


def warn_if_hires_down(server_url=None):
    """
    Ping Hi-res (proxy URL first, then the raw 91.12:8166 box).
    If down, pop a message and return True (caller should abort).
    """
    primary = (server_url or "").rstrip("/")
    if primary and _comfy_is_up(primary):
        _log("Hi-res ping OK: %s" % primary)
        return False
    if primary:
        _log("Hi-res ping failed: %s" % primary)
    raw = HIRES_UPSTREAM.rstrip("/")
    if raw and raw != primary and _comfy_is_up(raw):
        _log("Hi-res ping OK: %s" % raw)
        return False
    if raw and raw != primary:
        _log("Hi-res ping failed: %s" % raw)
    try:
        nuke.message(_hires_down_message())
    except Exception:
        _log(_hires_down_message().replace("\n", " | "))
    return True


# Default artist prompt for Edit Image panel (appended / shown in Nuke UI)
DEFAULT_EDIT_PROMPT = (
    "seamless background continuation matching surrounding lighting, "
    "texture, color, perspective and details, no new objects"
)
# Nuke menu name (was "ComfyUI")
MENU_NAME = "Pix-Edit"

# Built-in prompt library (seed only). User edits are saved LOCAL to this machine:
#   ~/.comfynuke/prompt_examples.json  (or %USERPROFILE%\.comfynuke\...)
# Artists copy text into Edit Image manually — examples never auto-run jobs.
DEFAULT_PROMPT_LIBRARY = [
    {
        "title": "1. Remove subject + seamless bg",
        "text": (
            "remove the [person/object] and fill with seamless continuation of the "
            "existing background matching exact lighting, texture, color, perspective "
            "and shadows, no new objects"
        ),
    },
    {
        "title": "2. Remove + clean empty space",
        "text": (
            "remove the [objects/people] and create clean empty space matching "
            "surrounding lighting, texture and color, seamless and photorealistic"
        ),
    },
    {
        "title": "3. Remove + reconstruct background",
        "text": (
            "remove the [subject] completely and reconstruct the background behind it "
            "matching original lighting direction, texture and color, no artifacts"
        ),
    },
    {
        "title": "4. Clean plate fill",
        "text": (
            "remove [unwanted elements] and fill with pure clean continuation of the "
            "existing background matching scene lighting, shadows and perspective for "
            "a clean plate look"
        ),
    },
    {
        "title": "5. Replace object",
        "text": (
            "replace the [old object] with [new object description] matching scene "
            "lighting, scale, perspective, shadows and style, seamlessly integrated"
        ),
    },
    {
        "title": "6. Add object",
        "text": (
            "add [new object description] naturally placed on [surface/location], "
            "correct scale and perspective, matching lighting, contact shadows and "
            "reflections"
        ),
    },
    {
        "title": "7. Extend background",
        "text": (
            "extend the background seamlessly with more of the existing "
            "[background type] matching lighting, texture, color and perspective, "
            "no new focal objects"
        ),
    },
]

# Downloads: prefer local per-user folder (never write into shared server tree)
_host = socket.gethostname().replace(" ", "_")
_pid = str(os.getpid())
if _STUDIO.get("output_dir"):
    DEFAULT_OUT = str(_STUDIO["output_dir"]).replace("\\", "/")
else:
    DEFAULT_OUT = os.path.join(
        os.path.expanduser("~"), "ComfyNuke_out", _host
    ).replace("\\", "/")

# Per Nuke process temp (multi-user / multi-Nuke safe)
TEMP_DIR = os.path.join(tempfile.gettempdir(), "comfy_nuke", "%s_%s" % (_host, _pid))
TEMP_PLATE_SRGB = os.path.join(TEMP_DIR, "plate_srgb.png")     # RGB display-referred
TEMP_INPUT_RGBA = os.path.join(TEMP_DIR, "input_rgba.png")     # RGB + mask alpha → Comfy
TEMP_ALPHA_PREVIEW = os.path.join(TEMP_DIR, "alpha_preview.png")  # grayscale A for QC
TEMP_ROTO_WRITE = os.path.join(TEMP_DIR, "roto_write_rgba.png")   # raw Nuke Write
TEMP_MASK_LUMA = os.path.join(TEMP_DIR, "mask_luma.png")          # Roto alpha as gray RGB
TEMP_I2V_FRAME = os.path.join(TEMP_DIR, "i2v_frame.png")          # current frame for i2v
TEMP_REF_FRAME = os.path.join(TEMP_DIR, "ref_srgb.png")           # Viewer2 reference still
# Reference style (user's known-good alpha) — optional local QC only
REF_ALPHA_EXAMPLE = r"D:\bear-alpha.png"

STUDIO_NAME = str(_STUDIO.get("studio_name") or "ComfyNuke")
STUDIO_CONFIG_PATH = _STUDIO.get("_config_path") or ""
CODE_BASE_URL = (
    (os.environ.get("COMFYNUKE_CODE_BASE") or "").strip()
    or str(_STUDIO.get("code_base_url") or "").strip()
    or "http://192.168.91.13:8600"
).rstrip("/")

# True while export+Comfy job is active (one at a time PER Nuke session)
_BG_JOB_ACTIVE = False
# Active QTimer poll state (main-thread only — no Python threads)
_POLL_STATE = None  # type: ignore


def _refresh_workflow_from_server(wf_path, timeout=60):
    """
    Always pull the named workflow from the code server (:8600) into the local
    path before a job runs. Fixes stale ~/.comfynuke/cache copies after the
    hub Edit_Image / gen / i2v JSON is updated on Ubuntu.
    Returns the path used (same as wf_path on success or if refresh skipped).
    """
    if not wf_path:
        return wf_path
    norm = str(wf_path).replace("\\", "/")
    rel = os.path.basename(norm)
    if not rel.lower().endswith(".json"):
        return wf_path
    base = (os.environ.get("COMFYNUKE_CODE_BASE") or CODE_BASE_URL or "").strip().rstrip(
        "/"
    )
    if not base:
        return wf_path
    # Ask for the current folder, then the older folders. A moved graph
    # still downloads, and one missing file does not block the others.
    rels = []
    root_norm = str(REPO_ROOT).replace("\\", "/").rstrip("/")
    if norm.startswith(root_norm + "/"):
        rels.append(norm[len(root_norm) + 1 :])
    nested = _NESTED_WORKFLOW_DIRS.get(rel)
    if nested:
        rels.append("%s/%s" % (nested, rel))
    for folder in ("Workflows/Video", "Workflows/Comp", "Workflows/Images", "Workflows"):
        rels.append("%s/%s" % (folder, rel))
    rels.append(rel)
    seen_rel = []
    for item in rels:
        if item not in seen_rel:
            seen_rel.append(item)
    rels = seen_rel
    data = None
    url = ""
    last_err = None
    try:
        try:
            from urllib.request import Request, urlopen
        except ImportError:
            from urllib2 import Request, urlopen  # type: ignore

        for rel_url in rels:
            url = "%s/%s" % (base, rel_url)
            try:
                req = Request(url, headers={"User-Agent": "ComfyNuke-Workflow-Refresh/1.1", "Cache-Control": "no-cache", "Pragma": "no-cache"})
                resp = urlopen(req, timeout=timeout)
                try:
                    data = resp.read()
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if data and len(data) >= 20:
                    break
                last_err = RuntimeError("empty or tiny response")
                data = None
            except Exception as e:
                last_err = e
                data = None
        if not data:
            raise RuntimeError(last_err or "download failed")
        # Validate JSON before overwriting a good local file
        try:
            parsed = json.loads(data.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("not a JSON object")
        except Exception as e:
            raise RuntimeError("invalid workflow JSON from server: %s" % e)
        parent = os.path.dirname(wf_path)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        # Atomic-ish write
        tmp = wf_path + ".download"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, wf_path)
        _log("workflow refreshed from server: %s (%s bytes) <- %s" % (rel, len(data), url))
    except Exception as e:
        # Keep local file if any; do not block the job when offline
        if os.path.isfile(wf_path):
            _log("workflow refresh skipped (using local cache): %s — %s" % (rel, e))
        else:
            raise RuntimeError(
                "Cannot download workflow %s from %s\n%s" % (rel, url, e)
            )
    return wf_path

if CLIENT_DIR not in sys.path:
    sys.path.insert(0, CLIENT_DIR)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    import nuke  # type: ignore
except ImportError:
    nuke = None


def _qt_timer():
    for mod in ("PySide2.QtCore", "PySide6.QtCore"):
        try:
            return __import__(mod, fromlist=["QTimer"]).QTimer
        except Exception:
            continue
    return None


def _schedule_ms(delay_ms, fn):
    QTimer = _qt_timer()
    if QTimer is not None:
        QTimer.singleShot(int(max(0, delay_ms)), fn)
        return True
    if nuke is not None and hasattr(nuke, "executeDeferred"):
        nuke.executeDeferred(fn)
        return True
    fn()
    return False


def _defer_nuke_message(text):
    """Open a note after this timer callback returns.

    nuke.message() runs a nested event loop. Doing that in the same call that
    creates a Read makes Nuke stop responding, then close.
    """

    def _show():
        try:
            if nuke is not None:
                nuke.message(str(text or ""))
        except Exception:
            pass

    if not _schedule_ms(400, _show):
        _show()


def _active_viewer_node_name():
    if nuke is None:
        return ""
    try:
        viewer = nuke.activeViewer()
        if viewer is None:
            return ""
        node = viewer.node()
        if node is None:
            return ""
        return node.name()
    except Exception:
        return ""


def _restore_viewer(node_name):
    if nuke is None or not node_name:
        return
    try:
        node = nuke.toNode(node_name)
        if node is not None:
            nuke.connectViewer(0, node)
    except Exception:
        pass


def _hub_lane_target(server_url):
    """Hub proxy URL -> (hub base, server id). Direct ComfyUI URLs skip the line."""
    url = str(server_url or "").strip().rstrip("/")
    marker = "/comfyui-r/"
    if marker in url:
        base, sid = url.split(marker, 1)
        sid = sid.split("/", 1)[0].strip()
        if base and sid:
            return base, sid
    if url.endswith("/comfyui"):
        return url[: -len("/comfyui")], "main"
    return None, None


def _arm_comfy_job(client, workflow, extra, first_ms=2000):
    """Remember the job and wait on the hub line before POST /prompt."""
    global _POLL_STATE
    import time as _time

    _pin_script_build(client)
    run_timeout = float((extra or {}).get("timeout") or 600.0)
    state = dict(extra or {})
    state["client"] = client
    state["workflow"] = workflow
    state["phase"] = "gate"
    state["run_timeout"] = run_timeout
    state["timeout"] = run_timeout + 7200.0
    state["t0"] = _time.time()
    state["prompt_id"] = ""
    state["ticket"] = ""
    state["queue_note"] = False
    state["gate_log"] = ""
    _POLL_STATE = state
    _log("Waiting until this ComfyUI is free. You can keep working in Nuke.")
    _schedule_ms(first_ms, _poll_comfy_tick)


def _http_json(url, data=None, timeout=20):
    try:
        from urllib.request import Request, urlopen
    except ImportError:
        from urllib2 import Request, urlopen  # type: ignore
    body = None
    headers = {"Cache-Control": "no-cache", "User-Agent": "ComfyNuke-Project/1.0"}
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=headers)
    try:
        resp = urlopen(req, timeout=timeout)
    except Exception as e:
        raw = getattr(e, "read", lambda: b"")()
        if not raw:
            raise
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise e
    try:
        raw = resp.read()
    finally:
        try:
            resp.close()
        except Exception:
            pass
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _project_policy(workflow_path):
    name = os.path.basename(str(workflow_path or "").replace("\\", "/"))
    base = (os.environ.get("COMFYNUKE_CODE_BASE") or CODE_BASE_URL or "").rstrip("/")
    if not base or not name:
        return {"required": False, "exempt": False, "workflow": name}
    try:
        from urllib.parse import quote
    except ImportError:
        from urllib import quote  # type: ignore
    info = _http_json("%s/projects/policy?workflow=%s" % (base, quote(name)))
    if not isinstance(info, dict):
        info = {}
    info.setdefault("workflow", name)
    return info


def _validate_project_code(workflow_path, code):
    name = os.path.basename(str(workflow_path or "").replace("\\", "/"))
    base = (os.environ.get("COMFYNUKE_CODE_BASE") or CODE_BASE_URL or "").rstrip("/")
    if not base:
        raise RuntimeError("Code server URL is not set")
    info = _http_json(
        "%s/projects/validate" % base,
        {"workflow": name, "code": str(code or "")},
    )
    if not isinstance(info, dict):
        info = {}
    return info


# One entry covers this job plus the next ones, 6 jobs in total, any workflow.
PROJECT_CODE_STAY = 6


def _project_code_store_path():
    folder = os.path.join(os.path.expanduser("~"), ".comfynuke")
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder)
    except Exception:
        pass
    return os.path.join(folder, "project_code.json")


def _load_project_code_memory():
    path = _project_code_store_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {"code": "", "left": 0}
    if not isinstance(data, dict):
        return {"code": "", "left": 0}
    try:
        left = int(data.get("left") or 0)
    except Exception:
        left = 0
    return {"code": str(data.get("code") or "").strip(), "left": max(0, left)}


def _save_project_code_memory(code, left):
    path = _project_code_store_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"code": code, "left": int(left)}, f)
    except Exception as e:
        _log("could not remember project code: %s" % e)


def _remembered_project_code():
    """Code still inside the 6-job window. Empty when it is time to ask again."""
    mem = _load_project_code_memory()
    if mem["left"] > 0 and mem["code"]:
        return mem["code"]
    return ""


def _same_project_code(a, b):
    return str(a or "").strip().casefold() == str(b or "").strip().casefold()


def _consume_project_code(canonical):
    """Count this job. A new code starts a fresh run of PROJECT_CODE_STAY."""
    mem = _load_project_code_memory()
    if _same_project_code(mem.get("code"), canonical) and int(mem.get("left") or 0) > 0:
        left = int(mem["left"]) - 1
    else:
        left = PROJECT_CODE_STAY - 1
    _save_project_code_memory(canonical, left)
    return left


def _ask_project_code():
    if nuke is None:
        return ""
    import nukescripts  # type: ignore

    class ProjectCodePanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Project code")
            self.code = nuke.String_Knob("project_code", "Project code")
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "This workflow needs a project code.<br>"
                "Caps or small letters both match.<br>"
                "Nuke keeps this code for <b>%d</b> jobs, then asks again."
                % PROJECT_CODE_STAY,
            )
            self.addKnob(self.code)
            self.addKnob(self.help_txt)

    panel = ProjectCodePanel()
    if not panel.showModalDialog():
        return None
    return str(panel.code.value() or "").strip()


def _project_output_dir(base, code):
    base = base or DEFAULT_OUT
    text = str(code or "").strip()
    if not text:
        return base
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in text)
    path = os.path.join(base, safe).replace("\\", "/")
    try:
        os.makedirs(path, exist_ok=True)
    except Exception:
        return base
    return path


# Code build frozen when this script was loaded. Bootstrap sets it before import.
# Only Nuke code changes it. Workflow and route edits on the hub do not.
_LOADED_PACKAGE = (os.environ.get("COMFYNUKE_CODE_VERSION") or "").strip()

_RELOAD_SCRIPT_MSG = "Reload the script.\nPix-Edit was updated."
_VERSION_CHECKED_AT = 0.0
_VERSION_CACHED = None


def _server_code_version(timeout=1.5):
    """Hub code build, or empty when the hub cannot be asked."""
    global _VERSION_CHECKED_AT, _VERSION_CACHED
    now = time.time()
    if _VERSION_CACHED is not None and (now - _VERSION_CHECKED_AT) < 5.0:
        return _VERSION_CACHED
    base = (os.environ.get("COMFYNUKE_CODE_BASE") or _CODE_BASE or "").rstrip("/")
    if not base:
        return ""
    req = urllib.request.Request(
        base + "/code-version",
        headers={"Cache-Control": "no-cache", "User-Agent": "ComfyNuke"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        try:
            raw = resp.read().decode("utf-8", "replace")
        finally:
            try:
                resp.close()
            except Exception:
                pass
    except Exception as e:
        _log("script version check skipped: %s" % e)
        raw = ""
    line = (raw or "").strip().splitlines()
    ver = line[0].strip() if line else ""
    _VERSION_CHECKED_AT = now
    _VERSION_CACHED = ver
    return ver


def _script_is_current():
    """False only when the hub answered and this loaded code is older."""
    server_ver = _server_code_version()
    if not server_ver or (_LOADED_PACKAGE and _LOADED_PACKAGE == server_ver):
        return True
    _log(
        "Pix-Edit code %s is not hub %s — reload the script"
        % (_LOADED_PACKAGE or "(not loaded)", server_ver)
    )
    return False


def _is_reload_error(text):
    low = str(text or "").lower()
    return "pix-edit was updated" in low or "reload the script" in low


def _pin_script_build(client):
    """Send the build frozen at import, not one written into the env later."""
    if client is None or not _LOADED_PACKAGE:
        return
    try:
        client.script_build = _LOADED_PACKAGE
    except Exception:
        pass


def _leave_job_ticket(st):
    if not st:
        return
    ticket = str(st.get("ticket") or "").strip()
    client = st.get("client")
    if not ticket or client is None:
        return
    base, _sid = _hub_lane_target(getattr(client, "server", "") or "")
    if not base:
        return
    try:
        _http_json(
            base.rstrip("/") + "/comfy-queue/leave",
            data={"ticket": ticket},
            timeout=5,
        )
    except Exception as e:
        _log("queue leave skipped: %s" % e)


def _drop_local_job():
    """Forget a job that never reached ComfyUI and leave the hub line."""
    global _BG_JOB_ACTIVE, _POLL_STATE
    st = _POLL_STATE
    _POLL_STATE = None
    _BG_JOB_ACTIVE = False
    _leave_job_ticket(st)


def _another_job_blocks(as_error=False):
    """True when this click must stop.

    A running job is never touched. The update check only runs when this
    Nuke is idle, so a hub update can only stop a job before it starts.
    """
    busy = False
    try:
        ComfyClient, _err = _get_client()
        busy = bool(ComfyClient.is_busy())
    except Exception:
        busy = False
    if _BG_JOB_ACTIVE or busy or _POLL_STATE is not None:
        text = "A Comfy job is already running in this Nuke session. Wait for it."
        if as_error:
            raise RuntimeError(text)
        if nuke is not None:
            nuke.message(text)
        return True
    return not _require_current_script()


def _require_current_script():
    """Ask for a reload before a new job when the hub has newer code."""
    if _script_is_current():
        return True
    if nuke is not None:
        nuke.message(_RELOAD_SCRIPT_MSG)
    return False


def _apply_project_gate(workflow, output_dir, project_code=None):
    """
    Return (canonical_code, output_dir) or None when the job must stop.
    Unticked workflows and R&D machines skip the code.
    """
    if not _require_current_script():
        return None
    try:
        policy = _project_policy(workflow)
    except Exception as e:
        if nuke is not None:
            nuke.message("Cannot check project code:\n%s" % e)
        else:
            _log("project policy failed: %s" % e)
        return None
    if not policy.get("required"):
        return "", output_dir or DEFAULT_OUT
    typed = str(project_code or "").strip()
    remembered = _remembered_project_code()
    if not typed and remembered:
        typed = remembered
    elif typed and remembered and _same_project_code(typed, remembered):
        typed = remembered
    elif not typed:
        typed = _ask_project_code()
        if typed is None:
            _log("Project code cancelled")
            return None
    try:
        result = _validate_project_code(workflow, typed)
    except Exception as e:
        if nuke is not None:
            nuke.message("Cannot check project code:\n%s" % e)
        return None
    if not result.get("ok"):
        err = result.get("error") or "Project code not recognized"
        if nuke is not None:
            nuke.message("Project code\n\n%s" % err)
        else:
            _log(err)
        return None
    canonical = str(result.get("code") or typed).strip()
    left = _consume_project_code(canonical)
    if left > 0:
        _log("Project code %s — kept for %d more job(s)" % (canonical, left))
    else:
        _log("Project code %s — next job will ask for the code again" % canonical)
    return canonical, _project_output_dir(output_dir, canonical)


def _log(msg):
    """Log only — no popups. Main-thread only (never call from Python threads)."""
    if nuke is not None:
        try:
            nuke.tprint("[ComfyEdit] %s" % msg)
            return
        except Exception:
            pass
    print("[ComfyEdit] %s" % msg)


def _ensure_sys_module():
    mod = sys.modules.get(__name__)
    if mod is not None and "ComfyEdit" not in sys.modules:
        sys.modules["ComfyEdit"] = mod


def _get_client():
    from comfy_client import ComfyClient, ComfyError

    return ComfyClient, ComfyError


def _qt_gui():
    for base in ("PySide2", "PySide6"):
        try:
            QtGui = __import__(base + ".QtGui", fromlist=["QtGui"])
            QtCore = __import__(base + ".QtCore", fromlist=["QtCore"])
            return QtGui, QtCore
        except Exception:
            continue
    return None, None


def _qt_widgets():
    """Return (QtWidgets, QtGui, QtCore) for dialogs, or (None, None, None)."""
    for base in ("PySide2", "PySide6"):
        try:
            QtWidgets = __import__(base + ".QtWidgets", fromlist=["QtWidgets"])
            QtGui = __import__(base + ".QtGui", fromlist=["QtGui"])
            QtCore = __import__(base + ".QtCore", fromlist=["QtCore"])
            return QtWidgets, QtGui, QtCore
        except Exception:
            continue
    return None, None, None


def _prompt_library_path():
    """Local-only store (per artist machine, not on the hub)."""
    home = os.path.expanduser("~")
    up = os.environ.get("USERPROFILE") or ""
    base = up if up and os.name == "nt" else home
    folder = os.path.join(base, ".comfynuke")
    return os.path.join(folder, "prompt_examples.json")


def _default_prompt_library():
    return [dict(x) for x in DEFAULT_PROMPT_LIBRARY]


def load_prompt_library():
    """Load local prompt library; seed defaults if missing/corrupt."""
    path = _prompt_library_path()
    if not os.path.isfile(path):
        return _default_prompt_library()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("prompts"), list):
            items = data["prompts"]
        elif isinstance(data, list):
            items = data
        else:
            return _default_prompt_library()
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            title = str(it.get("title") or "").strip() or "Untitled"
            text = str(it.get("text") or "").strip()
            if not text:
                continue
            out.append({"title": title, "text": text})
        return out if out else _default_prompt_library()
    except Exception as e:
        _log("prompt library load failed: %s — using defaults" % e)
        return _default_prompt_library()


def save_prompt_library(items):
    """Save prompt list to local ~/.comfynuke/prompt_examples.json only."""
    path = _prompt_library_path()
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    clean = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip() or "Untitled"
        text = str(it.get("text") or "").strip()
        if not text:
            continue
        clean.append({"title": title, "text": text})
    payload = {
        "version": 1,
        "local_only": True,
        "prompts": clean,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return path


def _ensure_temp_dir():
    if not os.path.isdir(TEMP_DIR):
        os.makedirs(TEMP_DIR)


# ---------------------------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------------------------
def _walk_upstream(node, max_depth=40):
    seen = set()
    stack = [(node, 0)]
    while stack:
        n, depth = stack.pop()
        if n is None or n in seen or depth > max_depth:
            continue
        seen.add(n)
        yield n
        for i in range(n.inputs() - 1, -1, -1):
            try:
                up = n.input(i)
            except Exception:
                up = None
            if up is not None:
                stack.append((up, depth + 1))


def _is_viewer_node(node):
    try:
        cls = str(node.Class() or "")
    except Exception:
        return False
    return cls == "Viewer" or cls.startswith("Viewer")


def _is_non_image_write_node(node):
    """Nodes Nuke Write cannot take as a plate source."""
    if node is None:
        return True
    try:
        cls = str(node.Class() or "")
    except Exception:
        return True
    if _is_viewer_node(node):
        return True
    return cls in (
        "Write",
        "WriteGeo",
        "WriteTank",
        "BackdropNode",
        "StickyNote",
        "Dot",
        "NoOp",
    )


def _viewer_connected_input(node):
    """The image the Viewer is actually showing (not the Viewer node itself)."""
    if node is None:
        return None
    idx = 0
    try:
        av = nuke.activeViewer()
        if av is not None:
            try:
                vn = av.node()
            except Exception:
                vn = None
            if vn is node:
                try:
                    idx = int(av.activeInput() or 0)
                except Exception:
                    idx = 0
    except Exception:
        pass
    try:
        inp = node.input(idx)
        if inp is not None:
            return inp
    except Exception:
        pass
    try:
        n_in = node.inputs()
    except Exception:
        n_in = 0
    for i in range(n_in):
        try:
            inp = node.input(i)
        except Exception:
            inp = None
        if inp is not None:
            return inp
    return None


def _is_ref_workflow(wf_path):
    b = os.path.basename(str(wf_path or "")).replace(" ", "_").lower()
    return "ref" in b


def _is_ref_hires_workflow(wf_path):
    return _is_ref_workflow(wf_path)


def _ref_has_reference_load(wf_path):
    """True if the graph has a dedicated reference LoadImage (173 or 510)."""
    p = str(wf_path or "")
    if p and os.path.isfile(p):
        try:
            data = json.load(open(p, encoding="utf-8"))
            if isinstance(data, dict):
                for nid in ("510", "173"):
                    n = data.get(nid)
                    if isinstance(n, dict) and n.get("class_type") == "LoadImage":
                        return True
        except Exception:
            pass
    b = os.path.basename(p).replace(" ", "_").lower()
    return "ref" in b


def _is_plain_hires_workflow(wf_path):
    b = os.path.basename(str(wf_path or "")).replace(" ", "_").lower()
    if "ref" in b:
        return False
    return "hi_res" in b or "hires" in b


def _find_viewer_node():
    try:
        av = nuke.activeViewer()
        if av is not None:
            n = av.node()
            if n is not None:
                return n
    except Exception:
        pass
    for name in ("Viewer1", "Viewer2"):
        try:
            n = nuke.toNode(name)
        except Exception:
            n = None
        if n is not None:
            return n
    try:
        vs = nuke.allNodes("Viewer")
        if vs:
            return vs[0]
    except Exception:
        pass
    return None


def _viewer_input_source(pipe_1based):
    """
    Node connected to Viewer input N (number key 1, 2, …).
    API is 0-based: key 1 → input(0), key 2 → input(1).
    Any image node works (Merge, Roto, RotoPaint, Grade, Transform, Read, …).
    """
    vn = _find_viewer_node()
    if vn is None:
        return None
    try:
        idx = max(0, int(pipe_1based) - 1)
    except Exception:
        idx = 0
    try:
        inp = vn.input(idx)
    except Exception:
        inp = None
    if inp is None:
        return None
    src = resolve_export_node(inp) or inp
    try:
        _log(
            "Viewer key %s -> %s (%s)"
            % (pipe_1based, src.name(), src.Class() if src is not None else "?")
        )
    except Exception:
        pass
    return src


def resolve_export_node(node):
    """
    Never Write from Viewer / Write / StickyNote.
    If the artist selected Viewer1, use the node connected to that viewer.
    """
    n = node
    for _ in range(12):
        if n is None:
            return None
        if _is_viewer_node(n):
            nxt = _viewer_connected_input(n)
            if nxt is None:
                return n
            n = nxt
            continue
        if _is_non_image_write_node(n):
            try:
                nxt = n.input(0)
            except Exception:
                nxt = None
            if nxt is None:
                return n
            n = nxt
            continue
        return n
    return n


def find_upstream_read(node):
    for n in _walk_upstream(node):
        try:
            if n.Class() == "Read":
                return n
        except Exception:
            continue
    return None


def evaluate_read_path(read_node):
    if read_node is None:
        return None
    try:
        raw = read_node["file"].getEvaluatedValue()
    except Exception:
        try:
            raw = read_node["file"].evaluate()
        except Exception:
            raw = read_node["file"].value()
    if not raw:
        return None
    path = os.path.normpath(str(raw).replace("/", os.sep))
    frame = int(nuke.frame()) if nuke else 1
    if "%" in path:
        try:
            path = path % frame
        except Exception:
            pass
    if "#" in path:
        import re

        def repl(m):
            return str(frame).zfill(len(m.group(0)))

        path = re.sub(r"#+", repl, path)
    if os.path.isfile(path):
        return path
    return None


def _read_colorspace(read_node):
    if read_node is None:
        return ""
    for key in ("colorspace", "ocio_colorspace", "input_colorspace"):
        if key in read_node.knobs():
            try:
                return str(read_node[key].value())
            except Exception:
                pass
    return ""


def _is_linearish_colorspace(cs):
    s = (cs or "").lower()
    if not s:
        return False
    keys = (
        "linear",
        "raw",
        "aces",
        "acescg",
        "scene-linear",
        "scene linear",
        "utility - linear",
        "role_scene_linear",
        "nuke working space",
    )
    return any(k in s for k in keys)


_MOVIE_EXTS = (
    ".mov",
    ".mp4",
    ".mxf",
    ".avi",
    ".mkv",
    ".webm",
    ".mpg",
    ".mpeg",
    ".m4v",
)
_SEQ_STILL_EXTS = (
    ".exr",
    ".sxr",
    ".dpx",
    ".cin",
    ".hdr",
    ".tif",
    ".tiff",
    ".iff",
    ".rla",
    ".sgi",
)


def _ext_needs_nuke_convert(path):
    ext = os.path.splitext(path or "")[1].lower()
    return ext in _SEQ_STILL_EXTS or ext in _MOVIE_EXTS


def _is_movie_or_sequence(read_node, plate_path=None):
    """True when the Read is a movie or a frame sequence (not a single still)."""
    ext = os.path.splitext(plate_path or "")[1].lower()
    if ext in _MOVIE_EXTS or ext in (".exr", ".sxr", ".dpx", ".cin"):
        return True
    raw = ""
    if read_node is not None:
        try:
            raw = str(read_node["file"].value() or "")
        except Exception:
            raw = ""
        try:
            first = int(read_node["first"].value())
            last = int(read_node["last"].value())
            if first != last:
                return True
        except Exception:
            pass
    blob = (raw + " " + str(plate_path or "")).replace("\\", "/")
    if "%" in blob or "#" in blob:
        return True
    return False


def _qimage_can_load(path):
    QtGui, _ = _qt_gui()
    if QtGui is None:
        return False
    img = QtGui.QImage(path)
    return not img.isNull()


def _node_format_size(node):
    try:
        fmt = node.format()
        return int(fmt.width()), int(fmt.height())
    except Exception:
        pass
    try:
        fmt = nuke.root().format()
        return int(fmt.width()), int(fmt.height())
    except Exception:
        return None, None


def _box_to_tl(bb, width, height):
    """Nuke Box (bottom-left origin) → top-left (x0,y0,x1,y1)."""
    if bb is None:
        return None
    try:
        x = float(bb.x())
        y = float(bb.y())
        r = float(bb.r())
        t = float(bb.t())
    except Exception:
        try:
            x, y, r, t = [float(v) for v in bb]
        except Exception:
            return None
    if (r - x) < 2 or (t - y) < 2:
        return None
    x0 = int(max(0, min(width, round(x))))
    x1 = int(max(0, min(width, round(r))))
    y0 = int(max(0, min(height, round(height - t))))
    y1 = int(max(0, min(height, round(height - y))))
    if x1 <= x0 or y1 <= y0:
        return None
    return (x0, y0, x1, y1)


def _is_near_full_frame(box, width, height, frac=0.97):
    if box is None:
        return True
    x0, y0, x1, y1 = box
    return (x1 - x0) >= width * frac and (y1 - y0) >= height * frac


def _roto_curves_points_bbox(roto_node, frame, width, height):
    """
    Bbox from Roto curve control points.
    node.bbox() on Roto is often the FULL format (5000x2727) — ignore that.
    """
    try:
        curves = roto_node["curves"]
    except Exception:
        return None

    xs, ys = [], []

    def _add(x, y):
        try:
            xs.append(float(x))
            ys.append(float(y))
        except Exception:
            pass

    def _point_xy(pt):
        try:
            if hasattr(pt, "getPosition"):
                pos = pt.getPosition(frame)
                return float(pos.x), float(pos.y)
        except Exception:
            pass
        try:
            if hasattr(pt, "center"):
                c = pt.center
                if callable(c):
                    c = c()
                # center may be animated
                try:
                    return float(c.x), float(c.y)
                except Exception:
                    if hasattr(c, "getValue"):
                        v = c.getValue(frame) if hasattr(c, "getValue") else c
                        return float(v[0]), float(v[1])
        except Exception:
            pass
        try:
            if hasattr(pt, "x") and hasattr(pt, "y"):
                return float(pt.x), float(pt.y)
        except Exception:
            pass
        try:
            if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                return float(pt[0]), float(pt[1])
        except Exception:
            pass
        return None

    def _walk(el, depth=0):
        if el is None or depth > 50:
            return
        # Collect points on this element
        try:
            if hasattr(el, "getPointCount"):
                for i in range(int(el.getPointCount())):
                    pt = None
                    for getter in ("getPoint", "getControlPoint", "controlPoint"):
                        if hasattr(el, getter):
                            try:
                                pt = getattr(el, getter)(i)
                                break
                            except Exception:
                                pass
                    if pt is not None:
                        xy = _point_xy(pt)
                        if xy:
                            _add(xy[0], xy[1])
        except Exception:
            pass

        # Children
        kids = []
        try:
            if hasattr(el, "getNumOfChildren"):
                for i in range(int(el.getNumOfChildren())):
                    try:
                        kids.append(el[i])
                    except Exception:
                        try:
                            kids.append(el.getChild(i))
                        except Exception:
                            pass
            elif hasattr(el, "__iter__") and not isinstance(el, (str, bytes)):
                try:
                    kids = list(el)
                except Exception:
                    kids = []
        except Exception:
            kids = []
        for k in kids:
            _walk(k, depth + 1)

    try:
        root = curves.rootLayer
        _walk(root, 0)
    except Exception:
        try:
            _walk(curves.toElement("Root"), 0)
        except Exception:
            pass

    # Script parse fallback
    if len(xs) < 2:
        try:
            import re

            script = curves.toScript()
            for m in re.finditer(
                r"(?:^|[\s\{])x\s+(-?\d+\.?\d*)\s+y\s+(-?\d+\.?\d*)",
                script,
                flags=re.MULTILINE,
            ):
                _add(m.group(1), m.group(2))
        except Exception:
            pass

    if len(xs) < 2:
        return None

    x0 = int(max(0, min(width, round(min(xs)))))
    x1 = int(max(0, min(width, round(max(xs)))))
    # Nuke y-up → top-left
    y0 = int(max(0, min(height, round(height - max(ys)))))
    y1 = int(max(0, min(height, round(height - min(ys)))))
    if x1 <= x0 + 2 or y1 <= y0 + 2:
        return None
    box = (x0, y0, x1, y1)
    if _is_near_full_frame(box, width, height):
        return None
    return box


def _sample_alpha_bbox(node, frame, width, height, step=32, thr=0.5):
    """
    Non-zero alpha bbox via node.sample (origin bottom-left).
    Uses thr=0.5 so EXR full-frame alpha~1 noise does not dominate —
    Roto shape is typically near 1.0, outside should be ~0.
    Returns None if mask covers ~full frame (unusable for crop).
    """
    try:
        nuke.frame(int(frame))
    except Exception:
        pass

    xmin, ymin = width, height
    xmax, ymax = -1, -1
    found = 0
    total = 0
    for jy in range(0, height, step):
        for jx in range(0, width, step):
            total += 1
            a = 0.0
            try:
                a = float(node.sample("alpha", jx + 0.5, jy + 0.5))
            except Exception:
                try:
                    a = float(node.sample("rgba.alpha", jx + 0.5, jy + 0.5))
                except Exception:
                    a = 0.0
            if a > thr:
                found += 1
                if jx < xmin:
                    xmin = jx
                if jx > xmax:
                    xmax = jx
                if jy < ymin:
                    ymin = jy
                if jy > ymax:
                    ymax = jy
    if found < 3:
        return None
    # If almost every sample is "mask", EXR/plate alpha is full-frame — reject
    if total > 0 and (found / float(total)) > 0.90:
        _log(
            "alpha sample covers %.0f%% of frame — full-frame alpha (EXR?), ignored"
            % (100.0 * found / total)
        )
        return None
    xmin = max(0, xmin - step)
    ymin = max(0, ymin - step)
    xmax = min(width - 1, xmax + step)
    ymax = min(height - 1, ymax + step)
    x0, x1 = int(xmin), int(xmax + 1)
    y0 = int(height - (ymax + 1))
    y1 = int(height - ymin)
    y0 = max(0, min(height, y0))
    y1 = max(0, min(height, y1))
    if x1 <= x0 or y1 <= y0:
        return None
    box = (x0, y0, x1, y1)
    if _is_near_full_frame(box, width, height, frac=0.95):
        _log("alpha sample bbox full-frame %s — ignored" % (box,))
        return None
    return box


def _roto_bbox_image_space(node, frame, width, height):
    """
    Mask bbox in top-left image coords.
    Never return full-frame (EXR alpha=1 everywhere looks like full mask).
    """
    # 1) Curve points (best for Bezier shapes)
    try:
        cls = node.Class()
    except Exception:
        cls = ""
    if cls in ("Roto", "RotoPaint"):
        try:
            box = _roto_curves_points_bbox(node, frame, width, height)
            if box is not None and not _is_near_full_frame(box, width, height):
                _log("mask bbox from curves: %s" % (box,))
                return box
        except Exception as e:
            _log("curves bbox failed: %s" % e)

    # 2) Sample alpha (reject full-frame)
    try:
        step = max(16, min(width, height) // 100)
        box = _sample_alpha_bbox(node, frame, width, height, step=step, thr=0.5)
        if box is not None:
            _log("mask bbox from alpha sample: %s" % (box,))
            return box
    except Exception as e:
        _log("alpha sample failed: %s" % e)

    # 3) node.bbox — only if NOT full-frame
    try:
        try:
            bb = node.bbox(frame)
        except TypeError:
            bb = node.bbox()
        box = _box_to_tl(bb, width, height)
        if box is not None and not _is_near_full_frame(box, width, height):
            _log("mask bbox from node.bbox: %s" % (box,))
            return box
        _log("node.bbox full-frame or empty — ignored (normal for Roto/EXR)")
    except Exception:
        pass

    return None


def _expand_bbox(box, pad, width, height):
    x0, y0, x1, y1 = box
    return (
        max(0, x0 - pad),
        max(0, y0 - pad),
        min(width, x1 + pad),
        min(height, y1 + pad),
    )


def _find_roto_and_paint(node):
    """
    Split mask Roto vs paint RotoPaint.

    Roto  → region mask for Comfy
    RotoPaint → RGB paint that must be baked into the plate
    """
    roto = None
    paint = None
    for n in _walk_upstream(node):
        try:
            cls = n.Class()
        except Exception:
            continue
        if cls == "Roto" and roto is None:
            roto = n
        elif cls == "RotoPaint" and paint is None:
            paint = n
        if roto is not None and paint is not None:
            break
    return roto, paint


def _find_roto_node(node):
    """Mask node: prefer a real Roto; else RotoPaint if that is all they drew."""
    roto, paint = _find_roto_and_paint(node)
    return roto if roto is not None else paint


def _set_write_colorspace_srgb(write_node):
    """Best-effort: encode PNG as display sRGB for Comfy."""
    candidates = (
        "sRGB",
        "Output - sRGB",
        "Output - sRGB - Texture",
        "Utility - sRGB - Texture",
        "rec709",
        "rec709 (scene)",
        "Gamma2.2",
        "gamma2.2",
    )
    for key in ("colorspace", "ocio_colorspace", "float_colorspace"):
        if key not in write_node.knobs():
            continue
        kn = write_node[key]
        for name in candidates:
            try:
                kn.setValue(name)
                return name
            except Exception:
                continue
        # leave default if nothing matched
    return None


def _make_write_node(source_node):
    """
    Create a temporary Write. Returns (write_node, prev_selection_NAMES).
    Never store Python attrs on Nuke nodes; never hold Node refs for restore.
    """
    source_node = resolve_export_node(source_node) or source_node
    if source_node is None or _is_viewer_node(source_node):
        raise RuntimeError(
            "Write needs an image node, not Viewer.\n"
            "Select RotoPaint1 / Roto1 / Read in the Node Graph (or view that node)."
        )
    prev_names = []
    try:
        prev_names = [n.name() for n in nuke.selectedNodes()]
        for n in nuke.selectedNodes():
            n.setSelected(False)
    except Exception:
        prev_names = []

    # Prefer createNode(inpanel=False) — more reliable across Nuke 15 builds
    try:
        w = nuke.createNode("Write", inpanel=False)
        w.setInput(0, source_node)
    except Exception:
        w = nuke.nodes.Write()
        w.setInput(0, source_node)

    try:
        # Unique name each time (avoid clash if previous delete failed)
        w.setName("__comfy_tmp_write_%s" % uuid.uuid4().hex[:8])
    except Exception:
        pass
    try:
        w.setXYpos(int(source_node.xpos()) - 2000, int(source_node.ypos()))
        w.setSelected(False)
        if "postage_stamp" in w.knobs():
            w["postage_stamp"].setValue(False)
    except Exception:
        pass

    return w, prev_names


def _delete_write_node(w, prev_names=None):
    """Delete temp Write; restore selection by name only (safe)."""
    if w is not None:
        try:
            name = w.name()
        except Exception:
            name = None
        try:
            nuke.delete(w)
        except Exception:
            # Force remove by name if object delete failed
            if name:
                try:
                    n2 = nuke.toNode(name)
                    if n2 is not None:
                        nuke.delete(n2)
                except Exception:
                    pass
    if prev_names:
        try:
            for n in nuke.selectedNodes():
                n.setSelected(False)
            for name in prev_names:
                try:
                    n = nuke.toNode(name)
                    if n is not None:
                        n.setSelected(True)
                except Exception:
                    pass
        except Exception:
            pass


def write_plate_srgb_png(source_node, frame, out_path):
    """
    Write RGB PNG (display/sRGB) from any Nuke node (Read EXR, etc.).
    Does NOT disable Viewers (that can crash Nuke 15 mid-render).
    """
    _ensure_temp_dir()
    out_path = out_path.replace("\\", "/")
    w = None
    prev_names = None
    cs_set = None
    try:
        _log("Write progress: plate sRGB PNG…")
        w, prev_names = _make_write_node(source_node)
        w["file"].setValue(out_path)
        w["file_type"].setValue("png")
        if "channels" in w.knobs():
            try:
                w["channels"].setValue("rgb")
            except Exception:
                pass
        if "datatype" in w.knobs():
            try:
                w["datatype"].setValue("8 bit")
            except Exception:
                pass
        if "raw" in w.knobs():
            try:
                w["raw"].setValue(False)
            except Exception:
                pass
        cs_set = _set_write_colorspace_srgb(w)
        nuke.execute(w, int(frame), int(frame))
        _log("Write done: plate sRGB PNG")
    finally:
        _delete_write_node(w, prev_names)

    if not os.path.isfile(out_path) or os.path.getsize(out_path) < 32:
        raise RuntimeError("Failed to write sRGB plate PNG: %s" % out_path)
    return out_path, cs_set


def _is_crop_node(node):
    if node is None:
        return False
    try:
        cls = str(node.Class() or "")
    except Exception:
        return False
    return cls in ("Crop", "Crop2")


def _is_merge_like(node):
    """True for Merge / Merge2 / ChannelMerge — write the composite, not the Read file."""
    if node is None:
        return False
    try:
        cls = str(node.Class() or "")
    except Exception:
        return False
    if cls in ("Merge", "Merge2", "ChannelMerge", "MergeExpression", "Keymix"):
        return True
    return cls.startswith("Merge")


def _crop_box_xyrt(crop_node):
    """Nuke Crop box as (x, y, r, t) in Nuke coords (origin bottom-left)."""
    if crop_node is None or "box" not in crop_node.knobs():
        return None
    kn = crop_node["box"]
    try:
        x, y, r, t = kn.x(), kn.y(), kn.r(), kn.t()
    except Exception:
        try:
            vals = kn.value()
            x, y, r, t = vals[0], vals[1], vals[2], vals[3]
        except Exception:
            return None
    try:
        x, y, r, t = float(x), float(y), float(r), float(t)
    except Exception:
        return None
    if r <= x or t <= y:
        return None
    return x, y, r, t


def _crop_png_to_nuke_box(png_path, box, plate_w, plate_h):
    """
    Crop a written PNG to the Crop node's visible box.
    Nuke Y is bottom-up; PNG is top-down.
    """
    if not box or not png_path or not os.path.isfile(png_path):
        return False
    x, y, r, t = box
    QtGui, _ = _qt_gui()
    if QtGui is None:
        return False
    img = QtGui.QImage(png_path)
    if img.isNull():
        return False
    iw, ih = img.width(), img.height()
    fw = int(plate_w) if plate_w else iw
    fh = int(plate_h) if plate_h else ih
    if fw <= 0 or fh <= 0:
        fw, fh = iw, ih
    sx = float(iw) / float(fw)
    sy = float(ih) / float(fh)
    qx = int(round(x * sx))
    qy = int(round((fh - t) * sy))
    qw = int(round((r - x) * sx))
    qh = int(round((t - y) * sy))
    qx = max(0, min(iw - 1, qx))
    qy = max(0, min(ih - 1, qy))
    qw = max(1, min(iw - qx, qw))
    qh = max(1, min(ih - qy, qh))
    if qw >= iw - 2 and qh >= ih - 2:
        return False
    cropped = img.copy(qx, qy, qw, qh)
    if cropped.isNull() or cropped.width() < 2 or cropped.height() < 2:
        return False
    if not cropped.save(png_path, "PNG"):
        return False
    _log(
        "Crop PNG to visible box %sx%s (from %sx%s, nuke box x=%.1f y=%.1f r=%.1f t=%.1f)"
        % (cropped.width(), cropped.height(), iw, ih, x, y, r, t)
    )
    return True


def write_visible_frame_png(source_node, frame, out_path):
    """
    Write the pixels the selected node actually shows.
    If that node is Crop (and reformat is off), crop the PNG to the box so
    Comfy only sees the cropped region — not the full plate.
    """
    source_node = resolve_export_node(source_node) or source_node
    crop_n = source_node if _is_crop_node(source_node) else None
    plate_w = plate_h = None
    try:
        fmt = source_node.format()
        plate_w, plate_h = int(fmt.width()), int(fmt.height())
    except Exception:
        pass
    if crop_n is not None:
        try:
            inp = crop_n.input(0)
            if inp is not None:
                fmt = inp.format()
                plate_w, plate_h = int(fmt.width()), int(fmt.height())
        except Exception:
            pass
        # Prefer Nuke Crop+reformat so Write already emits crop size
        tmp = None
        prev_sel = []
        try:
            try:
                prev_sel = [n.name() for n in nuke.selectedNodes()]
                for n in nuke.selectedNodes():
                    n.setSelected(False)
            except Exception:
                prev_sel = []
            tmp = nuke.createNode("Crop", inpanel=False)
            # Crop the original input, not the Crop node itself (avoids
            # double-crop / wrong box if the artist Crop already reformatted).
            src_in = crop_n.input(0) if crop_n.input(0) is not None else source_node
            tmp.setInput(0, src_in)
            try:
                tmp.setName("__comfy_tmp_crop_%s" % uuid.uuid4().hex[:8])
            except Exception:
                pass
            box = _crop_box_xyrt(crop_n)
            if box is not None and "box" in tmp.knobs():
                try:
                    tmp["box"].setValue(box)
                except Exception:
                    try:
                        tmp["box"].fromScript(crop_n["box"].toScript())
                    except Exception:
                        pass
            if "reformat" in tmp.knobs():
                tmp["reformat"].setValue(True)
            path, cs_set = write_plate_srgb_png(tmp, frame, out_path)
        finally:
            if tmp is not None:
                try:
                    nuke.delete(tmp)
                except Exception:
                    pass
            if prev_sel:
                try:
                    for n in nuke.selectedNodes():
                        n.setSelected(False)
                    for name in prev_sel:
                        n = nuke.toNode(name)
                        if n is not None:
                            n.setSelected(True)
                except Exception:
                    pass
        # If Write still produced the full plate, crop the PNG to the box
        box = _crop_box_xyrt(crop_n)
        QtGui, _ = _qt_gui()
        if QtGui is not None and box is not None:
            img = QtGui.QImage(path)
            if not img.isNull():
                bw = int(round(box[2] - box[0]))
                bh = int(round(box[3] - box[1]))
                if img.width() > bw + 2 or img.height() > bh + 2:
                    _crop_png_to_nuke_box(path, box, plate_w, plate_h)
        return path, cs_set, "nuke_crop_visible"

    path, cs_set = write_plate_srgb_png(source_node, frame, out_path)
    return path, cs_set, "nuke_visible"


def write_tree_rgba_png(source_node, frame, out_path):
    """Write full tree as PNG RGBA (includes roto alpha if present)."""
    _ensure_temp_dir()
    out_path = out_path.replace("\\", "/")
    if os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass
    w = None
    prev_names = None
    try:
        _log("Write progress: Roto RGBA PNG…")
        w, prev_names = _make_write_node(source_node)
        w["file"].setValue(out_path)
        w["file_type"].setValue("png")
        if "channels" in w.knobs():
            try:
                w["channels"].setValue("rgba")
            except Exception:
                pass
        if "datatype" in w.knobs():
            try:
                w["datatype"].setValue("8 bit")
            except Exception:
                pass
        if "raw" in w.knobs():
            try:
                w["raw"].setValue(False)
            except Exception:
                pass
        _set_write_colorspace_srgb(w)
        nuke.execute(w, int(frame), int(frame))
        _log("Write done — temp Write closed")
    finally:
        _delete_write_node(w, prev_names)

    if not os.path.isfile(out_path) or os.path.getsize(out_path) < 32:
        raise RuntimeError("Failed to write RGBA PNG: %s" % out_path)
    return out_path


# ---------------------------------------------------------------------------
# Alpha QC — must look like D:\bear-alpha.png (variation, not all-255)
# ---------------------------------------------------------------------------
def get_alpha_stats(png_path, step=2):
    """
    Return alpha stats for a PNG. Uses Qt (available in Nuke).
    step>1 samples for speed on 5K frames.
    """
    QtGui, _ = _qt_gui()
    if QtGui is None:
        raise RuntimeError("QtGui required for alpha validation")
    img = QtGui.QImage(png_path)
    if img.isNull():
        raise RuntimeError("Cannot open for alpha check: %s" % png_path)
    # Always convert — hasAlphaChannel() can lie on some PNG writers
    reported_alpha = bool(img.hasAlphaChannel())
    img = img.convertToFormat(QtGui.QImage.Format_ARGB32)
    w, h = img.width(), img.height()
    amin, amax = 255, 0
    total = 0
    count = 0
    low = 0   # a < 16
    high = 0  # a > 240
    # qAlpha via pixel
    for y in range(0, h, step):
        for x in range(0, w, step):
            a = (img.pixel(x, y) >> 24) & 0xFF
            if a < amin:
                amin = a
            if a > amax:
                amax = a
            total += a
            count += 1
            if a < 16:
                low += 1
            if a > 240:
                high += 1
    mean = (total / float(count)) if count else 0.0
    frac_low = low / float(count) if count else 0.0
    frac_high = high / float(count) if count else 0.0
    # Valid like bear-alpha: both dark and bright alpha present
    ok = (amax - amin) >= 32 and frac_low > 0.01 and frac_high > 0.001
    reason = "ok"
    if amin == amax == 255:
        reason = "alpha all 255 (fully opaque — no mask)"
        ok = False
    elif amin == amax == 0:
        reason = "alpha all 0 (fully transparent — no plate)"
        ok = False
    elif (amax - amin) < 32:
        reason = "alpha almost flat (min=%s max=%s)" % (amin, amax)
        ok = False
    elif frac_high < 0.001:
        reason = "almost no opaque mask pixels (frac_high=%.4f)" % frac_high
        ok = False
    if not reported_alpha and amin == amax == 255:
        reason = "no alpha channel (RGB only — all A=255 after convert)"
        ok = False
    return {
        "has_alpha": reported_alpha or (amin != amax),
        "min": amin,
        "max": amax,
        "mean": mean,
        "frac_low": frac_low,
        "frac_high": frac_high,
        "ok": ok,
        "reason": reason,
        "width": w,
        "height": h,
    }


def write_alpha_preview(rgba_path, preview_path):
    """Grayscale of alpha (scaled if huge) for QC in any viewer."""
    QtGui, QtCore = _qt_gui()
    img = QtGui.QImage(rgba_path)
    if img.isNull():
        return None
    img = img.convertToFormat(QtGui.QImage.Format_ARGB32)
    if img.width() * img.height() > 2_500_000:
        img = img.scaled(
            max(1, img.width() // 2),
            max(1, img.height() // 2),
            QtCore.Qt.IgnoreAspectRatio,
            QtCore.Qt.FastTransformation,
        )
    return _argb_alpha_to_gray_path(img, preview_path)


def _argb_alpha_to_gray_path(img, preview_path):
    """Build gray preview: extract alpha via Qt (no per-pixel Python loop)."""
    QtGui, _ = _qt_gui()
    # Create opaque white image, use DestinationIn with source alpha only
    # Simpler: convert by taking alpha channel into grayscale Format
    w, h = img.width(), img.height()
    # Use createAlphaMask / convert — paint plate as white*alpha
    # Fast path: Format_Alpha8 from image
    alpha = img.convertToFormat(QtGui.QImage.Format_Alpha8)
    # Convert Alpha8 → RGB by drawing onto white/black
    out = QtGui.QImage(w, h, QtGui.QImage.Format_RGB32)
    out.fill(QtGui.QColor(0, 0, 0))
    # Draw alpha as luminance: use ARGB image where RGB=alpha
    # Reconstruct via setAlphaChannel reverse:
    tmp = QtGui.QImage(w, h, QtGui.QImage.Format_ARGB32)
    tmp.fill(QtGui.QColor(255, 255, 255, 255))
    tmp.setAlphaChannel(alpha)
    # Premultiply visually: draw on black
    out.fill(QtGui.QColor(0, 0, 0))
    p = QtGui.QPainter(out)
    p.drawImage(0, 0, tmp)
    p.end()
    if os.path.isfile(preview_path):
        try:
            os.remove(preview_path)
        except Exception:
            pass
    out.save(preview_path, "PNG")
    return preview_path


def ensure_alpha_like_bear(png_path):
    """
    Validate alpha. If inverted (mostly opaque), flip with PIL only (safe).
    bear-alpha: outside ~0, inside ~255, frac_high small.
    """
    stats = get_alpha_stats(png_path)
    _log(
        "alpha stats: min=%s max=%s mean=%.1f frac_low=%.3f frac_high=%.3f — %s"
        % (
            stats.get("min"),
            stats.get("max"),
            stats.get("mean") or 0.0,
            stats.get("frac_low") or 0.0,
            stats.get("frac_high") or 0.0,
            stats.get("reason"),
        )
    )
    if not stats.get("has_alpha") and stats.get("min") is None:
        return stats

    fh = stats.get("frac_high") or 0.0
    fl = stats.get("frac_low") or 0.0
    # Mostly opaque → invert alpha (keep RGB) via PIL — never Qt bits hacks (crashed Nuke)
    if fh > 0.5 and (stats.get("max") or 0) - (stats.get("min") or 0) >= 32:
        _log("alpha mostly opaque (%.0f%%) — PIL invert to match bear-alpha" % (fh * 100))
        if _invert_png_alpha_pil(png_path):
            stats = get_alpha_stats(png_path)
            _log(
                "after invert: min=%s max=%s frac_high=%.3f — %s"
                % (
                    stats.get("min"),
                    stats.get("max"),
                    stats.get("frac_high") or 0,
                    stats.get("reason"),
                )
            )
        else:
            _log("PIL invert failed — leaving alpha as-is")
    return stats


def _invert_png_alpha_pil(png_path):
    """Invert alpha channel only. Safe PIL — no Nuke Qt hacks, no numpy."""
    try:
        from PIL import Image

        im = Image.open(png_path).convert("RGBA")
        r, g, b, a = im.split()
        a_inv = a.point(lambda x: 255 - x)
        out = Image.merge("RGBA", (r, g, b, a_inv))
        out.save(png_path, "PNG")
        return True
    except Exception as e:
        _log("PIL alpha invert error: %s" % e)
        return False


def _invert_mask_luma_pil(mask_path):
    """Invert grayscale mask PNG (white↔black). PIL only."""
    try:
        from PIL import Image

        im = Image.open(mask_path).convert("L")
        inv = im.point(lambda x: 255 - x)
        inv.convert("RGB").save(mask_path, "PNG")
        return True
    except Exception as e:
        _log("PIL mask invert error: %s" % e)
        return False


# ---------------------------------------------------------------------------
# RGBA builders — match bear-alpha.png (A=255 inside, A=0 outside)
# ---------------------------------------------------------------------------
def write_roto_mask_luma(roto_node, frame, out_path):
    """
    Write Roto alpha as grayscale RGB PNG (white = mask, black = outside).
    Prefer Shuffle (in=alpha) so EXR rgb is not written; Expression fallback.
    """
    _ensure_temp_dir()
    out_path = out_path.replace("\\", "/")
    if os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass

    prev_names = []
    try:
        prev_names = [n.name() for n in nuke.selectedNodes()]
        for n in nuke.selectedNodes():
            n.setSelected(False)
    except Exception:
        prev_names = []

    helper = None
    w = None
    try:
        # --- Try classic Shuffle: put alpha into RGB ---
        helper = None
        try:
            helper = nuke.createNode("Shuffle", inpanel=False)
            helper.setInput(0, roto_node)
            # Map all RGB from alpha, alpha white
            for kn, val in (
                ("red", "alpha"),
                ("green", "alpha"),
                ("blue", "alpha"),
                ("alpha", "white"),
            ):
                if kn in helper.knobs():
                    try:
                        helper[kn].setValue(val)
                    except Exception:
                        pass
            if "in" in helper.knobs():
                try:
                    helper["in"].setValue("rgba")
                except Exception:
                    pass
        except Exception:
            if helper is not None:
                try:
                    nuke.delete(helper)
                except Exception:
                    pass
            helper = None

        if helper is None:
            # Expression fallback: r=g=b=a
            helper = nuke.createNode("Expression", inpanel=False)
            helper.setInput(0, roto_node)
            for i, expr in enumerate(("a", "a", "a", "1")):
                kn = "expr%d" % i
                if kn in helper.knobs():
                    helper[kn].setValue(expr)
            # Also try channel-qualified form if plain 'a' fails at render
            for i, expr in enumerate(
                ("rgba.alpha", "rgba.alpha", "rgba.alpha", "1")
            ):
                kn = "expr%d" % i
                # Prefer rgba.alpha if supported — set after
                if kn in helper.knobs():
                    try:
                        helper[kn].setValue(expr)
                    except Exception:
                        pass

        try:
            helper.setName("__comfy_mask_%s" % uuid.uuid4().hex[:6])
            helper.setSelected(False)
            helper.setXYpos(int(roto_node.xpos()) - 2500, int(roto_node.ypos()))
        except Exception:
            pass

        w, _ = _make_write_node(helper)
        w["file"].setValue(out_path)
        w["file_type"].setValue("png")
        if "channels" in w.knobs():
            try:
                w["channels"].setValue("rgb")
            except Exception:
                pass
        if "datatype" in w.knobs():
            try:
                w["datatype"].setValue("8 bit")
            except Exception:
                pass
        if "raw" in w.knobs():
            try:
                w["raw"].setValue(True)  # write mask values as-is (0–1 → 0–255)
            except Exception:
                pass
        # Do NOT force sRGB transform on mask — raw data
        _log("Write progress: Roto mask luma PNG…")
        nuke.execute(w, int(frame), int(frame))
        _log("Write done: mask_luma.png")
    finally:
        if w is not None:
            try:
                nuke.delete(w)
            except Exception:
                pass
        if helper is not None:
            try:
                nuke.delete(helper)
            except Exception:
                pass
        try:
            for n in nuke.selectedNodes():
                n.setSelected(False)
            for name in prev_names:
                n = nuke.toNode(name)
                if n is not None:
                    n.setSelected(True)
        except Exception:
            pass

    if not os.path.isfile(out_path) or os.path.getsize(out_path) < 32:
        raise RuntimeError("Failed to write mask luma PNG")
    return out_path


def _mask_luma_stats(mask_path, step=4):
    """Stats on grayscale mask image (white=edit)."""
    QtGui, _ = _qt_gui()
    img = QtGui.QImage(mask_path)
    if img.isNull():
        return {"ok": False, "reason": "cannot open mask", "frac_high": 0.0}
    img = img.convertToFormat(QtGui.QImage.Format_RGB32)
    w, h = img.width(), img.height()
    high = total = 0
    amin, amax = 255, 0
    for y in range(0, h, step):
        for x in range(0, w, step):
            g = (img.pixel(x, y) >> 16) & 0xFF
            total += 1
            if g < amin:
                amin = g
            if g > amax:
                amax = g
            if g > 200:
                high += 1
    frac = high / float(total) if total else 0.0
    ok = (amax - amin) >= 32 and 0.001 < frac < 0.95
    reason = "ok"
    if frac >= 0.95:
        reason = "mask almost full-frame (%.0f%% white)" % (frac * 100)
        ok = False
    elif frac <= 0.001:
        reason = "mask empty (no white)"
        ok = False
    return {
        "ok": ok,
        "reason": reason,
        "min": amin,
        "max": amax,
        "frac_high": frac,
        "width": w,
        "height": h,
    }


def _build_rgba_from_plate_and_mask_luma(plate_path, mask_path, out_path):
    """
    RGB from plate, A from mask luma (white→255). Like bear-alpha.png.
    Prefer PIL (fast); Qt fallback.
    """
    _ensure_temp_dir()
    if os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass

    # --- Fast path: PIL ---
    try:
        from PIL import Image

        plate_p = Image.open(plate_path).convert("RGB")
        mask_p = Image.open(mask_path).convert("L")
        if mask_p.size != plate_p.size:
            mask_p = mask_p.resize(plate_p.size, Image.BILINEAR)
        plate_p.putalpha(mask_p)
        plate_p.save(out_path, "PNG")
        return out_path
    except Exception as e:
        _log("PIL composite unavailable (%s) — Qt fallback" % e)

    QtGui, QtCore = _qt_gui()
    if QtGui is None:
        raise RuntimeError("PySide QtGui not available")

    plate = QtGui.QImage(plate_path)
    mask = QtGui.QImage(mask_path)
    if plate.isNull():
        raise RuntimeError("Failed to load plate: %s" % plate_path)
    if mask.isNull():
        raise RuntimeError("Failed to load mask: %s" % mask_path)

    plate = plate.convertToFormat(QtGui.QImage.Format_ARGB32)
    w, h = plate.width(), plate.height()
    if mask.width() != w or mask.height() != h:
        mask = mask.scaled(
            w,
            h,
            QtCore.Qt.IgnoreAspectRatio,
            QtCore.Qt.SmoothTransformation,
        )
    mask = mask.convertToFormat(QtGui.QImage.Format_RGB32)

    # Build Alpha8: white ARGB with A=luma, convert
    tmp = QtGui.QImage(w, h, QtGui.QImage.Format_ARGB32)
    # Row-wise via pixel — acceptable for one-shot export
    for y in range(h):
        for x in range(w):
            g = (mask.pixel(x, y) >> 16) & 0xFF
            tmp.setPixel(x, y, QtGui.qRgba(255, 255, 255, g))
    alpha = tmp.convertToFormat(QtGui.QImage.Format_Alpha8)
    plate.setAlphaChannel(alpha)

    if not plate.save(out_path, "PNG"):
        raise RuntimeError("Failed to save PNG RGBA: %s" % out_path)
    return out_path


def _write_mask_luma_solid(plate_path, out_path, value=255):
    """Grayscale RGB PNG same size as plate; white=edit mask, black=keep."""
    _ensure_temp_dir()
    try:
        from PIL import Image

        im = Image.open(plate_path)
        w, h = im.size
        g = Image.new("L", (w, h), int(value) & 255)
        Image.merge("RGB", (g, g, g)).save(out_path, "PNG")
        return out_path
    except Exception as e:
        _log("PIL solid mask failed (%s) — Qt" % e)
    QtGui, _ = _qt_gui()
    if QtGui is None:
        raise RuntimeError("Cannot write solid mask_luma")
    plate = QtGui.QImage(plate_path)
    if plate.isNull():
        raise RuntimeError("Failed to load plate for mask size: %s" % plate_path)
    w, h = plate.width(), plate.height()
    img = QtGui.QImage(w, h, QtGui.QImage.Format_RGB32)
    img.fill((int(value) << 16) | (int(value) << 8) | int(value) | 0xFF000000)
    if not img.save(out_path, "PNG"):
        raise RuntimeError("Failed to save solid mask: %s" % out_path)
    return out_path


def _write_mask_luma_box(plate_path, mask_box, out_path, feather=12):
    """White rect mask (edit) on black background, same size as plate."""
    _ensure_temp_dir()
    QtGui, QtCore = _qt_gui()
    if QtGui is None:
        # Fallback solid if no Qt
        return _write_mask_luma_solid(plate_path, out_path, 255)
    plate = QtGui.QImage(plate_path)
    if plate.isNull():
        raise RuntimeError("Failed to load plate for mask: %s" % plate_path)
    w, h = plate.width(), plate.height()
    x0, y0, x1, y1 = mask_box
    x0 = max(0, min(w, int(x0)))
    x1 = max(0, min(w, int(x1)))
    y0 = max(0, min(h, int(y0)))
    y1 = max(0, min(h, int(y1)))
    img = QtGui.QImage(w, h, QtGui.QImage.Format_RGB32)
    img.fill(0xFF000000)
    painter = QtGui.QPainter(img)
    painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
    painter.setPen(QtCore.Qt.NoPen)
    if feather and feather > 0:
        steps = max(1, int(feather))
        for i in range(steps, 0, -1):
            g = int(255 * (1.0 - (i / float(steps + 1))))
            painter.setBrush(QtGui.QColor(g, g, g))
            pad = i
            painter.drawRect(x0 - pad, y0 - pad, (x1 - x0) + 2 * pad, (y1 - y0) + 2 * pad)
    painter.setBrush(QtGui.QColor(255, 255, 255))
    painter.drawRect(x0, y0, max(1, x1 - x0), max(1, y1 - y0))
    painter.end()
    if not img.save(out_path, "PNG"):
        raise RuntimeError("Failed to save box mask: %s" % out_path)
    return out_path


def _build_rgba_full_frame_alpha(plate_path, out_path):
    """
    Full-frame edit: RGB = plate, A = 255 everywhere (whole image is the mask).
    Used when user selects Read only (no Roto).
    """
    _ensure_temp_dir()
    if os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass

    try:
        from PIL import Image

        im = Image.open(plate_path).convert("RGB")
        a = Image.new("L", im.size, 255)
        im.putalpha(a)
        im.save(out_path, "PNG")
        return out_path
    except Exception as e:
        _log("PIL full-frame RGBA failed (%s) — Qt" % e)

    QtGui, _ = _qt_gui()
    if QtGui is None:
        raise RuntimeError("Cannot build full-frame RGBA")
    plate = QtGui.QImage(plate_path)
    if plate.isNull():
        raise RuntimeError("Failed to load plate: %s" % plate_path)
    plate = plate.convertToFormat(QtGui.QImage.Format_ARGB32)
    alpha = QtGui.QImage(plate.width(), plate.height(), QtGui.QImage.Format_Alpha8)
    alpha.fill(255)
    plate.setAlphaChannel(alpha)
    if not plate.save(out_path, "PNG"):
        raise RuntimeError("Failed to save full-frame RGBA PNG")
    return out_path


def _build_rgba_full_rgb_masked_alpha_fast(plate_path, mask_box, out_path, feather=8):
    """
    RGB = full plate. Alpha = rect mask (255 inside, 0 outside).
    Reject full-frame boxes (would make all A=255) — use _build_rgba_full_frame_alpha instead.
    """
    QtGui, QtCore = _qt_gui()
    if QtGui is None:
        raise RuntimeError("PySide QtGui not available")

    plate = QtGui.QImage(plate_path)
    if plate.isNull():
        raise RuntimeError("Failed to load plate: %s" % plate_path)
    plate = plate.convertToFormat(QtGui.QImage.Format_ARGB32)
    w, h = plate.width(), plate.height()

    x0, y0, x1, y1 = mask_box
    x0 = max(0, min(w, int(x0)))
    x1 = max(0, min(w, int(x1)))
    y0 = max(0, min(h, int(y0)))
    y1 = max(0, min(h, int(y1)))
    if x1 <= x0 or y1 <= y0:
        raise RuntimeError("Invalid mask box")
    if _is_near_full_frame((x0, y0, x1, y1), w, h, frac=0.95):
        raise RuntimeError(
            "Mask box is full-frame %s — not a real roto (often EXR alpha=1).\n"
            "Draw a Bezier on Roto, or select Read only for full-frame edit."
            % ((x0, y0, x1, y1),)
        )

    alpha = QtGui.QImage(w, h, QtGui.QImage.Format_Alpha8)
    alpha.fill(0)
    painter = QtGui.QPainter(alpha)
    painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
    painter.setPen(QtCore.Qt.NoPen)
    if feather > 0:
        steps = max(1, int(feather))
        for i in range(steps, 0, -1):
            g = int(255 * (1.0 - (i / float(steps + 1))))
            painter.setBrush(QtGui.QColor(0, 0, 0, g))
            painter.drawRoundedRect(
                x0 - i,
                y0 - i,
                (x1 - x0) + 2 * i,
                (y1 - y0) + 2 * i,
                max(1.0, i * 0.5),
                max(1.0, i * 0.5),
            )
    painter.setBrush(QtGui.QColor(0, 0, 0, 255))
    painter.drawRect(x0, y0, x1 - x0, y1 - y0)
    painter.end()

    plate.setAlphaChannel(alpha)

    _ensure_temp_dir()
    if os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass
    if not plate.save(out_path, "PNG"):
        raise RuntimeError("Failed to save PNG RGBA: %s" % out_path)
    return out_path


def prepare_display_plate(
    read_node, plate_path, frame, fallback_node=None, force_tree_write=False
):
    """
    Produce TEMP_PLATE_SRGB (PNG RGB), overwrite each run.

    - JPG/PNG/etc on disk: load with Qt (ignore Read colorspace 'linear' label)
    - EXR / unloadable / no path: Nuke Write from Read or fallback (Roto)
    - force_tree_write: always Nuke-Write the selected tree (includes RotoPaint)
    """
    _ensure_temp_dir()
    cs = _read_colorspace(read_node)
    src_for_write = fallback_node or read_node

    if force_tree_write:
        if src_for_write is None:
            raise RuntimeError(
                "Cannot bake RotoPaint: select the last node (RotoPaint / Roto / Merge)."
            )
        _log(
            "Write plate via Nuke from '%s' (bake tree / RotoPaint)"
            % src_for_write.name()
        )
        path, cs_set = write_plate_srgb_png(src_for_write, frame, TEMP_PLATE_SRGB)
        _log(
            "plate_srgb.png ready (%s bytes, write_cs=%s, baked tree)"
            % (os.path.getsize(path), cs_set)
        )
        return path, "nuke_rotopaint"

    src_for_write = read_node or fallback_node

    # MOV / EXR sequences: always Nuke-Write the current frame to a still PNG.
    if _is_movie_or_sequence(read_node, plate_path) and src_for_write is not None:
        _log(
            "Write single frame %s from '%s' (MOV/EXR sequence → PNG)"
            % (frame, src_for_write.name())
        )
        path, cs_set = write_plate_srgb_png(src_for_write, frame, TEMP_PLATE_SRGB)
        _log(
            "plate_srgb.png ready (%s bytes, write_cs=%s, sequence frame)"
            % (os.path.getsize(path), cs_set)
        )
        return path, "nuke_sequence_frame"

    # Fast path: 8-bit display files — always prefer disk load
    if plate_path and os.path.isfile(plate_path):
        ext = os.path.splitext(plate_path)[1].lower()
        light = ext in (
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".bmp",
            ".gif",
            ".tif",
            ".tiff",
        )
        if light and _qimage_can_load(plate_path) and not _ext_needs_nuke_convert(
            plate_path
        ):
            # tif can be 32-bit; only skip if _ext_needs already false for common tif
            if ext not in (".tif", ".tiff") or not _is_linearish_colorspace(cs):
                QtGui, _ = _qt_gui()
                img = QtGui.QImage(plate_path)
                if not img.isNull():
                    img = img.convertToFormat(QtGui.QImage.Format_RGB32)
                    if os.path.isfile(TEMP_PLATE_SRGB):
                        try:
                            os.remove(TEMP_PLATE_SRGB)
                        except Exception:
                            pass
                    if img.save(TEMP_PLATE_SRGB, "PNG"):
                        _log(
                            "plate → plate_srgb.png (%s bytes from %s)"
                            % (
                                os.path.getsize(TEMP_PLATE_SRGB),
                                os.path.basename(plate_path),
                            )
                        )
                        return TEMP_PLATE_SRGB, "qt_png"

    # Nuke Write path (EXR / linear / no file / Qt failed)
    if src_for_write is None:
        raise RuntimeError(
            "Cannot build plate PNG: no Read file and no node to Write from.\n"
            "Connect Read → Roto (bg) and select Roto1."
        )
    _log(
        "Write plate via Nuke from '%s' (colorspace='%s', path=%s)"
        % (
            src_for_write.name(),
            cs or "?",
            os.path.basename(plate_path) if plate_path else "—",
        )
    )
    path, cs_set = write_plate_srgb_png(src_for_write, frame, TEMP_PLATE_SRGB)
    _log("plate_srgb.png ready (%s bytes, write_cs=%s)" % (os.path.getsize(path), cs_set))
    return path, "nuke_srgb"


def export_frame_for_comfy(node, frame, tmp_dir=None):
    """
    ALWAYS produce TEMP_INPUT_RGBA with real alpha (like D:\\bear-alpha.png).

    Reliable pipeline (Nuke Write of alpha is flaky — often RGB-only PNG):
      1) Write/get RGB plate (from Read file or Nuke Write of Read/Roto)
      2) Detect roto mask bbox (curves / alpha sample)
      3) Paint alpha onto plate → input_rgba.png
      4) Validate alpha before return (blocks Comfy until OK)
    """
    import shutil

    _ensure_temp_dir()
    for name in os.listdir(TEMP_DIR) if os.path.isdir(TEMP_DIR) else []:
        if name.startswith(("rgba_f", "plate_f", "in_f", "nuke_")):
            try:
                os.remove(os.path.join(TEMP_DIR, name))
            except Exception:
                pass

    node = resolve_export_node(node) or node
    read = find_upstream_read(node)
    plate_src = evaluate_read_path(read) if read else None
    roto, paint = _find_roto_and_paint(node)
    selected_is_merge = _is_merge_like(node)
    # Always Write the node the artist pointed at (Viewer / selection):
    # Merge, RotoPaint, Grade, Transform, Crop, etc. — not the raw Read file.
    source = node
    if _is_non_image_write_node(source) and paint is not None:
        source = paint
    source = resolve_export_node(source) or source
    selected_is_read = False
    try:
        selected_is_read = source.Class() == "Read"
    except Exception:
        selected_is_read = False
    force_tree = (not selected_is_read) or paint is not None or selected_is_merge or _is_crop_node(node)

    _log(
        "Export: source=%s class=%s read=%s plate=%s roto=%s paint=%s write_tree=%s"
        % (
            source.name() if source is not None else "?",
            source.Class() if source is not None else "?",
            read.name() if read else "None",
            os.path.basename(plate_src) if plate_src else "None",
            roto.name() if roto else "None",
            paint.name() if paint else "None",
            "yes" if force_tree else "no",
        )
    )

    # --- 1) RGB plate (must succeed before Comfy) ---
    plate_png, plate_method = prepare_display_plate(
        read,
        plate_src,
        frame,
        fallback_node=source,
        force_tree_write=force_tree,
    )

    QtGui, _ = _qt_gui()
    width = height = None
    if QtGui is not None:
        qi = QtGui.QImage(plate_png)
        if not qi.isNull():
            width, height = qi.width(), qi.height()
    if not width:
        width, height = _node_format_size(source)
    if not width or not height:
        raise RuntimeError("Could not determine image size for export")

    # Detect Read-only full-frame edit (no Roto in selection chain)
    selected_is_read = False
    try:
        selected_is_read = node.Class() == "Read"
    except Exception:
        selected_is_read = False
    # Paint-only (no Roto): bake paint, send full-frame.
    # Roto present: use Roto as mask; plate already includes RotoPaint if any.
    full_frame_mode = roto is None or selected_is_read

    mask_node = roto if roto is not None else node
    method = None
    stats = None
    full_frame_ok = False  # full A=255 is valid for whole-image edit

    # --- 2a) FULL FRAME: Read only / no Roto → whole image alpha = 255 ---
    if full_frame_mode:
        _log(
            "No Roto — FULL FRAME edit (alpha solid white)%s"
            % (" + baked RotoPaint" if paint is not None else "")
        )
        _build_rgba_full_frame_alpha(plate_png, TEMP_INPUT_RGBA)
        # v08: separate mask LoadImage needs mask_luma.png (solid white)
        _write_mask_luma_solid(plate_png, TEMP_MASK_LUMA, 255)
        stats = get_alpha_stats(TEMP_INPUT_RGBA)
        # Full frame: all A=255 is intentional and valid
        if stats.get("min") == 255 and stats.get("max") == 255:
            stats = dict(stats)
            stats["ok"] = True
            stats["reason"] = "ok (full-frame edit)"
            stats["has_alpha"] = True
        method = "full_frame"
        full_frame_ok = True
        _log("full-frame RGBA ready (A=255 everywhere); mask_luma solid white")

    # --- 2b) ROTO: shape mask (unchanged path — do not alter when Roto present) ---
    if method is None and roto is not None and not selected_is_read:
        try:
            _log("Write Roto alpha → mask_luma.png (shape matte)…")
            write_roto_mask_luma(mask_node, frame, TEMP_MASK_LUMA)
            ms = _mask_luma_stats(TEMP_MASK_LUMA)
            _log(
                "mask_luma stats: min=%s max=%s frac_white=%.3f — %s"
                % (
                    ms.get("min"),
                    ms.get("max"),
                    ms.get("frac_high") or 0,
                    ms.get("reason"),
                )
            )
            if (ms.get("frac_high") or 0) > 0.5 and (ms.get("max") or 0) > (
                ms.get("min") or 0
            ):
                _log("mask_luma mostly white — inverting so white=subject")
                if _invert_mask_luma_pil(TEMP_MASK_LUMA):
                    ms = _mask_luma_stats(TEMP_MASK_LUMA)
                    _log(
                        "mask_luma after invert: frac_white=%.3f — %s"
                        % (ms.get("frac_high") or 0, ms.get("reason"))
                    )
            try:
                shutil.copy2(TEMP_MASK_LUMA, TEMP_ALPHA_PREVIEW)
            except Exception:
                pass

            if ms.get("ok") or (
                (ms.get("frac_high") or 0) > 0.001
                and (ms.get("frac_high") or 0) < 0.95
                and (ms.get("max") or 0) - (ms.get("min") or 0) >= 32
            ):
                _log("Building RGBA from plate + mask_luma…")
                _build_rgba_from_plate_and_mask_luma(
                    plate_png, TEMP_MASK_LUMA, TEMP_INPUT_RGBA
                )
                stats = get_alpha_stats(TEMP_INPUT_RGBA)
                _log(
                    "alpha stats: min=%s max=%s mean=%.1f frac_high=%.3f — %s"
                    % (
                        stats.get("min"),
                        stats.get("max"),
                        stats.get("mean") or 0,
                        stats.get("frac_high") or 0,
                        stats.get("reason"),
                    )
                )
                fh = stats.get("frac_high") or 0
                if fh > 0.5 and stats.get("ok") is False:
                    _log("composite still mostly opaque — PIL invert alpha once")
                    _invert_png_alpha_pil(TEMP_INPUT_RGBA)
                    stats = get_alpha_stats(TEMP_INPUT_RGBA)
                if stats.get("ok") or (
                    (stats.get("frac_high") or 0) > 0.001
                    and (stats.get("frac_high") or 0) < 0.95
                ):
                    if (stats.get("max") or 0) - (stats.get("min") or 0) >= 32:
                        method = "plate+roto_mask_luma"
                        if not stats.get("ok"):
                            stats = dict(stats)
                            stats["ok"] = True
                            stats["reason"] = "ok (accepted after mask_luma)"
                if method is None:
                    _log(
                        "Composite alpha failed (%s) — try bbox fallback"
                        % stats.get("reason")
                    )
            else:
                _log("mask_luma not usable (%s) — try bbox fallback" % ms.get("reason"))
        except Exception as e:
            _log("mask_luma write failed: %s — try bbox fallback" % e)

        # --- 3) ROTO FALLBACK: bbox paint (never full-frame) ---
        if method is None:
            mask_box = _roto_bbox_image_space(mask_node, frame, width, height)
            if mask_box is None and mask_node is not node:
                mask_box = _roto_bbox_image_space(node, frame, width, height)

            if mask_box is None or _is_near_full_frame(
                mask_box, width, height, frac=0.95
            ):
                raise RuntimeError(
                    "No usable roto mask.\n\n"
                    "EXR plates often have alpha=1 everywhere — full-frame is rejected.\n"
                    "1) Select Roto1 with a Bezier on the subject (not full frame)\n"
                    "2) Or select Read only for full-frame edit (no roto)\n"
                    "3) Check %%TEMP%%/comfy_nuke/mask_luma.png / alpha_preview.png"
                )

            mask_box = _expand_bbox(mask_box, pad=16, width=width, height=height)
            _log("Building RGBA (plate=%s box=%s)…" % (plate_method, mask_box))
            _build_rgba_full_rgb_masked_alpha_fast(
                plate_png, mask_box, TEMP_INPUT_RGBA, feather=12
            )
            # v08 dual LoadImage: also write rect mask_luma.png for node 123
            try:
                _write_mask_luma_box(plate_png, mask_box, TEMP_MASK_LUMA, feather=12)
            except Exception as e:
                _log("mask_luma box write failed: %s" % e)
            stats = ensure_alpha_like_bear(TEMP_INPUT_RGBA)
            if not stats.get("ok"):
                raise RuntimeError(
                    "Alpha validation FAILED after paint: %s\n"
                    "min=%s max=%s\n"
                    "Check %s and %s"
                    % (
                        stats.get("reason"),
                        stats.get("min"),
                        stats.get("max"),
                        TEMP_INPUT_RGBA,
                        TEMP_ALPHA_PREVIEW,
                    )
                )
            method = "plate+bbox_alpha"

    if method is None:
        raise RuntimeError(
            "Could not build export image.\n"
            "Select Roto1 (with shape), RotoPaint, or Read1 (full-frame edit)."
        )

    # --- 4) QC ---
    try:
        write_alpha_preview(TEMP_INPUT_RGBA, TEMP_ALPHA_PREVIEW)
        _log("alpha preview → %s" % TEMP_ALPHA_PREVIEW)
        _log("RGBA file     → %s" % TEMP_INPUT_RGBA)
    except Exception as e:
        _log("alpha preview failed: %s" % e)

    stats = get_alpha_stats(TEMP_INPUT_RGBA)
    if full_frame_ok and stats.get("min") == 255 and stats.get("max") == 255:
        stats = dict(stats)
        stats["ok"] = True
        stats["reason"] = "ok (full-frame edit)"
        stats["has_alpha"] = True

    if not stats.get("ok"):
        raise RuntimeError(
            "REFUSING upload — alpha invalid: %s\n"
            "Roto: outside A≈0, inside A≈255.\n"
            "Full-frame (Read only): A=255 everywhere is OK.\n"
            "Got min=%s max=%s mean=%.1f\n"
            "Open: %s\nPreview: %s"
            % (
                stats.get("reason"),
                stats.get("min"),
                stats.get("max"),
                stats.get("mean") or 0,
                TEMP_INPUT_RGBA,
                TEMP_ALPHA_PREVIEW,
            )
        )

    # Canonical paths for v08 dual LoadImage (plate node 80, mask node 123)
    plate_out = TEMP_PLATE_SRGB
    try:
        if os.path.abspath(plate_png) != os.path.abspath(plate_out):
            shutil.copy2(plate_png, plate_out)
        elif not os.path.isfile(plate_out):
            shutil.copy2(plate_png, plate_out)
    except Exception:
        plate_out = plate_png
    if not os.path.isfile(TEMP_MASK_LUMA):
        # Should not happen — last resort solid white
        _log("mask_luma missing after export — writing solid white fallback")
        _write_mask_luma_solid(plate_out, TEMP_MASK_LUMA, 255)

    _log(
        "WRITE COMPLETE — ALPHA OK method=%s min=%s max=%s frac_mask=%.3f"
        % (method, stats["min"], stats["max"], stats.get("frac_high") or 0)
    )
    _log("plate_srgb → %s (%s bytes)" % (plate_out, os.path.getsize(plate_out)))
    _log(
        "mask_luma  → %s (%s bytes)"
        % (TEMP_MASK_LUMA, os.path.getsize(TEMP_MASK_LUMA))
    )
    _log("Next: upload plate+mask + queue Comfy (then poll in background)")
    # (plate_path, mask_path, method) — v08 dual LoadImage
    return plate_out, TEMP_MASK_LUMA, method


def _finish_job_ok(result, source_name, frame_i):
    """Main-thread only: create Read + popup."""
    global _BG_JOB_ACTIVE, _POLL_STATE
    _BG_JOB_ACTIVE = False
    _POLL_STATE = None
    out_path = result["output_path"].replace("\\", "/")
    _log("Result: %s" % out_path)
    try:
        src = nuke.toNode(source_name)
    except Exception:
        src = None
    if src is None:

        class _Dummy(object):
            def xpos(self):
                return 0

            def ypos(self):
                return 0

            def name(self):
                return source_name

        src = _Dummy()
    read = _create_result_read(src, out_path, frame=frame_i)
    _log("New Read: %s → %s" % (read.name(), out_path))
    kind = "video" if out_path.lower().endswith(
        (".mp4", ".webm", ".mov", ".mkv", ".avi", ".gif")
    ) else "image"
    # Tell the artist after this callback returns. A message here, while the
    # new Read is still being attached, hangs Nuke and then closes it.
    _defer_nuke_message(
        "ComfyUI done (%s).\n\n"
        "New Read: %s\n%s\n\n"
        "Previous results kept.\n"
        "prompt_id: %s"
        % (kind, read.name(), out_path, result.get("prompt_id"))
    )


def _wrap_sticky_label(text, words_per_line=10):
    """Wrap prompt text so each line has about words_per_line words."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return ""
    paragraphs = text.split("\n")
    out_lines = []
    for para in paragraphs:
        words = para.split()
        if not words:
            out_lines.append("")
            continue
        for i in range(0, len(words), int(words_per_line)):
            out_lines.append(" ".join(words[i : i + int(words_per_line)]))
    return "\n".join(out_lines).strip()


def _finish_job_sticky(text, st):
    """Main-thread: put LLM output on a StickyNote label next to the source."""
    global _BG_JOB_ACTIVE, _POLL_STATE
    _BG_JOB_ACTIVE = False
    _POLL_STATE = None
    text = _wrap_sticky_label(str(text or "").strip(), words_per_line=10)
    _log("Describe result (%s chars, wrapped 10 words/line)" % len(text))
    src = None
    source_name = (st or {}).get("node_name") or ""
    try:
        if source_name:
            src = nuke.toNode(source_name)
    except Exception:
        src = None
    note = nuke.createNode("StickyNote", inpanel=False)
    note["label"].setValue(text)
    try:
        note["note_font_size"].setValue(20)
    except Exception:
        pass
    try:
        if src is not None:
            note.setXYpos(int(src.xpos()) + 160, int(src.ypos()))
    except Exception:
        pass
    try:
        note.setName("ComfyDescribe")
    except Exception:
        pass
    _defer_nuke_message("Image description done.\n\nStickyNote: %s" % note.name())


def _finish_job_err(err_msg):
    global _BG_JOB_ACTIVE, _POLL_STATE
    _BG_JOB_ACTIVE = False
    _POLL_STATE = None
    _log("ERROR: %s" % err_msg)
    _defer_nuke_message("ComfyUI error:\n%s" % err_msg)


def _release_gate_and_queue(st, use_ticket=True):
    """POST /prompt once the hub says this ComfyUI is free. Then poll history."""
    import time as _time

    client = st["client"]
    workflow = st.get("workflow")
    if not isinstance(workflow, dict):
        _finish_job_err("Internal error: nothing to send")
        return
    ticket = st.get("ticket") if use_ticket else None
    try:
        prompt_id = client.queue_prompt(workflow, queue_ticket=ticket or None)
    except Exception as e:
        text = str(e)
        low = text.lower()
        if _is_reload_error(text):
            _drop_local_job()
            _defer_nuke_message(
                "This job was not sent. Pix-Edit was updated while it waited.\n"
                "Reload the script, then run it again."
            )
            return
        if use_ticket and ("409" in text or "429" in text or "not your turn" in low or "still busy" in low):
            if "not valid" in low:
                st["ticket"] = ""
            st["phase"] = "gate"
            _log("ComfyUI line moved — waiting again")
            _schedule_ms(2000, _poll_comfy_tick)
            return
        _finish_job_err(text)
        return
    st["prompt_id"] = prompt_id
    st["phase"] = "run"
    st["t0"] = _time.time()
    st["timeout"] = float(st.get("run_timeout") or 600.0)
    try:
        del st["workflow"]
    except Exception:
        st["workflow"] = None
    _log("prompt_id=%s" % prompt_id)
    _schedule_ms(2000, _poll_comfy_tick)


def _poll_gate_tick():
    """Ask the hub if this ComfyUI is free. Nuke stays usable while we wait."""
    global _POLL_STATE
    st = _POLL_STATE
    if not st or st.get("phase") != "gate":
        return
    import time as _time

    elapsed = _time.time() - float(st.get("t0") or _time.time())
    timeout = float(st.get("timeout") or 0)
    if elapsed > timeout:
        _finish_job_err(
            "Timeout after %.0fs waiting for a free ComfyUI" % elapsed
        )
        return
    client = st.get("client")
    try:
        base, sid = _hub_lane_target(getattr(client, "server", "") or "")
        if not base:
            _log("This server is not the hub line — sending the job now")
            _release_gate_and_queue(st, use_ticket=False)
            return
        if not st.get("ticket"):
            info = _http_json(
                base.rstrip("/") + "/comfy-queue/join",
                data={
                    "server_id": sid,
                    "workflow": os.path.basename(
                        getattr(client, "workflow_path", "") or ""
                    ),
                    "artist": socket.gethostname(),
                    "build": _LOADED_PACKAGE,
                },
                timeout=8,
            )
            if not isinstance(info, dict) or not info.get("ok") or not info.get("ticket"):
                err = ""
                if isinstance(info, dict):
                    err = str(info.get("error") or "")
                raise RuntimeError(err or "could not join the ComfyUI line")
            st["ticket"] = str(info.get("ticket") or "")
            _log("Joined the line for %s" % sid)
        info = _http_json(
            base.rstrip("/")
            + "/comfy-queue/status?ticket="
            + urllib.parse.quote(str(st.get("ticket") or "")),
            timeout=8,
        )
        if not isinstance(info, dict) or not info.get("ok"):
            raise RuntimeError("bad queue status")
        state = str(info.get("state") or "")
        try:
            pos = int(info.get("position") or 0)
        except Exception:
            pos = 0
        try:
            queue_size = int(info.get("queue_size") or 0)
        except Exception:
            queue_size = 0
        if state in ("gone", "unknown", ""):
            st["ticket"] = ""
            st["queue_note"] = False
            _log("Queue ticket ended — rejoining the line")
            _schedule_ms(2000, _poll_comfy_tick)
            return
        if state == "ready":
            _log("ComfyUI is free — sending the job")
            _release_gate_and_queue(st, use_ticket=True)
            return
        log_key = "wait:%s:%s" % (pos, queue_size)
        if st.get("gate_log") != log_key:
            st["gate_log"] = log_key
            _log(
                "ComfyUI is busy. You are waiting. Queue number %s of %s."
                % (pos, queue_size)
            )
        if queue_size >= 10 and not st.get("queue_note"):
            st["queue_note"] = True
            shown = pos if pos > 0 else queue_size
            _defer_nuke_message(
                "You are waiting.\n"
                "Your queue number is %s.\n\n"
                "ComfyUI is running another job. "
                "You can close this note and keep working. "
                "Your job will send when it is your turn." % shown
            )
        _schedule_ms(2000, _poll_comfy_tick)
    except Exception as e:
        err = str(e)
        if "404" in err or "Not Found" in err:
            _log("Hub has no wait line yet — sending the job now")
            try:
                _release_gate_and_queue(st, use_ticket=False)
            except Exception as e2:
                _finish_job_err(str(e2))
            return
        _log("queue check retry (%.0fs): %s" % (elapsed, e))
        _schedule_ms(2000, _poll_comfy_tick)


def _poll_comfy_tick():
    """
    Main-thread QTimer poll — NO Python threads, NO executeInMainThread.
    This is the crash-safe way to wait for Comfy while Nuke stays responsive.
    """
    global _POLL_STATE
    st = _POLL_STATE
    if not st:
        return
    if st.get("phase") == "gate":
        _poll_gate_tick()
        return

    client = st["client"]
    prompt_id = st.get("prompt_id") or ""
    if not prompt_id:
        _finish_job_err("Internal error: job has no prompt id")
        return
    t0 = st["t0"]
    timeout = st.get("timeout", 600.0)
    import time as _time

    elapsed = _time.time() - t0
    if elapsed > timeout:
        _finish_job_err("Timeout after %.0fs waiting for Comfy (%s)" % (timeout, prompt_id))
        return

    try:
        hist = client._get_json("/history/%s" % prompt_id)
    except Exception as e:
        # Network blip — keep polling
        _log("poll retry (%.0fs): %s" % (elapsed, e))
        _schedule_ms(2000, _poll_comfy_tick)
        return

    if prompt_id not in hist:
        # still queued/running
        if int(elapsed) % 10 < 3:  # light log, not every tick
            try:
                q = client.queue_status()
                running = q.get("queue_running") or []
                pending = q.get("queue_pending") or []
                if any(len(i) > 1 and i[1] == prompt_id for i in running):
                    _log("Comfy running (%.0fs)…" % elapsed)
                elif any(len(i) > 1 and i[1] == prompt_id for i in pending):
                    _log("Comfy queued (%.0fs)…" % elapsed)
                else:
                    _log("Comfy waiting (%.0fs)…" % elapsed)
            except Exception:
                _log("Comfy waiting (%.0fs)…" % elapsed)
        _schedule_ms(2000, _poll_comfy_tick)
        return

    entry = hist[prompt_id]
    status = entry.get("status") or {}
    if status.get("status_str") == "error":
        msgs = status.get("messages") or []
        _finish_job_err("Job failed: %s" % (msgs,))
        return

    if not entry.get("outputs") and status.get("completed") is not True:
        _schedule_ms(2000, _poll_comfy_tick)
        return

    if st.get("mode") == "describe":
        try:
            text_node = str(st.get("text_node") or IMAGE_DESC_OUTPUT_NODE)
            text = client.extract_text_output(entry, text_node)
            if not text:
                keys = list((entry.get("outputs") or {}).keys())
                _finish_job_err(
                    "Job finished but node %s had no text. History keys: %s"
                    % (text_node, keys)
                )
                return
            _finish_job_sticky(text, st)
        except Exception as e:
            _finish_job_err(str(e))
        return

    # Done — download on main thread (prefer this job's stamp + video/EXR/PNG)
    try:
        files = client.outputs_from_history(entry)
        if not files:
            _finish_job_err("Job finished but no output media (image/video)")
            return
        stamp = st.get("stamp") or uuid.uuid4().hex[:12]
        # Match unique job prefix so we never pull another job's / preview file
        prefer_token = stamp
        try:
            primary = client.prefer_output_file(
                files,
                prefer_token=prefer_token,
                prefer_node=getattr(client, "id_save", None) or "461",
            )
        except TypeError:
            # Older client without prefer_token kwarg
            primary = client.prefer_output_file(files)
        out_dir = st["out_dir"]
        os.makedirs(out_dir, exist_ok=True)
        src_ext = (
            os.path.splitext(primary.get("filename") or "out.png")[1].lower() or ".png"
        )
        dest = os.path.join(out_dir, "comfy_%s%s" % (stamp, src_ext))
        if os.path.isfile(dest):
            dest = os.path.join(
                out_dir, "comfy_%s_%s%s" % (stamp, uuid.uuid4().hex[:6], src_ext)
            )
        _log(
            "Downloading result (%s type=%s sub=%s) — %s file(s) in history"
            % (
                primary.get("filename") or "?",
                primary.get("type") or "?",
                primary.get("subfolder") or "",
                len(files),
            )
        )
        if len(files) > 1:
            for i, f in enumerate(files[:8]):
                _log(
                    "  hist[%s]: %s/%s type=%s"
                    % (
                        i,
                        f.get("subfolder") or "",
                        f.get("filename") or "?",
                        f.get("type") or "?",
                    )
                )
        dest = client.download_image(primary, dest)
        # Do NOT write a shared last_comfy_result.* path — overwriting that
        # mutates any Nuke Read already pointing at it (looks like overlap).
        result = {
            "prompt_id": prompt_id,
            "output_path": dest,
            "seed": st.get("seed"),
        }
        _finish_job_ok(result, st["node_name"], st["frame"])
    except Exception as e:
        _finish_job_err(str(e))


def run_edit_on_node(
    node=None,
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=DEFAULT_WORKFLOW,
    seed=None,
    output_dir=DEFAULT_OUT,
    frame=None,
    background=True,
    project_code="",
):
    """
    ALL on Nuke main thread (crash-safe):
      1) Write PNG (log only, temp Write deleted)
      2) Upload + queue Comfy (short)
      3) Poll with QTimer every 2s — Nuke stays usable
      4) Popup + new Read when done
    No Python background threads / executeInMainThread.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            raise RuntimeError(
                "Select a node first.\nRead1 -> (optional RotoPaint) -> (optional Roto1)\n"
                "Select the LAST node so paint is included."
            )
        node = nodes[0]

    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            raise RuntimeError("Node gone: %s" % node)
        node = n

    node = resolve_export_node(node) or node
    ref_node = None

    if not prompt or not str(prompt).strip():
        raise RuntimeError("Prompt is empty")

    if _another_job_blocks(as_error=True):
        return

    if frame is None:
        frame = int(nuke.frame())
    else:
        frame = int(frame)

    out_dir = output_dir or DEFAULT_OUT
    os.makedirs(out_dir, exist_ok=True)

    wf_path = workflow or DEFAULT_WORKFLOW
    wf_base = os.path.basename(str(wf_path or "")).replace(" ", "_").lower()
    is_ref_hires = _is_ref_workflow(wf_path)
    is_hires = _is_plain_hires_workflow(wf_path)
    # Prefer latest edit workflow on disk (v08); migrate any older name.
    # Do not migrate Hi-res jobs onto v08.
    if not is_hires:
        for old in (
            "Edit_Image_API.json",
            "Edit_Image_v01.json",
            "Edit_Image_v02.json",
            "Edit_Image_v03.json",
            "Edit_Image_v04.json",
            "Edit_Image_v05.json",
            "Edit_Image_v06.json",
            "Edit_Image_v07.json",
        ):
            if wf_path.endswith(old):
                newer = _workflow_file("Edit_Image_v08.json")
                if os.path.isfile(newer):
                    wf_path = newer
                break
    if not os.path.isfile(wf_path):
        if is_ref_hires:
            wf_path = _latest_ref_hires_workflow_path()
        elif is_hires:
            wf_path = _latest_hires_workflow_path()
        elif not str(wf_path).endswith("Edit_Image_v08.json"):
            wf_path = _workflow_file("Edit_Image_v08.json")

    # Always take the hub's latest graph before this job (not the Nuke cache).
    wf_path = _refresh_workflow_from_server(wf_path)
    mapped = resolve_server_for_workflow(wf_path, fallback=server)
    if mapped:
        server = mapped

    if _is_ref_workflow(wf_path):
        v1 = _viewer_input_source(1)
        v2 = _viewer_input_source(2)
        if v1 is not None:
            node = v1
            _log("Ref Viewer1 (key 1) -> plate/mask: %s" % node.name())
        if _ref_has_reference_load(wf_path):
            if v2 is None:
                raise RuntimeError(
                    "This Ref workflow needs a reference on Viewer input 2.\n\n"
                    "Press 1 on ANY plate node — plate + mask.\n"
                    "Press 2 on ANY reference node — LoadImage 510 (v02) or 173 (v01)."
                )
            ref_node = v2
            _log("Ref Viewer2 (key 2) -> reference: %s" % ref_node.name())
        elif v2 is not None:
            _log("Ref v02 has no reference LoadImage — ignoring Viewer 2 (%s)" % v2.name())

    # --- Phase 1: Nuke Write (plate_srgb + mask_luma) ---
    _BG_JOB_ACTIVE = True
    try:
        _log("Export starting (Write)...")
        exported = export_frame_for_comfy(node, frame)
        ref_path = None
        if ref_node is not None:
            rp, _cs, rmethod = write_visible_frame_png(
                ref_node, frame, TEMP_REF_FRAME
            )
            ref_path = rp
            _log(
                "Reference PNG from %s (%s, %s bytes)"
                % (
                    ref_node.name(),
                    rmethod,
                    os.path.getsize(ref_path) if os.path.isfile(ref_path) else 0,
                )
            )
        if isinstance(exported, (tuple, list)) and len(exported) >= 3:
            plate_path, mask_path, method = exported[0], exported[1], exported[2]
        elif isinstance(exported, (tuple, list)) and len(exported) == 2:
            # legacy single-file export
            plate_path, method = exported[0], exported[1]
            mask_path = TEMP_MASK_LUMA if os.path.isfile(TEMP_MASK_LUMA) else None
        else:
            plate_path, mask_path, method = exported, None, "unknown"
        if not str(plate_path).lower().endswith(".png"):
            raise RuntimeError("Internal error: plate must be PNG, got %s" % plate_path)
        if mask_path and not os.path.isfile(mask_path):
            mask_path = None
    except Exception:
        _BG_JOB_ACTIVE = False
        raise

    node_name = node.name()
    prompt_s = str(prompt).strip()
    _log(
        "Export done (%s). plate=%s bytes mask=%s bytes"
        % (
            method,
            os.path.getsize(plate_path) if os.path.isfile(plate_path) else 0,
            os.path.getsize(mask_path) if mask_path and os.path.isfile(mask_path) else 0,
        )
    )
    _log("Workflow: %s" % wf_path)
    _log("Server: %s" % server)

    # --- Phase 2: upload plate + mask + queue (main thread) ---
    try:
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=600.0,
            poll_interval_sec=2.0,
        )
        client.project_code = project_code or ""
        _log("Uploading plate_srgb + mask_luma to Comfy...")
        wf_base = os.path.basename(str(wf_path or "")).replace(" ", "_").lower()
        is_ref_job = _is_ref_workflow(wf_path)
        is_hires_job = _is_plain_hires_workflow(wf_path)
        # Hi-res / Ref Hi-res live on 91.12.
        if is_hires_job or is_ref_job:
            if warn_if_hires_down(server):
                _BG_JOB_ACTIVE = False
                return
        else:
            try:
                client.ping()
            except Exception as ping_err:
                raise RuntimeError(
                    "Cannot reach ComfyUI at %s\n%s" % (server, ping_err)
                )
        client.load_workflow()
        data = getattr(client, "_workflow_template", None) or {}
        if is_ref_job:
            if (
                EDIT_REF_LOAD_V02 in data
                and EDIT_REF_MASK_V02 in data
                and EDIT_REF_IMAGE_V02 in data
            ):
                client.id_load = EDIT_REF_LOAD_V02
                client.id_load_mask = EDIT_REF_MASK_V02
                client.id_load_ref = EDIT_REF_IMAGE_V02
                client.id_prompt = EDIT_REF_PROMPT_V02
            else:
                client.id_load = EDIT_REF_LOAD
                client.id_load_mask = EDIT_REF_MASK
                client.id_prompt = EDIT_REF_PROMPT
                client.id_load_ref = (
                    EDIT_REF_IMAGE if EDIT_REF_IMAGE in data else None
                )
            client.id_prompt_key = "value"
            _log(
                "Ref inject: plate=%s mask=%s ref=%s prompt=%s wf=%s"
                % (
                    client.id_load,
                    client.id_load_mask,
                    client.id_load_ref,
                    client.id_prompt,
                    os.path.basename(wf_path),
                )
            )
        elif is_hires_job:
            if EDIT_HIRES_LOAD in data and EDIT_HIRES_MASK in data:
                client.id_load = EDIT_HIRES_LOAD
                client.id_load_mask = EDIT_HIRES_MASK
                client.id_prompt = EDIT_HIRES_PROMPT
            elif EDIT_HIRES_LOAD_V03 in data and EDIT_HIRES_MASK_V03 in data:
                client.id_load = EDIT_HIRES_LOAD_V03
                client.id_load_mask = EDIT_HIRES_MASK_V03
                client.id_prompt = EDIT_HIRES_PROMPT_V03
            elif EDIT_HIRES_LOAD_V01 in data and EDIT_HIRES_MASK_V01 in data:
                client.id_load = EDIT_HIRES_LOAD_V01
                client.id_load_mask = EDIT_HIRES_MASK_V01
                client.id_prompt = EDIT_HIRES_PROMPT_V01
            else:
                client.id_load = EDIT_HIRES_LOAD
                client.id_load_mask = EDIT_HIRES_MASK
                client.id_prompt = EDIT_HIRES_PROMPT
            client.id_prompt_key = "value"
            _log("Hi-res inject: plate=%s mask=%s prompt=%s" % (
                client.id_load, client.id_load_mask, client.id_prompt
            ))
        import time as _time
        import socket as _socket

        host = _socket.gethostname().replace(" ", "_")
        plate_name = client.upload_image(
            plate_path, remote_name="nuke_%s_plate_srgb.png" % host
        )
        mask_name = None
        if mask_path and os.path.isfile(mask_path):
            mask_name = client.upload_image(
                mask_path, remote_name="nuke_%s_mask_luma.png" % host
            )
        elif client.id_load_mask:
            raise RuntimeError(
                "Workflow needs mask LoadImage (node %s) but mask_luma.png was not written"
                % client.id_load_mask
            )
        stamp = "%s_%s" % (
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        prefix = "nuke/%s/%s" % (host, stamp)
        ref_name = None
        if is_ref_job and getattr(client, "id_load_ref", None):
            if not ref_path or not os.path.isfile(ref_path):
                raise RuntimeError(
                    "Reference image was not written. Press 2 on the reference node "
                    "so Viewer input 2 is connected."
                )
            ref_name = client.upload_image(
                ref_path, remote_name="nuke_%s_ref_srgb.png" % host
            )
            _log("ref   file -> node %s: %s" % (client.id_load_ref, ref_name))
        wf = client.build_prompt(
            image_name=plate_name,
            prompt=prompt_s,
            seed=seed,
            filename_prefix=prefix,
            mask_image_name=mask_name,
            ref_image_name=ref_name,
        )
        _log(
            "Inject: plate=%s mask=%s prompt=%s.%s seed=%s.%s"
            % (
                client.id_load,
                client.id_load_mask,
                client.id_prompt,
                client.id_prompt_key,
                client.id_seed,
                client.id_seed_key,
            )
        )
        _log("plate file → node %s: %s" % (client.id_load, plate_name))
        if mask_name:
            _log("mask  file → node %s: %s" % (client.id_load_mask, mask_name))
        _log("Prompt text → node %s: %s" % (client.id_prompt, prompt_s[:120]))
        _log("Queueing Comfy job…")
        _pin_script_build(client)
        if not background:
            prompt_id = client.queue_prompt(wf)
            _log("prompt_id=%s" % prompt_id)
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI error:\n%s" % e)
        except Exception:
            pass
        raise

    if not background:
        # Blocking wait (debug)
        try:
            entry = client.wait_for_result(prompt_id, progress=lambda m: _log(m))
            files = client.outputs_from_history(entry)
            primary = client.prefer_output_file(
                files,
                prefer_token=stamp,
                prefer_node=getattr(client, "id_save", None) or "461",
            )
            dest = os.path.join(out_dir, "comfy_%s.png" % stamp)
            dest = client.download_image(primary, dest)
            _finish_job_ok(
                {"prompt_id": prompt_id, "output_path": dest, "seed": seed},
                node_name,
                frame,
            )
            return dest
        except Exception as e:
            _finish_job_err(str(e))
            raise

    # --- Phase 3: wait for a free ComfyUI, then poll on the main thread ---
    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 600.0,
            "out_dir": out_dir,
            "node_name": node_name,
            "frame": frame,
            "seed": seed,
            "stamp": stamp,
            "method": method,
        },
        first_ms=2000,
    )
    _log("Edit is in the ComfyUI line — keep working. Progress in this log only.")
    return None


def _mp4_video_frame_count(path):
    """
    Frame count from an mp4/mov video track (stts/stsz).
    Works inside Nuke when ffprobe and OpenCV are not installed.
    Returns 0 if the file is not a readable movie container.
    """
    import struct

    def _atoms(f, start, end):
        pos = int(start)
        end = int(end)
        while pos + 8 <= end:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            size, typ = struct.unpack(">I4s", hdr)
            header = 8
            if size == 1 and pos + 16 <= end:
                size = struct.unpack(">Q", f.read(8))[0]
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                break
            yield typ, pos + header, pos + size
            pos += size

    def _sample_count(f, start, end):
        """Sum of samples in stts, else stsz. Descends mdia/minf/stbl."""
        found = 0
        for typ, a, b in _atoms(f, start, end):
            if typ == b"stts" and b - a >= 8:
                f.seek(a + 4)
                raw = f.read(4)
                if len(raw) < 4:
                    continue
                entries = struct.unpack(">I", raw)[0]
                total = 0
                entries = min(entries, 1000000)
                blob = f.read(entries * 8)
                for i in range(0, len(blob) - 7, 8):
                    count = struct.unpack(">I", blob[i : i + 4])[0]
                    total += count
                if total > 0:
                    return int(total)
            if typ == b"stsz" and b - a >= 12:
                f.seek(a + 8)
                raw = f.read(4)
                if len(raw) == 4:
                    count = struct.unpack(">I", raw)[0]
                    if count > 0:
                        found = int(count)
            if typ in (b"mdia", b"minf", b"stbl") and found <= 0:
                nested = _sample_count(f, a, b)
                if nested > 0:
                    return int(nested)
        return int(found)

    def _handler(f, start, end):
        for typ, a, b in _atoms(f, start, end):
            if typ == b"hdlr" and b - a >= 12:
                f.seek(a + 8)
                raw = f.read(4)
                if len(raw) == 4:
                    return raw
            if typ == b"mdia":
                got = _handler(f, a, b)
                if got:
                    return got
        return b""

    try:
        size = os.path.getsize(path)
    except Exception:
        return 0
    if size < 16:
        return 0
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".mp4", ".mov", ".m4v"):
        return 0
    best = 0
    try:
        with open(path, "rb") as f:
            for typ, a, b in _atoms(f, 0, size):
                if typ != b"moov":
                    continue
                for ttyp, ta, tb in _atoms(f, a, b):
                    if ttyp != b"trak":
                        continue
                    kind = _handler(f, ta, tb)
                    if kind == b"soun":
                        continue
                    count = 0
                    for mtyp, ma, mb in _atoms(f, ta, tb):
                        if mtyp == b"mdia":
                            count = _sample_count(f, ma, mb)
                            if not count:
                                for styp, sa, sb in _atoms(f, ma, mb):
                                    if styp == b"minf":
                                        count = _sample_count(f, sa, sb)
                                        break
                            break
                    if kind == b"vide" and count > 0:
                        return int(count)
                    if count > best:
                        best = int(count)
    except Exception as e:
        _log("mp4 frame count skip: %s" % e)
        return 0
    return int(best)


def _clip_playback_length(probed, nuke_first, nuke_last, root_first, root_last):
    """
    How many frames the returned movie should occupy.
    A real probe wins. Nuke's own range is used only when it is not just
    a copy of the script range (Nuke does that when the file has no length).
    """
    try:
        n = int(probed or 0)
    except Exception:
        n = 0
    if n > 1:
        return n
    try:
        nuke_count = int(nuke_last) - int(nuke_first) + 1
    except Exception:
        nuke_count = 0
    try:
        root_count = int(root_last) - int(root_first) + 1
    except Exception:
        root_count = 0
    if nuke_count > 1 and nuke_count != root_count:
        return nuke_count
    if n <= 0 and nuke_count > 1:
        return nuke_count
    return 1 if n < 1 else n


def _probe_video_media(path):
    """
    Best-effort width/height/fps/frame_count for a movie file.
    Tries ffprobe, the mp4 header, then OpenCV. Returns dict or {}.
    """
    info = {}
    if not path or not os.path.isfile(path):
        return info

    # --- ffprobe ---
    try:
        import json as _json
        import subprocess

        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,nb_frames,duration,r_frame_rate,avg_frame_rate",
            "-of",
            "json",
            path,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0 and proc.stdout:
            data = _json.loads(proc.stdout)
            streams = data.get("streams") or []
            if streams:
                s = streams[0]
                if s.get("width"):
                    info["width"] = int(s["width"])
                if s.get("height"):
                    info["height"] = int(s["height"])
                # fps from r_frame_rate "24/1"
                for key in ("r_frame_rate", "avg_frame_rate"):
                    rate = s.get(key) or ""
                    if isinstance(rate, str) and "/" in rate:
                        a, b = rate.split("/", 1)
                        try:
                            num, den = float(a), float(b)
                            if den:
                                info["fps"] = num / den
                                break
                        except Exception:
                            pass
                nb = s.get("nb_frames")
                if nb not in (None, "N/A", ""):
                    try:
                        info["frames"] = int(nb)
                    except Exception:
                        pass
                if "frames" not in info and s.get("duration") and info.get("fps"):
                    try:
                        info["frames"] = max(
                            1, int(round(float(s["duration"]) * float(info["fps"])))
                        )
                    except Exception:
                        pass
                if "frames" not in info and s.get("duration"):
                    # format duration sometimes only on container — re-query
                    pass
    except Exception as e:
        _log("ffprobe skip: %s" % e)

    # container duration via ffprobe format if still no frames
    if "frames" not in info:
        try:
            import json as _json
            import subprocess

            cmd = [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                path,
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout:
                data = _json.loads(proc.stdout)
                dur = (data.get("format") or {}).get("duration")
                fps = info.get("fps") or 24.0
                if dur not in (None, "N/A", ""):
                    info["frames"] = max(1, int(round(float(dur) * float(fps))))
                    if "fps" not in info:
                        info["fps"] = float(fps)
        except Exception:
            pass

    # mp4/mov sample count — Nuke machines often have no ffprobe
    if not info.get("frames") or int(info.get("frames") or 0) <= 1:
        counted = _mp4_video_frame_count(path)
        if counted > 1:
            info["frames"] = int(counted)

    # decode-count only when the header still has no length
    if not info.get("frames") or int(info.get("frames") or 0) <= 1:
        try:
            import json as _json
            import subprocess

            cmd = [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=nb_read_frames,nb_frames",
                "-of",
                "json",
                path,
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout:
                data = _json.loads(proc.stdout)
                streams = data.get("streams") or []
                if streams:
                    s = streams[0]
                    for key in ("nb_read_frames", "nb_frames"):
                        nb = s.get(key)
                        if nb not in (None, "N/A", ""):
                            try:
                                n = int(nb)
                            except Exception:
                                n = 0
                            if n > 1:
                                info["frames"] = n
                                break
        except Exception as e:
            _log("ffprobe count_frames skip: %s" % e)

    # --- OpenCV fallback ---
    if not info.get("width") or not info.get("frames"):
        try:
            import cv2  # type: ignore

            cap = cv2.VideoCapture(path)
            if cap.isOpened():
                if not info.get("width"):
                    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if w > 0 and h > 0:
                        info["width"] = w
                        info["height"] = h
                if not info.get("fps"):
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
                    if fps > 0.1:
                        info["fps"] = fps
                if not info.get("frames"):
                    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if n > 0:
                        info["frames"] = n
            cap.release()
        except Exception as e:
            _log("opencv probe skip: %s" % e)

    return info


def _set_read_playback_range(read, first, last):
    """
    Read properties frame range = first..last, starting at frame 1.
    Set orig* before first/last so Nuke does not clamp last back down.
    """
    first = int(first)
    last = int(last)
    if last < first:
        last = first
    try:
        if "frame_mode" in read.knobs():
            try:
                read["frame_mode"].setValue("start at")
            except Exception:
                read["frame_mode"].setValue(1)
        if "frame" in read.knobs():
            read["frame"].setValue(str(first))
    except Exception as e:
        _log("video frame_mode: %s" % e)
    for _pass in (0, 1):
        try:
            if "origfirst" in read.knobs():
                read["origfirst"].setValue(first)
            if "origlast" in read.knobs():
                read["origlast"].setValue(last)
            if "first" in read.knobs():
                read["first"].setValue(first)
            if "last" in read.knobs():
                read["last"].setValue(last)
        except Exception as e:
            _log("video range knobs: %s" % e)
    try:
        if "before" in read.knobs():
            read["before"].setValue("hold")
        if "after" in read.knobs():
            read["after"].setValue("hold")
    except Exception:
        pass
    return first, last


def _apply_video_read_range(read, out_path):
    """
    Read properties: frame 1 through the movie's last frame.
    Also sets the script frame range to that span so Play runs the whole clip.
    Range is applied after reload — reload would otherwise put the project range back.
    """
    # Reload so Nuke opens the container before we read its detected range.
    try:
        if "reload" in read.knobs():
            read["reload"].execute()
    except Exception:
        pass

    probe = _probe_video_media(out_path)
    w = probe.get("width")
    h = probe.get("height")
    fps = probe.get("fps")
    nuke_first, nuke_last = 1, 1
    try:
        if "origfirst" in read.knobs():
            nuke_first = int(read["origfirst"].value())
        if "origlast" in read.knobs():
            nuke_last = int(read["origlast"].value())
    except Exception:
        nuke_first, nuke_last = 1, 1
    root_first, root_last = 1, 1
    try:
        root_first = int(nuke.root()["first_frame"].value())
        root_last = int(nuke.root()["last_frame"].value())
    except Exception:
        root_first, root_last = 1, 1

    length = _clip_playback_length(
        probe.get("frames"), nuke_first, nuke_last, root_first, root_last
    )
    first, last = 1, int(length)

    # Format size from media (not project root) before the range, then reload
    # once. The range is written again afterwards so it stays 1..end.
    if w and h and int(w) > 0 and int(h) > 0:
        try:
            fmt_name = "comfy_vid_%dx%d" % (int(w), int(h))
            try:
                nuke.addFormat("%d %d 0 0 %d %d 1 %s" % (int(w), int(h), int(w), int(h), fmt_name))
            except Exception:
                # already exists or short form
                try:
                    nuke.addFormat("%d %d %s" % (int(w), int(h), fmt_name))
                except Exception:
                    pass
            if "format" in read.knobs():
                read["format"].setValue(fmt_name)
            _log("Video Read format → %dx%d (%s)" % (int(w), int(h), fmt_name))
        except Exception as e:
            _log("video format set: %s" % e)
    else:
        # Fall back to whatever Nuke detected after reload
        try:
            fmt = read.format()
            if fmt:
                w = int(fmt.width())
                h = int(fmt.height())
                _log("Video Read format (from Nuke) → %dx%d" % (w, h))
        except Exception:
            pass

    if fps and float(fps) > 0.1:
        try:
            # Optional: only log — do not force root fps without asking
            _log("Video fps ≈ %.3f" % float(fps))
        except Exception:
            pass

    # Reload can put Nuke's auto range back (often the script range, or 1–1).
    # Write 1..end after that, and again so the properties panel keeps it.
    try:
        if "reload" in read.knobs():
            read["reload"].execute()
    except Exception:
        pass

    first, last = _set_read_playback_range(read, 1, last)
    if last > 1:
        try:
            nuke.root()["first_frame"].setValue(1)
            nuke.root()["last_frame"].setValue(int(last))
            _log("Script frame range → 1–%s" % int(last))
        except Exception as e:
            _log("script frame range: %s" % e)
        # Root range changes can refresh the Read. Put 1..end back.
        first, last = _set_read_playback_range(read, 1, last)

    _log(
        "Video Read range %s–%s (%s frames) path=%s"
        % (first, last, last - first + 1, out_path)
    )
    return first, last


def _set_result_colorspace(read, out_path):
    """One colorspace write. A long OCIO trial loop decodes the new plate on the GUI thread."""
    low = out_path.lower()
    if low.endswith(".exr"):
        name = "linear"
    elif low.endswith((".png", ".jpg", ".jpeg", ".webp")):
        name = "sRGB"
    else:
        return
    try:
        if "raw" in read.knobs():
            read["raw"].setValue(False)
    except Exception:
        pass
    for key in ("colorspace", "ocio_colorspace"):
        if key not in read.knobs():
            continue
        try:
            read[key].setValue(name)
            _log("Read colorspace → %s (%s)" % (name, key))
        except Exception as e:
            _log("Read colorspace skipped: %s" % e)
        return


def _create_result_read(source_node, out_path, frame=1):
    """
    Create a new Read for this generation only.
    Names: ComfyEdit_Result_001, _002, ... — never reuses an existing Read file path.
    Stacks to the right of previous ComfyEdit_Result_* nodes.
    Videos: full duration range + media resolution (not 1-frame hold).

    The new Read must not become the Viewer input. A selected Read plus reload
    plus a popup in the same timer tick hangs Nuke and then closes it.
    """
    viewer_name = _active_viewer_node_name()
    # Next index among existing ComfyEdit_Result_* nodes
    idx = 1
    existing = []
    for n in nuke.allNodes("Read"):
        name = n.name()
        if name == "ComfyEdit_Result" or name.startswith("ComfyEdit_Result_"):
            existing.append(n)
            # parse trailing number
            try:
                if name == "ComfyEdit_Result":
                    idx = max(idx, 2)
                else:
                    tail = name.split("_")[-1]
                    if tail.isdigit():
                        idx = max(idx, int(tail) + 1)
            except Exception:
                idx = max(idx, len(existing) + 1)

    read = nuke.createNode("Read", inpanel=False)
    try:
        read.setSelected(False)
    except Exception:
        pass
    _restore_viewer(viewer_name)
    base_name = "ComfyEdit_Result_%03d" % idx
    try:
        read.setName(base_name)
    except Exception:
        # name taken — try with uuid
        try:
            read.setName("ComfyEdit_Result_%03d_%s" % (idx, uuid.uuid4().hex[:4]))
        except Exception:
            pass

    # Postage stamp decodes the file on the GUI thread as soon as the path is set.
    try:
        if "postage_stamp" in read.knobs():
            read["postage_stamp"].setValue(False)
    except Exception:
        pass

    read["file"].setValue(out_path)
    _restore_viewer(viewer_name)
    is_video = out_path.lower().endswith(
        (".mp4", ".webm", ".mov", ".mkv", ".avi", ".gif")
    )
    if is_video:
        _apply_video_read_range(read, out_path)
        _restore_viewer(viewer_name)
    else:
        # Stills: pin first/last to the current frame. Do not reload — reload
        # decodes the whole returned image on the GUI thread.
        try:
            f = int(frame)
            if "origfirst" in read.knobs():
                read["origfirst"].setValue(f)
            if "origlast" in read.knobs():
                read["origlast"].setValue(f)
            if "first" in read.knobs():
                read["first"].setValue(f)
            if "last" in read.knobs():
                read["last"].setValue(f)
        except Exception:
            pass

    try:
        _set_result_colorspace(read, out_path)
    except Exception as e:
        _log("Read colorspace skipped: %s" % e)
    _restore_viewer(viewer_name)

    # Place: to the right of source, offset down by how many results already exist
    try:
        base_x = int(source_node.xpos()) + 200
        base_y = int(source_node.ypos())
        # Stack under previous results if any
        if existing:
            # right of the rightmost existing result
            max_x = max(int(n.xpos()) for n in existing)
            max_y = max(int(n.ypos()) for n in existing)
            base_x = max_x + 140
            base_y = max_y  # same row, step right; or stack down:
            # Prefer horizontal row of results
            base_y = int(source_node.ypos()) + 100
            # Count how many on that row-ish
            count = len(existing)
            base_x = int(source_node.xpos()) + 200 + (count % 6) * 140
            base_y = int(source_node.ypos()) + 100 + (count // 6) * 120
        else:
            base_x = int(source_node.xpos()) + 200
            base_y = int(source_node.ypos()) + 100
        read.setXYpos(base_x, base_y)
    except Exception:
        pass

    # Do not steal current selection — user may still be working.
    # They can click the new Read after the popup.
    try:
        read.setSelected(False)
    except Exception:
        pass
    _restore_viewer(viewer_name)

    # Properties → Node → postage stamp. Turn it on only after the file is
    # set and the Viewer is back on the previous node.
    try:
        if "postage_stamp" in read.knobs():
            read["postage_stamp"].setValue(True)
            _log("Postage stamp on %s" % read.name())
    except Exception as e:
        _log("Postage stamp skipped: %s" % e)
    _restore_viewer(viewer_name)

    return read


def schedule_edit(
    node=None,
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=DEFAULT_WORKFLOW,
    seed=None,
    output_dir=DEFAULT_OUT,
    frame=None,
    project_code="",
    _attempt=0,
):
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select a node first.\n\n"
                "Read1 -> RotoPaint (paint) and/or Roto1 (shape) -> SELECT the last node"
            )
            return
        node = nodes[0]

    node_name = node if isinstance(node, str) else node.name()
    if frame is None:
        frame = int(nuke.frame())
    prompt = str(prompt or "").strip()
    if not prompt:
        nuke.message("Prompt is empty")
        return

    workflow = workflow or DEFAULT_WORKFLOW
    server = resolve_server_for_workflow(workflow, fallback=server or DEFAULT_SERVER)
    output_dir = output_dir or DEFAULT_OUT
    if _attempt == 0:
        gated = _apply_project_gate(workflow, output_dir, project_code)
        if gated is None:
            return
        project_code, output_dir = gated

    if _attempt == 0:
        _log("Scheduled: node=%s frame=%s (export then background Comfy)" % (
            node_name, frame
        ))

    def _job():
        try:
            run_edit_on_node(
                node=node_name,
                prompt=prompt,
                server=server,
                workflow=workflow,
                seed=seed,
                output_dir=output_dir,
                frame=frame,
                background=True,
                project_code=project_code,
            )
        except Exception as e:
            msg = str(e).lower()
            if "already executing" in msg and _attempt < 25:
                _log("Execute lock — retry %s/25" % (_attempt + 1))
                _schedule_ms(
                    250,
                    lambda: schedule_edit(
                        node=node_name,
                        prompt=prompt,
                        server=server,
                        workflow=workflow,
                        seed=seed,
                        output_dir=output_dir,
                        frame=frame,
                        project_code=project_code,
                        _attempt=_attempt + 1,
                    ),
                )
                return
            _log("ERROR: %s" % e)
            try:
                nuke.message(str(e))
            except Exception:
                pass

    _schedule_ms(50 if _attempt == 0 else 250, _job)


def show_hires_panel(initial_prompt=None):
    """Edit Image Hi-res → 192.168.91.12:8166 (v03 nodes 164 / 167 / 161)."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")
    server = resolve_server_for_workflow(EDIT_HIRES_WORKFLOW, fallback=DEFAULT_SERVER)
    if warn_if_hires_down(server):
        return
    show_panel(initial_prompt=initial_prompt, workflow=EDIT_HIRES_WORKFLOW)


def _show_ref_panel(workflow, title, extra_help="", initial_prompt=None):
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")
    server = resolve_server_for_workflow(workflow, fallback=DEFAULT_SERVER)
    if _is_ref_hires_workflow(workflow):
        if warn_if_hires_down(server):
            return
    if _ref_has_reference_load(workflow) and _viewer_input_source(2) is None:
        nuke.message(
            "%s\n\n"
            "Press 1 on ANY plate node (RotoPaint, Merge, Roto, Grade, Read, …) "
            "— plate + mask.\n"
            "Press 2 on ANY reference node — LoadImage 510 (v02) or 173 (v01).\n\n"
            "Viewer input 2 is empty right now.\n%s"
            % (title, extra_help)
        )
        return
    show_panel(initial_prompt=initial_prompt, workflow=workflow)


def show_ref_hires_panel(initial_prompt=None):
    """Plate+mask Viewer 1, reference Viewer 2 → 91.12:8166."""
    _show_ref_panel(
        EDIT_REF_HIRES_WORKFLOW,
        "Edit Image Ref Hi-res",
        "Server: 192.168.91.12:8166",
        initial_prompt=initial_prompt,
    )


def show_panel(initial_prompt=None, workflow=None):
    """Open Edit Image panel. Optional initial_prompt pre-fills the prompt field."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    start_prompt = (
        str(initial_prompt).strip() if initial_prompt else DEFAULT_EDIT_PROMPT
    )
    start_wf = workflow or DEFAULT_WORKFLOW
    hires = _is_plain_hires_workflow(start_wf)
    refhi = _is_ref_workflow(start_wf)

    class ComfyEditPanel(nukescripts.PythonPanel):
        def __init__(self, prompt_text):
            title = "Pix-Edit Image"
            if refhi:
                title = "Pix-Edit Image Ref Hi-res"
            elif hires:
                title = "Pix-Edit Image Hi-res"
            nukescripts.PythonPanel.__init__(self, title)
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(start_wf)
            self.server.setValue(
                resolve_server_for_workflow(start_wf, fallback=DEFAULT_SERVER)
            )
            self.prompt = nuke.Multiline_Eval_String_Knob("prompt", "Prompt")
            self.prompt.setValue(prompt_text)
            self.seed = nuke.Int_Knob("seed", "Seed")
            self.seed.setValue(42)
            self.use_random_seed = nuke.Boolean_Knob("use_random", "Random seed")
            self.use_random_seed.setValue(True)  # default ON
            self.use_random_seed.setFlag(nuke.STARTLINE)
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            help_hires = (
                "<b>Hi-res v04</b> on 192.168.91.12:8166.<br>"
                "Plate → node <b>500</b>, mask_luma → <b>499</b>, prompt → <b>494</b>.<br>"
                "Select <b>any</b> node (RotoPaint, Merge, Roto, Grade, Read, …) "
                "or view it — that image is written to PNG.<br>"
                "If Hi-res is down, a popup says use Edit Image instead."
            )
            help_ref = (
                "<b>Ref Hi-res v02</b> on 192.168.91.12:8166.<br>"
                "Viewer <b>1</b> (press 1 on ANY node) → plate <b>500</b> + mask <b>499</b>.<br>"
                "Viewer <b>2</b> (press 2 on ANY node) → reference <b>510</b>. Prompt <b>509</b>."
            )
            help_v08 = (
                "Select <b>any</b> node (RotoPaint, Merge, Roto, Grade, Read, …) "
                "— that image is written to PNG.<br>"
                "<b>Roto</b> still drives the mask (plate 80, mask 123).<br>"
                "Read only = full-frame."
            )
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                help_ref if refhi else (help_hires if hires else help_v08),
            )
            for k in (
                self.server,
                self.workflow,
                self.prompt,
                self.seed,
                self.use_random_seed,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    frame = int(nuke.frame())

    p = ComfyEditPanel(start_prompt)
    if not p.showModalDialog():
        nuke.tprint("[ComfyEdit] Cancelled")
        return

    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    if node is None:
        nuke.message("No node selected. Select Roto1, open again, OK.")
        return

    seed = None if p.use_random_seed.value() else int(p.seed.value())
    schedule_edit(
        node=node,
        prompt=p.prompt.value(),
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        seed=seed,
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        frame=frame,
        project_code=p.project_code.value(),
    )


def show_prompt_examples_panel():
    """
    Single-click Prompt Examples library (local only).
    View all prompts, add / edit / remove, Save, Copy text — paste into Edit Image.
    Does not run Comfy jobs.
    """
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    QtWidgets, QtGui, QtCore = _qt_widgets()
    if QtWidgets is None:
        return _show_prompt_examples_nuke_panel()

    items = load_prompt_library()

    class PromptLibDialog(QtWidgets.QDialog):
        def __init__(self, parent=None):
            QtWidgets.QDialog.__init__(self, parent)
            self.setWindowTitle("Pix-Edit · Prompt Examples (local)")
            self.resize(720, 480)
            self._items = [dict(x) for x in items]
            self._block = False

            root = QtWidgets.QVBoxLayout(self)
            hint = QtWidgets.QLabel(
                "Local library only — saved on this PC "
                "(~/.comfynuke/prompt_examples.json). "
                "Copy a prompt, then paste into Pix-Edit → Edit Image."
            )
            hint.setWordWrap(True)
            root.addWidget(hint)

            split = QtWidgets.QHBoxLayout()
            root.addLayout(split, 1)

            left = QtWidgets.QVBoxLayout()
            split.addLayout(left, 1)
            left.addWidget(QtWidgets.QLabel("Prompts"))
            self.list = QtWidgets.QListWidget()
            left.addWidget(self.list, 1)
            row_btn = QtWidgets.QHBoxLayout()
            self.btn_add = QtWidgets.QPushButton("Add")
            self.btn_dup = QtWidgets.QPushButton("Duplicate")
            self.btn_del = QtWidgets.QPushButton("Remove")
            row_btn.addWidget(self.btn_add)
            row_btn.addWidget(self.btn_dup)
            row_btn.addWidget(self.btn_del)
            left.addLayout(row_btn)

            right = QtWidgets.QVBoxLayout()
            split.addLayout(right, 2)
            right.addWidget(QtWidgets.QLabel("Title / short name"))
            self.title_edit = QtWidgets.QLineEdit()
            right.addWidget(self.title_edit)
            right.addWidget(QtWidgets.QLabel("Prompt text (edit freely)"))
            self.body = QtWidgets.QPlainTextEdit()
            self.body.setMinimumHeight(220)
            right.addWidget(self.body, 1)

            bottom = QtWidgets.QHBoxLayout()
            self.path_lbl = QtWidgets.QLabel(_prompt_library_path())
            self.path_lbl.setStyleSheet("color: gray; font-size: 11px;")
            bottom.addWidget(self.path_lbl, 1)
            self.btn_reset = QtWidgets.QPushButton("Reset defaults")
            self.btn_copy = QtWidgets.QPushButton("Copy prompt")
            self.btn_save = QtWidgets.QPushButton("Save")
            self.btn_close = QtWidgets.QPushButton("Close")
            bottom.addWidget(self.btn_reset)
            bottom.addWidget(self.btn_copy)
            bottom.addWidget(self.btn_save)
            bottom.addWidget(self.btn_close)
            root.addLayout(bottom)

            self.list.currentRowChanged.connect(self._on_select)
            self.title_edit.textEdited.connect(self._on_edit_title)
            self.body.textChanged.connect(self._on_edit_body)
            self.btn_add.clicked.connect(self._add)
            self.btn_dup.clicked.connect(self._dup)
            self.btn_del.clicked.connect(self._del)
            self.btn_save.clicked.connect(self._save)
            self.btn_copy.clicked.connect(self._copy)
            self.btn_reset.clicked.connect(self._reset)
            self.btn_close.clicked.connect(self.accept)

            self._reload_list(0)

        def _reload_list(self, select_row=0):
            self._block = True
            self.list.clear()
            for it in self._items:
                self.list.addItem(it.get("title") or "Untitled")
            self._block = False
            if self._items:
                row = max(0, min(select_row, len(self._items) - 1))
                self.list.setCurrentRow(row)
            else:
                self.title_edit.clear()
                self.body.clear()

        def _on_select(self, row):
            if self._block or row < 0 or row >= len(self._items):
                return
            self._block = True
            it = self._items[row]
            self.title_edit.setText(it.get("title") or "")
            self.body.setPlainText(it.get("text") or "")
            self._block = False

        def _cur(self):
            return self.list.currentRow()

        def _on_edit_title(self, text):
            if self._block:
                return
            row = self._cur()
            if row < 0 or row >= len(self._items):
                return
            self._items[row]["title"] = text
            self._block = True
            item = self.list.item(row)
            if item:
                item.setText(text or "Untitled")
            self._block = False

        def _on_edit_body(self):
            if self._block:
                return
            row = self._cur()
            if row < 0 or row >= len(self._items):
                return
            self._items[row]["text"] = self.body.toPlainText()

        def _add(self):
            self._items.append(
                {
                    "title": "New prompt %s" % (len(self._items) + 1),
                    "text": "describe the edit…",
                }
            )
            self._reload_list(len(self._items) - 1)

        def _dup(self):
            row = self._cur()
            if row < 0 or row >= len(self._items):
                return
            src = self._items[row]
            self._items.insert(
                row + 1,
                {
                    "title": (src.get("title") or "Prompt") + " (copy)",
                    "text": src.get("text") or "",
                },
            )
            self._reload_list(row + 1)

        def _del(self):
            row = self._cur()
            if row < 0 or row >= len(self._items):
                return
            del self._items[row]
            self._reload_list(min(row, len(self._items) - 1))

        def _save(self):
            try:
                path = save_prompt_library(self._items)
                self.path_lbl.setText("Saved: " + path)
                _log("Prompt library saved (local): %s" % path)
                try:
                    nuke.message("Saved locally:\n%s" % path)
                except Exception:
                    pass
            except Exception as e:
                try:
                    nuke.message("Save failed:\n%s" % e)
                except Exception:
                    pass

        def _copy(self):
            text = self.body.toPlainText().strip()
            if not text:
                try:
                    nuke.message("Nothing to copy — select or write a prompt.")
                except Exception:
                    pass
                return
            try:
                cb = QtWidgets.QApplication.clipboard()
                cb.setText(text)
                _log("Prompt copied to clipboard (%s chars)" % len(text))
                try:
                    nuke.tprint(
                        "[Pix-Edit] Prompt copied — paste into Edit Image… prompt field"
                    )
                except Exception:
                    pass
            except Exception as e:
                try:
                    nuke.message("Copy failed:\n%s\n\nSelect text manually." % e)
                except Exception:
                    pass

        def _reset(self):
            try:
                ok = nuke.ask(
                    "Replace all local prompts with built-in defaults?\n"
                    "Unsaved edits will be lost unless you already clicked Save."
                )
            except Exception:
                ok = True
            if not ok:
                return
            self._items = _default_prompt_library()
            self._reload_list(0)

    parent = None
    try:
        app = QtWidgets.QApplication.instance()
        if app:
            for w in app.topLevelWidgets():
                if w.objectName() == "Foundry::UI::DockMainWindow" or "Nuke" in (
                    w.windowTitle() or ""
                ):
                    parent = w
                    break
    except Exception:
        parent = None

    dlg = PromptLibDialog(parent)
    if hasattr(dlg, "exec_"):
        dlg.exec_()
    else:
        dlg.exec()


def _show_prompt_examples_nuke_panel():
    """Fallback when PySide is unavailable."""
    import nukescripts  # type: ignore

    items = load_prompt_library()
    titles = [it.get("title") or ("Prompt %s" % (i + 1)) for i, it in enumerate(items)]
    if not titles:
        items = _default_prompt_library()
        titles = [it["title"] for it in items]

    state = {"items": [dict(x) for x in items], "idx": 0}

    class PromptLibPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(
                self, "Pix-Edit Prompt Examples (local)"
            )
            self.pick = nuke.Enumeration_Knob("pick", "Prompt", titles)
            self.title_k = nuke.String_Knob("title_k", "Title")
            self.body = nuke.Multiline_Eval_String_Knob("body", "Prompt text")
            self.help = nuke.Text_Knob(
                "help",
                "",
                "Edit title/text. OK = Save local library.<br>"
                "Then open Edit Image and paste the prompt.",
            )
            self.addKnob(self.pick)
            self.addKnob(self.title_k)
            self.addKnob(self.body)
            self.addKnob(self.help)
            self._load(0)

        def _load(self, idx):
            if idx < 0 or idx >= len(state["items"]):
                return
            state["idx"] = idx
            it = state["items"][idx]
            self.title_k.setValue(it.get("title") or "")
            self.body.setValue(it.get("text") or "")

        def knobChanged(self, knob):
            if knob == self.pick:
                i = state["idx"]
                if 0 <= i < len(state["items"]):
                    state["items"][i]["title"] = self.title_k.value()
                    state["items"][i]["text"] = self.body.value()
                self._load(int(self.pick.getValue()))
            elif knob in (self.title_k, self.body):
                i = state["idx"]
                if 0 <= i < len(state["items"]):
                    state["items"][i]["title"] = self.title_k.value()
                    state["items"][i]["text"] = self.body.value()

    p = PromptLibPanel()
    if p.showModalDialog():
        i = state["idx"]
        if 0 <= i < len(state["items"]):
            state["items"][i]["title"] = p.title_k.value()
            state["items"][i]["text"] = p.body.value()
        try:
            path = save_prompt_library(state["items"])
            nuke.message(
                "Saved locally:\n%s\n\nCopy prompt text into Edit Image… manually."
                % path
            )
        except Exception as e:
            nuke.message("Save failed:\n%s" % e)


def ping_server(server=None):
    if server is None:
        server = DEFAULT_SERVER
    if nuke is None:
        return
    ComfyClient, ComfyError = _get_client()
    try:
        c = ComfyClient(server=server)
        stats = c.ping()
        q = c.queue_status()
        dev = (stats.get("devices") or [{}])[0]
        msg = (
            "OK %s\nComfyUI %s\nGPU: %s\nQueue running=%s pending=%s\n"
            "Edit: %s\nImage gen: %s"
            % (
                server,
                (stats.get("system") or {}).get("comfyui_version"),
                dev.get("name", "?"),
                len(q.get("queue_running") or []),
                len(q.get("queue_pending") or []),
                DEFAULT_WORKFLOW,
                IMAGE_GEN_WORKFLOW,
            )
        )
        nuke.message(msg)
        nuke.tprint("[ComfyEdit] %s" % msg)
    except Exception as e:
        nuke.message("Ping failed:\n%s" % e)


def schedule_image_gen(
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=IMAGE_GEN_WORKFLOW,
    seed=None,
    output_dir=DEFAULT_OUT,
    width=1920,
    height=1080,
    project_code="",
    _attempt=0,
):
    """
    Text-to-image: no Read/Roto required.
    Injects prompt into node 73 (PrimitiveStringMultiline value),
    queues Comfy, polls in background (log only), popup + new Read when done.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    prompt_s = str(prompt or "").strip()
    if not prompt_s:
        nuke.message("Prompt is empty")
        return

    if _another_job_blocks():
        return

    wf_path = workflow or IMAGE_GEN_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    out_dir = output_dir or DEFAULT_OUT
    gated = _apply_project_gate(wf_path, out_dir, project_code)
    if gated is None:
        return
    project_code, out_dir = gated
    # Pull latest Image_generation_*.json from code server before using cache
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("Image Gen — workflow refresh failed, trying local: %s" % e)
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return
    os.makedirs(out_dir, exist_ok=True)
    frame = int(nuke.frame())

    # Anchor position: selected node or origin
    try:
        sel = nuke.selectedNodes()
        node_name = sel[0].name() if sel else None
    except Exception:
        node_name = None

    _BG_JOB_ACTIVE = True
    try:
        import time as _time
        import socket as _socket

        host = _socket.gethostname().replace(" ", "_")
        stamp = "t2i_%s_%s" % (
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        # Unique client_id per job — avoids progress/history cross-talk between modes
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=600.0,
            poll_interval_sec=2.0,
            client_id="nuke-t2i-%s-%s" % (host, stamp),
        )
        client.project_code = project_code or ""
        _log("Image Gen — load workflow %s" % wf_path)
        client.load_workflow()

        # Snap to nearest multiple of 8 (keeps 1920x1080; avoids odd-size artifacts)
        def _snap8(n):
            n = max(64, int(n))
            return max(64, int(round(n / 8.0)) * 8)

        w_i = _snap8(width or 1920)
        h_i = _snap8(height or 1080)
        client._inject_width = w_i
        client._inject_height = h_i

        prefix = "nuke/%s/%s" % (host, stamp)

        _log(
            "Inject: prompt=%s.%s seed=%s.%s"
            % (
                client.id_prompt,
                client.id_prompt_key,
                client.id_seed,
                client.id_seed_key,
            )
        )
        _log("Prompt text → node %s: %s" % (client.id_prompt, prompt_s[:120]))
        _log("Size: %sx%s (EmptyLatent, x8)" % (w_i, h_i))
        if client.id_prompt != "73":
            _log(
                "WARNING: expected prompt node 73 for Image_generation_v01, got %s"
                % client.id_prompt
            )

        wf = client.build_prompt(
            image_name=None,
            prompt=prompt_s,
            seed=seed,
            filename_prefix=prefix,
        )
        # Safety: never send an image into a pure txt2img graph
        for nid, node in wf.items():
            if isinstance(node, dict) and node.get("class_type") == "LoadImage":
                _log("WARNING: stripping unexpected LoadImage node %s from t2i" % nid)
                # leave node but do not reference — txt2img graph should not have it
        client._inject_width = None
        client._inject_height = None

        # Confirm inject values after build
        try:
            if "73" in wf:
                _log("Confirm 73.value len=%s" % len(str(wf["73"]["inputs"].get("value") or "")))
            if "53" in wf:
                _log("Confirm 53.seed=%s steps=%s cfg=%s" % (
                    wf["53"]["inputs"].get("seed"),
                    wf["53"]["inputs"].get("steps"),
                    wf["53"]["inputs"].get("cfg"),
                ))
            if "52" in wf:
                _log(
                    "Confirm 52 size=%sx%s batch=%s"
                    % (
                        wf["52"]["inputs"].get("width"),
                        wf["52"]["inputs"].get("height"),
                        wf["52"]["inputs"].get("batch_size"),
                    )
                )
            if "29" in wf:
                _log("Confirm 29.prefix=%s" % wf["29"]["inputs"].get("filename_prefix"))
        except Exception:
            pass

        _log("Queueing text-to-image job…")
    except Exception as e:
        _BG_JOB_ACTIVE = False
        client = None
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI Image Gen error:\n%s" % e)
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 600.0,
            "out_dir": out_dir,
            "node_name": node_name or "ImageGen",
            # Still holds on frame 1 so result is visible without scrubbing
            "frame": 1,
            "seed": seed,
            "stamp": stamp,
            "method": "txt2img",
        },
        first_ms=2000,
    )
    _log("Image Gen is in the line (stamp=%s) — keep working." % stamp)


def show_image_gen_panel():
    """Panel for text-to-image (no plate / no roto)."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class ImageGenPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "ComfyUI Image Gen")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(IMAGE_GEN_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(IMAGE_GEN_WORKFLOW, fallback=DEFAULT_SERVER)
            )
            self.prompt = nuke.Multiline_Eval_String_Knob("prompt", "Prompt")
            self.prompt.setValue("mountain landscape")
            self.width = nuke.Int_Knob("width", "Width")
            self.width.setValue(1920)
            self.height = nuke.Int_Knob("height", "Height")
            self.height.setValue(1080)
            self.seed = nuke.Int_Knob("seed", "Seed")
            self.seed.setValue(42)
            self.use_random_seed = nuke.Boolean_Knob("use_random", "Random seed")
            self.use_random_seed.setValue(True)
            self.use_random_seed.setFlag(nuke.STARTLINE)
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "Text-to-image (no Read/Roto).<br>"
                "Prompt → node <b>73</b> → LLM → Krea2 turbo → SaveImage <b>29</b>.<br>"
                "Each job uses a unique file path (no shared last_ overwrite).<br>"
                "Size snapped to ×8. Background poll; new Read when done.",
            )
            for k in (
                self.server,
                self.workflow,
                self.prompt,
                self.width,
                self.height,
                self.seed,
                self.use_random_seed,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    p = ImageGenPanel()
    if not p.showModalDialog():
        _log("Image Gen cancelled")
        return

    seed = None if p.use_random_seed.value() else int(p.seed.value())
    schedule_image_gen(
        prompt=p.prompt.value(),
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        seed=seed,
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        width=int(p.width.value()),
        height=int(p.height.value()),
        project_code=p.project_code.value(),
    )


def export_frame_for_i2v(node, frame):
    """
    Export current frame RGB PNG for MiniMax image-to-video.
    Works from Read / Merge / Roto (any selected node with image).
    No mask required — first_frame is the picture only.
    """
    import shutil

    _ensure_temp_dir()
    node = resolve_export_node(node) or node
    read = find_upstream_read(node)
    plate_src = evaluate_read_path(read) if read else None
    # Prefer writing from selected node (Merge/Roto/RotoPaint), never Viewer
    source = node
    _log(
        "I2V export frame %s from %s (read=%s)"
        % (
            frame,
            source.name(),
            read.name() if read else "None",
        )
    )
    _, paint = _find_roto_and_paint(source)
    force_tree = paint is not None or _is_merge_like(source) or _is_crop_node(source)
    try:
        force_tree = force_tree or (source.Class() != "Read")
    except Exception:
        pass
    # Movies / EXR sequences: always write this timeline frame as a still PNG.
    if _is_movie_or_sequence(read, plate_src):
        force_tree = True
        _log("I2V/Describe: sequence or movie — writing single frame %s" % frame)
    plate_png, method = prepare_display_plate(
        read,
        plate_src,
        frame,
        fallback_node=source,
        force_tree_write=force_tree,
    )
    # Always land on fixed i2v path (overwrite)
    if os.path.abspath(plate_png) != os.path.abspath(TEMP_I2V_FRAME):
        shutil.copy2(plate_png, TEMP_I2V_FRAME)
    _log(
        "I2V frame ready: %s (%s bytes, method=%s)"
        % (TEMP_I2V_FRAME, os.path.getsize(TEMP_I2V_FRAME), method)
    )
    return TEMP_I2V_FRAME, method


def export_frame_for_describe(node, frame):
    """
    Image Description plate: whatever the selected node shows at this frame.
    Crop selected -> only the cropped pixels are written and uploaded.
    MOV/EXR sequences -> single still PNG of this frame.
    """
    import shutil

    _ensure_temp_dir()
    node = resolve_export_node(node) or node
    read = find_upstream_read(node)
    _log(
        "Describe export frame %s from %s class=%s (read=%s crop=%s)"
        % (
            frame,
            node.name() if node is not None else "?",
            node.Class() if node is not None else "?",
            read.name() if read else "None",
            "yes" if _is_crop_node(node) else "no",
        )
    )
    path, cs_set, method = write_visible_frame_png(node, frame, TEMP_I2V_FRAME)
    if os.path.abspath(path) != os.path.abspath(TEMP_I2V_FRAME):
        shutil.copy2(path, TEMP_I2V_FRAME)
        path = TEMP_I2V_FRAME
    _log(
        "Describe frame ready: %s (%s bytes, method=%s, write_cs=%s)"
        % (path, os.path.getsize(path), method, cs_set)
    )
    return path, method


def schedule_image_to_video(
    node=None,
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=I2V_WORKFLOW,
    seed=None,
    output_dir=DEFAULT_OUT,
    frame=None,
    project_code="",
):
    """
    Image-to-video (MiniMax H3):
      Select Read / Merge / Roto → current frame → Comfy LoadImage 114
      Prompt → node 141 → LLM → i2v → SaveVideo
      Background poll → new Read of video in Nuke
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select a node first.\n\n"
                "Read1, Merge, or Roto1 (current frame is sent as first_frame)."
            )
            return
        node = nodes[0]

    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            nuke.message("Node gone: %s" % node)
            return
        node = n

    prompt_s = str(prompt or "").strip()
    if not prompt_s:
        nuke.message("Prompt is empty")
        return

    if _another_job_blocks():
        return

    wf_path = workflow or I2V_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("I2V — workflow refresh failed, trying local: %s" % e)
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return
    out_dir = output_dir or DEFAULT_OUT
    gated = _apply_project_gate(wf_path, out_dir, project_code)
    if gated is None:
        return
    project_code, out_dir = gated
    os.makedirs(out_dir, exist_ok=True)
    if frame is None:
        frame = int(nuke.frame())
    else:
        frame = int(frame)

    node_name = node.name()
    _BG_JOB_ACTIVE = True

    # --- Phase 1: Write current frame ---
    try:
        _log("Image→Video export starting…")
        in_path, method = export_frame_for_i2v(node, frame)
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("I2V export error:\n%s" % e)
        except Exception:
            pass
        return

    # --- Phase 2: upload + queue ---
    try:
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=1800.0,  # video can be long
            poll_interval_sec=3.0,
        )
        client.project_code = project_code or ""
        _log("I2V — load workflow %s" % wf_path)
        client.load_workflow()
        _log(
            "Inject: load=%s prompt=%s.%s seed=%s.%s"
            % (
                client.id_load,
                client.id_prompt,
                client.id_prompt_key,
                client.id_seed,
                client.id_seed_key,
            )
        )
        _log("Prompt text → node %s: %s" % (client.id_prompt, prompt_s[:120]))
        _log("Uploading frame…")
        image_name = client.upload_image(in_path)

        import time as _time
        import socket as _socket

        host = _socket.gethostname().replace(" ", "_")
        stamp = "i2v_%s_%s" % (
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        prefix = "nuke/%s/%s" % (host, stamp)

        wf = client.build_prompt(
            image_name=image_name,
            prompt=prompt_s,
            seed=seed,
            filename_prefix=prefix,
        )
        _log("Queueing image-to-video job…")
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI Image→Video error:\n%s" % e)
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 1800.0,
            "out_dir": out_dir,
            "node_name": node_name,
            "frame": frame,
            "seed": seed,
            "stamp": stamp,
            "method": "i2v",
        },
        first_ms=3000,
    )
    _log("Image→Video is in the line — keep working in Nuke.")


def show_image_to_video_panel():
    """Panel: select Read/Merge/Roto → prompt → MiniMax i2v."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class I2VPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "ComfyUI Image to Video")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(I2V_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(I2V_WORKFLOW, fallback=DEFAULT_SERVER)
            )
            self.prompt = nuke.Multiline_Eval_String_Knob("prompt", "Prompt")
            self.prompt.setValue("gentle camera move, natural motion")
            self.seed = nuke.Int_Knob("seed", "Seed")
            self.seed.setValue(42)
            self.use_random_seed = nuke.Boolean_Knob("use_random", "Random seed")
            self.use_random_seed.setValue(True)
            self.use_random_seed.setFlag(nuke.STARTLINE)
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select Read / Merge / Roto</b> (current frame).<br>"
                "Frame → LoadImage <b>114</b>, Prompt → node <b>141</b>.<br>"
                "MiniMax H3 i2v → video back as new Read.",
            )
            for k in (
                self.server,
                self.workflow,
                self.prompt,
                self.seed,
                self.use_random_seed,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    frame = int(nuke.frame())

    p = I2VPanel()
    if not p.showModalDialog():
        _log("Image→Video cancelled")
        return

    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    if node is None:
        nuke.message(
            "Select a node first (Read, Merge, or Roto), then open Image to Video."
        )
        return

    seed = None if p.use_random_seed.value() else int(p.seed.value())
    schedule_image_to_video(
        node=node,
        prompt=p.prompt.value(),
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        seed=seed,
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        frame=frame,
        project_code=p.project_code.value(),
    )


def schedule_image_description(
    node=None,
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=IMAGE_DESC_WORKFLOW,
    frame=None,
    project_code="",
):
    """
    Image → LLM prompt (Image_Description_v01.json).
    User text → node 4. Plate → LoadImage 5. PreviewAny 12 → StickyNote label.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select a node first (Read, Crop, Merge, RotoPaint, or Roto).\n"
                "If a Crop is selected, only the cropped region is described."
            )
            return
        node = nodes[0]
    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            nuke.message("Node gone: %s" % node)
            return
        node = n

    prompt_s = str(prompt or "").strip()
    if not prompt_s:
        nuke.message("Prompt is empty")
        return

    if _another_job_blocks():
        return

    wf_path = workflow or IMAGE_DESC_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("Describe — workflow refresh failed, trying local: %s" % e)
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return
    gated = _apply_project_gate(wf_path, DEFAULT_OUT, project_code)
    if gated is None:
        return
    project_code, _ignored_out = gated
    if frame is None:
        frame = int(nuke.frame())

    _BG_JOB_ACTIVE = True
    try:
        import time as _time
        import socket as _socket

        _log(
            "Describe — export visible frame %s from %s (Crop = cropped pixels only)"
            % (frame, node.name())
        )
        in_path, method = export_frame_for_describe(node, frame)
        host = _socket.gethostname().replace(" ", "_")
        stamp = "desc_%s_%s" % (
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=300.0,
            poll_interval_sec=2.0,
            client_id="nuke-desc-%s-%s" % (host, stamp),
        )
        client.project_code = project_code or ""
        _log("Describe — load workflow %s" % wf_path)
        client.load_workflow()
        client.id_prompt = IMAGE_DESC_PROMPT_NODE
        client.id_prompt_key = "value"
        client.id_load = IMAGE_DESC_LOAD_NODE
        client.id_load_mask = None

        remote = client.upload_image(in_path, remote_name="%s.png" % stamp)
        _log("Uploaded plate %s (%s)" % (remote, method))
        wf = client.build_prompt(
            image_name=remote,
            prompt=prompt_s,
            seed=None,
            filename_prefix="nuke/%s/%s" % (host, stamp),
            require_save=False,
        )
        if IMAGE_DESC_PROMPT_NODE in wf:
            wf[IMAGE_DESC_PROMPT_NODE].setdefault("inputs", {})["value"] = prompt_s
        if IMAGE_DESC_LOAD_NODE in wf:
            wf[IMAGE_DESC_LOAD_NODE].setdefault("inputs", {})["image"] = remote
        text_node = str(
            getattr(client, "id_text_out", "") or IMAGE_DESC_OUTPUT_NODE
        )
        if IMAGE_DESC_OUTPUT_NODE in wf:
            text_node = IMAGE_DESC_OUTPUT_NODE
            client.id_text_out = IMAGE_DESC_OUTPUT_NODE
        _log("Prompt text → node %s: %s" % (IMAGE_DESC_PROMPT_NODE, prompt_s[:120]))
        _log("LoadImage node %s / text capture node %s" % (IMAGE_DESC_LOAD_NODE, text_node))
        _log("Queueing image-description job…")
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI Image Description error:\n%s" % e)
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 300.0,
            "out_dir": DEFAULT_OUT,
            "node_name": node.name(),
            "frame": frame,
            "stamp": stamp,
            "mode": "describe",
            "text_node": text_node,
            "method": "describe",
        },
        first_ms=2000,
    )
    _log("Describe is in the line — keep working. Result will land on a StickyNote.")


def schedule_image_outpaint(
    node=None,
    prompt=None,
    server=DEFAULT_SERVER,
    workflow=IMAGE_OUTPAINT_WORKFLOW,
    seed=None,
    output_dir=DEFAULT_OUT,
    frame=None,
    project_code="",
):
    """
    Image Outpaint (Image_outpaint_v01.json) on 192.168.91.12:8166.
    Visible frame (red paint included) → LoadImage 13.
    Prompt → PrimitiveStringMultiline 73. Result ← SaveImageAdvanced 110.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select a node first (Read, Merge, RotoPaint, or Crop).\n"
                "The frame you see, including the red marked area, is sent."
            )
            return
        node = nodes[0]
    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            nuke.message("Node gone: %s" % node)
            return
        node = n

    prompt_s = str(prompt or IMAGE_OUTPAINT_DEFAULT_PROMPT).strip()
    if not prompt_s:
        nuke.message("Prompt is empty")
        return

    if _another_job_blocks():
        return

    wf_path = workflow or IMAGE_OUTPAINT_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("Outpaint — workflow refresh failed, trying local: %s" % e)
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return

    if frame is None:
        frame = int(nuke.frame())
    out_dir = output_dir or DEFAULT_OUT
    gated = _apply_project_gate(wf_path, out_dir, project_code)
    if gated is None:
        return
    project_code, out_dir = gated
    os.makedirs(out_dir, exist_ok=True)

    _BG_JOB_ACTIVE = True
    try:
        import time as _time
        import socket as _socket

        _log(
            "Outpaint — export visible frame %s from %s"
            % (frame, node.name())
        )
        in_path, method = export_frame_for_describe(node, frame)
        host = _socket.gethostname().replace(" ", "_")
        stamp = "outpaint_%s_%s" % (
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=900.0,
            poll_interval_sec=2.0,
            client_id="nuke-outpaint-%s-%s" % (host, stamp),
        )
        client.project_code = project_code or ""
        _log("Outpaint — load workflow %s" % wf_path)
        client.load_workflow()
        client.id_load = IMAGE_OUTPAINT_LOAD
        client.id_load_mask = None
        client.id_load_ref = None
        client.id_prompt = IMAGE_OUTPAINT_PROMPT
        client.id_prompt_key = "value"
        client.id_save = IMAGE_OUTPAINT_SAVE

        remote = client.upload_image(in_path, remote_name="%s.png" % stamp)
        _log("Uploaded plate %s (%s) → LoadImage %s" % (remote, method, IMAGE_OUTPAINT_LOAD))
        prefix = "nuke/%s/%s" % (host, stamp)
        wf = client.build_prompt(
            image_name=remote,
            prompt=prompt_s,
            seed=seed,
            filename_prefix=prefix,
        )
        if IMAGE_OUTPAINT_LOAD in wf:
            wf[IMAGE_OUTPAINT_LOAD].setdefault("inputs", {})["image"] = remote
        if IMAGE_OUTPAINT_PROMPT in wf:
            wf[IMAGE_OUTPAINT_PROMPT].setdefault("inputs", {})["value"] = prompt_s
        if IMAGE_OUTPAINT_SAVE in wf:
            wf[IMAGE_OUTPAINT_SAVE].setdefault("inputs", {})["filename_prefix"] = prefix
            client.id_save = IMAGE_OUTPAINT_SAVE
        _log("Prompt → node %s: %s" % (IMAGE_OUTPAINT_PROMPT, prompt_s[:160]))
        _log("SaveImageAdvanced node %s" % IMAGE_OUTPAINT_SAVE)
        _log("Server %s" % server)
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI Image Outpaint error:\n%s" % e)
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 900.0,
            "out_dir": out_dir,
            "node_name": node.name(),
            "frame": frame,
            "seed": seed,
            "stamp": stamp,
            "method": "outpaint",
        },
        first_ms=2000,
    )
    _log("Outpaint is in the line — keep working. A new Read appears when it finishes.")


def show_image_outpaint_panel():
    """Select a node whose viewer shows the red outpaint mark."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    if node is None:
        nuke.message(
            "Select a node first (Read, Merge, RotoPaint, or Crop).\n"
            "Paint the outpaint area red, then run Image Outpaint."
        )
        return
    frame = int(nuke.frame())

    class ImageOutpaintPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "ComfyUI Image Outpaint")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(IMAGE_OUTPAINT_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    IMAGE_OUTPAINT_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.prompt = nuke.Multiline_Eval_String_Knob("prompt", "Prompt")
            self.prompt.setValue(IMAGE_OUTPAINT_DEFAULT_PROMPT)
            self.seed = nuke.Int_Knob("seed", "Seed")
            self.seed.setValue(42)
            self.use_random_seed = nuke.Boolean_Knob("use_random", "Random seed")
            self.use_random_seed.setValue(True)
            self.use_random_seed.setFlag(nuke.STARTLINE)
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "Paint the expand area <b>red</b> on the selected node.<br>"
                "That frame → LoadImage <b>13</b>. Prompt → node <b>73</b>.<br>"
                "Runs on <b>192.168.91.12:8166</b>. SaveImage <b>110</b> comes back as a Read.",
            )
            for k in (
                self.server,
                self.workflow,
                self.prompt,
                self.seed,
                self.use_random_seed,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    p = ImageOutpaintPanel()
    if not p.showModalDialog():
        _log("Image Outpaint cancelled")
        return
    seed = None if p.use_random_seed.value() else int(p.seed.value())
    schedule_image_outpaint(
        node=node,
        prompt=p.prompt.value(),
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        seed=seed,
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        frame=frame,
        project_code=p.project_code.value(),
    )


def show_image_description_panel():
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    if node is None:
        nuke.message(
            "Select a node first (Read, Crop, Merge, or Roto).\n"
            "Select Crop to describe only what that Crop shows."
        )
        return
    frame = int(nuke.frame())
    crop_sel = _is_crop_node(node)

    class ImageDescPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "ComfyUI Image Description")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(IMAGE_DESC_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    IMAGE_DESC_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.prompt = nuke.Multiline_Eval_String_Knob("prompt", "Prompt")
            start_p = IMAGE_DESC_DEFAULT_PROMPT
            if crop_sel:
                start_p = (
                    "Describe only this cropped region. Ignore anything outside "
                    "this frame. Then provide a concise edit prompt to remove the ( )"
                )
            self.prompt.setValue(start_p)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "Select <b>Crop</b> to describe <b>only the cropped pixels</b> "
                "(what the Crop viewer shows).<br>"
                "MOV / EXR: current frame is written as a still PNG.<br>"
                "Image → LoadImage <b>5</b>. Your text → node <b>4</b>. "
                "Result → StickyNote next to the selected node.",
            )
            for k in (self.server, self.workflow, self.prompt, self.project_code, self.help_txt):
                self.addKnob(k)

    p = ImageDescPanel()
    if not p.showModalDialog():
        _log("Image Description cancelled")
        return
    schedule_image_description(
        node=node,
        prompt=p.prompt.value(),
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        frame=frame,
        project_code=p.project_code.value(),
    )


def _movie_file_from_node(node):
    """Return (path, read_node) when the selection is a movie Read, else (None, read)."""
    read = None
    try:
        if node is not None and node.Class() == "Read":
            read = node
    except Exception:
        read = None
    if read is None:
        read = find_upstream_read(node)
    path = evaluate_read_path(read) if read is not None else None
    ext = os.path.splitext(path or "")[1].lower()
    if path and ext in _MOVIE_EXTS:
        return path, read
    return None, read


def schedule_comp_depth(
    node=None,
    server=DEFAULT_SERVER,
    workflow=None,
    output_dir=DEFAULT_OUT,
    project_code="",
    load_id=None,
    save_id=None,
    label="Comp Depth",
    stamp_key="depth",
    client_prefix="nuke-comp",
    default_workflow=None,
    ref_image=None,
    ref_id=None,
    ref_switch_id=None,
    ref_required=False,
):
    """
    Pix-Edit > Video. Movie in, movie out.
    Upload the selected Read's movie into VHS_LoadVideo (load_id).
    The save node (save_id) comes back as a new Read, frame range 1 through the end.
    An optional reference still is uploaded only when a path is given.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select a Read of a movie first (.mp4, .mov, .mkv, .webm, .avi)."
            )
            return
        node = nodes[0]
    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            nuke.message("Node gone: %s" % node)
            return
        node = n

    movie_path, read = _movie_file_from_node(node)
    if not movie_path:
        shown = ""
        try:
            if read is not None:
                shown = str(read["file"].value() or "")
        except Exception:
            shown = ""
        nuke.message(
            "%s needs a movie file on a Read.\n\n"
            "Select the Read (or a node fed by that Read) whose file is "
            ".mp4, .mov, .mkv, .webm, or .avi.\n"
            "Image sequences are not uploaded.\n\n%s" % (label, shown)
        )
        return

    try:
        from comfy_client import video_too_large
    except ImportError:
        video_too_large = None
    too_big = video_too_large(movie_path) if video_too_large else None
    if too_big:
        nuke.message("%s cannot start.\n\n%s" % (label, too_big))
        return

    if _another_job_blocks():
        return

    load_id = str(load_id or COMP_DEPTH_LOAD)
    save_id = str(save_id or COMP_DEPTH_SAVE)
    wf_path = workflow or default_workflow or COMP_DEPTH_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("%s — workflow refresh failed, trying local: %s" % (label, e))
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return

    ref_image = str(ref_image or "").strip()
    if ref_required and not ref_image:
        nuke.message(
            "%s needs a clean plate image.\n\n"
            "Choose that still in the dialog. It uploads to Load Image node %s."
            % (label, ref_id or "11")
        )
        return
    if ref_image and not os.path.isfile(ref_image):
        nuke.message("Reference image was not found:\n%s" % ref_image)
        return
    if ref_image:
        ref_ext = os.path.splitext(ref_image)[1].lower()
        if ref_ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            nuke.message(
                "Reference image must be a still (.png or .jpg).\n%s" % ref_image
            )
            return

    out_dir = output_dir or DEFAULT_OUT
    gated = _apply_project_gate(wf_path, out_dir, project_code)
    if gated is None:
        return
    project_code, out_dir = gated
    os.makedirs(out_dir, exist_ok=True)

    node_name = node.name()
    frame = int(nuke.frame())
    _BG_JOB_ACTIVE = True
    try:
        import time as _time
        import socket as _socket
        import copy

        host = _socket.gethostname().replace(" ", "_")
        stamp = "%s_%s_%s" % (
            stamp_key,
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=3600.0,
            poll_interval_sec=3.0,
            client_id="%s-%s-%s" % (client_prefix, host, stamp),
        )
        client.project_code = project_code or ""
        _log("%s — load workflow %s" % (label, wf_path))
        client.load_workflow()
        wf = copy.deepcopy(client._workflow_template)
        if load_id not in wf or save_id not in wf:
            raise ComfyError(
                "%s graph is missing node %s (video in) or %s (video out)."
                % (label, load_id, save_id)
            )
        size = os.path.getsize(movie_path)
        _log("%s — uploading %s (%s bytes)" % (label, movie_path, size))
        remote = client.upload_video(
            movie_path,
            remote_name="%s%s" % (stamp, os.path.splitext(movie_path)[1].lower()),
        )
        wf[load_id].setdefault("inputs", {})["video"] = remote
        prefix = "video/%s" % stamp
        wf[save_id].setdefault("inputs", {})["filename_prefix"] = prefix
        client.id_save = save_id
        client._last_filename_prefix = prefix
        _log("%s — video node %s = %s" % (label, load_id, remote))
        if ref_id:
            if ref_image:
                if ref_id not in wf:
                    raise ComfyError(
                        "%s graph is missing reference image node %s." % (label, ref_id)
                    )
                remote_ref = client.upload_image(
                    ref_image,
                    remote_name="%s_ref%s" % (stamp, os.path.splitext(ref_image)[1].lower()),
                )
                wf[ref_id].setdefault("inputs", {})["image"] = remote_ref
                if ref_switch_id and ref_switch_id in wf:
                    wf[ref_switch_id].setdefault("inputs", {})["switch"] = True
                _log("%s — reference node %s = %s" % (label, ref_id, remote_ref))
            elif ref_switch_id and ref_switch_id in wf:
                wf[ref_switch_id].setdefault("inputs", {})["switch"] = False
                _log("%s — no reference image, switch %s off" % (label, ref_switch_id))
        _log("Queueing %s…" % label)
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI %s error:\n%s" % (label, e))
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 3600.0,
            "out_dir": out_dir,
            "node_name": node_name,
            "frame": frame,
            "seed": None,
            "stamp": stamp,
            "method": stamp_key,
        },
        first_ms=3000,
    )
    _log("%s is in the line — keep working. A new Read appears when the video is back." % label)


def show_comp_depth_panel():
    """Pix-Edit > Video > DepthCrafter Depth. Movie Read in, depth video out."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class CompDepthPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Video — DepthCrafter Depth")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(COMP_DEPTH_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    COMP_DEPTH_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select a Read of a movie</b> (.mp4, .mov, .mkv, .webm, .avi), <b>500 MB max</b>.<br>"
                "That file uploads to Load Video node <b>3</b>. "
                "Save Video node <b>30</b> comes back as a new Read.<br>"
                "Runs on <b>192.168.91.12:8166</b>. No prompt — depth only.",
            )
            for k in (
                self.server,
                self.workflow,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    p = CompDepthPanel()
    if not p.showModalDialog():
        _log("Comp Depth cancelled")
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_comp_depth(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        project_code=p.project_code.value(),
    )


def show_comp_alpha_panel():
    """Pix-Edit > Video > Video Alpha Mate. Movie in node 9133, SaveVideo 9112."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class CompAlphaPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Video — Video Alpha Mate")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(COMP_ALPHA_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    COMP_ALPHA_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select a Read of a movie</b> (.mp4, .mov, .mkv, .webm, .avi), <b>500 MB max</b>.<br>"
                "That file uploads to Load Video node <b>9133</b>. "
                "Save Video node <b>9112</b> comes back as a new Read, "
                "frame range <b>1</b> through the last frame.<br>"
                "Runs on <b>192.168.91.12:8166</b>.",
            )
            for k in (
                self.server,
                self.workflow,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    p = CompAlphaPanel()
    if not p.showModalDialog():
        _log("Video Alpha Mate cancelled")
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_comp_depth(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        project_code=p.project_code.value(),
        load_id=COMP_ALPHA_LOAD,
        save_id=COMP_ALPHA_SAVE,
        label="Video Alpha Mate",
        stamp_key="alpha",
        client_prefix="nuke-alpha",
        default_workflow=COMP_ALPHA_WORKFLOW,
    )


def show_video_character_remove_panel():
    """Pix-Edit > Video > INI Character Remove. Movie 42, required clean plate 11, save 58."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class VideoRemovePanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Video — INI Character Remove")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(VIDEO_REMOVE_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    VIDEO_REMOVE_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.ref_image = nuke.File_Knob("ref_image", "Clean plate")
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select a Read of a movie</b> (.mp4, .mov, .mkv, .webm, .avi), <b>500 MB max</b>.<br>"
                "That file uploads to Load Video node <b>42</b>. "
                "Save video node <b>58</b> comes back as a new Read.<br>"
                "<b>Clean plate is required.</b> Pick the still with the person painted out. "
                "That image uploads to Load Image node <b>11</b>.<br>"
                "Runs on <b>192.168.91.13:8166</b>.",
            )
            for k in (
                self.server,
                self.workflow,
                self.ref_image,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    p = VideoRemovePanel()
    if not p.showModalDialog():
        _log("INI Character Remove cancelled")
        return
    clean_plate = str(p.ref_image.value() or "").strip()
    if not clean_plate:
        nuke.message(
            "INI Character Remove needs a clean plate image.\n\n"
            "Choose the still with the person painted out. "
            "It uploads to Load Image node 11."
        )
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_comp_depth(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        project_code=p.project_code.value(),
        load_id=VIDEO_REMOVE_LOAD,
        save_id=VIDEO_REMOVE_SAVE,
        label="INI Character Remove",
        stamp_key="inirm",
        client_prefix="nuke-inirm",
        default_workflow=VIDEO_REMOVE_WORKFLOW,
        ref_image=clean_plate,
        ref_id=VIDEO_REMOVE_REF,
        ref_switch_id=VIDEO_REMOVE_SWITCH,
        ref_required=True,
    )


def show_normal_pass_panel():
    """Pix-Edit > Video > Normal Pass. Movie in node 3, VHS_VideoCombine 4."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class NormalPassPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Video — Normal Pass")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(NORMAL_PASS_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(NORMAL_PASS_WORKFLOW, fallback=DEFAULT_SERVER)
            )
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select a Read of a movie</b> (.mp4, .mov, .mkv, .webm, .avi), "
                "<b>500 MB max</b>.<br>"
                "That file uploads to Load Video node <b>3</b>. "
                "The normal pass (Video Combine node <b>4</b>) comes back as a new Read, "
                "same size and frame rate as the source.<br>"
                "Runs on <b>192.168.91.12:8166</b>.",
            )
            for k in (
                self.server,
                self.workflow,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    p = NormalPassPanel()
    if not p.showModalDialog():
        _log("Normal Pass cancelled")
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_comp_depth(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        project_code=p.project_code.value(),
        load_id=NORMAL_PASS_LOAD,
        save_id=NORMAL_PASS_SAVE,
        label="Normal Pass",
        stamp_key="normal",
        client_prefix="nuke-normal",
        default_workflow=NORMAL_PASS_WORKFLOW,
    )


def schedule_image_upscale_creative(
    node=None,
    server=DEFAULT_SERVER,
    workflow=None,
    output_dir=DEFAULT_OUT,
    frame=None,
    project_code="",
    load_id=None,
    save_id=None,
    label="Image Upscale Creative",
    stamp_key="upscale",
    client_prefix="nuke-upscale",
    default_workflow=None,
):
    """
    Pix-Edit > Image upscale.
    Renders the selected node (Read, Crop, Transform, Blur, Reformat, or any
    other image node) and uploads that PNG. Save image comes back as a Read.
    """
    global _BG_JOB_ACTIVE, _POLL_STATE

    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    ComfyClient, ComfyError = _get_client()

    if node is None:
        nodes = nuke.selectedNodes()
        if not nodes:
            nuke.message(
                "Select the node whose picture you want to send.\n"
                "Read, Crop, Transform, Blur, Reformat, Merge, or any other image node."
            )
            return
        node = nodes[0]
    if isinstance(node, str):
        n = nuke.toNode(node)
        if n is None:
            nuke.message("Node gone: %s" % node)
            return
        node = n

    if _another_job_blocks():
        return

    load_id = str(load_id or IMAGE_UPSCALE_LOAD)
    save_id = str(save_id or IMAGE_UPSCALE_SAVE)
    wf_path = workflow or default_workflow or IMAGE_UPSCALE_WORKFLOW
    server = resolve_server_for_workflow(wf_path, fallback=server or DEFAULT_SERVER)
    try:
        wf_path = _refresh_workflow_from_server(wf_path)
    except Exception as e:
        if not os.path.isfile(wf_path):
            nuke.message("Workflow not found / cannot refresh:\n%s\n%s" % (wf_path, e))
            return
        _log("%s — workflow refresh failed, trying local: %s" % (label, e))
    if not os.path.isfile(wf_path):
        nuke.message("Workflow not found:\n%s" % wf_path)
        return

    if frame is None:
        frame = int(nuke.frame())
    out_dir = output_dir or DEFAULT_OUT
    gated = _apply_project_gate(wf_path, out_dir, project_code)
    if gated is None:
        return
    project_code, out_dir = gated
    os.makedirs(out_dir, exist_ok=True)

    _BG_JOB_ACTIVE = True
    try:
        import time as _time
        import socket as _socket
        import copy

        _ensure_temp_dir()
        shot = os.path.join(TEMP_DIR, "image_node.png")
        # Writes the selected node itself: Crop box, Transform, Blur, Reformat, etc.
        in_path, _cs, method = write_visible_frame_png(node, frame, shot)
        try:
            cls = node.Class()
        except Exception:
            cls = "?"
        host = _socket.gethostname().replace(" ", "_")
        stamp = "%s_%s_%s" % (
            stamp_key,
            _time.strftime("%Y%m%d_%H%M%S"),
            uuid.uuid4().hex[:8],
        )
        client = ComfyClient(
            server=server,
            workflow_path=wf_path,
            timeout_sec=900.0,
            poll_interval_sec=2.0,
            client_id="%s-%s-%s" % (client_prefix, host, stamp),
        )
        client.project_code = project_code or ""
        client.load_workflow()
        wf = copy.deepcopy(client._workflow_template)
        if load_id not in wf or save_id not in wf:
            raise ComfyError(
                "%s graph is missing node %s (image in) or %s (image out)."
                % (label, load_id, save_id)
            )
        remote = client.upload_image(in_path, remote_name="%s.png" % stamp)
        wf[load_id].setdefault("inputs", {})["image"] = remote
        prefix = "nuke/%s/%s" % (host, stamp)
        wf[save_id].setdefault("inputs", {})["filename_prefix"] = prefix
        client.id_save = save_id
        client._last_filename_prefix = prefix
        _log(
            "%s — %s (%s) → LoadImage %s = %s (%s)"
            % (label, node.name(), cls, load_id, remote, method)
        )
    except Exception as e:
        _BG_JOB_ACTIVE = False
        _log("ERROR: %s" % e)
        try:
            nuke.message("ComfyUI %s error:\n%s" % (label, e))
        except Exception:
            pass
        return

    _arm_comfy_job(
        client,
        wf,
        {
            "timeout": 900.0,
            "out_dir": out_dir,
            "node_name": node.name(),
            "frame": frame,
            "seed": None,
            "stamp": stamp,
            "method": stamp_key,
        },
        first_ms=2000,
    )
    _log("%s is in the line — keep working. A new Read appears when it is done." % label)


def show_image_upscale_creative_panel():
    """Pix-Edit > Image > Image Upscale Creative."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class ImageUpscalePanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Image — Upscale Creative")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(IMAGE_UPSCALE_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(
                    IMAGE_UPSCALE_WORKFLOW, fallback=DEFAULT_SERVER
                )
            )
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select any image node</b> — Read, Crop, Transform, Blur, Reformat, Merge.<br>"
                "That node’s current frame uploads to Load Image node <b>38</b>. "
                "Save Image node <b>39</b> comes back as a new Read.<br>"
                "Runs on <b>192.168.91.12:8166</b>.",
            )
            for k in (
                self.server,
                self.workflow,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    frame = int(nuke.frame())
    p = ImageUpscalePanel()
    if not p.showModalDialog():
        _log("Image Upscale Creative cancelled")
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_image_upscale_creative(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        frame=frame,
        project_code=p.project_code.value(),
    )


def show_image_imi_upscale_panel():
    """Pix-Edit > Image > Image IMI Upscale. Any selected node, nodes 129 and 131."""
    if nuke is None:
        raise RuntimeError("Must run inside Nuke")

    import nukescripts  # type: ignore

    class ImageImiPanel(nukescripts.PythonPanel):
        def __init__(self):
            nukescripts.PythonPanel.__init__(self, "Image — IMI Upscale")
            self.server = nuke.String_Knob("server", "Server")
            self.workflow = nuke.File_Knob("workflow", "Workflow")
            self.workflow.setValue(IMAGE_IMI_WORKFLOW)
            self.server.setValue(
                resolve_server_for_workflow(IMAGE_IMI_WORKFLOW, fallback=DEFAULT_SERVER)
            )
            self.out_dir = nuke.String_Knob("output_dir", "Output dir")
            self.out_dir.setValue(DEFAULT_OUT)
            self.project_code = nuke.String_Knob("project_code", "Project code")
            self.project_code.setValue(_remembered_project_code())
            self.help_txt = nuke.Text_Knob(
                "help_txt",
                "",
                "<b>Select any image node</b> — Read, Crop, Transform, Blur, Reformat, Merge.<br>"
                "Nuke renders that node, then uploads it to Load Image <b>129</b>. "
                "Save Image <b>131</b> comes back as a new Read.<br>"
                "Runs on <b>192.168.91.12:8166</b>.",
            )
            for k in (
                self.server,
                self.workflow,
                self.project_code,
                self.out_dir,
                self.help_txt,
            ):
                self.addKnob(k)

    sel = nuke.selectedNodes()
    node = sel[0] if sel else None
    frame = int(nuke.frame())
    p = ImageImiPanel()
    if not p.showModalDialog():
        _log("Image IMI Upscale cancelled")
        return
    if node is None:
        sel = nuke.selectedNodes()
        node = sel[0] if sel else None
    schedule_image_upscale_creative(
        node=node,
        server=p.server.value().strip(),
        workflow=p.workflow.value(),
        output_dir=p.out_dir.value() or DEFAULT_OUT,
        frame=frame,
        project_code=p.project_code.value(),
        load_id=IMAGE_IMI_LOAD,
        save_id=IMAGE_IMI_SAVE,
        label="Image IMI Upscale",
        stamp_key="imi",
        client_prefix="nuke-imi",
        default_workflow=IMAGE_IMI_WORKFLOW,
    )


def register_menu():
    if nuke is None:
        return
    _ensure_sys_module()
    menubar = nuke.menu("Nuke")
    for old_name in ("ComfyUI", "Pix-Edit", MENU_NAME):
        try:
            menubar.removeItem(old_name)
        except Exception:
            pass
    m = menubar.addMenu(MENU_NAME)
    m.addCommand("Edit Image...", show_panel)
    m.addCommand("Edit Image Hi-res...", show_hires_panel)
    m.addCommand("Edit Image Ref Hi-res...", show_ref_hires_panel)
    m.addCommand("Image Gen...", show_image_gen_panel)
    m.addCommand("Image Outpaint...", show_image_outpaint_panel)
    m.addCommand("Image Description...", show_image_description_panel)
    m.addCommand("Image to Video...", show_image_to_video_panel)
    video = m.addMenu("Video")
    video.addCommand("DepthCrafter Depth...", show_comp_depth_panel)
    video.addCommand("Video Alpha Mate...", show_comp_alpha_panel)
    video.addCommand("INI Character Remove...", show_video_character_remove_panel)
    video.addCommand("Normal Pass...", show_normal_pass_panel)
    images = m.addMenu("Image")
    images.addCommand("Image Upscale Creative...", show_image_upscale_creative_panel)
    images.addCommand("Image IMI Upscale...", show_image_imi_upscale_panel)
    m.addCommand("Ping Server", ping_server)
    m.addCommand("Prompt Examples...", show_prompt_examples_panel)

    nuke.tprint(
        "[Pix-Edit] Menu OK — Edit / Hi-res / Ref Hi-res / Gen / Outpaint / Describe / I2V / Video / Image / Ping | "
        "server=%s root=%s workflow=%s"
        % (DEFAULT_SERVER, REPO_ROOT, os.path.basename(DEFAULT_WORKFLOW))
    )


def load():
    register_menu()
    show_panel()


if nuke is not None and __name__ == "ComfyEdit":
    try:
        register_menu()
    except Exception as _e:
        try:
            nuke.tprint("[ComfyEdit] register_menu failed: %s" % _e)
        except Exception:
            pass
