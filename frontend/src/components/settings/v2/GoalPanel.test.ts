import { describe, expect, it } from "vitest";
import { sendable } from "./GoalPanel";

const change = (group: string, settings: Record<string, unknown>) => ({ group, text: "", by: "goal" as const, settings });

describe("sendable", () => {
  it("holds back a whole group when one of its settings is read-only", () => {
    const changes = [
      change("windows", { grid_charge: 1, time_based_control_enable: 1 }),
      change("charge_power", { max_charge_power: 2500 }),
    ];
    expect(sendable(changes, new Set(["time_based_control_enable"]))).toEqual({
      toSend: { max_charge_power: 2500 },
      held: ["windows"],
    });
  });

  it("sends everything when nothing is read-only", () => {
    expect(sendable([change("windows", { grid_charge: 0 })], new Set(["time_based_control_enable"]))).toEqual({
      toSend: { grid_charge: 0 },
      held: [],
    });
  });
});
