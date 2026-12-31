# Innodigym P1 series (Lite / Plus / Max) — Bluetooth LE Protocol

Reverse-engineered from the shipped Android apps with REA and Dart AOT / ARM static analysis,
cross-checked against independent hardware captures on a P1 Max.

- **Target asked for:** Innodigym **P1 Plus**, app at `https://play.google.com/store/apps/details?id=com.innodigym.power`
  (display name **INNODIGYM**, package `com.innodigym.power`).
- **Companion app analyzed:** legacy **VT Fit** (`com.renhesports.rh_fitness_flutter`) — same vendor
  (`power.renhesports.com`), same codebase lineage (`package:rh_fitness_flutter` → refactored into `package:rh_power`).
- **Confidence labels used below:**
  - **observed** — seen directly on hardware by public captures (Joe / `josephcoz`, `mrepetto94`), or directly in decoded manifest/ELF data.
  - **verified-native** — produced by executing the app's **own ARM machine code** in an instruction-level emulator built for this study (command builders, `encryptCmd`, `receiveDecodeCmd`, `checkCRC`, and `PowerRepository` telemetry/info handlers).
  - **inferred** — reasoned from disassembly, symbol/enum names, or cross-source correlation; not yet measured on a physical P1 Plus.
  - **unknown** — not established.

> ⚠️ **Validation boundary (read first):**
> - No physical **P1 Plus** was available in this environment. Findings on P1 are **static + native machine-code execution** evidence, cross-checked against **P1 Max hardware captures**.
> - **Google Play serves `0.1.5`** for `com.innodigym.power` (seen in Play page metadata). APKPure supplied **`0.1.2`** (`26111901`, `armeabi-v7a`) and **`0.0.10`** (`26092702`, `arm64-v8a`), plus legacy **VT Fit `1.3.3` build `26082002` `arm64-v8a`** (the exact build `mrepetto94` inspected and tested on hardware). `0.1.5` itself was **not** downloaded (Google Play anonymous auth endpoints blocked by Cloudflare / rejected tokens). Re-verify on `0.1.5` + your P1 Plus before shipping.
> - **Weights are per cable** and limits are read **dynamically** from the machine's equipment-info reply. Do not hardcode P1 Max's 75.0 kg / 2.0 kg limits for a P1 Plus.

---

## 1. Safety rules (do not skip)

The Innodigym P1 is a motorized resistance trainer. Commands on `FFF2` directly control motor force.

1. **Load (`05 04`) turns resistance ON.** Never turn resistance on automatically from software. The vendor and community clients (`josephcoz/innodigym`) let the person load via the physical handle / machine button. Our `p1_protocol.py` refuses to build `05 04` unless `confirm_load=True` is passed explicitly.
2. **Never change weight or mode while the machine is loaded.** UI strings in the app explicitly warn: *"Device in motion. Data cannot be modified after connection"* / *"Before operating the device, Please stop the device first"*.
3. **Never send**:
   - OTA / bootloader commands (`0xD1` `otaShakeHand_D1`/`handshake`, `0xD3` `IAPWrite`, `0xD5` `exitBootloaderCheck`, `0xD7` `queryChipVersion`/`otaReadInfo_D7`).
   - Device code / binding (`02 00 1F 00 A8 ...`, `getReCode` — writes pairing/device code), BLE reboot (`0C 00`, `getReBootBlue`), or unit/config settings (`03 01 ...`) unless you specifically intend to change device settings.
4. **Only one BLE central holds the control channel cleanly** (vendor app also reconnects/claims exclusively — close vendor app first).

---

## 2. Artifacts, hashes, and REA Evidence records

Analysis workspace: `/home/pawelz/.t3/scratch/2026-12-30-can-you-use-rea-to-3cd30946/` (`$ROOT`).

| Artifact | Version / build | ABI | SHA-256 |
|---|---|---|---|
| `apk/com.innodigym.power.xapk` (APKPure via `apkeep`) | INNODIGYM `0.1.2` (`26111901`) | split bundle (`armeabi_v7a`) | `aa0eb69cb33227ff159a30feaa9784b39fd9145cc6b4bac0610a8f74e3716978` |
| `apk/extracted/com.innodigym.power.apk` (base) | `0.1.2` (`26111901`, minSdk 29, targetSdk 36) | — | `a5edc45f8bb1ff46c3d175e8c117240e40fc77761c5c2e853fe4f0347f01bfab` |
| `apk/v7a/lib/armeabi-v7a/libapp.so` (from `config.armeabi_v7a.apk`) | `0.1.2` Dart `3.13.2` snapshot `0451907c2eaa8467e848c0067bfe8ed4` | `armeabi-v7a` | `dd319a42141243af4a0adf9df14a1677dfd3d26cdfbe87f9e092c8cc1783ab44` |
| `apk/arm64/com.innodigym.power@0.0.10@arm64-v8a.xapk` | INNODIGYM `0.0.10` (`26092702`) | `arm64-v8a` | `262418738ca2b8e2a09b0a32efde9d5958e50c6cf46d5688b187071470f288c9` |
| `apk/arm64-extracted/config.arm64_v8a.0.0.10.apk` (`libapp.so` SHA-256 `4ea0536b…edf0932d1`) | `0.0.10` Dart `3.13.2` (same snapshot hash `0451907c…`) | `arm64-v8a` | (libapp `4ea0536b5e438ef1eab39c9a26f332d692bcbfbc2da415176dd5480edf0932d1`) |
| `apk/vtfit-out/com.renhesports.rh_fitness_flutter.xapk` (APKPure) | VT Fit `1.3.3` (`26082002`) | split (`arm64_v8a`) | `22f682c0544efd9e106b616e9ebc5fce28a875409808258fe9b8a1b48aa7c9a0` |
| `apk/vtfit-x/com.renhesports.rh_fitness_flutter.apk` (base) | VT Fit `1.3.3` (`26082002`) | — | `44e6fdd0e291b6e94e6d35b5253f782e3b27f7968605cc7834381edc78162c6e` |
| `apk/vtfit-x/lib/arm64-v8a/libapp.so` (VT Fit Dart `3.7.2`, snapshot `d91c0e6f35f0eb2e44124e8f42aa44a7`) | VT Fit `1.3.3` | `arm64-v8a` | `1fba1a5254803f258bc80fa9fe244b009dff26abe662147a8cbd4e9d54743ab9` |

`libbarhopper_v3.so` in the split is Google ML Kit barcode scanning (`com/google/android/libraries/barhopper/...` + `.tflite` barcode models), **not** a fitness/BLE native library.

### REA Evidence IDs (captured from REA 6.7.0 MCP / CLI)

- JADX MCP provider JAR: `1013503897/jadx-headless-mcp` **0.7.1**, `jadx-headless-mcp-0.7.1-all.jar`, SHA-256 `6e5eacf500b64292bfb73c49797c1958f6ee44646e43e868039ae7feb573ff75` (validated by `rea doctor` with `REA_JADX_MCP_JAR` and JDK 17 `/home/pawelz/.local/jdk-17`).
- `inspect_android_package` on INNODIGYM `0.1.2` base APK:
  - Evidence `ev_cd415a24b35b5c0f2beac11fed1a989353b6ce8dfaf0c83ebc0ba4381575f1ee` (`package_name=com.innodigym.power`, `version_name=0.1.2`, `version_code=26111901`, `min_sdk=29`, `target_sdk=36`, BLE permissions `BLUETOOTH_SCAN`, `BLUETOOTH_CONNECT`, `BLUETOOTH`, `BLUETOOTH_ADMIN`, `BLUETOOTH_ADVERTISE`, `ACCESS_FINE_LOCATION`, `ACCESS_COARSE_LOCATION`, `ACCESS_BACKGROUND_LOCATION`; `class_count=10966`; `signature_verification=not_performed`). Saved in `apk/rea-inspect-power.json`.
- `inspect_android_package` on VT Fit `1.3.3` base APK:
  - Evidence `ev_84d8f62df05d8348be21a382f84fff9048b41e04fbb3e714a9a71fa9ac015567` (saved in `rea-evidence/inspect_android_package_vtfit.json`).
- `identify_flutter_build`:
  - INNODIGYM `0.1.2` `config.armeabi_v7a.apk`: Evidence `ev_de2864c088ff4e899cba6abfddcd40533bb163b2f2137cb0b94dfdc2f061e00f` (`flutter_detected=true`, ABI `armeabi-v7a`, `libapp` SHA-256 `dd319a42…`, snapshot hash `0451907c…`, `libflutter` build ID `4c4424757f1e3603b8e1b3f9dbd27cedfdd74af8`). Saved in `apk/flutter-build2.json`.
  - Note (observed REA limitation): calling `identify_flutter_build` on the **base** APK alone returned `flutter_detected: false` (`apk/flutter-build.json`) because `lib/` lives in the split config APK.
  - INNODIGYM `0.0.10` `arm64` split: Evidence `ev_076fcc18398d0c6dae012c98396a84d195ecbf7d4428d9a019d6510543345d27` (`arm64-v8a`, snapshot `0451907c…`, `libapp` SHA-256 `4ea0536b…`). Saved in `rea-evidence/identify_flutter_0010_arm64.json`.
- `inspect_dart_aot`:
  - VT Fit `arm64-v8a` split (MCP session): Evidence `ev_ee5223896692b77b233eb5743b5235a493f8f27ae1981a13c3aead57cd90bef3` (summary view saved in `rea-evidence/inspect_dart_aot_vtfit.json`); full CLI record `ev_d8ab5571dad3c26420a3dfa3af84eb6b773863e594733fe3ecb90315b65a653d` (`apk/vtfit-dart-aot.json`).
  - REA `inspect_dart_aot` limitation observed: refuses Dart 3.13 single-snapshot ELFs (`armeabi-v7a` `0.1.2` has `_kDartSnapshotData`/`_kDartSnapshotText` instead of `_kDartVmSnapshotData`/`_kDartIsolateSnapshotData`, and `0.0.10` uses single-snapshot symbols) — Dart 3.13 snapshots were therefore analyzed with Blutter + PR #213 and a custom Dart-VM `TARGET_ARCH_ARM` snapshot loader.
- `open_binary` on VT Fit `arm64-v8a` `libapp.so`: opened as `format=elf`, `architecture=arm64`, `sha256=1fba1a5254803f258bc80fa9fe244b009dff26abe662147a8cbd4e9d54743ab9` (`rea-evidence/open_binary_vtfit_libapp.json`). REA `inspect_binary_layout` refused ARM ELF (`capability_unavailable`: pwntools profile supports Linux x64 ELF only). `inspect_binary_layout` errors saved for completeness in `rea-evidence/inspect_binary_layout_*.json`.
- REA 6.7.0 + JADX bridge 0.7.1 quirk observed: `search_android_classes` returned `items: []` for every query (`list_classes` call had `next_offset: <total>` with empty `items` because bridge expects `prefix`). Bypassed by speaking stdio MCP directly to the same `jadx-headless-mcp-0.7.1-all.jar` (same engine and bridge SHA-256 as REA's JADX provider).

### Static analysis methodology (what established the protocol facts)

1. **Java / Kotlin layer (JADX via REA & direct bridge):** `com.innodigym.power.MainActivity` is an empty `FlutterActivity` subclass; app package contains only `MainActivity` and `R`. Same for `com.renhesports.rh_fitness_flutter.MainActivity`. BLE Android plugin is stock **`com.lib.flutter_blue_plus.FlutterBluePlusPlugin`** (flutter_blue_plus). **All BLE protocol logic is in Dart (`libapp.so`), not Java.**
2. **Dart AOT arm64 decompilation/disassembly:** built `worawit/blutter` for VT Fit (`3.7.2`) and for `0.0.10` (`3.13.2` single-snapshot layout with upstream PR #213). Outputs: `dart-aot/vtfit-blutter/` and `dart-aot/power-arm64-blutter/` (`asm/*.dart`, `objs.txt`, `pp.txt`).
3. **Dart AOT `0.1.2` `armeabi-v7a` loader:** built Dart SDK `3.13.2` static VM with `TARGET_ARCH_ARM` (no pointer compression) + Blutter's snapshot loader into a custom `dump32` dumper (`/tmp/blutter-arm32`). Produced exact class/function entry addresses (`symbols.json`, 26,583 functions, 100% inside `.text` `[0x468000, 0xacc5f0)`), 36,813 object-pool entries (`pool.json`), `objs.txt`, `pp.txt` in `dart-aot/power-012-arm32-dump/`. Pool addressing on ARM32: `PP = r5` (tagged `+1`), `pp_offset(index) = 7 + 4*index`. `0.1.2` code is **32-bit ARM mode** (fixed 4-byte instructions). Dump written to `analysis/012/*.txt` (annotated disassembly of all 312 `rh_power` libraries).
4. **Concrete ARM32 machine-code emulation & differential testing:** custom Capstone-based emulator (`tools/arm32_emu.py`) executed `0.1.2`'s real command builders and `CrcTools.encryptCmd`, `CrcTools.receiveDecodeCmd`, `CrcTools.checkCRC`, and `PowerRepository` handlers. Differential byte perturbation (varying each input frame index `F[i]` and observing which object fields change) produced exact byte-index → field mappings and numeric formulas, verified on real captured P1 Max frames.
5. **Community research consolidation:** `research/community-protocol.md` (verified all 30 `josephcoz/tests/test_ble.py` frames and `mrepetto94` issue/PR vectors against CRC `0xA327`).

---

## 3. GATT table, transport, and advertisement

### 3.1 GATT services & characteristics

| Service (short / 128-bit) | Characteristic | Properties | Direction & role | Evidence |
|---|---|---|---|---|
| `FFF0` (`0000fff0-0000-1000-8000-00805f9b34fb`) | `FFF1` (`0000fff1-…`) | notify | **Machine → client** telemetry, status, info, ACKs. Enable via FBP `setNotifyValue(true)` (writes standard CCC `0x2902`), then listen to `lastValueStream` | **observed** hardware (Joe, `mrepetto94`); **verified-native** in `BleModel.deviceDiscovery` (`"FFF0"`, `"FFF1"`, `"FFF2"`) and `_setSubNotifyCharacteristic` |
| `FFF0` | `FFF2` (`0000fff2-…`) | write-without-response | **Client → machine** commands. Written with `BmWriteType.withoutResponse` (`BluetoothCharacteristic.write(bytes, true)`), whole frame in one write (no app-level splitting in `abs_write`) | **observed** hardware; **verified-native** in `BleModel.abs_write` (`r3 = true` → `BmWriteType.withoutResponse` in FBP `write`) |
| `FFF0` | `FFF3` (`0000fff3-…`) | read | **Radio firmware version**, ASCII string with NUL: e.g. `WLT3266_R22_V227.02.21\0` (Joe's P1 Max) or `WLT3266_R22_V227.02.23` (`mrepetto94`'s P1 Max) | **observed** hardware. (Note: `0.1.2` pool contains `"FFF0"`, `"FFF1"`, `"FFF2"` as strings; `FFF3` read is established by hardware captures, not `0.1.2` pool string.) |
| `180D` | — | Heart-rate service | Advertised in BLE advertisement (`FFF0`, `180D`). App also contains `180D`/`2A37` UUIDs in `WatchModel` (HR strap/watch handling) | **observed** advertisement (Joe) |

Additional UUIDs present in app string pool (used by walking/HR/other models, **not** P1 strength control): `1801`, `2A05`, `180A`, `2A24` (Device Information Model Number), `2AD3`, `2ACD`, `2ADA`, `2AD9`, `2AD4` (FTMS-related strings), `"1826"`.

### 3.2 MTU and timing

- **MTU:** No `requestMtu` calls exist in `rh_power` app code (`BluetoothDevice.requestMtu` in `flutter_blue_plus` is only called from FBP's `connect` when a non-null `mtu:` argument is passed; app passes default connection parameters). Community hardware observations report MTU **185** on macOS CoreBluetooth (**observed**), and Android BlueZ worked without bonding (**observed**). P1 control/telemetry frames are small (8–40 unescaped bytes; vendor name-setting frames are exactly **20 bytes** on wire so they fit default 20-byte ATT payload).
- **Connect parameters (observed in VT Fit `ble_model.dart`):** `BluetoothDevice.connect(timeout: Duration(microseconds=0x2dc6c0))` = **3,000,000 µs (3.0 s)**.
- **Post-connect polling cadence (verified constants in `Duration` objects):**
  - `startCheckDeviceInfo`: `Timer.periodic` with `Duration` `0x30d40` µs = **200 ms** sending `getMainInfo_01Data()` (`01`) until equipment info is obtained.
  - `startCheckDeviceState`: sends `getDeviceState0902CMD()` (`09 02`) until initial status arrives, then cancels and calls `startSendTimer()`.
  - `startSendTimer`: periodic timer with `Duration` `0x48ff8` µs = **299,000 µs (299 ms ≈ 300 ms)** calling `_senderAction` (matches `josephcoz`'s measured **~300 ms** VT Fit telemetry polling; matches why `09 04` stream stops the instant VT Fit quits — telemetry is **polled, not pushed spontaneously**).
  - Separate non-query command timer (`startSendNoQueryTimer`, log string `"…150ms的轮询发送"`) handles queued non-query commands (weight/mode commands queued via `PowerModel.sendPowerControl` into the outgoing command list).
- **Telemetry logging suppression (explains a community mystery):** `PowerModel.notifyCharacteristicValue` in **both** VT Fit and `0.1.2` checks if unescaped `F[3] == 0x09 && F[4] == 0x04` (`09 04` telemetry) and **skips `LogUtils.d("notifyCharacteristicValue ...")` debug logging** for those frames, while still passing them to `PowerRepository.handleCharacteristic`. This is **why VT Fit's log omits telemetry frames** (`josephcoz` observed this and had to snoop from a second app).
- **Periodic status poll in `0.1.2`:** `notifyCharacteristicValue` counts incoming notifications and every `100` (`% 100` branch) queues `getDeviceState0902CMD()` (`09 02`) into the command list. Also, when `PowerRepository.handleCharacteristic` returns `1`, `notifyCharacteristicValue` calls `_reGetDeviceInfo` to re-fetch equipment info.

### 3.3 Advertisement filtering and P1 Plus identification

Verified in `ScanDeviceTools.sortDeviceInfo` / `checkRHDeviceInfo` (VT Fit `arm64` and `0.1.2` — `analysis/012/blue__scan__scan_device_tools.dart.txt`):

1. **Scan filter (`PowerModel.startScan`):** scans with `withServices = [Guid("FFF0"), Guid("1826")]`.
   - `sortDeviceInfo` iterates advertised `serviceUuids` (`Guid.str` uppercased): `"1826"` + name containing `"SPERAX_RM-01"` handles a Sperax OEM variant; advertised service UUID matching `"FFF0"` triggers `checkRHDeviceInfo` (also invoked after UUID loop).
2. **Manufacturer data decoding (`Tools.parseManufacturerData`):**
   - Input is FlutterBluePlus's `manufacturerData` map `Map<int companyId, List<int> payload>`. It takes the **first** entry's key (company ID integer) and value (payload bytes).
   - Output list `B` = **`BE16(company_id) + payload`** (company hex string padded with leading `'0'` if odd length, inserted big-endian at front; if company hex needed only 1 byte it inserts a leading `0x00` so company occupies 2 bytes). For an empty/short map fallback `[0x33, 0x33]` can be returned (`parseManufacturerData` early constant path — edge case only).
3. **`checkRHDeviceInfo` checks:**
   - Require `len(B) > 7` (at least 8 bytes: 2 company + at least 6 payload bytes).
   - `company = BE16(B[0..1])` must equal **`0x912F`** (`37167`, Renhe/Innodigym Bluetooth SIG company ID) or **`0xCB90`** (`52112`, second vendor/OEM ID).
     - On the wire over BLE AD structure, company ID is little-endian (`2F 91` for `0x912F`), matching Joe's `company 0x912f` with payload `00 1F 00 A8 5D CB` (**observed**).
   - `type_word = BE16(B[2..3])` (`B[2], B[3]` = manufacturer payload bytes 0,1 — e.g. `00 1F` on P1 Max). Mapped via `RHDeviceType.fromInt`:
     - `30` (`0x001E`) or `31` (`0x001F`) → enum **`powerBoard`** (enum `.value` = `31`)
     - `32` (`0x0020`) → **`trainBench`** (value `32`)
     - `33` (`0x0021`) → **`softPower`** (value `33`)
     - `35` (`0x23`, `0x0023`) → **`powerAdvanced`** (value `35` — LMJ / X1 Pro, handled by a different model class!)
     - Other values → `unknown` fallback (enum `9c23e1`).
   - `brand = BE16(B[4..5])`, `serial`/`deviceId` initial = `BE16(B[6..7])` (manufacturer payload bytes `2..5`). For Joe's P1 Max (`00 1F 00 A8 5D CB`): `type_word=0x001F`, `brand=0x00A8`, `serial=0x5DCB`.
   - **Explicit `"P1 Plus"` special case:** if `ScanResult.device.platformName == "P1 Plus"` (**exact string**), the app overrides:
     - `type` = **31** (`0x1F`), `brand` = **168** (`0xA8`), `serial` = `deviceId` = **24025** (`0x5DD9`), and `rhDeviceType` = **`RHDeviceType.powerBoard`** (hardcoded enum instance `Obj!RHDeviceType@9c2461`).
     - Sequence in code: this override happens **before** the `allowedTypes.contains(rhDeviceType)` check and **before** the company-ID `{0x912F, 0xCB90}` check, so the company-ID check still applies.
4. **Model-class selection (`BleFactory.createModel` / `PowerModel`):**
   - `RHDeviceType.powerBoard` (31) maps to **`PowerModel`** — the P1 cable-gym protocol handler.
   - `PowerModel` constructor's `allowedTypes` filter list holds 4 enum instances: `old_30_type` (value 30), `powerBoard` (value 31), `softPower` (value 33), `trainBench` (value 32) — so scan matching for P1 accepts all four (`{30, 31, 32, 33}` numerically; `fromInt` maps 30/31 to `powerBoard` object which is in the list).
   - `RHDeviceType.powerAdvanced` (35, `0x23`) maps to **`PowerAdvancedModel`** (X1 Pro / LMJ 龙门架) — **different command opcodes** (see §8).

**Practical client advice for P1 Plus:**
- Accept devices with advertised `platformName` starting with `"P1"` (covers `"P1 Plus"` and model-specific names) **and** validate manufacturer data company ID `0x912F` (or `0xCB90`) with `len(payload) >= 6`.
- Always confirm with an **`01` equipment-info request** after connecting and read `device_type`, `max_weight_kg`, `min_weight_kg`, `protocol_version` from the reply rather than trusting BLE name alone.

---

## 4. Framing, CRC-16, and escaping

### 4.1 Format (verified in both apps and on hardware)

Unescaped logical frame (`F`) — **7 + len(payload) bytes**:

```
+--------+---------------+-------------+----------------+----------+
| F5     | LEN (2B, LE)  | PAYLOAD     | CRC-16 (2B LE) | FA       |
+--------+---------------+-------------+----------------+----------+
```

- Header byte `0xF5` (`F[0]`), tail byte `0xFA` (`F[-1]`).
- Unescaped total length `N = len(payload) + 6`. CRC covers **`F[0 : N-3]`** = `F5 + len_lo + len_hi + payload` (everything before the 2 CRC bytes and trailing `FA`).
- **CRC-16 parameters** (verified in `CrcTools.getCRC` disassembly and 30+ captured frames):
  - Reflected polynomial **`0xA327`** (right-shifting; normal/left-shift equivalent **`0xE4C5`**).
  - Initial value **`0xFFFF`**, `refin=true`, `refout=true`, **no final XOR** (`xorout=0x0000`).
  - Stored **little-endian** (`crc_lo`, then `crc_hi`). Algorithm is identical in VT Fit (`0x4cf820`) and INNODIGYM `0.1.2` (`0x6ec274`, contains `movw r1, #0xa327`).
- **Length field in CRC:** computed over the **unescaped length `N`** (written into byte 1 before CRC computation; byte 2 = high byte, `0` for frames < 256 bytes).

### 4.2 Escaping (`CrcTools.encryptCmd` — verified by running ARM code)

- Escaping applies **only to interior bytes** (indices `1` through `len-2` of the frame body including the length bytes and CRC bytes — never `F[0] = 0xF5` and never trailing `0xFA`).
- Any interior byte with **high nibble `0xF`** (`b >= 0xF0`, i.e. `0xF0..0xFF`) is replaced by **two bytes**: `F0` followed by `(b & 0x0F)` (low nibble).
  - Examples (verified native): `0xF4` → `F0 04`; `0xFA` → `F0 0A`; `0xF5` → `F0 05`; `0xF0` → `F0 00`.
  - **`0xEF` is NOT escaped** (high nibble `0xE`, not `0xF` — verified native).
  - CRC bytes are escaped too (e.g. CRC low byte `0xF4` sent as `F0 04`).
- **Length byte on outgoing wire:** after escaping, byte `1` is rewritten to **`out.length` = total ON-WIRE (escaped) frame length**; byte `2` stays `0` (for `< 256` B frames).
  - When `need_split=False`: **no escaping** occurs anywhere in the body, and byte `1` = unescaped total length (which equals on-wire length).

Worked native-verified examples:
| Payload | `need_split` | On-wire bytes (hex) |
|---|---|---|
| `01` | true | `F5 07 00 01 26 D8 FA` |
| `09 02` | true | `F5 08 00 09 02 61 57 FA` |
| `09 04` | true | `F5 08 00 09 04 16 77 FA` |
| `0C 0B` | true | `F5 09 00 0C 0B F0 04 01 FA` (CRC byte `F4` escaped) |
| `05 06 01 F4` (50 kg standard) | true | `F5 0B 00 05 06 01 F0 04 6A 8A FA` (`F4` escaped; CRC computed with unescaped `0A`) |
| `05 06 01 F4` | **false** | `F5 0A 00 05 06 01 F4 6A 8A FA` (unescaped `F4`, same CRC `6A 8A`, length `0A`) |
| `F5 FA F0 EF 9C` | true | `F5 0E 00 F0 05 F0 0A F0 00 EF 9C E0 74 FA` |

### 4.3 Receiving and unescaping (`CrcTools.receiveDecodeCmd` + `checkCRC` — verified native on real frames)

Incoming machine frames may carry either the **pre-escape length** or on-wire length in wire byte `1` — Joe's real machine ACK `F5 0A 00 D0 05 0D 00 F0 00 A0 FA` has wire byte `1 = 0x0A` (10) inside an 11-byte escaped wire frame, and both that and `F5 0B 00 D0 …` pass the app's native CRC check.

The app's exact algorithm (`receiveDecodeCmd` → `checkCRC`, executed natively and verified `CRC_OK=True` on all tested real frames):

1. Check length `>= 7` and `wire[0] == 0xF5`, `wire[-1] == 0xFA` (`checkCRC` checks `F[0] == 0xF5` and `F[-1] == 0xFA` and `len > 4`).
2. Unescape starting at **index 2** up to `len(wire)-2` inclusive: at position `i`, if `wire[i] == 0xF0` **and** `wire[i+1] < 0xF0` (and `i+1 < len(wire)-1`), emit `(wire[i] | wire[i+1])` and skip 2 bytes; otherwise emit `wire[i]` and advance 1. Append trailing `0xFA`.
   - Equivalent for well-formed vendor frames: unescape pairs `F0 x` (`x` in `0..0x0F`) in the body, restoring `F0..FF`.
3. Rebuild full frame `F` with `0xF5` at index 0, then **insert unescaped total length `len(F)` into index 1** (overwriting old byte 1 by shifting), keeping index 2 = unescaped `len_hi`.
4. Compute `crc16(F[:-3])` and compare its 2-byte little-endian value against `F[-3:-1]`. Discard frame on mismatch (and log `"BBBBB  CRC校验失败"`).
   - Special fallback (`observed` in VT Fit `PowerModel.notifyCharacteristicValue`): if `checkCRC` fails **but** unescaped frame length is exactly **14** and its first 8 bytes equal `F5 0E 00 09 02 00 00 00`, the app still forwards it to `PowerRepository.handleCharacteristic`. Third-party clients can optionally pass this special 14-byte `09 02` status variant through rather than dropping it silently.

`p1_protocol.unescape_frame` and `p1_protocol.decode` implement exactly this and pass all 30 Joe wire vectors plus native machine-code comparisons.

---

## 5. Client → machine commands (P1 `LLZ` / `PowerModel` family)

All payloads below are **before** `encryptCmd` framing/CRC/escaping. **Weights are per cable**, encoded **big-endian 16-bit in 0.1 kg units** (`tenths = int(weight_kg * 10)`).

Mode semantics cross-checked against app i18n (`assets/flutter_assets/assets/i18n/en_US.json` in `0.1.2`) and `josephcoz` hardware observations:
- `0x06` Standard = `HengLi` (恒力, constant force): *"weight pull up and down are equal, steady and uniform resistance"* (`sport_mode_standard`).
- `0x08` Eccentric = `LiXin` (离心, eccentric): *"lower outward pull than the return force"* (`sport_mode_lixin` = "Eccentric Mode"; `josephcoz` measured pulling out at half the set value and returning at full value). The weight parameter is the eccentric/return force.
- `0x0A` `TanLi` (弹力, spring / chain): app English UI names this **Spring Mode** (`sport_mode_tanli`); `josephcoz` observed and named it **Chain mode** (`05 0A`). Same wire subcode `0x0A`. Description: *"Resistance increases with the distance pulled … like stretching a spring"*.
- `0x0C` **Gear Mode** (`sport_mode_gear`): `05 0C ...` subcode.
- `0x0D` **Isokinetic / Speed mode**: `05 0D hh ll`; app English name **Isokinetic Mode** (`sport_mode_speed`, `sport_mode_speed` desc *"Resistance adjusts based on the user's movement speed … faster movements resulting in higher resistance"*); `josephcoz` called it **Speed mode**.

### 5.1 Command table

| Purpose | App builder method | Payload bytes (hex) | Example on-wire frame (hex) | Status / confidence |
|---|---|---|---|---|
| **Equipment info request** | `PowerCommands.getMainInfo_01Data` | `01` | `F5 07 00 01 26 D8 FA` | **observed** hardware (`mrepetto94`); **verified-native** |
| **Status request** | `PowerCommands.getDeviceState0902CMD` | `09 02` | `F5 08 00 09 02 61 57 FA` | **observed** hardware; **verified-native** |
| **Telemetry / sport data request** | `PowerCommands.getSportData` (note method name is `getSportData`, payload is `09 04`) | `09 04` | `F5 08 00 09 04 16 77 FA` | **observed** hardware; **verified-native** |
| **Standard mode + weight** | `getHengLiCMD` | `05 06 hh ll` (`hh ll` = BE16 tenths) | 5 kg: `F5 0A 00 05 06 00 32 1B 12 FA`; 50 kg: `F5 0B 00 05 06 01 F0 04 6A 8A FA` | **observed** hardware + **verified-native** |
| **Eccentric mode + weight** | `getLiXinCMD` | `05 08 hh ll` | 10 kg: `F5 0A 00 05 08 00 64 05 B4 FA` | **observed** hardware + **verified-native** |
| **Chain / Spring mode + weight** | `getTanLiCMD` | `05 0A hh ll` | 15 kg: `F5 0A 00 05 0A 00 96 99 65 FA` | **observed** hardware + **verified-native** |
| **Speed / Isokinetic mode + weight** | `getSpeedCmd` | `05 0D hh ll` | 20 kg: `F5 0A 00 05 0D 00 C8 BE 12 FA` | **observed** hardware + **verified-native** |
| **Gear mode** | `getGearCMD` | VT Fit: `05 0C 00 gg` (`gg` = gear arg). `0.1.2`: hardcoded `05 0C 00 02` | `0.1.2` default: `F5 0A 00 05 0C 00 02 BC 2F FA` | **verified-native** (both apps); `gg` range **inferred** |
| **Unload (resistance OFF)** | `getOutageCMD` via `setOutageCmd` / `sendPowerControl` | `05 02` | `F5 08 00 05 02 EE E2 FA` | **observed** hardware; **verified-native** |
| **Load (resistance ON) — DANGER, never auto-send** | `getOutageCMD` | `05 04` | `F5 08 00 05 04 99 C2 FA` | **observed** hardware. Only load by physical button. |
| **Volume query** | `getVolumeCMDShow` | `0C 0B` | `F5 09 00 0C 0B F0 04 01 FA` | **observed** hardware (sent by vendor ~1 s after connect) + **verified-native** |
| **Volume control (set)** | `getVolumeCMDCtrl` | VT Fit: `0C 0D vv` (param byte). `0.1.2`: hardcoded `0C 0D 02` | `0.1.2`: `F5 09 00 0C 0D 02 16 54 FA` | **verified-native** |
| **Unit setting (kg / lb)** | `PowerCommands` (`03 01` settings family) | `03 01 01 00 00 uu` (`uu=00` kg, `uu=01` lb) | kg: `F5 0C 00 03 01 01 00 00 00 79 3D FA`; lb: `… 01 8D 53 FA` | **observed** hardware capture from VT Fit (**settings — do not send needlessly**) |
| **Device config (`03 01` family)** | `getDeviceConfig` | VT Fit 1.3.3: `[03, 01, a, b, c, (0 if flag else 1)]` (6 bytes). `0.1.2`: fixed `03 01 00 00 00 00` | `0.1.2` fixed: `F5 0C 00 03 01 00 00 00 00 04 80 FA` | **verified-native** payload bytes; parameter meaning of `a,b,c` **unknown** |
| **BLE reboot — do not send casually** | `getReBootBlue` | `0C 00` | `F5 08 00 0C 00 99 0F FA` | **verified-native** |
| **Set BLE broadcast name** | `getReBLEName` | `0C 03` + up to 12 UTF-8 bytes padded with `0x00` to 12 bytes (14-byte payload, total frame **20 bytes**). Sent with `need_split=False` (no escaping). | Empty-name default native: `f5 14 00 0c 03 00…00 fe c0 fa` (note builder loaded pool `""` default in static builder path) | **verified-native** framing/layout; name source field **inferred** |
| **Set music name** | `getReMusicName` | `0C 06` + 12 bytes padded/truncated (`need_split=False` in VT Fit; `0.1.2` also emits fixed 20-byte frame with empty name in builder default) | `f5 14 00 0c 06 …` | **verified-native** layout |
| **Write device code / pairing (`reCode`) — DO NOT SEND on others' units** | `getReCode` | VT Fit: `02 00 1F 00 A8 hh ll` (`code` arg BE16, `need_split=False`). `0.1.2`: hardcoded `02 00 1F 00 A8 59 DA` | `0.1.2` default wire: `F5 0D 00 02 00 1F 00 A8 59 DA 47 DF FA` | **verified-native** payload (settings/binding — avoid) |

Notes on weight conversion:
- VT Fit 1.3.3 `getHengLiCMD(double kg)` computes `d0 * 10.0` (`fmul` by `10.0`), truncates to `int`, and writes high byte `(int(kg*10)) ~/ 256` and low byte `(int(kg*10)) & 0xFF` (**big-endian**).
- INNODIGYM `0.1.2` `getHengLiCMD(int tenths)` already takes **tenths** (`r1`/`r2` 64-bit untagged int) and emits `[0x05, 0x06, (arg >> 8) & 0xFF, arg & 0xFF]` — verified native for `arg` = 20, 50, 200, 500, 750 (`500` → `01 F4` → escaped `01 F0 04`, exact match to Joe's capture). Its UI wrapper (`onLLZ*BtnClick` / `onWeightChange` → `PowerDeviceControl` weight field at `+0x33`) passes tenths into `sendPowerControl`.
- `LLZPowerMode.fromInt` (used by the app to interpret mode replies/telemetry) maps wire mode bytes **`0x06` (standard, also fallback), `0x08` (eccentric), `0x0A` (chain/spring), `0x0C` (gear), `0x0D` (speed)** (**verified** from disassembly of `0x6ff9bc`).

---

## 6. Machine → client messages

Notifications arrive on `FFF1`. Pass raw notification bytes to `receiveDecodeCmd` + `checkCRC` (§4.3) to obtain the unescaped frame `F` (or payload `P = F[3:-3]`).

In offset tables below:
- **`P[k]`** = payload byte index (`P[0]` is opcode byte at `F[3]`).
- **`F[k]`** = full unescaped frame index (`F[0]=F5, F[1]=len_lo, F[2]=len_hi`). Relation: **`F[k] = P[k-3]`**.

### 6.1 `PowerRepository.handleCharacteristic` dispatch (verified in `0.1.2` at `0xab02f4`, and VT Fit arm64)

Primary switch on `F[3]` (`P[0]` opcode):

| Opcode `P[0]` | Subcode `P[1]` (`F[4]`) | Handler / action | Evidence |
|---|---|---|---|
| `0x01` | — | `_handleDeviceInfo` — parses equipment info (§6.2) | **verified-native** |
| `0x09` | `0x02` | `_handleDeviceStatus` — status handler (§6.5) | **verified-native** |
| `0x09` | `0x04` | Telemetry (`09 04`). Requires device type family `{30, 31, 32}` (`equipmentType` in `0x1E..0x20` / `PowerModel` path) and branches on **`protocolVersion > 5` → `_handleDeviceData_V6`** vs **`<= 5` → `_handleDeviceData`** (`protocolVersion` comes from info byte `P[13]`, stored in `PowerAdvancedData` 64-bit field `0x3b` — **verified** by feeding `P[13]` = `0x15`/`0x06` vs `0x05`/`0x00` and observing exact handler switch!). If device type is `33` (`softPower`, `0x21`) → `_handleSportData_33` instead. | **verified-native** |
| `0x09` | `0x06` | `_handleHCJData` (`09 06`) — HCJ data handler (156 bytes; exact field meaning **unknown**) | **observed in code** |
| `0x0C` | `0x0B` | `_handleDeviceVolume` (`0C 0B` volume reply) | **verified-native** (handler dispatched; struct write thunked — wire `vv` offset `P[2]` **observed** on hardware) |
| `0x0C` | `0x03`, `0x06`, `0x0D` | App event stream (`BlueAckEnum` notifications: `0C 03` ↔ `blueName`, `0C 06` ↔ `musicName`, `0C 0D` ↔ `bobaoVolume` / volume change broadcast) | **inferred** from VT Fit `BlueAckEnum` branch structure |
| `0xD0` | `cc` (`P[1]`) | Command ACK `D0 cc ss ...` — maps to `BlueAckEnum` events on app stream (see §6.6) | **observed** wire frames; enum mapping **inferred** |
| `0x0E`, `0C 09`, etc. | — | **Received on the wire** (Joe captured `0E 00` and `0C 09 03`/`0C 09 02`) but **not dispatched** in `0.1.2`'s `PowerRepository.handleCharacteristic` main switch. See §6.6 for wire-level facts. | **observed** wire + code switch |

### 6.2 Equipment information (`01` reply)

Real P1 Max capture from `josephcoz` (wire, 31 bytes, no escapes needed):
`F5 1F 00 01 00 1F 00 A8 5D CB 00 02 EE 00 14 0A 15 00 00 64 00 64 00 64 00 01 00 32 D7 33 FA`
Unescaped length `F[1] = 0x1F` = **31** bytes total (`F` indices `0..30`), payload `P = F[3:-3]` = **25 bytes**.

Verified mapping (produced by running `0.1.2` `_handleDeviceInfo` natively on this exact frame — all field values matched):

| Payload offset `P` | Full frame `F` | Size / endian | Meaning & app destination | Example value (Joe's P1 Max) | Confidence |
|---|---|---|---|---|---|
| `P[0]` | `F[3]` | 1 B | Opcode `0x01` | `0x01` | **observed** |
| `P[1..2]` | `F[4..5]` | 2 B BE | **`device_type`** (`type` / equipment type word) → `RHBluetoothDeviceInfo.type` and `PowerAdvancedData` type field. `0x001F` = 31 (`powerBoard`, P1 family). `30` (`0x001E`) also maps to `powerBoard` in app. | `0x001F` (31) | **verified-native** + **observed** |
| `P[3..4]` | `F[6..7]` | 2 B BE | **`brand_code`** (`brandCode` in `PowerAdvancedData` `0x03`; brand word) | `0x00A8` (168) | **verified-native** |
| `P[5..6]` | `F[8..9]` | 2 B BE | **`device_code`** (`deviceCode` in `PowerAdvancedData` `0x0b`). Mirrors last 2 bytes of device serial/code also present in advertisement manufacturer bytes (`5D CB` here; `5D C3` on `mrepetto94`'s unit). | `0x5DCB` (24011) | **verified-native** |
| `P[7]` | `F[10]` | 1 B | Raw byte stored into `PowerAdvancedData` slot `0x173` (exact meaning **unknown**) | `0x00` | byte mapping **verified-native**, meaning **unknown** |
| `P[8..9]` | `F[11..12]` | 2 B BE | **`max_weight` in 0.1 kg tenths** → `PowerAdvancedData` slot `0x16b` (Smi) and copied into `RHBluetoothDeviceInfo.maxWeight` (`0x5b`) | `0x02EE` = **750 → 75.0 kg/cable** | **verified-native** + **observed** |
| `P[10..11]` | `F[13..14]` | 2 B BE | **`min_weight` in 0.1 kg tenths** → `PowerAdvancedData` slot `0x16f` (Smi `20`) | `0x0014` = **20 → 2.0 kg/cable** | **verified-native** + **observed** |
| `P[12]` | `F[15]` | 1 B | Raw byte stored into `PowerAdvancedData` slot `0x167` as Smi (value `10` on Joe's unit — candidate volume/config level byte, `inferred`) | `0x0A` (10) | byte mapping **verified-native**, meaning **inferred/unknown** |
| `P[13]` | `F[16]` | 1 B | **`protocol_version`** — stored into 64-bit field `PowerAdvancedData` `0x3b`; `handleCharacteristic` checks `> 5` for V6 telemetry vs `<= 5` legacy (**verified by toggling this byte in native runs**). | `0x15` (21) on Joe's `WLT3266…21` unit; **`0x06` (6)** on `mrepetto94`'s `WLT3266…23` unit. **Both > 5 → both use V6 telemetry.** | **verified-native** + **observed** |
| `P[14..24]` | `F[17..27]` | 11 B | Tail bytes on P1 Max: `00 00 64 00 64 00 64 00 01 00 32` (contains three BE16 `0x0064` = 100 words and trailing `00 01` / `00 32` = 1 / 50). Individual meanings **not confirmed** in handler slot diff — treat as **unknown / reserved** (read raw bytes if needed). | `00 00 64 00 64 00 64 00 01 00 32` | **observed** bytes; meaning **unknown** |

Note on community confusion about "protocol version 6 vs 21": PR `#1505` hard-gating on byte == 6 would wrongly reject Joe's P1 Max which reports `0x15` (21). The app's own code gates on **`protocolVersion > 5`**, not `== 6`.

Also on wire / BLE: radio module firmware string is read separately via characteristic **`FFF3`** (ASCII `WLT3266_R22_V227.xx.xx`), which is distinct from the `P[13]` telemetry-format selector byte.

### 6.3 Telemetry `09 04` — V6 layout (used when `protocol_version > 5`, including P1 Max `0x06` and `0x15`)

Hardware cross-check anchor: `josephcoz` captured mid-set reply (34-byte payload `P`):
```
P = 09 04 04 04 06 06 00 00 00 32 00 32 00 32 00 32 00 0d 00 15 16 12 01 89 00 02 00 13 00 00 00 35 00 00
```
On hardware Joe verified on this exact payload: `loaded=(True, True)`, `set_kg=(5.0, 5.0)`, `force_kg=(5.0, 5.0)`, `reps=(13, 21)`, `position=(393, 2)` (`0x0189=393`).
Unescaped full frame `F` = **40 bytes** (`F5` + len 2 + 34 payload + CRC 2 + `FA`), matching `mrepetto94`'s "40 bytes after unescaping" and his v6 rep counters at full-frame offsets `19–20` and `21–22` (which equal `P[16..17]` and `P[18..19]`).

Exact byte table for V6 (wire offsets + verified app struct destinations from native `_handleDeviceData_V6` execution):

| Payload `P` | Full `F` | Size / endian | Wire meaning (cross-validated) | App handler stores into `PowerAdvancedData` | Confidence |
|---|---|---|---|---|---|
| `P[0..1]` | `F[3..4]` | 2 B | Opcode/subcode `09 04` | (dispatch key) | **observed** |
| `P[2]` | `F[5]` | 1 B | **Left / primary load state**: `0x02` unloaded, `0x04` loaded (on Joe's frame `0x04`) | Slot `0x133` = `P[2]` (`4` stored Smi) | **verified-native** + **observed** |
| `P[3]` | `F[6]` | 1 B | **Right load state** on wire (`0x04` loaded on Joe's frame). Joe's hardware notes list L/R state at payload 2,3. | Not separately stored in the 15 main `PowerAdvancedData` slots written by `_handleDeviceData_V6` (left/primary state `P[2]` drives slot `0x133`) | Wire pair **observed**; app single-slot store **verified-native** |
| `P[4]` | `F[7]` | 1 B | **Mode byte (left / primary sport mode)**: `0x06` standard, `0x08` eccentric, `0x0A` chain/spring, `0x0C` gear, `0x0D` speed (`LLZPowerMode` mapping). On Joe's frame `0x06` = standard. | Passed to `LLZPowerMode.fromInt(P[4])` → stored into **`mode` enum field (`0xf7`)** | **verified-native** |
| `P[5]` | `F[8]` | 1 B | **Right mode byte** on wire (Joe observed L/R modes at payload 4,5; `0x06` on Joe's frame) | (Left mode drives `LLZPowerMode` in V6) | Wire **observed**; V6 source `P[4]` **verified-native** |
| `P[6]` | `F[9]` | 1 B | Reserved/`0x00` on Joe's frame (Joe saw `00` at payload 6,7) | Not stored in main slot set | **observed** raw; meaning **unknown** |
| `P[7]` | `F[10]` | 1 B | Byte stored into `PowerAdvancedData` slot `0x33` (`0` on Joe's frame). Role not confirmed (candidate secondary mode/gear byte). | Slot `0x33` (64-bit int) = `P[7]` | Byte mapping **verified-native**, meaning **unknown** |
| `P[8..9]` | `F[11..12]` | 2 B BE | **Left set weight, 0.1 kg tenths** (`00 32` = 50 = 5.0 kg) | `P[8..9]` BE16 written into **`leftWeightOriginal` slot `0x153`** in modes **`0x06` (standard), `0x08` (eccentric), `0x0D` (speed)** — empirically confirmed with distinct set weight 10 kg (`100` tenths stored); stays unchanged in chain (`0x0A`) and gear (`0x0C`) in those tests. | **observed** wire + **verified-native** store |
| `P[10..11]` | `F[13..14]` | 2 B BE | **Right set weight, 0.1 kg tenths** (`00 32` = 50 = 5.0 kg on Joe's frame) | Wire position from Joe's hardware decoding | Wire **observed** (Joe); struct slot for right set weight not isolated in V6 diff (**unknown** which slot mirrors it) |
| `P[12..13]` | `F[15..16]` | 2 B BE | **Left current motor force, 0.1 kg tenths** (`00 32` = 50 = 5.0 kg on Joe's frame; in eccentric at "10" reads 5.0 on pull-out and 10.0 on return per Joe) | Stored into slot **`0x15b`** (verified value `50` with set weight ≠ force test: set weight 100, force 60 → `0x15b` = **`60`**) | **observed** + **verified-native** |
| `P[14..15]` | `F[17..18]` | 2 B BE | **Right current motor force, 0.1 kg tenths** on wire (`00 32` = 50 = 5.0 kg on Joe's frame) | Wire position from Joe's hardware decoding (`force_kg` offsets 12–15). Right force destination slot in `0.1.2` V6 handler not separately isolated (**unknown** struct slot; raw `P[14..15]` is ground truth on P1 Max V6). | Wire **observed** (Joe) |
| `P[16..17]` | `F[19..20]` | 2 B BE | **Left rep counter (`leftCount`)** — running cumulative total (does not reset per set; `13` = `0x000D` on Joe's mid-set frame; `mrepetto94` saw idle values `0x0083` = 131) | **`leftCount` field (`0x137`)** = BE16 `P[16..17]` (value **`13`**) | **observed** + **verified-native** |
| `P[18..19]` | `F[21..22]` | 2 B BE | **Right rep counter (`rightCount`)** — running cumulative total (`21` = `0x0015` on Joe's frame; `0x0085` = 133 idle on `mrepetto94`'s unit). Matches `mrepetto94`'s hardware-verified full-frame offsets `19–20` and `21–22`. | **`rightCount` field (`0x13b`)** = BE16 `P[18..19]` (value **`21`**) | **observed** + **verified-native** |
| `P[20]` | `F[23]` | 1 B | **Left frequency / per-rep metric** (`0x16` = 22 on Joe's frame; Joe saw `0x12`–`0x18` range and called it per-rep value of unknown unit) | **`leftFrequency` field (`0x13f`)** = byte `P[20]` (value **`22`**) | `toJson` name **`leftFrequency`** + **verified-native**; physical unit **inferred/unknown** |
| `P[21]` | `F[24]` | 1 B | **Right frequency / per-rep metric** (`0x12` = 18 on Joe's frame) | **`rightFrequency` field (`0x143`)** = byte `P[21]` (value **`18`**) | `toJson` name **`rightFrequency`** + **verified-native**; unit **inferred** |
| `P[22..23]` | `F[25..26]` | 2 B BE | **Left cable position / length** (`0x0189` = 393 on Joe's mid-set frame; near 0 at rest, rises as cable pulled out per Joe; `leftLength`) | **`leftLength` field (`0x147`)** = BE16 `P[22..23]` (value **`393`**) | `toJson` name `leftLength` + **observed** position + **verified-native** |
| `P[24..25]` | `F[27..28]` | 2 B BE | **Right cable position / length** (`0x0002` = 2 on Joe's frame) | **`rightLength` field (`0x14b`)** = BE16 `P[24..25]` (value **`2`**) | `toJson` name `rightLength` + **observed** position + **verified-native** |
| `P[26..27]` | `F[29..30]` | 2 B BE | **Left speed/power magnitude word** (`0x0013` = 19 on Joe's frame; Joe grouped `P[26..29]` as left/right speed magnitude or power) | Stored into slot **`0x14f`** = BE16 `P[26..27]` (verified value `19`). Position in `toJson` field order sits right after `rightLength` (`0x14b`) and before `leftWeightOriginal` (`0x153`). | **verified-native** slot & bytes; unit label **inferred** |
| `P[28..29]` | `F[31..32]` | 2 B BE | Second speed/power word on wire (`00 00` on Joe's frame — part of Joe's `P[26..29]` 4-byte group) | Not separately stored in `0.1.2` V6 slot set (`0x157` is not written from `F` bytes in V6). Raw bytes available on wire. | Wire bytes **observed**; exact role **unknown/inferred** |
| `P[30..31]` | `F[33..34]` | 2 B BE (vendor signed) | **Signed velocity word** (Joe observed negative when cable pulled out and positive on return in `P[30..33]` velocity group) | Stored into slot **`0x15f`** using vendor's **custom signed conversion**: `u16 if u16 <= 0x7FFF else (u16 - 65535)` (see warning box below!). Verified values: `0x0035 → 53`, `0x7FFF → 32767`, `0x8000 → -32767`, `0xFFFF → 0`, `0xFF9C → -99`. | **verified-native** (exact formula); physical unit **inferred** |
| `P[32..33]` | `F[35..36]` | 2 B | Tail of Joe's 4-byte velocity group (`00 00` on Joe's mid-set frame) | Not separately stored in V6 slot set | Wire bytes **observed**; exact role **unknown** |

> ⚠️ **Vendor signed-velocity quirk (important for third-party parsers):**
> The app converts the 16-bit value at `P[30..31]` via `toRadixString(2).padLeft(16, '0')`, replaces `"0"→"6"`, `"1"→"0"`, `"6"→"1"` (bitwise NOT via string substitution), `int.parse(..., radix: 2)`, and **negates** it when the unsigned value exceeds `0x7FFF`.
> That computes **one's-complement negation** `-(0xFFFF - u16) = u16 - 65535`, which is **off by +1** from standard two's-complement `int16` (`u16 - 65536`). For example `0xFFFF` yields `0` in the vendor app, and `-100` two's complement (`0xFF9C`) yields `-99`. This was verified by executing the real ARM machine code. If you decode for raw hardware accuracy rather than reproducing app UI, note both interpretations (`p1_protocol.llz_signed16_vendor` reproduces the app exactly).

Implementer shortcut: `p1_protocol.parse_telemetry(payload, protocol_version)` returns **both** the app-verified struct fields (`left_count`, `left_length`, `left_force_15b`, etc.) **and** cross-validated hardware wire fields (`wire_reps_l/r`, `wire_set_kg_l/r`, `wire_force_kg_l/r`, `wire_pos_l/r`). For V6 P1 Max these agree where applicable (reps 13/21, position 393/2).

### 6.4 Legacy telemetry `09 04` (`_handleDeviceData`, used when `protocol_version <= 5`)

No pre-V6 hardware captures are publicly available in our sources, so **physical meanings on legacy firmware are inferred**, but the app's exact byte-to-struct mapping was verified by running `_handleDeviceData` natively:

- `P[2]` → `0x133` (state byte).
- `P[4]` → `0x33` (raw mode byte); `LLZPowerMode.fromInt(P[5])` (uses `P[5]`, `F[8]`, for `mode` enum in legacy!).
- BE16 `P[8..9]` → slot `0x137`; BE16 `P[10..11]` → slot `0x13b` (on Joe's V6 frame these read `50`, `50` tenths = 5 kg set weights).
- Byte `P[12]` → slot `0x13f`; byte `P[13]` → slot `0x143` (single bytes, values `0` and `50` on Joe's frame).
- BE16 `P[14..15]` → slot `0x147`; BE16 `P[16..17]` → slot `0x14b` (`13` on Joe's frame); BE16 `P[18..19]` → slot `0x14f` (`21` on Joe's frame — rep counters still occupy wire bytes `P[16..19]`).
- BE16 `P[26..27]` → slot `0x15b`; vendor-signed BE16 `P[30..31]` (same `u16 - 65535` rule) → slot `0x15f`.

**Advice for P1 Plus bring-up:** read `01` equipment info first, log the raw `01` bytes and several raw `09 04` replies at rest and while pulling by hand, and confirm `protocol_version` and offsets empirically before sending any control commands. `p1_protocol` includes `legacy_slots` for exact app-slot decoding.

### 6.5 Status `09 02` (`_handleDeviceStatus`)

Example real status notification (`josephcoz`, **observed**):
wire `F5 0F 00 09 02 00 00 00 01 00 00 00 41 95 FA` → unescaped `F` of **15** bytes, payload `P` (`P[0]=09, P[1]=02`, 9 payload bytes total):
`P = 09 02 00 00 00 01 00 00 00` (`P[2]=0, P[3]=0, P[4]=0, P[5]=1, P[6]=0, P[7]=0, P[8]=0`).

Verified `_handleDeviceStatus` behavior (read from `0xab29b0` disassembly):
- Reads **`P[2]` (`F[5]`)**: if `P[2]` is `0x02` or `0x04` (the unloaded/loaded state codes!) and prior 64-bit state field `PowerAdvancedData[0x1b]` exceeds `5`, writes `4` into that field (state update logic; field `0x1b` is a state/status value, not the `protocolVersion` field which lives at `0x3b`).
- If unescaped frame `F` length **`> 12`** (i.e. at least 10 payload bytes; note Joe's frame has `len(F)=15 > 12` ✓): reads **`F[11]` (`P[8]`)**, compares with stored `PowerAdvancedData[0x23]`, stores `P[8]` there, and:
  - emits a pool constant `BleDeviceDataMsg` event on `_BroadcastStreamController` (controller at `repo.field_7`),
  - returns value `0` or `1` (`2 >> 1` untagged): returns `1` when `P[8]` **changed** from previous value, which makes `PowerModel.notifyCharacteristicValue` trigger `_reGetDeviceInfo()` (re-requests device info `01` / `09 02`).
  - So **`09 02` byte `P[8]` acts as a configuration/state-change indicator** (app re-fetches `01` equipment info when it changes). Other `09 02` byte meanings (`P[3..7]`) remain **unknown** (`josephcoz` also listed status bytes `09 02` fields as unknown).

### 6.6 Other observed notifications and ACKs

From Joe's hardware capture (`tests/test_ble.py`, **observed** on wire on P1 Max):

| Wire frame (hex) | Unescaped payload | Meaning / app handling | Confidence |
|---|---|---|---|
| `F5 09 00 0C 0B 0A 87 10 FA` | `0C 0B 0A` | **Volume reply**: `0C 0B vv`, `vv = 0x0A` (10, matches app volume setting of 10). Dispatched to `_handleDeviceVolume` on `0C 0B`. | `vv` value/scale **observed** (Joe); handler dispatch **verified-native** |
| `F5 09 00 0E 00 F0 0C 9A FA` | `0E 00` (CRC `0C FC` has escaped byte `0xFC` → `F0 0C`) | Follows volume reply on wire. Meaning **unknown**; not dispatched in `PowerRepository.handleCharacteristic` main switch. | **observed** on wire, meaning **unknown** |
| `F5 09 00 0C 09 03 67 56 FA` | `0C 09 03` | Handle/button **load** event — Joe timed these notifications to physical handle button presses (`03` when button loads machine, `02` when released/unloaded). | **observed** timing (Joe); `0.1.2` `handleCharacteristic` switch skips `0C 09` in repository dispatch (handled via raw notify stream / other listener — **inferred**) |
| `F5 09 00 0C 09 02 93 38 FA` | `0C 09 02` | Handle/button **unload/release** event. | Same as above |
| `F5 0A 00 D0 05 06 00 0A 05 FA` | `D0 05 06 00` | ACK for `05 06` command (`D0` = ACK opcode, followed by original command bytes `cc ss`, plus status/param byte(s)). | **observed** wire |
| `F5 0A 00 D0 05 04 00 6F 90 FA` | `D0 05 04 00` | ACK for `05 04` | **observed** wire |
| `F5 0A 00 D0 05 02 00 8F 69 FA` | `D0 05 02 00` | ACK for `05 02` unload | **observed** wire |
| `F5 0A 00 D0 05 08 00 E0 25 FA` / `… 0A 00 …` | `D0 05 08 00`, `D0 05 0A 00` | ACKs for `05 08` / `05 0A` | **observed** wire |
| `F5 0B 00 D0 05 0D 00 F0 00 A0 FA` | `D0 05 0D 00 F0` (unescaped `F0 00` → `F0`) | ACK for `05 0D` with extra trailing byte `F0` (status/result byte; compare `D0 05 06 00` where byte after `ss` is `00`) | **observed** wire; trailing status byte meaning **inferred/unknown** |
| `F5 0A 00 D0 03 01 00 4F 3D FA` | `D0 03 01 00` | ACK for `03 01` settings/unit command | **observed** wire |

`BlueAckEnum` app mapping (from `objs.txt` enum names and `handleCharacteristic` branch structure — tag `inferred` for exact sub-threshold mapping, `observed` enum names):
- `BlueAckEnum` members: `changeCode` (enum value `0x2`), `forceLoading` (`0x36`), `modeAndWeight` (`0x38`), `blueName` (`0x7b`), `musicName` (`0x7e`), `bobao_KG`, `bobaoVolume` (enum member names observed in `objs.txt`).
- Branch structure (`D0` acks): `cc = 0x02` → `changeCode`; `cc = 0x03` → `bobao_KG` (settings/unit ack); `cc = 0x05` → weight/mode vs force-load acks depending on `ss` (`05 06` family → `modeAndWeight`; load/unload → `forceLoading`).
- Note: Joe's client implementation observed **"No handshake is needed for commands"** — its script sent volume query and set-weight immediately after connect and machine answered both, and `01` equipment-info + 15 s status notifications appear when vendor app polls them (`josephcoz` hardware `observed`). `mrepetto94` also confirmed on P1 Max via BlueZ **without bonding**: idle subscription for 25 s produced **no** packets, then requests `01`, `09 02`, `09 04` each returned replies.

---

## 7. Safety protection & Barbell/Bench protection (`wotui` / Barbell mode)

- The new app UI includes safety settings labels (`c_safety_protection`, `c_safety_weight`, `c_safety_time`, `c_safety_rope_length` — *"Safety Protection Trigger Rope Length"* / *"Safety Protection Time"* / *"Safety Protection Weight"*).
- **Barbell / Bench Press Protect is computed in the app, not a special BLE protocol mode** (`inferred` strongly from code + logs; not hardware-snooped here):
  - `BarbellTool` (`package:rh_power/app/sp_lmj_free/view/barbell_tool.dart`) has `check()`, `thresholdMm` getter, `_release()`, `applyActionBarbell()`, `reset()`, `setEnable`, `setThreshold`.
  - Its debug log string is literally (Chinese):
    `"杠铃模式触发: 左右绳长差 <Δ> mm, 阈值 <T> mm, 松开重量"` — **"Barbell mode triggered: left-right rope length difference Δ mm, threshold T mm, release weight"**.
  - Settings are persisted **locally** via `RHCache` (`barbell_protect_threshold_cm` cache key, default clamp around 5–10) and `AppModel` local key-value map (`wotui` key — stored locally via `AppModel.setupFromMap`/`saveCustomData`, **not** sent as a `wotui` BLE packet). `josephcoz` independently inferred `wotui` was app-side from VT Fit bundle analysis; our code reading confirms persistence in local cache.
  - Trigger condition uses **difference between left and right rope/cable lengths (`leftLength`/`rightLength` telemetry)** exceeding `thresholdMm`, with `DateTime.difference` time-window/debounce checks in `check()`, then calls `_release()` (scheduled via `Future.delayed`) to release weight (unload path). Exact single BLE unload frame inside `_release`'s delayed closure was not traced here (`inferred` to be the unload command `05 02`).

---

## 8. Other protocol families sharing this app (avoid confusing them with P1)

### 8.1 X1 Pro / LMJ (`powerAdvanced`, `RHDeviceType.powerAdvanced` = value `35` = `0x23`)

Handled by `PowerAdvancedModel` (`blue/model/power_adv_model.dart`) + `PowerAdvCommands` (`blue/commands/power_adv_commands.dart`) — **do not send these to a P1**. Framing/CRC is the same `CrcTools.encryptCmd`, but command subcodes differ. Verified payloads via native ARM32 emulation on `0.1.2` `PowerAdvCommands`:

| Method (`PowerAdvCommands`) | Native-decoded unescaped payload / bytes | Notes |
|---|---|---|
| `getDeviceStatus` | `09 10` (wire `F5 08 00 09 10 24 B6 FA`) | LMJ/X1 status poll |
| `getBackSeatAndYinTiLoadingStates` | `09 12` (wire `F5 08 00 09 12 CC 6B FA`) | Back-seat & assisted pull-up (引体 `YinTi`) loading state |
| `getMotorData` | `09 14 00` (3-byte payload; wire `F5 09 00 09 14 00 12 71 FA`) | Motor data query |
| `getActivateStatus` | `09 08` (wire `F5 09 00 09 08 F0 08 37 FA` — CRC byte `F8` escaped `F0 08`) | Activation status |
| `getCurMotor` | `09 16` (wire `F5 08 00 09 16 53 96 FA`) | Current motor |
| `readSNCode` | `1D` (wire `F5 07 00 1D 65 A4 FA`) | Serial number read (`snCode_0x1D` enum name in strings) |
| `setDeviceActivate` | `04 02 01` (wire `F5 09 00 04 02 01 35 4E FA`) | Device activation (settings — avoid) |
| `setPowerMode` | starts `05 00 …` (adds args + list of params; LMJ modes: `setStandardMode`, `setYinTiMode` assisted pull-up, `setSpeedMode`, `setTanLiMode`, `setLiXinMode`, `setDeviceConfig`) | LMJ mode setting — separate from P1 `05 06` |
| `getDeviceConfig` (`PowerAdvCommands`) | complex parameterized `04 02 …` frame (~14-byte payload — uses `mla` arithmetic not covered in our quick probe for arbitrary inputs; disassembled in `analysis/012`) | LMJ config |

`PowerAdvancedRepository` handlers parse incoming opcodes `0x01` (`_handleDeviceInfo`), `0x1D` (`_handleSNCode`), and sport subcodes `0x10`, `0x12`, `0x14`, `0x16` (`_handleDataSport0x10/0x12/0x14/0x16` — these are the strings `dataQueryUpdate_0x10` etc. seen in symbol names: they live in `power_adv_repository.dart` for LMJ/X1, **not** P1 `09 04`!).

Also in `INNODIGYM 0.1.2` strings: `SPERAX_F1` / `SPERAX_RM-01` (Sperax OEM fitness hardware using Innodigym/Renhe electronics — manufacturer IDs `0xCB90` / `"SPERAX_RM-01"` + service `1826` branches handle those OEM devices).

### 8.2 OTA / firmware update family (`OtaCommands`, `blue/commands/ota_commands.dart`) — NEVER SEND

All go through `encryptCmd` on the BLE link during OTA mode (`RHDeviceType.ota`, value `100` = `0x64` in enum table; app scans separately for OTA via `sortOtaDeviceInfo`). Verified method names:
- `otaShakeHand_D1` / `OtaCommands.handshake` — opcode **`0xD1`** handshake (`0.1.2` builds `D1` prefix frame).
- `IAPWrite` / `otaWritePack_D3` — opcode **`0xD3`** firmware data packet writes.
- `exitBootloaderCheck` / `otaFinishBoot_D5` — opcode **`0xD5`** bootloader finish/exit.
- `queryChipVersion` / `otaReadInfo_D7` — opcode **`0xD7`** chip info / version read (`"AAAAAA otaReadInfo_D7 key:"` debug string present).
OTA repository strings: `ota_device_code`, `ota_device_type`, `ota_chip_num`, `BOOTLOAD`, `bootloader`, `/api/ota/version/list`. **Never send any of these to a P1** outside an intentional vendor firmware recovery procedure.

---

## 9. Summary of what is established vs still unknown for P1 Plus

### Established (`observed` / `verified-native`)
- App architecture: Flutter (`flutter_blue_plus` via stock Android plugin `com.lib.flutter_blue_plus.FlutterBluePlusPlugin`; Java `MainActivity` empty). Same protocol codebase family across VT Fit and INNODIGYM.
- GATT: `FFF0` service, `FFF1` notify (machine→client), `FFF2` write-without-response (client→machine), `FFF3` read radio firmware ASCII. `180D` advertised HR service. No bonding or auth handshake required for read-only requests (confirmed on P1 Max hardware).
- Framing `F5 | len(2B LE) | payload | CRC16(2B LE) | FA` with CRC-16 reflected `0xA327` (`0xE4C5` catalogue), init `0xFFFF`, xorout 0 over unescaped length+body, interior `0xF0..0xFF` escaped as `F0 (b & 0x0F)`, plus exact `need_split` flag semantics and receiver length-rewrite rules. Verified on all 30 captured frames and native code.
- P1 scan/advertisement matching (`0x912F` or `0xCB90` company IDs, `type_word` `0x001F`/`0x001E` → `powerBoard`, explicit `"P1 Plus"` name override values) and `PowerModel` class routing.
- All core P1 command payloads (`01`, `09 02`, `09 04`, `05 06/08/0A/0D` BE16 0.1 kg weights, `05 0C` gear, `05 02` unload, `05 04` load, `0C 0B`/`0C 0D` volume, `03 01` unit/config family) including exact differences between VT Fit 1.3.3 and INNODIGYM 0.1.2 (`0.1.2` hardcodes `getGearCMD`, `getVolumeCMDCtrl`, `getDeviceConfig`, `getReCode` defaults).
- P1 telemetry format selection (`protocol_version` from `01` info byte `P[13]`; `> 5` → V6). Complete V6 `09 04` byte map with both hardware-verified field meanings (states, mode, set weights, forces, running rep totals, frequencies/per-rep values, L/R positions, speed words, signed velocity) and the vendor's signed-velocity `u16 - 65535` quirk.

### Partially known / inferred (needs P1 Plus hardware validation)
- P1 Plus's exact advertised name string(s) beyond `"P1 Plus"` (code checks exact `platformName == "P1 Plus"` plus general manufacturer `type_word` — if P1 Plus advertises e.g. `"P1 PLUS"` or `"P1 Plus-XXXX"`, the special-case branch wouldn't fire, though manufacturer `type_word` path still handles it if `type_word` is 30/31). Check real advertisement on your unit!
- P1 Plus's rated `maxWeight`/`minWeight` and `type` values — app reads them dynamically from `01` info (`P[8..9]`/`P[10..11]` tenths). Community reports suggest P1 models have different per-cable limits (Max 75 kg/cable confirmed; Plus/Lite lower — verify from `01` reply, do not hardcode).
- Legacy (`protocol_version <= 5`) physical wire meanings if a P1 Plus unit ships with pre-V6 firmware (app struct mapping is known; hardware field meaning on legacy untested).
- Exact physical units/scaling of `leftFrequency`/`rightFrequency` (`P[20]`/`P[21]`, values 22/18 in sample) and the exact roles of raw bytes `P[7]`, `P[28..29]`, `P[32..33]` and `01` tail `P[14..24]`.

### Unknown / not verified here
- Behavior differences in Google Play's latest `com.innodigym.power` `0.1.5` (not downloaded; `0.1.2` and `1.3.3` analyzed and cross-checked with `0.0.10` arm64).
- Live behavior under load on a physical P1 Plus (rep counter reset semantics across sessions/power cycles, exact `D0` status byte semantics for rejected commands, disconnect-while-loaded behavior, firmware-specific `09 02` 14-byte special variant).

### Recommended hardware validation checklist on a real P1 Plus (read-only first!)
1. BLE scan log: record `platformName`, `advName`, service UUIDs, manufacturer map keys and hex payloads.
2. Connect with BlueZ/Bleak `flutter_blue_plus`/Python `bleak` (`service FFF0`, subscribe `FFF1` with notify, write to `FFF2` `without_response=True`). Request MTU (e.g. 100+) if your stack wants larger ATT payloads, or stick to default (all P1 requests are 7–11 bytes on wire).
3. Send `F5 07 00 01 26 D8 FA` (`01` info) and log raw `FFF1` notifications. Decode with `p1_protocol.decode`. Record `device_type`, `max_weight_kg`, `min_weight_kg`, `protocol_version`.
4. Send `F5 08 00 09 02 61 57 FA` (`09 02` status) and `F5 08 00 09 04 16 77 FA` (`09 04` telemetry) — verify `09 04` replies and watch counters/positions while pulling gently by hand.
5. Only if comfortable and unloaded, test a light standard weight setting (e.g. `cmd_standard(5.0)` = 5 kg per cable, within device `min`/`max` limits) **without** sending `05 04` — then press the physical handle button yourself to load. Confirm rep counting and force values match `09 04` fields above.

---

## 10. Workspace deliverables index

- `INNODIGYM_P1_BLE_PROTOCOL.md` — this specification.
- `p1_protocol.py` — clean stdlib-only Python reference implementation (framing, CRC, escaping, commands with safety guards, equipment-info/telemetry parsers, scan classifier).
- `test_p1_protocol.py` — 18 unit tests covering all 30 real captured wire frames (round-trip), hardware-verified request vectors, escaping edge cases, `need_split=False`, native variant outputs, info/telemetry vectors, signed-velocity quirk, and P1 Plus scan override. Run: `python3 -m unittest -v test_p1_protocol.py` (all pass).
- `research/community-protocol.md` — consolidated public/community protocol facts with citations.
- `rea-evidence/` — saved REA Evidence JSON outputs.
- `dart-aot/` — Blutter `arm64` outputs for VT Fit 1.3.3 and INNODIGYM 0.0.10, and `power-012-arm32-dump/` (`symbols.json`, `pool.json`, `objs.txt`, `pp.txt`, `arm32_disasm.py`).
- `analysis/012/` — annotated ARM32 disassembly of all `rh_power` libraries in `0.1.2` plus differential field maps.
- `tools/` — scripts built for this study (`jadx_mcp.py`, `arm32_lib.py`, `arm32_emu.py`, `run_handlers.py`, `annot012.py`, `extract_cmds.py`, etc.).
