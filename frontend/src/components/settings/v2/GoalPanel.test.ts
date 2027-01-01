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
      toSend: { "": { max_charge_power: 2500 } },
      held: ["windows"],
    });
  });

  it("sends everything when nothing is read-only", () => {
    expect(sendable([change("windows", { grid_charge: 0 })], new Set(["time_based_control_enable"]))).toEqual({
      toSend: { "": { grid_charge: 0 } },
      held: [],
    });
  });

  it("gives each inverter on a shared battery its part, and holds a part back on all of them", () => {
    const part = (device_id: string, settings: Record<string, unknown>) => ({ device_id, name: device_id, settings });
    const changes = [
      { ...change("charge_power", {}), inverters: [part("a", { max_charge_power: 2000 }), part("b", { max_charge_power: 500 })] },
      { ...change("strategy", {}), inverters: [part("b", { hybrid_work_mode: 0 })] },
      { ...change("windows", {}), inverters: [part("a", { grid_charge: 0 }), part("b", { time_based_control_enable: 1 })] },
    ];
    expect(sendable(changes, new Set(["time_based_control_enable"]), "a")).toEqual({
      toSend: { a: { max_charge_power: 2000 }, b: { max_charge_power: 500, hybrid_work_mode: 0 } },
      held: ["windows"],
    });
  });
});
