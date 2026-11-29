"""Regression tests for the PowerDeck backend.

These cover the correctness defects documented in
``scratch/audit-findings-2026-10-15.md`` (D1, D2, D3) plus the apply
routing logic that D3 depends on. Hardware writers are monkey-patched
so the tests are deterministic and require no sysfs / ryzenadj.

Run with::

    python3 -m unittest tests.test_plugin -v

The ``tests/conftest.py`` module installs a fake ``decky_plugin`` and a
tmp settings dir before import; no test should touch real hardware.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import unittest
from unittest import mock

# conftest runs on import via the package; ensure it's loaded.
import tests.conftest  # noqa: F401

from powerdeck import capabilities
from powerdeck import plugin as plugin_module
from powerdeck.hardware import (
    cpu as cpu_mod,
    fan as fan_mod,
    gpu as gpu_mod,
    platform_profile as platform_profile_mod,
    pstate as pstate_mod,
    tdp as tdp_mod,
    usb_pcie as usb_pcie_mod,
)
from powerdeck.state import PowerProfile, default_profile


def _caps(active_method: str, native: bool, plat_profile: bool,
          vendor: str = "amd", driver: str = "amd-pstate-epp") -> capabilities.Capabilities:
    """Build a Capabilities object matching a specific power-control scenario."""
    c = capabilities.Capabilities()
    c.power_control.active_method = active_method
    c.power_control.native_tdp_available = native
    c.power_control.platform_profile_available = plat_profile
    c.gpu_vendor = vendor
    c.scaling_driver = driver
    return c


def _run(coro):
    """Await a coroutine in a fresh event loop (Py3.12 has no current loop)."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class TdpControlAvailabilityTests(unittest.TestCase):
    """D2: has_soft_control must be True only in the soft-fallback branch."""

    def setUp(self):
        tests.conftest  # ensure import side-effects ran
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)

    def _avail(self, **kw) -> dict:
        caps = _caps(**kw)
        self.p.capabilities = caps
        return self.p._tdp_control_availability(caps)

    def test_native_tdp_has_no_soft_control(self):
        a = self._avail(active_method="native_tdp", native=True, plat_profile=False)
        self.assertTrue(a["available"])
        self.assertEqual(a["method"], "native_tdp")
        self.assertFalse(a["has_soft_control"])

    def test_intel_rapl_has_no_soft_control(self):
        a = self._avail(active_method="none", native=False, plat_profile=False, vendor="intel")
        self.assertTrue(a["available"])
        self.assertEqual(a["method"], "intel_rapl")
        self.assertFalse(a["has_soft_control"])

    def test_platform_profile_has_no_soft_control(self):
        # ACPI platform_profile OWNS the watt slider -> no soft fallback.
        a = self._avail(active_method="platform_profile", native=False, plat_profile=True)
        self.assertTrue(a["available"])
        self.assertEqual(a["method"], "platform_profile")
        self.assertFalse(a["has_soft_control"])

    def test_soft_fallback_has_soft_control(self):
        # Secure Boot on, no ACPI, no native -> the ONLY TDP path is the
        # governor/EPP soft mapping. has_soft_control must be True here.
        a = self._avail(active_method="none", native=False, plat_profile=False)
        self.assertFalse(a["available"])
        self.assertEqual(a["method"], "soft")
        self.assertTrue(a["has_soft_control"], "soft-only device must advertise has_soft_control")

    def test_soft_fallback_on_amd_with_platform_profile_unavailable(self):
        a = self._avail(active_method="native_tdp", native=False, plat_profile=False, vendor="amd")
        self.assertTrue(a["has_soft_control"])


class ApplyTdpRoutingTests(unittest.TestCase):
    """D3: _apply_tdp must route a soft-only AMD device to _apply_tdp_soft."""

    def setUp(self):
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = capabilities.Capabilities()
        self.calls = {"set_tdp": [], "soft": [], "native": []}

        def fake_set_tdp(w, *, prefer_native=True, **kwargs):
            self.calls["set_tdp"].append((w, prefer_native))
            return False, "soft_fallback"
        self.p._apply_tdp_soft = lambda w: (self.calls["soft"].append(w), True)[1]
        original = tdp_mod.set_tdp
        self.addCleanup(setattr, tdp_mod, "set_tdp", original)
        tdp_mod.set_tdp = fake_set_tdp

    def test_native_device_calls_set_tdp_prefers_native(self):
        self.p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=False)
        self.p._apply_tdp(15)
        self.assertEqual(self.calls["set_tdp"], [(15, True)])
        self.assertEqual(self.calls["soft"], [])

    def test_soft_only_amd_calls_apply_tdp_soft(self):
        # Scenario B: Secure Boot, no ACPI, no native -> must NOT call the
        # failing set_tdp; must call _apply_tdp_soft instead.
        self.p.capabilities = _caps(active_method="none", native=False, plat_profile=False, vendor="amd")
        self.p._apply_tdp(15)
        self.assertEqual(self.calls["soft"], [15])
        self.assertEqual(self.calls["set_tdp"], [], "soft-only AMD must not call set_tdp")

    def test_intel_device_calls_set_tdp_prefers_sysfs(self):
        self.p.capabilities = _caps(active_method="none", native=False, plat_profile=False, vendor="intel")
        self.p._apply_tdp(20)
        self.assertEqual(self.calls["set_tdp"], [(20, False)])
        self.assertEqual(self.calls["soft"], [])

    def test_platform_profile_without_native_is_noop(self):
        # ACPI platform_profile owns the watt level. On devices where the
        # platform profile only drives EC power limits + fan (Emdoor N161L,
        # Strix Halo), CPU scaling stays under amd-pstate-epp and belongs to
        # the profile's governor/epp fields. Soft-mapping watts here rewrote
        # CPU state on every switch and fought those fields.
        self.p.capabilities = _caps(active_method="platform_profile", native=False, plat_profile=True)
        self.assertTrue(self.p._apply_tdp(15))
        self.assertEqual(self.calls["soft"], [])
        self.assertEqual(self.calls["set_tdp"], [])


class PStateCapsTests(unittest.TestCase):
    """P-State visibility gating that drove issues #1 and #2.

    Issue #1: the P-State mode selector was hidden by
    `!activePowerControl` in Content.tsx, which is True whenever a
    native_tdp / platform_profile method is active -- i.e. on the
    majority of AMD handhelds where mode switching is most useful
    (switch to active to enable EPP, switch to passive to hand
    control to the platform).

    Issue #2: in passive mode the cpufreq governor is the primary
    control surface, so the governor slider must remain visible.

    The frontend now reads `mode_switch_supported` (not the old
    `!activePowerControl` check) and the backend's _pstate_caps() sets
    it True for any amd-pstate device. These tests lock in that
    contract.
    """

    def setUp(self):
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = capabilities.Capabilities()

    def test_pstate_caps_returns_mode_switch_supported(self):
        with mock.patch.object(pstate_mod, "is_available", return_value=True), \
             mock.patch.object(pstate_mod, "get_mode", return_value="active"):
            caps = self.p._pstate_caps()
        self.assertIsNotNone(caps)
        self.assertTrue(caps["mode_switch_supported"],
                        "frontend gates <PstateSection> on this flag")

    def test_pstate_caps_none_when_not_available(self):
        with mock.patch.object(pstate_mod, "is_available", return_value=False):
            self.assertIsNone(self.p._pstate_caps())

    def test_epp_available_only_in_active_mode(self):
        for mode in ("active", "passive", "guided"):
            with mock.patch.object(pstate_mod, "is_available", return_value=True), \
                 mock.patch.object(pstate_mod, "get_mode", return_value=mode):
                caps = self.p._pstate_caps()
            self.assertEqual(caps["epp_available"], mode == "active",
                             f"epp_available must be True only in active mode (got {caps['epp_available']} for {mode})")

    def test_epp_preferences_empty_in_passive_mode(self):
        with mock.patch.object(pstate_mod, "is_available", return_value=True), \
             mock.patch.object(pstate_mod, "get_mode", return_value="passive"):
            caps = self.p._pstate_caps()
        self.assertEqual(caps["epp_preferences"], [],
                         "passive mode must clear epp_preferences (frontend hides EPP slider)")

    def test_epp_preferences_populated_in_active_mode(self):
        with mock.patch.object(pstate_mod, "is_available", return_value=True), \
             mock.patch.object(pstate_mod, "get_mode", return_value="active"), \
             mock.patch.object(cpu_mod, "available_epp", return_value=["power", "performance"]):
            caps = self.p._pstate_caps()
        self.assertEqual(caps["epp_preferences"], ["power", "performance"])
        self.assertTrue(caps["epp_available"])


class PStateModeMigrationTests(unittest.TestCase):
    """P-State mode handling for power-saving profiles.

    On amd-pstate, 'guided' mode makes the kernel ignore userspace
    governor/EPP writes, so a battery profile with pstateMode='guided'
    (powersave + epp='power') has zero effect — CPU idles at ~12W
    instead of ~4W.

    These tests verify the contract:
    1. New battery default profiles use pstateMode="active" so EPP and
       governor are honored (EPP files only exist in active mode on
       classic amd-pstate).
    2. New AC default profiles leave pstateMode=None (don't override
       kernel default — performance profiles don't need active mode).
    3. _apply_profile_full NEVER overrides a user-set pstateMode
       (respects active/passive/guided/explicit choices).
    4. _apply_profile_full does NOT write to amd_pstate/status when
       pstateMode is None (leaves kernel default untouched).
    """

    def test_default_battery_profile_sets_active_mode(self):
        from powerdeck.state import default_profile
        profile = default_profile(is_ac=False, default_tdp=15,
                                  gpu_min=400, gpu_max=1600)
        self.assertEqual(profile.pstateMode, "active",
                         "battery default must use active mode for EPP/governor to work")

    def test_default_ac_profile_does_not_force_active(self):
        from powerdeck.state import default_profile
        profile = default_profile(is_ac=True, default_tdp=15,
                                  gpu_min=400, gpu_max=1600)
        self.assertIsNone(profile.pstateMode,
                          "AC default should not override kernel pstate mode")

    def test_apply_profile_full_respects_explicit_passive_mode(self):
        """When a profile explicitly sets pstateMode='passive', that
        choice must be respected (not overwritten with 'active')."""
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = _caps(active_method="none", native=False, plat_profile=False, vendor="amd")
        self.p.capabilities.pstate.available = True
        self.p.capabilities.pstate.mode_switch_supported = True
        written = {}
        def fake_set_mode(mode):
            written["mode"] = mode
            return True
        self.p._applier = lambda key: {"pstateMode": fake_set_mode}.get(key, lambda _v: True)
        profile = PowerProfile()
        profile.pstateMode = "passive"
        with mock.patch.object(pstate_mod, "is_available", return_value=True):
            self.p._apply_profile_full(profile)
        self.assertEqual(written.get("mode"), "passive",
                         "explicit pstateMode must be respected, not overwritten")

    def test_apply_profile_full_does_not_override_none_mode(self):
        """When a profile has pstateMode=None (not set), _apply_profile_full
        must NOT write anything to amd_pstate/status — the kernel's current
        mode should be left untouched. Never override state the user hasn't
        explicitly chosen."""
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = _caps(active_method="none", native=False, plat_profile=False, vendor="amd")
        self.p.capabilities.pstate.available = True
        self.p.capabilities.pstate.mode_switch_supported = True
        written = {}
        def fake_set_mode(mode):
            written["mode"] = mode
            return True
        self.p._applier = lambda key: {"pstateMode": fake_set_mode}.get(key, lambda _v: True)
        profile = PowerProfile()
        profile.pstateMode = None  # not set in profile
        with mock.patch.object(pstate_mod, "is_available", return_value=True):
            self.p._apply_profile_full(profile)
        self.assertIsNone(written.get("mode"),
                         "must NOT write pstateMode when profile has pstateMode=None")


class PlatformProfileOrderingTests(unittest.TestCase):
    """The ACPI platform profile routes into firmware that rewrites the
    whole SMU power table (EmdAcpi EPWR/E004, ROG Ally amd_pmf). Applying
    it after ryzenadj discards the user's watt value inside one pass."""

    def _plugin(self, order):
        p = plugin_module.Plugin()
        p.__dict__.pop("capabilities", None)
        p.capabilities = _caps(active_method="native_tdp", native=True,
                               plat_profile=True, vendor="amd")
        p._applier = lambda key: (lambda value: (order.append(key), True)[1])
        return p

    def test_platform_profile_applied_before_tdp(self):
        order = []
        p = self._plugin(order)
        profile = PowerProfile()
        profile.platformProfile = "balanced"
        profile.tdp = 65
        p._apply_profile_full(profile)
        self.assertIn("platformProfile", order)
        self.assertIn("tdp", order)
        self.assertLess(order.index("platformProfile"), order.index("tdp"),
                        "platform profile must not overwrite the SMU limits "
                        "ryzenadj wrote")

    def test_tdp_applied_when_no_platform_profile(self):
        order = []
        p = self._plugin(order)
        profile = PowerProfile()
        profile.platformProfile = None
        profile.tdp = 45
        p._apply_profile_full(profile)
        self.assertEqual(order.count("platformProfile"), 0)
        self.assertIn("tdp", order)

    def test_apply_settings_reapplies_tdp_after_profile_change(self):
        """A standalone platformProfile write must restore the profile's own
        watts, otherwise the slider stops describing the hardware."""
        order = []
        p = self._plugin(order)
        profile = PowerProfile()
        profile.tdp = 65
        profile.platformProfile = "balanced"
        p.current_profile = profile
        p.current_profile_id = "default_ac"
        p.profile_store = mock.MagicMock()
        ok = asyncio.run(p.apply_settings({"platformProfile": "performance"}))
        self.assertTrue(ok)
        self.assertGreater(order.count("tdp"), 0,
                           "watts must be re-applied after the platform "
                           "profile rewrote the SMU table")
        self.assertLess(order.index("platformProfile"), order.index("tdp"))


class SmuParsingTests(unittest.TestCase):
    """get_tdp_native() is the read primitive the drift watchdog depends on.
    It was silently returning None for every invocation: the parser split the
    ryzenadj -i line on whitespace and took the token after the limit name,
    which in the pipe-table format is "|", so int() always raised."""

    TABLE = (
        "| SMU BIOS INTERFACE VERSION | 4.000 | N/A |\n"
        "| STAPM LIMIT         |   132.000 | stapm-limit        |\n"
        "| STAPM VALUE         |    72.514 |                    |\n"
        "| PPT LIMIT FAST      |   160.000 | fast-limit         |\n"
        "| PPT LIMIT SLOW      |   154.000 | slow-limit         |\n"
        "| PPT LIMIT APU       |   120.000 | apu-slow-limit     |\n"
    )
    LEGACY = "STAPM LIMIT: 132000\nPPT LIMIT FAST: 160000\n"

    def test_parses_pipe_table(self):
        info = tdp_mod.parse_smu_info(self.TABLE)
        self.assertEqual(info["STAPM LIMIT"], 132.0)
        self.assertEqual(info["PPT LIMIT FAST"], 160.0)

    def test_parses_legacy_milliwatt_format(self):
        info = tdp_mod.parse_smu_info(self.LEGACY)
        self.assertEqual(info["STAPM LIMIT"], 132.0)

    def test_ignores_unparseable_lines(self):
        self.assertEqual(tdp_mod.parse_smu_info("nothing here\n\n"), {})
        self.assertEqual(tdp_mod.parse_smu_info(""), {})

    def test_get_tdp_native_reads_stapm(self):
        with mock.patch.object(tdp_mod, "_find_ryzenadj", return_value="/bin/ryzenadj"), \
             mock.patch.object(tdp_mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, self.TABLE, "")
            self.assertEqual(tdp_mod.get_tdp_native(), 132)

    def test_get_tdp_native_none_on_failure(self):
        with mock.patch.object(tdp_mod, "_find_ryzenadj", return_value="/bin/ryzenadj"), \
             mock.patch.object(tdp_mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, "", "no /dev/mem")
            self.assertIsNone(tdp_mod.get_tdp_native())


class TdpDriftWatchdogTests(unittest.TestCase):
    """EmdAcpi firmware re-runs its power-limit routine on resume, on AC
    changes, on battery status changes, and on battery-percentage thresholds
    inside the routine itself. A watt value PowerDeck wrote is overwritten.
    The watchdog compares live STAPM against the profile and re-asserts."""

    def _plugin(self, watts, live):
        p = plugin_module.Plugin()
        p.__dict__.pop("capabilities", None)
        p.capabilities = _caps(active_method="native_tdp", native=True,
                               plat_profile=True, vendor="amd")
        p.current_profile = PowerProfile()
        p.current_profile.tdp = watts
        p._writes = []
        p._apply_field = lambda key, value: (p._writes.append((key, value)), True)[1]
        return p

    def _with_live(self, live):
        return mock.patch.object(tdp_mod, "get_tdp_native", return_value=live)

    def test_reasserts_when_firmware_moved_the_limit(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(90):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [("tdp", 65)])

    def test_writes_nothing_when_limit_matches(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(65):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [])

    def test_tolerance_allows_one_watt_quantisation(self):
        """SMU values are quantised; 1W off must not trigger a write."""
        p = self._plugin(watts=65, live=None)
        with self._with_live(66):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [])

    def test_two_watts_off_does_trigger(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(67):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [("tdp", 65)])

    def test_untouched_when_profile_has_no_tdp(self):
        """A profile with tdp=None means the firmware owns the limits."""
        p = self._plugin(watts=None, live=None)
        with self._with_live(132):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [])

    def test_silent_when_smu_unreadable(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(None):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [])

    def test_gives_up_instead_of_looping(self):
        """If the firmware keeps winning, stop writing."""
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        self.assertLessEqual(len(p._writes), plugin_module.Plugin.DRIFT_MAX_FAILED_ASSERTS)
        self.assertGreater(len(p._writes), 0)

    def test_give_up_warning_is_logged_once(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        with mock.patch.object(plugin_module.decky_plugin, "logger") as log:
            for _ in range(20):
                p._verify_tdp_limit()
        warnings = [c for c in log.warning.call_args_list
                    if "leaving it alone" in str(c)]
        self.assertEqual(len(warnings), 0,
                         "already-armed give-up must not re-warn every check")

    def test_new_tdp_value_rearms_enforcement(self):
        """After giving up, a different watt target must be tried again."""
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        self.assertTrue(p._tdp_give_up_logged)
        before = len(p._writes)
        p.current_profile.tdp = 45
        with self._with_live(132):
            p._verify_tdp_limit()
        self.assertGreater(len(p._writes), before)
        self.assertFalse(p._tdp_give_up_logged)

    def test_matching_limit_clears_the_latch(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        with self._with_live(65):
            p._verify_tdp_limit()
        self.assertFalse(p._tdp_give_up_logged)
        self.assertEqual(p._tdp_disagree_count, 0)

    def test_apply_settings_rearms_for_the_same_value(self):
        """The log tells the user a new TDP re-enables enforcement. Moving
        the slider back to the same number must actually do that."""
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        self.assertTrue(p._tdp_give_up_logged)
        stuck = len(p._writes)

        p.profile_store = mock.MagicMock()
        p.current_profile_id = "default_ac"
        with mock.patch.object(plugin_module.platform_profile_mod, "set_profile",
                               return_value=True):
            _run(p.apply_settings({"tdp": 65}))
        self.assertFalse(p._tdp_give_up_logged)
        with self._with_live(132):
            p._verify_tdp_limit()
        self.assertGreater(len(p._writes), stuck)

    def test_profile_switch_rearms(self):
        p = self._plugin(watts=65, live=None)
        with self._with_live(132):
            for _ in range(20):
                p._verify_tdp_limit()
        self.assertTrue(p._tdp_give_up_logged)
        p._arm_tdp_watchdog()
        self.assertFalse(p._tdp_give_up_logged)
        self.assertIsNone(p._tdp_last_assert)

    def test_skipped_without_native_tdp(self):
        p = self._plugin(watts=65, live=None)
        p.capabilities.power_control.native_tdp_available = False
        with self._with_live(90):
            p._verify_tdp_limit()
        self.assertEqual(p._writes, [])


class ResumeDetectionTests(unittest.TestCase):
    """A suspend shows up as wall-clock advancing further than monotonic."""

    def _gap(self, dw, dm):
        return plugin_module.Plugin()._sleep_gap(1000.0, 500.0,
                                                 1000.0 + dw, 500.0 + dm)

    def test_detects_suspend(self):
        # 300s of wall time passed while monotonic advanced only 5s
        self.assertIsNotNone(self._gap(300, 5))

    def test_normal_poll_is_not_a_suspend(self):
        self.assertIsNone(self._gap(5, 5))

    def test_backward_clock_correction_is_not_a_suspend(self):
        self.assertIsNone(self._gap(-30, 5))

    def test_small_drift_is_not_a_suspend(self):
        self.assertIsNone(self._gap(10, 5))


class ApplySettingsTests(unittest.TestCase):
    """D1: apply_settings must (a) return False when a write fails, and
    (b) NOT persist the rejected value to disk."""

    def setUp(self):
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = capabilities.Capabilities()
        self.p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=False)
        self.p.current_profile = PowerProfile()
        self.p.current_profile.tdp = 15
        self.p.profile_store.save(self.p.current_profile_id, self.p.current_profile)
        # Make the tdp writer fail; nothing else should be touched.
        self.p._apply_tdp = lambda w: False

    def test_failed_write_returns_false(self):
        ok = _run(self.p.apply_settings({"tdp": 99}))
        self.assertFalse(ok, "apply_settings must return False when the hardware write failed")

    def test_failed_write_not_persisted(self):
        _run(self.p.apply_settings({"tdp": 99}))
        persisted = self.p.profile_store.load(self.p.current_profile_id)
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.tdp, 15, "rejected value must not be persisted")

    def test_failed_write_not_in_memory(self):
        _run(self.p.apply_settings({"tdp": 99}))
        self.assertEqual(self.p.current_profile.tdp, 15,
                         "rejected value must not be applied to the in-memory profile")

    def test_successful_write_returns_true(self):
        self.p._apply_tdp = lambda w: True
        ok = _run(self.p.apply_settings({"tdp": 25}))
        self.assertTrue(ok)
        persisted = self.p.profile_store.load(self.p.current_profile_id)
        self.assertEqual(persisted.tdp, 25)

    def test_mixed_success_and_failure_returns_false(self):
        # tdp fails, cpuBoost succeeds. Whole call must report failure.
        self.p._apply_tdp = lambda w: False
        cpu_mod.set_boost = lambda enabled: True
        ok = _run(self.p.apply_settings({"tdp": 99, "cpuBoost": False}))
        self.assertFalse(ok)
        persisted = self.p.profile_store.load(self.p.current_profile_id)
        self.assertEqual(persisted.tdp, 15)
        self.assertEqual(persisted.cpuBoost, False)

    def test_unknown_field_ignored(self):
        # A field that isn't a profile attribute must not be persisted.
        # The tdp write itself succeeds (we only care about the unknown
        # field being dropped, not persisted).
        self.p._apply_tdp = lambda w: True
        ok = _run(self.p.apply_settings({"tdp": 16, "bogus_field": 1}))
        self.assertTrue(ok)
        persisted = self.p.profile_store.load(self.p.current_profile_id)
        self.assertEqual(persisted.tdp, 16)
        self.assertNotIn("bogus_field", persisted.to_dict())


class ProfileStoreTests(unittest.TestCase):
    """Sanity for the persistence layer the audit relies on."""

    def test_load_missing_returns_none(self):
        p = plugin_module.Plugin()
        self.assertIsNone(p.profile_store.load("does_not_exist_ac"))

    def test_save_then_load_roundtrip(self):
        p = plugin_module.Plugin()
        prof = default_profile(True, 15, 400, 1600)
        pid = "testprofile_ac"
        self.assertTrue(p.profile_store.save(pid, prof))
        loaded = p.profile_store.load(pid)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.tdp, prof.tdp)
        self.assertEqual(loaded.governor, prof.governor)


class LiveStateTests(unittest.TestCase):
    """get_state must report live CPU state, not the saved profile."""

    def test_state_reports_live_governor_epp_platform_profile(self):
        p = plugin_module.Plugin()
        p.capabilities = _caps(active_method="platform_profile", native=False, plat_profile=True)
        with mock.patch.object(cpu_mod, "available_governors", return_value=["performance", "powersave"]), \
                mock.patch.object(cpu_mod, "get_governor", return_value="powersave"), \
                mock.patch.object(cpu_mod, "get_epp", return_value="performance"), \
                mock.patch.object(platform_profile_mod, "get_profile", return_value="performance"):
            state = _run(p.get_state())
        caps = state["capabilities"]
        self.assertEqual(caps["governor"], "powersave")
        self.assertEqual(caps["epp"], "performance")
        self.assertEqual(caps["platform_profile"], "performance")

    def test_epp_available_does_not_depend_on_platform_profile(self):
        # Regression: a device with ACPI platform_profile AND amd-pstate-epp
        # in active mode must report EPP as available. The UI used to hide
        # the EPP slider whenever active_method == "platform_profile".
        p = plugin_module.Plugin()
        p.capabilities = _caps(active_method="platform_profile", native=False, plat_profile=True)
        with mock.patch.object(pstate_mod, "is_available", return_value=True), \
                mock.patch.object(pstate_mod, "get_mode", return_value="active"), \
                mock.patch.object(cpu_mod, "available_epp",
                                  return_value=["power", "balance_performance", "performance"]), \
                mock.patch.object(cpu_mod, "available_governors",
                                  return_value=["performance", "powersave"]):
            caps = p._pstate_caps()
        self.assertTrue(caps["epp_available"])
        self.assertIn("performance", caps["epp_preferences"])


class GovernorSnapTests(unittest.TestCase):
    """Profiles must not keep a governor the driver cannot apply."""

    def test_unavailable_governor_snaps_to_available(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="schedutil")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]), \
                mock.patch.object(cpu_mod, "_best_epp_governor", return_value="powersave"):
            changed = p._snap_profile_to_hardware(profile)
        self.assertTrue(changed)
        self.assertEqual(profile.governor, "powersave")

    def test_available_governor_left_alone(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="powersave")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            self.assertFalse(p._snap_profile_to_hardware(profile))
        self.assertEqual(profile.governor, "powersave")

    def test_default_profile_accepts_driver_governor(self):
        prof = default_profile(True, 15, 400, 1600, governor="powersave")
        self.assertEqual(prof.governor, "powersave")


class TdpOwnershipTests(unittest.TestCase):
    """A profile only manages watts once the user sets one."""

    def setUp(self):
        self.p = plugin_module.Plugin()
        self.p.__dict__.pop("capabilities", None)
        self.p.capabilities = capabilities.Capabilities()
        self.calls = []
        original = tdp_mod.set_tdp
        self.addCleanup(setattr, tdp_mod, "set_tdp", original)
        tdp_mod.set_tdp = lambda w, prefer_native=True, **kwargs: (
            self.calls.append((w, prefer_native)), (True, "ok")
        )[1]
        self.p._apply_tdp_soft = lambda w: (self.calls.append(("soft", w)), True)[1]

    def test_default_profile_leaves_tdp_unset(self):
        for is_ac in (True, False):
            prof = default_profile(is_ac, 15, 400, 1600)
            self.assertIsNone(prof.tdp, "fresh profiles must not cap the chip")

    def test_unset_tdp_writes_nothing(self):
        self.p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=False)
        self.assertTrue(self.p._apply_tdp(None))
        self.assertEqual(self.calls, [], "no hardware write when tdp is unset")

    def test_platform_profile_device_with_native_uses_ryzenadj(self):
        # Emdoor N161L / Strix Halo: platform_profile exists AND ryzenadj
        # works. The watt limit must go through ryzenadj; platform_profile
        # never writes the SMU package limit.
        self.p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=True)
        self.assertTrue(self.p._apply_tdp(55))
        self.assertEqual(self.calls, [(55, True)])

    def test_native_wins_over_platform_profile_in_detection(self):
        with mock.patch.object(capabilities, "_detect_acpi_platform_profile",
                               return_value=(True, ["low-power", "balanced", "performance"])), \
                mock.patch.object(capabilities, "_detect_secure_boot", return_value=False), \
                mock.patch.object(capabilities, "_detect_dev_mem", return_value=True):
            pc = capabilities._detect_power_control_method()
        self.assertEqual(pc.active_method, "native_tdp")
        self.assertTrue(pc.native_tdp_available)
        self.assertTrue(pc.platform_profile_available)

    def test_platform_profile_owns_watts_when_no_native(self):
        with mock.patch.object(capabilities, "_detect_acpi_platform_profile",
                               return_value=(True, ["low-power", "balanced", "performance"])), \
                mock.patch.object(capabilities, "_detect_secure_boot", return_value=True), \
                mock.patch.object(capabilities, "_detect_dev_mem", return_value=True):
            pc = capabilities._detect_power_control_method()
        self.assertEqual(pc.active_method, "platform_profile")
        self.assertFalse(pc.native_tdp_available)


class TdpRangeTests(unittest.TestCase):
    """The slider ceiling comes from the spec table, not the live SMU."""

    def setUp(self):
        capabilities._TDP_RANGE_CACHE = None
        capabilities._SMU_INFO_CACHE = None

    def tearDown(self):
        capabilities._TDP_RANGE_CACHE = None
        capabilities._SMU_INFO_CACHE = None

    def test_spec_ceiling_wins_over_live_smu(self):
        # PPT LIMIT APU reports what the firmware is currently set to, not
        # what the part is rated for. The 70W reading on the Emdoor N161L
        # must not become the slider ceiling when AMD rates the part at 120W.
        with mock.patch.object(capabilities, "_ryzenadj_smu_info",
                               return_value={"PPT LIMIT APU": 70.0, "STAPM LIMIT": 55.0}), \
                mock.patch("powerdeck.hardware.processor_db.tdp_bounds",
                           return_value={"min": 45, "max": 120, "default": 55}):
            tdp_min, tdp_max, default = capabilities._tdp_limits_from_processor_db()
        self.assertEqual(tdp_max, 120, "cTDP ceiling must come from the spec table")
        self.assertEqual(tdp_min, 4, "floor stays low so battery profiles can save power")
        self.assertEqual(default, 55, "live STAPM is what an unset profile displays")

    def test_falls_back_when_smu_unreadable(self):
        with mock.patch.object(capabilities, "_ryzenadj_smu_info", return_value={}), \
                mock.patch("powerdeck.hardware.processor_db.tdp_bounds", return_value=None):
            tdp_min, tdp_max, default = capabilities._tdp_limits_from_processor_db()
        self.assertEqual((tdp_min, tdp_max, default), (4, 25, 15))


class TieredBurstTests(unittest.TestCase):
    """STAPM is sustained; fast/slow burst above it up to measured ceilings."""

    def test_120w_matches_measured_config(self):
        # Verified on Strix Halo: stapm 120, fast 120, slow 100.
        self.assertEqual(
            tdp_mod.tiered_limits(120, fast_max=120, slow_max=100, burst_delta=25),
            (120, 120, 100),
        )

    def test_slow_stays_capped_below_stapm(self):
        # A part rated to 120W but measuring a 100W slow ceiling sustains
        # 100W. Flooring slow to stapm would lie about sustained watts.
        stapm, _, slow = tdp_mod.tiered_limits(120, fast_max=120, slow_max=100,
                                               burst_delta=25)
        self.assertEqual(slow, 100)
        self.assertLess(slow, stapm)

    def test_burst_above_sustained_at_moderate_wattage(self):
        self.assertEqual(
            tdp_mod.tiered_limits(55, fast_max=120, slow_max=100, burst_delta=25),
            (55, 80, 68),
        )

    def test_no_ceilings_collapses_to_sustained(self):
        self.assertEqual(tdp_mod.tiered_limits(55), (55, 55, 55))

    def test_fast_never_below_stapm(self):
        stapm, fast, _ = tdp_mod.tiered_limits(100, fast_max=120, burst_delta=5)
        self.assertGreaterEqual(fast, stapm)

    def test_set_tdp_passes_tiered_values_and_apu_limit(self):
        captured = {}

        def fake_native(watts, **kwargs):
            captured["watts"] = watts
            captured.update(kwargs)
            return True

        with mock.patch.object(tdp_mod, "set_tdp_native", side_effect=fake_native):
            ok, method = tdp_mod.set_tdp(120, fast_max=120, slow_max=100, burst_delta=25)
        self.assertTrue(ok)
        self.assertEqual(method, "ryzenadj")
        self.assertEqual(captured["stapm_limit"], 120_000)
        self.assertEqual(captured["fast_limit"], 120_000)
        self.assertEqual(captured["sustained_limit"], 100_000)
        self.assertEqual(captured["apu_slow_limit"], 120_000)


class SkinTempFlagTests(unittest.TestCase):
    """--apu-skin-temp aborts the whole ryzenadj run on parts without one."""

    def test_ai_max_detected_as_strix_halo(self):
        # /proc/cpuinfo reports the marketing name, never "Strix Halo".
        cpuinfo = "model name\t: AMD RYZEN AI MAX+ 395 w/ Radeon 8060S\n"
        with mock.patch("builtins.open", mock.mock_open(read_data=cpuinfo)):
            self.assertTrue(tdp_mod.is_strix_halo())

    def test_non_halo_not_flagged(self):
        cpuinfo = "model name\t: AMD Ryzen 7 7840U w/ Radeon 780M\n"
        with mock.patch("builtins.open", mock.mock_open(read_data=cpuinfo)):
            self.assertFalse(tdp_mod.is_strix_halo())

    def test_retries_without_skin_temp_when_family_rejects_it(self):
        calls = []
        reject = subprocess.CompletedProcess(
            args=[], returncode=255, stdout="",
            stderr="set_apu_skin_temp_limit is not supported on this family",
        )
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        def fake_run(args, **kwargs):
            calls.append(list(args))
            return reject if any(a.startswith("--apu-skin-temp") for a in args) else ok

        with mock.patch.object(tdp_mod.subprocess, "run", side_effect=fake_run):
            result = tdp_mod.set_tdp_native(55, omit_skin_temp=False)
        self.assertTrue(result, "must succeed after dropping the unsupported flag")
        self.assertTrue(any("--apu-skin-temp" in " ".join(a) for a in calls))
        self.assertFalse("--apu-skin-temp" in " ".join(calls[-1]))

class GpuModeReadbackTests(unittest.TestCase):
    """The GPU section used to read only the saved profile, so a mode the
    hardware was not in still displayed as applied."""

    def test_get_mode_returns_none_without_dpm_file(self):
        """Intel hardware has no power_dpm_force_performance_level. Reporting
        "auto" there would let the UI claim a reading it never took."""
        with mock.patch.object(gpu_mod, "_dpm_path", return_value=None):
            self.assertIsNone(gpu_mod.get_mode())

    def test_get_mode_maps_levels(self):
        for level, mode in (("low", "battery"), ("auto", "auto"),
                            ("high", "performance"), ("manual", "range")):
            with mock.patch.object(gpu_mod, "_dpm_path", return_value="/x"), \
                 mock.patch.object(gpu_mod, "read_sysfs", return_value=level):
                self.assertEqual(gpu_mod.get_mode(), mode, f"{level} -> {mode}")

    def test_get_mode_reads_bracketed_level(self):
        raw = "auto [low] high manual"
        with mock.patch.object(gpu_mod, "_dpm_path", return_value="/x"), \
             mock.patch.object(gpu_mod, "read_sysfs", return_value=raw):
            self.assertEqual(gpu_mod.get_level(), "low")

    def test_set_mode_breaks_the_kernel_early_return(self):
        """amdgpu returns success without touching the SMU when the written
        level equals the stored one, so a same-value re-apply after resume is
        a no-op. Dropping to auto first forces a real transition."""
        writes = []
        with mock.patch.object(gpu_mod, "_dpm_paths", return_value=["/x"]), \
             mock.patch.object(gpu_mod, "get_level", return_value="low"), \
             mock.patch.object(gpu_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append(v) or True):
            self.assertTrue(gpu_mod.set_mode("battery"))
        self.assertEqual(writes, ["auto", "low"])

    def test_set_mode_writes_once_when_level_differs(self):
        writes = []
        with mock.patch.object(gpu_mod, "_dpm_paths", return_value=["/x"]), \
             mock.patch.object(gpu_mod, "get_level", return_value="auto"), \
             mock.patch.object(gpu_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append(v) or True):
            self.assertTrue(gpu_mod.set_mode("battery"))
        self.assertEqual(writes, ["low"])

    def test_set_mode_to_auto_does_not_double_write(self):
        writes = []
        with mock.patch.object(gpu_mod, "_dpm_paths", return_value=["/x"]), \
             mock.patch.object(gpu_mod, "get_level", return_value="auto"), \
             mock.patch.object(gpu_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append(v) or True):
            self.assertTrue(gpu_mod.set_mode("auto"))
        self.assertEqual(writes, ["auto"])

    def test_set_mode_fans_out_to_every_card(self):
        """A dGPU desktop has more than one card exposing the file; the
        original writer touched all of them and must keep doing so."""
        writes = []
        levels = {"/card0": "auto", "/card1": "low"}
        with mock.patch.object(gpu_mod, "_dpm_paths", return_value=["/card0", "/card1"]), \
             mock.patch.object(gpu_mod, "get_level",
                               side_effect=lambda path=None: levels.get(path)), \
             mock.patch.object(gpu_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append((p, v)) or True):
            self.assertTrue(gpu_mod.set_mode("battery"))
        # card0 needed only the direct write; card1 was already low and
        # needed the auto transition first.
        self.assertEqual(writes, [("/card0", "low"),
                                  ("/card1", "auto"), ("/card1", "low")])


class CpuCoreCountTests(unittest.TestCase):
    """cpu0 has no online file and is always up, so both the reader and the
    writer were off by one: asking for 4 cores produced 5."""

    def test_set_online_cores_leaves_cpu0_out_of_the_count(self):
        paths = [f"/sys/devices/system/cpu/cpu{i}/online" for i in range(1, 16)]
        written = {}
        with mock.patch.object(cpu_mod, "_hotpluggable_paths", return_value=paths), \
             mock.patch.object(cpu_mod, "write_sysfs",
                               side_effect=lambda p, v: written.__setitem__(p, v) or True):
            cpu_mod.set_online_cores(4)
        online = [p for p, v in written.items() if v == "1"]
        self.assertEqual(online, ["/sys/devices/system/cpu/cpu1/online",
                                  "/sys/devices/system/cpu/cpu2/online",
                                  "/sys/devices/system/cpu/cpu3/online"])

    def test_get_online_cores_counts_cpu0(self):
        paths = [f"/sys/devices/system/cpu/cpu{i}/online" for i in range(1, 16)]
        values = {p: ("1" if i < 3 else "0") for i, p in enumerate(paths)}
        with mock.patch.object(cpu_mod, "_hotpluggable_paths", return_value=paths), \
             mock.patch.object(cpu_mod, "read_sysfs",
                               side_effect=lambda p, d="": values.get(p, d)):
            self.assertEqual(cpu_mod.get_online_cores(), 4)

    def test_round_trip_reports_what_was_requested(self):
        """The old pair agreed with each other while both were wrong, which is
        why the off-by-one never surfaced."""
        state = {f"/sys/devices/system/cpu/cpu{i}/online": "0" for i in range(1, 16)}
        paths = sorted(state)

        def write(p, v):
            state[p] = v
            return True

        with mock.patch.object(cpu_mod, "_hotpluggable_paths", return_value=paths), \
             mock.patch.object(cpu_mod, "write_sysfs", side_effect=write), \
             mock.patch.object(cpu_mod, "read_sysfs",
                               side_effect=lambda p, d="": state.get(p, d)):
            for want in (1, 4, 8, 16):
                cpu_mod.set_online_cores(want)
                self.assertEqual(cpu_mod.get_online_cores(), want)


class GovernorEppReconciliationTests(unittest.TestCase):
    """Under amd-pstate-epp the performance governor restricts the EPP hint
    set to "performance". A profile pairing it with another hint cannot be
    honoured: set_epp() moves the governor to unlock the hint and silently
    undoes the governor write that ran moments earlier."""

    def test_conflicting_pair_is_reconciled(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="performance", epp="power")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]), \
             mock.patch.object(cpu_mod, "_best_epp_governor", return_value="powersave"):
            self.assertTrue(p._snap_profile_to_hardware(profile))
        self.assertEqual(profile.governor, "powersave")
        self.assertEqual(profile.epp, "power")

    def test_matching_pair_is_left_alone(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="performance", epp="performance")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            self.assertFalse(p._snap_profile_to_hardware(profile))
        self.assertEqual(profile.governor, "performance")

    def test_non_performance_governor_is_left_alone(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="powersave", epp="power")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            self.assertFalse(p._snap_profile_to_hardware(profile))
        self.assertEqual(profile.governor, "powersave")

    def test_epp_unset_is_not_reconciled(self):
        p = plugin_module.Plugin()
        profile = PowerProfile(governor="performance", epp="")
        with mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            self.assertFalse(p._snap_profile_to_hardware(profile))
        self.assertEqual(profile.governor, "performance")


class ApplySettingsCouplingTests(unittest.TestCase):
    """Whichever of the pair the user moves, the stored profile must record
    the state the hardware settled on, or the next load reconciles it away
    and the plugin looks like it changed a setting by itself."""

    def _plugin(self):
        p = plugin_module.Plugin()
        p.__dict__.pop("capabilities", None)
        p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=True)
        p.current_profile = PowerProfile(governor="powersave", epp="power")
        p._writes = []
        p._apply_field = lambda key, value: (p._writes.append((key, value)), True)[1]
        return p

    def _run(self, p, partial):
        with mock.patch.object(plugin_module.ProfileStore, "save"), \
             mock.patch.object(cpu_mod, "get_governor", return_value="performance"):
            return asyncio.run(p.apply_settings(partial))

    def test_governor_performance_updates_stored_epp(self):
        p = self._plugin()
        self.assertTrue(self._run(p, {"governor": "performance"}))
        self.assertEqual(p.current_profile.governor, "performance")
        self.assertEqual(p.current_profile.epp, "performance")

    def test_powersave_governor_keeps_stored_epp(self):
        p = self._plugin()
        with mock.patch.object(plugin_module.ProfileStore, "save"), \
             mock.patch.object(cpu_mod, "get_governor", return_value="powersave"):
            self.assertTrue(asyncio.run(p.apply_settings({"governor": "powersave"})))
        self.assertEqual(p.current_profile.governor, "powersave")
        self.assertEqual(p.current_profile.epp, "power")


class ResumeReapplyTests(unittest.TestCase):
    """Resume is when the kernel and firmware re-own the hardware. The TDP
    watchdog already covered watts; GPU mode and governor/EPP had no resume
    coverage at all."""

    def _plugin(self, **profile_kwargs):
        p = plugin_module.Plugin()
        p.__dict__.pop("capabilities", None)
        p.capabilities = _caps(active_method="native_tdp", native=True, plat_profile=True)
        p.current_profile = PowerProfile(**profile_kwargs)
        p._writes = []
        p._apply_field = lambda key, value: (p._writes.append((key, value)), True)[1]
        return p

    def test_gpu_mode_reapplied_after_drift(self):
        p = self._plugin(gpuMode="battery")
        with mock.patch.object(gpu_mod, "get_mode", return_value="auto"):
            p._verify_gpu_mode(resume=True)
        self.assertEqual(p._writes, [("gpuMode", "battery")])

    def test_gpu_mode_untouched_when_matching(self):
        p = self._plugin(gpuMode="battery")
        with mock.patch.object(gpu_mod, "get_mode", return_value="battery"):
            p._verify_gpu_mode(resume=True)
        self.assertEqual(p._writes, [])

    def test_gpu_mode_quiet_when_hardware_unreadable(self):
        p = self._plugin(gpuMode="battery")
        with mock.patch.object(gpu_mod, "get_mode", return_value=None):
            p._verify_gpu_mode(resume=True)
        self.assertEqual(p._writes, [])

    def test_gpu_mode_gives_up_instead_of_looping(self):
        p = self._plugin(gpuMode="battery")
        with mock.patch.object(gpu_mod, "get_mode", return_value="auto"):
            for _ in range(20):
                p._verify_gpu_mode(resume=True)
        self.assertLessEqual(
            len(p._writes), plugin_module.Plugin.DRIFT_MAX_FAILED_ASSERTS)

    def test_fixed_profile_reading_range_is_not_drift(self):
        """range and fixed both write "manual", so "manual" reads back as
        range. Treating that as drift would re-apply forever."""
        p = self._plugin(gpuMode="fixed")
        with mock.patch.object(gpu_mod, "get_mode", return_value="range"):
            p._verify_gpu_mode(resume=True)
        self.assertEqual(p._writes, [])

    def test_cpu_pair_reapplied_after_drift(self):
        p = self._plugin(governor="powersave", epp="power")
        with mock.patch.object(cpu_mod, "get_governor", return_value="performance"), \
             mock.patch.object(cpu_mod, "get_epp", return_value="performance"), \
             mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            p._verify_cpu_hints(resume=True)
        self.assertIn(("governor", "powersave"), p._writes)
        self.assertIn(("epp", "power"), p._writes)

    def test_cpu_pair_untouched_when_matching(self):
        p = self._plugin(governor="powersave", epp="power")
        with mock.patch.object(cpu_mod, "get_governor", return_value="powersave"), \
             mock.patch.object(cpu_mod, "get_epp", return_value="power"), \
             mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            p._verify_cpu_hints(resume=True)
        self.assertEqual(p._writes, [])

    def test_cpu_quiet_when_governor_not_settable(self):
        """A governor the profile cannot write is not drift PowerDeck can fix."""
        p = self._plugin(governor="schedutil", epp="power")
        with mock.patch.object(cpu_mod, "get_governor", return_value="performance"), \
             mock.patch.object(cpu_mod, "get_epp", return_value="performance"), \
             mock.patch.object(cpu_mod, "available_governors",
                               return_value=["performance", "powersave"]):
            p._verify_cpu_hints(resume=True)
        self.assertEqual(p._writes, [])


class AsusFanContractTests(unittest.TestCase):
    """asus-wmi.c exposes two hwmons whose pwm1_enable take different values.

    PowerDeck was writing the custom-curve attribute with the plain-hwmon
    convention: 1 for auto, which *enables* the stored curve, and 0 for every
    other profile, which fan_curve_enable_store() rejects with EINVAL. So
    "auto" appeared to work by doing the opposite of what it claimed, and
    quiet/moderate/aggressive never reached hardware at all.
    """

    def _only(self, present):
        """Patch _curve_hwmon so only the named hwmon exists."""
        def side_effect(name):
            return f"/sys/class/hwmon/hwmon0" if name == present else None
        return mock.patch.object(fan_mod, "_curve_hwmon", side_effect=side_effect)

    def test_aggressive_writes_fullspeed_to_the_plain_hwmon(self):
        """pwm1_enable_store() maps 0 to full speed for the SPEC83 fan type."""
        writes = []
        with self._only("asus"), \
             mock.patch.object(fan_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append(v) or True):
            self.assertTrue(fan_mod.set_profile("aggressive"))
        self.assertEqual(writes, ["0"])

    def test_auto_hands_the_fan_to_the_firmware(self):
        """2 is automatic mode; anything else is rejected by the driver."""
        for profile in ("auto", "quiet", "moderate"):
            writes = []
            with self._only("asus"), \
                 mock.patch.object(fan_mod, "write_sysfs",
                                   side_effect=lambda p, v: writes.append(v) or True):
                self.assertTrue(fan_mod.set_profile(profile), profile)
            self.assertEqual(writes, ["2"], profile)

    def test_curve_only_backend_refuses_profiles_it_cannot_reach(self):
        """Without the plain hwmon there is no path to full speed, so a
        profile needing it must fail rather than land on auto."""
        writes = []
        with self._only("asus_custom_fan_curve"), \
             mock.patch.object(fan_mod, "write_sysfs",
                               side_effect=lambda p, v: writes.append(v) or True):
            self.assertTrue(fan_mod.set_profile("auto"))
            self.assertFalse(fan_mod.set_profile("aggressive"))
        self.assertEqual(writes, ["2"])

    def test_get_profile_reads_fullspeed_as_aggressive(self):
        with self._only("asus"), \
             mock.patch.object(fan_mod, "read_sysfs", return_value="0"):
            self.assertEqual(fan_mod.get_profile(), "aggressive")

    def test_get_profile_reads_auto_mode_as_auto(self):
        with self._only("asus"), \
             mock.patch.object(fan_mod, "read_sysfs", return_value="2"):
            self.assertEqual(fan_mod.get_profile(), "auto")

    def test_available_profiles_offers_only_reachable_states(self):
        """The four-notch slider made quiet and moderate look selectable when
        no write distinguishes them from auto."""
        with self._only("asus"):
            self.assertEqual(fan_mod.available_profiles(), ["auto", "aggressive"])


class WifiPowerSaveAvailabilityTests(unittest.TestCase):
    """The iwlwifi module parameter is 0444: present, unwritable even as root.

    Availability was tested by existence, so the UI offered a control whose
    every write failed. Per-interface power save through iw is the interface
    that works, and it also covers non-Intel chipsets.
    """

    def setUp(self):
        usb_pcie_mod._wifi_cached = None

    def tearDown(self):
        usb_pcie_mod._wifi_cached = None

    def test_read_only_module_param_does_not_imply_availability(self):
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces", return_value=[]):
            self.assertFalse(usb_pcie_mod._probe_wifi_available())

    def test_available_when_iw_reports_a_state(self):
        result = mock.Mock(returncode=0, stdout="Power save: on\n")
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces", return_value=["wlan0"]), \
             mock.patch.object(usb_pcie_mod, "_iw", return_value=result):
            self.assertTrue(usb_pcie_mod._probe_wifi_available())

    def test_unavailable_when_iw_fails(self):
        result = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces", return_value=["wlan0"]), \
             mock.patch.object(usb_pcie_mod, "_iw", return_value=result):
            self.assertFalse(usb_pcie_mod._probe_wifi_available())

    def test_negative_result_is_not_cached(self):
        """The plugin starts before the wireless interface necessarily
        exists; latching False would hide the control for the session."""
        with mock.patch.object(usb_pcie_mod, "_probe_wifi_available",
                               return_value=False) as probe:
            self.assertFalse(usb_pcie_mod.wifi_available())
            self.assertFalse(usb_pcie_mod.wifi_available())
            self.assertEqual(probe.call_count, 2)

    def test_positive_result_is_cached(self):
        with mock.patch.object(usb_pcie_mod, "_probe_wifi_available",
                               return_value=True) as probe:
            self.assertTrue(usb_pcie_mod.wifi_available())
            self.assertTrue(usb_pcie_mod.wifi_available())
            self.assertEqual(probe.call_count, 1)

    def test_set_targets_every_interface_through_iw(self):
        calls = []
        result = mock.Mock(returncode=0, stdout="")
        def fake_iw(args, timeout=5.0):
            calls.append(args)
            return result
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces",
                               return_value=["wlan0", "wlan1"]), \
             mock.patch.object(usb_pcie_mod, "_iw", side_effect=fake_iw):
            self.assertTrue(usb_pcie_mod.set_wifi_power_save(True))
        self.assertEqual(calls, [
            ["dev", "wlan0", "set", "power_save", "on"],
            ["dev", "wlan1", "set", "power_save", "on"],
        ])

    def test_get_reports_enabled_when_any_interface_is_on(self):
        states = {"wlan0": False, "wlan1": True}
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces",
                               return_value=["wlan0", "wlan1"]), \
             mock.patch.object(usb_pcie_mod, "_iw_power_save",
                               side_effect=lambda i: states[i]):
            self.assertTrue(usb_pcie_mod.get_wifi_power_save())

    def test_get_returns_none_when_no_interface_answers(self):
        with mock.patch.object(usb_pcie_mod, "_wifi_interfaces",
                               return_value=["wlan0"]), \
             mock.patch.object(usb_pcie_mod, "_iw_power_save", return_value=None):
            self.assertIsNone(usb_pcie_mod.get_wifi_power_save())


class GpuFreqRangeSourceTests(unittest.TestCase):
    """pp_dpm_sclk lists the levels currently enabled, not the range the
    hardware supports.

    Deriving the slider bounds from it meant that once a profile narrowed the
    GPU window, capabilities reported the narrow window and the slider could
    never be widened again without a reboot.
    """

    def test_od_range_is_preferred_over_the_live_dpm_clamp(self):
        with mock.patch.object(gpu_mod, "_cards",
                               side_effect=lambda p: ["/dpm"] if p == gpu_mod.DPM_FILE else ["/od"]), \
             mock.patch.object(gpu_mod, "_amd_read_od_range",
                               return_value=(800, 2700)) as od, \
             mock.patch.object(gpu_mod, "_amd_dpm_range",
                               return_value=(800, 1100)):
            self.assertEqual(gpu_mod.get_freq_range(), (800, 2700))
        od.assert_called_once_with("/od")

    def test_dpm_range_used_when_no_od_file(self):
        with mock.patch.object(gpu_mod, "_cards",
                               side_effect=lambda p: ["/dpm"] if p == gpu_mod.DPM_FILE else []), \
             mock.patch.object(gpu_mod, "_amd_dpm_range", return_value=(400, 1600)):
            self.assertEqual(gpu_mod.get_freq_range(), (400, 1600))

    def test_capabilities_delegate_to_the_gpu_backend(self):
        """capabilities._gpu_freq_range() feeds caps.min/max_gpu_freq, which is
        what GpuSection uses for its slider bounds. It carried its own copy of
        the pp_dpm_sclk parsing, so fixing only gpu.get_freq_range(), which
        nothing calls, would have left the user-visible bug untouched."""
        with mock.patch.object(gpu_mod, "get_freq_range", return_value=(800, 2700)):
            self.assertEqual(capabilities._gpu_freq_range(), (800, 2700))

    def test_fan_profiles_delegate_to_the_fan_backend(self):
        """The capabilities copy hardcoded all four profiles for any recognised
        fan hwmon, contradicting the two-state reality of ASUS WMI and the
        EmdAcpi EC."""
        with mock.patch.object(fan_mod, "available_profiles",
                               return_value=["auto", "aggressive"]):
            self.assertEqual(capabilities._available_fan_profiles(),
                             ["auto", "aggressive"])


if __name__ == "__main__":
    unittest.main()
