# Live Hardware Verification — Your Innodigym P1 Plus

Verified on this machine (BlueZ on `gx10-7f65`, adapter `50:BB:B5:A4:13:63`) using `innodigym_client.py` (Bleak), strictly read-only commands (`01` info, `09 04` telemetry, `FFF3` read). **No weight, load, or settings commands were sent.**

## Identity & limits (from `01` equipment info + advertisement + `FFF3`)
- Advertised name: **`P1 Plus`**
- BLE address (BlueZ): **`57:4C:54:32:69:C2`** (resolvable private/random-style address; re-check `scan` if it changes after power cycle)
- Manufacturer company ID: **`0x912F`** → our `classify_ble_advertisement` matched `family=p1, model=P1 Plus` on live scan.
- Radio firmware (`FFF3` read): **`WLT3266_R22_V227.02.23`** (matches `mrepetto94`'s P1 Max radio string version `…02.23`).
- Raw `01` reply payload (`P`, 25 bytes):
  `01 00 1f 00 a8 5d c5 00 01 c2 00 1e 0a 06 00 00 00 00 00 00 00 00 00 00 00`
  - `device_type` (`P[1..2]` BE16) = **`0x001F` (31)** — P1 family `powerBoard` (`device_type` alone is identical on P1 Max and P1 Plus; advertised name distinguishes model).
  - `brand_code` (`P[3..4]`) = **`0x00A8` (168)**.
  - `device_code` (`P[5..6]`) = **`0x5DC5`** (24005 — per-unit code, varies per unit).
  - **`max_weight` (`P[8..9]` BE16 tenths) = `0x01C2` = 450 → `45.0 kg` per cable** (`90.0 kg` combined).
  - **`min_weight` (`P[10..11]` BE16 tenths) = `0x001E` = 30 → `3.0 kg` per cable**.
  - `P[12]` = `0x0A` (10 — candidate volume level, same value `0x0A` as P1 Max).
  - **`protocol_version` (`P[13]`) = `0x06` (6)** → **`protocol_version > 5` → V6 telemetry** (confirms `> 5` rule: this Plus has `6`, Joe's Max had `21`, both V6; both differ in radio version string `02.23` vs `02.21`).
  - Tail `P[14..24]` = all zeros on this unit (P1 Max had `00 64…` patterns — tail varies by model/firmware; left uninterpreted).

## Live V6 telemetry (`09 04` replies at rest, 10 consecutive polls all answered, 0 timeouts)
Decoded by `p1_protocol.parse_telemetry`:
`state=idle (P[2]=0x02) mode=standard (0x06) set=5.0/5.0kg force=2.9/2.9kg reps=0/0 pos=2/4 vel≈0 (occasional +1)`.
- Current machine set weight at rest = **5.0 kg per cable** (within P1 Plus 3–45 kg limits).
- Idle/unloaded force reading = **2.9 kg** on both cables on this unit (tare/motor baseline offset when unloaded — do not assume idle force is 0 kg).

## CLI commands verified working on your machine
```bash
python innodigym_client.py scan
python innodigym_client.py info -a 57:4C:54:32:69:C2 -n "P1 Plus"
python innodigym_client.py monitor -a 57:4C:54:32:69:C2 -n "P1 Plus" --count 20 --interval 0.3
```
Host setup note: on this PC, Bluetooth adapter `hci0` was soft-blocked in `rfkill` and powered off — unblocked with `rfkill unblock bluetooth` and powered on with `bluetoothctl power on`. Both remain on now.

## Hardware-verified weight change (`set-weight 10 -m standard` while unloaded)
- Sent wire: `f5 0b 00 05 06 00 64 75 f0 0c fa` (payload `05 06 00 64` = standard 10.0 kg; byte-for-byte identical to Joe's P1 Max 10 kg capture, including CRC byte `FC` escaped as `F0 0C`).
- Received ACK: `d0 05 06 00` (`D0 05 06 00`).
- Followed by `0c 09 31` (`0C 09 31`) notification — meaning unknown (third byte `0x31` differs from Joe's `02`/`03` handle-button codes; did NOT load the machine).
- Telemetry for next 6 s confirmed on both cables: **`state=idle` (unloaded), `mode=standard`, `set=10.0/10.0kg`**.

## Addendum — Remote Load (`05 04`) hardware-verified on P1 Plus
Live testing by the user via the web UI Load button (`05 04`) confirmed that remote Load **works on the P1 Plus** (`WLT3266_R22_V227.02.23`), engaging motor resistance as expected. It is still gated behind `allow_load=True` / `--allow-load` plus explicit confirmation for physical safety, and `05 02` (`cmd_unload()`) remains the remote resistance-off command.
