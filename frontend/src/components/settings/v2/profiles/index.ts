/**
 * Profile registry — maps a device protocol id (or manufacturer hint) to
 * a DeviceProfile.  SettingsScreen looks up by this map; adding a new
 * family = adding a profile file and one entry here.
 */
import { createElement } from "react";
import { Compass } from "lucide-react";
import type { DeviceProfile } from "./types";
import { senergyProfile } from "./senergy";
import { powdriveProfile } from "./powdrive";
import { voltronicProfile } from "./voltronic";

const PROFILES: Record<string, DeviceProfile> = {
  senergy: senergyProfile,
  // Powdrive and Deye share the same Modbus register layout — same profile
  powdrive: powdriveProfile,
  deye: powdriveProfile,
  // All Voltronic serial variants share the same command set
  voltronic_pi30: voltronicProfile,
  voltronic_pi18: voltronicProfile,
  voltronic_pi16: voltronicProfile,
  voltronic_pi17: voltronicProfile,
  voltronic_pi34: voltronicProfile,
};

/** Resolve a profile by device protocol string.  Falls back to null when
 *  the family isn't in the registry — caller renders a legacy page. */
export function resolveProfile(protocol: string | null | undefined): DeviceProfile | null {
  if (!protocol) return null;
  return PROFILES[protocol.toLowerCase()] ?? null;
}

/** Register id (or command) of a profile's energy strategy. */
export function strategyKeyForProfile(profile: DeviceProfile): string {
  switch (profile.id) {
    case "senergy":
      return "hybrid_work_mode";
    case "powdrive":
      return "solar_priority";
    case "voltronic":
      return "set_output_priority";
    default:
      return "hybrid_work_mode";
  }
}

/** The profile with every setting in "All settings", also those that have
 *  a card on the home screen. */
export function withAllSettings(profile: DeviceProfile): DeviceProfile {
  const isName = profile.id === "voltronic";
  const toId = profile.strategyIdFromValue;
  return {
    ...profile,
    sections: {
      strategy: {
        kind: "fields",
        icon: createElement(Compass, { className: "w-5 h-5" }),
        title: "Energy strategy",
        description: "How the inverter balances solar, battery and grid.",
        fields: [
          {
            key: strategyKeyForProfile(profile),
            label: "Strategy",
            type: "select",
            options: profile.strategies.map((s) => ({ value: isName ? s.id : Number(s.id), label: s.label })),
            valueForOption: toId && ((raw) => Number(toId(raw))),
          },
        ],
      },
      ...profile.sections,
    },
    hubGroupIds: [...profile.homeCardIds, ...profile.hubGroupIds],
  };
}

export { senergyProfile, powdriveProfile, voltronicProfile };
export type { DeviceProfile };
