# Secondary Remote-Management Hardware Comparison & Recommendation

**Deployment Target:** 90-day unattended solar + Starlink remote deployment (`2026-12-15` to `2027-03-15`, `Australia/Sydney` AEDT)  
**Firmware Branch:** `feat/longterm-remote-deployment`  
**Decision Question:** What, if anything, should be placed between the Mothbox (Raspberry Pi 5) and the Starlink router for remote access, telemetry, and fault recovery?

---

## 1. Mothbox Baseline & Constraints

### Hardware & Power Profile
| Parameter | Specification / Measured Baseline | Source |
|---|---|---|
| Compute node | Raspberry Pi 5 Model B (Bookworm) | `GEMINI.md` |
| Deep-halt sleep draw (`POWER_OFF_ON_HALT=1`) | **`< 0.02 A`** at 5 V (`< 0.1 W`; `~0.25 W` incl. buck quiescent) | `GEMINI.md` |
| Awake idle draw (no lights/flash) | **`> 0.25 A`** at 12–24 V (`~3.5–5.0 W`) | `GEMINI.md` |
| Active capture / flash / upload draw | `~6–12 W` peaks (attractors, flash, Wi-Fi/Ethernet, camera) | `GEMINI.md`, `Scheduler.py` |
| Battery bank (`remote_mothbox_settings.csv`) | `22.2 V` nominal, **`568 Wh`** (`4x TalentCell PB120B1`) | `preferred_mothbox_settings.csv` |
| PMIC brownout floor | `~8.8 V` on 12 V / `5 V` buck dropout (`9.8 V` ePaper floor) | `Scheduler.py` |
| Daily duty cycle | Capture `19:00–05:50` (`11 × 50 min = 9.17 h`), `SYNC` at `12:00` (`≤ 1.5 h`), RTC sleep `~13.3 h/day` | `remote_mothbox_settings.csv` |

### Key Architectural Reality
Mothbox relies on **true RTC power-off (`POWER_OFF_ON_HALT=1`)** between scheduled capture hours and the daily `12:00` `SYNC` window. Unlike an always-on server, **the Pi 5 is powered off for ~13.3 hours per day** (and ~22.5 hours per day outside `deploy_start_date`..`deploy_end_date`). Any secondary device placed in the link path runs **24/7** unless it is also duty-cycled, so its continuous idle wattage directly subtracts from the solar-rechargeable battery budget—even while the Mothbox itself is sleeping at `<0.02 A`.

---

## 2. Candidate Hardware Architectures Evaluated

| # | Architecture | Ownership / Cost | 24/7 Continuous Power | Hard Power-Cycle Recovery? | Interactive Pre-Boot / Kernel Console? | Starlink CGNAT Traversal | Primary Risk |
|---|---|---|---|---|---|---|---|
| 1 | **Tailscale-only on Pi 5** | Already included ($0) | **0 W** when Pi halted (`<1 Wh/day` during sync) | No (relies on Pi 5 watchdog + RTC) | No (SSH only once Linux boots) | Native (DERP/WireGuard) | Cannot recover a Pi stuck in HALT / PMIC latch |
| 2 | **GL.iNet mini travel router** (between Pi & Starlink) | Already owned ($0) | `~2.5–4.0 W` (`60–96 Wh/day`) | No (network bridge only) | No | Needs Tailscale/WireGuard on router or Pi | Adds continuous solar load + extra NAT/Wi-Fi hop without fixing HALT latch |
| 3 | **JetKVM (full or mini)** | Purchasable (`~$70–$120+` + micro-HDMI/DC board) | `~1.5–2.5 W` (`36–60 Wh/day`) | **Only** with optional ATX/DC power-control add-on | **Yes** (HDMI + USB HID) | Via Tailscale/Cloud | Extra power draw, micro-HDMI cabling fragility, weatherproofing |
| 4 | **Unused Lenovo LOQ laptop** | Already owned ($0) | `~18–35 W` idle (`432–840 Wh/day`) | No | No (unless wired via serial/Ethernet) | Via Tailscale | **Unsustainable solar drain**, thermal/humidity risk, Li-ion swelling, OS sleep/updates |
| 5 | **IPP2 / Ambery IP PDU or DC Smart Relay** | Purchasable (`~$35–$150`) | AC PDU: `2–4 W` + inverter `10–20 W` (`~300+ Wh/day`)<br>DC relay: `0.5–1.5 W` (`12–36 Wh/day`) | **Yes** (full upstream 12V/24V power cut) | No | Requires local LAN/Starlink reachability (plus Tailscale subnet or cloud relay) | AC PDU requires an always-on inverter; DC relay needs weatherproof enclosure & fail-closed NC wiring |
| 6 | **Hybrid: Tailscale on Pi 5 + Low-Power DC Smart Relay** *(optional GL.iNet only if Starlink lacks Ethernet/VLAN)* | `~$25–$60` for DC relay | `~0.5–1.5 W` (`12–36 Wh/day`, or `<5 Wh/day` with latching relay) | **Yes** (out-of-band power cycle via Starlink LAN) | No (relies on watchdog + `dirty_boot_count`) | Tailscale on Pi + Tailscale subnet / GL.iNet or cloud-connected DC relay | Slightly more wiring; relay must default **Closed (ON)** so relay failure never strands Mothbox off |

---

## 3. Concrete 90-Day Solar Power Budget Analysis

Assumptions for a `568 Wh` battery bank (`4x PB120B1`, usable ~`450–500 Wh` conservative) recharged by solar during Australian summer (`2026-12-15` to `2027-03-15`, ~`5–6` peak sun hours/day on average, dropping to `<1.5` peak sun hours during multi-day coastal storms):

### Mothbox-Only Baseline (Option 1: Tailscale on Pi 5)
- **RTC Halt (`13.33 h/day` @ `<0.25 W`):** `~3.3 Wh/day`
- **Nightly Capture (`9.17 h/day` @ `~5.5 W` avg across camera/flash/idle):** `~50.4 Wh/day`
- **Daily `SYNC` (`<= 1.5 h/day` @ `~4.5 W` avg with Wi-Fi off when on `eth0`):** `~6.8 Wh/day`
- **Mothbox Daily Total:** **`~60.5 Wh/day`** (`~5.45 kWh` over 90 days)
- **Battery Autonomy (zero sun):** `500 Wh / 60.5 Wh/day` ≈ **`8.3 days`**

### Added 24/7 Burden by Secondary Hardware

| Secondary Hardware Option | Added Daily Energy | Added 90-Day Energy | Combined Daily Load (Mothbox + Secondary) | Zero-Sun Autonomy (`500 Wh` usable) | Verdict on Solar Budget |
|---|---|---|---|---|---|
| **1. Tailscale-only on Pi 5** | **`+0.5 Wh/day`** (sync CPU only) | **`~0.05 kWh`** | **`~61 Wh/day`** | **`~8.2 days`** | **Optimal** — zero standby drain |
| **2. GL.iNet mini travel router** (3 W avg) | `+72 Wh/day` | `+6.5 kWh` | `~133 Wh/day` | `~3.8 days` | Cuts autonomy more than in half |
| **3. JetKVM + DC board** (2 W avg) | `+48 Wh/day` | `+4.3 kWh` | `~109 Wh/day` | `~4.6 days` | Moderate tax; viable only with oversized solar |
| **4. Lenovo LOQ laptop** (25 W avg idle) | **`+600 Wh/day`** | **`+54.0 kWh`** | **`~661 Wh/day`** | **`< 0.8 days`** | **Disqualified** — exhausts entire 568 Wh pack daily |
| **5a. AC IPP2 / Ambery PDU** (+ inverter 15 W) | `+360 Wh/day` | `+32.4 kWh` | `~421 Wh/day` | `~1.2 days` | **Disqualified** unless Starlink already runs an oversized AC inverter |
| **5b. DC Smart Relay** (1 W avg, NC) | `+24 Wh/day` | `+2.2 kWh` | `~85 Wh/day` | `~5.9 days` | **Viable** if remote hard-reset is required |
| **6. Hybrid (Pi Tailscale + DC Relay, or GL.iNet subnet)** | `+24 Wh/day` (relay)<br>`+96 Wh/day` (relay + GL.iNet) | `+2.2 kWh` / `+8.6 kWh` | `~85 Wh/day` / `~157 Wh/day` | `~5.9 days` / `~3.2 days` | Relay-only hybrid is sustainable; avoid continuous GL.iNet unless solar is oversized |

*(Note: Starlink dish + Starlink router itself draws `~35–75 W` continuously if AC-powered; if Starlink runs on a separate site power system, keeping Mothbox's own DC battery bank isolated from 24/7 secondary loads preserves the full 8+ days of capture autonomy.)*

---

## 4. Failure-Mode Matrix

| Failure Mode | Option 1: Tailscale-Only on Pi 5 | Option 2: GL.iNet Router | Option 3: JetKVM (+ DC ext) | Option 4: Lenovo LOQ Laptop | Option 5b/6: DC Smart Relay (+ Tailscale) |
|---|---|---|---|---|---|
| **Python / Sync hang while awake** | **Recovered** by `RuntimeWatchdogSec=60s` + `arm_shutdown_deadman()` (20m) | Same as #1 | Same + manual reset | Same | Same + out-of-band power cycle |
| **Pi 5 missed RTC wake / PMIC HALT latch** | **Not recoverable remotely** (needs site visit) | **Not recoverable** | **Recoverable** (only with DC/ATX extension) | **Not recoverable** | **Recoverable** via remote relay toggle |
| **Bootloader / SD FAT corruption** | Mitigated by `mothbox_paths.py` ext4 split + `eeprom_safe.py` | Mitigated in firmware | Same + HDMI shows bootloader error | Same | Same (power-cycle helps if transient, not dead SD) |
| **Bad OTA firmware push (`Scheduler.py` syntax error)** | **Prevented** by `remote_update.sh` (`py_compile` + `check_names.py` auto-rollback) | Same | Same + HDMI console | Same | Same |
| **Starlink CGNAT / WAN IP change** | **Handled** by Tailscale (`--ssh`, key expiry disabled) | Needs Tailscale/WG on router | Handled by JetKVM cloud/Tailscale | Handled by Tailscale | Relay needs cloud/Starlink-LAN Tailscale subnet |
| **GCP OAuth 7-day token expiry** | **Prevented** by "In production" checklist (`setup_remote_node.sh`) | Same | Same | Same | Same |
| **Wi-Fi radio lockup / high power draw** | **Mitigated** by `network_interface=ethernet` (or `auto`) + `rfkill block wifi` | GL.iNet handles Wi-Fi -> Ethernet | Wired Ethernet | Wi-Fi/Ethernet | Wired Ethernet recommended |
| **Unbounded SSH session drains battery** | **Prevented** by `hold_awake.sh` + `Scheduler.py` +2h hard cap | Same | Same | Same | Same |

---

## 5. Clear Recommendation

### Primary Recommendation: **Tailscale-Only on the Pi 5 (Wired Ethernet Preferred)**
For a 90-day solar deployment using the Mothbox `568 Wh` battery architecture, **place nothing in between the Mothbox and the Starlink router** if Starlink provides an Ethernet port (or Starlink Ethernet adapter) within cable reach:
1. **Zero standby energy penalty (`~0.5 Wh/day`)** preserves the full `~8.2 days` of zero-sun battery autonomy.
2. **Fewest failure points:** No extra Linux router, laptop OS, micro-HDMI ribbon, or AC inverter that can hang, overheat, or drain the battery in weatherproof enclosures.
3. **Starlink CGNAT solved natively:** `tailscale up --ssh` (with **"Disable key expiry"**) works directly behind Starlink CGNAT without port forwarding or a jump host.
4. **Lower Pi 5 power during `SYNC`:** Using `network_interface=ethernet` (or `auto` with Ethernet plugged in) disables the Pi 5 Wi-Fi radio (`rfkill block wifi` / `lowpower.sh`) during the 90-minute daily sync window.

### When to Choose Hybrid (Option 6: Tailscale on Pi 5 + Low-Power DC Smart Relay)
Add a **normally-closed (fail-safe ON) DC smart relay** (`~0.5–1.5 W`, wired in series with the Mothbox 12V/24V input) **only if**:
- The field site is >2–3 hours away (high cost of a truck roll to power-cycle a rare Pi 5 PMIC/RTC latch-up), **AND**
- The Starlink site already has an always-on local gateway/relay controller (e.g., on the Starlink AC/DC bus, **not** draining the Mothbox's own 568 Wh pack) or solar capacity has `>= +30 Wh/day` margin.
- If the Starlink router has **no** Tailscale subnet router capability and only Wi-Fi is available near the Mothbox, your already-owned **GL.iNet mini travel router** can serve as a dedicated Ethernet bridge + Tailscale subnet router for the DC relay—powered from the Starlink power rail rather than the Mothbox battery whenever possible.

### Explicitly Rejected Options
- **Unused Lenovo LOQ Laptop (Option 4):** Consumes `~432–840 Wh/day` idle—more than the Mothbox's entire `568 Wh` battery bank every 24 hours—while adding thermal, Li-ion swelling, and Windows/OS auto-sleep failure modes.
- **AC IPP2 / Ambery IP PDU (Option 5a):** Requires an always-on DC-to-AC inverter unless AC grid power is already present on site; an inverter's no-load draw (`10–20 W`) destroys the solar budget.
- **JetKVM (Option 3):** Only justified for lab bench debugging or if pre-boot HDMI diagnostics are mandatory on a mains/oversized-solar rig; its `36–60 Wh/day` draw and micro-HDMI cabling add unnecessary field fragility compared to `remote_update.sh` rollback + `RuntimeWatchdogSec=60s`.

---

## 6. Mothbox-Side Configuration Hooks (`feat/longterm-remote-deployment`)

All software hooks required to operate safely with **Option 1 (Tailscale-only)** or **Option 6 (Hybrid DC Relay)** are built into this release:

| Hook / Setting | Location | Purpose in 90-Day Remote Deployment |
|---|---|---|
| `network_interface` (`auto` \| `ethernet` \| `wifi`) | `remote_mothbox_settings.csv`, `Scheduler.py` | Prefers wired Ethernet (`eth0`) when link carrier is up and keeps Wi-Fi radio blocked (`rfkill`) to save power; falls back to Wi-Fi in `auto`. |
| `sync_hour` & `sync_runtime` (`12`, `90`) | `remote_mothbox_settings.csv`, `Scheduler.py`, `CloudSync.py` | Daily daytime `SYNC` window (never suppressed by `deploy_start_date`/`deploy_end_date`) for NTP+RTC sync, Tailscale check-in, `rclone copy`, verified pruning, and health report. |
| `deploy_start_date` / `deploy_end_date` | `remote_mothbox_settings.csv`, `Scheduler.py` | Gates **nightly capture only** (`2026-12-15` .. `2027-03-15`), keeping the daily `SYNC` window active before deployment start and after deployment end so the box stays remotely reachable. |
| `hold_awake.sh` (`/tmp/mothbox_hold_awake`) | `Mothbox_Unified/scripts/hold_awake.sh`, `Scheduler.py` | Operator runs `hold_awake.sh` during interactive Tailscale SSH maintenance; `Scheduler.py` checks both `/tmp/mothbox_hold_awake` and `who` SSH sessions, extending shutdown in 15-min increments up to a **+2 hour hard safety cap**. |
| `RuntimeWatchdogSec=60s` | `tools/setup_remote_node.sh` (`/etc/systemd/system.conf.d/99-mothbox-watchdog.conf`) | Pi 5 hardware watchdog resets a wedged kernel within 60 seconds during awake `CAPTURE` or `SYNC` windows. |
| `dirty_boot_count` circuit breaker (`>= 3`) | `Scheduler.py`, `CloudSync.py` health report | Detects repeated brownout/watchdog boot loops (`dirty_boot_count >= 3`) to prevent battery destruction and surfaces the counter in daily health alerts. |
| `notify_url` | `remote_mothbox_settings.csv`, `CloudSync.py` | Posts daily status (`ntfy.sh`-compatible) with `Priority: high` on warnings (low battery, PMIC throttle, `camera=missing`, `dirty_boot_count > 0`, pending uploads). Absence of the daily `12:00` push acts as a dead-man alert. |
| `remote_update.sh` | `Mothbox_Unified/scripts/remote_update.sh` | Safe OTA `git fetch` + `--ff-only` merge guarded by `py_compile` and `check_names.py` with automatic `git reset --hard` rollback on syntax/import error. |
