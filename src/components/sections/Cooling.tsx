import { PanelSection, PanelSectionRow } from "@decky/ui";

import { useSettings } from "../../settings/SettingsProvider";
import { LabeledSlider, coolingIcon } from "../shared";
import { COOLING_PROFILES, COOLING_DESCRIPTIONS } from "../../api";

const COOLING_DISPLAY: { [k: string]: string } = {
  auto: "Auto",
  quiet: "Quiet",
  moderate: "Moderate",
  aggressive: "Aggressive",
};

export function CoolingSection() {
  const { state, applySettings } = useSettings();
  if (!state) return null;

  // The backend reports only the profiles the detected fan backend can act
  // on. EmdAcpi ECs implement AUTO and MAX, so quiet/moderate are omitted
  // there rather than shown as no-ops.
  const profiles: string[] =
    state.capabilities.fan_profiles?.length ? state.capabilities.fan_profiles : [...COOLING_PROFILES];

  const profile = state.current_profile.fanProfile || "auto";
  // A profile saved on another device can name a mode this EC has no
  // equivalent for. It maps to the firmware curve, so show it as auto
  // instead of pointing the slider at a notch that isn't there.
  const active = profiles.includes(profile) ? profile : profiles[0];
  const idx = profiles.indexOf(active);
  const name = COOLING_DISPLAY[active] ?? active;
  const desc = COOLING_DESCRIPTIONS[active] ?? "";

  return (
    <PanelSection title="Cooling Profile">
      <PanelSectionRow>
        <LabeledSlider
          label="Cooling"
          value={idx}
          min={0}
          max={profiles.length - 1}
          step={1}
          notches={profiles.length}
          valueIcons={profiles.map(coolingIcon)}
          displayValue={name}
          onChange={(v) => applySettings({ fanProfile: profiles[v] })}
          description={desc}
        />
      </PanelSectionRow>
    </PanelSection>
  );
}
