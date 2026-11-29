# AGENTS.md

**Version:** 1.0
**Date:** 2026-07-01
**Purpose:** Technical reference for PowerDeck development

---

## Project Overview

**PowerDeck** is a Decky Loader plugin providing advanced power management for handheld gaming PCs and AMD desktop APUs.

- **Language:** Python 3.8+ (backend plugin), TypeScript/React (frontend UI)
- **Architecture:** Decky Loader plugin with Python backend communicating via Decky's `callable` RPC
- **License:** GPL-3.0
- **Version:** 1.0.55 (single source of truth: `VERSION` file)

---

## Quick Setup

```bash
# Clone with submodules
git clone --recurse-submodules https://github.com/fewtarius/PowerDeck.git
cd PowerDeck

# Install frontend dependencies
pnpm install

# Build everything (RyzenAdj + frontend)
./build.sh

# Quick frontend-only build
pnpm build

# Development watch mode
pnpm watch
```

**Prerequisites:**
- `cmake`, `build-essential`, `libpci-dev` for RyzenAdj
- Node.js (latest) + pnpm 10+
- Python 3.8+ with `psutil` (`pip install psutil`)

---

## Architecture

```
Decky Loader Overlay (Steam UI)
         |
         v
┌─────────────────────────────┐
│  Frontend (src/index.tsx)   │  TypeScript/React with Decky UI components
│  - Error boundary           │
│  - Game detection           │
│  - SliderField, ToggleField │
│  - Device-specific UI       │
└──────────┬──────────────────┘
           │ callable<T>() RPC bridge
           v
┌─────────────────────────────┐
│  Backend (main.py)          │  371K Python monolith
│  - Plugin lifecycle         │
│  - Callable handlers        │
│  - Hardware orchestration   │
└──────────┬──────────────────┘
           │ imports
           v
┌─────────────────────────────┐
│  py_modules/                │
│  ├── power_core.py          │  Core types, enums, base classes
│  ├── cpu_manager.py         │  CPU governors, EPP, boost, SMT
│  ├── gpu_manager.py         │  GPU frequency control (amd/intel)
│  ├── profile_manager.py     │  JSON profiles, per-game settings
│  ├── device_manager.py      │  Device detection, capability mapping
│  ├── processor_detection.py │  CPU identification from /proc/cpuinfo
│  ├── processor_db.py        │  Processor spec lookup (cTDP ceiling)
│  ├── sysfs_power_manager.py │  Sysfs-based power management
│  ├── ac_power_manager.py    │  AC adapter detection
│  ├── plugin_utils.py        │  Update/version utilities
│  ├── plugin_settings.py     │  Settings persistence
│  ├── sleep_wake_manager.py  │  Sleep/wake event handling
│  ├── steamfork_fan_control.py│ SteamFork-specific fan control
│  ├── inputplumber_manager.py│ InputPlumber controller emulation
│  └── devices/               │  Device-specific controllers
│      ├── steam_deck.py      │
│      ├── rog_ally.py        │
│      └── lenovo.py          │
└──────────┬──────────────────┘
           │
           v
┌─────────────────────────────┐
│  Hardware Interfaces        │
│  ├── RyzenAdj (AMD SMU)     │  Git submodule, compiled to binary
│  ├── Intel RAPL (sysfs)     │  /sys/class/powercap/
│  ├── amdgpu sysfs           │  /sys/class/drm/card*/device/
│  ├── cpufreq sysfs          │  /sys/devices/system/cpu/cpufreq/
│  ├── SteamOS Manager DBus   │  com.steampowered.SteamOSManager1
│  └── InputPlumber           │  Controller emulation daemon
└─────────────────────────────┘
```

**Communication Flow:**
1. User interacts with React UI (Steam overlay)
2. Frontend calls `callable<[args], ReturnType>("backend_function_name")`
3. Decky serializes args, calls Python function in `main.py`
4. Backend reads/writes hardware via sysfs, RyzenAdj, or DBus
5. Result serialized back to frontend

---

## Directory Structure

| Path | Purpose |
|------|---------|
| `main.py` | Backend plugin entry point (371K monolith - callable handlers, hardware orchestration) |
| `py_modules/` | Python modules imported by `main.py` |
| `py_modules/devices/` | Device-specific controllers (Steam Deck, ROG Ally, Lenovo Legion) |
| `src/index.tsx` | Frontend entry point (React/TypeScript with Decky UI) |
| `dist/` | Built frontend output (`index.js`, `index.js.map`) |
| `STYLE_GUIDE.md` | Frontend visual / UX conventions for plugin sections |
| `RyzenAdj/` | Git submodule - AMD SMU control utility (C, cmake build) |
| `images/` | Screenshots for README |
| `.github/workflows/release.yml` | CI/CD release pipeline |
| `build.sh` | Full build script (RyzenAdj + frontend + IIFE fix) |
| `install.sh` | One-line install script |
| `update-version.sh` | Sync VERSION file to package.json and plugin.json |
| `VERSION` | Single source of truth for version (e.g., `1.0.55`) |
| `plugin.json` | Decky plugin manifest (name, author, flags, version) |
| `package.json` | Node.js project config (pnpm, dependencies, scripts) |
| `tsconfig.json` | TypeScript compiler config |
| `rollup.config.js` | Rollup build config (uses `@decky/rollup` preset) |
| `decky.pyi` | Decky Python type stubs |
| `powerdeck-info` | Device/processor info blob |
| `powerdeck/data/processor_database.json` | AMD processor spec table (generated - do not hand-edit) |
| `powerdeck/hardware/processor_db.py` | Processor spec lookup: matches /proc/cpuinfo, returns cTDP bounds |
| `tools/build_processor_db.py` | Regenerates the spec table from AMD's CSV export |
| `scratch/` | Gitignored working documents (analysis, plans) |

---

## Code Style

### Python Conventions

**Imports order:** stdlib -> third-party -> py_modules:
```python
import os
import subprocess
from typing import Dict, List, Optional

import decky_plugin
import psutil

from cpu_manager import CPUManager
from power_core import PowerProfile, CPUVendor
```

**Class structure:**
```python
class MyManager:
    """Manages [thing] for PowerDeck."""
    
    def __init__(self):
        self.logger = decky_plugin.logger
        # Initialize caches and state
        self._cache = None
    
    def public_method(self, arg: str) -> bool:
        """Public API - returns simple types for callable bridge"""
        ...
    
    def _private_method(self) -> None:
        """Internal implementation detail"""
        ...
```

**Logging:** Use `decky_plugin.logger`:
```python
import decky_plugin

# In main.py, standardized wrappers exist:
info_log("message")      # Always visible when disk logging enabled
debug_log("message")     # Only when POWERDECK_DEBUG=true
error_log("message")     # Always visible when disk logging enabled
debug_error("message")   # Only when POWERDECK_DEBUG=true

# In py_modules, use decky directly:
decky_plugin.logger.info("[PowerDeck] message")
```

**Docstrings:** Triple-quoted at module and method level:
```python
"""
Module purpose - brief description.
"""
```

**Error handling:** Return sentinel values or False, avoid exceptions across the callable bridge:
```python
# Backend callable handlers in main.py:
def some_handler(arg: str) -> bool:
    try:
        result = do_work(arg)
        return result is not None
    except Exception:
        traceback.print_exc()
        return False
```

**Underscore prefixes:** `_method()` for private/internal, no underscore for public API.

**Type hints:** Used throughout (`Optional[str]`, `Dict[str, Any]`, `List[int]`, `Tuple[int, int]`).

**Enums and dataclasses:** Preferred over raw dicts for structured data:
```python
from enum import Enum, IntEnum
from dataclasses import dataclass, field, asdict

class PowerProfile(IntEnum):
    BATTERY_SAVER = 0
    BALANCED = 1
    PERFORMANCE = 2

@dataclass
class CPUProfile:
    governor: Optional[str] = None
    epp: Optional[str] = None
    boost_enabled: Optional[bool] = None
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
```

### TypeScript/React Conventions

**Components:** Functional with hooks:
```tsx
const MyComponent: React.FC<{prop: string}> = ({ prop }) => {
  const [state, setState] = useState<number>(0);
  // ...
  return <PanelSectionRow>...</PanelSectionRow>;
};
```

**Backend calls:** Always use `callable<>()` typed wrappers:
```tsx
const getDeviceInfo = callable<[], any>("get_device_info");
const setGameProfile = callable<[gameId: string, profile: any], boolean>("set_game_profile");
```

**Debug logging:** Use the `debug` object pattern:
```tsx
const debug = {
  log: (message: string, ...args: any[]) => {
    if (DEBUG_ENABLED) console.log(`[PowerDeck] ${message}`, ...args);
  },
  error: (message: string, ...args: any[]) => {
    if (DEBUG_ENABLED) console.error(`[PowerDeck] ERROR: ${message}`, ...args);
  }
};
```

**Decky UI components:** Import from `@decky/ui`:
```tsx
import { ButtonItem, SliderField, ToggleField, PanelSection, PanelSectionRow } from "@decky/ui";
```

**Icons:** Use `react-icons/fa`:
```tsx
import { FaBolt, FaCog, FaRocket } from "react-icons/fa";
```

---

## Module Naming Conventions

| Prefix | Purpose | Examples |
|--------|---------|----------|
| `*_manager.py` | High-level subsystem coordinator | `cpu_manager.py`, `device_manager.py`, `profile_manager.py` |
| `*_detection.py` | Hardware detection and identification | `processor_detection.py` |
| `*_power_*.py` | Power-specific functionality | `ac_power_manager.py`, `sysfs_power_manager.py` |
| `*_settings.py` | Configuration persistence | `plugin_settings.py` |
| `power_core.py` | Core types, enums, base classes | PowerProfile, CPUVendor, TDPMethod |
| `devices/*.py` | Device-specific controllers | `steam_deck.py`, `rog_ally.py`, `lenovo.py` |

**Backend callable naming:** `snake_case` verb_noun pattern:
```
get_device_info, set_tdp, apply_profile, get_game_profile, set_game_profile
```

---

## Testing

**No formal test suite exists.** Testing is done via:
- Manual testing on hardware (Steam Deck, AYANEO Flip, ROG Ally)
- `journalctl -u plugin_loader` for backend logs
- Decky Loader overlay for frontend testing
- `ryzenadj -i` to verify SMU TDP writes

**Before committing:**
```bash
# Verify Python syntax
python3 -m py_compile main.py
python3 -m py_compile py_modules/*.py

# Build frontend
pnpm build

# Verify dist/index.js exists
test -f dist/index.js

# Full build (including RyzenAdj)
./build.sh
```

---

## Commit Format

```
type(scope): brief description

Problem: What was broken/incomplete
Solution: How you fixed it
Testing: How you verified the fix
```

**Types:** `feat`, `fix`, `refactor`, `docs`, `test`, `chore`

**Common scopes:** `tdp`, `cpu`, `gpu`, `profile`, `rog-ally`, `steam-deck`, `strix-halo`, `ui`, `build`, `update`

**Example:**
```
fix(strix-halo): skip --apu-skin-temp on Strix Halo

Problem: ryzenadj exited rc=255 when --apu-skin-temp was passed on
Strix Halo APUs (no skin temp sensor), ignoring valid STAPM writes

Solution: Detect Strix Halo family and omit --apu-skin-temp flag

Testing: Verified on Beelink GTR9 PRO (Ryzen AI MAX+ 395) -
TDP slider works, no rc=255 errors in journalctl
```

**Pre-Commit Checklist:**
- Python syntax check passes on changed files
- `pnpm build` succeeds
- `dist/index.js` exists after build
- Commit message explains WHAT and WHY
- No `TODO`/`FIXME` comments (finish the work)

---

## Development Tools

**Common Commands:**
```bash
# Build everything
./build.sh

# Frontend only
pnpm build

# Watch mode (frontend auto-rebuild)
pnpm watch

# Install on device
./install.sh

# View backend logs
sudo journalctl -u plugin_loader -f

# Filter PowerDeck logs
sudo journalctl -u plugin_loader | grep PowerDeck

# Test RyzenAdj TDP
sudo ./RyzenAdj/build/ryzenadj -a 15000 -b 15000 -c 15000
sudo ./RyzenAdj/build/ryzenadj -i  # Read current

# Check CPU governor
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor

# Check GPU frequency
cat /sys/class/drm/card0/device/pp_dpm_fclk

# Version management
./update-version.sh      # Sync VERSION -> package.json, plugin.json
cat VERSION              # Single source of truth
```

**Deployment (manual):**
```bash
# Build the plugin zip (requires decky CLI)
decky plugin build .

# Copy to device
scp out/PowerDeck.zip deck@steamdeck:~/homebrew/plugins/
ssh deck@steamdeck "cd ~/homebrew/plugins && unzip -o PowerDeck.zip -d PowerDeck"
ssh deck@steamdeck "sudo systemctl restart plugin_loader"
```

---

## Common Patterns

### Adding a New Backend Callable

1. Add the handler function in `main.py`:
```python
# Called via callable<[arg1: str, arg2: int], bool>("my_new_function")
async def my_new_function(arg1: str, arg2: int) -> bool:
    try:
        result = do_something(arg1, arg2)
        return result is not None
    except Exception:
        traceback.print_exc()
        return False
```
2. In `src/index.tsx`, declare the typed wrapper:
```tsx
const myNewFunction = callable<[arg1: string, arg2: number], boolean>("my_new_function");
```
3. Use it in your React component:
```tsx
const result = await myNewFunction("hello", 42);
```

### Adding a New Device Controller

1. Create `py_modules/devices/new_device.py`:
```python
class NewDeviceController:
    def __init__(self):
        self.logger = decky_plugin.logger
    
    def get_capabilities(self) -> Dict[str, Any]:
        return {
            "tdp_min": 5, "tdp_max": 30,
            "supports_gpu_control": True,
            # ...
        }
    
    def set_tdp(self, watts: int) -> bool:
        # Device-specific TDP logic
        ...

def get_new_device_controller():
    return NewDeviceController()
```
2. Import in `main.py` with try/except:
```python
try:
    from devices.new_device import get_new_device_controller
    NEW_DEVICE_AVAILABLE = True
except ImportError:
    NEW_DEVICE_AVAILABLE = False
```

### Profile System

Profiles are JSON files in `~/.config/powerdeck/profiles/`:
```
~/.config/powerdeck/profiles/
├── default_ac.json       # Base AC profile
├── default_battery.json  # Base battery profile
├── {appid}_ac.json       # Per-game AC profile
└── {appid}_battery.json  # Per-game battery profile
```

Profile structure (via `PowerProfileData` dataclass):
```json
{
  "name": "Game Name",
  "tdp": 15,
  "cpu": {
    "governor": "schedutil",
    "epp": "balance_power",
    "boost_enabled": true,
    "smt_enabled": true
  },
  "gpu": {
    "mode": "balance",
    "min_frequency": 200,
    "max_frequency": 2200
  }
}
```

### Sysfs Paths (Key Interfaces)

| Resource | Path |
|----------|------|
| CPU governor | `/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor` |
| CPU EPP | `/sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference` |
| CPU boost | `/sys/devices/system/cpu/cpufreq/boost` |
| SMT control | `/sys/devices/system/cpu/smt/control` |
| CPU online | `/sys/devices/system/cpu/cpu*/online` |
| AMD P-State mode | `/sys/devices/system/cpu/amd_pstate/status` (read/write "active"/"passive"/"guided") |
| GPU frequency (AMD) | `/sys/class/drm/card*/device/pp_dpm_sclk` |
| GPU perf level (AMD) | `/sys/class/drm/card*/device/power_dpm_force_performance_level` |
| GPU freq min/max (Intel) | `/sys/class/drm/card*/gt_min_freq_mhz`, `gt_max_freq_mhz` |
| RAPL (Intel) | `/sys/class/powercap/intel-rapl*/` |
| PCIe ASPM | `/sys/module/pcie_aspm/parameters/policy` |
| USB autosuspend | `/sys/bus/usb/devices/*/power/control` |
| AC adapter | `/sys/class/power_supply/*/online` |

### DBus Integration

```python
# SteamOS Manager (if available)
STEAMOS_MANAGER_DBUS_NAME = "com.steampowered.SteamOSManager1"
STEAMOS_MANAGER_DBUS_PATH = "/com/steampowered/SteamOSManager1"
STEAMOS_MANAGER_DBUS_IFACE = "com.steampowered.SteamOSManager1.RootManager"

# ExternalManager1 for claiming power/fan subsystems
EXTERNAL_MANAGER_DBUS_IFACE = "com.steampowered.SteamOSManager1.ExternalManager1"
```

**Pattern:** Always check boolean return from DBus calls. Fall back to direct sysfs if DBus returns False (SteamOS Holo/JELOS builds may not register all methods).

---

## Documentation

### What Needs Documentation

| Change Type | Required Documentation |
|-------------|------------------------|
| New feature | Update README.md features section |
| New device support | Add to README.md compatibility tables |
| API change (callable) | Update AGENTS.md common patterns |
| Build process change | Update build.sh comments + AGENTS.md |
| User-facing UI change | Update README.md screenshots/features |

### Documentation Files

| File | Purpose |
|------|---------|
| `README.md` | Project overview, features, compatibility, install |
| `AGENTS.md` | This file - technical reference |
| `.clio/instructions.md` | Project methodology (Unbroken Method) |
| `scratch/` | Gitignored working documents |

---

## Anti-Patterns (What NOT To Do)

| Anti-Pattern | Why It's Wrong | What To Do |
|--------------|----------------|------------|
| Assume DBus call succeeded | SteamOS Holo/JELOS may not register all methods | Check boolean return, fall back to sysfs |
| Hardcode TDP limits | Different devices have different ranges | Read from device capabilities |
| Skip `--apu-skin-temp` check on AMD | Strix Halo has no skin temp sensor | Detect family, conditionally omit flag |
| Pass complex objects across callable bridge | Serialization can fail | Return simple types (bool, int, str, dict) |
| Use bare `except:` | Swallows useful error info | Use `except Exception:` and log traceback |
| Add new py_module without sys.path setup | Installed plugin flattens directories | Ensure `main.py` sys.path handling covers new module locations |
| Change VERSION file directly without sync | Package/plugin versions get out of sync | Run `./update-version.sh` |
| Create files in `.clio/` manually | CLIO manages its own directory | Let CLIO handle `.clio/` internals |
| Leave DEBUG_ENABLED=true in production | Verbose logging impacts performance | Set to false before release build |
| Hardcode "schedutil" governor for EPP swap | On amd-pstate-epp active mode, only "performance" and "powersave" are available — "schedutil" silently fails, leaving governor at "performance" which restricts EPP to performance-only | Use `_best_epp_governor()` to auto-select the best available non-"performance" governor |
| Use `threading.Lock()` for sysfs locks when functions call each other | `set_epp` calls `set_governor` while holding the lock — `Lock` deadlocks, `RLock` is reentrant | Use `threading.RLock()` for `_sysfs_lock` |
| Apply EPP before pstate mode | On classic amd-pstate, EPP sysfs files only exist in "active" mode — the write silently fails | Apply `pstateMode` FIRST in `_apply_profile_full`, before governor and EPP |
| Hide governor/EPP when `active_method == "platform_profile"` | ACPI platform_profile drives EC power limits and fan on Emdoor/Strix Halo hardware; it does not own cpufreq. Hiding EPP left users with no performance lever while the profile sat at `balance_performance` | Gate the EPP slider on `pstate.epp_available` only — the backend already gates that on pstate mode "active" |
| Gate the TDP section on `!platform_profile_available` | On hardware that exposes both ACPI platform_profile and a usable ryzenadj (Emdoor N161L / Strix Halo), the platform profile is a coarse three-bucket control while ryzenadj sets an arbitrary watt value. The gate hid the watt slider while ryzenadj was fully functional, leaving the chip pinned at the firmware default (15W) with the GPU clamped to DPM level 0 | Gate on `tdp_control.method` being `native_tdp` or `intel_rapl`; render the TDP and Platform Profile sections independently |
| Default a profile to a fixed TDP | A fresh profile carrying `tdp=15` applies 15W through ryzenadj at every startup and profile switch, silently capping 70W-class APUs | `PowerProfile.tdp` is `Optional[int]` and defaults to `None`; PowerDeck only writes watts after the user sets one |
| Report `active_method == "platform_profile"` when ryzenadj is usable | The reported method drives UI decisions; claiming platform_profile while ryzenadj owns the watt limit hides controls | `_detect_power_control_method()` returns `native_tdp` whenever `native_tdp_available`, and keeps `platform_profile_available` for the EC/fan slider |
| Apply `platformProfile` after `tdp` in `_apply_profile_full` | On EmdAcpi hardware the platform profile routes into the firmware's `E004`, which rewrites the entire SMU power table for the selected mode. Writing it second silently discards the watt value ryzenadj just set, in the same pass | Apply `platformProfile` before `tdp`; `apply_settings()` re-applies the profile's watts after a standalone `platformProfile` write |
| Wire `emdoor_fan` `power[1-6]_cap` into a TDP path | The attributes accept writes and return success, but the driver sends them through the EC mailbox (`CMS0`/`CMS1` at 0x72/0x73) while the firmware reaches those registers through the AMD SMU mailbox at SystemIO 0x80. Nothing is listening: capping `power1_cap` at 60 W still measured 159 W peak | Treat them as non-functional. Use ryzenadj for watts. Only revisit if the SMU mailbox gets implemented in the driver |
| Offer all four cooling profiles on a backend with fewer states | `emdoor_fan` implements only AUTO and MAX, so `quiet` and `moderate` looked selectable but changed nothing | `available_profiles()` returns the subset the detected backend acts on, and `CoolingSection` renders that list instead of the hardcoded `COOLING_PROFILES` |
| Parse `ryzenadj -i` by splitting on whitespace and taking the token after the name | Current ryzenadj prints a pipe table (`\| STAPM LIMIT \| 132.000 \| stapm-limit \|`), so the token after the name is `\|`, `int()` raises, and `get_tdp_native()` returned `None` on every call while looking like a clean miss | Use `tdp.parse_smu_info()`, which strips the pipes. It also normalises units: legacy builds printed milliwatts, current builds print watts, so a value `>= 1000` is divided by 1000 |
| Re-apply a GPU mode by writing the level the driver already holds | amdgpu's `power_dpm_force_performance_level` store returns early when the value equals what it has, reporting success while doing nothing. After suspend the driver re-initialises DPM state, so a profile carrying the same mode as before left the clocks clamped wherever the resume path put them - users fixed it by dragging to Auto and back | `gpu.set_mode()` writes `"auto"` first when the live level already matches, forcing a real transition. Verified on flip and ally: a differing level issues one write, a matching level issues `["auto", "low"]` |
| Render the GPU slider from `profile.gpuMode` alone | The saved profile and the hardware disagree after resume, and the UI showed a mode the GPU was not in, so the only visible way to force a change was the manual Auto-and-back dance | `get_state()` reports `capabilities.gpu_mode` from `gpu.get_mode()`, and `GpuSection` prefers it over the profile, flagging the mismatch in the slider description |
| Treat a live GPU reading of `"auto"` as valid when the DPM file is missing | Intel GPUs have no `power_dpm_force_performance_level`; defaulting to `"auto"` makes the plugin claim a reading it never took, and the resume watchdog would then chase a phantom mismatch | `gpu.get_mode()` returns `None` when no card exposes the file, and callers fall back to the saved profile |
| Count write successes in a drift watchdog | `_apply_field()` returning `True` only proves the sysfs write was accepted, not that the value stuck. Resetting the counter on success means the stand-down can never trigger, so the loop runs forever against hardware PowerDeck does not own | Count *drift detections* and reset only on observed agreement. Both `_verify_gpu_mode()` and `_verify_cpu_hints()` follow this |
| Count online CPUs by reading `cpu*/online` | cpu0 has no `online` file and is always up, so the reader and the writer were both off by one and agreed with each other: asking for 4 cores brought cpu1-4 online *plus* cpu0, giving 5, while the readback confirmed 4 | `cpu.get_online_cores()` starts at 1 for cpu0; `set_online_cores(n)` brings up `n-1` of the hotpluggable CPUs. On flip and ally the count now matches the `online` mask (`0-7` reads 8, previously 7) |
| Store `governor="performance"` alongside a non-`performance` EPP | Under amd-pstate-epp the `performance` governor restricts the hint set to `performance`, so the pair is unachievable: `set_epp()` moves the governor off `performance` to unlock the hint, silently undoing the governor write that ran moments earlier. The profile fought itself on every apply | `_snap_profile_to_hardware()` reconciles the pair at load, and `apply_settings()` records whichever governor the hardware settled on so the next load cannot appear to "revert" the user's choice |
| Write ASUS `asus_custom_fan_curve/pwm1_enable` with plain-hwmon values | asus-wmi.c registers two hwmons whose `pwm1_enable` take *different* values. `fan_curve_enable_store()` accepts 1 (enable the stored curve), 2 (hand the fan to firmware) and 3 (reset to factory), and rejects 0 with `EINVAL`. PowerDeck sent 1 for auto - which *enables* a curve it never wrote - and 0 for every other profile, which the driver refused. Only "auto" appeared to work, and it did the opposite thing | Drive the plain `asus` hwmon instead: `pwm1_enable_store()` maps 0 to full speed and 2 to automatic for the SPEC83 fan type, and writing it also clears the custom curve. `available_profiles()` returns `["auto", "aggressive"]` because neither attribute can bias a curve |
| Test control availability by file existence | `/sys/module/iwl*/parameters/power_save` is 0444: present on every Intel box, unwritable even as root. `wifi_available()` reported True and every write failed. Existence proves the file is there, never that the control works | Probe the operation. `wifi_available()` now runs `iw dev <iface> get power_save` and reports True only when an interface answers. Cache positives only - the plugin starts before the wireless interface necessarily exists, and latching a negative would hide the control for the session |
| Derive slider bounds from a live hardware reading | `pp_dpm_sclk` lists the DPM levels *currently enabled*, not the range the GPU supports. Once a profile narrowed the window, capabilities reported the narrow window and the slider could never be widened again without a reboot. Measured on flip and ally: bounds read 800-1100 MHz while `OD_RANGE` said 800-2700 MHz | `gpu.get_freq_range()` prefers the `SCLK:` `OD_RANGE` line from `pp_od_clk_voltage`, falling back to the DPM table when that file is absent. `capabilities._gpu_freq_range()` now delegates to it |
| Fix a duplicated helper and stop | `gpu.get_freq_range()` and `capabilities._gpu_freq_range()` both parsed `pp_dpm_sclk`, but only the capabilities copy feeds `caps.min/max_gpu_freq` and therefore the UI slider; `gpu.get_freq_range()` had no callers at all. Patching it alone left the user-visible bug completely intact while looking done | Grep for callers before fixing a helper, and for copies of its logic. `capabilities._gpu_freq_range()` and `_available_fan_profiles()` are now aliases of the hardware backends so there is one implementation of each |

**EPP & Governor Interaction (amd-pstate / amd-pstate-epp):**

- In `active` mode, the full EPP hint set (`default`, `performance`, `balance_performance`, `balance_power`, `power`, `custom`) is exposed and writable.
- With governor=`performance`, the kernel silently coerces EPP writes to `performance` — CPU idles at boost clocks on all cores.
- `set_epp()` auto-swaps to `_best_epp_governor()` (prefers `schedutil` > `powersave` > `ondemand` > `conservative`) when governor=`performance` and EPP≠`performance`.
- `set_governor()` auto-falls-back to the best available non-`performance` governor when the requested one is not in `scaling_available_governors`.
- On amd-pstate-epp active mode (Zen 4+, kernel 6.18+), only `performance` and `powersave` governors are available.
- `_pstate_caps()` uses runtime detection (reads sysfs) rather than static init-time caps, so UI gated on `epp_available` reflects the current mode immediately after a mode switch.
- `capabilities.governor` / `capabilities.epp` / `capabilities.platform_profile` are live sysfs readings, not profile values. The UI displays these so a coerced/rejected write or an external tool is visible immediately.
- On devices that expose ACPI `platform_profile` without native TDP (`active_method == "platform_profile"`), `_apply_tdp()` is a no-op. It used to soft-map watts into governor/EPP, which fought the profile's own `governor`/`epp` fields on every switch.
- Available-governor snapping: profiles saved on a different driver (`schedutil` from intel-pstate) are snapped to `_best_epp_governor()` on load in `initialize()` / `switch_active_profile()` and re-persisted. `set_governor()`'s silent fallback otherwise leaves the stored value lying about the hardware.

**TDP control (ryzenadj) vs ACPI platform_profile:**

- On EmdAcpi hardware (`emdoor-wmi`, Nimo Axis N161L and siblings) they are **not** orthogonal: writing `/sys/firmware/acpi/platform_profile` *does* move the SMU power limits. The kernel driver loads an SSDT exposing `\_SB.EWMI.EPWR` - a copy of the firmware's own `WMCC` with one out-of-bounds `CreateField` length corrected - and that method stores the mode in the AML integer `ECPM` then runs `E004`, which writes the whole AMD power table. Measured on an N161L under a 24-thread load: 159 W in `performance`, 114 W in `balanced`, 59 W in `low-power`, matching `E004`'s tables (132/160/154, 90/115/100, 55/81/70 W STAPM/fast/slow). The firmware's `WMCC` is unpatchable on Linux - its bogus field makes ACPICA abort it with `AE_AML_BUFFER_LIMIT` - so without the EPWR overlay `ECPM` is pinned at its default of 3 and no profile write changes anything.
- Do not read or write EC `PWMD` (0x7C) to control the mode. `PWMD` is an *output*: `E004` ends with `PWMD = ECPM`, so anything written there is overwritten by the next `E004` while the limits stay put. There is no `ECWR` register in EC RAM at all - the AML name lives in `OperationRegion(ECMM, SystemMemory, 0xFEFF0400, 0x100)`, and EC RAM 0x78 is writable but unread by the firmware.
- `E004` also re-runs on EC availability at boot and every resume, on AC adapter changes, on battery status changes, and on an unrelated EC query (`_Q46`). Its body branches on `BPCN` (battery percent) at `>=0x32` and `>=0x14`, so **a battery crossing 50% or 20% retunes the limits with no AC-state change at all**. A watt value set through ryzenadj is therefore transient on this hardware.
- `_game_monitor` closes that gap with a verify-and-reassert watchdog rather than per-trigger hooks: `_verify_tdp_limit()` reads the live STAPM through `ryzenadj -i` (~60ms) every `TDP_VERIFY_TICKS` ticks and re-asserts the profile's watts when they disagree. Enumerating triggers cannot work, because the battery-percent path is invisible to an AC-transition check and third-party SMU writes are invisible to anything. Resume is detected by wall-clock advancing further than `CLOCK_MONOTONIC` (`_sleep_gap`) so the wake path re-asserts immediately instead of waiting a full interval.
- The watchdog stands down after `DRIFT_MAX_FAILED_ASSERTS` losing attempts and logs once, so it cannot fight the firmware or another tool in a loop. `_arm_tdp_watchdog()` re-arms it on any deliberate TDP write (slider, profile switch, platform-profile watts re-apply) - without that, dragging the slider back to the same watt value would leave enforcement off. Profiles with `tdp=None` are never touched; there the firmware is meant to own the limits.

**Resume re-apply (GPU mode, governor/EPP):**

- Resume is when the kernel and firmware re-own the hardware, so `_game_monitor()` verifies more than watts on a detected resume: `_verify_gpu_mode()` and `_verify_cpu_hints()` run alongside `_verify_tdp_limit()`. On a steady tick only TDP is checked, because it is the value EmdAcpi firmware rewrites unprompted; GPU mode and governor/EPP move on resume or via another tool, and re-reading them every few seconds buys nothing.
- Verified end-to-end on an ROG Ally X: the DPM level was forced to `auto` while the active profile wanted `battery`, the box suspended for 25 s via `rtcwake -m freeze`, and the running plugin logged both `GPU mode drift: hardware is 'auto', profile wants 'battery' (after resume); re-applying` and `TDP drift: firmware reports 28W, profile wants 30W (after resume); re-applying`, restoring `low` with no manual intervention.
- `_verify_gpu_mode()` treats a live reading of `range` as satisfying a `fixed` profile, because both write the `manual` level and the driver cannot distinguish them. Without that the check re-applies forever.
- `_verify_cpu_hints()` compares the governor and EPP as a pair and stays quiet when the profile's governor is absent from `scaling_available_governors`: a value PowerDeck cannot write is not drift it can fix.
- `_arm_drift_watchdog(key)` clears the GPU and CPU stand-down counters on a slider move and on any profile switch, matching how `_arm_tdp_watchdog()` works for watts.
- `_apply_profile_full()` applies `platformProfile` **before** `tdp`, and `apply_settings()` re-applies the profile's watts after a `platformProfile` write. Reversing that order discards the user's watt value inside a single pass, because the platform profile rewrites the same SMU limits ryzenadj just set.
- ryzenadj still wins for the watt slider (`_detect_power_control_method()` prefers `native_tdp`): it sets an arbitrary watt value, where the platform profile offers only three firmware buckets. Both controls remain visible and the platform profile additionally retunes EC fan behaviour.
- The `emdoor_fan` hwmon exposes a custom `fan_mode` (1=AUTO, 2=MAX) and no `pwm*_enable` files, so the four-way cooling profile list collapses: `aggressive` maps to MAX, everything else to AUTO. The EC has no way to bias its curve, so `quiet` and `moderate` are dropped from `available_profiles()` rather than presented as no-ops.
- `_tdp_limits_from_processor_db()` derives the slider ceiling from the **spec table**, not the live SMU. `PPT LIMIT APU` reports the limit the firmware is *currently* set to (70W on the Emdoor N161L), never what the silicon is rated for (AMD publishes 45-120W for the AI Max+ 395). Using the runtime value as the ceiling capped the slider at 70W and made 120W unreachable. Intel still takes its bound from RAPL; a missing spec entry falls back to `PPT LIMIT APU`, then to 4-25W. `default_tdp` stays the live `STAPM LIMIT`, so an unset profile shows what the firmware actually shipped with. Results are cached in `_TDP_RANGE_CACHE` / `_SMU_INFO_CACHE`.
- The spec table is `powerdeck/data/processor_database.json`, generated by `tools/build_processor_db.py` from AMD's CSV export (https://www.amd.com/en/products/specifications/processors.html). Do not hand-edit it. `cTDP` supplies `tdp_min`/`tdp_max`; `Default TDP` supplies `tdp_default`. The pre-rewrite table's empirically measured burst ceilings (fast/slow/delta, e.g. 395 = 120/100/25) are merged forward via `--legacy` because AMD does not publish them.
- `processor_db.find()` matches `/proc/cpuinfo`'s `model name` against the table. Normalization strips trademark glyphs and the `w/ Radeon ...` suffix and pads `+`, so `AMD RYZEN AI MAX+ 395 w/ Radeon 8060S` matches `AMD Ryzen™ AI Max+ 395`. Numeric tokens must match exactly - `Ryzen 9 3950X` must never resolve to the AI Max+ 395 APU.
- Tiered burst (`tdp.tiered_limits`): `stapm = watts`, `fast = min(watts + burst_delta, fast_max)`, `slow = min(watts * 1.25, slow_max)`. Parts with no measured ceilings collapse all three to `watts` rather than guessing headroom. `slow` may intentionally come out **below** `stapm` - the 395 bursts to 120W but sustains 100W, and flooring slow to stapm would promise sustained watts the part cannot hold. `--apu-slow-limit` is passed as `fast` because PPT LIMIT APU gates the whole package including the iGPU.
- `--apu-skin-temp` aborts the *entire* ryzenadj run on families without a skin sensor (`rc=255`, `set_apu_skin_temp_limit is not supported on this family`), discarding every other limit in the same invocation. `is_strix_halo()` must match the product family (`AI MAX`, `GORGON HALO`), not just the literal `Strix Halo` codename - `/proc/cpuinfo` reports the marketing name, so codename-only matching silently reintroduces the 255. `set_tdp_native()` also retries once without the flag when ryzenadj reports `skin_temp`, so new silicon does not regress before detection is updated.
- A clamped GPU on a power-limited APU looks like a broken DPM governor. `power_dpm_force_performance_level=auto` with `gpu_busy_percent=100` and `pp_dpm_sclk` stuck at level 0 means the package is over budget, not that DPM is stuck. Setting `high` does not help; raising `STAPM/PPT` does.

---

## Quick Reference

**Build:**
```bash
./build.sh              # Full build (RyzenAdj + frontend)
pnpm build              # Frontend only
pnpm watch              # Watch mode
```

**Version:**
```bash
cat VERSION             # Current version (single source of truth)
./update-version.sh     # Sync VERSION -> package.json + plugin.json
```

**Syntax Check:**
```bash
python3 -m py_compile main.py
python3 -m py_compile py_modules/*.py
```

**Deploy:**
```bash
./install.sh            # One-line install on device
```

**Debug:**
```bash
sudo journalctl -u plugin_loader -f                          # All logs
sudo journalctl -u plugin_loader | grep PowerDeck            # Plugin logs
sudo journalctl -u plugin_loader | grep ERROR                # Errors only
POWERDECK_DEBUG=true POWERDECK_DISK_LOGGING=true             # Enable verbose logging
```

**Hardware Verification:**
```bash
./RyzenAdj/build/ryzenadj -i                                 # Read SMU TDP
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor    # CPU governor
cat /sys/class/drm/card0/device/pp_dpm_sclk                  # GPU clocks
```

---

*For project methodology and workflow, see .clio/instructions.md*
