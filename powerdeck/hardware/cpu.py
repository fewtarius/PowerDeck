"""CPU control: governor, EPP, CPU boost, SMT, online cores.

All writers fan out to /sys/devices/system/cpu/cpu*/cpufreq/scaling_*.
On amd-pstate-epp active mode, EPP writes are only honored when the
governor exposes the full EPP hint set (powersave/schedutil/etc.).
Writing EPP=power while governor=performance silently coerces to
performance, wasting power; we route through a governor swap in that
case (see set_epp).
"""

from __future__ import annotations

import glob
import os
import threading
from typing import List, Optional

from ._sysfs import read_sysfs, write_sysfs


CPU_ROOT = "/sys/devices/system/cpu"

# Module-level lock so the background game-monitor thread and the async
# callable handlers never race on a multi-step sysfs transaction (e.g.
# governor swap + freq cap in set_boost).  RLock (reentrant) because
# set_epp calls set_governor while already holding the lock.
_sysfs_lock = threading.RLock()


def _cpu_paths(pattern: str) -> list[str]:
    return sorted(glob.glob(os.path.join(CPU_ROOT, pattern)))


def available_governors() -> List[str]:
    governors: set = set()
    for path in _cpu_paths("cpu*/cpufreq/scaling_available_governors"):
        for gov in read_sysfs(path, "").split():
            governors.add(gov)
    return sorted(governors)


def get_governor() -> Optional[str]:
    return read_sysfs(os.path.join(CPU_ROOT, "cpu0/cpufreq/scaling_governor")) or None


def set_governor(governor: str) -> bool:
    available = available_governors()
    if not available:
        return False
    if governor not in available:
        # Requested governor not available on this driver. Auto-fallback
        # to the best non-performance governor (performance restricts
        # EPP to 'performance'-only on amd-pstate-epp).  If only
        # 'performance' exists, use it as-is.
        fallback = next((g for g in available if g != "performance"), available[0])
        governor = fallback
    with _sysfs_lock:
        success = False
        for path in _cpu_paths("cpu*/cpufreq/scaling_governor"):
            if write_sysfs(path, governor):
                success = True
        return success


def _best_epp_governor() -> Optional[str]:
    """Pick a governor that exposes the full EPP hint set.

    On amd-pstate-epp active mode (Zen 4+, kernel 6.18+), only
    'performance' and 'powersave' may be exposed — 'performance'
    silently restricts EPP to performance-only, so we prefer
    'powersave'.  On classic cpufreq/sysfs, 'schedutil' is preferred
    for its low-latency response.
    """
    available = available_governors()
    for preferred in ("schedutil", "powersave", "ondemand", "conservative"):
        if preferred in available:
            return preferred
    return next((g for g in available if g != "performance"), None)


def get_epp() -> Optional[str]:
    path = os.path.join(CPU_ROOT, "cpu0/cpufreq/energy_performance_preference")
    if not os.path.exists(path):
        return None
    return read_sysfs(path) or None


def available_epp() -> List[str]:
    path = os.path.join(CPU_ROOT, "cpu0/cpufreq/energy_performance_available_preferences")
    if not os.path.exists(path):
        return []
    return [e for e in read_sysfs(path, "").split() if e]


def set_epp(epp: str, governor: Optional[str] = None) -> bool:
    """Set EPP on all CPUs. If a swap is needed (governor=performance,
    EPP!=performance), switch to the supplied governor first and
    restore after the EPP write.  If no governor is given (or the
    given one is not available), auto-select the best available
    governor that exposes the full EPP hint set.
    """
    with _sysfs_lock:
        cur_gov = get_governor()
        needs_swap = cur_gov == "performance" and epp != "performance"
        restore_governor: Optional[str] = None
        if needs_swap and governor:
            restore_governor = "performance" if governor == "performance" else None
            if governor not in available_governors():
                # Requested governor not available (e.g. "schedutil" on
                # amd-pstate-epp active where only powersave/perf exist).
                # Fall back to the best available non-performance governor.
                swap_gov = _best_epp_governor()
                if swap_gov:
                    set_governor(swap_gov)
            else:
                set_governor(governor)
        elif needs_swap:
            swap_gov = _best_epp_governor()
            if swap_gov:
                set_governor(swap_gov)

        success = False
        pattern = os.path.join(CPU_ROOT, "cpu*/cpufreq/energy_performance_preference")
        for path in sorted(glob.glob(pattern)):
            if write_sysfs(path, epp):
                success = True

        if restore_governor:
            set_governor(restore_governor)
    return success


def get_boost() -> Optional[bool]:
    path = "/sys/devices/system/cpu/cpufreq/boost"
    if not os.path.exists(path):
        return None
    raw = read_sysfs(path)
    if raw in ("1", "on"):
        return True
    if raw in ("0", "off"):
        return False
    try:
        return bool(int(raw))
    except ValueError:
        return None


def _get_scaling_max_freq_khz() -> Optional[int]:
    """Read scaling_max_freq from cpu0."""
    raw = read_sysfs(os.path.join(CPU_ROOT, "cpu0/cpufreq/scaling_max_freq"))
    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


def _get_cpuinfo_max_freq_khz() -> Optional[int]:
    """Read the hardware-reported max frequency from cpu0."""
    raw = read_sysfs(os.path.join(CPU_ROOT, "cpu0/cpufreq/cpuinfo_max_freq"))
    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


def _amd_pstate_lowest_nonlinear_freq_khz() -> Optional[int]:
    """Read amd_pstate_lowest_nonlinear_freq from cpu0.

    This is the most efficient operating point the hardware reports
    (e.g. ~1.1 GHz on Phoenix/Zen 4). Capping scaling_max_freq here
    when boost is disabled prevents the CPU from idling at high
    frequencies under load.
    """
    path = os.path.join(CPU_ROOT, "cpu0/cpufreq/amd_pstate_lowest_nonlinear_freq")
    raw = read_sysfs(path, "")
    try:
        val = int(raw)
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _set_scaling_max_freq(max_freq_khz: int) -> bool:
    """Write scaling_max_freq for all online CPUs that expose it."""
    success = False
    for path in _cpu_paths("cpu*/cpufreq/scaling_max_freq"):
        if write_sysfs(path, str(max_freq_khz)):
            success = True
    return success


def set_boost(enabled: bool) -> bool:
    """Set CPU boost enabled/disabled.

    When disabling boost on amd-pstate (passive or guided mode), also
    cap ``scaling_max_freq`` to ``amd_pstate_lowest_nonlinear_freq`` if
    the kernel exposes it (most efficient point, ~1.1 GHz on Zen 4).
    Without this cap the CPU can still clock up to the full boost max
    (e.g. 3.3 GHz on a 7840U) even with boost=0, because ``boost=0``
    only prevents exceeding ``scaling_max_freq`` — it does not lower
    the cap. This is the single biggest source of idle / light-load
    power waste on modern AMD handhelds.

    When re-enabling boost, restore ``scaling_max_freq`` back to
    ``cpuinfo_max_freq`` (the hardware boost ceiling).
    """
    with _sysfs_lock:
        path = "/sys/devices/system/cpu/cpufreq/boost"
        if not os.path.exists(path):
            # No global boost sysfs — nothing to do.
            return False

        write_sysfs(path, "1" if enabled else "0")

        if not enabled:
            # Cap frequency to the most efficient operating point.
            cap = _amd_pstate_lowest_nonlinear_freq_khz()
            if cap is not None:
                _set_scaling_max_freq(cap)
            return True
        else:
            # Restore the full hardware max.
            hw_max = _get_cpuinfo_max_freq_khz()
            if hw_max is not None:
                _set_scaling_max_freq(hw_max)
            return True


def get_smt() -> Optional[bool]:
    path = os.path.join(CPU_ROOT, "smt/control")
    if not os.path.exists(path):
        return None
    raw = read_sysfs(path)
    if raw in ("on", "onplus"):
        return True
    if raw == "off":
        return False
    return None


def set_smt(enabled: bool) -> bool:
    path = os.path.join(CPU_ROOT, "smt/control")
    if not os.path.exists(path):
        return False
    return write_sysfs(path, "on" if enabled else "off")


def _hotpluggable_paths() -> List[str]:
    """cpuN/online files, in CPU order.

    cpu0 never has an ``online`` file - it cannot be taken offline - so
    this list is one shorter than the logical CPU count.
    """
    return sorted(
        glob.glob(os.path.join(CPU_ROOT, "cpu[0-9]*/online")),
        key=lambda p: int(p.split("/cpu")[-1].split("/")[0]),
    )


def get_online_cores() -> int:
    """Logical CPUs currently online.

    cpu0 has no ``online`` file and is always up, so counting only the
    readable files under-reports by one. That made the core slider lie:
    asking for 4 cores brought cpu1-4 online *plus* cpu0, giving 5, while
    the readback agreed with the request and hid the discrepancy.
    """
    paths = _hotpluggable_paths()
    if not paths:
        return max(1, len(glob.glob(os.path.join(CPU_ROOT, "cpu[0-9]*"))))
    count = 1  # cpu0
    for path in paths:
        try:
            if int(read_sysfs(path, "0")):
                count += 1
        except ValueError:
            count += 1
    return count


def set_online_cores(n: int) -> bool:
    """Bring n logical CPUs online (the rest offline). 1 <= n <= available.

    cpu0 is always online and has no knob, so only n-1 of the
    hotpluggable CPUs are brought up.
    """
    paths = _hotpluggable_paths()
    if not paths:
        return False
    total = len(paths) + 1
    n = max(1, min(n, total))
    keep_hot = n - 1
    success = False
    for idx, path in enumerate(paths):
        target = "1" if idx < keep_hot else "0"
        if write_sysfs(path, target):
            success = True
    return success
