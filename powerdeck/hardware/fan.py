"""Fan profile control.

Known backends:
  - SteamFork custom-fan driver (steamfork_fan) — hwmon pwm1_enable
  - ASUS WMI (asus) — hwmon pwm1_enable, two states: 0 full speed, 2 auto
  - ASUS custom-fan curve (asus_custom_fan_curve) — hwmon pwm1_enable,
    1 enables the curve, 2 hands the fan back to the firmware
  - JELOS / AYANEO oxp-platform fan (oxp_ec) — hwmon pwm1_enable,
    managed by the jelos-fancontrol daemon which reads
    cooling.profile via jelos-get-setting / jelos-set-setting.
  - EmdAcpi / Emdoor laptops (emdoor_fan) — hwmon fan_mode, a custom
    attribute with only two states. No pwm files exist.

The "profile" string maps to a thermal-policy toggle / curve:
  auto       - kernel auto, no manual override
  quiet      - minimum noise, lower duty limits
  moderate   - default balanced
  aggressive - high duty limits, fast response
"""

from __future__ import annotations

import glob
import os
import subprocess
from typing import List, Optional

from .._env import clean_env
from ._sysfs import file_exists, read_sysfs, read_sysfs_int, write_sysfs


def _log(message: str) -> None:
    """Report a problem through the Decky logger when running inside it."""
    try:
        import decky_plugin
        decky_plugin.logger.warning(message)
    except Exception:
        pass


PROFILES = ["auto", "quiet", "moderate", "aggressive"]
PROFILE_TO_INDEX = {"quiet": 1, "moderate": 2, "aggressive": 3, "auto": 0}

# Hwmon driver names that expose a pwm1/pwm1_enable pair usable for
# fan-profile control.
FAN_HWMONS = ("steamfork_fan", "asus_custom_fan_curve", "oxp_ec")

# EmdAcpi (Nimo Axis and the rest of the Emdoor EmdAcpi family) registers
# hwmon `emdoor_fan` with a custom `fan_mode` attribute instead of
# pwm1_enable. The EC implements exactly two states:
#   1 = AUTO (firmware curve)   2 = MAX (fans at full speed)
# There is no way to bias the curve, so quiet and moderate both mean "run
# the firmware curve" and only aggressive reaches distinct hardware.
EMDOOR_HWMON = "emdoor_fan"
EMDOOR_MODE_AUTO = 1
EMDOOR_MODE_MAX = 2

# ASUS WMI registers two hwmons on ROG handhelds and they take different
# values for the same attribute name.
#
# `asus` (pwm1_enable_store in drivers/platform/x86/asus-wmi.c) accepts the
# standard hwmon codes for its SPEC83 fan type: 0 = full speed, 2 = automatic.
# Anything else returns -EINVAL. Toggling it also clears the custom curve, so
# one write settles both attributes.
#
# `asus_custom_fan_curve` (fan_curve_enable_store) is not the same interface:
# 1 enables the stored curve, 2 hands the fan to the firmware, 3 resets the
# curve to factory and hands it over. It rejects 0. PowerDeck keeps no curve
# of its own, so only the "firmware" end of that range is reachable.
#
# Neither backend can bias a curve, so quiet and moderate have no distinct
# hardware state and only auto and aggressive reach separate settings.
ASUS_HWMON = "asus"
ASUS_CURVE_HWMON = "asus_custom_fan_curve"
ASUS_PWM_FULLSPEED = "0"
ASUS_PWM_AUTO = "2"
ASUS_CURVE_FIRMWARE = "2"
ASUS_PROFILES = ["auto", "aggressive"]


def _emdoor_base() -> Optional[str]:
    for p in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        if read_sysfs(p) == EMDOOR_HWMON:
            return os.path.dirname(p)
    return None


def available_profiles() -> List[str]:
    """Return the profiles the detected backend can actually act on."""
    # Checked before the generic branch: an ASUS box matches FAN_HWMONS
    # through asus_custom_fan_curve but reaches far fewer states than the
    # four-profile list implies.
    if _curve_hwmon(ASUS_HWMON):
        return ASUS_PROFILES
    if _curve_hwmon(ASUS_CURVE_HWMON):
        return ["auto"]
    if any(read_sysfs(p) in FAN_HWMONS for p in glob.glob("/sys/class/hwmon/hwmon*/name")):
        return PROFILES
    if _emdoor_base():
        return ["auto", "aggressive"]
    return PROFILES


def _curve_hwmon(name: str) -> Optional[str]:
    for p in sorted(glob.glob("/sys/class/hwmon/hwmon*/name")):
        if read_sysfs(p) == name:
            return os.path.dirname(p)
    return None


def _find_curve_paths(name: str) -> List[str]:
    base = _curve_hwmon(name)
    if not base:
        return []
    return [os.path.join(base, attr) for attr in ("pwm1_min", "pwm1_max", "pwm1_enable")]


def _has_jelos_fan() -> bool:
    """True when the JELOS fancontrol tooling and oxp_ec hwmon are both present."""
    if not _curve_hwmon("oxp_ec"):
        return False
    # The jelos-fancontrol / jelos-set-setting binaries are the
    # userspace entry point for profile management on JELOS.
    return os.path.exists("/usr/bin/jelos-fancontrol")


def _reload_jelos_fancontrol() -> None:
    """Ask the jelos-fancontrol daemon to reload cooling.profile.

    The daemon re-reads cooling.profile when it is signalled with SIGHUP
    and keeps running, so signalling it applies the new curve without
    restarting the unit.  A signal aimed at a stopped unit does nothing,
    so the daemon is started when it is not running - it reads the
    profile at startup.
    """
    try:
        subprocess.run(
            ["systemctl", "kill", "-s", "SIGHUP", "jelos-fancontrol"],
            capture_output=True, text=True, timeout=5, env=clean_env(),
        )
    except Exception:
        # If systemctl isn't available, signal the daemon directly.
        try:
            subprocess.run(["pkill", "-HUP", "-f", "devicequirks/.*/bin/fancontrol"],
                           capture_output=True, text=True, timeout=5, env=clean_env())
        except Exception:
            pass

    try:
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "jelos-fancontrol"],
            capture_output=True, text=True, timeout=5, env=clean_env(),
        ).returncode == 0
    except Exception:
        active = False

    if not active:
        try:
            subprocess.run(["systemctl", "start", "jelos-fancontrol"],
                           capture_output=True, text=True, timeout=10, env=clean_env())
        except Exception:
            pass


def _set_jelos_profile(profile: str) -> bool:
    """Set a cooling profile on JELOS via jelos-set-setting + service pulse.

    The jelos-fancontrol daemon reads cooling.profile at startup and
    re-reads it when it receives SIGHUP, so we update the setting and
    then signal the running service so it picks up the new curve
    immediately.
    """
    if not _has_jelos_fan():
        # Fall back to raw pwm1_enable toggle on the oxp_ec hwmon.
        # 2 hands the fan to the EC curve, 1 takes manual control.
        oxp = _curve_hwmon("oxp_ec")
        if not oxp:
            return False
        enable_path = os.path.join(oxp, "pwm1_enable")
        if profile == "auto":
            return write_sysfs(enable_path, "2")
        return write_sysfs(enable_path, "1")

    try:
        result = subprocess.run(
            ["jelos-set-setting", "cooling.profile", profile],
            capture_output=True, text=True, timeout=5, env=clean_env(),
        )
    except Exception as exc:
        _log(f"cooling profile write failed: {exc}")
        return False

    if result.returncode != 0:
        # The helper could not run, or it refused the write.  Report it
        # instead of pretending it worked: the fan would otherwise keep
        # running the previous profile with no indication that the
        # change was never applied.
        _log(
            "jelos-set-setting cooling.profile %s failed (rc=%s): %s"
            % (profile, result.returncode, (result.stderr or "").strip())
        )
        return False

    # Reload the profile in the daemon so it reapplies the corresponding
    # PWM curve.
    _reload_jelos_fancontrol()

    return True


def _get_jelos_profile() -> str:
    """Read the current JELOS cooling profile via jelos-get-setting."""
    try:
        result = subprocess.run(
            ["jelos-get-setting", "cooling.profile"],
            capture_output=True, text=True, timeout=5, env=clean_env(),
        )
        if result.returncode == 0 and result.stdout.strip():
            profile = result.stdout.strip()
            if profile in PROFILES:
                return profile
        _log(
            "jelos-get-setting cooling.profile failed (rc=%s): %s"
            % (result.returncode, (result.stderr or "").strip())
        )
    except Exception as exc:
        _log(f"cooling profile read failed: {exc}")
    return "moderate"


def set_profile(profile: str) -> bool:
    if profile not in PROFILE_TO_INDEX:
        return False

    # JELOS path: delegate to the jelos-fancontrol daemon which manages
    # PWM curves based on the cooling.profile setting.
    if _has_jelos_fan():
        return _set_jelos_profile(profile)

    steamfork = _curve_hwmon("steamfork_fan")
    if steamfork:
        enable_path = os.path.join(steamfork, "pwm1_enable")
        if profile == "auto":
            return write_sysfs(enable_path, "2")
        return write_sysfs(enable_path, "1")

    # oxp_ec / AYANEO handhelds (non-JELOS SteamFork): pwm1_enable
    # 2 = the EC curve, 1 = manual (daemon on).  Writing 0 only stops the
    # driver from updating the PWM register - the fan then sits at the
    # last value that was written, with no thermal feedback.
    oxp = _curve_hwmon("oxp_ec")
    if oxp:
        enable_path = os.path.join(oxp, "pwm1_enable")
        if profile == "auto":
            return write_sysfs(enable_path, "2")
        return write_sysfs(enable_path, "1")

    # ASUS WMI. The plain `asus` hwmon is the interface that reaches two
    # distinct states: 0 runs the fan at full speed, 2 returns it to the
    # firmware. Writing it also clears any custom curve, so the curve
    # attribute needs no second write.
    #
    # The curve attribute is a different contract and the previous code had it
    # backwards: it sent 1 for auto, which *enables* the stored curve, and 0
    # for everything else, which the driver rejects with EINVAL. Only "auto"
    # ever appeared to work, and it worked by doing the opposite thing.
    asus = _curve_hwmon(ASUS_HWMON)
    if asus:
        value = ASUS_PWM_FULLSPEED if profile == "aggressive" else ASUS_PWM_AUTO
        return write_sysfs(os.path.join(asus, "pwm1_enable"), value)

    # ASUS hardware exposing only the curve attribute can hand the fan to the
    # firmware but has no way to reach full speed, so anything beyond auto is
    # refused rather than quietly landing somewhere else.
    asus_curve = _curve_hwmon(ASUS_CURVE_HWMON)
    if asus_curve:
        if profile != "auto":
            return False
        return write_sysfs(
            os.path.join(asus_curve, "pwm1_enable"), ASUS_CURVE_FIRMWARE
        )

    # emdoor_fan (Nimo Axis / Emdoor EmdAcpi): the EC only implements
    # AUTO and MAX. quiet and moderate have no distinct hardware state, so
    # they select the firmware curve rather than failing outright — a
    # profile saved on another device still applies its intent here.
    emdoor = _emdoor_base()
    if emdoor:
        mode = EMDOOR_MODE_MAX if profile == "aggressive" else EMDOOR_MODE_AUTO
        return write_sysfs(os.path.join(emdoor, "fan_mode"), str(mode))

    return False


def get_profile() -> str:
    # JELOS: read the actual cooling profile from jelos-get-setting
    if _has_jelos_fan():
        return _get_jelos_profile()

    # ASUS: the plain hwmon caches the mode the driver was last given, so it
    # can be read back. 0 is full speed; the driver reports 2 for firmware
    # control.
    asus = _curve_hwmon(ASUS_HWMON)
    if asus:
        if read_sysfs(os.path.join(asus, "pwm1_enable")) == ASUS_PWM_FULLSPEED:
            return "aggressive"
        return "auto"

    for name, no_override_value in (("steamfork_fan", "2"),):
        base = _curve_hwmon(name)
        if not base:
            continue
        raw = read_sysfs(os.path.join(base, "pwm1_enable"))
        if raw == no_override_value:
            return "auto"
        return "moderate"

    # oxp_ec (non-JELOS SteamFork / AYANEO): pwm1_enable 2 = the EC
    # curve, 1 = manual control.  0 only stops the driver from writing
    # the PWM register and leaves the fan latched at its last duty, so
    # it is never a valid reading of "auto".
    oxp = _curve_hwmon("oxp_ec")
    if oxp:
        raw = read_sysfs(os.path.join(oxp, "pwm1_enable"))
        if raw == "2":
            return "auto"
        return "moderate"

    emdoor = _emdoor_base()
    if emdoor:
        if read_sysfs_int(os.path.join(emdoor, "fan_mode"), EMDOOR_MODE_AUTO) == EMDOOR_MODE_MAX:
            return "aggressive"
        return "auto"

    return "auto"


def is_available() -> bool:
    if any(
        read_sysfs(p) in FAN_HWMONS
        for p in glob.glob("/sys/class/hwmon/hwmon*/name")
    ):
        return True
    # Hardware exposing only the plain asus hwmon still has a writable
    # two-state fan control, so it must not be reported as having none.
    if _curve_hwmon(ASUS_HWMON):
        return True
    return bool(_emdoor_base())
