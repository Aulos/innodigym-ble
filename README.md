# innodigym-ble

Async Python library and CLI for **Innodigym** smart cable gyms over **Bluetooth Low Energy** (via [Bleak](https://github.com/hbldh/bleak)).

## Supported devices
- **P1 series (P1 Max, P1 Plus, P1 Lite)** — full support: `01` equipment info, `09 02` status, `09 04` telemetry (V6 when `protocol_version > 5`, legacy mapping for `<= 5`), standard/eccentric/chain/speed/gear mode & weight setting, `05 02` unload, handle-button state tracking, volume query/set (`0C 0B` / `0C 0D vv`).
- **Omni / X1 (`powerAdvanced` / LMJ family)** — auto-detected; verified read-only `PowerAdvCommands` queries (motor data `09 14 00`, status `09 10`, back-seat & pull-up loading `09 12`, current motor `09 16`). Weight/mode setting on Omni is intentionally **disabled** until hardware-validated.

## Hardware-verified status
Tested live on an **Innodigym P1 Plus** (`WLT3266_R22_V227.02.23`, `protocol_version = 6`):
- Reported limits: **3.0–45.0 kg per cable** (note: firmware accepted 1.0 kg in testing, so `3.0 kg` is a vendor UI minimum, not a hard firmware floor).
- Verified live: equipment info, `FFF3` radio firmware read, continuous `09 04` telemetry, setting standard weights (10 kg, 5 kg, 4 kg, 1 kg) while unloaded with `D0 05 06 00` ACKs, setting volume (query `0C 0B` and set `0C 0D vv` for values 10, 3, 1, 0), and **remote load (`05 04`) — confirmed working on P1 Plus**.
See `PROTOCOL.md` for the full protocol specification and `docs/P1_PLUS_VERIFIED.md` for raw verification logs.

## Install
From PyPI:
```bash
pip install innodigym-ble
# Optional extras:
pip install "innodigym-ble[web]"      # web UI (aiohttp)
pip install "innodigym-ble[mcp]"      # MCP server
pip install "innodigym-ble[esphome]"  # ESPHome Bluetooth proxy support
pip install "innodigym-ble[all]"      # all extras
```

From source (editable):
```bash
git clone https://github.com/Aulos/innodigym-ble.git
cd innodigym-ble
python3 -m venv .venv
source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -e .
```

## CLI usage
Close the vendor app (INNODIGYM / VT Fit) on your phone first — the machine serves one BLE central cleanly.

```bash
# Scan
innodigym-ble scan
innodigym-ble scan --all

# Read-only info & telemetry (targets by address -a and/or name substring -n)
innodigym-ble info -n "P1 Plus"
innodigym-ble monitor -n "P1 Plus"
innodigym-ble monitor -n "P1 Plus" --raw --json

# Set weight per cable while unloaded (never turns resistance on)
innodigym-ble set-weight 10 -m standard -n "P1 Plus" --watch 5
innodigym-ble set-weight 12 -m eccentric -n "P1 Plus"
# Modes: standard | eccentric | chain (alias spring) | speed

# Unload (stop resistance)
innodigym-ble unload -n "P1 Plus"

# Module forms also work without installing scripts:
python -m innodigym_ble --help
```

## Web UI (live telemetry + controls)
Optional extra (`aiohttp`); installs the `innodigym-web` command:

```bash
pip install "innodigym-ble[web]"

# Auto-connect to your machine on startup (or omit --address and Scan/Connect in the page):
innodigym-web -n "P1 Plus"
# Open http://127.0.0.1:8080
```

What it does:
- Streams live `09 04` telemetry (~0.3 s cadence) to the browser over Server-Sent Events: load state (`IDLE`/`LOADED`), mode, left/right force + target weights, reps, position, velocity, a 30-second force sparkline (with accessible summary + recent-samples table), and an event log (ACKs and `0C 09` handle-button events).
- **Set Weight & Mode** (`standard`, `eccentric`, `chain`, `speed`) via `set_weight()` while **unloaded**, using machine-reported min/max limits.
- **Connection card** auto-collapses into a compact summary bar when connected (respecting manual expand/collapse for that session) and auto-expands when disconnected with a one-tap **Connect now** / **Connect & resume auto-connect** button (manual Disconnect explicitly pauses auto-reconnect). Daily section order puts Workouts (with Start button right under the plan selector) and Resistance & Mode above Live Telemetry. Every dashboard card is collapsible (Resistance & Mode, Live Telemetry, Buzzer Volume and Event Log default collapsed on first visit with live summary lines; Workouts defaults open and auto-opens when a workout starts), with open state remembered per browser.
- **Unload / Stop Resistance** (`05 02`): always-reachable one-tap amber Unload button in a sticky top HUD (plus manual section button), no confirmation; also sent best-effort on disconnect or server shutdown. HUD also shows browser↔bridge stream health (`⚠ Stale` warning if no update arrives for >5 s even while BLE is connected), load state, and target kg. **Gym view** (auto on during non-idle workout phases or toggled manually) hides setup panels and shows large exercise artwork with phase-filtered controls, completion summary, Wake Lock and 3-2-1 rest beeps.
- **Buzzer volume** control (`0C 0D vv` + `0C 0B` readback, levels 0–10, 0 = mute) and **Event Log** — both are collapsible cards (collapsed by default like Live Telemetry, showing live summary info in the header, with open state remembered per browser).
- **Loading resistance** is done with the **physical handle button** by default. To enable remote Load (`05 04`, hardware-verified on P1 Plus), start with `--allow-load` — the UI then shows a separate confirmation-gated Load button (requires both server flag and explicit confirmation in the request).

Flags: `--port 8080`, `--host 127.0.0.1` (defaults to localhost only), `-a/--address`, `-n/--name-hint`, `--interval 0.3`, `--allow-load`, `--force-limits`, `--hard-max-kg 75`, `--data-dir` (workout plans/history dir, default `~/.local/share/innodigym-ble`), `--esphome-proxy` + `--esphome-noise-psk` (connect via an ESPHome Bluetooth proxy over TCP 6053 instead of local BlueZ — install with `.[esphome]`).
- **Persistent auto-connect & auto-reconnect**: every successful manual `/api/connect` saves the gym's BLE address and name hint to `<data-dir>/bridge_state.json`. On startup, the bridge auto-connects to `--address` if set, otherwise the saved last-connected address. While disconnected it retries every `--reconnect-interval` seconds (default **600 s = 10 min**; `0` disables periodic retries while keeping startup auto-connect). CLI flags `--auto-connect` / `--no-auto-connect` explicitly set startup auto-connect policy (overriding any saved UI pause state); without flags it restores the saved `enabled` state (explicit user **Disconnect** in UI/API pauses auto-reconnect until the next manual connect or explicit restart with auto-connect enabled). Clean shutdown (`bridge.close()` / server stop) never disables auto-connect, so restarting/updating a service or App reconnects automatically. `GET /api/state` exposes `auto_connect` (`enabled`, `address`, `interval_s`, `active`); `POST /api/autoconnect` accepts `enabled`, `address`, `name_hint`, `interval_s`, and `connect_now: true` (immediate background attempt).

### Guided workouts
- Engine `src/innodigym_ble/workout.py`: per-set targets (weight per cable, reps, mode, rest), auto-sets next weight **only while unloaded**, detects handle load/release (release debounce 1.3 s continuous unload; `<5 s` 0-rep touches return to `ready` without consuming a set; next-set baseline carries over from previous set's final counter and loading during rest starts next set immediately so between-set reps aren't lost), counts per-set reps from cumulative machine counter deltas (`rep_source` `max` default — `left`/`right` filter to one motor counter only), logs peak force, raw start/end counters and actual reps, keeps last 200 sessions. Bridge workout ticks run on a fixed timer decoupled from telemetry request timeouts.
- Plans/history persisted atomically in `<data-dir>/workout_plans.json` and `workout_history.json`.
- REST API: `GET /api/workouts`, `POST /api/workouts/save`, `POST /api/workouts/delete`, `POST /api/workout/start` (`plan_id` or inline `plan` object; `auto_set_weight` default true, `auto_unload_on_target` default false), `POST /api/workout/action` (`skip_rest`, `finish_set`, `begin_set`, `pause`, `resume`, `skip_set`, `skip_exercise`, `stop`, `dismiss`). Live state streamed over SSE under `workout` key.
- **Exercise reference images, animated GIFs/WebPs, and animated SVGs**: optional per-exercise `"image"` field (safe filename, `http(s)` URL, or base64 PNG/JPEG/GIF/WebP data URI). Upload files (max 4 MB raster, 2 MB SVG) via `POST /api/images/upload` (raw `image/*` body or JSON `{"data_base64": "..."}`) and serve via `GET /api/images/{name}` (checks `<data-dir>/images/` first, then bundled `static/exercise_images/`). Raster bytes are stored unmodified (GIF/WebP loops preserved). Animated SVGs (SMIL `animate*` / inline CSS `@keyframes`) pass a strict allowlist sanitizer (`sanitize_svg`) that strips scripts, event handlers, external `href`s, `foreignObject`, DTD/entities, and restricts CSS `url()` to internal `#` fragments; `.svg` responses also get `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'` and `X-Content-Type-Options: nosniff` so scripts cannot execute even on direct navigation (verified in Chrome inside `<img>`). Optional per-exercise boolean `"image_mirror": true` flips the artwork horizontally (`scaleX(-1)`, CSS transform on the `<img>` so animation playback never restarts and captions stay unmirrored). The workout player shows a large reference card (next exercise's image during rest), and preview thumbnails (also mirrored per exercise). The plan editor uses **exercise cards** (one card per exercise with explicit sets — never merged/split implicitly): editable `rep_source` (`max`/`min`/`left`/`right`), image dropdown of bundled + uploaded artwork (labeled; listed via `images` in `GET /api/workouts`) plus **Upload** / external URL button, **Mirror** checkbox, duplicate/move/reorder controls, `+ Mirrored twin` / `+ Add L/R pair` helpers, and a sticky Save bar. Workout `snapshot` also includes live `reps_l`/`reps_r` per-set deltas; `finish_set` is allowed while paused (unloads tension first).
- **Workout import/export — self-contained ZIP archives (with images/animations) & JSON**:
  - `GET /api/workouts/export.zip` (also `GET /api/workouts/export?format=zip`) downloads an **archive** (`innodigym-workouts-export.zip`, or `innodigym-workout-<id>.zip` for `?id=`) containing `workouts.json` (`{"format": "innodigym-workouts", "version": 1, "plans": [...], "images": [...], "missing_images": [...]}`) plus `images/<filename>` for every local image/GIF/WebP/SVG referenced by the exported plans (deduplicated; bundled or user-uploaded; fetched from the same image store `/api/images/{name}` uses). External `http(s)` URLs and data URIs stay as references in `plans` (not packed as files); unresolvable local names are listed in `missing_images`. Query params: `?id=<plan_id>` (supports starter plans as non-builtin copies) and `?presets=1`.
  - `GET /api/workouts/export` still returns plain JSON (`{"format": "innodigym-workouts", "version": 1, "plans": [...]}`) **without** image files when you only want plan definitions.
  - `POST /api/workouts/import` accepts **either a `.zip` archive** (detected by `PK` magic bytes regardless of Content-Type — restores images into `<data-dir>/images/` and rewrites plan `image` refs if a same-name file with different bytes already existed, reusing identical existing files) **or JSON** (export envelope, bare array of plans, single plan object, or `{"data": ...}`). Query param or JSON body field `on_conflict` = `rename` (default — duplicate plan IDs get fresh IDs, never overwrites; built-in starter IDs never shadowed), `skip`, or `overwrite`.
  - **Safety & atomicity** (all enforced before any file/plan is written to disk):
    - ZIP zip-slip entries (`..`, absolute paths, backslashes) ignored; entry count (1000), compressed size (64 MB) and total uncompressed size (160 MB) capped; bounded per-member reads (no `extractall`, never path traversal).
    - Archived raster images pass magic-byte signature verification and are stored **byte-unmodified** (GIF/WebP loops preserved); archived `.svg` files pass through the strict `sanitize_svg` allowlist sanitizer and are served with CSP. Rejects non-image bytes or MIME/extension mismatches.
    - All plans pass `validate_plan` first — any invalid plan rejects the whole import with **zero** image or plan files written (max 200 plans).
    - Archive import response adds `images_imported`, `images_reused`, and `missing_images` (any referenced local filenames still absent after import).
  - UI buttons in Workouts: **Export selected (.zip)**, **Export all (.zip)** (both include images/animations), **Export JSON** (plans only, no images), and **Import ZIP / JSON…** (one picker accepts either `.zip` or `.json`, auto-detected) with the conflict mode selector. Archive imports with missing image references show a clear warning banner naming how many images to re-upload.
- Starter presets: `starter_push`, `starter_pull_legs` (5 kg/cable conservative defaults — editable/saveable as custom copies).
Non-GET requests are protected against cross-site CSRF (`Origin` / `Sec-Fetch-Site` checks).

## MCP server (Model Context Protocol)
Expose gym status, workout telemetry summaries, and safe controls to MCP-compatible AI assistants. The MCP server talks HTTP/SSE to `innodigym-web` (so it never competes for Bluetooth with HA or the web UI).

```bash
pip install "innodigym-ble[mcp]"
# Stdio (default — for MCP clients that spawn a subprocess):
innodigym-mcp --bridge-url http://127.0.0.1:8080
# Or streamable HTTP (LAN clients, endpoint http://HOST:8766/mcp):
innodigym-mcp --transport streamable-http --host 0.0.0.0 --port 8766 --bridge-url http://127.0.0.1:8080
```

Client config example (stdio JSON):
```json
{
  "mcpServers": {
    "innodigym": {
      "command": "innodigym-mcp",
      "args": ["--bridge-url", "http://127.0.0.1:8080"]
    }
  }
}
```
Pi CLI alternative: `pi mcp add innodigym -- innodigym-mcp --bridge-url http://127.0.0.1:8080`.

Tools provided:
- `get_gym_status()` — connection, load state (loaded vs idle), mode, target weights, live force/reps, limits, volume.
- `measure_workout(duration_s)` — watches live telemetry over SSE for 1–30 s and returns peak/mean force, rep change, position range, and load state (great for "am I pulling / how hard am I working?" prompts).
- `scan_gyms()`, `connect_gym(address, name_hint)`, `disconnect_gym()` (sends Unload before disconnecting).
- `set_weight(weight_kg, mode)` — per-cable target while **unloaded** (never engages tension; bridge enforces loaded/limits guards).
- `unload()` — immediately removes motor resistance (`05 02`); always available while connected.
- `set_volume(volume)` — buzzer 0–10 (0 = mute).
- `load(confirm)` — **only registered when MCP server runs with `--allow-load`** (and bridge must also run with `--allow-load`). Every call requires `confirm=true` plus bridge checks (not already loaded, fresh telemetry).

## Library usage
```python
import asyncio
from innodigym_ble import InnodigymClient, MODE_STANDARD
from innodigym_ble import protocol as p

async def main():
    async with InnodigymClient("AA:BB:CC:DD:EE:FF", name_hint="P1 Plus") as c:
        info = await c.get_equipment_info()
        print(info.max_weight_kg, info.min_weight_kg, info.protocol_version)

        t = await c.poll_telemetry()
        print("reps:", t.wire_reps_l, t.wire_reps_r, "force:", t.wire_force_kg_l)

        # Set weight while unloaded (safety-checked; never sends load):
        await c.set_weight(8.0, mode=MODE_STANDARD)
        await c.unload()

        # Volume query/set (payloads 0C 0B and 0C 0D vv):
        vol = await c.request(p.cmd_volume_query(), resp_key=(0x0C, 0x0B))
        await c._write(p.cmd_volume_set(10))  # level 10

asyncio.run(main())
```
To use a callback API, set `c.on_telemetry`, `c.on_button_event`, `c.on_ack`, or `c.on_equipment_info`.

## Home Assistant integration
HACS / Marketplace-ready public repo: **https://github.com/Aulos/homeassistant-innodigym** (or add it as a custom repository in HACS / Marketplace). A copy of the custom integration also lives in `custom_components/innodigym/` (config flow UI, SSE push telemetry, weight/mode/volume controls, Unload and optional Load button). It talks to `innodigym-web` over your LAN, so Home Assistant never touches the gym's Bluetooth directly. See `docs/HOME_ASSISTANT.md` for install and automation examples.

## Safety rules built into the client
1. **Weights are per cable.** Never hardcode max weight — always use `01` info limits (and optional `--hard-max-kg` ceiling).
2. **Never turns resistance on by itself.** `05 04` (load) is never sent by `set-weight` or `monitor` and is disabled in the library unless constructed with `allow_load=True`. Load with the physical handle button.
3. **Weight changes blocked while loaded or when load state is unknown/stale** (client polls telemetry first). Override flags (`--force-limits`, `force_limits=True`) exist but still respect `--hard-max-kg` and refuse when machine reports loaded.
4. Never send OTA (`0xD1/0xD3/0xD5/0xD7`) or pairing-code (`02 00…`) commands outside intentional maintenance.

## Run tests (no BLE hardware required)
```bash
PYTHONPATH=src python -m unittest discover -s tests -v
# or, inside the .venv with the web extra installed (also runs tests/test_web.py):
.venv/bin/python -m unittest discover -s tests -v
```

## Linux BlueZ troubleshooting
If adapter is off or soft-blocked:
```bash
rfkill unblock bluetooth
bluetoothctl power on
```
On headless sessions you may need `bluetooth` group membership or `sudo` for BlueZ D-Bus access.

## CI and releases (GitHub Actions)
`.github/workflows/release.yml` runs on every push to `main` and PR:
- **Tests**: protocol/client tests on Python 3.10 (base package), full suite on Python 3.12 (`all` extras).
- **Build**: builds sdist + wheel, smoke-tests installing the wheel, uploads `dist` artifact.
- **Publish**: runs only on a **published GitHub Release** (`v*` tag matching `pyproject.toml` `version`) or a manual **Run workflow** dispatch:
  1. Re-runs tests and build.
  2. Verifies the release tag matches `version` in `pyproject.toml`.
  3. Uploads distributions to PyPI using the `PYPI_API_TOKEN` repository secret, serialized via the `pypi` environment; fails if the version already exists on PyPI so released versions never silently diverge.
  4. Attaches the `.whl` and `.tar.gz` to the GitHub Release.

To cut a release:
1. Bump `version` in `pyproject.toml` and `src/innodigym_ble/__init__.py`, commit and push to `main`.
2. Publish a GitHub Release (or run `gh release create v0.3.0 --generate-notes`).
   To publish manually without a GitHub Release: `gh workflow run release.yml --ref main`.
