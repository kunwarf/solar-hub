import { SettingsUpdateError } from "@/hooks/useDeviceSettingsV2";
import type { DeviceProfile } from "./profiles/types";

/** Say in plain words what happened to each setting that was not saved. */
export function describeFailure(e: unknown, profile: DeviceProfile): string {
  if (!(e instanceof SettingsUpdateError) || Object.keys(e.results).length === 0) {
    return e instanceof Error ? e.message : String(e);
  }
  const labels: Record<string, string> = {};
  for (const section of Object.values(profile.sections)) {
    if (section.kind === "schedule") continue;
    for (const f of section.fields) labels[f.key] = f.label;
  }
  const words = {
    rejected: "not accepted",
    not_confirmed: "sent, but not confirmed. Refresh to check it",
    not_written: "not sent",
    rolled_back: "put back to the old value",
  };
  return Object.entries(e.results)
    .filter(([, r]) => r.status !== "saved")
    .map(([k, r]) => {
      const why = r.status === "rejected" && r.error ? ` (${r.error})` : "";
      return `${labels[k] ?? k}: ${words[r.status as keyof typeof words]}${why}`;
    })
    .join("\n");
}
