# Innodigym P1 Series Bluetooth LE Protocol Specification

Applies to: **Innodigym P1 family** (`P1 Lite`, `P1 Plus`, `P1 Max`) smart cable strength machines
using the vendor's P1 / `LLZ` ("powerBoard") BLE protocol — as implemented in the Android apps
**INNODIGYM** (`com.innodigym.power`, analyzed `0.1.2` and `0.0.10`) and **VT Fit**
(`com.renhesports.rh_fitness_flutter`, analyzed `1.3.3` build `26082002`).

Cross-checked against public **P1 Max hardware captures** (`josephcoz/innodigym` and
`mrepetto94` in `9thLevelSoftware/Project-Phoenix-MP#610`).

Confidence labels:
- **[wire]** — directly observed on physical hardware by public captures.
- **[code]** — verified directly in disassembly or by executing the app's own ARM machine code.
- **[inferred]** — reasoned from names/structure; needs on-device confirmation.
- **[unknown]** — not established.

> **Validation scope:** No physical P1 Plus was on hand. P1 Plus is explicitly handled by the
> app's P1 (`powerBoard` / `PowerModel`) code path (including an exact `"P1 Plus"` scan-name
> case), so P1 Plus uses this protocol family. Per-model limits (max/min weight, type word,
> telemetry version) must be read from the machine at runtime — not hardcoded from P1 Max.

---

## 1. Safety rules (mandatory)

1. **Weights are per cable.** Commands set force per motor. P1 Max reports max 75.0 kg and min 2.0 kg **per cable**; P1 Plus / Lite limits differ — always read them from the `01` equipment-info reply.
2. **Load (`05 04`) turns motor resistance ON.** Never turn resistance on automatically. Let the user load via the physical handle / machine button. Never send `05 04` from unattended software.
3. **Never change weight or mode while the machine is loaded.** (Vendor UI blocks this too.)
4. **Never send** unless intentionally performing that exact maintenance action:
   - **OTA / bootloader** frames (`0xD1`, `0xD3`, `0xD5`, `0xD7` opcodes).
   - **Binding / device code writes** (`02 00 1F 00 A8 …`, `getReCode`) — can overwrite device pairing code.
   - **BLE reboot** (`0C 00`) and **settings/unit writes** (`03 01 …`) during normal use.
5. Close the vendor app before connecting from your own client (single-controller link).

---

## 2. BLE transport & GATT

| Item | Value | Notes |
|---|---|---|
| Vendor service UUID | `0000fff0-0000-1000-8000-00805f9b34fb` (`FFF0`) | Primary control service **[wire][code]** |
| Notify characteristic | `0000fff1-0000-1000-8000-00805f9b34fb` (`FFF1`) | **Machine → client**. Enable notifications (`setNotifyValue(true)` → CCC descriptor `0x2902` = `01 00`), then receive `FFF1` indications/notifications. **[wire][code]** |
| Write characteristic | `0000fff2-0000-1000-8000-00805f9b34fb` (`FFF2`) | **Client → machine**. Write **without response** (`withoutResponse=true` / `write_without_response`). Each command is one complete frame in a single GATT write — the app does not split frames at write time. **[wire][code]** |
| Radio firmware read | `0000fff3-0000-1000-8000-00805f9b34fb` (`FFF3`) | **Read** → ASCII radio firmware string, NUL-terminated. Examples: `WLT3266_R22_V227.02.21\0`, `WLT3266_R22_V227.02.23`. **[wire]** |
| Heart-rate service | `180D` | Advertised alongside `FFF0`. Not used for force control (app handles HR straps in separate watch/HR code with `180D`/`2A37`). **[wire]** |

### Connection behavior
- **Bonding:** Not required for read-only commands. Tested on Linux BlueZ without bonding **[wire]**.
- **Handshake:** No authentication/handshake exchange is required before commands. Sending `01` (equipment info) or `09 04` (telemetry) immediately after subscribing to `FFF1` works **[wire]**.
- **Idle link is silent:** Simply connecting and subscribing to `FFF1` produces **no notifications** for 20–25 s **[wire]**. Replies come in response to client requests.
- **Telemetry is polled, not pushed:** When vendor polling stops, the telemetry stream stops immediately even if another app keeps the BLE link open **[wire]**.
- **MTU:** App code does not force an `mtu` on connect (no app-level `requestMtu` calls). Reported MTU on macOS CoreBluetooth: **185** **[wire]**. Largest standard P1 request frames are 7–11 bytes on wire (vendor name-setting frames are 20 bytes). Default MTU (23 → 20-byte ATT payload) suffices for sending all P1 commands; 40-byte unescaped telemetry replies arrive as single `FFF1` notifications when link MTU allows (or rely on standard ATT notification size — MTU 185 observed on vendor sessions).
- **App timing constants [code]:**
  - BLE connect timeout: **3.0 s** (`Duration` `0x2dc6c0` µs).
  - Initial equipment-info poll (`01`): every **200 ms** (`0x30d40` µs) until equipment info is received.
  - Main query/send timer: every **299 ms** (`0x48ff8` µs ≈ **300 ms**) — matches measured ~300 ms telemetry poll cadence **[wire]**.
  - Separate non-query command send timer logs a **150 ms** poll message for queued command packets.
  - After subscribing: vendor app requests `09 02` status initially; `0C 0B` (volume query) is also sent ~1 s after connect **[wire]**.

---

## 3. Discovery & identifying a P1 Plus

### Advertisement fields
- **Advertised services:** `FFF0` (and `180D` observed on P1 Max). App's P1 scan (`PowerModel.startScan`) filters `withServices = [FFF0, 1826]` **[code]**.
- **Advertised name:** P1 Max observed as `"P1 MAX"` **[wire]**; P1 Plus explicitly handled as exact name **`"P1 Plus"`** **[code]** (case/spacing-sensitive comparison in `platformName == "P1 Plus"`). Community scans often see generic prefixes — do not rely on name alone; verify manufacturer data and `01` reply.
- **Manufacturer data (BLE AD company block):**
  - Bluetooth SIG company ID **`0x912F`** (on-air little-endian bytes `2F 91` — FlutterBluePlus exposes key integer `0x912F`) or vendor/OEM ID **`0xCB90`** **[code]**.
  - P1 Max observed payload for key `0x912F`: **`00 1F 00 A8 5D CB`** (6 bytes) **[wire]**.

### Manufacturer payload layout (6-byte P1 manufacturer payload)
If `M` = manufacturer payload bytes for company ID `C` (`len(M) >= 6`):

| Bytes of `M` | Field | P1 Max example | Notes |
|---|---|---|---|
| `M[0..1]` | `type_word` = BE16 | `00 1F` → **`0x001F` (31)** | App's `RHDeviceType.fromInt(type_word)`: `30` (`0x001E`) or `31` (`0x001F`) → `powerBoard`; `32` → `trainBench`; `33` → `softPower`. All map to the P1 `PowerModel` handler **[code]**. |
| `M[2..3]` | `brand` word = BE16 | `00 A8` → `0x00A8` (168) | Matches `brandCode` in `01` reply. |
| `M[4..5]` | `device_code` / serial word = BE16 | `5D CB` → `0x5DCB` | Per-unit/revision value; also in `01` reply bytes `P[5..6]`. |

Note on byte order of manufacturer list in the app: the app prepends `BE16(company_id)` to the payload
(`B = [0x91, 0x2F] + M`), so `B[0..1]` = company, `B[2..3]` = `type_word`, `B[4..5]` = brand, `B[6..7]` = code. Company bytes in `B` are **big-endian** (`0x91 0x2F` for company `0x912F`) even though BLE air encoding is little-endian (FlutterBluePlus strips company ID from payload into the map key).

### Exact `"P1 Plus"` override in vendor app [code]
If `platformName == "P1 Plus"`:
1. `rhDeviceType` is forced to **`powerBoard`** (value 31).
2. `type` is forced to **`31` (`0x1F`)**, `brand` to **`168` (`0xA8`)**, `serial`/`deviceId` default to **`24025` (`0x5DD9`)** for scan-list display.
3. Company ID filter (`0x912F` or `0xCB90`) still applies afterward.

If a P1 Plus unit advertises a slightly different name string, the manufacturer `type_word` (`0x001E`/`0x001F`) path still classifies it into the P1 `PowerModel` family.

---

## 4. Wire framing, CRC, and escaping

### 4.1 Unescaped logical frame (`F`)
Total unescaped length `N = len(payload) + 6` bytes:

```
offset 0      : 0xF5                 (SOF)
offset 1..2   : N as uint16 LE       (len_lo, len_hi; len_hi = 0x00 for N < 256)
offset 3..N-4 : payload (opcodes + parameters, K = N-6 bytes)
offset N-3..N-2: CRC-16 uint16 LE    (crc_lo, crc_hi)
offset N-1    : 0xFA                 (EOF)
```

### 4.2 CRC-16 [code][wire]
- **Reflected polynomial:** `0xA327` (right-shift form). In standard catalogue notation: `poly = 0xE4C5`, `refin = true`, `refout = true`.
- **Init:** `0xFFFF`. **Final XOR:** none (`xorout = 0x0000`).
- **Coverage:** unescaped bytes `F[0 : N-3]` — i.e. `0xF5`, the **unescaped** `len_lo`/`len_hi`, and all `payload` bytes. CRC bytes themselves and trailing `0xFA` are excluded.
- **Byte order on wire:** **little-endian** (`crc & 0xFF` first, then `(crc >> 8) & 0xFF`).

Reference CRC:
```python
def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA327 if (crc & 1) else (crc >> 1)
    return crc
```

### 4.3 Outgoing escaping (`encryptCmd`, client → machine)
1. Build unescaped frame with `len = len(payload) + 6` in bytes 1..2 and compute CRC over that unescaped header + payload.
2. Append the 2 CRC bytes and trailing `0xFA`.
3. If escaping is enabled (`need_split = True` — used for **all normal P1 commands**):
   - Leave byte 0 (`0xF5`) and last byte (`0xFA`) unchanged.
   - For every other byte `b` (length bytes, payload, CRC bytes): if `b >= 0xF0` (`0xF0..0xFF`), emit **`F0` then `(b & 0x0F)`**. Otherwise emit `b` unchanged.
     - `0xEF` is **not** escaped. `0xF0` → `F0 00`, `0xF4` → `F0 04`, `0xF5` → `F0 05`, `0xFA` → `F0 0A`.
   - Rewrite **byte 1** of the final escaped buffer to the **total on-wire (escaped) frame length**. Byte 2 stays `0x00` (for `< 256`-byte frames).
4. If `need_split = False`: no escaping at all; byte 1 = unescaped length. Vendor uses this only for `0C 03` name, `0C 06` music-name, and `02 00…` device-code writes. Machine replies use escaping.

### 4.4 Incoming unescaping & verification (`receiveDecodeCmd` + `checkCRC`)
**Important:** machine-sent frames on the wire may carry the **pre-escape (unescaped)** length in wire byte 1 (e.g. an 11-byte escaped wire frame starting `F5 0A 00 …`). Therefore **do not reject a frame because wire byte 1 differs from the on-wire byte count**.

Exact vendor receiver algorithm (verified by executing its ARM code):
1. Require `len(wire) >= 7`, `wire[0] == 0xF5`, `wire[-1] == 0xFA`.
2. Scan `i` from `2` while `i < len(wire) - 1` building `body`:
   - If `wire[i] == 0xF0` and `i + 1 < len(wire) - 1` and `wire[i+1] < 0xF0`: append `wire[i] | wire[i+1]` to `body`, advance `i += 2`.
   - Else: append `wire[i]`, advance `i += 1`.
   - Then append `wire[-1]` (`0xFA`).
3. Insert `0xF5` (`wire[0]`) at `body` index `0`, then insert the **unescaped total length** (`len(body) + 1`) at index `1`. Result `F` now has `F[0]=F5`, `F[1]=unescaped_length`, `F[2]=original len_hi`, and `len(F)` = unescaped frame length.
4. Compute `crc16(F[:-3])` and compare with little-endian `uint16` in `F[-3:-1]`. Discard on mismatch (or log warning).
5. **Special vendor exception:** if CRC fails **but** unescaped `F` has **length 14** and its first 8 bytes equal `F5 0E 00 09 02 00 00 00`, vendor `PowerModel` still passes it to `PowerRepository.handleCharacteristic`. (Optional to support.)

### 4.5 Reassembling a byte stream from `FFF1` notifications
With normal `need_split=True` framing, `0xF5` and `0xFA` never appear inside an escaped body, so frames are cleanly delimited by scanning for `0xF5` through the next `0xFA` and validating via `unescape_frame` (§4.4). If you also receive unescaped vendor-sent frames containing raw `F0`/`FA`, validate length and CRC and resync on `0xF5` on failure.

### 4.6 Worked framing examples (all verified)
| Payload (hex) | `need_split` | Full on-wire frame (hex) | Note |
|---|---|---|---|
| `01` | true | `F5 07 00 01 26 D8 FA` | Equipment info request |
| `09 02` | true | `F5 08 00 09 02 61 57 FA` | Status request |
| `09 04` | true | `F5 08 00 09 04 16 77 FA` | Telemetry request |
| `0C 0B` | true | `F5 09 00 0C 0B F0 04 01 FA` | Volume query; CRC byte `F4` escaped to `F0 04`; length byte `09` (on-wire 9 B) |
| `05 06 00 32` (5 kg standard) | true | `F5 0A 00 05 06 00 32 1B 12 FA` | 5.0 kg/cable (`0x0032` = 50 tenths) |
| `05 06 01 F4` (50 kg standard) | true | `F5 0B 00 05 06 01 F0 04 6A 8A FA` | Payload byte `F4` → `F0 04`; length byte `0B` (11 wire B) |
| `05 06 01 F4` | false | `F5 0A 00 05 06 01 F4 6A 8A FA` | No escaping, CRC identical |
| `F5 FA F0 EF 9C` (test) | true | `F5 0E 00 F0 05 F0 0A F0 00 EF 9C E0 74 FA` | Shows `F5→F0 05`, `FA→F0 0A`, `F0→F0 00`, `EF` unchanged |

---

## 5. Client → machine command reference (P1 / `PowerModel` family)

Write these to characteristic **`FFF2`** with **write-without-response**, framed per §4 (use `need_split=True` for every command in §5.1–§5.4).

### 5.1 Read-only / status commands (safe — never turn motor resistance on)

| Command | App builder name | Payload (hex) | Exact framed wire bytes (hex) | Response |
|---|---|---|---|---|
| **Equipment info** | `getMainInfo_01Data` | `01` | `F5 07 00 01 26 D8 FA` | `01` equipment-info notification (§6.2) **[wire][code]** |
| **Device status** | `getDeviceState0902CMD` | `09 02` | `F5 08 00 09 02 61 57 FA` | `09 02` status notification (§6.5) **[wire][code]** |
| **Workout telemetry / sport data** | `getSportData` (method name is `getSportData`, payload is `09 04`) | `09 04` | `F5 08 00 09 04 16 77 FA` | `09 04` telemetry notification (§6.3) **[wire][code]** |
| **Buzzer volume query** | `getVolumeCMDShow` | `0C 0B` | `F5 09 00 0C 0B F0 04 01 FA` | `0C 0B vv` (`vv` = volume level; `0x0A` = 10 observed), often followed by `0E 00` **[wire]** |

### 5.2 Resistance mode & weight commands

Send **only while unloaded**, and keep `min_weight ≤ weight ≤ max_weight` (per cable, from `01` reply).
Weight encoding: **big-endian 16-bit integer in tenths of a kg** (`tenths = int(weight_kg * 10)`), so `5.0 kg` = `50` = `00 32`, `50.0 kg` = `500` = `01 F4` (escaped as `01 F0 04`).

| Mode name (UI / internal) | Mode byte | App builder | Payload format | Example payload & wire hex |
|---|---|---|---|---|
| **Standard** (constant force; `HengLi` 恒力; `sport_mode_standard`) | `0x06` | `getHengLiCMD` | `05 06 hh ll` | 5 kg/cable: payload `05 06 00 32` → wire `F5 0A 00 05 06 00 32 1B 12 FA` |
| **Eccentric** (`LiXin` 离心; `sport_mode_lixin`) | `0x08` | `getLiXinCMD` | `05 08 hh ll` | 10 kg: payload `05 08 00 64` → wire `F5 0A 00 05 08 00 64 05 B4 FA` |
| **Chain / Spring** (`TanLi` 弹力; app i18n "Spring Mode", community "Chain mode") | `0x0A` | `getTanLiCMD` | `05 0A hh ll` | 15 kg: payload `05 0A 00 96` → wire `F5 0A 00 05 0A 00 96 99 65 FA` |
| **Gear Mode** (`sport_mode_gear`) | `0x0C` | `getGearCMD` | VT Fit: `05 0C 00 gg` (`gg` = gear param). INNODIGYM `0.1.2`: **hardcoded `05 0C 00 02`** | `0.1.2` default wire: `F5 0A 00 05 0C 00 02 BC 2F FA` |
| **Speed / Isokinetic** (app i18n "Isokinetic Mode"; community "Speed mode"; `sport_mode_speed`) | `0x0D` | `getSpeedCmd` | `05 0D hh ll` | 20 kg: payload `05 0D 00 C8` → wire `F5 0A 00 05 0D 00 C8 BE 12 FA` |

Mode behavior notes:
- **Eccentric (`0x08`):** the weight parameter is the **return/eccentric force**; pulling outward applies roughly **half** that force (measured on P1 Max: at "10", machine applies 5.0 on pull-out and 10.0 on return) **[wire]**.
- **Chain/Spring (`0x0A`):** resistance increases with cable extension (app description: *"Resistance increases with the distance pulled… resembling the stretching characteristics of a spring"*) **[inferred from UI description; payload verified]**.
- **Mode byte normalization in app (`LLZPowerMode.fromInt`):** maps `0x06`, `0x08`, `0x0A`, `0x0C`, `0x0D` to their respective `LLZPowerMode` enum values; **any other value falls back to Standard (`0x06`)** **[code]**.

### 5.3 Load / Unload (resistance state)

| Command | Payload | Framed wire hex | Safety status |
|---|---|---|---|
| **Unload / stop resistance** | `05 02` | `F5 08 00 05 02 EE E2 FA` | Safe to stop resistance **[wire][code]**. Generated by `getOutageCMD(false)` / unload paths. |
| **Load (turn resistance ON)** | `05 04` | `F5 08 00 05 04 99 C2 FA` | **DANGER — do not send automatically.** Generated by `getOutageCMD(true)`. The person should load via handle button. |

`getOutageCMD` selects byte 1 of payload from a boolean: `false` → `02`, `true` → `04` (`05 02` vs `05 04`) **[code]**.

### 5.4 Settings & device-maintenance frames (avoid in normal clients)

| Purpose | Builder | Payload | Framed wire (example) | Status |
|---|---|---|---|---|
| Set buzzer volume | `getVolumeCMDCtrl` | VT Fit: `0C 0D vv`. `0.1.2`: hardcoded `0C 0D 02` | `0.1.2`: `F5 09 00 0C 0D 02 16 54 FA` | **[code]** |
| Set unit (kg / lb) | settings `03 01` family | `03 01 01 00 00 uu` (`uu=0` kg, `uu=1` lb) | kg: `F5 0C 00 03 01 01 00 00 00 79 3D FA`; lb: `F5 0C 00 03 01 01 00 00 01 8D 53 FA` | **observed** in VT Fit traffic **[wire]** |
| Custom device config (`03 01`) | `getDeviceConfig` | VT Fit: `03 01 a b c d` where `d = (0 if flag else 1)`. `0.1.2`: fixed `03 01 00 00 00 00` | `0.1.2`: `F5 0C 00 03 01 00 00 00 00 04 80 FA` | Payload **[code]**; parameter meanings of `a,b,c` **[unknown]** |
| Reboot BLE module | `getReBootBlue` | `0C 00` | `F5 08 00 0C 00 99 0F FA` | **[code]** — **do not send** |
| Set BLE name | `getReBLEName` | `0C 03` + 12-byte UTF-8 name buffer (truncate to 12 B if >12, else pad with `0x00` to 12 B). Total payload 14 B, total frame 20 B, **`need_split=False`** | Empty-name native: `f5 14 00 0c 03 00…00 fe c0 fa` | Layout **[code]** — **do not send casually** |
| Set music name | `getReMusicName` | `0C 06` + 12-byte padded buffer (`need_split=False` in VT Fit) | `F5 14 00 0C 06 …` | Layout **[code]** — avoid |
| Device code / pairing write | `getReCode` | VT Fit: `02 00 1F 00 A8 hh ll` (`code` BE16, `need_split=False`). `0.1.2`: hardcoded `02 00 1F 00 A8 59 DA` | `0.1.2`: `F5 0D 00 02 00 1F 00 A8 59 DA 47 DF FA` | **[code]** — **never send on a machine you don't intend to re-pair** |

### Command acknowledgements from machine
Many commands are acknowledged with **`D0 cc ss …`** notifications on `FFF1` (see §6.6). Do not assume every request produces `D0` (e.g. read requests `01`, `09 02`, `09 04`, `0C 0B` reply with their data payloads; `05 xx` and `03 01` writes produce `D0 …` acks in captures).

---

## 6. Machine → client messages

All arrive as notifications on **`FFF1`**. After unescaping and CRC verification (§4.4), you have full unescaped frame **`F`** and payload **`P = F[3:-3]`**.
Relation used throughout: **`F[k] = P[k - 3]`** (so payload byte `P[0]` is `F[3]`, `P[1]` is `F[4]`, etc.).

### 6.1 App message dispatch summary [code]

| `P[0]` opcode | `P[1]` subcode | Meaning / vendor handler |
|---|---|---|
| `0x01` | — | Equipment information (`_handleDeviceInfo`) |
| `0x09` | `0x02` | Equipment status (`_handleDeviceStatus`) |
| `0x09` | `0x04` | Telemetry: `protocol_version > 5` → **V6** parser; `<= 5` → legacy parser (when `type` ∈ `{30,31,32}`; `type = 33` `softPower` uses separate `33` parser) |
| `0x09` | `0x06` | `09 06` HCJ data (`_handleHCJData`; fields **[unknown]**) |
| `0x0C` | `0x0B` | Buzzer volume value (`_handleDeviceVolume`) |
| `0x0C` | `0x03`, `0x06`, `0x0D` | Routed to app event stream as `BlueAckEnum` events (`blueName`, `musicName`, `bobaoVolume` — **[inferred]** exact enum mapping) |
| `0xD0` | `cc` | Command ACK for command family `cc` (mapped to `BlueAckEnum` app events) |

---

### 6.2 `01` — Equipment information

Reply to `01` (also polled initially until received). Observed P1 Max payload (`P`, 25 bytes):
`01 00 1F 00 A8 5D CB 00 02 EE 00 14 0A 15 00 00 64 00 64 00 64 00 01 00 32`
(Full unescaped `F` length `N = 31` = `0x1F`.)

| `P` offset | Full `F` offset | Size / order | Field | P1 Max example value | Confidence |
|---|---|---|---|---|---|
| `P[0]` | `F[3]` | 1 B | Opcode `0x01` | `01` | **[wire]** |
| `P[1..2]` | `F[4..5]` | 2 B BE | **`device_type`** (`equipmentTypeRaw`): `0x001F` (31) = `powerBoard` on P1 Max. Values `30`/`31` map to `powerBoard`, `32` → `trainBench`, `33` → `softPower` in app. | `0x001F` (31) | **[wire][code]** |
| `P[3..4]` | `F[6..7]` | 2 B BE | **`brand_code`**: brand identifier (`PowerAdvancedData.brandCode`). | `0x00A8` (168) | **[code]** |
| `P[5..6]` | `F[8..9]` | 2 B BE | **`device_code`**: per-unit / hardware code word (`deviceCode`; matches last 2 manufacturer-adv bytes `5D CB`; another unit had `5D C3`). | `0x5DCB` | **[wire][code]** |
| `P[7]` | `F[10]` | 1 B | Raw byte stored in data slot `0x173`. | `00` | Byte map **[code]**, meaning **[unknown]** |
| `P[8..9]` | `F[11..12]` | 2 B BE | **`max_weight` in 0.1 kg tenths per cable** (`max_weight_kg = value / 10`). Copied into `RHBluetoothDeviceInfo.maxWeight`. | `0x02EE` = 750 → **75.0 kg** | **[wire][code]** |
| `P[10..11]` | `F[13..14]` | 2 B BE | **`min_weight` in 0.1 kg tenths per cable** (`min_weight_kg = value / 10`). | `0x0014` = 20 → **2.0 kg** | **[wire][code]** |
| `P[12]` | `F[15]` | 1 B | Byte stored in slot `0x167` (candidate volume/config level byte — `10` on Joe's unit, same as default volume). | `0x0A` (10) | Byte map **[code]**, meaning **[inferred]** |
| `P[13]` | `F[16]` | 1 B | **`protocol_version`** — controls telemetry parser selection: **`> 5` → V6 telemetry**, **`<= 5` → legacy telemetry** (verified by running app handler on values `0x15`, `0x06`, `0x05`, `0x00`). | `0x15` (21) on `…V227.02.21`; `0x06` (6) on `…V227.02.23`. **Both > 5 → V6.** | **[code]** (verified empirically via emulation) + **[wire]** |
| `P[14..24]` | `F[17..27]` | 11 B | Tail: on P1 Max `00 00 64 00 64 00 64 00 01 00 32` (three `0x0064` = 100 BE words and `00 01` / `00 32`). | (raw) | Bytes **[wire]**; meanings **[unknown]** |

**Important:** do **not** check `protocol_version == 6` — check `protocol_version > 5` (like the vendor app does), because real P1 Max units report both `6` and `21`.

---

### 6.3 `09 04` — Telemetry, V6 layout (`protocol_version > 5`)

34-byte payload `P` (`P[0]=0x09, P[1]=0x04`, 32 data bytes; total unescaped frame `F` = **40 bytes**).

Real mid-set P1 Max capture (`josephcoz` test vector, hardware-verified):
```
P offsets: 0  1  2  3  4  5  6  7  8  9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33
P hex:     09 04 04 04 06 06 00 00 00 32 00 32 00 32 00 32 00 0d 00 15 16 12 01 89 00 02 00 13 00 00 00 35 00 00
```
On this exact vector, hardware confirmed: loaded = (True, True), set weight = (5.0, 5.0) kg, force = (5.0, 5.0) kg, reps = (13, 21), positions = (393, 2).

Complete V6 byte table:

| `P` offset | Full `F` | Size / order | Wire field meaning | Units / encoding & notes | Confidence |
|---|---|---|---|---|---|
| `P[0..1]` | `F[3..4]` | 2 B | Message ID `09 04` | Fixed `09 04` | **[wire]** |
| `P[2]` | `F[5]` | 1 B | **Left / primary load state** | `0x02` = unloaded, `0x04` = loaded (`0x04` on sample). App stores this byte into state slot `0x133`. | **[wire][code]** |
| `P[3]` | `F[6]` | 1 B | **Right load state** (on wire) | `0x02` unloaded / `0x04` loaded (`0x04` on sample). Joe's L/R pair at `P[2..3]`. | **[wire]** |
| `P[4]` | `F[7]` | 1 B | **Mode byte (left / primary sport mode)** | `0x06` standard, `0x08` eccentric, `0x0A` chain/spring, `0x0C` gear, `0x0D` speed. App passes **`P[4]`** to `LLZPowerMode.fromInt` to set `mode` enum field. (`0x06` on sample.) | **[wire][code]** |
| `P[5]` | `F[8]` | 1 B | **Right mode byte** (on wire) | Same mode codes (`0x06` on sample; L/R modes at `P[4]`/`P[5]`). | **[wire]** |
| `P[6]` | `F[9]` | 1 B | Reserved / zero | `0x00` in P1 Max captures. | Byte **[wire]**, meaning **[unknown]** |
| `P[7]` | `F[10]` | 1 B | Secondary status/mode byte | Stored into data slot `0x33` (64-bit int) by V6 handler; `0x00` on sample. Exact role not confirmed. | Byte map **[code]**, role **[unknown]** |
| `P[8..9]` | `F[11..12]` | 2 B BE | **Left set weight** | **0.1 kg** (`value / 10` kg; `0x0032` = 5.0 kg). Also written into `leftWeightOriginal` struct field for modes `0x06`, `0x08`, `0x0D` in `0.1.2`. | **[wire][code]** |
| `P[10..11]` | `F[13..14]` | 2 B BE | **Right set weight** | **0.1 kg** (`value / 10` kg; `0x0032` = 5.0 kg). | **[wire]** |
| `P[12..13]` | `F[15..16]` | 2 B BE | **Left current motor force** | **0.1 kg** (`value / 10` kg; `0x0032` = 5.0 kg on sample; app stores this BE16 into slot `0x15b` — verified value `50`). | **[wire][code]** |
| `P[14..15]` | `F[17..18]` | 2 B BE | **Right current motor force** | **0.1 kg** (`value / 10` kg; `0x0032` = 5.0 kg on sample). | **[wire]** |
| `P[16..17]` | `F[19..20]` | 2 B BE | **Left rep counter (`leftCount`)** | Integer **running cumulative count** (`13` on sample). Does **not** reset per set — calculate deltas between set boundaries in your client. | **[wire][code]** |
| `P[18..19]` | `F[21..22]` | 2 B BE | **Right rep counter (`rightCount`)** | Running cumulative integer (`21` on sample; also matches `mrepetto94`'s verified full-frame offsets `19–20` and `21–22` BE16). | **[wire][code]** |
| `P[20]` | `F[23]` | 1 B | **Left frequency / per-rep metric** | Raw byte (`22` = `0x16` on sample). Named `leftFrequency` in app (`0x13f`). Physical unit **[unknown/inferred]** (observed `0x12`–`0x18` range). | Name/map **[code]**, unit **[inferred]** |
| `P[21]` | `F[24]` | 1 B | **Right frequency / per-rep metric** | Raw byte (`18` = `0x12` on sample). Named `rightFrequency` in app (`0x143`). | Name/map **[code]**, unit **[inferred]** |
| `P[22..23]` | `F[25..26]` | 2 B BE | **Left cable position / length (`leftLength`)** | Big-endian unsigned position (`0x0189` = `393` on sample). Near `0` at rest, rises as cable is pulled out. App stores in `leftLength` slot `0x147`. | **[wire][code]** |
| `P[24..25]` | `F[27..28]` | 2 B BE | **Right cable position / length (`rightLength`)** | Big-endian unsigned position (`0x0002` = `2` on sample). App stores in `rightLength` slot `0x14b`. | **[wire][code]** |
| `P[26..27]` | `F[29..30]` | 2 B BE | **Left speed / power magnitude word** | BE16 (`0x0013` = `19` on sample). App V6 parser stores this exact BE16 into slot `0x14f`. Joe grouped `P[26..29]` as speed magnitude/power. | Bytes/slot **[code]**, unit label **[inferred]** |
| `P[28..29]` | `F[31..32]` | 2 B BE | Second speed / power word on wire | BE16 (`0x0000` on sample). Not mapped into the 15 main struct slots by `0.1.2` V6 parser; keep raw if analyzing speed curves. | Wire **[wire]**; role **[inferred/unknown]** |
| `P[30..31]` | `F[33..34]` | 2 B BE (signed*) | **Velocity word** | **Negative while cable is pulled out, positive on return** per hardware observation. App stores into slot `0x15f` using a **non-standard signed conversion** — see formula box below. | Sign behavior **[wire]**; formula **[code]** verified |
| `P[32..33]` | `F[35..36]` | 2 B | Remaining velocity group bytes | `00 00` on sample (part of Joe's `P[30..33]` velocity group). Role of last 2 bytes **[unknown]**. | Wire **[wire]**, role **[unknown]** |

**Signed velocity formula used by the vendor app (`P[30..31]` → slot `0x15f`):**
```python
u = (P[30] << 8) | P[31]
app_velocity_value = u if u <= 0x7FFF else (u - 65535)   # = -(0xFFFF - u)
```
Why: app formats `u` as a 16-character binary string, inverts bits via string replace (`0→6`, `1→0`, `6→1`), parses as base-2 integer, and **negates** the inverted magnitude — **one's-complement negation**, which is **+1 higher** than standard two's-complement `int16` (`u - 65536`).
Verified native examples: `0x0035 → 53`, `0x7FFF → 32767`, `0x8000 → -32767`, `0xFFFE → -1`, `0xFF9C → -99` (standard `int16` would be `-100`), `0xFFFF → 0` (standard `int16` would be `-1`).
- Use `u - 65535` (or `-(~u & 0xFFFF)`) to **match vendor app values**.
- Use standard `int16` (`u - 65536` when `u & 0x8000`) if you want mathematically exact two's-complement velocity and prefer -1 over 0 at rest — compare both on hardware.

Other observed runtime behaviors [wire]:
- Rep counters report running totals (e.g. `131`/`133` observed at rest on a unit that had counted earlier reps; deltas per set must be computed by client).
- Telemetry requests occasionally go unanswered (~2 times in 40 min of 300 ms polling, near set end). Re-request on timeout rather than assuming link loss immediately; reconnect after repeated (e.g. 5) consecutive timeouts.
- Force differs left/right independently (each motor controls its own cable independently).

---

### 6.4 Legacy telemetry (`protocol_version <= 5`, app `_handleDeviceData`)

No public legacy-hardware captures are available; below is the exact byte-to-struct mapping executed by `0.1.2`'s legacy parser **[code]**, not hardware-validated physical meanings:

| `P` bytes read by app | App struct slot written | Raw on Joe's V6 frame (for reference) |
|---|---|---|
| `P[2]` (1 B) | `0x133` (state) | `4` |
| `P[4]` (1 B) | `0x33` (raw left mode byte) | `6` |
| `LLZPowerMode.fromInt(P[5])` (uses **`P[5]`**, right mode byte, for `mode` enum in legacy!) | `0xf7` (`mode` enum) | `0x06` → standard |
| BE16 `P[8..9]` | `0x137` | `50` |
| BE16 `P[10..11]` | `0x13b` | `50` |
| Byte `P[12]` | `0x13f` | `0` |
| Byte `P[13]` | `0x143` | `50` |
| BE16 `P[14..15]` | `0x147` | `50` |
| BE16 `P[16..17]` | `0x14b` | `13` |
| BE16 `P[18..19]` | `0x14f` | `21` |
| BE16 `P[26..27]` | `0x15b` | `19` |
| Vendor signed BE16 `P[30..31]` (same `u - 65535` rule) | `0x15f` | `53` |

If a P1 Plus unit reports `protocol_version <= 5`, log raw `09 04` hex at rest and during gentle manual pulls to confirm offsets before acting on values.

---

### 6.5 `09 02` — Device status

Wire example from hardware (`josephcoz`): `F5 0F 00 09 02 00 00 00 01 00 00 00 41 95 FA`.
Unescaped `F` length = 15 bytes; payload `P` (9 bytes):
`09 02 00 00 00 01 00 00 00` (`P[0]=09, P[1]=02, P[2]=00, P[3]=00, P[4]=00, P[5]=01, P[6]=00, P[7]=00, P[8]=00`).

App handler behavior **[code]**:
- Checks `P[2]` (`F[5]`): state-like values `0x02` (unloaded) and `0x04` (loaded) trigger state update logic.
- When `len(F) > 12` (at least 10 payload bytes): reads **`P[8]` (`F[11]`)**. If `P[8]` **changed** from the previously stored value:
  - Stores new value and emits an internal app event.
  - Returns code `1` to `PowerModel`, which **re-requests equipment info (`01`)** to refresh device settings/limits.
  - Interpretation: **`P[8]` acts as a settings/config-changed flag.** Other bytes of `09 02` (`P[3..7]`) remain **[unknown]** (also listed as unknown by `josephcoz`).

---

### 6.6 `D0` ACKs, `0C 0B` volume, `0C 09` handle button, `0E 00`

Real `FFF1` frames captured from P1 Max (`josephcoz`, all **[wire]**):

| Wire hex | Unescaped payload | Meaning |
|---|---|---|
| `F5 09 00 0C 0B 0A 87 10 FA` | `0C 0B 0A` | Volume query reply: `0C 0B vv`, `vv = 0x0A` (10 = volume level). Dispatched to volume handler. |
| `F5 09 00 0E 00 F0 0C 9A FA` | `0E 00` | Follows `0C 0B` volume reply. Meaning **[unknown]**. |
| `F5 09 00 0C 09 03 67 56 FA` | `0C 09 03` | **Handle button pressed → load started.** Timing matched physical button press to load machine (`03`). |
| `F5 09 00 0C 09 02 93 38 FA` | `0C 09 02` | **Handle button pressed/released → unloaded.** Timing matched physical button release to unload (`02`). |
| `F5 0A 00 D0 05 06 00 0A 05 FA` | `D0 05 06 00` | ACK for command `05 06` (`D0` + echoed command bytes `05 06` + trailing `00`). |
| `F5 0A 00 D0 05 04 00 6F 90 FA` | `D0 05 04 00` | ACK for `05 04` load. |
| `F5 0A 00 D0 05 02 00 8F 69 FA` | `D0 05 02 00` | ACK for `05 02` unload. |
| `F5 0A 00 D0 05 08 00 E0 25 FA` | `D0 05 08 00` | ACK for `05 08` eccentric. |
| `F5 0A 00 D0 05 0A 00 85 B0 FA` | `D0 05 0A 00` | ACK for `05 0A` chain/spring. |
| `F5 0B 00 D0 05 0D 00 F0 00 A0 FA` | `D0 05 0D 00 F0` | ACK for `05 0D` speed (`F0 00` on wire unescapes to single byte `F0` at end of payload — trailing status byte `00 F0` or parameter). |
| `F5 0A 00 D0 03 01 00 4F 3D FA` | `D0 03 01 00` | ACK for `03 01` settings command. |

ACK format summary:
- Starts with opcode **`0xD0`**, followed by original command bytes (`cc ss` for 2-byte command prefixes like `05 06`, `05 04`, `03 01`), plus trailing status/param byte(s) (`00` commonly, or `00 F0` on `05 0D`). Exact status-byte codes (success/error flags) are **[inferred/unknown]** — not hardware-swept here.
- In vendor app, `D0` ACKs map to `BlueAckEnum` stream events: `02` → `changeCode`, `03` → `bobao_KG` (unit/settings), `05` family → `modeAndWeight` / `forceLoading` depending on subcode **[inferred]**.
- `0C 09` handle-button notifications and `0E 00` arrive on `FFF1` wire but are **not dispatched** by `PowerRepository.handleCharacteristic`'s main switch in `0.1.2` — handle them at your raw notification layer if you want physical button events.

---

## 7. Other features (Bench/Barbell protect & firmware safety)

- **Barbell / Bench Protect is app-computed, not a special wire mode** **[code]**: `BarbellTool.check()` compares **left vs right rope length (`leftLength`/`rightLength`) difference in mm** against `thresholdMm` (cached locally as `barbell_protect_threshold_cm`) with `DateTime.difference` time-window checks, and calls `_release()` to release weight. Settings `"wotui"` and `"barbell_protect_threshold_cm"` are stored locally in `RHCache`/`AppModel` — there is **no `wotui` BLE opcode**.
- If you implement your own client, you can implement equivalent protection locally: monitor `abs(wire_pos_l - wire_pos_r)` and send **unload `05 02`** (unload is safe — it removes resistance) if difference exceeds your threshold while loaded.
- `OtaCommands` / `OtaModel` use opcodes **`0xD1` (handshake), `0xD3` (IAP write), `0xD5` (exit bootloader), `0xD7` (chip/version read)** for firmware updates. Never send them.

---

## 8. Do not confuse with X1 Pro / LMJ (`powerAdvanced`, `type = 0x23`)

The same apps also support the **Innodigym X1 Pro** (internal `LMJ` / `powerAdvanced`, `RHDeviceType` value `35` = `0x23`). It uses the **same `FFF0`/`FFF1`/`FFF2` GATT and `F5`/`FA` framing + `0xA327` CRC**, but a **different command set** (`PowerAdvCommands` / `PowerAdvancedRepository`) **[code]**:

| `PowerAdvCommands` method | Payload hex (verified native in `0.1.2`) | Framed wire hex |
|---|---|---|
| `getDeviceStatus` | `09 10` | `F5 08 00 09 10 24 B6 FA` |
| `getBackSeatAndYinTiLoadingStates` | `09 12` | `F5 08 00 09 12 CC 6B FA` |
| `getMotorData` | `09 14 00` | `F5 09 00 09 14 00 12 71 FA` |
| `getActivateStatus` | `09 08` | `F5 09 00 09 08 F0 08 37 FA` |
| `getCurMotor` | `09 16` | `F5 08 00 09 16 53 96 FA` |
| `readSNCode` | `1D` | `F5 07 00 1D 65 A4 FA` |
| `setDeviceActivate` | `04 02 01` | `F5 09 00 04 02 01 35 4E FA` (avoid sending) |
| `setPowerMode` | `05 00 …` (variable params; LMJ modes) | Different from P1 `05 06` |

Incoming LMJ telemetry subcodes handled by `PowerAdvancedRepository` are `0x10`, `0x12`, `0x14`, `0x16` (`_handleDataSport0x10` etc.), plus `0x01` info, `0x1D` SN, `0x09 02` status — **not** P1's `09 04` telemetry layout. Always verify `device_type` from the `01` reply (`0x001F` = P1 family vs `0x0023` = LMJ/X1) before interpreting `09 04`/`09 10` frames.

---

## 9. Client implementation recipe (read-only first)

1. **Scan** for BLE peripherals; prefer advertised service `FFF0` and manufacturer company ID `0x912F` (payload ≥ 6 bytes, `M[0..1]` in `{0x001E, 0x001F}` or name `"P1 Plus"`), or simply log manufacturer/name of nearby `"P1"` devices.
2. **Connect** (no bonding needed on Linux BlueZ). Discover service `FFF0`, characteristics `FFF1` (notify), `FFF2` (write-without-response).
3. **Subscribe** to `FFF1` notifications. Feed every received `bytes` chunk into `unescape_frame()` (§4.4). Keep a rolling buffer for stream reassembly if notifications split/coalesce.
4. **Identify device:** send `01` (`F5 07 00 01 26 D8 FA`) via `FFF2` write-without-response (retry every ~200–500 ms until answered). Parse `device_type`, `min_weight_kg`, `max_weight_kg`, `protocol_version`.
5. **Poll telemetry:** send `09 04` (`F5 08 00 09 04 16 77 FA`) every ~100–300 ms (vendor uses ~300 ms). Track `wire_reps_l/r` **deltas** per set rather than absolute counts, since counters are cumulative across the session. Optionally poll `09 02` occasionally and re-fetch `01` if `09 02` byte `P[8]` changes.
6. **Set weight (only when unloaded):** send e.g. `cmd_standard(weight_kg)` (`05 06 hh ll`) with weight within `[min_weight_kg, max_weight_kg]`; expect a `D0 05 06 …` ACK.
7. **Loading:** instruct the user to press the physical handle button (you will see `0C 09 03` notification and `09 04` state byte `P[2]` switch to `0x04`). Do not automate `05 04`.
8. **Stopping / unloading / finishing:** send `05 02` (`cmd_unload()` = `F5 08 00 05 02 EE E2 FA`) to remove resistance safely, and on disconnect let the machine auto-unload (do not leave a load active from an app command).

### Reference Python module (already written & tested in this workspace)
- `p1_protocol.py` — `crc16`, `encode`, `unescape_frame`, `decode`, `extract_frames_from_notify`, safe command builders (`cmd_equipment_info`, `cmd_status`, `cmd_telemetry`, `cmd_standard`, `cmd_eccentric`, `cmd_chain`, `cmd_speed`, `cmd_gear`, `cmd_unload`, guarded `cmd_outage`, `cmd_volume_query`, `cmd_unit`), `parse_equipment_info`, `parse_telemetry`, `classify_advertisement`.
- `test_p1_protocol.py` — 18 unit tests including all 30 real captured wire frames round-tripping byte-for-byte and hardware-verified telemetry vectors (`python3 -m unittest -v test_p1_protocol.py` → OK).
- Analysis provenance, REA Evidence IDs, SHA-256 artifact hashes, and methodology: `INNODIGYM_P1_BLE_PROTOCOL.md`.
