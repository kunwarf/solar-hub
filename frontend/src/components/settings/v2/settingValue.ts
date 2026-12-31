/** Names, values and authors of settings in plain words. */
import type { SettingAuthor, SettingLastWrite } from "@/api/services/device-commands.service";
import type { DeviceProfile, FlatField, Section, SliderField } from "./profiles/types";

export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

/** Inverters hold a time of day as one number: 630 is 06:30. */
export function clockFromHhmm(hhmm: number): string {
  const digits = String(hhmm).padStart(4, "0");
  return `${digits.slice(0, 2)}:${digits.slice(2)}`;
}

/** A slider of the home screen as an ordinary row. */
export function asFlatField(field: FlatField | SliderField): FlatField {
  if (field.type && field.type !== "slider") return field as FlatField;
  const { key, label, step, reg } = field as SliderField;
  return { key, label, step, reg, type: "number", unit: field.unit?.trim() };
}

export function sectionFields(section: Section): FlatField[] {
  return section.kind === "schedule"
    ? [section.toggleField]
    : (section.fields as (FlatField | SliderField)[]).map(asFlatField);
}

export function findField(
  profile: DeviceProfile,
  key: string,
): { field: FlatField; section: string } | undefined {
  for (const section of Object.values(profile.sections)) {
    const field = sectionFields(section).find((f) => f.key === key);
    if (field) return { field, section: section.title };
  }
  return undefined;
}

export function formatValue(field: FlatField | undefined, value: any): string {
  if (value === undefined || value === null) return "unknown";
  if (field?.type === "select") {
    const wanted = field.valueForOption ? field.valueForOption(value) : value;
    return field.options?.find((o) => o.value === wanted)?.label ?? String(value);
  }
  if (field?.type === "toggle") return value ? "On" : "Off";
  if (field?.type === "time") return clockFromHhmm(value);
  if (field?.type === "weekdays") {
    const on = WEEKDAYS.filter((_, i) => Number(value) & (1 << i));
    return on.length === 7 ? "Every day" : on.join(", ") || "No day";
  }
  const text = typeof value === "number" ? value.toLocaleString() : String(value);
  return !field?.unit ? text : field.unit === "%" ? `${text}%` : `${text} ${field.unit}`;
}

/** Same setting value, whatever form it is in: 1 and true, 54 and 54.0. */
export function sameValue(a: any, b: any): boolean {
  const [x, y] = [Number(a), Number(b)];
  if (a === null || b === null || Number.isNaN(x) || Number.isNaN(y)) return a === b;
  return Math.abs(x - y) < 1e-6;
}

export function authorName(author: SettingAuthor): string {
  if (author.source === "goal") return author.name ? `Goal “${author.name}”` : "A goal";
  if (author.is_me) return "You";
  return author.name ?? "Someone who left";
}

export interface Owner {
  kind: "user" | "goal" | "device" | "none";
  text: string;
  detail?: string;
}

/** Who decided the value the inverter has now. */
export function ownerOf(
  field: FlatField,
  current: any,
  last: SettingLastWrite | undefined,
): Owner {
  if (!last) return { kind: "none", text: "No change recorded" };
  const day = new Date(last.at).toLocaleDateString(undefined, { day: "numeric", month: "short" });
  const who = last.author.is_me ? "you" : authorName(last.author);
  if (sameValue(current, last.value)) {
    return {
      kind: last.author.source === "goal" ? "goal" : "user",
      text: `Set by ${who} · ${day}`,
      detail: last.author.reason ?? undefined,
    };
  }
  const was = `${formatValue(field, last.value)} was set by ${who} on ${day}`;
  return last.confirmed
    ? { kind: "device", text: "Changed on the inverter", detail: was }
    : { kind: "none", text: "Last save did not arrive", detail: was };
}
