# Home Assistant integration (`custom_components/innodigym`)

Native Home Assistant integration for Innodigym gyms. Home Assistant talks **over your LAN to `innodigym-web`** (HTTP + Server-Sent Events), and `innodigym-web` owns the Bluetooth link to the gym.

```text
Home Assistant (192.168.2.2:8123)
        │  HTTP POST commands + SSE push (/api/events)
        ▼
innodigym-web on this PC (http://192.168.2.18:8080)
        │  Bluetooth Low Energy (FFF1/FFF2)
        ▼
Innodigym P1 Plus
```

**Why this topology:** the P1 Plus serves one BLE central cleanly. Keeping BLE exclusively in `innodigym-web` prevents HA from fighting over Bluetooth and means every HA command passes through the bridge's safety guards.

Tested end-to-end against the official Home Assistant **`2026.12.4`** Docker image (config flow, error validation, entity creation, friendly names from `strings.json`, `number.set_value`, `select.select_option`, `button.press`, SSE push updates, and `HomeAssistantError` mapping). Zero third-party Python requirements inside HA — uses HA's built-in `aiohttp`.

## Bridge requirements on the PC (`192.168.2.18`)

`innodigym-web` must listen on a LAN-reachable address (not just `127.0.0.1`):

```bash
# Normal (no remote Load from HA; HA Load button shows unavailable):
innodigym-web --host 0.0.0.0 --port 8080 --address 57:4C:54:32:69:C2 -n "P1 Plus"

# With remote Load enabled (what the Load button needs):
innodigym-web --host 0.0.0.0 --port 8080 --address 57:4C:54:32:69:C2 -n "P1 Plus" --allow-load
```

If the bridge is restarted **without** `--allow-load`, the HA **Load** button automatically becomes `unavailable` — you don't have to change anything in HA.

## Install into Home Assistant

The folder `custom_components/innodigym` must end up inside Home Assistant's config directory, i.e.:

```text
/config/custom_components/innodigym/manifest.json
```

Any of these ways work (HA Core, Container, Supervised, or HAOS):

1. **Over SSH from another machine on the LAN** (if SSH is enabled on the HA host):
   - Copy the `innodigym-ha-integration.tar.gz` archive (contains top-level `custom_components/innodigym`) to the HA host, then extract it into HA's config dir (or find the container's `/config` bind mount and extract there) and restart HA.
2. **Via HA Samba share add-on** (HAOS): connect to `\\<HA-IP>\config` from your computer, drop the `custom_components` folder in, then restart HA.
3. **Via Studio Code Server / File Editor / Terminal & SSH add-on**: upload the contents of `custom_components/innodigym` into `config/custom_components/innodigym`, then restart HA.

**Restart Home Assistant** after copying (*Settings → System → Restart Home Assistant* or `ha core restart` / `docker restart <ha-container>`).

## Add the integration in HA

1. *Settings → Devices & Services → Add Integration*.
2. Search **Innodigym**.
3. Bridge URL defaults to `http://192.168.2.18:8080` (you can type it without `http://` too — scheme is added automatically). Click **Submit**.

If the bridge IP ever changes, use the integration's **⋮ menu → Reconfigure** — no need to delete and re-add.

## Entities created (one device: "Innodigym P1 Plus")

All entity names come from `strings.json` / `translations/en.json` and start with `Innodigym P1 Plus …`. Entity IDs below use the default generated slugs:

| Entity | Domain | Notes |
|---|---|---|
| Machine BLE connection | `binary_sensor` | ON when bridge's BLE link to the gym is connected |
| Resistance loaded | `binary_sensor` | States `Loaded` / `Idle (unloaded)` in UI; goes `unavailable` if BLE link drops (never shows stale "idle") |
| Left / Right force | `sensor` | kg, `measurement` (statistics enabled) |
| Left / Right reps | `sensor` | `total_increasing` (HA handles rep resets) |
| Resistance mode | `sensor` | `standard` / `eccentric` / `chain` / `speed` |
| Left / Right position | `sensor` | Diagnostic, enabled by default (useful for stall detection) |
| Velocity | `sensor` | Diagnostic, disabled by default (enable in entity settings if wanted) |
| Target weight (per cable) | `number` | min/max dynamically from machine `01` limits (3.0–45.0 kg), step 0.5 |
| Buzzer volume | `number` | 0–10 slider (0 = mute) |
| Mode | `select` | `standard`, `eccentric`, `chain`, `speed` |
| **Unload (stop resistance)** | `button` | Sends `05 02` — cuts resistance remotely. Safe direction. |
| **Load resistance (05 04)** | `button` | Available only when bridge runs `--allow-load`, machine connected and NOT loaded. Sends `{"confirm": true}` to bridge. |
| Reconnect gym (BLE) | `button` | Available whenever bridge HTTP is reachable — use if machine BLE link drops |

### Safety behavior
- **Weight/mode changes while loaded are refused server-side.** When called from the HA UI, HA shows a red error toast with the bridge's exact message (e.g. *"Machine reports LOADED. Stop/unload via handle button before changing weight or mode."*). In automations, such a refusal raises `HomeAssistantError` and fails that step.
- **Load is disabled unless both gates pass:** bridge started with `--allow-load` AND bridge-side checks pass (explicit confirmation payload, machine connected, not already loaded, fresh telemetry `< 5 s` old).
- **Live updates:** SSE pushes discrete changes (`loaded`, `connected`, `reps`, `mode`, `set weight`, `volume`) immediately and coalesces continuous force/position updates to ~1 Hz so HA's recorder database isn't flooded. If SSE drops, HA reconnects automatically with backoff and falls back to HTTP polling every 15 s.

## AI Assistant Tool Provider (v0.2.0+)
Version 0.2.0 registers a native `llm.API` named **Innodigym** via `llm.async_register_api`. In your HA AI assistant's options (**Tool Providers**, alongside **Device control**), tick the **Innodigym** chip. Exposes `innodigym__get_status`, `innodigym__measure_workout`, `innodigym__set_weight`, `innodigym__unload`, `innodigym__load` (requires `confirm: true` + bridge `--allow-load`), and `innodigym__set_volume` — tested end-to-end on HA `2026.12.4` through HA's own LLM/MCP pipeline. Also auto-exposed over HA's MCP Server at `/api/mcp/innodigym-<entry_id>`.

## Nice extras in Lovelace & Automations

### 1. Dashboard Load button with an extra tap-confirmation popup
The entity button itself presses directly when tapped in HA. If you want a confirmation dialog before firing `05 04`, use a Lovelace button card like this:

```yaml
type: button
name: Load resistance
icon: mdi:weight-lifter
tap_action:
  action: perform-action
  perform_action: button.press
  target:
    entity_id: button.innodigym_p1_plus_load_resistance_05_04
  confirmation:
    text: Apply motor resistance now? Hold the handle or stand clear of cables.
```

Pair it with a second button card calling `button.innodigym_p1_plus_unload_stop_resistance` (or `confirm` disabled so Unload fires instantly).

### 2. Auto-unload after N minutes continuously loaded
Safety net in case tension is left on with nobody pulling:

```yaml
automation:
  - alias: Innodigym auto-unload after 3 min loaded
    triggers:
      - trigger: state
        entity_id: binary_sensor.innodigym_p1_plus_resistance_loaded
        to: "on"
        for: "00:03:00"
    actions:
      - action: button.press
        target:
          entity_id: button.innodigym_p1_plus_unload_stop_resistance
```

(Add a `notify.mobile_app_<your_phone>` action too if you want a push notification.)

### 3. Guard `set weight` in scripts/automations so they don't fail mid-set
Because weight changes are blocked while loaded, guard scripted weight presets with a state condition:

```yaml
script:
  bench_15kg_standard:
    sequence:
      - condition: state
        entity_id: binary_sensor.innodigym_p1_plus_resistance_loaded
        state: "off"
      - action: select.select_option
        target:
          entity_id: select.innodigym_p1_plus_mode
        data:
          option: standard
      - delay: "00:00:00.5"
      - action: number.set_value
        target:
          entity_id: number.innodigym_p1_plus_target_weight_per_cable
        data:
          value: 15
```

*(Small `0.5 s` delay between mode and weight is intentional: changing mode also re-sends the current target weight, so let mode settle first.)*

## Voice assistants (Assist / Google / Alexa)
Entities only become voice-controllable in Assist if you **expose** them (*Settings → Voice assistants → Expose*). For safety, expose `number` target weight, `select` mode, and the **Unload** script/button, and **do not expose the Load button** to voice assistants (misheard "unload"/"load" commands are not a great way to apply motor tension).
