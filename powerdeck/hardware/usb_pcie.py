"""USB autosuspend, PCIe ASPM, PCI runtime PM, and WiFi power save.

Each control toggles a kernel sysfs/file. Toggles that reverse to
"OS default" simply write the inactive value.
"""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from typing import Dict, List, Optional

from .._env import clean_env
from ._sysfs import file_exists, read_sysfs, write_sysfs


USB_POWER_GLOB = "/sys/bus/usb/devices/*/power/control"
PCI_POWER_GLOB = "/sys/bus/pci/devices/*/power/control"
PCIE_ASPM_POLICY = "/sys/module/pcie_aspm/parameters/policy"
AUTOSUSPEND_DELAY = "/sys/bus/usb/devices/*/power/autosuspend_delay_ms"
AUTOSUSPEND_DELAY_DEFAULT = 30000  # 30 seconds - balances resume latency vs power

# Per-interface power save is a cfg80211 setting, not a module parameter. The
# iwlmvm/iwlwifi module params are 0444 - present on every Intel box but
# unwritable even as root - so existence said the control worked while every
# write failed. iw reaches the same setting on Intel and non-Intel chipsets
# alike (the ROG Ally's mt7921 exposes no sysfs knob at all and is fully
# controllable this way).
IW_BIN = "/usr/bin/iw"

def _iw_binary() -> Optional[str]:
    """Locate iw, preferring the conventional path.

    The plugin's PATH is inherited from the loader, so an absolute path is the
    reliable first choice. Fall back to a lookup for distros that install it
    elsewhere rather than losing a working control. A miss is not cached: the
    check is cheap, and caching it would make a transient failure permanent.
    """
    if os.path.exists(IW_BIN):
        return IW_BIN
    return shutil.which("iw")

# Whether any interface accepts per-interface power save. Cached because
# get_state() polls capabilities and the probe shells out.
_wifi_cached: Optional[bool] = None


def usb_available() -> bool:
    return any(glob.glob(USB_POWER_GLOB))


def pci_available() -> bool:
    return any(glob.glob(PCI_POWER_GLOB))


def wifi_available() -> bool:
    """True when a wireless interface accepts per-interface power save.

    The module parameters under /sys/module/iwl*/parameters/power_save are
    0444: they exist on every Intel box and reject every write, so testing
    for their presence reported a control that could never be applied. The
    authoritative test is whether `iw dev <iface> get power_save` succeeds.

    Only a positive result is cached. The plugin starts a couple of seconds
    into boot, when the wireless interface may not exist yet, and latching a
    negative would hide the control permanently.
    """
    global _wifi_cached
    if _wifi_cached:
        return True
    _wifi_cached = _probe_wifi_available()
    return _wifi_cached


def _probe_wifi_available() -> bool:
    for iface in _wifi_interfaces():
        state = _iw_power_save(iface)
        if state is not None:
            return True
    return False


def _wifi_interfaces() -> List[str]:
    """Wireless interface names, excluding loopback and virtual interfaces."""
    names = []
    for path in sorted(glob.glob("/sys/class/net/*/wireless")):
        name = os.path.basename(os.path.dirname(path))
        if name.startswith(("lo", "vir", "docker", "br-")):
            continue
        names.append(name)
    return names


def _iw(args: List[str], timeout: float = 5.0):
    """Run iw, returning the CompletedProcess or None if it could not run."""
    binary = _iw_binary()
    if not binary:
        return None
    try:
        return subprocess.run(
            [binary] + args, capture_output=True, text=True,
            timeout=timeout, env=clean_env(),
        )
    except Exception:
        return None


def _iw_power_save(iface: str) -> Optional[bool]:
    result = _iw(["dev", iface, "get", "power_save"])
    if result is None or result.returncode != 0:
        return None
    out = (result.stdout or "").lower()
    if "power save: on" in out:
        return True
    if "power save: off" in out:
        return False
    return None


def pcie_aspm_available() -> bool:
    return file_exists(PCIE_ASPM_POLICY)


# ── USB autosuspend ────────────────────────────────────────────────────


def get_usb_autosuspend_status() -> Dict[str, bool]:
    out: Dict[str, bool] = {}
    for path in glob.glob(USB_POWER_GLOB):
        device = os.path.basename(os.path.dirname(os.path.dirname(path)))
        out[device] = read_sysfs(path) == "auto"
    return out


def set_usb_autosuspend(enable: bool) -> bool:
    success = False
    for control_path in sorted(glob.glob(USB_POWER_GLOB)):
        value = "auto" if enable else "on"
        if write_sysfs(control_path, value):
            success = True
    if enable:
        for delay_path in sorted(glob.glob(AUTOSUSPEND_DELAY)):
            write_sysfs(delay_path, str(AUTOSUSPEND_DELAY_DEFAULT))
    return success


# ── PCIe ASPM ──────────────────────────────────────────────────────────


def get_pcie_aspm_policy() -> Optional[str]:
    if not file_exists(PCIE_ASPM_POLICY):
        return None
    return read_sysfs(PCIE_ASPM_POLICY, "default")


def set_pcie_aspm_policy(policy: str) -> bool:
    if not file_exists(PCIE_ASPM_POLICY):
        return False
    return write_sysfs(PCIE_ASPM_POLICY, policy)


# ── PCI runtime PM ────────────────────────────────────────────────────


def get_pci_runtime_pm_status() -> Dict[str, bool]:
    out: Dict[str, bool] = {}
    for path in glob.glob(PCI_POWER_GLOB):
        device = os.path.basename(os.path.dirname(os.path.dirname(path)))
        out[device] = read_sysfs(path) == "auto"
    return out


def set_pci_runtime_pm(enable: bool) -> bool:
    value = "auto" if enable else "on"
    success = False
    for path in sorted(glob.glob(PCI_POWER_GLOB)):
        if write_sysfs(path, value):
            success = True
    return success


# ── WiFi power save ────────────────────────────────────────────────────


def get_wifi_power_save() -> Optional[bool]:
    """Read per-interface power save. True if any interface has it enabled."""
    ifaces = _wifi_interfaces()
    if not ifaces:
        return None
    seen = [state for state in (_iw_power_save(i) for i in ifaces) if state is not None]
    if not seen:
        return None
    return any(seen)


def set_wifi_power_save(enable: bool) -> bool:
    """Enable or disable power save on every wireless interface.

    Uses iw rather than the iwlwifi module parameter: the parameter is 0444
    and cannot be written even as root, and it only covers Intel chipsets.
    """
    value = "on" if enable else "off"
    success = False
    for iface in _wifi_interfaces():
        result = _iw(["dev", iface, "set", "power_save", value])
        if result is not None and result.returncode == 0:
            success = True
    return success
