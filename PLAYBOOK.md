# ComfyNuke playbook

Read this before adding a Pix-Edit option or touching the hub.
Written **2026-12-04**. Covers the Video/INI tools and the "updates never stop a running job" fix.

If this file and the code disagree, the code and the workflow JSON on disk win. Fix this file in the same change.

`docs/STUDIO_PLAYBOOK.md` is older GPU/start-stop notes only. Anything that says `192.168.91.13` as the hub, `Workflows/Comp/`, or Hi-res v03 as current is stale.

---

## 0. What it is

Nuke artists run ComfyUI graphs from **Nuke → Pix-Edit**. They use HTTP only, never Samba or SSH.

```
Nuke (artist PC)
  exec one-liner ──GET──► hub 192.168.91.11:8600  /nuke/remote_bootstrap.py
                          /manifest.json → sync code + Workflows/** into ~/.comfynuke/cache
  Pix-Edit job  ──POST──► :8600/comfy-queue/join         (one line per ComfyUI box)
                ──POST──► :8600/comfyui-r/<server_id>/upload/image, /prompt
                ──GET───► :8600/comfyui-r/<server_id>/history/<id>, /view
                                 │  IP gate · project code · script build · usage log
                                 ▼
      8166 → 127.0.0.1:8166        8177 → 127.0.0.1:8177       main → 127.0.0.1:8188
      8166-12 → 192.168.91.12:8166  8166-13 → 192.168.91.13:8166
```

Repo and live serve root: `/home/radhakrishnan/ComfyUI-Setup/ComfyNuke`. Remote: `https://github.com/Krish-701/ComfyNuke`, branch `main`.

### Network

Two networks. Artists only ever talk to one address: `192.168.91.11:8600`.

```
PRODUCTION NETWORK                         UBUNTU GPU NETWORK (192.168.91.x, one connection)
(artist PCs, Nuke only, e.g. 172.31.x.x)
                                           ┌──────────────────────────────────────────────┐
  Nuke ──HTTP──────────────────────────────► 192.168.91.11  MAIN HUB                       │
                                           │   :8600  ComfyNuke hub (this repo)            │
                                           │          IP allow-list · project codes ·      │
                                           │          queue · usage log · admin            │
                                           │   :8166  ComfyUI (Edit Image)                 │
                                           │   :8177  ComfyUI (Image Gen, Description)     │
                                           │   :8188  ComfyUI (default /comfyui)           │
                                           │      │                                        │
                                           │      ├──► 192.168.91.12  ComfyUI :8166        │
                                           │      │    Hi-res, Ref Hi-res, Outpaint,       │
                                           │      │    DepthCrafter, Alpha Mate, Normal    │
                                           │      │    Pass, upscalers                     │
                                           │      └──► 192.168.91.13  ComfyUI :8166        │
                                           │           INI Character Remove               │
                                           └──────────────────────────────────────────────┘
```

| Machine | Network | Runs | Who talks to it |
|---------|---------|------|-----------------|
| Artist PCs | Production | Nuke only | → `192.168.91.11:8600` only |
| `192.168.91.11` | Ubuntu | Hub `:8600` + ComfyUI `:8166/:8177/:8188` | Artists (`:8600`), admins (`/admin`) |
| `192.168.91.12` | Ubuntu | ComfyUI `:8166` only | The hub on `.11` |
| `192.168.91.13` | Ubuntu | ComfyUI `:8166` only | The hub on `.11` |

What follows from this:

- **`.11:8600` is the single front door.** If it is down, no artist can run anything. It restarts in about 1 s and running jobs survive that (§1.2).
- **`.12` and `.13` are GPU workers, not hubs.** Never point Nuke, `studio_config.json`, or `code_base_url` at them. Old docs and a few code defaults still say `192.168.91.13:8600`; that is the old hub address and is wrong today.
- **Artists must not reach ComfyUI directly.** The production network can route to `192.168.91.x`, so firewall ComfyUI on `.12`/`.13` to accept `:8166` only from `192.168.91.11` (e.g. `ufw allow from 192.168.91.11 to any port 8166` then `ufw deny 8166`). Otherwise a browser on an artist PC skips the IP gate, project codes, queue, and logs.
- **Adding a GPU machine:** install ComfyUI on it, allow `:8166` from `.11` only, add it in Admin → Workflow servers (id like `8166-14`), then route workflows to it after `tools/check_workflows.py --live` passes.

---

## 1. Production rules

1. **The hub serves this working tree as it is.** Saving a file under `nuke/`, `client/`, `Workflows/`, or `workflow_routes.json` reaches artists on their next request. There is no build step. Treat every save here as a deploy.
2. **Updates never stop a job that already started.** The hub tracks two ids in `/manifest.json`:
   - `version` hashes every synced file. Artists' caches use it to know what to download.
   - `code_version` (`GET /code-version`) hashes only the `.py` files. **Only this one asks artists to reload.**

   Effects:
   - Editing a workflow JSON, `workflow_routes.json`, or saving in Admin → Workflow servers needs **no reload**. Every job fetches the graph and route fresh.
   - Editing `nuke/*.py` or `client/*.py` changes `code_version`. Jobs already in ComfyUI keep polling and get their Read. A job waiting in the hub line is still sent if it joined while its code was current (the ticket remembers the build). Only a **new click** on old code gets "Reload the script", before anything is uploaded.
   - Restarting `:8600` loses the waiting line (in memory). Jobs already in ComfyUI keep polling and finish. Jobs still waiting join again by themselves.
3. Stage work outside the live tree (`git worktree add /tmp/cn-stage -b <branch>`), run §8 there, then merge into this tree in one step.
4. Artists only use HTTP. Jobs always go through `:8600/comfyui-r/<id>`. Never point Nuke at raw `:8166/:8177/:8188`. That skips the IP gate, project codes, queue, and logs.
5. Never invent node IDs. Read them from the API-format JSON (`class_type` plus input key).
6. Nuke work stays on the main thread. Use `QTimer` polling (`_schedule_ms`, `_poll_comfy_tick`). No worker thread plus `executeInMainThread`. That crashed Nuke.
7. Movies use `client.upload_video()`. `upload_image()` forces unknown extensions to `.png`.
   **Upload limit: 500 MB per file, for every tool.** Nuke checks it before anything is sent (`video_too_large` in `client/comfy_client.py`, called from `schedule_comp_depth` and `upload_video`). The hub refuses any `/upload/image` over the limit with `413` before reading the body (`MAX_UPLOAD_MB` in `server/serve_code.py`). Change both constants together.
8. A route only says where a job goes. Check that the box has every custom node (`tools/check_workflows.py --live`) before artists see the menu.
9. Do not tick a workflow in Project maintenance unless a human asks.
10. Do not `kill -9` ComfyUI or CUDA processes. Use SIGTERM only. Do not restart ComfyUI because the code server changed. Do not start `:8188` with `start-comfyui-production.sh` (it can SIGTERM `:8177`).
11. Never commit `studio_config.json`, `server/access_control.json`, `server/project_codes.json`, `server/usage_logs.jsonl`, `.grok/`, `.forbidden`, or `temp-old/`. Never store a GitHub token in the repo or remote URL.
12. Shell checks do not open Nuke. A menu change counts as done only after an artist re-runs the one-liner and uses it.

---

## 2. Code map

| Path | Owns |
|------|------|
| `nuke/remote_bootstrap.py` | What artists exec. Manifest sync into `~/.comfynuke/cache`, sets `COMFYNUKE_*` env, loads `ComfyEdit`, calls `register_menu()` |
| `nuke/ComfyEdit.py` | Menu, panels, export (plate/mask/crop/movie), project-code memory, hub queue, poll, result Read |
| `client/comfy_client.py` | `ComfyClient`: load API JSON, `upload_image/upload_video`, `queue_prompt` (sends `extra_data` and `X-ComfyNuke-Build`), history, `/view` download |
| `server/serve_code.py` | `:8600`: static files (allow-list), manifest/version, IP gate, `/comfyui[-r/<id>]` proxy, build check, admin API |
| `server/comfy_lane.py` | One waiting line per server id. Only the head ticket may `POST /prompt` |
| `server/workflow_routes.py` + `workflow_routes.json` | Server list and basename → server id. Read from disk on every request |
| `server/project_codes.py` | Codes, groups, `require_workflows` (matched by basename) |
| `server/access_control.py` | Machines/IPs, roles, `skip_project_code` |
| `server/usage_log.py` | Job log and tool naming (`CORE_NUKE_TOOLS`, `nuke_tool_from_filename`, `infer_nuke_tool`) |
| `server/admin_ui.html` | Admin page, read from disk each request |
| `tools/check_workflows.py` | Release check (§8). Not synced to artists |

Artist side: `~/.comfynuke/cache/` (code and graphs), `~/.comfynuke/project_code.json` (remembered code, never sent to the hub).

---

## 3. Hub process

- Live process: a manual `nohup`, **not** systemd (`comfynuke-code.service` is inactive).
  ```bash
  cd /home/radhakrishnan/ComfyUI-Setup/ComfyNuke
  nohup /usr/bin/python3 server/serve_code.py --root "$PWD" --host 0.0.0.0 --port 8600 \
    >> /tmp/comfynuke-code-8600.log 2>&1 &
  ```
- Health: `curl -sS http://127.0.0.1:8600/health`. Version: `/version`. Admin: `http://192.168.91.11:8600/admin`.
- **Restart only after editing hub Python** (`server/*.py`). Use SIGTERM on the pid from `ps -ef | grep serve_code.py`, then run the same command again. Downtime is about 1 s. Nuke polls keep retrying, so running jobs survive. Jobs waiting in the line re-join.
- `SYNC_FILES` is read at import. A new sync path is not in `/manifest.json` until the restart.
- No restart is needed for `admin_ui.html`, `workflow_routes.json`, workflow JSON, `nuke/*.py`, or `client/*.py`.

| Server id | URL | Has (checked 2026-12-04) |
|-----------|-----|--------------------------|
| `8166` | 127.0.0.1:8166 | Edit Image v08 (WAS Node Suite) |
| `8177` | 127.0.0.1:8177 | Image Gen, Image Description. **Down on 2026-12-04** |
| `main` | 127.0.0.1:8188 | Default `/comfyui`. **Down on 2026-12-04** |
| `8166-12` | 192.168.91.12:8166 | Hi-res, Ref Hi-res, Outpaint, DepthCrafter, Alpha Mate, Normal Pass, both upscalers |
| `8166-13` | 192.168.91.13:8166 | INI Character Remove (H3Relay and RIFE nodes). The only box that has every node MiniMax I2V uses |

---

## 4. Artist launch

```python
exec(__import__('urllib.request').request.urlopen('http://192.168.91.11:8600/nuke/remote_bootstrap.py', timeout=60).read().decode('utf-8'))
```

Every workflow JSON is downloaded again on every launch, and again before each job. Code files are downloaded only when their hash differs. After a **code** change (`nuke/*.py`, `client/*.py`), artists re-run this line. Their next click asks for it. A running job is never stopped. After a workflow or route change, they do nothing.

---

## 5. Live menu

Built in `register_menu()` (`nuke/ComfyEdit.py`). Node-ID constants are near the top of that file (about lines 120–210).

| Menu | Workflow | Server | Sends | Returns | Scheduler | `client_id` prefix | Log tool |
|------|----------|--------|-------|---------|-----------|--------------------|----------|
| Edit Image | `Workflows/Edit_Image_v08.json` | 8166 | plate LoadImage 80, mask 123, prompt 109.value | still Read | `schedule_edit` | (client default) | Edit Image |
| Edit Image Hi-res | `Edit_Image_Hi_res_v04.json` (alias `Edit_Image_Hi_res.json`) | 8166-12 | plate 500, mask 499, prompt 494 | still Read | `schedule_edit` | | Edit Image Hi-res |
| Edit Image Ref Hi-res | `Edit_Image_Ref_Hi_res_v02.json` | 8166-12 | plate 500, mask 499, ref 510, prompt 509 | still Read | `schedule_edit` | | Edit Image Ref Hi-res |
| Image Gen | `Image_generation_v01.json` | 8177 | prompt 73.value | Read (SaveImage 29) | `schedule_image_gen` | `nuke-t2i` | Image Gen |
| Image Outpaint | `Image_outpaint_v01.json` | 8166-12 | image 13, prompt 73 | Read (110) | `schedule_image_outpaint` | `nuke-outpaint` | Image Outpaint |
| Image Description | `Image_Description_v01.json` | 8177 | text 4, LoadImage 5 | StickyNote (PreviewAny 12) | `schedule_image_description` | `nuke-desc` | Image Description |
| Image to Video | `video_minimax_h3_i2v.json` | **no route → main** | LoadImage 114, prompt 141 | movie Read | `schedule_image_to_video` | `nuke-i2v` | Image to Video |
| Video → DepthCrafter Depth | `Workflows/Video/DepthCrafter_Depth_V02.json` | 8166-12 | VHS_LoadVideo 3 | SaveVideo 30 | `schedule_comp_depth` | `nuke-comp` | Comp Depth |
| Video → Video Alpha Mate | `Workflows/Video/LTX_2.5_Alpha_Mate_V02.json` | 8166-12 | VHS_LoadVideo 9133 | SaveVideo 9112 | `schedule_comp_depth` | `nuke-alpha` | Video Alpha Mate |
| Video → INI Character Remove | `Workflows/Video/INI-Character-Remove_v01.json` | 8166-13 | VHS_LoadVideo 42, clean plate LoadImage 11 (required), LazySwitchKJ 53 = true | VHS_VideoCombine 58 | `schedule_comp_depth(ref_*)` | `nuke-inirm` | INI Character Remove |
| Video → Normal Pass | `Workflows/Video/Normal_Pass_v01.json` | 8166-12 | VHS_LoadVideo 3 (NormalCrafter; output matches source size and fps) | VHS_VideoCombine 4 | `schedule_comp_depth` | `nuke-normal` | Normal Pass |
| Image → Upscale Creative | `Workflows/Images/Image_upscale_Creative_V01.json` | 8166-12 | LoadImage 38 | SaveImage 39 | `schedule_image_upscale_creative` | `nuke-upscale` | Image Upscale Creative |
| Image → IMI Upscale | `Workflows/Images/Image_IMI_Upscale_V01.json` | 8166-12 | LoadImage 129 | SaveImage 131 | `schedule_image_upscale_creative` | `nuke-imi` | Image IMI Upscale |
| Ping Server / Prompt Examples | — | — | — | — | — | — | — |

Known gap: Image to Video has no route, so it goes to `main` (`:8188`, down). The only box with all its nodes is `8166-13`. Add a route only when someone confirms that box should take I2V load.

---

## 6. Job lifecycle (all tools)

1. Panel → `schedule_*`. `_another_job_blocks()` allows one job per Nuke. When this Nuke is idle it also compares `/code-version` with the build it loaded, and asks for a reload before anything is sent.
2. `resolve_server_for_workflow()` reads `GET /api/comfy-routes` (falls back to the cached `workflow_routes.json`) and returns `:8600/comfyui-r/<id>`.
3. `_refresh_workflow_from_server()` pulls the graph. It tries `Workflows/Video`, `Workflows/Comp`, `Workflows/Images`, `Workflows`, then the root name. The hub's `resolve_workflow_file` resolves the same way, so a moved graph still loads.
4. `_apply_project_gate()` asks `/projects/policy`, validates the code, remembers it for `PROJECT_CODE_STAY = 6` jobs, and sets `output_dir/<CODE>`.
5. Export and upload: still → `write_visible_frame_png` / `export_frame_for_comfy` → `upload_image`. Movie Read (not `%`/`#` sequences) → `upload_video`.
6. Copy the template, set input nodes, set the save node `filename_prefix`, set `client.id_save`.
7. `_arm_comfy_job()` pins `client.script_build`. `_poll_gate_tick` joins `/comfy-queue/join` (sending its build) and waits until that server is free and this ticket is at the head.
8. `queue_prompt` → hub checks build (current, or the ticket joined on a then-current build), then project code, then queue claim → ComfyUI. After this point nothing on the hub can stop the job.
9. `_poll_comfy_tick` polls history every 2 s. The download prefers `id_save`. `_finish_job_ok` → `_create_result_read`. Movies get range 1..last (`_apply_video_read_range`, applied after `reload`).

Timeouts by tool: Edit/Gen 600 s, Describe 300 s, Outpaint/Upscale 900 s, I2V 1800 s, Video tools 3600 s, plus up to 2 h waiting in line.

---

## 7. Adding a new option

Most new tools fit one of three existing paths. Reuse a path. Do not copy-paste a new scheduler.

| Shape | Reuse | Pass |
|-------|-------|------|
| Selected node → one still → still out | `schedule_image_upscale_creative` | `load_id`, `save_id`, `label`, `stamp_key`, `client_prefix`, `default_workflow` |
| Movie Read → movie out (optional still ref) | `schedule_comp_depth` | the above + `ref_image`, `ref_id`, `ref_switch_id`, `ref_required` |
| Plate + roto mask + prompt → still | `schedule_edit` / `run_edit_on_node` | workflow path. Node IDs resolve in `run_edit_on_node` / `ComfyClient` |

Write a new scheduler only if the input or output shape is truly new (for example multi-frame stills or text out). If you do, keep `_another_job_blocks()`, `_apply_project_gate()`, and `_arm_comfy_job()` in that order.

### Checklist (everything here must be done before release)

Use the basename `New_Tool_V01.json` and the tool name `New Tool` as examples.

1. **Graph**: In ComfyUI use *Export (API)*. Save to `Workflows/Images/` (stills) or `Workflows/Video/` (movies). Use one basename and keep it unique across all folders. Record each input node id plus key (`image`/`video`/`value`/`switch`) and the save node id.
2. **Box**: Choose a server id that already has the nodes:
   `python3 tools/check_workflows.py --live` (after step 6), or check one graph against one box through `/comfyui-r/<id>/object_info`. To add a new box, add it in Admin → Workflow servers. Never guess an IP.
3. **Constants** in `nuke/ComfyEdit.py` (next to `IMAGE_IMI_*` / `VIDEO_REMOVE_*`): `NEW_TOOL_REL`, `NEW_TOOL_WORKFLOW`, node-id constants with a `# class_type.input` comment. Add the basename to `_NESTED_WORKFLOW_DIRS`.
4. **Panel** `show_new_tool_panel()` modelled on `show_image_imi_upscale_panel` / `show_video_character_remove_panel`. Show the server from `resolve_server_for_workflow`, the remembered project code, and help text listing the node ids. Call the shared scheduler.
5. **Menu**: one `addCommand` in `register_menu()` under the right submenu (`Video` or `Image`). Update the `nuke.tprint` summary if you add a submenu.
6. **Sync lists** (repo-relative path), all three: `SYNC_FILES` in `server/serve_code.py`, and `_SYNC_FILES` plus `_ALWAYS_REFRESH` in `nuke/remote_bootstrap.py`.
7. **Route**: add `{"file": "New_Tool_V01.json", "server_id": "<id>", "notes": "in X, out Y on <host>"}` to `workflow_routes.json`, and add the basename to `KNOWN_WORKFLOWS` in `server/workflow_routes.py`.
8. **Log naming**, all four places:
   - `_nuke_tool_from_filename` in `client/comfy_client.py`
   - `nuke_tool_from_filename` in `server/usage_log.py` (same rule, same order)
   - `infer_nuke_tool` in `server/usage_log.py` (`client_prefix` rule)
   - `CORE_NUKE_TOOLS` in `server/usage_log.py`

   Put specific rules **before** the generic `upscale` / `video` / `i2v` rules. Make the `client_prefix` unique and check that no other rule's substring matches it (e.g. `nuke-alpha` is checked before `nuke-comp`).
9. **Project code**: do nothing unless asked. If asked, tick it in Admin → Project maintenance.
10. **Docs**: add a row to §5 here and the menu line in `README.md`.
11. **Verify** with §8. Then release with §9.

Changing an existing graph's nodes: bump the version in the filename (`_V02`), keep the old file until no artist cache uses it, and update the constants, sync lists, route, and `KNOWN_WORKFLOWS` together.

---

## 8. Verify before release

```bash
cd /path/to/staging-tree
python3 -m py_compile nuke/ComfyEdit.py nuke/remote_bootstrap.py client/comfy_client.py server/*.py
python3 tools/check_workflows.py            # lists, routes, API format agree
python3 tools/check_workflows.py --live     # each routed box has every node
```

After the release reaches the live tree:

```bash
curl -sS http://127.0.0.1:8600/health
curl -sS http://127.0.0.1:8600/manifest.json | python3 -m json.tool | grep -B1 -A4 New_Tool
curl -sS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8600/Workflows/<Folder>/New_Tool_V01.json
curl -sS http://127.0.0.1:8600/api/comfy-routes | python3 -m json.tool | grep -A2 New_Tool
```

Then one real run in Nuke: re-run the one-liner, use the menu, confirm the Read appears, and confirm the row in Admin → Logs shows the right tool name and project.

`--live` currently reports these known issues: I2V has no route, and `8177`/`main` are down. Do not treat them as caused by your change, but do not add to the list.

---

## 9. Release

Releases can go out during production. No job that already started will be stopped.

1. Bring the staged change into `/home/radhakrishnan/ComfyUI-Setup/ComfyNuke` in one step (`git merge --ff-only <branch>`), not by editing files one at a time.
2. If `server/*.py` changed, restart `:8600` (§3).
3. Run the post-release checks in §8.
4. If `nuke/*.py` or `client/*.py` changed, tell artists to re-run the one-liner before their next job. Otherwise say nothing.
6. Commit only the files the task touched, with a plain message. Push only when the user asks, using a token they give for that push.

Rollback: `git checkout <previous-commit> -- <files>` in the live tree (plus a restart if `server/*.py` changed), then artists re-run the one-liner.

---

## 10. Project codes and access

- Data: `server/project_codes.json` (gitignored). Logic: `server/project_codes.py`. UI: Admin → Project maintenance.
- `require_workflows` is matched by basename. It is enforced on the hub at `POST /prompt` (`_enforce_project_code`), not only in Nuke.
- Codes are case-insensitive. The stored spelling is canonical. Archive codes; do not delete codes that appear in logs.
- Machines with **Skip project code** (R&D) are logged with an empty project.
- Nuke remembers a validated code for 6 jobs across all tools, then asks again.
- Output goes to `output_dir/<CODE>` when a code is used.

---

## 11. Do not assume

- That a route means the box can run the graph. Run `--live`.
- That systemd runs `:8600`. Check `ps`.
- That an open Nuke has your change before the artist runs the one-liner.
- That a workflow edit is safe on the GPU side. It is safe for running jobs, but the next job uses the new graph immediately. Run `--live` first.
- Node IDs from older docs. Read the JSON.

---

## 12. Change log

### 2026-12-04 (later)

**Added: Pix-Edit → Video → Normal Pass** (`Workflows/Video/Normal_Pass_v01.json`, runs on `.12:8166`)
- Select a movie Read. It uploads to VHS_LoadVideo **3**. The normal pass from VHS_VideoCombine **4** comes back as a new Read with the same size and fps as the source.
- Uses the shared movie path (`schedule_comp_depth`), the hub queue, project codes, and the usage log name "Normal Pass".
- `--live` check: every node exists on `.12`.

**Added: 500 MB upload limit for every movie tool**
- Nuke stops before uploading and tells the artist the file size and the limit.
- The hub also refuses anything over 500 MB (`413`), so an old script cannot send it.
- Tested on a staging hub: 600 MB refused before it reached ComfyUI, 500 MB allowed, small files pass.

**Artists:** run the one-liner once to get Normal Pass and the limit.

### 2026-12-04

**Problem fixed: updating Pix-Edit stopped artists' running jobs.**
Before, the hub had one version number for everything. Editing a workflow, a route, or pressing Save in Admin → Workflow servers changed it. The hub then cancelled every running job and showed "Reload the script".
Now (commit `aa3876b`):
- The hub has two version numbers. `version` (all files) only tells artist caches what to download. `code_version` (`GET /code-version`, Nuke `.py` files only) is the only one that asks for a reload.
- Workflow and route edits need no reload at all.
- A job ComfyUI already accepted is never stopped by an update.
- A job waiting in the hub line is still sent after a code update (its ticket remembers the build it joined with).
- Nuke checks for updates only when the artist clicks a new job while idle, before anything is uploaded.
- Restarting `:8600` takes about 1 s. Running jobs keep polling and finish.
- Tested on a staging hub (:8601, fake ComfyUI): 11/11. Nuke-side simulation: 6/6. Released live when all queues were idle.

**Added: Video and Image menus** (commit `ab51c1f`, live since Nov 12, committed now)
- Pix-Edit → Video: DepthCrafter Depth, Video Alpha Mate, **INI Character Remove** (movie + required clean plate, runs on `.13`).
- Pix-Edit → Image: Upscale Creative, IMI Upscale.
- Video graphs moved from `Workflows/Comp/` to `Workflows/Video/`. Old paths still download.

**Added: release check** `tools/check_workflows.py`
- Checks that the two download lists match, every graph is API format, has a route and is listed for the admin page.
- `--live` asks each routed ComfyUI whether it has every node the graph needs. It already caught that INI Character Remove would fail on `.12` (9 missing nodes).

**Added: this playbook** (rewritten), including the network map in §0 and the add-a-tool checklist in §7.

**Known open items**
- `192.168.91.13:8166` was down at 15:33 IST, so INI Character Remove cannot run until it is back.
- `.11:8177` (Image Gen, Image Description) and `.11:8188` were down.
- Image to Video has no route (falls to `.11:8188`). Only `.13` has all its nodes. Left as is by decision.
- Some code defaults still say `192.168.91.13:8600` as the hub (harmless today because bootstrap sets `.11`). To be changed to `.11`.
- `.12`/`.13` firewall: allow `:8166` from `.11` only (§0). Not checked yet.
- Commits `ab51c1f` and `aa3876b` are on the hub but not pushed to GitHub (no login on the hub).
