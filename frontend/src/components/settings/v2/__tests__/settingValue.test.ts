/** Names, values and owners of settings — pure logic, no React. */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { powdriveProfile, senergyProfile, voltronicProfile, withAllSettings } from "../profiles";
import type { FlatField } from "../profiles/types";
import { findField, formatValue, ownerOf, sameValue, sectionFields } from "../settingValue";

const amps: FlatField = { key: "a", label: "A", type: "number", unit: "A" };
const me = { source: "user" as const, name: "Sam Lee", is_me: true };
const write = (value: any, extra = {}) => ({ at: "2026-12-30T10:00:00Z", author: me, value, confirmed: true, ...extra });

describe("All settings", () => {
  // The register maps the server uses decide what must be on the page.
  it.each([
    ["powdrive", powdriveProfile],
    ["senergy", senergyProfile],
  ])("%s: every writable setting is in a section", (name, profile) => {
    const map = JSON.parse(
      readFileSync(resolve(__dirname, `../../../../../../register_maps/${name}_registers.json`), "utf8"),
    );
    const registers: any[] = Array.isArray(map) ? map : map.registers;
    const all = withAllSettings(profile);
    const shown = new Set(all.hubGroupIds.flatMap((id) => sectionFields(all.sections[id]).map((f) => f.key)));
    const missing = registers
      .filter((r) => r.rw === "RW" && !r.locked && !/^Deprecated/.test(r.comment ?? "") && !shown.has(r.id))
      .map((r) => r.id);
    expect(missing).toEqual([]);
  });

  it.each([powdriveProfile, senergyProfile, voltronicProfile])("no setting is in two sections", (profile) => {
    const all = withAllSettings(profile);
    const keys = all.hubGroupIds.flatMap((id) => sectionFields(all.sections[id]).map((f) => f.key));
    expect(keys.filter((k, i) => keys.indexOf(k) !== i)).toEqual([]);
  });
});

describe("formatValue", () => {
  it("uses plain words", () => {
    const { field } = findField(withAllSettings(senergyProfile), "hybrid_work_mode")!;
    expect(formatValue(field, 3)).toBe("Backup Priority");
    expect(formatValue(amps, 40)).toBe("40 A");
    expect(formatValue({ key: "t", label: "T", type: "time" }, 645)).toBe("06:45");
    expect(formatValue({ key: "d", label: "D", type: "weekdays" }, 0b0100001)).toBe("Mon, Sat");
    expect(formatValue({ key: "d", label: "D", type: "weekdays" }, 127)).toBe("Every day");
    expect(formatValue(amps, undefined)).toBe("unknown");
  });
});

describe("ownerOf", () => {
  it("names who set the value the inverter has now", () => {
    expect(ownerOf(amps, 40, write(40)).text).toMatch(/^Set by you · /);
    expect(ownerOf(amps, 40, write(40, { author: { ...me, is_me: false } })).text).toMatch(/^Set by Sam Lee · /);
  });
  it("says so when the value was changed on the inverter", () => {
    const owner = ownerOf(amps, 30, write(40));
    expect(owner.kind).toBe("device");
    expect(owner.detail).toMatch(/^40 A was set by you/);
  });
  it("does not blame the inverter for a save that was never confirmed", () => {
    expect(ownerOf(amps, 30, write(40, { confirmed: false })).text).toBe("Last save did not arrive");
  });
  it("shows the reason of a goal", () => {
    const author = { source: "goal" as const, name: "Outage protection", is_me: false, reason: "Outage at 18:00" };
    expect(ownerOf(amps, 40, write(40, { author }))).toMatchObject({ kind: "goal", detail: "Outage at 18:00" });
  });
  it("claims nothing without a record", () => {
    expect(ownerOf(amps, 40, undefined).kind).toBe("none");
  });
});

it("sameValue ignores the form of a value but not a difference", () => {
  expect(sameValue(true, 1)).toBe(true);
  expect(sameValue(54, 54.0000001)).toBe(true);
  expect(sameValue("sbu", "sbu")).toBe(true);
  expect(sameValue(null, 0)).toBe(false);
  expect(sameValue(1, 2)).toBe(false);
});
